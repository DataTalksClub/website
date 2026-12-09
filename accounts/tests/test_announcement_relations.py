"""Service-announcement relations are classified exactly where the models exist."""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from accounts import identity_relations
from core.cache_policy import ANNOUNCEMENT_ROUTE_CLASSES, announcement_route_classes
from core.cache_policy import PRIVATE_DYNAMIC


class AnnouncementRelationClassificationTests(SimpleTestCase):
    def _specs(self, model_names: set[str]):
        config = SimpleNamespace(models={name: object() for name in model_names})
        with (
            mock.patch.object(identity_relations.apps, "get_app_config", return_value=config),
            mock.patch.object(identity_relations, "_validate_relation"),
        ):
            return identity_relations.installed_announcement_relations()

    def test_nothing_is_classified_on_a_pin_without_the_models(self):
        self.assertEqual(self._specs(set()), ())

    def test_both_relations_are_classified_when_the_models_are_installed(self):
        specs = {
            spec.key: spec.handling
            for spec in self._specs({"serviceannouncement", "serviceannouncementrecipient"})
        }
        self.assertEqual(
            specs,
            {
                "cb_mail.ServiceAnnouncement.author": "provenance_alias",
                "cb_mail.ServiceAnnouncementRecipient.user": "reparent",
            },
        )

    def test_only_the_installed_model_is_classified(self):
        keys = [spec.key for spec in self._specs({"serviceannouncement"})]
        self.assertEqual(keys, ["cb_mail.ServiceAnnouncement.author"])


class AnnouncementRouteClassTests(SimpleTestCase):
    def test_routes_are_classified_only_when_an_adapter_is_configured(self):
        self.assertEqual(announcement_route_classes(adapter_configured=False), {})
        classes = announcement_route_classes(adapter_configured=True)
        self.assertEqual(set(classes), set(ANNOUNCEMENT_ROUTE_CLASSES))
        self.assertEqual(set(classes.values()), {PRIVATE_DYNAMIC})
