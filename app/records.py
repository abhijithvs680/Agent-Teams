"""Records: structured results a team saves, in record sets that belong to a workspace.

A record set has a name and fields (name, type, required, description). The Leader proposes a set on a card
the user approves (or edits), or the user creates one on the page. Members with the "report" group add and
update rows; every row keeps who wrote it, from which run, and when, and every change is kept in the row's
history. Other systems read them through the REST API (/api/workspaces/{id}/records/...) and this app's MCP
server (mcp_server.py).

Field types: text, long_text, number, integer, boolean, date (YYYY-MM-DD), datetime (ISO 8601), url, email,
choice (one of `options`), tags (a list of strings), json.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from .teams import store
from .tools import registry

TYPES = ["text", "long_text", "number", "integer", "boolean", "date", "datetime", "url", "email", "choice", "tags", "json"]
MAX_FIELDS = 40
MAX_ROWS_PER_CALL = 50

TABLES = [
    """CREATE TABLE IF NOT EXISTS record_sets (
        id BIGSERIAL PRIMARY KEY, workspace_id TEXT NOT NULL, slug TEXT NOT NULL, name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '', fields TEXT NOT NULL, key_field TEXT, created_by TEXT NOT NULL,
        created DOUBLE PRECISION NOT NULL, updated DOUBLE PRECISION NOT NULL, archived_at DOUBLE PRECISION,
        UNIQUE (workspace_id, slug))""",
    """CREATE TABLE IF NOT EXISTS record_rows (
        id BIGSERIAL PRIMARY KEY, set_id BIGINT NOT NULL, data JSONB NOT NULL, version INTEGER NOT NULL DEFAULT 1,
        created_by TEXT NOT NULL, created_run BIGINT, created DOUBLE PRECISION NOT NULL,
        updated_by TEXT NOT NULL, updated_run BIGINT, updated DOUBLE PRECISION NOT NULL, deleted_at DOUBLE PRECISION)""",
    "CREATE INDEX IF NOT EXISTS record_rows_set ON record_rows (set_id, id)",
    """CREATE TABLE IF NOT EXISTS record_history (
        id BIGSERIAL PRIMARY KEY, row_id BIGINT NOT NULL, version INTEGER NOT NULL, data JSONB NOT NULL,
        by TEXT NOT NULL, run_id BIGINT, action TEXT NOT NULL, at DOUBLE PRECISION NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS record_history_row ON record_history (row_id, id)",
]


class Invalid(store.Refused):
    pass


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:50] or "records"


def clean_fields(fields: list[dict]) -> list[dict]:
    if not fields:
        raise Invalid("A record set needs at least one field.")
    if len(fields) > MAX_FIELDS:
        raise Invalid(f"At most {MAX_FIELDS} fields.")
    out, seen = [], set()
    for f in fields:
        name = slugify(str(f.get("name", "")))
        if name in seen:
            raise Invalid(f"The field {name!r} appears twice.")
        seen.add(name)
        kind = f.get("type", "text")
        if kind not in TYPES:
            raise Invalid(f"Unknown field type {kind!r}. Types: {', '.join(TYPES)}.")
        item = {"name": name, "type": kind, "required": bool(f.get("required")),
                "description": str(f.get("description", ""))[:300]}
        if kind == "choice":
            options = [str(o).strip()[:80] for o in (f.get("options") or []) if str(o).strip()]
            if not options:
                raise Invalid(f"The choice field {name!r} needs options.")
            item["options"] = options[:50]
        out.append(item)
    return out


def _value(field: dict, value):
    """One value checked and normalised for its field's type."""
    if value is None or value == "":
        return None
    kind, name = field["type"], field["name"]
    try:
        if kind in ("text", "long_text"):
            return str(value)[:2000 if kind == "text" else 50000]
        if kind == "number":
            return float(value)
        if kind == "integer":
            if isinstance(value, float) and not value.is_integer():
                raise ValueError
            return int(value)
        if kind == "boolean":
            if isinstance(value, bool):
                return value
            if str(value).lower() in ("true", "yes", "1"):
                return True
            if str(value).lower() in ("false", "no", "0"):
                return False
            raise ValueError
        if kind == "date":
            return date.fromisoformat(str(value)[:10]).isoformat()
        if kind == "datetime":
            return datetime.fromisoformat(str(value).replace("Z", "+00:00")).isoformat()
        if kind == "url":
            if not re.match(r"^https?://\S+$", str(value)):
                raise ValueError
            return str(value)[:2000]
        if kind == "email":
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", str(value)):
                raise ValueError
            return str(value)[:254]
        if kind == "choice":
            match = next((o for o in field["options"] if o.lower() == str(value).strip().lower()), None)
            if match is None:
                raise Invalid(f"{name}: {value!r} is not one of {', '.join(field['options'])}.")
            return match
        if kind == "tags":
            items = value if isinstance(value, list) else [v for v in str(value).split(",")]
            return [str(v).strip()[:80] for v in items if str(v).strip()][:50]
        if kind == "json":
            text = json.dumps(value)
            if len(text) > 50000:
                raise Invalid(f"{name}: the value is too large.")
            return value
    except Invalid:
        raise
    except (ValueError, TypeError):
        raise Invalid(f"{name}: {str(value)[:80]!r} is not a valid {kind}.")
    return value


def check_row(s: dict, data: dict, partial: bool = False) -> dict:
    fields = {f["name"]: f for f in s["fields"]}
    unknown = [k for k in data if k not in fields]
    if unknown:
        raise Invalid(f"Unknown fields {unknown}. Fields: {', '.join(fields)}.")
    out = {k: _value(fields[k], v) for k, v in data.items()}
    if not partial:
        missing = [f["name"] for f in s["fields"] if f["required"] and out.get(f["name"]) in (None, [], "")]
        if missing:
            raise Invalid(f"Required fields missing: {', '.join(missing)}.")
    return out


# ------------------------------------------------------------------------------------------- store

def _set(row: dict | None) -> dict | None:
    if row:
        row["fields"] = json.loads(row["fields"]) if isinstance(row["fields"], str) else row["fields"]
    return row


async def sets(workspace_id: str) -> list[dict]:
    found = await store.rows(
        "SELECT s.*, (SELECT COUNT(*) FROM record_rows r WHERE r.set_id=s.id AND r.deleted_at IS NULL) AS rows"
        " FROM record_sets s WHERE s.workspace_id=? AND s.archived_at IS NULL ORDER BY s.id", (workspace_id,))
    return [_set(s) for s in found]


async def get_set(workspace_id: str, name: str) -> dict:
    s = await store.one("SELECT * FROM record_sets WHERE workspace_id=? AND (slug=? OR lower(name)=lower(?))"
                        " AND archived_at IS NULL", (workspace_id, slugify(name), name.strip()))
    if not s:
        names = ", ".join(x["slug"] for x in await sets(workspace_id)) or "none yet"
        raise Invalid(f"No record set {name!r}. Record sets: {names}.")
    return _set(s)


async def create_set(workspace_id: str, name: str, fields: list[dict], by: str, description: str = "",
                     key_field: str | None = None) -> dict:
    name = name.strip()[:80]
    if not name:
        raise Invalid("Name the record set.")
    fields = clean_fields(fields)
    if key_field and slugify(key_field) not in {f["name"] for f in fields}:
        raise Invalid(f"The key field {key_field!r} is not one of the fields.")
    t = store.now()
    s = await store.one("INSERT INTO record_sets (workspace_id, slug, name, description, fields, key_field, created_by,"
                        " created, updated) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING *",
                        (workspace_id, slugify(name), name, description[:1000], json.dumps(fields),
                         slugify(key_field) if key_field else None, by, t, t))
    if not s:
        raise Invalid(f"There is already a record set named {name!r}.")
    return _set(s)


async def update_set(s: dict, *, add_fields: list[dict] | None = None, description: str | None = None) -> dict:
    fields = s["fields"]
    if add_fields:
        fields = clean_fields(fields + add_fields)
    await store.run("UPDATE record_sets SET fields=?, description=COALESCE(?, description), updated=? WHERE id=?",
                    (json.dumps(fields), description, store.now(), s["id"]))
    return {**s, "fields": fields}


def _row(r: dict) -> dict:
    data = r["data"] if isinstance(r["data"], dict) else json.loads(r["data"])
    return {"id": r["id"], **data, "_meta": {"version": r["version"], "created_by": r["created_by"],
                                              "created_run": r["created_run"], "created": r["created"],
                                              "updated_by": r["updated_by"], "updated_run": r["updated_run"],
                                              "updated": r["updated"]}}


async def add_rows(s: dict, rows: list[dict], by: str, run_id: int | None = None) -> list[dict]:
    if not rows:
        raise Invalid("Give at least one row.")
    if len(rows) > MAX_ROWS_PER_CALL:
        raise Invalid(f"At most {MAX_ROWS_PER_CALL} rows per call.")
    checked = [check_row(s, r) for r in rows]
    out = []
    for data in checked:
        if s.get("key_field") and data.get(s["key_field"]) is not None:
            hit = await store.one("SELECT * FROM record_rows WHERE set_id=? AND deleted_at IS NULL AND data->>?=?",
                                  (s["id"], s["key_field"], str(data[s["key_field"]])))
            if hit:  # the key field names the row: an add of the same key updates it
                out.append(await update_row(s, hit["id"], data, by, run_id))
                continue
        t = store.now()
        r = await store.one("INSERT INTO record_rows (set_id, data, created_by, created_run, created, updated_by,"
                            " updated_run, updated) VALUES (?,?::jsonb,?,?,?,?,?,?) RETURNING *",
                            (s["id"], json.dumps(data), by, run_id, t, by, run_id, t))
        await store.run("INSERT INTO record_history (row_id, version, data, by, run_id, action, at) VALUES"
                        " (?,1,?::jsonb,?,?,'add',?)", (r["id"], json.dumps(data), by, run_id, t))
        out.append(_row(r))
    await store.run("UPDATE record_sets SET updated=? WHERE id=?", (store.now(), s["id"]))
    return out


async def update_row(s: dict, row_id: int, values: dict, by: str, run_id: int | None = None) -> dict:
    current = await store.one("SELECT * FROM record_rows WHERE id=? AND set_id=? AND deleted_at IS NULL", (row_id, s["id"]))
    if not current:
        raise Invalid(f"No row #{row_id} in {s['slug']}.")
    data = {**(current["data"] if isinstance(current["data"], dict) else json.loads(current["data"])),
            **check_row(s, values, partial=True)}
    check_row(s, {k: v for k, v in data.items() if k in {f["name"] for f in s["fields"]}})  # still complete
    t = store.now()
    r = await store.one("UPDATE record_rows SET data=?::jsonb, version=version+1, updated_by=?, updated_run=?, updated=?"
                        " WHERE id=? RETURNING *", (json.dumps(data), by, run_id, t, row_id))
    await store.run("INSERT INTO record_history (row_id, version, data, by, run_id, action, at) VALUES"
                    " (?,?,?::jsonb,?,?,'update',?)", (row_id, r["version"], json.dumps(data), by, run_id, t))
    return _row(r)


async def delete_row(s: dict, row_id: int, by: str) -> None:
    r = await store.one("UPDATE record_rows SET deleted_at=?, updated_by=? WHERE id=? AND set_id=? AND deleted_at IS NULL"
                        " RETURNING *", (store.now(), by, row_id, s["id"]))
    if not r:
        raise Invalid(f"No row #{row_id}.")
    await store.run("INSERT INTO record_history (row_id, version, data, by, action, at) VALUES (?,?,?::jsonb,?,'delete',?)",
                    (row_id, r["version"], json.dumps(r["data"] if isinstance(r["data"], dict) else json.loads(r["data"])),
                     by, store.now()))


async def query(s: dict, where: dict | None = None, search: str = "", limit: int = 50, offset: int = 0,
                order: str = "id") -> dict:
    """Rows matching every field=value in `where` (exact, case-insensitive for text) and `search` (any text)."""
    sql, params = "SELECT * FROM record_rows WHERE set_id=? AND deleted_at IS NULL", [s["id"]]
    names = {f["name"] for f in s["fields"]}
    for k, v in (where or {}).items():
        if k == "id":
            sql += " AND id=?"
            params.append(int(v))
            continue
        if k not in names:
            raise Invalid(f"Unknown field {k!r} in where. Fields: {', '.join(sorted(names))}.")
        sql += " AND lower(data->>?)=lower(?)"
        params += [k, str(v).lower() if not isinstance(v, bool) else str(v).lower()]
    if search.strip():
        sql += " AND data::text ILIKE ?"
        params.append("%" + search.strip().replace("%", "").replace("_", "\\_")[:200] + "%")
    count = await store.one(sql.replace("SELECT *", "SELECT COUNT(*) AS n", 1), tuple(params))
    desc = order.startswith("-")
    key = order.lstrip("-")
    if key in ("id", "updated", "created"):
        sql += f" ORDER BY {key} {'DESC' if desc else 'ASC'}"
    elif key in names:
        sql += f" ORDER BY data->>? {'DESC' if desc else 'ASC'}, id"
        params.append(key)
    else:
        sql += " ORDER BY id"
    sql += " LIMIT ? OFFSET ?"
    params += [max(1, min(int(limit), 500)), max(0, int(offset))]
    return {"set": s["slug"], "total": count["n"], "rows": [_row(r) for r in await store.rows(sql, tuple(params))]}


async def history(row_id: int) -> list[dict]:
    return await store.rows("SELECT version, data, by, run_id, action, at FROM record_history WHERE row_id=? ORDER BY id",
                            (row_id,))


# ------------------------------------------------------------------------------------------- agent tools

async def _ctx(config: RunnableConfig):
    team = (config.get("configurable") or {}).get("team")
    if not team:
        raise store.Refused("This tool works only inside a team workspace.")
    return team, team["ws"]


def _describe(s: dict) -> dict:
    return {"set": s["slug"], "name": s["name"], "description": s["description"], "key_field": s.get("key_field"),
            "rows": s.get("rows"), "fields": s["fields"]}


@tool
async def records_list(config: RunnableConfig) -> str:
    """The workspace's record sets: their fields (name, type, required) and how many rows each has."""
    _, ws = await _ctx(config)
    return json.dumps([_describe(s) for s in await sets(ws)], ensure_ascii=False)


@tool
async def records_query(record_set: str, config: RunnableConfig, where: dict | None = None, search: str = "",
                        limit: int = 30, offset: int = 0, order: str = "id") -> str:
    """Read rows of a record set. `where` matches fields exactly ({"status": "open"}), `search` finds text
    anywhere in a row, `order` is a field name ("-" before it for descending). Each row has its id and who wrote it."""
    _, ws = await _ctx(config)
    s = await get_set(ws, record_set)
    return json.dumps(await query(s, where, search, min(int(limit), 100), offset, order), ensure_ascii=False,
                      default=str)[:40000]


@tool
async def records_add(record_set: str, rows: list[dict], config: RunnableConfig) -> str:
    """Add rows to a record set (up to 50 per call). Each row is an object of field name to value, checked against
    the set's fields. If the set has a key field, a row with an existing key updates that row instead."""
    team, ws = await _ctx(config)
    s = await get_set(ws, record_set)
    added = await add_rows(s, rows, team["member"], team["run_id"])
    from .teams import runs
    runs.publish_ws(await store.workspace(ws), "records", set=s["slug"])
    return json.dumps({"saved": [r["id"] for r in added], "set": s["slug"]})


@tool
async def records_update(record_set: str, row_id: int, values: dict, config: RunnableConfig) -> str:
    """Change fields of one row (only the fields given change). The row's earlier versions are kept."""
    team, ws = await _ctx(config)
    s = await get_set(ws, record_set)
    r = await update_row(s, row_id, values, team["member"], team["run_id"])
    from .teams import runs
    runs.publish_ws(await store.workspace(ws), "records", set=s["slug"])
    return json.dumps({"updated": r["id"], "version": r["_meta"]["version"]})


class FieldIn(BaseModel):
    name: str
    type: str = Field(default="text", description="text, long_text, number, integer, boolean, date, datetime, url, "
                                                  "email, choice, tags or json")
    required: bool = False
    description: str = ""
    options: list[str] = Field(default_factory=list, description="For a choice field: the allowed values")


@tool
async def records_propose_set(name: str, fields: list[FieldIn], reason: str, config: RunnableConfig,
                              description: str = "", key_field: str = "") -> str:
    """Propose a new record set for the team's structured results (for example findings, vendors, risks), on a
    card the user approves or edits. key_field (optional) names the field that identifies a row: adding a row with
    an existing key updates it. You are told the outcome."""
    team, ws_id = await _ctx(config)
    plan = {"name": name.strip()[:80], "description": description[:1000], "key_field": key_field or None,
            "fields": clean_fields([f.model_dump() if hasattr(f, "model_dump") else dict(f) for f in fields]),
            "reason": reason[:1000]}
    ws = await store.workspace(ws_id)
    m = await store.member(team["member_id"])
    card = await store.open_approval(ws_id, "records", m["name"], f"Record set: {plan['name']} ({len(plan['fields'])} fields)",
                                     plan, member_id=m["id"])
    from .teams import runs
    runs.publish_ws(ws, "message", message=card.pop("message"))
    runs.publish_ws(ws, "needs_you", approval=card, member=m["name"])
    return "The record set is on a card for the user. Continue other work; you are told when they answer."


registry.add(records_list, "read", label="List record sets")
registry.add(records_query, "read", label="Read records")
registry.add(records_add, "report", label="Add records")
registry.add(records_update, "report", label="Update a record")
registry.add(records_propose_set, "coordinate", label="Propose a record set")


# ------------------------------------------------------------------------------------------- REST

class SetIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=1000)
    fields: list[dict]
    key_field: str | None = None


class RowsIn(BaseModel):
    rows: list[dict] = Field(min_length=1, max_length=MAX_ROWS_PER_CALL)


def make_router(mine) -> APIRouter:
    """`mine(request, workspace_id)` -> (identity, workspace) or 404."""
    r = APIRouter(prefix="/api/workspaces/{workspace_id}/records")

    def bad(e: Exception) -> HTTPException:
        return HTTPException(400, str(e))

    @r.get("")
    async def list_sets(workspace_id: str, request: Request):
        await mine(request, workspace_id)
        return await sets(workspace_id)

    @r.post("", status_code=201)
    async def new_set(workspace_id: str, body: SetIn, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            s = await create_set(workspace_id, body.name, body.fields, "you", body.description, body.key_field)
        except store.Refused as e:
            raise bad(e)
        from .teams import runs
        await store.event(workspace_id, "records", f"created record set {s['name']}", "you")
        await runs.notify_lead(ws, f"The user created the record set {s['slug']} with fields "
                                   f"{', '.join(f['name'] + ' (' + f['type'] + ')' for f in s['fields'])}. Use it.")
        runs.publish_ws(ws, "records", set=s["slug"])
        return s

    @r.patch("/{record_set}")
    async def edit_set(workspace_id: str, record_set: str, body: dict, request: Request):
        _, ws = await mine(request, workspace_id)
        try:
            s = await get_set(workspace_id, record_set)
            if body.get("archive"):
                await store.run("UPDATE record_sets SET archived_at=? WHERE id=?", (store.now(), s["id"]))
            else:
                s = await update_set(s, add_fields=body.get("add_fields"), description=body.get("description"))
        except store.Refused as e:
            raise bad(e)
        from .teams import runs
        runs.publish_ws(ws, "records", set=s["slug"])
        return {"ok": True}

    @r.get("/{record_set}/rows")
    async def rows(workspace_id: str, record_set: str, request: Request, search: str = "", limit: int = 50,
                   offset: int = 0, order: str = "id", where: str = ""):
        await mine(request, workspace_id)
        try:
            s = await get_set(workspace_id, record_set)
            return {**await query(s, json.loads(where) if where else None, search, limit, offset, order),
                    "fields": s["fields"]}
        except (store.Refused, ValueError) as e:
            raise bad(e)

    @r.post("/{record_set}/rows", status_code=201)
    async def add(workspace_id: str, record_set: str, body: RowsIn, request: Request):
        who, ws = await mine(request, workspace_id)
        try:
            s = await get_set(workspace_id, record_set)
            added = await add_rows(s, body.rows, who.name)
        except store.Refused as e:
            raise bad(e)
        from .teams import runs
        runs.publish_ws(ws, "records", set=s["slug"])
        return added

    @r.patch("/{record_set}/rows/{row_id}")
    async def edit(workspace_id: str, record_set: str, row_id: int, body: dict, request: Request):
        who, ws = await mine(request, workspace_id)
        try:
            s = await get_set(workspace_id, record_set)
            row = await update_row(s, row_id, body, who.name)
        except store.Refused as e:
            raise bad(e)
        from .teams import runs
        runs.publish_ws(ws, "records", set=s["slug"])
        return row

    @r.delete("/{record_set}/rows/{row_id}")
    async def remove(workspace_id: str, record_set: str, row_id: int, request: Request):
        who, ws = await mine(request, workspace_id)
        try:
            await delete_row(await get_set(workspace_id, record_set), row_id, who.name)
        except store.Refused as e:
            raise bad(e)
        from .teams import runs
        runs.publish_ws(ws, "records", set=record_set)
        return {"ok": True}

    @r.get("/{record_set}/rows/{row_id}/history")
    async def row_history(workspace_id: str, record_set: str, row_id: int, request: Request):
        await mine(request, workspace_id)
        s = await get_set(workspace_id, record_set)
        if not await store.one("SELECT 1 AS x FROM record_rows WHERE id=? AND set_id=?", (row_id, s["id"])):
            raise HTTPException(404, "Row not found")
        return await history(row_id)

    @r.get("/{record_set}/export.csv")
    async def export(workspace_id: str, record_set: str, request: Request):
        await mine(request, workspace_id)
        s = await get_set(workspace_id, record_set)
        data = await query(s, limit=500)
        rows, offset = data["rows"], 500
        while offset < data["total"]:
            rows += (await query(s, limit=500, offset=offset))["rows"]
            offset += 500
        buf = io.StringIO()
        names = [f["name"] for f in s["fields"]]
        w = csv.writer(buf)
        w.writerow(["id", *names, "created_by", "updated_by", "updated"])
        for row in rows:
            w.writerow([row["id"], *[_csv(row.get(n)) for n in names], row["_meta"]["created_by"],
                        row["_meta"]["updated_by"], datetime.fromtimestamp(row["_meta"]["updated"]).isoformat()])
        return Response(buf.getvalue(), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{s["slug"]}.csv"'})

    return r


def _csv(v):
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@") else v  # no formulas when opened in a spreadsheet
