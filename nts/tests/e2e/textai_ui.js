/* Browser check of TASK-091 (run by tests/test_textai_ui.py) at 1280 / 390 px: settings screen '공급자 연결' (add a
 * second NVIDIA account through the form – key typed into a password field, shown masked afterwards), '모델 관리'
 * (register a model with an option), '단계별 경로' (add the new account to S2, move it up with ▲, save – the server
 * has the new order), worker screen card per connection. No JS errors, no horizontal scroll, the key never appears
 * in the page. env TEXTAI_UI = {base, key, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.TEXTAI_UI);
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
      page.on("dialog", d => d.accept());
      page.on("response", r => { if (r.status() >= 400) out.errors.push(`http ${r.status()} ${r.request().method()} ${r.url()}`); });
      const c = {};
      const id = width === 1280 ? "nv-b" : "nv-c";
      await page.goto(`${cfg.base}/#/settings`);
      c.conn = await until(() => page.evaluate(() => document.querySelector("#conn-card")?.innerText || null));
      await page.click("#conn-add");
      await page.selectOption("#cf-kind", "nvidia");
      await page.fill("#cf-name", `계정 ${id}`);
      await page.fill("#cf-id", id);
      await page.fill("#cf-key", cfg.key);
      await page.fill('#modal [data-field="rpm_limit"]', "20");
      c.form_wide = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/textai_form_${width}.png`, fullPage: true});
      await page.click("#cf-save");
      c.added = await until(() => page.evaluate(i => document.querySelector(`#conn-card [data-conn="${i}"]`)?.innerText || null, id));
      // models of the new connection
      await page.selectOption("#model-conn", id);
      await until(() => page.evaluate(i => document.querySelector("#model-conn")?.value === i, id));
      await page.fill("#model-new", "deepseek-ai/deepseek-v4.1-flash");
      await page.click("#model-add");
      c.model = await until(() => page.evaluate(i => document.querySelector(`#model-card [data-model="${i}|deepseek-ai/deepseek-v4.1-flash"]`)?.innerText || null, id));
      // route: add the new account to S2 and move it to the top
      await page.click('[data-route-add="analysis"]');
      await page.selectOption('[data-route-conn="analysis"]', id);
      await page.click('[data-route-models="analysis"] [data-route-pick="deepseek-ai/deepseek-v4.1-flash"]');
      const n = await page.evaluate(() => document.querySelectorAll('[data-purpose="analysis"] .route-row').length);
      for (let i = n - 1; i > 0; i--) await page.click(`[data-route="analysis:${i}"] button[aria-label="위로"]`);   // to the top
      await page.click('[data-route-save="analysis"]');
      c.route = await until(async () => { const r = await (await page.request.get(`${cfg.base}/api/text-ai/routes`)).json();
        const a = r.purposes.find(p => p.purpose === "analysis"); return a.entries.length && a.entries[0].conn === id ? a.entries.map(e => e.conn) : null; });
      c.route_text = await until(() => page.evaluate(() => { const t = document.querySelector('[data-purpose="analysis"]')?.innerText || "";
        return t.includes("개 항목") && !t.includes("저장 전") ? t : null; }));
      c.legacy = await page.evaluate(() => document.querySelectorAll("#conn-reimport, #env-keys-left, #text-ai-legacy, #text-routes").length);
      c.settings_html = await page.evaluate(() => document.body.innerHTML);
      c.wide_settings = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/textai_settings_${width}.png`, fullPage: true});
      await page.goto(`${cfg.base}/#/workers`);
      c.workers = await until(() => page.evaluate(() => document.querySelector("#text-conn-workers")?.innerText || null));
      c.wide_workers = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/textai_workers_${width}.png`, fullPage: true});
      c.workers_html = await page.evaluate(() => document.body.innerHTML);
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
