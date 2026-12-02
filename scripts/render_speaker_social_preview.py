"""Render people social cards locally for review (no deploy).

Usage: uv run python scripts/render_speaker_social_preview.py <outdir> <refimage> <reflabel> \
           <slug>:<name>:<role>:<portrait.jpg> [...]
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from content.person_social import _FONT_DIR, render_person_social_card  # noqa: E402

PAD = 40
LABEL_H = 70
PANEL_H = 630


def _label_font(size: int) -> ImageFont.FreeTypeFont:
    bold = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
    path = bold if bold.is_file() else _FONT_DIR / "AlegreyaSans-Regular.ttf"
    return ImageFont.truetype(str(path), size)


def side_by_side(
    card: Image.Image, ref: Image.Image, left_label: str, right_label: str
) -> Image.Image:
    ref = ref.convert("RGB")
    ref = ref.resize((round(ref.width * PANEL_H / ref.height), PANEL_H), Image.Resampling.LANCZOS)
    width = PAD * 3 + card.width + ref.width
    height = PAD * 2 + LABEL_H + PANEL_H
    canvas = Image.new("RGB", (width, height), (70, 70, 70))
    draw = ImageDraw.Draw(canvas)
    font = _label_font(28)
    for x, img, label in ((PAD, card, left_label), (PAD * 2 + card.width, ref, right_label)):
        draw.text((x, PAD), label, font=font, fill=(255, 255, 255))
        canvas.paste(img, (x, PAD + LABEL_H))
        draw.rectangle(
            (x - 1, PAD + LABEL_H - 1, x + img.width, PAD + LABEL_H + PANEL_H),
            outline=(160, 160, 160),
        )
    return canvas


def main() -> None:
    outdir, ref_path, ref_label, *people = sys.argv[1:]
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    ref = Image.open(ref_path)
    for spec in people:
        slug, name, role, portrait_path = spec.split(":", 3)
        portrait = Path(portrait_path).read_bytes() if portrait_path else None
        png = render_person_social_card(name=name, role=role, portrait=portrait)
        card_path = out / f"{slug}-social.png"
        card_path.write_bytes(png)
        card = Image.open(card_path)
        sbs = side_by_side(
            card, ref, f"NEW: /people/{slug}/social.png (1200x630)", f"EXISTING: {ref_label}"
        )
        sbs.save(out / f"{slug}-side-by-side.png", optimize=True)
        print(card_path, out / f"{slug}-side-by-side.png")


if __name__ == "__main__":
    main()
