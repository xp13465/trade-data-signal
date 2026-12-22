// #413(2026-12-22) S06 超覆盖兜底=快照最新口径延续 机检(node, 无浏览器)。
// 由 scripts/tests/test_413_s06_oor_continuation_20261222.py 通过 `node <本文件>` 调用;
// 退出码 0 = 全过(或仅真实快照层 SKIP-REAL), 1 = 有 FAIL。
// 方法 = check_posrating_parity.mjs 同精神: 把 common.js 真实源码函数体切片提取进 vm 沙箱执行,
// 验的就是上线代码本身(不写第二份实现, §5.4⑦)。
// 覆盖两层:
//  ① 合成快照层(无外部数据依赖, CI 可跑):
//     - 超覆盖(日期 > coverage_end)兜底 base = 快照 current.mode 延续(12-21 病灶复现:
//       旧口径 base=off_base(new14), 新口径 base=current.mode(a9) —— 「可买=可以仿真买」两套口径消除);
//     - 「外推键集 == 快照末行键集」语义: filters(超覆盖日) 与 filters(coverage_end 末行日) 逐键一致
//       (= 快照次日写入行将携带的键集; 注: 若次日真发生基座切换, 快照重生后自然覆盖, 延续口径
//       是快照未更新窗口内的最优口径 —— T 日收盘判定 T+1 生效, 切换本就只能等快照重生);
//     - 三级退化链: current.mode 未知 → 按日行末行 effective_mode; 两者都不可用 → off_base fail-safe
//       (ok:true 兜底过滤, 绝不白屏/JS 崩);
//     - 覆盖期之前(日期 < coverage_start)维持 off_base 旧行为(§23.7 历史口径冻结);
//     - 不回归: 覆盖期内正常行 / 覆盖期内缺行 no_row / legacy 基座延续(preset 有键集照用)。
//  ② 真实快照层(本机/云上有 static-site/data/kelly_mode_s06_state.json 才跑; CI 无该 gitignored 产物,
//     打印 SKIP-REAL 不算失败——skip 可见非静默):
//     真文件断言 current.mode == 末行 effective_mode(生成器两源一致)且超覆盖外推 base == current.mode、
//     filters(次日) == filters(coverage_end)。日期全部取自快照字段本身, 不写死日期字面量(L51 时敏)。
// 复现: node scripts/tests/s06_oor_continuation_check.mjs   (或 S06_JSON=/绝对路径 node ...)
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

// ---------- 沙箱构建 ----------
const COMMON_SYMBOLS = [
  "_KELLY_FADE_LEGACY_SPECS", "_KELLY_FADE_FRONT_KEY_ORDER", "_KELLY_FADE_GATE_KEY_ORDER",
  "_KELLY_FADE_T1_KEYS", "_KELLY_FADE_ALL_KEYS",
  "_tdsFadeSpecHit", "_KELLY_FADE_MODE_PRESETS", "_tdsFadeModeById",
  "_tdsS06NormalizeDate", "_tdsS06BaseForDate", "_tdsS06ContinuationBaseId", "_tdsS06FiltersForDate",
];
const commonSrc = fs.readFileSync(path.join(ROOT, "static-site/common.js"), "utf8");
const ctx = vm.createContext({ console, JSON, Math, Date, isFinite, parseFloat, parseInt, String, Number, Boolean, Array, Object, Map, Set, Promise, NaN, Infinity, undefined });
const missing = [];
for (const name of COMMON_SYMBOLS) {
  const code = sliceDecl(commonSrc, name);
  if (code == null) { missing.push(name); continue; }
  try { vm.runInContext(code, ctx, { filename: `common.js::${name}` }); }
  catch (e) { console.log(`FAIL 沙箱eval common.js#${name}: ${e.message}`); process.exit(1); }
}
if (missing.length) { console.log(`FAIL common.js 符号缺失: ${missing.join(", ")}`); process.exit(1); }
// S06 沙箱态(与 check_posrating_parity.mjs 同构)
vm.runInContext(`
  var _tdsS06State = null;
  var _tdsS06ByDate = null;
  var _tdsS06FiltersCache = null;
`, ctx);

function loadSnapshot(snap) {
  ctx._tdsS06Load(snap);
}
vm.runInContext(`
  globalThis._tdsS06Load = function (snap) {
    _tdsS06State = snap;
    _tdsS06ByDate = {};
    ((snap && snap.daily) || []).forEach(function (r) { _tdsS06ByDate[String(r.date).replace(/[^0-9]/g, "")] = r; });
    _tdsS06FiltersCache = null;
  };
`, ctx);
const baseFor = (d) => vm.runInContext(`_tdsS06BaseForDate(${JSON.stringify(d)})`, ctx);
const filtersFor = (d) => vm.runInContext(`_tdsS06FiltersForDate(${JSON.stringify(d)})`, ctx);

// ---------- 断言工具 ----------
let fail = 0;
const check = (name, cond, extra) => {
  if (!cond) { fail++; console.log("FAIL " + name + (extra === undefined ? "" : " | " + JSON.stringify(extra))); }
  else console.log("ok   " + name);
};
const sameKeys = (a, b) => {
  if (a == null || b == null) return false;
  const ka = Object.keys(a).filter((k) => a[k]).sort(), kb = Object.keys(b).filter((k) => b[k]).sort();
  return JSON.stringify(ka) === JSON.stringify(kb);
};

// ---------- ① 合成快照层 ----------
// 12-21 病灶复现场景: 快照仍是 12-18 版(coverage_end=20261218), 当日信号 20261221。
const SNAP = {
  threshold: -3.5, on_base: "a9", off_base: "new14",
  coverage_start: "20100201", coverage_end: "20261218",
  current: { date: "20261218", mode: "a9", since: "20261201" },
  daily: [
    { date: "20100201", size_spread: 6.8, premise: false, effective_mode: "new14", decision_date: null },
    { date: "20261217", size_spread: -4.0, premise: true, effective_mode: "a9", decision_date: "20261216" },
    { date: "20261218", size_spread: -4.1, premise: true, effective_mode: "a9", decision_date: "20261217" },
  ],
};
loadSnapshot(SNAP);

// A1 超覆盖 → 延续 current.mode(a9), 不再是旧口径 off_base(new14) —— 12-21 病灶根治点
{
  const r = baseFor("20261221");
  check("A1 超覆盖外推 base=current.mode(a9) 非 off_base(new14)",
    r && r.ok === true && r.base === "a9" && r.reason === "out_of_range_fallback", r);
}
// A2 「外推键集 == 快照末行键集」(= 次日写入行将携带的键集)
{
  const f1 = filtersFor("20261221"), f2 = filtersFor("20261218");
  check("A2 filters(超覆盖日) == filters(coverage_end 末行日) 逐键一致", sameKeys(f1, f2),
    { oor: f1 && Object.keys(f1).filter((k) => f1[k]).length, end: f2 && Object.keys(f2).filter((k) => f2[k]).length });
}
// A3 更远的未来日期同样延续
check("A3 远未来日期同样延续 a9", (baseFor("20271231") || {}).base === "a9");
// A4 覆盖期之前(早于 coverage_start)维持 off_base 旧行为(§23.7)
{
  const r = baseFor("20090101");
  check("A4 覆盖期之前 base=off_base(new14) 旧行为", r && r.ok === true && r.base === "new14" && r.reason === "out_of_range_fallback", r);
}
// A5 覆盖期内正常行不回归
{
  const r = baseFor("20261217");
  check("A5 覆盖期内正常行 base=a9 无兜底 reason", r && r.ok === true && r.base === "a9" && r.reason === undefined, r);
}
// A6 覆盖期内缺行 → no_row fail-open 不回归
{
  const r = baseFor("20100601");
  check("A6 覆盖期内缺行 no_row", r && r.ok === false && r.reason === "no_row", r);
}
// A7 三级退化链: current 缺失 → 末行 effective_mode
{
  const s = JSON.parse(JSON.stringify(SNAP)); delete s.current;
  loadSnapshot(s);
  check("A7a current 缺失 → 末行 a9", (baseFor("20261221") || {}).base === "a9");
}
// A7b current.mode 未知值 → 末行
{
  const s = JSON.parse(JSON.stringify(SNAP)); s.current.mode = "new99";
  loadSnapshot(s);
  check("A7b current.mode 未知 → 末行 a9", (baseFor("20261221") || {}).base === "a9");
}
// A7c current + 末行都未知 → off_base fail-safe(不白屏不崩, ok:true 兜底过滤)
{
  const s = JSON.parse(JSON.stringify(SNAP));
  s.current.mode = "new99"; s.daily[s.daily.length - 1].effective_mode = "new99";
  loadSnapshot(s);
  const r = baseFor("20261221");
  check("A7c 双源都未知 → off_base fail-safe ok:true", r && r.ok === true && r.base === "new14", r);
}
// A7d daily 为空 + current 缺失 → off_base fail-safe
{
  const s = JSON.parse(JSON.stringify(SNAP)); delete s.current; s.daily = [];
  loadSnapshot(s);
  const r = baseFor("20261221");
  check("A7d daily 空+current 缺 → off_base fail-safe", r && r.ok === true && r.base === "new14", r);
}
// A8 legacy 基座延续: current.mode=new15(预设含键集) → 照用其键集
{
  const s = JSON.parse(JSON.stringify(SNAP)); s.current.mode = "new15";
  s.daily[s.daily.length - 1].effective_mode = "new15";
  loadSnapshot(s);
  const r = baseFor("20261221");
  const f1 = filtersFor("20261221");
  const p15 = vm.runInContext("_tdsFadeModeById('new15')", ctx);
  const expKeys = (p15 && p15.keys || []).slice().sort().join(",");
  const gotKeys = f1 ? Object.keys(f1).filter((k) => f1[k]).sort().join(",") : null;
  check("A8 legacy 延续 new15 键集逐键一致", r && r.base === "new15" && gotKeys === expKeys, { r, gotKeys, expKeys });
}
// 恢复标准快照供真实层前置(避免顺序污染)
loadSnapshot(SNAP);

// ---------- ② 真实快照层(gitignored 产物, 缺失 SKIP-REAL) ----------
const candPaths = [
  process.env.S06_JSON,
  path.join(ROOT, "static-site", "data", "kelly_mode_s06_state.json"),
  "/Users/linhuichen/code/trade/static-site/data/kelly_mode_s06_state.json",
].filter(Boolean);
let realPath = null;
for (const p of candPaths) { if (fs.existsSync(p)) { realPath = p; break; } }
if (!realPath) {
  console.log("SKIP-REAL 真实快照未找到(" + candPaths.join(" | ") + ") —— 合成层已全过即本层跳过(CI 无 gitignored 产物)");
} else {
  const snap = JSON.parse(fs.readFileSync(realPath, "utf8"));
  loadSnapshot(snap);
  const ce = String(snap.coverage_end);
  const lastRow = snap.daily[snap.daily.length - 1];
  const curMode = snap.current && snap.current.mode;
  // 两源一致性(生成器契约: current 与末行同源一致)
  check("R1 真实快照 current.mode == 末行 effective_mode", curMode === lastRow.effective_mode,
    { curMode, last: lastRow.effective_mode });
  // 次日(超覆盖第一个自然日)外推 == current.mode
  const nextDay = String(Number(ce) + 1);   // YYYYMMDD 数值+1, 仅供">coverage_end"比较用
  const r = baseFor(nextDay);
  check("R2 真实快照超覆盖外推 base == current.mode", r && r.ok === true && r.base === curMode, { r, curMode, ce });
  // 外推键集 == 末行键集
  const f1 = filtersFor(nextDay), f2 = filtersFor(ce);
  check("R3 filters(次日) == filters(coverage_end) 逐键一致", sameKeys(f1, f2),
    { oor: f1 && Object.keys(f1).filter((k) => f1[k]).length, end: f2 && Object.keys(f2).filter((k) => f2[k]).length });
}

if (fail) { console.log(`RESULT FAIL (${fail})`); process.exit(1); }
console.log("ALLPASS");
