"""The run queue: team_runs rows are the queue, a worker loop in each app process claims them.

- At most `max_runs` runs at once per workspace (a setting from 1 to 8, default 8), at most
  SUBAGENTS_PER_PARENT running subagents per parent member, at most PROCESS_MAX runs in one process.
  More than that waits in the queue. A member runs one turn at a time (its session is one conversation).
- A claimed run holds a lease that the process renews every 30 s. A run whose lease ran out (the process
  stopped) goes back to the queue, and its session continues from its last saved step: team runs save after
  every step (durability="async") so nothing done before the stop is repeated.
- A run that fails is retried up to MAX_ATTEMPTS times, then reported to the Leader.
- A workspace in setup runs nothing; while the Leader drafts its proposal ("proposing") only the Leader runs.
  Members' runs queued before the team is started (first-run tasks) wait until it is ("live").
- Ongoing jobs (triggers.py) queue "job" runs; events that arrive while a job's run waits are added to it.
- Runs act for the workspace's owner and go on with no page open: nothing outside this app's own sign-in is
  needed. A workspace that is stopped (paused) starts nothing new.
- The worker costs little while idle: it claims only after something was queued or finished, and checks for
  expired leases every RENEW seconds.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from langchain_core.messages import HumanMessage

from .. import auth, settings
from . import context, events, loops, permissions, store

log = logging.getLogger("agent_teams.runs")

OWNER = uuid.uuid4().hex  # this process, as the holder of leases
PROCESS_MAX = settings.TEAM_RUNS_PER_PROCESS
SUBAGENTS_PER_PARENT = 5
LEASE = 90.0
RENEW = 30.0
MAX_ATTEMPTS = 3
START_RETRY = 20  # seconds before a run that could not start is tried again (times the attempt)
REWORKS = 2  # extra runs for a member that ended without reporting its task
STEPS = settings.TEAM_STEPS  # model calls in one run before it must report
LEAD_STEPS = settings.TEAM_LEAD_STEPS
MAX_HOPS = 3  # member-to-member messages in a row before the chain must go through the Leader

HOOKS: dict = {}  # set by main.py: start, graph, pending, close_dangling, running, cfg, profiles, default_profile
REPLIED: set[int] = set()  # runs whose Leader already wrote to the user with team_reply
JOB_REPORTED: set[int] = set()  # job runs whose member already reported with job_report
PROMPTS: dict[int, str] = {}  # run id -> its system section, built once when the run starts
LOCAL: dict[int, asyncio.Task] = {}  # runs this process executes
REMOTE: dict = {}  # set by remote.py: event(ws, type, data), notice(ws, kind, text)
_dirty = asyncio.Event()
_worker: asyncio.Task | None = None


def poke() -> None:
    _dirty.set()


def publish_ws(ws: dict, type_: str, **data) -> None:
    events.publish(ws["uid"], ws["id"], type_, **data)
    if "event" in REMOTE:
        REMOTE["event"](ws, type_, data)


async def remote_notice(ws: dict, kind: str, text: str, who: str = "") -> None:
    """A notice for the owner's WhatsApp (blocked, done, failed; replies from `who`) when Remote control is on."""
    if "notice" in REMOTE:
        await REMOTE["notice"](ws, kind, text, who)


# ------------------------------------------------------------------------------------------- queueing

async def enqueue(ws: dict, m: dict, kind: str, text: str = "", task_id: int | None = None, hops: int = 0,
                  files: list[str] | None = None) -> dict:
    """Queue a run for a member. A message or notice for a member that already has one waiting is added to
    it, so a burst of results wakes the Leader once, not once per result."""
    if kind in ("chat", "notify") and not files and task_id is None:
        # One round trip: added to the member's waiting run, or else a new run.
        row = await store.one(
            "WITH merged AS (UPDATE team_runs SET input = input || ? WHERE id=(SELECT id FROM team_runs WHERE"
            " member_id=? AND status='queued' AND kind IN ('chat', 'notify') ORDER BY id LIMIT 1) RETURNING *),"
            " added AS (INSERT INTO team_runs (workspace_id, member_id, task_id, kind, input, status, thread_id, hops,"
            " created, files) SELECT ?, ?, NULL, ?, ?, 'queued', ?, ?, ?, NULL WHERE NOT EXISTS (SELECT 1 FROM merged)"
            " RETURNING *)"
            " SELECT *, TRUE AS was_merged FROM merged UNION ALL SELECT *, FALSE AS was_merged FROM added",
            ("\n\n" + text, m["id"], ws["id"], m["id"], kind, text[:20000], m["thread_id"], hops, store.now()))
        was_merged = row.pop("was_merged")
        if not was_merged:
            publish_ws(ws, "run", run=_public(row), member=m["name"])
        _dirty.set()
        return row
    if task_id is not None:
        # A task given to someone else: its queued run goes with it. Left with the old member, it waited behind
        # that member's other work (one turn at a time) and kept the new assignee from starting at all.
        await store.run("UPDATE team_runs SET status='cancelled', ended=? WHERE task_id=? AND status='queued'"
                        " AND member_id<>?", (store.now(), task_id, m["id"]))
        if await store.one("SELECT 1 AS x FROM team_runs WHERE task_id=? AND status IN ('queued', 'running', 'waiting')",
                           (task_id,)):
            return {}
    row = await store.one(
        "INSERT INTO team_runs (workspace_id, member_id, task_id, kind, input, status, thread_id, hops, created, files)"
        " VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING *",
        (ws["id"], m["id"], task_id, kind, text[:20000], "queued", m["thread_id"], hops, store.now(),
         json.dumps(files) if files else None))
    publish_ws(ws, "run", run=_public(row), member=m["name"])
    _dirty.set()
    return row


def _public(row: dict) -> dict:
    return {k: row.get(k) for k in ("id", "member_id", "task_id", "kind", "status", "attempt", "tokens", "steps",
                                    "error", "created", "started", "ended", "thread_id", "turn_id", "job_id")}


async def enqueue_job(ws: dict, job: dict, text: str, event_id: int | None = None,
                      capped: bool = True) -> tuple[str, dict | None]:
    """Queue a run of an ongoing job for the member who holds it. Added to the job's run that already waits in
    the queue when there is one ("merged"); else a new run if the job's runs today are under its cap ("queued"),
    or nothing ("skipped"). `capped=False` (a run the user asked for, the first run) does not check the cap."""
    m = await store.member(job["member_id"])
    if m["removed_at"]:
        return "no member", None
    merged = await store.one(
        "UPDATE team_runs SET input = left(input || ?, 60000) WHERE id=(SELECT id FROM team_runs WHERE job_id=? AND"
        " status='queued' ORDER BY id LIMIT 1) RETURNING id", ("\n\n" + text, job["id"]))
    if merged:
        _dirty.set()
        return "merged", merged
    day = time.strftime("%Y-%m-%d", time.gmtime())
    counted = await store.one(
        "UPDATE team_jobs SET runs_today=CASE WHEN runs_day=? THEN runs_today+1 ELSE 1 END, runs_day=? WHERE id=?"
        " AND (? OR runs_day<>? OR runs_today < max_runs_per_day) RETURNING runs_today",
        (day, day, job["id"], not capped, day))
    if not counted:
        return "skipped", None
    row = await store.one(
        "INSERT INTO team_runs (workspace_id, member_id, kind, input, status, thread_id, hops, created, job_id, event_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING *",
        (ws["id"], m["id"], "job", text[:20000], "queued", m["thread_id"], 0, store.now(), job["id"], event_id))
    publish_ws(ws, "run", run=_public(row), member=m["name"])
    _dirty.set()
    return "queued", row


async def notify_lead(ws: dict, text: str) -> None:
    lead = await store.lead_ref(ws["id"])
    if lead:
        await enqueue(ws, lead, "notify", text)


CLAIM = """
UPDATE team_runs SET status='running', lease_owner=?, lease_until=?, started=COALESCE(started, ?)
WHERE id = (
  SELECT r.id FROM team_runs r
  JOIN team_workspaces w ON w.id=r.workspace_id
  JOIN team_members m ON m.id=r.member_id
  WHERE r.status='queued' AND NOT w.paused AND w.deleted_at IS NULL
    AND (w.phase='live' OR (w.phase='proposing' AND m.is_lead))
    AND (SELECT COUNT(*) FROM team_runs x WHERE x.workspace_id=r.workspace_id AND x.status='running') < w.max_runs
    AND NOT EXISTS (SELECT 1 FROM team_runs y WHERE y.member_id=r.member_id AND y.status IN ('running', 'waiting'))
    AND (m.parent_id IS NULL OR (SELECT COUNT(*) FROM team_runs z JOIN team_members zm ON zm.id=z.member_id
         WHERE zm.parent_id=m.parent_id AND z.status='running') < ?)
  ORDER BY r.id FOR UPDATE OF r SKIP LOCKED LIMIT 1)
RETURNING *
"""


async def _claim() -> dict | None:
    t = time.time()
    return await store.one(CLAIM, (OWNER, t + LEASE, t, SUBAGENTS_PER_PARENT))


async def recover() -> list[int]:
    """Runs whose process stopped (lease ran out) go back to the queue; their sessions resume from the last step."""
    back = await store.rows("UPDATE team_runs SET status='queued', lease_owner=NULL, lease_until=NULL"
                            " WHERE status='running' AND (lease_until IS NULL OR lease_until < ?) RETURNING id",
                            (time.time(),))
    if back:
        _dirty.set()
    return [r["id"] for r in back]


async def _renew() -> None:
    while True:
        await asyncio.sleep(RENEW)
        try:
            if LOCAL:
                await store.run("UPDATE team_runs SET lease_until=? WHERE id = ANY(?) AND lease_owner=?",
                                (time.time() + LEASE, list(LOCAL), OWNER))
            await recover()  # runs another process left behind
        except Exception:
            log.exception("lease renewal failed")


async def worker() -> None:
    await recover()
    renew = asyncio.create_task(_renew())
    try:
        while True:
            await _dirty.wait()
            _dirty.clear()
            try:
                while len(LOCAL) < PROCESS_MAX:
                    row = await _claim()
                    if not row:
                        break
                    LOCAL[row["id"]] = asyncio.create_task(_execute(row))
            except Exception:
                log.exception("claiming a team run failed")
                await asyncio.sleep(2)
                _dirty.set()
    finally:
        renew.cancel()


def start_worker() -> asyncio.Task:
    global _worker, _dirty
    _dirty = asyncio.Event()  # bound to this event loop (an app started again in one process has a new one)
    LOCAL.clear()
    _worker = asyncio.create_task(worker())
    return _worker


# ------------------------------------------------------------------------------------------- running

def team_config(ws: dict, m: dict, run_id: int, hops: int = 0, job_id: int | None = None) -> dict:
    return {"ws": ws["id"], "member_id": m["id"], "member": m["name"], "run_id": run_id, "lead": m["is_lead"],
            "groups": permissions.clean_groups(m["groups"]), "max_steps": LEAD_STEPS if m["is_lead"] else STEPS,
            "hops": hops, "depth": m["depth"], "job_id": job_id}


async def prompt_for(team: dict) -> str:
    """The run's system section (agent.py asks for it on each model call); rebuilt after a restart."""
    run_id = team["run_id"]
    if run_id not in PROMPTS:
        ws = await store.workspace(team["ws"])
        m = await store.member(team["member_id"])
        PROMPTS[run_id] = await context.system_section(ws, m)
    return PROMPTS[run_id]


async def _execute(row: dict) -> None:
    run_id = row["id"]
    try:
        ws = await store.workspace(row["workspace_id"])
        m = await store.member(row["member_id"])
        if row["task_id"] and not row["turn_id"]:  # not started yet: is the task still this member's, and open?
            t = await store.task(row["task_id"], ws["id"])
            if t["status"] in ("done", "cancelled") or t["assignee_id"] != m["id"]:
                await _set(run_id, status="cancelled", ended=time.time(), lease_owner=None)
                if t["assignee_id"] and t["status"] not in ("done", "cancelled"):
                    await task_ready(ws, t)  # to its current assignee, once what it waits for is done
                _dirty.set()
                return
        if row.get("job_id") and not row["turn_id"]:  # not started yet: is the job still active, and this member's?
            job = await store.one("SELECT status, member_id, removed_at FROM team_jobs WHERE id=?", (row["job_id"],))
            if not job or job["removed_at"] or job["status"] != "active" or job["member_id"] != m["id"]:
                await _set(run_id, status="cancelled", ended=time.time(), lease_owner=None)
                _dirty.set()
                return
        ctx = await auth.user(ws["uid"])
        if not ctx:  # the owner's account was turned off: nothing runs for it
            await _set(run_id, status="cancelled", ended=time.time(), lease_owner=None, error="The owner's account is off.")
            return
        if HOOKS["running"](m["thread_id"]):
            await asyncio.sleep(2)  # the member's session is busy (e.g. the user is talking to it): try later
            await _set(run_id, status="queued", lease_owner=None)
            return
        graph = HOOKS["graph"]()
        snap = await graph.aget_state(HOOKS["cfg"](m["thread_id"]))
        if HOOKS["pending"](snap):  # the session waits on a decision: the run waits with it
            await _set(run_id, status="waiting")
            await _waiting_card(ws, m, row, HOOKS["pending"](snap))
            return
        if row["turn_id"] and snap.next:  # interrupted by a restart: continue from the last saved step
            graph_input, turn_id = None, row["turn_id"]
        else:
            await HOOKS["close_dangling"](m["thread_id"])
            if row["task_id"]:
                await store.update_task(row["task_id"], status="in_progress")
                publish_ws(ws, "task", id=row["task_id"])
            text, shown = await context.brief(ws, m, row)
            turn_id = uuid.uuid4().hex
            content, extra = text, {}
            if row.get("files"):  # files the user sent: the member reads them with the message
                content, extra = HOOKS["content"](text, await HOOKS["files"](ws["uid"], json.loads(row["files"])))
            graph_input = {"messages": [HumanMessage(content, id=turn_id,
                                                     additional_kwargs={**extra, "display_message": shown})]}
        await launch(ctx, ws, m, row, graph_input, turn_id)
    except Exception as e:
        log.exception("team run %s failed to start", run_id)
        await _start_failed(row, f"{type(e).__name__}: {e}"[:800])
    finally:
        LOCAL.pop(run_id, None)
        _dirty.set()


async def _start_failed(row: dict, err: str) -> None:
    """A run that could not start (the database or the network dropped for a moment) is tried again, as a run
    that fails midway is; after MAX_ATTEMPTS it fails, and a message to the Leader gets a visible answer."""
    attempt = row.get("attempt") or 1
    for wait in (0, 5, 15, 30, 60):  # the database itself may be what is down
        await asyncio.sleep(wait)
        try:
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(START_RETRY * attempt)
                await _set(row["id"], status="queued", attempt=attempt + 1, error=err, lease_owner=None, lease_until=None)
                return
            await _set(row["id"], status="failed", error=err, ended=time.time())
            ws = await store.workspace(row["workspace_id"])
            m = await store.member(row["member_id"])
            if m["is_lead"] and row["kind"] == "chat":
                msg = await store.post(ws["id"], m["name"], "note", f"The Leader could not start on your message: {err}."
                                       " Send it again.", {"member_id": m["id"], "run_id": row["id"]})
                publish_ws(ws, "message", message=msg)
                await remote_notice(ws, "failed", f"The Leader could not start on your message ({err}). Send it again.")
            elif row["task_id"] and not m["is_lead"]:
                await notify_lead(ws, f"{m['name']}'s run could not start after {MAX_ATTEMPTS} attempts: {err}")
            return
        except Exception:
            log.exception("team run %s: recording the failed start failed", row["id"])


async def _set(run_id: int, **values) -> None:
    sets = list(values.items())
    await store.run(f"UPDATE team_runs SET {', '.join(k + '=?' for k, _ in sets)} WHERE id=?",
                    (*[v for _, v in sets], run_id))


async def launch(ctx, ws: dict, m: dict, row: dict, graph_input, turn_id: str):
    """Start one turn of the member's conversation with the member's tools, and watch it to the end."""
    team = team_config(ws, m, row["id"], row.get("hops") or 0, row.get("job_id"))
    PROMPTS[row["id"]] = await context.system_section(ws, m)
    message_id = row.get("message_id")
    if row["task_id"] and not message_id:
        t = await store.task(row["task_id"], ws["id"])
        msg = await store.post(ws["id"], m["name"], "step", f"is working on #{t['num']} {t['title']}",
                               {"member_id": m["id"], "run_id": row["id"], "task_id": t["id"], "state": "running"})
        message_id = msg["id"]
        publish_ws(ws, "message", message=msg)
    await _set(row["id"], status="running", turn_id=turn_id, thread_id=m["thread_id"], message_id=message_id,
               lease_owner=OWNER, lease_until=time.time() + LEASE, started=row.get("started") or time.time())
    run = HOOKS["start"](ctx, (m["thread_id"], turn_id), graph_input, ws["mode"], m["profile"], team=team)
    publish_ws(ws, "run", run={**_public(row), "status": "running", "turn_id": turn_id}, member=m["name"])
    await store.event(ws["id"], "run", f"started{' #' + str(row['task_id']) if row['task_id'] else ''}", m["name"], row["id"])
    await _watch(ctx, ws, m, {**row, "message_id": message_id, "turn_id": turn_id}, run)
    return run


async def direct_turn(ctx, thread_id: str, turn_id: str, starter, resume: bool = False):
    """A turn the user starts or resumes from a member's own conversation (the conversation's chat and approval
    endpoints, or a card): it starts at once, outside the queue, and is recorded and watched like a queued run.
    `starter(team, mode, profile)` starts the turn and returns its Run."""
    m = await store.member_of_thread(thread_id)
    ws = await store.workspace(m["workspace_id"])
    row = None
    if resume:
        row = await store.one("SELECT * FROM team_runs WHERE member_id=? AND status='waiting' ORDER BY id DESC LIMIT 1",
                              (m["id"],))
        if row:
            await store.run("UPDATE team_approvals SET status='answered', decided_by='you', decided=? WHERE run_id=?"
                            " AND status='open'", (store.now(), row["id"]))
            publish_ws(ws, "approvals")
    if row is None:
        row = await store.one(
            "INSERT INTO team_runs (workspace_id, member_id, kind, status, thread_id, turn_id, created, started)"
            " VALUES (?,?,?,?,?,?,?,?) RETURNING *",
            (ws["id"], m["id"], "direct", "running", thread_id, turn_id, store.now(), store.now()))
    await _set(row["id"], status="running", turn_id=row.get("turn_id") or turn_id, lease_owner=OWNER,
               lease_until=time.time() + LEASE)
    team = team_config(ws, m, row["id"], row.get("hops") or 0)
    PROMPTS[row["id"]] = await context.system_section(ws, m)
    run = starter(team, ws["mode"], m["profile"])
    publish_ws(ws, "run", run={**_public(row), "status": "running"}, member=m["name"])

    async def watch():
        try:
            await _watch(ctx, ws, m, row, run)
        except Exception:
            log.exception("team run %s could not be followed", row["id"])
        finally:
            LOCAL.pop(row["id"], None)
            _dirty.set()

    LOCAL[row["id"]] = asyncio.create_task(watch())
    return run


async def _watch(ctx, ws: dict, m: dict, row: dict, run) -> None:
    """Follow the run's events: steps and the Leader's words go to the page (memory only), the outcome is saved."""
    i, steps, tokens, reply = 0, 0, 0, ""
    texts: dict[str, str] = {}  # the text of each message as it streams
    checked: dict[str, int] = {}
    looped = None  # the text before the repetition, once the model starts repeating itself
    while True:
        async with run.cond:
            if i >= len(run.events) and not run.done:
                try:
                    await asyncio.wait_for(run.cond.wait(), timeout=30)
                except asyncio.TimeoutError:
                    pass
        while i < len(run.events):
            ev = run.events[i]
            i += 1
            kind = ev.get("type")
            if kind == "tool_call":
                steps += 1
                publish_ws(ws, "step", member=m["name"], member_id=m["id"], tool=ev["tool"], run_id=row["id"])
            elif kind == "message":
                tokens += ev.get("tokens") or 0
                if ev.get("content"):
                    reply = ev["content"]
            elif kind == "delta" and looped is None:
                text = texts[ev["id"]] = texts.get(ev["id"], "") + ev["text"]
                if len(text) - checked.get(ev["id"], 0) >= 200:  # every 200 characters: ~0.1 ms
                    checked[ev["id"]] = len(text)
                    if loops.repeating(text) is not None:
                        looped = loops.trimmed(text)
                        log.warning("team run %s: %s's reply was repeating itself; stopped", row["id"], m["name"])
                        if run.task:
                            run.task.cancel()
                        continue
                # The Leader's own text is its working notes; what the user reads comes through team_reply.
        if run.done and i >= len(run.events):
            break
    await _finish(ctx, ws, m, row, run, steps, tokens, reply if looped is None else looped, looped is not None)


async def _finish(ctx, ws: dict, m: dict, row: dict, run, steps: int, tokens: int, reply: str,
                  looped: bool = False) -> None:
    evs = run.events
    error = next((e for e in reversed(evs) if e.get("type") == "error"), None)
    stopped = any(e.get("type") == "stopped" for e in evs)
    if looped:  # stopped by us, not by the user: the Leader's words so far stand; a member's run is retried
        stopped = False
        error = None if m["is_lead"] else {"message": "Stopped: the reply kept repeating the same text."}
    attempt = row.get("attempt") or 1
    status, err = "done", None
    if run.waiting:
        status = "waiting"
    elif stopped:
        status = "cancelled"
    elif error:
        err = error.get("message", "")[:800]
        if attempt < MAX_ATTEMPTS:
            status = "queued"
            attempt += 1
        else:
            status = "failed"
    await store.run("UPDATE team_runs SET status=?, attempt=?, error=?, reply=?, tokens=tokens+?, steps=steps+?, ended=?,"
                    " lease_owner=NULL, lease_until=NULL WHERE id=?",
                    (status, attempt, err, reply[:20000], tokens, steps,
                     None if status in ("queued", "waiting") else time.time(), row["id"]))
    if status != "waiting":
        PROMPTS.pop(row["id"], None)
    await store.run("DELETE FROM team_claims WHERE member_id=?", (m["id"],))
    await store.touch(ws["id"])
    await store.event(ws["id"], "run", status + (f": {err}" if err else ""), m["name"], row["id"])
    publish_ws(ws, "run", run={**_public(row), "status": status, "attempt": attempt, "error": err}, member=m["name"])
    if status == "waiting":
        pending = next((e for e in reversed(evs) if e.get("type") == "approval"), None)
        await _waiting_card(ws, m, row, pending)
        return
    if status == "queued":
        _dirty.set()
        return
    replied = row["id"] in REPLIED
    REPLIED.discard(row["id"])
    if row.get("job_id"):
        await _after_job(ws, m, row, status, err, reply)
        return
    if m["is_lead"] and row["kind"] != "direct" and not replied:
        # a notice the Leader chose not to answer posts nothing; a message from the user always gets an answer
        reply = _from_notes(reply) if row["kind"] == "chat" else ""
        if reply.strip():
            msg = await store.post(ws["id"], m["name"], "leader", reply.strip(), {"member_id": m["id"], "run_id": row["id"]})
            publish_ws(ws, "message", message=msg)
        elif status == "failed":
            msg = await store.post(ws["id"], m["name"], "note", f"The Leader stopped with an error: {err}",
                                   {"member_id": m["id"], "run_id": row["id"]})
            publish_ws(ws, "message", message=msg)
            await remote_notice(ws, "failed", f"The Leader stopped with an error: {err}")
    if row["task_id"]:
        await _after_task(ws, m, row, status, err)
    elif status == "failed" and not m["is_lead"]:
        await notify_lead(ws, f"{m['name']}'s run failed after {MAX_ATTEMPTS} attempts: {err}")


async def _after_job(ws: dict, m: dict, row: dict, status: str, err: str | None, reply: str) -> None:
    """A run of an ongoing job ended: its result is kept on the job. The Leader hears only of failures here;
    notable findings come through job_report."""
    reported = row["id"] in JOB_REPORTED
    JOB_REPORTED.discard(row["id"])
    job = await store.one("SELECT * FROM team_jobs WHERE id=?", (row["job_id"],))
    if not job:
        return
    values: dict = {"last_run_id": row["id"], "last_at": time.time()}
    if status == "failed":
        values["last_result"] = f"Failed: {err}"[:2000]
    elif status == "done" and not reported:
        values["last_result"] = _from_notes(reply)[:2000]
    await store.run(f"UPDATE team_jobs SET {', '.join(k + '=?' for k in values)} WHERE id=?", (*values.values(), job["id"]))
    publish_ws(ws, "job", id=job["id"])
    if status == "failed":
        await notify_lead(ws, f"{m['name']}'s run of the job {job['title']!r} failed after {MAX_ATTEMPTS} attempts: {err}")
        await remote_notice(ws, "failed", f"{m['name']}'s run of the job {job['title']} failed: {err}")


def _from_notes(text: str) -> str:
    """When the Leader did not use team_reply, its last text stands in: short as it is, or its last paragraphs
    when it is long (a model that thinks aloud writes its notes first and the message last)."""
    text = text.strip()
    if len(text) <= 1200:
        return text
    paras = [p for p in text.split("\n\n") if p.strip()]
    out = []
    for p in reversed(paras):
        if out and sum(len(x) for x in out) + len(p) > 900:
            break
        out.insert(0, p)
    return "\n\n".join(out)


async def _step_line(ws: dict, row: dict, text: str, state: str) -> None:
    if not row.get("message_id"):
        return
    ref = await store.one("SELECT ref FROM team_messages WHERE id=?", (row["message_id"],))
    data = {**(json.loads(ref["ref"]) if ref and ref["ref"] else {}), "state": state}
    await store.run("UPDATE team_messages SET body=?, ref=? WHERE id=?", (text, json.dumps(data), row["message_id"]))
    msg = await store.one("SELECT * FROM team_messages WHERE id=?", (row["message_id"],))
    msg["ref"] = data
    publish_ws(ws, "message", message=msg)


async def _after_task(ws: dict, m: dict, row: dict, status: str, err: str | None) -> None:
    t = await store.task(row["task_id"], ws["id"])
    if status == "cancelled":
        await _step_line(ws, row, f"was stopped on #{t['num']} {t['title']}", "stopped")
        return
    if status == "failed":
        await store.update_task(t["id"], status="blocked", result=f"Failed: {err}")
        await _step_line(ws, row, f"could not finish #{t['num']} {t['title']}", "blocked")
        publish_ws(ws, "task", id=t["id"])
        await notify_lead(ws, f"Task #{t['id']} ({t['title']}) is blocked: {m['name']}'s run failed: {err}")
        await remote_notice(ws, "blocked", f"#{t['num']} {t['title']}: {m['name']}'s run failed ({err})")
        return
    if t["status"] in ("done", "blocked", "review", "cancelled"):
        word = {"done": "finished", "blocked": "is blocked on", "review": "sent for review", "cancelled": "dropped"}[t["status"]]
        await _step_line(ws, row, f"{word} #{t['num']} {t['title']}", t["status"])
        return
    if await store.open_children(t["id"]):
        await store.update_task(t["id"], status="waiting")
        await _step_line(ws, row, f"waits for subtasks of #{t['num']} {t['title']}", "waiting")
        publish_ws(ws, "task", id=t["id"])
        return
    if t["attempts"] < REWORKS:  # ended without a report: one more run with a reminder
        await store.update_task(t["id"], attempts=t["attempts"] + 1, status="ready")
        await enqueue(ws, m, "task", "You ended your last run without reporting this task. If its acceptance criteria"
                      " pass, report it done with team_update_task and the result; if you cannot finish, report it"
                      " blocked with the reason; otherwise continue the work.", task_id=t["id"])
        return
    await store.update_task(t["id"], status="blocked", result="Stopped without a report after several runs.")
    await _step_line(ws, row, f"is blocked on #{t['num']} {t['title']}", "blocked")
    publish_ws(ws, "task", id=t["id"])
    await notify_lead(ws, f"Task #{t['id']} ({t['title']}) is blocked: {m['name']} stopped without reporting it.")
    await remote_notice(ws, "blocked", f"#{t['num']} {t['title']}: {m['name']} stopped without reporting it.")


async def _waiting_card(ws: dict, m: dict, row: dict, pending: dict | None) -> None:
    """A question or approval inside a member's turn: a card in the conversation and a toast on the page."""
    if not pending:
        return
    if await store.one("SELECT 1 AS x FROM team_approvals WHERE run_id=? AND status='open'", (row["id"],)):
        return
    if pending.get("kind") == "clarification":
        questions = pending.get("questions") or []
        summary = f"asks: {questions[0]['question'] if questions else 'a question'}"
        kind = "clarification"
    else:
        actions = pending.get("actions") or []
        summary = f"asks to approve {len(actions)} step{'s' if len(actions) != 1 else ''}: " + ", ".join(
            a.get("tool", "") for a in actions[:3])
        if any(a.get("tool") == "request_decision" for a in actions):
            args = next(a["args"] for a in actions if a.get("tool") == "request_decision")
            summary = f"asks you to decide: {args.get('question', '')}"
        kind = "approval"
    if pending.get("note"):
        pending = {**pending, "note": pending["note"][:2000]}
    a = await store.open_approval(ws["id"], kind, m["name"], summary, {"pending": pending}, run_id=row["id"],
                                  member_id=m["id"], task_id=row.get("task_id"))
    publish_ws(ws, "message", message=a.pop("message"))
    publish_ws(ws, "needs_you", approval=a, member=m["name"])


# ------------------------------------------------------------------------------------------- task flow

async def task_ready(ws: dict, t: dict) -> None:
    """Start an assigned task once everything it depends on is done."""
    if t["status"] in ("backlog", "ready") and t["assignee_id"] and await store.deps_done(t["id"]):
        m = await store.member(t["assignee_id"])
        if m["removed_at"]:
            return
        await store.update_task(t["id"], status="ready")
        await enqueue(ws, m, "task", task_id=t["id"])


async def task_changed(ws: dict, t: dict, by: str) -> None:
    """What follows a task's new status: dependents start, a parent's member continues, the Leader hears."""
    publish_ws(ws, "task", id=t["id"])
    await store.event(ws["id"], "task", f"#{t['num']} {t['title']}: {t['status']}", by)
    if t["status"] in ("done", "cancelled"):
        for d in await store.dependents(t["id"]):
            await task_ready(ws, d)
        assignee = await store.member(t["assignee_id"]) if t["assignee_id"] else None
        if assignee and assignee["temporary"] and not assignee["removed_at"]:
            if not await store.one("SELECT 1 AS x FROM team_tasks WHERE assignee_id=? AND status NOT IN ('done', 'cancelled')"
                                   " AND id<>?", (assignee["id"], t["id"])):
                await store.run("UPDATE team_members SET removed_at=? WHERE id=?", (store.now(), assignee["id"]))
                publish_ws(ws, "member", id=assignee["id"])
        if t["parent_id"]:
            parent = await store.task(t["parent_id"], ws["id"])
            if not await store.open_children(parent["id"]) and parent["assignee_id"]:
                results = "\n".join(f"- #{c['id']} {c['title']}: {c['result'][:500]}" for c in await store.rows(
                    "SELECT id, title, result FROM team_tasks WHERE parent_id=?", (parent["id"],)))
                await store.update_task(parent["id"], status="ready")
                pm = await store.member(parent["assignee_id"])
                await enqueue(ws, pm, "task", f"All subtasks are finished:\n{results}\nContinue the task.",
                              task_id=parent["id"])
        left = await store.one("SELECT COUNT(*) AS n FROM team_tasks WHERE workspace_id=? AND status NOT IN"
                               " ('done', 'cancelled')", (ws["id"],))
        if left["n"] == 0:
            await notify_lead(ws, "All tasks are done. Check the results against the goal and the acceptance"
                                  " criteria, then report to the user or plan what is left.")
            await remote_notice(ws, "done", "All tasks are done. The Leader is checking the results against the goal.")
    elif t["status"] == "blocked":
        await notify_lead(ws, f"Task #{t['id']} ({t['title']}) is blocked by {by}: {t['result'][:800]}")
        await remote_notice(ws, "blocked", f"#{t['num']} {t['title']} (by {by}): {t['result'][:300]}")
