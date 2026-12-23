/* Browser check of the S8 progress display (run by tests/test_tts_progress_ui.py): S8 screen panel (phase, done/total,
 * sentence head + speaker, elapsed, RTF, ETA), job bar on the overview, 작업 현황 row, ticking elapsed time, live
 * switch to '응답 없음' when the worker's alive signal gets old, per-segment audio players. env TTS_UI = {base, book,
 * signal, shots}. Prints one JSON line: {errors, checks}. */
const {chromium} = require("playwright");
const fs = require("fs");
const cfg = JSON.parse(process.env.TTS_UI);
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
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S8`);
      c.s8_panel = await until(() => page.evaluate(() => document.querySelector(".ttsbox .ttsline")?.innerText || null));
      const elapsed = () => page.evaluate(() => (document.querySelector(".ttsbox .tl.now")?.innerText.match(/경과 (.+)$/) || [])[1] || null);
      c.elapsed1 = await elapsed();
      await sleep(2200);
      c.elapsed2 = await elapsed();
      c.audio_players = await page.$$eval("audio", a => a.length);
      c.wide_s8 = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s8_progress_${width}.png`, fullPage: true});
      await page.goto(`${cfg.base}/#/book/${cfg.book}`);
      c.bar = await until(() => page.evaluate(() => document.querySelector(".jobctl .ttsline")?.innerText || null));
      c.overview_row = await until(() => page.evaluate(() => !!document.querySelector("table .ttsline")), 12);
      c.overview_s8 = await page.evaluate(() => [...document.querySelectorAll("table tr")].map(r => r.innerText).find(t => t.startsWith("S8")) || null);
      c.wide_overview = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/overview_progress_${width}.png`, fullPage: true});
      await page.goto(`${cfg.base}/#/jobs`);
      c.jobs_row = await until(() => page.evaluate(() => document.querySelector("table .ttsline")?.innerText || null));
      c.wide_jobs = await wide(page);
      out.checks[`w${width}`] = c;
      await ctx.close();
    }
    {  // the worker goes silent: the open S8 screen switches to '응답 없음' without a reload
      const ctx = await browser.newContext({viewport: {width: 1280, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S8`);
      await until(() => page.$(".ttsbox .ttsline"));
      fs.writeFileSync(cfg.signal, "stale");
      out.checks.stale = await until(() => page.evaluate(() => { const t = document.querySelector(".ttsbox .ttsline")?.innerText || ""; return t.includes("응답 없음") ? t : null; }), 80);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s8_stale_1280.png`, fullPage: true});
      await ctx.close();
    }
  } catch (e) {
    out.errors.push("script: " + (e && e.stack || e));
  } finally {
    await browser.close();
    console.log(JSON.stringify(out));
  }
})();
