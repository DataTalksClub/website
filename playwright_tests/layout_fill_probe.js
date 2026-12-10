// Finds layout boxes whose content leaves a large part of the box empty.
//
// A "box" is a visible container inside <main> that is not a full-bleed band:
// a drawn panel or card (background, border or shadow), or the content column
// of a band (`.shell`-like child of a full-viewport band).  Its *content* is
// the union of the text runs, replaced elements (img, svg, video, form
// controls) and drawn child boxes inside it.  A full-bleed band is a
// background, not a box: its inner column is measured instead.
//
// Reports
//   empty_side   content hugs one side and leaves more than `share` of the box
//                width (and more than `minPx`) empty on the other side — the
//                "Learn by building" panel and the old left-aligned FAQ.
//                `source` says what was measured: "panel" (a drawn box),
//                "column" (a band's content column) or "split" (the words
//                track of a picture + words grid).
//   card_row     cards that sit in one row but end at very different heights
//                inside equal boxes (one card's content fills it, the next
//                card is half empty) or whose boxes differ in height.
//   vgap         a vertical stretch of <main> with no content taller than
//                `gapPx`.
//   overflow     content wider than the viewport (phone breakage).
//   scroller     an element that scrolls sideways because its content does
//                not fit (not a code block or snap carousel).
//   bands        per full-bleed band: the left/right edges of its content, so
//                the caller can compare neighbouring sections.
//
// Elements marked `data-layout-fill="ignore"` (and their subtree) are skipped;
// use it only for a box whose emptiness is the design (a map, a canvas).
(opts) => {
  const share = opts && opts.share != null ? opts.share : 0.25;
  const minPx = opts && opts.minPx != null ? opts.minPx : 160;
  const gapPx = opts && opts.gapPx != null ? opts.gapPx : 240;
  const vw = document.documentElement.clientWidth;
  const main = document.querySelector("main") || document.body;

  const transparent = (c) => !c || c === "transparent" || /rgba\([^)]*,\s*0\)$/.test(c);
  const describe = (el) => {
    let s = el.tagName.toLowerCase();
    if (el.id) s += "#" + el.id;
    const cls = [...el.classList].filter((c) => !/^(js-|is-)/.test(c)).slice(0, 3);
    if (cls.length) s += "." + cls.join(".");
    return s;
  };
  const path = (el) => {
    const parts = [];
    for (let e = el; e && e !== main && parts.length < 4; e = e.parentElement) parts.unshift(describe(e));
    return parts.join(" > ");
  };
  // Decorative art is aria-hidden but still drawn, so aria-hidden is not "hidden" here.
  const hiddenSel = "[hidden], .sr-only, .visually-hidden, dialog:not([open]), [data-layout-fill='ignore']";
  // Code and tables are ragged by nature: their width follows the longest line.
  const RAGGED = "pre, code, table, .code-block";
  const shownCache = new Map();
  const shown = (el) => {
    if (shownCache.has(el)) return shownCache.get(el);
    let v = !el.closest(hiddenSel);
    if (v) {
      const st = getComputedStyle(el);
      v = st.visibility !== "hidden" && st.display !== "none" && parseFloat(st.opacity) > 0;
    }
    shownCache.set(el, v);
    return v;
  };
  const drawn = (el) => {
    const st = getComputedStyle(el);
    if (!transparent(st.backgroundColor) || st.backgroundImage !== "none") return true;
    if (st.boxShadow && st.boxShadow !== "none") return true;
    for (const side of ["Top", "Right", "Bottom", "Left"]) {
      if (parseFloat(st["border" + side + "Width"]) > 0 && !transparent(st["border" + side + "Color"])) {
        // A single rule line (a divider) is not a box.
        const sides = ["Top", "Right", "Bottom", "Left"].filter(
          (s) => parseFloat(st["border" + s + "Width"]) > 0 && !transparent(st["border" + s + "Color"])
        );
        return sides.length >= 3;
      }
    }
    return false;
  };
  const fullBleed = (r) => r.width >= vw - 2;
  // Clip by scrolling ancestors so a horizontal scroller measures as its frame.
  const clipCache = new Map();
  const clipOf = (el) => {
    if (!el || el === document.body || el === document.documentElement) return null;
    if (clipCache.has(el)) return clipCache.get(el);
    let c = clipOf(el.parentElement);
    const st = getComputedStyle(el);
    if (st.overflowX !== "visible" || st.overflowY !== "visible") {
      const a = el.getBoundingClientRect();
      c = c
        ? {
            left: Math.max(c.left, a.left),
            right: Math.min(c.right, a.right),
            top: Math.max(c.top, a.top),
            bottom: Math.min(c.bottom, a.bottom),
          }
        : { left: a.left, right: a.right, top: a.top, bottom: a.bottom };
    }
    clipCache.set(el, c);
    return c;
  };
  const clipped = (el, r) => {
    let { left, right, top, bottom } = r;
    const c = clipOf(el.parentElement);
    if (c) {
      left = Math.max(left, c.left);
      right = Math.min(right, c.right);
      top = Math.max(top, c.top);
      bottom = Math.min(bottom, c.bottom);
    }
    return right - left >= 1 && bottom - top >= 1 ? { left, right, top, bottom } : null;
  };

  // 1. Every content rect in <main>, tagged with the element that owns it.
  const items = [];
  const REPLACED = "img, svg, video, picture, canvas, iframe, input, select, textarea, button, audio";
  const walker = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (!n.textContent.trim()) continue;
    const el = n.parentElement;
    if (!el || el.closest("svg") || !shown(el)) continue;
    const range = document.createRange();
    range.selectNodeContents(n);
    for (const r of range.getClientRects()) {
      if (r.width < 1 || r.height < 1) continue;
      const c = clipped(el, r);
      if (c) items.push({ el, r: c, text: true });
    }
  }
  const all = [...main.querySelectorAll("*")];
  for (const el of all) {
    if (!shown(el)) continue;
    const isReplaced = el.matches(REPLACED) && !el.parentElement.closest("svg");
    const isDrawn = !isReplaced && drawn(el);
    if (!isReplaced && !isDrawn) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || fullBleed(r)) continue;
    const c = clipped(el, r);
    if (c) items.push({ el, r: c, drawn: isDrawn });
  }

  // Each item extends the content union of every ancestor up to <main>.
  const unions = new Map();
  for (const it of items) {
    const r = it.r;
    for (let a = it.el.parentElement; a; a = a.parentElement) {
      const u = unions.get(a);
      if (u) {
        u.left = Math.min(u.left, r.left);
        u.right = Math.max(u.right, r.right);
        u.top = Math.min(u.top, r.top);
        u.bottom = Math.max(u.bottom, r.bottom);
      } else {
        unions.set(a, { left: r.left, right: r.right, top: r.top, bottom: r.bottom });
      }
      if (a === main) break;
    }
  }
  const union = (box) => unions.get(box) || null;
  const inner = (el) => {
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return {
      left: r.left + parseFloat(st.paddingLeft) + parseFloat(st.borderLeftWidth),
      right: r.right - parseFloat(st.paddingRight) - parseFloat(st.borderRightWidth),
      top: r.top + parseFloat(st.paddingTop) + parseFloat(st.borderTopWidth),
      bottom: r.bottom - parseFloat(st.paddingBottom) - parseFloat(st.borderBottomWidth),
    };
  };
  const round = (v) => Math.round(v);

  // 2. Boxes: drawn panels/cards, and the content column of full-bleed bands.
  const boxes = new Set();
  const columns = new Set();
  const bands = [];
  for (const el of all) {
    if (!shown(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.height < 40) continue;
    if (fullBleed(r)) {
      // The band's content column: its widest non-full-bleed descendant chain.
      let col = el;
      while (col && col.children.length === 1 && fullBleed(col.getBoundingClientRect())) col = col.children[0];
      if (col && col !== el && !fullBleed(col.getBoundingClientRect())) {
        boxes.add(col);
        columns.add(col);
      }
      continue;
    }
    if (el.matches(REPLACED) || el.closest(RAGGED)) continue;
    if (drawn(el) && r.width >= 320) boxes.add(el);
  }
  // Bands for the neighbour comparison: top-level sections of <main>.
  for (const el of main.children) {
    if (!shown(el)) continue;
    const u = union(el);
    if (!u) continue;
    const r = el.getBoundingClientRect();
    bands.push({ element: describe(el), top: round(r.top + scrollY), left: round(u.left), right: round(u.right) });
  }

  const findings = [];
  for (const box of boxes) {
    const b = inner(box);
    const w = b.right - b.left;
    if (w < 320) continue;
    const u = union(box);
    if (!u) continue;
    const leftGap = Math.max(0, u.left - b.left);
    const rightGap = Math.max(0, b.right - u.right);
    const threshold = Math.max(minPx, share * w);
    const side = rightGap > threshold && leftGap < rightGap / 3 ? "right" : leftGap > threshold && rightGap < leftGap / 3 ? "left" : null;
    if (side) {
      findings.push({
        kind: "empty_side",
        side,
        path: path(box),
        element: describe(box),
        box_width: round(w),
        content_width: round(u.right - u.left),
        empty_px: round(side === "right" ? rightGap : leftGap),
        empty_share: Math.round(((side === "right" ? rightGap : leftGap) / w) * 100) / 100,
        top: round(b.top + scrollY),
        // "column": a band's content column; "panel": a drawn box.
        source: columns.has(box) ? "column" : "panel",
      });
    }
  }

  // 2b. Columns of a two-column split (media + text): the text column's
  // content should reach across its own track, not stop at a measure and
  // leave the track's far side empty.
  for (const box of boxes) {
    const st = getComputedStyle(box);
    const grid = st.display.includes("grid") ? box : box.querySelector(":scope > *");
    const g = grid && getComputedStyle(grid);
    if (!g || !g.display.includes("grid")) continue;
    const tracks = g.gridTemplateColumns.split(" ").filter(Boolean);
    if (tracks.length !== 2) continue;
    const cells = [...grid.children].filter(shown);
    const isMedia = (c) => c.matches(REPLACED) || (!c.querySelector("p") && c.querySelector("img, svg, picture"));
    // Only a media + text split: one cell is the picture, the other the words.
    if (!cells.some(isMedia)) continue;
    for (const cell of cells) {
      if (isMedia(cell) || !cell.querySelector("p")) continue;
      const c = inner(cell);
      const u = union(cell);
      if (!u) continue;
      const w = c.right - c.left;
      const rightGap = c.right - u.right;
      if (w >= 240 && rightGap > Math.max(96, 0.2 * w)) {
        findings.push({
          kind: "empty_side",
          side: "right",
          path: path(cell),
          element: describe(cell),
          box_width: round(w),
          content_width: round(u.right - u.left),
          empty_px: round(rightGap),
          empty_share: Math.round((rightGap / w) * 100) / 100,
          top: round(c.top + scrollY),
          // The drawn box the split sits in: a small card's words follow
          // its record, so the guard only fails a split in a wide panel.
          panel_width: round(box.getBoundingClientRect().width),
          source: "split",
        });
      }
    }
  }

  // 3. Card rows: siblings with drawn boxes sharing a top edge.
  const parents = new Set();
  for (const box of boxes) if (box.parentElement) parents.add(box.parentElement);
  for (const parent of parents) {
    const cards = [...parent.children].filter((c) => boxes.has(c) && drawn(c));
    if (cards.length < 2) continue;
    // A carousel's cards are clipped by the strip; their off-screen parts are not empty.
    if (getComputedStyle(parent).overflowX !== "visible") continue;
    const rows = new Map();
    for (const c of cards) {
      const t = round(c.getBoundingClientRect().top);
      const key = [...rows.keys()].find((k) => Math.abs(k - t) <= 2);
      rows.set(key ?? t, [...(rows.get(key ?? t) || []), c]);
    }
    for (const row of rows.values()) {
      if (row.length < 2) continue;
      const hs = row.map((c) => c.getBoundingClientRect().height);
      const fills = row.map((c) => {
        const i = inner(c);
        const u = union(c);
        return u ? Math.max(0, i.bottom - u.bottom) : i.bottom - i.top;
      });
      const hMax = Math.max(...hs);
      const hMin = Math.min(...hs);
      const fMax = Math.max(...fills);
      const fMin = Math.min(...fills);
      const heightMismatch = hMax - hMin > Math.max(24, 0.15 * hMax);
      const fillMismatch = fMax - fMin > Math.max(96, 0.3 * hMax);
      if (heightMismatch || fillMismatch) {
        findings.push({
          kind: "card_row",
          path: path(parent),
          element: describe(row[0]),
          cards: row.length,
          heights: hs.map(round),
          bottom_empty: fills.map(round),
          top: round(row[0].getBoundingClientRect().top + scrollY),
        });
      }
    }
  }

  // 4. Vertical gaps with no content.
  const spans = items
    .filter((it) => !it.drawn)
    .map((it) => [it.r.top + scrollY, it.r.bottom + scrollY])
    .sort((a, b) => a[0] - b[0]);
  let reach = spans.length ? spans[0][1] : 0;
  for (const [t, bt] of spans) {
    if (t - reach > gapPx) findings.push({ kind: "vgap", top: round(reach), gap: round(t - reach), path: "main" });
    reach = Math.max(reach, bt);
  }

  // 5. Horizontal overflow.
  const docW = document.documentElement.scrollWidth;
  if (docW > vw + 1) {
    const wide = items
      .filter((it) => it.r.right > vw + 1 || it.r.left < -1)
      .slice(0, 3)
      .map((it) => path(it.el));
    findings.push({ kind: "overflow", path: wide.join(" | ") || "document", scroll_width: docW, viewport: vw });
  }

  // 6. Scrollbars inside the page: an element that scrolls sideways because
  // its content does not fit (a table whose last column is cut off).  Code
  // blocks and snap carousels scroll by design; a scroller marked
  // data-layout-fill="scroller" is an intended one too.
  for (const el of all) {
    if (!shown(el) || el.closest("pre, code, .code-block, [data-layout-fill='scroller']")) continue;
    const st = getComputedStyle(el);
    if (st.overflowX !== "auto" && st.overflowX !== "scroll") continue;
    if (st.scrollSnapType !== "none") continue;
    if (el.scrollWidth > el.clientWidth + 1) {
      findings.push({
        kind: "scroller",
        path: path(el),
        element: describe(el),
        scroll_width: el.scrollWidth,
        client_width: el.clientWidth,
        top: round(el.getBoundingClientRect().top + scrollY),
      });
    }
  }

  return { viewport: vw, findings, bands };
};
