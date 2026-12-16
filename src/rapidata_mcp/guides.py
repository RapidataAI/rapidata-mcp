"""Rapidata's guides for MCP agents, as the rapidata SDK builds them from the source
its own guides share; each ends with the code that tools gated on the guide take."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from importlib import resources
from typing import Literal, get_args

import httpx
from rapidata._skill_capabilities import has_capability_blocks, render_capability_blocks

from rapidata_mcp.auth import ClientProvider
from rapidata_mcp.telemetry import traced_http_client

logger = logging.getLogger(__name__)

# The SDK builds an MCP guide for every topic; one is served once this server has a
# tool it describes (settings, audiences and benchmarks follow).
GuideTopic = Literal[
    "classification",
    "comparison",
    "ranking",
    "annotation",
    "filters",
    "reference",
    "errors",
    "billing",
    "capabilities",
]
GUIDE_TOPICS: tuple[str, ...] = get_args(GuideTopic)


class Guides:
    """The served guides and their codes; the capabilities guide is shown for the
    caller's organization."""

    def __init__(self, api_url: str, http: httpx.Client | None = None) -> None:
        self._api_url = api_url.rstrip("/")
        self._http = http or traced_http_client(timeout=5.0)
        folder = resources.files("rapidata") / "_skill_mcp"
        self._texts = {
            topic: (folder / f"{topic}.md").read_text("utf-8") for topic in GUIDE_TOPICS
        }

    def read(self, topic: str, caller: ClientProvider) -> str:
        text = self._texts[topic]
        if has_capability_blocks(text):
            granted = self._fetch_granted_capabilities(caller.get_api_token())
            text = render_capability_blocks(text, granted, logged_in=True)
        return (
            f"{text.strip()}\n\nGuide code: {self._derive_code(topic)}. A tool that "
            "asks for guide_code takes it."
        )

    def require_code(self, topic: str, guide_code: str | None) -> None:
        """Refuse a gated call that does not carry the code at the end of the guide."""
        if (guide_code or "").strip().lower() != self._derive_code(topic):
            raise ValueError(
                f"call get_guide('{topic}') first, then pass the guide code at its end "
                "as guide_code"
            )

    def _derive_code(self, topic: str) -> str:
        return hashlib.sha256(self._texts[topic].encode("utf-8")).hexdigest()[:8]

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
