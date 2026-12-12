#!/usr/bin/env node
/**
 * accept_simtrade_pnl_color_20261213.mjs — 模拟交易账本( admin/ops.html simtrade tab )盈亏配色验收
 *
 * 背景( 2026-12-13 用户点名 ): 账本页涨跌配色曾为国际配色( 盈绿亏红 ), 本次改 A股红涨绿跌
 * ( 盈红 #e6492e / 亏绿 #2e8b57 / 0 不着色 ), 修复点:
 *   1) ops.js 持仓表「浮动盈亏」: 原 error-text(亏红)/success-text(盈绿) → pnl-gain/pnl-loss
 *   2) ops.js 双口径汇总 metric「总盈亏」: 原 亏=bad红/盈=无色 → 盈红/亏绿/0 不着色
 *   3) ops.js 回填对照 pairs「总盈亏」: 原无色 → 盈红/亏绿
 *   4) ops.css 新增 .pnl-gain/.pnl-loss + .metric.pnl-gain/.pnl-loss 数值色
 *
 * 用法: node accept_simtrade_pnl_color_20261213.mjs [静态站端口]   (文件名 .mjs=仓内跟踪约定, .gitignore !*.mjs 例外)
 *   本地起静态服务: python3 -m http.server <端口> -d <repo>/static-site
 *   /api/ops/* 与 /data/simtrade.json 由 Playwright route 全部打桩( 零后端依赖 ),
 *   桩数据含 正盈亏持仓 / 负盈亏持仓 / 正总盈亏 / 负总盈亏 双口径。
 *
 * 断言( getComputedStyle 实测计算色, 非只看代码 ):
 *   A1 盈利持仓浮动盈亏金额 color == rgb(230, 73, 46)  ( #e6492e 红 )
 *   A2 亏损持仓浮动盈亏金额 color == rgb(46, 139, 87)  ( #2e8b57 绿 )
 *   A3 calc 口径总盈亏( 正 ) metric-value color == rgb(230, 73, 46)
 *   A4 real 口径总盈亏( 负 ) metric-value color == rgb(46, 139, 87)
 *   A5 判别力: 改坏护栏——用旧配色语义( success-text 绿 )渲染同数据必不等于红, 证明断言有牙
 *   A6 三档视口 375/768/1280 全部重跑 A1-A4
 *   A7 控制台无 error 级日志
 */
'use strict';

import { chromium } from 'playwright';

const PORT = process.argv[2] || '8021';
const BASE = 'http://127.0.0.1:' + PORT + '/admin/ops.html';

// 桩数据: 正/负盈亏持仓各一, 双口径总盈亏一正一负, 回填对照一正一负
const SIMTRADE = {
  generated_at: '2026-12-12T22:55:00+08:00',
  source: { status: 'ok', db: 'trade_sim.db(桩)', note: '配色验收桩数据' },
  trade_meta: { total: 4, by_price_kind: { intraday: 4 } },
  positions: [
    { etf_code: '159103', etf_name: '科创人工智能ETF', buy_date: '2026-12-07', buy_price: 0.617, shares: 16000,
      latest_price: 0.66, latest_date: '2026-12-12', market_value: 10560, profit: 688.0, profit_pct: 6.97,
      sell_due_date: '2026-12-14', buy_trigger_id: 'trig-pos-gain', execution_mode: 'intraday', buy_price_kind: 'intraday' },
    { etf_code: '511990', etf_name: '华宝添益ETF', buy_date: '2026-12-08', buy_price: 100.02, shares: 1000,
      latest_price: 99.01, latest_date: '2026-12-12', market_value: 99010, profit: -1010.0, profit_pct: -1.01,
      sell_due_date: '2026-12-15', buy_trigger_id: 'trig-pos-loss', execution_mode: 'intraday', buy_price_kind: 'intraday' },
  ],
  trades: [
    { fill_date: '2026-12-07', side: 'buy', etf_code: '159103', etf_name: '科创人工智能ETF', price: 0.617, shares: 16000,
      fee: 5.0, slippage_est: 0, status: 'confirmed', price_kind: 'intraday', execution_mode: 'intraday', fill_time: '09:50:01', trigger_id: 'trig-pos-gain' },
    { fill_date: '2026-12-08', side: 'buy', etf_code: '511990', etf_name: '华宝添益ETF', price: 100.02, shares: 1000,
      fee: 5.0, slippage_est: 0, status: 'confirmed', price_kind: 'intraday', execution_mode: 'intraday', fill_time: '09:50:00', trigger_id: 'trig-pos-loss' },
  ],
  triggers: [],
  summary: {
    calc: { n: 2, n_total_signals: 5, total_profit: 250.5, win_rate: 55, rmh: 1.25, dd_pct: 3.2 },
    real: { n: 2, n_total_signals: 5, total_profit: -80.2, win_rate: 45, rmh: 1.25, dd_pct: 3.2 },
    counts: { signals: 5, closed: 2, open: 2, no_fill: 1 },
  },
  runs: [{ date: '2026-12-12', stages: [null, { ran: true, inserted: 1, ignored: 0 }, null, null] }],
  backfill: {
    available: true, note: '桩: 回填对照',
    calc: { n: 9, total_profit: 1200.0, rmh: 5.0, dd_pct: 8.0 },
    real: { n: 9, total_profit: -300.0, rmh: 5.0, dd_pct: 8.0 },
  },
};

const RED = 'rgb(230, 73, 46)';    // #e6492e A股红(涨/盈)
const GREEN = 'rgb(46, 139, 87)';  // #2e8b57 A股绿(跌/亏)

async function stubRoutes(context) {
  await context.route('**/api/ops/**', route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ server_time: new Date().toISOString(), checks: [], alerts: [] }),
  }));
  await context.route('**/data/simtrade.json', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify(SIMTRADE),
  }));
}

async function evalTabColors(page, viewport) {
  const out = await page.evaluate(() => {
    const g = el => el ? getComputedStyle(el).color : null;
    // 持仓表: 行按 etf_code 定位, 浮动盈亏金额 span.num-amount
    const posRow = code => [...document.querySelectorAll('#simtrade-positions tbody tr')].find(tr => tr.textContent.includes(code));
    const gainAmt = posRow('159103') && posRow('159103').querySelector('.num-amount');
    const lossAmt = posRow('511990') && posRow('511990').querySelector('.num-amount');
    // 汇总 metric 卡: 面板标题含 calc/real, 卡标签=总盈亏
    const sumVal = key => {
      const panel = [...document.querySelectorAll('#simtrade-summary .panel')].find(p => p.textContent.includes(key));
      const cards = panel ? [...panel.querySelectorAll('.metric')] : [];
      const card = cards.find(c => c.querySelector('.metric-label') && c.querySelector('.metric-label').textContent.includes('总盈亏'));
      return card ? card.querySelector('.metric-value') : null;
    };
    // 回填对照 pairs: 标题含 回填, dd 含 总盈亏
    const bfVal = key => {
      const panel = [...document.querySelectorAll('#simtrade-backfill .panel')].find(p => p.textContent.includes(key));
      const dd = panel ? [...panel.querySelectorAll('dd')].find(d => d.previousElementSibling && d.previousElementSibling.textContent.includes('总盈亏')) : null;
      return dd ? dd.querySelector('span') : null;
    };
    return {
      gainPos: g(gainAmt), lossPos: g(lossAmt),
      calcSum: g(sumVal('回测等价口径')), realSum: g(sumVal('真实可执行口径')),
      calcBf: g(bfVal('回测等价口径')), realBf: g(bfVal('真实口径')),
    };
  });
  console.log(JSON.stringify({ viewport, ...out }));
  return out;
}

(async () => {
  const results = [];
  const record = (name, pass, detail) => { results.push({ name, pass, detail }); console.log((pass ? 'PASS' : 'FAIL') + '  ' + name + (detail ? '  [' + detail + ']' : '')); };

  for (const vp of [{ width: 1280, height: 900 }, { width: 768, height: 900 }, { width: 375, height: 800 }]) {
    const browser = await chromium.launch();
    const context = await browser.newContext({ viewport: vp });  // 无痕: 每实例全新 profile, 零 localStorage 污染
    const page = await context.newPage();
    const consoleErrors = [];
    page.on('console', msg => { if (msg.type() === 'error') consoleErrors.push(msg.text()); });
    page.on('pageerror', err => consoleErrors.push(String(err)));
    await stubRoutes(context);
    await page.goto(BASE, { waitUntil: 'networkidle' });
    await page.click('[data-tab="simtrade"]');
    await page.waitForSelector('#simtrade-positions tbody tr', { timeout: 10000 });
    const c = await evalTabColors(page, vp.width + 'x' + vp.height);

    const tag = 'w' + vp.width;
    record('A1-' + tag + ' 盈利持仓浮动盈亏=红', c.gainPos === RED, 'got=' + c.gainPos + ' want=' + RED);
    record('A2-' + tag + ' 亏损持仓浮动盈亏=绿', c.lossPos === GREEN, 'got=' + c.lossPos + ' want=' + GREEN);
    record('A3-' + tag + ' calc总盈亏(正)=红', c.calcSum === RED, 'got=' + c.calcSum + ' want=' + RED);
    record('A4-' + tag + ' real总盈亏(负)=绿', c.realSum === GREEN, 'got=' + c.realSum + ' want=' + GREEN);
    record('A5-' + tag + ' 回填calc总盈亏(正)=红', c.calcBf === RED, 'got=' + c.calcBf + ' want=' + RED);
    record('A6-' + tag + ' 回填real总盈亏(负)=绿', c.realBf === GREEN, 'got=' + c.realBf + ' want=' + GREEN);

    if (vp.width === 1280) {
      // 判别力护栏: 注入旧配色类渲染同元素, 断言其色 != 新色( 证明断言能区分对错, 防「恒 PASS」假绿 )
      const guard = await page.evaluate(() => {
        const el = document.querySelector('#simtrade-positions .num-amount');
        el.className = 'success-text';  // 旧错误类( 盈=绿 )
        return getComputedStyle(el).color;
      });
      record('A7-判别力 旧success-text(旧绿)!=新红', guard !== RED && guard === 'rgb(24, 115, 92)', 'got=' + guard + ' expect旧绿=rgb(24, 115, 92)');
      record('A8-控制台无error', consoleErrors.length === 0, consoleErrors.slice(0, 3).join(' | '));
    }
    await browser.close();
  }

  const failed = results.filter(r => !r.pass);
  console.log('\n===== 结果: ' + (results.length - failed.length) + '/' + results.length + ' PASS =====');
  if (failed.length) { console.log('FAIL 项: ' + failed.map(f => f.name).join(', ')); process.exit(1); }
})().catch(err => { console.error('FATAL', err); process.exit(1); });
