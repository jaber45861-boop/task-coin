"""
Adsun rewarded-ad integration (fetch + verified reward callback)
================================================================

Publisher-side integration for the "شاهد إعلان واربح" card, following
the official Adsun docs (https://adsun.io/documentation).  Two rewarded
ad paths share ONE reward path:

- **Mini App SDK** — when ``ADSUN_MINIAPP_BLOCK_ID`` is configured the
  official SDK runs in the sandboxed frame from ``adsun_frame`` (never
  in the app page).  The browser only learns that block id; this
  module answers :func:`miniapp_state` so the card can tell when the
  SERVER has recorded the reward.
- **Ad request** (bot delivery) — ``GET https://api.adsun.io/advbot`` with
  ``tgid`` (the AUTHENTICATED Telegram user id — never client input),
  ``blockid`` (number only), ``language`` (the user's persisted
  language) and ``token`` (``ADSUN_API_TOKEN``).  ``200`` = an ad
  payload (``text_html``, ``click_url``, ``button_name``,
  ``image_url``, ``button_reward_name``, ``reward_url``); ``204`` =
  no ad right now.  The ad is delivered to the user's PRIVATE chat by
  the bound bot sender with ``parse_mode=HTML`` and
  ``protect_content=True`` exactly as Adsun requires — the original
  Adsun URLs are passed through untouched.
- **Reward callback** — Adsun's server calls our ``Reward URL`` with
  ``userid``/``block``/``timestamp`` (plus the optional ``key``
  secret configured in the panel).  :func:`parse_reward_callback`
  validates the secret (constant-time), the user id shape, the block
  id and the event timestamp BEFORE any money moves, and
  :func:`grant_reward` credits the existing wallet + ledger inside
  ONE database transaction keyed by a unique event id — a replayed
  callback can never credit twice, even across restarts.

Interstitial placements (separate, never rewarded)
--------------------------------------------------
:data:`PLACEMENT_BLOCK_SETTINGS` lists the places where the Mini App
shows an Interstitial (``miniapp/js/ad-placements.js``, same sandboxed
frame): ``miniapp_entry`` when it opens (``ADSUN_INTERSTITIAL_BLOCK_ID``)
and ``withdrawal_click`` on «السحب»
(``ADSUN_WITHDRAWAL_INTERSTITIAL_BLOCK_ID``).  They share nothing with
the rewarded paths above: their own settings and endpoint, and none of
their blocks is accepted by the Reward URL.

Admin switches («إدارة إعلانات Adsun», stored in ``platform_settings``)
-------------------------------------------------------------------------
Showing ads and paying rewards are two separate switches.  The reward
per view and the daily limit set there override ``ADSUN_REWARD_AMOUNT``
/ ``ADSUN_REWARD_DAILY_CAP``.  Until an admin saves a value, ads and
rewards are on and the environment values apply.  While rewards are
off, verified callbacks are recorded as unrewarded and never paid.
Secrets stay in the environment only.

Hard rules:

- no secret (token / reward secret) is ever echoed in a response,
  an exception message or a log line;
- the only Adsun settings the browser ever receives are the two Mini
  App block ids (public by design — the SDK needs them); the publisher
  token, the reward secret and the amount stay server-side;
- only the Reward URL callback credits money — no browser event can;
- nothing here touches deposits, withdrawals or any other money
  path; the credit reuses ``wallet.credit_units`` +
  ``LedgerService.record_credit`` (the existing financial authority);
- every failure is typed and fail-soft: an unavailable ad service or
  a failed Telegram send never crashes the caller and never credits.

Authentication model of the Reward URL — shared secret, BY DESIGN
-------------------------------------------------------------------
Verified against the live official docs
(https://adsun.io/documentation/publisher/reward-url): Adsun calls
our endpoint as a PLAIN GET with an optional shared secret in the
query string (``&key=...``).  The docs define NO request signature,
HMAC payload or nonce — so this module deliberately implements none
either: an invented scheme would be unverifiable by Adsun and would
give false assurance.

- the callback is accepted only when the presented secret matches
  ``ADSUN_REWARD_SECRET`` or, while rotating,
  ``ADSUN_REWARD_SECRET_PREVIOUS`` (constant-time comparison on bytes);
- ``key`` is Adsun's documented parameter name and has PRIORITY;
  ``secret`` is accepted as an alias for publishers who spelled it
  that way in the panel — when both are present ``key`` decides
  alone, and an EMPTY value is always rejected (never skipped,
  never silently fallback-compared);
- CONSEQUENCE OF THIS MODEL: anyone who learns the secret can forge
  callbacks.  Keep it only in the server environment and the panel
  URL, rotate it if it ever leaks (set the old one as previous while
  the panel URL changes), and never log it;
- ``ADSUN_REWARD_DAILY_CAP`` (optional, off by default) bounds what a
  leaked secret can mint per account.

Logging policy: no query string, no ``key``/``secret`` values and
no full callback URL are ever logged — only stable rejection codes
and exception types (asserted by test_callback_never_logs...).
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

import db
import ledger
import platform_settings as ps
import wallet

logger = logging.getLogger(__name__)

# ── Adsun endpoints / timing ─────────────────────────────────────────

ADSUN_AD_ENDPOINT = "https://api.adsun.io/advbot"
FETCH_TIMEOUT_SECONDS = 10.0
SEND_TIMEOUT_SECONDS = 20.0
# Per-user minimum gap between ad requests (abuse guard; in-memory by
# design — a restart simply resets the clock, it never gates money).
REQUEST_COOLDOWN_SECONDS = 30.0
# Reward-event freshness window (Adsun's [timestamp] is the authority;
# outside the window the callback is refused, never credited).
REWARD_MAX_FUTURE_SKEW_SECONDS = 300.0
REWARD_MAX_AGE_SECONDS = 30 * 24 * 3600.0

# ── Typed errors (the route maps each to a safe Arabic message) ─────


class AdsunError(Exception):
    """Base class — messages are fixed strings, never include secrets."""


class AdsunNotConfiguredError(AdsunError):
    """A required environment setting is missing or invalid."""


class AdsunUnavailableError(AdsunError):
    """Network failure or a non-success Adsun HTTP status."""


class AdsunNoAdError(AdsunError):
    """Adsun answered 204 — no ad is available right now."""


class AdsunResponseError(AdsunError):
    """Adsun answered 200 but the payload is unusable."""


class AdsunSendError(AdsunError):
    """The bot could not deliver the ad (no private chat, blocked…)."""


class RewardCallbackError(AdsunError):
    """The Reward URL callback failed verification — no credit."""

    def __init__(self, code: str, http_status: int) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status


# ── Environment configuration (server-side only) ────────────────────


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def ad_api_token() -> str:
    """Publisher token for /advbot — NEVER logged, NEVER returned."""
    return _env("ADSUN_API_TOKEN")


#: Adsun's SDK id for an Interstitial block ("int-50001").
_INTERSTITIAL_BLOCK_RE = re.compile(r"int-[0-9]+")

#: The Mini App's Interstitial placements, each with its own block
#: setting.  A placement is off while its setting is unset; none inherits
#: another's, and none of them ever pays.  The page-side behaviour of
#: each one is in ``miniapp/js/ad-placements.js``.
PLACEMENT_BLOCK_SETTINGS = {
    "miniapp_entry": "ADSUN_INTERSTITIAL_BLOCK_ID",
    "withdrawal_click": "ADSUN_WITHDRAWAL_INTERSTITIAL_BLOCK_ID",
}


def placement_block_id(placement: str) -> str:
    """A placement's Interstitial block (``int-…``).

    ``""`` when its setting is unset or malformed, or the placement is
    unknown: no ad.
    """
    name = PLACEMENT_BLOCK_SETTINGS.get(placement)
    value = _env(name) if name else ""
    if _INTERSTITIAL_BLOCK_RE.fullmatch(value):
        return value
    return ""


def interstitial_block_id() -> str:
    """The Interstitial the Mini App shows when it opens."""
    return placement_block_id("miniapp_entry")


def _reward_block(name: str) -> str:
    """A Reward block setting: digits only, never an interstitial.

    Neither an ``int-`` value nor the number of any placement's
    interstitial is a Reward block, so the Reward URL cannot credit one.
    """
    value = _env(name)
    interstitials = {placement_block_id(p) for p in PLACEMENT_BLOCK_SETTINGS}
    if value.isdigit() and f"int-{value}" not in interstitials:
        return value
    return ""


def bot_block_id() -> str:
    """Adsun block number (digits only, no prefix)."""
    return _reward_block("ADSUN_BOT_BLOCK_ID")


def miniapp_block_id() -> str:
    """Adsun Reward block used by the Mini App SDK (digits only).

    Separate from :func:`bot_block_id`; unset or malformed means the
    in-app ad is off and the card keeps the bot delivery path.
    """
    return _reward_block("ADSUN_MINIAPP_BLOCK_ID")


def miniapp_block_is_interstitial() -> bool:
    """True when an interstitial was put in the Reward block setting."""
    return _env("ADSUN_MINIAPP_BLOCK_ID").startswith("int-")


def reward_block_ids() -> tuple[str, ...]:
    """Every block id the Reward URL accepts (bot and/or Mini App)."""
    return tuple(
        dict.fromkeys(
            block for block in (bot_block_id(), miniapp_block_id()) if block
        )
    )


def reward_secret() -> str:
    """Shared ``key`` secret for the Reward URL — NEVER logged."""
    return _env("ADSUN_REWARD_SECRET")


def previous_reward_secret() -> str:
    """The outgoing secret during a rotation — NEVER logged.

    Optional: accepted next to the current one until it is removed.
    It never enables the Reward URL on its own.
    """
    return _env("ADSUN_REWARD_SECRET_PREVIOUS")


# ── Admin switches (platform_settings, set from the admin panel) ────


def _switch_is_on(key: str, conn) -> bool:
    """Unset means on: the behaviour before the admin section existed."""
    value = ps.get_setting(key, conn=conn)
    return value is None or value == 1


def ads_enabled(conn=None) -> bool:
    """May new ads be shown at all?"""
    return _switch_is_on(ps.ADSUN_ADS_ENABLED, conn)


def rewards_enabled(conn=None) -> bool:
    """Do verified callbacks add money?"""
    return _switch_is_on(ps.ADSUN_REWARD_ENABLED, conn)


def off_switches() -> dict:
    """The switched-off flags, for the Mini App (empty when all is on)."""
    flags = {}
    if not ads_enabled():
        flags["adsEnabled"] = False
    if not rewards_enabled():
        flags["rewardsEnabled"] = False
    return flags


def reward_daily_cap(conn=None) -> Optional[int]:
    """Optional per-user cap on rewards credited in any 24 hours.

    The admin panel value wins (0 = no cap).  Otherwise
    ``ADSUN_REWARD_DAILY_CAP``: unset means no cap (the default), and a
    value that is not a positive whole number also means no cap — a
    typo never blocks rewards — and is logged as an error.
    """
    stored = ps.get_setting(ps.ADSUN_DAILY_REWARD_LIMIT, conn=conn)
    if stored is not None:
        return stored if stored > 0 else None
    raw = _env("ADSUN_REWARD_DAILY_CAP")
    if not raw:
        return None
    if raw.isascii() and raw.isdigit() and int(raw) > 0:
        return int(raw)
    logger.error(
        "ADSUN_REWARD_DAILY_CAP is not a positive whole number; no cap"
    )
    return None


def reward_amount_units(conn=None) -> int:
    """Configured reward per completed watch, in exact USDT units.

    The admin panel value wins.  Otherwise ``ADSUN_REWARD_AMOUNT``, a
    decimal USDT string (e.g. ``"0.05"``) converted through the
    existing exact wallet conversion — never a float, never a silent
    default.  Missing/invalid raises: no configuration, no credit.
    """
    stored = ps.get_setting(ps.ADSUN_REWARD_UNITS, conn=conn)
    if stored is not None:
        spec = ps.get_spec(ps.ADSUN_REWARD_UNITS)
        if not spec.minimum <= stored <= spec.maximum:
            raise AdsunNotConfiguredError("stored reward value is invalid")
        return stored
    raw = _env("ADSUN_REWARD_AMOUNT")
    if not raw:
        raise AdsunNotConfiguredError("ADSUN_REWARD_AMOUNT is not set")
    try:
        units = wallet.decimal_to_units(raw, field="ADSUN_REWARD_AMOUNT")
    except wallet.InvalidWalletAmountError as exc:
        raise AdsunNotConfiguredError(
            "ADSUN_REWARD_AMOUNT is invalid"
        ) from exc
    if units <= 0:
        raise AdsunNotConfiguredError(
            "ADSUN_REWARD_AMOUNT must be positive"
        )
    return units


def is_configured_for_ads() -> bool:
    """True when a request can actually be served."""
    return bool(ad_api_token() and bot_block_id())


def is_configured_for_reward() -> bool:
    """True when callbacks can be verified and handled.

    A secret and a block are always needed; a reward value only while
    rewards are on.
    """
    if not (reward_secret() and reward_block_ids()):
        return False
    if not rewards_enabled():
        return True
    try:
        reward_amount_units()
    except AdsunNotConfiguredError:
        return False
    return True


def miniapp_path_ready() -> bool:
    """A Mini App block, plus — unless rewards are off — a way to reward."""
    if not miniapp_block_id():
        return False
    return not rewards_enabled() or is_configured_for_reward()


def is_configured_for_miniapp() -> bool:
    """True when an in-app ad may be offered now (ads switched on)."""
    return ads_enabled() and miniapp_path_ready()


def is_configured_for_placement(placement: str) -> bool:
    """True when *placement* may show its ad now (ads switched on)."""
    return ads_enabled() and bool(placement_block_id(placement))


def is_configured_for_interstitial() -> bool:
    """True when any Interstitial placement may show its ad now."""
    return any(
        is_configured_for_placement(p) for p in PLACEMENT_BLOCK_SETTINGS
    )


# ── Mini App state (read-only) ──────────────────────────────────────


def miniapp_state(user_id: int) -> dict:
    """What the in-app card needs to confirm a reward — reads only.

    ``rewardCount`` counts the Mini App rewards the SERVER has recorded
    for this user; the card shows success only once it grows.
    ``balance`` is the current available USDT balance.
    """
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM adsun_reward_events "
            "WHERE user_id = ? AND block_id = ?",
            (int(user_id), miniapp_block_id()),
        ).fetchone()
    state = {
        "blockId": miniapp_block_id(),
        "rewardCount": int(row[0]),
        "balance": format(wallet.balance_of(int(user_id)), "f"),
    }
    if daily_cap_reached(user_id):
        state["capReached"] = True
    return state


# ── Optional daily cap ───────────────────────────────────────────────

_RECENT_REWARDS_SQL = (
    "SELECT COUNT(*) FROM adsun_reward_events "
    "WHERE user_id = ? AND created_at > datetime('now', '-1 day')"
)


def _recent_reward_count(conn, user_id: int) -> int:
    """Rewards credited to the user in the last 24 hours."""
    return int(conn.execute(_RECENT_REWARDS_SQL, (user_id,)).fetchone()[0])


def daily_cap_reached(user_id: int) -> bool:
    """True when the user's next reward would be refused."""
    cap = reward_daily_cap() if rewards_enabled() else None
    if cap is None:
        return False
    with db.get_connection() as conn:
        return _recent_reward_count(conn, int(user_id)) >= cap


# ── Clock (single seam so tests can control time) ────────────────────


def _now() -> float:
    return time.time()


_last_request_at: dict[int, float] = {}
# The token of the reservation that currently HOLDS the user's gap.
# A reservation is only ever released by the request that created it
# (see ``release_request_slot``) — an older, already-expired request
# can therefore never drop the newer request's slot.
_request_token: dict[int, str] = {}
# Waitress serves requests on multiple threads: the check-and-set of
# the per-user gap must be ONE atomic step, or two concurrent clicks
# both pass before either records the attempt (Codex P2, PR #15).
_request_lock = threading.Lock()


def request_allowed(user_id: int) -> bool:
    """Read-only probe: is the user's cooldown window currently open?"""
    with _request_lock:
        last = _last_request_at.get(user_id)
        return last is None or (_now() - last) >= REQUEST_COOLDOWN_SECONDS


def reserve_request_slot(user_id: int) -> Optional[str]:
    """Atomically check-and-mark the per-user request gap.

    Returns the reservation token exactly once per cooldown window,
    ``None`` while the window is still closed.  The winner's
    timestamp is recorded BEFORE the Adsun network call, so two
    concurrent requests can never both fetch and deliver an ad.

    The token identifies THIS reservation: passing it back to
    :func:`release_request_slot` releases the slot only while it is
    still the one the caller created.
    """
    with _request_lock:
        now = _now()
        last = _last_request_at.get(user_id)
        if last is not None and (now - last) < REQUEST_COOLDOWN_SECONDS:
            return None
        token = uuid.uuid4().hex
        _last_request_at[user_id] = now
        _request_token[user_id] = token
        return token


def release_request_slot(user_id: int, token: Optional[str]) -> bool:
    """Undo a reservation for an attempt that produced NO ad.

    A204 / transport failure must not consume the gap (the user may
    retry immediately), while a successful fetch KEEPS the slot so a
    failing Telegram send cannot be spammed either.

    Token-scoped on purpose: the slot is released ONLY when
    ``token`` is still the reservation that currently holds the gap.
    If this attempt's reservation already expired and a NEWER request
    took the slot, this call is a harmless no-op (returns ``False``)
    — the newer reservation survives, its own cooldown stays intact,
    and an old failure can never erase it.
    """
    if not token:
        return False
    with _request_lock:
        if _request_token.get(user_id) != token:
            return False
        _request_token.pop(user_id, None)
        _last_request_at.pop(user_id, None)
        return True


def reset_request_state() -> None:
    """Drop the in-memory cooldown bookkeeping (tests / shutdown)."""
    with _request_lock:
        _last_request_at.clear()
        _request_token.clear()


# ── Language ─────────────────────────────────────────────────────────


def user_language(user_id: int) -> str:
    """The user's persisted language, defaulting to Arabic."""
    language = db.get_user_language(user_id)
    return language if language else "ar"


# ── Ad fetch (server → Adsun) ───────────────────────────────────────


@dataclass(frozen=True)
class AdMessage:
    """A validated ad ready for the bot — original Adsun URLs intact."""

    text_html: str
    image_url: Optional[str]
    buttons: tuple[tuple[str, str], ...]  # ((label, url), ...)


def _validated_https_url(value: object, field: str) -> str:
    """HTTPS-only for every outbound Adsun URL.

    The official docs show https URLs and document no reason to
    accept plain http — reject it (the browser/Telegram side would
    otherwise follow an unencrypted click/reward link).
    """
    if not isinstance(value, str) or not value.strip():
        raise AdsunResponseError(f"ad payload missing {field}")
    url = value.strip()
    if not url.lower().startswith("https://"):
        raise AdsunResponseError(f"ad payload has a non-https {field}")
    return url


def parse_ad_payload(payload: object) -> AdMessage:
    """Validate a200 response body into an :class:`AdMessage`.

    Raises :class:`AdsunResponseError` for anything unusable — a
    malformed payload is never forwarded to Telegram.
    """
    if not isinstance(payload, dict):
        raise AdsunResponseError("ad payload is not an object")
    text_html = payload.get("text_html")
    if not isinstance(text_html, str) or not text_html.strip():
        raise AdsunResponseError("ad payload missing text_html")
    click_url = _validated_https_url(payload.get("click_url"), "click_url")
    reward_url = _validated_https_url(
        payload.get("reward_url"), "reward_url"
    )
    button_name = payload.get("button_name")
    reward_name = payload.get("button_reward_name")
    if not isinstance(button_name, str) or not button_name.strip():
        raise AdsunResponseError("ad payload missing button_name")
    if not isinstance(reward_name, str) or not reward_name.strip():
        raise AdsunResponseError("ad payload missing button_reward_name")
    image_url = payload.get("image_url")
    if image_url in (None, ""):
        image_url = None
    else:
        image_url = _validated_https_url(image_url, "image_url")
    return AdMessage(
        text_html=text_html,
        image_url=image_url,
        buttons=(
            (button_name.strip(), click_url),
            (reward_name.strip(), reward_url),
        ),
    )


def fetch_ad(user_id: int, language: str) -> AdMessage:
    """Request one ad for ``user_id`` from Adsun.

    ``tgid`` is the caller's verified server-side id — this function
    accepts no client-supplied identity.  Never raises anything other
    than :class:`AdsunError` subclasses, and never includes the token
    or the full URL in an exception.
    """
    if not is_configured_for_ads():
        raise AdsunNotConfiguredError("Adsun ad settings are missing")
    params = urllib.parse.urlencode(
        {
            "tgid": str(int(user_id)),
            "blockid": bot_block_id(),
            "language": str(language or "ar"),
            "token": ad_api_token(),
        }
    )
    request = urllib.request.Request(
        f"{ADSUN_AD_ENDPOINT}?{params}", method="GET"
    )
    try:
        with urllib.request.urlopen(
            request, timeout=FETCH_TIMEOUT_SECONDS
        ) as response:
            status = getattr(response, "status", None) or response.getcode()
            body = response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 204:
            raise AdsunNoAdError("no ad available") from None
        logger.warning("Adsun ad request failed: HTTP %s", exc.code)
        raise AdsunUnavailableError("adsun request failed") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("Adsun ad request unreachable: %r", type(exc).__name__)
        raise AdsunUnavailableError("adsun unreachable") from None

    if status == 204:
        raise AdsunNoAdError("no ad available")
    if status != 200:
        logger.warning("Adsun ad request failed: HTTP %s", status)
        raise AdsunUnavailableError("adsun request failed")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AdsunResponseError("ad payload is not JSON") from None
    return parse_ad_payload(payload)


# ── Bot delivery (bound from bot.py while the loop runs) ────────────

# async (chat_id, ad) -> None ; raises on Telegram failure
SenderFunc = Callable[..., object]
# schedules a coroutine onto the bot loop -> concurrent Future
SchedulerFunc = Callable[[object], object]

_sender: Optional[SenderFunc] = None
_scheduler: Optional[SchedulerFunc] = None


def bind(sender: SenderFunc, scheduler: SchedulerFunc) -> None:
    """Attach the bot-loop sender (called from bot.py)."""
    global _sender, _scheduler
    _sender = sender
    _scheduler = scheduler
    logger.info("Adsun ad sender bound")


def unbind() -> None:
    """Detach — a stopped bot must never send (called from bot.py)."""
    global _sender, _scheduler
    _sender = None
    _scheduler = None
    logger.info("Adsun ad sender unbound")


def is_bound() -> bool:
    return _sender is not None and _scheduler is not None


def deliver_ad(user_id: int, ad: AdMessage) -> None:
    """Send one ad to the user's private chat and WAIT for the outcome.

    Blocking (up to ``SEND_TIMEOUT_SECONDS``) on purpose: the caller
    must know whether the message actually reached Telegram so the UI
    can distinguish "sent" from "no open private chat".  Raises
    :class:`AdsunSendError` for every delivery problem — never the
    raw Telegram exception (it may carry chat details).
    """
    sender = _sender
    scheduler = _scheduler
    if sender is None or scheduler is None:
        raise AdsunSendError("ad sender is not bound")
    try:
        future = scheduler(sender(int(user_id), ad))
    except Exception:
        logger.exception("Adsun ad scheduling failed")
        raise AdsunSendError("ad scheduling failed") from None
    if future is None or not hasattr(future, "result"):
        raise AdsunSendError("ad scheduling returned no future")
    try:
        future.result(timeout=SEND_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("Adsun ad delivery failed: %r", type(exc).__name__)
        raise AdsunSendError("ad delivery failed") from None


# ── Reward callback (Adsun server → our Reward URL) ─────────────────


@dataclass(frozen=True)
class RewardEvent:
    """One verified reward attempt — identity is Adsun's, not ours."""

    user_id: int
    block_id: str
    reward_timestamp: int
    event_key: str


def _arg(args: Mapping[str, object], *names: str) -> str:
    for name in names:
        value = args.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _is_whole_number(raw: str) -> bool:
    """ASCII digits, short enough for SQLite's 64-bit integers.

    ``str.isdigit`` alone accepts ``²``, which ``int()`` rejects.
    """
    return raw.isascii() and raw.isdigit() and len(raw) <= 18


def _presented_secret(args: Mapping[str, object]) -> Optional[str]:
    """The shared-secret query param the caller presented.

    Priority settled against Adsun's docs (``key`` is the ONLY name
    the official Reward URL example uses; ``secret`` stays as an
    alias for publishers who spelled it that way in the panel):

      1. ``key`` present  → it decides ALONE (even when empty — the
         caller rejects empty values, it never falls through);
      2. else ``secret`` present → same rules;
      3. neither present → ``None`` (rejected).
    """
    for name in ("key", "secret"):
        if name in args:
            raw = args.get(name)
            return "" if raw is None else str(raw).strip()
    return None


def _secrets_match(presented: str, expected: str) -> bool:
    """Constant-time comparison that NEVER raises.

    ``hmac.compare_digest`` on ``str`` raises TypeError for non-ASCII
    input — a forged non-ASCII ``key`` must produce a clean403, not
    a500.  Encoding both sides to UTF-8 bytes keeps the comparison
    constant-time and total over every possible input.
    """
    return hmac.compare_digest(
        presented.encode("utf-8"), expected.encode("utf-8")
    )


def parse_reward_callback(
    args: Mapping[str, object],
    *,
    secret: str,
    expected_block: str | tuple[str, ...],
    previous_secret: str = "",
) -> RewardEvent:
    """Validate the Reward URL query — the official plain-GET contract.

    Order matters: secret first (constant-time), then identity shape,
    then block, then timestamp freshness.  Any failure raises
    :class:`RewardCallbackError` and NO credit path is reachable.

    Accepted params (Adsun replaces the panel placeholders and also
    adds ``user``/``block`` automatically):
        ``key``     — shared secret (Adsun's documented name,
                      PRIORITY) ; ``secret`` accepted as alias.
                      It must equal ``secret`` or, during a rotation,
                      ``previous_secret``
        ``userid``/``user``      — Telegram user id (digits)
        ``block``/``blockId``    — one of our block ids
                                   (``expected_block``)
        ``timestamp``/``ts``     — Unix seconds of the reward event
    """
    if not secret:
        raise RewardCallbackError("not_configured", 503)
    presented = _presented_secret(args)
    if presented is None or not presented:
        # Missing param or an EMPTY value — always rejected; an empty
        # higher-priority param never falls back to the alias.
        raise RewardCallbackError("invalid_secret", 403)
    current_ok = _secrets_match(presented, secret)
    previous_ok = bool(previous_secret) and _secrets_match(
        presented, previous_secret
    )
    if not (current_ok or previous_ok):
        # Never echo the presented value or the expected secret.
        raise RewardCallbackError("invalid_secret", 403)
    if not current_ok:
        # Tells the operator when the old secret is still in use.
        logger.info("Adsun reward callback used the previous secret")

    raw_user = _arg(args, "userid", "user")
    if not _is_whole_number(raw_user) or int(raw_user) <= 0:
        raise RewardCallbackError("invalid_user", 400)
    user_id = int(raw_user)

    accepted = (
        (str(expected_block),)
        if isinstance(expected_block, str)
        else tuple(expected_block)
    )
    raw_block = _arg(args, "block", "blockId")
    if not raw_block or raw_block not in accepted:
        raise RewardCallbackError("invalid_block", 400)

    raw_ts = _arg(args, "timestamp", "ts")
    if not _is_whole_number(raw_ts):
        raise RewardCallbackError("invalid_timestamp", 400)
    reward_timestamp = int(raw_ts)
    now = _now()
    if reward_timestamp > now + REWARD_MAX_FUTURE_SKEW_SECONDS:
        raise RewardCallbackError("invalid_timestamp", 400)
    if now - reward_timestamp > REWARD_MAX_AGE_SECONDS:
        raise RewardCallbackError("invalid_timestamp", 400)

    return RewardEvent(
        user_id=user_id,
        block_id=raw_block,
        reward_timestamp=reward_timestamp,
        event_key=f"adsun:{raw_block}:{user_id}:{reward_timestamp}",
    )


def _ensure_user_exists(user_id: int) -> None:
    """Make the earned-for user exist — bare id row, no identity data."""
    if db.get_user(user_id) is None:
        db.register_user(
            user_id=user_id, username=None, first_name=None, referred_by=None
        )


# Replay detection is the INSERT's own conflict resolution, not an
# exception we then have to classify: ``ON CONFLICT(event_key) DO
# NOTHING`` is a no-op for an event_key that already exists, so the
# cursor's affected-row count answers "new event or replay?" exactly
# and identically on every SQLite version (no error-message parsing).
# ``event_key`` is declared ``UNIQUE`` on ``adsun_reward_events``, which
# is the index this conflict target resolves against.
_INSERT_EVENT_SQL = (
    "INSERT INTO adsun_reward_events "
    "(event_key, user_id, block_id, reward_timestamp, "
    " amount_units, status) "
    "VALUES (?, ?, ?, ?, ?, 'credited') "
    "ON CONFLICT(event_key) DO NOTHING"
)


def _recorded_unrewarded(conn, event_key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM adsun_unrewarded_events WHERE event_key = ?",
        (event_key,),
    ).fetchone() is not None


def _record_unrewarded(conn, event: RewardEvent) -> str:
    """Remember an event seen while rewards are off: never paid later."""
    credited = conn.execute(
        "SELECT 1 FROM adsun_reward_events WHERE event_key = ?",
        (event.event_key,),
    ).fetchone()
    if credited is not None:
        return "duplicate"
    conn.execute(
        "INSERT INTO adsun_unrewarded_events "
        "(event_key, user_id, block_id, reward_timestamp) "
        "VALUES (?, ?, ?, ?)",
        (
            event.event_key,
            event.user_id,
            event.block_id,
            event.reward_timestamp,
        ),
    )
    logger.info("Adsun reward not paid (rewards off): user=%s", event.user_id)
    return "disabled"


def grant_reward(event: RewardEvent) -> str:
    """Credit one verified event — atomic, idempotent, ledger-backed.

    ONE ``db.get_connection()`` transaction, holding SQLite's write lock
    from the start, reads the admin switches and values, then holds:
        1. the ``adsun_reward_events`` insert (UNIQUE ``event_key`` —
           the dedup authority, it survives restarts because it lives
           in SQLite, not in memory),
        2. the wallet credit (existing ``wallet.credit_units``),
        3. the ledger credit (existing ``LedgerService.record_credit``,
           ``reference_type='task'`` + ``reference_id=<event_key>`` —
           the ledger's own UNIQUE(reference_type, reference_id,
           entry_type) and idempotency key back the event table up).

    Returns ``"credited"``, ``"duplicate"`` when the event key was
    already recorded, ``"capped"`` (nothing written) when the optional
    daily cap is full, or ``"disabled"`` while rewards are off — only
    the event key is kept, so a repeat can never be paid later.  The
    replay is detected by the INSERT itself:
    ``ON CONFLICT(event_key) DO NOTHING`` leaves the existing row
    untouched and reports ``rowcount == 0``, so the wallet and the
    ledger are never even attempted for a replay and nothing has to
    be rolled back.  No SQLite error text is inspected anywhere.

    Any real failure (wallet, ledger, FK/CHECK, lock …) is NOT a
    replay: it propagates out of the ``with`` block, which rolls the
    WHOLE transaction back — no event row, no wallet movement, no
    ledger entry — and the route answers 500 so Adsun retries instead
    of the reward being lost behind a fake success.  A bad callback
    can never move a balance and a replay can never credit twice.
    """
    _ensure_user_exists(event.user_id)
    with db.get_connection() as conn:
        # Write lock first: the switch, the value and the limit are read
        # from the same state the event is written into.
        conn.execute("BEGIN IMMEDIATE")
        if _recorded_unrewarded(conn, event.event_key):
            return "duplicate"
        if not rewards_enabled(conn):
            return _record_unrewarded(conn, event)
        amount_units = reward_amount_units(conn)  # raises if not configured
        cap = reward_daily_cap(conn)
        cursor = conn.execute(
            _INSERT_EVENT_SQL,
            (
                event.event_key,
                event.user_id,
                event.block_id,
                event.reward_timestamp,
                amount_units,
            ),
        )
        if cursor.rowcount == 0:
            # Proven replay: this statement changed nothing, so the
            # wallet and the ledger are never touched.  Ending the
            # (otherwise empty) transaction makes that explicit.
            conn.rollback()
            logger.info(
                "Adsun reward replay ignored: user=%s", event.user_id
            )
            return "duplicate"
        # The write lock is held, so concurrent callbacks cannot both
        # slip under the cap.  The count includes this event.
        if cap is not None and _recent_reward_count(conn, event.user_id) > cap:
            conn.rollback()
            logger.warning(
                "Adsun daily cap reached: user=%s", event.user_id
            )
            return "capped"
        wallet.ensure_wallet(event.user_id, connection=conn)
        wallet.credit_units(
            event.user_id, amount_units, connection=conn
        )
        ledger.LedgerService(connection=conn).record_credit(
            event.user_id,
            amount_units=amount_units,
            reference_type="task",
            reference_id=event.event_key,
            idempotency_key=f"adsun_reward:{event.event_key}",
            metadata={
                "source": "adsun",
                "block_id": event.block_id,
                "reward_timestamp": event.reward_timestamp,
            },
        )
    logger.info(
        "Adsun reward credited: user=%s units=%s",
        event.user_id,
        amount_units,
    )
    return "credited"
