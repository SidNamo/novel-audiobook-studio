/* Browser check of the real-time log tab (TASK-081, run by tests/test_log_stream_ui.py) at 1280 / 390 px.
 * Another "service" (this script) appends lines to the JSONL files while the page is open, like the worker containers.
 * Checks: last N lines on open, new lines appear without reload, at most N line elements in the DOM (200/500 …, also
 * after a flood), pause buffers and counts, auto scroll stops when scrolled up and resumes at the end, level / service /
 * text filters, long message cut + expand, errors in red, hidden tab renders nothing and shows only the last N lines
 * when visible again, the remote nts-worker note, no JS errors, no horizontal scroll.
 * env LOGSTREAM_UI = {base, logs, shots}. Prints one JSON line. */
const fs = require("fs");
const path = require("path");
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.LOGSTREAM_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 80) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(150); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
let seq = 0;
function write(kind, msgs, o) {
  o = o || {};
  const lines = msgs.map(m => JSON.stringify({timestamp: new Date(Date.now()).toISOString().replace("Z", "+00:00"),
    level: o.level || "INFO", event_type: o.event || "ui_test", service: o.service || "worker-test",
    event_id: String(++seq), message: m, ...(o.extra || {})}) + "\n").join("");
  fs.appendFileSync(path.join(cfg.logs, kind + ".jsonl"), lines);
}
const count = page => page.$$eval("#livelog .ll", x => x.length);
const lastText = page => page.$eval("#livelog", b => b.lastElementChild ? b.lastElementChild.textContent : "");
const hasLine = (page, s) => page.evaluate(t => [...document.querySelectorAll("#livelog .ll")].some(x => x.textContent.includes(t)), s);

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
      const tag = `w${width}`;
      await page.goto(`${cfg.base}/#/logs`);
      await page.evaluate(() => { try { localStorage.removeItem("nts.liveLogMax"); } catch (e) {} });
      await page.click("text=실시간");
      await page.waitForSelector("#livelog");
      // 1) backlog: the last 500 lines (700 were written)
      c.initial = await until(async () => (await count(page)) === 500 ? 500 : 0);
      c.initial_last = await lastText(page);
      c.note = await page.$eval("#livelog-note", e => e.innerText);
      c.status = await until(() => page.$eval("#livelog-status", e => e.innerText.includes("실시간 연결됨") ? e.innerText : null));
      // 2) live lines without reload, DOM stays at 500
      write("app", [`${tag} live-a1`, `${tag} live-a2`], {service: "worker-groq"});
      c.live = await until(() => hasLine(page, `${tag} live-a2`));
      c.after_live = await count(page);
      c.old_dropped = !(await hasLine(page, "old 200 "));
      // 3) error line in red
      write("errors", [`${tag} boom`], {level: "ERROR", event: "job_failed", extra: {error_id: "err_ui1", traceback: "Traceback SECRET-TB"}});
      c.err = await until(() => hasLine(page, `${tag} boom`));
      c.err_color = await page.evaluate(t => { const x = [...document.querySelectorAll("#livelog .ll")].find(e => e.textContent.includes(t));
        return x ? [x.className, getComputedStyle(x.querySelector(".lv")).color] : null; }, `${tag} boom`);
      c.no_traceback = !(await page.evaluate(() => document.body.innerText.includes("SECRET-TB")));
      // 4) max 200: older line elements are removed from the DOM
      await page.selectOption("#livelog-max", "200");
      c.max200 = await until(async () => (await count(page)) === 200 ? 200 : 0);
      // 5) flood of 600 lines: still exactly 200 elements, the newest at the end
      write("progress", Array.from({length: 600}, (_, i) => `${tag} flood ${i}`));
      c.flood = await until(async () => (await lastText(page)).includes(`${tag} flood 599`));
      c.flood_count = await count(page);
      c.max_dom = await page.evaluate(() => document.querySelector("#livelog").childElementCount);
      // 6) pause: lines are counted, not shown; resume shows them
      await page.click("#livelog-pause");
      write("app", Array.from({length: 7}, (_, i) => `${tag} paused ${i}`));
      c.paused_btn = await until(() => page.$eval("#livelog-pause", b => b.textContent.includes("새 줄 7개") ? b.textContent : null));
      c.paused_hidden = !(await hasLine(page, `${tag} paused 0`));
      await page.click("#livelog-pause");
      c.resumed = await until(() => hasLine(page, `${tag} paused 6`));
      c.resume_btn = await page.$eval("#livelog-pause", b => b.textContent);
      // 7) auto scroll: scrolling up turns it off, new lines do not move the view; "맨 아래로" turns it back on
      c.at_bottom = await until(() => page.$eval("#livelog", b => b.scrollHeight - b.scrollTop - b.clientHeight < 24));
      await page.$eval("#livelog", b => { b.scrollTop = 0; b.dispatchEvent(new Event("scroll")); });
      c.auto_off = await until(() => page.$eval("#livelog-auto", x => !x.checked));
      write("app", [`${tag} while-up`]);
      await until(() => hasLine(page, `${tag} while-up`));
      c.stayed_up = await page.$eval("#livelog", b => b.scrollTop < 50);
      await page.click("#livelog-bottom");
      c.auto_on = await until(() => page.$eval("#livelog-auto", x => x.checked));
      c.back_bottom = await until(() => page.$eval("#livelog", b => b.scrollHeight - b.scrollTop - b.clientHeight < 24));
      // 8) long message: cut, click expands
      write("app", [`${tag} long ` + "가나다라마바사".repeat(100)]);
      await until(() => hasLine(page, `${tag} long`));
      c.long = await page.evaluate(t => { const x = [...document.querySelectorAll("#livelog .ll")].find(e => e.textContent.includes(t));
        const before = x.querySelector(".lm").textContent.length; x.click();
        return {cls: x.className, before, after: x.querySelector(".lm").textContent.length}; }, `${tag} long`);
      // 9) filters (server side): level ERROR, service, text
      await page.selectOption("#livelog-level", "ERROR");
      c.level = await until(async () => { const r = await page.$$eval("#livelog .ll", x => x.map(e => e.className));
        return r.length && r.every(k => k.includes("lv-error")) ? r.length : 0; });
      write("app", [`${tag} info-hidden`]);
      write("errors", [`${tag} err-shown`], {level: "ERROR"});
      c.level_live = await until(() => hasLine(page, `${tag} err-shown`));
      c.level_info_hidden = !(await hasLine(page, `${tag} info-hidden`));
      await page.selectOption("#livelog-level", "");
      await until(() => page.$$eval("#livelog-service option", o => o.some(x => x.value === "worker-groq")));
      await page.selectOption("#livelog-service", "worker-groq");
      c.service = await until(async () => { const r = await page.$$eval("#livelog .ll .ls", x => x.map(e => e.textContent));
        return r.length && r.every(s => s === "worker-groq") ? r.length : 0; });
      await page.selectOption("#livelog-service", "");
      await page.fill("#livelog-q", "needle");
      write("app", [`${tag} hay`, `${tag} needle-1`]);
      c.text = await until(async () => { const r = await page.$$eval("#livelog .ll", x => x.map(e => e.textContent));
        return r.length && r.every(s => s.includes("needle")) && r.some(s => s.includes(`${tag} needle-1`)) ? r.length : 0; });
      await page.fill("#livelog-q", "");
      await page.press("#livelog-q", "Enter");
      await until(async () => (await count(page)) === 200);
      // 10) hidden tab: disconnect, render nothing; visible again: only the last N lines
      await page.evaluate(() => { Object.defineProperty(document, "hidden", {configurable: true, get: () => true});
        document.dispatchEvent(new Event("visibilitychange")); });
      c.hidden_status = await until(() => page.$eval("#livelog-status", e => e.innerText.includes("숨겨져") ? e.innerText : null));
      write("progress", Array.from({length: 300}, (_, i) => `${tag} away ${i}`));
      await sleep(1200);
      c.hidden_not_rendered = !(await hasLine(page, `${tag} away 299`));
      await page.evaluate(() => { Object.defineProperty(document, "hidden", {configurable: true, get: () => false});
        document.dispatchEvent(new Event("visibilitychange")); });
      c.visible_again = await until(() => hasLine(page, `${tag} away 299`));
      c.visible_count = await count(page);
      c.visible_first = await page.$eval("#livelog", b => b.firstElementChild.textContent);
      c.wide = await wide(page);
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/logstream_${width}.png`, fullPage: false});
      // switching to another log tab stops the stream
      await page.click("text=운영");
      c.stopped = await until(() => page.evaluate(() => !document.querySelector("#livelog") && LiveLogView.state === null));
      out.checks[tag] = c;
      await ctx.close();
    }
  } catch (e) {
    out.errors.push("script: " + (e && e.stack || e));
  } finally {
    await browser.close();
    console.log(JSON.stringify(out));
  }
})();
