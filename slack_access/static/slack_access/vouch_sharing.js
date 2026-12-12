(function () {
  "use strict";

  function selectText(source) {
    if (typeof source.select === "function") {
      source.focus();
      source.select();
      return;
    }
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(source);
    selection.removeAllRanges();
    selection.addRange(range);
  }

  for (const region of document.querySelectorAll("[data-vouch-copy]")) {
    const source = region.querySelector("[data-copy-value]");
    const control = region.querySelector("template");
    const fallback = region.querySelector("[data-vouch-url-fallback]");
    if (fallback && typeof navigator.clipboard?.writeText !== "function") {
      continue;
    }
    const button = control.content.firstElementChild.cloneNode(true);
    const status = region.querySelector("[role=status]");
    const label = button.textContent;
    let reset;
    button.addEventListener("click", async function () {
      window.clearTimeout(reset);
      button.textContent = label;
      status.textContent = "";
      try {
        const text = source.value || Array.from(source.children, (line) => line.textContent).join("\n\n");
        await navigator.clipboard.writeText(text);
        button.textContent = "Copied";
        status.textContent = "Copied to clipboard.";
      } catch {
        if (fallback) {
          fallback.hidden = false;
        }
        selectText(source);
        button.textContent = "Copy manually";
        status.textContent = "Text selected. Copy it using your browser or keyboard.";
      }
      reset = window.setTimeout(function () {
        button.textContent = label;
      }, 2500);
    });
    control.replaceWith(button);
    if (fallback) {
      fallback.hidden = true;
    }
  }
})();
