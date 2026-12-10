"""Project gallery facets: vocabulary, per-course scope, aliases and validation.

One module for every reader and writer of ``ProjectRepoFacet`` (the
management API importer, the ``prepare`` brief builder and the gallery
filters), in the style of :mod:`courses.services.project_titles`: a token
that is not in this vocabulary is never stored.

Facets are ``(key, value)`` rows per repository.  Absence is "unknown";
``none`` is a real answer ("no cloud used"); a boolean fact is a row with
value ``true``.  Two kinds of facts:

* **file** facts (``has_docker``, ``has_iac``, ``iac_tool``, ``has_ci``,
  ``has_tests``, ``languages``, ``agent_config``) are computed by the
  deterministic ``scripts/project_facets_prepare.py`` from a tree-only clone;
  a worker never sets them;
* **readme** facts are read from the README (plus the brief's FILE FACTS
  block) by an agent worker, each with a confidence and a verbatim evidence
  excerpt.

The vocabulary and course scope follow the approved proposal
(project-facets-v1, 2026-12-09), sections 3.1-3.5.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

SCHEMA = "project-facets-v1"
CONFIDENCES = ("high", "medium")
EVIDENCE_MAX_CHARS = 140
FILE_EVIDENCE_PREFIX = "FILE:"
NONE = "none"
TRUE = "true"

# --- course scope ---------------------------------------------------------

#: Scope codes, one per course family kind.
SCOPES = ("de", "ml", "mlops", "llm", "adt", "sma")
SCOPE_LABELS = {
    "de": "Data Engineering",
    "ml": "Machine Learning",
    "mlops": "MLOps",
    "llm": "LLM",
    "adt": "AI Dev Tools",
    "sma": "Stock Markets",
}
#: Course family slug (or slug prefix) -> scope code.  The small AI Hero,
#: Buildcamp and AI Bootcamp cohorts share the LLM scope.
_FAMILY_SCOPE = (
    ("de-zoomcamp", "de"),
    ("data-engineering-zoomcamp", "de"),
    ("dezoomcamp", "de"),
    ("mlops-zoomcamp", "mlops"),
    ("mlopszoomcamp", "mlops"),
    ("ml-zoomcamp", "ml"),
    ("machine-learning-zoomcamp", "ml"),
    ("mlzoomcamp", "ml"),
    ("llm-zoomcamp", "llm"),
    ("llmzoomcamp", "llm"),
    ("ai-hero", "llm"),
    ("buildcamp", "llm"),
    ("ai-bootcamp", "llm"),
    ("ai-dev-tools-zoomcamp", "adt"),
    ("stock-markets-analytics-zoomcamp", "sma"),
    ("sma-zoomcamp", "sma"),
)


def scope_for_family(slug: str) -> str:
    """The scope code of a course family slug, or ``""`` when it has none."""

    slug = (slug or "").strip().lower()
    for prefix, scope in _FAMILY_SCOPE:
        if slug == prefix or slug.startswith(f"{prefix}-"):
            return scope
    return slug if slug in SCOPES else ""


# --- vocabulary -----------------------------------------------------------

FILE = "file"
README = "readme"
DERIVED = "derived"
URL = "url"
BOOL = "bool"


@dataclass(frozen=True)
class FacetKey:
    key: str
    label: str
    values: tuple[str, ...]
    source: str  # file | readme | derived
    multi: bool = True
    scopes: frozenset[str] | None = None  # None: every course
    filter_scopes: frozenset[str] | None = frozenset()  # None: every course; empty: never
    max_values: int = 0  # 0: no cap
    kind: str = "token"  # token | url | bool

    def in_scope(self, scope: str) -> bool:
        return self.scopes is None or scope in self.scopes

    def filter_in(self, scope: str) -> bool:
        if self.filter_scopes is None:
            return True
        return scope in self.filter_scopes


def _scopes(*codes: str) -> frozenset[str]:
    return frozenset(codes)


ALL = None
NEVER: frozenset[str] = frozenset()

DOMAINS = (
    "finance-markets",
    "health-medicine",
    "sports",
    "retail-ecommerce",
    "transport-mobility",
    "energy-climate-environment",
    "education",
    "real-estate-housing",
    "media-entertainment-culture",
    "food-nutrition",
    "agriculture",
    "government-public-data",
    "science-research",
    "jobs-hr",
    "telecom-customer-analytics",
    "security-fraud",
    "developer-productivity",
    "games",
    "social-community",
    "other",
)

_KEYS = (
    # 3.1 universal
    FacetKey(
        "readme_state",
        "README",
        ("full", "thin", "missing"),
        DERIVED,
        multi=False,
        filter_scopes=NEVER,
    ),
    FacetKey(
        "repo_kind",
        "Repository kind",
        ("project", "coursework", "empty"),
        README,
        multi=False,
        filter_scopes=NEVER,
    ),
    FacetKey(
        "cloud",
        "Cloud",
        ("gcp", "aws", "azure", "other-cloud", NONE),
        README,
        filter_scopes=ALL,
    ),
    FacetKey(
        "deployment",
        "Deployment",
        ("live", "deployable", "local-only", "unknown"),
        README,
        multi=False,
        filter_scopes=ALL,
    ),
    FacetKey("live_url", "Live demo URL", (), README, multi=False, kind=URL),
    FacetKey(
        "hosting",
        "Hosting",
        (
            "aws",
            "gcp",
            "azure",
            "render",
            "railway",
            "fly-io",
            "heroku",
            "vercel",
            "netlify",
            "modal",
            "hugging-face-spaces",
            "streamlit-cloud",
            "github-pages",
            "vps",
            "other",
        ),
        README,
    ),
    FacetKey("domain", "Domain", DOMAINS, README, multi=False, filter_scopes=ALL),
    FacetKey(
        "app_type",
        "Project type",
        (
            "dashboard",
            "web-app",
            "api",
            "cli",
            "notebook",
            "batch-pipeline",
            "streaming-pipeline",
            "bot-agent",
            "library",
        ),
        README,
        max_values=3,
        filter_scopes=ALL,
    ),
    FacetKey("has_docker", "Docker", (TRUE,), FILE, multi=False, kind=BOOL),
    FacetKey("has_iac", "Infrastructure as code", (TRUE,), FILE, multi=False, kind=BOOL),
    FacetKey(
        "iac_tool",
        "IaC tool",
        ("terraform", "pulumi", "cloudformation", "other"),
        FILE,
    ),
    FacetKey("has_ci", "CI", (TRUE,), FILE, multi=False, kind=BOOL),
    FacetKey("has_tests", "Tests", (TRUE,), FILE, multi=False, kind=BOOL),
    FacetKey(
        "languages",
        "Language",
        (
            "python",
            "javascript",
            "typescript",
            "sql",
            "go",
            "java",
            "rust",
            "r",
            "scala",
            "shell",
            "other",
        ),
        FILE,
        max_values=2,
        filter_scopes=_scopes("adt"),
    ),
    FacetKey(
        "llm_provider",
        "LLM provider",
        (
            "openai",
            "anthropic",
            "google-gemini",
            "groq",
            "ollama-local",
            "mistral",
            "openrouter",
            "huggingface",
            "azure-openai",
            "other",
            NONE,
        ),
        README,
        scopes=_scopes("llm", "adt"),
        filter_scopes=_scopes("llm", "adt"),
    ),
    # 3.2 course-specific
    FacetKey(
        "orchestrator",
        "Orchestrator",
        (
            "airflow",
            "kestra",
            "prefect",
            "dagster",
            "mage",
            "bruin",
            "dbt-cloud",
            "cron-script",
            "other",
            NONE,
        ),
        README,
        scopes=_scopes("de", "mlops"),
        filter_scopes=_scopes("de", "mlops"),
    ),
    FacetKey(
        "warehouse",
        "Warehouse",
        (
            "bigquery",
            "snowflake",
            "redshift",
            "postgres",
            "clickhouse",
            "duckdb",
            "databricks",
            "synapse",
            "athena",
            "other",
            NONE,
        ),
        README,
        scopes=_scopes("de"),
        filter_scopes=_scopes("de"),
    ),
    FacetKey(
        "transformation",
        "Transformation",
        ("dbt", "spark", "flink", "sql", "python-pandas", "dataflow", "other"),
        README,
        scopes=_scopes("de"),
    ),
    FacetKey(
        "ingestion_mode",
        "Ingestion",
        ("batch", "streaming", "both"),
        README,
        multi=False,
        scopes=_scopes("de"),
    ),
    FacetKey(
        "bi_tool",
        "BI tool",
        (
            "looker-studio",
            "metabase",
            "power-bi",
            "tableau",
            "streamlit",
            "superset",
            "grafana",
            "other",
            NONE,
        ),
        README,
        scopes=_scopes("de", "sma"),
        filter_scopes=_scopes("de"),
    ),
    FacetKey(
        "ml_task",
        "ML task",
        (
            "classification",
            "regression",
            "forecasting",
            "clustering",
            "image",
            "nlp",
            "recommender",
            "anomaly",
            "reinforcement",
            "other",
        ),
        README,
        scopes=_scopes("ml", "mlops", "sma"),
        filter_scopes=_scopes("ml", "mlops", "sma"),
    ),
    FacetKey(
        "ml_framework",
        "ML framework",
        (
            "scikit-learn",
            "xgboost",
            "lightgbm",
            "catboost",
            "tensorflow-keras",
            "pytorch",
            "statsmodels",
            "other",
        ),
        README,
        scopes=_scopes("ml", "mlops", "sma"),
        filter_scopes=_scopes("ml", "mlops", "sma"),
    ),
    FacetKey(
        "serving",
        "Serving",
        (
            "flask",
            "fastapi",
            "streamlit",
            "gradio",
            "bentoml",
            "aws-lambda",
            "kubernetes",
            "sagemaker",
            "batch-only",
            NONE,
        ),
        README,
        scopes=_scopes("ml", "mlops", "llm"),
        filter_scopes=_scopes("ml", "mlops"),
    ),
    FacetKey(
        "experiment_tracking",
        "Experiment tracking",
        ("mlflow", "wandb", "neptune", "tensorboard", NONE),
        README,
        scopes=_scopes("ml", "mlops"),
        filter_scopes=_scopes("ml", "mlops"),
    ),
    FacetKey(
        "monitoring",
        "Monitoring",
        (
            "evidently",
            "grafana",
            "prometheus",
            "whylogs",
            "arize-phoenix",
            "cloudwatch",
            "other",
            NONE,
        ),
        README,
        scopes=_scopes("mlops", "llm"),
        filter_scopes=_scopes("mlops"),
    ),
    FacetKey(
        "vector_store",
        "Vector store",
        (
            "qdrant",
            "elasticsearch",
            "pgvector",
            "chroma",
            "faiss",
            "lancedb",
            "milvus",
            "pinecone",
            "weaviate",
            "minsearch",
            "duckdb",
            "sqlite",
            "other",
            NONE,
        ),
        README,
        scopes=_scopes("llm"),
        filter_scopes=_scopes("llm"),
    ),
    FacetKey(
        "retrieval",
        "Retrieval",
        ("lexical", "dense", "hybrid", "rerank", NONE),
        README,
        scopes=_scopes("llm"),
        filter_scopes=_scopes("llm"),
    ),
    FacetKey(
        "llm_evaluation",
        "Evaluation",
        ("retrieval-metrics", "llm-as-judge", "human", NONE),
        README,
        scopes=_scopes("llm"),
        filter_scopes=_scopes("llm"),
    ),
    FacetKey(
        "agentic",
        "Agentic",
        (TRUE,),
        README,
        multi=False,
        kind=BOOL,
        scopes=_scopes("llm", "adt"),
    ),
    FacetKey(
        "ai_tools",
        "AI tools",
        (
            "claude-code",
            "cursor",
            "github-copilot",
            "codex",
            "gemini-cli",
            "antigravity",
            "windsurf",
            "opencode",
            "lovable",
            "bolt",
            "kiro",
            "chatgpt",
            "other",
        ),
        README,
        scopes=_scopes("adt"),
        filter_scopes=_scopes("adt"),
    ),
    FacetKey(
        "agent_config",
        "Agent config",
        (TRUE,),
        FILE,
        multi=False,
        kind=BOOL,
        scopes=_scopes("adt"),
        filter_scopes=_scopes("adt"),
    ),
    FacetKey(
        "web_stack",
        "Web stack",
        (
            "react",
            "next",
            "vue",
            "svelte",
            "fastapi",
            "django",
            "flask",
            "express",
            "node",
            "spring",
            "rails",
            "other",
        ),
        README,
        scopes=_scopes("adt"),
        filter_scopes=_scopes("adt"),
    ),
    FacetKey(
        "asset_class",
        "Asset class",
        ("equities", "etf", "crypto", "forex", "commodities", "macro", "multi"),
        README,
        scopes=_scopes("sma"),
        filter_scopes=_scopes("sma"),
    ),
    FacetKey(
        "sma_task",
        "Analysis",
        (
            "price-forecast",
            "trading-strategy-backtest",
            "portfolio",
            "sentiment",
            "screening",
            "descriptive",
        ),
        README,
        scopes=_scopes("sma"),
        filter_scopes=_scopes("sma"),
    ),
    FacetKey(
        "market_data",
        "Market data",
        (
            "yfinance",
            "fred",
            "alpha-vantage",
            "binance",
            "ccxt",
            "kaggle",
            "bloomberg",
            "other",
        ),
        README,
        scopes=_scopes("sma"),
    ),
)

KEYS: dict[str, FacetKey] = {spec.key: spec for spec in _KEYS}
FILE_KEYS = frozenset(key for key, spec in KEYS.items() if spec.source == FILE)
#: The practice facets the gallery offers as one "Practices" select.
PRACTICE_KEYS = ("has_docker", "has_iac", "has_ci", "has_tests")
KEY_MAX_CHARS = 24
VALUE_MAX_CHARS = 60
#: A facet is offered as a filter only when this share of in-scope repos has it.
FILTER_MIN_COVERAGE = 0.25


def keys_in_scope(scope: str) -> list[str]:
    return [key for key, spec in KEYS.items() if spec.in_scope(scope)]


def readme_keys_in_scope(scope: str) -> list[str]:
    """Keys a worker fills for ``scope`` (everything but file and derived keys)."""

    return [key for key in keys_in_scope(scope) if KEYS[key].source == README]


# --- aliases (3.4) --------------------------------------------------------

#: key -> alias -> canonical token.  Matched case-insensitively after
#: trimming; ``_GLOBAL_ALIASES`` apply to every key that has the canonical
#: token in its vocabulary.
_GLOBAL_ALIASES: dict[str, str] = {
    "bq": "bigquery",
    "big query": "bigquery",
    "google bigquery": "bigquery",
    "gbq": "bigquery",
    "data-studio": "looker-studio",
    "data studio": "looker-studio",
    "google data studio": "looker-studio",
    "google looker studio": "looker-studio",
    "lookerstudio": "looker-studio",
    "looker studio": "looker-studio",
    "postgresql": "postgres",
    "psql": "postgres",
    "pg": "postgres",
    "powerbi": "power-bi",
    "power bi": "power-bi",
    "pbi": "power-bi",
    "sklearn": "scikit-learn",
    "scikit learn": "scikit-learn",
    "tensorflow": "tensorflow-keras",
    "keras": "tensorflow-keras",
    "tf": "tensorflow-keras",
    "tflite": "tensorflow-keras",
    "tensorflow-lite": "tensorflow-keras",
    "chromadb": "chroma",
    "fly.io": "fly-io",
    "flyio": "fly-io",
    "streamlit community cloud": "streamlit-cloud",
    "hf spaces": "hugging-face-spaces",
    "claude code": "claude-code",
    "claude-code cli": "claude-code",
    "cursor ide": "cursor",
    "gpt-4o": "openai",
    "chatgpt api": "openai",
    "openai api": "openai",
    "gemini": "google-gemini",
    "google genai": "google-gemini",
    "vertex ai gemini": "google-gemini",
    "elastic": "elasticsearch",
    # Owner decision 2026-12-09: OpenSearch is not grouped with Elasticsearch.
    "opensearch": "other",
}
_KEY_ALIASES: dict[str, dict[str, str]] = {
    "cloud": {
        "google cloud": "gcp",
        "google cloud platform": "gcp",
        "gcs": "gcp",
        "bigquery": "gcp",
        "amazon web services": "aws",
        "s3": "aws",
        "ec2": "aws",
        "ecr": "aws",
        "sagemaker": "aws",
        "redshift": "aws",
        "athena": "aws",
        "elastic beanstalk": "aws",
        "microsoft azure": "azure",
        "azure ml": "azure",
        "azure-openai": "azure",
    },
    "serving": {"lambda": "aws-lambda"},
}
#: Service words whose presence in the brief backs a cloud claim (6.1).
CLOUD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "gcp": (
        "gcp",
        "google cloud",
        "gcs",
        "bigquery",
        "cloud run",
        "cloud storage",
        "vertex",
        "dataproc",
        "cloud function",
        "gke",
        "compute engine",
        "google",
    ),
    "aws": (
        "aws",
        "amazon web services",
        "s3",
        "ec2",
        "ecr",
        "ecs",
        "eks",
        "lambda",
        "sagemaker",
        "redshift",
        "athena",
        "elastic beanstalk",
        "kinesis",
        "glue",
        "cloudwatch",
        "aws-actions",
    ),
    "azure": ("azure", "microsoft azure", "synapse", "blob storage"),
}


def normalize_value(key: str, raw: Any, context_text: str = "") -> str | None:
    """The canonical token for ``raw`` under ``key``, or ``None`` when unknown.

    ``context_text`` (the brief) decides plain ``looker``: Looker Studio only
    when the brief links lookerstudio/datastudio, otherwise ``other``.
    """

    spec = KEYS.get(key)
    if spec is None:
        return None
    if spec.kind == BOOL:
        if raw is True or (isinstance(raw, str) and raw.strip().lower() == TRUE):
            return TRUE
        return None
    if not isinstance(raw, str):
        return None
    token = " ".join(raw.strip().lower().split())
    if not token:
        return None
    if spec.kind == URL:
        return raw.strip()
    if token in spec.values:
        return token
    if key == "bi_tool" and token == "looker":
        text = context_text.lower()
        linked = "lookerstudio.google.com" in text or "datastudio.google.com" in text
        return "looker-studio" if linked else "other"
    if token.endswith(".streamlit.app") and "streamlit-cloud" in spec.values:
        return "streamlit-cloud"
    if token.endswith(".hf.space") and "hugging-face-spaces" in spec.values:
        return "hugging-face-spaces"
    for table in (_KEY_ALIASES.get(key, {}), _GLOBAL_ALIASES):
        canonical = table.get(token) or table.get(token.replace("_", "-"))
        if canonical and canonical in spec.values:
            return canonical
    hyphenated = re.sub(r"[\s_]+", "-", token)
    if hyphenated in spec.values:
        return hyphenated
    return None


# --- validation (6.1) -----------------------------------------------------

RECORD_KEYS = frozenset(
    {
        "repo",
        "schema",
        "course",
        "readme_state",
        "repo_kind",
        "facets",
        "confidence",
        "evidence",
        "unknown",
        "file_facets",
        "brief",
        "evidence_checked",
        "brief_sha256",
    }
)
#: ``evidence_checked`` values: the server checked evidence against the brief
#: sent with the record, or the CLI checked it against the local brief (the
#: edge caps request bodies at 8 KB, so a brief cannot always travel).
EVIDENCE_CHECKED_SERVER = "server"
EVIDENCE_CHECKED_CLIENT = "client"
_SHA256_PREFIX = re.compile(r"[0-9a-f]{16,64}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PLACEHOLDER_URL = re.compile(
    r"localhost|127\.0\.0\.1|0\.0\.0\.0|example\.(com|org)|your[-_]|<|>|\{|\}|placeholder|xxx",
    re.I,
)


_LOCAL_HOST = re.compile(
    r"(^|\.)localhost$|^0\.0\.0\.0$|^::1$|"
    r"(^|[.-])(127|10)(\.|-)\d+(\.|-)\d+(\.|-)\d+([.-]|$)|"
    r"(^|[.-])192(\.|-)168(\.|-)\d+(\.|-)\d+([.-]|$)|"
    r"(^|[.-])172(\.|-)(1[6-9]|2\d|3[01])(\.|-)\d+(\.|-)\d+([.-]|$)"
)


def is_local_url(url: str) -> bool:
    """A URL that only works on the author's machine or private network (spec rule 9).

    localhost, 127.x, 0.0.0.0, ::1 and private ranges, also when wrapped in a
    wildcard-DNS host such as ``127.0.0.1.nip.io``.  Such a project is
    ``deployment=local-only`` with no ``live_url``.
    """

    try:
        host = (urlsplit(url.strip()).hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and _LOCAL_HOST.search(host) is not None


def _collapse(text: str) -> str:
    return " ".join((text or "").split())


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text) is not None


def clean_evidence(evidence: str, owner: str) -> str:
    """``evidence`` with the privacy filter applied: ``""`` when it carries an
    email address or the repository owner's handle."""

    evidence = _collapse(evidence)
    if _EMAIL.search(evidence):
        return ""
    if owner and len(owner) >= 3 and owner.lower() in evidence.lower():
        return ""
    return evidence


@dataclass
class FacetFact:
    key: str
    value: str
    confidence: str
    evidence: str

    def as_tuple(self) -> tuple[str, str, str, str]:
        return (self.key, self.value, self.confidence, self.evidence)


@dataclass
class ValidatedRecord:
    repo: str
    scope: str
    facts: list[FacetFact]
    warnings: list[str]
    evidence_checked: str = EVIDENCE_CHECKED_SERVER
    brief_sha256: str = ""


class FacetRecordError(ValueError):
    """A record the validator refuses; ``problems`` lists every reason."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _values_of(spec: FacetKey, raw: Any) -> list[Any] | None:
    if spec.multi:
        if isinstance(raw, str):
            return [raw]
        return raw if isinstance(raw, list) else None
    if isinstance(raw, list):
        return raw if len(raw) == 1 else None
    return [raw]


def validate_record(record: Any, *, course_scope: str = "") -> ValidatedRecord:
    """Validate one worker record (5.4) merged with its file facets and brief.

    ``course_scope`` is the scope of the repository's course as the database
    knows it; when given, the record's ``course`` must match.  Raises
    :class:`FacetRecordError` with every problem; returns the canonical facts
    otherwise (privacy-filtered evidence, aliases normalised).
    """

    problems: list[str] = []
    if not isinstance(record, dict):
        raise FacetRecordError(["record_not_object"])
    unknown_fields = sorted(set(record) - RECORD_KEYS)
    if unknown_fields:
        problems.append("unknown_fields:" + ",".join(unknown_fields))
    repo = record.get("repo")
    if not isinstance(repo, str) or "/" not in repo:
        raise FacetRecordError([*problems, "repo_missing"])
    owner = repo.split("/", 1)[0]
    if record.get("schema") != SCHEMA:
        problems.append("schema_not_" + SCHEMA)
    scope = str(record.get("course") or "")
    if scope not in SCOPES:
        problems.append("course_not_a_scope")
    elif course_scope and scope != course_scope:
        problems.append(f"course_mismatch:{scope}!={course_scope}")
    readme_state = record.get("readme_state")
    if readme_state not in KEYS["readme_state"].values:
        problems.append("readme_state_invalid")
    brief = record.get("brief")
    if brief is not None and not isinstance(brief, str):
        problems.append("brief_not_string")
        brief = None
    brief_text = _collapse(brief or "")
    brief_lower = brief_text.lower()
    checked = record.get("evidence_checked")
    brief_sha256 = str(record.get("brief_sha256") or "")
    client_checked = checked == EVIDENCE_CHECKED_CLIENT and not brief_text
    if checked not in (None, EVIDENCE_CHECKED_CLIENT):
        problems.append("evidence_checked_invalid")
    if checked == EVIDENCE_CHECKED_CLIENT and not _SHA256_PREFIX.fullmatch(brief_sha256):
        problems.append("brief_sha256_missing_or_invalid")

    facets = record.get("facets") or {}
    confidence = record.get("confidence") or {}
    evidence = record.get("evidence") or {}
    unknown = record.get("unknown") or []
    file_facets = record.get("file_facets") or {}
    for name, value in (
        ("facets", facets),
        ("confidence", confidence),
        ("evidence", evidence),
        ("file_facets", file_facets),
    ):
        if not isinstance(value, dict):
            problems.append(f"{name}_not_object")
    if not isinstance(unknown, list):
        problems.append("unknown_not_list")
        unknown = []
    if problems:
        raise FacetRecordError(problems)

    facts: list[FacetFact] = []
    warnings: list[str] = []
    facts.append(FacetFact("readme_state", str(readme_state), "high", ""))
    repo_kind = record.get("repo_kind")
    if repo_kind is not None:
        if repo_kind in KEYS["repo_kind"].values:
            facts.append(FacetFact("repo_kind", repo_kind, "high", ""))
        else:
            problems.append("repo_kind_invalid")

    # README facts: scope, vocabulary, none rule, confidence and evidence.
    for key, raw in facets.items():
        spec = KEYS.get(key)
        if spec is None:
            problems.append(f"unknown_key:{key}")
            continue
        if spec.source == FILE:
            warnings.append(f"file_key_ignored:{key}")
            continue
        if spec.source == DERIVED or key == "repo_kind":
            problems.append(f"not_a_facet_key:{key}")
            continue
        if not spec.in_scope(scope):
            problems.append(f"out_of_scope:{key}")
            continue
        if raw is None:
            continue
        values = _values_of(spec, raw)
        if values is None:
            problems.append(f"{key}:{'list' if spec.multi else 'single value'}_expected")
            continue
        canonical: list[str] = []
        for value in values:
            token = normalize_value(key, value, brief_text)
            if token is None:
                problems.append(f"{key}:not_in_vocabulary:{str(value)[:40]}")
                continue
            if token not in canonical:
                canonical.append(token)
        if not canonical:
            continue
        if spec.max_values and len(canonical) > spec.max_values:
            problems.append(f"{key}:more_than_{spec.max_values}_values")
        if NONE in canonical and len(canonical) > 1:
            problems.append(f"{key}:none_with_values")
        if NONE in canonical and readme_state != "full":
            problems.append(f"{key}:none_needs_full_readme")
        level = confidence.get(key)
        if level not in CONFIDENCES:
            problems.append(f"{key}:confidence_missing_or_invalid")
        excerpt = evidence.get(key)
        if not isinstance(excerpt, str) or not excerpt.strip():
            problems.append(f"{key}:evidence_missing")
            continue
        excerpt = _collapse(excerpt)
        if len(excerpt) > EVIDENCE_MAX_CHARS:
            problems.append(f"{key}:evidence_longer_than_{EVIDENCE_MAX_CHARS}")
        is_file = excerpt.startswith(FILE_EVIDENCE_PREFIX)
        if not is_file:
            quoted = excerpt.removeprefix("README:").strip()
            if client_checked:
                pass  # the CLI checked it verbatim against the local brief
            elif not brief_text:
                problems.append(f"{key}:evidence_unverifiable_without_brief")
            elif quoted not in brief_text:
                problems.append(f"{key}:evidence_not_verbatim")
        if spec.kind == URL:
            url = canonical[0]
            if is_local_url(url):
                problems.append("live_url:local_address_use_deployment_local_only")
            elif not _valid_live_url(url):
                problems.append("live_url:not_a_public_https_url")
            elif brief_text and url.rstrip("/") not in brief_text:
                problems.append("live_url:not_in_readme")
        if key == "cloud":
            for value in canonical:
                # The brief carries the FILE FACTS line (Terraform providers,
                # cloud workflow steps), so one keyword search covers both.
                haystack = f"{brief_lower} {excerpt.lower()}"
                if (
                    value in CLOUD_KEYWORDS
                    and not client_checked
                    and not any(_has_word(haystack, word) for word in CLOUD_KEYWORDS[value])
                ):
                    problems.append(f"cloud:{value}_without_service_keyword")
        cleaned = clean_evidence(excerpt, owner)
        for value in canonical:
            facts.append(FacetFact(key, value, str(level or "medium"), cleaned[:200]))

    keys_set = {fact.key for fact in facts}
    deployment = next((fact.value for fact in facts if fact.key == "deployment"), "")
    if deployment == "live" and "live_url" not in keys_set:
        problems.append("deployment:live_needs_live_url")
    if "live_url" in keys_set and deployment != "live":
        problems.append("live_url:needs_deployment_live")
    for key in unknown:
        spec = KEYS.get(key) if isinstance(key, str) else None
        if spec is None or not spec.in_scope(scope):
            problems.append(f"unknown_lists_bad_key:{key}")
        elif key in keys_set:
            problems.append(f"unknown_and_filled:{key}")
    optional = {"live_url", "hosting"}
    for key in readme_keys_in_scope(scope):
        if key in optional or key == "repo_kind":
            continue
        if key not in keys_set and key not in unknown and key not in facets:
            warnings.append(f"key_not_answered:{key}")

    # File facts come from the prepare script; validate the vocabulary only.
    for key, raw in file_facets.items():
        spec = KEYS.get(key)
        if spec is None or spec.source != FILE:
            problems.append(f"file_facets:not_a_file_key:{key}")
            continue
        if not spec.in_scope(scope):
            continue
        if raw in (None, False, [], ""):
            continue
        values = raw if isinstance(raw, list) else [raw]
        for value in values:
            token = normalize_value(key, value)
            if token is None:
                problems.append(f"file_facets:{key}:not_in_vocabulary:{str(value)[:40]}")
                continue
            facts.append(FacetFact(key, token, "high", f"{FILE_EVIDENCE_PREFIX} {key}"))

    if problems:
        raise FacetRecordError(problems)
    unique: dict[tuple[str, str], FacetFact] = {}
    for fact in facts:
        unique.setdefault((fact.key, fact.value), fact)
    return ValidatedRecord(
        repo=repo,
        scope=scope,
        facts=list(unique.values()),
        warnings=warnings,
        evidence_checked=EVIDENCE_CHECKED_CLIENT if client_checked else EVIDENCE_CHECKED_SERVER,
        brief_sha256=brief_sha256 if client_checked else "",
    )


def _valid_live_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname or "." not in parsed.hostname:
        return False
    if _PLACEHOLDER_URL.search(url):
        return False
    return not any(character.isspace() for character in url)


# --- vocabulary export ----------------------------------------------------


def vocabulary(scope: str = "") -> dict[str, Any]:
    """The vocabulary document (``project-facets-v1.json``) a worker reads."""

    keys = []
    for key, spec in KEYS.items():
        if scope and not spec.in_scope(scope):
            continue
        keys.append(
            {
                "key": key,
                "label": spec.label,
                "source": spec.source,
                "kind": spec.kind,
                "multi": spec.multi,
                "max_values": spec.max_values,
                "values": list(spec.values),
                "scopes": sorted(spec.scopes) if spec.scopes is not None else list(SCOPES),
                "filter_scopes": (
                    list(SCOPES) if spec.filter_scopes is None else sorted(spec.filter_scopes)
                ),
            }
        )
    aliases = {
        key: {
            alias: canonical
            for alias, canonical in {**_GLOBAL_ALIASES, **_KEY_ALIASES.get(key, {})}.items()
            if canonical in spec.values
        }
        for key, spec in KEYS.items()
        if (not scope or spec.in_scope(scope)) and spec.kind == "token"
    }
    return {
        "schema": SCHEMA,
        "scope": scope or None,
        "scopes": {code: SCOPE_LABELS[code] for code in SCOPES},
        "keys": keys,
        "aliases": {key: table for key, table in aliases.items() if table},
        "confidences": list(CONFIDENCES),
        "evidence_max_chars": EVIDENCE_MAX_CHARS,
    }


# --- display --------------------------------------------------------------

_VALUE_LABELS = {
    "gcp": "GCP",
    "aws": "AWS",
    "azure": "Azure",
    "other-cloud": "Other cloud",
    "live": "Live demo",
    "web-app": "Web app",
    "api": "API",
    "cli": "CLI",
    "bot-agent": "Bot / agent",
    "batch-pipeline": "Batch pipeline",
    "streaming-pipeline": "Streaming pipeline",
    "bigquery": "BigQuery",
    "postgres": "Postgres",
    "duckdb": "DuckDB",
    "clickhouse": "ClickHouse",
    "looker-studio": "Looker Studio",
    "power-bi": "Power BI",
    "dbt-cloud": "dbt Cloud",
    "dbt": "dbt",
    "scikit-learn": "scikit-learn",
    "xgboost": "XGBoost",
    "lightgbm": "LightGBM",
    "catboost": "CatBoost",
    "tensorflow-keras": "TensorFlow / Keras",
    "pytorch": "PyTorch",
    "fastapi": "FastAPI",
    "mlflow": "MLflow",
    "wandb": "W&B",
    "pgvector": "pgvector",
    "minsearch": "minsearch",
    "faiss": "FAISS",
    "lancedb": "LanceDB",
    "openai": "OpenAI",
    "google-gemini": "Gemini",
    "ollama-local": "Ollama",
    "openrouter": "OpenRouter",
    "huggingface": "Hugging Face",
    "azure-openai": "Azure OpenAI",
    "claude-code": "Claude Code",
    "github-copilot": "GitHub Copilot",
    "gemini-cli": "Gemini CLI",
    "opencode": "OpenCode",
    "chatgpt": "ChatGPT",
    "llm-as-judge": "LLM as judge",
    "retrieval-metrics": "Retrieval metrics",
    "aws-lambda": "AWS Lambda",
    "sagemaker": "SageMaker",
    "has_docker": "Docker",
    "has_iac": "Infrastructure as code",
    "has_ci": "CI",
    "has_tests": "Tests",
    "etf": "ETF",
    "sql": "SQL",
    "javascript": "JavaScript",
    "typescript": "TypeScript",
    "next": "Next.js",
    "node": "Node.js",
    "yfinance": "yfinance",
    "fred": "FRED",
    "telecom-customer-analytics": "Telecom / customers",
    "trading-strategy-backtest": "Strategy backtest",
}


def value_label(value: str) -> str:
    """A human label for a canonical token."""

    if value in _VALUE_LABELS:
        return _VALUE_LABELS[value]
    return value.replace("-", " ").capitalize()


#: Card chips: facet keys in display order (cloud first, then course stack).
CHIP_KEYS = (
    "cloud",
    "warehouse",
    "orchestrator",
    "experiment_tracking",
    "vector_store",
    "ai_tools",
    "ml_framework",
    "llm_provider",
)
