"""
Adsun Integration Tests
=======================

Covered (the operator's twelve requirements):

 1. the Adsun card is mounted in the Tasks section   → UI test file
 2. a successful ad request fetches + delivers       → TestAdRequest
 3. HTTP 204 (no ad) is surfaced, nothing sent       → TestAdRequest
 4. an Adsun connection failure fails soft           → TestAdRequest
 5. a Telegram send failure fails soft               → TestAdRequest
 6. a valid callback credits exactly once            → TestRewardCallback
 7. a replayed callback adds nothing                 → TestRewardCallback
 8. a wrong secret is refused                        → TestRewardCallback
 9. wrong user / block data is refused               → TestRewardCallback
10. failed verification never moves a balance        → TestRewardCallback
11. existing tasks/deposits/withdrawals stay intact  → full suite run
12. dedup survives a bot/module restart              → TestRestartDedup

Plus the standing guards: identity comes only from initData, the
cooldown defuses request spam, and no Adsun secret ever appears in
any response.

Run:
    python -m pytest test_adsun.py -q
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import importlib
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
import urllib.error

import pytest

import adsun_service
import db
import ledger
import serve_miniapp
import wallet

from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data

# ── Constants (test-only values — never production secrets) ─────────

INIT_DATA_HEADER = "X-Telegram-Init-Data"
USER_A = 4401
ADSUN_BLOCK = "50001"
ADSUN_TOKEN = "pub-token-test-value"
ADSUN_SECRET = "reward-secret-test-value"
ADSUN_AMOUNT = "0.05"
AMOUNT_UNITS = 5_000_000  #0.05 USDT at100_000_000 units/USDT

AD_PAYLOAD = {
    "text_html": "<b>Velo</b> — follow us\nAd. 18+",
    "click_url": "https://short.example/AwJ8ughbhDH",
    "button_name": "Follow us!",
    "image_url": "https://cdn.example/ad.jpg",
    "button_reward_name": "Claim reward!",
    "reward_url": "https://short.example/DvvpNWxAtaG",
}


# ── Fixtures ────────────────────────────────────────────────────────


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated DB + Adsun configuration + verified bot token."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    monkeypatch.setenv("ADSUN_API_TOKEN", ADSUN_TOKEN)
    monkeypatch.setenv("ADSUN_BOT_BLOCK_ID", ADSUN_BLOCK)
    monkeypatch.setenv("ADSUN_REWARD_SECRET", ADSUN_SECRET)
    monkeypatch.setenv("ADSUN_REWARD_AMOUNT", ADSUN_AMOUNT)
    db_path = str(tmp_path / "adsun.db")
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


def _auth(user_id: int = USER_A) -> dict:
    return {INIT_DATA_HEADER: _make_init_data(user_id=user_id)}


# ── Adsun HTTP fake ─────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, status: int, payload=None):
        self.status = status
        self._body = (
            b"" if payload is None
            else json.dumps(payload).encode("utf-8")
        )

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status


def _mock_adsun(monkeypatch, status: int = 200, payload=None, fail=None):
    """Replace urllib so /advbot answers deterministically.

    Returns the capture dict holding the OUTBOUND request URL (the
    one place the publisher token legitimately travels).
    """
    captured: dict = {}

    def urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        if fail is not None:
            raise fail
        return _FakeResponse(status, payload)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return captured


# ── Bot sender fake (bound exactly like bot.py binds it) ────────────


def _eager_scheduler(coroutine):
    future: concurrent.futures.Future = concurrent.futures.Future()
    try:
        asyncio.run(coroutine)
    except BaseException as exc:  # noqa: BLE001 — surfaced as send failure
        future.set_exception(exc)
    else:
        future.set_result(None)
    return future


class _Sender:
    """Async sender recording every delivery (or raising on demand)."""

    def __init__(self, fail: bool = False):
        self.calls: list[tuple[int, object]] = []
        self.fail = fail

    async def __call__(self, chat_id, ad):
        if self.fail:
            raise RuntimeError("telegram is down")
        self.calls.append((chat_id, ad))


@pytest.fixture
def sender():
    fake = _Sender()
    adsun_service.bind(fake, _eager_scheduler)
    yield fake
    adsun_service.unbind()


# ── State readers ───────────────────────────────────────────────────


def _wallet_units(user_id: int = USER_A) -> int:
    return wallet.wallet_units(user_id).available_units


def _event_rows() -> list:
    with db.get_connection() as conn:
        return conn.execute(
            "SELECT * FROM adsun_reward_events ORDER BY id"
        ).fetchall()


def _adsun_ledger_rows() -> list:
    with db.get_connection() as conn:
        return conn.execute(
            "SELECT * FROM ledger WHERE reference_id LIKE 'adsun:%'"
        ).fetchall()


def _reward_query(**overrides) -> str:
    params = {
        "key": ADSUN_SECRET,
        "userid": str(USER_A),
        "block": ADSUN_BLOCK,
        "timestamp": str(int(time.time())),
    }
    # ``omit=("key",)`` drops a param entirely (absent ≠ empty);
    # every other override replaces the default value.
    omit = overrides.pop("omit", ())
    params.update(overrides)
    for name in omit:
        params.pop(name, None)
    return "/api/adsun/reward?" + urllib.parse.urlencode(params)


# ════════════════════════════════════════════════════════════════════
# A. Ad request — success /204 / network / send failures
# ════════════════════════════════════════════════════════════════════


class TestAdRequest:

    def test_success_fetches_and_sends_ad(
        self, client, env, monkeypatch, sender  # noqa: F811
    ):
        captured = _mock_adsun(monkeypatch, 200, AD_PAYLOAD)
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert "تم إرسال الإعلان" in data["message"]

        # outbound Adsun call: verified identity only + config
        url = captured["url"]
        assert f"tgid={USER_A}" in url
        assert f"blockid={ADSUN_BLOCK}" in url
        assert urllib.parse.quote(ADSUN_TOKEN) in url
        assert "language=ar" in url

        # delivered to the AUTHENTICATED user's private chat with the
        # original Adsun payload + both original URL buttons
        assert len(sender.calls) == 1
        chat_id, ad = sender.calls[0]
        assert chat_id == USER_A
        assert ad.text_html == AD_PAYLOAD["text_html"]
        assert ad.image_url == AD_PAYLOAD["image_url"]
        assert ad.buttons == (
            (AD_PAYLOAD["button_name"], AD_PAYLOAD["click_url"]),
            (AD_PAYLOAD["button_reward_name"], AD_PAYLOAD["reward_url"]),
        )

    def test_no_ad_http_204(
        self, client, env, monkeypatch, sender  # noqa: F811
    ):
        _mock_adsun(monkeypatch, 204, None)
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is False
        assert data["error"] == "no_ad"
        assert "الإعلان غير متاح" in data["message"]
        # nothing sent, nothing credited, cooldown NOT consumed
        assert sender.calls == []
        assert _wallet_units() == 0
        assert adsun_service.request_allowed(USER_A) is True

    def test_adsun_connection_failure(
        self, client, env, monkeypatch, sender  # noqa: F811
    ):
        _mock_adsun(
            monkeypatch,
            fail=urllib.error.URLError("name or service not known"),
        )
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 503
        data = response.get_json()
        assert data["ok"] is False
        assert data["error"] == "adsun_unavailable"
        assert "خطأ في الخدمة" in data["message"]
        # the service failure never leaks the endpoint or the token
        assert ADSUN_TOKEN not in response.get_data(as_text=True)
        assert "adsun.io" not in response.get_data(as_text=True)
        assert sender.calls == []

    def test_telegram_send_failure(
        self, client, env, monkeypatch  # noqa: F811
    ):
        _mock_adsun(monkeypatch, 200, AD_PAYLOAD)
        failing = _Sender(fail=True)
        adsun_service.bind(failing, _eager_scheduler)
        try:
            response = client.post("/api/adsun/request", headers=_auth())
        finally:
            adsun_service.unbind()
        assert response.status_code == 502
        data = response.get_json()
        assert data["ok"] is False
        assert data["error"] == "send_failed"
        assert "محادثة البوت" in data["message"]
        # a failed delivery consumed the cooldown (no send-spam) and
        # credited nothing
        assert adsun_service.request_allowed(USER_A) is False
        assert _wallet_units() == 0

    def test_identity_comes_from_initdata_only(
        self, client, env, monkeypatch, sender  # noqa: F811
    ):
        """A body-supplied Telegram id can never redirect the ad."""
        captured = _mock_adsun(monkeypatch, 200, AD_PAYLOAD)
        response = client.post(
            "/api/adsun/request",
            headers=_auth(),
            json={"user_id": 999_999_999, "tgid": 999_999_999},
        )
        assert response.status_code == 200
        assert f"tgid={USER_A}" in captured["url"]
        assert "999999999" not in captured["url"]
        assert sender.calls[0][0] == USER_A

    def test_cooldown_defuses_request_spam(
        self, client, env, monkeypatch, sender  # noqa: F811
    ):
        _mock_adsun(monkeypatch, 200, AD_PAYLOAD)
        first = client.post("/api/adsun/request", headers=_auth())
        assert first.status_code == 200
        second = client.post("/api/adsun/request", headers=_auth())
        assert second.status_code == 429
        assert second.get_json()["error"] == "cooldown"
        assert len(sender.calls) == 1
        # after the window the request is allowed again
        real_now = adsun_service._now
        monkeypatch.setattr(
            adsun_service,
            "_now",
            lambda: real_now() + adsun_service.REQUEST_COOLDOWN_SECONDS + 1,
        )
        third = client.post("/api/adsun/request", headers=_auth())
        assert third.status_code == 200
        assert len(sender.calls) == 2

    def test_unauthenticated_request_rejected(
        self, client, env, monkeypatch, sender  # noqa: F811
    ):
        captured = _mock_adsun(monkeypatch, 200, AD_PAYLOAD)
        response = client.post("/api/adsun/request")
        assert response.status_code == 401
        assert "url" not in captured  # Adsun was never called
        assert sender.calls == []

    def test_missing_configuration_fails_soft(
        self, client, env, monkeypatch, sender  # noqa: F811
    ):
        monkeypatch.delenv("ADSUN_API_TOKEN", raising=False)
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 503
        data = response.get_json()
        assert data["ok"] is False
        assert data["error"] == "not_configured"
        assert sender.calls == []


# ════════════════════════════════════════════════════════════════════
# B. Reward callback — verify, credit once, refuse forgeries
# ════════════════════════════════════════════════════════════════════


class TestRewardCallback:

    def test_valid_callback_credits_once(self, client, env):  # noqa: F811
        response = client.get(_reward_query())
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data.get("duplicate") is not True

        assert _wallet_units() == AMOUNT_UNITS
        events = _event_rows()
        assert len(events) == 1
        assert events[0]["user_id"] == USER_A
        assert events[0]["block_id"] == ADSUN_BLOCK
        assert events[0]["amount_units"] == AMOUNT_UNITS
        rows = _adsun_ledger_rows()
        assert len(rows) == 1
        assert rows[0]["entry_type"] == "credit"
        assert rows[0]["amount_units"] == AMOUNT_UNITS
        assert rows[0]["reference_type"] == "task"
        assert rows[0]["reference_id"] == events[0]["event_key"]

    def test_replayed_callback_adds_nothing(self, client, env):  # noqa: F811
        first = client.get(_reward_query())
        assert first.get_json()["ok"] is True
        balance_after_first = _wallet_units()

        replay = client.get(_reward_query())  # identical event
        assert replay.status_code == 200
        assert replay.get_json()["duplicate"] is True
        assert _wallet_units() == balance_after_first
        assert len(_event_rows()) == 1
        assert len(_adsun_ledger_rows()) == 1

    def test_wrong_secret_rejected(self, client, env):  # noqa: F811
        response = client.get(_reward_query(key="not-the-secret"))
        assert response.status_code == 403
        assert response.get_json()["error"] == "invalid_secret"
        assert _wallet_units() == 0
        assert _event_rows() == []
        # the presented secret is never echoed back
        body = response.get_data(as_text=True)
        assert "not-the-secret" not in body
        assert ADSUN_SECRET not in body

    def test_wrong_user_shape_rejected(self, client, env):  # noqa: F811
        response = client.get(_reward_query(userid="not-a-number"))
        assert response.status_code == 400
        assert response.get_json()["error"] == "invalid_user"
        assert _wallet_units() == 0

    def test_wrong_block_rejected(self, client, env):  # noqa: F811
        response = client.get(_reward_query(block="99999"))
        assert response.status_code == 400
        assert response.get_json()["error"] == "invalid_block"
        assert _wallet_units() == 0
        assert _event_rows() == []

    def test_stale_or_future_timestamp_rejected(self, client, env):  # noqa: F811
        future = str(int(time.time()) + 86_400)
        stale = str(int(time.time()) - 60 * 24 * 3600)
        for ts in (future, stale):
            response = client.get(_reward_query(timestamp=ts))
            assert response.status_code == 400
            assert response.get_json()["error"] == "invalid_timestamp"
        assert _wallet_units() == 0
        assert _event_rows() == []

    def test_failed_verification_keeps_balance_untouched(
        self, client, env  # noqa: F811
    ):
        """Every rejection path — zero balance/ledger/event writes."""
        before = _wallet_units()
        rejections = [
            _reward_query(key="bad"),
            _reward_query(block="00000"),
            _reward_query(userid="42.5"),
            _reward_query(timestamp="soon"),
        ]
        for url in rejections:
            response = client.get(url)
            assert response.status_code >= 400
            assert response.get_json()["ok"] is False
        assert _wallet_units() == before
        assert _event_rows() == []
        assert _adsun_ledger_rows() == []

    def test_missing_configuration_refuses_credit(
        self, client, env, monkeypatch  # noqa: F811
    ):
        monkeypatch.delenv("ADSUN_REWARD_SECRET", raising=False)
        response = client.get(_reward_query())
        assert response.status_code == 503
        assert response.get_json()["error"] == "not_configured"
        assert _wallet_units() == 0

    def test_callback_auto_registers_missing_user(
        self, client, env  # noqa: F811
    ):
        """A verified event for a user with no row is still credited."""
        stranger = 424_242
        assert db.get_user(stranger) is None
        response = client.get(_reward_query(userid=str(stranger)))
        assert response.status_code == 200
        assert response.get_json()["ok"] is True
        assert db.get_user(stranger) is not None
        assert _wallet_units(stranger) == AMOUNT_UNITS
        assert _wallet_units(USER_A) == 0


# ════════════════════════════════════════════════════════════════════
# D. Security review fixes — callback secret handling (req1 / req2)
# ════════════════════════════════════════════════════════════════════


class TestCallbackSecretHandling:

    def test_non_ascii_key_is_403_not_500(self, client, env):  # noqa: F811
        """A forged non-ASCII key must be a clean rejection.

        hmac.compare_digest(str, str) raises TypeError on non-ASCII
        — the comparison now runs on UTF-8 bytes, so the answer is
       403 with ZERO financial effect, never a500.
        """
        response = client.get(_reward_query(key="clé-سر-\U0001f510"))
        assert response.status_code == 403
        assert response.get_json()["error"] == "invalid_secret"
        assert _wallet_units() == 0
        assert _event_rows() == []
        assert _adsun_ledger_rows() == []

    def test_missing_secret_param_rejected(self, client, env):  # noqa: F811
        response = client.get(_reward_query(omit=("key",)))
        assert response.status_code == 403
        assert response.get_json()["error"] == "invalid_secret"
        assert _wallet_units() == 0

    def test_secret_alias_param_accepted(self, client, env):  # noqa: F811
        """``secret`` works as the alias when ``key`` is absent."""
        response = client.get(
            _reward_query(omit=("key",), secret=ADSUN_SECRET)
        )
        assert response.status_code == 200
        assert response.get_json()["ok"] is True
        assert _wallet_units() == AMOUNT_UNITS
        assert len(_event_rows()) == 1

    def test_key_wins_over_alias_when_both_present(
        self, client, env  # noqa: F811
    ):
        """Documented name decides ALONE: correct key + wrong alias
        still credits (priority = key, no ambiguity)."""
        response = client.get(
            _reward_query(key=ADSUN_SECRET, secret="wrong-alias")
        )
        assert response.status_code == 200
        assert _wallet_units() == AMOUNT_UNITS

    def test_wrong_key_never_falls_back_to_alias(
        self, client, env  # noqa: F811
    ):
        """A WRONG higher-priority param is a rejection even when the
        alias is correct — no silent fallback, no smuggling."""
        response = client.get(
            _reward_query(key="wrong-key", secret=ADSUN_SECRET)
        )
        assert response.status_code == 403
        assert _wallet_units() == 0
        assert _event_rows() == []

    def test_empty_key_rejected_even_with_valid_alias(
        self, client, env  # noqa: F811
    ):
        """An EMPTY value is never accepted and never skipped in
        favour of the alias."""
        response = client.get(_reward_query(key="", secret=ADSUN_SECRET))
        assert response.status_code == 403
        assert _wallet_units() == 0

    def test_empty_alias_rejected(self, client, env):  # noqa: F811
        response = client.get(_reward_query(omit=("key",), secret=""))
        assert response.status_code == 403
        assert _wallet_units() == 0


# ════════════════════════════════════════════════════════════════════
# E. Security review fixes — grant error semantics (req3 / req5)
# ════════════════════════════════════════════════════════════════════


class TestGrantFailureSemantics:

    def test_non_duplicate_integrity_error_is_not_duplicate(
        self, client, env, monkeypatch  # noqa: F811
    ):
        """A constraint failure that is NOT the event_key clash must
        surface as an error (500) after a FULL rollback — never a
        fake "duplicate" that would silently swallow the reward."""

        def boom(user_id, amount_units, *, connection=None):
            raise sqlite3.IntegrityError(
                "UNIQUE constraint failed: ledger.idempotency_key"
            )

        monkeypatch.setattr(adsun_service.wallet, "credit_units", boom)
        response = client.get(_reward_query())
        assert response.status_code == 500
        data = response.get_json()
        assert data["ok"] is False
        assert data["error"] == "credit_failed"
        assert data.get("duplicate") is not True
        # FULL rollback on ONE connection: the event row inserted
        # before the failure, the wallet write and the ledger entry
        # are all gone — zero financial effect (req5 evidence).
        assert _event_rows() == []
        assert _adsun_ledger_rows() == []
        assert _wallet_units() == 0

    def test_event_key_clash_still_returns_duplicate(
        self, client, env  # noqa: F811
    ):
        """The ONLY path allowed to answer "duplicate": a proven
        event_key replay — no credit the2nd time."""
        first = client.get(_reward_query())
        assert first.get_json()["ok"] is True
        replay = client.get(_reward_query())
        assert replay.status_code == 200
        assert replay.get_json()["duplicate"] is True
        assert _wallet_units() == AMOUNT_UNITS
        assert len(_event_rows()) == 1
        assert len(_adsun_ledger_rows()) == 1

    def test_wallet_failure_rolls_back_everything(
        self, client, env, monkeypatch  # noqa: F811
    ):
        """A wallet failure (not a constraint clash) is a real error:
        the event row, the credit and the ledger entry all roll back."""

        def boom(user_id, amount_units, *, connection=None):
            raise wallet.WalletError("simulated wallet failure")

        monkeypatch.setattr(adsun_service.wallet, "credit_units", boom)
        response = client.get(_reward_query())
        assert response.status_code == 500
        assert response.get_json()["error"] == "credit_failed"
        assert _wallet_units() == 0
        assert _event_rows() == []
        assert _adsun_ledger_rows() == []

    def test_ledger_failure_rolls_back_everything(
        self, client, env, monkeypatch  # noqa: F811
    ):
        """A ledger failure keeps the event row and the wallet write
        in the same atomic transaction — all of it rolls back."""

        def boom(self, *args, **kwargs):
            raise ledger.LedgerError("simulated ledger failure")

        monkeypatch.setattr(
            ledger.LedgerService, "record_credit", boom
        )
        response = client.get(_reward_query())
        assert response.status_code == 500
        assert response.get_json()["error"] == "credit_failed"
        assert _wallet_units() == 0
        assert _event_rows() == []
        assert _adsun_ledger_rows() == []

    def test_replay_touches_neither_wallet_nor_ledger(
        self, env, monkeypatch  # noqa: F811
    ):
        """Detected inside the INSERT: a replay never reaches the
        wallet or the ledger at all (no exception-driven path)."""
        calls = {"credit": 0, "ledger": 0}
        real_credit = wallet.credit_units
        real_record = ledger.LedgerService.record_credit

        def spy_credit(user_id, amount_units, *, connection=None):
            calls["credit"] += 1
            return real_credit(
                user_id, amount_units, connection=connection
            )

        def spy_record(self, *args, **kwargs):
            calls["ledger"] += 1
            return real_record(self, *args, **kwargs)

        monkeypatch.setattr(
            adsun_service.wallet, "credit_units", spy_credit
        )
        monkeypatch.setattr(
            ledger.LedgerService, "record_credit", spy_record
        )

        event = adsun_service.parse_reward_callback(
            {
                "key": ADSUN_SECRET,
                "userid": str(USER_A),
                "block": ADSUN_BLOCK,
                "timestamp": str(int(time.time())),
            },
            secret=ADSUN_SECRET,
            expected_block=ADSUN_BLOCK,
        )
        assert adsun_service.grant_reward(event) == "credited"
        assert calls == {"credit": 1, "ledger": 1}

        assert adsun_service.grant_reward(event) == "duplicate"
        # untouched by the replay
        assert calls == {"credit": 1, "ledger": 1}
        assert _wallet_units() == AMOUNT_UNITS
        assert len(_event_rows()) == 1
        assert len(_adsun_ledger_rows()) == 1

    def test_replay_is_decided_by_insert_conflict_not_error_text(
        self, env, monkeypatch  # noqa: F811
    ):
        """M1: the dedup decision is the ``ON CONFLICT … DO NOTHING``
        row count — the executed SQL proves it, and no SQLite error
        message is ever parsed."""
        statements: list[str] = []
        real_get_connection = db.get_connection

        @contextlib.contextmanager
        def traced_connection(*args, **kwargs):
            with real_get_connection(*args, **kwargs) as conn:
                conn.set_trace_callback(statements.append)
                yield conn

        monkeypatch.setattr(adsun_service.db, "get_connection", traced_connection)
        event = adsun_service.RewardEvent(
            user_id=USER_A,
            block_id=ADSUN_BLOCK,
            reward_timestamp=int(time.time()),
            event_key=f"adsun:{ADSUN_BLOCK}:{USER_A}:12345",
        )

        assert adsun_service.grant_reward(event) == "credited"
        assert adsun_service.grant_reward(event) == "duplicate"

        inserts = [
            sql for sql in statements
            if "INSERT INTO adsun_reward_events" in sql
        ]
        assert len(inserts) == 2
        for sql in inserts:
            assert "ON CONFLICT(event_key) DO NOTHING" in sql
        # the helper that parsed SQLite messages is gone for good
        assert not hasattr(adsun_service, "_is_event_key_conflict")
        assert _wallet_units() == AMOUNT_UNITS
        assert len(_event_rows()) == 1

    def test_concurrent_same_event_credits_exactly_once(
        self, env  # noqa: F811
    ):
        """Concurrent callbacks for one event_key: exactly one credit,
        one event row, one ledger row — the rest answer duplicate."""
        serve_miniapp.app.config["TESTING"] = True
        event = adsun_service.RewardEvent(
            user_id=USER_A,
            block_id=ADSUN_BLOCK,
            reward_timestamp=int(time.time()),
            event_key=f"adsun:{ADSUN_BLOCK}:{USER_A}:77777",
        )
        threads = 4
        barrier = threading.Barrier(threads)
        outcomes: list[object] = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            try:
                result = adsun_service.grant_reward(event)
            except Exception as exc:  # noqa: BLE001 — recorded below
                result = exc
            with lock:
                outcomes.append(result)

        pool = [threading.Thread(target=worker) for _ in range(threads)]
        for thread in pool:
            thread.start()
        for thread in pool:
            thread.join()

        assert outcomes.count("credited") == 1, outcomes
        assert outcomes.count("duplicate") == threads - 1, outcomes
        assert _wallet_units() == AMOUNT_UNITS
        assert len(_event_rows()) == 1
        assert len(_adsun_ledger_rows()) == 1


# ════════════════════════════════════════════════════════════════════
# F. Security review fixes — response & logging hygiene (req8)
# ════════════════════════════════════════════════════════════════════


class TestCallbackHygiene:

    def test_every_callback_response_is_no_store(
        self, client, env  # noqa: F811
    ):
        credited = client.get(_reward_query())
        rejected = client.get(_reward_query(key="bad"))
        assert credited.headers.get("Cache-Control") == "no-store"
        assert rejected.headers.get("Cache-Control") == "no-store"

    def test_callback_never_logs_secret_or_key(
        self, client, env, caplog  # noqa: F811
    ):
        """Logs carry stable codes only — never the shared secret,
        never a presented key, never the query string."""
        with caplog.at_level(logging.DEBUG):
            client.get(_reward_query(key="wrong-value-123"))
            client.get(_reward_query(key="clé-سر"))
            client.get(_reward_query(omit=("key",)))
        text = caplog.text
        assert ADSUN_SECRET not in text
        assert "wrong-value-123" not in text
        assert "clé-سر" not in text
        assert "key=" not in text
        assert "userid=" not in text


# ════════════════════════════════════════════════════════════════════
# G. Security review fixes — HTTPS-only outbound URLs (req10)
# ════════════════════════════════════════════════════════════════════


class TestHttpsOnlyAdUrls:

    @pytest.mark.parametrize(
        "field", ["click_url", "reward_url", "image_url"]
    )
    def test_plain_http_ad_urls_are_rejected(
        self, client, env, monkeypatch, sender, field  # noqa: F811
    ):
        """No documented reason to accept plain http — the ad is
        refused (502) and NOTHING is delivered or credited."""
        payload = dict(AD_PAYLOAD)
        payload[field] = "http://short.example/x"
        _mock_adsun(monkeypatch, 200, payload)
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 502
        assert response.get_json()["error"] == "adsun_bad_response"
        assert sender.calls == []
        assert _wallet_units() == 0


# ════════════════════════════════════════════════════════════════════
# H. Security review fixes — atomic cooldown (Codex P2 on PR #15)
# ════════════════════════════════════════════════════════════════════


class TestCooldownAtomicity:

    def test_slot_reserved_before_network_call(
        self, client, env, monkeypatch, sender  # noqa: F811
    ):
        """The gap must be closed BEFORE the Adsun call — two
        concurrent clicks can never both fetch an ad."""
        observed = {}

        def spy_fetch(user_id, language):
            observed["allowed"] = adsun_service.request_allowed(user_id)
            return adsun_service.parse_ad_payload(AD_PAYLOAD)

        monkeypatch.setattr(adsun_service, "fetch_ad", spy_fetch)
        response = client.post("/api/adsun/request", headers=_auth())
        assert response.status_code == 200
        assert observed["allowed"] is False   # reserved pre-fetch
        # a successful fetch KEEPS the slot (send-fail spam guard)
        assert adsun_service.request_allowed(USER_A) is False
        assert len(sender.calls) == 1

    def test_concurrent_reserve_has_exactly_one_winner(
        self, env  # noqa: F811
    ):
        barrier = threading.Barrier(2)
        results: list[object] = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            token = adsun_service.reserve_request_slot(USER_A)
            with lock:
                results.append(token)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # Exactly one request wins the slot and gets a token; the
        # other is told the window is still closed (None) — never a
        # second token for the same window.
        winners = [token for token in results if token is not None]
        assert len(winners) == 1
        assert results.count(None) == 1
        assert isinstance(winners[0], str) and winners[0]


# ════════════════════════════════════════════════════════════════════
# I. Cooldown reservation tokens (stale release must not free a newer
#    reservation)
# ════════════════════════════════════════════════════════════════════


class _Clock:
    """Controllable ``adsun_service._now`` seam (no real sleeping)."""

    def __init__(self, start: float) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class TestCooldownReservationTokens:
    """A reservation is owned by its token — nothing else can free it."""

    def test_release_with_own_token_reopens_the_gap(
        self, env  # noqa: F811
    ):
        """The normal path still works: the request that took the slot
        can always give it back, and the next click is immediate."""
        token = adsun_service.reserve_request_slot(USER_A)
        assert token
        assert adsun_service.request_allowed(USER_A) is False

        assert adsun_service.release_request_slot(USER_A, token) is True
        assert adsun_service.request_allowed(USER_A) is True
        # released → a brand-new reservation is available right away
        assert adsun_service.reserve_request_slot(USER_A)

    def test_release_with_foreign_token_is_a_noop(
        self, env  # noqa: F811
    ):
        """A token that is not the CURRENT reservation changes nothing."""
        token = adsun_service.reserve_request_slot(USER_A)
        assert adsun_service.release_request_slot(
            USER_A, "not-my-token"
        ) is False
        assert adsun_service.request_allowed(USER_A) is False

        assert adsun_service.release_request_slot(USER_A, "") is False
        assert adsun_service.release_request_slot(USER_A, None) is False
        assert adsun_service.request_allowed(USER_A) is False

        # the rightful owner still releases normally afterwards
        assert adsun_service.release_request_slot(USER_A, token) is True
        assert adsun_service.request_allowed(USER_A) is True

    def test_tokens_are_unique_per_reservation(
        self, env, monkeypatch  # noqa: F811
    ):
        clock = _Clock(1_000.0)
        monkeypatch.setattr(adsun_service, "_now", clock)
        first = adsun_service.reserve_request_slot(USER_A)
        clock.advance(adsun_service.REQUEST_COOLDOWN_SECONDS + 1)
        second = adsun_service.reserve_request_slot(USER_A)
        assert first and second
        assert first != second

    def test_expired_reservation_cannot_release_newer_slot(
        self, env, monkeypatch  # noqa: F811
    ):
        """The exact reported scenario, at the service layer.

        first reserves → its window expires → second reserves →
        first fails and releases with ITS token: the second
        reservation must survive.
        """
        clock = _Clock(1_000.0)
        monkeypatch.setattr(adsun_service, "_now", clock)

        first = adsun_service.reserve_request_slot(USER_A)
        assert first is not None

        clock.advance(adsun_service.REQUEST_COOLDOWN_SECONDS + 1)
        second = adsun_service.reserve_request_slot(USER_A)
        assert second is not None
        assert second != first
        assert adsun_service.request_allowed(USER_A) is False

        # the stale first attempt fails AFTER the newer one reserved
        assert adsun_service.release_request_slot(USER_A, first) is False
        # …and the newer reservation is untouched (cooldown still on)
        assert adsun_service.request_allowed(USER_A) is False
        assert adsun_service.reserve_request_slot(USER_A) is None

        # the newer attempt still owns — and can release — its slot
        assert adsun_service.release_request_slot(USER_A, second) is True
        assert adsun_service.request_allowed(USER_A) is True

    def test_stale_failed_request_keeps_newer_slot_via_route(
        self, env, monkeypatch, sender  # noqa: F811
    ):
        """End-to-end: the FIRST HTTP request fails after its slot
        expired and a newer request took it — the newer request's
        cooldown must still be enforced."""
        serve_miniapp.app.config["TESTING"] = True
        clock = _Clock(time.time())
        monkeypatch.setattr(adsun_service, "_now", clock)
        newer_client = serve_miniapp.app.test_client()
        calls = {"n": 0}

        def slow_then_fail(user_id, language):
            calls["n"] += 1
            if calls["n"] == 1:
                # the Adsun call is slow: this slot expires while waiting
                clock.advance(adsun_service.REQUEST_COOLDOWN_SECONDS + 1)
                # a NEWER click arrives and is served successfully
                newer = newer_client.post(
                    "/api/adsun/request", headers=_auth()
                )
                assert newer.status_code == 200
                # then THIS (older) attempt fails
                raise adsun_service.AdsunUnavailableError("slow timeout")
            return adsun_service.parse_ad_payload(AD_PAYLOAD)

        monkeypatch.setattr(adsun_service, "fetch_ad", slow_then_fail)
        outer_client = serve_miniapp.app.test_client()
        stale = outer_client.post("/api/adsun/request", headers=_auth())
        assert stale.status_code == 503
        assert stale.get_json()["error"] == "adsun_unavailable"

        # the stale release did NOT free the newer request's slot
        assert adsun_service.request_allowed(USER_A) is False
        blocked = outer_client.post("/api/adsun/request", headers=_auth())
        assert blocked.status_code == 429
        assert blocked.get_json()["error"] == "cooldown"
        # exactly one ad was delivered (the newer, successful request)
        assert len(sender.calls) == 1
        assert calls["n"] == 2

    def test_failed_request_releases_its_own_slot_via_route(
        self, env, monkeypatch, sender  # noqa: F811
    ):
        """A no-ad answer still frees the CURRENT slot immediately."""
        _mock_adsun(monkeypatch, 204, None)
        client = serve_miniapp.app.test_client()
        serve_miniapp.app.config["TESTING"] = True
        first = client.post("/api/adsun/request", headers=_auth())
        assert first.get_json()["error"] == "no_ad"
        assert adsun_service.request_allowed(USER_A) is True
        # the immediate retry is allowed (204 consumed nothing)
        second = client.post("/api/adsun/request", headers=_auth())
        assert second.get_json()["error"] == "no_ad"
        assert sender.calls == []


# ════════════════════════════════════════════════════════════════════
# C. Restart-proof dedup (requirement12)
# ════════════════════════════════════════════════════════════════════


class TestRestartDedup:

    def test_dedup_survives_restart(self, client, env, monkeypatch):  # noqa: F811
        first = client.get(_reward_query())
        assert first.get_json()["ok"] is True
        assert _wallet_units() == AMOUNT_UNITS

        # Simulate a bot/module restart: reload wipes ALL in-memory
        # module state (cooldown bookkeeping, bindings) — the dedup
        # must come back purely from SQLite.
        importlib.reload(adsun_service)
        reloaded_sender = _Sender()
        adsun_service.bind(reloaded_sender, _eager_scheduler)
        try:
            replay = client.get(_reward_query())
        finally:
            adsun_service.unbind()
        assert replay.status_code == 200
        assert replay.get_json()["duplicate"] is True
        assert _wallet_units() == AMOUNT_UNITS
        assert len(_event_rows()) == 1
        assert len(_adsun_ledger_rows()) == 1
        # nothing was re-sent either (reward flow never pages the bot)
        assert reloaded_sender.calls == []
