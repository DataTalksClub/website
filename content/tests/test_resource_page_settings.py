"""Published resource settings through the website management API."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.services import downloads_catalog
from accounts.tests.test_course_interest import publish
from content.models import ResourcePageSettings
from content.tests.test_download_worksheets import _worksheet
from core.models import AuditEvent, RevisionConflict
from core.page_cache import reset_page_cache_state
from core.public_page_refresh import refresh_stale_pending
from courses.models.cohort import Course, User
from courses.models.email_verification import EmailVerification
from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token

SLUG = "data-engineering-roadmap-tracker"
API = "/api/v1/admin/resources"
DETAIL = f"{API}/{SLUG}"


def _headers(name: str, actions: tuple[str, ...]) -> dict[str, str]:
    user = User.objects.create_user(username=name, email=f"{name}@example.com", is_staff=True)
    names = {"view_resourcepagesettings"}
    if "update" in actions:
        names.add("change_resourcepagesettings")
    perms = Permission.objects.filter(content_type__app_label="content", codename__in=names)
    user.user_permissions.set(perms)
    principal = create_principal(
        kind=APIPrincipal.Kind.HUMAN,
        name=name,
        identity_snapshot=name,
        user=user,
        created_by=user,
    )
    principal.permissions.set(perms)
    token = generate_token()
    APICredential.objects.create(
        principal=principal,
        name=f"{name}-token",
        prefix=token.prefix,
        digest_algorithm=DIGEST_ALGORITHM,
        digest_version=DIGEST_VERSION,
        secret_digest=encode_secret(token.secret),
        scopes=[f"resources.catalog.{action}" for action in actions],
        expires_at=timezone.now() + timedelta(days=1),
        created_by=user,
    )
    return {"Authorization": f"Bearer {token.raw}"}


class ResourcePageSettingsApiTests(TestCase):
    def setUp(self) -> None:
        self.headers = _headers("editor", ("list", "read", "update"))
        self.reader = _headers("reader", ("list", "read"))
        Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp", visible=True)
        publish({SLUG: _worksheet(title="Printable title", lead="Printable description")})

    def patch(self, body: dict):
        return self.client.patch(
            DETAIL, body, content_type="application/json", headers=self.headers
        )

    def test_edit_landing_page_fields_without_rewriting_published_worksheet(self) -> None:
        before = self.client.get(DETAIL, headers=self.reader)
        self.assertEqual(before.json()["page_lead"], "Printable description")
        self.assertIn("private, no-store", before["Cache-Control"])
        self.assertEqual(before.json()["page_url"], f"https://datatalks.club/resources/{SLUG}")
        self.assertEqual(before.json()["delivery_kind"], "generated_pdf")
        self.assertEqual(before.json()["preview_image"], "")
        patch = {
            "title": "Public title",
            "page_lead": "Public description",
            "category": "Data engineering",
            "course_slug": "de-zoomcamp",
            "preview_image": "/static/sample.webp",
            "preview_alt": "Part of one practice task",
            "target_url": "https://examples.example.org/sample.pdf?marker=private",
        }
        changed = self.patch(patch)
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(set(changed.json()["changed"]), patch.keys())
        self.assertEqual(changed.json()["delivery_kind"], "redirect")
        publish({SLUG: _worksheet(title="Resynced printable title", lead="Resynced text")})
        read = self.client.get(DETAIL, headers=self.reader).json()
        self.assertEqual({name: read[name] for name in patch}, patch)
        self.assertEqual(self.client.get(API, headers=self.reader).json()["resources"], [read])
        self.assertEqual(self.patch({"title": None}).json()["title"], "Resynced printable title")
        self.assertEqual(
            self.patch({"course_slug": "", "target_url": ""}).json()["course_slug"], ""
        )
        self.assertEqual(self.client.get(DETAIL, headers=self.reader).json()["target_url"], "")
        audits = list(AuditEvent.objects.filter(action="resources.catalog.updated"))
        self.assertTrue(audits)
        self.assertNotIn("marker=private", str([entry.changes for entry in audits]))

    def test_dry_run_and_invalid_update_never_save(self) -> None:
        proposed = self.patch(
            {"title": "Proposed title", "target_url": "/file.txt", "dry_run": True}
        )
        self.assertEqual(proposed.status_code, 200, proposed.content)
        self.assertEqual(proposed.json()["target_url"], "/file.txt")
        for value in ("javascript:alert(1)", "//example.org/file", "file:///tmp/one", "/%2fother"):
            with self.subTest(value=value):
                self.assertEqual(self.patch({"title": "New", "target_url": value}).status_code, 400)
        self.assertFalse(ResourcePageSettings.objects.exists())
        self.assertEqual(
            self.client.get(DETAIL, headers=self.reader).json()["title"], "Printable title"
        )

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True, DOWNLOADS_CATALOG_ENABLED=True)
    def test_committed_edit_refreshes_cached_public_pages_at_the_same_urls(self) -> None:
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        paths = (reverse("resources"), reverse("download_detail", args=[SLUG]))
        for path in paths:
            first = self.client.get(path, secure=True)
            self.assertContains(first, "Printable title")
            self.assertEqual(first["Cache-Control"], "public, max-age=0, must-revalidate")
            self.assertEqual(self.client.get(path, secure=True).headers.get("X-Page-Cache"), "HIT")

        for title in ("Updated public title", "Updated again"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.patch({"title": title, "page_lead": "Updated lead."})
            self.assertEqual(response.status_code, 200, response.content)
            for path in paths:
                # The edit orphans the stored pages: the next request is
                # served stale while the worker re-renders it (intake
                # 60469e10), and the request after that is a fresh hit.
                stale = self.client.get(path, secure=True)
                self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
                self.assertEqual(refresh_stale_pending().refreshed, 1)
                refreshed = self.client.get(path, secure=True)
                self.assertContains(refreshed, title)
                self.assertContains(refreshed, "Updated lead.")
                self.assertEqual(refreshed.headers.get("X-Page-Cache"), "HIT")

    def test_concurrent_edit_returns_conflict_without_overwriting_data(self) -> None:
        page = ResourcePageSettings.objects.create(slug=SLUG, values={"title": "Original title"})
        with patch.object(
            ResourcePageSettings, "save", side_effect=RevisionConflict(expected=1, actual=2)
        ):
            result = self.patch({"title": "Would overwrite"})
        self.assertEqual(result.status_code, 409, result.content)
        page.refresh_from_db()
        self.assertEqual(page.values, {"title": "Original title"})

    def test_write_needs_the_explicit_update_scope_and_permission(self) -> None:
        response = self.client.patch(
            DETAIL, {"title": "Forbidden"}, content_type="application/json", headers=self.reader
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(ResourcePageSettings.objects.exists())


@override_settings(DOWNLOADS_CATALOG_ENABLED=True)
class ResourceDeliveryTests(TestCase):
    def setUp(self) -> None:
        Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp", visible=True)
        publish({SLUG: _worksheet(course_slug="de-zoomcamp")})
        self.target_url = "https://example.org/a-resource?target=only-after-confirmation"
        ResourcePageSettings.objects.create(
            slug=SLUG,
            values={
                "title": "Public resource title",
                "page_lead": "Public resource description.",
                "inside": ["A single practice task."],
                "target_url": self.target_url,
            },
        )

    def test_optional_signup_rejects_posts_when_resources_are_gated(self) -> None:
        with patch("accounts.services.course_interest.submit") as submit:
            response = self.client.post(
                reverse("course_interest_subscribe", args=[SLUG]),
                {"email": "visitor@example.org", "consent": "yes"},
            )
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("Location", response)
        submit.assert_not_called()

    def test_destination_is_private_and_an_existing_token_obeys_email_confirmation(self) -> None:
        landing = self.client.get(reverse("download_detail", args=[SLUG]))
        self.assertContains(landing, "Public resource title")
        self.assertContains(landing, "Public resource description.")
        # The hand-written "inside" lines are no longer printed: the page
        # draws the worksheet's own counts and first blocks instead.
        self.assertNotContains(landing, "A single practice task.")
        self.assertNotContains(landing, self.target_url)

        verification = EmailVerification.objects.create(email_normalized="visitor@example.org")
        token = downloads_catalog.file_token(SLUG, verification.pk)
        file_path = reverse("download_file", args=[SLUG])
        for path in (file_path, reverse("legacy_download_file", args=[SLUG])):
            denied = self.client.get(path)
            self.assertEqual(denied.status_code, 404)
            self.assertIn("no-store", denied["Cache-Control"])
        self.assertEqual(self.client.get(file_path, {"token": token}).status_code, 404)
        verification.confirmed_at = timezone.now()
        verification.save(update_fields=["confirmed_at"])
        response = self.client.get(file_path, {"token": token})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], self.target_url)
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertIn("no-store", response["Cache-Control"])

        ResourcePageSettings.objects.filter(slug=SLUG).update(values={})
        rendered_pdf = self.client.get(file_path, {"token": token})
        self.assertEqual(rendered_pdf.status_code, 200)
        self.assertEqual(rendered_pdf["Content-Type"], "application/pdf")
