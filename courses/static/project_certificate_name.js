document.querySelectorAll("[data-project-certificate]").forEach((section) => {
  const name = section.querySelector('input[autocomplete="name"]');
  const confirmation = section.querySelector('input[name="confirmed_leaderboard_name"]');
  if (!name || !confirmation) return;

  const checkbox = section.querySelector('input[type="checkbox"]');
  name.addEventListener("input", () => {
    checkbox.checked = false;
  });

  name.form.addEventListener("submit", (event) => {
    confirmation.value = "";
    if (event.submitter?.matches("[data-project-remove]")) return;
    const enteredName = name.value.trim();
    if (!enteredName || enteredName !== section.dataset.leaderboardName) return;

    if (window.confirm(
      "Are you absolutely sure you want the generated name on your certificate? You will not be able to change it later."
    )) {
      confirmation.value = enteredName;
    } else {
      event.preventDefault();
      name.focus();
    }
  });
});
