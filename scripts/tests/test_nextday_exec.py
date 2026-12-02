# -*- coding: utf-8 -*-
"""G8/G9 执行器骨架测试(批 3a,2026-12-03)。

覆盖:decision A/B/C/C2/D、幂等重跑 inserted=0、dry-run 零写、AUTO_EXEC 开关 off 零写、
熔断拦截 + --reset-breaker 恢复、--cancel-all、开关审计、real fail-closed。

红线:全部 MockBroker + tmp_path,不发外网/不下真实单/不写真实数据树。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import nextday_exec as nex
from exec_steps import StateTransitionError, advance_to, apply_transition, load_doc, save_doc

ETF = "159023"
DATE = "20260907"
SELL_DATE = "20260918"


def _steps(date=DATE, etf=ETF, prev_close=1.123, amount=10000, shares=8900,
           status="pending", sell_date=SELL_DATE):
    base = {"date": date, "etf_code": etf, "etf_name": "养殖ETF万家", "amount": amount,
            "shares_planned": shares, "status": status, "status_text": "待执行"}
    return [
        dict(base, seq=1, time_slot="09:15", action="buy", order_price=prev_close),
        dict(base, seq=2, time_slot="09:25", action="buy", order_price=prev_close),
        dict(base, seq=3, time_slot="14:55", action="buy", order_price=prev_close),
        dict(base, seq=5, time_slot="D+10 14:55", action="sell", order_price=None,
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
        self.scenario = scenario
        self.config.write_text(json.dumps({
            "enabled": enabled, "executor": "sim", "daily_amount_cap": 10000,
            "max_orders_per_day": 1, "breaker_days": 3, "min_balance": 1000,
        }), encoding="utf-8")
        doc = {"schema_version": "v1", "steps": step_rows if step_rows is not None else _steps()}
        self.steps.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def args(self, stage: str, date: str = DATE, extra=None):
        argv = ["--stage", stage, "--date", date, "--scenario", self.scenario,
                "--config-path", str(self.config), "--breaker-path", str(self.breaker),
                "--audit-path", str(self.audit), "--steps-path", str(self.steps),
                "--plan-path", str(self.plan), "--mock-state-path", str(self.mock_state)]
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
    rows = _steps(DATE) + _steps("20260908") + _steps("20260909")
    env = Env(tmp_path, enabled=True, scenario="low_open", step_rows=rows)
    for day in (DATE, "20260908", "20260909"):
        assert env.run("summary", date=day) == 0
    capsys.readouterr()
    breaker = json.loads(env.breaker.read_text(encoding="utf-8"))
    assert breaker["breaker_until"] == "20260912"
    assert env.run("place", date="20260910") == 0
    out = capsys.readouterr().out
    assert "breaker=on" in out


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