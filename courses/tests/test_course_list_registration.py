from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.tests.course_list_base import CourseListViewTestBase


class CourseListRegistrationTest(CourseListViewTestBase):
    """The catalogue registers on this site, or does not offer registration at all.

    The previous assertion pinned ``Cohort.registration_url`` -- the course management
    platform's own campaign page -- into the catalogue card.  A card that links there
    sends a reader off the site that is replacing it, and it did so whenever a start date
    was in the future regardless of whether this site could take the registration.
    """

    def _open_course(self):
        self.course.start_date = timezone.localdate() + timezone.timedelta(days=7)
        self.course.end_date = timezone.localdate() + timezone.timedelta(days=77)
        self.course.registration_url = "https://courses.datatalks.club/register/test-course/"
        self.course.save()

    def test_course_list_leaves_registration_to_the_course_page(self):
        # Owner (2026-12): the catalogue's hero opened one course's registration
        # form ("what??? ... the courses page is not the DE course page").  The
        # catalogue links each course's own page, which carries its registration.
        self._open_course()
        campaign = RegistrationCampaign.objects.create(
            slug="test-course",
            title="Test Course",
            current_course=self.course,
        )

        response = self.course_list_response()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, f'href="/courses/register/{campaign.slug}/"')
        self.assertContains(response, f'href="/courses/{self.course.course.slug}"')
        self.assertNotContains(response, self.course.registration_url)

    def test_course_list_never_links_registration_off_this_site(self):
        self._open_course()

        response = self.course_list_response()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.course.registration_url)

    def test_signed_in_list_skips_enrolled_snapshot_but_keeps_unconfirmed_banner(self):
        """Warm /courses serves per-user marks and the unconfirmed banner with 0 SQL.

        ``GET /courses`` marks enrolled/registered cohorts and loads the
        unconfirmed-email banner via the cached ``learner_state`` value, so
        once warmed a signed-in render runs no enrollment or registration
        queries while preserving the unconfirmed banner context.
        """

        user = get_user_model().objects.create_user(
            username="catalog-member", email="catalog-member@example.com", password="x"
        )
        self.client.force_login(user)
        campaign = RegistrationCampaign.objects.create(
            slug="catalog-banner",
            title="Catalog Banner",
            current_course=self.course,
            is_active=True,
        )
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.course,
            user=user,
            email=user.email,
            email_normalized=user.email.lower(),
            name="Catalog Member",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=False,
        )

        # Warm the shared catalogue and learner_state value first.
        self.course_list_response()

        with CaptureQueriesContext(connection) as queries:
            response = self.course_list_response()

        self.assertEqual(response.status_code, 200)
        self.assertIn("unconfirmed_registrations", response.context)
        self.assertEqual(len(response.context["unconfirmed_registrations"]), 1)
        enrollment_reads = [
            query
            for query in queries
            if 'FROM "courses_enrollment"' in query["sql"] and "student" in query["sql"]
        ]
        self.assertEqual(enrollment_reads, [])
        registration_reads = [
            query
            for query in queries
            if 'FROM "courses_courseregistration"' in query["sql"]
        ]
        self.assertEqual(registration_reads, [])

    def test_open_registration_counts_batch_into_one_grouped_query(self):
        """Two open cohorts share one grouped COUNT, not one COUNT each."""

        from courses.views.course_list import batch_registered_learner_counts

        self._open_course()
        other = self.create_archived_course_fixture()
        other.finished = False
        other.start_date = timezone.localdate() + timezone.timedelta(days=7)
        other.end_date = timezone.localdate() + timezone.timedelta(days=77)
        other.save()
        for cohort in (self.course, other):
            campaign = RegistrationCampaign.objects.create(
                slug=f"batch-{cohort.slug}",
                title=f"Batch {cohort.slug}",
                current_course=cohort,
                is_active=True,
            )
            cohort.registration_campaign = campaign
        user = get_user_model().objects.create_user(
            username="batch-counter", email="batch-counter@example.com", password="x"
        )
        campaign = self.course.registration_campaign
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.course,
            user=user,
            email=user.email,
            email_normalized=user.email.lower(),
            name="Batch Counter",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
        )

        with CaptureQueriesContext(connection) as queries:
            batch_registered_learner_counts([self.course, other])

        count_queries = [query for query in queries if "COUNT" in query["sql"].upper()]
        self.assertLessEqual(len(count_queries), 1)
        self.assertEqual(self.course.index_registered, 1)
        self.assertEqual(other.index_registered, 0)
