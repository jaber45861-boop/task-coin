"""
Task approval versions — approve, edit, approve again, publish again
====================================================================

Everything runs through the real entrypoints (Mini App HTTP routes and
the admins' Telegram buttons) against a real SQLite file; only the
Telegram transport is fake.

A. The requested scenario: approve + publish v1 → the advertiser edits
   the task (back to review) → approve + publish v2 everywhere → v2 is
   never duplicated and v1 is never republished, not even by a restart.
B. While a revision waits: no starts, no sends, no unapproved text.
C. Exactly-once per (task, version, chat): the key, failures, crashes,
   restarts, concurrent publishers.
D. Decisions on a revision: stale buttons, reject, return, funding.
E. Edits made directly by an admin follow the same rule.
F. Registered groups: commands and supergroup migration.
G. The log, and tasks published before versions existed.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest
from telegram.error import BadRequest, ChatMigrated, Forbidden, TimedOut

import admin_control
import bot
import config
import db
import publish_groups
import serve_miniapp
import task_channel_post as tcp
import task_request_admin as review
import task_request_store as store
import task_versions
import wallet
from task_start import StartGateError, TaskStartGate
from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data
from test_payment_methods import _run
from test_single_entry import _make_application_mock

ADMIN = 5101
ADMIN_2 = 5102
OWNER = 4101
WORKER = 6101
CHANNEL = "@market_tasks"
GROUP_A = -1001111111111
GROUP_B = -1002222222222
EVERYWHERE = [CHANNEL, str(GROUP_A), str(GROUP_B)]

PAYLOAD = {
    "title": "العنوان الأول",
    "description": "الوصف الأول",
    "provider": "instagram",
    "action": "follow",
    "target_ref": "https://instagram.com/first",
    "reward": "0.5",
    "repeat_policy": "repeatable",
    "repeat_hours": 6,
    "max_executions": 10,
}


class FakeTelegram:
    """Records sends and edits; a chat can be told to raise."""

    def __init__(self) -> None:
        self.sent: list[SimpleNamespace] = []
        self.edited: list[SimpleNamespace] = []
        self.errors: dict[str, Exception] = {}

    async def send(self, chat_id, text, reply_markup=None):
        await asyncio.sleep(0)  # let parallel sends interleave
        if chat_id in self.errors:
            raise self.errors[chat_id]
        self.sent.append(SimpleNamespace(
            chat=chat_id, text=text, markup=reply_markup,
            id=9000 + len(self.sent),
        ))
        return self.sent[-1].id

    async def edit(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append(SimpleNamespace(
            chat=chat_id, id=message_id, text=text, markup=reply_markup,
        ))

    def chats(self, needle: str) -> list[str]:
        """Chats that received a NEW message containing *needle*."""
        return sorted(m.chat for m in self.sent if needle in m.text)


@pytest.fixture
def tg(monkeypatch, tmp_path):
    path = str(tmp_path / "versions.db")
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db(path)
    for user_id, name in ((OWNER, "owner"), (WORKER, "worker")):
        db.register_user(user_id, name, name)
    wallet.credit_units(OWNER, 100 * wallet.USDT_SCALE)
    monkeypatch.setattr(config, "ADMINS", [ADMIN, ADMIN_2])
    monkeypatch.setenv("TASKCOIN_OFFICIAL_CHANNEL", CHANNEL)
    monkeypatch.delenv("TASKCOIN_LEGACY_CHANNEL", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "Market_Task_bot")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    publish_groups.add_group(GROUP_A, "مجموعة أ", None, "supergroup", ADMIN)
    publish_groups.add_group(GROUP_B, "مجموعة ب", "group_b", "supergroup", ADMIN)
    fake = FakeTelegram()
    monkeypatch.setattr(tcp, "_default_send", lambda: fake.send)
    monkeypatch.setattr(tcp, "_default_edit", lambda: fake.edit)
    return fake


# ── Entrypoints ───────────────────────────────────────────────────────


def _http(method: str, path: str, user_id: int, body=None):
    serve_miniapp.app.config["TESTING"] = True
    return getattr(serve_miniapp.app.test_client(), method)(
        path, json=body,
        headers={"X-Telegram-Init-Data": _make_init_data(user_id=user_id)},
    )


def _press(handler, data: str, actor: int = ADMIN, context=None):
    query = mock.MagicMock(data=data)
    query.answer = mock.AsyncMock()
    query.edit_message_text = mock.AsyncMock()
    query.from_user.id = actor
    query.message.chat.id = actor
    update = mock.MagicMock(callback_query=query)
    update.effective_chat.type = "private"
    update.effective_chat.id = actor
    update.effective_user.id = actor
    context = context or SimpleNamespace(user_data={}, bot=mock.MagicMock())
    asyncio.run(handler(update, context))
    query.toast = next(
        (c.args[0] for c in query.answer.await_args_list if c.args), None
    )
    edits = query.edit_message_text.await_args_list
    query.text = (
        (edits[-1].args or (edits[-1].kwargs.get("text"),))[0]
        if edits else None
    )
    query.buttons = [
        button.callback_data
        for row in edits[-1].kwargs["reply_markup"].inline_keyboard
        for button in row
    ] if edits and edits[-1].kwargs.get("reply_markup") else []
    query.context = context
    return query


def _say(text: str, context, actor: int = ADMIN) -> str:
    update = mock.MagicMock()
    update.effective_chat.type = "private"
    update.effective_user.id = actor
    update.message.text = text
    update.message.reply_text = mock.AsyncMock()
    asyncio.run(review.task_request_text_input(update, context))
    return update.message.reply_text.await_args.args[0]


def _treq(data: str, **kwargs):
    return _press(review.task_request_callback, f"treq:{data}", **kwargs)


def _ctl(data: str, **kwargs):
    query = _press(admin_control.control_callback, f"ctl:{data}", **kwargs)
    # A press that was refused or not understood renders nothing; it
    # must never pass for "pressed and nothing was sent".
    assert query.text, f"ctl:{data} rendered nothing (toast={query.toast!r})"
    return query


def _approve(request_id: int, **kwargs):
    """Open the review card, then press the approve button it shows."""
    card = _treq(f"view:{request_id}", **kwargs)
    [button] = [b for b in card.buttons if b.startswith("treq:approve:")]
    return _press(review.task_request_callback, button, **kwargs)


def _published_task(**overrides) -> tuple[int, int]:
    """Submitted by the advertiser and approved by the admin (v1)."""
    response = _http(
        "post", "/api/task-requests", OWNER, {**PAYLOAD, **overrides}
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    request_id = response.get_json()["request"]["request_id"]
    _approve(request_id)
    return request_id, store.get_request(request_id).published_task_id


def _revise(request_id: int, **changes):
    return _http(
        "patch", f"/api/task-requests/{request_id}", OWNER,
        {**PAYLOAD, "title": "العنوان الثاني", **changes},
    )


def _restart(tg) -> None:
    asyncio.run(tcp.resume_publications())


def _states(task_id: int, version: int) -> dict[str, str]:
    [entry] = [
        e for e in task_versions.history(task_id)
        if e["approval_version"] == version
    ]
    return {p["chat_id"]: p["state"] for p in entry["publications"]}


def _available(user_id: int) -> int:
    with db.get_connection() as conn:
        return conn.execute(
            "SELECT available_units FROM wallets WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0]


def _count(table: str) -> int:
    with db.get_connection() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ════════════════════════════════════════════════════════════════════
# A. The requested scenario
# ════════════════════════════════════════════════════════════════════


def test_approve_edit_approve_again_publishes_only_the_new_version(tg):
    # 1. First approval → version 1, once in every destination.
    request_id, task_id = _published_task()
    assert tg.chats("العنوان الأول") == sorted(EVERYWHERE)
    assert _states(task_id, 1) == dict.fromkeys(EVERYWHERE, "published")
    balance = _available(OWNER)

    # 2. The advertiser edits the published task → back to review.
    response = _revise(request_id, target_ref="https://instagram.com/second")
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()["request"]["status"] == "pending"
    assert len(tg.sent) == 3, "an edit alone must not publish"
    assert [v["approval_version"] for v in task_versions.history(task_id)] \
        == [1], "an edit alone must not create a version"

    # 3. Second approval → version 2 of the SAME task, everywhere.
    toast = _approve(request_id).toast
    assert toast == review.MSG_REVISION_APPROVED.format(version=2)
    assert tg.chats("العنوان الثاني") == sorted(EVERYWHERE)
    assert _states(task_id, 2) == dict.fromkeys(EVERYWHERE, "published")
    task = db.get_task(task_id)
    assert task["title"] == "العنوان الثاني"
    assert "instagram.com/second" in task["task_data"]
    assert task["needs_review_at"] is None
    assert _count("tasks") == 1 and _count("task_funding") == 1
    assert _available(OWNER) == balance, "a revision is never charged"

    # 4. The old posts say so and lost their button; the new ones have it.
    for post in tg.sent[:3]:
        last = [e for e in tg.edited if e.id == post.id][-1]
        assert "نسخة محدّثة" in last.text and last.markup is None
    assert all(post.markup is not None for post in tg.sent[3:])

    # 5. Replayed buttons, retries, later actions and restarts send
    #    nothing: v2 is not duplicated and v1 is not republished.
    _treq(f"approve:{request_id}")
    _treq(f"approve:{request_id}:{store.get_request(request_id).review_token}")
    asyncio.run(tcp.publish_task(task_id))
    asyncio.run(tcp.sync_post_async(task_id))
    _ctl(f"tasks:retry:{task_id}")
    _ctl(f"tasks:confirm:pause:{task_id}")
    assert db.get_task(task_id)["paused"]
    _ctl(f"tasks:confirm:resume:{task_id}")
    assert not db.get_task(task_id)["paused"]
    _restart(tg)
    _restart(tg)
    assert len(tg.sent) == 6
    assert tg.chats("العنوان الأول") == sorted(EVERYWHERE)
    assert tg.chats("العنوان الثاني") == sorted(EVERYWHERE)


def test_every_later_round_is_its_own_version(tg):
    request_id, task_id = _published_task()
    for version in (2, 3, 4):
        assert _revise(request_id, title=f"نسخة رقم {version}").status_code == 200
        _approve(request_id)
        assert tg.chats(f"نسخة رقم {version}") == sorted(EVERYWHERE)
    assert [v["approval_version"] for v in task_versions.history(task_id)] \
        == [4, 3, 2, 1]
    assert len(tg.sent) == 4 * 3


# ════════════════════════════════════════════════════════════════════
# B. While the new version waits for approval
# ════════════════════════════════════════════════════════════════════


class TestUnderReview:
    def test_no_new_start_until_approved(self, tg):
        request_id, task_id = _published_task()
        _revise(request_id)
        with pytest.raises(StartGateError, match="under review"):
            TaskStartGate().start(WORKER, task_id)
        response = _http("post", f"/api/tasks/{task_id}/start", WORKER, {})
        assert response.status_code == 409
        assert response.get_json()["error"] == "task_under_review"
        _approve(request_id)
        assert TaskStartGate().start(WORKER, task_id).success

    def test_nothing_is_sent_and_old_posts_lose_the_button(self, tg):
        request_id, task_id = _published_task()
        _revise(request_id)
        assert sorted(e.chat for e in tg.edited) == sorted(EVERYWHERE)
        for edit in tg.edited:
            assert "قيد المراجعة" in edit.text and edit.markup is None
            assert "العنوان الثاني" not in edit.text
        asyncio.run(tcp.sync_post_async(task_id))
        _restart(tg)
        assert len(tg.sent) == 3

    def test_unapproved_text_is_hidden_from_workers(self, tg):
        """Seen by its manager only; a running attempt keeps the text
        it started with."""
        _request_id, task_id = _published_task()
        other = 6102
        db.register_user(other, "other", "other")
        TaskStartGate().start(WORKER, task_id)
        response = _http(
            "patch", f"/api/tasks/{task_id}/owner", ADMIN,
            {"title": "نص غير معتمد"},
        )
        assert response.get_json()["needs_review"] is True

        def tasks(user_id):
            return _http("get", "/api/tasks", user_id).get_json()["tasks"]

        assert tasks(other) == []
        [running] = tasks(WORKER)
        assert running["title"] == "العنوان الأول"
        assert running["needs_review"] is True
        [managed] = tasks(ADMIN)
        assert managed["title"] == "نص غير معتمد"


# ════════════════════════════════════════════════════════════════════
# C. Exactly once per (task, version, chat)
# ════════════════════════════════════════════════════════════════════


class TestExactlyOnce:
    def test_the_key_is_task_version_chat(self, tg):
        _request_id, task_id = _published_task()
        with pytest.raises(sqlite3.IntegrityError), db.transaction() as conn:
            conn.execute(
                "INSERT INTO task_publications "
                "(task_id, approval_version, chat_id) VALUES (?, 1, ?)",
                (task_id, CHANNEL),
            )

    def test_one_failing_group_is_retried_alone(self, tg):
        tg.errors[str(GROUP_A)] = Forbidden("bot was kicked")
        _request_id, task_id = _published_task()
        assert _states(task_id, 1) == {
            CHANNEL: "published", str(GROUP_A): "failed",
            str(GROUP_B): "published",
        }
        tg.errors.clear()
        _restart(tg)
        assert tg.chats("العنوان الأول") == sorted(EVERYWHERE)
        assert len(tg.sent) == 3

    @pytest.mark.parametrize("error,reason", [
        (BadRequest("Bad Request: not enough rights to send text messages "
                    "to the chat"), tcp.REASON_NO_RIGHTS),
        (BadRequest("Bad Request: have no rights to send a message"),
         tcp.REASON_NO_RIGHTS),
        (BadRequest("Bad Request: CHAT_WRITE_FORBIDDEN"),
         tcp.REASON_NO_RIGHTS),
        (BadRequest("Bad Request: CHAT_ADMIN_REQUIRED"),
         tcp.REASON_NO_RIGHTS),
        (Forbidden("Forbidden: bot was kicked from the supergroup chat"),
         tcp.REASON_NOT_MEMBER),
        (Forbidden("Forbidden: bot is not a member of the supergroup chat"),
         tcp.REASON_NOT_MEMBER),
        (BadRequest("Bad Request: chat not found"), tcp.REASON_NOT_MEMBER),
    ])
    def test_missing_send_permission_is_recorded_and_never_duplicates(
        self, tg, error, reason
    ):
        tg.errors[str(GROUP_A)] = error
        _request_id, task_id = _published_task()

        def row():
            [version] = task_versions.history(task_id)
            return next(
                p for p in version["publications"]
                if p["chat_id"] == str(GROUP_A)
            )

        assert (row()["state"], row()["published_at"]) == ("failed", None)
        assert row()["last_error"].startswith(reason)
        assert error.message in row()["last_error"]  # Telegram's own words
        card = _ctl(f"tasks:log:{task_id}")
        assert reason in card.text and error.message in card.text

        # Retries while still forbidden: the others get no second post.
        _restart(tg)
        _ctl(f"tasks:retry:{task_id}")
        others = sorted([CHANNEL, str(GROUP_B)])
        assert tg.chats("العنوان الأول") == others
        assert row()["state"] == "failed"

        # Permission granted: exactly one post there, then never again.
        tg.errors.clear()
        _ctl(f"tasks:retry:{task_id}")
        _restart(tg)
        _ctl(f"tasks:retry:{task_id}")
        assert tg.chats("العنوان الأول") == sorted(EVERYWHERE)
        assert (row()["state"], row()["last_error"]) == ("published", None)

    def test_other_rejections_keep_telegrams_text_only(self, tg):
        tg.errors[str(GROUP_A)] = BadRequest("Message is too long")
        _request_id, task_id = _published_task()
        [version] = task_versions.history(task_id)
        assert [p["last_error"] for p in version["publications"]
                if p["last_error"]] == ["BadRequest: Message is too long"]

    def test_ambiguous_failure_is_never_retried(self, tg):
        tg.errors[str(GROUP_A)] = TimedOut()
        _request_id, task_id = _published_task()
        assert _states(task_id, 1)[str(GROUP_A)] == "uncertain"
        tg.errors.clear()
        _restart(tg)
        _ctl(f"tasks:retry:{task_id}")
        assert len(tg.sent) == 2

    def test_unsent_old_version_is_cancelled_by_the_new_one(self, tg):
        tg.errors[str(GROUP_A)] = BadRequest("not enough rights")
        request_id, task_id = _published_task()
        _revise(request_id)
        tg.errors.clear()
        _restart(tg)  # under review: the old version stays unsent
        assert len(tg.sent) == 2
        _approve(request_id)
        _restart(tg)
        assert _states(task_id, 1)[str(GROUP_A)] == "cancelled"
        assert tg.chats("العنوان الثاني") == sorted(EVERYWHERE)
        assert str(GROUP_A) not in tg.chats("العنوان الأول")

    def test_crash_between_approval_and_send_is_finished_on_start(
        self, tg, monkeypatch
    ):
        request_id, _task_id = _published_task()
        _revise(request_id)
        with monkeypatch.context() as crash:
            crash.setattr(tcp, "sync_post_async", mock.AsyncMock())
            _approve(request_id)
        assert tg.chats("العنوان الثاني") == []
        _restart(tg)
        assert tg.chats("العنوان الثاني") == sorted(EVERYWHERE)
        assert len(tg.sent) == 6
        assert any("نسخة محدّثة" in e.text for e in tg.edited)

    def test_crash_while_sending_is_never_sent_again(self, tg):
        request_id, task_id = _published_task()
        with db.transaction() as conn:
            conn.execute(
                "UPDATE task_publications SET state = 'sending', "
                "message_id = NULL WHERE chat_id = ?", (str(GROUP_B),)
            )
        _restart(tg)
        assert _states(task_id, 1)[str(GROUP_B)] == "uncertain"
        assert len(tg.sent) == 3

    def test_an_old_version_cannot_be_claimed(self, tg):
        """Even a row forced back to 'pending' is refused."""
        request_id, task_id = _published_task()
        _revise(request_id)
        _approve(request_id)
        with db.transaction() as conn:
            conn.execute(
                "UPDATE task_publications SET state = 'pending' "
                "WHERE approval_version = 1"
            )
        assert not tcp._claim(task_id, 1, CHANNEL)
        _restart(tg)
        assert len(tg.sent) == 6

    def test_resume_on_an_uninitialised_database_is_silent(
        self, tmp_path, monkeypatch, caplog
    ):
        """The lifecycle can run before any init_db (token-log tests)."""
        monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "empty.db"))
        asyncio.run(tcp.resume_publications())
        assert caplog.records == []

    def test_edit_landing_just_before_the_send_stops_it(self, tg):
        """The publisher saw an approved task, then the edit was saved:
        the claim itself must refuse, not only the earlier check."""
        tg.errors[str(GROUP_A)] = Forbidden("bot was kicked")
        request_id, task_id = _published_task()
        assert _states(task_id, 1)[str(GROUP_A)] == "failed"  # retryable
        _revise(request_id)
        assert not tcp._claim(task_id, 1, str(GROUP_A))

    def test_bot_startup_resumes_through_the_real_lifecycle(self, tg):
        """The start hook itself, not just the function it calls."""
        tg.errors[str(GROUP_A)] = Forbidden("bot was kicked")
        _request_id, task_id = _published_task()
        tg.errors.clear()
        application = _make_application_mock()
        application.create_task = lambda coro: asyncio.ensure_future(coro)
        stop = threading.Event()
        thread = threading.Thread(
            target=bot._run_telegram_bot, args=(application, stop),
            daemon=True,
        )
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while (
                _states(task_id, 1)[str(GROUP_A)] != "published"
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
        finally:
            stop.set()
            thread.join(timeout=10)
        assert _states(task_id, 1) == dict.fromkeys(EVERYWHERE, "published")
        assert len(tg.sent) == 3

    def test_parallel_publishers_send_once(self, tg, monkeypatch):
        request_id, task_id = _published_task()
        _revise(request_id)
        with monkeypatch.context() as crash:
            crash.setattr(tcp, "sync_post_async", mock.AsyncMock())
            _approve(request_id)
        gate = threading.Barrier(6)

        def run():
            gate.wait()
            asyncio.run(tcp.publish_task(task_id))

        threads = [threading.Thread(target=run) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert tg.chats("العنوان الثاني") == sorted(EVERYWHERE)

    def test_paused_task_publishes_its_new_version_on_resume(self, tg):
        request_id, task_id = _published_task()
        _ctl(f"tasks:confirm:pause:{task_id}")
        _revise(request_id)
        _approve(request_id)
        assert len(tg.sent) == 3
        _ctl(f"tasks:confirm:resume:{task_id}")
        assert tg.chats("العنوان الثاني") == sorted(EVERYWHERE)


# ════════════════════════════════════════════════════════════════════
# D. Decisions on a revision
# ════════════════════════════════════════════════════════════════════


class TestRevisionDecisions:
    def test_a_stale_approve_button_cannot_approve_unseen_content(self, tg):
        """The card another admin opened for the first submission."""
        request_id, _task_id = _published_task()
        first_button = "treq:approve:{}:{}".format(
            request_id, store.get_request(request_id).review_token
        )
        _revise(request_id)
        # A button without a fingerprint predates this check.
        for stale in (f"treq:approve:{request_id}", first_button):
            press = _press(
                review.task_request_callback, stale, actor=ADMIN_2
            )
            assert press.toast == review.MSG_REQUEST_CHANGED
            assert "العنوان الثاني" in press.text
        assert store.get_request(request_id).status == "pending"
        assert len(tg.sent) == 3

    @pytest.mark.parametrize("revision", [False, True])
    def test_two_admins_one_edits_before_the_other_approves(
        self, tg, revision
    ):
        """Both opened the same card.  The first one's button must not
        approve what the second one changed meanwhile — on a first
        request (which charges the advertiser) and on a revision."""
        if revision:
            request_id, _task_id = _published_task()
            _revise(request_id)
        else:
            request_id = _http(
                "post", "/api/task-requests", OWNER, PAYLOAD
            ).get_json()["request"]["request_id"]
        balance, tasks, sent = _available(OWNER), _count("tasks"), len(tg.sent)

        def approve_button(card):
            [button] = [b for b in card.buttons if ":approve:" in b]
            return button

        first = approve_button(_treq(f"view:{request_id}", actor=ADMIN))
        second = approve_button(_treq(f"view:{request_id}", actor=ADMIN_2))
        assert first == second, "same content, same button"

        press = _treq(f"field:title:{request_id}", actor=ADMIN_2)
        _say("عنوان المشرف الثاني", press.context, actor=ADMIN_2)

        refused = _press(review.task_request_callback, first, actor=ADMIN)
        assert refused.toast == review.MSG_REQUEST_CHANGED
        assert "عنوان المشرف الثاني" in refused.text  # shown now
        assert store.get_request(request_id).status == "pending"
        assert _available(OWNER) == balance
        assert (_count("tasks"), len(tg.sent)) == (tasks, sent)

        # The refreshed card approves exactly what it shows.
        _press(
            review.task_request_callback, approve_button(refused), actor=ADMIN
        )
        assert store.get_request(request_id).status == "approved"
        assert tg.chats("عنوان المشرف الثاني") == sorted(EVERYWHERE)
        assert _count("tasks") == 1

    def test_every_reviewed_field_changes_the_button(self, tg):
        request_id = _http(
            "post", "/api/task-requests", OWNER, PAYLOAD
        ).get_json()["request"]["request_id"]
        seen = {store.get_request(request_id).review_token}
        for field, value in (
            ("title", "عنوان آخر"), ("description", "وصف آخر"),
            ("target_ref", "https://instagram.com/other"), ("reward", "0.75"),
        ):
            store.admin_edit_field(request_id, ADMIN, field, value)
            seen.add(store.get_request(request_id).review_token)
        assert len(seen) == 5

    def test_card_shows_what_changed_and_no_new_charge(self, tg):
        request_id, task_id = _published_task()
        _revise(request_id)
        card = _treq(f"view:{request_id}").text
        assert f"#{task_id}" in card
        assert "عنوان المهمة قبل التعديل: العنوان الأول" in card
        assert "وصف المهمة قبل التعديل" not in card
        assert "لا يُخصم أي مبلغ جديد" in card

    def test_reject_restores_the_approved_version_without_a_post(self, tg):
        request_id, task_id = _published_task()
        _revise(request_id)
        press = _treq(f"reject:{request_id}")
        reply = _say("الرابط لا يعمل", press.context)
        assert review.MSG_REVISION_REJECTED in reply
        request = store.get_request(request_id)
        assert request.status == "approved"
        assert request.payload["title"] == "العنوان الأول"
        assert request.decision_reason == "الرابط لا يعمل"
        assert db.get_task(task_id)["title"] == "العنوان الأول"
        assert TaskStartGate().start(WORKER, task_id).success
        assert len(tg.sent) == 3
        assert tg.edited[-1].markup is not None  # button is back
        assert len(task_versions.history(task_id)) == 1

    def test_returned_revision_resubmits_or_can_still_be_dropped(self, tg):
        request_id, task_id = _published_task()
        _revise(request_id)
        press = _treq(f"return:{request_id}")
        _say("وضّح الوصف", press.context)
        assert store.get_request(request_id).status == "changes_requested"
        assert _revise(request_id, title="العنوان الثالث").status_code == 200
        press = _treq(f"return:{request_id}")
        _say("مرة أخرى", press.context)
        card = _treq(f"view:{request_id}")
        assert f"treq:reject:{request_id}" in card.buttons
        press = _treq(f"reject:{request_id}")
        _say("لا رد من المعلن", press.context)
        assert db.get_task(task_id)["needs_review_at"] is None

    def test_funded_fields_never_change(self, tg):
        request_id, task_id = _published_task()
        # The edit form is prefilled from exactly these stored fields.
        [listed] = _http("get", "/api/task-requests", OWNER) \
            .get_json()["requests"]
        assert (listed["repeat_policy"], listed["repeat_hours"],
                listed["max_executions"]) == ("repeatable", 6, 10)
        response = _revise(
            request_id, reward="9", max_executions=500,
            provider="youtube", action="watch", repeat_policy="one_time",
            repeat_hours=None,
        )
        data = response.get_json()["request"]
        assert data["reward_units"] == 50_000_000
        assert (data["max_executions"], data["provider"]) == (10, "instagram")
        assert (data["repeat_policy"], data["repeat_hours"]) \
            == ("repeatable", 6)
        with pytest.raises(store.TaskRequestError, match="مموّلة"):
            store.admin_edit_field(request_id, ADMIN, "reward", "9")
        _approve(request_id)
        assert db.get_task(task_id)["reward_units"] == 50_000_000
        assert db.get_task(task_id)["max_executions"] == 10

    def test_what_cannot_be_revised(self, tg):
        request_id, task_id = _published_task()
        same = _revise(request_id, title=PAYLOAD["title"])
        assert same.status_code == 400
        assert same.get_json()["message"] == store.MSG_NO_CHANGES
        assert db.get_task(task_id)["needs_review_at"] is None
        foreign = _http(
            "patch", f"/api/task-requests/{request_id}", WORKER,
            {**PAYLOAD, "title": "سرقة"},
        )
        assert foreign.status_code == 404
        _revise(request_id)
        assert _revise(request_id, title="ثالث").status_code == 409  # pending
        _approve(request_id)
        db.archive_task(task_id)
        assert _revise(request_id, title="رابع").status_code == 409

    def test_archived_during_review_is_not_approved(self, tg):
        request_id, task_id = _published_task()
        _revise(request_id)
        db.archive_task(task_id)
        assert _approve(request_id).toast == task_versions.MSG_TASK_CLOSED
        assert store.get_request(request_id).status == "pending"
        assert len(tg.sent) == 3

    def test_admin_field_edit_of_a_revision_keeps_the_funded_plan(self, tg):
        request_id, _task_id = _published_task()
        _revise(request_id)
        before = store.get_request(request_id).payload
        edited = store.admin_edit_field(
            request_id, ADMIN, "title", "عنوان الإدارة"
        )
        assert edited.payload == {**before, "title": "عنوان الإدارة"}
        assert edited.payload["max_executions"] == 10


# ════════════════════════════════════════════════════════════════════
# E. Edits made directly by an admin
# ════════════════════════════════════════════════════════════════════


def _admin_edit(task_id: int, title: str, chat_id: int = ADMIN):
    admin_control._PENDING_TASK_EDITS[chat_id] = {
        "task_id": task_id, "field": "title", "value": title, "admin": chat_id,
    }
    return _ctl(f"tasks:confirm:edit:{task_id}", actor=chat_id)


class TestAdminEdits:
    def test_edit_waits_for_an_explicit_approval(self, tg):
        request_id, task_id = _published_task()
        card = _admin_edit(task_id, "عنوان من الإدارة")
        assert "بانتظار الاعتماد" in card.text
        assert f"ctl:tasks:approve:{task_id}" in card.buttons
        assert len(tg.sent) == 3

        shown = _ctl(f"tasks:approve:{task_id}")
        assert "عنوان من الإدارة" in shown.text
        assert "قبل التعديل: العنوان الأول" in shown.text
        _ctl(f"tasks:confirm:approve:{task_id}")
        assert tg.chats("عنوان من الإدارة") == sorted(EVERYWHERE)
        # The second press approves nothing.
        again = _ctl(f"tasks:confirm:approve:{task_id}")
        assert again.text == admin_control.MSG_NO_PENDING
        assert len(task_versions.history(task_id)) == 2
        assert len(tg.sent) == 6
        # The advertiser's next edit starts from the approved title.
        assert store.get_request(request_id).payload["title"] \
            == "عنوان من الإدارة"

    def test_task_list_marks_edited_tasks(self, tg):
        """Withdrawn until approved, so the admin must notice it."""
        _request_id, task_id = _published_task()

        def label():
            view = admin_control.collect_tasks_page(0)
            rows = admin_control.build_tasks_keyboard(view).inline_keyboard
            return rows[0][0].text

        assert "📝" not in label()
        _admin_edit(task_id, "معدّل")
        assert "📝" in label()
        _ctl(f"tasks:approve:{task_id}")
        _ctl(f"tasks:confirm:approve:{task_id}")
        assert "📝" not in label()

    def test_never_published_task_publishes_from_its_second_version(self, tg):
        """/addtask creates without posting; its original content must
        not surface later, only what the admin approves."""
        task_id = db.create_task("مهمة قديمة", "وصف", "manual", 1)
        _admin_edit(task_id, "مهمة محدّثة")
        _restart(tg)
        assert tg.sent == []
        _ctl(f"tasks:approve:{task_id}")
        _ctl(f"tasks:confirm:approve:{task_id}")
        _restart(tg)
        assert tg.chats("مهمة محدّثة") == sorted(EVERYWHERE)
        assert len(tg.sent) == 3

    def test_content_changed_after_it_was_shown(self, tg):
        _request_id, task_id = _published_task()
        _admin_edit(task_id, "عنوان ظاهر")
        _ctl(f"tasks:approve:{task_id}")
        _admin_edit(task_id, "عنوان لم يره أحد", chat_id=ADMIN_2)
        press = _ctl(f"tasks:confirm:approve:{task_id}")
        assert press.text == task_versions.MSG_CONTENT_CHANGED
        assert len(tg.sent) == 3

    def test_undoing_the_edit_restores_the_approved_version(self, tg):
        _request_id, task_id = _published_task()
        _admin_edit(task_id, "خطأ")
        _admin_edit(task_id, "العنوان الأول")
        assert db.get_task(task_id)["needs_review_at"] is None
        assert tg.edited[-1].markup is not None
        assert len(tg.sent) == 3
        assert len(task_versions.history(task_id)) == 1

    def test_one_editor_at_a_time(self, tg):
        request_id, task_id = _published_task()
        _revise(request_id)
        press = _admin_edit(task_id, "تعديل متزامن")
        assert press.text == task_versions.MSG_REQUEST_OPEN
        response = _http(
            "patch", f"/api/tasks/{task_id}/owner", ADMIN, {"title": "آخر"}
        )
        assert response.status_code == 409
        assert db.get_task(task_id)["title"] == "العنوان الأول"
        # The task card leads to the advertiser's request instead.
        card = _ctl(f"tasks:v:{task_id}")
        assert f"treq:view:{request_id}" in card.buttons
        _approve(request_id)
        _admin_edit(task_id, "تعديل الإدارة")
        assert _revise(request_id, title="رابع").status_code == 409


# ════════════════════════════════════════════════════════════════════
# F. Registered groups
# ════════════════════════════════════════════════════════════════════


def _command(handler, *args, actor=ADMIN, chat=None, bot=None) -> str | None:
    update = mock.MagicMock()
    update.effective_user.id = actor
    update.effective_chat = chat or SimpleNamespace(type="private", id=actor)
    update.message.reply_text = mock.AsyncMock()
    context = SimpleNamespace(args=list(args), bot=bot or _bot())
    asyncio.run(handler(update, context))
    call = update.message.reply_text.await_args
    return call.args[0] if call else None


def _bot(chat=None):
    """The bot as an ORDINARY member: Telegram refuses member lookups."""
    bot = mock.MagicMock(id=1)
    bot.get_chat = mock.AsyncMock(return_value=chat)
    bot.get_chat_member = mock.AsyncMock(
        side_effect=BadRequest("CHAT_ADMIN_REQUIRED")
    )
    bot.send_message = mock.AsyncMock()
    return bot


def _group(chat_id=-1003333333333, username=None, type_="supergroup"):
    return SimpleNamespace(
        id=chat_id, title="مجموعة جديدة", username=username, type=type_
    )


def _registered() -> list[int]:
    with db.get_connection() as conn:
        return [g["chat_id"] for g in publish_groups.list_groups(conn)]


class _StubBot:
    """Minimal bot so a real Application.process_update can dispatch."""

    def __init__(self) -> None:
        self.id = 999
        self.sent: list[str] = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)
        return 1

    async def __call__(self, *args, **kwargs):  # noqa: D401 - no-op
        return None


def _real_app_with_diag():
    """Build a real Application: a group -1 non-blocking diagnostic plus
    the real /addgroup handler in group 0.  Returns (app, sent)."""
    from datetime import datetime, timezone

    from telegram import Update
    from telegram.ext import Application, MessageHandler, filters

    bot = _StubBot()
    app = Application.builder().bot(bot).build()
    seen: list[tuple] = []

    async def diag(update, context):
        seen.append(
            (
                "diag",
                getattr(update.effective_chat, "type", None),
                getattr(update.effective_user, "id", None),
            )
        )

    async def addgroup(update, context):
        await publish_groups.add_group_command(update, context)

    app.add_handler(MessageHandler(filters.ALL, diag), group=-1)
    app.add_handler(
        MessageHandler(filters.Command("addgroup"), addgroup), group=0
    )
    app._initialized = True  # skip initialize() (needs network)
    # Bind the stub bot to the update so message shortcuts (reply_text) work.
    app.bot = bot
    return app, seen, bot


def _addgroup_update(update_id: int, chat_id: int, user_id: int, text: str, bot=None):
    from datetime import datetime, timezone

    from telegram import Chat, Message, MessageEntity, Update, User

    user = User(id=user_id, first_name="admin", is_bot=False)
    chat = Chat(id=chat_id, type="supergroup")
    command = text.split()[0]
    msg = Message(
        message_id=update_id,
        date=datetime.now(timezone.utc),
        chat=chat,
        from_user=user,
        text=text,
        entities=[
            MessageEntity(type="bot_command", offset=0, length=len(command))
        ],
    )
    if bot is not None:
        msg.set_bot(bot)
    return Update(update_id=update_id, message=msg)


class TestDiagnosticHandler:
    def test_group_minus_one_diag_does_not_consume_addgroup(self, tg):
        """Regression: the safe catch-all diagnostic (group=-1,
        block=False) must observe /addgroup but not shadow it, so the
        command still reaches add_group_command and registers."""
        app, seen, bot = _real_app_with_diag()
        _run(app.process_update(
            _addgroup_update(1, -1001111111111, ADMIN, "/addgroup@task_coinbot", bot)
        ))
        # Diagnostic observed it, AND the real handler also ran (the
        # group was registered) -> the catch-all did not consume it.
        assert ("diag", "supergroup", ADMIN) in seen
        assert -1001111111111 in _registered()

    def test_diag_logs_admin_and_group_without_message_text(self, tg):
        """The diagnostic logs chat type/id, user id and command only —
        never message text or tokens."""
        app, seen, bot = _real_app_with_diag()
        _run(app.process_update(
            _addgroup_update(2, -1002222222222, ADMIN, "/addgroup@task_coinbot", bot)
        ))
        diag = [s for s in seen if s[0] == "diag"]
        assert diag and diag[0][1] == "supergroup" and diag[0][2] == ADMIN

    def test_addgroup_by_non_admin_in_group_is_silent(self, tg):
        """A non-admin sending /addgroup in a group stays silent (no
        reply) but the diagnostic still observed the update."""
        app, seen, bot = _real_app_with_diag()
        _run(app.process_update(
            _addgroup_update(3, -1003333333333, WORKER, "/addgroup@task_coinbot", bot)
        ))
        assert ("diag", "supergroup", WORKER) in seen
        assert -1003333333333 not in _registered()
        assert bot.sent == []


class TestGroups:
    def test_register_inside_the_group_or_by_reference(self, tg):
        add = publish_groups.add_group_command
        inside = _group()
        assert "سُجّلت" in _command(add, chat=inside)
        assert "مسجّلة مسبقًا" in _command(add, chat=inside)
        public = _group(-1004444444444, "public_group")
        assert "سُجّلت" in _command(add, "@public_group", bot=_bot(public))
        assert set(_registered()) == {
            GROUP_A, GROUP_B, inside.id, public.id
        }

    @pytest.mark.parametrize("inside", [True, False])
    def test_bot_as_ordinary_member_is_enough(self, tg, inside):
        """No admin rights needed, nothing posted to try the group out,
        and the next approved version really goes there."""
        group = _group()
        bot = _bot(group)
        args = () if inside else (str(group.id),)
        reply = _command(
            publish_groups.add_group_command, *args,
            chat=group if inside else None, bot=bot,
        )
        assert "سُجّلت" in reply
        assert group.id in _registered()
        bot.get_chat_member.assert_not_awaited()
        bot.send_message.assert_not_awaited()
        assert tg.sent == []
        _published_task()
        assert tg.chats("العنوان الأول") \
            == sorted([*EVERYWHERE, str(group.id)])

    def test_group_where_the_bot_cannot_reply_is_still_registered(self, tg):
        group = _group()
        update = mock.MagicMock(effective_chat=group)
        update.effective_user.id = ADMIN
        update.message.reply_text = mock.AsyncMock(side_effect=BadRequest(
            "not enough rights to send text messages to the chat"
        ))
        asyncio.run(publish_groups.add_group_command(
            update, SimpleNamespace(args=[], bot=_bot())
        ))
        update.message.reply_text.assert_awaited_once()
        assert group.id in _registered()

    def test_admin_added_from_the_panel_may_register(self, tg):
        add = publish_groups.add_group_command
        assert _command(add, chat=_group(), actor=WORKER) is None
        db.add_admin_user(WORKER, ADMIN)
        assert "سُجّلت" in _command(add, chat=_group(), actor=WORKER)

    def test_only_admins(self, tg):
        add = publish_groups.add_group_command
        assert _command(add, chat=_group(), actor=WORKER) is None  # silent
        assert _command(add, "@x_group_x", actor=WORKER) \
            == publish_groups.MSG_ADMIN_ONLY
        assert set(_registered()) == {GROUP_A, GROUP_B}

    @pytest.mark.parametrize("chat,expected", [
        (_group(type_="channel"), publish_groups.MSG_NOT_GROUP),
        # The official destination already gets every version.
        (_group(username="Market_Tasks"), publish_groups.MSG_OFFICIAL),
    ])
    def test_refused(self, tg, chat, expected):
        reply = _command(
            publish_groups.add_group_command, str(chat.id), bot=_bot(chat),
        )
        assert reply == expected
        assert set(_registered()) == {GROUP_A, GROUP_B}

    def test_new_group_gets_later_versions_only(self, tg):
        request_id, task_id = _published_task()
        publish_groups.add_group(-1003333333333, "ج", None, "group", ADMIN)
        asyncio.run(tcp.sync_post_async(task_id))
        _restart(tg)
        assert len(tg.sent) == 3
        _revise(request_id)
        _approve(request_id)
        assert "-1003333333333" in tg.chats("العنوان الثاني")

    def test_removed_group_gets_nothing_and_readding_repeats_nothing(self, tg):
        request_id, task_id = _published_task()
        reply = _command(publish_groups.remove_group_command, str(GROUP_A))
        assert "أُزيلت" in reply
        assert str(GROUP_A) not in _command(publish_groups.list_groups_command)
        _revise(request_id)
        _approve(request_id)
        assert tg.chats("العنوان الثاني") == sorted([CHANNEL, str(GROUP_B)])
        publish_groups.add_group(GROUP_A, "أ", None, "supergroup", ADMIN)
        _restart(tg)
        assert len(tg.sent) == 5

    def test_group_upgraded_to_supergroup(self, tg):
        new_id = -1009999999999
        tg.errors[str(GROUP_A)] = ChatMigrated(new_id)
        request_id, task_id = _published_task()
        assert set(_registered()) == {new_id, GROUP_B}
        assert tg.chats("العنوان الأول") \
            == sorted([CHANNEL, str(new_id), str(GROUP_B)])
        _restart(tg)
        assert len(tg.sent) == 3


# ════════════════════════════════════════════════════════════════════
# G. The log, and tasks from before versions existed
# ════════════════════════════════════════════════════════════════════


class TestLog:
    def test_log_shows_version_date_and_result_per_group(self, tg):
        request_id, task_id = _published_task()
        _revise(request_id)
        tg.errors[str(GROUP_A)] = Forbidden("bot was kicked")
        _approve(request_id, actor=ADMIN_2)

        latest, first = task_versions.history(task_id)
        assert (latest["approval_version"], latest["approved_by"]) \
            == (2, ADMIN_2)
        assert latest["approved_at"] and first["approved_at"]
        by_chat = {p["chat_id"]: p for p in latest["publications"]}
        assert by_chat[str(GROUP_B)]["published_at"]
        assert by_chat[str(GROUP_A)]["state"] == "failed"
        assert "kicked" in by_chat[str(GROUP_A)]["last_error"]

        card = _ctl(f"tasks:log:{task_id}")
        assert "الإصدار 2" in card.text and "الإصدار 1" in card.text
        assert latest["approved_at"] in card.text
        assert "مجموعة أ: ❌" in card.text
        assert "مجموعة ب: ✅" in card.text
        tg.errors.clear()
        retry = _press(
            admin_control.control_callback,
            next(b for b in card.buttons if ":retry:" in b),
        )
        assert "مجموعة أ: ✅" in retry.text
        assert not any(":retry:" in b for b in retry.buttons)
        assert len(tg.sent) == 6

    def test_long_log_fits_one_message(self, tg):
        request_id, task_id = _published_task()
        for n in range(2, 26):
            _revise(request_id, title=f"نسخة {n}")
            _approve(request_id)
        text = _ctl(f"tasks:log:{task_id}").text
        # Telegram counts UTF-16 units, not characters.
        assert len(text.encode("utf-16-le")) // 2 <= 4096
        assert "الإصدار 25" in text and "نسخ أقدم" in text
        assert "الإصدار 1\n" not in text


class TestBeforeVersioning:
    def _legacy(self, message_id):
        """A task posted by the previous single-post publisher."""
        request_id, task_id = _published_task()
        with db.transaction() as conn:
            conn.execute("DELETE FROM task_publications")
            conn.execute("DELETE FROM task_approvals")
            conn.execute(
                "INSERT INTO task_channel_posts (task_id, message_id) "
                "VALUES (?, ?)", (task_id, message_id),
            )
        return request_id, task_id

    def _row(self, task_id):
        with db.get_connection() as conn:
            [row] = conn.execute(
                "SELECT * FROM task_publications WHERE task_id = ? "
                "AND approval_version = 1", (task_id,)
            ).fetchall()
        return dict(row)

    @pytest.mark.parametrize("message_id,state", [
        (777, "published"), (None, "uncertain"),
    ])
    @pytest.mark.parametrize("original", [CHANNEL, "@old_channel"])
    def test_known_destination_is_kept(
        self, tg, monkeypatch, original, message_id, state
    ):
        """The operator confirmed where the old posts went; the current
        channel may be the same one or a different one."""
        monkeypatch.setenv("TASKCOIN_LEGACY_CHANNEL", original)
        request_id, task_id = self._legacy(message_id)
        sent = len(tg.sent)
        asyncio.run(tcp.sync_post_async(task_id))
        _restart(tg)
        assert len(tg.sent) == sent, "an old post is never sent again"
        assert _states(task_id, 1) == {original: state}
        assert self._row(task_id)["message_id"] == message_id
        # Its message is edited only in the chat it really lives in.
        edits = [e for e in tg.edited if e.id == 777]
        assert {e.chat for e in edits} == (
            {CHANNEL} if message_id and original == CHANNEL else set()
        )
        _revise(request_id)
        _approve(request_id)
        assert tg.chats("العنوان الثاني") == sorted(EVERYWHERE)

    @pytest.mark.parametrize("message_id", [777, None])
    def test_unknown_destination_is_never_called_published(
        self, tg, message_id
    ):
        """The old table has no chat, and the configured channel may
        have changed since: the post is not attributed to it."""
        request_id, task_id = self._legacy(message_id)
        sent = len(tg.sent)
        asyncio.run(tcp.sync_post_async(task_id))
        _restart(tg)
        _ctl(f"tasks:retry:{task_id}")
        assert len(tg.sent) == sent, "an old post is never sent again"
        assert tg.edited == [], "message 777 may be anything in this chat"
        row = self._row(task_id)
        assert (row["chat_id"], row["state"]) \
            == (task_versions.UNKNOWN_CHAT, "uncertain")
        assert (row["message_id"], row["published_at"]) == (message_id, None)
        log = _ctl(f"tasks:log:{task_id}").text
        assert "وجهة قديمة غير معروفة: ⚠️" in log
        assert "✅" not in log and CHANNEL not in log
        # The next approved version goes everywhere as usual.
        _revise(request_id)
        _approve(request_id)
        assert tg.chats("العنوان الثاني") == sorted(EVERYWHERE)
        assert _states(task_id, 2) == dict.fromkeys(EVERYWHERE, "published")

    def test_init_db_upgrades_an_existing_database(self, tg):
        _request_id, task_id = _published_task()
        with db.transaction() as conn:
            conn.execute("DROP TABLE task_publications")
            conn.execute("DROP TABLE task_approvals")
            conn.execute("DROP TABLE task_publish_groups")
            conn.execute("ALTER TABLE tasks DROP COLUMN needs_review_at")
        db.init_db(db.DB_PATH)
        db.init_db(db.DB_PATH)  # idempotent
        assert db.get_task(task_id)["needs_review_at"] is None
        with db.get_connection() as conn:
            assert publish_groups.list_groups(conn) == []

    def test_approval_history_blocks_reusing_the_task_id(self, tg):
        """ids are recycled after a physical delete; a new task must
        never inherit an old one's versions."""
        task_id = db.create_task("مهمة", "وصف", "manual", 1)
        with db.transaction() as conn:
            task_versions.record_approval(conn, task_id, ADMIN)
        assert db.get_task_dependencies(task_id)["safe_to_delete"] is False
        assert db.delete_task(task_id) is False
