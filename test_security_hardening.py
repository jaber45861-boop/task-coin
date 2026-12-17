"""Security-hardening regression tests (M1–M3 of the 2026-12-17 scan).

Covers the three defence-in-depth items from
``docs/audit/security-scan-2026-12-17.md``:

* **M1** — security response headers (CSP with ``frame-ancestors``,
  ``nosniff``, ``no-referrer``, ``Permissions-Policy``) on *every*
  response of both Flask applications, plus ``Cache-Control: no-store``
  for ``/api/*``.
* **M2** — a bounded request body (``MAX_CONTENT_LENGTH``) and a JSON
  ``413`` answer instead of an unbounded read.
* **M3** — owner-only filesystem modes on the SQLite database and on
  both proof-upload directories/files.

Run:
    python -m pytest test_security_hardening.py -v
"""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from unittest import mock

from flask import request

import app_security
import db
import deposit_proof_storage
import file_permissions
import miniapp_app
import miniapp_auth
import task_proof_storage


class SecurityHeadersTests(unittest.TestCase):
    """Every response — HTML, static asset and JSON — carries the headers."""

    def setUp(self):
        self._db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._db.close()
        self._old_env = os.environ.get("TASKCOIN_DB_PATH")
        os.environ["TASKCOIN_DB_PATH"] = self._db.name
        self.app = miniapp_app.create_mini_app()
        self.client = self.app.test_client()

    def tearDown(self):
        os.unlink(self._db.name)
        if self._old_env is None:
            os.environ.pop("TASKCOIN_DB_PATH", None)
        else:
            os.environ["TASKCOIN_DB_PATH"] = self._old_env

    def _assert_headers(self, response):
        self.assertEqual(
            response.headers.get("Content-Security-Policy"),
            app_security.CSP_POLICY,
        )
        self.assertEqual(
            response.headers.get("X-Content-Type-Options"), "nosniff"
        )
        self.assertEqual(
            response.headers.get("Referrer-Policy"), "no-referrer"
        )
        self.assertIn("camera=()", response.headers.get("Permissions-Policy", ""))
        # No legacy X-Frame-Options: CSP frame-ancestors replaces it and
        # SAMEORIGIN would break the Telegram Web client's iframe.
        self.assertIsNone(response.headers.get("X-Frame-Options"))

    def test_index_carries_headers(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self._assert_headers(response)

    def test_static_asset_carries_headers(self):
        response = self.client.get("/css/app.css")
        self.assertEqual(response.status_code, 200)
        self._assert_headers(response)

    def test_api_response_carries_headers(self):
        response = self.client.get("/api/tasks")
        self.assertEqual(response.status_code, 401)  # unauthenticated
        self._assert_headers(response)

    def test_csp_allows_telegram_and_locks_the_rest(self):
        csp = app_security.CSP_POLICY
        self.assertIn("script-src 'self' https://telegram.org", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("base-uri 'self'", csp)
        self.assertIn("form-action 'self'", csp)
        self.assertIn("frame-ancestors", csp)
        self.assertIn("https://web.telegram.org", csp)
        self.assertIn("https://*.telegram.org", csp)
        self.assertNotIn("unsafe-eval", csp)

    def test_api_responses_are_not_cacheable(self):
        response = self.client.get("/api/tasks")
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        # The static shell may still be cached normally.
        self.assertNotEqual(
            self.client.get("/").headers.get("Cache-Control"), "no-store"
        )

    def test_auth_app_carries_headers_too(self):
        client = miniapp_auth.app.test_client()
        response = client.get("/api/auth")
        self.assertEqual(
            response.headers.get("Content-Security-Policy"),
            app_security.CSP_POLICY,
        )

    def test_route_can_override_a_header(self):
        app = miniapp_app.create_mini_app()

        @app.get("/__custom_referrer")
        def _custom():
            from flask import make_response

            response = make_response("ok")
            response.headers["Referrer-Policy"] = "origin"
            return response

        response = app.test_client().get("/__custom_referrer")
        self.assertEqual(response.headers.get("Referrer-Policy"), "origin")
        # untouched headers are still applied
        self.assertEqual(
            response.headers.get("X-Content-Type-Options"), "nosniff"
        )


class RequestBodyLimitTests(unittest.TestCase):
    """M2 — an oversized body is refused before it is read into memory."""

    def setUp(self):
        self._db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._db.close()
        self._old_env = os.environ.get("TASKCOIN_DB_PATH")
        os.environ["TASKCOIN_DB_PATH"] = self._db.name
        self.app = miniapp_app.create_mini_app()

        @self.app.post("/__echo")
        def _echo():
            return {"bytes": len(request.get_data())}

    def tearDown(self):
        os.unlink(self._db.name)
        if self._old_env is None:
            os.environ.pop("TASKCOIN_DB_PATH", None)
        else:
            os.environ["TASKCOIN_DB_PATH"] = self._old_env

    def test_limit_is_installed(self):
        self.assertEqual(
            self.app.config.get("MAX_CONTENT_LENGTH"),
            app_security.MAX_CONTENT_LENGTH,
        )
        self.assertEqual(app_security.MAX_CONTENT_LENGTH, 8 * 1024 * 1024)

    def test_limit_covers_the_largest_legitimate_upload(self):
        # The storage layer caps one image at 5 MiB; the HTTP cap must
        # leave room for multipart framing without being unbounded.
        self.assertGreater(
            app_security.MAX_CONTENT_LENGTH, deposit_proof_storage.MAX_IMAGE_BYTES
        )

    def test_small_body_is_accepted(self):
        response = self.app.test_client().post("/__echo", data=b"x" * 16)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["bytes"], 16)

    def test_oversized_body_returns_json_413(self):
        payload = b"x" * (app_security.MAX_CONTENT_LENGTH + 1)
        response = self.app.test_client().post("/__echo", data=payload)
        self.assertEqual(response.status_code, 413)
        body = response.get_json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "request_too_large")
        self.assertEqual(body["max_bytes"], app_security.MAX_CONTENT_LENGTH)

    def test_installing_twice_does_not_stack_handlers(self):
        app = miniapp_app.create_mini_app()
        before = len(app.after_request_funcs.get(None, []))
        app_security.install_security_headers(app)
        app_security.install_security_headers(app)
        self.assertEqual(len(app.after_request_funcs.get(None, [])), before)


class FilePermissionTests(unittest.TestCase):
    """M3 — user data on disk is owner-only."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()

    def tearDown(self):
        import shutil

        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_database_file_is_owner_only(self):
        path = os.path.join(self._tmp, "taskcoin.db")
        db.init_db(path)
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_transaction_path_hardens_too(self):
        path = os.path.join(self._tmp, "tx.db")
        db.init_db(path)
        os.chmod(path, 0o644)
        with db.transaction(path) as conn:
            conn.execute("SELECT 1")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_task_proof_directory_and_file_are_owner_only(self):
        root = os.path.join(self._tmp, "task_proofs")
        with mock.patch.dict(os.environ, {"TASK_PROOF_STORAGE_DIR": root}):
            key = task_proof_storage.save_image(
                b"\x89PNG\r\n\x1a\n", proof_id="a" * 32, ext="png"
            )
            self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o700)
            stored = os.path.join(root, key)
            self.assertEqual(stat.S_IMODE(os.stat(stored).st_mode), 0o600)

    def test_deposit_proof_directory_and_file_are_owner_only(self):
        root = os.path.join(self._tmp, "deposit_proofs")
        with mock.patch.dict(os.environ, {"DEPOSIT_PROOF_STORAGE_DIR": root}):
            key = deposit_proof_storage.save_image(
                b"\x89PNG\r\n\x1a\n", proof_id="b" * 32, ext="png"
            )
            self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o700)
            stored = os.path.join(root, key)
            self.assertEqual(stat.S_IMODE(os.stat(stored).st_mode), 0o600)

    def test_helpers_are_fail_soft(self):
        # A missing path must never raise — the service keeps serving.
        self.assertFalse(
            file_permissions.restrict_file_permissions(
                os.path.join(self._tmp, "nope.db")
            )
        )
        self.assertFalse(
            file_permissions.restrict_dir_permissions(
                os.path.join(self._tmp, "nope")
            )
        )

    def test_in_memory_database_is_ignored(self):
        self.assertFalse(file_permissions.restrict_file_permissions(":memory:"))


if __name__ == "__main__":
    unittest.main()
