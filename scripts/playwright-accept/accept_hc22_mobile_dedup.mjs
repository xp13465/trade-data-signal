#!/usr/bin/env node
// HC22(2026-12-27)手机端 lab 首屏「说明去重」双视口验收 —— 可独立复跑。
//
// 覆盖:
//   手机端(390×844): #lab?sub=sigkelly 与 #lab 的
//     ① 合规句清单全部可达(展开处可达也算) + 逐句完整串映射(S4) ② 说明条高度下降 ③ 操作计划/通知/紧凑控件保留仍在首屏 ④ 无横向溢出/无脚本错误
//   桌面端(1280×900 与 761×900): 与「改前基线(HEAD 源码)」逐值 rect + lab 声明可见文本 diff,必须零差异;
//     1280 另对文档记录的改前基线(§5.4)逐值核对(改前/改后两侧各自独立复核)。
//   B1 跨断点 resize(不刷新): 1280→390 承接句不丢 + banner 隐藏; 390→1280 banner 恢复 + 隐藏承接句不占桌面布局。
//   S1 手机端弹窗详情: 弹窗内 essay 免责段可见(隐藏规则 scope 到 #content)。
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

// S4(2026-12-27): 关键词级 substring 可能「整句被改写/截断但关键词仍在」假绿, 升级为逐句映射断言——
//   每条隐藏句的关键子句必须以「逐字完整串」出现在移动端可达文本里(基于审查报告 §1.2 逐句映射表)。
const COMPLIANCE_EXACT = [
  '非持牌证券投资咨询机构',
  '所有策略与信号均为历史数据回测统计与技术分析参考',
  '不构成任何投资建议或交易指令',
  '所有收益/胜率/年化均为历史回测结果',
  '不代表未来收益，非投资建议或收益承诺',
  '投资有风险，决策需谨慎',
  '以下为历史回测统计，含幸存者偏差与过拟合风险，实盘收益通常低于回测',
  '不荐股',
  '数据可能存在延迟',
  '回测基于历史数据理想化模拟，未考虑实盘滑点、流动性冲击与极端行情',
];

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
      disclaimerText: (() => { const e = document.querySelector('.lab-top-disclaimer-body'); return e ? e.innerText : null; })(),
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
  return await page.evaluate(([COMPLIANCE, COMPLIANCE_EXACT]) => {
    const d = document.querySelector('.lab-top-disclaimer');
    if (d) d.open = true;
    const bodies = [...document.querySelectorAll('.lab-top-disclaimer-body')].map((e) => e.innerText);
    const banner = document.querySelector('.risk-banner');
    const bannerText = (banner && getComputedStyle(banner).display !== 'none') ? banner.innerText : '';
    const all = bodies.join('\n') + '\n' + bannerText;
    const missing = COMPLIANCE.filter((k) => all.indexOf(k) < 0);
    const missingExact = COMPLIANCE_EXACT.filter((k) => all.indexOf(k) < 0);
    return { missing, missingExact, sample: all.slice(0, 240) };
  }, [COMPLIANCE, COMPLIANCE_EXACT]);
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
      rec('M2 sigkelly: 合规逐句完整串存在(S4 逐句映射)', cr.missingExact.length === 0, cr.missingExact);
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
    // S3(2026-12-27): 「进首屏」按可用高度判——可用高度 = 844 - 底部固定栏 61px = 783(见清点文档 §5.2)。
    //   原阈值 <844 对本次收益无判别力(改前实测 top=828 也已满足 <844, 但 783~844 被底栏遮挡不属可见首屏)。
    rec('M5 list: 分区 tab 进入可见首屏(top<可用高度783)', i.rects['.lab-zone-tabs'] && i.rects['.lab-zone-tabs'].top < 783, i.rects['.lab-zone-tabs'] && i.rects['.lab-zone-tabs'].top);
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
      rec('M2 list: 合规逐句完整串存在(S4 逐句映射)', cr.missingExact.length === 0, cr.missingExact);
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
      // lab 声明「可见文本」与基线逐字一致(B1 修法: 承接句改常驻 DOM + 桌面 display:none 隐藏, 故桌面 outerHTML 会多一个隐藏 span,
      //   改为比 innerText —— 隐藏文本不进 innerText, 这才是「桌面用户可见内容零变化」的真断言; 见审查报告 B1 建议)。
      rec(prefix + 'lab 声明可见文本与基线逐字一致(隐藏承接句不计)', a.info.disclaimerText === b.info.disclaimerText, a.info.disclaimerText === b.info.disclaimerText ? 'equal' : { after: a.info.disclaimerText, base: b.info.disclaimerText });
      rec(prefix + 'purpose outerHTML 与基线逐字一致', a.info.purposeOuter === b.info.purposeOuter, a.info.purposeOuter === b.info.purposeOuter ? 'equal' : 'diff');
      if (a.kind === 'list') rec(prefix + 'essay 免责段 outerHTML 与基线逐字一致', a.info.essayNoteOuter === b.info.essayNoteOuter, a.info.essayNoteOuter === b.info.essayNoteOuter ? 'equal' : 'diff');
    }
  }

  // 1280 sigkelly 对文档记录基线逐值核对(改前基线本身也核一次,证明测量方法对齐文档)
  {
    // S2(2026-12-27): 原第 2 条断言直接复用第 1 条的 ok(空转, 声称「双证」实为同一结果)。
    //   改为 checkDoc 分别对「改前基线 rects」与「改后 rects」两侧独立复算 —— 改后侧是真正独立的断言。
    const checkDoc = (rects) => {
      let ok = true; const bad = [];
      for (const [s, [t, bot, h]] of Object.entries(DOC_BASELINE_1280)) {
        const r = rects[s];
        if (!r) { ok = false; bad.push({ s, got: null }); continue; }
        if (Math.abs(r.top - t) > 4 || Math.abs(r.bottom - bot) > 4 || Math.abs(r.height - h) > 4) { ok = false; bad.push({ s, got: [r.top, r.bottom, r.height], want: [t, bot, h] }); }
      }
      return { ok, bad: bad.slice(0, 6) };
    };
    if (baselineRoot && desk['sigkelly@1280']) {
      const b = checkDoc(desk['sigkelly@1280'].info.rects);
      rec('D 1280 sigkelly: 改前基线复现文档 §5.4(容差4px)', b.ok, b.bad);
    } else {
      rec('D 1280 sigkelly: 改前基线复现文档 §5.4(容差4px)', true, 'skip: 未提供 BASELINE_SOURCE_ROOT');
    }
    const a2 = checkDoc(afters['sigkelly@1280'].info.rects);
    rec('D 1280 sigkelly: 改后 rect 复现文档 §5.4(容差4px)', a2.ok, a2.bad);
  }

  // ---------- B1(2026-12-27): 跨断点 resize(不刷新) —— 承接句不丢 + 桌面布局不受隐藏文本影响 ----------
  // 根因: 原实现只在 render 时按 matchMedia 注入承接句, 桌面渲染后收窄到 ≤760(无重渲染)会丢承接; 修法=承接句常驻 DOM + CSS 门控。
  async function runResize(kind, fromW, fromH, toW, toH, sourceRoot) {
    process.env.SOURCE_ROOT = sourceRoot;
    const ctx = await browser.newContext({ viewport: { width: fromW, height: fromH }, isMobile: fromW <= 760, hasTouch: fromW <= 760, serviceWorkers: 'block' });
    const pg = await ctx.newPage();
    const errors = []; pg.on('pageerror', (e) => errors.push(String(e)));
    try {
      await installSources(pg);
      await pg.goto(base + (kind === 'sigkelly' ? '/#lab?sub=sigkelly' : '/#lab'), { waitUntil: 'domcontentloaded', timeout: 60000 });
      await dismissIntro(pg);
      if (kind === 'sigkelly') await pg.locator('.lab-sigkelly-grid').first().waitFor({ state: 'visible', timeout: 60000 });
      else await pg.locator('.lab-zone-tabs').first().waitFor({ state: 'visible', timeout: 60000 });
      await pg.setViewportSize({ width: toW, height: toH });
      // 等媒体查询随新视口生效(≤760 时承接句应显示, >760 时应隐藏)
      await pg.waitForFunction((narrow) => {
        const ex = document.querySelector('.lab-mobile-extra');
        if (!ex) return true;
        const disp = getComputedStyle(ex).display;
        return narrow ? disp !== 'none' : disp === 'none';
      }, toW <= 760, { timeout: 8000 }).catch(() => {});
      const probe = await pg.evaluate(([COMP, EX]) => {
        const d = document.querySelector('.lab-top-disclaimer');
        if (d) d.open = true; // 展开声明 body, 承接文案才计入 innerText
        const banner = document.querySelector('.risk-banner');
        const bannerVis = banner ? (getComputedStyle(banner).display !== 'none' && banner.getBoundingClientRect().height > 0) : null;
        const bannerText = (banner && getComputedStyle(banner).display !== 'none') ? banner.innerText : '';
        const extra = document.querySelector('.lab-mobile-extra');
        const extraDisp = extra ? getComputedStyle(extra).display : null;
        const bodyText = d ? d.innerText : '';
        const all = bodyText + '\n' + bannerText;
        const missing = COMP.filter((k) => all.indexOf(k) < 0);
        const missingExact = EX.filter((k) => all.indexOf(k) < 0);
        const hasDelay = bodyText.indexOf('数据可能存在延迟') >= 0;
        const hasLiq = bodyText.indexOf('回测基于历史数据理想化模拟，未考虑实盘滑点、流动性冲击与极端行情') >= 0;
        const essay = document.querySelector('#content .lab-warning-essay .lab-backtest-disclaimer');
        const essayDisp = essay ? getComputedStyle(essay).display : null;
        // 桌面态: 移除隐藏承接句节点, 关键块 rect 应完全不变(证明隐藏文本不贡献布局)
        const rectOf = (sel) => { const e = document.querySelector(sel); if (!e) return null; const r = e.getBoundingClientRect(); return { top: +r.top.toFixed(1), bottom: +r.bottom.toFixed(1), height: +r.height.toFixed(1) }; };
        const keys = ['.lab-top-disclaimer', '.lab-top-disclaimer-body', '.lab-newbie-guide', '.purpose-note', '.lab-sigkelly-grid', '.lab-zone-tabs', '.lab-warning-essay'];
        const before = {}; keys.forEach((s) => { before[s] = rectOf(s); });
        const ex = document.querySelector('.lab-mobile-extra');
        if (ex && ex.parentNode) ex.parentNode.removeChild(ex);
        const after = {}; keys.forEach((s) => { after[s] = rectOf(s); });
        let removalMaxDiff = 0; const rdiffs = [];
        for (const s of keys) {
          const a = before[s], b = after[s];
          if (!a || !b) { if (!!a !== !!b) { rdiffs.push({ s, before: a, after: b }); removalMaxDiff = 999; } continue; }
          for (const k of ['top', 'bottom', 'height']) { const dd = Math.abs(a[k] - b[k]); if (dd > removalMaxDiff) removalMaxDiff = dd; if (dd > 0.5) rdiffs.push({ s, k, before: a[k], after: b[k] }); }
        }
        return { bannerVis, extraDisp, hasDelay, hasLiq, missing, missingExact, essayDisp, removalMaxDiff, rdiffs: rdiffs.slice(0, 6), width: window.innerWidth, bodySample: bodyText.slice(0, 160) };
      }, [COMPLIANCE, COMPLIANCE_EXACT]);
      probe.errors = errors;
      return probe;
    } finally { await ctx.close(); }
  }
  try {
    const f = await runResize('sigkelly', 1280, 900, 390, 844, afterRoot);
    rec('B1 resize sigkelly 1280→390: banner 隐藏', f.bannerVis === false, f.bannerVis);
    rec('B1 resize sigkelly 1280→390: 承接句「数据可能存在延迟」可达', f.hasDelay, f.bodySample);
    rec('B1 resize sigkelly 1280→390: 承接句「理想化模拟·滑点·流动性冲击·极端行情」可达', f.hasLiq, f.bodySample);
    rec('B1 resize sigkelly 1280→390: .lab-mobile-extra 窄窗可见(display≠none)', f.extraDisp !== 'none' && f.extraDisp !== null, f.extraDisp);
    rec('B1 resize sigkelly 1280→390: 合规 13 关键词+逐句全部可达', f.missing.length === 0 && f.missingExact.length === 0, { kw: f.missing, exact: f.missingExact });
    rec('B1 resize sigkelly 1280→390: 无脚本错误', f.errors.length === 0, f.errors);
  } catch (e) { rec('B1 resize sigkelly 1280→390', false, String(e)); }
  try {
    const f = await runResize('list', 1280, 900, 390, 844, afterRoot);
    rec('B1 resize list 1280→390: banner 隐藏', f.bannerVis === false, f.bannerVis);
    rec('B1 resize list 1280→390: 承接句「数据可能存在延迟」可达', f.hasDelay, f.bodySample);
    rec('B1 resize list 1280→390: 承接句「理想化模拟·滑点·流动性冲击·极端行情」可达', f.hasLiq, f.bodySample);
    rec('B1 resize list 1280→390: .lab-mobile-extra 窄窗可见(display≠none)', f.extraDisp !== 'none' && f.extraDisp !== null, f.extraDisp);
    rec('B1 resize list 1280→390: 合规 13 关键词+逐句全部可达', f.missing.length === 0 && f.missingExact.length === 0, { kw: f.missing, exact: f.missingExact });
    rec('B1 resize list 1280→390: 无脚本错误', f.errors.length === 0, f.errors);
  } catch (e) { rec('B1 resize list 1280→390', false, String(e)); }
  for (const kind of ['sigkelly', 'list']) {
    try {
      const r = await runResize(kind, 390, 844, 1280, 900, afterRoot);
      rec(`B1 resize ${kind} 390→1280: banner 恢复可见`, r.bannerVis === true, r.bannerVis);
      rec(`B1 resize ${kind} 390→1280: .lab-mobile-extra 桌面隐藏(display:none)`, r.extraDisp === 'none', r.extraDisp);
      rec(`B1 resize ${kind} 390→1280: 移除隐藏承接句后桌面关键块 rect 不变(隐藏文本不占布局)`, r.removalMaxDiff <= 0.5, { maxDiff: r.removalMaxDiff, diffs: r.rdiffs });
    } catch (e) { rec(`B1 resize ${kind} 390→1280`, false, String(e)); }
  }

  // ---------- S1(2026-12-27): 手机端弹窗详情 essay 免责段可见(隐藏规则已 scope 到 #content, 弹窗在 #content 外) ----------
  async function modalDisclaimerProbe(sourceRoot) {
    process.env.SOURCE_ROOT = sourceRoot;
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, serviceWorkers: 'block' });
    const pg = await ctx.newPage();
    const errors = []; pg.on('pageerror', (e) => errors.push(String(e)));
    try {
      await installSources(pg);
      await pg.goto(base + '/#lab', { waitUntil: 'domcontentloaded', timeout: 60000 });
      await dismissIntro(pg);
      await pg.locator('.lab-zone-tabs').first().waitFor({ state: 'visible', timeout: 60000 });
      await pg.locator('.lab-strategy-card').first().click();
      await pg.locator('#labSignalDetailOverlay .lab-warning-essay .lab-backtest-disclaimer').first().waitFor({ state: 'attached', timeout: 60000 });
      return await pg.evaluate(() => {
        const vis = (e) => { if (!e) return null; const cs = getComputedStyle(e); const r = e.getBoundingClientRect(); return { display: cs.display, height: +r.height.toFixed(1), visible: cs.display !== 'none' && cs.visibility !== 'hidden' && r.height > 0 }; };
        const modal = document.querySelector('#labSignalDetailOverlay');
        const modalDisc = modal && modal.querySelector('.lab-warning-essay .lab-backtest-disclaimer');
        const pageDisc = document.querySelector('#content .lab-warning-essay .lab-backtest-disclaimer');
        return {
          modalDisc: vis(modalDisc),
          modalDiscText: modalDisc ? modalDisc.innerText.slice(0, 60) : null,
          pageDiscDisplay: pageDisc ? getComputedStyle(pageDisc).display : 'absent',
          errors: [],
        };
      });
    } finally { await ctx.close(); }
  }
  try {
    const md = await modalDisclaimerProbe(afterRoot);
    rec('S1 弹窗 390: 弹窗内 essay 免责段可见', md.modalDisc && md.modalDisc.visible === true, md.modalDisc);
    rec('S1 弹窗 390: 弹窗内免责段含回测口径正文', md.modalDiscText && md.modalDiscText.indexOf('回测') >= 0, md.modalDiscText);
    rec('S1 弹窗 390: 页面级 essay 免责段仍隐藏(#content scope 生效)', md.pageDiscDisplay === 'none', md.pageDiscDisplay);
  } catch (e) { rec('S1 弹窗 390', false, String(e)); }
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
