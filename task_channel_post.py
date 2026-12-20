"""Official-channel task publishing (PR #12 — post only after FINAL
approval, at most once per task).

Target — env ``TASKCOIN_OFFICIAL_CHANNEL`` (a ``-100...`` chat id or
an ``@username``).  UNSET: every entrypoint here is a silent no-op —
the module NEVER invents a destination and never posts anywhere
else.  The bot token is the same ``TELEGRAM_BOT_TOKEN`` the bot
already runs on, so publishing needs no new credentials.

Exactly-once — the additive ``task_channel_posts`` claim table
(``task_id`` PRIMARY KEY).  ``publish_task`` claims the task BEFORE
the send (INSERT OR IGNORE): a replayed approval, a retried
confirmation or a service restart therefore cannot post twice.

Failure taxonomy (duplicate protection first):

* build failed → nothing was sent → the claim is released so a later
  retry may post;
* Telegram REJECTED the send (``BadRequest`` / ``ChatNotFound`` /
  ``Forbidden`` / …) → nothing was delivered → claim released;
* AMBIGUOUS failure (timeout / connection reset / unknown error, and
  any crash between send and record) → the claim is KEPT with state
  ``uncertain``: a retry can never double-post, at the cost of the
  post possibly being missing until an operator clears the claim.

``sync_post_async`` doubles as the healing path: an ACTIVE task with
no recorded message runs the exactly-once publisher again (held
``uncertain`` claims stay blocked), so owner actions naturally retry
an earlier failure without ever risking a duplicate.

Lifecycle — after the message exists, pause/resume/archive/delete/
edit call ``sync_post`` which EDITS that same message: paused →
notice + button disabled; archived/deleted → closure notice, no
button; active again → the full card with the startapp button.

Button — ``https://t.me/{bot}/startapp?startapp=task{id}`` opens
the Mini App directly on the task (username from
``TELEGRAM_BOT_USERNAME``; without a username the post is plain
text, still never posted anywhere else).
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Awaitable, Callable, Optional

import db
from task_capacity import claimed_capacity
from task_creation import reward_units_to_text

logger = logging.getLogger(__name__)

# async (chat_id, text, reply_markup=None) -> message-id-ish
SendFn = Callable[..., Awaitable]
EditFn = Callable[..., Awaitable]


def configured_channel() -> str:
    """The official destination — '' when publishing is disabled.

    ``config.get_official_channel()`` supplies the confirmed project
    default (``@Market_Task_bot``) unless the environment overrides
    it — an explicitly empty env value turns publishing off.
    """
    from config import get_official_channel

    return (get_official_channel() or "").strip()


def _startapp_url(task_id: int) -> Optional[str]:
    from config import get_bot_username

    username = (get_bot_username() or "").strip().lstrip("@")
    if not username:
        return None
    return f"https://t.me/{username}/startapp?startapp=task{task_id}"


def _build_text(task: dict, *, state: str) -> str:
    """The channel card: title, price, plan progress, description."""
    lines = [f"📌 {task.get('title') or ''}"]
    reward = reward_units_to_text(int(task.get("reward_units") or 0))
    price_line = f"💰 المكافأة: {reward} USDT للتنفيذ الواحد"
    max_exec = task.get("max_executions")
    if max_exec:
        try:
            used = claimed_capacity(int(task["id"]))
        except Exception:  # pragma: no cover — display-only fallback
            used = 0
        remaining = max(0, int(max_exec) - used)
        price_line += (
            f" · التنفيذات: {used} من {int(max_exec)} · متبقٍ {remaining}"
        )
    lines.append(price_line)
    description = (task.get("description") or "").strip()
    if description:
        lines.append(f"📝 {description[:200]}")
    if state == "paused":
        lines.append(
            "\n⏸️ المهمة موقوفة مؤقتًا — لا يمكن بدء تنفيذ جديد حاليًا."
        )
    elif state == "closed":
        lines.append("\n🚫 أُغلقت هذه المهمة.")
    return "\n".join(lines)


def _task_state(task: Optional[dict]) -> str:
    if task is None:
        return "closed"
    if task.get("deleted_at") or task.get("archived_at"):
        return "closed"
    if task.get("paused") or not task.get("active", True):
        return "paused"
    return "active"


def _reply_markup(task_id: int):
    """startapp button when the bot username is known, else None."""
    url = _startapp_url(task_id)
    if not url:
        return None
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔓 فتح المهمة", url=url)]]
    )


# ── claim ledger (idempotency) ──────────────────────────────────────


def get_post(task_id: int):
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT task_id, message_id, state FROM task_channel_posts "
            "WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def claim(task_id: int) -> bool:
    """Win the ONE publish slot for this task (PK guard)."""
    try:
        with db.transaction() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO task_channel_posts (task_id) "
                "VALUES (?)",
                (task_id,),
            )
            return cur.rowcount == 1
    except Exception:  # pragma: no cover — never break the caller
        logger.exception("channel claim failed for task %d", task_id)
        return False


def release_claim(task_id: int) -> None:
    """Undo a claim whose send never happened (retry may post)."""
    try:
        with db.transaction() as conn:
            conn.execute(
                "DELETE FROM task_channel_posts "
                "WHERE task_id = ? AND message_id IS NULL",
                (task_id,),
            )
    except Exception:  # pragma: no cover
        logger.exception(
            "channel claim release failed for task %d", task_id
        )


def record(task_id: int, message_id: int) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE task_channel_posts SET message_id = ?, "
            "state = 'active', updated_at = CURRENT_TIMESTAMP "
            "WHERE task_id = ?",
            (message_id, task_id),
        )


def _set_state(task_id: int, state: str) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE task_channel_posts SET state = ?, "
            "updated_at = CURRENT_TIMESTAMP WHERE task_id = ?",
            (state, task_id),
        )


# ── default transport (bot token from the environment) ──────────────


def _default_send() -> SendFn:
    from telegram import Bot

    token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")

    async def _send(chat_id, text, reply_markup=None):
        bot = Bot(token)
        try:
            message = await bot.send_message(
                chat_id=chat_id, text=text, reply_markup=reply_markup
            )
            return message.message_id
        finally:
            try:
                await bot.shutdown()
            except Exception:  # pragma: no cover
                pass

    return _send


def _default_edit() -> EditFn:
    from telegram import Bot

    token = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")

    async def _edit(chat_id, message_id, text, reply_markup=None):
        bot = Bot(token)
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
            )
            return True
        finally:
            try:
                await bot.shutdown()
            except Exception:  # pragma: no cover
                pass

    return _edit



# ── public entrypoints ──────────────────────────────────────────────


def _definitely_not_sent(exc: BaseException) -> bool:
    """True only when Telegram REJECTED the request — nothing could
    have been delivered, so releasing the claim for a retry is safe.

    Everything else (timeouts, connection resets, unknown errors) is
    AMBIGUOUS: the message may have gone out before the failure and
    the claim must stay held.
    """
    # Matched on the exception MRO's class names so subclasses are
    # covered too and no telegram attribute lookup can ever blow up
    # inside this handler.  Anything NOT in this set (Timeout, Network
    # errors, RuntimeError, …) is ambiguous and keeps the claim held.
    definitive = {
        "BadRequest",       # 4xx rejection — nothing was delivered
        "Forbidden",        # bot blocked / chat unavailable
        "InvalidToken",
        "UserDeactivated",
        "CantParseEntities",
        "RetryAfter",       # flood limit — the send was refused
        "ChatMigrated",
    }
    names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(names & definitive)


def _hold_claim(task_id: int) -> None:
    """Mark a claim whose delivery is unknown — future publish calls
    skip it (duplicate protection) until an operator clears it."""
    try:
        _set_state(task_id, "uncertain")
    except Exception:  # pragma: no cover — never break the caller
        logger.exception(
            "channel claim hold failed for task %d", task_id
        )


async def publish_task(
    task_id: int, *, send: Optional[SendFn] = None
) -> Optional[int]:
    """Post an APPROVED, active task to the official channel.

    Best-effort by contract: returns the message id, or None for
    every non-event.  Never raises — publishing must not be able to
    fail an approval that already committed, and never touches the
    task or funding rows (both already committed by then).

    See the module docstring for the failure taxonomy: a definitive
    rejection releases the claim (retry may post), an ambiguous one
    keeps it held as ``uncertain`` (never double-post).
    """
    channel = configured_channel()
    if not channel:
        return None
    task = db.get_task(task_id)
    if task is None or _task_state(task) != "active":
        # never publish a paused/archived/deleted task
        return None
    if not claim(task_id):
        # Already posted, currently posting, or held after an
        # ambiguous failure — the PK claim is the exactly-once guard.
        return None

    # Phase 1 — build: a failure here sent NOTHING.
    try:
        text = _build_text(task, state="active")
        markup = _reply_markup(task_id)
    except Exception:
        release_claim(task_id)
        logger.exception(
            "Channel post build failed for task %d — claim released",
            task_id,
        )
        return None

    # Phase 2 — send.
    sender = send if send is not None else _default_send()
    try:
        result = await sender(channel, text, reply_markup=markup)
    except Exception as exc:
        if _definitely_not_sent(exc):
            release_claim(task_id)
            logger.warning(
                "Channel publish rejected for task %d (%s: %s) — "
                "claim released so a retry may post",
                task_id, type(exc).__name__, exc,
            )
        else:
            _hold_claim(task_id)
            logger.exception(
                "Channel publish AMBIGUOUS failure for task %d — "
                "claim KEPT (state=uncertain): no duplicate will be "
                "posted; clear the claim row to post manually",
                task_id,
            )
        return None

    # Phase 3 — record: the message EXISTS.  A failure here must KEEP
    # the claim — releasing it would allow a second post.
    try:
        message_id = int(getattr(result, "message_id", result))
        record(task_id, message_id)
    except Exception:
        _hold_claim(task_id)
        logger.exception(
            "Channel post sent for task %d but message_id could not "
            "be recorded — claim KEPT (state=uncertain) to prevent "
            "a duplicate",
            task_id,
        )
        return None
    logger.info(
        "Published task %d to %s (message %d)",
        task_id, channel, message_id,
    )
    return message_id


async def sync_post_async(
    task_id: int,
    *,
    send: Optional[SendFn] = None,
    edit: Optional[EditFn] = None,
) -> bool:
    """Bring the official post in line with the task's CURRENT state.

    * message exists → EDIT that same message (pause disables the
      button, archive/delete close it, active restores the card);
      Telegram's "message is not modified" counts as success so a
      replayed action stays a clean no-op.
    * no recorded message and the task is ACTIVE → HEAL through the
      exactly-once publisher (the natural retry after an earlier
      send failure; ``uncertain`` claims stay blocked, so this can
      never double-post).
    * no channel, or no post and an inactive task → no-op (False).

    Never raises — safe to await from any handler.
    """
    channel = configured_channel()
    if not channel:
        return False
    task = db.get_task(task_id)
    state = _task_state(task)
    post = get_post(task_id)
    if post is None or post["message_id"] is None:
        if state != "active":
            # Nothing recorded and nothing worth publishing now.
            return False
        healed = await publish_task(task_id, send=send)
        return healed is not None
    text = (
        _build_text(task, state=state)
        if task is not None
        else "🚫 أُغلقت هذه المهمة."
    )
    # the open-app button exists only while the task is claimable
    markup = _reply_markup(task_id) if state == "active" else None
    try:
        editor = edit if edit is not None else _default_edit()
        await editor(
            channel, int(post["message_id"]), text, reply_markup=markup
        )
        _set_state(task_id, state)
        return True
    except Exception as exc:
        # Bot API answers a no-op edit with 400 "message is not
        # modified" (surfaced as BadRequest) — a replayed action that
        # already matches is a clean success, not a failure.
        if "message is not modified" in str(exc).lower():
            return True
        logger.exception(
            "Channel post sync failed for task %d", task_id
        )
        return False


def notify_state_change(task_id: int) -> bool:
    """Synchronous best-effort wrapper for Flask routes.

    Cheap guards FIRST (no channel / never posted → no event loop is
    ever started), then one ``asyncio.run`` of the async path.
    """
    if not configured_channel():
        return False
    # No post-row guard here on purpose: the async path decides
    # between EDIT / HEAL (active, never posted) / no-op itself —
    # a missing post for an ACTIVE task is exactly the retry case.
    try:
        return asyncio.run(sync_post_async(task_id))
    except Exception:  # pragma: no cover — routes never fail on this
        logger.exception("Channel notify failed for task %d", task_id)
        return False
