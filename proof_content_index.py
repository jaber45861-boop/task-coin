"""Cross-account evidence fingerprint guard (multi-account / Sybil).

Why this module exists
----------------------
Telegram identity itself cannot be forged (``miniapp_auth`` verifies the
signed ``initData``), so the fraud shape that *is* observable
server-side is one person operating several genuine Telegram accounts
and reusing the **same screenshot** as evidence on each of them —
typically to double-claim a manual deposit credit or farm the same
manual task.

Every upload therefore records a SHA-256 of the image BYTES against the
submitting Telegram account:

* first account to submit an image → recorded, upload proceeds;
* the **same** account submitting the same image again → allowed
  (retries, a second deposit request, a re-upload after a rejection —
  punishing the owner would break legitimate flows);
* a **different** account submitting an already-seen image →
  :class:`DuplicateProofContent` (the HTTP layer answers a stable 409).

The check runs inside ``db.transaction()`` (``BEGIN IMMEDIATE``), so two
concurrent uploads of the same bytes cannot both pass: exactly one
writes the row, the other observes it.

Boundaries
----------
- No image bytes are stored here and nothing is ever logged from the
  payload — only the hex digest.
- This module never touches the wallet, the ledger, a task state or a
  deposit status: it is a rejection gate *before* evidence is attached.
- Append-only: a row is never updated or deleted, so the first owner of
  a fingerprint stays known for investigations.
- Hashing a payload is the only computation; ``hashlib`` is the stdlib
  and the digest is the tamper-free identity of the evidence.
"""

from __future__ import annotations

import hashlib
import logging

import db

logger = logging.getLogger(__name__)

#: Allowed evidence kinds — the only values the CHECK constraint accepts.
KIND_DEPOSIT = "deposit"
KIND_TASK = "task"
KINDS = (KIND_DEPOSIT, KIND_TASK)


class ProofContentError(Exception):
    """Base class for fingerprint-guard failures."""

    code = "invalid_proof_content"


class DuplicateProofContent(ProofContentError):
    """The same evidence bytes were already submitted by another account."""

    code = "duplicate_proof_content"


def content_hash(data: bytes) -> str:
    """The lowercase hex SHA-256 of the payload (never the filename)."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ProofContentError("evidence payload must be bytes")
    return hashlib.sha256(bytes(data)).hexdigest()


def claim(
    data: bytes,
    *,
    kind: str,
    user_id: int,
    db_path: str | None = None,
) -> bool:
    """Record ``data`` as evidence of ``kind`` for ``user_id``.

    Returns ``True`` when this call recorded the fingerprint for the
    first time and ``False`` when the same account had already
    submitted the very same bytes (allowed).

    Raises:
        DuplicateProofContent: another account owns this fingerprint.
        ProofContentError: unusable input (bad kind / user id).
    """
    if kind not in KINDS:
        raise ProofContentError(f"unsupported evidence kind: {kind!r}")
    if not isinstance(user_id, int) or user_id <= 0:
        raise ProofContentError("user_id must be a positive integer")

    digest = content_hash(data)
    with db.transaction(db_path) as conn:
        row = conn.execute(
            "SELECT user_id FROM proof_content_index "
            "WHERE content_sha256 = ?",
            (digest,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO proof_content_index "
                "(content_sha256, kind, user_id) VALUES (?, ?, ?)",
                (digest, kind, user_id),
            )
            return True
        owner = row["user_id"]
        if owner == user_id:
            # Same account, same evidence — a legitimate retry.
            return False
        logger.info(
            "Duplicate evidence rejected: kind=%s owner=%s submitter=%s",
            kind,
            owner,
            user_id,
        )
        raise DuplicateProofContent(
            "this evidence was already submitted by another account"
        )


def owner_of(data: bytes, *, db_path: str | None = None) -> int | None:
    """The account that first submitted these exact bytes, or ``None``.

    Read-only helper for support/ops investigations (never used to make
    a business decision on its own).
    """
    digest = content_hash(data)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT user_id FROM proof_content_index "
            "WHERE content_sha256 = ?",
            (digest,),
        ).fetchone()
    return None if row is None else row["user_id"]
