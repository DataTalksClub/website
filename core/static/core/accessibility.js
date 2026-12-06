(function () {
  "use strict";

  const summary = document.querySelector("[data-focus-error-summary]");
  if (summary instanceof HTMLElement) {
    summary.focus();
    // A page reached at a #fragment (the course page's #register section
    // after a failed submit) drops that focus when the browser settles on
    // the fragment; take it back so the reader meets the errors first.
    window.addEventListener("load", function () {
      window.setTimeout(function () {
        if (document.activeElement === document.body) summary.focus();
      }, 0);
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
