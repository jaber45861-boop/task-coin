"""
Deposit Notification Tests
==========================

Instant admin alerts around deposit submissions — BEST-EFFORT
SIDE EFFECTS around the already-committed store writes, exactly like
``test_withdrawal_notifications`` for withdrawals.

Covered (the operator's seven conditions):

1. a NEW deposit request schedules exactly one 🔔 notice carrying
   every required field (name, user id, amount, currency, method,
   timestamp) to the configured ADMINS private chats;
2. opening the form / a rejected creation schedules NOTHING (the
   notice fires only AFTER the row is committed);
3. the same request id is announced at most once (idempotency set on
   top of the once-only call site);
4. a failing create (validation AND store failure) sends no notice;
5. a Telegram delivery failure never breaks the committed create —
   the route still answers 200 and the row survives;
6. a non-admin pressing the notification's own review buttons gets
   the standard refusal and moves no money (the buttons are the
   EXISTING ``dp:`` callbacks — ``deposit_proof_admin`` enforces
   ``config.is_admin``);
7. the existing proof review flow is untouched — the proof notice
   merely reuses its keyboard (✅ اعتماد / ❌ رفض / ⬅️ رجوع) and a
   proof upload still lands in the same queue.

Delivery goes through the REAL ``AdminNotifier`` with recording
transports, so ADMINS-only targeting is asserted for real.

Run:
    python -m pytest test_deposit_notifications.py -q
"""

from __future__ import annotations

import asyncio

import pytest

import db
import deposit_notifications
import deposit_proof_admin
import deposit_proof_store
import deposit_store
from admin_notifier import AdminNotifier
import admin_notifier as admin_notifier_module

from test_deposit import (
    ADMIN_ID,
    INIT_DATA_HEADER,
    MIN_UNITS,
    USER_A,
    _auth,
    _make_pm,
    _payload,
    _post,
    env,        # noqa: F401 — pytest fixture
    client,     # noqa: F401 — pytest fixture
)
from test_deposit_proof import (
    STRANGER,
    _context,
    _png,
    _request,
    _upload,
    _run,
)
from test_payment_methods import _answered, _callback


# ── Recording transports behind the REAL AdminNotifier ──────────────


class _Recorder:
    """Captures (chat_id, text, markup) / photo deliveries."""

    def __init__(self) -> None:
        self.texts: list[tuple[int, str, object]] = []
        self.photos: list[tuple[int, str, bytes, object]] = []

    async def send(self, chat_id, text):
        self.texts.append((chat_id, text, None))

    async def markup_send(self, chat_id, text, markup):
        self.texts.append((chat_id, text, markup))
        return len(self.texts)

    async def photo_send(self, chat_id, text, image, markup):
        self.photos.append((chat_id, text, image, markup))
        return len(self.photos)


@pytest.fixture
def bound(env, monkeypatch, tmp_path):  # noqa: F811 — wraps imported env
    """Real AdminNotifier (ADMINS-only targeting) + captured
    scheduler, bound into deposit_notifications for the test."""
    monkeypatch.setenv(
        "DEPOSIT_PROOF_STORAGE_DIR", str(tmp_path / "proofs")
    )
    # admin_notifier binds config.ADMINS at import — patch THE
    # BINDING the notifier actually reads (env already patched
    # config.ADMINS for everyone else).
    monkeypatch.setattr(admin_notifier_module, "ADMINS", [ADMIN_ID])
    recorder = _Recorder()
    notifier = AdminNotifier(
        recorder.send,
        markup_send=recorder.markup_send,
        photo_send=recorder.photo_send,
    )
    scheduled: list = []

    def scheduler(coroutine):
        scheduled.append(coroutine)
        return None

    deposit_notifications.bind(notifier, scheduler)
    yield recorder, scheduled
    deposit_notifications.unbind()


def _drain(scheduled: list) -> None:
    """Run every scheduled coroutine to completion."""
    for coroutine in scheduled:
        asyncio.run(coroutine)


def _create_ok(client, env, amount: str = "1.5"):  # noqa: F811
    pm = _make_pm(env, min_units=MIN_UNITS)
    response = _post(client, _payload(pm.id, amount))
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["request"]


# ════════════════════════════════════════════════════════════════════
# A. New request → exactly one 🔔 notice with the required fields
# ════════════════════════════════════════════════════════════════════


class TestCreationNotice:

    def test_create_schedules_exactly_one_notice_with_all_fields(
        self, client, env, bound  # noqa: F811
    ):
        recorder, scheduled = bound
        created = _create_ok(client, env)

        # ONE notice, scheduled only AFTER the row exists
        assert len(scheduled) == 1
        _drain(scheduled)
        assert len(recorder.texts) == 1

        chat_id, text, _markup = recorder.texts[0]
        # delivered to the configured admin's PRIVATE chat only
        assert chat_id == ADMIN_ID
        # every field the operator asked for
        assert "🔔 طلب إيداع جديد" in text
        assert "@alice" in text                    # display name
        assert str(USER_A) in text                 # Telegram user id
        assert "1.5" in text                       # amount
        assert "USDT" in text                      # deposit currency
        assert "TEST DEPOSIT" in text              # payment method
        assert "🕒 التاريخ:" in text
        # a pending request is never presented as confirmed
        assert "لم يُؤكَّد" in text
        # the row really exists (notification is POST-commit)
        assert deposit_store.get_deposit_request(
            created["request_id"]
        ) is not None

    def test_opening_the_form_schedules_nothing(self, client, env, bound):  # noqa: F811
        _recorder, scheduled = bound
        response = client.get(
            "/api/deposit/methods", headers=_auth()
        )
        assert response.status_code == 200
        assert scheduled == []

    def test_notify_is_idempotent_for_the_same_request(self, env, bound):  # noqa: F811
        recorder, scheduled = bound
        deposit = _request(env)
        deposit_notifications.notify_submission(deposit)
        deposit_notifications.notify_submission(deposit)  # replay
        assert len(scheduled) == 1
        _drain(scheduled)
        assert len(recorder.texts) == 1

    def test_each_new_request_notifies_once(self, client, env, bound):  # noqa: F811
        recorder, scheduled = bound
        _create_ok(client, env)
        _create_ok(client, env)  # a second, DIFFERENT request
        assert len(scheduled) == 2
        _drain(scheduled)
        assert len(recorder.texts) == 2


# ════════════════════════════════════════════════════════════════════
# B. No notice before / without a successful save
# ════════════════════════════════════════════════════════════════════


class TestNoNoticeWithoutSave:

    def test_rejected_create_sends_nothing(self, client, env, bound):  # noqa: F811
        _recorder, scheduled = bound
        pm = _make_pm(env, min_units=MIN_UNITS)
        # below the configured minimum → store refuses, nothing written
        response = _post(client, _payload(pm.id, "0.00000001"))
        assert response.status_code >= 400
        assert scheduled == []
        assert _deposit_count(env) == 0

    def test_invalid_method_sends_nothing(self, client, env, bound):  # noqa: F811
        _recorder, scheduled = bound
        response = _post(client, _payload(424242, "1.5"))
        assert response.status_code >= 400
        assert scheduled == []

    def test_store_failure_sends_nothing(
        self, client, env, bound, monkeypatch  # noqa: F811
    ):
        _recorder, scheduled = bound
        pm = _make_pm(env, min_units=MIN_UNITS)

        def boom(**kwargs):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(
            deposit_store, "create_deposit_request", boom
        )
        response = _post(client, _payload(pm.id, "1.5"))
        assert response.status_code >= 400
        assert scheduled == []

    def test_unbound_module_never_raises(self, env):  # noqa: F811
        deposit_notifications.unbind()
        deposit = _request(env)
        # no bot loop bound → silent skip, NEVER an exception that
        # could fail the user's request
        deposit_notifications.notify_submission(deposit)
        deposit_notifications.notify_proof_submitted(
            _proof_of(deposit), deposit, b"\x89PNG"
        )


def _deposit_count(env) -> int:  # noqa: F811
    with db.get_connection() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM deposit_requests"
        ).fetchone()["n"]


def _proof_of(deposit):
    return deposit_proof_store.submit_proof(
        request_id=deposit.request_id,
        user_id=deposit.user_id,
        storage_key="0123456789abcdef0123456789abcdef.png",
        mime_type="image/png",
        size_bytes=10,
        width=8,
        height=8,
    )


# ════════════════════════════════════════════════════════════════════
# C. Telegram failure never touches the committed deposit
# ════════════════════════════════════════════════════════════════════


class TestDeliveryFailureIsolation:

    def test_delivery_failure_keeps_create_intact(
        self, client, env, bound, monkeypatch  # noqa: F811
    ):
        _recorder, scheduled = bound
        pm = _make_pm(env, min_units=MIN_UNITS)
        response = _post(client, _payload(pm.id, "1.5"))
        assert response.status_code == 200  # the user is unaffected

        # the transport explodes like a dead Telegram API
        async def boom(*args, **kwargs):
            raise RuntimeError("telegram down")

        monkeypatch.setattr(
            deposit_notifications._notifier.__class__,
            "notify_system",
            boom,
        )
        # draining runs the real _deliver, which logs and swallows —
        # nothing may escape, nothing may roll back
        _drain(scheduled)

        request_id = response.get_json()["request"]["request_id"]
        stored = deposit_store.get_deposit_request(request_id)
        assert stored is not None
        assert stored.status == deposit_store.STATUS_PENDING
        assert _deposit_count(env) == 1


# ════════════════════════════════════════════════════════════════════
# D. Proof upload → 🧾 notice with the EXISTING review buttons
# ════════════════════════════════════════════════════════════════════


class TestProofNotice:

    def test_proof_upload_notifies_with_the_existing_review_keyboard(
        self, client, env, bound  # noqa: F811
    ):
        recorder, scheduled = bound
        deposit = _request(env)
        response = _upload(client, deposit.request_id, _png())
        assert response.status_code == 200, response.get_data(as_text=True)

        assert len(scheduled) == 1
        _drain(scheduled)
        assert len(recorder.photos) == 1

        chat_id, text, image, markup = recorder.photos[0]
        assert chat_id == ADMIN_ID
        assert "🧾 تم رفع إثبات دفع" in text
        assert str(deposit.user_id) in text
        assert image.startswith(b"\x89PNG")

        # the keyboard IS the current review mechanism: the same dp:
        # callbacks /deposits uses (✅ اعتماد ask-approve, ❌ رفض
        # ask-reject, ⬅️ رجوع list)
        proof = deposit_proof_store.get_pending_proof(deposit.request_id)
        assert proof is not None
        callback_data = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        assert (
            deposit_proof_admin.ask_approve_callback_data(proof.proof_id)
            in callback_data
        )
        assert (
            deposit_proof_admin.ask_reject_callback_data(proof.proof_id)
            in callback_data
        )
        assert (
            deposit_proof_admin.page_callback_data(1) in callback_data
        )

    def test_proof_notice_is_idempotent_per_proof(self, env, bound):  # noqa: F811
        recorder, scheduled = bound
        deposit = _request(env)
        proof = _proof_of(deposit)
        deposit_notifications.notify_proof_submitted(
            proof, deposit, b"\x89PNG"
        )
        deposit_notifications.notify_proof_submitted(
            proof, deposit, b"\x89PNG"
        )  # replay
        assert len(scheduled) == 1
        _drain(scheduled)
        assert len(recorder.photos) == 1


# ════════════════════════════════════════════════════════════════════
# E. The notification's buttons obey the EXISTING authorization
# ════════════════════════════════════════════════════════════════════


class TestButtonsStayAdminOnly:

    def test_non_admin_pressing_the_notice_buttons_is_refused(
        self, client, env, bound  # noqa: F811
    ):
        _recorder, _scheduled = bound
        deposit = _request(env)
        response = _upload(client, deposit.request_id, _png())
        assert response.status_code == 200
        proof = deposit_proof_store.get_pending_proof(deposit.request_id)
        assert proof is not None

        # the EXACT payloads the notification keyboard carries
        for data in (
            deposit_proof_admin.ask_approve_callback_data(
                proof.proof_id
            ),
            deposit_proof_admin.ask_reject_callback_data(
                proof.proof_id
            ),
            deposit_proof_admin.do_approve_callback_data(
                proof.proof_id
            ),
            deposit_proof_admin.do_reject_callback_data(
                proof.proof_id
            ),
        ):
            callback = _callback(STRANGER, data)
            _run(deposit_proof_admin.proof_callback(callback, _context()))
            assert _answered(callback.callback_query) == (
                deposit_proof_admin.MSG_ADMIN_ONLY
            )

        # zero financial mutation, proof still pending review
        assert proof.status == deposit_proof_store.STATUS_PENDING_REVIEW
        still = deposit_proof_store.get_pending_proof(deposit.request_id)
        assert still is not None
        # the upload's own notification stays scheduled-but-undrained
        # safe: run it so no coroutine leaks past the test
        _drain(_scheduled)
