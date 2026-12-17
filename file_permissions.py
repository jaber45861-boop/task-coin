"""Filesystem permission hardening (POSIX only, fail-soft).

The database and the on-disk proof uploads are the two places where
Task Coin persists data that must not be world-readable:

* ``task_coin.db`` holds user rows **and** the Fernet-encrypted OAuth
  tokens.  With the default umask (``022``) SQLite creates it ``0644``,
  so any other local account could read it.
* the proof upload directories hold customer screenshots.

These helpers tighten the mode after the file/directory exists.  All of
them are best-effort: a platform that does not support ``chmod`` (for
example Windows or a read-only mounted volume) must never take the
service down, so failures are logged at DEBUG and swallowed.

The functions are intentionally free of Flask/third-party imports so
``db.py`` can use them without pulling in the web stack.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

# Owner-only for files that carry user data: ``-rw-------``
FILE_MODE = 0o600
# Owner-only for directories that carry uploads: ``drwx------``
DIR_MODE = 0o700


def _posix() -> bool:
    return os.name == "posix"


def _apply(path, mode: int, kind: str) -> bool:
    """chmod ``path`` to ``mode``; never raises.

    Returns True when the mode was applied (or already correct) and
    False when the platform/file refused it.
    """
    if not _posix():
        return False
    try:
        target = os.fspath(path)
    except TypeError:  # pragma: no cover - defensive
        return False
    if not target or target == ":memory:" or target.startswith("file:"):
        return False
    try:
        current = os.stat(target).st_mode & 0o777
        if current != mode:
            os.chmod(target, mode)
        return True
    except OSError as exc:
        logger.debug("could not restrict %s permissions on %s: %s", kind, target, exc)
        return False


def restrict_file_permissions(path, mode: int = FILE_MODE) -> bool:
    """Restrict one existing file (default ``0o600``)."""
    return _apply(path, mode, "file")


def restrict_dir_permissions(path, mode: int = DIR_MODE) -> bool:
    """Restrict one existing directory (default ``0o700``)."""
    return _apply(path, mode, "directory")
