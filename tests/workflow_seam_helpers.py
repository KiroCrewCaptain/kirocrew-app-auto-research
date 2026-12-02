"""A stand-in for the gateway's ``ctx.workflows`` (App Kit level 35), for the app's tests.

Workflow mode reaches its runs only through the seam on the bound context
(``backend._host.workflows``). ``bind_workflows`` puts a fake there, built from the
service-shaped callables a test describes (``start``, ``result``, ``cancel``), and
answering the way the seam does: every call answers an object with ``run_id``,
``refused`` and ``error`` (and ``snapshot`` or ``cancelled``), never a bare dict, and
a run the gateway would not answer for carries no snapshot.
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import Any, Callable


async def _settled(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class FakeWorkflows:
    """``ctx.workflows`` over a test's callables; ``runs`` records each start."""

    def __init__(
        self,
        *,
        start: Callable[..., Any] | None = None,
        result: Callable[[str], Any] | None = None,
        cancel: Callable[[str], Any] | None = None,
    ) -> None:
        self._start = start
        self._result = result
        self._cancel = cancel
        self.runs: list[tuple[str, dict[str, Any]]] = []

    async def run(self, workflow: str, *, args: Any = None, name: str = "") -> Any:
        self.runs.append((workflow, {"args": args, "name": name}))
        if self._start is None:
            return SimpleNamespace(run_id="", workflow=workflow, refused="service_unavailable", error="")
        answer = await _settled(self._start(workflow, name=name, args=args))
        run_id = answer.get("run_id", "") if isinstance(answer, dict) else ""
        return SimpleNamespace(
            run_id=run_id or "",
            workflow=workflow,
            refused="" if run_id else "start_failed",
            error="",
        )

    async def result(self, run_id: str) -> Any:
        if self._result is None:
            return SimpleNamespace(run_id=run_id, snapshot=None, refused="run_not_found", error="")
        # The gateway reads the run and redacts it off the caller's path; a test's
        # callable may block, so it runs in a worker as the old service read did.
        snapshot = await _settled(await asyncio.to_thread(self._result, run_id))
        answered = isinstance(snapshot, dict)
        return SimpleNamespace(
            run_id=run_id,
            snapshot=snapshot if answered else None,
            refused="" if answered else "run_not_found",
            error="",
        )

    async def cancel(self, run_id: str) -> Any:
        cancelled = False
        if self._cancel is not None:
            cancelled = bool(await _settled(self._cancel(run_id)))
        return SimpleNamespace(run_id=run_id, cancelled=cancelled, refused="", error="")


def bind_workflows(**service: Any) -> FakeWorkflows:
    """Put a :class:`FakeWorkflows` on the context the autouse ``bound_ctx`` bound."""
    from backend import _host

    ctx = _host.bound()
    assert ctx is not None, "the autouse bound_ctx fixture binds a context for every test"
    fake = FakeWorkflows(**service)
    ctx.workflows = fake
    return fake
