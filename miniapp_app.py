"""
Mini App Flask Application (single source of truth)
===================================================

The ONE place where the Mini App WSGI application is built.

Why this module exists
----------------------
The project has two *entry points* but must have exactly one *application*:

- ``bot.py`` — the production single-entry process (WispByte runs only
  ``python bot.py``): it serves this application with Waitress on
  ``0.0.0.0:$PORT`` and runs Telegram polling in a background thread.
- ``serve_miniapp.py`` — a standalone/dev server for the same application
  (static files + the same API blueprints).

Before this module existed both files registered the blueprints and the
static routes themselves, so a route added to one was silently missing
from the other.  Now both consume :func:`create_mini_app` and the
difference between them is only *how* the app is served.

Boundaries
----------
- No business logic and no SQL here: this module only registers the
  existing blueprints (tasks, withdrawals, deposits, social accounts) and
  serves ``miniapp/`` as static files.
- Identity is still verified per request by each blueprint's own
  ``_authenticate`` (Telegram initData); the app object adds no auth and
  removes none.
"""

from __future__ import annotations

import os

from flask import Flask, send_from_directory

import app_security

# Absolute path of the static Mini App root (index.html + css/ + js/).
MINIAPP_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "miniapp"
)


def create_mini_app() -> Flask:
    """Build the Mini App Flask application (static files + API routes).

    Registered blueprints are the production ones:

    - ``tasks_bp``      — task catalog, start, submit, proof evidence
    - ``withdrawal_bp`` — withdrawal methods + create
    - ``deposit_bp``    — deposit methods, intent, payment proof
    - ``social_bp``     — YouTube OAuth linking + linked accounts
    - ``adsun_bp``      — rewarded-ad request + Adsun Reward URL
    - ``market_bp``     — MARKET rewards, daily bonus, airdrop, ad callbacks
    """
    # Imported lazily so importing this module never pulls the whole
    # route stack (and its dependencies) into a caller that only needs
    # the static-file app.
    from adsun_routes import adsun_bp
    from market_routes import market_bp
    from deposit_routes import deposit_bp
    from social_routes import social_bp
    from task_routes import tasks_bp
    from withdrawal_routes import withdrawal_bp

    mini_app = Flask(__name__)
    # Security response headers + a bounded request body (see
    # app_security).  Applied to the single production application, so
    # every entry point that serves it inherits both.
    app_security.install_security_headers(mini_app)
    mini_app.register_blueprint(tasks_bp)
    mini_app.register_blueprint(withdrawal_bp)
    mini_app.register_blueprint(deposit_bp)
    mini_app.register_blueprint(social_bp)
    mini_app.register_blueprint(adsun_bp)
    mini_app.register_blueprint(market_bp)

    @mini_app.route("/")
    def mini_app_index():
        """Serve the Mini App entry point."""
        return send_from_directory(MINIAPP_DIR, "index.html")

    @mini_app.route("/<path:path>")
    def mini_app_static(path):
        """Serve static assets (CSS, JS, images, etc.)."""
        return send_from_directory(MINIAPP_DIR, path)

    @mini_app.get("/healthz")
    def mini_app_health():
        """Liveness probe: the process is up and serving.

        Deliberately trivial — it reads no database, no rate provider and
        no Telegram state, so a platform health check can never be used to
        infer business state.
        """
        return {"ok": True}, 200

    return mini_app
