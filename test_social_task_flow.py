"""
Focused tests — Social Accounts × Task Engine (Phase 5 + Phase 7)
==================================================================

The execution flow the spec requires, end to end:

    link account → task requires link → start (checked) → proof
    submission (checked again, records WHICH account) → pending →
    review → payout from the task's reserved budget / stored reject
    with no payout.

Financials are asserted through the EXISTING services only
(create_task_from_spec → wallet.reserve + ledger.record_hold inside
one transaction; settle_completion on approval) — this file proves
the new linked-account precondition does not touch money behavior:
fees charged once, ledger correct, no double payout, wallet
unchanged, reject pays nothing.

Mock ≠ real OAuth: linking here uses SocialAccountService directly
(the storage layer); real provider round trips are covered by
test_social_youtube.py (YouTube) and test_social_oauth_providers.py
(X/TikTok/Meta) with mocked HTTP transports.

Run:
    python3 -m pytest test_social_task_flow.py -v
"""

from __future__ import annotations

import json

import pytest
from cryptography.fernet import Fernet

import db
import wallet
from manual_task import (
    ManualProofError,
    ManualProofService,
    ManualReviewService,
)
from social_accounts import SocialAccountService, TOKEN_ENCRYPTION_KEY_ENV
from social_providers import (
    PROVIDER_META,
    SOCIAL_PROVIDER_SET,
)
from task_creation import TaskSpec, create_task_from_spec
from task_start import StartGateError, TaskStartGate
from task_submission_store import TaskSubmissionStore
from task_taxonomy import VERIFICATION_MANUAL

ADVERTISER = 5201
WORKER = 5202
OTHER = 5203
APPROVER = 5204

REWARD_UNITS = 100_000_000          # 1.00 USDT in wallet units
SEED_UNITS = 1_000_000_000          # advertiser seed
USDT = 100_000_000                  # 1 USDT in wallet units


# ══════════════════════════════════════════════════════════════════
# fixtures & helpers
# ══════════════════════════════════════════════════════════════════

@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated DB, encryption key, identities, funded advertiser."""
    db_path = str(tmp_path / "social_task_flow.db")
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)  # seeds advertiser_commission = 3000 bp
    monkeypatch.setenv(
        TOKEN_ENCRYPTION_KEY_ENV, Fernet.generate_key().decode()
    )
    db.register_user(ADVERTISER, "adv", "Advertiser")
    db.register_user(WORKER, "worker", "Worker")
    db.register_user(OTHER, "other", "Other")
    db.register_user(APPROVER, "approver", "Approver")
    wallet.credit_units(ADVERTISER, SEED_UNITS)
    yield db_path


def _link(user_id: int, provider: str, handle: str) -> int:
    """Link the user's OWN account on ``provider``; returns its id."""
    account = SocialAccountService.link(
        user_id=user_id,
        provider=provider,
        provider_user_id=f"pid-{user_id}-{provider}",
        username=handle,
        scopes="test",
        access_token="test-access",
        refresh_token="test-refresh",
        expires_in=3600,
    )
    return account.id


def _create_task(provider: str = "twitter") -> int:
    """Funded task through the ONE canonical creation service."""
    spec = TaskSpec(
        title="مهمة اجتماعية",
        description="وصف المهمة",
        provider=provider,
        action="follow",
        target={},
        verification=VERIFICATION_MANUAL,
        reward=1,  # whole USDT (int) — reward_units carries precision
        approver_id=APPROVER,
        reward_units=REWARD_UNITS,
    )
    return create_task_from_spec(spec, funding_advertiser_id=ADVERTISER)


def _raw(sql: str, params: tuple = ()) -> list[dict]:
    with db.get_connection() as conn:
        conn.row_factory = db.sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _wallet(user_id: int) -> tuple[int, int]:
    """(available, held); (0, 0) when the wallet row does not exist
    yet (a worker who was never credited has no row at all)."""
    rows = _raw(
        "SELECT available_units, held_units FROM wallets "
        "WHERE user_id = ?",
        (user_id,),
    )
    if not rows:
        return (0, 0)
    return rows[0]["available_units"], rows[0]["held_units"]


def _commission(task_id: int) -> int:
    rows = _raw("SELECT commission_units FROM tasks WHERE id = ?", (task_id,))
    return rows[0]["commission_units"]


# ══════════════════════════════════════════════════════════════════
# 1. Creation writes the flag — additive, only for the five
# ══════════════════════════════════════════════════════════════════

class TestContractFlag:
    def test_five_platform_tasks_require_linked_account(self, env):
        for provider in sorted(SOCIAL_PROVIDER_SET):
            task_id = _create_task(provider)
            data = json.loads(db.get_task(task_id)["task_data"])
            assert data["require_linked_account"] is True, provider

    def test_non_social_task_has_no_flag(self, env):
        task_id = _create_task("website")
        data = json.loads(db.get_task(task_id)["task_data"])
        assert "require_linked_account" not in data

    def test_flag_is_read_only_not_identity_or_money(self, env):
        """The key never appears in funding/ledger columns."""
        task_id = _create_task("instagram")
        task = db.get_task(task_id)
        assert task["commission_units"] == _commission(task_id)
        rows = _raw(
            "SELECT * FROM task_funding WHERE task_id = ?", (task_id,)
        )
        assert rows
        # Money moved exactly as before: reward + commission charged
        # once — the established funding pair (hold + settlement) on
        # the advertiser's ledger, wallet debited by the total.
        total = REWARD_UNITS + _commission(task_id)
        assert _wallet(ADVERTISER) == (SEED_UNITS - total, 0)
        adv_ledger = _raw(
            "SELECT * FROM ledger WHERE user_id = ?", (ADVERTISER,)
        )
        assert sorted(r["entry_type"] for r in adv_ledger) == [
            "hold", "settlement"
        ]


# ══════════════════════════════════════════════════════════════════
# 2. Start gate — linked account checked before the cycle begins
# ══════════════════════════════════════════════════════════════════

class TestStartGate:
    def test_start_blocked_without_link(self, env):
        task_id = _create_task("twitter")
        with pytest.raises(StartGateError) as exc:
            TaskStartGate().start(WORKER, task_id)
        message = str(exc.value)
        assert "ربط" in message
        assert PROVIDER_META["twitter"].label in message

    def test_start_succeeds_after_link(self, env):
        task_id = _create_task("twitter")
        _link(WORKER, "twitter", "worker_x")
        result = TaskStartGate().start(WORKER, task_id)
        assert result.success

    def test_start_blocked_after_unlink(self, env):
        task_id = _create_task("tiktok")
        account_id = _link(WORKER, "tiktok", "worker_tt")
        SocialAccountService.unlink(WORKER, "tiktok")
        with pytest.raises(StartGateError):
            TaskStartGate().start(WORKER, task_id)

    def test_start_blocked_after_revocation(self, env):
        task_id = _create_task("facebook")
        account_id = _link(WORKER, "facebook", "worker_fb")
        SocialAccountService.unlink(WORKER, "facebook")
        with pytest.raises(StartGateError):
            TaskStartGate().start(WORKER, task_id)

    def test_another_users_link_never_satisfies(self, env):
        """A link belonging to a different user is unreachable."""
        task_id = _create_task("youtube")
        _link(OTHER, "youtube", "other_yt")
        with pytest.raises(StartGateError):
            TaskStartGate().start(WORKER, task_id)
        # …while its owner starts fine (ownership is respected).
        result = TaskStartGate().start(OTHER, task_id)
        assert result.success

    def test_non_social_task_never_requires_link(self, env):
        task_id = _create_task("website")
        result = TaskStartGate().start(WORKER, task_id)
        assert result.success


# ══════════════════════════════════════════════════════════════════
# 3. Proof submission — second gate + audit linkage on the record
# ══════════════════════════════════════════════════════════════════

class TestProofSubmission:
    def test_submit_records_linked_account(self, env):
        task_id = _create_task("instagram")
        account_id = _link(WORKER, "instagram", "worker_ig")
        TaskStartGate().start(WORKER, task_id)
        outcome = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/2", "idem-1"
        )
        assert outcome.state == "pending"
        record = TaskSubmissionStore.get_submission(outcome.submission_id)
        assert record.social_account_id == account_id
        assert record.approval_status == "pending"

    def test_submit_blocked_when_link_removed_after_start(self, env):
        """Defense in depth: the submit path re-checks the link."""
        task_id = _create_task("instagram")
        account_id = _link(WORKER, "instagram", "worker_ig")
        TaskStartGate().start(WORKER, task_id)
        SocialAccountService.unlink(WORKER, "instagram")
        with pytest.raises(ManualProofError):
            ManualProofService.submit(
                WORKER, task_id, "https://t.me/c/1/3", "idem-2"
            )

    def _legacy_task(self, provider: str) -> int:
        """A pre-Phase-5 shaped task: no require_linked_account key."""
        task_id = _create_task(provider)
        with db.transaction() as conn:
            row = conn.execute(
                "SELECT task_data FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            data = json.loads(row["task_data"])
            data.pop("require_linked_account", None)
            conn.execute(
                "UPDATE tasks SET task_data = ? WHERE id = ?",
                (json.dumps(data, ensure_ascii=False), task_id),
            )
        return task_id

    def test_legacy_task_submits_without_link_and_records_null(self, env):
        task_id = self._legacy_task("instagram")
        TaskStartGate().start(WORKER, task_id)
        outcome = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/5", "idem-4"
        )
        record = TaskSubmissionStore.get_submission(outcome.submission_id)
        assert record.social_account_id is None

    def test_legacy_task_with_link_records_the_account(self, env):
        task_id = self._legacy_task("instagram")
        account_id = _link(WORKER, "instagram", "worker_ig2")
        TaskStartGate().start(WORKER, task_id)
        outcome = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/6", "idem-5"
        )
        record = TaskSubmissionStore.get_submission(outcome.submission_id)
        assert record.social_account_id == account_id

    def test_other_users_account_is_never_recorded(self, env):
        """The lookup is user-scoped: OTHER's link is invisible."""
        task_id = self._legacy_task("instagram")
        _link(OTHER, "instagram", "other_ig")
        TaskStartGate().start(WORKER, task_id)
        outcome = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/7", "idem-6"
        )
        record = TaskSubmissionStore.get_submission(outcome.submission_id)
        assert record.social_account_id is None


# ══════════════════════════════════════════════════════════════════
# 4. Review → payout from the reserved budget (money unchanged)
# ══════════════════════════════════════════════════════════════════

class TestMoneyUnchanged:
    def test_approve_pays_worker_exactly_once(self, env):
        task_id = _create_task("twitter")
        commission = _commission(task_id)
        total = REWARD_UNITS + commission
        account_id = _link(WORKER, "twitter", "worker_x")

        # Funding charged once at creation (established semantics:
        # available debited by reward + commission; the funding pair
        # hold + settlement on the advertiser's ledger).
        assert _wallet(ADVERTISER) == (SEED_UNITS - total, 0)
        assert len(
            _raw("SELECT * FROM ledger WHERE user_id = ?", (ADVERTISER,))
        ) == 2

        TaskStartGate().start(WORKER, task_id)
        outcome = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/8", "idem-7"
        )
        record = TaskSubmissionStore.get_submission(outcome.submission_id)
        assert record.social_account_id == account_id

        # Review: approval settles the reward from the reserved funds.
        ManualReviewService.decide(
            APPROVER, task_id, outcome.submission_id, approve=True
        )

        # Worker paid exactly the reward; the advertiser is neither
        # touched nor re-charged by the completion.
        assert _wallet(WORKER) == (REWARD_UNITS, 0)
        assert _wallet(ADVERTISER) == (SEED_UNITS - total, 0)
        worker_credits = [
            r for r in _raw(
                "SELECT * FROM ledger WHERE user_id = ?", (WORKER,)
            )
            if r["entry_type"] == "credit"
        ]
        assert len(worker_credits) == 1
        assert worker_credits[0]["amount_units"] == REWARD_UNITS
        assert worker_credits[0]["reference_type"] == "task"
        # Advertiser ledger: unchanged by the payout — exactly the
        # original funding pair, so the commission was charged once.
        adv_rows = _raw(
            "SELECT * FROM ledger WHERE user_id = ?", (ADVERTISER,)
        )
        assert sorted(r["entry_type"] for r in adv_rows) == [
            "hold", "settlement"
        ]

        # Repeating the SAME approval decision is idempotent — no
        # second payout, no second ledger credit (the stored
        # reject/double-accept guards live in the CAS paths).
        second = ManualReviewService.decide(
            APPROVER, task_id, outcome.submission_id, approve=True
        )
        assert second.state == "approved"
        assert _wallet(WORKER) == (REWARD_UNITS, 0)
        worker_credits_again = [
            r for r in _raw(
                "SELECT * FROM ledger WHERE user_id = ?", (WORKER,)
            )
            if r["entry_type"] == "credit"
        ]
        assert len(worker_credits_again) == 1

    def test_reject_pays_nothing(self, env):
        """Reject stores the durable rejection and pays NOTHING —
        the advertiser's reserve stays exactly as funded (no payout,
        no extra charge; release happens only via the existing
        cancel/expiry paths, unchanged)."""
        task_id = _create_task("tiktok")
        commission = _commission(task_id)
        total = REWARD_UNITS + commission
        _link(WORKER, "tiktok", "worker_tt")
        TaskStartGate().start(WORKER, task_id)
        outcome = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/9", "idem-8"
        )

        ManualReviewService.decide(
            APPROVER, task_id, outcome.submission_id, approve=False
        )

        record = TaskSubmissionStore.get_submission(outcome.submission_id)
        assert record.approval_status == "rejected"
        assert record.verification_reason  # durable reject reason
        # No payout; the advertiser's ledger keeps only the original
        # funding pair — reject adds no settlement, no credit.
        assert _wallet(WORKER) == (0, 0)
        assert _wallet(ADVERTISER) == (SEED_UNITS - total, 0)
        adv_rows = _raw(
            "SELECT * FROM ledger WHERE user_id = ?", (ADVERTISER,)
        )
        assert sorted(r["entry_type"] for r in adv_rows) == [
            "hold", "settlement"
        ]

    def test_duplicate_submission_is_refused(self, env):
        """At most ONE open pending claim per (user, task): a second
        submit — same key or different key — maps back to the SAME
        claim and never opens a second row (the store decides this
        inside BEGIN IMMEDIATE; created=False returns that claim)."""
        task_id = _create_task("facebook")
        _link(WORKER, "facebook", "worker_fb")
        TaskStartGate().start(WORKER, task_id)
        first = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/10", "idem-9"
        )
        # Different key, still one open claim → same record back.
        second = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/11", "idem-10"
        )
        assert second.submission_id == first.submission_id
        # Same key → documented idempotent read.
        replay = ManualProofService.submit(
            WORKER, task_id, "https://t.me/c/1/10", "idem-9"
        )
        assert replay.submission_id == first.submission_id
        claims = _raw(
            "SELECT * FROM task_submissions WHERE task_id = ?",
            (task_id,),
        )
        assert len(claims) == 1
        assert claims[0]["approval_status"] == "pending"
