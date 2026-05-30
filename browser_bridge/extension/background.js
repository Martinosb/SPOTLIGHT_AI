const HOST = "com.aispotlight.tabs";
let port = null;

function connect() {
  try {
    port = chrome.runtime.connectNative(HOST);
  } catch (e) {
    port = null;
    return;
  }
  port.onMessage.addListener(handleMessage);
  port.onDisconnect.addListener(() => {
    port = null;
    setTimeout(connect, 1500);
  });
}

async function handleMessage(msg) {
  const id = msg.id;
  try {
    if (msg.cmd === "list") {
      const tabs = await chrome.tabs.query({});
      const out = tabs.map((t) => ({
        id: t.id,
        windowId: t.windowId,
        title: t.title || "",
        url: t.url || "",
      }));
      port.postMessage({ id, tabs: out });
    } else if (msg.cmd === "active_tab") {
      // Lightweight: active tab's url+title only, no content-script injection.
      let tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
      if (!tabs.length) tabs = await chrome.tabs.query({ active: true, currentWindow: true });
      const t = tabs[0];
      port.postMessage({ id, tab: t ? { title: t.title || "", url: t.url || "" } : null });
    } else if (msg.cmd === "activate") {
      await chrome.tabs.update(msg.tabId, { active: true });
      await chrome.windows.update(msg.windowId, { focused: true });
      port.postMessage({ id, ok: true });
    } else if (msg.cmd === "page_text") {
      let tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
      if (!tabs.length) tabs = await chrome.tabs.query({ active: true, currentWindow: true });
      const tab = tabs[0];
      if (!tab) {
        port.postMessage({ id, error: "no active tab" });
        return;
      }
      try {
        const [res] = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: () => {
            const body = document.body ? document.body.innerText : "";
            return {
              title: document.title || "",
              url: location.href,
              text: body.replace(/\n{3,}/g, "\n\n").slice(0, 40000),
            };
          },
        });
        port.postMessage({ id, page: res.result });
      } catch (e) {
        port.postMessage({ id, error: String(e), page: { title: tab.title || "", url: tab.url || "", text: "" } });
      }
    } else {
      port.postMessage({ id, error: "unknown command" });
    }
  } catch (e) {
    port.postMessage({ id, error: String(e) });
  }
}

connect();
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
