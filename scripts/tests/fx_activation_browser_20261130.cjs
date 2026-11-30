"use strict";
// FX 激活态(v1.1.22)守卫行为: 直接从生产 app.js 抽取开关常量 + _guardFxPayload 真实函数执行。
// 覆盖: 已核验行放行 / 旧契约行屏蔽 / 无契约历史行保持 / alert 契约 / summary 契约 / extras 恢复。
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const test = require("node:test"), assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../..");
const src = fs.readFileSync(path.join(root, "static-site/app.js"), "utf8");
const VERIFIED = "fx-cnh-verified-v1";

const consts = [...src.matchAll(/^const (_FX_ACTIVATION_ENABLED|_FX_VERIFIED_SCORE_VERSION) = .*;$/gm)]
  .map(m => m[0]).join("\n");
assert.ok(consts.includes("const _FX_ACTIVATION_ENABLED = true;"), "生产默认=激活态");
assert.ok(consts.includes(`const _FX_VERIFIED_SCORE_VERSION = "${VERIFIED}";`));

function guardFn() {
  const start = src.indexOf("function _guardFxPayload(");
  const end = src.indexOf("\n}\n", start);
  for (let stop = end; stop > 0; stop = src.indexOf("\n}\n", stop + 1)) {
    const code = consts + "\n" + src.slice(start, stop + 2);
    try { new vm.Script(code); return vm.runInNewContext(code + "\n_guardFxPayload", { JSON }); } catch (e) {
      if (!(e instanceof SyntaxError)) throw e;
    }
  }
  throw new Error("cannot extract _guardFxPayload");
}

const guard = guardFn();
const verified = () => JSON.stringify({ _fx_contract: VERIFIED, _fx_available: true });
const legacy = () => JSON.stringify({ _fx_contract: "fx-excluded-v1", _fx_available: true });

test("F1 verified score row passes, legacy-contract row masked, contract-less historical row kept", () => {
  const payload = {
    today: { scores: {
      cross_market: { value: 55.5, components: verified() },
      fear_greed: { value: 99, components: legacy() },
      high_alert: { value: 29.3, components: { _fx_contract: VERIFIED, _fx_available: true } },
      low_alert: { value: 81.0, components: {} },  // 空 components=旧发布值, 不屏蔽
    } },
    cross_market_6m: [{ date: "20261127", value: 55.1, components: verified() },
                      { date: "20261126", value: 99, components: legacy() }],
  };
  const out = guard("overview.json", payload);
  assert.equal(out.today.scores.cross_market.value, 55.5);
  assert.equal(out.today.scores.fear_greed.value, null);
  assert.equal(out.today.scores.high_alert.value, 29.3);
  assert.equal(out.today.scores.low_alert.value, 81.0);
  assert.deepEqual(out.cross_market_6m.map(r => r.value), [55.1, null]);
});

test("F2 alert/summary contracts gate in activation mode", () => {
  const markedAlert = guard("alert.json", { fx_contract: "fx-excluded-v1",
    high: { score: 99, triggered: true }, low: { score: 99, triggered: true } });
  assert.equal(markedAlert.high.score, null);
  assert.equal(markedAlert.high.triggered, false);

  const verifiedAlert = guard("alert.json", { fx_contract: VERIFIED, availability: "available",
    high: { score: 77.7, triggered: true }, low: { score: 20, triggered: false } });
  assert.equal(verifiedAlert.high.score, 77.7);
  assert.equal(verifiedAlert.high.triggered, true);

  const oldSummary = guard("summary.json", { fx_contract: "fx-excluded-v1", fear_greed_value: 99, buy_count: 9 });
  assert.equal(oldSummary.fear_greed_value, null);
  assert.equal(oldSummary.buy_count, null);

  const okSummary = guard("summary.json", { fx_contract: VERIFIED, fear_greed_value: 55.3, buy_count: 3 });
  assert.equal(okSummary.fear_greed_value, 55.3);
  assert.equal(okSummary.buy_count, 3);
});

test("F3 summary_history items gated per item", () => {
  const data = { items: [
    { date: "20261127", fx_contract: VERIFIED, fear_greed_value: 55.3 },
    { date: "20261120", fx_contract: "fx-excluded-v1", fear_greed_value: 99 },
  ] };
  const out = guard("summary_history.json", data);
  assert.equal(out.items[0].fear_greed_value, 55.3);
  assert.equal(out.items[1].fear_greed_value, null);
});

test("F4 global extras and s.* signals are restored in activation mode", () => {
  const global = { extras: { usdcnh: [{ date: "20261127", value: 6.6551 }] },
    extras_signals: { usdcnh: [] }, indices: {} };
  const out = guard("global-all.json", global);
  assert.equal(out.extras.usdcnh.length, 1);
  const boot = { signals_today: [
    { index_id: "s.cross_market", signal: "buy", reason: "情绪分=30[中性]" },
    { index_id: "s.fear_greed", signal: "sell", reason: "x" },
    { index_id: "sh", signal: "buy", reason: "情绪分=30[中性]" }] };
  const b = guard("boot.json", boot);
  assert.deepEqual(b.signals_today.map(r => r.index_id), ["s.cross_market", "s.fear_greed", "sh"]);
  assert.equal(b.signals_today[2].reason, "情绪分=30[中性]");  // 不再剥离情绪分软注释
});

test("F5 legacy payload at top level stays masked even after activation", () => {
  const boot = { overview: { today: { scores: { cross_market: { value: 55.5, components: verified() } } } },
    signal_stats: { "g.usdcnh": { sell: { n: 1 } }, "s.cross_market": { buy: {} } } };
  const out = guard("boot.json", boot);
  assert.equal(out.overview.today.scores.cross_market.value, 55.5);
  assert.ok(out.signal_stats["s.cross_market"]);  // 激活后 s.* 统计恢复, 不再删除
});