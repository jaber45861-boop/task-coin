"""
Deposit Submission Notifications (side effect, never in the tx)
==============================================================

Best-effort admin alerts for NEW pending deposit requests and for
their uploaded payment evidence, following the established
``withdrawal_notifications`` binder pattern: ``bot.py`` binds the
existing ``AdminNotifier`` + loop scheduler once the bot loop runs,
and the deposit routes call the helpers AFTER
``deposit_store.create_deposit_request`` / ``deposit_proof_store
.submit_proof`` have already COMMITTED.

Two events, both post-commit:

1. **Request created** — ``notify_submission``: the 🔔 template the
   operator asked for (user, user id, amount + currency, payment
   method, transfer reference when present, timestamp) plus an
   explicit "not confirmed yet — no balance added" line so the
   notification can never be mistaken for a credit.
2. **Proof uploaded** — ``notify_proof_submitted``: the same facts
   with the screenshot attached, carrying the EXISTING ``dp:``
   review keyboard (``deposit_proof_admin.build_detail_keyboard``:
   ✅ اعتماد / ❌ رفض / ⬅️ رجوع) — the current review mechanism,
   no second decision path, no new balance code.

Hard rules (identical to the withdrawal module):

- the notification is never inside the financial transaction and can
  never roll back, repeat or delay a committed write;
- every failure (unbound, scheduler error, delivery error) is logged
  and swallowed — the helpers NEVER raise;
- delivery reuses the bound ``AdminNotifier`` (config.ADMINS private
  chats only — never channels/groups); no second Telegram delivery
  path is created here;
- the text carries safe facts only (display name, user id, amount at
  the asset's registered scale, method display name, timestamps):
  no destinations, no credentials, no storage keys, no image bytes
  in logs.

Idempotency: ``_seen`` suppresses a second notification for the SAME
request/proof id within the process (belt-and-braces on top of the
once-only call sites — a double-tapped route or a future caller can
never double-notify a committed row), and ``bind``/``unbind`` reset
it with the transports.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

import asset_units
import db

logger = logging.getLogger(__name__)

Notifier = object  # AdminNotifier-like: notify_system / notify_system_photo
ScheduleFunc = Callable[..., object]

_notifier: Optional[Notifier] = None
_scheduler: Optional[ScheduleFunc] = None
# request/proof ids already announced in THIS process (see module
# docstring); cleared whenever the transports bind/unbind.
_seen: set[str] = set()


def bind(notifier, scheduler: ScheduleFunc) -> None:
    """Attach the bot-loop notifier + scheduler (called from bot.py)."""
    global _notifier, _scheduler
    _notifier = notifier
    _scheduler = scheduler
    _seen.clear()
    logger.info("Deposit submission notifications bound")


def unbind() -> None:
    """Detach — a stopped bot must never send (called from bot.py)."""
    global _notifier, _scheduler
    _notifier = None
    _scheduler = None
    _seen.clear()
    logger.info("Deposit submission notifications unbound")


def is_bound() -> bool:
    return _notifier is not None and _scheduler is not None


# ── display helpers (read-only, same discipline as deposit_proof_admin)


def _user_label(user_id: int) -> str:
    """Trusted user data (username / first name) — never a secret."""
    try:
        user = db.get_user(user_id)
    except Exception:  # pragma: no cover — display must never break
        logger.debug("User lookup failed: user=%s", user_id, exc_info=True)
        user = None
    if not isinstance(user, dict):
        return "—"
    username = user.get("username")
    if isinstance(username, str) and username:
        return f"@{username}"
    first_name = user.get("first_name")
    if isinstance(first_name, str) and first_name:
        return first_name
    return "—"


def _amount_text(deposit) -> str:
    """Exact persisted amount at the deposit asset's own scale."""
    if deposit is None:
        return "—"
    asset = deposit.pm_asset or "USDT"
    try:
        amount: object = asset_units.units_to_asset_decimal(
            deposit.amount_units, asset
        )
    except Exception:  # pragma: no cover — display never breaks
        amount = deposit.amount_units
    return f"{amount} {asset}"


def _method_text(deposit) -> str:
    name = deposit.pm_display_name or "—"
    network = deposit.pm_network
    if isinstance(network, str) and network:
        return f"{name} ({network})"
    return name


def _when_text(value: object) -> str:
    return str(value) if value is not None else "—"


# ── message builders (pure — safe facts only)


def build_submission_text(deposit) -> str:
    """Arabic admin notice for one PENDING deposit request."""
    lines = [
        "🔔 طلب إيداع جديد",
        "",
        f"👤 المستخدم: {_user_label(deposit.user_id)}",
        f"🆔 User ID: {deposit.user_id}",
        f"💰 المبلغ: {_amount_text(deposit)}",
        f"💱 العملة: {deposit.pm_asset or 'USDT'}",
        f"💳 طريقة الدفع: {_method_text(deposit)}",
    ]
    external_tx = getattr(deposit, "external_tx_id", None)
    if isinstance(external_tx, str) and external_tx.strip():
        lines.append(f"🔖 مرجع العملية: {external_tx.strip()}")
    lines += [
        f"🕒 التاريخ: {_when_text(deposit.created_at)}",
        "",
        "⚠️ إيداع معلّق — لم يُؤكَّد بعد ولم يُضف أي رصيد.",
        "راجع /deposits للمراجعة.",
    ]
    return "\n".join(lines)


def build_proof_text(proof, deposit) -> str:
    """Arabic admin notice for one uploaded payment screenshot."""
    lines = [
        "🧾 تم رفع إثبات دفع",
        "",
        f"👤 المستخدم: {_user_label(getattr(deposit, 'user_id', proof.user_id))}",
        f"🆔 User ID: {getattr(deposit, 'user_id', proof.user_id)}",
        f"💰 المبلغ: {_amount_text(deposit)}",
        f"💳 طريقة الدفع: {_method_text(deposit)}",
        f"🕒 التاريخ: {_when_text(getattr(proof, 'created_at', None))}",
        "",
        "راجع الصورة وأقرّر الاعتماد أو الرفض بالأزرار أدناه.",
    ]
    return "\n".join(lines)


# ── delivery (best-effort — never raises)


async def _deliver(notifier, text: str) -> None:
    try:
        await notifier.notify_system(text)
    except Exception:
        logger.exception("Deposit submission notification delivery failed")


async def _deliver_photo(notifier, text: str, image: bytes, markup) -> None:
    try:
        await notifier.notify_system_photo(
            text, image, reply_markup=markup
        )
    except Exception:
        logger.exception("Deposit proof notification delivery failed")


def _log_future_result(future) -> None:
    """Surface async delivery failures in the logs (never raise)."""
    try:
        exc = future.exception()
    except Exception:
        logger.exception("Deposit notification future failed")
        return
    if exc is not None:
        logger.error("Deposit notification errored: %r", exc)


def _schedule(coroutine, kind: str, ref: str) -> None:
    """Hand the coroutine to the bound bot loop; never raises."""
    notifier = _notifier
    scheduler = _scheduler
    if notifier is None or scheduler is None:
        coroutine.close()
        logger.info(
            "Deposit %s notification skipped (inbox not bound): %s",
            kind, ref,
        )
        return
    try:
        future = scheduler(coroutine)
    except Exception:
        coroutine.close()
        raise
    if future is not None and hasattr(future, "add_done_callback"):
        future.add_done_callback(_log_future_result)


def notify_submission(deposit) -> None:
    """Schedule the 🔔 admin notice for a just-created request.

    Best-effort: NEVER raises.  Call ONLY from the caller that
    performed ``create_deposit_request`` (post-commit).  A second
    call for the same request id is suppressed.
    """
    ref = getattr(deposit, "request_id", "?")
    try:
        key = f"req:{ref}"
        if key in _seen:
            logger.info(
                "Deposit submission notification skipped (already "
                "sent): request=%s", ref,
            )
            return
        _seen.add(key)
        text = build_submission_text(deposit)
        _schedule(_deliver(_notifier, text), "submission", ref)
    except Exception:
        _seen.discard(f"req:{ref}")
        logger.exception(
            "Failed to schedule deposit submission notification: "
            "request=%s", ref,
        )


def notify_proof_submitted(proof, deposit, image: bytes) -> None:
    """Schedule the 🧾 proof notice WITH the existing review keyboard.

    Best-effort: NEVER raises.  Call ONLY from the caller that
    performed ``submit_proof`` (post-commit).  The keyboard is
    ``deposit_proof_admin.build_detail_keyboard`` — the SAME ``dp:``
    callbacks the /deposits queue already uses, so authorization
    (``config.is_admin``) and the CAS review semantics are the
    existing ones.  A second call for the same proof id is suppressed.
    """
    ref = getattr(proof, "proof_id", "?")
    try:
        key = f"proof:{ref}"
        if key in _seen:
            logger.info(
                "Deposit proof notification skipped (already sent): "
                "proof=%s", ref,
            )
            return
        _seen.add(key)
        from deposit_proof_admin import build_detail_keyboard

        markup = build_detail_keyboard(proof)
        text = build_proof_text(proof, deposit)
        _schedule(
            _deliver_photo(_notifier, text, image, markup),
            "proof", ref,
        )
    except Exception:
        _seen.discard(f"proof:{ref}")
        logger.exception(
            "Failed to schedule deposit proof notification: proof=%s",
            ref,
        )
