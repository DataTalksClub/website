"""Is a project link a GitHub repository? (CMP 031b292)

Kept out of ``custom_url_validators`` so historical migrations that name
``validate_github_repository_url`` never import ``urllib`` at load time.
"""

from urllib.parse import urlparse

from django.core.exceptions import ValidationError


GITHUB_REPOSITORY_ERROR = (
    "The project link must be a GitHub repository URL, for example "
    "https://github.com/owner/repository."
)
GITHUB_HOSTS = {"github.com", "www.github.com"}


def is_github_repository_url(url: str | None) -> bool:
    """Whether ``url`` names a github.com repository (CMP 031b292)."""
    try:
        parsed = urlparse((url or "").strip())
        hostname = parsed.hostname
    except ValueError:
        return False

    if parsed.scheme not in ("http", "https"):
        return False
    if hostname not in GITHUB_HOSTS:
        return False
    path_parts = [part for part in parsed.path.split("/") if part]
    return len(path_parts) >= 2


def validate_github_repository_url(url):
    if not is_github_repository_url(url):
        raise ValidationError(GITHUB_REPOSITORY_ERROR, code="invalid_github_repository")
