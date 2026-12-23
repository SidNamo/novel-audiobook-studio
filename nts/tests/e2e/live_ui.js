/* Browser check for live updates (run by tests/test_live_ui.py; needs Node + Playwright).
 * env LIVE_UI = {"base": "...", "book": "...", "routes": [...], "shots": "<dir or empty>"}
 * Prints one JSON line with the results. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.LIVE_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  const watch = page => {
    page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
    page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
  };
  try {
    // ---- 1. S2 rows appear without reload while the (slowed) fake-Groq S2 job runs
    const ctx = await browser.newContext({viewport: {width: 1280, height: 900}});
    const page = await ctx.newPage();
    watch(page);
    await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S2`);
    await page.waitForSelector("#s2rows tbody");
    await page.evaluate(() => { window.__noReload = 1; });
    // 50 rows a page (TASK-082/085): the common pager's total grows while S2 runs (and the first page fills)
    const rowsNow = () => page.evaluate(() => { const p = document.querySelector("#s2-pager .pg-info");
      const m = p && p.textContent.replace(/,/g, "").match(/전체 (\d+)개/); return m ? +m[1] : 0; });
    const first = await rowsNow();
    let later = first;
    for (let i = 0; i < 60 && later <= first; i++) { await sleep(500); later = await rowsNow(); }
    out.checks.s2_rows = {first, later, live_mode: await page.$eval("#livedot", e => e.className),
      same_page: await page.evaluate(() => window.__noReload === 1),
      fresh_rows: await page.$$eval("#s2rows tbody tr.fresh", t => t.length)};
    if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s2_live_1280.png`, fullPage: false});

    // ---- 2. typed (unsaved) text in the S3 character table survives registry updates from the worker
    await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S3`);
    let inp = null;
    for (let i = 0; i < 40 && !inp; i++) { await sleep(500); inp = await page.$("table tbody tr[data-k] td:nth-child(2) input"); }
    if (inp) {
      const key = await inp.evaluate(e => e.closest("tr").dataset.k);
      await inp.click();
      await inp.fill("편집중인이름");
      require("fs").writeFileSync(cfg.signal, "typed");  // → the test's "worker" now updates every character row
      const other = () => page.evaluate(k => [...document.querySelectorAll("tr[data-k]")].filter(x => x.dataset.k !== k && x.querySelector("td:nth-child(4) input"))
        .map(x => x.querySelector("td:nth-child(4) input").value), key);
      let vals = await other();
      for (let i = 0; i < 40 && !vals.includes("업데이트된 설명"); i++) { await sleep(300); vals = await other(); }
      const st = () => page.evaluate(k => { const tr = [...document.querySelectorAll("tr[data-k]")].find(x => x.dataset.k === k);
        const i = tr && tr.querySelector("td:nth-child(2) input"); const ds = tr && tr.querySelector("td:nth-child(4) input");
        return {value: i && i.value, focused: document.activeElement === i, desc: ds && ds.value}; }, key);
      const during = await st();
      await page.click("h1");  // leave the field without saving
      await sleep(1500);
      out.checks.edit_kept = {key, other_rows_updated: vals.includes("업데이트된 설명"), during, after_blur: await st()};
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s3_editing_1280.png`});
    } else out.checks.edit_kept = {error: "no character row appeared"};
    await ctx.close();

    // ---- 3. every screen at 1280 and 390 px: no JS errors, no horizontal page scroll at 390
    for (const [w, hgt] of [[1280, 900], [390, 844]]) {
      const c = await browser.newContext({viewport: {width: w, height: hgt}});
      const p = await c.newPage();
      watch(p);
      const wide = [];
      for (const r of cfg.routes) {
        await p.goto(`${cfg.base}/${r}`);
        await sleep(700);
        const sw = await p.evaluate(() => document.documentElement.scrollWidth - innerWidth);
        if (w === 390 && sw > 2) wide.push([r, sw]);
      }
      if (cfg.shots) { await p.goto(`${cfg.base}/#/book/${cfg.book}/review/S2`); await sleep(1200); await p.screenshot({path: `${cfg.shots}/s2_${w}.png`}); }
      out.checks["routes_" + w] = {count: cfg.routes.length, wide};
      await c.close();
    }
  } catch (e) { out.errors.push("script: " + (e && e.stack || e)); }
  await browser.close();
  console.log(JSON.stringify(out));
})();
