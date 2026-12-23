/* Browser check of TASK-078 (run by tests/test_registry_ui.py): S2 [↻ S2 다시 진행] dialog with the
 * "인물·임시 엔티티 목록 초기화" checkbox + preview (hide / keep with reasons), applying it, then
 * '숨긴 항목 N개 보기' on S3 and S2 → dialog → [복원]. env REGISTRY_UI = {base, book, shots}.
 * Prints one JSON line: {errors, checks}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.REGISTRY_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 40) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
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
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S2`);
      await until(() => page.$("button:has-text('↻ S2 다시 진행')"));
      await page.click("button:has-text('↻ S2 다시 진행')");
      await until(() => page.$("#reset-registry"));
      c.checkbox_default = await page.$eval("#reset-registry", e => e.checked);
      await page.click(".reset-preview summary");
      c.preview = await page.$eval(".reset-preview", e => e.textContent);
      c.preview_items = await page.$$eval(".reset-preview li", l => l.length);
      c.wide_dialog = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s2_reset_${width}.png`, fullPage: true});
      if (width === 1280) {
        await page.check("#reset-registry");
        await page.click("#modal button.danger");
        c.toast = await until(() => page.evaluate(() => { const t = document.getElementById("toast"); return t && t.textContent.includes("인물 목록 초기화") ? t.textContent : null; }));
      } else {
        await page.click("#modal button.secondary:has-text('취소')");
      }
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S3`);
      const link = await until(() => page.$("#show-hidden"));
      c.s3_link = link ? await link.textContent() : null;
      c.s3_table_rows = await page.$$eval(".chartable tr", r => r.length);
      if (link) {
        await sleep(600);
        await page.click("#show-hidden");
        await until(() => page.$(".hidden-table"));
        c.hidden_rows = await page.$$eval(".hidden-table tr", r => r.length);
        c.wide_hidden = await wide(page);
        if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s3_hidden_${width}.png`, fullPage: true});
        if (width === 1280) {
          await page.click(".hidden-table button:has-text('복원')");
          c.restored = await until(() => page.evaluate(() => { const t = document.getElementById("toast"); return t && /\d+개 복원/.test(t.textContent) ? t.textContent : null; }));
        } else {
          await page.click("#modal button:has-text('닫기')");
        }
      }
      c.wide_s3 = await wide(page);
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S2`);
      c.s2_link = await until(() => page.evaluate(() => document.querySelector("#show-hidden")?.textContent || null));
      c.wide_s2 = await wide(page);
      out.checks[`w${width}`] = c;
      await ctx.close();
    }
  } catch (e) {
    out.errors.push("script: " + (e && e.stack || e));
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(out));
})();
