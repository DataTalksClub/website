"""The Agent Evaluation Tool Finder at ``/tools/agent-evaluation-tool-finder/``.

The visitor ticks the criteria their agent setup needs and the list narrows
to the tools whose vendor documentation states every one of them.  The whole
list is rendered here, on the server, in the order the content repository
authors it; the filtering is a browser enhancement over that markup
(``core/static/core/agent_eval_tool_finder.js``), and the ticked criteria
live in the query string so a link can open the finder with them set.

The tool database is one synced row (``content.sync_parsers.tool_finder``).
The criteria vocabulary is the page's own filter grammar and lives here: each
criterion is one token, a tool carries the tokens its documentation states,
and a tool matches when it carries every ticked token.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_safe

from content import catalogue

PUBLIC_PATH = "/tools/agent-evaluation-tool-finder/"
CANONICAL_URL = f"https://datatalks.club{PUBLIC_PATH}"
LONG_READ_PATH = "/blog/open-source-free-ai-agent-evaluation-tools.html"
CAMPAIGN_QUERY = "utm_source=datatalks&utm_medium=tool&utm_campaign=agent-eval-finder"
BUILDCAMP_URL = f"https://aishippinglabs.com/courses/ai-buildcamp?{CAMPAIGN_QUERY}"


@dataclass(frozen=True)
class Criterion:
    """One filter token: its query value and the words that name it."""

    token: str
    #: The control's label.
    label: str
    #: The short name a matching card shows ("Custom metrics").
    met: str
    #: What a near-miss card says when this is the one criterion it lacks.
    unmet: str


@dataclass(frozen=True)
class Choice:
    """A pick-one group: "Any" plus the listed criteria, one query key."""

    key: str
    legend: str
    criteria: tuple[Criterion, ...]


OPEN_SOURCE = Criterion("open-source", "Open source", "Open source", "Not open source")
HOSTED = Criterion("hosted", "Hosted", "Hosted", "No hosted version")
LIBRARY = Criterion("library", "Library", "Library", "Not a code library")
PLATFORM = Criterion("platform", "Platform", "Platform with a UI", "No UI")

#: The pick-one groups, in page order.
CHOICES = (
    Choice("deployment", "Open source (self-hosted) or hosted platform", (OPEN_SOURCE, HOSTED)),
    Choice(
        "interface",
        "Library I call from code, or a platform with a UI",
        (LIBRARY, PLATFORM),
    ),
)

FULLY_FREE = Criterion(
    "fully-free",
    "Fully free, not a free tier of a paid platform",
    "Fully free",
    "Free tier of a paid platform",
)
#: The tick-any criteria, in page order; they share the ``criteria`` query key.
CHECKS = (
    FULLY_FREE,
    Criterion(
        "custom-metrics",
        "Custom metrics and evaluators",
        "Custom metrics",
        "No custom metrics",
    ),
    Criterion(
        "test-dataset",
        "Runs evals against my own test dataset",
        "Own test dataset",
        "No test dataset runs",
    ),
    Criterion(
        "api-access",
        "API access (programmatic, CI-friendly)",
        "API access",
        "No API access",
    ),
    Criterion(
        "tool-calling",
        "Tool-calling accuracy measurement",
        "Tool-calling accuracy",
        "No tool-calling accuracy metric",
    ),
    Criterion(
        "ab-testing",
        "A/B testing of agent or prompt versions",
        "A/B testing",
        "No A/B testing",
    ),
    Criterion(
        "built-in-scoring",
        "Built-in behavior scoring (LLM-as-judge and ready metrics)",
        "Built-in scoring",
        "No built-in scoring",
    ),
)
CHECKS_KEY = "criteria"
#: Every query key the page's script reads, and so the route's reviewed query
#: grammar (``core.cache_policy.QUERY_ALLOWLISTS``).
QUERY_KEYS = frozenset({*(choice.key for choice in CHOICES), CHECKS_KEY})

#: Which record field states each flag criterion (``content.sync_parsers.tool_finder``).
_FLAG_FIELDS = {
    "custom-metrics": "custom_metrics",
    "test-dataset": "test_dataset",
    "api-access": "api_access",
    "tool-calling": "tool_calling",
    "ab-testing": "ab_testing",
    "built-in-scoring": "builtin_scoring",
}
_FACET_FIELDS = {
    "open-source": ("deployment", "open_source"),
    "hosted": ("deployment", "hosted"),
    "library": ("interface", "library"),
    "platform": ("interface", "platform"),
}
_ALL_CRITERIA = (*(c for choice in CHOICES for c in choice.criteria), *CHECKS)


def tool_tokens(tool: dict[str, Any], *, hosted: bool = False) -> tuple[str, ...]:
    """The criterion tokens a tool's record states, in page order.

    ``hosted`` answers for the tool's hosted form: an open-source tool can be
    fully free to self-host while its vendor's cloud is a free tier of a paid
    platform, so "hosted and fully free" must not match it.
    """

    pricing = tool["hosted_pricing"] if hosted else tool["pricing"]
    stated: list[str] = []
    for criterion in _ALL_CRITERIA:
        token = criterion.token
        if token in _FACET_FIELDS:
            group, facet = _FACET_FIELDS[token]
            held = bool(tool[group][facet])
        elif token == FULLY_FREE.token:
            held = pricing == "fully free"
        else:
            held = bool(tool[_FLAG_FIELDS[token]])
        if held:
            stated.append(token)
    return tuple(stated)


def _tool_card(tool: dict[str, Any]) -> dict[str, Any]:
    tokens = tool_tokens(tool)
    verified = date.fromisoformat(tool["verified_on"])
    # The capability words a card lists read without the pricing token: the
    # card's facts line states the pricing in the vendor's own terms.
    capabilities = [c for c in CHECKS if c is not FULLY_FREE]
    return {
        **tool,
        "tokens": " ".join(tokens),
        "tokens_hosted": " ".join(tool_tokens(tool, hosted=True)),
        "facts": [c.met for choice in CHOICES for c in choice.criteria if c.token in tokens],
        "pricing_label": "Fully free" if FULLY_FREE.token in tokens else "Free tier",
        "documented": [c.met for c in capabilities if c.token in tokens],
        "not_stated": [c.met for c in capabilities if c.token not in tokens],
        "verified_label": f"{verified.day} {verified:%B %Y}",
    }


def _query_is_in_vocabulary(request: HttpRequest) -> bool:
    """Whether every filter value the request carries is one the page offers."""

    for choice in CHOICES:
        values = request.GET.getlist(choice.key)
        if values and (len(values) > 1 or values[0] not in {c.token for c in choice.criteria}):
            return False
    checks = request.GET.getlist(CHECKS_KEY)
    if not checks:
        return True
    tokens = checks[0].split(",")
    known = {c.token for c in CHECKS}
    return len(checks) == 1 and len(set(tokens)) == len(tokens) and set(tokens) <= known


@require_safe
def agent_eval_tool_finder(request: HttpRequest) -> HttpResponse:
    record = catalogue.agent_eval_tool_finder()
    if record is None:
        raise Http404("The tool finder is unavailable.")
    if not _query_is_in_vocabulary(request):
        # The filter state is a shared cache key.  The script ignores a value
        # it does not know, so the page is the same 200 for any text: only the
        # page's own vocabulary may address a stored copy.
        request.private_response_required = True  # type: ignore[attr-defined]
    tools = [_tool_card(tool) for tool in record["tools"]]
    oldest = min(date.fromisoformat(tool["verified_on"]) for tool in record["tools"])
    course_path = reverse("course_family", args=["llm-zoomcamp"])
    return render(
        request,
        "core/agent_eval_tool_finder.html",
        {
            "canonical_url": CANONICAL_URL,
            "finder": record,
            "tools": tools,
            "choices": CHOICES,
            "checks": CHECKS,
            "checks_key": CHECKS_KEY,
            "verified_month": f"{oldest:%B %Y}",
            "long_read_path": LONG_READ_PATH,
            "course_cta_url": f"{course_path}?{CAMPAIGN_QUERY}",
            "buildcamp_url": BUILDCAMP_URL,
            "hide_academy_cta": True,
            "hide_tour_cta": True,
        },
    )
