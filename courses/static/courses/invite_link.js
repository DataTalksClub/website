/* Copy or share a personal invite link (courses/_invite_link.html and the member home).
 *
 * Any element with data-invite-copy="<url>" copies that URL and reads
 * "Copied" for two seconds.  A sibling [data-invite-copy-status] inside the
 * same row announces the result to screen readers.  Without clipboard access
 * the URL is selected instead (the read-only field's value, or the element's
 * text), so it can still be copied by hand.  Focusing the read-only field
 * selects the whole link too.  A [data-invite-native-share] button is
 * revealed only on a touch device whose browser has a native share sheet
 * (navigator.share), and opens it.  Safe to load more than once.
 */
(function () {
  function revealNativeShare() {
    var touch = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
    if (!touch || typeof navigator.share !== "function") {
      return;
    }
    document.querySelectorAll("[data-invite-native-share]").forEach(function (button) {
      button.hidden = false;
    });
  }

  revealNativeShare();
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
    var share = event.target.closest("[data-invite-native-share]");
    if (share && typeof navigator.share === "function") {
      event.preventDefault();
      navigator
        .share({
          text: share.getAttribute("data-invite-share-text") || "",
          url: share.getAttribute("data-invite-native-share") || "",
        })
        .catch(function () {
          /* Dismissing the share sheet is not an error worth showing. */
        });
      return;
    }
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
