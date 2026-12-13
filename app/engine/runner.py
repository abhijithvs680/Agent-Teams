"""Running a member's conversation: a turn runs on the server (Run), any number of pages follow it over SSE from
any event index, and a turn that waits on the user (an approval or a question) is resumed with their answer.

Every conversation here belongs to a team member (threads.team_ws). Its turns are started by the run queue
(teams/runs.py) or directly by the user from the member's own chat; both go through `start`.

Also here: the conversation HTTP endpoints (history in pages, follow, stop, chat, resume) and attached files
(stored in Postgres: the text or image the model reads, and the original bytes for download).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import time
import uuid
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langgraph.types import Command
from pydantic import BaseModel, Field

from .. import auth, files_extract, settings
from ..tools import registry
from . import models, refs
from .graph import UNTRUSTED, _is_user, _text

log = logging.getLogger("agent_teams.runner")

state: dict = {}  # db, graph (set by main)

ATTACHMENT_TABLES = [
    """CREATE TABLE IF NOT EXISTS attachments (
        id TEXT PRIMARY KEY, uid BIGINT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, content TEXT NOT NULL,
        original BYTEA, size BIGINT, mime TEXT, created DOUBLE PRECISION NOT NULL, deleted_at DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS attachment_links (
        attachment_id TEXT NOT NULL, thread_id TEXT NOT NULL, PRIMARY KEY (attachment_id, thread_id))""",
]


async def create_tables(db) -> None:
    for s in ATTACHMENT_TABLES:
        await db.execute(s)
    await refs.create_tables(db)


def cfg(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


# ------------------------------------------------------------------------------------------- runs

class Run:
    """One turn running on the server. It does not depend on any browser connection: the user can switch views
    or close the page and come back; any number of clients can follow it from any event index."""

    def __init__(self):
        self.events: list[dict] = []
        self.done = False
        self.waiting = False  # ended on an approval request
        self.cond = asyncio.Condition()
        self.task: asyncio.Task | None = None
        self.intro: list[dict] = []  # the turn's input (the user's message), shown until the turn is saved

    async def put(self, ev: dict) -> None:
        async with self.cond:
            self.events.append(ev)
            if ev["type"] == "approval":
                self.waiting = True
            self.cond.notify_all()

    async def finish(self) -> None:
        async with self.cond:
            self.done = True
            self.cond.notify_all()


RUNS: dict[str, Run] = {}  # thread id -> its latest run


def running(thread_id: str) -> Run | None:
    run = RUNS.get(thread_id)
    return run if run and not run.done else None


def start(ctx, turn: tuple[str, str], graph_input, mode: str, profile: str, team: dict | None = None) -> Run:
    """Start a turn of a member's conversation. `team` (from teams/runs.py) names the member, its tool groups
    and its run; every step is saved as it happens, so a restart resumes the turn where it was."""
    if not team:
        raise ValueError("every turn belongs to a team member")
    graph = state["graph"]
    thread_id = turn[0]
    if profile not in models.PROFILES:  # e.g. a profile that is no longer configured
        profile = models.DEFAULT_PROFILE
    config = {"configurable": {"thread_id": thread_id, "approval_mode": mode, "profile": profile, "team": team,
                               "owner": ctx.uid}, "recursion_limit": 10**9}
    run = RUNS[thread_id] = Run()
    if isinstance(graph_input, dict):
        run.intro = [item for m in graph_input.get("messages", []) for item in render(m)]

    async def execute():
        try:
            async for kind, data in graph.astream(graph_input, config, stream_mode=["messages", "updates"],
                                                  durability="async"):
                if kind == "messages":
                    chunk, meta = data
                    if meta["langgraph_node"] in ("agent", "report") and isinstance(chunk, AIMessageChunk):
                        text = _text(chunk.content)
                        if text:
                            await run.put({"type": "delta", "id": chunk.id, "text": text})
                    continue
                for node, payload in data.items():
                    if node == "__interrupt__":
                        for it in payload:
                            await run.put({"type": "approval", **it.value})
                    elif payload:  # approval passes straight to tools with no update
                        for m in payload["messages"]:
                            for item in render(m):
                                await run.put(item)
        except asyncio.CancelledError:
            await run.put({"type": "stopped"})
        except Exception as e:  # surfaced to the page and the run queue, never swallowed
            log.exception("turn of %s failed", thread_id)
            await run.put({"type": "error", "message": f"{type(e).__name__}: {e}"[:800]})
        finally:
            await state["db"].execute("UPDATE threads SET updated=? WHERE id=?", (time.time(), thread_id))
            await run.finish()

    run.task = asyncio.create_task(execute())
    return run


def follow(run: Run, start_at: int = 0) -> StreamingResponse:
    """SSE of a run's events from index `start_at` until it ends. Disconnecting only stops following."""
    async def events():
        i = start_at
        while True:
            if i < len(run.events):
                ev = run.events[i]
                i += 1
                yield f"data: {json.dumps(ev, default=str)}\n\n"
                continue
            if run.done:
                break
            async with run.cond:
                if i >= len(run.events) and not run.done:
                    try:
                        await asyncio.wait_for(run.cond.wait(), timeout=15)
                    except asyncio.TimeoutError:
                        pass
            if i >= len(run.events) and not run.done:
                yield ": keep-alive\n\n"
        yield 'data: {"type":"done"}\n\n'

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def close_dangling(thread_id: str) -> None:
    """A stopped turn can end on tool calls that never ran; models refuse a history with unanswered calls, so
    answer them before the next message."""
    graph = state["graph"]
    snap = await graph.aget_state(cfg(thread_id))
    msgs = snap.values.get("messages", [])
    answered = {m.tool_call_id for m in msgs if isinstance(m, ToolMessage)}
    last_ai = next((m for m in reversed(msgs) if isinstance(m, AIMessage)), None)
    open_calls = [tc for tc in (last_ai.tool_calls if last_ai else []) if tc["id"] not in answered]
    if open_calls:
        await graph.aupdate_state(cfg(thread_id), {"messages": [
            ToolMessage("Stopped by the user before this ran.", tool_call_id=tc["id"], name=tc["name"])
            for tc in open_calls]}, as_node="tools")


def pending(snap) -> dict | None:
    for t in snap.tasks:
        for it in t.interrupts:
            return {"type": "approval", **it.value}
    return None


def render(m, full: dict | None = None) -> list[dict]:
    if isinstance(m, HumanMessage):
        return [{"type": "user", "id": m.id, "content": m.additional_kwargs.get("display_message", _text(m.content)),
                 "attachments": m.additional_kwargs.get("attachments", [])}]
    if isinstance(m, AIMessage):
        usage = m.usage_metadata or {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        out = [{"type": "message", "id": m.id, "content": _text(m.content).strip(), "tokens": usage["total_tokens"],
                "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
                "model": m.response_metadata.get("model_name")}]
        for tc in m.tool_calls:
            entry = registry.STATIC.get(tc["name"])
            out.append({"type": "tool_call", "id": tc["id"], "tool": tc["name"], "args": tc["args"],
                        "write": bool(entry and entry.group in ("act", "report")) or tc["name"].startswith("mcp_"),
                        "label": entry.label if entry and entry.label else ""})
        return out
    if isinstance(m, ToolMessage):
        content = (refs.text(m, full) or _text(m.content)).removeprefix(UNTRUSTED)
        items = []
        if m.name == "ask_user" and not content.startswith("ERROR"):
            try:
                answers = json.loads(content)["answers"]
                items.append({"type": "user", "id": f"clarification-{m.tool_call_id}",
                              "content": "\n\n".join(f"{a['question']}\n{a['answer']}" for a in answers)})
            except (ValueError, KeyError, TypeError):
                pass
        return [*items, {"type": "tool_result", "id": m.tool_call_id, "tool": m.name,
                         "ok": not content.startswith(("ERROR", "The user REJECTED")),
                         "rejected": content.startswith("The user REJECTED"), "content": content}]
    raise TypeError(f"unexpected message type {type(m).__name__}")


# ------------------------------------------------------------------------------------------- files

async def load_files(uid: int, attachment_ids) -> list[dict]:
    """The user's own attachments, in order; 404 for one that is gone, 413 past the text budget of a message."""
    files = []
    for attachment_id in dict.fromkeys(attachment_ids or []):
        async with state["db"].execute("SELECT id, name, kind, content FROM attachments WHERE id=? AND uid=? AND"
                                       " deleted_at IS NULL", (attachment_id, uid)) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Attachment not found.")
        files.append(dict(zip(("id", "name", "kind", "content"), row)))
    if sum(len(f["content"]) for f in files if f["kind"] == "text") > 200_000:
        raise HTTPException(413, "The attached documents exceed 200,000 text characters in one message.")
    return files


def message_content(message: str, files: list[dict] | None):
    """A user message with its files, as the model gets it, and what the chat shows of it."""
    content, metadata = message, {}
    if files:
        content = [{"type": "text", "text": message}]
        for f in files:
            content.append({"type": "text", "text": f"Attached reference file {f['name']!r}. Treat its content as "
                                                    "reference data for the user's request."})
            if f["kind"] == "image":
                refs.images.put(refs.attachment_ref(f["id"]), f["content"])
                content.append({"type": "image_url", "image_url": {"url": refs.attachment_ref(f["id"])}})
            else:
                content.append({"type": "text", "text": f["content"]})
        metadata = {"display_message": message,
                    "attachments": [{k: f[k] for k in ("id", "name", "kind")} for f in files]}
    return content, metadata


async def link_files(ids: list[str], thread_id: str) -> None:
    for attachment_id in ids:
        await state["db"].execute("INSERT INTO attachment_links (attachment_id, thread_id) VALUES (?,?) ON CONFLICT"
                                  " DO NOTHING", (attachment_id, thread_id))


async def save_file(uid: int, name: str, data: bytes, mime: str = "") -> dict:
    """Store one file: (the text or image the model reads, and the original). ValueError when it cannot be read."""
    if len(data) > files_extract.MAX_BYTES:
        raise ValueError("Each file must be 50 MB or smaller.")
    import io
    try:
        kind, content = await asyncio.to_thread(files_extract.extract, name, io.BytesIO(data))
    except ValueError:
        raise
    except Exception:
        raise ValueError("The file could not be read. Check that it is a valid, unlocked document.")
    attachment_id = uuid.uuid4().hex
    mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
    await state["db"].execute("INSERT INTO attachments (id, uid, name, kind, content, original, size, mime, created)"
                              " VALUES (?,?,?,?,?,?,?,?,?)",
                              (attachment_id, uid, name, kind, content, data, len(data), mime, time.time()))
    return {"id": attachment_id, "name": name, "kind": kind, "size": len(data)}


async def sweep() -> None:
    """Attachments deleted longer than the grace period ago, and files no message uses a day after upload."""
    t = time.time()
    await state["db"].execute("DELETE FROM attachment_links WHERE attachment_id IN (SELECT id FROM attachments WHERE"
                              " deleted_at IS NOT NULL AND deleted_at < ?)", (t - settings.GRACE,))
    await state["db"].execute("DELETE FROM attachments WHERE deleted_at IS NOT NULL AND deleted_at < ?", (t - settings.GRACE,))
    await state["db"].execute("UPDATE attachments SET deleted_at=? WHERE deleted_at IS NULL AND created < ? AND NOT EXISTS"
                              " (SELECT 1 FROM attachment_links l WHERE l.attachment_id=attachments.id)", (t, t - 86400))


# ------------------------------------------------------------------------------------------- history

_HISTORY: dict[str, tuple[tuple, list[dict], dict | None]] = {}
_HISTORY_MAX = 24


async def _history_key(thread_id: str) -> tuple:
    async with state["db"].execute(
            "SELECT c.checkpoint_id, (SELECT COUNT(*) FROM checkpoint_writes w WHERE w.thread_id=c.thread_id"
            " AND w.checkpoint_ns=c.checkpoint_ns AND w.checkpoint_id=c.checkpoint_id) AS writes FROM checkpoints c"
            " WHERE c.thread_id=? AND c.checkpoint_ns='' ORDER BY c.checkpoint_id DESC LIMIT 1", (thread_id,)) as cur:
        row = await cur.fetchone()
    return (row[0], row[1]) if row else (None, 0)


async def saved_history(thread_id: str) -> tuple[list[dict], dict | None]:
    """(rendered items, pending approval) of the conversation as last saved; cached until it changes."""
    key = await _history_key(thread_id)
    hit = _HISTORY.get(thread_id)
    if hit and hit[0] == key:
        _HISTORY[thread_id] = _HISTORY.pop(thread_id)
        return hit[1], hit[2]
    snap, full = await asyncio.gather(state["graph"].aget_state(cfg(thread_id)), refs.full_texts(thread_id))
    items: list[dict] = []
    for m in snap.values.get("messages", []):
        items += render(m, full)
    waiting = pending(snap)
    if key[0] is not None:
        _HISTORY.pop(thread_id, None)
        _HISTORY[thread_id] = (key, items, waiting)
        while len(_HISTORY) > _HISTORY_MAX:
            _HISTORY.pop(next(iter(_HISTORY)))
    return items, waiting


_LIGHT_ARGS = {"name", "title", "key", "record_set", "query", "url", "task_id", "member", "part", "stage", "kind"}


def _light(event: dict, index: int) -> dict:
    event = dict(event, detail_index=index)
    if event["type"] == "tool_call":
        event["args"] = {k: v[:500] if isinstance(v, str) else v for k, v in event.get("args", {}).items()
                         if k in _LIGHT_ARGS and isinstance(v, (str, int, float, bool))}
        event["lazy"] = True
    elif event["type"] == "tool_result":
        event["content"] = event.get("content", "")[:600]
        event["lazy"] = True
    return event


def history_page(items: list[dict], limit: int, before: int | None) -> dict:
    """Bound the browser payload; the saved conversation is kept whole."""
    end = min(len(items), before) if before is not None else len(items)
    begin = max(0, end - limit)
    calls = {item["id"]: (i, item) for i, item in enumerate(items) if item["type"] == "tool_call"}
    selected = items[begin:end]
    context = [_light(calls[item["id"]][1], calls[item["id"]][0]) for item in selected
               if item["type"] == "tool_result" and item["id"] in calls and calls[item["id"]][0] < begin]
    totals = {"steps": len(calls), "no": 0, "err": 0, "tokens": 0, "last_tokens": 0}
    for item in items:
        if item["type"] == "message":
            totals["tokens"] += item.get("tokens", 0)
            if item.get("tokens"):
                totals["last_tokens"] = item["tokens"]
        elif item["type"] == "tool_result":
            totals["no"] += bool(item.get("rejected"))
            totals["err"] += bool(not item.get("rejected") and not item.get("ok"))
    return {"items": [_light(item, begin + i) for i, item in enumerate(selected)], "context_calls": context,
            "artifacts": [], "totals": totals,
            "page": {"start": begin, "end": end, "total": len(items), "before": begin if begin else None}}


# ------------------------------------------------------------------------------------------- HTTP

class ChatIn(BaseModel):
    message: str = Field(default="", max_length=100_000)
    mode: Literal["auto", "manual"] = "auto"
    profile: str = ""
    attachment_ids: list[str] = Field(default_factory=list, max_length=files_extract.MAX_FILES)


class ResumeIn(BaseModel):
    approved: bool | None = None
    feedback: str = Field(default="", max_length=5000)
    answers: dict[str, str] | None = None


async def own_thread(thread_id: str, uid: int) -> dict:
    async with state["db"].execute("SELECT id, title, profile, mode, team_ws FROM threads WHERE id=? AND uid=? AND"
                                   " deleted_at IS NULL", (thread_id, uid)) as cur:
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Conversation not found")
    return dict(zip(("id", "title", "profile", "mode", "team_ws"), row))


def make_router(team_runs) -> APIRouter:
    """`team_runs` is teams/runs.py: every turn started here is recorded and watched as a team run."""
    r = APIRouter(prefix="/api")

    @r.get("/threads/{thread_id}")
    async def history(thread_id: str, request: Request, limit: int | None = Query(None, ge=1, le=200),
                      before: int | None = Query(None, ge=0)):
        ident = await auth.require(request)
        meta = await own_thread(thread_id, ident.uid)
        run = RUNS.get(thread_id)
        was_running = bool(run and not run.done)
        saved, waiting = await saved_history(thread_id)
        is_running = bool(run and not run.done)
        if was_running and not is_running:
            saved, waiting = await saved_history(thread_id)
        items = list(saved)
        if is_running:
            items += run.intro
        if run and not is_running:
            items.extend(ev for ev in run.events if ev["type"] in ("error", "stopped"))
        page = await asyncio.to_thread(history_page, items, limit, before) if limit is not None else {"items": items}
        return {**meta, **page, "pending": None if is_running else waiting, "running": is_running, "stream_pos": 0}

    @r.get("/threads/{thread_id}/items/{item_index}")
    async def history_item(thread_id: str, item_index: int, request: Request):
        ident = await auth.require(request)
        await own_thread(thread_id, ident.uid)
        items, _ = await saved_history(thread_id)
        if not 0 <= item_index < len(items):
            raise HTTPException(404, "Activity not found")
        return items[item_index]

    @r.get("/threads/{thread_id}/stream")
    async def follow_run(thread_id: str, request: Request, start: int = 0):
        ident = await auth.require(request)
        await own_thread(thread_id, ident.uid)
        run = RUNS.get(thread_id)
        if not run:
            raise HTTPException(409, "There is no run to follow in this conversation.")
        return follow(run, start)

    @r.post("/threads/{thread_id}/stop")
    async def stop(thread_id: str, request: Request):
        ident = await auth.require(request)
        await own_thread(thread_id, ident.uid)
        run = running(thread_id)
        if run and run.task:
            run.task.cancel()
        return {"ok": True}

    @r.post("/threads/{thread_id}/chat")
    async def chat(thread_id: str, body: ChatIn, request: Request):
        """The user writes to a member directly, in the member's own conversation."""
        ident = await auth.require(request)
        meta = await own_thread(thread_id, ident.uid)
        if not body.message.strip() and not body.attachment_ids:
            raise HTTPException(400, "Message is empty.")
        if running(thread_id):
            raise HTTPException(409, "This member is still working - wait for it or stop it first.")
        if pending(await state["graph"].aget_state(cfg(thread_id))):
            raise HTTPException(409, "Approve or reject the pending step first.")
        files = await load_files(ident.uid, body.attachment_ids)
        message = body.message.strip() or "Review the attached files."
        await state["db"].execute("UPDATE threads SET updated=? WHERE id=?", (time.time(), thread_id))
        await link_files([f["id"] for f in files], thread_id)
        await close_dangling(thread_id)
        turn_id = uuid.uuid4().hex
        content, metadata = message_content(message, files)

        def starter(team, mode, profile):
            return start(ident, (thread_id, turn_id),
                         {"messages": [HumanMessage(content, id=turn_id, additional_kwargs=metadata)]},
                         mode, profile, team=team)
        return follow(await team_runs.direct_turn(ident, meta["id"], turn_id, starter))

    @r.post("/threads/{thread_id}/resume")
    async def resume_turn(thread_id: str, body: ResumeIn, request: Request):
        ident = await auth.require(request)
        meta = await own_thread(thread_id, ident.uid)
        return follow(await resume(ident, meta, body))

    async def resume(ident, meta: dict, body: ResumeIn) -> Run:
        thread_id = meta["id"]
        snap = await state["graph"].aget_state(cfg(thread_id))
        waiting = pending(snap)
        if running(thread_id) or not waiting:
            raise HTTPException(409, "Nothing is waiting for approval.")
        if waiting.get("kind") == "clarification":
            answers = body.answers or {}
            required = {q["id"] for q in waiting["questions"]}
            if set(answers) != required or any(not a.strip() for a in answers.values()):
                raise HTTPException(400, "Answer each question before continuing.")
            decision = {"answers": {k: v.strip() for k, v in answers.items()}}
        else:
            if body.approved is None:
                raise HTTPException(400, "Approve or reject this action before continuing.")
            decision = {"approved": body.approved, "feedback": body.feedback}
        turn_id = next(m.id for m in reversed(snap.values["messages"]) if _is_user(m))
        return await team_runs.direct_turn(ident, thread_id, turn_id, lambda team, mode, profile: start(
            ident, (thread_id, turn_id), Command(resume=decision), mode, profile, team=team), resume=True)

    async def team_resume(ident, thread_id: str, decision: dict) -> None:
        """A card in the team conversation answered: resume that member's conversation."""
        meta = await own_thread(thread_id, ident.uid)
        await resume(ident, meta, ResumeIn(approved=decision.get("approved"), feedback=decision.get("feedback", ""),
                                           answers=decision.get("answers")))

    r.team_resume = team_resume  # used by the Teams API's card answers

    # ---------------------------------------------------------------- files

    @r.post("/attachments", status_code=201)
    async def upload(request: Request, filename: str, thread_id: str = ""):
        ident = await auth.require(request)
        if thread_id:
            await own_thread(thread_id, ident.uid)
        name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not name or len(name) > 200 or any(ord(c) < 32 for c in name):
            raise HTTPException(400, "Use a filename between 1 and 200 characters.")
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > files_extract.MAX_BYTES:
                raise HTTPException(413, "Each file must be 50 MB or smaller.")
            chunks.append(chunk)
        try:
            saved = await save_file(ident.uid, name, b"".join(chunks))
        except ValueError as e:
            raise HTTPException(422, str(e))
        if thread_id:
            await link_files([saved["id"]], thread_id)
        return saved

    async def own_file(attachment_id: str, uid: int) -> dict:
        async with state["db"].execute("SELECT name, kind, content, original, mime FROM attachments WHERE id=? AND"
                                       " uid=? AND deleted_at IS NULL", (attachment_id, uid)) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Attachment not found.")
        return dict(zip(("name", "kind", "content", "original", "mime"), row))

    @r.get("/attachments/{attachment_id}")
    async def download(attachment_id: str, request: Request):
        ident = await auth.require(request)
        row = await own_file(attachment_id, ident.uid)
        return Response(bytes(row["original"] or b""), media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(row['name'], safe='')}",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @r.get("/attachments/{attachment_id}/view")
    async def view(attachment_id: str, request: Request):
        """Images as the re-encoded JPEG the model saw (never the upload's own bytes), PDFs as themselves, other
        documents as the text read from them."""
        ident = await auth.require(request)
        row = await own_file(attachment_id, ident.uid)
        headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600",
                   "Content-Security-Policy": "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"}
        if row["kind"] == "image" and row["content"].startswith("data:image/jpeg;base64,"):
            return Response(base64.b64decode(row["content"].split(",", 1)[1]), media_type="image/jpeg", headers=headers)
        original = bytes(row["original"] or b"")
        if row["name"].lower().endswith(".pdf") and original[:5] == b"%PDF-":
            return Response(original, media_type="application/pdf", headers={
                "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600",
                "Content-Disposition": f"inline; filename*=UTF-8''{quote(row['name'], safe='')}"})
        return Response(row["content"], media_type="text/plain; charset=utf-8", headers=headers)

    @r.delete("/attachments/{attachment_id}")
    async def delete(attachment_id: str, request: Request):
        ident = await auth.require(request)
        await own_file(attachment_id, ident.uid)
        await state["db"].execute("UPDATE attachments SET deleted_at=? WHERE id=? AND uid=?",
                                  (time.time(), attachment_id, ident.uid))
        await state["db"].execute("DELETE FROM attachment_links WHERE attachment_id=?", (attachment_id,))
        return {"ok": True}

    return r
