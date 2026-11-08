// BidPilot Connector, on Workana pages. It does nothing unless BidPilot opened this tab with a one-time code
// in the address (…#bidpilot=<what>.<code>.<port>), or the tab is finishing such a request after you logged in.
(() => {
  const KEY = "bidpilot-connector";
  const MAX_AGE = 15 * 60 * 1000;
  const parse = hash => {
    const m = /(?:^#|&)bidpilot=(find|profile|login)\.([A-Za-z0-9_-]{16,64})\.(\d{2,5})(?:&|$)/.exec(hash || "");
    return m ? {action: m[1], code: m[2], port: Number(m[3]), at: Date.now()} : null;
  };
  const remember = req => sessionStorage.setItem(KEY, JSON.stringify(req));
  const forget = () => sessionStorage.removeItem(KEY);

  let req = parse(location.hash);
  if (req) {
    remember(req);   // kept for this tab only, so a Workana login page in between doesn't lose it
    history.replaceState(null, "", location.pathname + location.search);   // the code doesn't stay in the address
  } else {
    try { req = JSON.parse(sessionStorage.getItem(KEY) || "null"); } catch (e) { req = null; }
    if (!req) return;
    if (Date.now() - req.at > MAX_AGE) { forget(); return; }
  }

  // ---------- a small banner, styled apart from Workana's page ----------
  let root = null;
  function banner(text, buttons = [], kind = "") {
    if (!root) {
      const host = document.createElement("div");
      host.style.cssText = "position:fixed;top:16px;right:16px;z-index:2147483647";
      root = host.attachShadow({mode: "open"});
      document.documentElement.append(host);
    }
    const color = kind === "error" ? "#b3261e" : kind === "done" ? "#1b6e3a" : "#1f2a44";
    root.innerHTML = `<style>
      .b{font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;background:#fff;color:#1c2333;border:1px solid #d5dae3;
         border-left:5px solid ${color};border-radius:10px;box-shadow:0 8px 28px rgba(16,24,40,.18);padding:14px 16px;max-width:380px}
      .t{font-weight:700;margin-bottom:4px;color:${color}} .r{display:flex;gap:8px;margin-top:10px;justify-content:flex-end}
      button{font:inherit;font-weight:600;border-radius:8px;padding:7px 12px;cursor:pointer;border:1px solid #c8cfdb;background:#fff;color:#1c2333}
      button.p{background:#1f2a44;color:#fff;border-color:#1f2a44} button:focus-visible{outline:3px solid #6b8afd;outline-offset:2px}
    </style><div class="b" role="status"><div class="t">BidPilot</div><div class="x"></div><div class="r"></div></div>`;
    root.querySelector(".x").textContent = text;
    const row = root.querySelector(".r");
    for (const [label, fn, primary] of buttons) {
      const b = document.createElement("button");
      b.textContent = label;
      if (primary) b.className = "p";
      b.addEventListener("click", fn);
      row.append(b);
    }
    if (!buttons.length) row.remove();
  }
  const close = () => { if (root) root.host.remove(); root = null; };
  const send = msg => new Promise(resolve => {
    try { chrome.runtime.sendMessage({...msg, code: req.code, port: req.port}, r => resolve(r || {ok: false, error: "No answer from the connector."})); }
    catch (e) { resolve({ok: false, error: "The connector was updated. Reload this tab and try again."}); }
  });

  // ---------- where we are ----------
  const onLoginPage = /\/(login|signin|signup|entrar|ingresar|registr)/i.test(location.pathname)
    || !!document.querySelector('input[type="password"]');
  if (onLoginPage) {
    banner("Log in to Workana in this tab first. BidPilot carries on by itself after you log in.");
    return;
  }
  const PROFILE = /^https?:\/\/(?:www\.)?workana\.com\/(?:[a-z]{2}(?:-[a-z]{2})?\/)?freelancer\/[^\/?#]+/i;
  const onProfile = PROFILE.test(location.href);

  if (req.action === "find" && !onProfile) {
    // your own profile: on your dashboard, the menu and the "view profile" links all point at it
    const seen = {};
    for (const a of document.querySelectorAll('a[href*="/freelancer/"]')) {
      const m = PROFILE.exec(a.href);
      if (m) seen[m[0]] = (seen[m[0]] || 0) + 1;
    }
    const best = Object.entries(seen).sort((a, b) => b[1] - a[1])[0];
    if (best) {
      remember({...req, action: "profile"});
      location.assign(best[0]);
    } else {
      banner("Open your profile on Workana. BidPilot reads it as soon as you get there.");
    }
    return;
  }

  if (req.action === "find" || req.action === "profile") {
    banner("Reading your profile for BidPilot…");
    settled().then(async () => {
      const text = ((document.body && document.body.innerText) || "").replace(/\n{3,}/g, "\n\n").slice(0, 60000);
      const links = [...new Set([...document.querySelectorAll('a[href^="http"]')].map(a => a.href.split("#")[0])
        .filter(u => !/^https?:\/\/([a-z0-9-]+\.)*workana\.com/i.test(u))
        .filter(u => !/(facebook|instagram|twitter|x|youtube|linkedin)\.com\/(company\/)?workana/i.test(u))
        .filter(u => !/apps\.apple\.com|play\.google\.com/i.test(u)))].slice(0, 60);
      const r = await send({kind: "profile", page: {url: location.href.split("#")[0], title: document.title, text, links}});
      forget();
      if (r.ok) banner("Sent to BidPilot. Go back to the BidPilot tab to review your profile. You can close this tab.", [["Close tab", () => window.close(), true]], "done");
      else banner(`BidPilot didn't get it: ${r.error}`, [["OK", close]], "error");
    });
    return;
  }

  if (req.action === "login") {
    banner("Send your Workana login to BidPilot on this computer, so it can apply as you without logging in again? " +
           "Only do this if you just asked for it in BidPilot.",
      [["Cancel", () => { forget(); close(); }], ["Send to BidPilot", async () => {
        banner("Sending…");
        const r = await send({kind: "login"});
        forget();
        if (r.ok) banner("Sent. BidPilot is checking the login now and tells you how it went in the BidPilot tab. You can close this tab.", [["Close tab", () => window.close(), true]], "done");
        else banner(`BidPilot didn't get it: ${r.error}`, [["OK", close]], "error");
      }, true]]);
  }

  // A profile can fill in after the page loads: wait until its text stops growing (at most about 6 seconds).
  function settled() {
    return new Promise(resolve => {
      let last = -1, same = 0, tries = 0;
      const tick = () => {
        const n = document.body ? document.body.innerText.length : 0;
        same = n === last ? same + 1 : 0;
        last = n;
        if (same >= 2 || ++tries > 12) resolve(); else setTimeout(tick, 500);
      };
      setTimeout(tick, 600);
    });
  }
})();

