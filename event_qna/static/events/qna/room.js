(function () {
  "use strict";
  var qna = window.EventQna;
  var list = document.getElementById("qna-list");
  var empty = document.getElementById("qna-empty");
  var counts = document.getElementById("qna-counts");
  var form = document.getElementById("qna-question-form");
  var pending = [];
  var lastItems = [];
  var lastTotals = { visible: 0, answered: 0 };
  // Vote failures stay attached to their question until a later attempt
  // succeeds; a silent revert left keyboard users with no feedback (UX-06).
  var voteNotes = {};
  // UX-07: the room's mutation controls follow the server's lifecycle
  // answer, never an assumption. The embedded config renders the initial
  // state; every poll can move it. "closed" is the safe default when a
  // broken config hides the truth.
  var lifecycle = {
    canAsk: qna.config.can_ask === true,
    canVote: qna.config.can_vote === true,
  };

  function stateLabel(state) {
    return state.charAt(0).toUpperCase() + state.slice(1);
  }

  function formatTimestamp(iso) {
    if (!iso) return "";
    var date = new Date(iso);
    if (isNaN(date.getTime())) return "";
    try {
      return new Intl.DateTimeFormat(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      }).format(date);
    } catch (e) {
      return "";
    }
  }

  function formatVotes(score) {
    return score === 1 ? "1 vote" : score + " votes";
  }

  // One server payload moves banner, ask form, and vote availability
  // together; the next drawAll re-gates the per-row vote buttons.
  // "open" stays visually quiet while closed and archived keep the obvious
  // pill; the banner element itself keeps its id and text either way, so
  // the status reaches screen readers and the contract tests in both
  // states.
  function applyState(value) {
    if (!value || !value.state) return;
    var capabilities = value.capabilities || {};
    lifecycle.canAsk = capabilities.can_ask === true;
    lifecycle.canVote = capabilities.can_vote === true;
    var open = value.state === "open";
    var banner = document.getElementById("qna-banner");
    if (banner) {
      banner.textContent = stateLabel(value.state);
      banner.setAttribute("data-state", value.state);
      banner.hidden = open;
    }
    if (form) form.hidden = !lifecycle.canAsk;
    var closedNote = document.getElementById("qna-ask-closed");
    if (closedNote) closedNote.hidden = lifecycle.canAsk;
  }

  function voteMessage(failure) {
    return (failure && failure.message ? failure.message : "The vote failed") +
      " — your vote was not saved.";
  }

  function onVote(item, update) {
    var oldScore = item.score;
    var oldVoted = item.voted;
    item.voted = !oldVoted;
    item.score = Math.max(0, oldScore + (item.voted ? 1 : -1));
    update(item);
    qna.api("questions/" + encodeURIComponent(item.question_id) + "/vote/", {
      method: item.voted ? "POST" : "DELETE",
    }).then(function (result) {
      item.score = result.value.score;
      item.voted = result.value.voted;
      delete voteNotes[item.question_id];
      drawFromCache();
      refresh();
    }).catch(function (failure) {
      item.score = oldScore;
      item.voted = oldVoted;
      voteNotes[item.question_id] = voteMessage(failure);
      drawFromCache();
    });
  }

  function buildRow(li, item) {
    var key = String(item.question_id);
    var main = document.createElement("div");
    main.className = "qna-item-main";
    li.appendChild(main);

    var text = document.createElement("p");
    text.className = "qna-question-text";
    main.appendChild(text);

    var meta = document.createElement("p");
    meta.className = "qna-meta";
    var metaText = document.createElement("span");
    meta.appendChild(metaText);
    var pinnedBadge = document.createElement("span");
    pinnedBadge.className = "qna-badge";
    pinnedBadge.textContent = "Pinned";
    pinnedBadge.hidden = true;
    meta.appendChild(pinnedBadge);
    var answeredBadge = document.createElement("span");
    answeredBadge.className = "qna-badge qna-badge-answered";
    answeredBadge.textContent = "Answered";
    answeredBadge.hidden = true;
    meta.appendChild(answeredBadge);
    main.appendChild(meta);

    var note = document.createElement("p");
    note.className = "qna-item-note";
    note.setAttribute("role", "status");
    main.appendChild(note);

    var vote = null;
    var voteCount = null;
    var current = item;
    function update(item) {
      current = item;
      li.classList.toggle("is-pinned", !!item.pinned);
      li.classList.toggle("is-pending", !!item.pending);
      text.textContent = item.text;
      pinnedBadge.hidden = !item.pinned;
      answeredBadge.hidden = item.status !== "answered";

      var author = item.author_name || "Anonymous";
      if (item.pending) {
        metaText.textContent = author + " · Submitting…";
      } else {
        var parts = [author];
        var when = formatTimestamp(item.created_at);
        if (when) parts.push(when);
        if (!lifecycle.canVote) parts.push(formatVotes(item.score));
        metaText.textContent = parts.join(" · ");
      }

      if (item.question_id && !item.pending && lifecycle.canVote) {
        if (!vote) {
          vote = document.createElement("button");
          vote.type = "button";
          vote.className = "qna-vote";
          vote.setAttribute("data-qna-action", "vote");
          var arrow = document.createElement("span");
          arrow.className = "qna-vote-arrow";
          arrow.setAttribute("aria-hidden", "true");
          arrow.textContent = "▲";
          voteCount = document.createElement("span");
          voteCount.className = "qna-vote-count";
          vote.appendChild(arrow);
          vote.appendChild(voteCount);
          vote.addEventListener("click", function () { onVote(current, update); });
          li.appendChild(vote);
        }
        voteCount.textContent = String(item.score);
        vote.setAttribute("aria-label", (item.voted ? "Remove vote" : "Upvote") + " (" + item.score + ")");
        vote.setAttribute("aria-pressed", item.voted ? "true" : "false");
      } else if (vote) {
        // A closed session withdraws the vote affordance entirely instead
        // of leaving an enabled control the server would reject.
        vote.remove();
        vote = null;
        voteCount = null;
      }
      note.textContent = item.pending ? "" : voteNotes[key] || "";
    }
    update(item);
    return update;
  }

  var renderList = qna.createList(list, {
    key: function (item) { return item.question_id; },
    build: buildRow,
    removalMessage: function (item) {
      return item.pending ? "" : "A question was removed from the list.";
    },
  });

  function pruneNotes(items) {
    var live = {};
    items.forEach(function (item) { live[item.question_id] = true; });
    Object.keys(voteNotes).forEach(function (key) {
      if (!live[key]) delete voteNotes[key];
    });
  }

  function drawAll(items, totals) {
    if (!list) return;
    var everything = items.concat(pending);
    pruneNotes(everything);
    renderList(everything);
    if (empty) empty.hidden = everything.length !== 0;
    if (counts) counts.textContent = (totals.visible || 0) + " visible · " + (totals.answered || 0) + " answered";
  }

  function render(value) {
    applyState(value);
    lastItems = value.items || [];
    lastTotals = value.counts || {};
    drawAll(lastItems, lastTotals);
  }

  // A pending submission overlays the last successful server state. Redrawing
  // from an empty list would hide real questions while a request is in flight
  // or after it fails, because an unchanged 304 poll never rerenders.
  function drawFromCache() {
    drawAll(lastItems, lastTotals);
  }

  // The sort lives in the URL. A shared ?sort= link opens the room in that
  // order; the visible Popular / Recent switch carries the choice — real
  // links, so without scripts both options navigate and the URL keeps the
  // sort, and with scripts the click is intercepted and the room re-sorts
  // in place.
  var SORTS = { popular: true, recent: true };
  var sortSwitch = document.getElementById("qna-sort-switch");
  var sortOptions = sortSwitch
    ? Array.prototype.slice.call(sortSwitch.querySelectorAll("[data-sort]"))
    : [];

  function readSort() {
    var fromUrl = new URLSearchParams(window.location.search).get("sort");
    if (fromUrl && SORTS[fromUrl]) return fromUrl;
    var fromConfig = ((qna.config.settings || {}).default_sort) || "";
    return SORTS[fromConfig] ? fromConfig : "popular";
  }

  function drawSort() {
    sortOptions.forEach(function (option) {
      var active = option.getAttribute("data-sort") === currentSort;
      option.classList.toggle("is-active", active);
      if (active) option.setAttribute("aria-current", "true");
      else option.removeAttribute("aria-current");
    });
  }

  function setSort(next) {
    if (!SORTS[next] || next === currentSort) return;
    currentSort = next;
    drawSort();
    if (window.history && window.history.pushState) {
      var url = new URL(window.location.href);
      url.searchParams.set("sort", next);
      window.history.pushState({}, "", url);
    }
    refresh();
  }

  var currentSort = readSort();
  sortOptions.forEach(function (option) {
    option.addEventListener("click", function (event) {
      event.preventDefault();
      setSort(option.getAttribute("data-sort"));
    });
  });
  window.addEventListener("popstate", function () {
    var next = readSort();
    if (next === currentSort) return;
    currentSort = next;
    drawSort();
    refresh();
  });

  function refresh() {
    qna.poll(currentSort, render);
  }
  drawSort();
  qna.startPolling(function () { return currentSort; }, render, 8000);
  if (form) form.addEventListener("submit", function (event) {
    event.preventDefault();
    if (form.hidden || !lifecycle.canAsk) return;
    var submit = form.querySelector('button[type="submit"]');
    if (submit && submit.disabled) return;
    var text = form.elements.text.value.trim();
    var name = form.elements.author_name ? form.elements.author_name.value.trim() : "";
    var error = document.getElementById("qna-form-error");
    if (error) error.textContent = "";
    var optimistic = { question_id: "pending-" + Date.now(), text: text, author_name: name, score: 1, pending: true };
    pending.push(optimistic);
    drawFromCache();
    if (submit) submit.disabled = true;
    function release() {
      if (submit) submit.disabled = false;
    }
    qna.api("questions/", { method: "POST", body: { text: text, author_name: name } })
      .then(function () {
        pending = pending.filter(function (item) { return item !== optimistic; });
        form.reset();
        release();
        refresh();
      })
      .catch(function (failure) {
        pending = pending.filter(function (item) { return item !== optimistic; });
        if (error) error.textContent = failure.message;
        drawFromCache();
        release();
      });
  });
}());
