"use strict";
// #469(2026-12-31) SW 过期缓存冒充成功根治 —— static-site/sw.js networkFirstJson 新鲜度守卫单元断言。
// 形态: 与 simhold_transient_fix_20261229.cjs 同族 .cjs(独立 node 运行, 不进 pytest 收集),
//   但被测对象是 Service Worker 脚本本身: 用 node:vm 加载真实 sw.js 源码 + 全内存桩
//   (self / caches / fetch), 手动派发 fetch 事件 —— 零真实网络外发、零生产触碰、零真实告警链路。
//
// 断言面(对应修复三件 + 同族 + 回归):
//   A. age < max-age: 走边缘 TTL 快路径, 不发网络, 原样回退缓存(无 x-sw-stale)
//   B. 超 max-age 但 ≤24h: 网络失败 → 回退缓存 + x-sw-stale: true 警示头 + body 逐位一致
//   C. 超 24h(#469 实案 14 天): 网络失败 → 不冒充成功(Response.error, type==='error')
//   D. 新鲜度无法判定(无 SW_CACHED_AT 且无 Date 头): 不冒充成功
//   H. SW_CACHED_AT 丢失回退 Date 头兜底: 2h 前的 Date → 判定超 max-age≤24h → 回退带警示
//   F1. 同族(intraday_snapshot 分支): 25h 前旧缓存 + 网络失败 → 同样不冒充成功(防御纵深)
//   F2. 同族(intraday_snapshot 分支): 10min 前缓存(无 cache-control) + 网络失败 → 回退带警示头
//   G. 无缓存且网络失败 → Response.error(既有行为回归, 不因守卫改变)
//   E. 回归: 网络成功原样返回 + 写缓存(_putStamped 打 x-sw-cached-at 戳 + 键去 query)
//
// 运行(从仓库根): node scripts/tests/sw_stale_cache_fix_20261231.cjs
// 退出码 0 = 全部断言通过; 任一失败抛 AssertionError 非零退出。

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");

const ROOT = path.resolve(__dirname, "../..");
const SW_SRC = fs.readFileSync(path.join(ROOT, "static-site/sw.js"), "utf8");
const ORIGIN = "https://ss.fx8.store";
const STAMP = "x-sw-cached-at";
const STALE = "x-sw-stale";

// ---- 全内存 Cache API 桩(键=完整 URL 字符串, 与 Cache API 按 URL(含 query)匹配同口径) ----
class CacheStub {
  constructor() { this.map = new Map(); }
  _key(k) { return typeof k === "string" ? k : k.url; }
  match(k) { return Promise.resolve(this.map.get(this._key(k))); }
  put(k, res) { this.map.set(this._key(k), res); return Promise.resolve(); }
  add() { return Promise.reject(new Error("install 阶段不在本测试范围")); }
  keys() { return Promise.resolve([]); }
  delete() { return Promise.resolve(true); }
}

// 预置缓存副本: ageMs=x-sw-cached-at 时戳回拨量 / dateMs=Date 头回拨量 / maxAge=cache-control max-age
function prime(cache, url, body, opts) {
  const headers = { "content-type": "application/json" };
  if (opts.ageMs !== undefined) headers[STAMP] = String(Date.now() - opts.ageMs);
  if (opts.dateMs !== undefined) headers["date"] = new Date(Date.now() - opts.dateMs).toUTCString();
  if (opts.maxAge !== undefined) headers["cache-control"] = "max-age=" + opts.maxAge;
  cache.map.set(url, new Response(body, { status: 200, headers }));
}

// ---- fetch 桩: 可切换 成功/失败, 只计数不外发 ----
const fetchState = { mode: "fail", body: null, calls: 0 };
function fetchStub() {
  fetchState.calls += 1;
  if (fetchState.mode === "fail") return Promise.reject(new TypeError("Failed to fetch (测试模拟网络失败)"));
  return Promise.resolve(
    new Response(fetchState.body, { status: 200, headers: { "content-type": "application/json", "cache-control": "max-age=3600" } })
  );
}

// ---- vm 加载真实 sw.js(self/caches/fetch 全部走桩) ----
const listeners = {};
const selfStub = {
  addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
  location: { hostname: "ss.fx8.store", origin: ORIGIN },
  skipWaiting: () => Promise.resolve(),
  clients: { matchAll: () => Promise.resolve([]), claim: () => Promise.resolve(), openWindow: () => Promise.resolve() },
  registration: { showNotification: () => Promise.resolve() },
};
const cacheStub = new CacheStub();
const cachesStub = {
  open: () => Promise.resolve(cacheStub),
  match: (k) => cacheStub.match(k),
  keys: () => Promise.resolve(["tdsignal-test"]),
  delete: () => Promise.resolve(true),
};
const sandbox = {
  self: selfStub, caches: cachesStub, fetch: fetchStub,
  Request, Response, Headers, URL, console,
  setTimeout, clearTimeout,
};
vm.createContext(sandbox);
vm.runInContext(SW_SRC, sandbox, { filename: "sw.js" });
assert.equal((listeners.fetch || []).length, 1, "sw.js 应注册 1 个 fetch 监听");

// 派发一次 fetch 事件, 返回 respondWith 收到的响应(Promise)
function dispatchFetch(url) {
  return new Promise((resolve) => {
    const ev = { request: new Request(url), waitUntil: () => {}, respondWith: (p) => resolve(p) };
    listeners.fetch.forEach((fn) => fn(ev));
  });
}
const tick = () => new Promise((r) => setTimeout(r, 20));

const DAY = 24 * 60 * 60 * 1000;

(async function main() {
  // ── A. age<max-age: 边缘 TTL 快路径, 零网络请求, 原样回退(无警示头) ──
  {
    const u = ORIGIN + "/data/simtrade.json";
    prime(cacheStub, u, '{"v":"A-10min"}', { ageMs: 10 * 60 * 1000, maxAge: 3600 });
    fetchState.mode = "fail"; fetchState.calls = 0;
    const res = await dispatchFetch(u + "?_=1");
    assert.equal(res.status, 200, "A: 应回退缓存副本");
    assert.equal(res.headers.get(STALE), null, "A: TTL 内不应带 x-sw-stale");
    assert.equal(await res.text(), '{"v":"A-10min"}', "A: body 原样");
    assert.equal(fetchState.calls, 0, "A: TTL 快路径不应发网络请求");
  }

  // ── B. 超 max-age 但 ≤24h: 网络失败 → 回退 + x-sw-stale: true + body 逐位一致 ──
  {
    const u = ORIGIN + "/data/signals_today.json";
    prime(cacheStub, u, '{"v":"B-2h"}', { ageMs: 2 * 60 * 60 * 1000, maxAge: 60 });
    fetchState.mode = "fail"; fetchState.calls = 0;
    const res = await dispatchFetch(u + "?_=2");
    assert.equal(fetchState.calls, 1, "B: 应先尝试网络");
    assert.equal(res.status, 200, "B: ≤24h 应回退缓存副本");
    assert.equal(res.headers.get(STALE), "true", "B: 超 max-age 回退应带 x-sw-stale: true");
    assert.equal(await res.text(), '{"v":"B-2h"}', "B: body 逐位一致");
  }

  // ── C. 超 24h(#469 实案 14 天): 不冒充成功 ──
  {
    const u = ORIGIN + "/data/board_etf_map.json";
    prime(cacheStub, u, '{"v":"C-14d"}', { ageMs: 14 * DAY, maxAge: 14400 });
    fetchState.mode = "fail"; fetchState.calls = 0;
    const res = await dispatchFetch(u + "?_=3");
    assert.equal(fetchState.calls, 1, "C: 应先尝试网络");
    assert.equal(res.type, "error", "C: 超 24h 应 Response.error 不冒充成功");
    assert.equal(res.status, 0, "C: error 响应 status=0");
  }

  // ── D. 新鲜度无法判定(无 SW_CACHED_AT 且无 Date 头): 不冒充成功 ──
  {
    const u = ORIGIN + "/data/etf_score_list.json";
    prime(cacheStub, u, '{"v":"D-unknown"}', { maxAge: 3600 });
    fetchState.mode = "fail"; fetchState.calls = 0;
    const res = await dispatchFetch(u + "?_=4");
    assert.equal(res.type, "error", "D: 无法判定年龄应 Response.error");
  }

  // ── H. SW_CACHED_AT 丢失回退 Date 头: 2h 前 Date → 超龄≤24h → 回退带警示 ──
  {
    const u = ORIGIN + "/data/daily_brief.json";
    prime(cacheStub, u, '{"v":"H-date2h"}', { dateMs: 2 * 60 * 60 * 1000, maxAge: 60 });
    fetchState.mode = "fail"; fetchState.calls = 0;
    const res = await dispatchFetch(u + "?_=5");
    assert.equal(res.status, 200, "H: Date 头兜底可判定且 ≤24h 应回退");
    assert.equal(res.headers.get(STALE), "true", "H: Date 兜底判定超 max-age 应回退带警示");
    assert.equal(await res.text(), '{"v":"H-date2h"}', "H: body 逐位一致");
  }

  // ── F1. 同族 intraday_snapshot 分支: 25h 前旧缓存 + 网络失败 → 不冒充成功 ──
  {
    const u = ORIGIN + "/data/intraday_snapshot.json";
    prime(cacheStub, u, '{"v":"F1-25h"}', { ageMs: 25 * 60 * 60 * 1000 });
    fetchState.mode = "fail"; fetchState.calls = 0;
    const res = await dispatchFetch(u);
    assert.equal(fetchState.calls, 1, "F1: intraday 分支应先走网络");
    assert.equal(res.type, "error", "F1: 25h 旧快照不应冒充成功");
  }

  // ── F2. 同族 intraday_snapshot 分支: 10min 前缓存(无 cache-control) + 网络失败 → 回退带警示 ──
  {
    const u = ORIGIN + "/data/intraday_snapshot.json";
    cacheStub.map.delete(u);
    prime(cacheStub, u, '{"v":"F2-10min"}', { ageMs: 10 * 60 * 1000 });
    fetchState.mode = "fail"; fetchState.calls = 0;
    const res = await dispatchFetch(u);
    assert.equal(res.status, 200, "F2: ≤24h 应回退缓存");
    assert.equal(res.headers.get(STALE), "true", "F2: max-age 缺失(=0)视为超龄, 回退应带警示");
    assert.equal(await res.text(), '{"v":"F2-10min"}', "F2: body 逐位一致");
  }

  // ── G. 无缓存且网络失败 → Response.error(既有行为回归) ──
  {
    fetchState.mode = "fail"; fetchState.calls = 0;
    const res = await dispatchFetch(ORIGIN + "/data/concepts.json?_=7");
    assert.equal(res.type, "error", "G: 无缓存网络失败应 Response.error");
  }

  // ── E. 回归: 网络成功原样返回 + 写缓存(去 query 键 + x-sw-cached-at 戳) ──
  {
    const u = ORIGIN + "/data/simtrade.json";
    cacheStub.map.delete(u);
    fetchState.mode = "ok"; fetchState.body = '{"v":"E-net"}'; fetchState.calls = 0;
    const res = await dispatchFetch(u + "?_=8");
    assert.equal(res.status, 200, "E: 网络成功原样返回");
    assert.equal(await res.text(), '{"v":"E-net"}', "E: 网络成功 body 原样");
    assert.equal(res.headers.get(STALE), null, "E: 网络成功响应不应带警示头");
    await tick(); // _putStamped 是 fire-and-forget, 等一拍再查缓存
    const stored = cacheStub.map.get(u);
    assert.ok(stored, "E: 网络成功应写缓存(键去 query)");
    assert.ok(parseInt(stored.headers.get(STAMP) || "0", 10) > 0, "E: 写入副本应带 x-sw-cached-at 戳");
    assert.equal(stored.headers.get("cache-control"), "max-age=3600", "E: 写入副本保留 Cache-Control(C1 单一事实源)");
  }

  console.log("sw_stale_cache_fix_20261231.cjs: 9/9 断言全过(A TTL快路径/B ≤24h带警示/C 超24h拒绝/D 无法判定拒绝/H Date头兜底/F1-F2 同族intraday/G 无缓存回归/E 写缓存回归)");
})().catch((err) => { console.error(err); process.exit(1); });
