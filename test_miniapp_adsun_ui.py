"""
Focused tests — Adsun card in the Tasks section (Mini App)
===========================================================

Source-level contract for the «شاهد إعلان واربح» card (the project's
established Mini App test style — the same approach as
``test_miniapp_tasks_page.py``):

- the card lives in the Tasks page (slot + guarded mount) and is
  standalone: the normal task list rendering is untouched
- the four required states exist in Arabic (loading / no ad / sent /
  service error) plus the private-chat send failure
- identity rides the initData header only — no user id, no body
  identity, no Adsun configuration in the browser
- no Adsun domain, token, block id, secret or amount is ever present
  anywhere in the Mini App assets (the server talks to Adsun)
- reward confirmation is server-side only: no reward callback, no
  credit path and no secret handling in JavaScript

Run:
    python -m pytest test_miniapp_adsun_ui.py -q
"""

import os


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _adsun_js() -> str:
    return _read("miniapp/js/adsun.js")


def _tasks_js() -> str:
    return _read("miniapp/js/tasks.js")


def _html() -> str:
    return _read("miniapp/index.html")


def _all_miniapp_js() -> str:
    chunks = []
    js_dir = "miniapp/js"
    for name in sorted(os.listdir(js_dir)):
        if name.endswith(".js"):
            chunks.append(_read(os.path.join(js_dir, name)))
    return "\n".join(chunks)


# ════════════════════════════════════════════════════════════════════
# 1. The card exists inside the Tasks section
# ════════════════════════════════════════════════════════════════════


class TestCardInTasksSection:

    def test_index_loads_adsun_module_before_tasks(self):
        html = _html()
        assert 'src="js/adsun.js"' in html
        assert html.index('src="js/adsun.js"') < html.index(
            'src="js/tasks.js"'
        )

    def test_tasks_page_exposes_a_dedicated_slot(self):
        tasks_js = _tasks_js()
        assert 'data-testid="adsun-slot"' in tasks_js

    def test_tasks_page_mounts_the_card_without_touching_the_list(
        self,
    ):
        tasks_js = _tasks_js()
        # Guarded mount: the Tasks page keeps working if the module
        # is absent, and the mount happens in render() — outside the
        # task-list machinery.
        assert "typeof Adsun !== 'undefined'" in tasks_js
        assert "Adsun.mount(" in tasks_js
        # the normal task list renderer is untouched by adsun code
        assert "_renderTasks(tasksCache)" in tasks_js

    def test_card_copy_and_states_are_present(self):
        adsun_js = _adsun_js()
        # title + description + button (Arabic, exact)
        assert "شاهد إعلان واربح" in adsun_js
        assert "شاهد الإعلان حتى النهاية" in adsun_js
        assert ">شاهد إعلان<" in adsun_js
        # the four required states + the private-chat failure state
        assert "جارٍ التحميل…" in adsun_js
        assert "الإعلان غير متاح حالياً" in adsun_js
        assert "تم إرسال الإعلان" in adsun_js
        assert "خطأ في الخدمة" in adsun_js
        assert "محادثة البوت" in adsun_js

    def test_card_reuses_the_existing_theme_classes(self):
        adsun_js = _adsun_js()
        # same visual system as every other task card — no parallel
        # styling, no palette drift
        for css_class in (
            "task-card",
            "task-title",
            "task-description",
            "task-actions",
            "task-action-btn",
        ):
            assert css_class in adsun_js


# ════════════════════════════════════════════════════════════════════
# 2. Session-only identity, no browser-side Adsun surface
# ════════════════════════════════════════════════════════════════════


class TestBrowserBoundaries:

    def test_request_rides_the_initdata_header(self):
        adsun_js = _adsun_js()
        assert "X-Telegram-Init-Data" in adsun_js
        assert "TelegramApp.getInitData" in adsun_js

    def test_no_user_identity_in_the_request(self):
        adsun_js = _adsun_js()
        # the POST carries NO body identity — the server derives the
        # Telegram id from initData alone
        assert "user_id" not in adsun_js
        assert "tgid" not in adsun_js
        assert "body:" not in adsun_js

    def test_no_adsun_secrets_or_domain_in_any_frontend_asset(self):
        js = _all_miniapp_js()
        html = _read("miniapp/index.html")
        css = _read("miniapp/css/app.css")
        blob = js + html + css
        # configuration lives server-side only
        assert "ADSUN_API_TOKEN" not in blob
        assert "ADSUN_REWARD_SECRET" not in blob
        assert "ADSUN_BOT_BLOCK_ID" not in blob
        assert "ADSUN_REWARD_AMOUNT" not in blob
        # the browser never calls Adsun directly
        assert "adsun.io" not in blob
        assert "api.adsun" not in blob

    def test_no_reward_or_credit_logic_in_javascript(self):
        adsun_js = _adsun_js()
        # reward confirmation is Adsun-server → backend Reward URL;
        # the card only REQUESTS an ad and displays the outcome
        assert "/api/adsun/reward" not in adsun_js
        assert "reward_url" not in adsun_js
        assert "wallet" not in adsun_js.lower()
        assert "ledger" not in adsun_js.lower()

    def test_module_is_idempotent_on_page_rerender(self):
        adsun_js = _adsun_js()
        # page re-renders must not stack duplicate cards/listeners
        assert 'dataset.mounted' in adsun_js
