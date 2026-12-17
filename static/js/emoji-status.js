(() => {
  const dialog = document.getElementById("emojiStatusDialog");
  if (!dialog || typeof dialog.showModal !== "function") return;
  const content = document.getElementById("emojiStatusDialogContent");
  const close = document.getElementById("emojiStatusDialogClose");
  const retry = document.getElementById("emojiStatusDialogRetry");
  const error = document.getElementById("emojiStatusDialogError");
  const errorText = document.getElementById("emojiStatusDialogErrorText");
  const loading = document.getElementById("emojiStatusDialogLoading");
  let endpoint;
  let controller;
  let saving = false;
  let backdropDown = false;

  async function load() {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    loading.hidden = false;
    error.hidden = true;
    retry.hidden = true;
    content.replaceChildren();
    const url = new URL(endpoint);
    url.searchParams.set("fragment", "1");
    try {
      const response = await fetch(url, { signal: request.signal });
      if (!response.ok || response.redirected) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      const form = doc.querySelector("form.emoji-status-form");
      if (!form || form.elements.account_id?.value !== document.body.dataset.accountId) throw new Error();
      if (!request.signal.aborted) content.replaceChildren(form);
    } catch (_error) {
      if (!request.signal.aborted) {
        errorText.textContent = "Не удалось загрузить список эмодзи.";
        error.hidden = false;
        retry.hidden = false;
      }
    } finally {
      if (!request.signal.aborted) loading.hidden = true;
    }
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-emoji-status-open][href]");
    if (!link || event.defaultPrevented || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    const url = new URL(link.href);
    if (url.origin !== window.location.origin) return;
    event.preventDefault();
    if (dialog.open) return;
    endpoint = url;
    dialog.showModal();
    void load();
  });
  retry.addEventListener("click", () => void load());
  close.addEventListener("click", () => { if (!saving) dialog.close(); });
  dialog.addEventListener("close", () => { if (!dialog.open) controller?.abort(); });
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape") event.stopPropagation();
  });
  dialog.addEventListener("cancel", (event) => {
    if (saving) event.preventDefault();
  });
  dialog.addEventListener("pointerdown", (event) => { backdropDown = event.target === dialog; });
  dialog.addEventListener("click", (event) => {
    if (backdropDown && event.target === dialog && !saving) dialog.close();
    backdropDown = false;
  });
  content.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (saving) return;
    const form = event.target;
    const button = form.querySelector('button[type="submit"]');
    const message = form.querySelector(".emoji-status-form__error");
    const body = new FormData(form);
    saving = true;
    close.disabled = true;
    button.disabled = true;
    message.hidden = true;
    try {
      const response = await fetch(endpoint, {
        method: "POST",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body,
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok || !result.ok) {
        message.textContent = result.error || "Не удалось сохранить статус.";
        message.hidden = false;
        return;
      }
      document.dispatchEvent(new CustomEvent("sovietgram:emoji-status-saved", { detail: result.emoji_status }));
      dialog.close();
    } catch (_error) {
      message.textContent = "Не удалось сохранить статус.";
      message.hidden = false;
    } finally {
      saving = false;
      close.disabled = false;
      button.disabled = false;
    }
  });
})();
