/* Browser check of TASK-087 (run by tests/test_bulk_confirm_ui.py): the S2 '확인 필요' card – sort select (default
 * confidence high → low, book order), '신뢰도 [0.90] 이상 [N개 저장]' with N = the server preview, the threshold remembered
 * after a reload, the preview (per speaker, per band, examples, warning, what is left out), [취소]; at 1280 px [저장] →
 * the rows leave and the count drops, '최근 일괄 저장 N개 [되돌리기]' → back except a segment saved again by hand.
 * No horizontal scroll at 390 px. env BULK_UI = {base, book, a, z, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.BULK_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 80) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const total = page => page.evaluate(() => { const b = document.querySelector('#review-card .rc-kind[data-kind="all"] b'); return b ? parseInt(b.textContent.replace(/[^0-9]/g, ""), 10) : null; });
const api = (page, url, opt) => page.evaluate(async ([u, o]) => (await fetch(u, o)).json(), [url, opt || {}]);
const confs = page => page.$$eval("#review-card .rc-row", rows => rows.map(r => { const m = r.innerText.match(/신뢰도 ([0-9.]+)/); return m ? parseFloat(m[1]) : null; }));
const seqs = page => page.$$eval("#review-card .rc-row", rows => rows.map(r => { const m = r.innerText.match(/#(\d+)/); return m ? parseInt(m[1], 10) : null; }).filter(x => x !== null));
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const width of [390, 1280]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
      page.on("dialog", d => d.accept());
      const c = {};
      const url = `${cfg.base}/#/book/${cfg.book}/review/S2`;
      await page.goto(url);
      await until(() => page.evaluate(() => document.querySelectorAll("#review-card .rc-row").length > 0 && /개 저장/.test((document.querySelector("#rc-bulk") || {}).textContent || "")));
      c.sort_default = await page.$eval("#rc-sort", s => s.value);
      const cd = (await confs(page)).filter(x => x !== null);
      c.conf_desc = cd.length > 5 && cd.every((x, i) => i === 0 || cd[i - 1] >= x);
      await page.selectOption("#rc-sort", "sequence");
      await sleep(300);
      c.seq_sorted = await until(async () => { const s = await seqs(page); return s.length > 5 && s.every((x, i) => i === 0 || s[i - 1] <= x); });
      await page.selectOption("#rc-sort", "confidence_desc");
      c.thr_default = await page.$eval("#rc-thr", e => e.value);
      c.api_count = (await api(page, `/api/books/${cfg.book}/review-items/bulk-preview?stage=S2&threshold=0.9`)).count;
      c.btn = await page.$eval("#rc-bulk", b => b.textContent);
      await page.fill("#rc-thr", "0.95");
      c.api_count_095 = (await api(page, `/api/books/${cfg.book}/review-items/bulk-preview?stage=S2&threshold=0.95`)).count;
      c.btn_095 = await until(async () => { const t = await page.$eval("#rc-bulk", b => b.textContent); return t === `${c.api_count_095}개 저장` ? t : null; });
      await page.reload();
      await until(() => page.evaluate(() => /개 저장/.test((document.querySelector("#rc-bulk") || {}).textContent || "")));
      c.thr_remembered = await page.$eval("#rc-thr", e => e.value);
      await page.fill("#rc-thr", "0.90");
      await until(async () => (await page.$eval("#rc-bulk", b => b.textContent)) === `${c.api_count}개 저장`);
      await page.click("#rc-bulk");
      c.preview = await until(() => page.evaluate(() => { const p = document.querySelector("#rc-bulk-preview"); if (!p) return null;
        const t = s => (p.querySelector(s) || {}).innerText || "";
        return {title: t(".rc-pv-title"), spk: t(".rc-pv-spk"), band: t(".rc-pv-band"), warn: t(".rc-pv-warn"), excl: t(".rc-pv-excl"), examples: p.querySelectorAll(".rc-pv-ex li").length}; }));
      c.wide_preview = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/bulk_preview_${width}.png`, fullPage: false});
      await page.click("#rc-bulk-cancel");
      c.cancel_closed = await until(() => page.evaluate(() => !document.querySelector("#rc-bulk-preview")));
      if (width === 1280) {
        c.before_total = await total(page);
        await page.click("#rc-bulk");
        await until(() => page.evaluate(() => !!document.querySelector("#rc-bulk-save")));
        await page.click("#rc-bulk-save");
        c.after_total = await until(async () => { const n = await total(page); return n !== null && n < c.before_total ? n : null; });
        c.recent = await txt(page);
        c.saved = !!c.recent;
        if (cfg.shots) await page.screenshot({path: `${cfg.shots}/bulk_saved_${width}.png`, fullPage: false});
        // the user saves one of the batch's segments again by hand → undo keeps it
        const seg = await page.evaluate(async b => { const r = await (await fetch(`/api/books/${b}/s3/annotations/bk_00001`, {method: "POST", headers: {"X-NTS-Client": "1", "Content-Type": "application/json"}, body: JSON.stringify({speaker_id: "narrator"})})).json(); return r.speaker_id; }, cfg.book);
        await sleep(600);
        await until(() => page.evaluate(() => !!document.querySelector(".rc-bulk-recent .rc-undo")));
        await page.click(".rc-bulk-recent .rc-undo");
        c.undo_total = await until(async () => { const n = await total(page); return n !== null && n > c.after_total ? n : null; });
        c.recent_after_undo = await page.$$eval(".rc-bulk-recent", e => e.length);
      }
      c.wide = await wide(page);
      out.checks[`w${width}`] = c;
      await ctx.close();
    }
  } catch (e) {
    out.errors.push("script: " + (e && e.stack || e));
  } finally {
    await browser.close();
    console.log(JSON.stringify(out));
  }
  async function txt(page) { return until(() => page.evaluate(() => { const e = document.querySelector(".rc-bulk-recent"); return e ? e.innerText : null; })); }
})();
