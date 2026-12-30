(() => {
  const details = document.getElementById("export-details");
  const heading = document.getElementById("export-heading");
  const status = document.getElementById("export-status");
  const restore = document.getElementById("export-restore");
  const token = window.location.hash.slice(1);

  function expired() {
    details.hidden = true;
    heading.textContent = "Download link expired";
    status.textContent = "This link is no longer available.";
  }

  async function request(url) {
    const response = await fetch(url, {
      method: "POST",
      body: new URLSearchParams({ token }),
      credentials: "omit",
      redirect: "error",
    });
    if (response.status === 410) {
      expired();
      return null;
    }
    if (!response.ok) throw new Error("Export request failed");
    return response.json();
  }

  function showRestoreState(file) {
    restore.hidden = file.restore_requested;
    status.textContent = file.restore_requested ? "Restore request recorded." : "";
  }

  restore.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const file = await request(restore.action);
      if (file) showRestoreState(file);
    } catch {
      status.textContent = "The restore request could not be checked. Try again.";
    }
  });

  async function load() {
    status.textContent = "Checking your download link…";
    if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
      expired();
      return;
    }
    try {
      const file = await request(details.dataset.inspect);
      if (!file) return;
      document.getElementById("export-file").textContent =
        `${file.name} (${new Intl.NumberFormat().format(file.size)} bytes)`;
      details.querySelector('input[name="token"]').value = token;
      details.hidden = false;
      showRestoreState(file);
    } catch {
      status.textContent = "The download link could not be checked. Reload the page to try again.";
    }
  }

  load();
})();
