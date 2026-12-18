/* Attach the grant only in the inspector tab, never to another chat or origin. */
(() => {
  const panel = document.querySelector("[data-platform-community]");
  const mode = new URL(location.href).searchParams.get("platform_mode");
  if (!panel || !mode) return;
  const chatRoot = "/chat/" + panel.dataset.platformCommunity + "/";
  const fetchNormally = window.fetch.bind(window);
  window.fetch = (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    if (url.origin !== location.origin ||
        !(url.pathname.startsWith(chatRoot) || url.pathname.startsWith("/attachment/"))) {
      return fetchNormally(input, init);
    }
    const headers = new Headers(init?.headers || (input instanceof Request ? input.headers : undefined));
    headers.set("X-SG-Platform-Mode", mode);
    return fetchNormally(input, {...init, headers});
  };
})();
