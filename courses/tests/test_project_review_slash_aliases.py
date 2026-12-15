"""The slashed spelling of a project review link reaches the page it names.

From 2026-12-13 to 2026-12-15 the peer-evaluation list linked
``.../project/<slug>/eval/<review id>/`` and the submission list posted its "Review" form to
``.../eval/add/<submission id>/``, while both routes are slashless, so each was a 404.  Browser
history, tabs still open and links copied into messages carry the slash: each now reaches its
canonical in one hop, keeps the raw query, and the sign-in the canonical route asks an
anonymous visitor for is kept.
"""

from __future__ import annotations

import re
from urllib.parse import quote

from django.test import Client
from django.urls import resolve, reverse

from courses.models import PeerReview
from courses.tests.project_eval_base import ProjectEvaluationTestBase, credentials

QUERY = "utm_source=mail&x=1"


class ProjectReviewSlashAliasTests(ProjectEvaluationTestBase):
    def slashed_review_url(self, review_id: int | None = None) -> str:
        return reverse(
            "project-review-slash-redirect",
            args=[
                self.course.course.slug,
                self.course.identifier,
                self.project.slug,
                self.peer_review.id if review_id is None else review_id,
            ],
        )

    def slashed_add_url(self, submission_id: int) -> str:
        return reverse(
            "project-review-add-slash-redirect",
            args=[
                self.course.course.slug,
                self.course.identifier,
                self.project.slug,
                submission_id,
            ],
        )

    def test_slashed_review_link_redirects_once_and_keeps_the_query(self) -> None:
        canonical = self.eval_submit_url()
        source = self.slashed_review_url()

        self.assertEqual(source, f"{canonical}/")
        for method in (self.client.get, self.client.head):
            for query in ("", f"?{QUERY}"):
                with self.subTest(method=method.__name__, query=query):
                    response = method(f"{source}{query}", follow=False)
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response.headers["Location"], f"{canonical}{query}")
                    self.assertEqual(response.headers["Cache-Control"], "public, max-age=300")

    def test_anonymous_visitor_is_sent_to_sign_in_with_the_canonical_as_next(self) -> None:
        # The canonical route asks an anonymous visitor to sign in; the slashed
        # spelling must lead to that same hop, with ``next`` on the canonical.
        canonical = self.eval_submit_url()
        canonical_with_query = f"{canonical}?{QUERY}"

        response = self.client.get(f"{self.slashed_review_url()}?{QUERY}", follow=True)

        self.assertEqual(
            response.redirect_chain,
            [
                (canonical_with_query, 301),
                (f"/accounts/login/?next={quote(canonical_with_query, safe='/')}", 302),
            ],
        )
        self.assertEqual(response.status_code, 200)

    def test_signed_in_reviewer_reaches_the_evaluation_form(self) -> None:
        self.client.login(**credentials)

        response = self.client.get(self.slashed_review_url(), follow=True)

        self.assertEqual(response.redirect_chain, [(self.eval_submit_url(), 301)])
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "projects/eval_submit.html")

    def test_an_unknown_review_is_answered_by_the_canonical_route(self) -> None:
        # The hop looks nothing up: whether a review exists is the canonical
        # route's answer, never something learned from the redirect.
        self.client.login(**credentials)
        unknown = self.slashed_review_url(review_id=999_999)

        self.assertEqual(self.client.get(unknown).status_code, 301)
        response = self.client.get(unknown, follow=True)

        self.assertEqual(response.redirect_chain, [(unknown.removesuffix("/"), 301)])
        self.assertEqual(response.status_code, 404)

    def test_nothing_is_inferred_for_an_unknown_cohort_or_project(self) -> None:
        family, cohort, project = (
            self.course.course.slug,
            self.course.identifier,
            self.project.slug,
        )
        for source in (
            self.slashed_review_url().replace(f"/{cohort}/", "/2099/"),
            self.slashed_review_url().replace(f"/{project}/", "/no-such-project/"),
            self.slashed_review_url().replace(f"/{family}/", "/no-such-family/"),
            self.slashed_add_url(self.other_submission.id).replace(f"/{cohort}/", "/2099/"),
            self.slashed_add_url(self.other_submission.id).replace(
                f"/{project}/", "/no-such-project/"
            ),
        ):
            with self.subTest(source=source):
                response = self.client.get(source, follow=False)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("Location", response.headers)

    def test_the_review_link_refuses_unsafe_methods_and_credentials(self) -> None:
        source = self.slashed_review_url()

        self.assertEqual(self.client.post(source).status_code, 405)
        refused = self.client.get(f"{source}?token=secret", follow=False)
        self.assertEqual(refused.status_code, 400)
        self.assertNotIn("Location", refused.headers)
        self.assertIn("no-store", refused.headers["Cache-Control"])

    def test_slashed_add_action_answers_a_get_with_the_permanent_hop(self) -> None:
        canonical = reverse(
            "cohort_projects_eval_add",
            args=[
                self.course.course.slug,
                self.course.identifier,
                self.project.slug,
                self.other_submission.id,
            ],
        )

        response = self.client.get(f"{self.slashed_add_url(self.other_submission.id)}?{QUERY}")

        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["Location"], f"{canonical}?{QUERY}")

    def test_a_form_still_open_in_a_tab_is_posted_with_its_method(self) -> None:
        """308, not 301: a 301 would turn the "Review" post into a GET and drop it."""
        client = Client(enforce_csrf_checks=True)
        client.login(**credentials)
        # The token a tab opened before the fix still holds, from this host.
        list_page = client.get(
            reverse(
                "cohort_project_list",
                args=[
                    self.course.course.slug,
                    self.course.identifier,
                    self.project.slug,
                ],
            )
        )
        token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', list_page.content.decode())
        assert token is not None, "the list page carries a CSRF token"
        form = {"csrfmiddlewaretoken": token.group(1)}
        source = self.slashed_add_url(self.other_submission.id)
        canonical = reverse(
            "cohort_projects_eval_add",
            args=[
                self.course.course.slug,
                self.course.identifier,
                self.project.slug,
                self.other_submission.id,
            ],
        )

        response = client.post(source, form)

        self.assertEqual(response.status_code, 308)
        self.assertEqual(response.headers["Location"], canonical)
        self.assertNotIn("public", response.headers.get("Cache-Control", ""))

        # The replayed post lands where the canonical action sends it. (The
        # test client follows every redirect with GET, so the replay is made
        # by hand here; a browser keeps the post for a 308.)
        replayed = client.post(canonical, form, follow=True)

        self.assertEqual(replayed.status_code, 200)
        self.assertTrue(
            PeerReview.objects.filter(
                submission_under_evaluation=self.other_submission, optional=True
            ).exists()
        )

        # A tab that posts without a valid token is refused before any hop,
        # exactly as it would be at the canonical address.
        self.assertEqual(client.post(source).status_code, 403)

    def test_the_add_action_refuses_other_methods(self) -> None:
        source = self.slashed_add_url(self.other_submission.id)

        self.assertEqual(self.client.put(source).status_code, 405)
        self.assertEqual(self.client.delete(source).status_code, 405)

    def test_the_slashed_spellings_resolve_to_their_own_routes(self) -> None:
        self.assertEqual(
            resolve(self.slashed_review_url()).url_name, "project-review-slash-redirect"
        )
        self.assertEqual(
            resolve(self.slashed_add_url(self.other_submission.id)).url_name,
            "project-review-add-slash-redirect",
        )
        self.assertEqual(resolve(self.eval_submit_url()).url_name, "cohort_projects_eval_submit")
