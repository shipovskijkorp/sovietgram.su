(() => {
  const section = document.getElementById("account-security");
  if (!section || !window.fetch || !window.AbortController || !window.history.pushState) return;

  const tabs = Array.from(section.querySelectorAll(".platform-security-tabs a"));
  const error = section.querySelector("[data-security-history-error]");
  const resetForms = document.querySelectorAll("#account-security-reset form");
  const accountPath = window.location.pathname;
  let events = section.querySelector("[data-security-events]");
  let pending;
  let shownQuery = window.location.search;

  async function show(url, push) {
    pending?.abort();
    pending = null;
    error.hidden = true;
    if (url.search === shownQuery) {
      events.removeAttribute("aria-busy");
      return;
    }
    const controller = new AbortController();
    pending = controller;
    events.setAttribute("aria-busy", "true");
    const focusWasInEvents = events.contains(document.activeElement);
    try {
      const response = await fetch(url.pathname + url.search, {
        headers: {"X-Account-Security": "events"},
        credentials: "same-origin",
        cache: "no-store",
        signal: controller.signal,
      });
      if (!response.ok || response.redirected) throw new Error("History not available");
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      const replacement = doc.querySelector("[data-security-events]");
      const active = replacement && tabs.find(link => new URL(link.href).searchParams.get("section")
        === replacement.dataset.securityEvents);
      if (!active) throw new Error("Missing history section");
      if (controller.signal.aborted) return;

      if (push) window.history.pushState(window.history.state, "", url);
      shownQuery = url.search;
      for (const link of tabs) {
        if (link === active) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
      }
      for (const form of resetForms) {
        const action = new URL(form.getAttribute("action"), document.baseURI);
        action.searchParams.set("section", replacement.dataset.securityEvents);
        form.setAttribute("action", action.pathname + action.search + action.hash);
      }
      const moveFocus = focusWasInEvents && events.contains(document.activeElement);
      events.replaceWith(replacement);
      events = replacement;
      if (moveFocus) {
        events.tabIndex = -1;
        events.focus({preventScroll: true});
      }
    } catch {
      if (controller.signal.aborted) return;
      error.hidden = false;
      error.textContent = "Не удалось загрузить историю. Попробуйте ещё раз или обновите страницу.";
    } finally {
      if (pending === controller) {
        events.removeAttribute("aria-busy");
        pending = null;
      }
    }
  }

  section.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest(".platform-security-tabs a, .platform-pagination a");
    if (!link || link.target || link.hasAttribute("download")) return;
    const url = new URL(link.href);
    if (url.origin !== window.location.origin || url.pathname !== accountPath) return;
    event.preventDefault();
    void show(url, url.search !== window.location.search);
  });

  window.addEventListener("popstate", () => {
    if (window.location.pathname === accountPath) void show(new URL(window.location.href), false);
  });
})();
