"""Publishing of approved task VERSIONS to the official channel and to
every registered group — at most once per version per chat.

Destinations — the official channel (env ``TASKCOIN_OFFICIAL_CHANNEL``,
a ``-100...`` chat id or an ``@username``; an empty value disables it)
plus every row of ``task_publish_groups`` (``publish_groups``).  With
no destination every entrypoint is a silent no-op: the module NEVER
invents one.  The bot token is the ``TELEGRAM_BOT_TOKEN`` the bot
already runs on, so publishing needs no new credentials.

Exactly-once — ``task_publications`` has PRIMARY KEY ``(task_id,
approval_version, chat_id)``.  The approval transaction queues one
``pending`` row per destination (``queue_approved_version``), and a
send must first move its row ``pending``/``failed`` → ``sending`` in one
atomic UPDATE that also requires:

* the version is the task's LATEST approved one, and
* the task is live and not waiting for a new approval.

So a replayed approval, a retry or a restart cannot post a version
twice, and an older version can never be posted again.

Failure taxonomy (duplicate protection first):

* build failed, or Telegram REJECTED the send (``BadRequest`` /
  ``Forbidden`` / ``RetryAfter`` / …) → nothing was delivered →
  ``failed``: a later retry may post.  A chat where the bot may not
  write, or is not a member, is recorded with that reason;
* AMBIGUOUS failure (timeout / connection reset / unknown error, and
  any crash between send and record) → ``uncertain``: never retried, at
  the cost of the post possibly being missing from that chat.

The rows double as the delivery log (``task_versions.history``).

Retries happen in ``resume_publications`` (service start), in
``sync_post_async`` (any later action on the task) and from the admin
publication log.

Lifecycle — existing messages are EDITED, never re-sent: paused /
under review → notice, no button; archived/deleted → closure notice;
active again → the full card; an older version → "superseded" notice.
A card is always rendered from its version's approved snapshot, so an
unapproved edit never reaches a chat.

Button — ``https://t.me/{bot}/startapp?startapp=task{id}`` opens the
Mini App directly on the task (username from ``TELEGRAM_BOT_USERNAME``;
without a username the post is plain text).
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from typing import Awaitable, Callable, Optional

import db
import publish_groups
import task_versions
from task_capacity import claimed_capacity
from task_creation import reward_units_to_text

logger = logging.getLogger(__name__)

# async (chat_id, text, reply_markup=None) -> message-id-ish
SendFn = Callable[..., Awaitable]
EditFn = Callable[..., Awaitable]

# Parallel Bot API calls per task — well below Telegram's ~30 msg/s.
_MAX_PARALLEL = 5

_NOTICES = {
    "paused": "\n⏸️ المهمة موقوفة مؤقتًا — لا يمكن بدء تنفيذ جديد حاليًا.",
    "review": "\n🔍 المهمة قيد المراجعة بعد تعديلها — لا يمكن بدء تنفيذ جديد حاليًا.",
    "closed": "\n🚫 أُغلقت هذه المهمة.",
    "superseded": "\n🔄 صدرت نسخة محدّثة من هذه المهمة.",
}


# ── destinations ────────────────────────────────────────────────────


def configured_channel() -> str:
    """The official destination — '' when publishing is disabled.

    ``config.get_official_channel()`` supplies the confirmed project
    default (``@Market_Task_bot``) unless the environment overrides
    it — an explicitly empty env value turns the channel off.
    """
    from config import get_official_channel

    return (get_official_channel() or "").strip()


def destinations(conn: sqlite3.Connection) -> list[str]:
    """Every chat a newly approved version goes to."""
    channel = configured_channel()
    chats = [channel] if channel else []
    chats += [str(g["chat_id"]) for g in publish_groups.list_groups(conn)]
    return list(dict.fromkeys(chats))


# ── card ────────────────────────────────────────────────────────────


def _startapp_url(task_id: int) -> Optional[str]:
    from config import get_bot_username

    username = (get_bot_username() or "").strip().lstrip("@")
    if not username:
        return None
    return f"https://t.me/{username}/startapp?startapp=task{task_id}"


def _build_text(task_id: int, content: dict, *, state: str) -> str:
    """The card: title, price, plan progress, description."""
    lines = [f"📌 {content.get('title') or ''}"]
    reward = reward_units_to_text(int(content.get("reward_units") or 0))
    price_line = f"💰 المكافأة: {reward} USDT للتنفيذ الواحد"
    max_exec = content.get("max_executions")
    if max_exec:
        try:
            used = claimed_capacity(task_id)
        except Exception:  # pragma: no cover — display-only fallback
            used = 0
        remaining = max(0, int(max_exec) - used)
        price_line += (
            f" · التنفيذات: {used} من {int(max_exec)} · متبقٍ {remaining}"
        )
    lines.append(price_line)
    description = (content.get("description") or "").strip()
    if description:
        lines.append(f"📝 {description[:200]}")
    if state in _NOTICES:
        lines.append(_NOTICES[state])
    return "\n".join(lines)


def _task_state(task: Optional[dict]) -> str:
    if task is None:
        return "closed"
    if task.get("deleted_at") or task.get("archived_at"):
        return "closed"
    if task.get("needs_review_at"):
        return "review"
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


# ── approvals → queued publications ─────────────────────────────────


def _queue(
    conn: sqlite3.Connection, task_id: int, version: int, chats: list[str]
) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO task_publications "
        "(task_id, approval_version, chat_id) VALUES (?, ?, ?)",
        [(task_id, version, chat) for chat in chats],
    )


def queue_approved_version(
    conn: sqlite3.Connection, task_id: int, approved_by: int | None
) -> int:
    """Record the approval as the next version and queue its posts.

    Runs inside the approval transaction, so an approval and its
    publication queue exist together or not at all.  Unsent posts of
    older versions are cancelled for good.  Returns the new version;
    the caller sends it after commit with :func:`sync_post_async`.
    """
    version = task_versions.record_approval(conn, task_id, approved_by)
    conn.execute(
        "UPDATE task_publications SET state = 'cancelled', "
        "updated_at = CURRENT_TIMESTAMP "
        "WHERE task_id = ? AND approval_version < ? "
        "AND state IN ('pending', 'failed')",
        (task_id, version),
    )
    _queue(conn, task_id, version, destinations(conn))
    return version


def approve_pending_edit(
    task_id: int, approved_by: int, expected: dict
) -> int:
    """Admin approval of an edit made directly on the task row.

    *expected* is the content the admin was shown; anything else is
    refused, so a second press or a newer edit is never approved
    unseen.  Raises ``TaskVersionError`` (Arabic, displayable).
    """
    with db.transaction() as conn:
        task_versions.require_approvable(conn, task_id, expected)
        version = queue_approved_version(conn, task_id, approved_by)
        task_versions.sync_request_payload(conn, task_id)
    return version


def _has_destination() -> bool:
    with db.get_connection() as conn:
        return bool(destinations(conn))


def _prepare(task_id: int) -> int:
    """Current version, with a destination row to publish or edit.

    A version nobody queued (approved before versioning existed, or
    while no destination was configured) falls back to the official
    channel only: registering a group later never floods it with
    older tasks.
    """
    with db.transaction() as conn:
        version = task_versions.ensure_baseline(conn, task_id)
        channel = configured_channel()
        if version and channel and conn.execute(
            "SELECT 1 FROM task_publications "
            "WHERE task_id = ? AND approval_version = ? LIMIT 1",
            (task_id, version),
        ).fetchone() is None:
            _queue(conn, task_id, version, [channel])
    return version


# ── publication rows (idempotency + log) ────────────────────────────


def _claim(task_id: int, version: int, chat_id: str) -> bool:
    """Win the ONE send slot of this version in this chat."""
    with db.transaction() as conn:
        cur = conn.execute(
            "UPDATE task_publications SET state = 'sending', "
            "attempts = attempts + 1, last_error = NULL, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE task_id = ? AND approval_version = ? AND chat_id = ? "
            "AND state IN ('pending', 'failed') "
            "AND approval_version = ("
            "    SELECT MAX(a.approval_version) FROM task_approvals a "
            "    WHERE a.task_id = task_publications.task_id) "
            "AND EXISTS ("
            "    SELECT 1 FROM tasks t "
            "    WHERE t.id = task_publications.task_id "
            "    AND t.active = 1 AND t.paused = 0 "
            "    AND t.archived_at IS NULL AND t.deleted_at IS NULL "
            "    AND t.needs_review_at IS NULL)",
            (task_id, version, chat_id),
        )
        return cur.rowcount == 1


def _record_sent(
    task_id: int, version: int, chat_id: str, message_id: int
) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE task_publications SET state = 'published', "
            "message_id = ?, display = 'active', last_error = NULL, "
            "published_at = CURRENT_TIMESTAMP, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE task_id = ? AND approval_version = ? AND chat_id = ?",
            (message_id, task_id, version, chat_id),
        )


def _record_failure(
    task_id: int, version: int, chat_id: str, state: str, error: str
) -> None:
    """``failed`` (retryable) or ``uncertain`` (never retried)."""
    try:
        with db.transaction() as conn:
            conn.execute(
                "UPDATE task_publications SET state = ?, last_error = ?, "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE task_id = ? AND approval_version = ? "
                "AND chat_id = ?",
                (state, error[:300], task_id, version, chat_id),
            )
    except Exception:  # pragma: no cover — row stays 'sending' = blocked
        logger.exception(
            "Publication failure not recorded: task=%d v%d chat=%s",
            task_id, version, chat_id,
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


def _definitely_not_sent(exc: BaseException) -> bool:
    """True only when Telegram REJECTED the request — nothing could
    have been delivered, so a retry is safe.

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


# Shown under the chat's name in the log card, which cuts the whole
# line at 120 characters — keep these short.
REASON_NO_RIGHTS = "البوت لا يملك صلاحية إرسال الرسائل هنا"
REASON_NOT_MEMBER = "البوت ليس عضوًا هنا أو لا يمكنه الوصول"

# Telegram's wording for a chat the bot cannot post to (lower case).
_REJECTION_REASONS = (
    (REASON_NO_RIGHTS, (
        "not enough rights",
        "no rights to send",
        "need administrator rights",
        "chat_admin_required",
        "chat_write_forbidden",
        "chat_send_",  # CHAT_SEND_PLAIN_FORBIDDEN and the like
        "chat_restricted",
    )),
    (REASON_NOT_MEMBER, (
        "bot was kicked",
        "bot is not a member",
        "chat not found",
    )),
)


def _rejection_text(exc: BaseException) -> str:
    """What the publication log says about a rejected send: the reason
    an admin can act on, when it is known, plus Telegram's own text."""
    error = f"{type(exc).__name__}: {exc}"
    for reason, markers in _REJECTION_REASONS:
        if any(marker in error.lower() for marker in markers):
            return f"{reason} ({error})"
    return error


# ── sending ─────────────────────────────────────────────────────────


async def _deliver(
    task_id: int, version: int, chat_id: str, text: str, markup,
    sender: SendFn,
) -> bool:
    """Send ONE version to ONE chat.  True when it was delivered."""
    try:
        if not _claim(task_id, version, chat_id):
            # Already posted, being posted, held after an ambiguous
            # failure, superseded, or no longer publishable.
            return False
    except Exception:
        logger.exception(
            "Publish claim failed: task=%d v%d chat=%s",
            task_id, version, chat_id,
        )
        return False
    try:
        result = await sender(chat_id, text, reply_markup=markup)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        new_chat_id = getattr(exc, "new_chat_id", None)
        if _definitely_not_sent(exc):
            _record_failure(
                task_id, version, chat_id, "failed", _rejection_text(exc)
            )
            logger.warning(
                "Publish rejected: task=%d v%d chat=%s (%s) — may retry",
                task_id, version, chat_id, error,
            )
            if isinstance(new_chat_id, int):
                # The group became a supergroup with a new id: move its
                # registration and rows, then send to the new id.
                moved = publish_groups.migrate_chat(chat_id, new_chat_id)
                if moved:
                    return await _deliver(
                        task_id, version, str(new_chat_id), text, markup,
                        sender,
                    )
        else:
            _record_failure(task_id, version, chat_id, "uncertain", error)
            logger.exception(
                "Publish AMBIGUOUS failure: task=%d v%d chat=%s — held as "
                "uncertain, no duplicate will be posted",
                task_id, version, chat_id,
            )
        return False

    # The message EXISTS.  A failure from here on must KEEP the claim —
    # releasing it would allow a second post.
    try:
        message_id = int(getattr(result, "message_id", result))
        _record_sent(task_id, version, chat_id, message_id)
    except Exception as exc:
        _record_failure(
            task_id, version, chat_id, "uncertain",
            f"sent but not recorded: {type(exc).__name__}",
        )
        logger.exception(
            "Post sent but not recorded: task=%d v%d chat=%s — held as "
            "uncertain to prevent a duplicate",
            task_id, version, chat_id,
        )
        return False
    logger.info(
        "Published task %d v%d to %s (message %d)",
        task_id, version, chat_id, message_id,
    )
    return True


async def _gather(jobs: list) -> list[bool]:
    gate = asyncio.Semaphore(_MAX_PARALLEL)

    async def _run(job):
        async with gate:
            return await job

    return list(await asyncio.gather(*(_run(job) for job in jobs)))


async def publish_task(
    task_id: int, *, send: Optional[SendFn] = None
) -> int:
    """Send the latest approved version wherever it is still unsent.

    Returns how many chats received it now (0 for every non-event).
    Never raises — publishing must not be able to fail an approval
    that already committed, and never touches task or funding rows.
    """
    try:
        if not _has_destination():
            return 0
        if _task_state(db.get_task(task_id)) != "active":
            # never publish a paused/archived/deleted/unapproved task
            return 0
        version = _prepare(task_id)
        with db.get_connection() as conn:
            chats = destinations(conn)
            waiting = [
                row["chat_id"]
                for row in conn.execute(
                    "SELECT chat_id FROM task_publications "
                    "WHERE task_id = ? AND approval_version = ? "
                    "AND state IN ('pending', 'failed')",
                    (task_id, version),
                )
                if row["chat_id"] in chats
            ]
            content = task_versions.snapshot(conn, task_id, version)
        if not waiting:
            return 0
        text = _build_text(task_id, content, state="active")
        markup = _reply_markup(task_id)
        sender = send if send is not None else _default_send()
        return sum(
            await _gather(
                [
                    _deliver(task_id, version, chat, text, markup, sender)
                    for chat in waiting
                ]
            )
        )
    except Exception:
        logger.exception("Publishing failed for task %d", task_id)
        return 0


# ── keeping existing messages in line ───────────────────────────────


async def _edit_post(task_id: int, post: dict, state: str,
                     editor: EditFn) -> bool:
    text = _build_text(task_id, post["content"], state=state)
    # the open-app button exists only while the task is claimable
    markup = _reply_markup(task_id) if state == "active" else None
    try:
        await editor(
            post["chat_id"], int(post["message_id"]), text,
            reply_markup=markup,
        )
    except Exception as exc:
        # Bot API answers a no-op edit with 400 "message is not
        # modified" (surfaced as BadRequest) — a replayed action that
        # already matches is a clean success, not a failure.
        if "message is not modified" not in str(exc).lower():
            logger.exception(
                "Post sync failed: task=%d v%d chat=%s",
                task_id, post["approval_version"], post["chat_id"],
            )
            return False
    with db.transaction() as conn:
        conn.execute(
            "UPDATE task_publications SET display = ?, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE task_id = ? AND approval_version = ? AND chat_id = ?",
            (state, task_id, post["approval_version"], post["chat_id"]),
        )
    return True


async def sync_post_async(
    task_id: int,
    *,
    send: Optional[SendFn] = None,
    edit: Optional[EditFn] = None,
) -> bool:
    """Bring every chat in line with the task's CURRENT state.

    * ACTIVE task → send the latest approved version wherever it is
      still unsent (new approval, or a retry after a failure;
      ``uncertain`` rows stay blocked, so this can never double-post);
    * messages of the latest version → EDITED to the current state;
    * messages of older versions → marked superseded, once.

    Returns True when something was delivered or edited.  Never
    raises — safe to await from any handler.
    """
    try:
        if not _has_destination():
            return False
        version = _prepare(task_id)
        state = _task_state(db.get_task(task_id))
        with db.get_connection() as conn:
            chats = destinations(conn)
            posts = [
                {
                    **dict(row),
                    "content": task_versions.snapshot(
                        conn, task_id, row["approval_version"]
                    ),
                }
                for row in conn.execute(
                    "SELECT approval_version, chat_id, message_id, display "
                    "FROM task_publications WHERE task_id = ? "
                    "AND state = 'published' ORDER BY approval_version",
                    (task_id,),
                ).fetchall()
                if row["chat_id"] in chats
            ]
        sent = await publish_task(task_id, send=send)
        targets = [
            (post, state if post["approval_version"] == version
             else "superseded")
            for post in posts
        ]
        targets = [
            (post, wanted) for post, wanted in targets
            if wanted != "superseded" or post["display"] != "superseded"
        ]
        if not targets:
            return sent > 0
        editor = edit if edit is not None else _default_edit()
        edited = await _gather(
            [
                _edit_post(task_id, post, wanted, editor)
                for post, wanted in targets
            ]
        )
        return sent > 0 or any(edited)
    except Exception:
        logger.exception("Post sync failed for task %d", task_id)
        return False


def notify_state_change(task_id: int) -> bool:
    """Synchronous best-effort wrapper for Flask routes.

    Cheap guard FIRST (no destination → no event loop is ever
    started), then one ``asyncio.run`` of the async path.
    """
    try:
        if not _has_destination():
            return False
        return asyncio.run(sync_post_async(task_id))
    except Exception:  # pragma: no cover — routes never fail on this
        logger.exception("Channel notify failed for task %d", task_id)
        return False


async def resume_publications(
    *, send: Optional[SendFn] = None, edit: Optional[EditFn] = None
) -> None:
    """Service start: finish queued posts of the LATEST versions only.

    A row left in ``sending`` belongs to a process that died mid-send:
    the message may exist, so it is held as ``uncertain`` instead of
    being sent again.  Never raises.
    """
    try:
        with db.get_connection() as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'task_publications'"
            ).fetchone() is None:
                # bot.main() runs init_db first; a database that was
                # never initialised has nothing to resume.
                return
        with db.transaction() as conn:
            conn.execute(
                "UPDATE task_publications SET state = 'uncertain', "
                "last_error = 'interrupted while sending', "
                "updated_at = CURRENT_TIMESTAMP WHERE state = 'sending'"
            )
            task_ids = [
                row["task_id"]
                for row in conn.execute(
                    "SELECT DISTINCT task_id FROM task_publications "
                    "WHERE state IN ('pending', 'failed') ORDER BY task_id"
                )
            ]
        for task_id in task_ids:
            await sync_post_async(task_id, send=send, edit=edit)
    except Exception:
        logger.exception("Resuming task publications failed")
