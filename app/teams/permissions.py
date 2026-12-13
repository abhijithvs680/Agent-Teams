"""What each member may do: tool groups chosen per member, enforced by the agent graph (never by the prompt).

A member's name or role text grants nothing; only its groups do. A subagent gets at most its parent's groups.
The groups and the tools in each are in app/tools/registry.py.
"""
from __future__ import annotations

from ..tools.registry import GROUP_HINT, GROUP_LABEL, GROUPS, LEAD_GROUPS, clean_groups  # noqa: F401

# Starting points for the Add member form and the Leader's proposals; any name and role is allowed.
ROLE_IDEAS = {
    "Research Analyst": ("Finds and checks facts, sources and examples on the web", ["read", "research", "report"]),
    "Data Analyst": ("Turns findings into structured records, figures and comparisons", ["read", "report"]),
    "Compliance Analyst": ("Checks practices against a law, standard or policy and records each gap",
                           ["read", "research", "report"]),
    "Risk Assessor": ("Scores risks by likelihood and impact and proposes mitigations", ["read", "report"]),
    "Report Writer": ("Writes the summaries and reports the user reads", ["read", "report"]),
    "Operations Agent": ("Carries out actions in connected tools, each one approved by you", ["read", "act"]),
    "Reviewer": ("Checks the team's results against the acceptance criteria", ["read", "research"]),
    "Coordinator": ("Splits large tasks among temporary helpers", ["read", "report", "subagents"]),
}


def can(groups: list[str], group: str) -> bool:
    return group in groups
