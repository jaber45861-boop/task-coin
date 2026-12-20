"""
Task Close Settlement — reservations + refund (timeout/archive/delete)
======================================================================

The ONE place an unfinished execution's claim on the task budget is
settled and the advertiser's unclaimed money is returned.  Used when
the advertiser closes a task (``POST /api/tasks/<id>/archive`` or
``.../delete``), and — through :func:`settle_task_if_closed` —
whenever a verdict lands AFTER the close on a proof the close
withheld (manual reject, referral reject, auto-verification
failure/error): the released obligation is paid back on the spot,
never left reserved.  The deadline sweep itself (``task_capacity``)
only ends cycles — the money side of a timeout is observed through
:func:`task_budget` (the freed claim raises ``refundable_units``).

Existing money model (nothing here invents a new one)
-----------------------------------------------------

* ``task_funding.fund_task`` charged ``reward_units + commission_units``
  from the advertiser ONCE at creation (reserve → hold → settlement).
* Every completed worker was credited ``tasks.reward_units`` through
  ``TaskRewardService`` (ledger ``credit``, ``reference_type='task'``,
  metadata carries the exact ``task_id``).
* ``commission_units`` is the platform's fee — it is NOT part of the
  refundable budget and never returns.

Refund formula (recomputed on every settlement, so retries are safe)::

    refundable = max(0, pool − paid − obligations
                       − already_refunded − still_reserved)

    pool               task_funding.reward_units (immutable snapshot;
                       0 for an unfunded task)
    paid               Σ ledger credits produced by task_reward for
                       this task (metadata.task_id, JSON1 exact match —
                       never a string glob, the cycle token contains
                       colons)
    obligations        (pending proofs awaiting review)
                       × the CURRENT task reward — this money is
                       reserved for the reviewer's decision, never
                       refunded before the decision lands
    already_refunded   Σ previous task_refund credits for this task
    still_reserved     unfinished cycles still claiming the budget
                       (no-proof starts within their window, plus
                       auto-verifications in flight) — released
                       cycles subtract nothing

Because the formula re-derives everything from committed rows inside
the caller's ``BEGIN IMMEDIATE`` transaction, calling it twice (or
crashing between wallet and ledger) can never pay twice: the second
call sees ``already_refunded`` and computes 0, and each individual
settlement is atomic with its ledger entry.

Boundaries (this module must NOT):

* open, commit or roll back a transaction — the caller owns it
  (archive/delete endpoints wrap release + refund + task-state write
  in ONE ``db.transaction()``);
* touch wallets or ledgers except through the existing
  ``wallet.credit_units`` / ``LedgerService.record_credit`` services;
* refund anything to workers, referrals or any wallet that is not the
  task's funding advertiser;
* use floats or round() — integer atomic units only.

Run:
    python3 -m pytest test_task_timeout_settlement.py -v
"""

from __future__ import annotations

import logging
import sqlite3

import db
import wallet
from ledger import LedgerService
from task_capacity import _utcnow_text
from task_funding import get_funding
from task_reward import TaskRewardService

logger = logging.getLogger(__name__)

# Ledger vocabulary for a close refund: reference_type stays 'task'
# (schema CHECK) with a distinct, per-settlement unique reference id.
REFUND_REFERENCE_PREFIX = "task_refund"


class TaskSettlementError(Exception):
    """The close settlement cannot proceed (corrupt money rows).

    Raised before any mutation for invalid task/reward snapshots; the
    caller's transaction rolls back and the task stays open — never a
    partial refund.
    """


# ── Read side ─────────────────────────────────────────────────────────


def _paid_units(connection: sqlite3.Connection, task_id: int) -> int:
    """Σ worker credits already produced for *task_id*.

    Exact match through ``json_extract(metadata, '$.task_id')`` — the
    reference string's cycle token (``submission:7`` / ``cycle:2``)
    contains colons and digits, so any GLOB/LIKE on ``reference_id``
    could attribute another task's credit to this one.
    """
    row = connection.execute(
        "SELECT COALESCE(SUM(amount_units), 0) AS s FROM ledger "
        "WHERE entry_type = 'credit' AND reference_type = 'task' "
        "AND reference_id LIKE 'task_reward:%' "
        "AND json_extract(metadata, '$.task_id') = ?",
        (task_id,),
    ).fetchone()
    return int(row["s"])


def _obligation_units(
    connection: sqlite3.Connection, task_id: int, task: dict
) -> int:
    """Money owed to proofs still awaiting the reviewer's decision."""
    row = connection.execute(
        "SELECT COUNT(*) AS c FROM task_submissions "
        "WHERE task_id = ? AND approval_status = ?",
        (task_id, db.SUBMISSION_APPROVAL_PENDING),
    ).fetchone()
    pending = int(row["c"])
    if pending == 0:
        return 0
    reward_units = TaskRewardService.reward_units(task)
    return pending * reward_units


def _refunded_units(connection: sqlite3.Connection, task_id: int) -> int:
    """Σ close refunds already paid out for *task_id*."""
    row = connection.execute(
        "SELECT COALESCE(SUM(amount_units), 0) AS s FROM ledger "
        "WHERE entry_type = 'credit' AND reference_type = 'task' "
        "AND reference_id GLOB ?",
        (f"{REFUND_REFERENCE_PREFIX}:{task_id}:*",),
    ).fetchone()
    return int(row["s"])


def _reserved_units(
    connection: sqlite3.Connection, task_id: int, task: dict
) -> int:
    """Budget still claimed by unfinished business of this task.

    Two kinds, never double-counted with ``_obligation_units``:

    * a ``started`` cycle with NO proof of its own (its deadline not
      yet passed) — the timeout/close releases it and the money
      becomes refundable (the release-raises-refundable contract);
    * a ``started`` cycle whose CURRENT proof is mid-verification
      (``status='submitted'``, approval NULL — an auto task between
      claim and verdict, or a deadline that lapsed during that
      window): its outcome is unknown, so its reward stays withheld.
      If it passes, the completion credits it from this very reserve;
      if it fails, a future settle of a closed task returns the
      remainder (documented residual risk).

    Pending-review claims are obligations, not reservations — counted
    there exactly once.  Read-only accounting; ``settle_task_close``
    re-reads it after releasing, so released cycles never subtract.
    """
    row = connection.execute(
        "SELECT COUNT(DISTINCT user_id) AS c FROM user_tasks "
        "WHERE task_id = ? AND status = ? "
        "AND ("
        "    NOT EXISTS ("
        "        SELECT 1 FROM task_submissions s "
        "        WHERE s.user_id = user_tasks.user_id "
        "        AND s.task_id = user_tasks.task_id "
        "        AND julianday(s.created_at) >= julianday(user_tasks.started_at)"
        "    )"
        "    OR ("
        "        (reserved_until IS NULL "
        "        OR julianday(reserved_until) IS NULL "
        "        OR julianday(reserved_until) > julianday(?)) "
        "        AND EXISTS ("
        "            SELECT 1 FROM task_submissions s "
        "            WHERE s.user_id = user_tasks.user_id "
        "            AND s.task_id = user_tasks.task_id "
        "            AND julianday(s.created_at) >= julianday(user_tasks.started_at) "
        "            AND s.approval_status IS NULL "
        "            AND s.status = 'submitted'"
        "        )"
        "    )"
        ")",
        (
            task_id,
            db.USER_TASK_STATUS_STARTED,
            _utcnow_text(),
        ),
    ).fetchone()
    active = int(row["c"])
    if active == 0:
        return 0
    return active * TaskRewardService.reward_units(task)


def task_budget(
    task_id: int, *, connection: sqlite3.Connection | None = None
) -> dict:
    """Read-only budget picture for *task_id* (integer units only).

    Keys: ``pool_units``, ``paid_units``, ``obligation_units``,
    ``reserved_units``, ``refunded_units``, ``refundable_units``.
    ``refundable_units`` is what a close would pay right now —
    ``pool − paid − obligations − refunded − reserved``; releasing a
    reservation raises it (the freed claim re-enters the refundable
    budget), an in-flight or pending proof lowers it.
    """
    if connection is None:
        with db.get_connection() as conn:
            return task_budget(task_id, connection=conn)

    task = db.get_task(task_id)
    if task is None:
        raise TaskSettlementError(f"task {task_id} does not exist")

    funding = get_funding(task_id, connection=connection)
    pool = int(funding["reward_units"]) if funding else 0

    paid = _paid_units(connection, task_id)
    obligations = _obligation_units(connection, task_id, task)
    refunded = _refunded_units(connection, task_id)
    reserved = _reserved_units(connection, task_id, task)

    refundable = pool - paid - obligations - refunded - reserved
    if refundable < 0:
        refundable = 0

    return {
        "pool_units": pool,
        "paid_units": paid,
        "obligation_units": obligations,
        "reserved_units": reserved,
        "refunded_units": refunded,
        "refundable_units": refundable,
    }


# ── Settlement (inside the caller's transaction) ──────────────────────


def settle_task_if_closed(task_id: int, *, reason: str) -> int:
    """Post-decision settlement: free a released obligation on a CLOSED task.

    The close settlement (archive/delete) withholds every obligation
    awaiting a verdict.  When that verdict then lands as FAILED /
    REJECTED, the money is no longer owed to anyone — this hook pays
    it back to the advertiser IMMEDIATELY instead of leaving it
    reserved forever.  Approval consumes the obligation into the
    worker's reward and needs no hook (``paid`` covers it).

    Read-first design: one cheap non-transactional SELECT decides
    whether the task is archived/deleted, so the hot path (an open
    task's verification failure) never opens a write transaction.
    The actual settlement re-checks ``archived_at``/``deleted_at``
    inside its own ``BEGIN IMMEDIATE`` (an unarchive racing between
    the two reads must not collect a refund) and recomputes the
    formula — calling this twice, or racing the close settlement
    itself, can never pay twice.

    Returns the units refunded (0 when the task is open, still fully
    allocated, or already settled to zero).
    """
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT archived_at, deleted_at FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    if row is None:
        return 0
    if row["archived_at"] is None and row["deleted_at"] is None:
        return 0  # open task — hot path exits before any transaction
    with db.transaction() as conn:
        recheck = conn.execute(
            "SELECT archived_at, deleted_at FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if recheck is None or (
            recheck["archived_at"] is None
            and recheck["deleted_at"] is None
        ):
            return 0  # unarchived while we were starting — stay open
        return settle_task_close(task_id, reason=reason, connection=conn)


def settle_task_close(
    task_id: int, *, reason: str, connection: sqlite3.Connection
) -> int:
    """Pay the advertiser every unclaimed unit — atomically, at most once.

    MUST run inside the caller's open ``db.transaction()`` (BEGIN
    IMMEDIATE serializes concurrent settles).  Steps: recompute the
    refundable remainder, credit the FUNDING advertiser's wallet and
    record the matching ledger credit on the SAME connection.  Returns
    the units refunded (0 = nothing due — a no-op, which is what makes
    archive-then-delete and repeated retries safe).

    The caller is expected to have released unfinished reservations
    first (``task_capacity.release_task_reservations``), so their
    claims no longer subtract from the pool.  ``reserved`` is
    re-read anyway: if anything still claims (a live-proof cycle the
    release deliberately skipped, or a cycle recreated in a race),
    its reward stays withheld — a settle never refunds claimed money.
    """
    if not getattr(connection, "in_transaction", False):
        raise TaskSettlementError(
            "settle_task_close must run inside the caller's db.transaction()"
        )

    funding = get_funding(task_id, connection=connection)
    if funding is None:
        # Unfunded task: nothing was ever collected, nothing to return.
        return 0

    task = db.get_task(task_id)
    if task is None:
        raise TaskSettlementError(f"task {task_id} does not exist")

    paid = _paid_units(connection, task_id)
    obligations = _obligation_units(connection, task_id, task)
    refunded_before = _refunded_units(connection, task_id)
    reserved = _reserved_units(connection, task_id, task)
    pool = int(funding["reward_units"])

    refundable = pool - paid - obligations - refunded_before - reserved
    if refundable <= 0:
        logger.info(
            "Task close settlement: nothing refundable "
            "(task=%d pool=%d paid=%d obligations=%d refunded=%d "
            "reserved=%d)",
            task_id, pool, paid, obligations, refunded_before, reserved,
        )
        return 0

    advertiser_id = int(funding["advertiser_id"])

    # Unique-per-settlement identity: the count of existing refunds
    # for this task.  Combined with the recomputed formula this is
    # double-entry-safe: a replay computes 0 and writes nothing.
    row = connection.execute(
        "SELECT COUNT(*) AS c FROM ledger "
        "WHERE entry_type = 'credit' AND reference_type = 'task' "
        "AND reference_id GLOB ?",
        (f"{REFUND_REFERENCE_PREFIX}:{task_id}:*",),
    ).fetchone()
    sequence = int(row["c"]) + 1
    reference_id = f"{REFUND_REFERENCE_PREFIX}:{task_id}:{sequence}"
    idempotency_key = f"task_funding:{task_id}:refund:{sequence}"

    metadata = {
        "advertiser_id": advertiser_id,
        "obligation_units": obligations,
        "paid_units": paid,
        "pool_units": pool,
        "reason": reason,
        "refunded_before_units": refunded_before,
        "refund_units": refundable,
        "reserved_units": reserved,
        "task_id": task_id,
    }

    wallet.ensure_wallet(advertiser_id, connection=connection)
    wallet.credit_units(advertiser_id, refundable, connection=connection)
    ledger = LedgerService(connection=connection)
    entry = ledger.record_credit(
        advertiser_id,
        amount_units=refundable,
        reference_type="task",
        reference_id=reference_id,
        idempotency_key=idempotency_key,
        metadata=metadata,
    )
    logger.info(
        "Task close refund: task=%d advertiser=%d units=%d "
        "reason=%s ledger_id=%s key=%s",
        task_id, advertiser_id, refundable, reason, entry.id,
        idempotency_key,
    )
    return refundable
