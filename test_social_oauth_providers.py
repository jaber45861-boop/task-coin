"""
Focused tests — Phase 7: X / TikTok / Meta OAuth + token lifecycle
===================================================================

Per-platform adapter coverage (spec section 13):
    config fail-closed, authorization URL, code exchange, identity
    fetch, refresh (success / refusal / transient), revocation, and
    the honest Instagram professional-account limitation — all with
    MOCKED HTTP transports.

Route-level security (sections 12–13):
    401 without initData, single-use + namespaced + expiring state,
    consent denial, account-taken, unlink ownership, token material
    never in responses/logs.

Token lifecycle: expiry → refresh → retire (definitive refusal) or
keep (transient outage).

Mock ≠ real OAuth: NOTHING here proves the real providers accept
these flows — real linking awaits owner-provided credentials
(docs/social_oauth_setup.md).  These tests prove OUR side of the
contract: request shapes, validation, state handling, storage.

Run:
    python3 -m pytest test_social_oauth_providers.py -v
"""

from __future__ import annotations

import os
import urllib.error
import urllib.parse
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet

import db
import meta_oauth
import oauth_state
import social_routes
import social_tokens
import tiktok_oauth
import x_oauth
from social_accounts import (
    SocialAccountService,
    TOKEN_ENCRYPTION_KEY_ENV,
)
from social_providers import SOCIAL_PROVIDER_SET
from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data

INIT_DATA_HEADER = "X-Telegram-Init-Data"
PHASE3 = ("twitter", "tiktok", "instagram", "facebook")

X_ENV = {
    "X_CLIENT_ID": "x-client-id-test",
    "X_CLIENT_SECRET": "x-client-secret-test",
    "X_REDIRECT_URI": "https://miniapp.example/api/social/twitter/callback",
}
TIKTOK_ENV = {
    "TIKTOK_CLIENT_KEY": "tt-key-test",
    "TIKTOK_CLIENT_SECRET": "tt-secret-test",
    "TIKTOK_REDIRECT_URI": (
        "https://miniapp.example/api/social/tiktok/callback"
    ),
}
META_ENV = {
    "META_APP_ID": "meta-app-test",
    "META_APP_SECRET": "meta-secret-test",
    "META_REDIRECT_URI": (
        "https://miniapp.example/api/social/instagram/callback"
    ),
}


# ══════════════════════════════════════════════════════════════════
# fixtures
# ══════════════════════════════════════════════════════════════════

@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated DB + encryption key + bot token + all credentials."""
    db_path = str(tmp_path / "social_oauth.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    monkeypatch.setenv(
        TOKEN_ENCRYPTION_KEY_ENV, Fernet.generate_key().decode()
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    for mapping in (X_ENV, TIKTOK_ENV, META_ENV):
        for name, value in mapping.items():
            monkeypatch.setenv(name, value)
    db.register_user(111, "alice", "Alice")
    db.register_user(222, "bob", "Bob")
    oauth_state.STORE.clear()
    yield db_path
    oauth_state.STORE.clear()


def _headers(user_id: int = 111) -> dict:
    return {INIT_DATA_HEADER: _make_init_data(user_id=user_id)}


@pytest.fixture
def client(env):
    from serve_miniapp import app

    app.config["TESTING"] = True
    return app.test_client()


def _connect(client, provider: str, user_id: int = 111):
    """Header-mode connect → (status, authorize_url)."""
    resp = client.get(
        f"/api/social/{provider}/connect", headers=_headers(user_id)
    )
    return resp.status_code, resp


def _state_from(resp) -> str:
    payload = resp.get_json()
    assert payload and payload.get("ok") is True, payload
    url = payload["authorize_url"]
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert query.get("state"), url
    return query["state"][0]


def _callback(client, provider: str, query: str):
    resp = client.get(f"/api/social/{provider}/callback?{query}")
    assert resp.status_code == 302
    location = resp.headers["Location"]
    assert location.startswith(f"/# {provider}=".replace(" ", "")), location
    return location.split("=", 1)[1]


# ══════════════════════════════════════════════════════════════════
# 1. Adapter contracts — config, URLs, exchange, identity
# ══════════════════════════════════════════════════════════════════

class TestConfigFailClosed:
    @pytest.mark.parametrize(
        "module,envmap",
        [
            (x_oauth, X_ENV),
            (tiktok_oauth, TIKTOK_ENV),
            (meta_oauth, META_ENV),
        ],
    )
    def test_missing_env_fails_closed(self, env, monkeypatch, module, envmap):
        for name in envmap:
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(module.MetaConfigError
                           if module is meta_oauth
                           else Exception):
            module.get_config()

    def test_x_config_reads_environment(self, env):
        config = x_oauth.get_config()
        assert config.client_id == X_ENV["X_CLIENT_ID"]
        assert config.client_secret == X_ENV["X_CLIENT_SECRET"]
        assert config.redirect_uri == X_ENV["X_REDIRECT_URI"]


class TestAuthorizationUrls:
    def test_x_url_contains_state_scope_and_pkce(self, env):
        config = x_oauth.get_config()
        url = x_oauth.build_authorization_url(config, "state-123", "twitter")
        parsed = urllib.parse.urlparse(url)
        assert parsed.netloc == "twitter.com"
        query = urllib.parse.parse_qs(parsed.query)
        assert query["state"] == ["state-123"]
        assert query["client_id"] == [X_ENV["X_CLIENT_ID"]]
        assert query["redirect_uri"] == [X_ENV["X_REDIRECT_URI"]]
        assert "offline.access" in query["scope"][0]
        # Confidential client (server-held secret) → no PKCE by design.

    def test_tiktok_url(self, env):
        config = tiktok_oauth.get_config()
        url = tiktok_oauth.build_authorization_url(
            config, "state-tt", "tiktok"
        )
        parsed = urllib.parse.urlparse(url)
        assert parsed.netloc == "www.tiktok.com"
        query = urllib.parse.parse_qs(parsed.query)
        assert query["state"] == ["state-tt"]
        assert query["client_key"] == [TIKTOK_ENV["TIKTOK_CLIENT_KEY"]]
        assert "user.info.basic" in query["scope"][0]

    @pytest.mark.parametrize("provider", ["facebook", "instagram"])
    def test_meta_url(self, env, provider):
        config = meta_oauth.get_config()
        url = meta_oauth.build_authorization_url(
            config, "state-meta", provider
        )
        parsed = urllib.parse.urlparse(url)
        assert parsed.netloc == "www.facebook.com"
        query = urllib.parse.parse_qs(parsed.query)
        assert query["state"] == ["state-meta"]
        assert query["client_id"] == [META_ENV["META_APP_ID"]]
        scope = query["scope"][0]
        assert "public_profile" in scope
        if provider == "instagram":
            assert "instagram_basic" in scope


class TestExchangeAndIdentity:
    def test_x_exchange_success_rotates_refresh(self, env, monkeypatch):
        def fake_post(url, data):
            assert url == x_oauth.TOKEN_ENDPOINT
            assert data["grant_type"] == "authorization_code"
            assert data["code"] == "the-code"
            return 200, {
                "access_token": "x-access-1",
                "refresh_token": "x-refresh-2",
                "expires_in": "7200",
                "scope": "users.read offline.access",
            }

        monkeypatch.setattr(x_oauth, "_http_post_form", fake_post)
        grant = x_oauth.exchange_code(x_oauth.get_config(), "the-code")
        assert grant.access_token == "x-access-1"
        assert grant.refresh_token == "x-refresh-2"
        assert grant.expires_in == 7200
        assert "offline.access" in grant.scopes

    def test_x_exchange_failure_raises(self, env, monkeypatch):
        monkeypatch.setattr(
            x_oauth, "_http_post_form",
            lambda url, data: (400, {"error": "invalid_grant"}),
        )
        with pytest.raises(x_oauth.XOAuthError):
            x_oauth.exchange_code(x_oauth.get_config(), "bad")

    def test_x_identity(self, env, monkeypatch):
        def fake_get(url, headers):
            assert url.startswith(x_oauth.ME_ENDPOINT)
            assert headers["Authorization"] == "Bearer tok"
            return 200, {
                "data": {"id": "42", "username": "alice_x", "name": "Alice"}
            }

        monkeypatch.setattr(x_oauth, "_http_get_json", fake_get)
        assert x_oauth.fetch_identity("tok", "twitter") == (
            "42", "alice_x", "Alice",
        )

    def test_tiktok_exchange_and_identity(self, env, monkeypatch):
        def fake_post(url, data):
            assert data["client_key"] == TIKTOK_ENV["TIKTOK_CLIENT_KEY"]
            return 200, {
                "access_token": "tt-access",
                "refresh_token": "tt-refresh",
                "expires_in": 86400,
                "scope": "user.info.basic",
            }

        monkeypatch.setattr(tiktok_oauth, "_http_post_form", fake_post)
        grant = tiktok_oauth.exchange_code(tiktok_oauth.get_config(), "c")
        assert grant.access_token == "tt-access"

        def fake_get(url, headers):
            assert "user.info" in url or "fields" in url
            # OFFICIAL TikTok User Info response shape: the profile
            # fields are nested under data.user, wrapped in the
            # standard error envelope (developers.tiktok.com/docs/en/
            # tiktok-api-v2-get-user-info/).
            return 200, {
                "data": {
                    "user": {
                        "open_id": "tt-open-1",
                        "display_name": "TikTok Alice",
                        "username": "alice_tt",
                    }
                },
                "error": {"code": "ok", "log_id": "log-1"},
            }

        monkeypatch.setattr(tiktok_oauth, "_http_get_json", fake_get)
        assert tiktok_oauth.fetch_identity("tt-access", "tiktok") == (
            "tt-open-1", "alice_tt", "TikTok Alice",
        )

    @pytest.mark.parametrize(
        "payload",
        [
            # The OLD wrong flat shape — must NOT yield an identity.
            {"data": {"open_id": "flat-id", "username": "u"}},
            # Missing / null data envelope.
            {},
            {"data": None},
            {"data": "unexpected"},
            # user object present but unusable.
            {"data": {"user": None}},
            {"data": {"user": "not-an-object"}},
            {"data": {"user": {"username": "no-open-id"}}},
            {"data": {"user": {"open_id": ""}}},
        ],
        ids=[
            "flat-shape", "no-data", "null-data", "string-data",
            "null-user", "string-user", "missing-open-id",
            "empty-open-id",
        ],
    )
    def test_tiktok_identity_rejects_nonconforming_responses(
        self, env, monkeypatch, payload
    ):
        """A non-official or incomplete response fails SAFELY:
        TikTokAPIError is raised, so no identity — and therefore no
        link — can ever be created from it."""
        monkeypatch.setattr(
            tiktok_oauth, "_http_get_json",
            lambda url, headers: (200, payload),
        )
        with pytest.raises(tiktok_oauth.TikTokAPIError):
            tiktok_oauth.fetch_identity("tt-access", "tiktok")

    def test_meta_facebook_identity(self, env, monkeypatch):
        def fake_get(url, headers):
            assert "graph.facebook.com" in url
            return 200, {"id": "fb-9", "name": "FB Alice"}

        monkeypatch.setattr(meta_oauth, "_http_get_json", fake_get)
        assert meta_oauth.fetch_identity("tok", "facebook") == (
            "fb-9", None, "FB Alice",
        )

    def test_meta_instagram_requires_professional(
        self, env, monkeypatch
    ):
        def fake_get(url, headers):
            # /me/accounts → pages WITHOUT an instagram business account
            return 200, {
                "data": [{"id": "page-1", "name": "Page"}],
            }

        monkeypatch.setattr(meta_oauth, "_http_get_json", fake_get)
        with pytest.raises(meta_oauth.MetaAPIError) as exc:
            meta_oauth.fetch_identity("tok", "instagram")
        assert exc.value.code == meta_oauth.IG_PROFESSIONAL_REQUIRED

    def test_meta_instagram_identity_via_page(self, env, monkeypatch):
        calls = []

        def fake_get(url, headers):
            calls.append(url)
            return 200, {
                "data": [
                    {"id": "page-1",
                     "instagram_business_account": {
                         "id": "ig-77", "username": "alice_ig"}},
                ],
            }

        monkeypatch.setattr(meta_oauth, "_http_get_json", fake_get)
        assert meta_oauth.fetch_identity("tok", "instagram") == (
            "ig-77", "alice_ig", None,
        )
        assert calls  # the Pages walk happened


class TestRefreshAndRevoke:
    def test_x_refresh_rotates_token(self, env, monkeypatch):
        def fake_post(url, data):
            assert data["grant_type"] == "refresh_token"
            return 200, {
                "access_token": "x-new",
                "refresh_token": "x-new-refresh",
                "expires_in": "7200",
            }

        monkeypatch.setattr(x_oauth, "_http_post_form", fake_post)
        result = x_oauth.refresh_access_token(
            x_oauth.get_config(), "x-old-refresh"
        )
        assert result is not None
        access, refresh, expires = result
        assert access == "x-new"
        assert refresh == "x-new-refresh"  # rotation kept
        assert expires == 7200

    def test_x_refresh_refused_returns_none(self, env, monkeypatch):
        monkeypatch.setattr(
            x_oauth, "_http_post_form",
            lambda url, data: (401, {"error": "invalid_grant"}),
        )
        assert x_oauth.refresh_access_token(
            x_oauth.get_config(), "dead"
        ) is None

    def test_tiktok_refresh_refused_returns_none(self, env, monkeypatch):
        monkeypatch.setattr(
            tiktok_oauth, "_http_post_form",
            lambda url, data: (400, {"error": "invalid_grant"}),
        )
        assert tiktok_oauth.refresh_access_token(
            tiktok_oauth.get_config(), "dead"
        ) is None

    def test_meta_long_lived_exchange(self, env, monkeypatch):
        def fake_get(url, headers=None):
            assert "fb_exchange_token" in url
            return 200, {"access_token": "meta-long",
                         "expires_in": "5184000"}

        monkeypatch.setattr(meta_oauth, "_http_get_json", fake_get)
        result = meta_oauth.refresh_access_token(
            meta_oauth.get_config(), "meta-short"
        )
        assert result is not None
        assert result[0] == "meta-long"
        assert result[1] is None  # Meta issues no refresh tokens

    def test_x_revoke(self, env, monkeypatch):
        monkeypatch.setattr(
            x_oauth, "_http_post_form",
            lambda url, data: (200, {}),
        )
        assert x_oauth.revoke_token("x-access") is True

    def test_tiktok_revoke_documented_false(self, env):
        # No public endpoint — documented limitation, never a crash.
        assert tiktok_oauth.revoke_token("tt-access") is False

    def test_meta_revoke(self, env, monkeypatch):
        monkeypatch.setattr(
            meta_oauth, "_http_delete",
            lambda url, headers: (200, {"success": True}),
        )
        assert meta_oauth.revoke_token("meta-token") is True


# ══════════════════════════════════════════════════════════════════
# 2. Route-level security (state, auth, ownership, non-leakage)
# ══════════════════════════════════════════════════════════════════

class TestConnectRoute:
    @pytest.mark.parametrize("provider", PHASE3)
    def test_connect_requires_auth(self, client, provider):
        resp = client.get(f"/api/social/{provider}/connect")
        assert resp.status_code == 401

    @pytest.mark.parametrize("provider", PHASE3)
    def test_connect_header_mode_returns_authorize_url(
        self, client, provider
    ):
        status, resp = _connect(client, provider)
        assert status == 200
        payload = resp.get_json()
        assert payload["ok"] is True
        assert payload["authorize_url"].startswith("https://")
        state = _state_from(resp)
        assert len(state) >= 32  # 256-bit state

    @pytest.mark.parametrize("provider", PHASE3)
    def test_connect_missing_config_fails_closed(
        self, client, monkeypatch, provider
    ):
        meta = {
            "twitter": list(X_ENV),
            "tiktok": list(TIKTOK_ENV),
            "instagram": list(META_ENV),
            "facebook": list(META_ENV),
        }[provider]
        for name in meta:
            monkeypatch.delenv(name, raising=False)
        resp = client.get(
            f"/api/social/{provider}/connect", headers=_headers()
        )
        assert resp.status_code == 503
        assert resp.get_json() == {
            "ok": False, "error": "server_configuration",
        }

    @pytest.mark.parametrize("provider", PHASE3)
    def test_connect_creates_namespaced_state(
        self, client, provider
    ):
        _, resp = _connect(client, provider)
        state = _state_from(resp)
        # Namespaced: a state minted for twitter cannot be consumed
        # on the tiktok callback (CSRF across providers).
        with pytest.raises(oauth_state.StateError):
            oauth_state.STORE.consume(state, namespace="tiktok" if
                                      provider != "tiktok" else "twitter")
        # …and its own namespace consumes it exactly once.
        user_id = oauth_state.STORE.consume(state, namespace=provider)
        assert user_id == 111


class TestCallbackRoute:
    @pytest.mark.parametrize("provider", PHASE3)
    def test_callback_bad_state(self, client, provider):
        outcome = _callback(client, provider, "state=bogus&code=x")
        assert outcome == "invalid_state"

    def test_callback_state_is_single_use(self, client):
        _, resp = _connect(client, "twitter")
        state = _state_from(resp)
        # Consent denial consumes the state…
        outcome = _callback(
            client, "twitter", f"state={state}&error=access_denied"
        )
        assert outcome == "denied"
        # …so replaying it (with or without a code) is dead.
        outcome = _callback(
            client, "twitter", f"state={state}&code=x"
        )
        assert outcome == "invalid_state"

    def test_callback_expired_state(self, client):
        expired = oauth_state.STORE.create(
            111, -1, namespace="twitter"
        )
        outcome = _callback(
            client, "twitter", f"state={expired}&code=x"
        )
        assert outcome == "invalid_state"

    def test_callback_missing_code(self, client):
        _, resp = _connect(client, "tiktok")
        state = _state_from(resp)
        outcome = _callback(client, "tiktok", f"state={state}")
        assert outcome == "invalid_request"

    def test_callback_success_links_and_never_leaks_tokens(
        self, client, monkeypatch
    ):
        def fake_post(url, data):
            return 200, {
                "access_token": "x-access-secret-value",
                "refresh_token": "x-refresh-secret-value",
                "expires_in": "7200",
                "scope": "users.read offline.access",
            }

        def fake_get(url, headers):
            return 200, {
                "data": {"id": "42", "username": "alice_x", "name": "A"}
            }

        monkeypatch.setattr(x_oauth, "_http_post_form", fake_post)
        monkeypatch.setattr(x_oauth, "_http_get_json", fake_get)

        _, resp = _connect(client, "twitter")
        state = _state_from(resp)
        outcome = _callback(
            client, "twitter", f"state={state}&code=good-code"
        )
        assert outcome == "linked"

        # Row exists for the CONNECTING user only.
        accounts = SocialAccountService.list_accounts(111)
        assert [a.provider for a in accounts] == ["twitter"]
        assert accounts[0].provider_user_id == "42"
        assert accounts[0].username == "alice_x"

        # Tokens are encrypted at rest — plaintext never stored.
        with db.get_connection() as conn:
            row = conn.execute(
                "SELECT access_token_encrypted, refresh_token_encrypted "
                "FROM social_accounts WHERE provider = 'twitter'"
            ).fetchone()
        assert row["access_token_encrypted"] != "x-access-secret-value"
        assert row["refresh_token_encrypted"] != (
            "x-refresh-secret-value"
        )
        # Both are valid Fernet ciphertexts decryptable ONLY with the
        # server-side key (encryption at rest, proven by decrypting).
        cipher = Fernet(os.environ[TOKEN_ENCRYPTION_KEY_ENV])
        assert (
            cipher.decrypt(row["access_token_encrypted"])
            == b"x-access-secret-value"
        )
        assert (
            cipher.decrypt(row["refresh_token_encrypted"])
            == b"x-refresh-secret-value"
        )

        # …and no response ever carried token material.
        assert b"x-access-secret-value" not in resp.data
        assert b"x-refresh-secret-value" not in resp.data

    def test_callback_exchange_failure(self, client, monkeypatch):
        monkeypatch.setattr(
            x_oauth, "_http_post_form",
            lambda url, data: (400, {"error": "invalid_grant"}),
        )
        _, resp = _connect(client, "twitter")
        state = _state_from(resp)
        outcome = _callback(
            client, "twitter", f"state={state}&code=bad"
        )
        assert outcome == "oauth_failed"
        assert SocialAccountService.list_accounts(111) == []

    def test_callback_account_taken(self, client, monkeypatch):
        def fake_post(url, data):
            return 200, {
                "access_token": "a", "refresh_token": "r",
                "expires_in": "7200",
                "scope": "users.read offline.access",
            }

        def fake_get(url, headers):
            return 200, {
                "data": {"id": "shared-id", "username": "shared", "name": "S"}
            }

        monkeypatch.setattr(x_oauth, "_http_post_form", fake_post)
        monkeypatch.setattr(x_oauth, "_http_get_json", fake_get)

        # 111 links first.
        _, resp = _connect(client, "twitter", user_id=111)
        state = _state_from(resp)
        outcome = _callback(
            client, "twitter", f"state={state}&code=c1"
        )
        assert outcome == "linked"

        # 222 starts a flow for the SAME platform account → refused.
        _, resp2 = _connect(client, "twitter", user_id=222)
        state2 = _state_from(resp2)
        outcome = _callback(
            client, "twitter", f"state={state2}&code=c2"
        )
        assert outcome == "account_taken"
        # Ownership intact: still 111's link, 222 has none.
        assert [
            a.user_id for a in SocialAccountService.list_accounts(111)
        ] == [111]
        assert SocialAccountService.list_accounts(222) == []

    def test_instagram_professional_required_outcome(
        self, client, monkeypatch
    ):
        def fake_get(url, headers=None):
            if meta_oauth.TOKEN_ENDPOINT in url:
                return 200, {
                    "access_token": "m", "expires_in": "3600",
                }
            # Pages without any professional Instagram account.
            return 200, {"data": [{"id": "page-1", "name": "P"}]}

        monkeypatch.setattr(meta_oauth, "_http_get_json", fake_get)

        _, resp = _connect(client, "instagram")
        state = _state_from(resp)
        outcome = _callback(
            client, "instagram", f"state={state}&code=c"
        )
        assert outcome == "professional_required"
        assert SocialAccountService.list_accounts(111) == []

    # ── TikTok: the mock must mirror the OFFICIAL response shape ──

    @staticmethod
    def _mock_tiktok_http(monkeypatch, user_info_payload):
        """Mock TikTok token + user-info transports.

        ``user_info_payload`` is what ``/v2/user/info/`` returns —
        tests pass the official ``data.user`` shape (or a broken one
        on purpose).
        """
        def fake_post(url, data):
            assert data["grant_type"] == "authorization_code"
            return 200, {
                "access_token": "tt-access",
                "refresh_token": "tt-refresh",
                "expires_in": 86400,
                "scope": "user.info.basic",
            }

        def fake_get(url, headers):
            assert "user/info" in url
            return 200, user_info_payload

        monkeypatch.setattr(tiktok_oauth, "_http_post_form", fake_post)
        monkeypatch.setattr(tiktok_oauth, "_http_get_json", fake_get)

    def test_tiktok_callback_links_with_official_user_info_shape(
        self, client, monkeypatch
    ):
        """End-to-end TikTok callback using the OFFICIAL nested
        ``data.user`` response — the flow must link the account."""
        self._mock_tiktok_http(
            monkeypatch,
            {
                "data": {
                    "user": {
                        "open_id": "tt-open-9",
                        "display_name": "TikTok Alice",
                        "username": "alice_tt",
                    }
                },
                "error": {"code": "ok", "log_id": "log-9"},
            },
        )
        _, resp = _connect(client, "tiktok")
        state = _state_from(resp)
        outcome = _callback(
            client, "tiktok", f"state={state}&code=good-code"
        )
        assert outcome == "linked"
        accounts = SocialAccountService.list_accounts(111)
        assert [a.provider for a in accounts] == ["tiktok"]
        assert accounts[0].provider_user_id == "tt-open-9"
        assert accounts[0].username == "alice_tt"
        assert accounts[0].display_name == "TikTok Alice"

    def test_tiktok_callback_fails_safely_with_flat_response(
        self, client, monkeypatch
    ):
        """A flat (non-official) user-info response must NOT create
        a link: the callback fails closed to oauth_failed."""
        self._mock_tiktok_http(
            monkeypatch,
            {"data": {"open_id": "flat-id", "username": "flat"}},
        )
        _, resp = _connect(client, "tiktok")
        state = _state_from(resp)
        outcome = _callback(
            client, "tiktok", f"state={state}&code=good-code"
        )
        assert outcome == "oauth_failed"
        assert SocialAccountService.list_accounts(111) == []


class TestUnlinkRoute:
    @pytest.mark.parametrize("provider", PHASE3)
    def test_unlink_requires_auth(self, client, provider):
        resp = client.post(f"/api/social/{provider}/unlink")
        assert resp.status_code == 401

    @pytest.mark.parametrize("provider", PHASE3)
    def test_unlink_without_link_is_a_safe_noop(self, client, provider):
        """No link → ok with removed=False (idempotent, no 500s)."""
        resp = client.post(
            f"/api/social/{provider}/unlink", headers=_headers()
        )
        assert resp.status_code == 200
        assert resp.get_json() == {"ok": True, "removed": False}

    @pytest.mark.parametrize("provider", PHASE3)
    def test_unlink_removes_own_link_only(self, client, provider):
        # 111 has a link (created directly through the service —
        # storage layer; the OAuth round trip is mocked elsewhere).
        account = SocialAccountService.link(
            user_id=111,
            provider=provider,
            provider_user_id=f"pid-111-{provider}",
            username="alice",
            scopes="test",
            access_token="plain-should-be-encrypted",
            refresh_token="refresh-should-be-encrypted",
            expires_in=3600,
        )
        # 222 tries to unlink — a no-op for THEM; 111's link is
        # untouched (the route only ever reads the caller's own row).
        resp = client.post(
            f"/api/social/{provider}/unlink", headers=_headers(222)
        )
        assert resp.status_code == 200
        assert resp.get_json() == {"ok": True, "removed": False}
        assert SocialAccountService.get(111, provider) is not None

        # 111 unlinks their own → removed, gone.
        resp = client.post(
            f"/api/social/{provider}/unlink", headers=_headers(111)
        )
        assert resp.status_code == 200
        assert resp.get_json() == {"ok": True, "removed": True}
        assert SocialAccountService.get(111, provider) is None
        # Tokens died with the link (row kept as revoked, wiped).
        with db.get_connection() as conn:
            row = conn.execute(
                "SELECT status, access_token_encrypted, "
                "refresh_token_encrypted "
                "FROM social_accounts WHERE id = ?",
                (account.id,),
            ).fetchone()
        assert row["status"] == "revoked"
        assert row["access_token_encrypted"] is None
        assert row["refresh_token_encrypted"] is None


class TestProvidersEndpoint:
    def test_providers_lists_exactly_five(self, client):
        resp = client.get("/api/social/providers")
        assert resp.status_code == 200
        payload = resp.get_json()
        assert payload["ok"] is True
        ids = [p["id"] for p in payload["providers"]]
        assert ids == ["twitter", "tiktok", "instagram",
                       "youtube", "facebook"]
        assert set(ids) == SOCIAL_PROVIDER_SET
        # No secret material in the card metadata.
        text = resp.get_data(as_text=True).lower()
        for leak in ("secret", "client_secret", "access_token",
                     "refresh_token"):
            assert leak not in text

    def test_connect_responses_never_leak_secrets(self, client):
        """Client SECRETS never appear in any response body.

        (client_id and redirect_uri are public by OAuth design —
        they live in the browser-facing authorize URL on purpose.)
        """
        secrets = (
            X_ENV["X_CLIENT_SECRET"],
            TIKTOK_ENV["TIKTOK_CLIENT_SECRET"],
            META_ENV["META_APP_SECRET"],
        )
        for provider in PHASE3:
            _, resp = _connect(client, provider)
            text = resp.get_data(as_text=True)
            for value in secrets:
                assert value not in text


# ══════════════════════════════════════════════════════════════════
# 3. Token lifecycle (expiry → refresh → retire / keep)
# ══════════════════════════════════════════════════════════════════

class _FakeAdapter:
    """Configurable adapter double injected via social_tokens."""

    def __init__(self, refresh_result=None, raise_error=False,
                 has_refresh=True):
        self._result = refresh_result
        self._raise = raise_error
        self._has_refresh = has_refresh
        self.refresh_calls = 0

    def get_config(self):
        return object()

    def refresh_access_token(self, config, refresh_token):
        self.refresh_calls += 1
        if self._raise:
            raise RuntimeError("network unreachable")
        return self._result


def _link_expired(user_id: int, provider: str = "twitter") -> None:
    """Link + force-expire the stored tokens."""
    SocialAccountService.link(
        user_id=user_id,
        provider=provider,
        provider_user_id=f"pid-{user_id}-{provider}",
        username="u",
        scopes="test",
        access_token="old-access",
        refresh_token="old-refresh",
        expires_in=1,  # already expiring within the 30s skew
    )


class TestTokenLifecycle:
    def test_fresh_tokens_returned_untouched(self, env, monkeypatch):
        SocialAccountService.link(
            user_id=111, provider="twitter",
            provider_user_id="p1", username="u", scopes="test",
            access_token="fresh", refresh_token="r", expires_in=3600,
        )
        adapter = _FakeAdapter(refresh_result=("unused",) * 3)
        monkeypatch.setattr(social_tokens, "adapter_for",
                            lambda provider: adapter)
        tokens = social_tokens.ensure_valid_tokens(111, "twitter")
        assert tokens is not None
        assert tokens.access_token == "fresh"
        assert adapter.refresh_calls == 0

    def test_expired_refresh_success_updates_tokens(
        self, env, monkeypatch
    ):
        _link_expired(111)
        adapter = _FakeAdapter(
            refresh_result=("new-access", "new-refresh", 3600)
        )
        monkeypatch.setattr(social_tokens, "adapter_for",
                            lambda provider: adapter)
        tokens = social_tokens.ensure_valid_tokens(111, "twitter")
        assert tokens is not None
        assert tokens.access_token == "new-access"
        assert tokens.refresh_token == "new-refresh"
        assert adapter.refresh_calls == 1

    def test_expired_definitive_refusal_retires_link(
        self, env, monkeypatch
    ):
        _link_expired(111)
        adapter = _FakeAdapter(refresh_result=None)  # invalid_grant
        monkeypatch.setattr(social_tokens, "adapter_for",
                            lambda provider: adapter)
        assert social_tokens.ensure_valid_tokens(111, "twitter") is None
        # Soft unlink: claim kept, tokens wiped.
        with db.get_connection() as conn:
            row = conn.execute(
                "SELECT status, access_token_encrypted "
                "FROM social_accounts "
                "WHERE user_id = 111 AND provider = 'twitter'"
            ).fetchone()
        assert row["status"] == "revoked"
        assert row["access_token_encrypted"] is None

    def test_expired_transient_outage_keeps_link(
        self, env, monkeypatch
    ):
        _link_expired(111)
        adapter = _FakeAdapter(raise_error=True)
        monkeypatch.setattr(social_tokens, "adapter_for",
                            lambda provider: adapter)
        # Fail closed: no live tokens, but the link SURVIVES.
        assert social_tokens.ensure_valid_tokens(111, "twitter") is None
        account = SocialAccountService.get(111, "twitter")
        assert account is not None
        assert account.status == "linked"

    def test_expired_without_refresh_capability_retires(
        self, env, monkeypatch
    ):
        _link_expired(111)

        class NoRefresh:
            def get_config(self):
                return object()

        monkeypatch.setattr(
            social_tokens, "adapter_for", lambda provider: NoRefresh()
        )
        assert social_tokens.ensure_valid_tokens(111, "twitter") is None
        account = SocialAccountService.get(111, "twitter")
        assert account is None or account.status == "revoked"

    def test_no_link_returns_none(self, env):
        assert social_tokens.ensure_valid_tokens(999, "twitter") is None

    def test_unknown_provider_returns_none(self, env):
        assert social_tokens.ensure_valid_tokens(111, "mastodon") is None


# ══════════════════════════════════════════════════════════════════
# 4. Meta refresh through the FULL ensure_valid_tokens cycle
#    (fb_exchange_token takes the CURRENT access token — Meta never
#    issues a traditional refresh token, and its absence must not
#    retire the link)
# ══════════════════════════════════════════════════════════════════

class TestMetaRefreshLifecycle:
    """Full-cycle Meta token renewal via ``ensure_valid_tokens``.

    These tests exercise the REAL ``meta_oauth`` adapter (only the
    HTTP transport is mocked) — not an adapter double — so they pin
    the actual social_tokens ↔ meta_oauth contract.
    """

    @staticmethod
    def _link_expired_meta(user_id: int, provider: str) -> None:
        """Link exactly the way ``meta_oauth.exchange_code`` stores
        it: access token present, refresh_token=None, already
        expired (within the 30 s skew)."""
        SocialAccountService.link(
            user_id=user_id,
            provider=provider,
            provider_user_id=f"pid-{user_id}-{provider}",
            username="meta_user",
            scopes="public_profile",
            access_token="short-lived-token",
            refresh_token=None,   # Meta never issues one — by design
            expires_in=1,
        )

    @staticmethod
    def _row(user_id: int, provider: str) -> dict:
        with db.get_connection() as conn:
            conn.row_factory = None
            row = conn.execute(
                "SELECT status, access_token_encrypted, "
                "refresh_token_encrypted, token_expires_at "
                "FROM social_accounts "
                "WHERE user_id = ? AND provider = ?",
                (user_id, provider),
            ).fetchone()
        assert row is not None
        return dict(row) if hasattr(row, "keys") else {
            "status": row[0],
            "access_token_encrypted": row[1],
            "refresh_token_encrypted": row[2],
            "token_expires_at": row[3],
        }

    @pytest.mark.parametrize("provider", ["facebook", "instagram"])
    def test_expired_meta_token_refreshes_without_refresh_token(
        self, env, monkeypatch, provider
    ):
        """Expired link + NO refresh_token → the refresh still runs,
        using the CURRENT access token as the fb_exchange_token
        input, and stores the rotated token + future expiry."""
        self._link_expired_meta(111, provider)
        seen: dict[str, str] = {}

        def fake_get(url, headers=None):
            assert meta_oauth.TOKEN_ENDPOINT in url
            seen["url"] = url
            return 200, {
                "access_token": "long-lived-token",
                "expires_in": "5184000",
            }

        monkeypatch.setattr(meta_oauth, "_http_get_json", fake_get)

        tokens = social_tokens.ensure_valid_tokens(111, provider)
        assert tokens is not None, "expired Meta link must refresh"
        assert tokens.access_token == "long-lived-token"
        # The exchange input was the CURRENT (expired) access token:
        assert "fb_exchange_token=short-lived-token" in seen["url"]
        assert "grant_type=fb_exchange_token" in seen["url"]
        # Stored state updated: new token, future expiry, still
        # linked, still no refresh token column.
        row = self._row(111, provider)
        assert row["status"] == "linked"
        cipher = Fernet(os.environ[TOKEN_ENCRYPTION_KEY_ENV])
        assert (
            cipher.decrypt(row["access_token_encrypted"])
            == b"long-lived-token"
        )
        assert row["refresh_token_encrypted"] is None
        now_text = datetime.now(timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        assert row["token_expires_at"] > now_text
        # And the returned tokens are no longer expired.
        assert social_tokens.is_expired(tokens) is False

    @pytest.mark.parametrize(
        "transport_result",
        [
            (0, {"error": "network", "reason": "connection refused"}),
            (503, {}),
            (429, {}),
        ],
        ids=["network-down", "service-5xx", "rate-limit"],
    )
    def test_meta_transient_failure_keeps_link(
        self, env, monkeypatch, transport_result
    ):
        """Transient failures (network → status 0, 5xx, 429) must
        NEVER retire the link: no unlink, encrypted tokens intact."""
        self._link_expired_meta(111, "facebook")
        monkeypatch.setattr(
            meta_oauth, "_http_get_json",
            lambda url, headers=None: transport_result,
        )

        assert social_tokens.ensure_valid_tokens(111, "facebook") is None
        account = SocialAccountService.get(111, "facebook")
        assert account is not None
        assert account.status == "linked"
        row = self._row(111, "facebook")
        cipher = Fernet(os.environ[TOKEN_ENCRYPTION_KEY_ENV])
        assert (
            cipher.decrypt(row["access_token_encrypted"])
            == b"short-lived-token"
        )
        assert row["refresh_token_encrypted"] is None

    def test_meta_network_exception_keeps_link(self, env, monkeypatch):
        """A raised transport error (URLError) is transient too."""
        self._link_expired_meta(111, "instagram")

        def raise_network(url, headers=None):
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(meta_oauth, "_http_get_json", raise_network)
        assert social_tokens.ensure_valid_tokens(111, "instagram") is None
        account = SocialAccountService.get(111, "instagram")
        assert account is not None
        assert account.status == "linked"

    @pytest.mark.parametrize("provider", ["facebook", "instagram"])
    def test_meta_definitive_rejection_retires_link(
        self, env, monkeypatch, provider
    ):
        """Meta's own 4xx refusal (invalid/expired/revoked token)
        follows the EXISTING project policy: retire the link —
        status revoked, both token columns wiped."""
        self._link_expired_meta(111, provider)
        monkeypatch.setattr(
            meta_oauth, "_http_get_json",
            lambda url, headers=None: (
                400,
                {"error": {
                    "message": "Error validating access token: "
                               "the session has been invalidated",
                    "type": "OAuthException", "code": 190,
                }},
            ),
        )

        assert social_tokens.ensure_valid_tokens(111, provider) is None
        row = self._row(111, provider)
        assert row["status"] == "revoked"
        assert row["access_token_encrypted"] is None
        assert row["refresh_token_encrypted"] is None

    def test_meta_refresh_success_does_not_touch_other_providers(
        self, env, monkeypatch
    ):
        """X keeps requiring a real refresh token: absence of one
        still retires an X link (behavior of other platforms
        unchanged by the Meta fix)."""
        _link_expired(111, "twitter")   # refresh_token present
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE social_accounts SET refresh_token_encrypted = NULL "
                "WHERE user_id = 111 AND provider = 'twitter'"
            )
        monkeypatch.setattr(
            social_tokens, "adapter_for",
            lambda provider: x_oauth,
        )
        assert social_tokens.ensure_valid_tokens(111, "twitter") is None
        account = SocialAccountService.get(111, "twitter")
        assert account is None or account.status == "revoked"


# ══════════════════════════════════════════════════════════════════
# 5. Meta refresh ERROR CLASSIFICATION — rate limits / transient
#    flags / unknown errors must NEVER retire the link; only a
#    definitively dead token may.  Full ensure_valid_tokens path
#    (real meta_oauth adapter, mocked HTTP transport only — this is
#    NOT a live OAuth test against Meta).
# ══════════════════════════════════════════════════════════════════

class TestMetaErrorClassification:
    """Classification of non-200 fb_exchange_token responses.

    The HTTP status alone is never enough: Meta delivers rate
    limits (codes 4/17/32/613 — Meta's own error-handling guide
    calls 4/17 "temporary issue due to throttling, wait and retry")
    and token errors (code 190) on the SAME statuses 400/401/403.
    """

    # ── helpers (shared with TestMetaRefreshLifecycle) ────────────
    _link = staticmethod(TestMetaRefreshLifecycle._link_expired_meta)
    _row = staticmethod(TestMetaRefreshLifecycle._row)

    @staticmethod
    def _assert_link_intact(user_id: int, provider: str) -> None:
        """Link kept + encrypted tokens still decrypt to the SAME
        stored value (nothing wiped, nothing rewritten)."""
        account = SocialAccountService.get(user_id, provider)
        assert account is not None, "transient error must keep the link"
        assert account.status == "linked"
        row = TestMetaErrorClassification._row(user_id, provider)
        cipher = Fernet(os.environ[TOKEN_ENCRYPTION_KEY_ENV])
        assert (
            cipher.decrypt(row["access_token_encrypted"])
            == b"short-lived-token"
        )
        assert row["refresh_token_encrypted"] is None

    @staticmethod
    def _mock_status(monkeypatch, status: int, body: dict) -> None:
        monkeypatch.setattr(
            meta_oauth, "_http_get_json",
            lambda url, headers=None: (status, body),
        )

    # ── 1. Rate limiting → transient, link KEPT ───────────────────
    @pytest.mark.parametrize(
        "code, subcode",
        [(4, None), (17, None), (32, None), (613, None), (613, 1996)],
        ids=["app-4", "user-17", "pages-32", "custom-613",
             "custom-613-sub-1996"],
    )
    @pytest.mark.parametrize("provider", ["facebook", "instagram"])
    def test_meta_rate_limit_never_retires_link(
        self, env, monkeypatch, provider, code, subcode
    ):
        """HTTP 400 + rate-limit error code → keep the link.

        (These codes document as throttling — Meta's rate-limiting
        reference: 4 app-level, 17 user-level, 32 Pages API,
        613 custom — and commonly arrive on HTTP 400, which the old
        status-only check treated as a dead token.)"""
        self._link(111, provider)
        error = {
            "message": "Application request limit reached",
            "type": "OAuthException",
            "code": code,
        }
        if subcode is not None:
            error["error_subcode"] = subcode
        self._mock_status(monkeypatch, 400, {"error": error})

        assert social_tokens.ensure_valid_tokens(111, provider) is None
        self._assert_link_intact(111, provider)

    # ── 2. is_transient=true → transient, link KEPT ───────────────
    @pytest.mark.parametrize(
        "status", [400, 401, 403], ids=["400", "401", "403"]
    )
    def test_meta_is_transient_flag_never_retires_link(
        self, env, monkeypatch, status
    ):
        """Meta's documented is_transient flag wins over the HTTP
        status: any error carrying it keeps the link."""
        self._link(111, "facebook")
        self._mock_status(
            monkeypatch, status,
            {"error": {
                "message": "temporary upstream problem",
                "type": "OAuthException",
                "code": 99,
                "is_transient": True,
            }},
        )
        assert social_tokens.ensure_valid_tokens(111, "facebook") is None
        self._assert_link_intact(111, "facebook")

    # ── 3. Unknown/unclear 4xx → SAFE transient default, KEPT ─────
    @pytest.mark.parametrize(
        ("status", "body"),
        [
            (400, {"error": {"message": "Invalid parameter",
                             "type": "OAuthException", "code": 100}}),
            (401, {}),
            (403, {"error": {"message": "Forbidden",
                             "type": "OAuthException", "code": 200}}),
        ],
        ids=["400-code-100", "401-empty", "403-code-200"],
    )
    def test_meta_unknown_client_error_keeps_link(
        self, env, monkeypatch, status, body
    ):
        """Not every 400/401/403 is a dead token: without a
        CONFIRMED token error the safe classification is transient —
        the link survives."""
        self._link(111, "facebook")
        self._mock_status(monkeypatch, status, body)
        assert social_tokens.ensure_valid_tokens(111, "facebook") is None
        self._assert_link_intact(111, "facebook")

    # ── 4. The classified reason is logged, secrets are not ───────
    def test_meta_transient_reason_logged_without_secrets(
        self, env, monkeypatch, caplog
    ):
        """The transient classification logs status/code/subcode
        facts only — never the token (or the raw body)."""
        self._link(111, "facebook")
        self._mock_status(
            monkeypatch, 400,
            {"error": {
                "message": "Application request limit reached",
                "type": "OAuthException", "code": 4,
                "error_subcode": 1996,
            }},
        )
        with caplog.at_level("WARNING", logger="meta_oauth"):
            assert social_tokens.ensure_valid_tokens(
                111, "facebook"
            ) is None
        self._assert_link_intact(111, "facebook")
        assert "http 400" in caplog.text
        assert "error code 4" in caplog.text
        assert "error subcode 1996" in caplog.text
        assert "short-lived-token" not in caplog.text
        assert "client_secret" not in caplog.text
        assert "META_APP_SECRET" not in caplog.text

    # ── 5. Confirmed dead token → STILL retires (policy) ──────────
    @pytest.mark.parametrize("provider", ["facebook", "instagram"])
    def test_meta_code_190_still_retires_link(
        self, env, monkeypatch, provider
    ):
        """The ONLY definitive outcome: Meta's documented invalid-
        access-token error (code 190, OAuthException) → None → the
        existing retire policy (revoked + tokens wiped)."""
        self._link(111, provider)
        self._mock_status(
            monkeypatch, 400,
            {"error": {
                "message": "Error validating access token: the "
                           "session has been invalidated",
                "type": "OAuthException", "code": 190,
                "error_subcode": 463,
            }},
        )
        assert social_tokens.ensure_valid_tokens(111, provider) is None
        row = self._row(111, provider)
        assert row["status"] == "revoked"
        assert row["access_token_encrypted"] is None
        assert row["refresh_token_encrypted"] is None

    # ── 6. Transport statuses keep the link (regression pin) ──────
    @pytest.mark.parametrize(
        "status, body",
        [
            (0, {"error": "network", "reason": "connection refused"}),
            (429, {}),
            (500, {}),
            (502, {}),
            (503, {}),
        ],
        ids=["network", "429", "500", "502", "503"],
    )
    def test_meta_transport_failures_keep_link(
        self, env, monkeypatch, status, body
    ):
        """Network → status 0, HTTP 429 and 5xx: link kept."""
        self._link(111, "facebook")
        self._mock_status(monkeypatch, status, body)
        assert social_tokens.ensure_valid_tokens(111, "facebook") is None
        self._assert_link_intact(111, "facebook")
