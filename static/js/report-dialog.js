(() => {
  const dialog = document.getElementById("reportDialog");
  if (!dialog || typeof dialog.showModal !== "function") return;
  const close = document.getElementById("reportDialogClose");
  const content = document.getElementById("reportDialogContent");
  const loading = document.getElementById("reportDialogLoading");
  const error = document.getElementById("reportDialogError");
  const errorText = error.querySelector("p");
  const retry = document.getElementById("reportDialogRetry");
  let endpoint;
  let opener;
  let controller;
  let submitting = false;
  let backdropDown = false;

  async function load() {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    content.replaceChildren();
    error.hidden = true;
    loading.hidden = false;
    const url = new URL(endpoint);
    url.searchParams.set("fragment", "1");
    try {
      const response = await fetch(url, { signal: request.signal });
      if (!response.ok || response.redirected) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      const fragment = doc.querySelector("[data-report-content]");
      const form = fragment?.querySelector("[data-report-form]");
      if (!form || form.elements.account_id?.value !== document.body.dataset.accountId) throw new Error();
      if (dialog.open && !request.signal.aborted) content.replaceChildren(fragment);
    } catch (_error) {
      if (dialog.open && !request.signal.aborted) {
        errorText.textContent = "Не удалось открыть форму жалобы.";
        error.hidden = false;
      }
    } finally {
      if (!request.signal.aborted) loading.hidden = true;
    }
  }

  function open(href, trigger) {
    const url = new URL(href, window.location.href);
    if (url.origin !== window.location.origin) return false;
    if (dialog.open) return true;
    endpoint = url;
    opener = trigger;
    dialog.showModal();
    void load();
    return true;
  }
  window.SovietgramReports = { open };
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-report-open][href]");
    if (!link || event.defaultPrevented || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (open(link.href, link)) event.preventDefault();
  });

  close.addEventListener("click", () => { if (!submitting) dialog.close(); });
  retry.addEventListener("click", () => void load());
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape") event.stopPropagation();
  });
  dialog.addEventListener("cancel", (event) => {
    if (submitting) event.preventDefault();
  });
  dialog.addEventListener("pointerdown", (event) => { backdropDown = event.target === dialog; });
  dialog.addEventListener("click", (event) => {
    if (backdropDown && event.target === dialog && !submitting) dialog.close();
    backdropDown = false;
  });
  dialog.addEventListener("close", () => {
    if (!dialog.open) {
      controller?.abort();
      const fallback = opener?.closest("#userProfileOverlay")?.querySelector("#userProfileMore")
        || document.getElementById("chatMenuButton");
      const target = opener?.getClientRects().length ? opener : fallback;
      target?.focus({ preventScroll: true });
    }
  });

  content.addEventListener("submit", async (event) => {
    const form = event.target.closest("form[data-report-form]");
    if (!form) return;
    event.preventDefault();
    if (submitting) return;
    const button = form.querySelector('button[type="submit"]');
    const message = form.querySelector("[data-report-error]");
    const body = new FormData(form);
    submitting = true;
    close.disabled = true;
    button.disabled = true;
    message.hidden = true;
    let failureMessage = "Не удалось отправить жалобу.";
    try {
      const response = await fetch(endpoint, {
        method: "POST",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body,
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok || !result.ok) {
        if (typeof result.error === "string" && result.error) failureMessage = result.error;
        throw new Error();
      }
      dialog.close();
      window.showToast?.(result.message || "Жалоба отправлена.");
    } catch (_error) {
      message.textContent = failureMessage;
      message.hidden = false;
    } finally {
      submitting = false;
      close.disabled = false;
      button.disabled = false;
    }
  });
})();
