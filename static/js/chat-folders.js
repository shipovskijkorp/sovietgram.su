/* Personal folders: settings, editor, selection screens and membership. */
(() => {
  const categories = {contacts:"Контакты",noncontacts:"Не из контактов",groups:"Группы",channels:"Каналы",bots:"Боты",saved:"Избранное"};
  const flags = {exclude_muted:"Без уведомлений",exclude_read:"Прочитанные",exclude_archived:"В архиве"};
  const fallbackIcons = ["","📁","💬","👤","👥","📢","⭐","🆕","✅","💼","🎮","💡","🔔","🔖","🏠"];
  const iconLabels = ["По умолчанию","Папка","Чат","Контакты","Группа","Канал","Звезда","Новое","Галочка","Работа","Игры","Идея","Уведомления","Закладка","Дом"];
  const colorLabels = ["Красный","Оранжевый","Коричневый","Зелёный","Бирюзовый","Синий","Фиолетовый"];
  const LIMIT_CHATS = 200;
  function modeOf(folder, id) {
    return folder.excluded.includes(id) ? "exclude" : folder.included.includes(id) || folder.pinned?.includes(id) ? "include" : "auto";
  }
  function matches(folder, chat) {
    const mode = modeOf(folder, chat.id);
    return mode === "include" || mode !== "exclude" && folder.categories.includes(chat.category)
      && !(folder.exclude_muted && chat.muted && (chat.archived || !chat.mentioned))
      && !(folder.exclude_read && !(chat.unread || chat.mentioned))
      && !(folder.exclude_archived && chat.archived);
  }
  function changeMode(included, excluded, id, mode) {
    const inc = included.filter(pk => pk !== id), exc = excluded.filter(pk => pk !== id);
    if (mode === "include") inc.push(id);
    if (mode === "exclude") exc.push(id);
    if (inc.length > LIMIT_CHATS || exc.length > LIMIT_CHATS) throw new Error("Не более 200 чатов в каждом списке.");
    return {included:inc, excluded:exc};
  }
  window.SovietgramFolderHelpers = {modeOf,matches,changeMode};
  const $ = id => document.getElementById(id);
  const el = (tag, cls = "", content = "") => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (content) node.textContent = content;
    return node;
  };
  const dialog = $("chatFoldersDialog");
  if (!dialog) return;
  const listPane = $("chatFoldersListPane"), editor = $("chatFoldersEditor"), memberPane = $("chatFolderMembershipPane");
  const pickerPane = $("chatFolderPickerPane"), confirmPane = $("chatFolderConfirmPane");
  const list = $("chatFoldersList"), choices = $("chatFolderChatChoices"), memberChoices = $("chatFolderMembershipChoices");
  const name = $("chatFolderName"), search = $("chatFolderSearch"), title = $("chatFoldersTitle"), errorNode = $("chatFoldersError");
  const tagToggle = $("chatFolderShowTags");
  const csrf = document.querySelector("[name='csrfmiddlewaretoken']")?.value || "";
  const panes = {list:listPane,edit:editor,picker:pickerPane,membership:memberPane,confirm:confirmPane};
  let folders = [], chats = [], suggested = [], config = {};
  let screen = "list", editing = null, draft = null, picker = null, confirmation = null, membershipChat = null;
  let order = null, dragging = null, openActions = null, busy = false, generation = 0;
  let opener = null, focusFolder = null, shareChanged = false;
  const maxFolders = () => config.max_folders || 20;
  const maxName = () => config.max_name_length || 32;
  function error(value = "") { errorNode.textContent = value; errorNode.hidden = !value; }
  function toast(value) { window.showToast?.(value); }
  function screenTitle() {
    return {list:"Папки чатов",edit:editing ? "Изменить папку" : "Новая папка",
      picker:picker?.kind === "include" ? "Добавить чаты" : "Исключить чаты",
      membership:"Папки чата",confirm:confirmation?.discard ? "Несохранённые изменения" : "Удалить папку"}[screen];
  }
  function pane(which, focus = true) {
    screen = which;
    for (const [key,node] of Object.entries(panes)) node.hidden = key !== which;
    $("chatFoldersBack").hidden = which === "list";
    $("chatFolderSave").hidden = which !== "edit";
    $("chatFolderPickerDone").hidden = which !== "picker";
    title.textContent = screenTitle();
    dialog.querySelector(".folder-dialog-body").scrollTop = 0;
    if (focus) title.focus({preventScroll:true});
  }
  function setBusy(value) {
    busy = value;
    dialog.setAttribute("aria-busy", String(value));
    if (value) dialog.querySelector(".folder-dialog-body").inert = true;
    else dialog.querySelector(".folder-dialog-body").inert = false;
    $("chatFoldersClose").disabled = value;
    $("chatFoldersBack").disabled = value;
    $("chatFolderSave").disabled = value;
    $("chatFolderPickerDone").disabled = value;
  }
  async function request(action,payload = {}) {
    const url = new URL(dialog.dataset.url,window.location.origin);
    const options = {credentials:"same-origin",cache:"no-store",headers:{"X-Requested-With":"XMLHttpRequest"}};
    if (action) {
      const data = new FormData();
      for (const [key,value] of Object.entries({csrfmiddlewaretoken:csrf,account_id:dialog.dataset.accountId,action,payload:JSON.stringify(payload)})) data.append(key,value);
      options.method = "POST"; options.body = data;
    } else url.searchParams.set("account_id",dialog.dataset.accountId);
    const response = await fetch(url,options);
    const result = await response.json().catch(() => ({}));
    if (!response.ok || !result.ok || !action && String(result.account_id) !== dialog.dataset.accountId) {
      const failure = new Error(result.error || "Не удалось загрузить папки.");
      failure.status = response.status;
      throw failure;
    }
    return result;
  }
  async function load() {
    config = await request();
    folders = config.folders || []; chats = config.chats || []; suggested = config.suggested || [];
    if (tagToggle) tagToggle.checked = Boolean(config.show_tags);
  }
  function button(label, action, cls = "") {
    const node = el("button",cls,label); node.type = "button";
    node.addEventListener("click",action); return node;
  }
  function iconButton(symbol,label,action) {
    const node = button(symbol,action,"folder-icon-button");
    node.title = label; node.setAttribute("aria-label",label); return node;
  }
  function folderSymbol(folder) {
    const node = el("span","folder-symbol",folder.icon || "📁"); node.setAttribute("aria-hidden","true");
    if (Number.isInteger(folder.color)) node.dataset.color = folder.color;
    return node;
  }
  function labelAndMeta(label,meta) {
    const copy = el("span","folder-row-copy");
    copy.append(el("strong","",label));
    if (meta) copy.append(el("small","",meta));
    return copy;
  }
  function numbered(count, forms) {
    const last = count % 10, modulo = count % 100;
    return count + " " + forms[last === 1 && modulo !== 11 ? 0 : last >= 2 && last <= 4 && (modulo < 12 || modulo > 14) ? 1 : 2];
  }
  function canShare(folder) {
    if (folder.imported || folder.categories.length || folder.excluded.length || Object.keys(flags).some(flag => folder[flag])) return false;
    return chats.some(chat => modeOf(folder,chat.id) === "include" && (chat.can_share_folder ?? ["groups","channels"].includes(chat.category)));
  }
  function explicitOnly(folder) { return folder?.imported || folder?.has_share_links; }
  function shareUrl(folder) { return dialog.dataset.shareUrl.replace("/0/","/" + folder.id + "/"); }
  function openShare(url) {
    if (!window.SovietgramFolderShare?.open(url)) window.location.assign(url);
  }
  function openFolder(folder) { window.location.assign(dialog.dataset.homeUrl + "?folder=" + folder.id); }
  function actionList(card, folder, toggle) {
    const actions = el("div","folder-row-actions");
    actions.id = "chatFolderActions-" + folder.id; actions.hidden = true;
    actions.append(button("Открыть папку", () => openFolder(folder)),button("Изменить", () => openEditor(folder)));
    if (folder.imported && folder.has_share_updates && folder.updates_url) {
      actions.append(button("Новые чаты", () => openShare(folder.updates_url)));
    }
    if (canShare(folder) || folder.has_share_links) actions.append(button("Поделиться", () => openShare(shareUrl(folder))));
    actions.append(button("Удалить", () => openConfirm(folder), "folder-danger"));
    toggle.setAttribute("aria-controls",actions.id);
    card.append(actions);
    return actions;
  }
  function resetActions(focus = false) {
    if (!openActions) return;
    const {actions,toggle} = openActions;
    actions.hidden = true; toggle.setAttribute("aria-expanded","false");
    if (focus) toggle.focus();
    openActions = null;
  }
  function renderList() {
    resetActions();
    list.replaceChildren();
    const displayed = order ? order.map(id => folders.find(folder => folder.id === id)).filter(Boolean) : folders;
    if (!displayed.length) list.append(el("p","folder-hint folder-empty","У вас пока нет папок."));
    displayed.forEach((folder,index) => {
      const card = el("article","folder-card"); card.dataset.folderCardId = folder.id; card.setAttribute("role","listitem");
      const row = el("div","folder-row");
      const count = folder.chat_count ?? chats.filter(chat => matches(folder,chat)).length;
      const pinned = folder.pinned?.length || 0;
      const details = numbered(count,["чат","чата","чатов"]) + (pinned ? " · " + pinned + " закр." : "");
      if (order) {
        const handle = el("span","folder-drag-handle","⠿"); handle.setAttribute("aria-hidden","true");
        const identity = el("span","folder-row-ident"); identity.append(handle,folderSymbol(folder),labelAndMeta(folder.name,details));
        const up = iconButton("↑","Переместить выше: " + folder.name, () => moveFolder(index,index - 1,folder.id,"up"));
        const down = iconButton("↓","Переместить ниже: " + folder.name, () => moveFolder(index,index + 1,folder.id,"down"));
        up.disabled = index === 0; down.disabled = index === displayed.length - 1;
        up.dataset.move = "up"; down.dataset.move = "down";
        row.append(identity,up,down);
        handle.draggable = true;
        handle.addEventListener("dragstart",event => {
          dragging = folder.id;
          event.dataTransfer.effectAllowed = "move";
          event.dataTransfer.setData("text/plain",String(folder.id));
          card.classList.add("is-dragging");
        });
        handle.addEventListener("dragend",() => { dragging = null; card.classList.remove("is-dragging"); });
        card.addEventListener("dragover",event => {
          if (dragging !== null && dragging !== folder.id) { event.preventDefault(); event.dataTransfer.dropEffect = "move"; }
        });
        card.addEventListener("drop",event => {
          if (dragging === null) return;
          event.preventDefault(); moveFolder(order.indexOf(dragging),index); dragging = null;
        });
      } else {
        const open = button("", () => openEditor(folder),"folder-row-ident");
        open.append(folderSymbol(folder), labelAndMeta(folder.name,details));
        open.setAttribute("aria-label","Изменить папку " + folder.name);
        const toggle = iconButton("⋯","Действия с папкой " + folder.name, () => {
          const wasOpen = openActions?.toggle === toggle;
          resetActions();
          if (wasOpen) return;
          const actions = $(toggle.getAttribute("aria-controls"));
          actions.hidden = false; toggle.setAttribute("aria-expanded","true");
          openActions = {actions,toggle};
        });
        toggle.setAttribute("aria-expanded","false");
        if (folder.has_share_updates) toggle.classList.add("folder-has-updates");
        row.append(open,toggle);
        card.append(row); actionList(card,folder,toggle);
      }
      if (!row.parentElement) card.append(row);
      list.append(card);
    });
    $("chatFoldersNew").hidden = Boolean(order);
    $("chatFoldersNew").disabled = folders.length >= maxFolders();
    $("chatFoldersReorder").hidden = Boolean(order) || folders.length < 2;
    $("chatFoldersReorderHint").hidden = !order;
    $("chatFoldersReorderActions").hidden = !order;
    renderSuggested();
  }
  function renderSuggested() {
    const area = $("chatFoldersSuggested"), host = $("chatFoldersSuggestedPane");
    area.replaceChildren();
    host.hidden = Boolean(order) || !suggested.length || folders.length >= maxFolders();
    if (host.hidden) return;
    for (const preset of suggested) {
      const row = el("div","folder-row folder-suggested-row"); row.setAttribute("role","listitem");
      const info = el("span","folder-row-ident");
      info.append(folderSymbol(preset),labelAndMeta(preset.name,preset.description));
      const add = button("Добавить",() => void mutate("create",null,toPayload(preset)),"folder-text-button");
      add.setAttribute("aria-label","Добавить папку " + preset.name);
      row.append(info,add); area.append(row);
    }
  }
  function showList(focus = true) {
    editing = null; membershipChat = null; draft = null; picker = null; confirmation = null; order = null;
    pane("list",focus); renderList();
    if (focusFolder !== null) {
      list.querySelector('[data-folder-card-id="' + focusFolder + '"] .folder-row-ident')?.focus();
      focusFolder = null;
    }
  }
  function moveFolder(from,to,id = null,direction = null) {
    if (from < 0 || !order || to < 0 || to >= order.length || from === to) return;
    order.splice(to,0,order.splice(from,1)[0]);
    renderList();
    if (id !== null) {
      const card = list.querySelector('[data-folder-card-id="' + id + '"]');
      const preferred = card?.querySelector('[data-move="' + direction + '"]:not(:disabled)');
      (preferred || card?.querySelector("[data-move]:not(:disabled)"))?.focus();
    }
  }
  function beginReorder() {
    order = folders.map(folder => folder.id); error(); renderList();
    list.querySelector("[data-move]:not(:disabled)")?.focus();
  }
  function blankDraft(folder) {
    const base = folder || {name:"",categories:[],included:[],excluded:[],pinned:[],icon:"",color:null};
    return {...base,categories:[...base.categories],included:[...base.included],excluded:[...base.excluded],pinned:[...(base.pinned || [])]};
  }
  function toPayload(source) {
    const values = {name:source.name.trim(),categories:source.categories,included:source.included,excluded:source.excluded,
      icon:source.icon || "",color:source.color ?? null};
    for (const flag of Object.keys(flags)) values[flag] = Boolean(source[flag]);
    if (source.id) Object.assign(values,{id:source.id,revision:source.revision});
    return values;
  }
  function updateName() {
    const count = [...name.value].length;
    $("chatFolderNameLimit").textContent = count + "/" + maxName();
    const failure = count > maxName() && name.value !== editing?.name;
    name.setCustomValidity(failure ? "Название папки: не более " + maxName() + " символов." : "");
    draft.name = name.value;
  }
  function openEditor(folder = null) {
    editing = folder; draft = blankDraft(folder); membershipChat = null;
    focusFolder = folder?.id ?? null;
    name.value = draft.name; updateName();
    error(); renderEditor(); pane("edit", Boolean(folder));
    if (!folder) name.focus();
  }
  function summary(where, automatic, manual, pinned) {
    where.replaceChildren();
    const group = (heading, values) => {
      if (!values.length) return;
      const box = el("div","folder-summary-group");
      box.append(el("p","folder-hint",heading));
      const pills = el("ul","folder-chip-list");
      values.slice(0,8).forEach(value => pills.append(el("li","folder-chip",value)));
      if (values.length > 8) pills.append(el("li","folder-chip", "Ещё " + (values.length - 8)));
      box.append(pills); where.append(box);
    };
    group("Типы и правила",automatic);
    const picked = new Set(manual);
    group("Выбраны вручную",chats.filter(chat => picked.has(chat.id)).map(chat => chat.name + (pinned?.includes(chat.id) ? " · закреплён" : "")));
  }
  function radio(group,value,label,selected,change,visual = label) {
    const wrapper = el("label","folder-swatch");
    const input = el("input"); input.type = "radio"; input.name = group; input.value = value; input.checked = selected;
    input.setAttribute("aria-label",label); input.addEventListener("change",change);
    const tile = el("span","folder-swatch-tile",visual);
    tile.setAttribute("aria-hidden","true"); wrapper.title = label;
    wrapper.append(input,tile); return wrapper;
  }
  function renderEditor() {
    const auto = Object.keys(flags).filter(flag => draft[flag]).map(flag => flags[flag]);
    summary($("chatFolderIncludedSummary"),draft.categories.map(key => categories[key] || key),[...new Set([...draft.included,...draft.pinned])],draft.pinned);
    summary($("chatFolderExcludedSummary"),auto,draft.excluded);
    $("chatFolderExclude").closest(".folder-panel").hidden = explicitOnly(editing) && !auto.length && !draft.excluded.length;
    const iconList = $("chatFolderIcons"), colorList = $("chatFolderColors");
    iconList.replaceChildren(); colorList.replaceChildren();
    (config.icons || fallbackIcons).forEach(icon => {
      const label = iconLabels[fallbackIcons.indexOf(icon)] || icon;
      iconList.append(radio("folderIcon",icon,label,(draft.icon || "") === icon,() => {draft.icon = icon;}, icon || "–"));
    });
    [null,...(config.colors || [0,1,2,3,4,5,6])].forEach(color => {
      const node = radio("folderColor",color ?? "",color === null ? "Без цвета" : colorLabels[color],(draft.color ?? null) === color,() => {draft.color = color;},"");
      node.classList.add("folder-color-swatch");
      if (color !== null) node.dataset.color = color;
      colorList.append(node);
    });
    $("chatFolderDelete").hidden = !editing;
    $("chatFolderSharePane").hidden = !editing;
    if (editing) {
      $("chatFolderShare").hidden = !canShare(editing) && !editing.has_share_links && !(editing.imported && editing.has_share_updates && editing.updates_url);
      $("chatFolderShare").textContent = editing.imported ? "Новые чаты" : "Управлять ссылками";
      $("chatFolderShareHint").textContent = editing.imported ? "Эту папку добавили по приглашению."
        : canShare(editing) ? "По ссылке можно приглашать в выбранные группы и каналы."
        : "Чтобы поделиться папкой, добавьте группы или каналы вручную и уберите фильтры и исключения.";
    }
  }
  function openPicker(kind) {
    const auto = kind === "include" ? draft.categories : Object.keys(flags).filter(flag => draft[flag]);
    picker = {kind,auto:new Set(auto),ids:new Set(kind === "include" ? [...draft.included,...draft.pinned] : draft.excluded)};
    search.value = ""; error();
    $("chatFolderPickerTypesTitle").textContent = kind === "include" ? "Типы чатов" : "Исключать автоматически";
    pane("picker"); drawPicker();
  }
  function checkRow(label,meta,initial,handler) {
    const row = el("label","folder-check-row");
    const input = el("input"); input.type = "checkbox"; input.checked = initial;
    input.addEventListener("change",() => handler(input));
    row.append(labelAndMeta(label,meta), input); return row;
  }
  function drawPicker() {
    if (!picker) return;
    const query = search.value.trim().toLocaleLowerCase("ru-RU");
    const typeLabels = picker.kind === "include" ? categories : flags;
    const typeKeys = picker.kind === "include" ? (config.categories || Object.keys(categories).filter(key => key !== "bots")) : Object.keys(flags);
    const rules = $("chatFolderPickerRules");
    rules.replaceChildren(); choices.replaceChildren();
    for (const key of typeKeys) {
      const label = typeLabels[key];
      if (!label || !label.toLocaleLowerCase("ru-RU").includes(query)) continue;
      const node = checkRow(label,"",picker.auto.has(key),input => {
        if (input.checked) picker.auto.add(key); else picker.auto.delete(key);
        refreshPickerMatches();
      });
      const field = node.querySelector("input");
      field.disabled = explicitOnly(editing) && !field.checked;
      if (picker.kind === "include") field.dataset.folderCategory = key; else field.dataset.folderFlag = key;
      rules.append(node);
    }
    $("chatFolderPickerTypes").hidden = rules.children.length === 0;
    const rows = chats.filter(chat => chat.name.toLocaleLowerCase("ru-RU").includes(query));
    for (const chat of rows) {
      const desc = [categories[chat.category],chat.archived ? "Архив" : "",chat.muted ? "Без уведомлений" : "",
      ].filter(Boolean).join(" · ");
      const row = checkRow(chat.name,desc,picker.ids.has(chat.id),input => {
        if (input.checked && picker.ids.size >= LIMIT_CHATS) {
          input.checked = false; error("Не более 200 чатов в каждом списке."); return;
        }
        if (input.checked) picker.ids.add(chat.id); else picker.ids.delete(chat.id);
        error(); renderPickerCount();
      });
      const input = row.querySelector("input");
      input.dataset.folderPickChat = chat.id;
      if (picker.kind === "exclude" && explicitOnly(editing)) input.disabled = !input.checked;
      const meta = row.querySelector("small");
      if (meta) meta.dataset.baseDescription = desc;
      choices.append(row);
    }
    if (!rows.length) choices.append(el("p","folder-hint folder-empty","Чаты не найдены."));
    refreshPickerMatches(); renderPickerCount();
  }
  function refreshPickerMatches() {
    if (picker.kind !== "include") return;
    const auto = {...draft,categories:[...picker.auto],included:[],pinned:[],excluded:[]};
    const byId = new Map(chats.map(chat => [chat.id,chat]));
    for (const check of choices.querySelectorAll("[data-folder-pick-chat]")) {
      const chat = byId.get(Number(check.dataset.folderPickChat));
      const meta = check.closest("label").querySelector("small");
      if (chat && meta) meta.textContent = meta.dataset.baseDescription + (matches(auto,chat) ? " · Подходит по правилам" : "");
    }
  }
  function renderPickerCount() { $("chatFolderPickerCount").textContent = picker.ids.size + "/" + LIMIT_CHATS; }
  function applyPicker() {
    if (!picker) return;
    if (picker.kind === "include") {
      draft.categories = Array.from(picker.auto);
      draft.included = Array.from(picker.ids);
      draft.excluded = draft.excluded.filter(id => !picker.ids.has(id));
      draft.pinned = draft.pinned.filter(id => picker.ids.has(id));
    } else {
      for (const flag of Object.keys(flags)) draft[flag] = picker.auto.has(flag);
      draft.excluded = Array.from(picker.ids);
      draft.included = draft.included.filter(id => !picker.ids.has(id));
      draft.pinned = draft.pinned.filter(id => !picker.ids.has(id));
    }
    returnFromPicker();
  }
  function returnFromPicker() {
    const kind = picker?.kind;
    picker = null; error(); renderEditor(); pane("edit",false);
    $(kind === "exclude" ? "chatFolderExclude" : "chatFolderInclude").focus();
  }
  function openConfirm(folder) {
    if (!folder) return;
    confirmation = {folder,returnTo:screen};
    resetActions(); error();
    $("chatFolderDeleteConfirm").hidden = false;
    $("chatFolderDiscardConfirm").hidden = true;
    $("chatFolderConfirmText").textContent = "Удалить папку «" + folder.name + "»? Сами чаты останутся.";
    const leave = $("chatFolderLeaveChoices"); leave.replaceChildren();
    if (folder.imported && folder.leave_chats?.length) {
      leave.append(el("p","folder-hint","Если хотите, выберите чаты, из которых нужно выйти."));
      for (const chat of folder.leave_chats) {
        const row = checkRow(chat.name,"",false,() => {});
        row.querySelector("input").dataset.folderLeaveChat = chat.id; leave.append(row);
      }
    }
    pane("confirm"); $("chatFolderConfirmCancel").focus();
  }
  function configSignature(value) {
    const {id,revision,...flat} = toPayload(value);
    for (const key of ["categories","included","excluded"]) flat[key] = [...flat[key]].sort();
    return JSON.stringify(flat);
  }
  function hasEdits() {
    return Boolean(draft && configSignature(draft) !== configSignature(blankDraft(editing)));
  }
  function confirmDiscard(close) {
    if (!hasEdits()) return false;
    confirmation = {discard:true,close,returnTo:screen};
    $("chatFolderConfirmText").textContent = "Выйти из редактора без сохранения?";
    $("chatFolderLeaveChoices").replaceChildren();
    $("chatFolderDeleteConfirm").hidden = true;
    $("chatFolderDiscardConfirm").hidden = false;
    pane("confirm"); $("chatFolderConfirmCancel").focus();
    return true;
  }
  function showMembership(chatId) {
    membershipChat = chats.find(chat => chat.id === Number(chatId));
    if (!membershipChat) { showList(); error("Чат больше недоступен."); return; }
    editing = null; pane("membership");
    $("chatFolderMembershipHint").textContent = membershipChat.name + " — выберите правило для каждой папки.";
    memberChoices.replaceChildren();
    if (!folders.length) { memberChoices.append(el("p","folder-hint folder-empty","Сначала создайте папку.")); return; }
    for (const folder of folders) {
      const label = el("label","folder-choice"), select = el("select");
      select.setAttribute("aria-label","Правило для " + folder.name);
      for (const [key,value] of [["auto","Автоматически"],["include","Включить"],["exclude","Исключить"]]) {
        const option = el("option","",value); option.value = key; select.append(option);
      }
      select.value = modeOf(folder,membershipChat.id);
      select.addEventListener("change",() => {
        const selected = select.value; select.value = modeOf(folder,membershipChat.id);
        void mutate("membership",folder,{chat_id:membershipChat.id,mode:selected},membershipChat.id);
      });
      label.append(labelAndMeta(folder.name,matches(folder,membershipChat) ? "В папке" : "Не в папке"),select);
      memberChoices.append(label);
    }
  }
  async function mutate(action,folder,payload = {},chatId = null) {
    if (busy) return;
    setBusy(true); error();
    let saved = false;
    try {
      const result = await request(action,{...(folder ? {id:folder.id,revision:folder.revision} : {}),...payload});
      saved = true;
      if (action === "delete" && new URL(window.location.href).searchParams.get("folder") === String(folder.id)) {
        window.location.assign(dialog.dataset.homeUrl); return;
      }
      await load();
      setBusy(false);
      if (chatId !== null) showMembership(chatId);
      else {
        if (action === "create" && result.folder?.id) focusFolder = result.folder.id;
        showList();
      }
      if (action === "create" || action === "edit") toast("Папка сохранена.");
      else if (action === "delete") toast("Папка удалена.");
      void window.SovietgramSidebar?.refresh();
    } catch (e) {
      setBusy(false);
      if (action === "reorder" && e.status === 409) {
        try { await load(); showList(); } catch (_) { /* Keep locally displayed order on network failure. */ }
      }
      if (saved) {
        showList(); error("Изменения сохранены, но не удалось обновить список. Откройте настройки заново.");
        void window.SovietgramSidebar?.refresh();
      } else error(e.message);
    }
  }
  function back() {
    if (busy) return;
    error();
    if (screen === "picker") { returnFromPicker(); return; }
    if (screen === "confirm") {
      const previous = confirmation?.returnTo;
      const discard = confirmation?.discard;
      confirmation = null;
      if (previous === "picker") { pane("picker",false); search.focus(); }
      else if (previous === "edit") { pane("edit",false); $(discard ? "chatFolderSave" : "chatFolderDelete").focus(); }
      else showList();
      return;
    }
    if (screen === "edit" && confirmDiscard(false)) return;
    if (screen !== "list" || order) { showList(); return; }
    if (openActions) { resetActions(true); return; }
    dialog.close();
  }
  tagToggle?.addEventListener("change", async (event) => {
    const toggle = event.currentTarget, enabled = toggle.checked;
    if (busy) { toggle.checked = Boolean(config.show_tags); return; }
    toggle.disabled = true; error();
    try {
      const result = await request("show_tags", {enabled});
      config.show_tags = result.show_tags;
      await window.SovietgramSidebar?.refresh();
    } catch (problem) { toggle.checked = Boolean(config.show_tags); error(problem.message); }
    finally { toggle.disabled = false; }
  });
  name.addEventListener("input",updateName);
  editor.addEventListener("submit",event => {
    event.preventDefault();
    if (busy || !draft) return;
    updateName();
    if (!name.reportValidity()) return;
    if (!draft.name.trim()) {error("Введите название папки."); name.focus(); return;}
    if (!draft.categories.length && !draft.included.length && !draft.pinned.length) {
      error("Добавьте хотя бы один чат или тип чатов."); $("chatFolderInclude").focus(); return;
    }
    void mutate(editing ? "edit" : "create",editing,toPayload(draft));
  });
  search.addEventListener("input",drawPicker);
  $("chatFoldersNew").addEventListener("click",() => openEditor());
  $("chatFoldersReorder").addEventListener("click",beginReorder);
  $("chatFoldersReorderCancel").addEventListener("click",() => { showList(false); $("chatFoldersReorder").focus(); });
  $("chatFoldersReorderSave").addEventListener("click",() => {
    const previous_order = folders.map(folder => folder.id);
    if (order.every((id,index) => id === previous_order[index])) {showList(false); $("chatFoldersReorder").focus(); return;}
    void mutate("reorder",null,{order,previous_order});
  });
  $("chatFolderInclude").addEventListener("click",() => openPicker("include"));
  $("chatFolderExclude").addEventListener("click",() => openPicker("exclude"));
  $("chatFolderPickerDone").addEventListener("click",applyPicker);
  $("chatFolderShare").addEventListener("click",() => openShare(editing.imported ? editing.updates_url : shareUrl(editing)));
  $("chatFolderDelete").addEventListener("click",() => openConfirm(editing));
  $("chatFolderConfirmCancel").addEventListener("click",back);
  $("chatFolderDiscardConfirm").addEventListener("click",() => {
    if (confirmation.close) dialog.close(); else showList();
  });
  $("chatFolderDeleteConfirm").addEventListener("click",() => {
    const leave_chat_ids = [...confirmPane.querySelectorAll("[data-folder-leave-chat]:checked")].map(node => Number(node.dataset.folderLeaveChat));
    void mutate("delete",confirmation.folder,leave_chat_ids.length ? {leave_chat_ids} : {});
  });
  dialog.querySelectorAll("[data-folder-back],#chatFolderMembershipDone").forEach(node => node.addEventListener("click",back));
  $("chatFoldersClose").addEventListener("click",() => {
    if (busy) return;
    if ((screen === "edit" || screen === "picker") && confirmDiscard(true)) return;
    if (screen === "confirm" && confirmation?.discard) { back(); return; }
    dialog.close();
  });
  dialog.addEventListener("keydown",event => {
    if (event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    if (!event.repeat) back();
  });
  dialog.addEventListener("cancel",event => {event.preventDefault(); back();});
  dialog.addEventListener("click",event => {
    if (openActions && !event.target.closest(".folder-card")) resetActions();
  });
  dialog.addEventListener("close",() => {
    generation++; shareChanged = false; error(); resetActions(); setBusy(false);
    if (opener?.isConnected && !opener.closest("[hidden]")) opener.focus({preventScroll:true});
    opener = null;
  });
  document.addEventListener("sovietgram:folder-share-changed",() => { if (dialog.open) shareChanged = true; });
  document.addEventListener("sovietgram:folder-share-closed",async () => {
    if (!shareChanged || !dialog.open || busy) return;
    shareChanged = false;
    const cardId = openActions?.toggle.closest(".folder-card")?.dataset.folderCardId;
    setBusy(true);
    try {
      await load();
      setBusy(false);
      if (screen === "list") {
        renderList();
        if (cardId) list.querySelector('[data-folder-card-id="' + cardId + '"] button[aria-controls]')?.focus();
      } else if (screen === "edit" && editing) {
        const fresh = folders.find(folder => folder.id === editing.id);
        // A share-link mutation bumps the revision. Accept it only if the
        // actual folder configuration did not change; never replace the draft.
        if (fresh && configSignature(fresh) === configSignature(editing)) {
          editing = fresh;
          draft.revision = fresh.revision;
          renderEditor();
          ($("chatFolderShare").hidden ? title : $("chatFolderShare")).focus();
        }
      }
    } catch (e) { setBusy(false); error(e.message); }
  });
  async function open({chatId = null,folderId = null,create = false,trigger = null} = {}) {
    if (busy) return;
    window.SovietgramSidebar?.closeRowMenu();
    const menu = $("chatMenu"); if (menu) menu.hidden = true;
    $("chatMenuButton")?.setAttribute("aria-expanded","false");
    if (!dialog.open) { opener = trigger || document.activeElement; dialog.showModal(); }
    focusFolder = null; showList(); list.replaceChildren(el("p","folder-hint folder-empty","Загрузка…"));
    $("chatFoldersSuggestedPane").hidden = true; $("chatFoldersNew").hidden = true;
    $("chatFoldersReorder").hidden = true; error(); setBusy(true);
    const current = ++generation;
    try {
      await load();
      if (!dialog.open || current !== generation) return;
      setBusy(false);
      if (chatId !== null) showMembership(chatId);
      else if (folderId !== null && folders.some(folder => folder.id === Number(folderId))) openEditor(folders.find(folder => folder.id === Number(folderId)));
      else if (create && folders.length < maxFolders()) openEditor();
      else showList();
    } catch (e) {
      if (current !== generation) return;
      list.replaceChildren(button("Повторить",() => void open({chatId,folderId,create,trigger}),"folder-text-button"));
      error(e.message); setBusy(false);
    }
  }
  window.SovietgramFolders = {open:() => void open(), create:() => void open({create:true}),
    edit:id => void open({folderId:id}), openForChat:id => void open({chatId:id})};
  document.addEventListener("click",event => {
    const manager = event.target.closest?.("[data-manage-folders],[data-create-folder]");
    const chat = event.target.closest?.("[data-chat-folders]");
    if (!manager && !chat) return;
    event.preventDefault();
    if (chat) void open({chatId:chat.dataset.chatFolders,trigger:chat});
    else void open({folderId:manager.dataset.editFolder || null,create:manager.hasAttribute("data-create-folder"),trigger:manager});
  });
  const url = new URL(window.location.href);
  if (url.searchParams.get("manage_folders") === "1") {
    url.searchParams.delete("manage_folders"); window.history.replaceState({},"",url);
    void open();
  }
})();
