/* Copy an invite link to the clipboard.
 *
 * Used by the invites page (courses/referrals.html) and the registration
 * success panel. The button starts disabled in the markup and is switched on
 * here, so a visible control never takes a click before its handler is ready.
 * Without JavaScript the link stays selectable in its field. The status line is
 * a live region: the words announce the result, colour only reinforces it. */
(function () {
  "use strict";

  function legacyCopy(text) {
    try {
      const area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.top = "0";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.focus();
      area.select();
      const succeeded = document.execCommand("copy");
      area.remove();
      return succeeded;
    } catch (_legacyError) {
      return false;
    }
  }

  function clipboardCopy(text) {
    if (
      typeof navigator === "undefined" ||
      !navigator.clipboard ||
      typeof navigator.clipboard.writeText !== "function"
    ) {
      return Promise.reject(new Error("clipboard-unavailable"));
    }
    try {
      const attempt = navigator.clipboard.writeText(text);
      const timeout = new Promise(function (_, reject) {
        window.setTimeout(function () {
          reject(new Error("clipboard-timeout"));
        }, 2000);
      });
      return Promise.race([attempt, timeout]);
    } catch (_clipboardError) {
      return Promise.reject(_clipboardError);
    }
  }

  const COPIED = "Link copied.";
  const FAILED = "Could not copy. Select the link and copy it instead.";

  document.querySelectorAll("[data-copy-invite-link]").forEach(function (button) {
    const url = button.getAttribute("data-invite-url") || "";
    if (!url) {
      return;
    }
    const statusId = button.getAttribute("aria-describedby") || "";
    const status = statusId ? document.getElementById(statusId) : null;
    const field = document.getElementById("invite-link");

    if (field) {
      /* One click in the field selects the whole link, for a manual copy. */
      field.addEventListener("focus", function () {
        field.select();
      });
    }

    button.addEventListener("click", async function () {
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      let copied = false;
      try {
        await clipboardCopy(url);
        copied = true;
      } catch (_primaryError) {
        copied = legacyCopy(url);
      }
      if (!copied && field) {
        field.focus();
        field.select();
      }
      if (status) {
        status.textContent = copied ? COPIED : FAILED;
        status.setAttribute("data-copy-failed", copied ? "false" : "true");
      }
      button.disabled = false;
      button.removeAttribute("aria-busy");
    });

    button.disabled = false;
  });
})();
