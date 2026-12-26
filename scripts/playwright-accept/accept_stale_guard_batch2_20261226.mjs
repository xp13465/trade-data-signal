#!/usr/bin/env node
/**
 * #442 前端同模式陈旧护栏二批验收(2026-12-26)
 *
 * 被测行为(全部复用 #439 的判定与样式, 阈值单一事实源 common.js _TDS_STALE_DAYS):
 *   ① 场内ETF评分(etf_score_list_{buy,sell,hold}.json): 数据日期距今 >13 天 → 列表顶部红条 + 工具栏日期红字
 *      (app.js 基金评分 tab + 详情弹窗长历史; lab.js 策略实验 > AI评分 三清单上方红条 + 各日期旁红字)
 *   ② 公募基金报告期(public_fund_*.json summary.report_date): >120 天 → 公募 tab 红条 + 首页卡/信号弹窗红字
 *   ③ ETF 走势图(etf/{code}-all.json 末日): >12 天 → 走势弹窗顶部红条(模拟交易 pin / 凯利 pin / 实操步骤 三消费者共用)
 *   ④ 凯利快照索引(signal_kelly_snapshots/index.json 最新 d): >2 天 → 演进弹窗顶部红条
 * 每处证据用例: 陈旧→警示 / 边界值(等于阈值)→不警示 / 新鲜→不警示 / 日期缺失→不警示不崩溃。
 * 另含四皮肤(浅色/dark/redgold/morandi)警示文字对比度 ≥4.5:1(沿用 #439 H 断言口径)。
 *
 * 用法(需先起本地静态站; 脚本用工作区源顶替 *.min.* 免先 build_min):
 *   cd <repo> && python3 -m http.server 8124 -d static-site
 *   node scripts/playwright-accept/accept_stale_guard_batch2_20261226.mjs [http://127.0.0.1:8124]
 */
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";
import zlib from "node:zlib";
import { fileURLToPath } from "node:url";

const BASE = process.argv[2] || process.env.BASE || "http://127.0.0.1:8124";
const HERE = path.dirname(fileURLToPath(import.meta.url));
const STATIC_DIR = path.resolve(HERE, "..", "..", "static-site");

const results = [];
function log(...a) { console.log(a.join(" ")); }
function assert(name, cond, extra) {
  results.push({ name, pass: !!cond, extra: extra || "" });
  log((cond ? "PASS " : "FAIL ") + name + (cond ? "" : "  <- " + (extra || "")));
}
function ymd(offsetDays) {
  const d = new Date();
  d.setDate(d.getDate() - offsetDays);
  const p = (n) => String(n).padStart(2, "0");
  return "" + d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate());
}
const dash = (s) => (s && s.length === 8 ? s.slice(0, 4) + "-" + s.slice(4, 6) + "-" + s.slice(6, 8) : (s || ""));

// 对比度: 元素文字色 vs 有效背景(自身半透明底逐层合成到首个不透明祖先), 同 #439 F1 断言
async function measureContrast(page, selector) {
  return page.evaluate((sel) => {
    const parse = (s) => {
      const m = s.match(/rgba?\(([^)]+)\)/);
      if (!m) return { r: 0, g: 0, b: 0, a: 0 };
      const p = m[1].split(",").map(Number);
      return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
    };
    const lin = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    const lum = (c) => 0.2126 * lin(c.r) + 0.7152 * lin(c.g) + 0.0722 * lin(c.b);
    const effBg = (el) => {
      const layers = [];
      let base = { r: 255, g: 255, b: 255 };
      let n = el;
      while (n) {
        const c = parse(getComputedStyle(n).backgroundColor);
        if (c.a > 0.001) {
          if (c.a >= 0.999) { base = c; break; }
          layers.push(c);
        }
        n = n.parentElement;
      }
      let out = base;
      for (let i = layers.length - 1; i >= 0; i--) {
        const c = layers[i];
        out = { r: c.r * c.a + out.r * (1 - c.a), g: c.g * c.a + out.g * (1 - c.a), b: c.b * c.a + out.b * (1 - c.a) };
      }
      return out;
    };
    const el = document.querySelector(sel);
    if (!el) return null;
    const fg = parse(getComputedStyle(el).color);
    const bg = effBg(el);
    const l1 = lum(fg), l2 = lum(bg);
    return {
      ratio: (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05),
      fg: getComputedStyle(el).color,
      bg: "rgb(" + Math.round(bg.r) + ", " + Math.round(bg.g) + ", " + Math.round(bg.b) + ")",
    };
  }, selector);
}
const THEMES = [{ id: "", name: "浅色" }, { id: "dark", name: "深色" }, { id: "redgold", name: "红金" }, { id: "morandi", name: "莫兰迪" }];
async function contrastAll(page, caseId, selectors) {
  for (const th of THEMES) {
    await page.evaluate((t) => {
      if (t) document.documentElement.setAttribute("data-theme", t);
      else document.documentElement.removeAttribute("data-theme");
    }, th.id);
    await page.waitForTimeout(80);
    for (const sel of selectors) {
      const r = await measureContrast(page, sel);
      log("   " + th.name + " " + sel + ": " + (r ? r.ratio.toFixed(2) : "missing"));
      assert(caseId + " | " + th.name + " " + sel + " 对比度≥4.5", !!r && r.ratio >= 4.5,
        r ? r.ratio.toFixed(2) + " fg=" + r.fg + " bg=" + r.bg : "missing");
    }
  }
  await page.evaluate(() => document.documentElement.removeAttribute("data-theme"));
}

async function serveWorking(route, file, contentType) {
  const buf = fs.readFileSync(file);
  const isGz = route.request().url().includes(".gz");
  await route.fulfill({
    status: 200,
    headers: { "content-type": isGz ? "application/gzip" : contentType },
    body: isGz ? zlib.gzipSync(buf) : buf,
  });
}

// 场内ETF评分桩(1 买 1 卖; date 传 "" = 缺失)
const ETFS_ROW = {
  etf_code: "510300", name: "沪深300ETF", score: 72.5, hands: 3, amt_pct: 66,
  high_alert: 42, low_alert: 71, is_national_team: true, reason_summary: "验收桩",
  sell_signal: "高位预警", ohlc: [[ymd(30), 4.0, 4.1, 3.9, 4.0], [ymd(1), 4.1, 4.2, 4.0, 4.1]],
  dims: {}, adapt: {}, dim_hits: {}, data_thresholds: {}, history_analogy: {}, confidence: 0.8,
  sell_action: { label: "减仓", pct: 20 },
};
const etfScoreStub = (date) => ({
  date, updated_at: date ? dash(date) + "T18:16:50" : "", source: "验收桩",
  universe_count: 1, full_market: false, buy_top: 50, sell_top: 50, fetch_count: 1, skip_count: 0,
  buy_count: 1, sell_count: 1, hold_count: 0,
  buy_list: [ETFS_ROW], sell_list: [ETFS_ROW], hold_list: [],
});
const pfSummaryStub = (reportDate) => ({
  report_date: reportDate || undefined,
  metrics: [], position_history: [], scale_change_history: [],
  fund_basic_count: 0, fund_holding_count: 0, fund_industry_count: 0, fund_asset_count: 0,
});
const ohlcStub = (lastDate) => {
  // lastDate="" = 模拟「末日日期缺失」: 所有 K 线日期为空(仍保留 2 根以过 length>=2 门槛)
  const rows = lastDate
    ? [[ymd(40), 4.0, 4.1, 3.9, 4.0], [lastDate, 4.05, 4.15, 4.0, 4.1]]
    : [["", 4.0, 4.1, 3.9, 4.0], ["", 4.05, 4.15, 4.0, 4.1]];
  return { code: "510300", name: "沪深300ETF", date: lastDate || "", ohlc: rows };
};
const kellyIdxStub = (lastD) => ({
  version: "1.0", updated_at: dash(lastD || "") + " 05:03",
  days: [
    { d: ymd(60), m: ymd(61), p: ymd(60), v: "1.0", modes: { G: { tr: 100, n: 1 } } },
    lastD
      ? { d: lastD, m: ymd(1), p: lastD, v: "1.0", modes: { G: { tr: 120, n: 2 } } }
      : { modes: { G: { tr: 120, n: 2 } } },
  ],
});

async function newCtx(browser, opts) {
  const ctx = await browser.newContext();
  const pageErrors = [];
  await ctx.route("**/api/auth/me", (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ logged_in: true, user: { name: "验收员" }, privileges: ["fund_score", "fund_screener"] }),
  }));
  // 工作区源顶替 min 产物(免 build_min 才能验)
  await ctx.route("**/app.min.js*", (route) => serveWorking(route, path.join(STATIC_DIR, "app.js"), "application/javascript"));
  await ctx.route("**/lab.min.js*", (route) => serveWorking(route, path.join(STATIC_DIR, "lab.js"), "application/javascript"));
  await ctx.route("**/common.min.js*", (route) => serveWorking(route, path.join(STATIC_DIR, "common.js"), "application/javascript"));
  await ctx.route("**/purpose-notes.min.js*", (route) => serveWorking(route, path.join(STATIC_DIR, "purpose-notes.js"), "application/javascript"));
  await ctx.route("**/style.min.css*", (route) => serveWorking(route, path.join(STATIC_DIR, "style.css"), "text/css"));
  await ctx.route("**/lab.min.css*", (route) => serveWorking(route, path.join(STATIC_DIR, "lab.css"), "text/css"));
  // 场内ETF评分三件
  for (const name of ["buy", "sell", "hold"]) {
    await ctx.route("**/r2/data/etf_score_list_" + name + ".json*", (route) => route.fulfill({
      status: 200, contentType: "application/json",
      body: JSON.stringify(etfScoreStub(opts.etfScoreDate)),
    }));
  }
  // 公募 6 件
  await ctx.route("**/r2/public_fund/public_fund_summary.json*", (route) => route.fulfill({
    status: 200, contentType: "application/json", body: JSON.stringify(pfSummaryStub(opts.pfReportDate)),
  }));
  for (const f of ["holdings", "industry", "position_backtest", "position_estimate"]) {
    await ctx.route("**/r2/public_fund/public_fund_" + f + ".json*", (route) => route.fulfill({ status: 200, contentType: "application/json", body: "{}" }));
  }
  await ctx.route("**/r2/index/hs300-all.json*", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(ohlcStub(ymd(0))) }));
  // ETF 走势三腿(R2 / ssd / 本地)
  const histBody = JSON.stringify(ohlcStub(opts.etfHistDate));
  await ctx.route("**/r2/etf/510300-all.json*", (route) => route.fulfill({ status: 200, contentType: "application/json", body: histBody }));
  await ctx.route("**/data/etf/510300-all.json*", (route) => route.fulfill({ status: 200, contentType: "application/json", body: histBody }));
  // 凯利快照索引(R2 / ssd / 本地)
  const kellyBody = JSON.stringify(kellyIdxStub(opts.kellyLastD));
  await ctx.route("**/signal_kelly_snapshots/index.json*", (route) => route.fulfill({ status: 200, contentType: "application/json", body: kellyBody }));
  return { ctx, pageErrors };
}

async function openFundEtf(page) {
  await page.goto(BASE + "/index.html", { waitUntil: "domcontentloaded" });
  await page.waitForFunction(() => window.__authState && window.__authState.logged_in === true, null, { timeout: 20000 });
  await page.evaluate(() => {
    const b = [...document.querySelectorAll('button[data-tab="fund"]')].find((x) => x.offsetParent !== null);
    if (b) b.click();
  });
  await page.waitForSelector("#etf-score-body .etf-score-row", { timeout: 25000 });
}
async function openLabAiscore(page) {
  await page.goto(BASE + "/index.html#lab?sub=aiscore", { waitUntil: "domcontentloaded" });
  await page.waitForSelector(".lab-aiscore-wrap .lab-aiscore-row", { timeout: 35000 });
}
async function loadLabOnOverview(page) {
  await page.goto(BASE + "/index.html", { waitUntil: "domcontentloaded" });
  await page.addScriptTag({ path: path.join(STATIC_DIR, "lab.js") });
  await page.waitForFunction(() => typeof window._labKellyEvoOpen === "function" && typeof window._atOpenEtfChart === "function", null, { timeout: 20000 });
}

const browser = await chromium.launch();

// ========== ① 场内ETF评分(app.js 基金评分 tab) ==========
{
  const CASES = [
    { id: "ETF评分 A 陈旧(date=14天前) → 红条+工具栏红字", off: 14, warn: true, contrast: true },
    { id: "ETF评分 B 边界(date=13天前=阈值) → 不警示", off: 13, warn: false },
    { id: "ETF评分 C 新鲜(date=今天) → 不警示", off: 0, warn: false },
    { id: "ETF评分 D date 缺失 → 不警示不崩溃", off: null, warn: false },
  ];
  for (const c of CASES) {
    log("\n===== " + c.id + " =====");
    const { ctx, pageErrors } = await newCtx(browser, { etfScoreDate: c.off == null ? "" : ymd(c.off) });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => pageErrors.push(String(e)));
    try {
      await openFundEtf(page);
      const bannerN = await page.locator("#etf-score-body .fund-score-stale-banner").count();
      const tagN = await page.locator(".etf-score-updated .fund-score-stale").count();
      const rowN = await page.locator("#etf-score-body .etf-score-row").count();
      if (c.warn) {
        assert(c.id + " | 列表顶部红条出现", bannerN === 1, "banner=" + bannerN);
        assert(c.id + " | 工具栏日期红字出现", tagN === 1, "tag=" + tagN);
        const txt = await page.locator("#etf-score-body .fund-score-stale-banner").first().textContent();
        assert(c.id + " | 文案含「评分数据已过期」", (txt || "").includes("评分数据已过期"), "txt=" + txt);
      } else {
        assert(c.id + " | 无红条", bannerN === 0, "banner=" + bannerN);
        assert(c.id + " | 无日期红字", tagN === 0, "tag=" + tagN);
      }
      assert(c.id + " | 列表正常渲染出数据行", rowN >= 1, "rows=" + rowN);
      if (c.warn) {
        // 重入: 切 side 筛选会重渲 body, 红条必须仍恰好 1 条(幂等不叠加)
        await page.evaluate(() => {
          const b = document.querySelector('.etf-side-chip[data-side="buy"]');
          if (b) b.click();
        });
        await page.waitForTimeout(300);
        assert(c.id + " | 筛选重渲后红条仍恰好 1 条", (await page.locator("#etf-score-body .fund-score-stale-banner").count()) === 1,
          "banner=" + (await page.locator("#etf-score-body .fund-score-stale-banner").count()));
      }
      if (c.contrast) await contrastAll(page, c.id, ["#etf-score-body .fund-score-stale-banner", ".etf-score-updated .fund-score-stale"]);
    } catch (e) {
      assert(c.id + " | 执行未抛异常", false, String(e && e.message ? e.message : e));
    }
    assert(c.id + " | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
    await ctx.close();
  }
}

// ========== ①b ETF 评分详情弹窗长历史(返修 F1: 评分列表新鲜 + 3月历史陈旧 → 弹窗红条) ==========
{
  const id = "ETF详情 F1 评分新鲜+3月历史陈旧 → 弹窗红条";
  log("\n===== " + id + " =====");
  const { ctx, pageErrors } = await newCtx(browser, { etfScoreDate: ymd(0), etfHistDate: ymd(13) });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => pageErrors.push(String(e)));
  try {
    await openFundEtf(page);
    assert(id + " | 前提: 列表本身新鲜无红条", (await page.locator("#etf-score-body .fund-score-stale-banner").count()) === 0,
      "list banner=" + (await page.locator("#etf-score-body .fund-score-stale-banner").count()));
    await page.locator('.etf-score-row-clickable[data-etf-code="510300"]').first().click();
    await page.waitForSelector(".etf-detail-content #etfTrendSection .etf-trend-lite", { timeout: 25000 });
    assert(id + " | 默认30日(评分自带 ohlc 新鲜)无红条",
      (await page.locator(".etf-detail-content #etfTrendSection .fund-score-stale-banner").count()) === 0,
      "30d banner=" + (await page.locator(".etf-detail-content #etfTrendSection .fund-score-stale-banner").count()));
    await page.click('#etfScoreDetailModal .lab-signal-period-btn[data-period="3m"]');
    await page.waitForSelector(".etf-detail-content #etfTrendSection .fund-score-stale-banner", { timeout: 25000 });
    const bannerN = await page.locator(".etf-detail-content #etfTrendSection .fund-score-stale-banner").count();
    assert(id + " | 3月长历史红条出现", bannerN === 1, "banner=" + bannerN);
    const txt = await page.locator(".etf-detail-content #etfTrendSection .fund-score-stale-banner").first().textContent();
    assert(id + " | 文案含「走势数据未更新」", (txt || "").includes("走势数据未更新"), "txt=" + txt);
    assert(id + " | 长历史走势图正常渲染", (await page.locator(".etf-detail-content #etfTrendSection .etf-trend-lite").count()) >= 1,
      "chart missing");
  } catch (e) {
    assert(id + " | 执行未抛异常", false, String(e && e.message ? e.message : e));
  }
  assert(id + " | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
  await ctx.close();
}

// ========== ② lab 策略实验 > AI评分(同一数据源另一展示页) ==========
{
  const CASES = [
    { id: "LabAI评分 A 陈旧(14天前) → 红条+日期红字", off: 14, warn: true, contrast: true },
    { id: "LabAI评分 B 边界(13天前) → 不警示", off: 13, warn: false },
    { id: "LabAI评分 C 新鲜(今天) → 不警示", off: 0, warn: false },
    { id: "LabAI评分 D date 缺失 → 不警示不崩溃", off: null, warn: false },
  ];
  for (const c of CASES) {
    log("\n===== " + c.id + " =====");
    const { ctx, pageErrors } = await newCtx(browser, { etfScoreDate: c.off == null ? "" : ymd(c.off) });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => pageErrors.push(String(e)));
    try {
      await openLabAiscore(page);
      const bannerN = await page.locator(".lab-aiscore-wrap .fund-score-stale-banner").count();
      const tagN = await page.locator(".lab-aiscore-section-title .fund-score-stale").count();
      const rowN = await page.locator(".lab-aiscore-row").count();
      if (c.warn) {
        assert(c.id + " | 三清单上方红条出现", bannerN === 1, "banner=" + bannerN);
        assert(c.id + " | 买清单日期旁红字出现", tagN >= 1, "tag=" + tagN);
      } else {
        assert(c.id + " | 无红条", bannerN === 0, "banner=" + bannerN);
        assert(c.id + " | 无日期红字", tagN === 0, "tag=" + tagN);
      }
      assert(c.id + " | AI评分清单正常渲染", rowN >= 1, "rows=" + rowN);
      // D3: lab 红字/红条选择器固化进对比度探针
      if (c.contrast) await contrastAll(page, c.id, [".lab-aiscore-wrap .fund-score-stale-banner", ".lab-aiscore-section-title .fund-score-stale"]);
    } catch (e) {
      assert(c.id + " | 执行未抛异常", false, String(e && e.message ? e.message : e));
    }
    assert(c.id + " | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
    await ctx.close();
  }
}

// ========== ③ 公募基金报告期 ==========
{
  const CASES = [
    { id: "公募 A 报告期 121 天前 → 红条", off: 121, warn: true, contrast: true },
    { id: "公募 B 边界 120 天前(=阈值) → 不警示", off: 120, warn: false },
    { id: "公募 C 线上正常态 87 天前(Q3) → 不警示", off: 87, warn: false },
    { id: "公募 D report_date 缺失 → 不警示不崩溃", off: null, warn: false },
  ];
  for (const c of CASES) {
    log("\n===== " + c.id + " =====");
    const { ctx, pageErrors } = await newCtx(browser, { pfReportDate: c.off == null ? "" : ymd(c.off) });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => pageErrors.push(String(e)));
    try {
      await page.goto(BASE + "/index.html", { waitUntil: "domcontentloaded" });
      await page.evaluate(() => {
        const b = [...document.querySelectorAll('button[data-tab="sentiment"]')].find((x) => x.offsetParent !== null);
        if (b) b.click();
      });
      await page.waitForSelector('button[data-subtab="public-fund"]', { timeout: 25000 });
      await page.click('button[data-subtab="public-fund"]');
      await page.waitForSelector(".pf-banner", { timeout: 35000 });
      const bannerN = await page.locator(".fund-score-stale-banner").count();
      const baseTxt = (await page.locator(".pf-banner").first().textContent()) || "";
      if (c.warn) {
        assert(c.id + " | 报告期超期红条出现", bannerN >= 1, "banner=" + bannerN);
        assert(c.id + " | 原文「截止」banner 仍在", baseTxt.includes("本数据截止"), "txt=" + baseTxt);
        const txt = await page.locator(".fund-score-stale-banner").first().textContent();
        assert(c.id + " | 文案含「报告期已长期未更新」", (txt || "").includes("报告期已长期未更新"), "txt=" + txt);
        if (c.contrast) await contrastAll(page, c.id, [".fund-score-stale-banner"]);
      } else {
        assert(c.id + " | 无报告期红条", bannerN === 0, "banner=" + bannerN);
      }
    } catch (e) {
      assert(c.id + " | 执行未抛异常", false, String(e && e.message ? e.message : e));
    }
    assert(c.id + " | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
    await ctx.close();
  }
}

// ========== ④ ETF 走势图(app.js 模拟交易 pin 弹窗) ==========
{
  const CASES = [
    { id: "走势 A 末日 13 天前 → 红条", off: 13, warn: true, contrast: true },
    { id: "走势 B 边界 12 天前(=阈值) → 不警示", off: 12, warn: false },
    { id: "走势 C 末日今天 → 不警示", off: 0, warn: false },
    { id: "走势 D 末日缺失 → 不警示不崩溃", off: null, warn: false },
  ];
  for (const c of CASES) {
    log("\n===== " + c.id + " =====");
    const { ctx, pageErrors } = await newCtx(browser, { etfHistDate: c.off == null ? "" : ymd(c.off) });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => pageErrors.push(String(e)));
    try {
      await page.goto(BASE + "/index.html", { waitUntil: "domcontentloaded" });
      await page.waitForFunction(() => typeof window._openSimEtfTrendPinModal === "function", null, { timeout: 20000 });
      await page.evaluate(async () => {
        await _openSimEtfTrendPinModal("510300", "沪深300ETF",
          [{ date: "20261218", kind: "buy", price: 4.0, t: null }], null, null);
      });
      await page.waitForSelector("#sim-etf-pin-overlay .lab-etf-pin-body .etf-trend-lite, #sim-etf-pin-overlay .lab-etf-pin-body .lab-custom-error", { timeout: 20000 });
      const bannerN = await page.locator("#sim-etf-pin-overlay .fund-score-stale-banner").count();
      if (c.warn) {
        assert(c.id + " | 弹窗顶部红条出现", bannerN === 1, "banner=" + bannerN);
        const txt = await page.locator("#sim-etf-pin-overlay .fund-score-stale-banner").first().textContent();
        assert(c.id + " | 文案含「走势数据未更新」", (txt || "").includes("走势数据未更新"), "txt=" + txt);
      } else {
        assert(c.id + " | 无红条", bannerN === 0, "banner=" + bannerN);
      }
      const chartN = await page.locator("#sim-etf-pin-overlay .etf-trend-lite").count();
      assert(c.id + " | 走势图正常渲染", chartN >= 1, "chart=" + chartN);
      // D3: 走势红条选择器固化进对比度探针
      if (c.contrast) await contrastAll(page, c.id, ["#sim-etf-pin-overlay .fund-score-stale-banner"]);
    } catch (e) {
      assert(c.id + " | 执行未抛异常", false, String(e && e.message ? e.message : e));
    }
    assert(c.id + " | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
    await ctx.close();
  }
}

// ========== ⑤ 凯利快照索引 + lab 两个走势消费者(共用同一 helper) ==========
{
  const CASES = [
    { id: "凯利快照 A 最新 d=3天前 → 红条", off: 3, warn: true, contrast: true },
    { id: "凯利快照 B 边界 d=2天前(=阈值) → 不警示", off: 2, warn: false },
    { id: "凯利快照 C d=今天 → 不警示", off: 0, warn: false },
    { id: "凯利快照 D d 缺失 → 不警示不崩溃", off: null, warn: false },
  ];
  for (const c of CASES) {
    log("\n===== " + c.id + " =====");
    const { ctx, pageErrors } = await newCtx(browser, { kellyLastD: c.off == null ? "" : ymd(c.off), etfHistDate: ymd(13) });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => pageErrors.push(String(e)));
    try {
      await loadLabOnOverview(page);
      await page.evaluate(() => { _labKellyEvoOpen(); });
      await page.waitForSelector("#labKellyEvoOverlay .lab-kelly-evo-body", { timeout: 25000 });
      const bannerN = await page.locator("#labKellyEvoOverlay .fund-score-stale-banner").count();
      if (c.warn) {
        assert(c.id + " | 演进弹窗顶部红条出现", bannerN === 1, "banner=" + bannerN);
        const txt = await page.locator("#labKellyEvoOverlay .fund-score-stale-banner").first().textContent();
        assert(c.id + " | 文案含「快照索引已停更」", (txt || "").includes("快照索引已停更"), "txt=" + txt);
      } else {
        assert(c.id + " | 无红条", bannerN === 0, "banner=" + bannerN);
      }
      assert(c.id + " | 演进弹窗正常渲染", (await page.locator("#labKellyEvoOverlay .lab-kelly-evo-meta").count()) === 1, "meta missing");
      // D3: 凯利红条选择器固化进对比度探针
      if (c.contrast) await contrastAll(page, c.id, ["#labKellyEvoOverlay .fund-score-stale-banner"]);
    } catch (e) {
      assert(c.id + " | 执行未抛异常", false, String(e && e.message ? e.message : e));
    }
    assert(c.id + " | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
    await ctx.close();
  }

  // lab 实操步骤走势弹窗(_atOpenEtfChart): 与 app.js pin 弹窗共用 _etfTrendStaleBannerHTML, 验陈旧→警示
  log("\n===== 走势 E lab 实操步骤弹窗(末日13天前) → 红条 =====");
  const { ctx, pageErrors } = await newCtx(browser, { etfHistDate: ymd(13) });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => pageErrors.push(String(e)));
  try {
    await loadLabOnOverview(page);
    await page.evaluate(async () => { await _atOpenEtfChart("510300", "沪深300ETF"); });
    await page.waitForSelector("#lab-autotrade-etf-overlay .etf-trend-lite", { timeout: 20000 });
    const bannerN = await page.locator("#lab-autotrade-etf-overlay .fund-score-stale-banner").count();
    assert("走势 E | lab 实操步骤弹窗红条出现", bannerN === 1, "banner=" + bannerN);
  } catch (e) {
    assert("走势 E | 执行未抛异常", false, String(e && e.message ? e.message : e));
  }
  assert("走势 E | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
  await ctx.close();
}

// ========== ⑥ 公共 helper 输入域边界(common.js _staleDaysSince / _lastOhlcDate) ==========
{
  log("\n===== helper 边界 =====");
  const { ctx, pageErrors } = await newCtx(browser, {});
  const page = await ctx.newPage();
  page.on("pageerror", (e) => pageErrors.push(String(e)));
  try {
    await page.goto(BASE + "/index.html", { waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => typeof window._staleDaysSince === "function" && typeof window._lastOhlcDate === "function", null, { timeout: 20000 });
    const r = await page.evaluate(() => ({
      iso: window._staleDaysSince("2026-12-24T18:16:50"),
      compact: window._staleDaysSince("20261224"),
      overflow: window._staleDaysSince("20260231"),
      empty: window._staleDaysSince(""),
      nul: window._staleDaysSince(null),
      future: window._staleDaysSince("20990101"),
      lastEmpty: window._lastOhlcDate([]),
      lastBlank: window._lastOhlcDate([["", 1, 1, 1, 1], ["", 1, 1, 1, 1]]),
      lastMax: window._lastOhlcDate([["20261220", 1, 1, 1, 1], ["20261224", 1, 1, 1, 1], ["20261222", 1, 1, 1, 1]]),
    }));
    assert("helper | ISO 时间串与 YYYYMMDD 同日同值", r.iso === r.compact && r.iso != null, JSON.stringify(r));
    assert("helper | 溢出日期 20260231 → null", r.overflow === null, "overflow=" + r.overflow);
    assert("helper | 空串 / null → null", r.empty === null && r.nul === null, JSON.stringify(r));
    assert("helper | 未来日期 → 负天数(不触发警示)", r.future != null && r.future < 0, "future=" + r.future);
    assert("helper | 空/无日期 ohlc → 末日期空串(fail-safe)", r.lastEmpty === "" && r.lastBlank === "", JSON.stringify(r));
    assert("helper | ohlc 末日期取最大值(乱序也正确)", r.lastMax === "20261224", "lastMax=" + r.lastMax);
  } catch (e) {
    assert("helper | 执行未抛异常", false, String(e && e.message ? e.message : e));
  }
  assert("helper | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
  await ctx.close();
}

await browser.close();

const pass = results.filter((r) => r.pass).length;
const fail = results.length - pass;
log("\n===== 汇总: " + pass + " PASS / " + fail + " FAIL =====");
process.exit(fail ? 1 : 0);
