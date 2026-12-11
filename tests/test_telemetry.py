import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind, format_span_id, format_trace_id

from rapidata_mcp.telemetry import TracedTransport, trace_api_calls, trace_tool_calls

_EXPORTER = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(_EXPORTER))
trace.set_tracer_provider(_provider)


@pytest.fixture
def spans() -> list[ReadableSpan]:
    _EXPORTER.clear()
    return _EXPORTER.get_finished_spans  # type: ignore[return-value]


def _traceparent(span: ReadableSpan) -> str:
    context = span.get_span_context()
    assert context is not None
    trace_id = format_trace_id(context.trace_id)
    flags = f"{context.trace_flags:02x}"
    return f"00-{trace_id}-{format_span_id(context.span_id)}-{flags}"


def _server(sent: list[httpx.Request]) -> FastMCP:
    mcp = FastMCP("test")

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"id": "job_9"})

    http = httpx.Client(transport=TracedTransport(httpx.MockTransport(handler)))

    @mcp.tool()
    def get_job_status(job_id: str) -> dict[str, Any]:
        http.get(f"https://api.example.test/job/{job_id}?x=1")
        return {"job_id": job_id, "status": "Running"}

    @mcp.tool()
    def start_job(job_definition_id: str) -> dict[str, Any]:
        raise ValueError("unknown audience")

    trace_tool_calls(mcp)
    return mcp


def test_a_tool_call_is_one_span_and_its_api_call_a_linked_child(spans):
    sent: list[httpx.Request] = []
    mcp = _server(sent)
    user = AuthenticatedUser(
        AccessToken(
            token="t",
            client_id="claude",
            scopes=[],
            subject="customer-1",
            claims={"email": "ada@example.test"},
        )
    )
    reset = auth_context_var.set(user)
    try:
        asyncio.run(mcp.call_tool("get_job_status", {"job_id": "job_9"}))
    finally:
        auth_context_var.reset(reset)

    api, tool = spans()
    assert tool.name == "tools/call get_job_status"
    assert tool.kind == SpanKind.SERVER
    expected = {
        "gen_ai.tool.name": "get_job_status",
        "enduser.id": "customer-1",
        "user.email": "ada@example.test",
        "rapidata.mcp.outcome": "ok",
        "rapidata.job_id": "job_9",
    }
    assert expected.items() <= dict(tool.attributes or {}).items()
    assert api.name == "GET /job/job_9"
    assert api.kind == SpanKind.CLIENT
    assert api.parent is not None and api.parent.span_id == tool.context.span_id
    assert api.attributes is not None
    assert api.attributes["url.full"] == "https://api.example.test/job/job_9"
    assert api.attributes["http.response.status_code"] == 200
    assert sent[0].headers["traceparent"] == _traceparent(api)
    assert sent[0].headers["X-Client"].startswith("rapidata-mcp")


def test_a_failed_tool_call_records_the_error(spans):
    mcp = _server([])

    with pytest.raises(ToolError, match="unknown audience"):
        asyncio.run(mcp.call_tool("start_job", {"job_definition_id": "jd_1"}))

    (tool,) = spans()
    assert tool.attributes is not None
    assert tool.attributes["rapidata.mcp.outcome"] == "refused"
    assert tool.attributes["error.type"] == "ValueError"
    assert tool.attributes["rapidata.job_definition_id"] == "jd_1"


class ApiError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class TokenExchangeError(RuntimeError):
    pass


@pytest.mark.parametrize(
    ("raised", "outcome", "error_type"),
    [
        (ApiError(403), "refused", "ApiError"),
        (ApiError(404), "refused", "ApiError"),
        (ApiError(401), "error", "ApiError"),
        (ApiError(503), "error", "ApiError"),
        (TokenExchangeError("invalid_scope"), "error", "TokenExchangeError"),
        (KeyError("id"), "error", "KeyError"),
    ],
)
def test_a_failure_says_whether_the_callers_input_caused_it(
    spans, raised, outcome, error_type
):
    mcp = FastMCP("test")

    @mcp.tool()
    def get_job_status(job_id: str) -> dict[str, Any]:
        raise raised

    trace_tool_calls(mcp)
    with pytest.raises(ToolError):
        asyncio.run(mcp.call_tool("get_job_status", {"job_id": "job_1"}))

    (tool,) = spans()
    attributes = dict(tool.attributes or {})
    assert (attributes["rapidata.mcp.outcome"], attributes["error.type"]) == (
        outcome,
        error_type,
    )


@pytest.mark.parametrize(
    ("name", "arguments", "error_type"),
    [
        ("get_job_status", {"job_id": 5}, "ValidationError"),
        ("create_classification_task", {}, "ToolError"),
    ],
)
def test_a_call_the_tool_list_does_not_allow_is_refused(
    spans, name, arguments, error_type
):
    mcp = _server([])

    with pytest.raises(ToolError):
        asyncio.run(mcp.call_tool(name, arguments))

    (tool,) = spans()
    attributes = dict(tool.attributes or {})
    assert attributes["rapidata.mcp.outcome"] == "refused"
    assert attributes["error.type"] == error_type


def test_sdk_api_calls_carry_the_trace_and_the_client(spans, monkeypatch):
    from rapidata.api_client.api_client import ApiClient
    from rapidata.rapidata_client.api.rapidata_api_client import RapidataApiClient

    sent: list[dict[str, str]] = []

    def fake_call_api(self, method, url, header_params, *rest):
        sent.append(header_params)
        return SimpleNamespace(status=404)

    monkeypatch.setattr(ApiClient, "call_api", fake_call_api)
    monkeypatch.setattr(RapidataApiClient, "call_api", RapidataApiClient.call_api)
    trace_api_calls("rapidata-mcp/sha-1234567")
    client = RapidataApiClient.__new__(RapidataApiClient)

    with trace.get_tracer("test").start_as_current_span("tool"):
        response = client.call_api("GET", "https://api.example.test/job/j?a=b", {})

    assert response.status == 404
    api, tool = spans()
    assert api.parent is not None and api.parent.span_id == tool.context.span_id
    assert api.status.is_ok is False
    assert sent == [
        {"X-Client": "rapidata-mcp/sha-1234567", "traceparent": _traceparent(api)}
    ]


def test_a_draft_call_records_the_setup_review(spans):
    mcp = FastMCP("test")

    @mcp.tool()
    def create_comparison_job_definition(force: bool = False) -> dict[str, Any]:
        return {
            "job_definition_id": "",
            "created": False,
            "feedback_check": "flagged",
            "feedback": [{"kind": "unclear", "message": "m", "datapoint_index": None}],
        }

    trace_tool_calls(mcp)
    asyncio.run(mcp.call_tool("create_comparison_job_definition", {"force": True}))

    (tool,) = spans()
    attributes = dict(tool.attributes or {})
    assert attributes["rapidata.task_feedback.force"] is True
    assert attributes["rapidata.task_feedback.check"] == "flagged"
    assert attributes["rapidata.task_feedback.created"] is False
    assert list(attributes["rapidata.task_feedback.kinds"]) == ["unclear"]
    assert "rapidata.job_definition_id" not in attributes


@pytest.mark.parametrize("endpoint", ["", "http://collector:4317"])
def test_logs_export_only_with_an_endpoint(monkeypatch, endpoint):
    import logging

    from opentelemetry.sdk._logs import LoggingHandler

    from rapidata_mcp.telemetry import configure_logging

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", endpoint)
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        provider = configure_logging("test")
        exported = [h for h in root.handlers if isinstance(h, LoggingHandler)]
        if endpoint:
            assert provider is not None and root.handlers == exported
            provider.shutdown()
        else:
            assert provider is None and not exported
    finally:
        root.handlers = before
