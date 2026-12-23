/* Browser check of TASK-079 (run by tests/test_nvidia_ui.py) at 1280 / 390 px: the worker screen's on/off switches
 * (text-AI providers, an nts-worker card) – a click switches it at once and the card/list show '사용자가 끔'; the
 * settings screen's NVIDIA card and the per-purpose provider order with the model picker (a saved model shows as the
 * screen choice). No JS errors, no horizontal scroll. env NVIDIA_UI = {base, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.NVIDIA_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 60) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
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
      await page.goto(`${cfg.base}/#/workers`);
      c.switches = await until(() => page.evaluate(() => document.querySelector("#worker-switches")?.innerText || null));
      const want = width === 1280 ? false : true;     // 1280 switches NVIDIA off, 390 switches it back on
      await page.click('#worker-switches button[data-switch="llm:nvidia"]');
      c.after = await until(() => page.evaluate(w => { const b = document.querySelector('#worker-switches button[data-switch="llm:nvidia"]');
        return b && b.getAttribute("aria-checked") === String(w) ? document.querySelector("#worker-switches").innerText : null; }, want));
      c.server = await (await page.request.get(`${cfg.base}/api/workers/toggles`)).json();
      c.card = await page.evaluate(() => document.querySelector('.wcard[data-worker="remote:pc1"]')?.innerText || null);
      c.wide_workers = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/nvidia_workers_${width}.png`, fullPage: true});
      await page.goto(`${cfg.base}/#/settings`);
      // TASK-092: the NVIDIA connection card and the analysis route ('단계별 경로'), no old per-kind (.env) card
      c.nv = await until(() => page.evaluate(() => document.querySelector('[data-conn="nvidia"]')?.innerText || null));
      c.routes = await until(() => page.evaluate(() => document.querySelector('#route-card [data-purpose="analysis"]')?.innerText || null));
      c.legacy = await page.evaluate(() => document.querySelectorAll("#nvidia-card, #text-routes, #text-ai-legacy, #conn-reimport, #env-keys-left").length);
      if (width === 1280) {
        await page.click('[data-route-add="analysis"]');
        await page.selectOption('[data-route-conn="analysis"]', "nvidia");
        await page.click('[data-route-models="analysis"] [data-route-pick="z-ai/glm-5.3-flash"]');
        await page.click('[data-route-save="analysis"]');
        c.saved = await until(async () => { const r = await (await page.request.get(`${cfg.base}/api/text-ai/routes`)).json();
          const a = r.purposes.find(p => p.purpose === "analysis");
          return a && a.entries.some(e => e.model === "z-ai/glm-5.3-flash") ? page.evaluate(() => document.querySelector('#route-card [data-purpose="analysis"]')?.innerText || "") : null; });
      }
      c.wide_settings = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/nvidia_settings_${width}.png`, fullPage: true});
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
