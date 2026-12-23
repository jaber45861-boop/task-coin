"""
Adsun Mini App SDK — server side
================================

The in-app (SDK) ad shares the existing Reward URL: these tests pin
that the Mini App block is accepted next to the bot block, that only a
verified server-to-server callback ever credits (once, with ledger),
that the SDK document is sandboxed away from the app page, that the
bot delivery path keeps using its own block, and that each
interstitial placement (entry, «السحب») has its own setting and can
never be rewarded.

Run:
    python -m pytest test_adsun_miniapp.py -q
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hashlib
import json
import logging
import threading
import time
import urllib.parse
import urllib.request

import pytest
from werkzeug.serving import make_server

import adsun_frame
import adsun_service
import app_security
import config
import db
import platform_settings as ps
import serve_miniapp
import wallet

from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data

# Test-only values — never production secrets.
INIT_DATA_HEADER = "X-Telegram-Init-Data"
USER_A = 5501
USER_B = 5502
ADMIN = 990_001
BOT_BLOCK = "50001"
MINI_BLOCK = "50563"
TOKEN = "pub-token-test-value"
SECRET = "reward-secret-test-value"
AMOUNT_UNITS = 5_000_000  # 0.05 USDT


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    monkeypatch.setenv("ADSUN_API_TOKEN", TOKEN)
    monkeypatch.setenv("ADSUN_BOT_BLOCK_ID", BOT_BLOCK)
    monkeypatch.setenv("ADSUN_MINIAPP_BLOCK_ID", MINI_BLOCK)
    monkeypatch.delenv("ADSUN_INTERSTITIAL_BLOCK_ID", raising=False)
    monkeypatch.delenv("ADSUN_WITHDRAWAL_INTERSTITIAL_BLOCK_ID",
                       raising=False)
    monkeypatch.setenv("ADSUN_REWARD_SECRET", SECRET)
    monkeypatch.setenv("ADSUN_REWARD_AMOUNT", "0.05")
    db_path = str(tmp_path / "adsun_miniapp.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(USER_A, "alice", "Alice")
    adsun_service.reset_request_state()
    yield db_path
    adsun_service.reset_request_state()


@pytest.fixture
def client(env):
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


def _auth(user_id: int = USER_A, **kwargs) -> dict:
    return {INIT_DATA_HEADER: _make_init_data(user_id=user_id, **kwargs)}


def _callback(block: str, *, user_id: int = USER_A, ts: int | None = None,
              key: str | None = SECRET) -> str:
    params = {
        "userid": str(user_id),
        "block": block,
        "timestamp": str(int(time.time()) if ts is None else ts),
    }
    if key is not None:
        params["key"] = key
    return "/api/adsun/reward?" + urllib.parse.urlencode(params)


def _state(client, user_id: int = USER_A) -> dict:
    response = client.get("/api/adsun/miniapp", headers=_auth(user_id))
    assert response.status_code == 200
    return response.get_json()


def _rows(sql: str) -> list:
    with db.get_connection() as conn:
        return [dict(row) for row in conn.execute(sql).fetchall()]


def _events() -> list:
    return _rows("SELECT * FROM adsun_reward_events ORDER BY id")


def _ledger() -> list:
    return _rows("SELECT * FROM ledger ORDER BY id")


def _units(user_id: int = USER_A) -> int:
    return wallet.wallet_units(user_id).available_units


# ── In-app state endpoint ───────────────────────────────────────────


class TestMiniAppState:

    def test_requires_verified_init_data(self, client):
        expired = _auth(auth_date=int(time.time()) - 2 * 86_400)
        hashless = _auth(include_hash=False)
        for headers in ({}, {INIT_DATA_HEADER: "forged"}, expired, hashless):
            response = client.get("/api/adsun/miniapp", headers=headers)
            assert response.status_code == 401
            assert response.get_json()["error"] == "unauthenticated"

    def test_enabled_state_exposes_only_public_settings(self, client):
        response = client.get("/api/adsun/miniapp", headers=_auth())
        assert response.get_json() == {
            "ok": True,
            "enabled": True,
            "blockId": MINI_BLOCK,
            "rewardCount": 0,
            "balance": "0.00000000",
        }
        assert response.headers["Cache-Control"] == "no-store"
        body = response.get_data(as_text=True)
        assert SECRET not in body and TOKEN not in body

    @pytest.mark.parametrize("name, value", [
        ("ADSUN_MINIAPP_BLOCK_ID", None),
        ("ADSUN_MINIAPP_BLOCK_ID", "int-50563"),
        ("ADSUN_REWARD_SECRET", None),
        ("ADSUN_REWARD_AMOUNT", None),
    ])
    def test_disabled_without_block_or_reward_path(
        self, client, monkeypatch, name, value
    ):
        if value is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, value)
        assert _state(client) == {"ok": True, "enabled": False}

    def test_reading_state_never_changes_money(self, client):
        client.get(
            "/api/adsun/miniapp?rewardCount=9&balance=100", headers=_auth()
        )
        assert client.post("/api/adsun/miniapp", headers=_auth()
                           ).status_code == 405
        assert _units() == 0 and _events() == [] and _ledger() == []


# ── Reward URL with both blocks ─────────────────────────────────────


class TestRewardBlocks:

    def test_miniapp_block_credits_once_with_ledger(self, client):
        ts = int(time.time())
        response = client.get(_callback(MINI_BLOCK, ts=ts))
        assert response.status_code == 200
        assert response.get_json()["ok"] is True

        key = f"adsun:{MINI_BLOCK}:{USER_A}:{ts}"
        assert _units() == AMOUNT_UNITS
        [event] = _events()
        assert (event["event_key"], event["block_id"]) == (key, MINI_BLOCK)
        [entry] = _ledger()
        assert entry["entry_type"] == "credit"
        assert entry["amount_units"] == AMOUNT_UNITS
        assert entry["reference_id"] == key
        state = _state(client)
        assert state["rewardCount"] == 1
        assert state["balance"] == "0.05000000"

    def test_bot_block_still_credits(self, client):
        assert client.get(_callback(BOT_BLOCK)).status_code == 200
        assert _units() == AMOUNT_UNITS
        assert _events()[0]["block_id"] == BOT_BLOCK
        # Bot rewards are not in-app views, but the balance is real.
        state = _state(client)
        assert state["rewardCount"] == 0
        assert state["balance"] == "0.05000000"

    @pytest.mark.parametrize("block", ["99999", "50513", "505630", ""])
    def test_wrong_block_is_rejected(self, client, block):
        response = client.get(_callback(block))
        assert response.status_code == 400
        assert response.get_json()["error"] == "invalid_block"
        assert _units() == 0 and _events() == [] and _ledger() == []

    def test_miniapp_block_alone_is_enough(self, client, monkeypatch):
        monkeypatch.delenv("ADSUN_BOT_BLOCK_ID")
        assert client.get(_callback(MINI_BLOCK)).status_code == 200
        assert client.get(_callback(BOT_BLOCK)).status_code == 400
        assert _units() == AMOUNT_UNITS

    def test_unconfigured_miniapp_block_is_rejected(
        self, client, monkeypatch
    ):
        monkeypatch.delenv("ADSUN_MINIAPP_BLOCK_ID")
        response = client.get(_callback(MINI_BLOCK))
        assert response.status_code == 400
        assert response.get_json()["error"] == "invalid_block"
        assert _units() == 0

    def test_unauthenticated_callback_is_rejected(self, client):
        for url in (_callback(MINI_BLOCK, key=None),
                    _callback(MINI_BLOCK, key="guess")):
            # Even a signed-in Mini App user cannot credit themselves.
            response = client.get(url, headers=_auth())
            assert response.status_code == 403
        assert client.post(_callback(MINI_BLOCK)).status_code == 405
        assert _units() == 0 and _events() == [] and _ledger() == []

    @pytest.mark.parametrize("offset", [-31 * 86_400, 3_600])
    def test_stale_or_future_callback_is_rejected(self, client, offset):
        response = client.get(
            _callback(MINI_BLOCK, ts=int(time.time()) + offset)
        )
        assert response.status_code == 400
        assert response.get_json()["error"] == "invalid_timestamp"
        assert _units() == 0

    def test_replayed_callback_credits_once(self, client):
        url = _callback(MINI_BLOCK)
        assert client.get(url).get_json()["ok"] is True
        replay = client.get(url)
        assert replay.status_code == 200
        assert replay.get_json()["duplicate"] is True
        assert _units() == AMOUNT_UNITS
        assert len(_events()) == 1 and len(_ledger()) == 1
        assert _state(client)["rewardCount"] == 1

    def test_reward_count_is_per_user(self, client):
        db.register_user(USER_B, "bob", "Bob")
        assert client.get(_callback(MINI_BLOCK, user_id=USER_B)
                          ).status_code == 200
        assert _state(client, USER_A)["rewardCount"] == 0
        assert _state(client, USER_B)["rewardCount"] == 1

    def test_reward_reaches_the_account_summary(self, client):
        """Wallet and Profile read GET /api/me: ad money is wallet money."""
        def me() -> dict:
            response = client.get("/api/me", headers=_auth())
            assert response.status_code == 200
            return response.get_json()

        before = me()
        assert before["stats"]["earnedUnits"] == 0
        assert client.get(_callback(MINI_BLOCK)).status_code == 200
        after = me()
        assert after["wallet"]["availableUnits"] == AMOUNT_UNITS
        # Earnings, but never a completed or in-progress task.
        assert after["stats"] == {
            "completedTasks": 0,
            "inProgressTasks": 0,
            "earnedUnits": AMOUNT_UNITS,
        }


# ── The sandboxed SDK document ──────────────────────────────────────


def _directives(policy: str) -> dict:
    parts = (part.split() for part in policy.split(";") if part.strip())
    return {words[0]: words[1:] for words in parts}


class TestSdkFrame:

    def test_frame_is_absent_while_disabled(self, client, monkeypatch):
        monkeypatch.delenv("ADSUN_MINIAPP_BLOCK_ID")
        assert client.get("/api/adsun/frame").status_code == 404

    def test_frame_is_sandboxed_and_pins_its_script(self, client):
        response = client.get("/api/adsun/frame")
        assert response.status_code == 200
        assert response.mimetype == "text/html"
        assert response.headers["Cache-Control"] == "no-store"
        csp = _directives(response.headers["Content-Security-Policy"])

        assert csp["sandbox"] == ["allow-scripts"]  # opaque origin
        assert csp["default-src"] == ["'none'"]
        body = response.get_data(as_text=True)
        assert body.count("<script>") == body.count("</script>") == 1
        script = body.split("<script>", 1)[1].split("</script>", 1)[0]
        digest = base64.b64encode(
            hashlib.sha256(script.encode("utf-8")).digest()
        ).decode()
        assert csp["script-src"] == [
            "https://api.adsun.io", f"'sha256-{digest}'"
        ]
        assert "'self'" in csp["frame-ancestors"]
        assert set(app_security.FRAME_ANCESTORS) <= set(csp["frame-ancestors"])

    def test_frame_loads_the_official_sdk_without_secrets(self, client):
        body = client.get("/api/adsun/frame").get_data(as_text=True)
        assert adsun_frame.SDK_URL == "https://api.adsun.io/sdk.js"
        assert f"'{adsun_frame.SDK_URL}'" in body
        for secret in (SECRET, TOKEN, _TEST_BOT_TOKEN, "ADSUN_"):
            assert secret not in body
        # Production mode: the SDK debug flag is never passed.
        assert "init({ blockId: blockId })" in body
        assert "debug:" not in body

    def test_app_page_policy_is_unchanged(self, client):
        for path in ("/", "/js/adsun.js", "/api/adsun/miniapp"):
            response = client.get(path, headers=_auth())
            policy = response.headers["Content-Security-Policy"]
            assert policy == app_security.CSP_POLICY
            assert "adsun" not in policy
        assert "sandbox" not in app_security.CSP_POLICY


# ── Bot delivery keeps working ──────────────────────────────────────


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        return json.dumps({
            "text_html": "<b>Ad</b>",
            "click_url": "https://ads.example/c",
            "button_name": "Open",
            "button_reward_name": "Claim",
            "reward_url": "https://ads.example/r",
        }).encode()


def _scheduler(coroutine):
    future: concurrent.futures.Future = concurrent.futures.Future()
    asyncio.run(coroutine)
    future.set_result(None)
    return future


def test_bot_delivery_still_uses_the_bot_block(client, monkeypatch):
    requested: list[str] = []
    sent: list[int] = []

    def urlopen(request, timeout=None):
        requested.append(request.full_url)
        return _Response()

    async def sender(chat_id, ad):
        sent.append(chat_id)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    adsun_service.bind(sender, _scheduler)
    try:
        response = client.post("/api/adsun/request", headers=_auth())
    finally:
        adsun_service.unbind()
    assert response.get_json()["ok"] is True
    assert sent == [USER_A]
    query = urllib.parse.parse_qs(urllib.parse.urlparse(requested[0]).query)
    assert query["blockid"] == [BOT_BLOCK]


# ── Entry interstitial: its own setting, never rewarded ─────────────

PROD_BOT_BLOCK = "50563"
INTERSTITIAL_BLOCK = "int-50577"


@pytest.fixture
def entry_client(client, monkeypatch):
    """The requested setup: bot Reward block + entry interstitial."""
    monkeypatch.setenv("ADSUN_BOT_BLOCK_ID", PROD_BOT_BLOCK)
    monkeypatch.delenv("ADSUN_MINIAPP_BLOCK_ID")
    monkeypatch.setenv("ADSUN_INTERSTITIAL_BLOCK_ID", INTERSTITIAL_BLOCK)
    return client


def _entry(client) -> dict:
    response = client.get("/api/adsun/interstitial", headers=_auth())
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()


class TestEntryInterstitial:

    def test_requires_verified_init_data(self, entry_client):
        for headers in ({}, {INIT_DATA_HEADER: "forged"}):
            response = entry_client.get(
                "/api/adsun/interstitial", headers=headers
            )
            assert response.status_code == 401
            assert response.get_json()["error"] == "unauthenticated"

    def test_offers_only_the_interstitial_block(self, entry_client):
        assert _entry(entry_client) == {
            "ok": True, "enabled": True, "blockId": INTERSTITIAL_BLOCK,
        }

    @pytest.mark.parametrize("value", [
        None, "", "50577", "int-", "task-50577", "int-50577x",
    ])
    def test_unset_or_malformed_means_no_entry_ad(
        self, entry_client, monkeypatch, value
    ):
        if value is None:
            monkeypatch.delenv("ADSUN_INTERSTITIAL_BLOCK_ID")
        else:
            monkeypatch.setenv("ADSUN_INTERSTITIAL_BLOCK_ID", value)
        assert _entry(entry_client) == {"ok": True, "enabled": False}
        assert entry_client.get("/api/adsun/frame").status_code == 404

    def test_needs_no_reward_or_bot_settings(self, entry_client, monkeypatch):
        for name in ("ADSUN_BOT_BLOCK_ID", "ADSUN_API_TOKEN",
                     "ADSUN_REWARD_SECRET", "ADSUN_REWARD_AMOUNT"):
            monkeypatch.delenv(name)
        assert _entry(entry_client)["enabled"] is True
        assert entry_client.get("/api/adsun/frame").status_code == 200

    def test_admin_ads_switch_stops_it_but_rewards_switch_does_not(
        self, entry_client, monkeypatch
    ):
        monkeypatch.setattr(config, "ADMINS", [ADMIN])
        ps.set_setting(ps.ADSUN_REWARD_ENABLED, 0, admin_user_id=ADMIN)
        assert _entry(entry_client)["enabled"] is True
        ps.set_setting(ps.ADSUN_ADS_ENABLED, 0, admin_user_id=ADMIN)
        assert _entry(entry_client) == {"ok": True, "enabled": False}
        assert entry_client.get("/api/adsun/frame").status_code == 404

    def test_reading_it_records_nothing(self, entry_client):
        _entry(entry_client)
        assert _events() == [] and _ledger() == [] and _units() == 0

    def test_runs_beside_an_in_app_reward_block(self, client, monkeypatch):
        monkeypatch.setenv("ADSUN_INTERSTITIAL_BLOCK_ID", INTERSTITIAL_BLOCK)
        assert _state(client)["blockId"] == MINI_BLOCK
        assert _entry(client)["blockId"] == INTERSTITIAL_BLOCK
        assert adsun_service.reward_block_ids() == (BOT_BLOCK, MINI_BLOCK)

    @pytest.mark.parametrize("value", [INTERSTITIAL_BLOCK, "50577"])
    def test_the_miniapp_variable_never_carries_the_interstitial(
        self, entry_client, monkeypatch, value
    ):
        """ADSUN_MINIAPP_BLOCK_ID is the in-app Reward block only."""
        monkeypatch.setenv("ADSUN_MINIAPP_BLOCK_ID", value)
        assert _state(entry_client) == {"ok": True, "enabled": False}
        assert adsun_service.reward_block_ids() == (PROD_BOT_BLOCK,)

    def test_the_miniapp_variable_alone_shows_no_entry_ad(
        self, entry_client, monkeypatch
    ):
        monkeypatch.delenv("ADSUN_INTERSTITIAL_BLOCK_ID")
        monkeypatch.setenv("ADSUN_MINIAPP_BLOCK_ID", INTERSTITIAL_BLOCK)
        assert _entry(entry_client) == {"ok": True, "enabled": False}

    def test_the_bot_variable_cannot_make_it_rewardable_either(
        self, entry_client, monkeypatch
    ):
        monkeypatch.setenv("ADSUN_BOT_BLOCK_ID", "50577")
        assert adsun_service.reward_block_ids() == ()
        assert entry_client.get(_callback("50577")).status_code == 503
        assert _events() == [] and _ledger() == [] and _units() == 0

    @pytest.mark.parametrize("block", ["50577", INTERSTITIAL_BLOCK])
    def test_an_interstitial_view_is_never_credited(self, entry_client, block):
        response = entry_client.get(_callback(block))
        assert response.status_code == 400
        assert response.get_json()["error"] == "invalid_block"
        assert _events() == [] and _ledger() == [] and _units() == 0

    def test_with_no_reward_block_every_callback_is_refused(
        self, entry_client, monkeypatch
    ):
        monkeypatch.delenv("ADSUN_BOT_BLOCK_ID")
        for block in ("50577", INTERSTITIAL_BLOCK, PROD_BOT_BLOCK):
            response = entry_client.get(_callback(block))
            assert response.status_code == 503
        assert _events() == [] and _ledger() == []

    def test_the_rewarded_button_stays_on_the_bot_block(
        self, entry_client, monkeypatch
    ):
        requested: list[str] = []

        def urlopen(request, timeout=None):
            requested.append(request.full_url)
            return _Response()

        async def sender(chat_id, ad):
            pass

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        adsun_service.bind(sender, _scheduler)
        try:
            # No in-app reward ad, so the card asks the bot.
            assert _state(entry_client) == {"ok": True, "enabled": False}
            response = entry_client.post("/api/adsun/request",
                                         headers=_auth())
        finally:
            adsun_service.unbind()
        assert response.get_json()["ok"] is True
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(requested[0]).query
        )
        assert query["blockid"] == [PROD_BOT_BLOCK]
        assert entry_client.get(_callback(PROD_BOT_BLOCK)).status_code == 200
        assert _units() == AMOUNT_UNITS


# ── Interstitial placements: each one on its own ────────────────────

WITHDRAWAL_VAR = "ADSUN_WITHDRAWAL_INTERSTITIAL_BLOCK_ID"
WITHDRAWAL_BLOCK = "int-51000"


def _placement(client, name: str = "withdrawal_click") -> dict:
    response = client.get(f"/api/adsun/interstitial/{name}", headers=_auth())
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()


@pytest.fixture
def placements(entry_client, monkeypatch):
    """Bot Reward block, entry ad and «السحب» ad, each configured."""
    monkeypatch.setenv(WITHDRAWAL_VAR, WITHDRAWAL_BLOCK)
    return entry_client


class TestInterstitialPlacements:

    def test_each_placement_offers_its_own_block(self, placements):
        assert _placement(placements) == {
            "ok": True, "enabled": True, "blockId": WITHDRAWAL_BLOCK,
        }
        assert _entry(placements)["blockId"] == INTERSTITIAL_BLOCK
        assert _placement(placements, "miniapp_entry") == _entry(placements)

    def test_one_block_may_serve_both(self, placements, monkeypatch):
        monkeypatch.setenv(WITHDRAWAL_VAR, INTERSTITIAL_BLOCK)
        assert _placement(placements)["blockId"] == INTERSTITIAL_BLOCK
        assert _entry(placements)["blockId"] == INTERSTITIAL_BLOCK

    @pytest.mark.parametrize("value", [None, "", "51000", "int-", "int-5x"])
    def test_switching_withdrawal_off_leaves_the_entry_ad(
        self, placements, monkeypatch, value
    ):
        if value is None:
            monkeypatch.delenv(WITHDRAWAL_VAR)
        else:
            monkeypatch.setenv(WITHDRAWAL_VAR, value)
        assert _placement(placements) == {"ok": True, "enabled": False}
        assert _entry(placements)["enabled"] is True

    def test_switching_the_entry_ad_off_leaves_withdrawal(
        self, placements, monkeypatch
    ):
        monkeypatch.delenv("ADSUN_INTERSTITIAL_BLOCK_ID")
        assert _entry(placements) == {"ok": True, "enabled": False}
        assert _placement(placements)["enabled"] is True
        # the sandboxed SDK document is still served for it
        assert placements.get("/api/adsun/frame").status_code == 200

    def test_the_admin_ads_switch_stops_every_placement(
        self, placements, monkeypatch
    ):
        monkeypatch.setattr(config, "ADMINS", [ADMIN])
        ps.set_setting(ps.ADSUN_REWARD_ENABLED, 0, admin_user_id=ADMIN)
        assert _placement(placements)["enabled"] is True
        ps.set_setting(ps.ADSUN_ADS_ENABLED, 0, admin_user_id=ADMIN)
        assert _placement(placements) == {"ok": True, "enabled": False}
        assert _entry(placements) == {"ok": True, "enabled": False}
        assert placements.get("/api/adsun/frame").status_code == 404

    def test_requires_verified_init_data(self, placements):
        for headers in ({}, {INIT_DATA_HEADER: "forged"}):
            response = placements.get(
                "/api/adsun/interstitial/withdrawal_click", headers=headers
            )
            assert response.status_code == 401
            assert response.get_json()["error"] == "unauthenticated"

    def test_an_unknown_placement_is_not_an_ad(self, placements):
        response = placements.get(
            "/api/adsun/interstitial/deposit_click", headers=_auth()
        )
        assert response.status_code == 404
        assert response.get_json()["error"] == "unknown_placement"

    def test_reading_it_moves_no_money(self, placements):
        wallet.ensure_wallet(USER_A)
        wallet.credit_units(USER_A, 700_000_000)
        before = (_units(), _ledger(), _events())
        for _ in range(3):
            _placement(placements)
        assert (_units(), _ledger(), _events()) == before
        assert _rows("SELECT * FROM withdrawal_requests") == []

    def test_its_view_is_never_credited(self, placements):
        for block in ("51000", WITHDRAWAL_BLOCK):
            response = placements.get(_callback(block))
            assert response.status_code == 400
            assert response.get_json()["error"] == "invalid_block"
        assert _events() == [] and _ledger() == [] and _units() == 0

    def test_its_number_cannot_be_a_reward_block(
        self, placements, monkeypatch
    ):
        """As with the entry ad: the Reward URL never pays an
        interstitial, even if its number is put in a reward setting."""
        monkeypatch.setenv(WITHDRAWAL_VAR, f"int-{PROD_BOT_BLOCK}")
        assert adsun_service.reward_block_ids() == ()
        assert placements.get(_callback(PROD_BOT_BLOCK)).status_code == 503
        assert _events() == [] and _ledger() == [] and _units() == 0

    def test_the_rewarded_path_is_unchanged_beside_it(self, placements):
        assert adsun_service.reward_block_ids() == (PROD_BOT_BLOCK,)
        assert _state(placements) == {"ok": True, "enabled": False}
        assert placements.get(_callback(PROD_BOT_BLOCK)).status_code == 200
        assert _units() == AMOUNT_UNITS


# ── Secrets stay out of the request log ─────────────────────────────


def test_werkzeug_request_log_redacts_credentials(env, caplog):
    """serve_miniapp.py logs request lines: the query must be masked."""
    server = make_server("127.0.0.1", 0, serve_miniapp.app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    init_data = _make_init_data(user_id=USER_A)
    try:
        with caplog.at_level(logging.INFO, logger="werkzeug"):
            base = f"http://127.0.0.1:{server.server_port}"
            urllib.request.urlopen(base + _callback(MINI_BLOCK), timeout=10)
            # Flask accepts an encoded parameter name; Werkzeug logs
            # the decoded path, so the mask must still apply.
            encoded = _callback(MINI_BLOCK, user_id=USER_B, key=None)
            urllib.request.urlopen(
                f"{base}{encoded}&%6Bey={SECRET}", timeout=10
            )
            urllib.request.urlopen(
                base + "/api/adsun/miniapp?initData="
                + urllib.parse.quote(init_data), timeout=10,
            )
    finally:
        server.shutdown()
        thread.join(timeout=10)
    lines = [r.getMessage() for r in caplog.records if r.name == "werkzeug"]
    text = "\n".join(lines)
    assert "/api/adsun/reward?userid=" in text  # still a useful log
    assert "key=[redacted]" in text and "initData=[redacted]" in text
    assert SECRET not in text
    assert urllib.parse.parse_qs(init_data)["hash"][0] not in text
