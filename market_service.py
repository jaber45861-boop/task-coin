"""MARKET rewards & airdrop service — an isolated points ledger.

Boundary (hard rules of this system)
------------------------------------
* MARKET lives in its OWN append-only ledger (``market_ledger``) and
  its own tables.  Nothing here reads or writes the USDT/EGP wallet,
  the EGP ``ledger`` table, withdrawals, deposits or Adsun balances.
* Balances are DERIVED from ledger entries only — there is no
  mutable balance column to edit, and no endpoint edits one.  Admin
  corrections are new ledger entries (source ``adjustment``) with a
  mandatory idempotency key and a recorded actor/reason.
* Every credit is idempotent: a UNIQUE ``(source, reference_id)`` plus
  a partial UNIQUE index on ``idempotency_key`` are the authority, so
  a repeated request, callback replay or approved-task re-decision
  can never pay twice.
* Total issuance is capped by the owner-approved allocation
  (``MARKET_ALLOCATION_HARD_CAP`` = 1,000,000,000; the configurable
  setting may only lower it).  The cap is checked INSIDE the same
  ``BEGIN IMMEDIATE`` transaction as the credit.
* Daily rewards use the SERVER's Africa/Cairo calendar.  One claim
  per user per Cairo day (PK ``(user_id, claim_date)``); a fully
  missed day resets the streak to day 1.
* Task bonuses hook into ``CompletionGate``'s transaction AFTER the
  EGP settlement succeeded; a MARKET failure or cap refusal never
  rolls back the original task reward.
* Ad rewards credit ONLY from provider callbacks verified by
  :mod:`market_adapters`, deduplicated by the provider transaction
  id.  A view never implies revenue: liquidity is summed only from
  ``market_ad_revenue`` (admin-recorded, actually collected funds).
* The airdrop is bookkeeping only in this system: balances are
  reported in earned / eligible / locked / claimable states and
  distribution batches can be recorded, but NO claim button, TON
  transfer or price promise exists anywhere.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import db
import platform_settings as settings
from market_adapters import adapter_keys, get_adapter

logger = logging.getLogger(__name__)

CAIRO = ZoneInfo("Africa/Cairo")
HARD_ALLOCATION_CAP = settings.MARKET_ALLOCATION_HARD_CAP
SOURCES = ("daily", "task", "ad", "adjustment")
REWARD_SOURCES = ("daily", "task", "ad")
AIRDROP_STATUSES = (
    "not_started",
    "upcoming",
    "locked",
    "active",
    "distributing",
    "completed",
)
_CLAIMABLE_STATUSES = ("active", "distributing")
VIEW_TTL = timedelta(hours=24)
DEFAULT_DAILY_SCHEDULE = [2, 4, 6, 8, 10, 12, 15]
DAILY_SETTING_KEYS = (
    settings.MARKET_DAILY_DAY_1,
    settings.MARKET_DAILY_DAY_2,
    settings.MARKET_DAILY_DAY_3,
    settings.MARKET_DAILY_DAY_4,
    settings.MARKET_DAILY_DAY_5,
    settings.MARKET_DAILY_DAY_6,
    settings.MARKET_DAILY_DAY_7PLUS,
)
MARKET_SETTING_KEYS = (
    settings.MARKET_ENABLED,
    settings.MARKET_ADS_ENABLED,
    *DAILY_SETTING_KEYS,
    settings.MARKET_TASK_REWARD,
    settings.MARKET_AD_REWARD,
    settings.MARKET_ALLOCATION_CAP,
)
_META_AIRDROP_STATUS = "airdrop_status"
_NETWORK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")


# ── errors ────────────────────────────────────────────────────────────


class MarketError(Exception):
    """Base MARKET error carrying a stable public code."""

    def __init__(self, code: str, http_status: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status


class MarketDisabledError(MarketError):
    def __init__(self, code: str = "market_disabled") -> None:
        super().__init__(code, 503)


class MarketCapReachedError(MarketError):
    def __init__(self) -> None:
        super().__init__("allocation_cap_reached", 409)


class MarketValidationError(MarketError):
    def __init__(self, code: str, http_status: int = 400) -> None:
        super().__init__(code, http_status)


class MarketPermissionError(MarketError):
    def __init__(self) -> None:
        super().__init__("admin_required", 403)


# ── small helpers ─────────────────────────────────────────────────────


def _exact_int(value: object) -> Optional[int]:
    """Exact int (or digit string); bool/float/other → ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        raw = value.strip()
        digits = raw[1:] if raw.startswith("-") else raw
        if digits and digits.isascii() and digits.isdigit() and len(digits) <= 18:
            return int(raw)
    return None


def _require_admin(actor: object) -> int:
    actor_id = _exact_int(actor)
    if actor_id is None or actor_id <= 0:
        raise MarketPermissionError()
    from config import is_admin  # local: config owns the one decision

    if not is_admin(actor_id):
        raise MarketPermissionError()
    return actor_id


def _ensure_user(user_id: int) -> None:
    if db.get_user(user_id) is None:
        db.register_user(
            user_id=user_id, username=None, first_name=None, referred_by=None
        )


def _cairo_now(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(CAIRO)
    if now.tzinfo is None:  # naive input is read as UTC, never local time
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(CAIRO)


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _parse_dt(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _setting(conn, key: str) -> Optional[int]:
    return settings.get_setting(key, conn=conn)


def system_enabled(conn) -> bool:
    return _setting(conn, settings.MARKET_ENABLED) == 1


def ads_enabled(conn) -> bool:
    return _setting(conn, settings.MARKET_ADS_ENABLED) == 1


def allocation_cap(conn) -> int:
    value = _setting(conn, settings.MARKET_ALLOCATION_CAP)
    if value is None or value <= 0:
        return HARD_ALLOCATION_CAP
    return min(value, HARD_ALLOCATION_CAP)


def _daily_schedule(conn) -> list[int]:
    schedule = []
    for key, fallback in zip(DAILY_SETTING_KEYS, DEFAULT_DAILY_SCHEDULE):
        value = _setting(conn, key)
        schedule.append(fallback if value is None else value)
    return schedule


def _schedule_amount(schedule: list[int], streak_day: int) -> int:
    index = min(max(streak_day, 1), 7) - 1
    return schedule[index]


def task_reward_amount(conn) -> int:
    return _setting(conn, settings.MARKET_TASK_REWARD) or 0


def ad_reward_amount(conn) -> int:
    return _setting(conn, settings.MARKET_AD_REWARD) or 0


def _gross_issued(conn) -> int:
    """All positive issuance ever recorded (the capped quantity)."""
    row = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS c FROM market_ledger "
        "WHERE amount > 0 AND source IN ('daily', 'task', 'ad', 'adjustment')"
    ).fetchone()
    return int(row["c"])


def _cap_allows(conn, amount: int) -> bool:
    return _gross_issued(conn) + amount <= allocation_cap(conn)


def _balance(conn, user_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) AS c FROM market_ledger "
        "WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return int(row["c"])


def _credit_in_tx(
    conn,
    *,
    user_id: int,
    source: str,
    amount: int,
    reference_id: str,
    idempotency_key: str,
    metadata: Optional[dict] = None,
) -> tuple[str, Optional[int]]:
    """Insert one ledger credit; caller holds the write lock.

    Returns ``("credited", id)`` or ``("duplicate", existing_id)`` —
    the INSERT itself (OR IGNORE against both UNIQUE constraints) is
    the replay detector, mirroring the EGP ledger's discipline.
    """
    cursor = conn.execute(
        "INSERT OR IGNORE INTO market_ledger "
        "(user_id, source, amount, status, reference_id, "
        " idempotency_key, metadata) "
        "VALUES (?, ?, ?, 'earned', ?, ?, ?)",
        (
            user_id,
            source,
            amount,
            reference_id,
            idempotency_key,
            json.dumps(metadata, sort_keys=True) if metadata else None,
        ),
    )
    if cursor.rowcount == 1:
        return "credited", int(cursor.lastrowid)
    row = conn.execute(
        "SELECT id FROM market_ledger WHERE idempotency_key = ? "
        "UNION ALL "
        "SELECT id FROM market_ledger WHERE source = ? AND reference_id = ? "
        "LIMIT 1",
        (idempotency_key, source, reference_id),
    ).fetchone()
    return "duplicate", (int(row["id"]) if row is not None else None)


def _row_dict(row) -> dict:
    return dict(row) if row is not None else {}


# ── daily login rewards ───────────────────────────────────────────────


def _daily_status(conn, user_id: int, today) -> dict:
    schedule = _daily_schedule(conn)
    state = conn.execute(
        "SELECT last_claim_date, current_streak FROM market_user_state "
        "WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    claim = conn.execute(
        "SELECT streak_day, reward_amount FROM market_daily_claims "
        "WHERE user_id = ? AND claim_date = ?",
        (user_id, today.isoformat()),
    ).fetchone()

    last_claim = state["last_claim_date"] if state is not None else None
    stored_streak = int(state["current_streak"]) if state is not None else 0
    yesterday = (today - timedelta(days=1)).isoformat()

    if claim is not None:
        streak = int(claim["streak_day"])
        claimed_today = True
        today_reward = int(claim["reward_amount"])
        next_day = streak + 1
    elif last_claim == yesterday:
        streak = stored_streak
        claimed_today = False
        next_day = streak + 1
        today_reward = _schedule_amount(schedule, next_day)
    else:
        # No claim yesterday (or ever): the streak resets to day 1.
        streak = 0
        claimed_today = False
        next_day = 1
        today_reward = _schedule_amount(schedule, next_day)

    # Display index of the cell that represents TODAY in the 7-day
    # calendar (days beyond 7 fold into the "7+" cell).  The Mini
    # App countdown reads next_day_starts_at so it never depends on
    # the phone's own clock or timezone.
    today_streak_day = max(min(streak if claimed_today else next_day, 7), 1)
    next_midnight = datetime.combine(
        today + timedelta(days=1), datetime.min.time(), tzinfo=CAIRO
    )

    return {
        "date": today.isoformat(),
        "claimed_today": claimed_today,
        "current_streak": streak,
        "next_streak_day": next_day,
        "today_streak_day": today_streak_day,
        "today_reward": today_reward,
        "next_reward": _schedule_amount(schedule, next_day),
        "last_claim_date": last_claim,
        "schedule": schedule,
        "timezone": "Africa/Cairo",
        "next_day_starts_at": next_midnight.isoformat(),
    }


def get_daily_status(user_id: int, now: Optional[datetime] = None) -> dict:
    today = _cairo_now(now).date()
    with db.get_connection() as conn:
        return _daily_status(conn, user_id, today)


def claim_daily(user_id: int, now: Optional[datetime] = None) -> dict:
    """Claim today's reward — exactly once per Cairo day per user."""
    _ensure_user(user_id)
    today = _cairo_now(now).date()
    today_iso = today.isoformat()
    with db.transaction() as conn:
        if not system_enabled(conn):
            raise MarketDisabledError()
        existing = conn.execute(
            "SELECT streak_day, reward_amount, ledger_id "
            "FROM market_daily_claims "
            "WHERE user_id = ? AND claim_date = ?",
            (user_id, today_iso),
        ).fetchone()
        if existing is not None:
            return {
                "credited": False,
                "already_claimed": True,
                "date": today_iso,
                "streak_day": int(existing["streak_day"]),
                "reward_amount": int(existing["reward_amount"]),
                "balance": _balance(conn, user_id),
            }

        status = _daily_status(conn, user_id, today)
        streak_day = int(status["next_streak_day"])
        amount = _schedule_amount(
            _daily_schedule(conn), streak_day
        )
        if amount > 0 and not _cap_allows(conn, amount):
            raise MarketCapReachedError()

        ledger_id = None
        if amount > 0:
            outcome, ledger_id = _credit_in_tx(
                conn,
                user_id=user_id,
                source="daily",
                amount=amount,
                reference_id=f"daily:{user_id}:{today_iso}",
                idempotency_key=f"daily:{user_id}:{today_iso}",
                metadata={"claim_date": today_iso, "streak_day": streak_day},
            )
            if outcome != "credited":  # pragma: no cover - tx-serialized
                raise MarketValidationError("claim_conflict", 409)

        conn.execute(
            "INSERT INTO market_daily_claims "
            "(user_id, claim_date, streak_day, reward_amount, ledger_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, today_iso, streak_day, amount, ledger_id),
        )
        conn.execute(
            "INSERT INTO market_user_state "
            "(user_id, last_claim_date, current_streak, updated_at) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "last_claim_date = excluded.last_claim_date, "
            "current_streak = excluded.current_streak, "
            "updated_at = CURRENT_TIMESTAMP",
            (user_id, today_iso, streak_day),
        )
        balance = _balance(conn, user_id)

    logger.info(
        "MARKET daily claimed: user=%d date=%s streak=%d amount=%d",
        user_id,
        today_iso,
        streak_day,
        amount,
    )
    return {
        "credited": True,
        "already_claimed": False,
        "date": today_iso,
        "streak_day": streak_day,
        "reward_amount": amount,
        "balance": balance,
    }


# ── task completion bonus (CompletionGate hook) ───────────────────────


def grant_task_completion_bonus(conn, *, user_id: int, task_id: int) -> str:
    """Credit the MARKET task bonus on the gate's OWN transaction.

    Called by ``CompletionGate.complete`` AFTER the EGP settlement.
    Returns ``credited | duplicate | disabled | cap_reached |
    skipped`` and NEVER raises: a MARKET problem must not roll back
    the original USDT task reward.  The cycle identity is the same
    token ``TaskRewardService`` derives for this completion, so a
    re-decision of the same approval maps to the same idempotency
    key and can never pay twice; a later repeatable cycle derives a
    new token and earns its own bonus.
    """
    try:
        if not system_enabled(conn):
            return "disabled"
        amount = task_reward_amount(conn)
        if amount <= 0:
            return "disabled"

        # Local import: task_reward must stay importable without the
        # market layer (and vice versa) — the gate wires the two.
        from task_reward import TaskRewardService

        token, submission = TaskRewardService._cycle_identity(
            conn, user_id=user_id, task_id=task_id
        )
        idempotency_key = f"market_task:{user_id}:{task_id}:{token}"
        existing = conn.execute(
            "SELECT id FROM market_ledger WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if existing is not None:
            return "duplicate"
        if not _cap_allows(conn, amount):
            logger.warning(
                "MARKET task bonus skipped (cap): user=%d task=%d",
                user_id,
                task_id,
            )
            return "cap_reached"

        outcome, _entry_id = _credit_in_tx(
            conn,
            user_id=user_id,
            source="task",
            amount=amount,
            reference_id=idempotency_key,
            idempotency_key=idempotency_key,
            metadata={
                "task_id": task_id,
                "cycle": token,
                "submission_id": (
                    submission.submission_id if submission is not None else None
                ),
            },
        )
        return "credited" if outcome == "credited" else "duplicate"
    except Exception:
        # Logged with ids only — never re-raised into the gate.
        logger.exception(
            "MARKET task bonus failed: user=%s task=%s", user_id, task_id
        )
        return "skipped"


# ── ad networks, views and verified callbacks ─────────────────────────


def _network_configured(row) -> bool:
    env_name = row["secret_env"] if row is not None else ""
    return bool(env_name and os.environ.get(env_name))


def _network_public(row, conn) -> dict:
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "adapter_key": row["adapter_key"],
        "enabled": bool(row["enabled"]),
        "configured": _network_configured(row),
        "reward_amount": ad_reward_amount(conn),
    }


def create_network(
    actor: object,
    *,
    name: object,
    adapter_key: object,
    secret_env: object,
    enabled: bool = False,
) -> dict:
    actor_id = _require_admin(actor)
    if not isinstance(name, str) or not _NETWORK_NAME_RE.match(name):
        raise MarketValidationError("invalid_network_name")
    if get_adapter(adapter_key) is None:
        raise MarketValidationError("unknown_adapter")
    if not isinstance(secret_env, str) or not _ENV_NAME_RE.match(secret_env):
        raise MarketValidationError("invalid_secret_env")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO market_ad_networks "
            "(name, adapter_key, secret_env, enabled) VALUES (?, ?, ?, ?)",
            (name, adapter_key, secret_env, 1 if enabled else 0),
        )
        row = conn.execute(
            "SELECT * FROM market_ad_networks WHERE name = ?", (name,)
        ).fetchone()
        return _network_public(row, conn)


def update_network(
    actor: object,
    network_id: object,
    *,
    enabled: Optional[bool] = None,
    adapter_key: Optional[str] = None,
    secret_env: Optional[str] = None,
) -> dict:
    _require_admin(actor)
    nid = _exact_int(network_id)
    if nid is None:
        raise MarketValidationError("invalid_network_id")
    if adapter_key is not None and get_adapter(adapter_key) is None:
        raise MarketValidationError("unknown_adapter")
    if secret_env is not None and not _ENV_NAME_RE.match(secret_env or ""):
        raise MarketValidationError("invalid_secret_env")
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM market_ad_networks WHERE id = ?", (nid,)
        ).fetchone()
        if row is None:
            raise MarketValidationError("network_not_found", 404)
        conn.execute(
            "UPDATE market_ad_networks SET "
            "enabled = COALESCE(?, enabled), "
            "adapter_key = COALESCE(?, adapter_key), "
            "secret_env = COALESCE(?, secret_env), "
            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (
                None if enabled is None else (1 if enabled else 0),
                adapter_key,
                secret_env,
                nid,
            ),
        )
        row = conn.execute(
            "SELECT * FROM market_ad_networks WHERE id = ?", (nid,)
        ).fetchone()
        return _network_public(row, conn)


def list_networks(*, include_disabled: bool = False) -> list[dict]:
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM market_ad_networks ORDER BY id"
        ).fetchall()
        result = []
        for row in rows:
            public = _network_public(row, conn)
            if not include_disabled and not (
                public["enabled"] and public["configured"]
            ):
                continue
            result.append(public)
        return result


def get_network_by_name(name: str) -> Optional[dict]:
    """Full network row for callback verification (internal use).

    Includes ``secret_env`` (the env-var NAME, never a secret value)
    so the callback route can resolve the adapter proof.  This must
    never be serialized to clients — public listings go through
    :func:`list_networks` / :func:`_network_public` instead.
    """
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM market_ad_networks WHERE name = ?", (name,)
        ).fetchone()
        return _row_dict(row) if row is not None else None


def _expire_pending(conn, now_iso: str) -> None:
    conn.execute(
        "UPDATE market_ad_views SET status = 'expired' "
        "WHERE status = 'pending' AND expires_at < ?",
        (now_iso,),
    )


def create_ad_view(
    user_id: int, network_id: object, now: Optional[datetime] = None
) -> dict:
    """Register a pending view the user is about to watch.

    Creation alone credits nothing: only a verified provider callback
    (see :func:`complete_ad_view`) can complete the view.
    """
    nid = _exact_int(network_id)
    if nid is None:
        raise MarketValidationError("invalid_network_id")
    _ensure_user(user_id)
    moment = _cairo_now(now)
    now_iso = _iso_utc(moment)
    expires_iso = _iso_utc(moment + VIEW_TTL)
    with db.transaction() as conn:
        if not system_enabled(conn) or not ads_enabled(conn):
            raise MarketDisabledError("market_ads_disabled")
        row = conn.execute(
            "SELECT * FROM market_ad_networks WHERE id = ?", (nid,)
        ).fetchone()
        if row is None:
            raise MarketValidationError("network_not_found", 404)
        if not row["enabled"]:
            raise MarketValidationError("network_disabled", 409)
        if not _network_configured(row):
            raise MarketDisabledError("network_not_configured")
        _expire_pending(conn, now_iso)
        view_uuid = uuid.uuid4().hex
        cursor = conn.execute(
            "INSERT INTO market_ad_views "
            "(view_uuid, network_id, user_id, status, expires_at) "
            "VALUES (?, ?, ?, 'pending', ?)",
            (view_uuid, nid, user_id, expires_iso),
        )
        return {
            "id": int(cursor.lastrowid),
            "view_uuid": view_uuid,
            "network_id": nid,
            "network_name": row["name"],
            "status": "pending",
            "expires_at": expires_iso,
        }


def _view_public(row, now_iso: str) -> dict:
    status = row["status"]
    if status == "pending" and row["expires_at"] < now_iso:
        status = "expired"
    return {
        "id": int(row["id"]),
        "view_uuid": row["view_uuid"],
        "network_id": int(row["network_id"]),
        "network_name": row["network_name"] if "network_name" in row.keys() else None,
        "status": status,
        "reward_amount": row["reward_amount"],
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }


def list_ad_views(
    user_id: int, limit: int = 20, now: Optional[datetime] = None
) -> list[dict]:
    bounded = max(1, min(int(limit or 20), 100))
    now_iso = _iso_utc(_cairo_now(now))
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT v.*, n.name AS network_name "
            "FROM market_ad_views v "
            "JOIN market_ad_networks n ON n.id = v.network_id "
            "WHERE v.user_id = ? ORDER BY v.id DESC LIMIT ?",
            (user_id, bounded),
        ).fetchall()
        return [_view_public(row, now_iso) for row in rows]


def _record_view(conn, *, network_id, user_id, status, provider_tx_id,
                 view_uuid, reward_amount, ledger_id, now_iso,
                 target_id=None) -> int:
    if target_id is not None:
        conn.execute(
            "UPDATE market_ad_views SET status = ?, provider_tx_id = ?, "
            "reward_amount = ?, ledger_id = ?, "
            "completed_at = CURRENT_TIMESTAMP WHERE id = ?",
            (status, provider_tx_id, reward_amount, ledger_id, target_id),
        )
        return int(target_id)
    cursor = conn.execute(
        "INSERT INTO market_ad_views "
        "(view_uuid, network_id, user_id, status, provider_tx_id, "
        " reward_amount, ledger_id, expires_at, completed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        (
            view_uuid or uuid.uuid4().hex,
            network_id,
            user_id,
            status,
            provider_tx_id,
            reward_amount,
            ledger_id,
            now_iso,
        ),
    )
    return int(cursor.lastrowid)


def complete_ad_view(
    *,
    network_name: str,
    provider_tx_id: str,
    user_id: int,
    view_uuid: Optional[str] = None,
    metadata: Optional[dict] = None,
    now: Optional[datetime] = None,
) -> str:
    """Complete one VERIFIED provider callback — credit at most once.

    Outcomes: ``credited | duplicate | disabled | cap_reached |
    view_mismatch``.  The provider transaction id is recorded on
    EVERY handled callback (credited or rejected), so a replay after
    any settings change can never be paid retroactively — the same
    discipline as Adsun's unrewarded-events table.
    """
    _ensure_user(user_id)
    now_iso = _iso_utc(_cairo_now(now))
    with db.transaction() as conn:
        network = conn.execute(
            "SELECT * FROM market_ad_networks WHERE name = ?",
            (network_name,),
        ).fetchone()
        if network is None:
            raise MarketValidationError("network_not_found", 404)
        network_id = int(network["id"])

        _expire_pending(conn, now_iso)

        duplicate = conn.execute(
            "SELECT id FROM market_ad_views "
            "WHERE network_id = ? AND provider_tx_id = ?",
            (network_id, provider_tx_id),
        ).fetchone()
        if duplicate is not None:
            return "duplicate"

        target_id: Optional[int] = None
        if view_uuid:
            target = conn.execute(
                "SELECT * FROM market_ad_views WHERE view_uuid = ?",
                (view_uuid,),
            ).fetchone()
            if (
                target is None
                or int(target["network_id"]) != network_id
                or int(target["user_id"]) != int(user_id)
                or target["status"] != "pending"
            ):
                _record_view(
                    conn,
                    network_id=network_id,
                    user_id=user_id,
                    status="rejected",
                    provider_tx_id=provider_tx_id,
                    view_uuid=None,
                    reward_amount=None,
                    ledger_id=None,
                    now_iso=now_iso,
                )
                logger.warning(
                    "MARKET ad callback view mismatch: network=%s",
                    network_name,
                )
                return "view_mismatch"
            target_id = int(target["id"])

        amount = ad_reward_amount(conn)
        disabled = (
            not system_enabled(conn)
            or not ads_enabled(conn)
            or not network["enabled"]
            or amount <= 0
        )
        if disabled:
            _record_view(
                conn,
                network_id=network_id,
                user_id=user_id,
                status="rejected",
                provider_tx_id=provider_tx_id,
                view_uuid=None,
                reward_amount=None,
                ledger_id=None,
                now_iso=now_iso,
                target_id=target_id,
            )
            return "disabled"

        if not _cap_allows(conn, amount):
            _record_view(
                conn,
                network_id=network_id,
                user_id=user_id,
                status="rejected",
                provider_tx_id=provider_tx_id,
                view_uuid=None,
                reward_amount=None,
                ledger_id=None,
                now_iso=now_iso,
                target_id=target_id,
            )
            logger.warning(
                "MARKET ad reward refused (cap): network=%s user=%d",
                network_name,
                user_id,
            )
            return "cap_reached"

        reference_id = f"ad:{network_id}:{provider_tx_id}"
        outcome, ledger_id = _credit_in_tx(
            conn,
            user_id=user_id,
            source="ad",
            amount=amount,
            reference_id=reference_id,
            idempotency_key=reference_id,
            metadata={
                "network": network_name,
                "provider_tx_id": provider_tx_id,
                **(metadata or {}),
            },
        )
        _record_view(
            conn,
            network_id=network_id,
            user_id=user_id,
            status="credited",
            provider_tx_id=provider_tx_id,
            view_uuid=None,
            reward_amount=amount,
            ledger_id=ledger_id,
            now_iso=now_iso,
            target_id=target_id,
        )
        if outcome != "credited":  # ledger existed; view now mirrors it
            return "duplicate"

    logger.info(
        "MARKET ad reward credited: network=%s user=%d amount=%d",
        network_name,
        user_id,
        amount,
    )
    return "credited"


# ── revenue (actual collected liquidity) & distributions ──────────────


def record_revenue(
    actor: object,
    *,
    network_id: object,
    amount_units: object,
    note: Optional[str] = None,
) -> int:
    """Record actually-collected, withdrawable network revenue.

    ``amount_units`` are USDT atomic units (the system's money unit)
    as reported by the provider's payout records — entered by an
    admin, never derived from view counts.
    """
    actor_id = _require_admin(actor)
    nid = _exact_int(network_id)
    units = _exact_int(amount_units)
    if nid is None:
        raise MarketValidationError("invalid_network_id")
    if units is None or units < 0:
        raise MarketValidationError("invalid_amount")
    with db.transaction() as conn:
        exists = conn.execute(
            "SELECT id FROM market_ad_networks WHERE id = ?", (nid,)
        ).fetchone()
        if exists is None:
            raise MarketValidationError("network_not_found", 404)
        cursor = conn.execute(
            "INSERT INTO market_ad_revenue "
            "(network_id, amount_units, note, actor_user_id) "
            "VALUES (?, ?, ?, ?)",
            (nid, units, note, actor_id),
        )
        return int(cursor.lastrowid)


def liquidity_total(conn) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(amount_units), 0) AS c FROM market_ad_revenue"
    ).fetchone()
    return int(row["c"])


_DISTRIBUTION_TRANSITIONS = {
    "draft": {"approved", "cancelled"},
    "approved": {"completed", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}


def record_distribution(
    actor: object, *, total_amount: object, note: Optional[str] = None
) -> int:
    """Record a distribution batch (bookkeeping only, moves nothing)."""
    actor_id = _require_admin(actor)
    total = _exact_int(total_amount)
    if total is None or total <= 0:
        raise MarketValidationError("invalid_amount")
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT COALESCE(SUM(total_amount), 0) AS c "
            "FROM market_distributions WHERE status != 'cancelled'"
        ).fetchone()
        if int(existing["c"]) + total > allocation_cap(conn):
            raise MarketCapReachedError()
        cursor = conn.execute(
            "INSERT INTO market_distributions "
            "(total_amount, status, note, actor_user_id) "
            "VALUES (?, 'draft', ?, ?)",
            (total, note, actor_id),
        )
        return int(cursor.lastrowid)


def _reserved_allocations(conn, user_id: int) -> int:
    """MARKET reserved for this user across non-cancelled batches.

    Draft, approved AND completed allocations all reserve the user's
    earned balance (a completed allocation stays reserved forever —
    that MARKET is spoken for); only cancelled batches release their
    reservations.  This is the quantity the per-user allocation
    invariant caps: ``reserved + new <= earned``.
    """
    row = conn.execute(
        "SELECT COALESCE(SUM(a.amount), 0) AS c "
        "FROM market_distribution_users a "
        "JOIN market_distributions d ON d.id = a.distribution_id "
        "WHERE a.user_id = ? AND d.status != 'cancelled'",
        (user_id,),
    ).fetchone()
    return int(row["c"])


def record_user_allocation(
    actor: object,
    *,
    distribution_id: object,
    user_id: object,
    amount: object,
) -> dict:
    """Record one user's allocation inside a distribution batch.

    This is the ONLY way user allocations come into existence
    (admin-only).  Rules, all checked inside the write transaction:

    * the distribution must exist and be ``draft`` or ``approved``
      (``completed``/``cancelled`` are finalized — no allocation may
      be added or changed afterwards);
    * the user must exist; one allocation per (distribution, user)
      — the UNIQUE constraint is the authority, a replay is a clean
      409, never a double allocation;
    * the running allocation sum may never exceed the batch total
      (completion additionally requires exact equality — see
      :func:`set_distribution_status`);
    * the user's total reserved allocations across ALL
      non-cancelled batches (draft + approved + completed) plus
      this amount may never exceed the user's earned MARKET
      balance — checked inside this same ``BEGIN IMMEDIATE``
      transaction, so concurrent attempts serialize and can never
      jointly over-reserve the same earned balance.
    """
    _require_admin(actor)
    did = _exact_int(distribution_id)
    uid = _exact_int(user_id)
    units = _exact_int(amount)
    if did is None:
        raise MarketValidationError("invalid_distribution_id")
    if uid is None or uid <= 0:
        raise MarketValidationError("invalid_user_id")
    if units is None or units <= 0:
        raise MarketValidationError("invalid_amount")

    with db.transaction() as conn:
        dist = conn.execute(
            "SELECT * FROM market_distributions WHERE id = ?", (did,)
        ).fetchone()
        if dist is None:
            raise MarketValidationError("distribution_not_found", 404)
        if dist["status"] in ("completed", "cancelled"):
            raise MarketValidationError("distribution_finalized", 409)
        user = conn.execute(
            "SELECT user_id FROM users WHERE user_id = ?", (uid,)
        ).fetchone()
        if user is None:
            raise MarketValidationError("user_not_found", 404)
        existing = conn.execute(
            "SELECT id FROM market_distribution_users "
            "WHERE distribution_id = ? AND user_id = ?",
            (did, uid),
        ).fetchone()
        if existing is not None:
            raise MarketValidationError("duplicate_allocation", 409)
        current = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS c "
            "FROM market_distribution_users WHERE distribution_id = ?",
            (did,),
        ).fetchone()
        if int(current["c"]) + units > int(dist["total_amount"]):
            raise MarketValidationError("allocation_exceeds_total", 409)
        earned = _balance(conn, uid)
        reserved = _reserved_allocations(conn, uid)
        if reserved + units > earned:
            raise MarketValidationError("allocation_exceeds_balance", 409)
        try:
            cursor = conn.execute(
                "INSERT INTO market_distribution_users "
                "(distribution_id, user_id, amount) VALUES (?, ?, ?)",
                (did, uid, units),
            )
        except sqlite3.IntegrityError:
            # UNIQUE(distribution_id, user_id) raced us — same answer.
            raise MarketValidationError("duplicate_allocation", 409)
        row = conn.execute(
            "SELECT * FROM market_distribution_users WHERE id = ?",
            (int(cursor.lastrowid),),
        ).fetchone()
        return _row_dict(row)


def set_distribution_status(
    actor: object, distribution_id: object, status: object
) -> dict:
    _require_admin(actor)
    did = _exact_int(distribution_id)
    if did is None or status not in _DISTRIBUTION_TRANSITIONS:
        raise MarketValidationError("invalid_distribution_status")
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM market_distributions WHERE id = ?", (did,)
        ).fetchone()
        if row is None:
            raise MarketValidationError("distribution_not_found", 404)
        if status not in _DISTRIBUTION_TRANSITIONS[row["status"]]:
            raise MarketValidationError("invalid_status_transition", 409)
        if status == "completed":
            # Allocation integrity: a batch may complete ONLY when
            # user allocations exist and sum EXACTLY to its total.
            # This holds even if rows were inserted bypassing
            # record_user_allocation (defense in depth).
            agg = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS c "
                "FROM market_distribution_users "
                "WHERE distribution_id = ?",
                (did,),
            ).fetchone()
            if int(agg["n"]) == 0:
                raise MarketValidationError("allocations_incomplete", 409)
            if int(agg["c"]) != int(row["total_amount"]):
                raise MarketValidationError("allocations_mismatch", 409)
            # Per-user eligibility revalidation: earned balances may
            # have moved since allocation (e.g. a later negative
            # adjustment).  Refuse to complete a batch whose holders
            # are reserved beyond what they actually earned.
            holders = conn.execute(
                "SELECT DISTINCT user_id "
                "FROM market_distribution_users "
                "WHERE distribution_id = ?",
                (did,),
            ).fetchall()
            for holder in holders:
                holder_id = int(holder["user_id"])
                if _reserved_allocations(
                    conn, holder_id
                ) > _balance(conn, holder_id):
                    raise MarketValidationError(
                        "allocations_exceed_earned_balance", 409
                    )
        conn.execute(
            "UPDATE market_distributions SET status = ?, "
            "completed_at = CASE WHEN ? = 'completed' "
            "THEN CURRENT_TIMESTAMP ELSE completed_at END WHERE id = ?",
            (status, status, did),
        )
        row = conn.execute(
            "SELECT * FROM market_distributions WHERE id = ?", (did,)
        ).fetchone()
        return _row_dict(row)


def list_distributions(limit: int = 50) -> list[dict]:
    bounded = max(1, min(int(limit or 50), 200))
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM market_distributions ORDER BY id DESC LIMIT ?",
            (bounded,),
        ).fetchall()
        return [_row_dict(r) for r in rows]


def list_user_distributions(user_id: int, limit: int = 50) -> list[dict]:
    """Completed per-user allocations (empty until a distribution runs)."""
    bounded = max(1, min(int(limit or 50), 200))
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT u.amount, u.created_at AS allocated_at, "
            "d.id AS distribution_id, d.total_amount, d.completed_at "
            "FROM market_distribution_users u "
            "JOIN market_distributions d ON d.id = u.distribution_id "
            "WHERE u.user_id = ? AND d.status = 'completed' "
            "ORDER BY u.id DESC LIMIT ?",
            (user_id, bounded),
        ).fetchall()
        return [_row_dict(r) for r in rows]


# ── airdrop status + admin adjustments ────────────────────────────────


def get_airdrop_status(conn) -> str:
    row = conn.execute(
        "SELECT value FROM market_meta WHERE key = ?", (_META_AIRDROP_STATUS,)
    ).fetchone()
    if row is None or row["value"] not in AIRDROP_STATUSES:
        return "not_started"
    return str(row["value"])


def set_airdrop_status(actor: object, status: object) -> str:
    actor_id = _require_admin(actor)
    if status not in AIRDROP_STATUSES:
        raise MarketValidationError("invalid_airdrop_status")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO market_meta (key, value, updated_by, updated_at) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_by = excluded.updated_by, "
            "updated_at = CURRENT_TIMESTAMP",
            (_META_AIRDROP_STATUS, status, actor_id),
        )
    logger.info(
        "MARKET airdrop status set: %s admin=%d", status, actor_id
    )
    return str(status)


def admin_adjust(
    actor: object,
    *,
    user_id: object,
    amount: object,
    idempotency_key: object,
    reason: object,
) -> dict:
    """Admin correction as a ledger entry — the ONLY balance change
    an admin can make, always with a key + reason + actor trail."""
    actor_id = _require_admin(actor)
    uid = _exact_int(user_id)
    units = _exact_int(amount)
    if uid is None or uid <= 0:
        raise MarketValidationError("invalid_user_id")
    if units is None or units == 0:
        raise MarketValidationError("invalid_amount")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise MarketValidationError("missing_idempotency_key")
    if not isinstance(reason, str) or not reason.strip():
        raise MarketValidationError("missing_reason")
    key = idempotency_key.strip()
    if len(key) > 200 or len(reason.strip()) > 500:
        raise MarketValidationError("invalid_request")

    if db.get_user(uid) is None:
        raise MarketValidationError("user_not_found", 404)

    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT id FROM market_ledger WHERE idempotency_key = ?",
            (f"adjustment:{key}",),
        ).fetchone()
        if existing is not None:
            return {
                "outcome": "duplicate",
                "balance": _balance(conn, uid),
            }
        balance = _balance(conn, uid)
        if units < 0 and balance + units < 0:
            raise MarketValidationError("insufficient_market_balance", 409)
        if units > 0 and not _cap_allows(conn, units):
            raise MarketCapReachedError()
        _credit_in_tx(
            conn,
            user_id=uid,
            source="adjustment",
            amount=units,
            reference_id=f"adjustment:{key}",
            idempotency_key=f"adjustment:{key}",
            metadata={"reason": reason.strip(), "actor": actor_id},
        )
        return {"outcome": "applied", "balance": _balance(conn, uid)}


# ── overviews & stats (read-only derivations) ─────────────────────────


def get_user_overview(
    user_id: int, now: Optional[datetime] = None
) -> dict:
    today = _cairo_now(now).date()
    with db.get_connection() as conn:
        by_source = {source: 0 for source in SOURCES}
        for row in conn.execute(
            "SELECT source, COALESCE(SUM(amount), 0) AS c "
            "FROM market_ledger WHERE user_id = ? GROUP BY source",
            (user_id,),
        ).fetchall():
            by_source[row["source"]] = int(row["c"])
        earned = sum(by_source.values())
        distributed_row = conn.execute(
            "SELECT COALESCE(SUM(u.amount), 0) AS c "
            "FROM market_distribution_users u "
            "JOIN market_distributions d ON d.id = u.distribution_id "
            "WHERE u.user_id = ? AND d.status = 'completed'",
            (user_id,),
        ).fetchone()
        distributed = int(distributed_row["c"])
        reserved = _reserved_allocations(conn, user_id)
        # Earned minus EVERYTHING reserved (draft + approved +
        # completed).  Deliberately NOT clamped: if legacy/bypass
        # rows ever over-reserve a user, the negative value surfaces
        # here instead of being hidden behind max(0, ...).
        eligible = earned - reserved
        status = get_airdrop_status(conn)
        claimable = eligible if status in _CLAIMABLE_STATUSES else 0
        locked = 0 if status in _CLAIMABLE_STATUSES else eligible
        return {
            "enabled": system_enabled(conn),
            "balance_earned": earned,
            "balance_by_source": by_source,
            "balance_eligible": eligible,
            "balance_reserved": reserved,
            "balance_locked": locked,
            "balance_claimable": claimable,
            "total_distributed": distributed,
            "airdrop_status": status,
            "daily": _daily_status(conn, user_id, today),
            "gross_issued": _gross_issued(conn),
            "allocation_cap": allocation_cap(conn),
        }


def list_user_ledger(user_id: int, limit: int = 50) -> list[dict]:
    bounded = max(1, min(int(limit or 50), 200))
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT id, source, amount, status, reference_id, created_at "
            "FROM market_ledger WHERE user_id = ? ORDER BY id DESC "
            "LIMIT ?",
            (user_id, bounded),
        ).fetchall()
        return [_row_dict(r) for r in rows]


def get_admin_stats(actor: object) -> dict:
    _require_admin(actor)
    with db.get_connection() as conn:
        by_source = {source: 0 for source in SOURCES}
        for row in conn.execute(
            "SELECT source, COALESCE(SUM(amount), 0) AS c "
            "FROM market_ledger GROUP BY source"
        ).fetchall():
            by_source[row["source"]] = int(row["c"])
        gross = _gross_issued(conn)
        cap = allocation_cap(conn)

        networks = []
        for row in conn.execute(
            "SELECT * FROM market_ad_networks ORDER BY id"
        ).fetchall():
            counts = conn.execute(
                "SELECT status, COUNT(*) AS c FROM market_ad_views "
                "WHERE network_id = ? GROUP BY status",
                (row["id"],),
            ).fetchall()
            by_status = {r["status"]: int(r["c"]) for r in counts}
            revenue = conn.execute(
                "SELECT COALESCE(SUM(amount_units), 0) AS c "
                "FROM market_ad_revenue WHERE network_id = ?",
                (row["id"],),
            ).fetchone()
            public = _network_public(row, conn)
            public["views_by_status"] = by_status
            public["revenue_units"] = int(revenue["c"])
            networks.append(public)

        dist_rows = conn.execute(
            "SELECT status, COALESCE(SUM(total_amount), 0) AS c, "
            "COUNT(*) AS n FROM market_distributions GROUP BY status"
        ).fetchall()
        distributions = {
            r["status"]: {"total": int(r["c"]), "count": int(r["n"])}
            for r in dist_rows
        }

        holders = conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS c FROM market_ledger"
        ).fetchone()

        reserved_row = conn.execute(
            "SELECT COALESCE(SUM(a.amount), 0) AS c "
            "FROM market_distribution_users a "
            "JOIN market_distributions d ON d.id = a.distribution_id "
            "WHERE d.status != 'cancelled'"
        ).fetchone()
        distributed_alloc_row = conn.execute(
            "SELECT COALESCE(SUM(a.amount), 0) AS c "
            "FROM market_distribution_users a "
            "JOIN market_distributions d ON d.id = a.distribution_id "
            "WHERE d.status = 'completed'"
        ).fetchone()

        return {
            "allocation_cap": cap,
            "gross_issued": gross,
            "remaining_allocation": cap - gross,
            "by_source": by_source,
            "holders": int(holders["c"]),
            "total_liquidity_units": liquidity_total(conn),
            "airdrop_status": get_airdrop_status(conn),
            "networks": networks,
            "distributions_by_status": distributions,
            "reserved_allocations": int(reserved_row["c"]),
            "distributed_allocations": int(distributed_alloc_row["c"]),
            "settings": {
                key: _setting(conn, key) for key in MARKET_SETTING_KEYS
            },
            "adapter_keys": list(adapter_keys()),
        }
