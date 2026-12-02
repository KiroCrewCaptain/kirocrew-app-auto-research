"""Dynamic Workflow template for Research Lab v2 'workflow' execution mode.

``RESEARCH_WORKFLOW_SOURCE`` is a sandboxed dynamic-workflow script, shipped as
``workflows/research.py`` and started by id through ``ctx.workflows``. It encodes
the research methodology as a deterministic recursive scaffold — plan → explore
(investigate top-K → discover follow-ups → synthesis-check) → finalize — with the
LLM only at the leaf ``ctx.agent()`` calls. Reserve-and-finalize: the final
``ceil(max_rounds * reserve_fraction)`` rounds are reserved so the run always
synthesizes a report instead of exploring to the cap.

This module itself is ordinary (non-sandboxed) Python — only the script is
executed inside the workflow sandbox, so it obeys the engine's constraints: no
imports, no eval/open/getattr/dunder, ``META`` pure-literal + ``async def
workflow(ctx)``, and only the safe builtins + the ``ctx`` surface. The gateway
validates it with its own workflow validator before a run starts, and the tests
run the same validator over the shipped file.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

#: The workflow this app ships and declares in ``permissions.workflows``: the
#: script ``workflows/research.py`` beside ``app.json``, which the gateway reads
#: from the app's own tree and runs through ``ctx.workflows`` (App Kit level 35).
RESEARCH_WORKFLOW_ID = "research"

#: The script's text, read from the same file the gateway runs, so the tests that
#: check the methodology check the shipped script.
RESEARCH_WORKFLOW_SOURCE = (
    Path(__file__).resolve().parent.parent / "workflows" / f"{RESEARCH_WORKFLOW_ID}.py"
).read_text(encoding="utf-8")


def build_workflow_args(campaign: dict) -> dict[str, Any]:
    """Map a campaign record (from ``get_campaign``) to the workflow's ``args``.

    ``sub_questions`` / ``sources`` are JSON-encoded in the DB row; decode them.
    ``max_cycles`` is reused as ``max_rounds``.
    """

    def _decode(raw: Any) -> list:
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str):
            try:
                val = json.loads(raw)
                return val if isinstance(val, list) else []
            except (json.JSONDecodeError, TypeError):
                return []
        return []

    return {
        "question": campaign.get("question", ""),
        "sub_questions": _decode(campaign.get("sub_questions")),
        "sources": _decode(campaign.get("sources")),
        "max_rounds": int(campaign.get("max_cycles", 10) or 10),
        "max_subquestions_per_round": int(campaign.get("max_subquestions_per_round", 3) or 3),
        "parallel_workers": int(campaign.get("parallel_workers", 3) or 3),
        "reserve_fraction": float(campaign.get("reserve_fraction", 0.15) or 0.15),
        "success_criteria": campaign.get("success_criteria") or "",
    }
