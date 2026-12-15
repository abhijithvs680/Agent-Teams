"""Remote control for Agent Teams over WhatsApp.

One Twilio WhatsApp number serves every user. A user links their phone by sending "LINK <code>" from it to
that number; each workspace then has its own Remote control switch. With it on, the page works as before and
the workspace also sends what needs the owner to WhatsApp (cards, the Leader's replies, blocked tasks,
finished work, failures); the owner's replies act on it: a message to the Leader, an answer to a card,
status, pause and resume.

- Incoming: Twilio calls the webhook. A request without a valid Twilio signature is refused; each message is
  saved once by its message id (Twilio retries) and answered at once; the worker does the rest.
- Outgoing: an outbox table. Cards go out at once; other notices of a workspace wait MERGE seconds and go out
  as one message; at most HOURLY notices per workspace an hour (cards are never held by it); quiet hours
  hold everything but cards (if
  the owner allows those). Outside WhatsApp's 24-hour window only Meta-approved templates may be sent, and
  only one per workspace until the owner writes back; what was held then goes out as one digest.
- Approvals by risk: questions and team, context, record set, artifact, decision and change cards are answered
  with yes/no; a step of a tool that acts outside this app needs a second "confirm", sent after the card has
  spelled out what exactly it will do (a high-risk one says it may not be reversible).
- Control: everything the page does for a workspace can be done here too: start a workspace (new), switch,
  Remote control on/off, pause/resume, auto/manual mode, the action rules (rules, allow/ask/block), and
  WhatsApp approvals on/off. Only linking the phone starts on the page (a code proves it is the owner).
- Text: cards say who asks for what in plain words; views (OpenUI) are drawn as text (waview), with a link
  when part of one (a diagram) can only be seen on the page.
- Runs act for the workspace owner with no page open (runs.py), so WhatsApp alone keeps a team going.

Settings (environment): TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM (+1...), PUBLIC_URL
(https://host, how Twilio and the owner reach this app), optional TWILIO_API_KEY_SID / TWILIO_API_KEY_SECRET,
TWILIO_MESSAGING_SERVICE_SID and TWILIO_CONTENT_CARD / _NEEDS_YOU / _BLOCKED / _DONE / _UPDATE (template SIDs).
"""
from __future__ import annotations

import asyncio
from email.utils import parsedate_to_datetime
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .. import auth, settings
from . import api as teams_api
from . import runs, store, waview

log = logging.getLogger("agent_teams.remote")

PREFIX = ""
CODE_TTL = 600  # a link code is valid 10 minutes
WINDOW = 24 * 3600 - 300  # WhatsApp's customer-service window, with 5 minutes to spare
MERGE = 30.0  # seconds a non-urgent notice waits for others of its workspace
HOURLY = 60  # update notices per workspace an hour (cards and answers to the owner are never held)
RETRIES = (60, 180, 360)  # seconds before each new attempt to send
IN_PER_MINUTE = 30  # messages a phone may send a minute
CATCH_UP = 900  # on start, messages Twilio could not deliver this many seconds back are fetched and handled
STALE_LINK = 90 * 86400  # a phone that has not written for this long must link again (numbers are recycled)
MAX_BODY = 1500  # characters in one WhatsApp message (Twilio's limit is 1600)
HOOKS: dict = {}  # set by main.py: save_file(uid, name, data, mime) -> attachment

DEFAULTS = {"notify": {"cards": True, "replies": True, "blocked": True, "done": True, "failed": True},
            "quiet": {"on": False, "start": "22:00", "end": "07:00", "tz": 0, "cards": True},
            "approvals": True}

HELP = ("*Agent Teams*\n"
        "• Any text: a message to the Leader\n"
        "• Reply *yes* or *no* to a card (a note may follow), or *approve 12* / *reject 12 reason*\n"
        "• *status*: where the work is · *waiting*: what needs you\n"
        "• *new:* goal: start a workspace with that goal; the Leader proposes a team\n"
        "• *start team*: start the team once its cards are approved\n"
        "• *workspaces*, *use 2*: list or switch workspaces · *remote off*: stop this one messaging you\n"
        "• *pause*: stop all work in the workspace now; *resume*: start it again\n"
        "• *mode auto* / *mode manual*: manual also asks before saving records and documents\n"
        "• *rules*: what outside actions may do; *allow 2*, *ask 2*, *block 2* (or *all*) to change\n"
        "• *approvals on* / *off*: answering cards from WhatsApp\n"
        "• *stop*, *start*: WhatsApp messages from Agent Teams\n"
        "• *unlink*: disconnect this phone")


def _env(name: str) -> str:
    return settings.env(name)


def _phone(value: str) -> str:
    """'whatsapp:+1 (408) 418-2612' -> '+14084182612'."""
    digits = re.sub(r"[^\d]", "", value.replace("whatsapp:", ""))
    return "+" + digits if digits else ""


def settings_of() -> dict:
    return {"sid": _env("TWILIO_ACCOUNT_SID"), "token": _env("TWILIO_AUTH_TOKEN"),
            "key": _env("TWILIO_API_KEY_SID"), "secret": _env("TWILIO_API_KEY_SECRET"),
            "from": _phone(_env("TWILIO_WHATSAPP_FROM")), "service": _env("TWILIO_MESSAGING_SERVICE_SID"),
            "public": settings.PUBLIC_URL.rstrip("/"),
            "templates": {k: _env(f"TWILIO_CONTENT_{k.upper()}") for k in ("card", "needs_you", "blocked", "done", "update")}}


def configured() -> bool:
    s = settings_of()
    return bool(s["sid"] and s["token"] and s["from"])


def open_link(workspace_id: str | None = None, uid: int | None = None) -> str:
    """The page's link for a workspace (PUBLIC_URL)."""
    base = settings_of()["public"]
    if not base:
        return ""
    return f"{base}{PREFIX}/" + (f"?ws={workspace_id}" if workspace_id else "")


# ------------------------------------------------------------------------------------------- schema

TABLES = [
    """CREATE TABLE IF NOT EXISTS team_remote (
        uid BIGINT PRIMARY KEY, phone TEXT UNIQUE, linked DOUBLE PRECISION, default_ws TEXT,
        settings TEXT NOT NULL DEFAULT '{}', last_in DOUBLE PRECISION, template_at DOUBLE PRECISION,
        stopped BOOLEAN NOT NULL DEFAULT FALSE, session TEXT, code TEXT, code_until DOUBLE PRECISION, pending TEXT)""",
    "ALTER TABLE team_remote ADD COLUMN IF NOT EXISTS origin TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS team_remote_code ON team_remote (code) WHERE code IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS team_remote_in (
        sid TEXT PRIMARY KEY, phone TEXT NOT NULL, uid BIGINT, data TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new',
        lease_until DOUBLE PRECISION, error TEXT, created DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS team_remote_in_status ON team_remote_in (status, created)",
    "CREATE INDEX IF NOT EXISTS team_remote_in_phone ON team_remote_in (phone, created DESC)",
    """CREATE TABLE IF NOT EXISTS team_remote_out (
        id BIGSERIAL PRIMARY KEY, uid BIGINT NOT NULL, phone TEXT NOT NULL, workspace_id TEXT, kind TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '', urgent BOOLEAN NOT NULL DEFAULT FALSE, approval_id BIGINT, template TEXT,
        variables TEXT, status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
        next_at DOUBLE PRECISION NOT NULL, lease_until DOUBLE PRECISION, sid TEXT, error TEXT,
        created DOUBLE PRECISION NOT NULL, sent DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS team_remote_out_due ON team_remote_out (status, next_at)",
    "CREATE INDEX IF NOT EXISTS team_remote_out_sid ON team_remote_out (sid)",
    "CREATE INDEX IF NOT EXISTS team_remote_out_ws ON team_remote_out (uid, workspace_id, id DESC)",
    "ALTER TABLE team_workspaces ADD COLUMN IF NOT EXISTS remote BOOLEAN NOT NULL DEFAULT FALSE",
]


async def create_tables(db) -> None:
    for statement in TABLES:
        await db.execute(statement)
    for r in await store.rows("SELECT uid FROM team_remote WHERE phone IS NOT NULL"):
        LINKED[r["uid"]] = ""


# ------------------------------------------------------------------------------------------- records

def _settings(raw) -> dict:
    out = json.loads(json.dumps(DEFAULTS))
    try:
        saved = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except ValueError:
        saved = {}
    for k, v in saved.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update({kk: vv for kk, vv in v.items() if kk in out[k]})
        elif k in out:
            out[k] = v
    return out


async def remote_of(uid: int) -> dict | None:
    r = await store.one("SELECT * FROM team_remote WHERE uid=? AND phone IS NOT NULL", (uid,))
    if r:
        r["settings"] = _settings(r["settings"])
        r["pending"] = json.loads(r["pending"]) if r["pending"] else None
    return r


async def remote_by_phone(phone: str) -> dict | None:
    r = await store.one("SELECT * FROM team_remote WHERE phone=?", (phone,))
    if r:
        r["settings"] = _settings(r["settings"])
        r["pending"] = json.loads(r["pending"]) if r["pending"] else None
    return r


def _window_open(r: dict, at: float | None = None) -> bool:
    return bool(r.get("last_in")) and (at or time.time()) - r["last_in"] < WINDOW


def masked(phone: str) -> str:
    return phone[:3] + " ••••• " + phone[-4:] if len(phone) > 8 else phone


LINKED: dict[int, str] = {}  # uids with a linked phone


# ------------------------------------------------------------------------------------------- Twilio

class SendError(Exception):
    def __init__(self, message: str, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


async def _post_message(data: dict) -> dict:
    s = settings_of()
    auth = (s["key"], s["secret"]) if s["key"] and s["secret"] else (s["sid"], s["token"])
    url = f"https://api.twilio.com/2010-04-01/Accounts/{s['sid']}/Messages.json"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(url, data=data, auth=auth)
    except httpx.HTTPError as e:
        raise SendError(f"Twilio could not be reached: {type(e).__name__}")
    if resp.status_code >= 400:
        try:
            err = resp.json()
            message = f"{err.get('code', resp.status_code)}: {err.get('message', '')}"
        except ValueError:
            message = f"HTTP {resp.status_code}"
        raise SendError(message, permanent=400 <= resp.status_code < 500 and resp.status_code != 429)
    return resp.json()


async def send_whatsapp(to: str, body: str = "", template: str = "", variables: dict | None = None) -> str:
    """Send one WhatsApp message through Twilio; returns its message SID. Replaced in tests."""
    s = settings_of()
    data = {"To": f"whatsapp:{to}"}
    if s["service"]:
        data["MessagingServiceSid"] = s["service"]
    else:
        data["From"] = f"whatsapp:{s['from']}"
    if template:
        data["ContentSid"] = template
        if variables:
            data["ContentVariables"] = json.dumps(variables)
    else:
        data["Body"] = body[:1600]
    if s["public"]:
        data["StatusCallback"] = f"{s['public']}{PREFIX}/api/remote/whatsapp/status"
    out = await _post_message(data)
    return out.get("sid", "")


def signature_ok(url: str, params: dict, signature: str, token: str) -> bool:
    """Twilio's request signature: HMAC-SHA1 of the URL followed by each POST field name and value, sorted."""
    if not signature or not token:
        return False
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = base64.b64encode(hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(digest, signature)


def _urls(request: Request) -> list[str]:
    """The URLs Twilio may have signed: the public one set in ZEOS_PUBLIC_URL, and the one this request came to."""
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    out = []
    if settings_of()["public"]:
        out.append(settings_of()["public"] + path)
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if host:
        out.append(f"{proto}://{host}{path}")
    return out


# ------------------------------------------------------------------------------------------- text for WhatsApp

_VIEW = re.compile(r"```(?:openui|openui-lang)[^\n]*\n(.*?)(?:```|$)", re.S)


def wa_text(text: str) -> tuple[str, bool]:
    """Markdown as WhatsApp shows it, views drawn as text (waview); True when part of a view can only be seen
    on the page (a diagram, more rows than fit)."""
    had_view = False

    def draw(m) -> str:
        nonlocal had_view
        body, lost = waview.render(m.group(1))
        had_view = had_view or lost
        return body

    text = _VIEW.sub(draw, text)
    text = re.sub(r"^#{1,6}\s+(.+)$", r"*\1*", text, flags=re.M)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"__(.+?)__", r"_\1_", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", text)
    text = re.sub(r"^\s*[-*]\s+", "• ", text, flags=re.M)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, had_view


def _fit(text: str, link: str) -> str:
    if len(text) <= MAX_BODY:
        return text
    tail = f"\n\n… the rest on the page: {link}" if link else "\n\n… the rest on the page."
    cut = text[:MAX_BODY - len(tail)]
    cut = cut[:cut.rfind("\n")] if cut.rfind("\n") > MAX_BODY // 2 else cut
    return cut.rstrip() + tail


def _var(text: str, limit: int = 300) -> str:
    """A template variable: one line (WhatsApp refuses new lines and runs of spaces in them)."""
    text = re.sub(r"\s+", " ", re.sub(r"[*_~`]", "", text)).strip()
    return (text[:limit - 1] + "…") if len(text) > limit else text or "-"


# ------------------------------------------------------------------------------------------- what goes out

def _spawn(coro) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


_TASKS: set = set()


def on_event(ws: dict, type_: str, data: dict) -> None:
    """runs.publish_ws's listener: cards and the Leader's replies of a workspace with Remote control on."""
    if not LINKED or ws.get("uid") not in LINKED:
        return
    if type_ == "needs_you" and data.get("approval"):
        _spawn(card(ws, data["approval"], data.get("member") or data["approval"].get("requested_by", "")))
    elif type_ == "message" and (data.get("message") or {}).get("kind") == "leader":
        m = data["message"]
        if (m.get("ref") or {}).get("via") == "WhatsApp":
            return
        _spawn(notice(ws, "replies", m["body"], who=m.get("sender") or "Leader"))


async def _target(ws: dict, kind: str, force: bool = False) -> tuple[dict, dict] | None:
    """The owner's remote record and the workspace's current row, when this notice goes to WhatsApp."""
    if not configured():
        return None
    w = await store.one("SELECT id, uid, title, remote FROM team_workspaces WHERE id=? AND deleted_at IS NULL", (ws["id"],))
    if not w or not w["remote"]:
        return None
    r = await remote_of(w["uid"])
    if not r or (r["stopped"] and not force):
        return None
    group = "cards" if kind == "card" else kind
    if not force and not r["settings"]["notify"].get(group, True):
        return None
    return r, w


def risk_of(a: dict) -> str:
    """'question', 'low', 'medium' or 'high': what answering this card over WhatsApp may do. A step of a tool that
    acts outside this app is medium, a high-risk one high: both need a second "confirm"."""
    if a["kind"] == "clarification":
        return "question"
    if a["kind"] != "approval":
        return "low"
    acts = _actions(a)
    if any(x.get("risk") == "high" for x in acts):
        return "high"
    if acts and all(x.get("group") != "act" for x in acts):
        return "low"
    return "medium"


def _actions(a: dict) -> list[dict]:
    return ((a.get("detail") or {}).get("pending") or {}).get("actions") or []


def _questions(a: dict) -> list[dict]:
    return ((a.get("detail") or {}).get("pending") or {}).get("questions") or []


def _short(text, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind("; "))
    return (cut[:stop + 1] if stop > limit // 2 else cut.rstrip() + "…")


def action_text(x: dict) -> str:
    """One step of an approval card in plain words: 'Shop: create_refund (order 1182; amount 40)'."""
    words = x.get("label") or x.get("tool", "").replace("_", " ")
    args = x.get("args") or {}
    bits = [f"{k} {_short(v, 50)}" for k, v in list(args.items())[:4]
            if isinstance(v, str | int | float | bool) and str(v).strip()]
    rows = args.get("rows")
    if isinstance(rows, list):
        bits.append(f"{len(rows)} row{'s' if len(rows) != 1 else ''}")
    return words + (f" ({'; '.join(bits)})" if bits else "")


def _steps_text(a: dict) -> str:
    return "\n".join(f"• {action_text(x)}" for x in _actions(a)) or "• " + _short(a["summary"], 200)


def _effects(a: dict) -> str:
    acts = _actions(a)
    if any(x.get("risk") == "high" for x in acts):
        return "This changes things outside the team and may not be reversible."
    if any(x.get("group") == "act" for x in acts):
        return "This acts in a connected system outside the team."
    return ""


def card_text(w: dict, a: dict, who: str, allowed: bool = True) -> str:
    """A card as the owner reads it on WhatsApp: who asks, what exactly, and how to answer."""
    risk = risk_of(a)
    link = open_link(w["id"], w["uid"])
    kind, d, summary = a["kind"], a.get("detail") or {}, a["summary"]
    head = f"*{w['title']}* · card {a['id']}"
    if risk == "question":
        qs = _questions(a)
        if len(qs) > 1:
            body = f"*{who}* asks:\n" + "\n".join(f"{i}. {q.get('question', '')}" for i, q in enumerate(qs, 1))
            return f"{head}\n{body}\n\nReply to this message with one answer per line (1. …, 2. …)."
        q = qs[0].get("question", "") if qs else re.sub(r"^asks:?\s*", "", summary)
        return f"{head}\n*{who}* asks:\n{q}\n\nReply to this message with your answer."
    if kind == "approval":
        note = ((d.get("pending") or {}).get("note") or "").strip()
        body = f"*{who}* wants to:\n{_steps_text(a)}" + (f"\n\nWhy: {_short(note, 300)}" if note else "")
        effect = _effects(a)
        if effect:
            body += f"\n\n⚠ {effect}"
    elif kind == "artifact":
        m = re.match(r"(.+? v\d+): (.*)$", summary, re.S)
        title, about = (m.group(1), m.group(2)) if m else (summary, "")
        body = f"*{who}* sent a document for your approval:\n_{_short(title, 200)}_" + (f"\n{_short(about, 400)}" if about else "")
    elif kind == "team":
        add = d.get("add") or []
        body = f"*{who}* proposes this team:\n" + "\n".join(
            f"• {x.get('name', '')} — {_short(x.get('role', ''), 80)}" for x in add[:10])
    elif kind == "jobs":
        lines = [f"• {x.get('title', '')} — {x.get('member', '')}, on "
                 f"{', '.join(x.get('triggers') or []) or x.get('schedule') or 'the start'}" for x in (d.get("jobs") or [])[:8]]
        lines += [f"• First run: {x.get('title', '')}" + (f" — {x['assignee']}" if x.get("assignee") else "")
                  for x in (d.get("kickoff") or [])[:6]]
        body = f"*{who}* proposes the ongoing work and the first run:\n" + "\n".join(lines)
        if w.get("phase", "live") != "live":
            body += "\n\nApproving starts nothing; send *start team* when you are ready."
    elif kind == "decision":
        body = f"*{who}* asks you to decide:\n{_short(summary, 500)}"
    elif kind == "change":
        body = f"*{who}* proposes a change to the plan:\n{_short(summary, 500)}"
    elif kind == "context":
        body = f"*{who}* proposes the work's {d.get('part', 'context')}:\n{_short(summary, 500)}"
    elif kind == "records":
        body = f"*{who}* proposes a record set:\n_{d.get('name', '')}_: " + ", ".join(
            f["name"] for f in (d.get("fields") or [])[:15])
    else:
        body = f"*{who}*: {_short(summary, 500)}"
    if not allowed:
        return f"{head}\n{body}\n\nApprovals from WhatsApp are off: send *approvals on*, or answer it on the page: {link or 'open Agent Teams'}"
    if risk == "high":
        how = "Reply *yes* to allow it (you will be asked to confirm; it may not be reversible) or *no* to stop it."
    elif risk == "medium":
        how = "Reply *yes* to allow it (you will be asked to confirm) or *no* to stop it. A note may follow."
    elif kind == "approval":
        how = "Reply *yes* to allow it or *no* to stop it. A note may follow."
    else:
        how = "Reply *yes* to approve or *no* to reject. A note may follow."
    return f"{head}\n{body}\n\n{how}" + (f"\nDetails: {link}" if link else "")


async def card(ws: dict, a: dict, who: str) -> None:
    t = await _target(ws, "card")
    if not t:
        return
    r, w = t
    a = {**a, "detail": a.get("detail") if isinstance(a.get("detail"), dict) else json.loads(a.get("detail") or "{}")}
    await _queue(r, w, "card", card_text(w, a, who, r["settings"]["approvals"]), urgent=True, approval_id=a["id"])


async def notice(ws: dict, kind: str, text: str, who: str = "", force: bool = False) -> None:
    """A notice for the owner: kind 'replies' (the Leader's reply), 'blocked', 'done' or 'failed'."""
    try:
        t = await _target(ws, kind, force)
        if not t:
            return
        r, w = t
        body, view = wa_text(text)
        link = open_link(w["id"], w["uid"])
        if kind in ("blocked", "failed"):  # a report written for the team: its start is what the owner needs
            body = _short(body, 450)
        label = {"replies": f"{who or 'Leader'} says:", "blocked": "A task is blocked:", "done": "Work finished:",
                 "failed": "Something went wrong:"}[kind]
        hint = {"blocked": "\nReply to tell the Leader how to continue.", "failed": "\nReply to tell the Leader what to do."}
        # The workspace title is the first line alone, so notices merged into one message keep their own labels.
        body = (f"*{w['title']}*\n_{label}_\n{body}" + hint.get(kind, "")
                + (f"\nThe full view: {link}" if view and link else ""))
        await _queue(r, w, kind, _fit(body, link))
    except Exception:
        log.exception("queueing a WhatsApp notice failed")


async def _queue(r: dict, w: dict | None, kind: str, body: str, urgent: bool = False, approval_id: int | None = None,
                 template: str = "", variables: dict | None = None) -> dict:
    t = time.time()
    row = await store.one(
        "INSERT INTO team_remote_out (uid, phone, workspace_id, kind, body, urgent, approval_id, template, variables,"
        " next_at, created) VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING *",
        (r["uid"], r["phone"], w["id"] if w else None, kind, body, urgent, approval_id, template or None,
         json.dumps(variables) if variables else None, t if urgent else t + MERGE, t))
    poke()
    return row


async def reply(r: dict, body: str, w: dict | None = None) -> None:
    """An answer to the owner's own message: sent at once (the window is open, they just wrote)."""
    await _queue(r, w, "answer", _fit(body, open_link(w["id"], w["uid"]) if w else ""), urgent=True)


# ------------------------------------------------------------------------------------------- the sender

def _local(r: dict, at: float) -> datetime:
    return datetime.fromtimestamp(at, timezone.utc) + timedelta(minutes=int(r["settings"]["quiet"].get("tz") or 0))


def quiet_until(r: dict, at: float) -> float | None:
    """When quiet hours end, if `at` falls inside them; else None."""
    q = r["settings"]["quiet"]
    if not q.get("on"):
        return None
    try:
        sh, sm = (int(x) for x in q["start"].split(":"))
        eh, em = (int(x) for x in q["end"].split(":"))
    except (ValueError, KeyError):
        return None
    now = _local(r, at)
    minutes, start, end = now.hour * 60 + now.minute, sh * 60 + sm, eh * 60 + em
    inside = start <= minutes < end if start < end else minutes >= start or minutes < end
    if not inside:
        return None
    wait = (end - minutes) % (24 * 60) or 24 * 60
    return at + wait * 60 - now.second


async def _claim_out(limit: int = 20) -> list[dict]:
    t = time.time()
    return await store.rows(
        "UPDATE team_remote_out SET status='sending', lease_until=? WHERE id IN (SELECT id FROM team_remote_out"
        " WHERE (status='queued' AND next_at<=?) OR (status='sending' AND lease_until<?) ORDER BY urgent DESC, id"
        " FOR UPDATE SKIP LOCKED LIMIT ?) RETURNING *", (t + 120, t, t, limit))


async def _set_out(row_id: int, **values) -> None:
    sets = list(values.items())
    await store.run(f"UPDATE team_remote_out SET {', '.join(k + '=?' for k, _ in sets)} WHERE id=?",
                    (*[v for _, v in sets], row_id))


async def deliver(row: dict) -> None:
    """Send one due outbox row: merged with its workspace's other due notices, within the window, quiet hours
    and the hourly limit; outside the window as a template."""
    t = time.time()
    r = await remote_of(row["uid"])
    if not r or r["phone"] != row["phone"]:
        await _set_out(row["id"], status="dropped", error="The phone was unlinked.", lease_until=None)
        return
    if row["kind"] != "answer":
        if r["stopped"] and row["kind"] != "failed":
            await _set_out(row["id"], status="dropped", error="Messages are stopped (STOP).", lease_until=None)
            return
        if row["approval_id"] and not await store.one("SELECT 1 AS x FROM team_approvals WHERE id=? AND status='open'",
                                                      (row["approval_id"],)):
            await _set_out(row["id"], status="dropped", error="Answered before it was sent.", lease_until=None)
            return
        later = quiet_until(r, t)
        if later and not (row["kind"] == "card" and r["settings"]["quiet"].get("cards", True)):
            await _set_out(row["id"], status="queued", next_at=later, lease_until=None)
            return
        if row["workspace_id"] and row["kind"] not in ("card", "answer"):
            hour = await store.one("SELECT COUNT(*) AS n, MIN(sent) AS first FROM team_remote_out WHERE uid=? AND"
                                   " workspace_id=? AND sent>? AND kind NOT IN ('card', 'answer')",
                                   (row["uid"], row["workspace_id"], t - 3600))
            if hour["n"] >= HOURLY:
                await _set_out(row["id"], status="queued", next_at=hour["first"] + 3600, lease_until=None)
                return
    w = await store.one("SELECT id, uid, title FROM team_workspaces WHERE id=?", (row["workspace_id"],)) if row["workspace_id"] else None
    body, template, variables = row["body"], row["template"] or "", json.loads(row["variables"]) if row["variables"] else None
    merged: list[int] = []
    if row["kind"] in ("replies", "blocked", "done", "failed") and w:
        others = await store.rows(
            "UPDATE team_remote_out SET status='merged', lease_until=NULL WHERE id IN (SELECT id FROM team_remote_out"
            " WHERE uid=? AND workspace_id=? AND status='queued' AND kind IN ('replies', 'blocked', 'done', 'failed')"
            " AND id<>? AND next_at<=? ORDER BY id FOR UPDATE SKIP LOCKED) RETURNING id, kind, body",
            (row["uid"], row["workspace_id"], row["id"], t + MERGE))
        if others:
            merged = [o["id"] for o in others]
            head = f"*{w['title']}*"
            parts = [_strip_head(row["body"], head)] + [_strip_head(o["body"], head) for o in others]
            body = _fit(head + "\n" + "\n\n".join(parts), open_link(w["id"], w["uid"]))
    if not _window_open(r, t) and not template:
        if row["kind"] == "answer":
            await _set_out(row["id"], status="dropped", error="Outside the 24-hour window.", lease_until=None)
            return
        if r["template_at"] and (not r["last_in"] or r["template_at"] > r["last_in"]):
            # one template per absence: the rest waits for the owner to write back, then goes out as a digest
            await _set_out(row["id"], status="held", lease_until=None)
            if merged:
                await store.run("UPDATE team_remote_out SET status='held' WHERE id = ANY(?)", (merged,))
            return
        template, variables = await _template_for(row, w)
        if not template:
            await _set_out(row["id"], status="held", error="No approved template for this notice (TWILIO_CONTENT_*).",
                           lease_until=None)
            return
    elif row["kind"] == "card" and not template:
        a = await store.one("SELECT * FROM team_approvals WHERE id=?", (row["approval_id"],))
        tpl = settings_of()["templates"]["card"]
        if tpl and a and risk_of({**a, "detail": json.loads(a["detail"] or "{}")}) != "question" \
                and r["settings"]["approvals"]:
            template, variables = tpl, {"1": _var(body, 1000)}
    try:
        sid = await send_whatsapp(row["phone"], body, template, variables)
    except SendError as e:
        attempt = row["attempts"] + 1
        if e.permanent or attempt > len(RETRIES):
            await _set_out(row["id"], status="failed", attempts=attempt, error=str(e)[:500], lease_until=None)
        else:
            await _set_out(row["id"], status="queued", attempts=attempt, error=str(e)[:500],
                           next_at=t + RETRIES[attempt - 1], lease_until=None)
        if merged:
            await store.run("UPDATE team_remote_out SET status='queued' WHERE id = ANY(?)", (merged,))
        log.warning("WhatsApp send failed (row %s): %s", row["id"], e)
        return
    await _set_out(row["id"], status="sent", sid=sid, sent=time.time(), attempts=row["attempts"] + 1, error=None,
                   lease_until=None, template=template or None, variables=json.dumps(variables) if variables else None)
    if merged:
        await store.run("UPDATE team_remote_out SET sid=?, sent=? WHERE id = ANY(?)", (sid, time.time(), merged))
    if template and template != settings_of()["templates"]["card"]:
        await store.run("UPDATE team_remote SET template_at=? WHERE uid=?", (time.time(), row["uid"]))


def _strip_head(body: str, head: str) -> str:
    return body[len(head):].lstrip(" ·\n") if body.startswith(head) else body


async def _template_for(row: dict, w: dict | None) -> tuple[str, dict | None]:
    tpl = settings_of()["templates"]
    title = _var(w["title"], 60) if w else "Agent Teams"
    if row["kind"] == "card":
        n = await store.one("SELECT COUNT(*) AS n FROM team_approvals WHERE workspace_id=? AND status='open'", (w["id"],))
        return tpl["needs_you"], {"1": title, "2": str(max(1, n["n"]))}
    if row["kind"] == "blocked" and tpl["blocked"]:
        return tpl["blocked"], {"1": title, "2": _var(_strip_head(row["body"], f"*{w['title']}* · blocked"), 200)}
    if row["kind"] == "done" and tpl["done"]:
        return tpl["done"], {"1": title}
    return tpl["update"], {"1": title, "2": _var(_strip_head(row["body"], f"*{w['title']}*"), 200)}


# ------------------------------------------------------------------------------------------- what comes in

COMMANDS = {"help", "menu", "?", "status", "waiting", "workspaces", "use", "pause", "resume", "stop", "start", "unlink",
            "approve", "reject", "yes", "no", "ok", "confirm", "answer", "new", "remote", "mode", "rules", "allow",
            "ask", "block", "approvals"}
YES = {"yes", "approve", "ok", "y", "👍", "approved"}
NO = {"no", "reject", "n", "👎", "rejected"}


async def handle(row: dict) -> None:
    """One message from a phone."""
    data = json.loads(row["data"])
    phone = row["phone"]
    text = (data.get("Body") or "").strip()
    linkm = re.fullmatch(r"(?i)link\s+(\d{6})", text)
    if linkm:
        await _link(phone, linkm.group(1))
        return
    r = await remote_by_phone(phone)
    if not r or not r["linked"]:
        earlier = await store.one("SELECT COUNT(*) AS n FROM team_remote_in WHERE phone=? AND uid IS NULL AND sid<>?"
                                  " AND created>?", (phone, row["sid"], time.time() - 86400))
        if not earlier["n"]:
            await _send_direct(phone, "This number is not linked to Agent Teams. On the page, open Remote control"
                                      " → Link my WhatsApp, then send the code it shows.")
        return
    await store.run("UPDATE team_remote_in SET uid=? WHERE sid=?", (r["uid"], row["sid"]))
    if r["last_in"] and time.time() - r["last_in"] > STALE_LINK:
        await store.run("UPDATE team_remote SET phone=NULL, linked=NULL WHERE uid=?", (r["uid"],))
        LINKED.pop(r["uid"], None)
        await _send_direct(phone, "This phone has not written for 90 days, so it was unlinked. Link it again"
                                  " on the page → Remote control.")
        return
    await store.run("UPDATE team_remote SET last_in=? WHERE uid=?", (time.time(), r["uid"]))
    r["last_in"] = time.time()
    # what waited for the owner to write back goes out now, merged per workspace
    if await store.one("SELECT 1 AS x FROM team_remote_out WHERE uid=? AND status='held' LIMIT 1", (r["uid"],)):
        await store.run("UPDATE team_remote_out SET status='queued', next_at=? WHERE uid=? AND status='held'",
                        (time.time(), r["uid"]))
        poke()
    replied = None
    if data.get("OriginalRepliedMessageSid"):
        replied = await store.one("SELECT * FROM team_remote_out WHERE sid=? AND uid=? ORDER BY id LIMIT 1",
                                  (data["OriginalRepliedMessageSid"], r["uid"]))
    try:
        await _command(r, row, data, text, replied)
    except store.Refused as e:
        await reply(r, str(e))


async def _send_direct(phone: str, body: str) -> None:
    """A message to a phone that is not (yet) linked: right after it wrote, so inside its window."""
    try:
        await send_whatsapp(phone, body)
    except SendError as e:
        log.warning("WhatsApp reply to an unlinked phone failed: %s", e)


async def _link(phone: str, code: str) -> None:
    t = time.time()
    r = await store.one("SELECT * FROM team_remote WHERE code=? AND code_until>?", (code, t))
    if not r:
        await _send_direct(phone, "That code is not valid or has expired. Make a new one on the page → Remote control.")
        return
    old = await store.one("SELECT uid FROM team_remote WHERE phone=? AND uid<>?", (phone, r["uid"]))
    if old:  # a phone belongs to one account: the other account loses it
        await store.run("UPDATE team_remote SET phone=NULL, linked=NULL WHERE uid=?", (old["uid"],))
        await store.run("UPDATE team_workspaces SET remote=FALSE WHERE uid=?", (old["uid"],))
        LINKED.pop(old["uid"], None)
    previous = r["phone"]
    await store.run("UPDATE team_remote SET phone=?, linked=?, last_in=?, code=NULL, code_until=NULL, stopped=FALSE,"
                    " template_at=NULL WHERE uid=?", (phone, t, t, r["uid"]))
    LINKED[r["uid"]] = ""
    if previous and previous != phone:
        await _send_direct(previous, "Agent Teams is now linked to another phone; this one will get no more messages.")
    first = await store.one("SELECT id, title FROM team_workspaces WHERE uid=? AND deleted_at IS NULL ORDER BY updated"
                            " DESC LIMIT 1", (r["uid"],))
    if first and not r["default_ws"]:
        await store.run("UPDATE team_remote SET default_ws=? WHERE uid=?", (first["id"], r["uid"]))
    await _send_direct(phone, "Linked. This phone now controls your Agent Teams.\nOn the page, turn on *Remote control*"
                              " for each workspace that should message you here.\n\n" + HELP)
    from . import events
    events.publish(r["uid"], "", "remote")


async def _remote_workspaces(uid: int) -> list[dict]:
    return await store.rows("SELECT id, title, remote, paused FROM team_workspaces WHERE uid=? AND deleted_at IS NULL"
                            " ORDER BY updated DESC LIMIT 30", (uid,))


async def _workspace_for(r: dict, replied: dict | None) -> dict | None:
    """The workspace a message acts on: the one of the message it replies to, else the default one."""
    wid = (replied or {}).get("workspace_id") or r["default_ws"]
    if not wid:
        on = [w for w in await _remote_workspaces(r["uid"]) if w["remote"]]
        wid = on[0]["id"] if on else None
    if not wid:
        return None
    try:
        return await store.workspace(wid, r["uid"])
    except LookupError:
        return None


async def _command(r: dict, row: dict, data: dict, text: str, replied: dict | None) -> None:
    payload = (data.get("ButtonPayload") or "").strip().lower()
    button = (data.get("ButtonText") or "").strip().lower()
    words = text.split()
    word = payload or (words[0].lower().rstrip(".,!:") if words else "")
    if button in ("show waiting", "waiting"):
        word = "waiting"
    elif button == "status":
        word = "status"
    rest = text.split(None, 1)[1] if len(words) > 1 and not payload else ""
    media = int(data.get("NumMedia") or 0)
    if word in ("help", "menu", "?") and not media:
        await reply(r, HELP)
        return
    if word == "unlink" and not rest:
        await store.run("UPDATE team_remote SET phone=NULL, linked=NULL, pending=NULL WHERE uid=?", (r["uid"],))
        await store.run("UPDATE team_workspaces SET remote=FALSE WHERE uid=?", (r["uid"],))
        await store.run("UPDATE team_remote_out SET status='dropped' WHERE uid=? AND status IN ('queued', 'held')", (r["uid"],))
        LINKED.pop(r["uid"], None)
        await _send_direct(r["phone"], "Unlinked. Agent Teams will send nothing more to this phone.")
        return
    if word in ("stop", "start") and not rest:
        await store.run("UPDATE team_remote SET stopped=? WHERE uid=?", (word == "stop", r["uid"]))
        if word == "stop":
            await store.run("UPDATE team_remote_out SET status='dropped' WHERE uid=? AND status IN ('queued', 'held')"
                            " AND kind<>'answer'", (r["uid"],))
        await reply(r, "Stopped: nothing is sent until you send *start*. Your messages still reach the team."
                    if word == "stop" else "Started: you get messages again.")
        return
    if word == "workspaces" and not rest:
        ws = await _remote_workspaces(r["uid"])
        lines = [f"{i}. {w['title']}" + (" (default)" if w["id"] == r["default_ws"] else "")
                 + ("" if w["remote"] else " · remote off") for i, w in enumerate(ws, 1)]
        await reply(r, "*Workspaces*\n" + ("\n".join(lines) or "None yet.") + "\n\nSend *use 2* to switch.")
        return
    if word == "use" and rest and await _use(r, rest):
        return
    if word == "waiting" and not rest:
        await _waiting(r)
        return
    newm = re.match(r"(?is)^new(?:\s+workspace)?\s*:\s*(\S.*)", text)  # "new: goal" (a bare "new ..." is a message)
    if newm and not payload:
        await _new(r, newm.group(1).strip(), data, media)
        return
    if word == "approvals" and rest.strip().lower() in ("on", "off"):
        on = rest.strip().lower() == "on"
        await _save_settings(r, {"approvals": on})
        await reply(r, "Approvals from WhatsApp are on: answer cards here." if on else
                    "Approvals from WhatsApp are off: cards still come here, answer them on the page.")
        return
    w = await _workspace_for(r, replied)
    if not w:
        await reply(r, "No workspace sends to WhatsApp yet. Send *workspaces* and *use 1*, or *new:* and a goal.")
        return
    if word == "remote" and rest.strip().lower() in ("on", "off"):
        on = rest.strip().lower() == "on"
        await switch(w, on)
        await reply(r, f"Remote control is {'on' if on else 'off'} for *{w['title']}*."
                       + ("" if on else " Send *use* and its number to turn it on again."), w if on else None)
        return
    if not w["remote"]:
        await reply(r, f"Remote control is off for *{w['title']}*. Send *remote on* to turn it on, or *workspaces*.")
        return
    if word == "mode" and rest.strip().lower() in ("auto", "manual"):
        mode = rest.strip().lower()
        await store.update_workspace(w["id"], mode=mode)
        await store.run("UPDATE threads SET mode=? WHERE team_ws=?", (mode, w["id"]))
        await store.event(w["id"], "mode", f"mode {mode} (via WhatsApp)", "you")
        runs.publish_ws(w, "workspace")
        await reply(r, f"*{w['title']}* is in {mode} mode: " + ("outside actions follow the rules; saving records"
                    " and documents runs freely." if mode == "auto" else "saving records and documents asks you too."), w)
        return
    if word == "rules" and not rest:
        await reply(r, await rules_text(w), w)
        return
    if word in ("allow", "ask", "block") and rest and await _rule(r, w, word, rest.strip()):
        return
    if word == "status" and not rest:
        await reply(r, await status_text(w), w)
        return
    if word in ("pause", "resume") and not rest:
        if word == "pause":
            stopped = await teams_api.stop_workspace(w, "you via WhatsApp")
            await reply(r, f"*{w['title']}*: stopped. " + (f"{', '.join(stopped)} stopped now; " if stopped else "")
                           + "nothing starts until you send *resume*.", w)
        else:
            again = await teams_api.start_workspace(w, "you via WhatsApp")
            await reply(r, f"*{w['title']}*: started again" + (f"; {again} task(s) pick up where they were." if again
                                                                else "."), w)
        return
    if word == "confirm" and not rest:
        await _confirm(r)
        return
    if word == "start" and rest.strip().lower() == "team":
        try:
            out = await teams_api.start_team(w, "you via WhatsApp")
        except store.Refused as e:
            await reply(r, f"*{w['title']}*: {e}", w)
            return
        await reply(r, f"*{w['title']}*: the team is started"
                       + (f"; {out['tasks']} first-run task(s) run now" if out["tasks"] else "")
                       + (f"; {out['jobs']} ongoing job(s) are active" if out["jobs"] else "") + ".", w)
        return
    # an answer to a card: a reply to it, "approve 12 note", or a bare yes/no when only one card is open
    target, note, verdict = await _card_answer(r, w, word, rest, text, replied)
    if target is not None:
        await answer_card(r, target, verdict, note, text)
        return
    await _to_leader(r, w, text, data, media)


async def _save_settings(r: dict, change: dict) -> None:
    merged = _settings({**r["settings"], **change})
    await store.run("UPDATE team_remote SET settings=? WHERE uid=?", (json.dumps(merged), r["uid"]))
    r["settings"] = merged


async def _new(r: dict, goal: str, data: dict, media: int) -> None:
    """'new <goal>': a workspace with that goal, on Remote control and the default; files sent with it go along."""
    ws, _ = await teams_api.new_workspace(r["uid"], goal, "auto", via="WhatsApp", setup=True)
    files = await _media(r, ws, data, media) if media else []
    if files:
        await teams_api.user_message(ws, await store.lead_ref(ws["id"]), "Read the attached files.", files, via="WhatsApp")
    # No setup steps on WhatsApp: the Leader proposes at once; tools, connectors and schedules can be added on the
    # page, and the team starts with "start team".
    await teams_api.propose(await store.workspace(ws["id"]), via="WhatsApp")
    await store.run("UPDATE team_workspaces SET remote=TRUE WHERE id=?", (ws["id"],))
    await store.run("UPDATE team_remote SET default_ws=? WHERE uid=?", (ws["id"], r["uid"]))
    await store.event(ws["id"], "remote", "started from WhatsApp, Remote control on", "you")
    ws = await store.workspace(ws["id"])
    await reply(r, f"Started a workspace: _{_var(goal, 200)}_\nIts Leader will propose a team here. Approve the cards,"
                   " then send *start team*. Messages now go to it.", ws)


async def rules_text(w: dict) -> str:
    tools = await teams_api.act_tools(w["id"])
    rules = await store.action_rules(w["id"])
    head = f"*{w['title']}* · outside actions\nDefault: {teams_api.RULE_WORDS[rules.get('*', 'ask')]}"
    if not tools:
        return head + "\nNo tool here acts outside the app yet (add one on the page: Overview → Manage tools)."
    lines = [f"{i}. {t['label']}{' (high risk)' if t['risk'] == 'high' else ''}: {teams_api.RULE_WORDS[t['rule']]}"
             + ("" if t["own"] else " (default)") for i, t in enumerate(tools, 1)]
    return head + "\n" + "\n".join(lines) + "\n\nSend *allow 2*, *ask 2* or *block 2*; *allow all* sets the default."


async def _rule(r: dict, w: dict, word: str, rest: str) -> bool:
    """'allow 2', 'block shop: create_refund', 'ask all'. False when the text names no tool (a message instead)."""
    tools = await teams_api.act_tools(w["id"])
    q = rest.lower()
    if q in ("all", "everything", "default"):
        tool = "*"
    elif q.isdigit():
        if not 1 <= int(q) <= len(tools):
            await reply(r, "No such tool. Send *rules* for the list.", w)
            return True
        tool = tools[int(q) - 1]["name"]
    else:
        found = next((t for t in tools if q in (t["name"].lower(), t["label"].lower())), None)
        if not found:
            return False
        tool = found["name"]
    text = await teams_api.set_rule(w, tool, word, via="WhatsApp")
    await reply(r, f"*{w['title']}*: {text}." + (" Tools with their own rule keep it." if tool == "*" else ""), w)
    return True


async def _use(r: dict, rest: str) -> bool:
    """'use 2' or 'use purchases': switch the default workspace. False when the text names no workspace and
    is not a number ("use the vendor sheet ..." is a message for the Leader)."""
    ws = await _remote_workspaces(r["uid"])
    q = rest.strip().lower()
    if q.isdigit():
        pick = ws[int(q) - 1] if 1 <= int(q) <= len(ws) else None
        if not pick:
            await reply(r, "No such workspace. Send *workspaces* for the list.")
            return True
    else:
        pick = next((w for w in ws if w["title"].lower() == q), None) or next(
            (w for w in ws if len(q) >= 3 and len(q.split()) <= 4 and q in w["title"].lower()), None)
        if not pick:
            return False
    if not pick["remote"]:
        await switch(pick, True)
        pick = await store.workspace(pick["id"])
    await store.run("UPDATE team_remote SET default_ws=? WHERE uid=?", (pick["id"], r["uid"]))
    await reply(r, f"Now on *{pick['title']}*. Messages go to its Leader.", pick)
    return True


async def _waiting(r: dict) -> None:
    cards = await store.rows("SELECT a.*, w.title AS ws_title FROM team_approvals a JOIN team_workspaces w ON"
                             " w.id=a.workspace_id WHERE w.uid=? AND w.remote AND w.deleted_at IS NULL AND"
                             " a.status='open' ORDER BY a.id LIMIT 15", (r["uid"],))
    if not cards:
        await reply(r, "Nothing is waiting for you.")
        return
    lines = []
    for a in cards:
        a["detail"] = json.loads(a["detail"] or "{}")
        risk = risk_of(a)
        how = {"question": "reply *answer {id} …*", "high": "*approve {id}* then *confirm*", "medium": "*approve {id}* then *confirm*",
               "low": "*approve {id}* / *reject {id}*"}[risk].format(id=a["id"])
        lines.append(f"• {a['id']} · {a['ws_title']} · {a['requested_by']}: {_var(a['summary'], 160)} ({how})")
    await reply(r, "*Waiting for you*\n" + "\n".join(lines))


async def status_text(w: dict) -> str:
    s = await store.one(
        "SELECT (SELECT COUNT(*) FROM team_tasks t WHERE t.workspace_id=w.id AND t.status<>'cancelled') AS tasks,"
        " (SELECT COUNT(*) FROM team_tasks t WHERE t.workspace_id=w.id AND t.status='done') AS done,"
        " (SELECT COUNT(*) FROM team_tasks t WHERE t.workspace_id=w.id AND t.status='blocked') AS blocked,"
        " (SELECT COUNT(*) FROM team_approvals a WHERE a.workspace_id=w.id AND a.status='open') AS waiting,"
        " (SELECT string_agg(m.name, ', ' ORDER BY r.id) FROM team_runs r JOIN team_members m ON m.id=r.member_id"
        "  WHERE r.workspace_id=w.id AND r.status='running') AS working,"
        " (SELECT COUNT(*) FROM team_runs r WHERE r.workspace_id=w.id AND r.status='queued') AS queued"
        " FROM team_workspaces w WHERE w.id=?", (w["id"],))
    phase = {"setup": " · being set up", "proposing": " · waiting to start (send *start team*)"}.get(w.get("phase"), "")
    lines = [f"*{w['title']}* · {store.STAGE_LABEL.get(w['stage'], w['stage'])}" + phase + (" · paused" if w["paused"] else ""),
             f"Tasks: {s['done']} of {s['tasks']} done" + (f", {s['blocked']} blocked" if s["blocked"] else ""),
             f"Working: {s['working']}" if s["working"] else "Working: nobody right now"
             + (f" ({s['queued']} queued)" if s["queued"] else "")]
    if s["waiting"]:
        lines.append(f"Waiting for you: {s['waiting']} (send *waiting*)")
    if w.get("summary"):
        lines.append(_var(w["summary"], 300))
    link = open_link(w["id"], w["uid"])
    return "\n".join(lines) + (f"\n{link}" if link else "")


async def _card_answer(r: dict, w: dict, word: str, rest: str, text: str, replied: dict | None):
    """(card, note, verdict) when the message answers a card; (None, '', None) when it is for the Leader."""
    m = re.fullmatch(r"(?is)(approve|reject|yes|no|answer)\s+(\d+)\b[\s:,.-]*(.*)", text)
    if m:
        a = await _open_card(r, int(m.group(2)))
        verb = m.group(1).lower()
        return a, m.group(3).strip(), "answer" if verb == "answer" else verb in YES
    if replied and replied.get("approval_id"):
        a = await _open_card(r, replied["approval_id"])
        if a["kind"] == "clarification":
            return a, text, "answer"
        if word in YES or word in NO:
            return a, rest, word in YES
        raise store.Refused("Reply *yes* or *no* to this card (a note may follow).")
    if word in YES or word in NO:
        cards = await store.rows("SELECT a.id FROM team_approvals a JOIN team_workspaces w ON w.id=a.workspace_id"
                                 " WHERE w.uid=? AND w.remote AND w.deleted_at IS NULL AND a.status='open'"
                                 " AND a.kind<>'clarification'", (r["uid"],))
        if len(cards) == 1:
            return await _open_card(r, cards[0]["id"]), rest, word in YES
        if len(cards) > 1:
            raise store.Refused("Several cards are waiting. Reply to the card's message, or send *approve 12*"
                                " (the card's number). Send *waiting* for the list.")
    return None, "", None


async def _open_card(r: dict, approval_id: int) -> dict:
    a = await store.one("SELECT a.*, w.uid AS owner, w.remote FROM team_approvals a JOIN team_workspaces w ON"
                        " w.id=a.workspace_id WHERE a.id=? AND w.deleted_at IS NULL", (approval_id,))
    if not a or a["owner"] != r["uid"]:
        raise store.Refused(f"There is no card {approval_id}. Send *waiting* for the list.")
    a["detail"] = json.loads(a["detail"] or "{}")
    if a["status"] != "open":
        when = datetime.fromtimestamp(a["decided"] or time.time(), timezone.utc).strftime("%d %b %H:%M UTC")
        raise store.Refused(f"Card {a['id']} was already answered ({a['decided_by'] or 'you'}, {when}).")
    return a


async def answer_card(r: dict, a: dict, verdict, note: str, text: str, confirmed: bool = False) -> None:
    w = await store.workspace(a["workspace_id"], r["uid"])
    risk = risk_of(a)
    link = open_link(w["id"], w["uid"])
    if risk == "question":
        if verdict != "answer" and not note:
            note = text
        answers = _answers(a, note or text)
        if answers is None:
            raise store.Refused("Give one answer per question, one per line (1. …, 2. …).")
        await _resume_card(r, w, a, answers=answers)
        await reply(r, f"Answered card {a['id']}. {a['requested_by']} continues.", w)
        return
    if verdict == "answer":
        raise store.Refused(f"Card {a['id']} needs *approve {a['id']}* or *reject {a['id']}*.")
    if not r["settings"]["approvals"]:
        raise store.Refused(f"Approvals from WhatsApp are off. Send *approvals on*, or answer card {a['id']} on the page:"
                            f" {link or 'open Agent Teams'}")
    if verdict and risk in ("medium", "high") and not confirmed:
        pending = {"approval": a["id"], "note": note, "until": time.time() + 600}
        await store.run("UPDATE team_remote SET pending=? WHERE uid=?", (json.dumps(pending), r["uid"]))
        effect = _effects(a)
        await reply(r, f"To be sure — allowing card {a['id']} lets {a['requested_by']}:\n{_steps_text(a)}"
                       + (f"\n\n⚠ {effect}" if effect else "")
                       + "\n\nSend *confirm* within 10 minutes to go ahead, or *no* to stop it.", w)
        return
    if a["kind"] == "approval":
        await _resume_card(r, w, a, approve=bool(verdict), note=note)
    else:
        await teams_api.decide_card(await auth.user(r["uid"]), w, a, approve=bool(verdict), note=note, via="WhatsApp")
    await store.event(w["id"], "remote", f"{'approved' if verdict else 'rejected'} card {a['id']} via WhatsApp", "you")
    await reply(r, f"{'Approved' if verdict else 'Rejected'}: {_var(a['summary'], 200)}", w)


def _answers(a: dict, text: str) -> dict | None:
    qs = _questions(a)
    if not qs:
        return None
    if len(qs) == 1:
        return {qs[0]["id"]: text.strip()} if text.strip() else None
    parts = [p.strip() for p in re.split(r"(?m)^\s*\d+[.)]\s*", text) if p.strip()]
    if len(parts) != len(qs):
        parts = [p.strip() for p in text.splitlines() if p.strip()]
    if len(parts) != len(qs):
        return None
    return {q["id"]: p for q, p in zip(qs, parts)}


async def _resume_card(r: dict, w: dict, a: dict, approve: bool | None = None, note: str = "",
                       answers: dict | None = None) -> None:
    """A member's own approval or question: its conversation resumes."""
    ctx = await auth.user(r["uid"])
    if not ctx:
        raise store.Refused("This account is turned off.")
    try:
        await teams_api.decide_card(ctx, w, a, approve=approve, note=note, answers=answers, via="WhatsApp")
    except HTTPException as e:
        raise store.Refused(str(e.detail))
    except store.Refused:
        raise
    except Exception as e:
        raise store.Refused(f"Card {a['id']} could not be answered: {e}")
    verdict = "answered" if answers else "approved" if approve else "rejected"
    line = await store.post(w["id"], "you", "note", f"You {verdict} via WhatsApp: {a['summary']}"
                            + (f" · {note}" if note and not answers else ""), {"approval": a["id"]})
    runs.publish_ws(w, "message", message=line)
    if not answers:
        return
    await store.event(w["id"], "remote", f"answered card {a['id']} via WhatsApp", "you")


async def _confirm(r: dict) -> None:
    p = r["pending"]
    if not p or p.get("until", 0) < time.time():
        await store.run("UPDATE team_remote SET pending=NULL WHERE uid=?", (r["uid"],))
        raise store.Refused("Nothing waits for *confirm*. Answer the card again.")
    await store.run("UPDATE team_remote SET pending=NULL WHERE uid=?", (r["uid"],))
    a = await _open_card(r, p["approval"])
    await answer_card(r, a, True, p.get("note", ""), "", confirmed=True)


async def _to_leader(r: dict, w: dict, text: str, data: dict, media: int) -> None:
    files = []
    if media:
        files = await _media(r, w, data, media)
    if not text and not files:
        return
    lead = await store.lead_ref(w["id"])
    body = text or "Read the attached files."
    await teams_api.user_message(w, lead, body, files, via="WhatsApp")
    running = await store.one("SELECT 1 AS x FROM team_runs WHERE member_id=? AND status IN ('running', 'waiting')",
                              (lead["id"],))
    note = ""
    if running:
        note = " The Leader is working; it reads this when its current run ends."
    elif w["paused"]:
        note = " The workspace is paused: send *resume* to let it start."
    await reply(r, f"Sent to the Leader of *{w['title']}*." + note, w)


async def _media(r: dict, w: dict, data: dict, count: int) -> list[dict]:
    if "save_file" not in HOOKS:
        raise store.Refused("Files cannot be received here.")
    s = settings_of()
    auth = (s["key"], s["secret"]) if s["key"] and s["secret"] else (s["sid"], s["token"])
    saved = []
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        for i in range(min(count, 5)):
            url, mime = data.get(f"MediaUrl{i}", ""), data.get(f"MediaContentType{i}", "") or "application/octet-stream"
            if not url.startswith("https://api.twilio.com/"):
                continue
            resp = await client.get(url, auth=auth)
            if resp.status_code >= 400:
                raise store.Refused("A file could not be fetched from WhatsApp. Send it again.")
            ext = {"image/jpeg": ".jpg", "text/plain": ".txt"}.get(mime) or mimetypes.guess_extension(mime) or ".bin"
            name = f"whatsapp-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{i + 1}{ext}"
            try:
                saved.append(await HOOKS["save_file"](r["uid"], name, resp.content, mime))
            except ValueError as e:
                raise store.Refused(f"That file cannot be read here: {e}")
    if saved:
        return await teams_api.HOOKS["files"](r["uid"], [f["id"] for f in saved])
    return []


async def _list_incoming(since: float) -> list[dict]:
    """Messages sent to the app's number since `since`, from Twilio's message log (newest first). Replaced in tests."""
    s = settings_of()
    auth = (s["key"], s["secret"]) if s["key"] and s["secret"] else (s["sid"], s["token"])
    day = datetime.fromtimestamp(since - 86400, timezone.utc).strftime("%Y-%m-%d")
    url = f"https://api.twilio.com/2010-04-01/Accounts/{s['sid']}/Messages.json"
    params = {"To": f"whatsapp:{s['from']}", "DateSent>": day, "PageSize": 50}
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(url, params=params, auth=auth)
    resp.raise_for_status()
    return resp.json().get("messages", [])


async def catch_up() -> int:
    """Twilio does not send an incoming message again when the app could not take it (a restart, the tunnel down):
    on start, messages of the last CATCH_UP seconds that never arrived are fetched from Twilio and handled as if
    they had. Older ones are left: an answer to a card or a "confirm" may no longer mean what it did."""
    since = time.time() - CATCH_UP
    found = 0
    for m in reversed(await _list_incoming(since)):
        sid, phone = m.get("sid", ""), _phone(m.get("from", ""))
        if m.get("direction") != "inbound" or not sid or not phone:
            continue
        try:
            at = parsedate_to_datetime(m.get("date_created") or "").timestamp()
        except (TypeError, ValueError):
            continue
        if at < since:
            continue
        form = {"MessageSid": sid, "From": m.get("from", ""), "To": m.get("to", ""), "Body": m.get("body") or "",
                "NumMedia": "0", "CaughtUp": "1"}
        row = await store.one("INSERT INTO team_remote_in (sid, phone, data, status, created) VALUES (?,?,?,?,?)"
                              " ON CONFLICT (sid) DO NOTHING RETURNING sid", (sid, phone, json.dumps(form), "new", at))
        found += bool(row)
    if found:
        log.info("WhatsApp: %s message(s) that arrived while the app was away are handled now", found)
        poke()
    return found


# ------------------------------------------------------------------------------------------- the worker

_wake = asyncio.Event()
_worker: asyncio.Task | None = None


def poke() -> None:
    _wake.set()


async def _claim_in(limit: int = 10) -> list[dict]:
    t = time.time()
    return await store.rows(
        "UPDATE team_remote_in SET status='working', lease_until=? WHERE sid IN (SELECT sid FROM team_remote_in WHERE"
        " status='new' OR (status='working' AND lease_until<?) ORDER BY created FOR UPDATE SKIP LOCKED LIMIT ?)"
        " RETURNING *", (t + 120, t, limit))


async def work_once() -> float | None:
    """One pass: incoming messages in order, then due outgoing ones. Returns when the next row is due."""
    for row in sorted(await _claim_in(), key=lambda x: x["created"]):
        try:
            await handle(row)
            await store.run("UPDATE team_remote_in SET status='done', lease_until=NULL WHERE sid=?", (row["sid"],))
        except Exception as e:
            log.exception("WhatsApp message %s failed", row["sid"])
            await store.run("UPDATE team_remote_in SET status='failed', error=?, lease_until=NULL WHERE sid=?",
                            (f"{type(e).__name__}: {e}"[:500], row["sid"]))
    for _ in range(50):  # one row at a time: a row being sent takes its workspace's other due notices with it
        claimed = await _claim_out(1)
        if not claimed:
            break
        row = claimed[0]
        try:
            await deliver(row)
        except Exception as e:
            log.exception("WhatsApp outbox row %s failed", row["id"])
            await _set_out(row["id"], status="failed", error=f"{type(e).__name__}: {e}"[:500], lease_until=None)
    nxt = await store.one("SELECT MIN(next_at) AS t FROM team_remote_out WHERE status='queued'")
    return nxt["t"] if nxt else None


async def worker() -> None:
    if configured():
        try:
            await catch_up()
        except Exception:
            log.exception("fetching missed WhatsApp messages failed")
    while True:
        due = None
        if configured():
            try:
                due = await work_once()
            except Exception:
                log.exception("the WhatsApp worker failed")
                due = time.time() + 10
        wait = 300.0 if due is None else max(0.5, min(300.0, due - time.time()))
        try:
            await asyncio.wait_for(_wake.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


def start_worker() -> asyncio.Task:
    global _worker
    _worker = asyncio.create_task(worker())
    return _worker


# ------------------------------------------------------------------------------------------- HTTP

class RemoteIn(BaseModel):
    default_ws: str | None = None
    settings: dict | None = None


def make_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    async def who(request: Request):
        return await auth.require(request)

    # ---- Twilio (no sign-in: the request's Twilio signature proves where it came from)

    async def _signed_form(request: Request) -> dict:
        # Twilio posts application/x-www-form-urlencoded; parsed here (python-multipart is not installed)
        form = dict(parse_qsl((await request.body()).decode("utf-8", "replace"), keep_blank_values=True))
        token = settings_of()["token"]
        sig = request.headers.get("x-twilio-signature", "")
        if not configured() or not any(signature_ok(u, form, sig, token) for u in _urls(request)):
            raise HTTPException(403, "Invalid signature")
        return form

    @r.post("/remote/whatsapp")
    async def incoming(request: Request):
        form = await _signed_form(request)
        sid, phone = form.get("MessageSid", ""), _phone(form.get("From", ""))
        if sid and phone:
            recent = await store.one("SELECT COUNT(*) AS n FROM team_remote_in WHERE phone=? AND created>?",
                                     (phone, time.time() - 60))
            status = "ignored" if recent["n"] >= IN_PER_MINUTE else "new"
            await store.run("INSERT INTO team_remote_in (sid, phone, data, status, created) VALUES (?,?,?,?,?)"
                            " ON CONFLICT (sid) DO NOTHING", (sid, phone, json.dumps(form), status, time.time()))
            poke()
        return Response('<?xml version="1.0" encoding="UTF-8"?><Response></Response>', media_type="application/xml")

    @r.post("/remote/whatsapp/status")
    async def delivery(request: Request):
        form = await _signed_form(request)
        sid, status = form.get("MessageSid", ""), form.get("MessageStatus", "")
        if sid and status:
            code = form.get("ErrorCode", "")
            row = await store.one("UPDATE team_remote_out SET status=?, error=COALESCE(?, error) WHERE sid=? AND status IN"
                                  " ('sent', 'queued', 'delivered') RETURNING *",
                                  ("sent" if status in ("queued", "accepted", "sending") else status,
                                   f"Twilio {code}" if code else None, sid))
            if row and code == "63016" and row["kind"] != "answer":
                # outside the 24-hour window after all: the window is closed; the notice goes again as a template
                await store.run("UPDATE team_remote SET last_in=NULL WHERE uid=?", (row["uid"],))
                await store.run("UPDATE team_remote_out SET status='queued', next_at=?, sid=NULL, template=NULL,"
                                " variables=NULL WHERE id=?", (time.time(), row["id"]))
                poke()
        return Response(status_code=204)

    # ---- the owner's Remote control menu

    @r.get("/teams/remote")
    async def view(request: Request):
        ctx = await who(request)
        uid = ctx.uid
        s = settings_of()
        rec = await remote_of(uid)
        out = {"configured": configured(), "number": s["from"], "public": bool(s["public"]),
               "linked": None}
        if rec:
            month = time.time() - 30 * 86400
            used = await store.one("SELECT COUNT(*) AS n FROM team_remote_out WHERE uid=? AND sent>?", (uid, month))
            recent = await store.rows("SELECT o.kind, o.status, o.error, o.created, o.sent, w.title FROM team_remote_out o"
                                      " LEFT JOIN team_workspaces w ON w.id=o.workspace_id WHERE o.uid=? AND"
                                      " o.status<>'merged' ORDER BY o.id DESC LIMIT 12", (uid,))
            out["linked"] = {"phone": masked(rec["phone"]), "since": rec["linked"], "default_ws": rec["default_ws"],
                             "settings": rec["settings"], "stopped": rec["stopped"],
                             "window_open": _window_open(rec), "last_in": rec["last_in"],
                             "sent_30d": used["n"], "recent": recent}
        return out

    @r.post("/teams/remote/link")
    async def link(request: Request):
        ctx = await who(request)
        if not configured():
            raise HTTPException(409, "Remote control is not set up on this server (Twilio settings).")
        uid = ctx.uid
        for _ in range(5):
            code = f"{secrets.randbelow(10**6):06d}"
            try:
                await store.run("INSERT INTO team_remote (uid, code, code_until) VALUES (?,?,?) ON CONFLICT (uid) DO"
                                " UPDATE SET code=EXCLUDED.code, code_until=EXCLUDED.code_until",
                                (uid, code, time.time() + CODE_TTL))
                break
            except Exception:
                continue
        else:
            raise HTTPException(503, "Try again.")
        number = settings_of()["from"]
        return {"code": code, "expires": time.time() + CODE_TTL, "number": number,
                "link": f"https://wa.me/{number.lstrip('+')}?text={quote('LINK ' + code)}"}

    @r.patch("/teams/remote")
    async def change(body: RemoteIn, request: Request):
        ctx = await who(request)
        rec = await remote_of(ctx.uid)
        if not rec:
            raise HTTPException(404, "No phone is linked.")
        if body.default_ws is not None:
            try:
                await store.workspace(body.default_ws, ctx.uid)
            except LookupError:
                raise HTTPException(404, "Workspace not found")
            await store.run("UPDATE team_remote SET default_ws=? WHERE uid=?", (body.default_ws, ctx.uid))
        if body.settings is not None:
            merged = _settings({**rec["settings"], **body.settings})
            await store.run("UPDATE team_remote SET settings=? WHERE uid=?", (json.dumps(merged), ctx.uid))
            if "stopped" in body.settings:
                await store.run("UPDATE team_remote SET stopped=? WHERE uid=?", (bool(body.settings["stopped"]), ctx.uid))
        return {"ok": True}

    @r.delete("/teams/remote")
    async def unlink(request: Request):
        ctx = await who(request)
        uid = ctx.uid
        rec = await remote_of(uid)
        await store.run("UPDATE team_remote SET phone=NULL, linked=NULL, pending=NULL, code=NULL WHERE uid=?", (uid,))
        await store.run("UPDATE team_workspaces SET remote=FALSE WHERE uid=?", (uid,))
        await store.run("UPDATE team_remote_out SET status='dropped' WHERE uid=? AND status IN ('queued', 'held')", (uid,))
        LINKED.pop(uid, None)
        if rec and configured() and _window_open(rec):
            await _send_direct(rec["phone"], "Unlinked from Agent Teams. Nothing more will be sent to this phone.")
        return {"ok": True}

    return r


async def switch(ws: dict, on: bool) -> None:
    """A workspace's Remote control switch (the Teams API's PATCH)."""
    if on:
        if not configured():
            raise HTTPException(409, "Remote control is not set up on this server (Twilio settings).")
        rec = await remote_of(ws["uid"])
        if not rec:
            raise HTTPException(409, "Link your WhatsApp first: Remote control.")
    await store.run("UPDATE team_workspaces SET remote=? WHERE id=?", (on, ws["id"]))
    await store.event(ws["id"], "remote", f"Remote control {'on' if on else 'off'}", "you")
    if on:
        rec = await remote_of(ws["uid"])
        if not rec["default_ws"]:
            await store.run("UPDATE team_remote SET default_ws=? WHERE uid=?", (ws["id"], ws["uid"]))
        if _window_open(rec) and not rec["stopped"]:
            await reply(rec, f"Remote control is on for *{ws['title']}*. Its cards and the Leader's replies come here.", ws)


runs.REMOTE.update(event=on_event, notice=notice)
