"""Job results shaped for MCP: per-response detail is dropped unless asked for and
the datapoint list is capped, as a large job's raw results overwhelm an agent."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rapidata.rapidata_client.results.rapidata_results import RapidataResults

_DETAIL_KEY = "detailedResults"


def summarize_results(
    results: RapidataResults,
    include_details: bool = False,
    max_datapoints: int = 50,
) -> dict[str, Any]:
    """Return a JSON-serialisable summary of a job's results.

    Args:
        results: The raw results from the SDK.
        include_details: Keep per-annotator ``detailedResults``. Off by default.
        max_datapoints: Cap on how many per-datapoint entries are returned.
    """
    items = results.get("results", []) or []
    total = len(items)
    shown = items[:max_datapoints]

    out_items = shown if include_details else [_drop_details(item) for item in shown]

    return {
        "info": results.get("info", {}),
        "summary": results.get("summary", {}),
        "datapoint_count": total,
        "returned_datapoints": len(out_items),
        "truncated": total > len(out_items),
        "results": out_items,
    }


def _drop_details(item: dict[str, Any]) -> dict[str, Any]:
    """The entry without its per-response detail, also inside a ranking's matchups."""
    kept = {k: v for k, v in item.items() if k != _DETAIL_KEY}
    if isinstance(kept.get("results"), list):
        kept["results"] = [
            _drop_details(m) if isinstance(m, dict) else m for m in kept["results"]
        ]
    return kept
