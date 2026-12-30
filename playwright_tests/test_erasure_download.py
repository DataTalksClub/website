from base64 import urlsafe_b64decode
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.utils import timezone
from playwright.sync_api import Browser, Page, expect

from accounts.models import ErasureDownload
from accounts.services.erasure_download import expire_files, store_chunk

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]
PAYLOAD = b'{"fixture": "synthetic-only"}\n'


@pytest.fixture
def download_page(browser: Browser, live_server):
    origin = live_server.url + "/"
    with browser.new_context(accept_downloads=True, service_workers="block") as context:
        context.route(
            "**/*",
            lambda route: (
                route.continue_() if route.request.url.startswith(origin) else route.abort()
            ),
        )
        yield context.new_page()


def test_erasure_download_and_restore_then_expiry(download_page: Page, live_server) -> None:
    page = download_page
    token = token_urlsafe(32)
    case_id = uuid4()
    nonce = b"fixture-test"
    sealed_file = nonce + AESGCM(urlsafe_b64decode(token + "=")).encrypt(
        nonce, PAYLOAD, str(case_id).encode("ascii")
    )
    case = store_chunk(
        case_id,
        sha256(token.encode()).hexdigest(),
        timezone.now() + timedelta(days=7),
        sealed_file,
        offset=0,
        sealed_size=len(sealed_file),
        file_digest=sha256(sealed_file).hexdigest(),
    )
    link = f"{live_server.url}/privacy/export/#{token}"
    shots = Path(settings.BASE_DIR) / ".tmp" / "screenshots" / "erasure-download"
    shots.mkdir(parents=True, exist_ok=True)

    def verify_page(state: str, heading: str) -> None:
        expect(page.get_by_role("heading", name=heading)).to_be_visible()
        for width in (390, 1440, 1920):
            page.set_viewport_size({"width": width, "height": 850})
            assert page.evaluate("document.documentElement.scrollWidth") == width
            page.screenshot(path=shots / f"{state}-{width}.png")

    page.goto(link)
    expect(page.get_by_text(f"your-data.json ({len(PAYLOAD)} bytes)")).to_be_visible()
    verify_page("available", "Personal data download")
    assert not case.downloads.exists()

    with page.expect_download() as downloaded:
        page.get_by_role("button", name="Download", exact=True).click()
    assert downloaded.value.suggested_filename == "your-data.json"
    assert downloaded.value.path().read_bytes() == PAYLOAD
    assert case.downloads.count() == 1

    page.get_by_role("button", name="Request restore").click()
    expect(page.get_by_role("status")).to_have_text("Restore request recorded.")
    case.refresh_from_db()
    assert case.restore_requested_at is not None

    ErasureDownload.objects.filter(pk=case.pk).update(expires_at=timezone.now())
    assert expire_files(ErasureDownload.objects.all()) == 1
    page.reload()
    verify_page("expired", "Download link expired")
    expect(page.get_by_role("button", name="Download", exact=True)).to_have_count(0)
    expect(page.get_by_text("your-data.json", exact=False)).to_have_count(0)
    case.refresh_from_db()
    assert case.sealed_file is None
    assert case.token_digest is None
