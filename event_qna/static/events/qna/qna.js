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
        var value = body ? JSON.parse(body) : {};
        if (!response.ok) {
          var error = new Error(value.error && value.error.message || "Q&A request failed");
          error.payload = value;
          error.response = response;
          throw error;
        }
        return { value: value, response: response };
      });
    });
  }

  // UX-07: connection trouble reports on its own status line, never the
  // lifecycle banner — a failed poll must not make a room look opened or
  // closed, and recovery says so once.
  var connectionBroken = false;
  var reschedule = null;

  function setConnection(message) {
    var node = document.getElementById("qna-connection");
    if (!node) return;
    node.hidden = !message;
    node.textContent = message || "";
  }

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
      // Any server answer — 200 or 304 — proves the transport healthy.
      if (connectionBroken) {
        connectionBroken = false;
        setConnection("Connection restored.");
        if (reschedule) reschedule();
      }
      // A 304 vouches for the session state as well as the question rows:
      // the ETag covers the session revision, so an unchanged list cannot
      // hide a lifecycle change.
      if (result.notModified) {
        return;
      }
      etag = result.response.headers.get("ETag") || result.value.etag || etag;
      callback(result.value);
    }).catch(function (error) {
      if (guard && !guard()) return;
      connectionBroken = true;
      if (reschedule) reschedule();
      setConnection(
        error && error.name === "TypeError"
          ? "The connection to the Q&A was lost. Retrying…"
          : (error && error.message) || "The connection to the Q&A was lost. Retrying…"
      );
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
    var timer, retry, handshake, change, reconcile;
    var socket = null;
    var subscribed = false;
    var failures = 0;
    var suspended = false;
    var generation = 0;
    function invalidatePreview() {
      if (options && options.clearPreview) {
        generation++;
        options.clearPreview();
      }
    }
    var path = config.ws_path;
    var supported = typeof window.WebSocket === "function" &&
      typeof path === "string" && /^\/ws\/qna\/[a-f0-9]{64}\/$/.test(path);

    // A public room snapshot lives four seconds. Give each room a
    // different minute slot, spreading its audience across three seconds
    // so the first refresh can refill Redis for other participants.
    var slot = supported && !config.host_links && !(options && options.presenter)
      ? (parseInt(path.split("/")[3].slice(0, 8), 16) + Math.floor(Math.random() * 3000)) % 60000
      : null;

    function healthyDelay() {
      if (slot === null) return 60000;
      var untilSlot = 60000 - ((Date.now() - slot) % 60000);
      // Approach a nearby slot in bounded steps rather than polling
      // again immediately or delaying access revalidation beyond a minute.
      return Math.max(40000, untilSlot);
    }

    function schedule() {
      window.clearTimeout(timer);
      if (suspended) return;
      // HTTP remains authoritative. Revalidate access and recover missed
      // notifications once a minute, even on an apparently healthy socket.
      var delay = subscribed && !connectionBroken ? healthyDelay() :
        (document.hidden ? 30000 : visibleMs + Math.floor(Math.random() * 2000));
      timer = window.setTimeout(run, delay);
    }

    function run() {
      if (suspended) return;
      window.clearTimeout(change);
      change = null;
      var started = generation;
      poll(typeof sort === "function" ? sort() : sort, callback,
        options && options.acceptSnapshot ? function (result) {
          if (started !== generation) return false;
          return options.acceptSnapshot(result);
        } : null);
      schedule();
    }

    function disconnected() {
      window.clearTimeout(reconcile);
      window.clearTimeout(handshake);
      if (subscribed) {
        subscribed = false;
        invalidatePreview();
        run();
      }
      if (suspended || failures >= 5) return;
      var delay = Math.min(30000, 2000 * Math.pow(2, failures++));
      retry = window.setTimeout(connect, delay + Math.floor(Math.random() * 1000));
    }

    function connect() {
      if (!supported || suspended || socket) return;
      var scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
      try {
        socket = new WebSocket(scheme + "//" + window.location.host + path);
      } catch (_) {
        disconnected();
        return;
      }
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
          // Cover changes between the initial HTTP snapshot and subscription.
          run();
        } else if (message.type === "changed" && subscribed && !document.hidden) {
          // Present has a single display to refresh. Start its read now;
          // poll() coalesces changes during that read into one follow-up.
          // Keep the jitter for the room so viewers don't all fetch at once.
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
      };
    }

    reschedule = schedule;
    document.addEventListener("visibilitychange", function () {
      invalidatePreview();
      run();
      if (!document.hidden && !socket && failures >= 5) {
        window.clearTimeout(retry);
        failures = 0;
        connect();
      }
    });
    window.addEventListener("pagehide", function () {
      suspended = true;
      invalidatePreview();
      window.clearTimeout(reconcile);
      window.clearTimeout(timer);
      window.clearTimeout(change);
      window.clearTimeout(retry);
      window.clearTimeout(handshake);
      if (socket) socket.close();
      socket = null;
      subscribed = false;
    });
    window.addEventListener("pageshow", function () {
      if (!suspended) return;
      suspended = false;
      failures = 0;
      run();
      connect();
    });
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
