"""
Adsun Reward URL hardening
==========================

Bad-secret throttling, secret rotation, duplicate rewards, the optional
daily cap, and secrets staying out of the logs.

Run:
    python -m pytest test_adsun_security.py -q
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import telegram
from telegram.ext import ApplicationBuilder

import adsun_rate_limit
import adsun_service
import bot
import db
from test_adsun_miniapp import (  # noqa: F401  (client, env are fixtures)
    AMOUNT_UNITS,
    BOT_BLOCK,
    MINI_BLOCK,
    SECRET,
    USER_A,
    USER_B,
    _auth,
    _callback,
    _events,
    _ledger,
    _state,
    _units,
    client,
    env,
)

OLD_SECRET = "previous-reward-secret-test-value"
LIMIT = adsun_rate_limit.MAX_FAILURES_PER_WINDOW


def _guess(client):
    return client.get(_callback(MINI_BLOCK, key="guess"))


# ── Calls with a bad secret ─────────────────────────────────────────


class TestBadSecretThrottle:

    def test_throttled_after_the_limit(self, client):
        for _ in range(LIMIT):
            assert _guess(client).status_code == 403
        response = _guess(client)
        assert response.status_code == 429
        assert response.get_json()["error"] == "rate_limited"
        assert int(response.headers["Retry-After"]) >= 1
        assert response.headers["Cache-Control"] == "no-store"
        # A missing secret counts the same way.
        missing = client.get(_callback(MINI_BLOCK, key=None))
        assert missing.status_code == 429
        assert _units() == 0 and _events() == [] and _ledger() == []

    def test_a_valid_callback_is_never_blocked(self, client):
        for _ in range(LIMIT * 3):
            _guess(client)
        response = client.get(_callback(MINI_BLOCK))
        assert response.status_code == 200
        assert _units() == AMOUNT_UNITS

    def test_errors_with_a_valid_secret_are_not_counted(self, client):
        for _ in range(LIMIT * 2):
            assert client.get(_callback("99999")).status_code == 400
        assert _guess(client).status_code == 403

    def test_the_window_resets(self, client, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(adsun_rate_limit, "_now", lambda: clock[0])
        for _ in range(LIMIT + 1):
            _guess(client)
        clock[0] += adsun_rate_limit.WINDOW_SECONDS - 1
        assert _guess(client).status_code == 429
        clock[0] += 1
        assert _guess(client).status_code == 403

    def test_one_warning_per_window_and_no_flood(self, client, caplog):
        with caplog.at_level(logging.INFO):
            for _ in range(LIMIT + 30):
                _guess(client)
        warnings = [r for r in caplog.records if r.name == "adsun_rate_limit"]
        assert len(warnings) == 1
        rejected = [
            r for r in caplog.records
            if "Adsun reward rejected" in r.getMessage()
        ]
        assert len(rejected) == LIMIT


# ── Rotating ADSUN_REWARD_SECRET ────────────────────────────────────


class TestSecretRotation:

    @pytest.fixture(autouse=True)
    def rotating(self, env, monkeypatch):
        monkeypatch.setenv("ADSUN_REWARD_SECRET_PREVIOUS", OLD_SECRET)

    def test_current_and_previous_are_accepted(self, client, caplog):
        now = int(time.time())
        with caplog.at_level(logging.INFO, logger="adsun_service"):
            current = client.get(_callback(MINI_BLOCK, ts=now))
            assert current.status_code == 200
            assert "previous secret" not in caplog.text
            old = client.get(
                _callback(MINI_BLOCK, ts=now - 60, key=OLD_SECRET)
            )
            assert old.status_code == 200
        assert "used the previous secret" in caplog.text
        assert SECRET not in caplog.text and OLD_SECRET not in caplog.text
        assert _units() == 2 * AMOUNT_UNITS

    def test_removing_the_previous_secret_closes_it(
        self, client, monkeypatch
    ):
        monkeypatch.delenv("ADSUN_REWARD_SECRET_PREVIOUS")
        response = client.get(_callback(MINI_BLOCK, key=OLD_SECRET))
        assert response.status_code == 403
        assert _units() == 0

    def test_one_event_under_both_secrets_is_credited_once(self, client):
        now = int(time.time())
        assert client.get(_callback(MINI_BLOCK, ts=now)).status_code == 200
        replay = client.get(_callback(MINI_BLOCK, ts=now, key=OLD_SECRET))
        assert replay.get_json()["duplicate"] is True
        assert _units() == AMOUNT_UNITS and len(_ledger()) == 1

    def test_other_values_are_still_rejected(self, client):
        for key in ("guess", "", SECRET + OLD_SECRET):
            response = client.get(_callback(MINI_BLOCK, key=key))
            assert response.status_code == 403
        assert _units() == 0

    def test_the_previous_secret_alone_enables_nothing(
        self, client, monkeypatch
    ):
        monkeypatch.delenv("ADSUN_REWARD_SECRET")
        response = client.get(_callback(MINI_BLOCK, key=OLD_SECRET))
        assert response.status_code == 503
        assert _units() == 0


# ── One event, one reward ───────────────────────────────────────────


def test_other_spellings_of_an_event_are_duplicates(client):
    now = int(time.time())
    assert client.get(_callback(MINI_BLOCK, ts=now)).status_code == 200
    variants = (
        {"user": USER_A, "blockId": MINI_BLOCK, "ts": now},
        {"userid": f"00{USER_A}", "block": MINI_BLOCK,
         "timestamp": f"0{now}"},
    )
    for params in variants:
        response = client.get(
            "/api/adsun/reward?"
            + urllib.parse.urlencode({**params, "secret": SECRET})
        )
        assert response.get_json()["duplicate"] is True
    assert _units() == AMOUNT_UNITS and len(_events()) == 1


@pytest.mark.parametrize("field, value, code", [
    ("userid", "²", "invalid_user"),
    ("userid", "9" * 19, "invalid_user"),
    ("timestamp", "²", "invalid_timestamp"),
    ("timestamp", "9" * 5000, "invalid_timestamp"),
])
def test_unusable_numbers_are_refused_not_a_server_error(
    client, field, value, code
):
    params = {
        "userid": str(USER_A),
        "block": MINI_BLOCK,
        "timestamp": str(int(time.time())),
        "key": SECRET,
        field: value,
    }
    response = client.get(
        "/api/adsun/reward?" + urllib.parse.urlencode(params)
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == code
    assert _units() == 0 and _events() == []


# ── Optional daily cap ──────────────────────────────────────────────


class TestDailyCap:

    @pytest.fixture
    def cap(self, env, monkeypatch):
        monkeypatch.setenv("ADSUN_REWARD_DAILY_CAP", "2")

    def test_there_is_no_cap_by_default(self, client):
        now = int(time.time())
        for i in range(12):
            response = client.get(_callback(MINI_BLOCK, ts=now - i))
            assert response.status_code == 200
        assert _units() == 12 * AMOUNT_UNITS
        assert "capReached" not in _state(client)

    def test_rewards_over_the_cap_write_nothing(self, client, cap):
        now = int(time.time())
        # One cap across both blocks.
        for i, block in enumerate((MINI_BLOCK, BOT_BLOCK)):
            assert client.get(_callback(block, ts=now - i)).status_code == 200
        refused = client.get(_callback(MINI_BLOCK, ts=now - 10))
        # 200, as Adsun asks: handled, deliberately not credited.
        assert refused.status_code == 200
        assert refused.get_json()["capped"] is True
        assert _units() == 2 * AMOUNT_UNITS
        assert len(_events()) == 2 and len(_ledger()) == 2
        # A replay of a credited event is still a duplicate, not capped.
        replay = client.get(_callback(MINI_BLOCK, ts=now))
        assert replay.get_json()["duplicate"] is True
        # The cap is per user.
        db.register_user(USER_B, "bob", "Bob")
        other = client.get(_callback(MINI_BLOCK, user_id=USER_B))
        assert other.status_code == 200

    def test_the_cap_is_a_rolling_24_hours(self, client, cap):
        now = int(time.time())
        for i in range(3):
            client.get(_callback(MINI_BLOCK, ts=now - i))
        assert _units() == 2 * AMOUNT_UNITS
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE adsun_reward_events "
                "SET created_at = datetime('now', '-25 hours')"
            )
        later = client.get(_callback(MINI_BLOCK, ts=now - 10))
        assert later.get_json()["ok"] is True
        assert "capped" not in later.get_json()
        assert _units() == 3 * AMOUNT_UNITS

    def test_concurrent_callbacks_cannot_exceed_the_cap(
        self, env, monkeypatch
    ):
        monkeypatch.setenv("ADSUN_REWARD_DAILY_CAP", "3")
        now = int(time.time())
        events = [
            adsun_service.RewardEvent(
                user_id=USER_A,
                block_id=MINI_BLOCK,
                reward_timestamp=now - i,
                event_key=f"adsun:{MINI_BLOCK}:{USER_A}:{now - i}",
            )
            for i in range(12)
        ]
        start = threading.Barrier(len(events))
        outcomes: list[str] = []

        def grant(event):
            start.wait(timeout=10)
            outcomes.append(adsun_service.grant_reward(event))

        threads = [threading.Thread(target=grant, args=(e,)) for e in events]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert sorted(outcomes) == ["capped"] * 9 + ["credited"] * 3
        assert _units() == 3 * AMOUNT_UNITS and len(_ledger()) == 3

    @pytest.mark.parametrize("value", ["0", "-1", "ten", "2.5"])
    def test_an_invalid_value_never_blocks(
        self, client, monkeypatch, caplog, value
    ):
        monkeypatch.setenv("ADSUN_REWARD_DAILY_CAP", value)
        now = int(time.time())
        with caplog.at_level(logging.ERROR, logger="adsun_service"):
            for i in range(3):
                response = client.get(_callback(MINI_BLOCK, ts=now - i))
                assert response.status_code == 200
        assert "ADSUN_REWARD_DAILY_CAP" in caplog.text

    def test_no_ad_is_offered_once_the_cap_is_reached(
        self, client, cap, monkeypatch
    ):
        now = int(time.time())
        assert "capReached" not in _state(client)
        for i in range(2):
            client.get(_callback(MINI_BLOCK, ts=now - i))
        assert _state(client)["capReached"] is True

        def no_fetch(*args, **kwargs):
            raise AssertionError("an unrewardable ad was requested")

        monkeypatch.setattr(urllib.request, "urlopen", no_fetch)
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 429
        assert response.get_json()["error"] == "daily_cap"


# ── Secrets stay out of the logs ────────────────────────────────────


@pytest.fixture
def waitress_url(env):
    """bot.py's production server (Waitress) on a free local port."""
    server = bot.create_mini_app_server(host="127.0.0.1", port=0)

    def serve():
        try:
            server.run()
        except OSError:
            pass  # close() interrupts select()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.effective_port}"
    server.close()
    thread.join(timeout=5)


def _status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_production_server_logs_carry_no_secret(
    waitress_url, monkeypatch, caplog
):
    monkeypatch.setenv("ADSUN_REWARD_SECRET_PREVIOUS", OLD_SECRET)
    monkeypatch.setenv("ADSUN_REWARD_DAILY_CAP", "2")
    now = int(time.time())

    def url(**kwargs) -> str:
        return waitress_url + _callback(MINI_BLOCK, **kwargs)

    with caplog.at_level(logging.DEBUG):
        assert _status(url(ts=now)) == 200
        assert _status(url(ts=now - 1, key=OLD_SECRET)) == 200
        assert _status(url(ts=now - 2)) == 200  # capped
        monkeypatch.delenv("ADSUN_REWARD_DAILY_CAP")

        def explode(event):
            raise RuntimeError("database unavailable")

        monkeypatch.setattr(adsun_service, "grant_reward", explode)
        assert _status(url(ts=now - 3)) == 500
        codes = [_status(url(key="guess")) for _ in range(LIMIT + 1)]
    assert codes[-1] == 429
    assert "Adsun reward credit failed" in caplog.text  # captured
    assert SECRET not in caplog.text and OLD_SECRET not in caplog.text
    assert "key=" not in caplog.text


BOT_TOKEN = "123456:test-token-for-the-log-check"


class _FakeBotApi(BaseHTTPRequestHandler):

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.paths.append(self.path)
        if self.server.status == 200:
            payload = {"ok": True, "result": {
                "id": 1, "is_bot": True, "first_name": "t",
                "username": "t_bot",
            }}
        else:
            payload = {"ok": False, "error_code": self.server.status,
                       "description": "Unauthorized"}
        body = json.dumps(payload).encode()
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def bot_api():
    """A local stand-in for api.telegram.org."""
    server = HTTPServer(("127.0.0.1", 0), _FakeBotApi)
    server.status, server.paths = 200, []
    server.base_url = f"http://127.0.0.1:{server.server_port}/bot"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=10)


def test_the_bot_token_never_reaches_the_log(bot_api, caplog):
    """bot.py logs at INFO, and Bot API URLs contain the token."""

    async def call():
        async with telegram.Bot(BOT_TOKEN, base_url=bot_api.base_url) as tg:
            await tg.get_me()

    with caplog.at_level(logging.INFO):
        asyncio.run(call())
    assert any(BOT_TOKEN in path for path in bot_api.paths)  # it was sent
    assert BOT_TOKEN not in caplog.text


def test_a_rejected_token_is_not_logged(bot_api, caplog):
    """PTB names the token in the InvalidToken it raises at startup."""
    bot_api.status = 401
    application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .base_url(bot_api.base_url)
        .build()
    )
    # On its own thread, as in production: it owns an event loop.
    thread = threading.Thread(
        target=bot._run_telegram_bot,
        args=(application, threading.Event()),
        daemon=True,
    )
    with caplog.at_level(logging.DEBUG):
        thread.start()
        thread.join(timeout=30)
    assert not thread.is_alive()
    assert "rejected the bot token" in caplog.text
    assert BOT_TOKEN not in caplog.text
