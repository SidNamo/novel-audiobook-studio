/* Browser check of the common pager (TASK-082, TASK-085; run by tests/test_pager_ui.py) at 1280 / 390 px.
 * 50 rows a page; « ‹ [page numbers of the current group of 10] › » + page box with [이동] and Enter,
 * '전체 N개 중 a~b (p / P 페이지)', disabled where they lead nowhere, a wrong number is refused, the current page marked
 * aria-current. S2 (107 segments, 3 pages): numbers, ends, box. Every paged screen (text, S1, S3, S5, S8 both lists,
 * logs) shows the same pager. Logs (1200 lines, 24 pages): › 1 → 11, 23 then ‹ → 11, page 13 numbers (390 px: '…'
 * between 14 and 20), new lines written while on page 3 keep page 3; the file cut short while on the last page moves to
 * the new last page. No JS errors, no horizontal scroll.
 * env PAGER_UI = {base, book, logs, shots, lines}. Prints one JSON line. */
const fs = require("fs");
const path = require("path");
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.PAGER_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 80) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(150); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const state = (page, id) => page.evaluate(id => { const p = document.getElementById(id); if (!p) return null;
  const d = c => { const b = p.querySelector(".pg-" + c); return b ? b.disabled : null; };
  const vis = e => getComputedStyle(e).display !== "none";
  const nav = ["first", "prev", "next", "last"].map(c => p.querySelector(".pg-" + c)).filter(Boolean);
  const cur = p.querySelector(".pg-num[aria-current=page]");
  return {info: (p.querySelector(".pg-info") || {}).textContent || "", first: d("first"), prev: d("prev"), next: d("next"), last: d("last"),
    syms: nav.map(b => b.textContent), names: nav.map(b => [b.getAttribute("aria-label"), b.title]),
    jump: (p.querySelector(".pg-jump") || {}).textContent || null,
    nums: [...p.querySelectorAll(".pg-num")].map(b => +b.textContent), shown: [...p.querySelectorAll(".pg-num")].filter(vis).map(b => +b.textContent),
    ells: [...p.querySelectorAll(".pg-ell")].filter(vis).length, cur: cur ? +cur.textContent : null,
    input: (p.querySelector(".pg-in") || {}).value, rows: p.parentElement.querySelectorAll("tbody tr").length}; }, id);
const infoHas = (page, id, s) => until(async () => { const x = await state(page, id); return x && x.info.includes(s) ? x : null; });
function logLine(i) {
  return JSON.stringify({timestamp: new Date().toISOString().replace("Z", "+00:00"), level: "INFO", event_type: "pager_test",
    service: "worker-test", event_id: `pg${Date.now()}_${i}`, message: `pager line ${i}`}) + "\n";
}
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const width of [1280, 390]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
      const c = {};
      // ---- S2: numbers, ends, input
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S2`);
      c.s2_first = await infoHas(page, "s2-pager", "(1 / ");
      c.s2_first_wide = await wide(page);
      await page.click("#s2-pager .pg-num >> text=2");
      c.s2_num2 = await infoHas(page, "s2-pager", "(2 / ");
      await page.click("#s2-pager .pg-last");
      c.s2_last = await until(async () => { const x = await state(page, "s2-pager"); return x && x.last === true ? x : null; });
      await page.fill("#s2-pager .pg-in", "2");
      await page.press("#s2-pager .pg-in", "Enter");
      c.s2_enter = await infoHas(page, "s2-pager", "(2 / ");
      await page.click("#s2-pager .pg-first");
      c.s2_back = await until(async () => { const x = await state(page, "s2-pager"); return x && x.first === true && x.info.includes("(1 / ") ? x : null; });
      await page.fill("#s2-pager .pg-in", "3");
      await page.click("#s2-pager .pg-jump");
      c.s2_jump = await infoHas(page, "s2-pager", "(3 / ");
      await page.fill("#s2-pager .pg-in", "9999");
      await page.press("#s2-pager .pg-in", "Enter");
      c.s2_bad_toast = await until(() => page.evaluate(() => { const t = document.getElementById("toast"); return t && !t.classList.contains("hidden") && t.textContent.includes("페이지 번호") ? t.textContent : null; }));
      c.s2_bad_stays = (await state(page, "s2-pager")).info.includes("(3 / ");
      c.s2_wide = await wide(page);
      if (cfg.shots) await page.locator("#s2-pager").screenshot({path: `${cfg.shots}/pager_s2_${width}.png`});
      // ---- the same pager on every paged screen
      c.screens = {};
      for (const [route, id] of [["text", "text-pager"], ["review/S1", "s1-pager"], ["review/S3", "s3-pager"], ["review/S3", "perf-pager"],
                                  ["review/S5", "s5-pager"], ["review/S8", "s8-pager"], ["review/S8", "s8-items-pager"], ["logs", "book-logs-pager"]]) {
        await page.goto(`${cfg.base}/#/book/${cfg.book}/${route}`);
        const x = await until(async () => { const s = await state(page, id); return s && s.info ? s : null; }, 40);
        c.screens[id] = x ? {syms: x.syms, names: x.names, jump: x.jump, cur: x.cur, info: x.info} : null;
        c.screens[id + "_wide"] = await wide(page);
      }
      // ---- logs: live updates keep the page; shrink → last page
      await page.goto(`${cfg.base}/#/logs`);
      await page.click(".tabs >> text=진행");
      await page.fill("input[placeholder=검색어]", "pager line");
      await page.click("text=조회");
      c.log_first = await infoHas(page, "logs-pager", "(1 / ");
      c.log_first_wide = await wide(page);
      await page.click("#logs-pager .pg-next");
      c.log_g2 = await infoHas(page, "logs-pager", "(11 / ");
      await page.fill("#logs-pager .pg-in", "23");
      await page.press("#logs-pager .pg-in", "Enter");
      c.log_23 = await infoHas(page, "logs-pager", "(23 / ");
      await page.click("#logs-pager .pg-prev");
      c.log_23_prev = await infoHas(page, "logs-pager", "(11 / ");
      await page.click("#logs-pager .pg-num >> text=12");
      c.log_12 = await infoHas(page, "logs-pager", "(12 / ");
      await page.fill("#logs-pager .pg-in", "13");
      await page.press("#logs-pager .pg-in", "Enter");
      c.log_13 = await infoHas(page, "logs-pager", "(13 / ");
      c.log_13_wide = await wide(page);
      if (cfg.shots) await page.locator("#logs-pager").screenshot({path: `${cfg.shots}/pager_logs13_${width}.png`});
      await page.click("#logs-pager .pg-last");
      c.log_end = await until(async () => { const x = await state(page, "logs-pager"); return x && x.last === true ? x : null; });
      await page.click("#logs-pager .pg-first");
      c.log_start = await infoHas(page, "logs-pager", "(1 / ");
      await page.fill("#logs-pager .pg-in", "3");
      await page.press("#logs-pager .pg-in", "Enter");
      c.log_p3 = await infoHas(page, "logs-pager", "(3 / ");
      const before = c.log_p3 && c.log_p3.info;
      await page.fill("#logs-pager .pg-in", "7");   // typed, not sent: a live refresh must not overwrite it
      let more = ""; for (let i = 1000; i < 1015; i++) more += logLine(i);
      fs.appendFileSync(path.join(cfg.logs, "progress.jsonl"), more);
      await sleep(3000);
      c.log_typed_kept = (await state(page, "logs-pager")).input;   // the box keeps "7" while it has focus
      await page.fill("#logs-pager .pg-in", "3");   // [이동] to the page already shown: the box is released, the refresh lands
      await page.click("#logs-pager .pg-jump");
      c.log_live = await until(async () => { const x = await state(page, "logs-pager"); return x && x.info !== before && x.info.includes("(3 / ") ? x : null; });
      await page.click("#logs-pager .pg-last");
      c.log_last = await until(async () => { const x = await state(page, "logs-pager"); return x && x.last === true ? x : null; });
      const keep = fs.readFileSync(path.join(cfg.logs, "progress.jsonl"), "utf8").split("\n").filter(Boolean).filter(l => !l.includes("pager line") || /pager line [0-9]"/.test(l));
      fs.writeFileSync(path.join(cfg.logs, "progress.jsonl"), keep.join("\n") + "\n");   // only "pager line 0..9" stay
      c.log_shrunk = await until(async () => { const x = await state(page, "logs-pager"); return x && x.info.includes("(1 / 1 ") ? x : null; });
      c.log_wide = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/pager_logs_${width}.png`, fullPage: false});
      // restore the 95 lines for the next width
      let back = ""; for (let i = 10; i < cfg.lines; i++) back += logLine(i);
      fs.appendFileSync(path.join(cfg.logs, "progress.jsonl"), back);
      out.checks[`w${width}`] = c;
      await ctx.close();
    }
  } catch (e) {
    out.errors.push("script: " + (e && e.stack || e));
  } finally {
    await browser.close();
    console.log(JSON.stringify(out));
  }
})();
