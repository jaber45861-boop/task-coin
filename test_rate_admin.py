"""
Rate Admin Navigation Tests
===========================

The dashboard's «سعر USDT» section opens the existing ``/setrate``
handler; every admin reply it produces now carries the unified back-to-
main-dashboard button (``rt:menu``), and the callback is refused for
non-admins / non-private chats — read-only navigation only.

Run:
    python3 -m pytest test_rate_admin.py -q
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import config
import db
import rate_admin
import rate_store

from test_payment_methods import _answered, _callback, _run, _update

ADMIN_A = 111111
STRANGER = 999999


class RateNavTestBase(unittest.TestCase):
    """Temp DB + patched ADMINS (the established MT-ADMIN fixture)."""

    def setUp(self) -> None:
        handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.db_path = handle.name
        handle.close()
        self._orig_db_path = db.DB_PATH
        db.DB_PATH = self.db_path
        db.init_db(self.db_path)
        self.addCleanup(self._restore_db)

        self._orig_admins = list(config.ADMINS)
        config.ADMINS[:] = [ADMIN_A]
        self.addCleanup(self._restore_admins)

    def _restore_db(self) -> None:
        db.DB_PATH = self._orig_db_path

    def _restore_admins(self) -> None:
        config.ADMINS[:] = self._orig_admins

    def _buttons(self, markup) -> list[str]:
        return [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]


class TestSetRateBackButton(RateNavTestBase):

    def _setrate(self, actor=ADMIN_A, chat_type="private"):
        update = _update(actor, "/setrate 48.5", chat_type=chat_type)
        quote = MagicMock(
            rate_text="48.5",
            provider="manual",
            captured_at=datetime(2026, 1, 1, 12, 0, tzinfo=datetime.now().astimezone().tzinfo),
        )
        with mock.patch.object(
            rate_store, "set_rate", return_value=quote
        ):
            _run(rate_admin.setrate_command(update, MagicMock()))
        return update

    def test_success_reply_carries_dashboard_back(self) -> None:
        update = self._setrate()
        markup = update.message.reply_text.call_args[1]["reply_markup"]
        self.assertIn(rate_admin.menu_callback_data(), self._buttons(markup))

    def test_usage_reply_carries_dashboard_back(self) -> None:
        update = _update(ADMIN_A, "/setrate")
        _run(rate_admin.setrate_command(update, MagicMock()))
        text = update.message.reply_text.call_args[0][0]
        self.assertIn("الصيغة غير صحيحة", text)
        markup = update.message.reply_text.call_args[1]["reply_markup"]
        self.assertIn(rate_admin.menu_callback_data(), self._buttons(markup))


class TestRateMenuCallback(RateNavTestBase):

    def test_rt_menu_reopens_main_dashboard(self) -> None:
        import admin_control

        update = _callback(ADMIN_A, rate_admin.menu_callback_data())
        update.callback_query.message.reply_text = AsyncMock()
        _run(rate_admin.rate_callback(update, MagicMock()))
        text = update.callback_query.message.reply_text.call_args[0][0]
        self.assertIn(admin_control.OVERVIEW_HEADER, text)
        self.assertEqual(_answered(update.callback_query), "↩️")

    def test_rt_menu_non_admin_refused(self) -> None:
        update = _callback(STRANGER, rate_admin.menu_callback_data())
        update.callback_query.message.reply_text = AsyncMock()
        _run(rate_admin.rate_callback(update, MagicMock()))
        self.assertEqual(_answered(update.callback_query), rate_admin.MSG_ADMIN_ONLY)
        update.callback_query.message.reply_text.assert_not_awaited()

    def test_rt_menu_group_chat_stays_silent(self) -> None:
        update = _callback(
            ADMIN_A, rate_admin.menu_callback_data(), chat_type="group"
        )
        _run(rate_admin.rate_callback(update, MagicMock()))
        self.assertIsNone(_answered(update.callback_query))

    def test_unknown_rt_payload_refused(self) -> None:
        update = _callback(ADMIN_A, "rt:bogus")
        update.callback_query.message.reply_text = AsyncMock()
        _run(rate_admin.rate_callback(update, MagicMock()))
        self.assertIsNotNone(_answered(update.callback_query))
        update.callback_query.message.reply_text.assert_not_awaited()
