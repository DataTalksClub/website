"""A lesson's links to repository files lead to the file on GitHub, in a new tab."""

from __future__ import annotations

from django.test import SimpleTestCase

from courses.lesson_file_links import Locate, rewrite_lesson_file_links, tag_lesson_file_links

REPOSITORY = "https://github.com/DataTalksClub/example-course"
LESSON = "01-example/01-lesson.md"
NOTEBOOK = f"{REPOSITORY}/blob/main/01-example/code/notebook.ipynb"
KIDS = f"{REPOSITORY}/blob/main/examples/data/kids.csv"
NEW_TAB = ' target="_blank" rel="noopener noreferrer"'


def holding(paths: dict[str, str]) -> Locate:
    """A ``locate`` for a repository that holds exactly ``paths``, each a blob or a tree."""

    def locate(path: str, directory_link: bool) -> str | None:
        del directory_link
        return paths.get(path)

    return locate


class RewriteLessonFileLinksTests(SimpleTestCase):
    def rewrite(
        self, markdown: str, held: dict[str, str] | None = None, **overrides: str
    ) -> tuple[str, dict[str, str]]:
        settings = {"repository_url": REPOSITORY, "branch": "main", "source_path": LESSON}
        settings.update(overrides)
        return rewrite_lesson_file_links(
            markdown,
            repository_url=settings["repository_url"],
            branch=settings["branch"],
            source_path=settings["source_path"],
            locate=holding(held or {}),
        )

    def test_links_to_repository_files_become_their_addresses_on_github(self):
        lesson_files = {
            "01-example/code/notebook.ipynb": "blob",
            "examples/data/kids.csv": "blob",
        }

        markdown, addresses = self.rewrite(
            "See [`code/notebook.ipynb`](code/notebook.ipynb) and "
            '[the kids](../examples/data/kids.csv#names "The class").',
            lesson_files,
        )

        self.assertEqual(
            markdown,
            f'See [`code/notebook.ipynb`]({NOTEBOOK}) and [the kids]({KIDS}#names "The class").',
        )
        # Keyed by the target as written, which is the ``href`` of its anchor.
        self.assertEqual(
            addresses,
            {
                "code/notebook.ipynb": NOTEBOOK,
                "../examples/data/kids.csv#names": f"{KIDS}#names",
            },
        )

    def test_the_address_follows_the_synced_branch_and_the_lesson_directory(self):
        markdown, _ = self.rewrite(
            "[Script](../../shared/prepare.py)",
            {"shared/prepare.py": "blob"},
            branch="2026",
            source_path="01-example/lessons/01-lesson.md",
        )

        self.assertEqual(
            markdown,
            f"[Script]({REPOSITORY}/blob/2026/shared/prepare.py)",
        )

    def test_a_directory_link_opens_the_repository_tree(self):
        markdown, _ = self.rewrite(
            "[Code](code/), [Code again](./code) and [The repository](../).",
            {
                "01-example/code": "tree",
                ".": "tree",
            },
        )

        self.assertEqual(
            markdown,
            f"[Code]({REPOSITORY}/tree/main/01-example/code), "
            f"[Code again]({REPOSITORY}/tree/main/01-example/code) and "
            f"[The repository]({REPOSITORY}/tree/main).",
        )

    def test_links_that_are_not_to_repository_files_stay_as_written(self):
        written = "\n\n".join(
            (
                "[Practice](02-practice.md)",
                "[Lesson](/courses/example-course/01-example/02-practice)",
                "[Module](/courses/example-course/01-example)",
                "![Diagram](/course-assets/lessons/x/architecture.svg)",
                "![Diagram](images/architecture.svg)",
                "[Docs](https://example.com/guide.md)",
                "[Mail](mailto:team@example.com)",
                "[Top](#top)",
                "[Other course](../../other-course/01-intro.md)",
                "[Notebook](code/missing.ipynb)",
                "```markdown",
                "[Example](code/notebook.ipynb)",
                "```",
                "~~~",
                "[Tilded](code/notebook.ipynb)",
                "~~~",
            )
        )

        markdown, addresses = self.rewrite(
            written,
            {
                "01-example/code/notebook.ipynb": "blob",
                "other-course/01-intro.md": "blob",
            },
        )

        self.assertEqual(markdown, written)
        self.assertEqual(addresses, {})

    def test_an_unterminated_fence_holds_its_links_to_the_end(self):
        markdown, addresses = self.rewrite(
            "```\n[Example](code/notebook.ipynb)\n",
            {"01-example/code/notebook.ipynb": "blob"},
        )

        self.assertEqual(markdown, "```\n[Example](code/notebook.ipynb)\n")
        self.assertEqual(addresses, {})

    def test_nothing_is_rewritten_without_the_repository_or_the_lesson_path(self):
        written = "[Notebook](code/notebook.ipynb)"
        held = {"01-example/code/notebook.ipynb": "blob"}

        for missing in ("repository_url", "branch", "source_path"):
            with self.subTest(missing=missing):
                markdown, addresses = self.rewrite(written, held, **{missing: ""})
                self.assertEqual((markdown, addresses), (written, {}))


class TagLessonFileLinksTests(SimpleTestCase):
    addresses = {
        "code/notebook.ipynb": NOTEBOOK,
        "../examples/data/kids.csv": KIDS,
        "data/a&b.csv": f"{REPOSITORY}/blob/main/examples/data/a&b.csv",
    }

    def test_stored_anchors_receive_their_addresses_and_open_in_a_new_tab(self):
        stored = (
            '<p>See <a href="code/notebook.ipynb"><code>code/notebook.ipynb</code></a>, '
            '<a href="../examples/data/kids.csv" title="Kids">kids</a> '
            'and <a href="01-consistency.md">lesson 01b</a>.</p>'
        )

        tagged = tag_lesson_file_links(stored, self.addresses)

        self.assertEqual(
            tagged,
            f'<p>See <a href="{NOTEBOOK}"{NEW_TAB}>'
            "<code>code/notebook.ipynb</code></a>, "
            f'<a href="{KIDS}" title="Kids"{NEW_TAB}>kids</a> '
            'and <a href="01-consistency.md">lesson 01b</a>.</p>',
        )

    def test_markup_around_the_anchors_is_returned_as_it_came(self):
        stored = (
            "<h2>Data &amp; code</h2>\n"
            '<p><a href="data/a&amp;b.csv" rel="nofollow" target="_self">a &amp; b</a> '
            '<!-- kept --> &#38; <img src="/course-assets/x.png" alt="x" /> '
            "<a>Anchor &#8212; as written</a></p>"
        )

        tagged = tag_lesson_file_links(stored, self.addresses)

        self.assertEqual(
            tagged,
            "<h2>Data &amp; code</h2>\n"
            f'<p><a href="{REPOSITORY}/blob/main/examples/data/a&amp;b.csv" '
            'rel="nofollow noopener noreferrer" target="_blank">a &amp; b</a> '
            '<!-- kept --> &#38; <img src="/course-assets/x.png" alt="x" /> '
            "<a>Anchor &#8212; as written</a></p>",
        )

    def test_markup_no_address_names_is_returned_as_it_came(self):
        stored = '<p><a href="https://example.com">Docs</a></p>'

        self.assertEqual(tag_lesson_file_links(stored, {}), stored)
        self.assertEqual(tag_lesson_file_links(stored, {"code/notebook.ipynb": NOTEBOOK}), stored)
        self.assertEqual(tag_lesson_file_links("", self.addresses), "")
        self.assertEqual(
            tag_lesson_file_links("<p>No link here.</p>", self.addresses), "<p>No link here.</p>"
        )
