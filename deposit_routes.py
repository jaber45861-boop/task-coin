"""
Mini App Deposit API (MT-ADMIN-28)
==================================

Production HTTP wiring between the Wallet page of the Mini App and the
persisted deposit-intent model.  Registered on both existing Mini App
servers (``serve_miniapp.py`` and the WispByte single-entry ``bot.py``
app) — no second web server is created.

Endpoints (all under ``/api/deposit``):

- ``GET  /api/deposit/methods``  methods EXPLICITLY configured as
                                  active user-deposit methods (safe
                                  user-facing fields; the platform's
                                  deposit destination is intentionally
                                  included — it is where the user must
                                  SEND funds)
- ``POST /api/deposit``          persist one PENDING deposit intent
- ``POST /api/deposit/proof``    upload a payment screenshot for
                                  MANUAL admin review (MT-ADMIN-31)
                                  — evidence only: it never credits
                                  a wallet, never writes the ledger
                                  and never changes the deposit's
                                  financial status

Architecture boundary (critical):

    Telegram Mini App initData auth (existing miniapp_auth)
    → transport validation ONLY (shapes/types — no invented policy)
    → deposit_store.create_deposit_request (ONE db.transaction:
      active deposit method → registered asset scale + the method's
      min_deposit_units (exact integer atomic units of that asset) →
      INSERT snapshot)

The HTTP layer opens NO transaction and NEVER touches wallet/ledger.
There is no authoritative deposit verification source in this
repository, so a created request is always ``pending`` (unverified):
no credit and no ledger entry here — for an EGP method the creation
transaction DOES read the current fresh rate quote (fail-closed) and
freezes it into the row, but no conversion is credited until the
dedicated verification boundary approves.  Future crediting belongs
to a dedicated verifier with idempotency via ``external_tx_id`` +
the ledger's reference uniqueness.

Security rules enforced here:

- identity comes only from cryptographically verified initData — a
  browser-supplied ``user_id`` (body, query or header) is ignored
- the method id resolves SERVER-SIDE to an ACTIVE, deposit-enabled
  stored row; asset/network/provider/destination always come from that
  row, never from the client
- responses expose safe user-facing fields only: never
  ``created_by``/``updated_by``, never ``sort_order``, never
  ``is_active``/``deposits_enabled``, never admin/audit columns or
  DB internals; there is no ``user_destination`` concept for deposits
- errors are stable machine codes with concise Arabic messages;
  internal exception details never reach the client
"""

import logging
import os
import uuid

from flask import Blueprint, jsonify, request

import asset_units
import db
import deposit_notifications
import deposit_proof_storage
import deposit_proof_store
import deposit_store
import miniapp_auth
import payment_method_store
import proof_content_index
from deposit_store import (
    DepositBelowMinimumError,
    DepositConfigurationError,
    DepositMethodUnavailableError,
    DepositValidationError,
)
from rate_quote import RateQuoteError

logger = logging.getLogger(__name__)

deposit_bp = Blueprint("deposit", __name__)

# Telegram initData carrier for XHR calls (kept out of URLs/logs).
INIT_DATA_HEADER = "X-Telegram-Init-Data"
# Also accepted as a query parameter, mirroring the other routes.
INIT_DATA_QUERY = "init_data"

# ── Arabic user-facing messages (concise, no internal details) ────────

_MSG_UNAUTHENTICATED = "افتح التطبيق من تيليجرام أولاً"
_MSG_SERVER = "حدث خطأ غير متوقع، حاول مرة أخرى"
_MSG_INVALID_REQUEST = "الطلب غير صالح"
_MSG_INVALID_AMOUNT = "المبلغ غير صالح"
_MSG_BELOW_MINIMUM = "المبلغ أقل من الحد الأدنى للإيداع"
_MSG_PM_NOT_FOUND = "وسيلة الإيداع غير موجودة"
_MSG_PM_UNAVAILABLE = "وسيلة الدفع غير متاحة حالياً"
_MSG_NOT_DEPOSIT_METHOD = "هذه الوسيلة غير متاحة للإيداع حالياً"
_MSG_SETTINGS_MISSING = "إعدادات الإيداع غير مكتملة، تواصل مع الإدارة"
_MSG_RATE_UNAVAILABLE = (
    "تعذّر الحصول على سعر صرف صالح — حاول مرة أخرى لاحقاً. "
    "لا يُنشأ إيداع يحتاج تحويل عملات بدون سعر موثوق."
)
_MSG_CREATED = "تم إنشاء طلب الإيداع — بانتظار التحقق من الدفع"

# ── Manual proof upload messages (MT-ADMIN-31) ────────────────────

# The ONLY success claim of this endpoint — review pending, nothing
# more.  "تم استلام الأموال" / "تم إضافة الرصيد" / "تم اعتماد الدفع"
# are deliberately absent: funds are never claimed by an upload.
_MSG_PROOF_SUBMITTED = "تم إرسال إثبات الدفع للمراجعة"
_MSG_INVALID_UPLOAD = "صورة الإثبات غير صالحة"
_MSG_UNSUPPORTED_TYPE = "الملف ليس صورة مدعومة (PNG أو JPG أو GIF)"
_MSG_FILE_TOO_LARGE = "حجم الصورة كبير جداً"
_MSG_PROOF_REQUEST_NOT_FOUND = "طلب الإيداع غير موجود"
_MSG_PROOF_FORBIDDEN = "لا يمكنك إرسال إثبات لهذا الطلب"
_MSG_PROOF_REQUEST_PROCESSED = "تمت معالجة طلب الإيداع بالفعل"
_MSG_PROOF_PENDING = "إثبات الدفع قيد المراجعة بالفعل"
_MSG_DUPLICATE_PROOF = (
    "هذه الصورة مستخدمة بالفعل في حساب آخر — "
    "أرسل صورة التحويل الخاصة بك"
)


# ── Authentication (existing miniapp_auth initData validation) ────────


def _get_init_data() -> str | None:
    value = request.headers.get(INIT_DATA_HEADER)
    if value:
        return value
    value = request.args.get(INIT_DATA_QUERY)
    if value:
        return value
    return None


def _authenticate() -> dict | None:
    """Verify the Telegram Mini App user; ``None`` when untrusted.

    Uses the existing ``miniapp_auth`` HMAC validation — the caller's
    identity comes only from cryptographically verified initData, so a
    browser-supplied ``user_id`` anywhere in the request is ignored.
    """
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
        logger.info("Deposit endpoint rejected unauthenticated request")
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


# ── Response helpers ──────────────────────────────────────────────────


def _error(code: str, message: str, http_status: int, **extra):
    payload = {"ok": False, "error": code, "message": message}
    payload.update(extra)
    return jsonify(payload), http_status


def _unauthenticated():
    return _error("unauthenticated", _MSG_UNAUTHENTICATED, 401)


def _server_error():
    return _error("server_error", _MSG_SERVER, 500)


def _decimal_text(value) -> str:
    """Exact plain text for a Decimal — never a float round-trip."""
    return str(value)


# ── Safe serialization ────────────────────────────────────────────────

# The ONLY fields a user-facing deposit method entry may expose.
# For deposits the platform's `destination` IS the point of the flow
# (the user sends funds there) — it is operational configuration, not
# a secret.  Admin/audit columns (created_by/updated_by/sort_order),
# the availability flags themselves and is_active are deliberately
# absent — there is no code path that can emit them.
_SAFE_METHOD_FIELDS = (
    "id",
    "display_name",
    "asset",
    "network",
    "provider",
    "destination",
    "instructions",
)


def _safe_method_entry(pm: payment_method_store.PaymentMethod) -> dict:
    return {name: getattr(pm, name) for name in _SAFE_METHOD_FIELDS}


def _request_payload(row: deposit_store.DepositRequest) -> dict:
    """Safe user-facing facts for one created deposit intent.

    Never includes ``pm_destination`` echo, any admin/audit column, or
    anything client-controlled.  ``status`` is always ``pending`` from
    this flow — no response ever claims funds were received.
    """
    # Rendered at the request asset's OWN registered scale (EGP
    # cents -> "50.00", USDT atomic -> "1.00000000"); a legacy row
    # whose asset lost/regressed its registry entry falls back to the
    # raw integer units — display never breaks and never invents
    # precision.
    try:
        amount_text = _decimal_text(
            asset_units.units_to_asset_decimal(
                row.amount_units, row.pm_asset
            )
        )
    except asset_units.AssetUnitsError:
        amount_text = str(int(row.amount_units))
    return {
        "request_id": row.request_id,
        "status": row.status,
        "payment_method_id": row.payment_method_id,
        "amount_units": int(row.amount_units),
        "amount": amount_text,
        "display_name": row.pm_display_name,
        "asset": row.pm_asset,
        "network": row.pm_network,
        "provider": row.pm_provider,
        "created_at": row.created_at,
    }


# ── Domain-error mapping (stable codes → Arabic messages) ────────────


def _create_error(exc: Exception):
    """Translate a deposit-store error into a safe API error.

    Returns ``None`` only for genuinely unexpected exceptions (the
    caller falls back to the generic server error).  Subclasses are
    checked before their bases.
    """
    if isinstance(exc, DepositBelowMinimumError):
        return _error("below_minimum", _MSG_BELOW_MINIMUM, 400)
    if isinstance(exc, DepositMethodUnavailableError):
        return _error(
            "deposit_method_unavailable", _MSG_NOT_DEPOSIT_METHOD, 409
        )
    if isinstance(exc, payment_method_store.PaymentMethodNotFoundError):
        return _error("payment_method_not_found", _MSG_PM_NOT_FOUND, 404)
    if isinstance(exc, payment_method_store.PaymentMethodInactiveError):
        return _error(
            "payment_method_unavailable", _MSG_PM_UNAVAILABLE, 409
        )
    if isinstance(exc, DepositValidationError):
        return _error("invalid_amount", _MSG_INVALID_AMOUNT, 400)
    if isinstance(exc, payment_method_store.PaymentMethodValidationError):
        return _error("invalid_request", _MSG_INVALID_REQUEST, 400)
    if isinstance(
        exc, (DepositConfigurationError, asset_units.UnknownAssetScaleError)
    ):
        # Missing per-method minimum, or an asset with no registered
        # scale — both are "settings incomplete", fail-closed.
        return _error(
            "deposit_settings_missing", _MSG_SETTINGS_MISSING, 503
        )
    if isinstance(exc, RateQuoteError):
        # No fresh, valid rate quote (missing / stale / corrupt row)
        # for a deposit that needs a conversion — fail-closed: an EGP
        # deposit is never created against an untrusted rate.
        return _error("rate_unavailable", _MSG_RATE_UNAVAILABLE, 503)
    return None


# ── GET /api/deposit/methods — explicit active deposit methods ───────


@deposit_bp.get("/api/deposit/methods")
def list_deposit_methods():
    """Active, deposit-enabled methods with safe metadata only.

    A method appears ONLY when it is both active AND explicitly
    opted in as a deposit method (``deposits_enabled``) — an active
    withdrawal-only method never exposes its destination here.
    Inactive methods are excluded entirely.
    """
    user = _authenticate()
    if user is None:
        return _unauthenticated()

    try:
        methods = [
            pm
            for pm in payment_method_store.list_payment_methods(
                active_only=True
            )
            if pm.deposits_enabled
        ]
    except Exception:
        logger.exception("Failed to list deposit methods")
        return _server_error()

    return jsonify(
        {
            "ok": True,
            "methods": [_safe_method_entry(m) for m in methods],
        }
    ), 200


# ── POST /api/deposit — persist a PENDING deposit intent ─────────────


@deposit_bp.post("/api/deposit")
def create_deposit():
    """Persist one PENDING deposit intent — no wallet, no ledger.

    The body carries ONLY user-controlled request facts
    (``payment_method_id``, ``amount``); a ``user_id`` if present is
    ignored — identity comes from initData.  The server resolves the
    method to the trusted stored row (active + deposit-enabled) and
    enforces the exact integer minimum setting inside the store's own
    transaction.  This handler opens NO transaction and never mutates
    any financial row.
    """
    user = _authenticate()
    if user is None:
        return _unauthenticated()
    user_id = _ensure_user(user)

    # ── transport validation only (types/shapes, no finance policy) ──
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _error("invalid_request", _MSG_INVALID_REQUEST, 400)

    for key in ("payment_method_id", "amount"):
        if key not in body:
            return _error("invalid_request", _MSG_INVALID_REQUEST, 400)

    payment_method_id = body["payment_method_id"]
    if (
        isinstance(payment_method_id, bool)
        or not isinstance(payment_method_id, int)
        or payment_method_id <= 0
    ):
        return _error("invalid_request", _MSG_INVALID_REQUEST, 400)

    amount = body["amount"]
    # JSON numbers arrive as Python floats — forbidden in financial
    # math, so the amount must be exact decimal TEXT (or an int).
    if isinstance(amount, bool) or not isinstance(amount, (str, int)):
        return _error("invalid_amount", _MSG_INVALID_AMOUNT, 400)

    # ── the store owns the ONE transaction (method + minimum + row) ──
    try:
        created = deposit_store.create_deposit_request(
            user_id=user_id,
            payment_method_id=payment_method_id,
            amount=amount,
        )
    except Exception as exc:
        api_error = _create_error(exc)
        if api_error is not None:
            logger.info(
                "Deposit request rejected: user=%s method=%s — %s",
                user_id, payment_method_id, type(exc).__name__,
            )
            return api_error
        logger.exception(
            "Deposit request failed unexpectedly: user=%s method=%s",
            user_id, payment_method_id,
        )
        return _server_error()

    # Post-commit, best-effort admin alert (never inside the store's
    # transaction, never raises, never re-sends for the same row):
    # the 🔔 notice the operator asked for, after the row exists.
    deposit_notifications.notify_submission(created)

    return jsonify(
        {
            "ok": True,
            "message": _MSG_CREATED,
            "request": _request_payload(created),
        }
    ), 200


# ── POST /api/deposit/proof — manual proof evidence (MT-ADMIN-31) ─


def _proof_error(exc: Exception):
    """Translate a proof upload error into a safe API error.

    Returns ``None`` for unexpected exceptions (the caller falls
    back to the generic server error).  Subclasses are checked
    before their bases; internal details never reach the client.
    """
    if isinstance(exc, deposit_proof_storage.UnsupportedImageTypeError):
        return _error(exc.code, _MSG_UNSUPPORTED_TYPE, 400)
    if isinstance(exc, deposit_proof_storage.ImageTooLargeError):
        return _error(exc.code, _MSG_FILE_TOO_LARGE, 400)
    if isinstance(exc, deposit_proof_storage.ProofImageError):
        return _error(exc.code, _MSG_INVALID_UPLOAD, 400)
    if isinstance(exc, deposit_proof_store.ProofRequestNotFoundError):
        return _error(exc.code, _MSG_PROOF_REQUEST_NOT_FOUND, 404)
    if isinstance(exc, deposit_proof_store.ProofOwnershipError):
        return _error(exc.code, _MSG_PROOF_FORBIDDEN, 403)
    if isinstance(exc, deposit_proof_store.ProofDepositNotPendingError):
        return _error(exc.code, _MSG_PROOF_REQUEST_PROCESSED, 409)
    if isinstance(exc, deposit_proof_store.ProofAlreadyPendingError):
        return _error(exc.code, _MSG_PROOF_PENDING, 409)
    if isinstance(exc, deposit_proof_store.DepositProofError):
        return _error(exc.code, _MSG_INVALID_UPLOAD, 400)
    return None


@deposit_bp.post("/api/deposit/proof")
def submit_deposit_proof():
    """Upload one payment screenshot as MANUAL review evidence.

    Identity comes only from cryptographically verified initData — a
    ``user_id`` anywhere in the body/form/query is ignored.  The
    content is validated by MAGIC BYTES (PNG/JPEG/GIF) with bounded
    size and dimensions; the client filename and claimed MIME type
    are never trusted or stored.  The bytes go to the server-side
    evidence store, the row records request/user/metadata — this
    handler opens NO financial transaction and can never credit a
    wallet, write the ledger or change the deposit's status.
    """
    user = _authenticate()
    if user is None:
        return _unauthenticated()
    user_id = _ensure_user(user)

    # ── transport validation (shapes only, no policy invention) ──
    request_id = request.form.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        return _error("invalid_request", _MSG_INVALID_REQUEST, 400)
    request_id = request_id.strip()

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return _error("invalid_upload", _MSG_INVALID_UPLOAD, 400)

    # ── ownership + financial state BEFORE reading the payload ───
    deposit_request = deposit_store.get_deposit_request(request_id)
    if deposit_request is None:
        return _error(
            "request_not_found", _MSG_PROOF_REQUEST_NOT_FOUND, 404
        )
    if deposit_request.user_id != user_id:
        return _error("request_forbidden", _MSG_PROOF_FORBIDDEN, 403)
    if deposit_request.status != deposit_store.STATUS_PENDING:
        return _error(
            "request_processed", _MSG_PROOF_REQUEST_PROCESSED, 409
        )
    if deposit_proof_store.get_pending_proof(request_id) is not None:
        return _error("proof_pending_review", _MSG_PROOF_PENDING, 409)

    # ── bounded read + content sniffing (client MIME ignored) ────
    try:
        data = upload.read(deposit_proof_storage.MAX_IMAGE_BYTES + 1)
        if not data:
            return _error("invalid_upload", _MSG_INVALID_UPLOAD, 400)
        if len(data) > deposit_proof_storage.MAX_IMAGE_BYTES:
            return _error(
                "file_too_large", _MSG_FILE_TOO_LARGE, 400
            )
        mime, ext, width, height = deposit_proof_storage.probe_image(
            data
        )
    except deposit_proof_storage.ProofImageError as exc:
        return _proof_error(exc)
    except Exception:
        logger.exception(
            "Deposit proof read failed: request=%s user=%s",
            request_id, user_id,
        )
        return _server_error()

    # ── cross-account evidence fingerprint (Sybil guard) ─────────
    # The same bytes may never be presented as evidence by a
    # DIFFERENT Telegram account; the owner may re-submit freely.
    # Runs before the file is written, so a rejected duplicate
    # leaves no orphan evidence on disk.
    try:
        proof_content_index.claim(
            data, kind=proof_content_index.KIND_DEPOSIT, user_id=user_id
        )
    except proof_content_index.DuplicateProofContent:
        logger.info(
            "Duplicate deposit evidence rejected: request=%s user=%s",
            request_id, user_id,
        )
        return _error("duplicate_proof", _MSG_DUPLICATE_PROOF, 409)
    except proof_content_index.ProofContentError:
        return _server_error()
    except Exception:
        logger.exception(
            "Deposit evidence fingerprint failed: request=%s user=%s",
            request_id, user_id,
        )
        return _server_error()

    # ── evidence file + row (server-generated key; client name
    #    never used).  A store failure removes the just-written
    #    file — no orphan evidence, no partial row. ────────────────
    proof_id = uuid.uuid4().hex
    try:
        storage_key = deposit_proof_storage.save_image(
            data, proof_id=proof_id, ext=ext
        )
    except Exception:
        logger.exception(
            "Deposit proof storage failed: request=%s user=%s",
            request_id, user_id,
        )
        return _server_error()

    try:
        proof = deposit_proof_store.submit_proof(
            request_id=request_id,
            user_id=user_id,
            storage_key=storage_key,
            mime_type=mime,
            size_bytes=len(data),
            width=width,
            height=height,
        )
    except deposit_proof_store.DepositProofError as exc:
        deposit_proof_storage.delete_image(storage_key)
        api_error = _proof_error(exc)
        if api_error is not None:
            logger.info(
                "Deposit proof rejected: request=%s user=%s — %s",
                request_id, user_id, type(exc).__name__,
            )
            return api_error
        logger.exception(
            "Deposit proof persist failed: request=%s user=%s",
            request_id, user_id,
        )
        return _server_error()
    except Exception:
        deposit_proof_storage.delete_image(storage_key)
        logger.exception(
            "Deposit proof persist failed unexpectedly: "
            "request=%s user=%s",
            request_id, user_id,
        )
        return _server_error()

    logger.info(
        "Deposit proof uploaded: request=%s user=%s proof=%s "
        "bytes=%d",
        request_id, user_id, proof.proof_id, len(data),
    )
    # Post-commit, best-effort: the screenshot reaches the ADMINS
    # private chats with the EXISTING dp: review keyboard (same
    # mechanism as /deposits — no new decision path).
    deposit_notifications.notify_proof_submitted(
        proof, deposit_request, data
    )
    return jsonify(
        {
            "ok": True,
            "message": _MSG_PROOF_SUBMITTED,
            "proof": {
                "proof_id": proof.proof_id,
                "request_id": proof.request_id,
                "status": proof.status,
                "created_at": proof.created_at,
            },
        }
    ), 200
