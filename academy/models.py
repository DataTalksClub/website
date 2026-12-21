from django.db import models
from django.utils import timezone


class AcademySignup(models.Model):
    """One request made through an Academy form, behind a double opt-in.

    Three forms post here (``academy.signups``): the program waitlist, the
    "send me the syllabus" form beside a program's weeks, and the QR form on
    the session materials page that asks for a session's recording.  A row is
    one request: an address on one program's waitlist, one program's
    syllabus, or one session's recording; a repeat submission updates it.

    Nothing but the confirmation email itself is ever sent to an address
    whose ``confirmed_at`` is empty.  The confirmation token is stored only as
    its SHA-256 digest.  The rows were held by the Academy signup backend (an
    AWS Lambda with a DynamoDB table) until December 2026;
    ``scripts/prod/import_academy_signups.py`` moved its confirmed rows here.
    """

    class Kind(models.TextChoices):
        WAITLIST = "waitlist", "Waitlist"
        SYLLABUS = "syllabus", "Syllabus by email"
        RECORDING = "recording", "Session recording"

    kind = models.CharField(max_length=20, choices=Kind.choices)
    #: The program slug (waitlist and syllabus); empty for a recording request.
    program = models.CharField(max_length=80, blank=True, default="")
    #: The session id, ``session-<number>`` (recording); empty otherwise.
    session = models.CharField(max_length=40, blank=True, default="")
    original_email = models.EmailField(max_length=254)
    normalized_email = models.EmailField(max_length=254)
    name = models.CharField(max_length=60, blank=True, default="")
    #: The waitlist's "how do you plan to pay?" answer.
    payment_plan = models.CharField(max_length=60, blank=True, default="")
    #: The QR form's "where are you now?" answer.
    status = models.CharField(max_length=60, blank=True, default="")
    #: The QR form's separate "tell me about the program" opt-in.
    academy_optin = models.BooleanField(default=False)
    #: The language of the syllabus PDF asked for (``en`` or ``de``).
    pdf_lang = models.CharField(max_length=2, blank=True, default="")
    #: The waitlist's optional quick-question answers and the syllabus form's
    #: required questionnaire answers, short strings by key.
    answers = models.JSONField(default=dict, blank=True)
    #: First-touch and latest campaign parameters, referrer, page and a
    #: derived source label; never an IP address or a user agent.
    attribution = models.JSONField(default=dict, blank=True)
    browser_lang = models.CharField(max_length=40, blank=True, default="")
    consent_version = models.CharField(max_length=40, blank=True, default="")
    submissions = models.PositiveIntegerField(default=1)
    is_test = models.BooleanField(default=False)
    confirmation_token_digest = models.CharField(max_length=64, blank=True, default="")
    confirmation_sent_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    #: ``website`` for a form submission here; ``academy-backend`` for a row
    #: moved from the retired signup backend.
    origin = models.CharField(max_length=40, default="website")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["normalized_email", "kind", "program", "session"],
                name="academy_signup_one_request_per_address",
            )
        ]
        indexes = [
            models.Index(fields=["confirmation_token_digest"], name="academy_signup_token"),
            models.Index(fields=["kind", "program", "session"], name="academy_signup_request"),
        ]

    def __str__(self) -> str:
        return f"academy signup {self.pk} ({self.kind})"

    @property
    def is_confirmed(self) -> bool:
        return self.confirmed_at is not None


class AcademyPageview(models.Model):
    """A day's count of Academy page views for one page and campaign.

    The same cookieless daily counter the retired Academy site kept: one row
    per UTC day, page and ``utm_source`` / ``utm_medium`` / ``utm_campaign`` /
    ``utm_content`` (``-`` when absent), incremented by ``POST
    /academy/api/pageview``.  No visitor, address, IP, user agent or referrer is
    stored, so a count can never be tied to a person.  DataOps reads the rows
    through the admin API (``academy.report``).
    """

    day = models.DateField()
    page = models.CharField(max_length=82)
    utm_source = models.CharField(max_length=200, default="-")
    utm_medium = models.CharField(max_length=200, default="-")
    utm_campaign = models.CharField(max_length=200, default="-")
    utm_content = models.CharField(max_length=200, default="-")
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["day", "page", "utm_source", "utm_medium", "utm_campaign", "utm_content"],
                name="academy_pageview_one_row_per_day_page_campaign",
            )
        ]

    def __str__(self) -> str:
        return f"academy pageviews {self.day} {self.page} ({self.count})"
