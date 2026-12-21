/* The course registration section's scripts: the GenMedia Ukraine-region
   toggle, the email typo hint, the submit button's validity state and the
   lazily loaded social sign-in buttons.  Loaded with `defer` after
   country_combobox.js by courses/_registration_scripts.html on every page
   that hosts the section; it used to be inlined into each course page
   (intake 1c968197).  Deferred scripts run in document order once the
   document is parsed, so every hook below is already in the DOM. */

/* The GenMedia Ukraine-region question: only that campaign's form has the
   region field (courses.views.registration_form), so on every other page
   the hooks are absent and this returns at once. */
(function () {
  const country = document.querySelector("[data-country-combobox-input]");
  const region = document.querySelector("[data-ukraine-region-input]");
  const regionField = region && region.closest("[data-registration-field]");
  if (!country || !region || !regionField) return;
  function updateUkraineRegion() {
    const isUkraine = country.value.trim().toLowerCase() === "ukraine";
    regionField.hidden = !isUkraine;
    region.required = isUkraine;
    region.setAttribute("aria-required", isUkraine ? "true" : "false");
    if (!isUkraine) region.value = "";
  }
  country.addEventListener("input", updateUkraineRegion);
  country.addEventListener("change", updateUkraineRegion);
  updateUkraineRegion();
})();

/* Keep the optional free text with its radio choice. With JavaScript off,
   the server still accepts it only when Other is selected. */
document.querySelectorAll("[data-registration-attribution]").forEach((group) => {
  const other = group.querySelector('input[value="other"]');
  const input = group.querySelector('input[name="heard_from_other"]');
  const field = input.closest("[data-registration-field]");

  function updateOther() {
    field.hidden = !other.checked;
    input.disabled = !other.checked;
  }

  group.addEventListener("change", updateOther);
  updateOther();
});

/* Client-side "did you mean ...?" hint for common email domain typos
   (mirror of CMP). Non-blocking: the server still validates. */
(function () {
  const TYPO_MAP = {
    "hmail.com": "gmail.com",
    "gamil.com": "gmail.com",
    "gmali.com": "gmail.com",
    "gmial.com": "gmail.com",
    "gmai.com": "gmail.com",
    "gmal.com": "gmail.com",
    "gmail.co": "gmail.com",
    "gmail.con": "gmail.com",
    "gmail.cm": "gmail.com",
    "gnail.com": "gmail.com",
    "yahooo.com": "yahoo.com",
    "yaho.com": "yahoo.com",
    "yahoo.con": "yahoo.com",
    "yahoo.co": "yahoo.com",
    "hotmial.com": "hotmail.com",
    "hotmai.com": "hotmail.com",
    "hotmail.con": "hotmail.com",
    "hotamil.com": "hotmail.com",
    "outlok.com": "outlook.com",
    "outllok.com": "outlook.com",
    "outlook.co": "outlook.com",
    "outlook.con": "outlook.com",
    "iclod.com": "icloud.com",
    "icloud.con": "icloud.com",
    "protonmai.com": "protonmail.com"
  };
  function suggestionFor(value) {
    const at = value.lastIndexOf("@");
    if (at < 1) return null;
    const local = value.slice(0, at);
    const domain = value.slice(at + 1).toLowerCase();
    if (!local || !domain || domain.indexOf("@") !== -1) return null;
    const mapped = TYPO_MAP[domain];
    if (mapped) return local + "@" + mapped;
    return null;
  }
  function watchEmailInput(input, hint) {
    if (!input || !hint) return;
    const update = () => {
      const suggestion = suggestionFor(input.value.trim());
      if (suggestion) {
        hint.textContent = "Did you mean " + suggestion + "?";
        hint.hidden = false;
      } else {
        hint.textContent = "";
        hint.hidden = true;
      }
    };
    input.addEventListener("input", update);
    update();
  }
  document.querySelectorAll('[data-registration-form]').forEach((form) => {
    watchEmailInput(
      form.querySelector('input[type="email"]'),
      form.querySelector("[data-email-typo-hint]")
    );
  });
  document.querySelectorAll('[data-fix-email-form]').forEach((form) => {
    watchEmailInput(
      form.querySelector("[data-fix-email-input]"),
      form.querySelector("[data-fix-email-hint]")
    );
  });
})();

/* The Register button is never disabled (CMP 6c71cce): a dead button
   with no feedback is worse than a message.  On submit, an invalid form
   is stopped and every invalid field gets an inline message; the server
   validates either way and answers with the accessible error summary. */
document.querySelectorAll("[data-registration-form]").forEach(function (form) {
  form.setAttribute("novalidate", "");
  function messageFor(control) {
    if (control.validity.valueMissing) {
      return control.type === "checkbox" ? "Please tick this box to continue." : "This field is required.";
    }
    if (control.validity.typeMismatch && control.type === "email") {
      return "Enter a valid email address.";
    }
    return control.validationMessage || "Please check this value.";
  }
  /* Where the message goes: under the field, exactly where the server
     puts its error.  A checkbox's message goes after its whole
     .checkbox-row (a 1.5rem + text grid), never inside it, or it lands
     in the 24px box column as a column of letters. */
  function anchorFor(control) {
    var row = control.closest(".checkbox-row");
    if (row) return row.parentElement;
    return control.closest("[data-registration-field]") || control.parentElement;
  }
  function errorIdFor(control) {
    return (control.id || control.name) + "-client-error";
  }
  function clearError(control) {
    var anchor = anchorFor(control);
    var errorId = errorIdFor(control);
    anchor.querySelectorAll("[data-client-error]").forEach(function (stale) {
      if (stale.id === errorId) stale.remove();
    });
    var describedBy = (control.getAttribute("aria-describedby") || "").split(" ").filter(function (id) {
      return id && id !== errorId;
    });
    if (describedBy.length) control.setAttribute("aria-describedby", describedBy.join(" "));
    else control.removeAttribute("aria-describedby");
    if (control.getAttribute("data-client-invalid")) {
      control.removeAttribute("aria-invalid");
      control.removeAttribute("data-client-invalid");
    }
  }
  function showError(control) {
    clearError(control);
    var message = document.createElement("p");
    message.className = "a11y-error";
    message.id = errorIdFor(control);
    message.setAttribute("data-client-error", "");
    var prefix = document.createElement("span");
    prefix.className = "sr-only";
    prefix.textContent = "Error: ";
    message.appendChild(prefix);
    message.appendChild(document.createTextNode(messageFor(control)));
    anchorFor(control).appendChild(message);
    var describedBy = control.getAttribute("aria-describedby");
    control.setAttribute("aria-describedby", describedBy ? describedBy + " " + message.id : message.id);
    control.setAttribute("aria-invalid", "true");
    control.setAttribute("data-client-invalid", "true");
  }
  form.addEventListener("submit", function (event) {
    var controls = Array.prototype.slice.call(form.querySelectorAll("input, select, textarea"));
    controls.forEach(clearError);
    var invalid = controls.filter(function (control) {
      return !control.disabled && control.type !== "hidden" && !control.checkValidity();
    });
    if (!invalid.length) return;
    /* Stopped here: the shared busy label (core/accessibility.js)
       sees defaultPrevented and leaves the button as it is. */
    event.preventDefault();
    invalid.forEach(showError);
    invalid[0].focus();
  });
  form.querySelectorAll("input, select, textarea").forEach(function (control) {
    function revalidate() {
      if (control.getAttribute("data-client-invalid") && control.checkValidity()) clearError(control);
    }
    control.addEventListener("input", revalidate);
    control.addEventListener("change", revalidate);
  });
});

/* The provider buttons need a CSRF token, which neither the cached course
   page nor the providers fragment carries: fetch the token lazily only
   when the visitor clicks a provider button.  Without JavaScript the
   link to the sign-in page stays. */
document.querySelectorAll("[data-registration-providers]").forEach(function (slot) {
  var csrfUrl = slot.getAttribute("data-registration-csrf-url");
  var loginUrl = slot.getAttribute("data-registration-login-url");
  fetch(slot.getAttribute("data-registration-providers"), { credentials: "same-origin" })
    .then(function (response) { return response.ok ? response.text() : ""; })
    .then(function (html) { if (html.trim()) slot.innerHTML = html; })
    .catch(function () {});

  slot.addEventListener("submit", function (event) {
    var form = event.target && event.target.closest ? event.target.closest("form.provider-choice-form") : null;
    if (!form || !csrfUrl) return;
    if (form.querySelector('input[name="csrfmiddlewaretoken"]')) return;
    event.preventDefault();
    var submitButton = form.querySelector('button[type="submit"]');
    if (submitButton) submitButton.disabled = true;
    fetch(csrfUrl, { credentials: "same-origin" })
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (payload) {
        if (payload && payload.csrfToken) {
          var input = document.createElement("input");
          input.type = "hidden";
          input.name = "csrfmiddlewaretoken";
          input.value = payload.csrfToken;
          form.appendChild(input);
          form.submit();
          return;
        }
        if (loginUrl) window.location.href = loginUrl;
      })
      .catch(function () {
        if (loginUrl) window.location.href = loginUrl;
      });
  });
});


/* "Start self-paced" / "Notify me about the next cohort" (owner decision
   2026-12-09): both open the one registration form; the link's
   #register-<intent> target sets its hidden intent, which decides whether the
   registration also starts the self-paced edition
   (courses.services.self_paced).  The section's heading, the sentence under
   it and the submit label switch with the intent, so the three always say
   the same thing (owner 2026-12-10). */
(function () {
  const PREFIX = "#register-";
  const LABELS = { self_paced: "Start self-paced", notify: "Notify me about the next cohort" };
  function applyIntent() {
    const hash = window.location.hash || "";
    if (hash.indexOf(PREFIX) !== 0) return;
    const intent = hash.slice(PREFIX.length);
    if (!Object.prototype.hasOwnProperty.call(LABELS, intent)) return;
    document.querySelectorAll('[data-registration-form] input[name="intent"]').forEach(function (input) {
      input.value = intent;
      const form = input.form;
      const submit = form && form.querySelector("[data-registration-submit]");
      if (submit && submit.dataset.intentLabels !== "off") submit.textContent = LABELS[intent];
    });
    const heading = document.getElementById("registration-form-heading");
    const label = heading && heading.getAttribute("data-intent-label-" + intent);
    if (label) heading.textContent = label;
    const sentence = document.querySelector("[data-registration-state-sentence]");
    const words = sentence && sentence.getAttribute("data-intent-sentence-" + intent);
    if (words) sentence.textContent = words;
  }
  window.addEventListener("hashchange", applyIntent);
  applyIntent();
})();
