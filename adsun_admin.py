"""
Adsun ad management — the «إدارة إعلانات Adsun» admin section
=============================================================

Part of the Admin Control Center: ``/control`` → ``ctl:adsun``.
``admin_control`` checks the private chat and ``config.is_admin`` before
calling :func:`handle_op`; :func:`adsun_text_input` checks both itself.

Four settings, all stored in ``platform_settings``:

* show ads (on / off)
* pay rewards (on / off) — independent, so ads can be tested unpaid
* reward per completed view, in USDT
* rewards per user per 24 hours (0 = no limit)

Until a value is saved here, ``adsun_service`` keeps the previous
behaviour (both on; value and limit from the server environment).

Every change is previewed and then confirmed once: a confirm button
applies only the change shown on its own card, and nothing if the
setting changed since.  It is written through the admin-only
``platform_settings.set_setting`` and recorded in ``admin_audit_log``
inside the same transaction.  No secret is read into a screen or a log:
the panel only says whether the server side is set up.

Callback grammar (under ``ctl:``)::

    adsun                          panel
    adsun:ads:on | adsun:ads:off   preview the ads switch
    adsun:reward:on | ...:off      preview the rewards switch
    adsun:edit:amount | :limit     wait for a typed value
    adsun:confirm:<8 hex>          apply the previewed change
    adsun:cancel                   drop it, back to the panel
    adsun:back                     drop it, back to the Control Center
"""

from __future__ import annotations

import json
import logging
import re
import secrets

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import adsun_service
import db
import platform_settings as ps
from config import is_admin

logger = logging.getLogger(__name__)

OP = "adsun"
BACK_OP = "adsun:back"
CANCEL_OP = "adsun:cancel"
_TOGGLE_RE = re.compile(r"adsun:(ads|reward):(on|off)")
_EDIT_RE = re.compile(r"adsun:edit:(amount|limit)")
_CONFIRM_RE = re.compile(r"adsun:confirm:([0-9a-f]{8})")
_PREFIX = "ctl:"  # admin_control.CALLBACK_PREFIX (it imports this module)

_SWITCHES = {"ads": ps.ADSUN_ADS_ENABLED, "reward": ps.ADSUN_REWARD_ENABLED}
_VALUES = {
    "amount": ps.ADSUN_REWARD_UNITS,
    "limit": ps.ADSUN_DAILY_REWARD_LIMIT,
}

_LABELS = {
    ps.ADSUN_ADS_ENABLED: "عرض الإعلانات",
    ps.ADSUN_REWARD_ENABLED: "منح المكافآت",
    ps.ADSUN_REWARD_UNITS: "مكافأة المشاهدة",
    ps.ADSUN_DAILY_REWARD_LIMIT: "الحد اليومي لكل مستخدم",
}

# The one staged change, in the handler context (never in a payload).
PENDING_KEY = "admin_adsun_pending"

AUDIT_ACTION = "adsun_setting_update"
AUDIT_TARGET = "adsun_setting"

HEADER = "📺 إدارة إعلانات Adsun"
TEST_MODE_NOTE = "🧪 وضع التجربة: تعمل الإعلانات دون إضافة أي رصيد."
MISPLACED_BLOCK_NOTE = (
    "⚠️ ADSUN_MINIAPP_BLOCK_ID لبلوك Reward فقط — ضع بلوك int- في "
    "ADSUN_INTERSTITIAL_BLOCK_ID."
)
MSG_STALE = "⚠️ لا توجد عملية معلّقة للتأكيد."
MSG_CHANGED = "⚠️ تغيّر الإعداد منذ المعاينة — لم يُحفظ شيء."
MSG_NO_CHANGE = "ℹ️ القيمة مطبقة بالفعل."
MSG_SAVED = "✅ تم حفظ الإعداد"
MSG_CANCELLED = "❌ تم الإلغاء"
MSG_ERROR = "⛔ حدث خطأ، حاول مرة أخرى."
_INVALID = {
    ps.ADSUN_REWARD_UNITS: (
        "❌ قيمة غير صالحة. أرسل مبلغًا بالـ USDT من 0.00000001 إلى 1 "
        "(8 منازل عشرية كحد أقصى)."
    ),
    ps.ADSUN_DAILY_REWARD_LIMIT: (
        "❌ قيمة غير صالحة. أرسل عددًا صحيحًا من 0 إلى "
        f"{ps.ADSUN_DAILY_LIMIT_MAX} (0 = بلا حد)."
    ),
}
_PROMPTS = {
    ps.ADSUN_REWARD_UNITS: (
        "أرسل مكافأة المشاهدة الواحدة بالـ USDT، مثل 0.005 "
        "(من 0.00000001 إلى 1)."
    ),
    ps.ADSUN_DAILY_REWARD_LIMIT: (
        "أرسل أقصى عدد مكافآت للمستخدم الواحد خلال 24 ساعة "
        "(عدد صحيح، 0 = بلا حد)."
    ),
}
_NOTES = {
    (ps.ADSUN_ADS_ENABLED, "0"): (
        "لن يُعرض أي إعلان جديد. مكافأة إعلان سبق عرضه تُضاف ما دام "
        "منح المكافآت مفعّلًا."
    ),
    (ps.ADSUN_REWARD_ENABLED, "0"): (
        "المشاهدات التي تتأكد أثناء الإيقاف لا تُضاف لها مكافأة، "
        "ولا تُعوَّض لاحقًا."
    ),
    ps.ADSUN_REWARD_UNITS: (
        "تُطبَّق على المكافآت التي تُضاف بعد الحفظ؛ ما أُضيف سابقًا "
        "لا يتغير."
    ),
    ps.ADSUN_DAILY_REWARD_LIMIT: "يُحسب على آخر 24 ساعة لكل مستخدم.",
}


def is_op(op: str) -> bool:
    """True for every ``ctl:`` operation of this section."""
    return op in (OP, BACK_OP, CANCEL_OP) or any(
        pattern.fullmatch(op)
        for pattern in (_TOGGLE_RE, _EDIT_RE, _CONFIRM_RE)
    )


# ── Display ──────────────────────────────────────────────────────────


def _usdt(units: int) -> str:
    whole, frac = divmod(units, ps.USDT_UNITS_PER_USDT)
    return f"{whole}.{frac:08d} USDT"


def _is_on(key: str) -> bool:
    if key == ps.ADSUN_ADS_ENABLED:
        return adsun_service.ads_enabled()
    return adsun_service.rewards_enabled()


def _switch_text(on: bool) -> str:
    return "✅ مفعّل" if on else "⛔ متوقف"


def _limit_text(limit: int | None) -> str:
    return str(limit) if limit else "بلا حد"


def _current_text(key: str) -> str:
    """The value in effect now, and whether it comes from the server."""
    from_server = ""
    if ps.get_setting(key) is None:
        from_server = " (من إعداد الخادم)"
    if key == ps.ADSUN_DAILY_REWARD_LIMIT:
        return _limit_text(adsun_service.reward_daily_cap()) + from_server
    try:
        units = adsun_service.reward_amount_units()
    except adsun_service.AdsunNotConfiguredError:
        return "غير مضبوط ⚠️"
    return _usdt(units) + from_server


def _delivery_text() -> str:
    if adsun_service.miniapp_path_ready():
        return "داخل التطبيق (SDK)"
    if adsun_service.is_configured_for_ads():
        return "رسالة من البوت"
    return "غير مهيأة على الخادم ⚠️"


def _placement_text(placement: str) -> str:
    block = adsun_service.placement_block_id(placement)
    if not block:
        return "غير مهيأ"
    return f"{block} (Interstitial — بلا مكافأة)"


def _callback_text() -> str:
    if adsun_service.reward_secret() and adsun_service.reward_block_ids():
        return "مهيأ"
    return "غير مهيأ على الخادم ⚠️ — لن تصل مكافآت"


def panel_text() -> str:
    ads_on = adsun_service.ads_enabled()
    rewards_on = adsun_service.rewards_enabled()
    lines = [
        HEADER,
        "",
        f"{_LABELS[ps.ADSUN_ADS_ENABLED]}: {_switch_text(ads_on)}",
        f"{_LABELS[ps.ADSUN_REWARD_ENABLED]}: {_switch_text(rewards_on)}",
        f"{_LABELS[ps.ADSUN_REWARD_UNITS]}: "
        f"{_current_text(ps.ADSUN_REWARD_UNITS)}",
        f"{_LABELS[ps.ADSUN_DAILY_REWARD_LIMIT]} (24 ساعة): "
        f"{_current_text(ps.ADSUN_DAILY_REWARD_LIMIT)}",
        "",
        f"طريقة العرض: {_delivery_text()}",
        f"إعلان الدخول: {_placement_text('miniapp_entry')}",
        f"إعلان السحب: {_placement_text('withdrawal_click')}",
        f"استقبال المكافآت من Adsun: {_callback_text()}",
    ]
    if adsun_service.miniapp_block_is_interstitial():
        lines += ["", MISPLACED_BLOCK_NOTE]
    if ads_on and not rewards_on:
        lines += ["", TEST_MODE_NOTE]
    return "\n".join(lines)


def _button(label: str, op: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(label, callback_data=f"{_PREFIX}{op}")


def panel_keyboard() -> InlineKeyboardMarkup:
    ads_on = adsun_service.ads_enabled()
    rewards_on = adsun_service.rewards_enabled()
    return InlineKeyboardMarkup([
        [_button(
            "⏸️ إيقاف الإعلانات" if ads_on else "▶️ تشغيل الإعلانات",
            f"adsun:ads:{'off' if ads_on else 'on'}",
        )],
        [_button(
            "⏸️ إيقاف المكافآت" if rewards_on else "▶️ تشغيل المكافآت",
            f"adsun:reward:{'off' if rewards_on else 'on'}",
        )],
        [_button("✏️ قيمة المكافأة", "adsun:edit:amount")],
        [_button("✏️ الحد اليومي", "adsun:edit:limit")],
        [_button("↩️ مركز الإدارة", BACK_OP)],
    ])


def _confirm_card(key: str, new_value: int, nonce: str):
    if key in _SWITCHES.values():
        current = _switch_text(_is_on(key))
        new = _switch_text(bool(new_value))
        note = _NOTES.get((key, str(new_value)))
    else:
        current = _current_text(key)
        new = (
            _usdt(new_value)
            if key == ps.ADSUN_REWARD_UNITS
            else _limit_text(new_value)
        )
        note = _NOTES[key]
    lines = [
        "⚠️ تأكيد تغيير إعدادات Adsun",
        "",
        _LABELS[key],
        f"القيمة الحالية: {current}",
        f"القيمة الجديدة: {new}",
    ]
    if note:
        lines += ["", note]
    lines += ["", "هل تريد المتابعة؟"]
    keyboard = InlineKeyboardMarkup([
        [_button("✅ تأكيد", f"adsun:confirm:{nonce}")],
        [_button("↩️ إلغاء", CANCEL_OP)],
    ])
    return "\n".join(lines), keyboard


# ── Staged change ────────────────────────────────────────────────────


def _store(context) -> dict | None:
    store = getattr(context, "user_data", None)
    return store if isinstance(store, dict) else None


def _pending(context) -> dict | None:
    store = _store(context)
    pending = store.get(PENDING_KEY) if store is not None else None
    return pending if isinstance(pending, dict) else None


def discard_pending(context) -> None:
    store = _store(context)
    if store is not None:
        store.pop(PENDING_KEY, None)


def _stage(context, key: str, actor: int, raw: str | None = None) -> str:
    """Hold ONE change for *actor*; returns its confirm token."""
    nonce = secrets.token_hex(4)
    store = _store(context)
    if store is not None:
        store[PENDING_KEY] = {
            "key": key,
            "admin": actor,
            "raw": raw,
            "nonce": nonce,
            "seen": ps.get_setting(key),
        }
    return nonce


# ── The one write path ───────────────────────────────────────────────


def apply_change(key: str, raw: str, actor: int) -> int:
    """Save one setting and its audit row in ONE transaction.

    ``set_setting`` re-checks ``config.is_admin`` and validates again.
    """
    with db.transaction() as conn:
        old = ps.get_setting(key, conn=conn)
        new = ps.set_setting(key, raw, admin_user_id=actor, conn=conn)
        db.write_audit_log(
            actor,
            AUDIT_ACTION,
            AUDIT_TARGET,
            0,
            json.dumps({"key": key, "old": old, "new": new}),
            conn=conn,
        )
    logger.info(
        "Adsun setting changed: admin=%d key=%s old=%s new=%s",
        actor, key, old, new,
    )
    return new


def _confirm(nonce: str, actor: int, context):
    pending = _pending(context)
    if (
        pending is None
        or pending.get("nonce") != nonce
        or pending.get("admin") != actor
        or not isinstance(pending.get("raw"), str)
    ):
        # An old card: apply nothing; a newer staged change stays.
        return panel_text(), panel_keyboard(), MSG_STALE
    discard_pending(context)  # single use
    key = pending["key"]
    if ps.get_setting(key) != pending.get("seen"):
        return panel_text(), panel_keyboard(), MSG_CHANGED
    try:
        apply_change(key, pending["raw"], actor)
    except ps.PlatformSettingError as exc:
        return f"{exc}\n\n{panel_text()}", panel_keyboard(), None
    return panel_text(), panel_keyboard(), MSG_SAVED


# ── Handlers ─────────────────────────────────────────────────────────


async def _answer(query, text: str | None) -> None:
    try:
        if text:
            await query.answer(text=text)
        else:
            await query.answer()
    except Exception:
        logger.debug("Could not answer Adsun admin callback", exc_info=True)


async def handle_op(update, context, query, op: str, actor: int) -> None:
    """``ctl:adsun*`` — the caller has already authorized *actor*."""
    toast: str | None = None
    try:
        toggle = _TOGGLE_RE.fullmatch(op)
        edit = _EDIT_RE.fullmatch(op)
        confirm = _CONFIRM_RE.fullmatch(op)
        if toggle:
            key = _SWITCHES[toggle.group(1)]
            value = 1 if toggle.group(2) == "on" else 0
            if _is_on(key) == bool(value):
                discard_pending(context)
                text, markup = panel_text(), panel_keyboard()
                toast = MSG_NO_CHANGE
            else:
                nonce = _stage(context, key, actor, raw=str(value))
                text, markup = _confirm_card(key, value, nonce)
        elif edit:
            key = _VALUES[edit.group(1)]
            _stage(context, key, actor)
            text = "\n".join([
                f"✏️ {_LABELS[key]}",
                "",
                f"القيمة الحالية: {_current_text(key)}",
                "",
                _PROMPTS[key],
                "ستُعرض المراجعة قبل الحفظ.",
            ])
            markup = InlineKeyboardMarkup(
                [[_button("↩️ إلغاء", CANCEL_OP)]]
            )
        elif confirm:
            text, markup, toast = _confirm(confirm.group(1), actor, context)
        else:  # the panel, or cancel
            discard_pending(context)
            text, markup = panel_text(), panel_keyboard()
            if op == CANCEL_OP:
                toast = MSG_CANCELLED
    except Exception:
        logger.exception("Adsun admin view failed: admin=%d", actor)
        await _answer(query, MSG_ERROR)
        return
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except Exception:
        logger.info("Adsun admin view edit skipped: admin=%d", actor)
    await _answer(query, toast)


async def adsun_text_input(update, context) -> None:
    """A typed reward value or daily limit (static handler, group 11).

    Silent unless this admin's private chat is waiting for one.  Writes
    nothing: it only previews, and the confirm button saves.
    """
    message = getattr(update, "message", None)
    chat_type = getattr(getattr(update, "effective_chat", None), "type", None)
    if message is None or (
        isinstance(chat_type, str) and chat_type != "private"
    ):
        return
    pending = _pending(context)
    if pending is None or pending.get("key") not in _VALUES.values():
        return
    actor = getattr(getattr(update, "effective_user", None), "id", None)
    if (
        not isinstance(actor, int)
        or actor != pending.get("admin")
        or not is_admin(actor)
    ):
        return
    key = pending["key"]
    value = message.text
    try:
        if not isinstance(value, str) or len(value) > 64:
            raise ps.SettingValidationError("invalid input")
        number = ps.parse_setting_value(key, value)
    except ps.SettingValidationError:
        await message.reply_text(_INVALID[key])  # still waiting: retry
        return
    try:
        if number == ps.get_setting(key):
            discard_pending(context)
            await message.reply_text(
                f"{MSG_NO_CHANGE}\n\n{panel_text()}",
                reply_markup=panel_keyboard(),
            )
            return
        nonce = _stage(context, key, actor, raw=value)
        text, markup = _confirm_card(key, number, nonce)
    except Exception:
        logger.exception("Adsun admin staging failed: admin=%d", actor)
        await message.reply_text(MSG_ERROR)
        return
    await message.reply_text(text, reply_markup=markup)
