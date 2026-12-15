"""The team tools agents call. Which of them a member gets comes from its tool groups (permissions.py); the
agent graph refuses any other call, so a prompt or a message can never widen what a member may do."""
from __future__ import annotations

import json
import re
from typing import Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from ..engine import models
from ..tools import registry
from . import context, permissions, runs, store, triggers


def _team(config: RunnableConfig) -> dict:
    team = (config.get("configurable") or {}).get("team")
    if not team:
        raise store.Refused("This tool works only inside a team workspace.")
    return team


async def _me(config: RunnableConfig) -> tuple[dict, dict, dict]:
    team = _team(config)
    ws = await store.workspace(team["ws"])
    m = await store.member(team["member_id"], ws["id"])
    return team, ws, m


def _task_out(t: dict) -> str:
    return json.dumps({k: t[k] for k in ("id", "num", "title", "status", "assignee_id", "deps", "result", "parent_id")},
                      default=str)


# ------------------------------------------------------------------------------------------- everyone

@tool
async def team_board(config: RunnableConfig, task_id: int | None = None) -> str:
    """The workspace board: stage, team, tasks and open cards. With task_id: that task in full, with its
    acceptance criteria, result, subtasks and comments."""
    _, ws, _ = await _me(config)
    if task_id is None:
        return await context.board(ws)
    t = await store.task(task_id, ws["id"])
    comments = await store.messages(ws["id"], task_id=task_id, limit=20)
    children = await store.rows("SELECT id, num, title, status, result FROM team_tasks WHERE parent_id=?", (task_id,))
    return json.dumps({**t, "subtasks": children,
                       "comments": [f"{c['sender']}: {c['body'][:600]}" for c in comments]}, default=str)[:12000]


@tool
async def team_update_task(task_id: int, status: Literal["in_progress", "review", "blocked", "done"], config: RunnableConfig,
                           result: str = "") -> str:
    """Report on a task: done (with the result: what was found or produced, sources, record ids, what was
    checked) only after its acceptance criteria pass; blocked with the reason; review when someone must check it first.
    Members report their own tasks; the Leader can report any."""
    team, ws, m = await _me(config)
    t = await store.task(task_id, ws["id"])
    if not m["is_lead"] and t["assignee_id"] != m["id"]:
        raise store.Refused(f"Task #{task_id} is not yours; message the Leader about it.")
    if status in ("done", "blocked") and not result.strip():
        raise store.Refused("Give the result (for done) or the reason (for blocked).")
    if status == "done" and (left := await store.open_children(task_id)):
        raise store.Refused("Subtasks are still open: " + ", ".join(f"#{c['id']} {c['title']}" for c in left))
    await store.update_task(task_id, status=status, result=result.strip()[:6000] or t["result"])
    t = await store.task(task_id, ws["id"])
    await runs.task_changed(ws, t, m["name"])
    return f"Task #{task_id} is now {status}."


@tool
async def team_message(to: str, text: str, config: RunnableConfig) -> str:
    """Send a short message to another member by name (it is woken to answer), to "Leader", or to "user"
    (posted in the workspace conversation; for questions that need an answer use ask_user instead)."""
    team, ws, m = await _me(config)
    text = text.strip()
    if not text:
        raise store.Refused("The message is empty.")
    if to.strip().lower() == "user":
        msg = await store.post(ws["id"], m["name"], "member", text, {"member_id": m["id"]})
        runs.publish_ws(ws, "message", message=msg)
        return "Posted in the workspace conversation."
    target = await store.lead(ws["id"]) if to.strip().lower() in ("leader", "lead") else await store.member_named(ws["id"], to)
    if target["id"] == m["id"]:
        raise store.Refused("That is you.")
    hops = (team.get("hops") or 0) + 1
    if hops > runs.MAX_HOPS and not target["is_lead"]:
        raise store.Refused("Too many messages in a row between members; ask the Leader to coordinate.")
    await runs.enqueue(ws, target, "notify", f"Message from {m['name']}: {text}", hops=0 if target["is_lead"] else hops)
    return f"Sent to {target['name']}."


@tool
async def team_comment(task_id: int, text: str, config: RunnableConfig) -> str:
    """Add a comment to a task (notes, findings, links); others see it in the task's details."""
    _, ws, m = await _me(config)
    await store.task(task_id, ws["id"])
    msg = await store.post(ws["id"], m["name"], "comment", text.strip()[:4000], {"member_id": m["id"]}, task_id=task_id)
    runs.publish_ws(ws, "comment", task_id=task_id, message=msg)
    return "Comment added."


@tool
async def team_reply(text: str, config: RunnableConfig) -> str:
    """Your message to the user in the workspace conversation: the only text of yours the user sees. A few short
    lines, written to the user, with at most one openui-lang view when it helps. Call it once, near the end of your
    run, after the work; never for notes to yourself."""
    team, ws, m = await _me(config)
    body = text.strip()
    if not body:
        raise store.Refused("The reply is empty.")
    msg = await store.post(ws["id"], m["name"], "leader", body[:12000], {"member_id": m["id"], "run_id": team["run_id"]})
    runs.REPLIED.add(team["run_id"])
    runs.publish_ws(ws, "message", message=msg)
    return "Posted to the user."


@tool
async def team_read_artifact(key: str, config: RunnableConfig, version: int | None = None) -> str:
    """Read a workspace artifact (research, analysis, plan, report, ...) by key."""
    _, ws, _ = await _me(config)
    versions = await store.artifact_versions(ws["id"], key)
    if not versions:
        listing = await store.rows("SELECT DISTINCT key FROM team_artifacts WHERE workspace_id=?", (ws["id"],))
        raise store.Refused(f"No artifact {key!r}. Artifacts: {', '.join(r['key'] for r in listing) or 'none'}.")
    a = next((v for v in versions if v["version"] == version), versions[0])
    return json.dumps(a, default=str)[:30000]


@tool
async def team_write_artifact(kind: Literal["research", "analysis", "plan", "report", "brief", "spec", "checklist",
                                            "data", "draft", "notes"],
                              title: str, body: str, summary: str, config: RunnableConfig,
                              task_ids: list[int] | None = None, key: str | None = None,
                              ask_approval: bool = False) -> str:
    """Save a deliverable as a new version of a workspace artifact (markdown body; summary is one line). Use the
    same key to save a new version. With ask_approval, it goes to the user on a card (for plans and specs the
    rest of the work rests on)."""
    _, ws, m = await _me(config)
    a = await store.write_artifact(ws["id"], m["name"], kind, title, body, summary, task_ids, key)
    runs.publish_ws(ws, "artifact", key=a["key"])
    if ask_approval:
        card = await store.open_approval(ws["id"], "artifact", m["name"], f"{title} v{a['version']}: {summary}",
                                         {"key": a["key"], "version": a["version"], "kind": kind, "body": body[:6000]},
                                         member_id=m["id"])
        runs.publish_ws(ws, "message", message=card.pop("message"))
        runs.publish_ws(ws, "needs_you", approval=card, member=m["name"])
        return f"Saved {a['key']} v{a['version']}; it waits for the user's approval on a card. Continue other work."
    return f"Saved {a['key']} v{a['version']}."


class SubagentIn(BaseModel):
    name: str = Field(description="A short name, e.g. 'Vendor Lookup'")
    role: str = Field(description="What it does, in plain words")
    title: str = Field(description="The subtask's title")
    instructions: str = Field(description="What exactly to do and what to hand back")
    acceptance: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=lambda: ["read"], description="Tool groups, at most your own")
    model: str = Field(default="", description="Model profile; empty uses the small default model")


@tool
async def team_delegate(subagents: list[SubagentIn], config: RunnableConfig) -> str:
    """Start temporary subagents, each with one subtask of your current task. They run in parallel (up to 5 of
    yours at once; the rest queue) and end when their subtask is done. Your task continues when all of them
    finish: end your run after delegating and you are woken with their results."""
    team, ws, m = await _me(config)
    if m["depth"] >= 2:
        raise store.Refused("Subagents cannot start their own subagents at this depth.")
    current = await store.one("SELECT * FROM team_tasks WHERE assignee_id=? AND status IN ('in_progress', 'ready')"
                              " ORDER BY id DESC LIMIT 1", (m["id"],))
    if not current:
        raise store.Refused("Delegate from a task: you have no task in progress.")
    open_helpers = (await store.one("SELECT COUNT(*) AS n FROM team_members WHERE parent_id=? AND removed_at IS NULL",
                                    (m["id"],)))["n"]
    if open_helpers + len(subagents) > 8:
        raise store.Refused("At most 8 open subagents per member; wait for some to finish.")
    profiles = runs.HOOKS["profiles"]
    started = []
    for s in subagents:
        groups = permissions.clean_groups(s.groups, parent=m["groups"])
        if m["depth"] + 1 >= 2:
            groups = [g for g in groups if g != "subagents"] or ["read"]
        profile = s.model if s.model in profiles else models.SMALL_PROFILE
        helper = await store.add_member(ws, s.name, s.role, profile, groups, instructions=s.instructions,
                                        origin=f"started by {m['name']}", parent=m, temporary=True)
        t = await store.create_task(ws["id"], m["name"], s.title, description=s.instructions,
                                    acceptance=s.acceptance, assignee_id=helper["id"], parent_id=current["id"])
        await runs.task_ready(ws, t)
        started.append(f"{helper['name']} on #{t['id']}")
        runs.publish_ws(ws, "member", id=helper["id"])
    return "Started: " + "; ".join(started) + ". End your run now; you are woken when all subtasks are done."


# ------------------------------------------------------------------------------------------- Leader

async def _assignee(ws: dict, name: str | None) -> int | None:
    if not name:
        return None
    return (await store.member_named(ws["id"], name))["id"]


@tool
async def team_create_task(title: str, expected_output: str, acceptance: list[str], config: RunnableConfig,
                           description: str = "", assignee: str = "", depends_on: list[int] | None = None,
                           parent_id: int | None = None, priority: int = 2) -> str:
    """Create a task: title, what it must produce, checkable acceptance criteria, the member it goes to (by
    name) and the task ids it waits for. It starts on its own when assigned and its dependencies are done."""
    _, ws, m = await _me(config)
    t = await store.create_task(ws["id"], m["name"], title, description=description, expected_output=expected_output,
                                acceptance=acceptance, assignee_id=await _assignee(ws, assignee),
                                depends_on=depends_on, parent_id=parent_id, priority=priority)
    await store.event(ws["id"], "task", f"created #{t['num']} {t['title']}", m["name"])
    runs.publish_ws(ws, "task", id=t["id"])
    await runs.task_ready(ws, t)
    return _task_out(await store.task(t["id"], ws["id"]))


@tool
async def team_assign_task(task_id: int, config: RunnableConfig, assignee: str = "", status: str = "",
                           depends_on: list[int] | None = None, note: str = "") -> str:
    """Change a task: give it to another member, cancel it (status "cancelled"), send it back to the backlog,
    or change what it waits for. A note is passed to the member with the task."""
    _, ws, m = await _me(config)
    t = await store.task(task_id, ws["id"])
    if depends_on is not None:
        await store.set_deps(ws["id"], task_id, depends_on)
    values = {}
    if assignee:
        values["assignee_id"] = await _assignee(ws, assignee)
        values["status"] = "backlog" if t["status"] not in ("done", "cancelled") else t["status"]
    if status:
        if status not in store.TASK_STATUSES:
            raise store.Refused(f"Unknown status. Statuses: {', '.join(store.TASK_STATUSES)}")
        values["status"] = status
    if values:
        await store.update_task(task_id, **values)
    t = await store.task(task_id, ws["id"])
    if note:
        await store.post(ws["id"], m["name"], "comment", note, {"member_id": m["id"]}, task_id=task_id)
    if t["status"] in ("cancelled", "done"):
        await runs.task_changed(ws, t, m["name"])
    else:
        runs.publish_ws(ws, "task", id=t["id"])
        await runs.task_ready(ws, t)
    return _task_out(t)


class MemberIn(BaseModel):
    name: str = Field(description='The professional job title of this member\'s part of the goal, different for every member: e.g. "Market Researcher", "Vendor Risk Analyst", "Contract Reviewer", "Report Writer". Never a personal name, never a numbered copy such as "Analyst 2".')
    role: str = Field(description="What this member does, in plain words")
    instructions: str = ""
    model: str = Field(default="", description="Model profile; empty uses the workspace default")
    groups: list[Literal["read", "research", "report", "act", "subagents"]] = Field(default_factory=lambda: ["read"])


def _distinct_titles(plan: list[dict], members: list[dict], remove: list[str]) -> None:
    """Members are told apart by their titles: refuse numbered copies ("QA Engineer 2") and repeats."""
    gone = {r.strip().lower() for r in remove}
    taken = {m["name"].lower() for m in members if m["name"].lower() not in gone}
    for p in plan:
        title = p["name"]
        if re.search(r"(\s|#)\d+$", title):
            raise store.Refused(f'"{title}" is a numbered copy. Name it by the professional role of its own part of '
                                'the goal (e.g. "Vendor Risk Analyst", "Consent Records Auditor").')
        if title.lower() in taken:
            raise store.Refused(f'"{title}" is already a title on this team. Give every member a different title '
                                'that says what its part of the goal is.')
        taken.add(title.lower())


@tool
async def team_propose_team(add: list[MemberIn], reason: str, config: RunnableConfig,
                            remove: list[str] | None = None) -> str:
    """Propose team changes on a card the user approves or edits: members to add (each named by a different
    professional job title for its part of the goal, such as Market Researcher or Vendor Risk Analyst; never a
    personal name or a numbered copy; a role and tool groups) and members to remove by name.
    You are told the outcome."""
    _, ws, m = await _me(config)
    profiles = runs.HOOKS["profiles"]
    default = runs.HOOKS["default_profile"]
    plan = [{"name": a.name.strip()[:40], "role": a.role.strip()[:300], "instructions": a.instructions.strip()[:4000],
             "model": a.model if a.model in profiles else default, "groups": permissions.clean_groups(a.groups)}
            for a in add]
    remove = [r for r in remove or [] if r.strip()]
    _distinct_titles(plan, await store.members(ws["id"]), remove)
    if not plan and not remove:
        raise store.Refused("Nothing to change.")
    summary = (f"{len(plan)} member{'s' if len(plan) != 1 else ''} to add" if plan else "") + (
        f"{', ' if plan else ''}{len(remove)} to remove" if remove else "")
    card = await store.open_approval(ws["id"], "team", m["name"], f"Team proposal: {summary}",
                                     {"add": plan, "remove": remove, "reason": reason[:1000]}, member_id=m["id"])
    runs.publish_ws(ws, "message", message=card.pop("message"))
    runs.publish_ws(ws, "needs_you", approval=card, member=m["name"])
    return "The proposal is on a card for the user. End your run; you are told when they answer."


@tool
async def team_propose_context(part: Literal["goal", "scope", "audience", "requirements", "constraints", "approach",
                                             "success"], body: str, summary: str, config: RunnableConfig) -> str:
    """Propose a new version of a context part (markdown body, one-line summary) for the user to approve."""
    _, ws, m = await _me(config)
    c = await store.propose_context(ws["id"], part, body, summary, m["name"])
    card = await store.open_approval(ws["id"], "context", m["name"], f"{part.capitalize()} v{c['version']}: {summary}",
                                     {"part": part, "version": c["version"], "body": body[:8000]}, member_id=m["id"])
    runs.publish_ws(ws, "message", message=card.pop("message"))
    runs.publish_ws(ws, "needs_you", approval=card, member=m["name"])
    return f"{part} v{c['version']} waits for the user's approval."


@tool
async def team_set_stage(stage: Literal["discovery", "planning", "working", "review", "delivery"], summary: str,
                         config: RunnableConfig) -> str:
    """Move the workspace's stage label and set its one-line status (shown on the workspace card)."""
    _, ws, m = await _me(config)
    await store.update_workspace(ws["id"], stage=stage, summary=summary.strip()[:140])
    await store.event(ws["id"], "stage", f"{stage}: {summary}", m["name"])
    runs.publish_ws(ws, "workspace")
    return f"Stage is {stage}."


@tool
async def team_record_decision(decision: str, rationale: str, config: RunnableConfig, ask_user: bool = False) -> str:
    """Record a decision the team works by. With ask_user, it goes to the user on a card first."""
    _, ws, m = await _me(config)
    if ask_user:
        d = await store.add_decision(ws["id"], decision, rationale, m["name"], status="proposed")
        card = await store.open_approval(ws["id"], "decision", m["name"], decision,
                                         {"decision_id": d["id"], "rationale": rationale}, member_id=m["id"])
        runs.publish_ws(ws, "message", message=card.pop("message"))
        runs.publish_ws(ws, "needs_you", approval=card, member=m["name"])
        return "The decision waits for the user."
    await store.add_decision(ws["id"], decision, rationale, m["name"])
    runs.publish_ws(ws, "decision")
    return "Recorded."


@tool
async def team_propose_change(change: str, impact: str, config: RunnableConfig,
                              affected_tasks: list[int] | None = None, affected_parts: list[str] | None = None,
                              affected_decisions: list[str] | None = None, finished_work: list[str] | None = None) -> str:
    """Before changing approved or finished work: one card with the change and its impact (affected tasks,
    context parts, decisions and finished work). Replan only after the user approves."""
    _, ws, m = await _me(config)
    detail = {"change": change, "impact": impact, "tasks": affected_tasks or [], "parts": affected_parts or [],
              "decisions": affected_decisions or [], "finished": finished_work or []}
    n = len(detail["tasks"])
    card = await store.open_approval(ws["id"], "change", m["name"],
                                     f"Change: {change[:200]}" + (f" · affects {n} task{'s' if n != 1 else ''}" if n else ""),
                                     detail, member_id=m["id"])
    runs.publish_ws(ws, "message", message=card.pop("message"))
    runs.publish_ws(ws, "needs_you", approval=card, member=m["name"])
    return "The change waits for the user."


class JobIn(BaseModel):
    member: str = Field(description="The member who holds the job, by name (a member on the team, or on your team card)")
    title: str = Field(description="A short title, different for every job, e.g. 'Watch new orders for fraud'")
    instructions: str = Field(description="What to do on each run, what to check, what counts as notable")
    triggers: list[str] = Field(default_factory=list, description="Names of this workspace's connectors and schedules that wake it")
    schedule: str = Field(default="", description="Or a schedule of its own: a cron line, e.g. '0 9 * * 1-5' (at most every 5 minutes)")
    tz: str = Field(default="UTC", description="The schedule's time zone, e.g. Asia/Kolkata")
    output: str = Field(default="", description="Where results go: a record set's name, an artifact key, or both")
    max_runs_per_day: int = Field(default=24, ge=1, le=288, description="A cap on runs a day (cost guard)")
    run_at_start: bool = Field(default=False, description="Run once when the team is started (a first pass)")


class KickoffIn(BaseModel):
    title: str
    assignee: str = Field(default="", description="The member, by name")
    description: str = ""
    expected_output: str = ""
    acceptance: list[str] = Field(default_factory=list, description="Checkable acceptance criteria")


@tool
async def team_propose_jobs(reason: str, config: RunnableConfig, jobs: list[JobIn] | None = None,
                            kickoff: list[KickoffIn] | None = None) -> str:
    """Propose the team's work on a card the user approves or edits: ongoing jobs (work that does not finish:
    monitoring, research kept current, reacting to events; each held by one member and woken by connectors or
    schedules) and the first run (kickoff tasks that start when the team is started, such as checking that the
    tools and connectors work). You are told the outcome."""
    _, ws, m = await _me(config)
    known = {x["name"].lower() for x in await store.members(ws["id"])}
    for card in await store.rows("SELECT detail FROM team_approvals WHERE workspace_id=? AND kind='team' AND status IN"
                                 " ('open', 'approved')", (ws["id"],)):
        known |= {str(a.get("name", "")).lower() for a in json.loads(card["detail"]).get("add", [])}
    plan, kick = [], []
    for j in jobs or []:
        if j.member.strip().lower() not in known:
            raise store.Refused(f"No member named {j.member!r} on the team or on a team card; propose the team first.")
        for name in j.triggers:
            await triggers.trigger_named(ws["id"], name)
        if j.schedule.strip():
            triggers.check_schedule(j.schedule, j.tz)
            triggers.zone(j.tz)
        if not j.triggers and not j.schedule.strip() and not j.run_at_start:
            raise store.Refused(f"The job {j.title!r} has nothing that wakes it: give it connectors or schedules by "
                                "name, a schedule of its own, or run_at_start.")
        plan.append(j.model_dump())
    for k in kickoff or []:
        if k.assignee.strip() and k.assignee.strip().lower() not in known:
            raise store.Refused(f"No member named {k.assignee!r} on the team or on a team card.")
        kick.append(k.model_dump())
    if not plan and not kick:
        raise store.Refused("Nothing to propose: give jobs, kickoff tasks or both.")
    summary = ", ".join(filter(None, [f"{len(plan)} ongoing job{'s' if len(plan) != 1 else ''}" if plan else "",
                                      f"{len(kick)} first-run task{'s' if len(kick) != 1 else ''}" if kick else ""]))
    card = await store.open_approval(ws["id"], "jobs", m["name"], f"The work: {summary}",
                                     {"jobs": plan, "kickoff": kick, "reason": reason[:1000]}, member_id=m["id"])
    runs.publish_ws(ws, "message", message=card.pop("message"))
    runs.publish_ws(ws, "needs_you", approval=card, member=m["name"])
    return "The proposal is on a card for the user. You are told when they answer."


@tool
async def team_pause_job(job: str, reason: str, config: RunnableConfig) -> str:
    """Pause an ongoing job (by title) that misbehaves or is no longer needed; the user can resume it."""
    _, ws, m = await _me(config)
    j = await triggers.job_named(ws["id"], job)
    await triggers.change_job(ws, j["id"], status="paused", by=m["name"])
    msg = await store.post(ws["id"], m["name"], "note", f"{m['name']} paused the job {j['title']}: {reason[:300]}",
                           {"member_id": m["id"], "job_id": j["id"]})
    runs.publish_ws(ws, "message", message=msg)
    return f"Paused {j['title']}."


@tool
async def job_report(summary: str, config: RunnableConfig, notes: str = "", notable: bool = False) -> str:
    """End a run of an ongoing job: summary is what this run found or did (short; a quiet run says so in one
    line); notes are your notes for the next run of this job (what you checked, the last item seen, open
    questions), replacing the earlier ones; notable=true only when the Leader or the user should know now."""
    team, ws, m = await _me(config)
    if not team.get("job_id"):
        raise store.Refused("job_report is for runs of an ongoing job; report a task with team_update_task.")
    j = await store.one("SELECT * FROM team_jobs WHERE id=?", (team["job_id"],))
    if not j:
        raise store.Refused("The job was removed.")
    summary = summary.strip()[:2000]
    if not summary:
        raise store.Refused("Give a summary, even a one-line one.")
    await store.run("UPDATE team_jobs SET last_result=?, memory=?, last_at=?, last_run_id=? WHERE id=?",
                    (summary, notes.strip()[:3000] or j["memory"], store.now(), team["run_id"], j["id"]))
    runs.JOB_REPORTED.add(team["run_id"])
    await store.event(ws["id"], "job", f"{j['title']}: {summary[:200]}" + (" (notable)" if notable else ""), m["name"],
                      team["run_id"])
    runs.publish_ws(ws, "job", id=j["id"])
    if notable:
        msg = await store.post(ws["id"], m["name"], "member", f"**{j['title']}**: {summary}",
                               {"member_id": m["id"], "job_id": j["id"], "run_id": team["run_id"]})
        runs.publish_ws(ws, "message", message=msg)
        if not m["is_lead"]:
            await runs.notify_lead(ws, f"{m['name']} reported on the job {j['title']!r} (notable): {summary}")
        await runs.remote_notice(ws, "replies", f"{j['title']}: {summary}", who=m["name"])
    return "Reported. End your run now."


for _t, _g in [(team_board, "always"), (team_update_task, "always"), (team_message, "always"),
               (team_comment, "always"), (team_read_artifact, "always"), (team_write_artifact, "report"),
               (team_delegate, "subagents"), (team_reply, "coordinate"), (team_create_task, "coordinate"),
               (team_assign_task, "coordinate"), (team_propose_team, "coordinate"), (team_propose_context, "coordinate"),
               (team_set_stage, "coordinate"), (team_record_decision, "coordinate"), (team_propose_change, "coordinate"),
               (team_propose_jobs, "coordinate"), (team_pause_job, "coordinate"), (job_report, "always")]:
    registry.add(_t, _g, source="team")
