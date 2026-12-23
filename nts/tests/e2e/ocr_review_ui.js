/* Browser check of TASK-088 step 4 (run by tests/test_ocr_review_ui.py): S0 '확인 필요' card row of a low-confidence
 * OCR page → [쪽 검토] → picture with the low lines outlined, recognised lines, text box; ◀/▶ between pages; 1280 px:
 * [이 쪽만 언어 다시 판별] and [글자 저장] (the card empties). No horizontal scroll at 390 px. env OCR_UI = {base, books, shots}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.OCR_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 80) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const text = (page, sel) => page.evaluate(s => { const e = document.querySelector(s); return e ? e.innerText : null; }, sel);
const head = page => text(page, "#ocr-review:not([hidden]) .ocr-rev-head");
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
      c.card_kind = await until(() => text(page, '#review-card .rc-kind[data-kind="ocr_low_conf"]'));
      await page.click("#review-card .rc-ocr-open");
      c.opened = await until(() => head(page));
      c.img_loaded = await until(() => page.evaluate(() => { const i = document.querySelector("#ocr-review .ocr-rev-img img"); return i && i.complete && i.naturalWidth > 0; }));
      c.low_boxes = await page.$$eval("#ocr-review .ocr-box.low", e => e.length);
      c.low_lines = await page.$$eval("#ocr-review .ocr-line.low", e => e.length);
      c.text_value = await page.$eval("#ocr-edit", t => t.value);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/ocr_review_${width}.png`, fullPage: false});
      c.wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      await page.click("#ocr-review >> text=다음 쪽 ▶");
      c.nav_next = await until(async () => { const t = await head(page); return t && t.includes("3. 3.png") ? t : null; });
      await page.click("#ocr-review >> text=◀ 이전 쪽");
      await until(async () => { const t = await head(page); return t && t.includes("2. 2.png"); });
      if (width === 1280) {
        await page.click("#ocr-redetect");
        c.redetected = await until(async () => { const t = await head(page); return t && /OCR eng/.test(t) ? t : null; });
        await page.fill("#ocr-edit", "Corrected English page.\nHe opened the door and went out.");
        await page.click("#ocr-save");
        c.saved_badge = await until(async () => { const t = await head(page); return t && t.includes("직접 고친 글자"); });
        c.card_after = await until(() => page.evaluate(() => { const b = document.querySelector('#review-card .rc-kind[data-kind="ocr_low_conf"]'); return b ? null : 0; }).then(v => v === 0 ? "zero" : null));
        c.card_after = c.card_after === "zero" ? 0 : 1;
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
