/* Folder tabs on phones, a folder rail on desktop and a context menu for both. */
(() => {
  const tabs = document.getElementById("chatFolderTabs");
  const shell = document.querySelector(".app-shell");
  const menu = document.getElementById("chatFolderTabMenu");
  const list = document.getElementById("chatList");
  const tools = document.getElementById("sidebarChatTools");
  const allRead = document.getElementById("markAllChatsReadForm");
  if (!tabs || !shell || !menu || !list || !tools || !allRead) return;

  const desktop = window.matchMedia("(min-width: 821px) and (min-height: 541px), (min-width: 1101px)");
  const placementKey = "sovietgram.folder-placement." + list.dataset.accountId;
  let target = null;
  let press = null;
  let suppressClickUntil = 0;
  let requested = 0;
  let dragged = null;
  let dragging = false;
  const links = () => [...tabs.querySelectorAll("a[data-folder-tab]")];
  const actionButton = (action) => menu.querySelector(`[data-folder-tab-action="${action}"]`);
  let usePopover = typeof menu.showPopover === "function";
  function setPlacement(value, remember) {
    shell.dataset.foldersPlacement = value === "top" ? "top" : "side";
    if (remember) {
      try { localStorage.setItem(placementKey, shell.dataset.foldersPlacement); } catch (_error) {}
    }
  }
  try { setPlacement(localStorage.getItem(placementKey), false); } catch (_error) {}

  function contextOpen() { return !menu.hidden; }
  function restoreFocus() {
    if (!target) return;
    links().find(link => link.dataset.folderTab === target.id)?.focus({ preventScroll: true });
  }
  function closeContext(restore = false) {
    if (usePopover && menu.matches(":popover-open")) menu.hidePopover();
    menu.hidden = true;
    if (restore) restoreFocus();
  }
  function showContext(tab, x, y) {
    if (!tab || tabs.hidden) return;
    closeContext();
    target = { id: tab.dataset.folderTab, label: tab.dataset.folderName || "Все чаты", updates: tab.dataset.folderUpdates };
    actionButton("edit").hidden = !target.id;
    actionButton("updates").hidden = !target.updates;
    actionButton("placement").hidden = !desktop.matches;
    actionButton("placement").firstElementChild.textContent = shell.dataset.foldersPlacement === "top"
      ? "Показывать папки сбоку" : "Показывать папки сверху";
    menu.hidden = false;
    if (usePopover) {
      try { menu.showPopover(); } catch (_error) { usePopover = false; menu.removeAttribute("popover"); }
    }
    const rect = menu.getBoundingClientRect();
    menu.style.left = Math.max(6, Math.min(x, innerWidth - rect.width - 6)) + "px";
    menu.style.top = Math.max(6, Math.min(y, innerHeight - rect.height - 6)) + "px";
    menu.querySelector("button:not([hidden])")?.focus({ preventScroll: true });
  }
  function plainClick(event) {
    return event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
  }
  async function switchFolder(id, options) {
    if (!window.SovietgramSidebar?.switchFolder) return;
    const generation = ++requested;
    tabs.setAttribute("aria-busy", "true");
    closeContext();
    try {
      const ok = await window.SovietgramSidebar.switchFolder(id, options);
      if (!ok && generation === requested) {
        window.showToast?.("Не удалось открыть папку.");
      }
    } finally {
      if (generation === requested) tabs.removeAttribute("aria-busy");
    }
  }

  tabs.addEventListener("click", (event) => {
    const tab = event.target.closest("a[data-folder-tab]");
    if (!tab || !plainClick(event) || !window.SovietgramSidebar?.switchFolder) return;
    event.preventDefault();
    if (performance.now() < suppressClickUntil) return;
    void switchFolder(tab.dataset.folderTab, { focus: true });
  });
  tabs.addEventListener("contextmenu", (event) => {
    const tab = event.target.closest("a[data-folder-tab]");
    if (!tab) return;
    event.preventDefault();
    const rect = tab.getBoundingClientRect();
    showContext(tab, event.clientX || rect.left, event.clientY || rect.bottom);
  });
  tabs.addEventListener("keydown", (event) => {
    const tab = event.target.closest("a[data-folder-tab]");
    if (!tab) return;
    const rect = tab.getBoundingClientRect();
    if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
      event.preventDefault();
      showContext(tab, rect.left + 6, rect.bottom);
      return;
    }
    const rows = links();
    const index = rows.indexOf(tab);
    const vertical = desktop.matches && shell.dataset.foldersPlacement !== "top";
    let next;
    if (event.key === (vertical ? "ArrowDown" : "ArrowRight")) next = rows[index + 1];
    if (event.key === (vertical ? "ArrowUp" : "ArrowLeft")) next = rows[index - 1];
    if (event.key === "Home") next = rows[0];
    if (event.key === "End") next = rows.at(-1);
    if (next) {
      event.preventDefault();
      next.focus();
    }
  });

  function cancelPress() {
    if (!press) return;
    clearTimeout(press.timer);
    press = null;
  }
  tabs.addEventListener("pointerdown", (event) => {
    cancelPress();
    const tab = event.target.closest("a[data-folder-tab]");
    if (!tab || event.pointerType !== "touch") return;
    const x = event.clientX, y = event.clientY;
    press = { x, y, timer: setTimeout(() => {
      if (!tab.isConnected) return;
      suppressClickUntil = performance.now() + 1000;
      showContext(tab, x, y);
    }, 500) };
  });
  tabs.addEventListener("pointermove", (event) => {
    if (press && Math.hypot(event.clientX - press.x, event.clientY - press.y) > 10) cancelPress();
  });
  tabs.addEventListener("pointerup", cancelPress);
  tabs.addEventListener("pointercancel", cancelPress);
  tabs.addEventListener("pointerleave", cancelPress);
  document.addEventListener("pointerdown", (event) => {
    if (contextOpen() && !menu.contains(event.target) && !tabs.contains(event.target)) closeContext();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && contextOpen()) {
      event.preventDefault();
      event.stopImmediatePropagation();
      closeContext(true);
    }
  }, true);
  window.addEventListener("resize", () => closeContext());
  tabs.addEventListener("scroll", () => closeContext(), { passive: true });

  menu.addEventListener("click", async (event) => {
    const action = event.target.closest("[data-folder-tab-action]")?.dataset.folderTabAction;
    if (!action || !target) return;
    const { id, label, updates } = target;
    closeContext(true);
    if (action === "edit" || action === "settings") {
      const manager = window.SovietgramFolders;
      if (action === "edit" && manager?.edit) manager.edit(id);
      else if (manager?.open) manager.open();
      else tabs.querySelector("[data-manage-folders]")?.click();
    } else if (action === "updates" && updates) {
      showUpdates(updates);
    } else if (action === "placement") {
      setPlacement(shell.dataset.foldersPlacement === "top" ? "side" : "top", true);
    } else if (action === "read" && window.confirm(id
      ? `Отметить чаты папки «${label}» прочитанными?`
      : "Отметить все чаты, включая архив, прочитанными?")) {
      const fields = new FormData(allRead);
      fields.delete("scope");
      fields.set("folder_id", id);
      try {
        const response = await fetch(allRead.action, {
          method: "POST", body: fields, headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        const result = await response.json();
        if (!response.ok || !result.ok) throw new Error();
        window.showToast?.(result.message);
        await window.SovietgramSidebar?.refresh();
      } catch (_error) {
        window.showToast?.("Не удалось отметить папку прочитанной.");
      }
    }
  });

  function showUpdates(url) {
    if (!window.SovietgramFolderShare?.open(url)) window.location.assign(url);
  }
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-folder-updates-open]");
    if (!link || !plainClick(event)) return;
    if (window.SovietgramFolderShare?.open(link.href)) event.preventDefault();
  });
  document.addEventListener("sovietgram:folder-share-changed", () => void window.SovietgramSidebar?.refresh());

  function clearDropMark() {
    tabs.querySelectorAll("[data-folder-drop]").forEach(node => delete node.dataset.folderDrop);
  }
  function dropEdge(tab, event) {
    const bounds = tab.getBoundingClientRect();
    const vertical = shell.dataset.foldersPlacement !== "top";
    return (vertical ? event.clientY < bounds.top + bounds.height / 2
      : event.clientX < bounds.left + bounds.width / 2) ? "before" : "after";
  }
  tabs.addEventListener("dragstart", (event) => {
    const id = event.target.closest("a[data-folder-tab]")?.dataset.folderTab;
    if (!desktop.matches || !id || dragging || !event.dataTransfer) return;
    dragged = id;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("application/x-sovietgram-folder", id);
  });
  tabs.addEventListener("dragover", (event) => {
    const tab = event.target.closest("a[data-folder-tab]");
    if (!dragged || !tab?.dataset.folderTab || tab.dataset.folderTab === dragged) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    clearDropMark();
    tab.dataset.folderDrop = dropEdge(tab, event);
  });
  tabs.addEventListener("dragleave", (event) => {
    if (!tabs.contains(event.relatedTarget)) clearDropMark();
  });
  tabs.addEventListener("dragend", () => {
    dragged = null;
    clearDropMark();
  });
  tabs.addEventListener("drop", async (event) => {
    const tab = event.target.closest("a[data-folder-tab]");
    const id = dragged;
    const targetId = tab?.dataset.folderTab;
    if (!id || !targetId || id === targetId || dragging) return;
    event.preventDefault();
    const after = dropEdge(tab, event) === "after";
    clearDropMark();
    dragged = null;
    const previous = links().map(link => link.dataset.folderTab).filter(Boolean);
    const order = previous.filter(value => value !== id);
    order.splice(order.indexOf(targetId) + Number(after), 0, id);
    if (order.every((value, i) => value === previous[i])) return;
    const editor = document.getElementById("chatFoldersDialog");
    const csrf = allRead.elements.csrfmiddlewaretoken?.value;
    if (!editor?.dataset.url || !csrf) return;
    dragging = true;
    try {
      const response = await fetch(editor.dataset.url, {
        method: "POST",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body: new URLSearchParams({
          csrfmiddlewaretoken: csrf, account_id: list.dataset.accountId, action: "reorder",
          payload: JSON.stringify({ order: order.map(Number), previous_order: previous.map(Number) }),
        }),
      });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || "Не удалось изменить порядок папок.");
      window.showToast?.("Порядок папок сохранён.");
    } catch (error) {
      window.showToast?.(error.message);
    } finally {
      dragging = false;
      await window.SovietgramSidebar?.refresh();
    }
  });

  window.addEventListener("popstate", () => {
    if (tabs.hidden || !window.SovietgramSidebar?.switchFolder) return;
    const url = new URL(location.href);
    const id = url.searchParams.get("folder") || "";
    if (!url.searchParams.has("archived") && id !== tools.dataset.folderId) {
      void switchFolder(id, { history: false });
    }
  });
  window.SovietgramFolderNav = {
    swipe(dx) {
      if (desktop.matches || tabs.hidden || tabs.dataset.hasFolders !== "true" ||
          document.querySelector(".sidebar.is-mobile-search")) return false;
      const rows = links();
      const index = rows.findIndex(tab => tab.dataset.folderTab === tools.dataset.folderId);
      const next = index < 0 ? null : rows[index + (dx < 0 ? 1 : -1)];
      if (next) void switchFolder(next.dataset.folderTab, { focus: false });
      // With tabs enabled, horizontal gestures never archive a chat.
      return true;
    },
  };
})();
