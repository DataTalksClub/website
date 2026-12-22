"""Sync the projects directory from DataTalksClub/content into the catalogue."""

from pathlib import PurePosixPath

from community_base.content_sync.orchestration import UpsertResult
from community_base.content_sync.parsers import SourceItem, register_parser
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

from content import projection_helpers as builder

from . import base

SOURCE_SLUG = "dtc-content"
OTHER_PROJECTS_KIND = "other_projects_page"
SOURCE_FILE = "other-projects.yaml"
STABLE_KEY = "other-projects"
PUBLIC_PATH = "/projects/"
_validate_url = URLValidator(schemes=["https"])


class OtherProjectsParser:
    def discover(self, checkout, source):
        if source.slug != SOURCE_SLUG or PurePosixPath(SOURCE_FILE) not in checkout.files():
            return []
        raw = builder._load_yaml(base.snapshot_path(checkout, SOURCE_FILE))
        if not isinstance(raw, list) or not raw:
            base.fail("projects directory must contain a list of projects", SOURCE_FILE)
        projects = []
        for project in raw:
            if not isinstance(project, dict) or set(project) != {"title", "description", "url"}:
                base.fail("projects directory entry rejected", SOURCE_FILE)
            title = builder._string(project["title"], field="project title", maximum=100)
            description = builder._string(
                project["description"], field="project description", maximum=240
            )
            url = builder._string(project["url"], field="project URL", maximum=2048)
            try:
                _validate_url(url)
            except ValidationError:
                base.fail("projects directory entry has an invalid HTTPS URL", SOURCE_FILE)
            projects.append({"title": title, "description": description, "url": url})
        checksum = base.checksum_of(checkout, SOURCE_FILE)
        record = {
            "projects": projects,
            "public_path": PUBLIC_PATH,
            "provenance": builder._provenance(
                repository="DataTalksClub/content",
                revision=checkout.commit_sha,
                source_path=SOURCE_FILE,
                source_key=STABLE_KEY,
                checksum=checksum,
            ),
        }
        return [SourceItem(STABLE_KEY, SOURCE_FILE, {"record": record, "checksum": checksum})]

    def upsert(self, item, source, media):
        document, action = base.upsert_document(
            source,
            content_kind=OTHER_PROJECTS_KIND,
            stable_key=STABLE_KEY,
            slug=STABLE_KEY,
            title="Our other projects",
            summary="",
            public_path=PUBLIC_PATH,
            source_path=SOURCE_FILE,
            checksum=item.data["checksum"],
            record=item.data["record"],
        )
        return UpsertResult(document, action)

    def soft_delete_missing(self, seen_keys, source):
        if source.slug != SOURCE_SLUG:
            return 0
        return base.delete_missing(source, OTHER_PROJECTS_KIND, seen_keys)


register_parser(OTHER_PROJECTS_KIND, OtherProjectsParser())
