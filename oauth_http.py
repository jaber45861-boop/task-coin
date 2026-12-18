"""
Shared OAuth HTTP helpers (Social Accounts — Phase 3)
=====================================================

Small urllib seams for the NEW provider adapters (X / TikTok / Meta).
``youtube_oauth`` keeps its own private seams (test compatibility) —
this module is only imported by the Phase 3 adapters.

Design rules (same as the YouTube seams):
- explicit timeouts, no session state, no retries that could double
  a token request
- errors surface ONLY an HTTP status and a provider error CODE —
  never a response body that could carry token material
- the functions are module-level so tests can monkeypatch them per
  provider module (``monkeypatch.setattr(x_oauth, "_http_get_json",
  fake)`` style) — each adapter re-exports them under its own
  module namespace
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

HTTP_TIMEOUT_SECONDS = 15


def http_post_form(url: str, fields: dict) -> tuple[int, dict]:
    """POST ``application/x-www-form-urlencoded``; → (status, json)."""
    data = urllib.parse.urlencode(fields).encode("utf-8")
    request_obj = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    return _open(request_obj)


def http_get_json(url: str, headers: dict | None = None) -> tuple[int, dict]:
    """GET JSON; → (status, json)."""
    request_obj = urllib.request.Request(
        url, headers=headers or {}, method="GET"
    )
    return _open(request_obj)


def http_delete(url: str, headers: dict | None = None) -> tuple[int, dict]:
    """DELETE; → (status, json)."""
    request_obj = urllib.request.Request(
        url, headers=headers or {}, method="DELETE"
    )
    return _open(request_obj)


def _open(request_obj: urllib.request.Request) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(
            request_obj, timeout=HTTP_TIMEOUT_SECONDS
        ) as response:
            status = response.getcode()
            raw = response.read()
    except urllib.error.HTTPError as exc:  # 4xx/5xx with a body
        status = exc.code
        raw = exc.read() or b""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Network failure: caller maps it to its own error type; the
        # message carries only the system reason (no secrets enter).
        return 0, {"error": "network", "reason": str(exc.reason)
                   if isinstance(exc, urllib.error.URLError) else str(exc)}
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    return status, body


def oauth_error_code(body: dict) -> str:
    """Extract a bounded provider error CODE (never the raw body)."""
    for key in ("error", "error_code", "code"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return value[:64]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(int(value))[:64]
    return "unexpected_response"
