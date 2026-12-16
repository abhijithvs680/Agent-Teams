"""Settings, read once from the environment (see .env.example).

Secrets can also come from files: every NAME below that holds a secret is read from NAME_FILE when NAME is unset,
so Docker secrets and mounted files work. Secret values are never logged or shown to agents (secrets.py).
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def env(name: str, default: str = "") -> str:
    value = os.environ.get(name, "")
    if not value and (path := os.environ.get(name + "_FILE", "")) and Path(path).is_file():
        value = Path(path).read_text(encoding="utf-8").strip()
    return value.strip() if value else default


def flag(name: str, default: bool) -> bool:
    value = env(name)
    return default if not value else value.lower() in ("1", "true", "yes", "on")


def number(name: str, default: float) -> float:
    value = env(name)
    return float(value) if value else default


APP_NAME = env("APP_NAME", "Agent Teams")
# Where the page is reached from outside (links in WhatsApp messages, the Twilio webhook's signature check).
PUBLIC_URL = env("PUBLIC_URL").rstrip("/")
DATA_DIR = Path(env("DATA_DIR", "/data"))
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# Sign-in
COOKIE_NAME = "at_session"
COOKIE_SECURE = flag("COOKIE_SECURE", True)  # set false only for plain-http local use
SESSION_DAYS = int(number("SESSION_DAYS", 30))
SIGNUP_OPEN = flag("SIGNUP_OPEN", False)  # after the first (owner) account, only the owner adds people
# With sign-up open, only addresses at these domains (or their subdomains) may register; empty means any address
SIGNUP_DOMAINS = [d.strip().lower().lstrip("@.") for d in env("SIGNUP_DOMAINS").split(",") if d.strip().lstrip("@.")]

# Encryption of stored secrets (MCP server headers and env, the Twilio token): a Fernet key, or any long random
# text (it is turned into one). Without it those secrets cannot be stored, and the settings screen says so.
SECRET_KEY = env("SECRET_KEY")

# Models: AGENT_PROFILES maps a profile name to a model, or to {"planner": model, "builder": model} (the planner
# answers a run's first call, the builder every later one). "openai:<model>" runs on the OpenAI-compatible
# provider, anything else on Gemini. Example: {"salient": "openai:salient-2.0", "gemini": "gemini-2.5-flash"}
GEMINI_API_KEY = env("GEMINI_API_KEY")
OPENAI_COMPAT_BASE_URL = env("OPENAI_COMPAT_BASE_URL")
OPENAI_COMPAT_API_KEY = env("OPENAI_COMPAT_API_KEY")
# Salient 2.0 (on the OpenAI-compatible provider) is the default for everything; Gemini is used only when the
# OpenAI-compatible provider is not set up.
AGENT_PROFILES_RAW = env("AGENT_PROFILES", '{"salient": "openai:salient-2.0", "gemini": "gemini-2.5-flash"}')
DEFAULT_PROFILE_NAME = env("DEFAULT_PROFILE", "salient")
SMALL_PROFILE_NAME = env("SMALL_PROFILE", "")  # subagents and workspace titles; empty: the default profile
AGENT_BUDGET = json.loads(env("AGENT_BUDGET") or "null")  # {"steps": 60, "tokens": 900000} per run, or unset

# Teams
TEAM_RUNS_PER_PROCESS = int(number("TEAM_RUNS_PER_PROCESS", 24))
TEAM_STEPS = int(number("TEAM_STEPS", 40))  # model calls in one member run before it must report
TEAM_LEAD_STEPS = int(number("TEAM_LEAD_STEPS", 25))

# Research tools. Web search uses the first provider configured: Tavily, Brave, a SearXNG instance, or else
# DuckDuckGo's HTML results (no key; best effort). BROWSER_ENABLED turns on browse_web_page (needs Playwright and
# Chromium in the image: build with --build-arg WITH_BROWSER=1).
TAVILY_API_KEY = env("TAVILY_API_KEY")
BRAVE_API_KEY = env("BRAVE_API_KEY")
SEARXNG_URL = env("SEARXNG_URL").rstrip("/")
BROWSER_ENABLED = flag("BROWSER_ENABLED", False)
FETCH_MAX_BYTES = int(number("FETCH_MAX_BYTES", 5_000_000))
# Private and local addresses are refused by fetch and browse (SSRF guard) unless listed here (host names).
FETCH_ALLOW_HOSTS = {h.strip().lower() for h in env("FETCH_ALLOW_HOSTS").split(",") if h.strip()}

# Tool packs: Python files in this folder add tools at start (see tool_packs/README.md).
TOOL_PACKS_DIR = Path(env("TOOL_PACKS_DIR", str(Path(__file__).resolve().parent.parent / "tool_packs")))
# MCP servers started as local commands (stdio) run inside this container: only the owner can add them, and
# only when this is on.
MCP_STDIO_ENABLED = flag("MCP_STDIO_ENABLED", False)

# Remote control (WhatsApp through Twilio): see app/teams/remote.py.
TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN")
TWILIO_WHATSAPP_FROM = env("TWILIO_WHATSAPP_FROM")  # "whatsapp:+14155238886"

# Retention: deleted workspaces can be restored for this long, then they are removed for good.
GRACE = int(number("DELETE_GRACE_DAYS", 7)) * 86400
LOGIN_ATTEMPTS = int(number("LOGIN_ATTEMPTS", 8))  # per address and per account, in 15 minutes
