# Speaker / people og card, v2 (for review, not deployed)

This replaces the rejected cream/lavender card. It is rendered locally by
`content/person_social.py` (`render_person_social_card`) via
`scripts/render_speaker_social_preview.py`. Nothing here is deployed.

## PNGs

| Person | New card (1200x630) | Side-by-side (new vs. existing site og image) |
|---|---|---|
| Alexey Grigorev | `alexeygrigorev-social.png` | `alexeygrigorev-side-by-side.png` (vs. podcast S24E04) |
| Adrian Brudaru | `adrianbrudaru-social.png` | `adrianbrudaru-side-by-side.png` (vs. Book of the Week) |
| Harish Shenoy | `harishshenoy-social.png` | `harishshenoy-side-by-side.png` (vs. podcast S24E01) |

Reference images, copied from prod as they are:
- `podcast_s24e04.jpg`: og:image of /podcast/s24/e04-from-genai-pilots-to-production
  (https://datatalks.club/images/podcast/s24e04-from-genai-pilots-to-production.jpg)
- `podcast_s24e01.jpg`: og:image of /podcast/s24/e01-competitions-beyond-kaggle-leaderboard
- `book_llm.jpg`: og:image of /books/build-large-language-model-from-scratch.html

The portraits are the photos prod already serves at `/images/authors/<slug>.jpg`.
Adrian's prod photo is only 128x128, so his avatar is a bit soft.

## Which template it follows and how

The match is the podcast episode link preview, the most common og card on
the site and the one that already shows a person. The Book of the Week card
uses the same template. Articles use their own cover art, and event banners
are uploaded 1000x1000 squares, so neither is a template to copy.

- A plain white canvas (#FFFFFF), no panels, bars or accent colours.
- Pure black text in **Alegreya Sans Regular**, the font of those cards. The font
  is vendored as `content/docs_assets/fonts/AlegreyaSans-Regular.ttf` under the
  SIL OFL licence, which sits next to it.
- Everything is centred. There are three lines, like the podcast card:
  1. a small top line `DataTalks.Club` (like `DataTalks.Club Podcast`)
  2. the large title, which is the person's name (like the episode title)
  3. a bottom row: a round photo with no ring, then text. On the podcast card
     that text is the guest name; here it is the person's role.
- Sizes come from measuring the 940x550 podcast card (top line 44px, title
  69px, row 44px, avatar 56px) and scaling by 1.2 for 1200x630. The vertical
  gaps between lines keep the same proportions, and the block is vertically
  centred like the original. Long names wrap to two lines like long episode
  titles. People with no photo get a neutral grey circle with their initials.
- There is no logo, because the podcast and book cards have none.

A guest's role now reads "Podcast Guest" rather than "Guest", the same
wording the page title uses.
