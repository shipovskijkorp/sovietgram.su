(() => {
  const dialog = document.getElementById("communityDirectoryDialog");
  const entry = document.getElementById("communityDirectoryEntry");
  if (!entry || !dialog || typeof dialog.showModal !== "function") return;
  const form = dialog.querySelector(".directory-filters");
  const close = document.getElementById("communityDirectoryClose");
  const results = document.getElementById("communityDirectoryResults");
  const scroller = document.getElementById("communityDirectoryScroll");
  const loading = document.getElementById("communityDirectoryLoading");
  const error = document.getElementById("communityDirectoryError");
  const retry = document.getElementById("communityDirectoryRetry");
  const accountId = document.body.dataset.accountId;
  let controller;
  let lastUrl;
  let closing = false;
  let backdropDown = false;

  function plainClick(event) {
    return event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
  }

  function filterUrl() {
    const url = new URL(form.action);
    url.search = new URLSearchParams(new FormData(form));
    return url;
  }

  async function load(url, focusResults = false) {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    lastUrl = url;
    const endpoint = new URL(url);
    endpoint.searchParams.set("fragment", "1");
    loading.hidden = false;
    error.hidden = true;
    results.inert = true;
    results.setAttribute("aria-busy", "true");
    scroller.scrollTop = 0;
    try {
      const response = await fetch(endpoint, { signal: request.signal });
      if (!response.ok || response.redirected) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      const content = doc.querySelector("[data-directory-results]");
      if (!content || content.dataset.accountId !== accountId) throw new Error();
      if (request.signal.aborted) return;
      results.replaceChildren(content);
      if (focusResults) {
        results.inert = false;
        results.tabIndex = -1;
        results.focus({ preventScroll: true });
      }
    } catch (_error) {
      if (!request.signal.aborted) {
        results.replaceChildren();
        error.hidden = false;
        if (focusResults) retry.focus();
      }
    } finally {
      if (!request.signal.aborted) {
        results.inert = false;
        results.removeAttribute("aria-busy");
        loading.hidden = true;
      }
    }
  }

  function open(fromHistory = false) {
    if (dialog.open) return;
    if (typeof setProfileMenu === "function") setProfileMenu(false);
    if (!fromHistory && !history.state?.sovietgramDirectory) {
      history.pushState({ ...(history.state || {}), sovietgramDirectory: true }, "");
    }
    closing = false;
    dialog.showModal();
    void load(fromHistory && lastUrl ? lastUrl : filterUrl());
  }

  function finish() {
    if (!dialog.open) return;
    controller?.abort();
    dialog.close();
    document.getElementById("profileMenuButton")?.focus({ preventScroll: true });
  }

  function requestClose() {
    if (closing) return;
    closing = true;
    if (history.state?.sovietgramDirectory) history.back();
    else finish();
  }

  entry.addEventListener("click", (event) => {
    if (!plainClick(event)) return;
    event.preventDefault();
    open();
  });
  window.addEventListener("popstate", (event) => {
    if (event.state?.sovietgramDirectory) open(true);
    else finish();
  });
  close.addEventListener("click", requestClose);
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    requestClose();
  });
  dialog.addEventListener("pointerdown", (event) => { backdropDown = event.target === dialog; });
  dialog.addEventListener("click", (event) => {
    if (backdropDown && event.target === dialog) requestClose();
    backdropDown = false;
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    void load(filterUrl());
  });
  results.addEventListener("click", (event) => {
    const pageLink = event.target.closest("a[data-directory-page]");
    if (!pageLink || !plainClick(event)) return;
    event.preventDefault();
    void load(new URL(pageLink.href), true);
  });
  retry.addEventListener("click", () => void load(lastUrl || filterUrl(), true));
})();
