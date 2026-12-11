"""The rapidata SDK's bundled guides, which get_guide serves: a tool description is
the only text every client shows its model. Each ends with the code gated tools take."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from typing import Literal, get_args

import httpx
from rapidata.__main__ import bundled_skill
from rapidata._skill_capabilities import has_capability_blocks, render_capability_blocks

from rapidata_mcp.auth import ClientProvider
from rapidata_mcp.telemetry import traced_http_client

logger = logging.getLogger(__name__)

# The SDK's guide names, minus what the MCP has no tools for (flows and signals
# stay SDK only) and "examples", an alias older SDKs printed.
GuideTopic = Literal[
    "main",
    "classification",
    "comparison",
    "ranking",
    "annotation",
    "audiences",
    "filters",
    "settings",
    "reference",
    "errors",
    "billing",
    "capabilities",
    "benchmarks",
    "benchmark-participants",
    "benchmark-results",
]
GUIDE_TOPICS: tuple[str, ...] = get_args(GuideTopic)

_PREFACE = (
    "This guide is written for the Rapidata Python SDK. Its rules, limits, filters "
    "and settings hold for the Rapidata MCP tools too, but its code does not run "
    "here: do each step with the tool for it. Where it says `python -m rapidata "
    "skill <name>`, call get_guide with that name as topic."
)


class Guides:
    """The bundled guides and their codes; the capabilities guide is shown for the
    caller's organization."""

    def __init__(self, api_url: str, http: httpx.Client | None = None) -> None:
        self._api_url = api_url.rstrip("/")
        self._http = http or traced_http_client(timeout=5.0)
        self._texts = {topic: bundled_skill(topic) for topic in GUIDE_TOPICS}

    def _derive_code(self, topic: str) -> str:
        return hashlib.sha256(self._texts[topic].encode("utf-8")).hexdigest()[:8]

    def read(self, topic: str, caller: ClientProvider) -> str:
        text = self._texts[topic]
        if has_capability_blocks(text):
            granted = self._fetch_granted_capabilities(caller.get_api_token())
            text = render_capability_blocks(text, granted, logged_in=True)
        return (
            f"{_PREFACE}\n\n{text.strip()}\n\n"
            f"Guide code: {self._derive_code(topic)}. A tool that asks for guide_code "
            "takes it."
        )

    def _fetch_granted_capabilities(self, api_token: str) -> frozenset[str] | None:
        organization = _read_token_organization(api_token)
        if organization is None:
            return None
        url = f"{self._api_url}/organizations/{organization}/capabilities"
        try:
            resp = self._http.get(url, headers={"Authorization": f"Bearer {api_token}"})
            resp.raise_for_status()
            return frozenset(resp.json()["capabilities"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            logger.warning("Could not read the caller's capabilities", exc_info=True)
            return None


def _read_token_organization(api_token: str) -> str | None:
    """The token's ``org`` claim, unverified: it only picks which list to read, and
    the API checks the caller may read it."""
    try:
        payload = api_token.split(".")[1]
        padded = payload + "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (IndexError, ValueError):
        return None
    organization = claims.get("org") if isinstance(claims, dict) else None
    return organization if isinstance(organization, str) else None
