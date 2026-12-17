(() => {
  const form = document.getElementById("contactsSearch");
  if (!form) return;
  const input = document.getElementById("peopleSearchInput");
  const results = document.getElementById("contactsResults");
  const clear = document.getElementById("contactsClear");
  const error = document.getElementById("contactsError");
  const accountId = results.firstElementChild.dataset.accountId;
  let timer;
  let controller;

  function queueSearch() {
    window.clearTimeout(timer);
    controller?.abort();
    const query = input.value.trim();
    clear.hidden = !query;
    error.hidden = true;
    results.hidden = true;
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
        results.hidden = false;
      } catch (_error) {
        if (!search.signal.aborted) error.hidden = false;
      } finally {
        if (!search.signal.aborted) results.removeAttribute("aria-busy");
      }
    }, query ? 180 : 0);
  }

  function clearSearch() {
    input.value = "";
    input.focus();
    queueSearch();
  }

  input.addEventListener("input", queueSearch);
  document.addEventListener("sovietgram:contacts-changed", queueSearch);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && input.value) {
      event.preventDefault();
      clearSearch();
    }
  });
  clear.addEventListener("click", (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    clearSearch();
  });
  document.getElementById("contactsAdd").addEventListener("click", (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    input.focus();
    input.select();
  });
})();
