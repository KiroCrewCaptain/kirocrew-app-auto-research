"""Stand-ins for the public seams the campaign worker and the exports use.

The app reaches the gateway only through public surfaces (``backend/_host.py``).
The suite stands in for the ones that drive live gateway services, each object
answering the way the seam does, as ``workflow_seam_helpers.py`` does for
``ctx.workflows``:

* :class:`FakeAutoNudge` is the gateway's AutoNudge store, the test's handle on
  host-side state (a loop the host stood down, a disable's ``app_disabled``).
* :class:`FakeChatSlots` is ``ctx.chat_slots``: ``get``, ``status``, ``restore``,
  ``open``, ``set_title``, ``set_model``, ``arm_nudge``, ``nudges`` and
  ``nudge_stop_reasons``. Keys are ``auto-research-<id>``, plus ``research-<id>``
  while the pin row names that legacy prefix (``legacy_prefixes``), which reaches
  only a slot the app already holds.
* :class:`FakeAppNudges` is the AutoNudge view ``nudges()`` answers: only loops on
  live slots the app owns. :class:`FakeAppNudges36` adds App Kit level 36's
  ``update``, with its contract (own loops only; a marker stored as
  ``app:<app>:<marker>`` and applied only while the loop is active; a revival only
  from ``manual`` or ``app_disabled`` while the app's live slot holds the key).
* :class:`FakeAutoApprove` is ``ctx.auto_approve`` (``hold``, ``release``,
  ``release_slot``), and ``holds`` (level 36) unless built ``with_holds=False``.
* :class:`FakeTurns` is ``ctx.turns`` (``run_oneshot``).
* :class:`FakeGateway` serves the two declared host routes on a loopback test
  server and binds ``ctx.gateway_origin`` and ``ctx.app_token`` to it.

``host_seams(ctx)`` puts a full set on a context; ``make_ctx`` does it for every
test.
"""

from __future__ import annotations

import asyncio
import itertools
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from aiohttp import web
from aiohttp.test_utils import TestServer

APP = "auto-research"
_KEY_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,400}")
_MARKER_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")

#: The gateway's AutoNudge stop reasons, by the names ``nudge_stop_reasons`` gives.
STOP_REASONS = {
    "stop_directive": "autonudge_stop",
    "session_start_failures": "session_start_failures",
    "consecutive_failures": "consecutive_failures",
}
HOST_REASONS = frozenset(
    {*STOP_REASONS.values(), "manual", "app_disabled", "cycle_cap", "runtime_budget", "removed"}
)


class ChatSlotRefused(PermissionError):
    """The slot or loop is not one of this app's own (the seam's own class shape)."""


# ── slots and dashboard state ────────────────────────────────────────────────


@dataclass(eq=False)
class FakeSlot:
    """A dashboard chat slot as the seam hands it to the app."""

    key: str
    _app: str = APP
    title: str = ""
    _titled: bool = False
    model: str = ""
    agent: str = ""
    running: bool = False
    model_withheld: bool | None = None
    served_model: str = ""
    _trust_scope: str = ""


class FakeState:
    """The dashboard state: the live slot registry, and saved transcripts by key."""

    def __init__(self, *slots: FakeSlot) -> None:
        self._slots: dict[str, FakeSlot] = {s.key: s for s in slots}
        #: Saved transcripts: key -> the slot ``restore`` brings back.
        self.saved: dict[str, FakeSlot] = {}
        self.title_pushes: list[tuple[str, str]] = []

    def get_slot(self, key: str) -> FakeSlot | None:
        return self._slots.get(key)

    def add(self, slot: FakeSlot) -> FakeSlot:
        self._slots[slot.key] = slot
        return slot

    def drop(self, key: str) -> FakeSlot | None:
        """Idle cleanup: the slot leaves memory, its transcript stays saved."""
        slot = self._slots.pop(key, None)
        if slot is not None:
            self.saved[key] = slot
        return slot


# ── the AutoNudge store (host side) ─────────────────────────────────────────


@dataclass(eq=False)
class FakeLoop:
    id: str
    slot_key: str
    message: str = ""
    idle_secs: int = 60
    max_cycles: int = 0
    stop_sentinel_path: str = ""
    max_runtime_secs: int | None = None
    source: str = ""
    active: bool = True
    stopped_reason: str = ""


class FakeAutoNudge:
    """The gateway's AutoNudge store. Its ``update`` is the host's own, unrestricted."""

    _ids = itertools.count(1)

    def __init__(self) -> None:
        self.loops: dict[str, FakeLoop] = {}
        #: Every removal: ``(loop_id, stop_reason)``.
        self.removed: list[tuple[str, str]] = []

    async def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    async def add(self, *, slot_key: str, message: str = "", idle_secs: int = 60, **kw: Any) -> FakeLoop:
        for loop in list(self.loops.values()):
            if loop.slot_key == slot_key:
                del self.loops[loop.id]
        loop = FakeLoop(id=f"loop{next(self._ids)}", slot_key=slot_key, message=message, idle_secs=idle_secs, **kw)
        self.loops[loop.id] = loop
        return loop

    def get_by_slot(self, key: str) -> FakeLoop | None:
        return next((loop for loop in self.loops.values() if loop.slot_key == key), None)

    def get_by_id(self, loop_id: str) -> FakeLoop | None:
        return self.loops.get(loop_id)

    def list_all(self) -> list[FakeLoop]:
        return list(self.loops.values())

    async def update(
        self, loop_id: str, *, active: bool | None = None, stopped_reason: str | None = None
    ) -> FakeLoop | None:
        loop = self.loops.get(loop_id)
        if loop is None:
            return None
        if active is not None:
            loop.active = active
            if active:
                loop.stopped_reason = ""
        if stopped_reason is not None:
            loop.stopped_reason = stopped_reason
        elif active is False and not loop.stopped_reason:
            loop.stopped_reason = "manual"
        return loop

    async def remove(self, loop_id: str, *, stop_reason: str = "") -> bool:
        if self.loops.pop(loop_id, None) is None:
            return False
        self.removed.append((loop_id, stop_reason))
        return True


# ── ctx.chat_slots and its AutoNudge view ───────────────────────────────────


class FakeAppNudges:
    """``ctx.chat_slots.nudges()``: only the loops on live slots this app owns."""

    def __init__(self, sdk: "FakeChatSlots", service: FakeAutoNudge, state: Any) -> None:
        self._sdk = sdk
        self._service = service
        self._state = state

    def _own(self, loop: Any) -> bool:
        key = getattr(loop, "slot_key", None) if loop is not None else None
        if not self._sdk.is_own_key(key):
            return False
        return self._sdk.owns(_live(self._state, key))

    def _require_loop(self, loop_id: str) -> FakeLoop:
        loop = self._service.get_by_id(loop_id)
        if not self._own(loop):
            raise ChatSlotRefused(f"AutoNudge loop {loop_id!r} is not one of this app's")
        return loop

    def get_by_slot(self, key: str) -> FakeLoop | None:
        if not self._sdk.is_own_key(key):
            return None
        loop = self._service.get_by_slot(key)
        return loop if self._own(loop) else None

    def list_all(self) -> list[FakeLoop]:
        return [loop for loop in self._service.list_all() if self._own(loop)]

    async def remove(self, loop_id: str, *, stop_reason: str = "") -> bool:
        self._require_loop(loop_id)
        return await self._service.remove(loop_id, stop_reason=stop_reason)

    async def remove_on_slot(
        self, key: str, *, only_loop_id: str | None = None, stop_reason: str = ""
    ) -> bool:
        loop = self.get_by_slot(key)
        if loop is None or (only_loop_id is not None and loop.id != only_loop_id):
            return False
        return await self.remove(loop.id, stop_reason=stop_reason)

    async def deactivate_and_wait(self, loop_id: str, *, stopped_reason: str | None = None) -> bool:
        loop = self._require_loop(loop_id)
        loop.active = False
        loop.stopped_reason = loop.stopped_reason or "manual"
        return True


class FakeAppNudges36(FakeAppNudges):
    """The level-36 view: ``update`` pauses, pauses with a marker, and revives."""

    def __init__(self, sdk: "FakeChatSlots", service: FakeAutoNudge, state: Any) -> None:
        super().__init__(sdk, service, state)
        self.updates: list[tuple[str, Any, Any]] = []
        self.denials: list[str] = []

    async def update(
        self, loop_id: str, *, active: bool | None = None, stopped_reason: str | None = None
    ) -> FakeLoop | None:
        self.updates.append((loop_id, active, stopped_reason))
        loop = self._require_loop(loop_id)
        if active is not None and not isinstance(active, bool):
            raise ValueError("active must be a bool or None")
        if stopped_reason is not None:
            if active is not False:
                raise ValueError("stopped_reason is given only with active=False")
            if (
                not isinstance(stopped_reason, str)
                or not _MARKER_RE.fullmatch(stopped_reason)
                or stopped_reason in HOST_REASONS
            ):
                raise ValueError(f"not an app stop marker: {stopped_reason!r}")
        if active is None:
            raise ValueError("nothing to update")
        if active is False:
            if stopped_reason is None:
                loop.active = False
                loop.stopped_reason = "manual"
                return loop
            if not loop.active:
                return None
            loop.active = False
            loop.stopped_reason = f"app:{self._sdk.app_name}:{stopped_reason}"
            return loop
        if loop.active:
            return loop
        if loop.stopped_reason not in ("manual", "app_disabled"):
            self.denials.append(loop_id)
            return None
        if loop.max_cycles and getattr(loop, "spent", False):
            self.denials.append(loop_id)
            return None
        loop.active = True
        loop.stopped_reason = ""
        return loop


def _live(state: Any, key: Any) -> Any:
    getter = getattr(state, "get_slot", None)
    return getter(key) if callable(getter) and isinstance(key, str) else None


class FakeChatSlots:
    """``ctx.chat_slots`` for app ``auto-research``, over a :class:`FakeAutoNudge`."""

    def __init__(
        self,
        service: FakeAutoNudge | None = None,
        *,
        legacy_prefixes: tuple[str, ...] = ("research-",),
        loop_control: bool = True,
        app: str = APP,
    ) -> None:
        self.service = service if service is not None else FakeAutoNudge()
        self.app_name = app
        self.legacy_prefixes = legacy_prefixes
        self.loop_control = loop_control
        self.running_autonudge = True
        #: Every arm: the keyword arguments ``arm_nudge`` was handed, with the slot key.
        self.arms: list[dict[str, Any]] = []
        self.opened: list[dict[str, Any]] = []
        self.model_sets: list[tuple[str, str]] = []
        self.arm_error: tuple[str, int] | None = None
        self._views: dict[int, FakeAppNudges] = {}

    # identity

    def is_own_key(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return any(
            key.startswith(prefix) and _KEY_ID_RE.fullmatch(key[len(prefix):]) is not None
            for prefix in (f"{self.app_name}-", *self.legacy_prefixes)
        )

    def is_legacy_key(self, key: object) -> bool:
        own = f"{self.app_name}-"
        if not isinstance(key, str) or key.startswith(own):
            return False
        return self.is_own_key(key)

    def check_key(self, key: object) -> str:
        if self.is_own_key(key):
            return key  # type: ignore[return-value]
        raise ValueError(f"slot key {key!r} is not a {self.app_name!r} key")

    def owns(self, slot: Any) -> bool:
        return (
            slot is not None
            and getattr(slot, "_app", None) == self.app_name
            and self.is_own_key(getattr(slot, "key", None))
        )

    def _require_live(self, state: Any, slot: Any) -> Any:
        if not self.owns(slot) or _live(state, slot.key) is not slot:
            raise ChatSlotRefused(f"chat slot {getattr(slot, 'key', '')!r} is not the app's live slot")
        return slot

    # slots

    def get(self, state: Any, key: str) -> Any | None:
        self.check_key(key)
        slot = _live(state, key)
        return slot if self.owns(slot) else None

    def status(self, state: Any, key: str) -> dict[str, Any] | None:
        slot = self.get(state, key)
        if slot is None:
            return None
        return {"key": slot.key, "running": bool(slot.running), "model": slot.model, "agent": slot.agent}

    async def restore(self, state: Any, key: str, *, adopt_closed: bool) -> Any | None:
        self.check_key(key)
        saved = getattr(state, "saved", {})
        if _live(state, key) is None:
            slot = saved.get(key)
            if not self.owns(slot):
                return None
            state.add(saved.pop(key))
        slot = _live(state, key)
        return slot if self.owns(slot) else None

    async def open(
        self,
        state: Any,
        key: str,
        *,
        hidden: bool = False,
        project: str | None = None,
        model: str | None = None,
        agent: str | None = None,
        workspace: str | None = None,
    ) -> tuple[Any, bool]:
        self.check_key(key)
        for name, value in (("model", model), ("agent", agent), ("workspace", workspace)):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be a string")
        existing = _live(state, key)
        if existing is not None:
            if not self.owns(existing):
                raise ChatSlotRefused(f"chat slot {key!r} is held by someone else")
            return existing, False
        saved = getattr(state, "saved", {}).get(key)
        if saved is not None and not self.owns(saved):
            raise ChatSlotRefused(f"the saved conversation under {key!r} is not this app's")
        if self.is_legacy_key(key):
            raise ChatSlotRefused(f"{key!r} is a legacy key: it opens only a slot this app holds")
        slot = state.add(FakeSlot(key=key, _app=self.app_name, model=model or "", agent=agent or ""))
        self.opened.append({"key": key, "model": model, "agent": agent, "hidden": hidden})
        return slot, True

    def set_title(self, state: Any, slot: Any, title: str, *, only_untitled: bool = False) -> bool:
        self._require_live(state, slot)
        if only_untitled and slot._titled:
            return False
        from backend import _host

        try:
            scrubbed = _host.scrub_text(str(title))
        except _host.ScrubUnavailable:
            return False
        slot.title = scrubbed
        slot._titled = True
        pushes = getattr(state, "title_pushes", None)
        if pushes is not None:
            pushes.append((slot.key, scrubbed))
        return True

    def set_model(self, state: Any, slot: Any, model: str) -> str:
        self._require_live(state, slot)
        if not isinstance(model, str):
            raise ValueError("model must be a string")
        if slot.running:
            return "turn running"
        self.model_sets.append((slot.key, model))
        slot.model = model
        return ""

    # AutoNudge

    def nudges(self, state: Any = None) -> FakeAppNudges | None:
        """The view over *state*; with none, the gateway's own (``ctx.http_app["state"]``)."""
        if not self.running_autonudge:
            return None
        if state is None:
            from backend import _host

            http_app = getattr(_host.bound(), "http_app", None)
            getter = getattr(http_app, "get", None)
            state = getter("state") if callable(getter) else None
        cls = FakeAppNudges36 if self.loop_control else FakeAppNudges
        view = self._views.get(id(state))
        if view is None or type(view) is not cls:
            view = cls(self, self.service, state)
            self._views[id(state)] = view
        return view

    def nudge_stop_reasons(self) -> dict[str, str]:
        return dict(STOP_REASONS)

    async def arm_nudge(
        self,
        state: Any,
        slot: Any,
        *,
        message: str,
        idle_secs: int,
        max_cycles: int,
        stop_sentinel_path: str = "",
        caller: str = "",
        max_runtime_secs: int | None = None,
    ) -> tuple[Any | None, str | None, int]:
        self._require_live(state, slot)
        if not self.running_autonudge:
            return None, "AutoNudge is not running", 503
        if self.arm_error is not None:
            return None, self.arm_error[0], self.arm_error[1]
        self.arms.append(
            {
                "slot_key": slot.key,
                "message": message,
                "idle_secs": idle_secs,
                "max_cycles": max_cycles,
                "stop_sentinel_path": stop_sentinel_path,
            }
        )
        loop = await self.service.add(
            slot_key=slot.key,
            message=message,
            idle_secs=idle_secs,
            max_cycles=max_cycles,
            stop_sentinel_path=stop_sentinel_path,
            max_runtime_secs=max_runtime_secs or 7 * 86400,
            source=f"app:{self.app_name}",
        )
        return loop, None, 200


# ── ctx.auto_approve ────────────────────────────────────────────────────────


class FakeAutoApprove:
    """``ctx.auto_approve`` for app ``auto-research``; ``holds`` unless ``with_holds=False``."""

    def __init__(self, *, with_holds: bool = True, refuse: bool = False, app: str = APP) -> None:
        self.app = app
        self.refuse = refuse
        #: name -> (slot, ttl_secs) of every live grant.
        self.grants: dict[str, tuple[Any, float]] = {}
        self.holds_made: list[tuple[str, float]] = []
        self.released: list[str] = []
        if not with_holds:
            self.holds = None  # type: ignore[assignment]

    def scope(self, name: str) -> str:
        return f"app:{self.app}:grant:{name}:autoapprove"

    def hold(self, slot: Any, name: str, *, ttl_secs: float) -> bool:
        if isinstance(ttl_secs, bool) or not 0 < ttl_secs <= 86400:
            raise ValueError(f"ttl_secs must be above 0 and at most 86400, got {ttl_secs!r}")
        if getattr(slot, "_app", "") != self.app or self.refuse:
            return False
        self.holds_made.append((name, ttl_secs))
        self.grants[name] = (slot, ttl_secs)
        slot._trust_scope = self.scope(name)
        return True

    def release(self, name: str, slot: Any = None) -> bool:
        live = self.grants.pop(name, None) is not None
        self.released.append(name)
        if slot is not None and getattr(slot, "_trust_scope", "") == self.scope(name):
            slot._trust_scope = ""
            return True
        return live

    def release_slot(self, slot: Any) -> bool:
        scope = getattr(slot, "_trust_scope", "")
        if not scope:
            return False
        for name, (held, _ttl) in list(self.grants.items()):
            if held is slot:
                del self.grants[name]
        slot._trust_scope = ""
        return True

    def holds(self, slot: Any, name: str) -> bool:  # type: ignore[no-redef]
        held = self.grants.get(name)
        return held is not None and held[0] is slot and slot._trust_scope == self.scope(name)

    # what a person or the gateway does, for a test

    def revoke(self, name: str) -> None:
        """A person turns the worker's auto-approval off on the slot."""
        held = self.grants.pop(name, None)
        if held is not None:
            held[0]._trust_scope = ""

    def revoke_app(self) -> None:
        """A disable: every grant of the app ends."""
        for name in list(self.grants):
            self.revoke(name)


# ── ctx.turns ───────────────────────────────────────────────────────────────


class FakeTurns:
    """``ctx.turns``: ``run_oneshot`` answers *reply* (a string or a callable of the prompt)."""

    def __init__(self, reply: str | Callable[[str], Any] = "") -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    async def run_oneshot(self, prompt: str, *, label: str = "oneshot", on_behalf_of: Any = None) -> str:
        self.calls.append({"prompt": prompt, "label": label, "on_behalf_of": on_behalf_of})
        reply = self.reply(prompt) if callable(self.reply) else self.reply
        if asyncio.iscoroutine(reply):
            reply = await reply
        if isinstance(reply, BaseException):
            raise reply
        return reply


# ── the two declared host routes ────────────────────────────────────────────


@dataclass
class FakeGateway:
    """``=/api/knowledge/ingest`` and ``=/api/artifacts`` on a loopback test server.

    The knowledge upload answers ``knowledge_status`` (a fresh ``src-<n>`` source per
    file name, a repeated name reusing its row, as the route does); the artifact
    create dedups on ``source_path`` (``200`` a new version, ``201`` a new artifact)
    and the list filters on it. Every request's cookie and form are recorded.
    """

    knowledge_status: int = 200
    knowledge_body: dict[str, Any] | None = None
    artifact_status: int | None = None
    token: str = "app-token"
    requests: list[dict[str, Any]] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=dict)
    artifacts: dict[str, dict[str, Any]] = field(default_factory=dict)
    server: TestServer | None = None

    def _app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/api/knowledge/ingest", self._ingest)
        app.router.add_post("/api/artifacts", self._create)
        app.router.add_get("/api/artifacts", self._list)
        return app

    async def _ingest(self, request: web.Request) -> web.Response:
        reader = await request.multipart()
        part = await reader.next()
        content = (await part.read()).decode("utf-8") if part is not None else ""
        self.requests.append(
            {
                "route": "ingest",
                "cookie": request.headers.get("Cookie", ""),
                "field": getattr(part, "name", None),
                "filename": getattr(part, "filename", None),
                "content": content,
            }
        )
        if self.knowledge_status != 200:
            body = self.knowledge_body or {"error": "refused", "code": "import_budget_exceeded"}
            return web.json_response(body, status=self.knowledge_status)
        filename = getattr(part, "filename", "") or "upload"
        sid = self.sources.setdefault(filename, f"src-{len(self.sources) + 1}")
        return web.json_response({"source_id": sid, "status": "processing"})

    async def _create(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.requests.append(
            {"route": "create", "cookie": request.headers.get("Cookie", ""), "body": body}
        )
        if self.artifact_status is not None:
            return web.json_response({"error": "refused"}, status=self.artifact_status)
        source_path = body.get("source_path") or ""
        for art in self.artifacts.values():
            if source_path and art["source_path"] == source_path:
                art["version"] += 1
                art["content"] = body.get("content", "")
                return web.json_response(dict(art), status=200)
        slug = f"research-{len(self.artifacts) + 1}"
        self.artifacts[slug] = {
            "slug": slug,
            "name": body.get("name", ""),
            "kind": body.get("kind"),
            "source_path": source_path,
            "content": body.get("content", ""),
            "version": 1,
        }
        return web.json_response(dict(self.artifacts[slug]), status=201)

    async def _list(self, request: web.Request) -> web.Response:
        self.requests.append(
            {"route": "list", "cookie": request.headers.get("Cookie", ""), "query": dict(request.query)}
        )
        wanted = request.query.get("source_path")
        items = [
            {"slug": a["slug"], "name": a["name"], "source_path": a["source_path"]}
            for a in self.artifacts.values()
            if wanted is None or a["source_path"] == wanted
        ]
        return web.json_response({"artifacts": items, "output_cap": 50})

    async def __aenter__(self) -> "FakeGateway":
        self.server = TestServer(self._app(), host="127.0.0.1", port=0)
        await self.server.start_server()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self.server is not None:
            await self.server.close()

    @property
    def origin(self) -> str:
        assert self.server is not None
        return f"http://127.0.0.1:{self.server.port}"

    def bind(self, ctx: Any) -> "FakeGateway":
        """Point *ctx*'s ``gateway_origin()`` and ``app_token()`` at this server."""

        async def _token() -> str:
            return self.token

        ctx.gateway_origin = lambda: self.origin
        ctx.app_token = _token
        return self

    def of(self, route: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["route"] == route]


# ── wiring ──────────────────────────────────────────────────────────────────


def host_seams(ctx: Any, **options: Any) -> Any:
    """Put a fresh set of fakes on *ctx*: ``chat_slots``, ``auto_approve``, ``turns``."""
    service = FakeAutoNudge()
    ctx.chat_slots = FakeChatSlots(
        service,
        legacy_prefixes=options.get("legacy_prefixes", ("research-",)),
        loop_control=options.get("loop_control", True),
    )
    ctx.auto_approve = FakeAutoApprove(with_holds=options.get("with_holds", True))
    ctx.turns = FakeTurns(options.get("reply", ""))
    return ctx


def bound_seams() -> tuple[FakeChatSlots, FakeAutoApprove, FakeAutoNudge]:
    """The fakes on the context the autouse ``bound_ctx`` fixture bound."""
    from backend import _host

    ctx = _host.bound()
    assert ctx is not None, "the autouse bound_ctx fixture binds a context for every test"
    return ctx.chat_slots, ctx.auto_approve, ctx.chat_slots.service


def worker_slot(state: FakeState, cid: str, *, legacy: bool = False, **fields: Any) -> FakeSlot:
    """A live worker slot of campaign *cid* in *state*, the app's own."""
    key = f"{'research' if legacy else 'auto-research'}-{cid}"
    return state.add(FakeSlot(key=key, **fields))


def app_with_state(state: Any) -> web.Application:
    """A real (unfrozen) aiohttp application carrying *state*, as the gateway's does."""
    app = web.Application()
    app["state"] = state
    return app
