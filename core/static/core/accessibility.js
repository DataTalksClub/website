(function () {
  "use strict";

  const summary = document.querySelector("[data-focus-error-summary]");
  if (summary instanceof HTMLElement) {
    const hashId = window.location.hash.slice(1);
    const hashTarget = hashId ? document.getElementById(hashId) : null;
    const focusSummaryIfIdle = function () {
      const active = document.activeElement;
      if (
        active === null ||
        active === document.body ||
        active === document.documentElement ||
        (hashTarget !== null && active === hashTarget)
      ) {
        summary.focus();
      }
    };
    focusSummaryIfIdle();
    // A redirect back to a page fragment (/course#register) makes the browser
    // run its fragment navigation after this script, which drops the focus
    // from a summary that is not the fragment's target.  Take it back once the
    // page has settled, unless the user has already moved focus elsewhere.
    if (window.location.hash) {
      window.addEventListener("load", focusSummaryIfIdle);
    }
  }

  // The busy label marks a submit that is actually going ahead.  It listens
  // on the document, so it runs after every listener on the form itself
  // (e.g. the registration form's client validation), and skips a submit one
  // of them cancelled: a stopped form keeps its button as it was rather than
  // sticking on "Sending…" with nothing sent.
  document.addEventListener("submit", function (event) {
    if (event.defaultPrevented) return;
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    form.querySelectorAll("[data-busy-label]").forEach(function (control) {
      control.setAttribute("aria-disabled", "true");
      control.setAttribute("aria-busy", "true");
      const busyLabel = control.getAttribute("data-busy-label");
      if (busyLabel) control.textContent = busyLabel;
    });
  });
})();
