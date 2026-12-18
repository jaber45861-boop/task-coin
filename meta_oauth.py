"""
Meta OAuth adapter — Facebook + Instagram (Social Accounts — Phase 3)
=====================================================================

ONE Meta app powers BOTH Facebook and Instagram links (the official
Meta architecture: Instagram's API is reached through the Facebook
Login identity).

Facebook link
    ``GET /v21.0/dialog/oauth`` (scope ``public_profile``)
    → token → ``GET /v21.0/me?fields=id,name`` → (id, None, name).
    Facebook no longer issues public usernames — ``username`` is
    legitimately None.

Instagram link (PROFESSIONAL accounts only — documented honestly)
    Same Facebook Login with
    ``public_profile pages_show_list instagram_basic``.
    After the token exchange the adapter resolves the caller's Pages
    (``GET /me/accounts?fields=id,name,instagram_business_account…``)
    and takes the FIRST page that exposes an
    ``instagram_business_account`` → (ig id, username, None).

    ⚠ A personal (non-professional) Instagram profile has no
    ``instagram_business_account`` anywhere in the Graph response —
    the adapter then raises ``MetaAPIError`` with the stable code
    ``instagram_professional_required`` so the UI can show the real
    requirement.  The system NEVER claims to link personal profiles.

Token lifecycle
    Meta issues short-lived user tokens; there is no rolling refresh
    endpoint.  ``refresh_access_token`` performs Meta's official
    long-lived exchange (``grant_type=fb_exchange_token``) — when Meta
    refuses it, the token layer retires the link honestly.

Revocation
    ``DELETE /me/permissions`` (with the user token) revokes the
    app's entire grant for that user — Meta's documented revocation.

Environment: META_APP_ID / META_APP_SECRET / META_REDIRECT_URI
(one redirect URI serving both providers' callbacks).

Reference (official docs only):
https://developers.facebook.com/docs/facebook-login
https://developers.facebook.com/docs/graph-api/reference/user
https://developers.facebook.com/docs/instagram-api/getting-started
https://developers.facebook.com/docs/graph-api/reference/user/permissions/
"""

from __future__ import annotations

import logging
import urllib.parse
from dataclasses import dataclass

from oauth_http import (
    http_delete as _http_delete,
    http_get_json as _http_get_json,
    oauth_error_code,
)

logger = logging.getLogger(__name__)

# ── Scopes per provider ────────────────────────────────────────────────
FACEBOOK_SCOPE = "public_profile"
INSTAGRAM_SCOPE = "public_profile pages_show_list instagram_basic"

# ── Endpoints (public, non-secret) ─────────────────────────────────────
GRAPH_BASE = "https://graph.facebook.com/v21.0"
AUTH_ENDPOINT = "https://www.facebook.com/v21.0/dialog/oauth"
TOKEN_ENDPOINT = GRAPH_BASE + "/oauth/access_token"
ME_ENDPOINT = GRAPH_BASE + "/me"
PAGES_ENDPOINT = GRAPH_BASE + "/me/accounts"
PERMISSIONS_REVOKE_ENDPOINT = GRAPH_BASE + "/me/permissions"

# ── Environment variable names ─────────────────────────────────────────
APP_ID_ENV = "META_APP_ID"
APP_SECRET_ENV = "META_APP_SECRET"
REDIRECT_URI_ENV = "META_REDIRECT_URI"

# Both providers share the same state namespace per provider id (the
# shared store namespaces them separately: "facebook" / "instagram").
STATE_NAMESPACE_FACEBOOK = "facebook"
STATE_NAMESPACE_INSTAGRAM = "instagram"

# Stable outcome code for "no professional Instagram account linked".
IG_PROFESSIONAL_REQUIRED = "instagram_professional_required"

# Contract with ``social_tokens.ensure_valid_tokens``: Meta has NO
# rolling refresh token — the refresh call must receive the CURRENT
# access token as its input (fb_exchange_token).  The token layer
# therefore must not require ``refresh_token`` before attempting a
# Meta refresh, and its absence must never retire the link.
REFRESH_INPUT_IS_ACCESS_TOKEN = True

# ── Refresh failure classification ─────────────────────────────────────
# Documented Meta Graph API rate-limit error codes (rate-limiting
# reference + error-handling guide): 4 = app-level limit, 17 =
# user-level limit, 32 = Pages API limit, 613 = custom limit — the
# guide calls 4/17 "temporary issue due to throttling: wait and
# retry".  Meta documents NO fixed HTTP status for them (they
# commonly arrive on 400), so they are transient by CODE, never by
# status alone.
RATE_LIMIT_ERROR_CODES = frozenset({4, 17, 32, 613})
# Code 190 ("Error validating access token", OAuthException): the
# token itself is invalid/expired/revoked — the ONE confirmed
# definitive outcome (→ None → the token layer's retire policy).
DEFINITIVE_TOKEN_ERROR_CODES = frozenset({190})


def _error_object(body) -> dict | None:
    """The nested Meta ``error`` dict, or None (never raises).

    Transport-level failures use a TOP-LEVEL string error
    (``{"error": "network"}``) — that is not a Meta error object.
    """
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return error
    return None


def _error_int(error: dict, key: str) -> int | None:
    """Integer error field (code/error_subcode), defensively parsed."""
    value = error.get(key)
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def classify_refresh_failure(status: int, body) -> tuple[bool, str]:
    """Classify a non-200 ``fb_exchange_token`` response.

    Returns ``(definitive, reason)``:

    - ``definitive=True`` → Meta DEFINITIVELY refuses the token
      (documented invalid/expired/revoked token error) → caller
      returns ``None`` → the token layer retires the link under the
      existing policy.
    - ``definitive=False`` → transient or UNCLASSIFIED → caller
      RAISES → the token layer keeps the link and its encrypted
      tokens (its ``except`` path never unlinks).

    The HTTP status alone is NEVER sufficient: rate limits and dead
    tokens share statuses 400/401/403.  Decision order:

      1. ``error.is_transient=true`` → transient (documented flag)
      2. rate-limit codes {4, 17, 32, 613} → transient
      3. transport/service: status 0 (network), 429, 5xx → transient
      4. code 190 → definitive (dead token)
      5. anything else (unknown codes, missing/odd bodies) → SAFE
         transient default: an unclear case never deletes a link

    ``reason`` carries only status/code/subcode/type facts — never
    token material, credentials or the raw response body.
    """
    error = _error_object(body)
    code = _error_int(error, "code") if error else None
    subcode = _error_int(error, "error_subcode") if error else None
    error_type = error.get("type") if error else None
    if not isinstance(error_type, str) or not error_type:
        error_type = None

    parts = [f"http {status}"]
    if code is not None:
        parts.append(f"error code {code}")
    if subcode is not None:
        parts.append(f"error subcode {subcode}")
    if error_type:
        parts.append(error_type)
    reason = ", ".join(parts)

    if error is not None and error.get("is_transient") is True:
        return False, reason + " [is_transient]"
    if code in RATE_LIMIT_ERROR_CODES:
        return False, reason + " [rate limit]"
    if status == 0 or status == 429 or status >= 500:
        return False, reason + " [transport/service]"
    if code in DEFINITIVE_TOKEN_ERROR_CODES:
        return True, reason + " [invalid token]"
    return False, reason + " [unclassified: kept safe]"


# ── Errors (never carry token material) ────────────────────────────────
class MetaOAuthError(Exception):
    """Base error for the Meta OAuth flow."""


class MetaConfigError(MetaOAuthError):
    """Required OAuth configuration is missing from the environment."""


class MetaAPIError(MetaOAuthError):
    """The Graph API call failed; ``code`` is a stable reason code."""

    def __init__(self, message: str, code: str = "api_error") -> None:
        super().__init__(message)
        self.code = code


# ── Configuration ──────────────────────────────────────────────────────
@dataclass(frozen=True)
class OAuthConfig:
    app_id: str
    app_secret: str
    redirect_uri: str


def get_config() -> OAuthConfig:
    """Load OAuth credentials from the environment (fail closed)."""
    import os
    missing = [
        name for name in (APP_ID_ENV, APP_SECRET_ENV, REDIRECT_URI_ENV)
        if not os.environ.get(name, "").strip()
    ]
    if missing:
        raise MetaConfigError(
            "missing required environment variable(s): " + ", ".join(missing)
        )
    return OAuthConfig(
        app_id=os.environ[APP_ID_ENV].strip(),
        app_secret=os.environ[APP_SECRET_ENV].strip(),
        redirect_uri=os.environ[REDIRECT_URI_ENV].strip(),
    )


# ── Authorization URL ──────────────────────────────────────────────────
def _scope_for(provider: str | None) -> str:
    if provider == "instagram":
        return INSTAGRAM_SCOPE
    return FACEBOOK_SCOPE


def build_authorization_url(
    config: OAuthConfig, state: str, provider: str | None = None
) -> str:
    """Build Facebook Login's authorization URL for ``provider``."""
    params = urllib.parse.urlencode(
        {
            "client_id": config.app_id,
            "redirect_uri": config.redirect_uri,
            "scope": _scope_for(provider),
            "response_type": "code",
            "state": state,
        }
    )
    return AUTH_ENDPOINT + "?" + params


# ── Token exchange ─────────────────────────────────────────────────────
@dataclass(frozen=True)
class OAuthGrant:
    access_token: str
    refresh_token: None      # Meta issues no refresh tokens (documented)
    expires_in: int | None
    scopes: str


def exchange_code(config: OAuthConfig, code: str) -> OAuthGrant:
    """Exchange the authorization code for a (short-lived) user token."""
    if not code:
        raise MetaOAuthError("authorization code is missing")
    query = urllib.parse.urlencode(
        {
            "client_id": config.app_id,
            "redirect_uri": config.redirect_uri,
            "client_secret": config.app_secret,
            "code": code,
        }
    )
    status, body = _http_get_json(TOKEN_ENDPOINT + "?" + query)
    access_token = body.get("access_token")
    if status != 200 or not access_token:
        raise MetaOAuthError(
            f"token exchange failed ({oauth_error_code(body)})"
        )
    raw_expires = body.get("expires_in")
    try:
        expires_in = int(raw_expires) if raw_expires is not None else None
    except (TypeError, ValueError):
        expires_in = None
    return OAuthGrant(
        access_token=access_token,
        refresh_token=None,
        expires_in=expires_in,
        scopes=_scope_for(None),
    )


def refresh_access_token(
    config: OAuthConfig, refresh_token: str
) -> tuple[str, None, int | None] | None:
    """Meta's official long-lived exchange (fb_exchange_token).

    ``refresh_token`` here carries the CURRENT short/long-lived user
    token (Meta has no rolling refresh; ``social_tokens`` passes the
    stored access token via ``REFRESH_INPUT_IS_ACCESS_TOKEN``).

    Outcome mapping (so transient trouble never retires a link):
    - 200 + access token → ``(access, None, expires_in)``
    - CONFIRMED dead token (documented error code 190) → ``None``:
      the token layer retires the link under the existing policy
    - rate limits (4/17/32/613), ``is_transient=true``, network
      (status 0), 429, 5xx, and any UNCLASSIFIED error → RAISES:
      a transient failure the token layer keeps the link for (its
      ``except`` path never unlinks).  The classification inspects
      ``error.code``/``error_subcode``/``is_transient`` in the
      response body — never the HTTP status alone.
    """
    if not refresh_token:
        return None
    query = urllib.parse.urlencode(
        {
            "grant_type": "fb_exchange_token",
            "client_id": config.app_id,
            "client_secret": config.app_secret,
            "fb_exchange_token": refresh_token,
        }
    )
    status, body = _http_get_json(TOKEN_ENDPOINT + "?" + query)
    if status == 200:
        access_token = (
            body.get("access_token") if isinstance(body, dict) else None
        )
        if not access_token:
            # 200 without a token: unexpected response — transient.
            raise MetaAPIError("Meta exchange returned no access token")
        raw_expires = body.get("expires_in")
        try:
            expires_in = int(raw_expires) if raw_expires is not None else None
        except (TypeError, ValueError):
            expires_in = None
        return (access_token, None, expires_in)

    # Non-200: classify from the Meta error BODY + status together
    # (status alone can't tell a rate limit from a dead token).
    definitive, reason = classify_refresh_failure(status, body)
    if definitive:
        # Meta confirmed the TOKEN itself is dead → None → the
        # token layer retires the link (existing policy).
        logger.info("Meta refresh refused (definitive): %s", reason)
        return None
    # Transient or unclassified: log the classified reason (status/
    # code/subcode/type facts only — never token material) and RAISE
    # so the token layer keeps the link for a later retry.
    logger.warning("Meta refresh transient (link kept): %s", reason)
    raise MetaAPIError(f"Meta token exchange failed ({reason})")


# ── Authenticated identity lookup ──────────────────────────────────────
def fetch_identity(
    access_token: str, provider: str | None = None
) -> tuple[str, str | None, str | None]:
    """Resolve the authenticated identity for ``provider``.

    - facebook → (fb user id, None, name)
    - instagram → (ig business account id, username, None) via the
      caller's Pages; raises MetaAPIError(code=
      ``instagram_professional_required``) when no professional
      Instagram account is connected.
    """
    if not access_token:
        raise MetaAPIError("access token is required for identity lookup")
    if provider == "instagram":
        return _fetch_instagram_identity(access_token)
    return _fetch_facebook_identity(access_token)


def _fetch_facebook_identity(access_token: str) -> tuple[str, None, str]:
    query = urllib.parse.urlencode({"fields": "id,name"})
    status, body = _http_get_json(
        ME_ENDPOINT + "?" + query,
        {"Authorization": "Bearer " + access_token},
    )
    if status != 200:
        raise MetaAPIError(f"user lookup failed (http {status})")
    user_id = body.get("id")
    if not user_id:
        raise MetaAPIError("Facebook response did not include a user id")
    return (str(user_id), None, body.get("name") or None)


def _fetch_instagram_identity(
    access_token: str,
) -> tuple[str, str | None, None]:
    query = urllib.parse.urlencode(
        {
            "fields": "instagram_business_account{id,username}",
            "limit": "50",
        }
    )
    status, body = _http_get_json(
        PAGES_ENDPOINT + "?" + query,
        {"Authorization": "Bearer " + access_token},
    )
    if status != 200:
        raise MetaAPIError(f"pages lookup failed (http {status})")
    for page in body.get("data") or []:
        ig = (page or {}).get("instagram_business_account") or {}
        ig_id = ig.get("id")
        if ig_id:
            return (str(ig_id), ig.get("username") or None, None)
    # Personal profile or no Page linked to a professional account.
    raise MetaAPIError(
        "no professional Instagram account is linked to this "
        "Facebook account",
        code=IG_PROFESSIONAL_REQUIRED,
    )


# ── Revocation ─────────────────────────────────────────────────────────
def revoke_token(token: str) -> bool:
    """Revoke the app's entire grant for this user (Meta's official
    revocation).  Best-effort; never raises, never logs the token."""
    if not token:
        return False
    try:
        status, body = _http_delete(
            PERMISSIONS_REVOKE_ENDPOINT,
            {"Authorization": "Bearer " + token},
        )
        if status == 200:
            return bool(body.get("success", True))
        return False
    except Exception:  # pragma: no cover - best effort only
        return False
