"""First-open behavior of the Studio landing page (GET /studio/).

t4449u: opening ``/studio/`` itself takes 8-11 s on production for a
site administrator. Production evidence (VictoriaLogs, route ``/studio/``)
shows the cost is the shared per-capability authorization fan-out behind
``studio.views._navigation`` -- ~119 queries, ~112 of them on the primary,
rendering at 28-121 ms -- while the landing view body itself issues no
queries. The shared fan-out is owned by the separate navigation intake; this
module pins the landing page's observable behavior for the widest role so
that fix (and any later landing change) cannot alter what staff see.

The query ratchet below is deliberately loose: it records the pre-fix
ceiling so the landing page cannot grow beyond today's worst case. The
tight post-fix budget is owned by the navigation intake; do not raise this
number, tighten it once that fix lands.
"""

from __future__ import annotations

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.studio_test_support import authenticated_studio_client, make_studio_user

#: Pre shared-navigation-fix ceiling for one site-admin GET of the landing
#: page (measured 117 on sqlite). Not a target: the navigation intake owns
#: bringing this down, this only forbids going above today's worst case.
HOME_FIRST_OPEN_QUERY_RATCHET = 150


class StudioHomeFirstOpenTests(TestCase):
    def setUp(self) -> None:
        self.user = make_studio_user(username="home-site-admin", roles=("site_admin",))
        self.client = authenticated_studio_client(self.user)

    def test_site_admin_first_open_renders_workspace_shell(self) -> None:
        url = reverse("studio:home")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "studio/home.html")
        self.assertContains(response, "Workspaces")
        navigation = response.context["studio_navigation"]
        self.assertGreater(len(navigation), 0)
        for entry in navigation:
            with self.subTest(entry=entry.get("key")):
                self.assertEqual(set(entry), {"key", "label", "route"})
                reverse(entry["route"])
        self.assertLessEqual(len(queries), HOME_FIRST_OPEN_QUERY_RATCHET)
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
