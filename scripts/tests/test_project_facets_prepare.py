"""The deterministic facets brief builder (no network in these tests)."""

from __future__ import annotations

from scripts.project_facets_prepare import (
    batches,
    brief_text,
    clean_readme,
    dependency_names,
    file_facets,
    file_facts,
    readme_state,
    split_key,
)

FILES = {
    "Dockerfile": "",
    "docker-compose.yml": "",
    "terraform/main.tf": 'provider "google" {\n  project = "x"\n}',
    ".github/workflows/deploy.yml": "steps:\n  - uses: google-github-actions/auth@v2",
    "src/app.py": "",
    "src/model.py": "",
    "notebooks/eda.ipynb": "",
    "tests/test_app.py": "",
    "data/test_split.csv": "",
    "node_modules/x/index.js": "",
    "requirements.txt": "fastapi==0.110\nscikit-learn>=1.4  # ml\n-e .\n",
    "package.json": '{"dependencies": {"react": "^18"}, "devDependencies": {"vite": "5"}}',
    "AGENTS.md": "",
    "fly.toml": "",
}


def _facts() -> dict:
    return file_facts(list(FILES), FILES.__getitem__)


def test_file_facts_and_facets() -> None:
    facts = _facts()
    assert facts["docker"] and facts["compose"] and facts["ci"] and facts["tests"]
    assert facts["iac"] == ["terraform"]
    assert facts["tf_providers"] == ["google"]
    assert facts["workflow_cloud_steps"] == ["google-github-actions"]
    assert facts["languages"] == ["python"]
    assert facts["agent_config"] == ["agents.md"]
    assert facts["deploy_config"] == ["fly.toml"]
    assert {"fastapi", "scikit-learn", "react", "vite"} <= set(facts["deps"])
    assert "node_modules/" not in facts["top_level"]
    assert file_facets(facts) == {
        "has_docker": True,
        "has_iac": True,
        "iac_tool": ["terraform"],
        "has_ci": True,
        "has_tests": True,
        "languages": ["python"],
        "agent_config": True,
    }


def test_strict_test_rule_ignores_data_folders() -> None:
    facts = file_facts(["data/test_split.csv", "testing_notes.md"], lambda _path: "")
    assert facts["tests"] is False


def test_clean_readme_strips_comments_images_badges_and_caps() -> None:
    raw = (
        "[![CI](https://x/badge.svg)](https://x)\n# Title\n"
        "<!-- Live demo: https://app.onrender.com -->\n![shot](img.png)\nText.\n"
    )
    cleaned, truncated = clean_readme(raw)
    assert "onrender" not in cleaned and "badge" not in cleaned and "img.png" not in cleaned
    assert "Text." in cleaned and not truncated
    assert clean_readme("x" * 30, cap=10) == ("x" * 10, True)


def test_readme_state() -> None:
    assert readme_state("", False) == "missing"
    assert readme_state("# Title\nshort", True) == "thin"
    assert readme_state("word " * 300, True) == "full"


def test_dependency_names_from_pyproject() -> None:
    text = '[project]\ndependencies = ["pandas>=2", "mlflow"]\n'
    assert dependency_names("pyproject.toml", text) == ["pandas", "mlflow"]


def test_batches_group_by_scope_and_brief_header() -> None:
    items = [{"repo": f"o/r{i}", "scope": "llm" if i % 2 else "de"} for i in range(5)]
    grouped = batches(items, size=2)
    assert [[item["scope"] for item in group] for group in grouped] == [
        ["de", "de"],
        ["de"],
        ["llm", "llm"],
    ]
    text = brief_text(
        {"repo": "o/r", "scope": "de", "cohort": "2025"},
        {"readme": "Hello", "readme_state": "thin", "truncated": False, "file_facts": _facts()},
    )
    assert text.startswith("=== o/r | course=de | cohort=2025 | readme_state=thin")
    assert "iac=terraform(google)" in text
    assert text.rstrip().endswith("Hello")


def test_split_key_and_pip_options() -> None:
    assert split_key("o/r/sub/dir") == ("o/r", "sub/dir")
    assert split_key("o/r") == ("o/r", "")
    assert dependency_names("requirements.txt", "-r base.txt\n-e .\nflask\n") == ["flask"]
