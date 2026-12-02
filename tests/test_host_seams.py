"""Where Research Lab meets the gateway: the public seams and what happens without them.

This copy reads the public seams off its hook context (``ctx.scrub``,
``ctx.audit``, ``ctx.lifecycle``, ``ctx.http_app``, ``ctx.health``,
``ctx.sdk_level``, ``ctx.chat_slots``, ``ctx.auto_approve``, ``ctx.turns``,
``ctx.model_list``, ``ctx.app_token()``, ``ctx.gateway_origin()``) and the
backend SDK, all in ``backend/_host.py``. Each case below pins one of those touch
points, and above all its fallback: never more permissive than the host. Text is
masked when there is no scrubber, a campaign stands down when the context has no
lifecycle seam to say the app is enabled, an SDK name a gateway lacks refuses its
operation, and agent mode launches no worker without the chat slot seam and its
level-36 loop control.

Also here: the app's answer to core's stopped-loop seam (through the registry core
hands ``backend.seams:register``), ``on_shutdown``, the ``GET /models`` route and
the two declared host routes' authentication. The campaigns database's location
and its one-time copy are ``test_auto_research_db_location.py``.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from backend import _compat, _gateway_api, _host
from backend import handlers as h
from backend.campaign import agent_mode, storage, untrusted
from harness import FakeCtx, make_ctx
from host_seam_fakes import (
    STOP_REASONS,
    FakeAutoApprove,
    FakeChatSlots,
    FakeGateway,
    FakeState,
    app_with_state,
    worker_slot,
)
from synthetic_credentials_helpers import github_classic

_SECRET = f"token {github_classic(seed=73)} here"


def _authed(method: str, path: str, *, app: web.Application | None = None) -> web.Request:
    req = make_mocked_request(method, path, app=app or web.Application())
    req["user"] = "test-user"
    return req


def _full(ctx: FakeCtx) -> FakeCtx:
    """*ctx* with every seam a current gateway hands the app."""
    ctx.http_app = web.Application()
    ctx.workflows = SimpleNamespace()

    async def _models(request: Any) -> Any:
        return web.json_response([])

    async def _token() -> str:
        return "t"

    ctx.model_list = _models
    ctx.gateway_origin = lambda: "http://127.0.0.1:5476"
    ctx.app_token = _token
    return ctx


@pytest.fixture
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(h, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(h, "RESEARCH_DIR", tmp_path / "r")
    return tmp_path


# ── health: what an older or partial gateway is told ───────────────────────


class TestCapabilityReport:
    def test_a_full_host_reports_nothing(self, bound_ctx: FakeCtx) -> None:
        assert _host.capability_issues(_full(bound_ctx)) == []

    def test_a_host_without_app_workflows_names_workflow_mode(self, bound_ctx: FakeCtx) -> None:
        _full(bound_ctx).workflows = None
        assert _host.capability_issues(bound_ctx) == [
            "workflow-mode campaigns cannot start: this Kiro Crew does not run an app's own "
            "workflows (no ctx.workflows, App Kit level 35)"
        ]

    def test_a_host_below_the_required_level_is_told_to_update(self, bound_ctx: FakeCtx) -> None:
        ctx = FakeCtx(data_dir=bound_ctx.data_dir, sdk_level=0, scrub=None, http_app=None)
        issues = _host.capability_issues(ctx)
        assert any("App Kit level 0" in i for i in issues)
        assert any(
            f"below App Kit level {_host.REQUIRED_SDK_LEVEL}" in i and "Update Kiro Crew" in i
            for i in issues
        )

    def test_each_missing_seam_is_named_with_its_consequence(self, bound_ctx: FakeCtx) -> None:
        ctx = FakeCtx(data_dir=bound_ctx.data_dir, scrub=None, http_app=None)
        issues = _host.capability_issues(ctx)
        assert any("findings are masked" in i for i in issues)
        assert any("not watched" in i for i in issues)
        assert any("campaigns stand down" in i for i in issues)
        assert any("agent-mode campaigns cannot start" in i and "chat slots" in i for i in issues)
        assert any("ask for every tool approval" in i for i in issues)
        assert any("question planner" in i for i in issues)
        assert any("model picker offers only the default" in i for i in issues)
        assert any("report export and add-to-knowledge are refused" in i for i in issues)

    def test_a_view_without_loop_control_names_agent_mode(self, bound_ctx: FakeCtx) -> None:
        _full(bound_ctx).chat_slots = FakeChatSlots(loop_control=False)
        issues = _host.capability_issues(bound_ctx)
        assert issues == [
            "agent-mode campaigns cannot start: this Kiro Crew cannot pause or revive the "
            f"app's own AutoNudge loops (App Kit level {_host.LOOP_CONTROL_SDK_LEVEL})"
        ]

    def test_a_grant_handle_without_holds_names_the_undetected_revoke(
        self, bound_ctx: FakeCtx
    ) -> None:
        _full(bound_ctx).auto_approve = FakeAutoApprove(with_holds=False)
        issues = _host.capability_issues(bound_ctx)
        assert len(issues) == 1
        assert "revoke of a campaign worker's auto-approval is not detected" in issues[0]

    def test_register_routes_reports_through_ctx_health(self, bound_ctx: FakeCtx) -> None:
        ctx = FakeCtx(data_dir=bound_ctx.data_dir, sdk_level=0, scrub=None)
        records = h.register_routes(ctx)
        assert len(records) == len(h.ROUTES)
        assert ctx.health.status == "degraded"
        assert ctx.health.issues == _host.capability_issues(ctx)

    def test_a_bool_is_not_a_seam_level(self) -> None:
        assert _host.sdk_level(SimpleNamespace(sdk_level=True)) == 0
        assert _host.sdk_level(SimpleNamespace()) == 0
        assert _host.sdk_level(SimpleNamespace(sdk_level=1)) == 1

    def test_the_seams_are_read_off_a_context_at_the_required_level_only(
        self, bound_ctx: FakeCtx
    ) -> None:
        assert _host.chat_slots() is bound_ctx.chat_slots
        bound_ctx.sdk_level = _host.REQUIRED_SDK_LEVEL - 1
        assert _host.chat_slots() is None
        assert _host.auto_approve() is None
        assert _host.oneshot("grill") is None
        assert _host.model_list() is None
        assert _host.workflows() is None


# ── the backend SDK ─────────────────────────────────────────────────────────


class TestBackendSdk:
    def test_a_name_is_the_sdks_own_delegate(self) -> None:
        from kiro_crew.apps import backend_sdk

        assert _host.sdk("atomic_write") is backend_sdk.atomic_write
        assert _host.require_sdk("read_json_or") is backend_sdk.read_json_or

    def test_below_the_required_level_every_name_reads_as_absent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_host, "sdk_package_level", lambda: _host.REQUIRED_SDK_LEVEL - 1)
        stand_in = _host.sdk("atomic_write")
        assert not stand_in
        with pytest.raises(_host.HostCapabilityMissing):
            stand_in("x", "y")
        with pytest.raises(_host.HostCapabilityMissing):
            _host.require_sdk("mkdirs_owner_only")
        assert f"{_host.SDK}.mkdirs_owner_only" in _host.missing_names()

    def test_a_missing_name_refuses_the_file_helper_that_needs_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from backend import _fs

        monkeypatch.setattr(_host, "_host_attr", lambda module, name: None)
        with pytest.raises(_host.HostCapabilityMissing):
            _fs.mkdirs_owner_only(tmp_path / "x")
        with pytest.raises(_host.HostCapabilityMissing):
            _fs.write_text_owner_only_in_home(tmp_path / "f.txt", "text")
        assert not (tmp_path / "f.txt").exists()
        # A tolerant read answers its default, as a read fault already does.
        assert _fs.read_json_or(tmp_path / "f.json", {"d": 1}, logger=logging.getLogger("t"), what="x") == {"d": 1}

    def test_the_package_level_is_read_from_the_sdk(self) -> None:
        from kiro_crew.apps import backend_sdk

        assert _host.sdk_package_level() == backend_sdk.SDK_LEVEL
        assert _host.sdk_package_level() >= _host.REQUIRED_SDK_LEVEL

    def test_the_sleep_aware_clock_is_the_sdks_and_falls_back_to_monotonic(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiro_crew.apps import backend_sdk

        monkeypatch.setattr(backend_sdk, "awake_now", lambda: 12345.0, raising=False)
        assert _compat.awake_now() == 12345.0
        monkeypatch.setattr(_host, "_host_attr", lambda module, name: None)
        before = time.monotonic()
        assert before <= _compat.awake_now() <= time.monotonic()


# ── redaction (ctx.scrub) ───────────────────────────────────────────────────


class TestRedaction:
    def test_the_hosts_scrubber_redacts_a_credential(self) -> None:
        out = untrusted._redact_finding({"summary": _SECRET, "n": 3})
        assert "ghp_" not in out["summary"]
        assert out["n"] == 3

    def test_no_bound_context_masks_every_string(self) -> None:
        _host.unbind()
        out = untrusted._redact_finding({"summary": "plain words", "nested": ["a", {"b": "c"}]})
        assert out == {"summary": "[REDACTED]", "nested": ["[REDACTED]", {"b": "[REDACTED]"}]}

    def test_a_context_without_a_scrubber_masks_every_string(self, bound_ctx: FakeCtx) -> None:
        bound_ctx.scrub = None
        assert untrusted._redact_finding({"v": "plain"}) == {"v": "[REDACTED]"}

    def test_a_scrubber_that_raises_masks_instead_of_leaking(self, bound_ctx: FakeCtx) -> None:
        class _Broken:
            def outbound(self, text: str) -> Any:
                raise RuntimeError("companion did not compose")

        bound_ctx.scrub = _Broken()
        assert untrusted._redact_finding({"v": _SECRET}) == {"v": "[REDACTED]"}

    def test_a_scrubber_returning_no_text_masks(self, bound_ctx: FakeCtx) -> None:
        bound_ctx.scrub = SimpleNamespace(outbound=lambda text: SimpleNamespace(text=None))
        assert untrusted._redact_finding({"v": "x"}) == {"v": "[REDACTED]"}

    def test_the_tree_and_campaign_readers_share_the_fail_closed_path(
        self, bound_ctx: FakeCtx
    ) -> None:
        bound_ctx.scrub = None
        assert untrusted._redact_tree_node("x") == "[REDACTED]"
        assert storage._redact_campaign({"name": "n", "question": "q"})["name"] == "[REDACTED]"


# ── audit (ctx.audit) ───────────────────────────────────────────────────────


class TestAudit:
    def test_rows_go_to_ctx_audit_with_the_extras_in_resources(self, bound_ctx: FakeCtx) -> None:
        rows: list[tuple] = []
        bound_ctx.audit = SimpleNamespace(record=lambda *a, **k: rows.append((a, k)))
        h._audit("campaign_forked", "abcd1234", parent="00ff00ff")
        assert rows == [(("campaign_forked", "success"), {"resources": "abcd1234 parent=00ff00ff"})]

    def test_no_audit_seam_is_a_warning_never_a_failure(
        self, bound_ctx: FakeCtx, caplog: pytest.LogCaptureFixture
    ) -> None:
        bound_ctx.audit = None
        with caplog.at_level(logging.WARNING, logger="kirocrew.app.auto-research"):
            h._audit("campaign_list", "*")
        assert "SEL audit failed for campaign_list" in caplog.text


# ── the data home and the database location ─────────────────────────────────


class TestDataLocation:
    def test_the_data_home_comes_from_the_contexts_data_dir(self, bound_ctx: FakeCtx) -> None:
        assert _host.data_home() == bound_ctx.data_dir.parents[2]

    @pytest.mark.parametrize(
        "data_dir",
        ["elsewhere/data", "apps/other-app/data", "apps/auto-research/state"],
    )
    def test_an_unexpected_layout_is_refused_not_guessed(self, tmp_path: Path, data_dir: str) -> None:
        _host.bind(FakeCtx(data_dir=tmp_path / data_dir))
        with pytest.raises(_host.HostCapabilityMissing):
            _host.data_home()

    def test_no_bound_context_has_no_data_home(self) -> None:
        _host.unbind()
        with pytest.raises(_host.HostCapabilityMissing):
            _host.data_home()
        with pytest.raises(_host.HostCapabilityMissing):
            _host.app_data_dir()

    def test_the_database_lives_in_the_data_dir_and_campaigns_where_the_agent_writes(
        self, bound_ctx: FakeCtx, _isolated_home: Path
    ) -> None:
        assert storage.db_path() == bound_ctx.data_dir / "campaigns.db"
        assert storage.legacy_db_path() == _isolated_home / "apps" / "auto-research" / "campaigns.db"
        assert storage.research_dir() == _isolated_home / "workspace" / "research"


# ── core's stopped-loop seam ────────────────────────────────────────────────


@pytest.fixture
def seam_registry(monkeypatch: pytest.MonkeyPatch):
    """Core's seam registry, restored afterwards (it is process-global)."""
    from kiro_crew.apps import seams as core_seams

    core_seams.provider(core_seams.SEAM_STOPPED_LOOP_TOMBSTONE)  # load the builtin providers first
    providers = dict(core_seams._providers)
    providers.pop(core_seams.SEAM_STOPPED_LOOP_TOMBSTONE, None)
    monkeypatch.setattr(core_seams, "_providers", providers)
    return core_seams


class TestStoppedLoopSeam:
    def test_core_registers_the_provider_through_the_registry_it_hands_the_tree(
        self, seam_registry: Any
    ) -> None:
        from kiro_crew.apps.adopted_seams import OwnIdRegistry

        from backend import seams

        assert seams.register(OwnIdRegistry("auto-research", seam_registry)) == []
        provider = seam_registry.stopped_loop_tombstone()
        assert isinstance(provider, seams.StoppedLoopTombstone)
        assert provider.keeps_stopped_loop("auto-research-abcd1234", "auto-research") is True
        assert provider.keeps_stopped_loop("research-abcd1234", "auto-research") is True
        # A person's slot named the same way, or another app's, keeps nothing.
        assert provider.keeps_stopped_loop("research-abcd1234", "") is False
        assert provider.keeps_stopped_loop("auto-research-abcd1234", "other-app") is False
        assert provider.keeps_stopped_loop("research-xyz", "auto-research") is False

    def test_a_tree_registered_for_another_app_is_refused_and_said(
        self, seam_registry: Any
    ) -> None:
        from kiro_crew.apps.adopted_seams import OwnIdRegistry

        from backend import seams

        problems = seams.register(OwnIdRegistry("other-app", seam_registry))
        assert len(problems) == 1 and problems[0].startswith("stopped_loop_tombstone:")
        assert seam_registry.stopped_loop_tombstone() is None

    def test_a_seam_another_app_holds_is_left_to_it(self, seam_registry: Any) -> None:
        from kiro_crew.apps.adopted_seams import OwnIdRegistry

        from backend import seams

        held = object()
        seam_registry._providers[seam_registry.SEAM_STOPPED_LOOP_TOMBSTONE] = ("other-app", held)
        problems = seams.register(OwnIdRegistry("auto-research", seam_registry))
        assert problems and "other-app" in problems[0]
        assert seam_registry.stopped_loop_tombstone() is held

    def test_no_registry_registers_nothing_and_says_so(self) -> None:
        from backend import seams

        assert seams.register() == ["stopped_loop_tombstone: no seams registry was handed to the app"]
        assert seams.register(SimpleNamespace()) == [
            "stopped_loop_tombstone: the registry does not serve that seam"
        ]

    @pytest.mark.asyncio
    async def test_the_apps_own_hooks_register_nothing(
        self, bound_ctx: FakeCtx, seam_registry: Any
    ) -> None:
        await h.on_startup(bound_ctx)
        await h.on_shutdown(bound_ctx)
        assert seam_registry.stopped_loop_tombstone() is None


# ── the app's own switch ────────────────────────────────────────────────────


class TestLifecycle:
    def test_a_context_without_the_lifecycle_seam_reads_as_disabled(self, bound_ctx: FakeCtx) -> None:
        bound_ctx.lifecycle = None
        assert _host.is_app_enabled("auto-research") is False
        _host.unbind()
        assert _host.is_app_enabled("auto-research") is False

    def test_the_enabled_switch_is_the_lifecycle_seams_answer(self, bound_ctx: FakeCtx) -> None:
        answers = iter([True, False])
        bound_ctx.lifecycle = SimpleNamespace(is_enabled=lambda: next(answers))
        assert _host.is_app_enabled("auto-research") is True
        assert _host.is_app_enabled("auto-research") is False

    def test_another_apps_name_is_never_answered(self, bound_ctx: FakeCtx) -> None:
        bound_ctx.lifecycle = SimpleNamespace(is_enabled=lambda: True)
        assert _host.is_app_enabled("other-app") is False

    def test_the_hosts_seam_reads_the_install_record(self, bound_ctx: FakeCtx) -> None:
        """The real ``AppLifecycleSDK``: no install record in a test home is "off"."""
        from kiro_crew.apps.lifecycle_sdk import AppLifecycleSDK

        assert isinstance(bound_ctx.lifecycle, AppLifecycleSDK)
        assert bound_ctx.lifecycle.app_name == "auto-research"
        assert _host.is_app_enabled("auto-research") is False

    def test_only_the_backend_sdk_module_is_ever_resolved(
        self, bound_ctx: FakeCtx, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[tuple[str, str]] = []
        real = _host._host_attr
        monkeypatch.setattr(_host, "_host_attr", lambda m, n: asked.append((m, n)) or real(m, n))
        bound_ctx.lifecycle = SimpleNamespace(is_enabled=lambda: True)
        assert _host.is_app_enabled("auto-research") is True
        _host.capability_issues(_full(bound_ctx))
        _compat.awake_now()
        assert asked and {m for m, _ in asked} == {_host.SDK}


# ── the campaign worker's seams ─────────────────────────────────────────────


class TestWorkerSeams:
    def test_stop_reasons_are_the_seams_and_its_literals_without_it(
        self, bound_ctx: FakeCtx
    ) -> None:
        reasons = {"stop_directive": "x_stop", "session_start_failures": "x_s", "consecutive_failures": "x_c"}
        bound_ctx.chat_slots.nudge_stop_reasons = lambda: dict(reasons)
        assert agent_mode.stop_directive_reason() == "x_stop"
        assert agent_mode.failure_standdown_reasons() == {"x_s", "x_c"}
        bound_ctx.chat_slots = None
        assert agent_mode.stop_reasons() == STOP_REASONS

    @pytest.mark.parametrize(
        ("reason", "status"),
        [
            ("app:auto-research:campaign_complete", storage.CampaignStatus.COMPLETE),
            ("campaign_stagnant", storage.CampaignStatus.STAGNANT),
            ("app:auto-research:campaign_failed", storage.CampaignStatus.FAILED),
            ("app:other-app:campaign_complete", None),
            ("campaign_unknown", None),
            ("manual", None),
        ],
    )
    def test_a_verdict_marker_reads_under_either_spelling(
        self, reason: str, status: Any
    ) -> None:
        assert agent_mode.marker_status(reason) == status

    @pytest.mark.asyncio
    async def test_no_chat_slot_seam_fails_the_start_with_its_reason(
        self, _isolate: Path, bound_ctx: FakeCtx
    ) -> None:
        bound_ctx.chat_slots = None
        cid = h.create_campaign({"question": "A question long enough to start with"})["id"]
        h.update_campaign_status(cid, h.CampaignStatus.RUNNING)
        await agent_mode._launch_loop(_authed("PATCH", "/x", app=app_with_state(FakeState())), cid)
        campaign = h.get_campaign(cid)
        assert campaign["status"] == h.CampaignStatus.FAILED
        assert "does not give Research Lab its own chat slots" in campaign["error_message"]

    @pytest.mark.asyncio
    async def test_a_view_without_loop_control_fails_the_start(
        self, _isolate: Path, bound_ctx: FakeCtx
    ) -> None:
        bound_ctx.chat_slots = FakeChatSlots(loop_control=False)
        cid = h.create_campaign({"question": "A question long enough to start with"})["id"]
        h.update_campaign_status(cid, h.CampaignStatus.RUNNING)
        state = FakeState()
        await agent_mode._launch_loop(_authed("PATCH", "/x", app=app_with_state(state)), cid)
        campaign = h.get_campaign(cid)
        assert campaign["status"] == h.CampaignStatus.FAILED
        assert f"App Kit level {_host.LOOP_CONTROL_SDK_LEVEL}" in campaign["error_message"]
        assert state._slots == {} and bound_ctx.chat_slots.arms == []

    @pytest.mark.asyncio
    async def test_autonudge_off_fails_the_start(self, _isolate: Path, bound_ctx: FakeCtx) -> None:
        bound_ctx.chat_slots.running_autonudge = False
        cid = h.create_campaign({"question": "A question long enough to start with"})["id"]
        h.update_campaign_status(cid, h.CampaignStatus.RUNNING)
        await agent_mode._launch_loop(_authed("PATCH", "/x", app=app_with_state(FakeState())), cid)
        assert "AutoNudge is not running" in h.get_campaign(cid)["error_message"]

    @pytest.mark.asyncio
    async def test_a_legacy_worker_without_the_legacy_prefix_is_refused(
        self, _isolate: Path, bound_ctx: FakeCtx
    ) -> None:
        bound_ctx.chat_slots = FakeChatSlots(legacy_prefixes=())
        cid = h.create_campaign({"question": "A question long enough to start with"})["id"]
        storage.record_worker_slot_key(cid, f"research-{cid}")
        h.update_campaign_status(cid, h.CampaignStatus.RUNNING)
        await agent_mode._launch_loop(_authed("PATCH", "/x", app=app_with_state(FakeState())), cid)
        campaign = h.get_campaign(cid)
        assert campaign["status"] == h.CampaignStatus.FAILED
        assert f"research-{cid}" in campaign["error_message"]
        assert "Fork the campaign" in campaign["error_message"]

    @pytest.mark.asyncio
    async def test_a_legacy_worker_keeps_its_slot_and_transcript(
        self, _isolate: Path, bound_ctx: FakeCtx
    ) -> None:
        cid = h.create_campaign({"question": "A question long enough to start with"})["id"]
        storage.record_worker_slot_key(cid, f"research-{cid}")
        h.update_campaign_status(cid, h.CampaignStatus.RUNNING)
        state = FakeState()
        held = worker_slot(state, cid, legacy=True)
        state.drop(held.key)  # cold: only its transcript is saved
        await agent_mode._launch_loop(_authed("PATCH", "/x", app=app_with_state(state)), cid)
        assert state.get_slot(f"research-{cid}") is held
        assert [a["slot_key"] for a in bound_ctx.chat_slots.arms] == [f"research-{cid}"]
        assert bound_ctx.chat_slots.opened == []

    @pytest.mark.asyncio
    async def test_a_legacy_key_whose_slot_is_gone_moves_to_the_apps_own_key(
        self, _isolate: Path, bound_ctx: FakeCtx
    ) -> None:
        cid = h.create_campaign({"question": "A question long enough to start with"})["id"]
        storage.record_worker_slot_key(cid, f"research-{cid}")
        h.update_campaign_status(cid, h.CampaignStatus.RUNNING)
        state = FakeState()
        await agent_mode._launch_loop(_authed("PATCH", "/x", app=app_with_state(state)), cid)
        assert storage.worker_slot_key(cid) == f"auto-research-{cid}"
        assert [a["slot_key"] for a in bound_ctx.chat_slots.arms] == [f"auto-research-{cid}"]

    def test_a_grant_is_held_on_the_apps_slot_for_the_time_left_of_its_cap(
        self, bound_ctx: FakeCtx
    ) -> None:
        state = FakeState()
        slot = worker_slot(state, "abcd1234")
        ttl = agent_mode.grant_ttl(time.time() - 3600)
        assert 86400 - 3600 - 5 < ttl <= 86400 - 3600
        assert agent_mode.grant_worker_trust(slot.key, slot, ttl_secs=ttl) is True
        assert bound_ctx.auto_approve.holds_made == [("campaign-abcd1234", ttl)]
        assert agent_mode.worker_trust_revoked(slot.key, slot) is False
        bound_ctx.auto_approve.revoke("campaign-abcd1234")
        assert agent_mode.worker_trust_revoked(slot.key, slot) is True
        assert agent_mode.worker_needs_grant(slot.key, slot) is False

    def test_a_spent_cap_grants_nothing(self, bound_ctx: FakeCtx) -> None:
        slot = worker_slot(FakeState(), "abcd1234")
        assert agent_mode.grant_worker_trust(slot.key, slot, ttl_secs=0) is False
        assert bound_ctx.auto_approve.holds_made == []

    def test_a_refused_grant_is_not_asked_again_on_the_same_slot(self, bound_ctx: FakeCtx) -> None:
        bound_ctx.auto_approve.refuse = True
        slot = worker_slot(FakeState(), "abcd1234")
        assert agent_mode.grant_worker_trust(slot.key, slot, ttl_secs=60) is False
        assert agent_mode.worker_needs_grant(slot.key, slot) is False
        assert agent_mode.worker_trust_revoked(slot.key, slot) is False
        assert agent_mode.worker_needs_grant(slot.key, worker_slot(FakeState(), "abcd1234")) is True

    def test_without_holds_a_revoke_is_never_detected_and_never_granted_back(
        self, bound_ctx: FakeCtx
    ) -> None:
        bound_ctx.auto_approve = FakeAutoApprove(with_holds=False)
        slot = worker_slot(FakeState(), "abcd1234")
        assert agent_mode.grant_worker_trust(slot.key, slot, ttl_secs=60) is True
        bound_ctx.auto_approve.revoke("campaign-abcd1234")
        assert agent_mode.worker_trust_revoked(slot.key, slot) is False
        assert agent_mode.worker_needs_grant(slot.key, slot) is False
        # A new slot object (a gateway restart) is granted again.
        assert agent_mode.worker_needs_grant(slot.key, worker_slot(FakeState(), "abcd1234")) is True

    def test_no_grant_handle_grants_nothing_and_releases_nothing(self, bound_ctx: FakeCtx) -> None:
        bound_ctx.auto_approve = None
        slot = worker_slot(FakeState(), "abcd1234")
        assert agent_mode.grant_worker_trust(slot.key, slot, ttl_secs=60) is False
        agent_mode.release_worker_trust(slot.key, slot)


# ── lifecycle hooks ─────────────────────────────────────────────────────────


class TestShutdown:
    @pytest.mark.asyncio
    async def test_on_shutdown_leaves_the_loops_to_the_gateway_and_forgets_the_grants(
        self, bound_ctx: FakeCtx
    ) -> None:
        """A disable stops the app's loops (``app_disabled``) and revokes its grants at
        the gateway, so the hook pauses nothing; it forgets the app's grant records, so
        the next start grants again instead of reading the revoke as a person's."""
        state = FakeState()
        slot = worker_slot(state, "abcd1234")
        service = bound_ctx.chat_slots.service
        loop = await service.add(slot_key=slot.key, message="go")
        assert agent_mode.grant_worker_trust(slot.key, slot, ttl_secs=60)
        bound_ctx.http_app = app_with_state(state)

        await h.on_shutdown(bound_ctx)
        bound_ctx.auto_approve.revoke_app()

        assert loop.active is True and service.removed == []
        assert agent_mode.worker_trust_revoked(slot.key, slot) is False
        assert agent_mode.worker_needs_grant(slot.key, slot) is True

    @pytest.mark.asyncio
    async def test_on_shutdown_without_the_gateway_application_still_stops(
        self, bound_ctx: FakeCtx
    ) -> None:
        bound_ctx.http_app = None
        await h.on_shutdown(bound_ctx)
        assert h._watchdog_task is None


# ── GET /models ─────────────────────────────────────────────────────────────


class TestModelsRoute:
    @pytest.mark.asyncio
    async def test_answers_with_the_dashboards_model_list_as_is(self, bound_ctx: FakeCtx) -> None:
        seen: list[web.Request] = []

        async def _model_list(request: web.Request) -> web.Response:
            seen.append(request)
            return web.json_response([{"name": "auto"}, {"name": "model-x"}])

        bound_ctx.model_list = _model_list
        req = _authed("GET", "/api/apps/auto-research/models?backend=kiro")
        resp = await h._handle_models(req)
        assert json.loads(resp.body) == [{"name": "auto"}, {"name": "model-x"}]
        assert seen == [req]

    @pytest.mark.asyncio
    async def test_without_the_seam_only_the_default_is_offered(self, bound_ctx: FakeCtx) -> None:
        bound_ctx.model_list = None
        resp = await h._handle_models(_authed("GET", "/api/apps/auto-research/models"))
        assert json.loads(resp.body) == [{"name": "auto", "description": ""}]

    @pytest.mark.asyncio
    async def test_unauthenticated_is_refused_before_the_host_is_asked(
        self, bound_ctx: FakeCtx
    ) -> None:
        async def _never(request: Any) -> Any:
            raise AssertionError("host asked for an unauthenticated caller")

        bound_ctx.model_list = _never
        resp = await h._handle_models(make_mocked_request("GET", "/api/apps/auto-research/models"))
        assert resp.status == 401


# ── the declared host routes ────────────────────────────────────────────────


class TestGatewayCalls:
    @pytest.mark.asyncio
    async def test_no_origin_or_no_token_refuses_the_call(self, bound_ctx: FakeCtx) -> None:
        with pytest.raises(_gateway_api.GatewayUnavailable, match="no token or origin"):
            await _gateway_api.list_artifacts()
        bound_ctx.gateway_origin = lambda: ""

        async def _token() -> str:
            return "t"

        bound_ctx.app_token = _token
        with pytest.raises(_gateway_api.GatewayUnavailable, match="no loopback origin"):
            await _gateway_api.list_artifacts()

    @pytest.mark.asyncio
    async def test_a_disabled_app_gets_no_token_and_the_call_is_refused(
        self, bound_ctx: FakeCtx
    ) -> None:
        async with FakeGateway(token="") as gateway:
            gateway.bind(bound_ctx)
            with pytest.raises(_gateway_api.GatewayUnavailable, match="no token"):
                await _gateway_api.list_artifacts()
            assert gateway.requests == []

    @pytest.mark.asyncio
    async def test_the_token_rides_in_the_gateways_session_cookie_for_its_port(
        self, bound_ctx: FakeCtx
    ) -> None:
        async with FakeGateway() as gateway:
            gateway.bind(bound_ctx)
            answer = await _gateway_api.upload_knowledge("research-lab-abcd1234.md", "# findings")
            assert answer.status == 200 and answer.body["source_id"]
            (sent,) = gateway.of("ingest")
            port = gateway.server.port
            assert sent["cookie"] == f"mc_token_{port}=app-token"
            assert sent["field"] == "file"
            assert sent["filename"] == "research-lab-abcd1234.md"
            assert sent["content"] == "# findings"

    @pytest.mark.asyncio
    async def test_an_unreachable_gateway_is_unavailable(self, bound_ctx: FakeCtx) -> None:
        async with FakeGateway() as gateway:
            origin = gateway.origin
        bound_ctx.gateway_origin = lambda: origin

        async def _token() -> str:
            return "t"

        bound_ctx.app_token = _token
        with pytest.raises(_gateway_api.GatewayUnavailable, match="could not be reached"):
            await _gateway_api.list_artifacts()


def test_make_ctx_matches_the_gateways_data_dir_shape(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    assert ctx.data_dir == tmp_path / "apps" / "auto-research" / "data"
    assert ctx.sdk_level >= _host.LOOP_CONTROL_SDK_LEVEL
