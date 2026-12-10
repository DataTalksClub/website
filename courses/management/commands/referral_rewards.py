"""Staff setup for a cohort's milestone rewards.

The cohort is ``<family-slug>/<cohort-identifier>``, as in its URL.  The
command holds no reward data of its own: every title, threshold and file comes
from its arguments.

    manage.py referral_rewards show data-engineering-zoomcamp/2027
    manage.py referral_rewards configure data-engineering-zoomcamp/2027 \
        --campaign de-zoomcamp [--publish|--unpublish]
    manage.py referral_rewards add data-engineering-zoomcamp/2027 \
        --threshold 3 --kind event --title "..."
    manage.py referral_rewards link-event <reward id> <event public id>
    manage.py referral_rewards upload <reward id> <path> [--content-type application/pdf]
    manage.py referral_rewards release <reward id> [--undo]

``link-event`` also sets the event's registration rule to this cohort's
referral gate at the reward's threshold (``events.admin_services``), so the
event seat and the reward unlock on the same count.  ``show`` lists what still
blocks each reward.
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from courses.models import Cohort, RegistrationCampaign
from courses.models.referral_rewards import ReferralReward, ReferralRewardSet
from courses.services.referral_progress import referral_scope, reward_readiness


def _cohort(spec: str) -> Cohort:
    family, _, identifier = spec.partition("/")
    cohort = (
        Cohort.objects.select_related("course")
        .filter(course__slug=family, identifier=identifier)
        .first()
    )
    if cohort is None:
        raise CommandError(f"No cohort {spec!r} (expected <family-slug>/<cohort-identifier>).")
    return cohort


def _reward(reward_id: int) -> ReferralReward:
    reward = (
        ReferralReward.objects.select_related("reward_set__cohort__course", "reward_set__campaign")
        .defer("file_bytes")
        .filter(pk=reward_id)
        .first()
    )
    if reward is None:
        raise CommandError(f"No reward {reward_id}.")
    return reward


class Command(BaseCommand):
    help = "Configure a cohort's referral milestone rewards."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        show = sub.add_parser("show")
        show.add_argument("cohort")
        configure = sub.add_parser("configure")
        configure.add_argument("cohort")
        configure.add_argument("--campaign", required=True, help="Registration campaign slug.")
        publish = configure.add_mutually_exclusive_group()
        publish.add_argument("--publish", action="store_true")
        publish.add_argument("--unpublish", action="store_true")
        add = sub.add_parser("add")
        add.add_argument("cohort")
        add.add_argument("--threshold", type=int, required=True)
        add.add_argument("--kind", choices=ReferralReward.Kind.values, required=True)
        add.add_argument("--title", required=True)
        add.add_argument("--description", default="")
        add.add_argument("--position", type=int, default=0)
        link = sub.add_parser("link-event")
        link.add_argument("reward_id", type=int)
        link.add_argument("event_public_id", type=int)
        upload = sub.add_parser("upload")
        upload.add_argument("reward_id", type=int)
        upload.add_argument("path")
        upload.add_argument("--content-type", default="")
        release = sub.add_parser("release")
        release.add_argument("reward_id", type=int)
        release.add_argument("--undo", action="store_true")

    def handle(self, *args, **options):
        action = options["action"]
        handler = getattr(self, "_" + action.replace("-", "_"))
        try:
            with transaction.atomic():
                handler(options)
        except ValidationError as error:
            raise CommandError("; ".join(error.messages)) from error

    def _show(self, options):
        cohort = _cohort(options["cohort"])
        scope = referral_scope(cohort)
        if scope is None:
            self.stdout.write("No registration campaign registers for this cohort.")
            return
        reward_set = scope.reward_set
        self.stdout.write(f"cohort {cohort.pk} campaign {scope.campaign.slug}")
        self.stdout.write(f"accepting invites: {scope.accepting_invites}")
        if reward_set is None:
            self.stdout.write("no reward set")
            return
        self.stdout.write(f"reward set {reward_set.pk} published: {reward_set.published}")
        for reward in reward_set.rewards.select_related("event").defer("file_bytes"):
            issues, _url = reward_readiness(reward, scope)
            state = "ready" if not issues else "not ready: " + " ".join(issues)
            self.stdout.write(
                f"  #{reward.pk} at {reward.threshold}: {reward.kind} {reward.title!r} - {state}"
            )

    def _configure(self, options):
        cohort = _cohort(options["cohort"])
        campaign = RegistrationCampaign.objects.filter(slug=options["campaign"]).first()
        if campaign is None:
            raise CommandError(f"No registration campaign {options['campaign']!r}.")
        reward_set, created = ReferralRewardSet.objects.get_or_create(
            cohort=cohort, defaults={"campaign": campaign}
        )
        reward_set.campaign = campaign
        if options["publish"]:
            reward_set.published = True
        elif options["unpublish"]:
            reward_set.published = False
        reward_set.save()
        verb = "created" if created else "updated"
        self.stdout.write(
            f"{verb} reward set {reward_set.pk}: campaign {campaign.slug}, "
            f"published {reward_set.published}"
        )

    def _add(self, options):
        cohort = _cohort(options["cohort"])
        reward_set = ReferralRewardSet.objects.filter(cohort=cohort).first()
        if reward_set is None:
            raise CommandError("Run 'configure' for this cohort first.")
        if options["threshold"] < 1:
            raise CommandError("--threshold must be at least 1.")
        reward = ReferralReward(
            reward_set=reward_set,
            threshold=options["threshold"],
            kind=options["kind"],
            title=options["title"],
            description=options["description"],
            position=options["position"],
        )
        reward.full_clean(exclude=["file_bytes"])
        reward.save()
        self.stdout.write(f"added reward {reward.pk}: {reward}")

    def _link_event(self, options):
        from community_base.events.models import Event

        from events.admin_services import set_course_referral_rule

        reward = _reward(options["reward_id"])
        if reward.kind != ReferralReward.Kind.EVENT:
            raise CommandError("Only an event reward links an event.")
        event = Event.objects.filter(public_id=options["event_public_id"]).first()
        if event is None:
            raise CommandError(f"No event with public id {options['event_public_id']}.")
        reward_set = reward.reward_set
        set_course_referral_rule(
            event,
            campaign_slug=reward_set.campaign.slug,
            cohort_slug=reward_set.cohort.slug,
            threshold=reward.threshold,
        )
        reward.event = event
        reward.save(update_fields=["event", "updated_at"])
        self.stdout.write(
            f"linked reward {reward.pk} to event {event.public_id}; its registration rule is "
            f"now {reward.threshold} verified invites to cohort {reward_set.cohort_id}"
        )

    def _upload(self, options):
        reward = _reward(options["reward_id"])
        path = Path(options["path"])
        if not path.is_file():
            raise CommandError(f"No file at {path}.")
        content_type = options["content_type"] or (
            mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        reward.set_file(name=path.name, content_type=content_type, data=path.read_bytes())
        reward.save()
        self.stdout.write(
            f"stored {reward.file_size} bytes for reward {reward.pk} (sha256 {reward.file_sha256})"
        )

    def _release(self, options):
        reward = _reward(options["reward_id"])
        reward.released = not options["undo"]
        reward.save(update_fields=["released", "updated_at"])
        self.stdout.write(f"reward {reward.pk} released: {reward.released}")
