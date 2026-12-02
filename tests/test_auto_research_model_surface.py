"""Research Lab model surfaces: the fork's model override and the withhold verdict.

The fork flow pre-selects the parent's model and may send a different one; the
campaign list/detail payloads carry the worker slot's withhold verdict and
served model so the page can say when a picked model fell back. The slot is the
one ``ctx.chat_slots.get`` answers for the worker key recorded on the campaign
row, and only when it is this app's.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from host_seam_fakes import FakeSlot, FakeState


@pytest.fixture
def make_app(tmp_path: Path):
    from aiohttp import web

    from harness import mount as register_routes

    @web.middleware
    async def _inject_user(request, handler):
        request["user"] = "test-user"
        return await handler(request)

    with (
        patch("backend.handlers.DB_PATH", tmp_path / "t.db"),
        patch("backend.handlers.RESEARCH_DIR", tmp_path / "r"),
    ):

        def _make(state: object | None = None):
            a = web.Application(middlewares=[_inject_user])
            if state is not None:
                a["state"] = state
            register_routes(a)
            return a

        yield _make


def _completed_parent(model: str) -> str:
    from backend import handlers as h

    parent = h.create_campaign(
        {
            "question": "Parent question padded long enough here",
            "sub_questions": [],
            "sources": ["web"],
            "max_cycles": 5,
            "model": model,
        }
    )
    pid = parent["id"]
    h.update_campaign_status(pid, h.CampaignStatus.COMPLETE)
    (h._campaign_dir(pid) / "FINDINGS.md").write_text("# Parent findings\n", encoding="utf-8")
    return pid


async def _fork(app, pid: str, **extra):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as c:
        r = await c.patch(
            f"/api/apps/auto-research/campaigns/{pid}",
            json={"action": "fork", "sub_questions": ["Follow-up one"], **extra},
        )
        return r.status, await r.json()


class TestForkModel:
    @pytest.mark.asyncio
    async def test_fork_without_a_model_keeps_the_parents_pick(self, make_app):
        from backend import handlers as h

        pid = _completed_parent("test-model-x")
        status, child = await _fork(make_app(), pid)
        assert status == 201
        assert h.get_campaign(child["id"])["model"] == "test-model-x"

    @pytest.mark.asyncio
    async def test_fork_runs_on_the_model_the_body_names(self, make_app):
        from backend import handlers as h

        pid = _completed_parent("test-model-x")
        status, child = await _fork(make_app(), pid, model="  test-model-y ")
        assert status == 201
        assert h.get_campaign(child["id"])["model"] == "test-model-y"

    @pytest.mark.asyncio
    async def test_fork_with_an_empty_model_inherits_the_default(self, make_app):
        from backend import handlers as h

        pid = _completed_parent("test-model-x")
        status, child = await _fork(make_app(), pid, model="")
        assert status == 201
        assert h.get_campaign(child["id"])["model"] == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", [123, "m" * 129])
    async def test_fork_rejects_an_unusable_model_and_creates_nothing(self, make_app, bad):
        from backend import handlers as h

        pid = _completed_parent("test-model-x")
        before = len(h.list_campaigns())
        status, body = await _fork(make_app(), pid, model=bad)
        assert status == 400
        assert body["code"] == "model_invalid"
        assert body["errors"]
        assert len(h.list_campaigns()) == before


class TestWorkerModelState:
    async def _read(self, app, path: str):
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(app)) as c:
            r = await c.get(path)
            assert r.status == 200
            return await r.json()

    def _campaign(self, model: str, *, key: str | None = "new") -> str:
        """A campaign whose worker key is recorded (``new``/``legacy``) or not (``None``)."""
        from backend import handlers as h
        from backend.campaign import storage

        cid = h.create_campaign(
            {"question": "A research question long enough to pass", "model": model}
        )["id"]
        if key is not None:
            storage.record_worker_slot_key(
                cid, h.research_slot_key(cid, legacy=key == "legacy")
            )
        return cid

    @pytest.mark.asyncio
    async def test_withheld_pick_carries_the_verdict_and_served_model(self, make_app):
        cid = self._campaign("test-model-x")
        slot = FakeSlot(
            key=f"auto-research-{cid}", model_withheld=True, served_model="test-model-default"
        )
        app = make_app(FakeState(slot))
        detail = await self._read(app, f"/api/apps/auto-research/campaigns/{cid}")
        assert detail["model"] == "test-model-x"
        assert detail["model_withheld"] is True
        assert detail["served_model"] == "test-model-default"
        listed = await self._read(app, "/api/apps/auto-research/campaigns")
        row = next(c for c in listed if c["id"] == cid)
        assert row["model_withheld"] is True
        assert row["served_model"] == "test-model-default"

    @pytest.mark.asyncio
    async def test_a_legacy_worker_reports_its_verdict_too(self, make_app):
        """A campaign the built-in ran keeps its ``research-<cid>`` worker."""
        cid = self._campaign("test-model-x", key="legacy")
        slot = FakeSlot(key=f"research-{cid}", model_withheld=True, served_model="m-default")
        app = make_app(FakeState(slot))
        detail = await self._read(app, f"/api/apps/auto-research/campaigns/{cid}")
        assert detail["model_withheld"] is True
        assert detail["served_model"] == "m-default"

    @pytest.mark.asyncio
    async def test_served_pick_reports_not_withheld(self, make_app):
        cid = self._campaign("test-model-x")
        slot = FakeSlot(key=f"auto-research-{cid}", model_withheld=False, served_model="test-model-x")
        app = make_app(FakeState(slot))
        detail = await self._read(app, f"/api/apps/auto-research/campaigns/{cid}")
        assert detail["model_withheld"] is False

    @pytest.mark.asyncio
    async def test_no_worker_slot_reports_unknown(self, make_app):
        cid = self._campaign("test-model-x")
        for app in (make_app(), make_app(FakeState())):
            detail = await self._read(app, f"/api/apps/auto-research/campaigns/{cid}")
            assert detail["model_withheld"] is None
            assert detail["served_model"] == ""

    @pytest.mark.asyncio
    async def test_a_campaign_never_launched_reports_unknown(self, make_app):
        """No worker key on the row: no slot is looked up, even one under the key."""
        cid = self._campaign("test-model-x", key=None)
        slot = FakeSlot(key=f"auto-research-{cid}", model_withheld=True, served_model="x")
        detail = await self._read(
            make_app(FakeState(slot)), f"/api/apps/auto-research/campaigns/{cid}"
        )
        assert detail["model_withheld"] is None
        assert detail["served_model"] == ""

    @pytest.mark.asyncio
    async def test_a_slot_that_is_not_the_apps_is_never_read(self, make_app):
        """A person's chat (or another app's) under the key is not this app's worker."""
        cid = self._campaign("test-model-x")
        slot = FakeSlot(
            key=f"auto-research-{cid}", _app="", model_withheld=True, served_model="theirs"
        )
        detail = await self._read(
            make_app(FakeState(slot)), f"/api/apps/auto-research/campaigns/{cid}"
        )
        assert detail["model_withheld"] is None
        assert detail["served_model"] == ""

    @pytest.mark.asyncio
    async def test_without_the_chat_slot_seam_the_verdict_is_unknown(
        self, make_app, bound_ctx
    ):
        cid = self._campaign("test-model-x")
        slot = FakeSlot(key=f"auto-research-{cid}", model_withheld=True, served_model="x")
        app = make_app(FakeState(slot))
        bound_ctx.chat_slots = None
        detail = await self._read(app, f"/api/apps/auto-research/campaigns/{cid}")
        assert detail["model_withheld"] is None
