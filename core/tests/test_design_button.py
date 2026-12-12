"""Tests for the canonical button control (``core/_button.html`` and ``{% button %}``)."""

from __future__ import annotations

import pytest
from django.template import Context, Template, TemplateSyntaxError
from django.test import SimpleTestCase


def _render(source: str, context: dict[str, object] | None = None) -> str:
    return Template(source).render(Context(context or {})).strip()


class CanonicalButtonTests(SimpleTestCase):
    def test_button_tag_renders_anchor_when_href_provided(self) -> None:
        html = _render(
            "{% load design_system %}"
            '{% button label="Explore courses" href="/courses/" '
            'variant="primary" id="hero-cta" rel="noopener" %}'
        )
        assert "<a" in html
        assert 'class="cta cta-primary interactive-lift"' in html
        assert 'href="/courses/"' in html
        assert 'id="hero-cta"' in html
        assert 'rel="noopener"' in html
        assert ">Explore courses</a>" in html

    def test_button_tag_defaults_to_secondary_button_without_href(self) -> None:
        html = _render(
            "{% load design_system %}"
            '{% button label="Resend" type="submit" compact=True '
            'name="action" value="resend" disabled=True %}'
        )
        assert "<button" in html
        assert 'class="cta cta-secondary cta-compact interactive-lift"' in html
        assert 'type="submit"' in html
        assert 'name="action"' in html
        assert 'value="resend"' in html
        assert "disabled" in html
        assert ">Resend</button>" in html

    def test_button_tag_defaults_type_to_button_when_omitted(self) -> None:
        html = _render('{% load design_system %}{% button label="Copy link" variant="subtle" %}')
        assert "<button" in html
        assert 'class="cta cta-subtle interactive-lift"' in html
        assert 'type="button"' in html

    def test_button_tag_supports_extra_class_and_data_attrs(self) -> None:
        html = _render(
            "{% load design_system %}"
            '{% button label="Continue" type="submit" variant="primary" '
            'extra_class="topic-action" data_continue_self_paced=True data_track="hero" %}'
        )
        assert 'class="cta cta-primary interactive-lift topic-action"' in html
        assert "data-continue-self-paced" in html
        assert 'data-track="hero"' in html

    def test_button_tag_supports_attrs_mapping_and_escapes_values(self) -> None:
        html = _render(
            '{% load design_system %}{% button label="Go" href="/go" attrs=btn_attrs %}',
            {"btn_attrs": {"data-origin": 'a"b', "data-flag": True, "data-off": False}},
        )
        assert 'data-origin="a&quot;b"' in html
        assert "data-flag" in html
        assert "data-off" not in html

    def test_text_variant_renders_unstyled_reset_without_cta_or_lift(self) -> None:
        html = _render(
            "{% load design_system %}"
            '{% button label="Skip" type="submit" variant="text" '
            'classes="checklist-skip interactive-lift" aria_label="Skip: step" %}'
        )
        assert "<button" in html
        assert 'class="cta-text checklist-skip interactive-lift"' in html
        assert "cta cta-" not in html
        assert "interactive-lift cta" not in html
        assert ">Skip</button>" in html

    def test_icon_template_is_drawn_before_the_label(self) -> None:
        html = _render(
            '{% include "core/_button.html" with tag="button" type="submit" '
            'label="Continue with GitHub" variant="secondary" '
            'icon_template="account/_provider_mark.html" provider_id="github" only %}'
        )
        assert "<button" in html
        assert "provider-mark" in html
        assert html.index("provider-mark") < html.index("Continue with GitHub")

    def test_button_tag_rejects_non_canonical_variants(self) -> None:
        for bad_variant in ("ink", "dark", "danger", "ghost"):
            with pytest.raises(TemplateSyntaxError, match="Unsupported button variant"):
                _render(
                    "{% load design_system %}"
                    f'{{% button label="Nope" href="/" variant="{bad_variant}" %}}'
                )

    def test_button_tag_rejects_rogue_variant_classes_in_extra_class(self) -> None:
        for bad_class in ("cta-ink", "btn-dark", "cta-primary", "cta"):
            with pytest.raises(TemplateSyntaxError, match="Non-canonical button class"):
                _render(
                    "{% load design_system %}"
                    f'{{% button label="Nope" href="/" extra_class="{bad_class}" %}}'
                )

    def test_button_tag_rejects_inline_style_or_class_in_attrs(self) -> None:
        with pytest.raises(TemplateSyntaxError, match="not allowed"):
            _render(
                '{% load design_system %}{% button label="Nope" href="/" style="background: red" %}'
            )

    def test_button_tag_requires_href_for_anchor(self) -> None:
        with pytest.raises(TemplateSyntaxError, match="href"):
            _render('{% load design_system %}{% button label="Broken" tag="a" %}')

    def test_direct_include_remains_backwards_compatible(self) -> None:
        html = _render(
            '{% include "core/_button.html" with href="/about" label="About" '
            'variant="primary" id="about-btn" extra_class="custom-layout" only %}'
        )
        assert "<a" in html
        assert 'class="cta cta-primary interactive-lift custom-layout"' in html
        assert 'href="/about"' in html
        assert 'id="about-btn"' in html
        assert ">About</a>" in html

    def test_label_affixes_are_their_own_flex_items_around_the_label(self) -> None:
        """An arrow sits outside a cut, so a caller can ellipsize `.cta-label` alone."""
        prefix = _render(
            "{% load design_system %}"
            '{% button label="Introduction" href="/prev" label_prefix="←" %}'
        )
        suffix = _render(
            '{% include "core/_button.html" with href="/next" label="Evaluation" '
            'label_suffix="→" only %}'
        )
        assert (
            '><span class="cta-affix">←</span> <span class="cta-label">Introduction</span></a>'
            in prefix
        )
        assert (
            '><span class="cta-label">Evaluation</span> <span class="cta-affix">→</span></a>'
            in suffix
        )
        # The affixes are a label choice, never an attribute on the control.
        assert "label-prefix" not in prefix
        assert "label-suffix" not in suffix

    def test_an_affixed_label_is_still_escaped(self) -> None:
        """A title from the data is escaped inside `.cta-label`, as a bare label is."""
        html = _render(
            '{% load design_system %}{% button label=lesson_title href="/next" label_suffix="→" %}',
            {"lesson_title": "<b>Bold</b>"},
        )
        assert '<span class="cta-label">&lt;b&gt;Bold&lt;/b&gt;</span>' in html
