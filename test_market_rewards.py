"""MARKET Rewards & Airdrop — service, gate-hook, routes, adapters, UI.

Covers the required checklist:
  - daily streak schedule 2/4/6/8/10/12/15(+), one claim per Cairo day,
    missed-day reset, Cairo-vs-UTC boundary (time manipulation),
    concurrent claims crediting exactly once, disabled system, cap;
  - task bonus credited once through the REAL CompletionGate on the
    same transaction as the EGP reward (EGP untouched), repeatable
    cycles, cap/disabled never blocking the EGP reward;
  - ad views: verified callbacks only — bad secret/signature, replay
    dedup by provider tx id, view mismatch/expiry, disabled-period
    callbacks never retro-paid, no daily cap;
  - independent MARKET ledger: adjustments need key+reason, balance
    never goes negative, no direct balance editing exists;
  - admin endpoints behind the project's single is_admin rule;
  - airdrop overview states (earned/eligible/locked/claimable) and
    distribution bookkeeping bounded by the allocation cap;
  - Mini App surface: Airdrop bottom-nav entry + MARKET modules.

Run:
    python3 -m pytest test_market_rewards.py -v
"""

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

import config
import db
import market_service as market
import platform_settings as settings
import serve_miniapp
from task_completion import (
    CompletionGate,
    CompletionGateError,
    VerificationResult,
    VerificationStatus,
)
from task_start import TaskStartGate
from task_verifier import (
    DeterministicTaskVerifier,
    clear_verifiers,
    register_verifier,
)
from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data

INIT_DATA_HEADER = "X-Telegram-Init-Data"

USER = 7101
OTHER = 7102
ADMIN = 7199

PASSED = VerificationResult(status=VerificationStatus.PASSED)
DAY0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


# ── fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    monkeypatch.setattr(config, "ADMINS", [ADMIN])
    db_path = str(tmp_path / "market_test.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(USER, "worker", "Worker")
    db.register_user(OTHER, "other", "Other")
    db.register_user(ADMIN, "root", "Root")
    clear_verifiers()
    register_verifier("deterministic", DeterministicTaskVerifier())
    yield db_path
    clear_verifiers()
    register_verifier("deterministic", DeterministicTaskVerifier())


@pytest.fixture
def client(env):
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


def _auth(user_id=USER):
    return {INIT_DATA_HEADER: _make_init_data(user_id=user_id)}


def _enable(**overrides):
    settings.set_setting("market_enabled", 1, admin_user_id=ADMIN)
    for key, value in overrides.items():
        settings.set_setting(key, value, admin_user_id=ADMIN)


def _market_rows(user_id=USER, source=None):
    sql = "SELECT * FROM market_ledger WHERE user_id = ?"
    params = [user_id]
    if source:
        sql += " AND source = ?"
        params.append(source)
    with db.get_connection() as conn:
        return [dict(r) for r in conn.execute(sql + " ORDER BY id", params)]


def _task(reward=50, repeatable=False) -> int:
    kwargs = {}
    if repeatable:
        kwargs = {"repeat_policy": "repeatable", "repeat_hours": 1}
    return db.create_task(
        "Reward Task", "Complete it", "deterministic", reward,
        task_data=json.dumps({"expected": "secret123"}), **kwargs,
    )


def _complete(tid, user_id=USER):
    TaskStartGate().start(user_id, tid)
    return CompletionGate().complete(user_id, tid, PASSED)


def _enable_hmac_network(secret_env="MARKET_TEST_SECRET", reward=5):
    _enable(market_ads_enabled=1, market_ad_reward=reward)
    os.environ[secret_env] = "test-hmac-secret"
    return market.create_network(
        ADMIN, name="hmacnet", adapter_key="hmac_json",
        secret_env=secret_env, enabled=True,
    )


def _seed_earned(user_id=USER, amount=100, key="seed-earned"):
    """Give a user a legitimately earned MARKET balance via the
    adjustments path (the only way balances ever legitimately move)."""
    market.admin_adjust(
        ADMIN, user_id=user_id, amount=amount,
        idempotency_key=key, reason="seed earned balance")


def _hmac_headers(body: bytes, secret="test-hmac-secret"):
    sig = hmac.new(
        secret.encode(), body, hashlib.sha256
    ).hexdigest()
    return {"X-Market-Signature": sig, "Content-Type": "application/json"}


# ════════════════════════════════════════════════════════════════════
# Daily login rewards
# ════════════════════════════════════════════════════════════════════


class TestDailyRewards:
    def test_schedule_progression_and_cap_at_day7(self, env):
        _enable()
        expected = [2, 4, 6, 8, 10, 12, 15, 15, 15]
        for i, amount in enumerate(expected):
            result = market.claim_daily(USER, now=DAY0 + timedelta(days=i))
            assert result["credited"] is True
            assert result["streak_day"] == i + 1
            assert result["reward_amount"] == amount
        overview = market.get_user_overview(USER, now=DAY0 + timedelta(days=8))
        assert overview["balance_earned"] == sum(expected)
        assert overview["balance_by_source"]["daily"] == sum(expected)

    def test_same_day_repeat_never_credits_twice(self, env):
        _enable()
        first = market.claim_daily(USER, now=DAY0)
        second = market.claim_daily(USER, now=DAY0 + timedelta(hours=5))
        assert first["credited"] is True
        assert second["already_claimed"] is True
        assert second["reward_amount"] == first["reward_amount"]
        assert len(_market_rows(source="daily")) == 1

    def test_missed_day_resets_streak_to_day1(self, env):
        _enable()
        market.claim_daily(USER, now=DAY0)
        market.claim_daily(USER, now=DAY0 + timedelta(days=1))
        result = market.claim_daily(USER, now=DAY0 + timedelta(days=3))
        assert result["streak_day"] == 1
        assert result["reward_amount"] == 2

    def test_cairo_calendar_not_utc(self, env):
        """22:30 UTC is already the NEXT day in Africa/Cairo (UTC+2)."""
        _enable()
        # 2026-01-01 21:30 UTC = 23:30 Cairo Jan 1 → day 1.
        evening = datetime(2026, 1, 1, 21, 30, tzinfo=timezone.utc)
        # 2026-01-01 22:30 UTC = 00:30 Cairo Jan 2 → day 2 (not same day).
        after_midnight_cairo = datetime(2026, 1, 1, 22, 30, tzinfo=timezone.utc)
        first = market.claim_daily(USER, now=evening)
        second = market.claim_daily(USER, now=after_midnight_cairo)
        assert first["date"] == "2026-01-01"
        assert second["date"] == "2026-01-02"
        assert second["credited"] is True
        assert second["streak_day"] == 2
        assert second["reward_amount"] == 4

    def test_daily_status_exposes_next_cairo_midnight(self, env):
        _enable()
        status = market.get_daily_status(
            USER, now=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc))
        assert status["timezone"] == "Africa/Cairo"
        assert status["date"] == "2026-01-01"
        # January: Egypt is on UTC+2 — next Cairo midnight follows.
        assert status["next_day_starts_at"] == "2026-01-02T00:00:00+02:00"
        assert status["today_streak_day"] == 1

    def test_daily_status_next_midnight_summer_dst(self, env):
        _enable()
        # July: Egypt observes DST (UTC+3).
        status = market.get_daily_status(
            USER, now=datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc))
        assert status["date"] == "2026-07-01"
        assert status["next_day_starts_at"] == "2026-07-02T00:00:00+03:00"

    def test_cairo_summer_rollover_starts_new_day(self, env):
        """20:30 UTC is still Jul 1 in Cairo (UTC+3); 21:30 UTC is Jul 2."""
        _enable()
        first = market.claim_daily(
            USER, now=datetime(2026, 7, 1, 20, 30, tzinfo=timezone.utc))
        second = market.claim_daily(
            USER, now=datetime(2026, 7, 1, 21, 30, tzinfo=timezone.utc))
        assert first["date"] == "2026-07-01"
        assert second["date"] == "2026-07-02"
        assert second["credited"] is True
        assert second["streak_day"] == 2
        assert second["reward_amount"] == 4

    def test_status_today_streak_day_caps_and_resets(self, env):
        _enable()
        for i in range(9):
            market.claim_daily(USER, now=DAY0 + timedelta(days=i))
        claimed = market.get_daily_status(
            USER, now=DAY0 + timedelta(days=8))
        assert claimed["claimed_today"] is True
        assert claimed["today_streak_day"] == 7  # day 9 folds into "7+"
        missed = market.get_daily_status(
            USER, now=DAY0 + timedelta(days=10))
        assert missed["claimed_today"] is False
        assert missed["today_streak_day"] == 1  # full missed day → reset
        assert missed["next_streak_day"] == 1

    def test_disabled_system_credits_nothing(self, env):
        with pytest.raises(market.MarketDisabledError):
            market.claim_daily(USER, now=DAY0)
        assert _market_rows() == []

    def test_allocation_cap_blocks_issuance(self, env):
        _enable(market_allocation_cap=10)
        market.claim_daily(USER, now=DAY0)                        # 2
        market.claim_daily(USER, now=DAY0 + timedelta(days=1))    # 4 → 6
        with pytest.raises(market.MarketCapReachedError):
            market.claim_daily(USER, now=DAY0 + timedelta(days=2))  # +6 > 10
        assert market.get_user_overview(USER)["balance_earned"] == 6
        assert len(_market_rows(source="daily")) == 2

    def test_zero_configured_day_records_claim_without_ledger(self, env):
        _enable(market_daily_day_1=0)
        result = market.claim_daily(USER, now=DAY0)
        assert result["credited"] is True
        assert result["reward_amount"] == 0
        assert _market_rows() == []
        # Streak still advances: tomorrow is day 2 (4 MARKET).
        nxt = market.claim_daily(USER, now=DAY0 + timedelta(days=1))
        assert nxt["streak_day"] == 2
        assert nxt["reward_amount"] == 4

    def test_concurrent_claims_credit_exactly_once(self, env):
        _enable()

        def claim(_):
            return market.claim_daily(USER, now=DAY0)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, range(16)))
        credited = [r for r in results if r["credited"]]
        assert len(credited) == 1
        assert credited[0]["reward_amount"] == 2
        assert len(_market_rows(source="daily")) == 1
        assert market.get_user_overview(USER)["balance_earned"] == 2


# ════════════════════════════════════════════════════════════════════
# Task bonus through the real CompletionGate
# ════════════════════════════════════════════════════════════════════


class TestTaskBonus:
    def test_bonus_credited_once_alongside_egp_reward(self, env):
        _enable(market_task_reward=7)
        tid = _task(reward=50)
        assert _complete(tid) is True

        # EGP reward untouched and credited exactly once (existing path).
        with db.get_connection() as conn:
            wallet = conn.execute(
                "SELECT available_units FROM wallets WHERE user_id = ?",
                (USER,),
            ).fetchone()
            egp = conn.execute(
                "SELECT COUNT(*) AS c FROM ledger WHERE user_id = ? "
                "AND reference_type = 'task'",
                (USER,),
            ).fetchone()
        assert wallet["available_units"] == 50 * 100_000_000
        assert egp["c"] == 1

        rows = _market_rows(source="task")
        assert len(rows) == 1
        assert rows[0]["amount"] == 7

        # A second completion attempt is rejected by the gate and the
        # MARKET bonus is not credited again.
        with pytest.raises(CompletionGateError):
            CompletionGate().complete(USER, tid, PASSED)
        assert len(_market_rows(source="task")) == 1

    def test_repeatable_cycle_earns_distinct_bonus(self, env):
        _enable(market_task_reward=3)
        tid = _task(reward=10, repeatable=True)
        _complete(tid)
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE user_tasks SET completed_at = datetime('now', '-2 hours') "
                "WHERE user_id = ? AND task_id = ?",
                (USER, tid),
            )
        _complete(tid)
        rows = _market_rows(source="task")
        assert len(rows) == 2
        assert rows[0]["idempotency_key"] != rows[1]["idempotency_key"]
        assert market.get_user_overview(USER)["balance_by_source"]["task"] == 6

    def test_unconfigured_bonus_keeps_egp_completion(self, env):
        _enable()  # market_task_reward unset → disabled by default
        tid = _task(reward=10)
        assert _complete(tid) is True
        assert _market_rows() == []

    def test_cap_skip_never_blocks_egp_reward(self, env):
        _enable(market_task_reward=100, market_allocation_cap=50)
        tid = _task(reward=10)
        assert _complete(tid) is True  # EGP completes despite MARKET cap
        assert _market_rows(source="task") == []

    def test_grant_is_idempotent_inside_one_transaction(self, env):
        _enable(market_task_reward=9)
        tid = _task(reward=1)
        # Simulate the gate's transaction shape: grant twice on one
        # connection — the second call must see the first's key.
        TaskStartGate().start(USER, tid)
        with db.transaction() as conn:
            first = market.grant_task_completion_bonus(
                conn, user_id=USER, task_id=tid)
            second = market.grant_task_completion_bonus(
                conn, user_id=USER, task_id=tid)
        assert first == "credited"
        assert second == "duplicate"


# ════════════════════════════════════════════════════════════════════
# Ad views & verified callbacks
# ════════════════════════════════════════════════════════════════════


class TestAdRewards:
    def test_hmac_callback_credits_once_replay_is_duplicate(self, env):
        _enable_hmac_network()
        outcome = market.complete_ad_view(
            network_name="hmacnet", provider_tx_id="tx-1", user_id=USER)
        replay = market.complete_ad_view(
            network_name="hmacnet", provider_tx_id="tx-1", user_id=USER)
        assert outcome == "credited"
        assert replay == "duplicate"
        assert market.get_user_overview(USER)["balance_by_source"]["ad"] == 5

    def test_no_daily_limit_on_ad_rewards(self, env):
        _enable_hmac_network()
        for i in range(5):
            outcome = market.complete_ad_view(
                network_name="hmacnet", provider_tx_id=f"tx-{i}",
                user_id=USER)
            assert outcome == "credited"
        assert market.get_user_overview(USER)["balance_by_source"]["ad"] == 25

    def test_view_uuid_mismatch_is_rejected(self, env):
        network = _enable_hmac_network()
        view = market.create_ad_view(OTHER, network["id"], now=DAY0)
        outcome = market.complete_ad_view(
            network_name="hmacnet", provider_tx_id="tx-x", user_id=USER,
            view_uuid=view["view_uuid"], now=DAY0)
        assert outcome == "view_mismatch"
        assert market.get_user_overview(USER)["balance_by_source"]["ad"] == 0

    def test_expired_view_cannot_complete(self, env):
        network = _enable_hmac_network()
        view = market.create_ad_view(USER, network["id"], now=DAY0)
        outcome = market.complete_ad_view(
            network_name="hmacnet", provider_tx_id="tx-late", user_id=USER,
            view_uuid=view["view_uuid"], now=DAY0 + timedelta(hours=25))
        assert outcome == "view_mismatch"
        assert _market_rows(source="ad") == []

    def test_disabled_period_callback_never_retro_paid(self, env):
        _enable_hmac_network()
        settings.set_setting("market_ads_enabled", 0, admin_user_id=ADMIN)
        outcome = market.complete_ad_view(
            network_name="hmacnet", provider_tx_id="tx-off", user_id=USER)
        assert outcome == "disabled"
        settings.set_setting("market_ads_enabled", 1, admin_user_id=ADMIN)
        replay = market.complete_ad_view(
            network_name="hmacnet", provider_tx_id="tx-off", user_id=USER)
        assert replay == "duplicate"
        assert _market_rows(source="ad") == []

    def test_unconfigured_reward_amount_credits_nothing(self, env):
        _enable(market_ads_enabled=1)  # market_ad_reward unset
        os.environ["MARKET_TEST_SECRET"] = "x"
        market.create_network(
            ADMIN, name="hmacnet", adapter_key="hmac_json",
            secret_env="MARKET_TEST_SECRET", enabled=True)
        outcome = market.complete_ad_view(
            network_name="hmacnet", provider_tx_id="tx-0", user_id=USER)
        assert outcome == "disabled"
        assert _market_rows(source="ad") == []

    def test_create_view_requires_enabled_configured_network(self, env, monkeypatch):
        _enable(market_ads_enabled=1, market_ad_reward=5)
        network = market.create_network(
            ADMIN, name="hmacnet", adapter_key="hmac_json",
            secret_env="MARKET_MISSING_SECRET_XYZ", enabled=True)
        monkeypatch.delenv("MARKET_MISSING_SECRET_XYZ", raising=False)
        with pytest.raises(market.MarketDisabledError):
            market.create_ad_view(USER, network["id"])
        monkeypatch.setenv("MARKET_MISSING_SECRET_XYZ", "now-set")
        view = market.create_ad_view(USER, network["id"], now=DAY0)
        assert view["status"] == "pending"
        mine = market.list_ad_views(USER, now=DAY0)
        assert mine[0]["view_uuid"] == view["view_uuid"]
        assert mine[0]["network_name"] == "hmacnet"

    def test_admin_only_network_management(self, env):
        with pytest.raises(market.MarketPermissionError):
            market.create_network(
                USER, name="hmacnet", adapter_key="hmac_json",
                secret_env="MARKET_TEST_SECRET")
        with pytest.raises(market.MarketValidationError):
            market.create_network(
                ADMIN, name="Bad Name!", adapter_key="hmac_json",
                secret_env="MARKET_TEST_SECRET")
        with pytest.raises(market.MarketValidationError):
            market.create_network(
                ADMIN, name="oknet", adapter_key="unknown_adapter",
                secret_env="MARKET_TEST_SECRET")


class TestAdapters:
    def test_hmac_adapter_rejects_forgery_and_garbage(self):
        from market_adapters import AdapterVerificationError, get_adapter

        adapter = get_adapter("hmac_json")
        body = json.dumps({"user_id": USER, "tx_id": "t1"}).encode()
        good = _hmac_headers(body)
        event = adapter.verify(
            args={}, raw_body=body, headers=good, secret="test-hmac-secret")
        assert event.provider_tx_id == "t1"
        assert event.user_id == USER

        with pytest.raises(AdapterVerificationError) as bad_sig:
            adapter.verify(
                args={}, raw_body=body,
                headers={"X-Market-Signature": "deadbeef"},
                secret="test-hmac-secret")
        assert bad_sig.value.code == "invalid_signature"

        forged_body = json.dumps({"user_id": OTHER, "tx_id": "t2"}).encode()
        with pytest.raises(AdapterVerificationError):
            adapter.verify(
                args={}, raw_body=forged_body, headers=good,
                secret="test-hmac-secret")

    def test_adsun_adapter_secret_and_identity(self):
        from market_adapters import AdapterVerificationError, get_adapter

        adapter = get_adapter("adsun")
        event = adapter.verify(
            args={"key": "mkt-secret", "userid": str(USER),
                  "timestamp": "1700000000", "block": "mk1"},
            raw_body=b"", headers={}, secret="mkt-secret",
            now_ts=1_700_000_300)
        assert event.provider_tx_id == f"adsun:mk1:{USER}:1700000000"

        with pytest.raises(AdapterVerificationError) as exc:
            adapter.verify(
                args={"key": "wrong", "userid": str(USER),
                      "timestamp": "1700000000"},
                raw_body=b"", headers={}, secret="mkt-secret",
                now_ts=1_700_000_300)
        assert exc.value.code == "invalid_secret"

        with pytest.raises(AdapterVerificationError) as exc:
            adapter.verify(
                args={"key": "mkt-secret", "userid": str(USER),
                      "timestamp": "not-a-number"},
                raw_body=b"", headers={}, secret="mkt-secret",
                now_ts=1_700_000_300)
        assert exc.value.code == "invalid_timestamp"


class TestCallbackFreshness:
    """AdsunAdapter timestamp window: valid / stale / future / edges."""

    NOW = 1_800_000_000

    def _verify(self, ts, window=3600):
        from market_adapters import get_adapter

        return get_adapter("adsun").verify(
            args={"key": "s", "userid": str(USER), "timestamp": str(ts)},
            raw_body=b"", headers={}, secret="s",
            max_age_seconds=window, now_ts=self.NOW)

    def test_valid_and_boundary_timestamps_pass(self):
        from market_adapters import FUTURE_SKEW_SECONDS

        assert self._verify(self.NOW).user_id == USER
        # Oldest accepted instant and furthest accepted future instant.
        assert self._verify(self.NOW - 3600).user_id == USER
        assert self._verify(self.NOW + FUTURE_SKEW_SECONDS).user_id == USER

    def test_stale_timestamp_rejected(self):
        from market_adapters import AdapterVerificationError

        with pytest.raises(AdapterVerificationError) as exc:
            self._verify(self.NOW - 3601)
        assert exc.value.code == "stale_timestamp"
        assert exc.value.http_status == 400

    def test_future_timestamp_rejected(self):
        from market_adapters import AdapterVerificationError, FUTURE_SKEW_SECONDS

        with pytest.raises(AdapterVerificationError) as exc:
            self._verify(self.NOW + FUTURE_SKEW_SECONDS + 1)
        assert exc.value.code == "future_timestamp"
        assert exc.value.http_status == 400

    def test_custom_window_respected(self):
        from market_adapters import AdapterVerificationError

        assert self._verify(self.NOW - 60, window=60).user_id == USER
        with pytest.raises(AdapterVerificationError):
            self._verify(self.NOW - 61, window=60)

    def test_default_window_is_thirty_days(self):
        from market_adapters import AdapterVerificationError, get_adapter

        adapter = get_adapter("adsun")
        args = {"key": "s", "userid": str(USER)}
        edge = self.NOW - 30 * 24 * 3600
        ok = adapter.verify(
            args={**args, "timestamp": str(edge)}, raw_body=b"",
            headers={}, secret="s", now_ts=self.NOW)
        assert ok.user_id == USER
        with pytest.raises(AdapterVerificationError) as exc:
            adapter.verify(
                args={**args, "timestamp": str(edge - 1)}, raw_body=b"",
                headers={}, secret="s", now_ts=self.NOW)
        assert exc.value.code == "stale_timestamp"


# ════════════════════════════════════════════════════════════════════
# Ledger discipline, airdrop states, distributions, revenue
# ════════════════════════════════════════════════════════════════════


class TestLedgerAndAirdrop:
    def test_adjustments_require_key_and_reason_and_never_go_negative(self, env):
        _enable()
        market.claim_daily(USER, now=DAY0)  # balance 2
        applied = market.admin_adjust(
            ADMIN, user_id=USER, amount=10,
            idempotency_key="fix-1", reason="correction")
        assert applied["outcome"] == "applied"
        assert applied["balance"] == 12

        replay = market.admin_adjust(
            ADMIN, user_id=USER, amount=10,
            idempotency_key="fix-1", reason="correction")
        assert replay["outcome"] == "duplicate"
        assert replay["balance"] == 12

        with pytest.raises(market.MarketValidationError):
            market.admin_adjust(
                ADMIN, user_id=USER, amount=-99,
                idempotency_key="fix-2", reason="clawback")
        with pytest.raises(market.MarketValidationError):
            market.admin_adjust(
                ADMIN, user_id=USER, amount=1,
                idempotency_key="fix-3", reason="")
        with pytest.raises(market.MarketPermissionError):
            market.admin_adjust(
                USER, user_id=USER, amount=1,
                idempotency_key="fix-4", reason="self-credit")

    def test_airdrop_status_derivation(self, env):
        _enable()
        market.claim_daily(USER, now=DAY0)
        overview = market.get_user_overview(USER, now=DAY0)
        assert overview["airdrop_status"] == "not_started"
        assert overview["balance_locked"] == 2
        assert overview["balance_claimable"] == 0

        market.set_airdrop_status(ADMIN, "active")
        overview = market.get_user_overview(USER, now=DAY0)
        assert overview["balance_locked"] == 0
        assert overview["balance_claimable"] == 2
        assert overview["balance_eligible"] == 2

        with pytest.raises(market.MarketValidationError):
            market.set_airdrop_status(ADMIN, "moon-soon")

    def test_distribution_records_bounded_by_cap_and_transitions(self, env):
        _enable(market_allocation_cap=100)
        did = market.record_distribution(ADMIN, total_amount=60, note="phase 1")
        with pytest.raises(market.MarketCapReachedError):
            market.record_distribution(ADMIN, total_amount=50)
        with pytest.raises(market.MarketValidationError):
            market.set_distribution_status(ADMIN, did, "completed")
        market.set_distribution_status(ADMIN, did, "approved")
        # Completion requires allocations summing exactly to the total.
        _seed_earned(amount=100)
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=60)
        done = market.set_distribution_status(ADMIN, did, "completed")
        assert done["status"] == "completed"
        assert done["completed_at"] is not None

    def test_revenue_is_recorded_not_derived_from_views(self, env):
        network = _enable_hmac_network()
        market.complete_ad_view(
            network_name="hmacnet", provider_tx_id="tx-1", user_id=USER)
        stats = market.get_admin_stats(ADMIN)
        assert stats["total_liquidity_units"] == 0  # a view is not revenue
        market.record_revenue(
            ADMIN, network_id=network["id"], amount_units=250_000, note="payout 1")
        stats = market.get_admin_stats(ADMIN)
        assert stats["total_liquidity_units"] == 250_000
        assert stats["networks"][0]["revenue_units"] == 250_000
        assert stats["networks"][0]["views_by_status"] == {"credited": 1}


class TestAllocationIntegrity:
    """Distribution completion requires exact, finalized allocations."""

    def _distribution(self, total=100):
        return market.record_distribution(ADMIN, total_amount=total)

    def test_complete_without_allocations_rejected(self, env):
        did = self._distribution()
        market.set_distribution_status(ADMIN, did, "approved")
        with pytest.raises(market.MarketValidationError) as exc:
            market.set_distribution_status(ADMIN, did, "completed")
        assert exc.value.code == "allocations_incomplete"
        assert exc.value.http_status == 409

    def test_partial_sum_rejected_as_mismatch(self, env):
        _seed_earned()
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=40)
        market.set_distribution_status(ADMIN, did, "approved")
        with pytest.raises(market.MarketValidationError) as exc:
            market.set_distribution_status(ADMIN, did, "completed")
        assert exc.value.code == "allocations_mismatch"

    def test_exact_sum_completes_and_flows_to_overview(self, env):
        market.admin_adjust(
            ADMIN, user_id=USER, amount=100,
            idempotency_key="seed-100", reason="seed")
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=100)
        market.set_distribution_status(ADMIN, did, "approved")
        done = market.set_distribution_status(ADMIN, did, "completed")
        assert done["status"] == "completed"
        overview = market.get_user_overview(USER)
        assert overview["total_distributed"] == 100
        assert overview["balance_eligible"] == 0

    def test_allocation_cannot_exceed_total(self, env):
        _seed_earned()
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=60)
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=did, user_id=OTHER, amount=50)
        assert exc.value.code == "allocation_exceeds_total"

    def test_duplicate_allocation_rejected(self, env):
        _seed_earned()
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=10)
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=did, user_id=USER, amount=10)
        assert exc.value.code == "duplicate_allocation"

    def test_no_allocation_after_finalization(self, env):
        _seed_earned()
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=100)
        market.set_distribution_status(ADMIN, did, "approved")
        market.set_distribution_status(ADMIN, did, "completed")
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=did, user_id=OTHER, amount=1)
        assert exc.value.code == "distribution_finalized"

        cancelled = self._distribution()
        market.set_distribution_status(ADMIN, cancelled, "cancelled")
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=cancelled, user_id=USER, amount=1)
        assert exc.value.code == "distribution_finalized"

    def test_completed_is_terminal(self, env):
        _seed_earned()
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=100)
        market.set_distribution_status(ADMIN, did, "approved")
        market.set_distribution_status(ADMIN, did, "completed")
        with pytest.raises(market.MarketValidationError) as exc:
            market.set_distribution_status(ADMIN, did, "approved")
        assert exc.value.code == "invalid_status_transition"

    def test_bypass_inserted_over_allocation_blocks_completion(self, env):
        _seed_earned()
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=100)
        # Simulate rows created outside the service guard.
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO market_distribution_users "
                "(distribution_id, user_id, amount) VALUES (?, ?, 1)",
                (did, OTHER),
            )
        market.set_distribution_status(ADMIN, did, "approved")
        with pytest.raises(market.MarketValidationError) as exc:
            market.set_distribution_status(ADMIN, did, "completed")
        assert exc.value.code == "allocations_mismatch"

    def test_allocation_requires_existing_rows_and_admin(self, env):
        did = self._distribution()
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=did, user_id=999999, amount=1)
        assert exc.value.code == "user_not_found"
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=999999, user_id=USER, amount=1)
        assert exc.value.code == "distribution_not_found"
        with pytest.raises(market.MarketPermissionError):
            market.record_user_allocation(
                USER, distribution_id=did, user_id=USER, amount=1)


class TestAllocationBalanceIntegrity:
    """Reserved allocations (draft+approved+completed) may never
    exceed the user's earned MARKET balance — the MEDIUM fix."""

    def _distribution(self, total=100):
        return market.record_distribution(ADMIN, total_amount=total)

    def test_allocate_exact_earned_accepted(self, env):
        _seed_earned(amount=100)
        did = self._distribution(total=200)
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=100)
        overview = market.get_user_overview(USER)
        assert overview["balance_reserved"] == 100
        assert overview["balance_eligible"] == 0

    def test_allocate_above_earned_rejected(self, env):
        _seed_earned(amount=100)
        did = self._distribution(total=200)
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=did, user_id=USER, amount=101)
        assert exc.value.code == "allocation_exceeds_balance"
        assert market.get_user_overview(USER)["balance_reserved"] == 0

    def test_cross_batch_approved_reservation_blocks_second(self, env):
        _seed_earned(amount=100)
        batch_a = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=batch_a, user_id=USER, amount=70)
        market.set_distribution_status(ADMIN, batch_a, "approved")
        batch_b = self._distribution()
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=batch_b, user_id=USER, amount=40)
        assert exc.value.code == "allocation_exceeds_balance"

    def test_cross_batch_draft_reservation_blocks_second(self, env):
        _seed_earned(amount=100)
        batch_a = self._distribution()  # stays draft — still reserves
        market.record_user_allocation(
            ADMIN, distribution_id=batch_a, user_id=USER, amount=70)
        batch_b = self._distribution()
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=batch_b, user_id=USER, amount=40)
        assert exc.value.code == "allocation_exceeds_balance"

    def test_cancel_releases_reservation(self, env):
        _seed_earned(amount=100)
        batch_a = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=batch_a, user_id=USER, amount=70)
        market.set_distribution_status(ADMIN, batch_a, "cancelled")
        assert market.get_user_overview(USER)["balance_reserved"] == 0
        batch_b = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=batch_b, user_id=USER, amount=100)

    def test_completed_allocation_stays_reserved(self, env):
        _seed_earned(amount=100)
        batch_a = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=batch_a, user_id=USER, amount=100)
        market.set_distribution_status(ADMIN, batch_a, "approved")
        market.set_distribution_status(ADMIN, batch_a, "completed")
        batch_b = self._distribution()
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=batch_b, user_id=USER, amount=1)
        assert exc.value.code == "allocation_exceeds_balance"
        overview = market.get_user_overview(USER)
        assert overview["total_distributed"] == 100
        assert overview["balance_reserved"] == 100

    def test_concurrent_allocations_never_over_reserve(self, env):
        _seed_earned(amount=100)
        batches = [self._distribution(total=30) for _ in range(10)]

        def attempt(did):
            try:
                market.record_user_allocation(
                    ADMIN, distribution_id=did, user_id=USER, amount=30)
                return "ok"
            except market.MarketValidationError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(attempt, batches))
        assert outcomes.count("ok") == 3  # 3×30 ≤ 100 < 4×30
        assert all(
            o in ("ok", "allocation_exceeds_balance") for o in outcomes)
        overview = market.get_user_overview(USER)
        assert overview["balance_reserved"] == 90
        assert overview["balance_eligible"] == 10

    def test_earn_more_unlocks_only_new_balance(self, env):
        _seed_earned(amount=100)
        batch_a = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=batch_a, user_id=USER, amount=100)
        market.admin_adjust(
            ADMIN, user_id=USER, amount=50,
            idempotency_key="seed-more", reason="more earned")
        batch_b = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=batch_b, user_id=USER, amount=50)
        batch_c = self._distribution()
        with pytest.raises(market.MarketValidationError) as exc:
            market.record_user_allocation(
                ADMIN, distribution_id=batch_c, user_id=USER, amount=1)
        assert exc.value.code == "allocation_exceeds_balance"

    def test_completion_revalidates_after_balance_drop(self, env):
        _seed_earned(amount=100)
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=100)
        market.set_distribution_status(ADMIN, did, "approved")
        market.admin_adjust(
            ADMIN, user_id=USER, amount=-30,
            idempotency_key="clawback-30", reason="correction")
        with pytest.raises(market.MarketValidationError) as exc:
            market.set_distribution_status(ADMIN, did, "completed")
        assert exc.value.code == "allocations_exceed_earned_balance"
        with db.get_connection() as conn:
            status = conn.execute(
                "SELECT status FROM market_distributions WHERE id = ?",
                (did,),
            ).fetchone()["status"]
        assert status == "approved"

    def test_failed_operations_leave_state_unchanged(self, env):
        _seed_earned(amount=100)
        did = self._distribution()
        market.record_user_allocation(
            ADMIN, distribution_id=did, user_id=USER, amount=60)

        def snapshot():
            with db.get_connection() as conn:
                ledger = conn.execute(
                    "SELECT COUNT(*) AS n, COALESCE(SUM(amount),0) AS s "
                    "FROM market_ledger").fetchone()
                allocs = conn.execute(
                    "SELECT COUNT(*) AS n, COALESCE(SUM(amount),0) AS s "
                    "FROM market_distribution_users").fetchone()
                status = conn.execute(
                    "SELECT status FROM market_distributions WHERE id = ?",
                    (did,),
                ).fetchone()["status"]
            return (ledger["n"], ledger["s"], allocs["n"], allocs["s"], status)

        market.set_distribution_status(ADMIN, did, "approved")
        before = snapshot()
        with pytest.raises(market.MarketValidationError):
            market.record_user_allocation(
                ADMIN, distribution_id=did, user_id=OTHER, amount=50)
        assert snapshot() == before
        with pytest.raises(market.MarketValidationError):
            market.set_distribution_status(ADMIN, did, "completed")
        assert snapshot() == before

    def test_overview_surfaces_over_reservation_without_clamp(self, env):
        _seed_earned(amount=10)
        did = self._distribution()
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO market_distribution_users "
                "(distribution_id, user_id, amount) VALUES (?, ?, 50)",
                (did, USER),
            )
        overview = market.get_user_overview(USER)
        assert overview["balance_earned"] == 10
        assert overview["balance_reserved"] == 50
        assert overview["balance_eligible"] == -40  # shown, not clamped
        assert overview["total_distributed"] == 0

    def test_admin_stats_reserved_and_distributed_consistency(self, env):
        _seed_earned(amount=300)
        draft = self._distribution(total=30)
        market.record_user_allocation(
            ADMIN, distribution_id=draft, user_id=USER, amount=30)
        approved = self._distribution(total=20)
        market.record_user_allocation(
            ADMIN, distribution_id=approved, user_id=USER, amount=20)
        market.set_distribution_status(ADMIN, approved, "approved")
        completed = self._distribution(total=50)
        market.record_user_allocation(
            ADMIN, distribution_id=completed, user_id=USER, amount=50)
        market.set_distribution_status(ADMIN, completed, "approved")
        market.set_distribution_status(ADMIN, completed, "completed")
        cancelled = self._distribution(total=10)
        market.record_user_allocation(
            ADMIN, distribution_id=cancelled, user_id=USER, amount=10)
        market.set_distribution_status(ADMIN, cancelled, "cancelled")

        stats = market.get_admin_stats(ADMIN)
        assert stats["reserved_allocations"] == 100   # 30+20+50, excl. cancelled
        assert stats["distributed_allocations"] == 50


# ════════════════════════════════════════════════════════════════════
# HTTP routes
# ════════════════════════════════════════════════════════════════════


class TestMarketRoutes:
    def test_unauthenticated_rejected(self, client):
        assert client.get("/api/market/overview").status_code == 401
        assert client.post("/api/market/daily/claim", json={}).status_code == 401
        bad = client.get(
            "/api/market/overview",
            headers={INIT_DATA_HEADER: "user_id=1&hash=deadbeef"},
        )
        assert bad.status_code == 401

    def test_claim_flow_and_identity_binding(self, client):
        _enable()
        # A spoofed user_id in the body is ignored: identity is initData.
        resp = client.post(
            "/api/market/daily/claim", json={"user_id": OTHER},
            headers=_auth(USER))
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["credited"] is True
        assert data["reward_amount"] == 2
        assert _market_rows(OTHER) == []

        again = client.post(
            "/api/market/daily/claim", json={}, headers=_auth(USER))
        assert again.get_json()["already_claimed"] is True
        assert len(_market_rows(source="daily")) == 1

        overview = client.get("/api/market/overview", headers=_auth(USER))
        assert overview.get_json()["balance_earned"] == 2

    def test_disabled_system_returns_503(self, client):
        resp = client.post(
            "/api/market/daily/claim", json={}, headers=_auth(USER))
        assert resp.status_code == 503
        assert resp.get_json()["error"] == "market_disabled"

    def test_admin_endpoints_require_admin(self, client):
        assert client.get(
            "/api/market/admin/stats", headers=_auth(USER)).status_code == 403
        resp = client.get("/api/market/admin/stats", headers=_auth(ADMIN))
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["allocation_cap"] == 1_000_000_000
        assert set(data["by_source"]) == {"daily", "task", "ad", "adjustment"}
        assert data["settings"]["market_daily_day_1"] == 2

    def test_admin_settings_whitelist_and_validation(self, client):
        rejected = client.post(
            "/api/market/admin/settings",
            json={"key": "adsun_reward_units", "value": 5},
            headers=_auth(ADMIN))
        assert rejected.status_code == 400

        ok = client.post(
            "/api/market/admin/settings",
            json={"key": "market_task_reward", "value": 7},
            headers=_auth(ADMIN))
        assert ok.status_code == 200
        assert ok.get_json()["value"] == 7

        invalid = client.post(
            "/api/market/admin/settings",
            json={"key": "market_task_reward", "value": -5},
            headers=_auth(ADMIN))
        assert invalid.status_code == 400

    def test_network_admin_flow_and_public_listing(self, client, monkeypatch):
        _enable(market_ads_enabled=1, market_ad_reward=5)
        monkeypatch.setenv("MARKET_UI_SECRET", "ui-secret")
        created = client.post(
            "/api/market/admin/networks",
            json={"name": "hmacnet", "adapter_key": "hmac_json",
                  "secret_env": "MARKET_UI_SECRET", "enabled": True},
            headers=_auth(ADMIN))
        assert created.status_code == 200
        net_id = created.get_json()["network"]["id"]

        public = client.get("/api/market/ads/networks", headers=_auth(USER))
        names = [n["name"] for n in public.get_json()["networks"]]
        assert names == ["hmacnet"]

        disabled = client.post(
            f"/api/market/admin/networks/{net_id}",
            json={"enabled": False}, headers=_auth(ADMIN))
        assert disabled.status_code == 200
        public = client.get("/api/market/ads/networks", headers=_auth(USER))
        assert public.get_json()["networks"] == []

    def test_hmac_callback_route_end_to_end(self, client):
        network = _enable_hmac_network()
        body = json.dumps(
            {"user_id": USER, "tx_id": "route-tx-1"}).encode()
        bad = client.post(
            "/api/market/ads/callback/hmacnet", data=body,
            headers={"X-Market-Signature": "00" * 32,
                     "Content-Type": "application/json"})
        assert bad.status_code == 403
        assert _market_rows(source="ad") == []

        good = client.post(
            "/api/market/ads/callback/hmacnet", data=body,
            headers=_hmac_headers(body))
        assert good.status_code == 200
        assert good.get_json()["outcome"] == "credited"
        assert good.headers.get("Cache-Control") == "no-store"

        replay = client.post(
            "/api/market/ads/callback/hmacnet", data=body,
            headers=_hmac_headers(body))
        assert replay.get_json()["outcome"] == "duplicate"
        assert market.get_user_overview(USER)["balance_by_source"]["ad"] == 5

        missing = client.post(
            "/api/market/ads/callback/nope", data=body,
            headers=_hmac_headers(body))
        assert missing.status_code == 404
        assert network["name"] == "hmacnet"

    def test_adsun_callback_route_separate_secret(self, client, monkeypatch):
        monkeypatch.setenv("MARKET_ADSUN_TEST_SECRET", "mkt-secret")
        _enable(market_ads_enabled=1, market_ad_reward=4)
        market.create_network(
            ADMIN, name="adsun", adapter_key="adsun",
            secret_env="MARKET_ADSUN_TEST_SECRET", enabled=True)
        ts = int(time.time())
        url = (
            "/api/market/ads/callback/adsun"
            f"?key=mkt-secret&userid={USER}&timestamp={ts}&block=mk1"
        )
        resp = client.get(url)
        assert resp.status_code == 200
        assert resp.get_json()["outcome"] == "credited"
        replay = client.get(url)
        assert replay.get_json()["outcome"] == "duplicate"

        wrong = client.get(
            "/api/market/ads/callback/adsun"
            f"?key=nope&userid={USER}&timestamp={ts + 1}&block=mk1")
        assert wrong.status_code == 403
        assert market.get_user_overview(USER)["balance_by_source"]["ad"] == 4

    def test_create_view_route(self, client):
        network = _enable_hmac_network()
        created = client.post(
            "/api/market/ads/views", json={"network_id": network["id"]},
            headers=_auth(USER))
        assert created.status_code == 200
        view = created.get_json()["view"]
        assert view["status"] == "pending"
        assert view["view_uuid"]

        body = json.dumps(
            {"user_id": USER, "tx_id": "view-tx",
             "view_uuid": view["view_uuid"]}).encode()
        done = client.post(
            "/api/market/ads/callback/hmacnet", data=body,
            headers=_hmac_headers(body))
        assert done.get_json()["outcome"] == "credited"
        views = client.get(
            "/api/market/ads/views", headers=_auth(USER)).get_json()
        assert views["views"][0]["status"] == "credited"

    def test_adjustment_and_distribution_routes(self, client):
        _enable()
        resp = client.post(
            "/api/market/admin/adjustments",
            json={"user_id": USER, "amount": 30,
                  "idempotency_key": "route-adj-1", "reason": "promo"},
            headers=_auth(ADMIN))
        assert resp.status_code == 200
        assert resp.get_json()["balance"] == 30

        over = client.post(
            "/api/market/admin/adjustments",
            json={"user_id": USER, "amount": -99,
                  "idempotency_key": "route-adj-2", "reason": "x"},
            headers=_auth(ADMIN))
        assert over.status_code == 409

        dist = client.post(
            "/api/market/admin/distributions",
            json={"total_amount": 100, "note": "phase 1"},
            headers=_auth(ADMIN))
        assert dist.status_code == 200
        did = dist.get_json()["distribution_id"]
        skip = client.post(
            f"/api/market/admin/distributions/{did}/status",
            json={"status": "completed"}, headers=_auth(ADMIN))
        assert skip.status_code == 409


    def test_adsun_callback_stale_and_future_rejected(self, client, monkeypatch):
        monkeypatch.setenv("MARKET_ADSUN_TEST_SECRET", "mkt-secret")
        _enable(market_ads_enabled=1, market_ad_reward=4)
        market.create_network(
            ADMIN, name="adsun", adapter_key="adsun",
            secret_env="MARKET_ADSUN_TEST_SECRET", enabled=True)
        now = int(time.time())

        stale = client.get(
            "/api/market/ads/callback/adsun"
            f"?key=mkt-secret&userid={USER}&timestamp={now - 31 * 86400}&block=mk1")
        assert stale.status_code == 400
        assert stale.get_json()["error"] == "stale_timestamp"

        future = client.get(
            "/api/market/ads/callback/adsun"
            f"?key=mkt-secret&userid={USER}&timestamp={now + 86400}&block=mk1")
        assert future.status_code == 400
        assert future.get_json()["error"] == "future_timestamp"
        assert _market_rows(source="ad") == []

        fresh = client.get(
            "/api/market/ads/callback/adsun"
            f"?key=mkt-secret&userid={USER}&timestamp={now}&block=mk1")
        assert fresh.get_json()["outcome"] == "credited"

    def test_distribution_allocations_route_flow(self, client):
        _enable()
        market.admin_adjust(
            ADMIN, user_id=USER, amount=100,
            idempotency_key="route-seed", reason="seed")
        dist = client.post(
            "/api/market/admin/distributions",
            json={"total_amount": 100}, headers=_auth(ADMIN))
        did = dist.get_json()["distribution_id"]
        approve = client.post(
            f"/api/market/admin/distributions/{did}/status",
            json={"status": "approved"}, headers=_auth(ADMIN))
        assert approve.status_code == 200

        early = client.post(
            f"/api/market/admin/distributions/{did}/status",
            json={"status": "completed"}, headers=_auth(ADMIN))
        assert early.status_code == 409
        assert early.get_json()["error"] == "allocations_incomplete"

        allocated = client.post(
            f"/api/market/admin/distributions/{did}/allocations",
            json={"user_id": USER, "amount": 100}, headers=_auth(ADMIN))
        assert allocated.status_code == 200

        denied = client.post(
            f"/api/market/admin/distributions/{did}/allocations",
            json={"user_id": OTHER, "amount": 1}, headers=_auth(USER))
        assert denied.status_code == 403

        done = client.post(
            f"/api/market/admin/distributions/{did}/status",
            json={"status": "completed"}, headers=_auth(ADMIN))
        assert done.status_code == 200

        late = client.post(
            f"/api/market/admin/distributions/{did}/allocations",
            json={"user_id": OTHER, "amount": 1}, headers=_auth(ADMIN))
        assert late.status_code == 409
        assert late.get_json()["error"] == "distribution_finalized"

        airdrop = client.get("/api/market/airdrop", headers=_auth(USER))
        assert airdrop.get_json()["total_distributed"] == 100


# ════════════════════════════════════════════════════════════════════
# Mini App surface (static contract)
# ════════════════════════════════════════════════════════════════════


class TestMiniAppSurface:
    def _read(self, path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_airdrop_bottom_nav_entry(self):
        html = self._read("miniapp/index.html")
        assert 'data-page="airdrop"' in html
        assert 'js/market.js' in html

    def test_market_module_wires_pages_and_apis(self):
        js = self._read("miniapp/js/market.js")
        assert "/api/market/daily/claim" in js
        assert "MARKET Rewards" in js
        assert "renderAirdrop" in js
        app = self._read("miniapp/js/app.js")
        assert "Market.renderRewards()" in app
        assert "Market.renderAirdrop()" in app
        nav = self._read("miniapp/js/navigation.js")
        assert "page === 'market'" in nav

    def test_no_claim_or_transfer_action_in_ui(self):
        js = self._read("miniapp/js/market.js")
        # The airdrop page must not grow a claim/transfer action.
        assert "data-testid=\"airdrop-claim\"" not in js
        assert "/ton" not in js.lower()

    def test_daily_card_below_profile_balance(self):
        profile = self._read("miniapp/js/profile.js")
        account_idx = profile.find('data-testid="profile-account"')
        daily_idx = profile.find('data-testid="market-daily-slot"')
        actions_idx = profile.find('data-testid="profile-actions"')
        assert 0 <= account_idx < daily_idx < actions_idx
        assert "Market.mountDaily" in profile

    def test_daily_card_design_contract(self):
        js = self._read("miniapp/js/market.js")
        assert "assets/market-coin.png" in js
        assert "market-daily-countdown" in js
        assert "next_day_starts_at" in js
        assert "Africa/Cairo" in js
        assert "[2, 4, 6, 8, 10, 12, 15]" in js
        assert "market-day-check" in js
        assert "تفويت يوم كامل يعيد السلسلة إلى اليوم الأول" in js
        assert "mountDaily" in js
        css = self._read("miniapp/css/app.css")
        assert ".market-daily" in css
        assert ".market-day.is-today" in css
        assert ".market-day-check" in css
        assert ".market-daily-countdown-value" in css

    def test_market_coin_asset_served(self, client):
        path = "miniapp/assets/market-coin.png"
        assert os.path.isfile(path)
        assert os.path.getsize(path) > 0
        resp = client.get("/assets/market-coin.png")
        assert resp.status_code == 200
        assert resp.mimetype == "image/png"

    def test_daily_midnight_refresh_retry_contract(self):
        js = self._read("miniapp/js/market.js")
        assert ("DAILY_RETRY_DELAYS_MS = "
                "[1000, 2000, 4000, 8000, 16000, 30000]") in js
        assert "async function _refreshDailyWithRetry(body, attempt)" in js
        assert "if (_dailyRetryTimer) return;" in js
        assert "if (_dailyRefreshPromise)" in js
        # At Cairo midnight the stale state is marked BEFORE the
        # refresh cycle starts (never act on yesterday's payload).
        expiry = js[js.find("if (diff <= 0)"):]
        assert expiry.find("_markDailyStale(body);") \
            < expiry.find("_refreshDailyWithRetry(body, 0);")

    def test_daily_stale_claim_button_hidden_contract(self):
        js = self._read("miniapp/js/market.js")
        assert "button.style.display = 'none'" in js
        assert "button.disabled = true" in js
        assert "market-daily-updating" in js
        # Both triggers (midnight expiry + post-claim refetch) hide
        # the stale button and join the single-flight refresh.
        assert js.count("_refreshDailyWithRetry(body, 0)") == 2
        assert js.count("_markDailyStale(body);") == 2


# Behavioral harness for the daily card (executed in node with a
# stub DOM, fake timers and a scripted fetch — see
# TestDailyMidnightRetry).  market.js itself arrives on stdin.
_DAILY_RETRY_HARNESS_JS = r'''const fs = require('fs'), vm = require('vm');
class El {
  constructor(tag){ this.tagName=tag.toUpperCase(); this.children=[]; this.className='';
    this._text=''; this.attributes={}; this.parent=null; this.disabled=false; this.type='';
    this.src=''; this.alt=''; this.style={}; this._listeners={}; }
  set textContent(v){ this._text=v; if(v==='') this.children=[]; }
  get textContent(){ return this._text + this.children.map(c=>c.textContent).join(''); }
  appendChild(c){ c.parent=this; this.children.push(c); return c; }
  setAttribute(k,v){ this.attributes[k]=v; }
  getAttribute(k){ return this.attributes[k]; }
  addEventListener(t,fn){ (this._listeners[t]=this._listeners[t]||[]).push(fn); }
  click(){ if(this.disabled) return; (this._listeners.click||[]).forEach(fn=>fn()); }
  querySelector(sel){
    let test;
    if(sel.startsWith('[data-testid=')) { const id=sel.slice(sel.indexOf('"')+1, sel.lastIndexOf('"')); test=e=>e.attributes['data-testid']===id; }
    else if(sel.startsWith('.')) { const cls=sel.slice(1); test=e=>(e.className||'').split(' ').includes(cls); }
    else { test=e=>e.tagName===sel.toUpperCase(); }
    let hit=null;
    const walk=e=>{ if(hit) return; if(test(e)){hit=e;return;} (e.children||[]).forEach(walk); };
    walk(this); return hit;
  }
  closest(){ return null; }
}
const root = new El('div');
const documentStub = {
  createElement:(t)=>new El(t), body:root,
  contains:(el)=>{ let n=el; while(n){ if(n===root) return true; n=n.parent; } return false; },
};
let timeouts=[], intervals=[], nextId=1, delaysRun=[];
const timers = {
  setTimeout:(fn,delay)=>{ const t={id:nextId++,fn,delay,cancelled:false}; timeouts.push(t); return t.id; },
  clearTimeout:(id)=>{ const t=timeouts.find(t=>t.id===id); if(t) t.cancelled=true; },
  setInterval:(fn,ms)=>{ const t={id:nextId++,fn,ms,cancelled:false}; intervals.push(t); return t.id; },
  clearInterval:(id)=>{ const t=intervals.find(t=>t.id===id); if(t) t.cancelled=true; },
};
function pendingTimeout(){ return timeouts.find(t=>!t.cancelled); }
function runNextTimeout(){ const t=pendingTimeout(); if(!t) throw new Error('no pending timeout'); t.cancelled=true; delaysRun.push(t.delay); t.fn(); }
let getCount=0, postCount=0, getScript=[], postPayload={ok:true,credited:true};
function fetchStub(url, opts){
  const method=(opts&&opts.method)||'GET';
  if(method==='POST'){ postCount++; return Promise.resolve({json:async()=>postPayload}); }
  getCount++;
  const next=getScript.shift();
  const val = next ? next() : {ok:false};
  return Promise.resolve(val).then(v=>({json:async()=>v}));
}
const sandbox = { document:documentStub, console, fetch:fetchStub,
  setTimeout:timers.setTimeout, clearTimeout:timers.clearTimeout,
  setInterval:timers.setInterval, clearInterval:timers.clearInterval };
sandbox.window=sandbox; sandbox.globalThis=sandbox;
vm.createContext(sandbox);
const Market = vm.runInContext(fs.readFileSync(0,'utf8')+'\n;Market;', sandbox);

function walk(el,fn){ fn(el); (el.children||[]).forEach(c=>walk(c,fn)); }
function byTestid(el,id){ let h=null; walk(el,e=>{ if(e.attributes&&e.attributes['data-testid']===id) h=e; }); return h; }
function allByClass(el,cls){ const o=[]; walk(el,e=>{ if((e.className||'').split(' ').includes(cls)) o.push(e); }); return o; }
let failures=0;
function check(name,cond){ console.log((cond?'PASS':'FAIL')+' '+name); if(!cond) failures++; }
async function micro(){ for(let i=0;i<25;i++) await Promise.resolve(); await new Promise(r=>setImmediate(r)); }
const sched=[2,4,6,8,10,12,15];
const past=new Date(Date.now()-1000).toISOString();
const future=new Date(Date.now()+3*3600*1000).toISOString();

(async()=>{
  // ── A: midnight refresh fails twice, backoff retries, then succeeds
  delaysRun=[]; timeouts=[]; intervals=[];
  const P1={ok:true,enabled:true,daily:{schedule:sched,claimed_today:true,current_streak:3,next_streak_day:4,today_streak_day:3,today_reward:6,next_reward:8,next_day_starts_at:past}};
  const P2={ok:true,enabled:true,daily:{schedule:sched,claimed_today:false,current_streak:3,next_streak_day:4,today_streak_day:4,today_reward:6,next_reward:8,next_day_starts_at:future}};
  getScript=[()=>P1, ()=>({ok:false}), ()=>({ok:false}), ()=>P2];
  let slot=new El('div'); root.appendChild(slot); getCount=0;
  await Market.mountDaily(slot); await micro();
  check('A1 mount+first refresh attempted (2 GETs)', getCount===2);
  check('A2 countdown pinned 00:00:00, updating note shown', byTestid(slot,'market-daily-countdown-value').textContent==='00:00:00' && !!byTestid(slot,'market-daily-updating'));
  check('A3 retry pending with 1000ms', !!pendingTimeout() && pendingTimeout().delay===1000);
  runNextTimeout(); await micro();
  check('A4 retry1 failed (3 GETs), next delay 2000ms', getCount===3 && !!pendingTimeout() && pendingTimeout().delay===2000);
  check('A5 still stale/updating during backoff', !!byTestid(slot,'market-daily-updating'));
  runNextTimeout(); await micro();
  check('A6 retry2 succeeded (4 GETs), backoff was [1000,2000]', getCount===4 && delaysRun.join(',')==='1000,2000');
  const cellsA=allByClass(slot,'market-day');
  check('A7 fresh render: day4 is today, claim visible, note gone', cellsA[3].className.includes('is-today') && !!byTestid(slot,'market-claim') && byTestid(slot,'market-claim').style.display!=='none' && !byTestid(slot,'market-daily-updating'));

  // ── B: unclaimed stale button hidden; overlapping triggers join one fetch
  timeouts=[]; intervals=[];
  const P1u={ok:true,enabled:true,daily:{schedule:sched,claimed_today:false,current_streak:1,next_streak_day:2,today_streak_day:2,today_reward:2,next_reward:4,next_day_starts_at:past}};
  const P2u={ok:true,enabled:true,daily:{schedule:sched,claimed_today:true,current_streak:2,next_streak_day:3,today_streak_day:2,today_reward:4,next_reward:6,next_day_starts_at:future}};
  let resolveFetch=null;
  getScript=[()=>P1u, ()=>new Promise(r=>{ resolveFetch=()=>r(P2u); }), ()=>P2u];
  slot=new El('div'); root.appendChild(slot); getCount=0; postCount=0;
  await Market.mountDaily(slot); await micro();
  const staleBtn=byTestid(slot,'market-claim');
  check('B1 stale claim button hidden+disabled at expiry', !!staleBtn && staleBtn.style.display==='none' && staleBtn.disabled===true);
  check('B2 exactly one refresh GET in flight', getCount===2);
  const lastInterval=intervals[intervals.length-1];
  lastInterval.fn(); lastInterval.fn(); await micro();
  check('B3 repeated expiry ticks do not overlap requests', getCount===2);
  staleBtn.click(); await micro();
  check('B4 click on hidden/disabled stale button sends no POST', postCount===0);
  resolveFetch(); await micro(); await micro();
  check('B5 after recovery: claimed render, no claim button', slot.textContent.includes('تم تسجيل حضور اليوم') && !byTestid(slot,'market-claim'));

  // ── C: double-click claim posts exactly once, then fresh claimed render
  timeouts=[]; intervals=[];
  const P1c={ok:true,enabled:true,daily:{schedule:sched,claimed_today:false,current_streak:0,next_streak_day:1,today_streak_day:1,today_reward:0,next_reward:2,next_day_starts_at:future}};
  const P2c={ok:true,enabled:true,daily:{schedule:sched,claimed_today:true,current_streak:1,next_streak_day:2,today_streak_day:1,today_reward:2,next_reward:4,next_day_starts_at:future}};
  getScript=[()=>P1c, ()=>P2c]; postCount=0; getCount=0;
  slot=new El('div'); root.appendChild(slot);
  await Market.mountDaily(slot); await micro();
  const btn=byTestid(slot,'market-claim');
  check('C1 claim button visible before claim', !!btn && btn.style.display!=='none');
  btn.click(); btn.click(); await micro(); await micro();
  check('C2 double click -> exactly one POST', postCount===1);
  check('C3 fresh claimed render after POST refetch', slot.textContent.includes('تم تسجيل حضور اليوم') && !byTestid(slot,'market-claim'));

  console.log(failures===0 ? 'DAILY-RETRY-OK' : 'DAILY-RETRY-FAIL failures='+failures);
  process.exit(failures===0?0:1);
})().catch(e=>{ console.error('HARNESS-ERROR', e && e.stack || e); process.exit(2); });
'''


class TestDailyMidnightRetry:
    """PR #30 review fix, proven behaviorally in node.

    A failed overview refresh at Cairo midnight must retry with
    backoff (never strand yesterday's card), the stale claim
    button must stay hidden while refreshing, refresh requests
    must never overlap, and a double-clicked claim posts once.
    """

    def test_midnight_failure_retries_and_stale_button_hidden(self):
        if shutil.which("node") is None:
            pytest.skip("node is not available in this environment")
        with open("miniapp/js/market.js", encoding="utf-8") as fh:
            source = fh.read()
        result = subprocess.run(
            ["node", "-e", _DAILY_RETRY_HARNESS_JS],
            input=source, capture_output=True, text=True, timeout=120,
        )
        assert "DAILY-RETRY-OK" in result.stdout, (
            f"daily retry harness failed:\n{result.stdout}\n{result.stderr}"
        )
        assert result.returncode == 0, (
            f"daily retry harness exit={result.returncode}:\n"
            f"{result.stdout}\n{result.stderr}"
        )
