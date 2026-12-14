"""MCP servers as tool sources.

Each server belongs to one workspace: its owner adds it there (the workspace's Tools dialog): a URL (streamable
HTTP or SSE) with optional headers, or, when MCP_STDIO_ENABLED is on and the person is the app's owner, a local
command. Headers and environment values are stored sealed (vault.py). The workspace's members get the server's
tools by their groups:

- a tool the server marks read-only (the read-only hint), or the owner marks read, is in "read";
- every other tool is in "act": each call waits for the user's approval; a tool marked destructive (or by the
  owner) is high risk and also asks for confirmation.

The tool list is read from the server when the server is saved or refreshed, and kept in the database, so a run
never waits on a server to learn its tools. Each call opens its own short session (servers may restart).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager

from langchain_core.tools import StructuredTool

from .. import settings, vault
from . import registry

log = logging.getLogger("agent_teams.mcp")
DB = None
TIMEOUT = 60
RESULT_MAX = 40000

TABLES = [
    """CREATE TABLE IF NOT EXISTS mcp_servers (
        id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE, transport TEXT NOT NULL,
        url TEXT NOT NULL DEFAULT '', headers TEXT NOT NULL DEFAULT '', command TEXT NOT NULL DEFAULT '',
        args TEXT NOT NULL DEFAULT '[]', env TEXT NOT NULL DEFAULT '', read_tools TEXT NOT NULL DEFAULT '[]',
        high_tools TEXT NOT NULL DEFAULT '[]', disabled_tools TEXT NOT NULL DEFAULT '[]',
        enabled BOOLEAN NOT NULL DEFAULT TRUE, tools TEXT NOT NULL DEFAULT '[]', tools_at DOUBLE PRECISION,
        error TEXT, created_by BIGINT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
    # Before servers belonged to a workspace, one list was shared and each workspace attached servers from it.
    """CREATE TABLE IF NOT EXISTS workspace_mcp (
        workspace_id TEXT NOT NULL, server_id BIGINT NOT NULL, PRIMARY KEY (workspace_id, server_id))""",
    "ALTER TABLE mcp_servers ADD COLUMN IF NOT EXISTS workspace_id TEXT",
    "CREATE INDEX IF NOT EXISTS mcp_servers_ws ON mcp_servers (workspace_id)",
]
TRANSPORTS = ("http", "sse", "stdio")


async def create_tables(db) -> None:
    global DB
    DB = db
    for s in TABLES:
        await db.execute(s)
    await _adopt_shared()


async def _adopt_shared() -> None:
    """Servers from the shared list move into the workspaces that used them: the first keeps the server, each
    other one gets its own copy (headers included). A shared server no workspace used stays unused, unlisted."""
    for row in await _rows("SELECT * FROM mcp_servers WHERE workspace_id IS NULL ORDER BY id"):
        users = [r["workspace_id"] for r in await _rows(
            "SELECT m.workspace_id FROM workspace_mcp m JOIN team_workspaces w ON w.id=m.workspace_id"
            " WHERE m.server_id=? ORDER BY m.workspace_id", (row["id"],))]
        if not users:
            continue
        await DB.execute("UPDATE mcp_servers SET workspace_id=? WHERE id=?", (users[0], row["id"]))
        for ws in users[1:]:
            slug = await _free_slug(row["slug"])
            await DB.execute(
                "INSERT INTO mcp_servers (name, slug, transport, url, headers, command, args, env, read_tools, high_tools,"
                " disabled_tools, enabled, tools, tools_at, error, created_by, created, workspace_id)"
                " SELECT name, ?, transport, url, headers, command, args, env, read_tools, high_tools, disabled_tools,"
                " enabled, tools, tools_at, error, created_by, created, ? FROM mcp_servers WHERE id=?", (slug, ws, row["id"]))
        await DB.execute("DELETE FROM workspace_mcp WHERE server_id=?", (row["id"],))
        log.info("MCP server %s moved into %d workspace(s)", row["slug"], len(users))


async def _free_slug(base: str) -> str:
    slug, n = base, 1
    while await _one("SELECT 1 AS x FROM mcp_servers WHERE slug=?", (slug,)):
        n += 1
        slug = f"{base[:21]}{n}"
    return slug


async def _rows(query: str, params=()) -> list[dict]:
    async with DB.execute(query, params) as cur:
        return [dict(zip(r.keys(), r)) for r in await cur.fetchall()]


async def _one(query: str, params=()) -> dict | None:
    found = await _rows(query, params)
    return found[0] if found else None


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:24] or "server"


def _sealed(value: dict) -> str:
    return vault.seal(json.dumps(value)) if value else ""


def _unsealed(token: str) -> dict:
    try:
        return json.loads(vault.unseal(token) or "{}") if token else {}
    except ValueError:
        return {}


def public(row: dict) -> dict:
    """A server as the page sees it: never the header or environment values, only their names."""
    return {"id": row["id"], "name": row["name"], "slug": row["slug"], "transport": row["transport"], "url": row["url"],
            "command": row["command"], "args": json.loads(row["args"]), "enabled": row["enabled"],
            "header_names": list(_unsealed(row["headers"])), "env_names": list(_unsealed(row["env"])),
            "read_tools": json.loads(row["read_tools"]), "high_tools": json.loads(row["high_tools"]),
            "disabled_tools": json.loads(row["disabled_tools"]),
            "tools": [{k: t.get(k) for k in ("name", "description", "read_only", "destructive")}
                      for t in json.loads(row["tools"])],
            "tools_at": row["tools_at"], "error": row["error"]}


# ------------------------------------------------------------------------------------------- sessions

@asynccontextmanager
async def session(row: dict):
    from mcp import ClientSession
    transport = row["transport"]
    if transport == "stdio":
        if not settings.MCP_STDIO_ENABLED:
            raise RuntimeError("Local MCP commands are turned off (MCP_STDIO_ENABLED).")
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client
        params = StdioServerParameters(command=row["command"], args=json.loads(row["args"]), env=_unsealed(row["env"]) or None)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                yield s
        return
    headers = _unsealed(row["headers"])
    if transport == "sse":
        from mcp.client.sse import sse_client
        async with sse_client(row["url"], headers=headers) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                yield s
        return
    from mcp.client import streamable_http
    if hasattr(streamable_http, "streamable_http_client"):  # mcp 2.x: the HTTP client is passed in
        from mcp.shared._httpx_utils import create_mcp_http_client
        async with create_mcp_http_client(headers=headers) as client:
            async with streamable_http.streamable_http_client(row["url"], http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as s:
                    await s.initialize()
                    yield s
        return
    async with streamable_http.streamablehttp_client(row["url"], headers=headers) as streams:  # mcp 1.x
        async with ClientSession(streams[0], streams[1]) as s:
            await s.initialize()
            yield s


def _f(obj, new: str, old: str, default=None):
    """A field of an MCP SDK object under its 2.x name or its 1.x name."""
    if obj is None:
        return default
    value = getattr(obj, new, None)
    return getattr(obj, old, default) if value is None else value


async def refresh(server_id: int) -> dict:
    """Read the server's tools now and keep them; the error is kept instead when it cannot be reached."""
    row = await _one("SELECT * FROM mcp_servers WHERE id=?", (server_id,))
    try:
        async with asyncio.timeout(TIMEOUT):
            async with session(row) as s:
                listed = await s.list_tools()
        tools = []
        for t in listed.tools:
            ann = t.annotations
            tools.append({"name": t.name, "description": (t.description or "")[:2000],
                          "schema": _f(t, "input_schema", "inputSchema") or {"type": "object", "properties": {}},
                          "read_only": bool(_f(ann, "read_only_hint", "readOnlyHint")),
                          "destructive": bool(_f(ann, "destructive_hint", "destructiveHint"))})
        await DB.execute("UPDATE mcp_servers SET tools=?, tools_at=?, error=NULL WHERE id=?",
                         (json.dumps(tools), time.time(), server_id))
    except Exception as e:  # noqa: BLE001 - shown on the settings screen
        msg = vault.redact(f"{type(e).__name__}: {e}")[:500]
        log.warning("MCP server %s: %s", row["slug"], msg)
        await DB.execute("UPDATE mcp_servers SET error=? WHERE id=?", (msg, server_id))
    _CACHE.clear()
    return public(await _one("SELECT * FROM mcp_servers WHERE id=?", (server_id,)))


# ------------------------------------------------------------------------------------------- tools

_SCHEMA_DROP = {"$schema", "$id", "additionalProperties", "examples", "$comment"}


def _clean_schema(schema):
    if isinstance(schema, dict):
        return {k: _clean_schema(v) for k, v in schema.items() if k not in _SCHEMA_DROP}
    if isinstance(schema, list):
        return [_clean_schema(v) for v in schema]
    return schema


def tool_name(slug: str, name: str) -> str:
    return ("mcp_" + slug + "__" + re.sub(r"[^A-Za-z0-9_-]", "_", name))[:64]


def _make_tool(row: dict, t: dict) -> StructuredTool:
    server_id, remote = row["id"], t["name"]
    schema = _clean_schema(t["schema"]) or {"type": "object", "properties": {}}
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})

    async def call(**kwargs) -> str:
        current = await _one("SELECT * FROM mcp_servers WHERE id=? AND enabled", (server_id,))
        if not current:
            return "ERROR: This connected tool is turned off."
        try:
            async with asyncio.timeout(TIMEOUT):
                async with session(current) as s:
                    result = await s.call_tool(remote, {k: v for k, v in kwargs.items() if v is not None})
        except TimeoutError:
            return f"ERROR: {row['name']} did not answer within {TIMEOUT} s."
        except Exception as e:  # noqa: BLE001
            return "ERROR: " + vault.redact(f"{row['name']} failed: {type(e).__name__}: {e}")[:800]
        parts = []
        for c in result.content:
            if getattr(c, "type", "") == "text":
                parts.append(c.text)
            elif getattr(c, "type", "") == "resource" and getattr(c.resource, "text", None):
                parts.append(c.resource.text)
            else:
                parts.append(f"[{getattr(c, 'type', 'content')} not shown]")
        structured = _f(result, "structured_content", "structuredContent")
        if structured and not parts:
            parts.append(json.dumps(structured, ensure_ascii=False))
        text = "\n".join(parts)[:RESULT_MAX]
        return ("ERROR: " + text) if _f(result, "is_error", "isError") else (text or "(no content)")

    return StructuredTool(name=tool_name(row["slug"], remote),
                          description=f"[{row['name']}] " + (t["description"] or remote)[:1500],
                          args_schema=schema, coroutine=call)


def entries(row: dict) -> list[registry.Entry]:
    reads, highs, off = (set(json.loads(row[k])) for k in ("read_tools", "high_tools", "disabled_tools"))
    out = []
    for t in json.loads(row["tools"]):
        if t["name"] in off:
            continue
        read = t["read_only"] or t["name"] in reads
        out.append(registry.Entry(_make_tool(row, t), "read" if read else "act",
                                  risk="high" if (t["destructive"] or t["name"] in highs) and not read else "normal",
                                  untrusted=True, source=f"mcp:{row['id']}", label=f"{row['name']}: {t['name']}"))
    return out


_CACHE: dict[str, tuple[float, list[registry.Entry]]] = {}


async def for_workspace(workspace_id: str) -> list[registry.Entry]:
    hit = _CACHE.get(workspace_id)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    found = await _rows("SELECT * FROM mcp_servers WHERE workspace_id=? AND enabled ORDER BY id", (workspace_id,))
    out = [e for row in found for e in entries(row)]
    _CACHE[workspace_id] = (time.time(), out)
    return out


def forget(workspace_id: str | None = None) -> None:
    if workspace_id:
        _CACHE.pop(workspace_id, None)
    else:
        _CACHE.clear()


async def servers(workspace_id: str) -> list[dict]:
    return [public(r) for r in await _rows("SELECT * FROM mcp_servers WHERE workspace_id=? ORDER BY id", (workspace_id,))]


async def owned(workspace_id: str, server_id: int) -> bool:
    return bool(await _one("SELECT 1 AS x FROM mcp_servers WHERE id=? AND workspace_id=?", (server_id, workspace_id)))


async def save(body: dict, uid: int, workspace_id: str, server_id: int | None = None, local_ok: bool = False) -> dict:
    """Create or change one of a workspace's servers. Header and environment values given replace the stored
    ones; a value of "" removes one; names not given keep their stored values. A local command (stdio) runs inside
    this app, so only the app's owner (`local_ok`) may add or change one."""
    transport = body.get("transport", "http")
    if transport not in TRANSPORTS:
        raise ValueError("Transport is http, sse or stdio.")
    if transport == "stdio" and not settings.MCP_STDIO_ENABLED:
        raise ValueError("Local MCP commands are turned off on this server (MCP_STDIO_ENABLED).")
    if transport == "stdio" and not local_ok:
        raise ValueError("Only the app's owner can add a local command.")
    if transport != "stdio" and not re.match(r"^https?://", body.get("url", "")):
        raise ValueError("Give the server's http(s) address.")
    current = await _one("SELECT * FROM mcp_servers WHERE id=? AND workspace_id=?", (server_id, workspace_id)) if server_id else None
    if server_id and not current:
        raise LookupError("Server not found")
    headers = _unsealed(current["headers"]) if current else {}
    env = _unsealed(current["env"]) if current else {}
    for v in [*(body.get("headers") or {}).values(), *(body.get("env") or {}).values()]:
        vault.remember(str(v))  # kept out of error messages from now on
    for k, v in (body.get("headers") or {}).items():
        headers.pop(k, None) if v == "" else headers.__setitem__(str(k)[:100], str(v)[:4000])
    for k, v in (body.get("env") or {}).items():
        env.pop(k, None) if v == "" else env.__setitem__(str(k)[:100], str(v)[:4000])
    if (headers or env) and not vault.can_seal():
        raise ValueError("Set SECRET_KEY on the server before storing headers or environment values.")
    values = (body.get("name", "").strip()[:60] or "MCP server", transport, body.get("url", "").strip()[:2000],
              _sealed(headers), body.get("command", "").strip()[:500], json.dumps([str(a)[:500] for a in body.get("args") or []]),
              _sealed(env), json.dumps(body.get("read_tools") or []), json.dumps(body.get("high_tools") or []),
              json.dumps(body.get("disabled_tools") or []), bool(body.get("enabled", True)))
    if current:
        await DB.execute("UPDATE mcp_servers SET name=?, transport=?, url=?, headers=?, command=?, args=?, env=?,"
                         " read_tools=?, high_tools=?, disabled_tools=?, enabled=? WHERE id=?", (*values, server_id))
    else:
        slug = await _free_slug(slugify(values[0]))
        row = await _one("INSERT INTO mcp_servers (name, transport, url, headers, command, args, env, read_tools,"
                         " high_tools, disabled_tools, enabled, slug, created_by, created, workspace_id) VALUES"
                         " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id", (*values, slug, uid, time.time(), workspace_id))
        server_id = row["id"]
    _CACHE.clear()
    return await refresh(server_id)


async def delete(workspace_id: str, server_id: int) -> None:
    await DB.execute("DELETE FROM mcp_servers WHERE id=? AND workspace_id=?", (server_id, workspace_id))
    forget(workspace_id)
