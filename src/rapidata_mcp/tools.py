"""The Rapidata MCP tool layer.

Exposes the tools that let an MCP-capable agent run human labeling jobs on
Rapidata: upload media as asset references, create a classification, comparison,
ranking or free text job definition from them (a draft, no spend), start it on an
audience (the single money-spending step), follow, pause and resume it, fetch shaped
results, and read Rapidata's guides.

The create step never spends: it produces a *draft job definition* and asks the
caller to confirm with the user before ``start_job`` runs it on an audience.
This mirrors the platform's own split between a job definition (the
template) and a job (a run of that definition against an audience).

Tools resolve their client through a ``provider_factory`` rather than holding a
fixed client, so the hosted transport can hand each call a per-request client
scoped to the authenticated customer (see :mod:`rapidata_mcp.server`). Tool
behaviour is otherwise identical regardless of how the client is resolved.
"""

from __future__ import annotations

import contextvars
import functools
import logging
import os
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import quote

import httpx
from anyio import CapacityLimiter, to_thread
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BeforeValidator, Field
from typing_extensions import NotRequired, TypedDict

from rapidata_mcp.auth import ClientProvider
from rapidata_mcp.guides import Guides, GuideTopic
from rapidata_mcp.results import summarize_results
from rapidata_mcp.settings import SettingsTable
from rapidata_mcp.uploads import UploadSessions, check_reference, is_http_url

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP
    from rapidata import AdaptiveStopping, RapidataClient, UploadedAsset
    from rapidata.rapidata_client.job.rapidata_job import RapidataJob
    from rapidata.rapidata_client.job.rapidata_job_definition import (
        RapidataJobDefinition,
    )

logger = logging.getLogger(__name__)

# The well-known id of the global audience — the broadest pool of labelers,
# ready to work immediately with no targeting or qualification setup.
_GLOBAL_AUDIENCE_ID = "global"

FILTERS_RULE = (
    "Filter by language only when people must understand speech in audio or video, "
    "or text inside an image or video: the question, context and answer options are "
    "already machine-translated into each person's language. Filter by country only "
    "when the user wants the opinion of people in that country."
)

# Datapoint used when the caller creates a task without any media: a task still
# needs at least one datapoint, so a generic question-mark image stands in and
# the crowd answers the instruction on its own. Overridable so the placeholder
# can later point at a Rapidata-hosted asset.
_PLACEHOLDER_IMAGE_URL = os.environ.get(
    "RAPIDATA_MCP_PLACEHOLDER_IMAGE_URL",
    "https://placehold.co/600x600.png?text=%3F",
)

# Job states in which no result file exists yet, mapped to the result_status an
# agent should poll on so get_job_results never blocks on a running job.
_PENDING_STATES: dict[str, str] = {
    "Submitted": "not_started",
    "Queued": "not_started",
    "Running": "collecting",
    "ManualApproval": "manual_review",
    "StaleResults": "regenerating",
    "SpendLimited": "spend_limited",
}

# Every tool reaches the Rapidata platform (an external service), the global
# crowd of human annotators, and caller-supplied public media URLs — an open
# world of external entities, so openWorldHint is true throughout.
_OPEN_WORLD = True

_MAX_IMPORTS = 100
_IMPORT_WORKERS = 8

# The SDK prices a draft within about 5 s but polls for up to 5 minutes; a draft
# waits at most this long and comes back without a price after it.
_PRICE_TIMEOUT_S = 10.0
_pricing = ThreadPoolExecutor(max_workers=32, thread_name_prefix="pricing")

# The server's default adaptive-stopping cap; cost estimates count it in full.
_ADAPTIVE_MAX_RESPONSES = 100
_ADAPTIVE_TYPICAL = (
    "about 21 per pair on average: 7 for a clear pair, around 31 for a close one"
)

TASK_FEEDBACK_SCOPE = "job:task-feedback"
_FEEDBACK_DATAPOINTS = 10
# The setup review refuses a datapoint with more; it judges a ranking by its first pair.
_REVIEW_ASSETS = 10
_FEEDBACK_TIMEOUT_S = 10.0
_reviews = ThreadPoolExecutor(max_workers=16, thread_name_prefix="task-feedback")

# Tool calls run in worker threads so a slow one never stalls the event loop, which
# also answers the /health probes; token checks keep anyio's default threads.
_TOOL_THREADS = 32

_OUTDATED_TOOLS = (
    "Your client is showing an outdated list of Rapidata tools. Ask the user to start "
    "a new chat or refresh the Rapidata connector, then use the tools it lists."
)

_FORCE_DESCRIPTION = (
    "Create it although the setup review flags it; only once the user has seen the "
    "feedback."
)

_USE_REFERENCES = (
    "Pass each reference as media in the datapoints of a create_*_job_definition "
    "tool; they take nothing else."
)

_NAME_DESCRIPTION = "Internal label; annotators never see it."
_SETTINGS_DESCRIPTION = "Optional; the guide's 'Every setting of this job type'."
_SETTINGS = SettingsTable.load()
ClassificationSettings = _SETTINGS.build_model("classification")
ComparisonSettings = _SETTINGS.build_model("comparison")
RankingSettings = _SETTINGS.build_model("ranking")
FreeTextSettings = _SETTINGS.build_model("free_text")


# ChatGPT's file object; its app review rejects a schema that drops one of the four
# properties or requires mime_type or file_name.
class ChatGPTFile(TypedDict):
    download_url: str
    file_id: str
    mime_type: NotRequired[str]
    file_name: NotRequired[str]


class AssetReference(TypedDict):
    source: str
    reference: str | None
    error: str | None


class _MediaUploadBase(TypedDict):
    assets: list[AssetReference]
    next_step: str


# FastMCP serialises absent keys as null, so every optional field must allow it.
class MediaUpload(_MediaUploadBase, total=False):
    upload_session_id: str | None
    upload_page_url: str | None
    curl_command: str | None
    expires_at: str | None


class UploadList(TypedDict):
    upload_session_id: str
    assets: list[AssetReference]
    next_step: str


_MediaContext = Annotated[list[str] | None, Field(min_length=1, max_length=10)]


class Datapoint(TypedDict):
    media: Annotated[str, Field(description="An asset reference from upload_media.")]
    context: NotRequired[str | None]
    media_context: NotRequired[_MediaContext]
    metadata: NotRequired[dict[str, str] | None]


class ComparisonDatapoint(TypedDict):
    media: Annotated[
        list[str],
        Field(
            min_length=2,
            max_length=2,
            description="Two asset references from upload_media, [a, b].",
        ),
    ]
    context: NotRequired[str | None]
    media_context: NotRequired[_MediaContext]
    metadata: NotRequired[dict[str, str] | None]


class RankingDatapoint(TypedDict):
    media: Annotated[
        list[str],
        Field(
            min_length=2,
            description="The asset references from upload_media to rank, each once.",
        ),
    ]
    context: NotRequired[str | None]
    media_context: NotRequired[_MediaContext]


class TaskFeedback(TypedDict):
    kind: str
    message: str
    datapoint_index: int | None


FeedbackCheck = Literal["passed", "flagged", "skipped", "unavailable"]


class _DraftResultBase(TypedDict):
    job_definition_id: str
    name: str
    status: str
    details_url: str
    runs_on: str
    total_responses: int
    estimated_cost_usd: float | None
    budget_left_usd: float | None
    confirmation_required: bool
    next_step: str


# Optional, so the required fields stay those clients cached before these existed.
class DraftResult(_DraftResultBase, total=False):
    created: bool | None
    feedback: list[TaskFeedback] | None
    feedback_check: FeedbackCheck | None


class AccountBalance(TypedDict):
    mode: Literal["prepaid", "limited", "usage"]
    budget_left_usd: float | None
    spent_this_period_usd: float
    spend_limit_usd: float | None
    owed_usd: float | None


class Filters(TypedDict, total=False):
    countries: list[str]
    languages: list[str]


class StartedJob(TypedDict):
    job_id: str
    name: str
    status: str
    details_url: str
    audience_id: str
    audience: str
    started: bool


class JobStatus(TypedDict):
    job_id: str
    status: str
    completion_percentage: float
    details_url: str


class _JobResultsBase(TypedDict):
    job_id: str
    status: str
    result_status: str
    results: list[dict[str, Any]] | None


# FastMCP serialises absent keys as null, so every optional field must allow it.
class JobResults(_JobResultsBase, total=False):
    error: str | None
    detail: str | None
    info: dict[str, Any] | None
    summary: dict[str, Any] | None
    datapoint_count: int | None
    returned_datapoints: int | None
    truncated: bool | None


class JobSummary(TypedDict):
    job_id: str
    name: str
    status: str
    details_url: str


class JobList(TypedDict):
    jobs: list[JobSummary]


class PausedJob(TypedDict):
    job_id: str
    status: str
    paused: bool


def _none_as_empty(value: Any) -> Any:
    return () if value is None else value


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def register_tools(
    mcp: FastMCP,
    provider_factory: Callable[[], ClientProvider],
    *,
    api_url: str = "https://api.rapidata.ai",
    public_url: str = "https://mcp.rapidata.ai",
    http: httpx.Client | None = None,
) -> None:
    """Register all Rapidata tools on ``mcp``.

    Args:
        mcp: The FastMCP server to register tools on.
        provider_factory: Resolves the :class:`ClientProvider` for the current
            call. Called once per tool invocation so per-request, token-scoped
            clients work without the tools knowing about the auth model.
        api_url: Base URL of the Rapidata API the upload sessions live on.
        public_url: This server's public origin, which serves the upload page.
        http: HTTP client for the upload-session and capabilities calls.
    """
    sessions = UploadSessions(api_url, http)
    guides = Guides(api_url, http)
    public_url = public_url.rstrip("/")

    def _client():
        return provider_factory().get_client()

    def _job(job_id: str) -> RapidataJob:
        return _client().job.get_job_by_id(job_id)

    def _definition(job_definition_id: str) -> RapidataJobDefinition:
        return _client().job.get_job_definition_by_id(job_definition_id)

    def _draft_result(
        client: RapidataClient,
        definition: RapidataJobDefinition,
        total_responses: int,
        stopping: int | AdaptiveStopping,
        check: FeedbackCheck,
        feedback: list[TaskFeedback],
    ) -> DraftResult:
        price = _pricing.submit(
            contextvars.copy_context().run, _estimated_cost, definition
        )
        balance = _pricing.submit(
            contextvars.copy_context().run, _account_balance, client
        )
        deadline = time.monotonic() + _PRICE_TIMEOUT_S
        cost = _within(price, deadline)
        account = _within(balance, deadline)
        budget_left = account["budget_left_usd"] if account else None

        credit_text = ""
        if budget_left is not None:
            credit_text = f" The account has ${budget_left:.2f} left to spend."
        flagged_text = ""
        if feedback:
            flagged_text = (
                " Rapidata's setup review flagged the problems listed in feedback; "
                "tell the user, as they make the answers less reliable."
            )
        return {
            "job_definition_id": definition.id,
            "name": definition.name,
            "status": "draft",
            # Preview page for the definition before it runs.
            "details_url": definition._job_details_page,
            "runs_on": "global audience unless start_job names another",
            "total_responses": total_responses,
            "estimated_cost_usd": cost,
            "budget_left_usd": budget_left,
            "confirmation_required": True,
            "next_step": (
                "This job definition is a DRAFT and is NOT collecting responses "
                f"yet. {_collection_text(stopping, total_responses, cost)}"
                f"{credit_text}{flagged_text} Present this cost to the user and ask "
                "whether to start collecting. Only after the user confirms, call "
                "start_job with this job_definition_id."
            ),
            "created": True,
            "feedback": feedback,
            "feedback_check": check,
        }

    def _open_upload_session() -> MediaUpload:
        session = sessions.create(provider_factory().get_api_token())
        session_id: str = session["id"]
        upload_token: str = session["uploadToken"]
        max_files = session.get("maxFiles") or 100
        max_mb = (session.get("maxFileSizeBytes") or 50 * 1024 * 1024) // (1024 * 1024)
        # The token rides in the fragment, which browsers never send to a server.
        page_url = (
            f"{public_url}/upload/{quote(session_id, safe='')}"
            f"#t={quote(upload_token, safe='')}"
        )
        curl_command = " ".join(
            [
                "curl -sS -H",
                _shell_quote(f"X-Upload-Token: {upload_token}"),
                "-F",
                _shell_quote("file=@<path>"),
                _shell_quote(sessions.file_endpoint(session_id)),
            ]
        )
        return {
            "assets": [],
            "upload_session_id": session_id,
            "upload_page_url": page_url,
            "curl_command": curl_command,
            "expires_at": session.get("expiresAt"),
            "next_step": (
                "This is an upload link for local files. If you can run shell "
                "commands on the machine that has the files, run curl_command once "
                "per file with <path> replaced by that file's path. Never put "
                "several files in one request: the API rejects a request over 100 "
                "MB, and one bad file fails the whole request. Each run prints JSON "
                "whose fileName is that file's reference, or an error saying why the "
                "file was rejected; tell the user about it. If you cannot run curl "
                "(or it cannot reach the API), show the user upload_page_url as a "
                "link, ask them to drop the files there and to tell you when they "
                "are done, then call list_uploads with this upload_session_id. The "
                f"link takes up to {max_files} files of at most {max_mb} MB each "
                f"until expires_at. {_USE_REFERENCES}"
            ),
        }

    @mcp.tool(
        title="Upload media",
        annotations=ToolAnnotations(
            title="Upload media",
            # Stores media or opens an upload link: no spend, nothing destroyed.
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=_OPEN_WORLD,
        ),
        # ChatGPT fills `files` with the files the user attached to the chat.
        meta={"openai/fileParams": ["files"]},
    )
    def upload_media(
        urls: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Public http(s) URLs of images, videos or audio files to import. "
                    "One reference comes back per URL."
                )
            ),
        ] = None,
        files: Annotated[
            Sequence[ChatGPTFile],
            BeforeValidator(_none_as_empty),
            Field(
                description=(
                    "Files the user attached in ChatGPT; ChatGPT fills these in. "
                    "One reference comes back per file."
                )
            ),
        ] = (),
    ) -> MediaUpload:
        """Turn media into asset references, the only media the create tools accept.

        Media already online: pass its public URLs as ``urls``. Files the user
        attached in ChatGPT arrive as ``files``. Both are imported right away and
        return one reference each, or an ``error`` for an item that failed.

        Local files (on the user's computer or yours): call this with neither. It
        opens a one-hour upload link and returns a ready-to-run ``curl_command``
        for agents with a shell, and an ``upload_page_url`` the user can drop files
        on, after which ``list_uploads`` returns their references. Follow
        ``next_step``. Uploading never spends; it does not create or start a task.
        """
        sources: list[tuple[str, str]] = []
        for i, url in enumerate(urls or []):
            url = url.strip()
            if not is_http_url(url):
                raise ValueError(
                    f"urls[{i}] is not an http(s) URL. For a local file, call "
                    "upload_media() without arguments and follow its next_step."
                )
            sources.append((url, url))
        for i, file in enumerate(files):
            if not is_http_url(file["download_url"]):
                raise ValueError(f"files[{i}].download_url is not an http(s) URL")
            source = file.get("file_name") or file["file_id"]
            sources.append((source, file["download_url"]))

        if not sources:
            return _open_upload_session()
        if len(sources) > _MAX_IMPORTS:
            raise ValueError(
                f"upload_media imports at most {_MAX_IMPORTS} items per call; "
                "split them across several calls."
            )

        client = _client()

        def import_one(item: tuple[str, str]) -> AssetReference:
            source, url = item
            try:
                reference = client.asset.upload(url).name
            except Exception as e:
                error = str(e) or type(e).__name__
                return {"source": source, "reference": None, "error": error[:500]}
            return {"source": source, "reference": reference, "error": None}

        workers = min(len(sources), _IMPORT_WORKERS)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # A context per import keeps its API calls inside this tool call's trace.
            futures = [
                pool.submit(contextvars.copy_context().run, import_one, source)
                for source in sources
            ]
            assets = [future.result() for future in futures]

        failed = sum(1 for asset in assets if asset["error"] is not None)
        next_step = _USE_REFERENCES
        if failed:
            next_step = (
                f"{failed} of {len(assets)} could not be imported (see error). "
                "Each URL must be public and point straight at an image, video or "
                f"audio file. {_USE_REFERENCES}"
            )
        return {"assets": assets, "next_step": next_step}

    @mcp.tool(
        title="List uploads",
        annotations=ToolAnnotations(
            title="List uploads",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def list_uploads(
        upload_session_id: Annotated[
            str,
            Field(description="The upload_session_id that upload_media returned."),
        ],
    ) -> UploadList:
        """List the files uploaded to an upload_media link, with their references.

        Call it once the user says they finished dropping files on the upload page
        (curl already prints the references). Returns every file uploaded so far,
        named as the user's original file; the list stays readable for 7 days.
        """
        session_id = upload_session_id.strip()
        files = sessions.files(provider_factory().get_api_token(), session_id)
        assets: list[AssetReference] = [
            {
                "source": file.get("originalName") or file["fileName"],
                "reference": file["fileName"],
                "error": None,
            }
            for file in files
        ]
        next_step = _USE_REFERENCES
        if not assets:
            next_step = (
                "Nothing has been uploaded yet. Ask the user to drop their files on "
                "the upload page and to tell you when they are done, then call "
                "list_uploads again. The link takes uploads until the expires_at "
                "that upload_media returned; after that, call upload_media() for a "
                "new one."
            )
        return {
            "upload_session_id": session_id,
            "assets": assets,
            "next_step": next_step,
        }

    @mcp.tool(
        title="Create classification job definition",
        annotations=ToolAnnotations(
            title="Create classification job definition",
            # Creates a reversible draft job definition; no spend, nothing destroyed.
            # Each call creates a new definition, so repeats are not idempotent.
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def create_classification_job_definition(
        name: Annotated[str, Field(description=_NAME_DESCRIPTION)],
        instruction: Annotated[
            str, Field(description="The question annotators answer.")
        ],
        answer_options: Annotated[
            list[str],
            Field(min_length=2, description="The answers to pick from, verbatim."),
        ],
        datapoints: Annotated[
            list[Datapoint] | None,
            Field(
                min_length=1,
                description="One object per item; leave out for a text-only question.",
            ),
        ] = None,
        responses_per_datapoint: Annotated[
            int, Field(description="Responses per item, at least 10.")
        ] = 10,
        settings: Annotated[
            ClassificationSettings | None,  # pyright: ignore[reportInvalidTypeForm]
            Field(description=_SETTINGS_DESCRIPTION),
        ] = None,
        force: Annotated[bool, Field(description=_FORCE_DESCRIPTION)] = False,
        guide_code: Annotated[
            str | None,
            Field(description="The code at the end of get_guide('classification')."),
        ] = None,
    ) -> DraftResult:
        """Draft a classification job definition: people pick one answer per item.

        Read get_guide('classification') first: it explains every parameter and
        setting, and ends with the guide_code this tool requires.
        """
        guides.require_code("classification", guide_code)
        items = (
            _SdkDatapoints.split(datapoints)
            if datapoints
            else _SdkDatapoints(media=[_PLACEHOLDER_IMAGE_URL])
        )

        provider = provider_factory()
        client = provider.get_client()
        total_responses = len(items.media) * responses_per_datapoint
        check, feedback = _check_setup(
            provider,
            client,
            task_type="classify",
            instruction=instruction,
            answer_options=answer_options,
            datapoints=items.shape_for_review(),
        )
        if check == "flagged" and not force:
            return _not_created(name, total_responses, feedback)

        definition = client.job.create_classification_job_definition(
            name=name,
            instruction=instruction,
            answer_options=answer_options,
            datapoints=items.media,
            responses_per_datapoint=responses_per_datapoint,
            contexts=items.contexts,
            media_contexts=items.media_contexts,
            settings=settings.build_sdk_settings() if settings else None,
            private_metadata=items.private_metadata,
        )
        return _draft_result(
            client,
            definition,
            total_responses,
            responses_per_datapoint,
            check,
            feedback,
        )

    @mcp.tool(
        title="Create comparison job definition",
        annotations=ToolAnnotations(
            title="Create comparison job definition",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def create_comparison_job_definition(
        name: Annotated[str, Field(description=_NAME_DESCRIPTION)],
        instruction: Annotated[
            str, Field(description="The question annotators answer.")
        ],
        datapoints: Annotated[
            list[ComparisonDatapoint],
            Field(min_length=1, description="One object per pair."),
        ],
        responses_per_datapoint: Annotated[
            int | None,
            Field(
                description=(
                    "Leave out to stop each pair once its result is clear; a number, "
                    "at least 10, fixes the count."
                )
            ),
        ] = None,
        a_b_names: Annotated[
            list[str] | None,
            Field(
                min_length=2,
                max_length=2,
                description="Names of the first and second item, used in results.",
            ),
        ] = None,
        settings: Annotated[
            ComparisonSettings | None,  # pyright: ignore[reportInvalidTypeForm]
            Field(description=_SETTINGS_DESCRIPTION),
        ] = None,
        force: Annotated[bool, Field(description=_FORCE_DESCRIPTION)] = False,
        guide_code: Annotated[
            str | None,
            Field(description="The code at the end of get_guide('comparison')."),
        ] = None,
    ) -> DraftResult:
        """Draft a comparison job definition: people pick the better of two items.

        Read get_guide('comparison') first: it explains every parameter and setting,
        and ends with the guide_code this tool requires.
        """
        guides.require_code("comparison", guide_code)
        items = _SdkDatapoints.split(datapoints)

        from rapidata import AdaptiveStopping

        stopping: int | AdaptiveStopping = (
            AdaptiveStopping()
            if responses_per_datapoint is None
            else responses_per_datapoint
        )
        provider = provider_factory()
        client = provider.get_client()
        total_responses = len(items.media) * _max_responses(stopping)
        check, feedback = _check_setup(
            provider,
            client,
            task_type="compare",
            instruction=instruction,
            answer_options=None,
            datapoints=items.shape_for_review(),
        )
        if check == "flagged" and not force:
            return _not_created(name, total_responses, feedback)

        definition = client.job.create_compare_job_definition(
            name=name,
            instruction=instruction,
            datapoints=items.media,
            responses_per_datapoint=stopping,
            contexts=items.contexts,
            media_contexts=items.media_contexts,
            a_b_names=a_b_names,
            settings=settings.build_sdk_settings() if settings else None,
            private_metadata=items.private_metadata,
        )
        return _draft_result(
            client, definition, total_responses, stopping, check, feedback
        )

    @mcp.tool(
        title="Create ranking job definition",
        annotations=ToolAnnotations(
            title="Create ranking job definition",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def create_ranking_job_definition(
        name: Annotated[str, Field(description=_NAME_DESCRIPTION)],
        instruction: Annotated[
            str, Field(description="The question annotators answer for each pair.")
        ],
        datapoints: Annotated[
            list[RankingDatapoint],
            Field(min_length=1, description="One object per ranking."),
        ],
        comparison_budget_per_ranking: Annotated[
            int, Field(ge=1, description="Comparisons per ranking.")
        ],
        responses_per_comparison: Annotated[
            int, Field(ge=1, description="Responses per comparison.")
        ] = 1,
        random_comparisons_ratio: Annotated[
            float, Field(ge=0, le=1, description="Share of random comparisons.")
        ] = 0.5,
        settings: Annotated[
            RankingSettings | None,  # pyright: ignore[reportInvalidTypeForm]
            Field(description=_SETTINGS_DESCRIPTION),
        ] = None,
        force: Annotated[bool, Field(description=_FORCE_DESCRIPTION)] = False,
        guide_code: Annotated[
            str | None,
            Field(description="The code at the end of get_guide('ranking')."),
        ] = None,
    ) -> DraftResult:
        """Draft a ranking job definition: people order items by comparing pairs.

        Read get_guide('ranking') first: it explains every parameter and setting, and
        ends with the guide_code this tool requires.
        """
        guides.require_code("ranking", guide_code)
        for i, datapoint in enumerate(datapoints):
            if len(set(datapoint["media"])) < len(datapoint["media"]):
                raise ValueError(
                    f"datapoints[{i}].media names an asset twice; a ranking holds "
                    "each item once."
                )
        items = _SdkDatapoints.split(datapoints)

        provider = provider_factory()
        client = provider.get_client()
        total_responses = _count_ranking_responses(
            [len(group) for group in items.media],
            comparison_budget_per_ranking,
            responses_per_comparison,
        )
        check, feedback = _check_setup(
            provider,
            client,
            task_type="ranking",
            instruction=instruction,
            answer_options=None,
            datapoints=items.shape_for_review(),
        )
        if check == "flagged" and not force:
            return _not_created(name, total_responses, feedback)

        definition = client.job.create_ranking_job_definition(
            name=name,
            instruction=instruction,
            datapoints=items.media,
            comparison_budget_per_ranking=comparison_budget_per_ranking,
            responses_per_comparison=responses_per_comparison,
            random_comparisons_ratio=random_comparisons_ratio,
            contexts=items.contexts,
            media_contexts=items.media_contexts,
            settings=settings.build_sdk_settings() if settings else None,
        )
        return _draft_result(
            client,
            definition,
            total_responses,
            responses_per_comparison,
            check,
            feedback,
        )

    @mcp.tool(
        title="Create free text job definition",
        annotations=ToolAnnotations(
            title="Create free text job definition",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def create_free_text_job_definition(
        name: Annotated[str, Field(description=_NAME_DESCRIPTION)],
        instruction: Annotated[
            str, Field(description="The question annotators answer.")
        ],
        datapoints: Annotated[
            list[Datapoint] | None,
            Field(
                min_length=1,
                description="One object per item; leave out for a text-only question.",
            ),
        ] = None,
        responses_per_datapoint: Annotated[
            int, Field(description="Responses per item, at least 10.")
        ] = 10,
        settings: Annotated[
            FreeTextSettings | None,  # pyright: ignore[reportInvalidTypeForm]
            Field(description=_SETTINGS_DESCRIPTION),
        ] = None,
        force: Annotated[bool, Field(description=_FORCE_DESCRIPTION)] = False,
        guide_code: Annotated[
            str | None,
            Field(description="The code at the end of get_guide('annotation')."),
        ] = None,
    ) -> DraftResult:
        """Draft a free text job definition: people type a short answer per item.

        Read get_guide('annotation') first: it explains the task rules, every setting
        and the results, and ends with the guide_code this tool requires.
        """
        guides.require_code("annotation", guide_code)
        items = (
            _SdkDatapoints.split(datapoints)
            if datapoints
            else _SdkDatapoints(media=[_PLACEHOLDER_IMAGE_URL])
        )

        provider = provider_factory()
        client = provider.get_client()
        total_responses = len(items.media) * responses_per_datapoint
        check, feedback = _check_setup(
            provider,
            client,
            task_type="freeText",
            instruction=instruction,
            answer_options=None,
            datapoints=items.shape_for_review(),
        )
        if check == "flagged" and not force:
            return _not_created(name, total_responses, feedback)

        definition = client.job.create_free_text_job_definition(
            name=name,
            instruction=instruction,
            datapoints=items.media,
            responses_per_datapoint=responses_per_datapoint,
            contexts=items.contexts,
            media_contexts=items.media_contexts,
            settings=settings.build_sdk_settings() if settings else None,
            private_metadata=items.private_metadata,
        )
        return _draft_result(
            client,
            definition,
            total_responses,
            responses_per_datapoint,
            check,
            feedback,
        )

    @mcp.tool(
        title="Start job",
        annotations=ToolAnnotations(
            title="Start job",
            # Begins collecting and spending, which is not reversible — flag it as
            # the one destructive action.
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def start_job(
        job_definition_id: Annotated[
            str,
            Field(
                description=(
                    "The draft job definition id returned by a "
                    "create_*_job_definition tool."
                )
            ),
        ],
        audience_id: Annotated[
            str,
            Field(
                description=(
                    'Who answers: "global" (everyone, ready at once), a curated '
                    "audience's id, or the id of an audience the user built in the "
                    "Rapidata dashboard."
                )
            ),
        ] = _GLOBAL_AUDIENCE_ID,
        filters: Annotated[
            Filters | None,
            Field(
                description=(
                    "Optional: narrow the audience to countries (ISO 3166-1 alpha-2, "
                    'e.g. "DE") and/or languages (ISO 639-1, e.g. "de"). '
                    + FILTERS_RULE
                )
            ),
        ] = None,
    ) -> StartedJob:
        """Start a draft job definition on an audience. This step spends.

        Runs the job definition a ``create_*_job_definition`` tool made, which
        begins collecting responses and spending. Only call this after confirming
        its cost (``estimated_cost_usd``, or ``total_responses`` when it is null)
        with the user.
        """
        client = _client()
        audience_id = audience_id.strip() or _GLOBAL_AUDIENCE_ID
        try:
            audience = client.audience.get_audience_by_id(audience_id)
        except Exception as e:
            if getattr(e, "status_code", None) not in (400, 403, 404):
                raise
            raise ValueError(
                f"Unknown audience {audience_id!r}. Use \"global\", a curated "
                "audience's id or the id of an audience the user built in the "
                "dashboard."
            ) from e
        if audience_id != _GLOBAL_AUDIENCE_ID:
            _refuse_audience_that_never_answers(client, audience)

        sdk_filters = _sdk_filters(filters or {})
        target: Any = audience
        if sdk_filters:
            narrow = getattr(audience, "filter", None)
            if narrow is None:
                raise ValueError(
                    f"Audience {audience_id!r} takes no filters; start it without."
                )
            target = narrow(sdk_filters)
        job = target.assign_job(_definition(job_definition_id))
        return {
            "job_id": job.id,
            "name": job.name,
            "status": job.get_status(),
            "details_url": job.job_details_page,
            "audience_id": target.id,
            "audience": _describe_audience(audience.name, filters or {}),
            "started": True,
        }

    @mcp.tool(
        title="Get job status",
        annotations=ToolAnnotations(
            title="Get job status",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def get_job_status(
        job_id: Annotated[
            str, Field(description="The job id returned by start_job.")
        ],
    ) -> JobStatus:
        """Get a job's current state and how far along it is, without results.

        Returns ``status`` (the platform state, e.g. ``Submitted``, ``Running``,
        ``ManualApproval``, ``Completed``, ``Paused``, ``Failed``),
        ``completion_percentage`` (0 to 100) and ``details_url``, the job's page in
        the Rapidata dashboard. Use ``get_job_results`` for the responses.
        """
        job = _job(job_id)
        progress = job.get_progress()
        return {
            "job_id": job.id,
            "status": progress.state,
            "completion_percentage": round(progress.completion_percentage, 1),
            "details_url": job.job_details_page,
        }

    @mcp.tool(
        title="Get job results",
        annotations=ToolAnnotations(
            title="Get job results",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def get_job_results(
        job_id: Annotated[
            str, Field(description="The job id returned by start_job.")
        ],
        include_details: Annotated[
            bool,
            Field(
                description=(
                    "Include per-annotator detail (country, language, demographics, "
                    "reliability score). Large; off by default."
                )
            ),
        ] = False,
        max_datapoints: Annotated[
            int,
            Field(
                description="Maximum number of per-datapoint result entries to return."
            ),
        ] = 50,
    ) -> JobResults:
        """Fetch results for a job. Never blocks on a still-running job.

        If the job has finished, returns the final results with ``result_status:
        "complete"``; if it was paused, returns the partial snapshot collected so
        far. If it is still processing, returns a ``result_status`` to poll on
        (e.g. ``not_started``, ``collecting``, ``manual_review``) and no results.

        For a comparison, read each pair's ``adaptiveStoppingState.verdict``, not
        ``winner``: ``Ambiguous`` means the two are genuinely close, not that too
        few responses came in.
        """
        job = _job(job_id)
        status = job.get_status()

        if status == "Failed":
            return {
                "job_id": job.id,
                "status": status,
                "result_status": "failed",
                "error": job._get_job_failure_message() or "Job failed.",
                "results": None,
            }

        if status not in ("Completed", "Paused"):
            return {
                "job_id": job.id,
                "status": status,
                "result_status": _PENDING_STATES.get(status, "pending"),
                "results": None,
            }

        try:
            results = job.get_results(preliminary_results=status == "Paused")
        except Exception as e:
            # A finished/paused job can briefly have no downloadable file while
            # the first responses are aggregated — surface as pollable, not error.
            return {
                "job_id": job.id,
                "status": status,
                "result_status": "pending",
                "detail": f"Results not available yet: {e}",
                "results": None,
            }

        summary = summarize_results(results, include_details, max_datapoints)
        return {
            "job_id": job.id,
            "status": status,
            "result_status": "complete" if status == "Completed" else "partial",
            "results": summary["results"],
            "info": summary["info"],
            "summary": summary["summary"],
            "datapoint_count": summary["datapoint_count"],
            "returned_datapoints": summary["returned_datapoints"],
            "truncated": summary["truncated"],
        }

    @mcp.tool(
        title="List jobs",
        annotations=ToolAnnotations(
            title="List jobs",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def list_jobs(
        name_contains: Annotated[
            str,
            Field(
                description=(
                    "Only return jobs whose name contains this text; empty "
                    "returns all."
                )
            ),
        ] = "",
        limit: Annotated[
            int, Field(description="Maximum number of jobs to return.")
        ] = 10,
    ) -> JobList:
        """List your most recent jobs, newest first."""
        jobs = _client().job.find_jobs(name=name_contains, amount=limit)
        return {
            "jobs": [
                {
                    "job_id": job.id,
                    "name": job.name,
                    "status": job.get_status(),
                    "details_url": job.job_details_page,
                }
                for job in jobs
            ]
        }

    @mcp.tool(
        title="Get account balance",
        annotations=ToolAnnotations(
            title="Get account balance",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def get_account_balance() -> AccountBalance:
        """How much the user's Rapidata account can still spend, in US dollars.

        ``mode`` is ``prepaid`` (credit, e.g. the $20 every new account gets),
        ``limited`` (billed for usage up to ``spend_limit_usd``) or ``usage``
        (billed for usage). ``budget_left_usd`` is the credit left, or the room
        under the spending cap; null means no cap. ``owed_usd`` is what ended
        billing periods left unpaid.
        """
        return _account_balance(_client())

    @mcp.tool(
        title="Pause job",
        annotations=ToolAnnotations(
            title="Pause job",
            # Stops collecting/spending; reversible (the job can be resumed).
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def pause_job(
        job_id: Annotated[
            str,
            Field(
                description=(
                    "The job_id returned by start_job or list_jobs (not a "
                    "job_definition_id)."
                )
            ),
        ],
    ) -> PausedJob:
        """Pause a running job to stop collecting further responses (and spending).

        ``resume_job`` continues it."""
        job = _job(job_id).pause()
        return {"job_id": job.id, "status": job.get_status(), "paused": True}

    @mcp.tool(
        title="Resume job",
        annotations=ToolAnnotations(
            title="Resume job",
            # Spends again, but only what start_job already allowed.
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=_OPEN_WORLD,
        ),
    )
    def resume_job(
        job_id: Annotated[
            str, Field(description="The job_id of a job pause_job paused.")
        ],
    ) -> PausedJob:
        """Resume a paused job so it collects responses (and spends) again."""
        job = _job(job_id)
        status = job.get_status()
        if status != "Paused":
            raise ValueError(
                f"Job {job.id} is {status}, not Paused; only a paused job resumes."
            )
        job.resume()
        return {"job_id": job.id, "status": job.get_status(), "paused": False}

    @mcp.tool(
        title="Get guide",
        annotations=ToolAnnotations(
            title="Get guide",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        # The markdown itself, not also a copy wrapped in structured content.
        structured_output=False,
    )
    def get_guide(
        topic: Annotated[
            GuideTopic,
            Field(
                description=(
                    "classification, comparison, ranking, annotation (free text): "
                    "everything to design that job definition, its settings and its "
                    "results. filters: countries and languages. reference: stopping "
                    "rules and result fields. errors, billing, capabilities (features "
                    "enabled per organization)."
                )
            ),
        ],
    ) -> str:
        """Read Rapidata's guide on a topic, as markdown.

        The guides hold the rules that make human answers reliable (one short
        question, short contexts, enough responses), which settings fit which case,
        and what each result field means. Read the guide for the job type before you
        create a job definition; once per conversation is enough.
        """
        return guides.read(topic, provider_factory())

    _drop_schema_titles(mcp)
    _run_in_worker_threads(mcp)
    _reject_outdated_calls(mcp)


def _drop_schema_titles(mcp: FastMCP) -> None:
    """Remove the title pydantic derives for every property and model: each client
    loads every tool definition into every chat, and the titles repeat the names."""
    for tool in mcp._tool_manager.list_tools():
        tool.parameters = _strip_titles(tool.parameters)
        output_schema = tool.fn_metadata.output_schema
        if output_schema is not None:
            tool.fn_metadata.output_schema = _strip_titles(output_schema)


def _strip_titles(schema: Any) -> Any:
    if isinstance(schema, list):
        return [_strip_titles(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    stripped = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if key in ("properties", "$defs"):
            stripped[key] = {name: _strip_titles(sub) for name, sub in value.items()}
        else:
            stripped[key] = _strip_titles(value)
    return stripped


def _run_in_worker_threads(mcp: FastMCP) -> None:
    """Make every sync tool run in a worker thread, in the caller's context: its
    token and its trace span."""
    limiter = CapacityLimiter(_TOOL_THREADS)
    for tool in mcp._tool_manager.list_tools():
        if not tool.is_async:
            tool.fn = _wrap_in_worker_thread(tool.fn, limiter)
            tool.is_async = True


def _wrap_in_worker_thread(
    fn: Callable[..., Any], limiter: CapacityLimiter
) -> Callable[..., Any]:
    async def run(**arguments: Any) -> Any:
        call = functools.partial(fn, **arguments)
        return await to_thread.run_sync(call, limiter=limiter)

    return run


def _reject_outdated_calls(mcp: FastMCP) -> None:
    """Fail a call made from an older tool list instead of dropping the arguments it
    no longer takes: a dropped media argument turns into the placeholder image."""
    manager = mcp._tool_manager
    call_tool = manager.call_tool

    async def checked_call(name: str, arguments: dict[str, Any], *args, **kwargs):
        tool = manager.get_tool(name)
        if tool is None:
            raise ToolError(f"Unknown tool: {name}. {_OUTDATED_TOOLS}")
        unknown = sorted(set(arguments) - set(tool.parameters.get("properties", {})))
        if unknown:
            raise ToolError(f"{name} takes no {', '.join(unknown)}. {_OUTDATED_TOOLS}")
        return await call_tool(name, arguments, *args, **kwargs)

    manager.call_tool = checked_call


def _check_setup(
    provider: ClientProvider,
    client: RapidataClient,
    *,
    task_type: Literal["classify", "compare", "ranking", "freeText"],
    instruction: str,
    answer_options: list[str] | None,
    datapoints: list[dict[str, Any]],
) -> tuple[FeedbackCheck, list[TaskFeedback]]:
    if not provider.grants(TASK_FEEDBACK_SCOPE):
        logger.info(
            "Task feedback check skipped: the sign-in did not grant %s",
            TASK_FEEDBACK_SCOPE,
        )
        return "skipped", []

    picked = _spread(len(datapoints), _FEEDBACK_DATAPOINTS)
    setup = {
        "taskType": task_type,
        "instruction": instruction,
        "answerOptions": answer_options,
        "datapoints": [datapoints[i] for i in picked],
    }
    pending = _reviews.submit(contextvars.copy_context().run, _review, client, setup)
    try:
        findings = pending.result(timeout=_FEEDBACK_TIMEOUT_S).findings
    except Exception as e:
        logger.warning("Task feedback check unavailable, creating without it: %r", e)
        return "unavailable", []

    feedback: list[TaskFeedback] = []
    for finding in findings:
        index = finding.datapoint_index
        feedback.append(
            {
                "kind": str(getattr(finding.kind, "value", finding.kind)),
                "message": finding.message,
                "datapoint_index": picked[index]
                if index is not None and 0 <= index < len(picked)
                else None,
            }
        )
    return ("flagged" if feedback else "passed"), feedback


def _review(client: RapidataClient, setup: dict[str, Any]) -> Any:
    from rapidata.api_client.models.review_task_setup_endpoint_input import (
        ReviewTaskSetupEndpointInput,
    )
    from rapidata.api_client.rest import without_unsafe_retries

    request = ReviewTaskSetupEndpointInput.model_validate(setup)
    # A 503 means the review is off or gave up; retrying it only adds load.
    with without_unsafe_retries():
        return client._openapi_service.order.job_api.job_task_feedback_post(
            review_task_setup_endpoint_input=request,
            _request_timeout=_FEEDBACK_TIMEOUT_S,
        )


@dataclass
class _SdkDatapoints:
    """Datapoint objects as the SDK's parallel lists. A list stays None when no
    datapoint sets its field, and an entry is None where one datapoint leaves it out."""

    # Typed Any: the SDK takes a None entry, though its hints say otherwise, and
    # rejects the empty string or list that would satisfy them.
    media: list[Any]
    contexts: list[Any] | None = None
    media_contexts: list[Any] | None = None
    private_metadata: list[Any] | None = None

    @classmethod
    def split(
        cls,
        datapoints: Sequence[Datapoint]
        | Sequence[ComparisonDatapoint]
        | Sequence[RankingDatapoint],
    ) -> _SdkDatapoints:
        media: list[Any] = []
        contexts: list[str | None] = []
        media_contexts: list[list[UploadedAsset] | None] = []
        private_metadata: list[dict[str, str] | None] = []
        for i, datapoint in enumerate(datapoints):
            where = f"datapoints[{i}]"
            item = datapoint["media"]
            if isinstance(item, str):
                media.append(_make_asset(item, f"{where}.media"))
            else:
                media.append(
                    [_make_asset(r, f"{where}.media[{j}]") for j, r in enumerate(item)]
                )
            contexts.append((datapoint.get("context") or "").strip() or None)
            references = datapoint.get("media_context") or []
            media_contexts.append(
                [
                    _make_asset(r, f"{where}.media_context[{j}]")
                    for j, r in enumerate(references)
                ]
                or None
            )
            private_metadata.append(datapoint.get("metadata") or None)
        return cls(
            media=media,
            contexts=contexts if any(contexts) else None,
            media_contexts=media_contexts if any(media_contexts) else None,
            private_metadata=private_metadata if any(private_metadata) else None,
        )

    def shape_for_review(self) -> list[dict[str, Any]]:
        """Each datapoint as the setup review takes it: its media and its context."""
        shaped = []
        for i, item in enumerate(self.media):
            names = [_get_name(a) for a in (item if isinstance(item, list) else [item])]
            shaped.append(
                {
                    "assets": names[:_REVIEW_ASSETS],
                    "context": self.contexts[i] if self.contexts else None,
                }
            )
        return shaped


def _make_asset(reference: str, where: str) -> UploadedAsset:
    from rapidata import UploadedAsset

    return UploadedAsset(name=check_reference(reference, where))


def _get_name(asset: str | UploadedAsset) -> str:
    return asset if isinstance(asset, str) else asset.name


def _count_ranking_responses(
    group_sizes: list[int], budget: int, responses_per_comparison: int
) -> int:
    """Responses the SDK's ranking workflow collects. Up to the threshold, each ranking
    compares every pair as often as the largest ranking's budget per pair allows."""
    from rapidata.rapidata_client.workflow._multi_ranking_workflow import (
        FULL_PERMUTATION_GROUP_SIZE_THRESHOLD,
    )

    largest = max(group_sizes)
    if largest > FULL_PERMUTATION_GROUP_SIZE_THRESHOLD:
        return len(group_sizes) * budget * responses_per_comparison
    per_pair = max(1, budget // _count_pairs(largest))
    pairs = sum(_count_pairs(size) for size in group_sizes)
    return pairs * per_pair * responses_per_comparison


def _count_pairs(size: int) -> int:
    return size * (size - 1) // 2


def _max_responses(stopping: int | AdaptiveStopping) -> int:
    if isinstance(stopping, int):
        return stopping
    return stopping.max_responses or _ADAPTIVE_MAX_RESPONSES


def _collection_text(
    stopping: int | AdaptiveStopping,
    total_responses: int,
    cost: float | None,
) -> str:
    estimate = None if cost is None else f"about ${cost:.2f}"
    if isinstance(stopping, int):
        price = f" for {estimate} (Rapidata's estimate)" if estimate else ""
        return (
            f"Starting it will collect {total_responses} human responses{price} "
            "and spend money."
        )
    cap = _max_responses(stopping)
    text = (
        "Starting it will collect responses until each pair's result is clear "
        f"({_ADAPTIVE_TYPICAL}, never more than {cap}) and spend money."
    )
    if estimate:
        text += (
            f" Rapidata's estimate of {estimate} counts all {cap} per pair, so the "
            "real cost is usually a fifth to a third of it."
        )
    return text


def _spread(count: int, size: int) -> list[int]:
    if count <= size:
        return list(range(count))
    return [round(i * (count - 1) / (size - 1)) for i in range(size)]


def _not_created(
    name: str, total_responses: int, feedback: list[TaskFeedback]
) -> DraftResult:
    return {
        "job_definition_id": "",
        "name": name,
        "status": "not_created",
        "details_url": "",
        "runs_on": "",
        "total_responses": total_responses,
        "estimated_cost_usd": None,
        "budget_left_usd": None,
        "confirmation_required": False,
        "next_step": (
            "Nothing was created: Rapidata's setup review found problems that make "
            "the human answers unreliable (see feedback). Fix the setup as each "
            "message says and call this tool again. If it cannot be fixed, show the "
            "feedback to the user; only if they want this exact setup anyway, call "
            "again with force=true."
        ),
        "created": False,
        "feedback": feedback,
        "feedback_check": "flagged",
    }


def _within(future: Future[Any], deadline: float) -> Any:
    """The future's result, or None when it fails or is not done by ``deadline``."""
    try:
        return future.result(timeout=max(deadline - time.monotonic(), 0.0))
    except FutureTimeout:
        return None
    except Exception:
        logger.warning("Could not price a draft", exc_info=True)
        return None


def _estimated_cost(definition: RapidataJobDefinition) -> float:
    return round(definition.estimated_cost.estimated_cost, 2)


def _account_balance(client: RapidataClient) -> AccountBalance:
    # The billing summary, unlike the SDK's get_current_billing_period, also
    # answers for an account that has no billing period yet.
    summary = client._openapi_service.payment.billing_api.billing_summary_get()
    mode = _BILLING_MODES.get(summary.mode.value, "usage")
    spent = summary.current_period_usage
    limit = summary.effective_limit
    if mode == "prepaid":
        left = summary.available_amount
    elif limit is not None:
        left = max(limit - spent, 0.0)
    else:
        left = None
    try:
        owed: float | None = client.billing.get_outstanding_balance()
    except Exception:
        logger.warning("Could not read the outstanding balance", exc_info=True)
        owed = None
    return {
        "mode": mode,
        "budget_left_usd": _cents(left),
        "spent_this_period_usd": round(spent, 2),
        "spend_limit_usd": _cents(limit),
        "owed_usd": owed,
    }


_BILLING_MODES: dict[str, Literal["prepaid", "limited", "usage"]] = {
    "Prepaid": "prepaid",
    "Limited": "limited",
    "Usage": "usage",
}


def _cents(amount: float | None) -> float | None:
    return None if amount is None else round(amount, 2)


def _sdk_filters(filters: Filters) -> list[Any]:
    from rapidata import CountryFilter, LanguageFilter

    countries = [c.strip().upper() for c in filters.get("countries") or []]
    languages = [code.strip().lower() for code in filters.get("languages") or []]
    sdk_filters: list[Any] = []
    try:
        if countries:
            sdk_filters.append(CountryFilter(countries))
        if languages:
            sdk_filters.append(LanguageFilter(languages))
    except ValueError as e:
        raise ValueError(
            "filters takes two-letter codes: countries as ISO 3166-1 alpha-2 "
            f'("DE"), languages as ISO 639-1 ("de"). {e}'
        ) from e
    return sdk_filters


def _describe_audience(name: str, filters: Filters) -> str:
    parts = [
        f"{key} {', '.join(codes)}"
        for key, codes in (
            ("countries", [c.strip().upper() for c in filters.get("countries") or []]),
            ("languages", [c.strip().lower() for c in filters.get("languages") or []]),
        )
        if codes
    ]
    return f"{name}, filtered to {' and '.join(parts)}" if parts else name


def _refuse_audience_that_never_answers(client: RapidataClient, audience: Any) -> None:
    from rapidata.rapidata_client.audience._rapidata_unlisted_audience import (
        UNLISTED_AUDIENCE_PREFIX,
    )
    from rapidata.rapidata_client.audience.recruiting import (
        audience_will_never_produce_responses,
    )

    if audience.id.startswith(UNLISTED_AUDIENCE_PREFIX):
        return
    api = client._openapi_service.audience.audience_api
    status = api.audience_audience_id_get(audience.id).status
    metrics = audience.get_recruiting_metrics()
    # A curated audience recruits nobody itself, so it reports an empty funnel.
    funnel = (metrics.graduated, metrics.distilling, metrics.dropped, metrics.inactive)
    if not any(funnel):
        metrics = None
    if audience_will_never_produce_responses(status, metrics):
        raise ValueError(
            f"Audience {audience.name!r} ({audience.id}) can never answer: nobody "
            "has qualified and it is not recruiting. Ask the user to finish it in the "
            'Rapidata dashboard, or start the job on "global".'
        )
