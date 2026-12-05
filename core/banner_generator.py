"""Client for the deployed Banner Generator (``AI-Shipping-Labs/banner-generator``).

The renderer is the banner-generator Lambda behind its Function URL, called with a
bearer token -- the same service and contract AI Shipping Labs uses for its
generated banners and this site uses for certificates
(``courses.services.certificates.render``).  A request names a bundled template,
a canvas and the template's fields; the response body is the rendered image.
The templates live in banner-generator, never in this repository.

Configuration (environment, read through Django settings):

* ``BANNER_GENERATOR_URL`` -- the Function URL;
* ``BANNER_GENERATOR_TOKEN`` -- its bearer token;
* ``BANNER_GENERATOR_TIMEOUT_SECONDS`` -- per-request timeout (default 90, which
  covers a container cold start; a warm render takes about three seconds).

Neither the token nor the request body ever appears in an error message.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import requests
from django.conf import settings

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class BannerGeneratorError(RuntimeError):
    """A render failed; ``code`` names the condition, the message is safe to show."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def is_configured() -> bool:
    """Whether a renderer URL is set (the token is optional for a private endpoint)."""

    return bool(getattr(settings, "BANNER_GENERATOR_URL", ""))


def render_png(
    template: str,
    data: Mapping[str, Any],
    *,
    width: int,
    height: int,
    size: str | None = None,
) -> bytes:
    """Render ``template`` at ``width`` x ``height`` and return the PNG bytes."""

    if not is_configured():
        raise BannerGeneratorError(
            "renderer_not_configured", "BANNER_GENERATOR_URL is not configured."
        )
    payload: dict[str, Any] = {
        "template": template,
        "format": "png",
        "width": width,
        "height": height,
        "data": dict(data),
    }
    if size:
        payload["size"] = size
    headers = {"Content-Type": "application/json"}
    token = getattr(settings, "BANNER_GENERATOR_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.post(
            settings.BANNER_GENERATOR_URL,
            json=payload,
            headers=headers,
            timeout=settings.BANNER_GENERATOR_TIMEOUT_SECONDS,
        )
    except requests.Timeout as exc:
        raise BannerGeneratorError(
            "renderer_timeout", "The banner generator did not answer in time."
        ) from exc
    except requests.RequestException as exc:
        raise BannerGeneratorError(
            "renderer_unreachable", f"The banner generator is unreachable ({type(exc).__name__})."
        ) from exc
    if response.status_code != 200:
        raise BannerGeneratorError(
            "renderer_error", f"The banner generator returned HTTP {response.status_code}."
        )
    body = response.content or b""
    if not body.startswith(PNG_SIGNATURE):
        raise BannerGeneratorError("renderer_error", "The banner generator returned no PNG image.")
    return body
