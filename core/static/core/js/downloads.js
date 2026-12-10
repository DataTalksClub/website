/* Progressive enhancement for /resources/<slug>'s sticky "Get the PDF" card.
   Submits the card form inline so signed-in members see "Preparing the PDF…",
   then "Your download has started" while the file download starts right away,
   and signed-out visitors see "Check your inbox" inline.  Without JS every
   state still works via full-page POST. */
(function () {
  var REQUEST_FAILED =
    "The request didn't go through, so nothing was saved. Check your connection and try again.";

  function triggerDownload(url, isPdf) {
    if (!url) return;
    if (isPdf) {
      var link = document.createElement("a");
      link.href = url;
      link.setAttribute("download", "");
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
    } else {
      window.location.assign(url);
    }
  }

  function updateHeroCta(fileUrl, isPdf) {
    var heroCta = document.querySelector("[data-resource-hero-cta]");
    if (!heroCta || !fileUrl) return;
    heroCta.textContent = isPdf ? "Download again" : "Open again";
    heroCta.classList.remove("cta-primary");
    heroCta.classList.add("cta-secondary");
    heroCta.setAttribute("href", fileUrl);
    if (isPdf) heroCta.setAttribute("download", "");
  }

  var card = document.querySelector("[data-resource-card]");
  if (!card) return;

  /* Auto-trigger download after OAuth ?get=1 return or non-JS POST. */
  var autoLink = card.querySelector("[data-resource-download-link][data-auto-download='true']");
  if (autoLink) {
    autoLink.removeAttribute("data-auto-download");
    triggerDownload(autoLink.getAttribute("href"), autoLink.hasAttribute("download"));
  }

  card.addEventListener("submit", function (event) {
    var form = event.target && event.target.closest ? event.target.closest("[data-resource-form]") : null;
    if (!form) return;
    event.preventDefault();

    var submitBtn = form.querySelector("[data-registration-submit]");
    var originalLabel = submitBtn ? submitBtn.textContent : "";
    if (submitBtn) {
      var busyLabel = submitBtn.getAttribute("data-busy-label");
      if (busyLabel) submitBtn.textContent = busyLabel;
      submitBtn.disabled = true;
    }

    fetch(form.action, {
      method: "POST",
      body: new FormData(form),
      headers: {
        Accept: "application/json",
        "X-Requested-With": "XMLHttpRequest",
      },
      credentials: "same-origin",
    })
      .then(function (response) {
        return response.json().then(function (payload) {
          return { ok: response.ok, payload: payload };
        });
      })
      .then(function (result) {
        if (result.payload && result.payload.html) {
          card.innerHTML = result.payload.html;
        }
        if (result.payload && result.payload.status === "started" && result.payload.file_url) {
          var isPdf = result.payload.is_pdf !== false;
          updateHeroCta(result.payload.file_url, isPdf);
          triggerDownload(result.payload.file_url, isPdf);
        }
      })
      .catch(function () {
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = originalLabel;
        }
        var existing = card.querySelector(".resource-card-error");
        if (!existing) {
          existing = document.createElement("div");
          existing.className = "resource-card-error";
          existing.setAttribute("role", "alert");
          form.parentNode.insertBefore(existing, form);
        }
        existing.innerHTML = "";
        var p = document.createElement("p");
        p.textContent = REQUEST_FAILED;
        existing.appendChild(p);
      });
  });
})();
