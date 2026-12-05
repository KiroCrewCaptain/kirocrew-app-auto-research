"""A nudge sent after FINALIZE MODE must not erase the directive in ``guidance.txt``.

The worker is told to read ``guidance.txt`` each cycle and follow a FINALIZE MODE directive
there. The directive is written once; a nudge (or an answer to the worker's question)
written after it replaced it, so the worker never learned to consolidate its findings.
"""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest
from auto_research_helpers import isolate_fixture  # noqa: F401 - fixture
from host_seam_fakes import FakeState

from backend import handlers as h
from backend.campaign import exploration, storage

NUDGE = "Focus on the cost of the second option."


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


async def _new_campaign(client) -> str:
    resp = await client.post(
        "/api/apps/auto-research/campaigns",
        json={"question": "How do teams handle rate limiting?", "sources": ["web"]},
    )
    return (await resp.json())["id"]


async def _nudge(client, cid: str, text: str) -> None:
    resp = await client.post(f"/api/apps/auto-research/campaigns/{cid}/nudge", json={"text": text})
    assert resp.status == 200


def _guidance(cid: str) -> str:
    return (h._campaign_dir(cid) / "guidance.txt").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_nudge_after_finalize_keeps_the_finalize_directive(app):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        cid = await _new_campaign(client)
        assert h._enter_finalize(cid) is True
        await _nudge(client, cid, NUDGE)
        text = _guidance(cid)
    assert text == f"{exploration._FINALIZE_DIRECTIVE}\n\n{NUDGE}"


@pytest.mark.asyncio
async def test_a_second_nudge_after_finalize_replaces_the_first_under_the_directive(app):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        cid = await _new_campaign(client)
        await _nudge(client, cid, "Use SQLite")
        assert h._enter_finalize(cid) is True
        await _nudge(client, cid, "Use Postgres")
        await _nudge(client, cid, NUDGE)
        text = _guidance(cid)
    assert text == f"{exploration._FINALIZE_DIRECTIVE}\n\n{NUDGE}"


@pytest.mark.asyncio
async def test_a_second_nudge_before_finalize_still_replaces_the_first(app):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        cid = await _new_campaign(client)
        await _nudge(client, cid, NUDGE)
        await _nudge(client, cid, "Use SQLite")
        text = _guidance(cid)
    assert text == "Use SQLite"


@pytest.mark.asyncio
async def test_a_non_string_nudge_after_finalize_is_refused(app):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        cid = await _new_campaign(client)
        assert h._enter_finalize(cid) is True
        resp = await client.post(
            f"/api/apps/auto-research/campaigns/{cid}/nudge", json={"text": {"focus": "cost"}}
        )
        assert resp.status == 400
        text = _guidance(cid)
    assert text == exploration._FINALIZE_DIRECTIVE


@pytest.mark.asyncio
async def test_both_guidance_writers_hold_one_lock(app):
    """The nudge (request thread) and the finalize signal (watchdog thread) each
    check the flag and write under one lock, so neither can land between the
    other's check and write."""
    from aiohttp.test_utils import TestClient, TestServer

    assert not exploration._guidance_lock.locked()
    held: list[tuple[str, bool]] = []
    original = storage.write_guidance

    def _recording_write(campaign_id: str, text: str) -> None:
        held.append((text, exploration._guidance_lock.locked()))
        original(campaign_id, text)

    async with TestClient(TestServer(app)) as client:
        cid = await _new_campaign(client)
        with mock.patch.object(storage, "write_guidance", _recording_write):
            await _nudge(client, cid, "Use SQLite")
            assert h._enter_finalize(cid) is True
            await _nudge(client, cid, NUDGE)
    assert held == [
        ("Use SQLite", True),
        (exploration._FINALIZE_DIRECTIVE, True),
        (f"{exploration._FINALIZE_DIRECTIVE}\n\n{NUDGE}", True),
    ]
