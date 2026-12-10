"""The course sanitizer keeps a fence's language marker and nothing else.

Course bodies come from public GitHub repositories, so the allowlist in
``courses.registration`` is a security boundary rather than a formality.  The
browser's code runtime reads ``class="language-<name>"`` off the ``code``
element to decide how to colour a sample; before this contract existed the
class was stripped with everything else and every course sample rendered as
plain, unhighlighted text with no error anywhere.  These cases pin the exact
width of the exception: one attribute, on one tag, holding one language token.
"""

from django.test import SimpleTestCase

from courses.registration import ALLOWED_MARKDOWN_ATTRIBUTES, render_markdown


class CourseCodeLanguageClassTests(SimpleTestCase):
    def test_a_fenced_block_keeps_its_language_marker(self):
        rendered = render_markdown("```python\nimport os\n```")

        self.assertIn('<pre><code class="language-python">import os\n</code></pre>', rendered)

    def test_a_bare_fence_stays_a_plain_code_block(self):
        rendered = render_markdown("```\nmake test\n```")

        self.assertIn("<pre><code>make test\n</code></pre>", rendered)

    def test_the_widening_reaches_only_the_class_attribute_on_code(self):
        self.assertEqual(ALLOWED_MARKDOWN_ATTRIBUTES["code"], ["class"])
        self.assertNotIn("class", ALLOWED_MARKDOWN_ATTRIBUTES.get("pre", ()))
        self.assertNotIn("class", ALLOWED_MARKDOWN_ATTRIBUTES.get("span", ()))
        self.assertNotIn("span", ALLOWED_MARKDOWN_ATTRIBUTES)

        rendered = render_markdown(
            '<pre class="prose-scroll"><code id="x" onclick="alert(1)" '
            'class="language-python">import os</code></pre>'
        )

        self.assertIn('<code class="language-python">', rendered)
        self.assertNotIn("prose-scroll", rendered)
        self.assertNotIn("onclick", rendered)
        self.assertNotIn('id="x"', rendered)

    def test_a_class_that_is_not_a_single_language_token_is_dropped(self):
        for value in (
            "prose-scroll",
            "language-python prose-scroll",
            "impersonation-banner",
            "",
            "language-",
            'language-python" onmouseover="alert(1)',
        ):
            with self.subTest(value=value):
                rendered = render_markdown(f'<code class="{value}">x</code>')

                self.assertIn("<code", rendered)
                self.assertNotIn(f'class="{value}"', rendered)
                self.assertNotIn("onmouseover", rendered)

    def test_inline_code_written_by_markdown_carries_no_class(self):
        rendered = render_markdown("Use `uv` for this.")

        self.assertIn("<code>uv</code>", rendered)

    def test_a_mermaid_fence_is_still_a_diagram_rather_than_a_code_block(self):
        rendered = render_markdown("```mermaid\nflowchart LR\n  A --> B\n```")

        self.assertIn('<div class="mermaid">', rendered)
        self.assertNotIn("language-mermaid", rendered)


class CourseGfmAlertTests(SimpleTestCase):
    def test_info_alerts_render_as_info_callouts(self):
        for marker, label in (("NOTE", "Note"), ("TIP", "Tip"), ("IMPORTANT", "Important")):
            with self.subTest(marker=marker):
                rendered = render_markdown(
                    f"> [!{marker}]\n> Before you start: see [Setup](#setup)."
                )

                self.assertIn('<div class="callout callout-info" role="note">', rendered)
                self.assertIn(f"<strong>{label}</strong>", rendered)
                self.assertIn("Before you start: see", rendered)
                self.assertNotIn(f"[!{marker}]", rendered)
                self.assertNotIn("<blockquote>", rendered)

    def test_attention_alerts_render_as_attention_callouts(self):
        for marker, label in (("WARNING", "Warning"), ("CAUTION", "Caution")):
            with self.subTest(marker=marker):
                rendered = render_markdown(f"> [!{marker}]\n> Stop your endpoints when done.")

                self.assertIn('<div class="callout callout-attention" role="note">', rendered)
                self.assertIn(f"<strong>{label}</strong>", rendered)
                self.assertIn("Stop your endpoints when done.", rendered)
                self.assertNotIn(f"[!{marker}]", rendered)
                self.assertNotIn("<blockquote>", rendered)

    def test_plain_blockquote_and_fenced_alert_marker_stay_untouched(self):
        plain = render_markdown("> How do you build a production AI system?")
        self.assertIn("<blockquote>", plain)
        self.assertNotIn("callout", plain)

        fenced = render_markdown("```markdown\n> [!NOTE]\n> Literal example\n```")
        self.assertIn("[!NOTE]", fenced)
        self.assertNotIn("callout", fenced)


class CourseMediaTagTests(SimpleTestCase):
    def test_managed_audio_and_video_tags_survive_sanitization(self):
        lesson_id = "11111111-1111-4111-8111-111111111111"
        checksum = "a" * 64
        audio_src = f"/course-assets/lessons/{lesson_id}/{checksum}/3_greeting.mp3"
        video_src = f"/course-assets/lessons/{lesson_id}/{checksum}/clip.mp4"
        poster_src = f"/course-assets/lessons/{lesson_id}/{checksum}/poster.webp"

        rendered = render_markdown(
            f'<audio src="{audio_src}" controls preload="metadata" onerror="alert(1)"></audio>\n'
            f'<video controls playsinline poster="{poster_src}">'
            f'<source src="{video_src}" type="video/mp4"></video>'
        )

        self.assertIn(f'<audio src="{audio_src}" controls preload="metadata">', rendered)
        self.assertIn(f'<video controls playsinline="" poster="{poster_src}">', rendered)
        self.assertIn(f'<source src="{video_src}" type="video/mp4">', rendered)
        self.assertNotIn("onerror", rendered)

    def test_relative_or_javascript_media_sources_are_stripped(self):
        rendered = render_markdown(
            '<audio src="assets/3_greeting.mp3" controls></audio>'
            '<video src="javascript:alert(1)" controls></video>'
        )

        self.assertNotIn("assets/3_greeting.mp3", rendered)
        self.assertNotIn("javascript:", rendered)
