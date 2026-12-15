"""This app as an MCP server, so other systems and AI clients read what the teams produce.

POST /mcp speaks MCP's streamable HTTP transport in its stateless JSON form (one JSON-RPC request in, one JSON
response out; no server-sent stream). Every request carries an API key made on the settings screen:
`Authorization: Bearer at_...`. A key acts as the user who made it and sees only that user's workspaces.

Tools: list_workspaces, get_workspace, list_record_sets, query_records, record_history, list_artifacts,
read_artifact, list_actions, list_triggers, message_leader (queues a message for the workspace's Leader) and
fire_trigger (sends an event to one of the workspace's connectors, which wakes the members whose jobs it is bound
to). Those two are the only tools that change anything.

A workspace key (`atw_...`, made in that workspace's connectors) reaches only its own workspace: it lists and
fires that workspace's triggers and reads its records and artifacts, nothing else.
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import auth, records, settings
from .teams import api as teams_api, store, triggers

log = logging.getLogger("agent_teams.mcp_server")
PROTOCOL = "2025-06-18"
SUPPORTED = {"2025-06-18", "2025-03-26", "2024-11-05"}


def _schema(props: dict, required: list[str] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


WS = {"workspace_id": {"type": "string", "description": "The workspace's id (list_workspaces)"}}
TOOLS = [
    {"name": "list_workspaces", "description": "Your team workspaces: id, title, goal, stage, and counts.",
     "inputSchema": _schema({}), "annotations": {"readOnlyHint": True}},
    {"name": "get_workspace", "description": "A workspace's board: members, tasks with status, open cards, approved "
                                             "context and decisions, record sets.",
     "inputSchema": _schema(WS, ["workspace_id"]), "annotations": {"readOnlyHint": True}},
    {"name": "list_record_sets", "description": "The workspace's record sets and their fields.",
     "inputSchema": _schema(WS, ["workspace_id"]), "annotations": {"readOnlyHint": True}},
    {"name": "query_records", "description": "Rows of a record set. `where` matches fields exactly, `search` finds "
                                             "text anywhere in a row, `order` is a field name (prefix - to reverse).",
     "inputSchema": _schema({**WS, "record_set": {"type": "string"}, "where": {"type": "object"},
                             "search": {"type": "string"}, "limit": {"type": "integer", "default": 50},
                             "offset": {"type": "integer", "default": 0}, "order": {"type": "string", "default": "id"}},
                            ["workspace_id", "record_set"]), "annotations": {"readOnlyHint": True}},
    {"name": "record_history", "description": "Every version of one row: who changed it, in which run, when.",
     "inputSchema": _schema({**WS, "record_set": {"type": "string"}, "row_id": {"type": "integer"}},
                            ["workspace_id", "record_set", "row_id"]), "annotations": {"readOnlyHint": True}},
    {"name": "list_artifacts", "description": "The workspace's artifacts (reports, plans, research): latest versions.",
     "inputSchema": _schema(WS, ["workspace_id"]), "annotations": {"readOnlyHint": True}},
    {"name": "read_artifact", "description": "One artifact's body (latest version, or the version given).",
     "inputSchema": _schema({**WS, "key": {"type": "string"}, "version": {"type": "integer"}},
                            ["workspace_id", "key"]), "annotations": {"readOnlyHint": True}},
    {"name": "list_actions", "description": "The action log: tools that acted outside the app, who asked, who "
                                            "approved, and the result.",
     "inputSchema": _schema({**WS, "limit": {"type": "integer", "default": 50}}, ["workspace_id"]),
     "annotations": {"readOnlyHint": True}},
    {"name": "list_triggers", "description": "The workspace's connectors (which other systems send events to) and "
                                             "schedules, with what each means and the jobs each wakes.",
     "inputSchema": _schema(WS, ["workspace_id"]), "annotations": {"readOnlyHint": True}},
    {"name": "fire_trigger", "description": "Send an event to one of the workspace's connectors (by name or id): the "
                                           "members whose ongoing jobs it is bound to are woken with the payload. "
                                           "`dedupe` is a unique id for the event; a repeat is ignored.",
     "inputSchema": _schema({**WS, "trigger": {"type": "string"}, "payload": {},
                             "dedupe": {"type": "string"}}, ["workspace_id", "trigger"]),
     "annotations": {"readOnlyHint": False, "destructiveHint": False}},
    {"name": "message_leader", "description": "Send a message to the workspace's Leader, as the user. The Leader "
                                             "reads it in its next run and answers in the workspace.",
     "inputSchema": _schema({**WS, "text": {"type": "string"}}, ["workspace_id", "text"]),
     "annotations": {"readOnlyHint": False, "destructiveHint": False}},
]


SCOPED = {"list_triggers", "fire_trigger", "list_record_sets", "query_records", "record_history", "list_artifacts",
          "read_artifact"}  # what a workspace key may call


class ToolError(Exception):
    pass


class Scoped:
    """A workspace key's caller: one workspace, the SCOPED tools only."""

    def __init__(self, ws: dict):
        self.ws = ws
        self.uid = ws["uid"]


def tools_for(ident) -> list[dict]:
    if isinstance(ident, Scoped):
        return [{**t, "inputSchema": {**t["inputSchema"], "required": [r for r in t["inputSchema"]["required"]
                                                                          if r != "workspace_id"]}}
                for t in TOOLS if t["name"] in SCOPED]
    return TOOLS


async def _ws(ident, args: dict) -> dict:
    if isinstance(ident, Scoped):  # the key's own workspace, whatever the arguments say
        if args.get("workspace_id") not in (None, "", ident.ws["id"]):
            raise ToolError("This key reaches one workspace only.")
        return ident.ws
    try:
        return await store.workspace(str(args.get("workspace_id", "")), ident.uid)
    except LookupError:
        raise ToolError("No such workspace. Use list_workspaces for the ids.")


async def call(ident, name: str, args: dict):
    if isinstance(ident, Scoped) and name not in SCOPED:
        raise ToolError(f"A workspace key cannot use {name}.")
    if name == "list_workspaces":
        return [{k: w.get(k) for k in ("id", "title", "goal", "stage", "paused", "updated", "tasks", "done", "members")}
                for w in await store.listing(ident.uid)]
    if name == "message_leader":
        ws = await _ws(ident, args)
        text = str(args.get("text", "")).strip()[:20000]
        if not text:
            raise ToolError("The message is empty.")
        lead = await store.lead_ref(ws["id"])
        await teams_api.user_message(ws, lead, text, [], via="MCP")
        return {"sent": True, "note": "The Leader reads it in its next run."}
    ws = await _ws(ident, args)
    if name == "get_workspace":
        view = await store.workspace_view(ws["id"], ident.uid)
        view.pop("runs", None)
        return view
    if name == "list_record_sets":
        return [{k: s[k] for k in ("slug", "name", "description", "fields", "key_field", "rows")}
                for s in await records.sets(ws["id"])]
    if name in ("query_records", "record_history"):
        try:
            s = await records.get_set(ws["id"], str(args.get("record_set", "")))
            if name == "record_history":
                row_id = int(args.get("row_id"))
                if not await store.one("SELECT 1 AS x FROM record_rows WHERE id=? AND set_id=?", (row_id, s["id"])):
                    raise ToolError(f"No row #{row_id} in {s['slug']}.")
                return await records.history(row_id)
            return await records.query(s, args.get("where"), str(args.get("search", "")),
                                       min(int(args.get("limit", 50)), 200), int(args.get("offset", 0)),
                                       str(args.get("order", "id")))
        except store.Refused as e:
            raise ToolError(str(e))
    if name == "list_artifacts":
        return await store.rows("SELECT DISTINCT ON (key) key, kind, title, summary, version, status, author, created"
                                " FROM team_artifacts WHERE workspace_id=? ORDER BY key, version DESC", (ws["id"],))
    if name == "read_artifact":
        versions = await store.artifact_versions(ws["id"], str(args.get("key", "")))
        if not versions:
            raise ToolError("No such artifact. Use list_artifacts.")
        want = args.get("version")
        pick = next((v for v in versions if want is None or v["version"] == int(want)), None)
        if not pick:
            raise ToolError(f"No version {want}.")
        return pick
    if name == "list_actions":
        return await store.actions(ws["id"], limit=min(int(args.get("limit", 50)), 200))
    if name == "list_triggers":
        jobs = await triggers.jobs_of(ws["id"])
        return [{**{k: v for k, v in triggers.public(t).items() if k not in ("token_prefix", "url_kept")},
                 "jobs": [j["title"] for j in jobs if t["id"] in j["trigger_ids"] and j["status"] == "active"]}
                for t in await triggers.triggers_of(ws["id"])]
    if name == "fire_trigger":
        try:
            t = await triggers.trigger_named(ws["id"], str(args.get("trigger", "")))
        except store.Refused as e:
            raise ToolError(str(e))
        payload = triggers.as_payload(args.get("payload"))
        if len(payload.encode()) > triggers.MAX_BODY:
            raise ToolError(f"The payload is over {triggers.MAX_BODY // 1024} KB.")
        if not triggers.rate_ok(t["id"]):
            raise ToolError("Too many events; try again in a minute.")
        return await triggers.fire(t, payload, "mcp", args.get("dedupe"))
    raise ToolError(f"Unknown tool {name!r}.")


def _ok(rid, result) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _err(rid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


async def handle(ident: auth.Identity, msg: dict) -> dict | None:
    rid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
    if rid is None:  # a notification (initialized, cancelled): nothing to answer
        return None
    if method == "initialize":
        version = params.get("protocolVersion")
        return _ok(rid, {"protocolVersion": version if version in SUPPORTED else PROTOCOL,
                         "capabilities": {"tools": {"listChanged": False}},
                         "serverInfo": {"name": "agent-teams", "title": settings.APP_NAME, "version": "1.0"},
                         "instructions": "Read the team workspaces, record sets and artifacts of the key's owner. "
                                         "Records are the teams' structured results; query_records reads them."})
    if method == "ping":
        return _ok(rid, {})
    if method == "tools/list":
        return _ok(rid, {"tools": tools_for(ident)})
    if method == "tools/call":
        name, args = params.get("name", ""), params.get("arguments") or {}
        try:
            out = await call(ident, name, args)
        except ToolError as e:
            return _ok(rid, {"content": [{"type": "text", "text": str(e)}], "isError": True})
        except (ValueError, TypeError) as e:
            return _ok(rid, {"content": [{"type": "text", "text": f"Invalid arguments: {e}"}], "isError": True})
        text = json.dumps(out, ensure_ascii=False, default=str)
        result = {"content": [{"type": "text", "text": text[:200_000]}]}
        if isinstance(out, dict):
            result["structuredContent"] = out
        return _ok(rid, result)
    return _err(rid, -32601, f"Method not found: {method}")


def make_router() -> APIRouter:
    r = APIRouter()

    @r.post("/mcp")
    async def mcp(request: Request):
        header = request.headers.get("authorization", "")
        key = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if key.startswith("atw_"):
            ws = await triggers.key_workspace(key)
            ident = Scoped(ws) if ws else None
        else:
            ident = await auth.from_api_key(key) if key else None
        if not ident:
            return JSONResponse({"error": "Use an API key: Authorization: Bearer at_..."}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        try:
            body = json.loads(await request.body())
        except ValueError:
            return JSONResponse(_err(None, -32700, "Parse error"), status_code=400)
        if isinstance(body, list):
            out = [x for x in [await handle(ident, m) for m in body if isinstance(m, dict)] if x]
            return JSONResponse(out) if out else Response(status_code=202)
        if not isinstance(body, dict):
            return JSONResponse(_err(None, -32600, "Invalid request"), status_code=400)
        out = await handle(ident, body)
        return JSONResponse(out) if out else Response(status_code=202)

    @r.get("/mcp")
    async def no_stream():
        return Response(status_code=405, headers={"Allow": "POST"})

    @r.get("/api/mcp-config")
    async def config(request: Request):
        """What an MCP client needs; the key itself is made on the settings screen."""
        await auth.require(request)
        base = (settings.PUBLIC_URL.rstrip("/") or f"{request.url.scheme}://{request.headers.get('host', 'localhost')}")
        return {"mcpServers": {"agent-teams": {"type": "http", "url": f"{base}/mcp",
                                               "headers": {"Authorization": "Bearer <your API key>"}}},
                "note": "Make an API key in Settings → API keys and put it in place of <your API key>."}

    return r
