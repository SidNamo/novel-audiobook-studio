/* Browser check of the TASK-092 route picker (run by tests/test_route_picker_ui.py) at 1280 / 390 px: '단계별 경로'
 * [+ 항목] → connection → only that connection's registered models (those already in the route greyed out), a
 * connection without models links to '모델 관리', the new entry shows at once with '저장하지 않은 변경', [경로 저장]
 * → the warnings, the connection card's '사용:' line and the worker screen show the new route without a page reload.
 * No JS errors, no horizontal scroll. env ROUTE_UI = {base, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.ROUTE_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const txt = (page, sel) => page.evaluate(s => document.querySelector(s)?.innerText || "", sel);
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const width of [1280, 390]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
      page.on("dialog", d => d.accept());
      page.on("response", r => { if (r.status() >= 400) out.errors.push(`http ${r.status()} ${r.request().method()} ${r.url()}`); });
      const c = {};
      const p = width === 1280 ? "translation" : "alignment";
      const blk = `#route-card [data-purpose="${p}"]`;
      let loads = 0;
      page.on("load", () => { loads++; });
      await page.goto(`${cfg.base}/#/settings`);
      await page.waitForSelector(`${blk}`);
      c.warn_before = await txt(page, "#settings-warnings");
      c.nv_before = await txt(page, '[data-conn="nvidia"]');
      const loadsAtStart = loads;
      await page.click(`${blk} [data-route-add="${p}"]`);
      // a connection without models → link to 모델 관리 (keeps the unsaved route)
      await page.selectOption(`${blk} [data-route-conn="${p}"]`, "nvidia-2");
      c.nomodel = await until(() => txt(page, `${blk} [data-route-nomodel="${p}"]`));
      await page.click(`${blk} [data-route-register="nvidia-2"]`);
      c.model_conn = await page.evaluate(() => document.querySelector("#model-conn")?.value);
      // nvidia: only its registered models
      await page.selectOption(`${blk} [data-route-conn="${p}"]`, width === 1280 ? "nvidia" : "groq");
      c.choices = await page.$$eval(`${blk} [data-route-models="${p}"] button`, bs => bs.map(b => ({m: b.dataset.routePick, off: b.disabled})));
      const pick = width === 1280 ? "deepseek-ai/deepseek-v4.1-flash" : "openai/gpt-oss-120b";
      await page.click(`${blk} [data-route-pick="${pick}"]`);
      c.after_add = await txt(page, blk);
      c.picked_off = await page.evaluate(([b, m]) => document.querySelector(`${b} [data-route-pick="${m}"]`)?.disabled, [blk, pick]);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/route_picker_${width}.png`, fullPage: true});
      c.wide_picker = await wide(page);
      await page.click(`${blk} [data-route-save="${p}"]`);
      c.saved = await until(async () => { const t = await txt(page, blk);
        return !t.includes("저장하지 않은 변경") && !t.includes("저장 전") && t.includes(pick) ? t : null; });
      c.warn_after = await until(async () => { const t = await txt(page, "#settings-warnings"); return t !== c.warn_before ? t || "(none)" : null; }, 20) || await txt(page, "#settings-warnings");
      c.conn_after = await until(async () => { const t = await txt(page, `[data-conn="${width === 1280 ? "nvidia" : "groq"}"]`);
        return t.includes(p === "translation" ? "S4 번역" : "S4 정렬") ? t : null; });
      c.reloaded = loads !== loadsAtStart;
      c.server = (await (await page.request.get(`${cfg.base}/api/text-ai/routes`)).json()).purposes.find(x => x.purpose === p).entries.map(e => `${e.conn}|${e.model}`);
      // the worker screen (same page, hash route) shows the new use at once
      await page.evaluate(() => { location.hash = "#/workers"; });
      c.workers = await until(() => page.evaluate(id => document.querySelector(`[data-conn-card="${id}"]`)?.innerText || null, width === 1280 ? "nvidia" : "groq"));
      c.wide = await wide(page);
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
