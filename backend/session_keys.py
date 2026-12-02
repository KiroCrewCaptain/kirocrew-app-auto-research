"""Canonical Research Lab campaign and worker-session identifiers.

A campaign's worker is a chat slot this app owns. ``ctx.chat_slots`` keys are
``<app>-<id>``, so a new campaign's worker is ``auto-research-<cid>``. A campaign
whose worker an earlier copy opened keeps it under the built-in's spelling,
``research-<cid>``: Kiro Crew's pin row for this app names ``research-`` as a
legacy prefix, under which the seam reaches a slot the app already holds but
never creates one. Which spelling a campaign uses is recorded on its row
(``storage.worker_slot_key``); both are this app's worker keys.
"""

from __future__ import annotations

import re

AUTO_RESEARCH_APP = "auto-research"
#: The built-in's worker-slot prefix, kept for campaigns whose worker it opened.
RESEARCH_SLOT_PREFIX = "research-"
#: The worker-slot prefix of a campaign started by this copy: the ``ctx.chat_slots`` grammar.
WORKER_SLOT_PREFIX = f"{AUTO_RESEARCH_APP}-"
_CAMPAIGN_ID_RE = re.compile(r"[a-f0-9]{8}")


def is_campaign_id(value: str) -> bool:
    """Return whether *value* is a canonical Research Lab campaign id."""
    return _CAMPAIGN_ID_RE.fullmatch(value) is not None


def research_slot_key(campaign_id: str, *, legacy: bool = False) -> str:
    """The worker-slot key for a validated campaign id.

    ``auto-research-<cid>``, or the built-in's ``research-<cid>`` with *legacy*.
    """
    if not is_campaign_id(campaign_id):
        raise ValueError("invalid Research Lab campaign id")
    return f"{RESEARCH_SLOT_PREFIX if legacy else WORKER_SLOT_PREFIX}{campaign_id}"


def legacy_research_slot_key(campaign_id: str) -> str:
    """The built-in's ``research-<cid>`` key."""
    return research_slot_key(campaign_id, legacy=True)


def workflow_run_name(campaign_id: str) -> str:
    """The name a workflow-mode campaign's Dynamic Workflow run carries: ``research-<cid>``."""
    return legacy_research_slot_key(campaign_id)


def campaign_id_of_slot(value: str) -> str | None:
    """The campaign id a worker-slot key names, under either spelling, or ``None``."""
    for prefix in (WORKER_SLOT_PREFIX, RESEARCH_SLOT_PREFIX):
        if value.startswith(prefix) and is_campaign_id(value[len(prefix) :]):
            return value[len(prefix) :]
    return None


def is_legacy_slot_key(value: str) -> bool:
    """Whether *value* is a worker key under the built-in's ``research-`` spelling."""
    return value.startswith(RESEARCH_SLOT_PREFIX) and is_campaign_id(
        value[len(RESEARCH_SLOT_PREFIX) :]
    )


def is_research_slot_key(value: str) -> bool:
    """Return whether *value* names a canonical Research Lab worker slot, either spelling."""
    return campaign_id_of_slot(value) is not None


def is_owned_research_slot(value: str, app_name: str) -> bool:
    """Return whether app provenance owns a canonical Research Lab slot."""
    return app_name == AUTO_RESEARCH_APP and is_research_slot_key(value)
