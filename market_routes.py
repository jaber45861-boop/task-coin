"""MARKET Mini App routes (rewards, airdrop, ad callbacks, admin).

The route layer holds no business rules: it authenticates the Mini
App user via Telegram initData (the same ``miniapp_auth`` check every
blueprint uses), maps request/response shapes, and delegates all
accounting to :mod:`market_service`.  Ad-provider callbacks are the
one exception — they carry no initData and are authenticated by the
network adapter's own proof (shared secret / HMAC signature, see
:mod:`market_adapters`); NOTHING is credited without it, query
strings and secrets are never logged, and every callback response
is ``no-store``.

Admin endpoints reuse the project's single authorization decision
(``config.is_admin`` — the same one protecting the bot Admin Control
Center and ``platform_settings.set_setting``).

Deployment note (documentation only — this code changes NO
production/server configuration): the Adsun-style callback carries
its secret in the query string, so ``/api/market/ads/callback/*``
MUST be excluded from access logging at the serving layer.  See
``docs/operations/market-ads-callback-logging.md``.
"""

from __future__ import annotations

import logging
import os

from flask import Blueprint, jsonify, request

import db
import market_service as market
import miniapp_auth
import platform_settings as settings
from config import is_admin
from market_adapters import AdapterVerificationError, get_adapter

logger = logging.getLogger(__name__)

market_bp = Blueprint("market", __name__)

INIT_DATA_HEADER = "X-Telegram-Init-Data"
_INIT_DATA_QUERY = "initData"

_MESSAGES = {
    "unauthorized": "تعذر التحقق من الهوية. افتح التطبيق من تيليجرام وحاول مرة أخرى.",
    "admin_required": "هذه الصفحة للإدارة فقط.",
    "market_disabled": "نظام MARKET غير مفعّل حالياً.",
    "market_ads_disabled": "مكافآت الإعلانات غير مفعّلة حالياً.",
    "allocation_cap_reached": "تم بلوغ الحد الأقصى المخصص للعملة.",
    "already_claimed": "تم استلام مكافأة اليوم بالفعل.",
    "network_not_found": "الشبكة الإعلانية غير موجودة.",
    "network_disabled": "الشبكة الإعلانية غير مفعّلة حالياً.",
    "network_not_configured": "الشبكة الإعلانية غير مهيأة بعد.",
    "invalid_request": "بيانات الطلب غير صحيحة.",
    "service_unavailable": "الخدمة غير متاحة حالياً.",
}


def _message(code: str) -> str:
    return _MESSAGES.get(code, _MESSAGES["invalid_request"])


def _error(code: str, http_status: int):
    return jsonify(
        {"ok": False, "error": code, "message": _message(code)}
    ), http_status


def _ok(message: str = "ok", **extra):
    payload = {"ok": True, "message": message}
    payload.update(extra)
    return jsonify(payload), 200


def _callback_response(result):
    """Every provider-callback reply is non-cacheable (no replay)."""
    response, status = result
    response.headers["Cache-Control"] = "no-store"
    return response, status


# ── identity (same pattern as every other blueprint) ──────────────────


def _get_init_data() -> str | None:
    value = request.headers.get(INIT_DATA_HEADER)
    if value:
        return value
    return request.args.get(_INIT_DATA_QUERY) or None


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
        logger.info("MARKET endpoint rejected unauthenticated request")
        return None
    return user


def _ensure_user(user: dict) -> int:
    user_id = int(user["user_id"])
    if db.get_user(user_id) is None:
        db.register_user(
            user_id=user_id,
            username=user.get("username"),
            first_name=user.get("first_name"),
            referred_by=None,
        )
    return user_id


def _auth_user_id() -> int | None:
    user = _authenticate()
    if user is None:
        return None
    return _ensure_user(user)


def _require_admin():
    """``(user_id, None)`` for admins, else ``(None, error_response)``."""
    user_id = _auth_user_id()
    if user_id is None:
        return None, _error("unauthorized", 401)
    if not is_admin(user_id):
        return None, _error("admin_required", 403)
    return user_id, None


def _json_body() -> dict | None:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else None


def _service_error(exc: market.MarketError):
    return _error(exc.code, exc.http_status)


# ── user endpoints ────────────────────────────────────────────────────


@market_bp.get("/api/market/overview")
def market_overview():
    user_id = _auth_user_id()
    if user_id is None:
        return _error("unauthorized", 401)
    return _ok(**market.get_user_overview(user_id))


@market_bp.post("/api/market/daily/claim")
def market_daily_claim():
    user_id = _auth_user_id()
    if user_id is None:
        return _error("unauthorized", 401)
    try:
        result = market.claim_daily(user_id)
    except market.MarketError as exc:
        return _service_error(exc)
    message = (
        "تمت إضافة مكافأة اليوم إلى رصيدك"
        if result["credited"]
        else _message("already_claimed")
    )
    return _ok(message, **result)


@market_bp.get("/api/market/ledger")
def market_ledger():
    user_id = _auth_user_id()
    if user_id is None:
        return _error("unauthorized", 401)
    limit = request.args.get("limit", default=50, type=int) or 50
    return _ok(entries=market.list_user_ledger(user_id, limit))


@market_bp.get("/api/market/airdrop")
def market_airdrop():
    user_id = _auth_user_id()
    if user_id is None:
        return _error("unauthorized", 401)
    data = market.get_user_overview(user_id)
    data["distributions"] = market.list_user_distributions(user_id)
    return _ok(**data)


@market_bp.get("/api/market/ads/networks")
def market_ad_networks():
    user_id = _auth_user_id()
    if user_id is None:
        return _error("unauthorized", 401)
    with db.get_connection() as conn:
        flags = {
            "enabled": market.system_enabled(conn),
            "ads_enabled": market.ads_enabled(conn),
            "reward_amount": market.ad_reward_amount(conn),
        }
    return _ok(networks=market.list_networks(), **flags)


@market_bp.post("/api/market/ads/views")
def market_create_ad_view():
    user_id = _auth_user_id()
    if user_id is None:
        return _error("unauthorized", 401)
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        view = market.create_ad_view(user_id, body.get("network_id"))
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تم تسجيل المشاهدة", view=view)


@market_bp.get("/api/market/ads/views")
def market_my_ad_views():
    user_id = _auth_user_id()
    if user_id is None:
        return _error("unauthorized", 401)
    limit = request.args.get("limit", default=20, type=int) or 20
    return _ok(views=market.list_ad_views(user_id, limit))


# ── provider callbacks (adapter-verified, never initData) ─────────────


@market_bp.route(
    "/api/market/ads/callback/<network_name>",
    methods=["GET", "POST"],
)
def market_ad_callback(network_name: str):
    network = market.get_network_by_name(network_name)
    if network is None:
        return _callback_response(_error("network_not_found", 404))

    adapter = get_adapter(network["adapter_key"])
    if adapter is None:
        logger.error("MARKET callback for network with unknown adapter")
        return _callback_response(_error("service_unavailable", 503))

    # The secret VALUE comes from the environment variable the admin
    # named on the network row — it is never stored or logged here.
    secret = os.environ.get(network["secret_env"] or "", "")
    if not secret:
        logger.error("MARKET callback while network secret not configured")
        return _callback_response(_error("service_unavailable", 503))

    # Freshness window: admin-configurable (bounded) setting; the
    # adapter falls back to its safe default when unset.
    max_age_seconds = settings.get_setting(
        settings.MARKET_CALLBACK_MAX_AGE_SECONDS
    )
    try:
        event = adapter.verify(
            args=request.args,
            raw_body=request.get_data(cache=True) or b"",
            headers=request.headers,
            secret=secret,
            max_age_seconds=max_age_seconds,
        )
    except AdapterVerificationError as exc:
        # Stable code only — never the query string or payload.
        logger.info("MARKET ad callback rejected: %s", exc.code)
        return _callback_response(_error(exc.code, exc.http_status))

    try:
        outcome = market.complete_ad_view(
            network_name=network_name,
            provider_tx_id=event.provider_tx_id,
            user_id=event.user_id,
            view_uuid=event.view_uuid,
            metadata=event.metadata,
        )
    except market.MarketError as exc:
        return _callback_response(_error(exc.code, exc.http_status))
    except Exception:
        logger.exception("MARKET ad callback credit failed")
        return _callback_response(_error("credit_failed", 500))

    return _callback_response(_ok("handled", outcome=outcome))


# ── admin endpoints (config.is_admin — the one permission rule) ───────


@market_bp.get("/api/market/admin/stats")
def market_admin_stats():
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    return _ok(**market.get_admin_stats(user_id))


@market_bp.post("/api/market/admin/settings")
def market_admin_set_setting():
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    key = body.get("key")
    if key not in market.MARKET_SETTING_KEYS:
        return _error("invalid_request", 400)
    try:
        value = settings.set_setting(
            key, body.get("value"), admin_user_id=user_id
        )
    except settings.SettingPermissionError:
        return _error("admin_required", 403)
    except settings.SettingValidationError:
        return _error("invalid_request", 400)
    except settings.UnknownSettingError:
        return _error("invalid_request", 400)
    return _ok("تم حفظ الإعداد", key=key, value=value)


@market_bp.post("/api/market/admin/airdrop-status")
def market_admin_airdrop_status():
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        status = market.set_airdrop_status(user_id, body.get("status"))
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تم تحديث حالة الإيردروب", airdrop_status=status)


@market_bp.get("/api/market/admin/networks")
def market_admin_networks():
    _user_id, failure = _require_admin()
    if failure is not None:
        return failure
    return _ok(networks=market.list_networks(include_disabled=True))


@market_bp.post("/api/market/admin/networks")
def market_admin_create_network():
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        network = market.create_network(
            user_id,
            name=body.get("name"),
            adapter_key=body.get("adapter_key"),
            secret_env=body.get("secret_env"),
            enabled=bool(body.get("enabled")),
        )
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تمت إضافة الشبكة", network=network)


@market_bp.post("/api/market/admin/networks/<int:network_id>")
def market_admin_update_network(network_id: int):
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        network = market.update_network(
            user_id,
            network_id,
            enabled=body.get("enabled") if "enabled" in body else None,
            adapter_key=body.get("adapter_key"),
            secret_env=body.get("secret_env"),
        )
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تم تحديث الشبكة", network=network)


@market_bp.post("/api/market/admin/revenue")
def market_admin_record_revenue():
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        entry_id = market.record_revenue(
            user_id,
            network_id=body.get("network_id"),
            amount_units=body.get("amount_units"),
            note=body.get("note"),
        )
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تم تسجيل الإيراد", entry_id=entry_id)


@market_bp.get("/api/market/admin/distributions")
def market_admin_distributions():
    _user_id, failure = _require_admin()
    if failure is not None:
        return failure
    return _ok(distributions=market.list_distributions())


@market_bp.post("/api/market/admin/distributions")
def market_admin_create_distribution():
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        distribution_id = market.record_distribution(
            user_id,
            total_amount=body.get("total_amount"),
            note=body.get("note"),
        )
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تم إنشاء التوزيع", distribution_id=distribution_id)


@market_bp.post("/api/market/admin/distributions/<int:distribution_id>/status")
def market_admin_distribution_status(distribution_id: int):
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        distribution = market.set_distribution_status(
            user_id, distribution_id, body.get("status")
        )
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تم تحديث التوزيع", distribution=distribution)


@market_bp.post(
    "/api/market/admin/distributions/<int:distribution_id>/allocations"
)
def market_admin_record_allocation(distribution_id: int):
    actor_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        allocation = market.record_user_allocation(
            actor_id,
            distribution_id=distribution_id,
            user_id=body.get("user_id"),
            amount=body.get("amount"),
        )
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تم تسجيل التخصيص", allocation=allocation)


@market_bp.post("/api/market/admin/adjustments")
def market_admin_adjustment():
    user_id, failure = _require_admin()
    if failure is not None:
        return failure
    body = _json_body()
    if body is None:
        return _error("invalid_request", 400)
    try:
        result = market.admin_adjust(
            user_id,
            user_id=body.get("user_id"),
            amount=body.get("amount"),
            idempotency_key=body.get("idempotency_key"),
            reason=body.get("reason"),
        )
    except market.MarketError as exc:
        return _service_error(exc)
    return _ok("تم تطبيق التعديل", **result)
