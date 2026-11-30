#!/usr/bin/env node
// F4 验收(2026-11-30, review 新回归): 全史分片就绪后切回热区, 峰值口径必须仍是全史峰值——
//   30 天/60 天/全史三窗口「全史峰值同时持仓」数字相等, 不出现「全史校准中」降级标注, 且切窗口零新增年片请求。
// 用法: 本地起 http.server(静态站根, data/ 真实镜像) 后:
//   BASE=http://localhost:8124 node scripts/playwright-accept/accept_sim_hot_allhist_20261130.mjs
import { createRequire } from "module";
const require = createRequire("/Users/linhuichen/code/trade/scripts/playwright-accept/");
const { chromium } = require("playwright");
const BASE = process.env.BASE || "http://localhost:8124";
let nPass = 0, nFail = 0;
const check = (n, c, d = "") => { if (c) nPass++; else nFail++; console.log(`${c ? "PASS" : "FAIL"}  ${n}${d ? "  [" + d + "]" : ""}`); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const browser = await chromium.launch({ headless: true });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, serviceWorkers: "block" });
await ctx.route(/^(?!.*localhost)/, (r) => r.abort());
const partReqs = [];
await ctx.route(/signal_kelly_trades(?:_sdc)?_parts\//, (route) => { partReqs.push(route.request().url()); return route.continue(); });
const page = await ctx.newPage();
const errs = [], reqUrls = [];
page.on("pageerror", (e) => errs.push(String(e).slice(0, 300)));
page.on("request", (r) => reqUrls.push(r.url()));

await page.goto(BASE + "/index.html", { waitUntil: "domcontentloaded", timeout: 45000 });
for (let i = 0; i < 60; i++) { await sleep(500); if (await page.evaluate(() => typeof _openSimBacktestModal === "function")) break; }
await page.evaluate(() => _openSimBacktestModal());

// 等后台全史补齐完成(_simAllHistReady=true)
let allReady = false;
for (let i = 0; i < 120; i++) {
  await sleep(500);
  allReady = await page.evaluate(() => !!_simAllHistReady && _simAllHistMergedRef === _simKellyData);
  if (allReady) break;
}
check("S0 后台全史已就绪且 _simKellyData=全史全量", allReady, "");

const readState = () => page.evaluate(() => {
  const m = document.querySelector("#simBacktestModal");
  const peakEl = m.querySelector(".sim-peak-note b");
  const note = m.querySelector(".sim-peak-note");
  return {
    peak: peakEl ? peakEl.textContent.trim() : "",
    calib: note ? note.textContent.includes("全史校准中") : null,
    rows: m.querySelectorAll(".sim-tbl tbody tr").length,
    ready: !!_simAllHistReady,
    fullRef: _simAllHistMergedRef === _simKellyData,
  };
});

async function setRange(s, e) {
  await page.evaluate(([sv, ev]) => {
    const m = document.querySelector("#simBacktestModal");
    const si = m.querySelector(".sim-date-start"), ei = m.querySelector(".sim-date-end");
    if (si) { si.value = sv; si.dispatchEvent(new Event("change", { bubbles: true })); }
    if (ei) { ei.value = ev; ei.dispatchEvent(new Event("change", { bubbles: true })); }
  }, [s, e]);
  await sleep(2500);
}

const beforeReqs = partReqs.length;
const stFull = await readState();
check("S1 全史就绪后峰值标注无「校准中」", stFull.calib === false && stFull.ready && stFull.fullRef, JSON.stringify(stFull));

// 切 30 天热区窗口(均落在 recent 热区内)
await setRange("2026-10-01", "2026-10-31");
const st30 = await readState();
// 切 60 天热区窗口
await setRange("2026-09-28", "2026-11-26");
const st60 = await readState();
// 切全史窗口(startD 空)
await setRange("", "");
const stAll = await readState();

check("S2 30天热区窗口峰值仍为全史口径(无校准中)", st30.calib === false && st30.ready && st30.fullRef, JSON.stringify(st30));
check("S3 60天热区窗口峰值仍为全史口径(无校准中)", st60.calib === false && st60.ready && st60.fullRef, JSON.stringify(st60));
check("S4 三窗口峰值数字相等(30/60/全史)", !!st30.peak && st30.peak === st60.peak && st60.peak === stAll.peak, `30=${st30.peak} 60=${st60.peak} all=${stAll.peak}`);
check("S5 切窗口期间零新增年片请求", partReqs.length === beforeReqs, `before=${beforeReqs} after=${partReqs.length}`);
check("S6 各窗口均有表格行", st30.rows > 0 && st60.rows > 0 && stAll.rows > 0, `30=${st30.rows} 60=${st60.rows} all=${stAll.rows}`);

const allReqs = await page.evaluate(() => performance.getEntriesByType("resource").map((e) => e.name)).catch(() => []);
const fullReq = [...allReqs, ...reqUrls].filter((u) => /\/data\/signal_kelly_trades(?:_sdc)?\.json(\?|$)/.test(u));
check("S7 全程 0 次全量 signal_kelly_trades.json 请求", fullReq.length === 0, fullReq.join(",").slice(0, 160));
check("S8 无 pageerror", errs.length === 0, errs.join(" | ").slice(0, 200));
console.log(`RESULT ${nFail === 0 ? "ALLPASS" : "FAIL"} pass=${nPass} fail=${nFail}`);
await browser.close();
process.exit(nFail === 0 ? 0 : 1);