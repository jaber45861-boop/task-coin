"""
Referral Commission Engine (MT-REF-01)
======================================

Referral commissions are calculated from the task's PROVEN platform commission snapshot (``task_funding.commission_units``) using the ``referral_commission`` setting in effect at settlement time, within the existing attribution model (``users.referred_by``).  The agreed initial default is ``300 bp = 3 %``.
satisfies the money-safety brief:

* NO fixed signup / registration / referral reward exists or is added:
  a referred registration only stores attribution.  Nothing is minted
  at signup.
* The commission is NOT a percentage of the task value, the advertiser
  balance or the advertiser commission — it is a percentage of the
  task's PROVEN platform commission snapshot
  (``task_funding.commission_units`` / ``tasks.commission_units``),
  which is booked at funding time and delivered explicitly to
  :func:`settle` as ``profit_units``.  The engine never re-derives,
  re-subtracts or invents that number (no double subtraction of a cost
  that the profit figure already reflects).
* Eligible base: :func:`resolve_eligible_profit_units` returns
  ``task_funding.commission_units`` when the task is funded and the
  snapshot is a positive integer; otherwise it returns ``None``
  (fail-closed) and NO commission is minted.  The engine never
  recomputes a historical task at the live ``advertiser_commission``
  rate — the snapshot is immutable per task.
* Settlement-gated: the hook runs ONLY at the task settlement event
  (``TaskRewardService.settle_completion``, inside the CompletionGate's
  ``BEGIN IMMEDIATE`` transaction) — after the task is approved and
  settled and the worker reward is credited.  Registration, task
  creation, funding and proof submission never touch this code.
* Exactly-once: one audit row + one ledger ``'referral'`` credit per
  completion cycle, keyed by ``referral_commission:<referred>:<task>:
  <cycle_token>``.  Layered guards — the ledger's idempotency/reference
  uniqueness (with LedgerService replay semantics), the audit table's
  ``UNIQUE`` idempotency_key and ``UNIQUE(referred_user_id, task_id,
  cycle_token)`` — make a duplicate impossible even across concurrent
  writers (BEGIN IMMEDIATE serializes the settlement anyway).
* Atomic: wallet credit + ledger entry + audit row run on the CALLER's
  open transaction; a failure in the write phase propagates so the
  outer transaction rolls the completion, reward and commission back
  together — never a commission without its ledger row or vice versa.
* Integer accounting only: ``commission = profit_units × rate_bp //
  COMMISSION_SCALE`` with floor to the smallest wallet unit (1 USDT =
  100,000,000 atomic units, the existing no-float model).  Rates are
  basis points from the registered ``referral_commission`` setting, read server-side at settlement time.  The agreed initial default is ``300 bp = 3 %``; it is a default only and may be changed by an admin.

Self-referral defence: the referrer relation is read server-side from
``users.referred_by`` inside the transaction and re-verified to be a
DIFFERENT, EXISTING user before anything is written; a missing or
self relation silently skips the commission (never an error, never a
guess).

Run:
    python3 -m pytest test_referral_commission.py -q
"""

from __future__ import annotations

import logging
import sqlite3

import platform_settings as ps
import wallet
from ledger import LedgerEntryNotFoundError, LedgerService

logger = logging.getLogger(__name__)

# Ledger reference_type (allowed by the ledger schema CHECK) and the
# stable identity prefix for every commission.
REFERENCE_TYPE = "referral"
REFERENCE_PREFIX = "referral_commission"


class ReferralCommissionError(Exception):
    """A referral commission cannot be issued without leaving an
    inconsistent state.  Raised only from the WRITE phase — the caller's
    transaction must roll back."""


def commission_units_from_profit(profit_units: object, rate_bp: object) -> int:
    """Exact commission units for a PROVEN profit at an exact rate.

    ``profit_units * rate_bp // COMMISSION_SCALE`` — integer math only
    (no float, no ``round()``), floor toward the smallest unit the
    wallet supports.  Zero/negative profit, non-int or out-of-range
    inputs → ``0`` (the caller then skips issuance; a negative
    commission is never produced by construction).
    """
    if (
        isinstance(profit_units, bool)
        or not isinstance(profit_units, int)
        or isinstance(rate_bp, bool)
        or not isinstance(rate_bp, int)
    ):
        return 0
    if profit_units <= 0 or rate_bp < 0 or rate_bp > ps.COMMISSION_SCALE:
        return 0
    if profit_units > (9_223_372_036_854_775_807) // max(rate_bp, 1):
        # int64 overflow guard — fail closed instead of wrapping/REAL.
        return 0
    return (profit_units * rate_bp) // ps.COMMISSION_SCALE


# ── Production profit resolution (fail-closed) ───────────────────────

def resolve_eligible_profit_units(connection: sqlite3.Connection, task_id: int):
    """The ONLY production source of the referral-commission base.

    Returns the PROVEN platform commission units for *task_id* as exact
    integer units, or ``None`` when it cannot be proven (no commission).

    The eligible base is the task's immutable platform-commission snapshot
    (``task_funding.commission_units`` / ``tasks.commission_units``) — the
    advertiser fee actually booked at funding time.  It is NOT the task
    value, NOT the live ``advertiser_commission`` setting, and NOT a
    re-derived net profit.  The engine never recomputes a historical
    task at the current rate.

    If the task is not funded, or its commission snapshot is NULL / missing
    / zero, the resolver returns ``None`` (fail-closed) and no commission
    is minted.
    """
    try:
        row = connection.execute(
            "SELECT commission_units FROM task_funding "
            "WHERE task_id = ?",
            (task_id,),
        ).fetchone()
    except sqlite3.Error as exc:  # database failure → fail closed
        logger.warning(
            "Referral commission resolution failed (DB) task=%d: %s",
            task_id, exc,
        )
        return None
    if row is None:
        logger.info(
            "Referral commission skipped: task=%d not funded "
            "(reason=commission_not_provable)", task_id,
        )
        return None
    commission_units = row["commission_units"]
    if (
        commission_units is None
        or not isinstance(commission_units, int)
        or isinstance(commission_units, bool)
        or commission_units <= 0
    ):
        logger.info(
            "Referral commission skipped: task=%d has no provable "
            "platform commission (reason=commission_not_provable)", task_id,
        )
        return None
    return commission_units


# ── Referral relationship (server-side, transactional) ────────────────

def _referrer_relation(
    connection: sqlite3.Connection, referred_user_id: int
) -> int | None:
    """The verified referrer of *referred_user_id*, on this connection.

    Returns ``None`` when the user does not exist, is not attributed,
    or the stored relation would be a self-referral (data anomaly —
    register_user already forbids it; never trust anything client-side).
    """
    try:
        row = connection.execute(
            "SELECT referred_by FROM users WHERE user_id = ?",
            (referred_user_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning(
            "Referral relation read failed for user=%d: %s",
            referred_user_id, exc,
        )
        return None
    if row is None or row["referred_by"] is None:
        return None
    referred_by = row["referred_by"]
    if not isinstance(referred_by, int) or referred_by == referred_user_id:
        logger.warning(
            "Referral relation anomaly for user=%d referred_by=%r "
            "(rejected)",
            referred_user_id, referred_by,
        )
        return None
    exists = connection.execute(
        "SELECT 1 FROM users WHERE user_id = ?", (referred_by,)
    ).fetchone()
    if exists is None:
        logger.warning(
            "Referral referrer missing for relation user=%d referrer=%d "
            "(rejected)",
            referred_user_id, referred_by,
        )
        return None
    return referred_by


# ── Core issuer (write phase) ─────────────────────────────────────────

def settle(
    connection: sqlite3.Connection,
    *,
    referred_user_id: int,
    task_id: int,
    cycle_token: str,
    profit_units: int,
    rate_bp: int | None = None,
) -> int | None:
    """Credit the referrer's share of a proven platform commission snapshot, atomically.

    Runs on the caller's open ``db.transaction()`` connection.  Returns
    the credited units, or ``None`` when nothing is issued (no relation,
    unprovable/missing data, zero amount, or an already-recorded
    replay).  Write-phase failures raise (the outer transaction rolls
    back); read-phase failures skip silently (fail-closed).
    """
    if connection is None:
        raise ReferralCommissionError("settle requires an open transaction conn")

    referrer = _referrer_relation(connection, referred_user_id)
    if referrer is None:
        return None  # no verified referral relation — nothing to pay

    # profit/rate are explicit, validated inputs — never client-derived.
    if (
        isinstance(profit_units, bool)
        or not isinstance(profit_units, int)
        or profit_units <= 0
    ):
        logger.info(
            "Referral commission skipped: unprovable profit for "
            "user=%d task=%d", referred_user_id, task_id,
        )
        return None

    if rate_bp is None:
        try:
            rate_bp = ps.get_required_setting(ps.REFERRAL_COMMISSION)
        except ps.SettingNotFoundError:
            logger.warning(
                "Referral commission skipped: setting unset "
                "(user=%d task=%d)", referred_user_id, task_id,
            )
            return None
    if isinstance(rate_bp, bool) or not isinstance(rate_bp, int):
        return None

    amount = commission_units_from_profit(profit_units, rate_bp)
    if amount <= 0:
        logger.info(
            "Referral commission rounded to zero: user=%d referrer=%d "
            "task=%d profit=%d rate=%d bp",
            referred_user_id, referrer, task_id, profit_units, rate_bp,
        )
        return None

    idempotency_key = (
        f"{REFERENCE_PREFIX}:{referred_user_id}:{task_id}:{cycle_token}"
    )
    ledger = LedgerService(connection=connection)

    # Idempotency guard — ledger first (the accounting source of truth).
    try:
        existing = ledger.get_by_idempotency_key(idempotency_key)
    except LedgerEntryNotFoundError:
        existing = None
    if existing is not None:
        logger.info(
            "Referral commission already recorded for key=%s; "
            "no second credit", idempotency_key,
        )
        return existing.amount_units

    # Second, the audit table (its UNIQUE idempotency_key backs the
    # ledger and makes a concurrent duplicate an error).
    already = connection.execute(
        "SELECT commission_units FROM referral_commissions "
        "WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()
    if already is not None:
        return already["commission_units"]

    metadata = {
        "cycle": cycle_token,
        "profit_units": profit_units,
        "rate_bp": rate_bp,
        "referred_user_id": referred_user_id,
        "referrer_user_id": referrer,
        "task_id": task_id,
    }

    # 1) wallet: referrer available += amount (on THIS connection).
    wallet.ensure_wallet(referrer, connection=connection)
    wallet.credit_units(referrer, amount, connection=connection)

    # 2) ledger: the matching 'referral' credit on the SAME connection.
    entry = ledger.record_credit(
        referrer,
        amount_units=amount,
        reference_type=REFERENCE_TYPE,
        reference_id=idempotency_key,
        idempotency_key=idempotency_key,
        metadata=metadata,
    )

    # 3) audit row — the DB backs the ledger for replays.
    try:
        cursor = connection.execute(
            "INSERT INTO referral_commissions ("
            " referred_user_id, referrer_user_id, task_id, cycle_token,"
            " profit_units, rate_bp, commission_units, idempotency_key,"
            " ledger_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                referred_user_id, referrer, task_id, cycle_token,
                profit_units, rate_bp, amount, idempotency_key, entry.id,
            ),
        )
    except sqlite3.IntegrityError as exc:
        # A concurrent/duplicate audit row won the race — replay it.
        replay = connection.execute(
            "SELECT commission_units FROM referral_commissions "
            "WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if replay is not None:
            return replay["commission_units"]
        raise ReferralCommissionError(
            f"referral commission audit insert failed: {exc}"
        ) from exc

    logger.info(
        "Referral commission credited: referrer=%d amount=%d "
        "referred=%d task=%d profit=%d rate=%d ledger=%s id=%s",
        referrer, amount, referred_user_id, task_id, profit_units,
        rate_bp, entry.id, cursor.lastrowid,
    )
    return amount


def run_after_completion(
    connection: sqlite3.Connection,
    *,
    referred_user_id: int,
    task_id: int,
    cycle_token: str,
) -> int | None:
    """Production entry — invoked once at the task settlement event.

    Resolves the PROVEN platform commission base from
    ``task_funding.commission_units`` (the immutable snapshot booked at
    funding time).  When the task is funded and the snapshot is a
    positive integer, the resolver returns that value and
    :func:`settle` credits the referrer ``profit_units × rate_bp //
    COMMISSION_SCALE``.  When the task is not funded or the snapshot is
    missing / NULL / zero, the resolver returns ``None`` (fail-closed)
    and nothing is written.  A resolver error never breaks the
    completion/reward flow (read phase is exception-safe).  The write
    phase (``settle``) propagates real integrity failures so the whole
    settlement rolls back atomically.
    """
    profit = resolve_eligible_profit_units(connection, task_id)
    if profit is None:
        return None
    return settle(
        connection,
        referred_user_id=referred_user_id,
        task_id=task_id,
        cycle_token=cycle_token,
        profit_units=profit,
    )

