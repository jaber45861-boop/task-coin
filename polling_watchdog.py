"""Polling Watchdog — supervise python-telegram-bot's polling task.

What PTB 21.10 already does (verified against the installed source)
-------------------------------------------------------------------
* ``Updater._network_loop_retry`` retries *inside* a live poller:
  network errors back off internally (capped at 30 s, no jitter),
  ``RetryAfter`` sleeps ``0.5 + retry_after`` seconds, ``TimedOut``
  retries immediately, and ``InvalidToken`` is re-raised out of the
  task.
* ``Updater.start_polling`` refuses a second instance — it takes an
  ``asyncio.Lock`` and raises ``RuntimeError`` while ``running``.
* ``Updater._bootstrap`` retries the ``delete_webhook`` phase
  indefinitely by default (``bootstrap_retries=-1``), but never
  retries ``InvalidToken``.
* ``Updater._last_update_id`` keeps the confirmed-update offset
  across a ``stop()``/``start_polling()`` cycle of the SAME instance,
  so no update is re-confirmed or dropped when polling restarts.

What PTB does NOT do
--------------------
Nothing supervises the polling task's *lifetime*.  When the task
dies — a revoked token, an exception escaping ``error_callback``, or
``start_polling``/bootstrap failing outright — ``Updater.running``
stays ``True`` (or the call simply raises) and nobody ever starts
polling again: the process keeps serving HTTP while the bot silently
stops receiving updates.  This module adds exactly that layer:

* :class:`PollingWatchdog` waits for the polling task to end (or for
  ``start_polling`` to fail) and restarts it — only then, never on a
  timer.  While the task is alive, PTB's inner retry loop is left
  completely alone, so the two retry layers never fight.
* One ``asyncio.Lock`` plus an explicit state machine
  (``idle → starting → running → backoff → …``) guarantee a single
  polling instance.
* Restarts sleep with exponential backoff, jitter and a hard cap;
  a ``RetryAfter`` that does surface here is never cut short.
* ``InvalidToken`` is terminal: state ``failed``, one sanitized alert
  (the exception *type* only — never its message, which can embed the
  bot token), and no retry.
* ``stop_event`` wins everywhere: an intentional shutdown is never
  treated as a failure and never triggers a restart.

The supervisor never rebuilds the ``Updater``/``Application`` (the
update offset therefore survives every restart) and runs only on the
bot thread — Waitress and the Mini App are untouched.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import traceback
from typing import Any, Callable, Optional

from telegram.error import InvalidToken, RetryAfter

logger = logging.getLogger(__name__)

# Explicit, observable supervisor states.
IDLE = "idle"
STARTING = "starting"
RUNNING = "running"
BACKOFF = "backoff"
FAILED = "failed"

DEFAULT_BACKOFF_BASE = 1.0
DEFAULT_BACKOFF_CAP = 60.0
DEFAULT_MONITOR_INTERVAL = 0.5
DEFAULT_HEALTHY_AFTER = 30.0
# A RetryAfter must never be cut short; the buffer rides out clock skew.
RETRY_AFTER_BUFFER = 0.5
# Stop responsiveness while waiting out a backoff.
_STOP_POLL_INTERVAL = 0.1


def backoff_delay(
    attempt: int,
    base: float = DEFAULT_BACKOFF_BASE,
    cap: float = DEFAULT_BACKOFF_CAP,
    rng: Any = None,
) -> float:
    """Equal-jitter exponential backoff.

    ``attempt`` is the count of consecutive failures (>= 1).  The delay
    lies in ``[50%, 100%]`` of ``min(cap, base * 2**(attempt-1))`` —
    growth is exponential, jitter breaks synchronised retries, and the
    cap is a hard upper bound.
    """
    if attempt < 1:
        attempt = 1
    # min() with cap first keeps huge attempts away from float overflow.
    span = min(cap, base * (2.0 ** min(attempt - 1, 1023)))
    r = random if rng is None else rng
    return span * (0.5 + 0.5 * r.random())


class PollingWatchdog:
    """Restart PTB polling when it dies — and only when it dies."""

    def __init__(
        self,
        updater: Any,
        stop_event: Any,
        *,
        start_kwargs: Optional[dict] = None,
        monitor_interval: float = DEFAULT_MONITOR_INTERVAL,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_cap: float = DEFAULT_BACKOFF_CAP,
        healthy_after: float = DEFAULT_HEALTHY_AFTER,
        bootstrap_retries: int = 0,
        on_permanent_failure: Optional[Callable[[str], None]] = None,
        rng: Any = None,
    ) -> None:
        # ``updater`` is a ``telegram.ext.Updater`` (duck-typed so tests
        # can substitute a fake with the same ``_Updater__polling_task``
        # slot).  ``stop_event`` is a ``threading.Event``.
        self._updater = updater
        self._stop = stop_event
        self._start_kwargs = dict(start_kwargs or {})
        self._monitor_interval = monitor_interval
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._healthy_after = healthy_after
        # Finite bootstrap retries: a start-time failure is surfaced to
        # THIS supervisor so one backoff policy (jitter + cap) governs
        # every restart instead of PTB's fixed 1 s internal loop.
        self._bootstrap_retries = bootstrap_retries
        self._on_permanent_failure = on_permanent_failure
        self._rng = rng
        self._lock = asyncio.Lock()
        self._state = IDLE
        self._attempts = 0
        self._last_failure: Optional[str] = None
        self._started_once = False
        self._current_task: Any = None

    # ── observable state ────────────────────────────────────────────

    @property
    def state(self) -> str:
        return self._state

    @property
    def attempts(self) -> int:
        return self._attempts

    @property
    def last_failure(self) -> Optional[str]:
        return self._last_failure

    # ── internals ───────────────────────────────────────────────────

    def _set_state(self, state: str) -> None:
        if state != self._state:
            logger.debug("Polling supervisor: %s → %s", self._state, state)
            self._state = state

    @staticmethod
    def _failure_name(exc: Optional[BaseException]) -> str:
        # Exception TEXT is deliberately never logged: Telegram/httpx
        # messages and InvalidToken texts can embed the bot token.
        if exc is None:
            return "unexpected-completion"
        return type(exc).__name__

    def _polling_task(self) -> Any:
        """The live polling task, or ``None`` when not observable.

        PTB stores it as ``Updater._Updater__polling_task`` (name
        mangled).  Only genuine futures are returned, so mock objects
        fall back to watching ``updater.running`` instead.
        """
        task = getattr(self._updater, "_Updater__polling_task", None)
        return task if asyncio.isfuture(task) else None

    def _polling_alive(self) -> bool:
        task = self._polling_task()
        if task is not None:
            return not task.done()
        return bool(getattr(self._updater, "running", False))

    def _delay(self) -> float:
        return backoff_delay(
            self._attempts, self._backoff_base, self._backoff_cap, self._rng
        )

    def _note_failure(self, exc: Optional[BaseException]) -> None:
        self._attempts += 1
        self._last_failure = self._failure_name(exc)

    def _mark_failed(self, exc: BaseException) -> None:
        """Terminal state: the token was rejected — never retry."""
        self._set_state(FAILED)
        self._last_failure = self._failure_name(exc)
        # Safe alert: exception TYPE only.  InvalidToken messages can
        # contain the token itself, so neither message nor traceback
        # may reach the log.
        logger.error(
            "Polling watchdog: bot token rejected — polling stopped "
            "permanently and will not be restarted"
        )
        if self._on_permanent_failure is not None:
            try:
                self._on_permanent_failure(self._last_failure or "InvalidToken")
            except Exception as hook_exc:  # hook must never break teardown
                logger.warning(
                    "Polling watchdog permanent-failure hook failed (%s)",
                    self._failure_name(hook_exc),
                )

    async def _wait_backoff(self, delay: float) -> bool:
        """Sleep *delay* unless ``stop_event`` fires first.

        Returns ``False`` when shutdown interrupted the wait (the caller
        must exit without restarting).
        """
        self._set_state(BACKOFF)
        deadline = time.monotonic() + delay
        while not self._stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(remaining, _STOP_POLL_INTERVAL))
        return False

    async def _stop_polling_locked(self) -> None:
        """Stop the current poller; caller must hold ``self._lock``.

        PTB re-raises a dead task's exception from ``stop()`` before
        clearing its internal stop event — that state is repaired
        here, or the NEXT polling task would exit after a single
        fetch (flapping instead of polling).  ``InvalidToken`` is
        re-raised for the caller to classify as terminal.
        """
        if not (
            self._started_once
            and getattr(self._updater, "running", False)
        ):
            return
        try:
            await self._updater.stop()
        except InvalidToken:
            raise  # terminal — classified by the caller
        except Exception as exc:
            logger.warning(
                "Stopping stale polling before restart failed (%s)",
                self._failure_name(exc),
            )
            stop_event = getattr(
                self._updater, "_Updater__polling_task_stop_event", None
            )
            if stop_event is not None:
                try:
                    stop_event.clear()
                except Exception:  # pragma: no cover - defensive
                    pass

    async def _stop_polling_quietly(self) -> None:
        """Stop polling outside ``_start_once`` (same lock, same repair)."""
        async with self._lock:
            await self._stop_polling_locked()

    async def _start_once(self, force: bool) -> bool:
        """Stop any stale poller and start exactly one (lock-guarded).

        Returns ``False`` when the supervisor must exit (failed, or
        shutdown requested on a non-forced attempt); raises for the
        caller (:meth:`run`) to classify — ``InvalidToken`` is terminal,
        everything else is retried with backoff.
        """
        async with self._lock:
            if self._state == FAILED:
                return False
            if self._stop.is_set() and not force:
                return False
            if self._state == RUNNING and self._polling_alive():
                # Already exactly one live instance — nothing to do.
                return True
            self._set_state(STARTING)
            await self._stop_polling_locked()
            kwargs = dict(self._start_kwargs)
            kwargs["bootstrap_retries"] = self._bootstrap_retries
            await self._updater.start_polling(**kwargs)
            self._current_task = self._polling_task()
            self._started_once = True
            self._set_state(RUNNING)
            return True

    async def ensure_running(self) -> bool:
        """Lock-guarded entry point: one live polling instance or ``False``.

        Concurrent callers are serialised by the lock; the loser sees
        ``state == RUNNING`` with a live task and returns without
        touching the updater — a second polling instance is impossible.
        """
        return await self._start_once(force=False)

    async def _monitor(self) -> tuple:
        """Watch the polling task until it ends or shutdown is requested.

        Returns ``("stopped", None, uptime)`` on an intentional stop, or
        ``("dead", exc_or_None, uptime)`` when the task ended without us
        asking (``exc`` may be ``None`` for an unexpected clean exit).
        """
        started_at = time.monotonic()
        task = self._current_task
        while True:
            if self._stop.is_set():
                return "stopped", None, time.monotonic() - started_at
            current = self._polling_task()
            if current is not task:
                # Restarted underneath us (ensure_running) — watch the
                # new task and treat it as a fresh uptime window.
                task = current
                started_at = time.monotonic()
            if task is not None:
                if task.done():
                    uptime = time.monotonic() - started_at
                    if task.cancelled():
                        exc: Optional[BaseException] = None
                    else:
                        exc = task.exception()
                    return "dead", exc, uptime
            elif not getattr(self._updater, "running", False):
                # Degraded detection (no observable task): the running
                # flag flipping off unexpectedly counts as a death.
                return "dead", None, time.monotonic() - started_at
            await asyncio.sleep(self._monitor_interval)

    async def run(
        self, on_first_started: Optional[Callable[[], Any]] = None
    ) -> None:
        """Supervise polling until shutdown or a terminal failure.

        The first start is always attempted (even when ``stop_event``
        is already set — matching the historical lifecycle), then the
        loop is: monitor → on unexpected death sleep with backoff →
        restart.  An intentional stop returns immediately, without a
        restart.

        ``on_first_started`` is part of the supervised cycle: if it
        fails (e.g. ``Application.start()`` in bot.py), the
        just-started poller is stopped, the watchdog sleeps with the
        same backoff, and the cycle retries — the callback is marked
        done only once it succeeds and is never called again after
        later restarts.  A callback failure therefore never kills
        the bot thread silently.
        """
        first = True
        callback_pending = on_first_started is not None
        while True:
            try:
                started = await self._start_once(force=first)
            except InvalidToken as exc:
                self._mark_failed(exc)
                return
            except RetryAfter as exc:
                self._note_failure(exc)
                delay = max(
                    self._delay(), float(exc.retry_after) + RETRY_AFTER_BUFFER
                )
                logger.warning(
                    "Polling start deferred by Telegram flood control (%s) "
                    "— retrying in %.1fs",
                    self._last_failure,
                    delay,
                )
                if not await self._wait_backoff(delay):
                    return
                continue
            except Exception as exc:
                self._note_failure(exc)
                delay = self._delay()
                logger.warning(
                    "Polling failed to start (%s) — restarting in %.1fs "
                    "(attempt %d)",
                    self._last_failure,
                    delay,
                    self._attempts,
                )
                if not await self._wait_backoff(delay):
                    return
                continue

            if not started:
                return  # shutdown requested on a non-forced attempt
            first = False
            if callback_pending:
                try:
                    await on_first_started()
                except InvalidToken as exc:
                    self._mark_failed(exc)
                    return
                except Exception as exc:
                    # The start callback failed (Application.start in
                    # bot.py).  Never let it kill the thread: stop the
                    # just-started poller — nothing may confirm updates
                    # while nothing processes the queue — then sleep
                    # with backoff and retry the whole cycle.  The
                    # callback stays pending until it succeeds once.
                    self._note_failure(exc)
                    if isinstance(exc, RetryAfter):
                        delay = max(
                            self._delay(),
                            float(exc.retry_after) + RETRY_AFTER_BUFFER,
                        )
                    else:
                        delay = self._delay()
                    logger.warning(
                        "Polling start callback failed (%s) — restarting "
                        "in %.1fs (attempt %d)",
                        self._last_failure,
                        delay,
                        self._attempts,
                    )
                    try:
                        await self._stop_polling_quietly()
                    except InvalidToken as stop_exc:
                        self._mark_failed(stop_exc)
                        return
                    if not await self._wait_backoff(delay):
                        return
                    continue
                callback_pending = False
            if self._stop.is_set():
                return

            outcome, exc, uptime = await self._monitor()
            if outcome == "stopped":
                return

            # The polling task ended without us asking for it.
            if isinstance(exc, InvalidToken):
                self._mark_failed(exc)
                return
            if uptime >= self._healthy_after:
                # Long healthy run: the next failure starts a fresh
                # backoff sequence instead of continuing the old one.
                self._attempts = 0
            self._note_failure(exc)
            if isinstance(exc, RetryAfter):
                delay = max(
                    self._delay(), float(exc.retry_after) + RETRY_AFTER_BUFFER
                )
            else:
                delay = self._delay()
            logger.warning(
                "Polling ended unexpectedly (%s) — restarting in %.1fs "
                "(attempt %d)",
                self._last_failure,
                delay,
                self._attempts,
            )
            if not await self._wait_backoff(delay):
                return


# ── log redaction backstop ──────────────────────────────────────────


class _TokenRedactionFilter(logging.Filter):
    """Redact the bot token from any log record that still carries it.

    The watchdog itself only ever logs exception *types*, but PTB or a
    transport can embed the token in a message or traceback (e.g.
    ``InvalidToken("The token `…` was rejected by the server.")``).
    This filter is the backstop that keeps the ``no secrets in logs``
    guarantee for the whole process.
    """

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if not self._token:
                return True
            message = record.getMessage()
            hit = self._token in message
            if not hit and record.exc_info:
                hit = any(
                    self._token in line
                    for line in traceback.format_exception(*record.exc_info)
                )
            if hit:
                record.msg = (
                    message.replace(self._token, "[redacted]")
                    + " [bot token redacted]"
                )
                record.args = ()
                record.exc_info = None
                record.exc_text = None
        except Exception:  # redaction must never break logging itself
            pass
        return True


def install_log_redaction(token: Optional[str]) -> None:
    """Attach the token-redaction filter to every current log handler.

    Idempotent per token.  Called once from ``bot.main()`` before any
    Telegram traffic, so handlers created by ``logging.basicConfig``
    (and pytest's capture handlers, when present) carry the filter.
    """
    if not token:
        return
    root = logging.getLogger()
    for handler in root.handlers:
        if any(
            isinstance(f, _TokenRedactionFilter) and f._token == token
            for f in handler.filters
        ):
            continue
        handler.addFilter(_TokenRedactionFilter(token))
