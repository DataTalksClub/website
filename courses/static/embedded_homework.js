// Inline homework answers: autosave one question at a time to the learner's
// draft (courses.views.module_homework.save_embedded_answer).
//
// The draft carries a token and a revision; every save sends both and the
// server answers with the next revision, so saves are sent one after another
// and a save from a stale tab is refused (409) instead of overwriting newer
// answers.  Without this script the page still works: the form posts every
// answer with "Save answers" or "Submit homework".
(function () {
  "use strict";

  function setStatus(root, text) {
    var status =
      root.querySelector("[data-autosave-status]") ||
      document.querySelector("[data-autosave-status]");
    if (status) {
      status.textContent = text;
    }
  }

  function answerOf(item, initial) {
    var kind = item.getAttribute("data-question-kind");
    var inputs = item.querySelectorAll("[data-answer-input]");
    if (kind === "checkbox") {
      var values = [];
      inputs.forEach(function (input) {
        if (initial ? input.defaultChecked : input.checked) {
          values.push(input.value);
        }
      });
      return values;
    }
    if (kind === "choice") {
      var picked = "";
      inputs.forEach(function (input) {
        if (initial ? input.defaultChecked : input.checked) {
          picked = input.value;
        }
      });
      return picked;
    }
    return inputs.length ? (initial ? inputs[0].defaultValue : inputs[0].value) : "";
  }

  function syncStepIndicators(key, answered) {
    if (!key) {
      return;
    }
    document.querySelectorAll('.rail-substep[data-step="' + key + '"]').forEach(function (el) {
      el.classList.toggle("is-done", answered);
      var mark = el.querySelector(".rail-substep-mark");
      if (mark) {
        mark.textContent = answered ? "✓" : "";
      }
    });
    document.querySelectorAll('[data-step-pill="' + key + '"]').forEach(function (el) {
      el.classList.toggle("is-done", answered);
    });
  }

  function markAnswered(root, item, answer) {
    var wasAnswered = item.getAttribute("data-answered") === "true";
    var answered = Array.isArray(answer) ? answer.length > 0 : answer.trim() !== "";
    item.setAttribute("data-answered", answered ? "true" : "false");
    syncStepIndicators(item.getAttribute("data-question-key"), answered);
    var count = document.querySelector("[data-answered-count]");
    if (count) {
      var current = parseInt(count.textContent, 10);
      if (!isNaN(current) && wasAnswered !== answered) {
        count.textContent = String(Math.max(0, current + (answered ? 1 : -1)));
      }
    }
  }

  function setItemStatus(item, text) {
    var status = item.querySelector("[data-question-status]");
    if (status) {
      status.textContent = text;
    }
  }

  function recoveryKey(scope, path) {
    return "homework-recovery:" + scope + ":" + path;
  }

  function storeRecovery(key, fields) {
    try {
      sessionStorage.setItem(key, JSON.stringify(fields));
      return true;
    } catch (error) {
      return false;
    }
  }

  var recovery = document.getElementById("homework-recovery");
  if (recovery) {
    var pending = JSON.parse(recovery.textContent);
    if (pending.scope && storeRecovery(recoveryKey(pending.scope, pending.path), pending.fields)) {
      document.querySelector("[data-homework-recovery-saved]").hidden = false;
      document.querySelector("[data-homework-recovery-copy]").hidden = true;
    }
  }

  function setupRecovery(root) {
    var scope = root.querySelector("input[name=recovery_scope]");
    var banner = root.querySelector("[data-homework-signed-out]");
    if (!scope || !scope.value || !banner) {
      return function () {};
    }
    var signIn = new URL(banner.querySelector("a").href);
    var path = new URL(signIn.searchParams.get("next"), window.location.origin).pathname;
    var key = recoveryKey(scope.value, path);
    var inputs = root.querySelectorAll("[data-answer-input]");
    var blocked = false;

    function keepAnswers() {
      var fields = Object.create(null);
      inputs.forEach(function (input) {
        if (!fields[input.name]) {
          fields[input.name] = [];
        }
        if ((input.type !== "checkbox" && input.type !== "radio") || input.checked) {
          fields[input.name].push(input.value);
        }
      });
      var stored = storeRecovery(key, fields);
      banner.querySelector("[data-homework-storage-error]").hidden = stored;
      banner.querySelector("[data-homework-storage-ok]").hidden = !stored;
    }

    function restoreAnswers() {
      var fields;
      try {
        fields = JSON.parse(sessionStorage.getItem(key));
      } catch (error) {
        return;
      }
      if (!fields) {
        return;
      }
      var restored = false;
      inputs.forEach(function (input) {
        var values = fields[input.name];
        if (!Array.isArray(values)) {
          if (!input.name.startsWith("answer-") || !fields["present-" + input.name.slice(7)]) {
            return;
          }
          values = [];
        }
        if (input.type === "checkbox" || input.type === "radio") {
          input.checked = values.includes(input.value);
        } else {
          input.value = values[0] || "";
        }
        restored = true;
      });
      if (restored) {
        root.querySelector("[data-homework-restored]").hidden = false;
        root.querySelectorAll("[data-question-key]").forEach(function (item) {
          setItemStatus(item, "Unsaved changes");
        });
      }
    }

    restoreAnswers();
    root.addEventListener("submit", function (event) {
    if (event.defaultPrevented) {
      return;
    }
      if (blocked) {
        event.preventDefault();
        banner.focus();
        return;
      }
      try {
        sessionStorage.removeItem(key);
      } catch (error) {
        // The form can still post normally without browser storage.
      }
    });
    ["input", "change"].forEach(function (type) {
      root.addEventListener(type, function () {
        if (blocked) {
          keepAnswers();
        }
      });
    });

    return function () {
      blocked = true;
      keepAnswers();
      root.querySelectorAll('button[type="submit"]').forEach(function (button) {
        button.disabled = true;
      });
      banner.hidden = false;
      banner.focus();
    };
  }

  function setup(root) {
    var token = root.getAttribute("data-draft-token");
    var revision = parseInt(root.getAttribute("data-revision"), 10);
    var csrf = root.querySelector("input[name=csrfmiddlewaretoken]");
    var items = Array.from(root.querySelectorAll("[data-question-key][data-save-url]"));
    var acknowledged = new Map(items.map(function (item) {
      return [item, JSON.stringify(answerOf(item, true))];
    }));
    var finalValues = new Map();
    root.querySelectorAll("[data-answer-input]").forEach(function (input) {
      if (!input.closest("[data-save-url]")) {
        finalValues.set(input, input.defaultValue);
      }
    });
    var signedOut = setupRecovery(root);
    if (!token || isNaN(revision) || !csrf || !window.fetch) {
      return;
    }
    var queue = Promise.resolve();
    var pending = 0;
    var stopped = false;
    var waitingToSubmit = false;
    var allowNativeSubmit = false;
    var nativeSubmit = false;
    var liveHomework = root.querySelector("input[name=live_homework_id]");
    var unavailable = root.querySelector("[data-homework-unavailable]");
    var failed = root.querySelector("[data-homework-save-failed]");
    var timers = new Map();

    function answerIsDirty(item) {
      return acknowledged.get(item) !== JSON.stringify(answerOf(item));
    }

    function finalFieldsAreDirty() {
      return Array.from(finalValues).some(function (entry) {
        return entry[0].value !== entry[1];
      });
    }

    function hasUnsavedChanges() {
      return items.some(answerIsDirty) || finalFieldsAreDirty();
    }

    function showFailure(message) {
      setStatus(root, "draft changes not saved");
      if (failed) {
        failed.querySelector("[data-homework-save-error]").textContent = message;
        failed.hidden = false;
      }
    }

    function focusFailure() {
      if (failed && !failed.hidden) {
        failed.focus();
      }
    }

    function savedStatus(item) {
      setItemStatus(item, answerIsDirty(item) ? "Unsaved changes" : "Saved");
      if (hasUnsavedChanges()) {
        setStatus(root, "unsaved draft changes");
      } else {
        if (failed) {
          failed.hidden = true;
        }
        setStatus(root, liveHomework ? "draft saved" : "practice answers saved");
      }
    }

    function stopLiveDraft() {
      stopped = true;
      root.querySelectorAll('button[type="submit"]').forEach(function (button) {
        button.remove();
      });
      document.querySelectorAll(
        '[data-live-homework-timing] [data-deadline], [data-testid="rail-homework"] [data-deadline]'
      ).forEach(function (countdown) {
        countdown.remove();
      });
      setStatus(root, "submissions are closed from this form");
      unavailable.hidden = false;
      unavailable.focus();
    }

    function save(item) {
      var url = item.getAttribute("data-save-url");
      if (stopped || waitingToSubmit) {
        return;
      }
      var answer = answerOf(item);
      var serialized = JSON.stringify(answer);
      setItemStatus(item, "Unsaved changes");
      setStatus(root, "unsaved draft changes");
      pending += 1;
      queue = queue.then(function () {
        if (stopped) {
          return null;
        }
        // Blur may queue the same text while the debounce save is in flight.
        // Compare only after its response, so a failed save can be retried.
        if (acknowledged.get(item) === serialized) {
          savedStatus(item);
          return null;
        }
        acknowledged.delete(item);
        var body = new FormData();
        body.append("csrfmiddlewaretoken", csrf.value);
        body.append("draft_token", token);
        body.append("revision", String(revision));
        if (liveHomework) {
          body.append("live_homework_id", liveHomework.value);
        }
        if (Array.isArray(answer)) {
          answer.forEach(function (value) {
            body.append("answer", value);
          });
        } else {
          body.append("answer", answer);
        }
        setItemStatus(item, "Saving…");
        setStatus(root, "saving draft…");
        var controller = window.AbortController ? new AbortController() : null;
        var timeout = controller && window.setTimeout(function () { controller.abort(); }, 15000);
        return fetch(url, {
          method: "POST",
          body: body,
          credentials: "same-origin",
          signal: controller ? controller.signal : undefined,
          headers: { "X-Requested-With": "fetch" },
        })
          .then(function (response) {
            return response.json().then(function (data) {
              return { status: response.status, data: data };
            });
          })
          .then(function (result) {
            if (unavailable && !unavailable.hidden) {
              return;
            }
            if (result.status === 200 && result.data.saved &&
                Number.isInteger(result.data.revision) && result.data.revision > revision) {
              revision = result.data.revision;
              acknowledged.set(item, serialized);
              var field = root.querySelector("input[name=revision]");
              if (field) {
                field.value = String(revision);
              }
              markAnswered(root, item, answer);
              savedStatus(item);
            } else if (unavailable && result.data.code === "live_draft_unavailable") {
              setItemStatus(item, "Not saved");
              stopLiveDraft();
            } else if (result.status === 401) {
              stopped = true;
              setItemStatus(item, "Not saved");
              setStatus(root, "sign in again to save");
              signedOut();
            } else if (result.status === 409) {
              stopped = true;
              setItemStatus(item, "Not saved");
              showFailure("The draft changed. Copy your unsaved answers before reloading.");
            } else {
              setItemStatus(item, (result.data && result.data.error) || "Not saved: try again");
              showFailure(result.data.error || "Try saving again before leaving this page.");
            }
          })
          .catch(function () {
            setItemStatus(item, "Not saved: check your connection");
            showFailure("Check your connection and try saving again before leaving this page.");
          })
          .finally(function () {
            if (timeout) {
              clearTimeout(timeout);
            }
          });
      }).finally(function () {
        pending -= 1;
      });
    }

    root.addEventListener("submit", function (event) {
      if (allowNativeSubmit) {
        nativeSubmit = true;
        return;
      }
      if (stopped || waitingToSubmit) {
        event.preventDefault();
        focusFailure();
        return;
      }
      // The form already includes the current inputs. Finish any request
      // that was sent before posting them with its acknowledged revision.
      timers.forEach(function (timer) { clearTimeout(timer); });
      if (!pending) {
        nativeSubmit = true;
        return;
      }
      event.preventDefault();
      var submitter = event.submitter;
      waitingToSubmit = true;
      queue.then(function () {
        window.setTimeout(function () {
          waitingToSubmit = false;
          if (stopped) {
            focusFailure();
            return;
          }
          allowNativeSubmit = true;
          root.requestSubmit(submitter || undefined);
          allowNativeSubmit = false;
        }, 0);
      });
    }, true);

    document.addEventListener("click", function (event) {
      var link = event.target.closest("a[data-step-pill], [data-testid=homework-rail-steps] a");
      if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey ||
          event.ctrlKey || event.shiftKey || event.altKey || (!pending && !hasUnsavedChanges())) {
        return;
      }
      event.preventDefault();
      if (stopped) {
        focusFailure();
        return;
      }
      if (finalFieldsAreDirty()) {
        showFailure("Save a draft or submit your homework before leaving Review.");
        focusFailure();
        return;
      }
      items.forEach(function (item) {
        clearTimeout(timers.get(item));
        if (pending || answerIsDirty(item)) {
          save(item);
        }
      });
      queue.then(function () {
        if (!hasUnsavedChanges()) {
          window.location.assign(link.href);
        } else {
          focusFailure();
        }
      });
    });

    window.addEventListener("beforeunload", function (event) {
      var browserCopy = root.querySelector("[data-homework-storage-ok]");
      if (!nativeSubmit && (!browserCopy || browserCopy.hidden) && (pending || hasUnsavedChanges())) {
        event.preventDefault();
        event.returnValue = "";
      }
    });
    window.addEventListener("pageshow", function () {
      nativeSubmit = false;
    });

    finalValues.forEach(function (_value, input) {
      input.addEventListener("input", function () {
        if (!stopped) {
          setStatus(root, "unsaved draft changes");
        }
      });
    });
    items.forEach(function (item) {
      item.addEventListener("change", function () {
        clearTimeout(timers.get(item));
        save(item);
      });
      item.addEventListener("input", function (event) {
        if (event.target.type === "radio" || event.target.type === "checkbox") {
          return;
        }
        if (!stopped) {
          setItemStatus(item, "Unsaved changes");
          setStatus(root, "unsaved draft changes");
        }
        clearTimeout(timers.get(item));
        timers.set(
          item,
          setTimeout(function () {
            save(item);
          }, 800)
        );
      });
    });
    if (hasUnsavedChanges()) {
      setStatus(root, "unsaved draft changes");
    }
    root.setAttribute("data-autosave-ready", "true");
  }

  document.querySelectorAll("[data-embedded-homework][data-draft-token]").forEach(setup);
})();
