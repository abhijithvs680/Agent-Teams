"""The page's live view of every workspace: one Server-Sent Events stream per open page.

Events go through memory only, so a step or a streamed word costs no database write. Lasting facts (a run
finished, a task moved, a card opened) are written by the code that changes them; the event just tells the
page to show it. This works for one builder process; with more replicas the same publish would go through
Postgres LISTEN/NOTIFY on Neon's direct endpoint.
"""
from __future__ import annotations

import asyncio
import json
import time

_subscribers: dict[int, set[asyncio.Queue]] = {}  # owner uid -> the queues of that user's open pages
QUEUE_MAX = 500  # a page that stops reading loses old events rather than growing memory


def publish(uid: int, workspace_id: str, type_: str, **data) -> None:
    event = {"type": type_, "ws": workspace_id, "at": time.time(), **data}
    for queue in list(_subscribers.get(uid, ())):
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        queue.put_nowait(event)


def watching(uid: int) -> bool:
    return bool(_subscribers.get(uid))


async def stream(uid: int, on_tick=None):
    """SSE lines for one page until it disconnects; a comment every 15 s keeps proxies from closing it."""
    queue: asyncio.Queue = asyncio.Queue(QUEUE_MAX)
    _subscribers.setdefault(uid, set()).add(queue)
    try:
        yield "retry: 3000\n\n"
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=15)
                yield f"data: {json.dumps(event, default=str)}\n\n"
            except asyncio.TimeoutError:
                if on_tick:
                    on_tick()
                yield ": keep-alive\n\n"
    finally:
        _subscribers.get(uid, set()).discard(queue)
        if not _subscribers.get(uid):
            _subscribers.pop(uid, None)
