"""Registered groups — where every approved task version is published.

Store (``task_publish_groups``) plus the admin commands::

    /addgroup@<bot>        sent INSIDE the group: registers that group
    /addgroup @username    from the private chat (public group)
    /addgroup -100123…     from the private chat (any group, by id)
    /listgroups            registered groups
    /removegroup <id>      stop publishing there

Separate from ``required_channels`` on purpose: that list forces users
to subscribe, this one only receives posts.  Registering a group
affects approvals from then on; older tasks are not posted to it.

The bot is an ORDINARY member of these groups, so:

* registering never looks up the bot's own membership (Telegram answers
  ``CHAT_ADMIN_REQUIRED``) and never posts a trial message.  Whether it
  may write there shows when a version is sent: ``task_channel_post``
  records a refusal, with its reason, in ``task_publications``;
* a bare ``/addgroup`` may not reach it inside a group (Telegram's
  privacy mode); ``/addgroup@<bot>`` always does.
"""

from __future__ import annotations

import logging
import re
import sqlite3

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import db
from config import get_official_channel, is_admin

logger = logging.getLogger(__name__)

GROUP_TYPES = ("group", "supergroup")

MSG_ADMIN_ONLY = "⛔ هذا الأمر للمشرفين فقط."
MSG_USAGE = (
    "أضف البوت إلى المجموعة كعضو عادي، ثم أرسل داخلها الأمر "
    "متبوعًا باسم البوت:\n"
    "/addgroup@اسم_البوت\n"
    "أو أرسل هنا:\n"
    "/addgroup @username\n"
    "/addgroup -1001234567890"
)
MSG_REMOVE_USAGE = "استخدم: /removegroup رقم_المجموعة\nالأرقام في /listgroups"
MSG_EMPTY = "📭 لا توجد مجموعات مسجّلة للنشر.\n\n" + MSG_USAGE
MSG_NOT_GROUP = "❌ هذه المحادثة ليست مجموعة."
MSG_OFFICIAL = "ℹ️ هذه هي وجهة النشر الرسمية، والمهام تُنشر فيها أصلًا."

_REF_RE = re.compile(r"-[0-9]{5,19}|@?[A-Za-z][A-Za-z0-9_]{4,31}")


# ── Store ─────────────────────────────────────────────────────────────


def list_groups(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT chat_id, title, username, chat_type, added_by, created_at "
        "FROM task_publish_groups ORDER BY created_at, chat_id"
    ).fetchall()


def add_group(
    chat_id: int, title: str, username: str | None, chat_type: str,
    added_by: int,
) -> bool:
    """Register (or refresh) a group.  True when it is new."""
    with db.transaction() as conn:
        known = conn.execute(
            "SELECT 1 FROM task_publish_groups WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        conn.execute(
            "INSERT INTO task_publish_groups "
            "(chat_id, title, username, chat_type, added_by) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title, "
            "username = excluded.username, chat_type = excluded.chat_type",
            (chat_id, title, username, chat_type, added_by),
        )
    return known is None


def remove_group(chat_id: int) -> bool:
    """Stop publishing to a group.  Its publication log is kept, so
    registering it again cannot repeat a version it already has."""
    with db.transaction() as conn:
        return conn.execute(
            "DELETE FROM task_publish_groups WHERE chat_id = ?", (chat_id,)
        ).rowcount == 1


def migrate_chat(old_chat_id: str, new_chat_id: int) -> bool:
    """Follow a group that Telegram upgraded to a supergroup.

    Its registration and publication rows move to the new id together,
    so the once-per-chat guard follows the same group.
    """
    with db.transaction() as conn:
        moved = conn.execute(
            "UPDATE OR IGNORE task_publish_groups "
            "SET chat_id = ?, chat_type = 'supergroup' WHERE chat_id = ?",
            (new_chat_id, old_chat_id),
        ).rowcount
        if not moved:
            # Not a registered group, or its new id already is one:
            # drop the dead registration and leave the log as it is.
            conn.execute(
                "DELETE FROM task_publish_groups WHERE chat_id = ?",
                (old_chat_id,),
            )
            return False
        conn.execute(
            "UPDATE OR IGNORE task_publications SET chat_id = ? "
            "WHERE chat_id = ?",
            (str(new_chat_id), old_chat_id),
        )
    logger.info("Group %s migrated to %s", old_chat_id, new_chat_id)
    return True


# ── Admin commands ────────────────────────────────────────────────────


def _is_official(chat) -> bool:
    channel = (get_official_channel() or "").strip()
    username = getattr(chat, "username", None) or ""
    return bool(channel) and (
        channel == str(chat.id)
        or (username and channel.lstrip("@").lower() == username.lower())
    )


async def _admin_private(update: Update) -> bool:
    """Private admin chat only; other chats stay silent."""
    if update.effective_chat.type != "private":
        return False
    if not is_admin(update.effective_user.id):
        await update.message.reply_text(MSG_ADMIN_ONLY)
        return False
    return True


async def add_group_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """/addgroup — register a group for task publishing (admins only)."""
    message = update.message
    user = update.effective_user
    # MT-DIAG-01: safe diagnostics — metadata only, no message text/tokens.
    logger.info(
        "DIAG add_group_command chat_type=%s chat_id=%s user_id=%s",
        getattr(update.effective_chat, "type", None),
        getattr(update.effective_chat, "id", None),
        user.id if user is not None else None,
    )
    if message is None or user is None:
        logger.warning("DIAG add_group_command: missing message/user")
        return
    if update.effective_chat.type in GROUP_TYPES:
        if not is_admin(user.id):
            logger.warning(
                "DIAG add_group_command: user %s is not a bot admin in group %s; silent",
                user.id,
                update.effective_chat.id,
            )
            return  # never answer strangers inside a group
        logger.info("DIAG add_group_command: admin confirmed for user %s in group %s", user.id, update.effective_chat.id)
        chat = update.effective_chat
    else:
        if not await _admin_private(update):
            logger.warning(
                "DIAG add_group_command: private admin gate refused user %s",
                user.id if user is not None else None,
            )
            return
        ref = " ".join(context.args or [])
        if not _REF_RE.fullmatch(ref):
            await message.reply_text(MSG_USAGE)
            return
        try:
            chat = await context.bot.get_chat(
                int(ref) if ref.startswith("-") else f"@{ref.lstrip('@')}"
            )
        except TelegramError as exc:
            await message.reply_text(
                "❌ تعذر الوصول للمجموعة. تأكد أن البوت مضاف إليها.\n\n"
                f"تفاصيل الخطأ: {exc}"
            )
            return
        if chat.type not in GROUP_TYPES:
            await message.reply_text(MSG_NOT_GROUP)
            return
    if _is_official(chat):
        logger.info("DIAG add_group_command: official destination, not registering")
        await message.reply_text(MSG_OFFICIAL)
        return
    logger.info("DIAG add_group_command: proceeding to register group %s", chat.id)
    title = chat.title or str(chat.id)
    created = add_group(
        chat.id, title, getattr(chat, "username", None), chat.type, user.id
    )
    db.write_audit_log(user.id, "publish_group_add", "group", chat.id, None)
    logger.info("Publish group %s registered by %d", chat.id, user.id)
    try:
        await message.reply_text(
            f"✅ سُجّلت المجموعة «{title}» ({chat.id}).\n"
            "ستُنشر فيها كل نسخة مهمة تُعتمد من الآن، بشرط أن يكون "
            "البوت عضوًا فيها ومسموحًا له بإرسال الرسائل."
            if created
            else f"ℹ️ المجموعة «{title}» مسجّلة مسبقًا."
        )
    except TelegramError as exc:
        # Already registered; the bot just may not write in this chat.
        logger.warning(
            "Publish group %s registered, reply refused: %s", chat.id, exc
        )


async def list_groups_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """/listgroups — registered groups (private admin chat only)."""
    if update.message is None or not await _admin_private(update):
        return
    with db.get_connection() as conn:
        groups = list_groups(conn)
    if not groups:
        await update.message.reply_text(MSG_EMPTY)
        return
    lines = [f"📣 مجموعات النشر ({len(groups)}):", ""]
    for group in groups:
        handle = f" · @{group['username']}" if group["username"] else ""
        lines.append(f"• {group['title']}{handle}\n  {group['chat_id']}")
    lines += ["", "للإزالة: /removegroup رقم_المجموعة"]
    await update.message.reply_text("\n".join(lines))


async def remove_group_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """/removegroup <id> — stop publishing there."""
    if update.message is None or not await _admin_private(update):
        return
    raw = " ".join(context.args or [])
    if not re.fullmatch(r"-[0-9]{5,19}", raw):
        await update.message.reply_text(MSG_REMOVE_USAGE)
        return
    if not remove_group(int(raw)):
        await update.message.reply_text("❌ هذه المجموعة غير مسجّلة.")
        return
    db.write_audit_log(
        update.effective_user.id, "publish_group_remove", "group", int(raw),
        None,
    )
    await update.message.reply_text("✅ أُزيلت المجموعة من وجهات النشر.")
    logger.info(
        "Publish group %s removed by %d", raw, update.effective_user.id
    )
