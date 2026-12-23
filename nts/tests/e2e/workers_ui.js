/* Browser check of the worker screen (run by tests/test_worker_monitor_ui.py): worker cards (state, IP, connection
 * time, current tasks), queue table, greyed gone worker, link from the dashboard card, no JS errors, no horizontal
 * scroll at 1280 / 390 px, refresh from the live feed after a worker heartbeat (TASK-068). env WORKERS_UI = {base, shots,
 * token}. Prints one JSON line {errors, checks}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.WORKERS_UI);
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
      await page.goto(`${cfg.base}/#/`);
      c.link = await until(() => page.evaluate(() => document.querySelector("#to-workers")?.getAttribute("href") || null));
      await page.click("#to-workers");
      c.card = await until(() => page.evaluate(() => document.querySelector('.wcard[data-worker="remote:gpu1"]')?.innerText || null));
      c.gone = await page.evaluate(() => { const e = document.querySelector('.wcard.gone[data-worker="remote:old"]'); return e ? {text: e.innerText, opacity: getComputedStyle(e).opacity} : null; });
      c.cut = await page.evaluate(() => document.querySelector('.wcard.gone[data-worker="remote:cut"]')?.innerText || null);
      c.page = await page.evaluate(() => document.querySelector("#app").innerText);
      c.nav_active = await page.evaluate(() => document.querySelector("#nav a.active")?.innerText || null);
      c.wide = await wide(page);
      const reqs = [];
      page.on("request", r => { if (r.url().includes("/api/workers")) reqs.push(r.url()); });
      await sleep(800);
      // a worker reports (heartbeat) → worker_status changes → live feed scope "workers" → the screen reloads
      await page.request.post(`${cfg.base}/api/worker/v1/heartbeat`, {headers: {Authorization: `Bearer ${cfg.token}`,
        "X-NTS-Client": "1"}, data: {worker_id: "gpu1", tasks: [], status: {}}});
      await until(() => reqs.length > 0, 24);
      c.refreshes = reqs.length;
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/workers_${width}.png`, fullPage: true});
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
