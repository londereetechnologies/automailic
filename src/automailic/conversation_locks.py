"""One lock per conversation for read-modify-write of its record.

A conversation is saved whole (``upsert_conversation``), so two writers that each read it,
change one field and save it back race: the later save undoes the earlier one. Parallel
tool calls in one agent turn hit this (``skills.activate`` beside a call that raises an
approval card lost the activated skill). Hold this lock from the read to the save. It is
not re-entrant: never call another locked writer while holding it.
"""

from __future__ import annotations

import asyncio

_locks: dict[tuple[int, str, str], asyncio.Lock] = {}


def conversation_write_lock(tenant_id: str, conversation_id: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), tenant_id, conversation_id)
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock
