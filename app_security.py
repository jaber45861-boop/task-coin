"""HTTP defence-in-depth for the Mini App Flask applications.

Protections every response of the Mini App (the static shell *and* the
JSON API) gets, applied in one place so a future blueprint cannot
forget them:

1. **Security response headers** — a strict Content-Security-Policy
   (defence in depth behind the client-side escaping), ``nosniff``,
   ``no-referrer`` and a locked-down ``Permissions-Policy``.
2. **A bounded request body** (``MAX_CONTENT_LENGTH``) — the proof upload
   endpoints read multipart files into memory, and without a cap a single
   large request can exhaust the worker pool.
3. **No query-string credentials in the request log** — the Werkzeug
   server logs full request lines, and the Adsun Reward URL carries its
   shared secret in the query (``serve_miniapp.py`` uses that server).

Deliberate omissions, with reasons:

* ``X-Frame-Options`` is **not** sent: the Mini App must be frameable by
  the Telegram Web client.  ``frame-ancestors`` in the CSP is the modern
  equivalent and is honoured by every browser that still supports
  ``X-Frame-Options`` semantics, so nothing is lost by leaving the
  legacy header out (sending ``SAMEORIGIN`` would break Telegram Web).
* ``Cross-Origin-Opener-Policy`` / ``Cross-Origin-Resource-Policy`` are
  not sent either: both would sever the ``postMessage`` channel the
  Telegram WebApp SDK uses to talk to its host window.
"""

from __future__ import annotations

import logging
import re

from flask import Flask, jsonify, request

logger = logging.getLogger(__name__)

#: Largest request body the API will read.  The biggest legitimate body
#: is one proof image (capped at 5 MiB by the storage layer) plus
#: multipart framing — 8 MiB leaves head-room without allowing abuse.
MAX_CONTENT_LENGTH = 8 * 1024 * 1024

#: Origins allowed to embed the Mini App.  Telegram Web hosts it in an
#: iframe; the native clients use a WebView where ``frame-ancestors``
#: does not apply.
FRAME_ANCESTORS = (
    "https://web.telegram.org",
    "https://telegram.org",
    "https://*.telegram.org",
)

CSP_POLICY = "; ".join(
    (
        "default-src 'self'",
        # The Telegram WebApp SDK is the only third-party script.
        "script-src 'self' https://telegram.org",
        # Inline *styles* are used by the renderers (element.style), and
        # 'unsafe-inline' for styles carries no script-execution risk.
        "style-src 'self' 'unsafe-inline'",
        # avatars/thumbnails come from Telegram's CDN over https.
        "img-src 'self' data: blob: https:",
        "font-src 'self' data:",
        "connect-src 'self' https://telegram.org",
        "media-src 'self' blob:",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors " + " ".join(FRAME_ANCESTORS),
    )
)

#: Headers applied to every response, in order.
SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Content-Security-Policy", CSP_POLICY),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()"),
    ("X-Permitted-Cross-Domain-Policies", "none"),
)

_API_PREFIX = "/api/"

#: Query parameters that are credentials: the Adsun reward secret
#: (``key``/``secret``) and the ``initData`` query fallback.
_SECRET_QUERY = re.compile(
    r"([?&](?:key|secret|initData)=)[^&\s\"\x1b]+", re.IGNORECASE
)


class _RedactQuerySecrets(logging.Filter):
    """Mask credential query values before a request line is logged."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _SECRET_QUERY.sub(r"\1[redacted]", arg)
                if isinstance(arg, str) else arg
                for arg in record.args
            )
        if isinstance(record.msg, str):
            record.msg = _SECRET_QUERY.sub(r"\1[redacted]", record.msg)
        return True


_REDACT_QUERY_SECRETS = _RedactQuerySecrets()


def _is_api_path(path: str) -> bool:
    return path == "/api" or path.startswith(_API_PREFIX)


def install_security_headers(app: Flask) -> Flask:
    """Attach headers, the body-size cap and the JSON 413 handler.

    Idempotent: a factory may return the same ``Flask`` object more than
    once (tests do), and re-installing must not stack handlers.
    """
    if getattr(app, "_taskcoin_security_installed", False):
        return app

    # ``setdefault`` would never fire: Flask's default config already
    # defines ``MAX_CONTENT_LENGTH`` (as ``None`` = unbounded).
    if app.config.get("MAX_CONTENT_LENGTH") is None:
        app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH

    # addFilter ignores a filter that is already attached.
    logging.getLogger("werkzeug").addFilter(_REDACT_QUERY_SECRETS)

    @app.after_request
    def _security_headers(response):  # noqa: ANN001 - Flask hook signature
        for name, value in SECURITY_HEADERS:
            # setdefault: a route that deliberately sets its own value wins.
            if name not in response.headers:
                response.headers[name] = value
        if _is_api_path(request.path) and "Cache-Control" not in response.headers:
            # initData-authenticated payloads must never sit in a shared
            # cache or the browser history cache.
            response.headers["Cache-Control"] = "no-store"
        return response

    from werkzeug.exceptions import RequestEntityTooLarge

    @app.errorhandler(RequestEntityTooLarge)
    def _request_too_large(error):  # noqa: ANN001 - Flask handler signature
        logger.info(
            "Rejected oversized request body: path=%s limit=%d bytes",
            request.path,
            app.config.get("MAX_CONTENT_LENGTH"),
        )
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "request_too_large",
                    "max_bytes": app.config.get("MAX_CONTENT_LENGTH"),
                }
            ),
            413,
        )

    app._taskcoin_security_installed = True  # type: ignore[attr-defined]
    return app
