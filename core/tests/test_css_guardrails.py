"""CSS guardrails: keep the stylesheets lean, tokenised and shared.

Each check scans every stylesheet the site ships (test_support/css_audit.py).
Today's remaining violations are seeded below, counted per file, as a ratchet:
a count may only go down, and when a file improves the test asks for its count to
be lowered in the same change.  A new file never gets an entry for free.

What to do when a check fails is in _docs/design/design-system.md#css-guardrails.
"""

from __future__ import annotations

import re

from django.test import SimpleTestCase

from test_support import css_audit

#: Raw colours outside the palette blocks, per file (legacy sheets and mail templates).
COLOUR_LITERALS: dict[str, int] = {
    "accounts/templates/accounts/login_popup_done.html": 5,
    "content/faq_assets/css/main.css": 24,
    "content/faq_assets/css/syntax.css": 62,
    "core/static/core/accessibility.css": 6,
    "core/templates/accessibility/email.html": 6,
    "courses/static/courses.css": 191,
    "courses/templates/courses/dashboard.html": 1,
    "courses/templates/courses/leaderboard_score_breakdown.html": 1,
    "templates/community_base/mail/email.html": 13,
    "templates/core/home.html": 1,
}

#: font-family values that are not a --font-* token, per file.
FONT_FAMILY_LITERALS: dict[str, int] = {
    "accounts/templates/accounts/login_popup_done.html": 1,
    "content/faq_assets/css/main.css": 2,
    "core/templates/accessibility/email.html": 1,
    "templates/community_base/mail/email.html": 1,
}

#: border-radius values that are not a --radius-* token (or 0 / 50%), per file.
RADIUS_LITERALS: dict[str, int] = {
    "content/faq_assets/css/main.css": 9,
    "content/faq_assets/css/syntax.css": 1,
    "core/static/core/accessibility.css": 2,
    "core/static/core/css/event-art.css": 1,
    "core/templates/accessibility/email.html": 2,
    "course_platform_templates/account/logout.html": 1,
    "course_platform_templates/accounts/account_settings.html": 5,
    "course_platform_templates/socialaccount/authentication_error.html": 1,
    "course_platform_templates/socialaccount/connections.html": 1,
    "courses/static/courses.css": 30,
}

#: Page rules that restyle a shared component on its own, per file.
COMPONENT_COPIES: dict[str, int] = {
    "core/static/core/accessibility.css": 2,
    "core/templates/accessibility/email.html": 2,
    "courses/static/courses.css": 5,
    "courses/templates/courses/dashboard.html": 1,
    "courses/templates/courses/leaderboard_complaint.html": 1,
}

#: Rules whose 3+ declaration block another file also writes, per file.
DUPLICATE_BLOCKS: dict[str, int] = {
    "academy/templates/academy/_session_media_styles.html": 1,
    "academy/templates/academy/_styles.html": 8,
    "accounts/templates/account/_auth_card_styles.html": 1,
    "accounts/templates/account/_entrance_styles.html": 3,
    "core/static/core/css/course-family.css": 5,
    "core/static/core/css/course-registration.css": 4,
    "core/static/core/css/design-system.css": 36,
    "core/static/core/css/embedded-homework.css": 4,
    "core/static/core/css/event-art.css": 1,
    "core/static/core/css/graph.css": 2,
    "core/static/core/css/podcast-player.css": 4,
    "core/static/core/css/wiki-finder.css": 2,
    "course_platform_templates/account/logout.html": 4,
    "course_platform_templates/accounts/account_settings.html": 2,
    "course_platform_templates/socialaccount/authentication_error.html": 4,
    "course_platform_templates/socialaccount/connections.html": 3,
    "course_platform_templates/socialaccount/identity_conflict.html": 1,
    "course_platform_templates/socialaccount/login_cancelled.html": 3,
    "course_platform_templates/socialaccount/signup.html": 3,
    "courses/templates/courses/_lesson_video_styles.html": 1,
    "courses/templates/courses/_module_rail_styles.html": 12,
    "courses/templates/courses/_submission_page.html": 3,
    # Mobile audit ad47e827 (2026-12-14): course landing secondary links
    # join the shared 44px inline-flex tap-target block.
    "courses/templates/courses/course.html": 4,
    "courses/templates/courses/course_list.html": 2,
    "courses/templates/courses/dashboard.html": 8,
    "courses/templates/courses/enrollment.html": 3,
    "courses/templates/courses/leaderboard.html": 4,
    "courses/templates/courses/leaderboard_complaint.html": 1,
    "courses/templates/courses/leaderboard_score_breakdown.html": 6,
    "courses/templates/courses/module.html": 2,
    "courses/templates/courses/registration_confirm.html": 1,
    "courses/templates/courses/registration_fix_email_status.html": 1,
    "courses/templates/courses/registration_resend_status.html": 1,
    "courses/templates/courses/shared_module.html": 1,
    "courses/templates/courses/user_wrapped.html": 4,
    "courses/templates/courses/wrapped.html": 6,
    "courses/templates/homework/stats.html": 6,
    "courses/templates/projects/_base.html": 9,
    "surveys/templates/surveys/take.html": 1,
    "templates/core/home.html": 5,
    "templates/core/member_home.html": 4,
    "templates/core/newsletter.html": 2,
    "templates/core/sponsors.html": 2,
    "templates/core/tour.html": 3,
    "templates/public/article_detail.html": 6,
    "templates/public/book_detail.html": 3,
    "templates/public/collection_hub.html": 1,
    "templates/public/event_detail.html": 4,
    "templates/public/events.html": 2,
    "templates/public/person_detail.html": 1,
    "templates/public/podcast_detail.html": 3,
    "templates/public/podcast_hub.html": 1,
    "templates/public/wiki_detail.html": 3,
    "templates/public/wiki_graph.html": 1,
    "templates/public/wiki_hub.html": 3,
    "templates/public/wiki_special.html": 1,
    # b778ce05's docs hub adds one small body-text rule (Start here cards and
    # index row summaries share it), the same block as .family-proof-byline.
    "templates/review/_docs_styles.html": 6,
    "templates/review/faq_home.html": 1,
    "templates/review/slack.html": 6,
    "templates/studio/base.html": 15,
}

#: Shipped bytes per sheet (minified, gzipped) -- just above today's size.  Growing a
#: sheet past its budget is a reviewable decision: raise the number here, in the same
#: change, and say why.
BUNDLE_BUDGETS: dict[str, tuple[int, int]] = {
    # Consulting landing-page spacing, service headings and examples.
    "consulting.css": (620, 265),
    # The course landing page's and registration section's rules, moved out of
    # the page <style> (intake 1c968197).
    # The journey as stacked stage rows, the intro in two columns and space
    # instead of dashed seams between chapters, the intro's facts card (owner,
    # 2026-12-09).  The proof cards' repository line and topic tags (4f5593d5,
    # human project titles: +114 B minified, ~+3 B gzipped).  Clickable facet
    # chips and card spacing polish (2026-12-10: +273 B minified).
    # Certificate preview background texture, QR box, and specificity fixes
    # (2026-12-10: +~390 B minified).
    "course-family.css": (9600, 2450),
    # The worksheet chapter and the optional Weekly signup's retry form.
    "course-download.css": (640, 320),
    # The signup form rules moved to design-system.css (2026-12-09).
    # Tighten .registration-count + .registration-state hero spacing (2026-12-11).
    # Owner t4431u dc52b337 registered-state rules (budget not updated there;
    # measured 5627 B / 1441 B gz).
    "course-registration.css": (5650, 1450),
    # The cohort "Invite friends" page (intake 8c371ed0); its redesign with the
    # milestone track, grouped rewards and the separate invite leaderboard page
    # (2026-12-09: +1229 B minified, +235 B gzipped).
    "course-referrals.css": (2800, 860),
    # EventSeries chips on every event card (89f09cbb, 4c89a7b8, intake 4a32dad2);
    # public spacing audit 3eb2b389 fixes for tour, docs, gallery and wiki search
    # (eb329919, intake 05b8f58d: +197 B minified, +12 B gzipped).
    # The copy field and invite-link block, shared by the cohort page's first
    # steps, the Invite friends page and a referral-gated event (owner,
    # 2026-12-09: +857 B minified, +87 B gzipped).  The numbered steps' schedule
    # variant, the course family's merged "Program and schedule" (+1.5 kB
    # minified, +0.17 kB gzipped).  The sponsor block (.event-sponsors) moved
    # out of the event page's <style> so course landings draw it too
    # (2026-12-09: +544 B minified, +~40 B gzipped).  The consent checkbox
    # square and its centred tick, moved out of course-registration.css and
    # the welcome page's <style> into one shared rule (intake a4b29400: +62 B
    # minified, +10 B gzipped).  The "Filling the box" primitives -- the
    # `.media-split` picture + words panel and the featured slab's
    # `.featured-art` second track (owner, 2026-12-09) -- reset 2% above
    # 83_595 / 15_859.  The shared signup form (.registration-form, its
    # labels, consent rows, fineprint and actions) moved here out of
    # course-registration.css so every lead form loads it (2026-12-09:
    # +1.6 kB minified, +60 B gzipped; course-registration.css -1.7 kB).
    # The sticky footer and the consent-banner room moved into the footer
    # (2026-12-10: nothing below the site footer, ~+220 B minified).
    # Wide tables (.prose-scroll:has(th:nth-child(4))) inside .module-layout
    # stay within .module-main instead of breaking out across the sticky rail
    # (2026-12-10: +96 B minified).  The live status pill drops the solid
    # primary-green fill for the transparent --green-text outline so no status
    # label reads as a button (owner, 2026-12-11; the schedule's scoped
    # override is folded into this global tone).  The member-stories strip
    # keeps one desktop-width track below the three-up tier and both bands
    # share one under-row footer (owner, 2026-12-11; +85 B minified,
    # +7 B gzipped).  Shared `.time-left` countdown and inline separator rules
    # moved here out of course.html, homework.html, projects/_base.html and
    # _submission_page.html so module, lesson and course landing schedules
    # share them too (intake a16729d4, #731: +530 B minified, +127 B gzipped).
    # Mobile audit ad47e827 (Neon P1#2-P1#4, P2#5-P2#6, P3#9, 2026-12-14):
    # consent banner below the nav drawer + drawer scrim, ghosted mobile
    # navbar auth pill (one green primary per viewport), 44px brand /
    # breadcrumb / schedule / footer / section-link targets, tighter phone
    # schedule density, full-width phone hero CTAs, merged pagination-step
    # rule covering the disabled marker.  Owner t4431u dc52b337 adds
    # .cta-status + catalogue flex-facts above (+382 B); this change moves
    # the phone editions grid here as one shared rule for the cohort and
    # family pages (+~300 B; measured 88093 B / 16611 B gz).  The token library's
    # missing families -- type steps, weights, leading, tracking, layers,
    # motion, sizes, measures, edges, opacity and offsets (design token audit
    # 2026-12-17, intake ef987a46: 68 declarations on :root, +1399 B minified,
    # +590 B gzipped; measured 89492 B / 17201 B gz).  Compact centered mobile
    # footer Variant B (owner, 2026-12-22: inline brand+tagline, single-row 8
    # social icons, balanced 2+2 legal row, 44px ::after hit targets without
    # vertical bloat; measured 90989 B / 17442 B gz).
    "design-system.css": (92_000, 17_800),
    # Module homework page and anchored lesson questions (embedded homework).
    # Inline subpart cards + review list (ed4a247d: 4287 B minified / 1131 B gz).
    "embedded-homework.css": (4400, 1200),
    # The downloads catalogue, resource and reply pages' rules, moved out of
    # their page <style> blocks (intake 223bd9d8).  2026-12-10 resource-page UX:
    # two-column sticky card layout, numbered "Inside the PDF" TOC, how-to steps,
    # and the 12-state "Get the PDF" card (3770 B minified / 1005 B gzipped).
    "community-badge.css": (1400, 600),
    # Agent Evaluation Tool Finder (/tools/agent-evaluation-tool-finder/): 3923 B / 933 B gz.
    "agent-eval-tool-finder.css": (4100, 1000),
    # A course certificate's public page and share panel (intake f814dfab).
    "certificate-share.css": (1100, 500),
    "downloads.css": (3900, 1050),
    "event-art.css": (4800, 1050),
    # The event series page's rules, moved out of its page <style> (intake 4a32dad2).
    "event-series.css": (1300, 500),
    "graph-explorer.css": (2800, 800),
    "graph.css": (2800, 850),
    "mlops-maturity-scan.css": (9800, 2000),
    # Browser-local Parquet viewer (/tools/parquet-viewer/): measured 7560 B / 1450 B gz.
    "parquet-viewer.css": (7650, 1490),
    "podcast-player.css": (6600, 1800),
    "public-catalog.css": (420, 230),
    # Two-column certificate preview and profile-name confirmation before
    # issuing a named tree certificate (0d56cffe, #596: 1258 B / 479 B gz).
    "survey-claim.css": (1320, 510),
    "wiki-finder.css": (2800, 950),
}

#: Templates that still carry a page <style> / page_styles block.  New page CSS goes
#: into a feature sheet; this list may only shrink.
PAGE_STYLE_TEMPLATES: frozenset[str] = frozenset(
    {
        "accounts/templates/account/auth_page.html",
        "accounts/templates/accounts/login_popup_done.html",
        "core/templates/accessibility/email.html",
        "course_platform_templates/account/logout.html",
        "course_platform_templates/accounts/account_settings.html",
        "course_platform_templates/socialaccount/authentication_error.html",
        "course_platform_templates/socialaccount/connections.html",
        "course_platform_templates/socialaccount/identity_conflict.html",
        "course_platform_templates/socialaccount/login_cancelled.html",
        "course_platform_templates/socialaccount/signup.html",
        "courses/templates/courses/_mermaid.html",
        "courses/templates/courses/_submission_page.html",
        "courses/templates/courses/course.html",
        "courses/templates/courses/course_list.html",
        "courses/templates/courses/dashboard.html",
        "courses/templates/courses/enrollment.html",
        "courses/templates/courses/leaderboard.html",
        "courses/templates/courses/leaderboard_complaint.html",
        "courses/templates/courses/leaderboard_score_breakdown.html",
        "courses/templates/courses/module.html",
        "courses/templates/courses/registration_confirm.html",
        "courses/templates/courses/registration_fix_email_status.html",
        "courses/templates/courses/registration_pending_confirm.html",
        "courses/templates/courses/registration_resend_status.html",
        "courses/templates/courses/shared_lesson.html",
        "courses/templates/courses/shared_module.html",
        "courses/templates/courses/unit.html",
        "courses/templates/courses/user_wrapped.html",
        "courses/templates/courses/wrapped.html",
        "courses/templates/homework/stats.html",
        "courses/templates/projects/_base.html",
        "surveys/templates/surveys/confirm.html",
        "surveys/templates/surveys/take.html",
        "surveys/templates/surveys/thanks.html",
        "surveys/templates/surveys/tree.html",
        "surveys/templates/surveys/tree_document.html",
        "templates/community_base/mail/email.html",
        "templates/core/home.html",
        "templates/core/member_home.html",
        "templates/core/newsletter.html",
        "templates/core/sponsors.html",
        "templates/core/tour.html",
        "templates/email/click_notice.html",
        "templates/email/unsubscribe.html",
        "templates/public/article_detail.html",
        "templates/public/book_detail.html",
        "templates/public/catalogue_fixture.html",
        "templates/public/collection_hub.html",
        "templates/public/event_detail.html",
        "templates/public/events.html",
        "templates/public/person_detail.html",
        "templates/public/podcast_detail.html",
        "templates/public/podcast_hub.html",
        "templates/public/podcast_transcript.html",
        "templates/public/text_page.html",
        "templates/public/wiki_detail.html",
        "templates/public/wiki_graph.html",
        "templates/public/wiki_hub.html",
        "templates/public/wiki_search.html",
        "templates/public/wiki_special.html",
        "templates/review/faq_home.html",
        "templates/review/slack.html",
        "templates/studio/base.html",
        "templates/unfold/layouts/skeleton.html",
    }
)


class CssGuardrailTests(SimpleTestCase):
    maxDiff = None

    def assert_ratchet(self, allowlist: dict[str, int], scan, what: str) -> None:
        found = {path: len(scan(path)) for path in css_audit.css_sources()}
        found = {path: count for path, count in found.items() if count}
        for path, count in sorted(found.items()):
            with self.subTest(path=path):
                allowed = allowlist.get(path, 0)
                self.assertLessEqual(
                    count,
                    allowed,
                    f"{path}: {count - allowed} new {what}: {scan(path)[:5]}",
                )
        for path, allowed in sorted(allowlist.items()):
            with self.subTest(path=path, ratchet=True):
                self.assertEqual(
                    found.get(path, 0),
                    allowed,
                    f"{path} now has {found.get(path, 0)} {what} (allowlist says {allowed}); "
                    "lower its entry so the gain is kept",
                )

    def test_colours_come_from_the_palette_tokens(self) -> None:
        self.assert_ratchet(COLOUR_LITERALS, css_audit.colour_violations, "raw colour(s)")

    def test_font_families_come_from_the_type_tokens(self) -> None:
        self.assert_ratchet(
            FONT_FAMILY_LITERALS, css_audit.font_family_violations, "raw font-family value(s)"
        )

    def test_radii_come_from_the_radius_tokens(self) -> None:
        self.assert_ratchet(
            RADIUS_LITERALS, css_audit.radius_violations, "raw border-radius value(s)"
        )

    def test_pages_do_not_restyle_shared_components(self) -> None:
        self.assert_ratchet(
            COMPONENT_COPIES, css_audit.page_component_copies, "page-local component rule(s)"
        )

    def test_declaration_blocks_are_written_once(self) -> None:
        found = css_audit.duplicate_block_counts()
        for path, count in sorted(found.items()):
            with self.subTest(path=path):
                self.assertLessEqual(
                    count,
                    DUPLICATE_BLOCKS.get(path, 0),
                    f"{path} restates a declaration block another file already writes; "
                    "reuse the shared rule (or add the selector to its list) instead",
                )
        for path, allowed in sorted(DUPLICATE_BLOCKS.items()):
            with self.subTest(path=path, ratchet=True):
                self.assertEqual(found.get(path, 0), allowed, f"lower {path}'s entry")

    def test_no_shared_sheet_writes_the_same_rule_twice(self) -> None:
        for path in css_audit.css_sources():
            if path.startswith(css_audit.SHARED_SHEETS):
                with self.subTest(path=path):
                    self.assertEqual(css_audit.repeated_selectors(path), [])

    def test_bundles_stay_within_their_budgets(self) -> None:
        sizes = css_audit.bundle_sizes()
        self.assertEqual(sorted(sizes), sorted(BUNDLE_BUDGETS), "every sheet needs a budget")
        for name, (raw, gz) in sizes.items():
            with self.subTest(sheet=name):
                raw_budget, gz_budget = BUNDLE_BUDGETS[name]
                self.assertLessEqual(raw, raw_budget, f"{name}: {raw} B minified")
                self.assertLessEqual(gz, gz_budget, f"{name}: {gz} B gzipped")

    def test_page_styles_only_on_the_shrinking_allowlist(self) -> None:
        current = set(css_audit.templates_with_page_styles())
        self.assertEqual(
            sorted(current - PAGE_STYLE_TEMPLATES),
            [],
            "new page CSS belongs in a feature sheet (core/static/core/css/), not a <style>",
        )
        self.assertEqual(
            sorted(PAGE_STYLE_TEMPLATES - current),
            [],
            "these templates no longer carry page CSS: remove them from the allowlist",
        )

    def test_the_scanners_catch_what_they_promise(self) -> None:
        rule = css_audit.Rule("", ".x", "color: #fff; background: rgb(0 0 0); border-color: red")
        self.assertEqual(
            [css_audit.colour_literals_in_value(v) for _, v in css_audit.declarations(rule.body)],
            [["#fff"], ["rgb("], ["red"]],
        )
        self.assertEqual(css_audit.colour_literals_in_value("var(--ink) transparent"), [])
        self.assertIsNotNone(css_audit.SHARED_COMPONENT.match(".card"))
        self.assertIsNone(css_audit.SHARED_COMPONENT.match(".home-card"))
        self.assertIsNotNone(css_audit._MULTILINE_MIN_HEIGHT.search("2.5em"))
        self.assertIsNotNone(css_audit._MULTILINE_MIN_HEIGHT.search("2lh"))
        self.assertIsNotNone(css_audit._MULTILINE_MIN_HEIGHT.search("calc(2 * 1.22em)"))
        self.assertIsNone(css_audit._MULTILINE_MIN_HEIGHT.search("2.75rem"))

    def test_wide_prose_tables_do_not_break_out_inside_module_layout(self) -> None:
        css = css_audit.stylesheet_text("core/static/core/css/design-system.css")
        rules = [
            rule
            for rule in css_audit.rules(css)
            if rule.selector == ".module-layout .prose-scroll:has(th:nth-child(4))"
        ]
        self.assertEqual(len(rules), 1)
        decls = dict(css_audit.declarations(rules[0].body))
        self.assertEqual(decls.get("margin-inline"), "0")
        self.assertEqual(decls.get("max-width"), "100%")
        self.assertEqual(decls.get("width"), "auto")

    def test_cards_stack_with_consistent_spacing_across_the_site(self) -> None:
        violations = {
            path: found
            for path in css_audit.css_sources()
            if (found := css_audit.card_spacing_violations(path))
        }
        self.assertEqual(
            violations,
            {},
            "cards must stack text blocks from the top with consistent gap (only bottom "
            "actions pin with margin-top: auto) — do not use vertical space-between or "
            "multi-line em/lh min-height reservations",
        )

    def test_no_monospace_fonts_outside_code_blocks(self) -> None:
        violations = {
            path: found
            for path in css_audit.css_sources()
            if (found := css_audit.monospace_ui_violations(path))
        }
        self.assertEqual(
            violations,
            {},
            "monospace fonts (--font-code / monospace) are restricted to genuine code "
            "elements; UI labels, dates, badges and counters must use --font-sans",
        )

    def test_no_fake_mono_uppercase_tracked_labels_in_ui(self) -> None:
        violations = {
            path: found
            for path in css_audit.all_css_sources()
            if (found := css_audit.fake_mono_label_violations(path))
        }
        self.assertEqual(
            violations,
            {},
            "fake-mono uppercase/tracked UI labels (text-transform: uppercase, "
            "especially with wide letter-spacing >= 0.06em) are banned in UI chrome "
            "outside genuine certificate art; use normal readable --font-sans labels",
        )

    def test_chapter_seam_stays_between_sections(self) -> None:
        """The chapter divider never overlaps content: the shared
        `.page-chapter + .page-chapter` seam keeps its top border and the
        spacing above it, and no chapter or panel rule pulls content upward
        over a border with a negative top margin."""

        seams = [
            rule
            for rule in css_audit.rules(
                css_audit.stylesheet_text("core/static/core/css/design-system.css")
            )
            if rule.selector == ".page-chapter + .page-chapter" and not rule.context
        ]
        self.assertEqual(len(seams), 1, "the shared chapter seam must stay one rule")
        decls = dict(css_audit.declarations(seams[0].body))
        self.assertIn("var(--seam)", decls.get("border-top", ""))
        self.assertTrue(decls.get("margin-top"), "the seam needs space above it")
        self.assertTrue(decls.get("padding-top"), "the seam needs space below it")
        lifted = [
            f"{path}: {rule.selector} {{ {name}: {value} }}"
            for path in css_audit.css_sources()
            for rule in css_audit.rules(css_audit.stylesheet_text(path))
            if "page-chapter" in rule.selector or "panel" in rule.selector
            for name, value in css_audit.declarations(rule.body)
            if name in ("margin-top", "margin-block", "margin-block-start")
            and re.match(r"-\s*[^0\s]", value)
        ]
        self.assertEqual(
            lifted,
            [],
            "no chapter or panel may carry a negative top margin: content must "
            "never slide up over a section divider",
        )
