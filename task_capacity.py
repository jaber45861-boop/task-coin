"""
Task Execution Capacity & Reservation Policy (MT-TASK-28)
=========================================================

Execution limits, capacity accounting and reservation expiry for
tasks.

The model
---------
A task may declare two OPTIONAL limits (both NULL = legacy task, so
every legacy task keeps exactly its current behaviour):

``max_executions``      total executions allowed over the task's life
``reservation_minutes`` how long one user may hold an unfinished start

Capacity is ACCOUNTED, never assumed::

    claimed = approved executions           (task_submissions, passed)
            + active reservations           (user_tasks, started, not expired)
            + proofs awaiting review        (task_submissions, submitted
                                             + approval_status = pending)

A start is allowed only while ``claimed < max_executions``.  Because
the count and the state change happen inside one
``db.transaction()`` (BEGIN IMMEDIATE), concurrent starts serialize:
exactly one observes the last free slot, the rest are refused.

Reservations
------------
A reservation ends in exactly one of three ways:

1. the user submits a proof in time → the submission occupies the
   slot and the reservation is no longer the limiting factor
   (``decision`` decides, never the clock);
2. the reservation EXPIRES before a proof → the slot is released and
   the cycle ends as ``expired`` — a TIMEOUT record that keeps
   ``started_at`` / ``reserved_until`` for audit, so someone else may
   take the slot and the original user may start a fresh cycle;
3. the approver decides → approved counts forever, rejected frees the
   slot for another attempt subject to the attempt policy.

Expiry is COMPUTED from persisted server timestamps
(``user_tasks.reserved_until``), never from client input and never
from a background scheduler's own clock.  The window itself is FIXED
at ``DEFAULT_RESERVATION_MINUTES`` (30) for every attempt — a task
policy can neither shorten nor extend it.  Readers evaluate the
deadline on every start/submit, AND an in-service periodic sweeper
(:func:`start_sweeper`) flips lapsed cycles to the timeout record
while the service runs — no user request required.  The sweep tick is
single-copy: an in-process lock skips overlapping ticks and a
``flock`` on ``<db>.reservation_sweep.lock`` skips a second process
(bot + web on the same host).

Nothing in this module touches a wallet, a ledger or a reward.  It
only reads task state and moves a cycle between ``started``,
``available`` and the timeout record ``expired`` (the budget-side
settlement of a closed task lives in ``task_settlement``).
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone

try:  # POSIX (server + Linux CI); the file lock guards cross-process copies
    import fcntl
except ImportError:  # pragma: no cover — non-POSIX fallback: thread lock only
    fcntl = None

import db

logger = logging.getLogger(__name__)

# ── Reservation policy (MT-TASK-28 + timeout fix) ────────────────────
# NULL means "not configured":
#   max_executions NULL      → unlimited executions (unchanged)
#   reservation_minutes NULL → DEFAULT_RESERVATION_MINUTES applies
#
# The product rule for an unfinished execution is a fixed 30-minute
# window from the start press: no proof in time → the cycle ends, the
# slot is released and the claim on the task budget evaporates.  An
# EXPLICIT per-task reservation_minutes is still honoured (the
# published wizard step keeps working); only the unset case gains the
# 30-minute default instead of "never expires", which is exactly what
# used to freeze execution slots forever.

DEFAULT_RESERVATION_MINUTES = 30
MAX_EXECUTIONS_CEILING = 1_000_000
# The product-approved execution window: a FIXED 30 minutes for every
# attempt — not a ceiling a task may sit under.  No exception setting
# exists today (no env/config/flag can change it): writes must carry
# exactly this value (or stay unset), reservation_deadline() always
# computes started_at + 30 regardless of any legacy stored policy,
# and init_db() normalizes every legacy value to it.
RESERVATION_MINUTES_CEILING = 30  # == DEFAULT_RESERVATION_MINUTES, by design


def _normalize_positive_int(value: object, field: str) -> int | None:
    """Validate an optional positive-execution/minutes value.

    Returns None (meaning "not configured", i.e. legacy) or a
    positive int.  Raises ValueError for anything else — including
    booleans, floats, zero, negatives, and non-numeric text.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if not text.isdigit():
            raise ValueError(f"{field} must be a positive integer")
        value = int(text)
    if not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    if value <= 0:
        raise ValueError(f"{field} must be greater than zero")
    return value


def validate_max_executions(value: object) -> int | None:
    normalized = _normalize_positive_int(value, "max_executions")
    if normalized is not None and normalized > MAX_EXECUTIONS_CEILING:
        raise ValueError(
            f"max_executions cannot exceed {MAX_EXECUTIONS_CEILING}"
        )
    return normalized


def validate_reservation_minutes(value: object) -> int | None:
    """Only unset (legacy "not configured") or the EXACT fixed window.

    The product window is 30 minutes for every attempt: 10, 15 or 45
    are rejected at every write surface so no task can even claim a
    different duration; the deadline computation enforces the same
    value regardless.
    """
    normalized = _normalize_positive_int(value, "reservation_minutes")
    if normalized is None:
        return None
    if normalized != RESERVATION_MINUTES_CEILING:
        raise ValueError(
            "reservation_minutes is fixed at "
            f"{RESERVATION_MINUTES_CEILING} minutes for every attempt"
        )
    return normalized


def _utcnow_text(now: datetime | None = None) -> str:
    """Server `now` in the same ISO shape ``reserved_until`` stores."""
    now = now or datetime.now(timezone.utc)
    return now.isoformat()


def _parse_instant(value: object) -> datetime | None:
    """Parse a persisted timestamp into an aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # SQLite's CURRENT_TIMESTAMP is UTC; treat naive values as UTC
        # rather than guessing a local offset.
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def reservation_deadline(task: dict, started_at: object = None) -> str | None:
    """The stored ``reserved_until`` text for a start, or None.

    The window is FIXED: every attempt gets exactly
    ``DEFAULT_RESERVATION_MINUTES`` (30) anchored at the persisted
    start instant — the task's legacy ``reservation_minutes`` field
    never shortens (10/15) nor extends (45/60) it; writes only accept
    unset-or-30 and init_db() normalizes older stored values.  None is
    returned only when ``started_at`` cannot be parsed at all (nothing
    to anchor a deadline to), never as "never expires".
    """
    started = _parse_instant(started_at)
    if started is None:
        started = datetime.now(timezone.utc)
    instant = started + timedelta(minutes=DEFAULT_RESERVATION_MINUTES)
    return instant.isoformat()


def is_reservation_expired(
    user_task: dict,
    task: dict,
    now: datetime | None = None,
) -> bool:
    """True when a STARTED cycle's reservation deadline has passed.

    Fail-safe: an unreadable or absent deadline is NOT treated as
    expired, so a corrupt row can never silently free a slot.
    """
    if user_task is None:
        return False
    if user_task.get("status") != db.USER_TASK_STATUS_STARTED:
        return False
    deadline = _parse_instant(user_task.get("reserved_until"))
    if deadline is None:
        return False
    now = now or datetime.now(timezone.utc)
    return now >= deadline


def remaining_seconds(
    user_task: dict,
    task: dict,
    now: datetime | None = None,
) -> int | None:
    """Seconds left on a reservation, or None when unbounded/unknown."""
    if user_task is None:
        return None
    deadline = _parse_instant(user_task.get("reserved_until"))
    if deadline is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0, int((deadline - now).total_seconds()))


def claimed_capacity(task_id: int, connection=None) -> int:
    """How many of a task's execution slots are already occupied.

    Counted under one connection (the caller's transaction when it has
    one) so the number and the following write cannot disagree.

    A cycle occupies a slot when ANY of these holds:

    approved        a passed submission — terminal, never frees
    awaiting_review a proof the approver has not decided yet
    active_start    a start still inside its reservation window and
                    carrying no submission of its own

    Expired reservations are NOT counted: their slot already went
    back to the pool, so counting them would shrink capacity forever.

    The three groups overlap (a start that has just submitted a proof
    is both awaiting_review and active_start), so they are unioned and
    de-duplicated by user rather than summed.  An earlier version
    summed them and subtracted, which under-counted whenever an
    awaiting row belonged to a user whose user_tasks row was not
    'started' — e.g. a completed cycle still under review.
    """
    query = (
        "SELECT COUNT(DISTINCT user_id) FROM ("
        "    SELECT user_id FROM task_submissions "
        "    WHERE task_id = ? AND status = ?"
        "    UNION"
        "    SELECT user_id FROM task_submissions "
        "    WHERE task_id = ? AND approval_status = ?"
        "    UNION"
        "    SELECT user_id FROM user_tasks "
        "    WHERE task_id = ? AND status = ?"
        "    AND (reserved_until IS NULL OR reserved_until > ?)"
        "    AND NOT EXISTS ("
        "        SELECT 1 FROM task_submissions "
        "        WHERE task_submissions.task_id = user_tasks.task_id "
        "        AND task_submissions.user_id = user_tasks.user_id"
        "    )"
        ")"
    )
    params = (
        task_id, db.SUBMISSION_STATUS_PASSED,
        task_id, db.SUBMISSION_APPROVAL_PENDING,
        task_id, db.USER_TASK_STATUS_STARTED, _utcnow_text(),
    )

    def _run(conn) -> int:
        return conn.execute(query, params).fetchone()[0]

    if connection is not None:
        return _run(connection)
    with db.transaction() as conn:
        return _run(conn)


def available_slots(task_id: int, connection=None) -> int | None:
    """Remaining slots, or None when the task is unlimited."""
    task = db.get_task(task_id)
    if task is None:
        return None
    limit = task.get("max_executions")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return None
    used = claimed_capacity(task_id, connection=connection)
    return max(0, limit - used)


class CapacityExhaustedError(Exception):
    """The task's total execution limit has been reached."""

    code = "capacity_exhausted"


class ReservationExpiredError(Exception):
    """The user's reservation expired before a proof was submitted."""

    code = "reservation_expired"


def release_expired_reservation(
    user_id: int, task_id: int, now: datetime | None = None
) -> bool:
    """End one expired, unfinished start with a TIMEOUT record.

    Released only when the cycle is still ``started``, its deadline
    has passed, AND no proof was ever submitted for it — a submitted
    proof keeps its slot until the reviewer decides.  The comparison
    and the write are one guarded statement, so a concurrent
    submission cannot be undone by an expiry sweep.

    The row is NOT deleted or reset: ``status`` becomes
    ``USER_TASK_STATUS_EXPIRED`` while ``started_at`` and
    ``reserved_until`` stay intact, so the execution record still
    shows when the cycle started and when its deadline passed
    (requirement: keep the record with a timeout status).

    A cycle carrying a LIVE proof of its own (awaiting review, or an
    auto-verification still in flight) is never released — the
    reviewer's decision, not the clock, owns it.  Decided proofs of
    earlier attempts do not count: their cycle may end and be retried.
    """
    now = now or datetime.now(timezone.utc)
    with db.transaction() as conn:
        cursor = conn.execute(
            "UPDATE user_tasks SET status = ? "
            "WHERE user_id = ? AND task_id = ? AND status = ? "
            "AND reserved_until IS NOT NULL AND reserved_until <= ? "
            "AND NOT EXISTS ("
            "    SELECT 1 FROM task_submissions s "
            "    WHERE s.user_id = user_tasks.user_id "
            "    AND s.task_id = user_tasks.task_id "
            "    AND s.created_at >= user_tasks.started_at "
            "    AND ("
            "        s.approval_status = 'pending' "
            "        OR (s.approval_status IS NULL AND s.status = 'submitted')"
            "    )"
            ")",
            (
                db.USER_TASK_STATUS_EXPIRED,
                user_id,
                task_id,
                db.USER_TASK_STATUS_STARTED,
                _utcnow_text(now),
            ),
        )
        return cursor.rowcount == 1


def release_task_reservations(
    task_id: int, connection
) -> int:
    """End EVERY unfinished start of *task_id* on the caller's
    connection — used when the advertiser closes the task (archive or
    delete).

    Unlike the deadline sweep this ignores the clock: closing the
    task settles all no-proof reservations immediately, because their
    claim on the budget must be freed for the refund.  A cycle that
    carries a LIVE proof of its own (awaiting review or mid-
    verification) is left ``started`` — it waits for the reviewer and
    its obligation is protected; decided proofs of earlier attempts
    do not block the release.  Guarded single statement on the
    caller's transaction (BEGIN IMMEDIATE), so a concurrent
    submission either lands first (row skipped) or arrives after (the
    attempt policy rejects it) — never both.  Returns the number of
    released cycles.
    """
    cursor = connection.execute(
        "UPDATE user_tasks SET status = ? "
        "WHERE task_id = ? AND status = ? "
        "AND NOT EXISTS ("
        "    SELECT 1 FROM task_submissions s "
        "    WHERE s.user_id = user_tasks.user_id "
        "    AND s.task_id = user_tasks.task_id "
        "    AND s.created_at >= user_tasks.started_at "
        "    AND ("
        "        s.approval_status = 'pending' "
        "        OR (s.approval_status IS NULL AND s.status = 'submitted')"
        "    )"
        ")",
        (
            db.USER_TASK_STATUS_EXPIRED,
            task_id,
            db.USER_TASK_STATUS_STARTED,
        ),
    )
    return cursor.rowcount


def find_expired_reservations(limit: int = 100) -> list[tuple[int, int]]:
    """(user_id, task_id) pairs whose reservation has lapsed unused.

    A cycle whose CURRENT attempt already carries a live proof
    (awaiting review or mid-verification) is skipped: that cycle is
    owned by the reviewer, not by the clock.  Decided proofs of
    earlier attempts do not count — their lapsed cycle releases
    normally.
    """
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT user_id, task_id FROM user_tasks "
            "WHERE status = ? AND reserved_until IS NOT NULL "
            "AND reserved_until <= ? "
            "AND NOT EXISTS ("
            "    SELECT 1 FROM task_submissions s "
            "    WHERE s.user_id = user_tasks.user_id "
            "    AND s.task_id = user_tasks.task_id "
            "    AND s.created_at >= user_tasks.started_at "
            "    AND ("
            "        s.approval_status = 'pending' "
            "        OR (s.approval_status IS NULL AND s.status = 'submitted')"
            "    )"
            ") ORDER BY reserved_until LIMIT ?",
            (db.USER_TASK_STATUS_STARTED, _utcnow_text(), limit),
        ).fetchall()
        return [(row[0], row[1]) for row in rows]


def sweep_expired_reservations(limit: int = 100) -> int:
    """Release every lapsed reservation (best effort, idempotent)."""
    released = 0
    for user_id, task_id in find_expired_reservations(limit):
        try:
            if release_expired_reservation(user_id, task_id):
                released += 1
                logger.info(
                    "Expired task reservation released: user=%s task=%s",
                    user_id,
                    task_id,
                )
        except Exception:
            logger.exception(
                "Reservation release failed: user=%s task=%s",
                user_id,
                task_id,
            )
    return released


# ── In-service periodic sweeper (single-copy) ─────────────────────────

# How often a RUNNING service flips lapsed cycles to the timeout
# record with no user request involved.  The exact 30-minute rule is
# still evaluated by every reader (start/submit) — this tick only
# keeps the persisted state (status + freed capacity) current while
# the service is up.  Override with RESERVATION_SWEEP_INTERVAL_SECONDS.
SWEEP_INTERVAL_SECONDS = 30.0

_sweeper_start_lock = threading.Lock()
_sweep_tick_lock = threading.Lock()  # skip an overlapping in-process tick
_sweeper_thread: threading.Thread | None = None
_sweeper_stop = threading.Event()


def _sweep_lock_path() -> str:
    return f"{db.DB_PATH}.reservation_sweep.lock"


def run_sweep_once() -> int | None:
    """One guarded sweep tick — exactly one copy runs at a time.

    Returns the released count, or ``None`` when the tick was SKIPPED:
    an overlapping tick in this process still holds
    ``_sweep_tick_lock``, or another process (bot.py and
    serve_miniapp.py against the same database) holds the ``flock``
    on ``<db>.reservation_sweep.lock``.  The lock guards duplicate
    WORK; correctness never depends on it — each release is a
    per-row compare-and-set inside its own BEGIN IMMEDIATE, so even a
    lost lock cannot double-release a cycle.
    """
    if not _sweep_tick_lock.acquire(blocking=False):
        logger.debug(
            "Reservation sweep tick skipped: previous tick still running"
        )
        return None
    lock_file = None
    try:
        try:
            lock_file = open(_sweep_lock_path(), "a+", encoding="utf-8")
        except OSError:
            lock_file = None
            logger.warning(
                "Reservation sweep lock file unavailable; running this "
                "tick unguarded (per-row CAS still protects correctness)"
            )
        if lock_file is not None and fcntl is not None:
            try:
                fcntl.flock(
                    lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                )
            except OSError:
                logger.debug(
                    "Reservation sweep tick skipped: another process "
                    "is sweeping"
                )
                return None
        return sweep_expired_reservations()
    finally:
        if lock_file is not None:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            lock_file.close()
        _sweep_tick_lock.release()


def _sweeper_loop(interval: float) -> None:
    # First tick immediately (parity with the startup sweep), then on
    # every interval until stop() — expiry keeps applying for as long
    # as the service runs, without any request from the user.
    while not _sweeper_stop.is_set():
        try:
            run_sweep_once()
        except Exception:
            logger.exception("Periodic reservation sweep failed")
        if _sweeper_stop.wait(interval):
            break


def start_sweeper(interval_seconds: float | None = None) -> None:
    """Start the in-service periodic sweeper (daemon).  Idempotent.

    Mirrors ``rate_worker.start()``: one daemon thread per process;
    the single-copy guarantees live in :func:`run_sweep_once` (thread
    lock + flock), so bot.py and serve_miniapp.py running together
    never sweep concurrently.
    """
    global _sweeper_thread
    if interval_seconds is None:
        raw = os.environ.get("RESERVATION_SWEEP_INTERVAL_SECONDS", "")
        try:
            interval_seconds = float(raw) if raw else SWEEP_INTERVAL_SECONDS
        except ValueError:
            interval_seconds = SWEEP_INTERVAL_SECONDS
        if interval_seconds <= 0:
            interval_seconds = SWEEP_INTERVAL_SECONDS
    with _sweeper_start_lock:
        if _sweeper_thread is not None and _sweeper_thread.is_alive():
            return
        _sweeper_stop.clear()
        _sweeper_thread = threading.Thread(
            target=_sweeper_loop,
            args=(float(interval_seconds),),
            name="taskcoin-reservation-sweeper",
            daemon=True,
        )
        _sweeper_thread.start()
    logger.info(
        "Reservation sweeper started (interval=%.1fs)",
        float(interval_seconds),
    )


def stop_sweeper(timeout: float = 2.0) -> None:
    """Ask the periodic sweeper to stop (controlled shutdown/tests)."""
    _sweeper_stop.set()
    thread = _sweeper_thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
