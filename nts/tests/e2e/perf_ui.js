/* Browser check of the S3 acting panel (TASK-077, run by tests/test_performance_ui.py): the panel renders the analysed
 * lines with their spans, filter 'multi', the editor merges the two spans ('|' removed) and saves (toast), at 1280 and
 * 390 px, without JS errors or horizontal scroll. env PF_UI = {base, book, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.PF_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const panel = page => page.evaluate(() => { const c = document.getElementById("perf-card"); if (!c || !c.querySelector("h3")) return null;
  return {text: c.innerText, rows: c.querySelectorAll(".perf-row").length, spans: [...c.querySelectorAll(".perf-row")].map(r => r.querySelectorAll(".perf-span").length)}; });
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const w of [1280, 390]) {
      const ctx = await browser.newContext({viewport: {width: w, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console: ${m.text()}`); });
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S3`);
      out.checks[`panel_${w}`] = await until(() => panel(page).then(p => p && p.rows ? p : null));
      out.checks[`wide_${w}`] = await wide(page);
      if (w === 390) {
        await page.selectOption("#perf-card select", "multi");
        out.checks.multi = await until(() => panel(page).then(p => p && p.rows === 1 ? p : null));
        await page.click("#perf-card .perf-row button.small");
        await page.fill("#perf-card .perf-cut", (await page.inputValue("#perf-card .perf-cut")).replace("|", ""));
        await page.click("#perf-card .perf-edit button");
        out.checks.toast = await until(() => page.evaluate(() => { const t = document.getElementById("toast"); return t && !t.classList.contains("hidden") ? t.innerText : null; }), 40);
        await until(() => panel(page).then(p => p && p.rows === 0 ? p : null));   // merged: no longer 'multi'
        await page.selectOption("#perf-card select", "locked");
        out.checks.after = await until(() => panel(page).then(p => p && p.text.includes("연기 수정됨") ? p : null));
        out.checks.wide_after = await wide(page);
        if (cfg.shots) await page.screenshot({path: `${cfg.shots}/perf_390.png`, fullPage: true});
      } else if (cfg.shots) await page.screenshot({path: `${cfg.shots}/perf_1280.png`, fullPage: true});
      await ctx.close();
    }
  } catch (e) { out.errors.push(`script: ${e.stack || e}`); }
  await browser.close();
  console.log(JSON.stringify(out));
})();
