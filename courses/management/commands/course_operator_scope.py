"""Manage per-course Studio operator scopes without manual shell writes."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from courses.models import Course
from courses.services.operator_scopes import (
    grant_course_operator_scope,
    list_course_operator_scopes,
    revoke_course_operator_scope,
)


def _resolve_user(*, user_id: int | None, email: str | None):
    user_model = get_user_model()
    if user_id is not None and email:
        raise CommandError("Pass either --user-id or --email, not both.")
    if user_id is not None:
        user = user_model.objects.filter(pk=user_id).first()
        if user is None:
            raise CommandError(f"User {user_id} not found.")
        return user
    if email:
        user = user_model.objects.filter(email__iexact=email.strip()).first()
        if user is None:
            raise CommandError("No user found matching the supplied email.")
        return user
    raise CommandError("Specify --user-id or --email.")


def _resolve_course(slug: str) -> Course:
    course = Course.objects.filter(slug=slug.strip()).first()
    if course is None:
        raise CommandError(f"Course '{slug}' not found.")
    return course


class Command(BaseCommand):
    help = "Grant, revoke, or list per-course Studio operator scopes."

    def add_arguments(self, parser) -> None:
        subparsers = parser.add_subparsers(dest="action", required=True)

        grant_parser = subparsers.add_parser("grant", help="Grant operator scope on a course.")
        grant_parser.add_argument("--user-id", type=int, default=None)
        grant_parser.add_argument("--email", type=str, default=None)
        grant_parser.add_argument("--course", type=str, required=True, help="Course family slug.")
        grant_parser.add_argument(
            "--no-ensure-staff",
            action="store_true",
            help="Do not set is_staff=True on the user.",
        )

        revoke_parser = subparsers.add_parser("revoke", help="Revoke operator scope on a course.")
        revoke_parser.add_argument("--user-id", type=int, default=None)
        revoke_parser.add_argument("--email", type=str, default=None)
        revoke_parser.add_argument("--course", type=str, required=True, help="Course family slug.")

        list_parser = subparsers.add_parser("list", help="List per-course operator scopes.")
        list_parser.add_argument("--user-id", type=int, default=None)
        list_parser.add_argument("--email", type=str, default=None)
        list_parser.add_argument("--course", type=str, default=None, help="Course family slug.")

    def handle(self, *args, **options) -> None:
        action = options["action"]
        if action == "grant":
            user = _resolve_user(user_id=options["user_id"], email=options["email"])
            course = _resolve_course(options["course"])
            _scope, created = grant_course_operator_scope(
                user,
                course,
                ensure_staff=not options["no_ensure_staff"],
            )
            verb = "Granted" if created else "Confirmed"
            self.stdout.write(
                f"{verb} course operator scope: user:{user.pk} -> {course.slug} "
                f"(is_staff={user.is_staff})"
            )
            return

        if action == "revoke":
            user = _resolve_user(user_id=options["user_id"], email=options["email"])
            course = _resolve_course(options["course"])
            removed = revoke_course_operator_scope(user, course)
            if removed:
                self.stdout.write(f"Revoked course operator scope: user:{user.pk} -> {course.slug}")
            else:
                self.stdout.write(
                    f"No course operator scope present for user:{user.pk} -> {course.slug}"
                )
            return

        if action == "list":
            user = (
                _resolve_user(user_id=options["user_id"], email=options["email"])
                if (options["user_id"] is not None or options["email"])
                else None
            )
            course_filter = _resolve_course(options["course"]) if options["course"] else None
            scopes = list(list_course_operator_scopes(user=user, course=course_filter))
            if not scopes:
                self.stdout.write("No course operator scopes found.")
                return
            for scope in scopes:
                self.stdout.write(
                    f"user:{scope.user_id} -> {scope.course.slug} "
                    f"(is_staff={scope.user.is_staff}, active={scope.user.is_active})"
                )
