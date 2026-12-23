/* Browser check of the '제목·글 정보 읽기' card (TASK-074, run by tests/test_reading_ui.py).
 * phase "edit" (390 px, then 1280 px): defaults checked, detection evidence shown, choosing options previews the
 * impact ('새로 합성 N구간'), [저장] → toast 'S8/S9만 다시 진행'. phase "s8" (1280 / 390 px, after the test ran S8/S9):
 * S8 rows marked '읽기 옵션으로 제외', compact card, S3 hint. env RD_UI = {base, book, phase, shots}. One JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.RD_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const card = page => page.evaluate(() => { const c = document.getElementById("reading-card"); if (!c || !c.querySelector("h3")) return null;
  const checked = {}; for (const r of c.querySelectorAll("input[type=radio]:checked")) checked[r.name] = r.value;
  const s = document.getElementById("reading-save");
  return {text: c.innerText, checked, save: s ? !s.disabled : null, impact: (c.querySelector(".rdimpact") || {}).innerText || ""}; });
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  const open = async width => {
    const ctx = await browser.newContext({viewport: {width, height: 900}});
    const page = await ctx.newPage();
    page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
    page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
    return [ctx, page];
  };
  try {
    if (cfg.phase === "edit") {
      for (const w of [1280, 390]) {
        const [ctx, page] = await open(w);
        await page.goto(`${cfg.base}/#/book/${cfg.book}/overview`);
        out.checks[`initial_${w}`] = await until(() => card(page).then(c => c && c.impact ? c : null));
        out.checks[`wide_${w}`] = await wide(page);
        if (w === 390) {
          await page.check("input[name=rd-chapter_title][value=none]");
          await page.check("input[name=rd-metadata][value=all]");
          out.checks.preview = await until(() => card(page).then(c => c && /새로 합성 3구간/.test(c.impact) ? c : null));
          out.checks.wide_preview = await wide(page);
          if (cfg.shots) await page.screenshot({path: `${cfg.shots}/reading_390.png`, fullPage: true});
          await page.click("#reading-save");
          out.checks.toast = await until(() => page.evaluate(() => { const t = document.getElementById("toast"); return t && !t.classList.contains("hidden") ? t.innerText : null; }), 40);
          out.checks.after_save = await until(() => card(page).then(c => c && c.save === false ? c : null));
        } else if (cfg.shots) await page.screenshot({path: `${cfg.shots}/reading_1280.png`, fullPage: true});
        await ctx.close();
      }
    } else {
      for (const w of [1280, 390]) {
        const [ctx, page] = await open(w);
        await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S8`);
        out.checks[`s8_${w}`] = await until(() => page.evaluate(() => { const n = [...document.querySelectorAll(".badge")].filter(b => b.innerText === "읽기 옵션으로 제외").length; const c = document.getElementById("reading-card"); return n ? {excluded: n, card: c ? c.innerText : null} : null; }));
        out.checks[`s8_wide_${w}`] = await wide(page);
        if (cfg.shots) await page.screenshot({path: `${cfg.shots}/reading_s8_${w}.png`, fullPage: true});
        await ctx.close();
      }
      const [ctx, page] = await open(390);
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S3`);
      out.checks.s3 = await until(() => page.evaluate(() => /개요의 '제목·글 정보 읽기'/.test(document.body.innerText) ? document.body.innerText.slice(0, 50) : null));
      out.checks.s3_wide = await wide(page);
      await ctx.close();
    }
  } catch (e) {
    out.errors.push("script: " + (e && e.stack || e));
  } finally {
    await browser.close();
    console.log(JSON.stringify(out));
  }
})();
