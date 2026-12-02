"""Research Lab's provider for core's registration seams.

Core never imports this app. Once Kiro Crew no longer ships the built-in, it loads
this module from the adopted tree in every process, under pin trust, and calls
:func:`register` with a registry that accepts a registration under this app's own
id alone (``backend.seams:register``, app-kit-platform.md § 30). A registration
stays for the life of the gateway process, so it keeps answering after the app is
switched off, as the built-in's did. The app's own hooks do not register: they
hold no registry, and a private one is not reached.
"""

from __future__ import annotations

from typing import Any

from .session_keys import AUTO_RESEARCH_APP, is_owned_research_slot


class StoppedLoopTombstone:
    """Core's ``StoppedLoopTombstone`` provider, from ``session_keys.py``.

    The watchdog reads the tombstone a stopped campaign worker leaves to tell a
    deliberate finish from an unreachable session. Only a worker-slot key, under
    either spelling (``auto-research-<cid>`` or the built-in's ``research-<cid>``),
    whose persisted provenance is this app keeps one.
    """

    def keeps_stopped_loop(self, slot_key: str, app_id: str) -> bool:
        return is_owned_research_slot(slot_key, app_id)


def register(registry: Any = None) -> list[str]:
    """Register every provider through *registry*; what could not be registered.

    *registry* is the one core hands the adopted tree: it serves the ``SEAM_*``
    names and ``register(seam, app_id, provider)`` for this app's id. With none,
    nothing is registered and the answer says so.
    """
    if registry is None:
        return ["stopped_loop_tombstone: no seams registry was handed to the app"]
    seam = getattr(registry, "SEAM_STOPPED_LOOP_TOMBSTONE", None)
    register_fn = getattr(registry, "register", None)
    if not isinstance(seam, str) or not callable(register_fn):
        return ["stopped_loop_tombstone: the registry does not serve that seam"]
    try:
        register_fn(seam, AUTO_RESEARCH_APP, StoppedLoopTombstone())
    except ValueError as exc:
        return [f"stopped_loop_tombstone: {exc}"]
    return []
