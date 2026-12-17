import asyncio
import json
from importlib import resources
from typing import Any

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from rapidata_mcp import tools
from rapidata_mcp.tools import register_tools

# Every client loads every definition into every chat. 60 KB is the budget for the
# 39 tools the RFC plans: trim what a guide already explains before raising either.
TOOL_LIMIT = 5_000
LIST_LIMIT = 60_000


def _definitions() -> dict[str, dict[str, Any]]:
    mcp = FastMCP("test")
    register_tools(mcp, lambda: None, http=httpx.Client())  # type: ignore[arg-type]
    return {
        tool.name: tool.model_dump(by_alias=True, exclude_none=True, mode="json")
        for tool in asyncio.run(mcp.list_tools())
    }


def _size(definition: dict[str, Any]) -> int:
    return len(json.dumps(definition, separators=(",", ":")))


def test_every_tool_definition_stays_small():
    sizes = {name: _size(definition) for name, definition in _definitions().items()}

    assert {name: size for name, size in sizes.items() if size > TOOL_LIMIT} == {}
    assert sum(sizes.values()) <= LIST_LIMIT


def test_no_schema_carries_a_title():
    for name, definition in _definitions().items():
        for key in ("inputSchema", "outputSchema"):
            schema = definition.get(key) or {}
            assert tools._strip_titles(schema) == schema, f"{name} {key}"


@pytest.mark.parametrize(
    ("tool", "topic"),
    [
        ("create_classification_job_definition", "classification"),
        ("create_comparison_job_definition", "comparison"),
        ("create_ranking_job_definition", "ranking"),
        ("create_free_text_job_definition", "annotation"),
    ],
)
def test_the_guide_explains_every_setting_the_tool_takes(tool, topic):
    schema = _definitions()[tool]["inputSchema"]
    reference = schema["properties"]["settings"]["anyOf"][0]["$ref"]
    fields = schema["$defs"][reference.rsplit("/", 1)[-1]]["properties"]
    guide = (resources.files("rapidata") / "_skill_mcp" / f"{topic}.md").read_text(
        "utf-8"
    )

    assert {name for name, field in fields.items() if "description" in field} == set()
    assert {name for name in fields if f"`settings.{name}`" not in guide} == set()
