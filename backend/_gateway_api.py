"""The two gateway routes Research Lab calls with its app token.

The manifest declares two exact host entries, and nothing else outside the app's
own namespace:

* ``=/api/knowledge/ingest``, the Knowledge Library upload: a multipart field
  ``file``, filed as ``upload://<filename>`` (a repeated filename reuses its
  source row), checked for type, content and size by the route, and answered
  ``429`` (``import_budget_exceeded``) while the import budget is spent;
* ``=/api/artifacts``, the artifact create (``POST``, whose ``source_path`` dedup
  saves a new version of the artifact made from that file) and list (``GET``,
  whose ``?source_path=`` filter finds it again).

A call authenticates with ``await ctx.app_token()`` (App Kit level 5), sent as the
gateway's session cookie ``mc_token_<port>``, against ``ctx.gateway_origin()``.
The gateway confines that token to ``permissions.api``. No origin or no token (an
app the owner disabled) refuses the call with a reason; nothing here guesses a
port or reads a secret.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from . import _host

logger = logging.getLogger("kirocrew.app.auto-research")

KNOWLEDGE_INGEST_PATH = "/api/knowledge/ingest"
ARTIFACTS_PATH = "/api/artifacts"

#: Seconds one call may take: the upload streams a whole report.
_CALL_TIMEOUT_SECS = 60.0


class GatewayUnavailable(RuntimeError):
    """The app cannot call the gateway: no origin, no token, or no connection."""


@dataclass(frozen=True)
class Answer:
    """One gateway answer: the status and the decoded JSON body (``{}`` when none)."""

    status: int
    body: dict[str, Any] = field(default_factory=dict)

    @property
    def error(self) -> str:
        message = self.body.get("error")
        return message if isinstance(message, str) else ""


async def _target() -> tuple[str, dict[str, str]]:
    """The gateway's origin and the cookie header carrying a fresh app token."""
    ctx = _host.bound()
    origin_fn = getattr(ctx, "gateway_origin", None)
    token_fn = getattr(ctx, "app_token", None)
    if not callable(origin_fn) or not callable(token_fn):
        raise GatewayUnavailable("this Kiro Crew gives the app no token or origin to call it")
    origin = origin_fn()
    if not isinstance(origin, str) or not origin:
        raise GatewayUnavailable("this Kiro Crew gives the app no loopback origin to call it")
    try:
        port = urlsplit(origin).port
    except ValueError:
        port = None
    if port is None:
        raise GatewayUnavailable("the gateway origin names no port")
    token = await token_fn()
    if not isinstance(token, str) or not token:
        raise GatewayUnavailable("the gateway issued the app no token (is the app enabled?)")
    return origin.rstrip("/"), {"Cookie": f"mc_token_{port}={token}"}


async def _decoded(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    try:
        body = await resp.json(content_type=None)
    except (ValueError, aiohttp.ContentTypeError):
        return {}
    return body if isinstance(body, dict) else {}


async def _call(method: str, path: str, **kwargs: Any) -> Answer:
    origin, headers = await _target()
    timeout = aiohttp.ClientTimeout(total=_CALL_TIMEOUT_SECS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(
                method, f"{origin}{path}", headers=headers, **kwargs
            ) as resp:
                return Answer(resp.status, await _decoded(resp))
    except (aiohttp.ClientError, TimeoutError) as exc:
        reason = f"the gateway could not be reached ({type(exc).__name__})"
        raise GatewayUnavailable(reason) from exc


async def upload_knowledge(filename: str, content: str) -> Answer:
    """``POST /api/knowledge/ingest`` with *content* as the multipart field ``file``."""
    form = aiohttp.FormData()
    form.add_field(
        "file", content.encode("utf-8"), filename=filename, content_type="text/markdown"
    )
    return await _call("POST", KNOWLEDGE_INGEST_PATH, data=form)


async def create_artifact(body: dict[str, Any]) -> Answer:
    """``POST /api/artifacts`` with *body* as JSON: ``201`` new, ``200`` a new version."""
    return await _call("POST", ARTIFACTS_PATH, json=body)


async def list_artifacts(**query: str) -> Answer:
    """``GET /api/artifacts`` with *query* (``source_path=`` finds the report's artifact)."""
    return await _call("GET", ARTIFACTS_PATH, params=query)
