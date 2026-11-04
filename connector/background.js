// BidPilot Connector, background. It only ever talks to BidPilot on this computer (127.0.0.1).
//
//  * One-time requests (Import from Workana, Use this browser's login): it answers only the connector's own script
//    on a Workana tab BidPilot opened with a one-time code. Your Workana cookies are read only after you click
//    "Send to BidPilot" in that tab.
//  * Working in your browser (BidPilot's Settings → Where BidPilot opens Workana → Your browser): once you've
//    connected this browser from BidPilot's Settings, BidPilot hands it one step at a time. Every step happens in
//    BidPilot's own tab, opened in the background, and only on Workana and 99Freelas pages.

const VERSION = chrome.runtime.getManifest().version;
// Cloudflare's check cookies belong to this browser (they don't work in another one), so they stay here.
const CLOUDFLARE = /^(cf_clearance|__cf_bm|_cfuvid|__cflb|cf_chl_.*|cf_ob_info|cf_use_ob)$/;
const SITES = /^https:\/\/([a-z0-9-]+\.)*(workana\.com|99freelas\.com\.br)(\/|$)/i;
const BIDPILOT_PAGE = /^http:\/\/(127\.0\.0\.1|localhost):(\d{2,5})\//;
// What BidPilot may run in its tab: the helpers in page.js (the same ones BidPilot's own browser runs)
const PAGE_STEPS = new Set(["signals", "text", "bodyText", "hrefs", "where", "bidControl", "collectFields",
  "listConversations", "messageBox", "profileLinks", "outsideLinks", "fill", "formState", "fillMessage", "boxValue",
  "quiet"]);
const CLICKS = new Set(["clickBidControl", "clickIdx", "clickSend", "pressEnter"]);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const fail = (code, message) => Object.assign(new Error(message), {code});
const GONE = "BidPilot's tab in your browser was closed.";

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (msg && msg.type === "pair") {          // from BidPilot's own page: Settings → Connect this browser
    const m = BIDPILOT_PAGE.exec((sender.tab && sender.url) || "");
    if (!m) return false;
    pair(m[2], msg.code).then(reply, e => reply({ok: false, error: String((e && e.message) || e)}));
    return true;
  }
  if (!sender.tab || !/^https:\/\/([a-z0-9-]+\.)*workana\.com\//i.test(sender.url || "")) return false;
  handle(msg).then(reply, e => reply({ok: false, error: String((e && e.message) || e)}));
  return true;   // the answer comes later
});

// ------------------------------------------------------------------ one-time requests
async function handle(msg) {
  const port = Number(msg && msg.port);
  if (!Number.isInteger(port) || port < 1 || port > 65535) return {ok: false, error: "Bad BidPilot address."};
  const base = `http://127.0.0.1:${port}/api/connector/send/`;
  if (msg.kind === "profile") return post(base + "profile", {code: msg.code, page: msg.page});
  if (msg.kind === "login") {
    const all = await chrome.cookies.getAll({domain: "workana.com"});
    const cookies = all.filter(c => !CLOUDFLARE.test(c.name)).map(c => ({
      name: c.name, value: c.value, domain: c.domain, path: c.path, secure: c.secure, httpOnly: c.httpOnly,
      sameSite: c.sameSite, expirationDate: c.expirationDate, session: c.session}));
    return post(base + "login", {code: msg.code, cookies, user_agent: navigator.userAgent});
  }
  return {ok: false, error: "Unknown request."};
}

async function post(url, body) {
  let res;
  try {
    res = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json", "X-BidPilot-Connector": "1"},
                            body: JSON.stringify(body)});
  } catch (e) {
    return {ok: false, error: "Couldn't reach BidPilot on this computer. Is it running?"};
  }
  let data = {};
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  return res.ok ? {ok: true, ...data} : {ok: false, error: data.error || `BidPilot answered ${res.status}.`};
}

// ------------------------------------------------------------------ connecting this browser
async function pair(port, code) {
  if (typeof code !== "string" || !/^[A-Za-z0-9_-]{16,64}$/.test(code)) return {ok: false, error: "Bad code."};
  const r = await post(`http://127.0.0.1:${port}/api/connector/pair`, {code});
  if (!r.ok) return {ok: false, error: r.error};
  await chrome.storage.local.set({pair: {port: Number(port), token: r.token}});
  work();
  return {ok: true};          // (the key stays here: the page never sees it)
}

// ------------------------------------------------------------------ working for BidPilot
// The connector asks BidPilot for the next steps (BidPilot waits up to 20 s before answering when there's nothing
// to do), does them, and brings the answers with its next request. Chrome stops idle extensions, so an alarm
// starts it again every half minute.
let working = false;
async function work() {
  if (working) return;
  working = true;
  const awake = setInterval(() => chrome.runtime.getPlatformInfo(() => {}), 20000);
  let results = [];
  try {
    for (;;) {
      const {pair: p} = await chrome.storage.local.get("pair");
      if (!p) return;
      let res;
      try {
        res = await fetch(`http://127.0.0.1:${p.port}/api/connector/poll`, {
          method: "POST", headers: {"Content-Type": "application/json", "X-BidPilot-Connector": "1"},
          body: JSON.stringify({token: p.token, version: VERSION, results})});
      } catch (e) {
        return;               // BidPilot isn't running: the alarm tries again
      }
      if (res.status === 401) {
        const j = await res.json().catch(() => ({}));
        if (j.code === "unpaired") await chrome.storage.local.remove("pair");
        return;               // BidPilot is locked (try again later), or this browser was disconnected
      }
      if (!res.ok) return;
      results = [];
      const {cmds} = await res.json().catch(() => ({}));
      for (const c of (Array.isArray(cmds) ? cmds : [])) results.push(await perform(c));
    }
  } finally {
    clearInterval(awake);
    working = false;
  }
}
chrome.alarms.get("bidpilot-work", a => { if (!a) chrome.alarms.create("bidpilot-work", {periodInMinutes: 0.5}); });
chrome.alarms.onAlarm.addListener(a => { if (a.name === "bidpilot-work") work(); });
chrome.runtime.onStartup.addListener(work);
chrome.runtime.onInstalled.addListener(work);
work();

async function perform(c) {
  try {
    const op = c && Object.prototype.hasOwnProperty.call(STEPS, c.op) ? STEPS[c.op] : null;
    if (!op) throw fail("unknown", "Unknown step.");
    return {id: c.id, ok: true, value: await op((c.args && typeof c.args === "object") ? c.args : {})};
  } catch (e) {
    return {id: c && c.id, ok: false, error: String((e && e.message) || e), code: (e && e.code) || ""};
  }
}

const STEPS = {
  // Open a page in BidPilot's tab (opened in the background the first time) and wait until it has loaded.
  async goto({url}) {
    if (typeof url !== "string" || !SITES.test(url))
      throw fail("not_allowed", "BidPilot only opens Workana and 99Freelas pages in your browser.");
    let tab = await ownTab(), before = tab ? tab.url : "about:blank";
    if (tab) await chrome.tabs.update(tab.id, {url});
    else tab = await newTab(url);
    await loaded(tab.id, before, 60000);
    await inPage(tab.id, "quiet", {ms: 800, max: 10000}).catch(() => null);
    return where(tab.id);
  },
  // Read the page, or fill in a field (page.js).
  async run({fn, arg}) {
    if (!PAGE_STEPS.has(fn)) throw fail("unknown", "Unknown page step.");
    const tab = await needTab();
    const value = await inPage(tab.id, fn, arg);
    return {value, ...(await where(tab.id))};
  },
  // Click what BidPilot asked for, then wait for the page that follows.
  async click({fn, arg}) {
    if (!CLICKS.has(fn)) throw fail("unknown", "Unknown click.");
    const tab = await needTab();
    const clicked = await inPage(tab.id, fn, arg);       // (if the tab is gone here, nothing was clicked)
    if (!clicked) return {clicked: false};
    const after = await settle(tab.id);
    if (after.gone) return {clicked: true, gone: true};
    await inPage(tab.id, "quiet", {ms: 800, max: 8000}).catch(() => null);
    return {clicked: true, navigated: after.navigated, ...(await where(tab.id))};
  },
  // Type a reply into the conversation's box the way a person does: a few characters at a time, with the pauses
  // BidPilot worked out. The pauses are kept here, because the browser slows down a background tab's own timers.
  async type({keys}) {
    if (!Array.isArray(keys) || !keys.length || keys.length > 20000) throw fail("unknown", "Nothing to type.");
    const tab = await needTab();
    const info = await inPage(tab.id, "typeStart", null);
    if (!info || !info.box) return {box: false};
    for (const k of keys) {
      const chunk = String((Array.isArray(k) && k[0]) || ""), wait = Math.max(0, Math.min(Number(Array.isArray(k) && k[1]) || 0, 5000));
      if (wait) await sleep(wait);
      let res = null;
      try {
        [res] = await chrome.scripting.executeScript({target: {tabId: tab.id}, args: [chunk],
          func: c => (typeof BidPilotPage !== "undefined" ? BidPilotPage.typeMore(c) : false)});
      } catch (e) {
        if (await chrome.tabs.get(tab.id).then(() => false, () => true)) throw fail("tab_gone", GONE);
      }
      // the page changed under it (it went to another page, or redrew the box): stop, and say where the tab is now
      if (!res || !res.result) return {...info, typed: false, ...(await where(tab.id))};
    }
    return {...info, typed: true, ...(await where(tab.id))};
  },
  // A security check only you can pass: bring BidPilot's tab to the front.
  async show() {
    const tab = await needTab();
    await chrome.tabs.update(tab.id, {active: true});
    await chrome.windows.update(tab.windowId, {focused: true, drawAttention: true});
    return true;
  },
  // Between jobs: BidPilot's tab closes.
  async close() {
    const tab = await ownTab();
    await chrome.storage.session.remove("tab");
    if (tab) await chrome.tabs.remove(tab.id).catch(() => null);
    return true;
  },
};

async function ownTab() {
  const {tab} = await chrome.storage.session.get("tab");
  if (tab == null) return null;
  try { return await chrome.tabs.get(tab); }
  catch (e) { await chrome.storage.session.remove("tab"); return null; }
}
async function needTab() {
  const tab = await ownTab();
  if (!tab) throw fail("tab_gone", GONE);
  return tab;
}
async function newTab(url) {
  // an empty tab first, then the page: the tab is fully set up (muted, remembered) before Workana loads in it
  let win = null, tab;
  try { win = await chrome.windows.getLastFocused({windowTypes: ["normal"]}); } catch (e) { /* no window */ }
  if (win && win.id != null) tab = await chrome.tabs.create({url: "about:blank", active: false, windowId: win.id});
  else tab = (await chrome.windows.create({url: "about:blank", focused: false})).tabs[0];
  await chrome.storage.session.set({tab: tab.id});
  await chrome.tabs.update(tab.id, {muted: true}).catch(() => null);      // Workana's sounds stay quiet
  await sleep(300);
  await chrome.tabs.update(tab.id, {url});
  return tab;
}
async function where(tabId) {
  let t;
  try { t = await chrome.tabs.get(tabId); } catch (e) { throw fail("tab_gone", GONE); }
  return {url: t.url || "", title: t.title || ""};
}
// The page that was just asked for has loaded (or 60 s went by: carry on with what's there).
async function loaded(tabId, before, ms) {
  const start = Date.now();
  let seenLoading = false;
  while (Date.now() - start < ms) {
    let t;
    try { t = await chrome.tabs.get(tabId); } catch (e) { throw fail("tab_gone", GONE); }
    // (t.url is only visible on pages the connector may open: an empty tab shows none)
    if (t.status === "loading") seenLoading = true;
    else if (t.status === "complete" && (seenLoading || (t.url && t.url !== before) || Date.now() - start > 5000)) return;
    await sleep(200);
  }
}
// After a click: wait for the next page if one loads, or a moment for this one to change.
async function settle(tabId) {
  const start = Date.now();
  let navigated = false;
  while (Date.now() - start < 20000) {
    await sleep(250);
    let t;
    try { t = await chrome.tabs.get(tabId); } catch (e) { return {gone: true, navigated}; }
    if (t.status === "loading") navigated = true;
    else if (navigated || Date.now() - start > 1500) return {navigated};
  }
  return {navigated};
}
async function inPage(tabId, fn, arg) {
  let res;
  try {
    await chrome.scripting.executeScript({target: {tabId}, files: ["page.js"]});
    [res] = await chrome.scripting.executeScript({
      target: {tabId}, args: [fn, arg === undefined ? null : arg],
      func: (fn, arg) => {
        try {
          const v = BidPilotPage[fn](arg);
          return v && typeof v.then === "function"
            ? v.then(x => ({v: x}), e => ({e: String((e && e.message) || e)})) : {v};
        } catch (e) { return {e: String((e && e.message) || e)}; }
      }});
  } catch (e) {
    const gone = await chrome.tabs.get(tabId).then(() => false, () => true);
    throw gone ? fail("tab_gone", GONE) : fail("page", String((e && e.message) || e));
  }
  const r = res && res.result;
  if (!r) throw fail("page", "The page didn't answer.");
  if (r.e) throw fail("page", r.e);
  return r.v === undefined ? null : r.v;
}

