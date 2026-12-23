/* Run by tests/test_ui_volume_prio.py: volume sync across <audio> players (S6 screen, reload, later players) and the
 * stacked ▲/▼ priority buttons (작업 현황, S0 order) at 1280 / 390 px. env VOL_UI = {base, book, shots}. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.VOL_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 80) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const vols = page => page.evaluate(() => [...document.querySelectorAll("audio")].map(a => a.volume));
const mutes = page => page.evaluate(() => [...document.querySelectorAll("audio")].map(a => a.muted));
const geom = (page, sel) => page.evaluate(sel => {
  const el = document.querySelector(sel); if (!el) return null;
  const n = el.querySelector(".prio-n").getBoundingClientRect();
  const [u, d] = [...el.querySelectorAll("button")].map(b => b.getBoundingClientRect());
  const r = x => Math.round(x * 10) / 10;
  return {n: document.querySelectorAll(sel).length, same_size: r(u.width) === r(d.width) && r(u.height) === r(d.height),
    stacked: d.top >= u.bottom - 0.5 && d.top - u.bottom < 6, aligned_x: Math.abs(u.left - d.left) < 0.5,
    num_centered: Math.abs((n.top + n.bottom) / 2 - (u.top + d.bottom) / 2) < 3, num_left: n.right <= u.left + 0.5};
}, sel);
(async () => {
  const out = {errors: [], volume: {}, prio: {}};
  const browser = await chromium.launch();
  try {
    // ---- volume sync on the 캐릭터/목소리 screen
    {
      const ctx = await browser.newContext({viewport: {width: 1280, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      await page.goto(`${cfg.base}/#/book/${cfg.book}/voices`);
      await until(async () => (await page.$$("audio")).length >= 2);
      const v = out.volume;
      v.players = (await page.$$("audio")).length;
      await page.evaluate(() => { window.__ev = 0; document.addEventListener("volumechange", () => window.__ev++, true); });
      await page.evaluate(() => { document.querySelectorAll("audio")[0].volume = 0.3; });   // the user moves one slider
      await sleep(200);
      v.after_change = await vols(page);
      await page.evaluate(() => { document.querySelectorAll("audio")[1].muted = true; });
      await sleep(200);
      v.after_mute = await mutes(page);
      await page.evaluate(() => { document.querySelectorAll("audio")[0].muted = false; });
      await sleep(200);
      v.after_unmute = await mutes(page);
      v.events = await page.evaluate(() => window.__ev);
      v.new_player = await page.evaluate(async () => { const a = document.createElement("audio"); a.controls = true;
        document.querySelector("#app").append(a); await new Promise(r => setTimeout(r, 100)); return a.volume; });
      await page.reload();
      await until(async () => (await page.$$("audio")).length >= 2);
      await sleep(200);
      v.after_reload = await vols(page);
      v.stored = await page.evaluate(() => localStorage.getItem("nts.audioVolume"));
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/voices.png`});
      await ctx.close();
    }
    // ---- priority arrows
    for (const width of [1280, 390]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      const c = {};
      await page.goto(`${cfg.base}/#/jobs`);
      await until(() => page.$(".prio"));
      c.jobs = await geom(page, ".prio");
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/jobs_${width}.png`});
      await page.goto(`${cfg.base}/#/book/${cfg.book}/review/S0`);
      await until(() => page.$(".prio"));
      c.s0 = await geom(page, ".prio");
      c.wide = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/s0_${width}.png`});
      out.prio[`w${width}`] = c;
      await ctx.close();
    }
  } catch (e) {
    out.errors.push("script: " + (e && e.stack || e));
  } finally {
    await browser.close();
    console.log(JSON.stringify(out));
  }
})();
