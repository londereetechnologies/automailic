// Registers the Automailic service worker. Optional by design: it does nothing inside an
// iframe (the Outlook and Gmail add-ins), where service workers aren't available (some
// app webviews, plain-HTTP pages), or when registration fails. Nothing depends on it.
(function () {
  try {
    if (window.self !== window.top) return;
    if (!window.isSecureContext || !("serviceWorker" in navigator)) return;
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/ui/sw.js", { scope: "/ui" }).catch(function () {});
    });
  } catch (_error) {
    /* never break the page over an optional feature */
  }
})();
