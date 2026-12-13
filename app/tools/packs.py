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
them in the folder, and the owner turns each one on in Settings (they start off).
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
    await db.execute("CREATE TABLE IF NOT EXISTS tool_packs (name TEXT PRIMARY KEY, enabled BOOLEAN NOT NULL,"
                     " changed DOUBLE PRECISION NOT NULL)")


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


_enabled: set[str] | None = None


async def enabled() -> set[str]:
    global _enabled
    if _enabled is None:
        async with DB.execute("SELECT name FROM tool_packs WHERE enabled") as cur:
            _enabled = {r[0] for r in await cur.fetchall()}
    return _enabled


async def set_enabled(name: str, on: bool) -> None:
    global _enabled
    if name not in LOADED:
        raise ValueError(f"No tool pack named {name!r}.")
    await DB.execute("INSERT INTO tool_packs (name, enabled, changed) VALUES (?,?,?) ON CONFLICT (name) DO UPDATE SET"
                     " enabled=EXCLUDED.enabled, changed=EXCLUDED.changed", (name, on, time.time()))
    _enabled = None


async def listing() -> list[dict]:
    on = await enabled()
    return [{"name": n, "enabled": n in on, **info} for n, info in sorted(LOADED.items())]
