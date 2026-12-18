"""
TikTok OAuth 2.0 adapter (Social Accounts — Phase 3)
====================================================

Official TikTok for Developers OAuth 2.0 for linking a user's TikTok
identity to their TaskCoin account.

Flow (same shape as the YouTube/X integrations):
- ``get_config`` reads TIKTOK_CLIENT_KEY / TIKTOK_CLIENT_SECRET /
  TIKTOK_REDIRECT_URI and FAILS CLOSED when any is missing (TikTok
  calls its client identifier ``client_key`` — the env name mirrors
  the platform's vocabulary)
- single-use, expiring, user-bound ``state`` from the shared
  ``oauth_state`` store (namespace ``tiktok``)
- ``exchange_code`` trades the code at TikTok's token endpoint
- ``fetch_identity`` resolves ``GET /v2/user/info`` →
  (open_id, username, display_name) reading the OFFICIAL nested
  ``data.user`` object — any other shape fails the lookup instead
  of linking (``open_id`` is the link identity; NOTE: TikTok
  ``open_id`` is scoped per developer app;
  the database's (provider, provider_user_id) uniqueness therefore
  holds PER APP — documented in docs/social_oauth_setup.md)
- ``refresh_access_token`` rotates via ``grant_type=refresh_token``
- ``revoke_token``: TikTok exposes no public user-token revocation
  endpoint — documented as unsupported (returns False; the local link
  removal still wipes the stored tokens)

Scope: ``user.info.basic`` only — reading followers/comments requires
additional TikTok app review and is deliberately NOT requested.

Reference (official docs only):
https://developers.tiktok.com/doc/login-kit-web/
https://developers.tiktok.com/doc/access-token-refresh-web/
https://developers.tiktok.com/doc/user-info-get-open-id-username/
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

# ── Scope: minimum for identity linking ────────────────────────────────
TIKTOK_SCOPE = "user.info.basic"

# ── Endpoints (public, non-secret) ─────────────────────────────────────
AUTH_ENDPOINT = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_ENDPOINT = "https://open.tiktokapis.com/v2/oauth/token/"
USER_INFO_ENDPOINT = "https://open.tiktokapis.com/v2/user/info/"

# ── Environment variable names ─────────────────────────────────────────
CLIENT_KEY_ENV = "TIKTOK_CLIENT_KEY"
CLIENT_SECRET_ENV = "TIKTOK_CLIENT_SECRET"
REDIRECT_URI_ENV = "TIKTOK_REDIRECT_URI"

STATE_NAMESPACE = "tiktok"


# ── Errors (never carry token material) ────────────────────────────────
class TikTokOAuthError(Exception):
    """Base error for the TikTok OAuth flow."""


class TikTokConfigError(TikTokOAuthError):
    """Required OAuth configuration is missing from the environment."""


class TikTokAPIError(TikTokOAuthError):
    """The TikTok API call failed or returned no user."""


# ── Configuration ──────────────────────────────────────────────────────
@dataclass(frozen=True)
class OAuthConfig:
    client_key: str
    client_secret: str
    redirect_uri: str


def get_config() -> OAuthConfig:
    """Load OAuth credentials from the environment (fail closed)."""
    import os
    missing = [
        name for name in (CLIENT_KEY_ENV, CLIENT_SECRET_ENV, REDIRECT_URI_ENV)
        if not os.environ.get(name, "").strip()
    ]
    if missing:
        raise TikTokConfigError(
            "missing required environment variable(s): " + ", ".join(missing)
        )
    return OAuthConfig(
        client_key=os.environ[CLIENT_KEY_ENV].strip(),
        client_secret=os.environ[CLIENT_SECRET_ENV].strip(),
        redirect_uri=os.environ[REDIRECT_URI_ENV].strip(),
    )


# ── Authorization URL ──────────────────────────────────────────────────
def build_authorization_url(
    config: OAuthConfig, state: str, provider: str | None = None
) -> str:
    """Build TikTok's authorization URL.

    ``provider`` is part of the shared adapter contract (unused here —
    TikTok has a single scope set).
    """
    params = urllib.parse.urlencode(
        {
            "client_key": config.client_key,
            "scope": TIKTOK_SCOPE,
            "response_type": "code",
            "redirect_uri": config.redirect_uri,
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


def _grant_from_body(body: dict, fallback_scope: str) -> OAuthGrant:
    raw_expires = body.get("expires_in")
    try:
        expires_in = int(raw_expires) if raw_expires is not None else None
    except (TypeError, ValueError):
        expires_in = None
    return OAuthGrant(
        access_token=body["access_token"],
        refresh_token=body.get("refresh_token") or None,
        expires_in=expires_in,
        scopes=body.get("scope") or fallback_scope,
    )


def exchange_code(config: OAuthConfig, code: str) -> OAuthGrant:
    """Exchange the authorization code for tokens."""
    if not code:
        raise TikTokOAuthError("authorization code is missing")
    status, body = _http_post_form(
        TOKEN_ENDPOINT,
        {
            "client_key": config.client_key,
            "client_secret": config.client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": config.redirect_uri,
        },
    )
    access_token = body.get("access_token")
    if status != 200 or not access_token:
        raise TikTokOAuthError(
            f"token exchange failed ({oauth_error_code(body)})"
        )
    return _grant_from_body(body, TIKTOK_SCOPE)


def refresh_access_token(
    config: OAuthConfig, refresh_token: str
) -> tuple[str, str | None, int | None] | None:
    """Rotate the access token; None when TikTok refuses."""
    if not refresh_token:
        return None
    status, body = _http_post_form(
        TOKEN_ENDPOINT,
        {
            "client_key": config.client_key,
            "client_secret": config.client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    access_token = body.get("access_token")
    if status != 200 or not access_token:
        return None
    grant = _grant_from_body(body, TIKTOK_SCOPE)
    return (
        grant.access_token,
        grant.refresh_token or refresh_token,
        grant.expires_in,
    )


# ── Authenticated user lookup ──────────────────────────────────────────
def fetch_identity(
    access_token: str, provider: str | None = None
) -> tuple[str, str | None, str | None]:
    """Resolve the authenticated TikTok user → (open_id, username, name).

    The official User Info response nests every profile field under
    ``data.user`` inside the standard envelope::

        {"data": {"user": {"open_id": "...", "username": "...",
                           "display_name": "..."}},
         "error": {"code": "ok", ...}}

    Any other shape (flat fields, missing/null ``data``, a
    non-object ``user``, or an empty/missing ``open_id``) is treated
    as a FAILED lookup: ``TikTokAPIError`` is raised so no identity
    — and therefore no link — can ever be created from an
    unverified response.
    """
    if not access_token:
        raise TikTokAPIError("access token is required for user lookup")
    query = urllib.parse.urlencode(
        {"fields": "open_id,display_name,username"}
    )
    status, body = _http_get_json(
        USER_INFO_ENDPOINT + "?" + query,
        {"Authorization": "Bearer " + access_token},
    )
    if status != 200:
        raise TikTokAPIError(f"user lookup failed (http {status})")
    if not isinstance(body, dict):
        raise TikTokAPIError(
            "TikTok user lookup returned a non-object response"
        )
    data = body.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict):
        raise TikTokAPIError("TikTok response did not include data.user")
    open_id = user.get("open_id")
    if not isinstance(open_id, (str, int)) or not str(open_id):
        raise TikTokAPIError(
            "TikTok user object did not include an open_id"
        )
    username = user.get("username")
    display_name = user.get("display_name")
    return (
        str(open_id),
        username if isinstance(username, str) and username else None,
        display_name
        if isinstance(display_name, str) and display_name
        else None,
    )


# ── Revocation ─────────────────────────────────────────────────────────
def revoke_token(token: str) -> bool:
    """TikTok exposes no public user-token revocation endpoint.

    Returns False (documented limitation): the local link removal
    still wipes the encrypted tokens, and any later API call with the
    dead token fails server-side.
    """
    return False
