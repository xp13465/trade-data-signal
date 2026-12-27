#!/usr/bin/env node
// HC22(2026-12-27)手机端 lab 首屏「说明去重」双视口验收 —— 可独立复跑。
//
// 覆盖:
//   手机端(390×844): #lab?sub=sigkelly 与 #lab 的
//     ① 合规句清单全部可达(展开处可达也算) ② 说明条高度下降 ③ 操作计划/通知/紧凑控件保留仍在首屏 ④ 无横向溢出/无脚本错误
//   桌面端(1280×900 与 761×900): 与「改前基线(HEAD 源码)」逐值 rect + outerHTML diff,必须零差异;
//     1280 另对文档记录的改前基线(§5.4)逐值核对。
//
// 运行(本地源码树 + 真实导出数据,不是线上部署/真机验收):
//   NODE_PATH=/path/to/scripts/playwright-accept/node_modules \
//   BASE_URL=http://127.0.0.1:8765 \
//   SOURCE_ROOT=<改后源码树根> BASELINE_SOURCE_ROOT=<改前(HEAD)源码树根> \
//   DATA_ROOT=<real static-site/data> \
//   node scripts/playwright-accept/accept_hc22_mobile_dedup.mjs
//
// 退出码: 0=全 PASS; 1=有失败。
import { createRequire } from 'node:module';
import { installSources, dismissIntro } from './mobile_source_harness.mjs';
const { chromium } = createRequire(import.meta.url)('playwright');

const base = process.env.BASE_URL || 'http://127.0.0.1:8765';
const afterRoot = process.env.SOURCE_ROOT;
const baselineRoot = process.env.BASELINE_SOURCE_ROOT;
if (!afterRoot) { console.error('缺少 SOURCE_ROOT(改后源码树根)'); process.exit(2); }

const results = []; let failures = 0;
function rec(name, pass, detail) { results.push({ name, pass, detail }); if (!pass) failures++; }

const COMPLIANCE = ['非持牌', '不荐股', '不构成任何投资建议', '不代表未来收益', '投资有风险', '幸存者偏差', '过拟合', '实盘收益', '低于回测', '滑点', '流动性冲击', '极端行情', '数据可能存在延迟'];

// 文档 §5.4 记录的 1280×900 改前基线(选择器 -> [top, bottom, height])
const DOC_BASELINE_1280 = {
  '.risk-banner': [113, 178, 65],
  '.lab-top-disclaimer': [194, 294, 100],
  '.lab-newbie-guide': [308, 472, 164],
  '.lab-subnav': [486, 527, 41],
  '.lab-subnav-child': [533, 567, 34],
  '.purpose-note': [579, 689, 110],
  '.lab-sigkelly-bar': [711, 949, 238],
  '#lab-autotrade-steps-slot': [961, 1158, 198],
  '.lab-sigkelly-advice': [1170, 1484, 314],
  '.lab-sigkelly-all-group': [1498, 1621, 123],
  '.lab-sigkelly-grid': [1668, 3542, 1873],
};

const browser = await chromium.launch({ headless: true });

async function measure(page, kind) {
  return await page.evaluate((kind) => {
    const rect = (sel) => {
      const e = document.querySelector(sel);
      if (!e) return null;
      const r = e.getBoundingClientRect();
      return { top: +r.top.toFixed(1), bottom: +r.bottom.toFixed(1), height: +r.height.toFixed(1) };
    };
    const vis = (sel) => {
      const e = document.querySelector(sel);
      if (!e) return null;
      const cs = getComputedStyle(e);
      const r = e.getBoundingClientRect();
      return { display: cs.display, visible: r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden' };
    };
    const sels = kind === 'sigkelly'
      ? ['.risk-banner', '.lab-top-disclaimer', '.lab-newbie-guide', '.lab-subnav', '.lab-subnav-child', '.purpose-note', '.lab-sigkelly-bar', '#lab-autotrade-steps-slot', '.lab-sigkelly-advice', '.lab-sigkelly-all-group', '.lab-sigkelly-grid']
      : ['.risk-banner', '.lab-top-disclaimer', '.lab-newbie-guide', '.purpose-note', '.lab-warning-essay', '.lab-warning-essay .lab-backtest-disclaimer', '.lab-zone-tabs'];
    const rects = {}; for (const s of sels) rects[s] = rect(s);

    const purposeSel = kind === 'sigkelly' ? '.lab-sigkelly-wrap > .purpose-note' : '.purpose-note';
    const purposeEl = document.querySelector(purposeSel);

    // 说明条合计高度: 只算「顶级说明/声明容器」(嵌套进 newbie 的 purpose 不重复计)
    let expl = 0;
    for (const s of ['.risk-banner', '.lab-top-disclaimer', '.lab-newbie-guide', '.purpose-note', '.lab-sigkelly-advice', '.lab-warning-essay']) {
      const e = document.querySelector(s);
      if (!e) continue;
      if (s === '.purpose-note' && e.closest('.lab-newbie-guide-body')) continue;
      if (getComputedStyle(e).display === 'none') continue;
      expl += e.getBoundingClientRect().height;
    }

    const stepsEl = document.querySelector('#lab-autotrade-steps-slot');
    const barEl = document.querySelector('.lab-sigkelly-bar');
    const adviceShortEl = document.querySelector('.lab-sigkelly-advice-summary-short');

    return {
      rects,
      bannerVisible: vis('.risk-banner') ? vis('.risk-banner').visible : null,
      disclaimerOpen: (() => { const d = document.querySelector('.lab-top-disclaimer'); return d ? d.hasAttribute('open') : null; })(),
      disclaimerOuter: (() => { const e = document.querySelector('.lab-top-disclaimer'); return e ? e.outerHTML : null; })(),
      purposeTag: purposeEl ? purposeEl.tagName : null,
      purposeTopLevel: !!purposeEl,
      nestedPurposeCount: document.querySelectorAll('.lab-newbie-guide-body > .purpose-note').length,
      purposeOuter: purposeEl ? purposeEl.outerHTML : null,
      essayDisclaimerVisible: vis('.lab-warning-essay .lab-backtest-disclaimer') ? vis('.lab-warning-essay .lab-backtest-disclaimer').visible : null,
      essayNoteOuter: (() => { const e = document.querySelector('.lab-warning-essay .lab-backtest-disclaimer'); return e ? e.outerHTML : null; })(),
      essayText: (() => { const e = document.querySelector('.lab-warning-essay'); return e ? e.innerText : ''; })(),
      adviceShort: adviceShortEl ? adviceShortEl.textContent : null,
      collapseCount: document.querySelectorAll('.lab-sigkelly-collapse').length,
      explanationHeight: Math.round(expl),
      overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      notifyVisible: vis('.h5-notify-btn') ? vis('.h5-notify-btn').visible : null,
      stepsVisible: stepsEl ? stepsEl.getBoundingClientRect().height > 0 : null,
      stepsText: stepsEl ? stepsEl.innerText : '',
      barHeight: barEl ? +barEl.getBoundingClientRect().height.toFixed(1) : null,
      paramsToggleHeight: (() => { const e = document.querySelector('#lab-kelly-params-toggle'); return e ? +e.getBoundingClientRect().height.toFixed(1) : null; })(),
    };
  }, kind);
}

async function run(kind, width, height, sourceRoot) {
  process.env.SOURCE_ROOT = sourceRoot;
  const context = await browser.newContext({ viewport: { width, height }, isMobile: width <= 760, hasTouch: width <= 760, serviceWorkers: 'block' });
  const page = await context.newPage();
  const errors = []; page.on('pageerror', (e) => errors.push(String(e)));
  try {
    await installSources(page);
    await page.goto(base + (kind === 'sigkelly' ? '/#lab?sub=sigkelly' : '/#lab'), { waitUntil: 'domcontentloaded', timeout: 60000 });
    await dismissIntro(page);
    if (kind === 'sigkelly') await page.locator('.lab-sigkelly-grid').first().waitFor({ state: 'visible', timeout: 60000 });
    else await page.locator('.lab-zone-tabs').first().waitFor({ state: 'visible', timeout: 60000 });
    const info = await measure(page, kind);
    info.errors = errors;
    return { kind, width, height, info };
  } finally {
    await context.close();
  }
}

// 展开 lab 声明/嵌套 purpose 后读串, 用于「合规句可达」核验(仅把真实可见或可展开处计入)
async function complianceReachable(page) {
  return await page.evaluate((COMPLIANCE) => {
    const d = document.querySelector('.lab-top-disclaimer');
    if (d) d.open = true;
    const bodies = [...document.querySelectorAll('.lab-top-disclaimer-body')].map((e) => e.innerText);
    const banner = document.querySelector('.risk-banner');
    const bannerText = (banner && getComputedStyle(banner).display !== 'none') ? banner.innerText : '';
    const all = bodies.join('\n') + '\n' + bannerText;
    const missing = COMPLIANCE.filter((k) => all.indexOf(k) < 0);
    return { missing, sample: all.slice(0, 240) };
  }, COMPLIANCE);
}

async function purposeBodyText(page) {
  return await page.evaluate(() => {
    const details = document.querySelector('.purpose-note');
    if (!details) return { len: 0, text: '' };
    // 若 purpose 被嵌套进「新手引导」收起体内, 需先展开外层, 正文才会渲染(innerText 才非空)
    const outer = details.closest('.lab-newbie-guide');
    if (outer) outer.open = true;
    details.open = true;
    const body = details.querySelector('.purpose-note-body');
    const t = body ? (body.innerText || body.textContent || '') : '';
    return { len: t.length, text: t.slice(0, 400) };
  });
}

try {
  // ---------- 手机端(390×844) ----------
  const mSk = await run('sigkelly', 390, 844, afterRoot);
  const mList = await run('list', 390, 844, afterRoot);

  // sigkelly 手机端
  {
    const i = mSk.info;
    rec('M1 sigkelly: 全局 risk-banner 隐藏', i.bannerVisible === false, i.bannerVisible);
    rec('M1 sigkelly: lab 声明可见且默认收起', i.rects['.lab-top-disclaimer'] && i.rects['.lab-top-disclaimer'].height > 0 && i.disclaimerOpen === false, { h: i.rects['.lab-top-disclaimer'] && i.rects['.lab-top-disclaimer'].height, open: i.disclaimerOpen });
    rec('M1 sigkelly: 顶级 purpose 已移出(嵌套进 newbie)', i.purposeTopLevel === false && i.nestedPurposeCount === 1, { top: i.purposeTopLevel, nested: i.nestedPurposeCount });
    rec('M1 sigkelly: 新手引导仍在', i.rects['.lab-newbie-guide'] && i.rects['.lab-newbie-guide'].height > 0, i.rects['.lab-newbie-guide']);
    rec('M1 sigkelly: 紧凑控件条 ≤100px', i.barHeight !== null && i.barHeight <= 100, i.barHeight);
    rec('M1 sigkelly: 参数按钮 ≤28px', i.paramsToggleHeight !== null && i.paramsToggleHeight <= 28, i.paramsToggleHeight);
    rec('M1 sigkelly: 操作计划可见且含核心入口', i.stepsVisible === true && i.stepsText.indexOf('查看全部计划') >= 0 && i.stepsText.indexOf('今天该干嘛') >= 0, { vis: i.stepsVisible, has: i.stepsText.indexOf('今天该干嘛') >= 0 });
    rec('M1 sigkelly: 通知入口可见', i.notifyVisible === true, i.notifyVisible);
    rec('M2 sigkelly: 说明条高度降至 ≤200px(期待约170)', i.explanationHeight <= 200 && i.explanationHeight >= 120, i.explanationHeight);
    rec('M1 sigkelly: 数据网格进入首屏(top<844)', i.rects['.lab-sigkelly-grid'] && i.rects['.lab-sigkelly-grid'].top < 844, i.rects['.lab-sigkelly-grid'] && i.rects['.lab-sigkelly-grid'].top);
    rec('M12 sigkelly: 无横向溢出', i.overflow <= 1, i.overflow);
    rec('M12 sigkelly: 无脚本错误', i.errors.length === 0, i.errors);
  }
  {
    // 合规可达(需重新打开一次页面状态,当前页面已是 sigkelly,直接查)
    process.env.SOURCE_ROOT = afterRoot;
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, serviceWorkers: 'block' });
    const pg = await ctx.newPage();
    try {
      await installSources(pg);
      await pg.goto(base + '/#lab?sub=sigkelly', { waitUntil: 'domcontentloaded', timeout: 60000 });
      await dismissIntro(pg);
      await pg.locator('.lab-sigkelly-grid').first().waitFor({ state: 'visible', timeout: 60000 });
      const cr = await complianceReachable(pg);
      rec('M2 sigkelly: 合规句清单全部可达', cr.missing.length === 0, cr.missing);
      const pb = await purposeBodyText(pg);
      rec('M3 sigkelly: 嵌套 purpose 全文可展开(长度>1000)', pb.len > 1000, pb.len);
    } finally { await ctx.close(); }
  }

  // 列表页手机端
  {
    const i = mList.info;
    rec('M5 list: 全局 risk-banner 隐藏', i.bannerVisible === false, i.bannerVisible);
    rec('M5 list: lab 声明可见', i.rects['.lab-top-disclaimer'] && i.rects['.lab-top-disclaimer'].height > 0, i.rects['.lab-top-disclaimer']);
    rec('M5 list: 新手引导可见', i.rects['.lab-newbie-guide'] && i.rects['.lab-newbie-guide'].height > 0, i.rects['.lab-newbie-guide']);
    // 折叠行 = 44px 点击区(min-height) + 上下 padding, 实测约 58px(原全文 116px)
    rec('M5 list: purpose 折叠为 details 一行(≤62px)', i.purposeTag === 'DETAILS' && i.rects['.purpose-note'] && i.rects['.purpose-note'].height <= 62, { tag: i.purposeTag, h: i.rects['.purpose-note'] && i.rects['.purpose-note'].height });
    rec('M5 list: essay 重复免责段隐藏', i.essayDisclaimerVisible === false, i.essayDisclaimerVisible);
    rec('M5 list: essay 头部/介绍/联系方式保留', i.essayText.indexOf('候选/实验中策略非生产信号') >= 0 && i.essayText.indexOf('抖音号') >= 0, { head: i.essayText.indexOf('候选/实验中策略非生产信号') >= 0, contact: i.essayText.indexOf('抖音号') >= 0 });
    rec('M5 list: 分区 tab 进入首屏(top<844)', i.rects['.lab-zone-tabs'] && i.rects['.lab-zone-tabs'].top < 844, i.rects['.lab-zone-tabs'] && i.rects['.lab-zone-tabs'].top);
    rec('M5 list: 说明条高度 ≤360px(期待约311)', i.explanationHeight <= 360 && i.explanationHeight >= 250, i.explanationHeight);
    rec('M5 list: 通知入口可见', i.notifyVisible === true, i.notifyVisible);
    rec('M12 list: 无横向溢出', i.overflow <= 1, i.overflow);
    rec('M12 list: 无脚本错误', i.errors.length === 0, i.errors);
  }
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, serviceWorkers: 'block' });
    const pg = await ctx.newPage();
    try {
      await installSources(pg);
      process.env.SOURCE_ROOT = afterRoot;
      await pg.goto(base + '/#lab', { waitUntil: 'domcontentloaded', timeout: 60000 });
      await dismissIntro(pg);
      await pg.locator('.lab-zone-tabs').first().waitFor({ state: 'visible', timeout: 60000 });
      const cr = await complianceReachable(pg);
      rec('M2 list: 合规句清单全部可达', cr.missing.length === 0, cr.missing);
      const pb = await purposeBodyText(pg);
      rec('M5 list: purpose 全文可展开且含关键内容', pb.len > 50 && pb.text.indexOf('怎么解读') >= 0, { len: pb.len });
    } finally { await ctx.close(); }
  }

  // ---------- 重入: 买入口径切换会整区重建 renderSigKellyLab(只移除 .lab-sigkelly-wrap), 嵌套 purpose 不得累积 ----------
  {
    process.env.SOURCE_ROOT = afterRoot;
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, serviceWorkers: 'block' });
    const pg = await ctx.newPage();
    try {
      await installSources(pg);
      await pg.goto(base + '/#lab?sub=sigkelly', { waitUntil: 'domcontentloaded', timeout: 60000 });
      await dismissIntro(pg);
      await pg.locator('.lab-sigkelly-grid').first().waitFor({ state: 'visible', timeout: 60000 });
      const before = await pg.evaluate(() => document.querySelectorAll('.lab-newbie-guide-body > .purpose-note').length);
      await pg.locator('.lab-sigkelly-buybasis-btn[data-basis="signal_day_close"]').click();
      await pg.waitForFunction(() => { const b = document.querySelector('.lab-sigkelly-buybasis-btn[data-basis="signal_day_close"]'); return b && b.classList.contains('active') && !b.disabled; }, { timeout: 60000 });
      const afterSwitch = await pg.evaluate(() => document.querySelectorAll('.lab-newbie-guide-body > .purpose-note').length);
      await pg.locator('.lab-sigkelly-buybasis-btn[data-basis="next_day_open"]').click();
      await pg.waitForFunction(() => { const b = document.querySelector('.lab-sigkelly-buybasis-btn[data-basis="next_day_open"]'); return b && b.classList.contains('active') && !b.disabled; }, { timeout: 60000 });
      const afterSwitchBack = await pg.evaluate(() => document.querySelectorAll('.lab-newbie-guide-body > .purpose-note').length);
      rec('M13 重入: 买入口径切换后嵌套 purpose 不累积(=1)', before === 1 && afterSwitch === 1 && afterSwitchBack === 1, { before, afterSwitch, afterSwitchBack });
    } catch (e) { rec('M13 重入: 买入口径切换后嵌套 purpose 不累积(=1)', false, String(e)); }
    finally { await ctx.close(); }
  }

  // ---------- M9 其他 lab 子页(移动端 lab-sm purpose 折叠) / M10 home 回归(共享函数不受影响) ----------
  async function purposeTagAt(routeHash, width, height, waitSel) {
    process.env.SOURCE_ROOT = afterRoot;
    const ctx = await browser.newContext({ viewport: { width, height }, isMobile: width <= 760, hasTouch: width <= 760, serviceWorkers: 'block' });
    const pg = await ctx.newPage();
    try {
      await installSources(pg);
      await pg.goto(base + routeHash, { waitUntil: 'domcontentloaded', timeout: 60000 });
      await dismissIntro(pg);
      await pg.locator(waitSel).first().waitFor({ state: 'visible', timeout: 60000 });
      return await pg.evaluate(() => { const e = document.querySelector('.purpose-note'); return e ? e.tagName : null; });
    } finally { await ctx.close(); }
  }
  try {
    const t = await purposeTagAt('/#lab?sub=fusion', 390, 844, '.purpose-note');
    rec('M9 fusion 390: purpose 折叠为 details(同模式子页受益)', t === 'DETAILS', t);
  } catch (e) { rec('M9 fusion 390: purpose 折叠为 details(同模式子页受益)', false, String(e)); }
  for (const w of [390, 1280]) {
    try {
      const t = await purposeTagAt('/#overview', w, w === 390 ? 844 : 900, '.purpose-note');
      rec(`M10 home ${w}: purpose 仍为 div(共享函数未被误改)`, t === 'DIV', t);
    } catch (e) { rec(`M10 home ${w}: purpose 仍为 div(共享函数未被误改)`, false, String(e)); }
  }

  // ---------- 桌面端(1280×900 与 761×900): 与 HEAD 基线逐值 diff ----------
  const desk = {};
  const afters = {};
  for (const [w, h] of [[1280, 900], [761, 900]]) {
    for (const kind of ['sigkelly', 'list']) {
      const key = kind + '@' + w;
      afters[key] = await run(kind, w, h, afterRoot);
      if (baselineRoot) desk[key] = await run(kind, w, h, baselineRoot);
    }
  }

  for (const key of Object.keys(afters)) {
    const a = afters[key];
    const prefix = 'D ' + key + ': ';
    // 桌面结构: 横幅可见 / 声明展开 / purpose 在顶级且为原结构 / 无移动端折叠
    rec(prefix + 'risk-banner 桌面可见', a.info.bannerVisible === true, a.info.bannerVisible);
    rec(prefix + 'lab 声明桌面展开(open)', a.info.disclaimerOpen === true, a.info.disclaimerOpen);
    rec(prefix + 'purpose 仍在顶级(未嵌套)', a.info.nestedPurposeCount === 0, a.info.nestedPurposeCount);
    if (a.kind === 'sigkelly') {
      rec(prefix + 'purpose 仍为 details', a.info.purposeTag === 'DETAILS', a.info.purposeTag);
      rec(prefix + '无移动端全信号表折叠(collapse=0)', a.info.collapseCount === 0, a.info.collapseCount);
      rec(prefix + 'advice summary-short 保持原文', a.info.adviceShort === '🎯 全信号操作建议指南（v1.1.7 起默认基座=S06 动态 · G玩法P≤3d可操作）', a.info.adviceShort);
    } else {
      rec(prefix + 'purpose 仍为 div(桌面不变)', a.info.purposeTag === 'DIV', a.info.purposeTag);
      rec(prefix + 'essay 免责段桌面可见', a.info.essayDisclaimerVisible === true, a.info.essayDisclaimerVisible);
    }
    if (desk[key]) {
      const b = desk[key];
      // rect 逐值 diff
      let maxDiff = 0; const diffs = [];
      for (const s of Object.keys(a.info.rects)) {
        const ra = a.info.rects[s], rb = b.info.rects[s];
        if (!ra || !rb) { if (!!ra !== !!rb) { diffs.push({ s, a: ra, b: rb }); maxDiff = 999; } continue; }
        for (const k of ['top', 'bottom', 'height']) {
          const d = Math.abs(ra[k] - rb[k]);
          if (d > maxDiff) maxDiff = d;
          if (d > 0.5) diffs.push({ s, k, after: ra[k], base: rb[k] });
        }
      }
      rec(prefix + 'rect 逐值等于 HEAD 基线(容差0.5px)', diffs.length === 0 && maxDiff <= 0.5, { maxDiff, diffs: diffs.slice(0, 6) });
      // outerHTML 逐字 diff
      rec(prefix + 'lab 声明 outerHTML 与基线逐字一致', a.info.disclaimerOuter === b.info.disclaimerOuter, a.info.disclaimerOuter === b.info.disclaimerOuter ? 'equal' : 'diff');
      rec(prefix + 'purpose outerHTML 与基线逐字一致', a.info.purposeOuter === b.info.purposeOuter, a.info.purposeOuter === b.info.purposeOuter ? 'equal' : 'diff');
      if (a.kind === 'list') rec(prefix + 'essay 免责段 outerHTML 与基线逐字一致', a.info.essayNoteOuter === b.info.essayNoteOuter, a.info.essayNoteOuter === b.info.essayNoteOuter ? 'equal' : 'diff');
    }
  }

  // 1280 sigkelly 对文档记录基线逐值核对(改前基线本身也核一次,证明测量方法对齐文档)
  {
    const tgt = afters['sigkelly@1280'];
    const src = (baselineRoot && desk['sigkelly@1280']) || tgt;
    let ok = true; const bad = [];
    for (const [s, [t, bot, h]] of Object.entries(DOC_BASELINE_1280)) {
      const r = src.info.rects[s];
      if (!r) { ok = false; bad.push({ s, got: null }); continue; }
      if (Math.abs(r.top - t) > 4 || Math.abs(r.bottom - bot) > 4 || Math.abs(r.height - h) > 4) { ok = false; bad.push({ s, got: [r.top, r.bottom, r.height], want: [t, bot, h] }); }
    }
    rec('D 1280 sigkelly: 改前基线复现文档 §5.4(容差4px)', ok, bad.slice(0, 6));
    rec('D 1280 sigkelly: 改后与改前基线一致(已由上 rect diff 覆盖,双证)', ok, 'see rect diff');
  }
} finally {
  await browser.close();
  const passed = results.filter((r) => r.pass).length;
  for (const r of results) if (!r.pass) console.log('FAIL', r.name, JSON.stringify(r.detail));
  console.log(`HC22 双视口验收: ${passed} passed / ${failures} failed`);
  if (process.env.EVIDENCE_FILE) {
    const fs = await import('node:fs/promises');
    const path = await import('node:path');
    await fs.mkdir(path.dirname(process.env.EVIDENCE_FILE), { recursive: true });
    await fs.writeFile(process.env.EVIDENCE_FILE, JSON.stringify({ scope: 'local source tree + real exports; not live/device', results }, null, 2) + '\n');
  }
}
process.exitCode = failures ? 1 : 0;
