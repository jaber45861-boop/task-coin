"""
Task Execution Limits & Reservation Expiry (MT-TASK-28)
=======================================================

Advertiser-set execution capacity, repeat policy and per-start
reservation windows.

Legacy compatibility: a task whose ``max_executions`` is NULL stays
unlimited — the exact behaviour before these columns existed.  An
unset ``reservation_minutes`` gets the 30-minute DEFAULT window; a
configured one is the advertiser's free choice inside [10, 1440]
minutes (the timeout fix: no proof in time → the cycle ends as the
``expired`` timeout record, slot released, record kept).  Every test
here runs against a temporary SQLite file and never touches a
production wallet, ledger or reward.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone

import db
from manual_task import ManualProofService
from task_capacity import (
    MAX_EXECUTIONS_CEILING,
    RESERVATION_MINUTES_MAX,
    RESERVATION_MINUTES_MIN,
    CapacityExhaustedError,
    claimed_capacity,
    is_reservation_expired,
    release_expired_reservation,
    reservation_deadline,
    sweep_expired_reservations,
    validate_max_executions,
    validate_reservation_minutes,
)
from task_start import TaskStartGate, StartGateError
from task_completion import (
    CompletionGate,
    VerificationResult,
    VerificationStatus,
)


def _task(**kwargs):
    base = dict(
        title="مهمة",
        description="وصف",
        task_type="manual",
        reward=10,
    )
    base.setdefault(
        "task_data",
        json.dumps({
            "provider": "other",
            "action": "follow",
            "approver": {"telegram_user_id": 1},
            "target": {"ref": "https://example.com/x"},
        }),
    )
    base.update(kwargs)
    return db.create_task(**base)


def _user(uid):
    db.register_user(uid, f"u{uid}", f"U{uid}")


class CapacityTestBase(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        handle.close()
        self.db_path = handle.name
        self._orig = db.DB_PATH
        db.DB_PATH = self.db_path
        db.init_db(self.db_path)
        self.addCleanup(self._restore)

    def _restore(self):
        db.DB_PATH = self._orig

    # helpers -------------------------------------------------------

    def _raw(self, sql, *params):
        with db.get_connection() as conn:
            return conn.execute(sql, params).fetchall()

    def _started(self, task_id, users):
        gate = TaskStartGate()
        started = []
        for uid in users:
            _user(uid)
            gate.start(uid, task_id)
            started.append(uid)
        return started

    def _force_expiry(self, task_id, users):
        past = "2000-01-01T00:00:00+00:00"
        with db.get_connection() as conn:
            for uid in users:
                conn.execute(
                    "UPDATE user_tasks SET reserved_until = ? "
                    "WHERE user_id = ? AND task_id = ?",
                    (past, uid, task_id),
                )


# ════════════════════════════════════════════════════════════════════
# 1–2. Field validation (server-side, never trust the client)
# ════════════════════════════════════════════════════════════════════


class TestExecutionLimitValidation(unittest.TestCase):
    """max_executions / reservation_minutes validation."""

    def test_none_means_not_configured(self):
        self.assertIsNone(validate_max_executions(None))
        self.assertIsNone(validate_reservation_minutes(None))

    def test_empty_string_means_not_configured(self):
        self.assertIsNone(validate_max_executions(""))
        self.assertIsNone(validate_reservation_minutes("  "))

    def test_positive_values_accepted(self):
        self.assertEqual(validate_max_executions(100), 100)
        self.assertEqual(validate_max_executions("500"), 500)
        # The advertiser's window: floor, default, an arbitrary choice
        # and the ceiling are all valid at every write surface.
        for ok in (10, 30, 45, 600, 1440, "10", "30", "1440"):
            self.assertEqual(
                validate_reservation_minutes(ok), int(ok), ok
            )

    def test_zero_rejected(self):
        for bad in (0, "0", 0.0, False):
            with self.assertRaises(ValueError):
                validate_max_executions(bad)
            with self.assertRaises(ValueError):
                validate_reservation_minutes(bad)

    def test_negative_rejected(self):
        for bad in (-1, "-5", -100):
            with self.assertRaises(ValueError):
                validate_max_executions(bad)

    def test_non_numeric_rejected(self):
        for bad in ("abc", "1.5", "1e3", "12,000", {}, [], "10 extra"):
            with self.assertRaises(ValueError):
                validate_max_executions(bad)
            with self.assertRaises(ValueError):
                validate_reservation_minutes(bad)

    def test_float_rejected(self):
        with self.assertRaises(ValueError):
            validate_max_executions(1.5)

    def test_execution_and_reservation_bounds_enforced(self):
        with self.assertRaises(ValueError):
            validate_max_executions(MAX_EXECUTIONS_CEILING + 1)
        # Hard bounds for the execution window: below the 10-minute
        # floor or past the 1440-minute (24-hour) ceiling is rejected
        # at every write surface — the exact boundaries are valid.
        for too_short in (1, 9):
            with self.assertRaises(ValueError):
                validate_reservation_minutes(too_short)
        for too_long in (RESERVATION_MINUTES_MAX + 1, 7 * 24 * 60):
            with self.assertRaises(ValueError):
                validate_reservation_minutes(too_long)
        self.assertEqual(
            validate_reservation_minutes(RESERVATION_MINUTES_MIN),
            RESERVATION_MINUTES_MIN,
        )
        self.assertEqual(
            validate_reservation_minutes(RESERVATION_MINUTES_MAX),
            RESERVATION_MINUTES_MAX,
        )


# ════════════════════════════════════════════════════════════════════
# 3–4. Capacity enforcement and concurrency
# ════════════════════════════════════════════════════════════════════


class TestCapacityEnforcement(CapacityTestBase):
    """The slot count is real, enforced atomically inside the gate."""

    def test_task_stores_both_settings(self):
        tid = _task(max_executions=100, reservation_minutes=30)
        task = db.get_task(tid)
        self.assertEqual(task["max_executions"], 100)
        self.assertEqual(task["reservation_minutes"], 30)

    def test_concurrent_starts_never_exceed_the_limit(self):
        tid = _task(max_executions=5)
        gate = TaskStartGate()
        for uid in range(1, 12):
            _user(uid)
        successes: list[int] = []
        lock = threading.Lock()

        def attempt(uid):
            try:
                gate.start(uid, tid)
                with lock:
                    successes.append(uid)
            except StartGateError:
                pass

        threads = [
            threading.Thread(target=attempt, args=(uid,))
            for uid in range(1, 12)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(successes), 5)
        self.assertEqual(claimed_capacity(tid), 5)

    def test_sequential_starts_beyond_limit_refused(self):
        tid = _task(max_executions=2)
        gate = TaskStartGate()
        _user(1); _user(2); _user(3)
        gate.start(1, tid)
        gate.start(2, tid)
        with self.assertRaises(StartGateError):
            gate.start(3, tid)

    def test_unlimited_task_has_no_limit(self):
        tid = _task()  # legacy: both NULL
        gate = TaskStartGate()
        for uid in range(1, 8):
            _user(uid)
            gate.start(uid, tid)
        self.assertEqual(claimed_capacity(tid), 7)

    def test_approved_counts_toward_limit(self):
        tid = _task(max_executions=2)
        gate = TaskStartGate()
        _user(1); _user(2); _user(3)
        gate.start(1, tid)
        gate.start(2, tid)
        rows = self._raw(
            "SELECT submission_id FROM task_submissions "
            "WHERE user_id=? AND task_id=?", 1, tid,
        )
        if rows:
            # a passed submission occupies its slot forever
            with db.get_connection() as conn:
                conn.execute(
                    "UPDATE task_submissions SET status='passed' "
                    "WHERE submission_id=?",
                    (rows[0][0],),
                )
        self.assertGreaterEqual(claimed_capacity(tid), 2)
        with self.assertRaises(StartGateError):
            gate.start(3, tid)


# ════════════════════════════════════════════════════════════════════
# 5–6. Reservation expiry releases capacity
# ════════════════════════════════════════════════════════════════════


class TestReservationExpiry(CapacityTestBase):
    """Expiry frees a slot; a submitted proof keeps it."""

    def test_expired_cycle_keeps_timeout_record(self):
        tid = _task(max_executions=1, reservation_minutes=30)
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)
        self.assertEqual(
            db.get_user_task(1, tid)["status"], db.USER_TASK_STATUS_STARTED
        )
        self.assertEqual(claimed_capacity(tid), 1)

        self._force_expiry(tid, [1])
        self.assertTrue(release_expired_reservation(1, tid))
        row = db.get_user_task(1, tid)
        # The execution record is KEPT with a timeout status — neither
        # deleted nor reset — so the audit trail shows the cycle, its
        # start instant and its passed deadline.
        self.assertEqual(row["status"], db.USER_TASK_STATUS_EXPIRED)
        self.assertIsNotNone(row["started_at"])
        self.assertIsNotNone(row["reserved_until"])
        # ...while the capacity slot is back in the pool.
        self.assertEqual(claimed_capacity(tid), 0)

    def test_released_slot_can_be_retaken(self):
        tid = _task(max_executions=1, reservation_minutes=30)
        gate = TaskStartGate()
        _user(1); _user(2)
        gate.start(1, tid)
        with self.assertRaises(StartGateError):
            gate.start(2, tid)  # full
        self._force_expiry(tid, [1])
        release_expired_reservation(1, tid)
        gate.start(2, tid)  # now there is room
        self.assertEqual(claimed_capacity(tid), 1)

    def test_reservation_within_window_is_not_released(self):
        tid = _task(reservation_minutes=30)
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)
        row = db.get_user_task(1, tid)
        self.assertFalse(is_reservation_expired(row, db.get_task(tid)))
        self.assertFalse(release_expired_reservation(1, tid))

    def test_legacy_task_gets_default_30_minute_reservation(self):
        tid = _task()  # reservation_minutes NULL → the 30 default
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)
        row = db.get_user_task(1, tid)
        # The unset policy no longer means "never expires": every
        # start gets the 30-minute execution window.
        self.assertIsNotNone(row["reserved_until"])
        deadline = datetime.fromisoformat(row["reserved_until"])
        remaining = (
            deadline - datetime.now(timezone.utc)
        ).total_seconds()
        self.assertGreater(remaining, 29 * 60)
        self.assertLessEqual(remaining, 30 * 60)
        self.assertFalse(is_reservation_expired(row, db.get_task(tid)))
        self.assertEqual(claimed_capacity(tid), 1)

    def test_unreadable_deadline_is_never_expired(self):
        task = {"reservation_minutes": 30}
        for bad in (None, "", "not-a-date", "9999-99-99T00:00:00"):
            self.assertFalse(
                is_reservation_expired({"reserved_until": bad}, task)
            )

    def test_deadline_follows_the_chosen_timeout(self):
        # Every attempt expires exactly started_at + THE TASK'S OWN
        # window: the advertiser's choice inside [10, 1440], the
        # 30-minute default when unset, out-of-range legacy rows
        # clamped into range — never "never expires".
        start = "2026-01-01T00:00:00+00:00"
        cases = {
            None: "2026-01-01T00:30:00+00:00",   # unset → default 30
            10: "2026-01-01T00:10:00+00:00",     # the floor
            45: "2026-01-01T00:45:00+00:00",     # an arbitrary choice
            1440: "2026-01-02T00:00:00+00:00",   # the ceiling (24h)
            5: "2026-01-01T00:10:00+00:00",      # legacy → clamped up
            9999: "2026-01-02T00:00:00+00:00",   # legacy → clamped down
        }
        for policy, expected in cases.items():
            task = {} if policy is None else {"reservation_minutes": policy}
            self.assertEqual(
                reservation_deadline(task, start), expected, policy
            )
        self.assertEqual(
            reservation_deadline({"garbage": True}, start),
            "2026-01-01T00:30:00+00:00",
        )

    def test_start_anchors_deadline_to_the_chosen_timeout(self):
        """The start gate persists started_at + the task's OWN
        window — a per-task deadline, not a global constant."""
        gate = TaskStartGate()
        for minutes in (10, 45, 1440):
            tid = _task(reservation_minutes=minutes)
            uid = 500 + minutes
            _user(uid)
            gate.start(uid, tid)
            row = db.get_user_task(uid, tid)
            deadline = datetime.fromisoformat(str(row["reserved_until"]))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            remaining = (
                deadline - datetime.now(timezone.utc)
            ).total_seconds()
            self.assertGreater(remaining, (minutes - 1) * 60, minutes)
            self.assertLessEqual(remaining, minutes * 60 + 5, minutes)

    def test_sweep_releases_every_lapsed_reservation(self):
        tid = _task(max_executions=10, reservation_minutes=30)
        gate = TaskStartGate()
        users = [1, 2, 3, 4]
        for u in users:
            _user(u)
        gate.start(1, tid); gate.start(2, tid)
        gate.start(3, tid); gate.start(4, tid)
        self._force_expiry(tid, [1, 2, 3])
        self.assertEqual(sweep_expired_reservations(), 3)
        self.assertEqual(claimed_capacity(tid), 1)


# ════════════════════════════════════════════════════════════════════
# 7–10. Repeat policy interplay
# ════════════════════════════════════════════════════════════════════


class TestRepeatAndReservation(CapacityTestBase):
    def test_repeatable_cycle_respects_total_limit(self):
        """A repeatable task's TOTAL cap counts every execution, not
        just one per user.  The second user is allowed; a third, beyond
        the declared total of 2, is not."""
        tid = _task(
            max_executions=2,
            reservation_minutes=60,
            repeat_policy="repeatable",
            repeat_hours=1,
        )
        gate = TaskStartGate()
        _user(1); _user(2); _user(3)
        gate.start(1, tid)
        gate.start(2, tid)
        self.assertEqual(claimed_capacity(tid), 2)
        with self.assertRaises(StartGateError):
            gate.start(3, tid)

    def test_one_time_cannot_repeat_after_approval(self):
        tid = _task(repeat_policy="one_time")
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)
        db.update_user_task_status(1, tid, "completed", _allow_completion=True)
        from task_attempt import TaskAttemptPolicy
        self.assertFalse(TaskAttemptPolicy.is_repeat_ready(
            1, tid, task=db.get_task(tid),
            user_task=db.get_user_task(1, tid),
        ))
        with self.assertRaises(StartGateError):
            gate.start(1, tid)

    def test_one_concurrent_cycle_per_user(self):
        """No two concurrent cycles for the same user/task."""
        tid = _task(repeat_policy="repeatable", repeat_hours=1,
                    reservation_minutes=30)
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)
        with self.assertRaises(StartGateError):
            gate.start(1, tid)  # already started

    def test_proof_awaiting_review_blocks_a_new_cycle(self):
        tid = _task(repeat_policy="repeatable", repeat_hours=1,
                    max_executions=5)
        gate = TaskStartGate()
        _user(1)   # the approver
        _user(2)   # the worker
        gate.start(2, tid)
        # a proof is now pending review
        ManualProofService.submit(2, tid, "https://example.com/proof")
        self.assertGreaterEqual(claimed_capacity(tid), 1)
        # the cycle is still STARTED: no second concurrent cycle exists
        self.assertEqual(
            db.get_user_task(2, tid)["status"], db.USER_TASK_STATUS_STARTED
        )
        with self.assertRaises(StartGateError):
            gate.start(2, tid)  # cannot run a concurrent cycle

    def test_sweep_leaves_a_submitted_proof_alone(self):
        """Expiry must never undo an awaiting-review submission."""
        tid = _task(reservation_minutes=30)
        gate = TaskStartGate()
        _user(1)   # the approver
        _user(2)   # the worker
        gate.start(2, tid)
        ManualProofService.submit(2, tid, "https://example.com/proof")
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE user_tasks SET reserved_until=? "
                "WHERE user_id=? AND task_id=?",
                ("2000-01-01T00:00:00+00:00", 2, tid),
            )
        self.assertEqual(sweep_expired_reservations(), 0)
        self.assertEqual(
            db.get_user_task(2, tid)["status"], db.USER_TASK_STATUS_STARTED
        )


# ════════════════════════════════════════════════════════════════════
# 12. Legacy tasks keep their exact previous behaviour
# ════════════════════════════════════════════════════════════════════


class TestLegacyCompatibility(CapacityTestBase):
    """Rows created before MT-TASK-28 must behave identically."""

    def test_legacy_row_has_nulls_and_no_enforcement(self):
        tid = _task()  # no limits supplied at all
        task = db.get_task(tid)
        self.assertIsNone(task["max_executions"])
        self.assertIsNone(task["reservation_minutes"])

        gate = TaskStartGate()
        for uid in range(1, 6):
            _user(uid)
            gate.start(uid, tid)
        self.assertEqual(claimed_capacity(tid), 5)  # unlimited

        # every start carries the 30-minute default deadline, and
        # inside that window expiry cannot touch the cycle
        row = db.get_user_task(1, tid)
        self.assertIsNotNone(row["reserved_until"])
        self.assertFalse(release_expired_reservation(1, tid))
        self.assertEqual(
            db.get_user_task(1, tid)["status"], db.USER_TASK_STATUS_STARTED
        )

    def test_migration_clamps_legacy_policy_into_bounds(self):
        """Legacy OUT-OF-RANGE policies are clamped into [10, 1440]
        once — idempotent; an in-range chosen value and NULL never
        move (no production meaning is invented for them)."""
        clamped = {5: 10, 9: 10, 2000: 1440, 7 * 24 * 60: 1440}
        for legacy, expected in clamped.items():
            tid = _task(max_executions=3, reservation_minutes=legacy)
            self.assertEqual(
                db.get_task(tid)["reservation_minutes"], legacy
            )
            db.init_db(self.db_path)
            self.assertEqual(
                db.get_task(tid)["reservation_minutes"], expected
            )
            db.init_db(self.db_path)  # idempotent
            self.assertEqual(
                db.get_task(tid)["reservation_minutes"], expected
            )
        for kept in (10, 45, 1440):
            tid = _task(reservation_minutes=kept)
            db.init_db(self.db_path)
            self.assertEqual(db.get_task(tid)["reservation_minutes"], kept)
        tid = _task()  # NULL stays NULL → the 30 default at read time
        db.init_db(self.db_path)
        self.assertIsNone(db.get_task(tid)["reservation_minutes"])

    def test_migration_is_additive_and_idempotent(self):
        """Re-running init_db must not disturb existing rows (the
        clamp pass only rewrites out-of-range values)."""
        tid = _task(max_executions=3, reservation_minutes=30)
        before = db.get_task(tid)
        db.init_db(self.db_path)          # second run
        db.init_db(self.db_path)          # third run
        after = db.get_task(tid)
        self.assertEqual(before["max_executions"], after["max_executions"])
        self.assertEqual(
            before["reservation_minutes"], after["reservation_minutes"]
        )
        self.assertEqual(before["reward_units"], after["reward_units"])
        self.assertEqual(before["repeat_policy"], after["repeat_policy"])

    def test_migration_nullifies_garbage_values(self):
        tid = _task(max_executions=3)
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE tasks SET max_executions=-5 WHERE id=?", (tid,)
            )
        db.init_db(self.db_path)
        self.assertIsNone(db.get_task(tid)["max_executions"])

    def test_migration_preserves_other_columns(self):
        tid = _task(max_executions=7, reservation_minutes=45)
        before = db.get_task(tid)
        db.init_db(self.db_path)
        after = db.get_task(tid)
        for key in ("title", "description", "type", "reward", "active",
                    "repeat_policy", "repeat_hours", "created_at"):
            self.assertEqual(before[key], after[key], key)


# ════════════════════════════════════════════════════════════════════
# 11. No financial side effect from any of this
# ════════════════════════════════════════════════════════════════════


class TestNoFinancialEffect(CapacityTestBase):
    def test_starting_never_moves_money(self):
        tid = _task(max_executions=2, reservation_minutes=30)
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)
        wallets = self._raw("SELECT COUNT(*) FROM wallets")
        ledger = self._raw("SELECT COUNT(*) FROM ledger")
        self.assertEqual(wallets[0][0], 0)
        self.assertEqual(ledger[0][0], 0)

    def test_expiry_never_pays_or_completes(self):
        tid = _task(max_executions=1, reservation_minutes=30)
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)
        self._force_expiry(tid, [1])
        sweep_expired_reservations()
        wallets = self._raw("SELECT COUNT(*) FROM wallets")
        ledger = self._raw("SELECT COUNT(*) FROM ledger")
        submissions = self._raw("SELECT COUNT(*) FROM task_submissions")
        # the cycle merely ends as the timeout record — no money, no
        # verdict, no submission was invented
        self.assertEqual(wallets[0][0], 0)
        self.assertEqual(ledger[0][0], 0)
        self.assertEqual(submissions[0][0], 0)
        self.assertEqual(
            db.get_user_task(1, tid)["status"],
            db.USER_TASK_STATUS_EXPIRED,
        )

    def test_capacity_limit_is_not_a_financial_verdict(self):
        tid = _task(max_executions=1)
        gate = TaskStartGate()
        _user(1); _user(2)
        gate.start(1, tid)
        with self.assertRaises(StartGateError):
            gate.start(2, tid)
        # user 2 is untouched: no row, no money, no rejection record
        self.assertIsNone(db.get_user_task(2, tid))
        self.assertEqual(self._raw("SELECT COUNT(*) FROM wallets")[0][0], 0)


# ════════════════════════════════════════════════════════════════════
# 13. The limits reach the task row through EVERY creation path
# ════════════════════════════════════════════════════════════════════


class TestLimitsReachTheTaskRow(CapacityTestBase):
    """The advertiser's limits are not lost on the way to the row.

    The wizard is only ONE of the creation surfaces, so the limits must
    also survive the generic ``db.create_task`` and the canonical
    ``create_task_from_spec`` path — otherwise a task created outside
    the wizard would silently be unlimited.
    """

    def test_db_create_task_persists_both_limits(self):
        tid = _task(max_executions=12, reservation_minutes=45)
        task = db.get_task(tid)
        self.assertEqual(task["max_executions"], 12)
        self.assertEqual(task["reservation_minutes"], 45)

    def test_db_create_task_rejects_a_non_positive_limit(self):
        """The database layer is the last line of defence: a limit that
        is not a positive integer never reaches a row."""
        for bad in (0, -1):
            with self.assertRaises(ValueError):
                _task(max_executions=bad)
            with self.assertRaises(ValueError):
                _task(reservation_minutes=bad)

    def test_task_spec_carries_the_limits_into_the_row(self):
        """``TaskSpec`` → ``create_task_from_spec`` → the task row."""
        from task_creation import TaskSpec, create_task_from_spec

        spec = TaskSpec(
            title="مهمة",
            description="وصف",
            provider="other",
            action="follow",
            target={"ref": "https://example.com/x"},
            verification="manual",
            reward=10,
            approver_id=1,
            max_executions=7,
            reservation_minutes=45,  # the advertiser's chosen window
        )
        tid = create_task_from_spec(spec)
        task = db.get_task(tid)
        self.assertEqual(task["max_executions"], 7)
        self.assertEqual(task["reservation_minutes"], 45)

    def test_task_spec_without_limits_stays_legacy(self):
        """A spec that carries no limits keeps the legacy behaviour."""
        from task_creation import TaskSpec, create_task_from_spec

        spec = TaskSpec(
            title="مهمة",
            description="وصف",
            provider="other",
            action="follow",
            target={"ref": "https://example.com/x"},
            verification="manual",
            reward=10,
            approver_id=1,
        )
        tid = create_task_from_spec(spec)
        task = db.get_task(tid)
        self.assertIsNone(task["max_executions"])
        self.assertIsNone(task["reservation_minutes"])


# ═════════════════════════════════════════════════════════════════════
# 14. Auto-release of expired reservation at start time
# ═════════════════════════════════════════════════════════════════════


class TestAutoReleaseExpiredAtStart(CapacityTestBase):
    """The start gate releases a user's own expired reservation so the
    cycle can be retried — without a background sweeper.
    """

    def test_start_releases_own_expired_reservation(self):
        tid = _task(max_executions=1, reservation_minutes=30)
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)
        self.assertEqual(
            db.get_user_task(1, tid)["status"], db.USER_TASK_STATUS_STARTED
        )

        self._force_expiry(tid, [1])

        result = gate.start(1, tid)
        self.assertTrue(result.success)
        row = db.get_user_task(1, tid)
        self.assertEqual(row["status"], db.USER_TASK_STATUS_STARTED)
        self.assertIsNotNone(row["reserved_until"])
        self.assertEqual(claimed_capacity(tid), 1)

    def test_start_with_unexpired_reservation_still_rejected(self):
        tid = _task(max_executions=1, reservation_minutes=30)
        gate = TaskStartGate()
        _user(1)
        gate.start(1, tid)

        with self.assertRaises(StartGateError):
            gate.start(1, tid)

    def test_expired_reservation_frees_capacity_for_another_user(self):
        tid = _task(max_executions=1, reservation_minutes=30)
        gate = TaskStartGate()
        _user(1); _user(2)
        gate.start(1, tid)
        self._force_expiry(tid, [1])

        gate.start(2, tid)
        self.assertEqual(claimed_capacity(tid), 1)

    def test_concurrent_expired_release_and_start(self):
        tid = _task(max_executions=1, reservation_minutes=30)
        gate = TaskStartGate()
        _user(1); _user(2)
        gate.start(1, tid)
        self._force_expiry(tid, [1])

        successes: list[int] = []
        lock = threading.Lock()

        def attempt(uid):
            try:
                gate.start(uid, tid)
                with lock:
                    successes.append(uid)
            except StartGateError:
                pass

        threads = [
            threading.Thread(target=attempt, args=(uid,))
            for uid in (1, 2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(successes), 1)
        self.assertEqual(claimed_capacity(tid), 1)


# ═════════════════════════════════════════════════════════════════════
# 15. Completion clears the reservation
# ═════════════════════════════════════════════════════════════════════


class TestCompletionClearsReservation(CapacityTestBase):
    """When a task completes, its reservation must be released so a
    repeatable cycle can begin again.
    """

    def test_completion_clears_reserved_until(self):
        tid = _task(max_executions=5, reservation_minutes=30)
        gate = TaskStartGate()
        completion = CompletionGate()
        _user(1)
        gate.start(1, tid)
        row_before = db.get_user_task(1, tid)
        self.assertIsNotNone(row_before["reserved_until"])

        result = completion.complete(
            1, tid,
            VerificationResult(VerificationStatus.PASSED),
        )
        self.assertTrue(result)

        row_after = db.get_user_task(1, tid)
        self.assertEqual(row_after["status"], db.USER_TASK_STATUS_COMPLETED)
        self.assertIsNone(row_after["reserved_until"])
        self.assertIsNotNone(row_after["completed_at"])

    def test_completion_clears_reservation_on_legacy_task(self):
        tid = _task()
        gate = TaskStartGate()
        completion = CompletionGate()
        _user(1)
        gate.start(1, tid)
        # the default 30-minute deadline exists while in flight...
        self.assertIsNotNone(db.get_user_task(1, tid)["reserved_until"])

        completion.complete(
            1, tid,
            VerificationResult(VerificationStatus.PASSED),
        )
        row = db.get_user_task(1, tid)
        self.assertEqual(row["status"], db.USER_TASK_STATUS_COMPLETED)
        # ...and completion clears it, exactly as on a configured task.
        self.assertIsNone(row["reserved_until"])

    def test_repeatable_cycle_after_completion_gets_fresh_reservation(self):
        tid = _task(
            max_executions=5,
            reservation_minutes=30,
            repeat_policy="repeatable",
            repeat_hours=1,
        )
        gate = TaskStartGate()
        completion = CompletionGate()
        _user(1)
        gate.start(1, tid)
        completion.complete(
            1, tid,
            VerificationResult(VerificationStatus.PASSED),
        )

        # Backdate completed_at so the cooldown is considered elapsed.
        past = "2000-01-01 00:00:00"
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE user_tasks SET completed_at = ? "
                "WHERE user_id = 1 AND task_id = ?",
                (past, tid),
            )

        result = gate.start(1, tid)
        self.assertTrue(result.success)
        row = db.get_user_task(1, tid)
        self.assertEqual(row["status"], db.USER_TASK_STATUS_STARTED)
        self.assertIsNotNone(row["reserved_until"])


if __name__ == "__main__":
    unittest.main()
