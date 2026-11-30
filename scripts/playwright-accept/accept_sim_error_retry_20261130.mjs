#!/usr/bin/env node
// F1 验收(2026-11-30, reviewer FAIL 必修复验): 模拟回测年片失败后
//   ①展示显式错误+真实「重试」按钮; 改交易模式/K档/日期后仍显示错误, 不静默用 recent/旧年片渲染残缺数;
//   ②点「重试」后重新加载并渲染完整结果; ③全程 0 次全量 signal_kelly_trades*.json 请求。
// 用法: 本地起 http.server(静态站根) 后:
//   BASE=http://localhost:8124 node scripts/playwright-accept/accept_sim_error_retry_20261130.mjs
// 前置: 静态站根含未压缩源码或已重建的 min(与线上同流程), data/ 为真实数据镜像。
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
let failParts = true;
const partReqs = [];
await ctx.route(/signal_kelly_trades(?:_sdc)?_parts\//, (route) => {
  const u = route.request().url();
  if (u.includes("recent.json")) return route.continue(); // 热区片放行(首开需要)
  partReqs.push(u);
  if (failParts) return route.abort();
  return route.continue();
});
const page = await ctx.newPage();
const errs = [], reqUrls = [];
page.on("pageerror", (e) => errs.push(String(e).slice(0, 300)));
page.on("request", (r) => reqUrls.push(r.url()));

await page.goto(BASE + "/index.html", { waitUntil: "domcontentloaded", timeout: 45000 });
let ready = false;
for (let i = 0; i < 60; i++) { await sleep(500); ready = await page.evaluate(() => typeof _openSimBacktestModal === "function"); if (ready) break; }
check("S0 app 脚本已加载", ready, "");
if (!ready) { await browser.close(); process.exit(1); }

await page.evaluate(() => _openSimBacktestModal());
let modal = null;
for (let i = 0; i < 40; i++) { await sleep(500); modal = await page.$("#simBacktestModal:not(.hidden)"); if (modal) break; }
check("S1 模拟回测弹窗已打开", !!modal, "");

// 设为跨年年片区间(2015-01-01~2016-03-01, 425 天 ≤500 闸), 强制走 t2015/t2016 年片(被拦截失败)
await page.evaluate(() => {
  const m = document.querySelector("#simBacktestModal");
  const s = m.querySelector(".sim-date-start"), e = m.querySelector(".sim-date-end");
  if (s) { s.value = "2015-01-01"; s.dispatchEvent(new Event("change", { bubbles: true })); }
  if (e) { e.value = "2016-03-01"; e.dispatchEvent(new Event("change", { bubbles: true })); }
});
let errTxt = "", hasBtn = false;
for (let i = 0; i < 80; i++) {
  await sleep(500);
  const st = await page.evaluate(() => {
    const m = document.querySelector("#simBacktestModal");
    return {
      err: (m.querySelector(".sim-err") && m.querySelector(".sim-err").textContent) || "",
      btn: !!m.querySelector(".sim-retry-btn"),
      rows: m.querySelectorAll(".sim-tbl tbody tr").length,
    };
  });
  errTxt = st.err; hasBtn = st.btn;
  if (errTxt.includes("按年重试")) break;
}
check("S2 年片失败显示显式错误(含按年重试)", errTxt.includes("按年重试"), errTxt.slice(0, 140));
check("S3 错误态提供真实「重试」按钮", hasBtn, "");
const rowsAfterErr = await page.evaluate(() => document.querySelector("#simBacktestModal").querySelectorAll(".sim-tbl tbody tr").length);
check("S4 失败时不渲染表格(不以 recent/旧数据充数)", rowsAfterErr === 0, "rows=" + rowsAfterErr);

// 改交易模式 → 必须仍显示错误, 不静默渲染
await page.evaluate(() => {
  const sel = document.querySelector("#simBacktestModal .sim-mode-sel");
  if (sel && sel.options.length) { sel.value = sel.options[sel.options.length - 1].value; sel.dispatchEvent(new Event("change", { bubbles: true })); }
});
await sleep(2500);
const afterMode = await page.evaluate(() => {
  const m = document.querySelector("#simBacktestModal");
  return { err: !!m.querySelector(".sim-err"), rows: m.querySelectorAll(".sim-tbl tbody tr").length };
});
check("S5 失败后改交易模式仍显示错误/不渲染", afterMode.err && afterMode.rows === 0, JSON.stringify(afterMode));

// 改 K 档 → 仍错误
await page.evaluate(() => {
  const b = document.querySelector('#simBacktestModal .sim-kbtn[data-k="3"]');
  if (b) b.click();
});
await sleep(2000);
const afterK = await page.evaluate(() => {
  const m = document.querySelector("#simBacktestModal");
  return { err: !!m.querySelector(".sim-err"), rows: m.querySelectorAll(".sim-tbl tbody tr").length };
});
check("S6 失败后改 K 档仍显示错误/不渲染", afterK.err && afterK.rows === 0, JSON.stringify(afterK));

// 改日期 → 仍错误
await page.evaluate(() => {
  const m = document.querySelector("#simBacktestModal");
  const s = m.querySelector(".sim-date-start");
  if (s) { s.value = "2015-02-01"; s.dispatchEvent(new Event("change", { bubbles: true })); }
});
await sleep(2000);
const afterDate = await page.evaluate(() => {
  const m = document.querySelector("#simBacktestModal");
  return { err: !!m.querySelector(".sim-err"), rows: m.querySelectorAll(".sim-tbl tbody tr").length };
});
check("S7 失败后改日期仍显示错误/不渲染", afterDate.err && afterDate.rows === 0, JSON.stringify(afterDate));

// 放开年片请求 → 点重试 → 必须重新加载并渲染完整结果
failParts = false;
await page.evaluate(() => { const b = document.querySelector("#simBacktestModal .sim-retry-btn"); if (b) b.click(); });
let retryRows = 0, retryErr = true;
for (let i = 0; i < 80; i++) {
  await sleep(500);
  const st = await page.evaluate(() => {
    const m = document.querySelector("#simBacktestModal");
    return { rows: m.querySelectorAll(".sim-tbl tbody tr").length, err: !!m.querySelector(".sim-err") };
  });
  retryRows = st.rows; retryErr = st.err;
  if (retryRows > 0 && !retryErr) break;
}
check("S8 点重试后重新加载并渲染完整结果", retryRows > 0 && !retryErr, "rows=" + retryRows + " err=" + retryErr);

const allReqs = await page.evaluate(() => performance.getEntriesByType("resource").map((e) => e.name)).catch(() => []);
const fullReq = [...allReqs, ...reqUrls].filter((u) => /\/data\/signal_kelly_trades(?:_sdc)?\.json(\?|$)/.test(u));
check("S9 全程 0 次全量 signal_kelly_trades.json 请求", fullReq.length === 0, fullReq.join(",").slice(0, 160));
check("S10 无 pageerror", errs.length === 0, errs.join(" | ").slice(0, 200));
console.log(`INFO 年片请求次数=${partReqs.length}`);
console.log(`RESULT ${nFail === 0 ? "ALLPASS" : "FAIL"} pass=${nPass} fail=${nFail}`);
await browser.close();
process.exit(nFail === 0 ? 0 : 1);