"""
Post-Close Decision Settlement — released obligations return at once
====================================================================

The advertiser-money review's six mandatory scenarios: a proof that a
close settlement (archive/delete) withheld must NEVER stay reserved
once its verdict lands as a rejection/failure, while an approval must
pay exactly once and re-settlement must never duplicate a refund.

1. ``test_archive_then_reject_refunds_immediately`` — reviewer
   rejects a pending proof after ARCHIVE → the obligation is released
   and paid back to the advertiser automatically, with one clear
   ledger movement.
2. ``test_delete_then_reject_refunds_immediately`` — same through the
   delete (safe-hide) path.
3. ``test_archive_then_auto_verification_failure_refunds`` — a
   verification that was in flight during ARCHIVE and ends FAILED
   releases its withheld reserve automatically (no future manual
   settlement waits).
4. ``test_approve_after_close_pays_the_reward_exactly_once`` — the
   approval path still pays the worker once and moves no refund.
5. ``test_repeated_settlement_never_duplicates_a_refund`` — replaying
   the hook and a direct settlement pays zero extra units.
6. ``test_no_unowed_money_stays_reserved_after_all_verdicts`` —
   close with BOTH a pending proof and an in-flight verification,
   decide everything: final budget shows nothing reserved, nothing
   unowed, nothing stuck.
7. ``test_settlement_retry_after_first_failure_succeeds`` — the
   verdict commits, the settlement blows up once, and retrying the
   SAME decision re-runs only the settlement (never the decision):
   money lands exactly once.
8. ``test_retry_never_duplicates_a_ledger_entry`` — hammering every
   retry surface (decision replay, direct settlement, store-level
   re-write) keeps exactly ONE refund row and one wallet movement.

Every scenario runs against a temporary SQLite file — no production
wallet or ledger is ever touched.
"""

from __future__ import annotations

import json

import db
import task_settlement
from manual_task import ManualReviewService
from task_capacity import claimed_capacity
from task_settlement import (
    settle_task_close,
    settle_task_if_closed,
    task_budget,
)
from task_submission import TaskSubmissionService
from task_submission_store import TaskSubmissionStore

from test_task_timeout_settlement import (
    REWARD,
    USER_A,
    USER_B,
    USER_C,
    _auth,
    _available,
    _client,
    _create_task,
    _pending_submission,
    _start,
    _submit,
)


def _close(c, tid: int, verb: str):
    return c.post(
        f"/api/tasks/{tid}/{verb}",
        headers=_auth(USER_A),
        json={"confirm": True},
    )


def _insert_inflight_claim(tid: int, uid: int) -> int:
    """A claim in the exact shape the auto pipeline leaves mid-flight:
    status 'submitted', approval NULL (not approval-gated), created
    for the CURRENT cycle."""
    with db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO task_submissions "
            "(user_id, task_id, attempt_number, status, idempotency_key) "
            "VALUES (?, ?, 1, 'submitted', ?)",
            (uid, tid, f"inflight-{uid}-{tid}"),
        )
        return int(cur.lastrowid)


def _refund_rows(tid: int) -> list[dict]:
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT reference_id, amount_units, metadata FROM ledger "
            "WHERE entry_type = 'credit' AND reference_type = 'task' "
            "AND reference_id GLOB ? ORDER BY id",
            (f"task_refund:{tid}:*",),
        ).fetchall()
    return [dict(r) for r in rows]


def _fail_submission(sid: int) -> None:
    """The exact terminal write ``TaskSubmissionService`` performs at
    verification step13 when the verifier returns FAILED/ERROR."""
    TaskSubmissionStore.record_verification_result(
        sid, db.SUBMISSION_STATUS_FAILED, "verifier mismatch"
    )


# ════════════════════════════════════════════════════════════════════
# 1. Archive → reject → automatic refund
# ════════════════════════════════════════════════════════════════════


class TestArchiveThenReject:
    def test_archive_then_reject_refunds_immediately(
        self, monkeypatch, tmp_path
    ):
        from test_task_timeout_settlement import _env

        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()
        _start(c, tid, USER_B)
        assert _submit(c, tid, USER_B).status_code == 200

        # The proof owns the whole pool: the close withholds it.
        budget = task_budget(tid)
        assert budget["obligation_units"] == REWARD
        advertiser_before = _available(USER_A)
        r = _close(c, tid, "archive")
        assert r.status_code == 200
        assert r.get_json()["refunded_units"] == 0
        assert _available(USER_A) == advertiser_before  # nothing yet

        # The reviewer then REJECTS — the obligation must return now.
        sid = _pending_submission(tid)
        ManualReviewService.decide(USER_A, tid, sid, approve=False)

        assert _available(USER_A) - advertiser_before == REWARD

        # One clear ledger movement whose reason names this event.
        rows = _refund_rows(tid)
        assert len(rows) == 1
        assert rows[0]["reference_id"] == f"task_refund:{tid}:1"
        assert rows[0]["amount_units"] == REWARD
        assert json.loads(rows[0]["metadata"])["reason"] == (
            "proof_failed_after_close"
        )

        # Nothing unowed remains reserved anywhere.
        budget = task_budget(tid)
        assert budget["obligation_units"] == 0
        assert budget["reserved_units"] == 0
        assert budget["refundable_units"] == 0
        assert budget["refunded_units"] == REWARD

        # A replay of the settlement pays nothing extra.
        with db.transaction() as conn:
            assert settle_task_close(
                tid, reason="proof_failed_after_close", connection=conn
            ) == 0
        assert len(_refund_rows(tid)) == 1


# ════════════════════════════════════════════════════════════════════
# 2. Delete → reject → automatic refund
# ════════════════════════════════════════════════════════════════════


class TestDeleteThenReject:
    def test_delete_then_reject_refunds_immediately(
        self, monkeypatch, tmp_path
    ):
        from test_task_timeout_settlement import _env

        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()
        _start(c, tid, USER_B)
        assert _submit(c, tid, USER_B).status_code == 200

        advertiser_before = _available(USER_A)
        r = _close(c, tid, "delete")
        assert r.status_code == 200
        data = r.get_json()
        assert data["deleted"] is True
        assert data["mode"] == "hidden"
        assert data["refunded_units"] == 0  # obligation withheld
        assert _available(USER_A) == advertiser_before

        # The task row still exists (hidden) and the decision path is
        # unaffected by the hide — reject releases the money anyway.
        task = db.get_task(tid)
        assert task is not None and task["deleted_at"] is not None
        sid = _pending_submission(tid)
        ManualReviewService.decide(USER_A, tid, sid, approve=False)

        assert _available(USER_A) - advertiser_before == REWARD
        rows = _refund_rows(tid)
        assert len(rows) == 1
        assert rows[0]["amount_units"] == REWARD

        budget = task_budget(tid)
        assert budget["obligation_units"] == 0
        assert budget["reserved_units"] == 0
        assert budget["refundable_units"] == 0


# ════════════════════════════════════════════════════════════════════
# 3. Archive → auto verification failure → automatic refund
# ════════════════════════════════════════════════════════════════════


class TestArchiveThenAutoFailure:
    def test_archive_then_auto_verification_failure_refunds(
        self, monkeypatch, tmp_path
    ):
        from test_task_timeout_settlement import _env

        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()
        _start(c, tid, USER_C)

        # Verification in flight: claim committed, verdict not yet.
        sid = _insert_inflight_claim(tid, USER_C)
        budget = task_budget(tid)
        assert budget["reserved_units"] == REWARD  # withheld by reserve
        assert budget["obligation_units"] == 0

        advertiser_before = _available(USER_A)
        r = _close(c, tid, "archive")
        assert r.status_code == 200
        # live in-flight proof: not released, not refunded — its
        # outcome still decides the money.
        assert r.get_json()["released_reservations"] == 0
        assert r.get_json()["refunded_units"] == 0
        assert _available(USER_A) == advertiser_before

        # The verification now ENDS IN FAILURE → the hook releases the
        # reserve on the spot; nothing waits for a future manual run.
        _fail_submission(sid)
        assert _available(USER_A) - advertiser_before == REWARD

        rows = _refund_rows(tid)
        assert len(rows) == 1
        assert rows[0]["amount_units"] == REWARD
        assert json.loads(rows[0]["metadata"])["reason"] == (
            "proof_failed_after_close"
        )

        budget = task_budget(tid)
        assert budget["reserved_units"] == 0
        assert budget["obligation_units"] == 0
        assert budget["refundable_units"] == 0
        assert claimed_capacity(tid) == 0


# ════════════════════════════════════════════════════════════════════
# 4. Approve after close → reward once, no refund
# ════════════════════════════════════════════════════════════════════


class TestApproveAfterClose:
    def test_approve_after_close_pays_the_reward_exactly_once(
        self, monkeypatch, tmp_path
    ):
        from test_task_timeout_settlement import _env

        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()
        _start(c, tid, USER_B)
        assert _submit(c, tid, USER_B).status_code == 200

        advertiser_before = _available(USER_A)
        assert _close(c, tid, "archive").status_code == 200
        assert _refund_rows(tid) == []  # obligation withheld, not paid

        sid = _pending_submission(tid)
        worker_before = _available(USER_B)
        ManualReviewService.decide(USER_A, tid, sid, approve=True)

        # The worker is paid exactly once...
        assert _available(USER_B) - worker_before == REWARD
        # ...and no refund moved: the obligation became the reward.
        assert _available(USER_A) == advertiser_before
        assert _refund_rows(tid) == []

        budget = task_budget(tid)
        assert budget["paid_units"] == REWARD
        assert budget["obligation_units"] == 0
        assert budget["refundable_units"] == 0

        # Replaying the approval must not pay a second time.
        ManualReviewService.decide(USER_A, tid, sid, approve=True)
        assert _available(USER_B) - worker_before == REWARD
        assert _available(USER_A) == advertiser_before
        assert len(_refund_rows(tid)) == 0


# ════════════════════════════════════════════════════════════════════
# 5. Repeated settlement never duplicates a refund
# ════════════════════════════════════════════════════════════════════


class TestNoDoubleSettlement:
    def test_repeated_settlement_never_duplicates_a_refund(
        self, monkeypatch, tmp_path
    ):
        from test_task_timeout_settlement import _env

        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()
        _start(c, tid, USER_B)
        assert _submit(c, tid, USER_B).status_code == 200

        advertiser_before = _available(USER_A)
        assert _close(c, tid, "archive").status_code == 200
        ManualReviewService.decide(
            USER_A, tid, _pending_submission(tid), approve=False
        )
        assert _available(USER_A) - advertiser_before == REWARD
        assert len(_refund_rows(tid)) == 1

        # Every further settlement surface pays zero, forever:
        # the public hook (task is closed, verdict already terminal)...
        assert settle_task_if_closed(
            tid, reason="proof_failed_after_close"
        ) == 0
        # ...a direct settlement inside a transaction...
        with db.transaction() as conn:
            assert settle_task_close(tid, reason="retry", connection=conn) == 0
        # ...and a second close attempt through the API (delete after
        # archive) which re-runs the whole release+settle pipeline.
        assert _close(c, tid, "delete").status_code == 200
        with db.transaction() as conn:
            assert settle_task_close(tid, reason="retry", connection=conn) == 0

        # Wallet moved EXACTLY once; ledger holds EXACTLY one refund.
        assert _available(USER_A) - advertiser_before == REWARD
        assert len(_refund_rows(tid)) == 1


# ════════════════════════════════════════════════════════════════════
# 6. Nothing unowed stays reserved after all verdicts
# ════════════════════════════════════════════════════════════════════


class TestNothingStuckAfterAllVerdicts:
    def test_no_unowed_money_stays_reserved_after_all_verdicts(
        self, monkeypatch, tmp_path
    ):
        from test_task_timeout_settlement import _env

        _env(monkeypatch, tmp_path)
        c = _client()
        tid = _create_task()

        # Two unfinished proofs at close: one awaiting review (B) and
        # one mid-verification (C).
        _start(c, tid, USER_B)
        assert _submit(c, tid, USER_B).status_code == 200
        _start(c, tid, USER_C)
        sid_c = _insert_inflight_claim(tid, USER_C)

        advertiser_before = _available(USER_A)
        assert _close(c, tid, "archive").status_code == 200
        assert _available(USER_A) == advertiser_before  # both withheld

        # Verdict 1: B rejected → hook runs but the pool is still
        # claimed by C's in-flight verification — nothing premature.
        ManualReviewService.decide(
            USER_A, tid, _pending_submission(tid), approve=False
        )
        assert _available(USER_A) == advertiser_before
        assert _refund_rows(tid) == []

        # Verdict 2: C fails → the last claim disappears and the whole
        # pool returns — automatically, right now.
        _fail_submission(sid_c)
        assert _available(USER_A) - advertiser_before == REWARD

        # Final budget: every proof decided → NOTHING stays reserved,
        # NOTHING owed, NOTHING stuck.
        budget = task_budget(tid)
        assert budget["obligation_units"] == 0
        assert budget["reserved_units"] == 0
        assert budget["refundable_units"] == 0
        assert budget["paid_units"] == 0
        assert budget["refunded_units"] == REWARD
        assert claimed_capacity(tid) == 0

        # Belt and braces: every settlement entry point pays zero now.
        assert settle_task_if_closed(
            tid, reason="proof_failed_after_close"
        ) == 0
        with db.transaction() as conn:
            assert settle_task_close(tid, reason="final", connection=conn) == 0
        assert len(_refund_rows(tid)) == 1
        assert _available(USER_A) - advertiser_before == REWARD


# ════════════════════════════════════════════════════════════════════
# Retry contract: verdict committed + settlement failed → retry the
# settlement ONLY — never the decision, never a second refund
# ════════════════════════════════════════════════════════════════════


class TestSettlementRetry:
    @staticmethod
    def _flaky_settlement(monkeypatch, failures: int):
        """Replace the hook with one that raises `failures` times
        (simulating a crashed settlement AFTER the verdict commit),
        then delegates to the real implementation."""
        real = task_settlement.settle_task_if_closed
        calls = {"n": 0}

        def flaky(task_id, *, reason):
            calls["n"] += 1
            if calls["n"] <= failures:
                raise RuntimeError("injected settlement failure")
            return real(task_id, reason=reason)

        monkeypatch.setattr(
            task_settlement, "settle_task_if_closed", flaky
        )
        return calls

    @staticmethod
    def _closed_task_with_pending_proof(c):
        tid = _create_task()
        _start(c, tid, USER_B)
        assert _submit(c, tid, USER_B).status_code == 200
        assert _close(c, tid, "archive").status_code == 200
        assert _refund_rows(tid) == []  # obligation withheld at close
        return tid

    def test_settlement_retry_after_first_failure_succeeds(
        self, monkeypatch, tmp_path
    ):
        from test_task_timeout_settlement import _env

        _env(monkeypatch, tmp_path)
        c = _client()
        tid = self._closed_task_with_pending_proof(c)
        sid = _pending_submission(tid)
        advertiser_before = _available(USER_A)
        calls = self._flaky_settlement(monkeypatch, failures=1)

        # Attempt 1: the verdict COMMITS, then the settlement blows up.
        try:
            ManualReviewService.decide(USER_A, tid, sid, approve=False)
            raise AssertionError("expected the injected failure")
        except RuntimeError as exc:
            assert "injected settlement failure" in str(exc)

        # Verdict is durable (decided exactly once), money not moved.
        record = TaskSubmissionStore.get_submission(sid)
        assert record.approval_status == db.SUBMISSION_APPROVAL_REJECTED
        assert record.status == db.SUBMISSION_STATUS_FAILED
        assert _available(USER_A) == advertiser_before
        assert _refund_rows(tid) == []

        # Retry the SAME decision: the CAS-loses branch re-runs ONLY
        # the settlement — the decision itself never repeats.
        outcome = ManualReviewService.decide(
            USER_A, tid, sid, approve=False
        )
        assert outcome.state == "rejected"
        assert calls["n"] >= 2

        # Money landed exactly once; verdict still the same single one.
        assert _available(USER_A) - advertiser_before == REWARD
        assert len(_refund_rows(tid)) == 1
        record = TaskSubmissionStore.get_submission(sid)
        assert record.approval_status == db.SUBMISSION_APPROVAL_REJECTED
        assert record.status == db.SUBMISSION_STATUS_FAILED
        assert _count_submissions(tid) == 1  # no decision/claim cloned

    def test_retry_never_duplicates_a_ledger_entry(
        self, monkeypatch, tmp_path
    ):
        from test_task_timeout_settlement import _env

        _env(monkeypatch, tmp_path)
        c = _client()
        tid = self._closed_task_with_pending_proof(c)
        sid = _pending_submission(tid)
        key = TaskSubmissionStore.get_submission(sid).idempotency_key
        advertiser_before = _available(USER_A)
        calls = self._flaky_settlement(monkeypatch, failures=2)

        # Two failed settlement attempts around the committed verdict…
        for _ in range(2):
            try:
                ManualReviewService.decide(
                    USER_A, tid, sid, approve=False
                )
                raise AssertionError("expected the injected failure")
            except RuntimeError:
                pass
        assert _refund_rows(tid) == []

        # …then every retry surface succeeds and may re-run the hook:
        # (a) the decision replay,
        ManualReviewService.decide(USER_A, tid, sid, approve=False)
        assert len(_refund_rows(tid)) == 1
        # (b) the store-level terminal re-write (auto path),
        assert (
            TaskSubmissionStore.record_verification_result(
                sid, db.SUBMISSION_STATUS_FAILED, "verifier mismatch"
            )
            is None
        )
        # (c) the idempotent submit replay path,
        replayed = TaskSubmissionService.replay_result(
            USER_B, tid, key
        )
        assert replayed is not None
        assert replayed.status.value == "failed"
        # (d) a direct settlement.
        with db.transaction() as conn:
            assert (
                settle_task_close(tid, reason="retry", connection=conn)
                == 0
            )

        # Regardless of all those re-runs: ONE refund row, ONE wallet
        # movement, one rejected verdict, one submission.
        assert calls["n"] >= 3
        assert _available(USER_A) - advertiser_before == REWARD
        assert len(_refund_rows(tid)) == 1
        record = TaskSubmissionStore.get_submission(sid)
        assert record.approval_status == db.SUBMISSION_APPROVAL_REJECTED
        assert record.status == db.SUBMISSION_STATUS_FAILED
        assert _count_submissions(tid) == 1
        budget = task_budget(tid)
        assert budget["refunded_units"] == REWARD
        assert budget["refundable_units"] == 0


def _count_submissions(tid: int) -> int:
    with db.get_connection() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM task_submissions "
                "WHERE task_id = ?",
                (tid,),
            ).fetchone()["c"]
        )
