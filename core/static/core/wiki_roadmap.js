(function () {
  "use strict";

  const roadmap = document.querySelector("[data-roadmap]");
  if (!roadmap) return;

  const key = "dtc.roadmap.v1." + roadmap.dataset.roadmap;
  const nodes = [...roadmap.querySelectorAll("[data-roadmap-node]")].map((element) => ({
    element,
    id: element.dataset.roadmapNode,
    check: element.querySelector("input"),
    next: element.querySelector("[data-roadmap-next]"),
    skipped: element.querySelector("[data-roadmap-skipped]"),
    prerequisite: element.hasAttribute("data-roadmap-prerequisite"),
    project: element.hasAttribute("data-roadmap-project"),
  }));
  const background = roadmap.querySelector("#roadmap-background");
  const progress = roadmap.querySelector("#roadmap-progress");
  const count = roadmap.querySelector("[data-roadmap-count]");
  const resume = roadmap.querySelector("[data-roadmap-continue]");
  const reset = document.querySelector("[data-roadmap-reset]");
  const milestones = new Set();

  function readProgress() {
    try {
      return JSON.parse(localStorage.getItem(key));
    } catch {
      return null;
    }
  }

  const stored = readProgress();
  const saved = stored && typeof stored === "object" ? stored : {};
  const done = new Set(nodes.filter((node) =>
    Array.isArray(saved.done) && saved.done.includes(node.id)
  ).map((node) => node.id));
  background.value = saved.background === "experienced" ? "experienced" : "new";
  let showContinue = saved === stored;

  function save({ reset = false } = {}) {
    try {
      if (reset) {
        localStorage.removeItem(key);
      } else {
        localStorage.setItem(key, JSON.stringify({ done: [...done], background: background.value }));
      }
    } catch {
      // If storage is unavailable, progress still works in this open page.
    }
  }

  function isSkipped(node) {
    return node.prerequisite && background.value === "experienced";
  }

  function render() {
    const active = nodes.filter((node) => !isSkipped(node));
    const completed = active.filter((node) => done.has(node.id)).length;
    const next = showContinue ? active.find((node) => !done.has(node.id)) : null;
    progress.max = active.length;
    progress.value = completed;
    count.textContent = completed + " of " + active.length + " done";
    resume.hidden = !next;
    if (next) resume.href = "#" + next.id;

    nodes.forEach((node) => {
      const skipped = isSkipped(node);
      node.element.classList.toggle("is-skipped", skipped);
      node.element.classList.toggle("is-next", node === next);
      node.skipped.hidden = !skipped;
      node.next.hidden = node !== next;
      node.check.checked = !skipped && done.has(node.id);
      node.check.disabled = skipped;
    });
  }

  function measure(name) {
    return window.dtcTrackRoadmapEvent?.(name);
  }

  function milestone(name, reached) {
    if (reached && !milestones.has(name) && measure(name)) {
      milestones.add(name);
    }
  }

  nodes.forEach((node) => {
    node.check.closest("label").hidden = false;
    node.check.addEventListener("change", () => {
      if (node.check.checked) done.add(node.id);
      else done.delete(node.id);

      showContinue = true;
      save();
      render();

      if (node.check.checked) {
        measure("roadmap_node_marked");
        milestone("roadmap_progress_started", true);
        milestone("roadmap_progress_past_half", progress.value * 2 > progress.max);
        milestone("roadmap_project_done", node.project);
        milestone("roadmap_progress_complete", progress.value === progress.max);
      }
    });
  });

  const registrationDestinations = new Map([
    ["/courses/de-zoomcamp", "roadmap_registration_click"],
    ["/courses/llm-zoomcamp", "roadmap_registration_click"],
    ["/courses/ai-buildcamp", "roadmap_buildcamp_click"],
    ["/alexey-grigorev/from-rag-to-agents", "roadmap_buildcamp_click"],
  ]);
  const article = roadmap.closest(".wiki-prose");
  article.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link || new URL(link.href).searchParams.get("utm_source") !== roadmap.dataset.roadmap) {
      return;
    }
    const name = registrationDestinations.get(link.pathname);
    if (name) measure(name);
  });

  background.addEventListener("change", () => {
    showContinue = true;
    save();
    render();
  });
  reset.querySelector("button").addEventListener("click", () => {
    done.clear();
    background.value = "new";
    showContinue = false;
    save({ reset: true });
    render();
    background.focus();
  });
  render();
  save();
  roadmap.querySelector("[data-roadmap-controls]").hidden = false;
  reset.hidden = false;
})();
