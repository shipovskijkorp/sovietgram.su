(() => {
  const sidebarInput = document.getElementById("chatFilter");
  const sidebarResults = document.getElementById("sidebarGlobalSearch");
  const chatRows = () => Array.from(document.querySelectorAll("[data-chat-row]"));
  const chatFilterEmpty = () => document.getElementById("chatFilterEmpty");

  let sidebarTimer = 0;
  let sidebarController = null;

  function toast(text) {
    if (typeof window.showToast === "function") window.showToast(text);
  }

  function csrfToken() {
    const input = document.querySelector('[name="csrfmiddlewaretoken"]');
    if (input && input.value) return input.value;
    const item = document.cookie.split("; ").find((part) => part.startsWith("csrftoken="));
    return item ? decodeURIComponent(item.split("=").slice(1).join("=")) : "";
  }

  async function fetchSearch(input, controller, before = null) {
    const endpoint = input && input.dataset.globalSearchUrl;
    const query = input ? input.value.trim() : "";
    if (!endpoint || !query) return null;
    const url = new URL(endpoint, window.location.origin);
    url.searchParams.set("q", query);
    if (before) {
      url.searchParams.set("before", String(before));
      url.searchParams.set("messages_only", "1");
    }
    const response = await fetch(url, {
      credentials: "same-origin",
      signal: controller.signal,
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || payload.ok === false) {
      throw new Error(payload.error || "Поиск временно недоступен.");
    }
    return payload;
  }

  function avatarNode(item) {
    const node = document.createElement(item.avatar_url ? "img" : "span");
    node.className = "global-search-result__avatar";
    if (item.avatar_kind === "user" && item.avatar_id != null) {
      node.dataset.avatarUserId = String(item.avatar_id);
    } else if (item.avatar_kind === "chat" && item.avatar_id != null) {
      node.dataset.avatarChatId = String(item.avatar_id);
    }
    if (item.avatar_url) {
      node.src = item.avatar_url;
      node.alt = "";
      node.loading = "lazy";
    } else {
      node.textContent = item.avatar_text || "?";
    }
    return node;
  }

  function resultRow(options) {
    const row = document.createElement("a");
    row.className = "global-search-result" + (options.extraClass ? " " + options.extraClass : "");
    row.href = options.href;
    if (options.profile) row.dataset.userProfile = "";
    row.appendChild(avatarNode(options.item));

    const copy = document.createElement("span");
    copy.className = "global-search-result__copy";
    const strong = document.createElement("strong");
    strong.textContent = options.title;
    const small = document.createElement("small");
    small.textContent = options.meta || "";
    copy.append(strong, small);
    row.appendChild(copy);
    return row;
  }

  function section(title, items, render) {
    if (!items || !items.length) return null;
    const root = document.createElement("section");
    root.className = "global-search-section";
    const heading = document.createElement("div");
    heading.className = "global-search-section__title";
    heading.textContent = title;
    root.appendChild(heading);
    items.forEach((item) => root.appendChild(render(item)));
    return root;
  }

  function messageRow(item) {
    const row = document.createElement("a");
    row.className = "global-search-result global-search-result--message";
    row.href = item.url;

    const marker = document.createElement("span");
    marker.className = "global-search-result__message-icon";
    const icon = document.createElement("span");
    icon.className = "tg-native-icon tg-native-icon--search tg-native-icon--compact";
    icon.setAttribute("aria-hidden", "true");
    marker.appendChild(icon);

    const copy = document.createElement("span");
    copy.className = "global-search-result__copy";
    const strong = document.createElement("strong");
    strong.textContent = item.chat_title;
    const preview = document.createElement("small");
    preview.textContent = item.sender_name + ": " + item.preview;
    const time = document.createElement("em");
    time.textContent = item.time;
    copy.append(strong, preview, time);

    row.append(marker, copy);
    return row;
  }

  function communityRow(item) {
    const row = document.createElement("div");
    row.className = "global-search-result global-search-result--community";
    row.appendChild(avatarNode(item));

    const copy = document.createElement("span");
    copy.className = "global-search-result__copy";
    const strong = document.createElement("strong");
    strong.textContent = item.title;
    const small = document.createElement("small");
    small.textContent = "@" + item.username + " · " + item.status;
    copy.append(strong, small);
    row.appendChild(copy);

    const join = document.createElement("button");
    join.type = "button";
    join.className = "global-search-result__action";
    join.textContent = item.type === "channel" ? "Подписаться" : "Вступить";
    join.addEventListener("click", async () => {
      join.disabled = true;
      try {
        const response = await fetch(item.join_url, {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": csrfToken(),
            "X-Requested-With": "XMLHttpRequest",
          },
        });
        if (!response.ok) throw new Error("Не удалось вступить.");
        window.location.assign(response.url || "/");
      } catch (error) {
        toast(error.message);
        join.disabled = false;
      }
    });
    row.appendChild(join);
    return row;
  }

  function renderSidebar(payload) {
    if (!sidebarResults) return;
    sidebarResults.replaceChildren();

    const blocks = [
      section("Чаты", payload.chats, (item) =>
        resultRow({
          href: item.url,
          item: item,
          title: item.title,
          meta: item.username ? "@" + item.username + " · " + item.status : item.status,
        })
      ),
      section("Люди", payload.people, (item) =>
        resultRow({
          href: item.profile_url,
          item: item,
          title: item.display_name,
          meta: "@" + item.username + " · " + item.status,
          profile: true,
        })
      ),
      section("Сообщества", payload.communities, communityRow),
      section("Сообщения", payload.messages, messageRow),
    ].filter(Boolean);

    if (!blocks.length) {
      const empty = document.createElement("div");
      empty.className = "global-search-empty";
      empty.textContent = "Ничего не найдено.";
      sidebarResults.appendChild(empty);
    } else {
      blocks.forEach((block) => sidebarResults.appendChild(block));
    }
    sidebarResults.hidden = false;
    if (payload.next_before) {
      const more = document.createElement("button");
      more.type = "button";
      more.className = "chat-search-more";
      more.textContent = "Ещё сообщения";
      more.addEventListener("click", async () => {
        if (sidebarInput.value.trim() !== payload.query) return;
        more.disabled = true;
        sidebarController?.abort();
        const controller = new AbortController();
        sidebarController = controller;
        try {
          const page = await fetchSearch(sidebarInput, controller, payload.next_before);
          if (!page || controller !== sidebarController || controller.signal.aborted || sidebarInput.value.trim() !== page.query) return;
          const offset = sidebarResults.scrollTop;
          const messages = payload.messages || [];
          renderSidebar({
            ...payload, next_before: page.next_before,
            messages: [...messages, ...(page.messages || []).filter(item => !messages.some(old => old.id === item.id))],
          });
          sidebarResults.scrollTop = offset;
        } catch (error) {
          if (error.name !== "AbortError" && controller === sidebarController) toast(error.message);
        } finally {
          if (more.isConnected) more.disabled = false;
        }
      });
      sidebarResults.appendChild(more);
    }
  }

  const chatTools = document.getElementById("sidebarChatTools");
  const filterControls = Array.from(document.querySelectorAll("[data-chat-filter]"));
  const filterOptions = new Set(["all", "unread", "group", "channel", "draft", "pinned"]);
  const filterStorageKey = () => "sovietgram.chat-filter." + (chatTools?.dataset.accountId || "") +
    "." + (chatTools?.dataset.archived || "false") + "." + (chatTools?.dataset.folderId || "");
  let activeChatFilter = "all";
  function loadChatFilter() {
    activeChatFilter = "all";
    if (!chatTools) return;
    try {
      const saved = sessionStorage.getItem(filterStorageKey());
      if (filterOptions.has(saved)) activeChatFilter = saved;
    } catch (_error) {}
  }
  loadChatFilter();

  function matchesChatFilter(row) {
    if (activeChatFilter === "all") return true;
    if (activeChatFilter === "unread") return row.dataset.chatUnread === "true";
    if (activeChatFilter === "draft") return row.dataset.chatDraft === "true";
    if (activeChatFilter === "pinned") return row.dataset.chatPinned === "true";
    return row.dataset.chatType === activeChatFilter;
  }

  function applyLocalChatFilter() {
    if (!sidebarInput) return;
    const query = sidebarInput.value.trim().toLowerCase().replace(/^@/, "");
    let visible = 0;
    const rows = chatRows();
    rows.forEach((row) => {
      const matches = matchesChatFilter(row) && (!query || (row.dataset.search || "").includes(query));
      row.hidden = !matches;
      if (matches) visible += 1;
    });
    const empty = chatFilterEmpty();
    if (empty) {
      empty.textContent = activeChatFilter === "unread"
        ? "Нет непрочитанных чатов."
        : activeChatFilter === "group" ? "Нет групп."
          : activeChatFilter === "channel" ? "Нет каналов."
            : activeChatFilter === "draft" ? "Нет чатов с черновиками."
              : activeChatFilter === "pinned" ? "Нет закреплённых чатов." : "Ничего не найдено.";
      empty.hidden = Boolean(query) || visible !== 0 || rows.length === 0;
    }
    filterControls.forEach(control =>
      control.setAttribute("aria-pressed", String(control.dataset.chatFilter === activeChatFilter))
    );
    if (typeof window !== "undefined") window.SovietgramArchive?.sync();
  }

  filterControls.forEach(control => {
    control.addEventListener("click", () => {
      const filter = control.dataset.chatFilter;
      if (!filterOptions.has(filter)) return;
      activeChatFilter = filter;
      try { sessionStorage.setItem(filterStorageKey(), filter); } catch (_error) {}
      applyLocalChatFilter();
    });
  });
  applyLocalChatFilter();

  function resetSidebarSearch() {
    window.clearTimeout(sidebarTimer);
    if (sidebarController) sidebarController.abort();
    sidebarController = null;
    if (sidebarResults) {
      sidebarResults.hidden = true;
      sidebarResults.replaceChildren();
    }
    applyLocalChatFilter();
  }

  if (sidebarInput) {
    sidebarInput.addEventListener("input", () => {
      window.clearTimeout(sidebarTimer);
      sidebarController?.abort();
      sidebarController = null;
      if (sidebarResults) {
        sidebarResults.hidden = true;
        sidebarResults.replaceChildren();
      }
      applyLocalChatFilter();
      const query = sidebarInput.value.trim();
      if (!query) {
        resetSidebarSearch();
        return;
      }
      sidebarTimer = window.setTimeout(async () => {
        if (sidebarController) sidebarController.abort();
        const controller = new AbortController();
        sidebarController = controller;
        try {
          const payload = await fetchSearch(sidebarInput, controller);
          if (payload && controller === sidebarController && !controller.signal.aborted && sidebarInput.value.trim() === payload.query.trim()) renderSidebar(payload);
        } catch (error) {
          if (error.name !== "AbortError") toast(error.message);
        }
      }, 180);
    });

    sidebarInput.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        sidebarInput.value = "";
        resetSidebarSearch();
        sidebarInput.blur();
      }
    });
  }

  const chatList = document.getElementById("chatList");
  if (chatList && sidebarInput) {
    let sidebarRefreshBusy = false;
    let refreshGeneration = 0;
    let switching = false;
    async function refreshSidebar(force = false, change = null) {
      if (!change && (switching || (!force && sidebarRefreshBusy) || document.hidden ||
          (!force && sidebarInput.value.trim()))) return false;
      if (change) switching = true;
      sidebarRefreshBusy = true;
      const generation = ++refreshGeneration;
      try {
        const endpoint = new URL(chatList.dataset.refreshUrl, location.origin);
        if (change) {
          endpoint.searchParams.delete("archived");
          if (change.id) endpoint.searchParams.set("folder", change.id);
          else endpoint.searchParams.delete("folder");
        }
        const response = await fetch(endpoint, {
          credentials: "same-origin",
          cache: "no-store",
        });
        if (!response.ok || generation !== refreshGeneration || (!force && sidebarInput.value.trim())) return;
        const html = await response.text();
        if (generation !== refreshGeneration || (!force && sidebarInput.value.trim())) return;
        const snapshot = new DOMParser().parseFromString(html, "text/html");
        const next = snapshot.getElementById("chatList");
        if (!next || next.dataset.accountId !== chatList.dataset.accountId ||
            (change && next.dataset.folderId !== change.id)) return false;
        if (change) updateFolderScope(next, change);
        // The sidebar snapshot is also the lightweight avatar directory for
        // visible conversations. Reuse it to refresh open search/forward
        // results and other mounted surfaces, not only the sidebar itself.
        next.querySelectorAll("[data-avatar-user-id]").forEach((node) => {
          window.SovietgramAvatarSync?.updateUser(
            node.dataset.avatarUserId,
            node.tagName === "IMG" ? node.getAttribute("src") || "" : "",
            node.textContent || "?",
          );
        });
        next.querySelectorAll("[data-avatar-chat-id]").forEach((node) => {
          window.SovietgramAvatarSync?.updateChat(
            node.dataset.avatarChatId,
            node.tagName === "IMG" ? node.getAttribute("src") || "" : "",
            node.textContent || "?",
          );
        });
        next.querySelectorAll("[data-chat-row]").forEach((row) => {
          // DOMParser's detached document may not have the page's base URL.
          const href = row.getAttribute("href");
          if (href && new URL(href, window.location.href).pathname === window.location.pathname) row.classList.add("is-active");
        });
        for (const name of ["archiveCount","archiveUnread","archiveLoudUnread","archiveHidden"]) {
          chatList.dataset[name] = next.dataset[name] || "";
        }
        const tabs = document.getElementById("chatFolderTabs"), nextTabs = snapshot.getElementById("chatFolderTabs");
        if (tabs && nextTabs) {
          const offset = { left: tabs.scrollLeft, top: tabs.scrollTop };
          const focusedTab = tabs.contains(document.activeElement)
            ? document.activeElement.getAttribute("data-folder-tab") : null;
          tabs.replaceChildren(...nextTabs.childNodes);
          tabs.hidden = nextTabs.hidden;
          tabs.dataset.hasFolders = nextTabs.dataset.hasFolders;
          tabs.scrollLeft = offset.left;
          tabs.scrollTop = offset.top;
          if (!change && focusedTab !== null) {
            tabs.querySelector(`a[data-folder-tab="${CSS.escape(focusedTab)}"]`)?.focus({ preventScroll: true });
          }
          if (change) {
            const active = tabs.querySelector('[aria-current="page"]');
            if (change.focus) active?.focus({ preventScroll: true });
            active?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
          }
        }
        chatList.replaceChildren(...next.childNodes);
        chatList.classList.toggle("chat-list--empty", next.classList.contains("chat-list--empty"));
        if (change) chatList.scrollTop = 0;
        applyLocalChatFilter();
        window.SovietgramArchive?.onRefresh();
        return true;
      } catch (_error) {
        // Transient connection failures must not interrupt the conversation.
        return false;
      } finally {
        if (generation === refreshGeneration) {
          sidebarRefreshBusy = false;
          switching = false;
        }
      }
    }
    function updateFolderScope(next, { id, history: addHistory }) {
      const url = new URL(location.href);
      url.searchParams.delete("archived");
      if (id) {
        url.searchParams.set("folder", id);
        url.searchParams.delete("chats");
      } else {
        url.searchParams.delete("folder");
        if (document.querySelector(".conversation--chat")) url.searchParams.set("chats", "all");
      }
      if (addHistory && url.href !== location.href) history.pushState({ ...(history.state || {}) }, "", url);
      chatTools.dataset.folderId = id;
      chatList.dataset.folderId = id;
      chatList.dataset.folderName = next.dataset.folderName;
      chatList.dataset.refreshUrl = next.dataset.refreshUrl;
      chatList.setAttribute("aria-label", next.getAttribute("aria-label") || "Чаты");
      sidebarInput.value = "";
      const searchUrl = new URL(sidebarInput.dataset.globalSearchUrl, location.origin);
      searchUrl.searchParams.delete("archived");
      if (id) searchUrl.searchParams.set("folder", id);
      else searchUrl.searchParams.delete("folder");
      sidebarInput.dataset.globalSearchUrl = searchUrl.pathname + searchUrl.search;
      resetSidebarSearch();
      if (sidebarInput.closest(".is-mobile-search")) document.getElementById("mobileSearchToggle")?.click();
      const title = document.querySelector(".mobile-chat-title");
      if (title) title.textContent = next.dataset.folderName || "Sovietgram";
      const allRead = document.getElementById("markAllChatsReadForm");
      if (allRead?.elements.folder_id) {
        allRead.elements.folder_id.value = id;
        const button = allRead.querySelector("button");
        const label = id ? "Прочитать папку" : "Прочитать все чаты, включая архив";
        button.setAttribute("aria-label", label);
        button.title = label;
      }
      const home = new URL(chatTools.dataset.homeUrl, location.origin);
      if (id) home.searchParams.set("folder", id);
      const back = document.querySelector(".mobile-back");
      if (back) back.href = home.pathname + home.search;
      const archiveReturn = document.getElementById("chatHeaderArchiveReturn");
      if (archiveReturn) {
        if (!id && archiveReturn.dataset.membershipArchived === "true") home.searchParams.set("archived", "1");
        archiveReturn.value = home.pathname + home.search;
      }
      const mainPin = document.getElementById("chatHeaderMainPin");
      if (mainPin) mainPin.hidden = Boolean(id);
      window.SovietgramArchive?.setFolder?.(id);
      loadChatFilter();
    }
    window.SovietgramSidebar = {
      refresh: () => refreshSidebar(true),
      switchFolder(id, { history = true, focus = false } = {}) {
        if (!chatTools || chatTools.dataset.archived === "true" || !/^\d*$/.test(id) ||
            window.SovietgramArchive?.canSwitchFolder?.() === false) return Promise.resolve(false);
        if (id === chatTools.dataset.folderId && !switching) return Promise.resolve(true);
        return refreshSidebar(true, { id, history, focus });
      },
    };
    window.setInterval(refreshSidebar, 5000);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refreshSidebar();
    });
  }

  const rowMenu = document.getElementById("sidebarChatContext");
  const rowForm = document.getElementById("sidebarChatReadForm");
  const rowAction = document.getElementById("sidebarChatReadAction");
  const rowNext = document.getElementById("sidebarChatReadNext");
  const rowLabel = document.getElementById("sidebarChatReadLabel");
  const rowButton = document.getElementById("sidebarChatReadButton");
  let menuAnchor = null;

  function closeRowMenu(restoreFocus = false) {
    if (rowMenu) rowMenu.hidden = true;
    if (restoreFocus && menuAnchor?.isConnected) menuAnchor.focus();
    menuAnchor = null;
  }

  function openRowMenu(row, x, y) {
    if (!rowMenu || !rowForm || !rowAction || !rowNext || !rowLabel || !rowButton || !row.dataset.readActionUrl) return;
    menuAnchor = row;
    const unread = row.dataset.chatUnread === "true";
    rowForm.action = row.dataset.readActionUrl;
    rowAction.value = unread ? "mark_read" : "mark_unread";
    rowLabel.textContent = unread ? "Отметить прочитанным" : "Отметить непрочитанным";
    rowMenu.querySelector('[data-read-menu-icon="read"]').hidden = !unread;
    rowMenu.querySelector('[data-read-menu-icon="unread"]').hidden = unread;
    // Marking the open chat unread leaves it, preventing its visible read
    // acknowledgement from immediately removing the personal reminder.
    const current = window.location.pathname;
    const selected = new URL(row.href, window.location.origin).pathname === current;
    rowNext.value = !unread && selected ? "" : current + window.location.search;
    rowMenu.hidden = false;
    window.SovietgramArchive?.prepareRowMenu(row);
    const rect = rowMenu.getBoundingClientRect();
    rowMenu.style.left = Math.max(6, Math.min(x, window.innerWidth - rect.width - 6)) + "px";
    rowMenu.style.top = Math.max(6, Math.min(y, window.innerHeight - rect.height - 6)) + "px";
    rowButton.focus({ preventScroll: true });
  }

  if (chatList && rowMenu) {
    window.SovietgramSidebar = { ...window.SovietgramSidebar, openRowMenu, closeRowMenu };
    chatList.addEventListener("contextmenu", event => {
      const row = event.target.closest?.("[data-chat-row]");
      if (!row) return;
      event.preventDefault();
      const rect = row.getBoundingClientRect();
      openRowMenu(row, event.clientX || rect.left + 12, event.clientY || rect.bottom);
    });
    chatList.addEventListener("keydown", event => {
      if (event.key !== "ContextMenu" && !(event.shiftKey && event.key === "F10")) return;
      const row = event.target.closest?.("[data-chat-row]");
      if (!row) return;
      event.preventDefault();
      const rect = row.getBoundingClientRect();
      openRowMenu(row, rect.left + 12, rect.bottom);
    });
    chatList.addEventListener("scroll", () => closeRowMenu(), { passive: true });
    window.addEventListener("resize", () => closeRowMenu());
    document.addEventListener("pointerdown", event => {
      if (!rowMenu.hidden && !rowMenu.contains(event.target)) closeRowMenu();
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && !rowMenu.hidden) {
        event.preventDefault();
        event.stopImmediatePropagation();
        closeRowMenu(true);
      }
    }, true);
  }

  const allRead = document.getElementById("markAllChatsReadForm");
  let markAllPending = false;
  allRead?.addEventListener("submit", async event => {
    if (markAllPending) {
      event.preventDefault();
      return;
    }
    const archived = chatTools?.dataset.archived === "true";
    if (archived && window.SovietgramArchive) {
      event.preventDefault();
      void window.SovietgramArchive.readAll();
      return;
    }
    const prompt = archived ? "Отметить все чаты в архиве прочитанными?"
      : chatTools?.dataset.folderId ? "Отметить все чаты этой папки прочитанными?"
        : "Отметить все чаты, включая архив, прочитанными?";
    if (!window.confirm(prompt)) {
      event.preventDefault();
      return;
    }
    if (!window.fetch) return;
    event.preventDefault();
    markAllPending = true;
    const button = allRead.querySelector('button[type="submit"]');
    if (button) button.disabled = true;
    try {
      const response = await fetch(allRead.action, {
        method: "POST",
        body: new FormData(allRead),
        credentials: "same-origin",
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      const result = await response.json();
      if (!response.ok || !result.ok) throw new Error();
      toast(result.message);
      await window.SovietgramSidebar?.refresh();
    } catch (_error) {
      toast("Не удалось отметить чаты прочитанными.");
    } finally {
      if (button) button.disabled = false;
      markAllPending = false;
    }
  });

  document.addEventListener("click", (event) => {
    if (!sidebarResults || sidebarResults.hidden) return;
    if (event.target === sidebarInput || sidebarResults.contains(event.target)) return;
    sidebarResults.hidden = true;
  });

})();
