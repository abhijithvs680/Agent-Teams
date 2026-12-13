"""Keep saved conversations small: big content is stored once and referenced from the messages.

LangGraph saves a conversation's whole message list with every checkpoint, so anything large inside a
message is written again and again. Two kinds of content are kept out of the messages:

- attached images: the message holds `at-ref:attachment/<id>`; the image is the resized JPEG in the
  attachments record (`content`);
- tool results over INLINE_LIMIT characters: the message holds the first EXCERPT characters and
  `additional_kwargs[FULL]` names a row in `tool_results` with the whole text.

`for_model` puts the real content back into the model-only message list; `full_texts` loads a
conversation's tool results for the history view.
"""
from __future__ import annotations

import logging
import re
import uuid
from collections import OrderedDict

from langchain_core.messages import ToolMessage

PREFIX = "at-ref:"
FULL = "at_full_result"
INLINE_LIMIT = 16_000
EXCERPT = 4_000
_ATTACHMENT = re.compile(r"at-ref:attachment/([0-9a-f]{32})")

log = logging.getLogger("agent_teams.refs")


class _Cache(OrderedDict):
    """A small LRU, so a turn's model calls do not read the same image or result again."""

    def __init__(self, size: int):
        super().__init__()
        self.size = size

    def put(self, key, value):
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.size:
            self.popitem(last=False)

    def hit(self, key):
        if key in self:
            self.move_to_end(key)
            return self[key]
        return None


images = _Cache(64)
results = _Cache(256)
db = None  # the app database, set by main at startup


async def create_tables(database) -> None:
    await database.execute("""CREATE TABLE IF NOT EXISTS tool_results (
        id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, content TEXT NOT NULL)""")
    await database.execute("CREATE INDEX IF NOT EXISTS tool_results_thread ON tool_results (thread_id)")


def attachment_ref(attachment_id: str) -> str:
    return f"{PREFIX}attachment/{attachment_id}"


# ------------------------------------------------------------------ tool results

async def offload(messages: list, thread_id: str) -> None:
    """Move the text of large tool results into tool_results (in place, before they are saved)."""
    for m in messages:
        if not isinstance(m, ToolMessage) or not isinstance(m.content, str) or len(m.content) <= INLINE_LIMIT:
            continue
        if m.additional_kwargs.get(FULL):
            continue
        ref = uuid.uuid4().hex
        await db.execute("INSERT INTO tool_results (id, thread_id, content) VALUES (?,?,?)", (ref, thread_id, m.content))
        results.put(ref, m.content)
        m.additional_kwargs[FULL] = ref
        m.content = m.content[:EXCERPT] + f"\n[... {len(m.content) - EXCERPT} more characters stored apart]"


def text(m, full: dict | None = None) -> str | None:
    """The whole text of a tool result, when it was stored apart and is at hand."""
    ref = getattr(m, "additional_kwargs", {}).get(FULL)
    if not ref:
        return None
    return (full or {}).get(ref) or results.hit(ref)


async def full_texts(thread_id: str) -> dict:
    async with db.execute("SELECT id, content FROM tool_results WHERE thread_id=?", (thread_id,)) as cursor:
        return {row[0]: row[1] for row in await cursor.fetchall()}


async def _result(ref: str) -> str | None:
    hit = results.hit(ref)
    if hit is not None:
        return hit
    async with db.execute("SELECT content FROM tool_results WHERE id=?", (ref,)) as cursor:
        row = await cursor.fetchone()
    if row:
        results.put(ref, row[0])
    return row[0] if row else None


# ------------------------------------------------------------------ images

async def _image(url: str) -> str | None:
    hit = images.hit(url)
    if hit is not None:
        return hit
    data_uri = None
    if found := _ATTACHMENT.fullmatch(url):
        async with db.execute("SELECT content FROM attachments WHERE id=? AND kind='image'", (found.group(1),)) as cursor:
            row = await cursor.fetchone()
        data_uri = row[0] if row else None
    if data_uri:
        images.put(url, data_uri)
    return data_uri


async def _parts(content):
    if not isinstance(content, list):
        return content
    out = []
    for part in content:
        url = part.get("image_url", {}).get("url", "") if isinstance(part, dict) and part.get("type") == "image_url" else ""
        if url.startswith(PREFIX):
            data_uri = await _image(url)
            out.append({"type": "image_url", "image_url": {"url": data_uri}} if data_uri else
                       {"type": "text", "text": "[This image is no longer available.]"})
        else:
            out.append(part)
    return out


async def for_model(messages: list) -> list:
    """The model-only message list with referenced images and stored tool results put back."""
    out = []
    for m in messages:
        update = {}
        if isinstance(m.content, list) and any(isinstance(p, dict) and str(p.get("image_url", {}).get("url", "")).startswith(PREFIX)
                                               for p in m.content):
            update["content"] = await _parts(m.content)
        elif isinstance(m, ToolMessage) and (ref := m.additional_kwargs.get(FULL)):
            full = await _result(ref)
            if full is not None:
                update["content"] = full
        out.append(m.model_copy(update=update) if update else m)
    return out
