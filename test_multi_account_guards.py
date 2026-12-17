"""Regression tests for the multi-account (Sybil) guards.

Implements items 1–4 of ``docs/audit/multi-account-sybil-2026-12-17.md``:

1. **S3** — one evidence image belongs to the account that submitted it
   first: the same bytes from a *different* Telegram account are refused
   (409, stable code) before anything is written to disk; the same
   account may re-submit freely.
2. **S2** — the withdrawal review card warns when the payout destination
   is shared by more than one account (a signal, never an automatic
   block).
3. **S4** — unlink is a SOFT unlink: tokens die, the channel claim
   survives, so one YouTube channel can never serve several accounts.
4. **S8** — a non-existent referrer is ignored instead of aborting the
   very first registration.

Run:
    python3 -m pytest test_multi_account_guards.py -v
"""

from __future__ import annotations

import io
import threading
from decimal import Decimal
from types import SimpleNamespace

import pytest

import config
import db
import deposit_routes
import deposit_proof_store
import proof_content_index
import serve_miniapp
import social_accounts
import withdrawal_admin
import withdrawal_store
from social_accounts import DuplicateLinkError, SocialAccountService
from test_deposit import USER_A, _auth, _make_pm
from test_deposit_proof import _png, _request, _upload
from test_miniapp_auth import _TEST_BOT_TOKEN, _make_init_data

USER_B = 4402
CHANNEL_X = "UC0TestChannelId0000000X"
CHANNEL_Y = "UC0TestChannelId0000000Y"
PROVIDER = social_accounts.PROVIDER_YOUTUBE


# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated DB + evidence storage + admin configuration."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TEST_BOT_TOKEN)
    monkeypatch.setenv("DEPOSIT_PROOF_STORAGE_DIR", str(tmp_path / "proofs"))
    monkeypatch.setenv(
        "SOCIAL_TOKEN_ENCRYPTION_KEY",
        "R_abDPGmrQaPuYOk8IsTnAeIA2pqy0vcSaBybBMv01I=",
    )
    db_path = str(tmp_path / "guards.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    db.register_user(USER_A, "alice", "Alice")
    db.register_user(USER_B, "bob", "Bob")
    monkeypatch.setattr(config, "ADMINS", [900_001])
    yield db_path


@pytest.fixture
def client(env):
    serve_miniapp.app.config["TESTING"] = True
    return serve_miniapp.app.test_client()


# ── 1. Evidence fingerprint (S3) ──────────────────────────────────────


class TestEvidenceFingerprint:
    def test_first_claim_wins_and_same_account_may_retry(self, env):
        data = _png()
        assert proof_content_index.claim(
            data, kind="deposit", user_id=USER_A
        ) is True
        # Same account, same bytes → a legitimate retry, never a block.
        assert proof_content_index.claim(
            data, kind="deposit", user_id=USER_A
        ) is False

    def test_another_account_is_refused(self, env):
        data = _png()
        proof_content_index.claim(data, kind="deposit", user_id=USER_A)
        with pytest.raises(proof_content_index.DuplicateProofContent) as exc:
            proof_content_index.claim(data, kind="deposit", user_id=USER_B)
        assert exc.value.code == "duplicate_proof_content"

    def test_owner_is_readable_for_investigations(self, env):
        data = _png()
        proof_content_index.claim(data, kind="task", user_id=USER_B)
        assert proof_content_index.owner_of(data) == USER_B
        assert proof_content_index.owner_of(_png(width=2048)) is None

    def test_different_bytes_never_collide(self, env):
        assert proof_content_index.claim(
            _png(width=10), kind="deposit", user_id=USER_A
        )
        assert proof_content_index.claim(
            _png(width=11), kind="deposit", user_id=USER_B
        )

    def test_claim_is_atomic_under_concurrency(self, env):
        data = _png(width=99)
        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock = threading.Lock()

        def attempt(user_id: int) -> None:
            barrier.wait()
            try:
                proof_content_index.claim(data, kind="deposit", user_id=user_id)
                result = "claimed"
            except proof_content_index.DuplicateProofContent:
                result = "duplicate"
            with lock:
                outcomes.append(result)

        threads = [
            threading.Thread(target=attempt, args=(USER_A,)),
            threading.Thread(target=attempt, args=(USER_B,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert sorted(outcomes) == ["claimed", "duplicate"]

    def test_bad_input_is_rejected(self, env):
        with pytest.raises(proof_content_index.ProofContentError):
            proof_content_index.claim(b"x", kind="wallet", user_id=USER_A)
        with pytest.raises(proof_content_index.ProofContentError):
            proof_content_index.claim(b"x", kind="deposit", user_id=0)
        with pytest.raises(proof_content_index.ProofContentError):
            proof_content_index.content_hash("not-bytes")


class TestUploadRouteUsesTheFingerprint:
    def test_second_account_gets_a_stable_409(self, client, env):
        first = _request(env)
        assert _upload(client, first.request_id, _png()).status_code == 200

        second = _request(env, user_id=USER_B)
        response = _upload(
            client, second.request_id, _png(), headers=_auth(USER_B)
        )
        assert response.status_code == 409
        assert response.get_json()["error"] == "duplicate_proof"
        # Nothing was attached to the second deposit request.
        assert deposit_proof_store.get_pending_proof(second.request_id) is None

    def test_rejected_duplicate_writes_no_file(self, client, env, tmp_path):
        first = _request(env)
        _upload(client, first.request_id, _png())
        stored = list((tmp_path / "proofs").iterdir())

        second = _request(env, user_id=USER_B)
        _upload(client, second.request_id, _png(), headers=_auth(USER_B))
        assert list((tmp_path / "proofs").iterdir()) == stored

    def test_same_account_may_reuse_its_own_image(self, client, env):
        first = _request(env)
        assert _upload(client, first.request_id, _png()).status_code == 200

        # A new deposit request from the SAME account, same screenshot.
        second = _request(env)
        assert _upload(client, second.request_id, _png()).status_code == 200


# ── 2. Shared payout destination (S2) ─────────────────────────────────


def _insert_withdrawal(
    db_path: str, request_id: str, user_id: int, dest: str,
    status: str = "pending",
):
    with db.get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO withdrawal_requests (request_id, user_id, method,"
            " amount_egp_minor, fee_egp_minor, amount_native_minor,"
            " fee_native_minor, native_unit, wallet_rate_usdt_egp,"
            " rate_captured_at, rate_provider, status, user_destination)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                request_id, user_id, "vodafone_cash", 1000, 100, 1000, 100,
                "EGP", "50", "2026-12-17T00:00:00+00:00", "cbe", status,
                dest,
            ),
        )


def _card(dest: str, user_id: int = USER_A, request_id: str = "req-1"):
    return SimpleNamespace(
        request_id=request_id,
        user_id=user_id,
        method="vodafone_cash",
        pm_display_name="Vodafone Cash",
        pm_asset="EGP",
        pm_network=None,
        pm_provider="vodafone",
        amount_egp=Decimal("10.00"),
        fee_egp=Decimal("1.00"),
        wallet_debit_units=1000,
        user_destination=dest,
        status="pending",
        created_at="2026-12-17 12:00:00",
        wallet_rate_usdt_egp="50.00",
        rate_provider="cbe",
        rate_captured_at="2026-12-17T12:00:00+00:00",
        rate_usdt_egp=None,
    )


class TestSharedPayoutDestination:
    def test_counts_distinct_accounts_only(self, env):
        _insert_withdrawal(env, "w1", USER_A, "01000000000")
        # same account, earlier (already completed) request
        _insert_withdrawal(env, "w2", USER_A, "01000000000", status="completed")
        assert withdrawal_store.count_accounts_using_destination(
            "01000000000"
        ) == 1

        _insert_withdrawal(env, "w3", USER_B, "01000000000")
        assert withdrawal_store.count_accounts_using_destination(
            "01000000000"
        ) == 2

    def test_presentation_differences_still_match(self, env):
        _insert_withdrawal(env, "w1", USER_A, "0100-000-0000")
        _insert_withdrawal(env, "w2", USER_B, "0100 000 0000")
        assert withdrawal_store.count_accounts_using_destination(
            "01000000000"
        ) == 2

    def test_empty_destination_is_zero(self, env):
        assert withdrawal_store.count_accounts_using_destination("") == 0
        assert withdrawal_store.count_accounts_using_destination(None) == 0

    def test_card_warns_when_destination_is_shared(self, env):
        _insert_withdrawal(env, "w1", USER_A, "01000000000")
        _insert_withdrawal(env, "w2", USER_B, "01000000000")
        text = withdrawal_admin.build_detail_text(_card("01000000000"))
        assert "مستخدمة في 2 حساب مختلف" in text
        # The card's existing facts are untouched.
        assert "وجهة دفع المستخدم: 01000000000" in text

    def test_card_has_no_warning_for_a_single_account(self, env):
        _insert_withdrawal(env, "w1", USER_A, "01000000000")
        text = withdrawal_admin.build_detail_text(_card("01000000000"))
        assert "حساب مختلف" not in text

    def test_card_survives_a_lookup_failure(self, env, monkeypatch):
        def boom(*_args, **_kwargs):
            raise RuntimeError("db down")

        monkeypatch.setattr(
            withdrawal_store, "count_accounts_using_destination", boom
        )
        text = withdrawal_admin.build_detail_text(_card("01000000000"))
        assert "وجهة دفع المستخدم: 01000000000" in text


# ── 3. Soft unlink keeps the channel claim (S4) ───────────────────────


class TestSoftUnlink:
    def _link(self, user_id: int, channel: str) -> None:
        SocialAccountService.link(
            user_id, PROVIDER, channel, "scope", access_token="tok-" + channel
        )

    def test_another_account_cannot_claim_an_unlinked_channel(self, env):
        self._link(USER_A, CHANNEL_X)
        assert SocialAccountService.unlink(USER_A, PROVIDER) is True

        with pytest.raises(DuplicateLinkError):
            self._link(USER_B, CHANNEL_X)

    def test_same_account_may_relink_its_own_channel(self, env):
        self._link(USER_A, CHANNEL_X)
        SocialAccountService.unlink(USER_A, PROVIDER)
        self._link(USER_A, CHANNEL_X)

        account = SocialAccountService.get(USER_A, PROVIDER)
        assert account is not None
        assert account.provider_user_id == CHANNEL_X

    def test_unlink_wipes_tokens_and_keeps_one_claim_row(self, env):
        self._link(USER_A, CHANNEL_X)
        SocialAccountService.unlink(USER_A, PROVIDER)

        with db.get_connection(env) as conn:
            rows = conn.execute(
                "SELECT * FROM social_accounts WHERE provider_user_id = ?",
                (CHANNEL_X,),
            ).fetchall()
        assert len(rows) == 1
        assert rows[0]["status"] == social_accounts.STATUS_REVOKED
        assert rows[0]["access_token_encrypted"] is None
        assert rows[0]["refresh_token_encrypted"] is None
        assert rows[0]["user_id"] == USER_A

    def test_switching_channels_retires_the_old_claim(self, env):
        self._link(USER_A, CHANNEL_X)
        self._link(USER_A, CHANNEL_Y)

        assert len(SocialAccountService.list_accounts(USER_A)) == 1
        with pytest.raises(DuplicateLinkError):
            self._link(USER_B, CHANNEL_X)

    def test_unlink_of_another_user_is_a_no_op(self, env):
        self._link(USER_A, CHANNEL_X)
        assert SocialAccountService.unlink(USER_B, PROVIDER) is False
        assert SocialAccountService.get(USER_A, PROVIDER) is not None


# ── 4. Bogus referrer never blocks registration (S8) ──────────────────


class TestReferralAttribution:
    def test_nonexistent_referrer_is_ignored(self, env):
        assert db.register_user(555001, "newbie", "New", referred_by=999_999)
        user = db.get_user(555001)
        assert user["referred_by"] is None

    def test_existing_referrer_is_recorded(self, env):
        assert db.register_user(555002, "referred", "R", referred_by=USER_A)
        assert db.get_user(555002)["referred_by"] == USER_A

    def test_self_referral_is_still_blocked(self, env):
        assert db.register_user(555003, "self", "S", referred_by=555003)
        assert db.get_user(555003)["referred_by"] is None

    def test_first_referrer_wins(self, env):
        db.register_user(555004, "first", "F", referred_by=USER_A)
        db.register_user(555004, "first", "F", referred_by=USER_B)
        assert db.get_user(555004)["referred_by"] == USER_A
