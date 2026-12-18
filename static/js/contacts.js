(() => {
  const form = document.getElementById("contactsSearch");
  if (!form) return;
  const dialog = document.getElementById("contactsDialog");
  const input = document.getElementById("peopleSearchInput");
  const results = document.getElementById("contactsResults");
  const filters = document.getElementById("contactsFilters");
  const scroll = document.getElementById("contactsScroll");
  const clear = document.getElementById("contactsClear");
  const error = document.getElementById("contactsError");
  const loading = document.getElementById("contactsLoading");
  const notice = document.getElementById("contactsNotice");
  const close = document.getElementById("contactsClose");
  const accountId = document.body.dataset.accountId;
  let timer;
  let controller;
  let profileRequest;
  let active = !dialog;
  let selectedFilter = "all";
  let profileVisible = false;
  let restoreFocus;
  let refreshNeeded = false;
  let generation = 0;
  let actionPending = false;
  let closing = false;

  function showNotice(message = "") {
    notice.textContent = message;
    notice.hidden = !message;
  }

  function renderFilters(query) {
    filters.hidden = Boolean(query);
    for (const button of filters.querySelectorAll("[data-contacts-filter]")) {
      button.setAttribute("aria-pressed", String(button.dataset.contactsFilter === selectedFilter));
    }
    for (const section of results.querySelectorAll("[data-contacts-section]")) {
      section.hidden = !query && section.dataset.contactsSection !== selectedFilter;
    }
    if (!query) {
      for (const badge of filters.querySelectorAll("[data-contacts-count]")) {
        const count = results.querySelectorAll(`[data-contacts-section="${badge.dataset.contactsCount}"] li`).length;
        badge.textContent = String(count);
        badge.hidden = count === 0;
      }
    }
  }

  filters.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-contacts-filter]");
    if (!button) return;
    selectedFilter = button.dataset.contactsFilter;
    showNotice();
    renderFilters(input.value.trim());
    scroll.scrollTop = 0;
  });

  function cancelSearch() {
    window.clearTimeout(timer);
    controller?.abort();
  }

  function queueSearch({ immediate = false, focus, preserveScroll = false } = {}) {
    cancelSearch();
    const query = input.value.trim();
    const offset = scroll.scrollTop;
    clear.hidden = !query;
    if (query) filters.hidden = true;
    error.hidden = true;
    results.inert = true;
    loading.hidden = !results.hidden && results.childElementCount > 0;
    results.setAttribute("aria-busy", "true");
    const search = new AbortController();
    controller = search;
    timer = window.setTimeout(async () => {
      const url = new URL(form.action);
      url.searchParams.set("q", query);
      url.searchParams.set("fragment", "1");
      try {
        const response = await fetch(url, { signal: search.signal });
        if (!response.ok || response.redirected) throw new Error();
        const doc = new DOMParser().parseFromString(await response.text(), "text/html");
        const list = doc.querySelector("[data-contacts-results]");
        if (!list || list.dataset.accountId !== accountId) throw new Error();
        if (search.signal.aborted) return;
        results.replaceChildren(list);
        renderFilters(query);
        results.hidden = false;
        scroll.scrollTop = preserveScroll ? offset : 0;
        focus?.();
      } catch (_error) {
        if (!search.signal.aborted) {
          results.hidden = true;
          error.hidden = false;
        }
      } finally {
        if (!search.signal.aborted) {
          loading.hidden = true;
          results.inert = false;
          results.removeAttribute("aria-busy");
        }
      }
    }, query && !immediate ? 180 : 0);
  }

  function clearSearch() {
    input.value = "";
    showNotice();
    input.focus();
    queueSearch({ immediate: true });
  }

  function plainClick(event) {
    return event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
  }

  input.addEventListener("input", () => {
    showNotice();
    queueSearch();
  });
  document.addEventListener("sovietgram:contacts-changed", () => {
    if (profileVisible) refreshNeeded = true;
    else if (!dialog || active) queueSearch({ immediate: true, preserveScroll: true });
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" && !results.inert) {
      const first = results.querySelector("section:not([hidden]) .contact-list-row__identity:is(a, button)") ||
        Array.from(results.querySelectorAll(".contact-list-row__identity:is(a, button)")).find(item => !item.closest("[hidden]"));
      if (first) {
        event.preventDefault();
        first.focus();
      }
    }
    if (event.key === "Escape" && input.value) {
      event.preventDefault();
      event.stopPropagation();
      clearSearch();
    }
  });
  clear.addEventListener("click", (event) => {
    if (!plainClick(event)) return;
    event.preventDefault();
    clearSearch();
  });
  document.getElementById("contactsRetry").addEventListener("click", () => {
    input.focus();
    queueSearch({ immediate: true });
  });
  document.getElementById("contactsAdd").addEventListener("click", (event) => {
    if (!plainClick(event)) return;
    event.preventDefault();
    input.focus();
    input.select();
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    queueSearch({ immediate: true });
  });
  renderFilters(input.value.trim());

  const actionNotices = {
    send: "Заявка отправлена.",
    accept: "Пользователь добавлен в товарищи.",
    decline: "Заявка отклонена.",
    cancel: "Заявка отменена.",
    remove: "Пользователь удалён из товарищей.",
  };
  results.addEventListener("submit", async (event) => {
    const action = event.target.closest("form[data-comrade-action]");
    if (!action) return;
    event.preventDefault();
    if (actionPending) return;
    const type = action.dataset.comradeAction;
    if (type === "remove" && !window.confirm("Удалить пользователя из товарищей?")) return;
    actionPending = true;
    const run = generation;
    const button = action.querySelector("button");
    button.disabled = true;
    try {
      const response = await fetch(action.action, {
        method: "POST",
        body: new FormData(action),
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || response.redirected || !payload.ok) {
        throw new Error(payload.error || "Не удалось выполнить действие. Попробуйте ещё раз.");
      }
      void window.SovietgramSidebar?.refresh?.();
      if (run !== generation) {
        if (active && dialog?.open) queueSearch({ immediate: true, preserveScroll: true });
        return;
      }
      showNotice(payload.message || actionNotices[type]);
      if (input.value.trim()) input.focus();
      else filters.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
      queueSearch({ immediate: true, preserveScroll: true });
    } catch (error) {
      if (run === generation) {
        showNotice(error.message);
        button.disabled = false;
        if (button.isConnected) button.focus({ preventScroll: true });
      }
    } finally {
      actionPending = false;
      button.disabled = false;
    }
  });

  if (!dialog || typeof dialog.showModal !== "function") return;

  function openContacts(trigger, { fromHistory = false, focusSearch = false } = {}) {
    if (active) return;
    active = true;
    generation += 1;
    restoreFocus = trigger;
    if (typeof setProfileMenu === "function") setProfileMenu(false);
    if (!fromHistory && !history.state?.sovietgramContacts) {
      history.pushState({ ...(history.state || {}), sovietgramContacts: true }, "");
    }
    input.value = "";
    selectedFilter = "all";
    showNotice();
    results.replaceChildren();
    renderFilters("");
    dialog.showModal();
    if (focusSearch) input.focus();
    queueSearch({ immediate: true });
  }

  function finish() {
    if (!active) return;
    active = false;
    closing = false;
    generation += 1;
    cancelSearch();
    profileRequest?.abort();
    if (dialog.open) dialog.close();
    if (profileVisible) void window.SovietgramContactsProfile?.close();
    profileVisible = false;
    refreshNeeded = false;
    restoreFocus?.focus({ preventScroll: true });
  }

  function requestClose() {
    if (closing) return;
    closing = true;
    if (history.state?.sovietgramContacts) history.back();
    else finish();
  }

  window.SovietgramContacts = { open: openContacts };
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-contacts-open]");
    if (!link || !plainClick(event) || event.defaultPrevented) return;
    event.preventDefault();
    openContacts(link.id === "contactsDrawerEntry" ? document.getElementById("profileMenuButton") : link, {
      focusSearch: new URL(link.href).searchParams.get("focus") === "search",
    });
  });
  window.addEventListener("popstate", (event) => {
    if (event.state?.sovietgramContacts) {
      openContacts(document.getElementById("profileMenuButton"), { fromHistory: true });
    } else finish();
  });
  close.addEventListener("click", requestClose);
  dialog.addEventListener("cancel", (event) => {
    event.preventDefault();
    requestClose();
  });
  let backdropDown = false;
  dialog.addEventListener("pointerdown", (event) => {
    backdropDown = event.target === dialog;
  });
  dialog.addEventListener("click", (event) => {
    if (backdropDown && event.target === dialog) requestClose();
    backdropDown = false;
  });

  results.addEventListener("click", async (event) => {
    const link = event.target.closest("a[data-user-profile]");
    if (!link || !plainClick(event) || !window.SovietgramContactsProfile) return;
    event.preventDefault();
    profileRequest?.abort();
    const request = new AbortController();
    profileRequest = request;
    showNotice();
    const result = await window.SovietgramContactsProfile.open(link.href, {
      signal: request.signal,
      beforeShow() {
        if (!active || !dialog.open) return false;
        profileVisible = true;
        dialog.close();
        return true;
      },
      onClose() {
        profileVisible = false;
        if (!active) return;
        dialog.showModal();
        if (refreshNeeded) {
          refreshNeeded = false;
          queueSearch({ immediate: true, preserveScroll: true, focus: () => input.focus() });
        } else if (link.isConnected) link.focus({ preventScroll: true });
      },
    });
    if (!result && active && !request.signal.aborted) showNotice("Не удалось открыть профиль.");
  });
})();
