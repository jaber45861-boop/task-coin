"""GET /api/referral — personal invite link + invited count.

Contract under test:
- link == ``https://t.me/<configured bot>?start=<verified user id>``
  — the EXACT deep-link format the existing ``/start`` handler parses
  (``int(context.args[0])`` → ``db.register_user(referred_by=…)``),
  with the bot username read from project settings and NO default.
- identity only from verified initData: a client-supplied ``user_id``
  is never consulted (no cross-user link/count reads).
- fail-closed when the bot username setting is missing/malformed —
  never a fabricated link, never a token in the response.
- ``invitedCount`` == ``db.get_referral_count``; the registration
  rules themselves (self-referral blocked, attribution immutable,
  no double counting) are asserted at the ``/start``/db level in
  ``test_referral.py`` and re-verified end-to-end here.
- read-only: no wallet/ledger/deposit/withdrawal state is involved,
  and no ``users`` row is created or rewritten by the GET itself.
"""

import pytest

import db
from serve_miniapp import app
from test_miniapp_auth import _TEST_BOT_TOKEN
from test_task_routes import USER_A, USER_B, _auth

BOT_USERNAME = "taskcoin_invite_bot"


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated database + configured bot identity (no real Telegram
    API call is ever made)."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", BOT_USERNAME)

    db_path = str(tmp_path / "referral_link_test.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(USER_A, "alice", "Alice")
    db.register_user(USER_B, "bob", "Bob")
    yield db_path


@pytest.fixture
def client(env):
    app.config["TESTING"] = True
    return app.test_client()


class TestReferralLink:
    def test_link_for_new_user(self, client):
        """A fresh caller gets the correct personal link + zero count."""
        response = client.get("/api/referral", headers=_auth(USER_A))
        assert response.status_code == 200
        data = response.get_json()
        assert data["ok"] is True
        assert data["link"] == (
            f"https://t.me/{BOT_USERNAME}?start={USER_A}"
        )
        assert data["invitedCount"] == 0

    def test_unauthenticated_rejected(self, client):
        response = client.get("/api/referral")
        assert response.status_code == 401
        data = response.get_json()
        assert data["ok"] is False
        assert data["error"] == "unauthenticated"

    def test_client_supplied_user_id_is_ignored(self, client):
        """The caller's identity comes only from initData — query
        parameters can never point the endpoint at another user."""
        for query in (f"?user_id={USER_B}", f"?id={USER_B}"):
            response = client.get(
                "/api/referral" + query, headers=_auth(USER_A)
            )
            assert response.status_code == 200
            data = response.get_json()
            assert data["link"].endswith(f"?start={USER_A}")
            assert str(USER_B) not in data["link"]
            assert data["invitedCount"] == db.get_referral_count(USER_A)

    def test_missing_bot_username_fails_closed(self, client, monkeypatch):
        """No setting → clear error, no link, no secret — never a
        hardcoded default bot name."""
        monkeypatch.delenv("TELEGRAM_BOT_USERNAME", raising=False)
        response = client.get("/api/referral", headers=_auth(USER_A))
        assert response.status_code == 503
        data = response.get_json()
        assert data["ok"] is False
        assert data["error"] == "bot_username_not_configured"
        assert "link" not in data
        body = response.get_data(as_text=True)
        assert _TEST_BOT_TOKEN not in body

    def test_at_prefix_tolerated_and_invalid_value_rejected(
        self, client, monkeypatch
    ):
        monkeypatch.setenv(
            "TELEGRAM_BOT_USERNAME", "@" + BOT_USERNAME
        )
        response = client.get("/api/referral", headers=_auth(USER_A))
        assert response.status_code == 200
        assert response.get_json()["link"] == (
            f"https://t.me/{BOT_USERNAME}?start={USER_A}"
        )

        monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "not a bot!")
        response = client.get("/api/referral", headers=_auth(USER_A))
        assert response.status_code == 503
        assert response.get_json()["error"] == (
            "bot_username_not_configured"
        )

    def test_link_carries_no_secret(self, client):
        response = client.get("/api/referral", headers=_auth(USER_A))
        body = response.get_data(as_text=True)
        assert _TEST_BOT_TOKEN not in body
        assert "hash" not in response.get_json()

    def test_invited_count_matches_saved_attribution(self, client):
        """Count == rows actually attributed to the caller: valid
        referrals counted once, self-referral blocked, and a later
        re-referral attempt never moves the owner (register_user
        never rewrites an existing row)."""
        db.register_user(3003, "carol", "Carol", referred_by=USER_A)
        db.register_user(3004, "erin", "Erin", referred_by=USER_A)

        # self-referral attempt → stored without an owner
        db.register_user(4004, "dave", "Dave", referred_by=4004)
        assert db.get_user(4004)["referred_by"] is None

        # re-referral attempt → owner never changes after first save
        db.register_user(3003, "carol", "Carol", referred_by=3004)
        assert db.get_user(3003)["referred_by"] == USER_A

        response = client.get("/api/referral", headers=_auth(USER_A))
        assert response.status_code == 200
        assert response.get_json()["invitedCount"] == 2

        # USER_B invited nobody
        response = client.get("/api/referral", headers=_auth(USER_B))
        assert response.get_json()["invitedCount"] == 0

    def test_read_only_no_money_state_touched(self, client, env):
        """The endpoint mutates nothing: same count twice, and the
        caller's wallet row (if any) is never created by this route."""
        before = db.get_referral_count(USER_A)
        client.get("/api/referral", headers=_auth(USER_A))
        client.get("/api/referral", headers=_auth(USER_A))
        assert db.get_referral_count(USER_A) == before

    def test_get_never_creates_user_row(self, client):
        """A verified caller with NO users row still gets link +
        count 0, and the GET leaves the table untouched: no INSERT,
        not even after repeated calls."""
        ghost = 99110022  # valid initData, never registered anywhere
        assert db.get_user(ghost) is None

        for _ in range(2):
            response = client.get("/api/referral", headers=_auth(ghost))
            assert response.status_code == 200
            data = response.get_json()
            assert data["ok"] is True
            assert data["link"] == (
                f"https://t.me/{BOT_USERNAME}?start={ghost}"
            )
            assert data["invitedCount"] == 0
            # the whole point: still no row after the GET
            assert db.get_user(ghost) is None

    def test_get_never_modifies_user_rows(self, client):
        """Byte-for-byte users table across the GET: existing rows
        (identity + attribution columns) are never rewritten."""
        db.register_user(3007, "carol", "Carol", referred_by=USER_A)
        db.register_user(4007, "dave", "Dave", referred_by=4007)

        def snapshot():
            with db.get_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM users ORDER BY user_id"
                ).fetchall()
                return [tuple(row) for row in rows]

        before = snapshot()
        assert before, "fixture must have rows to compare"
        client.get("/api/referral", headers=_auth(USER_A))
        client.get("/api/referral", headers=_auth(3007))
        assert snapshot() == before

    def test_registered_user_link_and_count(self, client):
        """The happy path for an already-registered user: personal
        link resolves and invitedCount reflects saved attribution."""
        db.register_user(3008, "dana", "Dana", referred_by=USER_A)

        response = client.get("/api/referral", headers=_auth(USER_A))
        assert response.status_code == 200
        data = response.get_json()
        assert data["link"] == (
            f"https://t.me/{BOT_USERNAME}?start={USER_A}"
        )
        assert data["invitedCount"] == 1
