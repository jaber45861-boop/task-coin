"""Tests for the Polling Watchdog (``polling_watchdog``).

Coverage map (requirements → tests):

* restart only after an unexpected end of the polling task / a failed
  start, never on a timer          → TestSupervisorLifecycle
* single instance via asyncio.Lock
  + explicit state                 → TestSupervisorLifecycle
* exponential backoff with jitter
  and a hard cap                   → TestBackoff
* ``InvalidToken`` terminal + safe
  alert (no secret in the log)     → TestSupervisorLifecycle, TestTokenRedaction
* ``RetryAfter`` never cut short   → TestSupervisorLifecycle
* graceful shutdown: no restart
  after an intentional stop        → TestSupervisorLifecycle
* update offset survives restarts
  without loss or duplication      → TestUpdateOffsetPreserved (real PTB Updater)
* log redaction backstop           → TestTokenRedaction

The supervisor tests use a fake updater that mirrors the one slot the
watchdog reads from PTB (``_Updater__polling_task``).  The offset test
runs a REAL ``telegram.ext.Updater`` against a scripted bot, so the
offset bookkeeping proven there is PTB's own.
"""

import asyncio
import io
import logging
import sys
import time
import unittest
from types import SimpleNamespace

from telegram.error import InvalidToken, RetryAfter, TelegramError

from polling_watchdog import (
    FAILED,
    RUNNING,
    IDLE,
    PollingWatchdog,
    _TokenRedactionFilter,
    backoff_delay,
    install_log_redaction,
)


# ── fakes ────────────────────────────────────────────────────────────


class _FakeUpdater:
    """Stand-in for ``telegram.ext.Updater``.

    Exposes the same ``_Updater__polling_task`` slot the supervisor
    reads.  ``deaths`` scripts what the polling task raises (``None``
    = stays alive); ``start_failures`` makes ``start_polling`` raise
    before a task is created.
    """

    def __init__(self, deaths=None, start_failures=0, start_delay=0.0,
                 observable_task=True):
        self.running = False
        self.start_calls = 0
        self.stop_calls = 0
        self._alive = 0
        self.max_alive = 0
        self.kwargs = []
        self._deaths = list(deaths or [])
        self._start_failures = start_failures
        self._start_delay = start_delay
        self._observable_task = observable_task
        if observable_task:
            self._Updater__polling_task = None

    async def start_polling(self, **kwargs):
        self.start_calls += 1
        self.kwargs.append(kwargs)
        if self._start_delay:
            await asyncio.sleep(self._start_delay)
        if self._start_failures > 0:
            self._start_failures -= 1
            raise RuntimeError("simulated start failure")
        self.running = True
        death = self._deaths.pop(0) if self._deaths else None

        async def _poll():
            self._alive += 1
            self.max_alive = max(self.max_alive, self._alive)
            try:
                if death is None:
                    await asyncio.sleep(3600)
                else:
                    await asyncio.sleep(0.005)
                    raise death
            finally:
                self._alive -= 1

        if self._observable_task:
            self._Updater__polling_task = asyncio.create_task(_poll())

    async def stop(self):
        self.stop_calls += 1
        self.running = False
        if self._observable_task:
            task = self._Updater__polling_task
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            self._Updater__polling_task = None


def _wait_until(predicate, timeout=5.0, interval=0.01):
    """Async poll until *predicate* holds or the deadline passes."""

    async def _wait():
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                raise AssertionError("condition not reached in time")
            await asyncio.sleep(interval)

    return _wait()


def _scripted_callback(failures):
    """Async callback raising failures[i] on call i+1, then succeeding."""
    state = {"calls": 0}

    async def _callback():
        state["calls"] += 1
        if state["calls"] <= len(failures):
            raise failures[state["calls"] - 1]

    return _callback, state


# ── backoff maths ────────────────────────────────────────────────────


class _StubRng:
    def __init__(self, value):
        self._value = value

    def random(self):
        return self._value


class TestBackoff(unittest.TestCase):
    def test_delay_grows_exponentially_with_jitter(self):
        # Lower edge (rng → 0): 50% of the exponential span.
        lows = [backoff_delay(n, base=1.0, cap=60.0, rng=_StubRng(0.0))
                for n in range(1, 6)]
        self.assertEqual(lows, [0.5, 1.0, 2.0, 4.0, 8.0])
        # Upper edge (rng → 1): the full span.
        high = backoff_delay(5, base=1.0, cap=60.0, rng=_StubRng(1.0))
        self.assertEqual(high, 16.0)

    def test_jitter_stays_inside_half_and_full_span(self):
        for value in (0.0, 0.25, 0.5, 0.75, 0.999):
            d = backoff_delay(4, base=2.0, cap=100.0, rng=_StubRng(value))
            self.assertGreaterEqual(d, 8.0)      # 50% of span(16)
            self.assertLessEqual(d, 16.0)        # 100% of span

    def test_cap_is_a_hard_maximum(self):
        # attempt 50 would be ~2**49 s without the cap.
        for _ in range(20):
            d = backoff_delay(50, base=1.0, cap=60.0, rng=_StubRng(1.0))
            self.assertLessEqual(d, 60.0)

    def test_huge_attempts_do_not_overflow(self):
        d = backoff_delay(10 ** 9, base=1.0, cap=60.0, rng=_StubRng(0.5))
        self.assertLessEqual(d, 60.0)
        self.assertGreater(d, 0.0)


# ── supervisor behaviour ─────────────────────────────────────────────


class TestSupervisorLifecycle(unittest.IsolatedAsyncioTestCase):
    def _supervisor(self, updater, **kwargs):
        kwargs.setdefault("monitor_interval", 0.01)
        kwargs.setdefault("backoff_base", 0.01)
        kwargs.setdefault("backoff_cap", 0.02)
        kwargs.setdefault("healthy_after", 3600.0)
        stop = __import__("threading").Event()
        return PollingWatchdog(updater, stop, **kwargs), stop

    async def test_restarts_after_unexpected_polling_task_death(self):
        updater = _FakeUpdater(deaths=[RuntimeError("polling exploded")])
        sup, stop = self._supervisor(
            updater,
            start_kwargs={"allowed_updates": ["message"]},
        )
        run = asyncio.create_task(sup.run())
        try:
            await _wait_until(lambda: sup.state == RUNNING
                              and updater.start_calls >= 2)
            self.assertEqual(updater.start_calls, 2)
            self.assertEqual(sup.attempts, 1)
            self.assertEqual(sup.last_failure, "RuntimeError")
            # Start kwargs are passed through; bootstrap retries are
            # forced finite so start failures flow through THIS
            # supervisor's backoff policy.
            self.assertEqual(updater.kwargs[0]["bootstrap_retries"], 0)
            self.assertEqual(updater.kwargs[0]["allowed_updates"],
                             ["message"])
        finally:
            stop.set()
            await asyncio.wait_for(run, timeout=5)
        self.assertFalse(run.done() is False)

    async def test_retries_a_failed_start_then_runs(self):
        updater = _FakeUpdater(start_failures=2)
        sup, stop = self._supervisor(updater)
        run = asyncio.create_task(sup.run())
        try:
            await _wait_until(lambda: sup.state == RUNNING)
            self.assertEqual(updater.start_calls, 3)  # 2 failures + 1 ok
            self.assertEqual(sup.attempts, 2)
        finally:
            stop.set()
            await asyncio.wait_for(run, timeout=5)

    async def test_invalid_token_is_terminal_and_alert_is_sanitized(self):
        canary = "123:SECRETCANARY-fake-token"
        updater = _FakeUpdater(
            deaths=[InvalidToken(f"The token `{canary}` was rejected "
                                 "by the server.")]
        )
        alerts = []
        sup, stop = self._supervisor(
            updater, on_permanent_failure=alerts.append
        )
        with self.assertLogs("polling_watchdog", level="ERROR") as cm:
            await asyncio.wait_for(sup.run(), timeout=5)
        # Terminal: exactly one start, no restart, explicit state.
        self.assertEqual(updater.start_calls, 1)
        self.assertEqual(sup.state, FAILED)
        self.assertEqual(sup.last_failure, "InvalidToken")
        output = "\n".join(cm.output)
        self.assertIn("permanently", output)
        # The alert names the exception type, never its message.
        self.assertNotIn(canary, output)
        self.assertNotIn("SECRETCANARY", output)
        # The hook saw the sanitized reason exactly once.
        self.assertEqual(alerts, ["InvalidToken"])
        # Once failed, ensure_running refuses without touching the updater.
        self.assertFalse(await sup.ensure_running())
        self.assertEqual(updater.start_calls, 1)

    async def test_retry_after_is_never_cut_short(self):
        updater = _FakeUpdater()
        # Script the first start to hit Telegram flood control.
        original = updater.start_polling
        state = {"raised": False}

        async def flaky_start(**kwargs):
            if not state["raised"]:
                state["raised"] = True
                raise RetryAfter(1)
            await original(**kwargs)

        updater.start_polling = flaky_start
        sup, stop = self._supervisor(updater)
        run = asyncio.create_task(sup.run())
        t0 = time.monotonic()
        try:
            await _wait_until(lambda: sup.state == RUNNING)
            elapsed = time.monotonic() - t0
            # Required wait is 1 s (+ buffer); it must be honoured.
            self.assertGreaterEqual(elapsed, 1.0)
            self.assertEqual(updater.start_calls, 1)  # flaky wrapper counted
        finally:
            stop.set()
            await asyncio.wait_for(run, timeout=5)

    async def test_no_restart_when_shutdown_interrupts_the_backoff(self):
        updater = _FakeUpdater(start_failures=50)
        sup, stop = self._supervisor(
            updater, backoff_base=5.0, backoff_cap=5.0
        )
        run = asyncio.create_task(sup.run())
        try:
            await _wait_until(lambda: sup.state == "backoff")
            self.assertEqual(updater.start_calls, 1)
            stop.set()
            await asyncio.wait_for(run, timeout=2)
        finally:
            if not run.done():
                run.cancel()
        # Shutdown during backoff: no second start ever happened.
        self.assertEqual(updater.start_calls, 1)

    async def test_no_restart_after_intentional_stop(self):
        updater = _FakeUpdater()  # polling task stays alive
        sup, stop = self._supervisor(updater)
        run = asyncio.create_task(sup.run())
        try:
            await _wait_until(lambda: sup.state == RUNNING)
            self.assertEqual(updater.start_calls, 1)
            stop.set()
            await asyncio.wait_for(run, timeout=5)
        finally:
            if not run.done():
                run.cancel()
        # An intentional stop is not a failure: no restart, no backoff.
        self.assertEqual(updater.start_calls, 1)
        self.assertEqual(sup.attempts, 0)
        self.assertEqual(sup.state, RUNNING)

    async def test_concurrent_ensure_running_starts_polling_once(self):
        updater = _FakeUpdater(start_delay=0.01)  # widen the race window
        sup, _stop = self._supervisor(updater)
        results = await asyncio.gather(
            *(sup.ensure_running() for _ in range(5))
        )
        self.assertTrue(all(results))
        self.assertEqual(updater.start_calls, 1)
        self.assertEqual(sup.state, RUNNING)
        # The lock also serialises a restart trigger against a live one.
        self.assertTrue(await sup.ensure_running())
        self.assertEqual(updater.start_calls, 1)

    async def test_running_flag_flip_is_detected_without_a_task(self):
        # Degraded mode: no observable polling task (e.g. mocks) — the
        # watchdog watches ``updater.running`` instead.
        updater = _FakeUpdater(observable_task=False)
        sup, stop = self._supervisor(updater)
        run = asyncio.create_task(sup.run())
        try:
            await _wait_until(lambda: sup.state == RUNNING)
            self.assertEqual(updater.start_calls, 1)
            updater.running = False  # polling "stopped" underneath us
            await _wait_until(lambda: updater.start_calls >= 2)
            self.assertEqual(sup.last_failure, "unexpected-completion")
        finally:
            stop.set()
            await asyncio.wait_for(run, timeout=5)

    async def test_stop_event_set_before_start_still_starts_once_then_exits(self):
        # Historical lifecycle contract: the first start always happens
        # (tests in test_single_entry rely on it), then shutdown wins.
        updater = _FakeUpdater()
        sup, stop = self._supervisor(updater)
        stop.set()
        await asyncio.wait_for(sup.run(), timeout=5)
        self.assertEqual(updater.start_calls, 1)
        self.assertEqual(sup.attempts, 0)


# ── update offset safety with the REAL PTB Updater ───────────────────


    async def test_first_started_failure_restarts_polling_and_retries(self):
        updater = _FakeUpdater()
        sup, stop = self._supervisor(updater)
        callback, state = _scripted_callback(
            [RuntimeError("simulated Application.start failure")]
        )
        run = asyncio.create_task(sup.run(on_first_started=callback))
        try:
            await _wait_until(lambda: state["calls"] >= 2
                              and sup.state == RUNNING)
            await asyncio.sleep(0.05)  # let the new poll task actually run
            # The failed callback stopped the just-started poller and
            # restarted the cycle exactly once; instances never
            # overlapped (no double polling, no offset risk).
            self.assertEqual(updater.start_calls, 2)
            self.assertGreaterEqual(updater.stop_calls, 1)
            self.assertEqual(updater.max_alive, 1)
            self.assertEqual(sup.attempts, 1)
            self.assertEqual(sup.last_failure, "RuntimeError")
        finally:
            stop.set()
            await asyncio.wait_for(run, timeout=5)
            await updater.stop()

    async def test_first_started_success_not_recalled_after_restart(self):
        updater = _FakeUpdater(deaths=[RuntimeError("polling died")])
        sup, stop = self._supervisor(updater)
        callback, state = _scripted_callback([])
        run = asyncio.create_task(sup.run(on_first_started=callback))
        try:
            await _wait_until(lambda: updater.start_calls >= 2
                              and sup.state == RUNNING)
            await asyncio.sleep(0.05)
            # Callback succeeded once; a later death+restart cycle
            # must NOT call it again (Application.start runs once).
            self.assertEqual(state["calls"], 1)
            self.assertEqual(updater.max_alive, 1)
        finally:
            stop.set()
            await asyncio.wait_for(run, timeout=5)
            await updater.stop()

    async def test_first_started_invalid_token_is_terminal(self):
        canary = "123:SECRETCANARY-callback-token"
        updater = _FakeUpdater()
        alerts = []
        sup, stop = self._supervisor(
            updater, on_permanent_failure=alerts.append
        )
        callback, state = _scripted_callback(
            [InvalidToken(f"The token `{canary}` was rejected "
                          "by the server.")]
        )
        with self.assertLogs("polling_watchdog", level="ERROR") as cm:
            await asyncio.wait_for(
                sup.run(on_first_started=callback), timeout=5
            )
        await updater.stop()
        self.assertEqual(state["calls"], 1)
        self.assertEqual(updater.start_calls, 1)  # no restart cycle
        self.assertEqual(sup.state, FAILED)
        output = "\n".join(cm.output)
        self.assertIn("permanently", output)
        self.assertNotIn(canary, output)
        self.assertEqual(alerts, ["InvalidToken"])

    async def test_first_started_retry_after_is_honoured(self):
        updater = _FakeUpdater()
        sup, stop = self._supervisor(updater)
        callback, state = _scripted_callback([RetryAfter(1)])
        run = asyncio.create_task(sup.run(on_first_started=callback))
        t0 = time.monotonic()
        try:
            await _wait_until(lambda: state["calls"] >= 2
                              and sup.state == RUNNING)
            # Telegram's required wait must never be cut short.
            self.assertGreaterEqual(time.monotonic() - t0, 1.0)
            self.assertEqual(updater.start_calls, 2)
            self.assertEqual(updater.max_alive, 1)
        finally:
            stop.set()
            await asyncio.wait_for(run, timeout=5)
            await updater.stop()

    async def test_stop_during_first_started_backoff_exits(self):
        updater = _FakeUpdater()
        sup, stop = self._supervisor(
            updater, backoff_base=5.0, backoff_cap=5.0
        )
        callback, state = _scripted_callback(
            [RuntimeError("always fails")] * 50
        )
        run = asyncio.create_task(sup.run(on_first_started=callback))
        stops = None
        try:
            await _wait_until(lambda: sup.state == "backoff")
            self.assertEqual(state["calls"], 1)
            stop.set()
            await asyncio.wait_for(run, timeout=2)
            stops = updater.stop_calls  # before cleanup adds its own stop
        finally:
            if not run.done():
                run.cancel()
            await updater.stop()
        # Shutdown interrupted the callback-failure backoff: the
        # stopped poller was never restarted and the thread exits.
        self.assertEqual(updater.start_calls, 1)
        self.assertEqual(stops, 1)

    async def test_stop_set_inside_first_started_exits_cleanly(self):
        updater = _FakeUpdater()
        sup, stop = self._supervisor(updater)
        state = {"calls": 0}

        async def callback():
            state["calls"] += 1
            stop.set()

        await asyncio.wait_for(sup.run(on_first_started=callback), timeout=5)
        await updater.stop()
        self.assertEqual(state["calls"], 1)
        self.assertEqual(updater.start_calls, 1)
        self.assertEqual(sup.attempts, 0)


class TestUpdateOffsetPreserved(unittest.IsolatedAsyncioTestCase):
    async def test_offset_survives_restart_without_loss_or_duplicates(self):
        from telegram.ext import Updater

        offsets = []
        polls = {"n": 0}

        async def fake_get_updates(**kwargs):
            polls["n"] += 1
            offsets.append(kwargs.get("offset"))
            n = polls["n"]
            if n == 1:
                return [SimpleNamespace(update_id=1),
                        SimpleNamespace(update_id=2)]
            if n == 2:
                # An error whose handler misbehaves: the exception
                # escapes error_callback and kills the polling task —
                # the "unexpected death" the watchdog must recover from.
                raise TelegramError("simulated network failure")
            if kwargs.get("timeout") == 0:
                return []  # Updater.stop()'s confirmation pass
            await asyncio.sleep(0.02)
            if n == 4:
                return [SimpleNamespace(update_id=3)]
            return []

        class _ScriptedBot:
            def __init__(self):
                self.initialized = True
                self.delete_webhook_calls = 0
                self.get_updates = fake_get_updates  # instance attr: no self

            async def initialize(self):
                pass

            async def shutdown(self):
                pass

            async def delete_webhook(self, **kwargs):
                self.delete_webhook_calls += 1

        def exploding_error_callback(exc):
            raise RuntimeError("simulated error-callback bug")

        bot = _ScriptedBot()
        updater = Updater(bot, asyncio.Queue())
        await updater.initialize()

        import threading
        stop = threading.Event()
        sup = PollingWatchdog(
            updater,
            stop,
            start_kwargs={"error_callback": exploding_error_callback,
                          "allowed_updates": ["message"]},
            monitor_interval=0.02,
            backoff_base=0.01,
            backoff_cap=0.02,
            healthy_after=3600.0,
        )
        run = asyncio.create_task(sup.run())
        try:
            # Wait for the restart (two bootstrap passes) AND for the
            # post-restart fetch to deliver update 3 — otherwise the
            # shutdown below could cancel it mid-flight.
            deadline = time.monotonic() + 5
            while (bot.delete_webhook_calls < 2
                   or updater.update_queue.qsize() < 3):
                if time.monotonic() >= deadline:
                    raise AssertionError(
                        "restart/delivery not reached in time "
                        f"(bootstraps={bot.delete_webhook_calls}, "
                        f"queued={updater.update_queue.qsize()})"
                    )
                await asyncio.sleep(0.01)
            self.assertEqual(
                bot.delete_webhook_calls, 2,
                "polling must be restarted exactly once — and only once",
            )
            stop.set()
            await asyncio.wait_for(run, timeout=5)
        finally:
            if not run.done():
                run.cancel()
            if updater.running:
                await updater.stop()
            await updater.shutdown()

        # Offset safety: the first fetch starts at 0 (fresh), and after
        # the restart NO fetch ever goes back to 0 — the confirmed
        # offset of update 1+2 (3) is carried over by PTB itself.
        self.assertEqual(offsets[0], 0)
        self.assertNotIn(0, offsets[1:])
        # The first post-restart fetch continues exactly where the dead
        # task left off.
        self.assertEqual(offsets[3], 3)
        # Nothing lost, nothing duplicated: updates 1, 2 and 3 each
        # reached the queue exactly once, in order.
        queued = []
        while not updater.update_queue.empty():
            queued.append(updater.update_queue.get_nowait().update_id)
        self.assertEqual(queued, [1, 2, 3])


# ── log redaction backstop ───────────────────────────────────────────


class TestTokenRedaction(unittest.TestCase):
    def test_filter_redacts_token_from_message(self):
        token = "123:SECRET-IN-MSG"
        filt = _TokenRedactionFilter(token)
        record = logging.LogRecord(
            "polling_watchdog", logging.ERROR, __file__, 42,
            "bot token %s was rejected", (token,), None,
        )
        self.assertTrue(filt.filter(record))
        message = record.getMessage()
        self.assertNotIn(token, message)
        self.assertIn("[redacted]", message)

    def test_filter_redacts_token_from_traceback(self):
        token = "123:SECRET-IN-TB"
        filt = _TokenRedactionFilter(token)
        try:
            raise ValueError(f"bad token {token}")
        except ValueError:
            exc_info = sys.exc_info()
        record = logging.LogRecord(
            "telegram.ext._updater", logging.ERROR, __file__, 42,
            "Invalid token; aborting", (), exc_info,
        )
        self.assertTrue(filt.filter(record))
        # The token-bearing traceback is dropped entirely.
        self.assertIsNone(record.exc_info)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler.handle(record)
        self.assertNotIn(token, stream.getvalue())

    def test_install_attaches_to_root_handlers_and_is_idempotent(self):
        token = "123:INSTALL-SECRET"
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logging.getLogger().addHandler(handler)
        try:
            install_log_redaction(token)
            filters = [f for f in handler.filters
                       if isinstance(f, _TokenRedactionFilter)]
            self.assertEqual(len(filters), 1)
            # Idempotent: a second install does not stack filters.
            install_log_redaction(token)
            filters = [f for f in handler.filters
                       if isinstance(f, _TokenRedactionFilter)]
            self.assertEqual(len(filters), 1)
            # A record that carries the token is redacted on the way out.
            logging.getLogger("telegram.ext._updater").error(
                "The token `%s` was rejected by the server.", token
            )
            self.assertNotIn(token, stream.getvalue())
            self.assertIn("[redacted]", stream.getvalue())
        finally:
            logging.getLogger().removeHandler(handler)

    def test_install_without_token_is_a_noop(self):
        install_log_redaction(None)
        install_log_redaction("")


if __name__ == "__main__":
    unittest.main()
