"""A duplicate registration that races past validation (CMP bfe9924)."""

from typing import cast

from django.db import IntegrityError
from django.test import TestCase

from courses.models import Cohort, CourseRegistration, RegistrationCampaign
from courses.views.registration import _save_registration_if_valid
from courses.views.registration_form import CourseRegistrationForm


class _RacingForm:
    """Stands in for a valid form whose insert loses a race."""

    def __init__(self, campaign, email, before_raise=None):
        self.campaign = campaign
        self.cleaned_data = {"email": email}
        self.before_raise = before_raise
        self.errors = {}

    def is_valid(self):
        return True

    def save(self):
        if self.before_raise is not None:
            self.before_raise()
        raise IntegrityError("duplicate key value")

    def add_error(self, field, message):
        self.errors.setdefault(field, []).append(message)


class RegistrationConcurrencyTests(TestCase):
    def setUp(self):
        self.cohort = Cohort.objects.create(slug="concurrent", title="Concurrent")
        self.campaign = RegistrationCampaign.objects.create(
            slug="concurrent", title="Concurrent", current_course=self.cohort
        )

    def test_lost_race_becomes_the_already_registered_error(self):
        def other_request_inserts():
            CourseRegistration.objects.create(
                campaign=self.campaign,
                course=self.cohort,
                email="concurrent@example.com",
            )

        other_request_inserts()
        form = _RacingForm(self.campaign, "Concurrent@Example.com")

        self.assertIsNone(_save_registration_if_valid(cast(CourseRegistrationForm, form)))
        self.assertEqual(
            form.errors,
            {"email": ["You have already registered for this course."]},
        )
        self.assertEqual(CourseRegistration.objects.filter(campaign=self.campaign).count(), 1)

    def test_unrelated_integrity_errors_are_not_hidden(self):
        form = _RacingForm(self.campaign, "unique@example.com")

        with self.assertRaisesMessage(IntegrityError, "duplicate key value"):
            _save_registration_if_valid(cast(CourseRegistrationForm, form))
