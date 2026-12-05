/* The account menu's "Dark mode" switch (core/_site_shell_head.html), signed in
   only.  It posts the same account preference the Account settings switch does
   (update_account_toggle, field dark_mode) and paints the server's answer,
   never the request, through the shell's window.applyDarkModePreference. */
(function () {
  "use strict";

  var toggle = document.getElementById("account-theme-toggle");
  if (!toggle) return;

  toggle.addEventListener("click", function () {
    if (toggle.getAttribute("aria-busy") === "true") return;
    var next = document.body.getAttribute("data-dark-mode") !== "true";
    var formData = new FormData();
    formData.append("field", "dark_mode");
    formData.append("value", next ? "true" : "false");
    var token = document.getElementById("csrf-token");
    toggle.setAttribute("aria-busy", "true");
    fetch(toggle.getAttribute("data-toggle-url"), {
      method: "POST",
      headers: {
        "X-CSRFToken": token ? token.value : "",
        "X-Requested-With": "XMLHttpRequest",
      },
      body: formData,
    })
      .then(function (response) {
        var type = response.headers.get("content-type") || "";
        if (!response.ok || type.indexOf("application/json") === -1) {
          throw new Error("Theme update failed");
        }
        return response.json();
      })
      .then(function (data) {
        var isDark = Boolean(data.value);
        if (window.applyDarkModePreference) window.applyDarkModePreference(isDark);
        /* Same browser copy settings_toggles.js keeps, so signing out does not
           flip the theme; a denied store is not a failed save. */
        try {
          localStorage.setItem("darkMode", String(isDark));
        } catch (e) {}
      })
      .catch(function () {})
      .finally(function () {
        toggle.removeAttribute("aria-busy");
      });
  });
})();
