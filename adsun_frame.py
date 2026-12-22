"""
The isolated document that hosts the official Adsun Mini App SDK
================================================================

The SDK is third-party code loaded from Adsun's server, so it never
runs inside the app page (which holds the signed Telegram initData).
``GET /api/adsun/frame`` serves this document instead, and two layers
keep it away from the app:

- the ``sandbox allow-scripts`` directive below (and the matching
  iframe attribute in ``miniapp/js/adsun.js``) gives it an opaque
  origin: no access to the app's DOM, storage, cookies or API
  responses, no popups, forms or top-level navigation;
- the app page passes the launch data WITHOUT ``hash``, so nothing the
  SDK receives can authenticate a request to our backend.

The only script allowed besides ``https://api.adsun.io`` is the inline
host script (``adsun_frame.js``), pinned by its SHA-256.  Ad creatives
come from arbitrary HTTPS hosts, hence the ``https:`` media/connect
sources — this policy applies to this document only; the app page's
CSP (``app_security.CSP_POLICY``) is unchanged.
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import app_security

#: Adsun's official SDK location (https://adsun.io/documentation/publisher/install-sdk).
SDK_URL = "https://api.adsun.io/sdk.js"
SDK_ORIGIN = "https://api.adsun.io"

HOST_SCRIPT = Path(__file__).with_name("adsun_frame.js").read_text(
    encoding="utf-8"
)

_SCRIPT_HASH = base64.b64encode(
    hashlib.sha256(HOST_SCRIPT.encode("utf-8")).digest()
).decode("ascii")

CSP = "; ".join(
    (
        "sandbox allow-scripts",
        "default-src 'none'",
        f"script-src {SDK_ORIGIN} 'sha256-{_SCRIPT_HASH}'",
        # The SDK styles its overlay with <style> and style attributes.
        "style-src 'unsafe-inline'",
        "img-src https: data:",
        "media-src https:",
        "connect-src https:",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'self' " + " ".join(app_security.FRAME_ANCESTORS),
    )
)

DOCUMENT = (
    "<!DOCTYPE html>\n"
    '<html lang="ar" dir="rtl">\n'
    "<head>\n"
    '<meta charset="UTF-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1.0, '
    'maximum-scale=1.0, user-scalable=no">\n'
    "<title>إعلان</title>\n"
    "<style>html,body{margin:0;height:100%;overflow:hidden;background:#000}"
    "</style>\n"
    "</head>\n"
    "<body>\n"
    f"<script>{HOST_SCRIPT}</script>\n"
    "</body>\n"
    "</html>\n"
)
