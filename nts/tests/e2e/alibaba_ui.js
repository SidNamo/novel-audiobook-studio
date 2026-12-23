/* Browser check of the Alibaba cloud TTS screens (run by tests/test_alibaba_ui.py, TASK-072): the 'Alibaba Cloud
 * (클라우드)' card on #/workers (usage, limits, pause reason, last error code), the settings card, no JS errors, no
 * horizontal scroll at 1280 / 390 px. env ALIBABA_UI = {base, shots}. Prints one JSON line {errors, checks}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.ALIBABA_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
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
      c.card = await until(() => page.evaluate(() => document.querySelector('.wcard[data-worker="remote:alibaba-cloud"]')?.innerText || null));
      c.header = await page.evaluate(() => document.querySelector("#app .card")?.innerText || null);
      c.workers_wide = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/alibaba_workers_${width}.png`, fullPage: true});
      await page.goto(`${cfg.base}/#/`);
      c.dashboard = await until(() => page.evaluate(() => { const t = document.querySelector("#app").innerText; return t.includes("Alibaba Cloud") ? t : null; }));
      await page.goto(`${cfg.base}/#/settings`);
      c.settings = await until(() => page.evaluate(() => document.querySelector("#alibaba-card")?.innerText || null));
      c.settings_wide = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/alibaba_settings_${width}.png`, fullPage: true});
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
