from __future__ import annotations

from dataclasses import dataclass

from django.apps import apps
from django.contrib.auth import get_user_model


@dataclass(frozen=True, slots=True)
class AccountRelationSpec:
    model_label: str
    field_name: str
    handling: str

    @property
    def key(self) -> str:
        return f"{self.model_label}.{self.field_name}"


_MANDATORY_RELATIONS = (
    # Slack questionnaire/membership belong to the surviving account. One-to-one
    # collisions fail a merge closed; approval and decision actors remain provenance.
    AccountRelationSpec("slack_access.Application", "user", "reparent"),
    AccountRelationSpec("slack_access.Membership", "user", "reparent"),
    AccountRelationSpec("slack_access.RulesAcknowledgement", "user", "reparent"),
    # The code-first intent waits for its own account's email verification and
    # is never transferred: a merge leaves it on the absorbed account (which
    # completes nothing), erasure removes it with the account (OneToOne CASCADE).
    AccountRelationSpec("slack_access.SlackPendingCodeJoin", "user", "no_handling_required"),
    AccountRelationSpec("slack_access.Application", "approved_by", "provenance_alias"),
    AccountRelationSpec("slack_access.Decision", "actor", "provenance_alias"),
    AccountRelationSpec("slack_access.InviteDestination", "rotated_by", "provenance_alias"),
    AccountRelationSpec("slack_access.LinkedInEvidence", "reviewed_by", "provenance_alias"),
    AccountRelationSpec("slack_access.MemberJoinEvent", "matched_user", "reparent"),
    AccountRelationSpec("slack_access.MemberJoinEvent", "outcome_recorded_by", "provenance_alias"),
    AccountRelationSpec("slack_access.JoinFlowAppeal", "decided_by", "provenance_alias"),
    # A Slack join code's creator is staff provenance, like a partner code's.
    # The seats kept per request (SlackJoinCodeUse) carry no account of their
    # own: they follow the reparented Application they belong to.
    AccountRelationSpec("slack_access.SlackJoinCode", "created_by", "provenance_alias"),
    AccountRelationSpec(
        "accounts.User_groups",
        "user",
        "source_authority_only",
    ),
    AccountRelationSpec(
        "accounts.User_user_permissions",
        "user",
        "source_authority_only",
    ),
    AccountRelationSpec("admin.LogEntry", "user", "provenance_alias"),
    AccountRelationSpec(
        "management_auth.APIPrincipal",
        "user",
        "disable_source_principal",
    ),
    AccountRelationSpec(
        "management_auth.APIPrincipal",
        "created_by",
        "provenance_alias",
    ),
    AccountRelationSpec(
        "management_auth.APICredential",
        "created_by",
        "provenance_alias",
    ),
    AccountRelationSpec("core.AuditEvent", "actor", "provenance_alias"),
    AccountRelationSpec("core.StaffSession", "user", "reparent"),
    AccountRelationSpec("core.Operation", "actor", "provenance_alias"),
    AccountRelationSpec("accounts.Token", "user", "compatibility_alias"),
    # Ephemeral index of active Django session keys for O(user sessions)
    # revocation; absorbed accounts' sessions are never transferred to a survivor.
    AccountRelationSpec("accounts.UserSession", "user", "no_handling_required"),
    # Login keys follow their source rows via transactional database triggers.
    # Reparenting keys separately could assign a disputed email to a survivor.
    AccountRelationSpec("accounts.LoginIdentity", "user", "no_handling_required"),
    # Durable per-member resource download history (shown in Account Settings
    # under Downloads and on /resources/<slug>). Follows the surviving account;
    # the (user, download_slug) unique constraint fails a merge closed on
    # collision, matching courses.Enrollment and courses.UnitReadState.
    AccountRelationSpec("accounts.ResourceDownload", "user", "reparent"),
    AccountRelationSpec("courses.CourseRegistration", "user", "reparent"),
    # A 24-hour claim link is bound to the account that asked for it; the row
    # is also that account's rate-limit ledger. Neither moves to a survivor.
    AccountRelationSpec("courses.RegistrationClaim", "user", "no_handling_required"),
    # Scoped Studio grants are authority, with the same merge policy as
    # groups and user permissions. The grantor is audit provenance.
    AccountRelationSpec("courses.CourseOperatorScope", "user", "source_authority_only"),
    AccountRelationSpec("courses.CourseOperatorScope", "granted_by", "provenance_alias"),
    AccountRelationSpec("courses.Enrollment", "student", "reparent"),
    AccountRelationSpec("courses.Submission", "student", "reparent"),
    AccountRelationSpec("courses.ProjectSubmission", "student", "reparent"),
    AccountRelationSpec("courses.LeaderboardComplaint", "reporter", "reparent"),
    AccountRelationSpec("courses.LeaderboardComplaint", "resolved_by", "reparent"),
    AccountRelationSpec("courses.ProjectVote", "voter", "reparent"),
    AccountRelationSpec("courses.UserWrappedStatistics", "user", "reparent"),
    AccountRelationSpec("courses.WrappedShare", "user", "reparent"),
    # The member's personal invite code (the ?ref= in their invite links)
    # follows the person, so links already shared keep attributing.
    AccountRelationSpec("courses.InviteCode", "user", "reparent"),
    # A survey response the member filled in (and its shareable tree) follows
    # the person, like their registrations.
    AccountRelationSpec("surveys.SurveyResponse", "user", "reparent"),
    # A partner-code redemption attributes the person's signup; it follows the
    # surviving account (a (code, user) collision fails the merge closed). The
    # code's creator is staff provenance.
    AccountRelationSpec("partners.PartnerRedemption", "user", "reparent"),
    AccountRelationSpec("partners.PartnerCode", "created_by", "provenance_alias"),
    # The onboarding requests follow the person.
    AccountRelationSpec("onboarding.PendingIntent", "user", "reparent"),
    AccountRelationSpec("account.EmailAddress", "user", "verified_only"),
    AccountRelationSpec("socialaccount.SocialAccount", "user", "verified_only"),
    # D3.3: the rest of this tuple was found by deriving the guard from
    # ``User._meta.related_objects`` instead of trusting this list to be
    # exhaustive (see ``unclassified_account_relations`` below). Every one of
    # these predates D3.3; none of them is the two relations that issue was
    # filed about (those live in ACCOUNT_EXTENSION_MODELS, not here). Each is
    # classified on its own rather than exempted as a group.
    #
    # The shared ``community_base.events`` app has owned the "events" label
    # and taken live writes since D4.1 (see website/settings/base.py), so a
    # merge must move a person's registrations the same way it already moves
    # ``courses.Enrollment``/``courses.CourseRegistration`` rows.
    AccountRelationSpec("events.EventRegistration", "user", "reparent"),
    AccountRelationSpec("events.SeriesRegistration", "user", "reparent"),
    AccountRelationSpec("events.SeriesOccurrenceOptOut", "user", "reparent"),
    # community_base.mail's EmailDelivery has taken real writes since D1.2b
    # (course_management/package_mail.py sends five production purposes
    # through it). idempotency_key is globally unique, not scoped to the
    # recipient, so reparenting never collides with it.
    AccountRelationSpec("cb_mail.EmailDelivery", "recipient_user", "reparent"),
    # Package Studio notes are durable member-owned account data. The note
    # follows the surviving account; its author is audit provenance, matching
    # the site's other nullable actor relations.
    AccountRelationSpec("cb_studio.MemberNote", "member", "reparent"),
    AccountRelationSpec("cb_studio.MemberNote", "created_by", "provenance_alias"),
    # community_base.coursework/curriculum are installed but explicitly not
    # yet served (website/settings/base.py: "Nothing serves from these
    # tables until the D5.2 route flip"; scripts/prod/import_shared_course_platform.py
    # is their only writer, and it has not run). Each one mirrors an
    # already-reparented ``courses.*`` model field-for-field, so classifying
    # them "reparent" now is a no-op today and correct without a follow-up
    # once D5.1/D5.2 land -- the alternative, leaving them for that phase to
    # notice, is exactly the kind of drift this issue exists to close.
    AccountRelationSpec("cb_coursework.CourseRegistration", "user", "reparent"),
    AccountRelationSpec("cb_coursework.Submission", "student", "reparent"),
    AccountRelationSpec("cb_coursework.ProjectSubmission", "student", "reparent"),
    AccountRelationSpec("cb_coursework.LeaderboardComplaint", "reporter", "reparent"),
    AccountRelationSpec("cb_coursework.LeaderboardComplaint", "resolved_by", "reparent"),
    AccountRelationSpec("cb_coursework.ProjectVote", "voter", "reparent"),
    AccountRelationSpec("cb_coursework.UserWrappedStatistics", "user", "reparent"),
    # These user links identify the certificate owner. Move both with the
    # enrollment so retry eligibility and correction history stay aligned.
    AccountRelationSpec("cb_coursework.ProfileNameCorrectionAudit", "user", "reparent"),
    AccountRelationSpec("cb_coursework.CertificateReissueItem", "user", "reparent"),
    AccountRelationSpec("cb_curriculum.Enrollment", "user", "reparent"),
    AccountRelationSpec("cb_curriculum.UnitProgress", "user", "reparent"),
    # courses.UnitReadState/SharedLessonReadState are live per-account read
    # markers (courses/services/unit_read_state.py, member_home.py). Each
    # carries a unique constraint on (user, unit)/(user, shared_lesson), the
    # same shape ``courses.Enrollment``'s already-accepted ``unique_together
    # = ["student", "course"]`` has under "reparent" today: a collision
    # aborts the whole merge with an IntegrityError inside the same
    # transaction rather than silently dropping a row, which is the existing
    # risk profile for every reparented relation, not a new one.
    AccountRelationSpec("courses.UnitReadState", "user", "reparent"),
    AccountRelationSpec("courses.SharedLessonReadState", "user", "reparent"),
    # Shared homework drafts are in-progress account data. Move a source
    # user's draft to the survivor; the (user, assignment_key) constraint
    # fails the merge closed if both accounts have a draft for one assignment.
    AccountRelationSpec("cb_homework_steps.HomeworkDraft", "user", "reparent"),
    # cb_api.APIKey.user: community_base.api is installed (website/settings
    # /base.py) but no urlconf, view, management command, or job in this
    # site ever includes its urls or imports the model -- website/urls.py
    # has no route for it. Nothing can create a row, so there is no row a
    # merge could lose. Revisit if this site ever wires the app in.
    AccountRelationSpec("cb_api.APIKey", "user", "no_handling_required"),
    # cb_device_login.DeviceGrant.approved_by records which admin approved a
    # CLI device grant. Grants are single-use and short-lived (ten minutes),
    # so a merge almost never meets a live one; the approver reference is
    # audit provenance either way and resolves through merge aliases like
    # the other actor relations, never reparented.
    AccountRelationSpec("cb_device_login.DeviceGrant", "approved_by", "provenance_alias"),
    # The Studio operator who last saved a cohort's signup events: audit
    # provenance like the other actor relations, resolved through merge
    # aliases rather than reparented.
    AccountRelationSpec("event_registrants.CohortSignupEvents", "updated_by", "provenance_alias"),
    # event_registrants.EventRegistrantIdentity.account is a nullable
    # OneToOne written only by scripts/prod/registrant_import.py and its
    # siblings, which resolve it by ``normalized_email`` against
    # ``accounts_user`` on every run (see the model's own docstring: "a
    # future import that matches this address onto a real account attaches
    # through the same account-first lookup on its next run"). A merge
    # reparenting it here would fight that reconciliation and, since the
    # field is a plain (non-unique-safe) OneToOne, could collide if the
    # survivor already has its own row; letting the next import re-resolve
    # both accounts to the one survivor is the correct convergence, not a
    # gap.
    AccountRelationSpec(
        "event_registrants.EventRegistrantIdentity",
        "account",
        "no_handling_required",
    ),
    # accounts_ext.AccountIdentityAlias.survivor is the merge's own ledger --
    # the row this relation lives on *is* the record of a previous merge, not
    # a fact about the survivor that a later merge could leave stale.
    # Reparenting it onto a new survivor when the current survivor is itself
    # later absorbed would rewrite the history it exists to preserve, in
    # place of the row a chained merge should add. Unlike the two
    # ``no_handling_required`` entries above, this table is *not* static
    # during an apply: every successful merge creates exactly one new row
    # here (the alias just recorded), so it needs the same append-only
    # evidence rule as the extension tables, not the plain-equality rule
    # ``no_handling_required`` gets -- see ``append_only_relation_keys``.
    AccountRelationSpec(
        "accounts_ext.AccountIdentityAlias",
        "survivor",
        "merge_ledger_append_only",
    ),
)

# The durable account is the user row plus its extension rows. The D3.1 field
# move took twelve fields off the user model; it did not take them out of the
# account, and the reviewed merge still decides ten of them
# (``scripts.prod.account_reconciliation.PROFILE_FIELDS``) while the identity
# window still turns on the other two. So the inventory enumerates all three
# models: a report that walked only the user model would quietly stop naming
# them, which is precisely what an operator reads this report to find out.
# The join column and each extension row's surrogate key are not account
# fields and are left out.
ACCOUNT_EXTENSION_MODELS: tuple[tuple[str, frozenset[str]], ...] = (
    ("accounts_ext.IdentityState", frozenset({"id", "user"})),
    ("courses.LearnerProfile", frozenset({"id", "user"})),
)


def _extension_join_field(model_label: str, skip: frozenset[str]) -> str:
    # The join column's name is not stored anywhere else; find it rather
    # than assume it is always "user" so a differently-named future
    # extension model does not silently miscount.
    User = get_user_model()
    model = apps.get_model(model_label)
    for name in skip:
        field = model._meta.get_field(name)
        if getattr(field, "related_model", None) is User:
            return name
    raise LookupError(f"{model_label} has no relation to the user model within {sorted(skip)!r}")


def _validate_relation(spec: AccountRelationSpec) -> None:
    model = apps.get_model(spec.model_label)
    field = model._meta.get_field(spec.field_name)
    if not (field.many_to_one or field.one_to_one) or field.related_model is not get_user_model():
        raise LookupError(f"{spec.key} must reference the account")


def installed_announcement_relations() -> tuple[AccountRelationSpec, ...]:
    """Service-announcement account relations, classified only where installed.

    Both are nullable ``SET_NULL`` foreign keys, so deleting an account never
    deletes announcement history.  The author is provenance (the announcement
    keeps its own text and audit trail; the author alias follows a merge), the
    recipient row keeps its own address and its account link follows the
    surviving account.  Pins that predate the models classify nothing, so the
    stale-entry guard stays quiet on them.
    """

    mail = apps.get_app_config("cb_mail")
    specs = []
    if mail.models.get("serviceannouncement") is not None:
        specs.append(
            AccountRelationSpec("cb_mail.ServiceAnnouncement", "author", "provenance_alias")
        )
    if mail.models.get("serviceannouncementrecipient") is not None:
        specs.append(
            AccountRelationSpec("cb_mail.ServiceAnnouncementRecipient", "user", "reparent")
        )
    for spec in specs:
        _validate_relation(spec)
    return tuple(specs)


def installed_account_relations() -> tuple[AccountRelationSpec, ...]:
    """Activate reviewed relations for installed models and fail closed on drift."""
    for spec in _MANDATORY_RELATIONS:
        _validate_relation(spec)
    optional = []
    curriculum = apps.get_app_config("cb_curriculum")
    if curriculum.models.get("courseenrollment") is not None:
        optional.append(AccountRelationSpec("cb_curriculum.CourseEnrollment", "user", "reparent"))
    mail = apps.get_app_config("cb_mail")
    if mail.models.get("sequenceenrollment") is not None:
        # A run authorizes mail only for its original account. Reparenting
        # would change the recipient and can collide with the survivor's run.
        optional.append(
            AccountRelationSpec("cb_mail.SequenceEnrollment", "user", "no_handling_required")
        )
    for spec in optional:
        _validate_relation(spec)
    return _MANDATORY_RELATIONS + tuple(optional) + installed_announcement_relations()


ACCOUNT_RELATIONS = installed_account_relations()
