"""Model profiles (AGENT_PROFILES) and the chat models behind them.

A profile is a model, or a planner and a builder model: the planner answers a run's first call (where the plan
is made), the builder every later step. "openai:<model>" runs on the OpenAI-compatible provider
(OPENAI_COMPAT_BASE_URL / OPENAI_COMPAT_API_KEY); any other name runs on Gemini (GEMINI_API_KEY).
"""
from __future__ import annotations

import json

from .. import settings

OPENAI_PREFIX = "openai:"


def _load() -> dict[str, dict[str, str]]:
    raw = json.loads(settings.AGENT_PROFILES_RAW)
    if not isinstance(raw, dict) or not raw:
        raise RuntimeError("AGENT_PROFILES must be a JSON object of profile name to model")
    out = {}
    for name, value in raw.items():
        if isinstance(value, str):
            value = {"planner": value, "builder": value}
        if not isinstance(value, dict) or set(value) != {"planner", "builder"}:
            raise RuntimeError(f'AGENT_PROFILES["{name}"] must be a model name or {{"planner", "builder"}}')
        out[name] = value
    if not settings.OPENAI_COMPAT_BASE_URL:  # provider not configured: leave its profiles out instead of failing
        out = {n: p for n, p in out.items() if not any(m.startswith(OPENAI_PREFIX) for m in p.values())}
    if not settings.GEMINI_API_KEY:
        out = {n: p for n, p in out.items() if all(m.startswith(OPENAI_PREFIX) for m in p.values())}
    return out


PROFILES = _load()
DEFAULT_PROFILE = settings.DEFAULT_PROFILE_NAME if settings.DEFAULT_PROFILE_NAME in PROFILES else next(iter(PROFILES), "")
SMALL_PROFILE = settings.SMALL_PROFILE_NAME if settings.SMALL_PROFILE_NAME in PROFILES else DEFAULT_PROFILE


def label(name: str) -> str:
    """What the page shows for a profile: its model, or planner → builder."""
    p = {k: v.removeprefix(OPENAI_PREFIX) for k, v in PROFILES[name].items()}
    return p["builder"] if p["planner"] == p["builder"] else f'{p["planner"]} → {p["builder"]}'


def build_llm(model: str):
    if model.startswith(OPENAI_PREFIX):
        from langchain_openai import ChatOpenAI
        extra = {}
        if "stream_chunk_timeout" in ChatOpenAI.model_fields:
            # Local models can go quiet for minutes (a long prompt, or a large tool call some servers send only
            # once complete); langchain-openai would give up after 120 s without a chunk.
            extra["stream_chunk_timeout"] = None
        return ChatOpenAI(model=model.removeprefix(OPENAI_PREFIX), base_url=settings.OPENAI_COMPAT_BASE_URL,
                          api_key=settings.OPENAI_COMPAT_API_KEY or "none", temperature=0.2, max_retries=2,
                          stream_usage=True, **extra)
    from langchain_google_genai import ChatGoogleGenerativeAI
    return ChatGoogleGenerativeAI(model=model, google_api_key=settings.GEMINI_API_KEY, temperature=0.2, max_retries=2)


def small_model() -> str:
    return PROFILES[SMALL_PROFILE]["builder"]
