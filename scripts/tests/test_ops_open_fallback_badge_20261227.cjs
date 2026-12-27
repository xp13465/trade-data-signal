"use strict";

// #451 审查非阻断①:持仓表「开盘价兜底(09:50无bar)」角标判据单测。
// 关键区分:兜底成交 fill_rule='backfill_etf_open';open_0930 回切模式(fill_rule='open_0930')
// 与 12-03 legacy 旧账的 price_kind 也是 'open',不能按 buy_price_kind==='open' 判。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

const ROOT = path.resolve(__dirname, "../..");
const opsSrc = fs.readFileSync(path.join(ROOT, "static-site/admin/ops.js"), "utf8");
const exportSrc = fs.readFileSync(path.join(ROOT, "scripts/export_sim_trade.py"), "utf8");

function extractFunction(source, name) {
  const matches = [...source.matchAll(new RegExp("\\bfunction\\s+" + name + "\\s*\\(", "g"))];
  assert.equal(matches.length, 1, "唯一函数锚点: " + name);
  const start = matches[0].index;
  for (let end = source.indexOf("}", start); end >= 0; end = source.indexOf("}", end + 1)) {
    const code = source.slice(start, end + 1);
    try {
      new vm.Script(code);
      return code;
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
    }
  }
  throw new Error("无法提取生产函数: " + name);
}

const fnSource = extractFunction(opsSrc, "isOpenFallbackFillRule");
const isOpenFallbackFillRule = new Function(fnSource + "; return isOpenFallbackFillRule;")();

test("兜底成交(backfill_etf_open)判真", () => {
  assert.equal(isOpenFallbackFillRule({
    buy_fill_rule: "backfill_etf_open",
    buy_feasibility_status: "unverified_no_bar",
    buy_price_kind: "open",
    buy_execution_mode: "quote_at_action",
  }), true);
});

test("open_0930 回切模式不算兜底(同 price_kind=open 但 fill_rule=open_0930)", () => {
  assert.equal(isOpenFallbackFillRule({
    buy_fill_rule: "open_0930",
    buy_feasibility_status: "unverified_no_bar",
    buy_price_kind: "open",
    buy_execution_mode: "open_0930",
  }), false);
});

test("legacy 旧账不算兜底(字段全空)", () => {
  assert.equal(isOpenFallbackFillRule({
    buy_fill_rule: null,
    buy_feasibility_status: null,
    buy_price_kind: "open",
    buy_execution_mode: null,
  }), false);
});

test("常规时点现价成交不算兜底", () => {
  assert.equal(isOpenFallbackFillRule({
    buy_fill_rule: "quote_at_action",
    buy_price_kind: "intraday",
    buy_execution_mode: "quote_at_action",
  }), false);
});

test("空对象/undefined 不炸且判假", () => {
  assert.equal(isOpenFallbackFillRule({}), false);
  assert.equal(isOpenFallbackFillRule(undefined), false);
  assert.equal(isOpenFallbackFillRule(null), false);
});

test("持仓角标判据已改为消费 fill_rule,不再按 buy_price_kind 判", () => {
  const m = opsSrc.match(/const isOpenFallbackPos = [^\n]+/);
  assert.ok(m, "找到 isOpenFallbackPos 定义");
  assert.match(m[0], /isOpenFallbackFillRule\(p\)/, "判据必须复用纯函数");
  assert.doesNotMatch(m[0], /buy_price_kind/, "不得再用 buy_price_kind 判兜底");
});

test("服务端 export 确实产出角标消费的两个字段", () => {
  assert.match(exportSrc, /"buy_fill_rule":/, "export 导出 buy_fill_rule");
  assert.match(exportSrc, /"buy_feasibility_status":/, "export 导出 buy_feasibility_status");
});
