"""Task approval versions — WHAT was approved, and when.

Every admin approval of a task is a numbered version (1, 2, 3 …) with
an exact snapshot of the approved content, stored in
``task_approvals``.  Publishing (``task_channel_post``) always renders
a version from its snapshot, never from the live ``tasks`` row, so
text that was edited but not approved can never reach a group.

Life of a task::

    first approval ──→ version 1
    edit            ──→ tasks.needs_review_at set: the task is no longer
                        the approved version — it cannot be started or
                        published
    new approval    ──→ version 2, needs_review_at cleared

An approval is what creates a version; an edit alone never does.

Tasks approved before this module existed get their version 1 lazily
from :func:`ensure_baseline`, which also imports their existing
official-channel post so it is never sent a second time.

Boundaries — this module only reads and writes the database, always on
the CALLER's connection (approval and version commit together or not at
all).  It never talks to Telegram and never decides who may approve.
"""

from __future__ import annotations

import json
import logging
import sqlite3

import db
from config import get_legacy_channel
from manual_task import validate_manual_task_data

logger = logging.getLogger(__name__)

# The approved content.  Pause / archive / enable are NOT here: they
# change availability, not what the admin approved.
SNAPSHOT_FIELDS = (
    "title",
    "description",
    "reward",
    "reward_units",
    "max_executions",
    "task_data",
)

# Chat key for a pre-versioning post whose channel is not known.  Never
# a real destination — it only records that version 1 was already
# posted somewhere, so it is not sent again.
UNKNOWN_CHAT = "unknown"

MSG_TASK_GONE = "المهمة المنشورة لم تعد موجودة."
MSG_TASK_CLOSED = "المهمة مؤرشفة أو محذوفة ولا يمكن اعتماد تعديلها."
MSG_NOTHING_TO_APPROVE = "لا يوجد تعديل بانتظار الاعتماد."
MSG_CONTENT_CHANGED = "تغيّر محتوى المهمة بعد عرضه، راجع النسخة الحالية أولًا."
MSG_REQUEST_OPEN = "تعديل المعلن لهذه المهمة قيد المراجعة، عالجه من طلبات المهام أولًا."


class TaskVersionError(ValueError):
    """A revision cannot be applied (Arabic, admin-displayable)."""


# ── Reads ─────────────────────────────────────────────────────────────


def _task_row(conn: sqlite3.Connection, task_id: int):
    return conn.execute(
        f"SELECT id, {', '.join(SNAPSHOT_FIELDS)}, archived_at, "
        "deleted_at, needs_review_at FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()


def _content(row) -> dict:
    return {field: row[field] for field in SNAPSHOT_FIELDS}


def current_version(conn: sqlite3.Connection, task_id: int) -> int:
    """The latest approved version, 0 when none was recorded."""
    row = conn.execute(
        "SELECT MAX(approval_version) AS v FROM task_approvals "
        "WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    return int(row["v"] or 0)


def snapshot(
    conn: sqlite3.Connection, task_id: int, version: int
) -> dict | None:
    """The exact content approved as *version*, or None."""
    row = conn.execute(
        "SELECT snapshot_json FROM task_approvals "
        "WHERE task_id = ? AND approval_version = ?",
        (task_id, version),
    ).fetchone()
    return json.loads(row["snapshot_json"]) if row is not None else None


def approved_content(task_id: int) -> dict | None:
    """Content of the latest approved version (its own connection)."""
    with db.get_connection() as conn:
        return snapshot(conn, task_id, current_version(conn, task_id))


def live_content(task_id: int) -> dict | None:
    """The content currently on the task row, approved or not."""
    with db.get_connection() as conn:
        row = _task_row(conn, task_id)
    return _content(row) if row is not None else None


def open_request_id(conn: sqlite3.Connection, task_id: int) -> int | None:
    """The advertiser request currently revising this task, if any."""
    row = conn.execute(
        "SELECT request_id FROM user_task_requests "
        "WHERE published_task_id = ? "
        "AND status IN ('pending', 'changes_requested')",
        (task_id,),
    ).fetchone()
    return int(row["request_id"]) if row is not None else None


def find_open_request(task_id: int) -> int | None:
    """:func:`open_request_id` on its own connection."""
    with db.get_connection() as conn:
        return open_request_id(conn, task_id)


# ── Approvals ─────────────────────────────────────────────────────────


def record_approval(
    conn: sqlite3.Connection, task_id: int, approved_by: int | None
) -> int:
    """Approve the task's CURRENT content as the next version.

    Runs inside the approval transaction.  The caller has already
    decided that this approval is legitimate and is not a replay.
    """
    row = _task_row(conn, task_id)
    if row is None:
        raise TaskVersionError(MSG_TASK_GONE)
    version = current_version(conn, task_id) + 1
    conn.execute(
        "INSERT INTO task_approvals "
        "(task_id, approval_version, approved_by, snapshot_json) "
        "VALUES (?, ?, ?, ?)",
        (
            task_id,
            version,
            approved_by,
            json.dumps(_content(row), ensure_ascii=False),
        ),
    )
    conn.execute(
        "UPDATE tasks SET needs_review_at = NULL WHERE id = ?", (task_id,)
    )
    logger.info(
        "Task %d approved as version %d by %s", task_id, version, approved_by
    )
    return version


def ensure_baseline(conn: sqlite3.Connection, task_id: int) -> int:
    """Return the current version, recording version 1 if none exists.

    Covers tasks approved before versioning: every task in ``tasks`` was
    admin-approved at creation, so its present content IS version 1.
    Must run BEFORE an edit, while that content is still the approved
    one.  Returns 0 when the task does not exist.
    """
    version = current_version(conn, task_id)
    if version:
        return version
    row = _task_row(conn, task_id)
    if row is None:
        return 0
    conn.execute(
        "INSERT INTO task_approvals "
        "(task_id, approval_version, approved_by, approved_at, "
        " snapshot_json) "
        "SELECT t.id, 1, r.decided_by, "
        "       COALESCE(r.decided_at, t.created_at, CURRENT_TIMESTAMP), ? "
        "FROM tasks t LEFT JOIN user_task_requests r "
        "     ON r.published_task_id = t.id "
        "WHERE t.id = ? LIMIT 1",
        (json.dumps(_content(row), ensure_ascii=False), task_id),
    )
    # A post made before versioning keeps its claim, so version 1 is
    # never sent again.  Its table has no destination: "published" is
    # recorded only when the operator confirmed the channel AND the
    # message id is known.  The currently configured channel is never
    # assumed — the message id may belong to another post there.
    legacy_channel = get_legacy_channel()
    conn.execute(
        "INSERT INTO task_publications "
        "(task_id, approval_version, chat_id, state, message_id, display, "
        " attempts, created_at, updated_at, published_at) "
        "SELECT task_id, 1, :chat, "
        "       CASE WHEN delivered THEN 'published' ELSE 'uncertain' END, "
        "       message_id, "
        "       CASE WHEN delivered THEN state END, "
        "       1, claimed_at, updated_at, "
        "       CASE WHEN delivered THEN claimed_at END "
        "FROM (SELECT *, message_id IS NOT NULL AND :known AS delivered "
        "      FROM task_channel_posts WHERE task_id = :task_id)",
        {
            "chat": legacy_channel or UNKNOWN_CHAT,
            "known": bool(legacy_channel),
            "task_id": task_id,
        },
    )
    return 1


def require_approvable(
    conn: sqlite3.Connection, task_id: int, expected: dict
) -> None:
    """Refuse an approval that is a replay, closed or was not reviewed.

    *expected* is the content the admin saw when asked to confirm.
    """
    row = _task_row(conn, task_id)
    if row is None:
        raise TaskVersionError(MSG_TASK_GONE)
    if row["archived_at"] is not None or row["deleted_at"] is not None:
        raise TaskVersionError(MSG_TASK_CLOSED)
    if open_request_id(conn, task_id) is not None:
        raise TaskVersionError(MSG_REQUEST_OPEN)
    if row["needs_review_at"] is None:
        raise TaskVersionError(MSG_NOTHING_TO_APPROVE)
    if _content(row) != expected:
        raise TaskVersionError(MSG_CONTENT_CHANGED)


def sync_request_payload(conn: sqlite3.Connection, task_id: int) -> None:
    """Copy newly approved content into the advertiser's own request.

    The advertiser's next edit starts from that payload; without this
    it would silently undo a change the admin made and approved.
    """
    row = conn.execute(
        "SELECT r.request_id, r.payload_json, t.title, t.description, "
        "       t.reward_units "
        "FROM user_task_requests r JOIN tasks t "
        "     ON t.id = r.published_task_id "
        "WHERE r.published_task_id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return
    payload = json.loads(row["payload_json"])
    payload.update(
        title=row["title"],
        description=row["description"],
        reward_units=row["reward_units"],
    )
    conn.execute(
        "UPDATE user_task_requests SET payload_json = ? "
        "WHERE request_id = ?",
        (json.dumps(payload, ensure_ascii=False), row["request_id"]),
    )


# ── Edits ─────────────────────────────────────────────────────────────


def require_editable(conn: sqlite3.Connection, task_id: int) -> None:
    """Before a direct edit of the task row: pin the approved version,
    and refuse while the advertiser's own revision is open (approving
    that one would silently overwrite this edit)."""
    if open_request_id(conn, task_id) is not None:
        raise TaskVersionError(MSG_REQUEST_OPEN)
    ensure_baseline(conn, task_id)


def request_review(conn: sqlite3.Connection, task_id: int) -> None:
    """Withdraw the task from its approved version until re-approval."""
    ensure_baseline(conn, task_id)
    conn.execute(
        "UPDATE tasks SET needs_review_at = CURRENT_TIMESTAMP "
        "WHERE id = ? AND needs_review_at IS NULL",
        (task_id,),
    )


def refresh_review_state(conn: sqlite3.Connection, task_id: int) -> bool:
    """Compare the row with its approved version after an edit.

    Different content → the task needs a new approval (returns True).
    Identical content — a no-op save, or an edit that was undone — is
    still the approved version.
    """
    row = _task_row(conn, task_id)
    if row is None:
        return False
    approved = snapshot(conn, task_id, current_version(conn, task_id))
    if _content(row) != approved:
        request_review(conn, task_id)
        return True
    conn.execute(
        "UPDATE tasks SET needs_review_at = NULL WHERE id = ?", (task_id,)
    )
    return False


def edit_task(task_id: int, **fields: str) -> bool:
    """Admin edit of a live task's text, in one transaction.

    New content is no longer the approved version, so the task is
    withdrawn until it is approved again.  False when the task is gone.
    """
    with db.transaction() as conn:
        require_editable(conn, task_id)
        updated = db.update_task(task_id, conn=conn, **fields)
        refresh_review_state(conn, task_id)
    return updated


def apply_request_revision(
    conn: sqlite3.Connection, task_id: int, payload: dict
) -> None:
    """Write an approved advertiser revision onto the EXISTING task.

    Until this runs the revision lives only in the request, so the
    task row still holds the previously approved content.  Only title,
    description and target change.  The reward and the execution plan
    were funded at the first approval and stay as they are, and so does
    the task's proof reviewer.
    """
    row = _task_row(conn, task_id)
    if row is None:
        raise TaskVersionError(MSG_TASK_GONE)
    if row["archived_at"] is not None or row["deleted_at"] is not None:
        raise TaskVersionError(MSG_TASK_CLOSED)
    data = json.loads(row["task_data"])
    target_ref = payload.get("target_ref") or ""
    if target_ref:
        data["target"] = {"ref": target_ref}
    else:
        data.pop("target", None)
    validate_manual_task_data(data)
    conn.execute(
        "UPDATE tasks SET title = ?, description = ?, task_data = ? "
        "WHERE id = ?",
        (
            payload["title"],
            payload["description"],
            json.dumps(data, ensure_ascii=False),
            task_id,
        ),
    )


def discard_request_revision(
    conn: sqlite3.Connection, task_id: int, payload: dict
) -> dict:
    """Drop an advertiser revision: the approved version is in force
    again.  Returns the request payload with the approved content."""
    refresh_review_state(conn, task_id)
    approved = snapshot(conn, task_id, current_version(conn, task_id))
    target = json.loads(approved["task_data"]).get("target") or {}
    return {
        **payload,
        "title": approved["title"],
        "description": approved["description"],
        "target_ref": target.get("ref") or "",
    }


# ── Log ───────────────────────────────────────────────────────────────


def history(task_id: int) -> list[dict]:
    """Versions newest first, each with its result in every chat."""
    with db.get_connection() as conn:
        approvals = conn.execute(
            "SELECT approval_version, approved_by, approved_at "
            "FROM task_approvals WHERE task_id = ? "
            "ORDER BY approval_version DESC",
            (task_id,),
        ).fetchall()
        publications = conn.execute(
            "SELECT p.approval_version, p.chat_id, p.state, p.message_id, "
            "       p.attempts, p.last_error, p.published_at, "
            "       p.updated_at, g.title AS chat_title "
            "FROM task_publications p LEFT JOIN task_publish_groups g "
            "     ON CAST(g.chat_id AS TEXT) = p.chat_id "
            "WHERE p.task_id = ? ORDER BY p.created_at, p.chat_id",
            (task_id,),
        ).fetchall()
    by_version: dict[int, list[dict]] = {}
    for row in publications:
        by_version.setdefault(row["approval_version"], []).append(dict(row))
    return [
        {
            **dict(row),
            "publications": by_version.get(row["approval_version"], []),
        }
        for row in approvals
    ]
