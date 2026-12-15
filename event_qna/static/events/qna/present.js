(function () {
  "use strict";
  var qna = window.EventQna;
  var list = document.getElementById("qna-list");
  var empty = document.getElementById("qna-empty");
  var heading = document.getElementById("qna-present-heading");
  var template = document.getElementById("qna-present-question");
  var back = document.getElementById("qna-present-back");
  var restore = document.getElementById("qna-present-restore");
  var banner = document.getElementById("qna-banner");
  var hidden = new Set();
  var removed = new Set();
  var pending = new Set();
  var failures = new Map();
  var items = [];
  var spotlight = null;
  var previews = new Map();
  var previewEpoch = 0;
  var revision = qna.config.revision || 0;
  var presenterKey;
  var previewTimeout;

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
        !/^[a-f0-9]{64}$/.test(key) || !window.crypto || !window.crypto.subtle) {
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
      if (epoch !== previewEpoch || document.hidden || banner.dataset.state !== "open") return;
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

  function removeQuestion(id) {
    if (pending.has(id) || !window.confirm("Remove this question from the Q&A for everyone?")) {
      return;
    }
    pending.add(id);
    failures.delete(id);
    repaint();
    qna.api("questions/" + encodeURIComponent(id) + "/", {
      method: "PATCH",
      body: { status: "deleted" },
    }).then(function () {
      removed.add(id);
      qna.announce("Question removed.");
    }).catch(function (error) {
      failures.set(id, error.message || "The question could not be removed.");
    }).finally(function () {
      pending.delete(id);
      repaint();
    });
  }

  function buildRow(row, first) {
    var id = first.question_id;
    row.classList.add("qna-present-item");
    row.appendChild(template.content.cloneNode(true));
    var text = row.querySelector(".qna-question-text");
    var meta = row.querySelector(".qna-meta");
    var note = row.querySelector(".qna-item-note");
    var focusButton = row.querySelector('[name="spotlight"]');
    var hideButton = row.querySelector('[name="hide"]');
    var removeButton = row.querySelector('[name="remove"]');
    row.querySelectorAll("button").forEach(function (button) {
      button.setAttribute("data-qna-action", button.name);
    });

    focusButton.addEventListener("click", function () {
      spotlight = id;
      repaint();
      back.querySelector("button").focus();
    });
    hideButton.addEventListener("click", function () {
      hidden.add(id);
      repaint();
      qna.announce("Question hidden on this screen.");
    });
    if (removeButton) {
      removeButton.addEventListener("click", function () { removeQuestion(id); });
    }

    return function (item) {
      row.classList.toggle("is-pinned", !!item.pinned);
      text.textContent = item.text;
      meta.textContent = (item.author_name || "Anonymous") + " · " +
        item.score + (item.score === 1 ? " vote" : " votes");
      note.textContent = failures.get(id) || "";
      focusButton.hidden = spotlight === id;
      if (removeButton) removeButton.disabled = pending.has(id);
    };
  }

  var renderList = qna.createList(list, {
    key: function (item) { return item.question_id; },
    build: buildRow,
  });

  function repaint() {
    var visible = items.concat(Array.from(previews.values())).filter(function (item) {
      return item.status !== "deleted" && !hidden.has(item.question_id) &&
        !removed.has(item.question_id);
    });
    if (spotlight !== null && !visible.some(function (item) {
      return item.question_id === spotlight;
    })) {
      spotlight = null;
    }
    var focusing = spotlight !== null;
    heading.textContent = focusing ? "Spotlight" : "Live queue";
    list.classList.toggle("is-spotlight", focusing);
    back.hidden = !focusing;
    restore.hidden = hidden.size === 0;
    empty.hidden = visible.length > 0;
    empty.textContent = hidden.size ? "No questions shown on this screen." : "No questions yet.";
    renderList(focusing ? visible.filter(function (item) {
      return item.question_id === spotlight;
    }) : visible);
  }

  back.querySelector("button").addEventListener("click", function () {
    spotlight = null;
    repaint();
    heading.focus();
  });
  restore.querySelector("button").addEventListener("click", function () {
    hidden.clear();
    repaint();
    heading.focus();
  });

  // Accessible fullscreen toggle. The button itself is rendered by the layout
  // as #qna-fullscreen; this script only wires it up. When the button is
  // missing, or the browser exposes no fullscreen API, the presenter view
  // simply stays windowed instead of throwing.
  var fullscreenButton = document.getElementById("qna-fullscreen");
  var fullscreenSupported = !!(fullscreenButton &&
    document.documentElement.requestFullscreen && document.fullscreenEnabled);

  if (fullscreenSupported) {
    var syncFullscreen = function (announce) {
      var active = document.fullscreenElement !== null;
      fullscreenButton.setAttribute("aria-pressed", active ? "true" : "false");
      fullscreenButton.setAttribute(
        "aria-label", active ? "Exit fullscreen" : "Enter fullscreen"
      );
      if (announce) {
        qna.announce(active
          ? "Presenter view is fullscreen."
          : "Presenter view left fullscreen.");
      }
    };
    fullscreenButton.addEventListener("click", function () {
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
  } else if (fullscreenButton) {
    fullscreenButton.disabled = true;
    fullscreenButton.setAttribute("aria-disabled", "true");
    fullscreenButton.setAttribute(
      "aria-label", "Fullscreen is not supported in this browser"
    );
  }

  qna.startPolling(function () {
    return (qna.config.settings && qna.config.settings.default_sort) || "popular";
  }, function (value) {
    items = value.items || [];
    if (value.state) {
      banner.textContent = value.state.charAt(0).toUpperCase() + value.state.slice(1);
      banner.setAttribute("data-state", value.state);
    }
    repaint();
  }, 1000, {
    presenter: true, preview: preview, clearPreview: clearPreview, acceptSnapshot: acceptSnapshot,
  });
}());
