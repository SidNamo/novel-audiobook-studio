/* Browser check of TASK-088 step 3 (run by tests/test_ocr_lang_ui.py): the S0 OCR language panel – detected language
 * with its bundle, sample excerpts, skipped pages, language select; [이 언어로 읽기 시작] (390: as detected, 1280: changed
 * to English) → 'OCR 언어: …'. No horizontal scroll at 390 px. env OCR_UI = {base, books, shots}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.OCR_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 80) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const text = (page, sel) => page.evaluate(s => { const e = document.querySelector(s); return e ? e.innerText : null; }, sel);
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const [k, width] of [[0, 390], [1, 1280]]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console: ${m.text()}`); });
      const c = {};
      await page.goto(`${cfg.base}/#/book/${cfg.books[k]}/review/S0`);
      c.detected = await until(() => text(page, "#ocr-lang-detected"));
      c.samples = await page.$$eval("#ocr-lang .ocr-sample", e => e.length);
      c.skipped = await text(page, "#ocr-lang");
      c.select = await page.$eval("#ocr-lang-sel", s => s.value);
      await page.evaluate(() => document.querySelector("#ocr-lang").scrollIntoView());
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/ocr_lang_${width}.png`, fullPage: false});
      c.wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (width === 1280) await page.selectOption("#ocr-lang-sel", "en");
      await page.click("#ocr-lang-go");
      c.confirmed = await until(() => text(page, "#ocr-lang-ok"));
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
