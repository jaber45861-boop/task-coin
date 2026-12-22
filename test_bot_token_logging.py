"""
The Telegram bot token never reaches the log
============================================

``bot.py`` logs at INFO, and two paths wrote the token there:

* ``httpx``, under python-telegram-bot, logs every request URL at INFO,
  and Bot API URLs are ``/bot<token>/<method>``;
* a rejected token makes python-telegram-bot raise ``InvalidToken`` with
  the token in its message, which was logged with a traceback.

Each test runs the production lifecycle (``bot._run_telegram_bot``) in a
fresh interpreter, so the logging setup is exactly the one ``bot.py``
installs, and checks everything that process printed.  The Bot API is a
local fake and the token is made up.

Run:
    python -m pytest test_bot_token_logging.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SECRET_PART = "made-up-token-for-the-log-test"
TOKEN = f"123456:{SECRET_PART}"

# Run bot.py's Telegram lifecycle.  Nothing here waits for a fixed time:
# the bot stops once it has answered the incoming message, or at the first
# error python-telegram-bot logs; a rejected token ends it by itself.
_RUN_BOT = """
import logging, sys, threading
import bot
from telegram.ext import ApplicationBuilder, MessageHandler, filters

base_url, token = sys.argv[1], sys.argv[2]
application = ApplicationBuilder().token(token).base_url(base_url).build()
stop = threading.Event()


async def reply_and_stop(update, context):
    await update.message.reply_text("hello")
    stop.set()


class StopOnError(logging.Handler):
    def emit(self, record):
        stop.set()


application.add_handler(MessageHandler(filters.ALL, reply_and_stop))
logging.getLogger("telegram").addHandler(StopOnError(logging.ERROR))
thread = threading.Thread(
    target=bot._run_telegram_bot, args=(application, stop)
)
thread.start()
thread.join(timeout=60)  # safety net only
stop.set()
thread.join(timeout=30)
"""

_CHAT = {"id": 1, "type": "private"}
_MESSAGE = {"message_id": 1, "date": 1700000000, "chat": _CHAT, "text": "hi"}
_UPDATE = {
    "update_id": 1,
    "message": {
        **_MESSAGE, "from": {"id": 1, "is_bot": False, "first_name": "u"},
    },
}
_RESULTS = {
    "getMe": {"id": 1, "is_bot": True, "first_name": "t", "username": "t_bot"},
    "sendMessage": _MESSAGE,
}


class _FakeBotApi(BaseHTTPRequestHandler):

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.paths.append(self.path)
        method = self.path.rsplit("/", 1)[-1]
        status = self.server.reject.get(method, 200)
        if status == 200:
            result = _RESULTS.get(method, True)
            if method == "getUpdates":
                result, self.server.updates = self.server.updates, []
                if not result:
                    time.sleep(0.05)  # an idle long poll
            payload = {"ok": True, "result": result}
        else:
            payload = {"ok": False, "error_code": status,
                       "description": "Unauthorized"}
        body = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            pass  # the stopping bot dropped its long poll

    def log_message(self, *args):
        pass


@pytest.fixture
def bot_api():
    """A local stand-in for api.telegram.org.

    ``reject`` maps a method name to the status it is refused with.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeBotApi)
    server.paths, server.reject, server.updates = [], {}, [_UPDATE]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=10)


def _run_bot(server, tmp_path) -> str:
    """Everything a bot process printed while running against *server*."""
    env = dict(
        os.environ,
        TASKCOIN_DB_PATH=str(tmp_path / "bot.db"),
        NO_PROXY="127.0.0.1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONIOENCODING="utf-8",
    )
    base_url = f"http://127.0.0.1:{server.server_port}/bot"
    result = subprocess.run(
        [sys.executable, "-c", _RUN_BOT, base_url, TOKEN],
        cwd=Path(__file__).parent, env=env, capture_output=True,
        encoding="utf-8", timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


def test_api_calls_do_not_log_the_token(bot_api, tmp_path):
    output = _run_bot(bot_api, tmp_path)

    # The bot received a message and answered it, and every call
    # carried the token in its URL.
    methods = {path.rsplit("/", 1)[-1] for path in bot_api.paths}
    assert {"getMe", "deleteWebhook", "getUpdates", "sendMessage"} <= methods
    assert all(path.startswith(f"/bot{TOKEN}/") for path in bot_api.paths)
    assert "Telegram bot polling started" in output  # INFO still logged
    assert " - ERROR - " not in output
    assert SECRET_PART not in output


@pytest.mark.parametrize("status", [401, 404])
def test_a_token_rejected_at_startup_is_not_logged(
    bot_api, tmp_path, status
):
    bot_api.reject["getMe"] = status
    output = _run_bot(bot_api, tmp_path)

    assert bot_api.paths == [f"/bot{TOKEN}/getMe"]
    assert "Telegram rejected the bot token" in output
    assert "Traceback" not in output
    assert SECRET_PART not in output


def test_a_token_revoked_while_polling_is_not_logged(bot_api, tmp_path):
    """What a running bot sees after the token is revoked in BotFather."""
    bot_api.reject["getUpdates"] = 401
    output = _run_bot(bot_api, tmp_path)

    assert f"/bot{TOKEN}/getUpdates" in bot_api.paths
    assert "Unauthorized" in output  # the failure itself is still logged
    assert SECRET_PART not in output
