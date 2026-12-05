from __future__ import annotations

import tempfile
from pathlib import Path
from unittest import TestCase

from PIL import Image

from scripts import transparent_article_images as report


class TransparentArticleImagesTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        (self.root / "articles" / "2024").mkdir(parents=True)
        images = self.root / "images" / "posts" / "demo"
        images.mkdir(parents=True)
        Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(images / "figure.png")
        Image.new("RGB", (10, 10), (255, 255, 255)).save(images / "screenshot.png")
        opaque_alpha = Image.new("RGBA", (10, 10), (10, 10, 10, 255))
        opaque_alpha.save(images / "opaque-alpha.png")
        (images / "diagram.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
        (self.root / "articles" / "2024" / "24-01-01-demo.md").write_text(
            "---\ntitle: Demo\n---\n"
            '![Figure](/images/posts/demo/figure.png "Stick figures")\n'
            "![Screenshot](/images/posts/demo/screenshot.png)\n"
            '<img src="/images/posts/demo/opaque-alpha.png" alt="">\n'
            '<img src="/images/posts/demo/diagram.svg" alt="">\n'
            "![External](https://example.invalid/remote.png)\n"
            "![Missing](/images/posts/demo/missing.png)\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.root)

    def test_reports_transparent_rasters_and_svgs_only(self) -> None:
        found = report.scan(self.root)

        self.assertEqual(
            [(item.image, item.transparent_share) for item in found],
            [
                ("images/posts/demo/figure.png", 1.0),
                ("images/posts/demo/diagram.svg", None),
            ],
        )
        self.assertEqual({item.article for item in found}, {"articles/2024/24-01-01-demo.md"})

    def test_image_references_reads_markdown_and_html(self) -> None:
        self.assertEqual(
            report.image_references('![a](/x.png "t") <img alt="" src="/y.png">'),
            ["/x.png", "/y.png"],
        )
