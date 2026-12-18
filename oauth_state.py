"""
Shared OAuth state store (Social Accounts — Phase 2)
=====================================================

Single-use, expiring, user-bound OAuth ``state`` values for EVERY
provider in the Social Accounts system (YouTube + the five platforms).

Why one store:
    Each OAuth provider module used to keep its own private state
    dictionary.  With five providers that becomes five copies of the
    same security-critical code (single-use semantics, TTL pruning,
    SHA-256 keying, lock discipline).  This module is the ONE
    implementation; ``youtube_oauth`` delegates here while keeping its
    public ``create_state`` / ``consume_state`` / ``clear_states`` API
    (and its ``_states`` compatibility attribute) byte-compatible for
    its existing test-suite.

Security properties (identical to the original YouTube implementation):
- 256 bits of entropy per state (``secrets.token_urlsafe(32)``)
- records are keyed by SHA-256(state) — a leaked store cannot replay
- single-use: the record is popped BEFORE validation, so even an
  expired state can never be consumed twice
- TTL-bounded with expired-record pruning on every create
- namespaced per provider (``namespace``): a state minted for one
  provider's connect endpoint is refused by another provider's
  callback (cross-provider replay is structurally impossible)

In-memory only: states are deliberately NOT persisted to SQLite —
they are short-lived credentials, and losing them on restart fails
closed (the user simply restarts the OAuth flow).

This module imports NOTHING from the rest of the project, so it can
never form an import cycle.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time


class StateError(Exception):
    """The OAuth state is missing, malformed, unknown, reused or expired."""


class StateStore:
    """Thread-safe single-use state records bound to a Telegram user."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, tuple[int, float]] = {}

    @property
    def records(self) -> dict[str, tuple[int, float]]:
        """The live record map (tests and compatibility readers)."""
        return self._records

    @staticmethod
    def state_key(state: str, namespace: str = "") -> str:
        """SHA-256 of the namespaced state — never the raw value."""
        return hashlib.sha256(
            (namespace + "\x00" + state).encode("utf-8")
        ).hexdigest()

    def create(
        self,
        user_id: int,
        ttl_seconds: float,
        namespace: str = "",
    ) -> str:
        """Mint a cryptographically random state bound to ``user_id``."""
        if not user_id:
            raise StateError("user_id is required to create an OAuth state")
        state = secrets.token_urlsafe(32)  # 256 bits of entropy
        expires_at = time.time() + ttl_seconds
        with self._lock:
            self._prune_expired()
            self._records[self.state_key(state, namespace)] = (
                int(user_id),
                expires_at,
            )
        return state

    def consume(self, state: str, namespace: str = "") -> int:
        """Consume a state and return the bound Telegram ``user_id``.

        Single-use: the record is removed *before* validation, so a
        state can never be replayed — not even an expired one.
        """
        if not state or not isinstance(state, str):
            raise StateError("state is missing or malformed")
        with self._lock:
            record = self._records.pop(self.state_key(state, namespace), None)
        if record is None:
            raise StateError("state is invalid, already used, or unknown")
        user_id, expires_at = record
        if time.time() > expires_at:
            raise StateError("state has expired")
        return user_id

    def _prune_expired(self) -> None:
        """Drop expired records (caller holds the lock)."""
        now = time.time()
        stale = [k for k, (_, exp) in self._records.items() if now > exp]
        for key in stale:
            self._records.pop(key, None)

    def clear(self) -> None:
        """Forget every outstanding state (tests / maintenance)."""
        with self._lock:
            self._records.clear()


# The ONE process-wide store shared by every provider adapter.
STORE = StateStore()

# Default TTL for provider states — same 10 minutes the YouTube flow
# has always used.
DEFAULT_STATE_TTL_SECONDS = 600
