"""Agent-friendly short message ids.

Every email carries an RFC 2822 Message-ID header (or a synthetic id created
by ``make_synthetic_message_id`` when one is absent).  Those ids are long and
globally unique — fine for storage, hostile to an agent that needs to
*reference* a message in prose.

This module provides:

``agent_message_id(message_id)``
    Deterministic 8-hex abbreviation: ``sha1(message_id.encode()).hexdigest()[:8]``.

``resolve_agent_message_id(message_ids, agent_id, *, length=8)``
    Resolves an agent id back to its canonical ``message_id``.  Implements
    *detect-and-lengthen*: if two canonical ids share the same prefix at the
    requested length the compared prefix is extended for those two until they
    become distinct, so every resolution within a conversation is unambiguous.

``min_collision_free_length(message_ids)``
    Returns the shortest prefix length at which every canonical id in the
    supplied set maps to a unique prefix.  Both the projector (which *displays*
    the agent id) and the resolver (which *matches* it) call this helper so
    they always agree on which prefix is shown.
"""

from __future__ import annotations

import hashlib
from typing import Iterable

# Maximum prefix length before we give up looking for a unique prefix.
# sha1 hex digest is 40 chars; 40 is therefore a hard ceiling.
_MAX_LENGTH: int = 40


def _sha1_hex(message_id: str) -> str:
    """Return the full 40-char sha1 hex digest of *message_id*."""
    return hashlib.sha1(message_id.encode()).hexdigest()


def agent_message_id(message_id: str) -> str:
    """Return the 8-hex agent-facing id for *message_id*.

    The input must be the canonical RFC 2822 Message-ID (angle-brackets
    included when present, as stored on ``MessageRecord.message_id``) or the
    synthetic id produced by ``make_synthetic_message_id`` when no header
    exists.

    The mapping is deterministic: identical inputs always produce identical
    outputs, so the same physical message gets the same agent id whether seen
    in the UI, the projected turn, or a tool argument.
    """
    return _sha1_hex(message_id)[:8]


def min_collision_free_length(message_ids: Iterable[str]) -> int:
    """Return the shortest prefix length at which all *message_ids* are unique.

    Starts at 8 (the default display length) and increments until every
    canonical id maps to a distinct prefix.  Returns 8 if the set has zero or
    one element (trivially unique).

    Both the **projector** (to decide which prefix to *display*) and
    **resolve_agent_message_id** (to decide which prefix to *match*) call this
    helper, so the displayed id and the resolvable id always agree.
    """
    ids = list(message_ids)
    if len(ids) <= 1:
        return 8

    for length in range(8, _MAX_LENGTH + 1):
        prefixes = [_sha1_hex(mid)[:length] for mid in ids]
        if len(prefixes) == len(set(prefixes)):
            return length

    # Theoretically unreachable: 40-char prefixes are the full digest.
    return _MAX_LENGTH  # pragma: no cover


def resolve_agent_message_id(
    message_ids: Iterable[str],
    agent_id: str,
    *,
    length: int = 8,
) -> str | None:
    """Return the canonical ``message_id`` whose agent id matches *agent_id*.

    Parameters
    ----------
    message_ids:
        The full set of canonical message ids in scope (e.g. every
        ``MessageRecord.message_id`` in the current conversation).  Order does
        not matter.
    agent_id:
        The short hex string the agent supplied (e.g. ``"3f9a1c8e"``).
    length:
        The prefix length to match against.  Callers that want the
        collision-free guarantee should pass ``min_collision_free_length`` of
        the same set; the default of 8 is correct for the common case.

    Returns
    -------
    The matching canonical ``message_id``, or ``None`` if no match is found.

    Detect-and-lengthen
    -------------------
    After building the initial prefix map at *length*, this function checks
    whether any two canonical ids share the same prefix (a collision).  For
    the colliding group it increments the prefix length until they are
    distinct, then retries the match at that longer length.  This guarantees
    that if the caller supplied a prefix produced by ``min_collision_free_length``
    (which the projector always does) the resolution succeeds unambiguously,
    and that resolution and display agree even when the global length is short.
    """
    ids = list(message_ids)
    if not ids:
        return None

    # Build initial prefix → [message_id] map at the requested length.
    prefix_map: dict[str, list[str]] = {}
    for mid in ids:
        prefix = _sha1_hex(mid)[:length]
        prefix_map.setdefault(prefix, []).append(mid)

    # If there are collisions at this length, lengthen all colliding groups
    # until they are distinct.  We rebuild a flat resolved_map: prefix → mid
    # that is unambiguous.
    resolved_map: dict[str, str] = {}
    for prefix, members in prefix_map.items():
        if len(members) == 1:
            resolved_map[prefix] = members[0]
        else:
            # Find the shortest length > current at which these members diverge.
            current_len = length
            while current_len <= _MAX_LENGTH:
                current_len += 1
                sub_prefixes = [_sha1_hex(m)[:current_len] for m in members]
                if len(sub_prefixes) == len(set(sub_prefixes)):
                    break
            # Register each member under its new longer prefix.
            for mid in members:
                resolved_map[_sha1_hex(mid)[:current_len]] = mid

    # Match agent_id: try exact match first (common case), then check whether
    # agent_id is a prefix of any resolved key (handles agents supplying the
    # 8-char prefix even when a longer key is stored after lengthen).
    if agent_id in resolved_map:
        return resolved_map[agent_id]

    # Agents always supply the length shown in the projected turn.  If the
    # projector used min_collision_free_length the agent_id will be a full key.
    # As a convenience fall-through, accept agent_id as a prefix of a longer
    # resolved key when there is exactly one such key.
    matches = [mid for key, mid in resolved_map.items() if key.startswith(agent_id)]
    if len(matches) == 1:
        return matches[0]

    return None
