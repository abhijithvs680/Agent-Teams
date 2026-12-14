"""API packs: a workspace's own tools that call a web API (REST), defined on the page, no code.

A pack has a base address, headers sent with every call (stored sealed, never shown again: an API key, a bearer
token) and endpoints. Each endpoint becomes one tool:

    {"name": "get_order", "method": "GET", "path": "/orders/{order_id}", "description": "Read one order.",
     "kind": "read", "params": [{"name": "order_id", "in": "path", "type": "integer", "required": true,
                                 "description": "The order's number"}]}

- kind "read" runs freely for members with the read group; "act" (the default for anything but GET) follows the
  workspace's Outside actions rule; "high" is act and high risk; "off" is never offered.
- params go in the path ({name}), the query string, the JSON body, or a header.

Calls never follow redirects and never go to this machine or link-local addresses (cloud metadata); addresses
on the company network are allowed, since that is where many APIs live.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import time
from urllib.parse import quote, urlsplit

import httpx
from langchain_core.tools import StructuredTool

from .. import vault
from . import registry

log = logging.getLogger("agent_teams.api_packs")
DB = None
TIMEOUT = 30
RESULT_MAX = 40000
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
KINDS = ("read", "act", "high", "off")
PLACES = ("path", "query", "body", "header")
TYPES = ("string", "integer", "number", "boolean", "object", "array")

TABLES = [
    """CREATE TABLE IF NOT EXISTS api_packs (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE,
        base_url TEXT NOT NULL, headers TEXT NOT NULL DEFAULT '', endpoints TEXT NOT NULL DEFAULT '[]',
        enabled BOOLEAN NOT NULL DEFAULT TRUE, created_by BIGINT NOT NULL, created DOUBLE PRECISION NOT NULL,
        changed DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS api_packs_ws ON api_packs (workspace_id)",
]


async def create_tables(db) -> None:
    global DB
    DB = db
    for s in TABLES:
        await db.execute(s)
    for row in await _rows("SELECT headers FROM api_packs"):  # header values stay out of error messages
        for v in _unsealed(row["headers"]).values():
            vault.remember(v)


async def _rows(query: str, params=()) -> list[dict]:
    async with DB.execute(query, params) as cur:
        return [dict(zip(r.keys(), r)) for r in await cur.fetchall()]


async def _one(query: str, params=()) -> dict | None:
    found = await _rows(query, params)
    return found[0] if found else None


def _unsealed(token: str) -> dict:
    try:
        return json.loads(vault.unseal(token) or "{}") if token else {}
    except ValueError:
        return {}


def _word(text: str, limit: int) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")[:limit]


def tool_name(slug: str, endpoint: str) -> str:
    return f"api_{slug}__{endpoint}"[:64]


def public(row: dict) -> dict:
    """A pack as the page sees it: the header names, never their values."""
    return {"id": row["id"], "name": row["name"], "slug": row["slug"], "base_url": row["base_url"],
            "header_names": list(_unsealed(row["headers"])), "endpoints": json.loads(row["endpoints"]),
            "enabled": row["enabled"], "changed": row["changed"]}


# ------------------------------------------------------------------------------------------- checking a pack

def clean_endpoints(raw) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("Add at least one endpoint.")
    if len(raw) > 60:
        raise ValueError("A pack has at most 60 endpoints.")
    out, seen = [], set()
    for i, e in enumerate(raw, 1):
        if not isinstance(e, dict):
            raise ValueError(f"Endpoint {i} is not an object.")
        name = _word(e.get("name", ""), 40)
        if not name:
            raise ValueError(f"Endpoint {i} needs a name (letters, digits, _).")
        if name in seen:
            raise ValueError(f"Two endpoints are named {name}.")
        seen.add(name)
        method = str(e.get("method", "GET")).upper()
        if method not in METHODS:
            raise ValueError(f"{name}: the method is one of {', '.join(METHODS)}.")
        path = str(e.get("path", "")).strip()
        if not path.startswith("/") or len(path) > 500 or "://" in path:
            raise ValueError(f"{name}: the path starts with / and is added to the base address, e.g. /orders/{{id}}.")
        kind = e.get("kind") or ("read" if method == "GET" else "act")
        if kind not in KINDS:
            raise ValueError(f"{name}: kind is read, act, high or off.")
        params, pnames = [], set()
        for p in e.get("params") or []:
            pname = re.sub(r"[^A-Za-z0-9_]", "_", str(p.get("name", "")))[:60].strip("_")
            if not pname or pname in pnames:
                raise ValueError(f"{name}: each parameter needs its own name.")
            pnames.add(pname)
            place = p.get("in") or ("path" if "{" + pname + "}" in path else "query" if method in ("GET", "DELETE") else "body")
            ptype = p.get("type") or "string"
            if place not in PLACES or ptype not in TYPES:
                raise ValueError(f"{name}.{pname}: 'in' is {'/'.join(PLACES)} and type is {'/'.join(TYPES)}.")
            params.append({"name": pname, "in": place, "type": ptype,
                           "required": bool(p.get("required")) or place == "path",
                           "description": str(p.get("description", ""))[:300]})
        missing = [m for m in re.findall(r"{([A-Za-z0-9_]+)}", path) if m not in pnames]
        params += [{"name": m, "in": "path", "type": "string", "required": True, "description": ""} for m in missing]
        out.append({"name": name, "method": method, "path": path, "kind": kind,
                    "description": str(e.get("description", "")).strip()[:1500], "params": params})
    return out


def _host_allowed(host: str) -> None:
    """Refuse this machine and link-local addresses (where cloud metadata lives), whatever the name resolves to."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
            raise PermissionError(f"{host} points at {ip}, an address API packs may not call.")


def check_base(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Give the API's base address, e.g. https://api.example.com/v1.")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Put credentials in a header, not in the address; and no ?query or #fragment.")
    return url[:2000]


# ------------------------------------------------------------------------------------------- tools

def _schema(endpoint: dict) -> dict:
    props, required = {}, []
    for p in endpoint["params"]:
        prop = {"type": p["type"]}
        if p["type"] == "array":
            prop["items"] = {}
        if p["description"]:
            prop["description"] = p["description"]
        props[p["name"]] = prop
        if p["required"]:
            required.append(p["name"])
    return {"type": "object", "properties": props, **({"required": required} if required else {})}


async def call(pack_id: int, endpoint: dict, args: dict) -> str:
    row = await _one("SELECT * FROM api_packs WHERE id=? AND enabled", (pack_id,))
    if not row:
        return "ERROR: This API pack is turned off."
    path, query, body, headers = endpoint["path"], {}, {}, dict(_unsealed(row["headers"]))
    for p in endpoint["params"]:
        value = args.get(p["name"])
        if value is None:
            if p["required"]:
                return f"ERROR: {p['name']} is required."
            continue
        if p["in"] == "path":
            path = path.replace("{" + p["name"] + "}", quote(str(value), safe=""))
        elif p["in"] == "query":
            query[p["name"]] = json.dumps(value) if isinstance(value, (dict, list)) else value
        elif p["in"] == "header":
            headers.setdefault(p["name"], str(value)[:2000])  # a stored header is never replaced by the model
        else:
            body[p["name"]] = value
    url = row["base_url"] + path
    try:
        await asyncio.to_thread(_host_allowed, urlsplit(url).hostname)
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
            r = await client.request(endpoint["method"], url, params=query or None, headers=headers,
                                     json=body if body or endpoint["method"] in ("POST", "PUT", "PATCH") else None)
    except PermissionError as e:
        return f"ERROR: {e}"
    except httpx.TimeoutException:
        return f"ERROR: {row['name']} did not answer within {TIMEOUT} s."
    except Exception as e:  # noqa: BLE001 - the model reads the error and can try something else
        return "ERROR: " + vault.redact(f"{row['name']} failed: {type(e).__name__}: {e}")[:800]
    text = r.text
    try:
        text = json.dumps(r.json(), ensure_ascii=False)
    except ValueError:
        pass
    text = vault.redact(text)[:RESULT_MAX]
    if 300 <= r.status_code < 400:
        return f"ERROR: HTTP {r.status_code}: the API redirects to {r.headers.get('location', '?')}; redirects are not followed."
    if r.status_code >= 400:
        return f"ERROR: HTTP {r.status_code}: {text[:4000]}"
    return text or f"(HTTP {r.status_code}, no content)"


def _make_tool(row: dict, endpoint: dict) -> StructuredTool:
    pack_id = row["id"]

    async def run(**kwargs) -> str:
        return await call(pack_id, endpoint, kwargs)

    what = endpoint["description"] or f"{endpoint['method']} {endpoint['path']}"
    return StructuredTool(name=tool_name(row["slug"], endpoint["name"]), description=f"[{row['name']}] {what}"[:1600],
                          args_schema=_schema(endpoint), coroutine=run)


def entries(row: dict) -> list[registry.Entry]:
    out = []
    for e in json.loads(row["endpoints"]):
        if e["kind"] == "off":
            continue
        out.append(registry.Entry(_make_tool(row, e), "read" if e["kind"] == "read" else "act",
                                  risk="high" if e["kind"] == "high" else "normal", untrusted=True,
                                  source=f"api:{row['id']}", label=f"{row['name']}: {e['name']}"))
    return out


async def for_workspace(workspace_id: str) -> list[registry.Entry]:
    rows = await _rows("SELECT * FROM api_packs WHERE workspace_id=? AND enabled ORDER BY id", (workspace_id,))
    return [e for row in rows for e in entries(row)]


# ------------------------------------------------------------------------------------------- managing packs

async def listing(workspace_id: str) -> list[dict]:
    return [public(r) for r in await _rows("SELECT * FROM api_packs WHERE workspace_id=? ORDER BY id", (workspace_id,))]


async def save(body: dict, uid: int, workspace_id: str, pack_id: int | None = None) -> dict:
    """Create or change a pack. Header values given replace the stored ones, "" removes one, names not given keep
    their stored values."""
    current = await _one("SELECT * FROM api_packs WHERE id=? AND workspace_id=?", (pack_id, workspace_id)) if pack_id else None
    if pack_id and not current:
        raise LookupError("API pack not found")
    name = str(body.get("name", current["name"] if current else "")).strip()[:60]
    if not name:
        raise ValueError("Give the pack a name.")
    base = check_base(body.get("base_url", current["base_url"] if current else ""))
    endpoints = clean_endpoints(body["endpoints"] if "endpoints" in body else json.loads(current["endpoints"]))
    headers = _unsealed(current["headers"]) if current else {}
    for k, v in (body.get("headers") or {}).items():
        k = str(k).strip()[:100]
        if not re.fullmatch(r"[A-Za-z0-9-]+", k):
            raise ValueError(f"{k!r} is not a header name.")
        if v == "":
            headers.pop(k, None)
        else:
            headers[k] = str(v)[:4000]
            vault.remember(headers[k])
    if headers and not vault.can_seal():
        raise ValueError("Set SECRET_KEY on the server before storing headers.")
    sealed = vault.seal(json.dumps(headers)) if headers else ""
    enabled = bool(body.get("enabled", current["enabled"] if current else True))
    now = time.time()
    if current:
        await DB.execute("UPDATE api_packs SET name=?, base_url=?, headers=?, endpoints=?, enabled=?, changed=? WHERE id=?",
                         (name, base, sealed, json.dumps(endpoints), enabled, now, pack_id))
    else:
        slug, n = _word(name, 20) or "api", 1
        root = slug
        while await _one("SELECT 1 AS x FROM api_packs WHERE slug=?", (slug,)):
            n += 1
            slug = f"{root}{n}"
        pack_id = (await _one("INSERT INTO api_packs (workspace_id, name, slug, base_url, headers, endpoints, enabled,"
                              " created_by, created, changed) VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING id",
                              (workspace_id, name, slug, base, sealed, json.dumps(endpoints), enabled, uid, now, now)))["id"]
    return public(await _one("SELECT * FROM api_packs WHERE id=?", (pack_id,)))


async def delete(workspace_id: str, pack_id: int) -> None:
    await DB.execute("DELETE FROM api_packs WHERE id=? AND workspace_id=?", (pack_id, workspace_id))
