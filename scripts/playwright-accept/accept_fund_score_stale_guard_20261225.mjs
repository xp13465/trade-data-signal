#!/usr/bin/env node
/**
 * #439 前端兜底陈旧护栏验收(2026-12-25)
 *
 * 被测行为: 场外基金评分「兜底(static)」渲染时,数据日期距今 > 7 个自然日 → 页面显著红字
 *   「历史快照，非最新评分」; ≤7 天 / 日期缺失 / API 正常路径 均不得出现任何警示。
 *
 * 用法(需先起本地静态站, 端口可自定):
 *   cd <repo> && python3 -m http.server 8124 -d static-site
 *   node scripts/playwright-accept/accept_fund_score_stale_guard_20261225.mjs [http://127.0.0.1:8124]
 *
 * 实现要点:
 *   - 拦截 /api/auth/me 伪造已登录 + fund_score 特权(该 tab 本身是登录特权);
 *   - 拦截 /api/fund_score 制造失败 → 触发兜底链(API → R2 直链 → CF ./data);
 *   - 桩基金行 + 不同 date 驱动 6 个用例(含 >7/≤7 边界、缺失日期、API 正常路径、CF 第三级兜底);
 *   - 用工作区的 app.js / style.css / purpose-notes.js 应答 *.min.*(免先 build_min 才能验);
 *   - 断言 DOM: .fund-score-stale-banner / .fund-score-stale 的存在与文案;API 正常路径零兜底请求。
 */
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";
import zlib from "node:zlib";
import { fileURLToPath } from "node:url";

const BASE = process.argv[2] || process.env.BASE || "http://127.0.0.1:8124";
const HERE = path.dirname(fileURLToPath(import.meta.url));
const STATIC_DIR = path.resolve(HERE, "..", "..", "static-site");

const WARN_TEXT = "历史快照，非最新评分";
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

// #439 F1(对比度防复发): 元素文字色 vs 有效背景(自身半透明底逐层合成到首个不透明祖先) 的 WCAG 对比度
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

// 最小可用基金行(_renderFundScoreRow / 详情弹窗所需字段的子集, 缺失字段前端自行显 '-')
const ROW = {
  fund_code: "000001", fund_name: "验收测试基金", fund_type: "混合型",
  composite_score: 80, half_kelly_position: 0.2, final_suggestion: 0.15,
  sharpe: 1.1, manager_score: 70, star_rating: 4, score_drawdown: 60, score_stability: 65,
};
const topBody = (date) => ({ date, count: 1, method: "验收桩", data: [ROW] });
const apiBody = (date) => ({
  data: [ROW], total: 1, pages: 1, page: 1, date, method: "验收桩",
  type_counts: [{ type: "混合型", n: 1 }],
});
const etfStub = () => ({
  date: ymd(0), updated_at: ymd(0), source: "验收桩",
  buy_list: [], sell_list: [], buy_count: 0, sell_count: 0, hold_count: 0,
  universe_count: 0, full_market: false, buy_top: 50, sell_top: 50, fetch_count: 0, skip_count: 0,
});

async function serveWorking(route, file, contentType) {
  const buf = fs.readFileSync(file);
  const isGz = route.request().url().includes(".gz");
  await route.fulfill({
    status: 200,
    headers: { "content-type": isGz ? "application/gzip" : contentType },
    body: isGz ? zlib.gzipSync(buf) : buf,
  });
}

// 用例配置: r2/cf ∈ ok_<offset>|fail; api ∈ ok_<offset>|fail
const CASES = [
  { id: "A 兜底+R2桩 date=8天前 → 出警示", api: "fail", r2: "ok_8", cf: "ok_8", expectWarn: true, clickRow: true },
  { id: "B 兜底+R2桩 date=7天前(边界) → 不出警示", api: "fail", r2: "ok_7", cf: "ok_7", expectWarn: false },
  { id: "C 兜底+R2桩 date=今天 → 不出警示(不误伤)", api: "fail", r2: "ok_0", cf: "ok_0", expectWarn: false },
  { id: "D API 正常(date=今天) → 不出警示且零兜底请求", api: "ok_0", r2: "ok_8", cf: "ok_8", expectWarn: false, expectNoTopReq: true },
  { id: "E 兜底+date 缺失 → 不警示不崩溃", api: "fail", r2: "ok_none", cf: "ok_none", expectWarn: false },
  { id: "F 第三级兜底(CF ./data) date=8天前 → 出警示", api: "fail", r2: "fail", cf: "ok_8", expectWarn: true },
  // G(返修 F2): 筛选器降级后 工具栏/统计条/红字 三展示位一致(§22)
  { id: "G 筛选器降级 → 工具栏日期/红字与统计条一致", api: "ok_0", r2: "ok_8", cf: "ok_8", expectWarn: true, degradeProbe: true },
  // H(返修 F1): 四皮肤红条/红字对比度 ≥4.5:1
  { id: "H 四皮肤警示对比度 ≥4.5:1", api: "fail", r2: "ok_8", cf: "ok_8", expectWarn: true, contrastProbe: true },
];

const browser = await chromium.launch();
let failed = 0;
for (const c of CASES) {
  const ctx = await browser.newContext();
  const pageErrors = [];
  let topReqCount = 0;

  await ctx.route("**/api/auth/me", (route) => route.fulfill({
    status: 200, contentType: "application/json",
    body: JSON.stringify({ logged_in: true, user: { name: "验收员" }, privileges: ["fund_score", "fund_screener"] }),
  }));
  await ctx.route("**/api/fund_score*", (route) => {
    if (c.api.startsWith("ok_")) {
      const off = c.api === "ok_none" ? "" : ymd(parseInt(c.api.slice(3), 10));
      return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(apiBody(off)) });
    }
    return route.fulfill({ status: 500, contentType: "application/json", body: "{}" });
  });
  await ctx.route("**/api/fund_screener*", (route) => route.fulfill({ status: 500, contentType: "application/json", body: "{}" }));
  // 场内 ETF 评分(切 tab 时会先渲染): 给最小合法桩, 避免异步异常污染
  await ctx.route("**/r2/data/etf_score_list_buy.json*", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(etfStub()) }));
  await ctx.route("**/r2/data/etf_score_list_sell.json*", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(etfStub()) }));

  // 工作区源文件顶替 min 产物
  await ctx.route("**/app.min.js*", (route) => serveWorking(route, path.join(STATIC_DIR, "app.js"), "application/javascript"));
  await ctx.route("**/style.min.css*", (route) => serveWorking(route, path.join(STATIC_DIR, "style.css"), "text/css"));
  await ctx.route("**/purpose-notes.min.js*", (route) => serveWorking(route, path.join(STATIC_DIR, "purpose-notes.js"), "application/javascript"));
  await ctx.route("**/common.min.js*", (route) => serveWorking(route, path.join(STATIC_DIR, "common.js"), "application/javascript"));

  const fulfillTop = (spec) => (route) => {
    topReqCount++;
    if (spec === "fail") return route.abort();
    const off = spec === "ok_none" ? "" : ymd(parseInt(spec.slice(3), 10));
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(topBody(off)) });
  };
  // 第二级: R2 直链(含 fetchJSON 的 ssd 备份腿)
  await ctx.route("https://ss.fx8.store/r2/fund_score/fund_score_top.json*", fulfillTop(c.r2));
  await ctx.route("https://ssd.fx8.store/fund_score/fund_score_top.json*", fulfillTop(c.r2));
  // 第三级: CF ./data + 其 ssd 备份腿
  await ctx.route("**/data/fund_score_top.json*", fulfillTop(c.cf));

  const page = await ctx.newPage();
  page.on("pageerror", (e) => pageErrors.push(String(e)));

  log("\n===== " + c.id + " =====");
  try {
    await page.goto(BASE + "/index.html", { waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => window.__authState && window.__authState.logged_in === true, null, { timeout: 20000 });
    // 点「基金评分」主 tab(PC/H5 两个按钮, 取可见那个)
    await page.evaluate(() => {
      const b = [...document.querySelectorAll('button[data-tab="fund"]')].find((x) => x.offsetParent !== null);
      if (b) b.click();
    });
    await page.waitForSelector('button[data-subtab="offshore"]', { timeout: 20000 });
    await page.click('button[data-subtab="offshore"]');
    await page.waitForSelector("#fund-score-body .fund-score-row", { timeout: 20000 });

    // G: 先以 API 正常(date=今天)渲染(工具栏=today) → 触发筛选器请求 500 → 降级到陈旧兜底
    if (c.degradeProbe) {
      await page.evaluate(() => {
        _fundScreenerState.open = true;   // _fundScreenerStale 要求面板处于打开态才认响应
        _fundScreenerState.filters.nums = { composite_score: { min: "60" } };
        _fundScreenerApply();
      });
      await page.waitForFunction(() => !!document.querySelector(".fund-score-updated .fund-score-stale"), null, { timeout: 20000 });
      const oldDate = ymd(8);
      const barTxt = (await page.locator(".fund-score-updated").first().textContent()) || "";
      const statTxt = (await page.locator(".fund-score-stat").first().textContent()) || "";
      assert(c.id + " | 工具栏日期已同步为降级数据日期", barTxt.includes(oldDate), "bar=" + barTxt);
      assert(c.id + " | 统计条日期同为降级数据日期", statTxt.includes(oldDate), "stat=" + statTxt);
    }

    const bannerN = await page.locator(".fund-score-stale-banner").count();
    const tagN = await page.locator(".fund-score-updated .fund-score-stale").count();
    if (c.expectWarn) {
      assert(c.id + " | 列表顶部红条出现", bannerN === 1, "banner=" + bannerN);
      assert(c.id + " | 工具栏日期旁红字出现", tagN === 1, "tag=" + tagN);
      const txt = await page.locator(".fund-score-stale-banner").first().textContent();
      assert(c.id + " | 文案=历史快照，非最新评分", (txt || "").includes(WARN_TEXT), "txt=" + txt);
      const color = await page.locator(".fund-score-stale-banner").first().evaluate((el) => getComputedStyle(el).color);
      log("   提示: 红条 computed color = " + color);
    } else {
      assert(c.id + " | 无红条", bannerN === 0, "banner=" + bannerN);
      assert(c.id + " | 无日期红字", tagN === 0, "tag=" + tagN);
    }
    if (c.expectNoTopReq) {
      assert(c.id + " | API 正常路径零兜底请求", topReqCount === 0, "topReq=" + topReqCount);
    }
    // F1: 四皮肤对比度(正文 13/12px 加粗 → 阈值 4.5:1)
    if (c.contrastProbe) {
      const THEMES = [
        { id: "", name: "浅色" }, { id: "dark", name: "深色" },
        { id: "redgold", name: "红金" }, { id: "morandi", name: "莫兰迪" },
      ];
      for (const th of THEMES) {
        await page.evaluate((t) => {
          if (t) document.documentElement.setAttribute("data-theme", t);
          else document.documentElement.removeAttribute("data-theme");
        }, th.id);
        await page.waitForTimeout(80);
        const b = await measureContrast(page, ".fund-score-stale-banner");
        const g = await measureContrast(page, ".fund-score-updated .fund-score-stale");
        log("   " + th.name + ": 红条 " + (b ? b.ratio.toFixed(2) + " (" + b.fg + " on " + b.bg + ")" : "missing")
          + " / 红字 " + (g ? g.ratio.toFixed(2) : "missing"));
        assert(c.id + " | " + th.name + " 红条对比度≥4.5", !!b && b.ratio >= 4.5,
          b ? b.ratio.toFixed(2) + " fg=" + b.fg + " bg=" + b.bg : "banner missing");
        assert(c.id + " | " + th.name + " 日期红字对比度≥4.5", !!g && g.ratio >= 4.5,
          g ? g.ratio.toFixed(2) + " fg=" + g.fg + " bg=" + g.bg : "tag missing");
      }
      await page.evaluate(() => document.documentElement.removeAttribute("data-theme"));
    }
    if (c.clickRow) {
      await page.locator('.fund-score-row[data-fund-code="000001"]').first().click();
      await page.waitForSelector(".fund-detail-content", { timeout: 15000 });
      const modalTagN = await page.locator(".fund-detail-content .fund-score-stale").count();
      assert(c.id + " | 详情弹窗数据日期旁红字", modalTagN >= 1, "modalTag=" + modalTagN);
      await page.keyboard.press("Escape");
    }
    // 兜底/正常路径都必须真正渲染出行(证明不是「警示把页面弄空」)
    const rowN = await page.locator("#fund-score-body .fund-score-row").count();
    assert(c.id + " | 列表正常渲染出数据行", rowN >= 1, "rows=" + rowN);
  } catch (e) {
    assert(c.id + " | 执行未抛异常", false, String(e && e.message ? e.message : e));
  }
  if (pageErrors.length) log("   pageerror(" + pageErrors.length + "): " + pageErrors.slice(0, 3).join(" | "));
  assert(c.id + " | 无页面级 JS 异常", pageErrors.length === 0, pageErrors.slice(0, 3).join(" | "));
  await ctx.close();
}
await browser.close();

const pass = results.filter((r) => r.pass).length;
const fail = results.length - pass;
log("\n===== 汇总: " + pass + " PASS / " + fail + " FAIL =====");
failed = fail;
process.exit(failed ? 1 : 0);
