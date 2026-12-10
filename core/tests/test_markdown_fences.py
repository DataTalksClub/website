"""Fenced code the course and FAQ renderers must draw as code, never as raw backticks.

Production crawl (2026-12-09): a lesson and three FAQ pages showed literal
`````` lines because strict CommonMark ended the fence early.
"""

from __future__ import annotations

from django.test import SimpleTestCase

from content.faq_data import render_faq_answer
from core.markdown_fences import normalize_fences, unwrap_markdown_fence
from courses.registration import render_markdown

#: A fence inside a list item whose code line is written flush left.
LIST_ITEM_FENCE = (
    "1. **Create the scripts**:\n"
    "\n"
    "   - Save as `script1.sh`:\n"
    "\n"
    "     ```bash\n"
    "     #!/bin/bash\n"
    "\n"
    "gunicorn --bind=0.0.0.0:9696 predict:app\n"
    "     ```\n"
    "\n"
    "2. **Run them**.\n"
)
#: A closing fence indented past its flush-left opener.
INDENTED_CLOSER = "8. **Terminate:**\n\n```bash\n    eb terminate env\n    ```\nThat removes it.\n"
#: A whole answer wrapped in a ``markdown`` fence, with fences of its own inside.
WRAPPED_ANSWER = (
    "```markdown\n"
    "- `-i` keeps STDIN open.\n"
    "  Example:\n"
    "  ```bash\n"
    "  docker run -i python\n"
    "  ```\n"
    "```"
)


class FenceRenderingTests(SimpleTestCase):
    def assert_code_not_text(self, html: str, code: str) -> None:
        self.assertNotIn("```", html)
        self.assertRegex(html, rf"<pre><code[^>]*>[^<]*{code}")

    def test_fence_inside_a_list_item_keeps_its_code_and_the_list(self) -> None:
        for render in (render_markdown, lambda text: render_faq_answer({"answer": text})):
            with self.subTest(render=render):
                html = render(LIST_ITEM_FENCE)
                self.assert_code_not_text(html, "#!/bin/bash\\s+gunicorn --bind")
                # The second item stays in the same ordered list.
                self.assertEqual(html.count("<ol"), 1)

    def test_closing_fence_indented_past_its_opener_still_closes(self) -> None:
        html = render_markdown(INDENTED_CLOSER)
        self.assert_code_not_text(html, "eb terminate env")
        self.assertIn("<p>That removes it.</p>", html)

    def test_faq_answer_wrapped_in_a_markdown_fence_renders_as_markdown(self) -> None:
        html = render_faq_answer({"answer": WRAPPED_ANSWER})
        self.assert_code_not_text(html, "docker run -i python")
        self.assertIn("<li>", html)
        self.assertNotIn("language-markdown", html)

    def test_correct_and_unclosed_fences_are_left_as_written(self) -> None:
        for text in (
            "- ```bash\n  ls\n  ```\n  List the files.\n",
            # Unclosed inside a list item: CommonMark ends it with the item, and the
            # later fence is not borrowed as its closer.
            "- Example:\n  ```bash\n  curl x\n\n## Next\n\n```bash\nls\n```\n",
            "```\nno closer\n",
            "Inline ```code``` only.\n",
        ):
            with self.subTest(text=text):
                self.assertEqual(normalize_fences(text), text)
        self.assertEqual(unwrap_markdown_fence("```bash\nls\n```"), "```bash\nls\n```")
