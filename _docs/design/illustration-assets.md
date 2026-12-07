# Adding illustration assets

Homepage and other design-system illustrations are stored in
`core/static/core/illustrations/` as canonical **lossless `VP8L` transparent WebP masters**.
The drawing keeps its own white fills; only the outer background is transparent.

## Responsive delivery copies (designer-approved contract)

Canonical lossless `VP8L` masters in `core/static/core/illustrations/*.webp` are kept
byte-for-byte intact (and remain the source for `content/social_images/` and
`check_illustration_quality.py`). Browser delivery serves responsive lossy WebP copies
generated directly from those lossless masters into
`core/static/core/illustrations/delivery/<name>-<width>w.webp` by
`uv run python scripts/build_illustration_delivery.py`:

- **Encoding floor:** lossy WebP RGB **`quality >= 85`** (default `85`), mandatory
  **lossless alpha (`alpha_quality=100`)**, encoder effort **`method=6`**. Never
  transcode from a lossy intermediate or drop below `quality=85`.
- **Width ladder:** `320w`, `480w`, `768w`, `1024w` (clamped to `<= native_width` and
  deduplicated per asset; downscaled via RGBA `LANCZOS`, never upscaled).
- **Markup contract:** render via `{% illustration_pair %}` (`core/templatetags/illustrations.py`)
  with fallback `src` pointing to the `768w` delivery copy, explicit `srcset` and slot-accurate
  `sizes`, explicit `width` and `height` matching the master aspect ratio (preventing CLS),
  `alt=""`, `decoding="async"`, `fetchpriority="high"` on above-the-fold light heroes, and
  unconditional `loading="lazy"` on `.doodle-dark` so hidden dark-theme variants are never
  fetched in light mode.

## How assets are produced

Use the repository's
[`website-illustrations` skill](../../.agents/skills/website-illustrations/SKILL.md)
for generation, chroma removal, strict border repairs and browser acceptance.
It is the maintained production playbook: built-in imagegen with actual image
references, complete illustrations with individually distinct blurbs, a uniform
saturated chroma backdrop, then transparency added by removing only that backdrop
and its contaminated fringe. The user's chroma preference replaces the earlier
native-transparency-first and pure-white-key procedures.

For a course robot, use `home-step-2.webp` as the drawing-style reference and the
historical robot-reading course image as the subject reference; exclude the
historical banner's lettering. Match each existing target to its own composition
anchor. A light-only repair does not authorize new dark companions.

For the homepage's light Step 1 and Step 3 border repair, Step 2 guides only edge
appearance. Keep each target's own blurb shape, interior texture and foreground;
only its outer border may change. The skill specifies pixel protection and
comparison, genuine alpha checks and desktop/mobile review on the light page.

The [2026-09-09 edge-repair record](references/blurb-edge-repair.json) is historical
evidence, not the current procedure. Its cloud-only outputs, white-key dark
sources and aggressive alpha cutoff must not be copied as the default recipe.
The [2026-09-10 light-border repair](references/light-border-repair.json) records
the complete illustration edits, measured chroma removal, exact pixel protection
and accepted desktop/mobile evidence for light Steps 1 and 3. Its measured key
values apply to those sources; check new outputs independently.

## Visual style & quick-reference checklist

Use this checklist before generating or accepting any new homepage, course,
Academy, or blog illustration:

1. **One simple idea per image**: at most 1–2 characters and 1 clear
   whiteboard/focus area with up to 3 bold icons. Never overload a drawing with
   3–4 people, 5–6 tiny panels/bubbles, or multi-row diagrams. Balance content
   across the full whiteboard width (no empty half-boards).
2. **Consistent hands & proportions**:
   - Seated learners at laptops use small, sleek dark-navy oval hands resting on
     the keyboard/desk (reference: `course-ml-zoomcamp.webp`,
     `course-ai-dev-tools-zoomcamp.webp`).
   - Standing presenters or gesturing characters use a soft curved arm with a
     small **open palm-up presenting gesture** toward the board (approved Step 2
     Option 3 style) — equal arm lengths on both sides.
   - Reject fists/balls, finger-guns, oversized dark blobs, 5-fingered white
     hands, detached twigs, or overly long spindly stick legs.
   - Ground standing figures firmly on the floor/desk baseline (never floating).
3. **Zero floating emphasis sparks**: never draw 3-line green excitement sparks,
   starbursts, or motion ticks above heads, books, diplomas, icons, or
   checkmarks.
4. **Unbroken outlines**: keep every ink stroke 100% continuous — no stylized
   white gaps where arms or elements cross borders. Keep icons cleanly inside
   their frames.
5. **Exact light vs. dark palette (no yellow leak in light mode)**:
   - **Light**: crisp pure `#ffffff` heads/whiteboards/cards (NEVER warm cream
     `#f4f1ea`), `#e4e9fa` laptop, flat `#2ea63b` green (uniform hue, zero
     blotches), `#1e2136` ink, soft feathery `#d4ddfc` periwinkle watercolor
     cloud.
   - **Dark**: warm off-white `#f4f1ea` heads/whiteboards/cards, `#e4e7f0`
     laptop, flat `#489458` green, `#141722` ink, smooth homogeneous feathery
     `#5b6280` slate-indigo cloud.
   - Always generate light first (never anchor a light redraw to a dark PNG).
6. **Lossless pipeline + mandatory visual & automated gates**:
   - Generate on uniform `#ff00ff` chroma, key with
     `.agents/skills/website-illustrations/scripts/finish_chroma.py`, encode as
     lossless `VP8L` WebP.
   - Run `uv run --script .agents/skills/website-illustrations/scripts/check_illustration_quality.py`
     (checks lossless `VP8L`, zero magenta spill, flat green fills, green-hue
     consistency, and crisp `#ffffff` light-mode white balance).
   - Inspect every candidate visually (100% + zoomed in) for hands, sparks,
     proportions, clutter, and mottling before installing.

## Requirements

- The repository's `uv` environment.
- ImageMagick for encoding and inspection. This environment provides ImageMagick
  6's `convert` and `identify`; use `magick` in place of `convert` on ImageMagick 7.
  Existing examples below using `magick` also work with `convert` here.
- For an externally supplied source image, a copy saved under `.tmp/`.

## Prepare the image

First inspect the generated PNG. Continue after the skill's chroma removal and
edge checks pass, with the cloud preserved and white drawing fills opaque. For an
accepted course image already at 1024 × 1024, encode without resizing:

```bash
identify -format '%f %wx%h %[channels] opaque=%[opaque]\n' \
  .tmp/illustration-sources/course-learning-light.png

convert .tmp/illustration-sources/course-learning-light.png \
  -define webp:lossless=true \
  .tmp/illustration-sources/course-learning-light.webp

identify -format '%f %wx%h %[channels] opaque=%[opaque]\n' \
  .tmp/illustration-sources/course-learning-light.webp
```

If an otherwise accepted source needs the declared canvas size, use proportional
resizing and transparent padding. This is for new assets, not border repairs
whose original drawing must retain its exact pixels and coordinates. Do not use
`!`, which can stretch the drawing:

```bash
convert .tmp/illustration-sources/course-learning-light.png \
  -background none -resize 1024x1024 -gravity center -extent 1024x1024 \
  -define webp:lossless=true \
  .tmp/illustration-sources/course-learning-light.webp
```

Lossless encoding avoids compression loss; resizing still resamples pixels.
Recheck the dimensions, alpha and actual page-edge previews after sizing. Copy
the reviewed WebP to its final static path only after those checks pass. Apply
the same encoding to the separately generated dark PNG; never derive its colors
or alpha from the light bitmap.

For an externally supplied image with excess transparent margins, trim from the
local copy and encode as lossless WebP:

```bash
magick .tmp/illustration-sources/new-step.png \
  -alpha on -background none -fuzz 5% -trim +repage \
  -define webp:lossless=true \
  core/static/core/illustrations/home-new-step.webp
```

Save sources fetched from an issue or another external location under
`.tmp/illustration-sources/` first, then trim from that local copy.

The `5%` fuzz is intentional. Issue attachments can contain isolated,
nearly-transparent edge pixels; a strict `-trim` treats those as artwork and leaves a
large transparent margin. Fuzz only finds the crop rectangle — it does not threshold,
recolour, or otherwise alter pixels inside it. Lower it if a source has intentionally
faint artwork at its edge; raise it only after checking the result visually.

Write to a temporary path and move it into place if you want the same atomicity the
retired `scripts/process_illustration.py` wrapper provided, so a failed conversion
cannot replace an existing asset with a partial file.

## Reproduce the homepage light/dark pairs

The homepage has four illustration slots. The approved light files are the
composition anchors; each dark file is a separate image-generation pass, not a CSS
filter or a recolour of the light bitmap.

| Slot | Light anchor | Dark companion | Canvas |
| --- | --- | --- | --- |
| Hero | `home-hero.webp` | `home-hero-dark.webp` | `1470x834` |
| Step 1 (`stuck`) | `home-stuck.webp` | `home-stuck-dark.webp` | `957x532` |
| Step 2 (`learning`) | `home-step-2.webp` | `home-step-2-dark.webp` | `957x532` |
| Step 3 (`shipping`) | `home-step-3.webp` | `home-step-3-dark.webp` | `957x532` |

Since the 2026-11-19 site feedback (1.2, "simpler illustrations, one idea per
image") the homepage itself draws the simplified set below; the four files above
stay as the anchors for the course pages that still use `learning` / `shipping`.
Each simplified drawing has one figure and one object, generated with the
built-in imagegen tool (backend unverified) on `#ff00ff` chroma with
`home-step-2.webp` / `home-step-2-dark.webp` as the style references.

| Slot | Light | Dark | Canvas |
| --- | --- | --- | --- |
| Hero (staircase) | `home-simple-hero.webp` | `home-simple-hero-dark.webp` | `1470x834` |
| Step 1 (`fundamentals`, reading) | `home-simple-fundamentals.webp` | `home-simple-fundamentals-dark.webp` | `957x532` |
| Step 2 (`community`, helping) | `home-simple-community.webp` | `home-simple-community-dark.webp` | `957x532` |
| Step 3 (`project`, laptop check) | `home-simple-project.webp` | `home-simple-project-dark.webp` | `957x532` |

### Review correction ledger

These decisions came from the illustration review and are part of the asset
specification. They apply to the regenerated dark companions unless explicitly
marked as a light-anchor constraint. The approved light files must not be edited
as part of that dark-companion generation. The explicit cloud-edge repair above
separately permits changes to light Step 1 and Step 3 backgrounds while preserving
their foregrounds and interior texture; only the outer border may change.

- **Scope:** regenerate the hero and Steps 1–3 as four dark assets. Keep the
  approved light assets byte-for-byte unchanged and use them as the composition
  anchors. Do not roll back or redesign the previously approved hero composition.
- **Geometry:** keep the hero at `1470x834`; keep every step at the same
  `957x532` canvas as Step 2. Steps 1–3 must have equal width and height, with
  equal figure scale and no squashing or stretching.
- **Composition and density:** preserve each light anchor's shapes, forms,
  object positions, proportions, labels, and crop. Keep the composition calm and
  no busier than the light anchor; add no props, people, text, or decorative
  elements.
- **Hands:** use the approved Step 2/Step 3 hand-drawing style consistently in
  the hero and all steps. Avoid any fist-like hand, closed-fist silhouette,
  outlined/open hand substitution, or disappearing hand. In particular, Step 3
  must use the small filled black hand from the approved light Step 3 anchor in
  both themes (review reference:
  `/home/alexey/.pocketshell/attachments/git-dtc-website-4/20260827-135641-01-clipboard.png`).
  The hero's second hand must remain visible and connected to the figure.
- **Step 1 expression:** keep the approved relatable, calm expression. It must
  not look scared or frightened, and its hand style must match the other slots.
- **Step 3 figures:** keep the figures the same visual size as Steps 1 and 2;
  do not squash the scene. Match the approved Step 1/2 background treatment in
  the light anchor and the hero-like treatment in the dark companion.
- **Dark treatment:** generate natively for the dark navy page. Preserve the
  light anchor's cloud shape and form, but make the cloud subdued and blended
  into the dark page like the approved dark hero. It must not look like a
  light-background image placed on navy.
- **Homepage pattern is authoritative:** use the accepted dark homepage assets
  for wash density, hue and edge behaviour. Their background is a compact,
  low-saturation charcoal/slate-indigo atmosphere close to the page, not a
  saturated cobalt or royal-blue cloud. The outer third must both darken and
  lose opacity into the exact surface. A technically transparent asset still
  fails if it reads as a closed scalloped/oval plate, a blue island, a pale
  feathered rim, or a large area of empty painted geometry.
- **Cloud-to-page connection:** use the same soft watercolor blur/blending
  treatment as the approved dark hero for all four dark assets. The cloud edge
  should dissolve irregularly into the navy with no hard cutout or bright rim
  (review references:
  `/home/alexey/.pocketshell/attachments/git-dtc-website-4/20260827-151805-01-clipboard.png`
  and
  `/home/alexey/.pocketshell/attachments/git-dtc-website-4/20260827-151820-01-clipboard.png`).
  Repeat this treatment independently for each step; do not copy one identical
  cloud/blurb between Steps 1–3 or replace any step's own cloud shape.
  Recheck the circled left-edge transitions in the annotated comparison
  `/home/alexey/.pocketshell/attachments/git-dtc-website-4/20260827-152005-01-annotated-clipboard-20260827-132005.png`;
  those transitions must blend into the page without a luminous border or a
  hard dark cutout.
- **Transparency and effects:** keep the irregular cloud/figures on a
  transparent outer canvas. No glow, shine, halo, aura, drop shadow, blue/white
  fringe, bright plate, rectangular background, or visible edge seam around the
  cloud, figures, hands, or feet.
- **Dark accents:** use the approved dark palette as the visual target:
  `--green: #2f6d59`, `--green-bright: #3a795e`, `--green-deep: #9bc9ad`,
  `--indigo: #b0b7f5`, and `--indigo-soft: #3e4778`. Keep the foreground colors
  close to the light anchor while making the dark companion feel native to the
  dark palette.

Use the built-in `imagegen` tool with the matching light file supplied as the
reference image. Save raw outputs under `.tmp/illustration-sources/`; do not use a
browser screenshot, a previous dark render, or an unrelated illustration as the
anchor. Image generation is not bit-for-bit deterministic, so the anchor, prompt
contract, dimensions, alpha check, and screenshot review are the reproducibility
requirements.

Use this shared prompt, replacing `<slot>` and `<anchor>`:

```text
Create the <slot> illustration as a fresh companion to the attached approved
light-theme anchor <anchor>. Preserve the anchor's exact composition, crop, canvas
ratio, character poses, object positions, proportions, labels, line weight, and
hand-drawn watercolor brush style. Keep the white paper/screens, green clothing and
green accents, and dark ink crisp and readable. This is a fresh generation, not a
generic redraw and not a flat recolour. Do not add props, text, people, glow, halo,
aura, drop shadow, busy decoration, or a rectangular panel.
```

For the light pass, append:

```text
Render for the light page: generate the complete drawing with its own irregular,
softly painted pale lavender cloud against the uniform chroma backdrop specified
below. Preserve the approved calm Step 1 expression, the hero's previously
approved composition with its visible second hand, and Step 3's small filled
black hand exactly as it appears in the approved light anchor.
```

For the dark pass, append:

```text
Render natively for the dark page: use a subdued indigo watercolor cloud whose
edge will blend into the dark page like the approved dark hero while keeping the
foreground colours close to the light anchor. Use the
approved dark green and indigo accents from the correction ledger. Generate the
complete drawing with its own cloud against the uniform chroma backdrop specified
below; its removal will let the actual dark page surface show through. No
light-mode background, checkerboard, rectangular plate, edge
seam, shine, glow, halo, coloured fringe, or blue aura around hands, bodies, or
feet. Preserve the hero's full previously approved composition and visible second
hand, the relatable Step 1 expression and exact labels, and Step 3's small filled
black hand matching the light anchor.
```

For either theme, append the skill's uniform saturated chroma requirements. Use
`#ff00ff` unless it occurs in the artwork; do not substitute white or a dark
opaque background. Remove the exterior key and inspect the resulting transparency
according to the skill before encoding. Light and dark assets must each look
clean on their respective real page/card/band backgrounds, without pixel noise,
halo, fringe, outline or plate.

Generate at the slot's aspect ratio. If the raw output needs a final canvas
normalisation, first remove the chroma backdrop, then preserve the recovered
alpha channel and centre it without stretching. Do not resample the preserved
original drawing during a border repair:

```bash
RAW=.tmp/illustration-sources/home-step-2-dark.png
TARGET=core/static/core/illustrations/home-step-2-dark.webp
magick "$RAW" -alpha on -background none -resize 957x532 \
  -gravity center -extent 957x532 -define webp:lossless=true "$TARGET"
```

Replace the names and dimensions for the other slots. The finished image must
have no rectangular edge, glow or coloured fringe; correct the key removal or regenerate the source
if it fails. Do not filter or mechanically recolour the drawing into shape.
The final asset must pass this check:

```bash
identify -format '%f %wx%h %[channels] opaque=%[opaque]\\n' \
  core/static/core/illustrations/home-*-dark.webp
```

The expected dark output is `srgba`, `opaque=false`, with the dimensions in the
table above. Wire the pair through
`templates/core/_home_illustration.html`; the include owns the variant map and the
shared CSS owns visibility, so both themes keep one layout slot.

### Dark cloud-edge review gate

Every dark-generation iteration must pass an edge review before it is wired into
the page. Do not judge the raw transparent file against the image viewer's white
or checkerboard background; judge it on the actual dark surfaces where it will
render. The hero sits on dark `--cream`/`--page` (`#13162a`); the step artwork sits
inside dark cards (`--card`, `#1b1f3a`) on the dark lavender band
(`--lavender`, `#232a52`).

For each target, create a temporary flattened preview on the relevant surfaces:

```bash
EDGE_DIR=.tmp/illustration-edge-review
mkdir -p "$EDGE_DIR"

magick core/static/core/illustrations/home-hero-dark.webp \
  -background '#13162a' -alpha background -flatten \
  "$EDGE_DIR/hero-on-page.png"

for NAME in home-stuck home-step-2 home-step-3; do
  magick "core/static/core/illustrations/${NAME}-dark.webp" \
    -background '#1b1f3a' -alpha background -flatten \
    "$EDGE_DIR/${NAME}-on-card.png"
  magick "core/static/core/illustrations/${NAME}-dark.webp" \
    -background '#232a52' -alpha background -flatten \
    "$EDGE_DIR/${NAME}-on-band.png"
done
```

Open the full-size previews and inspect the left cloud-to-page transitions marked
in the comparison reference
`/home/alexey/.pocketshell/attachments/git-dtc-website-4/20260827-152005-01-annotated-clipboard-20260827-132005.png`.
Zoom those areas to at least `200%` (or inspect the browser screenshot at native
size) before accepting an iteration.

| Acceptable | Reject and regenerate |
| --- | --- |
| The cloud keeps its own step-specific shape and the watercolor edge fades irregularly into the exact navy/card surface. | A bright rim, white/blue fringe, halo, shine, bloom, or aura surrounds the cloud or figures. |
| Transparency outside the artwork lets the page surface show through; there is no visible canvas boundary. | A hard cutout, straight seam, dark outline, rectangular/oval plate, or opaque background appears at the edge. |
| The cloud remains visible but subdued, with the same visual blending idea as the dark hero repeated independently for each slot. | The cloud looks like a light-mode asset placed on navy, disappears into the page, or uses one copied cloud/blurb for all steps. |
| Ink, white screens, hands, and feet stay crisp at the edge; the approved hand shapes remain intact. | Edge processing softens or clips the ink, creates a glow around hands/feet, or changes a hand into a fist/open outlined substitute. |

If any red-circled transition fails, reject the candidate. Revisit outer-key
removal if it caused the defect, or regenerate the source. Do not disguise a
damaged cloud edge with a CSS filter, recolour, crop or blur.
Repeat the flattened-surface check after every new generation and again after
the real-site screenshot check below.

Finally, take and read real browser screenshots at `1440x900` and `390x844` in both
themes. Wait for each image's `complete`, `naturalWidth > 0`, and `decode()` before
capturing; otherwise a screenshot can falsely show an undecoded blank below the
fold. Check the hero and all three steps for composition, equal step dimensions,
transparent edges, no glow/halo/rectangle, and exactly one visible theme variant.
Keep screenshots below `.tmp/`, then run the focused homepage tests:

```bash
uv run pytest core/tests/test_homepage.py -q
```

## Index hero pairs

The index heroes drawn through `templates/core/_hero_illustration.html` are
`1254x1254` pairs in the podcast hero's style. `newsletter-hero.webp` /
`newsletter-hero-dark.webp` (the `/newsletter` hero: a reader opening an
envelope of event, video and article cards) were generated with the built-in
imagegen tool through Codex (backend unverified) on `#ff00ff` chroma, with
`podcast-hero.webp` / `podcast-hero-dark.webp` as the style references; the
dark file is its own pass from the light composition, finished with
`finish_chroma.py` at default parameters. A follow-up edit removed the green
spark lines over the cards and drew the hands as small dark ovals, per the
illustration style rules.

## Wire it into a page

1. Choose a stable filename under `core/static/core/illustrations/`.
2. Add or update the variant map in the owning illustration include, such as
   `templates/core/_home_illustration.html`.
3. Keep decorative-image attributes and the surrounding semantic copy unchanged.
4. Do not commit the downloaded source or generated previews from `.tmp/`.

## Verify the result

Inspect the dimensions, format, and alpha channel:

```bash
file core/static/core/illustrations/home-new-step.webp
identify -verbose core/static/core/illustrations/home-new-step.webp \
  | rg 'Geometry|Type:|Alpha:'
```

Read the image against both a light and dark background, then run the focused page
tests. For homepage artwork, also check the desktop and mobile layouts because
natural image aspect ratios affect the climb-card rhythm:

```bash
uv run pytest core/tests/test_homepage.py -q
uv run --frozen python scripts/ci.py test-playwright-core
```

The full illustration convention and accessibility contract are documented in
`_docs/design/design-system.md`.
