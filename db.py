"""
SQLite persistence for required channels and user/referral tracking.

This module provides a thin layer over SQLite to store and load
the required-channel configuration and user referral data.
"""

import sqlite3
import os
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional
from contextlib import contextmanager

import file_permissions
from config import ADMINS, Channel, CHANNELS
# USDT scale authority (1 USDT = 100,000,000 atomic units).  Importing
# the module (not its attributes) keeps the runtime-only cycle safe in
# both import orders: neither module touches the other at import time.
import wallet

logger = logging.getLogger(__name__)

# ── Allowed user_task statuses ─────────────────────────────────────
USER_TASK_STATUS_AVAILABLE = "available"
USER_TASK_STATUS_STARTED = "started"
USER_TASK_STATUS_COMPLETED = "completed"
# Timeout record (invite/time-box fix): an execution whose reservation
# deadline passed with no proof.  The row is kept — started_at and
# reserved_until stay for audit — and the cycle may start again.
# Deliberately NOT part of ALLOWED_USER_TASK_STATUSES (that set is the
# legacy update_user_task_status validator, asserted verbatim by the
# schema tests); every production transition uses the guarded raw-SQL
# compare-and-set paths, exactly like started/completed do.
USER_TASK_STATUS_EXPIRED = "expired"

# Task repeat policy (MT-TASK-04).  "one_time" tasks are terminal for a
# user; "repeatable" tasks may start a new cycle after repeat_hours.
REPEAT_POLICY_ONE_TIME = "one_time"
REPEAT_POLICY_REPEATABLE = "repeatable"
REPEAT_POLICIES = (REPEAT_POLICY_ONE_TIME, REPEAT_POLICY_REPEATABLE)

# Submission-level states (MT-TASK-04).  These describe a verification
# attempt and are deliberately separate from the user_tasks lifecycle.
SUBMISSION_STATUS_SUBMITTED = "submitted"
SUBMISSION_STATUS_PASSED = "passed"
SUBMISSION_STATUS_FAILED = "failed"
SUBMISSION_STATUS_ERROR = "error"
SUBMISSION_STATUSES = (
    SUBMISSION_STATUS_SUBMITTED,
    SUBMISSION_STATUS_PASSED,
    SUBMISSION_STATUS_FAILED,
    SUBMISSION_STATUS_ERROR,
)

# Buyer-approval states for approval-gated submissions (MT-TASK-06).
# Lives on task_submissions (submission layer) — NEVER on user_tasks.
# NULL in approval_status means "not approval-gated" (every non-referral
# submission, and all legacy rows).
SUBMISSION_APPROVAL_PENDING = "pending"
SUBMISSION_APPROVAL_APPROVED = "approved"
SUBMISSION_APPROVAL_REJECTED = "rejected"
SUBMISSION_APPROVAL_STATES = (
    SUBMISSION_APPROVAL_PENDING,
    SUBMISSION_APPROVAL_APPROVED,
    SUBMISSION_APPROVAL_REJECTED,
)
ALLOWED_USER_TASK_STATUSES = {
    USER_TASK_STATUS_AVAILABLE,
    USER_TASK_STATUS_STARTED,
    USER_TASK_STATUS_COMPLETED,
}

DB_PATH = os.environ.get("TASKCOIN_DB_PATH", "task_coin.db")

# SQLite INTEGER is a signed 64-bit value.  The reward backfill range-
# checks against these bounds so an absurd reward can never be stored
# as a wrapped or REAL (float) value.
_SQLITE_INT64_MIN = -9_223_372_036_854_775_808
_SQLITE_INT64_MAX = 9_223_372_036_854_775_807

# How long a connection waits for a lock before SQLite raises SQLITE_BUSY.
# Applied to every connection at the connection layer (no retry loops).
BUSY_TIMEOUT_MS = 5000


def _configure_connection(conn: sqlite3.Connection) -> None:
    """Apply the repository's standard connection settings.

    Centralized so every connection — regular helper scopes and the
    ``transaction()`` primitive alike — gets identical guarantees:
    row factory, WAL journal mode, foreign keys, busy timeout.
    """
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")


def _restrict_db_permissions(db_path: str) -> None:
    """Tighten the SQLite file to owner-only (``0o600``).

    The database carries user rows and the Fernet-encrypted OAuth
    tokens; SQLite creates it with the process umask (usually ``0644``)
    so any other local account could read it.  Called right after every
    connect (the file is guaranteed to exist by then) and best-effort —
    a platform without ``chmod`` must not fail a request.
    """
    try:
        file_permissions.restrict_file_permissions(db_path)
    except Exception:  # pragma: no cover - absolute fail-soft guard
        logger.debug("could not restrict permissions on %s", db_path)


@contextmanager
def get_connection(db_path: str | None = None):
    """Get a SQLite connection with WAL mode for better concurrency."""
    if db_path is None:
        db_path = DB_PATH
    conn = sqlite3.connect(db_path)
    _restrict_db_permissions(db_path)
    _configure_connection(conn)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class NestedTransactionError(RuntimeError):
    """Raised when ``transaction()`` is entered while already active.

    Nested (savepoint-style) transactions are deliberately not supported;
    the repository rejects them explicitly instead of pretending that a
    nested BEGIN is valid.
    """


# Per-thread "am I already inside transaction() on this thread?" flag so a
# same-thread nested entry is rejected explicitly instead of deadlocking
# against the helper's own write lock.  Threads stay fully independent.
_transaction_state = threading.local()


@contextmanager
def transaction(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """Run a block of work inside an atomic ``BEGIN IMMEDIATE`` transaction.

    Generic infrastructure only: it knows nothing about wallets, ledgers,
    withdrawals, tasks or Telegram.  Future services pass the yielded
    connection to any component that accepts a caller-owned connection
    (e.g. ``LedgerService(connection=conn)``).

    Semantics:

    - this helper *owns* the connection it opens: it configures it exactly
      like ``get_connection()``, begins the transaction, commits on success,
      rolls back on any exception, and closes it exactly once — it never
      touches caller-owned connections
    - the transaction starts with ``BEGIN IMMEDIATE`` so the write lock is
      established before any read/modify/write sequence
    - exceptions are never swallowed: the original exception is re-raised
      after rollback, and no application operation is ever retried
    - re-entering ``transaction()`` on a thread where it is already active
      raises :class:`NestedTransactionError` (no implicit nested BEGINs,
      no savepoints)

    Args:
        db_path: database file; defaults to ``DB_PATH``.

    Yields:
        The open connection, already inside the transaction.  Values
        assigned inside the ``with`` block become the caller's result by
        ordinary Python assignment.

    Raises:
        NestedTransactionError: on same-thread nested entry.
    """
    if getattr(_transaction_state, "active", False):
        raise NestedTransactionError(
            "transaction() is already active on this thread; "
            "nested transactions are not supported"
        )
    if db_path is None:
        db_path = DB_PATH
    # isolation_level=None switches off sqlite3's implicit BEGIN/COMMIT so
    # this helper — and only this helper — controls transaction boundaries.
    conn = sqlite3.connect(db_path, isolation_level=None)
    _restrict_db_permissions(db_path)
    try:
        _configure_connection(conn)
        _transaction_state.active = True
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        _transaction_state.active = False
        conn.close()


# ── Supported user languages ────────────────────────────────────────────
# Persisted per user in users.language.  The value is constrained to
# exactly these codes by is_supported_language() / set_user_language().
SUPPORTED_LANGUAGES: tuple[str, ...] = ("ar", "en", "ru", "fa")


# ── Administrative administrators (MT-ADMIN-37) ──────────────────────
# THE authoritative persistent admin registry: the single source the
# Admin Control Center's ``admins`` module manages (list / detail /
# add / remove) and ONE half of the single centralized authorization
# decision — ``config.is_admin`` consults ``is_admin_user`` after the
# configured bootstrap list (``config.ADMINS``), never a second one.
# Identity is ALWAYS the Telegram numeric user_id; usernames, user
# passwords, tokens, initData and profile dumps are never stored.


def _validate_admin_user_id(user_id: object) -> int:
    """Reject anything that is not a positive, int64-safe id."""
    if (
        isinstance(user_id, bool)
        or not isinstance(user_id, int)
        or user_id <= 0
        or user_id > _SQLITE_INT64_MAX
    ):
        raise ValueError("admin user_id must be a positive int")
    return user_id


def is_admin_user(user_id: int, db_path: str | None = None) -> bool:
    """True when *user_id* is an ACTIVE administrator (the store
    half of the single ``config.is_admin`` decision).

    Defensive by design: authorization fails CLOSED and never raises
    — a missing database file or a missing table (a fresh path, not
    yet initialized) answers False WITHOUT creating anything.
    """
    if db_path is None:
        db_path = DB_PATH
    if not os.path.exists(db_path):
        return False  # never create a stray file for a lookup
    try:
        with get_connection(db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM admin_users WHERE user_id = ? AND active = 1",
                (user_id,),
            ).fetchone()
            return row is not None
    except sqlite3.Error:
        return False  # uninitialized schema — fail closed


def list_admin_users(
    active_only: bool = False, db_path: str | None = None
) -> list[dict]:
    """Administrator rows in deterministic ``user_id ASC`` order.

    The ONE authoritative admin list read (read-only).  The registry
    is small by nature; the Control Center still pages it.
    """
    with get_connection(db_path) as conn:
        query = (
            "SELECT user_id, active, created_at, added_by FROM admin_users"
        )
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY user_id ASC"
        return [dict(row) for row in conn.execute(query).fetchall()]


def get_admin_user(
    user_id: int, db_path: str | None = None
) -> dict | None:
    """One administrator row (active flag included), or None."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT user_id, active, created_at, added_by "
            "FROM admin_users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None


def add_admin_user(
    user_id: int, added_by: int | None = None,
    db_path: str | None = None,
) -> str:
    """Ensure *user_id* is an active administrator — ONE idempotent
    authoritative operation (the add-confirm calls it exactly once).

    Returns:
        ``created``      a new row was inserted
        ``reactivated``  an existing inactive row was re-enabled
        ``exists``       already active — NO write (duplicate-proof)

    Concurrency: the insert path is IntegrityError-safe, so two
    simultaneous confirmations can never create duplicate records.
    """
    _validate_admin_user_id(user_id)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT active FROM admin_users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            try:
                conn.execute(
                    "INSERT INTO admin_users (user_id, active, added_by) "
                    "VALUES (?, 1, ?)",
                    (user_id, added_by),
                )
                return "created"
            except sqlite3.IntegrityError:
                return "exists"  # lost a benign race — idempotent
        if row["active"]:
            return "exists"
        conn.execute(
            "UPDATE admin_users SET active = 1 WHERE user_id = ?",
            (user_id,),
        )
        return "reactivated"


def remove_admin_user(
    user_id: int, db_path: str | None = None
) -> str:
    """Soft-remove: flip active 1 → 0 — ONE authoritative operation.

    Returns:
        ``removed``         was active, now off
        ``already_removed`` inactive row (idempotent, no write)
        ``missing``         no such row

    Policy checks (configured-bootstrap / final-admin) belong to the
    authorized caller — this primitive only records the state change.
    """
    _validate_admin_user_id(user_id)
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "UPDATE admin_users SET active = 0 "
            "WHERE user_id = ? AND active = 1",
            (user_id,),
        )
        if cursor.rowcount:
            return "removed"
        row = conn.execute(
            "SELECT 1 FROM admin_users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return "already_removed" if row else "missing"


# ── Admin broadcast (MT-ADMIN-38) ─────────────────────────────────
# Persistence for the Control Center's ``broadcast`` module.  ALL
# broadcast state lives in SQLite — never in a process-global dict —
# so drafts survive handler recreation and restarts, and the atomic
# ``draft → sending`` UPDATE is the ONLY duplicate-send authority:
# double-clicks, delayed/stale callbacks and cross-client replays
# all lose the same single transition and can never start a second
# delivery pass.  This section is a pure record store: no wallet,
# ledger, task, reward, rate, payment-method or admin-role column is
# ever read or written here, and no recipient list is ever produced
# from anywhere but the authoritative ``users`` table
# (``list_broadcast_recipient_ids``).
#
# Status lifecycle (explicit CHECK constraint on the table):
#   draft      armed/compose state; message may still be '' — the
#              ONLY confirmable state
#   sending    claimed by exactly ONE confirm (crash here leaves the
#              row honestly 'sending': never auto-resumed, never
#              re-sent, stale confirms answer already-processed)
#   completed  the delivery pass finished (counts stamped)
#   cancelled  cancelled before any send (no send ever happened)

BROADCAST_STATUS_DRAFT = "draft"
BROADCAST_STATUS_SENDING = "sending"
BROADCAST_STATUS_COMPLETED = "completed"
BROADCAST_STATUS_CANCELLED = "cancelled"

# Telegram's hard limit for a plain text message (characters).  The
# store enforces it again on every write — the UI validation is not
# the only gate.
MAX_BROADCAST_MESSAGE_LEN = 4096

# Hard bound on recipient enumeration: the id-only read below can
# never pull an unbounded table into memory, and a population above
# the bound FAILS CLOSED instead of starting a silently partial
# broadcast.
MAX_BROADCAST_RECIPIENTS = 50_000


def _validate_broadcast_actor(user_id: object) -> int:
    """Reject anything that is not a positive, int64-safe id."""
    if (
        isinstance(user_id, bool)
        or not isinstance(user_id, int)
        or user_id <= 0
        or user_id > _SQLITE_INT64_MAX
    ):
        raise ValueError("broadcast admin_user_id must be a positive int")
    return user_id


def arm_broadcast_draft(
    admin_user_id: int, db_path: str | None = None
) -> int:
    """Create — or reset — the ONE open draft for this administrator.

    This is the persisted compose state behind ``ctl:broadcast:new``:
    a fresh row starts with an empty message ("awaiting text"), and
    pressing ``new`` again resets any existing draft back to that
    composing state.  At most ONE draft per admin can be open
    (partial unique index), so the confirm/cancel payloads never
    need an identifier — and never the message body.

    Returns the draft id.  Race-safe: a lost INSERT race reuses the
    winner's row instead of failing.
    """
    _validate_broadcast_actor(admin_user_id)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id FROM broadcasts "
            "WHERE admin_user_id = ? AND status = 'draft'",
            (admin_user_id,),
        ).fetchone()
        if row is not None:
            conn.execute(
                "UPDATE broadcasts SET message = '' WHERE id = ?",
                (row["id"],),
            )
            return row["id"]
        try:
            cursor = conn.execute(
                "INSERT INTO broadcasts (admin_user_id, message) "
                "VALUES (?, '')",
                (admin_user_id,),
            )
        except sqlite3.IntegrityError:
            # Lost a benign race against another arm — reuse it.
            row = conn.execute(
                "SELECT id FROM broadcasts "
                "WHERE admin_user_id = ? AND status = 'draft'",
                (admin_user_id,),
            ).fetchone()
            if row is None:
                raise
            conn.execute(
                "UPDATE broadcasts SET message = '' WHERE id = ?",
                (row["id"],),
            )
            return row["id"]
        return int(cursor.lastrowid)


def get_open_broadcast(
    admin_user_id: int, db_path: str | None = None
) -> dict | None:
    """The admin's open (``draft``) broadcast row, or None.

    Read-only.  The message field is '' while composing — callers
    distinguish compose state (empty) from a confirmable draft
    (non-empty).  At most one row can match (partial unique index).
    """
    _validate_broadcast_actor(admin_user_id)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id, admin_user_id, message, status, recipient_count, "
            "success_count, failure_count, created_at "
            "FROM broadcasts "
            "WHERE admin_user_id = ? AND status = 'draft' "
            "ORDER BY id DESC LIMIT 1",
            (admin_user_id,),
        ).fetchone()
        return dict(row) if row else None


def get_latest_broadcast(
    admin_user_id: int, db_path: str | None = None
) -> dict | None:
    """The admin's most recent broadcast row (any status), or None.

    Read-only — used to answer a STALE confirm deterministically:
    a sending/completed row means ``already processed``, anything
    else means ``no pending operation``.  Never resends.
    """
    _validate_broadcast_actor(admin_user_id)
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id, admin_user_id, message, status, recipient_count, "
            "success_count, failure_count, created_at "
            "FROM broadcasts "
            "WHERE admin_user_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (admin_user_id,),
        ).fetchone()
        return dict(row) if row else None


def save_broadcast_draft_message(
    broadcast_id: int, message: str, db_path: str | None = None
) -> bool:
    """Store the composed text on the open draft — single-use state.

    Returns True only while the row is still ``draft`` (a cancelled,
    claimed or vanished draft writes NOTHING and answers False, so a
    raced text can never resurrect a processed broadcast).

    Validation is re-enforced here: non-empty after strip, bounded by
    Telegram's real text limit — the UI check is not the only gate.
    """
    if (
        isinstance(broadcast_id, bool)
        or not isinstance(broadcast_id, int)
        or broadcast_id <= 0
    ):
        raise ValueError("broadcast_id must be a positive int")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("broadcast message must be non-empty text")
    if len(message) > MAX_BROADCAST_MESSAGE_LEN:
        raise ValueError("broadcast message exceeds Telegram's text limit")
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "UPDATE broadcasts SET message = ? "
            "WHERE id = ? AND status = 'draft'",
            (message, broadcast_id),
        )
        return cursor.rowcount == 1


def claim_broadcast_sending(
    broadcast_id: int, recipient_count: int, db_path: str | None = None
) -> bool:
    """THE atomic duplicate-send gate: ``draft → sending``, once.

    Exactly ONE caller can observe rowcount == 1 (a single guarded
    UPDATE — no application-level lock involved); every other answer
    (already sending/completed/cancelled/missing) means NO Telegram
    send may begin.  ``recipient_count`` is stamped with the claim so
    the final invariant (success + failure == recipients) is recorded
    against the population the winning pass actually enumerated.
    """
    if (
        isinstance(broadcast_id, bool)
        or not isinstance(broadcast_id, int)
        or broadcast_id <= 0
    ):
        raise ValueError("broadcast_id must be a positive int")
    if (
        isinstance(recipient_count, bool)
        or not isinstance(recipient_count, int)
        or recipient_count < 0
    ):
        raise ValueError("recipient_count must be a non-negative int")
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "UPDATE broadcasts "
            "SET status = 'sending', recipient_count = ?, "
            "confirmed_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND status = 'draft'",
            (recipient_count, broadcast_id),
        )
        return cursor.rowcount == 1


def finalize_broadcast(
    broadcast_id: int,
    success_count: int,
    failure_count: int,
    db_path: str | None = None,
) -> bool:
    """Stamp the finished pass: ``sending → completed`` with counts.

    Guarded on ``status = 'sending'`` — it never resurrects a
    cancelled draft and never re-opens a completed row.  Returns True
    only for the row this caller actually owned.
    """
    if (
        isinstance(broadcast_id, bool)
        or not isinstance(broadcast_id, int)
        or broadcast_id <= 0
    ):
        raise ValueError("broadcast_id must be a positive int")
    for value in (success_count, failure_count):
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
        ):
            raise ValueError("counts must be non-negative ints")
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "UPDATE broadcasts "
            "SET status = 'completed', success_count = ?, "
            "failure_count = ?, completed_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND status = 'sending'",
            (success_count, failure_count, broadcast_id),
        )
        return cursor.rowcount == 1


def cancel_open_broadcast(
    admin_user_id: int, db_path: str | None = None
) -> bool:
    """Cancel the admin's open draft — ``draft → cancelled``.

    Only drafts are affected: a sending or completed broadcast is
    never mutated by a cancel, and cancelling performs no send and
    no user mutation.  Returns False when there was nothing to
    cancel (idempotent — a repeated cancel is a safe no-op).
    """
    _validate_broadcast_actor(admin_user_id)
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "UPDATE broadcasts SET status = 'cancelled' "
            "WHERE admin_user_id = ? AND status = 'draft'",
            (admin_user_id,),
        )
        return cursor.rowcount >= 1


def _has_column(
    conn: sqlite3.Connection, table: str, column: str
) -> bool:
    """True when ``table`` already has ``column`` (MT-TASK-28 guards).

    Column presence is read from the schema via ``PRAGMA table_info``
    instead of catching ``sqlite3.OperationalError`` from a failed
    ``ALTER TABLE``: swallowing *every* OperationalError would also
    hide real failures (locked database, corrupt schema, …) and leave
    a half-migrated DB silently broken.  Reading the schema cannot
    mask those errors — if the PRAGMA itself fails, it propagates.

    ``table`` / ``column`` are internal constant strings only (never
    user input), so interpolating the table name into the PRAGMA is
    safe; SQLite PRAGMA does not accept bound parameters for
    identifiers.  Column index 1 of ``table_info`` is the column name.
    """
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return any(row[1] == column for row in rows)


def init_db(db_path: str | None = None) -> None:
    """Initialize all database tables (channels + users)."""
    with get_connection(db_path) as conn:
        # ── Required channels table ─────────────────────────────────
        conn.execute("""
            CREATE TABLE IF NOT EXISTS required_channels (
                slug TEXT PRIMARY KEY,
                channel_id INTEGER NOT NULL UNIQUE,
                username TEXT NOT NULL,
                title TEXT NOT NULL,
                required INTEGER NOT NULL DEFAULT 1,
                chat_type TEXT NOT NULL DEFAULT 'channel'
            )
        """)
        # Migration: add chat_type column if missing (pre-existing DBs)
        try:
            conn.execute("ALTER TABLE required_channels ADD COLUMN chat_type TEXT NOT NULL DEFAULT 'channel'")
        except sqlite3.OperationalError:
            pass  # column already exists

        # ── Users / referral attribution table ──────────────────────
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                referred_by INTEGER,
                language TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (referred_by) REFERENCES users(user_id)
            )
        """)
        # Migration: add language column for pre-existing DBs
        try:
            conn.execute("ALTER TABLE users ADD COLUMN language TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists

        # ── Task definitions table ─────────────────────────────────
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                type TEXT NOT NULL,
                reward INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                paused INTEGER NOT NULL DEFAULT 0,
                task_data TEXT,
                repeat_policy TEXT NOT NULL DEFAULT 'one_time',
                repeat_hours INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                archived_at TIMESTAMP,
                reward_units INTEGER,
                commission_units INTEGER,
                -- MT-TASK-28: OPTIONAL execution limits.  NULL means "not
                -- configured" and preserves the exact legacy behaviour
                -- (unlimited executions / a start that never expires).
                -- No default number is ever invented for a legacy row.
                max_executions INTEGER,
                reservation_minutes INTEGER,
                CHECK (repeat_policy IN ('one_time', 'repeatable')),
                CHECK (
                    (repeat_policy = 'one_time' AND repeat_hours IS NULL)
                    OR (repeat_policy = 'repeatable'
                        AND repeat_hours IS NOT NULL AND repeat_hours >= 1)
                )
            )
        """)
        # Migration: add task_data column if missing (pre-existing DBs)
        try:
            conn.execute("ALTER TABLE tasks ADD COLUMN task_data TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
        # Migration: repeat-policy columns for pre-existing DBs (MT-TASK-04).
        # Existing rows receive the safe defaults: one_time + NULL hours.
        # Cross-column validation for migrated tables is enforced by the
        # application layer (db.create_task / db.update_task).
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN repeat_policy TEXT "
                "NOT NULL DEFAULT 'one_time'"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN repeat_hours INTEGER"
            )
        except sqlite3.OperationalError:
            pass  # column already exists

        # ── Official-channel publication claims (PR #12) ───────────
        # Additive: one row per posted task; PRIMARY KEY task_id is
        # the exactly-once guard (INSERT OR IGNORE claims BEFORE the
        # send), message_id fills in after a successful post.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_channel_posts (
                task_id INTEGER PRIMARY KEY,
                message_id INTEGER,
                state TEXT NOT NULL DEFAULT 'active',
                claimed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # ── Task approval versions ─────────────────────────────────
        # Additive.  task_channel_posts above is kept read-only as the
        # source of pre-versioning posts (task_versions imports a row
        # the first time that task is touched).
        #   tasks.needs_review_at  set when approved content was edited
        #                          and awaits a NEW approval; NULL = the
        #                          latest approved version is in force
        #   task_approvals         one row per approval, 1, 2, 3 …, with
        #                          the exact content that was approved
        #   task_publications      one row per (task, version, chat): the
        #                          PRIMARY KEY is the exactly-once guard
        #                          and the row is the delivery log
        #   task_publish_groups    the groups every approval is sent to
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN needs_review_at TIMESTAMP"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_approvals (
                task_id INTEGER NOT NULL,
                approval_version INTEGER NOT NULL
                    CHECK (approval_version >= 1),
                approved_by INTEGER,
                approved_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                snapshot_json TEXT NOT NULL,
                PRIMARY KEY (task_id, approval_version)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_publications (
                task_id INTEGER NOT NULL,
                approval_version INTEGER NOT NULL,
                chat_id TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending', 'sending', 'published',
                                     'failed', 'uncertain', 'cancelled')),
                message_id INTEGER,
                display TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                published_at TIMESTAMP,
                PRIMARY KEY (task_id, approval_version, chat_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_publish_groups (
                chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                username TEXT,
                chat_type TEXT NOT NULL,
                added_by INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # ── Execution capacity columns (MT-TASK-28) ────────────────
        # Additive and NULLable: a pre-existing row keeps NULL for
        # both, i.e. unlimited executions and a start that never
        # expires — the exact behaviour before these columns existed.
        # No default number is ever invented for a legacy row.
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN max_executions INTEGER"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN reservation_minutes INTEGER"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        # A value that is not a positive integer is not a policy — it is
        # garbage.  Normalising it to NULL restores the legacy
        # (unlimited / never expires) behaviour instead of letting a
        # corrupt number silently shrink or block capacity.  Only
        # strictly-positive integers survive; every other shape
        # (0, negative) becomes NULL.
        conn.execute(
            "UPDATE tasks SET max_executions = NULL "
            "WHERE max_executions IS NOT NULL AND max_executions <= 0"
        )
        conn.execute(
            "UPDATE tasks SET reservation_minutes = NULL "
            "WHERE reservation_minutes IS NOT NULL "
            "AND reservation_minutes <= 0"
        )

        # ── Safe delete (owner delete keeps financial history) ──────
        # Additive column: a task with execution/funding/ledger rows is
        # hidden (deleted_at + archived_at) instead of physically
        # removed, so audit rows and pending reviews survive the delete.
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN deleted_at TIMESTAMP"
            )
        except sqlite3.OperationalError:
            pass  # column already exists



        # ── Authoritative atomic task reward (MT-ADMIN-13) ─────────
        # Additive migration: ``reward_units`` stores the reward in
        # exact USDT atomic units (1 USDT = 100,000,000) and is the
        # value settlement reads.  ``tasks.reward`` keeps its existing
        # whole-USDT meaning untouched.
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN reward_units INTEGER"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        # Backfill every not-yet-populated row exactly once:
        # reward_units = reward * USDT_SCALE in Python integer
        # arithmetic.  SQLite is never asked to multiply: its integer
        # arithmetic silently promotes to REAL on overflow, which
        # would store float money.  Only rows still NULL are touched,
        # so re-running init_db() can never re-multiply a populated
        # value.  A non-integer or out-of-int64 reward stays NULL —
        # settlement's validation then rejects such a row exactly as
        # it did before this migration (no corruption, no guesswork).
        for row in conn.execute(
            "SELECT id, reward FROM tasks WHERE reward_units IS NULL"
        ).fetchall():
            reward = row["reward"]
            if not isinstance(reward, int) or isinstance(reward, bool):
                continue  # corrupt/legacy junk: left NULL on purpose
            units = reward * wallet.USDT_SCALE
            if units < _SQLITE_INT64_MIN or units > _SQLITE_INT64_MAX:
                logger.warning(
                    "task %s: reward %s overflows INTEGER atomic units; "
                    "reward_units left NULL",
                    row["id"], reward,
                )
                continue
            conn.execute(
                "UPDATE tasks SET reward_units = ? WHERE id = ?",
                (units, row["id"]),
            )

        # ── Advertiser commission snapshot (MT-ADMIN-16) ──────────
        # Additive migration: ``commission_units`` is the EXACT atomic
        # advertiser commission resolved from the platform setting
        # ``advertiser_commission`` at task CREATION time — an integer
        # snapshot written once and never recomputed (an admin setting
        # change never alters an already-created task).  Rows created
        # before this column stay NULL: their commission was never
        # resolved, and inventing one here would rewrite history.
        try:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN commission_units INTEGER"
            )
        except sqlite3.OperationalError:
            pass  # column already exists

        # ── Pause / archive columns (MT-ADMIN-36) ────────────────
        # ``paused`` lets an admin temporarily stop new assignments for a
        # task while keeping existing claims, cycles and financial
        # records untouched.  ``archived_at`` soft-deletes a task (hide
        # it from lists) instead of hard-deleting when dependencies make
        # a real delete unsafe.
        try:
            conn.execute("ALTER TABLE tasks ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # column already exists
        try:
            conn.execute("ALTER TABLE tasks ADD COLUMN archived_at TIMESTAMP")
        except sqlite3.OperationalError:
            pass  # column already exists

        # ── Admin audit log (MT-ADMIN-36) ────────────────────────
        # Append-only record of admin task-management actions: who did
        # what, when, on which target, and which fields changed.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id INTEGER NOT NULL,
                field_changes TEXT,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_admin_audit_log_admin
            ON admin_audit_log (admin_id, id DESC)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_admin_audit_log_target
            ON admin_audit_log (target_type, target_id, id DESC)
        """)

        # ── User task state table ────────────────────────────────
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_tasks (
                user_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                started_at TIMESTAMP,
                completed_at TIMESTAMP,
                -- MT-TASK-28: the deadline of the CURRENT reservation,
                -- computed from the task's reservation_minutes policy
                -- and the persisted start instant.  NULL means "no
                -- deadline" (a legacy task, or a cycle that is not
                -- holding a reservation).
                reserved_until TIMESTAMP,
                PRIMARY KEY (user_id, task_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (task_id) REFERENCES tasks(id)
            )
        """)
        # Migration: the per-cycle reservation deadline (MT-TASK-28).
        # Additive and NULLable — existing rows keep NULL, i.e. "never
        # expires", exactly as before the column existed.
        try:
            conn.execute(
                "ALTER TABLE user_tasks ADD COLUMN reserved_until TIMESTAMP"
            )
        except sqlite3.OperationalError:
            pass  # column already exists

        # MT-TASK-28: per-start reservation deadline.  Additive and
        # idempotent; a fresh column leaves existing rows NULL, which
        # the timeout backfill below then resolves for STARTED cycles.
        if not _has_column(conn, "user_tasks", "reserved_until"):
            conn.execute(
                "ALTER TABLE user_tasks ADD COLUMN reserved_until TIMESTAMP"
            )

        # ── Execution-window migration (variable timeout, advertiser
        # choice in [10, 1440] minutes, default 30).  Runs here (not
        # with the tasks migrations) because user_tasks only exists
        # above.  Local import: task_capacity imports this module at
        # its top.  Two idempotent passes, in order:
        #   1) clamp every legacy OUT-OF-RANGE task policy into the
        #      current bounds (NULL = unset stays NULL; an in-range
        #      value never moves — no production meaning is invented);
        #   2) backfill every STARTED cycle with NO deadline to
        #      started_at + ITS OWN task's effective window (the same
        #      python-ISO shape reservation_deadline() writes, so the
        #      sweep's string comparison matches).
        # An EXISTING STARTED deadline is never rewritten here: the
        # moment it was anchored at start is committed, so neither a
        # service restart (re-running init_db) nor a later change to
        # the task's policy may extend or shorten it.  Only missing
        # (NULL) attempt deadlines are filled, and only out-of-range
        # TASK policies are normalized — never the attempts they
        # belong to.  Re-running init_db is therefore a no-op for
        # every row that already has a deadline.
        from task_capacity import (
            DEFAULT_RESERVATION_MINUTES,
            RESERVATION_MINUTES_MIN,
            RESERVATION_MINUTES_MAX,
        )

        def _effective_minutes(policy: object) -> int:
            """Unset/garbage → the 30 default; else clamp into
            [10, 1440] — the SAME rule reservation_deadline() uses."""
            if isinstance(policy, bool) or not isinstance(policy, int):
                return DEFAULT_RESERVATION_MINUTES
            return max(
                RESERVATION_MINUTES_MIN,
                min(RESERVATION_MINUTES_MAX, policy),
            )

        # Pass 1 — clamp legacy policies into the current bounds.
        conn.execute(
            "UPDATE tasks SET reservation_minutes = CASE "
            "WHEN reservation_minutes < ? THEN ? "
            "WHEN reservation_minutes > ? THEN ? END "
            "WHERE reservation_minutes IS NOT NULL "
            "AND (reservation_minutes < ? OR reservation_minutes > ?)",
            (
                RESERVATION_MINUTES_MIN, RESERVATION_MINUTES_MIN,
                RESERVATION_MINUTES_MAX, RESERVATION_MINUTES_MAX,
                RESERVATION_MINUTES_MIN, RESERVATION_MINUTES_MAX,
            ),
        )

        # Pass 2 — backfill missing STARTED deadlines per task.
        stale_starts = conn.execute(
            "SELECT ut.user_id, ut.task_id, ut.started_at, "
            "       t.reservation_minutes AS policy "
            "FROM user_tasks ut LEFT JOIN tasks t ON t.id = ut.task_id "
            "WHERE ut.status = ? AND ut.reserved_until IS NULL",
            (USER_TASK_STATUS_STARTED,),
        ).fetchall()
        for stale in stale_starts:
            started_text = stale["started_at"]
            try:
                started = datetime.fromisoformat(str(started_text))
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                started = datetime.now(timezone.utc)
            deadline = (
                started
                + timedelta(minutes=_effective_minutes(stale["policy"]))
            ).isoformat()
            conn.execute(
                "UPDATE user_tasks SET reserved_until = ? "
                "WHERE user_id = ? AND task_id = ? AND status = ? "
                "AND reserved_until IS NULL",
                (
                    deadline,
                    stale["user_id"],
                    stale["task_id"],
                    USER_TASK_STATUS_STARTED,
                ),
            )

        # Deliberately NO pass 3: an existing STARTED deadline is
        # immutable.  Re-anchoring it to started_at + the CURRENT task
        # policy would silently extend or shorten a started attempt on
        # every service restart or every policy change.  Only rows
        # still missing a deadline (pass 2) and out-of-range TASK
        # policies (pass 1) are normalized.

        # ── Task funding record (roadmap 4: advertiser funding) ────
        # One row per funded task — the immutable per-task funding
        # amounts actually charged from the advertiser's wallet inside
        # the creation transaction.  ``task_id`` is the PRIMARY KEY, so
        # the database itself makes "charged twice for one task"
        # impossible: the second insert fails and the whole funding
        # transaction rolls back.  The CHECK constraint pins
        # ``total_units = reward_units + commission_units`` (the
        # advertiser's total cost is worker reward + the immutable
        # commission snapshot — never recomputed from the live
        # setting).  Additive CREATE IF NOT EXISTS: pre-existing
        # databases gain the table on the next init_db(), existing
        # unfunded tasks simply have no row (funding was deferred for
        # them at creation time — nothing is invented retroactively).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_funding (
                task_id INTEGER PRIMARY KEY,
                advertiser_id INTEGER NOT NULL,
                reward_units INTEGER NOT NULL,
                commission_units INTEGER NOT NULL,
                total_units INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CHECK (reward_units >= 0),
                CHECK (commission_units >= 0),
                CHECK (total_units >= 0),
                CHECK (total_units = reward_units + commission_units),
                FOREIGN KEY (task_id) REFERENCES tasks(id)
                    ON DELETE CASCADE,
                FOREIGN KEY (advertiser_id) REFERENCES users(user_id)
            )
        """)

        # ── Task submissions / attempts table (MT-TASK-04) ──────────
        # Auditable history of verification attempts.  Deliberately
        # separate from user_tasks (which keeps only the current cycle):
        #   status: submitted → passed | failed | error  (terminal)
        #   (user_id, task_id) is the user_tasks identity; together with
        #   idempotency_key it forms the database-enforced uniqueness
        #   unit so a repeated key can never create a second record.
        # Timestamps follow the repository convention (TIMESTAMP /
        # CURRENT_TIMESTAMP, UTC); no REAL columns anywhere.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_submissions (
                submission_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                attempt_number INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'submitted'
                    CHECK (status IN
                        ('submitted', 'passed', 'failed', 'error')),
                idempotency_key TEXT NOT NULL,
                verification_reason TEXT,
                submitted_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (task_id) REFERENCES tasks(id),
                UNIQUE (user_id, task_id, idempotency_key)
            )
        """)
        # History lookups per user/task, oldest first.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_task_submissions_user_task
            ON task_submissions (user_id, task_id, submission_id)
        """)

        # ── Buyer-approval columns for paid referral claims (MT-TASK-06).
        # Smallest additive change possible: approval state lives at the
        # SUBMISSION layer (never on user_tasks), and the existing
        # submission `status` vocabulary stays exactly the four MT-TASK-04
        # states — a claim is 'submitted' while approval is pending.
        #   approval_status      NULL (not approval-gated) |
        #                       'pending' | 'approved' | 'rejected'
        #   approver_user_id     server-authorized decider (on decision)
        #   approval_decided_at  decision timestamp (on decision)
        # Legacy/non-referral rows keep NULL in all three.
        try:
            conn.execute(
                "ALTER TABLE task_submissions ADD COLUMN approval_status TEXT"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        try:
            conn.execute(
                "ALTER TABLE task_submissions ADD COLUMN approver_user_id INTEGER"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        try:
            conn.execute(
                "ALTER TABLE task_submissions ADD COLUMN approval_decided_at TIMESTAMP"
            )
        except sqlite3.OperationalError:
            pass  # column already exists

        # ── Manual/social-proof reference (MT-TASK-15). ────────────
        # Smallest additive change possible: a bounded text/URL proof
        # reference for the manual proof task family.  NULL for every
        # non-manual submission (legacy rows included); read/written
        # ONLY through TaskSubmissionStore, and never trusted for
        # identity, authorization, reward, task or user identity.
        try:
            conn.execute(
                "ALTER TABLE task_submissions ADD COLUMN proof_ref TEXT"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        # Buyer view: pending claims of one task, oldest first.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_task_submissions_pending_approval
            ON task_submissions (task_id, approval_status, submission_id)
        """)

        # ── Wallet / ledger / withdrawal schema (MT-1) ─────────────
        # Additive migration only: no existing table or row is touched.
        # Money is stored as INTEGER units only — no REAL, no floats:
        #     1 USDT = 100,000,000 wallet units
        #     1 EGP  = 100 minor units
        # USDT is the wallet currency; EGP is display/conversion only.

        # One wallet row per user; created lazily by future wallet logic
        # (no backfill of existing users here).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS wallets (
                user_id INTEGER PRIMARY KEY,
                available_units INTEGER NOT NULL DEFAULT 0
                    CHECK (available_units >= 0),
                held_units INTEGER NOT NULL DEFAULT 0
                    CHECK (held_units >= 0),
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)

        # Append-only ledger.  entry_type fully determines both deltas
        # (machine-checked below), and duplicates are blocked per
        # (reference_type, reference_id, entry_type) and per idempotency key.
        # Append-only write discipline itself is enforced by the future
        # Ledger service — the schema intentionally adds no triggers.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                entry_type TEXT NOT NULL CHECK (entry_type IN (
                    'credit', 'debit', 'hold', 'release', 'settlement')),
                amount_units INTEGER NOT NULL CHECK (amount_units > 0),
                available_delta INTEGER NOT NULL,
                held_delta INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'USDT'
                    CHECK (currency = 'USDT'),
                reference_type TEXT NOT NULL CHECK (reference_type IN (
                    'withdrawal', 'task', 'referral', 'deposit',
                    'admin_credit', 'adjustment')),
                reference_id TEXT NOT NULL,
                idempotency_key TEXT,
                actor_user_id INTEGER,
                rate_usdt_egp TEXT,
                metadata TEXT,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (actor_user_id) REFERENCES users(user_id),
                CHECK (
                    (entry_type = 'credit'
                        AND available_delta = amount_units
                        AND held_delta = 0)
                    OR (entry_type = 'debit'
                        AND available_delta = -amount_units
                        AND held_delta = 0)
                    OR (entry_type = 'hold'
                        AND available_delta = -amount_units
                        AND held_delta = amount_units)
                    OR (entry_type = 'release'
                        AND available_delta = amount_units
                        AND held_delta = -amount_units)
                    OR (entry_type = 'settlement'
                        AND available_delta = 0
                        AND held_delta = -amount_units)
                ),
                UNIQUE (reference_type, reference_id, entry_type)
            )
        """)
        # Idempotency: one ledger entry per external event key.
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_ledger_idempotency_key
            ON ledger (idempotency_key)
            WHERE idempotency_key IS NOT NULL
        """)
        # Audit/history access path per user, newest first.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_ledger_user
            ON ledger (user_id, id DESC)
        """)

        # Withdrawal requests: amounts in integer minor units, rates pinned
        # as canonical TEXT decimal strings (never REAL).  rate_usdt_egp may
        # be NULL for Vodafone Cash exactly as the existing withdrawal rules
        # define it; wallet_rate_usdt_egp is always required.
        # MT-ADMIN-19 additive facts (nullable at schema level — SQLite
        # cannot ADD a NOT NULL column without a default, and legacy rows
        # legitimately have none; future withdrawal code populates them):
        #   wallet_debit_units  INTEGER — exact USDT atomic units
        #       (1 USDT = 100,000,000) that a future service will
        #       reserve/settle from the wallet: the wallet/ledger
        #       financial authority.  NULL on legacy rows is NOT zero and
        #       is never derived from the amount/fee columns here.
        #   user_destination  TEXT — the USER's own payout destination
        #       (crypto address or cash-provider phone number), never
        #       payment_methods.destination (the platform destination)
        #       and never logged raw.
        #   rejected_at / completed_at  TIMESTAMP — status-transition
        #       audit stamps, NULL until the matching transition happens.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS withdrawal_requests (
                request_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                method TEXT NOT NULL CHECK (method IN (
                    'vodafone_cash', 'usdt_bep20')),
                amount_egp_minor INTEGER NOT NULL
                    CHECK (amount_egp_minor > 0),
                fee_egp_minor INTEGER NOT NULL CHECK (fee_egp_minor >= 0),
                amount_native_minor INTEGER NOT NULL
                    CHECK (amount_native_minor > 0),
                fee_native_minor INTEGER NOT NULL
                    CHECK (fee_native_minor >= 0),
                native_unit TEXT NOT NULL CHECK (native_unit IN ('EGP', 'USDT')),
                rate_usdt_egp TEXT,
                wallet_rate_usdt_egp TEXT NOT NULL,
                rate_captured_at TIMESTAMP NOT NULL,
                rate_provider TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN (
                    'pending', 'rejected', 'completed')),
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                payment_method_id INTEGER REFERENCES payment_methods(id),
                pm_display_name TEXT,
                pm_category TEXT,
                pm_asset TEXT,
                pm_network TEXT,
                pm_provider TEXT,
                pm_destination TEXT,
                wallet_debit_units INTEGER,
                user_destination TEXT,
                rejected_at TIMESTAMP,
                completed_at TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        # Cooldown lookup (rule: one request per user per 24 hours).
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_withdrawals_user_created
            ON withdrawal_requests (user_id, created_at DESC)
        """)
        # At most one pending (open hold) withdrawal per user.
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_withdrawals_one_pending
            ON withdrawal_requests (user_id)
            WHERE status = 'pending'
        """)

        # ── Withdrawal ↔ payment-method linkage (MT-ADMIN-10) ───────
        # Additive migration only: seven NULLABLE columns on
        # withdrawal_requests.  payment_method_id is a real FK to
        # payment_methods(id) (SQLite allows the inline REFERENCES
        # clause in ADD COLUMN because the default value is NULL);
        # the pm_* columns snapshot the linked method's display
        # fields at request time.  Existing rows and every
        # pre-existing column — including the method CHECK and the
        # native_unit policy — are untouched.  Re-running init_db on
        # an already-migrated database is a harmless no-op.
        for _linkage_column in (
            "payment_method_id INTEGER REFERENCES payment_methods(id)",
            "pm_display_name TEXT",
            "pm_category TEXT",
            "pm_asset TEXT",
            "pm_network TEXT",
            "pm_provider TEXT",
            "pm_destination TEXT",
        ):
            try:
                conn.execute(
                    "ALTER TABLE withdrawal_requests ADD COLUMN "
                    + _linkage_column
                )
            except sqlite3.OperationalError:
                pass  # column already exists

        # ── Withdrawal financial facts + user destination (MT-ADMIN-19) ──
        # Additive migration only: four NULLABLE columns on
        # withdrawal_requests.  wallet_debit_units is INTEGER (USDT
        # atomic units — never REAL, no default invented: SQLite cannot
        # ADD a NOT NULL column without one, and a fake default would
        # pretend legacy rows carry a debit amount).  user_destination
        # is the USER's payout destination, deliberately distinct from
        # payment_methods.destination.  rejected_at/completed_at are
        # status-transition stamps.  Legacy rows keep NULL in all four;
        # no existing column, CHECK, index or row is touched, and
        # re-running init_db on an already-migrated database is a
        # harmless no-op.
        for _facts_column in (
            "wallet_debit_units INTEGER",
            "user_destination TEXT",
            "rejected_at TIMESTAMP",
            "completed_at TIMESTAMP",
        ):
            try:
                conn.execute(
                    "ALTER TABLE withdrawal_requests ADD COLUMN "
                    + _facts_column
                )
            except sqlite3.OperationalError:
                pass  # column already exists

        # ── Linked social accounts (SA-YT-01) ────────────────────────
        # Additive migration only: a brand-new table — no existing table
        # or row is touched.  The stable provider identity (YouTube: the
        # channel id) is the link identity, never a display name.
        # OAuth tokens live here only in encrypted form (see
        # social_accounts.TokenCipher); no client secrets, no passwords.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS social_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                provider TEXT NOT NULL,
                provider_user_id TEXT NOT NULL,
                username TEXT,
                display_name TEXT,
                status TEXT NOT NULL DEFAULT 'linked'
                    CHECK (status IN ('linked', 'revoked')),
                access_token_encrypted TEXT,
                refresh_token_encrypted TEXT,
                token_expires_at TIMESTAMP,
                scopes TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_verified_at TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        # A YouTube channel belongs to at most one Telegram account.
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_social_accounts_provider_user
            ON social_accounts (provider, provider_user_id)
        """)
        # One active link per (user, provider): no duplicate YouTube links.
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_social_accounts_user_provider
            ON social_accounts (user_id, provider)
            WHERE status = 'linked'
        """)

        # ── Administrative administrators (MT-ADMIN-37) ─────────────
        # Additive migration only: brand-new table.  THE persistent
        # admin registry the Control Center's admins module manages;
        # config.is_admin() consults it (via db.is_admin_user) after
        # the configured bootstrap list — the SAME union this module's
        # list surface renders.
        #   user_id   Telegram numeric id — the ONLY identity key
        #   active    1 = current administrator; removal is a soft
        #             state flip so audit history is never destroyed
        #   added_by  the administrator id that added this record
        #             (NULL = configured/bootstrap record)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_users (
                user_id INTEGER PRIMARY KEY,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                added_by INTEGER
            )
        """)
        # Deterministic, idempotent bootstrap: every configured
        # config.ADMINS id gets its authoritative row AND an active
        # state (INSERT OR IGNORE + UPDATE — repeated init_db() runs
        # can never duplicate a record, and a configured admin is
        # always active after initialization).  A configured admin
        # would stay authorized even if this sync were skipped,
        # because config.is_admin checks the configured list FIRST.
        for bootstrap_id in ADMINS:
            conn.execute(
                "INSERT OR IGNORE INTO admin_users "
                "(user_id, active, added_by) VALUES (?, 1, NULL)",
                (bootstrap_id,),
            )
            conn.execute(
                "UPDATE admin_users SET active = 1 WHERE user_id = ?",
                (bootstrap_id,),
            )

        # ── Admin broadcast (MT-ADMIN-38) ─────────────────────────
        # Additive migration only: brand-new table (idempotent
        # CREATE TABLE IF NOT EXISTS — pre-existing databases upgrade
        # in place, nothing is dropped or rewritten, no financial
        # schema is touched).  The Control Center's broadcast module
        # persists its ENTIRE state here: draft ownership, bounded
        # message, explicit status, timestamps and the completion
        # counts.  The atomic draft→sending UPDATE is the
        # duplicate-send authority (see the store operations above).
        #   admin_user_id  the authorized actor (NOT FK'd to
        #                  admin_users: authorization is decided by
        #                  config.is_admin at write time and this is
        #                  not a user registry)
        #   message        '' while composing; bounded by Telegram's
        #                  4096-char text limit (CHECK below)
        #   status         'draft' | 'sending' | 'completed' |
        #                  'cancelled' (explicit CHECK constraint)
        #   recipient/success/failure_count  stamped by the winning
        #                  pass (S + F = N by construction)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS broadcasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_user_id INTEGER NOT NULL,
                message TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft'
                    CHECK (status IN (
                        'draft', 'sending', 'completed', 'cancelled'
                    )),
                recipient_count INTEGER,
                success_count INTEGER NOT NULL DEFAULT 0,
                failure_count INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                confirmed_at TIMESTAMP,
                completed_at TIMESTAMP,
                CHECK (length(message) <= 4096)
            )
        """)
        # At most ONE open draft per administrator — the same partial
        # -index pattern as admin_task_drafts, so confirm/cancel
        # payloads need no identifier (and never the message body).
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_broadcasts_open
            ON broadcasts (admin_user_id) WHERE status = 'draft'
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS ix_broadcasts_admin
            ON broadcasts (admin_user_id, id)
        """)

        # ── Admin notification linkage (MT-ADMIN-03) ───────────────
        # Additive migration only: a brand-new table.  Persists the
        # association between a server-side operation (e.g. a manual
        # proof claim) and the Telegram admin message that was sent
        # for it, so untrusted callback data can always be resolved
        # back to server-side state.  No in-memory operation state.
        # Deliberately generic (operation_type + operation_id): the
        # table does not FK to task_submissions so future operation
        # families can reuse it without schema changes.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operation_type TEXT NOT NULL,
                operation_id INTEGER NOT NULL,
                admin_chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Exactly ONE notification message per operation per admin
        # chat — the notification path is idempotent under replay.
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_admin_notifications_op_chat
            ON admin_notifications (operation_type, operation_id, admin_chat_id)
        """)

        # ── Admin task-creation drafts (MT-ADMIN-05) ──────────────
        # Additive migration only: a brand-new table.  The /addtask
        # wizard persists its current step + payload JSON here so a
        # draft survives bot restarts, handler recreation and process
        # failures between steps — there is no in-memory wizard state
        # anywhere.  A draft belongs to exactly one admin (every read/
        # write is filtered by admin_user_id) and at most ONE draft per
        # admin can be open at a time (partial unique index below).
        #   status          'open' (being edited) | 'published'
        #                   (a task was created from it; the confirm
        #                   CAS below makes replays idempotent)
        #   published_task_id  the tasks row created on publish
        # Cancelling simply deletes the draft row.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_task_drafts (
                draft_id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_user_id INTEGER NOT NULL,
                step TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'published')),
                payload_json TEXT NOT NULL,
                published_task_id INTEGER,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_admin_task_drafts_open
            ON admin_task_drafts (admin_user_id) WHERE status = 'open'
        """)

        # ── User task requests (Mini App «إضافة مهمة») ────────────
        # A user-proposed task that has NOT been published yet:
        # additive CREATE TABLE IF NOT EXISTS — no existing table or
        # row is touched, and pending requests live ONLY here (never
        # in `tasks`), so a request can never appear in the public
        # catalog before an admin approves it.
        #   status  'pending'           — قيد المراجعة (awaiting admin)
        #           'approved'          — published (published_task_id set)
        #           'rejected'          — مرفوضة (decision_reason set)
        #           'changes_requested' — تحتاج إلى تعديل (user may edit
        #                                 + resubmit → back to pending)
        #   payload_json    the validated proposal (title, description,
        #                   provider, action, target_ref, reward_units)
        #   history_json    append-only audit events (submitted, admin
        #                   edits with the previous payload snapshot,
        #                   decisions, resubmissions)
        #   decided_by / decided_at / decision_reason — admin decision
        #   published_task_id  the `tasks` row created on approve
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_task_requests (
                request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN
                        ('pending', 'approved', 'rejected',
                         'changes_requested')),
                payload_json TEXT NOT NULL,
                history_json TEXT NOT NULL DEFAULT '[]',
                decision_reason TEXT,
                decided_by INTEGER,
                decided_at TIMESTAMP,
                published_task_id INTEGER,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (published_task_id) REFERENCES tasks(id)
            )
        """)
        # Admin queue: pending requests oldest first.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_user_task_requests_status
            ON user_task_requests (status, request_id)
        """)
        # A user's own requests, newest first.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_user_task_requests_user
            ON user_task_requests (user_id, request_id)
        """)

        # ── Persistent Telegram user support (MT-ADMIN-06) ─────────
        # Additive migration only: brand-new tables.  A support
        # inquiry is ONE active conversation between one Telegram user
        # and the admins; every message is stored forever, the user's
        # in-progress category selection and the admin's reply context
        # also live here.  There is NO in-memory conversation state
        # anywhere, so a bot restart keeps inquiries, messages,
        # status, admin/user linkage and pending reply context.
        #   status  'open' (active) | 'closed' (terminal)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS support_inquiries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'closed')),
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # DB-enforced one active inquiry per user: closed inquiries do
        # not count, so a user may always start one new thread later.
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_support_inquiries_active_user
            ON support_inquiries (user_id) WHERE status != 'closed'
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS ix_support_inquiries_status
            ON support_inquiries (status, id)
        """)
        # Every support message is stored exactly once, in order.
        #   sender_type   'user' | 'admin'
        #   source_message_id  the Telegram message id of the sender's
        #                   private chat — NULL for synthetic rows;
        #                   the UNIQUE index below makes a replayed
        #                   Telegram update insert nothing twice
        #   delivered_at  admin→user delivery marker (NULL = preserved
        #                 but NOT delivered yet — never faked)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS support_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                inquiry_id INTEGER NOT NULL
                    REFERENCES support_inquiries(id) ON DELETE CASCADE,
                sender_type TEXT NOT NULL
                    CHECK (sender_type IN ('user', 'admin')),
                sender_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                source_message_id INTEGER,
                delivered_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS ix_support_messages_inquiry
            ON support_messages (inquiry_id, id)
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_support_messages_source
            ON support_messages
                (sender_type, sender_id, source_message_id)
            WHERE source_message_id IS NOT NULL
        """)
        # User-side flow state: /support → category → message.  Lives
        # in SQLite (not handler memory) so the flow survives restart.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS support_user_states (
                user_id INTEGER PRIMARY KEY,
                category TEXT NOT NULL,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Admin reply context: WHICH inquiry an admin is answering.
        # One active context per admin, resolved from DB by admin id +
        # private chat id — never from client-provided data.  Closing
        # an inquiry deletes the contexts that point at it.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS support_reply_contexts (
                admin_user_id INTEGER PRIMARY KEY,
                admin_chat_id INTEGER NOT NULL,
                inquiry_id INTEGER NOT NULL
                    REFERENCES support_inquiries(id) ON DELETE CASCADE,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # ── Dynamic payment methods (MT-ADMIN-08) ─────────────────
        # Additive migration only: a brand-new table.  Admin-defined
        # payout destinations — provider, network, asset and the
        # destination itself are FREE-FORM TEXT so a new exchange,
        # chain or cash provider never needs a migration.  Only
        # category is a closed taxonomy (crypto | cash: the two
        # payment concepts), never a provider/network list.
        #   is_active     admin toggle (0/1); inactive = hidden from
        #                 users but preserved
        #   sort_order    display ordering (defaults to insertion
        #                 order; see payment_method_store)
        #   created_by / updated_by   admin audit columns (no FK: an
        #                 admin may not have a users row yet)
        # NO provider addresses are seeded here — addresses are
        # runtime admin configuration, never source constants.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payment_methods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL
                    CHECK (category IN ('crypto', 'cash')),
                display_name TEXT NOT NULL,
                asset TEXT NOT NULL,
                network TEXT,
                provider TEXT NOT NULL,
                destination TEXT NOT NULL,
                instructions TEXT,
                is_active INTEGER NOT NULL DEFAULT 1
                    CHECK (is_active IN (0, 1)),
                deposits_enabled INTEGER NOT NULL DEFAULT 0
                    CHECK (deposits_enabled IN (0, 1)),
                min_deposit_units INTEGER
                    CHECK (
                        min_deposit_units IS NULL
                        OR min_deposit_units > 0
                    ),
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_by INTEGER,
                updated_by INTEGER,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # ── Deposit availability (MT-ADMIN-28) ──────────────────────
        # Additive migration only: ONE new column on payment_methods.
        # `category` is the crypto/cash payment concept and is NOT
        # overloaded — deposit availability is its own explicit flag,
        # defaulting to 0 so NO existing method silently becomes a
        # deposit method.  Existing rows/columns and every pre-existing
        # CHECK are untouched; re-running init_db is a harmless no-op.
        try:
            conn.execute(
                "ALTER TABLE payment_methods ADD COLUMN "
                "deposits_enabled INTEGER NOT NULL DEFAULT 0 "
                "CHECK (deposits_enabled IN (0, 1))"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        # ── Per-method deposit minimum (additive migration) ────────
        # Atomic units of the method's OWN asset (the asset_units
        # registry is the only scale source: USDT 8 dp, EGP 2 dp).
        # NULL = not configured = deposits fail closed (no default,
        # no backfill — an admin sets it through the official admin
        # flow).  Same idempotent ALTER pattern as deposits_enabled;
        # re-running init_db is a harmless no-op.
        try:
            conn.execute(
                "ALTER TABLE payment_methods ADD COLUMN "
                "min_deposit_units INTEGER "
                "CHECK (min_deposit_units IS NULL "
                "OR min_deposit_units > 0)"
            )
        except sqlite3.OperationalError:
            pass  # column already exists
        # Deterministic display order (sort_order ASC, id ASC).
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_payment_methods_order
            ON payment_methods (sort_order, id)
        """)

        # ── User deposit intents (MT-ADMIN-28) ──────────────────────
        # Additive migration only: a brand-new table — no existing
        # table, column or row is touched.  This is the deposit
        # REQUEST/instruction record only: creating a row never moves
        # money.  amount_units is integer ATOMIC UNITS OF pm_asset at
        # that asset's registered scale (the asset_units registry is
        # the only scale source — USDT 8 dp, EGP 2 dp): an EGP-method
        # request stores EGP cents (50 EGP -> 5000), a USDT request
        # USDT atomic units.  Never REAL, never 2-decimal accounting;
        # the column itself and its CHECK are unchanged.  status starts at
        # 'pending' (unverified) from the user flow and may only
        # become 'credited'/'rejected' through a future authoritative
        # verification event — no such source exists yet.  The pm_*
        # columns snapshot the configured method's user-relevant facts
        # (including the PLATFORM deposit destination) at request time
        # so later admin edits never rewrite historical instructions.
        # external_tx_id is the future idempotency key: NULL now —
        # never fabricated — with a partial UNIQUE index so one
        # external transaction can never be credited twice.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS deposit_requests (
                request_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                payment_method_id INTEGER NOT NULL,
                amount_units INTEGER NOT NULL CHECK (amount_units > 0),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'credited', 'rejected')),
                pm_display_name TEXT NOT NULL,
                pm_asset TEXT NOT NULL,
                pm_network TEXT,
                pm_provider TEXT NOT NULL,
                pm_destination TEXT NOT NULL,
                external_tx_id TEXT,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (payment_method_id) REFERENCES payment_methods(id)
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_deposit_requests_tx
            ON deposit_requests (external_tx_id)
            WHERE external_tx_id IS NOT NULL
        """)

        # ── Deposit rate snapshots + precomputed credit ─────────────
        # Additive, idempotent migration (the deposit store's contract
        # test test_60_init_db_migrates_a_preexisting_database pins
        # this exact shape).  For an EGP method the creation-time
        # validated quote is FROZEN into the row (wallet_rate_usdt_egp
        # canonical TEXT — never REAL, rate_provider from the approved
        # allowlist, rate_captured_at a tz-aware ISO instant) together
        # with credited_usdt_units (exact USDT atomic INTEGER,
        # Decimal/ROUND_CEILING).  All four are NULLABLE and stay NULL
        # for USDT methods and for every LEGACY row: a legacy row is
        # NEVER assigned a fabricated or current rate here — the
        # verification boundary refuses it fail-closed instead, and no
        # amount is ever recomputed or backfilled.  Column presence is
        # checked via PRAGMA before ALTER, one column at a time, so a
        # real failure surfaces instead of being swallowed.
        for _deposit_snapshot_column in (
            "wallet_rate_usdt_egp TEXT",
            "rate_provider TEXT",
            "rate_captured_at TIMESTAMP",
            "credited_usdt_units INTEGER",
        ):
            if not _has_column(
                conn, "deposit_requests",
                _deposit_snapshot_column.split()[0],
            ):
                conn.execute(
                    "ALTER TABLE deposit_requests ADD COLUMN "
                    + _deposit_snapshot_column
                )

        # ── Manual deposit proof evidence (MT-ADMIN-31) ──────────────
        # Additive migration only: a brand-new EVIDENCE table — no
        # existing table, column, row, financial CHECK constraint or
        # unique index is touched.  A proof row associates an
        # admin-reviewable screenshot reference with a deposit
        # REQUEST; it is never a financial fact: submitting a proof
        # never changes deposit_requests.status (still exactly
        # pending/credited/rejected) and no credit path exists here.
        # storage_key is a server-generated relative filename — image
        # bytes live on disk (never in SQLite) and client filenames
        # are never stored.  The partial UNIQUE index allows at most
        # ONE pending-review proof per request, so a repeat upload is
        # a deterministic business response while a reviewed proof
        # (approved/rejected evidence) is never overwritten or
        # deleted.  reviewed_by/reviewed_at record WHO decided and
        # WHEN; review_note optionally records a safe reason.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS deposit_proofs (
                proof_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                storage_key TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
                width INTEGER,
                height INTEGER,
                status TEXT NOT NULL DEFAULT 'pending_review'
                    CHECK (status IN
                        ('pending_review', 'approved', 'rejected')),
                review_note TEXT,
                reviewed_by INTEGER,
                reviewed_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (request_id)
                    REFERENCES deposit_requests(request_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_deposit_proofs_pending
            ON deposit_proofs (request_id)
            WHERE status = 'pending_review'
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_deposit_proofs_status
            ON deposit_proofs (status, created_at)
        """)

        # ── Cross-account evidence fingerprint index (Sybil guard) ────
        # A SHA-256 of the evidence BYTES (never the file itself — the
        # image lives on disk) recorded against the submitting account.
        # Its only job is to prove that the same screenshot was never
        # submitted by a DIFFERENT Telegram account, which is the
        # multi-account fraud shape this platform can actually observe
        # server-side.  The same user may legitimately re-submit the
        # same image (retries, a second deposit request), so the rule is
        # enforced in proof_content_index.claim() — not by a UNIQUE
        # constraint that would also punish the owner.  Rows are
        # append-only: the FIRST account to submit a given image owns
        # the record, and nothing here ever credits, debits or decides.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS proof_content_index (
                content_sha256 TEXT PRIMARY KEY,
                kind TEXT NOT NULL
                    CHECK (kind IN ('deposit', 'task')),
                user_id INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_proof_content_index_user
            ON proof_content_index (user_id, created_at)
        """)

        # ── Admin platform settings (MT-ADMIN-15) ─────────────────
        # Additive migration only: a brand-new table — no existing
        # table, column or row is touched, and no financial data is
        # rewritten.  The platform's genuinely mutable business knobs
        # (minimum withdrawal, minimum deposit, withdrawal fee,
        # advertiser commission) become DATA instead of constants:
        #   key      stable string key; the registry of valid keys,
        #            bounds and defaults lives in ``platform_settings``
        #   value    the EXACT integer representation of the setting:
        #            USDT atomic units for the ``*_units`` keys
        #            (1 USDT = 100,000,000 units, 8 dp — sub-cent
        #            values are exact) and integer basis points for
        #            ``advertiser_commission`` (10,000 bp = 100 %).
        #            The ``typeof(value) = 'integer'`` CHECK keeps a
        #            REAL/float out of the table permanently; there is
        #            deliberately no REAL column anywhere in the
        #            schema (money is never a float).
        #   updated_by  acting admin id — same no-FK convention as
        #            payment_methods.created_by / updated_by
        # Re-running init_db on a fresh or an already-migrated database
        # is a harmless no-op (IF NOT EXISTS + INSERT OR IGNORE), and
        # an admin-saved value is never overwritten by a migration.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS platform_settings (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL CHECK (typeof(value) = 'integer'),
                updated_by INTEGER,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # ── MT-ADMIN-26: authoritative manual EGP-per-USDT rate ──────
        # A DEDICATED singleton table — deliberately NOT
        # platform_settings (integer-only by contract: fractional
        # rates have no business there) and no REAL column anywhere.
        #   id          singleton identity: exactly one row, id = 1
        #   rate_usdt_egp  canonical plain-decimal TEXT (rate_quote
        #               contract: "48", "48.5", "48.5001" — never
        #               scientific notation, never a float)
        #   provider    approved source id ("manual" only today)
        #   captured_at server-generated aware UTC ISO-8601 instant
        #               the rate applies from
        #   updated_by  acting admin Telegram id (no-FK convention,
        #               same as payment_methods/platform_settings)
        #   updated_at  server-generated aware UTC ISO-8601 instant of
        #               the last replace
        # Additive + startup-safe: CREATE TABLE IF NOT EXISTS preserves
        # an existing row on every restart; re-running init_db never
        # overwrites the admin's current rate.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS current_rate (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                rate_usdt_egp TEXT NOT NULL,
                provider TEXT NOT NULL,
                captured_at TIMESTAMP NOT NULL,
                updated_by INTEGER NOT NULL,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Adsun rewarded-ad events: one row per VERIFIED reward
        # callback, keyed by a UNIQUE event id (adsun:block:user:ts).
        # Additive + startup-safe (CREATE TABLE IF NOT EXISTS): the
        # insert runs inside the SAME transaction as the wallet credit
        # and the ledger entry, so this table is the dedup authority
        # for "one reward per event" — it survives restarts because
        # the uniqueness lives in SQLite, not in process memory.  No
        # secrets, no ad payloads and no Telegram transport data are
        # ever stored here.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS adsun_reward_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                block_id TEXT NOT NULL,
                reward_timestamp INTEGER NOT NULL,
                amount_units INTEGER NOT NULL CHECK (amount_units > 0),
                status TEXT NOT NULL CHECK (status IN ('credited')),
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_adsun_reward_events_user
            ON adsun_reward_events (user_id, id DESC)
        """)
        # Verified callbacks that arrived while the admin had Adsun
        # rewards switched off.  Kept so that a repeat of the same event
        # is never paid after rewards are switched back on.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS adsun_unrewarded_events (
                event_key TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                block_id TEXT NOT NULL,
                reward_timestamp INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # ── MARKET rewards & airdrop (additive, isolated) ─────────
        # MARKET has its OWN append-only ledger, fully independent of
        # the USDT/EGP wallet + ledger above: no trigger or shared
        # table couples the two systems, and no EGP balance can move
        # from here.  Amounts are whole MARKET units (integers, never
        # REAL).  `actor_user_id` follows the existing no-FK admin
        # convention (current_rate / platform_settings).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                source TEXT NOT NULL CHECK (source IN
                    ('daily', 'task', 'ad', 'adjustment')),
                amount INTEGER NOT NULL CHECK (amount != 0),
                status TEXT NOT NULL DEFAULT 'earned' CHECK (status IN
                    ('earned', 'eligible', 'locked', 'claimable')),
                reference_id TEXT NOT NULL,
                idempotency_key TEXT,
                metadata TEXT,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                UNIQUE (source, reference_id)
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            ux_market_ledger_idempotency_key
            ON market_ledger (idempotency_key)
            WHERE idempotency_key IS NOT NULL
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_market_ledger_user
            ON market_ledger (user_id, id DESC)
        """)
        # One daily reward per user per Cairo calendar day: the PK is
        # the dedup authority (with the ledger idempotency key) that
        # makes repeated/concurrent claims credit exactly once.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_daily_claims (
                user_id INTEGER NOT NULL,
                claim_date TEXT NOT NULL,
                streak_day INTEGER NOT NULL CHECK (streak_day >= 1),
                reward_amount INTEGER NOT NULL CHECK (reward_amount >= 0),
                ledger_id INTEGER,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, claim_date),
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (ledger_id) REFERENCES market_ledger(id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_user_state (
                user_id INTEGER PRIMARY KEY,
                last_claim_date TEXT,
                current_streak INTEGER NOT NULL DEFAULT 0
                    CHECK (current_streak >= 0),
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        """)
        # Ad networks for MARKET Rewards.  Only the NAME of the env
        # var holding the callback secret is stored — never a secret.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_ad_networks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                adapter_key TEXT NOT NULL,
                secret_env TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 0
                    CHECK (enabled IN (0, 1)),
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # One row per initiated/confirmed ad view.  The partial UNIQUE
        # index on (network, provider_tx_id) is the replay authority:
        # one provider transaction can credit at most once, forever.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_ad_views (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                view_uuid TEXT NOT NULL UNIQUE,
                network_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (status IN
                    ('pending', 'credited', 'expired', 'rejected')),
                provider_tx_id TEXT,
                reward_amount INTEGER,
                ledger_id INTEGER,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                expires_at TEXT NOT NULL,
                completed_at TIMESTAMP,
                FOREIGN KEY (network_id) REFERENCES market_ad_networks(id),
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (ledger_id) REFERENCES market_ledger(id)
            )
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            ux_market_ad_views_provider_tx
            ON market_ad_views (network_id, provider_tx_id)
            WHERE provider_tx_id IS NOT NULL
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_market_ad_views_user
            ON market_ad_views (user_id, id DESC)
        """)
        # Actually-collected, withdrawable ad revenue per network —
        # recorded by admins from provider statements.  A view never
        # implies revenue; liquidity is summed ONLY from this table.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_ad_revenue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                network_id INTEGER NOT NULL,
                amount_units INTEGER NOT NULL CHECK (amount_units >= 0),
                note TEXT,
                actor_user_id INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (network_id) REFERENCES market_ad_networks(id)
            )
        """)
        # Distribution batch records (phased airdrop bookkeeping).
        # Recording a batch moves NO balance: per-user allocations
        # live in market_distribution_users and are created only by a
        # future, separately approved distribution mechanism.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_distributions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                total_amount INTEGER NOT NULL CHECK (total_amount > 0),
                status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN
                    ('draft', 'approved', 'completed', 'cancelled')),
                note TEXT,
                actor_user_id INTEGER NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_distribution_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                distribution_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                ledger_id INTEGER,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (distribution_id)
                    REFERENCES market_distributions(id),
                FOREIGN KEY (user_id) REFERENCES users(user_id),
                FOREIGN KEY (ledger_id) REFERENCES market_ledger(id),
                UNIQUE (distribution_id, user_id)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS
            idx_market_distribution_users_user
            ON market_distribution_users (user_id, id DESC)
        """)
        # Small admin-managed key/value store for non-integer MARKET
        # configuration (the airdrop lifecycle status).  Integer
        # amounts live in platform_settings; secrets never live here.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_by INTEGER,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Seed the audited defaults for keys that have no row yet.
        # The key -> default registry is the single source of truth in
        # ``platform_settings``; the import is function-local on purpose
        # so db <-> platform_settings can never become an import cycle
        # (platform_settings imports db at module level for its
        # connection/transaction helpers).
        from platform_settings import ensure_default_settings
        ensure_default_settings(conn)

        logger.info("Database initialized: %s", db_path or DB_PATH)


# ── Authoritative user administration reads (MT-ADMIN-35) ────────────
# The ONLY user-listing interfaces in the repository.  Read-only,
# parameterized, deterministically ordered and hard-bounded — the
# Telegram admin control center builds on these and issues no SQL of
# its own.  No wallet, ledger, destination or secret column is ever
# selected here.

# Hard upper bound for any single users read: no caller can ever ask
# the store for an unbounded page, regardless of what it passes.
MAX_USER_LIST_LIMIT = 100


def count_users(db_path: str | None = None) -> int:
    """Total registered users — the ONE authoritative user count.

    Read-only COUNT over the ``users`` table.  Both the ``/control``
    dashboard metric and the admin user-management module read this
    same function, so no cached or duplicated count can drift.
    """
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS count FROM users").fetchone()
        return row["count"]


def list_users(
    limit: int, offset: int = 0, db_path: str | None = None
) -> list[dict]:
    """One bounded page of users in deterministic order (read-only).

    Ordering is ``user_id DESC``: Telegram user ids grow over time, so
    this is newest-registration-first with a unique, indexed
    tiebreaker — repeated calls return the identical order.  Only the
    safe identity columns (user_id / username / first_name) are
    selected; never language, referrals, or anything financial.

    Bounds: ``limit`` is clamped to ``MAX_USER_LIST_LIMIT`` and a
    non-positive page (or negative offset) resolves to an empty list,
    so no caller can trigger an unbounded read.  Type errors are
    raised instead of being silently coerced — bools included.
    """
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError("limit must be an int")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise TypeError("offset must be an int")
    limit = min(limit, MAX_USER_LIST_LIMIT)
    if limit <= 0 or offset < 0:
        return []
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "SELECT user_id, username, first_name FROM users "
            "ORDER BY user_id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        return [dict(row) for row in cursor.fetchall()]


def list_broadcast_recipient_ids(db_path: str | None = None) -> list[int]:
    """Every registered user id — the ONLY recipient source of a
    broadcast (MT-ADMIN-38).

    Straight from the authoritative ``users`` table: never
    ``config.ADMINS``, never task participants, wallet holders,
    withdrawal/deposit users, username search or any cached list.
    id-only (no username/identity/financial column is selected),
    deterministically ordered, and FAILS CLOSED with ValueError when
    the population exceeds ``MAX_BROADCAST_RECIPIENTS`` so a runaway
    table is never pulled into memory and a broadcast above the
    bound can never start silently partial.  Read-only: never
    mutates the users table.
    """
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS count FROM users").fetchone()
        if row["count"] > MAX_BROADCAST_RECIPIENTS:
            raise ValueError("broadcast recipient population too large")
        cursor = conn.execute(
            "SELECT user_id FROM users ORDER BY user_id ASC"
        )
        return [int(r["user_id"]) for r in cursor.fetchall()]


def get_withdrawal_request(
    request_id: str, db_path: str | None = None
) -> dict | None:
    """Read one withdrawal request by id (MT-ADMIN-19 read mapping).

    Returns every stored column — including the additive facts
    ``wallet_debit_units`` (USDT atomic units; NULL on legacy rows and
    never reinterpreted), ``user_destination``, ``rejected_at`` and
    ``completed_at`` — or None when the id is unknown.

    Read-only mapping helper: no repository, status-transition or
    money logic lives here (a future withdrawal service owns those).
    ``user_destination`` is the USER's payout destination; it is never
    logged raw and never merged with the platform's
    ``payment_methods.destination``.
    """
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM withdrawal_requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def load_channels(db_path: str | None = None) -> None:
    """Load all required channels from SQLite into the in-memory CHANNELS dict."""
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "SELECT slug, channel_id, username, title, required, chat_type FROM required_channels"
        )
        rows = cursor.fetchall()

        CHANNELS.clear()
        for row in rows:
            CHANNELS[row["slug"]] = Channel(
                slug=row["slug"],
                channel_id=row["channel_id"],
                username=row["username"],
                title=row["title"],
                required=bool(row["required"]),
                chat_type=row["chat_type"] if row["chat_type"] else "channel",
            )

        logger.info("Loaded %d channels from database", len(rows))


def save_channel(channel: Channel, db_path: str | None = None) -> None:
    """Persist a channel to the SQLite database."""
    with get_connection(db_path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO required_channels 
               (slug, channel_id, username, title, required, chat_type)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (channel.slug, channel.channel_id, channel.username,
             channel.title, int(channel.required), channel.chat_type)
        )
        logger.info("Channel saved to DB: %s", channel.slug)


def delete_channel(slug: str, db_path: str | None = None) -> None:
    """Remove a channel from the SQLite database."""
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM required_channels WHERE slug = ?", (slug,))
        logger.info("Channel deleted from DB: %s", slug)


def get_channel_from_db(slug: str, db_path: str | None = None) -> Optional[Channel]:
    """Retrieve a single channel from the database."""
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "SELECT slug, channel_id, username, title, required, chat_type FROM required_channels WHERE slug = ?",
            (slug,)
        )
        row = cursor.fetchone()
        if row:
            return Channel(
                slug=row["slug"], channel_id=row["channel_id"], username=row["username"],
                title=row["title"], required=bool(row["required"]), chat_type=row["chat_type"] if row["chat_type"] else "channel",
            )
        return None


# ── Task Definitions ──────────────────────────────────────────────


def validate_repeat_policy(repeat_policy, repeat_hours) -> tuple[str, int | None]:
    """Validate and normalize a task repeat-policy pair (MT-TASK-04).

    Rules (server-side only — never client-provided):
        - repeat_policy must be 'one_time' or 'repeatable'
        - one_time does not use repeat_hours (must be None)
        - repeatable requires an integer repeat_hours >= 1
        - floats, booleans, negatives and zero are rejected

    Returns the normalized (repeat_policy, repeat_hours) pair.
    Raises ValueError for any invalid combination.
    """
    if repeat_policy is None:
        repeat_policy = REPEAT_POLICY_ONE_TIME
    if not isinstance(repeat_policy, str) or repeat_policy not in REPEAT_POLICIES:
        raise ValueError("سياسة تكرار غير صالحة.")
    if repeat_hours is not None:
        if isinstance(repeat_hours, bool) or not isinstance(repeat_hours, int):
            raise ValueError("اختر فاصل تكرار صالحًا.")
    if repeat_policy == REPEAT_POLICY_ONE_TIME:
        if repeat_hours is not None:
            raise ValueError("فاصل التكرار لا يُستخدم مع المهام مرة واحدة.")
    else:
        if repeat_hours is None or repeat_hours < 1:
            raise ValueError("اختر فاصل تكرار صالحًا.")
    return repeat_policy, repeat_hours


def _validate_execution_limit(value: object, field: str) -> int | None:
    """Validate an OPTIONAL MT-TASK-28 execution limit.

    Mirrors ``task_capacity.validate_max_executions`` /
    ``validate_reservation_minutes`` base rules, but lives here
    because ``task_capacity`` imports ``db`` — importing it back
    would create a circular import:

    - None            → None ("not configured" = legacy behaviour)
    - a positive int  → returned unchanged
    - anything else   → ValueError (0, negatives, bools, floats, text)

    The product BOUNDS (max_executions ceiling; reservation_minutes
    in [10, 1440]) are NOT checked here: they are an
    application-layer policy (``task_capacity``) and the database
    layer only guarantees the value is a sane positive integer —
    init_db() additionally clamps legacy reservation rows into range.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be a positive integer")
    if value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def create_task(title: str, description: str, task_type: str, reward: int,
                active: bool = True, db_path: str | None = None,
                task_data: str | None = None,
                repeat_policy: str = REPEAT_POLICY_ONE_TIME,
                repeat_hours: int | None = None,
                conn: sqlite3.Connection | None = None,
                reward_units: int | None = None,
                commission_units: int | None = None,
                max_executions: int | None = None,
                reservation_minutes: int | None = None) -> int:
    """Create a new task definition. Returns the new task ID.

    Args:
        task_data: Optional JSON string with task-specific verification data.
        repeat_policy: 'one_time' (default) or 'repeatable'.
        repeat_hours: Required integer >= 1 for repeatable tasks only.
        conn: Optional caller-owned connection (MT-ADMIN-05 publish
            transaction).  When given, the INSERT runs on THAT
            connection inside the caller's transaction and is NOT
            committed here; ownership, BEGIN/COMMIT and rollback stay
            entirely with the caller (``db.transaction()``).  When
            None, the classic self-contained ``get_connection()``
            scope is used — existing callers are unaffected.
        reward_units: Optional EXACT atomic reward (MT-ADMIN-14) from
            the canonical reward parser — stored verbatim as the
            accounting authority.  When None, the MT-ADMIN-13
            whole-USDT derivation from ``reward`` still applies.
        commission_units: Optional EXACT atomic advertiser-commission
            snapshot (MT-ADMIN-16) resolved by the canonical creation
            service from the runtime platform setting — stored
            VERBATIM, never derived, never recomputed.  When None
            (legacy/direct callers, pre-MT-ADMIN-16 rows) the column
            stays NULL; nothing is invented.
        max_executions: Optional total executions allowed over the task's
            life (MT-TASK-28).  None (the default) means "not
            configured" = unlimited executions = the exact legacy
            behaviour.  When given, it must be a positive integer; the
            ceiling is enforced by ``task_capacity``.
        reservation_minutes: Optional minutes a user may hold an
            unfinished start (MT-TASK-28).  None means "not configured"
            = the start never expires = the exact legacy behaviour.
            When given, it must be a positive integer.
    """
    if not title or not title.strip():
        raise ValueError("title cannot be empty")
    if not description or not description.strip():
        raise ValueError("description cannot be empty")
    if not task_type or not task_type.strip():
        raise ValueError("type cannot be empty")
    if reward < 0:
        raise ValueError("reward cannot be negative")
    # MT-ADMIN-13/14: the authoritative atomic reward alongside the
    # whole-USDT display value — exact Python int math only.  An
    # explicit ``reward_units`` (from the canonical reward parser) is
    # validated and stored VERBATIM, never re-derived from ``reward``.
    # Without it, a non-integer reward (reachable only by direct
    # callers; the app layer validates ints) stores NULL so
    # settlement's legacy validation rejects it exactly as it did
    # before this column existed.
    if reward_units is None:
        reward_units = (
            reward * wallet.USDT_SCALE
            if isinstance(reward, int) and not isinstance(reward, bool)
            else None
        )
    elif (
        isinstance(reward_units, bool)
        or not isinstance(reward_units, int)
        or reward_units < 0
        or reward_units > _SQLITE_INT64_MAX
    ):
        raise ValueError("reward_units must be a non-negative int64")
    # MT-ADMIN-16: the commission snapshot is an exact non-negative
    # int64 of atomic units — validated, never coerced, never rounded.
    if commission_units is not None and (
        isinstance(commission_units, bool)
        or not isinstance(commission_units, int)
        or commission_units < 0
        or commission_units > _SQLITE_INT64_MAX
    ):
        raise ValueError("commission_units must be a non-negative int64")
    repeat_policy, repeat_hours = validate_repeat_policy(
        repeat_policy, repeat_hours
    )
    # MT-TASK-28: the OPTIONAL execution limits.  Validated here (the
    # database layer is the last line of defence) with the SAME rules
    # ``task_capacity`` uses, so a task row can never carry a
    # non-positive or non-integer limit.  None stays None = unlimited
    # executions / never expires = the exact legacy behaviour.
    max_executions = _validate_execution_limit(
        max_executions, "max_executions"
    )
    reservation_minutes = _validate_execution_limit(
        reservation_minutes, "reservation_minutes"
    )

    insert_sql = (
        "INSERT INTO tasks "
        "(title, description, type, reward, active, task_data, "
        " repeat_policy, repeat_hours, reward_units, commission_units, "
        " max_executions, reservation_minutes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    values = (title.strip(), description.strip(), task_type.strip(), reward,
              int(active), task_data, repeat_policy, repeat_hours,
              reward_units, commission_units, max_executions,
              reservation_minutes)

    if conn is not None:
        cursor = conn.execute(insert_sql, values)
        task_id = cursor.lastrowid
        logger.info("Task created: id=%d title=%s", task_id, title)
        return task_id

    with get_connection(db_path) as own_conn:
        cursor = own_conn.execute(insert_sql, values)
        task_id = cursor.lastrowid
        logger.info("Task created: id=%d title=%s", task_id, title)
        return task_id


def get_task(task_id: int, db_path: str | None = None) -> dict | None:
    """Get a task by ID."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id, title, description, type, reward, reward_units, "
            "commission_units, active, paused, task_data, repeat_policy, "
            "repeat_hours, created_at, archived_at, deleted_at, "
            "max_executions, reservation_minutes, needs_review_at "
            "FROM tasks WHERE id = ?",
            (task_id,)
        ).fetchone()
        if row:
            return {
                "id": row["id"],
                "title": row["title"],
                "description": row["description"],
                "type": row["type"],
                "reward": row["reward"],
                "reward_units": row["reward_units"],
                "commission_units": row["commission_units"],
                "active": bool(row["active"]),
                "paused": bool(row["paused"]),
                "task_data": row["task_data"],
                "repeat_policy": row["repeat_policy"],
                "repeat_hours": row["repeat_hours"],
                "created_at": row["created_at"],
                "archived_at": row["archived_at"],
                # Safe-delete marker: the row stays for audit (pending
                # reviews keep working) but owner/catalog views hide it.
                "deleted_at": row["deleted_at"],
                # MT-TASK-28: the OPTIONAL execution limits.  None means
                # "not configured" = unlimited executions; an unset
                # reservation_minutes gets the 30-minute default at
                # start time (task_capacity.DEFAULT_RESERVATION_MINUTES).
                "max_executions": row["max_executions"],
                "reservation_minutes": row["reservation_minutes"],
                # Edited after approval and awaiting a new one: not
                # startable and not publishable until then.
                "needs_review_at": row["needs_review_at"],
            }
        return None


def list_tasks(
    active_only: bool = False,
    include_archived: bool = False,
    db_path: str | None = None,
) -> list[dict]:
    """List all tasks, optionally filtering to active only.

    Archived tasks (``archived_at IS NOT NULL``) are excluded by
    default; pass ``include_archived=True`` to see them too.
    """
    with get_connection(db_path) as conn:
        columns = (
            "id, title, description, type, reward, reward_units, "
            "commission_units, active, paused, "
            "task_data, repeat_policy, repeat_hours, created_at, "
            "archived_at, needs_review_at"
        )
        where = []
        params: list = []
        if active_only:
            where.append("active = 1")
        if not include_archived:
            where.append("archived_at IS NULL")
        sql = f"SELECT {columns} FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        cursor = conn.execute(sql, params)
        return [
            {
                "id": row["id"],
                "title": row["title"],
                "description": row["description"],
                "type": row["type"],
                "reward": row["reward"],
                "reward_units": row["reward_units"],
                "commission_units": row["commission_units"],
                "active": bool(row["active"]),
                "paused": bool(row["paused"]),
                "task_data": row["task_data"],
                "repeat_policy": row["repeat_policy"],
                "repeat_hours": row["repeat_hours"],
                "created_at": row["created_at"],
                "archived_at": row["archived_at"],
                "needs_review_at": row["needs_review_at"],
            }
            for row in cursor.fetchall()
        ]


def update_task(task_id: int, title: str | None = None, description: str | None = None,
                task_type: str | None = None, reward: int | None = None,
                active: bool | None = None, paused: bool | None = None,
                db_path: str | None = None,
                repeat_policy: str | None = None,
                repeat_hours: int | None = None,
                conn: sqlite3.Connection | None = None) -> bool:
    """Update a task. Returns True if the task existed and was updated.

    ``repeat_policy`` / ``repeat_hours`` are validated as a merged pair
    with the current row, so a partially-specified repeat change (e.g.
    switching to repeatable without hours) is rejected.

    Connection ownership: by default the helper opens (and commits) its
    own connection via ``get_connection()``.  When ``conn`` is supplied
    the UPDATE runs on THAT caller-owned connection — no new connection
    is opened and no COMMIT/ROLLBACK is issued here; the caller's
    transaction owns the outcome (``db_path`` is ignored in that case).
    """
    if title is not None and (not title or not title.strip()):
        raise ValueError("title cannot be empty")
    if description is not None and (not description or not description.strip()):
        raise ValueError("description cannot be empty")
    if task_type is not None and (not task_type or not task_type.strip()):
        raise ValueError("type cannot be empty")
    if reward is not None and reward < 0:
        raise ValueError("reward cannot be negative")

    fields = []
    values = []
    if title is not None:
        fields.append("title = ?")
        values.append(title.strip())
    if description is not None:
        fields.append("description = ?")
        values.append(description.strip())
    if task_type is not None:
        fields.append("type = ?")
        values.append(task_type.strip())
    if reward is not None:
        fields.append("reward = ?")
        values.append(reward)
        # MT-ADMIN-13: keep the authoritative atomic value in step with
        # an edited whole-USDT reward (exact int math; a non-integer
        # reward clears the column to NULL so settlement's legacy
        # validation rejects the row exactly as before).
        fields.append("reward_units = ?")
        values.append(
            reward * wallet.USDT_SCALE
            if isinstance(reward, int) and not isinstance(reward, bool)
            else None
        )
    if active is not None:
        fields.append("active = ?")
        values.append(int(active))
    if paused is not None:
        fields.append("paused = ?")
        values.append(int(paused))
    if repeat_policy is not None or repeat_hours is not None:
        if conn is not None:
            current_row = conn.execute(
                "SELECT repeat_policy, repeat_hours FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            current = dict(current_row) if current_row else None
        else:
            current = get_task(task_id, db_path)
        base_policy = (
            repeat_policy if repeat_policy is not None
            else (current["repeat_policy"] if current else REPEAT_POLICY_ONE_TIME)
        )
        base_hours = (
            repeat_hours if repeat_hours is not None
            else (current["repeat_hours"] if current else None)
        )
        base_policy, base_hours = validate_repeat_policy(
            base_policy, base_hours
        )
        fields.append("repeat_policy = ?")
        values.append(base_policy)
        fields.append("repeat_hours = ?")
        values.append(base_hours)

    if not fields:
        return False

    values.append(task_id)
    sql = f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?"
    if conn is not None:
        # Caller-owned connection: no open, no commit, no rollback here.
        cursor = conn.execute(sql, values)
        return cursor.rowcount > 0
    with get_connection(db_path) as conn:
        cursor = conn.execute(sql, values)
        return cursor.rowcount > 0


def _task_dependency_count(conn: sqlite3.Connection, task_id: int) -> int:
    """Count sensitive dependency rows referencing *task_id*.

    Counts rows in ``user_tasks``, ``task_submissions``, ``task_funding``,
    ``task_approvals`` and ledger entries whose ``reference_type='task'``
    and ``reference_id=task_id``.  admin_notifications about the task are
    informational (kept, not deleted) and are not counted here.

    The approval log counts because ``tasks.id`` has no AUTOINCREMENT: a
    physical delete frees the id, and a later task reusing it would
    inherit this task's versions and publication claims.
    """
    total = 0
    for table in ("user_tasks", "task_submissions", "task_funding",
                  "task_approvals"):
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM {table} WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        total += row["c"]
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM ledger "
        "WHERE reference_type = 'task' AND reference_id = ?",
        (task_id,),
    ).fetchone()
    total += row["c"]
    return total


def get_task_dependencies(task_id: int, db_path: str | None = None) -> dict:
    """Return dependency details for *task_id* before a delete decision.

    Keys:
      ``task_exists``    — whether the task row exists
      ``user_tasks``     — count of user_task claims/cycles
      ``submissions``    — count of task_submissions
      ``funding``        — count of task_funding rows
      ``ledger_entries`` — count of ledger entries referencing the task
      ``approvals``      — count of approved versions (publication log)
      ``total``          — total sensitive dependencies
      ``safe_to_delete`` — True when total == 0
    """
    with get_connection(db_path) as conn:
        exists = conn.execute(
            "SELECT 1 FROM tasks WHERE id = ?", (task_id,)
        ).fetchone() is not None
        counts = {}
        for table in ("user_tasks", "task_submissions", "task_funding",
                      "task_approvals"):
            row = conn.execute(
                f"SELECT COUNT(*) AS c FROM {table} WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            counts[table] = row["c"]
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM ledger "
            "WHERE reference_type = 'task' AND reference_id = ?",
            (task_id,),
        ).fetchone()
        counts["ledger"] = row["c"]
        total = sum(counts.values())
        return {
            "task_exists": exists,
            "user_tasks": counts["user_tasks"],
            "submissions": counts["task_submissions"],
            "funding": counts["task_funding"],
            "ledger_entries": counts["ledger"],
            "approvals": counts["task_approvals"],
            "total": total,
            "safe_to_delete": total == 0,
        }


def delete_task(task_id: int, force: bool = False,
                db_path: str | None = None) -> bool:
    """Delete a task. Returns True if the task existed and was deleted.

    Sensitive dependencies (user_tasks, task_submissions, task_funding,
    and ledger entries whose reference_type='task' and reference_id=task_id)
    ALWAYS block deletion — ``force=True`` cannot bypass them.  This keeps
    claims, cycles, funding rows and financial ledger entries intact even
    when delete_task is called directly from code.

    The dependency check and the DELETE run atomically inside one
    ``BEGIN IMMEDIATE`` transaction (via ``db.transaction()``), so a
    concurrent writer cannot insert a dependency between the check and
    the delete.  If the task no longer exists by the time the delete
    runs, the operation returns False.
    """
    with transaction(db_path) as conn:
        # Existence check inside the transaction
        exists = conn.execute(
            "SELECT 1 FROM tasks WHERE id = ?", (task_id,)
        ).fetchone() is not None
        if not exists:
            return False

        # Sensitive dependencies ALWAYS block deletion — force never bypasses
        if _task_dependency_count(conn, task_id) > 0:
            return False

        cursor = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cursor.rowcount > 0


# ── Task ownership & archive (MT-MINIAPP-USER-TASK-MANAGEMENT) ──────

def get_task_advertiser(task_id: int,
                        db_path: str | None = None) -> int | None:
    """Return the advertiser (owner) user_id for *task_id*, or ``None``.

    Ownership is established through the funding row
    (``task_funding.advertiser_id``) — the authenticated actor who paid
    the task's reward + commission at creation time.  This is the
    server-side source of truth for "does this user own this task?".
    """
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT advertiser_id FROM task_funding WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        return int(row["advertiser_id"]) if row is not None else None


def archive_task(task_id: int,
                 db_path: str | None = None) -> bool:
    """Soft-archive a task: set ``archived_at = CURRENT_TIMESTAMP``.

    Returns True if the task existed and was archived, False if it does
    not exist or is already archived.  No rows are deleted — user_tasks,
    task_submissions, task_funding, ledger entries and audit records all
    stay intact.  Archived tasks are excluded from the public catalog
    (``db.list_tasks`` excludes ``archived_at IS NOT NULL`` by default)
    and cannot be started (``create_user_task`` / ``TaskStartGate`` both
    reject them).
    """
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT archived_at FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            return False
        if row["archived_at"] is not None:
            return False  # already archived — idempotent no-op
        conn.execute(
            "UPDATE tasks SET archived_at = CURRENT_TIMESTAMP WHERE id = ?",
            (task_id,),
        )
        return True


def unarchive_task(task_id: int,
                   db_path: str | None = None) -> bool:
    """Clear ``archived_at`` on a task, returning it to the catalog.

    Returns True if the task existed and was unarchived, False if it
    does not exist or is not archived.  Idempotent no-op when already
    unarchived.
    """
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT archived_at, deleted_at FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            return False
        if row["archived_at"] is None:
            return False  # already unarchived — idempotent no-op
        if row["deleted_at"] is not None:
            return False  # a deleted task never returns to the catalog
        conn.execute(
            "UPDATE tasks SET archived_at = NULL WHERE id = ?",
            (task_id,),
        )
        return True


# ── User Task State ──────────────────────────────────────────────


def create_user_task(user_id: int, task_id: int, db_path: str | None = None) -> bool:
    """Create a user_task row with status 'available'.

    Returns True on success.
    Raises ValueError if user/task don't exist or status is invalid.
    Raises sqlite3.IntegrityError on duplicate (user_id, task_id).
    """
    with get_connection(db_path) as conn:
        # Validate user exists
        if not conn.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,)).fetchone():
            raise ValueError(f"user_id {user_id} does not exist")
        # Validate task exists and is assignable (not paused / archived)
        task_row = conn.execute(
            "SELECT paused, archived_at FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if task_row is None:
            raise ValueError(f"task_id {task_id} does not exist")
        if bool(task_row["paused"]) or task_row["archived_at"] is not None:
            raise ValueError(
                f"task_id {task_id} is paused or archived and cannot be assigned"
            )

        conn.execute(
            "INSERT INTO user_tasks (user_id, task_id, status) VALUES (?, ?, ?)",
            (user_id, task_id, USER_TASK_STATUS_AVAILABLE)
        )
        return True


def get_user_task(user_id: int, task_id: int, db_path: str | None = None) -> dict | None:
    """Get a single user_task row."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT user_id, task_id, status, started_at, completed_at, "
            "reserved_until "
            "FROM user_tasks WHERE user_id = ? AND task_id = ?",
            (user_id, task_id)
        ).fetchone()
        if row:
            return {
                "user_id": row["user_id"],
                "task_id": row["task_id"],
                "status": row["status"],
                "started_at": row["started_at"],
                "completed_at": row["completed_at"],
                # MT-TASK-28: the reservation deadline of the CURRENT
                # cycle (NULL = no deadline = never expires).
                "reserved_until": row["reserved_until"],
            }
        return None


def update_user_task_status(user_id: int, task_id: int, new_status: str,
                           db_path: str | None = None,
                           _allow_completion: bool = False) -> bool:
    """Update user_task status with transition validation.

    Allowed transitions:
        available → started           (always allowed)
        started   → completed         (only via CompletionGate)

    The ``_allow_completion`` flag is an internal guard: only the
    CompletionGate in ``task_completion.py`` passes ``True``.  Any
    other caller attempting ``started → completed`` will get a
    ``ValueError``.

    Returns True if updated, False if row not found.
    Raises ValueError for invalid status or illegal transition.
    """
    if new_status not in ALLOWED_USER_TASK_STATUSES:
        raise ValueError(f"invalid status: {new_status}")

    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT status FROM user_tasks WHERE user_id = ? AND task_id = ?",
            (user_id, task_id)
        ).fetchone()
        if not row:
            return False

        current = row["status"]

        # Validate transition
        if current == USER_TASK_STATUS_AVAILABLE and new_status != USER_TASK_STATUS_STARTED:
            raise ValueError(
                f"cannot transition from '{current}' to '{new_status}'; "
                f"must go to '{USER_TASK_STATUS_STARTED}' first"
            )
        if current == USER_TASK_STATUS_STARTED and new_status != USER_TASK_STATUS_COMPLETED:
            raise ValueError(
                f"cannot transition from '{current}' to '{new_status}'; "
                f"only '{USER_TASK_STATUS_COMPLETED}' is allowed"
            )
        if current == USER_TASK_STATUS_STARTED and new_status == USER_TASK_STATUS_COMPLETED and not _allow_completion:
            raise ValueError(
                "started → completed is restricted to the CompletionGate; "
                "pass _allow_completion=True from within task_completion.py"
            )
        if current == USER_TASK_STATUS_COMPLETED:
            raise ValueError(f"task already completed; no further transitions allowed")

        # Set timestamps based on new status
        if new_status == USER_TASK_STATUS_STARTED:
            conn.execute(
                "UPDATE user_tasks SET status = ?, started_at = CURRENT_TIMESTAMP "
                "WHERE user_id = ? AND task_id = ?",
                (new_status, user_id, task_id)
            )
        elif new_status == USER_TASK_STATUS_COMPLETED:
            conn.execute(
                "UPDATE user_tasks SET status = ?, completed_at = CURRENT_TIMESTAMP "
                "WHERE user_id = ? AND task_id = ?",
                (new_status, user_id, task_id)
            )
        return True


def list_user_tasks(user_id: int, db_path: str | None = None) -> list[dict]:
    """List all user_tasks for a given user."""
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "SELECT user_id, task_id, status, started_at, completed_at "
            "FROM user_tasks WHERE user_id = ?",
            (user_id,)
        )
        return [
            {
                "user_id": row["user_id"],
                "task_id": row["task_id"],
                "status": row["status"],
                "started_at": row["started_at"],
                "completed_at": row["completed_at"],
            }
            for row in cursor.fetchall()
        ]


# ── User & Referral Attribution ───────────────────────────────────


def register_user(user_id: int, username: str | None, first_name: str | None, referred_by: int | None = None) -> bool:
    """
    Register a new user with referral attribution.

    Returns True if the user was newly created, False if already exists.

    Rules:
    - First referrer wins (no changes after initial registration)
    - Self-referral is blocked
    - A referrer that does not exist is ignored (never an error), so a
      bogus invite link can never block first registration
    - Duplicate registrations are idempotent

    Concurrency: the existence check and the insert are ONE atomic
    statement (``INSERT ... ON CONFLICT(user_id) DO NOTHING``), so two
    simultaneous first requests for the same brand-new Telegram user —
    the Mini App opens several API calls in parallel — can never raise
    ``IntegrityError``.  Exactly one caller sees ``True`` (created) and
    every other one sees ``False`` (already existed); the first stored
    row, including its referral attribution, is never rewritten.

    A missing ``users`` table is a real error and propagates instead of
    being reported as a successful registration.
    """
    # Block self-referral
    if referred_by == user_id:
        referred_by = None

    with get_connection() as conn:
        # A referrer that does not exist is IGNORED, never fatal: the
        # foreign key would otherwise abort the INSERT and a single
        # crafted/typo'd invite link (`/start 999999`) would make the
        # user unregisterable.  Attribution only ever points at a real
        # account — the same rule the referral-claim path relies on.
        if referred_by is not None:
            referrer = conn.execute(
                "SELECT 1 FROM users WHERE user_id = ?", (referred_by,)
            ).fetchone()
            if referrer is None:
                referred_by = None

        cursor = conn.execute(
            "INSERT INTO users (user_id, username, first_name, referred_by) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO NOTHING",
            (user_id, username, first_name, referred_by)
        )
        return cursor.rowcount > 0


def get_user(user_id: int) -> dict | None:
    """Get user by ID."""
    try:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT user_id, username, first_name, referred_by, created_at FROM users WHERE user_id = ?",
                (user_id,)
            ).fetchone()

            if row:
                return {
                    "user_id": row["user_id"],
                    "username": row["username"],
                    "first_name": row["first_name"],
                    "referred_by": row["referred_by"],
                    "created_at": row["created_at"],
                }
            return None
    except sqlite3.OperationalError:
        # users table does not exist — treat as no user found
        return None


def is_supported_language(language: object) -> bool:
    """True when *language* is one of the supported language codes."""
    return isinstance(language, str) and language in SUPPORTED_LANGUAGES


def get_user_language(user_id: int) -> str | None:
    """Return the persisted language for a user, or None.

    A missing table, a missing user row, a NULL value, and an unsupported
    stored value are all safely treated as "no language selected".
    """
    try:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT language FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
    except sqlite3.OperationalError:
        # users table does not exist — treat as no language
        return None

    if not row:
        return None
    language = row["language"]
    return language if is_supported_language(language) else None


def set_user_language(user_id: int, language: str) -> bool:
    """Persist *language* for an existing user.  Returns True on success.

    - Unsupported codes are rejected without writing anything.
    - Unknown users are rejected without creating rows (user creation
      stays exclusively with register_user, so referral attribution and
      the self-referral guard are unaffected).
    - Repeated calls with the same value are idempotent.
    """
    if not is_supported_language(language):
        return False
    try:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT user_id FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                return False  # unknown user — never create rows here
            conn.execute(
                "UPDATE users SET language = ? WHERE user_id = ?",
                (language, user_id),
            )
            return True
    except sqlite3.OperationalError:
        return False


def get_referrer(user_id: int) -> dict | None:
    """Get referrer for a user."""
    user = get_user(user_id)
    if user and user["referred_by"]:
        return get_user(user["referred_by"])
    return None


def get_referral_count(user_id: int) -> int:
    """Get number of users referred by this user."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as count FROM users WHERE referred_by = ?",
            (user_id,)
        ).fetchone()
        return row["count"]


# ── Task pause / resume (MT-ADMIN-36) ────────────────────────────


def pause_task(task_id: int, db_path: str | None = None) -> bool:
    """Pause a task: stop new assignments, keep claims/cycles/finance."""
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "UPDATE tasks SET paused = 1 WHERE id = ?", (task_id,)
        )
        return cursor.rowcount > 0


def resume_task(task_id: int, db_path: str | None = None) -> bool:
    """Resume a paused task: allow new assignments again."""
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "UPDATE tasks SET paused = 0 WHERE id = ?", (task_id,)
        )
        return cursor.rowcount > 0





# ── Admin audit log (MT-ADMIN-36) ─────────────────────────────────


def write_audit_log(
    admin_id: int,
    action: str,
    target_type: str,
    target_id: int,
    field_changes: str | None = None,
    db_path: str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Append an audit-log row and return its new id.

    With ``conn`` the row joins the caller's transaction, so it commits
    or rolls back together with the change it records.
    """
    sql = """
        INSERT INTO admin_audit_log
            (admin_id, action, target_type, target_id, field_changes)
        VALUES (?, ?, ?, ?, ?)
    """
    values = (admin_id, action, target_type, target_id, field_changes)
    if conn is not None:
        return conn.execute(sql, values).lastrowid
    with get_connection(db_path) as owned:
        return owned.execute(sql, values).lastrowid


def get_audit_log(
    target_type: str | None = None,
    target_id: int | None = None,
    admin_id: int | None = None,
    limit: int = 50,
    db_path: str | None = None,
) -> list[dict]:
    """Read audit-log rows, newest first, with optional filters."""
    with get_connection(db_path) as conn:
        where = []
        params: list = []
        if target_type is not None:
            where.append("target_type = ?")
            params.append(target_type)
        if target_id is not None:
            where.append("target_id = ?")
            params.append(target_id)
        if admin_id is not None:
            where.append("admin_id = ?")
            params.append(admin_id)
        sql = (
            "SELECT id, admin_id, action, target_type, target_id, "
            "field_changes, created_at FROM admin_audit_log"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [
            {
                "id": row["id"],
                "admin_id": row["admin_id"],
                "action": row["action"],
                "target_type": row["target_type"],
                "target_id": row["target_id"],
                "field_changes": row["field_changes"],
                "created_at": row["created_at"],
            }
            for row in conn.execute(sql, params).fetchall()
        ]
