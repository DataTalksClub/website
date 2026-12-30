import secrets
import uuid

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models.functions import Upper
from django.utils import timezone


class User(AbstractUser):
    email_submission_confirmations = models.BooleanField(
        null=True,
        blank=True,
        help_text=(
            "Mail category opt-out for submission confirmations and score "
            "emails. Unset means allowed."
        ),
    )
    email_deadline_reminders = models.BooleanField(
        null=True,
        blank=True,
        help_text=("Mail category opt-out for deadline reminders. Unset means allowed."),
    )
    email_course_updates = models.BooleanField(
        null=True,
        blank=True,
        help_text=("Mail category opt-out for general course-related emails. Unset means allowed."),
    )

    preferred_timezone = models.CharField(
        verbose_name="Preferred timezone",
        max_length=100,
        blank=True,
        default="",
        help_text=("IANA timezone used for backend-rendered deadlines and notification emails."),
    )
    # No account is subscribed without evidence of consent
    # (_docs/architecture/email-audience-merge.md, rule 4 and open decision
    # 3).  A new account starts False; the signup onboarding double opt-in
    # (``accounts.services.newsletter_consent``) sets True only when the
    # emailed link (or, for an email + password signup, the account
    # verification link) is clicked, and ``newsletter_confirmation_sent_at``
    # marks the pending state in between.  Imported accounts get their verdict
    # from the audience merge (``scripts/prod/import_email_audience_merge.py``)
    # and the Mailchimp subscription import, both through ``bulk_update``.
    newsletter_subscribed = models.BooleanField(
        verbose_name="Newsletter subscribed",
        default=False,
        help_text="Whether this account receives newsletter email.",
    )
    # When the member last changed ``newsletter_subscribed`` through an
    # in-app save (see ``User.save``), or null if no local decision
    # exists.  The Mailchimp subscription import refuses to touch any
    # account carrying a non-null value here: a recorded local decision
    # always wins over an audience-export snapshot, however fresh, so
    # replaying an older subscribed export can never resurrect an opt-out
    # (audit BE-15).  The import itself writes through ``bulk_update``
    # precisely so that its own migration writes are not mistaken for
    # local decisions.
    newsletter_preference_changed_at = models.DateTimeField(
        verbose_name="Newsletter preference locally changed at",
        null=True,
        blank=True,
        help_text=(
            "When this account's newsletter preference was last changed "
            "locally; null means the current value was never locally "
            "decided. Set automatically on save. Audience imports never "
            "overwrite a recorded local decision."
        ),
    )
    # Signup-onboarding newsletter double opt-in (accounts/services/
    # newsletter_consent.py).  ``newsletter_confirmation_sent_at`` marks a
    # pending subscription (a confirm email went out, not clicked yet); the
    # three consent fields record the confirmed consent: the privacy-notice
    # version, the confirmation time and where it was given.  Empty for
    # imported subscriptions.
    newsletter_confirmation_sent_at = models.DateTimeField(
        verbose_name="Newsletter confirmation sent at", null=True, blank=True
    )
    newsletter_consent_version = models.CharField(
        verbose_name="Newsletter consent version", max_length=32, blank=True
    )
    newsletter_consent_source = models.CharField(
        verbose_name="Newsletter consent source", max_length=40, blank=True
    )
    newsletter_consented_at = models.DateTimeField(
        verbose_name="Newsletter consent confirmed at", null=True, blank=True
    )
    home_dismissals = models.JSONField(
        verbose_name="Home dismissals",
        default=dict,
        blank=True,
        help_text=(
            "Allowlisted signed-in-home checklist/nudge keys this member has "
            "already skipped, completed, or dismissed."
        ),
    )

    # The course-platform person fields live on ``courses.LearnerProfile`` and
    # the identity reconciliation state, with its conditional unique
    # constraint, on ``accounts_ext.IdentityState`` (plan issue D3.1).

    class Meta(AbstractUser.Meta):
        permissions = (("erase_website_records", "Can erase website records by exact email"),)
        # The shared physical name (playbook P7). accounts.0009 moves the
        # table, and the two auto-created M2M through tables, onto it.
        db_table = "accounts_user"
        indexes = [
            models.Index(Upper("email"), name="accounts_user_email_upper_idx"),
            models.Index(Upper("username"), name="accounts_user_uname_upper_idx"),
        ]

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "newsletter_subscribed" in field_names:
            instance._loaded_newsletter_subscribed = values[
                field_names.index("newsletter_subscribed")
            ]
        return instance

    def refresh_from_db(self, using=None, fields=None):
        super().refresh_from_db(using=using, fields=fields)
        # Re-baseline the loaded value so a save after a refresh still
        # detects a deliberate newsletter change (a plain reload is not one).
        if fields is None or "newsletter_subscribed" in fields:
            self._loaded_newsletter_subscribed = self.newsletter_subscribed

    def check_password(self, raw_password):
        # Same as Django's, except that a hash upgrade (new hasher or new
        # Argon2id parameters) re-signs the member's other sessions, which
        # Django would otherwise log out (accounts.password_hashing).
        def setter(raw_password):
            from accounts.password_hashing import restamp_sessions_after_rehash

            previous_session_hash = self.get_session_auth_hash()
            self.set_password(raw_password)
            # Password hash upgrades shouldn't be considered password changes.
            self._password = None
            self.save(update_fields=["password"])
            restamp_sessions_after_rehash(self, previous_session_hash)

        return check_password(raw_password, self.password, setter)

    async def acheck_password(self, raw_password):
        return await sync_to_async(self.check_password)(raw_password)

    def save(self, *args, **kwargs):
        # ``normalized_email`` moved to ``accounts_ext.IdentityState``; the
        # same save-path invariant is kept by ``accounts_ext.signals``.
        update_fields = kwargs.get("update_fields")
        # A locally made newsletter decision -- any save that changes
        # ``newsletter_subscribed`` away from its loaded value -- is stamped
        # with the decision time, and the Mailchimp import treats a non-null
        # stamp as a local decision it must never override (audit BE-15).
        # Creation is not a local decision and is never stamped, and the
        # import deliberately writes through ``bulk_update``, which skips
        # this override entirely.
        loaded = getattr(self, "_loaded_newsletter_subscribed", None)
        if self.pk is not None and loaded is not None and loaded != self.newsletter_subscribed:
            self.newsletter_preference_changed_at = timezone.now()
            if update_fields is not None:
                kwargs["update_fields"] = tuple(
                    dict.fromkeys((*update_fields, "newsletter_preference_changed_at"))
                )
        super().save(*args, **kwargs)

    def __str__(self):
        # safest is to display something stable
        if self.username:
            return self.username
        if self.email:
            return self.email
        pk_text = str(self.pk)
        return pk_text


class Token(models.Model):
    key = models.CharField(max_length=40, primary_key=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    def __str__(self):
        return self.key

    def save(self, *args, **kwargs):
        if not self.key:
            self.key = secrets.token_urlsafe(16)
        super().save(*args, **kwargs)


class UserSession(models.Model):
    """Indexed mapping from User to active Django database session keys.

    Lets ``_flush_other_user_sessions`` revoke a user's other sessions in
    O(sessions for that user) instead of streaming and Python-decoding every
    active row in ``django_session``.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tracked_sessions",
    )
    session_key = models.CharField(max_length=40, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["user", "session_key"], name="accounts_usess_user_key_idx"),
        ]

    def __str__(self):
        return f"user-session:{self.user_id}"


class CmpLearnerImportBinding(models.Model):
    """Script-owned binding of the resumable CMP learner-account import to its
    exact inputs.

    One singleton row (``kind`` is unique): the first run records the export's
    SHA-256 digest plus the schema and importer versions it is running; every
    later run -- including a kill-and-resume -- must present the same triple or
    the service refuses before any write. Claims and watermarks from one export
    can therefore never be applied against a different snapshot, and a rebuilt
    target database starts with no row at all, so it can only ever begin a
    fresh import rather than resume someone else's.

    This is the database-side half of the REL-03/REL-04 fix in
    ``_docs/audits/2026-09-07-backend-security-audit.md``: the claims
    themselves live in :class:`CmpLearnerClaim`, in the same transaction as
    the rows they map, so no separate file can fall behind a commit.
    """

    kind = models.CharField(max_length=32, unique=True)
    schema_version = models.IntegerField()
    importer_version = models.CharField(max_length=64)
    source_sha256 = models.CharField(max_length=64)
    target_uuid = models.UUIDField(default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"cmp-import-binding:{self.kind}"


class CmpLearnerClaim(models.Model):
    """One "CMP source account id -> User pk" mapping, per imported row.

    This is the durable claims store the learner-account importer reads and
    writes; it replaced the earlier JSON file so that a claim commits inside
    the same transaction as the batch that created the account (audit
    REL-04). A claim that survives is always backed by a committed account
    row; a rolled-back batch leaves no claim behind.
    """

    source_id = models.BigIntegerField(unique=True)
    user_id = models.BigIntegerField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("source_id",)

    def __str__(self):
        return f"cmp-learner-claim:{self.source_id}"


class MailchimpSubscriptionImportRun(models.Model):
    """Provenance for one invocation of the Mailchimp subscription import.

    The import is a snapshot migration, not a live sync: what a run knew is
    exactly the subscribed CSV's digest and the operator-declared snapshot
    date recorded here.  Anything that changed locally after that snapshot
    is protected by ``User.newsletter_preference_changed_at``; this
    row is the evidence of which snapshot was applied (or rehearsed), when,
    and with what effect (audit BE-15).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_name = models.CharField(
        max_length=255,
        help_text="File name of the subscribed CSV; the containing path is never stored.",
    )
    source_sha256 = models.CharField(max_length=64)
    source_bytes = models.PositiveBigIntegerField()
    as_of = models.DateField(help_text="The operator-declared date the audience export was cut.")
    applied = models.BooleanField(
        default=True,
        help_text="False for a dry run: counts were computed, nothing was written.",
    )
    recorded_at = models.DateTimeField(auto_now_add=True)
    report = models.JSONField(default=dict)

    class Meta:
        ordering = ("-recorded_at", "-id")

    def __str__(self):
        return f"mailchimp-import:{self.id}"


class NewsletterReconcileRun(models.Model):
    """Historical reconciliation counters retained for incident audits."""

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        FINISHED = "finished", "Finished"
        FAILED = "failed", "Failed"

    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    applied = models.BooleanField(
        default=False,
        help_text="False for a report-only run: gaps were counted, nothing was pushed.",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.RUNNING)
    counts = models.JSONField(default=dict)

    class Meta:
        ordering = ("-started_at", "-id")

    def __str__(self):
        return f"newsletter-reconcile:{self.pk}"


class CourseInterestSignup(models.Model):
    """One "send me DataTalks.Club Weekly" request from a course download, behind a double opt-in.

    A course page lists the course's printable worksheet with an optional
    signup (``accounts.services.course_interest``).  The form only stores this
    row and emails a confirmation link; the address reaches Relay
    ``dtc``/``dtc-newsletter`` -- subscribed, tagged with the course interest --
    only after that link is opened and confirmed.  One row per address and
    course family; a repeat submission reuses it.  The token is stored only as
    its SHA-256 digest, and the address never appears in a URL or a log.
    """

    class Outcome(models.TextChoices):
        PENDING = "", "Waiting for confirmation"
        SYNCED = "synced", "Subscribed and tagged in Relay"
        OPTED_OUT = "opted_out", "Not subscribed: Relay holds an opt-out"

    normalized_email = models.EmailField(max_length=254)
    #: The canonical course family (``courses.Course.slug``) resolved on the server.
    course_slug = models.SlugField(max_length=80)
    #: The worksheet the signup was made beside (``downloads/<slug>.yaml``).
    download_slug = models.SlugField(max_length=120)
    #: Validated resource contact fields, private to this email-confirmation record.
    contact_details = models.JSONField(default=dict, blank=True)
    #: Whether the visitor ticked the optional newsletter box alongside the download.
    newsletter_consent = models.BooleanField(default=True)
    consent_version = models.CharField(max_length=40)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    submissions = models.PositiveIntegerField(default=1)
    confirmation_token_digest = models.CharField(max_length=64, blank=True, default="")
    confirmation_sent_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=16, choices=Outcome.choices, blank=True, default="")
    #: The Relay opt-out that kept a confirmed request from subscribing.
    opt_out_reason = models.CharField(max_length=40, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["normalized_email", "course_slug"],
                name="course_interest_one_per_address_course",
            )
        ]
        indexes = [
            models.Index(fields=["confirmation_token_digest"], name="course_interest_token"),
        ]

    def __str__(self):
        return f"course-interest:{self.pk}"


class ResourceDownload(models.Model):
    """One recorded resource download for a signed-in member.

    Shown in the member's Account Settings under Downloads and used on
    ``/resources/<slug>`` to show repeat-visit state ("You got this PDF on
    <date>").  One row per member and resource; repeat clicks bump
    ``download_count`` and ``last_downloaded_at``.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="resource_downloads",
    )
    download_slug = models.SlugField(max_length=120, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    last_downloaded_at = models.DateTimeField(default=timezone.now)
    download_count = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "download_slug"],
                name="accounts_resource_download_user_slug_uniq",
            ),
        ]
        ordering = ("-last_downloaded_at", "-id")

    def __str__(self):
        return f"resource-download:{self.user_id}:{self.download_slug}"


class LoginIdentity(models.Model):
    """One indexed sign-in key. A contested email has no owner.

    Database triggers maintain keys even for bulk imports, raw signup CTEs,
    and older workers during rolling deployments.
    """

    user = models.ForeignKey(User, null=True, on_delete=models.DO_NOTHING, related_name="+")
    social = models.OneToOneField(
        "socialaccount.SocialAccount", null=True, on_delete=models.DO_NOTHING, related_name="+"
    )
    normalized_email = models.TextField(null=True, unique=True)  # noqa: DJ001
    verified = models.BooleanField(default=False)
    provider = models.CharField(max_length=200, null=True)  # noqa: DJ001
    uid = models.TextField(null=True)  # noqa: DJ001

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("provider", "uid"), name="login_provider_uid"),
            models.UniqueConstraint(fields=("user", "provider"), name="login_user_provider"),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        normalized_email__isnull=False,
                        social__isnull=True,
                        provider__isnull=True,
                        uid__isnull=True,
                    )
                    | models.Q(
                        normalized_email__isnull=True,
                        social__isnull=False,
                        user__isnull=False,
                        provider__isnull=False,
                        uid__isnull=False,
                    )
                ),
                name="login_one_key",
            ),
        ]

    def __str__(self):
        return f"login-key:{self.pk}"


class RegistrationResourceCount(models.Model):
    """Daily post-registration offer totals without learner identifiers."""

    class Metric(models.TextChoices):
        VIEW = "view", "Card views"
        CLICK = "click", "Card clicks"
        DOWNLOAD = "download", "PDF downloads"

    resource_slug = models.SlugField(max_length=120)
    day = models.DateField()
    metric = models.CharField(max_length=8, choices=Metric.choices)
    total = models.PositiveBigIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["resource_slug", "day", "metric"], name="accounts_reg_resource_daily_uniq"
            )
        ]

    def __str__(self):
        return f"{self.resource_slug}:{self.day}:{self.metric}"


class ErasureDownload(models.Model):
    """Private case file and its recipient credential, independent of the erased account."""

    case_id = models.UUIDField(primary_key=True, editable=False)
    token_digest = models.CharField(max_length=64, unique=True, null=True, editable=False)
    expires_at = models.DateTimeField(db_index=True)
    sealed_file = models.BinaryField(null=True)
    file_size = models.PositiveIntegerField()
    file_digest = models.CharField(max_length=64, editable=False)
    uploaded_at = models.DateTimeField(null=True)
    restore_requested_at = models.DateTimeField(null=True)
    deleted_at = models.DateTimeField(null=True)


class ErasureDownloadEvent(models.Model):
    case = models.ForeignKey(ErasureDownload, on_delete=models.CASCADE, related_name="downloads")
    downloaded_at = models.DateTimeField()
