"""Research tools on the public web: search, fetch a page as text, and (when enabled) browse with a real browser.

Only public addresses are reached: each address, and each redirect, is resolved and refused when it points to a
private, local or reserved network (FETCH_ALLOW_HOSTS lists host names allowed anyway). Page text is outside
content: the engine labels it untrusted for the model.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from urllib.parse import quote_plus, urljoin, urlparse

import httpx
from langchain_core.tools import tool

from .. import settings
from . import registry

UA = "Mozilla/5.0 (compatible; AgentTeams/1.0; +research)"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)


class Refused(Exception):
    pass


async def _public(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise Refused("Only http and https addresses can be read.")
    host = parsed.hostname.lower()
    if host in settings.FETCH_ALLOW_HOSTS:
        return url
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                                             type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise Refused(f"The address {host} could not be found.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified or (ip.version == 6 and ip.ipv4_mapped and not ip.ipv4_mapped.is_global)):
            raise Refused(f"{host} is a private or local address; only public pages can be read.")
    return url


async def get(url: str, *, max_bytes: int | None = None, headers: dict | None = None) -> httpx.Response:
    """GET a public address, following up to 5 redirects, each checked; the body is capped."""
    cap = max_bytes or settings.FETCH_MAX_BYTES
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, headers={"User-Agent": UA, **(headers or {})}) as client:
        for _ in range(6):
            await _public(url)
            async with client.stream("GET", url) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    url = urljoin(url, resp.headers["location"])
                    continue
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > cap:
                        break
                resp._content = bytes(body[:cap])
                resp.final_url = url
                return resp
    raise Refused("Too many redirects.")


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe"}
    BLOCK = {"p", "div", "section", "article", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "header",
             "footer", "table", "ul", "ol", "blockquote", "pre"}

    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base, self.out, self.skip, self.title, self.links, self._in_title, self._href = base, [], 0, "", [], False, None

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in ("h1", "h2", "h3"):
            self.out.append("#" * int(tag[1]) + " ")
        if tag == "li":
            self.out.append("- ")
        if tag == "a":
            self._href = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag == "a":
            self._href = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self.skip:
            return
        self.out.append(data)
        if self._href and data.strip() and len(self.links) < 80 and not self._href.startswith(("#", "javascript:", "mailto:")):
            self.links.append({"text": data.strip()[:80], "url": urljoin(self.base, self._href)})

    def text(self) -> str:
        raw = "".join(self.out)
        raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
        return re.sub(r"\n\s*\n+", "\n\n", raw).strip()


def html_to_text(html: str, base: str) -> dict:
    p = _Text(base)
    try:
        p.feed(html)
    except Exception:
        pass
    return {"title": p.title.strip()[:300], "text": p.text(), "links": p.links}


# ------------------------------------------------------------------------------------------- search

async def _tavily(query: str, n: int) -> list[dict]:
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.post("https://api.tavily.com/search", json={"api_key": settings.TAVILY_API_KEY, "query": query,
                                                                 "max_results": n})
        r.raise_for_status()
        return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")[:500]}
                for x in r.json().get("results", [])]


async def _brave(query: str, n: int) -> list[dict]:
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.get("https://api.search.brave.com/res/v1/web/search", params={"q": query, "count": n},
                        headers={"X-Subscription-Token": settings.BRAVE_API_KEY, "Accept": "application/json"})
        r.raise_for_status()
        return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": re.sub("<[^>]+>", "", x.get("description", ""))[:500]}
                for x in r.json().get("web", {}).get("results", [])]


async def _searxng(query: str, n: int) -> list[dict]:
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.get(settings.SEARXNG_URL + "/search", params={"q": query, "format": "json"})
        r.raise_for_status()
        return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")[:500]}
                for x in r.json().get("results", [])[:n]]


async def _duckduckgo(query: str, n: int) -> list[dict]:
    r = await get("https://html.duckduckgo.com/html/?q=" + quote_plus(query), max_bytes=1_500_000)
    out = []
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>.*?(?:class="result__snippet"[^>]*>(.*?)</a>)?',
                         r.text, re.S):
        url = m.group(1)
        if "uddg=" in url:
            from urllib.parse import parse_qs, unquote
            url = unquote(parse_qs(urlparse(url).query).get("uddg", [url])[0])
        clean = lambda s: re.sub(r"\s+", " ", re.sub("<[^>]+>", "", s or "")).strip()
        out.append({"title": clean(m.group(2)), "url": url, "snippet": clean(m.group(3))[:500]})
        if len(out) >= n:
            break
    return out


def search_provider() -> str:
    return ("tavily" if settings.TAVILY_API_KEY else "brave" if settings.BRAVE_API_KEY
            else "searxng" if settings.SEARXNG_URL else "duckduckgo")


@tool
async def web_search(query: str, max_results: int = 8) -> str:
    """Search the public web. Returns titles, addresses and snippets; read a page with fetch_page before you rely
    on it. Cite the addresses you use."""
    n = max(1, min(int(max_results), 15))
    provider = search_provider()
    fn = {"tavily": _tavily, "brave": _brave, "searxng": _searxng, "duckduckgo": _duckduckgo}[provider]
    try:
        results = await fn(query.strip()[:400], n)
    except (httpx.HTTPError, Refused) as e:
        return f"ERROR: The search failed ({type(e).__name__}). Try again or rephrase."
    return json.dumps({"query": query, "provider": provider, "results": results}, ensure_ascii=False)


@tool
async def fetch_page(url: str, max_chars: int = 12000) -> str:
    """Read a public web page (or a plain text / JSON document) as text, with its title and links. JavaScript does
    not run: use browse_page for pages that need it, when you have it."""
    try:
        r = await get(url.strip())
    except Refused as e:
        return f"ERROR: {e}"
    except httpx.HTTPError as e:
        return f"ERROR: The page could not be read ({type(e).__name__})."
    kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
    limit = max(1000, min(int(max_chars), 40000))
    if r.status_code >= 400:
        return f"ERROR: The page answered {r.status_code}."
    if kind in ("text/html", "application/xhtml+xml") or (not kind and b"<html" in r.content[:2000].lower()):
        page = html_to_text(r.text, r.final_url)
        return json.dumps({"url": r.final_url, "status": r.status_code, "title": page["title"],
                           "text": page["text"][:limit], "links": page["links"][:40],
                           "truncated": len(page["text"]) > limit}, ensure_ascii=False)
    if kind.startswith("text/") or kind in ("application/json", "application/xml", "application/rss+xml"):
        return json.dumps({"url": r.final_url, "status": r.status_code, "type": kind, "text": r.text[:limit],
                           "truncated": len(r.text) > limit}, ensure_ascii=False)
    if kind == "application/pdf":
        try:
            import io
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(r.content))
            text = "\n\n".join((p.extract_text() or "") for p in reader.pages[:60])
            return json.dumps({"url": r.final_url, "type": kind, "pages": len(reader.pages), "text": text[:limit],
                               "truncated": len(text) > limit}, ensure_ascii=False)
        except Exception:
            return "ERROR: The PDF could not be read."
    return f"ERROR: This address returns {kind or 'an unknown type'}, which cannot be read as text."


@tool
async def browse_page(url: str, max_chars: int = 12000) -> str:
    """Open a public page in a real browser (JavaScript runs) and read its text, title and links. Slower than
    fetch_page: use it for pages that show nothing without JavaScript."""
    try:
        await _public(url.strip())
        from playwright.async_api import async_playwright
    except Refused as e:
        return f"ERROR: {e}"
    except ImportError:
        return "ERROR: The browser is not installed in this deployment."
    limit = max(1000, min(int(max_chars), 40000))
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        try:
            page = await browser.new_page(user_agent=UA)

            async def guard(route):
                try:
                    await _public(route.request.url)
                    await route.continue_()
                except Refused:
                    await route.abort()
            await page.route("**/*", guard)
            resp = await page.goto(url, wait_until="networkidle", timeout=45000)
            html = await page.content()
            final = page.url
        finally:
            await browser.close()
    data = html_to_text(html, final)
    return json.dumps({"url": final, "status": resp.status if resp else None, "title": data["title"],
                       "text": data["text"][:limit], "links": data["links"][:40]}, ensure_ascii=False)


registry.add(web_search, "research", untrusted=True, label="Search the web")
registry.add(fetch_page, "research", untrusted=True, label="Read a web page")
if settings.BROWSER_ENABLED:
    registry.add(browse_page, "research", untrusted=True, label="Browse a page")
