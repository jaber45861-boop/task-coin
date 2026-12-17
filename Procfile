# ONE entry point for every platform that reads a Procfile.
#
# bot.py already serves the Mini App HTTP on 0.0.0.0:$PORT (Waitress) and
# runs Telegram polling in a background thread from the same process, so a
# second `worker:` line would start a second, competing listener on the
# same port ("address already in use") — or silently serve a second copy
# of the API. WispByte's startup command is `python bot.py` as well, so
# the platform and the Procfile agree.
#
# To serve ONLY the web side locally (no Telegram polling), run
# `python serve_miniapp.py` by hand — never from this file.
web: python bot.py
