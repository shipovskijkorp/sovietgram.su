(() => {
  const root = document.getElementById("telegramSettings");
  if (!root) return;

  const endpoint = root.dataset.settingsUrl || "/settings/";
  const searchEndpoint = root.dataset.userSearchUrl || "";
  const csrfToken = root.querySelector("#settingsAjaxForm [name='csrfmiddlewaretoken']")?.value || "";
  const scroll = document.getElementById("settingsScroll");
  const topbar = document.getElementById("settingsTopbar");
  const title = document.getElementById("settingsTopbarTitle");
  const backButton = document.getElementById("settingsSectionBack");
  const menuButton = document.getElementById("settingsMenuButton");
  const menu = document.getElementById("settingsMenu");
  const status = document.getElementById("settingsStatus");
  const themeMeta = document.querySelector('meta[name="theme-color"]');
  const screens = [...root.querySelectorAll("[data-settings-screen]")];
  const passwordForm = document.getElementById("settingsPasswordForm");
  const passwordError = document.getElementById("settingsPasswordError");

  const parseJsonScript = (id, fallback) => {
    const node = document.getElementById(id);
    if (!node) return fallback;
    try {
      return JSON.parse(node.textContent || "");
    } catch (_error) {
      return fallback;
    }
  };

  let privacyRules = parseJsonScript("settingsPrivacyData", {});
  let blockedUsers = parseJsonScript("settingsBlockedData", []);
  let sessions = parseJsonScript("settingsSessionsData", []);

  const screenTitles = {
    main: "Настройки",
    privacy: "Конфиденциальность и безопасность",
    chat: "Настройки чатов",
    notifications: "Уведомления",
    archive: "Настройки архива",
    password: "Пароль",
    "security-email": "Электронная почта",
    "security-factor": "Двухфакторная аутентификация",
    blocked: "Заблокированные пользователи",
    sessions: "Активные сеансы",
    "privacy-rule": "Конфиденциальность",
    "comrade-permissions": "Заявки в товарищи",
    "privacy-exceptions": "Исключения",
    inactive: "Удаление аккаунта",
    "auto-delete": "Автоудаление сообщений",
  };

  const parentScreen = {
    privacy: "main",
    chat: "main",
    notifications: "main",
    archive: "chat",
    password: "privacy",
    "security-email": "privacy",
    "security-factor": "privacy",
    blocked: "privacy",
    sessions: "privacy",
    "privacy-rule": "privacy",
    "comrade-permissions": "privacy",
    "privacy-exceptions": "privacy-rule",
    inactive: "privacy",
    "auto-delete": "privacy",
  };

  const hashAliases = {
    archiveSettings: "archive",
    newChatsSettings: "privacy",
  };

  const currentValues = new Map();
  let currentScreen = "main";
  let toastTimer = 0;
  let activePrivacyKey = "";
  let activeExceptionKind = "";
  let privacySearchTimer = 0;
  let blockSearchTimer = 0;
  let privacySearchController = null;
  let blockSearchController = null;
  let settingsSyncBusy = false;
  let settingsMutationCount = 0;
  let settingsRevision = 0;
  let privacyRuleSaving = false;
  const settingsSaving = new Set();

  const privacyQuestion = document.getElementById("privacyRuleQuestion");
  const privacyAlwaysCount = document.getElementById("privacyAlwaysCount");
  const privacyNeverCount = document.getElementById("privacyNeverCount");
  const privacyExceptionTitle = document.getElementById("privacyExceptionTitle");
  const privacyExceptionSearch = document.getElementById("privacyExceptionSearch");
  const privacyExceptionSelected = document.getElementById("privacyExceptionSelected");
  const privacyExceptionResults = document.getElementById("privacyExceptionResults");
  const privacyExceptionEmpty = document.getElementById("privacyExceptionEmpty");
  const blockedUserSearch = document.getElementById("blockedUserSearch");
  const blockedUsersList = document.getElementById("blockedUsersList");
  const blockedSearchResults = document.getElementById("blockedSearchResults");
  const blockedSearchEmpty = document.getElementById("blockedSearchEmpty");
  const blockedUsersEmpty = document.getElementById("blockedUsersEmpty");
  const privacySessionsList = document.getElementById("privacySessionsList");
  const terminateOtherSessions = document.getElementById("terminateOtherSessions");

  function normalizeScreen(value) {
    const aliased = hashAliases[value] || value;
    return Object.hasOwn(screenTitles, aliased) ? aliased : "main";
  }

  function currentUrl() {
    return new URL(window.location.href);
  }

  function applySettingsContextToUrl(url, screen) {
    url.searchParams.delete("privacy");
    url.searchParams.delete("exception");
    if (
      (screen === "privacy-rule" || screen === "privacy-exceptions")
      && privacyRules[activePrivacyKey]
    ) {
      url.searchParams.set("privacy", activePrivacyKey);
    }
    if (
      screen === "privacy-exceptions"
      && (activeExceptionKind === "always" || activeExceptionKind === "never")
    ) {
      url.searchParams.set("exception", activeExceptionKind);
    }
  }

  function setUrlScreen(screen, mode = "push") {
    const normalized = normalizeScreen(screen);
    const url = currentUrl();
    url.searchParams.set("settings", normalized);
    applySettingsContextToUrl(url, normalized);
    url.hash = "";
    const method = mode === "replace" ? "replaceState" : "pushState";
    window.history[method]({ settingsScreen: normalized }, "", url);
  }

  function clearUrlScreen(mode = "push") {
    const url = currentUrl();
    url.searchParams.delete("settings");
    url.searchParams.delete("privacy");
    url.searchParams.delete("exception");
    if (url.hash === "#archiveSettings" || url.hash === "#newChatsSettings") url.hash = "";
    const method = mode === "replace" ? "replaceState" : "pushState";
    window.history[method]({}, "", url);
  }

  function controlsFor(setting) {
    return [...root.querySelectorAll("[data-setting]")].filter(
      (control) => control.dataset.setting === setting,
    );
  }

  function controlValue(control) {
    if (control.type === "checkbox") return control.checked ? "true" : "false";
    return control.dataset.value ?? control.value;
  }

  function initializeValues() {
    root.querySelectorAll("[data-setting]").forEach((control) => {
      if (control.type === "radio" && !control.checked) return;
      currentValues.set(control.dataset.setting, controlValue(control));
    });
  }

  function showStatus(message, isError = false) {
    if (!status) return;
    window.clearTimeout(toastTimer);
    status.textContent = message;
    status.classList.toggle("is-error", isError);
    status.hidden = false;
    toastTimer = window.setTimeout(() => {
      status.hidden = true;
    }, isError ? 4200 : 1400);
  }

  async function post(data) {
    // Ignore any in-flight state snapshot that predates a local mutation.
    settingsMutationCount += 1;
    settingsRevision += 1;
    try {
      const body = new FormData();
      body.append("csrfmiddlewaretoken", csrfToken);
      Object.entries(data).forEach(([key, value]) => body.append(key, String(value)));
      const response = await fetch(endpoint, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body,
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "Не удалось сохранить настройку.");
      }
      return payload;
    } finally {
      settingsMutationCount -= 1;
    }
  }

  function closeMenu() {
    if (!menu || !menuButton) return;
    menu.hidden = true;
    menuButton.setAttribute("aria-expanded", "false");
  }

  function toggleMenu() {
    if (!menu || !menuButton || menuButton.hidden) return;
    const opening = menu.hidden;
    menu.hidden = !opening;
    menuButton.setAttribute("aria-expanded", opening ? "true" : "false");
  }

  function notifySettingsScreen(screen) {
    if (typeof CustomEvent === "function") root.dispatchEvent(new CustomEvent("settings:screen", {detail: screen}));
  }

  function renderScreen(value) {
    const next = normalizeScreen(value);
    if (next !== "privacy-exceptions") {
      privacySearchController?.abort();
      privacySearchController = null;
    }
    if (next !== "blocked") {
      blockSearchController?.abort();
      blockSearchController = null;
    }
    currentScreen = next;
    screens.forEach((screen) => {
      screen.hidden = screen.dataset.settingsScreen !== next;
    });
    if (title) title.textContent = screenTitles[next];
    if (backButton) backButton.hidden = next === "main";
    topbar?.classList.toggle("has-back", next !== "main");
    if (menuButton) menuButton.hidden = next !== "main";
    closeMenu();
    if (scroll) scroll.scrollTop = 0;
    if (next === "sessions") renderSessions();
    notifySettingsScreen(next);
  }

  function openSettings(screen = "main", options = {}) {
    const next = normalizeScreen(screen);
    if (typeof setProfileMenu === "function") setProfileMenu(false);

    root.hidden = false;
    document.body.classList.add("settings-open");
    renderScreen(next);
    void syncSettingsState();
    if (options.history === "replace") setUrlScreen(next, "replace");
    if (options.history === "push") setUrlScreen(next, "push");
  }

  function closeSettings(options = {}) {
    closeMenu();
    root.hidden = true;
    notifySettingsScreen(null);
    document.body.classList.remove("settings-open");
    if (options.history === "replace") clearUrlScreen("replace");
    if (options.history === "push") clearUrlScreen("push");
  }

  function openSettingsFromUrl() {
    const url = currentUrl();
    const hashScreen = hashAliases[url.hash.replace(/^#/, "")] || "";
    const requested = url.searchParams.get("settings") || hashScreen;
    if (!requested) {
      closeSettings();
      return;
    }

    let next = normalizeScreen(requested);
    if (next === "privacy-rule" || next === "privacy-exceptions") {
      const key = url.searchParams.get("privacy") || "";
      if (!privacyRules[key]) {
        activePrivacyKey = "";
        activeExceptionKind = "";
        openSettings("privacy", { history: "replace" });
        return;
      }
      activePrivacyKey = key;
    }

    if (next === "privacy-exceptions") {
      const kind = url.searchParams.get("exception") || "";
      if (kind !== "always" && kind !== "never") {
        activeExceptionKind = "";
        openSettings("privacy-rule", { history: "replace" });
        updatePrivacyEditor();
        return;
      }
      activeExceptionKind = kind;
    }

    openSettings(next, {
      history: hashScreen && !url.searchParams.get("settings") ? "replace" : undefined,
    });

    if (next === "privacy-rule" || next === "privacy-exceptions") {
      updatePrivacyEditor();
    }
    if (next === "privacy-exceptions") {
      if (privacyExceptionTitle) {
        privacyExceptionTitle.textContent = activeExceptionKind === "always"
          ? "Всегда разрешать"
          : "Никогда не разрешать";
      }
      if (privacyExceptionSearch) privacyExceptionSearch.value = "";
      privacyExceptionResults?.replaceChildren();
      if (privacyExceptionEmpty) privacyExceptionEmpty.hidden = false;
      renderExceptionSelected();
    }
  }

  function previewTheme(theme) {
    document.body.dataset.theme = theme;
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem("sovietgram.theme", theme);
    } catch (_error) {
      // Theme persistence is best-effort in private browsing.
    }
    root.querySelectorAll("[data-theme-option]").forEach((option) => {
      option.classList.toggle("is-selected", option.dataset.themeOption === theme);
    });
    if (themeMeta) themeMeta.content = theme === "dark" ? "#171412" : "#cc0000";
  }

  function updateSendMode(value) {
    document.body.dataset.enterToSend = value === "true" ? "true" : "false";
  }

  function applyValue(setting, value) {
    controlsFor(setting).forEach((control) => {
      if (control.type === "checkbox") control.checked = value === "true";
      else if (control.type === "radio") control.checked = controlValue(control) === value;
      else control.value = value;
    });
    if (setting === "theme") previewTheme(value);
    if (setting === "enter_to_send") updateSendMode(value);
  }

  function setSaving(setting, saving) {
    controlsFor(setting).forEach((control) => {
      const row = control.closest(".tg-settings-toggle-row, .tg-settings-radio-row, .tg-settings-theme");
      row?.classList.toggle("is-saving", saving);
      control.disabled = saving;
    });
  }

  async function saveSetting(control) {
    const setting = control.dataset.setting;
    if (!setting || settingsSaving.has(setting)) return;
    const nextValue = controlValue(control);
    const previousValue = currentValues.get(setting);
    if (previousValue === nextValue) {
      applyValue(setting, nextValue);
      return;
    }

    settingsSaving.add(setting);
    applyValue(setting, nextValue);
    setSaving(setting, true);
    try {
      const payload = await post({ setting, value: nextValue });
      const savedValue = typeof payload.value === "boolean"
        ? (payload.value ? "true" : "false")
        : String(payload.value);
      currentValues.set(setting, savedValue);
      applyValue(setting, savedValue);
      if (setting === "delete_after_inactive_days") {
        const target = document.getElementById("privacyInactiveValue");
        if (target) target.textContent = payload.label || savedValue;
      }
      if (setting === "default_auto_delete_seconds") {
        const target = document.getElementById("privacyAutoDeleteValue");
        if (target) target.textContent = payload.label || savedValue;
      }
      if (setting === "archive_in_main_menu") {
        // Archive placement is rendered by Django in both the sidebar and
        // the navigation menu. Reload once after saving to update both.
        window.location.reload();
        return;
      }
      showStatus("Сохранено");
    } catch (error) {
      if (previousValue != null) applyValue(setting, previousValue);
      showStatus(error.message || "Не удалось сохранить настройку.", true);
    } finally {
      settingsSaving.delete(setting);
      setSaving(setting, false);
    }
  }

  const comradeForm = root.querySelector("#comradePermissionsForm");
  const comradeControls = [...(comradeForm?.querySelectorAll('input[type="checkbox"]') || [])];
  let comradePermissions = parseJsonScript("settingsComradePermissions", {});
  let comradeFormBusy = false;
  let comradeFormChanged = false;

  function syncComradeSummary() {
    const summary = root.querySelector("#comradePermissionSummary");
    if (!summary) return;
    const enabled = Object.values(comradePermissions).filter(Boolean).length;
    summary.textContent = comradePermissions.everyone ? "Все" : enabled ? "По общим связям" : "Никто";
  }

  function showComradeControls() {
    for (const control of comradeControls) {
      control.checked = comradePermissions[control.name] === true;
      control.disabled = comradeFormBusy || (control.name !== "everyone" && comradePermissions.everyone === true);
    }
    const save = comradeForm?.querySelector('[type="submit"]');
    if (save) save.disabled = comradeFormBusy;
    syncComradeSummary();
  }

  comradeForm?.addEventListener("change", (event) => {
    comradeFormChanged = true;
    if (event.target.name !== "everyone") return;
    for (const control of comradeControls) {
      if (control === event.target) continue;
      if (event.target.checked) control.checked = true;
      control.disabled = event.target.checked;
    }
  });

  comradeForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (comradeFormBusy) return;
    const permissions = Object.fromEntries(comradeControls.map((control) => [control.name, control.checked]));
    comradeFormBusy = true;
    for (const control of comradeForm.elements) control.disabled = true;
    try {
      const payload = await post({
        action: "comrade_permissions",
        account_id: root.dataset.accountId || "",
        permissions: JSON.stringify(permissions),
      });
      comradePermissions = payload.comrade_permissions;
      showStatus("Сохранено");
    } catch (error) {
      showStatus(error.message, true);
    } finally {
      comradeFormBusy = false;
      comradeFormChanged = false;
      showComradeControls();
    }
  });

  showComradeControls();

  function privacyLabel(rule) {
    if (!rule) return "";
    const additions = [];
    if (rule.never?.length) additions.push(`-${rule.never.length}`);
    if (rule.always?.length) additions.push(`+${rule.always.length}`);
    return additions.length ? `${rule.option_label} (${additions.join(", ")})` : rule.option_label;
  }

  function syncPrivacyRows() {
    Object.entries(privacyRules).forEach(([key, rule]) => {
      const node = root.querySelector(`[data-privacy-label="${CSS.escape(key)}"]`);
      if (node) node.textContent = privacyLabel(rule);
    });
  }

  function updatePrivacyEditor() {
    const rule = privacyRules[activePrivacyKey];
    if (!rule) return;
    if (privacyQuestion) privacyQuestion.textContent = rule.question;
    root.querySelectorAll('input[name="privacy-rule-option"]').forEach((radio) => {
      radio.checked = radio.value === rule.option;
    });
    if (privacyAlwaysCount) privacyAlwaysCount.textContent = rule.always?.length ? String(rule.always.length) : "Нет";
    if (privacyNeverCount) privacyNeverCount.textContent = rule.never?.length ? String(rule.never.length) : "Нет";
    if (title) title.textContent = rule.title;
  }

  function setPrivacyRuleSaving(busy) {
    root.querySelectorAll(
      'input[name="privacy-rule-option"], [data-privacy-exception], [data-settings-screen="privacy-exceptions"] .tg-settings-person__action',
    ).forEach((control) => { control.disabled = busy; });
  }

  async function savePrivacyRule(nextRule) {
    if (privacyRuleSaving || !privacyRules[activePrivacyKey]) return false;
    const key = activePrivacyKey;
    privacyRuleSaving = true;
    setPrivacyRuleSaving(true);
    try {
      // Keep the committed rule unchanged until the server accepts the edit.
      // This also avoids an out-of-order response silently overwriting a newer edit.
      const payload = await post({
        action: "privacy_rule",
        key,
        option: nextRule.option,
        always: JSON.stringify((nextRule.always || []).map((item) => item.id)),
        never: JSON.stringify((nextRule.never || []).map((item) => item.id)),
      });
      privacyRules[key] = payload.rule;
      if (activePrivacyKey === key) {
        updatePrivacyEditor();
        renderExceptionSelected();
      }
      syncPrivacyRows();
      showStatus("Сохранено");
      return true;
    } catch (error) {
      // Re-render from the last confirmed server state on rejection.
      if (activePrivacyKey === key) {
        updatePrivacyEditor();
        renderExceptionSelected();
      }
      showStatus(error.message || "Не удалось сохранить конфиденциальность.", true);
      return false;
    } finally {
      privacyRuleSaving = false;
      setPrivacyRuleSaving(false);
    }
  }

  function avatarNode(person) {
    if (person.avatar_url) {
      const image = document.createElement("img");
      image.className = "tg-settings-person__avatar";
      image.src = person.avatar_url;
      image.alt = "";
      return image;
    }
    const avatar = document.createElement("span");
    avatar.className = "tg-settings-person__avatar";
    avatar.textContent = person.initials || (person.display_name || person.username || "?").slice(0, 2).toUpperCase();
    return avatar;
  }

  function personRow(person, actionText, action) {
    const row = document.createElement("div");
    row.className = "tg-settings-person";
    row.appendChild(avatarNode(person));

    const copy = document.createElement("span");
    copy.className = "tg-settings-person__copy";
    const strong = document.createElement("strong");
    strong.textContent = person.display_name || person.username;
    const small = document.createElement("small");
    small.textContent = `@${person.username}`;
    copy.append(strong, small);
    row.appendChild(copy);

    if (actionText) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "tg-settings-person__action";
      button.textContent = actionText;
      let busy = false;
      button.addEventListener("click", async (event) => {
        event.stopPropagation();
        if (busy) return;
        busy = true;
        button.disabled = true;
        try {
          await action?.(person, row);
        } finally {
          busy = false;
          button.disabled = false;
        }
      });
      row.appendChild(button);
    }
    return row;
  }

  function exceptionSelected() {
    const rule = privacyRules[activePrivacyKey];
    return rule?.[activeExceptionKind] || [];
  }

  function renderExceptionSelected() {
    if (!privacyExceptionSelected) return;
    privacyExceptionSelected.replaceChildren();
    const selected = exceptionSelected();
    selected.forEach((person) => {
      privacyExceptionSelected.appendChild(
        personRow(person, "Убрать", async () => {
          if (privacyRuleSaving) return;
          const rule = privacyRules[activePrivacyKey];
          const nextRule = {
            ...rule,
            [activeExceptionKind]: (rule[activeExceptionKind] || []).filter((item) => item.id !== person.id),
          };
          await savePrivacyRule(nextRule);
        }),
      );
    });
  }

  function personFromSearch(item) {
    return {
      id: Number(item.id),
      username: item.username,
      display_name: item.display_name,
      initials: item.avatar_text || (item.display_name || item.username || "?").slice(0, 2).toUpperCase(),
      avatar_url: item.avatar_url || "",
    };
  }

  async function searchPeople(query, signal) {
    if (!searchEndpoint || !query.trim()) return [];
    const url = new URL(searchEndpoint, window.location.origin);
    url.searchParams.set("q", query.trim());
    const response = await fetch(url, {
      credentials: "same-origin",
      cache: "no-store",
      signal,
    });
    if (!response.ok) throw new Error("Поиск временно недоступен.");
    const payload = await response.json();
    if (!Array.isArray(payload.people)) throw new Error("Неверный ответ поиска.");
    return payload.people.map(personFromSearch);
  }

  async function renderExceptionSearch(query, signal) {
    if (!privacyExceptionResults) return;
    let people;
    try {
      people = await searchPeople(query, signal);
    } catch (error) {
      if (error?.name === "AbortError") return;
      if (currentScreen === "privacy-exceptions" && privacyExceptionSearch?.value.trim() === query.trim()) {
        privacyExceptionResults.replaceChildren();
        if (privacyExceptionEmpty) {
          privacyExceptionEmpty.textContent = error.message || "Ошибка поиска.";
          privacyExceptionEmpty.hidden = false;
        }
      }
      return;
    }
    if (
      signal?.aborted
      || privacyExceptionSearch?.value.trim() !== query.trim()
      || currentScreen !== "privacy-exceptions"
    ) return;
    privacyExceptionResults.replaceChildren();
    const selectedIds = new Set(exceptionSelected().map((item) => item.id));
    const otherKind = activeExceptionKind === "always" ? "never" : "always";

    let visible = 0;
    people.forEach((person) => {
      if (selectedIds.has(person.id)) return;
      visible += 1;
      privacyExceptionResults.appendChild(
        personRow(person, "Добавить", async () => {
          if (privacyRuleSaving) return;
          // Read the latest confirmed rule: another tab may have changed it
          // since these search results were rendered.
          const rule = privacyRules[activePrivacyKey];
          if (!rule) return;
          const nextRule = {
            ...rule,
            [otherKind]: (rule[otherKind] || []).filter((item) => item.id !== person.id),
            [activeExceptionKind]: [...(rule[activeExceptionKind] || []), person],
          };
          if (await savePrivacyRule(nextRule)) {
            privacyExceptionSearch.value = "";
            privacyExceptionResults.replaceChildren();
            if (privacyExceptionEmpty) {
              privacyExceptionEmpty.textContent = "Введите имя или @username.";
              privacyExceptionEmpty.hidden = false;
            }
          }
        }),
      );
    });
    if (privacyExceptionEmpty) {
      privacyExceptionEmpty.textContent = visible ? "" : "Подходящих пользователей нет.";
      privacyExceptionEmpty.hidden = visible > 0;
    }
  }

  function openExceptionPicker(kind) {
    const rule = privacyRules[activePrivacyKey];
    if (!rule) return;
    activeExceptionKind = kind;
    if (privacyExceptionTitle) {
      privacyExceptionTitle.textContent = kind === "always" ? "Всегда разрешать" : "Никогда не разрешать";
    }
    if (privacyExceptionSearch) privacyExceptionSearch.value = "";
    if (privacyExceptionResults) privacyExceptionResults.replaceChildren();
    if (privacyExceptionEmpty) {
      privacyExceptionEmpty.textContent = "Введите имя или @username.";
      privacyExceptionEmpty.hidden = false;
    }
    renderExceptionSelected();
    renderScreen("privacy-exceptions");
    setUrlScreen("privacy-exceptions", "push");
    window.setTimeout(() => privacyExceptionSearch?.focus(), 0);
  }

  function syncBlockedSearchVisibility() {
    const searching = Boolean(blockedUserSearch?.value.trim());
    if (blockedUsersList) blockedUsersList.hidden = searching;
    if (blockedUsersEmpty) blockedUsersEmpty.hidden = searching || blockedUsers.length > 0;
    if (!searching && blockedSearchEmpty) blockedSearchEmpty.hidden = true;
  }

  function renderBlocked() {
    if (!blockedUsersList || !blockedUsersEmpty) return;
    blockedUsersList.replaceChildren();
    blockedUsers.forEach((person) => {
      blockedUsersList.appendChild(
        personRow(person, "Разблокировать", async () => {
          try {
            const payload = await post({ action: "unblock", username: person.username });
            blockedUsers = payload.blocked || [];
            renderBlocked();
            showStatus("Пользователь разблокирован");
          } catch (error) {
            showStatus(error.message, true);
          }
        }),
      );
    });
    syncBlockedSearchVisibility();
    const count = document.getElementById("privacyBlockedCount");
    if (count) count.textContent = blockedUsers.length ? String(blockedUsers.length) : "Нет";
  }

  async function renderBlockedSearch(query, signal) {
    if (!blockedSearchResults) return;
    let people;
    try {
      people = await searchPeople(query, signal);
    } catch (error) {
      if (error?.name === "AbortError") return;
      if (currentScreen === "blocked" && blockedUserSearch?.value.trim() === query.trim()) {
        blockedSearchResults.replaceChildren();
        if (blockedSearchEmpty) {
          blockedSearchEmpty.textContent = error.message || "Ошибка поиска.";
          blockedSearchEmpty.hidden = false;
        }
      }
      return;
    }
    if (
      signal?.aborted
      || blockedUserSearch?.value.trim() !== query.trim()
      || currentScreen !== "blocked"
    ) return;
    const blockedIds = new Set(blockedUsers.map((item) => item.id));
    blockedSearchResults.replaceChildren();
    let visible = 0;
    people.forEach((person) => {
      if (blockedIds.has(person.id)) return;
      visible += 1;
      blockedSearchResults.appendChild(
        personRow(person, "Заблокировать", async () => {
          try {
            const payload = await post({ action: "block", username: person.username });
            blockedUsers = payload.blocked || [];
            blockedUserSearch.value = "";
            blockedSearchResults.replaceChildren();
            renderBlocked();
            if (blockedSearchEmpty) blockedSearchEmpty.hidden = true;
            showStatus("Пользователь заблокирован");
          } catch (error) {
            showStatus(error.message, true);
          }
        }),
      );
    });
    if (blockedSearchEmpty) {
      blockedSearchEmpty.textContent = visible ? "" : "Подходящих пользователей нет.";
      blockedSearchEmpty.hidden = visible > 0;
    }
  }

  function formatSessionTimestamp(timestamp, fallback = "") {
    if (typeof timestamp !== "string" || !timestamp) return fallback;
    const date = new Date(timestamp);
    if (!Number.isFinite(date.getTime())) return fallback;
    return new Intl.DateTimeFormat("ru-RU", {
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hour12: false,
    }).format(date);
  }

  function renderSessions() {
    if (!privacySessionsList) return;
    privacySessionsList.replaceChildren();
    sessions.forEach((session) => {
      const row = document.createElement("div");
      row.className = `tg-settings-session${session.current ? " is-current" : ""}`;

      const icon = document.createElement("span");
      icon.className = "tg-settings-session__icon";
      icon.textContent = session.current ? "●" : "◉";

      const copy = document.createElement("span");
      copy.className = "tg-settings-session__copy";
      const strong = document.createElement("strong");
      strong.textContent = session.current ? "Этот сеанс" : session.user_agent;
      const small = document.createElement("small");
      const loginTime = formatSessionTimestamp(session.login_at);
      const expirationTime = formatSessionTimestamp(session.expires_at, session.expires || "");
      small.textContent = [
        session.current ? session.user_agent : "",
        session.ip,
        loginTime ? `Вход: ${loginTime}` : "Вход: нет данных",
        expirationTime ? `Истекает: ${expirationTime}` : "",
      ].filter(Boolean).join(" · ");
      copy.append(strong, small);

      row.append(icon, copy);
      if (!session.current) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "tg-settings-session__action";
        button.textContent = "Завершить";
        button.addEventListener("click", async () => {
          if (!window.confirm("Завершить выбранный сеанс? На этом устройстве потребуется войти заново.")) return;
          button.disabled = true;
          try {
            const payload = await post({ action: "terminate_session", token: session.token });
            sessions = payload.sessions || [];
            renderSessions();
            showStatus("Сеанс завершён");
          } catch (error) {
            showStatus(error.message || "Не удалось завершить сеанс.", true);
          } finally {
            button.disabled = false;
          }
        });
        row.appendChild(button);
      }
      privacySessionsList.appendChild(row);
    });
    const count = document.getElementById("privacySessionCount");
    if (count) count.textContent = String(sessions.length);
    if (terminateOtherSessions) terminateOtherSessions.hidden = sessions.filter((item) => !item.current).length === 0;
  }

  async function syncSettingsState() {
    if (settingsSyncBusy || settingsMutationCount || root.hidden || document.hidden) return;
    settingsSyncBusy = true;
    const revision = settingsRevision;
    try {
      const url = new URL(endpoint, window.location.origin);
      url.searchParams.set("action", "privacy_state");
      const response = await fetch(url, {
        method: "GET",
        credentials: "same-origin",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        cache: "no-store",
      });
      if (!response.ok) return;
      const payload = await response.json();
      if (!payload.ok || settingsRevision !== revision || settingsMutationCount || root.hidden) return;

      if (payload.comrade_permissions && String(payload.account_id) === root.dataset.accountId && !comradeFormChanged && !comradeFormBusy) {
        comradePermissions = payload.comrade_permissions;
        showComradeControls();
      }

      if (payload.rules && typeof payload.rules === "object") {
        privacyRules = payload.rules;
        syncPrivacyRows();
        if (currentScreen === "privacy-rule" || currentScreen === "privacy-exceptions") {
          updatePrivacyEditor();
          if (currentScreen === "privacy-exceptions") renderExceptionSelected();
        }
      }
      if (Array.isArray(payload.blocked)) {
        blockedUsers = payload.blocked;
        renderBlocked();
      }
      if (Array.isArray(payload.sessions)) {
        sessions = payload.sessions;
        renderSessions();
      }
      if (payload.preferences && typeof payload.preferences === "object") {
        Object.entries(payload.preferences).forEach(([setting, value]) => {
          if (!controlsFor(setting).length || settingsSaving.has(setting)) return;
          const textValue = typeof value === "boolean" ? String(value) : String(value ?? "");
          currentValues.set(setting, textValue);
          applyValue(setting, textValue);
        });
      }
      if (payload.delete_after_inactive_label) {
        const label = document.getElementById("privacyInactiveValue");
        if (label) label.textContent = payload.delete_after_inactive_label;
      }
      if (payload.default_auto_delete_label) {
        const label = document.getElementById("privacyAutoDeleteValue");
        if (label) label.textContent = payload.default_auto_delete_label;
      }
    } catch (_error) {
      // Settings stay usable offline; the next refresh will retry.
    } finally {
      settingsSyncBusy = false;
    }
  }

  function passwordErrorsText(errors) {
    if (!errors || typeof errors !== "object") return "Не удалось изменить пароль.";
    const messages = [];
    Object.values(errors).forEach((fieldErrors) => {
      if (!Array.isArray(fieldErrors)) return;
      fieldErrors.forEach((entry) => {
        if (typeof entry === "string") messages.push(entry);
        else if (entry?.message) messages.push(entry.message);
      });
    });
    return messages.join(" ") || "Не удалось изменить пароль.";
  }

  async function submitPassword(event) {
    event.preventDefault();
    if (!passwordForm || !passwordError) return;
    passwordError.hidden = true;
    passwordError.textContent = "";
    const submit = passwordForm.querySelector('button[type="submit"]');
    if (submit) submit.disabled = true;
    try {
      const response = await fetch(passwordForm.action, {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body: new FormData(passwordForm),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || !payload.ok) throw new Error(passwordErrorsText(payload.errors));
      passwordForm.reset();
      renderScreen("privacy");
      setUrlScreen("privacy", "replace");
      showStatus("Пароль изменён");
    } catch (error) {
      passwordError.textContent = error.message || "Не удалось изменить пароль.";
      passwordError.hidden = false;
    } finally {
      if (submit) submit.disabled = false;
    }
  }

  document.querySelectorAll("[data-open-settings]").forEach((control) => {
    control.addEventListener("click", (event) => {
      event.preventDefault();
      openSettings(control.dataset.openSettings || "main", { history: "push" });
    });
  });

  root.querySelectorAll("[data-settings-target]").forEach((control) => {
    control.addEventListener("click", (event) => {
      if (control.tagName === "A") {
        if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
        event.preventDefault();
      }
      const next = normalizeScreen(control.dataset.settingsTarget || "main");
      renderScreen(next);
      setUrlScreen(next, "push");
      if (next === "blocked") renderBlocked();
      void syncSettingsState();
    });
  });

  root.querySelectorAll("[data-privacy-open]").forEach((control) => {
    control.addEventListener("click", () => {
      activePrivacyKey = control.dataset.privacyOpen || "";
      if (!privacyRules[activePrivacyKey]) return;
      renderScreen("privacy-rule");
      updatePrivacyEditor();
      setUrlScreen("privacy-rule", "push");
    });
  });

  root.querySelectorAll("[data-privacy-exception]").forEach((control) => {
    control.addEventListener("click", () => openExceptionPicker(control.dataset.privacyException));
  });

  root.querySelectorAll('input[name="privacy-rule-option"]').forEach((radio) => {
    radio.addEventListener("change", async () => {
      const current = privacyRules[activePrivacyKey];
      if (!radio.checked || !current || privacyRuleSaving) return;
      await savePrivacyRule({ ...current, option: radio.value });
    });
  });

  privacyExceptionSearch?.addEventListener("input", () => {
    window.clearTimeout(privacySearchTimer);
    privacySearchController?.abort();
    privacySearchController = null;
    const query = privacyExceptionSearch.value;
    if (!query.trim()) {
      privacyExceptionResults?.replaceChildren();
      if (privacyExceptionEmpty) {
        privacyExceptionEmpty.textContent = "Введите имя или @username.";
        privacyExceptionEmpty.hidden = false;
      }
      return;
    }
    privacySearchTimer = window.setTimeout(() => {
      privacySearchController = new AbortController();
      renderExceptionSearch(query, privacySearchController.signal).catch(() => {});
    }, 220);
  });

  blockedUserSearch?.addEventListener("input", () => {
    window.clearTimeout(blockSearchTimer);
    blockSearchController?.abort();
    blockSearchController = null;
    const query = blockedUserSearch.value;
    syncBlockedSearchVisibility();
    if (!query.trim()) {
      blockedSearchResults?.replaceChildren();
      if (blockedSearchEmpty) blockedSearchEmpty.hidden = true;
      return;
    }
    blockSearchTimer = window.setTimeout(() => {
      blockSearchController = new AbortController();
      renderBlockedSearch(query, blockSearchController.signal).catch(() => {});
    }, 220);
  });

  terminateOtherSessions?.addEventListener("click", async () => {
    if (!window.confirm("Завершить все другие сеансы Sovietgram? На остальных устройствах потребуется войти заново.")) return;
    terminateOtherSessions.disabled = true;
    try {
      const payload = await post({ action: "terminate_other_sessions" });
      sessions = payload.sessions || [];
      renderSessions();
      showStatus("Другие сеансы завершены");
    } catch (error) {
      showStatus(error.message || "Не удалось завершить сеансы.", true);
    } finally {
      terminateOtherSessions.disabled = false;
    }
  });

  root.querySelectorAll("[data-settings-close]").forEach((control) => {
    control.addEventListener("click", () => {
      if (!root.dataset.accountSecurityBusy) closeSettings({ history: "push" });
    });
  });

  root.querySelectorAll("[data-settings-close-on-follow]").forEach((control) => {
    control.addEventListener("click", () => closeSettings({ history: "replace" }));
  });

  backButton?.addEventListener("click", () => {
    if (root.dataset.accountSecurityBusy) return;
    const next = parentScreen[currentScreen] || "main";
    renderScreen(next);
    setUrlScreen(next, "replace");
    if (next === "privacy-rule") updatePrivacyEditor();
  });

  menuButton?.addEventListener("click", (event) => {
    event.stopPropagation();
    toggleMenu();
  });
  menu?.addEventListener("click", (event) => event.stopPropagation());
  document.addEventListener("click", closeMenu);

  root.querySelectorAll("[data-setting]").forEach((control) => {
    control.addEventListener("change", () => {
      if (control.type === "radio" && !control.checked) return;
      saveSetting(control);
    });
  });

  passwordForm?.addEventListener("submit", submitPassword);

  window.addEventListener("popstate", () => {
    if (root.dataset.accountSecurityBusy) setUrlScreen(currentScreen, "push");
    else openSettingsFromUrl();
  });
  window.setInterval(() => { void syncSettingsState(); }, 15000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void syncSettingsState();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || root.hidden) return;
    if (root.dataset.accountSecurityBusy) {
      event.preventDefault();
      return;
    }
    if (menu && !menu.hidden) {
      event.preventDefault();
      closeMenu();
      return;
    }
    if (currentScreen !== "main") {
      event.preventDefault();
      const next = parentScreen[currentScreen] || "main";
      renderScreen(next);
      setUrlScreen(next, "replace");
      if (next === "privacy-rule") updatePrivacyEditor();
      return;
    }
    event.preventDefault();
    closeSettings({ history: "push" });
  });

  initializeValues();
  syncPrivacyRows();
  renderBlocked();
  renderSessions();
  previewTheme(currentValues.get("theme") || document.body.dataset.theme || "light");
  updateSendMode(currentValues.get("enter_to_send") || "true");

  const url = currentUrl();
  const requested = root.dataset.autoOpen || url.searchParams.get("settings");
  if (requested) openSettingsFromUrl();
})();
