"""Process-wide state the three hook entry points share.

The gateway loads each ``backend.hooks`` entry (``routes``, ``on_startup``,
``on_shutdown``) with its own execution of ``handlers.py``, so a module-level
name there is a different object for each hook: a task ``on_startup`` stored in
``handlers`` would be invisible to ``on_shutdown``. Sibling modules are imported
once and shared, so the state lives here and ``handlers`` forwards its historic
name to it (``handlers._watchdog_task``).
"""

from __future__ import annotations

import asyncio

#: The watchdog task ``on_startup`` started, or ``None``.
_watchdog_task: asyncio.Task | None = None
