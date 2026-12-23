/* Browser check of the worker cards' 하드웨어·성능 block (run by tests/test_worker_hw_ui.py) at 1280 / 390 px: card
 * texts, no JS errors, no horizontal scroll, no label cut off. env WORKER_HW_UI = {base, shots}. Prints one JSON
 * line {errors, checks}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.WORKER_HW_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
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
      await page.goto(`${cfg.base}/#/workers`);
      c.office = await until(() => page.evaluate(() => document.querySelector('.wcard[data-worker="remote:office"]')?.innerText || null));
      c.gpu = await page.evaluate(() => document.querySelector('.wcard[data-worker="remote:gpu1"]')?.innerText || null);
      c.local = await page.evaluate(() => [...document.querySelectorAll(".wcard")].find(e => !e.dataset.worker.startsWith("remote:"))?.innerText || null);
      c.page = await page.evaluate(() => document.querySelector("#app").innerText);
      c.wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      c.label_overflow = await page.evaluate(() => [...document.querySelectorAll(".whw .kv .k")].filter(e => e.scrollWidth > e.clientWidth + 1).map(e => e.innerText));
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/worker_hw_${width}.png`, fullPage: true});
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
