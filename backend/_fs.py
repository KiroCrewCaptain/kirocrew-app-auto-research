"""File helpers for the campaign store and directory, through the backend SDK.

Campaign files hold research findings, so they are created owner-only. Every
helper here is the gateway's own, reached through the public backend SDK
(``_host.sdk``): it refuses to act through a symlinked directory inside the data
home, publishes a new database file owner-only and retries the Windows
sharing-violation window. A gateway without the SDK name refuses the operation
(:class:`_host.HostCapabilityMissing`); nothing here restates a security control.

Two helpers carry no policy and are the app's own: switching the campaigns
database into WAL mode, and the names of the files SQLite keeps beside it.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import _host

#: The files SQLite keeps beside a database (SQLite's own names).
SQLITE_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")

_FILE_MODE = 0o600


def mkdirs_owner_only(path: str | os.PathLike[str]) -> None:
    """``mkdir -p`` where every directory it creates is ``0700`` (SDK level 22)."""
    _host.require_sdk("mkdirs_owner_only")(path)


def ensure_directory(path: str | os.PathLike[str]) -> None:
    """``mkdir -p``, owner-only inside the data home (SDK ``ensure_owner_only_dir``)."""
    _host.require_sdk("ensure_owner_only_dir")(path)


def write_text_owner_only_in_home(path: str | os.PathLike[str], text: str) -> None:
    """Write UTF-8 *text* to *path* in place, ``0600`` from creation inside the data home.

    The SDK's ``owner_only_opener_for`` (level 22): inside the data home a new file
    is born owner-only and a link at the final name raises ``OSError``; anywhere
    else the file is opened as a plain ``open`` would. A missing parent is never
    created: the caller's directory may have been deleted concurrently, and that
    deletion must keep winning.
    """
    opener = _host.require_sdk("owner_only_opener_for")(path)
    with open(path, "w", encoding="utf-8", opener=opener) as handle:
        handle.write(text)


def prepare_owner_only_sqlite(db_path: str | os.PathLike[str]) -> None:
    """Make sure SQLite opens *db_path* as an owner-only file (SDK level 22)."""
    _host.require_sdk("prepare_owner_only_sqlite")(db_path)


def enable_wal(conn: sqlite3.Connection, *, timeout_secs: float) -> str:
    """Put *conn*'s database in WAL mode, retrying a lock conflict until *timeout_secs*."""
    row = conn.execute("PRAGMA journal_mode").fetchone()
    if row is not None and str(row[0]).lower() == "wal":
        return "wal"
    deadline = time.monotonic() + timeout_secs
    wait = 0.05
    while True:
        try:
            row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if "locked" not in str(exc).lower() or remaining <= 0:
                raise
            time.sleep(min(wait, remaining))
            wait = min(wait * 2, 1.0)
            continue
        return str(row[0]).lower() if row is not None else "wal"


def atomic_write(path: Path | str, content: str, *, owner_only: bool = False) -> None:
    """Replace *path* with UTF-8 *content* through a uniquely named temp file (SDK).

    The unique name keeps two writers of one file from sharing a staging file, and
    the gateway's helper retries the rename through the Windows sharing-violation
    window. *owner_only* gives the new file ``0600``.
    """
    write = _host.require_sdk("atomic_write")
    if owner_only:
        write(path, content, mode=_FILE_MODE)
    else:
        write(path, content)


def read_json_or(path: Path | str, default: Any, *, logger: logging.Logger, what: str) -> Any:
    """``json.loads`` a small file, or *default* (SDK level 22).

    Silent when absent or malformed, one warning (no path, no content) on any other
    read failure. A gateway without the SDK name answers *default* with a warning,
    the answer a read fault already gets.
    """
    try:
        read = _host.require_sdk("read_json_or")
    except _host.HostCapabilityMissing:
        logger.warning("%s read degraded (no host reader); using the default", what)
        return default
    return read(path, default, logger=logger, what=what)
