/* Browser check of the description-evidence / automatic-speaker UI (run by tests/test_traits_ui.py).
 * env TRAITS_UI = {"base": "...", "book": "...", "routes": [...], "shots": "<dir or empty>"}
 * Prints one JSON line: {errors: [...], checks: {...}}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.TRAITS_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 40) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  const watch = page => {
    page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
    page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
  };
  try {
    for (const width of [1280, 390]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      watch(page);
      const c = {};
      // ---- S3: automatic assignments listed, evidence per character, add an item
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S3`);
      const autoLink = await until(async () => { for (const a of await page.$$("a.badge")) { if ((await a.textContent()).includes("자동 배정")) return a; } return null; });
      c.auto_badge = autoLink ? await autoLink.textContent() : null;
      if (autoLink) {
        await autoLink.click();
        c.auto_rows = await until(async () => (await page.$$eval("table tbody tr", rs => rs.filter(r => r.textContent.includes("자동 배정")).length)) || 0) || 0;
        c.auto_reason = await page.evaluate(() => [...document.querySelectorAll("table tbody tr")].map(r => r.textContent).find(t => t.includes("장면 임시 화자")) ? true : false);
      }
      const det = await until(() => page.$("td.traits details"));
      if (det) {
        c.trait_summaries = await page.$$eval("td.traits details summary", s => s.map(x => x.textContent));
        await page.$$eval("td.traits details", ds => ds.forEach(d => { d.open = true; }));
        c.trait_rows = await page.$$eval("td.traits .trait", t => t.length);
        c.has_voice_label = await page.evaluate(() => document.body.textContent.includes("목소리·말투"));
        if (width === 1280) {
          const before = c.trait_rows;
          const box = await page.$("td.traits details[open] .trait:last-child input");
          await box.fill("UI에서 추가한 낮은 목소리");
          await page.click("td.traits details[open] .trait:last-child button");
          c.added = !!(await until(() => page.evaluate(() => [...document.querySelectorAll("td.traits input")].some(i => i.value === "UI에서 추가한 낮은 목소리"))));
          await page.$$eval("td.traits details", ds => ds.forEach(d => { d.open = true; }));
          c.trait_rows_after = await page.$$eval("td.traits .trait", t => t.length);
          c.trait_rows_before = before;
        }
      }
      c.wide_s3 = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s3_traits_${width}.png`, fullPage: true});
      // ---- S6: evidence vs estimates shown per voice row, prompt can be reset
      await page.goto(`${cfg.base}/#/book/${cfg.book}/voices`);
      const basis = await until(() => page.$(".basis"));
      c.basis_rows = basis ? await page.$$eval(".basis", b => b.length) : 0;
      c.chips = await page.$$eval(".basis .chip", x => x.map(e => e.textContent));
      c.has_estimate = await page.evaluate(() => [...document.querySelectorAll(".basis")].some(b => b.textContent.includes("추정 ") && b.textContent.includes("모델 추정")));
      c.auto_speaker_badge = await page.evaluate(() => document.body.textContent.includes("자동 생성 화자(장면)"));
      const sum = await page.$("details summary");
      if (sum) {
        await sum.click();
        const ta = await page.$("details[open] textarea");
        await ta.fill("x");
        const reset = await page.$("details[open] button[title]");
        await reset.click();
        c.prompt_reset = (await ta.inputValue()).length > 40;
      }
      c.wide_voices = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/voices_basis_${width}.png`, fullPage: true});
      // ---- every screen still loads (JS errors are collected)
      c.wide_routes = [];
      for (const r of cfg.routes) {
        await page.goto(`${cfg.base}/${r}`);
        await sleep(400);
        if (width === 390 && await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1)) c.wide_routes.push(r);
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
