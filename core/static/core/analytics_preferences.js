(function () {
  "use strict";

  var COOKIE_NAME = "dtc_analytics_consent";
  var COOKIE_VERSION = "v1";
  var COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 180;
  var ALLOWED_VALUE = COOKIE_VERSION + ".allow";
  var DENIED_VALUE = COOKIE_VERSION + ".deny";
  var OPTIONAL_COOKIE_PREFIXES = [
    "dtc_analytics_",
    "dtc_attribution_",
    "_ga",
    "_gid",
    "_gat",
    "_gcl_",
  ];

  // AI assistants whose referral we count as its own channel. Only the
  // assistant's bare origin is ever sent -- never a path, query or any other
  // referrer. Keep in sync with ai_referrers in
  // scripts/ops/bot_segmentation_rules.json (a test checks it).
  var AI_REFERRER_HOSTS = [
    "chatgpt.com",
    "chat.openai.com",
    "gemini.google.com",
    "bard.google.com",
    "perplexity.ai",
    "claude.ai",
    "copilot.microsoft.com",
    "copilot.cloud.microsoft",
  ];
  var AI_UTM_SOURCES = {
    "chatgpt.com": "chatgpt.com",
    chatgpt: "chatgpt.com",
    openai: "chatgpt.com",
    "gemini.google.com": "gemini.google.com",
    gemini: "gemini.google.com",
    "perplexity.ai": "perplexity.ai",
    perplexity: "perplexity.ai",
    "claude.ai": "claude.ai",
    claude: "claude.ai",
    "copilot.microsoft.com": "copilot.microsoft.com",
    "copilot.com": "copilot.microsoft.com",
    copilot: "copilot.microsoft.com",
  };

  function aiHost(hostname) {
    var host = String(hostname || "").toLowerCase();
    for (var index = 0; index < AI_REFERRER_HOSTS.length; index += 1) {
      var known = AI_REFERRER_HOSTS[index];
      if (host === known || host.endsWith("." + known)) {
        return known;
      }
    }
    return "";
  }

  // The AI assistant this page view arrived from, as "https://<host>/", or "".
  function aiReferrer() {
    var host = "";
    try {
      host = document.referrer ? aiHost(new URL(document.referrer).hostname) : "";
    } catch (_error) {
      host = "";
    }
    if (!host) {
      try {
        var source = new URLSearchParams(window.location.search).get("utm_source");
        host = AI_UTM_SOURCES[String(source || "").trim().toLowerCase()] || "";
      } catch (_error) {
        host = "";
      }
    }
    return host ? "https://" + host + "/" : "";
  }

  function readChoice() {
    var prefix = COOKIE_NAME + "=";
    var cookies = document.cookie ? document.cookie.split(";") : [];
    for (var index = 0; index < cookies.length; index += 1) {
      var cookie = cookies[index].trim();
      if (cookie.indexOf(prefix) !== 0) {
        continue;
      }
      var value = "";
      try {
        value = decodeURIComponent(cookie.slice(prefix.length));
      } catch (_error) {
        continue;
      }
      if (value === ALLOWED_VALUE || value === DENIED_VALUE) {
        return value;
      }
    }
    return "";
  }

  function secureAttribute() {
    return window.location.protocol === "https:" ? "; Secure" : "";
  }

  function writeChoice(value) {
    document.cookie =
      COOKIE_NAME +
      "=" +
      encodeURIComponent(value) +
      "; Path=/; Max-Age=" +
      COOKIE_MAX_AGE_SECONDS +
      "; SameSite=Lax" +
      secureAttribute();
  }

  function isOptionalCookie(name) {
    if (name === COOKIE_NAME) {
      return false;
    }
    return OPTIONAL_COOKIE_PREFIXES.some(function (prefix) {
      return name === prefix || name.indexOf(prefix) === 0;
    });
  }

  function expireOptionalCookies() {
    var cookies = document.cookie ? document.cookie.split(";") : [];
    cookies.forEach(function (cookie) {
      var name = cookie.split("=", 1)[0].trim();
      if (!isOptionalCookie(name)) {
        return;
      }
      var expiration = "=; Path=/; Max-Age=0; SameSite=Lax" + secureAttribute();
      document.cookie = name + expiration;
      var hostname = window.location.hostname.toLowerCase();
      if (hostname === "datatalks.club" || hostname.endsWith(".datatalks.club")) {
        document.cookie = name + expiration + "; Domain=datatalks.club";
      }
    });
  }

  function init() {
    var dialog = document.getElementById("analytics-preferences-dialog");
    if (!(dialog instanceof HTMLDialogElement)) {
      return;
    }

    var status = document.getElementById("analytics-preferences-status");
    var openers = Array.prototype.slice.call(
      document.querySelectorAll("[data-analytics-preferences-open]")
    );
    var closeButton = dialog.querySelector("[data-analytics-preferences-close]");
    var choiceButtons = Array.prototype.slice.call(
      dialog.querySelectorAll("[data-analytics-consent]")
    );
    var lastOpener = null;
    var restoreFocus = false;
    var tracker = null;
    var pageviewSent = false;

    function publicPath() {
      // The server owns the public-route allowlist. Bind to the validated
      // initial path so later history changes cannot introduce private routes.
      return Boolean(dialog.dataset.umamiPagePath) &&
        dialog.dataset.umamiPagePath === window.location.pathname;
    }

    function canMeasure() {
      return readChoice() === ALLOWED_VALUE && publicPath() &&
        ["datatalks.club", "www.datatalks.club"].indexOf(window.location.hostname) !== -1 &&
        Boolean(dialog.dataset.umamiScriptUrl);
    }

    var roadmapPaths = ["/wiki/data-engineer-roadmap", "/wiki/ai-engineering-roadmap"];
    var roadmapEvents = [
      "roadmap_node_marked",
      "roadmap_progress_started",
      "roadmap_progress_past_half",
      "roadmap_project_done",
      "roadmap_progress_complete",
      "roadmap_registration_click",
      "roadmap_buildcamp_click",
    ];

    var toolEvents = {
      "/tools/parquet-viewer": ["file_opened"],
    };

    function canMeasureRoadmap(name) {
      return canMeasure() && roadmapPaths.indexOf(window.location.pathname) !== -1 &&
        roadmapEvents.indexOf(name) !== -1;
    }

    function canMeasureToolEvent(name) {
      var allowed = toolEvents[window.location.pathname];
      return canMeasure() && Boolean(allowed) && allowed.indexOf(name) !== -1;
    }

    window.dtcTrackRoadmapEvent = function (name) {
      if (canMeasureRoadmap(name) && window.umami && typeof window.umami.track === "function") {
        window.umami.track(name);
        return true;
      }
      return false;
    };

    // The tool pages under /tools/: each lists the fixed event names it may
    // send.  A tool's script calls umami.track(name); a name that is not
    // listed for the page it is sent from never leaves the browser.
    var finderCriteria = [
      "open_source", "hosted", "library", "platform", "fully_free", "custom_metrics",
      "test_dataset", "api_access", "tool_calling", "ab_testing", "built_in_scoring",
    ];
    var toolEvents = {
      "/tools/agent-evaluation-tool-finder": finderCriteria.map(function (criterion) {
        return "agent_eval_finder_completed_" + criterion;
      }).concat(["agent_eval_finder_cta_llm_zoomcamp", "agent_eval_finder_cta_buildcamp"]),
      "/tools/parquet-viewer": ["file_opened"],
    };

    function canMeasureTool(name) {
      var events = toolEvents[window.location.pathname];
      return canMeasure() && Boolean(events) && events.indexOf(name) !== -1;
    }

    window.dtcTrackToolEvent = function (name) {
      if (canMeasureTool(name) && window.umami && typeof window.umami.track === "function") {
        window.umami.track(name);
        return true;
      }
      return false;
    };

    // Rebuild every payload, including sends after consent withdrawal.
    // Roadmap events carry one fixed name and the canonical path only.
    window.dtcUmamiBeforeSend = function (type, payload) {
      if (!canMeasure() || type !== "event") {
        return null;
      }
      var base = {
        website: dialog.dataset.umamiWebsiteId,
        hostname: window.location.hostname,
        url: window.location.pathname,
      };
      if (payload.name && canMeasureTool(payload.name)) {
        // A tool event, like a roadmap one: its fixed name and the path only.
        return Object.assign(base, { name: payload.name });
      }
      if (payload.name) {
        return canMeasureRoadmap(payload.name) ? Object.assign(base, { name: payload.name }) : null;
      }
      base.language = navigator.language;
      base.screen = window.screen.width + "x" + window.screen.height;
      var referrer = aiReferrer();
      if (referrer) {
        base.referrer = referrer;
      }
      return base;
    };

    function measurePage() {
      if (pageviewSent || !canMeasure()) {
        return;
      }
      if (!tracker) {
        tracker = document.createElement("script");
        tracker.src = dialog.dataset.umamiScriptUrl;
        tracker.defer = true;
        tracker.dataset.websiteId = dialog.dataset.umamiWebsiteId;
        tracker.dataset.autoTrack = "false";
        tracker.dataset.doNotTrack = "true";
        tracker.dataset.beforeSend = "dtcUmamiBeforeSend";
        tracker.referrerPolicy = "no-referrer";
        tracker.addEventListener("load", measurePage);
        document.head.appendChild(tracker);
      } else if (window.umami && typeof window.umami.track === "function") {
        pageviewSent = true;
        window.umami.track();
      }
    }

    function updateStatus() {
      if (!status) {
        return;
      }
      var choice = readChoice();
      status.textContent =
        choice === ALLOWED_VALUE
          ? "Current choice: analytics allowed."
          : choice === DENIED_VALUE
            ? "Current choice: analytics off."
            : "Current choice: not chosen.";
    }

    // The undecided banner is fixed to the viewport foot, so the page keeps
    // room for it underneath: the last footer control can always scroll clear
    // of the banner instead of sitting behind it.
    var bannerObserver = null;

    // The same height is the document's bottom scroll padding, so a control
    // that keyboard focus scrolls into view stops above the banner instead of
    // behind it.
    function reserveBannerSpace() {
      var root = document.documentElement;
      var isBanner = dialog.open && !dialog.matches(":modal");
      root.classList.toggle("has-consent-banner", isBanner);
      if (isBanner) {
        var height = Math.ceil(dialog.getBoundingClientRect().height);
        root.style.setProperty("--consent-banner-space", height + 24 + "px");
      } else {
        root.style.removeProperty("--consent-banner-space");
      }
    }

    function watchBanner() {
      reserveBannerSpace();
      if (!bannerObserver && typeof ResizeObserver === "function") {
        bannerObserver = new ResizeObserver(reserveBannerSpace);
        bannerObserver.observe(dialog);
      }
    }

    function closePreferences() {
      if (dialog.open) {
        dialog.close();
        reserveBannerSpace();
      }
    }

    function openPreferences(opener) {
      updateStatus();
      if (dialog.open) {
        restoreFocus = false;
        dialog.close();
      }
      lastOpener = opener;
      restoreFocus = true;
      dialog.showModal();
      reserveBannerSpace();
      var currentChoice = dialog.querySelector(
        readChoice() === ALLOWED_VALUE
          ? '[data-analytics-consent="allow"]'
          : '[data-analytics-consent="deny"]'
      );
      if (currentChoice instanceof HTMLElement) {
        currentChoice.focus();
      }
    }

    openers.forEach(function (opener) {
      opener.addEventListener("click", function () {
        openPreferences(opener);
      });
    });

    choiceButtons.forEach(function (button) {
      button.addEventListener("click", function () {
        var choice = button.getAttribute("data-analytics-consent");
        if (choice === "allow") {
          writeChoice(ALLOWED_VALUE);
        } else {
          writeChoice(DENIED_VALUE);
          expireOptionalCookies();
        }
        updateStatus();
        measurePage();
        closePreferences();
      });
    });

    if (closeButton) {
      closeButton.addEventListener("click", closePreferences);
    }

    dialog.addEventListener("close", function () {
      reserveBannerSpace();
      if (restoreFocus && lastOpener instanceof HTMLElement) {
        lastOpener.focus();
      }
      restoreFocus = false;
    });

    // Escape dismisses the undecided banner without choosing, the same as
    // "Close without changing", so it never has to stay over the page.
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && dialog.open && !dialog.matches(":modal")) {
        closePreferences();
      }
    });

    dialog.addEventListener("keydown", function (event) {
      if (event.key !== "Tab" || !dialog.matches(":modal")) {
        return;
      }
      var focusable = Array.prototype.filter.call(
        dialog.querySelectorAll(
          'a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])'
        ),
        function (element) {
          return element.getClientRects().length > 0;
        }
      );
      if (!focusable.length) {
        event.preventDefault();
        dialog.focus();
        return;
      }
      var first = focusable[0];
      var last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      } else if (!dialog.contains(document.activeElement)) {
        event.preventDefault();
        first.focus();
      }
    });

    updateStatus();
    measurePage();
    if (!readChoice()) {
      dialog.setAttribute("open", "");
      watchBanner();
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
