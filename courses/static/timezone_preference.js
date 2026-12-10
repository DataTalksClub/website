(function() {
  function csrfToken() {
    var input = document.getElementById('csrf-token');
    return input ? input.value : '';
  }

  function detectBrowserTimezone() {
    try {
      if (typeof Intl === 'undefined' || typeof Intl.DateTimeFormat !== 'function') {
        return '';
      }
      var resolved = Intl.DateTimeFormat().resolvedOptions();
      return resolved && resolved.timeZone ? resolved.timeZone : '';
    } catch (e) {
      return '';
    }
  }

  function saveBrowserTimezoneCookie(timezoneName) {
    if (!timezoneName) {
      return;
    }
    document.cookie = 'browser_timezone=' + encodeURIComponent(timezoneName)
      + ';path=/;max-age=31536000;SameSite=Lax';
  }

  function postTimezone(url, timezoneName, passive) {
    return fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': csrfToken(),
      },
      body: JSON.stringify({
        timezone: timezoneName,
        passive: Boolean(passive),
      }),
    });
  }

  // The passive save claims its zone for the browser session *before* it
  // posts, so a zone is posted at most once per session whatever the answer
  // and however many pages start before the first response arrives (intake
  // 3503a4c2: a zone the server rejected was re-posted on every page view).
  // A stored zone reaches the page as data-preferred-timezone, so a later
  // page view has nothing to post anyway.  Without sessionStorage (blocked
  // storage) a session cookie carries the claim instead.
  var POSTED_TIMEZONE_KEY = 'dtc_timezone_posted';

  function readCookieClaim() {
    var prefix = POSTED_TIMEZONE_KEY + '=';
    var parts = (document.cookie || '').split(';');
    for (var i = 0; i < parts.length; i++) {
      var part = parts[i].replace(/^\s+/, '');
      if (part.indexOf(prefix) === 0) {
        try {
          return decodeURIComponent(part.slice(prefix.length));
        } catch (e) {
          return '';
        }
      }
    }
    return '';
  }

  function claimedTimezone() {
    try {
      var stored = window.sessionStorage.getItem(POSTED_TIMEZONE_KEY);
      if (stored) {
        return stored;
      }
    } catch (e) {}
    return readCookieClaim();
  }

  function claimTimezone(timezoneName) {
    try {
      window.sessionStorage.setItem(POSTED_TIMEZONE_KEY, timezoneName);
      if (window.sessionStorage.getItem(POSTED_TIMEZONE_KEY) === timezoneName) {
        return true;
      }
    } catch (e) {}
    // Session cookie: no max-age, so it ends with the browser session.
    document.cookie = POSTED_TIMEZONE_KEY + '=' + encodeURIComponent(timezoneName)
      + ';path=/;SameSite=Lax';
    return readCookieClaim() === timezoneName;
  }

  function updateSettingsControl(timezoneName, label) {
    var select = document.getElementById('id_preferred_timezone');
    if (select && timezoneName) {
      select.value = timezoneName;
    }

    var status = document.getElementById('timezone-preference-status');
    if (status && timezoneName) {
      status.textContent = 'Current timezone: ' + (label || timezoneName);
    }
  }

  // A visitor who presses a sign-in provider button carries the zone into
  // the sign-up, which stores it with the new account (intake 921b7eb3), so
  // the first signed-in page has no timezone to POST.  Only then: the
  // cookie is part of the CDN's public-page cache key, so writing it on
  // every anonymous page view would split each cached page by zone.
  // Capture phase, so a form a later handler submits itself still counts.
  function rememberTimezoneOnSignIn() {
    document.addEventListener('submit', function(event) {
      var target = event.target;
      var form = target && target.closest ? target.closest('form.provider-choice-form') : null;
      if (form) {
        saveBrowserTimezoneCookie(detectBrowserTimezone());
      }
    }, true);
  }

  function init() {
    var body = document.body;
    if (!body || body.dataset.authenticated !== 'true') {
      rememberTimezoneOnSignIn();
      return;
    }

    var detected = detectBrowserTimezone();
    saveBrowserTimezoneCookie(detected);

    var url = body.dataset.timezoneUpdateUrl || '';
    if (!url || body.dataset.preferredTimezone) {
      return;
    }

    if (!detected || claimedTimezone() === detected) {
      return;
    }
    if (!claimTimezone(detected)) {
      // Nowhere to remember the claim: posting would repeat on every page.
      return;
    }

    postTimezone(url, detected, true)
      .then(function(response) {
        return response.ok ? response.json() : null;
      })
      .then(function(data) {
        if (!data || data.status !== 'ok') {
          return;
        }
        body.dataset.preferredTimezone = data.timezone || detected;
        updateSettingsControl(data.timezone || detected, data.label);
      })
      .catch(function() {});
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
