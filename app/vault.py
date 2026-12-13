"""Secrets stay out of prompts, tool results, logs and the page.

- `seal`/`unseal`: stored secrets (MCP server headers and environment, a Twilio token entered on the page) are
  encrypted with SECRET_KEY before they reach the database.
- `redact`: any known secret value that shows up in text an agent would read (a tool result, an error) is
  replaced by a marker. Known values are the configured keys and every secret unsealed in this process.
"""
from __future__ import annotations

import base64
import hashlib
import re

from cryptography.fernet import Fernet, InvalidToken

from . import settings

_known: set[str] = set()
MARK = "[secret removed]"


def _fernet() -> Fernet | None:
    key = settings.SECRET_KEY
    if not key:
        return None
    try:
        return Fernet(key.encode())
    except ValueError:  # any other text: derive a key from it
        return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def can_seal() -> bool:
    return _fernet() is not None


def seal(value: str) -> str:
    f = _fernet()
    if f is None:
        raise RuntimeError("Set SECRET_KEY in the environment to store secrets.")
    remember(value)
    return f.encrypt(value.encode()).decode()


def unseal(token: str) -> str:
    f = _fernet()
    if f is None or not token:
        return ""
    try:
        value = f.decrypt(token.encode()).decode()
    except InvalidToken:
        return ""
    remember(value)
    return value


def remember(value: str) -> None:
    if value and len(value) >= 8:
        _known.add(value)


for _v in (settings.GEMINI_API_KEY, settings.OPENAI_COMPAT_API_KEY, settings.TAVILY_API_KEY, settings.BRAVE_API_KEY,
           settings.TWILIO_AUTH_TOKEN, settings.SECRET_KEY):
    remember(_v)

# Shapes of common credentials, removed even when the value is not known here.
_SHAPES = re.compile(r"(?:sk-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{30,}|ghp_[A-Za-z0-9]{30,}|xox[abp]-[A-Za-z0-9-]{20,}"
                     r"|postgres(?:ql)?://[^\s:@/]+:[^\s@/]+@)")


def redact(text: str) -> str:
    if not text:
        return text
    for value in _known:
        if value in text:
            text = text.replace(value, MARK)
    return _SHAPES.sub(MARK, text)
