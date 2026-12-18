"""
Social token lifecycle (Social Accounts — Phase 2)
==================================================

The ONE place that decides whether a stored OAuth token is still
usable, rotates it through the provider's refresh flow when it is not,
and retires the link when the platform says no.

Flow (``ensure_valid_tokens(user_id, provider)``):

    load decrypted tokens ── no link ──────────────► None
          │
          ├─ not expired (30 s skew) ──────────────► tokens
          │
          └─ expired
                ├─ provider refreshes (refresh token present, or the
                │   platform's refresh input IS the current access
                │   token — Meta's fb_exchange_token, no traditional
                │   refresh token exists)
                │     ├─ success ► re-encrypt + store ► tokens
                │     ├─ transient failure ► keep link ► None
                │     └─ definitive refusal ► retire (revoked) ► None
                └─ no refresh flow ► retire the link ► None

Rules:
- token material never reaches a log line, an API response or an
  exception message — only provider/status facts are logged
- a dead refresh (revoked permissions, rotated refresh token, provider
  rejection) flips the row to ``revoked`` and wipes BOTH token
  columns: the UI then shows «غير مرتبط» and the worker must re-link
  (the same state a manual unlink produces — one vocabulary)
- an expired link whose provider cannot refresh is NOT silently
  treated as valid: identity links survive for display, but any code
  that needs a live token calls this function and gets None
- ``SocialAccountService.unlink`` (existing soft-unlink semantics:
  the claim row survives so the account cannot be re-farmed by
  another Telegram user) does the retiring — no new table, no new
  status vocabulary
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from social_accounts import OAuthTokens, SocialAccountService
from social_providers import adapter_for, is_social_provider

logger = logging.getLogger(__name__)

# A token that expires within this window is treated as already dead
# (network latency + clock skew must not let a stale token escape).
_EXPIRY_SKEW = timedelta(seconds=30)


class TokenRefreshError(Exception):
    """The provider refused to refresh; the link must be retired."""


def _parse_expiry(expires_at: str | None) -> datetime | None:
    """Parse the stored UTC timestamp (SQLite format), or None."""
    if not expires_at:
        return None
    try:
        return datetime.strptime(expires_at, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def is_expired(tokens: OAuthTokens, now: datetime | None = None) -> bool:
    """True when the stored access token is expired (30 s skew).

    A missing/unknown expiry stamp is treated as NOT expired: those
    are link-time identity tokens issued without a lifetime, and the
    provider API remains the final authority (a rejection there flows
    through the refresh/retire path on the next live call).
    """
    expiry = _parse_expiry(tokens.expires_at)
    if expiry is None:
        return False
    return (now or datetime.now(timezone.utc)) + _EXPIRY_SKEW >= expiry


def ensure_valid_tokens(user_id: int, provider: str) -> OAuthTokens | None:
    """Return live tokens for the caller's link, refreshing if needed.

    Returns:
        OAuthTokens when a valid (possibly refreshed) token exists,
        None when there is no link, the link was retired, or the
        platform refused the refresh.

    Never raises for expected conditions; never logs token material.
    """
    if not is_social_provider(provider):
        return None
    try:
        tokens = SocialAccountService.load_tokens(user_id, provider)
    except Exception:
        # Decryption/config failure fails closed: no live tokens.
        logger.error(
            "Token load failed (fail closed): provider=%s user=%s",
            provider, user_id,
        )
        return None
    if tokens is None:
        return None
    if not is_expired(tokens):
        return tokens

    # ── Expired: try the provider's refresh flow ──────────────────────
    adapter = adapter_for(provider)
    refresh = getattr(adapter, "refresh_access_token", None)
    if refresh is None:
        _retire(user_id, provider, reason="expired_without_refresh")
        return None

    if tokens.refresh_token:
        # Standard OAuth: rotate via the stored refresh token
        # (X, TikTok, YouTube).
        refresh_input = tokens.refresh_token
    elif (
        getattr(adapter, "REFRESH_INPUT_IS_ACCESS_TOKEN", False)
        and tokens.access_token
    ):
        # Meta-style refresh (fb_exchange_token): the CURRENT access
        # token IS the exchange input — these platforms never issue
        # a traditional refresh token, so its absence must not
        # retire the link.
        refresh_input = tokens.access_token
    else:
        _retire(user_id, provider, reason="expired_without_refresh")
        return None

    try:
        config = adapter.get_config()
        rotated = refresh(config, refresh_input)
    except Exception:
        # Config missing or provider unreachable: fail closed WITHOUT
        # retiring (a transient outage must not unlink the account).
        logger.error(
            "Token refresh unavailable (kept link): provider=%s user=%s",
            provider, user_id,
        )
        return None
    if rotated is None:
        # Definitive refusal (invalid_grant / revoked permissions /
        # Meta's 4xx): the refresh input is dead — retire the link.
        _retire(user_id, provider, reason="refresh_rejected")
        return None

    access_token, new_refresh, expires_in = rotated
    try:
        stored = SocialAccountService.store_refreshed_tokens(
            user_id, provider, access_token, new_refresh, expires_in
        )
    except Exception:
        logger.error(
            "Refreshed tokens could not be stored: provider=%s user=%s",
            provider, user_id,
        )
        return None
    if not stored:
        return None
    logger.info(
        "Access token refreshed: provider=%s user=%s", provider, user_id
    )
    return SocialAccountService.load_tokens(user_id, provider)


def _retire(user_id: int, provider: str, reason: str) -> None:
    """Retire a link whose token can no longer be refreshed.

    Uses the existing soft-unlink path (status → revoked, tokens
    wiped, claim row kept).  Logged WITHOUT any token material.
    """
    removed = SocialAccountService.unlink(user_id, provider)
    logger.info(
        "Social link retired (%s): provider=%s user=%s removed=%s",
        reason, provider, user_id, removed,
    )
