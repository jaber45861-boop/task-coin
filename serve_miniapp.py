"""
Mini App Web Server (standalone entry point)
============================================

Serves the SAME Mini App application as the production single-entry
process, but without Telegram polling.  Useful for local development, for
static previews and for platforms that run a dedicated web process.

Usage:
    python serve_miniapp.py

The server:
- Reads PORT from environment (default: 5000)
- Listens on 0.0.0.0 (required by WispByte)
- Serves miniapp/ (index.html + css/ + js/) and the API blueprints
- Initializes the database schema, so a fresh database is usable instead
  of failing with "no such table" on the first request

The Flask application itself is built by ``miniapp_app.create_mini_app``
— the ONE definition shared with ``bot.py``.  This file only decides HOW
to serve it, so no route, blueprint or static path is duplicated here.

Production note: WispByte starts the project with ``python bot.py`` only.
That single-entry process serves this same app with Waitress and runs the
Telegram bot; the Procfile therefore points at ``bot.py`` as well.
"""

import os

from miniapp_app import MINIAPP_DIR, create_mini_app  # noqa: F401  (MINIAPP_DIR re-exported)

import db

app = create_mini_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    host = "0.0.0.0"

    # The web process may run without bot.py: make sure the schema exists
    # before serving the first request (init_db is idempotent).
    db.init_db()

    # Settle execution reservations whose 30-minute deadline passed
    # while the service was down (same startup sweep as bot.py — the
    # web process may be the only one running).
    import task_capacity
    try:
        swept = task_capacity.sweep_expired_reservations()
        if swept:
            print(
                f"Startup reservation sweep released "
                f"{swept} expired start(s)"
            )
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Startup reservation sweep failed"
        )

    print(f"Starting Mini App server on {host}:{port}")
    # The web process also runs the automatic rate refresh so EGP
    # deposits keep working when this server runs without bot.py
    # (start() is idempotent; a provider outage fails closed in
    # rate_store.get_current_quote — never a stale trusted quote).
    import rate_worker
    rate_worker.start()
    # Keep the persisted timeout state current while the web server
    # runs: the periodic sweeper (single-copy — in-process tick lock
    # plus a cross-process flock shared with bot.py) flips cycles
    # whose fixed 30-minute window closed, with no user request.
    task_capacity.start_sweeper()
    app.run(host=host, port=port, debug=False)
