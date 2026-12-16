(function () {
  "use strict";

  var configNode = document.getElementById("qna-config");
  var config = configNode ? JSON.parse(configNode.textContent || "{}") : {};
  var etag = "";

  function apiUrl(path) {
    var base = (config.api_base || "").replace(/\/+$/, "");
    return base + "/" + path.replace(/^\/+/, "");
  }

  function csrfToken() {
    var match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function api(path, options) {
    var request = options || {};
    request.headers = Object.assign({
      Accept: "application/json",
      "X-CSRFToken": csrfToken(),
    }, request.headers || {});
    if (request.body && typeof request.body !== "string") {
      request.headers["Content-Type"] = "application/json";
      request.body = JSON.stringify(request.body);
    }
    return fetch(apiUrl(path), request).then(function (response) {
      if (response.status === 304) {
        return { notModified: true, response: response };
      }
      return response.text().then(function (body) {
        // A non-JSON answer is never parsed into a row source. The API only
        // speaks JSON; anything else answering 200 (an edge login page, a
        // captive portal) means the session no longer reaches the room.
        var value = null;
        try {
          value = body ? JSON.parse(body) : {};
        } catch (_) {
          value = null;
        }
        if (!response.ok) {
          var error = new Error(
            (value && value.error && value.error.message) || "Q&A request failed"
          );
          error.payload = value;
          error.response = response;
          throw error;
        }
        if (value === null) {
          var answer = new Error("The Q&A was not answered by its API.");
          answer.payload = null;
          answer.response = response;
          throw answer;
        }
        return { value: value, response: response };
      });
    });
  }

  // UX-07: connection trouble reports on its own status line, never the
  // lifecycle banner — a failed poll must not make a room look opened or
  // closed, and recovery says so once.
  //
  // Two independent sources can break the connection: an HTTP read that
  // failed (network, abort, 5xx) and a websocket that dropped. Either one
  // alone is an outage; the line clears only when both are healthy. A
  // successful HTTP read (including a 304) proves the HTTP path recovered,
  // but it must not clear a real websocket outage — the socket tracks its
  // own state separately.
  var httpBroken = false;
  var socketBroken = false;
  var connectionBroken = false;

  function setConnection(message) {
    var node = document.getElementById("qna-connection");
    if (!node) return;
    node.hidden = !message;
    node.textContent = message || "";
  }

  function renderConnection() {
    var broken = httpBroken || socketBroken;
    if (broken) {
      connectionBroken = true;
      setConnection("The connection to the Q&A was lost. Retrying…");
    } else if (connectionBroken) {
      connectionBroken = false;
      setConnection("Connection restored.");
    } else {
      setConnection("");
    }
  }

  // The status line follows both transports: a live socket means live
  // updates; a down socket means nothing is arriving, so say so and keep
  // retrying. HTTP reads stay event-driven throughout.
  function markConnected() {
    socketBroken = false;
    renderConnection();
  }

  function markDisconnected() {
    socketBroken = true;
    renderConnection();
  }

  // A successful HTTP read (including a 304) proves the HTTP path is back.
  // It clears only the HTTP half of the outage; a real websocket outage
  // stays reported until the socket itself recovers.
  function markHttpHealthy() {
    if (!httpBroken) return;
    httpBroken = false;
    renderConnection();
  }

  function markHttpFailed() {
    httpBroken = true;
    renderConnection();
  }

  // Revocation is not an outage: nothing is retrying, so the line must not
  // promise recovery. The room itself is emptied through the ordinary render
  // callback with a terminal lifecycle snapshot.
  function markAccessLost() {
    httpBroken = false;
    socketBroken = false;
    connectionBroken = false;
    setConnection("You no longer have access to this Q&A.");
  }

  // An answer that proves the viewer lost the room: the API said the resource
  // is gone, forbidden or archived, or something that is not the API answered
  // in its place (a login or edge page). Everything else — network failure,
  // abort, 5xx, throttling — is an outage and stays on the retry ladder.
  function accessLost(error) {
    var response = error && error.response;
    if (!response) return false;
    if (response.ok) return true;
    return response.status === 401 || response.status === 403 ||
      response.status === 404 || response.status === 410;
  }

  // startPolling installs one handler; a bare qna.poll() caller (the room's
  // manual refresh) shares it. Only the access verdict is terminal.
  var onAccessLost = null;

  // Keep the latest requested sort and at most one follow-up read while
  // an HTTP response is in flight. A late snapshot must never undo a push.
  var polling = false;
  var pendingPoll = null;
  function poll(sort, callback, guard) {
    if (polling) {
      pendingPoll = function () { poll(sort, callback, guard); };
      return;
    }
    polling = true;
    var settings = config.settings || {};
    var path = "questions/?sort=" + encodeURIComponent(sort || settings.default_sort || "popular");
    // The public edge strips If-None-Match while forwarding cookies, so the
    // held ETag rides along as ?known_etag= too (the server prefers the
    // header when both arrive). Query strings reach the origin; the value is
    // a validator only and never changes the representation.
    var headers = etag ? { "If-None-Match": etag } : {};
    if (etag) {
      path += "&known_etag=" + encodeURIComponent(etag);
    }
    var controller = new AbortController();
    var timeout = window.setTimeout(function () { controller.abort(); }, 15000);
    api(path, { headers: headers, signal: controller.signal }).then(function (result) {
      // A newer change already queued a read. Never adopt the older ETag.
      if (guard && !guard(result)) return;
      // A 304 vouches for the session state as well as the question rows:
      // the ETag covers the session revision, so an unchanged list cannot
      // hide a lifecycle change. A successful read (including a 304) proves
      // the HTTP path is healthy, but says nothing about the push transport,
      // so the socket keeps its own outage state.
      markHttpHealthy();
      if (result.notModified) {
        return;
      }
      etag = result.response.headers.get("ETag") || result.value.etag || etag;
      callback(result.value);
    }).catch(function (error) {
      if (guard && !guard()) return;
      // Revocation (401/403/404/410, or a non-API page answering instead of
      // the API) ends the room instead of reading as a retriable outage;
      // anything else keeps the outage retry distinct.
      if (accessLost(error)) {
        if (onAccessLost) onAccessLost();
        return;
      }
      markHttpFailed();
    }).finally(function () {
      window.clearTimeout(timeout);
      polling = false;
      var next = pendingPoll;
      pendingPoll = null;
      if (next) next();
    });
  }

  var liveRegion = null;

  // Polite, screen-reader-only announcements for list changes a sighted
  // user sees directly (a question leaving the list).
  function announce(message) {
    if (!liveRegion) {
      liveRegion = document.createElement("p");
      liveRegion.id = "qna-live";
      liveRegion.className = "sr-only";
      liveRegion.setAttribute("role", "status");
      document.body.appendChild(liveRegion);
    }
    liveRegion.textContent = "";
    window.setTimeout(function () { liveRegion.textContent = message; }, 50);
  }

  // Keyed list renderer shared by the participant room and the host
  // moderation queue. Rows keep a stable identity (spec.key), so a poll or
  // an optimistic update touches existing nodes in place instead of
  // clearing the list, which used to drop the focused action on every
  // refresh (UX-06). spec.build(li, item) creates one row's static
  // structure once and returns an update(item) closure for in-place
  // refreshes; spec.removalMessage(item) returns the polite announcement
  // for a row leaving the list, or "" to stay silent.
  function createList(list, spec) {
    if (!list) return function () {};
    var rows = {};
    var section = list.closest("[aria-labelledby]");
    var heading = section
      ? document.getElementById(section.getAttribute("aria-labelledby"))
      : null;
    if (heading) heading.setAttribute("tabindex", "-1");

    function captureFocus() {
      var active = document.activeElement;
      if (!active || active === document.body || !list.contains(active)) return null;
      var row = active.closest("[data-qna-key]");
      if (!row || !list.contains(row)) return null;
      return { key: row.getAttribute("data-qna-key"), action: active.getAttribute("data-qna-action") || "" };
    }

    function controlFor(key, action) {
      var row = rows[key];
      if (!row) return null;
      if (action) {
        var control = row.li.querySelector('[data-qna-action="' + action + '"]');
        if (control) return control;
      }
      return row.li.querySelector("button");
    }

    return function render(items) {
      var focus = captureFocus();
      var desired = [];
      var keyed = {};
      items.forEach(function (item) {
        var key = String(spec.key(item));
        desired.push(key);
        keyed[key] = item;
      });

      // Rows whose question vanished (moderation, resolved pending card).
      // Capture the focused row's position before any removal so the
      // fallback can land on the question that takes its place.
      var removals = [];
      Object.keys(rows).forEach(function (key) {
        if (keyed[key] !== undefined) return;
        removals.push({
          key: key,
          index: Array.prototype.indexOf.call(list.children, rows[key].li),
        });
      });
      removals.sort(function (a, b) { return a.index - b.index; });
      var fallbackIndex = null;
      removals.forEach(function (removal, position) {
        if (focus && focus.key === removal.key) {
          fallbackIndex = Math.max(0, removal.index - position);
        }
        var message = spec.removalMessage ? spec.removalMessage(rows[removal.key].item) : "";
        rows[removal.key].li.remove();
        delete rows[removal.key];
        if (message) announce(message);
      });

      desired.forEach(function (key, index) {
        var item = keyed[key];
        var row = rows[key];
        if (!row) {
          var li = document.createElement("li");
          li.className = "qna-item";
          li.setAttribute("data-qna-key", key);
          row = { li: li, item: item, update: spec.build(li, item) };
          rows[key] = row;
        }
        row.update(item);
        var current = list.children[index];
        if (current !== row.li) list.insertBefore(row.li, current || null);
      });

      if (!focus) return;
      var restored = controlFor(focus.key, focus.action);
      if (restored && document.contains(restored)) {
        if (document.activeElement !== restored) restored.focus();
        return;
      }
      // Documented fallback: the action of the question that now occupies
      // the removed row's place, else the list heading — never page start.
      var target = null;
      if (fallbackIndex !== null && list.children.length > 0) {
        var candidate = list.children[Math.min(fallbackIndex, list.children.length - 1)];
        if (candidate) target = candidate.querySelector("button");
      }
      if (target) target.focus();
      else if (heading) heading.focus();
    };
  }

  function startPolling(sort, callback, visibleMs, options) {
    // visibleMs is retained for call-site compatibility only: room.js,
    // present.js and admin.js still pass legacy fallback intervals.
    // Question data now travels by socket push. HTTP reads are strictly
    // event-driven: initial authorized hydration, one read per change
    // (plus at most one trailing replica-replay reconciliation each),
    // one resync at each (re)subscription, one on visibility return.
    // No timer schedules a question fetch — healthy or disconnected.
    var retry, handshake, change, reconcile;
    var socket = null;
    var subscribed = false;
    var failures = 0;
    var suspended = false;
    var terminated = false;
    var generation = 0;
    // The lifecycle snapshot that ends the room after revocation: no rows,
    // no ask/vote affordances, banner state the CSS already styles as over.
    // Rendered through the caller's own callback so every consumer (room,
    // presenter, host queue) empties through its ordinary path.
    var ACCESS_LOST_SNAPSHOT = {
      items: [],
      counts: { visible: 0, answered: 0 },
      state: "archived",
      capabilities: { can_ask: false, can_vote: false },
    };
    function invalidatePreview() {
      if (options && options.clearPreview) {
        generation++;
        options.clearPreview();
      }
    }
    var path = config.ws_path;
    var supported = typeof window.WebSocket === "function" &&
      typeof path === "string" && /^\/ws\/qna\/[a-f0-9]{64}\/$/.test(path);

    // A revoked viewer reads the API once more than they should have — the
    // read that discovered the loss — and never again: the transport is
    // ended, pending and future previews die with the epoch bump, the stale
    // rows go, and the status line stops promising a retry. Terminal until
    // a reload, which is the one path that re-proves access.
    function terminateAccess() {
      if (terminated) return;
      terminated = true;
      suspended = true;
      window.clearTimeout(retry);
      window.clearTimeout(handshake);
      window.clearTimeout(change);
      window.clearTimeout(reconcile);
      subscribed = false;
      failures = 0;
      if (socket) {
        var current = socket;
        socket = null;
        current.onclose = null;
        current.close();
      }
      invalidatePreview();
      markAccessLost();
      callback(ACCESS_LOST_SNAPSHOT);
    }

    function run() {
      if (suspended) return;
      window.clearTimeout(change);
      change = null;
      var started = generation;
      poll(typeof sort === "function" ? sort() : sort, callback,
        options && options.acceptSnapshot ? function (result) {
          if (terminated) return false;
          if (started !== generation) return false;
          return options.acceptSnapshot(result);
        } : null);
    }

    function changed(message) {
      // Present has a single display to refresh. Start its read now;
      // poll() coalesces changes into one queued follow-up. Keep the
      // jitter for the room so viewers don't all fetch at once.
      // A preview-less change (moderation, opaque hint) must still reach
      // preview(): an undefined preview cancels any pending decryption.
      if (options && options.presenter) {
        generation++;
        run();
        if (options.preview) options.preview(message.preview);
      } else if (!change) change = window.setTimeout(run, 100 + Math.floor(Math.random() * 250));
      // The immediate read can race replica replay or a four-second room
      // cache. Recheck once after the burst, including after a stale 304.
      window.clearTimeout(reconcile);
      reconcile = window.setTimeout(function () {
        if (!document.hidden) run();
      }, 5000 + Math.floor(Math.random() * 2000));
    }

    function disconnected() {
      window.clearTimeout(reconcile);
      window.clearTimeout(handshake);
      if (subscribed) {
        subscribed = false;
        invalidatePreview();
        run();  // resync once at the drop
      }
      markDisconnected();
      // Never stop retrying: a stream presenter must not need a manual
      // refresh after a long outage. Exponential backoff, jittered and
      // capped at 30s. The old client gave up after five attempts and
      // left the page stale until a tab switch; that is the regression
      // this rewrite retires.
      retry = window.setTimeout(connect, Math.min(30000, 2000 * Math.pow(2, failures++)) +
        Math.floor(Math.random() * 1000));
    }

    function connect() {
      if (!supported || suspended || socket) return;
      var scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
      try {
        socket = new WebSocket(scheme + "//" + window.location.host + path);
        var current = socket;
        handshake = window.setTimeout(function () { current.close(); }, 10000);
        current.onclose = function () {
          if (socket !== current) return;
          socket = null;
          disconnected();
        };
        current.onmessage = function (event) {
          if (socket !== current) return;
          var message;
          try { message = JSON.parse(event.data); } catch (_) { return; }
          if (!message) return;
          if (message.type === "ready" && !subscribed) {
            window.clearTimeout(handshake);
            subscribed = true;
            failures = 0;
            markConnected();
            // Cover changes between the initial HTTP snapshot and subscription.
            run();
          } else if (message.type === "changed" && subscribed && !document.hidden) {
            changed(message);
          }
        };
      } catch (_) {
        disconnected();
        return;
      }
    }

    document.addEventListener("visibilitychange", function () {
      if (terminated) return;
      invalidatePreview();
      if (document.hidden) return;
      run();
      if (!socket && !suspended) {
        window.clearTimeout(retry);
        failures = 0;
        connect();
      }
    });
    window.addEventListener("pagehide", function () {
      suspended = true;
      invalidatePreview();
      window.clearTimeout(reconcile);
      window.clearTimeout(change);
      window.clearTimeout(retry);
      window.clearTimeout(handshake);
      if (socket) socket.close();
      socket = null;
      subscribed = false;
    });
    window.addEventListener("pageshow", function () {
      // Revocation stays ended across a bfcache restore: the page's one path
      // back into the room is a fresh render, not a resumed script.
      if (terminated) return;
      if (!suspended) return;
      suspended = false;
      failures = 0;
      run();
      connect();
    });
    onAccessLost = terminateAccess;
    run();
    connect();
  }

  window.EventQna = {
    config: config,
    api: api,
    poll: poll,
    startPolling: startPolling,
    createList: createList,
    announce: announce,
    setEtag: function (value) { etag = value || ""; },
  };
}());
