"""Coverage for the auto-research routes that act on one campaign (``handlers.py``).

The report, nudge and add-question routes; artifact export and the knowledge
library, with their 404 / 409 / 429 / 503 taxonomy; the loop, question and
findings helpers behind them; ``_handle_action``'s worker dispatch; undecodable
bodies; and emergent exploration. Isolation is the shape
``test_auto_research_handlers_coverage.py`` uses, from
``auto_research_handlers_coverage_helpers.py``: ``DB_PATH`` / ``RESEARCH_DIR`` in
``tmp_path``, every boundary patched, and handlers invoked through
``make_mocked_request``. The worker's seams are ``host_seam_fakes.py``'s, and the
two gateway routes the exports call are a ``FakeGateway`` on a loopback test
server, so no subprocess and no real gateway.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from auto_research_handlers_coverage_helpers import _isolate_fixture  # noqa: F401
from auto_research_handlers_coverage_helpers import _no_autonudge  # noqa: F401
from auto_research_handlers_coverage_helpers import _no_stray_sse_queues  # noqa: F401
from auto_research_handlers_coverage_helpers import sse_fixture  # noqa: F401
from auto_research_handlers_coverage_helpers import (
    _app,
    _body,
    _campaign,
    _mk,
    _running,
    _status,
    _write_finding,
)
from dashboard_owner_helpers import as_owner

from backend import _gateway_api, _host
from backend import handlers as h
from backend.campaign import LOGGER_NAME, publication, storage
from host_seam_fakes import FakeGateway, FakeState, bound_seams, worker_slot
from kiro_crew.testing.wait import await_until
from synthetic_credentials_helpers import github_classic

SECRET = github_classic(seed=21)


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The worker's seams on the bound context, with one dashboard state they act on.

    ``_autonudge_instance`` is the app's view of its own loops on that state, as
    ``ctx.chat_slots.nudges(state)`` answers it.
    """
    slots, grants, service = bound_seams()
    state = FakeState()
    view = slots.nudges(state)
    monkeypatch.setattr(h, "_autonudge_instance", lambda *_: view)
    return SimpleNamespace(slots=slots, grants=grants, service=service, state=state, view=view)


@pytest_asyncio.fixture
async def gateway(bound_ctx):
    """The two declared host routes on a loopback server, bound to the context."""
    async with FakeGateway() as gw:
        gw.bind(bound_ctx)
        yield gw


# --- report / nudge / add-question ----------------------------------------


class TestReportAndNudge:
    def test_read_report_of_an_invalid_id_is_empty(self):
        assert h._read_report("../etc") == ""

    def test_read_report_of_an_unreadable_file_is_empty(self, _isolate: Path):
        cid = _campaign()
        report = h._campaign_dir(cid) / "FINDINGS.md"
        report.write_text("body")
        with mock.patch.object(Path, "read_text", side_effect=OSError("nope")):
            assert h._read_report(cid) == ""

    @pytest.mark.asyncio
    async def test_report_endpoint_serves_the_findings_file(self, _isolate: Path):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("# Key finding")
        resp = await h._handle_report(
            _mk("GET", f"campaigns/{cid}/report", app=_app(), match={"id": cid})
        )
        assert _body(resp)["report"] == "# Key finding"

    @pytest.mark.asyncio
    async def test_report_endpoint_reads_the_findings_file_off_the_event_loop(self, _isolate: Path):
        """FINDINGS.md is the agent's cumulative report and grows every cycle,
        so the path checks and the full read must run in a worker thread, not
        on the event loop every session shares. The read is still redacted."""
        import threading

        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("# Key finding")
        loop_thread = threading.get_ident()
        real_read = h.publication._read_report
        seen_threads: list[int] = []

        def _record(campaign_id: str) -> str:
            seen_threads.append(threading.get_ident())
            return real_read(campaign_id)

        with (
            mock.patch.object(h.publication, "_read_report", side_effect=_record),
            mock.patch.object(
                h.untrusted, "_redact_finding", side_effect=lambda d: {"v": d["v"] + "!"}
            ) as redact,
        ):
            resp = await h._handle_report(
                _mk("GET", f"campaigns/{cid}/report", app=_app(), match={"id": cid})
            )
        assert _body(resp)["report"] == "# Key finding!"
        redact.assert_called_once_with({"v": "# Key finding"})
        assert len(seen_threads) == 1
        assert seen_threads[0] != loop_thread

    @pytest.mark.asyncio
    async def test_nudge_is_refused_in_workflow_mode(self, _isolate: Path):
        cid = _campaign(execution_mode="workflow")
        resp = await h._handle_nudge(
            _mk("POST", f"campaigns/{cid}/nudge", app=_app(), match={"id": cid}, body={"text": "x"})
        )
        assert resp.status == 409
        assert "workflow mode" in _body(resp)["error"]

    @pytest.mark.asyncio
    async def test_nudge_requires_text(self, _isolate: Path):
        cid = _campaign()
        resp = await h._handle_nudge(
            _mk("POST", f"campaigns/{cid}/nudge", app=_app(), match={"id": cid}, body={"text": ""})
        )
        assert resp.status == 400
        assert _body(resp)["error"] == "text required"

    @pytest.mark.asyncio
    async def test_add_question_is_refused_in_workflow_mode(self, _isolate: Path):
        cid = _campaign(execution_mode="workflow")
        resp = await h._handle_add_question(
            _mk(
                "POST",
                f"campaigns/{cid}/questions",
                app=_app(),
                match={"id": cid},
                body={"text": "q"},
            )
        )
        assert resp.status == 409

    @pytest.mark.asyncio
    async def test_add_question_requires_text(self, _isolate: Path):
        cid = _campaign()
        resp = await h._handle_add_question(
            _mk(
                "POST",
                f"campaigns/{cid}/questions",
                app=_app(),
                match={"id": cid},
                body={"text": " "},
            )
        )
        assert resp.status == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", [7, ["q"], {"q": 1}, True], ids=repr)
    async def test_add_question_with_non_string_text_is_a_coded_400(
        self, _isolate: Path, text: object
    ):
        cid = _campaign()
        # Served over HTTP, so a `.strip()` crash is the 500 a client sees.
        app = as_owner(web.Application())
        app.router.add_post("/campaigns/{id}/questions", h._handle_add_question)
        async with TestClient(TestServer(app)) as client:
            resp = await client.post(f"/campaigns/{cid}/questions", json={"text": text})
            assert resp.status == 400
            assert await resp.json() == {
                "error": "text must be a string",
                "code": "invalid_field_type",
            }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [{}, {"text": None}])
    async def test_add_question_with_null_or_missing_text_is_still_text_required(
        self, _isolate: Path, body: dict
    ):
        cid = _campaign()
        resp = await h._handle_add_question(
            _mk("POST", f"campaigns/{cid}/questions", app=_app(), match={"id": cid}, body=body)
        )
        assert resp.status == 400
        assert _body(resp)["error"] == "text required"

    @pytest.mark.asyncio
    async def test_add_question_of_a_missing_campaign_is_a_404(self, _isolate: Path):
        _campaign()
        resp = await h._handle_add_question(
            _mk(
                "POST",
                "campaigns/deadbeef/questions",
                app=_app(),
                match={"id": "deadbeef"},
                body={"text": "q"},
            )
        )
        assert resp.status == 404

    @pytest.mark.asyncio
    async def test_add_question_appends_and_rewrites_the_brief(self, _isolate: Path, sse):
        cid = _campaign()
        resp = await h._handle_add_question(
            _mk(
                "POST",
                f"campaigns/{cid}/questions",
                app=_app(),
                match={"id": cid},
                body={"text": "What does the cap cost?"},
            )
        )
        subs = _body(resp)["sub_questions"]
        assert subs == [{"text": "What does the cap cost?", "origin": "manual", "status": "open"}]
        brief = (h._campaign_dir(cid) / "brief.md").read_text()
        assert "What does the cap cost?" in brief
        assert sse.types() == ["question_added"]


# --- artifact export ------------------------------------------------------


class TestArtifactRoutes:
    """The report export goes through the gateway's artifact create route
    (``=/api/artifacts``) with the app's token; its ``source_path`` dedup keeps
    every export of one campaign on one artifact."""

    @pytest.mark.asyncio
    async def test_report_status_without_a_gateway_to_call(self, _isolate: Path):
        cid = _campaign()
        resp = await h._handle_report_status(_mk("GET", "s", app=_app(), match={"id": cid}))
        assert _body(resp) == {"slug": None}

    @pytest.mark.asyncio
    async def test_report_status_of_a_missing_campaign_is_a_404(self, _isolate: Path, gateway):
        _campaign()
        resp = await h._handle_report_status(_mk("GET", "s", app=_app(), match={"id": "deadbeef"}))
        assert resp.status == 404

    @pytest.mark.asyncio
    async def test_report_status_without_an_export_is_null(self, _isolate: Path, gateway):
        cid = _campaign()
        resp = await h._handle_report_status(_mk("GET", "s", app=_app(), match={"id": cid}))
        assert _body(resp) == {"slug": None}
        # Nothing was exported, so nothing is asked of the library.
        assert gateway.requests == []

    @pytest.mark.asyncio
    async def test_report_status_returns_the_live_slug_by_source_path(
        self, _isolate: Path, gateway
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        exported = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        slug = _body(exported)["slug"]
        resp = await h._handle_report_status(_mk("GET", "s", app=_app(), match={"id": cid}))
        assert _body(resp) == {"slug": slug}
        listed = gateway.of("list")[-1]
        assert listed["query"] == {
            "source_path": os.path.realpath(publication.report_file(cid))
        }
        assert listed["cookie"] == f"mc_token_{gateway.server.port}={gateway.token}"

    @pytest.mark.asyncio
    async def test_report_status_hides_a_deleted_artifact(self, _isolate: Path, gateway):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        exported = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        del gateway.artifacts[_body(exported)["slug"]]
        resp = await h._handle_report_status(_mk("GET", "s", app=_app(), match={"id": cid}))
        assert _body(resp) == {"slug": None}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("listed", [True, False], ids=["still-listed", "deleted"])
    async def test_a_slug_saved_without_a_report_file_is_looked_up_in_the_whole_list(
        self, _isolate: Path, gateway, listed: bool
    ):
        """An export made before the report file existed has no source path to
        filter on: its stored slug is answered while the library still lists it."""
        cid = _campaign()
        _set_slug(cid, "legacy-1")
        if listed:
            gateway.artifacts["legacy-1"] = {
                "slug": "legacy-1",
                "name": "Research: old",
                "kind": "html",
                "source_path": "",
                "content": "",
                "version": 1,
            }
        resp = await h._handle_report_status(_mk("GET", "s", app=_app(), match={"id": cid}))
        assert _body(resp) == {"slug": "legacy-1" if listed else None}
        assert [r["query"] for r in gateway.of("list")] == [{}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure",
        [RuntimeError("library on fire"), _gateway_api.GatewayUnavailable("unreachable")],
        ids=["broken", "unreachable"],
    )
    async def test_report_status_survives_a_failing_lookup(
        self, _isolate: Path, gateway, monkeypatch: pytest.MonkeyPatch, failure: Exception
    ):
        cid = _campaign()
        _set_slug(cid, "slug-1")

        async def _list(**_query: str):
            raise failure

        monkeypatch.setattr(_gateway_api, "list_artifacts", _list)
        resp = await h._handle_report_status(_mk("GET", "s", app=_app(), match={"id": cid}))
        assert _body(resp) == {"slug": None}

    @pytest.mark.asyncio
    async def test_to_artifact_without_a_gateway_to_call_is_a_503(self, _isolate: Path):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 503
        assert "Artifact system unavailable" in _body(resp)["error"]

    @pytest.mark.asyncio
    async def test_to_artifact_with_an_empty_origin_is_a_503(self, _isolate: Path, bound_ctx):
        """``ctx.gateway_origin()`` answers ``""`` for a gateway bound to one
        interface: there is nothing to call, and no port is guessed."""
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        bound_ctx.gateway_origin = lambda: ""

        async def _token() -> str:
            return "t"

        bound_ctx.app_token = _token
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 503

    @pytest.mark.asyncio
    async def test_to_artifact_without_a_token_is_a_503(self, _isolate: Path, gateway):
        """A disabled app gets no token, so the call is refused, never sent bare."""
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        gateway.token = ""
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 503
        assert gateway.requests == []
        assert _get_slug(cid) is None

    @pytest.mark.asyncio
    async def test_to_artifact_without_findings_is_a_404(self, _isolate: Path, gateway):
        cid = _campaign()
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 404
        assert _body(resp)["error"] == "No findings yet"

    @pytest.mark.asyncio
    async def test_to_artifact_falls_back_to_a_mechanical_render(
        self, _isolate: Path, gateway, bound_ctx
    ):
        cid = _campaign(sub_questions=[{"text": "Sub one", "status": "answered"}])
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("Line one\n\nLine two")
        req = _mk("POST", "a", app=_app(), match={"id": cid})
        resp = await h._handle_to_artifact(req)
        assert resp.status == 201
        body = _body(resp)
        assert body == {"slug": body["slug"], "name": body["name"], "regenerated": False}
        (created,) = gateway.of("create")
        html = created["body"]["content"]
        assert "<!DOCTYPE html>" in html
        assert "Line one" in html
        assert "✅ Sub one" in html
        assert created["body"]["kind"] == "html"
        assert created["body"]["tags"] == ["research"]
        assert _get_slug(cid) == body["slug"]
        # The draft was asked of a one-shot charged to the person who clicked.
        (call,) = bound_ctx.turns.calls
        assert call["label"] == "report"
        assert call["on_behalf_of"] is req

    @pytest.mark.asyncio
    async def test_the_report_file_is_the_source_path_and_holds_the_html(
        self, _isolate: Path, gateway
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 201
        (created,) = gateway.of("create")
        report = publication.report_file(cid)
        assert created["body"]["source_path"] == os.path.realpath(report)
        # In the app's own data directory, never the agent-writable campaign dir.
        assert report.parent.parent == _host.app_data_dir()
        assert not report.resolve().is_relative_to(h._campaign_dir(cid).resolve())
        assert report.read_text(encoding="utf-8") == created["body"]["content"]
        assert created["cookie"] == f"mc_token_{gateway.server.port}={gateway.token}"

    @pytest.mark.asyncio
    async def test_to_artifact_prefers_the_llm_authored_html(
        self, _isolate: Path, gateway, bound_ctx
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        bound_ctx.turns.reply = "```html\n<!DOCTYPE html><p>authored</p>\n```"
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 201
        assert gateway.of("create")[0]["body"]["content"] == "<!DOCTYPE html><p>authored</p>"

    @pytest.mark.asyncio
    async def test_to_artifact_falls_back_when_the_llm_fails(
        self, _isolate: Path, gateway, bound_ctx
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        bound_ctx.turns.reply = RuntimeError("one-shot refused")
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 201
        assert "<!DOCTYPE html>" in gateway.of("create")[0]["body"]["content"]

    @pytest.mark.asyncio
    async def test_to_artifact_without_one_shots_renders_mechanically(
        self, _isolate: Path, gateway, bound_ctx
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        bound_ctx.turns = None
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 201
        assert "<!DOCTYPE html>" in gateway.of("create")[0]["body"]["content"]

    @pytest.mark.asyncio
    async def test_the_artifact_name_and_content_are_redacted(self, _isolate: Path, gateway):
        cid = _campaign(question=f"How do teams rotate {SECRET} safely?")
        (h._campaign_dir(cid) / "FINDINGS.md").write_text(f"found {SECRET} in a config")
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 201
        body = gateway.of("create")[0]["body"]
        assert SECRET not in body["name"]
        assert SECRET not in body["content"]
        assert SECRET not in publication.report_file(cid).read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_to_artifact_reuses_the_artifact_as_a_new_version(
        self, _isolate: Path, gateway
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings one")
        first = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings two")
        second = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert (first.status, second.status) == (201, 200)
        assert _body(second)["regenerated"] is True
        assert _body(second)["slug"] == _body(first)["slug"]
        (art,) = gateway.artifacts.values()
        assert art["version"] == 2
        assert "findings two" in art["content"]

    @pytest.mark.asyncio
    async def test_to_artifact_rebinds_when_the_stored_slug_is_dead(
        self, _isolate: Path, gateway
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        _set_slug(cid, "slug-dead")
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 201
        assert _body(resp)["regenerated"] is False
        assert _get_slug(cid) == _body(resp)["slug"] != "slug-dead"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("refused", "answered"), [(413, 413), (409, 409), (500, 503)])
    async def test_a_refused_create_answers_with_the_routes_reason(
        self, _isolate: Path, gateway, refused: int, answered: int
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        gateway.artifact_status = refused
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == answered
        assert _body(resp) == {"error": "refused"}
        assert _get_slug(cid) is None

    @pytest.mark.asyncio
    async def test_an_unreachable_gateway_is_a_503(
        self, _isolate: Path, gateway, monkeypatch: pytest.MonkeyPatch
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")

        async def _create(_body: dict):
            raise _gateway_api.GatewayUnavailable("the gateway could not be reached")

        monkeypatch.setattr(_gateway_api, "create_artifact", _create)
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid}))
        assert resp.status == 503
        assert "could not be reached" in _body(resp)["error"]

    @pytest.mark.asyncio
    async def test_concurrent_first_exports_share_one_artifact(
        self, _isolate: Path, gateway, monkeypatch: pytest.MonkeyPatch
    ):
        """Two first exports that both read an unbound slug must bind one
        artifact: the per-campaign export lock serializes the slug read, the
        create and the slug persist."""
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        authoring = 0
        both_authoring = asyncio.Event()

        async def _author(*_a, **_k) -> str:
            # Hold each export in authoring until both have read the empty slug.
            nonlocal authoring
            authoring += 1
            if authoring == 2:
                both_authoring.set()
            await both_authoring.wait()
            return "<p>report</p>"

        monkeypatch.setattr(publication, "_author_report_html", _author)
        # Bounded: if the exports stop overlapping in authoring, the first one
        # waits forever for the second, and the test must fail by name.
        first, second = await await_until(
            asyncio.gather(
                h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid})),
                h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": cid})),
            ),
            what="both concurrent first exports",
        )
        assert len(gateway.artifacts) == 1
        (slug,) = gateway.artifacts
        assert sorted([first.status, second.status]) == [200, 201]
        assert _body(first)["slug"] == _body(second)["slug"] == slug
        assert _get_slug(cid) == slug
        assert not publication._report_export_locks

    def test_render_escapes_hostile_findings_and_bare_sub_questions(self):
        html = h._render_findings_html(
            "<script>q</script>",
            ["bare one", {"text": "d", "origin": "emergent"}],
            "a\n\nb",
            3,
            "a1b2c3d4",
        )
        assert "<script>q</script>" not in html
        assert "&lt;script&gt;" in html
        assert "🔍 bare one" in html
        assert "(emergent)" in html
        assert "3 cycles" in html


def _set_slug(cid: str, slug: str) -> None:
    db = h._get_db()
    db.execute("UPDATE campaigns SET report_artifact_slug = ? WHERE id = ?", (slug, cid))
    db.commit()
    db.close()


def _get_slug(cid: str) -> str | None:
    db = h._get_db()
    row = db.execute("SELECT report_artifact_slug FROM campaigns WHERE id = ?", (cid,)).fetchone()
    db.close()
    return row["report_artifact_slug"] if row else None


# --- knowledge library ----------------------------------------------------


class TestKnowledgeRoutes:
    """The findings go to the gateway's Knowledge Library upload route
    (``=/api/knowledge/ingest``); the source id it answers is recorded on the
    campaign, which is what the status probe answers from."""

    @pytest.mark.asyncio
    async def test_status_without_a_recorded_source_is_false(self, _isolate: Path):
        cid = _campaign()
        resp = await h._handle_knowledge_status(_mk("GET", "k", app=_app(), match={"id": cid}))
        assert _body(resp) == {"in_library": False}

    @pytest.mark.asyncio
    async def test_status_reports_the_recorded_source(self, _isolate: Path):
        cid = _campaign()
        storage.record_knowledge_source_id(cid, "src-7")
        resp = await h._handle_knowledge_status(_mk("GET", "k", app=_app(), match={"id": cid}))
        assert _body(resp) == {"in_library": True, "source_id": "src-7"}

    @pytest.mark.asyncio
    async def test_status_survives_a_broken_record_read(
        self, _isolate: Path, monkeypatch: pytest.MonkeyPatch
    ):
        cid = _campaign()

        def _broken(_cid: str) -> str:
            raise RuntimeError("db gone")

        monkeypatch.setattr(storage, "knowledge_source_id", _broken)
        resp = await h._handle_knowledge_status(_mk("GET", "k", app=_app(), match={"id": cid}))
        assert _body(resp) == {"in_library": False}

    def test_the_recorded_source_is_not_served_with_the_campaign(self, _isolate: Path):
        cid = _campaign()
        storage.record_knowledge_source_id(cid, "src-7")
        assert "knowledge_source_id" not in h.get_campaign(cid)
        assert all("knowledge_source_id" not in c for c in h.list_campaigns())

    @pytest.mark.asyncio
    async def test_ingest_without_findings_is_a_404(self, _isolate: Path, gateway):
        cid = _campaign()
        resp = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert resp.status == 404
        assert gateway.requests == []

    @pytest.mark.asyncio
    async def test_ingest_without_a_gateway_to_call_is_a_503(self, _isolate: Path):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        resp = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert resp.status == 503
        assert "Knowledge Library unavailable" in _body(resp)["error"]

    @pytest.mark.asyncio
    async def test_ingest_without_a_token_is_a_503(self, _isolate: Path, gateway):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        gateway.token = ""
        resp = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert resp.status == 503
        assert "Knowledge Library unavailable" in _body(resp)["error"]
        assert gateway.requests == []
        assert storage.knowledge_source_id(cid) is None

    @pytest.mark.asyncio
    async def test_ingest_refuses_a_recorded_duplicate(self, _isolate: Path, gateway):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        storage.record_knowledge_source_id(cid, "src-3")
        resp = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert resp.status == 409
        assert _body(resp) == {"error": "Already in Knowledge Library", "id": "src-3"}
        assert gateway.requests == []

    @pytest.mark.asyncio
    async def test_ingest_uploads_the_scrubbed_findings_and_records_the_source(
        self, _isolate: Path, gateway
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text(f"findings body with {SECRET}")
        resp = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert resp.status == 201
        assert _body(resp) == {"id": "src-1", "status": "ingesting"}
        (upload,) = gateway.of("ingest")
        assert upload["field"] == "file"
        assert upload["filename"] == f"research-lab-{cid}.md"
        assert upload["cookie"] == f"mc_token_{gateway.server.port}={gateway.token}"
        assert "findings body" in upload["content"]
        assert SECRET not in upload["content"]
        assert storage.knowledge_source_id(cid) == "src-1"
        # No copy of the findings is left in the agent-writable campaign dir.
        assert not (h._campaign_dir(cid) / "findings_for_knowledge.md").exists()
        # The second add is the 409 the status probe agrees with.
        again = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert again.status == 409
        status = await h._handle_knowledge_status(_mk("GET", "k", app=_app(), match={"id": cid}))
        assert _body(status) == {"in_library": True, "source_id": "src-1"}

    @pytest.mark.asyncio
    async def test_a_spent_import_budget_adds_nothing_and_says_so(self, _isolate: Path, gateway):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        gateway.knowledge_status = 429
        resp = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert resp.status == 429
        body = _body(resp)
        assert body["code"] == "import_budget_exceeded"
        assert "Try again" in body["error"]
        assert storage.knowledge_source_id(cid) is None
        # Once the budget clears, the same campaign is added.
        gateway.knowledge_status = 200
        retry = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert retry.status == 201
        assert storage.knowledge_source_id(cid) == "src-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("refused", "answered"), [(413, 413), (400, 400), (500, 503)])
    async def test_a_refused_upload_records_nothing_and_names_the_reason(
        self, _isolate: Path, gateway, refused: int, answered: int
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")
        gateway.knowledge_status = refused
        gateway.knowledge_body = {"error": "file too large (max 1 MB)"}
        resp = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert resp.status == answered
        assert _body(resp)["error"] == "file too large (max 1 MB)"
        assert storage.knowledge_source_id(cid) is None

    @pytest.mark.asyncio
    async def test_an_unreachable_gateway_is_a_503(
        self, _isolate: Path, gateway, monkeypatch: pytest.MonkeyPatch
    ):
        cid = _campaign()
        (h._campaign_dir(cid) / "FINDINGS.md").write_text("findings")

        async def _upload(_name: str, _content: str):
            raise _gateway_api.GatewayUnavailable("the gateway could not be reached")

        monkeypatch.setattr(_gateway_api, "upload_knowledge", _upload)
        resp = await h._handle_to_knowledge(_mk("POST", "k", app=_app(), match={"id": cid}))
        assert resp.status == 503
        assert "could not be reached" in _body(resp)["error"]
        assert storage.knowledge_source_id(cid) is None


# --- assorted helpers -----------------------------------------------------


class TestAssortedHelpers:
    @pytest.mark.asyncio
    async def test_launch_loop_of_an_unknown_campaign_stops_after_the_row_lookup(
        self, _isolate: Path, worker: SimpleNamespace
    ):
        _campaign()  # create the schema
        await h._launch_loop(_mk("PATCH", "x", app=_app(state=worker.state)), "deadbeef")
        assert worker.slots.opened == []
        assert worker.slots.arms == []
        assert worker.service.list_all() == []
        assert not (h._campaign_dir("deadbeef") / "brief.md").exists()

    @pytest.mark.asyncio
    async def test_launch_loop_arms_the_worker_under_the_apps_own_key(
        self, _isolate: Path, worker: SimpleNamespace
    ):
        cid = _campaign(name="Rate limiting study")
        await h._launch_loop(_mk("PATCH", "x", app=_app(state=worker.state)), cid)
        key = f"auto-research-{cid}"
        slot = worker.state.get_slot(key)
        assert slot is not None
        assert worker.slots.opened == [
            {"key": key, "model": "", "agent": "kirocrew-research", "hidden": False}
        ]
        assert slot.title == "Rate limiting study"
        assert slot._titled is True
        assert worker.state.title_pushes == [(key, "Rate limiting study")]
        assert [name for name, _ttl in worker.grants.holds_made] == [f"campaign-{cid}"]
        assert [arm["slot_key"] for arm in worker.slots.arms] == [key]
        assert worker.view.get_by_slot(key) is not None
        assert storage.worker_slot_key(cid) == key

    @pytest.mark.asyncio
    async def test_stop_loop_without_a_service_or_loop_is_a_no_op(
        self, _isolate: Path, monkeypatch: pytest.MonkeyPatch
    ):
        await h._stop_loop("a1b2c3d4", remove=True)  # no AutoNudge at all
        slots, _grants, service = bound_seams()
        state = FakeState()
        other_slot = worker_slot(state, "0badc0de")
        other = await service.add(slot_key=other_slot.key, message="other", idle_secs=60)
        view = slots.nudges(state)
        monkeypatch.setattr(h, "_autonudge_instance", lambda *_: view)
        await h._stop_loop("a1b2c3d4", remove=True)
        # The campaign has no loop, so another campaign's loop is left running.
        assert service.list_all() == [other]
        assert other.active is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("remove", [True, False], ids=["remove", "pause"])
    async def test_stop_loop_removes_or_pauses(self, remove: bool, worker: SimpleNamespace):
        slot = worker_slot(worker.state, "a1b2c3d4")
        loop = await worker.service.add(slot_key=slot.key, message="run", idle_secs=60)
        await h._stop_loop("a1b2c3d4", remove=remove, stop_reason="campaign_stopped")
        if remove:
            assert worker.service.get_by_slot(slot.key) is None
            assert worker.service.removed == [(loop.id, "campaign_stopped")]
        else:
            assert worker.service.get_by_slot(slot.key) is loop
            assert loop.active is False
            # A plain pause, which the gateway records as ``manual`` and lets the
            # app revive.
            assert loop.stopped_reason == "manual"
            assert worker.view.updates == [(loop.id, False, None)]

    @pytest.mark.asyncio
    async def test_a_pause_without_loop_control_removes_the_loop(
        self, _isolate: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A gateway whose view has no ``update`` cannot pause: the loop is removed
        rather than left nudging, and the next Resume arms a new one."""
        slots, _grants, service = bound_seams()
        slots.loop_control = False
        state = FakeState()
        slot = worker_slot(state, "a1b2c3d4")
        loop = await service.add(slot_key=slot.key, message="run", idle_secs=60)
        view = slots.nudges(state)
        assert not hasattr(view, "update")
        monkeypatch.setattr(h, "_autonudge_instance", lambda *_: view)
        await h._stop_loop("a1b2c3d4", remove=False)
        assert service.get_by_slot(slot.key) is None
        assert service.removed == [(loop.id, "")]

    @pytest.mark.asyncio
    async def test_stop_loop_finds_a_campaigns_legacy_worker(self, worker: SimpleNamespace):
        """A campaign whose worker the built-in opened keeps ``research-<cid>``,
        recorded on its row; the stop reaches that loop."""
        cid = _campaign()
        slot = worker_slot(worker.state, cid, legacy=True)
        storage.record_worker_slot_key(cid, slot.key)
        loop = await worker.service.add(slot_key=slot.key, message="run", idle_secs=60)
        await h._stop_loop(cid, remove=True, stop_reason="campaign_deleted")
        assert worker.service.removed == [(loop.id, "campaign_deleted")]

    def test_audit_without_the_sel_module_is_a_no_op(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        monkeypatch.setattr(h, "sel", None)
        with caplog.at_level("WARNING", logger=LOGGER_NAME):
            h._audit("campaign_created", "a1b2c3d4")  # must not raise
        messages = [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME]
        assert messages == [
            "SEL module unavailable — audit event for campaign_created/a1b2c3d4 not recorded"
        ]

    def test_redaction_fails_closed_without_the_security_module(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(h, "_HAS_SECURITY", False)
        out = h._redact_finding(
            {"s": "secret", "l": ["a", {"n": "b"}], "d": {"k": "c"}, "i": 3, "none": None}
        )
        assert out == {
            "s": "[REDACTED]",
            "l": ["[REDACTED]", {"n": "[REDACTED]"}],
            "d": {"k": "[REDACTED]"},
            "i": 3,
            "none": None,
        }

    def test_update_status_rejects_an_invalid_id(self):
        assert h.update_campaign_status("../etc", h.CampaignStatus.RUNNING) == {
            "error": "invalid campaign_id"
        }

    def test_pending_question_reads_and_tolerates_junk(self, _isolate: Path):
        cid = _campaign()
        assert h._pending_question(cid) is None
        qp = h._campaign_dir(cid) / "questions.json"
        qp.write_text('{"question": "Which DB?"}')
        assert h._pending_question(cid) == "Which DB?"
        qp.write_text("{not json")
        assert h._pending_question(cid) is None

    def test_unattended_mode_discards_a_stray_question(self, _isolate: Path):
        cid = _campaign()
        qp = h._campaign_dir(cid) / "questions.json"
        qp.write_text('{"question": "Which DB?"}')
        assert h._should_pause_for_question(cid, True) is False
        assert not qp.exists()

    def test_attended_mode_pauses_on_a_question(self, _isolate: Path):
        cid = _campaign()
        (h._campaign_dir(cid) / "questions.json").write_text('{"question": "Which DB?"}')
        assert h._should_pause_for_question(cid, False) is True

    def test_no_question_never_pauses(self, _isolate: Path):
        assert h._should_pause_for_question(_campaign(), False) is False

    def test_get_findings_skips_unreadable_files(self, _isolate: Path):
        cid = _campaign()
        _write_finding(cid, 1, summary="good")
        (h._campaign_dir(cid) / "findings" / "cycle_002.json").write_text("{broken")
        findings = h.get_findings(cid)
        assert [f["summary"] for f in findings] == ["good"]

    def test_get_findings_of_a_campaign_without_a_dir_is_empty(self, _isolate: Path):
        assert h.get_findings("a1b2c3d4") == []

    def test_delete_of_an_invalid_id_reports_an_error(self):
        assert h.delete_campaign("../etc") == {"error": "invalid campaign_id"}

    def test_fork_name_does_not_double_prefix(self):
        once = h._fork_name("Rate limiting")
        assert once == h._fork_name(once)

    def test_reserve_zone_math(self):
        assert h._reserve_cycles(30, 0.15) == 5
        assert h._reserve_cycles(0, 0.15) == 0
        assert h._in_reserve_zone(24, 30, 0.15) is False
        assert h._in_reserve_zone(25, 30, 0.15) is True
        assert h._in_reserve_zone(99, 0, 0.15) is False

    def test_cycle_files_of_a_missing_dir_is_empty(self, tmp_path: Path):
        assert h._cycle_finding_files(tmp_path / "nowhere") == []

    def test_stagnation_of_an_invalid_id_is_false(self):
        assert h.check_stagnation("../etc") is False

    def test_worker_done_of_an_invalid_id_is_absent(self):
        assert h._read_worker_done("../etc") is None

    def test_worker_done_rejects_a_non_regular_marker(self, _isolate: Path):
        cid = _campaign()
        (h._campaign_dir(cid) / h._WORKER_DONE_FILENAME).mkdir()
        assert h._read_worker_done(cid) is None

    def test_clear_marker_of_an_invalid_id_is_a_no_op(self, _isolate: Path):
        # "../etc" from the research dir names this sibling; nothing there is touched.
        outside = _isolate / "etc" / h._WORKER_DONE_FILENAME
        outside.parent.mkdir()
        outside.write_text('{"reason": "keep"}')
        h._clear_worker_done_marker("../etc")  # must not raise
        assert outside.read_text() == '{"reason": "keep"}'

    def test_tree_node_redaction_passes_primitives_and_recurses_lists(self):
        assert h._redact_tree_node(7) == 7
        assert h._redact_tree_node(None) is None
        assert h._redact_tree_node(["plain", ["nested"]]) == ["plain", ["nested"]]


class TestActionDispatch:
    """``_handle_action``'s worker dispatch: agent loop vs Dynamic Workflow run."""

    @pytest.fixture
    def dispatch(self, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
        calls = SimpleNamespace(
            launch_workflow=AsyncMock(),
            stop_workflow=AsyncMock(),
            launch_loop=AsyncMock(),
            stop_loop=AsyncMock(),
        )
        monkeypatch.setattr(h, "_launch_workflow", calls.launch_workflow)
        monkeypatch.setattr(h, "_stop_workflow", calls.stop_workflow)
        monkeypatch.setattr(h, "_launch_loop", calls.launch_loop)
        monkeypatch.setattr(h, "_stop_loop", calls.stop_loop)
        return calls

    async def _act(self, cid: str, action: str) -> web.StreamResponse:
        return await h._handle_action(
            _mk("PATCH", f"campaigns/{cid}", app=_app(), match={"id": cid}, body={"action": action})
        )

    @pytest.mark.asyncio
    async def test_malformed_body_is_a_400(self, _isolate: Path):
        cid = _campaign()
        resp = await h._handle_action(
            _mk("PATCH", f"campaigns/{cid}", app=_app(), match={"id": cid}, body=None)
        )
        assert resp.status == 400

    @pytest.mark.asyncio
    async def test_unknown_action_is_a_400(self, _isolate: Path):
        resp = await self._act(_campaign(), "teleport")
        assert resp.status == 400
        assert "Unknown action" in _body(resp)["error"]

    @pytest.mark.asyncio
    async def test_action_on_a_missing_campaign_is_a_404(self, _isolate: Path):
        _campaign()
        resp = await self._act("deadbeef", "start")
        assert resp.status == 404

    @pytest.mark.asyncio
    async def test_start_on_a_running_campaign_is_a_409(self, _isolate: Path, dispatch):
        cid = _campaign()
        _running(cid)
        resp = await self._act(cid, "start")
        assert resp.status == 409
        dispatch.launch_loop.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_status_write_is_reported_as_a_404(
        self, _isolate: Path, dispatch, monkeypatch: pytest.MonkeyPatch
    ):
        cid = _campaign()
        monkeypatch.setattr(h, "update_campaign_status", lambda *a, **k: {"error": "vanished"})
        resp = await self._act(cid, "start")
        assert resp.status == 404
        dispatch.launch_loop.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["start", "resume"], ids=["start", "resume"])
    async def test_workflow_mode_start_launches_a_run(self, _isolate: Path, dispatch, action):
        cid = _campaign(execution_mode="workflow")
        if action == "resume":
            _running(cid)
            h.update_campaign_status(cid, h.CampaignStatus.PAUSED)
        resp = await self._act(cid, action)
        assert resp.status == 200
        dispatch.launch_workflow.assert_awaited_once()
        dispatch.launch_loop.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_agent_mode_start_arms_the_loop(self, _isolate: Path, dispatch):
        cid = _campaign()
        resp = await self._act(cid, "start")
        assert resp.status == 200
        assert _status(cid) == "running"
        dispatch.launch_loop.assert_awaited_once()
        dispatch.launch_workflow.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["agent", "workflow"])
    async def test_pause_stops_the_right_worker(self, _isolate: Path, dispatch, mode):
        cid = _campaign(execution_mode=mode)
        _running(cid)
        resp = await self._act(cid, "pause")
        assert resp.status == 200
        if mode == "workflow":
            dispatch.stop_workflow.assert_awaited_once()
            dispatch.stop_loop.assert_not_awaited()
        else:
            dispatch.stop_loop.assert_awaited_once_with(cid, remove=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["agent", "workflow"])
    async def test_stop_tears_the_right_worker_down(self, _isolate: Path, dispatch, mode):
        cid = _campaign(execution_mode=mode)
        _running(cid)
        resp = await self._act(cid, "stop")
        assert resp.status == 200
        if mode == "workflow":
            dispatch.stop_workflow.assert_awaited_once()
        else:
            dispatch.stop_loop.assert_awaited_once_with(
                cid, remove=True, stop_reason="campaign_stopped"
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["agent", "workflow"])
    async def test_delete_tears_the_right_worker_down(self, _isolate: Path, dispatch, mode):
        cid = _campaign(execution_mode=mode)
        _running(cid)
        resp = await h._handle_delete(
            _mk("DELETE", f"campaigns/{cid}", app=_app(), match={"id": cid})
        )
        assert resp.status == 200
        if mode == "workflow":
            dispatch.stop_workflow.assert_awaited_once()
        else:
            dispatch.stop_loop.assert_awaited_once_with(
                cid, remove=True, stop_reason="campaign_deleted"
            )

    @pytest.mark.asyncio
    async def test_delete_of_a_missing_campaign_is_a_404(self, _isolate: Path, dispatch):
        _campaign()
        resp = await h._handle_delete(
            _mk("DELETE", "campaigns/deadbeef", app=_app(), match={"id": "deadbeef"})
        )
        assert resp.status == 404


class TestMalformedBodies:
    @pytest.mark.asyncio
    async def test_create_rejects_an_undecodable_body(self, _isolate: Path):
        resp = await h._handle_create(_mk("POST", "campaigns", app=_app(), body=None))
        assert resp.status == 400

    @pytest.mark.asyncio
    async def test_nudge_rejects_an_undecodable_body(self, _isolate: Path):
        cid = _campaign()
        resp = await h._handle_nudge(_mk("POST", "n", app=_app(), match={"id": cid}, body=None))
        assert resp.status == 400

    @pytest.mark.asyncio
    async def test_add_question_rejects_an_undecodable_body(self, _isolate: Path):
        cid = _campaign()
        resp = await h._handle_add_question(
            _mk("POST", "q", app=_app(), match={"id": cid}, body=None)
        )
        assert resp.status == 400

    @pytest.mark.asyncio
    async def test_nudge_clears_a_pending_question_and_resumes(self, _isolate: Path):
        cid = _campaign()
        _running(cid)
        h.update_campaign_status(cid, h.CampaignStatus.NEEDS_INPUT)
        (h._campaign_dir(cid) / "questions.json").write_text('{"question": "Which DB?"}')
        resp = await h._handle_nudge(
            _mk("POST", "n", app=_app(), match={"id": cid}, body={"text": "Use SQLite"})
        )
        assert _body(resp) == {"ok": True}
        assert not (h._campaign_dir(cid) / "questions.json").exists()
        assert _status(cid) == h.CampaignStatus.RUNNING

    @pytest.mark.asyncio
    async def test_to_artifact_of_an_orphaned_findings_dir_is_a_404(
        self, _isolate: Path, gateway
    ):
        _campaign()  # create the schema
        (h._campaign_dir("deadbeef") / "FINDINGS.md").write_text("orphan")
        resp = await h._handle_to_artifact(_mk("POST", "a", app=_app(), match={"id": "deadbeef"}))
        assert resp.status == 404
        assert gateway.requests == []


class TestEmergentExploration:
    def test_ingest_of_an_invalid_id_is_empty(self):
        assert h._ingest_emergent_questions("../etc") == []

    def test_ingest_consumes_a_malformed_file(self, _isolate: Path):
        cid = _campaign()
        emergent = h._campaign_dir(cid) / h._EMERGENT_FILENAME
        emergent.write_text("{not json")
        assert h._ingest_emergent_questions(cid) == []
        assert not emergent.exists()  # consumed regardless of validity

    def test_ingest_consumes_a_non_list_payload(self, _isolate: Path):
        cid = _campaign()
        emergent = h._campaign_dir(cid) / h._EMERGENT_FILENAME
        emergent.write_text(json.dumps({"text": "not a list"}))
        assert h._ingest_emergent_questions(cid) == []
        assert not emergent.exists()

    def test_ingest_accepts_bare_string_items(self, _isolate: Path):
        cid = _campaign()
        (h._campaign_dir(cid) / h._EMERGENT_FILENAME).write_text(
            json.dumps(["What is the retry budget?"])
        )
        admitted = h._ingest_emergent_questions(cid)
        assert [a["text"] for a in admitted] == ["What is the retry budget?"]

    def test_ingest_discards_the_file_in_workflow_mode(self, _isolate: Path):
        cid = _campaign(execution_mode="workflow")
        emergent = h._campaign_dir(cid) / h._EMERGENT_FILENAME
        emergent.write_text(json.dumps(["ignored"]))
        assert h._ingest_emergent_questions(cid) == []
        assert not emergent.exists()

    def test_activate_of_an_invalid_id_is_empty(self):
        assert h._activate_emergent("../etc") == []

    def test_activate_is_skipped_in_workflow_mode(self, _isolate: Path):
        cid = _campaign(execution_mode="workflow")
        self._seed_pending(cid, ["queued question"])
        assert h._activate_emergent(cid) == []

    def test_activate_with_a_zero_budget_activates_nothing(self, _isolate: Path):
        cid = _campaign(max_subquestions_per_round=0)
        self._seed_pending(cid, ["queued question"])
        assert h._activate_emergent(cid) == []

    @staticmethod
    def _seed_pending(cid: str, texts: list[str]) -> None:
        from backend import subquestion_queue as sq

        d = h._campaign_dir(cid)
        queue = sq.load_queue(d)
        sq.enqueue(queue, [{"text": t, "priority": 0.9} for t in texts], depth=1, max_admit=5)
        sq.save_queue(d, queue)
        assert sq.pending_count(queue) == len(texts)

    def test_finalize_mode_is_signaled_only_once(self, _isolate: Path):
        cid = _campaign()
        assert h._enter_finalize(cid) is True
        assert h._enter_finalize(cid) is False  # flag already on disk
        assert "FINALIZE MODE" in (h._campaign_dir(cid) / "guidance.txt").read_text()

    def test_finalize_of_an_invalid_id_is_false(self):
        assert h._enter_finalize("../etc") is False

    def test_advance_never_raises(
        self, _isolate: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        cid = _campaign()
        monkeypatch.setattr(h, "_should_finalize", MagicMock(side_effect=RuntimeError("db gone")))
        with caplog.at_level("ERROR", logger=LOGGER_NAME):
            h._advance_exploration(cid)  # swallowed — the watchdog must survive
        failures = [r for r in caplog.records if r.name == LOGGER_NAME]
        assert [r.getMessage() for r in failures] == [
            f"auto_research: emergent exploration failed for {cid}"
        ]
        assert str(failures[0].exc_info[1]) == "db gone"
