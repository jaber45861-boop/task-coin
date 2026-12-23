"""
«إدارة إعلانات Adsun» — the admin section and the switches behind it
=====================================================================

Presses go through the real ``admin_control.control_callback`` (auth,
grammar, routing), values through ``adsun_admin.adsun_text_input``, and
money through the real Reward URL on the Flask app, checked in the
wallet, the ledger and the event tables.

Run:
    python -m pytest test_adsun_admin.py -q
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse

import pytest

import admin_control
import adsun_admin
import adsun_service
import config
import db
import platform_settings as ps
import serve_miniapp
import wallet
from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data
from test_payment_methods import _answered, _callback, _run, _update

ADMIN = 700001
STRANGER = 700002
USER = 4401
BLOCK = "50563"
BOT_BLOCK = "50001"
SECRET = "reward-secret-must-never-show"
API_TOKEN = "publisher-token-must-never-show"
ENV_UNITS = 5_000_000  # ADSUN_REWARD_AMOUNT=0.05


# ── Fixtures ─────────────────────────────────────────────────────────


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    monkeypatch.setenv("ADSUN_API_TOKEN", API_TOKEN)
    monkeypatch.setenv("ADSUN_BOT_BLOCK_ID", BOT_BLOCK)
    monkeypatch.setenv("ADSUN_MINIAPP_BLOCK_ID", BLOCK)
    monkeypatch.delenv("ADSUN_INTERSTITIAL_BLOCK_ID", raising=False)
    monkeypatch.setenv("ADSUN_REWARD_SECRET", SECRET)
    monkeypatch.setenv("ADSUN_REWARD_AMOUNT", "0.05")
    monkeypatch.delenv("ADSUN_REWARD_DAILY_CAP", raising=False)
    monkeypatch.delenv("ADSUN_REWARD_SECRET_PREVIOUS", raising=False)
    monkeypatch.setattr(config, "ADMINS", [ADMIN])
    db_path = str(tmp_path / "adsun_admin.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(USER, "viewer", "Viewer")
    adsun_service.reset_request_state()
    yield db_path
    adsun_service.reset_request_state()


@pytest.fixture
def client(env):
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


# ── Admin drivers ────────────────────────────────────────────────────


class _Context:
    """The only handler context state the section uses."""

    def __init__(self):
        self.user_data: dict = {}


def _press(context, op: str, actor: int = ADMIN, chat_type="private"):
    update = _callback(actor, f"ctl:{op}", chat_type=chat_type)
    _run(admin_control.control_callback(update, context))
    return update


def _view(update) -> tuple[str, list[str]]:
    edit = update.callback_query.edit_message_text
    markup = edit.call_args[1]["reply_markup"]
    return edit.call_args[0][0], _payloads(markup)


def _payloads(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _confirm_op(payloads: list[str]) -> str:
    (data,) = [p for p in payloads if p.startswith("ctl:adsun:confirm:")]
    return data[len("ctl:"):]


def _type(context, text: str, actor: int = ADMIN, chat_type="private"):
    update = _update(actor, text, chat_type=chat_type)
    _run(adsun_admin.adsun_text_input(update, context))
    return update


def _reply(update) -> tuple[str, list[str]]:
    call = update.message.reply_text.call_args
    markup = call[1].get("reply_markup")
    return call[0][0], _payloads(markup) if markup else []


def _switch(name: str, state: str, context=None):
    """Press a switch, then its confirm button."""
    context = context or _Context()
    _, payloads = _view(_press(context, f"adsun:{name}:{state}"))
    return _press(context, _confirm_op(payloads))


def _set_value(field: str, text: str, context=None):
    context = context or _Context()
    _press(context, f"adsun:edit:{field}")
    _, payloads = _reply(_type(context, text))
    return _press(context, _confirm_op(payloads))


# ── Money helpers ────────────────────────────────────────────────────


def _auth(user_id: int = USER) -> dict:
    return {"X-Telegram-Init-Data": _make_init_data(user_id=user_id)}


def _reward(client, *, ts=None, block=BLOCK, key=SECRET, user=USER):
    query = urllib.parse.urlencode({
        "key": key,
        "userid": user,
        "block": block,
        "timestamp": int(time.time()) if ts is None else ts,
    })
    return client.get(f"/api/adsun/reward?{query}")


def _rows(sql: str) -> list[dict]:
    with db.get_connection() as conn:
        return [dict(row) for row in conn.execute(sql).fetchall()]


def _units(user_id: int = USER) -> int:
    try:
        return wallet.wallet_units(user_id).available_units
    except wallet.WalletNotFoundError:
        return 0


def _ledger_amounts() -> list[int]:
    return [
        row["amount_units"]
        for row in _rows("SELECT amount_units FROM ledger ORDER BY id")
    ]


def _events() -> list[dict]:
    return _rows("SELECT * FROM adsun_reward_events ORDER BY id")


def _unrewarded() -> list[dict]:
    return _rows("SELECT * FROM adsun_unrewarded_events")


def _audit() -> list[dict]:
    return _rows(
        "SELECT * FROM admin_audit_log WHERE target_type = 'adsun_setting' "
        "ORDER BY id"
    )


def _stored() -> dict:
    return {
        k: v for k, v in ps.list_settings().items() if k.startswith("adsun_")
    }


def _state(client) -> dict:
    return client.get("/api/adsun/miniapp", headers=_auth()).get_json()


# ── The section itself ───────────────────────────────────────────────


class TestSection:

    def test_it_is_its_own_control_center_module(self, env):
        module = admin_control.MODULES_BY_KEY["adsun"]
        assert module.label == "📺 إدارة إعلانات Adsun"
        assert "ctl:adsun" in _payloads(
            admin_control.build_dashboard_keyboard()
        )

    def test_panel_shows_the_behaviour_in_effect_before_any_change(self, env):
        text, payloads = _view(_press(_Context(), "adsun"))
        assert "📺 إدارة إعلانات Adsun" in text
        assert "عرض الإعلانات: ✅ مفعّل" in text
        assert "منح المكافآت: ✅ مفعّل" in text
        assert "مكافأة المشاهدة: 0.05000000 USDT (من إعداد الخادم)" in text
        assert "الحد اليومي لكل مستخدم (24 ساعة): بلا حد" in text
        assert "طريقة العرض: داخل التطبيق (SDK)" in text
        assert payloads == [
            "ctl:adsun:ads:off",
            "ctl:adsun:reward:off",
            "ctl:adsun:edit:amount",
            "ctl:adsun:edit:limit",
            "ctl:adsun:back",
        ]
        assert _stored() == {} and _audit() == []  # viewing writes nothing

    def test_panel_names_the_entry_interstitial_separately(
        self, env, monkeypatch
    ):
        text, _ = _view(_press(_Context(), "adsun"))
        assert "إعلان الدخول: غير مهيأ" in text
        assert adsun_admin.MISPLACED_BLOCK_NOTE not in text

        monkeypatch.setenv("ADSUN_INTERSTITIAL_BLOCK_ID", "int-50577")
        monkeypatch.setenv("ADSUN_MINIAPP_BLOCK_ID", "int-50577")
        text, _ = _view(_press(_Context(), "adsun"))
        assert "إعلان الدخول: int-50577 (Interstitial — بلا مكافأة)" in text
        assert "طريقة العرض: رسالة من البوت" in text
        assert adsun_admin.MISPLACED_BLOCK_NOTE in text

    def test_panel_shows_the_withdrawal_placement_on_its_own_line(
        self, env, monkeypatch
    ):
        monkeypatch.delenv("ADSUN_WITHDRAWAL_INTERSTITIAL_BLOCK_ID",
                           raising=False)
        text, _ = _view(_press(_Context(), "adsun"))
        assert "إعلان السحب: غير مهيأ" in text

        monkeypatch.setenv("ADSUN_WITHDRAWAL_INTERSTITIAL_BLOCK_ID",
                           "int-51000")
        text, _ = _view(_press(_Context(), "adsun"))
        assert "إعلان السحب: int-51000 (Interstitial — بلا مكافأة)" in text
        assert "إعلان الدخول: غير مهيأ" in text

    def test_back_returns_to_the_control_center(self, env):
        context = _Context()
        _press(context, "adsun:edit:amount")
        text, _ = _view(_press(context, "adsun:back"))
        assert admin_control.HEADER in text
        assert context.user_data == {}

    def test_an_unconfigured_server_is_reported_without_naming_values(
        self, env, monkeypatch
    ):
        for name in ("ADSUN_REWARD_SECRET", "ADSUN_REWARD_AMOUNT",
                     "ADSUN_MINIAPP_BLOCK_ID", "ADSUN_BOT_BLOCK_ID"):
            monkeypatch.delenv(name)
        text, _ = _view(_press(_Context(), "adsun"))
        assert "مكافأة المشاهدة: غير مضبوط" in text
        assert "طريقة العرض: غير مهيأة على الخادم" in text
        assert "غير مهيأ على الخادم" in text

    def test_text_handler_is_registered_once_in_its_own_group(self):
        from test_admin_users import _capture_handlers

        captured, _bot = _capture_handlers()
        groups = [
            group for handler, group in captured
            if getattr(handler, "callback", None)
            is adsun_admin.adsun_text_input
        ]
        assert groups == [11]
        assert sum(1 for _h, group in captured if group == 11) == 1


# ── Admin permissions ────────────────────────────────────────────────


class TestPermissions:

    @pytest.mark.parametrize("op", [
        "adsun", "adsun:ads:off", "adsun:reward:off", "adsun:edit:amount",
        "adsun:edit:limit", "adsun:confirm:0123abcd", "adsun:cancel",
        "adsun:back",
    ])
    def test_non_admins_are_refused_before_anything_happens(self, env, op):
        context = _Context()
        update = _press(context, op, actor=STRANGER)
        assert _answered(update.callback_query) == admin_control.MSG_ADMIN_ONLY
        update.callback_query.edit_message_text.assert_not_called()
        assert context.user_data == {}
        assert _stored() == {} and _audit() == []

    def test_a_non_admin_cannot_use_an_admins_confirm_card(self, env):
        context = _Context()
        _, payloads = _view(_press(context, "adsun:reward:off"))
        _press(context, _confirm_op(payloads), actor=STRANGER)
        assert adsun_service.rewards_enabled()
        assert _audit() == []

    def test_typed_values_are_admin_only(self, env):
        context = _Context()
        _press(context, "adsun:edit:amount")
        update = _type(context, "0.5", actor=STRANGER)
        update.message.reply_text.assert_not_called()
        # even a staged state that claims to be theirs
        context.user_data[adsun_admin.PENDING_KEY]["admin"] = STRANGER
        update = _type(context, "0.5", actor=STRANGER)
        update.message.reply_text.assert_not_called()
        assert _stored() == {}

    def test_groups_are_ignored(self, env):
        context = _Context()
        _press(context, "adsun:reward:off", chat_type="group")
        assert context.user_data == {}
        _press(context, "adsun:edit:amount")
        update = _type(context, "0.5", chat_type="supergroup")
        update.message.reply_text.assert_not_called()

    def test_the_write_path_checks_the_admin_again(self, env):
        with pytest.raises(ps.SettingPermissionError):
            adsun_admin.apply_change(ps.ADSUN_REWARD_ENABLED, "0", STRANGER)
        assert _stored() == {} and _audit() == []


# ── Changing settings ────────────────────────────────────────────────


class TestChanges:

    def test_a_switch_needs_confirmation_and_is_audited(self, env):
        context = _Context()
        text, payloads = _view(_press(context, "adsun:reward:off"))
        assert "منح المكافآت" in text and "⛔ متوقف" in text
        assert _stored() == {}  # preview only

        update = _press(context, _confirm_op(payloads))
        assert _answered(update.callback_query) == adsun_admin.MSG_SAVED
        text, payloads = _view(update)
        assert "منح المكافآت: ⛔ متوقف" in text
        assert adsun_admin.TEST_MODE_NOTE in text
        assert "ctl:adsun:reward:on" in payloads
        assert _stored() == {ps.ADSUN_REWARD_ENABLED: 0}

        (row,) = _audit()
        assert row["admin_id"] == ADMIN
        assert row["action"] == "adsun_setting_update"
        assert json.loads(row["field_changes"]) == {
            "key": ps.ADSUN_REWARD_ENABLED, "old": None, "new": 0,
        }

    def test_values_are_typed_previewed_then_saved(self, env):
        context = _Context()
        _press(context, "adsun:edit:amount")
        text, payloads = _reply(_type(context, "0.002"))
        assert "0.05000000 USDT (من إعداد الخادم)" in text
        assert "0.00200000 USDT" in text
        assert _stored() == {}

        _press(context, _confirm_op(payloads))
        assert _stored() == {ps.ADSUN_REWARD_UNITS: 200_000}
        _set_value("limit", "١٠", context)  # Arabic-Indic digits
        assert _stored()[ps.ADSUN_DAILY_REWARD_LIMIT] == 10
        assert [json.loads(r["field_changes"])["new"] for r in _audit()] == [
            200_000, 10,
        ]

    @pytest.mark.parametrize("text", [
        "-0.01", "-1", "0", "0.000000001", "1.00000001", "2", "abc", "1e-3",
        "NaN", "inf", "0,01", "", "  ", "9" * 40,
    ])
    def test_invalid_reward_values_are_rejected(self, env, text):
        context = _Context()
        _press(context, "adsun:edit:amount")
        reply, payloads = _reply(_type(context, text))
        assert reply.startswith("❌") and payloads == []
        assert _stored() == {} and _audit() == []
        # still waiting: a valid value can follow
        reply, _ = _reply(_type(context, "0.01"))
        assert "0.01000000 USDT" in reply

    @pytest.mark.parametrize("text", [
        "-1", "1.5", "abc", "100001", "9" * 5000,
    ])
    def test_invalid_daily_limits_are_rejected(self, env, text):
        context = _Context()
        _press(context, "adsun:edit:limit")
        reply, payloads = _reply(_type(context, text))
        assert reply.startswith("❌") and payloads == []
        assert _stored() == {}

    def test_the_settings_layer_rejects_bad_values_too(self, env):
        for key, value in (
            (ps.ADSUN_REWARD_UNITS, 0),
            (ps.ADSUN_REWARD_UNITS, -5),
            (ps.ADSUN_REWARD_UNITS, 1.5),
            (ps.ADSUN_REWARD_ENABLED, 2),
            (ps.ADSUN_ADS_ENABLED, True),
            (ps.ADSUN_DAILY_REWARD_LIMIT, "-3"),
        ):
            with pytest.raises(ps.SettingValidationError):
                ps.set_setting(key, value, admin_user_id=ADMIN)
        assert _stored() == {}

    def test_a_confirm_button_is_single_use_and_bound_to_its_card(self, env):
        context = _Context()
        _press(context, "adsun:edit:amount")
        _, old_card = _reply(_type(context, "0.5"))
        _, new_card = _reply(_type(context, "0.002"))

        update = _press(context, _confirm_op(old_card))  # outdated card
        assert _answered(update.callback_query) == adsun_admin.MSG_STALE
        assert _stored() == {}

        _press(context, _confirm_op(new_card))
        assert _stored() == {ps.ADSUN_REWARD_UNITS: 200_000}
        update = _press(context, _confirm_op(new_card))  # pressed twice
        assert _answered(update.callback_query) == adsun_admin.MSG_STALE
        assert len(_audit()) == 1

    def test_a_setting_changed_since_the_preview_is_not_overwritten(
        self, env
    ):
        context = _Context()
        _press(context, "adsun:edit:amount")
        _, card = _reply(_type(context, "0.5"))
        _set_value("amount", "0.003")  # another admin's session
        update = _press(context, _confirm_op(card))
        assert _answered(update.callback_query) == adsun_admin.MSG_CHANGED
        assert _stored() == {ps.ADSUN_REWARD_UNITS: 300_000}

    def test_cancel_and_leaving_the_section_drop_the_pending_input(self, env):
        context = _Context()
        for away in ("adsun:cancel", "users", "refresh", "settings"):
            _press(context, "adsun:edit:amount")
            _press(context, away)
            update = _type(context, "0.5")
            update.message.reply_text.assert_not_called()
        _press(context, "adsun:edit:amount")
        _run(admin_control.control_command(
            _update(ADMIN, "/control"), context
        ))
        _type(context, "0.5").message.reply_text.assert_not_called()
        assert _stored() == {}

    def test_adsun_and_settings_never_both_wait_for_text(self, env):
        context = _Context()
        _press(context, "settings:edit:advertiser_commission")
        _press(context, "adsun:edit:limit")
        assert set(context.user_data) == {adsun_admin.PENDING_KEY}
        _press(context, "settings:edit:advertiser_commission")
        assert adsun_admin.PENDING_KEY not in context.user_data


# ── Ads on, rewards off (testing ads) ────────────────────────────────


class TestAdsWithoutRewards:

    def test_ads_still_show_but_nothing_is_credited(self, client):
        _switch("reward", "off")

        state = _state(client)
        assert state["enabled"] is True and state["rewardsEnabled"] is False
        assert "adsEnabled" not in state
        assert client.get("/api/adsun/frame").status_code == 200

        response = _reward(client)
        assert response.status_code == 200
        assert response.get_json()["rewardsDisabled"] is True
        assert response.headers["Cache-Control"] == "no-store"
        assert _units() == 0
        assert _ledger_amounts() == [] and _events() == []
        assert len(_unrewarded()) == 1

    def test_an_unpaid_view_is_never_paid_later(self, client):
        _switch("reward", "off")
        ts = int(time.time()) - 5
        _reward(client, ts=ts)
        assert _reward(client, ts=ts).get_json()["duplicate"] is True

        _switch("reward", "on")
        replay = _reward(client, ts=ts)
        assert replay.get_json()["duplicate"] is True
        assert _units() == 0 and _ledger_amounts() == []

        assert _reward(client, ts=ts + 1).get_json()["message"] == "credited"
        assert _units() == ENV_UNITS

    def test_the_callback_is_still_verified(self, client):
        _switch("reward", "off")
        assert _reward(client, key="wrong").status_code == 403
        assert _reward(client, block="1").status_code == 400
        assert _unrewarded() == []

    def test_no_reward_value_is_needed_to_test_ads(self, client, monkeypatch):
        monkeypatch.delenv("ADSUN_REWARD_AMOUNT")
        assert _state(client) == {"ok": True, "enabled": False}
        _switch("reward", "off")
        assert _state(client)["enabled"] is True
        assert _reward(client).get_json()["rewardsDisabled"] is True

    def test_the_bot_ad_says_no_reward(self, client, monkeypatch):
        monkeypatch.delenv("ADSUN_MINIAPP_BLOCK_ID")
        monkeypatch.setattr(adsun_service, "fetch_ad", lambda *a: object())
        monkeypatch.setattr(adsun_service, "deliver_ad", lambda *a: None)
        _switch("reward", "off")
        assert _state(client) == {
            "ok": True, "enabled": False, "rewardsEnabled": False,
        }
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 200
        assert "المكافآت متوقفة" in response.get_json()["message"]

    def test_the_daily_limit_does_not_block_unpaid_ads(
        self, client, monkeypatch
    ):
        _set_value("limit", "1")
        assert _reward(client).get_json()["message"] == "credited"
        assert _state(client)["capReached"] is True
        _switch("reward", "off")
        assert "capReached" not in _state(client)


# ── Ads on, rewards on ───────────────────────────────────────────────


class TestAdsWithRewards:

    def test_a_verified_view_credits_wallet_and_ledger_once(self, client):
        _switch("reward", "off")
        _switch("reward", "on")  # explicitly on, saved in the database
        assert _stored() == {ps.ADSUN_REWARD_ENABLED: 1}

        state = _state(client)
        assert state["enabled"] is True and "rewardsEnabled" not in state

        ts = int(time.time())
        assert _reward(client, ts=ts).get_json()["message"] == "credited"
        assert _reward(client, ts=ts).get_json()["duplicate"] is True
        assert _units() == ENV_UNITS
        assert _ledger_amounts() == [ENV_UNITS]
        (ledger_row,) = _rows("SELECT * FROM ledger")
        assert ledger_row["entry_type"] == "credit"
        assert ledger_row["idempotency_key"] == (
            f"adsun_reward:adsun:{BLOCK}:{USER}:{ts}"
        )
        (event,) = _events()
        assert event["amount_units"] == ENV_UNITS
        assert _state(client)["rewardCount"] == 1

    def test_a_new_value_applies_to_later_rewards_only(self, client):
        ts = int(time.time()) - 10
        _reward(client, ts=ts)
        _set_value("amount", "0.002")
        _reward(client, ts=ts + 1)

        assert _ledger_amounts() == [ENV_UNITS, 200_000]
        assert [e["amount_units"] for e in _events()] == [ENV_UNITS, 200_000]
        assert _units() == ENV_UNITS + 200_000
        # replaying the older view pays nothing, not even the difference
        _set_value("amount", "1")
        assert _reward(client, ts=ts).get_json()["duplicate"] is True
        assert _units() == ENV_UNITS + 200_000

    def test_the_panel_value_needs_no_server_amount(self, client, monkeypatch):
        monkeypatch.delenv("ADSUN_REWARD_AMOUNT")
        assert _reward(client).status_code == 503
        _set_value("amount", "0.001")
        assert _reward(client).get_json()["message"] == "credited"
        assert _units() == 100_000

    def test_an_impossible_stored_value_credits_nothing(self, client):
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO platform_settings (key, value) VALUES (?, ?)",
                (ps.ADSUN_REWARD_UNITS, -100),
            )
        assert _reward(client).status_code == 503
        assert _units() == 0 and _events() == []

    def test_the_panel_limit_overrides_the_server_one(
        self, client, monkeypatch
    ):
        monkeypatch.setenv("ADSUN_REWARD_DAILY_CAP", "1")
        _set_value("limit", "2")
        now = int(time.time())
        results = [
            _reward(client, ts=now - i).get_json()["message"]
            for i in range(3)
        ]
        assert results == ["credited", "credited", "capped"]
        assert _units() == 2 * ENV_UNITS

        _set_value("limit", "0")  # no limit at all
        assert _reward(client, ts=now - 9).get_json()["message"] == "credited"
        assert _units() == 3 * ENV_UNITS

    def test_the_switch_cannot_change_while_a_reward_is_decided(
        self, env, monkeypatch
    ):
        """The switch is read under SQLite's write lock: an admin change
        made meanwhile waits until the reward is committed."""
        real = adsun_service.rewards_enabled
        admin_threads: list[threading.Thread] = []
        blocked: list[bool] = []

        def read_then_try_to_switch_off(conn=None):
            value = real(conn)
            if conn is not None:
                thread = threading.Thread(
                    target=adsun_admin.apply_change,
                    args=(ps.ADSUN_REWARD_ENABLED, "0", ADMIN),
                )
                thread.start()
                thread.join(timeout=0.5)
                blocked.append(thread.is_alive())
                admin_threads.append(thread)
            return value

        monkeypatch.setattr(
            adsun_service, "rewards_enabled", read_then_try_to_switch_off
        )
        event = adsun_service.RewardEvent(
            user_id=USER,
            block_id=BLOCK,
            reward_timestamp=int(time.time()),
            event_key=f"adsun:{BLOCK}:{USER}:999",
        )
        assert adsun_service.grant_reward(event) == "credited"
        admin_threads[0].join()

        assert blocked == [True]
        assert _units() == ENV_UNITS
        assert _stored() == {ps.ADSUN_REWARD_ENABLED: 0}


# ── Ads off ──────────────────────────────────────────────────────────


class TestAdsOff:

    def test_no_ad_is_offered_on_either_path(self, client, monkeypatch):
        def never(*args):
            raise AssertionError("Adsun must not be called")

        monkeypatch.setattr(adsun_service, "fetch_ad", never)
        _switch("ads", "off")

        assert _state(client) == {
            "ok": True, "enabled": False, "adsEnabled": False,
        }
        assert client.get("/api/adsun/frame").status_code == 404
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 403
        assert response.get_json()["error"] == "ads_disabled"

    def test_an_ad_already_shown_is_still_rewarded(self, client):
        _switch("ads", "off")
        assert _reward(client).get_json()["message"] == "credited"
        assert _units() == ENV_UNITS

    def test_ads_can_be_switched_back_on(self, client):
        _switch("ads", "off")
        _switch("ads", "on")
        assert _state(client)["enabled"] is True
        assert client.get("/api/adsun/frame").status_code == 200


# ── Secrets ──────────────────────────────────────────────────────────


def test_no_secret_reaches_a_screen_a_log_or_the_audit_trail(
    client, caplog
):
    caplog.set_level(logging.DEBUG)
    context = _Context()
    screens = [_view(_press(context, "adsun"))[0]]
    for name, state in (("ads", "off"), ("reward", "off"), ("ads", "on")):
        screens.append(_view(_switch(name, state, context))[0])
    screens.append(_view(_set_value("amount", "0.01", context))[0])
    screens.append(_view(_set_value("limit", "3", context))[0])
    _reward(client)

    audit = json.dumps(_audit())
    for text in screens + [audit, caplog.text]:
        assert SECRET not in text
        assert API_TOKEN not in text
        assert _TEST_BOT_TOKEN not in text
    assert len(_audit()) == 5
    assert "Adsun setting changed" in caplog.text
