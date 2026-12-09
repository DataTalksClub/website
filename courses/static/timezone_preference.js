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

  // A zone the server would not store is remembered for the browser session,
  // so the passive save runs at most once per session instead of on every
  // page view (intake 3503a4c2).
  var REJECTED_TIMEZONE_KEY = 'dtc_timezone_not_saved';

  function readRejectedTimezone() {
    try {
      return window.sessionStorage.getItem(REJECTED_TIMEZONE_KEY) || '';
    } catch (e) {
      return '';
    }
  }

  function rememberRejectedTimezone(timezoneName) {
    try {
      window.sessionStorage.setItem(REJECTED_TIMEZONE_KEY, timezoneName);
    } catch (e) {}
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

  function init() {
    var body = document.body;
    if (!body || body.dataset.authenticated !== 'true') {
      return;
    }

    var detected = detectBrowserTimezone();
    saveBrowserTimezoneCookie(detected);

    var url = body.dataset.timezoneUpdateUrl || '';
    if (!url || body.dataset.preferredTimezone) {
      return;
    }

    if (!detected || readRejectedTimezone() === detected) {
      return;
    }

    postTimezone(url, detected, true)
      .then(function(response) {
        if (!response.ok) {
          return null;
        }
        return response.json();
      })
      .then(function(data) {
        if (!data || data.status !== 'ok') {
          rememberRejectedTimezone(detected);
          return;
        }
        body.dataset.preferredTimezone = data.timezone || detected;
        updateSettingsControl(data.timezone || detected, data.label);
      })
      .catch(function() {
        rememberRejectedTimezone(detected);
      });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
