(() => {
  const dialog = document.getElementById("accountSecurityDialog");
  if (!dialog?.showModal || !window.fetch || !window.AbortController) return;
  const content = dialog.querySelector("[data-account-security-body]");
  const status = dialog.querySelector("[data-account-security-status]");
  const close = dialog.querySelector("[data-account-security-close]");
  const account = document.body.dataset.accountId;
  const routes = {
    email: {path: dialog.dataset.emailUrl, label: "Электронная почта"},
    factor: {path: dialog.dataset.factorUrl, label: "Двухфакторная аутентификация"},
  };
  let request;
  let kind;
  let trigger;
  let saving = false;

  function message(text) {
    status.textContent = text;
    status.hidden = !text;
  }

  async function load(data = null) {
    request?.abort();
    request = new AbortController();
    const signal = request.signal;
    saving = Boolean(data);
    close.disabled = saving;
    content.setAttribute("aria-busy", "true");
    message(data ? "Сохраняем…" : "Загрузка…");
    const route = routes[kind];
    try {
      const response = await fetch(route.path, {
        method: data ? "POST" : "GET",
        body: data,
        credentials: "same-origin",
        cache: "no-store",
        signal,
      });
      const url = new URL(response.url);
      if (url.origin !== window.location.origin || url.pathname !== route.path) {
        content.replaceChildren();
        message("Сеанс изменился. Откройте настройки заново.");
        return;
      }
      if (!response.ok && response.status !== 400 && response.status !== 409) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      if (signal.aborted) return;
      if (doc.body.dataset.accountId !== account || response.status === 409) {
        content.replaceChildren();
        message("Аккаунт изменился. Обновите страницу.");
        return;
      }
      const updated = doc.querySelector(`[data-account-security-content="${kind}"]`);
      if (!updated) throw new Error();
      const flash = doc.querySelector(".flash-stack");
      content.replaceChildren();
      if (flash) {
        for (const notice of flash.querySelectorAll(".flash")) {
          const note = document.createElement("p");
          note.className = "form-alert";
          note.setAttribute("role", "status");
          note.textContent = notice.textContent;
          content.append(note);
        }
      }
      content.append(updated);
      if (kind === "factor") {
        const label = updated.dataset.factorEnabled === "true" ? "Включена" : "Выключена";
        for (const element of document.querySelectorAll("[data-account-security-factor-label]")) {
          element.textContent = label;
        }
      }
      dialog.scrollTop = 0;
      message("");
      const heading = updated.querySelector("[role='alert']") || updated.querySelector("h2") || updated.querySelector("h1");
      if (heading) {
        heading.tabIndex = -1;
        heading.focus({preventScroll: true});
      }
    } catch {
      if (!signal.aborted) message(data
        ? "Не удалось получить ответ сервера. Откройте настройки заново, чтобы проверить результат."
        : "Не удалось загрузить настройки. Попробуйте открыть их ещё раз.");
    } finally {
      if (!signal.aborted) {
        content.removeAttribute("aria-busy");
        close.disabled = false;
        saving = false;
      }
    }
  }

  document.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest("a[data-account-security-open]");
    const next = link?.dataset.accountSecurityOpen;
    if (!link || !(next === "email" || next === "factor")) return;
    const destination = new URL(link.href);
    if (destination.origin !== window.location.origin || destination.pathname !== routes[next].path) return;
    event.preventDefault();
    if (dialog.open) return;
    trigger = link;
    kind = next;
    dialog.setAttribute("aria-label", routes[kind].label);
    dialog.showModal();
    void load();
  });

  content.addEventListener("submit", event => {
    event.preventDefault();
    if (saving || event.target.method !== "post") return;
    const form = event.target;
    const data = new FormData(form);
    const submitter = event.submitter;
    if (submitter?.name) data.append(submitter.name, submitter.value);
    if (String(data.get("account_id")) !== account) {
      message("Аккаунт изменился. Обновите страницу.");
      return;
    }
    for (const field of form.querySelectorAll('input[type="password"], input[name="otp"]')) field.value = "";
    void load(data);
  });
  content.addEventListener("click", event => {
    if (event.target.closest("[data-account-security-done]")) {
      event.preventDefault();
      if (!saving) dialog.close();
    }
  });
  close.addEventListener("click", () => { if (!saving) dialog.close(); });
  dialog.addEventListener("keydown", event => { if (event.key === "Escape") event.stopPropagation(); });
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    request?.abort();
    content.replaceChildren();
    content.removeAttribute("aria-busy");
    message("");
    trigger?.focus();
    trigger = null;
  });
})();
