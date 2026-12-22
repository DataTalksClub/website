// Agent Evaluation Tool Finder (/tools/agent-evaluation-tool-finder/).
//
// The server draws every tool card.  This script only shows, hides and
// annotates them: a card carries the criterion tokens its vendor
// documentation states (data-tokens), and matches when it carries every
// ticked token.  The ticked criteria live in the query string, so a link can
// open the page with them already set; nothing is sent anywhere.
(function () {
  "use strict";

  var finder = document.querySelector("[data-finder]");
  if (!finder || !window.URLSearchParams || !window.history || !history.replaceState) {
    return;
  }
  var form = finder.querySelector("[data-finder-form]");
  var heading = finder.querySelector("[data-finder-heading]");
  var status = finder.querySelector("[data-finder-status]");
  var clear = document.getElementById("finder-clear");
  var checksKey = finder.dataset.checksKey;
  var tools = Array.prototype.slice.call(finder.querySelectorAll("[data-finder-tool]"));
  var groups = Array.prototype.slice.call(finder.querySelectorAll("[data-finder-choice]"));
  var checks = Array.prototype.slice.call(finder.querySelectorAll(".finder-checks input"));
  var defaultHeading = heading.textContent;
  var defaultStatus = status.textContent;
  var completionSent = false;

  function pills(group) {
    return Array.prototype.slice.call(group.querySelectorAll("[data-token]"));
  }

  function pressed(group) {
    return pills(group).filter(function (pill) {
      return pill.getAttribute("aria-pressed") === "true";
    })[0];
  }

  function press(group, token) {
    var known = pills(group).some(function (pill) {
      return pill.dataset.token === token;
    });
    pills(group).forEach(function (pill) {
      pill.setAttribute("aria-pressed", String(pill.dataset.token === (known ? token : "")));
    });
  }

  // The ticked criteria, in page order: [{token, met, unmet}].
  function active() {
    var picked = [];
    groups.forEach(function (group) {
      var pill = pressed(group);
      if (pill && pill.dataset.token) {
        picked.push(pill.dataset);
      }
    });
    checks.forEach(function (box) {
      if (box.checked) {
        picked.push(box.dataset);
      }
    });
    return picked;
  }

  function readAddress() {
    var params = new URLSearchParams(window.location.search);
    groups.forEach(function (group) {
      press(group, params.get(group.dataset.finderChoice) || "");
    });
    var wanted = (params.get(checksKey) || "").split(",");
    checks.forEach(function (box) {
      box.checked = wanted.indexOf(box.dataset.token) !== -1;
    });
  }

  // Keep every parameter the page does not own (a campaign tag, say) and
  // write the criteria as plain text: ?criteria=tool-calling,ab-testing.
  function writeAddress() {
    var params = new URLSearchParams(window.location.search);
    var owned = groups.map(function (group) {
      return group.dataset.finderChoice;
    }).concat(checksKey);
    owned.forEach(function (key) {
      params.delete(key);
    });
    var parts = [];
    groups.forEach(function (group) {
      var pill = pressed(group);
      if (pill && pill.dataset.token) {
        parts.push(group.dataset.finderChoice + "=" + pill.dataset.token);
      }
    });
    var ticked = checks.filter(function (box) {
      return box.checked;
    }).map(function (box) {
      return box.dataset.token;
    });
    if (ticked.length) {
      parts.push(checksKey + "=" + ticked.join(","));
    }
    var rest = params.toString();
    if (rest) {
      parts.push(rest);
    }
    var query = parts.length ? "?" + parts.join("&") : "";
    history.replaceState(null, "", window.location.pathname + query + window.location.hash);
  }

  function plural(count, word) {
    return count + " " + word + (count === 1 ? "" : "s");
  }

  function render() {
    var picked = active();
    var hosted = picked.some(function (criterion) {
      return criterion.token === "hosted";
    });
    var missing = tools.map(function (tool) {
      var held = (hosted ? tool.dataset.tokensHosted : tool.dataset.tokens).split(" ");
      return picked.filter(function (criterion) {
        return held.indexOf(criterion.token) === -1;
      });
    });
    var fewest = Math.min.apply(null, missing.map(function (list) {
      return list.length;
    }));
    tools.forEach(function (tool, index) {
      var line = tool.querySelector("[data-finder-match]");
      var unmet = missing[index];
      tool.hidden = unmet.length !== fewest;
      line.hidden = !picked.length;
      line.classList.toggle("is-unmet", unmet.length > 0);
      line.textContent = unmet.length
        ? unmet.map(function (criterion) { return criterion.unmet; }).join(" · ")
        : picked.map(function (criterion) { return criterion.met + " ✓"; }).join(" · ");
    });
    var shown = missing.filter(function (list) {
      return list.length === fewest;
    }).length;
    if (!picked.length) {
      heading.textContent = defaultHeading;
      status.textContent = defaultStatus;
    } else if (fewest === 0) {
      heading.textContent = shown + " of " + plural(tools.length, "tool") + " match";
      status.textContent = "Each one's vendor documentation states every criterion you ticked.";
    } else {
      heading.textContent = "No tool matches " +
        (picked.length === 1 ? "that criterion" : "all " + picked.length + " criteria");
      status.textContent = "Closest matches: " + plural(shown, "tool") + " missing " +
        (fewest === 1 ? "one criterion" : fewest + " criteria") + ", named on each card.";
    }
    clear.hidden = !picked.length;
  }

  function track(name) {
    if (window.umami && typeof window.umami.track === "function") {
      window.umami.track(name);
    }
  }

  // One completion per page load: the first criterion the visitor turns on.
  function completed(token) {
    if (!completionSent && token) {
      completionSent = true;
      track("agent_eval_finder_completed_" + token.replace(/-/g, "_"));
    }
  }

  function changed() {
    writeAddress();
    render();
  }

  groups.forEach(function (group) {
    group.addEventListener("click", function (event) {
      var pill = event.target.closest("[data-token]");
      if (!pill || !group.contains(pill)) {
        return;
      }
      press(group, pill.dataset.token);
      completed(pill.dataset.token);
      changed();
    });
  });
  checks.forEach(function (box) {
    box.addEventListener("change", function () {
      if (box.checked) {
        completed(box.dataset.token);
      }
      changed();
    });
  });
  clear.addEventListener("click", function () {
    groups.forEach(function (group) {
      press(group, "");
    });
    checks.forEach(function (box) {
      box.checked = false;
    });
    changed();
  });
  form.addEventListener("submit", function (event) {
    event.preventDefault();
  });
  [["finder-cta-course", "llm_zoomcamp"], ["finder-cta-buildcamp", "buildcamp"]].forEach(function (pair) {
    var link = document.getElementById(pair[0]);
    if (link) {
      link.addEventListener("click", function () {
        track("agent_eval_finder_cta_" + pair[1]);
      });
    }
  });

  form.hidden = false;
  finder.querySelector("[data-finder-fallback]").hidden = true;
  readAddress();
  render();
})();
