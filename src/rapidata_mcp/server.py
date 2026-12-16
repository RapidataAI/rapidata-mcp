"""The hosted Rapidata MCP server.

A remote, multi-tenant MCP server over the Streamable-HTTP transport. It is an
OAuth 2.0 protected resource (RFC 9728): unauthenticated requests get a 401
pointing at the protected-resource metadata, clients discover the Rapidata
authorization server from there, and each request carries a bearer JWT that is
verified and turned into a customer-scoped Rapidata client for the tool call.

The tool layer (:mod:`rapidata_mcp.tools`) is transport-agnostic; everything
here is the resource-server shell around it.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import logging
import os
import re
from dataclasses import dataclass, field
from importlib import metadata, resources

from mcp.server.auth.middleware.auth_context import (
    AuthContextMiddleware,
    get_access_token,
)
from mcp.server.auth.middleware.bearer_auth import (
    BearerAuthBackend,
    RequireAuthMiddleware,
)
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import Icon
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from starlette.routing import Route

from rapidata_mcp.auth import (
    ClientProvider,
    EnvClientProvider,
    ExchangedTokenProvider,
    TokenClientProvider,
    TokenExchanger,
)
from rapidata_mcp.telemetry import (
    configure_logging,
    configure_tracing,
    trace_api_calls,
    trace_tool_calls,
)
from rapidata_mcp.token_verifier import JWTVerifier
from rapidata_mcp.tools import TASK_FEEDBACK_SCOPE, register_tools

logger = logging.getLogger(__name__)

_METADATA_PATH = "/.well-known/oauth-protected-resource"
# Proves domain ownership to OpenAI's plugin portal; public by design, and must stay
# served for later ChatGPT plugin reviews.
_OPENAI_APPS_CHALLENGE = "lyipPhM1qYtibkjt83SF6f-5Am3_fYLSH-ZGRpAorUw"
_MCP_PATH = "/mcp"
# "mcp" is the scope that carries https://mcp.rapidata.ai as an OAuth resource on
# the auth server; clients must request it so the auth server accepts the RFC 8707
# resource indicator they send for this server (otherwise: invalid_target).
# "api" must stay: the auth server only exchanges the mcp token for api scopes the
# user consented to in the same authorization.
# A scope added here must first be granted to every registered client, or their
# sign-in fails (ID2051).
_DEFAULT_SCOPES = [
    "openid",
    "profile",
    "email",
    "roles",
    "offline_access",
    "mcp",
    "api",
    TASK_FEEDBACK_SCOPE,
]

# Surfaced to the connecting agent via the MCP initialize response so it knows,
# up front, that these tools are only a slice of Rapidata and where to go for more.
_INSTRUCTIONS = (
    "Rapidata runs human-in-the-loop labeling jobs. These tools cover part of the "
    "Rapidata platform: classification, comparison, ranking and free text job "
    "definitions, created as a draft that shows its price, and run as a job only after "
    "you confirm the cost with the user (creating never spends; start_job does). "
    "start_job runs on the global audience, or on a curated or dashboard-built "
    "audience, optionally narrowed by country or language. A create tool needs the "
    "code at the end of get_guide for its job type (classification, comparison, "
    "ranking, or annotation for free text), so read that guide first.\n\n"
    "Media (images, video, audio) goes into a job definition as asset references, "
    "never as URLs or file paths: run it through upload_media first. Pass public "
    "URLs as urls, or files the user attached in ChatGPT as files. For local files, "
    "call upload_media with no arguments: run the curl_command it returns once per "
    "file if you have a shell where the files are, or else give the user its "
    "upload_page_url and call list_uploads once they are done. Then pass each "
    "reference as media in the datapoints of a create_*_job_definition tool. Never "
    "substitute placeholder images for media you could not upload.\n\n"
    "Billing is pre-paid, pay-as-you-go for individual (non-organization) accounts, "
    "and new sign-ups get $20 in free credit — so trying these tools out is free.\n\n"
    "For anything beyond that — other job types (draw, locate, select words), "
    "building custom audiences, age, gender or device filters, "
    "benchmarks/leaderboards, or richer per-annotator "
    "results — use the full Rapidata Python SDK directly instead of these tools. "
    "The easiest way is to install the official Rapidata skill, which teaches the "
    "agent to write Rapidata SDK code: in Claude Code run "
    "`/install-plugin https://github.com/RapidataAI/skills`; for other agents see "
    "https://docs.rapidata.ai/ai_agents/ . SDK docs: https://docs.rapidata.ai/"
)


# Shown to a human who opens the endpoint in a browser (the /mcp path is a
# machine endpoint, so a plain visit would otherwise just 401). MCP clients are
# unaffected: they never send Accept: text/html.
_OVERVIEW_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rapidata MCP Server</title>
<style>
  :root { color-scheme: light dark; }
  body {
    font: 16px/1.6 system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    max-width: 42rem; margin: 4rem auto; padding: 0 1.25rem;
  }
  h1 { font-size: 1.6rem; margin-bottom: .25rem; }
  .sub { color: #6b7280; margin-top: 0; }
  code {
    background: rgba(127,127,127,.15); padding: .15em .4em; border-radius: .3em;
  }
  .card {
    background: rgba(127,127,127,.08); border-radius: .6em;
    padding: 1rem 1.25rem; margin: 1.5rem 0;
  }
  a { color: #2563eb; }
  ul { padding-left: 1.2rem; }
</style>
</head>
<body>
  <h1>Rapidata MCP Server</h1>
  <p class="sub">Real human feedback and labeling for your AI agent.</p>
  <p>This is the
     <a href="https://modelcontextprotocol.io">Model Context Protocol</a>
     endpoint for <a href="https://rapidata.ai/?utm_source=mcp&amp;utm_medium=referral&amp;utm_campaign=mcp_landing&amp;utm_content=landing">Rapidata</a>.
     It's a machine endpoint meant to be added to an MCP-capable client (Claude,
     Cursor, and others) — not browsed directly. Point your client at it and it
     can create classification, comparison, ranking and free text tasks, run them
     on a global crowd of humans, and read the results.</p>
  <div class="card">
    <strong>Connect</strong>
    <p style="margin:.5rem 0 0">
      Add this URL as a custom connector / remote MCP server:
    </p>
    <p style="margin:.5rem 0 0"><code>https://mcp.rapidata.ai/mcp</code></p>
    <p style="margin:.5rem 0 0">
      You'll sign in once with your Rapidata account. New accounts get
      <strong>$20 in free credit</strong>, so trying it out is free.
    </p>
  </div>
  <p>Learn more:</p>
  <ul>
    <li>
      <a href="https://docs.rapidata.ai/?utm_source=mcp&amp;utm_medium=referral&amp;utm_campaign=mcp_landing&amp;utm_content=landing">Rapidata
      documentation</a>
    </li>
    <li>
      <a href="https://docs.rapidata.ai/ai_agents/?utm_source=mcp&amp;utm_medium=referral&amp;utm_campaign=mcp_landing&amp;utm_content=landing">Use
      the full Rapidata SDK from an agent</a>
    </li>
    <li><a href="https://rapidata.ai/?utm_source=mcp&amp;utm_medium=referral&amp;utm_campaign=mcp_landing&amp;utm_content=landing">rapidata.ai</a></li>
  </ul>
</body>
</html>"""


_UPLOAD_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _upload_page(api_url: str) -> tuple[str, dict[str, str]]:
    """The upload page, and headers that let it run only its own inline code and
    talk only to the API."""
    page = (resources.files("rapidata_mcp") / "upload_page.html").read_text("utf-8")
    page = page.replace("__RAPIDATA_API_URL__", html.escape(api_url, quote=True))
    policy = [
        "default-src 'none'",
        f"script-src {_inline_hash(page, 'script')}",
        f"style-src {_inline_hash(page, 'style')}",
        f"connect-src {api_url}",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    ]
    headers = {
        "Content-Security-Policy": "; ".join(policy),
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return page, headers


def _inline_hash(page: str, tag: str) -> str:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", page, re.DOTALL)
    if match is None:
        raise RuntimeError(f"upload_page.html has no inline <{tag}>")
    digest = hashlib.sha256(match.group(1).encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"


class _BrowserLandingApp:
    """Serves an HTML overview to browsers and delegates everything else.

    Wraps the /mcp endpoint so a human who opens the URL sees what this is,
    while MCP protocol traffic and the OAuth discovery 401 pass through — those
    requests never send Accept: text/html, so they're never intercepted.
    """

    def __init__(self, app, html: str) -> None:
        self._app = app
        self._html = html

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope.get("method") == "GET":
            accept = b""
            for key, value in scope.get("headers", []):
                if key == b"accept":
                    accept = value
                    break
            if b"text/html" in accept.lower():
                await HTMLResponse(self._html)(scope, receive, send)
                return
        await self._app(scope, receive, send)


_TOOLS_LIST = re.compile(rb'"method"\s*:\s*"tools/list"')


class _RequestLoggingApp:
    """Logs each tools/list's user agent, and the request when the transport answers
    4xx; the access log shows neither. Inside the auth layer, so 401s never reach it."""

    def __init__(self, app, max_body: int = 2048) -> None:
        self._app = app
        self._max_body = max_body

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        body_parts: list[bytes] = []
        status: list[int] = []

        async def recording_receive():
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                if chunk and sum(len(p) for p in body_parts) < self._max_body:
                    body_parts.append(chunk[: self._max_body])
            return message

        async def recording_send(message) -> None:
            if message["type"] == "http.response.start":
                status.append(message["status"])
            await send(message)

        await self._app(scope, recording_receive, recording_send)

        headers = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        if status and status[0] == 200 and _TOOLS_LIST.search(b"".join(body_parts)):
            logger.info("tools/list from %s", headers.get("user-agent", "-"))
        elif status and 400 <= status[0] < 500:
            relevant = {
                name: headers[name]
                for name in (
                    "content-type",
                    "accept",
                    "mcp-session-id",
                    "mcp-protocol-version",
                    "user-agent",
                )
                if name in headers
            }
            body = b"".join(body_parts)[: self._max_body]
            logger.warning(
                "Client error %d on %s %s; headers=%s body=%r",
                status[0],
                scope.get("method"),
                scope.get("path"),
                relevant,
                body,
            )


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _image_tag() -> str:
    return os.environ.get("RAPIDATA_MCP_IMAGE_TAG", "").strip() or "dev"


def server_version() -> str:
    """The image tag this server was built as (``dev`` outside the image) and the
    rapidata SDK it runs, e.g. ``2026.11.12.1640-0a5dfdf · rapidata 3.31.6``."""
    return f"{_image_tag()} · rapidata {metadata.version('rapidata')}"


@dataclass
class Settings:
    """Server configuration, resolved from the environment."""

    resource_url: str = "https://mcp.rapidata.ai"
    issuer_url: str = "https://auth.rapidata.ai"
    scopes_supported: list[str] = field(default_factory=lambda: list(_DEFAULT_SCOPES))
    host: str = "0.0.0.0"
    port: int = 8000
    environment: str | None = None
    auth_disabled: bool = False
    client_id: str = "rapidata-mcp-server"
    client_assertion_file: str | None = None
    client_secret: str | None = None
    api_resource: str = "https://api.rapidata.ai"

    @classmethod
    def from_env(cls) -> Settings:
        scopes = os.environ.get("RAPIDATA_MCP_SCOPES")
        return cls(
            resource_url=os.environ.get(
                "RAPIDATA_MCP_RESOURCE_URL", cls.resource_url
            ).rstrip("/"),
            issuer_url=os.environ.get(
                "RAPIDATA_MCP_ISSUER_URL", cls.issuer_url
            ).rstrip("/"),
            scopes_supported=scopes.split() if scopes else list(_DEFAULT_SCOPES),
            host=os.environ.get("HOST", cls.host),
            port=int(os.environ.get("PORT", cls.port)),
            environment=os.environ.get("RAPIDATA_ENVIRONMENT") or None,
            auth_disabled=_env_flag("RAPIDATA_MCP_AUTH_DISABLED"),
            client_id=os.environ.get("RAPIDATA_MCP_CLIENT_ID", cls.client_id),
            client_assertion_file=os.environ.get("RAPIDATA_MCP_CLIENT_ASSERTION_FILE")
            or None,
            client_secret=os.environ.get("RAPIDATA_MCP_CLIENT_SECRET") or None,
            api_resource=os.environ.get(
                "RAPIDATA_MCP_API_RESOURCE", cls.api_resource
            ),
        )

    @property
    def api_url(self) -> str:
        """Base URL of the Rapidata API, as the SDK derives it from the environment."""
        return f"https://api.{self.environment or 'rapidata.ai'}"


def _silence_sdk_stdout() -> None:
    """Keep the Rapidata SDK from printing to stdout and from emitting OTLP."""
    from rapidata.rapidata_client.config import rapidata_config

    rapidata_config.logging.silent_mode = True
    rapidata_config.logging.enable_otlp = False


def _token_provider_factory(settings: Settings):
    """Per-request factory: build a customer-scoped client from the bearer token.

    The token has already been verified by :class:`JWTVerifier`; here we read it
    back off the request's auth context and exchange it for an api token, which
    the SDK sends to the gateway. Without a client assertion file or secret the
    mcp token is forwarded as is.
    """
    environment = settings.environment
    exchanger: TokenExchanger | None = None
    if settings.client_assertion_file or settings.client_secret:
        exchanger = TokenExchanger(
            settings.issuer_url,
            settings.client_id,
            settings.api_resource,
            client_assertion_file=settings.client_assertion_file,
            client_secret=settings.client_secret,
            scope=f"api {TASK_FEEDBACK_SCOPE}",
            fallback_scope="api",
        )
    else:
        logger.warning(
            "Neither RAPIDATA_MCP_CLIENT_ASSERTION_FILE nor RAPIDATA_MCP_CLIENT_SECRET "
            "is set — forwarding the caller's mcp token to the Rapidata API instead "
            "of exchanging it for an api token."
        )

    def factory() -> ClientProvider:
        access = get_access_token()
        if access is None:
            # RequireAuthMiddleware guarantees a token reaches the tools, so this
            # only fires if the wiring is wrong.
            raise RuntimeError("No authenticated access token in request context")
        if exchanger is not None:
            return ExchangedTokenProvider(
                exchanger, access.token, environment=environment
            )
        token = {
            "access_token": access.token,
            "token_type": "Bearer",
            "expires_at": access.expires_at,
        }
        return TokenClientProvider(token, environment=environment)

    return factory


def build_app(settings: Settings | None = None) -> Starlette:
    """Build the Streamable-HTTP ASGI app with the OAuth resource-server shell."""
    settings = settings or Settings.from_env()
    _silence_sdk_stdout()

    if settings.auth_disabled:
        logger.warning(
            "RAPIDATA_MCP_AUTH_DISABLED is set — serving WITHOUT authentication "
            "using ambient SDK credentials. Local development only."
        )
        env = settings.environment

        def provider_factory() -> ClientProvider:
            return EnvClientProvider(environment=env)

    else:
        provider_factory = _token_provider_factory(settings)

    version = server_version()
    tracer_provider = configure_tracing(version)
    trace_api_calls(f"rapidata-mcp/{_image_tag()}")
    mcp = FastMCP(
        "rapidata",
        instructions=f"{_INSTRUCTIONS}\n\nServer version: {version}.",
        website_url="https://docs.rapidata.ai/",
        icons=[
            Icon(
                src="https://docs.rapidata.ai/media/rapidata.svg",
                mimeType="image/svg+xml",
                sizes=["any"],
            )
        ],
        stateless_http=True,
        json_response=True,
    )
    # FastMCP takes no version, and without one serverInfo reports the mcp library's.
    mcp._mcp_server.version = version
    register_tools(
        mcp,
        provider_factory,
        api_url=settings.api_url,
        public_url=settings.resource_url,
    )
    trace_tool_calls(mcp)

    # Build the Streamable-HTTP transport directly so the OAuth shell below is
    # fully under our control (FastMCP couples advertised scopes to enforced
    # scopes, which we don't want). json_response=True: stateless mode never
    # pushes server-initiated messages, and SSE responses get cut by LB/proxy
    # stream timeouts that plain JSON is immune to.
    session_manager = StreamableHTTPSessionManager(
        app=mcp._mcp_server, json_response=True, stateless=True
    )
    streamable_asgi = _RequestLoggingApp(StreamableHTTPASGIApp(session_manager))

    # Advertise the canonical resource id, with the empty-path "/". A bare origin (no
    # path) isn't a canonical absolute URI, and the auth server (OpenIddict) rejects it
    # as an invalid resource indicator (invalid_target / ID2190). Clients that use this
    # value verbatim (e.g. OpenAI) send exactly what we advertise, so the bare form
    # breaks their sign-in; the trailing slash fixes it and is harmless for clients that
    # normalize it themselves. The auth server must match the RFC 8414 ``issuer``
    # byte-for-byte, and OpenIddict publishes it with a trailing slash.
    metadata = {
        "resource": f"{settings.resource_url}/",
        "authorization_servers": [f"{settings.issuer_url.rstrip('/')}/"],
        "scopes_supported": settings.scopes_supported,
        "bearer_methods_supported": ["header"],
    }

    async def protected_resource_metadata(request: Request) -> JSONResponse:
        return JSONResponse(metadata)

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": version})

    async def landing(request: Request) -> HTMLResponse:
        return HTMLResponse(_OVERVIEW_HTML)

    async def openai_apps_challenge(request: Request) -> PlainTextResponse:
        return PlainTextResponse(_OPENAI_APPS_CHALLENGE)

    upload_html, upload_headers = _upload_page(settings.api_url)

    async def upload_page(request: Request) -> Response:
        if not _UPLOAD_SESSION_ID.fullmatch(request.path_params["session_id"]):
            return PlainTextResponse("Not Found", status_code=404)
        return HTMLResponse(upload_html, headers=upload_headers)

    routes = [
        Route("/", landing, methods=["GET"]),
        Route("/health", health, methods=["GET"]),
        Route(
            "/.well-known/openai-apps-challenge",
            openai_apps_challenge,
            methods=["GET"],
        ),
        # No auth layer: the page's uploads carry the session's upload token instead.
        Route("/upload/{session_id}", upload_page, methods=["GET"]),
        Route(_METADATA_PATH, protected_resource_metadata, methods=["GET"]),
        # RFC 9728 also lets clients build the metadata URL by inserting the
        # resource's path after /.well-known/, so serve that form too (otherwise
        # a spec-compliant client requesting /.well-known/...-resource/mcp 404s).
        Route(
            f"{_METADATA_PATH}{_MCP_PATH}",
            protected_resource_metadata,
            methods=["GET"],
        ),
    ]

    # CORS must be outermost so it answers browser preflights (OPTIONS) before the
    # auth layer can reject them, and so browser-based MCP clients can read the
    # metadata and the WWW-Authenticate discovery hint cross-origin. Auth is via
    # the Authorization header (not cookies), so wildcard origins are safe.
    middleware: list[Middleware] = [
        Middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["WWW-Authenticate", "Mcp-Session-Id"],
            max_age=600,
        )
    ]

    if settings.auth_disabled:
        mcp_endpoint = streamable_asgi
    else:
        verifier = JWTVerifier(settings.issuer_url)
        middleware += [
            Middleware(
                AuthenticationMiddleware, backend=BearerAuthBackend(verifier)
            ),
            Middleware(AuthContextMiddleware),
        ]
        # required_scopes=[] enforces only a valid token; the metadata above
        # advertises the supported scopes a client should request.
        mcp_endpoint = RequireAuthMiddleware(
            streamable_asgi,
            required_scopes=[],
            resource_metadata_url=AnyHttpUrl(
                f"{settings.resource_url}{_METADATA_PATH}"
            ),
        )

    # Wrap so a browser opening the URL gets the overview; MCP traffic passes through.
    routes.append(
        Route(_MCP_PATH, endpoint=_BrowserLandingApp(mcp_endpoint, _OVERVIEW_HTML))
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        async with session_manager.run():
            yield
        if tracer_provider is not None:
            tracer_provider.shutdown()

    return Starlette(routes=routes, middleware=middleware, lifespan=lifespan)


def main() -> None:
    """Console-script entry point: serve the app with uvicorn."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    log_provider = configure_logging(server_version())
    settings = Settings.from_env()
    app = build_app(settings)

    import uvicorn

    # log_config=None leaves uvicorn's loggers on the root handler, so they export too.
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)
    if log_provider is not None:
        log_provider.shutdown()


if __name__ == "__main__":
    main()
