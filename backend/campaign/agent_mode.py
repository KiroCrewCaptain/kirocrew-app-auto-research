"""Agent-mode execution: the AutoNudge-driven ``kirocrew-research`` worker.

Owns the worker's run: preparing a launch (consuming the previous run's stop
evidence before the campaign is published RUNNING), opening the app-owned worker
slot through ``ctx.chat_slots`` with its model pin and title, its bounded
auto-approve grant through ``ctx.auto_approve``, arming its AutoNudge loop,
pausing or tearing that loop down, the worker's explicit end-of-run
``worker_done.json`` marker, and the cycle accounting the watchdog runs when a new
finding lands. This module binds, once, what the watchdog and the workflow
adapter share with it: the AutoNudge view accessor, the stop reasons and the
campaign verdict markers, the worker-slot identity and the link screens for the
agent-writable campaign directory.

A campaign's worker key is recorded on its row (``storage.worker_slot_key``): a
campaign whose worker the built-in opened keeps ``research-<cid>``, any other gets
``auto-research-<cid>`` on its first launch.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from . import (
    LOGGER_NAME,
    exploration,
    lifecycle,
    publication,
    storage,
    untrusted,
)
from .storage import CampaignStatus
from .. import _host
from ..session_keys import (
    AUTO_RESEARCH_APP,
    campaign_id_of_slot,
    is_legacy_slot_key,
    legacy_research_slot_key,
    research_slot_key,
)
from ..session_keys import workflow_run_name  # noqa: F401 - workflow_mode reads it here
from .._compat import is_link_or_junction, unlink_link_or_junction

logger = logging.getLogger(LOGGER_NAME)

# ── stop reasons and verdict markers ────────────────────────────────────────

#: The gateway's own spelling of each stop reason ``ctx.chat_slots.nudge_stop_reasons``
#: names, used only when no context with the seam is bound: a name, never a policy.
_HOST_STOP_REASON_LITERALS = {
    "stop_directive": "autonudge_stop",
    "session_start_failures": "session_start_failures",
    "consecutive_failures": "consecutive_failures",
}
#: AutoNudge's stop when a loop spends the owner's ``monitoring.max_runtime_secs``
#: ceiling, which bounds every app loop.
RUNTIME_BUDGET_REASON = "runtime_budget"
#: AutoNudge's stop when a loop reaches its own cycle cap (the campaign's max cycles).
CYCLE_CAP_REASON = "cycle_cap"
#: The stops the gateway lets an app revive: a plain pause, and the app-disable stop.
REVIVABLE_STOP_REASONS = frozenset({"manual", "app_disabled"})
#: How the gateway stores a verdict marker this app pauses its own loop with.
_MARKER_PREFIX = f"app:{AUTO_RESEARCH_APP}:"


def stop_reasons() -> dict[str, str]:
    """The gateway's AutoNudge stop reasons, read from the seam at each call."""
    return {**_HOST_STOP_REASON_LITERALS, **_host.nudge_stop_reasons()}


def stop_directive_reason() -> str:
    """The stop the worker records when it ends its own loop (``autonudge_stop``)."""
    return stop_reasons()["stop_directive"]


def failure_standdown_reasons() -> frozenset[str]:
    """AutoNudge's own failure stand-downs: too many failed cycles or session starts.

    Reviving one resets both streaks, so the watchdog settles the campaign on them
    instead of re-arming the loop, and a resumed run must not inherit one.
    """
    reasons = stop_reasons()
    return frozenset({reasons["consecutive_failures"], reasons["session_start_failures"]})


def campaign_marker(status: CampaignStatus) -> str:
    """The verdict marker a settling run pauses its loop with: ``campaign_<status>``."""
    return f"campaign_{status.value}"


def marker_status(stopped_reason: str) -> CampaignStatus | None:
    """The verdict a loop's stop reason carries, under either spelling, or ``None``.

    The gateway stores this app's marker as ``app:auto-research:campaign_<status>``;
    a loop the built-in paused carries the bare ``campaign_<status>``.
    """
    marker = stopped_reason
    if marker.startswith(_MARKER_PREFIX):
        marker = marker[len(_MARKER_PREFIX) :]
    if not marker.startswith("campaign_"):
        return None
    try:
        return CampaignStatus(marker[len("campaign_") :])
    except ValueError:
        return None


def _autonudge_instance(state: Any = None) -> Any | None:
    """The AutoNudge view of this app's own loops (``ctx.chat_slots.nudges``), or ``None``."""
    return _host.nudges(state)


async def pause_loop(view: Any, loop_id: str, *, marker: str | None = None) -> Any | None:
    """Pause this app's loop *loop_id*, with a verdict *marker* when given.

    Through the view's ``update`` (App Kit level 36): a pause with no marker records
    ``manual``; one with a marker applies only while the loop is active. A host
    without ``update`` pauses with ``deactivate_and_wait``, which records no marker.
    A loop the gateway no longer counts as the app's (its slot went cold meanwhile)
    is refused there; that answers ``None`` here, and the caller's removal decides.
    """
    update = _host.nudge_update(view)
    try:
        if update is not None:
            if marker is None:
                return await update(loop_id, active=False)
            return await update(loop_id, active=False, stopped_reason=marker)
        deactivate = getattr(view, "deactivate_and_wait", None)
        if callable(deactivate):
            return await deactivate(loop_id)
    except PermissionError:
        logger.warning("auto_research: the gateway refused a pause of loop %s", loop_id)
    return None


# ── the worker's identity ───────────────────────────────────────────────────


def worker_keys(cid: str, recorded: str | None) -> list[str]:
    """The slot keys a campaign's worker may hold: the recorded one, else both spellings."""
    if recorded and campaign_id_of_slot(recorded) == cid:
        return [recorded]
    return [research_slot_key(cid), legacy_research_slot_key(cid)]


async def recorded_worker_key(cid: str) -> str | None:
    """The worker key recorded on the campaign row, or ``None`` before its first launch."""
    key = await asyncio.to_thread(storage.worker_slot_key, cid)
    return key if key and campaign_id_of_slot(key) == cid else None


async def _worker_key_for_launch(cid: str) -> str:
    """The key this launch's worker runs under, recorded on the row on first use."""
    recorded = await recorded_worker_key(cid)
    if recorded is not None:
        return recorded
    key = research_slot_key(cid)
    await asyncio.to_thread(storage.record_worker_slot_key, cid, key)
    return key


def find_worker_loop(view: Any, keys: list[str]) -> Any | None:
    """The loop on the first of *keys* that holds one, in this app's view."""
    if view is None:
        return None
    for key in keys:
        loop = view.get_by_slot(key)
        if loop is not None:
            return loop
    return None


# ── the worker's auto-approve grant ─────────────────────────────────────────

#: Longest one grant is held: the gateway's own ceiling, and the campaign's 24 h cap.
_GRANT_TTL_SECS = 24 * 3600

# Worker grants this app made or saw held, keyed by worker slot key. The app
# grants, but once a grant is held only a person (or a policy) ends it: a slot
# that is still the SAME object and no longer holds the grant was revoked by
# someone else, and the watchdog must not grant it back. A new slot object
# (gateway restart, slot rebuild) carries no record, so the watchdog grants it as
# before.
# shortcut: in memory only, so a restart inside one poll after a revoke re-grants;
# persist the revoke on the campaign row if that window ever matters.
_held_worker_trust: dict[str, Any] = {}
# Slots a grant was refused on (a policy denying auto-approve, a permission the
# owner has not approved), so the watchdog does not ask again every poll. Cleared
# by a start or Resume.
_refused_worker_trust: dict[str, Any] = {}


def grant_name(slot_key: str) -> str:
    """The grant's name in the app's namespace: ``campaign-<cid>``."""
    cid = campaign_id_of_slot(slot_key)
    if cid is None:
        raise ValueError(f"not a Research Lab worker slot key: {slot_key!r}")
    return f"campaign-{cid}"


def grant_ttl(started_at: float | None, cap_secs: float = _GRANT_TTL_SECS) -> float:
    """Seconds left of the run's auto-approve cap, counted from its ``started_at``."""
    if not started_at:
        return min(cap_secs, _GRANT_TTL_SECS)
    return min(cap_secs - (time.time() - float(started_at)), _GRANT_TTL_SECS)


def grant_worker_trust(slot_key: str, slot: Any, *, ttl_secs: float) -> bool:
    """The app's one grant of a research worker's auto-approval; whether it took.

    ``ctx.auto_approve.hold``: a scoped, audited grant on the app's own slot that
    the gateway re-checks on every approval and ends when the app is disabled.
    Recorded only when it took: a refused grant (a policy, an unapproved
    permission) is remembered so it is not asked again until a start or Resume,
    and recording it as held would read as a revoke on the next poll.
    """
    grants = _host.auto_approve()
    if grants is None or ttl_secs <= 0:
        _held_worker_trust.pop(slot_key, None)
        return False
    try:
        held = bool(grants.hold(slot, grant_name(slot_key), ttl_secs=ttl_secs))
    except Exception:
        logger.warning("could not grant the research worker auto-approval", exc_info=True)
        held = False
    if held:
        _held_worker_trust[slot_key] = slot
        _refused_worker_trust.pop(slot_key, None)
    else:
        _held_worker_trust.pop(slot_key, None)
        _refused_worker_trust[slot_key] = slot
    return held


def _grant_live(slot_key: str, slot: Any) -> bool | None:
    """Whether the app's grant is live on *slot*; ``None`` when the gateway cannot say."""
    grants = _host.auto_approve()
    holds = _host.grant_holds(grants)
    if holds is None:
        return None
    try:
        return bool(holds(slot, grant_name(slot_key)))
    except Exception:
        logger.warning("could not read the research worker's grant", exc_info=True)
        return None


def worker_trust_revoked(slot_key: str, slot: Any) -> bool:
    """Whether a grant held on *slot* is gone without the app releasing it.

    Needs the grant handle's ``holds`` (App Kit level 36); without it a revoke is
    never detected, and the watchdog never grants the same slot object again either.
    """
    live = _grant_live(slot_key, slot)
    if live is None:
        return False
    if live:
        _held_worker_trust[slot_key] = slot
        return False
    return _held_worker_trust.get(slot_key) is slot


def worker_needs_grant(slot_key: str, slot: Any) -> bool:
    """Whether the watchdog should grant *slot*: one never granted, or a new slot object."""
    if _refused_worker_trust.get(slot_key) is slot:
        return False
    live = _grant_live(slot_key, slot)
    if live is None:
        return _held_worker_trust.get(slot_key) is not slot
    return not live and _held_worker_trust.get(slot_key) is not slot


def release_worker_trust(slot_key: str, slot: Any, *, forget: bool = True) -> None:
    """End the worker's grant.

    ``forget`` drops the record, so the watchdog may grant again (the app's own
    release). ``forget=False`` keeps it, so the watchdog keeps treating the slot as
    revoked until a start or Resume (a person's revoke).
    """
    if forget:
        _held_worker_trust.pop(slot_key, None)
    grants = _host.auto_approve()
    if grants is None:
        return
    try:
        grants.release(grant_name(slot_key), slot)
    except Exception:
        logger.warning("could not release the research worker's grant", exc_info=True)


def forget_worker_grants() -> None:
    """Drop every grant record, so the next start grants afresh (``on_shutdown``).

    A disable revokes the app's grants at the gateway, and a record kept past it
    would read as a person's revoke after the re-enable.
    """
    _held_worker_trust.clear()
    _refused_worker_trust.clear()
    _pending_models.clear()


# ── the worker's model pin ──────────────────────────────────────────────────

# A campaign model the slot could not take yet (a turn was running), keyed by
# worker slot key; the watchdog asks again between turns.
_pending_models: dict[str, str] = {}


def apply_campaign_model(state: Any, slot: Any, slot_key: str, model: str) -> bool:
    """Point an existing worker slot's next turn at the campaign's *model*; whether it took.

    ``ctx.chat_slots.set_model`` answers ``""`` once set, or why it must wait (a
    turn is running); the pick is then kept and asked again on a later poll. The
    campaign row stays the one source of the worker's model across restarts. An id
    the slot's harness cannot run is logged and the slot keeps its model.
    """
    slots = _host.chat_slots()
    set_model = getattr(slots, "set_model", None)
    if not callable(set_model):
        _pending_models.pop(slot_key, None)
        return False
    try:
        reason = set_model(state, slot, model)
    except (ValueError, PermissionError) as exc:
        logger.warning("auto_research: the worker slot refused its model: %s", exc)
        _pending_models.pop(slot_key, None)
        return False
    if reason:
        _pending_models[slot_key] = model
        return False
    _pending_models.pop(slot_key, None)
    return True


def pending_model(slot_key: str) -> str | None:
    """The campaign model still waiting to be set on the worker slot, or ``None``."""
    return _pending_models.get(slot_key)


_RESEARCH_AGENT = "kirocrew-research"
_RESEARCH_NUDGE = (
    "Run the next research cycle for campaign {cid} "
    "(dir {dir}). Follow your per-cycle research "
    "protocol and end the turn when done."
)


_WORKER_DONE_FILENAME = "worker_done.json"
# The marker is LLM-written: bound how much of it the gateway will ever read.
# A legitimate marker is one short JSON object, so 64 KiB is already generous.
_WORKER_DONE_MAX_BYTES = 64 * 1024


def _read_worker_done(campaign_id: str) -> dict | None:
    """Read the worker's explicit end-of-run marker, or None.

    The worker writes ``worker_done.json`` in its campaign dir immediately
    before ending its run via ``autonudge_stop`` (instructed in the brief).
    This LLM-written marker is the compatibility fallback when the source-owned
    ``autonudge_stop`` tombstone is unavailable. Unlike the mere absence of the
    autonudge loop — which also happens when a deleted/closed worker session
    makes the nudge fire path retire the loop (``_fire_dashboard_nudge``:
    session unreachable → ``remove()``) — the marker file can only exist
    because the worker chose to finish. Malformed content, a non-object
    payload, or a missing/non-string/empty ``reason`` is treated as absent
    (fail toward FAILED, the conservative verdict) — the brief instructs the
    worker to write ``{"reason": "<one line>"}``, so anything else is not a
    deliberate completion signal.

    The path is LLM-writable, so the read itself is guarded: links (POSIX
    symlink or Windows junction) and non-regular files are rejected outright —
    a marker symlinked to ``/dev/zero`` must not become an unbounded read on
    the gateway — and at most ``_WORKER_DONE_MAX_BYTES`` are ever read; an
    over-cap file is treated as absent, never truncated-and-parsed.
    """
    d = storage._safe_campaign_dir(campaign_id)
    if d is None:
        return None
    marker = d / _WORKER_DONE_FILENAME
    try:
        if is_link_or_junction(marker):
            return None
        st = marker.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _WORKER_DONE_MAX_BYTES:
            return None
        # Cap at open time too (the file can grow between stat and read):
        # read one byte past the cap so an over-cap file is detected and
        # rejected rather than silently truncated into valid-looking JSON.
        with open(marker, "rb") as fh:
            raw = fh.read(_WORKER_DONE_MAX_BYTES + 1)
        if len(raw) > _WORKER_DONE_MAX_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    reason = data.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return None
    return data


def _clear_worker_done_marker(campaign_id: str) -> None:
    """Remove a stale ``worker_done.json`` so a fresh run cannot inherit it.

    The campaign dir is LLM-writable, so tolerate a rogue DIRECTORY at the
    marker path too: ``unlink()`` would raise ``IsADirectoryError`` mid-resume
    (status already RUNNING, worker never launched, HTTP 500). ``rmtree`` only
    for a REAL directory — any link (POSIX symlink or Windows junction, per
    ``platform_compat.is_link_or_junction``; a junction reports ``is_dir()``
    True and ``is_symlink()`` False) is removed as a link so a link into a
    foreign tree can never recursively delete its target's contents.
    """
    d = storage._safe_campaign_dir(campaign_id)
    if d is None:
        return
    marker = d / _WORKER_DONE_FILENAME
    if is_link_or_junction(marker):
        unlink_link_or_junction(marker)
    elif marker.is_dir():
        shutil.rmtree(marker, ignore_errors=True)
    else:
        marker.unlink(missing_ok=True)


def _persist_new_cycle_bookkeeping(campaign_id: str, cycle_files: list[Path]) -> dict:
    """Persist one observed cycle advance and run its recursive-exploration step."""
    count = len(cycle_files)
    latest = storage._read_finding_file(cycle_files[-1])
    db = storage._get_db()
    try:
        db.execute("BEGIN")
        db.execute(
            "UPDATE campaigns SET total_cycles=? WHERE id=?",
            (count, campaign_id),
        )
        db.commit()
    finally:
        db.close()
    # File and SQLite work in recursive exploration belongs on the same worker
    # thread as the finding read and cycle-count persistence.
    exploration._advance_exploration(campaign_id)
    return latest


async def _record_new_cycle_from_watchdog(
    campaign_id: str,
    cycle_files: list[Path],
    last_counts: dict[str, int],
    last_ts: dict[str, float],
) -> dict:
    """Record a newly observed cycle without blocking the gateway event loop.

    The SSE fires from the worker thread right after the bookkeeping persists
    (same cancellation contract as ``_guarded_transition``'s ``on_commit``).
    """
    event_loop = asyncio.get_running_loop()

    def _persist_and_notify() -> dict:
        latest = _persist_new_cycle_bookkeeping(campaign_id, cycle_files)
        lifecycle._sse_from_thread(
            event_loop,
            {"type": "new_finding", "campaign_id": campaign_id, "finding": latest},
        )
        return latest

    latest = await asyncio.to_thread(_persist_and_notify)
    last_counts[campaign_id] = len(cycle_files)
    last_ts[campaign_id] = time.time()
    return latest


def _consumed_by_launch(stopped_reason: str) -> bool:
    """Whether a stopped loop is the previous run's end, which a new run must not inherit.

    The worker's own stop, AutoNudge's failure stand-downs and bounds, and the
    verdict markers a settlement leaves.
    """
    if stopped_reason in (
        stop_directive_reason(),
        *failure_standdown_reasons(),
        RUNTIME_BUDGET_REASON,
        CYCLE_CAP_REASON,
    ):
        return True
    return marker_status(stopped_reason) in (CampaignStatus.COMPLETE, CampaignStatus.STAGNANT)


async def _prepare_loop_launch(cid: str) -> None:
    """Remove prior-run stop evidence before a campaign becomes RUNNING.

    The watchdog queries RUNNING campaigns, so callers must await this helper
    before publishing that state. Otherwise a slow marker cleanup can expose a
    resumed campaign alongside its previous run's tombstone, letting the
    watchdog settle the new run before its worker is armed.
    """
    # A fresh run must not inherit the previous run's deliberate-stop signals:
    # stale marker/tombstone evidence would classify a genuine stall of THIS
    # run as STOPPED. Consume the source-owned tombstone before the potentially
    # slow marker cleanup so even direct _launch_loop callers preserve that
    # ordering. The marker path is LLM-writable, so its cleanup runs off-loop
    # and may rmtree an arbitrarily large rogue directory.
    # A start or Resume is the person re-authorizing, so it clears a revoke recorded
    # on the previous run; nothing else clears it.
    keys = worker_keys(cid, await recorded_worker_key(cid))
    for key in keys:
        _held_worker_trust.pop(key, None)
        _refused_worker_trust.pop(key, None)
    view = _autonudge_instance()
    previous = find_worker_loop(view, keys)
    if (
        previous is not None
        and not previous.active
        and _consumed_by_launch(str(getattr(previous, "stopped_reason", "") or ""))
    ):
        await view.remove(previous.id)
    await asyncio.to_thread(_clear_worker_done_marker, cid)


def _launch_refusal(state: Any) -> str | None:
    """Why this gateway cannot run an agent-mode worker, or ``None``."""
    if _host.chat_slots() is None:
        return (
            "Agent mode cannot start: this Kiro Crew does not give Research Lab its own "
            "chat slots. Update Kiro Crew, or use Dynamic Workflow mode."
        )
    if state is None:
        return "Agent mode cannot start: this Kiro Crew does not hand the app its dashboard."
    view = _autonudge_instance(state)
    if view is None:
        return "Agent mode cannot start: AutoNudge is not running on this Kiro Crew."
    if _host.nudge_update(view) is None:
        return (
            "Agent mode cannot start: this Kiro Crew cannot pause or resume Research Lab's "
            f"own AutoNudge loops (App Kit level {_host.LOOP_CONTROL_SDK_LEVEL}). "
            "Update Kiro Crew."
        )
    return None


async def _fail_launch(cid: str, message: str) -> None:
    """Settle a launch that cannot run its worker as FAILED, with the reason the page shows."""
    logger.warning("auto_research: cannot launch the worker for %s: %s", cid, message)
    await asyncio.to_thread(
        lifecycle.update_campaign_status, cid, CampaignStatus.FAILED, error_message=message
    )
    lifecycle._emit_sse({"type": "failed", "campaign_id": cid})


async def open_worker_slot(state: Any, slot_key: str, *, model: str) -> Any:
    """The campaign's worker slot, live: the one held, a restored one, or a new one.

    A key the gateway does not let this app spell raises ``ValueError`` (the
    built-in's ``research-`` key on a gateway whose pin row names no legacy prefix);
    a slot under the key that is not this app's raises ``PermissionError``
    (``ChatSlotRefused``).
    """
    slots = _host.chat_slots()
    slot = slots.get(state, slot_key)
    if slot is None:
        slot = await slots.restore(state, slot_key, adopt_closed=True)
    if slot is None:
        # A new slot takes the campaign's model and the research agent at birth
        # ('' = the agent's / backend's default; never a hardcoded id here).
        slot, _created = await slots.open(state, slot_key, model=model, agent=_RESEARCH_AGENT)
        return slot
    # An existing slot keeps its model: re-pin it, so the campaign row stays the
    # single source of truth for the worker's model across gateway restarts.
    apply_campaign_model(state, slot, slot_key, model)
    return slot


def _legacy_key_refusal(slot_key: str) -> str:
    return (
        "This campaign's worker was opened by the built-in Research Lab "
        f"({slot_key}), and this Kiro Crew does not let the app reach it. "
        "Fork the campaign to continue it in a new one."
    )


async def _launch_loop(request: web.Request, cid: str, *, prepared: bool = False) -> None:
    """Arm an AutoNudge loop that drives the research cycles for this campaign.

    A gateway that cannot run the worker (no chat slot seam, no AutoNudge, no loop
    control) settles the campaign FAILED with the reason, as workflow mode does
    without its seam, so it never sits RUNNING with no worker.
    """
    if not prepared:
        await _prepare_loop_launch(cid)
    state = request.app.get("state")
    refusal = _launch_refusal(state)
    if refusal is not None:
        await _fail_launch(cid, refusal)
        return

    def _read_launch_row_and_write_brief() -> sqlite3.Row | None:
        """Row read + brief render in ONE write transaction.

        ``BEGIN IMMEDIATE`` serializes this against ``_append_question``'s
        transaction: a concurrent Add Question either commits before (this
        brief includes it) or waits until after (its own in-transaction brief
        write lands last, from the fresher row). Two separate hops here would
        let a stale snapshot overwrite a just-committed question's brief.
        """
        with publication._brief_publish_lock(cid):
            db = storage._get_db()
            try:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT name, question, sub_questions, sources, scope_constraints, max_cycles, idle_secs, "
                    "success_criteria, auto_approve, parallel_workers, model, started_at "
                    "FROM campaigns WHERE id = ?",
                    (cid,),
                ).fetchone()
                if row is None:
                    db.execute("ROLLBACK")
                    return None
                db.commit()
            finally:
                db.close()
            # Publish AFTER commit (a rollback must never leave a brief that
            # describes phantom state); the publish lock spans commit+write so
            # publish order matches commit order.
            publication._write_brief(cid, row)
            return row

    row = await asyncio.to_thread(_read_launch_row_and_write_brief)
    if row is None:
        return
    # The campaign's explicit model pick ('' = inherit the research agent's /
    # backend's default resolution). If a concrete pick is not served for this
    # account, the session layer keeps the pin and runs the worker on the backend
    # default; the Research Lab page reads the slot's verdict through the campaign
    # list/detail payloads.
    campaign_model = row["model"] or ""
    slot_key = await _worker_key_for_launch(cid)
    try:
        try:
            slot = await open_worker_slot(state, slot_key, model=campaign_model)
        except PermissionError:
            if not is_legacy_slot_key(slot_key):
                raise
            # The built-in's worker slot is gone (no live slot, no transcript saved
            # as this app's), so there is nothing to keep under its key: the
            # campaign goes on with a new worker under the app's own key.
            slot_key = research_slot_key(cid)
            await asyncio.to_thread(storage.record_worker_slot_key, cid, slot_key)
            slot = await open_worker_slot(state, slot_key, model=campaign_model)
    except ValueError as exc:
        await _fail_launch(
            cid,
            (
                _legacy_key_refusal(slot_key)
                if is_legacy_slot_key(slot_key)
                else f"Agent mode cannot start: the worker slot was refused ({exc})."
            ),
        )
        return
    except PermissionError as exc:
        await _fail_launch(cid, f"Agent mode cannot start: the worker slot is refused ({exc}).")
        return
    slots = _host.chat_slots()
    # Title the app-owned worker slot with the campaign's human name instead of the
    # "New Session..." placeholder: the slot is driven by AutoNudge, whose injected
    # messages never trigger the auto-titler. ``set_title`` redacts, persists and
    # pushes it, and withholds a title it could not redact; the slot key, which
    # carries no user content, is the fallback.
    title = row["name"] or slot_key
    if not untrusted._HAS_SECURITY or not slots.set_title(state, slot, title):
        slots.set_title(state, slot, slot_key)
    # The worker runs autonomously, so its tools are auto-approved and the loop never
    # stalls on per-tool approval prompts (brakes: max_cycles, Stop, sandbox,
    # governance). The grant is the app's own scoped one, bounded per campaign: it
    # ends 24 h after this run started, where the watchdog parks the campaign for
    # re-authorization (see _watchdog_loop).
    if grant_worker_trust(slot_key, slot, ttl_secs=grant_ttl(row["started_at"])):
        lifecycle._audit("campaign_auto_approve", cid)
    loop, error, _status = await slots.arm_nudge(
        state,
        slot,
        message=_RESEARCH_NUDGE.format(cid=cid, dir=storage._campaign_dir(cid)),
        idle_secs=int(row["idle_secs"] or lifecycle.DEFAULT_IDLE_SECS),
        max_cycles=int(row["max_cycles"] or 0),
        stop_sentinel_path=str(storage._campaign_dir(cid) / "STOP"),
    )
    if error is not None or loop is None:
        release_worker_trust(slot_key, slot)
        await _fail_launch(
            cid, f"Agent mode cannot start: the research worker's loop was refused ({error})."
        )


async def _stop_loop(cid: str, *, remove: bool, stop_reason: str = "") -> None:
    """Pause (remove=False) or tear down (remove=True) a campaign's AutoNudge loop.

    ``stop_reason`` names a teardown in the loop's stop log line. A gateway that
    cannot pause the app's loops removes it instead: the next Resume arms a new one.
    """
    view = _autonudge_instance()
    if view is None:
        return
    loop = find_worker_loop(view, worker_keys(cid, await recorded_worker_key(cid)))
    if not loop:
        return
    if remove or _host.nudge_update(view) is None:
        await view.remove(loop.id, stop_reason=stop_reason)
    else:
        await pause_loop(view, loop.id)
