/* Copy a personal invite link (courses/_invite_link.html and the member home).
 *
 * Any element with data-invite-copy="<url>" copies that URL.  A sibling
 * [data-invite-copy-status] inside the same row announces the result to
 * screen readers.  Without clipboard access the URL is selected instead (the
 * read-only field's value, or the element's text), so it can still be copied
 * by hand.  Focusing the read-only field selects the whole link too.  Safe to
 * load more than once.
 */
(function () {
  if (window.dtcInviteCopyReady) {
    return;
  }
  window.dtcInviteCopyReady = true;

  function rowOf(button) {
    return button.closest("[data-invite-link]") || button.parentNode;
  }

  function announce(button, text) {
    var status = rowOf(button).querySelector("[data-invite-copy-status]");
    if (status) {
      status.textContent = text;
    }
  }

  function selectUrl(button) {
    var target = rowOf(button).querySelector("[data-invite-url]");
    if (!target) {
      return;
    }
    if (typeof target.select === "function") {
      target.focus();
      target.select();
      return;
    }
    try {
      var range = document.createRange();
      range.selectNodeContents(target);
      var selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    } catch (_error) {
      /* Selecting is only a fallback; the URL stays visible. */
    }
  }

  function copied(button) {
    var label = button.getAttribute("data-invite-label") || button.textContent;
    button.setAttribute("data-invite-label", label);
    button.textContent = "Copied";
    button.setAttribute("data-copy-state", "copied");
    announce(button, "Invite link copied to clipboard.");
    window.setTimeout(function () {
      button.textContent = label;
      button.removeAttribute("data-copy-state");
    }, 2000);
  }

  function failed(button) {
    selectUrl(button);
    announce(button, "Copy failed. The link is selected; copy it by hand.");
  }

  document.addEventListener("focusin", function (event) {
    var field = event.target;
    if (field && field.matches && field.matches("input[data-invite-url]")) {
      field.select();
    }
  });

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-invite-copy]");
    if (!button) {
      return;
    }
    event.preventDefault();
    var url = button.getAttribute("data-invite-copy") || "";
    if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
      failed(button);
      return;
    }
    navigator.clipboard.writeText(url).then(
      function () {
        copied(button);
      },
      function () {
        failed(button);
      }
    );
  });
})();
