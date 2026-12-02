"""Every place Research Lab reaches into the Kiro Crew gateway, in one module.

An external app's Python runs inside the gateway process. Research Lab needs two
kinds of host surface, and both are public:

1. **The App Kit context** handed to its hooks (``ctx``): the data directory,
   outbound redaction (``ctx.scrub``), the audit log (``ctx.audit``), the app's
   own enabled switch (``ctx.lifecycle``, level 2), the gateway's aiohttp
   application (``ctx.http_app``, granted because the manifest declares routes),
   health reporting (``ctx.health``), the campaign worker's chat slot and its
   AutoNudge loop (``ctx.chat_slots``, ``permissions.chatSlots``), its bounded
   auto-approve grant (``ctx.auto_approve``, ``permissions.workerAutoApprove``),
   tool-less one-shot model calls (``ctx.turns``, ``permissions.agentTurns``), the
   dashboard's model list (``ctx.model_list``, level 26), the app token and the
   gateway origin for the two host routes the manifest declares
   (``ctx.app_token()``, ``ctx.gateway_origin()``, level 5, see ``_gateway_api``)
   and the app's own Dynamic Workflow runs (``ctx.workflows``, level 35). Each is
   read off the context with ``getattr`` and has a fallback that is never MORE
   permissive than the host: no scrubber masks every string, no audit sink logs
   locally, no lifecycle seam stands every campaign down, no chat slot seam
   launches no worker.

2. **The backend SDK**, ``kiro_crew.apps.backend_sdk`` (App Kit
   ``api-reference.md``, "Backend SDK"): the gateway's own owner-only file
   helpers, its atomic write and tolerant JSON read, its link check and its
   suspend-aware clock. Each is a delegate to the control the gateway itself
   enforces, so a check tightened later reaches the app with the wheel.

Two names come from App Kit level 37 and are feature-detected on the object the
seam returns, never assumed from a level: the AutoNudge view's ``update`` (pause,
pause with a verdict marker, revive) and the grant handle's ``holds``. Without
``update`` agent mode refuses to start; without ``holds`` a person's revoke of
the worker's grant is not detected (the app never grants the same slot again
either). :func:`capability_issues` names both.

:func:`sdk` resolves a backend SDK name when the importing module binds it, so a
test that patches the binding on the app's module still reaches it. Every SDK
name used here was published by App Kit level :data:`REQUIRED_SDK_LEVEL` at the
latest, and the package's own ``SDK_LEVEL`` is checked as well as each name: on
an older gateway the whole package reads as absent. When a name is missing,
:func:`sdk` returns a stand-in that REFUSES: calling it raises
:class:`HostCapabilityMissing`, so the operation that needed it stops instead of
running some other way.

Nothing else in ``backend/`` or ``workflows/`` names ``kiro_crew``
(``tests/test_no_host_imports.py`` pins that), and this module names one host
module, the backend SDK, lazily and by name through :func:`_host_attr`
(``importlib``), so a missing one never breaks the load.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("kirocrew.app.auto-research")

APP_NAME = "auto-research"

#: The public backend SDK package, the one host module this app names.
SDK = "kiro_crew.apps.backend_sdk"

#: The App Kit seam level that publishes every host name this app relies on.
#: Level 35 added ``ctx.workflows``; every other name used here is older
#: (``ctx.model_list`` and ``on_behalf_of`` on ``ctx.turns.run_oneshot`` are 26,
#: the chat slot ``status``, ``set_model`` and ``nudge_stop_reasons`` are 24, the
#: SDK's ``mkdirs_owner_only``, ``owner_only_opener_for``,
#: ``prepare_owner_only_sqlite``, ``read_json_or`` and ``awake_now`` are 22).
REQUIRED_SDK_LEVEL = 35

#: The level that added the two feature-detected names: the AutoNudge view's
#: ``update`` and the grant handle's ``holds``. Never compared with the host's
#: level; it names the level for the health report and the pin.
LOOP_CONTROL_SDK_LEVEL = 37

#: The level at which the gateway accepts this app's structural route records.
ROUTE_RECORDS_SDK_LEVEL = 1


# ── host resolution ─────────────────────────────────────────────────────────


def _host_attr(module: str, name: str) -> Any | None:
    """``module.name`` from the running gateway, or ``None`` when it has none.

    The one seam tests replace to model an older or stripped-down gateway. A name
    whose binding fails is not provided.
    """
    try:
        mod = importlib.import_module(module)
        return getattr(mod, name, None)
    except Exception:  # noqa: BLE001 - any import or binding failure means "not provided"
        return None


def sdk_package_level() -> int:
    """The backend SDK's own ``SDK_LEVEL``; 0 when the package is absent."""
    level = _host_attr(SDK, "SDK_LEVEL")
    return level if isinstance(level, int) and not isinstance(level, bool) else 0


def _sdk(name: str) -> Any | None:
    """One backend SDK name, or ``None`` when the package is absent or too old."""
    if sdk_package_level() < REQUIRED_SDK_LEVEL:
        return None
    return _host_attr(SDK, name)


class HostCapabilityMissing(ImportError):
    """The gateway does not provide a service this operation requires.

    An ``ImportError``, because it stands for a host name that could not be
    imported: a caller that guarded the lookup with ``except ImportError`` (or
    ``except Exception``) keeps its fail-closed branch.
    """


_missing_lock = threading.Lock()
#: Every host name a lookup could not resolve.
_missing: set[str] = set()


def _note_missing(qualified: str) -> None:
    with _missing_lock:
        first = qualified not in _missing
        _missing.add(qualified)
    if first:
        logger.warning("%s: the gateway does not provide %s", APP_NAME, qualified)


class Unavailable:
    """What :func:`sdk` binds for a host name the gateway does not provide.

    Calling it refuses with :class:`HostCapabilityMissing`, and it is falsy, so a
    caller that feature-detects (``if name:``) reads it as absent.
    """

    __slots__ = ("_qualified",)

    def __init__(self, qualified: str) -> None:
        object.__setattr__(self, "_qualified", qualified)

    def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
        raise HostCapabilityMissing(
            f"the Kiro Crew gateway does not provide {self._qualified}, which "
            f"{APP_NAME} needs for this operation"
        )

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"<unavailable host name {self._qualified}>"


def sdk(name: str) -> Any:
    """The backend SDK's *name*, or a stand-in that refuses every call."""
    value = _sdk(name)
    if value is not None:
        return value
    _note_missing(f"{SDK}.{name}")
    return Unavailable(f"{SDK}.{name}")


def require_sdk(name: str) -> Any:
    """The backend SDK's *name*; raise :class:`HostCapabilityMissing` when absent.

    For a name resolved at CALL time: the caller's own ``try``/``except`` is its
    fail-closed branch.
    """
    value = _sdk(name)
    if value is not None:
        return value
    _note_missing(f"{SDK}.{name}")
    raise HostCapabilityMissing(
        f"the Kiro Crew gateway does not provide {SDK}.{name}, which {APP_NAME} needs "
        "for this operation"
    )


def missing_names() -> list[str]:
    """Every host name a lookup could not resolve, sorted."""
    with _missing_lock:
        return sorted(_missing)


# ── route records ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Route:
    """One ``hooks.routes`` record, accepted structurally by the gateway.

    A level-1 ``RouteRegistry`` takes any record with a str ``method``, a str
    ``path`` (relative to ``/api/apps/auto-research``) and a callable
    ``handler(request, ctx)``.
    """

    method: str
    path: str
    handler: Callable[[Any, Any], Awaitable[Any]]


def sdk_level(ctx: Any) -> int:
    """The seam level the gateway reports; 0 for a gateway that predates the field."""
    level = getattr(ctx, "sdk_level", 0)
    return level if isinstance(level, int) and not isinstance(level, bool) else 0


# ── the bound app context ───────────────────────────────────────────────────

_ctx: Any | None = None
_ctx_lock = threading.Lock()


def bind(ctx: Any) -> None:
    """Remember the context the gateway handed to ``register_routes``.

    Campaign work reaches the context from places no request passes through
    (the watchdog task, worker threads reading findings), so it is held here. A
    later context replaces an earlier one: an update or a re-enable hands a
    fresh one.
    """
    global _ctx
    with _ctx_lock:
        _ctx = ctx


def unbind(ctx: Any | None = None) -> None:
    """Forget the bound context (only *ctx*, when given)."""
    global _ctx
    with _ctx_lock:
        if ctx is None or _ctx is ctx:
            _ctx = None


def bound() -> Any | None:
    with _ctx_lock:
        return _ctx


def _seam(name: str) -> Any | None:
    """``ctx.<name>`` of the bound context, or ``None`` below :data:`REQUIRED_SDK_LEVEL`."""
    ctx = bound()
    if ctx is None or sdk_level(ctx) < REQUIRED_SDK_LEVEL:
        return None
    return getattr(ctx, name, None)


def workflows() -> Any | None:
    """The bound context's ``ctx.workflows`` (App Kit level 35), or ``None``.

    The gateway runs the workflows this app ships and declares
    (``permissions.workflows``) as the app, and answers only for the runs it
    started. With no such seam, workflow mode cannot start: nothing here reaches
    the gateway's workflow service any other way.
    """
    return _seam("workflows")


def data_home() -> Path:
    """The Kiro Crew data home, read off the bound context's data directory.

    The gateway hands an app ``ctx.data_dir = <data home>/apps/<app>/data``. The
    built-in kept campaign workspaces under ``<data home>/workspace/research``,
    where the research agent is told to write, so that location is derived
    from the context rather than guessed. A context whose data directory does
    not have that shape is refused, never resolved to some other directory.
    """
    ctx = bound()
    data_dir = getattr(ctx, "data_dir", None)
    if data_dir is None:
        raise HostCapabilityMissing("no app context is bound")
    path = Path(data_dir)
    if path.name != "data" or path.parent.name != APP_NAME or path.parent.parent.name != "apps":
        raise HostCapabilityMissing(f"unexpected app data directory layout: {path}")
    return path.parent.parent.parent


def app_data_dir() -> Path:
    """``ctx.data_dir`` of the bound context (``<data home>/apps/auto-research/data``)."""
    ctx = bound()
    data_dir = getattr(ctx, "data_dir", None)
    if data_dir is None:
        raise HostCapabilityMissing("no app context is bound")
    return Path(data_dir)


# ── outbound redaction (ctx.scrub) ──────────────────────────────────────────


class ScrubUnavailable(RuntimeError):
    """No redaction is available, so the caller must withhold the text."""


def redaction_available() -> bool:
    ctx = bound()
    return callable(getattr(getattr(ctx, "scrub", None), "outbound", None))


def scrub_text(text: str) -> str:
    """*text* with credentials and exfiltration URLs removed by the host's policy.

    Raises :class:`ScrubUnavailable` when no context with a scrubber is bound or
    the scrubber fails; the caller masks the text instead of returning it.
    """
    ctx = bound()
    outbound = getattr(getattr(ctx, "scrub", None), "outbound", None)
    if not callable(outbound):
        raise ScrubUnavailable("no redaction seam")
    try:
        result = outbound(text)
    except Exception as exc:  # noqa: BLE001 - any failure withholds the text
        raise ScrubUnavailable(type(exc).__name__) from exc
    cleaned = getattr(result, "text", None)
    if not isinstance(cleaned, str):
        raise ScrubUnavailable("redaction returned no text")
    return cleaned


# ── audit (ctx.audit) ───────────────────────────────────────────────────────


class _AuditLog:
    """``log_api_access(...)`` over ``ctx.audit.record``, the built-in's SEL call shape.

    ``ctx.audit`` records ``app:auto-research`` as the caller and prefixes the
    operation with the app name. It takes no free-form fields, so the built-in's
    extra keywords (``parent=``, ``slug=``, ``source_id=``) are appended to
    ``resources`` as ``key=value`` pairs.
    """

    def __init__(self, sink: Any) -> None:
        self._sink = sink

    def log_api_access(
        self,
        *,
        caller: str = "",
        operation: str,
        outcome: str = "success",
        resources: str = "",
        **extra: Any,
    ) -> None:
        del caller  # the host sets the caller from the app's identity
        detail = " ".join(f"{key}={value}" for key, value in sorted(extra.items()))
        self._sink.record(
            operation, outcome, resources=f"{resources} {detail}".strip() if detail else resources
        )


def audit_log() -> _AuditLog:
    """The audit sink for the bound context; raises when the context has none."""
    sink = getattr(bound(), "audit", None)
    if not callable(getattr(sink, "record", None)):
        raise HostCapabilityMissing("no audit seam")
    return _AuditLog(sink)


# ── the app's own switch (ctx.lifecycle) ────────────────────────────────────


def _lifecycle_is_enabled(ctx: Any) -> Callable[[], Any] | None:
    """``ctx.lifecycle.is_enabled`` (App Kit level 2), or ``None`` when *ctx* has none."""
    is_enabled = getattr(getattr(ctx, "lifecycle", None), "is_enabled", None)
    return is_enabled if callable(is_enabled) else None


def is_app_enabled(name: str) -> bool:
    """The app's own enabled switch, read through ``ctx.lifecycle.is_enabled()``. Blocking.

    ``False`` (stand down) when the bound context has no lifecycle seam, and for
    any *name* but this app's: the seam answers for the context's own app only.
    """
    if name != APP_NAME:
        return False
    is_enabled = _lifecycle_is_enabled(bound())
    if is_enabled is None:
        return False
    return bool(is_enabled())


# ── the campaign worker: chat slot, AutoNudge loop, grant ───────────────────


def chat_slots() -> Any | None:
    """``ctx.chat_slots`` (``permissions.chatSlots``), or ``None``."""
    return _seam("chat_slots")


def nudges(state: Any = None) -> Any | None:
    """The AutoNudge view of this app's own loops (``ctx.chat_slots.nudges``), or ``None``.

    ``None`` with no chat slot seam, and when AutoNudge is not running. The view
    lists only loops on live slots this app owns.
    """
    view = getattr(chat_slots(), "nudges", None)
    if not callable(view):
        return None
    return view(state)


def nudge_update(view: Any) -> Callable[..., Awaitable[Any]] | None:
    """The view's ``update`` (App Kit level 37), or ``None`` on an older host."""
    update = getattr(view, "update", None) if view is not None else None
    return update if callable(update) else None


def nudge_stop_reasons() -> dict[str, str]:
    """The stop reasons AutoNudge writes on a loop it stopped, by name; ``{}`` without the seam.

    ``stop_directive`` (the worker ended its own loop), ``session_start_failures``
    and ``consecutive_failures`` (the loop stood down after failing).
    """
    reasons = getattr(chat_slots(), "nudge_stop_reasons", None)
    if not callable(reasons):
        return {}
    try:
        answer = reasons()
    except Exception:  # noqa: BLE001 - a host that cannot say falls back to its literals
        logger.warning("Research Lab: the gateway could not name its AutoNudge stop reasons")
        return {}
    if not isinstance(answer, dict):
        return {}
    return {str(k): str(v) for k, v in answer.items() if isinstance(v, str) and v}


def auto_approve() -> Any | None:
    """``ctx.auto_approve`` (``permissions.workerAutoApprove``), or ``None``."""
    return _seam("auto_approve")


def grant_holds(grants: Any) -> Callable[[Any, str], bool] | None:
    """The grant handle's ``holds`` (App Kit level 37), or ``None`` on an older host."""
    holds = getattr(grants, "holds", None) if grants is not None else None
    return holds if callable(holds) else None


# ── one-shot model calls (ctx.turns) ────────────────────────────────────────


class OneShot:
    """One tool-less model call through ``ctx.turns.run_oneshot``, bounded by a timeout.

    Shaped like the pool the built-in used (``await send(prompt, timeout=...)``),
    so the grill and the report draft keep their own fallbacks: any refusal or
    failure raises, and the caller degrades.
    """

    def __init__(self, turns: Any, *, label: str, on_behalf_of: Any = None) -> None:
        self._turns = turns
        self._label = label
        self._on_behalf_of = on_behalf_of

    async def send(self, prompt: str, timeout: float) -> str:
        reply = await asyncio.wait_for(
            self._turns.run_oneshot(prompt, label=self._label, on_behalf_of=self._on_behalf_of),
            timeout,
        )
        return reply if isinstance(reply, str) else ""


def oneshot(label: str, request: Any = None) -> OneShot | None:
    """A :class:`OneShot` on the bound context's ``ctx.turns``, or ``None`` without it.

    *request* is the aiohttp request a person's click waits on; it is handed on
    as ``on_behalf_of`` (level 26), so the turn is charged to that person. Any
    other object is not handed on.
    """
    turns = _seam("turns")
    if turns is None or not callable(getattr(turns, "run_oneshot", None)):
        return None
    from aiohttp import web

    on_behalf_of = request if isinstance(request, web.BaseRequest) else None
    return OneShot(turns, label=label, on_behalf_of=on_behalf_of)


# ── the dashboard's model list (ctx.model_list) ─────────────────────────────


def model_list() -> Callable[[Any], Awaitable[Any]] | None:
    """``ctx.model_list`` (level 26): the dashboard's ``GET /api/models`` answer, or ``None``."""
    fn = _seam("model_list")
    return fn if callable(fn) else None


# ── health ──────────────────────────────────────────────────────────────────


def _loop_control(slots: Any, level: int) -> bool:
    """Whether the AutoNudge view has ``update``: read off a live view when AutoNudge
    runs, else answered from the host's level (it may not have started yet)."""
    view_fn = getattr(slots, "nudges", None)
    try:
        view = view_fn() if callable(view_fn) else None
    except Exception:  # noqa: BLE001 - a view that cannot be read is judged by level
        view = None
    if view is not None:
        return nudge_update(view) is not None
    return level >= LOOP_CONTROL_SDK_LEVEL


def capability_issues(ctx: Any) -> list[str]:
    """Why this gateway serves Research Lab only in part; ``[]`` when it serves all of it."""
    issues: list[str] = []
    level = sdk_level(ctx)
    if level < ROUTE_RECORDS_SDK_LEVEL:
        issues.append(
            "the API answers 404: this Kiro Crew does not accept app route records "
            f"(App Kit level {level}, Research Lab needs {ROUTE_RECORDS_SDK_LEVEL})"
        )
    if level < REQUIRED_SDK_LEVEL or sdk_package_level() < REQUIRED_SDK_LEVEL:
        issues.append(
            f"this Kiro Crew is below App Kit level {REQUIRED_SDK_LEVEL}, which Research Lab "
            "needs: campaign files, workers, exports and the model list are refused. "
            "Update Kiro Crew."
        )
        return issues
    if not callable(getattr(getattr(ctx, "scrub", None), "outbound", None)):
        issues.append("findings are masked: this Kiro Crew has no redaction seam for apps")
    if getattr(ctx, "http_app", None) is None:
        issues.append(
            "campaigns are not watched: this Kiro Crew does not hand apps its web application"
        )
    if _lifecycle_is_enabled(ctx) is None:
        issues.append(
            "campaigns stand down: this Kiro Crew cannot tell an app whether it is enabled "
            "(no ctx.lifecycle, App Kit level 2)"
        )
    if getattr(ctx, "workflows", None) is None:
        issues.append(
            "workflow-mode campaigns cannot start: this Kiro Crew does not run an app's own "
            "workflows (no ctx.workflows, App Kit level 35)"
        )
    slots = getattr(ctx, "chat_slots", None)
    if slots is None:
        issues.append(
            "agent-mode campaigns cannot start: this Kiro Crew does not give the app its "
            "own chat slots (no ctx.chat_slots; permissions.chatSlots)"
        )
    elif not _loop_control(slots, level):
        issues.append(
            "agent-mode campaigns cannot start: this Kiro Crew cannot pause or revive the "
            f"app's own AutoNudge loops (App Kit level {LOOP_CONTROL_SDK_LEVEL})"
        )
    grants = getattr(ctx, "auto_approve", None)
    if grants is None:
        issues.append(
            "campaign workers ask for every tool approval: this Kiro Crew gives the app no "
            "worker auto-approve grant (no ctx.auto_approve; permissions.workerAutoApprove)"
        )
    elif grant_holds(grants) is None:
        issues.append(
            "a person's revoke of a campaign worker's auto-approval is not detected: this "
            f"Kiro Crew cannot say whether the app's grant is held (App Kit level "
            f"{LOOP_CONTROL_SDK_LEVEL})"
        )
    turns = getattr(ctx, "turns", None)
    if turns is None or not callable(getattr(turns, "run_oneshot", None)):
        issues.append(
            "the question planner and the polished report fall back: this Kiro Crew runs "
            "no one-shot model calls for the app (no ctx.turns; permissions.agentTurns)"
        )
    if not callable(getattr(ctx, "model_list", None)):
        issues.append(
            "the model picker offers only the default: this Kiro Crew cannot list models "
            "for apps (no ctx.model_list, App Kit level 26)"
        )
    if not callable(getattr(ctx, "gateway_origin", None)) or not callable(
        getattr(ctx, "app_token", None)
    ):
        issues.append(
            "report export and add-to-knowledge are refused: this Kiro Crew gives the app no "
            "token or origin to call its declared routes (App Kit level 5)"
        )
    for name in missing_names():
        issues.append(f"the gateway does not provide {name}; the operations that need it refuse")
    return issues
