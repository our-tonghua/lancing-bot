// BidPilot's page helpers. The same code reads pages in BidPilot's own browser and, through BidPilot Connector,
// reads and fills them in yours. bot/page.js is the original; connector/page.js is a copy of it (keep them equal).
// It only reads the page, fills in fields and clicks what BidPilot was asked to click: it never sends anything
// anywhere by itself.
var BidPilotPage = (function () {
  "use strict";
  const visible = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                        && getComputedStyle(el).visibility !== 'hidden';
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();

  // ---------------------------------------------------------------- reading
  // Warning signs (safety.py decides what they mean): the title, alerts and banners, frames, and Cloudflare's check.
  function signals() {
    const pick = sel => [...document.querySelectorAll(sel)].map(e => (e.innerText || '').trim()).filter(Boolean);
    return {
      title: document.title || '',
      alerts: pick('[role="alert"], .alert, .notification, .notice, .flash, [class*="banner"], [class*="warning"], '
                   + '[class*="suspend"], [class*="blocked"]').filter(t => t.length <= 400).slice(0, 12),
      frames: [...document.querySelectorAll('iframe')].map(f => f.src || '').slice(0, 20),
      length: (document.body ? document.body.innerText.length : 0),
      // Cloudflare's own check page, in any language ("Performing security verification", "Verify you are human").
      // Ordinary pages behind Cloudflare load its scripts too, so only the check page's own markers count.
      cf: !!(window._cf_chl_opt || document.querySelector(
        '#challenge-form, #challenge-stage, #challenge-running, #challenge-error-text, #challenge-success-text')),
    };
  }

  const cap = (t, n) => (t.length > n ? t.slice(0, n) : t);
  function text() { return cap((document.querySelector('main') || document.body || {}).innerText || '', 250000); }
  function bodyText() { return cap(document.body ? document.body.innerText : '', 250000); }
  function hrefs() { return [...document.querySelectorAll('a[href]')].map(e => e.getAttribute('href')); }
  function where() { return {url: location.href, title: document.title || ''}; }

  // The first link or button whose text has one of `words` (lowercase): whether there is one, and its link.
  function bidControl(words) {
    for (const a of document.querySelectorAll('a, button')) {
      const label = (a.innerText || '').trim().toLowerCase();
      if (words.some(w => label.includes(w))) return {found: true, href: a.getAttribute('href') || ''};
    }
    return {found: false, href: ''};
  }
  function clickBidControl(words) {
    for (const a of document.querySelectorAll('a, button')) {
      const label = (a.innerText || '').trim().toLowerCase();
      if (words.some(w => label.includes(w))) { a.click(); return true; }
    }
    return false;
  }

  // The proposal form's fields, with their labels, each marked so it can be filled in later.
  function collectFields() {
    // The proposal form is the form with a textarea, or the biggest form on the page.
    const forms = [...document.querySelectorAll('form')].filter(visible);
    let root = forms.find(f => f.querySelector('textarea')) ||
               forms.sort((a, b) => b.querySelectorAll('input,textarea,select').length -
                                    a.querySelectorAll('input,textarea,select').length)[0] ||
               document.querySelector('main') || document.body;
    document.querySelectorAll('[data-wbot-idx]').forEach(e => e.removeAttribute('data-wbot-idx'));
    const els = [...root.querySelectorAll(
        'input, textarea, select, [contenteditable="true"], button, [role="button"]')];
    const out = [];
    let idx = 0;
    for (const el of els) {
      const tag = el.tagName.toLowerCase();
      const type = (el.getAttribute('type') || '').toLowerCase();
      if (type === 'hidden' || type === 'file') continue;
      if (!visible(el) && !(type === 'checkbox' || type === 'radio')) continue;
      let kind = tag === 'select' ? 'select'
               : tag === 'textarea' ? 'textarea'
               : el.isContentEditable && tag !== 'input' ? 'richtext'
               : (tag === 'button' || el.getAttribute('role') === 'button' || type === 'submit') ? 'button'
               : (type === 'checkbox' || type === 'radio') ? type
               : 'text';
      let label = '';
      if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) label = l.innerText; }
      if (!label && el.closest('label')) label = el.closest('label').innerText;
      if (!label) label = el.getAttribute('aria-label') || '';
      if (!label && el.parentElement) label = el.parentElement.innerText;
      if (!label && el.parentElement && el.parentElement.parentElement) label = el.parentElement.parentElement.innerText;
      const f = { idx, kind, label: clean(label).slice(0, 200) };
      if (el.name) f.name = el.name;
      if (type && kind === 'text') f.input_type = type;
      if (el.placeholder) f.placeholder = clean(el.placeholder).slice(0, 120);
      if (el.required || el.getAttribute('aria-required') === 'true') f.required = true;
      if (kind === 'select') f.options = [...el.options].slice(0, 40).map(o => ({value: o.value, text: clean(o.text)}));
      if (kind === 'radio' || kind === 'checkbox') f.value = el.value;
      if (kind === 'button') f.label = clean(el.innerText || el.value || label).slice(0, 80);
      if (el.maxLength > 0) f.max_length = el.maxLength;
      el.setAttribute('data-wbot-idx', String(idx));
      out.push(f); idx++;
    }
    return { fields: out, context: clean(root.innerText).slice(0, 5000) };
  }

  // Conversations listed in the inbox: links whose path matches `pattern`, with a preview of each.
  function listConversations(pattern) {
    const rx = new RegExp(pattern);
    const out = [], seen = new Set();
    for (const a of document.querySelectorAll('a[href]')) {
      const href = a.getAttribute('href');
      let url;
      try { url = new URL(href, location.href); } catch (e) { continue; }
      if (!rx.test(url.pathname) || url.pathname.replace(/\/$/, '') === location.pathname.replace(/\/$/, '')) continue;
      const key = url.origin + url.pathname;
      if (seen.has(key)) continue;
      seen.add(key);
      let t = clean(a.innerText);
      let el = a;
      for (let i = 0; i < 4 && t.length < 25 && el.parentElement; i++) { el = el.parentElement; t = clean(el.innerText); }
      out.push({url: key, preview: t.slice(0, 400)});
    }
    return out;
  }

  // The conversation's message box and its Send button, marked for typing and sending.
  function messageBox() {
    const low = s => clean(s).toLowerCase();
    document.querySelectorAll('[data-wbot-reply]').forEach(e => e.removeAttribute('data-wbot-reply'));
    const boxes = [...document.querySelectorAll('textarea, [contenteditable="true"], [contenteditable=""]')]
      .filter(visible).filter(el => !el.closest('[aria-hidden="true"]'));
    if (!boxes.length) return {box: false};
    boxes.sort((a, b) => b.offsetWidth * b.offsetHeight - a.offsetWidth * a.offsetHeight);
    const box = boxes[0];
    box.setAttribute('data-wbot-reply', 'box');
    const words = ['send', 'enviar', 'responder', 'reply', 'mandar'];
    const label = b => low([b.innerText, b.value, b.getAttribute('aria-label'), b.title,
                            String(b.className || '')].join(' '));
    const pick = scope => {
      const btns = [...scope.querySelectorAll('button, [role="button"], input[type="submit"]')].filter(visible)
        .filter(b => b !== box);
      return btns.find(b => words.some(w => label(b).includes(w))) ||
             btns.find(b => (b.getAttribute('type') || '') === 'submit');
    };
    let btn = null;
    for (let scope = box.closest('form') || box.parentElement, i = 0; scope && i < 5 && !btn; scope = scope.parentElement, i++)
      btn = pick(scope);
    if (btn) btn.setAttribute('data-wbot-reply', 'send');
    return {box: true, kind: box.tagName.toLowerCase() === 'textarea' ? 'textarea' : 'richtext', send: !!btn,
            send_label: btn ? low(btn.innerText || btn.value || btn.getAttribute('aria-label') || btn.title).slice(0, 40) : ''};
  }

  // Your own profile: links to a Workana freelancer profile on the page, most frequent first (on your dashboard,
  // the menu and the "view profile" links all point at yours).
  function profileLinks() {
    const seen = {};
    for (const a of document.querySelectorAll('a[href*="/freelancer/"]')) {
      const m = a.href.match(/^https?:\/\/(?:www\.)?workana\.com\/(?:[a-z]{2}(?:-[a-z]{2})?\/)?freelancer\/[^\/?#]+/i);
      if (m) seen[m[0]] = (seen[m[0]] || 0) + 1;
    }
    return Object.entries(seen).sort((a, b) => b[1] - a[1]).map(e => e[0]);
  }

  // Links on the page that leave Workana (GitHub, a portfolio site...): the only links a profile may gain.
  function outsideLinks() {
    return [...new Set([...document.querySelectorAll('a[href^="http"]')].map(a => a.href.split('#')[0])
      .filter(u => !/^https?:\/\/([a-z0-9-]+\.)*workana\.com/i.test(u))
      .filter(u => !/(facebook|instagram|twitter|x|youtube|linkedin)\.com\/(company\/)?workana/i.test(u))
      .filter(u => !/apps\.apple\.com|play\.google\.com/i.test(u)))].slice(0, 40);
  }

  // ---------------------------------------------------------------- filling in (your browser)
  // BidPilot's own browser types with Playwright. In your browser the connector fills fields the way the browser's
  // own editing does (insertText), so the page's code sees ordinary input; if that's not possible in a background
  // tab, it sets the value and sends the same events.
  const same = (a, b) => String(a).replace(/\r\n/g, '\n') === String(b).replace(/\r\n/g, '\n');
  function setValue(el, value) {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
                : el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  }
  function typeInto(el, value) {
    el.scrollIntoView({block: 'center'});
    el.focus();
    if (el.isContentEditable && !(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
      const range = document.createRange();
      range.selectNodeContents(el);
      const sel = window.getSelection();
      sel.removeAllRanges(); sel.addRange(range);
      const ok = value ? document.execCommand('insertText', false, value) : document.execCommand('delete');
      if (!ok || clean(el.innerText) !== clean(value)) {
        el.textContent = value;
        el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: value}));
      }
      return;
    }
    if (el.select) el.select();
    const ok = value ? document.execCommand('insertText', false, value) : document.execCommand('delete');
    if (!ok || !same(el.value, value)) setValue(el, value);
    else el.dispatchEvent(new Event('change', {bubbles: true}));
  }
  function choose(el, value) {
    const opts = [...el.options], v = clean(value).toLowerCase();
    const o = opts.find(o => o.value === value) || opts.find(o => clean(o.text).toLowerCase() === v);
    if (!o) throw new Error(`no option "${value}"`);
    el.focus();
    setValue(el, o.value);
  }
  function tick(el, want) {
    if (el.checked !== want) el.click();
    if (el.checked !== want) { el.checked = want; el.dispatchEvent(new Event('change', {bubbles: true})); }
  }
  // Fill one field marked by collectFields().
  function fill(a) {
    const el = document.querySelector(`[data-wbot-idx="${a.idx}"]`);
    if (!el) throw new Error(`field ${a.idx} is no longer on the page`);
    if (a.kind === 'select') choose(el, String(a.value));
    else if (a.kind === 'checkbox' || a.kind === 'radio') tick(el, ['true', '1', 'yes'].includes(String(a.value).toLowerCase()));
    else typeInto(el, String(a.value));
    if (el.blur) el.blur();
    return true;
  }
  function clickIdx(idx) {
    const el = document.querySelector(`[data-wbot-idx="${idx}"]`);
    if (!el) return false;
    el.scrollIntoView({block: 'center'});
    el.click();
    return true;
  }
  // After clicking Send: is the form still there on the same page, and what errors does it show?
  function formState(before) {
    const still = document.querySelectorAll('[data-wbot-idx]').length > 0 && location.href === before;
    const errors = still ? [...document.querySelectorAll('.error, .has-error, .alert-danger, [role=alert], .invalid-feedback')]
      .map(e => e.innerText.trim()).filter(Boolean).join(' | ') : '';
    return {still, errors, url: location.href};
  }
  // Type a reply into the conversation's box (without sending it).
  function fillMessage(value) {
    const info = messageBox();
    if (info.box) {
      const box = document.querySelector('[data-wbot-reply="box"]');
      typeInto(box, String(value));
    }
    return info;
  }
  // Typing a reply a few characters at a time (BidPilot sets the pace): first the box is emptied, with the caret in it.
  function typeStart() {
    const info = messageBox();
    if (info.box) {
      const box = document.querySelector('[data-wbot-reply="box"]');
      typeInto(box, '');
      caretToEnd(box);
    }
    return info;
  }
  function caretToEnd(el) {
    el.focus();
    if (el.isContentEditable && !(el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement)) {
      const range = document.createRange();
      range.selectNodeContents(el);
      range.collapse(false);
      const sel = window.getSelection();
      sel.removeAllRanges(); sel.addRange(range);
    } else if (typeof el.selectionStart === 'number') {
      el.selectionStart = el.selectionEnd = el.value.length;
    }
  }
  // The next few characters, at the end of what's in the box (as typing does: the page sees each one come in).
  function typeMore(chunk) {
    const box = document.querySelector('[data-wbot-reply="box"]');
    if (!box) return false;
    const s = String(chunk);
    caretToEnd(box);
    if (!document.execCommand('insertText', false, s)) {
      if (box.isContentEditable && !(box instanceof HTMLTextAreaElement || box instanceof HTMLInputElement)) {
        box.append(document.createTextNode(s));
        box.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: s}));
      } else {
        setValue(box, box.value + s);
      }
    }
    return true;
  }
  function clickSend() {
    const b = document.querySelector('[data-wbot-reply="send"]');
    if (!b) return false;
    b.click();
    return true;
  }
  function pressEnter() {
    const box = document.querySelector('[data-wbot-reply="box"]');
    if (!box) return false;
    box.focus();
    for (const type of ['keydown', 'keypress', 'keyup'])
      box.dispatchEvent(new KeyboardEvent(type, {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}));
    return true;
  }
  function boxValue() {
    const box = document.querySelector('[data-wbot-reply="box"]');
    if (!box) return null;
    return box.tagName.toLowerCase() === 'textarea' ? box.value : box.innerText;
  }
  // Wait until the page stops changing for `ms` (at most `max`): it has finished drawing itself.
  function quiet(a) {
    const ms = (a && a.ms) || 800, max = (a && a.max) || 10000;
    return new Promise(resolve => {
      let t = null, cap = null, done = false;
      const finish = () => {
        if (done) return;
        done = true; obs.disconnect(); clearTimeout(t); clearTimeout(cap); resolve(true);
      };
      const obs = new MutationObserver(() => { clearTimeout(t); t = setTimeout(finish, ms); });
      obs.observe(document.documentElement, {subtree: true, childList: true, attributes: true, characterData: true});
      t = setTimeout(finish, ms);
      cap = setTimeout(finish, max);
    });
  }

  return {signals, text, bodyText, hrefs, where, bidControl, clickBidControl, collectFields, listConversations,
          messageBox, profileLinks, outsideLinks, fill, clickIdx, formState, fillMessage, clickSend, pressEnter,
          boxValue, quiet, typeStart, typeMore};
})();

