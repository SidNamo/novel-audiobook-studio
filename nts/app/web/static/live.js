/* Live updates (vanilla JS, no build step).
 *
 * Live   – one EventSource on /api/events. The server sends only change *scopes* ("s2:<book>", "jobs:<book>",
 *          "s8:<edition>", "notif", "logs:app" …) plus a cursor. Each screen registers handlers for the scopes it
 *          shows; a handler is debounced, never runs twice at once, and fetches only what changed (since=cursor).
 *          SSE down → automatic reconnect; 3 failures (or HTTP 503 = connection limit) → poll /api/changes every 3 s
 *          and retry SSE every 60 s. Hidden tab → disconnect; visible again → reconnect and refresh every handler.
 * liveList – keyed list (table body or any container) patched in place: unchanged rows are untouched, changed rows
 *          are replaced unless the user is editing them (focused field, unsaved input, text selection, playing
 *          audio) – then the update waits until focus leaves. New rows flash briefly. If the list end was in view the
 *          page follows new rows, otherwise a "새 항목 N개" button appears. Scroll position is preserved.
 * slot   – a container re-rendered only when its data signature changes (same editing protection).
 */
"use strict";

const Live = (() => {
  const subs = new Set();
  let es = null, cursor = null, fails = 0, pollT = null, sseRetryT = null, retryT = null, helloT = null, logsSig = null;
  let mode = "connecting";
  const MODE_TITLE = {sse: "실시간 갱신: 연결됨", poll: "실시간 연결 불가 – 3초마다 확인 중", off: "탭이 숨겨져 갱신을 멈춤",
    connecting: "실시간 갱신: 연결 중…"};
  function setMode(m) {
    mode = m;
    const d = document.getElementById("livedot");
    if (d) { d.className = "livedot " + m; d.title = MODE_TITLE[m] || m; d.setAttribute("aria-label", MODE_TITLE[m] || m); }
  }
  const matches = (sub, scopes) => scopes.includes("*") ||
    scopes.some(s => sub.match.some(p => p.endsWith("*") ? s.startsWith(p.slice(0, -1)) : s === p));

  function on(match, fn, opt) {
    opt = opt || {};
    const sub = {match: Array.isArray(match) ? match : [match], fn, debounce: opt.debounce ?? 300, persistent: !!opt.persistent,
      scopes: new Set(), timer: null, running: false, again: false, dead: false, hiddenPending: false};
    subs.add(sub);
    return sub;
  }
  function off(sub) { if (!sub) return; sub.dead = true; clearTimeout(sub.timer); subs.delete(sub); }
  /* Route change: drop every screen handler (global ones such as notifications are persistent). */
  function reset() { for (const s of [...subs]) if (!s.persistent) off(s); }
  function schedule(sub, scopes, delay) {
    for (const s of scopes) sub.scopes.add(s);
    if (document.hidden) { sub.hiddenPending = true; return; }
    clearTimeout(sub.timer);
    sub.timer = setTimeout(() => run(sub), delay ?? sub.debounce);
  }
  async function run(sub) {
    if (sub.dead) return;
    if (sub.running) { sub.again = true; return; }
    const sc = [...sub.scopes];
    sub.scopes.clear();
    sub.running = true;
    try { await sub.fn(sc); } catch (e) { console.warn("live refresh failed", e); }
    finally { sub.running = false; }
    if (sub.again && !sub.dead) { sub.again = false; schedule(sub, []); }
  }
  function dispatch(scopes) { if (!scopes || !scopes.length) return; for (const sub of [...subs]) if (matches(sub, scopes)) schedule(sub, scopes); }
  /* Run one handler right away (after a user action), merging with a pending debounce. */
  function now(sub) { if (sub) schedule(sub, ["*"], 0); }

  function closeES() { if (es) { es.close(); es = null; } clearTimeout(helloT); }
  function connect() {
    clearTimeout(retryT);
    if (document.hidden || es) return;
    if (!("EventSource" in window)) return startPoll();
    setMode("connecting");
    const src = new EventSource("/api/events" + (cursor != null ? "?cursor=" + cursor : ""));
    es = src;
    // A buffering proxy can hold the stream open without delivering anything: no hello in 8 s → poll instead.
    helloT = setTimeout(() => { if (es === src) { closeES(); fails = 3; startPoll(); } }, 8000);
    src.addEventListener("hello", e => {
      clearTimeout(helloT);
      const d = JSON.parse(e.data);
      fails = 0;
      stopPoll();
      setMode("sse");
      const caught = cursor != null ? (d.scopes || []) : [];
      cursor = d.cursor;
      logsSig = d.logs || logsSig;
      dispatch(caught);
    });
    src.addEventListener("change", e => { const d = JSON.parse(e.data); cursor = d.cursor; dispatch(d.scopes); });
    src.onerror = () => {
      if (es !== src) return;
      if (src.readyState === EventSource.CLOSED) {  // HTTP error (e.g. 503 connection limit) – browser gave up
        closeES();
        fails++;
        if (fails >= 3) startPoll(); else retryT = setTimeout(connect, 1500 * fails);
      } else setMode("connecting");  // the browser reconnects by itself (Last-Event-ID = cursor)
    };
  }
  function stopPoll() { clearTimeout(pollT); pollT = null; clearTimeout(sseRetryT); sseRetryT = null; }
  function startPoll() {
    closeES();
    if (document.hidden) return;
    setMode("poll");
    if (pollT) return;
    const tick = async () => {
      pollT = setTimeout(tick, 3000);
      if (document.hidden) return;
      try {
        const r = await fetch("/api/changes" + (cursor != null ? "?cursor=" + cursor : ""), {cache: "no-store"});
        if (!r.ok) return;
        const d = await r.json();
        const sc = cursor != null ? [...d.scopes] : [];
        if (logsSig) for (const k of Object.keys(d.logs || {})) if (logsSig[k] !== d.logs[k]) sc.push("logs:" + k);
        logsSig = d.logs;
        cursor = d.cursor;
        dispatch(sc);
      } catch (e) { /* server restarting – keep polling */ }
    };
    tick();
    sseRetryT = setTimeout(() => { stopPoll(); fails = 0; connect(); }, 60000);
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { closeES(); stopPoll(); clearTimeout(retryT); setMode("off"); return; }
    if (fails >= 3) startPoll(); else connect();
    for (const sub of [...subs]) { sub.hiddenPending = false; schedule(sub, ["*"], 50); }  // catch up at once
  });
  setInterval(() => { if (!document.hidden) dispatch(["tick"]); }, 30000);
  function start() { if (!es && !pollT) connect(); }
  return {on, off, reset, now, dispatch, start, get mode() { return mode; }, get cursor() { return cursor; }};
})();

// ------------------------------------------------------------- DOM helpers
/* The user is working inside `el`: a focused field, typed-but-unsaved input, a text selection or playing audio. */
function liveEditing(el) {
  if (!el || !el.isConnected) return false;
  if (el.dataset && el.dataset.dirty) return true;
  if (el.querySelector && el.querySelector("[data-dirty]")) return true;
  const a = document.activeElement;
  if (a && a !== document.body && el.contains(a) && a.matches("input:not([type=checkbox]):not([type=radio]),textarea,select,[contenteditable]")) return true;
  const s = window.getSelection && window.getSelection();
  if (s && !s.isCollapsed && s.anchorNode && el.contains(s.anchorNode)) return true;
  for (const au of el.querySelectorAll ? el.querySelectorAll("audio") : []) if (!au.paused) return true;
  return false;
}
/* Swap old → new keeping <details> open state and keyboard focus position (by index among focusables). */
function liveSwap(oldEl, newEl) {
  const od = oldEl.querySelectorAll("details"), nd = newEl.querySelectorAll("details");
  od.forEach((d, i) => { if (nd[i]) nd[i].open = d.open; });
  const a = document.activeElement;
  let fi = -1;
  if (a && oldEl.contains(a)) fi = [...oldEl.querySelectorAll("a,button,input,select,textarea")].indexOf(a);
  oldEl.replaceWith(newEl);
  if (fi >= 0) { const t = newEl.querySelectorAll("a,button,input,select,textarea")[fi]; if (t) t.focus({preventScroll: true}); }
}
function _markDirty(e) {
  const t = e.target;
  if (!t.matches || !t.matches("input,textarea,select") || t.matches("[type=checkbox],[type=radio]") || t.closest("[data-nodirty]")) return;
  const row = t.closest("[data-k]");
  if (row) row.dataset.dirty = "1";
}

/* "새 항목 N개" floating button for new rows the user cannot see. */
const NewPill = (() => {
  let el = null;
  const unseen = new Set();
  const io = "IntersectionObserver" in window ? new IntersectionObserver(es => {
    for (const e of es) if (e.isIntersecting) { unseen.delete(e.target); io.unobserve(e.target); }
    draw();
  }) : null;
  function draw() {
    for (const x of [...unseen]) if (!x.isConnected) unseen.delete(x);
    if (!el) {
      el = document.createElement("button");
      el.id = "newpill";
      el.className = "newpill hidden";
      el.type = "button";
      el.onclick = () => {
        const list = [...unseen].sort((a, b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
        if (list[0]) list[0].scrollIntoView({block: "center", behavior: "smooth"});
        clear();
      };
      document.body.append(el);
    }
    if (!unseen.size) { el.classList.add("hidden"); return; }
    const up = [...unseen].every(x => x.getBoundingClientRect().bottom < 0);
    el.textContent = `${up ? "↑" : "↓"} 새 항목 ${unseen.size}개`;
    el.classList.remove("hidden");
  }
  function add(els) { for (const x of els) { unseen.add(x); if (io) io.observe(x); } draw(); }
  function clear() { if (io) for (const x of unseen) io.unobserve(x); unseen.clear(); draw(); }
  return {add, clear};
})();

/* Keyed list patched in place. opts: key(row)→string, render(row)→Element, newestFirst (new rows at the top),
 * follow (auto-scroll when the list end is in view, default true), cap (max rows kept). */
function liveList(container, opts) {
  const map = new Map();  // key → {el, sig, pending}
  let order = [];
  const keyOf = r => String(opts.key(r));
  container.addEventListener("input", _markDirty, true);
  container.addEventListener("change", _markDirty, true);
  // A click on a button in a row is the save/approve action: its typed values are being submitted.
  container.addEventListener("click", e => { const b = e.target.closest && e.target.closest("button"); if (b) { const r = b.closest("[data-k]"); if (r) delete r.dataset.dirty; } }, true);
  container.addEventListener("focusout", () => setTimeout(flush, 0));
  const sigOf = r => JSON.stringify(r);
  function make(k, r) { const el = opts.render(r); el.dataset.k = k; return el; }
  function flush() {
    for (const [k, en] of map) {
      if (en.pending === undefined || liveEditing(en.el)) continue;
      const r = en.pending; en.pending = undefined;
      if (r === null) { en.el.remove(); map.delete(k); continue; }
      const el = make(k, r); liveSwap(en.el, el); en.el = el; en.sig = sigOf(r); el.classList.add("changed");
    }
  }
  function anchor() {  // first row visible in the viewport (to keep it where it is)
    for (const k of order) { const en = map.get(k); if (!en) continue; const t = en.el.getBoundingClientRect().top; if (t >= 0) return [en.el, t]; }
    return null;
  }
  /* rows: changed (or all) rows; keys: the ordered keys of the whole window (default: rows' own keys = full list);
   initial: first load (no highlight); force: re-render the given rows even if their data did not change. */
  function update(rows, o) {
    o = o || {};
    const initial = !!o.initial;  // first load / filter change: no highlight, no "new" button
    const incoming = new Map(rows.map(r => [keyOf(r), r]));
    let want = (o.keys || rows.map(keyOf)).map(String);
    if (opts.cap) want = want.slice(0, opts.cap);
    const wantSet = new Set(want);
    const rect = container.getBoundingClientRect();
    const watching = opts.newestFirst ? rect.top >= -4 && rect.top < innerHeight : rect.bottom <= innerHeight + 40 && rect.bottom >= 0;
    const anc = anchor();
    for (const [k, en] of map) {
      if (wantSet.has(k)) continue;
      if (liveEditing(en.el)) { en.pending = null; en.el.classList.add("gone"); continue; }  // removed after editing
      en.el.remove(); map.delete(k);
    }
    const added = [];
    let prev = null;
    for (const k of want) {
      let en = map.get(k);
      const r = incoming.get(k);
      if (!en) {
        if (r === undefined) continue;
        en = {el: make(k, r), sig: sigOf(r)};
        map.set(k, en);
        if (!initial) { en.el.classList.add("fresh"); added.push(en.el); }
      } else if (r !== undefined) {
        const sg = sigOf(r);
        if (sg !== en.sig || o.force) {  // force: rows depend on outside data (e.g. character names) that changed
          if (liveEditing(en.el)) en.pending = r;
          else { const el = make(k, r); liveSwap(en.el, el); en.el = el; en.sig = sg; if (!initial) el.classList.add("changed"); }
        }
      }
      const at = prev ? prev.nextSibling : container.firstChild;
      if (en.el !== at) container.insertBefore(en.el, at);
      prev = en.el;
    }
    order = want.filter(k => map.has(k));
    for (const [k, en] of map) if (!wantSet.has(k) && en.pending === null) order.push(k);
    if (!added.length) { if (anc && anc[0].isConnected) { const d = anc[0].getBoundingClientRect().top - anc[1]; if (Math.abs(d) > 1) scrollBy(0, d); } return added; }
    if (watching && opts.follow !== false) {
      const target = opts.newestFirst ? added[0] : added[added.length - 1];
      if (!opts.newestFirst) target.scrollIntoView({block: "nearest"});
    } else {
      if (anc && anc[0].isConnected) { const d = anc[0].getBoundingClientRect().top - anc[1]; if (Math.abs(d) > 1) scrollBy(0, d); }
      NewPill.add(added.filter(x => { const b = x.getBoundingClientRect(); return b.bottom < 0 || b.top > innerHeight; }));
    }
    return added;
  }
  function clear() { map.clear(); order = []; container.replaceChildren(); }
  return {container, update, clear, flush, get keys() { return [...order]; }, get size() { return map.size; }, has: k => map.has(String(k))};
}

/* <table> with a fixed header row and a live <tbody>. */
function liveTable(headers, opts) {
  const body = document.createElement("tbody");
  const table = document.createElement("table");
  if (headers && headers.length) {
    const tr = document.createElement("tr");
    for (const x of headers) { const th = document.createElement("th"); th.textContent = x; tr.append(th); }
    const thead = document.createElement("thead");
    thead.append(tr);
    table.append(thead);
  }
  table.append(body);
  const l = liveList(body, opts);
  l.table = table;
  l.body = body;
  return l;
}

/* Container re-rendered only when JSON(data) changes; waits while the user is editing inside it. */
function slot(tag, attrs) {
  const el = document.createElement(tag || "div");
  for (const [k, v] of Object.entries(attrs || {})) if (k === "class") el.className = v; else el.setAttribute(k, v);
  let sig = null, pending = null;
  el.addEventListener("input", e => { if (e.target.matches && e.target.matches("input,textarea") && !e.target.closest("[data-nodirty]")) el.dataset.dirty = "1"; }, true);
  el.addEventListener("click", e => { if (e.target.closest && e.target.closest("button")) delete el.dataset.dirty; }, true);
  el.addEventListener("focusout", () => setTimeout(() => { if (pending && !liveEditing(el)) { const p = pending; pending = null; el.set(p[0], p[1], true); } }, 0));
  el.set = (data, render, force) => {
    const s = JSON.stringify(data);
    if (s === sig && !force) return false;
    if (liveEditing(el) && sig !== null) { pending = [data, render]; return false; }
    sig = s;
    const n = render(data);
    const a = document.activeElement;
    let fi = -1;
    if (a && el.contains(a)) fi = [...el.querySelectorAll("a,button,input,select,textarea")].indexOf(a);
    el.replaceChildren(...(Array.isArray(n) ? n : [n]));
    if (fi >= 0) { const t = el.querySelectorAll("a,button,input,select,textarea")[fi]; if (t) t.focus({preventScroll: true}); }
    return true;
  };
  el.invalidate = () => { sig = null; };
  return el;
}

/* Real-time log view (TASK-081) – `docker compose logs -f` for the server's own services in the browser.
 * One EventSource on /api/logs/stream: the server sends the last N lines (app/progress/errors merged by time), then
 * every new line; each message's id is the file position, so the browser's automatic reconnect continues exactly
 * there. SSE refused (connection limit) → poll /api/logs/live every 2 s, retry SSE after 60 s.
 * The page keeps at most N lines (200/500/1000/2000): older line elements are removed from the DOM, and lines that
 * arrive faster than one animation frame are batched (only the newest N of a batch are ever created).
 * Pause keeps receiving into a buffer of at most N lines (the button shows how many came in); hidden tab →
 * disconnect and render nothing; visible again → reconnect and show only the last N lines.
 * Filters (service, minimum level, text) are applied by the server: changing one reloads the last N matching lines. */
const LiveLogView = (() => {
  const MAXES = [200, 500, 1000, 2000], MSG_SHORT = 240, KEY = "nts.liveLogMax";
  let st = null;  // state of the view on screen (one at a time)
  const readMax = () => { try { const v = +localStorage.getItem(KEY); return MAXES.includes(v) ? v : 500; } catch (e) { return 500; } };
  const hhmmss = t => (t && t.length >= 23 ? t.slice(11, 23) : String(t || "")).replace("T", " ");

  function lineEl(x) {
    const el = document.createElement("div");
    el.className = "ll lv-" + (x.l || "INFO").toLowerCase();
    const span = (cls, text) => { const s = document.createElement("span"); s.className = cls; s.textContent = text; return s; };
    el.title = x.t + (x.k ? " · " + x.k + ".jsonl" : "") + (x.id ? " · " + x.id : "");
    const m = (x.m || "") + (x.id ? " [" + x.id + "]" : "");
    const msg = span("lm", m.length > MSG_SHORT ? m.slice(0, MSG_SHORT) : m);
    el.append(span("lt", hhmmss(x.t)), span("ls", x.s || "-"), span("lv", x.l || "INFO"), span("le", x.e || ""), msg);
    if (m.length > MSG_SHORT || x.cut) {
      el.classList.add("long");
      const more = span("lmore", x.cut ? ` … 펼치기 (${x.cut}자 중 ${m.length}자 표시)` : " … 펼치기");
      el.append(more);
      el.addEventListener("click", () => {
        if (window.getSelection && String(window.getSelection())) return;  // selecting text, not toggling
        const open = el.classList.toggle("open");
        msg.textContent = open ? m : m.slice(0, MSG_SHORT);
        more.textContent = open ? " 접기" : (x.cut ? ` … 펼치기 (${x.cut}자 중 ${m.length}자 표시)` : " … 펼치기");
      });
    }
    return el;
  }
  function noteEl(text) { const el = document.createElement("div"); el.className = "ll lnote"; el.textContent = text; return el; }

  function stop() {
    if (!st) return;
    st.dead = true;
    if (st.es) st.es.close();
    clearTimeout(st.pollT); clearTimeout(st.retryT); clearTimeout(st.qT);
    if (st.raf) cancelAnimationFrame(st.raf);
    document.removeEventListener("visibilitychange", st.onVis);
    st = null;
  }

  function mount(container) {
    stop();
    const s = st = {max: readMax(), paused: false, auto: true, pending: [], pendingCount: 0, queue: [], raf: 0,
      es: null, cursor: null, mode: "connecting", services: new Set(), filt: {service: "", level: "", q: ""}, dead: false,
      ignoreScroll: false, received: 0};
    const box = h("div", {class: "livelog", id: "livelog", role: "log", "aria-live": "off", tabindex: "0"});
    const status = h("span", {class: "small muted", id: "livelog-status"});
    const pauseBtn = h("button", {class: "secondary", id: "livelog-pause", type: "button"}, "일시정지");
    const autoCb = h("input", {type: "checkbox", id: "livelog-auto", checked: true});
    const maxSel = sel(MAXES.map(n => [String(n), `최대 ${n}줄`]), String(s.max), {id: "livelog-max", title: "브라우저에 남겨 둘 최대 줄 수"});
    const svcSel = sel([["", "모든 서비스"]], "", {id: "livelog-service"});
    const lvSel = sel([["", "모든 수준"], ["WARN", "WARN 이상"], ["ERROR", "ERROR만"]], "", {id: "livelog-level"});
    const qIn = h("input", {placeholder: "글자 필터", id: "livelog-q", style: "min-width:120px"});
    const clearBtn = h("button", {class: "secondary", type: "button", id: "livelog-clear"}, "화면 지우기");
    const bottomBtn = h("button", {class: "secondary", type: "button", id: "livelog-bottom"}, "맨 아래로");
    container.replaceChildren(
      h("p", {class: "small muted", id: "livelog-note"}, "이 서버의 모든 서비스(api·worker·텍스트 AI 워커·Alibaba 클라우드 워커)가 남기는 운영·진행·오류 로그를 생기는 대로 보여 줍니다(최근 줄이 아래). ",
        h("b", {}, "원격 nts-worker(회사·집 PC)의 로그는 여기 나오지 않습니다"), " – 그 PC에서 docker compose logs -f 로 확인하세요."),
      h("div", {class: "row livelog-ctl"}, pauseBtn, h("label", {class: "small"}, autoCb, " 자동 스크롤"), maxSel, svcSel, lvSel, qIn, bottomBtn, clearBtn),
      h("div", {class: "row"}, status),
      box);

    const atBottom = () => box.scrollHeight - box.scrollTop - box.clientHeight < 24;
    const toBottom = () => { s.ignoreScroll = true; box.scrollTop = box.scrollHeight; requestAnimationFrame(() => { s.ignoreScroll = false; }); };
    const setAuto = v => { s.auto = v; autoCb.checked = v; if (v) toBottom(); };
    const drawStatus = () => {
      const m = {sse: "실시간 연결됨", poll: "실시간 연결 불가 – 2초마다 확인 중", connecting: "연결 중…", off: "탭이 숨겨져 멈춤"}[s.mode] || s.mode;
      status.textContent = `${m} · 표시 ${box.childElementCount}줄 (최대 ${s.max}줄)` + (s.paused ? ` · 일시정지 중 – 새 줄 ${s.pendingCount}개 대기` : "");
      pauseBtn.textContent = s.paused ? `재개 (새 줄 ${s.pendingCount}개)` : "일시정지";
    };
    const trim = () => {
      const sh = box.scrollHeight;
      let n = box.childElementCount - s.max;
      while (n-- > 0) box.firstElementChild.remove();
      if (!s.auto) { const d = sh - box.scrollHeight; if (d > 0) { s.ignoreScroll = true; box.scrollTop -= d; requestAnimationFrame(() => { s.ignoreScroll = false; }); } }
    };
    const flush = () => {
      s.raf = 0;
      if (s.dead || document.hidden || !s.queue.length) return;
      const q = s.queue.length > s.max ? s.queue.slice(-s.max) : s.queue;
      s.queue = [];
      const frag = document.createDocumentFragment();
      for (const x of q) frag.append(x.note ? noteEl(x.note) : lineEl(x));
      box.append(frag);
      trim();
      if (s.auto) toBottom();
      drawStatus();
    };
    const learnServices = lines => {
      let added = false;
      for (const x of lines) if (x.s && !s.services.has(x.s)) { s.services.add(x.s); added = true; }
      if (!added) return;
      const v = svcSel.value;
      svcSel.replaceChildren(h("option", {value: ""}, "모든 서비스"), ...[...s.services].sort().map(n => h("option", {value: n, selected: n === v}, n)));
    };
    const add = (lines, info) => {
      info = info || {};
      lines = lines || [];
      s.received += lines.length;
      learnServices(lines);
      const items = [];
      if (info.gap) items.push({note: "… 로그 파일이 여러 번 회전되어 그 사이 줄 일부는 여기 나오지 않습니다 (JSONL 다운로드로 확인)"});
      if (info.skipped) items.push({note: `… 줄이 한꺼번에 너무 많이 들어와 ${info.skipped}줄을 건너뛰었습니다`});
      items.push(...lines);
      if (!items.length) return;
      if (s.paused) {
        s.pending.push(...items);
        s.pendingCount += lines.length;
        if (s.pending.length > s.max) s.pending.splice(0, s.pending.length - s.max);
        drawStatus();
        return;
      }
      s.queue.push(...items);
      if (s.queue.length > s.max) s.queue.splice(0, s.queue.length - s.max);
      if (!s.raf) s.raf = requestAnimationFrame(flush);
    };
    const url = (base, cursor) => base + "?" + q({n: s.max, service: s.filt.service, level: s.filt.level, q: s.filt.q, cursor});
    const closeES = () => { if (s.es) { s.es.close(); s.es = null; } };
    const startPoll = () => {
      closeES();
      s.mode = "poll"; drawStatus();
      clearTimeout(s.pollT);
      const tick = async () => {
        if (s.dead) return;
        s.pollT = setTimeout(tick, 2000);
        if (document.hidden) return;
        try {
          const r = await fetch(url("/api/logs/live", s.cursor), {cache: "no-store"});
          if (!r.ok || s.dead) return;
          const d = await r.json();
          s.cursor = d.cursor;
          add(d.lines, d);
        } catch (e) { /* server restarting – keep polling */ }
      };
      tick();
      clearTimeout(s.retryT);
      s.retryT = setTimeout(() => { if (!s.dead && !document.hidden) { clearTimeout(s.pollT); connect(false); } }, 60000);
    };
    /* fresh: drop what is shown and load the last N lines (filter change, tab visible again). */
    const connect = fresh => {
      closeES();
      clearTimeout(s.pollT);
      if (s.dead || document.hidden) return;
      if (fresh) { s.cursor = null; s.queue = []; s.pending = []; s.pendingCount = 0; box.replaceChildren(); }
      if (!("EventSource" in window)) return startPoll();
      s.mode = "connecting"; drawStatus();
      const es = s.es = new EventSource(url("/api/logs/stream", s.cursor));
      es.addEventListener("hello", e => {
        if (s.es !== es) return;
        const d = JSON.parse(e.data);
        s.cursor = e.lastEventId || s.cursor;
        s.mode = "sse";
        add(d.lines, d);
        drawStatus();
      });
      es.addEventListener("lines", e => { if (s.es !== es) return; s.cursor = e.lastEventId || s.cursor; const d = JSON.parse(e.data); add(d.lines, d); });
      es.onerror = () => {
        if (s.es !== es) return;
        if (es.readyState === EventSource.CLOSED) { s.cursor = es.lastEventId || s.cursor; startPoll(); }  // 503: too many connections
        else { s.mode = "connecting"; drawStatus(); }  // the browser reconnects by itself (Last-Event-ID)
      };
    };
    s.onVis = () => {
      if (s.dead) return;
      if (document.hidden) { closeES(); clearTimeout(s.pollT); clearTimeout(s.retryT); s.mode = "off"; drawStatus(); return; }
      connect(true);  // back: only the last N lines
    };
    document.addEventListener("visibilitychange", s.onVis);

    pauseBtn.onclick = () => {
      s.paused = !s.paused;
      if (!s.paused) {
        const p = s.pending; s.pending = []; s.pendingCount = 0;
        s.queue.push(...p);
        if (s.queue.length > s.max) s.queue.splice(0, s.queue.length - s.max);
        if (!s.raf) s.raf = requestAnimationFrame(flush);
      }
      drawStatus();
    };
    autoCb.onchange = () => setAuto(autoCb.checked);
    bottomBtn.onclick = () => setAuto(true);
    box.addEventListener("scroll", () => {
      if (s.ignoreScroll) return;
      const b = atBottom();
      if (!b && s.auto) setAuto(false);       // scrolled up: stop following
      else if (b && !s.auto) setAuto(true);   // back at the end: follow again
    }, {passive: true});
    maxSel.onchange = () => {
      s.max = +maxSel.value;
      try { localStorage.setItem(KEY, String(s.max)); } catch (e) { /* private mode */ }
      if (box.childElementCount > s.max) trim(); else connect(true);  // more room: load the older lines too
      drawStatus();
    };
    const refilter = () => { s.filt = {service: svcSel.value, level: lvSel.value, q: qIn.value.trim()}; connect(true); };
    svcSel.onchange = refilter;
    lvSel.onchange = refilter;
    qIn.addEventListener("input", () => { clearTimeout(s.qT); s.qT = setTimeout(refilter, 400); });
    qIn.addEventListener("keydown", e => { if (e.key === "Enter") { clearTimeout(s.qT); refilter(); } });
    clearBtn.onclick = () => { box.replaceChildren(); s.queue = []; drawStatus(); };
    connect(true);
    return {stop, get state() { return s; }};
  }
  return {mount, stop, get state() { return st; }};
})();
