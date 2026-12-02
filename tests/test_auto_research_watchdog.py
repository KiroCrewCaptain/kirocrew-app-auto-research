"""The auto_research watchdog: the unresponsive deadline, the cycle-file and finding
helpers it reads, terminal settlement (the stop tombstone, cancellation and loop
removal), and the worker's grant and loop through the public seams.
``test_auto_research.py`` heads the suite and lists its parts.

The worker's chat slot, its AutoNudge loop and its auto-approve grant are the fakes
of ``host_seam_fakes.py``, which answer the way ``ctx.chat_slots`` and
``ctx.auto_approve`` do: the AutoNudge view lists only loops on live slots the app
owns, a verdict marker is stored as ``app:auto-research:campaign_<status>``, a plain
pause records ``manual``, and a revival applies only to a ``manual`` or
``app_disabled`` stop. ``FakeAutoNudge`` is the gateway's own store, through which a
test puts a host-side stop (a stand-down, a disable, a spent bound) on a loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from auto_research_helpers import isolate_fixture  # noqa: F401 - fixture
from host_seam_fakes import STOP_REASONS, FakeSlot, FakeState, bound_seams, worker_slot
from synthetic_credentials_helpers import github_classic

from backend.campaign import agent_mode, storage
from backend.handlers import (
    CampaignStatus,
    create_campaign,
    get_campaign,
    update_campaign_status,
)
from kiro_crew.testing.clock import ManualClock
from kiro_crew.testing.fixtures import one_pool_thread  # noqa: F401 (fixture)
from kiro_crew.testing.wait import async_wait_until, await_until, default_timeout, finished

#: How the gateway stores this app's verdict marker on a paused loop.
_MARKER = "app:auto-research:"


def _worker(monkeypatch, h, cid: str, *, legacy: bool = False, record: bool = True, **fields):
    """A live worker slot for campaign *cid*, and the AutoNudge view over its state.

    The view is the one ``ctx.chat_slots.nudges(state)`` answers, and it is what the
    app's ``_autonudge_instance`` resolves to with or without the state argument.
    With *record* the campaign row names the slot's key, as a launch records it.
    """
    slots, grants, svc = bound_seams()
    state = FakeState()
    slot = worker_slot(state, cid, legacy=legacy, **fields)
    if record:
        storage.record_worker_slot_key(cid, slot.key)
    view = slots.nudges(state)
    monkeypatch.setattr(h, "_autonudge_instance", lambda *_: view)
    return SimpleNamespace(
        state=state, slot=slot, key=slot.key, view=view, svc=svc, grants=grants, slots=slots
    )


def _running_campaign(**config) -> str:
    cfg = {"question": "Research a sufficiently detailed question here", "sources": ["web"]}
    cfg.update(config)
    cid = create_campaign(cfg)["id"]
    update_campaign_status(cid, CampaignStatus.RUNNING)
    return cid


def _backdate(h, cid: str, started_at: float) -> None:
    db = h._get_db()
    db.execute("UPDATE campaigns SET started_at=? WHERE id=?", (started_at, cid))
    db.commit()
    db.close()


def _revivals(view) -> list[str]:
    """The loop ids the app asked the gateway to revive."""
    return [loop_id for loop_id, active, _reason in view.updates if active is True]


# --- Watchdog unresponsive grace ---


class TestUnresponsiveDeadline:
    def test_generous_floor_and_scaling(self):
        from backend.handlers import (
            _FIRST_CYCLE_GRACE_SECS,
            _unresponsive_deadline,
        )

        # Small idle -> generous floor (deep research cycles take minutes), not
        # the tight idle*2 that falsely failed healthy slow cycles.
        assert _unresponsive_deadline(60) == _FIRST_CYCLE_GRACE_SECS
        # Large idle scales above the floor.
        assert _unresponsive_deadline(400) == 800


def _drive_watchdog_polls(monkeypatch, h, polls: int = 2, on_poll=None) -> None:
    """Let ``h._watchdog_loop`` run *polls* passes, then cancel it at the next poll.

    The loop paces itself with ``asyncio.sleep(POLL_INTERVAL)``; this replaces that
    sleep for the test, so no real time passes. ``on_poll(n)`` runs before pass *n*.
    """
    calls = 0

    async def _poll(_seconds):
        nonlocal calls
        calls += 1
        if calls > polls:
            raise asyncio.CancelledError
        if on_poll is not None:
            on_poll(calls)

    # flake-ok: the one place these watchdog tests replace the loop's pacing sleep, under monkeypatch, so no real time passes
    monkeypatch.setattr(h.asyncio, "sleep", _poll)


class TestWatchdogFailureStandDown:
    """AutoNudge stands a loop down after repeated failed cycles or session
    starts. Re-arming it resets both streaks, so the watchdog must settle the
    campaign instead of reviving the loop like an app-disable pause."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason_name", ["consecutive_failures", "session_start_failures"])
    async def test_stand_down_settles_campaign_instead_of_reviving(
        self, _isolate: Path, monkeypatch, reason_name: str
    ):
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        # The gateway's own stand-down, recorded on its store.
        await w.svc.update(loop.id, active=False, stopped_reason=STOP_REASONS[reason_name])
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h)

        await h._watchdog_loop({"state": w.state})

        settled = get_campaign(cid)
        assert settled["status"] == CampaignStatus.FAILED
        assert "stood down" in (settled["error_message"] or "")
        # Revival would have reset the streak and armed another doomed cycle;
        # the spent loop is removed instead.
        assert w.svc.get_by_slot(w.key) is None
        assert loop.active is False
        assert _revivals(w.view) == []

    def test_stand_down_with_done_marker_is_still_a_failure(self, _isolate: Path):
        from backend.handlers import _stalled_campaign_verdict

        cid = "a1b2c3d4"
        findings = _isolate / "research" / cid / "findings"
        findings.mkdir(parents=True)
        finding = findings / "cycle_002.json"
        finding.write_text(json.dumps({"summary": "partial", "verification": None}))
        (_isolate / "research" / cid / "worker_done.json").write_text('{"reason": "old"}')

        status, message = _stalled_campaign_verdict(
            cid, [finding], stopped_reason=STOP_REASONS["consecutive_failures"]
        )

        assert status == CampaignStatus.FAILED
        assert "stood down" in (message or "")

    def test_the_stand_down_reasons_are_the_gateways_names(self):
        assert agent_mode.stop_directive_reason() == STOP_REASONS["stop_directive"]
        assert agent_mode.failure_standdown_reasons() == {
            STOP_REASONS["consecutive_failures"],
            STOP_REASONS["session_start_failures"],
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("legacy", [False, True], ids=["app-key", "legacy-key"])
    async def test_launch_clears_a_stand_down_record(self, monkeypatch, legacy):
        """A resumed run must not inherit the previous run's stand-down, which
        the watchdog would otherwise settle as this run's failure."""
        from backend import handlers as h

        w = _worker(monkeypatch, h, "a1b2c3d4", legacy=legacy, record=False)
        stood_down = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(
            stood_down.id, active=False, stopped_reason=STOP_REASONS["session_start_failures"]
        )
        other_slot = worker_slot(w.state, "0badc0de")
        other = await w.svc.add(slot_key=other_slot.key, message="other", idle_secs=60)
        monkeypatch.setattr(h, "_clear_worker_done_marker", lambda _cid: None)

        await h._launch_loop(SimpleNamespace(app={}), "a1b2c3d4")

        assert w.svc.get_by_slot(w.key) is None
        assert w.svc.list_all() == [other]


class TestWatchdogStopTombstone:
    @pytest.mark.asyncio
    async def test_terminal_status_persistence_runs_off_event_loop(self, monkeypatch):
        """SQLite/sidecar persistence cannot block the watchdog's event loop."""
        from backend import handlers as h

        monkeypatch.setattr(
            h,
            "_stalled_campaign_verdict",
            lambda _cid, _files, *, stopped_reason="": (CampaignStatus.STOPPED, None),
        )

        persisted_off_loop = False

        def _persist(_cid, _status, **_kwargs):
            nonlocal persisted_off_loop
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                persisted_off_loop = True
            else:
                pytest.fail("campaign status persistence ran on the event loop")

        monkeypatch.setattr(h, "update_campaign_status", _persist)
        monkeypatch.setattr(h, "_campaign_run_is_current", lambda _cid, _started: True)
        monkeypatch.setattr(h, "_stop_loop", AsyncMock())
        monkeypatch.setattr(h, "_emit_sse", lambda _event: None)

        last_counts = {"a1b2c3d4": 1}
        last_ts = {"a1b2c3d4": 1.0}
        await h._settle_campaign_from_watchdog(
            "a1b2c3d4",
            [],
            last_counts,
            last_ts,
            observed_started_at=1.0,
        )

        assert persisted_off_loop
        assert last_counts == {}
        assert last_ts == {}

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("one_pool_thread")
    async def test_cancellation_waits_for_persisted_loop_removal(self, monkeypatch):
        """Shutdown cannot split terminal status from loop cleanup."""
        from backend import handlers as h

        cid = "a1b2c3d4"
        w = _worker(monkeypatch, h, cid, record=False)
        loop = await w.svc.add(slot_key=w.key, message="watch", idle_secs=60)
        monkeypatch.setattr(
            h,
            "_stalled_campaign_verdict",
            lambda _cid, _files, *, stopped_reason="": (CampaignStatus.STOPPED, None),
        )

        status_write_started = threading.Event()
        release_status_write = threading.Event()

        def _persist(_cid, _status, **_kwargs):
            status_write_started.set()
            assert release_status_write.wait(
                timeout=default_timeout()
            ), "the test never released the status write"

        monkeypatch.setattr(h, "update_campaign_status", _persist)
        monkeypatch.setattr(h, "_campaign_run_is_current", lambda _cid, _started: True)
        task = asyncio.create_task(
            h._settle_campaign_from_watchdog(cid, [], {}, {}, observed_started_at=1.0)
        )
        pending_at_removal: list[bool] = []
        real_remove = w.svc.remove

        async def _remove(loop_id: str, *, stop_reason: str = "") -> bool:
            # The removal starts after the release, which follows the cancel, so the
            # cancel has been delivered to the settlement task by the time it runs.
            pending_at_removal.append(not task.done())
            return await real_remove(loop_id, stop_reason=stop_reason)

        monkeypatch.setattr(w.svc, "remove", _remove)
        await async_wait_until(
            status_write_started.is_set,
            describe=lambda: "the terminal status write never started",
        )

        task.cancel()
        release_status_write.set()
        with pytest.raises(asyncio.CancelledError):
            await await_until(task, what="the cancelled settlement finishing")

        assert pending_at_removal == [True]
        assert w.svc.get_by_slot(w.key) is None
        # The loop was paused with the run's verdict before the status committed,
        # so a crash between the two leaves a loop the gateway will not revive.
        assert loop.active is False
        assert loop.stopped_reason == f"{_MARKER}campaign_stopped"

    @pytest.mark.asyncio
    async def test_slow_settlement_cannot_remove_resumed_replacement(self, monkeypatch):
        """Terminal cleanup is bound to the loop that produced the signal.

        Once terminal status is visible, Resume may replace the old slot-bound
        loop while settlement is still finishing its persistence work. Cleanup
        must not re-resolve the slot and remove that replacement.
        """
        from backend import handlers as h

        cid = "a1b2c3d4"
        w = _worker(monkeypatch, h, cid, record=False)
        old_loop = await w.svc.add(slot_key=w.key, message="old run", idle_secs=60)
        monkeypatch.setattr(
            h,
            "_stalled_campaign_verdict",
            lambda _cid, _files, *, stopped_reason="": (CampaignStatus.STOPPED, None),
        )

        status_write_started = threading.Event()
        release_status_write = threading.Event()

        def _persist(_cid, _status, **_kwargs):
            status_write_started.set()
            assert release_status_write.wait(
                timeout=default_timeout()
            ), "the test never released the status write"

        monkeypatch.setattr(h, "update_campaign_status", _persist)
        monkeypatch.setattr(h, "_campaign_run_is_current", lambda _cid, _started: True)
        monkeypatch.setattr(h, "_emit_sse", lambda _event: None)

        settlement = asyncio.create_task(
            h._settle_campaign_from_watchdog(cid, [], {}, {}, observed_started_at=1.0)
        )
        await async_wait_until(
            status_write_started.is_set,
            describe=lambda: "the terminal status write never started",
        )

        # The Resume's arm replaces the old loop on the same slot, as the
        # gateway's arm does.
        replacement = await w.svc.add(slot_key=w.key, message="resumed run", idle_secs=60)
        assert replacement.id != old_loop.id
        release_status_write.set()
        await await_until(settlement, what="the terminal settlement")

        assert w.svc.get_by_slot(w.key) is replacement
        assert replacement.active is True

    @pytest.mark.asyncio
    async def test_cancellation_propagates_after_status_write_failure(self, monkeypatch):
        """A failed status write cannot swallow watchdog shutdown."""
        from backend import handlers as h

        cid = "a1b2c3d4"
        w = _worker(monkeypatch, h, cid, record=False)
        loop = await w.svc.add(slot_key=w.key, message="watch", idle_secs=60)
        monkeypatch.setattr(
            h,
            "_stalled_campaign_verdict",
            lambda _cid, _files, *, stopped_reason="": (CampaignStatus.STOPPED, None),
        )

        status_write_started = threading.Event()
        release_status_write = threading.Event()

        def _persist(_cid, _status, **_kwargs):
            status_write_started.set()
            assert release_status_write.wait(
                timeout=default_timeout()
            ), "the test never released the status write"
            raise OSError("status store unavailable")

        monkeypatch.setattr(h, "update_campaign_status", _persist)
        monkeypatch.setattr(h, "_campaign_run_is_current", lambda _cid, _started: True)
        task = asyncio.create_task(
            h._settle_campaign_from_watchdog(cid, [], {}, {}, observed_started_at=1.0)
        )
        await async_wait_until(
            status_write_started.is_set,
            describe=lambda: "the terminal status write never started",
        )

        task.cancel()
        release_status_write.set()
        # The settle runs real durable work after the cancel (a SQLite open and
        # schema check off the loop); on a loaded hosted Windows runner that takes
        # seconds, so the wait is the lost-run bound, not a number.
        with pytest.raises(asyncio.CancelledError):
            await await_until(task, what="the cancelled settlement finishing")

        # A non-terminal campaign keeps its loop so a later poll can retry settling.
        assert w.svc.get_by_slot(w.key) is loop
        assert w.svc.removed == []

    @pytest.mark.asyncio
    async def test_settlement_failure_is_logged_without_replacing_cancellation(
        self, monkeypatch, caplog
    ):
        """The watchdog reports a settlement failure it swallowed during shutdown.

        The shield-and-settle discipline deliberately lets the ORIGINAL
        cancellation win over a worker failure; the failure's only remaining
        trace is the watchdog's log record. Pin that record so folding the
        inline settlement loop onto ``_settle_before_cancellation`` (or any
        later refactor of it) cannot silently drop the reporting path.
        """
        from backend import handlers as h

        cid = "a1b2c3d4"
        w = _worker(monkeypatch, h, cid, record=False)
        await w.svc.add(slot_key=w.key, message="watch", idle_secs=60)
        monkeypatch.setattr(
            h,
            "_stalled_campaign_verdict",
            lambda _cid, _files, *, stopped_reason="": (CampaignStatus.STOPPED, None),
        )

        status_write_started = threading.Event()
        release_status_write = threading.Event()

        def _persist(_cid, _status, **_kwargs):
            status_write_started.set()
            assert release_status_write.wait(
                timeout=default_timeout()
            ), "the test never released the status write"
            raise OSError("status store unavailable")

        monkeypatch.setattr(h, "update_campaign_status", _persist)
        monkeypatch.setattr(h, "_campaign_run_is_current", lambda _cid, _started: True)
        task = asyncio.create_task(
            h._settle_campaign_from_watchdog(cid, [], {}, {}, observed_started_at=1.0)
        )
        await async_wait_until(
            status_write_started.is_set,
            describe=lambda: "the terminal status write never started",
        )

        task.cancel()
        release_status_write.set()
        with caplog.at_level(logging.ERROR, logger=h.__name__):
            with pytest.raises(asyncio.CancelledError):
                await await_until(task, what="the cancelled settlement finishing")

        failure_records = [
            r for r in caplog.records if "terminal settlement failed during shutdown" in r.getMessage()
        ]
        assert failure_records, "the swallowed settlement failure must be logged"
        assert (
            failure_records[0].exc_info is not None
        ), "the log record must carry the worker failure's traceback"

    @pytest.mark.asyncio
    async def test_partial_terminal_persistence_still_removes_the_loop(
        self, _isolate: Path, monkeypatch
    ):
        """A terminal SQLite commit cannot retain a restartable loop."""
        from backend import handlers as h

        cid = _running_campaign()
        observed_started_at = get_campaign(cid)["started_at"]
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="watch", idle_secs=60)
        monkeypatch.setattr(
            h,
            "_stalled_campaign_verdict",
            lambda _cid, _files, *, stopped_reason="": (CampaignStatus.STOPPED, None),
        )

        real_write_status = h.write_status

        def _fail_terminal_sidecar(campaign_id: str, status: str, **kwargs):
            if status == CampaignStatus.STOPPED:
                raise OSError("status sidecar unavailable")
            real_write_status(campaign_id, status, **kwargs)

        monkeypatch.setattr(h, "write_status", _fail_terminal_sidecar)
        events = []
        monkeypatch.setattr(h, "_emit_sse", events.append)
        last_counts = {cid: 0}
        last_ts = {cid: 1.0}

        with pytest.raises(OSError, match="status sidecar unavailable"):
            await h._settle_campaign_from_watchdog(
                cid,
                [],
                last_counts,
                last_ts,
                observed_started_at=observed_started_at,
            )

        assert get_campaign(cid)["status"] == CampaignStatus.STOPPED
        status_payload = json.loads((h._campaign_dir(cid) / "status.json").read_text())
        assert status_payload["status"] == CampaignStatus.RUNNING
        assert w.svc.get_by_slot(w.key) is None
        assert w.svc.removed == [(loop.id, "")]
        assert last_counts == {}
        assert last_ts == {}
        assert events == []

    @pytest.mark.asyncio
    async def test_transient_terminal_loop_removal_is_retried(self, _isolate: Path, monkeypatch):
        """A transient store failure on the final removal is retried to removal."""
        from backend import handlers as h

        cid = _running_campaign()
        observed_started_at = get_campaign(cid)["started_at"]
        w = _worker(monkeypatch, h, cid)
        await w.svc.add(slot_key=w.key, message="watch", idle_secs=60)
        monkeypatch.setattr(
            h,
            "_stalled_campaign_verdict",
            lambda _cid, _files, *, stopped_reason="": (CampaignStatus.STOPPED, None),
        )

        real_remove = w.svc.remove
        removal_failed = False

        async def _fail_first_removal(loop_id: str, *, stop_reason: str = "") -> bool:
            nonlocal removal_failed
            if not removal_failed:
                removal_failed = True
                raise OSError("autonudge store unavailable")
            return await real_remove(loop_id, stop_reason=stop_reason)

        monkeypatch.setattr(w.svc, "remove", _fail_first_removal)

        await h._settle_campaign_from_watchdog(
            cid,
            [],
            {cid: 0},
            {cid: 1.0},
            observed_started_at=observed_started_at,
        )

        assert removal_failed
        assert get_campaign(cid)["status"] == CampaignStatus.STOPPED
        assert w.svc.get_by_slot(w.key) is None

    @pytest.mark.asyncio
    async def test_exhausted_terminal_loop_removal_leaves_an_unrevivable_loop(
        self, _isolate: Path, monkeypatch
    ):
        """A terminal cleanup failure cannot leave a loop that schedules another turn:
        the loop keeps the verdict marker it was paused with, which the gateway never
        revives."""
        from backend import handlers as h

        cid = _running_campaign()
        observed_started_at = get_campaign(cid)["started_at"]
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="watch", idle_secs=60)
        monkeypatch.setattr(
            h,
            "_stalled_campaign_verdict",
            lambda _cid, _files, *, stopped_reason="": (CampaignStatus.STOPPED, None),
        )

        removal_attempts = 0

        async def _fail_every_removal(loop_id: str, *, stop_reason: str = "") -> bool:
            nonlocal removal_attempts
            removal_attempts += 1
            raise OSError("autonudge store unavailable")

        monkeypatch.setattr(w.svc, "remove", _fail_every_removal)

        last_counts = {cid: 0}
        last_ts = {cid: 1.0}
        with pytest.raises(OSError, match="autonudge store unavailable"):
            await h._settle_campaign_from_watchdog(
                cid,
                [],
                last_counts,
                last_ts,
                observed_started_at=observed_started_at,
            )

        assert removal_attempts == h._TERMINAL_LOOP_REMOVAL_ATTEMPTS
        assert get_campaign(cid)["status"] == CampaignStatus.STOPPED
        retained = w.svc.get_by_slot(w.key)
        assert retained is loop
        assert retained.active is False
        assert retained.stopped_reason == f"{_MARKER}campaign_stopped"
        assert await w.view.update(loop.id, active=True) is None
        assert retained.active is False
        assert last_counts == {}
        assert last_ts == {}

    @pytest.mark.asyncio
    async def test_new_run_defers_stale_tombstone_without_rearming(
        self, _isolate: Path, monkeypatch
    ):
        """A resume gets one poll for launch to remove prior-run stop evidence."""
        from backend import handlers as h

        cid = _running_campaign()
        findings = _isolate / "research" / cid / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        findings.joinpath("cycle_001.json").write_text(
            json.dumps({"summary": "prior run synthesis", "verification": None})
        )
        w = _worker(monkeypatch, h, cid)
        stale = await w.svc.add(slot_key=w.key, message="old run", idle_secs=60)
        await w.svc.update(stale.id, active=False, stopped_reason=STOP_REASONS["stop_directive"])
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)

        def _launch_catches_up(poll: int) -> None:
            # _launch_loop removes the stale record between the first and second
            # watchdog polls in the production race this test models.
            if poll == 2:
                w.svc.loops.pop(stale.id)

        _drive_watchdog_polls(monkeypatch, h, on_poll=_launch_catches_up)

        await finished(h._watchdog_loop({"state": w.state}), "the watchdog loop")

        assert get_campaign(cid)["status"] == CampaignStatus.RUNNING
        assert w.view.updates == []
        assert w.svc.removed == []

    @pytest.mark.asyncio
    async def test_settles_on_first_safe_poll_without_rearming(self, _isolate: Path, monkeypatch):
        """A stop tombstone waits for the worker turn, then outranks expiry
        handling instead of being revived like an app-disable pause."""
        from backend import handlers as h

        cid = _running_campaign()
        # The watchdog reads the clock installed on its module; the run started one
        # second past the trust TTL on that clock.
        clock = ManualClock()
        clock.install(monkeypatch, h.watchdog)
        _backdate(h, cid, clock.time() - h._TRUST_TTL_SECS - 1)
        findings = _isolate / "research" / cid / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        findings.joinpath("cycle_001.json").write_text(
            json.dumps({"summary": "final synthesis", "verification": None})
        )

        w = _worker(monkeypatch, h, cid, running=True)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(loop.id, active=False, stopped_reason=STOP_REASONS["stop_directive"])
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)

        slot = w.slot
        events: list[dict] = []
        advance_threads: list[int] = []

        def _advance_exploration_off_loop(campaign_id):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                advance_threads.append(threading.get_ident())
            else:
                pytest.fail("final-cycle bookkeeping ran on the event loop")
            assert campaign_id == cid

        def _finish_worker(poll: int) -> None:
            if poll == 2:
                findings.joinpath("cycle_002.json").write_text(
                    json.dumps({"summary": "last worker-turn synthesis", "verification": None})
                )
                slot.running = False

        real_remove = w.svc.remove

        async def _remove_after_turn(loop_id: str, *, stop_reason: str = "") -> bool:
            assert slot.running is False
            return await real_remove(loop_id, stop_reason=stop_reason)

        monkeypatch.setattr(w.svc, "remove", _remove_after_turn)
        _drive_watchdog_polls(monkeypatch, h, on_poll=_finish_worker)
        monkeypatch.setattr(h, "_emit_sse", events.append)
        monkeypatch.setattr(h, "_advance_exploration", _advance_exploration_off_loop)
        original_list_cycle_files = h._list_cycle_files
        scan_threads: list[int] = []

        def _list_cycle_files_off_loop(campaign_id):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                scan_threads.append(threading.get_ident())
            else:
                pytest.fail("tombstone finding scan ran on the event loop")
            return original_list_cycle_files(campaign_id)

        monkeypatch.setattr(h, "_list_cycle_files", _list_cycle_files_off_loop)

        await finished(h._watchdog_loop({"state": w.state}), "the watchdog loop")

        settled = get_campaign(cid)
        assert settled["status"] == CampaignStatus.STOPPED
        assert settled["total_cycles"] == 2
        assert events == [
            {
                "type": "new_finding",
                "campaign_id": cid,
                "finding": {
                    "summary": "last worker-turn synthesis",
                    "verification": None,
                },
            },
            {"type": "stopped", "campaign_id": cid},
        ]
        assert len(advance_threads) == 1
        assert len(scan_threads) == 2
        assert w.view.updates == []
        assert w.svc.removed == [(loop.id, "")]


class TestWatchdogHostStops:
    """What the watchdog does with a loop the gateway stopped by itself."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", ["app_disabled", "manual"])
    async def test_a_disable_or_a_plain_pause_is_revived(self, _isolate: Path, monkeypatch, reason):
        """A disable stops the app's loops with ``app_disabled``; after the re-enable
        the watchdog revives them, as it revives a plain pause."""
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(loop.id, active=False, stopped_reason=reason)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=1)

        await h._watchdog_loop({"state": w.state})

        assert loop.active is True
        assert _revivals(w.view) == [loop.id]
        assert get_campaign(cid)["status"] == CampaignStatus.RUNNING

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reason", ["approval_stalled", "stop_sentinel", "model_refused"])
    async def test_a_stop_the_gateway_does_not_let_an_app_revive_is_left(
        self, _isolate: Path, monkeypatch, reason
    ):
        """No revival is asked for a stop outside ``manual`` and ``app_disabled``:
        the stall verdict settles that run, and a Resume arms a new loop."""
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(loop.id, active=False, stopped_reason=reason)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=3)

        await h._watchdog_loop({"state": w.state})

        assert loop.active is False
        assert w.view.updates == []
        assert get_campaign(cid)["status"] == CampaignStatus.RUNNING

    @pytest.mark.asyncio
    async def test_a_refused_revival_is_asked_once(self, _isolate: Path, monkeypatch):
        """A revival the gateway declines (a spent bound) is not asked every poll."""
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60, max_cycles=3)
        await w.svc.update(loop.id, active=False, stopped_reason="manual")
        loop.spent = True
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=3)

        await h._watchdog_loop({"state": w.state})

        assert loop.active is False
        assert _revivals(w.view) == [loop.id]

    @pytest.mark.asyncio
    async def test_a_disabled_app_suspends_nothing_itself(self, _isolate: Path, monkeypatch):
        """While disabled the watchdog only stands down: the gateway stops the app's
        loops and ends its grants, so the app pauses, releases and grants nothing."""
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: False)
        _drive_watchdog_polls(monkeypatch, h, polls=2)

        await h._watchdog_loop({"state": w.state})

        assert loop.active is True
        assert w.view.updates == []
        assert w.grants.holds_made == []
        assert w.grants.released == []
        assert get_campaign(cid)["status"] == CampaignStatus.RUNNING

    @pytest.mark.asyncio
    async def test_a_spent_runtime_budget_stops_the_campaign_for_a_resume(
        self, _isolate: Path, monkeypatch
    ):
        """Every app loop is bounded by the owner's monitoring runtime ceiling. A loop
        that spends it ends the run STOPPED, findings kept, with a Resume message."""
        from backend import handlers as h

        cid = _running_campaign()
        findings = _isolate / "research" / cid / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        findings.joinpath("cycle_001.json").write_text(
            json.dumps({"summary": "partial", "verification": None})
        )
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(loop.id, active=False, stopped_reason="runtime_budget")
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h)

        await h._watchdog_loop({"state": w.state})

        settled = get_campaign(cid)
        assert settled["status"] == CampaignStatus.STOPPED
        assert "runtime limit" in settled["error_message"]
        assert "Resume to continue" in settled["error_message"]
        assert w.svc.get_by_slot(w.key) is None
        assert _revivals(w.view) == []

    @pytest.mark.asyncio
    async def test_a_spent_cycle_cap_completes_the_campaign(self, _isolate: Path, monkeypatch):
        """AutoNudge's own cycle cap is the campaign's max cycles: the run is COMPLETE,
        as the watchdog's own finding count settles it."""
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(loop.id, active=False, stopped_reason="cycle_cap")
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h)

        await h._watchdog_loop({"state": w.state})

        assert get_campaign(cid)["status"] == CampaignStatus.COMPLETE
        assert w.svc.get_by_slot(w.key) is None
        assert _revivals(w.view) == []


class TestWatchdogWorkerSlot:
    """The worker slot the watchdog watches, under either key spelling."""

    @pytest.mark.asyncio
    async def test_a_legacy_campaign_keeps_its_research_key(self, _isolate: Path, monkeypatch):
        """A campaign whose worker the built-in opened is watched under ``research-<cid>``."""
        from backend import handlers as h

        cid = _running_campaign()
        findings = _isolate / "research" / cid / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        findings.joinpath("cycle_001.json").write_text(
            json.dumps({"summary": "final synthesis", "verification": None})
        )
        w = _worker(monkeypatch, h, cid, legacy=True)
        assert w.key == f"research-{cid}"
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(loop.id, active=False, stopped_reason=STOP_REASONS["stop_directive"])
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h)

        await h._watchdog_loop({"state": w.state})

        assert get_campaign(cid)["status"] == CampaignStatus.STOPPED
        assert w.svc.get_by_slot(w.key) is None

    @pytest.mark.asyncio
    async def test_a_legacy_key_the_gateway_refuses_is_left_alone(
        self, _isolate: Path, monkeypatch
    ):
        """On a gateway whose pin row names no legacy prefix, the built-in's slot is
        not the app's to reach: the watchdog grants and touches nothing on it."""
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid, legacy=True)
        w.slots.legacy_prefixes = ()
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=2)

        await h._watchdog_loop({"state": w.state})

        assert loop.active is True
        assert w.grants.holds_made == []
        assert get_campaign(cid)["status"] == CampaignStatus.RUNNING

    @pytest.mark.asyncio
    async def test_a_cold_slot_is_restored_and_granted(self, _isolate: Path, monkeypatch):
        """After a gateway restart the worker slot is not live until it is read in;
        the watchdog restores it, so its loop is visible and its grant is made."""
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        w.state.drop(w.key)
        assert w.state.get_slot(w.key) is None
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=1)

        await h._watchdog_loop({"state": w.state})

        assert w.state.get_slot(w.key) is w.slot
        assert [name for name, _ttl in w.grants.holds_made] == [f"campaign-{cid}"]
        assert w.grants.holds(w.slot, f"campaign-{cid}")


class TestWatchdogWorkerGrant:
    """The worker's auto-approve grant: bounded at 24h, never granted back after a
    person revoked it, granted again on a new slot object."""

    @pytest.mark.asyncio
    async def test_a_new_slot_object_is_granted_again(self, _isolate: Path, monkeypatch):
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        name = f"campaign-{cid}"
        rebuilt = FakeSlot(key=w.key)

        def _rebuild(poll: int) -> None:
            if poll == 2:
                # A gateway restart rebuilds the slot as a new object.
                w.state.add(rebuilt)

        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=2, on_poll=_rebuild)

        await h._watchdog_loop({"state": w.state})

        assert [n for n, _ttl in w.grants.holds_made] == [name, name]
        assert w.grants.holds(rebuilt, name)
        assert all(0 < ttl <= 86400 for _n, ttl in w.grants.holds_made)
        assert get_campaign(cid)["status"] == CampaignStatus.RUNNING

    @pytest.mark.asyncio
    async def test_a_persons_revoke_parks_the_campaign_and_is_never_granted_back(
        self, _isolate: Path, monkeypatch
    ):
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        name = f"campaign-{cid}"
        assert agent_mode.grant_worker_trust(w.key, w.slot, ttl_secs=3600)
        w.grants.revoke(name)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=1)

        await h._watchdog_loop({"state": w.state})

        assert get_campaign(cid)["status"] == CampaignStatus.NEEDS_INPUT
        question = json.loads(h._questions_path(cid).read_text(encoding="utf-8"))["question"]
        assert "turned off" in question
        assert loop.active is False and loop.stopped_reason == "manual"
        assert [n for n, _ttl in w.grants.holds_made] == [name]

    @pytest.mark.asyncio
    async def test_a_revoke_whose_park_failed_parks_again_rather_than_regranting(
        self, _isolate: Path, monkeypatch
    ):
        """The revoke record stays until a start or Resume, so a park that did not
        land is retried on the next poll and the grant is never made again."""
        from backend import handlers as h

        cid = _running_campaign()
        w = _worker(monkeypatch, h, cid)
        await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        name = f"campaign-{cid}"
        assert agent_mode.grant_worker_trust(w.key, w.slot, ttl_secs=3600)
        w.grants.revoke(name)
        parks: list[bool] = []

        async def _park_refused(_cid, _started, *, revoked=False):
            parks.append(revoked)

        monkeypatch.setattr(h, "_expire_trust", _park_refused)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=3)

        await h._watchdog_loop({"state": w.state})

        assert parks == [True, True, True]
        assert [n for n, _ttl in w.grants.holds_made] == [name]
        assert not w.grants.holds(w.slot, name)

    @pytest.mark.asyncio
    async def test_the_24h_cap_ends_the_grant_and_parks_for_reauthorization(
        self, _isolate: Path, monkeypatch
    ):
        from backend import handlers as h

        cid = _running_campaign()
        clock = ManualClock()
        clock.install(monkeypatch, h.watchdog)
        _backdate(h, cid, clock.time() - h._TRUST_TTL_SECS - 1)
        w = _worker(monkeypatch, h, cid)
        await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        name = f"campaign-{cid}"
        assert w.grants.hold(w.slot, name, ttl_secs=60)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=1)

        await h._watchdog_loop({"state": w.state})

        assert get_campaign(cid)["status"] == CampaignStatus.NEEDS_INPUT
        question = json.loads(h._questions_path(cid).read_text(encoding="utf-8"))["question"]
        assert "expired after 24h" in question
        assert not w.grants.holds(w.slot, name)
        assert name in w.grants.released
        # A cap is not a person's revoke: nothing records the slot as revoked.
        assert w.grants.holds_made == [(name, 60)]


class TestWatchdogFindingVerdicts:
    """A new finding can end the run (verified pass, cycle cap, stagnation).
    Each of those must stop the worker loop like the idle-expiry settlement
    does, or the loop keeps scheduling turns for a campaign the watchdog no
    longer polls."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("max_cycles", "baseline", "final", "expected"),
        [
            (30, 1, {"new_findings_count": 1, "verification": {"passed": True}}, "complete"),
            (2, 1, {"new_findings_count": 1, "verification": None}, "complete"),
            (30, 4, {"new_findings_count": 0, "verification": None}, "stagnant"),
        ],
        ids=["verified", "cycle-cap", "stagnant"],
    )
    async def test_a_terminal_finding_stops_the_worker_loop(
        self, _isolate: Path, monkeypatch, max_cycles, baseline, final, expected
    ):
        from backend import handlers as h

        cid = _running_campaign(max_cycles=max_cycles)
        findings = _isolate / "research" / cid / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        for n in range(1, baseline + 1):
            findings.joinpath(f"cycle_{n:03d}.json").write_text(
                json.dumps({"summary": "partial", "new_findings_count": 0})
            )

        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        monkeypatch.setattr(h, "_advance_exploration", lambda _cid: None)
        events: list[dict] = []
        monkeypatch.setattr(h, "_emit_sse", events.append)

        def _publish_final(poll: int) -> None:
            # Poll 1 records the baseline; the final finding lands before poll 2.
            if poll == 2:
                findings.joinpath(f"cycle_{baseline + 1:03d}.json").write_text(
                    json.dumps({"summary": "final", **final})
                )

        _drive_watchdog_polls(monkeypatch, h, on_poll=_publish_final)
        # flake-ok: bounded by the patched pacing sleep, which cancels the loop after poll 2
        await h._watchdog_loop({"state": w.state})

        assert get_campaign(cid)["status"] == expected
        assert loop.active is False, "terminal finding left the worker loop active"
        assert loop.stopped_reason == f"{_MARKER}campaign_{expected}"
        assert w.svc.removed == [(loop.id, "")]
        assert [e["type"] for e in events][-1] == expected

    @pytest.mark.asyncio
    async def test_a_terminal_finding_waits_for_the_worker_turn(self, _isolate: Path, monkeypatch):
        """Loop removal waits until the turn that wrote the finding exits."""
        from backend import handlers as h

        cid = _running_campaign()
        findings = _isolate / "research" / cid / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        findings.joinpath("cycle_001.json").write_text(
            json.dumps({"summary": "partial", "new_findings_count": 1})
        )

        w = _worker(monkeypatch, h, cid, running=True)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        slot = w.slot
        removal_running_states: list[bool] = []
        real_remove = w.svc.remove

        async def _remove(loop_id: str, *, stop_reason: str = "") -> bool:
            removal_running_states.append(slot.running)
            return await real_remove(loop_id, stop_reason=stop_reason)

        monkeypatch.setattr(w.svc, "remove", _remove)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        monkeypatch.setattr(h, "_advance_exploration", lambda _cid: None)
        monkeypatch.setattr(h, "_emit_sse", lambda _event: None)
        state_before_idle: list[tuple[str, bool, str]] = []

        def _advance_turn(poll: int) -> None:
            if poll == 2:
                findings.joinpath("cycle_002.json").write_text(
                    json.dumps(
                        {
                            "summary": "final",
                            "new_findings_count": 1,
                            "verification": {"passed": True},
                        }
                    )
                )
            elif poll == 3:
                state_before_idle.append(
                    (get_campaign(cid)["status"], loop.active, loop.stopped_reason)
                )
                slot.running = False

        _drive_watchdog_polls(monkeypatch, h, polls=3, on_poll=_advance_turn)
        await h._watchdog_loop({"state": w.state})

        assert state_before_idle == [
            (CampaignStatus.RUNNING, False, f"{_MARKER}campaign_complete")
        ]
        assert get_campaign(cid)["status"] == CampaignStatus.COMPLETE
        assert removal_running_states == [False]
        assert len(w.svc.removed) == 1 and w.svc.removed[0][0] == loop.id

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stopped_reason",
        [
            STOP_REASONS["stop_directive"],
            STOP_REASONS["consecutive_failures"],
            STOP_REASONS["session_start_failures"],
            f"{_MARKER}campaign_complete",
            f"{_MARKER}campaign_stagnant",
            "campaign_complete",
        ],
        ids=[
            "source-stop",
            "failed-cycles",
            "failed-starts",
            "complete",
            "stagnant",
            "legacy-complete-marker",
        ],
    )
    async def test_an_inactive_terminal_turn_ends_the_grant_at_expiry(
        self, monkeypatch, stopped_reason
    ):
        """Every terminal tombstone ends an active turn's expired grant."""
        from backend import handlers as h

        clock = ManualClock()
        clock.install(monkeypatch, h.watchdog)
        cid = _running_campaign()
        _backdate(h, cid, clock.time() - h._TRUST_TTL_SECS - 1)

        w = _worker(monkeypatch, h, cid, running=True)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(loop.id, active=False, stopped_reason=stopped_reason)
        name = f"campaign-{cid}"
        assert w.grants.hold(w.slot, name, ttl_secs=60)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        _drive_watchdog_polls(monkeypatch, h, polls=1)

        await h._watchdog_loop({"state": w.state})

        assert get_campaign(cid)["status"] == CampaignStatus.RUNNING
        assert not w.grants.holds(w.slot, name)
        assert w.slot._trust_scope == ""
        assert w.svc.removed == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "marker",
        [f"{_MARKER}campaign_complete", "campaign_complete"],
        ids=["app-marker", "legacy-bare-marker"],
    )
    async def test_an_inactive_finding_verdict_survives_watchdog_restart(
        self, _isolate: Path, monkeypatch, marker
    ):
        """The persisted marker restores a verdict after process loss, under the
        gateway's ``app:<app>:`` spelling and the built-in's bare one."""
        from backend import handlers as h

        cid = _running_campaign()
        findings = _isolate / "research" / cid / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        findings.joinpath("cycle_001.json").write_text(
            json.dumps(
                {
                    "summary": "final",
                    "new_findings_count": 1,
                    "verification": {"passed": True},
                }
            )
        )

        w = _worker(monkeypatch, h, cid)
        loop = await w.svc.add(slot_key=w.key, message="run", idle_secs=60)
        await w.svc.update(loop.id, active=False, stopped_reason=marker)
        monkeypatch.setattr(h, "is_app_enabled", lambda _name: True)
        monkeypatch.setattr(h, "_advance_exploration", lambda _cid: None)
        monkeypatch.setattr(h, "_emit_sse", lambda _event: None)

        _drive_watchdog_polls(monkeypatch, h)
        await h._watchdog_loop({"state": w.state})

        assert get_campaign(cid)["status"] == CampaignStatus.COMPLETE
        assert w.view.updates == []
        assert w.svc.removed == [(loop.id, "")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stopped_reason",
        [
            f"{_MARKER}campaign_complete",
            f"{_MARKER}campaign_stagnant",
            "campaign_complete",
            "campaign_stagnant",
            "runtime_budget",
            "cycle_cap",
        ],
        ids=[
            "complete",
            "stagnant",
            "legacy-complete",
            "legacy-stagnant",
            "runtime-budget",
            "cycle-cap",
        ],
    )
    async def test_launch_preparation_removes_a_retained_verdict(self, monkeypatch, stopped_reason):
        """A resumed run cannot inherit a terminal verdict or a spent bound."""
        from backend import handlers as h

        w = _worker(monkeypatch, h, "a1b2c3d4", record=False)
        retained = await w.svc.add(slot_key=w.key, message="old run", idle_secs=60)
        await w.svc.update(retained.id, active=False, stopped_reason=stopped_reason)
        monkeypatch.setattr(h, "_clear_worker_done_marker", lambda _cid: None)

        await h._prepare_loop_launch("a1b2c3d4")

        assert w.svc.get_by_slot(w.key) is None

    @pytest.mark.asyncio
    async def test_launch_preparation_leaves_a_paused_loop_for_the_new_arm(self, monkeypatch):
        """A plain pause is not stop evidence: the launch's arm replaces that loop."""
        from backend import handlers as h

        w = _worker(monkeypatch, h, "a1b2c3d4", record=False)
        paused = await w.svc.add(slot_key=w.key, message="old run", idle_secs=60)
        await w.svc.update(paused.id, active=False, stopped_reason="manual")
        monkeypatch.setattr(h, "_clear_worker_done_marker", lambda _cid: None)

        await h._prepare_loop_launch("a1b2c3d4")

        assert w.svc.get_by_slot(w.key) is paused
        assert w.svc.removed == []


class TestWatchdogFindingHelpers:
    def test_list_cycle_files_sorted_newest_last(self):
        from backend import handlers as h

        camp = h.create_campaign(
            {
                "question": "Watchdog helper question padded enough",
                "sub_questions": [],
                "sources": ["web"],
                "max_cycles": 20,
            }
        )
        cid = camp["id"]
        fdir = h._campaign_dir(cid) / "findings"
        fdir.mkdir(parents=True, exist_ok=True)
        for n in (1, 2, 10, 12):
            (fdir / f"cycle_{n:03d}.json").write_text(json.dumps({"cycle": n}))
        files = h._list_cycle_files(cid)
        assert len(files) == 4
        assert files[-1].name == "cycle_012.json"

    def test_list_cycle_files_invalid_id_empty(self):
        from backend import handlers as h

        assert h._list_cycle_files("../../etc") == []

    def test_read_finding_file_redacts(self, tmp_path: Path):
        from backend import handlers as h

        p = tmp_path / "cycle_001.json"
        secret = github_classic(seed=92)
        p.write_text(json.dumps({"summary": f"leaked {secret} here"}))
        out = h._read_finding_file(p)
        assert secret not in json.dumps(out)

    def test_read_finding_file_bad_json_returns_empty(self, tmp_path: Path):
        from backend import handlers as h

        p = tmp_path / "cycle_001.json"
        p.write_text("not json{{{")
        assert h._read_finding_file(p) == {}
