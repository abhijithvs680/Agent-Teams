"""Triggers and ongoing jobs: what wakes a workspace's members without a message from the user.

- A trigger is a schedule (a cron line with a time zone) or a connector (a webhook: a secret address other
  systems call when something happens in them). Each has a name and a plain description the Leader reads; a
  connector keeps the last payload it received as a sample, so the Leader sees what its events look like.
- A job is ongoing work held by one member (monitoring, research kept current, reacting to events): its
  instructions, where results go, the triggers that wake it, a cap on runs a day, and the member's own notes from
  one run to the next (memory). Jobs never "finish"; tasks stay the way to do finite work.
- fire() stores the event and wakes only the members whose active jobs the trigger is bound to. Events that
  arrive while a job's run still waits in the queue are added to that run: a burst is one run, not one per event.
- Nothing runs before the workspace is started (phase "live") or while it is paused: events are kept as "held".
  Test events never run.
- Callers: POST /hooks/{token} (the secret address, optionally signed with HMAC-SHA256), the REST fire endpoint
  with the page's session, an API key or a workspace key (atw_..., which reaches one workspace only), and this
  app's MCP server (fire_trigger).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import datetime
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from .. import auth, settings, vault
from ..engine.graph import UNTRUSTED
from . import runs, store

log = logging.getLogger("agent_teams.triggers")

TABLES = [
    """CREATE TABLE IF NOT EXISTS team_triggers (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '', cron TEXT NOT NULL DEFAULT '', tz TEXT NOT NULL DEFAULT 'UTC',
        next_at DOUBLE PRECISION, token_hash TEXT UNIQUE, token_prefix TEXT NOT NULL DEFAULT '',
        token_sealed TEXT NOT NULL DEFAULT '', signing_secret TEXT NOT NULL DEFAULT '', sample TEXT,
        last_fired DOUBLE PRECISION, enabled BOOLEAN NOT NULL DEFAULT TRUE, created_by TEXT NOT NULL DEFAULT 'you',
        created DOUBLE PRECISION NOT NULL, removed_at DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS team_triggers_ws ON team_triggers (workspace_id, id)",
    "CREATE INDEX IF NOT EXISTS team_triggers_due ON team_triggers (next_at) WHERE kind='schedule' AND removed_at IS NULL",
    """CREATE TABLE IF NOT EXISTS team_jobs (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, member_id BIGINT NOT NULL, title TEXT NOT NULL,
        instructions TEXT NOT NULL DEFAULT '', output TEXT NOT NULL DEFAULT '', trigger_ids TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL, memory TEXT NOT NULL DEFAULT '', last_run_id BIGINT, last_result TEXT NOT NULL DEFAULT '',
        last_at DOUBLE PRECISION, max_runs_per_day INTEGER NOT NULL DEFAULT 24, runs_day TEXT NOT NULL DEFAULT '',
        runs_today INTEGER NOT NULL DEFAULT 0, run_at_start BOOLEAN NOT NULL DEFAULT FALSE,
        proposed_by TEXT NOT NULL DEFAULT 'you', created DOUBLE PRECISION NOT NULL, removed_at DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS team_jobs_ws ON team_jobs (workspace_id, id)",
    """CREATE TABLE IF NOT EXISTS team_trigger_events (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, trigger_id BIGINT NOT NULL, source TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '', dedupe_key TEXT, status TEXT NOT NULL, routed TEXT NOT NULL DEFAULT '[]',
        received DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS team_trigger_events_ws ON team_trigger_events (workspace_id, id DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS team_trigger_events_dedupe ON team_trigger_events (trigger_id, dedupe_key)"
    " WHERE dedupe_key IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS workspace_keys (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, uid BIGINT NOT NULL, name TEXT NOT NULL,
        key_hash TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
        last_used DOUBLE PRECISION, revoked_at DOUBLE PRECISION)""",
]

KINDS = ("schedule", "webhook")
MIN_GAP = 300  # a schedule fires at most every 5 minutes
TICK = 20.0  # seconds between the scheduler's looks for due schedules
MAX_BODY = 64 * 1024  # bytes in one event
SAMPLE_MAX = 4000  # characters of the last payload kept as the connector's sample
EVENT_TEXT_MAX = 6000  # characters of one event's payload given to the member
RATE = 60  # events a minute per connector
EVENT_DAYS = 30  # events are kept this long
DEDUPE_HEADERS = ("idempotency-key", "x-request-id", "x-github-delivery", "x-event-id")
SIGNATURE_HEADERS = ("x-signature-256", "x-hub-signature-256")
EXAMPLE = {"event": "order.created", "id": "evt_123", "data": {"order_id": 42, "total": 99.5}}
_seen: dict[int, list[float]] = {}  # connector id -> times of its recent events (rate limit, this process)


async def create_tables(db) -> None:
    for statement in TABLES:
        await db.execute(statement)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _ids(value) -> list[int]:
    raw = json.loads(value) if isinstance(value, str) else value
    return [int(x) for x in raw or []]


# ------------------------------------------------------------------------------------------- schedules

def zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo((tz or "UTC").strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise store.Refused(f"Unknown time zone {tz!r}; use a name such as Asia/Kolkata, Europe/London or UTC.")


def next_times(cron: str, tz: str = "UTC", after: float | None = None, n: int = 1) -> list[float]:
    """The next n times (epoch seconds) a cron line fires, read in the time zone given (so 09:00 stays 09:00
    local across daylight saving changes)."""
    from croniter import croniter
    cron = " ".join((cron or "").split())
    if len(cron.split()) != 5 or not croniter.is_valid(cron):
        raise store.Refused(f"{cron!r} is not a schedule: give five fields (minute hour day month weekday), "
                            "e.g. '0 9 * * 1-5' for weekdays at 09:00.")
    it = croniter(cron, datetime.fromtimestamp(after if after is not None else time.time(), zone(tz)))
    return [it.get_next(float) for _ in range(n)]


def check_schedule(cron: str, tz: str = "UTC") -> str:
    """A cron line in its plain form, refused when it fires more often than every MIN_GAP seconds."""
    cron = " ".join((cron or "").split())
    times = next_times(cron, tz, n=8)
    if min(b - a for a, b in zip(times, times[1:])) < MIN_GAP:
        raise store.Refused(f"{cron!r} runs more often than every {MIN_GAP // 60} minutes; choose a longer interval.")
    return cron


def local_time(at: float, tz: str = "UTC") -> str:
    try:
        z = zone(tz)
    except store.Refused:
        z = ZoneInfo("UTC")
    return datetime.fromtimestamp(at, z).strftime("%Y-%m-%d %H:%M %Z")


# ------------------------------------------------------------------------------------------- triggers

def public(t: dict) -> dict:
    """A trigger as the page and the agents see it: never its token or signing secret."""
    return {"id": t["id"], "kind": t["kind"], "name": t["name"], "description": t["description"], "cron": t["cron"],
            "tz": t["tz"], "next_at": t["next_at"], "token_prefix": t["token_prefix"], "signed": bool(t["signing_secret"]),
            "sample": t["sample"], "last_fired": t["last_fired"], "enabled": t["enabled"], "created": t["created"],
            "created_by": t["created_by"], "url_kept": bool(t["token_sealed"])}


async def triggers_of(workspace_id: str) -> list[dict]:
    return await store.rows("SELECT * FROM team_triggers WHERE workspace_id=? AND removed_at IS NULL ORDER BY id",
                            (workspace_id,))


async def trigger(workspace_id: str, trigger_id: int) -> dict:
    t = await store.one("SELECT * FROM team_triggers WHERE id=? AND workspace_id=? AND removed_at IS NULL",
                        (trigger_id, workspace_id))
    if not t:
        raise LookupError("Trigger not found")
    return t


async def trigger_named(workspace_id: str, name: str) -> dict:
    """A trigger by its name (any case) or its id."""
    key = str(name).strip()
    found = await store.one("SELECT * FROM team_triggers WHERE workspace_id=? AND removed_at IS NULL AND"
                            " (lower(name)=lower(?) OR CAST(id AS TEXT)=?)", (workspace_id, key, key))
    if not found:
        names = ", ".join(t["name"] for t in await triggers_of(workspace_id)) or "none yet"
        raise store.Refused(f"No connector or schedule named {key!r}. There are: {names}.")
    return found


async def _free_name(workspace_id: str, name: str, keep: int | None = None) -> str:
    name = re.sub(r"\s+", " ", name or "").strip()[:60]
    if not name:
        raise store.Refused("Give it a name.")
    taken = {t["name"].lower() for t in await triggers_of(workspace_id) if t["id"] != keep}
    if name.lower() not in taken:
        return name
    for i in range(2, 100):
        if f"{name} ({i})".lower() not in taken:
            return f"{name} ({i})"
    raise store.Refused("Too many triggers with that name.")


def _new_token() -> str:
    return "ath_" + secrets.token_urlsafe(30)


async def add_trigger(ws: dict, kind: str, name: str, description: str = "", cron: str = "", tz: str = "UTC",
                      signed: bool = False, by: str = "you") -> tuple[dict, dict]:
    """A new schedule or connector. Returns the trigger and what is shown once: a connector's token (its secret
    address) and signing secret."""
    if kind not in KINDS:
        raise store.Refused("A trigger is a schedule or a webhook.")
    name = await _free_name(ws["id"], name)
    shown: dict = {}
    values = {"kind": kind, "name": name, "description": (description or "").strip()[:600], "tz": "UTC", "cron": "",
              "next_at": None, "token_hash": None, "token_prefix": "", "token_sealed": "", "signing_secret": ""}
    if kind == "schedule":
        values["tz"] = str(zone(tz).key)
        values["cron"] = check_schedule(cron, values["tz"])
        values["next_at"] = next_times(values["cron"], values["tz"])[0]
    else:
        token = _new_token()
        values.update(token_hash=_sha(token), token_prefix=token[:10],
                      token_sealed=vault.seal(token) if vault.can_seal() else "")
        shown["token"] = token
        if signed:
            if not vault.can_seal():
                raise store.Refused("Set SECRET_KEY on the server before using a signing secret.")
            secret = "whsec_" + secrets.token_urlsafe(24)
            values["signing_secret"] = vault.seal(secret)
            shown["signing_secret"] = secret
    t = await store.one(
        "INSERT INTO team_triggers (workspace_id, kind, name, description, cron, tz, next_at, token_hash, token_prefix,"
        " token_sealed, signing_secret, created_by, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *",
        (ws["id"], values["kind"], values["name"], values["description"], values["cron"], values["tz"],
         values["next_at"], values["token_hash"], values["token_prefix"], values["token_sealed"],
         values["signing_secret"], by, store.now()))
    await store.event(ws["id"], "trigger", f"added the {'schedule' if kind == 'schedule' else 'connector'} {name}", by)
    runs.publish_ws(ws, "trigger", id=t["id"])
    return t, shown


async def change_trigger(ws: dict, trigger_id: int, *, name: str | None = None, description: str | None = None,
                         cron: str | None = None, tz: str | None = None, enabled: bool | None = None,
                         signed: bool | None = None) -> tuple[dict, dict]:
    t = await trigger(ws["id"], trigger_id)
    values, shown = {}, {}
    if name is not None:
        values["name"] = await _free_name(ws["id"], name, keep=t["id"])
    if description is not None:
        values["description"] = description.strip()[:600]
    if enabled is not None:
        values["enabled"] = bool(enabled)
    if t["kind"] == "schedule" and (cron is not None or tz is not None):
        values["tz"] = str(zone(tz if tz is not None else t["tz"]).key)
        values["cron"] = check_schedule(cron if cron is not None else t["cron"], values["tz"])
        values["next_at"] = next_times(values["cron"], values["tz"])[0]
    if t["kind"] == "webhook" and signed is not None and signed != bool(t["signing_secret"]):
        if signed:
            if not vault.can_seal():
                raise store.Refused("Set SECRET_KEY on the server before using a signing secret.")
            secret = "whsec_" + secrets.token_urlsafe(24)
            values["signing_secret"] = vault.seal(secret)
            shown["signing_secret"] = secret
        else:
            values["signing_secret"] = ""
    if values:
        await store.run(f"UPDATE team_triggers SET {', '.join(k + '=?' for k in values)} WHERE id=?",
                        (*values.values(), t["id"]))
        runs.publish_ws(ws, "trigger", id=t["id"])
    return await trigger(ws["id"], t["id"]), shown


async def rotate(ws: dict, trigger_id: int) -> str:
    """A new secret address for a connector; the old one stops working at once."""
    t = await trigger(ws["id"], trigger_id)
    if t["kind"] != "webhook":
        raise store.Refused("Only a connector has an address.")
    token = _new_token()
    await store.run("UPDATE team_triggers SET token_hash=?, token_prefix=?, token_sealed=? WHERE id=?",
                    (_sha(token), token[:10], vault.seal(token) if vault.can_seal() else "", t["id"]))
    await store.event(ws["id"], "trigger", f"gave the connector {t['name']} a new address", "you")
    runs.publish_ws(ws, "trigger", id=t["id"])
    return token


async def remove_trigger(ws: dict, trigger_id: int) -> None:
    t = await trigger(ws["id"], trigger_id)
    await store.run("UPDATE team_triggers SET removed_at=?, token_hash=NULL, token_sealed='', signing_secret=''"
                    " WHERE id=?", (store.now(), t["id"]))
    await store.event(ws["id"], "trigger", f"removed {t['name']}", "you")
    runs.publish_ws(ws, "trigger", id=t["id"])


def kept_token(t: dict) -> str:
    """A connector's token, kept sealed so its owner can copy the address again (empty without SECRET_KEY)."""
    return vault.unseal(t["token_sealed"]) if t.get("token_sealed") else ""


# ------------------------------------------------------------------------------------------- jobs

def job_public(j: dict) -> dict:
    return {**j, "trigger_ids": _ids(j["trigger_ids"])}


async def jobs_of(workspace_id: str) -> list[dict]:
    found = await store.rows("SELECT j.*, m.name AS member FROM team_jobs j LEFT JOIN team_members m ON m.id=j.member_id"
                             " WHERE j.workspace_id=? AND j.removed_at IS NULL ORDER BY j.id", (workspace_id,))
    return [job_public(j) for j in found]


async def job(workspace_id: str, job_id: int) -> dict:
    j = await store.one("SELECT j.*, m.name AS member FROM team_jobs j LEFT JOIN team_members m ON m.id=j.member_id"
                        " WHERE j.id=? AND j.workspace_id=? AND j.removed_at IS NULL", (job_id, workspace_id))
    if not j:
        raise LookupError("Job not found")
    return job_public(j)


async def job_named(workspace_id: str, name: str) -> dict:
    key = str(name).strip()
    j = await store.one("SELECT j.*, m.name AS member FROM team_jobs j LEFT JOIN team_members m ON m.id=j.member_id"
                        " WHERE j.workspace_id=? AND j.removed_at IS NULL AND (lower(j.title)=lower(?) OR"
                        " CAST(j.id AS TEXT)=?)", (workspace_id, key, key))
    if not j:
        titles = ", ".join(x["title"] for x in await jobs_of(workspace_id)) or "none yet"
        raise store.Refused(f"No job named {key!r}. Jobs: {titles}.")
    return job_public(j)


async def _trigger_ids(workspace_id: str, ids) -> list[int]:
    out = []
    for i in ids or []:
        await trigger(workspace_id, int(i))  # raises LookupError
        out.append(int(i))
    return sorted(set(out))


def _cap(n) -> int:
    return max(1, min(int(n or 24), 288))


async def add_job(ws: dict, member_id: int, title: str, *, instructions: str = "", output: str = "",
                  trigger_ids=(), max_runs_per_day: int = 24, run_at_start: bool = False, by: str = "you") -> dict:
    m = await store.member(member_id, ws["id"])
    if m["removed_at"]:
        raise store.Refused(f"{m['name']} is no longer on the team.")
    title = re.sub(r"\s+", " ", title or "").strip()[:120]
    if not title:
        raise store.Refused("Give the job a title.")
    if await store.one("SELECT 1 AS x FROM team_jobs WHERE workspace_id=? AND lower(title)=lower(?) AND removed_at IS NULL",
                       (ws["id"], title)):
        raise store.Refused(f"There is already a job named {title!r}.")
    status = "active" if ws.get("phase", "live") == "live" else "ready"
    j = await store.one(
        "INSERT INTO team_jobs (workspace_id, member_id, title, instructions, output, trigger_ids, status,"
        " max_runs_per_day, run_at_start, proposed_by, created) VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING *",
        (ws["id"], m["id"], title, (instructions or "").strip()[:6000], (output or "").strip()[:600],
         json.dumps(await _trigger_ids(ws["id"], trigger_ids)), status, _cap(max_runs_per_day), bool(run_at_start),
         by, store.now()))
    await store.event(ws["id"], "job", f"added the job {title} ({m['name']})", by)
    runs.publish_ws(ws, "job", id=j["id"])
    return await job(ws["id"], j["id"])


async def change_job(ws: dict, job_id: int, *, title: str | None = None, instructions: str | None = None,
                     output: str | None = None, trigger_ids=None, max_runs_per_day: int | None = None,
                     member_id: int | None = None, status: str | None = None, by: str = "you") -> dict:
    j = await job(ws["id"], job_id)
    values: dict = {}
    if title is not None and title.strip():
        values["title"] = title.strip()[:120]
    if instructions is not None:
        values["instructions"] = instructions.strip()[:6000]
    if output is not None:
        values["output"] = output.strip()[:600]
    if trigger_ids is not None:
        values["trigger_ids"] = json.dumps(await _trigger_ids(ws["id"], trigger_ids))
    if max_runs_per_day is not None:
        values["max_runs_per_day"] = _cap(max_runs_per_day)
    if member_id is not None:
        m = await store.member(member_id, ws["id"])
        if m["removed_at"]:
            raise store.Refused(f"{m['name']} is no longer on the team.")
        values["member_id"] = m["id"]
    if status is not None:
        if status not in ("active", "paused"):
            raise store.Refused("A job is active or paused.")
        if status == "active" and ws.get("phase", "live") != "live":
            status = "ready"  # it becomes active when the team is started
        values["status"] = status
    if values:
        await store.run(f"UPDATE team_jobs SET {', '.join(k + '=?' for k in values)} WHERE id=?",
                        (*values.values(), j["id"]))
        if "status" in values:
            await store.event(ws["id"], "job", f"{j['title']}: {values['status']}", by)
        runs.publish_ws(ws, "job", id=j["id"])
    return await job(ws["id"], j["id"])


async def remove_job(ws: dict, job_id: int) -> None:
    j = await job(ws["id"], job_id)
    await store.run("UPDATE team_jobs SET removed_at=? WHERE id=?", (store.now(), j["id"]))
    await store.run("UPDATE team_runs SET status='cancelled', ended=? WHERE job_id=? AND status='queued'",
                    (store.now(), j["id"]))
    await store.event(ws["id"], "job", f"removed the job {j['title']}", "you")
    runs.publish_ws(ws, "job", id=j["id"])


async def check_plan(ws: dict, jobs: list[dict], kickoff: list[dict]) -> tuple[list[dict], list[dict]]:
    """A jobs card as the user approves it, checked before anything is made: members and triggers must exist
    (members from the team card count only once it is approved), schedules must be valid."""
    out_jobs, out_kick = [], []
    for raw in jobs or []:
        title = re.sub(r"\s+", " ", str(raw.get("title", ""))).strip()[:120]
        if not title:
            continue
        try:
            m = await store.member_named(ws["id"], str(raw.get("member", "")))
        except store.Refused:
            raise store.Refused(f"The job {title!r} goes to {raw.get('member')!r}, who is not on the team yet. "
                                "Approve the team card first, or give the job to a member who is.")
        ids = []
        for name in raw.get("triggers") or []:
            ids.append((await trigger_named(ws["id"], name))["id"])
        schedule = " ".join(str(raw.get("schedule") or "").split())
        tz = str(raw.get("tz") or "UTC")
        if schedule:
            schedule = check_schedule(schedule, tz)
            tz = str(zone(tz).key)
        if not ids and not schedule and not raw.get("run_at_start"):
            raise store.Refused(f"The job {title!r} has nothing that wakes it: bind it to a connector or a schedule, "
                                "or let it run once at the start.")
        out_jobs.append({"title": title, "member_id": m["id"], "member": m["name"],
                         "instructions": str(raw.get("instructions") or "")[:6000],
                         "output": str(raw.get("output") or "")[:600], "trigger_ids": ids, "schedule": schedule,
                         "tz": tz, "max_runs_per_day": _cap(raw.get("max_runs_per_day")),
                         "run_at_start": bool(raw.get("run_at_start"))})
    titles = [j["title"].lower() for j in out_jobs]
    if len(set(titles)) != len(titles):
        raise store.Refused("Two jobs have the same title; give each its own.")
    for raw in kickoff or []:
        title = str(raw.get("title") or "").strip()[:200]
        if not title:
            continue
        assignee = None
        if str(raw.get("assignee") or "").strip():
            try:
                assignee = (await store.member_named(ws["id"], str(raw["assignee"])))["id"]
            except store.Refused:
                raise store.Refused(f"The first-run task {title!r} goes to {raw.get('assignee')!r}, who is not on "
                                    "the team yet. Approve the team card first.")
        out_kick.append({"title": title, "assignee_id": assignee, "description": str(raw.get("description") or "")[:4000],
                         "expected_output": str(raw.get("expected_output") or "")[:2000],
                         "acceptance": [str(x)[:500] for x in raw.get("acceptance") or []][:12]})
    if not out_jobs and not out_kick:
        raise store.Refused("Nothing to approve: no jobs and no first-run tasks.")
    return out_jobs, out_kick


async def apply_plan(ws: dict, jobs: list[dict], kickoff: list[dict], by: str) -> str:
    """Make what a checked jobs card holds: schedules of its own, the jobs (active once the team runs), and the
    first-run tasks (they wait in the queue until the team is started). Returns what was made, in words."""
    made_jobs, made_tasks = [], []
    for p in jobs:
        ids = list(p["trigger_ids"])
        if p["schedule"]:
            t, _ = await add_trigger(ws, "schedule", f"{p['title']} schedule", f"Wakes the job {p['title']}",
                                     p["schedule"], p["tz"], by=by)
            ids.append(t["id"])
        j = await add_job(ws, p["member_id"], p["title"], instructions=p["instructions"], output=p["output"],
                          trigger_ids=ids, max_runs_per_day=p["max_runs_per_day"], run_at_start=p["run_at_start"], by=by)
        made_jobs.append(f"{j['title']} ({p['member']})")
        if ws.get("phase", "live") == "live" and p["run_at_start"]:
            await runs.enqueue_job(ws, j, "First run of this job: it was just approved.", capped=False)
    for k in kickoff:
        t = await store.create_task(ws["id"], by, k["title"], description=k["description"],
                                    expected_output=k["expected_output"], acceptance=k["acceptance"],
                                    assignee_id=k["assignee_id"])
        await store.event(ws["id"], "task", f"created #{t['num']} {t['title']} (first run)", by)
        runs.publish_ws(ws, "task", id=t["id"])
        await runs.task_ready(ws, t)  # queued now; runs once the team is started
        made_tasks.append(f"#{t['num']} {t['title']}")
    runs.publish_ws(ws, "job")
    return "; ".join(filter(None, [f"jobs {', '.join(made_jobs)}" if made_jobs else "",
                                   f"first-run tasks {', '.join(made_tasks)}" if made_tasks else ""])) or "nothing"


async def on_start(ws: dict) -> int:
    """The team is started: approved jobs become active, schedules count from now, jobs marked to run at the
    start run once. Returns how many jobs are active."""
    await store.run("UPDATE team_jobs SET status='active' WHERE workspace_id=? AND status='ready' AND removed_at IS NULL",
                    (ws["id"],))
    for t in await triggers_of(ws["id"]):
        if t["kind"] == "schedule" and t["enabled"]:
            try:
                nxt = next_times(t["cron"], t["tz"])[0]
            except store.Refused:
                nxt = None
            await store.run("UPDATE team_triggers SET next_at=? WHERE id=?", (nxt, t["id"]))
    active = [j for j in await jobs_of(ws["id"]) if j["status"] == "active"]
    for j in active:
        if j["run_at_start"]:
            await runs.enqueue_job(ws, j, "First run of this job: the user just started the team. Do a first pass: "
                                          "check that what this job needs is reachable, then do the job once.",
                                   capped=False)
    runs.publish_ws(ws, "job")
    return len(active)


# ------------------------------------------------------------------------------------------- firing

def event_text(t: dict, ev: dict, payload: str, source: str) -> str:
    """What a member reads for one event: when, which trigger, and the payload marked as outside data."""
    when = local_time(ev["received"], t["tz"] if t["kind"] == "schedule" else "UTC")
    if source == "schedule":
        return f"Scheduled run: {t['name']} at {when}." + (f" ({t['description']})" if t["description"] else "")
    head = (f"Event #{ev['id']} from the connector {t['name']!r}" + (f" ({t['description']})" if t["description"] else "")
            + f", received {when} via {source}:")
    body = payload if len(payload) <= EVENT_TEXT_MAX else payload[:EVENT_TEXT_MAX] + "\n[cut: the full event is kept in the workspace's events]"
    return f"{head}\n{UNTRUSTED}{body or '(empty body)'}"


async def fire(t: dict, payload: str = "", source: str = "webhook", dedupe: str | None = None) -> dict:
    """Store an event and wake the members whose active jobs this trigger is bound to."""
    ws = await store.workspace(t["workspace_id"])
    payload = payload or ""
    ev = await store.one(
        "INSERT INTO team_trigger_events (workspace_id, trigger_id, source, payload, dedupe_key, status, received)"
        " VALUES (?,?,?,?,?,?,?) ON CONFLICT (trigger_id, dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING"
        " RETURNING *", (ws["id"], t["id"], source, payload[:MAX_BODY], (dedupe or "")[:200] or None, "received", store.now()))
    if not ev:
        old = await store.one("SELECT id, status FROM team_trigger_events WHERE trigger_id=? AND dedupe_key=?",
                              (t["id"], dedupe[:200]))
        return {"event_id": old["id"] if old else None, "status": "duplicate", "runs": []}
    if source == "schedule":
        await store.run("UPDATE team_triggers SET last_fired=? WHERE id=?", (ev["received"], t["id"]))
    else:
        await store.run("UPDATE team_triggers SET last_fired=?, sample=? WHERE id=?",
                        (ev["received"], payload[:SAMPLE_MAX], t["id"]))
    routed: list[dict] = []
    if source == "test":
        status = "test"
    elif ws.get("phase", "live") != "live" or ws["paused"] or not t["enabled"]:
        status = "held"
    else:
        jobs = await store.rows("SELECT * FROM team_jobs WHERE workspace_id=? AND status='active' AND removed_at IS NULL"
                                " AND trigger_ids::jsonb @> ?::jsonb ORDER BY id", (ws["id"], json.dumps([t["id"]])))
        text = event_text(t, ev, payload, source)
        for j in jobs:
            how, row = await runs.enqueue_job(ws, job_public(j), text, event_id=ev["id"])
            routed.append({"job": j["id"], "title": j["title"], "how": how, "run": row["id"] if row else None})
        status = ("routed" if any(r["how"] in ("queued", "merged") for r in routed)
                  else "skipped" if routed else "no job")
    await store.run("UPDATE team_trigger_events SET status=?, routed=? WHERE id=?", (status, json.dumps(routed), ev["id"]))
    runs.publish_ws(ws, "trigger_event", trigger_id=t["id"], event_id=ev["id"], status=status)
    return {"event_id": ev["id"], "status": status, "runs": routed}


async def run_now(ws: dict, j: dict) -> dict:
    """The user asked for a run of this job now (it does not count against the daily cap)."""
    if ws.get("phase", "live") != "live":
        raise store.Refused("Start the team first.")
    if ws["paused"]:
        raise store.Refused("The workspace is stopped; start it again first.")
    if j["status"] != "active":
        raise store.Refused("The job is paused; resume it first.")
    how, row = await runs.enqueue_job(ws, j, f"The user asked for a run of this job now ({local_time(store.now())}).",
                                      capped=False)
    return {"how": how, "run": row["id"] if row else None}


DUE = """
UPDATE team_triggers SET next_at=? WHERE id = (
  SELECT tr.id FROM team_triggers tr JOIN team_workspaces w ON w.id=tr.workspace_id
  WHERE tr.kind='schedule' AND tr.enabled AND tr.removed_at IS NULL AND tr.next_at IS NOT NULL AND tr.next_at <= ?
    AND w.deleted_at IS NULL AND w.phase='live' AND NOT w.paused
  ORDER BY tr.next_at FOR UPDATE OF tr SKIP LOCKED LIMIT 1)
RETURNING *
"""


async def tick(limit: int = 50) -> int:
    """Fire every schedule that is due, once each (missed times after a stop fire once, not once per time
    missed). Safe with several processes: a due schedule is claimed by moving its time on first."""
    fired = 0
    while fired < limit:
        now = time.time()
        t = await store.one(DUE, (now + 120, now))  # claimed for 2 minutes while its real next time is worked out
        if not t:
            break
        try:
            nxt = next_times(t["cron"], t["tz"], after=now)[0]
        except store.Refused:
            nxt = None
        await store.run("UPDATE team_triggers SET next_at=? WHERE id=?", (nxt, t["id"]))
        try:
            await fire(t, "", "schedule")
        except Exception:
            log.exception("firing the schedule %s failed", t["id"])
        fired += 1
    return fired


async def scheduler() -> None:
    while True:
        try:
            await tick()
        except Exception:
            log.exception("the scheduler failed")
        await asyncio.sleep(TICK)


def start_scheduler() -> asyncio.Task:
    return asyncio.create_task(scheduler())


async def sweep() -> None:
    await store.run("DELETE FROM team_trigger_events WHERE received < ?", (time.time() - EVENT_DAYS * 86400,))


# ------------------------------------------------------------------------------------------- inbound requests

def signature_ok(secret: str, body: bytes, header: str) -> bool:
    """HMAC-SHA256 of the raw body with the signing secret, sent as "sha256=<hex>" (or the bare hex)."""
    if not secret or not header:
        return False
    got = header.strip()
    if got.lower().startswith("sha256="):
        got = got[7:]
    want = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, got.strip().lower())


def payload_text(body: bytes, content_type: str = "") -> str:
    """An event body as text: JSON kept as JSON, a form as a JSON object, anything else as it came."""
    text = body.decode("utf-8", "replace")
    kind = (content_type or "").split(";", 1)[0].strip().lower()
    if "json" in kind or text.lstrip()[:1] in ("{", "["):
        try:
            return json.dumps(json.loads(text), ensure_ascii=False)
        except ValueError:
            return text
    if kind == "application/x-www-form-urlencoded":
        return json.dumps(dict(parse_qsl(text, keep_blank_values=True)), ensure_ascii=False)
    return text


def as_payload(value) -> str:
    """A payload given as data (REST, MCP): objects become JSON, text stays text."""
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def rate_ok(trigger_id: int, now: float | None = None) -> bool:
    now = now or time.time()
    seen = [x for x in _seen.get(trigger_id, []) if x > now - 60]
    if len(seen) >= RATE:
        _seen[trigger_id] = seen
        return False
    seen.append(now)
    _seen[trigger_id] = seen
    return True


def base_url(request: Request) -> str:
    if settings.PUBLIC_URL:
        return settings.PUBLIC_URL.rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost").split(",")[0].strip()
    return f"{proto}://{host}"


def guide(t: dict, base: str, workspace_id: str, token: str = "") -> dict:
    """What another system needs to send this connector its events: the address, headers, an example body,
    snippets to copy, the answers it gets, and the REST and MCP alternatives."""
    url = f"{base}/hooks/{token}" if token else f"{base}/hooks/<the secret address shown when the connector was made>"
    try:
        sample = json.loads(t["sample"]) if t.get("sample") else EXAMPLE
    except ValueError:
        sample = t["sample"]
    body = sample if isinstance(sample, str) else json.dumps(sample, ensure_ascii=False)
    signed = bool(t["signing_secret"])
    headers = {"Content-Type": "application/json",
               "Idempotency-Key": "<a unique id for this event; optional, a repeat is ignored>"}
    if signed:
        headers["X-Signature-256"] = "sha256=<HMAC-SHA256 of the raw body, as hex, with your signing secret>"
    quoted = body.replace("'", "'\\''")
    if signed:
        curl = (f"BODY='{quoted}'\nSIG=$(printf '%s' \"$BODY\" | openssl dgst -sha256 -hmac \"$SIGNING_SECRET\" | sed 's/^.* //')\n"
                f"curl -X POST '{url}' \\\n  -H 'Content-Type: application/json' \\\n  -H 'Idempotency-Key: evt_123' \\\n"
                "  -H \"X-Signature-256: sha256=$SIG\" \\\n  --data \"$BODY\"")
        js = ("import crypto from 'node:crypto';\n\nconst body = JSON.stringify(event);\n"
              "const sig = crypto.createHmac('sha256', process.env.SIGNING_SECRET).update(body).digest('hex');\n"
              f"await fetch('{url}', {{\n  method: 'POST',\n  headers: {{ 'Content-Type': 'application/json', "
              "'Idempotency-Key': event.id, 'X-Signature-256': `sha256=${sig}` },\n  body,\n});")
        py = ("import hashlib, hmac, json, os, urllib.request\n\nbody = json.dumps(event).encode()\n"
              "sig = hmac.new(os.environ['SIGNING_SECRET'].encode(), body, hashlib.sha256).hexdigest()\n"
              f"req = urllib.request.Request('{url}', data=body, method='POST', headers={{\n"
              "    'Content-Type': 'application/json', 'Idempotency-Key': event['id'], 'X-Signature-256': 'sha256=' + sig})\n"
              "urllib.request.urlopen(req, timeout=10)")
    else:
        curl = (f"curl -X POST '{url}' \\\n  -H 'Content-Type: application/json' \\\n  -H 'Idempotency-Key: evt_123' \\\n"
                f"  --data '{quoted}'")
        js = (f"await fetch('{url}', {{\n  method: 'POST',\n  headers: {{ 'Content-Type': 'application/json', "
              "'Idempotency-Key': event.id },\n  body: JSON.stringify(event),\n});")
        py = ("import json, urllib.request\n\n"
              f"req = urllib.request.Request('{url}', data=json.dumps(event).encode(), method='POST', headers={{\n"
              "    'Content-Type': 'application/json', 'Idempotency-Key': event['id']})\n"
              "urllib.request.urlopen(req, timeout=10)")
    steps = ["In the other system, open its webhook settings (often under Integrations, Developers or Notifications), "
             "or call the address from your own code when the event happens.",
             "Set the address below, method POST, and send the event as JSON. Any shape works: the team reads it as "
             "data. Keep the same shape for the same kind of event.",
             "Send a unique id per event in the Idempotency-Key header if the system retries; repeats are then ignored."]
    if signed:
        steps.append("Sign every request: an HMAC-SHA256 of the raw body with your signing secret, sent as "
                     "X-Signature-256: sha256=<hex>. Requests without a valid signature are refused.")
    steps.append("Send one test event and check it appears under Last received here. The team reads that sample to "
                 "plan its work.")
    return {"url": url, "url_known": bool(token), "method": "POST", "headers": headers, "example": body,
            "signed": signed, "steps": steps, "snippets": {"curl": curl, "javascript": js, "python": py},
            "responses": {"202": "Received: the members whose jobs this connector wakes start (or it is kept until "
                                 "the team is started)",
                          "200": "A repeat of an event already received (same Idempotency-Key)",
                          "401": "The signature is missing or wrong", "404": "Unknown address (it may have been changed)",
                          "413": f"The body is over {MAX_BODY // 1024} KB", "429": f"More than {RATE} events a minute"},
            "rest": {"url": f"{base}/api/teams/workspaces/{workspace_id}/triggers/{t['id']}/fire", "method": "POST",
                     "headers": {"Authorization": "Bearer atw_<a workspace key>", "Content-Type": "application/json"},
                     "body": {"payload": sample, "dedupe": "evt_123"}},
            "mcp": {"url": f"{base}/mcp", "headers": {"Authorization": "Bearer atw_<a workspace key>"},
                    "tool": "fire_trigger", "arguments": {"trigger": t["name"], "payload": sample}}}


# ------------------------------------------------------------------------------------------- workspace keys

async def add_key(ws: dict, uid: int, name: str) -> tuple[dict, str]:
    key = "atw_" + secrets.token_urlsafe(32)
    row = await store.one("INSERT INTO workspace_keys (workspace_id, uid, name, key_hash, prefix, created)"
                          " VALUES (?,?,?,?,?,?) RETURNING id, name, prefix, created, last_used",
                          (ws["id"], uid, (name or "").strip()[:60] or "Connector key", _sha(key), key[:10], store.now()))
    await store.event(ws["id"], "key", f"made the workspace key {row['name']}", "you")
    return row, key


async def keys_of(workspace_id: str) -> list[dict]:
    return await store.rows("SELECT id, name, prefix, created, last_used FROM workspace_keys WHERE workspace_id=? AND"
                            " revoked_at IS NULL ORDER BY id", (workspace_id,))


async def revoke_key(ws: dict, key_id: int) -> bool:
    row = await store.one("UPDATE workspace_keys SET revoked_at=? WHERE id=? AND workspace_id=? AND revoked_at IS NULL"
                          " RETURNING name", (store.now(), key_id, ws["id"]))
    if row:
        await store.event(ws["id"], "key", f"revoked the workspace key {row['name']}", "you")
    return bool(row)


async def key_workspace(key: str) -> dict | None:
    """The one workspace a workspace key reaches; None for an unknown or revoked key, or an owner turned off."""
    if not key.startswith("atw_") or len(key) > 100:
        return None
    row = await store.one("SELECT k.id AS key_id, w.* FROM workspace_keys k JOIN team_workspaces w ON w.id=k.workspace_id"
                          " JOIN users u ON u.id=w.uid WHERE k.key_hash=? AND k.revoked_at IS NULL AND w.deleted_at IS NULL"
                          " AND u.disabled_at IS NULL", (_sha(key),))
    if not row:
        return None
    await store.run("UPDATE workspace_keys SET last_used=? WHERE id=?", (store.now(), row.pop("key_id")))
    return row


def bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


# ------------------------------------------------------------------------------------------- HTTP

class TriggerIn(BaseModel):
    kind: str = Field(pattern="^(schedule|webhook)$")
    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=600)
    cron: str = Field(default="", max_length=120)
    tz: str = Field(default="UTC", max_length=60)
    signed: bool = False


class TriggerPatch(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=600)
    cron: str | None = Field(default=None, max_length=120)
    tz: str | None = Field(default=None, max_length=60)
    enabled: bool | None = None
    signed: bool | None = None


class FireIn(BaseModel):
    payload: object = None
    dedupe: str | None = Field(default=None, max_length=200)


class JobIn(BaseModel):
    member_id: int
    title: str = Field(min_length=1, max_length=120)
    instructions: str = Field(default="", max_length=6000)
    output: str = Field(default="", max_length=600)
    trigger_ids: list[int] = Field(default_factory=list)
    max_runs_per_day: int = Field(default=24, ge=1, le=288)


class JobPatch(BaseModel):
    member_id: int | None = None
    title: str | None = Field(default=None, max_length=120)
    instructions: str | None = Field(default=None, max_length=6000)
    output: str | None = Field(default=None, max_length=600)
    trigger_ids: list[int] | None = None
    max_runs_per_day: int | None = Field(default=None, ge=1, le=288)
    status: str | None = Field(default=None, pattern="^(active|paused)$")


class KeyIn(BaseModel):
    name: str = Field(default="", max_length=60)


def make_router() -> APIRouter:
    r = APIRouter()

    async def mine(request: Request, workspace_id: str) -> tuple[auth.Identity, dict]:
        ctx = await auth.require(request)
        try:
            return ctx, await store.workspace(workspace_id, ctx.uid)
        except LookupError:
            raise HTTPException(404, "Workspace not found")

    async def caller(request: Request, workspace_id: str) -> dict:
        """The page's session, an API key of the owner, or a workspace key for this workspace."""
        key = bearer(request)
        if key.startswith("atw_"):
            ws = await key_workspace(key)
            if not ws:
                raise HTTPException(401, "Unknown or revoked workspace key.")
            if ws["id"] != workspace_id:
                raise HTTPException(404, "Workspace not found")
            return ws
        return (await mine(request, workspace_id))[1]

    def bad(e: Exception) -> HTTPException:
        return HTTPException(404 if isinstance(e, LookupError) else 400, str(e))

    @r.post("/hooks/{token}", include_in_schema=False)
    async def hook(token: str, request: Request):
        """A connector's secret address: other systems post their events here."""
        t = None
        if 10 < len(token) <= 100:
            t = await store.one("SELECT tr.* FROM team_triggers tr JOIN team_workspaces w ON w.id=tr.workspace_id"
                                " WHERE tr.token_hash=? AND tr.kind='webhook' AND tr.removed_at IS NULL AND"
                                " w.deleted_at IS NULL", (_sha(token),))
        if not t:
            return JSONResponse({"error": "Unknown connector address."}, status_code=404)
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return JSONResponse({"error": f"The body is over {MAX_BODY // 1024} KB."}, status_code=413)
        body = await request.body()
        if len(body) > MAX_BODY:
            return JSONResponse({"error": f"The body is over {MAX_BODY // 1024} KB."}, status_code=413)
        if t["signing_secret"]:
            sent = next((request.headers.get(h) for h in SIGNATURE_HEADERS if request.headers.get(h)), "")
            if not signature_ok(vault.unseal(t["signing_secret"]), body, sent):
                return JSONResponse({"error": "The signature is missing or wrong."}, status_code=401)
        if not rate_ok(t["id"]):
            return JSONResponse({"error": "Too many events; try again in a minute."}, status_code=429,
                                headers={"Retry-After": "60"})
        dedupe = next((request.headers.get(h) for h in DEDUPE_HEADERS if request.headers.get(h)), None)
        out = await fire(t, payload_text(body, request.headers.get("content-type", "")), "webhook", dedupe)
        return JSONResponse({"ok": True, **out}, status_code=200 if out["status"] == "duplicate" else 202)

    @r.get("/hooks/{token}", include_in_schema=False)
    async def hook_get(token: str):
        return Response(status_code=405, headers={"Allow": "POST"})

    p = "/api/teams/workspaces/{workspace_id}"

    @r.get(p + "/triggers")
    async def listing(workspace_id: str, request: Request):
        _, ws = await mine(request, workspace_id)
        return {"triggers": [public(t) for t in await triggers_of(ws["id"])], "jobs": await jobs_of(ws["id"]),
                "keys": await keys_of(ws["id"]), "base": base_url(request), "can_seal": vault.can_seal(),
                "events": await events(ws["id"])}

    @r.post(p + "/triggers", status_code=201)
    async def create(workspace_id: str, body: TriggerIn, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            t, shown = await add_trigger(ws, body.kind, body.name, body.description, body.cron, body.tz, body.signed)
        except store.Refused as e:
            raise bad(e)
        out = {"trigger": public(t), **shown}
        if shown.get("token"):
            out["url"] = f"{base_url(request)}/hooks/{shown['token']}"
        await _tell_leader(ws, f"added the {'schedule' if t['kind'] == 'schedule' else 'connector'} {t['name']}")
        return out

    @r.patch(p + "/triggers/{trigger_id}")
    async def change(workspace_id: str, trigger_id: int, body: TriggerPatch, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            t, shown = await change_trigger(ws, trigger_id, **body.model_dump())
        except (store.Refused, LookupError) as e:
            raise bad(e)
        return {"trigger": public(t), **shown}

    @r.delete(p + "/triggers/{trigger_id}")
    async def delete(workspace_id: str, trigger_id: int, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            t = await trigger(ws["id"], trigger_id)
            await remove_trigger(ws, trigger_id)
        except LookupError as e:
            raise bad(e)
        await _tell_leader(ws, f"removed {t['name']}")
        return {"ok": True}

    @r.post(p + "/triggers/{trigger_id}/rotate")
    async def new_address(workspace_id: str, trigger_id: int, request: Request):
        auth.require_page(request)
        _, ws = await mine(request, workspace_id)
        try:
            token = await rotate(ws, trigger_id)
        except (store.Refused, LookupError) as e:
            raise bad(e)
        return {"token": token, "url": f"{base_url(request)}/hooks/{token}"}

    @r.get(p + "/triggers/{trigger_id}/guide")
    async def connector_guide(workspace_id: str, trigger_id: int, request: Request):
        auth.require_page(request)  # it shows the secret address
        _, ws = await mine(request, workspace_id)
        try:
            t = await trigger(ws["id"], trigger_id)
        except LookupError as e:
            raise bad(e)
        if t["kind"] != "webhook":
            raise HTTPException(400, "Only a connector has a guide.")
        return guide(t, base_url(request), ws["id"], kept_token(t))

    @r.post(p + "/triggers/{trigger_id}/test")
    async def test_event(workspace_id: str, trigger_id: int, body: FireIn, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            t = await trigger(ws["id"], trigger_id)
        except LookupError as e:
            raise bad(e)
        return await fire(t, as_payload(body.payload if body.payload is not None else EXAMPLE), "test")

    @r.post(p + "/triggers/{trigger_id}/fire", status_code=202)
    async def fire_api(workspace_id: str, trigger_id: int, body: FireIn, request: Request):
        ws = await caller(request, workspace_id)
        try:
            t = await trigger(ws["id"], trigger_id)
        except LookupError as e:
            raise bad(e)
        if len(as_payload(body.payload).encode()) > MAX_BODY:
            raise HTTPException(413, f"The payload is over {MAX_BODY // 1024} KB.")
        if not rate_ok(t["id"]):
            raise HTTPException(429, "Too many events; try again in a minute.")
        return await fire(t, as_payload(body.payload), "api", body.dedupe)

    @r.get(p + "/events")
    async def event_list(workspace_id: str, request: Request, before: int | None = None, trigger_id: int | None = None):
        _, ws = await mine(request, workspace_id)
        return await events(ws["id"], before, trigger_id)

    @r.get("/api/teams/schedule-preview")
    async def preview(request: Request, cron: str = "", tz: str = "UTC"):
        await auth.require(request)
        try:
            cron = check_schedule(cron, tz)
            return {"cron": cron, "tz": str(zone(tz).key),
                    "next": [{"at": x, "local": local_time(x, tz)} for x in next_times(cron, tz, n=3)]}
        except store.Refused as e:
            raise HTTPException(400, str(e))

    @r.get(p + "/jobs")
    async def job_list(workspace_id: str, request: Request):
        _, ws = await mine(request, workspace_id)
        return await jobs_of(ws["id"])

    @r.post(p + "/jobs", status_code=201)
    async def job_create(workspace_id: str, body: JobIn, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            j = await add_job(ws, body.member_id, body.title, instructions=body.instructions, output=body.output,
                              trigger_ids=body.trigger_ids, max_runs_per_day=body.max_runs_per_day)
        except (store.Refused, LookupError) as e:
            raise bad(e)
        await _tell_leader(ws, f"added the job {j['title']} for {j['member']}")
        return j

    @r.patch(p + "/jobs/{job_id}")
    async def job_change(workspace_id: str, job_id: int, body: JobPatch, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            return await change_job(ws, job_id, **body.model_dump())
        except (store.Refused, LookupError) as e:
            raise bad(e)

    @r.delete(p + "/jobs/{job_id}")
    async def job_delete(workspace_id: str, job_id: int, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            j = await job(ws["id"], job_id)
            await remove_job(ws, job_id)
        except LookupError as e:
            raise bad(e)
        await _tell_leader(ws, f"removed the job {j['title']}")
        return {"ok": True}

    @r.post(p + "/jobs/{job_id}/run")
    async def job_run(workspace_id: str, job_id: int, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            return await run_now(ws, await job(ws["id"], job_id))
        except (store.Refused, LookupError) as e:
            raise bad(e)

    @r.get(p + "/keys")
    async def key_list(workspace_id: str, request: Request):
        _, ws = await mine(request, workspace_id)
        return await keys_of(ws["id"])

    @r.post(p + "/keys", status_code=201)
    async def key_create(workspace_id: str, body: KeyIn, request: Request):
        auth.require_page(request)
        ctx, ws = await mine(request, workspace_id)
        row, key = await add_key(ws, ctx.uid, body.name)
        return {**row, "key": key}

    @r.delete(p + "/keys/{key_id}")
    async def key_delete(workspace_id: str, key_id: int, request: Request):
        auth.require_page(request)
        _, ws = await mine(request, workspace_id)
        if not await revoke_key(ws, key_id):
            raise HTTPException(404, "Key not found")
        return {"ok": True}

    return r


async def events(workspace_id: str, before: int | None = None, trigger_id: int | None = None, limit: int = 40) -> list[dict]:
    query = ("SELECT e.id, e.trigger_id, e.source, left(e.payload, 2000) AS payload, e.status, e.routed, e.received,"
             " t.name AS trigger FROM team_trigger_events e LEFT JOIN team_triggers t ON t.id=e.trigger_id"
             " WHERE e.workspace_id=?")
    params: tuple = (workspace_id,)
    if before:
        query += " AND e.id<?"
        params += (before,)
    if trigger_id:
        query += " AND e.trigger_id=?"
        params += (trigger_id,)
    found = await store.rows(query + " ORDER BY e.id DESC LIMIT ?", (*params, limit))
    for e in found:
        e["routed"] = json.loads(e["routed"] or "[]")
    return found


async def _tell_leader(ws: dict, text: str) -> None:
    """A change to what wakes the team, for the Leader (once the team is started; during setup it reads the
    setup when it is asked for its proposal)."""
    if ws.get("phase", "live") == "live":
        await runs.notify_lead(ws, f"The user {text}. Check whether the ongoing jobs still fit.")
