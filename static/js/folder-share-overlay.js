(() => {
  const dialog = document.getElementById("folderShareDialog");
  if (!dialog || typeof dialog.showModal !== "function" || !window.fetch) return;

  const title = document.getElementById("folderShareDialogTitle");
  const content = dialog.querySelector("[data-folder-share-content]");
  const closeButton = dialog.querySelector("[data-folder-share-close]");
  const loading = dialog.querySelector("[data-folder-share-loading]");
  const error = dialog.querySelector("[data-folder-share-error]");
  const fallback = dialog.querySelector("[data-folder-share-fallback]");
  const manage = new URL(dialog.dataset.managePath, location.origin).pathname.split("/");
  const updates = new URL(dialog.dataset.updatesPath, location.origin).pathname.split("/");
  let current = null, controller = null, writing = false;

  function parse(raw) {
    try {
      const url = new URL(raw, location.origin);
      const parts = url.pathname.split("/");
      if (url.origin !== location.origin || url.username || url.password) return null;
      const matches = pattern => parts.length === pattern.length
        && parts.every((part, i) => pattern[i] === "0" ? /^[1-9]\d*$/.test(part) : part === pattern[i]);
      if (matches(manage)) return {url, kind: "manage"};
      if (matches(updates)) return {url, kind: "updates"};
    } catch (_error) { /* allow the caller to navigate normally */ }
    return null;
  }

  function announce(path = "") {
    document.dispatchEvent(new CustomEvent("sovietgram:folder-share-changed", {
      detail: {url: current.url.href, updatedFolderUrl: path}
    }));
  }

  function setWriting(value) {
    writing = value;
    closeButton.disabled = value;
    dialog.toggleAttribute("aria-busy", value);
    content.inert = value;
  }

  async function load(target, form = null) {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    if (form) setWriting(true);
    else content.replaceChildren();
    loading.hidden = false;
    error.hidden = true;
    fallback.href = target.url.href;

    try {
      const headers = {
        "X-Folder-Share-Dialog": "1",
        "X-Folder-Share-Account": dialog.dataset.accountId
      };
      const response = await fetch(target.url, {
        credentials: "same-origin", mode: "same-origin", signal: request.signal, headers,
        ...(form ? {method: "POST", body: form} : {})
      });
      if (request.signal.aborted || !dialog.open) return;
      const kind = response.headers.get("X-Folder-Share-Dialog");
      if (kind === "complete" && form && target.kind === "updates" && response.ok) {
        const data = await response.json();
        if (request.signal.aborted || !dialog.open) return;
        const folder = new URL(data.folder_url, location.origin);
        if (folder.origin !== location.origin) throw new Error("Unexpected folder URL");
        announce(folder.pathname + folder.search);
        setWriting(false);
        dialog.close();
        return;
      }
      const result = parse(response.url);
      if (kind !== "fragment" || !result || result.kind !== target.kind ||
          result.url.pathname !== target.url.pathname) throw new Error("Unexpected folder response");
      const body = await response.text();
      if (request.signal.aborted || !dialog.open) return;
      current = result;
      fallback.href = current.url.href;
      // The endpoint responds with a Django-escaped, header-marked same-origin partial, never a full page.
      content.innerHTML = body;
      window.SovietgramFolderShareControls?.bind(content);
      setWriting(false);
      if (form && response.ok) announce();
      content.querySelector("[role='alert']")?.setAttribute("tabindex", "-1");
      (content.querySelector("[role='alert']") || title).focus();
    } catch (problem) {
      if (!request.signal.aborted) {
        error.hidden = false;
        fallback.focus();
      }
    } finally {
      if (controller === request) {
        loading.hidden = true;
        setWriting(false);
      }
    }
  }

  function open(raw) {
    const target = parse(raw);
    if (!target || writing) return false;
    current = target;
    title.textContent = target.kind === "manage" ? "Ссылки на папку" : "Новые чаты";
    if (!dialog.open) dialog.showModal();
    title.focus();
    load(target);
    return true;
  }

  dialog.addEventListener("click", event => {
    if (event.target === dialog) {
      const bounds = dialog.getBoundingClientRect();
      if (!writing && (event.clientX < bounds.left || event.clientX > bounds.right ||
          event.clientY < bounds.top || event.clientY > bounds.bottom)) dialog.close();
      return;
    }
    const link = event.target.closest("a[data-folder-share-nav]");
    if (link && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && open(link.href)) event.preventDefault();
  });
  dialog.addEventListener("submit", event => {
    if (!current || event.target.method.toLowerCase() !== "post") return;
    event.preventDefault();
    if (writing) return;
    const form = new FormData(event.target);
    if (event.submitter?.name) form.append(event.submitter.name, event.submitter.value);
    load(current, form);
  });
  closeButton.addEventListener("click", () => { if (!writing) dialog.close(); });
  dialog.addEventListener("cancel", event => { if (writing) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    controller?.abort();
    controller = null;
    content.replaceChildren();
    setWriting(false);
    const url = current?.url?.href || "";
    current = null;
    document.dispatchEvent(new CustomEvent("sovietgram:folder-share-closed", {detail: {url}}));
  });
  window.SovietgramFolderShare = {open};
})();
