"""A fork keeps the scope constraints the person answered in the challenge tree.

The fork flow sends the answered clarifiers as ``scope_constraints`` next to the
sub-questions. A campaign created through the setup wizard stores them and the
worker's brief lists them under "Scope & Constraints"; the fork must do the same.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from auto_research_helpers import isolate_fixture  # noqa: F401 - fixture
from host_seam_fakes import FakeState

from backend import handlers as h
from backend.campaign import publication, storage

CONSTRAINTS = [
    {"q": "Production or exploration?", "a": "production"},
    {"q": "Which region?", "a": "eu-west-1 only"},
]


def _constraint_lines() -> list[str]:
    """The brief line for each answered clarifier, built from what the test sends."""
    return [f"- {c['q']} → {c['a']}" for c in CONSTRAINTS]


@pytest.fixture
def app(tmp_path: Path):
    from aiohttp import web
    from harness import mount as register_routes

    @web.middleware
    async def _inject_user(request, handler):
        request["user"] = "test-user"
        return await handler(request)

    a = web.Application(middlewares=[_inject_user])
    a["state"] = FakeState()
    register_routes(a)
    return a


def _completed_parent() -> str:
    parent = h.create_campaign(
        {"question": "Parent question padded long enough here", "max_cycles": 5}
    )
    pid = parent["id"]
    h.update_campaign_status(pid, h.CampaignStatus.COMPLETE)
    (h._campaign_dir(pid) / "FINDINGS.md").write_text("# Parent findings\n", encoding="utf-8")
    return pid


def _brief(cid: str) -> str:
    """The brief the worker reads, rendered from the row the launch path reads."""
    db = storage._get_db()
    try:
        row = db.execute(
            "SELECT name, question, sub_questions, sources, scope_constraints, max_cycles, "
            "idle_secs, success_criteria, auto_approve, parallel_workers, model, started_at "
            "FROM campaigns WHERE id = ?",
            (cid,),
        ).fetchone()
    finally:
        db.close()
    publication._write_brief(cid, row)
    return (h._campaign_dir(cid) / "brief.md").read_text(encoding="utf-8")


async def _fork(client, pid: str, **extra) -> str:
    resp = await client.patch(
        f"/api/apps/auto-research/campaigns/{pid}",
        json={
            "action": "fork",
            "sub_questions": [{"text": "Follow-up", "origin": "grill"}],
            **extra,
        },
    )
    assert resp.status == 201
    return (await resp.json())["id"]


@pytest.mark.asyncio
async def test_a_fork_brief_lists_the_answered_scope_constraints(app):
    from aiohttp.test_utils import TestClient, TestServer

    pid = _completed_parent()
    async with TestClient(TestServer(app)) as client:
        child = await _fork(client, pid, scope_constraints=CONSTRAINTS)
    brief = _brief(child)
    assert "## Scope & Constraints" in brief
    for line in _constraint_lines():
        assert line in brief


@pytest.mark.asyncio
async def test_a_fork_stores_the_scope_constraints_it_was_sent(app):
    from aiohttp.test_utils import TestClient, TestServer

    pid = _completed_parent()
    async with TestClient(TestServer(app)) as client:
        child = await _fork(client, pid, scope_constraints=CONSTRAINTS)
    db = storage._get_db()
    try:
        raw = db.execute(
            "SELECT scope_constraints FROM campaigns WHERE id = ?", (child,)
        ).fetchone()[0]
    finally:
        db.close()
    assert json.loads(raw) == CONSTRAINTS


@pytest.mark.asyncio
async def test_a_fork_without_constraints_has_no_constraints_section(app):
    from aiohttp.test_utils import TestClient, TestServer

    pid = _completed_parent()
    async with TestClient(TestServer(app)) as client:
        child = await _fork(client, pid)
    assert "Scope & Constraints" not in _brief(child)


@pytest.mark.asyncio
async def test_a_created_campaign_brief_lists_the_scope_constraints(app):
    """The guarded sibling: the wizard's create path keeps the same field."""
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/apps/auto-research/campaigns",
            json={
                "question": "How do teams handle rate limiting?",
                "sources": ["web"],
                "scope_constraints": CONSTRAINTS,
            },
        )
        assert resp.status == 201
        cid = (await resp.json())["id"]
    brief = _brief(cid)
    for line in _constraint_lines():
        assert line in brief
