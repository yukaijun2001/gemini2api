// Only runs on the Gemini2API management panel (see the meta tag in index.html).
// The panel can ask the extension to open its side panel. It never reads page
// storage or forwards credentials; server settings are entered in the extension.
(() => {
  if (!document.querySelector('meta[name="gemini2api-panel"]')) return;
  const origin = location.origin;
  const post = (type, detail = {}) =>
    window.postMessage({ source: "gemini2api-plugin", type, ...detail }, origin);

  window.addEventListener("message", (event) => {
    if (event.source !== window || event.origin !== origin) return;
    const data = event.data;
    if (!data || data.source !== "gemini2api-panel") return;
    if (data.type === "gemini2api:ping") {
      post("gemini2api:plugin-ready");
      return;
    }
    if (data.type === "gemini2api:open-plugin") {
      chrome.runtime.sendMessage({ type: "open-side-panel", tabId: Number.isInteger(data.tabId) ? data.tabId : undefined, windowId: Number.isInteger(data.windowId) ? data.windowId : undefined }).catch(() => {});
      return;
    }
    if (data.type === "gemini2api:import-now") {
      const message = { type: "create-account" };
      if (Number.isInteger(data.tabId)) message.tabId = data.tabId;
      if (Number.isInteger(data.windowId)) message.windowId = data.windowId;
      if (typeof data.proxy === "string" && data.proxy.trim()) message.proxy = data.proxy.trim();
      chrome.runtime.sendMessage(message).then(
        (result) => post("gemini2api:import-result", { result }),
        (error) => post("gemini2api:import-result", { result: { ok: false, error: String(error) } }),
      );
    }
  });

  post("gemini2api:plugin-ready");
})();
