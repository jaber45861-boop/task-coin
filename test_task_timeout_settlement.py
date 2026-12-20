"""
Advertiser Money Freeze Fix — Timeout / Archive / Delete Settlement
====================================================================

The eight acceptance scenarios for the freeze fix, plus migration
checks for the 30-minute default and the chosen-window bounds:

1. ``test_timeout_after_30_minutes_releases_the_claim`` — no proof
   within 30 minutes → automatic timeout: the reservation returns to
   the task budget, the execution record survives with the ``expired``
   status, and a claim is refused afterwards.
2. ``test_no_timeout_before_30_minutes`` — inside the window nothing
   is released.
3. ``test_settlement_is_idempotent_no_double_refund`` — close
   settlement can run repeatedly (same transaction, archive, delete,
   replays) without ever paying twice.
4. ``test_archive_releases_reservations_and_refunds_remainder`` —
   archive ends unfinished starts and refunds the advertiser's
   unclaimed budget.
5. ``test_archive_keeps_pending_proof_money`` — proofs awaiting
   review are never released or refunded; their approval still pays
   the worker after the archive.
6. ``test_delete_preserves_financial_and_execution_history`` — a
   funded task with history is safe-HIDDEN: the settlement runs
   (pending proof's budget stays protected), user_tasks /
   task_submissions / task_funding / ledger rows all stay.
7. ``test_timeout_and_proof_submission_never_conflict`` — a lapsed
   window blocks the claim (409), a live claim blocks the timeout.
8. ``test_startup_sweep_continues_after_restart`` — deadlines that
   pass while the service is down are released by the startup sweep
   wired into both entrypoints.
9. ``TestPeriodicSweeper`` — the in-service PERIODIC sweeper flips
   lapsed cycles while the service runs with NO user request at all,
   never touches a live proof (pending / mid-verification), and its
   tick is single-copy (flock + in-process lock).
10. ``TestChosenTimeout`` — the deadline follows the task's OWN
   execution window (10…1440 minutes, advertiser's choice), and a
   proof submitted in time survives its deadline through review:
   execution timeout and review are separate clocks.

Everything runs against a temporary SQLite file; no production wallet
or ledger is ever touched.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import task_capacity
import db
import serve_miniapp
import task_start
import wallet
from manual_task import ManualReviewService
from task_capacity import (
    claimed_capacity,
    is_reservation_expired,
    sweep_expired_reservations,
)
from task_creation import TaskSpec, create_task_from_spec
from task_settlement import settle_task_close, task_budget
from task_taxonomy import VERIFICATION_MANUAL
from wallet import USDT_SCALE

from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data

INIT_DATA_HEADER = "X-Telegram-Init-Data"

USER_A = 1001  # advertiser / funder / approver
USER_B = 2002  # worker with a proof
USER_C = 3003  # worker without a proof
USER_D = 4004  # never started

REWARD = 10 * USDT_SCALE


# ── Fixtures ──────────────────────────────────────────────────────────


def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    db_path = str(tmp_path / "timeout_settlement.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(USER_A, "alice", "Alice")
    db.register_user(USER_B, "bob", "Bob")
    db.register_user(USER_C, "carol", "Carol")
    db.register_user(USER_D, "dave", "Dave")
    wallet.credit_units(USER_A, 1000 * USDT_SCALE)
    return db_path


def _client():
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


def _auth(user_id: int = USER_A) -> dict:
    return {INIT_DATA_HEADER: _make_init_data(user_id=user_id)}


def _create_task(reservation_minutes: int | None = None) -> int:
    """Funded manual task, reward 10 USDT.

    ``reservation_minutes=None`` → the task sets no policy of its
    own (the 30-minute default applies); otherwise the advertiser's
    chosen window inside [10, 1440]."""
    spec = TaskSpec(
        title="مهمة تسوية",
        description="وصف مختبر للتسوية",
        provider="instagram",
        action="follow",
        target={},
        verification=VERIFICATION_MANUAL,
        reward=10,
        approver_id=USER_A,
        reward_units=REWARD,
        reservation_minutes=reservation_minutes,
    )
    return create_task_from_spec(spec, funding_advertiser_id=USER_A)


def _available(uid: int) -> int:
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT available_units FROM wallets WHERE user_id = ?",
            (uid,),
        ).fetchone()
    return int(row["available_units"]) if row is not None else 0


def _row(uid: int, tid: int):
    return db.get_user_task(uid, tid)


def _force_lapsed(tid: int, uids: list[int]) -> None:
    with db.get_connection() as conn:
        for uid in uids:
            conn.execute(
                "UPDATE user_tasks SET reserved_until = ? "
                "WHERE user_id = ? AND task_id = ?",
                ("2000-01-01T00:00:00+00:00", uid, tid),
            )


def _set_reservation_minutes(tid: int, minutes: int) -> None:
    """Simulate a policy change on an existing task (the test harness
    writes the task row directly; the migration must not re-anchor
    attempts because of it)."""
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE tasks SET reservation_minutes = ? WHERE id = ?",
            (minutes, tid),
        )


def _start(c, tid: int, uid: int):
    return c.post(f"/api/tasks/{tid}/start", headers=_auth(uid))


def _submit(c, tid: int, uid: int, ref: str = "https://proof.test/1"):
    return c.post(
        f"/api/tasks/{tid}/submit",
        headers=_auth(uid),
        json={"proof_ref": ref},
    )


def _pending_submission(tid: int) -> int:
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT submission_id FROM task_submissions "
            "WHERE task_id = ? AND approval_status = ? "
            "ORDER BY submission_id DESC LIMIT 1",
            (tid, db.SUBMISSION_APPROVAL_PENDING),
        ).fetchone()
    assert row is not None, "expected a pending proof"
    return int(row["submission_id"])


def _deadline_remaining(row: dict) -> float:
    deadline = datetime.fromisoformat(str(row["reserved_until"]))
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return (deadline - datetime.now(timezone.utc)).total_seconds()


# ════════════════════════════════════════════════════════════════════
# 1. Timeout after 30 minutes → release the claim, keep the record
# ════════════════════════════════════════════════════════════════════


class TestScenario1Timeout:
    def test_timeout_after_30_minutes_releases_the_claim(
        self, monkeypatch, tmp_path
    ):
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        r = _start(c, tid, USER_B)
        assert r.status_code == 200

        row = _row(USER_B, tid)
        # The window is exactly the 30-minute DEFAULT (the task sets
        # no reservation policy of its own).
        remaining = _deadline_remaining(row)
        assert 29 * 60 < remaining <= 30 * 60 + 5
        assert is_reservation_expired(row, db.get_task(tid)) is False

        # One reward unit is claimed by the unfinished cycle, so the
        # refundable remainder is zero until the timeout releases it.
        budget = task_budget(tid)
        assert budget["reserved_units"] == REWARD
        assert budget["refundable_units"] == 0
        assert budget["refundable_units"] == (
            budget["pool_units"] - budget["paid_units"]
            - budget["obligation_units"] - budget["refunded_units"]
            - budget["reserved_units"]
        )

        # The window closes with no proof.
        _force_lapsed(tid, [USER_B])

        # A claim after the deadline is refused (409 reservation_expired)
        # and creates no submission, moves no money.
        before_subs = _count_subs(tid)
        before_wallet = _available(USER_B)
        r = _submit(c, tid, USER_B)
        assert r.status_code == 409
        assert r.get_json()["error"] == "reservation_expired"
        assert _count_subs(tid) == before_subs
        assert _available(USER_B) == before_wallet

        # The sweep records the timeout: record KEPT (started_at and
        # reserved_until intact), status becomes 'expired'.
        assert sweep_expired_reservations() >= 1
        row = _row(USER_B, tid)
        assert row["status"] == db.USER_TASK_STATUS_EXPIRED
        assert row["started_at"] is not None
        assert row["reserved_until"] is not None

        # The claim on the budget is gone: the money is refundable again.
        budget = task_budget(tid)
        assert budget["reserved_units"] == 0
        assert budget["refundable_units"] == REWARD

        # The slot is free and the timeout record is restartable.
        assert claimed_capacity(tid) == 0
        r = _start(c, tid, USER_C)
        assert r.status_code == 200


def _count_subs(tid: int) -> int:
    with db.get_connection() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM task_submissions WHERE task_id = ?",
                (tid,),
            ).fetchone()["c"]
        )


# ════════════════════════════════════════════════════════════════════
# 2. No timeout before 30 minutes
# ════════════════════════════════════════════════════════════════════


class TestScenario2NoEarlyTimeout:
    def test_no_timeout_before_30_minutes(self, monkeypatch, tmp_path):
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        _start(c, tid, USER_B)
        row = _row(USER_B, tid)
        assert _deadline_remaining(row) > 29 * 60

        # A sweep right now must not touch a cycle inside its window.
        assert sweep_expired_reservations() == 0
        row = _row(USER_B, tid)
        assert row["status"] == db.USER_TASK_STATUS_STARTED
        assert is_reservation_expired(row, db.get_task(tid)) is False
        assert claimed_capacity(tid) == 1

        # The proof inside the window goes through normally.
        r = _submit(c, tid, USER_B)
        assert r.status_code == 200


# ════════════════════════════════════════════════════════════════════
# 3. No double refund — ever
# ════════════════════════════════════════════════════════════════════


class TestScenario3NoDoubleRefund:
    def test_settlement_is_idempotent_no_double_refund(
        self, monkeypatch, tmp_path
    ):
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        # Two settlements back-to-back inside one transaction: the
        # second sees the first's refund and computes zero.
        with db.transaction() as conn:
            first = settle_task_close(tid, reason="test", connection=conn)
            second = settle_task_close(tid, reason="test", connection=conn)
        assert first == REWARD
        assert second == 0
        assert _count_refunds(tid) == 1

        # The API close returns nothing more on top of that.
        r = c.post(
            f"/api/tasks/{tid}/archive",
            headers=_auth(USER_A),
            json={"confirm": True},
        )
        assert r.status_code == 200
        assert r.get_json()["refunded_units"] == 0
        assert _count_refunds(tid) == 1

        # Closing again is refused before any money code runs.
        r = c.post(
            f"/api/tasks/{tid}/archive",
            headers=_auth(USER_A),
            json={"confirm": True},
        )
        assert r.status_code == 409

        # A later delete settles once more → zero (already refunded).
        r = c.post(
            f"/api/tasks/{tid}/delete",
            headers=_auth(USER_A),
            json={"confirm": True},
        )
        assert r.status_code == 200
        assert r.get_json()["refunded_units"] == 0
        assert _count_refunds(tid) == 1

        # The final delete is a clean 404, no money path.
        r = c.post(
            f"/api/tasks/{tid}/delete",
            headers=_auth(USER_A),
            json={"confirm": True},
        )
        assert r.status_code == 404


def _count_refunds(tid: int) -> int:
    with db.get_connection() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM ledger "
                "WHERE entry_type = 'credit' AND reference_type = 'task' "
                "AND reference_id GLOB ?",
                (f"task_refund:{tid}:*",),
            ).fetchone()["c"]
        )


# ════════════════════════════════════════════════════════════════════
# 4. Archive: release every unfinished start, refund the remainder
# ════════════════════════════════════════════════════════════════════


class TestScenario4Archive:
    def test_archive_releases_reservations_and_refunds_remainder(
        self, monkeypatch, tmp_path
    ):
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        _start(c, tid, USER_B)
        _start(c, tid, USER_C)
        assert claimed_capacity(tid) == 2

        budget = task_budget(tid)
        assert budget["reserved_units"] == 2 * REWARD

        advertiser_before = _available(USER_A)
        r = c.post(
            f"/api/tasks/{tid}/archive",
            headers=_auth(USER_A),
            json={"confirm": True},
        )
        assert r.status_code == 200
        data = r.get_json()
        # Both proofless reservations released into the settlement...
        assert data["released_reservations"] == 2
        # ...and with no proofs the WHOLE funded pool goes back to the
        # advertiser (pool = one cycle's reward_units snapshot).
        assert data["refunded_units"] == REWARD
        assert _available(USER_A) - advertiser_before == REWARD

        # Execution records kept with the timeout status.
        for uid in (USER_B, USER_C):
            row = _row(uid, tid)
            assert row["status"] == db.USER_TASK_STATUS_EXPIRED
            assert row["started_at"] is not None
            assert row["reserved_until"] is not None

        # Budget picture after the close: nothing claimed, nothing
        # left to refund, history intact.
        budget = task_budget(tid)
        assert budget["reserved_units"] == 0
        assert budget["refundable_units"] == 0
        assert budget["refunded_units"] == REWARD

        # The archived task is out of the catalog.
        resp = c.get("/api/tasks", headers=_auth(USER_A))
        assert tid not in [t["id"] for t in resp.get_json()["tasks"]]


# ════════════════════════════════════════════════════════════════════
# 5. Pending proofs are never lost in an archive
# ════════════════════════════════════════════════════════════════════


class TestScenario5PendingProof:
    def test_archive_keeps_pending_proof_money(
        self, monkeypatch, tmp_path
    ):
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        _start(c, tid, USER_B)
        r = _submit(c, tid, USER_B)
        assert r.status_code == 200
        _start(c, tid, USER_C)

        # B's pending proof is an obligation; C's start is a claim.
        budget = task_budget(tid)
        assert budget["obligation_units"] == REWARD
        assert budget["reserved_units"] == REWARD

        advertiser_before = _available(USER_A)
        r = c.post(
            f"/api/tasks/{tid}/archive",
            headers=_auth(USER_A),
            json={"confirm": True},
        )
        assert r.status_code == 200
        data = r.get_json()
        # Only C (proofless) was released; B's cycle is untouched.
        # Refund = pool − obligation = 0: the whole budget is still
        # owed to B's proof, and the proof keeps it.
        assert data["released_reservations"] == 1
        assert data["refunded_units"] == 0
        assert _available(USER_A) - advertiser_before == 0

        # The proof and its awaiting-review state survive the archive.
        row = _row(USER_B, tid)
        assert row["status"] == db.USER_TASK_STATUS_STARTED
        assert _pending_submission(tid)

        # The reviewer's decision still pays the worker AFTER the
        # archive — the obligation was protected, money is not lost.
        sid = _pending_submission(tid)
        before = _available(USER_B)
        ManualReviewService.decide(USER_A, tid, sid, approve=True)
        assert _available(USER_B) - before == REWARD
        assert _row(USER_B, tid)["status"] == db.USER_TASK_STATUS_COMPLETED


# ════════════════════════════════════════════════════════════════════
# 6. Delete keeps every financial and execution row
# ════════════════════════════════════════════════════════════════════


class TestScenario6DeleteKeepsHistory:
    def test_delete_preserves_financial_and_execution_history(
        self, monkeypatch, tmp_path
    ):
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        _start(c, tid, USER_B)
        r = _submit(c, tid, USER_B)
        assert r.status_code == 200
        _start(c, tid, USER_C)

        counts_before = _history_counts(tid)
        advertiser_before = _available(USER_A)

        r = c.post(
            f"/api/tasks/{tid}/delete",
            headers=_auth(USER_A),
            json={"confirm": True},
        )
        assert r.status_code == 200
        data = r.get_json()
        assert data["deleted"] is True
        # Proofless C released, B's pending proof protected: refund =
        # pool − obligation = 0 (everything is owed to that proof).
        assert data["released_reservations"] == 1
        assert data["refunded_units"] == 0

        # Nothing financial/execution disappeared — only the surface.
        # Every historical row (user_tasks, submissions, funding, the
        # original hold) stays; with refund 0 even the ledger is
        # byte-identical at this point.
        counts_after = _history_counts(tid)
        assert counts_after["user_tasks"] == counts_before["user_tasks"]
        assert (
            counts_after["task_submissions"]
            == counts_before["task_submissions"]
        )
        assert counts_after["task_funding"] == counts_before["task_funding"]
        assert counts_after["hold"] == counts_before["hold"]
        # refund was 0 → no ledger row was added or removed at all.
        assert counts_after["ledger_task"] == counts_before["ledger_task"]
        task = db.get_task(tid)
        assert task is not None
        assert task["deleted_at"] is not None
        assert _available(USER_A) - advertiser_before == 0

        # Hidden from the catalog...
        resp = c.get("/api/tasks", headers=_auth(USER_A))
        assert tid not in [t["id"] for t in resp.get_json()["tasks"]]

        # ...but the protected proof still settles on review.
        sid = _pending_submission(tid)
        before = _available(USER_B)
        ManualReviewService.decide(USER_A, tid, sid, approve=True)
        assert _available(USER_B) - before == REWARD

        # Second delete: clean 404, no second money movement.
        r = c.post(
            f"/api/tasks/{tid}/delete",
            headers=_auth(USER_A),
            json={"confirm": True},
        )
        assert r.status_code == 404


def _history_counts(tid: int) -> dict:
    with db.get_connection() as conn:
        out = {}
        for name, sql in (
            ("user_tasks", "SELECT COUNT(*) c FROM user_tasks WHERE task_id=?"),
            (
                "task_submissions",
                "SELECT COUNT(*) c FROM task_submissions WHERE task_id=?",
            ),
            (
                "task_funding",
                "SELECT COUNT(*) c FROM task_funding WHERE task_id=?",
            ),
        ):
            out[name] = int(conn.execute(sql, (tid,)).fetchone()["c"])
        out["ledger_task"] = int(
            conn.execute(
                "SELECT COUNT(*) c FROM ledger "
                "WHERE reference_type='task' "
                "AND (reference_id LIKE ? OR reference_id GLOB ?)",
                (f"%{tid}%", f"*:{tid}:*"),
            ).fetchone()["c"]
        )
        # the funding hold itself must still exist verbatim
        out["hold"] = int(
            conn.execute(
                "SELECT COUNT(*) c FROM ledger "
                "WHERE reference_id LIKE 'task_funding:%' "
                "AND reference_id LIKE ?",
                (f"%{tid}%",),
            ).fetchone()["c"]
        )
    return out


# ════════════════════════════════════════════════════════════════════
# 7. Timeout and proof submission never fight
# ════════════════════════════════════════════════════════════════════


class TestScenario7Race:
    def test_timeout_and_proof_submission_never_conflict(
        self, monkeypatch, tmp_path
    ):
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        # (a) The deadline wins first → the claim cannot land.
        _start(c, tid, USER_B)
        _force_lapsed(tid, [USER_B])
        r = _submit(c, tid, USER_B)
        assert r.status_code == 409
        assert r.get_json()["error"] == "reservation_expired"
        assert _count_subs(tid) == 0
        assert sweep_expired_reservations() >= 1
        assert _row(USER_B, tid)["status"] == db.USER_TASK_STATUS_EXPIRED

        # (b) The proof lands first → the timeout must NOT take it.
        _start(c, tid, USER_C)
        r = _submit(c, tid, USER_C)
        assert r.status_code == 200
        _force_lapsed(tid, [USER_C])
        assert sweep_expired_reservations() == 0
        row = _row(USER_C, tid)
        assert row["status"] == db.USER_TASK_STATUS_STARTED

        # A start-press in the same window cannot release it either —
        # the live proof owns the cycle until the reviewer decides.
        r = _start(c, tid, USER_C)
        assert r.status_code == 409
        assert _row(USER_C, tid)["status"] == db.USER_TASK_STATUS_STARTED

        # The protected proof approves normally and pays once.
        sid = _pending_submission(tid)
        before = _available(USER_C)
        ManualReviewService.decide(USER_A, tid, sid, approve=True)
        assert _available(USER_C) - before == REWARD
        assert _row(USER_C, tid)["status"] == db.USER_TASK_STATUS_COMPLETED

        # (c) With the decision landed (cycle terminal), the lapsed
        # record from (a) stays as history — the reward total paid for
        # this task is exactly one cycle.
        budget = task_budget(tid)
        assert budget["paid_units"] == REWARD
        assert budget["refunded_units"] == 0  # still open, never settled


# ════════════════════════════════════════════════════════════════════
# 8. Timeouts that pass while the service is down settle on restart
# ════════════════════════════════════════════════════════════════════


class TestScenario8Restart:
    def test_startup_sweep_continues_after_restart(
        self, monkeypatch, tmp_path
    ):
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        _start(c, tid, USER_B)
        _start(c, tid, USER_C)
        _force_lapsed(tid, [USER_B, USER_C])

        # Service "down": nothing ran at the deadline.
        assert _row(USER_B, tid)["status"] == db.USER_TASK_STATUS_STARTED
        assert _row(USER_C, tid)["status"] == db.USER_TASK_STATUS_STARTED

        # Both entrypoints call this exact function after init_db().
        for source in ("bot.py", "serve_miniapp.py"):
            with open(source, encoding="utf-8") as fh:
                text = fh.read()
            assert "sweep_expired_reservations" in text, source

        # The startup sweep (what runs on boot) collects both.
        assert sweep_expired_reservations() == 2
        for uid in (USER_B, USER_C):
            row = _row(uid, tid)
            assert row["status"] == db.USER_TASK_STATUS_EXPIRED
            assert row["started_at"] is not None

        # Claims released → the whole funded pool is refundable again
        # for the next close.
        budget = task_budget(tid)
        assert budget["reserved_units"] == 0
        assert budget["refundable_units"] == REWARD
        assert claimed_capacity(tid) == 0


# ════════════════════════════════════════════════════════════════════
# Migration: missing deadlines are backfilled; committed deadlines
# are never re-anchored by a restart or a task-policy change
# ════════════════════════════════════════════════════════════════════


class TestMigrationBackfill:
    def test_init_db_backfills_legacy_started_rows_with_30_minutes(
        self, monkeypatch, tmp_path
    ):
        """A STARTED row with no deadline gets started_at + the
        task's effective window — here the 30-minute default (the
        task sets no policy)."""
        db_path = _env(monkeypatch, tmp_path)
        tid = _create_task()

        # A pre-timeout row: started, deadline never set.
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO user_tasks "
                "(user_id, task_id, status, started_at, reserved_until) "
                "VALUES (?, ?, ?, ?, NULL)",
                (USER_D, tid, db.USER_TASK_STATUS_STARTED, "2026-01-01 00:00:00"),
            )

        db.init_db(db_path)  # startup migration run
        row = _row(USER_D, tid)
        assert row["reserved_until"] is not None
        deadline = datetime.fromisoformat(str(row["reserved_until"]))
        started = datetime(2026, 1, 1, tzinfo=timezone.utc)
        assert deadline == started + timedelta(minutes=30)

        # Re-running must not move an already-backfilled deadline.
        db.init_db(db_path)
        assert _row(USER_D, tid)["reserved_until"] == row["reserved_until"]


class TestMigrationAttemptDeadlineStability:
    def test_init_db_preserves_existing_started_deadline(
        self, monkeypatch, tmp_path
    ):
        """A legacy started row whose stored deadline disagrees with
        the task's effective window is committed history: init_db
        must NOT re-anchor it (the old behaviour rewrote it to
        started_at + 30 and silently shortened a 90-minute attempt)."""
        db_path = _env(monkeypatch, tmp_path)
        tid = _create_task()  # no policy → 30-minute default
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO user_tasks "
                "(user_id, task_id, status, started_at, reserved_until) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    USER_D,
                    tid,
                    db.USER_TASK_STATUS_STARTED,
                    "2026-01-01 00:00:00",
                    "2026-01-01T01:30:00+00:00",  # legacy 90-minute window
                ),
            )

        db.init_db(db_path)
        row = _row(USER_D, tid)
        assert row["reserved_until"] == "2026-01-01T01:30:00+00:00"

        db.init_db(db_path)  # service restart
        assert _row(USER_D, tid)["reserved_until"] == (
            "2026-01-01T01:30:00+00:00"
        )

    def test_attempt_deadline_survives_policy_change_and_init_db(
        self, monkeypatch, tmp_path
    ):
        """A real 10-minute attempt keeps its committed 10-minute
        deadline when the task policy changes to 1440 and init_db
        runs again (a service restart)."""
        db_path = _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task(reservation_minutes=10)
        assert _start(c, tid, USER_B).status_code == 200
        before = _row(USER_B, tid)
        assert before["started_at"] is not None
        assert before["reserved_until"] is not None

        _set_reservation_minutes(tid, 1440)
        db.init_db(db_path)
        after = _row(USER_B, tid)
        assert after["started_at"] == before["started_at"]
        assert after["reserved_until"] == before["reserved_until"]

        started = datetime.fromisoformat(before["started_at"])
        deadline = datetime.fromisoformat(before["reserved_until"])
        assert deadline - started == timedelta(minutes=10)

        # Restarting again must not move it either.
        db.init_db(db_path)
        again = _row(USER_B, tid)
        assert again["started_at"] == before["started_at"]
        assert again["reserved_until"] == before["reserved_until"]

    def test_attempt_deadline_survives_policy_change_to_shorter_window(
        self, monkeypatch, tmp_path
    ):
        """A 24-hour attempt is not shortened when the task policy
        changes to the 10-minute minimum before init_db/restart."""
        db_path = _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task(reservation_minutes=1440)
        assert _start(c, tid, USER_B).status_code == 200
        before = _row(USER_B, tid)

        _set_reservation_minutes(tid, 10)
        db.init_db(db_path)
        after = _row(USER_B, tid)
        assert after["started_at"] == before["started_at"]
        assert after["reserved_until"] == before["reserved_until"]

        started = datetime.fromisoformat(before["started_at"])
        deadline = datetime.fromisoformat(before["reserved_until"])
        assert deadline - started == timedelta(minutes=1440)


class TestStartDeadlineAccuracy:
    def test_started_at_and_deadline_share_one_instant(
        self, monkeypatch, tmp_path
    ):
        """started_at and reserved_until are derived from the SAME
        start instant, so the difference is exactly the task's chosen
        window at the floor/middle/ceiling (10/45/1440 minutes)."""
        _env(monkeypatch, tmp_path)
        c = _client()
        fixed = "2026-06-01T12:00:00+00:00"
        monkeypatch.setattr(
            task_start, "_utcnow_text", lambda now=None: fixed
        )

        for minutes in (10, 45, 1440):
            tid = _create_task(reservation_minutes=minutes)
            assert _start(c, tid, USER_B).status_code == 200
            row = _row(USER_B, tid)
            assert row["started_at"] == fixed
            expected = (
                datetime.fromisoformat(fixed)
                + timedelta(minutes=minutes)
            ).isoformat()
            assert row["reserved_until"] == expected
            assert (
                datetime.fromisoformat(row["reserved_until"])
                - datetime.fromisoformat(row["started_at"])
                == timedelta(minutes=minutes)
            )


# ════════════════════════════════════════════════════════════════════
# 10. The advertiser's chosen timeout + review vs execution clocks
# ════════════════════════════════════════════════════════════════════


class TestChosenTimeout:
    def test_chosen_timeout_anchors_and_expires(
        self, monkeypatch, tmp_path
    ):
        """The deadline follows the task's OWN window: a 10-minute
        task expires on its 10-minute clock, a 24-hour task is still
        inside its window long after the default would have closed."""
        _env(monkeypatch, tmp_path)
        c = _client()

        tid10 = _create_task(reservation_minutes=10)
        assert _start(c, tid10, USER_B).status_code == 200
        row = _row(USER_B, tid10)
        remaining = _deadline_remaining(row)
        assert 9 * 60 < remaining <= 10 * 60 + 5
        assert is_reservation_expired(row, db.get_task(tid10)) is False

        # The 10-minute window closes with no proof → timeout record,
        # claim released, record kept.
        _force_lapsed(tid10, [USER_B])
        assert sweep_expired_reservations() >= 1
        assert (
            _row(USER_B, tid10)["status"] == db.USER_TASK_STATUS_EXPIRED
        )
        assert task_budget(tid10)["refundable_units"] == REWARD

        # A 24-hour task anchors to ITS ceiling, not the default.
        tid_day = _create_task(reservation_minutes=1440)
        assert _start(c, tid_day, USER_C).status_code == 200
        row = _row(USER_C, tid_day)
        remaining = _deadline_remaining(row)
        assert 1439 * 60 < remaining <= 1440 * 60 + 5
        assert sweep_expired_reservations() == 0
        assert (
            _row(USER_C, tid_day)["status"] == db.USER_TASK_STATUS_STARTED
        )

    def test_review_outlives_the_execution_window(
        self, monkeypatch, tmp_path
    ):
        """Execution timeout and proof review are SEPARATE clocks: a
        proof submitted in time owns the cycle — the deadline passes
        while review is pending and nothing ends the cycle or frees
        the money; only the reviewer's decision moves it (paid once)."""
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task(reservation_minutes=10)

        assert _start(c, tid, USER_C).status_code == 200
        # The proof lands INSIDE the 10-minute window.
        assert _submit(c, tid, USER_C).status_code == 200

        # The execution deadline itself now passes...
        _force_lapsed(tid, [USER_C])
        row = _row(USER_C, tid)
        assert is_reservation_expired(row, db.get_task(tid)) is True

        # ...but the pending review owns the cycle: no sweep may touch
        # it, the cycle stays started, the claim stays accounted and
        # no part of the pool becomes refundable.
        assert sweep_expired_reservations() == 0
        row = _row(USER_C, tid)
        assert row["status"] == db.USER_TASK_STATUS_STARTED
        assert claimed_capacity(tid) >= 1
        budget = task_budget(tid)
        assert budget["refundable_units"] == 0

        # The reviewer decides → the worker is paid EXACTLY once and
        # the budget reconciles without any duplicate movement.
        sid = _pending_submission(tid)
        before = _available(USER_C)
        ManualReviewService.decide(USER_A, tid, sid, approve=True)
        assert _available(USER_C) - before == REWARD
        assert (
            _row(USER_C, tid)["status"] == db.USER_TASK_STATUS_COMPLETED
        )
        budget = task_budget(tid)
        assert budget["paid_units"] == REWARD
        assert budget["refunded_units"] == 0


# ════════════════════════════════════════════════════════════════════
# Periodic in-service sweeper (expiry applies BY ITSELF while the
# service runs — no startup check, no user request)
# ════════════════════════════════════════════════════════════════════


class TestPeriodicSweeper:
    def test_periodic_sweeper_expires_without_any_user_request(
        self, monkeypatch, tmp_path
    ):
        """The running service flips a lapsed cycle to 'expired' on
        its own — after this setup not a single request is made."""
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()
        _start(c, tid, USER_B)  # last user action of the scenario
        _force_lapsed(tid, [USER_B])

        # Several tests invoke bot.main() with mocks, and production
        # main() legitimately starts the DEFAULT-interval sweeper —
        # a leftover thread would make start_sweeper() no-op here and
        # its 30s cadence would outlive this test's 3s window.  Take
        # ownership of the lifecycle: disarm first, then run OUR fast
        # tick.  (stop_sweeper() stops whichever thread is live —
        # they share the same stop event.)
        task_capacity.stop_sweeper()
        task_capacity.start_sweeper(interval_seconds=0.05)
        try:
            owned = task_capacity._sweeper_thread
            assert owned is not None and owned.is_alive()
            deadline = time.time() + 3.0
            while time.time() < deadline:
                if (
                    _row(USER_B, tid)["status"]
                    == db.USER_TASK_STATUS_EXPIRED
                ):
                    break
                time.sleep(0.02)
        finally:
            task_capacity.stop_sweeper()

        row = _row(USER_B, tid)
        assert row["status"] == db.USER_TASK_STATUS_EXPIRED
        assert row["started_at"] is not None
        assert row["reserved_until"] is not None
        assert claimed_capacity(tid) == 0
        # budget claim released too (read-side effect of the expiry)
        assert task_budget(tid)["reserved_units"] == 0

        # Both entrypoints start this sweeper alongside rate_worker.
        for source in ("bot.py", "serve_miniapp.py"):
            with open(source, encoding="utf-8") as fh:
                assert "start_sweeper(" in fh.read(), source

    def test_sweeper_never_releases_a_live_proof(
        self, monkeypatch, tmp_path
    ):
        """A pending review and an in-flight verification survive the
        periodic tick even with deadlines far in the past."""
        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        # live proof 1: awaiting the reviewer's decision
        _start(c, tid, USER_B)
        assert _submit(c, tid, USER_B).status_code == 200
        # live proof 2: auto verification still in flight
        _start(c, tid, USER_C)
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO task_submissions "
                "(user_id, task_id, attempt_number, status, "
                " idempotency_key) VALUES (?, ?, 1, 'submitted', ?)",
                (USER_C, tid, "live-inflight"),
            )
        _force_lapsed(tid, [USER_B, USER_C])

        released = task_capacity.run_sweep_once()
        assert released == 0
        for uid in (USER_B, USER_C):
            assert _row(uid, tid)["status"] == db.USER_TASK_STATUS_STARTED

    def test_sweep_tick_is_single_copy(self, monkeypatch, tmp_path):
        """While another process holds the sweep flock, the tick
        skips entirely (no second settlement copy runs)."""
        _env(monkeypatch, tmp_path)
        _create_task()
        try:
            import fcntl
        except ImportError:  # pragma: no cover — POSIX CI has it
            import unittest

            raise unittest.SkipTest("fcntl unavailable")
        lock_path = task_capacity._sweep_lock_path()
        with open(lock_path, "a+", encoding="utf-8") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            # another "process" (separate fd) owns the lock → skip
            assert task_capacity.run_sweep_once() is None
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        # lock released → the tick runs normally (0 rows here)
        assert task_capacity.run_sweep_once() == 0
