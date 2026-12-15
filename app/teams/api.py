"""Teams HTTP API under /api/teams. Each screen is one request and one query; live changes come through the
/api/teams/events stream, so the page never polls."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .. import auth, records, settings, vault
from ..tools import api_packs, mcp_client, packs, registry
from . import events, permissions, runs, store, triggers

log = logging.getLogger("agent_teams.api")


class CreateIn(BaseModel):
    goal: str = Field(default="", max_length=8000)
    mode: Literal["auto", "manual"] = "auto"  # changed later in the workspace's settings
    attachment_ids: list[str] = Field(default_factory=list, max_length=5)
    # True: the setup steps come first (tools, connectors, schedules) and nothing runs until the user asks the
    # Leader for its proposal and then starts the team. False: the Leader starts on the goal at once.
    setup: bool = True


class WorkspaceIn(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    mode: Literal["auto", "manual"] | None = None
    max_runs: int | None = Field(default=None, ge=1, le=store.MAX_RUNS_LIMIT)
    paused: bool | None = None
    remote: bool | None = None  # Remote control (WhatsApp) for this workspace; needs a linked phone


class MessageIn(BaseModel):
    text: str = Field(default="", max_length=20000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=5)


FILES_ONLY = "Read the attached files: they describe the goal."


class MemberIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    role: str = Field(default="", max_length=300)
    instructions: str = Field(default="", max_length=4000)
    model: str = ""
    groups: list[str] = Field(default_factory=lambda: ["read"])


class MemberPatch(BaseModel):
    role: str | None = Field(default=None, max_length=300)
    instructions: str | None = Field(default=None, max_length=4000)
    model: str | None = None
    groups: list[str] | None = None


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    expected_output: str = ""
    acceptance: list[str] = Field(default_factory=list)
    assignee_id: int | None = None
    depends_on: list[int] = Field(default_factory=list)
    parent_id: int | None = None
    priority: int = 2


class TaskPatch(BaseModel):
    status: str | None = None
    assignee_id: int | None = None
    unassign: bool = False
    depends_on: list[int] | None = None


class DecideIn(BaseModel):
    approve: bool | None = None
    note: str = Field(default="", max_length=2000)
    answers: dict[str, str] | None = None
    add: list[MemberIn] | None = None  # a team card's members as the user edited them
    fields: list[dict] | None = None  # a record set card's fields as the user edited them
    name: str | None = Field(default=None, max_length=80)
    jobs: list[dict] | None = None  # a jobs card's ongoing jobs as the user edited them
    kickoff: list[dict] | None = None  # and its first-run tasks


class PackIn(BaseModel):
    enabled: bool


class RuleIn(BaseModel):
    tool: str = Field(min_length=1, max_length=120)  # a tool's name, or "*" for every act tool without its own rule
    rule: Literal["ask", "allow", "block"] | None = None  # None: the tool follows the default again


HOOKS: dict = {}  # main.py's hooks, set by make_router; used by the shared functions below and remote.py


def profile_ok(name: str, fallback: str) -> str:
    return name if name in HOOKS["profiles"] else fallback


async def user_message(ws: dict, lead: dict, text: str, files: list[dict], via: str = "") -> dict:
    """The user's message in the conversation, and a run for the Leader that carries the files.
    `via` names where it came from when not the page ("WhatsApp")."""
    ref = {"attachments": [{k: f[k] for k in ("id", "name", "kind")} for f in files]} if files else None
    if via:
        ref = {**(ref or {}), "via": via}
    msg = await store.post(ws["id"], "you", "user", text, ref, touch=True)
    if files:
        await HOOKS["link"]([f["id"] for f in files], lead["thread_id"])  # kept as long as the Leader's session
    await runs.enqueue(ws, lead, "chat", text, files=[f["id"] for f in files] or None)
    return msg


async def stop_workspace(ws: dict, by: str = "you") -> list[str]:
    """Stop everything at once: every member's running turn ends now, and nothing new starts until
    start_workspace. Queued work and open cards stay as they are. Returns who was stopped."""
    await store.update_workspace(ws["id"], paused=True)
    stopped = []
    for m in await store.members(ws["id"], active=False):
        run = HOOKS["running"](m["thread_id"])
        if run and run.task and not run.task.done():
            run.task.cancel()
            stopped.append(m["name"])
    await store.event(ws["id"], "workspace", "stopped all work" + (f" ({', '.join(stopped)})" if stopped else ""), by)
    runs.publish_ws(ws, "workspace")
    return stopped


async def start_workspace(ws: dict, by: str = "you") -> int:
    """Start again after stop_workspace: queued work runs, tasks whose turn was stopped start over from their
    member's last saved step, and the Leader is told. Returns how many tasks were started again."""
    await store.update_workspace(ws["id"], paused=False)
    again = await store.rows(
        "UPDATE team_tasks t SET status='ready' WHERE t.workspace_id=? AND t.status IN ('in_progress', 'ready')"
        " AND t.assignee_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM team_runs r WHERE r.task_id=t.id AND r.status"
        " IN ('queued', 'running', 'waiting')) RETURNING *", (ws["id"],))
    for t in again:
        m = await store.member(t["assignee_id"])
        if not m["removed_at"]:
            await runs.enqueue(ws, m, "task", task_id=t["id"])
    await store.event(ws["id"], "workspace", "started work again", by)
    await runs.notify_lead(ws, "The user stopped all work and has now started it again"
                           + (f"; {len(again)} task(s) whose turn was stopped start over" if again else "")
                           + ". Check where things stand and continue.")
    runs.publish_ws(ws, "workspace")
    runs.poke()
    return len(again)


async def decide_card(ctx, ws: dict, a: dict, *, approve: bool | None = None, note: str = "",
                      answers: dict[str, str] | None = None, add: list[dict] | None = None, via: str = "",
                      fields: list[dict] | None = None, name: str | None = None, jobs: list[dict] | None = None,
                      kickoff: list[dict] | None = None) -> str:
    """Answer an open card, from the page or from WhatsApp (`via`); returns what was done ("approved",
    "rejected" or "answered"). A card that does not take this answer raises store.Refused; resuming a member's
    conversation can raise HTTPException."""
    if a["status"] != "open":
        raise store.Refused("This card was already answered.")
    kind, d = a["kind"], a["detail"]
    workspace_id = ws["id"]
    if kind in ("approval", "clarification"):
        m = await store.member(a["member_id"], workspace_id)
        if kind == "clarification":
            if not answers:
                raise store.Refused("Answer each question before continuing.")
            decision = {"answers": answers}
        else:
            if approve is None:
                raise store.Refused("Approve or reject.")
            decision = {"approved": approve, "feedback": note, "by": f"you via {via}" if via else "you"}
        await HOOKS["resume"](ctx, m["thread_id"], decision)
        return "answered" if kind == "clarification" else "approved" if approve else "rejected"
    if approve is None:
        raise store.Refused("Approve or reject.")
    if kind == "records" and approve:  # checked before the card closes: a bad edit leaves the card open
        plan = {**d, **({"fields": records.clean_fields(fields)} if fields is not None else {}),
                **({"name": name.strip()} if name and name.strip() else {})}
        if await store.one("SELECT 1 AS x FROM record_sets WHERE workspace_id=? AND slug=? AND archived_at IS NULL",
                           (workspace_id, records.slugify(plan["name"]))):
            raise store.Refused(f"There is already a record set named {plan['name']!r}; change the name.")
    if kind == "jobs" and approve:  # checked before the card closes: members and triggers must exist
        work = await triggers.check_plan(ws, jobs if jobs is not None else d.get("jobs", []),
                                         kickoff if kickoff is not None else d.get("kickoff", []))
    if not await store.close_approval(a["id"], "approved" if approve else "rejected", note,
                                      by=f"you via {via}" if via else "you"):
        raise store.Refused("This card was already answered.")
    note_text = f" Their note: {note}" if note.strip() else ""
    verdict = "approved" if approve else "rejected"
    live = ws.get("phase", "live") == "live"
    if kind == "team":
        outcome = await _apply_team(ws, d, add) if approve else "nothing changed"
        nxt = (" Now plan the work as tasks for the team." if live else
               " Now propose the ongoing jobs and the first run with team_propose_jobs if you have not; the team"
               " starts when the user presses Start.")
        await runs.notify_lead(ws, f"The user {verdict} your team proposal: {outcome}.{note_text}" + (nxt if approve else ""))
    elif kind == "jobs":
        if approve:
            outcome = await triggers.apply_plan(ws, *work, by=a["requested_by"])
            await runs.notify_lead(ws, f"The user approved the work: {outcome}.{note_text}"
                                   + ("" if live else " It starts when the user presses Start; finish with team_reply."))
        else:
            await runs.notify_lead(ws, f"The user rejected the proposed work.{note_text}")
    elif kind == "context":
        await store.decide_context(workspace_id, d["part"], d["version"], approve)
        await runs.notify_lead(ws, f"The user {verdict} {d['part']} v{d['version']}.{note_text}")
    elif kind == "artifact":
        await store.set_artifact_status(workspace_id, d["key"], d["version"], verdict)
        await runs.notify_lead(ws, f"The user {verdict} the artifact {d['key']} v{d['version']}.{note_text}")
    elif kind == "decision":
        await store.run("UPDATE team_decisions SET status=? WHERE id=?",
                        ("accepted" if approve else "rejected", d["decision_id"]))
        await runs.notify_lead(ws, f"The user {verdict} the decision: {a['summary']}.{note_text}")
    elif kind == "records":
        if approve:
            s = await records.create_set(workspace_id, plan["name"], plan["fields"], a["requested_by"],
                                         plan.get("description", ""), plan.get("key_field"))
            runs.publish_ws(ws, "records", set=s["slug"])
            await runs.notify_lead(ws, f"The user approved the record set {s['slug']} with fields "
                                       f"{', '.join(f['name'] + ' (' + f['type'] + ')' for f in s['fields'])}.{note_text}"
                                       " Tell the members who save results to use it.")
        else:
            await runs.notify_lead(ws, f"The user rejected the record set {d['name']}.{note_text}")
    elif kind == "change":
        await runs.notify_lead(ws, f"The user {verdict} the change: {d['change']}.{note_text}"
                               + (" Replan now: update or cancel the affected tasks and add new ones."
                                  if approve else ""))
    line = await store.post(workspace_id, "you", "note", f"You {verdict}{' via ' + via if via else ''}: {a['summary']}"
                            + (f" · {note}" if note_text else ""), {"approval": a["id"]})
    runs.publish_ws(ws, "message", message=line)
    runs.publish_ws(ws, "approvals")
    return verdict


async def new_workspace(uid: int, goal: str, mode: str = "auto", files: list[dict] | None = None, *,
                        named: str | None = None, via: str = "", setup: bool = False) -> tuple[dict, dict]:
    """A workspace with its Leader, briefed with the goal; its title comes a moment later (through the stream).
    With `setup`, the Leader's run waits in the queue until the user asks for its proposal (propose)."""
    ws = await store.create_workspace(uid, goal, mode, phase="setup" if setup else "live")
    lead = await store.add_member(ws, "Leader", "Team leader: plans, assigns and reports", HOOKS["default_profile"],
                                  permissions.LEAD_GROUPS, origin="workspace", is_lead=True)
    msg = await user_message(ws, lead, goal, files or [], via=via)
    asyncio.create_task(_name(ws, named or goal))
    runs.publish_ws(ws, "workspace")
    return ws, msg


SETUP_DONE = ("The user finished setting up this workspace and asks for your proposal: the team, the ongoing jobs "
              "and the first run (the setup is in your instructions). Nothing runs until they press Start.")


async def propose(ws: dict, via: str = "") -> None:
    """Setup is done: the Leader drafts the team, the ongoing jobs and the first run (it may be asked again)."""
    if ws.get("phase", "live") == "live":
        raise store.Refused("The team is already started; message the Leader to change it.")
    again = ws["phase"] == "proposing"
    await store.update_workspace(ws["id"], phase="proposing")
    ws = {**ws, "phase": "proposing"}
    await runs.enqueue(ws, await store.lead_ref(ws["id"]), "chat",
                       ("The user changed the setup and asks for your proposal again. " if again else "") + SETUP_DONE)
    line = await store.post(ws["id"], "you", "note", "You asked the Leader for its proposal"
                            + (" again" if again else "") + (f" via {via}" if via else ""), None, touch=True)
    runs.publish_ws(ws, "message", message=line)
    await store.event(ws["id"], "workspace", "asked the Leader for its proposal", "you")
    runs.publish_ws(ws, "workspace")
    runs.poke()


async def start_team(ws: dict, by: str = "you") -> dict:
    """The user presses Start: the members' first-run tasks run, approved jobs become active, schedules count
    from now. Refused while a team or jobs card is still open, or while the team is only the Leader."""
    if ws.get("phase", "live") == "live":
        raise store.Refused("The team is already started.")
    waiting = await store.rows("SELECT kind FROM team_approvals WHERE workspace_id=? AND status='open' AND kind IN"
                               " ('team', 'jobs')", (ws["id"],))
    if waiting:
        raise store.Refused("Answer the open " + " and ".join(sorted({"team" if w["kind"] == "team" else "work"
                                                                     for w in waiting})) + " card first.")
    if not [m for m in await store.members(ws["id"]) if not m["is_lead"]]:
        raise store.Refused("The team is only the Leader so far: ask the Leader for a team, or add a member, first.")
    await store.update_workspace(ws["id"], phase="live")
    ws = {**ws, "phase": "live"}
    jobs = await triggers.on_start(ws)
    tasks = (await store.one("SELECT COUNT(*) AS n FROM team_tasks WHERE workspace_id=? AND status NOT IN ('done',"
                             " 'cancelled')", (ws["id"],)))["n"]
    await store.event(ws["id"], "workspace", "started the team", by)
    line = await store.post(ws["id"], "you", "note", "You started the team"
                            + (f": {tasks} first-run task{'s' if tasks != 1 else ''}" if tasks else "")
                            + (f", {jobs} ongoing job{'s' if jobs != 1 else ''}" if jobs else ""), None, touch=True)
    runs.publish_ws(ws, "message", message=line)
    await runs.notify_lead(ws, f"The user started the team. {tasks} first-run task(s) start now; {jobs} ongoing job(s)"
                               " are active and run when their connectors or schedules fire (you hear of notable"
                               " reports and failures). Follow the first run and report to the user when it is checked.")
    runs.publish_ws(ws, "workspace")
    runs.poke()
    return {"tasks": tasks, "jobs": jobs}


def _named_from(files: list[dict]) -> str:
    """A goal given only as files is named from their start."""
    text = "\n".join(f["content"][:1500] for f in files if f["kind"] == "text")
    return text or ", ".join(f["name"] for f in files)


async def _name(ws: dict, goal: str) -> None:
    try:
        title = await HOOKS["title"](goal)
        title = re.sub(r"[\"'`*#]", "", title).strip().split("\n")[0][:60]
        if title:
            await store.run("UPDATE team_workspaces SET title=?, title_by='ai' WHERE id=? AND title_by='goal'",
                            (title, ws["id"]))
            await store.run("UPDATE threads SET title=? || ' · ' || (SELECT name FROM team_members m WHERE"
                            " m.thread_id=threads.id) WHERE team_ws=?", (title, ws["id"]))
            runs.publish_ws(ws, "workspace")
    except Exception:
        log.exception("naming workspace %s failed", ws["id"])


async def connected_tools(workspace_id: str) -> list:
    """The workspace's own tools: its MCP servers' and its API packs'."""
    return [*await mcp_client.for_workspace(workspace_id), *await api_packs.for_workspace(workspace_id)]


async def workspace_tools(workspace_id: str) -> list:
    """Registry entries this workspace's members can be given: built-in, tool packs on here, its own tools."""
    on = await packs.enabled(workspace_id)
    static = [e for e in registry.STATIC.values() if not e.source.startswith("pack:") or e.source.split(":", 1)[1] in on]
    return [*static, *await connected_tools(workspace_id)]


async def act_tools(workspace_id: str) -> list[dict]:
    """The tools that act outside this app, each with its rule: [{name, label, risk, rule, own}]."""
    rules = await store.action_rules(workspace_id)
    return [{"name": e.name, "label": e.label or e.name, "risk": e.risk, "rule": store.rule_for(rules, e.name),
             "own": e.name in rules} for e in await workspace_tools(workspace_id) if e.group == "act"]


RULE_WORDS = {"ask": "asks you each time", "allow": "runs without asking", "block": "is never used"}


async def set_rule(ws: dict, tool: str, rule: str | None, via: str = "") -> str:
    """Set a workspace's rule for one act tool or the default ("*"); returns what changed, in words."""
    tools = await act_tools(ws["id"])
    if tool != "*":
        found = next((t for t in tools if t["name"] == tool), None)
        if not found:
            raise store.Refused(f"{tool} is not a tool that acts outside this app in this workspace.")
        label = found["label"]
    else:
        if rule is None:
            raise store.Refused("The default rule cannot be removed; set ask, allow or block.")
        label = "every other outside action"
    await store.set_action_rule(ws["id"], tool, rule)
    text = f"{label} {RULE_WORDS[rule]}" if rule else f"{label} follows the default rule again"
    await store.event(ws["id"], "rules", text + (f" (via {via})" if via else ""), "you")
    runs.publish_ws(ws, "workspace")
    return text


async def _apply_team(ws: dict, d: dict, add: list[dict] | None) -> str:
    plan = add if add is not None else d.get("add", [])
    added, removed = [], []
    for item in plan:
        try:
            m = await store.add_member(ws, item["name"], item.get("role", ""),
                                       profile_ok(item.get("model", ""), HOOKS["default_profile"]),
                                       permissions.clean_groups(item.get("groups")),
                                       instructions=item.get("instructions", ""), origin="proposed by Leader")
            added.append(f"{m['name']} ({m['role']})")
        except store.Refused as e:
            added.append(f"not {item.get('name')}: {e}")
    for name in d.get("remove", []):
        try:
            m = await store.member_named(ws["id"], name)
            if not m["is_lead"]:
                await store.remove_member(m["id"])
                removed.append(m["name"])
        except store.Refused:
            pass
    runs.publish_ws(ws, "member")
    return "; ".join(filter(None, [f"added {', '.join(added)}" if added else "",
                                   f"removed {', '.join(removed)}" if removed else ""])) or "no change"


def make_router(hooks: dict) -> APIRouter:
    r = APIRouter(prefix="/api/teams")
    HOOKS.update(hooks)

    async def who(request: Request) -> auth.Identity:
        return await auth.require(request)

    async def mine(request: Request, workspace_id: str):
        ctx = await who(request)
        try:
            ws = await store.workspace(workspace_id, ctx.uid)
        except LookupError:
            raise HTTPException(404, "Workspace not found")
        return ctx, ws

    def refused(e: Exception) -> HTTPException:
        return HTTPException(400, str(e))

    # ---------------------------------------------------------------- reads

    @r.get("/meta")
    async def meta(request: Request):
        await who(request)
        return {"groups": [{"id": g, "label": permissions.GROUP_LABEL[g], "hint": permissions.GROUP_HINT[g]}
                           for g in permissions.GROUPS],
                "roles": [{"name": n, "role": v[0], "groups": v[1]} for n, v in permissions.ROLE_IDEAS.items()],
                "stages": [{"id": s, "label": store.STAGE_LABEL[s]} for s in store.STAGES],
                "profiles": [{"id": p, "label": hooks["profile_label"](p)} for p in hooks["profiles"]],
                "default_profile": hooks["default_profile"], "small_profile": hooks["small_profile"],
                "max_runs": store.MAX_RUNS_LIMIT, "record_types": records.TYPES}
    @r.get("/workspaces")
    async def listing(request: Request):
        ctx = await who(request)
        return await store.listing(ctx.uid)

    @r.get("/workspaces/{workspace_id}")
    async def view(workspace_id: str, request: Request):
        ctx = await who(request)
        out = await store.workspace_view(workspace_id, ctx.uid)
        if not out:
            raise HTTPException(404, "Workspace not found")
        out["acts"] = await act_tools(workspace_id)  # outside actions and their rules (Overview)
        out["default_rule"] = (await store.action_rules(workspace_id)).get("*", "ask")
        live = {m["id"] for m in out["members"] if hooks["running"](m["thread_id"])}
        for m in out["members"]:
            m["live"] = m["id"] in live
        return out

    @r.get("/events")
    async def stream(request: Request):
        ctx = await who(request)
        return StreamingResponse(events.stream(ctx.uid),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @r.get("/workspaces/{workspace_id}/messages")
    async def older(workspace_id: str, request: Request, before: int | None = None, task_id: int | None = None):
        await mine(request, workspace_id)
        return await store.messages(workspace_id, before=before, task_id=task_id)

    @r.get("/workspaces/{workspace_id}/tasks/{task_id}")
    async def task_detail(workspace_id: str, task_id: int, request: Request):
        await mine(request, workspace_id)
        try:
            t = await store.task(task_id, workspace_id)
        except store.Refused as e:
            raise HTTPException(404, str(e))
        t["comments"] = await store.messages(workspace_id, task_id=task_id, limit=50)
        t["runs"] = await store.rows("SELECT id, member_id, status, attempt, tokens, steps, error, started, ended, thread_id"
                                     " FROM team_runs WHERE task_id=? ORDER BY id DESC LIMIT 20", (task_id,))
        t["subtasks"] = await store.rows("SELECT id, num, title, status, assignee_id FROM team_tasks WHERE parent_id=?"
                                         " ORDER BY id", (task_id,))
        return t

    @r.get("/workspaces/{workspace_id}/artifacts/{key}")
    async def artifact(workspace_id: str, key: str, request: Request):
        await mine(request, workspace_id)
        return await store.artifact_versions(workspace_id, key)

    @r.get("/workspaces/{workspace_id}/activity")
    async def activity(workspace_id: str, request: Request, member: str | None = None, type: str | None = None,
                       before: int | None = None):
        await mine(request, workspace_id)
        return await store.activity(workspace_id, member, type, before=before)

    @r.get("/workspaces/{workspace_id}/runs/{run_id}")
    async def run_detail(workspace_id: str, run_id: int, request: Request):
        await mine(request, workspace_id)
        row = await store.one("SELECT * FROM team_runs WHERE id=? AND workspace_id=?", (run_id, workspace_id))
        if not row:
            raise HTTPException(404, "Run not found")
        row.pop("input", None)
        return row

    @r.get("/workspaces/{workspace_id}/actions")
    async def actions(workspace_id: str, request: Request, member_id: int | None = None, before: int | None = None,
                      limit: int = 100):
        """One page of the action log, newest first: every call of a tool that acts outside this app."""
        await mine(request, workspace_id)
        return await store.actions(workspace_id, member_id, before, limit)

    @r.get("/workspaces/{workspace_id}/tools")
    async def tools(workspace_id: str, request: Request):
        """What this workspace's members can be given (built-in, tool packs on here, its MCP servers and API
        packs), the act tools with their rules, and the workspace's own servers, API packs and tool packs."""
        ctx, _ = await mine(request, workspace_id)
        rules = await store.action_rules(workspace_id)
        return {"tools": registry.catalog(await workspace_tools(workspace_id)),
                "acts": await act_tools(workspace_id), "default_rule": rules.get("*", "ask"),
                "servers": await mcp_client.servers(workspace_id), "apis": await api_packs.listing(workspace_id),
                "packs": await packs.listing(workspace_id),
                "can": {"stdio": settings.MCP_STDIO_ENABLED and ctx.is_owner, "seal": vault.can_seal()}}

    async def tools_changed(ws: dict, text: str) -> None:
        mcp_client.forget(ws["id"])
        await store.event(ws["id"], "tools", text, "you")
        if ws.get("phase", "live") == "live":  # in setup the Leader reads the tools when asked for its proposal
            await runs.notify_lead(ws, f"The user changed the workspace's tools: {text}. Members with the read or act"
                                       " group can use the tools of their groups.")
        runs.publish_ws(ws, "workspace")

    def bad(e: Exception) -> HTTPException:
        return HTTPException(404 if isinstance(e, LookupError) else 400, str(e))

    @r.post("/workspaces/{workspace_id}/servers", status_code=201)
    async def add_server(workspace_id: str, body: dict, request: Request):
        ctx, ws = await mine(request, workspace_id)
        try:
            out = await mcp_client.save(body, ctx.uid, workspace_id, local_ok=ctx.is_owner)
        except (ValueError, LookupError) as e:
            raise bad(e)
        await tools_changed(ws, f"added the MCP server {out['name']} ({len(out['tools'])} tools)")
        return out

    @r.patch("/workspaces/{workspace_id}/servers/{server_id}")
    async def change_server(workspace_id: str, server_id: int, body: dict, request: Request):
        ctx, ws = await mine(request, workspace_id)
        try:
            out = await mcp_client.save(body, ctx.uid, workspace_id, server_id, local_ok=ctx.is_owner)
        except (ValueError, LookupError) as e:
            raise bad(e)
        await tools_changed(ws, f"changed the MCP server {out['name']}" + ("" if out["enabled"] else " (off)"))
        return out

    @r.post("/workspaces/{workspace_id}/servers/{server_id}/refresh")
    async def refresh_server(workspace_id: str, server_id: int, request: Request):
        _, ws = await mine(request, workspace_id)
        if not await mcp_client.owned(workspace_id, server_id):
            raise HTTPException(404, "Server not found")
        return await mcp_client.refresh(server_id)

    @r.delete("/workspaces/{workspace_id}/servers/{server_id}")
    async def delete_server(workspace_id: str, server_id: int, request: Request):
        _, ws = await mine(request, workspace_id)
        found = [x for x in await mcp_client.servers(workspace_id) if x["id"] == server_id]
        if not found:
            raise HTTPException(404, "Server not found")
        await mcp_client.delete(workspace_id, server_id)
        await tools_changed(ws, f"removed the MCP server {found[0]['name']}")
        return {"ok": True}

    @r.post("/workspaces/{workspace_id}/apis", status_code=201)
    async def add_api(workspace_id: str, body: dict, request: Request):
        ctx, ws = await mine(request, workspace_id)
        try:
            out = await api_packs.save(body, ctx.uid, workspace_id)
        except (ValueError, LookupError, TypeError) as e:
            raise bad(e)
        await tools_changed(ws, f"added the API pack {out['name']} ({len(out['endpoints'])} endpoints)")
        return out

    @r.patch("/workspaces/{workspace_id}/apis/{pack_id}")
    async def change_api(workspace_id: str, pack_id: int, body: dict, request: Request):
        ctx, ws = await mine(request, workspace_id)
        try:
            out = await api_packs.save(body, ctx.uid, workspace_id, pack_id)
        except (ValueError, LookupError, TypeError) as e:
            raise bad(e)
        await tools_changed(ws, f"changed the API pack {out['name']}" + ("" if out["enabled"] else " (off)"))
        return out

    @r.delete("/workspaces/{workspace_id}/apis/{pack_id}")
    async def delete_api(workspace_id: str, pack_id: int, request: Request):
        _, ws = await mine(request, workspace_id)
        found = [x for x in await api_packs.listing(workspace_id) if x["id"] == pack_id]
        if not found:
            raise HTTPException(404, "API pack not found")
        await api_packs.delete(workspace_id, pack_id)
        await tools_changed(ws, f"removed the API pack {found[0]['name']}")
        return {"ok": True}

    @r.put("/workspaces/{workspace_id}/packs/{name}")
    async def set_pack(workspace_id: str, name: str, body: PackIn, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            await packs.set_enabled(workspace_id, name, body.enabled)
        except ValueError as e:
            raise HTTPException(404, str(e))
        await tools_changed(ws, f"turned the tool pack {name} {'on' if body.enabled else 'off'}")
        return {"ok": True}

    @r.put("/workspaces/{workspace_id}/rules")
    async def set_rule_api(workspace_id: str, body: RuleIn, request: Request):
        """How one tool that acts outside this app is treated here: ask, allow, block (or None: the default)."""
        _, ws = await mine(request, workspace_id)
        try:
            return {"ok": True, "text": await set_rule(ws, body.tool, body.rule)}
        except store.Refused as e:
            raise HTTPException(400, str(e))

    # ---------------------------------------------------------------- workspaces

    @r.post("/workspaces", status_code=201)
    async def create(body: CreateIn, request: Request):
        ctx = await who(request)
        files = await attached(ctx.uid, body.attachment_ids)
        goal = body.goal.strip() or (files and FILES_ONLY)
        if not goal:
            raise HTTPException(422, "Describe the goal or attach a file.")
        ws, msg = await new_workspace(ctx.uid, goal, body.mode, files, named=goal if body.goal.strip() else _named_from(files),
                                      setup=body.setup)
        return {"id": ws["id"], "title": ws["title"], "phase": ws["phase"], "message": msg}

    @r.post("/workspaces/{workspace_id}/propose")
    async def ask_leader(workspace_id: str, request: Request):
        """Setup is done: the Leader proposes the team, the ongoing jobs and the first run."""
        _, ws = await mine(request, workspace_id)
        try:
            await propose(ws)
        except store.Refused as e:
            raise refused(e)
        return {"ok": True}

    @r.post("/workspaces/{workspace_id}/start")
    async def start(workspace_id: str, request: Request):
        """Start the team: nothing but the Leader's proposal runs before this."""
        _, ws = await mine(request, workspace_id)
        try:
            return {"ok": True, **await start_team(ws)}
        except store.Refused as e:
            raise refused(e)

    async def attached(uid: int, ids: list[str]) -> list[dict]:
        return await hooks["files"](uid, ids) if ids else []

    @r.patch("/workspaces/{workspace_id}")
    async def patch(workspace_id: str, body: WorkspaceIn, request: Request):
        _, ws = await mine(request, workspace_id)
        if body.remote is not None:
            await hooks["remote_switch"](ws, body.remote)  # refuses when no phone is linked
        if body.paused is not None and bool(body.paused) != bool(ws["paused"]):
            await (stop_workspace(ws) if body.paused else start_workspace(ws))
        await store.update_workspace(workspace_id, title=body.title.strip() if body.title else None,
                                     title_by="user" if body.title else None, mode=body.mode,
                                     max_runs=body.max_runs)
        if body.mode:
            await store.run("UPDATE threads SET mode=? WHERE team_ws=?", (body.mode, workspace_id))
        runs.publish_ws(ws, "workspace")
        runs.poke()
        return {"ok": True}

    @r.delete("/workspaces/{workspace_id}")
    async def delete(workspace_id: str, request: Request):
        _, ws = await mine(request, workspace_id)
        t = time.time()
        for m in await store.members(workspace_id, active=False):
            run = hooks["running"](m["thread_id"])
            if run and run.task:
                run.task.cancel()
        await store.run("UPDATE team_runs SET status='cancelled', ended=? WHERE workspace_id=? AND status IN"
                        " ('queued', 'waiting')", (t, workspace_id))
        await store.run("UPDATE team_workspaces SET deleted_at=? WHERE id=?", (t, workspace_id))
        # The members' sessions go the way of any deleted session: restorable for the grace period, then swept.
        await store.run("UPDATE threads SET deleted_at=? WHERE team_ws=? AND deleted_at IS NULL", (t, workspace_id))
        runs.publish_ws(ws, "deleted")
        return {"ok": True, "restorable_until": t + hooks["grace"]}

    @r.post("/workspaces/{workspace_id}/restore")
    async def restore(workspace_id: str, request: Request):
        ctx = await who(request)
        w = await store.one("UPDATE team_workspaces SET deleted_at=NULL WHERE id=? AND uid=? AND deleted_at > ?"
                            " RETURNING id, deleted_at", (workspace_id, ctx.uid, time.time() - hooks["grace"]))
        if not w:
            raise HTTPException(404, "Nothing to restore (it may be past the grace period).")
        await store.run("UPDATE threads SET deleted_at=NULL WHERE team_ws=?", (workspace_id,))
        return {"ok": True}

    # ---------------------------------------------------------------- conversation

    @r.post("/workspaces/{workspace_id}/messages")
    async def say(workspace_id: str, body: MessageIn, request: Request):
        _, ws = await mine(request, workspace_id)
        files = await attached(ws["uid"], body.attachment_ids)
        text = body.text.strip() or (files and "Read the attached files.")
        if not text:
            raise HTTPException(422, "Message is empty.")
        msg = await user_message(ws, await store.lead_ref(workspace_id), text, files)
        runs.publish_ws(ws, "message", message=msg)
        return msg

    @r.post("/workspaces/{workspace_id}/approvals/{approval_id}")
    async def decide(workspace_id: str, approval_id: int, body: DecideIn, request: Request):
        ctx, ws = await mine(request, workspace_id)
        try:
            a = await store.approval(approval_id, workspace_id)
            await decide_card(ctx, ws, a, approve=body.approve, note=body.note, answers=body.answers,
                              add=[m.model_dump() for m in body.add] if body.add is not None else None,
                              fields=body.fields, name=body.name, jobs=body.jobs, kickoff=body.kickoff)
        except store.Refused as e:
            raise HTTPException(409 if "already answered" in str(e) else 400, str(e))
        except HTTPException:
            raise
        except Exception as e:
            raise refused(e)
        return {"ok": True}

    # ---------------------------------------------------------------- team

    @r.post("/workspaces/{workspace_id}/members", status_code=201)
    async def add(workspace_id: str, body: MemberIn, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            m = await store.add_member(ws, body.name, body.role, profile_ok(body.model, hooks["default_profile"]),
                                       permissions.clean_groups(body.groups), instructions=body.instructions,
                                       origin="added by you")
        except store.Refused as e:
            raise refused(e)
        await store.event(workspace_id, "member", f"added {m['name']}", "you")
        await runs.notify_lead(ws, f"The user added a member: {m['name']} ({m['role']}), tool groups "
                                   f"{', '.join(m['groups'])}. Give it work when it fits.")
        runs.publish_ws(ws, "member", id=m["id"])
        return m

    @r.patch("/workspaces/{workspace_id}/members/{member_id}")
    async def edit(workspace_id: str, member_id: int, body: MemberPatch, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            m = await store.member(member_id, workspace_id)
        except store.Refused as e:
            raise HTTPException(404, str(e))
        await store.update_member(member_id, role=body.role, instructions=body.instructions,
                                  profile=profile_ok(body.model, m["profile"]) if body.model else None,
                                  groups=permissions.clean_groups(body.groups) if body.groups is not None and not m["is_lead"] else None)
        runs.publish_ws(ws, "member", id=member_id)
        return {"ok": True}

    @r.delete("/workspaces/{workspace_id}/members/{member_id}")
    async def remove(workspace_id: str, member_id: int, request: Request):
        _, ws = await mine(request, workspace_id)
        m = await store.member(member_id, workspace_id)
        if m["is_lead"]:
            raise HTTPException(400, "The Leader stays.")
        run = hooks["running"](m["thread_id"])
        if run and run.task:
            run.task.cancel()
        await store.run("UPDATE team_runs SET status='cancelled', ended=? WHERE member_id=? AND status IN ('queued', 'waiting')",
                        (time.time(), member_id))
        await store.remove_member(member_id)
        await store.event(workspace_id, "member", f"removed {m['name']}", "you")
        await runs.notify_lead(ws, f"The user removed {m['name']}. Its unfinished tasks are unassigned.")
        runs.publish_ws(ws, "member", id=member_id)
        return {"ok": True}

    # ---------------------------------------------------------------- tasks

    @r.post("/workspaces/{workspace_id}/tasks", status_code=201)
    async def new_task(workspace_id: str, body: TaskIn, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            t = await store.create_task(workspace_id, "you", body.title, description=body.description,
                                        expected_output=body.expected_output, acceptance=body.acceptance,
                                        assignee_id=body.assignee_id, depends_on=body.depends_on,
                                        parent_id=body.parent_id, priority=body.priority)
        except store.Refused as e:
            raise refused(e)
        await store.event(workspace_id, "task", f"created #{t['num']} {t['title']}", "you")
        runs.publish_ws(ws, "task", id=t["id"])
        await runs.task_ready(ws, t)
        if not t["assignee_id"]:
            await runs.notify_lead(ws, f"The user added task #{t['id']} ({t['title']}) without an assignee.")
        return await store.task(t["id"], workspace_id)

    @r.patch("/workspaces/{workspace_id}/tasks/{task_id}")
    async def edit_task(workspace_id: str, task_id: int, body: TaskPatch, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            t = await store.task(task_id, workspace_id)
            if body.depends_on is not None:
                await store.set_deps(workspace_id, task_id, body.depends_on)
            values = {}
            if body.unassign:
                values.update(assignee_id=None, status="backlog")
            elif body.assignee_id:
                await store.member(body.assignee_id, workspace_id)
                values.update(assignee_id=body.assignee_id, status="backlog" if t["status"] not in ("done", "cancelled") else t["status"])
            if body.status:
                if body.status not in store.TASK_STATUSES:
                    raise store.Refused("Unknown status")
                values["status"] = body.status
            await store.update_task(task_id, **values)
        except store.Refused as e:
            raise refused(e)
        t = await store.task(task_id, workspace_id)
        if t["status"] in ("done", "cancelled", "blocked"):
            await runs.task_changed(ws, t, "you")
        else:
            runs.publish_ws(ws, "task", id=task_id)
            await runs.task_ready(ws, t)
        return t

    @r.post("/workspaces/{workspace_id}/tasks/{task_id}/comments", status_code=201)
    async def comment(workspace_id: str, task_id: int, body: MessageIn, request: Request):
        _, ws = await mine(request, workspace_id)
        await store.task(task_id, workspace_id)
        msg = await store.post(workspace_id, "you", "comment", body.text.strip(), task_id=task_id)
        runs.publish_ws(ws, "comment", task_id=task_id, message=msg)
        return msg

    # ---------------------------------------------------------------- runs

    @r.post("/workspaces/{workspace_id}/runs/{run_id}/cancel")
    async def cancel(workspace_id: str, run_id: int, request: Request):
        """Stop a run; its subagents' runs stop with it."""
        _, ws = await mine(request, workspace_id)
        row = await store.one("SELECT * FROM team_runs WHERE id=? AND workspace_id=?", (run_id, workspace_id))
        if not row:
            raise HTTPException(404, "Run not found")
        member_ids = [row["member_id"]] + [m["id"] for m in await store.rows(
            "WITH RECURSIVE kids AS (SELECT id FROM team_members WHERE parent_id=? UNION"
            " SELECT m.id FROM team_members m JOIN kids k ON m.parent_id=k.id) SELECT id FROM kids", (row["member_id"],))]
        for mid in member_ids:
            m = await store.member(mid)
            run = hooks["running"](m["thread_id"])
            if run and run.task and (mid != row["member_id"] or row["status"] == "running"):
                run.task.cancel()
        await store.run("UPDATE team_runs SET status='cancelled', ended=? WHERE status IN ('queued', 'waiting') AND"
                        " (id=? OR member_id = ANY(?))", (time.time(), run_id, member_ids[1:] or [-1]))
        runs.publish_ws(ws, "run", run={"id": run_id, "status": "cancelled"})
        return {"ok": True}

    return r
