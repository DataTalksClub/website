#!/usr/bin/env python3
"""Build project-facets-v1 briefs for agent workers (deterministic, no LLM).

Reads the repositories waiting for facet extraction (``dtc projects facets
queue --output repos.jsonl``), and for each one:

1. fetches the README anonymously from raw.githubusercontent.com
   (``HEAD/README.md``, then ``readme.md``, ``Readme.md``, ``README.rst``);
   no GitHub API call, no credential;
2. takes a tree-only clone (``git clone --depth 1 --filter=blob:none
   --no-checkout``), lists the tracked files and reads a few named files
   (Terraform, workflows, dependency manifests) with ``git show``;
3. cleans the README (HTML comments, images, badge lines and base64 stripped;
   capped at 24,000 characters, flagged when truncated) and sets
   ``readme_state``: ``full`` (over 800 characters of prose), ``thin`` or
   ``missing``;
4. computes the FILE FACTS and the file-derived facets (``has_docker``,
   ``has_iac`` + ``iac_tool``, ``has_ci``, ``has_tests``, ``languages``,
   ``agent_config``) -- the worker never sets these;
5. writes batches of 25 briefs grouped by course scope into ``--out``:
   ``batch-NNN.txt`` (what the worker reads) and ``batch-NNN.briefs.jsonl``
   (one object per repository: brief, file facts, file facets; ``dtc
   projects facets import`` merges it with the worker's output), plus a
   ``manifest.json``.

Resumable: each repository's fetch result is cached as JSON in
``--cache-dir``; a rerun only fetches what is missing.

    dtc projects facets queue --output .tmp/facets/repos.jsonl
    uv run python scripts/project_facets_prepare.py \\
        --repos-from .tmp/facets/repos.jsonl --out .tmp/facets/run-1
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from courses.services.project_facets import SCHEMA, SCOPES  # noqa: E402

README_NAMES = ("README.md", "readme.md", "Readme.md", "README.rst")
README_CAP = 24_000
FULL_README_CHARS = 800
BATCH_SIZE = 25
TOP_LEVEL_CAP = 60
DEPS_CAP = 80
USER_AGENT = "dtc-project-facets-prepare"

_LANGUAGES = {
    ".py": "python",
    ".ipynb": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".sql": "sql",
    ".go": "go",
    ".java": "java",
    ".rs": "rust",
    ".r": "r",
    ".scala": "scala",
    ".sh": "shell",
}
#: Files inside a tests/ folder that count as tests (dbt tests are SQL).
_CODE_EXTENSIONS = frozenset(_LANGUAGES) - {".sh"}
_VENDORED = frozenset(
    {"node_modules", ".venv", "venv", "site-packages", "dist", "build", "__pycache__", ".git"}
)
_DEPENDENCY_FILES = frozenset(
    {"requirements.txt", "pyproject.toml", "pipfile", "package.json", "environment.yml"}
)
_DEPLOY_FILES = frozenset(
    {
        "fly.toml",
        "render.yaml",
        "railway.toml",
        "railway.json",
        "procfile",
        "vercel.json",
        "netlify.toml",
        "app.yaml",
        "modal.toml",
    }
)
_AGENT_FILES = frozenset({"agents.md", "agent.md", "claude.md", "gemini.md", ".cursorrules"})
_AGENT_DIRS = (".cursor/", ".claude/", ".windsurf/", ".kiro/")
_TF_PROVIDER = re.compile(r'provider\s+"(google|aws|azurerm)"|hashicorp/(google|aws|azurerm)')
_WORKFLOW_CLOUD = re.compile(r"aws-actions/|google-github-actions/|azure/[a-z-]+@")
_TEST_FILE = re.compile(r"(^|/)test_[^/]*\.py$|_test\.py$|\.(test|spec)\.[jt]sx?$")

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_HTML_IMAGE = re.compile(r"<img\b[^>]*>", re.I)
_BADGE_LINE = re.compile(r"^\s*(\[!\[|<a [^>]*><img|!\[).*$", re.M | re.I)
_BASE64 = re.compile(r"data:[a-z/+.-]+;base64,[A-Za-z0-9+/=\s]{40,}")
_BLANK_LINES = re.compile(r"\n{3,}")


# --------------------------------------------------------------------------
# Pure functions: unit-testable, no network.
# --------------------------------------------------------------------------


def clean_readme(text: str, cap: int = README_CAP) -> tuple[str, bool]:
    """The README a worker reads, and whether it was truncated."""

    text = _HTML_COMMENT.sub("", text or "")
    text = _BASE64.sub("", text)
    text = _BADGE_LINE.sub("", text)
    text = _MD_IMAGE.sub("", text)
    text = _HTML_IMAGE.sub("", text)
    text = _BLANK_LINES.sub("\n\n", text).strip()
    if len(text) > cap:
        return text[:cap], True
    return text, False


def readme_state(cleaned: str, found: bool) -> str:
    if not found or not cleaned.strip():
        return "missing"
    prose = re.sub(r"```.*?```", "", cleaned, flags=re.S)
    prose = re.sub(r"[#>*_`|\-]", " ", prose)
    return "full" if len(" ".join(prose.split())) > FULL_README_CHARS else "thin"


def _visible(path: str) -> bool:
    return not any(part in _VENDORED for part in PurePosixPath(path).parts)


def dependency_names(name: str, text: str) -> list[str]:
    """Package names declared in one dependency manifest."""

    base = name.lower()
    names: list[str] = []
    try:
        if base == "package.json":
            data = json.loads(text)
            for section in ("dependencies", "devDependencies"):
                names += list((data.get(section) or {}).keys())
        elif base == "pyproject.toml":
            data = tomllib.loads(text)
            raw = list((data.get("project") or {}).get("dependencies") or [])
            poetry = ((data.get("tool") or {}).get("poetry") or {}).get("dependencies") or {}
            raw += list(poetry.keys())
            names += [re.split(r"[\s<>=!~;\[(]", item, maxsplit=1)[0] for item in raw]
        elif base == "pipfile":
            data = tomllib.loads(text)
            names += list((data.get("packages") or {}).keys())
        else:  # requirements.txt, environment.yml
            for line in text.splitlines():
                line = line.strip()
                if re.match(r"-[a-z-]|--", line):  # pip options: -r, -e, --index-url
                    continue
                line = line.lstrip("- ").strip()
                if not line or line.startswith(("#", "-", "name:", "channels", "dependencies")):
                    continue
                names.append(re.split(r"[\s<>=!~;\[@]", line, maxsplit=1)[0])
    except (ValueError, tomllib.TOMLDecodeError, AttributeError, TypeError):
        return []
    return [item.lower() for item in names if item and item.lower() != "python"]


def file_facts(files: list[str], read: Any) -> dict[str, Any]:
    """FILE FACTS from the tracked file list; ``read(path)`` returns file text."""

    files = [path for path in files if _visible(path)]
    lower = [path.lower() for path in files]
    names = [PurePosixPath(path).name for path in lower]

    languages = collections.Counter(
        _LANGUAGES[PurePosixPath(path).suffix]
        for path in lower
        if PurePosixPath(path).suffix in _LANGUAGES
    )
    ranked = languages.most_common()
    top: list[str] = []
    if ranked:
        top.append(ranked[0][0])
        if len(ranked) > 1 and ranked[1][1] >= max(3, ranked[0][1] * 0.25):
            top.append(ranked[1][0])

    docker = any(
        name == "dockerfile" or name.startswith("dockerfile.") or name.endswith(".dockerfile")
        for name in names
    )
    compose = any(
        re.fullmatch(r"(docker-)?compose[\w.-]*\.ya?ml", name) is not None for name in names
    )
    tf_files = [path for path, low in zip(files, lower, strict=True) if low.endswith(".tf")]
    iac_tools: list[str] = []
    if tf_files:
        iac_tools.append("terraform")
    if any(name in {"pulumi.yaml", "pulumi.yml"} for name in names):
        iac_tools.append("pulumi")
    if any("cloudformation" in path for path in lower):
        iac_tools.append("cloudformation")
    if any(name == "cdk.json" for name in names):
        iac_tools.append("other")
    providers: set[str] = set()
    for path in tf_files[:20]:
        for match in _TF_PROVIDER.finditer((read(path) or "").lower()):
            providers.add(match.group(1) or match.group(2))
    workflows = [
        path
        for path, low in zip(files, lower, strict=True)
        if (low.startswith(".github/workflows/") and low.endswith((".yml", ".yaml")))
        or low in {".gitlab-ci.yml", ".circleci/config.yml"}
    ]
    cloud_steps: set[str] = set()
    for path in workflows[:20]:
        for match in _WORKFLOW_CLOUD.finditer((read(path) or "").lower()):
            cloud_steps.add(match.group(0).rstrip("@/"))
    tests = any(
        _TEST_FILE.search(path)
        or (
            re.search(r"(^|/)(tests?|__tests__)/", path)
            and PurePosixPath(path).suffix in _CODE_EXTENSIONS
        )
        for path in lower
    )
    agent_files = sorted(
        {
            path
            for path, name in zip(lower, names, strict=True)
            if (name in _AGENT_FILES and path.count("/") <= 1)
            or path.startswith(_AGENT_DIRS)
            or path == ".github/copilot-instructions.md"
        }
    )
    agent_config = sorted(
        {
            path.split("/", 1)[0] + "/" if path.startswith(_AGENT_DIRS) else path
            for path in agent_files
        }
    )
    deploy = sorted({name for name in names if name in _DEPLOY_FILES})
    top_level = sorted({path.split("/", 1)[0] + ("/" if "/" in path else "") for path in files})[
        :TOP_LEVEL_CAP
    ]
    deps: list[str] = []
    for path, name in zip(files, names, strict=True):
        if (name in _DEPENDENCY_FILES or re.fullmatch(r"requirements[\w.-]*\.txt", name)) and (
            path.count("/") <= 2
        ):
            deps += dependency_names(name, read(path) or "")
    deps = list(dict.fromkeys(deps))[:DEPS_CAP]
    return {
        "files": len(files),
        "docker": docker,
        "compose": compose,
        "iac": iac_tools,
        "tf_providers": sorted(providers),
        "ci": bool(workflows),
        "workflows": [PurePosixPath(path).name for path in workflows][:10],
        "workflow_cloud_steps": sorted(cloud_steps),
        "tests": bool(tests),
        "languages": top,
        "agent_config": agent_config,
        "deploy_config": deploy,
        "top_level": top_level,
        "deps": deps,
    }


def file_facets(facts: dict[str, Any]) -> dict[str, Any]:
    """The file-derived facets (project-facets-v1 FILE keys) from FILE FACTS."""

    facets: dict[str, Any] = {}
    if facts.get("docker"):
        facets["has_docker"] = True
    if facts.get("iac"):
        facets["has_iac"] = True
        facets["iac_tool"] = list(facts["iac"])
    if facts.get("ci"):
        facets["has_ci"] = True
    if facts.get("tests"):
        facets["has_tests"] = True
    if facts.get("languages"):
        facets["languages"] = list(facts["languages"])
    if facts.get("agent_config"):
        facets["agent_config"] = True
    return facets


def _flag(value: Any) -> str:
    return "true" if value else "false"


def brief_text(item: dict[str, Any], record: dict[str, Any]) -> str:
    """The brief a worker reads (proposal 5.2)."""

    facts = record.get("file_facts") or {}
    if facts:
        iac = ",".join(facts.get("iac") or []) or "none"
        if facts.get("tf_providers"):
            iac += "(" + ",".join(facts["tf_providers"]) + ")"
        line_1 = (
            f"FILE FACTS: docker={_flag(facts.get('docker'))} "
            f"compose={_flag(facts.get('compose'))} iac={iac} ci={_flag(facts.get('ci'))} "
            f"tests={_flag(facts.get('tests'))} "
            f"agent_config=[{', '.join(facts.get('agent_config') or [])}] "
            f"languages=[{', '.join(facts.get('languages') or [])}]"
        )
        line_2 = (
            f"deploy_config=[{', '.join(facts.get('deploy_config') or [])}] "
            f"workflow_cloud_steps=[{', '.join(facts.get('workflow_cloud_steps') or [])}] "
            f"top_level=[{', '.join(facts.get('top_level') or [])}] "
            f"deps=[{', '.join(facts.get('deps') or [])}]"
        )
    else:
        line_1 = "FILE FACTS: unavailable (repository could not be cloned)"
        line_2 = ""
    header = (
        f"=== {item['repo']} | course={item['scope']} | cohort={item.get('cohort', '')} "
        f"| readme_state={record['readme_state']} | truncated={_flag(record['truncated'])}"
    )
    parts = [header, line_1]
    if line_2:
        parts.append(line_2)
    parts.append("--- README ---")
    parts.append(record.get("readme") or "(no README)")
    return "\n".join(parts) + "\n"


def batches(items: list[dict[str, Any]], size: int = BATCH_SIZE) -> list[list[dict[str, Any]]]:
    """Batches of ``size``, grouped so one batch holds one course scope."""

    grouped: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for item in items:
        grouped[item["scope"]].append(item)
    out: list[list[dict[str, Any]]] = []
    for scope in sorted(grouped, key=lambda code: SCOPES.index(code) if code in SCOPES else 99):
        members = grouped[scope]
        out += [members[start : start + size] for start in range(0, len(members), size)]
    return out


# --------------------------------------------------------------------------
# I/O: README fetch and tree-only clone.
# --------------------------------------------------------------------------


def split_key(key: str) -> tuple[str, str]:
    """``(owner/name, folder)`` of a project key; the folder is ``""`` for a whole repo."""

    parts = key.strip("/").split("/")
    return "/".join(parts[:2]), "/".join(parts[2:])


def fetch_readme(key: str, timeout: float = 30) -> str | None:
    """The README of a project: the folder's own README for a folder submission."""

    repo, folder = split_key(key)
    prefix = f"{urllib.parse.quote(folder)}/" if folder else ""
    for name in README_NAMES:
        url = f"https://raw.githubusercontent.com/{repo}/HEAD/{prefix}{name}"
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                return response.read(2_000_000).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                continue
            raise
    return None


def _git(args: list[str], cwd: Path, timeout: float = 180) -> str:
    result = subprocess.run(  # noqa: S603
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
        env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin"},
    )
    return result.stdout


def tree_facts(key: str) -> dict[str, Any] | None:
    """FILE FACTS from a tree-only clone, or ``None`` when it cannot be cloned.

    For a folder project only the folder's files count (paths relative to it),
    never the rest of the repository around it.
    """

    repo, folder = split_key(key)
    workdir = Path(tempfile.mkdtemp(prefix="facets-"))
    try:
        target = workdir / "repo"
        try:
            _git(
                [
                    "clone",
                    "--quiet",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    "--no-checkout",
                    f"https://github.com/{repo}.git",
                    str(target),
                ],
                workdir,
            )
            args = ["ls-tree", "-r", "--name-only", "HEAD"]
            if folder:
                args += ["--", folder]
            listing = _git(args, target)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return None
        prefix = f"{folder}/" if folder else ""
        files = [line.removeprefix(prefix) for line in listing.splitlines() if line]
        if folder and not files:
            return None

        def read(path: str) -> str:
            try:
                return _git(["show", f"HEAD:{prefix}{path}"], target, timeout=60)[:200_000]
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, UnicodeError):
                return ""

        return file_facts(files, read)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def prepare_one(item: dict[str, Any], cache_dir: Path) -> dict[str, Any]:
    cache = cache_dir / (item["repo"].replace("/", "__").lower() + ".json")
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    try:
        raw = fetch_readme(item["repo"])
        fetch_error = ""
    except (urllib.error.URLError, TimeoutError) as error:
        raw, fetch_error = None, type(error).__name__
    cleaned, truncated = clean_readme(raw or "")
    facts = tree_facts(item["repo"])
    record = {
        "repo": item["repo"],
        "readme": cleaned,
        "truncated": truncated,
        "readme_state": readme_state(cleaned, raw is not None),
        "file_facts": facts or {},
        "clone_ok": facts is not None,
        "fetch_error": fetch_error,
    }
    if not fetch_error:
        cache.write_text(json.dumps(record), encoding="utf-8")
    return record


def _load_items(path: Path, include_failed: bool) -> list[dict[str, Any]]:
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if item.get("scope") not in SCOPES or "/" not in str(item.get("repo", "")):
            continue
        if not include_failed and item.get("passed") is False:
            continue
        items.append(item)
    return items


def run(args: argparse.Namespace) -> dict[str, Any]:
    items = _load_items(args.repos_from, args.include_failed)
    if args.course:
        items = [item for item in items if item["scope"] == args.course]
    if args.limit:
        items = items[: args.limit]
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        records = dict(
            zip(
                [item["repo"] for item in items],
                pool.map(lambda item: prepare_one(item, args.cache_dir), items),
                strict=True,
            )
        )
    groups = batches(items, args.batch_size)
    manifest: dict[str, Any] = {
        "schema": SCHEMA,
        "repos": len(items),
        "batches": [],
        "readme_state": dict(
            collections.Counter(record["readme_state"] for record in records.values())
        ),
        "clone_failed": sorted(repo for repo, record in records.items() if not record["clone_ok"]),
        "fetch_errors": sorted(repo for repo, record in records.items() if record["fetch_error"]),
    }
    for number, group in enumerate(groups, start=1):
        stem = f"batch-{number:03d}"
        texts = []
        lines = []
        for item in group:
            record = records[item["repo"]]
            text = brief_text(item, record)
            texts.append(text)
            lines.append(
                json.dumps(
                    {
                        "repo": item["repo"],
                        "course": item["scope"],
                        "cohort": item.get("cohort", ""),
                        "readme_state": record["readme_state"],
                        "truncated": record["truncated"],
                        "file_facts": record["file_facts"],
                        "file_facets": file_facets(record["file_facts"]),
                        "brief": text,
                    }
                )
            )
        (args.out / f"{stem}.txt").write_text("\n".join(texts), encoding="utf-8")
        (args.out / f"{stem}.briefs.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        manifest["batches"].append(
            {"batch": stem, "course": group[0]["scope"], "repos": [i["repo"] for i in group]}
        )
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", "utf-8")
    return {key: value for key, value in manifest.items() if key != "batches"} | {
        "batch_count": len(groups),
        "out": str(args.out),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--repos-from",
        type=Path,
        required=True,
        help="JSONL from `dtc projects facets queue --output` (repo, scope, cohort, passed).",
    )
    parser.add_argument("--out", type=Path, required=True, help="Directory for the batches.")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=PROJECT_ROOT / ".tmp" / "project-facets-cache",
        help="Per-repository fetch cache (resumable runs).",
    )
    parser.add_argument("--course", choices=SCOPES, default=None, help="One scope only.")
    parser.add_argument(
        "--include-failed",
        action="store_true",
        help="Also repositories with no passed submission (owner: passed first).",
    )
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--limit", type=int, default=0)
    return parser


def main(argv: list[str] | None = None) -> int:
    report = run(_parser().parse_args(argv))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
