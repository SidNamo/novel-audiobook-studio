/* Browser check of TASK-086 (run by tests/test_review_card_ui.py): the '확인 필요' card under the stepper of the S2 screen –
 * placement above the registry, the failed-chunk box inside it, kind badges that filter, 50-row pager, row details,
 * [모델값 확정] / [화자 저장] remove the row live and lower the count, 'S3에서 처리' opens S3 on that segment, the S4 card
 * folds to one line, the job line's [확인 필요 목록] link scrolls to the card; no horizontal scroll at 390 px.
 * env REVIEW_UI = {base, failbook, big, shots}. Prints one JSON line. */
const {chromium} = require("playwright");
const cfg = JSON.parse(process.env.REVIEW_UI);
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (fn, n = 80) => { for (let i = 0; i < n; i++) { const v = await fn(); if (v) return v; await sleep(250); } return null; };
const wide = page => page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
const txt = (page, sel) => until(() => page.evaluate(s => { const e = document.querySelector(s); return e ? e.innerText : null; }, sel));
const kindCount = (page, k) => page.evaluate(k => { const b = document.querySelector(`#review-card .rc-kind[data-kind="${k}"] b`); return b ? parseInt(b.textContent.replace(/[^0-9]/g, ""), 10) : 0; }, k);
(async () => {
  const out = {errors: [], checks: {}};
  const browser = await chromium.launch();
  try {
    for (const width of [390, 1280]) {
      const ctx = await browser.newContext({viewport: {width, height: 900}});
      const page = await ctx.newPage();
      page.on("pageerror", e => out.errors.push(`pageerror ${page.url()}: ${e.message}`));
      page.on("console", m => { if (m.type() === "error") out.errors.push(`console ${page.url()}: ${m.text()}`); });
      const c = {};
      // failed chunks: the TASK-083 box now lives in the card
      await page.goto(`${cfg.base}/#/book/${cfg.failbook}/review/S2`);
      c.fail_in_card = await txt(page, "#review-card #s2-failed");
      c.fail_kinds = await page.$$eval("#review-card .rc-kind", b => b.map(x => x.innerText.replace(/\s+/g, " ").trim()).join(" | "));
      // big S2
      await page.goto(`${cfg.base}/#/book/${cfg.big}/review/S2`);
      await until(() => page.evaluate(() => document.querySelectorAll("#review-card .rc-row").length >= 50));
      if (cfg.shots) await page.screenshot({path: `${cfg.shots}/review_s2_${width}.png`, fullPage: false});
      c.order = await page.evaluate(() => { const cards = [...document.querySelectorAll("#app .card")];
        const at = f => cards.findIndex(f);
        return {stepper: at(e => e.querySelector(".stepper")), card: at(e => e.id === "review-card"), registry: at(e => (e.querySelector("h3") || {}).textContent === "인물 / 임시 엔티티 레지스트리")}; });
      c.kinds = await page.$$eval("#review-card .rc-kind", b => b.map(x => x.innerText.replace(/\s+/g, " ").trim()));
      c.rows = await page.$$eval("#review-card .rc-row", r => r.length);
      c.pager = await txt(page, "#rc-pager .pg-info");
      c.wide_s2 = await wide(page);
      await page.click('#review-card .rc-kind[data-kind="needs_review"]');
      c.filtered = await until(() => page.evaluate(() => { const rows = [...document.querySelectorAll("#review-card .rc-row")];
        const b = document.querySelector('#review-card .rc-kind[data-kind="needs_review"]');
        return rows.length && rows.every(r => r.dataset.kind === "needs_review") ? {n: rows.length, all_same: true, pressed: b.getAttribute("aria-pressed")} : null; }));
      c.row_has = await page.evaluate(() => { const r = document.querySelector("#review-card .rc-row");
        return {reason: /이유/.test(r.innerText), cand: /후보/.test(r.innerText), src: [...r.querySelectorAll("button")].some(b => b.textContent === "본문 확인"), s3: !!r.querySelector("a.rc-s3")}; });
      if (width === 1280) {
        c.before_accept = await kindCount(page, "needs_review");
        const seg = await page.$eval("#review-card .rc-row", r => r.dataset.seg);
        await page.click("#review-card .rc-row .rc-accept");
        c.after_accept = await until(async () => { const n = await kindCount(page, "needs_review"); const gone = await page.evaluate(s => !document.querySelector(`#review-card .rc-row[data-seg="${s}"]`), seg); return n < c.before_accept && gone ? n : null; });
        await page.click('#review-card .rc-kind[data-kind="speaker_unknown"]');
        await page.selectOption("#rc-sort", "sequence");  // TASK-087: default is confidence order; this check relies on book order
        await until(() => page.evaluate(() => { const r = [...document.querySelectorAll("#review-card .rc-row")]; return r.length && r.every(x => x.dataset.kind === "speaker_unknown") && r[r.length - 1].dataset.seg.startsWith("big_") && !r[0].dataset.seg.startsWith("big_"); }));
        c.before_save = await kindCount(page, "speaker_unknown");
        // the last row is one of the added segments (no S3 item); the first is the book's own unknown line
        const rows = await page.$$("#review-card .rc-row");
        const last = rows[rows.length - 1];
        const lseg = await last.evaluate(r => r.dataset.seg);
        await last.$eval("select", s => { s.value = "narrator"; s.dispatchEvent(new Event("change", {bubbles: true})); });
        await (await last.$(".rc-save")).click();
        c.after_save = await until(async () => { const n = await kindCount(page, "speaker_unknown"); const gone = await page.evaluate(s => !document.querySelector(`#review-card .rc-row[data-seg="${s}"]`), lseg); return n < c.before_save && gone ? n : null; });
        await page.click("#review-card .rc-row a.rc-s3");
        c.s3_focus = await txt(page, "#s3-focus");
        c.s3_target = await until(() => page.evaluate(() => !!document.querySelector("tr.rc-target")));
        if (cfg.shots) await page.screenshot({path: `${cfg.shots}/review_s3_${width}.png`, fullPage: false});
      } else {
        await page.goto(`${cfg.base}/#/book/${cfg.big}/review/S3`);
        await until(() => page.evaluate(() => document.querySelectorAll("#review-card .rc-kind").length > 0));
      }
      c.wide_s3 = await wide(page);
      await page.goto(`${cfg.base}/#/book/${cfg.big}/review/S4`);
      c.s4_empty = await txt(page, "#review-card.empty");
      await page.goto(`${cfg.base}/#/jobs`);
      c.jobs_link = await until(() => page.evaluate(() => { const e = [...document.querySelectorAll(".jobstatus")].find(x => x.innerText.includes("원문 분석 검토"));
        const a = e && e.querySelector("a.rc-link"); return a ? a.getAttribute("href") : null; }));
      c.wide_jobs = await wide(page);
      if (c.jobs_link) {
        await page.goto(`${cfg.base}/${c.jobs_link}`);
        c.check_scrolled = await until(async () => { const t = await page.evaluate(() => { const e = document.querySelector("#review-card .rc-kind"); return e ? e.closest("#review-card").getBoundingClientRect().top : null; }); return t === null ? null : {t}; });
        c.check_scrolled = c.check_scrolled ? c.check_scrolled.t : null;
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
