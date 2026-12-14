"""Tool packs: Python files in TOOL_PACKS_DIR that add tools, loaded at start.

A pack is one .py file (or a folder with __init__.py) that defines TOOLS: a list of LangChain tools, each with its
group in `metadata` (default "read"), for example

    from langchain_core.tools import tool

    @tool
    async def lookup_order(order_id: str) -> str:
        "Read one order from the shop system."
        ...

    lookup_order.metadata = {"group": "read"}            # read | research | report | act
    TOOLS = [lookup_order]

A tool in "act" (effects outside this app) waits for the user's approval on every call; add "risk": "high" to
also ask for confirmation. Packs are code that runs inside this app: only the deployment's administrator puts
them in the folder. Each workspace's owner turns a pack on for that workspace (its Tools dialog); they start off.
Tools that call a web API need no code: a workspace defines those as an API pack (api_packs.py).
"""
from __future__ import annotations

import importlib.util
import logging
import sys
import time

from langchain_core.tools import BaseTool

from .. import settings
from . import registry

log = logging.getLogger("agent_teams.packs")
DB = None
LOADED: dict[str, dict] = {}  # pack name -> {"tools": [names], "error": str | None}


async def create_tables(db) -> None:
    global DB
    DB = db
    # tool_packs held one switch for the whole app; a pack is now turned on per workspace (workspace_packs).
    await db.execute("CREATE TABLE IF NOT EXISTS tool_packs (name TEXT PRIMARY KEY, enabled BOOLEAN NOT NULL,"
                     " changed DOUBLE PRECISION NOT NULL)")
    await db.execute("CREATE TABLE IF NOT EXISTS workspace_packs (workspace_id TEXT NOT NULL, name TEXT NOT NULL,"
                     " changed DOUBLE PRECISION NOT NULL, PRIMARY KEY (workspace_id, name))")
    # A pack that was on for the whole app stays on in every workspace there was, once.
    await db.execute("INSERT INTO workspace_packs (workspace_id, name, changed) SELECT w.id, p.name, p.changed"
                     " FROM tool_packs p CROSS JOIN team_workspaces w WHERE p.enabled ON CONFLICT DO NOTHING")
    await db.execute("UPDATE tool_packs SET enabled=FALSE WHERE enabled")


def load() -> None:
    folder = settings.TOOL_PACKS_DIR
    if not folder.is_dir():
        return
    for path in sorted(folder.iterdir()):
        if path.name.startswith(("_", ".")) or not (path.suffix == ".py" or (path / "__init__.py").is_file()):
            continue
        name = path.stem
        file = path if path.suffix == ".py" else path / "__init__.py"
        try:
            spec = importlib.util.spec_from_file_location(f"tool_packs.{name}", file,
                                                          submodule_search_locations=[str(path)] if path.is_dir() else None)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            names = []
            for t in getattr(module, "TOOLS", []):
                if not isinstance(t, BaseTool):
                    raise TypeError(f"TOOLS holds {type(t).__name__}, not a tool")
                meta = t.metadata or {}
                registry.add(t, meta.get("group", "read"), risk=meta.get("risk", "normal"),
                             untrusted=bool(meta.get("untrusted", True)), source=f"pack:{name}",
                             label=meta.get("label", t.name))
                names.append(t.name)
            LOADED[name] = {"tools": names, "error": None}
            log.info("tool pack %s: %d tools", name, len(names))
        except Exception as e:  # noqa: BLE001 - one broken pack does not stop the app
            registry.remove_source(f"pack:{name}")
            LOADED[name] = {"tools": [], "error": f"{type(e).__name__}: {e}"[:500]}
            log.exception("tool pack %s failed to load", name)


async def enabled(workspace_id: str) -> set[str]:
    async with DB.execute("SELECT name FROM workspace_packs WHERE workspace_id=?", (workspace_id,)) as cur:
        return {r[0] for r in await cur.fetchall()}


async def set_enabled(workspace_id: str, name: str, on: bool) -> None:
    if name not in LOADED or LOADED[name]["error"]:
        raise ValueError(f"No tool pack named {name!r}.")
    if on:
        await DB.execute("INSERT INTO workspace_packs (workspace_id, name, changed) VALUES (?,?,?) ON CONFLICT DO NOTHING",
                         (workspace_id, name, time.time()))
    else:
        await DB.execute("DELETE FROM workspace_packs WHERE workspace_id=? AND name=?", (workspace_id, name))


async def listing(workspace_id: str) -> list[dict]:
    on = await enabled(workspace_id)
    return [{"name": n, "enabled": n in on, **info} for n, info in sorted(LOADED.items())]
