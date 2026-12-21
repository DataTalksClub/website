/* Keep the same action ID if the browser retries the share redirect. */
for (const link of document.querySelectorAll("#wrapped-share-x, #wrapped-share-linkedin")) {
  const markAction = () => {
    if (typeof crypto.randomUUID !== "function") return;
    const url = new URL(link.href);
    url.searchParams.set("action", crypto.randomUUID());
    link.href = url.href;
  };

  link.addEventListener("click", markAction);
  link.addEventListener("auxclick", (event) => {
    if (event.button === 1) markAction();
  });
  link.addEventListener("contextmenu", markAction);
}
