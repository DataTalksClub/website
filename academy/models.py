from django.db import models
from django.utils import timezone


class PublishedResource(models.Model):
    """The retired Astro Academy build, one row per file.  Nothing reads it.

    The Academy pages are synced content now (``content.sync_parsers.academy``)
    and no view serves these rows.  The model and its table stay for exactly one
    release so the previous image keeps working during the rolling deploy and a
    rollback to it is still possible; a later release drops the table
    (``_docs/runbooks/academy.md``).  The rows hold no subscriber data.
    """

    path = models.CharField(max_length=512, unique=True)
    content = models.BinaryField()
    content_type = models.CharField(max_length=100)
    sha256 = models.CharField(max_length=64)
    source_commit = models.CharField(max_length=40)
    published_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"/academy/{self.path}"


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
    #: The waitlist's optional quick-question answers, short strings by key.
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
