"""Which thread the report export's file work runs on, and that it opens no store.

Ported from the two Research Lab cases of Kiro Crew's
``test/test_artifacts_store_off_loop.py``. The built-in opened the gateway's
artifact store in its own process, whose writes sync each file to the device
under its single lock. This copy saves the report through the gateway's artifact
create route, which runs the store off the gateway loop itself; what the app
still does on its own is write the report file the route reads, which is as large
as the campaign made it, so that write must stay off the event loop too.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from aiohttp.test_utils import make_mocked_request

from backend import handlers as research_handlers
from backend.campaign import publication
from host_seam_fakes import FakeGateway


@pytest.mark.asyncio
async def test_the_report_file_is_written_off_loop_and_saved_through_the_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound_ctx
) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []
    real = publication._write_report_file

    def _watched(path: Path, html: str) -> str:
        seen.append(threading.get_ident())
        return real(path, html)

    monkeypatch.setattr(publication, "_write_report_file", _watched)
    # The slug persist writes the campaigns DB and has its own off-loop tests.
    monkeypatch.setattr(publication, "_persist_report_slug", lambda *a, **k: None)

    async with FakeGateway() as gateway:
        gateway.bind(bound_ctx)
        slug, name, regenerated = await publication._publish_report_artifact(
            "a1b2c3d4", "Does it sync?", "<p>report</p>", None
        )
        assert slug and name.startswith("Research:") and not regenerated
        (create,) = gateway.of("create")
        assert create["body"]["source_path"] == str(
            Path(publication.report_file("a1b2c3d4")).resolve()
        )

    assert seen and all(ident != loop_thread for ident in seen)
    assert publication.report_file("a1b2c3d4").read_text(encoding="utf-8") == "<p>report</p>"


@pytest.mark.asyncio
async def test_the_report_status_probe_reads_the_route_not_a_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound_ctx
) -> None:
    async with FakeGateway() as gateway:
        gateway.bind(bound_ctx)
        slug, _name, _regenerated = await publication._publish_report_artifact(
            "a1b2c3d4", "Does it sync?", "<p>report</p>", None
        )
        monkeypatch.setattr(
            publication, "_read_report_slug", lambda cid: {"report_artifact_slug": slug}
        )
        req = make_mocked_request("GET", "/api/apps/auto-research/campaigns/a1b2c3d4/report-status",
                                  match_info={"id": "a1b2c3d4"})
        req["user"] = "tester"

        resp = await research_handlers._handle_report_status(req)

        assert json.loads(resp.text)["slug"] == slug
        (listed,) = gateway.of("list")
        assert listed["query"] == {
            "source_path": str(Path(publication.report_file("a1b2c3d4")).resolve())
        }
