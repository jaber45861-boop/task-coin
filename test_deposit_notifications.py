"""
Deposit Proof Notification Tests
=================================

The server pushes a BEST-EFFORT admin notice after a proof upload is
COMMITTED.  The notice carries a DIRECT review button that opens the
EXACT proof card (``dp:view:<proof id>``) — no hunting through the
dashboard icons.

Covered:

- successful upload schedules exactly ONE notice with a dp:view button
- failed upload schedules nothing
- a dead/unbound inbox never affects the upload
- a scheduler failure never rolls back or repeats anything
- the notice text carries safe facts only (short ids — never
  destinations, credentials or storage keys)
- the button payload reuses the /deposits review path (dp:view)

Run:
    python3 -m pytest test_deposit_notifications.py -q
"""

from __future__ import annotations

import asyncio
import io
import struct

import pytest

import config
import db
import deposit_notifications
import deposit_proof_admin
import deposit_proof_store
import deposit_store
import serve_miniapp

from test_deposit import ADMIN_ID, MIN_UNITS, USER_A, _auth, _make_pm
from test_deposit_verification import AMOUNT
from test_miniapp_auth import _TEST_BOT_TOKEN


def _drain(scheduled: list) -> None:
    """Run every scheduled coroutine to completion."""
    for coroutine in scheduled:
        asyncio.run(coroutine)


class _RecordingNotifier:
    """AdminNotifier-shaped fake that records deliverable arguments."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def notify_system(self, text, *, reply_markup=None, targets=None):
        self.sent.append({"text": text, "reply_markup": reply_markup})
        return [(ADMIN_ID, 1)]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated DB + evidence storage + admin configuration."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    monkeypatch.setenv(
        "DEPOSIT_PROOF_STORAGE_DIR", str(tmp_path / "proofs")
    )
    db_path = str(tmp_path / "deposit_notif.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(USER_A, "alice", "Alice")
    monkeypatch.setattr(config, "ADMINS", [ADMIN_ID])
    yield db_path


@pytest.fixture
def client(env):
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


@pytest.fixture
def bound_inbox():
    """Bind a recording notifier + capturing scheduler to the module."""
    notifier = _RecordingNotifier()
    scheduled: list = []
    deposit_notifications.bind(notifier, lambda coro: scheduled.append(coro))
    yield notifier, scheduled
    deposit_notifications.unbind()


def _png(width: int = 32, height: int = 24) -> bytes:
    """A probe-valid PNG payload (magic + IHDR + dimensions)."""
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\x0dIHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x06\x00\x00\x00"
        + b"\x00" * 16
    )


def _request(db_path: str, *, amount: str = AMOUNT, user_id: int = USER_A):
    pm = _make_pm(db_path, min_units=MIN_UNITS)
    return deposit_store.create_deposit_request(
        user_id=user_id,
        payment_method_id=pm.id,
        amount=amount,
        db_path=db_path,
    )


def _upload(
    client,
    request_id: str,
    data: bytes = _png(),
    *,
    filename: str = "receipt.png",
    headers=None,
):
    payload = {"request_id": request_id}
    if data is not None:
        payload["file"] = (io.BytesIO(data), filename)
    return client.post(
        "/api/deposit/proof",
        data=payload,
        headers=headers if headers is not None else _auth(),
    )

# ════════════════════════════════════════════════════════════════════
# A. Route integration: one notice, post-commit, with a review button
# ════════════════════════════════════════════════════════════════════


class TestRouteSubmissionNotice:

    def test_upload_schedules_one_notice_with_direct_review_button(
        self, env, client, bound_inbox
    ):
        notifier, scheduled = bound_inbox
        req = _request(env)

        response = _upload(client, req.request_id)
        assert response.status_code == 200

        # Exactly one scheduled notice, strictly AFTER the commit.
        assert len(scheduled) == 1
        _drain(scheduled)
        assert len(notifier.sent) == 1
        text = notifier.sent[0]["text"]
        assert str(req.request_id)[:8] in text
        assert str(response.get_json()["proof"]["proof_id"])[:8] in text
        assert "مراجعة الإثبات" in text

        # The ONLY button opens the EXACT proof review card (dp:view) —
        # the same payload the /deposits queue uses.
        markup = notifier.sent[0]["reply_markup"]
        flat = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        assert flat == [
            deposit_proof_admin.view_callback_data(
                response.get_json()["proof"]["proof_id"]
            )
        ]

        # Safe facts only — never destinations/credentials/storage keys.
        assert "destination" not in text.lower()
        assert "proof." not in text  # no storage keys

        # The committed proof row is singular regardless.
        pending = deposit_proof_store.list_pending_proofs(db_path=env)
        assert len(pending) == 1
        assert pending[0].request_id == req.request_id

    def test_failed_upload_schedules_nothing(self, env, client, bound_inbox):
        notifier, scheduled = bound_inbox
        req = _request(env)

        # First upload succeeds and delivers its SINGLE notice…
        assert _upload(client, req.request_id).status_code == 200
        assert len(scheduled) == 1
        _drain(scheduled)
        scheduled[:] = []
        assert len(notifier.sent) == 1
        # …the duplicate pending attempt is refused by the store — the
        # failed attempt schedules/delivers NOTHING extra.
        assert _upload(client, req.request_id).status_code != 200

        assert scheduled == []
        assert len(notifier.sent) == 1
        pending = deposit_proof_store.list_pending_proofs(db_path=env)
        assert len(pending) == 1

    def test_unbound_inbox_never_raises(self, env, client):
        """A stopped bot (inbox unbound) must not break the upload."""
        response = _upload(client, _request(env).request_id)
        assert response.status_code == 200
        # No notifier transport was configured at all — nothing sent.

    def test_scheduler_failure_never_affects_the_upload(self, env, client):
        """A dead bot loop must not roll back the committed store."""
        notifier = _RecordingNotifier()

        def _bad_schedule(coro):
            raise RuntimeError("loop is closed")

        deposit_notifications.bind(notifier, _bad_schedule)
        try:
            response = _upload(client, _request(env).request_id)
        finally:
            deposit_notifications.unbind()

        assert response.status_code == 200
        assert notifier.sent == []  # delivery never happened, upload fine
        pending = deposit_proof_store.list_pending_proofs(db_path=env)
        assert len(pending) == 1


# ════════════════════════════════════════════════════════════════════
# B. Builder units
# ════════════════════════════════════════════════════════════════════


class TestBuilders:

    def test_notification_keyboard_opens_proof_review(self):
        proof_id = "0123456789abcdef"
        markup = deposit_notifications.build_notification_keyboard(proof_id)
        flat = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        assert flat == [deposit_proof_admin.view_callback_data(proof_id)]

    def test_notification_text_is_safe_and_bounded(self):
        proof = type(
            "Proof",
            (),
            {"proof_id": "ab" * 16, "request_id": "cd" * 16},
        )()
        text = deposit_notifications.build_notification_text(proof)
        assert "abababab" in text  # short proof id only
        assert "ab" * 16 not in text  # never the full opaque id
        assert "destination" not in text.lower()
        assert "storage" not in text.lower()

