"""Website approval and accountability; no provider secrets or raw events."""

import uuid
from datetime import timedelta

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Count, F, Q
from django.utils import timezone

from courses.models.cohort import CourseRegistration

#: How long one site-owned DTC invite stays redeemable, in the email and on the
#: request page alike. Unrelated to the upstream Slack destination's lifecycle.
DTC_INVITE_LIFETIME = timedelta(hours=24)


class Suspension(models.TextChoices):
    """Why a website suspension exists. Only ``join_flow`` can be appealed on the site."""

    NONE = "", "Not suspended"
    ABUSE = "abuse", "Moderation (abuse)"
    JOIN_FLOW = "join_flow", "Joined before completing approval"


class Membership(models.Model):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="slack_membership",
    )
    slack_user_id = models.CharField(max_length=32, unique=True)
    sponsor = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT)
    present = models.BooleanField(default=True)
    banned_at = models.DateTimeField(null=True, blank=True)
    #: Set together with ``banned_at``; blank on an older ban means moderation.
    suspension = models.CharField(max_length=16, choices=Suspension.choices, blank=True)
    observed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"slack-member:{self.pk}"


class Application(models.Model):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    HeardFrom = CourseRegistration.HeardFrom

    VOUCH_APPROVAL = "vouch"
    VOUCH_RENEWAL = "vouch_renewal"
    #: Approved on the spot through a time-boxed join code (``SlackJoinCode``):
    #: no sponsor, no profile step and no review, the same DTC invite.
    JOIN_CODE = "join_code"

    class State(models.TextChoices):
        PENDING = "pending", "Awaiting approval"
        APPROVED = "approved", "Approved"
        JOINED = "joined", "Joined Slack"
        REJECTED = "rejected", "Declined"
        BANNED = "banned", "Access revoked"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)
    sponsor = models.ForeignKey(Membership, null=True, blank=True, on_delete=models.PROTECT)
    vouch_key = models.UUIDField(default=uuid.uuid4, null=True, unique=True, editable=False)
    approval_source = models.CharField(max_length=16, blank=True)
    heard_from = models.CharField(
        max_length=16, choices=HeardFrom.choices, blank=True, default="", db_default=""
    )
    heard_from_other = models.CharField(max_length=255, blank=True, default="", db_default="")
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="slack_approvals",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    joined_at = models.DateTimeField(null=True, blank=True)
    redirect_digest = models.CharField(max_length=64, blank=True)
    redirect_issued_at = models.DateTimeField(null=True, blank=True)
    redirect_consumed_at = models.DateTimeField(null=True, blank=True)
    #: Why a ``banned`` application was revoked; blank on an older ban means moderation.
    suspension = models.CharField(max_length=16, choices=Suspension.choices, blank=True)
    #: When the applicant last saved the links shown on their vouch page
    #: (``SharedLink``). Null on a request made before that section existed.
    shared_links_saved_at = models.DateTimeField(null=True, blank=True)
    vouch_profile_consented_at = models.DateTimeField(null=True, blank=True)
    vouch_display_name = models.CharField(max_length=150, blank=True, default="")
    vouch_bio = models.TextField(blank=True, default="")
    #: The join code of the current approval; ``None`` for every other route.
    #: A code that approved a request cannot be deleted (disable it instead).
    join_code = models.ForeignKey(
        "SlackJoinCode", null=True, blank=True, on_delete=models.PROTECT, related_name="approvals"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        permissions = [
            ("review_applications", "Review Slack applications and join reports"),
            ("approve_on_staff_grounds", "Approve Slack applications on staff grounds"),
            ("ban_members", "Revoke Slack website access with accountability cascade"),
        ]

    def __str__(self):
        return f"slack-application:{self.pk}"

    @property
    def awaiting_manual_renewal(self):
        return self.state == self.State.PENDING and self.approval_source == self.VOUCH_APPROVAL

    @property
    def can_request_manual_renewal(self):
        return (
            self.state == self.State.APPROVED
            and self.approval_source == self.VOUCH_APPROVAL
            and self.joined_at is None
            and self.invite_expires_at is not None
            and self.invite_status() == "expired"
        )

    @property
    def invite_review_requested(self):
        """Whether the current consumed invite has an open manual review request.

        One ``request_invite_review`` Decision per consumption: a request made
        before the current ``redirect_consumed_at`` belongs to an earlier
        consumption and no longer counts.
        """

        if self.state != Application.State.APPROVED:
            return False
        if self.joined_at is not None:
            return False
        if self.redirect_consumed_at is None:
            return False
        return Decision.objects.filter(
            application=self,
            action="request_invite_review",
            created_at__gte=self.redirect_consumed_at,
        ).exists()

    @property
    def invite_expires_at(self):
        if not self.redirect_digest or self.redirect_issued_at is None:
            return None
        return self.redirect_issued_at + DTC_INVITE_LIFETIME

    def invite_status(self, now=None):
        """``active``, ``used`` or ``expired`` for the current DTC invite.

        ``active``: the invite can still take its account to Slack, whether or
        not it was opened before (``redirect_consumed_at`` is the first
        opening; only a recorded join clears the digest). ``used``: it was
        opened and can no longer be, without a join. ``expired`` also covers
        an approval with no invite yet (or one cleared by a join, ban or
        rejection).
        """

        expires_at = self.invite_expires_at
        if expires_at is not None and expires_at > (now or timezone.now()):
            return "active"
        if self.redirect_consumed_at:
            return "used"
        return "expired"


class LinkedInEvidence(models.Model):
    """The second approval route: proof of ownership of a verified LinkedIn profile.

    One row per application. The short one-time ``code`` is bound to that request
    and shown to the applicant, who publishes it in a public LinkedIn post; it is
    not a secret, so it is stored as is. A reviewer checks the submitted post and
    profile and records the outcome. Evidence never creates an invitation edge.
    """

    class Status(models.TextChoices):
        AWAITING = "awaiting", "Awaiting the applicant's post"
        SUBMITTED = "submitted", "Submitted for review"
        VERIFIED = "verified", "Verified by a reviewer"
        MISMATCHED = "mismatched", "Needs resubmission"

    class Issue(models.TextChoices):
        MISSING = "missing", "We could not find the post"
        PRIVATE = "private", "The post is not public"
        MISMATCHED = "mismatched", "The post does not match"
        #: A work-email verification alone does not count: the reviewer
        #: checks the profile for LinkedIn identity verification.
        UNVERIFIED = "unverified", "Your profile does not show identity verification"

    application = models.OneToOneField(
        Application, on_delete=models.CASCADE, related_name="linkedin_evidence"
    )
    code = models.CharField(max_length=16, unique=True)
    profile_url = models.URLField(max_length=500, blank=True)
    post_url = models.URLField(max_length=500, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.AWAITING)
    issue = models.CharField(max_length=16, choices=Issue.choices, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"slack-linkedin-evidence:{self.pk}"


class SharedLink(models.Model):
    """A snapshot of a link submitted for the request's vouch page."""

    class Kind(models.TextChoices):
        LINKEDIN = "linkedin", "LinkedIn profile"
        GITHUB = "github", "GitHub"
        X = "x", "X"
        WEBSITE = "website", "Website"
        # Historical values that the vouch page no longer presents.
        SLACK = "slack", "Slack profile"
        POST = "post", "Public post"

    application = models.ForeignKey(
        Application, on_delete=models.CASCADE, related_name="shared_links"
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    #: Normalized by ``shared_links``: ``https://``, without query or fragment.
    url = models.CharField(max_length=500)

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.UniqueConstraint(
                fields=["application", "kind", "url"], name="slack_shared_link_once"
            )
        ]

    def __str__(self):
        # Never the URL: a shared link is shown on the vouch page, not logged.
        return f"slack-shared-link:{self.pk}"


class JoinObservation(models.Model):
    slack_user_id = models.CharField(max_length=32, unique=True)
    inviter_slack_id = models.CharField(max_length=32, blank=True)
    classification = models.CharField(
        max_length=24,
        choices=[
            ("website_approved", "Website approved"),
            ("outside_flow", "Outside website approval"),
            ("historical", "Existing at monitoring baseline"),
            ("unknown", "Unresolved identity or join time"),
        ],
    )
    application = models.ForeignKey(Application, null=True, blank=True, on_delete=models.SET_NULL)
    observed_at = models.DateTimeField(auto_now_add=True)
    joined_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"slack-join:{self.pk}"


class MonitorState(models.Model):
    key = models.CharField(max_length=32, primary_key=True)
    baseline_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.key


class Decision(models.Model):
    application = models.ForeignKey(Application, on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=24)
    created_at = models.DateTimeField(auto_now_add=True)
    # The latest Slack observation for a request_invite_review decision.
    # A nonempty address means the provider reported a live pending invitation.
    slack_invite_checked_at = models.DateTimeField(null=True, blank=True)
    slack_invited_email = models.EmailField(blank=True, default="")
    # An operator action reported at source by the Dapier direct-add workflow.
    slack_added_email = models.EmailField(blank=True, default="")
    slack_added_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        permissions = [
            ("ingest_direct_additions", "Report completed Slack direct additions through Dapier"),
        ]

    def __str__(self):
        return f"slack-decision:{self.pk}"


class InviteDestination(models.Model):
    """The upstream shared Slack invite, encrypted at rest and never rendered back.

    This is the *upstream* destination with its own Slack-side lifecycle. It is
    distinct from the site's 24-hour, account-bound DTC invite on ``Application``.
    One row at most (``key="slack-invite"``); its absence means the deployment
    environment value applies.
    """

    key = models.CharField(max_length=32, primary_key=True, default="slack-invite")
    ciphertext = models.TextField()
    rotated_at = models.DateTimeField()
    rotated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        permissions = [
            (
                "manage_invite_destination",
                "Set or rotate the protected upstream Slack invite destination",
            ),
        ]

    def __str__(self):
        # Never the value: only its identity.
        return f"slack-invite-destination:{self.key}"


class ActionBucket(models.Model):
    subject_hash = models.CharField(max_length=64, primary_key=True)
    window_started_at = models.DateTimeField(db_index=True)
    hits = models.PositiveIntegerField(default=0)
    revision = models.PositiveBigIntegerField(default=0)

    def __str__(self):
        return "slack-action-counter"


class RosterSnapshot(models.Model):
    """One read of the complete Slack roster; only complete imports can be the baseline."""

    workspace_id = models.CharField(max_length=32)
    captured_at = models.DateTimeField()
    complete = models.BooleanField(default=False)
    is_baseline = models.BooleanField(default=False)
    failure = models.CharField(max_length=32, blank=True)
    # Aggregate counts only; never identities, emails or provider payloads.
    counts = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace_id"],
                condition=models.Q(is_baseline=True),
                name="slack_roster_one_baseline_per_workspace",
            ),
            models.CheckConstraint(
                condition=models.Q(is_baseline=False) | models.Q(complete=True),
                name="slack_roster_baseline_is_complete",
            ),
        ]

    def __str__(self):
        return f"slack-roster-snapshot:{self.pk}"


class RosterMember(models.Model):
    """Protected per-account Slack state, keyed by workspace and Slack member ID."""

    class SlackState(models.TextChoices):
        ACTIVE = "active", "Active"
        DEACTIVATED = "deactivated", "Deactivated"

    workspace_id = models.CharField(max_length=32)
    slack_user_id = models.CharField(max_length=32)
    membership = models.OneToOneField(
        Membership, on_delete=models.PROTECT, related_name="roster_account"
    )
    slack_state = models.CharField(max_length=16, choices=SlackState.choices)
    # Active human at the cutover baseline: already validated, no approval needed.
    baseline_validated = models.BooleanField(default=False)
    baseline_snapshot = models.ForeignKey(
        RosterSnapshot, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    last_snapshot = models.ForeignKey(
        RosterSnapshot, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    state_source = models.CharField(
        max_length=16, choices=[("roster", "Roster export"), ("moderator", "Moderator outcome")]
    )
    state_recorded_at = models.DateTimeField()
    moderator_ref = models.CharField(max_length=128, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace_id", "slack_user_id"], name="slack_roster_member_identity"
            )
        ]

    def __str__(self):
        return f"slack-roster-member:{self.pk}"


class InvitationEdge(models.Model):
    """Directed voucher -> invitee accountability; never deleted or reparented."""

    class Source(models.TextChoices):
        VOUCH = "vouch", "Member vouch"
        HISTORICAL = "historical_evidence", "Historical evidence"

    voucher = models.ForeignKey(
        Membership, on_delete=models.PROTECT, related_name="invitation_edges"
    )
    invitee = models.OneToOneField(
        Membership, on_delete=models.PROTECT, related_name="inviter_edge"
    )
    application = models.ForeignKey(
        Application, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    source = models.CharField(max_length=24, choices=Source.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(voucher=models.F("invitee")),
                name="slack_invitation_edge_not_self",
            )
        ]

    def __str__(self):
        return f"slack-invitation-edge:{self.pk}"


class MemberJoinEvent(models.Model):
    """One Slack ``team_join`` reported by the authenticated Dapier callback (#670).

    Idempotent twice over: one row per Slack ``event_id`` and one per
    (workspace, member). A redelivered or delayed event for the same member
    returns this row and never repeats an action. The reported email is used
    only transiently for matching; the row keeps the matched account id or the
    ambiguity flag, never the address.
    """

    class Classification(models.TextChoices):
        BASELINE = "baseline", "Baseline member"
        WEBSITE_APPROVED = "website_approved", "Website approved"
        REVIEW = "review", "Needs review"
        OUTSIDE_FLOW = "outside_flow", "Outside the approval flow"

    class IntendedAction(models.TextChoices):
        NONE = "none", "No action"
        REVIEW = "review", "Review"
        MODERATOR_BAN = "moderator_ban", "Moderator ban queue"

    class Enforcement(models.TextChoices):
        NOT_REQUESTED = "not_requested", "No ban requested"
        NOT_APPLICABLE = "not_applicable", "No ban needed"
        ENQUEUED = "enqueued", "Ban requested"

    class Suspension(models.TextChoices):
        """Progress of one enforced join through Moderator and the appeal (W4b)."""

        NONE = "", "None"
        REQUESTED = "requested", "Moderator item recorded, awaiting Slack deactivation"
        SUSPENDED = "suspended", "Slack deactivation confirmed, suspended"
        REINSTATING = "reinstating", "Appeal approved, awaiting Slack reactivation"
        REINSTATED = "reinstated", "Slack reactivation confirmed"

    class Notice(models.TextChoices):
        NONE = "", "Not sent"
        SENT = "sent", "Suspension email sent"
        NO_IDENTITY = "no_identity", "No DTC account matched: no email"
        NO_ADDRESS = "no_verified_address", "No verified address: no email"
        MODERATION_BAN = "moderation_ban", "Already under a moderation ban: no email"

    class Outcome(models.TextChoices):
        UNRECORDED = "", "Not recorded"
        LEGITIMATE = "confirmed_legitimate", "Confirmed legitimate"
        BYPASS = "confirmed_bypass", "Confirmed bypass"
        UNKNOWN = "unknown", "Unknown"

    event_id = models.CharField(max_length=128, unique=True)
    workspace_id = models.CharField(max_length=32)
    slack_user_id = models.CharField(max_length=32)
    event_time = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)
    classification = models.CharField(max_length=24, choices=Classification.choices)
    reason = models.CharField(max_length=32)
    intended_action = models.CharField(max_length=16, choices=IntendedAction.choices)
    enforcement = models.CharField(max_length=16, choices=Enforcement.choices)
    enforcement_requested_at = models.DateTimeField(null=True, blank=True)
    email_present = models.BooleanField(default=False)
    identity_ambiguous = models.BooleanField(default=False)
    matched_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    application = models.ForeignKey(
        Application, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    redeliveries = models.PositiveIntegerField(default=0)
    last_redelivered_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=24, choices=Outcome.choices, blank=True, default="")
    outcome_recorded_at = models.DateTimeField(null=True, blank=True)
    outcome_recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    # --- Enforcement (W4b): the Moderator item and the confirmed Slack result. ---
    #: ``join-<sha256>``: the one Moderator item for this (workspace, member).
    moderator_id = models.CharField(max_length=80, blank=True)
    moderator_recorded_at = models.DateTimeField(null=True, blank=True)
    #: A fixed code for a failed enqueue or confirmation check.
    moderator_error = models.CharField(max_length=32, blank=True)
    suspension = models.CharField(max_length=16, choices=Suspension.choices, blank=True, default="")
    #: Last confirmed Slack status (``deactivated`` or ``active``).
    slack_status = models.CharField(max_length=16, blank=True)
    slack_checked_at = models.DateTimeField(null=True, blank=True)
    last_polled_at = models.DateTimeField(null=True, blank=True)
    deactivation_confirmed_at = models.DateTimeField(null=True, blank=True)
    reactivation_confirmed_at = models.DateTimeField(null=True, blank=True)
    notice = models.CharField(max_length=24, choices=Notice.choices, blank=True, default="")
    notice_recorded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace_id", "slack_user_id"], name="slack_member_join_identity"
            )
        ]
        indexes = [models.Index(fields=["classification"], name="slack_member_join_class")]
        permissions = [
            ("ingest_member_joins", "Report Slack member joins through the join callback"),
        ]

    def __str__(self):
        return f"slack-member-join:{self.pk}"

    @property
    def ban_status(self) -> str:
        if self.enforcement in self.Enforcement.values:
            return self.enforcement
        return self.Enforcement.NOT_REQUESTED


class JoinFlowAppeal(models.Model):
    """The appeal of one join-flow suspension (#670 W4b); abuse bans have none.

    Opened when the Slack deactivation is confirmed for a join matched to a DTC
    account. The evidence is the account's own Slack request (``application``):
    a member vouch or reviewed LinkedIn ownership evidence, as for a new request.
    Staff approve or decline. Approval asks Moderator to reactivate the same
    Slack account; the outcome email follows the confirmed result.
    """

    class State(models.TextChoices):
        OPEN = "open", "Open"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"

    join = models.OneToOneField(MemberJoinEvent, on_delete=models.CASCADE, related_name="appeal")
    application = models.ForeignKey(
        Application, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    state = models.CharField(max_length=16, choices=State.choices, default=State.OPEN)
    route = models.CharField(
        max_length=16, blank=True, choices=[("vouch", "Member vouch"), ("linkedin", "LinkedIn")]
    )
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    reinstatement_requested_at = models.DateTimeField(null=True, blank=True)
    outcome_notified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"slack-join-appeal:{self.pk}"


class RulesAcknowledgement(models.Model):
    """When a person ticked the three community-rules boxes on the Slack join form.

    One row per account: the first acknowledgement is kept, a later submit does
    not move it. ``documents`` names the guideline pages the boxes linked to.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    acknowledged_at = models.DateTimeField(default=timezone.now)
    documents = models.JSONField(default=list)

    def __str__(self):
        return f"slack-rules-acknowledgement:{self.pk}"


class SlackJoinCodeQuerySet(models.QuerySet):
    """Counts for list pages: one query annotates every code's seats."""

    def with_counts(self):
        """Annotate ``_joined_count``/``_reserved_count`` so the code properties cost no query."""
        from .join_codes import live_seat_q

        now = timezone.now()
        return self.annotate(
            _joined_count=Count(
                "uses", filter=Q(uses__state=SlackJoinCodeUse.State.JOINED), distinct=True
            ),
            _reserved_count=Count(
                "uses",
                filter=live_seat_q(now, prefix="uses__", code_ref=F("pk")),
                distinct=True,
            ),
        )


class SlackJoinCode(models.Model):
    """A short secret the owner shares for a while (a stream, a course session).

    The third way into Slack, after a member vouch and LinkedIn evidence: it
    admits whoever types it while it is enabled, without a sponsor, a profile
    step or a review. Unlike a member invitation it admits many people, and
    unlike a partner code it grants access instead of attributing a signup.
    Only the SHA-256 digest of the normalized code is stored (``join_codes``);
    the code itself is never persisted, rendered back or logged.

    ``max_joins`` caps the people it admits (``None``: unlimited). Capacity is
    counted in seats (``SlackJoinCodeUse``): reserved when an invitation is
    issued, released when that invitation lapses, and deducted only when the
    Slack join is confirmed (``join_codes.confirm_code_join``).
    """

    label = models.CharField(max_length=120)
    digest = models.CharField(max_length=64, unique=True)
    starts_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    max_joins = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)]
    )
    enabled = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    objects = SlackJoinCodeQuerySet.as_manager()

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(expires_at__gt=models.F("starts_at")),
                name="slack_join_code_window_order",
            ),
            models.CheckConstraint(
                condition=models.Q(max_joins__isnull=True) | models.Q(max_joins__gte=1),
                name="slack_join_code_max_joins_positive",
            ),
        ]

    def __str__(self):
        # Never the label: a label may name the code. Identity only.
        return f"slack-join-code:{self.pk}"

    def usable_at(self, now=None):
        """Whether a request made at ``now`` may use it: enabled and inside its window."""
        current = now or timezone.now()
        return self.enabled and self.starts_at <= current < self.expires_at

    @property
    def joined_count(self) -> int:
        """People whose Slack membership was confirmed through this code."""
        if hasattr(self, "_joined_count"):
            return self._joined_count
        return self.uses.filter(state=SlackJoinCodeUse.State.JOINED).count()

    @property
    def reserved_count(self) -> int:
        """Seats held by invitations that can still lead to a Slack join."""
        from .join_codes import live_seat_q

        if hasattr(self, "_reserved_count"):
            return self._reserved_count
        return self.uses.filter(live_seat_q(timezone.now(), code_ref=F("code_id"))).count()

    @property
    def remaining(self):
        """Seats still free, or ``None`` when the code is unlimited."""
        if self.max_joins is None:
            return None
        return max(0, self.max_joins - self.joined_count - self.reserved_count)


class SlackJoinCodeUse(models.Model):
    """One request's use of one join code: a seat, reserved at approval.

    The row is created when the code's approval issues its DTC invite and is
    unique per (code, request), so one account counts once per code however
    often it submits or the join is reported again. It carries no identity of
    its own: the account is the request's (``application``), which account
    erasure and merges handle. Whether a ``reserved`` seat is still held is
    derived from the invitation it belongs to (``join_codes.live_seat_q``): it
    lapses with the invite and ends with a ban, a renewal or a decline, without
    a write of its own. Only a confirmed Slack membership turns it into
    ``joined``; that is the one moment the code is deducted.
    """

    class State(models.TextChoices):
        RESERVED = "reserved", "Invitation issued, seat held"
        JOINED = "joined", "Joined Slack"
        RELEASED = "released", "Invitation lapsed, seat released"

    code = models.ForeignKey(SlackJoinCode, on_delete=models.PROTECT, related_name="uses")
    application = models.ForeignKey(
        Application, null=True, on_delete=models.SET_NULL, related_name="join_code_uses"
    )
    state = models.CharField(max_length=8, choices=State.choices, default=State.RESERVED)
    reserved_at = models.DateTimeField(default=timezone.now)
    joined_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["code", "application"], name="slack_join_code_once")
        ]
        indexes = [models.Index(fields=["code", "state"], name="slack_join_code_use_state")]

    def __str__(self):
        return f"slack-join-code-use:{self.pk}"


class SlackPendingCodeJoin(models.Model):
    """A code entered before the account step, waiting for its email verification.

    Written only after the typed code validated (never a seat, never an
    approval): one row per account, holding the code by reference and whether
    the person ticked the community rules in that same submit. The completing
    join revalidates the code (``join_code_approval.join_with_code_digest``),
    so an expiry, a revocation or a full code between the submit and the
    verification costs nothing. The row is deleted when the join completes, or
    definitively fails; only a never-verified account leaves one behind.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="slack_pending_code_join",
    )
    #: The SHA-256 digest of the validated code (``join_codes``): completion
    #: resolves the row by it, so a pending join never needs the code back.
    digest = models.CharField(max_length=64)
    rules_accepted = models.BooleanField(
        default=False,
        help_text="The person ticked the community-rules boxes with this code.",
    )
    #: The account owes the shared community profile before its invitation goes
    #: out. Set only when the row was written at signup time for a newly created
    #: account (``join_code_pending.persist_signup_intent``): a fresh account
    #: has no profile yet, so completion waits for the profile step
    #: (``/accounts/welcome/``) as well as the verified address. An existing
    #: account keeps ``False`` -- its direct path asks nothing more.
    profile_required = models.BooleanField(
        default=False,
        help_text="Require a community profile before inviting.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        # Never the label: a label may name the code. Identity only.
        return f"slack-pending-code-join:{self.pk}"
