"""
Withdrawal configure-gap regression (isolated DB only)
======================================================
The user-facing «إعدادات السحب غير مكتملة» is the CORRECT fail-closed
behaviour when a required admin-configured platform setting has never
been set (no default is ever invented).  This suite pins the boundary
end-to-end through the real HTTP layer:

  - with no withdrawal settings configured, a VALID Vodafone Cash
    request is refused with `withdrawal_settings_missing` and the exact
    Arabic message, PLUS the machine-readable `missing_keys` naming the
    settings the admin must configure
  - once the admin configures them through the project's settings
    contract, the SAME request succeeds: one PENDING row, wallet
    reserved, ledger hold — and a retry cannot double-charge
  - amount/minimum/balance/destination/authorization boundaries stay
    enforced; other payout rails and the deposit method list still work

No real money, no production rows: temporary SQLite only.

Run:
    python3 -m pytest test_withdrawal_config_gap.py -v
"""

import sqlite3
from decimal import Decimal

import pytest

import config
import db
import platform_settings
import payment_method_store
import rate_store
import serve_miniapp
import wallet
from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data

INIT_DATA_HEADER = "X-Telegram-Init-Data"
USER_A = 6601
USER_B = 6602
ADMIN_ID = 6175354851
RATE_TEXT = "54.9"
PM_DESTINATION = "01000000000"     # fake platform destination (tests only)
UNITS_SCALE = 100_000_000          # 1 USDT


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    db_path = str(tmp_path / "withdrawal_config_gap.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(USER_A, "alice", "Alice")
    db.register_user(USER_B, "bob", "Bob")
    monkeypatch.setattr(config, "ADMINS", [ADMIN_ID])
    config.CHANNELS.clear()
    yield db_path
    config.CHANNELS.clear()


@pytest.fixture
def client(env):
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


def _auth(user_id: int = USER_A) -> dict:
    return {INIT_DATA_HEADER: _make_init_data(user_id=user_id)}


def _make_pm(db_path: str, *, category: str, asset: str) -> int:
    pm = payment_method_store.create_payment_method(
        category=category,
        display_name="TEST " + asset,
        asset=asset,
        network="BEP20" if category == "crypto" else None,
        provider="TEST-PROVIDER",
        destination=PM_DESTINATION if category == "cash"
        else "0x0000000000000000000000000000000000000000",
        instructions="Test",
        created_by=1,
        db_path=db_path,
    )
    return pm.id


def _set_rate(db_path: str, text: str = RATE_TEXT) -> None:
    rate_store.set_rate(text, admin_user_id=ADMIN_ID, db_path=db_path)


def _set_withdrawal_settings(
    db_path: str,
    *,
    minimum_units: int = int(Decimal("0.05") * UNITS_SCALE),
    fee_units: int = int(Decimal("0.01") * UNITS_SCALE),
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        for key, value in (
            (platform_settings.MINIMUM_WITHDRAWAL_UNITS, minimum_units),
            (platform_settings.WITHDRAWAL_FEE_UNITS, fee_units),
        ):
            platform_settings.set_setting(
                key, value, admin_user_id=ADMIN_ID, conn=conn
            )
        conn.commit()
    finally:
        conn.close()


def _fund(user_id: int = USER_A, usdt: int = 5000) -> None:
    wallet.ensure_wallet(user_id)
    wallet.credit_units(user_id, usdt * UNITS_SCALE)


def _wallet(db_path: str, user_id: int = USER_A):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT available_units, held_units FROM wallets "
            "WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return (int(row["available_units"]), int(row["held_units"]))
    finally:
        conn.close()


def _withdrawal_count(db_path: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM withdrawal_requests"
        ).fetchone()[0]
    finally:
        conn.close()


def _post(client, pm_id: int, amount: str, user_id: int = USER_A,
          destination: str = "01012345678"):
    body = {
        "payment_method_id": pm_id,
        "amount": amount,
        "user_destination": destination,
    }
    return client.post(
        "/api/withdrawal", headers=_auth(user_id), json=body
    )


class TestWithdrawalSettingsGap:
    def test_unconfigured_settings_refuse_with_actionable_message(
        self, client, env
    ):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)
        _fund()
        resp = _post(client, pm_id, "30")
        assert resp.status_code == 503
        data = resp.get_json()
        assert data["error"] == "withdrawal_settings_missing"
        assert data["message"] == (
            "إعدادات السحب غير مكتملة، تواصل مع الإدارة"
        )
        assert data["missing_keys"] == [
            platform_settings.MINIMUM_WITHDRAWAL_UNITS
        ]
        assert _withdrawal_count(env) == 0
        assert _wallet(env) == (5000 * UNITS_SCALE, 0)

    def test_message_lists_the_actually_missing_key(self, client, env):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)
        _fund()
        conn = sqlite3.connect(env)
        try:
            platform_settings.set_setting(
                platform_settings.MINIMUM_WITHDRAWAL_UNITS,
                5_000_000, admin_user_id=ADMIN_ID, conn=conn,
            )
            conn.commit()
        finally:
            conn.close()
        data = _post(client, pm_id, "30").get_json()
        assert data["error"] == "withdrawal_settings_missing"
        assert data["missing_keys"] == [
            platform_settings.WITHDRAWAL_FEE_UNITS
        ]
        assert _withdrawal_count(env) == 0

    def test_valid_withdrawal_created_after_settings_complete(
        self, client, env
    ):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)
        _set_withdrawal_settings(env)
        _fund()
        before = _wallet(env)
        body = {
            "payment_method_id": pm_id,
            "amount": "30",
            "user_destination": "01012345678",
            "user_id": USER_B,   # must be ignored — identity from initData
        }
        resp = client.post(
            "/api/withdrawal", headers=_auth(USER_A), json=body
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        data = resp.get_json()
        assert data["ok"] is True
        assert data["request"]["status"] == "pending"
        assert data["request"]["native_unit"] == "EGP"
        assert data["request"]["amount"] == "30"
        after = _wallet(env)
        assert after[0] < before[0] and after[1] > before[1]
        assert _withdrawal_count(env) == 1
        conn = sqlite3.connect(env)
        try:
            owner = conn.execute(
                "SELECT user_id FROM withdrawal_requests"
            ).fetchone()[0]
        finally:
            conn.close()
        assert owner == USER_A

    def test_retry_never_double_charges(self, client, env):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)
        _set_withdrawal_settings(env)
        _fund()
        first = _post(client, pm_id, "30")
        assert first.status_code == 200
        after_first = _wallet(env)
        second = _post(client, pm_id, "30")
        assert second.status_code == 409
        assert second.get_json()["error"] in ("pending_exists", "cooldown")
        assert _wallet(env) == after_first
        assert _withdrawal_count(env) == 1

    def test_below_minimum_rejected(self, client, env):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)
        _set_withdrawal_settings(env)
        _fund()
        # Vodafone's binding minimum is the approved EGP contract
        # (withdrawal_rules.MIN_WITHDRAW_EGP = 10 EGP): 5 EGP < 10 EGP
        resp = _post(client, pm_id, "5")
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid_amount"
        assert "أقل من الحد الأدنى" in resp.get_json()["message"]
        assert _withdrawal_count(env) == 0

    def test_insufficient_balance_rejected(self, client, env):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)
        _set_withdrawal_settings(env)
        wallet.ensure_wallet(USER_A)   # zero-balance wallet
        resp = _post(client, pm_id, "30")
        assert resp.status_code == 409
        assert resp.get_json()["error"] == "insufficient_balance"
        assert _withdrawal_count(env) == 0

    def test_invalid_destination_rejected(self, client, env):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)
        _set_withdrawal_settings(env)
        _fund()
        resp = _post(client, pm_id, "30", destination="   ")
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid_request"
        assert _withdrawal_count(env) == 0

    def test_other_rail_and_deposit_methods_unaffected(self, client, env):
        cash_pm = _make_pm(env, category="cash", asset="EGP")
        usdt_pm = _make_pm(env, category="crypto", asset="USDT")
        _set_rate(env)
        _set_withdrawal_settings(env)
        _fund()
        assert _post(client, cash_pm, "30").status_code == 200
        _fund(USER_B, 200)
        resp = _post(client, usdt_pm, "1", user_id=USER_B,
                     destination="0x1111111111111111111111111111111111111111")
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["request"]["native_unit"] == "USDT"
        meth = client.get("/api/deposit/methods", headers=_auth(USER_B))
        assert meth.status_code == 200
        assert meth.get_json()["ok"] is True


class TestEgpFeeDerived:
    """End-to-end (real HTTP): the Vodafone EGP fee is derived at the
    CURRENT approved rate from the admin's USDT fee setting — zero when
    the setting is zero, and re-derived when the setting or the rate
    changes."""

    def test_zero_usdt_fee_gives_zero_egp_fee(self, client, env):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)
        _set_withdrawal_settings(env, fee_units=0)
        _fund()
        data = _post(client, pm_id, "30").get_json()
        assert data["ok"] is True
        assert Decimal(data["request"]["fee"]) == Decimal("0.00")
        assert data["request"]["fee"] in ("0.00", "0")

    def test_usdt_fee_change_re_derives_egp_fee(self, client, env):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_rate(env)                       # 54.9 EGP/USDT
        _fund(USER_A)
        _fund(USER_B)
        # 0.5 USDT → 0.5 × 54.9 = 27.45 EGP
        _set_withdrawal_settings(env, fee_units=50_000_000)
        fee_a = Decimal(_post(client, pm_id, "30").get_json()["request"]["fee"])
        assert fee_a == Decimal("27.45")
        # 10 USDT → 549.00 EGP (new user: the old request holds a slot)
        _set_withdrawal_settings(env, fee_units=1_000_000_000)
        fee_b = Decimal(_post(client, pm_id, "30", user_id=USER_B)
                        .get_json()["request"]["fee"])
        assert fee_b == Decimal("549.00")

    def test_rate_change_re_derives_egp_fee(self, client, env):
        pm_id = _make_pm(env, category="cash", asset="EGP")
        _set_withdrawal_settings(env, fee_units=50_000_000)
        _fund(USER_A)
        _fund(USER_B)
        _set_rate(env)                        # 54.9 → 27.45 EGP
        fee_high = Decimal(_post(client, pm_id, "30").get_json()["request"]["fee"])
        assert fee_high == Decimal("27.45")
        _set_rate(env, "30.0")                # 30.0 → 15.00 EGP
        fee_low = Decimal(_post(client, pm_id, "30", user_id=USER_B)
                          .get_json()["request"]["fee"])
        assert fee_low == Decimal("15.00")

