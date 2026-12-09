"""Human titles and one-line summaries for learner project cards.

Pure functions (no Django, no network) shared by the runtime model, the
enrichment builder and the prod importers, so one set of rules decides what a
card may say:

* :func:`clean_title` normalises a candidate title (a model's, or a README H1)
  and returns it only when it passes :func:`title_problems`;
* :func:`humanize_repo_name` turns ``owner/ml-zoomcamp-churnPrediction-2025``
  into "Churn Prediction" as the last-resort card title;
* :func:`summary_problems` guards the one-line card summary: short, and never
  about how a submission was assessed.

A project title is 2-7 words, at most 60 characters, in Title Case, and names
the project -- never the course (zoomcamp, capstone, midterm, homework,
"project 1"), the branch path (tree, main, blob), or the learner.
"""

from __future__ import annotations

import re

TITLE_MAX_CHARS = 60
TITLE_MIN_WORDS = 2
TITLE_MAX_WORDS = 7
SUMMARY_MAX_CHARS = 120

TITLE_SOURCES = ("model", "readme", "repo")

#: Words that name the course or the assignment, never the project.
COURSE_WORDS = frozenset(
    {
        "zoomcamp",
        "zoomcamps",
        "zoom",
        "camp",
        "capstone",
        "capstones",
        "midterm",
        "midterms",
        "homework",
        "homeworks",
        "hw",
        "datatalks",
        "datatalksclub",
        "dtc",
        "mlzoomcamp",
        "dezoomcamp",
        "mlopszoomcamp",
        "llmzoomcamp",
        "assignment",
        "assignments",
        "coursework",
        "submission",
        "final",
        "course",
    }
)
#: Path words a URL fragment leaks into a title.
PATH_WORDS = frozenset({"tree", "main", "master", "blob"})
#: Course-family abbreviations dropped from a repository name (they only say
#: which zoomcamp the repository was made for).
FAMILY_TOKENS = frozenset({"de", "ml", "mlops", "llm", "dez", "mlz", "aidev", "sma"})
#: Words that keep their own capitalisation in a title.
ACRONYMS = {
    "ai": "AI",
    "api": "API",
    "apis": "APIs",
    "aws": "AWS",
    "bert": "BERT",
    "cnn": "CNN",
    "cv": "CV",
    "dbt": "dbt",
    "eda": "EDA",
    "elt": "ELT",
    "etl": "ETL",
    "gcp": "GCP",
    "gpt": "GPT",
    "gpu": "GPU",
    "iot": "IoT",
    "kpi": "KPI",
    "llm": "LLM",
    "llms": "LLMs",
    "lstm": "LSTM",
    "ml": "ML",
    "mlops": "MLOps",
    "nba": "NBA",
    "nlp": "NLP",
    "nyc": "NYC",
    "ocr": "OCR",
    "pdf": "PDF",
    "rag": "RAG",
    "sql": "SQL",
    "ui": "UI",
    "uk": "UK",
    "us": "US",
    "usa": "USA",
    "xgboost": "XGBoost",
    "pyspark": "PySpark",
    "fastapi": "FastAPI",
    "bigquery": "BigQuery",
    "postgresql": "PostgreSQL",
    "mlflow": "MLflow",
    "github": "GitHub",
    "youtube": "YouTube",
    "openai": "OpenAI",
    "chatgpt": "ChatGPT",
    "covid": "COVID",
    "f1": "F1",
    "gtfs": "GTFS",
}
#: Short words Title Case leaves lowercase inside a title.
SMALL_WORDS = frozenset(
    {"a", "an", "and", "as", "at", "by", "for", "from", "in", "into", "of", "on", "or", "the"}
    | {"to", "vs", "via", "with"}
)

#: A title made only of these words says nothing about the project.
GENERIC_WORDS = frozenset(
    {"data", "engineering", "engineer", "machine", "learning", "ml", "mlops", "llm", "ai"}
    | {"project", "projects", "pipeline", "analysis", "science", "model", "models", "app"}
    | {"talks", "datacamp", "datatalk", "mle", "end-to-end", "end", "to", "and", "the", "my"}
    | {"deep", "ops", "dev", "tools", "zoom", "camp", "first", "second", "repo", "test"}
)

_YEAR = re.compile(r"^(19|20)\d\d$")
_NUMBERED_PROJECT = re.compile(r"\bproject\s*#?\s*\d+\b|\bproject\d+\b", re.I)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_HANDLE = re.compile(r"(?<![\w.])@[A-Za-z0-9_-]{2,}")
_MARKDOWN = re.compile(r"[*_`#>\[\]]|!\[.*?\]\(.*?\)|\(https?://[^)]*\)")
_EMOJI = re.compile("[\U0001f000-\U0001faff☀-➿️]")

#: Assessment language a card never uses: the card says what the project is,
#: never how its submission fared.
_ASSESSMENT = re.compile(
    r"\b(certificates?|certified|certification|pass(?:es|ed|ing)?|fail(?:s|ed|ing)?"
    r"|scor(?:e|es|ed|ing)|points?|grad(?:e|es|ed|ing)|review(?:s|ed|er|ers|ing)?"
    r"|peer[- ]?review\w*|submissions?|submitted|coursework|homeworks?)\b",
    re.I,
)
#: Subject matter that happens to use a guarded word: a credit-scoring model,
#: a movie-review sentiment classifier, a student-grade dataset.
_SUBJECT_MATTER = re.compile(
    r"\b(?:credit|risk|fraud|sentiment|health|propensity|anomaly|similarity|relevance"
    r"|confidence|f1|z|bleu|rouge|bert|wine|quality|exam|test|student|students|credit-risk"
    r"|lead|churn|happiness|sleep|crime|air[- ]quality|aqi|nutri|nutrition|match|game)"
    r"[- ](?:scor(?:e|es|ing)|grades?)\b"
    r"|\b(?:movie|product|customer|hotel|restaurant|app|book|amazon|yelp|user|google|imdb"
    r"|airbnb|game|steam|employee|wine|beer|tripadvisor|play[- ]store|online|guest|music"
    r"|anime|video|course|drug|car|clothing|e-commerce|ecommerce|food|recipe|coffee)"
    r"[- ]reviews?\b"
    r"|\breviews?[- ](?:sentiment|classification|analysis|classifier|rating|ratings|data)\b"
    r"|\b(?:passenger|passengers|pass(?:ing)?[- ](?:yards|network|rate))\b"
    r"|\bgrades?[- ](?:prediction|predictor|classification|dataset)\b"
    r"|\bgrade[- ]point\b",
    re.I,
)


def _words(text: str) -> list[str]:
    return [word for word in re.split(r"\s+", text.strip()) if word]


def _alpha(word: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", word).lower()


def title_case(text: str) -> str:
    """Title Case that keeps acronyms, brand casing and mixed-case words."""

    out = []
    for index, word in enumerate(_words(text)):
        key = _alpha(word)
        if key in ACRONYMS:
            lowered = word.lower()
            out.append(lowered.replace(key, ACRONYMS[key], 1))
        elif any(char.isdigit() for char in word) and word.islower() and len(word) <= 5:
            out.append(word.upper())  # "co2" -> "CO2", "3d" -> "3D"
        elif any(char.isupper() for char in word[1:]) or any(char.isdigit() for char in word):
            out.append(word)  # already deliberate: "PyTorch", "GPT-4o"
        elif index > 0 and word.lower() in SMALL_WORDS:
            out.append(word.lower())
        else:
            out.append("-".join(part[:1].upper() + part[1:] for part in word.split("-")))
    return " ".join(out)


def assessment_terms(text: str) -> list[str]:
    """Assessment words in ``text`` that are not subject matter."""

    stripped = _SUBJECT_MATTER.sub(" ", text or "")
    return [match.group(0) for match in _ASSESSMENT.finditer(stripped)]


def _personal_data(text: str, owner: str) -> list[str]:
    problems = []
    if _EMAIL.search(text):
        problems.append("contains an email address")
    if _HANDLE.search(text):
        problems.append("contains an @handle")
    owner = (owner or "").strip().lower()
    if len(owner) >= 4 and re.search(rf"(?<![a-z0-9]){re.escape(owner)}(?![a-z0-9])", text.lower()):
        problems.append("names the repository owner")
    return problems


def title_problems(title: str, owner: str = "", *, min_words: int = TITLE_MIN_WORDS) -> list[str]:
    """Why ``title`` cannot be a card title; empty when it can."""

    problems = []
    title = title or ""
    words = _words(title)
    if not min_words <= len(words) <= TITLE_MAX_WORDS:
        problems.append(f"must be {min_words}-{TITLE_MAX_WORDS} words")
    if len(title) > TITLE_MAX_CHARS:
        problems.append(f"longer than {TITLE_MAX_CHARS} characters")
    if "_" in title:
        problems.append("contains an underscore")
    if "/" in title or "\\" in title:
        problems.append("contains a path separator")
    keys = {_alpha(word) for word in words}
    for part in re.split(r"[\s\-]+", title):
        keys.add(_alpha(part))
    if keys & PATH_WORDS:
        problems.append("contains a branch path word (tree/main/master/blob)")
    if keys & COURSE_WORDS or "zoomcamp" in title.lower():
        problems.append("names the course or assignment (zoomcamp/capstone/midterm/homework)")
    if _NUMBERED_PROJECT.search(title):
        problems.append('is a numbered assignment ("project 1")')
    if any(_YEAR.match(_alpha(word)) for word in words) and len(words) <= 3:
        problems.append("leans on a year")
    if words and all(_alpha(part) in GENERIC_WORDS for part in re.split(r"[\s\-]+", title) if part):
        problems.append("too generic (only course or field words)")
    if title.count("(") != title.count(")"):
        problems.append("unbalanced parentheses")
    if re.search(r"(zoomcamp|capstone|midterm|homework|project|hw)\d", title, re.I):
        problems.append("names the course or assignment (zoomcamp/capstone/midterm/homework)")
    if _EMOJI.search(title) or _MARKDOWN.search(title):
        problems.append("contains markdown or emoji")
    if title and not title[0].isalnum():
        problems.append("starts with punctuation")
    if title.endswith((".", ":", ",", ";", "!", "-")):
        problems.append("ends with punctuation")
    if assessment_terms(title):
        problems.append("uses assessment language")
    problems += _personal_data(title, owner)
    if words and title_case(title) != title:
        problems.append("must be Title Case")
    return problems


def clean_title(raw: str, owner: str = "") -> str:
    """Normalise a candidate title; return it when it passes, else ``""``.

    Strips markdown, emoji and a trailing course suffix ("... - ML Zoomcamp
    Capstone"), takes the part before a colon or dash when the whole is too
    long, and applies :func:`title_case`.
    """

    text = _EMOJI.sub("", raw or "")
    text = re.sub(r"!\[.*?\]\(.*?\)|\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[*_`#>]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -:|.,;")
    # The name before a subtitle is the title ("Smart Meters in London: an
    # End-to-End Pipeline"); the part after one is tried when the head is only
    # the course ("Capstone Project - House Price Prediction").
    heads, tails = [], []
    for separator in (" (", ":", " - ", " – ", " — ", " | "):
        if separator in text:
            head, tail = text.split(separator, 1)
            heads.append(head.strip(" -:|.,;"))
            tails.append(tail.split(")", 1)[-1].strip(" -:|.,;") if separator == " (" else tail)
    for candidate in [*heads, text, *tails]:
        # Drop course words at either end ("Capstone: ...", "... for ML Zoomcamp").
        words = _words(candidate)
        while words and (
            not _alpha(words[-1])
            or _alpha(words[-1]) in COURSE_WORDS | FAMILY_TOKENS | {"project"}
            or _YEAR.match(_alpha(words[-1]))
            or words[-1].lower() in SMALL_WORDS
        ):
            words.pop()
        while words and (
            not _alpha(words[0])
            or _alpha(words[0]) in COURSE_WORDS | FAMILY_TOKENS | {"project"}
            or _YEAR.match(_alpha(words[0]))
            or words[0].lower() in SMALL_WORDS
        ):
            words.pop(0)
        candidate = title_case(" ".join(words))
        if candidate and not title_problems(candidate, owner):
            return candidate
    return ""


def humanize_repo_name(name: str) -> str:
    """A readable title from a repository name, or ``""`` when nothing is left.

    Splits on ``-``, ``_``, ``.`` and camelCase, drops course tokens, years and
    bare numbers, keeps acronyms: ``ml-zoomcamp-churnPrediction-2025`` becomes
    "Churn Prediction".
    """

    name = (name or "").split("/")[-1].removesuffix(".git")
    parts = []
    for chunk in re.split(r"[-_.\s]+", name):
        parts += [part for part in _CAMEL.split(chunk) if part]
    kept = []
    for part in parts:
        key = part.lower()
        if (
            key in COURSE_WORDS
            or key in FAMILY_TOKENS
            or key in PATH_WORDS
            or key in {"project", "projects", "repo", "repository"}
            or _YEAR.match(key)
            or key.isdigit()
            or re.fullmatch(r"(?:project|hw|week|module|cohort|capstone|midterm|homework)\d+", key)
        ):
            continue
        kept.append(key)
    while kept and kept[-1] in SMALL_WORDS:
        kept.pop()
    while kept and kept[0] in SMALL_WORDS:
        kept.pop(0)
    title = title_case(" ".join(kept[:TITLE_MAX_WORDS]))
    if not title or title_problems(title):
        return ""
    return title


def summary_problems(summary: str, owner: str = "") -> list[str]:
    """Why ``summary`` cannot be a card's one-line description."""

    problems = []
    summary = summary or ""
    if not summary.strip():
        return ["empty"]
    if len(summary) > SUMMARY_MAX_CHARS:
        problems.append(f"longer than {SUMMARY_MAX_CHARS} characters")
    if "\n" in summary:
        problems.append("more than one line")
    terms = assessment_terms(summary)
    if terms:
        problems.append(f"uses assessment language ('{terms[0]}')")
    problems += _personal_data(summary, owner)
    return problems
