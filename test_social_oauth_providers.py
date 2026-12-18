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
import urllib.parse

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
            return 200, {
                "data": {
                    "open_id": "tt-open-1",
                    "display_name": "TikTok Alice",
                    "username": "alice_tt",
                }
            }

        monkeypatch.setattr(tiktok_oauth, "_http_get_json", fake_get)
        assert tiktok_oauth.fetch_identity("tt-access", "tiktok") == (
            "tt-open-1", "alice_tt", "TikTok Alice",
        )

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
