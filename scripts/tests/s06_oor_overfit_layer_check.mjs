// #413 F1(2026-12-22 审查返修) app.js overfit 聚合层 S06 超覆盖延续机检(node, 无浏览器)。
// 由 scripts/tests/test_413_s06_oor_continuation_20261222.py 通过 `node <本文件>` 调用;
// 退出码 0 = 全过, 1 = 有 FAIL。
// 背景: 现有 14 用例全在 common.js 判定层, app.js overfit 聚合层(_ovAggregateRecent)零覆盖 ——
// 正是 F1 漏网原因: _ovBidList 纳入延续基座(legacy new15)后 s6Sets 容器仍只初始化 {a9,new14},
// s6Sets[bid][key]=true 抛 TypeError 被函数尾 catch 吞成 return null, overfit 整卡静默回退老 bank。
// 方法 = check_posrating_parity.mjs 同精神: 把 app.js/common.js 真实源码函数体切片提取进 vm 沙箱执行,
// 验的就是上线代码本身(不写第二份实现, §5.4⑦)。
// 复现: node scripts/tests/s06_oor_overfit_layer_check.mjs
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..", "..");

// ---------- sliceDecl(与 check_posrating_parity.mjs 同一工具的副本, 测试专用) ----------
function sliceDecl(src, name) {
  const pats = [
    new RegExp(`(?:^|\\n)\\s*(?:async\\s+)?function\\s+${name}\\s*\\(`),
    new RegExp(`(?:^|\\n)\\s*(?:var|const|let)\\s+${name}\\s*=`),
  ];
  let start = -1, kind = null;
  for (let i = 0; i < pats.length; i++) {
    const m = src.match(pats[i]);
    if (m) { start = m.index + (/^\n/.test(m[0]) ? 1 : 0); kind = i === 0 ? "fn" : "decl"; break; }
  }
  if (start < 0) return null;
  let inS = null, esc = false;
  function scanBlock(from, openCh) {
    let depth = 0, j = from;
    for (; j < src.length; j++) {
      const c = src[j], n = src[j + 1];
      if (inS === "//") { if (c === "\n") inS = null; continue; }
      if (inS === "/*") { if (c === "*" && n === "/") { inS = null; j++; } continue; }
      if (inS === "'" || inS === '"' || inS === "`") { if (esc) { esc = false; continue; } if (c === "\\") { esc = true; continue; } if (c === inS) inS = null; continue; }
      if (c === "'" || c === '"' || c === "`") { inS = c; continue; }
      if (c === "/" && n === "/") { inS = "//"; j++; continue; }
      if (c === "/" && n === "*") { inS = "/*"; j++; continue; }
      if (c === openCh) depth++;
      else if (c === (openCh === "(" ? ")" : openCh === "{" ? "}" : "]")) { depth--; if (depth === 0) return j; }
    }
    return -1;
  }
  let bodyEnd = -1;
  if (kind === "fn") {
    let p = src.indexOf("(", start);
    if (p < 0) return null;
    const pEnd = scanBlock(p, "(");
    if (pEnd < 0) return null;
    let b = pEnd + 1;
    while (b < src.length && /\s/.test(src[b])) b++;
    if (src[b] !== "{") return null;
    bodyEnd = scanBlock(b, "{");
    if (bodyEnd < 0) return null;
    return src.slice(start, bodyEnd + 1);
  }
  let p = start;
  while (p < src.length && !"([{".includes(src[p])) p++;
  if (p >= src.length) return null;
  const openCh = src[p];
  bodyEnd = scanBlock(p, openCh);
  if (bodyEnd < 0) return null;
  let end = bodyEnd + 1;
  while (end < src.length && /\s/.test(src[end])) { if (src[end] === ";") { end++; break; } end++; }
  return src.slice(start, end);
}

// ---------- 沙箱: common.js S06 判定层 + app.js overfit 聚合层, 全部真实切片 ----------
const commonSrc = fs.readFileSync(path.join(ROOT, "static-site/common.js"), "utf8");
const appSrc = fs.readFileSync(path.join(ROOT, "static-site/app.js"), "utf8");
const COMMON_SYMBOLS = [
  "_TDS_S06_MODE_ID",
  "_KELLY_FADE_LEGACY_SPECS", "_KELLY_FADE_FRONT_KEY_ORDER", "_KELLY_FADE_GATE_KEY_ORDER",
  "_KELLY_FADE_T1_KEYS", "_KELLY_FADE_ALL_KEYS",
  "_tdsFadeSpecHit", "_KELLY_FADE_MODE_PRESETS", "_tdsFadeModeById",
  "_tdsS06NormalizeDate", "_tdsS06BaseForDate", "_tdsS06ContinuationBaseId", "_tdsS06FiltersForDate",
  "_tdsS06Status",
];
const APP_SYMBOLS = [
  "_OV_WINDOWS", "_OV_SURFACE_DAYS", "_OV_BT_BUY4", "_OV_SELL2",
  "_ovRiskLevel", "_ovBucketNew", "_ovBucketAdd", "_ovRecentRowFiltered",
  "_ovRolling", "_ovRoundHalfEven", "_ovValidNumber", "_ovDailyAssessment",
  "_ovDeriveDaily", "_ovTrim", "_ovTrimObj", "_ovAggregateRecent",
];
const ctx = vm.createContext({ console, JSON, Math, Date, isFinite, parseFloat, parseInt, String, Number, Boolean, Array, Object, Map, Set, Promise, NaN, Infinity, undefined });
const missing = [];
for (const [src, list, rel] of [[commonSrc, COMMON_SYMBOLS, "common.js"], [appSrc, APP_SYMBOLS, "app.js"]]) {
  for (const name of list) {
    const code = sliceDecl(src, name);
    if (code == null) { missing.push(`${rel}#${name}`); continue; }
    try { vm.runInContext(code, ctx, { filename: `${rel}::${name}` }); }
    catch (e) { console.log(`FAIL 沙箱eval ${rel}#${name}: ${e.message}`); process.exit(1); }
  }
}
if (missing.length) { console.log(`FAIL 符号缺失: ${missing.join(", ")}`); process.exit(1); }
// S06 沙箱态(与 check_posrating_parity.mjs 同构)+ window 别名(app.js 用 window._tdsS06Status)
vm.runInContext(`
  var _tdsS06State = null;
  var _tdsS06LoadErr = null;
  var _tdsS06Promise = null;
  var _tdsS06ByDate = null;
  var _tdsS06FiltersCache = null;
  globalThis.window = globalThis;
  globalThis._tdsS06Load = function (snap) {
    _tdsS06State = snap;
    _tdsS06ByDate = {};
    ((snap && snap.daily) || []).forEach(function (r) { _tdsS06ByDate[String(r.date).replace(/[^0-9]/g, "")] = r; });
    _tdsS06FiltersCache = null;
  };
`, ctx);
const loadSnapshot = (snap) => ctx._tdsS06Load(snap);
const aggregate = (recent, modeId, fadeOn, k) =>
  vm.runInContext(`_ovAggregateRecent(${JSON.stringify(recent)}, ${JSON.stringify(modeId)}, false, ${JSON.stringify(!!fadeOn)}, ${k === null ? "null" : JSON.stringify(k)})`, ctx);

// ---------- 断言工具 ----------
let fail = 0;
const check = (name, cond, extra) => {
  if (!cond) { fail++; console.log("FAIL " + name + (extra === undefined ? "" : " | " + JSON.stringify(extra))); }
  else console.log("ok   " + name);
};

// ---------- 快照 fixture: 延续基座 = legacy new15(F1 复现场景) ----------
const SNAP_LEGACY = {
  threshold: -3.5, on_base: "a9", off_base: "new14",
  coverage_start: "20100201", coverage_end: "20261218",
  current: { date: "20261218", mode: "new15", since: "20260101" },
  daily: [
    { date: "20100201", size_spread: 6.8, premise: false, effective_mode: "new14", decision_date: null },
    { date: "20261218", size_spread: -4.1, premise: true, effective_mode: "new15", decision_date: "20261217" },
  ],
};
const a9Keys = vm.runInContext("_tdsFadeModeById('a9').keys", ctx);
const n15Keys = vm.runInContext("_tdsFadeModeById('new15').keys", ctx);
const keyA9Only = a9Keys.find((k) => n15Keys.indexOf(k) < 0);      // 只在 a9 键集
const keyN15Only = n15Keys.find((k) => a9Keys.indexOf(k) < 0);    // 只在 new15 键集
if (!keyA9Only || !keyN15Only) { console.log(`FAIL 预设键集不满足判别条件(a9Only=${keyA9Only}, n15Only=${keyN15Only})`); process.exit(1); }

// 两条超覆盖行(信号日 20261219, 均为 buy 类): rowA 命中 a9 独有键, rowB 命中 new15 独有键。
// 若聚合用 new15 延续键集(正确): rowA 不拦(rowB 被拦) → 回测桶 n=2 win=1;
// 若错误地用 a9: rowB 不拦 → n=2 win=0; 若 TypeError 被吞(F1 病灶): 返回 null。
const recentOor = { rows: [
  { d: "20261219", s: "buy", t: 100, i: "a", g: "high", gr: "high", k: keyA9Only, w: [true, false], v: 1 },
  { d: "20261219", s: "buy", t: 101, i: "b", g: "high", gr: "high", k: keyN15Only, w: [false, false], v: 0 },
] };

// T1 F1 核心: contBaseId=legacy(new15) 超覆盖行 → 不崩(非 null)、走 new15 键集过滤、计 fallback
loadSnapshot(SNAP_LEGACY);
{
  const out = aggregate(recentOor, "s06", true, null);
  check("T1a legacy 延续不崩(返回非 null, 不静默回退老 bank)", out !== null && out !== undefined, { out: out === null ? "null" : "obj" });
  check("T1b 超覆盖行计入 _s6.fallback(轻标注)", out && out._s6 && out._s6.fallback === 2, out && out._s6);
  const seq = out && out.accuracy && out.accuracy.rolling && out.accuracy.rolling.backtest && out.accuracy.rolling.backtest["10"];
  const pt = seq && seq.length ? seq[seq.length - 1] : null;
  check("T1c 聚合用 new15 延续键集(rowA 存活 win=1/n=2, 非 a9 的 win=0)", pt && pt.n === 2 && pt.win_rate === 50, pt);
}

// T2 覆盖期内 bad_mode 行(行基座 new15 = legacy 预设有键集)→ 同样不崩且按 new15 键集过滤
const SNAP_BADMODE = JSON.parse(JSON.stringify(SNAP_LEGACY));
const recentBad = { rows: [
  { d: "20261218", s: "buy", t: 100, i: "a", g: "high", gr: "high", k: keyN15Only, w: [true], v: 1 },
  { d: "20261218", s: "buy", t: 101, i: "b", g: "high", gr: "high", k: keyA9Only, w: [false], v: 0 },
] };
loadSnapshot(SNAP_BADMODE);
{
  const out = aggregate(recentBad, "s06", true, null);
  const seq = out && out.accuracy && out.accuracy.rolling && out.accuracy.rolling.backtest["10"];
  const pt = seq && seq.length ? seq[seq.length - 1] : null;
  // new15 键集(正确): rowA(命中 new15 独有键)被拦, rowB 存活 w=[false] → n=1 win=0;
  // 若错误走 a9 键集: rowA 存活 w=[true] → n=1 win=100 —— win_rate 即判别器。
  check("T2 bad_mode(new15)行不崩且按 new15 键集过滤(n=1 win=0)", out && pt && pt.n === 1 && pt.win_rate === 0, { out: out === null ? "null" : "obj", pt });
}

// T3 标准快照(current.mode=a9)不回归: 正常聚合
const SNAP_A9 = { threshold: -3.5, on_base: "a9", off_base: "new14",
  coverage_start: "20100201", coverage_end: "20261218",
  current: { date: "20261218", mode: "a9", since: "20261201" },
  daily: [
    { date: "20100201", size_spread: 6.8, premise: false, effective_mode: "new14", decision_date: null },
    { date: "20261218", size_spread: -4.1, premise: true, effective_mode: "a9", decision_date: "20261217" },
  ] };
loadSnapshot(SNAP_A9);
{
  const out = aggregate(recentOor, "s06", true, null);
  const seq = out && out.accuracy && out.accuracy.rolling && out.accuracy.rolling.backtest["10"];
  const pt = seq && seq.length ? seq[seq.length - 1] : null;
  // a9 延续: rowB(a9 独有键)存活 → win=0/n=2? rowA 命中 a9 键集被拦, rowB 不命中 a9 → 存活, w=[false,false] → win=0/n=2
  check("T3 标准 a9 延续聚合正常(a9 键集, rowB 存活 win=0/n=2)", out && out._s6 && out._s6.fallback === 2 && pt && pt.n === 2 && pt.win_rate === 0, pt);
}

// T4 退化链末级: current.mode/末行均未知 → contBaseId=null → offBaseId(new14)兜底, 仍不崩
const SNAP_DEG = { threshold: -3.5, on_base: "a9", off_base: "new14",
  coverage_start: "20100201", coverage_end: "20261218",
  current: { date: "20261218", mode: "new99", since: "20260101" },
  daily: [
    { date: "20100201", size_spread: 6.8, premise: false, effective_mode: "new14", decision_date: null },
    { date: "20261218", size_spread: -4.1, premise: true, effective_mode: "new99", decision_date: "20261217" },
  ] };
loadSnapshot(SNAP_DEG);
{
  const out = aggregate(recentOor, "s06", true, null);
  check("T4 双源未知退化 off_base 兜底仍不崩(非 null)", out !== null && out !== undefined, { out: out === null ? "null" : "obj" });
}

if (fail) { console.log(`RESULT FAIL (${fail})`); process.exit(1); }
console.log("ALLPASS");
