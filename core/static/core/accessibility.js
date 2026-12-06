(function () {
  "use strict";

  const summary = document.querySelector("[data-focus-error-summary]");
  if (summary instanceof HTMLElement) {
    summary.focus();
    // A redirect back to a page fragment (/course#register) makes the browser
    // run its fragment navigation after this script, which drops the focus
    // from a summary that is not the fragment's target.  Take it back once the
    // page has settled so the error summary is what a keyboard or screen
    // reader user lands on.
    window.addEventListener("load", function () {
      if (document.activeElement !== summary) summary.focus();
    });
  }

  document.querySelectorAll("[data-busy-label]").forEach(function (control) {
    const form = control.closest("form");
    if (!form) return;

    form.addEventListener("submit", function () {
      control.setAttribute("aria-disabled", "true");
      control.setAttribute("aria-busy", "true");
      const busyLabel = control.getAttribute("data-busy-label");
      if (busyLabel) control.textContent = busyLabel;
    });
  });
})();
