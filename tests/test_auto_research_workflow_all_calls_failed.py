"""A workflow run whose every agent call failed is a failed campaign, not a complete one.

The research workflow tolerates a failed agent call (``ctx.agent`` answers ``None``,
the script skips it), so a provider that is rate limited or signed out for the whole
run still lets the script return: the run ends ``finished`` with no findings and an
empty report. ``_poll_workflow_campaign`` read ``finished`` as success and settled
the campaign COMPLETE with the ``(no findings gathered)`` placeholder over any
earlier report, where agent mode settles the same silence as FAILED and tells the
person to resume. The poll now reads the run's own agent results and settles a
finished run that has no findings, no report and a failed agent call as FAILED.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from auto_research_handlers_coverage_helpers import _isolate_fixture  # noqa: F401
from auto_research_handlers_coverage_helpers import _no_autonudge  # noqa: F401
from auto_research_handlers_coverage_helpers import _no_stray_sse_queues  # noqa: F401
from auto_research_handlers_coverage_helpers import sse_fixture  # noqa: F401
from auto_research_handlers_coverage_helpers import _campaign, _running, _status
from workflow_seam_helpers import bind_workflows

from backend import handlers as h
from kiro_crew.testing.wait import async_wait_until


def _state(snap: dict[str, Any]) -> SimpleNamespace:
    bind_workflows(result=MagicMock(return_value=snap))
    return SimpleNamespace()


def _agent(agent_id: str, label: str, *, ok: bool) -> list[dict]:
    return [
        {"type": "agent_started", "data": {"agent_id": agent_id, "label": label}},
        {
            "type": "agent_finished",
            "data": {
                "agent_id": agent_id,
                "ok": ok,
                "result_summary": "found it" if ok else "",
                "error": "" if ok else "agent returned no result",
            },
        },
    ]


def _finished(events: list[dict], *, report: str = "", findings: list[str] | None = None) -> dict:
    return {
        "status": "finished",
        "events": events,
        "result": {
            "question": "q",
            "report": report,
            "findings": findings or [],
            "rounds_run": 1,
            "done": False,
            "open_followups": [],
        },
    }


async def _poll(cid: str, snap: dict[str, Any]) -> None:
    await h._poll_workflow_campaign(cid, _state(snap), h.get_campaign(cid)["started_at"])


def _all_failed_events() -> list[dict]:
    return [
        *_agent("a0", "investigate: rate limits", ok=False),
        *_agent("a1", "investigate: pricing", ok=False),
        *_agent("a2", "propose follow-ups", ok=False),
        *_agent("a3", "synthesis check", ok=False),
        *_agent("a4", "finalize: synthesize report", ok=False),
    ]


class TestFinishedRunWithEveryAgentCallFailed:
    @pytest.mark.asyncio
    async def test_the_campaign_fails_instead_of_completing(self, _isolate: Path, sse):
        cid = _campaign(execution_mode="workflow")
        _running(cid)
        h._write_workflow_run_id(cid, "run-1")
        await _poll(cid, _finished(_all_failed_events()))
        assert _status(cid) == h.CampaignStatus.FAILED
        assert "without completing" in (h.get_campaign(cid) or {})["error_message"]
        await async_wait_until(lambda: "failed" in sse.types())
        assert sse.types() == ["failed"]

    @pytest.mark.asyncio
    async def test_an_earlier_report_is_not_overwritten_by_the_placeholder(
        self, _isolate: Path, sse
    ):
        cid = _campaign(execution_mode="workflow")
        _running(cid)
        h._write_workflow_run_id(cid, "run-2")
        findings = h._campaign_dir(cid) / "FINDINGS.md"
        findings.write_text("# Earlier report\nKept from the first run.", encoding="utf-8")
        await _poll(cid, _finished(_all_failed_events()))
        assert findings.read_text(encoding="utf-8") == "# Earlier report\nKept from the first run."

    @pytest.mark.asyncio
    async def test_a_plan_call_that_failed_before_any_investigation_also_fails(
        self, _isolate: Path, sse
    ):
        cid = _campaign(execution_mode="workflow")
        _running(cid)
        h._write_workflow_run_id(cid, "run-1")
        events = [
            *_agent("a0", "plan: decompose", ok=False),
            *_agent("a1", "finalize: synthesize report", ok=False),
        ]
        await _poll(cid, _finished(events))
        assert _status(cid) == h.CampaignStatus.FAILED


class TestFinishedRunThatStillHasSomethingToShow:
    @pytest.mark.asyncio
    async def test_one_good_investigation_still_completes(self, _isolate: Path, sse):
        cid = _campaign(execution_mode="workflow")
        _running(cid)
        h._write_workflow_run_id(cid, "run-1")
        events = [
            *_agent("a0", "investigate: rate limits", ok=True),
            *_agent("a1", "investigate: pricing", ok=False),
            *_agent("a2", "finalize: synthesize report", ok=False),
        ]
        await _poll(cid, _finished(events, findings=["### rate limits\nfound it"]))
        assert _status(cid) == h.CampaignStatus.COMPLETE
        good = [e for e in events if e["type"] == "agent_finished" and e["data"]["ok"]]
        assert len(h._list_cycle_files(cid)) == len(good)

    @pytest.mark.asyncio
    async def test_a_report_with_failed_follow_up_calls_still_completes(self, _isolate: Path, sse):
        cid = _campaign(execution_mode="workflow")
        _running(cid)
        h._write_workflow_run_id(cid, "run-1")
        events = [
            *_agent("a0", "investigate: rate limits", ok=False),
            *_agent("a1", "finalize: synthesize report", ok=True),
        ]
        await _poll(cid, _finished(events, report="# Report\nNothing was found."))
        assert _status(cid) == h.CampaignStatus.COMPLETE
        assert (h._campaign_dir(cid) / "FINDINGS.md").read_text(
            encoding="utf-8"
        ) == "# Report\nNothing was found."

    @pytest.mark.asyncio
    async def test_a_run_that_made_no_failed_call_keeps_the_placeholder(self, _isolate: Path, sse):
        cid = _campaign(execution_mode="workflow")
        _running(cid)
        h._write_workflow_run_id(cid, "run-1")
        await _poll(cid, _finished([]))
        assert _status(cid) == h.CampaignStatus.COMPLETE
        assert (h._campaign_dir(cid) / "FINDINGS.md").read_text(
            encoding="utf-8"
        ) == "(no findings gathered)"


class TestStatusesThatAlreadyFailed:
    @pytest.mark.asyncio
    async def test_a_failed_run_keeps_the_engine_error(self, _isolate: Path, sse):
        cid = _campaign(execution_mode="workflow")
        _running(cid)
        h._write_workflow_run_id(cid, "run-1")
        snap = {"status": "failed", "events": _all_failed_events(), "error": "engine exploded"}
        await _poll(cid, snap)
        assert _status(cid) == h.CampaignStatus.FAILED
        assert (h.get_campaign(cid) or {})["error_message"] == "engine exploded"
        assert sse.types() == ["failed"]
