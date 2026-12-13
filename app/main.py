"""Agent Teams: workspaces where a Leader agent and its team of member agents work toward a goal, with the user
approving what matters. A standalone FastAPI app: its own sign-in, its own Postgres schema, its own tools.

Startup: the database (tables of every part), the LangGraph checkpointer, the agent graph, tool packs, then the
team run queue's worker, the WhatsApp worker and a daily sweep.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import time
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from . import auth, db as pg, mcp_server, records, settings, vault
from .engine import graph as engine, models, refs, runner
from .tools import mcp_client, packs, registry, web  # noqa: F401 - web registers the research tools
from .teams import api as teams_api, claims, remote, runs, store, tools as team_tools  # noqa: F401

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("agent_teams")

registry.add(engine.ask_user, "always", source="engine", label="Ask the user")
registry.add(engine.request_decision, "always", source="engine", label="Ask for a decision")


# ------------------------------------------------------------------------------------------- tools of a run

async def resolve_tools(config) -> list[tuple]:
    """The tools of the member whose run this is: its groups' static tools (packs only when on), the always set,
    the Leader's coordinate tools, and the workspace's connected MCP tools of its groups."""
    team = config["configurable"]["team"]
    on = await packs.enabled()
    entries = registry.entries_for(team["groups"], team["lead"], await mcp_client.for_workspace(team["ws"]))
    rules = await store.action_rules(team["ws"])
    out = []
    for e in entries:
        if e.source.startswith("pack:") and e.source.split(":", 1)[1] not in on:
            continue
        meta = e.as_meta()
        if e.group == "act":  # the workspace's rule: ask each time, run without asking, or never offered
            meta["rule"] = store.rule_for(rules, e.tool.name)
            if meta["rule"] == "block":
                continue
        out.append((e.tool, meta))
    return out


async def on_results(config, calls: list[dict], out: list, metas: dict) -> None:
    """The action log: every call of an "act" tool, with its arguments, result, and who approved it."""
    team = config["configurable"]["team"]
    results = {m.tool_call_id: m for m in out}
    for tc in calls:
        meta = metas.get(tc["name"]) or {}
        if meta.get("group") != "act" or tc["id"] not in results:
            continue
        text = engine._text(results[tc["id"]].content).removeprefix(engine.UNTRUSTED)
        try:
            await store.log_action(team["ws"], team["run_id"], team["member_id"], team["member"], tc["name"],
                                   meta.get("label", tc["name"]), meta.get("source", ""), tc["args"],
                                   vault.redact(text), not text.startswith("ERROR"),
                                   "the workspace's rule" if meta.get("rule") == "allow" else "you")
            ws = await store.workspace(team["ws"])
            runs.publish_ws(ws, "action", tool=tc["name"])
        except Exception:
            log.exception("writing the action log failed")


async def workspace_title(goal: str) -> str:
    llm = models.build_llm(models.small_model())
    reply = await llm.ainvoke([HumanMessage(
        "Write a title of 2 to 5 words for a workspace with this goal. Reply with the title only, no quotes.\n\n"
        f"Goal: {goal[:2000]}")])
    return engine._text(reply.content)


# ------------------------------------------------------------------------------------------- startup

state: dict = {}


async def _sweep_forever() -> None:
    while True:
        try:
            await runner.sweep()
            await store.run("DELETE FROM team_claims WHERE until < ?", (time.time(),))
        except Exception:
            log.exception("the sweep failed")
        await asyncio.sleep(6 * 3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as stack:
        db = await pg.open_async(min_size=2)
        stack.push_async_callback(db.close)
        checkpoints = AsyncConnectionPool(pg.conninfo(), min_size=1, max_size=10, open=False,
                                          name="agent-teams-checkpoints",
                                          kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row})
        await stack.enter_async_context(checkpoints)
        saver = AsyncPostgresSaver(conn=checkpoints)
        await saver.setup()
        await auth.create_tables(db)
        await store.create_tables(db)
        for statement in records.TABLES:
            await db.execute(statement)
        await mcp_client.create_tables(db)
        await packs.create_tables(db)
        await runner.create_tables(db)
        await remote.create_tables(db)
        refs.db = db
        packs.load()
        graph = state.get("graph_factory", engine.build_graph)(
            saver, resolve_tools=resolve_tools, team_prompt=runs.prompt_for, team_guard=claims.guard,
            on_results=on_results, **state.get("graph_kwargs", {}))
        runner.state.update(db=db, graph=graph)
        state.update(db=db, saver=saver, graph=graph)
        runs.HOOKS.update(start=runner.start, graph=lambda: runner.state["graph"], pending=runner.pending,
                          cfg=runner.cfg, close_dangling=runner.close_dangling, running=runner.running,
                          profiles=models.PROFILES, default_profile=models.DEFAULT_PROFILE,
                          files=runner.load_files, content=runner.message_content)
        if state.get("workers", True):
            worker = runs.start_worker()
            stack.callback(worker.cancel)
            remote.HOOKS.update(save_file=runner.save_file)
            remote_worker = remote.start_worker()
            stack.callback(remote_worker.cancel)
            sweeper = asyncio.create_task(_sweep_forever())
            stack.callback(sweeper.cancel)
        log.info("%s started: %d tools, %d model profiles", settings.APP_NAME, len(registry.STATIC), len(models.PROFILES))
        yield


app = FastAPI(title=settings.APP_NAME, lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def guard(request: Request, call_next):
    """Writes from a browser come from this site with a JSON body (a form on another site can do neither); API
    keys and Twilio's signed webhooks are exempt. Every response says not to be framed or sniffed."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/"):
        keyed = request.headers.get("authorization", "").lower().startswith("bearer ")
        webhook = request.url.path.startswith("/api/remote/whatsapp")
        upload = request.url.path == "/api/attachments"
        if not keyed and not webhook:
            if not auth.same_site(request):
                return JSONResponse({"error": "Cross-site request refused."}, status_code=403)
            kind = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if not upload and request.headers.get("content-length", "0") != "0" and kind != "application/json":
                return JSONResponse({"error": "Use Content-Type: application/json."}, status_code=415)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


@app.exception_handler(HTTPException)
async def http_error(_, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))


# ------------------------------------------------------------------------------------------- page

@functools.cache
def _version(name: str) -> str:
    path = settings.STATIC_DIR / name
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.is_file() else "none"


@app.get("/", include_in_schema=False)
async def index():
    html = (settings.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for name in ("app.js", "app.css", "teams.js", "teams.css", "presentation.js"):
        html = html.replace(f'"/static/{name}"', f'"/static/{name}?v={_version(name)}"')
    html = html.replace("window.GENUI_VERSION || '1'", f"'{_version('genui/genui.js')}'")
    html = html.replace("{{APP_NAME}}", settings.APP_NAME)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=settings.STATIC_DIR, check_dir=False), name="static")


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/me")
async def me(request: Request):
    who = await auth.require(request)
    return {"uid": who.uid, "email": who.email, "name": who.name, "role": who.role, "is_owner": who.is_owner,
            "app": settings.APP_NAME, "default_profile": models.DEFAULT_PROFILE,
            "profiles": [{"id": p, "label": models.label(p)} for p in models.PROFILES]}


# ------------------------------------------------------------------------------------------- settings (owner)

class PackIn(BaseModel):
    enabled: bool


@app.get("/api/settings")
async def settings_view(request: Request):
    who = await auth.require(request)
    out = {"app": settings.APP_NAME, "is_owner": who.is_owner,
           "models": [{"id": p, "label": models.label(p)} for p in models.PROFILES],
           "research": {"search": web.search_provider(), "browser": settings.BROWSER_ENABLED},
           "remote": {"configured": remote.configured(), "public_url": bool(settings.PUBLIC_URL)},
           "secrets_sealed": vault.can_seal(), "stdio": settings.MCP_STDIO_ENABLED,
           "tools": registry.catalog(), "packs": await packs.listing(), "servers": await mcp_client.servers()}
    if not who.is_owner:
        out["servers"] = [{k: s[k] for k in ("id", "name", "enabled", "tools")} for s in out["servers"]]
    return out


@app.post("/api/settings/servers", status_code=201)
async def add_server(body: dict, request: Request):
    who = await auth.require_owner(request)
    try:
        return await mcp_client.save(body, who.uid)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.patch("/api/settings/servers/{server_id}")
async def change_server(server_id: int, body: dict, request: Request):
    who = await auth.require_owner(request)
    if not await store.one("SELECT 1 AS x FROM mcp_servers WHERE id=?", (server_id,)):
        raise HTTPException(404, "Server not found")
    try:
        return await mcp_client.save(body, who.uid, server_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/settings/servers/{server_id}/refresh")
async def refresh_server(server_id: int, request: Request):
    await auth.require_owner(request)
    if not await store.one("SELECT 1 AS x FROM mcp_servers WHERE id=?", (server_id,)):
        raise HTTPException(404, "Server not found")
    return await mcp_client.refresh(server_id)


@app.delete("/api/settings/servers/{server_id}")
async def delete_server(server_id: int, request: Request):
    await auth.require_owner(request)
    await mcp_client.delete(server_id)
    return {"ok": True}


@app.put("/api/settings/packs/{name}")
async def set_pack(name: str, body: PackIn, request: Request):
    await auth.require_owner(request)
    try:
        await packs.set_enabled(name, body.enabled)
    except ValueError as e:
        raise HTTPException(404, str(e))
    return {"ok": True}


# ------------------------------------------------------------------------------------------- routers

async def _mine(request: Request, workspace_id: str):
    who = await auth.require(request)
    try:
        return who, await store.workspace(workspace_id, who.uid)
    except LookupError:
        raise HTTPException(404, "Workspace not found")


conversation = runner.make_router(runs)
app.include_router(auth.make_router())
app.include_router(conversation)
app.include_router(records.make_router(_mine))
app.include_router(mcp_server.make_router())
app.include_router(remote.make_router())
app.include_router(teams_api.make_router({
    "profiles": models.PROFILES, "default_profile": models.DEFAULT_PROFILE, "profile_label": models.label,
    "small_profile": models.SMALL_PROFILE, "running": runner.running, "resume": conversation.team_resume,
    "title": workspace_title, "grace": settings.GRACE, "files": runner.load_files, "link": runner.link_files,
    "remote_switch": remote.switch}))
