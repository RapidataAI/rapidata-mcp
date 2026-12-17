import asyncio
import base64
import contextvars
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import tomllib
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import TextContent

from rapidata_mcp import tools
from rapidata_mcp.guides import GUIDE_TOPICS
from rapidata_mcp.tools import register_tools

API = "https://api.example.test"
PUBLIC = "https://mcp.example.test"
REF_A = "3f2a9c1e-5b7d-4e2a-9c1f-0d8e7a6b5c4d.png"
REF_B = "0d8e7a6b5c4d4e2a9c1f3f2a9c1e5b7d.mp4"


def _code_of(topic: str) -> str:
    """The guide code an agent reads at the end of get_guide(topic)."""
    from importlib import resources

    guide = resources.files("rapidata") / "_skill_mcp" / f"{topic}.md"
    return hashlib.sha256(guide.read_text("utf-8").encode("utf-8")).hexdigest()[:8]


CLASSIFICATION_CODE = _code_of("classification")
COMPARISON_CODE = _code_of("comparison")
RANKING_CODE = _code_of("ranking")
ANNOTATION_CODE = _code_of("annotation")


def _references(count: int) -> list[str]:
    return [f"{uuid.UUID(int=i + 1)}.png" for i in range(count)]


class FakeAssets:
    def __init__(self) -> None:
        self.imported: list[str] = []

    def upload(self, asset: str) -> SimpleNamespace:
        self.imported.append(asset)
        if "broken" in asset:
            raise RuntimeError("could not download")
        return SimpleNamespace(name=f"ref-of-{asset.rsplit('/', 1)[-1]}")


class FakeDefinition(SimpleNamespace):
    pricing_delay = 0.0

    @property
    def estimated_cost(self) -> SimpleNamespace:
        time.sleep(self.pricing_delay)
        return SimpleNamespace(estimated_cost=0.3049)


class FakeJobs:
    find_delay = 0.0

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.jobs: dict[str, FakeJob] = {}

    def find_jobs(self, name: str = "", amount: int = 10) -> list["FakeJob"]:
        time.sleep(self.find_delay)
        return list(self.jobs.values())[:amount]

    def _create(self, **kwargs: Any) -> FakeDefinition:
        self.created.append(kwargs)
        return FakeDefinition(id="jd_1", name=kwargs["name"], _job_details_page="u")

    create_classification_job_definition = _create
    create_compare_job_definition = _create
    create_ranking_job_definition = _create
    create_free_text_job_definition = _create

    def get_job_definition_by_id(self, job_definition_id: str) -> FakeDefinition:
        return FakeDefinition(id=job_definition_id, name="n", _job_details_page="u")

    def get_job_by_id(self, job_id: str) -> "FakeJob":
        return self.jobs[job_id]


class FakeJob:
    def __init__(self, job_id: str, status: str = "Running") -> None:
        self.id = job_id
        self.name = "n"
        self.job_details_page = f"https://app.example.test/job/{job_id}"
        self.status = status
        self.preliminary: list[bool] = []
        self.results: dict[str, Any] = {"info": {}, "results": [{"a": 1}]}

    def get_status(self) -> str:
        return self.status

    def get_progress(self) -> SimpleNamespace:
        return SimpleNamespace(state=self.status, completion_percentage=40.04)

    def pause(self) -> "FakeJob":
        self.status = "Paused"
        return self

    def resume(self) -> "FakeJob":
        self.status = "Running"
        return self

    def get_results(self, preliminary_results: bool = False) -> dict[str, Any]:
        self.preliminary.append(preliminary_results)
        return self.results


class FakeAudience:
    def __init__(self, audience_id: str, name: str, status: str = "Ready") -> None:
        self.id = audience_id
        self.name = name
        self.status = status
        self.funnel = SimpleNamespace(graduated=0, distilling=0, dropped=0, inactive=0)
        self.filtered_with: list[Any] = []
        self.assigned: list[Any] = []

    def get_recruiting_metrics(self) -> SimpleNamespace:
        return self.funnel

    def filter(self, filters: list[Any]) -> "FakeAudience":
        self.filtered_with = filters
        narrowed = FakeAudience(f"fau_{self.id}", self.name)
        narrowed.assigned = self.assigned
        return narrowed

    def assign_job(self, definition: Any) -> FakeJob:
        self.assigned.append(definition.id)
        return FakeJob("job_1")


class NotFound(Exception):
    status_code = 404


class FakeAudiences:
    def __init__(self) -> None:
        self.known = {
            "global": FakeAudience("global", "Global"),
            "aud_new": FakeAudience("aud_new", "Dentists", status="Created"),
        }

    def get_audience_by_id(self, audience_id: str) -> FakeAudience:
        if audience_id not in self.known:
            raise NotFound("not found")
        return self.known[audience_id]

    def audience_audience_id_get(self, audience_id: str) -> SimpleNamespace:
        from rapidata.api_client.models.audience_status import AudienceStatus

        return SimpleNamespace(status=AudienceStatus(self.known[audience_id].status))


class FakeBilling:
    def __init__(self) -> None:
        self.summary = SimpleNamespace(
            mode=SimpleNamespace(value="Prepaid"),
            current_period_usage=0.3,
            effective_limit=20.0,
            available_amount=19.7,
        )
        self.owed: float | Exception = 0.0

    def billing_summary_get(self) -> SimpleNamespace:
        return self.summary

    def get_outstanding_balance(self) -> float:
        if isinstance(self.owed, Exception):
            raise self.owed
        return self.owed


class FakeTaskFeedback:
    """The backend's setup review: records each request, answers with ``findings``."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.findings: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self.delay = 0.0

    def job_task_feedback_post(
        self, review_task_setup_endpoint_input: Any, _request_timeout: float
    ) -> Any:
        from rapidata.api_client.models.review_task_setup_endpoint_output import (
            ReviewTaskSetupEndpointOutput,
        )

        self.requests.append(review_task_setup_endpoint_input.to_dict())
        time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return ReviewTaskSetupEndpointOutput.from_dict(
            {"passes": not self.findings, "findings": self.findings}
        )


class FakeProvider:
    def __init__(self) -> None:
        billing = FakeBilling()
        audiences = FakeAudiences()
        self.feedback = FakeTaskFeedback()
        self.granted = {tools.TASK_FEEDBACK_SCOPE}
        self.api_token = "api-token"
        self.client = SimpleNamespace(
            asset=FakeAssets(),
            job=FakeJobs(),
            billing=billing,
            audience=audiences,
            _openapi_service=SimpleNamespace(
                payment=SimpleNamespace(billing_api=billing),
                audience=SimpleNamespace(audience_api=audiences),
                order=SimpleNamespace(job_api=self.feedback),
            ),
        )

    def get_client(self) -> SimpleNamespace:
        return self.client

    def get_api_token(self) -> str:
        return self.api_token

    def grants(self, scope: str) -> bool:
        return scope in self.granted


class Api:
    """Records the requests the tools send to the upload-session endpoints."""

    def __init__(self, responses: dict[str, httpx.Response]) -> None:
        self.responses = responses
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses[f"{request.method} {request.url.path}"]


def _server(api: Api | None = None) -> tuple[FastMCP, FakeProvider]:
    provider = FakeProvider()
    mcp = FastMCP("test")
    register_tools(
        mcp,
        lambda: provider,
        api_url=API,
        public_url=f"{PUBLIC}/",
        http=httpx.Client(transport=httpx.MockTransport(api or Api({}))),
    )
    return mcp, provider


def _call(mcp: FastMCP, tool: str, **arguments: Any) -> dict[str, Any]:
    result = asyncio.run(mcp.call_tool(tool, arguments))
    assert isinstance(result, tuple), result
    return result[1]


def test_upload_media_declares_chatgpt_file_params():
    mcp, _ = _server()
    tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "upload_media")

    assert tool.meta == {"openai/fileParams": ["files"]}
    files = tool.inputSchema["properties"]["files"]
    assert files["type"] == "array"
    item = tool.inputSchema["$defs"][files["items"]["$ref"].rsplit("/", 1)[-1]]
    assert set(item["properties"]) == {
        "download_url",
        "file_id",
        "mime_type",
        "file_name",
    }
    assert sorted(item["required"]) == ["download_url", "file_id"]
    assert "files" not in tool.inputSchema.get("required", [])


def test_upload_media_without_inputs_opens_an_upload_session():
    api = Api(
        {
            "POST /asset/upload-session": httpx.Response(
                200,
                json={
                    "id": "ups_1",
                    "uploadToken": "s3cr/t+1",
                    "expiresAt": "2026-11-03T12:00:00Z",
                    "maxFiles": 100,
                    "maxFileSizeBytes": 52428800,
                },
            )
        }
    )
    mcp, provider = _server(api)

    result = _call(mcp, "upload_media")

    assert api.requests[0].headers["authorization"] == "Bearer api-token"
    assert result["assets"] == []
    assert result["upload_session_id"] == "ups_1"
    assert result["upload_page_url"] == f"{PUBLIC}/upload/ups_1#t=s3cr%2Ft%2B1"
    assert result["curl_command"] == (
        "curl -sS -H 'X-Upload-Token: s3cr/t+1' -F 'file=@<path>' "
        f"'{API}/asset/upload-session/ups_1/file'"
    )
    assert result["expires_at"] == "2026-11-03T12:00:00Z"
    assert "run curl_command once per file" in result["next_step"]
    assert "list_uploads" in result["next_step"]
    assert provider.client.asset.imported == []


def test_upload_media_imports_urls_and_chatgpt_files():
    mcp, provider = _server()

    result = _call(
        mcp,
        "upload_media",
        urls=["https://example.test/a.png"],
        files=[
            {
                "download_url": "https://files.example.test/1",
                "file_id": "file_1",
                "file_name": "cat.png",
                "mime_type": "image/png",
            },
            {"download_url": "https://files.example.test/2", "file_id": "file_2"},
        ],
    )

    assert [(a["source"], a["reference"], a["error"]) for a in result["assets"]] == [
        ("https://example.test/a.png", "ref-of-a.png", None),
        ("cat.png", "ref-of-1", None),
        ("file_2", "ref-of-2", None),
    ]
    assert sorted(provider.client.asset.imported) == [
        "https://example.test/a.png",
        "https://files.example.test/1",
        "https://files.example.test/2",
    ]
    assert result.get("upload_session_id") is None


def test_upload_media_reports_a_failed_import_on_its_item():
    mcp, _ = _server()

    result = _call(
        mcp, "upload_media", urls=["https://example.test/a.png", "https://broken.test/b"]
    )

    assert result["assets"][1] == {
        "source": "https://broken.test/b",
        "reference": None,
        "error": "could not download",
    }
    assert result["next_step"].startswith("1 of 2 could not be imported")


@pytest.mark.parametrize("url", ["/var/run/secrets/token", "file:///etc/hosts", "a.b"])
def test_upload_media_never_reads_a_server_path(url):
    mcp, provider = _server()

    with pytest.raises(ToolError, match=r"not an http\(s\) URL.*upload_media\(\)"):
        _call(mcp, "upload_media", urls=[url])
    assert provider.client.asset.imported == []


def test_list_uploads_returns_references():
    api = Api(
        {
            "GET /asset/upload-session/ups_1/files": httpx.Response(
                200,
                json={
                    "items": [
                        {"originalName": "a.png", "fileName": REF_A, "uploadedAt": "x"},
                        {"originalName": "b.mp4", "fileName": REF_B, "uploadedAt": "y"},
                    ],
                    "total": 2,
                    "page": 1,
                    "pageSize": 100,
                    "totalPages": 1,
                },
            )
        }
    )
    mcp, _ = _server(api)

    result = _call(mcp, "list_uploads", upload_session_id="ups_1")

    request = api.requests[0]
    assert request.headers["authorization"] == "Bearer api-token"
    assert request.url.params["page_size"] == "100"
    assert result["upload_session_id"] == "ups_1"
    assert result["assets"] == [
        {"source": "a.png", "reference": REF_A, "error": None},
        {"source": "b.mp4", "reference": REF_B, "error": None},
    ]


def test_list_uploads_of_an_empty_session_says_to_wait():
    empty = {"items": [], "total": 0, "page": 1, "pageSize": 100, "totalPages": 0}
    route = "GET /asset/upload-session/ups_1/files"
    api = Api({route: httpx.Response(200, json=empty)})
    mcp, _ = _server(api)

    result = _call(mcp, "list_uploads", upload_session_id="ups_1")

    assert result["assets"] == []
    assert result["next_step"].startswith("Nothing has been uploaded yet.")


@pytest.mark.parametrize(
    ("status", "message"),
    [(403, "'ups_x' belongs to another Rapidata account"), (404, "'ups_x' not found")],
)
def test_list_uploads_explains_a_refused_session(status, message):
    api = Api({"GET /asset/upload-session/ups_x/files": httpx.Response(status)})
    mcp, _ = _server(api)

    with pytest.raises(ToolError, match=message):
        _call(mcp, "list_uploads", upload_session_id="ups_x")


def test_create_classification_passes_uploaded_assets():
    import rapidata

    mcp, provider = _server()

    result = _call(
        mcp,
        "create_classification_job_definition",
        guide_code=CLASSIFICATION_CODE,
        name="n",
        instruction="i",
        answer_options=["yes", "no"],
        datapoints=[{"media": REF_A}, {"media": f" {REF_B} "}],
        responses_per_datapoint=3,
    )

    datapoints = provider.client.job.created[0]["datapoints"]
    assert all(isinstance(d, rapidata.UploadedAsset) for d in datapoints)
    assert [d.name for d in datapoints] == [REF_A, REF_B]
    assert result["total_responses"] == 6
    assert result["created"] is True
    assert result["feedback_check"] == "passed"
    assert result["feedback"] == []
    [review] = provider.feedback.requests
    assert review["taskType"] == "classify"
    assert review["instruction"] == "i"
    assert review["answerOptions"] == ["yes", "no"]
    assert [(d["assets"], d.get("context")) for d in review["datapoints"]] == [
        ([REF_A], None),
        ([REF_B], None),
    ]


def test_create_classification_without_datapoints_is_text_only():
    from rapidata_mcp import tools

    mcp, provider = _server()

    _call(
        mcp,
        "create_classification_job_definition",
        guide_code=CLASSIFICATION_CODE,
        name="n",
        instruction="Is 7 prime?",
        answer_options=["yes", "no"],
    )

    created = provider.client.job.created[0]
    assert created["datapoints"] == [tools._PLACEHOLDER_IMAGE_URL]
    [review] = provider.feedback.requests
    assert review["datapoints"][0]["assets"] == [tools._PLACEHOLDER_IMAGE_URL]


def test_create_comparison_passes_uploaded_assets():
    import rapidata

    mcp, provider = _server()

    _call(
        mcp,
        "create_comparison_job_definition",
        guide_code=COMPARISON_CODE,
        name="n",
        instruction="Which is better?",
        datapoints=[{"media": [REF_A, REF_B]}],
    )

    pairs = provider.client.job.created[0]["datapoints"]
    assert all(isinstance(d, rapidata.UploadedAsset) for d in pairs[0])
    assert [d.name for d in pairs[0]] == [REF_A, REF_B]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("https://example.test/a.png", r"is a URL .*upload_media\(urls="),
        ("/Users/me/cat.png", r"not an asset reference.*upload_media\(\)"),
        ("C:\\Users\\me\\cat.png", r"not an asset reference.*upload_media\(\)"),
        ("cat.png", r"not an asset reference.*upload_media\(\)"),
    ],
)
def test_create_tools_reject_anything_but_a_reference(value, message):
    mcp, provider = _server()

    with pytest.raises(ToolError, match=rf"datapoints\[1\]\.media .*{message}"):
        _call(
            mcp,
            "create_classification_job_definition",
            guide_code=CLASSIFICATION_CODE,
            name="n",
            instruction="i",
            answer_options=["yes", "no"],
            datapoints=[{"media": REF_A}, {"media": value}],
        )
    with pytest.raises(ToolError, match=rf"datapoints\[0\]\.media\[0\] .*{message}"):
        _call(
            mcp,
            "create_comparison_job_definition",
            guide_code=COMPARISON_CODE,
            name="n",
            instruction="i",
            datapoints=[{"media": [value, REF_A]}],
        )
    with pytest.raises(
        ToolError, match=rf"datapoints\[0\]\.media_context\[0\] .*{message}"
    ):
        _call(
            mcp,
            "create_comparison_job_definition",
            guide_code=COMPARISON_CODE,
            name="n",
            instruction="i",
            datapoints=[{"media": [REF_A, REF_B], "media_context": [value]}],
        )
    assert provider.client.job.created == []


def test_an_argument_from_an_older_tool_list_is_rejected_not_dropped():
    mcp, provider = _server()

    with pytest.raises(ToolError, match=r"takes no datapoint_references\. .*outdated"):
        _call(
            mcp,
            "create_classification_job_definition",
            guide_code=CLASSIFICATION_CODE,
            name="n",
            instruction="Is this a cat?",
            answer_options=["yes", "no"],
            datapoint_references=[REF_A],
        )
    with pytest.raises(
        ToolError, match=r"Unknown tool: create_classification_task\. .*outdated"
    ):
        _call(mcp, "create_classification_task", name="n")
    assert provider.client.job.created == []


def test_a_url_where_a_reference_belongs_mentions_an_outdated_tool_list():
    mcp, _ = _server()

    with pytest.raises(ToolError, match=r"no upload_media tool.*outdated tool list"):
        _call(
            mcp,
            "create_comparison_job_definition",
            guide_code=COMPARISON_CODE,
            name="n",
            instruction="i",
            datapoints=[{"media": ["https://example.test/a.png", REF_A]}],
        )


def _create_comparison(mcp: FastMCP, **arguments: Any) -> dict[str, Any]:
    return _call(
        mcp,
        "create_comparison_job_definition",
        **{
            "guide_code": COMPARISON_CODE,
            "name": "voice-overs",
            "instruction": "Which voice-over sounds more natural?",
            "datapoints": [{"media": [REF_A, REF_B]}],
            "responses_per_datapoint": 20,
            **arguments,
        },
    )


UNCLEAR = {
    "kind": "unclear",
    "probability": 0.93,
    "message": "It is unclear what to judge. Say exactly what to look for.",
    "datapointIndex": None,
}


def _create_classification(mcp: FastMCP, **arguments: Any) -> dict[str, Any]:
    return _call(
        mcp,
        "create_classification_job_definition",
        **{
            "guide_code": CLASSIFICATION_CODE,
            "name": "n",
            "instruction": "Is it good?",
            "answer_options": ["yes", "no"],
            "datapoints": [{"media": REF_A}],
            **arguments,
        },
    )


def test_a_flagged_setup_creates_nothing_and_says_what_to_fix():
    mcp, provider = _server()
    provider.feedback.findings = [UNCLEAR]

    result = _create_classification(mcp)

    assert provider.client.job.created == []
    assert result["created"] is False
    assert result["status"] == "not_created"
    assert result["confirmation_required"] is False
    assert result["feedback_check"] == "flagged"
    assert result["feedback"] == [
        {"kind": "unclear", "message": UNCLEAR["message"], "datapoint_index": None}
    ]
    assert "call this tool again" in result["next_step"]


def test_force_creates_a_flagged_setup_and_keeps_the_feedback():
    mcp, provider = _server()
    provider.feedback.findings = [UNCLEAR]

    result = _call(
        mcp,
        "create_comparison_job_definition",
        guide_code=COMPARISON_CODE,
        name="n",
        instruction="Which one is right?",
        datapoints=[{"media": [REF_A, REF_B]}],
        force=True,
    )

    assert len(provider.client.job.created) == 1
    assert result["created"] is True
    assert result["status"] == "draft"
    assert result["feedback_check"] == "flagged"
    assert [f["kind"] for f in result["feedback"]] == ["unclear"]
    assert "setup review flagged" in result["next_step"]


def test_a_finding_of_a_kind_this_server_does_not_know_is_still_quoted():
    mcp, provider = _server()
    provider.feedback.findings = [
        {**UNCLEAR, "kind": "somethingNew", "message": "Fix the new thing."}
    ]

    result = _create_classification(mcp)

    assert result["created"] is False
    assert result["feedback"] == [
        {
            "kind": "somethingNew",
            "message": "Fix the new thing.",
            "datapoint_index": None,
        }
    ]


def test_the_review_sees_each_pair_with_its_context():
    mcp, provider = _server()

    _call(
        mcp,
        "create_comparison_job_definition",
        guide_code=COMPARISON_CODE,
        name="n",
        instruction="Which image matches the prompt better?",
        datapoints=[
            {"media": [REF_A, REF_B], "context": "a cat"},
            {"media": [REF_B, REF_A], "context": "a dog"},
        ],
    )

    [review] = provider.feedback.requests
    assert review["taskType"] == "compare"
    assert review.get("answerOptions") is None
    assert [(d["assets"], d["context"]) for d in review["datapoints"]] == [
        ([REF_A, REF_B], "a cat"),
        ([REF_B, REF_A], "a dog"),
    ]


def test_a_large_set_is_reviewed_on_ten_spread_datapoints():
    mcp, provider = _server()
    provider.feedback.findings = [
        {**UNCLEAR, "kind": "contextOffTopic", "message": "m", "datapointIndex": 9}
    ]

    result = _create_classification(
        mcp, datapoints=[{"media": REF_A, "context": f"c{i}"} for i in range(25)]
    )

    [review] = provider.feedback.requests
    spread = (0, 3, 5, 8, 11, 13, 16, 19, 21, 24)
    assert [d["context"] for d in review["datapoints"]] == [f"c{i}" for i in spread]
    assert result["feedback"][0]["datapoint_index"] == 24


def test_a_sign_in_without_the_feedback_scope_skips_the_review(caplog):
    mcp, provider = _server()
    provider.granted = set()

    with caplog.at_level(logging.INFO, logger="rapidata_mcp.tools"):
        result = _create_comparison(mcp)

    assert provider.feedback.requests == []
    assert result["created"] is True
    assert result["feedback_check"] == "skipped"
    assert "Task feedback check skipped" in caplog.text


@pytest.mark.parametrize(
    "error",
    [RuntimeError("HTTP 503"), AttributeError("no job_task_feedback_post")],
)
def test_an_unavailable_review_does_not_block_the_draft(error):
    mcp, provider = _server()
    provider.feedback.error = error

    result = _create_comparison(mcp)

    assert len(provider.client.job.created) == 1
    assert result["created"] is True
    assert result["feedback_check"] == "unavailable"
    assert result["feedback"] == []


def test_a_slow_review_does_not_hold_the_draft_back(monkeypatch):
    monkeypatch.setattr(tools, "_FEEDBACK_TIMEOUT_S", 0.2)
    mcp, provider = _server()
    provider.feedback.delay = 1.0

    started = time.monotonic()
    result = _create_comparison(mcp)

    assert time.monotonic() - started < 0.9
    assert result["created"] is True
    assert result["feedback_check"] == "unavailable"


def test_the_draft_schema_only_adds_optional_fields():
    mcp, _ = _server()
    listed = {t.name: t for t in asyncio.run(mcp.list_tools())}

    for name in (
        "create_classification_job_definition",
        "create_comparison_job_definition",
    ):
        schema = listed[name].outputSchema
        assert schema is not None
        assert sorted(schema["required"]) == sorted(
            [
                "job_definition_id",
                "name",
                "status",
                "details_url",
                "runs_on",
                "total_responses",
                "estimated_cost_usd",
                "budget_left_usd",
                "confirmation_required",
                "next_step",
            ]
        )
        assert {"created", "feedback", "feedback_check"} <= set(schema["properties"])
        assert schema.get("additionalProperties") is not False
        assert "force" not in listed[name].inputSchema.get("required", [])


def test_a_draft_shows_its_price_and_the_credit_left():
    mcp, _ = _server()

    result = _create_comparison(mcp)

    assert result["total_responses"] == 20
    assert result["estimated_cost_usd"] == 0.3
    assert result["budget_left_usd"] == 19.7
    assert "for about $0.30" in result["next_step"]
    assert "$19.70 left" in result["next_step"]


def test_a_draft_comes_back_without_a_price_after_the_limit(monkeypatch):
    monkeypatch.setattr(tools, "_PRICE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(FakeDefinition, "pricing_delay", 1.0)
    mcp, _ = _server()

    started = time.monotonic()
    result = _create_comparison(mcp)

    assert time.monotonic() - started < 0.9
    assert result["estimated_cost_usd"] is None
    assert result["budget_left_usd"] == 19.7
    assert "about $" not in result["next_step"]


def test_a_comparison_collects_until_each_pair_is_clear_by_default():
    from rapidata import AdaptiveStopping

    mcp, provider = _server()

    result = _call(
        mcp,
        "create_comparison_job_definition",
        guide_code=COMPARISON_CODE,
        name="n",
        instruction="Which image looks more realistic?",
        datapoints=[{"media": [REF_A, REF_B]}, {"media": [REF_B, REF_A]}],
    )

    assert provider.client.job.created[0]["responses_per_datapoint"] == (
        AdaptiveStopping()
    )
    assert result["total_responses"] == 200
    assert "until each pair's result is clear" in result["next_step"]
    assert "never more than 100" in result["next_step"]
    assert "a fifth to a third of it" in result["next_step"]


def test_a_fixed_count_collects_exactly_that_many():
    mcp, provider = _server()

    _create_comparison(mcp)

    assert provider.client.job.created[0]["responses_per_datapoint"] == 20


def test_account_balance_for_a_new_prepaid_account():
    mcp, _ = _server()

    assert _call(mcp, "get_account_balance") == {
        "mode": "prepaid",
        "budget_left_usd": 19.7,
        "spent_this_period_usd": 0.3,
        "spend_limit_usd": 20.0,
        "owed_usd": 0.0,
    }


def test_account_balance_under_a_spending_cap():
    mcp, provider = _server()
    provider.client.billing.summary = SimpleNamespace(
        mode=SimpleNamespace(value="Limited"),
        current_period_usage=120.456,
        effective_limit=100.0,
        available_amount=None,
    )
    provider.client.billing.owed = RuntimeError("no invoices yet")

    result = _call(mcp, "get_account_balance")

    assert result["mode"] == "limited"
    assert result["budget_left_usd"] == 0.0
    assert result["spent_this_period_usd"] == 120.46
    assert result["owed_usd"] is None


def test_start_job_runs_on_the_global_audience_by_default():
    mcp, provider = _server()

    result = _call(mcp, "start_job", job_definition_id="jd_1")

    global_audience = provider.client.audience.known["global"]
    assert global_audience.assigned == ["jd_1"]
    assert global_audience.filtered_with == []
    assert (result["audience_id"], result["audience"]) == ("global", "Global")


def test_start_job_filters_the_audience_by_language():
    from rapidata import LanguageFilter

    mcp, provider = _server()

    result = _call(
        mcp, "start_job", job_definition_id="jd_1", filters={"languages": ["DE"]}
    )

    global_audience = provider.client.audience.known["global"]
    assert global_audience.filtered_with == [LanguageFilter(["de"])]
    assert global_audience.assigned == ["jd_1"]
    assert result["audience_id"] == "fau_global"
    assert result["audience"] == "Global, filtered to languages de"


def test_the_filters_description_says_when_to_filter():
    mcp, _ = _server()
    tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "start_job")

    description = tool.inputSchema["properties"]["filters"]["description"]
    assert "speech in audio or video" in description
    assert "machine-translated" in description


@pytest.mark.parametrize(
    "arguments, message",
    [
        ({"filters": {"countries": ["Germany"]}}, "two-letter codes"),
        ({"audience_id": "aud_missing"}, "Unknown audience 'aud_missing'"),
        ({"audience_id": "aud_new"}, "'Dentists' .* can never answer"),
    ],
)
def test_start_job_refuses(arguments, message):
    mcp, provider = _server()

    with pytest.raises(ToolError, match=message):
        _call(mcp, "start_job", job_definition_id="jd_1", **arguments)
    assert all(not a.assigned for a in provider.client.audience.known.values())


def test_a_recruiting_custom_audience_is_not_refused():
    mcp, provider = _server()
    audience = provider.client.audience.known["aud_new"]
    audience.funnel.distilling = 3

    _call(mcp, "start_job", job_definition_id="jd_1", audience_id="aud_new")

    assert audience.assigned == ["jd_1"]


def test_job_status_reports_the_share_done():
    mcp, provider = _server()
    provider.client.job.jobs["job_1"] = FakeJob("job_1")

    result = _call(mcp, "get_job_status", job_id="job_1")

    assert (result["status"], result["completion_percentage"]) == ("Running", 40.0)


def test_pause_then_resume():
    mcp, provider = _server()
    job = provider.client.job.jobs["job_1"] = FakeJob("job_1")

    assert _call(mcp, "pause_job", job_id="job_1")["status"] == "Paused"
    assert _call(mcp, "resume_job", job_id="job_1") == {
        "job_id": "job_1",
        "status": "Running",
        "paused": False,
    }
    assert job.status == "Running"
    with pytest.raises(ToolError, match="is Running, not Paused"):
        _call(mcp, "resume_job", job_id="job_1")


def test_a_paused_job_returns_preliminary_results():
    mcp, provider = _server()
    job = provider.client.job.jobs["job_1"] = FakeJob("job_1", status="Paused")

    result = _call(mcp, "get_job_results", job_id="job_1")

    assert job.preliminary == [True]
    assert result["result_status"] == "partial"
    assert result["results"] == [{"a": 1}]


def test_each_datapoint_carries_its_own_fields_to_the_sdk():
    import rapidata

    mcp, provider = _server()

    _create_classification(
        mcp,
        datapoints=[
            {
                "media": REF_A,
                "context": "a cat",
                "media_context": [REF_B],
                "metadata": {"row": "17"},
            },
            {"media": REF_B},
        ],
    )

    created = provider.client.job.created[0]
    assert created["contexts"] == ["a cat", None]
    assert created["media_contexts"] == [[rapidata.UploadedAsset(REF_B)], None]
    assert created["private_metadata"] == [{"row": "17"}, None]


def test_a_field_no_datapoint_sets_stays_out_of_the_sdk_call():
    mcp, provider = _server()

    _create_classification(mcp, datapoints=[{"media": REF_A, "context": " "}])

    created = provider.client.job.created[0]
    assert created["contexts"] is None
    assert created["media_contexts"] is None
    assert created["private_metadata"] is None


def test_a_comparison_names_its_two_sides():
    mcp, provider = _server()

    _create_comparison(mcp, a_b_names=["flux", "imagen"])

    assert provider.client.job.created[0]["a_b_names"] == ["flux", "imagen"]


@pytest.mark.parametrize("media", [[REF_A], [REF_A, REF_B, REF_A], REF_A])
def test_a_comparison_datapoint_holds_exactly_two_references(media):
    mcp, provider = _server()

    with pytest.raises(ToolError, match=r"datapoints\.0\.media"):
        _create_comparison(mcp, datapoints=[{"media": media}])
    assert provider.client.job.created == []


def test_a_slow_tool_call_leaves_the_event_loop_free():
    mcp, provider = _server()
    provider.client.job.find_delay = 0.5

    async def ticks_during_the_call() -> int:
        ticks = 0

        async def tick() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        ticker = asyncio.create_task(tick())
        await mcp.call_tool("list_jobs", {})
        ticker.cancel()
        return ticks

    assert asyncio.run(ticks_during_the_call()) >= 20


_CALLER: contextvars.ContextVar[str] = contextvars.ContextVar("caller")


def test_a_tool_runs_in_another_thread_with_its_callers_context():
    provider = FakeProvider()
    seen: list[tuple[str, int]] = []

    def provider_factory() -> FakeProvider:
        seen.append((_CALLER.get(), threading.get_ident()))
        return provider

    mcp = FastMCP("test")
    register_tools(
        mcp,
        provider_factory,  # type: ignore[arg-type]
        api_url=API,
        http=httpx.Client(transport=httpx.MockTransport(Api({}))),
    )

    async def call_as_a_customer() -> int:
        _CALLER.set("customer-1")
        await mcp.call_tool("list_jobs", {})
        return threading.get_ident()

    loop_thread = asyncio.run(call_as_a_customer())

    [(caller, tool_thread)] = seen
    assert caller == "customer-1"
    assert tool_thread != loop_thread


def _names_table() -> dict[str, Any]:
    from importlib import resources

    names = resources.files("rapidata") / "_skill_src" / "names.toml"
    return tomllib.loads(names.read_text("utf-8"))


@pytest.mark.parametrize(
    ("tool", "task"),
    [
        ("create_classification_job_definition", "classification"),
        ("create_comparison_job_definition", "comparison"),
        ("create_ranking_job_definition", "ranking"),
        ("create_free_text_job_definition", "free_text"),
    ],
)
def test_each_create_tool_takes_the_settings_the_name_table_gives_its_job_type(
    tool, task
):
    mcp, _ = _server()
    listed = {t.name: t for t in asyncio.run(mcp.list_tools())}
    schema = listed[tool].inputSchema
    reference = schema["properties"]["settings"]["anyOf"][0]["$ref"]
    model = schema["$defs"][reference.rsplit("/", 1)[-1]]

    expected = {
        name
        for name, row in _names_table()["setting"].items()
        if row.get("mcp") is not False and task in row["tasks"]
    }
    assert set(model["properties"]) == expected
    assert model.get("additionalProperties") is False


def test_settings_become_the_sdk_settings_the_name_table_names():
    mcp, provider = _server()

    _create_classification(
        mcp, settings={"no_shuffle": True, "play_video_percentage": 50}
    )
    _create_classification(mcp, settings={"no_shuffle": False})
    _create_classification(mcp)

    with_settings, unset, without = provider.client.job.created
    assert [type(s).__name__ for s in with_settings["settings"]] == [
        "NoShuffleSetting",
        "PlayPercentageVideoSetting",
    ]
    assert with_settings["settings"][1].value == 50
    assert unset["settings"] is None
    assert without["settings"] is None


@pytest.mark.parametrize(
    "settings",
    [{"reference_overlay": True}, {"play_video_percentage": 99}, {"custom": True}],
)
def test_a_setting_the_job_type_does_not_take_is_refused(settings):
    mcp, provider = _server()

    with pytest.raises(ToolError, match="settings"):
        _create_classification(mcp, settings=settings)
    assert provider.client.job.created == []


def test_a_comparison_takes_its_own_settings():
    mcp, provider = _server()

    _create_comparison(mcp, settings={"allow_neither_both": True})

    [created] = provider.client.job.created
    names = [type(s).__name__ for s in created["settings"]]
    assert names == ["AllowNeitherBothSetting"]


def _create_ranking(mcp: FastMCP, **arguments: Any) -> dict[str, Any]:
    return _call(
        mcp,
        "create_ranking_job_definition",
        **{
            "guide_code": RANKING_CODE,
            "name": "n",
            "instruction": "Which image is sharper?",
            "datapoints": [{"media": [REF_A, REF_B]}],
            "comparison_budget_per_ranking": 10,
            **arguments,
        },
    )


def test_a_ranking_hands_each_group_and_its_fields_to_the_sdk():
    import rapidata

    mcp, provider = _server()
    a, b, c = (rapidata.UploadedAsset(r) for r in _references(3))

    _create_ranking(
        mcp,
        datapoints=[
            {"media": [a.name, b.name, c.name], "context": "a cat"},
            {"media": [b.name, a.name], "media_context": [c.name]},
        ],
        comparison_budget_per_ranking=30,
        random_comparisons_ratio=0.2,
        settings={"allow_neither_both": True},
    )

    [created] = provider.client.job.created
    assert created["datapoints"] == [[a, b, c], [b, a]]
    assert created["contexts"] == ["a cat", None]
    assert created["media_contexts"] == [None, [c]]
    assert created["comparison_budget_per_ranking"] == 30
    assert created["responses_per_comparison"] == 1
    assert created["random_comparisons_ratio"] == 0.2
    [setting] = created["settings"]
    assert type(setting).__name__ == "AllowNeitherBothSetting"
    assert "private_metadata" not in created


@pytest.mark.parametrize(
    ("sizes", "budget", "responses", "expected"),
    [
        ([3, 2], 6, 1, (3 + 1) * 2),
        ([3], 1, 1, 3),
        ([10], 90, 3, 45 * 2 * 3),
        ([11, 2], 50, 2, 2 * 50 * 2),
    ],
)
def test_a_ranking_counts_the_responses_the_sdk_collects(
    sizes, budget, responses, expected
):
    mcp, _ = _server()
    references = iter(_references(sum(sizes)))

    result = _create_ranking(
        mcp,
        datapoints=[{"media": [next(references) for _ in range(n)]} for n in sizes],
        comparison_budget_per_ranking=budget,
        responses_per_comparison=responses,
    )

    assert result["total_responses"] == expected


def test_a_ranking_that_names_an_item_twice_is_refused():
    mcp, provider = _server()

    with pytest.raises(ToolError, match=r"datapoints\[1\]\.media names an asset twice"):
        _create_ranking(
            mcp,
            datapoints=[{"media": [REF_A, REF_B]}, {"media": [REF_A, REF_B, REF_A]}],
        )
    assert provider.client.job.created == []
    assert provider.feedback.requests == []


def test_the_review_sees_a_ranking_by_its_first_ten_items():
    mcp, provider = _server()
    references = _references(12)

    _create_ranking(mcp, datapoints=[{"media": references, "context": "a cat"}])

    [review] = provider.feedback.requests
    assert review["taskType"] == "ranking"
    assert review["datapoints"] == [{"assets": references[:10], "context": "a cat"}]


def test_a_ranking_refuses_a_setting_only_comparison_takes():
    mcp, provider = _server()

    with pytest.raises(ToolError, match="settings"):
        _create_ranking(mcp, settings={"reference_overlay": True})
    assert provider.client.job.created == []


def test_ranking_results_drop_the_detail_inside_each_matchup_unless_asked():
    mcp, provider = _server()
    job = provider.client.job.jobs["job_1"] = FakeJob("job_1", status="Completed")
    matchup = {"winner": "a.png", "detailedResults": [{"votedFor": "a.png"}]}
    job.results = {
        "info": {"type": "Ranking"},
        "results": [{"group": "0", "summary": {"a.png": 1210}, "results": [matchup]}],
    }

    shaped = _call(mcp, "get_job_results", job_id="job_1")
    detailed = _call(mcp, "get_job_results", job_id="job_1", include_details=True)

    assert shaped["results"] == [
        {"group": "0", "summary": {"a.png": 1210}, "results": [{"winner": "a.png"}]}
    ]
    assert detailed["results"][0]["results"] == [matchup]


def test_a_free_text_definition_takes_the_classification_datapoints():
    import rapidata

    mcp, provider = _server()

    _call(
        mcp,
        "create_free_text_job_definition",
        guide_code=ANNOTATION_CODE,
        name="n",
        instruction="What is in this image?",
        datapoints=[
            {"media": REF_A, "context": "a shop", "metadata": {"row": "1"}},
            {"media": REF_B, "media_context": [REF_A]},
        ],
        settings={"keyboard_numeric": True, "free_text_max_characters": 200},
    )

    [created] = provider.client.job.created
    assert [d.name for d in created["datapoints"]] == [REF_A, REF_B]
    assert created["responses_per_datapoint"] == 10
    assert created["contexts"] == ["a shop", None]
    assert created["media_contexts"] == [None, [rapidata.UploadedAsset(REF_A)]]
    assert created["private_metadata"] == [{"row": "1"}, None]
    assert [type(s).__name__ for s in created["settings"]] == [
        "FreeTextMaxCharactersSetting",
        "KeyboardNumericSetting",
    ]
    [review] = provider.feedback.requests
    assert review["taskType"] == "freeText"
    assert review.get("answerOptions") is None


def test_a_text_only_free_text_question_is_asked_on_the_placeholder():
    mcp, provider = _server()

    result = _call(
        mcp,
        "create_free_text_job_definition",
        guide_code=ANNOTATION_CODE,
        name="n",
        instruction="What would you like to ask an AI?",
        responses_per_datapoint=25,
    )

    [created] = provider.client.job.created
    assert created["datapoints"] == [tools._PLACEHOLDER_IMAGE_URL]
    assert result["total_responses"] == 25


def test_a_free_text_definition_refuses_a_setting_only_comparison_takes():
    mcp, provider = _server()

    with pytest.raises(ToolError, match="settings"):
        _call(
            mcp,
            "create_free_text_job_definition",
            guide_code=ANNOTATION_CODE,
            name="n",
            instruction="What is in this image?",
            datapoints=[{"media": REF_A}],
            settings={"allow_neither_both": True},
        )
    assert provider.client.job.created == []


def _guide(mcp: FastMCP, topic: str) -> str:
    [content] = asyncio.run(mcp.call_tool("get_guide", {"topic": topic}))
    assert isinstance(content, TextContent)
    return content.text


def _built_guide(topic: str) -> str:
    from importlib import resources

    return (resources.files("rapidata") / "_skill_mcp" / f"{topic}.md").read_text(
        "utf-8"
    )


def test_a_guide_is_the_sdks_mcp_guide_and_ends_with_its_code():
    mcp, _ = _server()

    text = _guide(mcp, "comparison")

    built = _built_guide("comparison")
    code = hashlib.sha256(built.encode("utf-8")).hexdigest()[:8]
    assert text.startswith(built.strip())
    assert text.endswith(
        f"Guide code: {code}. A tool that asks for guide_code takes it."
    )


_TOOL_NAME = re.compile(
    r"\b(?:create|get|list|start|pause|resume|upload|delete|update|add|revise|query"
    r"|import|manage)_[a-z_]+\b"
)


def _list_offered_job_types(listed: dict[str, Any]) -> set[str]:
    """The job types a create tool here makes, by the name table's task names."""
    created = re.compile(r"create_([a-z_]+)_job_definition")
    return {m[1] for name in listed if (m := created.fullmatch(name))}


@pytest.mark.parametrize("topic", GUIDE_TOPICS)
def test_a_served_guide_names_only_tools_and_settings_this_server_has(topic):
    mcp, _ = _server()
    listed = {t.name: t for t in asyncio.run(mcp.list_tools())}
    table = _names_table()
    offered = _list_offered_job_types(listed)
    guided = set(table["guide"].get(topic, {}).get("tasks", offered))
    rows = {n: r for n, r in table["setting"].items() if r.get("mcp") is not False}
    # The guide may name a setting of its own job types that have no tool here yet.
    allowed = {n for n, r in rows.items() if guided & offered & set(r["tasks"])} | {
        n for n, r in rows.items() if set(r["tasks"]) <= guided - offered
    }

    text = _guide(mcp, topic)

    assert set(_TOOL_NAME.findall(text)) <= set(listed)
    assert set(re.findall(r"settings\.([a-z_]+)", text)) <= allowed
    assert set(re.findall(r"filters\.([a-z_]+)", text)) <= {"countries", "languages"}


@pytest.mark.parametrize(
    "topic", ["settings", "audiences", "benchmarks", "flows"]
)
def test_a_guide_for_tools_this_server_lacks_is_not_served(topic):
    mcp, _ = _server()

    with pytest.raises(ToolError, match="topic"):
        _guide(mcp, topic)


def _token(claims: dict[str, Any]) -> str:
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return f"header.{payload.rstrip('=')}.signature"


def test_the_capabilities_guide_shows_what_the_callers_organization_has():
    route = "GET /organizations/org_1/capabilities"
    granted = {"capabilities": ["UploadLongMedia"]}
    api = Api({route: httpx.Response(200, json=granted)})
    mcp, provider = _server(api)
    provider.api_token = _token({"org": "org_1"})

    text = _guide(mcp, "capabilities")

    assert api.requests[0].headers["authorization"] == f"Bearer {provider.api_token}"
    assert text.count("Status: enabled for your organization") == 1
    assert "Status: not enabled for your organization" in text


def test_a_capabilities_lookup_that_fails_says_so():
    mcp, provider = _server()
    provider.api_token = _token({"sub": "customer-1"})

    assert "Status: unknown, the lookup failed." in _guide(mcp, "capabilities")


@pytest.mark.parametrize("guide_code", [None, "", "00000000"])
@pytest.mark.parametrize(
    ("tool", "topic", "arguments"),
    [
        (
            "create_classification_job_definition",
            "classification",
            {"answer_options": ["yes", "no"], "datapoints": [{"media": REF_A}]},
        ),
        (
            "create_comparison_job_definition",
            "comparison",
            {"datapoints": [{"media": [REF_A, REF_B]}]},
        ),
        (
            "create_ranking_job_definition",
            "ranking",
            {
                "datapoints": [{"media": [REF_A, REF_B]}],
                "comparison_budget_per_ranking": 10,
            },
        ),
        (
            "create_free_text_job_definition",
            "annotation",
            {"datapoints": [{"media": REF_A}]},
        ),
    ],
)
def test_a_create_call_without_its_guide_code_is_refused(
    tool, topic, arguments, guide_code
):
    mcp, provider = _server()
    if guide_code is not None:
        arguments = {**arguments, "guide_code": guide_code}

    refusal = rf"call get_guide\('{topic}'\) first"
    with pytest.raises(ToolError, match=refusal) as refused:
        _call(mcp, tool, name="n", instruction="Is it sharp?", **arguments)

    assert _code_of(topic) not in str(refused.value)
    assert provider.client.job.created == []
    assert provider.feedback.requests == []


def test_the_code_at_the_end_of_the_guide_opens_the_create_tool():
    mcp, provider = _server()
    code = _guide(mcp, "classification").rsplit("Guide code: ", 1)[1][:8]

    _create_classification(mcp, guide_code=f" {code.upper()} ")

    assert len(provider.client.job.created) == 1


def test_every_gated_tool_names_a_served_guide_and_never_shows_its_code():
    mcp, _ = _server()

    gated = {}
    for tool in asyncio.run(mcp.list_tools()):
        if "guide_code" not in tool.inputSchema["properties"]:
            continue
        description = tool.description or ""
        [topic] = set(re.findall(r"get_guide\('([a-z-]+)'\)", description))
        assert topic in GUIDE_TOPICS
        shown = description + json.dumps(tool.inputSchema)
        assert all(_code_of(t) not in shown for t in GUIDE_TOPICS)
        assert "guide_code" not in tool.inputSchema.get("required", [])
        gated[tool.name] = topic

    assert gated == {
        "create_classification_job_definition": "classification",
        "create_comparison_job_definition": "comparison",
        "create_ranking_job_definition": "ranking",
        "create_free_text_job_definition": "annotation",
    }
