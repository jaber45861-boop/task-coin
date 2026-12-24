"""
Secure Task Start Gate
======================

Internal service for safely starting a task for a user.

Flow:
    Task  →  Start Gate  →  user_tasks.status = started
                             ↓
                           Verification (task_verifier)
                             ↓
                           Completion Gate (task_completion)
                             ↓
                           user_tasks.status = completed

Responsibilities:
    - Validate user and task exist.
    - Validate task is active.
    - Validate user hasn't already started or completed this task.
    - Transition user_tasks from available → started.
    - MT-TASK-04: for a *repeatable* task whose cooldown has elapsed
      (read-only check via TaskAttemptPolicy.is_repeat_ready), start a
      new cycle: completed → started.  The state machine gains no new
      state; previous cycles remain historical in task_submissions.

NOT responsible for:
    - Verifying the task.
    - Completing the task.
    - Awarding rewards, modifying balances, referrals, or wallets.
    - Telegram API calls or Mini App calls.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import db
from task_attempt import TaskAttemptPolicy
from task_capacity import (
    claimed_capacity,
    reservation_deadline,
    _parse_instant,
    _utcnow_text,
)

logger = logging.getLogger(__name__)


# ── Start Gate Result ────────────────────────────────────────────


@dataclass(frozen=True)
class StartResult:
    """Immutable result from the TaskStartGate.

    Attributes:
        success:  Whether the task was started.
        message:  Human-readable result explanation.
        status:   The resulting user_task status (or current status on failure).
    """
    success: bool
    message: str
    status: str


# ── Start Gate Errors ────────────────────────────────────────────


class StartGateError(Exception):
    """Raised when the start gate rejects a request."""


# ── Task Start Gate ──────────────────────────────────────────────


class TaskStartGate:
    """The only acceptable path to start a task.

    Usage:
        gate = TaskStartGate()
        result = gate.start(user_id, task_id)

    The gate:
    - Validates user and task exist.
    - Validates task is active.
    - Validates user_task is in 'available' status.
    - Transitions to 'started' inside db.transaction() (BEGIN IMMEDIATE)
      so the validate-then-transition sequence is atomic and concurrent
      starts of the same user/task cannot race (TOCTOU-safe).
    - Does NOT verify, complete, award rewards, or modify referrals.
    """

    def start(self, user_id: int, task_id: int) -> StartResult:
        """Start a task for a user.

        Args:
            user_id: Telegram user ID.
            task_id: Task definition ID.

        Returns:
            StartResult with success=True on successful start.

        Raises:
            StartGateError: If any pre-condition fails (user/task not found,
                task inactive, invalid state).
        """
        # The whole read/modify/write sequence runs inside one existing
        # db.transaction() — BEGIN IMMEDIATE takes the write lock before
        # any validation read, so concurrent starts for the same
        # user/task serialize: exactly one observes 'available' and the
        # rest are rejected with the usual errors.
        with db.transaction() as conn:
            # 1. User must exist
            user = db.get_user(user_id)
            if user is None:
                raise StartGateError(f"User {user_id} not found")

            # 2. Task must exist
            task = db.get_task(task_id)
            if task is None:
                raise StartGateError(f"Task {task_id} not found")

            # 3. Task must be active
            if not task["active"]:
                raise StartGateError(f"Task {task_id} is not active")

            # 4. Task must not be paused or archived (MT-ADMIN-36S)
            if task.get("paused"):
                raise StartGateError(f"Task {task_id} is paused and cannot be started")
            if task.get("archived_at") is not None:
                raise StartGateError(f"Task {task_id} is archived and cannot be started")
            # Edited after its approval: there is no approved version
            # to execute until an admin approves the edit.
            if task.get("needs_review_at") is not None:
                raise StartGateError(f"Task {task_id} is under review and cannot be started")

            # 5. MT-TASK-28 — capacity gate.  The slot count and the
            #    state change happen inside THIS transaction (BEGIN
            #    IMMEDIATE), so concurrent starts serialize: exactly one
            #    observes the last free slot, the rest are refused.
            #    A legacy task (max_executions NULL) is unlimited and
            #    keeps its exact previous behaviour.
            max_executions = task.get("max_executions")
            if (
                not isinstance(max_executions, bool)
                and isinstance(max_executions, int)
                and max_executions > 0
            ):
                claimed = claimed_capacity(task_id, connection=conn)
                if claimed >= max_executions:
                    raise StartGateError(
                        f"Task {task_id} has reached its execution limit"
                    )
            # One instant for the whole cycle: the SAME value is persisted as
            # started_at and anchors reserved_until, so the deadline is
            # exactly the task's chosen window (10…1440 minutes, unset →
            # the 30-minute default) from the attempt start — never a
            # separately sampled clock, and never CURRENT_TIMESTAMP's
            # second-precision text next to an ISO deadline.
            started_at = _utcnow_text()
            try:
                started_dt = datetime.fromisoformat(started_at)
            except ValueError:
                started_dt = datetime.now(timezone.utc)
            # Second precision: matches CURRENT_TIMESTAMP / the
            # submission created_at the live-proof guard compares
            # against, so a proof saved in the same second still counts
            # as belonging to this attempt.
            started_dt = started_dt.replace(microsecond=0)
            if started_dt.tzinfo is None:
                started_dt = started_dt.replace(tzinfo=timezone.utc)
            started_at = started_dt.isoformat()
            reserved_until = reservation_deadline(task, started_at)

            # 6. Check current user_task state (inside the transaction,
            #    so no other writer can change it before the transition)
            user_task = db.get_user_task(user_id, task_id)

            if user_task is not None:
                current_status = user_task["status"]

                # Completed → terminal for one_time tasks; for a
                # repeatable task, a new cycle may start once the
                # cooldown has elapsed (eligibility is computed from
                # the persisted completed_at timestamp — server time,
                # never client input; MT-TASK-04).
                if current_status == db.USER_TASK_STATUS_COMPLETED:
                    if TaskAttemptPolicy.is_repeat_ready(
                        user_id, task_id,
                        task=task, user_task=user_task,
                    ):
                        # completed → started (guarded compare-and-set).
                        # completed_at is cleared for the NEW cycle;
                        # the finished cycle's history stays in
                        # task_submissions (never erased here).
                        cursor = conn.execute(
                            "UPDATE user_tasks "
                            "SET status = ?, "
                            "    started_at = ?, "
                            "    completed_at = NULL, "
                            "    reserved_until = ? "
                            "WHERE user_id = ? AND task_id = ? "
                            "AND status = ?",
                            (
                                db.USER_TASK_STATUS_STARTED,
                                started_at,
                                reserved_until,
                                user_id,
                                task_id,
                                db.USER_TASK_STATUS_COMPLETED,
                            ),
                        )
                        if cursor.rowcount != 1:
                            # Lost a race — report with the existing
                            # error vocabulary.
                            latest = db.get_user_task(user_id, task_id)
                            latest_status = latest["status"] if latest else None
                            if latest_status == db.USER_TASK_STATUS_STARTED:
                                raise StartGateError(
                                    f"Task {task_id} already started for user {user_id}"
                                )
                            raise StartGateError(
                                f"Task {task_id} already completed for user {user_id}"
                            )
                        logger.info(
                            "Repeatable task cycle started via gate: "
                            "user=%d task=%d",
                            user_id, task_id,
                        )
                        return StartResult(
                            success=True,
                            message=f"Task {task_id} started for user {user_id}",
                            status=db.USER_TASK_STATUS_STARTED,
                        )

                    # one_time (or cooldown not elapsed) → terminal
                    raise StartGateError(
                        f"Task {task_id} already completed for user {user_id}"
                    )

                # Already started → if the reservation expired, record a
                # TIMEOUT (status 'expired', timestamps kept for audit)
                # and let the user start again; otherwise reject.
                if current_status == db.USER_TASK_STATUS_STARTED:
                    current_reserved_until = user_task.get("reserved_until")
                    # Compare INSTANTS, not raw text: a legacy deadline
                    # stored in another timestamp shape must not win or
                    # lose a string ordering against this ISO start.
                    # An unreadable deadline is never "expired" here —
                    # the same fail-safe is_reservation_expired uses.
                    old_deadline = _parse_instant(current_reserved_until)
                    new_start = _parse_instant(started_at)
                    if (
                        old_deadline is not None
                        and new_start is not None
                        and old_deadline <= new_start
                    ):
                        # End the lapsed reservation (guarded compare-and-set
                        # so a concurrent completion/submission cannot be
                        # undone).  The row becomes the timeout record:
                        # status = expired, started_at / reserved_until
                        # stay exactly as they were.  A LIVE proof on
                        # THIS cycle (awaiting review / mid-verification)
                        # owns the row instead — no release, the attempt
                        # policy will explain (requirement: timeout and
                        # proof must never fight).
                        cursor = conn.execute(
                            "UPDATE user_tasks "
                            "SET status = ? "
                            "WHERE user_id = ? AND task_id = ? AND status = ? "
                            "AND reserved_until IS NOT NULL "
                            "AND julianday(reserved_until) IS NOT NULL "
                            "AND julianday(reserved_until) <= julianday(?) "
                            "AND NOT EXISTS ("
                            "    SELECT 1 FROM task_submissions s "
                            "    WHERE s.user_id = user_tasks.user_id "
                            "    AND s.task_id = user_tasks.task_id "
                            "    AND julianday(s.created_at) >= julianday(user_tasks.started_at) "
                            "    AND ("
                            "        s.approval_status = 'pending' "
                            "        OR (s.approval_status IS NULL "
                            "            AND s.status = 'submitted')"
                            "    )"
                            ")",
                            (
                                db.USER_TASK_STATUS_EXPIRED,
                                user_id,
                                task_id,
                                db.USER_TASK_STATUS_STARTED,
                                started_at,
                            ),
                        )
                        if cursor.rowcount == 1:
                            # Released — fall through to the fresh start below
                            current_status = db.USER_TASK_STATUS_EXPIRED
                        else:
                            # Lost a race — re-read and report with existing
                            # error vocabulary.
                            latest = db.get_user_task(user_id, task_id)
                            latest_status = latest["status"] if latest else None
                            if latest_status == db.USER_TASK_STATUS_COMPLETED:
                                raise StartGateError(
                                    f"Task {task_id} already completed "
                                    f"for user {user_id}"
                                )
                            raise StartGateError(
                                f"Task {task_id} already started "
                                f"for user {user_id}"
                            )

                    if current_status == db.USER_TASK_STATUS_STARTED:
                        raise StartGateError(
                            f"Task {task_id} already started "
                            f"for user {user_id}"
                        )

                # available/expired → started (guarded compare-and-set
                # below; an expired timeout record is restartable, a fresh
                # available cycle likewise).
                cursor = conn.execute(
                    "UPDATE user_tasks "
                    "SET status = ?, started_at = ?, "
                    "    reserved_until = ? "
                    "WHERE user_id = ? AND task_id = ? "
                    "AND status IN (?, ?)",
                    (
                        db.USER_TASK_STATUS_STARTED,
                        started_at,
                        reserved_until,
                        user_id,
                        task_id,
                        db.USER_TASK_STATUS_AVAILABLE,
                        db.USER_TASK_STATUS_EXPIRED,
                    ),
                )
                if cursor.rowcount != 1:
                    # Unreachable while BEGIN IMMEDIATE serializes
                    # writers — re-read so the caller still gets the
                    # exact existing error vocabulary.
                    latest = db.get_user_task(user_id, task_id)
                    latest_status = latest["status"] if latest else None
                    if latest_status == db.USER_TASK_STATUS_COMPLETED:
                        raise StartGateError(
                            f"Task {task_id} already completed for user {user_id}"
                        )
                    raise StartGateError(
                        f"Task {task_id} already started for user {user_id}"
                    )

            else:
                # No user_task row exists → create it directly in the
                # 'started' state (user/task existence was validated
                # above inside this same transaction).
                conn.execute(
                    "INSERT INTO user_tasks "
                    "(user_id, task_id, status, started_at, reserved_until) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        user_id,
                        task_id,
                        db.USER_TASK_STATUS_STARTED,
                        started_at,
                        reserved_until,
                    ),
                )

        logger.info("Task started via gate: user=%d task=%d", user_id, task_id)
        return StartResult(
            success=True,
            message=f"Task {task_id} started for user {user_id}",
            status=db.USER_TASK_STATUS_STARTED,
        )
