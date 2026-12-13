"""Every tool an agent can be given, with what it is allowed to do.

Each tool belongs to one group:
- read      reads inside the app (the board, artifacts, records) or reads an outside source (an MCP read tool)
- research  the public web: search, fetch a page, browse
- report    writes inside this app: artifacts and records (asks first only in a "manual" workspace)
- act       effects outside this app: MCP tools not marked read-only, tool pack actions. Always asks first;
            risk "high" also asks the user to confirm on the page and on WhatsApp
- subagents start temporary helpers
and the Leader's own "coordinate" tools, plus a few every member has ("always").

Sources: built-in tools (registered at import), team tools, tool packs (tool_packs/ folder, loaded at start) and
MCP servers (per workspace, listed from the server: see mcp_client.py).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from langchain_core.tools import BaseTool

GROUPS = ["read", "research", "report", "act", "subagents"]
GROUP_LABEL = {"read": "Read", "research": "Research the web", "report": "Write records and artifacts",
               "act": "Act on connected tools (asks you first)", "subagents": "Start subagents",
               "coordinate": "Coordinate (Leader)", "always": "Every member"}
GROUP_HINT = {
    "read": "Read the board, artifacts, records and read-only connected tools",
    "research": "Search the web and read public pages",
    "report": "Save artifacts and add or update records",
    "act": "Use connected tools that change things outside this app; each follows the workspace's rule: ask you, run, or never",
    "subagents": "Split a task among temporary helpers",
}
LEAD_GROUPS = ["read", "research", "report"]


@dataclass
class Entry:
    tool: BaseTool
    group: str  # one of GROUPS, "coordinate" or "always"
    risk: str = "normal"  # "high": the user confirms before approving
    untrusted: bool = False  # results are outside content (labelled for the model)
    source: str = "builtin"  # "builtin", "team", "pack:<name>", "mcp:<server id>"
    label: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.tool.name

    def as_meta(self) -> dict:
        return {"group": self.group, "risk": self.risk, "untrusted": self.untrusted, "source": self.source,
                "label": self.label or self.tool.name}


STATIC: dict[str, Entry] = {}


def add(tool: BaseTool, group: str, **kw) -> BaseTool:
    if group not in (*GROUPS, "coordinate", "always"):
        raise ValueError(f"unknown tool group {group!r}")
    if tool.name in STATIC and STATIC[tool.name].source != kw.get("source", "builtin"):
        raise ValueError(f"two tools are named {tool.name!r}")
    STATIC[tool.name] = Entry(tool, group, **kw)
    return tool


def remove_source(source: str) -> None:
    for name in [n for n, e in STATIC.items() if e.source == source]:
        STATIC.pop(name)


def clean_groups(groups, parent: list[str] | None = None) -> list[str]:
    allowed = set(parent) if parent is not None else set(GROUPS)
    return [g for g in GROUPS if g in set(groups or []) and g in allowed] or ["read"]


def entries_for(groups: list[str], lead: bool, extra: list[Entry] = ()) -> list[Entry]:
    """The tools a member with these groups gets: static tools of its groups and the always set, the Leader's
    coordinate tools, and the workspace's connected tools (`extra`) of its groups."""
    wanted = set(groups) | {"always"} | ({"coordinate"} if lead else set())
    out = {e.name: e for e in STATIC.values() if e.group in wanted}
    for e in extra:
        if e.group in wanted:
            out[e.name] = e
    return list(out.values())


def catalog(entries: list[Entry] | None = None) -> list[dict]:
    """What the settings screen lists: the given entries, or every built-in one."""
    return [{"name": e.name, "group": e.group, "risk": e.risk, "source": e.source, "label": e.label or e.name,
             "description": (e.tool.description or "").split("\n")[0][:300]}
            for e in (STATIC.values() if entries is None else entries)]
