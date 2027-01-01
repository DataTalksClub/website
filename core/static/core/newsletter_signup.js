// Newsletter signup: posts the email to the same-origin /newsletter endpoint
// (which forwards to Relay) and always ends in a visible success or error
// message, or, when the answer names the entrance questionnaire (issue #670),
// opens it. Every request has a timeout, so the button never spins forever.
// The server queues the Relay call for its worker and answers at once; when
// the answer carries a status token, the page asks /newsletter/status for
// Relay's actual outcome and replaces the message if it differs (already
// subscribed, unsubscribed earlier).
(function (root) {
  var TIMEOUT_MS = 10000;
  var STATUS_POLL_MS = 2000;
  var STATUS_POLL_LIMIT = 15;
  var MESSAGES = {
    invalid_email: "Please enter a valid email address.",
    failed:
      "Something went wrong and we couldn't subscribe you. Please try again, or email alexey@datatalks.club.",
    timeout:
      "The request took too long. Please try again, or email alexey@datatalks.club.",
  };

  function show(status, result) {
    if (!status) {
      return;
    }
    status.textContent = result.message;
    status.className =
      "newsletter-status " + (result.ok ? "is-success" : "is-error");
    status.hidden = false;
  }

  function submitForm(endpoint, email, company, page, deps, placementTag) {
    var controller = new deps.AbortController();
    var timer = deps.setTimeout(function () {
      controller.abort();
    }, TIMEOUT_MS);
    return deps
      .fetch(endpoint, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
        },
        body: JSON.stringify({
          email: email,
          company: company,
          page: page,
          placement_tag: placementTag,
        }),
        signal: controller.signal,
      })
      .then(function (response) {
        return response.json().then(
          function (body) {
            if (body && typeof body.message === "string") {
              return {
                ok: Boolean(body.ok),
                status: body.status,
                message: body.message,
                token: typeof body.status_token === "string" ? body.status_token : "",
                redirect: typeof body.redirect === "string" ? body.redirect : "",
              };
            }
            return { ok: false, message: MESSAGES.failed };
          },
          function () {
            return { ok: false, message: MESSAGES.failed };
          }
        );
      })
      .catch(function (error) {
        var aborted = error && error.name === "AbortError";
        return {
          ok: false,
          message: aborted ? MESSAGES.timeout : MESSAGES.failed,
        };
      })
      .then(function (result) {
        deps.clearTimeout(timer);
        return result;
      });
  }

  // Ask for Relay's outcome until it arrives or the poll limit is reached;
  // resolves with the outcome, or null when it never arrived.
  function pollOutcome(endpoint, token, deps) {
    var statusEndpoint = endpoint.split("?")[0].replace(/\/?$/, "") + "/status";
    function ask(remaining) {
      return new Promise(function (resolve) {
        deps.setTimeout(resolve, STATUS_POLL_MS);
      })
        .then(function () {
          return deps.fetch(statusEndpoint, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Accept: "application/json",
            },
            body: JSON.stringify({ status_token: token }),
          });
        })
        .then(function (response) {
          return response.json();
        })
        .then(
          function (body) {
            if (body && body.status !== "pending" && typeof body.message === "string") {
              return { ok: Boolean(body.ok), status: body.status, message: body.message };
            }
            return remaining > 1 ? ask(remaining - 1) : null;
          },
          function () {
            return remaining > 1 ? ask(remaining - 1) : null;
          }
        );
    }
    return ask(STATUS_POLL_LIMIT);
  }

  function attach(form, deps) {
    var container = form.parentNode;
    var status = container ? container.querySelector(".newsletter-status") : null;
    var button = form.querySelector("button[type=submit]");
    var input = form.querySelector("input[type=email]");
    var honeypot = form.querySelector("input[name=company]");
    var placement = form.querySelector("input[name=placement_tag]");
    var endpoint = form.getAttribute("action") || "/newsletter";

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (!input || !button) {
        return;
      }
      var email = (input.value || "").trim();
      if (!email) {
        show(status, { ok: false, message: MESSAGES.invalid_email });
        input.focus();
        return;
      }
      button.disabled = true;
      if (status) {
        status.className = "newsletter-status";
        status.textContent = "Subscribing…";
        status.hidden = false;
      }
      var company = honeypot ? honeypot.value || "" : "";
      submitForm(endpoint, email, company, deps.page(), deps, placement ? placement.value : undefined).then(function (
        result
      ) {
        show(status, result);
        if (result.ok && /^\/(?![\/\\])/.test(result.redirect || "")) {
          // The entrance questionnaire comes first (same-origin path only).
          deps.navigate(result.redirect);
          return;
        }
        if (result.ok) {
          input.value = "";
        }
        button.disabled = false;
        if (result.ok && result.token) {
          pollOutcome(endpoint, result.token, deps).then(function (outcome) {
            if (outcome && outcome.status !== result.status) {
              show(status, outcome);
            }
          });
        }
      });
    });
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { attach: attach, submitForm: submitForm, pollOutcome: pollOutcome };
  }

  if (root && root.document && !root.__dtcNewsletterSignup) {
    root.__dtcNewsletterSignup = true;
    var deps = {
      fetch: root.fetch.bind(root),
      AbortController: root.AbortController,
      setTimeout: root.setTimeout.bind(root),
      clearTimeout: root.clearTimeout.bind(root),
      page: function () {
        return root.location.href;
      },
      navigate: function (path) {
        root.location.assign(path);
      },
    };
    var start = function () {
      Array.prototype.forEach.call(
        root.document.querySelectorAll("form[data-relay-signup]"),
        function (form) {
          attach(form, deps);
        }
      );
    };
    if (root.document.readyState === "loading") {
      root.document.addEventListener("DOMContentLoaded", start);
    } else {
      start();
    }
  }
})(typeof window !== "undefined" ? window : null);
