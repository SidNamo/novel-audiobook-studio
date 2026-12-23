/* Browser check of TASK-080 (run by tests/test_overload_ui.py) at 1280 / 390 px: the NVIDIA text-AI worker card shows
 * the congestion (consecutive overloads, next try, allowed rate), the job list's S2 line shows "NVIDIA 혼잡(모델 …)",
 * the usage panel lists overloads per model, the settings screen shows the model list with recent format errors and
 * the same-provider backup model check box (1280 turns it on, 390 off – stored on the server). No JS errors, no
 * horizontal scroll. env OVERLOAD_UI = {base, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.OVERLOAD_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const text = (page, sel, must) => until(() => page.evaluate(([s, m]) => { const e = document.querySelector(s);
  return e && (!m || e.innerText.includes(m)) ? e.innerText : null; }, [sel, must || ""]));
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
      await page.goto(`${cfg.base}/#/workers`);
      c.card = await until(() => page.evaluate(() => { const e = document.querySelector(".wcard [data-overload]");
        return e ? e.closest(".wcard").innerText : null; }));
      c.usage = await text(page, "#usage-panel", "과부하(503) – 모델별");
      c.wide_workers = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/overload_workers_${width}.png`, fullPage: true});
      await page.goto(`${cfg.base}/#/jobs`);
      c.jobs = await text(page, "#app", "NVIDIA 혼잡(");
      c.wide_jobs = await wide(page);
      await page.goto(`${cfg.base}/#/settings`);
      c.routes = await text(page, "#route-card", "최근 형식 오류");
      const want = width === 1280;
      await page.click("#model-fallback");
      c.fallback = await until(async () => { const r = await (await page.request.get(`${cfg.base}/api/text-ai/models`)).json();
        return r.fallback && r.fallback.enabled === want ? r.fallback : null; });
      c.checked = await until(() => page.evaluate(w => { const b = document.querySelector("#model-fallback"); return b && b.checked === w; }, want));
      c.wide_settings = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/overload_settings_${width}.png`, fullPage: true});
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
