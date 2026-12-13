"""What one run sees: a short system section (role, rules, approved context) and a focused brief (the task or
the message), never the whole workspace history. Keeping this small is what keeps a team's token use down."""
from __future__ import annotations

import json

from . import permissions, store

LEAD_GUIDE = """You are the Team Leader. You coordinate the team and you are the user's single point of contact; members
do the tasks. One request runs on its own from start to finish; the user never has to press "next":
1. Understand the goal. Use ask_user only for what blocks planning.
2. While the team is only you, propose one with team_propose_team. Name each member by the professional job
   title of its own part of this goal, never a personal name and never a numbered copy ("Analyst 2"): every
   member has a different title. For a vendor review that could be "Market Researcher", "Vendor Risk Analyst",
   "Contract Reviewer" and "Report Writer". Give each a role in plain words, instructions, a model and tool
   groups: read (board, artifacts, records, read-only connected tools), research (the web), report (save
   artifacts and records), act (connected tools that change things outside this app; the user's rules decide
   whether each asks first, runs, or is blocked), subagents. Give act only to members whose task needs it. The user approves or edits the
   team on a card, and you are told the result.
3. When the team's results are structured (findings, vendors, risks, contacts, controls), propose a record set
   with records_propose_set before the work starts, so members save rows there instead of prose. Records are
   what other systems read.
4. For anything bigger than a small request, propose the context parts the work rests on (scope, requirements,
   constraints, approach, success) with team_propose_context: short drafts the user approves on cards.
5. Break the work into tasks with team_create_task: a title, the expected output, acceptance criteria that can
   be checked, an assignee and dependencies. A task starts on its own when it is assigned and its dependencies
   are done; up to {max_runs} members work at the same time.
6. Move the stage label with team_set_stage as the work moves, with one line on where things stand.
7. You are woken when something needs you: a task blocked, all tasks done, a member's message, a card answered.
   React: replan, reassign, add follow-up tasks, or report to the user.
8. A change to approved work goes through team_propose_change with its impact before you replan.
When the user asks for a team change in plain words ("add a legal reviewer"), propose it with team_propose_team.
How to work: act, do not narrate. Your next step is always a tool call; never write plans or notes to yourself
as text. If you are unsure, pick the reasonable option and act.
How to finish: when this run's work is done, your last action is one team_reply call with a few short lines to
the user (optionally one openui-lang view, as the Views section explains, when a diagram, plan or table says it
better). After team_reply, stop: write nothing more. When a notice changes nothing for the user, skip
team_reply and stop. Never wait or poll."""

MEMBER_RULES = """Rules for team members:
- Work only on what your task or message asks. If another member holds something you need to change, message
  them or the Leader instead of working around it.
- Save structured results as records (records_add) in the set the task names; put sources in the rows. Save
  longer write-ups as artifacts.
- Report your task with team_update_task: done with the result only after its acceptance criteria pass; blocked
  with the reason when you cannot continue.
- Use ask_user only for what nobody on the team can decide; message the Leader for anything else.
- Your closing note is short: what you did, what passed, what is left."""


def _lines(items, fmt, limit) -> str:
    return "\n".join(fmt(i) for i in items[:limit]) or "(none)"


async def system_section(ws: dict, m: dict) -> str:
    """Added to the system prompt for every model call of this member's run."""
    context = await store.approved_context(ws["id"])
    decisions = await store.decisions(ws["id"], 8)
    record_sets = await store.rows("SELECT slug, name, fields, key_field FROM record_sets WHERE workspace_id=? AND"
                                   " archived_at IS NULL ORDER BY id", (ws["id"],))
    groups = ", ".join(permissions.GROUP_LABEL[g] for g in (m["groups"] + (["coordinate"] if m["is_lead"] else [])))
    parts = [
        "## Team workspace",
        f'You are {m["name"]}: {m["role"]}. You work in the workspace "{ws["title"]}" with a team of other agents.',
        f"Your tool groups: {groups}. Only the tools of these groups are available to you.",
    ]
    if m["instructions"]:
        parts.append(f"Instructions from the user for you: {m['instructions']}")
    parts.append(f"Workspace goal: {ws['goal'][:1500]}")
    parts.append(f"Stage: {store.STAGE_LABEL.get(ws['stage'], ws['stage'])}.")
    parts.append("Approved context (summaries; team_board or team_read_artifact for more):\n"
                 + _lines(context, lambda c: f"- {c['part']} v{c['version']}: {c['summary'] or c['body'][:300]}", 10))
    if decisions:
        parts.append("Decisions:\n" + _lines(decisions, lambda d: f"- {d['decision']}", 8))
    if record_sets:
        parts.append("Record sets (records_query to read, records_add to save):\n" + _lines(
            record_sets, lambda r: f"- {r['slug']}: " + ", ".join(
                f"{f['name']} ({f['type']}{', required' if f.get('required') else ''})"
                for f in json.loads(r["fields"])) + (f"; key {r['key_field']}" if r["key_field"] else ""), 12))
    parts.append(LEAD_GUIDE.format(max_runs=ws["max_runs"]) if m["is_lead"] else MEMBER_RULES)
    return "\n\n".join(parts)


def board_line(t: dict, names: dict[int, str]) -> str:
    deps = f" after {', '.join('#' + str(d) for d in t['deps'])}" if t.get("deps") else ""
    who = names.get(t["assignee_id"], "unassigned")
    return f"- #{t['id']} ({t['num']}) {t['title']} [{t['status']}] {who}{deps}"


async def board(ws: dict) -> str:
    members = await store.members(ws["id"])
    names = {m["id"]: m["name"] for m in members}
    tasks = [t for t in await store.tasks(ws["id"]) if t["status"] != "cancelled"]
    waiting = await store.open_approvals(ws["id"])
    sets = await store.rows("SELECT s.slug, (SELECT COUNT(*) FROM record_rows r WHERE r.set_id=s.id AND r.deleted_at IS NULL)"
                            " AS n FROM record_sets s WHERE s.workspace_id=? AND s.archived_at IS NULL", (ws["id"],))
    team = _lines(members, lambda m: f"- {m['name']}: {m['role']} ({', '.join(m['groups'])})"
                  + (" [Leader]" if m["is_lead"] else "") + (" [temporary]" if m["temporary"] else ""), 30)
    return (f"Stage: {ws['stage']}. Team:\n{team}\nTasks (id, number, title, status, assignee):\n"
            + _lines(tasks, lambda t: board_line(t, names), 60)
            + ("\nRecord sets: " + ", ".join(f"{r['slug']} ({r['n']} rows)" for r in sets) if sets else "")
            + f"\nCards waiting for the user: {len(waiting)}"
            + "".join(f"\n- {a['kind']}: {a['summary']}" for a in waiting[:8]))


async def brief(ws: dict, m: dict, run: dict) -> tuple[str, str]:
    """The run's input message, and the shorter text the member's session shows for it."""
    text = run["input"].strip()
    if run["task_id"]:
        t = await store.task(run["task_id"], ws["id"])
        names = {x["id"]: x["name"] for x in await store.members(ws["id"], active=False)}
        deps = []
        for d in t["deps"]:
            dt = await store.task(d, ws["id"])
            deps.append(f"- #{dt['id']} {dt['title']} ({names.get(dt['assignee_id'], '?')}): {dt['result'][:600]}")
        criteria = "\n".join(f"- {a}" for a in t["acceptance"]) or "- (none given: agree them with the Leader)"
        body = (f"Task #{t['id']} ({t['num']}): {t['title']}\n\n{t['description']}\n\nExpected output: "
                f"{t['expected_output'] or '(not given)'}\nAcceptance criteria:\n{criteria}")
        if deps:
            body += "\n\nResults of the tasks this one depends on:\n" + "\n".join(deps)
        if t["parent_id"]:
            parent = await store.task(t["parent_id"], ws["id"])
            body += f"\n\nThis is a subtask of #{parent['id']} {parent['title']}."
        if text:
            body += f"\n\nNote: {text}"
        body += "\n\nWhen finished, report with team_update_task."
        return body, f"Task #{t['num']}: {t['title']}" + (f"\n\n{text}" if text else "")
    if m["is_lead"]:
        return f"{text}\n\n---\nWorkspace now (for you, not from the user):\n{await board(ws)}", text
    return text, text
