"""
Deposit Proof Submission Notifications (side effect, never in the tx)
======================================================================

Best-effort admin alerts for NEW pending deposit-proof uploads, with a
DIRECT "مراجعة الإثبات" button that opens the exact proof review card
(``dp:view:<proof id>``) — the admin no longer has to hunt for the order
through the dashboard icons.

Design (mirrors ``withdrawal_notifications`` / ``manual_proof_inbox``):

- ``bot.py`` binds the existing ``AdminNotifier`` + loop scheduler once
  the bot loop runs;
- ``deposit_routes.submit_deposit_proof`` calls :func:`notify_submission`
  AFTER its transaction has already COMMITTED — the notification is
  never inside the financial transaction and can never roll back,
  repeat or delay a committed proof store;
- every failure (unbound, scheduler error, delivery error) is logged
  and swallowed — :func:`notify_submission` never raises;
- delivery reuses the bound ``AdminNotifier`` (config.ADMINS private
  chats only — never channels/groups);
- the text carries safe facts only (short request/proof ids, status);
  no destinations, credentials, storage keys or DB internals.

The button payload is the same opaque ``dp:view:<proof id>`` the
/deposits queue already uses, so pressing it runs the EXISTING review
path (server-side re-reads: actor, proof, deposit, amounts) — nothing
is approved or rejected by the notification itself.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from deposit_proof_admin import view_callback_data

logger = logging.getLogger(__name__)

Notifier = object  # AdminNotifier-like: async notify_system(text, reply_markup=...)
ScheduleFunc = Callable[..., object]

_notifier: Optional[Notifier] = None
_scheduler: Optional[ScheduleFunc] = None


def bind(notifier, scheduler: ScheduleFunc) -> None:
    """Attach the bot-loop notifier + scheduler (called from bot.py)."""
    global _notifier, _scheduler
    _notifier = notifier
    _scheduler = scheduler
    logger.info("Deposit submission notifications bound")


def unbind() -> None:
    """Detach — a stopped bot must never send (called from bot.py)."""
    global _notifier, _scheduler
    _notifier = None
    _scheduler = None
    logger.info("Deposit submission notifications unbound")


def is_bound() -> bool:
    return _notifier is not None and _scheduler is not None


def build_notification_text(proof) -> str:
    """Arabic admin notice for one PENDING proof — safe facts only."""
    return (
        "💵 إثبات إيداع جديد بانتظار المراجعة\n"
        f"رقم الطلب: #{str(proof.request_id)[:8]}\n"
        f"رقم الإثبات: {str(proof.proof_id)[:8]}\n"
        "اضغط «مراجعة الإثبات» لفتح شاشة الموافقة/الرفض مباشرةً"
    )


def build_notification_keyboard(proof_id: str) -> InlineKeyboardMarkup:
    """One button that opens the EXACT proof review card (dp:view)."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔍 مراجعة الإثبات",
                    callback_data=view_callback_data(proof_id),
                )
            ]
        ]
    )


async def _deliver(notifier, text: str, proof_id: str) -> None:
    """Send on the bot event loop.  Failures are logged, never raised
    — the proof store is already committed before this runs."""
    try:
        await notifier.notify_system(
            text, reply_markup=build_notification_keyboard(proof_id)
        )
    except Exception:
        logger.exception("Deposit submission notification delivery failed")


def _log_future_result(future) -> None:
    """Surface async delivery failures in the logs (never raise)."""
    try:
        exc = future.exception()
    except Exception:
        logger.exception("Deposit notification future failed")
        return
    if exc is not None:
        logger.error("Deposit submission notification errored: %r", exc)


def notify_submission(proof) -> None:
    """Schedule the admin notice for a just-stored proof.

    Best-effort: NEVER raises.  Must be called only by the caller that
    actually committed the proof store (post-commit).
    """
    try:
        notifier = _notifier
        scheduler = _scheduler
        if notifier is None or scheduler is None:
            logger.info(
                "Deposit submission notification skipped "
                "(inbox not bound): proof=%s",
                getattr(proof, "proof_id", "?"),
            )
            return
        text = build_notification_text(proof)
        proof_id = str(proof.proof_id)
        coroutine = _deliver(notifier, text, proof_id)
        try:
            future = scheduler(coroutine)
        except Exception:
            coroutine.close()
            raise
        if future is not None and hasattr(future, "add_done_callback"):
            future.add_done_callback(_log_future_result)
    except Exception:
        logger.exception(
            "Failed to schedule deposit submission notification: proof=%s",
            getattr(proof, "proof_id", "?"),
        )
