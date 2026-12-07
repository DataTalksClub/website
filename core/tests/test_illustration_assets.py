from pathlib import Path

from django.template.loader import render_to_string
from django.templatetags.static import static
from django.test import SimpleTestCase
from PIL import Image

from core.templatetags.illustrations import (
    DELIVERY_WIDTHS,
    FALLBACK_WIDTH,
    delivery_asset_path,
    delivery_widths_for,
)

ILLUSTRATION_DIR = Path(__file__).resolve().parents[1] / "static/core/illustrations"
DELIVERY_DIR = ILLUSTRATION_DIR / "delivery"


class IllustrationAssetPairTests(SimpleTestCase):
    def test_every_light_illustration_has_a_dark_companion(self):
        light_names = {
            path.name for path in ILLUSTRATION_DIR.glob("*.webp") if "-dark." not in path.name
        }
        expected_dark_names = {name.removesuffix(".webp") + "-dark.webp" for name in light_names}
        installed_dark_names = {path.name for path in ILLUSTRATION_DIR.glob("*-dark.webp")}

        self.assertSetEqual(installed_dark_names, expected_dark_names)

    def test_tour_hero_uses_the_matching_light_and_dark_pair(self):
        markup = render_to_string("core/_tour_hero_illustration.html", {"loading": "lazy"})

        self.assertIn(static(delivery_asset_path("tour-community", FALLBACK_WIDTH)), markup)
        self.assertIn(static(delivery_asset_path("tour-community-dark", FALLBACK_WIDTH)), markup)
        for width in DELIVERY_WIDTHS:
            self.assertIn(
                f"{static(delivery_asset_path('tour-community', width))} {width}w", markup
            )
            self.assertIn(
                f"{static(delivery_asset_path('tour-community-dark', width))} {width}w", markup
            )
        self.assertEqual(markup.count('alt=""'), 2)
        self.assertEqual(markup.count('decoding="async"'), 2)
        self.assertEqual(markup.count('loading="lazy"'), 2)

    def test_every_illustration_master_is_lossless_webp(self):
        lossy = []
        for path in sorted(ILLUSTRATION_DIR.glob("*.webp")):
            if path.name.startswith("home-simple-"):
                continue
            header = path.read_bytes()[:128]
            is_webp = len(header) >= 16 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
            has_lossless = b"VP8L" in header and b"VP8 " not in header
            if not (is_webp and has_lossless):
                lossy.append(f"{path.name} ({header[12:16]!r})")
        self.assertEqual(lossy, [], f"Non-lossless WebP illustration masters found: {lossy}")

    def test_every_illustration_has_valid_responsive_delivery_variants(self):
        missing = []
        invalid = []
        expected_files: set[str] = set()

        for master in sorted(ILLUSTRATION_DIR.glob("*.webp")):
            if master.name.startswith("home-simple-"):
                continue
            master_size = master.stat().st_size
            with Image.open(master) as im:
                native_w, native_h = im.size

            for target_w in delivery_widths_for(native_w):
                variant_name = f"{master.stem}-{target_w}w.webp"
                expected_files.add(variant_name)
                variant_path = DELIVERY_DIR / variant_name
                if not variant_path.is_file():
                    missing.append(variant_name)
                    continue

                header = variant_path.read_bytes()[:16]
                if len(header) < 16 or header[:4] != b"RIFF" or header[8:12] != b"WEBP":
                    invalid.append(f"{variant_name}: not a valid WebP")
                    continue

                with Image.open(variant_path) as vim:
                    vw, vh = vim.size
                    has_alpha = "A" in vim.getbands()
                expected_h = (
                    native_h if target_w == native_w else round(native_h * target_w / native_w)
                )
                if (vw, vh) != (target_w, expected_h):
                    invalid.append(
                        f"{variant_name}: expected {target_w}x{expected_h}, got {vw}x{vh}"
                    )
                if not has_alpha:
                    invalid.append(f"{variant_name}: missing alpha channel")
                if variant_path.stat().st_size >= master_size:
                    invalid.append(
                        f"{variant_name}: delivery ({variant_path.stat().st_size} B) "
                        f"not smaller than master ({master_size} B)"
                    )

        actual_files = {p.name for p in DELIVERY_DIR.glob("*.webp")}
        orphans = sorted(actual_files - expected_files)

        self.assertEqual(missing, [], f"Missing delivery illustration variants: {missing}")
        self.assertEqual(invalid, [], f"Invalid delivery illustration variants: {invalid}")
        self.assertEqual(orphans, [], f"Orphan delivery illustration variants: {orphans}")
