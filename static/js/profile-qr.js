(() => {
  const dialog = document.getElementById("profileQrDialog");
  if (!dialog || typeof dialog.showModal !== "function") return;
  const $ = (name) => document.getElementById(name);
  const close = $("profileQrClose");
  const body = $("profileQrBody");
  const image = $("profileQrImage");
  const address = $("profileQrAddress");
  const notice = $("profileQrNotice");
  const loading = $("profileQrLoading");
  const error = $("profileQrError");
  const download = $("profileQrDownload");
  let endpoint;
  let controller;
  let backdropDown = false;

  async function load() {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    body.hidden = true;
    notice.hidden = true;
    error.hidden = true;
    loading.hidden = false;
    image.removeAttribute("src");
    download.removeAttribute("href");
    const url = new URL(endpoint);
    url.searchParams.set("format", "json");
    try {
      const response = await fetch(url, { signal: request.signal });
      if (!response.ok || response.redirected) throw new Error();
      const card = await response.json();
      const shareUrl = new URL(card.share_url);
      if (typeof card.title !== "string" ||
          !["http:", "https:"].includes(shareUrl.protocol) ||
          !/^data:image\/png;base64,[A-Za-z0-9+/=]+$/.test(card.qr_png)) throw new Error();
      if (request.signal.aborted) return;
      $("profileQrUsername").textContent = card.title;
      address.value = shareUrl.href;
      image.src = card.qr_png;
      download.href = card.qr_png;
      body.hidden = false;
    } catch (_error) {
      if (!request.signal.aborted) error.hidden = false;
    } finally {
      if (!request.signal.aborted) loading.hidden = true;
    }
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-profile-qr-open][href]");
    if (!link || event.defaultPrevented || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    const url = new URL(link.href);
    if (url.origin !== window.location.origin) return;
    event.preventDefault();
    if (dialog.open) return;
    endpoint = url;
    dialog.showModal();
    void load();
  });
  close.addEventListener("click", () => dialog.close());
  $("profileQrRetry").addEventListener("click", () => void load());
  dialog.addEventListener("close", () => {
    if (!dialog.open) controller?.abort();
  });
  dialog.addEventListener("keydown", (event) => {
    if (event.key === "Escape") event.stopPropagation();
  });
  dialog.addEventListener("pointerdown", (event) => { backdropDown = event.target === dialog; });
  dialog.addEventListener("click", (event) => {
    if (backdropDown && event.target === dialog) dialog.close();
    backdropDown = false;
  });
  $("profileQrCopy").addEventListener("click", async () => {
    let copied = false;
    try {
      await navigator.clipboard.writeText(address.value);
      copied = true;
    } catch (_error) {
      address.focus();
      address.select();
      try { copied = document.execCommand("copy"); } catch (_ignored) {}
    }
    notice.textContent = copied ? "Ссылка скопирована." : "Скопируйте выделенную ссылку вручную.";
    notice.hidden = false;
  });
})();
