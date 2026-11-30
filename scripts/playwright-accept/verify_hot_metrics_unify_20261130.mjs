#!/usr/bin/env node
/**
 * verify_hot_metrics_unify_20261130.mjs — HOT 档数字统一 + 单一数据源 页面实测(2026-11-30)
 *
 * 任务书 /tmp/task-hot-unify-20261130.md 证据用例 4 + 刷新/降级两条边界:
 *   ① 模式下拉选 a9: hover 文案含 101,467 与 +7,494;选 b9 含 -13,633
 *   ② 组成对比卡 A/B(HOT): 卡头 hover 文案与卡底 perf 行,数字与①逐位一致(同一 JSON)
 *   ③ 指标 JSON 晚到: 先降级成无数字文案, 到达后自动回填(不刷新页面)
 *   ④ 指标 JSON 加载失败: 降级为无数字文案, 页面无 pageerror/console.error(不白屏)
 *
 * 用法(须先 build_min, 且本机有 static-site/data 数据):
 *   ln -sfn /Users/linhuichen/code/trade/static-site/data static-site/data
 *   python3 -m http.server 8123 -d static-site &
 *   cd scripts/playwright-accept && node verify_hot_metrics_unify_20261130.mjs http://localhost:8123
 */
import { chromium } from 'playwright';
import { pickFadeMode } from './fade_mode_dd_helper.mjs';

const BASE = process.argv[2] || 'http://localhost:8123';
let pass = 0, fail = 0;
function ok(tag, cond, detail) {
  if (cond) pass++; else fail++;
  console.log(`${cond ? 'PASS' : 'FAIL'}  ${tag}${detail ? '  (' + detail + ')' : ''}`);
}
const has = (s, n) => String(s || '').indexOf(n) >= 0;
async function dismissRuleModal(page) {
  const kill = () => page.evaluate(() => {
    const intro = document.querySelector('.onboarding-modal:not(.hidden)');
    if (intro) {
      const skip = intro.querySelector('.onboarding-skip');
      if (skip) skip.click(); else intro.classList.add('hidden');
    }
    // 规则/引导弹窗: 点遮罩走各弹窗自己的关闭 handler, 再兜底整层隐藏 + 遮罩不吃点击
    document.querySelectorAll('.rule-modal-overlay').forEach((o) => {
      if (o.getBoundingClientRect().width > 0) {
        try { o.click(); } catch (e) {}
      }
      o.style.pointerEvents = 'none';
    });
    document.querySelectorAll('.rule-modal, .onboarding-modal').forEach((m) => {
      if (!m.classList.contains('hidden') && !m.querySelector('input,textarea,select,button:not(.rule-modal-close):not(.onboarding-skip)')) {
        m.classList.add('hidden');
      }
    });
    // 数据到达后可能再弹引导: 常驻轻量清理, 防点击被遮罩吞掉
    if (!window.__hotTestKillModalTimer) {
      window.__hotTestKillModalTimer = setInterval(() => {
        document.querySelectorAll('.rule-modal-overlay').forEach((o) => { o.style.pointerEvents = 'none'; });
        document.querySelectorAll('.rule-modal:not(.hidden), .onboarding-modal:not(.hidden)').forEach((m) => {
          if (!m.querySelector('input,textarea,select')) m.classList.add('hidden');
        });
      }, 300);
    }
  });
  await kill();
  await page.waitForTimeout(500);
  // 首屏数据到达后可能再弹一次, 再过一轮
  await kill();
  await page.waitForTimeout(300);
}
function hotTitle(page, selId) {
  return page.evaluate((id) => {
    const s = document.getElementById(id);
    const w = s && s.closest('.tds-fade-mode-dd');
    const b = w && w.querySelector('.tds-fade-mode-cur-hot .hot-tier-badge');
    return b ? (b.getAttribute('title') || '') : null;
  }, selId);
}

(async () => {
  const browser = await chromium.launch();
  const errors = [];
  // allowRe: 本用例「故意制造的数据加载失败」允许的 console.error(其它错误一律记)
  const track = (p, tag, allowRe) => {
    p.on('pageerror', (e) => errors.push(tag + ' pageerror: ' + e.message));
    p.on('console', (m) => {
      if (m.type() !== 'error') return;
      const t = m.text();
      if (/Failed to load resource|net::ERR|Failed to fetch/i.test(t)) return;
      if (allowRe && allowRe.test(t)) return;
      errors.push(tag + ' console: ' + t);
    });
  };
  const ALLOW_HOT_JSON = /hot-tier-metrics\.json|fetchJSON/i;

  // ── ③ 晚到回填: 先扣住 JSON 请求, 断言降级文案, 再放行断言回填 ──
  try {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 2400 } });
    const page = await ctx.newPage();
    track(page, 'late', ALLOW_HOT_JSON);
    let release;
    const gate = new Promise((r) => { release = r; });
    await page.route('**/hot-tier-metrics.json', async (route) => {
      await gate;
      await route.continue();
    });
    await page.goto(BASE + '/index.html', { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForSelector('#sig-home-fade-mode-sel', { timeout: 90000 });
    await page.waitForTimeout(1200);
    await dismissRuleModal(page);
    await pickFadeMode(page, 'sig-home-fade-mode-sel', 'a9');
    const early = await hotTitle(page, 'sig-home-fade-mode-sel');
    ok('③JSON 未到达时 a9 HOT 文案降级为无数字版', early && !has(early, '101,467') && !has(early, '7,494'), 'title=' + early);
    release();
    const filled = await page.waitForFunction((id) => {
      const s = document.getElementById(id);
      const w = s && s.closest('.tds-fade-mode-dd');
      const b = w && w.querySelector('.tds-fade-mode-cur-hot .hot-tier-badge');
      const t = b ? (b.getAttribute('title') || '') : '';
      return (t.indexOf('101,467') >= 0 && t.indexOf('+7,494') >= 0) ? t : false;
    }, 'sig-home-fade-mode-sel', { timeout: 20000 }).then((h) => h.jsonValue()).catch(() => null);
    ok('③JSON 到达后回填 a9 数字(无需刷新)', !!filled && has(filled, '101,467') && has(filled, '+7,494'), 'title=' + filled);
    await ctx.close();
  } catch (e) {
    fail++;
    console.log('FAIL  ③晚到回填用例异常  (' + String(e.message).slice(0, 200) + ')');
  }

  // ── ①② 正常加载: 下拉 a9/b9 与对比卡 A/B 逐位一致 ──
  try {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 2400 } });
    const page = await ctx.newPage();
    track(page, 'main');
    let jsonStatus = null, jsonCt = null;
    page.on('response', (r) => { if (/hot-tier-metrics\.json/.test(r.url())) { jsonStatus = r.status(); jsonCt = r.headers()['content-type'] || ''; } });
    await page.goto(BASE + '/index.html#lab?sub=sigkelly', { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForSelector('#lab-kelly-fade-mode-sel', { timeout: 90000 });
    await page.waitForFunction(() => !!(window._HOT_TIER_METRICS && window._HOT_TIER_METRICS.tiers), null, { timeout: 30000 });
    await page.waitForTimeout(800);
    await dismissRuleModal(page);

    const m = await page.evaluate(() => window._HOT_TIER_METRICS);
    ok('①单一数据源 JSON 200 + application/json', jsonStatus === 200 && /json/.test(jsonCt), `status=${jsonStatus} ct=${jsonCt}`);
    ok('①JSON 值 = 拍板口径(a9 101,467/+7,494; b9 -13,633)',
      m.tiers.a9.net_profit === 101467 && m.tiers.a9.y1 === 7494 && m.tiers.b9.max_dd === -13633,
      JSON.stringify({ a9: [m.tiers.a9.net_profit, m.tiers.a9.y1], b9: m.tiers.b9.max_dd }));

    await pickFadeMode(page, 'lab-kelly-fade-mode-sel', 'a9');
    await page.waitForTimeout(400);
    const a9Title = await hotTitle(page, 'lab-kelly-fade-mode-sel');
    ok('①下拉 a9 hover 含 101,467 与 +7,494', has(a9Title, '101,467') && has(a9Title, '+7,494'), 'title=' + a9Title);
    await pickFadeMode(page, 'lab-kelly-fade-mode-sel', 'b9');
    await page.waitForTimeout(400);
    const b9Title = await hotTitle(page, 'lab-kelly-fade-mode-sel');
    ok('①下拉 b9 hover 含 -13,633', has(b9Title, '-13,633'), 'title=' + b9Title);
    ok('①下拉 b9 不含 a9 口径数字(两档不串)', !has(b9Title, '101,467') && !has(b9Title, '+7,494'), 'title=' + b9Title);
    await pickFadeMode(page, 'lab-kelly-fade-mode-sel', 's06');
    await page.waitForTimeout(300);

    const cards = await page.evaluate(() => {
      const out = {};
      document.querySelectorAll('.lab-sigkelly-mode-card').forEach((c) => {
        const name = ((c.querySelector('.lab-sigkelly-mode-card-name') || {}).textContent || '').trim();
        const hot = c.querySelector('.lab-sigkelly-mode-card-head .hot-tier-badge');
        const perf = ((c.querySelector('.lab-sigkelly-mode-perf') || {}).textContent || '').trim();
        out[name] = { hotTitle: hot ? (hot.getAttribute('title') || '') : null, perf };
      });
      return out;
    });
    const A = cards['A进攻王(on9)'], B = cards['B均衡卡(on9)'];
    ok('②对比卡 A 卡头 hover 含 101,467 与 +7,494', !!A && has(A.hotTitle, '101,467') && has(A.hotTitle, '+7,494'), A ? A.hotTitle : 'missing card');
    ok('②对比卡 A perf 行含 101,467 与 +7,494', !!A && has(A.perf, '101,467') && has(A.perf, '+7,494'), A ? A.perf : '');
    ok('②对比卡 B 卡头 hover 含 -13,633', !!B && has(B.hotTitle, '-13,633'), B ? B.hotTitle : 'missing card');
    ok('②对比卡 B perf 行含 -13,633', !!B && has(B.perf, '-13,633'), B ? B.perf : '');
    ok('②对比卡 A 与下拉 a9 同数(101,467/+7,494 两处逐位一致)', !!A && has(a9Title, '101,467') && has(A.hotTitle, '101,467') && has(a9Title, '+7,494') && has(A.hotTitle, '+7,494'));
    ok('②对比卡 A perf 不含旧口径 119,110/26,630', !!A && !has(A.perf, '119,110') && !has(A.perf, '26,630'), A ? A.perf : '');
    ok('②对比卡 B perf 不含旧口径 12,408', !!B && !has(B.perf, '12,408'), B ? B.perf : '');

    // ③b 回填钩子: 指标晚于对比卡渲染时, _hotTierRefreshLab 能就地重建(不刷新页面)
    const readAPerf = () => page.evaluate(() => {
      const c = Array.prototype.find.call(document.querySelectorAll('.lab-sigkelly-mode-card'), (x) => /A进攻王/.test(((x.querySelector('.lab-sigkelly-mode-card-name') || {}).textContent || '')));
      return c ? ((c.querySelector('.lab-sigkelly-mode-perf') || {}).textContent || '').trim() : null;
    });
    await page.evaluate(() => { window.__hotM = window._HOT_TIER_METRICS; window._HOT_TIER_METRICS = null; if (window._hotTierRefreshLab) window._hotTierRefreshLab(); });
    const perfDegraded = await readAPerf();
    ok('③b指标清空后对比卡降级为「加载中」', !!perfDegraded && has(perfDegraded, '加载中') && !has(perfDegraded, '101,467'), 'perf=' + perfDegraded);
    await page.evaluate(() => { window._HOT_TIER_METRICS = window.__hotM; if (window._hotTierRefreshLab) window._hotTierRefreshLab(); });
    const perfBack = await readAPerf();
    ok('③b指标恢复后对比卡就地回填 101,467/+7,494', !!perfBack && has(perfBack, '101,467') && has(perfBack, '+7,494'), 'perf=' + perfBack);
    await ctx.close();
  } catch (e) {
    fail++;
    console.log('FAIL  ①②正常加载用例异常  (' + String(e.message).slice(0, 200) + ')');
  }

  // ── ④ 加载失败降级: 无数字文案, 不白屏 ──
  try {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 2400 } });
    const page = await ctx.newPage();
    track(page, 'fail', ALLOW_HOT_JSON);
    await page.route('**/hot-tier-metrics.json', (route) => route.abort());
    await page.goto(BASE + '/index.html', { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForSelector('#sig-home-fade-mode-sel', { timeout: 90000 });
    await page.waitForTimeout(1500);
    await dismissRuleModal(page);
    await pickFadeMode(page, 'sig-home-fade-mode-sel', 'a9');
    const t = await hotTitle(page, 'sig-home-fade-mode-sel');
    ok('④JSON 失败时 HOT 文案降级为无数字版(不白屏)', !!t && !has(t, '101,467') && !has(t, '+7,494'), 'title=' + t);
    const alive = await page.evaluate(() => !!document.querySelector('#sig-home-fade-mode-sel'));
    ok('④JSON 失败时页面仍可用(下拉在)', alive);
    await ctx.close();
  } catch (e) {
    fail++;
    console.log('FAIL  ④降级用例异常  (' + String(e.message).slice(0, 200) + ')');
  }

  ok('全程无 pageerror/console.error', errors.length === 0, errors.slice(0, 3).join(' | ').slice(0, 400));
  await browser.close();
  console.log(`\nSUMMARY: PASS=${pass} FAIL=${fail}`);
  process.exit(fail === 0 ? 0 : 1);
})();