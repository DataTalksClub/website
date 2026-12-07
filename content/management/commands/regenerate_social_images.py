"""Redraw in-app social cards (``content.social_images``).

    manage.py regenerate_social_images --all
    manage.py regenerate_social_images --kind event --key 428
    manage.py regenerate_social_images --kind page --key home

A page names its card by a digest of the card's content, so a changed title
already yields a new picture on the next request; this is for a drawing change
that did not bump ``TEMPLATE_VERSION``, or to warm every card ahead of traffic.
Prints one line per card: subject, digest URL path, bytes and render time.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from content.social_images.store import regenerate
from content.social_images.subjects import KINDS, all_subjects, image_path


class Command(BaseCommand):
    help = "Regenerate one in-app social image (--kind/--key) or all of them (--all)."

    def add_arguments(self, parser):
        parser.add_argument("--kind", choices=KINDS)
        parser.add_argument("--key")
        parser.add_argument("--all", action="store_true", dest="every")

    def handle(self, *args, **options):
        if options["every"]:
            if options["kind"] or options["key"]:
                raise CommandError("--all takes no --kind/--key.")
            subjects = list(all_subjects())
        elif options["kind"] and options["key"]:
            subjects = [(options["kind"], str(options["key"]))]
        else:
            raise CommandError("Pass --kind and --key, or --all.")
        drawn = 0
        for kind, key in subjects:
            stored = regenerate(kind, key)
            if stored is None:
                self.stderr.write(f"{kind}:{key} no such subject")
                continue
            drawn += 1
            self.stdout.write(
                f"{kind}:{key} {image_path(kind, key, stored.digest)} "
                f"{len(stored.png)} bytes {stored.render_ms} ms"
            )
        if not drawn:
            raise CommandError("No social image was regenerated.")
        self.stdout.write(self.style.SUCCESS(f"Regenerated {drawn} social images."))
