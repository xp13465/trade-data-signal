# -*- coding: utf-8 -*-
"""nextday_exec 假价根治测试(2026-12-23)。

背景(实测依据,报告 /tmp/agent-progress-sim-nobuy-1223.md P2):生产 systemd unit
(trade-nextday-exec@.service)只传 --stage 不传 --scenario,旧版 `--scenario`
default="low_open" → MockBroker 演示场景样例价(scenarios.json low_open open=1.125)
被当真实行情做风控 → 2026-12-23 09:15 对 159059(真实昨收 0.985/开盘 0.989,不涨停)
误判「涨停开盘 1.125(涨停价 1.084)」风控拒单。凡 prev_close<1.023 的标的全部误拒。

根治(本套件守护的行为):
- 生产模式(不传 --scenario)= scenario None:run() 按标的实抓真实行情注入
  broker.quote_map,风控昨收/撮合价锚定真实价;缺行情 fail-closed 不编价(L65 同精神);
- 演示模式(显式传 --scenario)= scenarios.json 样例价回放,行为不变。

红线:全部 MockBroker + tmp_path + monkeypatch 打桩 fetch_realtime_quotes,零外网/
零真实数据树/日期全部显式注入(不取 today,L51 时敏纪律)。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import nextday_exec as nex
from broker.base import BrokerError
from broker.mock_client import MockBroker

ETF = "159059"
DATE = "20261223"
# 复现锚点:159059 2026-12-23 真实行情(腾讯实测:昨收 0.985/今开 0.989/
# 最高 0.990/最低 0.980/现价 0.981;涨停价 1.084=round(0.985×1.1,3))。
REAL_PREV_CLOSE = 0.985
REAL_OPEN = 0.989
REAL_CURRENT = 0.981
LIMIT_UP = round(REAL_PREV_CLOSE * 1.1, 3)  # 1.084


def _steps(prev_close=REAL_PREV_CLOSE, amount=10000, shares=10100):
    base = {"date": DATE, "etf_code": ETF, "etf_name": "电力ETF", "amount": amount,
            "shares_planned": shares, "status": "pending", "status_text": "待执行"}
    return [
        dict(base, seq=1, time_slot="09:15", action="buy", order_price=prev_close),
        dict(base, seq=2, time_slot="09:25", action="buy", order_price=prev_close),
        dict(base, seq=3, time_slot="14:57", action="buy", order_price=prev_close),
        dict(base, seq=5, time_slot="D+10 14:58", action="sell", order_price=None,
             sell_date="20270106"),
    ]


class Env:
    """生产模式夹具:argv 不传 --scenario(与云上 systemd unit 同参形状)。"""

    def __init__(self, tmp_path: Path, enabled: bool = True, step_rows=None,
                 plan_prev_close=REAL_PREV_CLOSE):
        self.dir = tmp_path
        self.config = tmp_path / "auto_exec.json"
        self.breaker = tmp_path / "exec_breaker.json"
        self.audit = tmp_path / "auto_exec_audit.jsonl"
        self.steps = tmp_path / "auto_trade_steps.json"
        self.plan = tmp_path / "nextday_plan.json"
        self.mock_state = tmp_path / "mock_broker_state.json"
        self.trade_dates = tmp_path / "trade_dates.txt"
        self.trade_dates.write_text(
            "\n".join(["20261222", DATE, "20270105", "20270106"]), encoding="utf-8")
        self.config.write_text(json.dumps({
            "enabled": enabled, "executor": "sim", "daily_amount_cap": 10000,
            "max_orders_per_day": 1, "breaker_days": 3, "min_balance": 1000,
            "sell_cutoff": "20200101",
        }), encoding="utf-8")
        self.steps.write_text(
            json.dumps({"schema_version": "v1",
                        "steps": step_rows if step_rows is not None else _steps()},
                       ensure_ascii=False), encoding="utf-8")
        self.plan.write_text(json.dumps({
            "date": DATE,
            "plan": [{"etf_code": ETF, "etf_name": "电力ETF", "prev_close": plan_prev_close,
                      "amount": 10000, "signal": "csi_H30199", "signal_date": "20261222",
                      "buy_date": DATE}],
        }, ensure_ascii=False), encoding="utf-8")

    def args(self, stage: str, date: str = DATE, extra=None):
        argv = ["--stage", stage, "--date", date,
                "--config-path", str(self.config), "--breaker-path", str(self.breaker),
                "--audit-path", str(self.audit), "--steps-path", str(self.steps),
                "--plan-path", str(self.plan), "--mock-state-path", str(self.mock_state),
                "--trade-dates-path", str(self.trade_dates),
                "--retry-interval-sec", "0"]
        return argv + list(extra or [])

    def run(self, stage: str, date: str = DATE, extra=None) -> int:
        return nex.main(self.args(stage, date, extra))

    def doc(self):
        return json.loads(self.steps.read_text(encoding="utf-8"))

    def step(self, seq: int):
        for st in self.doc()["steps"]:
            if st.get("date") == DATE and st.get("seq") == seq:
                return st
        return None


def _patch_quotes(monkeypatch, quotes=None, errors=None):
    """打桩实抓行情:零外网,返回值与生产 fetch_realtime_quotes 同构。"""
    monkeypatch.setattr(nex, "fetch_realtime_quotes",
                        lambda codes, expect_date: (dict(quotes or {}), dict(errors or {})))


# ---------------------------------------------------------------- 形状守卫
def test_parser_scenario_default_none():
    """生产默认不再落演示场景:--scenario 缺省必须是 None(旧版 default=low_open 即根因)。"""
    args = nex.build_parser().parse_args(["--stage", "place"])
    assert args.scenario is None


def test_mock_broker_default_scenario_none():
    """MockBroker 库默认 scenario=None(生产真实行情模式),不加载 scenarios.json 样例价。"""
    broker = MockBroker(state_path="/tmp/test-mb-nonexistent-state-20261223.json", date=DATE)
    assert broker.scenario is None
    assert broker.quote_map == {}


def test_prices_for_quote_map_layer_no_scenario_fallback(tmp_path):
    """prices_for 分层:生产模式只有 quote_map 层,无演示场景回退;close/tail_price=现价。"""
    broker = MockBroker(state_path=str(tmp_path / "mb.json"), date=DATE)
    nex.attach_real_quotes(broker, {ETF: {"prev_close": REAL_PREV_CLOSE, "open": REAL_OPEN,
                                          "current": REAL_CURRENT}})
    mkt = nex.prices_for({}, broker, ETF)
    assert mkt["prev_close"] == REAL_PREV_CLOSE
    assert mkt["open"] == REAL_OPEN
    assert mkt["current"] == REAL_CURRENT
    assert mkt["close"] == REAL_CURRENT
    assert mkt["tail_price"] == REAL_CURRENT
    # 生产模式 broker.scenario 为 None → 不得混入任何演示场景键
    assert broker.scenario is None


def test_scenario_explicit_keeps_demo_semantics(tmp_path):
    """演示模式回归:显式传 --scenario=low_open 仍按 scenarios.json 样例价回放(行为不变)。"""
    broker = MockBroker(scenario="low_open", state_path=str(tmp_path / "mb.json"), date=DATE)
    assert isinstance(broker.scenario, dict)
    assert float(broker.scenario["open"]) == 1.125  # 演示样例价保留(仅显式演练可达)


# ---------------------------------------------------------------- 生产风控真值
def test_place_real_quote_not_limit_up_fills(tmp_path, capsys, monkeypatch):
    """核心回归:真实开盘 0.989 不涨停 → 风控 PASS + 按真实价成交。

    旧代码(场景假价 open=1.125)对同一输入判 unfillable_open=FAIL 误拒 skipped
    (2026-12-23 生产告警原样);新代码必须 PASS 并按真实可成交价(0.981 ≤ 限价 0.985)成交。
    """
    env = Env(tmp_path)
    _patch_quotes(monkeypatch, {ETF: {"prev_close": REAL_PREV_CLOSE, "open": REAL_OPEN,
                                      "high": 0.990, "low": 0.980, "current": REAL_CURRENT}})
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "unfillable_open=PASS" in out
    assert "unfillable_open=FAIL" not in out
    assert "inserted=1" in out
    assert f"filled=10100@{REAL_CURRENT}" in out  # 按真实价成交,不是场景 1.125
    st = env.step(1)
    assert st["status"] == "filled"


def test_place_exact_limit_up_open_rejects(tmp_path, capsys, monkeypatch):
    """真实涨停边界:开盘恰好=涨停价 1.084(=round(0.985×1.1,3))→ 仍必须拒(不误放)。"""
    env = Env(tmp_path)
    _patch_quotes(monkeypatch, {ETF: {"prev_close": REAL_PREV_CLOSE, "open": LIMIT_UP,
                                      "high": LIMIT_UP, "low": LIMIT_UP, "current": LIMIT_UP}})
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "unfillable_open=FAIL" in out
    st = env.step(1)
    assert st["status"] == "skipped"


def test_place_no_quote_honest_skip_no_fake_price(tmp_path, capsys, monkeypatch):
    """缺行情不误判不编价:双源均失败 → unfillable_open PASS(open None 不判),
    下单/市价兜底均 market_data_missing fail-closed → skipped + 告警,绝不落假价成交。
    """
    env = Env(tmp_path)
    _patch_quotes(monkeypatch, {}, {ETF: "双源均无当日锚行情"})
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "unfillable_open=PASS" in out          # 无开盘价不判,不误判涨停
    assert "159059 真实行情拉取失败" in out        # 如实透出
    assert "market_data_missing" in out          # broker fail-closed,不编价
    assert "inserted=1" not in out or "filled" not in out
    st = env.step(1)
    assert st["status"] == "skipped"
    # note 落在 remark + events(advance_to 结构);必须如实记 market_data_missing
    assert "market_data_missing" in str(st.get("remark") or "") or any(
        "market_data_missing" in str(e.get("note") or "") for e in env.doc().get("events", []))


def test_place_quote_prev_close_overrides_plan_when_diverged(tmp_path, capsys, monkeypatch):
    """真实昨收优先:plan 昨收陈旧(1.000)而真实昨收 0.985 → 风控按真实昨收判涨停。"""
    env = Env(tmp_path, step_rows=_steps(prev_close=1.000), plan_prev_close=1.000)
    _patch_quotes(monkeypatch, {ETF: {"prev_close": REAL_PREV_CLOSE, "open": REAL_OPEN,
                                      "current": REAL_CURRENT}})
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "真实昨收(0.985)与计划昨收(1.0" in out  # 分歧告警(0.985 vs 1.000 > 0.5%)
    assert "price_limit=PASS" in out


# ---------------------------------------------------------------- MockBroker 生产撮合单元
def test_mock_broker_limit_buy_fills_at_real_price(tmp_path):
    """限价单生产撮合:真实价 ≤ 限价 → 按真实价成交(不落场景价)。"""
    broker = MockBroker(state_path=str(tmp_path / "mb.json"), date=DATE)
    broker.state["cash"] = 100000.0
    nex.attach_real_quotes(broker, {ETF: {"current": REAL_CURRENT, "prev_close": REAL_PREV_CLOSE}})
    result = broker.buy(ETF, REAL_PREV_CLOSE, 10100, client_order_id="t1")
    assert result.status == "filled"
    assert result.filled_price == REAL_CURRENT


def test_mock_broker_limit_buy_above_market_stays_submitted(tmp_path):
    """限价 < 真实价 → submitted(在途,等 confirm/tail),不编价成交。"""
    broker = MockBroker(state_path=str(tmp_path / "mb.json"), date=DATE)
    broker.state["cash"] = 100000.0
    nex.attach_real_quotes(broker, {ETF: {"current": REAL_CURRENT, "prev_close": REAL_PREV_CLOSE}})
    result = broker.buy(ETF, 0.500, 10100, client_order_id="t2")
    assert result.status == "submitted"
    assert result.filled_price is None


def test_mock_broker_missing_quote_market_data_missing(tmp_path):
    """生产缺行情:限价/市价下单均 BrokerError(market_data_missing, fail-closed)。"""
    broker = MockBroker(state_path=str(tmp_path / "mb.json"), date=DATE)
    broker.state["cash"] = 100000.0
    with pytest.raises(BrokerError) as ei:
        broker.buy(ETF, REAL_PREV_CLOSE, 10100, client_order_id="t3")
    assert ei.value.code == "market_data_missing"
    with pytest.raises(BrokerError) as ei2:
        broker.market_buy(ETF, 10100, client_order_id="t4")
    assert ei2.value.code == "market_data_missing"


def test_mock_broker_market_buy_business_checks_kept(tmp_path):
    """生产模式市价单保留业务拒绝(资金/持仓不足仍按业务拒单,不抛 market_data_missing)。"""
    broker = MockBroker(state_path=str(tmp_path / "mb.json"), date=DATE)
    broker.state["cash"] = 10.0  # 资金不足
    nex.attach_real_quotes(broker, {ETF: {"current": REAL_CURRENT}})
    result = broker.market_buy(ETF, 10100, client_order_id="t5")
    assert result.status == "rejected"
    assert result.reject_reason == "insufficient_funds"
    result2 = broker.market_sell(ETF, 10100, client_order_id="t6")
    assert result2.status == "rejected"
    assert result2.reject_reason == "position_insufficient"


def test_mock_broker_state_scenario_label_backward_compat(tmp_path):
    """升级兼容:旧状态文件(演示时代 scenario=low_open 标签)在生产模式(None)下可加载。"""
    state_path = tmp_path / "mb.json"
    state_path.write_text(json.dumps({
        "scenario": "low_open", "date": DATE, "seq": 1, "cash": 100000.0,
        "positions": {}, "orders": [], "fills": [],
    }), encoding="utf-8")
    broker = MockBroker(state_path=str(state_path), date=DATE)  # scenario=None,不得因旧标签拒绝
    assert broker.scenario is None
    assert float(broker.state["cash"]) == 100000.0
