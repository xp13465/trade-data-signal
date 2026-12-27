#!/usr/bin/env node
// HC22 线上站真实浏览验收(2026-12-27 live verify): 只读, 不改线上。
// 覆盖: 390x844(#lab?sub=sigkelly / #lab) 与 1280x900; 断言 banner/声明/purpose/操作计划/通知/承接句/溢出/脚本错误。
// 运行: node scripts/playwright-accept/accept_live_hc22_20261227.mjs
import { createRequire } from 'node:module';
const { chromium } = createRequire(new URL('./package.json', import.meta.url))('playwright');
const BASE = process.env.BASE_URL || 'https://ss.fx8.store';
const results = []; let failures = 0;
function rec(name, pass, detail) { results.push({ name, pass, detail }); if (!pass) failures++; console.log((pass ? 'PASS ' : 'FAIL ') + name + ' :: ' + JSON.stringify(detail)); }

const browser = await chromium.launch({ headless: true });
async function mk(width, height) {
  return await browser.newContext({ viewport: { width, height }, isMobile: width <= 760, hasTouch: width <= 760, serviceWorkers: 'block', locale: 'zh-CN' });
}
async function open(kind, width, height, shot) {
  const ctx = await mk(width, height);
  const page = await ctx.newPage();
  const errors = []; page.on('pageerror', e => errors.push(String(e)));
  await page.goto(BASE + (kind === 'sigkelly' ? '/#lab?sub=sigkelly' : '/#lab'), { waitUntil: 'domcontentloaded', timeout: 90000 });
  const skip = page.locator('.onboarding-skip:visible');
  if (await skip.count()) await skip.first().click().catch(() => {});
  const waitSel = kind === 'sigkelly' ? '.lab-sigkelly-grid' : '.lab-zone-tabs';
  await page.locator(waitSel).first().waitFor({ state: 'visible', timeout: 90000 });
  await page.waitForTimeout(1200);
  if (shot) await page.screenshot({ path: shot, fullPage: false });
  return { ctx, page, errors };
}
const probeCommon = () => ({
  banner: (() => { const e = document.querySelector('.risk-banner'); if (!e) return null; const cs = getComputedStyle(e); const r = e.getBoundingClientRect(); return { display: cs.display, height: +r.height.toFixed(1), text: (e.innerText || '').slice(0, 40) }; })(),
  notify: (() => { const e = document.querySelector('.h5-notify-btn'); if (!e) return null; const r = e.getBoundingClientRect(); return { visible: r.height > 0 && getComputedStyle(e).display !== 'none', h: +r.height.toFixed(1) }; })(),
  overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
  scrollY: window.scrollY,
});

// ---------- 390x844 sigkelly ----------
{
  const { ctx, page, errors } = await open('sigkelly', 390, 844, '/tmp/lv-390-sigkelly.png');
  await page.evaluate(() => window.scrollTo(0, 0));
  const c = await page.evaluate(probeCommon);
  const d = await page.evaluate(() => {
    const el = document.querySelector('.lab-top-disclaimer');
    if (!el) return { exists: false };
    const r = el.getBoundingClientRect();
    return { exists: true, tag: el.tagName, open: el.hasAttribute('open'), h: +r.height.toFixed(1), summary: (el.querySelector('summary') || {}).innerText };
  });
  rec('M1 sigkelly 390: 全局 risk-banner 隐藏', c.banner && c.banner.display === 'none', c.banner);
  rec('M2 sigkelly 390: lab 声明存在且默认收起(details closed)', d.exists && d.tag === 'DETAILS' && d.open === false && d.h > 0, d);
  // 展开读承接句
  await page.locator('.lab-top-disclaimer > summary').first().click();
  await page.waitForTimeout(400);
  const body = await page.evaluate(() => { const e = document.querySelector('.lab-top-disclaimer'); if (e) e.open = true; const b = e && e.querySelector('.lab-top-disclaimer-body'); return b ? b.innerText : null; });
  rec('M3 sigkelly 390: 展开后含「数据可能存在延迟」', !!body && body.includes('数据可能存在延迟'), body ? body.slice(0, 80) : null);
  rec('M3 sigkelly 390: 展开后含「理想化模拟」', !!body && body.includes('理想化模拟'), body ? body.slice(0, 80) : null);
  await page.screenshot({ path: '/tmp/lv-390-sigkelly-expanded.png' });
  const s = await page.evaluate(() => { const e = document.querySelector('#lab-autotrade-steps-slot'); if (!e) return null; const r = e.getBoundingClientRect(); return { h: +r.height.toFixed(1), text: (e.innerText || '').slice(0, 120) }; });
  rec('M4 sigkelly 390: 操作计划可见(含 查看全部计划/今天该干嘛)', s && s.h > 0 && s.text.includes('查看全部计划') && s.text.includes('今天该干嘛'), s);
  rec('M4 sigkelly 390: 通知入口可见', c.notify && c.notify.visible, c.notify);
  rec('M5 sigkelly 390: 无横向溢出', c.overflow <= 1, c.overflow);
  rec('M6 sigkelly 390: 无脚本错误', errors.length === 0, errors);
  await ctx.close();
}

// ---------- 390x844 list ----------
{
  const { ctx, page, errors } = await open('list', 390, 844, '/tmp/lv-390-list.png');
  await page.evaluate(() => window.scrollTo(0, 0));
  const c = await page.evaluate(probeCommon);
  const p = await page.evaluate(() => {
    const el = document.querySelector('.purpose-note');
    if (!el) return { exists: false };
    const r = el.getBoundingClientRect();
    return { exists: true, tag: el.tagName, open: el.hasAttribute('open'), h: +r.height.toFixed(1), textVisible: (el.innerText || '').length };
  });
  const zt = await page.evaluate(() => { const e = document.querySelector('.lab-zone-tabs'); if (!e) return null; const r = e.getBoundingClientRect(); return { top: +r.top.toFixed(1), h: +r.height.toFixed(1) }; });
  rec('M7 list 390: 全局 risk-banner 隐藏', c.banner && c.banner.display === 'none', c.banner);
  rec('M8 list 390: purpose 折叠为 details 一行(收起)', p.exists && p.tag === 'DETAILS' && p.open === false && p.h <= 62, p);
  await page.locator('.purpose-note > summary').first().click();
  await page.waitForTimeout(400);
  const pb = await page.evaluate(() => { const e = document.querySelector('.purpose-note'); if (e) e.open = true; const b = e && e.querySelector('.purpose-note-body'); return b ? b.innerText : null; });
  rec('M8 list 390: purpose 展开后含正文(怎么解读)', !!pb && pb.includes('怎么解读'), pb ? pb.slice(0, 60) : null);
  rec('M9 list 390: 分区 tab 进入首屏(top<783)', zt && zt.top < 783, zt);
  rec('M9 list 390: 通知入口可见', c.notify && c.notify.visible, c.notify);
  rec('M10 list 390: 无横向溢出', c.overflow <= 1, c.overflow);
  rec('M10 list 390: 无脚本错误', errors.length === 0, errors);
  await page.screenshot({ path: '/tmp/lv-390-list-expanded.png' });
  await ctx.close();
}

// ---------- 1280x900 ----------
{
  const sk = await open('sigkelly', 1280, 900, '/tmp/lv-1280-sigkelly.png');
  await sk.page.evaluate(() => window.scrollTo(0, 0));
  const c = await sk.page.evaluate(probeCommon);
  const d = await sk.page.evaluate(() => {
    const el = document.querySelector('.lab-top-disclaimer');
    const ex = document.querySelector('.lab-mobile-extra');
    const exCs = ex ? getComputedStyle(ex) : null;
    const exR = ex ? ex.getBoundingClientRect() : null;
    return {
      banner: (() => { const e = document.querySelector('.risk-banner'); const r = e && e.getBoundingClientRect(); return e ? { display: getComputedStyle(e).display, h: r ? +r.height.toFixed(1) : null } : null; })(),
      disclaimerOpen: el ? el.hasAttribute('open') : null,
      mobileExtra: ex ? { display: exCs.display, h: exR.height, text: (ex.innerText || '').slice(0, 40) } : null,
    };
  });
  rec('D1 sigkelly 1280: risk-banner 可见', d.banner && d.banner.display !== 'none' && d.banner.h > 0, d.banner);
  rec('D2 sigkelly 1280: .lab-mobile-extra 桌面不可见(display:none)', !!d.mobileExtra && d.mobileExtra.display === 'none', d.mobileExtra);
  rec('D2 sigkelly 1280: 桌面无 .lab-mobile-extra 可见文本', !d.mobileExtra || d.mobileExtra.h === 0, d.mobileExtra);
  rec('D1 sigkelly 1280: 无横向溢出', c.overflow <= 1, c.overflow);
  rec('D1 sigkelly 1280: 无脚本错误', sk.errors.length === 0, sk.errors);
  await sk.ctx.close();

  const li = await open('list', 1280, 900, '/tmp/lv-1280-list.png');
  await li.page.evaluate(() => window.scrollTo(0, 0));
  const c2 = await li.page.evaluate(probeCommon);
  const p2 = await li.page.evaluate(() => {
    const e = document.querySelector('.purpose-note');
    if (!e) return null;
    const r = e.getBoundingClientRect();
    const cs = getComputedStyle(e);
    return { tag: e.tagName, h: +r.height.toFixed(1), display: cs.display, textLen: (e.innerText || '').length, hasFull: (e.innerText || '').includes('怎么解读') };
  });
  rec('D3 list 1280: risk-banner 可见', !!c2.banner && c2.banner.display !== 'none' && c2.banner.height > 0, c2.banner);
  rec('D4 list 1280: purpose 未被折叠(div + 全文可见)', p2 && p2.tag === 'DIV' && p2.display !== 'none' && p2.h > 60 && p2.textLen > 100 && p2.hasFull, p2);
  rec('D3 list 1280: 无横向溢出', c2.overflow <= 1, c2.overflow);
  rec('D3 list 1280: 无脚本错误', li.errors.length === 0, li.errors);
  await li.ctx.close();
}

await browser.close();
const passed = results.filter(r => r.pass).length;
console.log(`LIVE HC22: ${passed} passed / ${failures} failed / total ${results.length}`);
const fs = await import('node:fs/promises');
await fs.writeFile('/tmp/lv-hc22-result.json', JSON.stringify({ base: BASE, results }, null, 2) + '\n');
process.exitCode = failures ? 1 : 0;
