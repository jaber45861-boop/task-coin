"""Shared pytest fixtures.

The verifier registry in ``task_verifier`` is module-global mutable
state.  The default ``deterministic`` verifier (plus the built-in
channel verifier families) is registered at import time, while
``clear_verifiers()`` empties the registry — and many tests clear it
in ``setUp``/``tearDown``.  Without isolation that mutation leaks into
every later test, so the suite's result depended on execution order:
a test running after any clearing test could find no ``deterministic``
verifier at all.

Fixtures here reset the registry to the documented defaults before
every test (:func:`task_verifier.reset_verifiers`), giving each test a
deterministic starting point while keeping ``clear_verifiers()`` fully
meaningful *inside* the test that calls it.  The fixture runs before
unittest ``setUp`` (and finalises after ``tearDown``), so per-test
seeding done by a test's own ``setUp`` or fixtures still wins within
that test.
"""

import os
import pytest


@pytest.fixture(autouse=True)
def verifier_registry_isolated():
    """Start every test from the documented default registrations."""
    # Imported lazily so merely collecting tests never triggers the
    # task_verifier import chain.
    from task_verifier import reset_verifiers

    reset_verifiers()
    yield


@pytest.fixture(autouse=True)
def task_request_rate_limit_isolated():
    """Start (and end) every test with an empty rate-limit window.

    ``task_request_rate_limit`` keeps per-user windows as in-process
    state so a burst of POSTs inside one test can never bleed into
    the next test's budget.  The module is stdlib-only, so this
    fixture never drags an application import chain into collection.
    """
    from task_request_rate_limit import reset

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def rate_worker_start_guarded(request):
    """``rate_worker.start`` is a no-op inside tests.

    ``bot.main()`` (and ``serve_miniapp``'s ``__main__`` block) start
    the background automatic-rate worker, which performs REAL network
    I/O and writes through the process-global ``db.DB_PATH``.  Letting
    it spawn during handler-registration tests would leak outbound
    requests into the suite and could write a quote into an ACTIVE
    test's database.  Tests drive ``rate_worker._refresh_once()``
    explicitly instead; the thread lifecycle itself is owned by
    ``test_rate_worker.py``, which opts out below.
    """
    if request.node.path.name == "test_rate_worker.py":
        yield
        return
    from unittest.mock import patch

    import rate_worker

    with patch.object(rate_worker, "start"):
        yield


@pytest.fixture(autouse=True)
def _db_isolated_to_temp(tmp_path, monkeypatch, request):
    """Globally isolate all tests to unique temporary databases."""
    cls = getattr(request.node, "cls", None)
    if cls is not None:
        try:
            import unittest
        except ImportError:
            raise
        try:
            if issubclass(cls, unittest.TestCase):
                yield
                return
        except TypeError:
            raise

    try:
        import db
    except Exception:
        raise

    db_file = tmp_path / "taskcoin_test.db"
    db_path_str = str(db_file.absolute())
    monkeypatch.setattr(db, "DB_PATH", db_path_str)
    monkeypatch.setenv("TASKCOIN_DB_PATH", db_path_str)
    yield db_path_str
