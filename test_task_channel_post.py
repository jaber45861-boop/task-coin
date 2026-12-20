"""
Official-channel publication (PR #12 — post after FINAL approval,
exactly once, state-synced).

Covers the publishing half of the requirement list:

1.  No destination configured → EVERY entrypoint is a silent no-op
    (the module never invents a channel id).
2.  Publish happens only for an APPROVED, active task and at most
    ONCE: the ``task_channel_posts`` PK claim is taken before the
    send, so replays/retries/restarts cannot double-post.
3.  A failed send releases the claim → a retry may post again.
4.  The post carries the startapp button that opens the Mini App
    directly on the task.
5.  Pause/resume/archive DELETE-sync EDIT the SAME message (never a
    second post): paused → notice, no button; closed → closure.
6.  Approval flows wire it in (request approve + wizard confirm),
    proven in their own suites with a fake transport.
"""

from __future__ import annotations

import asyncio

import pytest

import db
import task_channel_post as tcp
import task_creation
import task_funding
import wallet
from task_creation import TaskSpec, create_task_from_spec
from task_taxonomy import VERIFICATION_MANUAL

USDT = wallet.USDT_SCALE
ADVERTISER = 9401
WORKER = 9402

CHANNEL = "@market_tasks_official"
BOT_USERNAME = "Market_Task_bot"


class FakeTransport:
    """Records every send/edit; can be told to fail the next send."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.fail_sends = 0

    async def send(self, chat_id, text, reply_markup=None):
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


def _publish(tid: int, transport: FakeTransport):
    return asyncio.run(tcp.publish_task(tid))


def _post_row(tid: int):
    return tcp.get_post(tid)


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

    def test_notify_without_post_row_touches_nothing(self, env):
        tid = _create()
        assert tcp.notify_state_change(tid) is False
        assert env.edited == []

    def test_notify_without_channel_touches_nothing(
        self, env, monkeypatch
    ):
        tid = _create()
        assert asyncio.run(tcp.publish_task(tid)) is not None  # posted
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
        assert row["state"] == "active"

        # replay / retry / restart path → claim already held
        assert _publish(tid, env) is None
        assert _publish(tid, env) is None
        assert len(env.sent) == 1

    def test_failed_send_releases_the_claim_for_a_retry(self, env):
        tid = _create()
        env.fail_sends = 1
        assert _publish(tid, env) is None
        assert env.sent == []
        assert _post_row(tid) is None  # claim released
        # the retry succeeds exactly once
        assert _publish(tid, env) is not None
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

    def test_notify_is_a_no_op_when_never_posted(self, env):
        tid = _create(paused=True)
        assert tcp.notify_state_change(tid) is False
        assert env.edited == []
