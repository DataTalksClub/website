// The projector view of a Q&A room: the ranked queue on the left, one
// spotlighted question at a time in a separate focus view, and the join QR
// when the room is empty. The presenter marks questions answered (server
// state — the room stops listing them) and undo brings the last one back.
// Every control outside the core list contract is wired only when present,
// so the same script also runs against the bare presenter fixtures used in
// the live-updates regression.
(function () {
  "use strict";
  var qna = window.EventQna;
  var list = document.getElementById("qna-list");
  var empty = document.getElementById("qna-empty");
  var heading = document.getElementById("qna-present-heading");
  var template = document.getElementById("qna-present-question");
  var banner = document.getElementById("qna-banner");
  var queueSection = document.getElementById("qna-present-queue");
  var stageSection = document.getElementById("qna-present-stage");
  var stageText = document.getElementById("qna-present-text");
  var stageMeta = document.getElementById("qna-present-meta");
  var prevButton = document.getElementById("qna-present-prev");
  var nextButton = document.getElementById("qna-present-next");
  var stageAnswered = document.getElementById("qna-present-stage-answered");
  var stagePin = document.getElementById("qna-present-stage-pin");
  var undoButton = document.getElementById("qna-present-undo");
  var spotButton = document.getElementById("qna-present-spot");
  var qrButton = document.getElementById("qna-present-qr");
  var themeButton = document.getElementById("qna-present-theme");
  var fullButton = document.getElementById("qna-present-full");
  var progress = document.getElementById("qna-present-progress");
  var more = document.getElementById("qna-present-more");
  var cueNode = document.getElementById("qna-present-cue");
  var overlay = document.getElementById("qna-present-overlay");
  var overlayClose = document.getElementById("qna-present-overlay-close");
  var overlayQr = document.getElementById("qna-present-overlay-qr");
  var overlayUrl = document.getElementById("qna-present-overlay-url");
  var joinUrl = document.getElementById("qna-present-join");

  // Motion is a privilege: the queue animates only when the operator has
  // not asked the system to reduce motion (design system rule).
  var MOTION = window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: no-preference)").matches;

  var items = [];
  var previews = new Map();
  var previewEpoch = 0;
  var revision = qna.config.revision || 0;
  var presenterKey;
  var previewTimeout;

  // Spotlight walks the server-ordered queue; answered is server state
  // (a PATCH), so every open presenter reflects it on the next poll.
  var spotlight = null;
  var lastAnswered = null;
  var busy = new Set();
  var failures = new Map();
  var overlayPinned = false;
  var overlayDismissed = false;
  var loaded = false;
  var painted = false;

  // ------------------------------------------------------------------
  // Push previews (unchanged core: decrypt, validate, supersede).
  // ------------------------------------------------------------------
  function acceptSnapshot(result) {
    if (!result) {
      clearPreview();
      return true;
    }
    // A replica may answer 304 while a newer preview is still decrypting.
    // The trailing read will reconcile it, with a hard expiry as a backstop.
    if (result.notModified) return true;
    if (Number.isSafeInteger(result.value.revision)) {
      if (result.value.revision < revision) return false;
      revision = result.value.revision;
    } else {
      previewEpoch++;
    }
    previews.clear();
    window.clearTimeout(previewTimeout);
    return true;
  }

  function clearPreview() {
    previewEpoch++;
    window.clearTimeout(previewTimeout);
    if (previews.size) {
      previews.clear();
      repaint();
    }
  }

  // Never wait for decryption before the HTTP read. An opaque change (including
  // moderation) or disconnect supersedes pending decrypts. A newer HTTP
  // revision also rejects any older preview that finishes decrypting late.
  async function preview(encoded) {
    var key = qna.config.presenter_key;
    if (!encoded || typeof encoded !== "string" || encoded.length > 16384 ||
        !/^[a-f0-9]{64}$/.test(key || "") || !window.crypto || !window.crypto.subtle) {
      clearPreview();
      return;
    }
    var epoch = previewEpoch;
    try {
      if (!presenterKey) {
        var bytes = Uint8Array.from(key.match(/../g), function (pair) { return parseInt(pair, 16); });
        presenterKey = crypto.subtle.importKey("raw", bytes, "AES-GCM", false, ["decrypt"]);
      }
      var data = Uint8Array.from(atob(encoded), function (c) { return c.charCodeAt(0); });
      var plaintext = await crypto.subtle.decrypt(
        { name: "AES-GCM", iv: data.slice(0, 12) }, await presenterKey, data.slice(12)
      );
      if (epoch !== previewEpoch || document.hidden || banner.dataset.state !== "open") {
        return;
      }
      var item = JSON.parse(new TextDecoder().decode(plaintext));
      var id = item.question_id;
      if (!Number.isSafeInteger(item.revision) || item.revision <= revision ||
          typeof id !== "string" || !/^[A-Za-z0-9_-]{1,26}$/.test(id) || id in Object.prototype ||
          typeof item.text !== "string" || !item.text.trim() || item.status !== "visible" ||
          item.score !== 1 || item.pinned !== false || item.author_name !== null ||
          !Number.isFinite(Date.parse(item.created_at))) return;
      revision = item.revision;
      if (items.some(function (row) { return row.question_id === id; })) return;
      if (!previews.size) previewTimeout = window.setTimeout(clearPreview, 10000);
      previews.set(id, item);
      repaint();
    } catch (_) {
      // Invalid or unsupported previews still have the ordinary HTTP fallback.
    }
  }

  // ------------------------------------------------------------------
  // The queue: items + previews that the server still lists as visible.
  // ------------------------------------------------------------------
  function statusOf(item) {
    // The bare regression fixtures omit status; an unlabelled row is live.
    return item.status || "visible";
  }

  function serverQueue() {
    return items.concat(Array.from(previews.values())).filter(function (item) {
      return statusOf(item) === "visible";
    });
  }

  function queueIndex(rows, id) {
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].question_id === id) return i;
    }
    return -1;
  }

  // ------------------------------------------------------------------
  // Answered state lives on the server. A PATCH both flips the row out of
  // the queue on every presenter and arms the toolbar's single-level undo.
  // ------------------------------------------------------------------
  function patchQuestion(id, body, onDone, onFail) {
    busy.add(id);
    failures.delete(id);
    repaint();
    qna.api("questions/" + encodeURIComponent(id) + "/", {
      method: "PATCH",
      body: body,
    }).then(function () {
      onDone();
      // The PATCH response carries no rows, so read the queue once right
      // away instead of waiting for the next scheduled poll or a websocket
      // hint. Same sort and render callback as boot.
      qna.poll(currentSort(), applySnapshot);
    }).catch(function (error) {
      if (onFail) onFail(error);
      failures.set(id, error.message || "The question could not be updated.");
      cue(error.message || "The question could not be updated.", false);
    }).finally(function () {
      busy.delete(id);
      repaint();
    });
  }

  function markAnswered(id) {
    if (busy.has(id)) return;
    patchQuestion(id, { status: "answered" }, function () {
      lastAnswered = id;
      if (spotlight === id) spotlight = null;
      qna.announce("Question marked answered.");
      cue("Marked answered", true);
    });
  }

  // The original presenter's one-pin-per-room bookmark: the server retires
  // the previous pin, the poll brings every presenter back in sync.
  function patchPin(id) {
    if (busy.has(id)) return;
    var item = null;
    for (var i = 0; i < items.length; i++) {
      if (items[i].question_id === id) { item = items[i]; break; }
    }
    if (!item) return;
    var pinned = !!item.pinned;
    patchQuestion(id, { pinned: !pinned }, function () {
      qna.announce(pinned ? "Pin removed." : "Question pinned.");
      cue(pinned ? "Unpinned" : "Pinned", false);
    });
  }

  function undo() {
    if (lastAnswered === null) return;
    var id = lastAnswered;
    lastAnswered = null;
    patchQuestion(id, { status: "visible" }, function () {
      qna.announce("Question restored to the queue.");
      cue("Restored", false);
    }, function () {
      // The question is still answered: re-arm undo so the retry is one
      // click away.
      lastAnswered = id;
    });
  }

  // ------------------------------------------------------------------
  // The cue: one quiet toast above the toolbar. With undo armed it stays
  // six seconds and carries its own Undo button; otherwise 2.6.
  // ------------------------------------------------------------------
  var cueTimer;
  function showCue(show) {
    if (!cueNode) return;
    cueNode.classList.toggle("show", show);
  }

  function cue(message, withUndo) {
    if (!cueNode) return;
    window.clearTimeout(cueTimer);
    cueNode.textContent = "";
    if (!message) return;
    var label = document.createElement("span");
    label.textContent = message;
    cueNode.appendChild(label);
    if (withUndo && lastAnswered !== null) {
      var undoInCue = document.createElement("button");
      undoInCue.type = "button";
      undoInCue.textContent = "Undo";
      undoInCue.addEventListener("click", undo);
      cueNode.appendChild(undoInCue);
      cueTimer = window.setTimeout(function () { showCue(false); }, 6000);
    } else {
      cueTimer = window.setTimeout(function () { showCue(false); }, 2600);
    }
    showCue(true);
  }

  // ------------------------------------------------------------------
  // Rows.
  // ------------------------------------------------------------------
  function buildRow(row, first) {
    var id = first.question_id;
    row.classList.add("qna-present-item");
    if (template) row.appendChild(template.content.cloneNode(true));
    var text = row.querySelector(".qna-question-text");
    var meta = row.querySelector(".qna-meta");
    var note = row.querySelector(".qna-item-note");
    var count = row.querySelector(".qna-present-count");
    var pinButton = row.querySelector('[name="pin"]');
    var answeredButton = row.querySelector('[name="answered"]');
    row.querySelectorAll("button").forEach(function (button) {
      button.setAttribute("data-qna-action", button.name);
    });

    if (pinButton) {
      pinButton.addEventListener("click", function () { patchPin(id); });
    }
    if (answeredButton) {
      answeredButton.addEventListener("click", function () { markAnswered(id); });
    }

    return function (item) {
      row.classList.toggle("is-pinned", !!item.pinned);
      row.classList.toggle("is-selected", spotlight === id);
      text.textContent = item.text;
      // The score column already carries the count; the meta line stays
      // author-only so the number is never said twice on the same row.
      meta.textContent = item.author_name || "Anonymous";
      note.textContent = failures.get(id) || "";
      if (pinButton) {
        pinButton.setAttribute("aria-pressed", item.pinned ? "true" : "false");
        pinButton.disabled = busy.has(id);
      }
      if (answeredButton) answeredButton.disabled = busy.has(id);
      if (count) {
        count.textContent = String(item.score);
        if (MOTION && row.dataset.qnaCount !== undefined &&
            row.dataset.qnaCount !== String(item.score)) {
          count.classList.remove("pop");
          // Force a reflow so re-adding the class restarts the animation.
          void count.offsetWidth;
          count.classList.add("pop");
        }
        row.dataset.qnaCount = String(item.score);
      }
    };
  }

  function playFlip(li, fromTop) {
    if (!MOTION || !li.animate) return;
    var toTop = li.getBoundingClientRect().top;
    var delta = fromTop - toTop;
    if (!delta) return;
    li.animate(
      [{ transform: "translateY(" + delta + "px)" }, { transform: "translateY(0)" }],
      { duration: 220, easing: "cubic-bezier(0.22, 1, 0.36, 1)" }
    );
  }

  var renderRows = qna.createList(list, {
    key: function (item) { return item.question_id; },
    build: buildRow,
  });

  function renderList(rows) {
    if (!list) return;
    var before = {};
    if (MOTION && painted) {
      Array.prototype.forEach.call(list.children, function (li) {
        before[li.getAttribute("data-qna-key")] = li.getBoundingClientRect().top;
    });
    }
    renderRows(rows);
    if (MOTION && painted) {
      Array.prototype.forEach.call(list.children, function (li) {
        var key = li.getAttribute("data-qna-key");
        var from = before[key];
        if (from === undefined) {
          li.classList.add("entering");
        } else {
          playFlip(li, from);
        }
      });
    }
    painted = true;
    layoutQueue();
  }

  // ------------------------------------------------------------------
  // Whole rows only: the card's height snaps to a row boundary, so the
  // projector never shows a half-painted question, and the folded rows
  // stay reachable (wheel, touch, keyboard scroll) with "+ N more in the
  // queue" counting the ones below the fold.
  // ------------------------------------------------------------------
  function layoutQueue() {
    if (!list) return;
    list.style.maxHeight = "";
    if (!list.offsetParent) {
      updateMoreNote();
      return;
    }
    // With the cap cleared, flexbox shrinks the card to the space the
    // queue frame offers; that height is the whole-row budget. Rows are
    // measured from the content origin so the hairline gaps between them
    // count against the budget too.
    var limit = list.clientHeight;
    var borders = list.offsetHeight - list.clientHeight;
    var kids = list.children;
    if (!kids.length) {
      updateMoreNote();
      return;
    }
    // If every row already fits, show them all and skip the fold.
    if (list.scrollHeight <= list.clientHeight) {
      updateMoreNote();
      return;
    }
    // Measure rows from their untransformed layout offsets so entrance
    // animations and fractional rounding cannot hide a row.
    var first = kids[0];
    var fit = 0;
    var height = 0;
    for (var i = 0; i < kids.length; i++) {
      var row = kids[i];
      var depth = row.offsetTop - first.offsetTop;
      var rowHeight = row.offsetHeight;
      if (depth + rowHeight > limit) break;
      height = depth + rowHeight;
      fit++;
    }
    if (fit > 0 && fit < kids.length) {
      // Floor the sum: a fraction of a pixel more would show the top
      // sliver of the first folded row.
      list.style.maxHeight = Math.floor(height + borders) + "px";
    }
    updateMoreNote();
  }

  function updateMoreNote() {
    if (!more) return;
    var below = 0;
    if (list && list.offsetParent) {
      var edge = list.getBoundingClientRect().bottom;
      Array.prototype.forEach.call(list.children, function (li) {
        if (li.getBoundingClientRect().top >= edge) below++;
      });
    }
    // The note never leaves the flow: the empty state keeps its single
    // line (a no-break space) so the card's whole-row budget does not
    // shift when rows fold or the fold clears.
    more.textContent = below ? "+ " + below + " more in the queue" : "\u00A0";
  }

  var layoutFrame = 0;
  function scheduleLayout() {
    if (layoutFrame || !window.requestAnimationFrame) return;
    layoutFrame = window.requestAnimationFrame(function () {
      layoutFrame = 0;
      layoutQueue();
    });
  }

  var moreFrame = 0;
  function scheduleMoreNote() {
    if (moreFrame || !window.requestAnimationFrame) return;
    moreFrame = window.requestAnimationFrame(function () {
      moreFrame = 0;
      updateMoreNote();
    });
  }
  window.addEventListener("resize", scheduleLayout);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(scheduleLayout);
  }

  // ------------------------------------------------------------------
  // The focus view: the same card anatomy and typography as the list —
  // the question is separated from the queue, not blown up.
  // ------------------------------------------------------------------
  var lastStageKey = null;
  function renderStage(rows) {
    var item = null;
    if (spotlight !== null) {
      var index = queueIndex(rows, spotlight);
      if (index < 0) {
        spotlight = null;
      } else {
        item = rows[index];
      }
    }
    var focusing = spotlight !== null;
    if (queueSection) queueSection.hidden = focusing;
    if (stageSection) stageSection.hidden = !focusing;
    if (!focusing) {
      lastStageKey = null;
      return;
    }
    if (!stageText || !stageMeta) return;
    if (MOTION && lastStageKey !== null && lastStageKey !== item.question_id &&
        stageSection.animate) {
      stageSection.animate(
        [{ opacity: 0.35, transform: "translateY(6px)" }, { opacity: 1, transform: "translateY(0)" }],
        { duration: 220, easing: "ease-out" }
      );
    }
    lastStageKey = item.question_id;
    stageText.textContent = item.text;
    stageMeta.textContent = "";
    var chip = document.createElement("span");
    chip.className = "qna-present-score-chip";
    chip.textContent = item.score + (item.score === 1 ? " vote" : " votes");
    stageMeta.appendChild(chip);
    stageMeta.appendChild(document.createTextNode(item.author_name || "Anonymous"));
    if (prevButton) prevButton.disabled = index <= 0;
    if (nextButton) nextButton.disabled = index >= rows.length - 1;
    if (stagePin) {
      stagePin.setAttribute("aria-pressed", item.pinned ? "true" : "false");
      stagePin.disabled = busy.has(item.question_id);
    }
    if (stageAnswered) stageAnswered.disabled = busy.has(item.question_id);
  }

  function repaint() {
    var rows = serverQueue();
    renderStage(rows);
    renderList(spotlight === null ? rows : []);
    if (empty) {
      empty.hidden = rows.length > 0 || spotlight !== null;
      empty.textContent = "No questions yet.";
    }
    if (heading) heading.textContent = spotlight !== null ? "Spotlight" : "Live queue";
    paintToolbar(rows);
    paintOverlay();
  }

  // ------------------------------------------------------------------
  // The toolbar: progress, undo, spotlight, QR code, theme, fullscreen —
  // the original order. Icons and labels repaint in place so focus and
  // pressed state survive a refresh.
  // ------------------------------------------------------------------
  var ICON_FOCUS = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M3 8V5.5A2.5 2.5 0 0 1 5.5 3H8"/><path d="M16 3h2.5A2.5 2.5 0 0 1 21 5.5V8"/><path d="M21 16v2.5a2.5 2.5 0 0 1-2.5 2.5H16"/><path d="M8 21H5.5A2.5 2.5 0 0 1 3 18.5V16"/><circle cx="12" cy="12" r="2.5"/></svg>';
  var ICON_SUN = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><circle cx="12" cy="12" r="4"/><path d="M12 2.5v2"/><path d="M12 19.5v2"/><path d="M2.5 12h2"/><path d="M19.5 12h2"/><path d="M5 5l1.4 1.4"/><path d="M17.6 17.6 19 19"/><path d="M5 19l1.4-1.4"/><path d="M17.6 6.4 19 5"/></svg>';
  var ICON_MOON = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5"/></svg>';
  var ICON_EXPAND = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M9 3H5.5A2.5 2.5 0 0 0 3 5.5V9"/><path d="M15 3h3.5A2.5 2.5 0 0 1 21 5.5V9"/><path d="M21 15v3.5a2.5 2.5 0 0 1-2.5 2.5H15"/><path d="M3 15v3.5A2.5 2.5 0 0 0 5.5 21H9"/></svg>';
  var ICON_SHRINK = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M9 3v3.5A2.5 2.5 0 0 1 6.5 9H3"/><path d="M15 3v3.5A2.5 2.5 0 0 0 17.5 9H21"/><path d="M21 15h-3.5a2.5 2.5 0 0 0-2.5 2.5V21"/><path d="M3 15h3.5a2.5 2.5 0 0 1 2.5 2.5V21"/></svg>';

  function paintToolbar(rows) {
    if (progress) {
      if (spotlight !== null) {
        var at = queueIndex(rows, spotlight);
        progress.textContent = (at + 1) + " of " + rows.length;
      } else if (rows.length === 0) {
        progress.textContent = "No questions yet";
      } else {
        progress.textContent = rows.length + (rows.length === 1 ? " question" : " questions");
      }
    }
    if (undoButton) undoButton.disabled = lastAnswered === null;
    if (spotButton) {
      var lit = spotlight !== null;
      spotButton.disabled = !lit && rows.length === 0;
      spotButton.setAttribute("aria-pressed", lit ? "true" : "false");
      spotButton.setAttribute("aria-label", lit ? "Back to all questions" : "Spotlight the top question");
      spotButton.setAttribute("title", lit ? "Back to all questions" : "Spotlight the top question");
      var spotPaint = lit ? "in" : "out";
      if (spotButton.dataset.qnaPaint !== spotPaint) {
        spotButton.dataset.qnaPaint = spotPaint;
        spotButton.innerHTML = ICON_FOCUS + "<span>" + (lit ? "All questions" : "Spotlight") + "</span>";
      }
    }
    if (themeButton) {
      var dark = document.body.classList.contains("dark-mode");
      var themePaint = dark ? "dark" : "light";
      if (themeButton.dataset.qnaPaint !== themePaint) {
        themeButton.dataset.qnaPaint = themePaint;
        themeButton.innerHTML = (dark ? ICON_SUN : ICON_MOON) +
          "<span>" + (dark ? "Light" : "Dark") + "</span>";
      }
      themeButton.setAttribute("aria-label", dark ? "Switch to the light theme" : "Switch to the dark theme");
      themeButton.setAttribute("title", dark ? "Switch to the light theme" : "Switch to the dark theme");
    }
    if (fullButton) {
      var active = document.fullscreenElement !== null && document.fullscreenElement !== undefined;
      var fullPaint = active ? "in" : "out";
      if (fullButton.dataset.qnaPaint !== fullPaint) {
        fullButton.dataset.qnaPaint = fullPaint;
        fullButton.innerHTML = (active ? ICON_SHRINK : ICON_EXPAND) +
          "<span>" + (active ? "Exit fullscreen" : "Fullscreen") + "</span>";
      }
      fullButton.setAttribute("aria-pressed", active ? "true" : "false");
      fullButton.setAttribute("aria-label", active ? "Exit fullscreen" : "Enter fullscreen");
      fullButton.setAttribute("title", active ? "Exit fullscreen" : "Enter fullscreen");
    }
  }

  // ------------------------------------------------------------------
  // The join overlay: pinned while the presenter wants it, automatic only
  // while the room has no questions at all, dismissed once closed.
  // ------------------------------------------------------------------
  function paintOverlay() {
    if (!overlay) return;
    var show = overlayPinned ||
      (loaded && !overlayDismissed && items.length === 0 && previews.size === 0);
    overlay.classList.toggle("show", show);
  }

  function closeOverlay() {
    overlayPinned = false;
    overlayDismissed = true;
    paintOverlay();
  }

  if (overlay) {
    overlay.addEventListener("click", closeOverlay);
  }
  if (overlayClose) {
    overlayClose.addEventListener("click", function (event) {
      event.stopPropagation();
      closeOverlay();
    });
  }
  if (qrButton) {
    qrButton.addEventListener("click", function () {
      overlayPinned = true;
      paintOverlay();
    });
  }

  // ------------------------------------------------------------------
  // Spotlight walking: the arrows move the focus through the queue; in
  // list mode Right/Down enters at the top.
  // ------------------------------------------------------------------
  function enterSpotlight() {
    var rows = serverQueue();
    if (!rows.length) return;
    spotlight = rows[0].question_id;
    repaint();
  }

  function exitSpotlight() {
    spotlight = null;
    repaint();
    if (heading) heading.focus();
  }

  function step(delta) {
    var rows = serverQueue();
    if (!rows.length) return;
    if (spotlight === null) {
      if (delta <= 0) return;
      enterSpotlight();
      return;
    }
    var at = queueIndex(rows, spotlight);
    if (at < 0) return;
    var target = Math.min(rows.length - 1, Math.max(0, at + delta));
    if (target === at) return;
    spotlight = rows[target].question_id;
    repaint();
  }

  document.addEventListener("keydown", function (event) {
    if (event.defaultPrevented) return;
    if (event.key === "Escape") {
      if (overlay && overlay.classList.contains("show")) closeOverlay();
      else if (spotlight !== null) exitSpotlight();
      return;
    }
    if (event.key === "ArrowRight" || event.key === "ArrowDown") {
      event.preventDefault();
      step(1);
    } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
      event.preventDefault();
      step(-1);
    }
  });

  if (prevButton) prevButton.addEventListener("click", function () { step(-1); });
  if (nextButton) nextButton.addEventListener("click", function () { step(1); });
  if (stagePin) {
    stagePin.addEventListener("click", function () {
      if (spotlight !== null) patchPin(spotlight);
    });
  }
  if (stageAnswered) {
    stageAnswered.addEventListener("click", function () {
      if (spotlight !== null) markAnswered(spotlight);
    });
  }
  if (undoButton) undoButton.addEventListener("click", undo);
  if (spotButton) {
    spotButton.addEventListener("click", function () {
      if (spotButton.disabled) return;
      if (spotlight !== null) exitSpotlight();
      else enterSpotlight();
    });
  }

  // ------------------------------------------------------------------
  // Theme: the projector boots light unless the presenter asked for dark
  // (?theme=dark) or chose it here before (qna_present_theme). The choice
  // never touches the site-wide dark-mode preference.
  // ------------------------------------------------------------------
  var THEME_KEY = "qna_present_theme";
  function applyTheme(dark, persist) {
    document.body.classList.toggle("dark", dark);
    document.body.classList.toggle("dark-mode", dark);
    document.body.setAttribute("data-dark-mode", dark ? "true" : "false");
    if (persist) {
      try {
        window.localStorage.setItem(THEME_KEY, dark ? "dark" : "light");
      } catch (_) {
        // Storage can be unavailable; the toggle still works for this page.
      }
    }
  }

  function bootTheme() {
    var requested = null;
    try {
      requested = new URLSearchParams(window.location.search).get("theme");
    } catch (_) {
      requested = null;
    }
    var stored = null;
    try {
      stored = window.localStorage.getItem(THEME_KEY);
    } catch (_) {
      stored = null;
    }
    applyTheme(requested === "dark" || (requested === null && stored === "dark"), false);
  }

  if (themeButton) {
    themeButton.addEventListener("click", function () {
      applyTheme(!document.body.classList.contains("dark-mode"), true);
      repaint();
    });
  }

  // ------------------------------------------------------------------
  // Accessible fullscreen toggle. When the button is missing, or the
  // browser exposes no fullscreen API, the presenter view simply stays
  // windowed instead of throwing.
  // ------------------------------------------------------------------
  var fullscreenSupported = !!(fullButton &&
    document.documentElement.requestFullscreen && document.fullscreenEnabled);

  if (fullscreenSupported) {
    var syncFullscreen = function (announce) {
      var active = document.fullscreenElement !== null;
      fullButton.setAttribute("aria-pressed", active ? "true" : "false");
      fullButton.setAttribute("aria-label", active ? "Exit fullscreen" : "Enter fullscreen");
      fullButton.setAttribute("title", active ? "Exit fullscreen" : "Enter fullscreen");
      paintToolbar(serverQueue());
      if (announce) {
        qna.announce(active
          ? "Presenter view is fullscreen."
          : "Presenter view left fullscreen.");
      }
    };
    fullButton.addEventListener("click", function () {
      if (document.fullscreenElement !== null) {
        document.exitFullscreen().catch(function (error) {
          qna.announce("Leaving fullscreen failed: " +
            (error && error.message ? error.message : "unknown error."));
          syncFullscreen(false);
        });
        return;
      }
      document.documentElement.requestFullscreen().catch(function (error) {
        qna.announce("Fullscreen is not available: " +
          (error && error.message ? error.message : "not allowed here."));
        syncFullscreen(false);
      });
    });
    document.addEventListener("fullscreenchange", function () {
      syncFullscreen(true);
    });
    document.addEventListener("fullscreenerror", function () {
      qna.announce("Fullscreen could not be changed on this screen.");
      syncFullscreen(false);
    });
    syncFullscreen(false);
  } else if (fullButton) {
    fullButton.disabled = true;
    fullButton.setAttribute("aria-disabled", "true");
    fullButton.setAttribute(
      "aria-label", "Fullscreen is not supported in this browser"
    );
  }

  // ------------------------------------------------------------------
  // Boot.
  // ------------------------------------------------------------------
  function shortUrl(value) {
    return String(value || "").replace(/^https?:\/\//, "");
  }

  // Paint a join URL with break opportunities after each "/" and "." so the
  // line folds at path boundaries instead of mid-word; overflow-wrap stays
  // as the last-resort clamp for one over-long segment.
  function paintJoinUrl(node, value) {
    if (!node) return;
    var text = shortUrl(value);
    node.textContent = "";
    var chunk = "";
    var flush = function () {
      if (chunk) {
        node.appendChild(document.createTextNode(chunk));
        chunk = "";
      }
    };
    for (var i = 0; i < text.length; i++) {
      var char = text[i];
      chunk += char;
      if (char === "/" || char === ".") {
        flush();
        node.appendChild(document.createElement("wbr"));
      }
    }
    flush();
  }

  var shareUrl = joinUrl
    ? shortUrl(joinUrl.textContent)
    : shortUrl(qna.config.share_url);
  paintJoinUrl(joinUrl, shareUrl);
  paintJoinUrl(overlayUrl, shareUrl);

  // The folded-row count tracks scrolling, not just repaints.
  if (list) {
    list.addEventListener("scroll", scheduleMoreNote);
  }

  bootTheme();
  paintToolbar(serverQueue());
  repaint();

  function currentSort() {
    return (qna.config.settings && qna.config.settings.default_sort) || "popular";
  }

  function applySnapshot(value) {
    items = value.items || [];
    if (value.state && banner) {
      banner.setAttribute("data-state", value.state);
    }
    loaded = true;
    repaint();
  }

  qna.startPolling(currentSort, applySnapshot, 1000, {
    presenter: true, preview: preview, clearPreview: clearPreview, acceptSnapshot: acceptSnapshot,
  });
}());
