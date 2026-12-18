(() => {
  const root = document.getElementById("communityWizard");
  const form = document.getElementById("communityWizardForm");
  if (!root || !form) return;

  const typeInput = document.getElementById("communityWizardType");
  const membersInput = document.getElementById("communityWizardMembers");
  const visibilityInput = document.getElementById("communityWizardVisibility");
  const titleInput = document.getElementById("communityTitleInput");
  const titleLabel = document.getElementById("communityTitleLabel");
  const descriptionInput = document.getElementById("communityDescriptionInput");
  const avatarInput = document.getElementById("communityAvatarInput");
  const avatarPreview = document.getElementById("communityAvatarPreview");
  const memberSearch = document.getElementById("communityMemberSearch");
  const memberList = document.getElementById("communityMemberList");
  const accountId = document.body.dataset.accountId || document.getElementById("sidebarChatTools")?.dataset.accountId;
  const selectedCount = document.getElementById("communitySelectedCount");
  const usernameField = document.getElementById("communityUsernameField");
  const usernameInput = document.getElementById("communityUsernameInput");
  const privateNote = document.getElementById("communityPrivateNote");
  const detailError = document.getElementById("communityDetailsError");
  const membersError = document.getElementById("communityMembersError");
  const privacyError = document.getElementById("communityPrivacyError");
  const steps = [...root.querySelectorAll("[data-community-step]")];
  const selectedMembers = new Set();
  const fallbackMembers = [...memberList?.childNodes || []].map((node) => node.cloneNode(true));
  const visibilityRadios = [...root.querySelectorAll('input[name="wizard_visibility"]')];

  let mode = "group";
  let avatarObjectUrl = "";
  let submitting = false;
  let candidateRequest = null;
  let candidateTimer = 0;

  function errorBox(step) {
    if (step === "members") return membersError;
    if (step === "privacy") return privacyError;
    return detailError;
  }

  function setError(step, message = "") {
    const box = errorBox(step);
    if (!box) return;
    box.textContent = message;
    box.hidden = !message;
  }

  function showStep(step) {
    steps.forEach((item) => {
      item.hidden = item.dataset.communityStep !== step;
    });
    setError("details");
    setError("members");
    setError("privacy");

    window.setTimeout(() => {
      if (step === "details") titleInput?.focus();
      if (step === "members") memberSearch?.focus();
      if (
        step === "privacy"
        && visibilityRadios.find((radio) => radio.checked)?.value === "public"
      ) usernameInput?.focus();
    }, 0);
  }

  function syncMemberCount() {
    if (selectedCount) {
      selectedCount.textContent = selectedMembers.size
        ? `${selectedMembers.size} выбрано`
        : "Никто не выбран";
    }
    if (membersInput) membersInput.value = [...selectedMembers].join(",");
  }

  function cancelCandidateRequest() {
    clearTimeout(candidateTimer);
    candidateRequest?.abort();
    candidateRequest = null;
  }

  function drawCandidates(people, query) {
    if (!memberList) return;
    const rows = people.map((person) => {
      const row = document.createElement("label");
      row.className = "community-member-row";
      row.dataset.memberRow = "";
      row.dataset.memberSearch = `${person.display_name} ${person.username}`.toLowerCase();
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.hidden = true;
      checkbox.value = person.username;
      checkbox.checked = selectedMembers.has(person.username);
      const avatar = document.createElement(person.avatar_url ? "img" : "span");
      if (person.avatar_url) {
        avatar.src = person.avatar_url;
        avatar.alt = "";
      } else {
        avatar.className = "community-member-row__avatar";
        avatar.textContent = person.initials;
      }
      const copy = document.createElement("span");
      copy.className = "community-member-row__copy";
      const title = document.createElement("strong");
      title.textContent = person.display_name;
      const presence = document.createElement("small");
      presence.textContent = person.presence;
      copy.append(title, presence);
      const check = document.createElement("span");
      check.className = "community-member-row__check";
      check.textContent = "✓";
      row.append(checkbox, avatar, copy, check);
      return row;
    });
    if (!rows.length) {
      const empty = document.createElement("div");
      empty.className = "community-member-empty";
      empty.textContent = query ? "Никого не найдено."
        : "Тут появятся товарищи и люди, с которыми есть личная переписка.";
      rows.push(empty);
    }
    memberList.replaceChildren(...rows);
  }

  async function fetchCandidates(query) {
    if (!root.dataset.createUrl || !accountId || root.hidden || mode !== "group") return;
    const request = new AbortController();
    candidateRequest = request;
    try {
      const url = new URL(root.dataset.createUrl, window.location.origin);
      url.searchParams.set("candidates", "1");
      url.searchParams.set("account_id", accountId);
      if (query) url.searchParams.set("q", query);
      const response = await fetch(url, {
        credentials: "same-origin",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        signal: request.signal,
      });
      const payload = await response.json();
      if (candidateRequest !== request || request.signal.aborted) return;
      if (response.status === 409) {
        drawCandidates([], query);
        selectedMembers.clear();
        syncMemberCount();
        setError("members", payload.error);
      } else if (response.ok && payload.ok && Array.isArray(payload.results)) {
        drawCandidates(payload.results, query);
      }
    } catch (_error) {
      // The server-rendered list remains available when the refresh fails.
    } finally {
      if (candidateRequest === request) candidateRequest = null;
    }
  }

  function resetAvatar() {
    if (avatarObjectUrl) URL.revokeObjectURL(avatarObjectUrl);
    avatarObjectUrl = "";
    if (avatarInput) avatarInput.value = "";
    if (avatarPreview) {
      avatarPreview.innerHTML = `
        <svg viewBox="0 0 24 24" aria-hidden="true">
          <path d="M8.5 6.5 10 4h4l1.5 2.5H18a3 3 0 0 1 3 3V17a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3V9.5a3 3 0 0 1 3-3h2.5Z"></path>
          <circle cx="12" cy="13" r="4"></circle>
        </svg>
      `;
    }
  }

  function syncPrivacy() {
    const visibility = visibilityRadios.find((radio) => radio.checked)?.value || "public";
    if (visibilityInput) visibilityInput.value = visibility;
    const isPrivate = visibility === "private";
    if (usernameField) usernameField.hidden = isPrivate;
    if (privateNote) privateNote.hidden = !isPrivate;
  }

  function reset(nextMode) {
    mode = nextMode === "channel" ? "channel" : "group";
    if (typeInput) typeInput.value = mode;
    if (titleLabel) titleLabel.textContent = mode === "channel" ? "Название канала" : "Название группы";
    if (titleInput) titleInput.value = "";
    if (descriptionInput) descriptionInput.value = "";
    if (usernameInput) usernameInput.value = "";
    if (memberSearch) memberSearch.value = "";
    if (visibilityInput) visibilityInput.value = "public";

    visibilityRadios.forEach((radio) => {
      radio.checked = radio.value === "public";
    });
    cancelCandidateRequest();
    selectedMembers.clear();
    memberList?.replaceChildren(...fallbackMembers.map((node) => node.cloneNode(true)));

    resetAvatar();
    syncMemberCount();
    syncPrivacy();
    showStep("details");
  }

  function open(nextMode) {
    reset(nextMode);
    root.hidden = false;
    document.body.classList.add("has-modal");
    if (mode === "group") void fetchCandidates("");
  }

  function close() {
    if (submitting) return;
    root.hidden = true;
    document.body.classList.remove("has-modal");
    cancelCandidateRequest();
    resetAvatar();
  }

  function validateDetails() {
    if (titleInput?.value.trim()) return true;
    setError(
      "details",
      mode === "channel" ? "Введите название канала." : "Введите название группы.",
    );
    titleInput?.focus();
    return false;
  }

  function errorsToText(errors) {
    if (!errors || typeof errors !== "object") return "Не удалось создать чат.";
    const order = ["title", "avatar", "username", "members", "__all__"];
    const seen = new Set();
    const messages = [];
    [...order, ...Object.keys(errors)].forEach((key) => {
      if (seen.has(key) || !errors[key]) return;
      seen.add(key);
      const message = errors[key]
        .map((item) => item?.message || "")
        .filter(Boolean)
        .join(" ");
      if (message) messages.push(message);
    });
    return messages.join(" ") || "Проверьте введённые данные.";
  }

  async function submit(step) {
    if (submitting) return;
    if (!validateDetails()) {
      showStep("details");
      return;
    }

    if (mode === "channel") {
      const visibility = visibilityRadios.find((radio) => radio.checked)?.value || "public";
      if (visibility === "public" && !usernameInput?.value.trim()) {
        setError("privacy", "Укажите публичный @адрес канала.");
        usernameInput?.focus();
        return;
      }
    }

    syncMemberCount();
    syncPrivacy();
    submitting = true;
    root.querySelectorAll("button").forEach((button) => {
      button.disabled = true;
    });

    try {
      const values = new FormData(form);
      if (accountId) values.set("account_id", accountId);
      const response = await fetch(root.dataset.createUrl, {
        method: "POST",
        body: values,
        credentials: "same-origin",
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || !payload.ok) {
        const target = payload.errors?.username ? "privacy" : step;
        if (target !== step) showStep(target);
        setError(target, payload.error || errorsToText(payload.errors));
        return;
      }
      window.location.assign(payload.redirect_url);
    } catch (_error) {
      setError(step, "Не удалось связаться с сервером. Попробуйте ещё раз.");
    } finally {
      submitting = false;
      root.querySelectorAll("button").forEach((button) => {
        button.disabled = false;
      });
    }
  }

  document.querySelectorAll("[data-community-open]").forEach((control) => {
    control.addEventListener("click", (event) => {
      event.preventDefault();
      if (typeof setProfileMenu === "function") setProfileMenu(false);
      open(control.dataset.communityOpen || "group");
    });
  });

  root.querySelectorAll("[data-community-close]").forEach((button) => {
    button.addEventListener("click", close);
  });
  root.querySelectorAll("[data-community-back]").forEach((button) => {
    button.addEventListener("click", () => showStep("details"));
  });

  document.getElementById("communityDetailsNext")?.addEventListener("click", () => {
    if (!validateDetails()) return;
    showStep(mode === "channel" ? "privacy" : "members");
  });
  document.getElementById("communityCreateGroup")?.addEventListener("click", () => {
    submit("members");
  });
  document.getElementById("communityCreateChannel")?.addEventListener("click", () => {
    submit("privacy");
  });

  avatarInput?.addEventListener("change", () => {
    const file = avatarInput.files?.[0];
    if (!file || !avatarPreview) return;
    if (avatarObjectUrl) URL.revokeObjectURL(avatarObjectUrl);
    avatarObjectUrl = URL.createObjectURL(file);
    const image = document.createElement("img");
    image.src = avatarObjectUrl;
    image.alt = "";
    avatarPreview.replaceChildren(image);
  });

  memberList?.addEventListener("change", (event) => {
    const checkbox = event.target;
    if (!checkbox.matches('[data-member-row] input[type="checkbox"]')) return;
    if (checkbox.checked && selectedMembers.size >= 100) {
      checkbox.checked = false;
      setError("members", "Можно выбрать не более 100 участников.");
      return;
    }
    if (checkbox.checked) selectedMembers.add(checkbox.value);
    else selectedMembers.delete(checkbox.value);
    syncMemberCount();
    setError("members");
  });
  memberSearch?.addEventListener("input", () => {
    const query = memberSearch.value.trim().replace(/^@/, "");
    const lower = query.toLowerCase();
    memberList?.querySelectorAll("[data-member-row]").forEach((row) => {
      row.hidden = Boolean(lower) && !(row.dataset.memberSearch || "").includes(lower);
    });
    cancelCandidateRequest();
    candidateTimer = window.setTimeout(() => void fetchCandidates(query), 180);
  });
  visibilityRadios.forEach((radio) => radio.addEventListener("change", syncPrivacy));

  root.addEventListener("click", (event) => {
    if (event.target === root) close();
  });
  form.addEventListener("submit", (event) => event.preventDefault());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !root.hidden) close();
  });

  if (root.dataset.autoOpen === "group" || root.dataset.autoOpen === "channel") {
    open(root.dataset.autoOpen);
  }

  window.SovietgramCommunityWizard = { open, close };
})();
