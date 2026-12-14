/* The registration modal shared by the event series page and the signed-out
   event page (`public/_event_register_dialog.html`): opening and closing the
   native `<dialog>`, the lazy CSRF mint for the social provider buttons (so
   those pages stay free of CSRF cookies in the anonymous page cache), and the
   register-button gate (Register stays disabled until the form can succeed;
   without JS the button is enabled and the server validates).  A signed-in
   visitor's event registration is an inline one-click submit (t4430u), not a
   dialog; the gate still applies to it.

   Re-run `dtcEventRegisterDialog` after swapping in a fresh card: already
   bound triggers and dialogs are left alone. */

(function () {
  var openers = {};

  function openDialog(dialog, opener) {
    if (!dialog || typeof dialog.showModal !== "function") return;
    if (!dialog.open) {
      if (opener) openers[dialog.id] = opener;
      dialog.showModal();
    } else if (opener) {
      openers[dialog.id] = opener;
    }
    var auto = dialog.hasAttribute("data-register-auto-open");
    if (auto) dialog.removeAttribute("data-register-auto-open");
  }

  function bindDialog(dialog) {
    if (!dialog || dialog.dataset.registerBound === "true") return;
    dialog.dataset.registerBound = "true";
    var closeButton = dialog.querySelector("[data-register-close]");
    if (closeButton) {
      closeButton.addEventListener("click", function () {
        dialog.close();
      });
    }
    /* A click on the dimmed page around the dialog closes it. */
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) dialog.close();
    });
    dialog.addEventListener("close", function () {
      var opener = openers[dialog.id];
      if (opener && document.contains(opener)) opener.focus();
    });
    if (dialog.hasAttribute("data-register-auto-open")) {
      openDialog(dialog, null);
      /* A ?registered= error outcome opens its dialog on page load: the
         summary it carries takes focus, the way the shared focus-on-load
         hook focuses an outcome notice (which only fires when focus is
         still idle, and the modal has just moved it). */
      var summary = dialog.querySelector("[data-focus-error-summary]");
      if (summary) summary.focus();
    }
  }

  function bindProviders(slot) {
    if (!slot || slot.dataset.registerBound === "true") return;
    slot.dataset.registerBound = "true";
    var csrfUrl = slot.getAttribute("data-registration-csrf-url");
    var loginUrl = slot.getAttribute("data-registration-login-url");
    slot.addEventListener("submit", function (event) {
      var form = event.target && event.target.closest
        ? event.target.closest("form.provider-choice-form")
        : null;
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
  }

  window.dtcEventRegisterDialog = function (root) {
    var scope = root && root.querySelectorAll ? root : document;
    scope.querySelectorAll("dialog[data-register-dialog]").forEach(bindDialog);
    scope.querySelectorAll("[data-register-providers]").forEach(bindProviders);
    /* Triggers are bound document-wide, once each: the trigger may live
       outside the rebound card (or the card holds the dialog it opens). */
    document.querySelectorAll("[data-register-dialog-open]").forEach(function (trigger) {
      if (trigger.dataset.registerBound === "true") return;
      trigger.dataset.registerBound = "true";
      trigger.addEventListener("click", function () {
        var dialog = document.getElementById(
          trigger.getAttribute("data-register-dialog-open")
        );
        openDialog(dialog, trigger);
      });
    });
  };

  window.dtcEventRegisterGate = function (root) {
    var scope = root && root.querySelectorAll ? root : document;
    scope.querySelectorAll("form[data-register-gate]").forEach(function (form) {
      if (form.dataset.registerGateBound === "true") return;
      form.dataset.registerGateBound = "true";
      var button = form.querySelector("button[type=submit]");
      var email = form.querySelector("input[type=email]");
      var agree = form.querySelector("input[name=newsletter_consent]");
      if (!button || (!email && !agree)) return;
      function update() {
        var emailOk = !email || /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.value.trim());
        button.disabled = !(emailOk && (!agree || !agree.required || agree.checked));
      }
      form.addEventListener("input", update);
      form.addEventListener("change", update);
      update();
    });
  };
})();
