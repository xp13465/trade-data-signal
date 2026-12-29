"use strict";
// #463(2026-12-29) adminops 模拟交易持仓瞬态清空修复——浏览器断言脚本。
// 形态参考 scripts/tests/fx_bootstrap_browser_20261111.cjs: Playwright 全请求拦截 + 本地静态文件,
// 零真实网络外发(仅 localhost + 被拦截的 ssd.fx8.store), 零生产触碰, 零真实告警链路。
//
// 断言面(对应修复三件):
//   A. 基线: 主站 /data/simtrade.json 返回数据 → 持仓渲染 2 行, 无失败提示
//   B. 瞬态失败(主站 404 + R2 直链兜底也 404): 刷新后旧持仓保留不清屏,
//      meta 区并排出现「上次拉取失败（…），当前显示的是 … 的数据」(修复②)
//   C. 恢复: 主站恢复返回新数据(3 笔持仓) → 持仓刷新为新数据, 失败提示消失
//   D. R2 兜底: 主站 404、R2 直链有数据 → 持仓照常渲染(修复①, 数据来自 R2 腿)
//   E. 首次 404 且无历史数据: 「账本运行中，暂无记录」+「数据尚未生成」(改前行为保留, 修复③不回归)
//   全程 0 pageerror / 0 console error。
//
// 运行(从仓库根):
//   PLAYWRIGHT_MODULE=/Users/linhuichen/code/trade/scripts/playwright-accept/node_modules/playwright \
//   node scripts/tests/simhold_transient_fix_20261229.cjs
// 退出码 0 = 全部断言通过; 任一失败抛 AssertionError 非零退出。

const fs = require("node:fs"), path = require("node:path"), assert = require("node:assert/strict");
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");

const ROOT = path.resolve(__dirname, "../..");
const SITE = path.join(ROOT, "static-site");
const ORIGIN = "http://localhost:8765";

// 测试数据: 与线上 simtrade.json 同结构的最小样本(positions 是断言对象)。
function simtradePayload(tag, extraPosition) {
  const positions = [
    { etf_code: "159059", etf_name: "测试标的甲", buy_date: "2026-12-22", buy_price: 0.6, shares: 100, market_value: 65, profit: 5, sell_due_date: "2027-01-06" },
    { etf_code: "159103", etf_name: "测试标的乙", buy_date: "2026-12-22", buy_price: 0.6, shares: 100, market_value: 65, profit: 5, sell_due_date: "2027-01-08" }
  ];
  if (extraPosition) positions.push(extraPosition);
  return {
    generated_at: "2026-12-28T22:55:00+08:00", _tag: tag,
    source: { status: "ok", db: "sim_ledger.db" },
    trade_meta: { total: 72047, shown: 60 },
    positions, trades: [], triggers: [], runs: [],
    backfill: { available: false, reason: "测试环境未配置回填" }
  };
}

const apiPayloads = {
  state: { server_time: new Date().toISOString(), latest: { collected_at: new Date().toISOString(), checks: [], coverage: { counts: {}, limitations: [] } }, collector_status: "fresh", coverage: {} },
  benefits: { benefits: [] }, history: { runs: [] }, trend: { days: [] },
  events: { events: [] }, incidents: { incidents: [], revisions: [] }, knowledge: { records: [] }
};

// 场景状态机: main/r2 各自 'data'(返回 mainPayload)|'data2'(第二份)|'404'。
function makeRouter(sim) {
  return async route => {
    const u = new URL(route.request().url());
    if (u.host !== "localhost:8765" && u.host !== "ssd.fx8.store") return route.abort();
    if (u.host === "ssd.fx8.store") {
      if (u.pathname === "/data/simtrade.json") {
        if (sim.r2 === "404") return route.fulfill({ status: 404, body: "not found", contentType: "text/plain" });
        return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(simtradePayload("r2-" + sim.r2, { etf_code: "159915", etf_name: "R2 兜底标的", buy_date: "2026-12-23", buy_price: 0.7, shares: 100, market_value: 72, profit: 2, sell_due_date: "2027-01-09" })) });
      }
      return route.fulfill({ status: 404, body: "not found" });
    }
    if (u.pathname === "/admin/ops.html" || u.pathname === "/admin/ops.js" || u.pathname === "/admin/ops.css") {
      const file = path.join(SITE, u.pathname.slice(1));
      if (!file.startsWith(SITE + path.sep) || !fs.existsSync(file)) return route.abort();
      const type = u.pathname.endsWith(".js") ? "text/javascript" : u.pathname.endsWith(".css") ? "text/css" : "text/html";
      return route.fulfill({ path: file, contentType: type });
    }
    if (u.pathname === "/data/simtrade.json") {
      if (sim.main === "404") return route.fulfill({ status: 404, body: "not found", contentType: "text/plain" });
      const payload = sim.main === "data2"
        ? simtradePayload("second", { etf_code: "159915", etf_name: "恢复后新标的", buy_date: "2026-12-23", buy_price: 0.7, shares: 100, market_value: 72, profit: 2, sell_due_date: "2027-01-09" })
        : simtradePayload("first");
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(payload) });
    }
    if (u.pathname === "/data/nextday_plan.json") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({}) });
    if (u.pathname.startsWith("/api/ops/")) {
      const key = u.pathname.split("?")[0].split("/").pop();
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(apiPayloads[key] || {}) });
    }
    return route.fulfill({ status: 404, body: "not found" });
  };
}

async function freshPage(browser, sim) {
  const context = await browser.newContext();
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", e => errors.push("pageerror: " + e));
  // 本 harness 下所有 404 都是脚本故意注入的(场景开关), 浏览器网络层对注入 404 打的
  // console.error「Failed to load resource」属预期; 只捕获其余 console.error 与 pageerror。
  page.on("console", m => {
    if (m.type() === "error" && !/^Failed to load resource: the server responded with a status of 404/.test(m.text())) errors.push("console.error: " + m.text());
  });
  await page.route("**/*", makeRouter(sim));
  await page.goto(ORIGIN + "/admin/ops.html", { waitUntil: "domcontentloaded", timeout: 12000 });
  // 等待私有面板解锁(授权 mock 全 200 → refresh 走通 authorized=true)
  await page.waitForFunction(() => {
    const shell = document.querySelector("#private-shell");
    return shell && !shell.hidden;
  }, null, { timeout: 10000 });
  await page.click('[data-tab="simtrade"]');
  return { context, page, errors };
}

async function assertNoErrors(errors, label) {
  assert.deepEqual(errors, [], label + " 出现页面错误: " + errors.join(" | "));
}

async function waitText(page, selector, needle, label, timeoutMs = 8000) {
  await page.waitForFunction(([sel, txt]) => (document.querySelector(sel)?.textContent || "").includes(txt),
    [selector, needle], { timeout: timeoutMs, polling: 200 });
  assert.ok(true, label);
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ["--disable-background-networking"] });
  let checks = 0;
  try {
    // ---- 场景 A+B+C: 同一页面依次经历 成功 → 两路瞬态失败 → 恢复 ----
    {
      const sim = { main: "data", r2: "404" };
      const { context, page, errors } = await freshPage(browser, sim);
      try {
        // A. 基线
        await waitText(page, "#simtrade-positions", "159059", "A: 持仓渲染");
        await waitText(page, "#simtrade-meta", "生成时间", "A: meta 生成时间在位");
        const metaA = await page.textContent("#simtrade-meta");
        assert.ok(!metaA.includes("上次拉取失败"), "A: 无失败提示");
        assert.ok((await page.textContent("#simtrade-positions")).includes("159103"), "A: 第二笔持仓渲染");
        checks += 3;

        // B. 两路都 404 → 保留旧数据 + 并排提示
        sim.main = "404";
        await page.click("#refresh-button");
        await waitText(page, "#simtrade-meta", "上次拉取失败", "B: 失败提示出现");
        const metaB = await page.textContent("#simtrade-meta");
        assert.ok(metaB.includes("当前显示的是"), "B: 提示含数据时点");
        assert.ok(metaB.includes("HTTP 404"), "B: 提示含失败原因");
        const posB = await page.textContent("#simtrade-positions");
        assert.ok(posB.includes("159059") && posB.includes("159103"), "B: 旧持仓保留不清屏");
        assert.ok(posB.includes("159915") === false, "B: 未混入新数据");
        checks += 4;

        // C. 恢复 → 数据刷新, 提示消失
        sim.main = "data2";
        await page.click("#refresh-button");
        await waitText(page, "#simtrade-positions", "159915", "C: 恢复后新持仓渲染");
        const metaC = await page.textContent("#simtrade-meta");
        assert.ok(!metaC.includes("上次拉取失败"), "C: 失败提示消失");
        checks += 2;
      } finally { await assertNoErrors(errors, "A/B/C"); await context.close(); }
    }

    // ---- 场景 D: 主站 404, R2 直链兜底成功 ----
    {
      const sim = { main: "404", r2: "data" };
      const { context, page, errors } = await freshPage(browser, sim);
      try {
        await waitText(page, "#simtrade-positions", "159059", "D: R2 兜底下持仓渲染");
        const metaD = await page.textContent("#simtrade-meta");
        assert.ok(!metaD.includes("上次拉取失败"), "D: 无失败提示(兜底腿成功)");
        assert.ok(metaD.includes("生成时间"), "D: meta 生成时间在位");
        checks += 3;
      } finally { await assertNoErrors(errors, "D"); await context.close(); }
    }

    // ---- 场景 E: 首次 404 且无历史数据(改前行为保留) ----
    {
      const sim = { main: "404", r2: "404" };
      const { context, page, errors } = await freshPage(browser, sim);
      try {
        await waitText(page, "#simtrade-meta", "账本运行中，暂无记录", "E: 暂无记录文案");
        const metaE = await page.textContent("#simtrade-meta");
        assert.ok(metaE.includes("数据尚未生成"), "E: 404 语义保留");
        const posE = await page.textContent("#simtrade-positions");
        assert.ok(!posE.includes("159059"), "E: 无持仓数据残留");
        checks += 3;
      } finally { await assertNoErrors(errors, "E"); await context.close(); }
    }

    console.log("PASS simhold_transient_fix_20261229: " + checks + " 项断言全过 (A 基线/B 瞬态保留/C 恢复/D R2兜底/E 首次404)");
  } finally {
    await browser.close();
  }
})().catch(e => { console.error("FAIL simhold_transient_fix_20261229:", e && e.stack || e); process.exit(1); });
