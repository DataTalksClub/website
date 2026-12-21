(function () {
  "use strict";

  var dataEl = document.getElementById("mlops-scan-data");
  var form = document.getElementById("mlops-scan-form");
  var resultSection = document.getElementById("mlops-scan-result");
  if (!dataEl || !form || !resultSection) {
    return;
  }

  var config;
  try {
    config = JSON.parse(dataEl.textContent || "{}");
  } catch (_err) {
    return;
  }

  var progressCountEl = document.getElementById("mlops-scan-progress-count");
  var progressFillEl = document.getElementById("mlops-scan-progress-fill");
  var errorEl = document.getElementById("mlops-scan-error");
  var resetBtn = document.getElementById("mlops-scan-reset");
  var copyBtn = document.getElementById("mlops-scan-copy");
  var editBtn = document.getElementById("mlops-scan-edit");
  var copyStatusEl = document.getElementById("mlops-scan-copy-status");

  var levelTitleEl = document.getElementById("mlops-result-level-title");
  var totalScoreEl = document.getElementById("mlops-result-total-score");
  var levelSummaryEl = document.getElementById("mlops-result-level-summary");
  var nextStepTextEl = document.getElementById("mlops-result-next-step-text");
  var nextStepLinkEl = document.getElementById("mlops-result-next-step-link");
  var barsListEl = document.getElementById("mlops-result-bars");
  var gapsListEl = document.getElementById("mlops-result-gaps");
  var gapsEmptyEl = document.getElementById("mlops-result-gaps-empty");

  var lastResult = null;

  function allQuestionIds() {
    var ids = [];
    for (var i = 0; i < config.areas.length; i += 1) {
      var qIds = config.areas[i].questionIds;
      for (var j = 0; j < qIds.length; j += 1) {
        ids.push(qIds[j]);
      }
    }
    return ids;
  }

  function readAnswers() {
    var answers = {};
    var answered = 0;
    var qIds = allQuestionIds();
    for (var i = 0; i < qIds.length; i += 1) {
      var qid = qIds[i];
      var checked = form.querySelector('input[name="' + qid + '"]:checked');
      if (checked) {
        answers[qid] = parseInt(checked.value, 10);
        answered += 1;
      }
    }
    return { answers: answers, answered: answered, total: qIds.length };
  }

  function updateProgress() {
    var state = readAnswers();
    if (progressCountEl) {
      progressCountEl.textContent = state.answered + " of " + state.total + " answered";
    }
    if (progressFillEl) {
      progressFillEl.setAttribute("data-answered", String(state.answered));
      progressFillEl.setAttribute("aria-valuenow", String(state.answered));
    }
  }

  function areaBand(score) {
    if (score <= 2) {
      return { label: "Manual", tier: "manual" };
    }
    if (score <= 4) {
      return { label: "Partly automated", tier: "partly" };
    }
    return { label: "Automated", tier: "automated" };
  }

  function overallLevel(totalScore) {
    for (var i = 0; i < config.levels.length; i += 1) {
      var lvl = config.levels[i];
      if (totalScore >= lvl.minScore && totalScore <= lvl.maxScore) {
        return lvl;
      }
    }
    return config.levels[config.levels.length - 1];
  }

  function computeResult(answers) {
    var areaResults = [];
    var totalScore = 0;

    for (var i = 0; i < config.areas.length; i += 1) {
      var area = config.areas[i];
      var score = 0;
      for (var j = 0; j < area.questionIds.length; j += 1) {
        score += answers[area.questionIds[j]] || 0;
      }
      totalScore += score;
      var band = areaBand(score);
      areaResults.push({
        id: area.id,
        number: area.number,
        title: area.title,
        score: score,
        maxScore: 6,
        bandLabel: band.label,
        tier: band.tier,
        gapText: area.gapText,
        moduleLabel: area.moduleLabel,
        moduleUrl: area.moduleUrl,
      });
    }

    var lowestArea = areaResults[0];
    for (var k = 1; k < areaResults.length; k += 1) {
      if (areaResults[k].score < lowestArea.score) {
        lowestArea = areaResults[k];
      }
    }

    var gaps = areaResults
      .filter(function (item) {
        return item.score < 5;
      })
      .sort(function (a, b) {
        if (a.score !== b.score) {
          return a.score - b.score;
        }
        return a.number - b.number;
      });

    return {
      totalScore: totalScore,
      maxScore: config.maxScore,
      levelObj: overallLevel(totalScore),
      areas: areaResults,
      lowestArea: lowestArea,
      gaps: gaps,
    };
  }

  function recordCompletion(levelNumber) {
    // Only record a completion count carrying the level reached (0-3),
    // never any individual answers.
    try {
      if (window.umami && typeof window.umami.track === "function") {
        window.umami.track("mlops_scan_complete_l" + String(levelNumber));
      }
    } catch (_err) {
      // Analytics is optional and must never affect the tool.
    }
  }

  function clearChildren(el) {
    while (el && el.firstChild) {
      el.removeChild(el.firstChild);
    }
  }

  function renderResult(result) {
    lastResult = result;
    if (copyStatusEl) {
      copyStatusEl.textContent = "";
    }

    if (levelTitleEl) {
      levelTitleEl.textContent =
        "Level " + result.levelObj.level + " — " + result.levelObj.name;
    }
    if (totalScoreEl) {
      totalScoreEl.textContent = result.totalScore + " / " + result.maxScore;
    }
    if (levelSummaryEl) {
      levelSummaryEl.textContent =
        result.levelObj.summary + " Next step: " + result.levelObj.nextStep;
    }

    if (nextStepTextEl && nextStepLinkEl) {
      var lowest = result.lowestArea;
      nextStepTextEl.textContent =
        "Lowest area: " +
        lowest.title +
        " (" +
        lowest.score +
        "/6 — " +
        lowest.bandLabel +
        "). " +
        lowest.gapText;
      nextStepLinkEl.href = lowest.moduleUrl;
      nextStepLinkEl.textContent = "Open " + lowest.moduleLabel + " →";
    }

    clearChildren(barsListEl);
    for (var i = 0; i < result.areas.length; i += 1) {
      var area = result.areas[i];
      var li = document.createElement("li");
      li.className = "scan-bar-row";

      var meta = document.createElement("div");
      meta.className = "scan-bar-meta";

      var nameEl = document.createElement("span");
      nameEl.className = "scan-bar-name";
      nameEl.textContent = area.number + ". " + area.title;

      var valEl = document.createElement("span");
      valEl.className = "scan-bar-value";
      valEl.textContent = area.score + " / 6 · " + area.bandLabel;

      meta.appendChild(nameEl);
      meta.appendChild(valEl);

      var track = document.createElement("div");
      track.className = "scan-bar-track";

      var fill = document.createElement("span");
      fill.className = "scan-bar-fill";
      fill.setAttribute("role", "meter");
      fill.setAttribute("aria-label", area.title + " score");
      fill.setAttribute("aria-valuemin", "0");
      fill.setAttribute("aria-valuemax", "6");
      fill.setAttribute("aria-valuenow", String(area.score));
      fill.setAttribute("data-score", String(area.score));
      fill.setAttribute("data-tier", area.tier);

      track.appendChild(fill);
      li.appendChild(meta);
      li.appendChild(track);
      barsListEl.appendChild(li);
    }

    clearChildren(gapsListEl);
    if (result.gaps.length === 0) {
      if (gapsEmptyEl) {
        gapsEmptyEl.hidden = false;
      }
      gapsListEl.hidden = true;
    } else {
      if (gapsEmptyEl) {
        gapsEmptyEl.hidden = true;
      }
      gapsListEl.hidden = false;
      for (var g = 0; g < result.gaps.length; g += 1) {
        var gap = result.gaps[g];
        var item = document.createElement("li");
        item.className = "scan-gap-item";

        var head = document.createElement("div");
        head.className = "scan-gap-head";

        var title = document.createElement("h4");
        title.className = "scan-gap-title";
        title.textContent = gap.number + ". " + gap.title;

        var scoreTag = document.createElement("span");
        scoreTag.className = "scan-gap-score";
        scoreTag.textContent = gap.score + " / 6 (" + gap.bandLabel + ")";

        head.appendChild(title);
        head.appendChild(scoreTag);

        var text = document.createElement("p");
        text.className = "scan-gap-text";
        text.textContent = gap.gapText;

        var link = document.createElement("a");
        link.className = "scan-gap-link";
        link.href = gap.moduleUrl;
        link.textContent = "Study " + gap.moduleLabel + " →";

        item.appendChild(head);
        item.appendChild(text);
        item.appendChild(link);
        gapsListEl.appendChild(item);
      }
    }

    resultSection.hidden = false;
    resultSection.focus();
    resultSection.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function formatPlainTextResult(result) {
    var origin = window.location.origin || "https://datatalks.club";
    var lines = [
      "MLOps Maturity Scan — DataTalks.Club",
      "Overall level: Level " +
        result.levelObj.level +
        " — " +
        result.levelObj.name +
        " (" +
        result.totalScore +
        "/" +
        result.maxScore +
        ")",
      "",
      "Recommended next step: " +
        result.lowestArea.title +
        " (" +
        result.lowestArea.score +
        "/6) — " +
        origin +
        result.lowestArea.moduleUrl,
      "",
      "Area scores:",
    ];

    for (var i = 0; i < result.areas.length; i += 1) {
      var a = result.areas[i];
      lines.push("- " + a.title + ": " + a.score + "/6 (" + a.bandLabel + ")");
    }

    lines.push("");
    if (result.gaps.length === 0) {
      lines.push("Gaps: None — every area scored 5 or 6 out of 6.");
    } else {
      lines.push("Gaps to close:");
      for (var g = 0; g < result.gaps.length; g += 1) {
        var gap = result.gaps[g];
        lines.push(
          "- " +
            gap.title +
            " (" +
            gap.score +
            "/6): " +
            gap.gapText +
            " (" +
            origin +
            gap.moduleUrl +
            ")"
        );
      }
    }

    lines.push("");
    lines.push("Take the scan: https://datatalks.club/tools/mlops-maturity-scan/");
    return lines.join("\n");
  }

  function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        var ok = document.execCommand("copy");
        document.body.removeChild(ta);
        if (ok) {
          resolve();
        } else {
          reject(new Error("copy_failed"));
        }
      } catch (err) {
        reject(err);
      }
    });
  }

  form.addEventListener("change", function (event) {
    var target = event.target;
    if (target && target.type === "radio") {
      var fieldset = target.closest(".scan-question");
      if (fieldset) {
        fieldset.classList.remove("is-missing");
      }
      if (errorEl) {
        errorEl.hidden = true;
        errorEl.textContent = "";
      }
      updateProgress();
    }
  });

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var state = readAnswers();
    var qIds = allQuestionIds();
    var firstMissing = null;
    var missingCount = 0;

    for (var i = 0; i < qIds.length; i += 1) {
      var qid = qIds[i];
      var fs = document.getElementById("fs-" + qid);
      if (state.answers[qid] === undefined) {
        missingCount += 1;
        if (fs) {
          fs.classList.add("is-missing");
          if (!firstMissing) {
            firstMissing = fs;
          }
        }
      } else if (fs) {
        fs.classList.remove("is-missing");
      }
    }

    if (missingCount > 0) {
      if (errorEl) {
        errorEl.textContent =
          "Please answer all " +
          state.total +
          " questions before seeing your level (" +
          missingCount +
          " remaining).";
        errorEl.hidden = false;
      }
      if (firstMissing) {
        firstMissing.scrollIntoView({ behavior: "smooth", block: "center" });
        var firstRadio = firstMissing.querySelector('input[type="radio"]');
        if (firstRadio) {
          firstRadio.focus();
        }
      }
      return;
    }

    if (errorEl) {
      errorEl.hidden = true;
      errorEl.textContent = "";
    }

    var result = computeResult(state.answers);
    renderResult(result);
    recordCompletion(result.levelObj.level);
  });

  if (resetBtn) {
    resetBtn.addEventListener("click", function () {
      form.reset();
      var missing = form.querySelectorAll(".scan-question.is-missing");
      for (var i = 0; i < missing.length; i += 1) {
        missing[i].classList.remove("is-missing");
      }
      if (errorEl) {
        errorEl.hidden = true;
        errorEl.textContent = "";
      }
      resultSection.hidden = true;
      lastResult = null;
      updateProgress();
      form.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  if (editBtn) {
    editBtn.addEventListener("click", function () {
      form.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  if (copyBtn) {
    copyBtn.addEventListener("click", function () {
      if (!lastResult) {
        return;
      }
      var summaryText = formatPlainTextResult(lastResult);
      copyText(summaryText)
        .then(function () {
          if (copyStatusEl) {
            copyStatusEl.textContent = "Copied to clipboard.";
          }
        })
        .catch(function () {
          if (copyStatusEl) {
            copyStatusEl.textContent = "Could not copy automatically — please copy from the page.";
          }
        });
    });
  }

  updateProgress();
})();
