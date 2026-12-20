"""
Execution Plan Budget, Cap & Settlement (PR #12 advertiser plan)
================================================================

The advertiser picks a per-execution price and a TOTAL execution
plan (``max_executions`` across ALL users).  This suite proves the
money and the cap end to end:

1.  Budget math        — total rewards = unit × N, commission =
                         the SAME bp-ceiling mechanism on that base,
                         charge = total + commission; exact ints,
                         never a float.
2.  Reservation scope  — funding reserves EXACTLY that amount from
                         the advertiser's wallet — never the whole
                         balance; a balance that covers one unit but
                         not the plan refuses with zero rows.
3.  The cap            — at most N accepted executions even with
                         concurrent starts; rejected attempts never
                         count as consumed; a pending proof occupies
                         its slot until the reviewer decides.
4.  Settlement         — closing/archiving refunds the UNUSED pool
                         exactly once; the platform commission is
                         never returned; a repeated settle refunds
                         nothing more.
5.  API surface        — /api/tasks exposes the plan (total,
                         approved, remaining) for the page.

Wallet/deposit/withdrawal/referral behaviour is untouched (covered
by their own suites in the full run).
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

import db
import serve_miniapp
import task_capacity
import task_creation
import task_funding
import task_settlement
import wallet
from manual_task import ManualReviewService
from task_completion import (
    CompletionGate,
    VerificationResult,
    VerificationStatus,
)
from task_creation import TaskSpec, cost_breakdown, create_task_from_spec
from task_funding import get_funding
from task_start import StartGateError, TaskStartGate
from task_settlement import settle_task_close, task_budget
from task_taxonomy import VERIFICATION_MANUAL

from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data

INIT_DATA_HEADER = "X-Telegram-Init-Data"

USDT = wallet.USDT_SCALE
ADVERTISER = 9301
WORKER_A = 9302
WORKER_B = 9303
WORKER_C = 9304

BP = 3000  # db.init_db seeds advertiser_commission = 3000 bp (30 %)


# ── Fixtures / helpers ───────────────────────────────────────────────


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated DB + registered identities + a funded advertiser."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    db_path = str(tmp_path / "execution_plan.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)  # seeds advertiser_commission = 3000 bp
    db.register_user(ADVERTISER, "adv", "Advertiser")
    for uid, name in (
        (WORKER_A, "wa"), (WORKER_B, "wb"), (WORKER_C, "wc")
    ):
        db.register_user(uid, name, name)
    yield db_path


def _seed(units: int, user_id: int = ADVERTISER) -> None:
    wallet.credit_units(user_id, units)


def _available(user_id: int) -> int:
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT available_units FROM wallets WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return int(row["available_units"]) if row is not None else 0


def _spec(reward_units: int, *, max_executions=None) -> TaskSpec:
    whole, _fraction = divmod(reward_units, USDT)
    return TaskSpec(
        title="مهمة خطة التنفيذ",
        description="وصف مختبر للخطة",
        provider="instagram",
        action="follow",
        target={},
        verification=VERIFICATION_MANUAL,
        reward=whole,
        approver_id=ADVERTISER,
        reward_units=reward_units,
        max_executions=max_executions,
    )


def _create(reward_units: int, *, max_executions=None) -> int:
    return create_task_from_spec(
        _spec(reward_units, max_executions=max_executions),
        funding_advertiser_id=ADVERTISER,
    )


def _client():
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


def _auth(user_id: int) -> dict:
    return {INIT_DATA_HEADER: _make_init_data(user_id=user_id)}


def _start(c, tid: int, uid: int):
    return c.post(f"/api/tasks/{tid}/start", headers=_auth(uid))


def _submit(c, tid: int, uid: int):
    return c.post(
        f"/api/tasks/{tid}/submit",
        headers=_auth(uid),
        json={"proof_ref": "https://proof.test/plan"},
    )


def _refund_credits(tid: int) -> list[int]:
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT amount_units FROM ledger "
            "WHERE entry_type = 'credit' AND reference_type = 'task' "
            "AND reference_id LIKE 'task_refund:%' "
            "AND json_extract(metadata, '$.task_id') = ?",
            (tid,),
        ).fetchall()
    return [int(r["amount_units"]) for r in rows]


# ════════════════════════════════════════════════════════════════════
# 1. Budget math — exact integers, the current commission mechanism
# ════════════════════════════════════════════════════════════════════


class TestCostBreakdownExact:
    def test_total_is_unit_times_plan_plus_commission(self):
        unit = 250000000  # 2.5 USDT
        b = cost_breakdown(unit, 10, BP)
        assert b["unit_units"] == unit
        assert b["executions"] == 10
        assert b["total_reward_units"] == unit * 10
        # 30 % of 25 USDT — exact int ceiling, no float anywhere
        assert b["commission_units"] == task_creation.commission_units_for(
            unit * 10, BP
        )
        assert b["commission_units"] == 750000000
        assert b["charged_units"] == (
            b["total_reward_units"] + b["commission_units"]
        )
        for value in b.values():
            if value is not None:
                assert isinstance(value, int) and not isinstance(value, bool)

    def test_commission_ceiling_is_exact_not_float(self):
        # ceil semantics of the CURRENT mechanism survive the new base
        assert task_creation.commission_units_for(1, BP) == 1
        assert task_creation.commission_units_for(3, 1) == 1
        assert task_creation.commission_units_for(10000, 3000) == 3000

    def test_unlimited_plan_keeps_the_legacy_single_unit_charge(self):
        unit = 1 * USDT
        b = cost_breakdown(unit, None, BP)
        assert b["executions"] is None
        assert b["total_reward_units"] is None  # display: "unlimited"
        # funding still charges ONE unit + commission (unchanged)
        assert b["charged_units"] == unit + task_creation.commission_units_for(
            unit, BP
        )

    @pytest.mark.parametrize(
        "bad_reward,bad_plan",
        [(-1, 10), (True, 10), (1.5, 10), (100, 0), (100, -3),
         (100, True), (100, "10")],
    )
    def test_invalid_inputs_rejected(self, bad_reward, bad_plan):
        with pytest.raises(ValueError):
            cost_breakdown(bad_reward, bad_plan, BP)


# ════════════════════════════════════════════════════════════════════
# 2. Funding reserves EXACTLY the plan — never the whole balance
# ════════════════════════════════════════════════════════════════════


class TestPlanFunding:
    def test_reserves_exactly_plan_total_not_the_balance(self, env):
        unit = 1 * USDT
        seed = 100 * USDT
        _seed(seed)
        tid = _create(unit, max_executions=10)

        expected_pool = unit * 10                      # 10 USDT
        expected_commission = task_creation.commission_units_for(
            expected_pool, BP
        )                                              # 3 USDT
        expected_charge = expected_pool + expected_commission

        # the wallet paid EXACTLY the plan cost — the rest stays put
        assert _available(ADVERTISER) == seed - expected_charge
        assert _available(ADVERTISER) > 0

        funding = get_funding(tid)
        assert funding["reward_units"] == expected_pool
        assert funding["commission_units"] == expected_commission
        assert funding["total_units"] == expected_charge
        assert (
            funding["total_units"]
            == funding["reward_units"] + funding["commission_units"]
        )

        # the task row keeps the PER-EXECUTION payment authority
        task = db.get_task(tid)
        assert task["reward_units"] == unit
        assert task["max_executions"] == 10

        # ledger: exactly one hold + one settlement of the charge
        with db.get_connection() as conn:
            rows = conn.execute(
                "SELECT entry_type, amount_units FROM ledger "
                "WHERE reference_id = ?",
                (f"task_funding:{tid}",),
            ).fetchall()
        assert sorted(r["entry_type"] for r in rows) == [
            "hold", "settlement"
        ]
        assert all(int(r["amount_units"]) == expected_charge for r in rows)

    def test_unlimited_plan_task_still_charges_one_unit(self, env):
        unit = 1 * USDT
        _seed(100 * USDT)
        tid = _create(unit, max_executions=None)
        funding = get_funding(tid)
        assert funding["reward_units"] == unit
        assert funding["total_units"] == unit + task_creation.commission_units_for(
            unit, BP
        )

    def test_balance_covering_one_unit_but_not_the_plan_refuses(
        self, env
    ):
        """Reserving the PLAN is what makes this fail:5 USDT covers
        one unit + commission (1.3) but not 10 units + commission
        (13) — and a refused creation leaves ZERO rows behind."""
        unit = 1 * USDT
        _seed(5 * USDT)
        with pytest.raises(task_creation.TaskCreationError):
            _create(unit, max_executions=10)
        assert _available(ADVERTISER) == 5 * USDT  # untouched
        with db.get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()[
                "c"
            ] == 0
            assert conn.execute(
                "SELECT COUNT(*) c FROM task_funding"
            ).fetchone()["c"] == 0
            assert conn.execute(
                "SELECT COUNT(*) c FROM ledger"
            ).fetchone()["c"] == 0

    def test_pool_helper_guards_garbage_plans(self):
        unit = 7 * USDT
        for garbage in (0, -3, True, "10", 2.5, None):
            assert task_funding.pool_units_for(unit, garbage) == unit
        assert task_funding.pool_units_for(unit, 4) == 4 * unit


# ════════════════════════════════════════════════════════════════════
# 3. The cap — TOTAL across all users, correct proof accounting
# ════════════════════════════════════════════════════════════════════


class TestExecutionPlanCap:
    def test_starts_never_exceed_the_plan_total(self, env):
        _seed(100 * USDT)
        tid = _create(1 * USDT, max_executions=3)
        c = _client()
        gate = TaskStartGate()
        ok = 0
        for uid in (WORKER_A, WORKER_B, WORKER_C, ADVERTISER):
            try:
                gate.start(uid, tid)
                ok += 1
            except StartGateError:
                pass
        assert ok == 3
        assert task_capacity.claimed_capacity(tid) == 3
        # the HTTP surface enforces the same number
        assert _start(c, tid, WORKER_A).status_code in (200, 409)

    def test_concurrent_starts_race_exactly_the_plan(self, env):
        _seed(100 * USDT)
        tid = _create(1 * USDT, max_executions=3)
        gate = TaskStartGate()
        users = list(range(9401, 9409))  # 8 racers, 3 slots
        for uid in users:
            db.register_user(uid, f"r{uid}", f"R{uid}")
        barrier = threading.Barrier(len(users))
        results: list[bool] = []
        lock = threading.Lock()

        def attempt(uid):
            barrier.wait(timeout=10)
            try:
                gate.start(uid, tid)
                won = True
            except StartGateError:
                won = False
            with lock:
                results.append(won)

        threads = [
            threading.Thread(target=attempt, args=(uid,))
            for uid in users
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        assert sum(results) == 3
        assert task_capacity.claimed_capacity(tid) == 3

    def test_rejected_attempt_is_never_a_consumed_execution(self, env):
        """A rejected proof consumes ZERO permanent executions: the
        worker's cycle stays open for a retry (existing design) and
        once that cycle lapses the slot is free again — the plan's
        approved count never moved."""
        _seed(100 * USDT)
        tid = _create(1 * USDT, max_executions=1)
        c = _client()
        assert _start(c, tid, WORKER_A).status_code == 200
        assert _submit(c, tid, WORKER_A).status_code == 200

        with db.get_connection() as conn:
            sid = conn.execute(
                "SELECT submission_id FROM task_submissions "
                "WHERE task_id = ? ORDER BY submission_id DESC", (tid,)
            ).fetchone()["submission_id"]
        ManualReviewService.decide(ADVERTISER, tid, sid, approve=False)

        # rejected → NOT an accepted execution, and its claimed slot
        # is free again immediately (the worker keeps only their own
        # open cycle for a retry — other users are not blocked)
        with db.get_connection() as conn:
            passed = conn.execute(
                "SELECT COUNT(*) c FROM task_submissions "
                "WHERE task_id = ? AND status = ?",
                (tid, db.SUBMISSION_STATUS_PASSED),
            ).fetchone()["c"]
        assert passed == 0
        assert task_capacity.claimed_capacity(tid) == 0
        # the plan still has its FULL1 left — a fresh worker starts
        assert _start(c, tid, WORKER_B).status_code == 200

    def test_pending_proof_occupies_the_plan_slot_until_decided(
        self, env
    ):
        _seed(100 * USDT)
        tid = _create(1 * USDT, max_executions=1)
        c = _client()
        assert _start(c, tid, WORKER_A).status_code == 200
        assert _submit(c, tid, WORKER_A).status_code == 200

        # pending proof holds the ONLY slot: another worker refused
        assert task_capacity.claimed_capacity(tid) == 1
        r = _start(c, tid, WORKER_B)
        assert r.status_code == 409

        # approving consumes the plan exactly once
        with db.get_connection() as conn:
            sid = conn.execute(
                "SELECT submission_id FROM task_submissions "
                "WHERE task_id = ? ORDER BY submission_id DESC", (tid,)
            ).fetchone()["submission_id"]
        ManualReviewService.decide(ADVERTISER, tid, sid, approve=True)
        with db.get_connection() as conn:
            passed = conn.execute(
                "SELECT COUNT(*) c FROM task_submissions "
                "WHERE task_id = ? AND status = ?",
                (tid, db.SUBMISSION_STATUS_PASSED),
            ).fetchone()["c"]
        assert passed == 1
        # plan consumed: the gate refuses everyone else for good
        r = _start(c, tid, WORKER_B)
        assert r.status_code == 409


# ════════════════════════════════════════════════════════════════════
# 4. Settlement of a plan — unused pool back, commission kept, once
# ════════════════════════════════════════════════════════════════════


class TestPlanSettlement:
    def test_archive_refunds_unused_pool_exactly_once_not_commission(
        self, env
    ):
        unit = 10 * USDT
        _seed(1000 * USDT)
        tid = _create(unit, max_executions=3)

        pool = unit * 3                                   # 30 USDT
        commission = task_creation.commission_units_for(pool, BP)  # 9
        charge = pool + commission
        assert _available(ADVERTISER) == 1000 * USDT - charge

        # one execution completes and pays the worker its unit
        c = _client()
        assert _start(c, tid, WORKER_A).status_code == 200
        CompletionGate().complete(
            WORKER_A, tid,
            VerificationResult(status=VerificationStatus.PASSED),
        )
        paid_before = _available(WORKER_A)
        assert paid_before == unit  # worker credited exactly once

        advertiser_before = _available(ADVERTISER)
        r = c.post(
            f"/api/tasks/{tid}/archive",
            headers=_auth(ADVERTISER),
            json={"confirm": True},
        )
        assert r.status_code == 200, r.get_data(as_text=True)
        data = r.get_json()

        # unused pool returns:30 − 10 = 20 USDT — commission (9) stays
        expected_refund = pool - unit
        assert data["refunded_units"] == expected_refund
        assert _available(ADVERTISER) - advertiser_before == expected_refund
        assert _refund_credits(tid) == [expected_refund]

        budget = task_budget(tid)
        assert budget["pool_units"] == pool
        assert budget["paid_units"] == unit
        assert budget["refunded_units"] == expected_refund
        assert budget["refundable_units"] == 0
        # the worker's money never moved by the close
        assert _available(WORKER_A) == paid_before

        # a repeated settle refunds nothing more (idempotent)
        with db.transaction() as conn:
            again = settle_task_close(tid, reason="retry", connection=conn)
        assert again == 0
        assert _refund_credits(tid) == [expected_refund]

    def test_full_plan_close_keeps_commission_and_settles_once(
        self, env
    ):
        """Every execution used → nothing left to refund; the
        commission is never returned either."""
        unit = 1 * USDT
        _seed(100 * USDT)
        tid = _create(unit, max_executions=2)
        c = _client()
        for uid in (WORKER_A, WORKER_B):
            assert _start(c, tid, uid).status_code == 200
            CompletionGate().complete(
                uid, tid,
                VerificationResult(status=VerificationStatus.PASSED),
            )
        before = _available(ADVERTISER)
        r = c.post(
            f"/api/tasks/{tid}/archive",
            headers=_auth(ADVERTISER),
            json={"confirm": True},
        )
        assert r.status_code == 200
        assert r.get_json()["refunded_units"] == 0
        assert _available(ADVERTISER) == before  # commission kept
        with db.transaction() as conn:
            assert (
                settle_task_close(tid, reason="retry", connection=conn)
                == 0
            )
        assert _refund_credits(tid) == []


# ════════════════════════════════════════════════════════════════════
# 5. The page sees the plan (total / approved / remaining)
# ════════════════════════════════════════════════════════════════════


class TestPlanOnTheTaskApi:
    def test_list_tasks_exposes_plan_counts(self, env):
        _seed(100 * USDT)
        tid = _create(1 * USDT, max_executions=5)
        c = _client()

        def entry():
            r = c.get("/api/tasks", headers=_auth(WORKER_A))
            assert r.status_code == 200
            return next(t for t in r.get_json()["tasks"] if t["id"] == tid)

        e = entry()
        assert e["max_executions"] == 5
        assert e["approved_executions"] == 0
        assert e["claimed_executions"] == 0
        assert e["remaining_executions"] == 5

        # one open cycle → remaining follows the gate's occupancy
        assert _start(c, tid, WORKER_A).status_code == 200
        e = entry()
        assert e["claimed_executions"] == 1
        assert e["remaining_executions"] == 4
        assert e["approved_executions"] == 0

    def test_unlimited_task_carries_no_plan_keys(self, env):
        _seed(100 * USDT)
        tid = _create(1 * USDT, max_executions=None)
        c = _client()
        r = c.get("/api/tasks", headers=_auth(WORKER_A))
        e = next(t for t in r.get_json()["tasks"] if t["id"] == tid)
        assert "max_executions" not in e
        assert "remaining_executions" not in e
        assert "approved_executions" not in e


# ════════════════════════════════════════════════════════════════════
# 6. Deadline comparisons must not depend on the stored text shape
# ════════════════════════════════════════════════════════════════════


class TestDeadlineComparisonShapes:
    """A legacy row may store ``reserved_until`` in the space-separated
    CURRENT_TIMESTAMP shape while the sweep compares against the ISO
    (``T``) server clock.  Raw string ordering puts ANY same-day space
    value before ANY same-day ISO value, which would expire a deadline
    that is still an hour in the future.  The comparisons now go
    through julianday()/parsed instants, so only the INSTANT decides.
    """

    def _started_with_deadline(self, env, deadline_text: str) -> int:
        _seed(100 * USDT)
        tid = _create(1 * USDT, max_executions=3)
        c = _client()
        assert _start(c, tid, WORKER_A).status_code == 200
        with db.transaction() as conn:
            conn.execute(
                "UPDATE user_tasks SET reserved_until = ? "
                "WHERE user_id = ? AND task_id = ?",
                (deadline_text, WORKER_A, tid),
            )
        return tid

    def test_space_format_future_deadline_is_not_expired(self, env):
        future = (
            datetime.now(timezone.utc) + timedelta(hours=1)
        ).strftime("%Y-%m-%d %H:%M:%S")
        tid = self._started_with_deadline(env, future)
        expired = task_capacity.find_expired_reservations()
        assert (WORKER_A, tid) not in expired
        # the slot is still held for the worker
        assert task_capacity.claimed_capacity(tid) == 1

    def test_space_format_past_deadline_still_expires(self, env):
        past = (
            datetime.now(timezone.utc) - timedelta(hours=1)
        ).strftime("%Y-%m-%d %H:%M:%S")
        tid = self._started_with_deadline(env, past)
        expired = task_capacity.find_expired_reservations()
        assert (WORKER_A, tid) in expired

    def test_iso_deadline_behaviour_is_unchanged(self, env):
        # control: the shapes the code itself writes still behave
        _seed(100 * USDT)
        tid = _create(1 * USDT, max_executions=3)
        c = _client()
        assert _start(c, tid, WORKER_A).status_code == 200
        assert (WORKER_A, tid) not in task_capacity.find_expired_reservations()
        with db.transaction() as conn:
            conn.execute(
                "UPDATE user_tasks SET reserved_until = ? "
                "WHERE user_id = ? AND task_id = ?",
                ("2000-01-01T00:00:00+00:00", WORKER_A, tid),
            )
        assert (
            WORKER_A, tid
        ) in task_capacity.find_expired_reservations()
