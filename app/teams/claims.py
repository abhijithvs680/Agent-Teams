"""Claims: before a member changes an object other members may change too (a record row, an artifact by key), it
claims the object for HOLD seconds (renewed by each write, released when its run ends). A change to an object
another member holds is refused with the holder's name, so two members never overwrite each other's work."""
from __future__ import annotations

import json

from . import store

HOLD = 15 * 60


def object_keys(workspace_id: str, name: str, args) -> list[str]:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return []
    if not isinstance(args, dict):
        return []
    if name == "records_update" and args.get("record_set") and args.get("row_id") is not None:
        return [f"{workspace_id}:row:{str(args['record_set']).strip().lower()}:{args['row_id']}"]
    if name == "team_write_artifact" and args.get("key"):
        return [f"{workspace_id}:artifact:{str(args['key']).strip().lower()}"]
    return []


async def guard(team: dict, calls: list[dict]) -> dict[str, str]:
    """Claim what the calls change; returns the refused calls' ids with the reason."""
    refused: dict[str, str] = {}
    for tc in calls:
        for key in object_keys(team["ws"], tc["name"], tc["args"]):
            got = await store.one(
                "INSERT INTO team_claims (object_key, workspace_id, member_id, member, until) VALUES (?,?,?,?,?)"
                " ON CONFLICT (object_key) DO UPDATE SET workspace_id=EXCLUDED.workspace_id, member_id=EXCLUDED.member_id,"
                " member=EXCLUDED.member, until=EXCLUDED.until WHERE team_claims.until < ? OR"
                " team_claims.member_id=EXCLUDED.member_id RETURNING member_id",
                (key, team["ws"], team["member_id"], team["member"], store.now() + HOLD, store.now()))
            if not got:
                holder = await store.one("SELECT member FROM team_claims WHERE object_key=?", (key,))
                refused[tc["id"]] = (f"ERROR: Not run. {holder['member'] if holder else 'Another member'} is changing "
                                     f"this {key.split(':')[1]} right now. Message them or the Leader, or work on "
                                     "something else and try later.")
                break
    return refused
