"""
Adsun Mini App routes (ads + Reward URL callback)
=================================================

Five endpoints on the single production application:

- ``GET /api/adsun/miniapp`` — initData-authenticated, read-only: is
  the in-app (SDK) ad enabled, its block id, and the caller's recorded
  Mini App reward count + balance.
- ``GET /api/adsun/interstitial[/<placement>]`` — initData-
  authenticated, read-only: the Interstitial block of one placement
  (``miniapp_entry``, the default, or ``withdrawal_click``).
  Independent of every rewarded path; nothing is recorded or paid.
- ``GET /api/adsun/frame`` — the sandboxed document that runs the
  official Adsun SDK (see ``adsun_frame``); carries no user data.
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
  shared secret (query param ``key`` — Adsun's documented name —
  with ``secret`` accepted as an alias; ``key`` has priority when
  both are present) + block + timestamp inside
  ``adsun_service.parse_reward_callback``, and the credit happens
  only through ``adsun_service.grant_reward`` (atomic, deduped).
  There is NO signature/nonce: Adsun's official docs define none —
  the shared secret IS the authentication, and its leak would allow
  callback forgery (rotate it: ``ADSUN_REWARD_SECRET_PREVIOUS`` keeps
  the old value valid while the panel URL changes).  Calls with a bad
  secret are throttled (``adsun_rate_limit``); calls with a valid one
  never are.  Every callback response carries ``Cache-Control:
  no-store``, and rejections answer with a code only — never the
  secret, never the presented key, never the query string, never
  stack traces.

The admin switches («إدارة إعلانات Adsun») are enforced here and in
the service: with ads off no new ad is offered; with rewards off a
verified callback is answered ``200`` and nothing is credited.

The route layer holds no business rules: it authenticates, maps
typed service errors to safe responses, and nothing else.
"""

from __future__ import annotations

import logging
import os

from flask import Blueprint, Response, jsonify, request

import adsun_frame
import adsun_rate_limit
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
_MSG_DAILY_CAP = "بلغت الحد اليومي لمكافآت الإعلانات، حاول لاحقاً"
_MSG_ADS_OFF = "الإعلانات متوقفة حالياً"
_MSG_SENT_NO_REWARD = "تم إرسال الإعلان — المكافآت متوقفة حالياً"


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


def _callback_response(result):
    """Reward URL responses are never cacheable (req: no-store).

    Wraps EVERY callback reply — success, duplicate and every
    rejection — so no intermediary can replay a cached decision.
    """
    response, status = result
    response.headers["Cache-Control"] = "no-store"
    return response, status


# ── GET /api/adsun/miniapp — in-app ad state (read-only) ────────────


@adsun_bp.get("/api/adsun/miniapp")
def miniapp_state():
    """In-app ad switch + the server's view of the caller's rewards.

    ``adsEnabled: false`` / ``rewardsEnabled: false`` appear only while
    the admin has switched that off.
    """
    user = _authenticate()
    if user is None:
        return _error("unauthenticated", _MSG_UNAUTHENTICATED, 401)
    switches = adsun_service.off_switches()
    if not adsun_service.is_configured_for_miniapp():
        return jsonify({"ok": True, "enabled": False, **switches}), 200
    user_id = _ensure_user(user)
    try:
        state = adsun_service.miniapp_state(user_id)
    except Exception:
        logger.exception("Adsun Mini App state failed: user=%s", user_id)
        return _error("server_error", _MSG_SERVICE, 500)
    return jsonify({"ok": True, "enabled": True, **state, **switches}), 200


# ── GET /api/adsun/interstitial[/<placement>] — read-only ───────────


@adsun_bp.get("/api/adsun/interstitial")
@adsun_bp.get("/api/adsun/interstitial/<placement>")
def interstitial_state(placement: str = "miniapp_entry"):
    """The Interstitial block a placement should show now, if any.

    Without a name it is the entry ad's (``miniapp_entry``).  Each
    placement is configured on its own; nothing here writes anything.
    """
    if _authenticate() is None:
        return _error("unauthenticated", _MSG_UNAUTHENTICATED, 401)
    if placement not in adsun_service.PLACEMENT_BLOCK_SETTINGS:
        return _error("unknown_placement", _MSG_SERVICE, 404)
    if not adsun_service.is_configured_for_placement(placement):
        return jsonify({"ok": True, "enabled": False}), 200
    return jsonify({
        "ok": True,
        "enabled": True,
        "blockId": adsun_service.placement_block_id(placement),
    }), 200


# ── GET /api/adsun/frame — the isolated SDK document ────────────────


@adsun_bp.get("/api/adsun/frame")
def miniapp_frame():
    """Serve the SDK host document with its own sandboxing CSP.

    No authentication: the document holds no data.  The app page hands
    it the launch data (without ``hash``) through ``postMessage``.
    """
    if not (adsun_service.is_configured_for_miniapp()
            or adsun_service.is_configured_for_interstitial()):
        return _error("not_configured", _MSG_SERVICE, 404)
    response = Response(adsun_frame.DOCUMENT, mimetype="text/html")
    response.headers["Content-Security-Policy"] = adsun_frame.CSP
    response.headers["Cache-Control"] = "no-store"
    return response


# ── POST /api/adsun/request ─────────────────────────────────────────


@adsun_bp.post("/api/adsun/request")
def request_ad():
    """Fetch one ad from Adsun and deliver it to the caller's chat."""
    user = _authenticate()
    if user is None:
        return _error("unauthenticated", _MSG_UNAUTHENTICATED, 401)
    user_id = _ensure_user(user)

    if not adsun_service.ads_enabled():
        return _error("ads_disabled", _MSG_ADS_OFF, 403)

    if not adsun_service.is_configured_for_ads():
        # Configuration problem — safe generic service error, and no
        # secret or setting name is ever revealed.
        logger.error("Adsun ad request while not configured")
        return _error("not_configured", _MSG_SERVICE, 503)

    if adsun_service.daily_cap_reached(user_id):
        # Its reward would be refused: send no ad at all.
        return _error("daily_cap", _MSG_DAILY_CAP, 429)

    # Atomic check-and-reserve BEFORE the network call (Codex P2):
    # two concurrent clicks can no longer both pass the gap.  Every
    # no-ad / transport outcome RELEASES the slot so the user may
    # retry immediately; a successful fetch KEEPS it (so a failing
    # Telegram send cannot be spammed either).
    #
    # The reservation token is per-attempt: if this attempt's slot
    # expires mid-call and a NEWER request takes it, the release
    # below is a no-op and the newer reservation survives.
    slot_token = adsun_service.reserve_request_slot(user_id)
    if slot_token is None:
        return _error("cooldown", _MSG_COOLDOWN, 429)

    language = adsun_service.user_language(user_id)
    try:
        ad = adsun_service.fetch_ad(user_id, language)
    except adsun_service.AdsunNoAdError:
        #204 — inventory empty: NOT an error for the user.
        adsun_service.release_request_slot(user_id, slot_token)
        return _error("no_ad", _MSG_NO_AD, 200)
    except adsun_service.AdsunNotConfiguredError:
        adsun_service.release_request_slot(user_id, slot_token)
        logger.error("Adsun ad request while not configured")
        return _error("not_configured", _MSG_SERVICE, 503)
    except adsun_service.AdsunUnavailableError:
        adsun_service.release_request_slot(user_id, slot_token)
        return _error("adsun_unavailable", _MSG_SERVICE, 503)
    except adsun_service.AdsunResponseError:
        adsun_service.release_request_slot(user_id, slot_token)
        logger.warning("Adsun ad payload rejected")
        return _error("adsun_bad_response", _MSG_SERVICE, 502)

    try:
        adsun_service.deliver_ad(user_id, ad)
    except adsun_service.AdsunSendError:
        # Includes the "user never opened a private chat with the
        # bot" case — Telegram refuses the send and we surface it
        # without leaking chat details.
        return _error("send_failed", _MSG_SEND_FAILED, 502)

    if not adsun_service.rewards_enabled():
        return _ok(_MSG_SENT_NO_REWARD)
    return _ok(_MSG_SENT)


# ── GET /api/adsun/reward (Adsun server → us) ──────────────────────


@adsun_bp.get("/api/adsun/reward")
def reward_callback():
    """Verified Reward URL: dedup + atomic wallet/ledger credit.

    Auth = the shared secret in the query (``key`` documented name,
    ``secret`` alias, ``key`` wins when both are present) — there is
    no signature/nonce because Adsun's official docs define none.
    EVERY response carries ``Cache-Control: no-store``, and the only
    thing ever logged is the stable rejection code — never the query
    string, never the presented values, never the full URL.
    """
    if not adsun_service.is_configured_for_reward():
        logger.error("Adsun reward callback while not configured")
        return _callback_response(
            _error("not_configured", _MSG_SERVICE, 503)
        )

    try:
        event = adsun_service.parse_reward_callback(
            request.args,
            secret=adsun_service.reward_secret(),
            expected_block=adsun_service.reward_block_ids(),
            previous_secret=adsun_service.previous_reward_secret(),
        )
    except adsun_service.RewardCallbackError as exc:
        if exc.code == "invalid_secret":
            # Only bad-secret calls are counted; a valid one never is.
            retry_after = adsun_rate_limit.record_failure()
            if retry_after is not None:
                response, status = _error("rate_limited", _MSG_SERVICE, 429)
                response.headers["Retry-After"] = str(retry_after)
                return _callback_response((response, status))
        # Log the stable code only — never the query string (it
        # carries the secret) and never the presented values.
        logger.info("Adsun reward rejected: %s", exc.code)
        return _callback_response(
            _error(exc.code, _MSG_SERVICE, exc.http_status)
        )

    try:
        outcome = adsun_service.grant_reward(event)
    except adsun_service.AdsunNotConfiguredError:
        logger.error("Adsun reward while amount is not configured")
        return _callback_response(
            _error("not_configured", _MSG_SERVICE, 503)
        )
    except Exception:
        # Rollback already happened inside grant_reward — a failed
        # credit changes no balance and never leaks internals.  The
        # log carries the exception (table/constraint names only —
        # never the request query, which holds the secret).
        logger.exception("Adsun reward credit failed")
        return _callback_response(
            _error("credit_failed", _MSG_SERVICE, 500)
        )

    if outcome == "disabled":
        # Rewards are switched off: handled, nothing owed (now or later).
        return _callback_response(
            _ok("rewards_disabled", rewardsDisabled=True)
        )

    if outcome == "capped":
        # 200 on purpose: the call was handled and nothing is owed.
        # Adsun asks for 200, and how it treats other codes is unknown.
        return _callback_response(_ok("capped", capped=True))

    if outcome == "duplicate":
        # Safe200: Adsun should stop retrying an event we already
        # credited — the wallet was NOT touched again.
        return _callback_response(
            _ok("duplicate", duplicate=True)
        )
    return _callback_response(_ok("credited"))
