document.querySelectorAll("[data-slack-attribution]").forEach((group) => {
  const other = group.querySelector('input[value="other"]');
  const field = group.querySelector("[data-attribution-other]");
  const input = field.querySelector("input");

  function updateOther() {
    field.hidden = !other.checked;
    input.disabled = !other.checked;
  }

  group.addEventListener("change", updateOther);
  updateOther();
});
