/* Browser check of TASK-083 (run by tests/test_failed_chunks_ui.py): a book whose S2 stopped on failed analysis chunks
 * (only in chunk_plans, no `chunks_failed` stats) shows the red box with [실패한 청크 다시 시도] / [미상으로 두고 S3에서 지정]
 * on the S2 screen, the job line on 작업 현황 and on the book page says what to do and has the same buttons; an S4 book
 * shows its box with [S5에서 직접 번역]. 390 px: display only; 1280 px: [실패한 청크 다시 시도] clears the box.
 * env FAILED_UI = {base, s2book, s4book, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.FAILED_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const txt = (page, sel) => until(() => page.evaluate(s => { const e = document.querySelector(s); return e ? e.innerText : null; }, sel));
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const width of [390, 1280]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
      const c = {};
      await page.goto(`${cfg.base}/#/book/${cfg.s2book}/review/S2`);
      c.s2box = await txt(page, "#s2-failed");
      c.s2buttons = await page.$$eval("#s2-failed button", b => b.map(x => x.textContent));
      c.s2details = await page.$eval("#s2-failed details summary", e => e.textContent).catch(() => null);
      c.s2wide = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/failed_s2_${width}.png`, fullPage: false});
      await page.goto(`${cfg.base}/#/jobs`);
      c.jobs = await until(() => page.evaluate(() => { const e = [...document.querySelectorAll(".jobstatus")].find(x => x.innerText.includes("원문 분석 검토"));
        return e ? {text: e.innerText, retry: !!e.querySelector(".quick-retry"), other: !!e.querySelector(".quick-other"), link: !!e.querySelector("a.btn")} : null; }));
      c.jobs_wide = await wide(page);
      await page.goto(`${cfg.base}/#/book/${cfg.s4book}/review/S4`);
      c.s4box = await txt(page, "#s4-failed");
      c.s4buttons = await page.$$eval("#s4-failed button", b => b.map(x => x.textContent));
      c.s4wide = await wide(page);
      if (width === 1280) {
        await page.goto(`${cfg.base}/#/book/${cfg.s2book}`);
        c.book_hint = await until(() => page.evaluate(() => { const e = document.querySelector(".jobstatus .jhint"); return e ? e.innerText : null; }));
        await page.goto(`${cfg.base}/#/book/${cfg.s2book}/review/S2`);
        await page.waitForSelector("#s2-retry-failed");
        await page.click("#s2-retry-failed");
        c.toast = await txt(page, "#toast");
        c.box_gone = await until(() => page.evaluate(() => !document.querySelector("#s2-failed")));
      }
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
