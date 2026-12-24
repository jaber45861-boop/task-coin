"""
User Task Request Store (Mini App «إضافة مهمة»)
================================================

Durable persistence + validation for user-proposed tasks awaiting
admin review.  The ``user_task_requests`` table (created by
``db.init_db``) is the ONLY place a proposal lives until an admin
approves it — pending requests never touch the ``tasks`` table, so
they can never appear in the public task catalog
(``TaskCatalog.list_available_tasks`` reads ``tasks`` exclusively).

State machine (only these transitions exist)::

    user POST/PATCH ──→ pending ──admin approve──→ approved (published)
                            │
                            ├──admin reject──────→ rejected   (terminal)
                            │
                            └──admin return──────→ changes_requested
                                                       │
                                     user PATCH ────────┘ → pending

A PUBLISHED request (``published_task_id`` set) goes round again when
its task is edited: approved ──user PATCH──→ pending, and approving it
creates the task's next approval version (``task_versions``) on the
SAME task.  Rejecting such a revision returns it to approved with the
previously approved content.

Boundaries — this module must NOT:
- create ``tasks`` rows: approval orchestration (claim CAS →
  ``task_creation.create_task_from_spec`` → mark published, all in
  ONE ``db.transaction()``) lives in ``task_request_admin``; here we
  only expose :func:`claim_for_approval` + :func:`mark_published`
  helpers that run on the CALLER's connection (the same pattern as
  ``task_draft_store``)
- decide anything over HTTP: the Mini App API only creates, reads
  and resubmits the caller's OWN requests (identity from verified
  initData); approve/reject/return/edit are Telegram-admin-only
- authorize users (ownership is enforced on every read/write here;
  the caller re-checks ``config.is_admin`` for admin operations)
- trust any client-supplied identity: ``user_id`` always comes from
  the authenticated caller, never from a payload
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass

import db
import task_versions
from task_capacity import (
    validate_max_executions,
    validate_reservation_minutes,
)
from task_creation import (
    parse_reward_units,
    reward_units_to_text,
    whole_usdt_reward,
)
from task_taxonomy import (
    ACTIONS_BY_PROVIDER,
    GENERIC_PROVIDER_SET,
    validate_instructions,
    validate_target_ref,
    validate_title,
)

logger = logging.getLogger(__name__)

# ── Status vocabulary (the ONLY four states) ──────────────────────────

STATUS_PENDING = "pending"                    # قيد المراجعة
STATUS_APPROVED = "approved"                  # منشورة
STATUS_REJECTED = "rejected"                  # مرفوضة
STATUS_CHANGES_REQUESTED = "changes_requested"  # تحتاج إلى تعديل
REQUEST_STATUSES = (
    STATUS_PENDING,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_CHANGES_REQUESTED,
)

# Fields a proposal may carry (client-sent keys are validated against
# exactly this set — status/user_id/history and friends are rejected).
PAYLOAD_FIELDS = ("title", "description", "provider", "action",
                  "target_ref", "reward",
                  # repeat_policy is always sent by the mini app; repeat_hours
                  # only when repeatable (one_time keeps legacy contract).
                  "repeat_policy", "repeat_hours",
                  # MT-TASK-28: optional execution limits, absent = legacy.
                  "max_executions", "reservation_minutes")
# Admin-editable fields exposed by the Telegram review surface.
ADMIN_EDITABLE_FIELDS = ("title", "description", "target_ref", "reward")

# Rejection/return notes stay bounded plain text (no markup needed).
MAX_REASON_LENGTH = 500

_COLUMNS = (
    "request_id, user_id, status, payload_json, history_json, "
    "decision_reason, decided_by, decided_at, published_task_id, "
    "created_at, updated_at"
)


class TaskRequestError(ValueError):
    """The request cannot be created/transitioned.

    Message is user/admin-displayable Arabic; never carries internals.
    """


@dataclass(frozen=True)
class TaskRequest:
    """Immutable snapshot of one user task request."""

    request_id: int
    user_id: int
    status: str
    payload: dict
    history: list
    decision_reason: str | None
    decided_by: int | None
    decided_at: str | None
    published_task_id: int | None
    created_at: str
    updated_at: str

    @property
    def reward_units(self) -> int:
        return int(self.payload.get("reward_units") or 0)

    @property
    def reward(self) -> int:
        """Whole-USDT compatibility/display value (int math only)."""
        return whole_usdt_reward(self.reward_units)

    @property
    def is_revision(self) -> bool:
        """An open request about a task that is already published."""
        return (
            self.published_task_id is not None
            and self.status != STATUS_APPROVED
        )

    @property
    def submission_count(self) -> int:
        """How many times this request was sent to review (≥ 1)."""
        return max(1, sum(
            1 for event in self.history
            if isinstance(event, dict) and event.get("event") == "submitted"
        ))

    @property
    def review_token(self) -> str:
        """Fingerprint of the content a reviewer is shown.

        Any edit (by an admin or the owner) and any new submission
        gives another token, so an approve button carrying it is good
        only for the exact content of its own card.
        """
        shown = json.dumps(
            [self.submission_count, self.payload], sort_keys=True
        )
        return hashlib.sha256(shown.encode("ascii")).hexdigest()[:16]

    @property
    def repeat_policy(self):
        return self.payload.get("repeat_policy") or db.REPEAT_POLICY_ONE_TIME

    @property
    def repeat_hours(self):
        return self.payload.get("repeat_hours")

    @property
    def max_executions(self):
        return self.payload.get("max_executions")

    @property
    def reservation_minutes(self):
        return self.payload.get("reservation_minutes")


def _row_to_request(row: sqlite3.Row | None) -> TaskRequest | None:
    """Convert a row; a corrupt payload/history fails safe (missing)."""
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except (ValueError, TypeError):
        logger.warning(
            "Corrupt task request payload: request_id=%s",
            row["request_id"],
        )
        return None
    if not isinstance(payload, dict):
        logger.warning(
            "Non-object task request payload: request_id=%s",
            row["request_id"],
        )
        return None
    try:
        history = json.loads(row["history_json"] or "[]")
    except (ValueError, TypeError):
        history = []
    if not isinstance(history, list):
        history = []
    return TaskRequest(
        request_id=row["request_id"],
        user_id=row["user_id"],
        status=row["status"],
        payload=payload,
        history=history,
        decision_reason=row["decision_reason"],
        decided_by=row["decided_by"],
        decided_at=row["decided_at"],
        published_task_id=row["published_task_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ── Payload validation (server-side, shared by user + admin paths) ────


def validate_payload(raw: object) -> dict:
    """Validate an untrusted proposal → the stored payload shape.

    Every field is validated HERE with the same validators the
    creation path uses (``task_taxonomy`` bounds, provider/action
    whitelists, the canonical exact reward parser), so an approved
    payload can always become a valid ``TaskSpec``.

    Returns the canonical stored payload::

        {title, description, provider, action, target_ref, reward_units}

    Raises:
        TaskRequestError: wrong type, missing/unknown/invalid field
        (Arabic, displayable — never internals).
    """
    if not isinstance(raw, dict):
        raise TaskRequestError("بيانات الطلب غير صالحة.")
    unknown = set(raw) - set(PAYLOAD_FIELDS)
    if unknown:
        # Never accept status/user_id/history — identity and state
        # are server-owned, not client-supplied.
        raise TaskRequestError(
            "حقول غير مسموحة في طلب المهمة: "
            + ", ".join(sorted(str(k) for k in unknown))
        )
    # target_ref, repeat_policy and repeat_hours are optional:
    #   * target_ref may be empty/absent
    #   * repeat_policy defaults to one_time when absent
    #   * repeat_hours is only sent for repeatable tasks; one_time omits it
    # MT-TASK-28: max_executions / reservation_minutes are optional too;
    # absent means "not configured" (legacy behaviour), never a default.
    _optional = ("target_ref", "repeat_policy", "repeat_hours",
                 "max_executions", "reservation_minutes")
    absent = [
        f for f in PAYLOAD_FIELDS
        if f not in _optional and f not in raw
    ]
    if absent:
        raise TaskRequestError(
            "حقول ناقصة في طلب المهمة: " + ", ".join(absent)
        )

    try:
        title = validate_title(raw.get("title"))
        description = validate_instructions(raw.get("description"))
    except ValueError as exc:
        raise TaskRequestError(str(exc).lstrip("❌ ")) from exc

    provider = raw.get("provider")
    if not isinstance(provider, str) or provider not in GENERIC_PROVIDER_SET:
        raise TaskRequestError("نوع المنصة غير مدعوم.")
    action = raw.get("action")
    allowed_actions = ACTIONS_BY_PROVIDER.get(provider, ())
    if not isinstance(action, str) or action not in allowed_actions:
        raise TaskRequestError(
            "الإجراء غير مدعوم لهذه المنصة."
        )

    target_ref = raw.get("target_ref", "")
    if target_ref is None:
        target_ref = ""
    try:
        target_ref = validate_target_ref(target_ref) if str(target_ref).strip() else ""
    except ValueError as exc:
        raise TaskRequestError(str(exc).lstrip("❌ ")) from exc

    try:
        reward_units = parse_reward_units(raw.get("reward"), field="المكافأة")
    except ValueError as exc:
        raise TaskRequestError(str(exc).lstrip("❌ ")) from exc

    # MT-TASK-28: validate repeat policy / hours using the existing
    # server-side validator, then enforce the mini app's allowed
    # intervals [1, 3, 6, 12, 24].  one_time keeps the existing
    # contract: no hours, and no repetition value is forced on it.
    try:
        repeat_policy, repeat_hours = db.validate_repeat_policy(
            raw.get("repeat_policy"), raw.get("repeat_hours")
        )
    except ValueError as exc:
        raise TaskRequestError(str(exc)) from exc

    SUPPORTED_INTERVALS = (1, 3, 6, 12, 24)
    if repeat_policy == db.REPEAT_POLICY_REPEATABLE and repeat_hours not in SUPPORTED_INTERVALS:
        raise TaskRequestError("اختر فاصل تكرار صالحًا.")

    # MT-TASK-28: optional execution limits.  Absent/empty stays None
    # (legacy behaviour); otherwise the same strict validators the task
    # creation path uses decide type and bounds — no lenient coercion.
    try:
        max_executions = validate_max_executions(raw.get("max_executions"))
        reservation_minutes = validate_reservation_minutes(
            raw.get("reservation_minutes"))
    except ValueError as exc:
        raise TaskRequestError(str(exc)) from exc

    return {
        "title": title,
        "description": description,
        "provider": provider,
        "action": action,
        "target_ref": target_ref,
        "reward_units": reward_units,
        "repeat_policy": repeat_policy,
        "repeat_hours": repeat_hours,
        "max_executions": max_executions,
        "reservation_minutes": reservation_minutes,
    }


def _to_input_shape(payload: dict) -> dict:
    """Stored payload → the client input shape ``validate_payload``
    accepts (``reward_units`` int → exact decimal text), so a field
    edit revalidates through the ONE canonical parser."""
    out = {
        key: payload.get(key)
        for key in ("title", "description", "provider", "action",
                    "target_ref")
    }
    try:
        units = int(payload.get("reward_units") or 0)
    except (TypeError, ValueError):
        units = 0
    out["reward"] = reward_units_to_text(units)
    return out


def validate_field(field: str, value: object, current: dict) -> dict:
    """Validate ONE admin-edited field against the current payload.

    Returns the full updated payload.  Unknown fields raise — the
    admin UI only ever offers :data:`ADMIN_EDITABLE_FIELDS`.
    """
    if field not in ADMIN_EDITABLE_FIELDS:
        raise TaskRequestError("حقل التعديل غير مدعوم.")
    raw = _to_input_shape(current)
    raw[field] = value
    return validate_payload(raw)


# ── Audit history (append-only JSON array) ────────────────────────────


def _event(event: str, actor: int | None = None, **extra) -> dict:
    item = {"event": event}
    if actor is not None:
        item["actor"] = actor
    item.update(extra)
    return item


# ── Reads ─────────────────────────────────────────────────────────────


def get_request(request_id: object) -> TaskRequest | None:
    """Fetch one request by id (ownership is checked by the caller)."""
    if isinstance(request_id, bool) or not isinstance(request_id, int):
        return None
    with db.get_connection() as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    return _row_to_request(row)


def list_for_user(user_id: int) -> list[TaskRequest]:
    """The caller's own requests, newest first."""
    with db.get_connection() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE user_id = ? ORDER BY request_id DESC",
            (user_id,),
        ).fetchall()
    return [r for r in (_row_to_request(row) for row in rows) if r]


def list_pending(limit: int = 20, offset: int = 0) -> list[TaskRequest]:
    """Admin queue: pending requests, oldest first (deterministic)."""
    limit = max(1, min(int(limit), 50))
    offset = max(0, int(offset))
    with db.get_connection() as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE status = ? ORDER BY request_id ASC LIMIT ? OFFSET ?",
            (STATUS_PENDING, limit, offset),
        ).fetchall()
    return [r for r in (_row_to_request(row) for row in rows) if r]


def count_pending() -> int:
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM user_task_requests "
            "WHERE status = ?",
            (STATUS_PENDING,),
        ).fetchone()
    return int(row["n"])


# ── User transitions (create / edit + resubmit) ───────────────────────


def create_request(user_id: int, raw: object) -> TaskRequest:
    """Validate + insert a fresh ``pending`` request for ``user_id``."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise TaskRequestError("مستخدم غير صالح.")
    payload = validate_payload(raw)
    with db.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO user_task_requests "
            "(user_id, status, payload_json, history_json) "
            "VALUES (?, ?, ?, ?)",
            (
                user_id,
                STATUS_PENDING,
                json.dumps(payload, ensure_ascii=False),
                json.dumps(
                    [_event("submitted")], ensure_ascii=False
                ),
            ),
        )
        request_id = cursor.lastrowid
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    logger.info(
        "Task request created: request_id=%s user=%s",
        request_id, user_id,
    )
    return _row_to_request(row)


# What an advertiser may change on a task that is already published.
# The reward and the execution plan were funded at the first approval;
# those keys always keep their stored value.
REVISABLE_FIELDS = ("title", "description", "target_ref")

MSG_NOT_EDITABLE = "لا يمكن تعديل هذا الطلب في وضعه الحالي."
MSG_REVISION_BLOCKED = "المهمة مؤرشفة أو قيد مراجعة الإدارة ولا يمكن تعديلها الآن."
MSG_NO_CHANGES = "لم تغيّر شيئًا في المهمة المنشورة."


def _require_revisable(conn: sqlite3.Connection, task_id: int) -> None:
    """A published task accepts a revision only while it IS its
    approved version — not archived, and not already under review."""
    task = conn.execute(
        "SELECT archived_at, deleted_at, needs_review_at FROM tasks "
        "WHERE id = ?",
        (task_id,),
    ).fetchone()
    if task is None or any(task):
        raise TaskRequestError(MSG_REVISION_BLOCKED)


def resubmit_request(
    request_id: object, user_id: object, raw: object
) -> TaskRequest:
    """Owner edit + resubmit → ``pending``.

    From ``changes_requested`` (the admin returned it), or from
    ``approved``: editing a published task sends it back to review and
    withdraws the task until the admin approves the new version.  On a
    published task only :data:`REVISABLE_FIELDS` change.

    Identity is the ownership column — a foreign or missing id is
    indistinguishable from "not found" for the caller.  Validation
    runs BEFORE the write, so an invalid edit changes nothing.
    """
    if isinstance(request_id, bool) or not isinstance(request_id, int):
        raise TaskRequestError("الطلب غير موجود.")
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        raise TaskRequestError("الطلب غير موجود.")
    payload = validate_payload(raw)
    with db.transaction() as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        current = _row_to_request(row)
        if current is None or current.user_id != user_id:
            raise TaskRequestError("الطلب غير موجود.")
        task_id = current.published_task_id
        if current.status != STATUS_CHANGES_REQUESTED and not (
            current.status == STATUS_APPROVED and task_id is not None
        ):
            raise TaskRequestError(MSG_NOT_EDITABLE)
        if task_id is not None:
            payload = {
                **current.payload,
                **{field: payload[field] for field in REVISABLE_FIELDS},
            }
            if current.status == STATUS_APPROVED:
                if payload == current.payload:
                    raise TaskRequestError(MSG_NO_CHANGES)
                _require_revisable(conn, task_id)
                task_versions.request_review(conn, task_id)
        history = list(current.history) + [
            _event("resubmitted"),
            _event("submitted"),
        ]
        cursor = conn.execute(
            "UPDATE user_task_requests "
            "SET status = ?, payload_json = ?, history_json = ?, "
            "    decision_reason = NULL, decided_by = NULL, "
            "    decided_at = NULL, updated_at = CURRENT_TIMESTAMP "
            "WHERE request_id = ? AND user_id = ? AND status = ?",
            (
                STATUS_PENDING,
                json.dumps(payload, ensure_ascii=False),
                json.dumps(history, ensure_ascii=False),
                request_id,
                user_id,
                current.status,
            ),
        )
        if cursor.rowcount != 1:
            raise TaskRequestError("الطلب غير موجود.")
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    logger.info(
        "Task request resubmitted: request_id=%s user=%s",
        request_id, user_id,
    )
    return _row_to_request(row)


# ── Admin transitions (edit / return / reject) ────────────────────────


def _read(conn, request_id: int) -> TaskRequest | None:
    return _row_to_request(conn.execute(
        f"SELECT {_COLUMNS} FROM user_task_requests "
        "WHERE request_id = ?",
        (request_id,),
    ).fetchone())


def _require_pending(
    conn, request_id: int
) -> TaskRequest:
    request = _read(conn, request_id)
    if request is None:
        raise TaskRequestError("الطلب غير موجود.")
    if request.status != STATUS_PENDING:
        raise TaskRequestError("تم اتخاذ قرار على هذا الطلب مسبقاً.")
    return request


def admin_edit_field(
    request_id: object, admin_id: object, field: str, value: object
) -> TaskRequest:
    """Admin edits ONE field of a still-pending request.

    The edited payload replaces the request's payload (the detail
    view shows the edited version), and the PREVIOUS payload is
    appended to ``history_json`` for auditability.
    """
    if isinstance(request_id, bool) or not isinstance(request_id, int):
        raise TaskRequestError("الطلب غير موجود.")
    if isinstance(admin_id, bool) or not isinstance(admin_id, int):
        raise TaskRequestError("لا تملك صلاحية هذا الإجراء.")
    with db.transaction() as conn:
        request = _require_pending(conn, request_id)
        if request.is_revision and field not in REVISABLE_FIELDS:
            raise TaskRequestError(
                "المكافأة مموّلة منذ الاعتماد الأول ولا تتغير بتعديل المهمة."
            )
        payload = validate_field(field, value, request.payload)
        if request.is_revision:
            # Only the edited field changes; the plan was funded at the
            # first approval and keeps its stored values.
            payload = {**request.payload, field: payload[field]}
        history = list(request.history) + [
            _event(
                "admin_edit",
                actor=admin_id,
                field=field,
                previous_payload=dict(request.payload),
            )
        ]
        conn.execute(
            "UPDATE user_task_requests "
            "SET payload_json = ?, history_json = ?, "
            "    updated_at = CURRENT_TIMESTAMP "
            "WHERE request_id = ? AND status = ?",
            (
                json.dumps(payload, ensure_ascii=False),
                json.dumps(history, ensure_ascii=False),
                request_id,
                STATUS_PENDING,
            ),
        )
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    logger.info(
        "Task request edited by admin: request_id=%s admin=%s field=%s",
        request_id, admin_id, field,
    )
    return _row_to_request(row)


def admin_return_request(
    request_id: object, admin_id: object, note: object
) -> TaskRequest:
    """Admin returns a pending request to the user for editing."""
    if isinstance(request_id, bool) or not isinstance(request_id, int):
        raise TaskRequestError("الطلب غير موجود.")
    if isinstance(admin_id, bool) or not isinstance(admin_id, int):
        raise TaskRequestError("لا تملك صلاحية هذا الإجراء.")
    reason = _clean_reason(note)
    with db.transaction() as conn:
        request = _require_pending(conn, request_id)
        history = list(request.history) + [
            _event("returned", actor=admin_id, reason=reason)
        ]
        conn.execute(
            "UPDATE user_task_requests "
            "SET status = ?, decision_reason = ?, decided_by = ?, "
            "    history_json = ?, decided_at = CURRENT_TIMESTAMP, "
            "    updated_at = CURRENT_TIMESTAMP "
            "WHERE request_id = ? AND status = ?",
            (
                STATUS_CHANGES_REQUESTED,
                reason,
                admin_id,
                json.dumps(history, ensure_ascii=False),
                request_id,
                STATUS_PENDING,
            ),
        )
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    logger.info(
        "Task request returned for changes: request_id=%s admin=%s",
        request_id, admin_id,
    )
    return _row_to_request(row)


def admin_reject_request(
    request_id: object, admin_id: object, reason: object
) -> TaskRequest:
    """Admin rejects a request, with a reason.

    A new proposal must be pending and ends as ``rejected``.  Rejecting
    a revision of a published task (pending, or returned and never
    resubmitted) discards the edit instead: the approved version is in
    force again, with no new version and nothing to publish.
    """
    if isinstance(request_id, bool) or not isinstance(request_id, int):
        raise TaskRequestError("الطلب غير موجود.")
    if isinstance(admin_id, bool) or not isinstance(admin_id, int):
        raise TaskRequestError("لا تملك صلاحية هذا الإجراء.")
    reason = _clean_reason(reason)
    with db.transaction() as conn:
        request = _read(conn, request_id)
        if request is None or not (
            request.is_revision
            and request.status == STATUS_CHANGES_REQUESTED
        ):
            request = _require_pending(conn, request_id)
        status, payload = STATUS_REJECTED, request.payload
        if request.is_revision:
            status = STATUS_APPROVED
            payload = task_versions.discard_request_revision(
                conn, request.published_task_id, payload
            )
        history = list(request.history) + [
            _event("rejected", actor=admin_id, reason=reason)
        ]
        conn.execute(
            "UPDATE user_task_requests "
            "SET status = ?, payload_json = ?, decision_reason = ?, "
            "    decided_by = ?, history_json = ?, "
            "    decided_at = CURRENT_TIMESTAMP, "
            "    updated_at = CURRENT_TIMESTAMP "
            "WHERE request_id = ? AND status = ?",
            (
                status,
                json.dumps(payload, ensure_ascii=False),
                reason,
                admin_id,
                json.dumps(history, ensure_ascii=False),
                request_id,
                request.status,
            ),
        )
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM user_task_requests "
            "WHERE request_id = ?",
            (request_id,),
        ).fetchone()
    logger.info(
        "Task request rejected: request_id=%s admin=%s",
        request_id, admin_id,
    )
    return _row_to_request(row)


def _clean_reason(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    return text[:MAX_REASON_LENGTH]


# ── Approval CAS (caller owns the transaction) ────────────────────────
# These two helpers run on the connection yielded by the caller's
# ``db.transaction()`` so claim + task INSERT + mark land in ONE atomic
# transaction — the exact pattern of ``task_draft_store``
# claim_for_publish / mark_published.  They never begin/commit
# anything themselves.


def claim_for_approval(
    conn: sqlite3.Connection, request_id: int, admin_id: int
) -> TaskRequest | None:
    """CAS: flip ``pending → approved`` for exactly ONE caller.

    Returns the freshly claimed request for the winner; ``None`` when
    the request is missing or no longer pending (a replayed or
    concurrent approve must NOT create a second task).  The claim
    stamps ``decided_by`` immediately — a later failure rolls the
    whole claim back with the task INSERT.
    """
    cursor = conn.execute(
        "UPDATE user_task_requests "
        "SET status = ?, decided_by = ?, decided_at = CURRENT_TIMESTAMP, "
        "    updated_at = CURRENT_TIMESTAMP "
        "WHERE request_id = ? AND status = ?",
        (STATUS_APPROVED, admin_id, request_id, STATUS_PENDING),
    )
    if cursor.rowcount != 1:
        return None
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM user_task_requests "
        "WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    return _row_to_request(row)


def mark_approved(
    conn: sqlite3.Connection,
    request_id: int,
    admin_id: int,
    task_id: int,
    version: int | None = None,
) -> None:
    """Record the decision + published task id (same transaction)."""
    history = None
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM user_task_requests "
        "WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    request = _row_to_request(row)
    if request is not None:
        history = list(request.history) + [
            _event(
                "approved", actor=admin_id, task_id=task_id, version=version
            )
        ]
    conn.execute(
        "UPDATE user_task_requests "
        "SET status = ?, decided_by = ?, decided_at = CURRENT_TIMESTAMP, "
        "    published_task_id = ?, history_json = ?, "
        "    decision_reason = NULL, updated_at = CURRENT_TIMESTAMP "
        "WHERE request_id = ?",
        (
            STATUS_APPROVED,
            admin_id,
            task_id,
            json.dumps(history or [], ensure_ascii=False),
            request_id,
        ),
    )


def read_published_task_id(
    conn: sqlite3.Connection, request_id: int
) -> int | None:
    """The task id an already-approved request published, or None."""
    row = conn.execute(
        "SELECT published_task_id FROM user_task_requests "
        "WHERE request_id = ?",
        (request_id,),
    ).fetchone()
    if row is None:
        return None
    return row["published_task_id"]


def spec_from_request(request: TaskRequest, approver_id: int):
    """Build the canonical ``TaskSpec`` for an approved request.

    Pure: no writes.  The payload was validated on every write path,
    so this only shapes it for the ONE creation service — manual
    verification (the existing MT-TASK-15 contract) with the
    approving admin as the task's approver.
    """
    from task_creation import TaskSpec
    from task_taxonomy import VERIFICATION_MANUAL

    payload = request.payload
    reward_units = request.reward_units
    target_ref = payload.get("target_ref") or ""
    target = {"ref": target_ref} if target_ref else {}
    return TaskSpec(
        title=payload.get("title") or "",
        description=payload.get("description") or "",
        provider=payload.get("provider") or "",
        action=payload.get("action") or "",
        target=target,
        verification=VERIFICATION_MANUAL,
        reward=whole_usdt_reward(reward_units),
        reward_units=reward_units,
        approver_id=approver_id,
        # The advertiser's execution policy travels with the approved
        # payload — without it the published task would silently lose
        # its TOTAL plan (and the funded pool/commission base would
        # collapse to a single execution).
        max_executions=request.max_executions,
        reservation_minutes=request.reservation_minutes,
    )
