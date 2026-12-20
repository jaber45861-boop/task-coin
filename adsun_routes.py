"""
Adsun Mini App routes (ad request + Reward URL callback)
========================================================

Two endpoints on the single production application:

- ``POST /api/adsun/request`` — the "شاهد إعلان" button.  Identity
  comes ONLY from the verified Telegram initData header (the same
  ``miniapp_auth.validate_init_data`` HMAC every other blueprint
  uses); the request body is never trusted for identity, so a user
  can never request an ad for someone else's Telegram id.  The
  server fetches the ad from Adsun and waits for the bot to deliver
  it to the caller's private chat, then answers with a stable error
  code + Arabic message the UI maps to its four states.
- ``GET /api/adsun/reward`` — Adsun's server-side Reward URL.  No
  initData (Adsun is not in the Mini App): verification is the
  shared ``key`` secret + block + timestamp inside
  ``adsun_service.parse_reward_callback``, and the credit happens
  only through ``adsun_service.grant_reward`` (atomic, deduped).
  Rejections answer with a code only — never the secret, never the
  presented key, never stack traces.

The route layer holds no business rules: it authenticates, maps
typed service errors to safe responses, and nothing else.
"""

from __future__ import annotations

import logging
import os

from flask import Blueprint, jsonify, request

import adsun_service
import db
import miniapp_auth

logger = logging.getLogger(__name__)

adsun_bp = Blueprint("adsun", __name__)

INIT_DATA_HEADER = "X-Telegram-Init-Data"
INIT_DATA_QUERY = "initData"

_MSG_UNAUTHENTICATED = "افتح التطبيق من تيليجرام أولاً"
_MSG_NO_AD = "الإعلان غير متاح حالياً"
_MSG_SENT = "تم إرسال الإعلان — افتح محادثة البوت لمشاهدته"
_MSG_SERVICE = "خطأ في الخدمة، حاول لاحقاً"
_MSG_SEND_FAILED = (
    "تعذر إرسال الإعلان — تأكد أنك فتحت محادثة البوت أولاً"
)
_MSG_COOLDOWN = "انتظر قليلاً قبل طلب إعلان جديد"


# ── Auth (identical HMAC contract as the tasks blueprint) ───────────


def _get_init_data() -> str | None:
    value = request.headers.get(INIT_DATA_HEADER)
    if value:
        return value
    value = request.args.get(INIT_DATA_QUERY)
    if value:
        return value
    return None


def _authenticate() -> dict | None:
    """Verify the Mini App user; ``None`` when untrusted."""
    init_data = _get_init_data()
    if not init_data:
        return None
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not bot_token:
        logger.error("TELEGRAM_BOT_TOKEN not configured")
        return None
    is_valid, user, _error = miniapp_auth.validate_init_data(
        init_data, bot_token
    )
    if not is_valid or not user:
        logger.info("Adsun endpoint rejected unauthenticated request")
        return None
    return user


def _ensure_user(user: dict) -> int:
    """Make sure the verified Telegram user exists as a users row."""
    user_id = int(user["user_id"])
    if db.get_user(user_id) is None:
        db.register_user(
            user_id=user_id,
            username=user.get("username"),
            first_name=user.get("first_name"),
            referred_by=None,
        )
    return user_id


def _error(code: str, message: str, http_status: int):
    return jsonify({"ok": False, "error": code, "message": message}), (
        http_status
    )


def _ok(message: str, **extra):
    payload = {"ok": True, "message": message}
    payload.update(extra)
    return jsonify(payload), 200


# ── POST /api/adsun/request ─────────────────────────────────────────


@adsun_bp.post("/api/adsun/request")
def request_ad():
    """Fetch one ad from Adsun and deliver it to the caller's chat."""
    user = _authenticate()
    if user is None:
        return _error("unauthenticated", _MSG_UNAUTHENTICATED, 401)
    user_id = _ensure_user(user)

    if not adsun_service.is_configured_for_ads():
        # Configuration problem — safe generic service error, and no
        # secret or setting name is ever revealed.
        logger.error("Adsun ad request while not configured")
        return _error("not_configured", _MSG_SERVICE, 503)

    if not adsun_service.request_allowed(user_id):
        return _error("cooldown", _MSG_COOLDOWN, 429)

    language = adsun_service.user_language(user_id)
    try:
        ad = adsun_service.fetch_ad(user_id, language)
    except adsun_service.AdsunNoAdError:
        #204 — inventory empty: NOT an error for the user, and no
        # cooldown is consumed so the next attempt is immediate.
        return _error("no_ad", _MSG_NO_AD, 200)
    except adsun_service.AdsunNotConfiguredError:
        logger.error("Adsun ad request while not configured")
        return _error("not_configured", _MSG_SERVICE, 503)
    except adsun_service.AdsunUnavailableError:
        return _error("adsun_unavailable", _MSG_SERVICE, 503)
    except adsun_service.AdsunResponseError:
        logger.warning("Adsun ad payload rejected")
        return _error("adsun_bad_response", _MSG_SERVICE, 502)

    # The request succeeded — record the anti-abuse timestamp before
    # delivery so a failing send cannot be spammed either.
    adsun_service.remember_request(user_id)

    try:
        adsun_service.deliver_ad(user_id, ad)
    except adsun_service.AdsunSendError:
        # Includes the "user never opened a private chat with the
        # bot" case — Telegram refuses the send and we surface it
        # without leaking chat details.
        return _error("send_failed", _MSG_SEND_FAILED, 502)

    return _ok(_MSG_SENT)


# ── GET /api/adsun/reward (Adsun server → us) ──────────────────────


@adsun_bp.get("/api/adsun/reward")
def reward_callback():
    """Verified Reward URL: dedup + atomic wallet/ledger credit."""
    if not adsun_service.is_configured_for_reward():
        logger.error("Adsun reward callback while not configured")
        return _error("not_configured", _MSG_SERVICE, 503)

    try:
        event = adsun_service.parse_reward_callback(
            request.args,
            secret=adsun_service.reward_secret(),
            expected_block=adsun_service.bot_block_id(),
        )
    except adsun_service.RewardCallbackError as exc:
        # Log the stable code only — never the query string (it
        # carries the secret) and never the presented values.
        logger.info("Adsun reward rejected: %s", exc.code)
        return _error(exc.code, _MSG_SERVICE, exc.http_status)

    try:
        outcome = adsun_service.grant_reward(event)
    except adsun_service.AdsunNotConfiguredError:
        logger.error("Adsun reward while amount is not configured")
        return _error("not_configured", _MSG_SERVICE, 503)
    except Exception:
        # Rollback already happened inside grant_reward — a failed
        # credit changes no balance and never leaks internals.
        logger.exception("Adsun reward credit failed")
        return _error("credit_failed", _MSG_SERVICE, 500)

    if outcome == "duplicate":
        # Safe200: Adsun should stop retrying an event we already
        # credited — the wallet was NOT touched again.
        return _ok("duplicate", duplicate=True)
    return _ok("credited")
