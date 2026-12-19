"""The remote MCP transport for DataTalks.Club's public course catalogue."""

import json
import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Annotated, Any
from urllib.parse import urljoin

import httpx2
from mcp import types
from mcp.server import MCPServer
from mcp.server.context import CallNext, ServerRequestContext
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

ENDPOINTS = {
    "/mcp": "direct",
    "/registry/mcp": "registry",
    "/claude/mcp": "claude",
    "/chatgpt/mcp": "chatgpt",
}
TOOLS = {"list_courses", "course_details", "upcoming_cohorts", "enrollment_faq"}
ORIGIN = os.environ.get("DTC_COURSE_ORIGIN", "https://datatalks.club")
_PUBLIC_ORIGIN = "https://datatalks.club"
_CLIENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._/-]{0,63}")
_SYNTHETIC_CLIENT = re.compile(
    r"check|inspector|probe|smoke|validation|validator|test|review", re.I
)
CourseSlug = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[a-z0-9_-]+$")]
ModuleNumber = Annotated[int, Field(ge=1, le=999)]
logger = logging.getLogger("dtc.course_mcp")
logger.addHandler(logging.StreamHandler())
logger.setLevel(logging.INFO)
logger.propagate = False


def _client_attribution(ctx: ServerRequestContext) -> tuple[str, str]:
    params = ctx.session.client_params
    raw = params.client_info.name if params else ""
    if not _CLIENT_NAME.fullmatch(raw):
        return "unknown", "unidentified"
    return raw, "checker" if _SYNTHETIC_CLIENT.search(raw) else "client"


def _event(ctx: ServerRequestContext, step: str, **fields: Any) -> None:
    name, client_class = _client_attribution(ctx)
    source = (
        ctx.request.scope["dtc.course_mcp.source"] if isinstance(ctx.request, Request) else "direct"
    )
    logger.info(
        json.dumps(
            {
                "event": "course_mcp",
                "step": step,
                "source": source,
                "client": name,
                "client_class": client_class,
                **fields,
            },
            separators=(",", ":"),
        )
    )


async def _measure(ctx: ServerRequestContext, call_next: CallNext):
    if ctx.method in {"discover", "tools/list"}:
        _event(ctx, "discovery")
    if ctx.method != "tools/call":
        return await call_next(ctx)

    name = (ctx.params or {}).get("name")
    tool = name if isinstance(name, str) and name in TOOLS else "unknown"
    _event(ctx, "tool_requested", tool=tool)
    try:
        result = await call_next(ctx)
    except Exception:
        _event(ctx, "tool_result", tool=tool, outcome="error", course_data_reached=False)
        raise
    fields = result if isinstance(result, dict) else result.model_dump(by_alias=True)
    data = fields.get("structuredContent") or {}
    reached = bool(data.get("course_url") or data.get("courses") or data.get("cohorts"))
    is_error = fields.get("isError", False)
    _event(
        ctx,
        "tool_result",
        tool=tool,
        outcome="error" if is_error else "ok",
        course_data_reached=reached and not is_error,
    )
    return result


@asynccontextmanager
async def _catalogue_client(_server: MCPServer):
    async with httpx2.AsyncClient(base_url=ORIGIN, timeout=8.0) as client:
        yield client


mcp = MCPServer(
    "DataTalks.Club Courses",
    version="1.0.0",
    website_url="https://datatalks.club/courses/",
    instructions=(
        "Use these tools to look up DataTalks.Club courses, cohort dates, syllabus and "
        "enrollment information. Cite the course URL in your answer."
    ),
    middleware=[_measure],
    lifespan=_catalogue_client,
    log_level="WARNING",
)
_READ_ONLY = types.ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)


def _public_urls(data: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for key, value in data.items():
        if key.endswith("_path"):
            result[key.removesuffix("_path") + "_url"] = (
                urljoin(_PUBLIC_ORIGIN, value) if value else None
            )
        elif isinstance(value, dict):
            result[key] = _public_urls(value)
        elif isinstance(value, list):
            result[key] = [_public_urls(item) if isinstance(item, dict) else item for item in value]
        else:
            result[key] = value
    return result


async def _read(ctx: Context, resource: str, **params: str | int) -> dict[str, Any]:
    client: httpx2.AsyncClient = ctx.request_context.lifespan_context
    try:
        response = await client.get(f"/api/mcp/courses/{resource}", params=params)
        if response.status_code == 404 and resource in {"details", "enrollment-faq"}:
            if response.headers.get("content-type", "").startswith("application/json"):
                if response.json().get("error") == "course_not_found":
                    return {
                        "message": "Course not found. Use list_courses for available course slugs."
                    }
        response.raise_for_status()
        return _public_urls(response.json())
    except (httpx2.HTTPError, ValueError, AttributeError):
        # Keep network error text, arguments, and upstream responses out of logs.
        raise ToolError("The DataTalks.Club catalogue is temporarily unavailable.") from None


@mcp.tool(title="List courses", annotations=_READ_ONLY)
async def list_courses(ctx: Context) -> dict[str, Any]:
    """List public DataTalks.Club Zoomcamps and the stable slugs for follow-up tools."""
    return await _read(ctx, "list")


@mcp.tool(title="Get course details", annotations=_READ_ONLY)
async def course_details(
    course: CourseSlug, ctx: Context, module: ModuleNumber | None = None
) -> dict[str, Any]:
    """Get cohort dates, registration information and the syllabus for one course slug.

    Pass a module number to get that module's lesson outline.
    """
    if module is None:
        return await _read(ctx, "details", course=course)
    return await _read(ctx, "details", course=course, module=module)


@mcp.tool(title="List upcoming cohorts", annotations=_READ_ONLY)
async def upcoming_cohorts(ctx: Context) -> dict[str, Any]:
    """List announced future cohorts in start-date order."""
    return await _read(ctx, "schedule")


@mcp.tool(title="Get enrollment FAQs", annotations=_READ_ONLY)
async def enrollment_faq(course: CourseSlug, ctx: Context) -> dict[str, Any]:
    """Get registration options, prerequisites and enrollment FAQs for a course slug."""
    return await _read(ctx, "enrollment-faq", course=course)


_transport = mcp.streamable_http_app(
    json_response=True,
    max_request_body_size=32_768,
    max_sessions=400,
    session_idle_timeout=300,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["mcp.datatalks.club", "127.0.0.1:*", "localhost:*"],
        allowed_origins=["https://mcp.datatalks.club", "http://127.0.0.1:*", "http://localhost:*"],
    ),
)


async def app(scope, receive, send) -> None:
    if scope["type"] != "http":
        await _transport(scope, receive, send)
        return
    path = scope["path"]
    if path == "/health/ready" and scope["method"] in {"GET", "HEAD"}:
        await JSONResponse({"status": "ok"})(scope, receive, send)
        return
    source = ENDPOINTS.get(path)
    if source is None:
        await JSONResponse({"error": "not_found"}, status_code=404)(scope, receive, send)
        return
    # Keep the SDK route and lifespan shared, and read attribution from the original URL.
    scope = {**scope, "path": "/mcp", "raw_path": b"/mcp", "dtc.course_mcp.source": source}
    await _transport(scope, receive, send)
