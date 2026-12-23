/* Browser check of the S8 '표시된 구간 모두 승인' button and the Korean S6 names (run by tests/test_s8_bulk_ui.py).
 * Phase 1 (S8 still running): button disabled with the reason, at 390 and 1280 px. Then the test sets the job back to
 * the review (signal file) → the open page enables it live. 390 px: confirm dialog dismissed → nothing changes.
 * 1280 px: confirm accepted → toast 'N개 승인', table empty. Also collects visible texts of the overview / S6 / jobs
 * screens for the 'VoiceDesign' check. env S8B_UI = {base, book, signal, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const fs = require("fs");
const cfg = JSON.parse(process.env.S8B_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const btn = page => page.evaluate(() => { const b = document.getElementById("s8-accept-all"); return b ? {text: b.innerText, disabled: b.disabled, row: b.parentElement.innerText} : null; });
const flaggedRows = page => page.evaluate(() => { const h = [...document.querySelectorAll("h3")].find(x => x.innerText === "자동 검사에서 표시된 구간"); const t = h && h.parentElement.querySelector("table"); return t ? t.querySelectorAll("tr").length : -1; });
(async () => {
  const out = {errors: [], checks: {}, texts: {}};
  const browser = await chromium.launch();
  const open = async width => {
    const ctx = await browser.newContext({viewport: {width, height: 900}});
    const page = await ctx.newPage();
    page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
    page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
    return [ctx, page];
  };
  try {
    {  // phase 1: S8 running → disabled; then live switch to the review → enabled
      const [ctx, page] = await open(390);
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S8`);
      out.checks.running = await until(() => btn(page));
      out.checks.wide_running = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s8_bulk_running_390.png`, fullPage: true});
      fs.writeFileSync(cfg.signal, "review");
      out.checks.enabled_live = await until(() => btn(page).then(b => b && !b.disabled ? b : null), 80);
      // dismiss → nothing accepted
      let msg = null;
      page.once("dialog", d => { msg = d.message(); d.dismiss(); });
      await page.click("#s8-accept-all");
      await sleep(800);
      out.checks.dismiss_msg = msg;
      out.checks.rows_after_dismiss = await flaggedRows(page);
      out.checks.btn_after_dismiss = await btn(page);
      out.checks.wide_390 = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s8_bulk_ready_390.png`, fullPage: true});
      await ctx.close();
    }
    {  // 1280: accept
      const [ctx, page] = await open(1280);
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S8`);
      out.checks.ready_1280 = await until(() => btn(page).then(b => b && !b.disabled ? b : null));
      out.checks.rows_before = await flaggedRows(page);
      out.checks.wide_1280 = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s8_bulk_ready_1280.png`, fullPage: true});
      let msg = null;
      page.once("dialog", d => { msg = d.message(); d.accept(); });
      await page.click("#s8-accept-all");
      out.checks.accept_msg = msg;
      out.checks.toast = await until(() => page.evaluate(() => [...document.querySelectorAll(".toast,#toast,[class*=toast]")].map(e => e.innerText).find(t => /개 승인/.test(t)) || null), 40);
      out.checks.rows_after = await until(() => flaggedRows(page).then(n => n === 0 ? "0" : null), 60) || String(await flaggedRows(page));
      out.checks.btn_after = await btn(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s8_bulk_done_1280.png`, fullPage: true});
      // visible texts for the 'VoiceDesign' check
      for (const [k, url] of [["overview", `#/book/${cfg.book}`], ["voices", `#/book/${cfg.book}/voices`], ["jobs", "#/jobs"], ["workers", "#/workers"], ["s8", `#/book/${cfg.book}/review/S8`]]) {
        await page.goto(`${cfg.base}/${url}`);
        await sleep(1500);
        out.texts[k] = await page.evaluate(() => document.body.innerText + "\n" + [...document.querySelectorAll("[title]")].map(e => e.title).join("\n"));
      }
      await ctx.close();
    }
  } catch (e) {
    out.errors.push("script: " + (e && e.stack || e));
  } finally {
    await browser.close();
    console.log(JSON.stringify(out));
  }
})();
