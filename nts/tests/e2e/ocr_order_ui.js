/* Browser check of TASK-088 step 2 (run by tests/test_ocr_order_ui.py): the S0 '읽을 순서' card of an image-ZIP book –
 * natural order with numbers, thumbnails, '이름 역순', ↑ makes the order manual, [빼기] and a folder checkbox lower the
 * included count, [순서 확정·읽기 시작] (1280 px); no horizontal scroll at 390 px. env OCR_UI = {base, books, shots}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.OCR_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 80) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const names = page => page.$$eval("#ocr-grid .ocr-name", e => e.map(x => x.innerText.replace(/\s+/g, " ").trim()));
const counts = page => page.$eval("#ocr-counts", e => e.innerText);
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const [k, width] of [[0, 390], [1, 1280]]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console: ${m.text()}`); });
      page.on("dialog", d => d.accept());
      const c = {};
      await page.goto(`${cfg.base}/#/book/${cfg.books[k]}/review/S0`);
      await until(() => page.evaluate(() => document.querySelectorAll("#ocr-grid .ocr-page").length >= 6));
      c.names = (await names(page)).slice(0, 4);
      c.thumbs_loaded = await until(() => page.evaluate(() => { const n = [...document.querySelectorAll("#ocr-grid img")].filter(i => i.complete && i.naturalWidth > 0).length; return n >= 4 ? n : null; }));
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/ocr_order_${width}.png`, fullPage: false});
      await page.selectOption("#ocr-sort", "reverse");
      c.reverse_first = await until(async () => { const n = await names(page); return n[0] === "1. 권1/10.png" ? n[0] : null; });
      await page.selectOption("#ocr-sort", "natural");
      await until(async () => (await names(page))[0] === "1. 권1/1.png");
      await (await page.$$("#ocr-grid .ocr-page"))[1].$eval('button[aria-label="앞으로"]', b => b.click());
      c.moved = await until(async () => { const n = await names(page); return n[0] === "1. 권1/2.png" ? n[0] : null; });
      c.sort_after_move = await page.$eval("#ocr-sort", s => s.value);
      await (await page.$$("#ocr-grid .ocr-page"))[0].$eval(".ocr-ex", b => b.click());
      c.excluded = await until(() => page.evaluate(() => document.querySelector("#ocr-grid .ocr-page").classList.contains("off")));
      c.counts_after_exclude = await counts(page);
      await page.click('.ocr-folder[data-folder="권2"] input');
      c.folder_off = await until(async () => /포함 2쪽/.test(await counts(page)));
      c.counts_after_folder = await counts(page);
      c.wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (width === 1280) {
        await page.click("#ocr-confirm");
        c.confirmed = await until(() => page.evaluate(() => { const e = document.querySelector(".ocr-foot"); return e && /순서 확정/.test(e.innerText) && !document.querySelector("#ocr-confirm") ? e.innerText : null; }));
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
