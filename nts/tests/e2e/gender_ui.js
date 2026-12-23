/* Browser check of the gender UI (run by tests/test_gender_ui.py): S3 성별·연령 column + [성별·연령 다시 추정],
 * S6 '성별 확인 필요 N명' summary, filter, per-card gender select. env GENDER_UI = {base, book, blocked, shots}.
 * Prints one JSON line: {errors, checks}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.GENDER_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 40) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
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
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S3`);
      await until(() => page.$("#est-gender"));
      c.s3_header = await page.$$eval("table thead th", t => t.map(x => x.textContent));
      c.s3_selects = await page.$$eval("td .gcell select.gsel", s => s.length);
      c.s3_tip = await page.$$eval("td .gcell", g => g.map(x => x.title).filter(Boolean).length);
      c.s3_need = await page.evaluate(() => document.body.textContent.match(/성별 확인 필요 \d+명/)?.[0] || null);
      if (width === 1280) {
        await page.click("#est-gender");
        c.toast = await until(() => page.evaluate(() => [...document.querySelectorAll(".toast, #toasts *")].map(x => x.textContent).find(t => t.includes("성별 추정")) || null));
      }
      c.wide_s3 = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s3_gender_${width}.png`, fullPage: true});
      await page.goto(`${cfg.base}/#/book/${cfg.book}/voices`);
      await until(() => page.$(".gsum"));
      c.s6_summary = await page.$eval(".gsum", e => e.textContent);
      c.s6_cards = await page.$$eval(".card .gcell", g => g.length);
      c.s6_blocked_text = await page.evaluate(() => document.body.textContent.includes("성별을 고르기 전에는 샘플을 만들지 않습니다"));
      c.f0_text = await page.evaluate(() => document.body.textContent.includes("기본 주파수"));
      await page.check("#gfilter");
      await sleep(800);
      c.s6_filtered = await page.$$eval(".card .gcell", g => g.length);
      c.wide_voices = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s6_gender_${width}.png`, fullPage: true});
      if (width === 1280) {
        const sel = await page.$(`.card.gneed .gcell select.gsel`);
        if (sel) { await sel.selectOption("male"); c.picked = true; }
        c.after_pick = await until(() => page.evaluate(() => { const t = document.querySelector(".gsum")?.textContent || ""; return t.includes("성별 확인 완료") || !t.includes("샘플 보류") ? t : null; }), 60);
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
