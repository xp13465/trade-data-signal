# -*- coding: utf-8 -*-
"""G8/G9 执行器骨架测试(批 3a,2026-12-03)。

覆盖:decision A/B/C/C2/D、幂等重跑 inserted=0、dry-run 零写、AUTO_EXEC 开关 off 零写、
熔断拦截 + --reset-breaker 恢复、--cancel-all、开关审计、real fail-closed。

红线:全部 MockBroker + tmp_path,不发外网/不下真实单/不写真实数据树。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import nextday_exec as nex
from broker.base import BrokerError, Fill
from exec_steps import StateTransitionError, advance_to, apply_transition, load_doc, save_doc

ETF = "159023"
DATE = "20260907"
SELL_DATE = "20260918"
# 确定性交易日历(禁依赖真实 data/trade_dates.txt;L51 时敏用例必须注入运行日)
TRADE_DATES = ["20260907", "20260908", "20260909", "20260910", "20260911",
               "20260914", "20260915", "20260916", "20260917", "20260918"]


def _steps(date=DATE, etf=ETF, prev_close=1.123, amount=10000, shares=8900,
           status="pending", sell_date=SELL_DATE):
    base = {"date": date, "etf_code": etf, "etf_name": "养殖ETF万家", "amount": amount,
            "shares_planned": shares, "status": status, "status_text": "待执行"}
    return [
        dict(base, seq=1, time_slot="09:15", action="buy", order_price=prev_close),
        dict(base, seq=2, time_slot="09:25", action="buy", order_price=prev_close),
        dict(base, seq=3, time_slot="14:57", action="buy", order_price=prev_close),
        dict(base, seq=5, time_slot="D+10 14:58", action="sell", order_price=None,
             sell_date=sell_date),
    ]


class Env:
    def __init__(self, tmp_path: Path, enabled: bool = True, scenario: str = "low_open",
                 step_rows=None):
        self.dir = tmp_path
        self.config = tmp_path / "auto_exec.json"
        self.breaker = tmp_path / "exec_breaker.json"
        self.audit = tmp_path / "auto_exec_audit.jsonl"
        self.steps = tmp_path / "auto_trade_steps.json"
        self.plan = tmp_path / "nextday_plan.json"
        self.mock_state = tmp_path / "mock_broker_state.json"
        self.trade_dates = tmp_path / "trade_dates.txt"
        self.trade_dates.write_text("\n".join(TRADE_DATES), encoding="utf-8")
        self.scenario = scenario
        self.config.write_text(json.dumps({
            "enabled": enabled, "executor": "sim", "daily_amount_cap": 10000,
            "max_orders_per_day": 1, "breaker_days": 3, "min_balance": 1000,
            # R1:sell 写模式要求持久划断日;本套件的历史卖出行均晚于该日。
            "sell_cutoff": "20260101",
        }), encoding="utf-8")
        doc = {"schema_version": "v1", "steps": step_rows if step_rows is not None else _steps()}
        self.steps.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def args(self, stage: str, date: str = DATE, extra=None):
        argv = ["--stage", stage, "--date", date, "--scenario", self.scenario,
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

    def step(self, seq: int, date: str = DATE):
        for st in self.doc()["steps"]:
            if st.get("date") == date and st.get("seq") == seq:
                return st
        return None


def test_place_low_open_filled_and_idempotent(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "inserted=1" in out
    st = env.step(1)
    assert st["status"] == "filled"
    assert st["actual_price"] == pytest.approx(1.123)
    assert st["actual_shares"] == 8900
    assert st["entrust_no"]

    # 幂等:第二次执行 inserted=0,不重复下单
    assert env.run("place") == 0
    out2 = capsys.readouterr().out
    assert "inserted=0" in out2
    state = json.loads(env.mock_state.read_text(encoding="utf-8"))
    assert len(state["orders"]) == 1


def test_confirm_decision_a_filled(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.run("place")
    capsys.readouterr()
    assert env.run("confirm") == 0
    out = capsys.readouterr().out
    assert "decision A" in out
    assert env.step(2)["status"] == "filled"


def test_confirm_decision_b_pullback_wait(tmp_path, capsys):
    env = Env(tmp_path, scenario="high_open_no_pullback")
    env.run("place")
    capsys.readouterr()
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"prices": {ETF: {"open": 1.125, "low": 1.120, "close": 1.126}}}),
                      encoding="utf-8")
    assert env.run("confirm", extra=["--prices-json", str(prices)]) == 0
    out = capsys.readouterr().out
    assert "decision B" in out
    assert env.step(1)["status"] == "submitted"  # 未成交保持盯盘中


def test_tail_decision_c2_tailback(tmp_path, capsys):
    env = Env(tmp_path, scenario="high_open_no_pullback")
    env.run("place")
    capsys.readouterr()
    assert env.run("tail") == 0
    out = capsys.readouterr().out
    assert "decision C2" in out
    assert env.step(1)["status"] == "tailback"
    assert env.step(3)["status"] == "tailback"


def test_partial_fill_tail_covers_remaining(tmp_path, capsys):
    env = Env(tmp_path, scenario="partial_fill")
    env.run("place")
    assert env.step(1)["status"] == "partial_filled"  # 3000/8900
    capsys.readouterr()
    env.run("confirm")
    assert "部分成交" in capsys.readouterr().out
    assert env.run("tail") == 0
    capsys.readouterr()
    st = env.step(1)
    assert st["status"] == "tailback"
    assert st["actual_shares"] == 8900  # 3000 已成交 + 5900 尾盘兜底


def test_summary_done_after_fill(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.run("place")
    capsys.readouterr()
    assert env.run("summary") == 0
    out = capsys.readouterr().out
    assert "done=1" in out
    assert env.step(1)["status"] == "done"


def test_sell_decision_d(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.run("place")
    capsys.readouterr()
    assert env.run("sell", date=SELL_DATE) == 0
    out = capsys.readouterr().out
    assert "decision D" in out
    assert env.step(5)["status"] == "filled"


def test_dry_run_zero_write(tmp_path, capsys):
    env = Env(tmp_path, enabled=True, scenario="low_open")
    before = env.steps.read_text(encoding="utf-8")
    assert env.run("place", extra=["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "DRY_RUN" in out
    assert env.steps.read_text(encoding="utf-8") == before
    assert not env.mock_state.exists()


def test_switch_off_zero_write_and_zero_order(tmp_path, capsys):
    env = Env(tmp_path, enabled=False, scenario="low_open")
    before = env.steps.read_text(encoding="utf-8")
    for stage in ("place", "confirm", "tail", "summary"):
        assert env.run(stage) == 0
        assert env.steps.read_text(encoding="utf-8") == before
    assert env.run("sell", date=SELL_DATE) == 0
    assert env.steps.read_text(encoding="utf-8") == before
    out = capsys.readouterr().out
    assert "enabled=false" in out
    assert not env.mock_state.exists()


def test_breaker_blocks_place_zero_order_then_reset(tmp_path, capsys):
    env = Env(tmp_path, enabled=True, scenario="low_open")
    env.breaker.write_text(json.dumps({"consecutive_failures": 3, "breaker_until": "20991231"}),
                           encoding="utf-8")
    before = env.steps.read_text(encoding="utf-8")
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "breaker=on" in out
    assert env.steps.read_text(encoding="utf-8") == before
    assert not env.mock_state.exists()

    assert nex.main(["--reset-breaker", "--date", DATE, "--breaker-path", str(env.breaker),
                     "--audit-path", str(env.audit), "--config-path", str(env.config)]) == 0
    assert env.run("place") == 0
    assert env.step(1)["status"] == "filled"


def test_breaker_triggers_after_three_failed_summaries(tmp_path, capsys):
    rows = _steps(DATE) + _steps("20260908") + _steps("20260909") + _steps("20260915")
    env = Env(tmp_path, enabled=True, scenario="low_open", step_rows=rows)
    for day in (DATE, "20260908", "20260909"):
        assert env.run("summary", date=day) == 0
    capsys.readouterr()
    breaker = json.loads(env.breaker.read_text(encoding="utf-8"))
    # 2026-09-09 之后第 3 个交易日 = 2026-09-14(交易日计,非自然日 09-12)
    assert breaker["breaker_until"] == "20260914"
    assert breaker["breaker_basis"] == "trading_days"
    assert env.run("place", date="20260910") == 0
    out = capsys.readouterr().out
    assert "breaker=on" in out
    # 到期也不自动恢复:20260914 之后仍拦截,必须 --reset-breaker
    assert env.run("place", date="20260915") == 0
    out2 = capsys.readouterr().out
    assert "breaker=on" in out2
    assert nex.main(["--reset-breaker", "--date", "20260915", "--breaker-path", str(env.breaker),
                     "--audit-path", str(env.audit), "--config-path", str(env.config)]) == 0
    assert env.run("place", date="20260915") == 0
    assert env.step(1, date="20260915")["status"] == "filled"


def test_cancel_all_mock(tmp_path, capsys):
    env = Env(tmp_path, enabled=True, scenario="high_open_no_pullback")
    env.run("place")
    capsys.readouterr()
    argv = ["--cancel-all", "--date", DATE, "--scenario", env.scenario,
            "--config-path", str(env.config), "--breaker-path", str(env.breaker),
            "--audit-path", str(env.audit), "--steps-path", str(env.steps),
            "--plan-path", str(env.plan), "--mock-state-path", str(env.mock_state)]
    assert nex.main(argv) == 0
    out = capsys.readouterr().out
    assert "已撤销 1 笔" in out


def test_toggle_writes_config_and_one_audit_event(tmp_path, capsys):
    env = Env(tmp_path, enabled=False)
    assert nex.main(["--toggle", "on", "--config-path", str(env.config),
                     "--audit-path", str(env.audit)]) == 0
    assert json.loads(env.config.read_text(encoding="utf-8"))["enabled"] is True
    lines = env.audit.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["action"] == "toggle" and event["from"] is False and event["to"] is True


def test_real_executor_fail_closed(tmp_path, capsys, monkeypatch):
    for key in ("EXECUTOR_BROKER_URL", "EXECUTOR_BROKER_TOKEN", "EXECUTOR_BROKER_ACCOUNT"):
        monkeypatch.delenv(key, raising=False)
    env = Env(tmp_path, enabled=True)
    assert env.run("place", extra=["--executor", "real"]) == 2
    out = capsys.readouterr()
    assert "fail-closed" in out.err


def test_place_risk_limit_up_skips(tmp_path, capsys):
    env = Env(tmp_path, enabled=True, scenario="low_open")
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"prices": {ETF: {"prev_close": 1.123, "open": 1.2353}}}),
                      encoding="utf-8")
    assert env.run("place", extra=["--prices-json", str(prices)]) == 0
    out = capsys.readouterr().out
    assert "涨停" in out
    assert env.step(1)["status"] == "skipped"
    # 写模式下 broker 会被构造(空状态下单=0),但风控拒单必须零 order。
    if env.mock_state.exists():
        assert json.loads(env.mock_state.read_text(encoding="utf-8"))["orders"] == []


# ---------------------------------------------------------------- 状态机单源(exec_steps)
def test_apply_transition_is_single_hop_strict():
    step = {"status": "pending"}
    with pytest.raises(StateTransitionError):
        apply_transition(step, "filled", actor="t", now="now")  # 不允许跨跳
    assert step["status"] == "pending"


def test_advance_to_walks_whitelist_path():
    step = {"status": "pending"}
    path = advance_to(step, "filled", actor="t", now="now", price=1.123, shares=8900)
    assert path == ["pending", "submitted", "filled"]
    assert [h["to"] for h in step["_history"]] == ["submitted", "filled"]
    assert step["actual_price"] == 1.123


def test_atomic_save_roundtrip(tmp_path):
    p = tmp_path / "steps.json"
    doc = {"schema_version": "v1", "steps": [{"date": DATE, "seq": 1, "status": "pending"}]}
    save_doc(p, doc)
    assert load_doc(p)["steps"][0]["status"] == "pending"
    assert not list(tmp_path.glob(".*.tmp"))  # 无残留临时文件


# ================================================================ 批 3a 审查返修用例
# F1 成交回报去重 / F2 fail-closed / F3 每步风控 / F4 计划权威 / PRD 重试与兜底

def _write_mock_state(env: Env, mutate) -> None:
    state = json.loads(env.mock_state.read_text(encoding="utf-8"))
    mutate(state)
    env.mock_state.write_text(json.dumps(state), encoding="utf-8")


def _write_plan(env: Env, payload) -> None:
    env.plan.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _order_count(env: Env) -> int:
    if not env.mock_state.exists():
        return 0
    return len(json.loads(env.mock_state.read_text(encoding="utf-8")).get("orders", []))


# ---------------- F1:成交回报去重 ----------------
def test_confirm_dedupes_duplicate_fill_reports(tmp_path, capsys):
    env = Env(tmp_path, scenario="duplicate_reports")
    assert env.run("place") == 0
    capsys.readouterr()
    assert env.run("confirm") == 0
    st = env.step(2)
    assert st["status"] == "filled"
    # 不去重会 sum 成 17800(8900×2);去重后必须等于计划 8900
    assert st["actual_shares"] == 8900


def test_tail_dedupes_duplicate_fill_reports(tmp_path, capsys):
    env = Env(tmp_path, scenario="partial_fill")
    assert env.run("place") == 0
    capsys.readouterr()
    # 券商把同一笔 3000 份成交回报重复推 3 次(同 fill_id):不去重会误判「已全部成交」
    _write_mock_state(env, lambda s: s["fills"].extend([dict(s["fills"][0]), dict(s["fills"][0])]))
    assert env.run("tail") == 0
    st = env.step(1)
    assert st["status"] == "tailback"
    assert st["actual_shares"] == 8900  # 去重后 3000 + 兜底 5900,而不是 9000


def test_confirm_missing_fill_id_fails_loud(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    assert env.run("place") == 0
    capsys.readouterr()
    _write_mock_state(env, lambda s: s["fills"][0].update({"fill_id": ""}))
    assert env.run("confirm") == 1
    err = capsys.readouterr().err
    assert "fill_id" in err and "FAIL" in err


def test_dedupe_buy_fills_ignores_sell_fills():
    dup = Fill("f1", ETF, "buy", 1.123, 100)
    sell = Fill("f2", ETF, "sell", 1.2, 100)
    out = nex.dedupe_buy_fills([dup, dup, sell])
    assert [f.fill_id for f in out] == ["f1"]


# ---------------- F2:熔断/开关 fail-closed ----------------
def test_breaker_corrupt_file_fails_closed(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.breaker.write_text("not-json{", encoding="utf-8")
    before = env.steps.read_text(encoding="utf-8")
    assert env.run("place") == 2
    err = capsys.readouterr().err
    assert "熔断状态文件损坏" in err
    assert env.steps.read_text(encoding="utf-8") == before
    assert _order_count(env) == 0


def test_breaker_bad_until_value_blocks_orders(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.breaker.write_text(json.dumps({"consecutive_failures": 3,
                                       "breaker_until": "2026-09-12"}), encoding="utf-8")
    before = env.steps.read_text(encoding="utf-8")
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "breaker=on" in out
    assert env.steps.read_text(encoding="utf-8") == before
    assert _order_count(env) == 0


def test_enabled_string_false_treated_disabled(tmp_path, capsys):
    env = Env(tmp_path, enabled=True, scenario="low_open")
    env.config.write_text(json.dumps({"enabled": "false", "executor": "sim",
                                      "daily_amount_cap": 10000, "max_orders_per_day": 1,
                                      "breaker_days": 3, "min_balance": 1000}), encoding="utf-8")
    before = env.steps.read_text(encoding="utf-8")
    assert env.run("place") == 0
    captured = capsys.readouterr()
    assert "enabled=false" in captured.out
    assert "类型非法" in captured.err
    assert env.steps.read_text(encoding="utf-8") == before
    assert _order_count(env) == 0


def test_config_bad_numeric_fails_closed(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.config.write_text(json.dumps({"enabled": True, "executor": "sim",
                                      "daily_amount_cap": 10000, "max_orders_per_day": 1,
                                      "breaker_days": "3", "min_balance": 1000}), encoding="utf-8")
    assert env.run("place") == 2
    assert "breaker_days" in capsys.readouterr().err


# ---------------- F3:tail/sell 每步风控 ----------------
def test_tail_risk_limit_up_open_blocks_market_fallback(tmp_path, capsys):
    env = Env(tmp_path, scenario="high_open_no_pullback")
    assert env.run("place") == 0  # 限价单挂出,未成交 → submitted
    capsys.readouterr()
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"prices": {ETF: {"prev_close": 1.123, "open": 1.2353,
                                                   "tail_price": 1.2353, "close": 1.2353}}}),
                      encoding="utf-8")
    assert env.run("tail", extra=["--prices-json", str(prices)]) == 0
    out = capsys.readouterr().out
    assert "unfillable_open" in out and "涨停" in out
    assert env.step(1)["status"] == "failed"
    assert _order_count(env) == 1  # 只有 place 的挂单,没有市价兜底单


def test_tail_risk_insufficient_cash_blocks(tmp_path, capsys):
    env = Env(tmp_path, scenario="high_open_no_pullback")
    assert env.run("place") == 0
    capsys.readouterr()
    _write_mock_state(env, lambda s: s.update({"cash": 1200.0}))  # 过 ⑧ min_balance,但不够 ③
    assert env.run("tail") == 0
    out = capsys.readouterr().out
    assert "cash=FAIL" in out
    assert env.step(1)["status"] == "failed"
    assert _order_count(env) == 1


def test_sell_limit_down_open_skips_without_order(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    assert env.run("place") == 0
    capsys.readouterr()
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"prices": {ETF: {"prev_close": 1.123, "open": 1.0107,
                                                   "tail_price": 1.0107, "close": 1.0107}}}),
                      encoding="utf-8")
    assert env.run("sell", date=SELL_DATE, extra=["--prices-json", str(prices)]) == 0
    out = capsys.readouterr().out
    assert "跌停" in out
    assert env.step(5)["status"] == "skipped"
    assert _order_count(env) == 1  # 没有卖出单


class _SubmittedSellBroker:
    """卖出回报 submitted(未成交)的最小 broker 桩:验证不把未成交当成交。"""

    scenario = {"prev_close": 1.123, "open": 1.125, "tail_price": 1.127, "close": 1.127}

    def positions(self):
        return []

    def today_entrusts(self):
        return []

    def balance(self):
        return SimpleNamespace(available_cash=100000.0)

    def market_sell(self, security, amount, *, client_order_id=None):
        return SimpleNamespace(status="submitted", filled_amount=0, filled_price=None,
                               entrust_no="E9", reject_reason=None, message="",
                               client_order_id=client_order_id)


def test_sell_unfilled_branch_marks_submitted_not_filled(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open")
    monkeypatch.setattr(nex, "build_broker", lambda args, config: _SubmittedSellBroker())
    assert env.run("sell", date=SELL_DATE) == 0
    out = capsys.readouterr().out
    assert "未成交" in out
    assert env.step(5)["status"] == "submitted"
    assert env.step(5)["status"] != "filled"


# ---------------- F4:计划权威 ----------------
def test_place_empty_plan_no_operation(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    _write_plan(env, {"date": DATE, "empty": True, "empty_reason": "no_buy_signal"})
    before = env.steps.read_text(encoding="utf-8")
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "今日无操作" in out
    assert env.steps.read_text(encoding="utf-8") == before
    assert _order_count(env) == 0


def test_place_plan_buy_date_mismatch_fails_closed(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    _write_plan(env, {"date": DATE, "plan": [{"etf_code": ETF, "etf_name": "养殖ETF万家",
                                              "prev_close": 1.123, "amount": 10000,
                                              "buy_date": "20260908"}]})
    before = env.steps.read_text(encoding="utf-8")
    assert env.run("place") == 2
    err = capsys.readouterr().err
    assert "buy_date" in err and "fail-closed" in err
    assert env.steps.read_text(encoding="utf-8") == before
    assert _order_count(env) == 0


def test_place_corrupt_plan_fails_closed(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.plan.write_text("{broken", encoding="utf-8")
    assert env.run("place") == 2
    assert "次日计划文件损坏" in capsys.readouterr().err
    assert _order_count(env) == 0


def test_place_missing_plan_falls_back_to_steps(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")  # 不写 plan 文件
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "回退当日行为行" in out
    assert env.step(1)["status"] == "filled"


# ---------------- PRD §6.6 L350:9:15 重试 3 次 + 市价兜底 ----------------
class _FlakyBroker:
    """包一层 MockBroker,模拟限价/市价下单失败(不改 broker 层代码)。"""

    def __init__(self, inner, *, limit_failures=0, market_failures=0):
        object.__setattr__(self, "inner", inner)
        object.__setattr__(self, "limit_failures", limit_failures)
        object.__setattr__(self, "market_failures", market_failures)

    def buy(self, *args, **kwargs):
        if self.limit_failures != 0:
            if self.limit_failures > 0:
                object.__setattr__(self, "limit_failures", self.limit_failures - 1)
            raise BrokerError("simulated", "限价挂单失败(测试)")
        return self.inner.buy(*args, **kwargs)

    def market_buy(self, *args, **kwargs):
        if self.market_failures != 0:
            if self.market_failures > 0:
                object.__setattr__(self, "market_failures", self.market_failures - 1)
            raise BrokerError("simulated", "市价兜底失败(测试)")
        return self.inner.market_buy(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _patch_broker(monkeypatch, **kwargs):
    original = nex.build_broker
    monkeypatch.setattr(nex, "build_broker",
                        lambda args, config: _FlakyBroker(original(args, config), **kwargs))


def test_place_retries_and_succeeds_on_third_attempt(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open")
    _patch_broker(monkeypatch, limit_failures=2)
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "第1/3次失败" in out and "第2/3次失败" in out
    assert env.step(1)["status"] == "filled"
    assert env.step(1)["actual_shares"] == 8900


def test_place_market_fallback_when_three_attempts_fail(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open")
    _patch_broker(monkeypatch, limit_failures=-1)  # 永远失败 → 转市价兜底(可成交)
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "转市价兜底" in out and "market buy" in out
    st = env.step(1)
    assert st["status"] == "filled"
    state = json.loads(env.mock_state.read_text(encoding="utf-8"))
    assert state["orders"][-1]["client_order_id"].endswith("-mkt")


def test_place_market_fallback_failure_marks_skipped(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open")
    _patch_broker(monkeypatch, limit_failures=-1, market_failures=-1)
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "市价兜底异常" in out
    st = env.step(1)
    assert st["status"] == "skipped"
    assert "市价兜底" in st["remark"]


# ---------------- 边界:损坏 steps / 落盘失败 必须响亮 ----------------
def test_corrupt_steps_json_fails_loud(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.steps.write_text("{not-json", encoding="utf-8")
    assert env.run("place") == 1
    assert "FAIL" in capsys.readouterr().err


def test_steps_write_failure_fails_loud(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open")

    def _boom(*args, **kwargs):
        raise OSError("disk full(测试)")

    monkeypatch.setattr(nex, "save_doc", _boom)
    assert env.run("place") == 1
    assert "落盘失败" in capsys.readouterr().err


# ---------------- N1(复审):到期未成交次日继续卖 ----------------
def test_sell_overdue_submitted_continues_next_day(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open")
    assert env.run("place") == 0  # 建立 8900 份持仓
    capsys.readouterr()
    # 到期日卖出回报 submitted(未成交):状态 submitted,持仓不动
    monkeypatch.setattr(nex, "build_broker", lambda args, config: _SubmittedSellBroker())
    assert env.run("sell", date=SELL_DATE) == 0
    assert env.step(5)["status"] == "submitted"
    capsys.readouterr()
    monkeypatch.undo()
    # 次日(sell_date 已过)必须继续卖,而不是被 sell_date != today 直接跳过
    assert env.run("sell", date="20260921") == 0
    out = capsys.readouterr().out
    assert "到期(20260918)未完成" in out and "继续卖" in out
    assert env.step(5)["status"] == "filled"


def test_sell_overdue_pending_catches_up(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    assert env.run("place") == 0
    capsys.readouterr()
    # 到期日(0918)漏跑,0921 补执行:pending 且 sell_date<=today 应卖出
    assert env.run("sell", date="20260921") == 0
    out = capsys.readouterr().out
    assert "未完成 status=pending" in out
    assert env.step(5)["status"] == "filled"


def test_sell_filled_not_sold_twice(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open")
    env.run("place")
    capsys.readouterr()
    assert env.run("sell", date=SELL_DATE) == 0
    assert env.step(5)["status"] == "filled"
    orders_after_first = _order_count(env)
    capsys.readouterr()
    assert env.run("sell", date=SELL_DATE) == 0
    assert "已终态(filled)" in capsys.readouterr().out
    assert _order_count(env) == orders_after_first  # 不重复卖


# ---------------- N1a(复审第三轮):同 etf 多行过期只卖一次 + 键含行身份 ----------------
def _two_overdue_sell_rows():
    """同 etf、同买行日期/seq,两条不同 sell_date 的过期卖出行(复审 N1a 探针形态)。"""
    rows = _steps()
    return rows[:-1] + [rows[-1], dict(rows[-1], sell_date="20261002")]


def _sell_rows(env):
    return [s for s in env.doc()["steps"] if s.get("action") == "sell"]


def _sell_orders(env):
    state = json.loads(env.mock_state.read_text(encoding="utf-8"))
    return [o for o in state["orders"] if o.get("side") == "sell"]


def test_sell_same_etf_multiple_overdue_rows_only_sells_once(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open", step_rows=_two_overdue_sell_rows())
    assert env.run("place") == 0  # 建立 8900 份持仓
    capsys.readouterr()
    assert env.run("sell", date="20261203") == 0
    out = capsys.readouterr().out
    assert "同一跑批" in out  # 第二行显式跳过
    # 券商侧只有 1 笔卖单,幂等键含卖出行身份(买行日期+到期日)
    sells = _sell_orders(env)
    assert len(sells) == 1
    assert sells[0]["client_order_id"] == nex.sell_idem_key("20261203", ETF, 5, DATE, SELL_DATE)
    # 到期日最早的一行成交,另一行 skipped,绝不双记 actual_shares
    by_date = {s["sell_date"]: s for s in _sell_rows(env)}
    assert by_date[SELL_DATE]["status"] == "filled"
    assert by_date[SELL_DATE]["actual_shares"] == 8900
    assert by_date["20261002"]["status"] == "skipped"
    assert by_date["20261002"].get("actual_shares") in (None, 0)
    assert "sold=1" in out


# ---------------- N1-partial(复审第三轮):partial 别名可写回 ----------------
def _rows_with_sell_status(status):
    rows = _steps()
    rows[-1] = dict(rows[-1], status=status)
    return rows


def test_load_doc_normalizes_partial_alias(tmp_path):
    path = tmp_path / "steps.json"
    path.write_text(json.dumps({"schema_version": "v1", "steps": [
        {"date": DATE, "seq": 5, "action": "sell", "status": "partial"}]}), encoding="utf-8")
    st = load_doc(path)["steps"][0]
    assert st["status"] == "partial_filled"  # alias 归一(canonical)
    assert st["status_text"] == "部分成交"


def test_sell_partial_status_writes_back_filled(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open", step_rows=_rows_with_sell_status("partial"))
    assert env.run("place") == 0
    capsys.readouterr()
    assert env.run("sell", date=SELL_DATE) == 0
    out = capsys.readouterr().out
    assert "非法流转" not in out  # 状态机认识 partial(别名),不再卡死
    sell = _sell_rows(env)[0]
    assert sell["status"] == "filled"
    assert sell["status_text"] == "已成交"
    assert sell["actual_shares"] == 8900
    assert sell["actual_price"]
    assert any(e.get("etf") == ETF and e.get("to") == "filled" for e in env.doc()["events"])


def test_sell_partial_status_next_day_continues(tmp_path, capsys):
    env = Env(tmp_path, scenario="low_open", step_rows=_rows_with_sell_status("partial"))
    assert env.run("place") == 0
    capsys.readouterr()
    assert env.run("sell", date="20260921") == 0  # 到期日已过,partial 行次日续卖
    out = capsys.readouterr().out
    assert "未完成 status=partial_filled" in out and "继续卖" in out
    assert _sell_rows(env)[0]["status"] == "filled"


def test_sell_partial_unfilled_keeps_status_without_illegal_transition(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open", step_rows=_rows_with_sell_status("partial"))
    assert env.run("place") == 0
    capsys.readouterr()
    monkeypatch.setattr(nex, "build_broker", lambda args, config: _SubmittedSellBroker())
    assert env.run("sell", date="20260921") == 0
    out = capsys.readouterr().out
    assert "非法流转" not in out
    assert _sell_rows(env)[0]["status"] == "partial_filled"  # 不倒退到 submitted,次日仍可执行


# ---------------- N2(复审):tail 风控拒单先撤原委托 ----------------
class _CancelFailBroker:
    """撤单通道异常的最小包装:验证拒单 + 撤单失败 → cancel_failed。"""

    def __init__(self, inner):
        self.inner = inner

    def cancel_entrust(self, entrust_no):
        raise BrokerError("cancel_failed", "撤单通道异常(测试)")

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _limit_up_prices(tmp_path):
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"prices": {ETF: {"prev_close": 1.123, "open": 1.2353,
                                                   "tail_price": 1.2353, "close": 1.2353}}}),
                      encoding="utf-8")
    return str(prices)


def test_tail_risk_reject_cancels_original_entrust(tmp_path, capsys):
    env = Env(tmp_path, scenario="high_open_no_pullback")
    assert env.run("place") == 0  # 限价单挂出 submitted
    capsys.readouterr()
    assert env.run("tail", extra=["--prices-json", _limit_up_prices(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "先撤原委托" in out
    st = env.step(1)
    assert st["status"] == "failed"
    assert "已撤原委托" in st["remark"]
    state = json.loads(env.mock_state.read_text(encoding="utf-8"))
    assert state["orders"][0]["status"] == "cancelled"  # 券商侧原挂单已撤,不留孤儿单
    assert _order_count(env) == 1  # 没有市价兜底单


def test_tail_risk_reject_cancel_failure_marks_cancel_failed(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="high_open_no_pullback")
    original = nex.build_broker
    monkeypatch.setattr(nex, "build_broker",
                        lambda args, config: _CancelFailBroker(original(args, config)))
    assert env.run("place") == 0
    capsys.readouterr()
    assert env.run("tail", extra=["--prices-json", _limit_up_prices(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "撤单失败" in out and "cancel_failed" in out
    st = env.step(1)
    assert st["status"] == "cancel_failed"
    assert "撤单通道异常" in st["remark"]
    assert env.step(3)["status"] == "skipped"  # 尾盘兜底跳过,待对账


def test_tail_normal_cancel_failure_marks_cancel_failed_no_fallback(tmp_path, capsys, monkeypatch):
    """复审 N2b:正常 C2(风控通过)撤单失败也必须写 cancel_failed,不继续市价兜底。"""
    env = Env(tmp_path, scenario="high_open_no_pullback")
    original = nex.build_broker
    monkeypatch.setattr(nex, "build_broker",
                        lambda args, config: _CancelFailBroker(original(args, config)))
    assert env.run("place") == 0  # 限价单挂出 submitted
    capsys.readouterr()
    assert env.run("tail") == 0
    out = capsys.readouterr().out
    assert "撤单失败" in out and "cancel_failed" in out and "不继续市价兜底" in out
    st = env.step(1)
    assert st["status"] == "cancel_failed"
    assert "14:57 撤单失败" in st["remark"] and "撤单通道异常" in st["remark"]
    assert env.step(3)["status"] == "skipped"
    # 没有市价兜底单;券商侧原委托仍 submitted(孤儿单如实保留,待 3b 对账)
    assert _order_count(env) == 1
    state = json.loads(env.mock_state.read_text(encoding="utf-8"))
    assert state["orders"][0]["status"] == "submitted"


# ---------------- N3(复审):重试复用同一幂等键 + 已受理不重发 ----------------
class _TimeoutAcceptedBroker:
    """首次请求「券商已受理但客户端超时」:下单已落券商侧后才抛异常。"""

    def __init__(self, inner):
        self.inner = inner
        self.buy_calls = 0

    def buy(self, security, price, amount, *, client_order_id=None):
        self.buy_calls += 1
        self.inner.buy(security, price, amount, client_order_id=client_order_id)
        raise BrokerError("timeout", "首次请求超时(已受理,测试)")

    def __getattr__(self, name):
        return getattr(self.inner, name)


def _order_keys(env):
    state = json.loads(env.mock_state.read_text(encoding="utf-8"))
    return [o.get("client_order_id") for o in state["orders"]]


def test_place_retry_reuses_same_client_order_id(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open")
    _patch_broker(monkeypatch, limit_failures=2)
    assert env.run("place") == 0
    assert env.step(1)["status"] == "filled"
    assert _order_keys(env) == [nex.idem_key(DATE, ETF, 1)]  # 不再出现 -r2/-r3 新键


def test_place_retry_finds_accepted_entrust_and_does_not_resend(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="high_open_no_pullback")
    original = nex.build_broker
    holder = {}

    def build(args, config):
        holder["broker"] = _TimeoutAcceptedBroker(original(args, config))
        return holder["broker"]

    monkeypatch.setattr(nex, "build_broker", build)
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "已受理" in out and "不重发" in out
    assert holder["broker"].buy_calls == 1  # 第一次超时后查到已受理,没有重发
    assert env.step(1)["status"] == "submitted"
    assert len(_order_keys(env)) == 1  # 券商侧只有一笔委托


def test_place_market_fallback_uses_new_key(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, scenario="low_open")
    _patch_broker(monkeypatch, limit_failures=-1)  # 限价永远失败 → 市价兜底
    assert env.run("place") == 0
    limit_key = nex.idem_key(DATE, ETF, 1)
    assert _order_keys(env) == [f"{limit_key}-mkt"]  # 兜底是新委托,用新键
    assert _order_keys(env)[0] != limit_key


# ④ 同 ETF 累计上限 2 万(#458,2026-12-28):配置入口 + place 调用接线
def test_config_etf_open_cap_default_override_and_invalid(tmp_path):
    p = tmp_path / "auto_exec.json"
    assert nex.load_config(p)["etf_open_cap"] == 20000.0  # 文件缺失 → 默认 2 万
    p.write_text(json.dumps({"etf_open_cap": 30000}), encoding="utf-8")
    assert nex.load_config(p)["etf_open_cap"] == 30000
    p.write_text(json.dumps({"etf_open_cap": "2万"}), encoding="utf-8")
    with pytest.raises(nex.ConfigError):
        nex.load_config(p)


def test_place_passes_cap_and_incoming_to_open_position_check(tmp_path, capsys, monkeypatch):
    """place 阶段把「本笔金额 + 配置上限」传给 duplicate_position 规则(不再是无参一律拒)。"""
    env = Env(tmp_path, scenario="low_open")
    calls = []
    real = nex.check_no_open_position

    def spy(positions, security, incoming_amount=0.0, *, cap=nex.ETF_OPEN_CAP):
        calls.append((security, incoming_amount, cap))
        return real(positions, security, incoming_amount, cap=cap)

    monkeypatch.setattr(nex, "check_no_open_position", spy)
    assert env.run("place") == 0
    capsys.readouterr()
    assert calls and calls[0][0] == ETF
    assert calls[0][1] == 10000 and calls[0][2] == 20000.0