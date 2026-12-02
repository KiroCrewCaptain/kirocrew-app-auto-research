"""The auto_research worker loop: opening, titling, pinning, granting and arming the
worker through ``ctx.chat_slots`` and ``ctx.auto_approve``, refusing a launch the
gateway cannot run, and pausing or stopping its AutoNudge loop.
``test_auto_research.py`` heads the suite and lists its parts.

The seams are the stand-ins of ``host_seam_fakes.py``, bound on every test's
context: they answer the way ``ctx.chat_slots`` (with App Kit level 37's
``nudges().update``) and ``ctx.auto_approve`` do.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from auto_research_helpers import isolate_fixture  # noqa: F401 - fixture
from host_seam_fakes import FakeSlot, FakeState, bound_seams, worker_slot

from backend import handlers as _h
from backend.campaign import LOGGER_NAME, agent_mode, storage
from backend.handlers import create_campaign

_QUESTION = "Research question about something here"


def _request(state: Any) -> SimpleNamespace:
    """A route request whose application carries the dashboard *state*."""
    return SimpleNamespace(app={"state": state})


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch):
    """The bound fakes over one dashboard state: ``(state, slots, grants, service)``.

    The gateway's AutoNudge view defaults to its own dashboard state when the app
    passes none (``_prepare_loop_launch`` and ``_stop_loop`` ask without one), so the
    stand-in answers over this state either way.
    """
    state = FakeState()
    slots, grants, service = bound_seams()
    monkeypatch.setattr(
        _h, "_autonudge_instance", lambda st=None: slots.nudges(st if st is not None else state)
    )
    return state, slots, grants, service


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    events: list[dict] = []
    monkeypatch.setattr(_h, "_emit_sse", events.append)
    return events


@pytest.fixture
def audited(bound_ctx) -> list[str]:
    """The audit operations the campaign engine records through ``ctx.audit``."""
    operations: list[str] = []
    bound_ctx.audit = SimpleNamespace(record=lambda op, _outcome, **_kw: operations.append(op))
    return operations


def _campaign(**config: Any) -> str:
    return create_campaign({"question": _QUESTION, "sources": ["web"], **config})["id"]


def _failed_with(cid: str) -> str:
    campaign = _h.get_campaign(cid)
    assert campaign is not None
    assert campaign["status"] == _h.CampaignStatus.FAILED
    return campaign["error_message"] or ""


# --- Worker loop launch ---


class TestLoopLaunch:
    @pytest.mark.asyncio
    async def test_launch_clears_tombstone_before_slow_marker_cleanup(self, monkeypatch):
        """A crash after settlement but before loop removal must not let the
        previous run's source tombstone stop a resumed run again."""
        order = []
        svc = MagicMock()
        svc.get_by_slot.return_value = SimpleNamespace(
            id="stale-stop",
            active=False,
            stopped_reason=agent_mode.stop_directive_reason(),
        )
        svc.remove = AsyncMock(side_effect=lambda _loop_id: order.append("tombstone"))
        monkeypatch.setattr(_h, "_autonudge_instance", lambda *_: svc)
        monkeypatch.setattr(_h, "_clear_worker_done_marker", lambda _cid: order.append("marker"))

        await _h._launch_loop(SimpleNamespace(app={}), "a1b2c3d4")

        svc.remove.assert_awaited_once_with("stale-stop")
        assert order == ["tombstone", "marker"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stopped_reason", "consumed"),
        [
            ("autonudge_stop", True),
            ("consecutive_failures", True),
            ("session_start_failures", True),
            ("runtime_budget", True),
            ("cycle_cap", True),
            # The marker a settlement leaves: the gateway's spelling and the built-in's.
            ("app:auto-research:campaign_complete", True),
            ("campaign_complete", True),
            ("app:auto-research:campaign_stagnant", True),
            ("campaign_stagnant", True),
            # A pause or a disable is not a finished run: the new loop replaces it.
            ("manual", False),
            ("app_disabled", False),
            ("app:auto-research:campaign_failed", False),
        ],
    )
    async def test_a_new_run_does_not_inherit_the_previous_runs_end(
        self, worker, stopped_reason: str, consumed: bool
    ):
        state, _slots, _grants, service = worker
        slot = worker_slot(state, "a1b2c3d4")
        loop = await service.add(slot_key=slot.key, message="run")
        await service.update(loop.id, active=False, stopped_reason=stopped_reason)

        await _h._prepare_loop_launch("a1b2c3d4")

        assert (service.get_by_slot(slot.key) is None) is consumed

    @pytest.mark.asyncio
    async def test_launch_opens_grants_and_arms_the_worker(self, worker, audited):
        state, slots, grants, service = worker
        cid = _campaign()

        await _h._launch_loop(_request(state), cid)

        key = f"auto-research-{cid}"
        (opened,) = slots.opened
        assert opened["key"] == key
        assert opened["agent"] == "kirocrew-research"
        (arm,) = slots.arms
        assert arm["slot_key"] == key
        assert cid in arm["message"]
        assert arm["idle_secs"] == _h.DEFAULT_IDLE_SECS
        assert arm["max_cycles"] == 30
        assert arm["stop_sentinel_path"].endswith("STOP")
        assert service.get_by_slot(key).source == "app:auto-research"
        # The worker is auto-approved through the app's own bounded grant, so the
        # loop does not stall on tool prompts.
        slot = state.get_slot(key)
        held, ttl = grants.grants[f"campaign-{cid}"]
        assert held is slot
        assert 0 < ttl <= 24 * 3600
        assert "campaign_auto_approve" in audited
        # The key is recorded on the row, so every later run uses the same worker.
        assert storage.worker_slot_key(cid) == key
        assert (_h.get_campaign(cid) or {})["status"] != _h.CampaignStatus.FAILED

    @pytest.mark.asyncio
    async def test_a_refused_grant_still_arms_the_worker_and_audits_nothing(
        self, worker, audited
    ):
        """A policy that denies auto-approve leaves the worker on interactive
        approval; the run still starts, and no auto-approve row is written."""
        state, slots, grants, _service = worker
        grants.refuse = True
        cid = _campaign()

        await _h._launch_loop(_request(state), cid)

        assert len(slots.arms) == 1
        assert grants.grants == {}
        assert "campaign_auto_approve" not in audited

    @pytest.mark.asyncio
    async def test_launch_pins_campaign_model_on_a_new_slot(self, worker):
        state, slots, _grants, _service = worker
        cid = _campaign(model="test-model-x")

        await _h._launch_loop(_request(state), cid)

        assert slots.opened[0]["model"] == "test-model-x"
        assert state.get_slot(f"auto-research-{cid}").model == "test-model-x"

    @pytest.mark.asyncio
    async def test_launch_repins_campaign_model_on_an_existing_slot(self, worker):
        # An existing slot keeps its model, so a resume re-pins it: the campaign
        # row stays the single source of truth for the worker's model.
        state, slots, _grants, _service = worker
        cid = _campaign(model="test-model-x")
        slot = worker_slot(state, cid, model="stale-previous-model")

        await _h._launch_loop(_request(state), cid)

        assert slots.opened == []
        assert slots.model_sets == [(slot.key, "test-model-x")]
        assert slot.model == "test-model-x"
        assert agent_mode.pending_model(slot.key) is None

    @pytest.mark.asyncio
    async def test_a_model_pick_waits_for_the_running_turn(self, worker):
        """``set_model`` lands between turns only: a running slot keeps its model and
        the pick waits for the watchdog to apply it."""
        state, slots, _grants, _service = worker
        cid = _campaign(model="test-model-x")
        slot = worker_slot(state, cid, model="stale-previous-model", running=True)

        await _h._launch_loop(_request(state), cid)

        assert slot.model == "stale-previous-model"
        assert agent_mode.pending_model(slot.key) == "test-model-x"
        assert len(slots.arms) == 1

    @pytest.mark.asyncio
    async def test_launch_defaults_to_inherit_model(self, worker):
        # No explicit pick -> '' is threaded through, meaning the slot inherits
        # the research agent's / backend's default resolution.
        state, slots, _grants, _service = worker
        cid = _campaign()

        await _h._launch_loop(_request(state), cid)

        assert slots.opened[0]["model"] == ""
        assert state.get_slot(f"auto-research-{cid}").model == ""

    @pytest.mark.asyncio
    async def test_launch_sets_slot_title_from_campaign_name(self, worker):
        # The worker slot is AutoNudge-driven (its messages are not "user" ones), so
        # the auto-titler never fires and the slot would show the "New Session…"
        # placeholder. _launch_loop titles it from the campaign's human name, which
        # the seam stores redacted, persists and pushes to the sidebar.
        state, _slots, _grants, _service = worker
        cid = create_campaign(
            {
                "name": "SQLite vs Postgres deep dive",
                "question": "Compare SQLite and PostgreSQL for desktop apps",
                "sources": ["web"],
            }
        )["id"]

        await _h._launch_loop(_request(state), cid)

        slot = state.get_slot(f"auto-research-{cid}")
        assert slot.title == "SQLite vs Postgres deep dive"
        assert slot._titled is True
        assert state.title_pushes == [(slot.key, "SQLite vs Postgres deep dive")]

    @pytest.mark.asyncio
    async def test_a_withheld_title_still_arms_the_worker(self, worker, bound_ctx):
        # The seam withholds a title it cannot redact; that must never leave the
        # campaign running without its worker armed.
        state, slots, grants, _service = worker
        cid = _campaign()

        class _Broken:
            def outbound(self, text: str) -> Any:
                raise RuntimeError("companion did not compose")

        bound_ctx.scrub = _Broken()

        await _h._launch_loop(_request(state), cid)

        slot = state.get_slot(f"auto-research-{cid}")
        assert slot.title == ""
        assert slot._titled is False
        assert [a["slot_key"] for a in slots.arms] == [slot.key]
        assert f"campaign-{cid}" in grants.grants

    @pytest.mark.asyncio
    async def test_launch_title_fails_closed_without_redactors(self, worker, monkeypatch):
        # The campaign name is user-controlled. If the security redactors are
        # unavailable (_HAS_SECURITY False), the title MUST fall back to the
        # non-user-derived key rather than persisting/broadcasting raw input.
        state, _slots, _grants, _service = worker
        cid = _campaign(name="http://evil.example/leak?token=abc")
        monkeypatch.setattr(_h, "_HAS_SECURITY", False)

        await _h._launch_loop(_request(state), cid)

        slot = state.get_slot(f"auto-research-{cid}")
        assert slot.title == f"auto-research-{cid}"
        assert "evil.example" not in slot.title

    @pytest.mark.asyncio
    async def test_launch_writes_brief(self, worker):
        state, _slots, _grants, _service = worker
        cid = create_campaign(
            {
                "question": "Compare SQLite and PostgreSQL for desktop apps",
                "sub_questions": ["concurrency model?", "deployment tradeoffs?"],
                "sources": ["web"],
                "success_criteria": "tests pass and build is green",
            }
        )["id"]

        await _h._launch_loop(_request(state), cid)

        brief = (_h._campaign_dir(cid) / "brief.md").read_text(encoding="utf-8")
        assert "Compare SQLite and PostgreSQL" in brief
        assert "concurrency model?" in brief
        assert "Definition of Done" in brief
        assert "tests pass and build is green" in brief


class TestLaunchRefusals:
    """A launch the gateway cannot run settles the campaign FAILED with the reason the
    page shows, as workflow mode does without its seam, and arms nothing."""

    @pytest.mark.asyncio
    async def test_without_the_chat_slot_seam(self, worker, bound_ctx, emitted, caplog):
        state, _slots, _grants, _service = worker
        cid = _campaign()
        bound_ctx.chat_slots = None
        with caplog.at_level("WARNING", logger=LOGGER_NAME):
            await _h._launch_loop(_request(state), cid)
        assert "its own chat slots" in _failed_with(cid)
        assert emitted == [{"type": "failed", "campaign_id": cid}]
        assert not (_h._campaign_dir(cid) / "brief.md").exists()
        assert f"cannot launch the worker for {cid}" in caplog.text

    @pytest.mark.asyncio
    async def test_without_the_dashboard_state(self, worker, emitted):
        cid = _campaign()
        await _h._launch_loop(SimpleNamespace(app={}), cid)
        assert "dashboard" in _failed_with(cid)
        assert not (_h._campaign_dir(cid) / "brief.md").exists()

    @pytest.mark.asyncio
    async def test_when_autonudge_is_not_running(self, worker, emitted):
        state, slots, _grants, _service = worker
        slots.running_autonudge = False
        cid = _campaign()
        await _h._launch_loop(_request(state), cid)
        assert "AutoNudge is not running" in _failed_with(cid)
        assert slots.arms == [] and slots.opened == []

    @pytest.mark.asyncio
    async def test_on_a_host_that_cannot_pause_or_revive_the_apps_loops(self, worker, emitted):
        state, slots, _grants, _service = worker
        slots.loop_control = False  # a view without App Kit level 37's update
        cid = _campaign()
        await _h._launch_loop(_request(state), cid)
        assert "App Kit level 37" in _failed_with(cid)
        assert slots.arms == [] and slots.opened == []

    @pytest.mark.asyncio
    async def test_a_refused_arm_fails_the_campaign_and_ends_the_grant(self, worker, emitted):
        state, slots, grants, _service = worker
        slots.arm_error = ("message too long", 400)
        cid = _campaign()
        await _h._launch_loop(_request(state), cid)
        assert "loop was refused (message too long)" in _failed_with(cid)
        assert grants.grants == {}
        assert f"campaign-{cid}" in grants.released

    @pytest.mark.asyncio
    async def test_a_slot_under_the_key_that_is_not_the_apps_is_refused(self, worker, emitted):
        state, slots, _grants, _service = worker
        cid = _campaign()
        state.add(FakeSlot(key=f"auto-research-{cid}", _app=""))  # a person's chat
        await _h._launch_loop(_request(state), cid)
        assert "worker slot is refused" in _failed_with(cid)
        assert slots.arms == []


class TestLegacyWorkerKey:
    """A campaign whose worker the built-in opened keeps ``research-<cid>``, reached
    under the legacy prefix Kiro Crew's pin row names; it never gets a new slot there."""

    @pytest.mark.asyncio
    async def test_a_live_legacy_slot_is_driven_where_it_is(self, worker):
        state, slots, grants, _service = worker
        cid = _campaign()
        storage.record_worker_slot_key(cid, f"research-{cid}")
        slot = worker_slot(state, cid, legacy=True)

        await _h._launch_loop(_request(state), cid)

        assert slots.opened == []
        assert [a["slot_key"] for a in slots.arms] == [slot.key]
        assert grants.grants[f"campaign-{cid}"][0] is slot

    @pytest.mark.asyncio
    async def test_a_saved_legacy_transcript_is_restored_not_recreated(self, worker):
        state, slots, _grants, _service = worker
        cid = _campaign()
        storage.record_worker_slot_key(cid, f"research-{cid}")
        state.saved[f"research-{cid}"] = FakeSlot(key=f"research-{cid}")

        await _h._launch_loop(_request(state), cid)

        assert slots.opened == []
        assert state.get_slot(f"research-{cid}") is not None
        assert [a["slot_key"] for a in slots.arms] == [f"research-{cid}"]

    @pytest.mark.asyncio
    async def test_a_legacy_worker_that_is_gone_continues_under_the_apps_own_key(self, worker):
        state, slots, _grants, _service = worker
        cid = _campaign()
        storage.record_worker_slot_key(cid, f"research-{cid}")

        await _h._launch_loop(_request(state), cid)

        assert [o["key"] for o in slots.opened] == [f"auto-research-{cid}"]
        assert [a["slot_key"] for a in slots.arms] == [f"auto-research-{cid}"]
        assert storage.worker_slot_key(cid) == f"auto-research-{cid}"

    @pytest.mark.asyncio
    async def test_without_the_legacy_prefix_the_start_is_refused(self, worker, emitted):
        state, slots, _grants, _service = worker
        slots.legacy_prefixes = ()  # a host whose pin row names no legacy prefix
        cid = _campaign()
        storage.record_worker_slot_key(cid, f"research-{cid}")
        worker_slot(state, cid, legacy=True)

        await _h._launch_loop(_request(state), cid)

        message = _failed_with(cid)
        assert f"research-{cid}" in message and "Fork the campaign" in message
        assert slots.arms == []


# --- Pause and stop ---


class TestStopLoop:
    @pytest.mark.asyncio
    async def test_stop_removes_loop(self, worker):
        state, _slots, _grants, service = worker
        slot = worker_slot(state, "a1b2c3d4")
        loop = await service.add(slot_key=slot.key, message="run", idle_secs=60)
        await _h._stop_loop("a1b2c3d4", remove=True)
        assert service.get_by_slot(slot.key) is None
        # No reason was given, so the removal names none.
        assert service.removed == [(loop.id, "")]

    @pytest.mark.asyncio
    async def test_stop_names_its_reason(self, worker):
        state, _slots, _grants, service = worker
        slot = worker_slot(state, "a1b2c3d4")
        loop = await service.add(slot_key=slot.key, message="run", idle_secs=60)
        await _h._stop_loop("a1b2c3d4", remove=True, stop_reason="campaign_stopped")
        assert service.removed == [(loop.id, "campaign_stopped")]

    @pytest.mark.asyncio
    async def test_a_legacy_workers_loop_is_found_under_its_key(self, worker):
        state, _slots, _grants, service = worker
        slot = worker_slot(state, "a1b2c3d4", legacy=True)
        await service.add(slot_key=slot.key, message="run", idle_secs=60)
        await _h._stop_loop("a1b2c3d4", remove=True)
        assert service.get_by_slot(slot.key) is None

    @pytest.mark.asyncio
    async def test_pause_deactivates_loop(self, worker):
        state, _slots, _grants, service = worker
        slot = worker_slot(state, "a1b2c3d4")
        loop = await service.add(slot_key=slot.key, message="run", idle_secs=60)
        await _h._stop_loop("a1b2c3d4", remove=False)
        assert service.get_by_slot(slot.key) is loop
        assert loop.active is False
        # A plain pause: the stop the watchdog revives after a Resume or re-enable.
        assert loop.stopped_reason == "manual"

    @pytest.mark.asyncio
    async def test_pause_on_a_host_without_loop_control_removes_the_loop(self, worker):
        """A pause that left the loop nudging would be no pause: without the view's
        ``update`` the loop is removed, and a Resume arms a new one."""
        state, slots, _grants, service = worker
        slots.loop_control = False
        slot = worker_slot(state, "a1b2c3d4")
        await service.add(slot_key=slot.key, message="run", idle_secs=60)
        await _h._stop_loop("a1b2c3d4", remove=False)
        assert service.get_by_slot(slot.key) is None

    @pytest.mark.asyncio
    async def test_no_autonudge_view_is_a_no_op(self, monkeypatch):
        monkeypatch.setattr(_h, "_autonudge_instance", lambda *_: None)
        await _h._stop_loop("a1b2c3d4", remove=True)  # must not raise


class TestShutdownForgetsWorkerGrants:
    @pytest.mark.asyncio
    async def test_a_disable_does_not_read_as_a_persons_revoke_after_re_enable(
        self, worker, bound_ctx
    ):
        """A disable ends the app's grants at the gateway; ``on_shutdown`` drops the
        app's own records, so after the re-enable the watchdog grants the worker
        again instead of parking the campaign as revoked."""
        state, _slots, grants, _service = worker
        slot = worker_slot(state, "a1b2c3d4")
        assert agent_mode.grant_worker_trust(slot.key, slot, ttl_secs=3600)
        grants.revoke_app()

        await _h.on_shutdown(bound_ctx)

        assert agent_mode.worker_trust_revoked(slot.key, slot) is False
        assert agent_mode.worker_needs_grant(slot.key, slot) is True
