// BidPilot Connector, on BidPilot's own page (http://127.0.0.1:<port>/): tells BidPilot it's installed, and passes on
// "Connect this browser" (a one-time code that the connector trades with this BidPilot for a key of its own).
// It does nothing on other local pages.
if (document.querySelector('meta[name="bidpilot"]')) {
  document.documentElement.setAttribute("data-bidpilot-connector", chrome.runtime.getManifest().version);
  window.addEventListener("message", e => {
    const d = e.data;
    if (e.source !== window || e.origin !== location.origin || !d || d.bidpilot !== "pair" || typeof d.code !== "string") return;
    chrome.runtime.sendMessage({type: "pair", code: d.code}, r => {
      const err = chrome.runtime.lastError;
      window.postMessage({bidpilot: "paired", ok: !!(r && r.ok), error: (r && r.error) || (err && err.message) || ""},
                         location.origin);
    });
  });
}
