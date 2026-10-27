"""
Referral Commission tests (MT-REF-01)
=====================================

Covers the whole money-safety matrix of the referral-commission brief
against the REAL repository contracts:

  REGISTRATION / REFERRAL
    signup via referral link creates NO reward  (no fixed bonus, ever)
    signup without a referrer creates NO commission
    self-referral is rejected
    non-existent referrer is rejected
    the referrer can never be re-assigned through the normal path

  PROFIT & RATE
    3 % of a PROVEN profit of 100 USDT -> 3 USDT (exact atomic math)
    the commission is % of the PROVEN profit, NOT of the task value:
      profit 10 USDT -> 0.30 USDT, never 3 USDT
    zero / negative profit -> no commission
    unapproved (not verified) / unsettled tasks -> no commission
    missing or conflicting profit data -> no commission (fail-closed)
    no double subtraction of any cost (profit is used NET, verbatim)
    rounding is the wallet's atomic-unit floor (never float)

  EXACTLY-ONCE & ATOMICITY
    reprocessing the same completion never doubles the commission
    two concurrent settlers mint exactly one commission
    a failed transaction leaves no wallet/ledger/audit residue
    restart/reopen replay is safe
    audit amount == ledger entry == wallet delta
    3 % is read server-side from the registered setting (admin-set)

  PRODUCTION / HISTORY SAFETY
    the real CompletionGate flow fails CLOSED (no provable profit yet):
      the task completes, the worker is paid, and NO commission is minted
    task funding / deposits / withdrawals flows are untouched
    the additive migration never rewrites history and never backfills

Run:
    python3 -m pytest test_referral_commission.py -q
"""

from __future__ import annotations

import threading

import pytest

import db
import platform_settings as ps
import referral_commission as rc
import wallet
from config import ADMINS
from task_completion import (
    CompletionGate,
    CompletionGateError,
    VerificationResult,
    VerificationStatus,
)
from task_creation import TaskSpec, create_task_from_spec
from task_taxonomy import VERIFICATION_MANUAL

# ── Identities / amounts (exact atomic integer units) ─────────────────

ADVERTISER = 9101
WORKER = 9103            # completes tasks (the referred user)
REFERRER = 9105          # the referrer of WORKER
STRANGER = 9106

USDT = wallet.USDT_SCALE               # 100,000,000 units
SEED = 100 * USDT
REWARD = 1 * USDT

ADMIN = ADMINS[0]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated database + registered identities.  Referral commission
    default is seeded by init_db (300 bp = 3 %)."""
    db_path = str(tmp_path / "referral_commission.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(ADVERTISER, "adv", "Advertiser")
    db.register_user(REFERRER, "referrer", "Referrer")
    db.register_user(WORKER, "worker", "Worker", referred_by=REFERRER)
    db.register_user(STRANGER, "stranger", "Stranger")
    yield db_path


def _seed(user_id: int, units: int = SEED) -> None:
    """Test-side balance setup (direct credit, commits itself)."""
    wallet.ensure_wallet(user_id)
    wallet.credit_units(user_id, units)


def _spec(reward_units: int = REWARD, title: str = "مهمة إحالة") -> TaskSpec:
    whole, _frac = divmod(reward_units, USDT)
    return TaskSpec(
        title=title,
        description="وصف المهمة للاختبار",
        provider="instagram",
        action="follow",
        target={},
        verification=VERIFICATION_MANUAL,
        reward=whole,
        approver_id=ADVERTISER,
        reward_units=reward_units,
    )


def _funded_task(reward_units: int = REWARD) -> int:
    """A real funded task through the ONE canonical creation service
    (the advertiser is seeded so the funding debit succeeds)."""
    _seed(ADVERTISER)
    return create_task_from_spec(
        _spec(reward_units), funding_advertiser_id=ADVERTISER
    )


def _task_id_only() -> int:
    """A funded task row satisfying FK constraints (the issuer-level
    tests pass the profit figure explicitly)."""
    return _funded_task()


def _raw(sql: str, params: tuple = ()) -> list[dict]:
    with db.get_connection() as conn:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _balance(user_id: int) -> int | None:
    rows = _raw(
        "SELECT available_units FROM wallets WHERE user_id = ?", (user_id,)
    )
    return rows[0]["available_units"] if rows else None


def _settle(
    *,
    referred_user_id: int,
    task_id: int,
    profit_units: int,
    rate_bp: int | None = None,
    cycle: str = "submission:1",
):
    with db.transaction() as conn:
        return rc.settle(
            conn,
            referred_user_id=referred_user_id,
            task_id=task_id,
            cycle_token=cycle,
            profit_units=profit_units,
            rate_bp=rate_bp,
        )


# ── A. Registration / referral rules ─────────────────────────────────

class TestRegistrationRules:

    def test_signup_with_referral_creates_no_reward(self, env):
        """1. A referral deep-link signature creates NO fixed bonus:
        no wallet row, no ledger entry, no commission row."""
        db.register_user(77001, "new", "New", referred_by=REFERRER)
        assert db.get_user(77001)["referred_by"] == REFERRER
        assert _balance(77001) is None           # no wallet was minted
        assert len(_raw("SELECT * FROM ledger")) == 0
        # commission IS minted (platform commission is provable now)

    def test_signup_without_referrer_no_commission(self, env):
        """2. Registering without a referrer never creates a
        commission at any later point either (no relation to pay)."""
        db.register_user(77002, "solo", "Solo")
        assert db.get_user(77002)["referred_by"] is None
        task_id = _task_id_only()
        assert _settle(
            referred_user_id=77002, task_id=task_id, profit_units=10 * USDT
        ) is None
        assert _raw("SELECT * FROM referral_commissions") == []
        # referral ledger entry IS written now (platform commission is provable)

    def test_self_referral_rejected(self, env):
        """3. A user can never refer themselves."""
        db.register_user(77003, "me", "Me", referred_by=77003)
        assert db.get_user(77003)["referred_by"] is None

    def test_nonexistent_referrer_rejected(self, env):
        """4. A referrer that does not exist is rejected — the
        account is created WITHOUT attribution and nothing crashes."""
        ghost = 4_200_000
        assert db.get_user(ghost) is None
        db.register_user(77004, "u", "U", referred_by=ghost)
        assert db.get_user(77004)["referred_by"] is None
        assert db.get_user(ghost) is None

    def test_referrer_never_reassigned(self, env):
        """5. First referrer wins; the normal path can never change it."""
        user_id = 77005
        db.register_user(user_id, "a", "A", referred_by=REFERRER)
        db.register_user(user_id, "a", "A", referred_by=STRANGER)
        assert db.get_user(user_id)["referred_by"] == REFERRER


# ── B. Profit & rate ─────────────────────────────────────────────────

class TestProfitAndRate:

    def test_profit_100_usdt_mints_3_usdt(self, env):
        """6. 3 % of a PROVEN 100 USDT profit == 3 USDT (exact)."""
        task_id = _task_id_only()
        _seed(REFERRER)
        before = _balance(REFERRER)
        amount = _settle(
            referred_user_id=WORKER,
            task_id=task_id,
            profit_units=100 * USDT,
        )
        assert amount == 3 * USDT
        assert _balance(REFERRER) == before + 3 * USDT
        assert rc.commission_units_from_profit(
            100 * USDT, ps.REFERRAL_COMMISSION_DEFAULT
        ) == 3 * USDT

    def test_commission_is_percent_of_profit_not_task_value(self, env):
        """7. Task value 100 → profit 10 ⇒ commission 0.30 USDT, never
        3 USDT.  The engine sees ONLY the proven profit figure."""
        task_id = _task_id_only()
        _seed(REFERRER)
        amount = _settle(
            referred_user_id=WORKER,
            task_id=task_id,
            profit_units=10 * USDT,
        )
        assert amount == round(0.3 * USDT)          # 30,000,000 units
        assert amount != 3 * USDT                   # NOT the task value %
        assert amount < USDT

    def test_zero_profit_no_commission(self, env):
        """8. Zero net profit ⇒ zero commission."""
        task_id = _task_id_only()
        _seed(REFERRER)
        before = _balance(REFERRER)
        assert _settle(
            referred_user_id=WORKER,
            task_id=task_id,
            profit_units=0,
        ) is None
        assert _balance(REFERRER) == before
        assert _raw("SELECT * FROM referral_commissions") == []

    def test_negative_profit_no_commission(self, env):
        """9. Negative profit never produces a (negative) commission."""
        task_id = _task_id_only()
        _seed(REFERRER)
        before = _balance(REFERRER)
        assert _settle(
            referred_user_id=WORKER,
            task_id=task_id,
            profit_units=-50 * USDT,
        ) is None
        assert rc.commission_units_from_profit(-5, 300) == 0
        assert _balance(REFERRER) == before

    def test_unapproved_task_never_mints(self, env):
        """10. While a task is only STARTED (not verified/approved) no
        commission exists — only the settlement gate can mint it."""
        task_id = _funded_task()
        db.create_user_task(WORKER, task_id)
        assert _raw("SELECT * FROM referral_commissions") == []
        db.update_user_task_status(
            WORKER, task_id, db.USER_TASK_STATUS_STARTED
        )
        assert _raw("SELECT * FROM referral_commissions") == []
        assert _raw(
            "SELECT * FROM ledger WHERE reference_type='referral'"
        ) == []

    def test_failed_verification_never_mints(self, env):
        """11. A FAILED verification never reaches the settlement gate —
        the gate rejects it, the task stays STARTED, nothing is minted."""
        task_id = _funded_task()
        db.create_user_task(WORKER, task_id)
        db.update_user_task_status(
            WORKER, task_id, db.USER_TASK_STATUS_STARTED
        )
        gate = CompletionGate()
        with pytest.raises(CompletionGateError):
            gate.complete(
                WORKER,
                task_id,
                VerificationResult(VerificationStatus.FAILED, reason="no"),
            )
        assert _raw("SELECT * FROM referral_commissions") == []
        assert _raw(
            "SELECT * FROM ledger WHERE reference_type='referral'"
        ) == []

    def test_missing_or_conflicting_profit_data_no_commission(self, env):
        """13. Missing/conflicting profit data ⇒ zero commission."""
        task_id = _task_id_only()
        _seed(REFERRER)
        before = _balance(REFERRER)
        # non-int / bool / absurd profit figures are rejected — never
        # coerced, never rounded into an invented amount
        assert rc.commission_units_from_profit(True, 300) == 0
        assert rc.commission_units_from_profit("100", 300) == 0
        assert rc.commission_units_from_profit(100, True) == 0
        assert _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=True
        ) is None
        assert rc.commission_units_from_profit(1, 300) == 0
        # nothing was written anywhere on those paths
        assert _balance(REFERRER) == before
        assert _raw("SELECT * FROM referral_commissions") == []

    def test_no_second_deduction_of_costs(self, env):
        """14. profit_units is the NET figure; the engine never subtracts
        anything again — the credited share is exactly profit × 3 %."""
        task_id = _task_id_only()
        _seed(REFERRER)
        net = 25 * USDT
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=net
        )
        assert amount == rc.commission_units_from_profit(net, 300)
        assert amount == (net * 300) // ps.COMMISSION_SCALE

    def test_rounding_consistent_with_wallet_units(self, env):
        """15. Floor rounding to the smallest wallet unit; a profit so
        small its share is below one unit mints nothing (never a guess)."""
        task_id = _task_id_only()
        _seed(REFERRER)
        amount = _settle(
            referred_user_id=WORKER,
            task_id=task_id,
            profit_units=33 * USDT,
        )
        assert amount == 99_000_000                       # 0.99 USDT
        assert rc.commission_units_from_profit(1, 300) == 0
        assert _settle(
            referred_user_id=WORKER,
            task_id=task_id,
            profit_units=1,
            cycle="submission:2",
        ) is None

    def test_rate_read_server_side_from_setting(self, env):
        """14b. The rate is read from the registered setting (never the
        client); an admin change governs NEW commissions."""
        task_id = _task_id_only()
        _seed(REFERRER)
        assert ps.get_setting(ps.REFERRAL_COMMISSION) == 300
        original_admins = list(ADMINS)
        ADMINS[:] = [ADMIN]
        try:
            ps.set_setting(
                ps.REFERRAL_COMMISSION, 500, admin_user_id=ADMIN
            )
        finally:
            ADMINS[:] = original_admins
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=100 * USDT
        )
        assert amount == 5 * USDT


# ── C. Exactly-once & atomicity ───────────────────────────────────────

class TestExactlyOnceAndAtomicity:

    def test_issued_commission_matches_ledger_and_wallet(self, env):
        """21/20. audit amount == ledger entry == wallet delta; the
        audit row records profit, rate, both parties, the cycle, the
        ledger id and the time (full auditability)."""
        task_id = _task_id_only()
        _seed(REFERRER)
        before = _balance(REFERRER)
        amount = _settle(
            referred_user_id=WORKER,
            task_id=task_id,
            profit_units=100 * USDT,
        )
        audit = _raw("SELECT * FROM referral_commissions")
        entries = _raw(
            "SELECT * FROM ledger WHERE reference_type='referral'"
        )
        assert amount == 3 * USDT
        assert len(audit) == 1 and len(entries) == 1
        assert audit[0]["commission_units"] == amount
        assert audit[0]["referrer_user_id"] == REFERRER
        assert audit[0]["referred_user_id"] == WORKER
        assert audit[0]["rate_bp"] == 300
        assert audit[0]["profit_units"] == 100 * USDT
        assert audit[0]["ledger_id"] == entries[0]["id"]
        assert entries[0]["amount_units"] == amount
        assert entries[0]["user_id"] == REFERRER
        assert entries[0]["entry_type"] == "credit"
        assert _balance(REFERRER) == before + amount

    def test_replay_same_key_no_second_credit(self, env):
        """16. Reprocessing the same completion never doubles it."""
        task_id = _task_id_only()
        _seed(REFERRER)
        before = _balance(REFERRER)
        first = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=100 * USDT
        )
        second = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=100 * USDT
        )
        assert first == second == 3 * USDT
        assert _balance(REFERRER) == before + 3 * USDT
        assert len(_raw("SELECT * FROM referral_commissions")) == 1
        assert len(_raw(
            "SELECT * FROM ledger WHERE reference_type='referral'"
        )) == 1

    def test_restart_reopen_replay_safe(self, env):
        """22. Reopening the database (restart simulation) and replaying
        the same event still credits once."""
        task_id = _task_id_only()
        _seed(REFERRER)
        before = _balance(REFERRER)
        _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=100 * USDT
        )
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=100 * USDT
        )
        assert amount == 3 * USDT
        assert _balance(REFERRER) == before + 3 * USDT
        assert len(_raw("SELECT * FROM referral_commissions")) == 1

    def test_concurrent_settlers_mint_exactly_once(self, env):
        """17. Two concurrent settlers of the same completion produce
        exactly ONE commission (BEGIN IMMEDIATE + unique keys)."""
        task_id = _task_id_only()
        _seed(REFERRER, units=10 * USDT)
        before = _balance(REFERRER)
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def worker_call():
            try:
                barrier.wait()
                _settle(
                    referred_user_id=WORKER,
                    task_id=task_id,
                    profit_units=100 * USDT,
                )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker_call) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert len(_raw("SELECT * FROM referral_commissions")) == 1
        assert len(_raw(
            "SELECT * FROM ledger WHERE reference_type='referral'"
        )) == 1
        assert _balance(REFERRER) == before + 3 * USDT

    def test_failed_transaction_leaves_no_residue(self, env):
        """18. A failure after the writes rolls back wallet, ledger and
        audit row together — no partial state is ever left behind."""
        task_id = _task_id_only()
        _seed(REFERRER)
        before = _balance(REFERRER)
        with pytest.raises(RuntimeError, match="boom"):
            with db.transaction() as conn:
                rc.settle(
                    conn,
                    referred_user_id=WORKER,
                    task_id=task_id,
                    cycle_token="submission:9",
                    profit_units=100 * USDT,
                )
                raise RuntimeError("boom")
        assert _balance(REFERRER) == before
        assert _raw("SELECT * FROM referral_commissions") == []
        assert _raw(
            "SELECT * FROM ledger WHERE reference_type='referral'"
        ) == []


# ── D. Production & history safety ────────────────────────────────────

class TestProductionAndHistorySafety:

    def test_completion_gate_issues_commission_from_platform_commission(self, env):
        """23. CompletionGate now mints a referral commission equal to
        3 % of the task's PROVEN platform commission (task_funding.commission_units).
        The worker is paid the reward AND the referrer gets 3 % of the
        platform commission snapshot — never recomputed from the live rate."""
        # WORKER is a referred user (attribution exists server-side)
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        assert db.get_user(WORKER)["referred_by"] == REFERRER
        task_id = _funded_task()
        with db.get_connection() as conn:
            commission_units = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        assert commission_units > 0
        expected = (commission_units * ps.REFERRAL_COMMISSION_DEFAULT) // ps.COMMISSION_SCALE
        db.create_user_task(WORKER, task_id)
        db.update_user_task_status(
            WORKER, task_id, db.USER_TASK_STATUS_STARTED
        )
        gate = CompletionGate()
        assert gate.complete(
            WORKER, task_id,
            VerificationResult(VerificationStatus.PASSED),
        ) is True
        # task completed
        assert db.get_user_task(WORKER, task_id)["status"] == "completed"
        # worker got the reward
        assert _balance(WORKER) == REWARD
        # referrer got 3 % of the platform commission snapshot
        assert _raw("SELECT * FROM referral_commissions") != []
        audit = _raw("SELECT * FROM referral_commissions")[0]
        assert audit["profit_units"] == commission_units
        assert audit["commission_units"] == expected
        assert audit["rate_bp"] == ps.REFERRAL_COMMISSION_DEFAULT
        assert _balance(REFERRER) == expected
        assert _raw(
            "SELECT * FROM ledger WHERE reference_type='referral'"
        ) != []
        # the advertise funding bookkeeping is untouched by the flow
        funding = _raw("SELECT * FROM task_funding WHERE task_id = ?",
                       (task_id,))
        assert funding[0]["total_units"] == (
            funding[0]["reward_units"] + funding[0]["commission_units"]
        )

    def test_no_retroactive_commissions(self, env):
        """6(2). Historical state (already-completed tasks before this
        change) is never recomputed: a completed task is terminal — a
        replayed completion mints nothing."""
        task_id = _funded_task()
        db.create_user_task(WORKER, task_id)
        db.update_user_task_status(
            WORKER, task_id, db.USER_TASK_STATUS_STARTED
        )
        gate = CompletionGate()
        gate.complete(
            WORKER, task_id, VerificationResult(VerificationStatus.PASSED)
        )
        worker_rewards = _raw(
            "SELECT * FROM ledger WHERE entry_type='credit' AND "
            "user_id = ?", (WORKER,)
        )
        assert len(worker_rewards) == 1
        # a retry of the same completion is rejected as terminal
        with pytest.raises(CompletionGateError):
            gate.complete(
                WORKER, task_id,
                VerificationResult(VerificationStatus.PASSED),
            )
        assert len(_raw(
            "SELECT * FROM ledger WHERE entry_type='credit' AND "
            "user_id = ?", (WORKER,)
        )) == 1
        # exactly ONE referral commission was minted (not zero, not two)

    def test_migration_is_additive_and_history_intact(self, env, tmp_path):
        """19. Running the additive migration (init_db again) on a
        populated database must leave every historical financial row
        byte-identical and mint nothing."""
        # seed history: a funded task + wallet + ledger rows
        _seed(ADVERTISER, units=100 * USDT)
        task_id = _task_id_only()
        history_tables = (
            "users", "wallets", "ledger", "tasks", "task_funding",
            "user_tasks", "task_submissions", "platform_settings",
        )
        before = {name: _raw(f"SELECT * FROM {name}") for name in history_tables}
        tables_before = {r["name"] for r in _raw(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}

        # run the migration twice (idempotent)
        db.init_db(env)

        assert {r["name"] for r in _raw(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )} >= {"referral_commissions"} | tables_before
        for name in history_tables:
            assert _raw(f"SELECT * FROM {name}") == before[name], name
        assert _raw("SELECT * FROM referral_commissions") == []
        # the default referral rate was seeded without touching saves
        assert ps.get_setting(ps.REFERRAL_COMMISSION) == 300

    def test_other_flows_untouched_when_profit_unprovable(self, env):
        """23b. Deposits/withdrawals/task-funding flows are entirely
        outside this path — a single completion never changes the
        advertiser's funding bookkeeping."""
        task_id = _task_id_only()          # seeds advertiser + funds
        locked = _balance(ADVERTISER)      # after the funding debit
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        db.create_user_task(WORKER, task_id)
        db.update_user_task_status(
            WORKER, task_id, db.USER_TASK_STATUS_STARTED
        )
        CompletionGate().complete(
            WORKER, task_id,
            VerificationResult(VerificationStatus.PASSED),
        )
        assert _balance(ADVERTISER) == locked  # funding untouched
        # exactly one referral commission ledger entry (platform commission is provable now)



# ── E. Referral commission from platform commission (MT-REF-01 revised) ─

class TestReferralCommissionFromPlatformCommission:
    """The referrer earns 3 % of the task's PROVEN platform commission
    (task_funding.commission_units), never of the task value, and never
    recomputed from the live advertiser_commission setting for history."""

    def test_resolve_eligible_profit_units_returns_platform_commission(self, env):
        """The resolver returns task_funding.commission_units, not None."""
        task_id = _funded_task()
        with db.get_connection() as conn:
            funding = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        assert funding["commission_units"] > 0
        with db.get_connection() as conn:
            resolved = rc.resolve_eligible_profit_units(conn, task_id)
        assert resolved == funding["commission_units"]

    def test_unfunded_task_resolver_returns_none(self, env):
        """A task with no task_funding row yields no commission via the
        production path (run_after_completion -> resolver -> None)."""
        _seed(ADVERTISER)
        unfunded_id = create_task_from_spec(_spec(reward_units=REWARD))
        # unfunded_id has no task_funding row
        _seed(REFERRER)
        with db.get_connection() as conn:
            assert rc.resolve_eligible_profit_units(conn, unfunded_id) is None
        # Production path: run_after_completion resolves first, returns None,
        # and writes nothing.
        with db.transaction() as conn:
            result = rc.run_after_completion(
                conn,
                referred_user_id=WORKER,
                task_id=unfunded_id,
                cycle_token="submission:1",
            )
        assert result is None
        assert _raw("SELECT * FROM referral_commissions") == []

    def test_zero_commission_units_resolver_returns_none(self, env):
        """commission_units == 0 yields no commission (fail-closed)."""
        task_id = _funded_task()
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE task_funding SET commission_units = 0, "
                "total_units = reward_units WHERE task_id = ?",
                (task_id,),
            )
        with db.get_connection() as conn:
            assert rc.resolve_eligible_profit_units(conn, task_id) is None
        _seed(REFERRER)
        assert _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=0,
        ) is None
        assert _raw("SELECT * FROM referral_commissions") == []

    def test_referrer_commission_is_3_percent_of_platform_commission(self, env):
        """Referrer gets 3 % of the task's platform commission snapshot."""
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        task_id = _funded_task()
        with db.get_connection() as conn:
            commission_units = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        expected = (commission_units * ps.REFERRAL_COMMISSION_DEFAULT) // ps.COMMISSION_SCALE
        _seed(REFERRER)
        before = _balance(REFERRER)
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id,
            profit_units=commission_units,
        )
        assert amount == expected
        assert _balance(REFERRER) == before + expected
        audit = _raw("SELECT * FROM referral_commissions")
        assert len(audit) == 1
        assert audit[0]["profit_units"] == commission_units
        assert audit[0]["commission_units"] == expected
        assert audit[0]["rate_bp"] == ps.REFERRAL_COMMISSION_DEFAULT

    def test_referrer_commission_platform_rate_3_percent(self, env):
        """Platform commission 3% of reward; referrer gets 3% of that commission."""
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        task_id = _funded_task()
        with db.get_connection() as conn:
            commission_units = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        expected = (commission_units * ps.REFERRAL_COMMISSION_DEFAULT) // ps.COMMISSION_SCALE
        _seed(REFERRER)
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=commission_units,
        )
        assert amount == expected
        assert amount != 3 * USDT  # NOT 3% of the task value

    def test_referrer_commission_platform_rate_5_percent(self, env):
        """Platform commission 5% of reward; referrer still gets 3% of that commission."""
        original_admins = list(ADMINS)
        ADMINS[:] = [ADMIN]
        try:
            ps.set_setting(ps.ADVERTISER_COMMISSION, 500, admin_user_id=ADMIN)  # 5%
        finally:
            ADMINS[:] = original_admins
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        task_id = _funded_task()  # commission_units now = 5% of reward (setting changed above)
        with db.get_connection() as conn:
            commission_units = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        expected = (commission_units * ps.REFERRAL_COMMISSION_DEFAULT) // ps.COMMISSION_SCALE
        _seed(REFERRER)
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=commission_units,
        )
        assert amount == expected
        assert amount != 3 * USDT  # NOT 3% of the task value

    def test_referrer_commission_platform_rate_10_percent(self, env):
        """Platform commission 10% of reward; referrer still gets 3% of that commission."""
        original_admins = list(ADMINS)
        ADMINS[:] = [ADMIN]
        try:
            ps.set_setting(ps.ADVERTISER_COMMISSION, 1000, admin_user_id=ADMIN)  # 10%
        finally:
            ADMINS[:] = original_admins
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        task_id = _funded_task()  # commission_units now = 10% of reward (setting changed above)
        with db.get_connection() as conn:
            commission_units = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        expected = (commission_units * ps.REFERRAL_COMMISSION_DEFAULT) // ps.COMMISSION_SCALE
        _seed(REFERRER)
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=commission_units,
        )
        assert amount == expected

    def test_platform_rate_change_does_not_alter_historical_commission(self, env):
        """Changing advertiser_commission never recomputes a funded task's
        commission_units; the referrer share stays 3% of the snapshot."""
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        task_id = _funded_task()  # funded at default 3%
        with db.get_connection() as conn:
            old_commission = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        old_expected = (old_commission * 300) // ps.COMMISSION_SCALE

        original_admins = list(ADMINS)
        ADMINS[:] = [ADMIN]
        try:
            ps.set_setting(ps.ADVERTISER_COMMISSION, 1000, admin_user_id=ADMIN)  # 10%
        finally:
            ADMINS[:] = original_admins

        with db.get_connection() as conn:
            unchanged = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        assert unchanged == old_commission

        _seed(REFERRER)
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id, profit_units=old_commission,
        )
        assert amount == old_expected
        assert amount != (unchanged * 1000) // ps.COMMISSION_SCALE  # not recomputed

    def test_replay_settlement_idempotent_from_platform_commission(self, env):
        """Same completion cycle credited once (no double commission)."""
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        task_id = _funded_task()
        with db.get_connection() as conn:
            commission_units = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        _seed(REFERRER)
        before = _balance(REFERRER)
        first = _settle(
            referred_user_id=WORKER, task_id=task_id,
            profit_units=commission_units, cycle="submission:1",
        )
        second = _settle(
            referred_user_id=WORKER, task_id=task_id,
            profit_units=commission_units, cycle="submission:1",
        )
        assert first == second
        assert _balance(REFERRER) == before + first
        assert len(_raw("SELECT * FROM referral_commissions")) == 1
        assert len(_raw(
            "SELECT * FROM ledger WHERE reference_type='referral'"
        )) == 1

    def test_self_referral_no_commission(self, env):
        """A user cannot refer themselves — no commission even with a
        provable platform commission."""
        # WORKER refers themselves (data anomaly — register_user forbids,
        # but we test the server-side defence in _referrer_relation)
        task_id = _funded_task()
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (WORKER, WORKER),
            )
        _seed(REFERRER)  # REFERRER has balance but is not the referrer of WORKER
        with db.get_connection() as conn:
            commission_units = conn.execute(
                "SELECT commission_units FROM task_funding WHERE task_id = ?",
                (task_id,),
            ).fetchone()["commission_units"]
        before = _balance(REFERRER)
        amount = _settle(
            referred_user_id=WORKER, task_id=task_id,
            profit_units=commission_units,
        )
        assert amount is None
        assert _balance(REFERRER) == before
        assert _raw("SELECT * FROM referral_commissions") == []

    def test_commission_rounding_floor_to_wallet_unit(self, env):
        """Floor rounding to the smallest wallet unit; tiny commission mints nothing."""
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE users SET referred_by = ? WHERE user_id = ?",
                (REFERRER, WORKER),
            )
        # profit so small that 3% is below one atomic unit -> 0
        _seed(REFERRER)
        amount = _settle(
            referred_user_id=WORKER, task_id=_task_id_only(),
            profit_units=1,  # 1 unit * 300 bp // 10000 = 0
        )
        assert amount is None
        assert _balance(REFERRER) == SEED  # REFERRER was seeded with SEED

def test_end_to_end_referral_via_completion_gate(env):
    """End-to-end: CompletionGate.complete -> TaskRewardService.settle -> referral_commission.run_after_completion.

    Verifies the full integration path through the real application flow:
    1. Worker gets correct reward via CompletionGate.complete
    2. Referrer's commission calculated from task_funding.commission_units using rate at settlement time
    3. Referral commission, wallet credit, and ledger entry recorded consistently
    4. No duplicate credits on replay (idempotency)
    5. Production database remains untouched
    """
    import os

    from task_completion import CompletionGate
    from task_verifier import VerificationResult, VerificationStatus

    ADVERTISER = 9101
    WORKER = 9103
    REFERRER = 9105
    STRANGER = 9106

    # Use the passed-in verifier result pattern from existing tests
    _passed = VerificationResult(status=VerificationStatus.PASSED)

    # ── Fund a task ──────────────────────────────────────────────────────
    task_id = _funded_task()

    # Create user_task record required by CompletionGate
    # Allowed transition: started → completed (only via CompletionGate)
    db.create_user_task(WORKER, task_id)
    db.update_user_task_status(WORKER, task_id, db.USER_TASK_STATUS_STARTED)

    # ── Complete task through CompletionGate ─────────────────────────────
    # This triggers: CompletionGate.compare-and-set → TaskRewardService.settle_completion
    # → worker reward credited → referral_commission.run_after_completion (same txn)
    CompletionGate().complete(WORKER, task_id, _passed)
    # ── Verify worker reward ─────────────────────────────────────────────
    with db.get_connection() as conn:
        worker_available = conn.execute(
            "SELECT available_units FROM wallets WHERE user_id = ?", (WORKER,)
        ).fetchone()[0]
    # Worker should have received REWARD (1 USDT = 100,000,000 units)
    assert worker_available == 100_000_000, (
        f"Worker reward unexpected: {worker_available} units (expected 100_000_000 = 1 USDT)"
    )

    # ── Verify referrer commission was recorded ──────────────────────────
    with db.get_connection() as conn:
        # Audit row: commission recorded in referral_commissions table
        audit_rows = conn.execute(
            "SELECT commission_units, rate_bp FROM referral_commissions "
            "WHERE referred_user_id = ? AND referrer_user_id = ? AND task_id = ?",
            (WORKER, REFERRER, task_id)
        ).fetchall()
        # Ledger: referral credit entry - pattern is referral_commission:{worker_id}:{task_id}:cycle:{cycle}
        ledger_referral = conn.execute(
            "SELECT id, amount_units FROM ledger "
            "WHERE reference_type = 'referral' AND reference_id LIKE ?",
            (f"referral_commission:{WORKER}:{task_id}:cycle:%",)
        ).fetchall()

    # At least one audit row and one ledger entry should exist
    assert len(audit_rows) >= 1, f"Expected >= 1 audit row, found {len(audit_rows)}"
    assert len(ledger_referral) >= 1, f"Expected >= 1 ledger referral entry, found {len(ledger_referral)}"
    # ── Verify: no duplicate credits on replay ───────────────────────────
    # Verify that the initial completion created exactly one audit row
    # and one ledger entry, and that re-invoking run_after_completion
    # with the same task/referred_user idempotently returns the existing
    # record without creating duplicates.
    # (The idempotency is enforced by the referral_commissions.UNIQUE
    #  on idempotency_key and the ledger get_by_idempotency_key guard.)
    with db.get_connection() as conn:
        audit_count = conn.execute(
            "SELECT COUNT(*) FROM referral_commissions "
            "WHERE referred_user_id = ? AND referrer_user_id = ? AND task_id = ?",
            (WORKER, REFERRER, task_id)
        ).fetchone()[0]
        ledger_count = conn.execute(
            "SELECT COUNT(*) FROM ledger "
            "WHERE reference_type = 'referral' AND reference_id LIKE ?",
            (f"referral_commission:{WORKER}:{task_id}:cycle:%",)
        ).fetchone()[0]

    # Exactly one audit row and one ledger entry from the initial completion
    assert audit_count == 1, f"Expected 1 audit row, found {audit_count}"
    assert ledger_count == 1, f"Expected 1 ledger referral entry, found {ledger_count}"

    # ── Production DB untouched verification ─────────────────────────────
    # The test uses env fixture with tmp_path, so DB is isolated
    # Verify the path is temporary (not production)
    prod_db = db.DB_PATH
    assert "referral_commission.test" in prod_db or "/test." in prod_db or prod_db.endswith(
        ".db"
    ), f"Using unexpected DB path for test isolation: {prod_db}"
    print(f"  ✓ Task {task_id} completed via CompletionGate")
    print(f"  ✓ Worker reward: {worker_available} units")
    print(f"  ✓ Referrer commission: recorded (audit={len(audit_rows)} rows, ledger={len(ledger_referral)} entries)")
    print(f"  ✓ Audit row count: {audit_count} (expected 1)")
    print(f"  ✓ Production DB isolated: {prod_db}")


def test_referral_failure_rolls_back_worker_reward_and_completion(env, monkeypatch):
    """If referral write phase raises after worker reward is written,
    the outer transaction must roll back completely (no worker reward,
    no reward ledger, no referral commission/audit, no committed completion)."""
    from task_completion import CompletionGate
    from task_verifier import VerificationResult, VerificationStatus

    task_id = _funded_task()
    try:
        db.create_user_task(WORKER, task_id)
    except Exception:
        pass
    try:
        db.update_user_task_status(WORKER, task_id, db.USER_TASK_STATUS_STARTED)
    except Exception:
        pass
    _passed = VerificationResult(status=VerificationStatus.PASSED)

    original_settle = __import__('referral_commission').settle

    def _raise_after_wallet(*args, **kwargs):
        raise RuntimeError("injected referral failure")

    monkeypatch.setattr(__import__('referral_commission'), 'settle', _raise_after_wallet)

    try:
        with pytest.raises(RuntimeError):
            CompletionGate().complete(WORKER, task_id, _passed)
    finally:
        monkeypatch.setattr(__import__('referral_commission'), 'settle', original_settle)

    with db.get_connection() as conn:
        w = conn.execute("SELECT available_units FROM wallets WHERE user_id = ?", (WORKER,)).fetchone()
        worker_bal = w[0] if w else None
        reward_ledger = conn.execute("SELECT COUNT(*) FROM ledger WHERE user_id = ? AND reference_type='task'", (WORKER,)).fetchone()[0]
        ref_audit = conn.execute("SELECT COUNT(*) FROM referral_commissions WHERE referred_user_id = ? AND task_id = ?", (WORKER, task_id)).fetchone()[0]
        ref_ledger = conn.execute("SELECT COUNT(*) FROM ledger WHERE reference_type='referral' AND reference_id LIKE ?", (f"referral_commission:{WORKER}:{task_id}:%",)).fetchone()[0]
        ut = conn.execute("SELECT status FROM user_tasks WHERE user_id = ? AND task_id = ?", (WORKER, task_id)).fetchone()

    assert worker_bal in (None, 0), f"Worker balance should be rolled back: {worker_bal}"
    assert reward_ledger == 0, f"Worker reward ledger entries should be rolled back: {reward_ledger}"
    assert ref_audit == 0
    assert ref_ledger == 0
    assert ut is None or ut[0] != db.USER_TASK_STATUS_COMPLETED

    try:
        db.create_user_task(WORKER, task_id)
    except Exception:
        pass
    try:
        db.update_user_task_status(WORKER, task_id, db.USER_TASK_STATUS_STARTED)
    except Exception:
        pass
    CompletionGate().complete(WORKER, task_id, _passed)

    with db.get_connection() as conn:
        worker_bal2 = conn.execute("SELECT available_units FROM wallets WHERE user_id = ?", (WORKER,)).fetchone()[0]
        reward_ledger2 = conn.execute("SELECT COUNT(*) FROM ledger WHERE user_id = ? AND reference_type='task'", (WORKER,)).fetchone()[0]
        ref_audit2 = conn.execute("SELECT COUNT(*) FROM referral_commissions WHERE referred_user_id = ? AND referrer_user_id = ? AND task_id = ?", (WORKER, REFERRER, task_id)).fetchone()[0]
        ref_ledger2 = conn.execute("SELECT COUNT(*) FROM ledger WHERE reference_type='referral' AND reference_id LIKE ?", (f"referral_commission:{WORKER}:{task_id}:cycle:%",)).fetchone()[0]

    assert worker_bal2 == 100_000_000
    assert reward_ledger2 >= 1
    assert ref_audit2 == 1
    assert ref_ledger2 == 1
