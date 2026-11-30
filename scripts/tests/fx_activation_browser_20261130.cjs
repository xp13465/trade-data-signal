"use strict";
// FX 激活态(v1.1.22)守卫行为: 直接从生产 app.js 抽取契约常量 + _guardFxPayload 真实函数执行。
// 激活判据 = 导出产物里的保留键 `_fx_activation="active"`(与后端开关同源; 前端无常量开关)。
// 覆盖: active 放行已核验行 / 旧契约行屏蔽 / 无契约历史行保持 / 缺标记或 inactive 整体屏蔽 /
//       alert+summary 契约门 / extras 恢复 / 回退路径。
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const test = require("node:test"), assert = require("node:assert/strict");

const root = path.resolve(__dirname, "../..");
const src = fs.readFileSync(path.join(root, "static-site/app.js"), "utf8");
const VERIFIED = "fx-cnh-verified-v1";

const consts = [...src.matchAll(/^const _FX_VERIFIED_SCORE_VERSION = .*;$/gm)].map(m => m[0]).join("\n");
assert.ok(consts.includes(`const _FX_VERIFIED_SCORE_VERSION = "${VERIFIED}";`));
assert.ok(!src.includes("const _FX_ACTIVATION_ENABLED"), "前端不得再有硬编码激活开关(F8)");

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
const ACTIVE = { _fx_activation: "active" };
const INACTIVE = { _fx_activation: "inactive" };

test("F0 inactive / 缺标记时整体屏蔽(回退路径, 静态缓存旧 verified 值也不放行)", () => {
  const verifiedRow = { value: 55.5, components: verified() };
  for (const marker of [INACTIVE, {}, { fx_activation: "inactive" }]) {
    const out = guard("overview.json", { ...marker, today: { scores: { cross_market: verifiedRow } } });
    assert.equal(out.today.scores.cross_market.value, null, JSON.stringify(marker));
  }
  const alert = guard("alert.json", { ...ACTIVE, fx_contract: "fx-excluded-v1",
    high: { score: 99, triggered: true }, low: { score: 99, triggered: true } });
  assert.equal(alert.high.score, null, "激活标记 + 旧契约包仍须屏蔽");
});

test("F1 verified 行放行, 旧契约行屏蔽, 无契约历史行保持", () => {
  const payload = { ...ACTIVE,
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

test("F2 alert/summary 顶层契约门", () => {
  const markedAlert = guard("alert.json", { ...ACTIVE, fx_contract: "fx-excluded-v1",
    high: { score: 99, triggered: true }, low: { score: 99, triggered: true } });
  assert.equal(markedAlert.high.score, null);
  assert.equal(markedAlert.high.triggered, false);

  const verifiedAlert = guard("alert.json", { ...ACTIVE, fx_contract: VERIFIED, availability: "available",
    high: { score: 77.7, triggered: true }, low: { score: 20, triggered: false } });
  assert.equal(verifiedAlert.high.score, 77.7);
  assert.equal(verifiedAlert.high.triggered, true);

  const oldSummary = guard("summary.json", { ...ACTIVE, fx_contract: "fx-excluded-v1", fear_greed_value: 99, buy_count: 9 });
  assert.equal(oldSummary.fear_greed_value, null);
  assert.equal(oldSummary.buy_count, null);

  const okSummary = guard("summary.json", { ...ACTIVE, fx_contract: VERIFIED, fear_greed_value: 55.3, buy_count: 3 });
  assert.equal(okSummary.fear_greed_value, 55.3);
  assert.equal(okSummary.buy_count, 3);
});

test("F3 summary_history 逐条契约门", () => {
  const data = { ...ACTIVE, items: [
    { date: "20261127", fx_contract: VERIFIED, fear_greed_value: 55.3 },
    { date: "20261120", fx_contract: "fx-excluded-v1", fear_greed_value: 99 },
  ] };
  const out = guard("summary_history.json", data);
  assert.equal(out.items[0].fear_greed_value, 55.3);
  assert.equal(out.items[1].fear_greed_value, null);
});

test("F4 激活态 extras/s.* 信号恢复", () => {
  const global = { ...ACTIVE, extras: { usdcnh: [{ date: "20261127", value: 6.6551 }] },
    extras_signals: { usdcnh: [] }, indices: {} };
  const out = guard("global-all.json", global);
  assert.equal(out.extras.usdcnh.length, 1);
  const boot = { ...ACTIVE, signals_today: [
    { index_id: "s.cross_market", signal: "buy", reason: "情绪分=30[中性]" },
    { index_id: "s.fear_greed", signal: "sell", reason: "x" },
    { index_id: "sh", signal: "buy", reason: "情绪分=30[中性]" }] };
  const b = guard("boot.json", boot);
  assert.deepEqual(b.signals_today.map(r => r.index_id), ["s.cross_market", "s.fear_greed", "sh"]);
  assert.equal(b.signals_today[2].reason, "情绪分=30[中性]");  // 不再剥离情绪分软注释
});