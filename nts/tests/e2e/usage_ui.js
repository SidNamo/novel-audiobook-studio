/* Browser check of the worker page (TASK-077 stage 5, run by tests/test_usage_dashboard.py): the usage panel (period /
 * group selects, text-AI table, free-limit notes) and the text-AI worker card, at 1280 and 390 px, without JS errors
 * or horizontal page scroll. env US_UI = {base, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.US_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const w of [1280, 390]) {
      const ctx = await browser.newContext({viewport: {width: w, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console: ${m.text()}`); });
      await page.goto(`${cfg.base}/#/workers`);
      const usage = await until(() => page.evaluate(() => { const u = document.getElementById("usage-panel"); return u && u.querySelector("table") ? u.innerText : null; }));
      await page.selectOption("#usage-panel select:nth-of-type(2)", "worker");
      const usageWorker = await until(() => page.evaluate(() => { const u = document.getElementById("usage-panel"); return u && /llm:groq:a/.test(u.innerText) ? u.innerText : null; }));
      const cards = await until(() => page.evaluate(() => { const c = [...document.querySelectorAll(".wcard")].map(x => x.innerText).join("\n"); return /텍스트 AI 워커/.test(c) ? c : null; }));
      const wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      out.checks[`w${w}`] = {usage: usage || "", usage_worker: usageWorker || "", cards: cards || "", wide};
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/usage_${w}.png`, fullPage: true});
      await ctx.close();
    }
  } catch (e) { out.errors.push(`script: ${e.stack || e}`); }
  await browser.close();
  console.log(JSON.stringify(out));
})();
