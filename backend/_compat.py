"""Small platform helpers the built-in took from the gateway's ``platform_compat``.

The link checks are restated because they are a few lines each and carry no
policy of their own; the clock is the backend SDK's ``awake_now`` (level 22),
else ``time.monotonic``. Bound in ``campaign/watchdog.py`` as
``platform_compat``, the built-in's name, so a test that stands in for the clock
patches it the same way.
"""

from __future__ import annotations

import os
import time

from . import _host

_isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+


def _is_junction(path: str | os.PathLike) -> bool:
    if _isjunction is None:
        return False
    try:
        return bool(_isjunction(path))
    except (OSError, ValueError):
        return False


def is_link_or_junction(path: str | os.PathLike) -> bool:
    """True if *path* is a symlink OR (on Windows) a directory junction.

    ``os.path.islink`` is False for a junction, so a caller that only checked it
    would treat a junction as a real directory and remove THROUGH it.
    """
    return os.path.islink(path) or _is_junction(path)


def unlink_link_or_junction(path: str | os.PathLike) -> None:
    """Remove a symlink or a directory junction without touching its target."""
    if os.path.islink(path):
        os.unlink(path)
        return
    if _is_junction(path):
        os.rmdir(path)
        return
    os.unlink(path)


def awake_now() -> float:
    """Seconds on a clock that stands still while the host sleeps (SDK), else monotonic."""
    try:
        clock = _host.require_sdk("awake_now")
    except _host.HostCapabilityMissing:
        return time.monotonic()
    return float(clock())
