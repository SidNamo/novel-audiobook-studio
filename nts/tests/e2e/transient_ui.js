/* Browser check of TASK-084 (run by tests/test_transient_ui.py) at 1280 / 390 px: the job list shows the transient
 * error retry line ("일시 오류(NVIDIA 응답 시간 초과) – 다시 시도(연속 7번째, 23분째)") of a waiting S2 job and, for a job that
 * failed on a transient error, the hint that [▶ 진행] continues; the failed book's page shows the same hint. No JS
 * errors, no horizontal scroll. env TRANSIENT_UI = {base, failed_book, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.TRANSIENT_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const text = (page, sel, must) => until(() => page.evaluate(([s, m]) => { const e = document.querySelector(s);
  return e && (!m || e.innerText.includes(m)) ? e.innerText : null; }, [sel, must || ""]));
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
      await page.goto(`${cfg.base}/#/jobs`);
      c.jobs = await text(page, "#app", "일시 오류(NVIDIA");
      c.jobs_hint = await text(page, "#app", "[▶ 진행]을 누르면 이어서 합니다");
      c.wide_jobs = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/transient_jobs_${width}.png`, fullPage: true});
      await page.goto(`${cfg.base}/#/book/${cfg.failed_book}`);
      c.book_hint = await text(page, "#app", "[▶ 진행]을 누르면 이어서 합니다");
      c.wide_book = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/transient_book_${width}.png`, fullPage: true});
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
