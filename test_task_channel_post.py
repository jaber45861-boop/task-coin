"""
Official-channel publication (PR #12 — post after FINAL approval,
exactly once, state-synced).

Covers the publishing half of the requirement list:

1.  No destination configured → EVERY entrypoint is a silent no-op
    (the module never invents a channel id).
2.  Publish happens only for an APPROVED, active task and at most
    ONCE per version: the ``task_publications`` claim is taken before
    the send, so replays/retries/restarts cannot double-post.
3.  A rejected send stays retryable → a retry may post again.
4.  The post carries the startapp button that opens the Mini App
    directly on the task.
5.  Pause/resume/archive DELETE-sync EDIT the SAME message (never a
    second post): paused → notice, no button; closed → closure.
6.  Approval flows wire it in (request approve + wizard confirm),
    proven in their own suites with a fake transport.

Versions, re-approval and the registered groups are covered in
``test_task_versions.py``.
"""

from __future__ import annotations

import asyncio

import pytest

import db
import serve_miniapp
import task_channel_post as tcp
import task_creation
import task_funding
import wallet
from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data
from task_creation import TaskSpec, create_task_from_spec
from task_taxonomy import VERIFICATION_MANUAL

USDT = wallet.USDT_SCALE
ADVERTISER = 9401
WORKER = 9402

INIT_DATA_HEADER = "X-Telegram-Init-Data"

CHANNEL = "@market_tasks_official"
BOT_USERNAME = "Market_Task_bot"


class FakeTransport:
    """Records every send/edit; can be told to fail the next send."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.fail_sends = 0
        self.raise_on_send: Exception | None = None

    async def send(self, chat_id, text, reply_markup=None):
        if self.raise_on_send is not None:
            exc, self.raise_on_send = self.raise_on_send, None
            raise exc
        if self.fail_sends > 0:
            self.fail_sends -= 1
            raise RuntimeError("send failed on purpose")
        self.sent.append(
            {"chat": chat_id, "text": text, "markup": reply_markup}
        )
        return 700000 + len(self.sent)

    async def edit(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append(
            {
                "chat": chat_id,
                "message_id": message_id,
                "text": text,
                "markup": reply_markup,
            }
        )
        return True


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated DB + registered advertiser + configured channel and
    fake transport wired into the module's default entrypoints."""
    db_path = str(tmp_path / "channel_post.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(ADVERTISER, "adv", "Advertiser")
    db.register_user(WORKER, "worker", "Worker")
    wallet.credit_units(ADVERTISER, 100 * USDT)

    monkeypatch.setenv("TASKCOIN_OFFICIAL_CHANNEL", CHANNEL)
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", BOT_USERNAME)
    # initData HMAC validation on the owner routes needs the token
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)

    transport = FakeTransport()
    monkeypatch.setattr(tcp, "_default_send", lambda: transport.send)
    monkeypatch.setattr(tcp, "_default_edit", lambda: transport.edit)
    return transport


def _create(max_executions=None, *, paused: bool = False) -> int:
    whole, _fraction = divmod(1 * USDT, USDT)
    spec = TaskSpec(
        title="مهمة النشر",
        description="وصف المهمة للنشر في القناة",
        provider="instagram",
        action="follow",
        target={},
        verification=VERIFICATION_MANUAL,
        reward=whole,
        approver_id=ADVERTISER,
        reward_units=1 * USDT,
        max_executions=max_executions,
    )
    tid = create_task_from_spec(spec, funding_advertiser_id=ADVERTISER)
    if paused:
        with db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET paused = 1 WHERE id = ?", (tid,)
            )
    return tid


def _client():
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


def _auth(user_id: int) -> dict:
    return {INIT_DATA_HEADER: _make_init_data(user_id=user_id)}


def _publish(tid: int, transport: FakeTransport) -> int | None:
    """Publish; the message id when something was delivered now."""
    if not asyncio.run(tcp.publish_task(tid)):
        return None
    return _post_row(tid)["message_id"]


def _post_row(tid: int):
    """The channel's publication row (one version in this suite)."""
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM task_publications WHERE task_id = ?", (tid,)
        ).fetchone()
    return dict(row) if row is not None else None


# ════════════════════════════════════════════════════════════════════
# 1. Nothing configured → nowhere to post
# ════════════════════════════════════════════════════════════════════


class TestChannelConfiguration:
    """config.get_official_channel: confirmed default + env override."""

    def test_confirmed_default_channel_applies_when_env_absent(
        self, monkeypatch
    ):
        import config

        monkeypatch.delenv("TASKCOIN_OFFICIAL_CHANNEL", raising=False)
        assert config.get_official_channel() == "@Market_Task_bot"

    def test_env_override_wins_over_the_default(self, monkeypatch):
        import config

        monkeypatch.setenv("TASKCOIN_OFFICIAL_CHANNEL", "-100555")
        assert config.get_official_channel() == "-100555"

    def test_explicit_empty_env_disables_publishing(self, monkeypatch):
        import config

        monkeypatch.setenv("TASKCOIN_OFFICIAL_CHANNEL", "")
        assert config.get_official_channel() == ""
        assert tcp.configured_channel() == ""


class TestUnconfiguredIsSilent:
    def test_no_channel_means_no_post_no_claim(self, env, monkeypatch):
        # env PRESENT and empty = publishing explicitly disabled
        monkeypatch.setenv("TASKCOIN_OFFICIAL_CHANNEL", "")
        tid = _create()
        assert _publish(tid, env) is None
        assert env.sent == []
        assert _post_row(tid) is None

    def test_notify_without_post_row_on_an_inactive_task_is_noop(
        self, env
    ):
        # an ACTIVE never-posted task would be HEALED (covered in
        # TestStateSyncEditsTheSameMessage); an inactive one is a
        # silent no-op: nothing to edit, nothing worth publishing
        tid = _create(paused=True)
        assert tcp.notify_state_change(tid) is False
        assert env.sent == []
        assert env.edited == []

    def test_notify_without_channel_touches_nothing(
        self, env, monkeypatch
    ):
        tid = _create()
        assert _publish(tid, env) is not None  # posted
        monkeypatch.setenv("TASKCOIN_OFFICIAL_CHANNEL", "")
        assert tcp.notify_state_change(tid) is False
        assert env.edited == []


# ════════════════════════════════════════════════════════════════════
# 2. Exactly-once publishing with the startapp button
# ════════════════════════════════════════════════════════════════════


class TestPublishExactlyOnce:
    def test_posts_once_with_the_task_button(self, env):
        tid = _create(max_executions=10)
        assert _publish(tid, env) is not None
        assert len(env.sent) == 1
        post = env.sent[0]
        assert post["chat"] == CHANNEL
        assert "مهمة النشر" in post["text"]
        # plan info reaches the channel card
        assert "من10" in post["text"] or "من 10" in post["text"]
        # the button opens the Mini App ON this task
        button = post["markup"].inline_keyboard[0][0]
        assert (
            button.url
            == f"https://t.me/{BOT_USERNAME}/startapp?startapp=task{tid}"
        )
        row = _post_row(tid)
        assert row["message_id"] is not None
        assert row["state"] == "published"

        # replay / retry / restart path → claim already held
        assert _publish(tid, env) is None
        assert _publish(tid, env) is None
        assert len(env.sent) == 1

    def test_definitive_rejection_stays_retryable(
        self, env
    ):
        """Telegram REJECTED the send (nothing delivered) → logged as
        failed, and a later retry may post exactly once."""
        from telegram.error import BadRequest

        tid = _create()
        env.raise_on_send = BadRequest("chat not found")
        assert _publish(tid, env) is None
        assert env.sent == []
        row = _post_row(tid)
        assert row["state"] == "failed"  # retry allowed
        assert "chat not found" in row["last_error"]
        assert _publish(tid, env) is not None
        assert len(env.sent) == 1

    def test_ambiguous_failure_holds_the_claim_and_never_double_posts(
        self, env
    ):
        """Delivery UNKNOWN (timeout/network/unknown error) → the
        claim is KEPT as 'uncertain': every later attempt is blocked,
        so a message that DID go out can never be posted twice."""
        tid = _create()
        env.fail_sends = 1  # RuntimeError = ambiguous
        assert _publish(tid, env) is None
        assert env.sent == []
        row = _post_row(tid)
        assert row is not None
        assert row["message_id"] is None
        assert row["state"] == "uncertain"
        # every later attempt is blocked → zero duplicates
        assert _publish(tid, env) is None
        assert _publish(tid, env) is None
        assert env.sent == []

    def test_crash_after_send_before_record_never_reposts(
        self, env, monkeypatch
    ):
        """THE disconnect window: the message reached Telegram but
        message_id could not be saved.  The claim must stay held so
        the next attempt cannot send a second copy."""
        tid = _create()
        original_record = tcp._record_sent

        def broken_record(*args):
            raise RuntimeError("crash before message_id save")

        monkeypatch.setattr(tcp, "_record_sent", broken_record)
        assert _publish(tid, env) is None  # sent, unrecorded
        assert len(env.sent) == 1          # the message DID go out
        row = _post_row(tid)
        assert row is not None and row["message_id"] is None  # held

        # "recovery" with the DB working again: the held claim blocks
        # a second send — exactly one message exists, ever.
        monkeypatch.setattr(tcp, "_record_sent", original_record)
        assert _publish(tid, env) is None
        assert len(env.sent) == 1

    @pytest.mark.parametrize(
        "kw", [{"paused": True}, {"paused": False}]
    )
    def test_inactive_tasks_are_never_published(self, env, kw):
        if kw["paused"]:
            tid = _create(paused=True)
            assert _publish(tid, env) is None
            assert env.sent == []
            assert _post_row(tid) is None
        else:
            tid = _create()
            assert _publish(tid, env) is not None  # control: active posts


class TestNeverPublishesClosedTasks:
    def test_archived_task_is_not_published(self, env):
        tid = _create()
        with db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET archived_at = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                (tid,),
            )
        assert _publish(tid, env) is None
        assert env.sent == []


# ════════════════════════════════════════════════════════════════════
# 3. The SAME message follows the task's state
# ════════════════════════════════════════════════════════════════════


class TestStateSyncEditsTheSameMessage:
    def test_pause_disable_archive_edit_one_message(self, env):
        tid = _create(max_executions=5)
        mid = _publish(tid, env)
        assert mid is not None
        assert len(env.sent) == 1  # posts are never duplicated

        # pause → the button goes away, the notice appears
        with db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET paused = 1 WHERE id = ?", (tid,)
            )
        assert tcp.notify_state_change(tid) is True
        assert len(env.sent) == 1  # still ONE post
        assert len(env.edited) == 1
        edit = env.edited[-1]
        assert edit["message_id"] == mid
        assert edit["chat"] == CHANNEL
        assert "موقوفة" in edit["text"]
        assert edit["markup"] is None  # no open button while paused

        # resume → same message, button restored
        with db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET paused = 0 WHERE id = ?", (tid,)
            )
        assert tcp.notify_state_change(tid) is True
        assert len(env.edited) == 2
        edit = env.edited[-1]
        assert "موقوفة" not in edit["text"]
        button = edit["markup"].inline_keyboard[0][0]
        assert f"task{tid}" in button.url

        # archive → closure notice, no button, still ONE post
        with db.transaction() as conn:
            conn.execute(
                "UPDATE tasks SET archived_at = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                (tid,),
            )
        assert tcp.notify_state_change(tid) is True
        assert len(env.sent) == 1
        edit = env.edited[-1]
        assert "أُغلقت" in edit["text"]
        assert edit["markup"] is None

        # and publishing again after the archive stays impossible
        assert _publish(tid, env) is None
        assert len(env.sent) == 1

    def test_notify_is_a_no_op_when_never_posted_and_inactive(
        self, env
    ):
        tid = _create(paused=True)
        assert tcp.notify_state_change(tid) is False
        assert env.sent == []
        assert env.edited == []

    def test_state_sync_heals_a_missing_post_for_an_active_task(
        self, env
    ):
        """No recorded message + ACTIVE task → the sync path runs the
        exactly-once publisher (the natural retry after an earlier
        failure), then only ever edits that one message."""
        tid = _create()
        assert tcp.notify_state_change(tid) is True
        assert len(env.sent) == 1
        assert _post_row(tid)["message_id"] is not None
        # a second notify edits, never re-sends
        assert tcp.notify_state_change(tid) is True
        assert len(env.sent) == 1
        assert len(env.edited) == 1

    def test_identical_edit_counts_as_success(self, env, monkeypatch):
        """A no-op edit (Bot API: 400 'message is not modified') is a
        clean success, not a sync failure."""
        from telegram.error import BadRequest

        tid = _create()
        assert _publish(tid, env) is not None

        def raise_same(chat_id, message_id, text, reply_markup=None):
            raise BadRequest("message is not modified")

        monkeypatch.setattr(tcp, "_default_edit", lambda: raise_same)
        assert asyncio.run(tcp.sync_post_async(tid)) is True


class TestOwnerRouteSyncIntegration:
    """The owner HTTP routes (pause/resume/edit/archive/delete) must
    EDIT the single channel message — never post a second one — and
    repeated actions are idempotent (409/404 → no extra edit)."""

    def test_pause_resume_edit_archive_delete_update_one_message(
        self, env
    ):
        c = _client()
        tid = _create(max_executions=5)
        assert _publish(tid, env) is not None
        assert len(env.sent) == 1
        first_message_id = None

        # ── pause → button-less notice; second pause → 409 no-op ──
        r = c.post(
            f"/api/tasks/{tid}/pause",
            headers=_auth(ADVERTISER), json={},
        )
        assert r.status_code == 200, r.get_data(as_text=True)
        assert len(env.edited) == 1
        first_message_id = env.edited[-1]["message_id"]
        assert "موقوفة" in env.edited[-1]["text"]
        assert env.edited[-1]["markup"] is None
        r = c.post(
            f"/api/tasks/{tid}/pause",
            headers=_auth(ADVERTISER), json={},
        )
        assert r.status_code == 409
        assert len(env.edited) == 1  # idempotent: no extra edit

        # ── resume → button restored on the SAME message ──────────
        r = c.post(
            f"/api/tasks/{tid}/resume",
            headers=_auth(ADVERTISER), json={},
        )
        assert r.status_code == 200, r.get_data(as_text=True)
        assert len(env.edited) == 2
        assert env.edited[-1]["markup"] is not None

        # ── PATCH owner (edit) → under review: the same message
        #    loses its button and never shows the unapproved text ──
        r = c.patch(
            f"/api/tasks/{tid}/owner",
            headers=_auth(ADVERTISER),
            json={"title": "عنوان محدث"},
        )
        assert r.status_code == 200, r.get_data(as_text=True)
        assert len(env.edited) == 3
        assert r.get_json()["needs_review"] is True
        assert "عنوان محدث" not in env.edited[-1]["text"]
        assert "قيد المراجعة" in env.edited[-1]["text"]
        assert env.edited[-1]["markup"] is None

        # ── archive → closure notice; second archive → 409 ────────
        r = c.post(
            f"/api/tasks/{tid}/archive",
            headers=_auth(ADVERTISER), json={"confirm": True},
        )
        assert r.status_code == 200, r.get_data(as_text=True)
        assert len(env.edited) == 4
        assert "أُغلقت" in env.edited[-1]["text"]
        assert env.edited[-1]["markup"] is None
        r = c.post(
            f"/api/tasks/{tid}/archive",
            headers=_auth(ADVERTISER), json={"confirm": True},
        )
        assert r.status_code == 409
        assert len(env.edited) == 4

        # ── delete → closure stays; second delete → 404 ───────────
        r = c.post(
            f"/api/tasks/{tid}/delete",
            headers=_auth(ADVERTISER), json={"confirm": True},
        )
        assert r.status_code == 200, r.get_data(as_text=True)
        assert len(env.edited) == 5
        r = c.post(
            f"/api/tasks/{tid}/delete",
            headers=_auth(ADVERTISER), json={"confirm": True},
        )
        assert r.status_code == 404
        assert len(env.edited) == 5

        # EVERY edit targeted the one Telegram message; only one post
        # was ever sent, through the whole lifecycle.
        assert len(env.sent) == 1
        for edit in env.edited:
            assert edit["message_id"] == first_message_id
            assert edit["chat"] == CHANNEL
