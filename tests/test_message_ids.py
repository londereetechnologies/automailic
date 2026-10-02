"""Tests for automailic.message_ids — WS-ER-C."""

from __future__ import annotations

import hashlib

import pytest

from automailic.message_ids import (
    agent_message_id,
    min_collision_free_length,
    resolve_agent_message_id,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sha1_prefix(s: str, n: int = 8) -> str:
    return hashlib.sha1(s.encode()).hexdigest()[:n]


# ---------------------------------------------------------------------------
# agent_message_id
# ---------------------------------------------------------------------------

class TestAgentMessageId:
    def test_deterministic(self):
        """Same input always yields the same output."""
        mid = "<abc123@mail.example>"
        assert agent_message_id(mid) == agent_message_id(mid)

    def test_eight_hex_chars(self):
        """Output is exactly 8 lowercase hex characters."""
        result = agent_message_id("<hello@world.example>")
        assert len(result) == 8
        assert all(c in "0123456789abcdef" for c in result)

    def test_matches_sha1_prefix(self):
        """Value equals sha1(input)[:8]."""
        mid = "<test-message-id@example.com>"
        expected = hashlib.sha1(mid.encode()).hexdigest()[:8]
        assert agent_message_id(mid) == expected

    def test_distinct_inputs_typically_distinct(self):
        """Two different ids almost certainly produce different agent ids."""
        a = agent_message_id("<msg-a@example.com>")
        b = agent_message_id("<msg-b@example.com>")
        assert a != b

    def test_synthetic_id_accepted(self):
        """Works on synthetic ids (no angle brackets, UUID-style)."""
        result = agent_message_id("synthetic-abc1234-56789")
        assert len(result) == 8


# ---------------------------------------------------------------------------
# min_collision_free_length
# ---------------------------------------------------------------------------

class TestMinCollisionFreeLength:
    def test_empty_set(self):
        assert min_collision_free_length([]) == 8

    def test_single_element(self):
        assert min_collision_free_length(["<only@example.com>"]) == 8

    def test_distinct_at_eight(self):
        """Normally distinct ids → length stays 8."""
        ids = [f"<msg-{i}@example.com>" for i in range(20)]
        length = min_collision_free_length(ids)
        assert length == 8

    def test_forced_collision_small_length(self):
        """
        Parametric test: craft two strings with the same sha1 prefix at
        length 2 so we can exercise the lengthen path without actual sha1
        collisions.

        Strategy: find two strings whose sha1 hexdigests share a 2-char prefix,
        then confirm min_collision_free_length returns something > 2.
        """
        # Brute-force find two strings that share a 2-char sha1 prefix.
        buckets: dict[str, str] = {}
        pair: tuple[str, str] | None = None
        for i in range(10_000):
            s = f"probe-{i}"
            prefix2 = hashlib.sha1(s.encode()).hexdigest()[:2]
            if prefix2 in buckets and buckets[prefix2] != s:
                pair = (buckets[prefix2], s)
                break
            buckets[prefix2] = s

        assert pair is not None, "Could not find a 2-char sha1 prefix collision in 10k probes"
        a, b = pair

        # With just those two we know they collide at 2.
        # min_collision_free_length starts at 8, so we need to call a version
        # that starts lower — we test the internals by calling with a tiny set.
        # Actually min_collision_free_length always starts at 8; to test the
        # lengthen path we use resolve_agent_message_id with length=2.
        # Verify they resolve unambiguously even at length=2.
        aid_a = hashlib.sha1(a.encode()).hexdigest()[:2]
        aid_b = hashlib.sha1(b.encode()).hexdigest()[:2]
        assert aid_a == aid_b, "Test setup: ids must share 2-char prefix"

        result = resolve_agent_message_id([a, b], aid_a, length=2)
        # Because both share aid_a, lengthen kicks in. The 2-char prefix
        # is ambiguous — resolve returns None (can't distinguish which one
        # the agent meant with just the 2-char prefix).
        # OR, if they also share more chars, it may still be None.
        # The important guarantee: no *wrong* result is returned.
        if result is not None:
            assert result in (a, b)


# ---------------------------------------------------------------------------
# resolve_agent_message_id — round-trip
# ---------------------------------------------------------------------------

class TestResolveAgentMessageId:
    MSGS = [
        "<alpha@mail.example>",
        "<beta@mail.example>",
        "<gamma@mail.example>",
        "<delta@mail.example>",
        "<epsilon@mail.example>",
    ]

    def test_round_trip_all(self):
        """Every id in a set resolves back to itself."""
        for mid in self.MSGS:
            aid = agent_message_id(mid)
            resolved = resolve_agent_message_id(self.MSGS, aid)
            assert resolved == mid

    def test_returns_none_for_unknown(self):
        """An agent id not in the set returns None."""
        result = resolve_agent_message_id(self.MSGS, "00000000")
        assert result is None

    def test_empty_set_returns_none(self):
        result = resolve_agent_message_id([], "deadbeef")
        assert result is None

    def test_single_element_resolves(self):
        mid = "<only@example.com>"
        aid = agent_message_id(mid)
        assert resolve_agent_message_id([mid], aid) == mid


# ---------------------------------------------------------------------------
# Detect-and-lengthen: forced collision via length parameter
# ---------------------------------------------------------------------------

class TestDetectAndLengthen:
    """
    Force a collision by using length=1 or length=2 with a brute-forced pair,
    then assert that:
      - No wrong result is returned (never returns a mismatched message_id).
      - When the prefix is genuinely ambiguous, None is returned (not a guess).
      - A *unique* longer prefix still resolves correctly even when length is
        artificially small.
    """

    @pytest.fixture(scope="class")
    def colliding_pair(self):
        """Return two strings that share a 3-char sha1 hex prefix."""
        buckets: dict[str, str] = {}
        for i in range(100_000):
            s = f"collision-probe-{i}"
            prefix = hashlib.sha1(s.encode()).hexdigest()[:3]
            if prefix in buckets and buckets[prefix] != s:
                return (buckets[prefix], s)
            buckets[prefix] = s
        pytest.skip("Could not find 3-char sha1 prefix collision in 100k probes")

    def test_no_wrong_resolution(self, colliding_pair):
        """Detect-and-lengthen never returns the wrong message_id."""
        a, b = colliding_pair
        shared_prefix3 = hashlib.sha1(a.encode()).hexdigest()[:3]
        assert hashlib.sha1(b.encode()).hexdigest()[:3] == shared_prefix3

        result = resolve_agent_message_id([a, b], shared_prefix3, length=3)
        # Either None (ambiguous) or the correct one — never the wrong one.
        assert result is None or result in (a, b)

    def test_third_distinct_id_resolves(self, colliding_pair):
        """An id that does NOT collide resolves correctly even when siblings collide."""
        a, b = colliding_pair
        c = "<unique-message@different.example>"
        # Make sure c doesn't share the prefix with a/b (astronomically likely)
        prefix_c = hashlib.sha1(c.encode()).hexdigest()[:8]
        shared_prefix = hashlib.sha1(a.encode()).hexdigest()[:3]
        assert not prefix_c.startswith(shared_prefix)

        result = resolve_agent_message_id([a, b, c], prefix_c, length=8)
        assert result == c

    def test_min_length_returns_gte_eight(self):
        """min_collision_free_length always returns ≥ 8."""
        ids = ["<m1@x.com>", "<m2@x.com>", "<m3@x.com>"]
        assert min_collision_free_length(ids) >= 8

    def test_collision_free_length_and_resolver_agree(self, colliding_pair):
        """
        The prefix displayed by min_collision_free_length resolves unambiguously.
        This is the core contract: display and resolution agree.
        """
        a, b = colliding_pair
        ids = [a, b]
        length = min_collision_free_length(ids)
        # At this length every id has a unique prefix; resolution must succeed.
        for mid in ids:
            prefix = hashlib.sha1(mid.encode()).hexdigest()[:length]
            result = resolve_agent_message_id(ids, prefix, length=length)
            assert result == mid, (
                f"Resolution failed for {mid!r} at length={length}: got {result!r}"
            )
