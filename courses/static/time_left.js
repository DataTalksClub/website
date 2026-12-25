(function() {
  var LEGACY_TIMEZONE_ALIASES = {
    'Africa/Asmera': 'Africa/Asmara',
    'Africa/Timbuktu': 'Africa/Bamako',
    'America/Buenos_Aires': 'America/Argentina/Buenos_Aires',
    'America/Catamarca': 'America/Argentina/Catamarca',
    'America/Cordoba': 'America/Argentina/Cordoba',
    'America/Fort_Wayne': 'America/Indiana/Indianapolis',
    'America/Godthab': 'America/Nuuk',
    'America/Indianapolis': 'America/Indiana/Indianapolis',
    'America/Jujuy': 'America/Argentina/Jujuy',
    'America/Knox_IN': 'America/Indiana/Knox',
    'America/Louisville': 'America/Kentucky/Louisville',
    'America/Mendoza': 'America/Argentina/Mendoza',
    'America/Montreal': 'America/Toronto',
    'America/Nipigon': 'America/Toronto',
    'America/Pangnirtung': 'America/Iqaluit',
    'America/Rainy_River': 'America/Winnipeg',
    'America/Santa_Isabel': 'America/Tijuana',
    'America/Thunder_Bay': 'America/Toronto',
    'America/Yellowknife': 'America/Edmonton',
    'Asia/Calcutta': 'Asia/Kolkata',
    'Asia/Choibalsan': 'Asia/Ulaanbaatar',
    'Asia/Chongqing': 'Asia/Shanghai',
    'Asia/Chungking': 'Asia/Shanghai',
    'Asia/Dacca': 'Asia/Dhaka',
    'Asia/Harbin': 'Asia/Shanghai',
    'Asia/Istanbul': 'Europe/Istanbul',
    'Asia/Kashgar': 'Asia/Urumqi',
    'Asia/Katmandu': 'Asia/Kathmandu',
    'Asia/Macao': 'Asia/Macau',
    'Asia/Rangoon': 'Asia/Yangon',
    'Asia/Saigon': 'Asia/Ho_Chi_Minh',
    'Asia/Tel_Aviv': 'Asia/Jerusalem',
    'Asia/Thimbu': 'Asia/Thimphu',
    'Asia/Ujung_Pandang': 'Asia/Makassar',
    'Asia/Ulan_Bator': 'Asia/Ulaanbaatar',
    'Atlantic/Faeroe': 'Atlantic/Faroe',
    'Atlantic/Jan_Mayen': 'Europe/Berlin',
    'Australia/ACT': 'Australia/Sydney',
    'Australia/Canberra': 'Australia/Sydney',
    'Australia/Currie': 'Australia/Hobart',
    'Europe/Belfast': 'Europe/London',
    'Europe/Kiev': 'Europe/Kyiv',
    'Europe/Tiraspol': 'Europe/Chisinau',
    'Europe/Uzhgorod': 'Europe/Kyiv',
    'Europe/Zaporozhye': 'Europe/Kyiv',
    'Pacific/Enderbury': 'Pacific/Kanton',
    'Pacific/Johnston': 'Pacific/Honolulu',
    'Pacific/Ponape': 'Pacific/Pohnpei',
    'Pacific/Samoa': 'Pacific/Pago_Pago',
    'Pacific/Truk': 'Pacific/Chuuk',
    'Pacific/Yap': 'Pacific/Chuuk',
    'US/Alaska': 'America/Anchorage',
    'US/Arizona': 'America/Phoenix',
    'US/Central': 'America/Chicago',
    'US/Eastern': 'America/New_York',
    'US/Hawaii': 'Pacific/Honolulu',
    'US/Mountain': 'America/Denver',
    'US/Pacific': 'America/Los_Angeles'
  };

  var MONTHS_SHORT = [
    'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'
  ];
  var MONTHS_LONG = [
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December'
  ];

  function isValidTimezone(name) {
    if (!name || typeof Intl === 'undefined' || typeof Intl.DateTimeFormat !== 'function') {
      return false;
    }
    try {
      Intl.DateTimeFormat('en-US', { timeZone: name });
      return true;
    } catch (e) {
      return false;
    }
  }

  function canonicalTimezone(name) {
    if (!name || typeof name !== 'string') {
      return '';
    }
    var trimmed = name.trim();
    if (!trimmed) {
      return '';
    }
    var alias = LEGACY_TIMEZONE_ALIASES[trimmed];
    if (alias && isValidTimezone(alias)) {
      return alias;
    }
    if (isValidTimezone(trimmed)) {
      return trimmed;
    }
    return '';
  }

  function readBrowserTimezoneCookie() {
    var prefix = 'browser_timezone=';
    var parts = (document.cookie || '').split(';');
    for (var i = 0; i < parts.length; i++) {
      var part = parts[i].replace(/^\s+/, '');
      if (part.indexOf(prefix) === 0) {
        try {
          return canonicalTimezone(decodeURIComponent(part.slice(prefix.length)));
        } catch (e) {
          return '';
        }
      }
    }
    return '';
  }

  function detectBrowserTimezone() {
    try {
      if (typeof Intl === 'undefined' || typeof Intl.DateTimeFormat !== 'function') {
        return '';
      }
      var resolved = Intl.DateTimeFormat().resolvedOptions();
      return resolved && resolved.timeZone ? canonicalTimezone(resolved.timeZone) : '';
    } catch (e) {
      return '';
    }
  }

  function resolveViewerTimezone() {
    var body = document.body;
    var preferred = body && body.dataset ? canonicalTimezone(body.dataset.preferredTimezone || '') : '';
    if (preferred) {
      return preferred;
    }
    if (body && body.dataset && body.dataset.authenticated === 'true') {
      var cookieTz = readBrowserTimezoneCookie();
      if (cookieTz) {
        return cookieTz;
      }
    }
    var detected = detectBrowserTimezone();
    if (detected) {
      return detected;
    }
    return 'UTC';
  }

  function zonedParts(date, timezoneName) {
    var formatter = new Intl.DateTimeFormat('en-US', {
      timeZone: timezoneName,
      year: 'numeric',
      month: 'numeric',
      day: 'numeric',
      weekday: 'short',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hourCycle: 'h23'
    });
    var raw = formatter.formatToParts(date);
    var map = {};
    for (var i = 0; i < raw.length; i++) {
      map[raw[i].type] = raw[i].value;
    }
    return {
      year: Number(map.year),
      month: Number(map.month),
      day: Number(map.day),
      weekday: map.weekday,
      hour: map.hour === '24' ? '00' : map.hour,
      minute: map.minute,
      second: map.second
    };
  }

  function formatOffsetLabel(date, parts) {
    var localAsUtcMs = Date.UTC(
      parts.year,
      parts.month - 1,
      parts.day,
      Number(parts.hour),
      Number(parts.minute),
      Number(parts.second)
    );
    var instantSecMs = Math.floor(date.getTime() / 1000) * 1000;
    var offsetMinutes = Math.round((localAsUtcMs - instantSecMs) / 60000);
    var sign = offsetMinutes >= 0 ? '+' : '-';
    var absMinutes = Math.abs(offsetMinutes);
    var hours = String(Math.floor(absMinutes / 60)).padStart(2, '0');
    var mins = String(absMinutes % 60).padStart(2, '0');
    return 'GMT' + sign + hours + ':' + mins;
  }

  function formatDeadlineInZone(date, timezoneName, mode) {
    var parts = zonedParts(date, timezoneName);
    var monthShort = MONTHS_SHORT[parts.month - 1] || '';
    var monthLong = MONTHS_LONG[parts.month - 1] || '';
    var text;
    if (mode === 'datetime') {
      text = parts.day + ' ' + monthLong + ' ' + parts.year + ' (' + parts.weekday + '), ' + parts.hour + ':' + parts.minute;
    } else if (mode === 'short') {
      text = monthShort + ' ' + parts.day;
    } else {
      text = parts.weekday + ' ' + parts.day + ' ' + monthShort + ' ' + parts.year + ', ' + parts.hour + ':' + parts.minute;
    }
    var offset = formatOffsetLabel(date, parts);
    return {
      text: text + ' ' + offset,
      timezoneLabel: offset + ' ' + timezoneName
    };
  }

  function syncStepPastState(el, deadline) {
    if (!el || !el.closest || Number.isNaN(deadline.getTime())) {
      return;
    }
    var isPast = deadline.getTime() <= Date.now();
    var stepsWhen = el.closest('.steps-when');
    if (stepsWhen) {
      // A project row holds two dates: each is muted on its own, and the whole
      // block only once both have passed.
      var stamps = stepsWhen.querySelectorAll('[data-local-deadline]');
      var allPast = isPast;
      if (stamps.length > 1) {
        var ownDate = el.closest('.steps-when-date');
        if (ownDate) {
          ownDate.classList.toggle('is-past', isPast);
        }
        allPast = Array.prototype.every.call(stamps, function(stamp) {
          return new Date(stamp.getAttribute('datetime')).getTime() <= Date.now();
        });
      }
      stepsWhen.classList.toggle('is-past', allPast);
    }
    var stepsItem = el.closest('.steps-item');
    if (stepsItem && isPast && !stepsItem.classList.contains('steps-project')) {
      stepsItem.classList.add('is-past');
    }
  }

  function stepItemHasPassed(item) {
    var timeEl = item.querySelector('[data-local-deadline]');
    var iso = timeEl ? (timeEl.getAttribute('datetime') || '') : '';
    if (!iso || iso.indexOf('T') === -1) {
      return false;
    }
    var deadline = new Date(iso);
    return !Number.isNaN(deadline.getTime()) && deadline.getTime() <= Date.now();
  }

  function syncScheduleNextPill() {
    var lists = document.querySelectorAll('.steps-schedule');
    lists.forEach(function(list) {
      var currentNext = list.querySelector('.steps-item.is-next');
      if (!currentNext || currentNext.classList.contains('steps-project')) {
        return;
      }
      if (!stepItemHasPassed(currentNext)) {
        return;
      }
      currentNext.classList.remove('is-next');
      currentNext.classList.add('is-past');
      var badge = currentNext.querySelector('.steps-next');
      var sibling = currentNext.nextElementSibling;
      var replacement = null;
      while (sibling) {
        if (
          sibling.classList.contains('steps-item') &&
          !sibling.classList.contains('is-past') &&
          !stepItemHasPassed(sibling)
        ) {
          var when = sibling.querySelector('.steps-when');
          var sr = when ? when.querySelector('.sr-only') : null;
          var isRange = sr && sr.textContent && sr.textContent.indexOf('Dates:') === 0;
          if (when && !isRange) {
            replacement = sibling;
            break;
          }
        }
        sibling = sibling.nextElementSibling;
      }
      if (replacement) {
        replacement.classList.add('is-next');
        if (badge) {
          var anchor = replacement.querySelector('.steps-status, .steps-when');
          replacement.insertBefore(badge, anchor || null);
        }
      } else if (badge && badge.parentNode) {
        badge.parentNode.removeChild(badge);
      }
    });
  }

  function renderLocalDeadline(el, timezoneName) {
    var iso = el.getAttribute('datetime') || el.getAttribute('data-deadline') || '';
    if (!iso || iso.indexOf('T') === -1) {
      return;
    }
    var deadline = new Date(iso);
    if (Number.isNaN(deadline.getTime())) {
      return;
    }
    var mode = el.getAttribute('data-local-deadline') || 'schedule';
    var formatted = formatDeadlineInZone(deadline, timezoneName, mode);
    el.textContent = formatted.text;
    el.setAttribute('title', formatted.timezoneLabel);
    el.setAttribute('data-resolved-timezone', timezoneName);
    syncStepPastState(el, deadline);
  }

  function formatTimeLeft(deadline) {
    var now = new Date();
    var diff = deadline - now;

    if (Number.isNaN(deadline.getTime())) {
      return '';
    }

    if (diff <= 0) {
      return 'Deadline passed';
    }

    var totalMinutes = Math.ceil(diff / (1000 * 60));
    var totalHours = Math.floor(totalMinutes / 60);
    var days = Math.floor(totalHours / 24);
    var hours = totalHours % 24;
    var minutes = totalMinutes % 60;

    if (days > 0) {
      var dayText = days + (days === 1 ? ' day' : ' days');
      var hourText = hours > 0 ? ' ' + hours + (hours === 1 ? ' hour' : ' hours') : '';
      return dayText + hourText + ' left';
    }

    if (totalHours > 0) {
      return totalHours + (totalHours === 1 ? ' hour' : ' hours') + (minutes > 0 ? ' ' + minutes + ' min' : '') + ' left';
    }

    return totalMinutes + (totalMinutes === 1 ? ' minute' : ' minutes') + ' left';
  }

  function renderTimeLeft(el) {
    var deadline = new Date(el.getAttribute('data-deadline'));
    var text = formatTimeLeft(deadline);

    if (!text) {
      el.textContent = '';
      return;
    }

    el.textContent = text;
    syncStepPastState(el, deadline);

    var diff = deadline - new Date();
    var days = Math.floor(diff / (1000 * 60 * 60 * 24));

    el.classList.remove('time-left--normal', 'time-left--warning', 'time-left--overdue', 'app-muted');

    if (diff <= 0 && el.getAttribute('data-past-tone') === 'muted') {
      el.classList.add('time-left--normal', 'app-muted');
      return;
    }

    if (diff <= 0 || days < 1) {
      el.classList.add('time-left--overdue');
    } else if (days < 3) {
      el.classList.add('time-left--warning');
    } else {
      el.classList.add('time-left--normal');
    }
  }

  function init() {
    var timezoneName = resolveViewerTimezone();
    // The shared project form (community-base package) has no viewer timezone
    // and prints its "Last saved at" time in UTC.  Its <time> carries the
    // instant, so it is repainted here like a deadline, in the viewer's zone.
    document.querySelectorAll('[data-project-status] time[datetime]').forEach(function(el) {
      if (!el.hasAttribute('data-local-deadline')) {
        el.setAttribute('data-local-deadline', 'schedule');
      }
    });
    var localDeadlines = document.querySelectorAll('[data-local-deadline]');
    localDeadlines.forEach(function(el) {
      renderLocalDeadline(el, timezoneName);
    });

    var countdowns = document.querySelectorAll('.time-left');
    countdowns.forEach(function(el) {
      renderTimeLeft(el);
    });
    syncScheduleNextPill();

    if (countdowns.length || localDeadlines.length) {
      window.setInterval(function() {
        countdowns.forEach(function(el) {
          renderTimeLeft(el);
        });
        localDeadlines.forEach(function(el) {
          var iso = el.getAttribute('datetime') || el.getAttribute('data-deadline') || '';
          if (iso && iso.indexOf('T') !== -1) {
            syncStepPastState(el, new Date(iso));
          }
        });
        syncScheduleNextPill();
      }, 60000);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
