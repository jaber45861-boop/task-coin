"""MARKET Rewards ad-network adapters — callback verification ONLY.

A network adapter answers exactly one question: "did this provider
really confirm a completed, rewarded view, and for whom?"  It never
credits anything: :mod:`market_service` owns the ledger, the supply
cap and the idempotency authority.  Adapters therefore

* verify the provider's proof (shared secret or HMAC signature),
* extract ``(provider_tx_id, user_id, view_uuid?)`` from the request,
* raise :class:`AdapterVerificationError` with a STABLE code otherwise,
* never log presented secrets, signatures or raw payloads.

Adding a network later means adding one adapter here + one row in
``market_ad_networks`` (admin-managed) — the service and routes do not
change.  No adapter ships enabled: a network row is unusable until an
admin enables it AND its secret env var is configured.

The Adsun adapter deliberately uses a MARKET-specific secret
(its network row's ``secret_env``), never the EGP reward secret that
``adsun_service`` owns — the two reward systems stay independent and
the existing Adsun integration is untouched.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

# Callback freshness bounds.  The default max age mirrors the Adsun
# EGP reward window (adsun_service.REWARD_MAX_AGE_SECONDS = 30 days)
# and the future skew mirrors REWARD_MAX_FUTURE_SKEW_SECONDS (300 s),
# copied rather than imported so this module stays dependency-light.
# The max age is admin-configurable within safe bounds via the
# `market_callback_max_age_seconds` platform setting; the route
# passes the configured value into verify().
DEFAULT_MAX_AGE_SECONDS = 30 * 24 * 3600
FUTURE_SKEW_SECONDS = 300


class AdapterVerificationError(Exception):
    """A callback failed verification — carries a stable public code."""

    def __init__(self, code: str, http_status: int) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status


@dataclass(frozen=True)
class VerifiedAdEvent:
    """One provider-confirmed rewarded view (proof already checked)."""

    provider_tx_id: str
    user_id: int
    view_uuid: Optional[str] = None
    metadata: dict = field(default_factory=dict)


# ── shared helpers (mirroring adsun_service's hardened patterns) ─────


def _arg(args: Mapping[str, Any], *names: str) -> str:
    for name in names:
        value = args.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _presented_secret(args: Mapping[str, Any]) -> Optional[str]:
    """``key`` wins over ``secret`` when both are present (Adsun docs)."""
    for name in ("key", "secret"):
        if name in args:
            raw = args.get(name)
            return "" if raw is None else str(raw).strip()
    return None


def _secrets_match(presented: str, expected: str) -> bool:
    """Constant-time and total: non-ASCII input can never raise."""
    return hmac.compare_digest(
        presented.encode("utf-8"), expected.encode("utf-8")
    )


def _whole_number(raw: str) -> Optional[int]:
    """ASCII-digits int bounded for SQLite int64, else ``None``."""
    if not raw or not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        return None
    return int(raw)


def _lower_headers(
    headers: Optional[Mapping[str, Any]],
) -> dict[str, str]:
    if not headers:
        return {}
    return {str(k).lower(): str(v) for k, v in headers.items()}


# ── adapters ──────────────────────────────────────────────────────────


class AdNetworkAdapter:
    """Verification contract every MARKET ad network implements."""

    key: str = ""

    def verify(
        self,
        *,
        args: Mapping[str, Any],
        raw_body: bytes,
        headers: Optional[Mapping[str, Any]],
        secret: str,
        max_age_seconds: Optional[int] = None,
        now_ts: Optional[float] = None,
    ) -> VerifiedAdEvent:
        raise NotImplementedError


class AdsunAdapter(AdNetworkAdapter):
    """Adsun Reward-URL style GET callback, MARKET-secret only.

    Accepted params (mirroring the documented Adsun Reward URL):
        ``key``/``secret``   — must equal THIS network's secret
        ``userid``/``user``/``user_id`` — Telegram user id (digits)
        ``timestamp``/``ts`` — Unix seconds of the reward event
        ``block``/``blockId``— optional placement/block label
        ``view_uuid``/``sub``— optional correlation id from our
                               create-view call

    The provider transaction identity is derived as
    ``adsun:<block>:<user>:<timestamp>`` — the same derivation the
    EGP flow uses — so a replayed callback maps to the same unique
    ``provider_tx_id`` and can never credit twice.

    Freshness: ``timestamp`` must lie within
    ``[now - max_age_seconds, now + FUTURE_SKEW_SECONDS]`` (the
    route passes the configured setting; default mirrors the Adsun
    EGP 30-day window).  Older or future-dated callbacks are refused
    (``stale_timestamp`` / ``future_timestamp``) before crediting.

    Deployment note: this GET callback carries the secret in the
    query string, so ``/api/market/ads/callback/*`` MUST be excluded
    from access logging at the serving layer — see
    ``docs/operations/market-ads-callback-logging.md``.  This code
    changes no production/server configuration.
    """

    key = "adsun"

    def verify(
        self, *, args, raw_body, headers, secret,
        max_age_seconds=None, now_ts=None,
    ) -> VerifiedAdEvent:
        if not secret:
            raise AdapterVerificationError("not_configured", 503)
        presented = _presented_secret(args)
        if not presented or not _secrets_match(presented, secret):
            raise AdapterVerificationError("invalid_secret", 403)

        user_id = _whole_number(_arg(args, "userid", "user", "user_id"))
        if user_id is None or user_id <= 0:
            raise AdapterVerificationError("invalid_user", 400)

        timestamp = _whole_number(_arg(args, "timestamp", "ts"))
        if timestamp is None:
            raise AdapterVerificationError("invalid_timestamp", 400)

        # Freshness window (replay protection): the event time must
        # lie in [now - max_age, now + FUTURE_SKEW].  Boundary values
        # are accepted (mirrors adsun_service's comparisons); outside
        # is refused BEFORE any credit path is reachable.
        now = time.time() if now_ts is None else float(now_ts)
        window = (
            DEFAULT_MAX_AGE_SECONDS
            if max_age_seconds is None
            else max(0, int(max_age_seconds))
        )
        if timestamp > now + FUTURE_SKEW_SECONDS:
            raise AdapterVerificationError("future_timestamp", 400)
        if now - timestamp > window:
            raise AdapterVerificationError("stale_timestamp", 400)

        block = _arg(args, "block", "blockId") or "market"
        view_uuid = _arg(args, "view_uuid", "sub") or None
        return VerifiedAdEvent(
            provider_tx_id=f"adsun:{block}:{user_id}:{timestamp}",
            user_id=user_id,
            view_uuid=view_uuid,
            metadata={"block_id": block, "reward_timestamp": timestamp},
        )


class HmacJsonAdapter(AdNetworkAdapter):
    """Generic signed-JSON postback for future networks.

    Contract:
        Header ``X-Market-Signature`` =
            hex(HMAC-SHA256(secret, raw_body))
        Body (JSON):
            ``user_id``   — Telegram user id (int > 0)
            ``tx_id``     — provider-unique transaction id (str)
            ``view_uuid`` — optional correlation id (str)
    """

    key = "hmac_json"

    def verify(
        self, *, args, raw_body, headers, secret,
        max_age_seconds=None, now_ts=None,
    ) -> VerifiedAdEvent:
        # Freshness is an Adsun-contract concept (its timestamp is
        # the event authority); the HMAC signature over the signed
        # body plus the provider tx-id dedup protects this adapter.
        if not secret:
            raise AdapterVerificationError("not_configured", 503)
        signature = _lower_headers(headers).get("x-market-signature", "")
        expected = hmac.new(
            secret.encode("utf-8"), raw_body or b"", hashlib.sha256
        ).hexdigest()
        if not signature or not _secrets_match(
            signature.strip(), expected
        ):
            raise AdapterVerificationError("invalid_signature", 403)

        try:
            payload = json.loads((raw_body or b"").decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise AdapterVerificationError("invalid_body", 400)
        if not isinstance(payload, dict):
            raise AdapterVerificationError("invalid_body", 400)

        raw_user = payload.get("user_id")
        if (
            isinstance(raw_user, bool)
            or not isinstance(raw_user, int)
            or raw_user <= 0
        ):
            raise AdapterVerificationError("invalid_user", 400)

        raw_tx = payload.get("tx_id")
        if not isinstance(raw_tx, str) or not raw_tx.strip():
            raise AdapterVerificationError("missing_tx_id", 400)
        provider_tx_id = raw_tx.strip()
        if len(provider_tx_id) > 200:
            raise AdapterVerificationError("invalid_tx_id", 400)

        raw_view = payload.get("view_uuid")
        view_uuid = (
            raw_view.strip()
            if isinstance(raw_view, str) and raw_view.strip()
            else None
        )
        return VerifiedAdEvent(
            provider_tx_id=provider_tx_id,
            user_id=raw_user,
            view_uuid=view_uuid,
            metadata={"adapter": self.key},
        )


#: Registry by stable adapter key (admin-selectable, never free-form).
ADAPTERS: dict[str, AdNetworkAdapter] = {
    AdsunAdapter.key: AdsunAdapter(),
    HmacJsonAdapter.key: HmacJsonAdapter(),
}


def get_adapter(key: object) -> Optional[AdNetworkAdapter]:
    if not isinstance(key, str):
        return None
    return ADAPTERS.get(key)


def adapter_keys() -> tuple[str, ...]:
    return tuple(sorted(ADAPTERS))
