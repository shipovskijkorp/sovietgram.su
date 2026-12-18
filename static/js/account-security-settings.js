(() => {
  const root = document.getElementById("telegramSettings");
  if (!root || !window.fetch || !window.AbortController) return;
  const screens = new Map(Array.from(root.querySelectorAll("[data-account-security-screen]"),
    screen => [screen.dataset.settingsScreen, screen]));
  const account = document.body.dataset.accountId;
  let active;
  let request;

  function setMessage(status, text, isError = false) {
    status.textContent = text;
    status.hidden = !text;
    status.classList.toggle("tg-settings-password-error", isError);
  }

  function renderContent(template) {
    const intro = template.querySelector(".auth-heading");
    const description = intro?.querySelector("p:not(.eyebrow)");
    if (description) template.insertBefore(description, intro);
    intro?.remove();
    for (const paragraph of template.querySelectorAll(":scope > p")) {
      paragraph.classList.add("tg-settings-about");
    }
    for (const alert of template.querySelectorAll(".form-alert")) {
      alert.classList.replace("form-alert", "tg-settings-password-error");
      alert.setAttribute("role", "alert");
    }
    for (const label of template.querySelectorAll("label.field")) {
      label.classList.replace("field", "tg-settings-password-field");
    }
    for (const form of template.querySelectorAll("form.auth-form")) {
      form.classList.replace("auth-form", "tg-settings-password-form");
      const actions = template.ownerDocument.createElement("div");
      actions.className = "tg-settings-password-actions tg-settings-security-actions";
      for (const button of form.querySelectorAll("button[type='submit']")) {
        button.classList.remove("primary-button");
        if (button.value === "disable") button.classList.add("tg-settings-security-danger");
        actions.append(button);
      }
      form.append(actions);
    }
    const done = template.querySelector("[data-account-security-done]");
    if (done) {
      const button = template.ownerDocument.createElement("button");
      button.type = "button";
      button.dataset.accountSecurityDone = "";
      button.textContent = done.textContent;
      const actions = template.ownerDocument.createElement("div");
      actions.className = "tg-settings-password-actions";
      actions.append(button);
      done.replaceWith(actions);
    }
  }

  async function load(screen, data = null) {
    request?.abort();
    request = new AbortController();
    const signal = request.signal;
    const status = screen.querySelector("[data-account-security-status]");
    const content = screen.querySelector("[data-account-security-body]");
    const endpoint = screen.dataset.endpoint;
    if (data) root.dataset.accountSecurityBusy = "true";
    content.setAttribute("aria-busy", "true");
    setMessage(status, data ? "Сохраняем…" : "Загрузка…");
    try {
      const response = await fetch(endpoint, {
        method: data ? "POST" : "GET",
        body: data,
        credentials: "same-origin",
        cache: "no-store",
        signal,
      });
      const url = new URL(response.url);
      if (signal.aborted) return;
      if (url.origin !== window.location.origin || url.pathname !== endpoint) {
        content.replaceChildren();
        setMessage(status, "Сеанс изменился. Откройте настройки заново.", true);
        return;
      }
      if (!response.ok && response.status !== 400 && response.status !== 409) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      if (signal.aborted) return;
      if (doc.body.dataset.accountId !== account || response.status === 409) {
        content.replaceChildren();
        setMessage(status, "Аккаунт изменился. Обновите страницу.", true);
        return;
      }
      const updated = doc.querySelector(`[data-account-security-content="${screen.dataset.accountSecurityScreen}"]`);
      if (!updated) throw new Error();
      renderContent(updated);
      content.replaceChildren(updated);
      if (screen.dataset.accountSecurityScreen === "factor") {
        const label = updated.dataset.factorEnabled === "true" ? "Включена" : "Выключена";
        for (const element of root.querySelectorAll("[data-account-security-factor-label]")) {
          element.textContent = label;
        }
      }
      setMessage(status, doc.querySelector(".flash-stack .flash")?.textContent?.trim() || "");
      if (data) {
        const target = updated.querySelector("[role='alert'], h2") || status;
        if (!target.hidden) {
          target.tabIndex = -1;
          target.focus();
        }
      }
    } catch {
      if (!signal.aborted) setMessage(status, data
        ? "Не удалось получить ответ сервера. Откройте настройки заново, чтобы проверить результат."
        : "Не удалось загрузить настройки. Попробуйте открыть их ещё раз.", true);
    } finally {
      if (!signal.aborted) {
        content.removeAttribute("aria-busy");
        delete root.dataset.accountSecurityBusy;
      }
    }
  }

  root.addEventListener("settings:screen", event => {
    const screen = screens.get(event.detail);
    if (active === screen) return;
    request?.abort();
    delete root.dataset.accountSecurityBusy;
    if (active) {
      const content = active.querySelector("[data-account-security-body]");
      content.replaceChildren();
      content.removeAttribute("aria-busy");
    }
    active = screen;
    if (screen) void load(screen);
  });

  for (const screen of screens.values()) {
    screen.addEventListener("submit", event => {
      event.preventDefault();
      if (active !== screen || root.dataset.accountSecurityBusy || event.target.method !== "post") return;
      const form = event.target;
      const data = new FormData(form);
      const submitter = event.submitter;
      if (submitter?.name) data.append(submitter.name, submitter.value);
      if (String(data.get("account_id")) !== account) return;
      for (const field of form.querySelectorAll('input[type="password"], input[name="otp"]')) field.value = "";
      void load(screen, data);
    });
    screen.addEventListener("click", event => {
      if (event.target.closest("[data-account-security-done]")) root.querySelector("#settingsSectionBack")?.click();
    });
  }
})();
