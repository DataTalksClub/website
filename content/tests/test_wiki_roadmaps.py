from django.test import SimpleTestCase

from content.projection_helpers import _body_blocks
from content.wiki_roadmaps import render_roadmap

ROADMAP = """A short overview.

## Learning path

### Prerequisites

Set up Python and Git.

[Setup guide](/docs/setup/?utm_source=data-engineer-roadmap&utm_content=data-engineering)

### Final project

Ship a pipeline.

[Register for Data Engineering Zoomcamp](/courses/de-zoomcamp?{registration_query}#register)

## Frequently asked questions

Work through it at your own pace.
""".format(registration_query="utm_source=data-engineer-roadmap&utm_content=data-engineering")


class WikiRoadmapRenderTests(SimpleTestCase):
    def setUp(self):
        self.blocks = _body_blocks(ROADMAP, preserve_links=True)

    def test_nodes_and_registration_are_in_the_html(self):
        body = render_roadmap("data-engineer-roadmap", self.blocks)
        assert body is not None
        self.assertRegex(body, r'data-roadmap-node="prerequisites"\s+data-roadmap-prerequisite')
        self.assertRegex(body, r'data-roadmap-node="final-project"\s+data-roadmap-project')
        self.assertIn('<h3 id="final-project">Final project</h3>', body)
        self.assertIn("Ship a pipeline.", body)
        self.assertIn('class="cta cta-primary', body)
        self.assertIn(
            "utm_source=data-engineer-roadmap&amp;utm_content=data-engineering#register",
            body,
        )
        self.assertIn('id="frequently-asked-questions"', body)

    def test_existing_articles_keep_the_normal_wiki_renderer(self):
        self.assertIsNone(render_roadmap("analytics-engineering-roadmap", self.blocks))
        self.assertIsNone(
            render_roadmap("ai-engineering-roadmap", _body_blocks("Original wiki content."))
        )
