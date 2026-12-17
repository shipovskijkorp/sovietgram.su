(() => {
  function bind(root = document) {
    for (const button of root.querySelectorAll("[data-folder-share-copy]")) {
      if (button.dataset.ready) continue;
      const link = button.closest(".folder-share-link");
      const input = link?.querySelector("[data-folder-share-url]");
      const status = link?.querySelector("[data-folder-share-copy-status]");
      if (!input || !status) continue;
      button.dataset.ready = "1";
      button.hidden = false;
      button.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(input.value);
          status.textContent = "Ссылка скопирована.";
        } catch (_error) {
          input.focus();
          input.select();
          status.textContent = "Выделенная ссылка готова к копированию.";
        }
      });
    }
    for (const toggle of root.querySelectorAll("[data-folder-share-toggle]")) {
      if (toggle.dataset.ready) continue;
      const checkboxes = [...toggle.closest("form").querySelectorAll('input[name="chat_ids"]:not(:disabled)')];
      if (!checkboxes.length) continue;
      const refresh = () => {
        toggle.textContent = checkboxes.every(box => box.checked) ? "Снять выбор" : "Выбрать все";
      };
      toggle.dataset.ready = "1";
      toggle.hidden = false;
      toggle.addEventListener("click", () => {
        const checked = !checkboxes.every(box => box.checked);
        checkboxes.forEach(box => { box.checked = checked; });
        refresh();
      });
      checkboxes.forEach(box => box.addEventListener("change", refresh));
      refresh();
    }
  }
  window.SovietgramFolderShareControls = {bind};
  bind();
})();
