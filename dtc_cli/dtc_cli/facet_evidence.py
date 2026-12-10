"""Client-side evidence checks for ``dtc projects facets import``.

The site's edge caps a request body at 8 KB, so a facet record cannot carry
its brief (the README, up to 24,000 characters).  The CLI therefore runs the
brief-dependent checks of the project-facets-v1 validator (proposal 6.1)
against the local brief and sends ``evidence_checked: "client"`` with the
brief's SHA-256 instead; the server still checks vocabulary, scope, none,
confidence, evidence length, live_url shape and privacy.

The rules mirror ``courses/services/project_facets.py`` in the website
(``validate_record``, ``CLOUD_KEYWORDS``, ``normalize_value`` for
``bi_tool: looker``); keep the two in step.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlsplit

FILE_EVIDENCE_PREFIX = "FILE:"
CLOUD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "gcp": (
        "gcp", "google cloud", "gcs", "bigquery", "cloud run", "cloud storage", "vertex",
        "dataproc", "cloud function", "gke", "compute engine", "google",
    ),
    "aws": (
        "aws", "amazon web services", "s3", "ec2", "ecr", "ecs", "eks", "lambda",
        "sagemaker", "redshift", "athena", "elastic beanstalk", "kinesis", "glue",
        "cloudwatch", "aws-actions",
    ),
    "azure": ("azure", "microsoft azure", "synapse", "blob storage"),
}  # fmt: skip
_CLOUD_ALIASES = {
    "google cloud": "gcp", "google cloud platform": "gcp", "gcs": "gcp", "bigquery": "gcp",
    "amazon web services": "aws", "s3": "aws", "ec2": "aws", "ecr": "aws", "sagemaker": "aws",
    "redshift": "aws", "athena": "aws", "elastic beanstalk": "aws",
    "microsoft azure": "azure", "azure ml": "azure", "azure-openai": "azure",
}  # fmt: skip


_LOCAL_HOST = re.compile(
    r"(^|\.)localhost$|^0\.0\.0\.0$|^::1$|"
    r"(^|[.-])(127|10)(\.|-)\d+(\.|-)\d+(\.|-)\d+([.-]|$)|"
    r"(^|[.-])192(\.|-)168(\.|-)\d+(\.|-)\d+([.-]|$)|"
    r"(^|[.-])172(\.|-)(1[6-9]|2\d|3[01])(\.|-)\d+(\.|-)\d+([.-]|$)"
)


def is_local_url(url: str) -> bool:
    """localhost, 127.x, 0.0.0.0, ::1 or a private range (also inside nip.io-style hosts)."""

    try:
        host = (urlsplit(url.strip()).hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and _LOCAL_HOST.search(host) is not None


def collapse(text: str) -> str:
    return " ".join((text or "").split())


def brief_sha256(brief: str) -> str:
    return hashlib.sha256((brief or "").encode("utf-8")).hexdigest()


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text) is not None


def _values(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    return [str(item) for item in items if item is not None]


def check(record: dict[str, Any], brief: str) -> tuple[dict[str, Any], list[str]]:
    """The record to send (no brief, ``evidence_checked: client``) and its problems."""

    text = collapse(brief)
    lower = text.lower()
    problems: list[str] = []
    facets = dict(record.get("facets") or {})
    evidence = record.get("evidence") or {}
    for key, raw in facets.items():
        if raw is None:
            continue
        excerpt = collapse(str(evidence.get(key) or ""))
        if excerpt and not excerpt.startswith(FILE_EVIDENCE_PREFIX):
            if excerpt.removeprefix("README:").strip() not in text:
                problems.append(f"{key}:evidence_not_verbatim")
        if key == "live_url":
            for url in _values(raw):
                if is_local_url(url):
                    # Spec rule 9: a local address is never a live demo.
                    problems.append("live_url:local_address_use_deployment_local_only")
                elif url.strip().rstrip("/") not in text:
                    problems.append("live_url:not_in_readme")
        if key == "cloud":
            haystack = f"{lower} {excerpt.lower()}"
            for value in _values(raw):
                token = " ".join(value.strip().lower().split())
                token = _CLOUD_ALIASES.get(token, token)
                if token in CLOUD_KEYWORDS and not any(
                    _has_word(haystack, word) for word in CLOUD_KEYWORDS[token]
                ):
                    problems.append(f"cloud:{token}_without_service_keyword")
        if key == "bi_tool":
            # Plain "looker" means Looker Studio only when the brief links it.
            linked = "lookerstudio.google.com" in lower or "datastudio.google.com" in lower
            values = _values(raw)
            if any(value.strip().lower() == "looker" for value in values):
                facets[key] = [
                    ("looker-studio" if linked else "other")
                    if value.strip().lower() == "looker"
                    else value
                    for value in values
                ]
    sent = {key: value for key, value in record.items() if key != "brief"}
    sent["facets"] = facets
    sent["evidence_checked"] = "client"
    sent["brief_sha256"] = brief_sha256(brief)
    return sent, problems
