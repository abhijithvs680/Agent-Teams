"""Teams data in Postgres: workspaces, context, members (and their conversations), tasks, runs, messages,
approvals, artifacts, decisions, events, the action log and claims.

Screens read through `listing` and `workspace_view`, one query each: the database is a network round trip
away (about 0.24 s), so a screen never pays for one query per part.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid

from .. import db as pg

DB: pg.AsyncDatabase | None = None

STAGES = ["discovery", "planning", "working", "review", "delivery"]
STAGE_LABEL = {"discovery": "Discovery", "planning": "Planning", "working": "Working", "review": "Review",
               "delivery": "Delivery"}
CONTEXT_PARTS = ["goal", "scope", "audience", "requirements", "constraints", "approach", "success"]
TASK_STATUSES = ["backlog", "ready", "in_progress", "waiting", "blocked", "review", "done", "cancelled"]
OPEN_TASK = ("backlog", "ready", "in_progress", "waiting", "blocked", "review")
MAX_RUNS_LIMIT = 8  # runs at the same time in one workspace (the workspace setting goes from 1 to this)


class Refused(Exception):
    """A request that breaks a rule (unknown member, a cycle in dependencies, ...); shown to the agent or user."""


def now() -> float:
    return time.time()


def _d(row) -> dict:
    return dict(zip(row.keys(), row)) if row is not None else None


async def rows(query: str, params=()) -> list[dict]:
    async with DB.execute(query, params) as cur:
        return [_d(r) for r in await cur.fetchall()]


async def one(query: str, params=()) -> dict | None:
    async with DB.execute(query, params) as cur:
        return _d(await cur.fetchone())


async def run(query: str, params=()) -> None:
    await DB.execute(query, params)


# ------------------------------------------------------------------------------------------- schema

TABLES = [
    # Each member's conversation: its saved steps are LangGraph checkpoints under the thread id.
    """CREATE TABLE IF NOT EXISTS threads (
        id TEXT PRIMARY KEY, uid BIGINT NOT NULL, title TEXT, created DOUBLE PRECISION, updated DOUBLE PRECISION,
        profile TEXT NOT NULL DEFAULT 'default', mode TEXT NOT NULL DEFAULT 'auto', team_ws TEXT,
        deleted_at DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS threads_ws ON threads (team_ws)",
    """CREATE TABLE IF NOT EXISTS team_workspaces (
        id TEXT PRIMARY KEY, uid BIGINT NOT NULL, title TEXT NOT NULL,
        title_by TEXT NOT NULL DEFAULT 'goal', goal TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'discovery',
        summary TEXT NOT NULL DEFAULT '', paused BOOLEAN NOT NULL DEFAULT FALSE, mode TEXT NOT NULL DEFAULT 'auto',
        max_runs INTEGER NOT NULL DEFAULT 8, created DOUBLE PRECISION NOT NULL, updated DOUBLE PRECISION NOT NULL,
        deleted_at DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS team_workspaces_uid ON team_workspaces (uid, updated DESC)",
    """CREATE TABLE IF NOT EXISTS team_context (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, part TEXT NOT NULL, version INTEGER NOT NULL,
        body TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, author TEXT NOT NULL,
        created DOUBLE PRECISION NOT NULL, UNIQUE (workspace_id, part, version))""",
    """CREATE TABLE IF NOT EXISTS team_members (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
        instructions TEXT NOT NULL DEFAULT '', profile TEXT NOT NULL, groups TEXT NOT NULL,
        thread_id TEXT NOT NULL, is_lead BOOLEAN NOT NULL DEFAULT FALSE, parent_id BIGINT,
        temporary BOOLEAN NOT NULL DEFAULT FALSE, depth INTEGER NOT NULL DEFAULT 0, origin TEXT NOT NULL,
        created DOUBLE PRECISION NOT NULL, removed_at DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS team_members_ws ON team_members (workspace_id, id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS team_members_thread ON team_members (thread_id)",
    """CREATE TABLE IF NOT EXISTS team_tasks (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, num TEXT NOT NULL, parent_id BIGINT,
        title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', expected_output TEXT NOT NULL DEFAULT '',
        acceptance TEXT NOT NULL DEFAULT '[]', priority INTEGER NOT NULL DEFAULT 2, status TEXT NOT NULL,
        assignee_id BIGINT, created_by TEXT NOT NULL, result TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0, created DOUBLE PRECISION NOT NULL, updated DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS team_tasks_ws ON team_tasks (workspace_id, id)",
    """CREATE TABLE IF NOT EXISTS team_task_deps (
        task_id BIGINT NOT NULL, depends_on BIGINT NOT NULL, PRIMARY KEY (task_id, depends_on))""",
    """CREATE TABLE IF NOT EXISTS team_runs (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, member_id BIGINT NOT NULL, task_id BIGINT,
        kind TEXT NOT NULL, input TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 1,
        hops INTEGER NOT NULL DEFAULT 0, message_id BIGINT,
        thread_id TEXT NOT NULL, turn_id TEXT, tokens BIGINT NOT NULL DEFAULT 0, steps INTEGER NOT NULL DEFAULT 0,
        error TEXT, reply TEXT, lease_owner TEXT, lease_until DOUBLE PRECISION, created DOUBLE PRECISION NOT NULL,
        started DOUBLE PRECISION, ended DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS team_runs_queue ON team_runs (status, id)",
    "CREATE INDEX IF NOT EXISTS team_runs_ws ON team_runs (workspace_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS team_runs_member ON team_runs (member_id, id DESC)",
    """CREATE TABLE IF NOT EXISTS team_messages (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, task_id BIGINT, sender TEXT NOT NULL,
        kind TEXT NOT NULL, body TEXT NOT NULL, ref TEXT, created DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS team_messages_ws ON team_messages (workspace_id, task_id, id DESC)",
    """CREATE TABLE IF NOT EXISTS team_decisions (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, decision TEXT NOT NULL, rationale TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL, by TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS team_approvals (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, kind TEXT NOT NULL, run_id BIGINT, member_id BIGINT,
        task_id BIGINT, requested_by TEXT NOT NULL, summary TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'open', note TEXT NOT NULL DEFAULT '', decided_by TEXT,
        created DOUBLE PRECISION NOT NULL, decided DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS team_approvals_open ON team_approvals (workspace_id, status)",
    """CREATE TABLE IF NOT EXISTS team_artifacts (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, key TEXT NOT NULL, version INTEGER NOT NULL,
        kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
        author TEXT NOT NULL, status TEXT NOT NULL, task_ids TEXT NOT NULL DEFAULT '[]',
        created DOUBLE PRECISION NOT NULL, UNIQUE (workspace_id, key, version))""",
    """CREATE TABLE IF NOT EXISTS team_events (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, run_id BIGINT, member TEXT, type TEXT NOT NULL,
        text TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS team_events_ws ON team_events (workspace_id, id DESC)",
    # The action log: every call of a tool with effects outside this app ("act"), who asked, who approved, the result.
    """CREATE TABLE IF NOT EXISTS team_actions (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, run_id BIGINT, member_id BIGINT, member TEXT NOT NULL,
        tool TEXT NOT NULL, label TEXT NOT NULL, source TEXT NOT NULL, args TEXT NOT NULL, result TEXT NOT NULL,
        ok BOOLEAN NOT NULL, approved_by TEXT, created DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS team_actions_ws ON team_actions (workspace_id, id DESC)",
    # Action rules: per workspace, how a tool that acts outside this app is treated: "ask" (a card each time, the
    # default), "allow" (runs without asking) or "block" (members never get it). tool "*" is the default for the rest.
    """CREATE TABLE IF NOT EXISTS team_action_rules (
        workspace_id TEXT NOT NULL, tool TEXT NOT NULL, rule TEXT NOT NULL, updated DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (workspace_id, tool))""",
    """CREATE TABLE IF NOT EXISTS team_claims (
        object_key TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, member_id BIGINT NOT NULL, member TEXT NOT NULL,
        until DOUBLE PRECISION NOT NULL)""",
    "ALTER TABLE team_runs ADD COLUMN IF NOT EXISTS files TEXT",  # attachment ids the user sent with the message
    "ALTER TABLE team_workspaces ADD COLUMN IF NOT EXISTS remote BOOLEAN NOT NULL DEFAULT FALSE",  # remote.py
    # setup (the page's setup steps; nothing runs), proposing (only the Leader runs), live (started). Workspaces
    # from before setup existed are live.
    "ALTER TABLE team_workspaces ADD COLUMN IF NOT EXISTS phase TEXT NOT NULL DEFAULT 'live'",
    "ALTER TABLE team_runs ADD COLUMN IF NOT EXISTS job_id BIGINT",  # a run of an ongoing job (triggers.py)
    "ALTER TABLE team_runs ADD COLUMN IF NOT EXISTS event_id BIGINT",  # the event that queued it
    "CREATE INDEX IF NOT EXISTS team_runs_job ON team_runs (job_id, status) WHERE job_id IS NOT NULL",
]
PHASES = ("setup", "proposing", "live")


async def create_tables(db: pg.AsyncDatabase) -> None:
    global DB
    DB = db
    for statement in TABLES:
        await db.execute(statement)


# ------------------------------------------------------------------------------------------- reads

LISTING = """
SELECT w.id, w.title, w.stage, w.summary, w.paused, w.remote, w.updated, w.phase,
  (SELECT COUNT(*) FROM team_approvals a WHERE a.workspace_id=w.id AND a.status='open') AS waiting,
  (SELECT COUNT(*) FROM team_tasks t WHERE t.workspace_id=w.id AND t.status<>'cancelled') AS tasks,
  (SELECT COUNT(*) FROM team_tasks t WHERE t.workspace_id=w.id AND t.status='done') AS done,
  (SELECT COUNT(*) FROM team_runs r WHERE r.workspace_id=w.id AND r.status='running') AS running,
  (SELECT COUNT(*) FROM team_members m WHERE m.workspace_id=w.id AND m.removed_at IS NULL) AS members,
  (SELECT string_agg(m.name, ', ' ORDER BY r.id) FROM team_runs r JOIN team_members m ON m.id=r.member_id
     WHERE r.workspace_id=w.id AND r.status='running') AS working
FROM team_workspaces w WHERE w.uid=? AND w.deleted_at IS NULL ORDER BY w.updated DESC LIMIT 100
"""


async def listing(uid: int) -> list[dict]:
    return await rows(LISTING, (uid,))


VIEW = """
SELECT row_to_json(w) AS ws,
 (SELECT COALESCE(json_agg(x ORDER BY x.is_lead DESC, x.id), '[]') FROM (
    SELECT m.id, m.name, m.role, m.instructions, m.profile, m.groups, m.thread_id, m.is_lead, m.parent_id,
      m.temporary, m.depth, m.origin, m.created, m.removed_at,
      (SELECT r.status FROM team_runs r WHERE r.member_id=m.id ORDER BY r.id DESC LIMIT 1) AS run_status,
      (SELECT COALESCE(SUM(r.tokens), 0) FROM team_runs r WHERE r.member_id=m.id) AS tokens,
      (SELECT COUNT(*) FROM team_runs r WHERE r.member_id=m.id) AS runs
    FROM team_members m WHERE m.workspace_id=w.id AND (m.removed_at IS NULL OR m.temporary)) x) AS members,
 (SELECT COALESCE(json_agg(t ORDER BY t.id), '[]') FROM (
    SELECT t.*, (SELECT COALESCE(json_agg(d.depends_on), '[]') FROM team_task_deps d WHERE d.task_id=t.id) AS deps
    FROM team_tasks t WHERE t.workspace_id=w.id) t) AS tasks,
 (SELECT COALESCE(json_agg(c ORDER BY c.part, c.version), '[]') FROM (
    SELECT id, part, version, summary, status, author, created, left(body, 4000) AS body FROM team_context
    WHERE workspace_id=w.id AND status IN ('approved', 'draft')) c) AS context,
 (SELECT COALESCE(json_agg(m ORDER BY m.id), '[]') FROM (
    SELECT * FROM team_messages WHERE workspace_id=w.id AND task_id IS NULL ORDER BY id DESC LIMIT 50) m) AS messages,
 (SELECT COALESCE(json_agg(a ORDER BY a.id), '[]') FROM (
    SELECT * FROM team_approvals WHERE workspace_id=w.id AND (status='open' OR id IN (
      SELECT (ref::json->>'approval')::bigint FROM team_messages WHERE workspace_id=w.id AND kind='card'
      ORDER BY id DESC LIMIT 120))) a) AS approvals,
 (SELECT COALESCE(json_agg(d ORDER BY d.id DESC), '[]') FROM (
    SELECT * FROM team_decisions WHERE workspace_id=w.id ORDER BY id DESC LIMIT 30) d) AS decisions,
 (SELECT COALESCE(json_agg(a ORDER BY a.key), '[]') FROM (
    SELECT DISTINCT ON (key) id, key, version, kind, title, summary, author, status, task_ids, created
    FROM team_artifacts WHERE workspace_id=w.id ORDER BY key, version DESC) a) AS artifacts,
 (SELECT COALESCE(json_agg(r ORDER BY r.id DESC), '[]') FROM (
    SELECT id, member_id, task_id, job_id, kind, status, attempt, thread_id, turn_id, tokens, steps, error,
      left(reply, 300) AS reply, created, started, ended
    FROM team_runs WHERE workspace_id=w.id ORDER BY id DESC LIMIT 60) r) AS runs,
 (SELECT COALESCE(json_agg(s ORDER BY s.id), '[]') FROM (
    SELECT s.id, s.slug, s.name, s.description, s.fields, s.key_field,
      (SELECT COUNT(*) FROM record_rows x WHERE x.set_id=s.id AND x.deleted_at IS NULL) AS rows
    FROM record_sets s WHERE s.workspace_id=w.id AND s.archived_at IS NULL) s) AS records,
 (SELECT COUNT(*) FROM mcp_servers WHERE workspace_id=w.id AND enabled) + (SELECT COUNT(*) FROM api_packs WHERE workspace_id=w.id AND enabled) AS connected,
 (SELECT COALESCE(json_agg(t ORDER BY t.id), '[]') FROM (
    SELECT id, kind, name, description, cron, tz, next_at, token_prefix, signing_secret <> '' AS signed,
      left(sample, 4000) AS sample, last_fired, enabled, created, created_by, token_sealed <> '' AS url_kept
    FROM team_triggers WHERE workspace_id=w.id AND removed_at IS NULL) t) AS triggers,
 (SELECT COALESCE(json_agg(j ORDER BY j.id), '[]') FROM (
    SELECT j.id, j.member_id, m.name AS member, j.title, j.instructions, j.output, j.trigger_ids, j.status,
      left(j.memory, 3000) AS memory, j.last_run_id, j.last_result, j.last_at, j.max_runs_per_day, j.runs_day,
      j.runs_today, j.run_at_start, j.proposed_by, j.created
    FROM team_jobs j LEFT JOIN team_members m ON m.id=j.member_id
    WHERE j.workspace_id=w.id AND j.removed_at IS NULL) j) AS jobs,
 (SELECT COALESCE(json_agg(e ORDER BY e.id DESC), '[]') FROM (
    SELECT e.id, e.trigger_id, e.source, left(e.payload, 600) AS payload, e.status, e.routed, e.received
    FROM team_trigger_events e WHERE e.workspace_id=w.id ORDER BY e.id DESC LIMIT 20) e) AS events
FROM team_workspaces w WHERE w.id=? AND w.uid=? AND w.deleted_at IS NULL
"""


def _json(value, default):
    if value is None:
        return default
    return json.loads(value) if isinstance(value, str) else value


async def workspace_view(workspace_id: str, uid: int) -> dict | None:
    """Everything a workspace screen shows, in one round trip."""
    row = await one(VIEW, (workspace_id, uid))
    if not row:
        return None
    out = {k: _json(v, [] if k != "ws" else {}) for k, v in row.items()}
    for m in out["members"]:
        m["groups"] = _json(m["groups"], [])
    for t in out["tasks"]:
        t["acceptance"] = _json(t["acceptance"], [])
    for a in out["approvals"]:
        a["detail"] = _json(a["detail"], {})
    for m in out["messages"]:
        m["ref"] = _json(m["ref"], None)
    for a in out["artifacts"]:
        a["task_ids"] = _json(a["task_ids"], [])
    for s in out["records"]:
        s["fields"] = _json(s["fields"], [])
    for j in out["jobs"]:
        j["trigger_ids"] = _json(j["trigger_ids"], [])
    for e in out["events"]:
        e["routed"] = _json(e["routed"], [])
    return out


async def workspace(workspace_id: str, uid: int | None = None) -> dict:
    query = "SELECT * FROM team_workspaces WHERE id=? AND deleted_at IS NULL"
    params: tuple = (workspace_id,)
    if uid is not None:
        query += " AND uid=?"
        params += (uid,)
    w = await one(query, params)
    if not w:
        raise LookupError("Workspace not found")
    return w


async def touch(workspace_id: str) -> None:
    await run("UPDATE team_workspaces SET updated=? WHERE id=?", (now(), workspace_id))


# ------------------------------------------------------------------------------------------- workspaces

async def create_workspace(uid: int, goal: str, mode: str = "auto", phase: str = "live") -> dict:
    workspace_id = uuid.uuid4().hex
    title = re.sub(r"\s+", " ", goal).strip()[:60] or "New workspace"
    t = now()
    # One round trip (each costs ~250 ms to Neon): the workspace and its goal, the row back.
    return await one(
        "WITH w AS (INSERT INTO team_workspaces (id, uid, title, goal, mode, phase, created, updated)"
        " VALUES (?,?,?,?,?,?,?,?) RETURNING *),"
        " c AS (INSERT INTO team_context (workspace_id, part, version, body, summary, status, author, created)"
        " SELECT id, 'goal', 1, ?, ?, 'approved', 'you', ? FROM w)"
        " SELECT * FROM w",
        (workspace_id, uid, title, goal, mode, phase, t, t, goal, goal[:200], t))


async def update_workspace(workspace_id: str, **values) -> None:
    allowed = {"title", "title_by", "stage", "summary", "paused", "mode", "max_runs", "phase"}
    sets = [(k, v) for k, v in values.items() if k in allowed and v is not None]
    if not sets:
        return
    await run(f"UPDATE team_workspaces SET {', '.join(k + '=?' for k, _ in sets)}, updated=? WHERE id=?",
              (*[v for _, v in sets], now(), workspace_id))


# ------------------------------------------------------------------------------------------- members

def _member(m: dict | None) -> dict | None:
    if m:
        m["groups"] = _json(m["groups"], [])
    return m


async def member(member_id: int, workspace_id: str | None = None) -> dict:
    m = await one("SELECT * FROM team_members WHERE id=?" + (" AND workspace_id=?" if workspace_id else ""),
                  (member_id, workspace_id) if workspace_id else (member_id,))
    if not m:
        raise Refused(f"No member #{member_id} in this workspace.")
    return _member(m)


async def member_of_thread(thread_id: str) -> dict | None:
    return _member(await one("SELECT * FROM team_members WHERE thread_id=?", (thread_id,)))


async def members(workspace_id: str, active: bool = True) -> list[dict]:
    found = await rows("SELECT * FROM team_members WHERE workspace_id=?"
                       + (" AND removed_at IS NULL" if active else "") + " ORDER BY is_lead DESC, id", (workspace_id,))
    return [_member(m) for m in found]


async def member_named(workspace_id: str, name: str) -> dict:
    m = await one("SELECT * FROM team_members WHERE workspace_id=? AND lower(name)=lower(?) AND removed_at IS NULL",
                  (workspace_id, name.strip()))
    if not m:
        names = ", ".join(x["name"] for x in await members(workspace_id))
        raise Refused(f"No member named {name!r}. Members: {names}.")
    return _member(m)


async def lead(workspace_id: str) -> dict:
    return _member(await one("SELECT * FROM team_members WHERE workspace_id=? AND is_lead", (workspace_id,)))


_LEADS: dict[str, dict] = {}


async def lead_ref(workspace_id: str) -> dict | None:
    """The Leader's id, name and session, to queue work for it: they never change, so after the first lookup
    this costs no query. Use lead() for the rest of the row."""
    hit = _LEADS.get(workspace_id)
    if hit is None:
        m = await one("SELECT id, name, thread_id FROM team_members WHERE workspace_id=? AND is_lead", (workspace_id,))
        if not m:
            return None
        hit = _LEADS[workspace_id] = m
    return dict(hit)


async def add_member(ws: dict, name: str, role: str, profile: str, groups: list[str], *, instructions: str = "",
                     origin: str, is_lead: bool = False, parent: dict | None = None, temporary: bool = False) -> dict:
    name = re.sub(r"\s+", " ", name).strip()[:40]
    if not name:
        raise Refused("Give the member a name.")
    thread_id = uuid.uuid4().hex
    t = now()
    # One round trip: the name check, then the member's conversation (owned by the workspace's owner) and the member. Nothing is written when the name is taken.
    m = await one(
        "WITH free AS (SELECT NOT EXISTS (SELECT 1 FROM team_members WHERE workspace_id=? AND lower(name)=lower(?)"
        " AND removed_at IS NULL) AS ok),"
        " th AS (INSERT INTO threads (id, uid, title, created, updated, profile, mode, team_ws)"
        " SELECT ?, ?, ?, ?, ?, ?, ?, ? FROM free WHERE ok RETURNING id)"
        " INSERT INTO team_members (workspace_id, name, role, instructions, profile, groups, thread_id, is_lead,"
        " parent_id, temporary, depth, origin, created)"
        " SELECT ?, ?, ?, ?, ?, ?, th.id, ?, CAST(? AS BIGINT), ?, ?, ?, ? FROM th RETURNING *",
        (ws["id"], name,
         thread_id, ws["uid"], f"{ws['title']} · {name}", t, t, profile, ws["mode"], ws["id"],
         ws["id"], name, role.strip()[:300] or name, instructions.strip()[:4000], profile, json.dumps(groups),
         is_lead, parent["id"] if parent else None, temporary, (parent["depth"] + 1) if parent else 0, origin, t))
    if not m:
        raise Refused(f"There is already a member named {name}.")
    return _member(m)


async def update_member(member_id: int, **values) -> None:
    allowed = {"name", "role", "instructions", "profile", "groups"}
    sets = [(k, json.dumps(v) if k == "groups" else v) for k, v in values.items() if k in allowed and v is not None]
    if sets:
        await run(f"UPDATE team_members SET {', '.join(k + '=?' for k, _ in sets)} WHERE id=?",
                  (*[v for _, v in sets], member_id))
    if values.get("profile"):
        await run("UPDATE threads SET profile=? WHERE id=(SELECT thread_id FROM team_members WHERE id=?)",
                  (values["profile"], member_id))


async def remove_member(member_id: int) -> None:
    await run("UPDATE team_members SET removed_at=? WHERE id=? AND NOT is_lead", (now(), member_id))
    await run("UPDATE team_tasks SET assignee_id=NULL, status='backlog', updated=? WHERE assignee_id=? AND status IN"
              " ('ready', 'backlog', 'blocked')", (now(), member_id))


# ------------------------------------------------------------------------------------------- tasks

def _task(t: dict | None) -> dict | None:
    if t:
        t["acceptance"] = _json(t["acceptance"], [])
    return t


async def task(task_id: int, workspace_id: str) -> dict:
    t = await one("SELECT * FROM team_tasks WHERE id=? AND workspace_id=?", (task_id, workspace_id))
    if not t:
        raise Refused(f"No task #{task_id} in this workspace.")
    t = _task(t)
    t["deps"] = [r["depends_on"] for r in await rows("SELECT depends_on FROM team_task_deps WHERE task_id=?", (task_id,))]
    return t


async def tasks(workspace_id: str) -> list[dict]:
    found = [_task(t) for t in await rows("SELECT * FROM team_tasks WHERE workspace_id=? ORDER BY id", (workspace_id,))]
    deps = await rows("SELECT d.task_id, d.depends_on FROM team_task_deps d JOIN team_tasks t ON t.id=d.task_id"
                      " WHERE t.workspace_id=?", (workspace_id,))
    by = {}
    for d in deps:
        by.setdefault(d["task_id"], []).append(d["depends_on"])
    for t in found:
        t["deps"] = by.get(t["id"], [])
    return found


async def _would_cycle(workspace_id: str, task_id: int, depends_on: list[int]) -> bool:
    graph: dict[int, list[int]] = {}
    for d in await rows("SELECT d.task_id, d.depends_on FROM team_task_deps d JOIN team_tasks t ON t.id=d.task_id"
                        " WHERE t.workspace_id=?", (workspace_id,)):
        graph.setdefault(d["task_id"], []).append(d["depends_on"])
    graph[task_id] = list(depends_on)
    seen, stack = set(), list(depends_on)
    while stack:
        node = stack.pop()
        if node == task_id:
            return True
        if node not in seen:
            seen.add(node)
            stack.extend(graph.get(node, []))
    return False


async def create_task(workspace_id: str, by: str, title: str, *, description: str = "", expected_output: str = "",
                      acceptance: list[str] | None = None, assignee_id: int | None = None,
                      depends_on: list[int] | None = None, parent_id: int | None = None, priority: int = 2) -> dict:
    title = title.strip()[:200]
    if not title:
        raise Refused("A task needs a title.")
    depends_on = [int(d) for d in dict.fromkeys(depends_on or [])]
    known = {r["id"] for r in await rows("SELECT id FROM team_tasks WHERE workspace_id=?", (workspace_id,))}
    if missing := [d for d in depends_on if d not in known]:
        raise Refused(f"Unknown tasks in depends_on: {missing}.")
    if parent_id is not None and parent_id not in known:
        raise Refused(f"No parent task #{parent_id}.")
    if assignee_id is not None:
        await member(assignee_id, workspace_id)
    # Numbers are taken one at a time per workspace: the Leader creates several tasks at once (parallel tool
    # calls), and each counting the existing tasks at the same moment gave three tasks the number 1.
    async with _NUMBERING.setdefault(workspace_id, asyncio.Lock()):
        return await _insert_task(workspace_id, by, title, description, expected_output, acceptance, assignee_id,
                                  depends_on, parent_id, priority)


_NUMBERING: dict[str, asyncio.Lock] = {}


async def _insert_task(workspace_id, by, title, description, expected_output, acceptance, assignee_id, depends_on,
                       parent_id, priority) -> dict:
    if parent_id is not None:
        parent = await one("SELECT num FROM team_tasks WHERE id=?", (parent_id,))
        last = await one("SELECT COALESCE(MAX(CAST(split_part(num, '.', -1) AS INTEGER)), 0) AS n FROM team_tasks"
                         " WHERE parent_id=? AND split_part(num, '.', -1) ~ '^[0-9]+$'", (parent_id,))
        num = f"{parent['num']}.{last['n'] + 1}"
    else:
        last = await one("SELECT COALESCE(MAX(CAST(num AS INTEGER)), 0) AS n FROM team_tasks"
                         " WHERE workspace_id=? AND parent_id IS NULL AND num ~ '^[0-9]+$'", (workspace_id,))
        num = str(last["n"] + 1)
    t = now()
    created = await one(
        "INSERT INTO team_tasks (workspace_id, num, parent_id, title, description, expected_output, acceptance, priority,"
        " status, assignee_id, created_by, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
        (workspace_id, num, parent_id, title, description.strip()[:6000], expected_output.strip()[:2000],
         json.dumps([a.strip()[:400] for a in acceptance or [] if a.strip()][:12]), max(1, min(3, int(priority))),
         "backlog", assignee_id, by, t, t))
    for d in depends_on:
        await run("INSERT INTO team_task_deps (task_id, depends_on) VALUES (?,?) ON CONFLICT DO NOTHING", (created["id"], d))
    return await task(created["id"], workspace_id)


async def set_deps(workspace_id: str, task_id: int, depends_on: list[int]) -> None:
    if await _would_cycle(workspace_id, task_id, depends_on):
        raise Refused("Those dependencies would make a cycle.")
    await run("DELETE FROM team_task_deps WHERE task_id=?", (task_id,))
    for d in dict.fromkeys(depends_on):
        await run("INSERT INTO team_task_deps (task_id, depends_on) VALUES (?,?) ON CONFLICT DO NOTHING", (task_id, int(d)))


async def update_task(task_id: int, **values) -> None:
    allowed = {"title", "description", "expected_output", "acceptance", "priority", "status", "assignee_id", "result",
               "attempts"}
    sets = [(k, json.dumps(v) if k == "acceptance" else v) for k, v in values.items() if k in allowed]
    if sets:
        await run(f"UPDATE team_tasks SET {', '.join(k + '=?' for k, _ in sets)}, updated=? WHERE id=?",
                  (*[v for _, v in sets], now(), task_id))


async def deps_done(task_id: int) -> bool:
    left = await one("SELECT COUNT(*) AS n FROM team_task_deps d JOIN team_tasks t ON t.id=d.depends_on"
                     " WHERE d.task_id=? AND t.status NOT IN ('done', 'cancelled')", (task_id,))
    return left["n"] == 0


async def open_children(task_id: int) -> list[dict]:
    return await rows("SELECT id, num, title, status FROM team_tasks WHERE parent_id=? AND status NOT IN"
                      " ('done', 'cancelled')", (task_id,))


async def dependents(task_id: int) -> list[dict]:
    return [_task(t) for t in await rows(
        "SELECT t.* FROM team_task_deps d JOIN team_tasks t ON t.id=d.task_id WHERE d.depends_on=?", (task_id,))]


# ------------------------------------------------------------------------------------------- conversation

async def post(workspace_id: str, sender: str, kind: str, body: str, ref: dict | None = None,
               task_id: int | None = None, touch: bool = False) -> dict:
    """A message in the conversation; `touch` also marks the workspace updated, in the same round trip."""
    t = now()
    insert = ("INSERT INTO team_messages (workspace_id, task_id, sender, kind, body, ref, created)"
              " VALUES (?,?,?,?,?,?,?) RETURNING *")
    params = (workspace_id, task_id, sender, kind, body[:20000], json.dumps(ref) if ref else None, t)
    if touch:
        m = await one(f"WITH m AS ({insert}), u AS (UPDATE team_workspaces SET updated=? WHERE id=?) SELECT * FROM m",
                      params + (t, workspace_id))
    else:
        m = await one(insert, params)
    m["ref"] = ref
    return m


async def messages(workspace_id: str, before: int | None = None, task_id: int | None = None, limit: int = 60) -> list[dict]:
    query = "SELECT * FROM team_messages WHERE workspace_id=? AND task_id " + ("=?" if task_id else "IS NULL")
    params: tuple = (workspace_id, task_id) if task_id else (workspace_id,)
    if before:
        query += " AND id<?"
        params += (before,)
    found = await rows(query + " ORDER BY id DESC LIMIT ?", (*params, limit))
    for m in found:
        m["ref"] = _json(m["ref"], None)
    return list(reversed(found))


async def open_approval(workspace_id: str, kind: str, requested_by: str, summary: str, detail: dict, *,
                        run_id: int | None = None, member_id: int | None = None, task_id: int | None = None) -> dict:
    """A decision that waits for the user: a row for Overview's 'Waiting for you' and a card in the conversation."""
    a = await one("INSERT INTO team_approvals (workspace_id, kind, run_id, member_id, task_id, requested_by, summary,"
                  " detail, created) VALUES (?,?,?,?,?,?,?,?,?) RETURNING *",
                  (workspace_id, kind, run_id, member_id, task_id, requested_by, summary[:400], json.dumps(detail), now()))
    a["detail"] = detail
    msg = await post(workspace_id, requested_by, "card", summary[:400], {"approval": a["id"]})
    return {**a, "message": msg}


async def approval(approval_id: int, workspace_id: str) -> dict:
    a = await one("SELECT * FROM team_approvals WHERE id=? AND workspace_id=?", (approval_id, workspace_id))
    if not a:
        raise Refused("That card is not in this workspace.")
    a["detail"] = _json(a["detail"], {})
    return a


async def close_approval(approval_id: int, status: str, note: str = "", by: str = "you") -> bool:
    """Close an open card; False when it was already closed (a second click, another tab)."""
    closed = await one("UPDATE team_approvals SET status=?, note=?, decided_by=?, decided=? WHERE id=? AND status='open'"
                       " RETURNING id", (status, note[:2000], by, now(), approval_id))
    return bool(closed)


async def open_approvals(workspace_id: str) -> list[dict]:
    found = await rows("SELECT * FROM team_approvals WHERE workspace_id=? AND status='open' ORDER BY id", (workspace_id,))
    for a in found:
        a["detail"] = _json(a["detail"], {})
    return found


# ------------------------------------------------------------------------------------------- context, decisions

async def approved_context(workspace_id: str) -> list[dict]:
    return await rows("SELECT part, version, summary, body FROM team_context WHERE workspace_id=? AND status='approved'"
                      " ORDER BY part", (workspace_id,))


async def propose_context(workspace_id: str, part: str, body: str, summary: str, author: str) -> dict:
    if part not in CONTEXT_PARTS:
        raise Refused(f"Unknown context part {part!r}. Parts: {', '.join(CONTEXT_PARTS)}.")
    last = await one("SELECT COALESCE(MAX(version), 0) AS v FROM team_context WHERE workspace_id=? AND part=?",
                     (workspace_id, part))
    await run("UPDATE team_context SET status='replaced' WHERE workspace_id=? AND part=? AND status='draft'",
              (workspace_id, part))
    return await one("INSERT INTO team_context (workspace_id, part, version, body, summary, status, author, created)"
                     " VALUES (?,?,?,?,?,?,?,?) RETURNING *",
                     (workspace_id, part, last["v"] + 1, body[:20000], summary[:300], "draft", author, now()))


async def decide_context(workspace_id: str, part: str, version: int, approve: bool) -> None:
    if approve:
        await run("UPDATE team_context SET status='replaced' WHERE workspace_id=? AND part=? AND status='approved'",
                  (workspace_id, part))
    await run("UPDATE team_context SET status=? WHERE workspace_id=? AND part=? AND version=?",
              ("approved" if approve else "rejected", workspace_id, part, version))


async def add_decision(workspace_id: str, decision: str, rationale: str, by: str, status: str = "accepted") -> dict:
    return await one("INSERT INTO team_decisions (workspace_id, decision, rationale, status, by, created)"
                     " VALUES (?,?,?,?,?,?) RETURNING *", (workspace_id, decision[:500], rationale[:2000], status, by, now()))


async def decisions(workspace_id: str, limit: int = 12) -> list[dict]:
    return await rows("SELECT decision, rationale, by FROM team_decisions WHERE workspace_id=? AND status='accepted'"
                      " ORDER BY id DESC LIMIT ?", (workspace_id, limit))


# ------------------------------------------------------------------------------------------- artifacts

ARTIFACT_KINDS = ["research", "analysis", "plan", "report", "brief", "spec", "checklist", "data", "draft", "notes"]


def slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "artifact"


async def write_artifact(workspace_id: str, author: str, kind: str, title: str, body: str, summary: str = "",
                         task_ids: list[int] | None = None, key: str | None = None) -> dict:
    if kind not in ARTIFACT_KINDS:
        raise Refused(f"Unknown kind {kind!r}. Kinds: {', '.join(ARTIFACT_KINDS)}.")
    key = key or slug(title)
    last = await one("SELECT COALESCE(MAX(version), 0) AS v FROM team_artifacts WHERE workspace_id=? AND key=?",
                     (workspace_id, key))
    return await one("INSERT INTO team_artifacts (workspace_id, key, version, kind, title, body, summary, author, status,"
                     " task_ids, created) VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id, key, version, kind, title, status",
                     (workspace_id, key, last["v"] + 1, kind, title[:200], body[:200000], summary[:400], author,
                      "draft", json.dumps(task_ids or []), now()))


async def artifact_versions(workspace_id: str, key: str) -> list[dict]:
    found = await rows("SELECT id, key, version, kind, title, body, summary, author, status, task_ids, created"
                       " FROM team_artifacts WHERE workspace_id=? AND key=? ORDER BY version DESC", (workspace_id, key))
    for a in found:
        a["task_ids"] = _json(a["task_ids"], [])
    return found


async def set_artifact_status(workspace_id: str, key: str, version: int, status: str) -> None:
    await run("UPDATE team_artifacts SET status=? WHERE workspace_id=? AND key=? AND version=?",
              (status, workspace_id, key, version))


# ------------------------------------------------------------------------------------------- activity

async def event(workspace_id: str, type_: str, text: str, member: str | None = None, run_id: int | None = None) -> None:
    await run("INSERT INTO team_events (workspace_id, run_id, member, type, text, created) VALUES (?,?,?,?,?,?)",
              (workspace_id, run_id, member, type_, text[:500], now()))


async def activity(workspace_id: str, member: str | None = None, type_: str | None = None, limit: int = 80,
                   before: int | None = None) -> list[dict]:
    """One page of the workspace's events, newest first; `before` is the oldest event id the page already has."""
    query, params = "SELECT * FROM team_events WHERE workspace_id=?", [workspace_id]
    if before:
        query += " AND id<?"
        params.append(before)
    if member:
        query += " AND member=?"
        params.append(member)
    if type_:
        query += " AND type=?"
        params.append(type_)
    return await rows(query + " ORDER BY id DESC LIMIT ?", (*params, limit))


async def log_action(workspace_id: str, run_id: int | None, member_id: int | None, member: str, tool: str, label: str,
                     source: str, args: dict, result: str, ok: bool, approved_by: str | None) -> dict:
    return await one("INSERT INTO team_actions (workspace_id, run_id, member_id, member, tool, label, source, args, result,"
                     " ok, approved_by, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *",
                     (workspace_id, run_id, member_id, member, tool, label[:200], source,
                      json.dumps(args, ensure_ascii=False, default=str)[:8000], result[:8000], ok, approved_by, now()))


RULES = ("ask", "allow", "block")


async def action_rules(workspace_id: str) -> dict[str, str]:
    """{tool name or "*": rule}; a tool without its own rule follows "*", and without that, "ask"."""
    return {r["tool"]: r["rule"] for r in await rows("SELECT tool, rule FROM team_action_rules WHERE workspace_id=?",
                                                     (workspace_id,))}


async def set_action_rule(workspace_id: str, tool: str, rule: str | None) -> None:
    """rule None removes the tool's own rule (it follows the default again)."""
    if rule is None:
        await run("DELETE FROM team_action_rules WHERE workspace_id=? AND tool=?", (workspace_id, tool))
        return
    if rule not in RULES:
        raise Refused(f"A rule is one of {', '.join(RULES)}.")
    await run("INSERT INTO team_action_rules (workspace_id, tool, rule, updated) VALUES (?,?,?,?) ON CONFLICT"
              " (workspace_id, tool) DO UPDATE SET rule=EXCLUDED.rule, updated=EXCLUDED.updated",
              (workspace_id, tool, rule, now()))


def rule_for(rules: dict[str, str], tool: str) -> str:
    return rules.get(tool) or rules.get("*") or "ask"


async def actions(workspace_id: str, member_id: int | None = None, before: int | None = None, limit: int = 100) -> list[dict]:
    query, params = "SELECT * FROM team_actions WHERE workspace_id=?", [workspace_id]
    if member_id:
        query += " AND member_id=?"
        params.append(member_id)
    if before:
        query += " AND id<?"
        params.append(before)
    return await rows(query + " ORDER BY id DESC LIMIT ?", (*params, max(1, min(limit, 200))))
