"""
X (Twitter) OAuth 2.0 adapter (Social Accounts — Phase 3)
=========================================================

Official X OAuth 2.0 (authorization code, CONFIDENTIAL client — the
client secret stays server-side) for linking a user's X identity to
their TaskCoin account.

Flow (identical shape to the YouTube integration):
- ``get_config`` reads X_CLIENT_ID / X_CLIENT_SECRET / X_REDIRECT_URI
  from the environment and FAILS CLOSED when any is missing (the error
  names the variable, never a value)
- single-use, expiring, user-bound ``state`` comes from the shared
  ``oauth_state`` store (namespace ``twitter``)
- ``exchange_code`` trades the code at X's token endpoint
- ``fetch_identity`` resolves ``GET /2/users/me`` → (id, username,
  name) — the stable X user id is the link identity
- ``refresh_access_token`` rotates the access token via
  ``grant_type=refresh_token`` (X issues rotating refresh tokens —
  the NEW refresh token is persisted)
- ``revoke_token`` is best-effort at X's revocation endpoint

Scopes requested: ``users.read offline.access`` — exactly what linking
needs.  Wider scopes (tweet.read, follows.read, …) require X
developer-app permission review; they are deliberately NOT requested.

External calls go through the ``_http_post_form`` / ``_http_get_json``
seams (re-exported from ``oauth_http``) so tests can mock X fully.

Reference (official docs only):
https://docs.x.com/x-api/oauth2/getting-started
https://docs.x.com/x-api/oauth2/token
"""

from __future__ import annotations

import logging
import urllib.parse
from dataclasses import dataclass

from oauth_http import (
    http_get_json as _http_get_json,
    http_post_form as _http_post_form,
    oauth_error_code,
)

logger = logging.getLogger(__name__)

# ── Scopes: minimum for identity linking ──────────────────────────────
X_SCOPE = "users.read offline.access"

# ── Endpoints (public, non-secret) ─────────────────────────────────────
AUTH_ENDPOINT = "https://twitter.com/i/oauth2/authorize"
TOKEN_ENDPOINT = "https://api.twitter.com/2/oauth2/token"
REVOKE_ENDPOINT = "https://api.twitter.com/2/oauth2/revoke"
ME_ENDPOINT = "https://api.twitter.com/2/users/me"

# ── Environment variable names ─────────────────────────────────────────
CLIENT_ID_ENV = "X_CLIENT_ID"
CLIENT_SECRET_ENV = "X_CLIENT_SECRET"
REDIRECT_URI_ENV = "X_REDIRECT_URI"

STATE_NAMESPACE = "twitter"


# ── Errors (never carry token material) ────────────────────────────────
class XOAuthError(Exception):
    """Base error for the X OAuth flow."""


class XConfigError(XOAuthError):
    """Required OAuth configuration is missing from the environment."""


class XAPIError(XOAuthError):
    """The X API call failed or returned no user."""


# ── Configuration ──────────────────────────────────────────────────────
@dataclass(frozen=True)
class OAuthConfig:
    client_id: str
    client_secret: str
    redirect_uri: str


def get_config() -> OAuthConfig:
    """Load OAuth credentials from the environment (fail closed)."""
    import os
    missing = [
        name for name in (CLIENT_ID_ENV, CLIENT_SECRET_ENV, REDIRECT_URI_ENV)
        if not os.environ.get(name, "").strip()
    ]
    if missing:
        raise XConfigError(
            "missing required environment variable(s): " + ", ".join(missing)
        )
    return OAuthConfig(
        client_id=os.environ[CLIENT_ID_ENV].strip(),
        client_secret=os.environ[CLIENT_SECRET_ENV].strip(),
        redirect_uri=os.environ[REDIRECT_URI_ENV].strip(),
    )


# ── Authorization URL ──────────────────────────────────────────────────
def build_authorization_url(
    config: OAuthConfig, state: str, provider: str | None = None
) -> str:
    """Build X's authorization URL (confidential client, no PKCE).

    ``provider`` is part of the shared adapter contract (unused here —
    X has a single scope set).
    """
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": config.client_id,
            "redirect_uri": config.redirect_uri,
            "scope": X_SCOPE,
            "state": state,
        }
    )
    return AUTH_ENDPOINT + "?" + params


# ── Token exchange ─────────────────────────────────────────────────────
@dataclass(frozen=True)
class OAuthGrant:
    access_token: str
    refresh_token: str | None
    expires_in: int | None
    scopes: str


def exchange_code(config: OAuthConfig, code: str) -> OAuthGrant:
    """Exchange the authorization code for tokens."""
    if not code:
        raise XOAuthError("authorization code is missing")
    status, body = _http_post_form(
        TOKEN_ENDPOINT,
        {
            "code": code,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "redirect_uri": config.redirect_uri,
            "grant_type": "authorization_code",
        },
    )
    access_token = body.get("access_token")
    if status != 200 or not access_token:
        raise XOAuthError(
            f"token exchange failed ({oauth_error_code(body)})"
        )
    raw_expires = body.get("expires_in")
    try:
        expires_in = int(raw_expires) if raw_expires is not None else None
    except (TypeError, ValueError):
        expires_in = None
    return OAuthGrant(
        access_token=access_token,
        refresh_token=body.get("refresh_token") or None,
        expires_in=expires_in,
        scopes=body.get("scope") or X_SCOPE,
    )


def refresh_access_token(
    config: OAuthConfig, refresh_token: str
) -> tuple[str, str | None, int | None] | None:
    """Rotate the access token; None when X refuses (revoked/expired)."""
    if not refresh_token:
        return None
    status, body = _http_post_form(
        TOKEN_ENDPOINT,
        {
            "refresh_token": refresh_token,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "grant_type": "refresh_token",
        },
    )
    access_token = body.get("access_token")
    if status != 200 or not access_token:
        return None
    raw_expires = body.get("expires_in")
    try:
        expires_in = int(raw_expires) if raw_expires is not None else None
    except (TypeError, ValueError):
        expires_in = None
    # X rotates refresh tokens: keep the NEW one when issued.
    return (
        access_token,
        body.get("refresh_token") or refresh_token,
        expires_in,
    )


# ── Authenticated user lookup ──────────────────────────────────────────
def fetch_identity(
    access_token: str, provider: str | None = None
) -> tuple[str, str | None, str | None]:
    """Resolve the authenticated X user → (id, username, name)."""
    if not access_token:
        raise XAPIError("access token is required for user lookup")
    status, body = _http_get_json(
        ME_ENDPOINT + "?user.fields=id,name,username",
        {"Authorization": "Bearer " + access_token},
    )
    if status != 200:
        raise XAPIError(f"user lookup failed (http {status})")
    data = body.get("data") or {}
    user_id = data.get("id")
    if not user_id:
        raise XAPIError("X response did not include a user id")
    return (
        str(user_id),
        data.get("username") or None,
        data.get("name") or None,
    )


# ── Best-effort revocation ─────────────────────────────────────────────
def revoke_token(token: str) -> bool:
    """Best-effort token revocation; never raises, never logs the token.

    Loads the (non-secret) client id from the environment like every
    other call — a missing configuration simply makes revocation a
    no-op (the local link removal still proceeds).
    """
    if not token:
        return False
    try:
        config = get_config()
        status, _body = _http_post_form(
            REVOKE_ENDPOINT,
            {
                "token": token,
                "token_type_hint": "access_token",
                "client_id": config.client_id,
                "client_secret": config.client_secret,
            },
        )
        return status == 200
    except Exception:  # pragma: no cover - best effort only
        return False
