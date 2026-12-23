/* Browser check of TASK-089 (run by tests/test_registry_overrides_ui.py): the S2 re-run dialog's "인물·임시 엔티티
 * 목록 초기화" box says the old speaker saves (bulk included) are cleared too (restorable) with how many saves are
 * cleared / how many more entries are hidden (no separate checkbox); applying the reset, then
 * '숨긴 항목 N개 보기' on S3 → the batch line about the archived saves → [이 묶음 모두 복원]. env REGISTRY_UI = {base, book, shots}.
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
    for (const width of [390, 1280]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
      const c = {};
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S2`);
      await until(() => page.$("button:has-text('↻ S2 다시 진행')"));
      await page.click("button:has-text('↻ S2 다시 진행')");
      await until(() => page.$("#clear-overrides-box"));
      c.notice = await page.$eval("#clear-overrides-box", e => e.textContent);
      c.default = await page.$eval("#reset-registry", e => e.checked);
      c.checkboxes = await page.$$eval("#modal input[type=checkbox]", l => l.length);
      c.summary = await page.$eval("#clear-overrides-summary", e => e.textContent);
      c.user_summary = await page.$eval("#reset-user-summary", e => e.textContent);
      await page.click(".reset-preview summary");
      c.preview = await page.$eval(".reset-preview", e => e.textContent);
      c.wide_dialog = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s2_clear_overrides_${width}.png`, fullPage: true});
      if (width === 390) {
        await page.click("#modal button.secondary:has-text('취소')");
      } else {
        await page.check("#reset-registry");
        await page.click("#modal button.danger");
        c.toast = await until(() => page.evaluate(() => { const t = document.getElementById("toast"); return t && t.textContent.includes("예전 화자 저장") ? t.textContent : null; }));
        await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S3`);
        const link = await until(() => page.$("#show-hidden"));
        if (link) {
          await sleep(600);
          await page.click("#show-hidden");
          await until(() => page.$(".ov-line"));
          c.ov_line = await page.evaluate(() => document.querySelector(".ov-line")?.textContent || null);
          c.batch_button = await page.evaluate(() => document.querySelector(".batch-restore")?.textContent || null);
          if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s3_hidden_ov_${width}.png`, fullPage: true});
          await page.click(".batch-restore");
          c.restored = await until(() => page.evaluate(() => { const t = document.getElementById("toast"); return t && t.textContent.includes("화자 저장") ? t.textContent : null; }));
        }
      }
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
