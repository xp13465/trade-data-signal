# -*- coding: utf-8 -*-
"""批 3b 3a 前置 + G11 告警接线:历史过期卖出行基线/cutoff、昨日 submitted 补写、
执行器文件锁、6 类告警事件接线(全部打桩,不真发)。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import nextday_exec as nex  # noqa: E402
import sim_file_lock  # noqa: E402
from broker.base import Fill, OrderResult  # noqa: E402

DATE = "20260907"
ETF = "159023"
PREV = "20260904"


def _config(tmp_path, **overrides):
    path = tmp_path / "auto_exec.json"
    payload = {"enabled": True, "executor": "sim", "daily_amount_cap": 10000,
               "max_orders_per_day": 1, "breaker_days": 3, "min_balance": 1000,
               # R1:持久卖出划断日;需要测「缺失」时显式传 sell_cutoff=None。
               "sell_cutoff": "20250101"}
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _base_step(date, seq, action="buy", status="pending", sell_date=None):
    row = {"date": date, "etf_code": ETF, "etf_name": "养殖ETF万家", "amount": 10000,
           "shares_planned": 8900, "status": status, "status_text": status,
           "seq": seq, "action": action, "order_price": 1.123 if action == "buy" else None}
    if sell_date:
        row["sell_date"] = sell_date
    return row


class _FakeBroker:
    def __init__(self, positions=None, trades=None, ents=None):
        self._positions = positions or []
        self._trades = trades or []
        self._ents = ents or []

    def positions(self):
        return self._positions

    def today_trades(self):
        return self._trades

    def today_entrusts(self):
        return self._ents


def test_backfill_prev_submitted_from_position():
    doc = {"steps": [_base_step(PREV, 1, status="submitted"),
                     _base_step(PREV, 2, status="submitted"),
                     _base_step(PREV, 5, action="sell", status="pending", sell_date=DATE)]}
    broker = _FakeBroker(positions=[SimpleNamespace(security=ETF, available_amount=8900,
                                                   amount=8900, cost_price=1.12)])
    n = nex.backfill_prev_submitted(doc, DATE, broker, write=True,
                                    trading_days=[PREV, DATE])
    assert n == 2
    assert {s["status"] for s in doc["steps"] if s["action"] == "buy"} == {"filled"}
    assert doc["steps"][0]["actual_shares"] == 8900
    # 隔日未成交的卖出行为不参与买入对账
    assert doc["steps"][2]["status"] == "pending"


def test_backfill_prev_submitted_insufficient_position_keeps_state():
    doc = {"steps": [_base_step(PREV, 1, status="submitted")]}
    broker = _FakeBroker(positions=[SimpleNamespace(security=ETF, available_amount=100,
                                                   amount=100, cost_price=1.12)])
    assert nex.backfill_prev_submitted(doc, DATE, broker, write=True,
                                       trading_days=[PREV, DATE]) == 0
    assert doc["steps"][0]["status"] == "submitted"


def test_backfill_prev_submitted_dry_run_no_write():
    doc = {"steps": [_base_step(PREV, 1, status="submitted")]}
    broker = _FakeBroker(positions=[SimpleNamespace(security=ETF, available_amount=8900,
                                                   amount=8900, cost_price=1.12)])
    assert nex.backfill_prev_submitted(doc, DATE, broker, write=False,
                                       trading_days=[PREV, DATE]) == 0
    assert doc["steps"][0]["status"] == "submitted"


def test_baseline_report_counts_expired_rows_without_writing(tmp_path, capsys):
    steps = tmp_path / "steps.json"
    steps.write_text(json.dumps({"steps": [
        _base_step("20260801", 5, action="sell", status="pending", sell_date="20260815"),
        _base_step("20260802", 5, action="sell", status="pending", sell_date="20260816"),
        _base_step("20260803", 5, action="sell", status="done", sell_date="20260817"),
    ]}), encoding="utf-8")
    before = steps.read_text(encoding="utf-8")
    argv = ["--baseline-report", "--date", DATE,
            "--config-path", str(_config(tmp_path)), "--steps-path", str(steps)]
    assert nex.main(argv) == 0
    out = capsys.readouterr().out
    assert '"expired_open_rows": 2' in out
    assert steps.read_text(encoding="utf-8") == before


def test_sell_cutoff_skips_history_rows(tmp_path):
    steps = tmp_path / "steps.json"
    steps.write_text(json.dumps({"steps": [
        _base_step("20260801", 5, action="sell", status="pending", sell_date="20260815"),
    ]}), encoding="utf-8")
    env_args = ["--stage", "sell", "--date", DATE, "--scenario", "low_open",
                "--config-path", str(_config(tmp_path)),
                "--breaker-path", str(tmp_path / "b.json"),
                "--audit-path", str(tmp_path / "a.jsonl"),
                "--steps-path", str(steps), "--plan-path", str(tmp_path / "none.json"),
                "--mock-state-path", str(tmp_path / "mock.json"),
                "--trade-dates-path", str(tmp_path / "none.txt"),
                "--sell-cutoff", "20260901", "--retry-interval-sec", "0"]
    assert nex.main(env_args) == 0
    doc = json.loads(steps.read_text(encoding="utf-8"))
    assert doc["steps"][0]["status"] == "pending"  # 历史行不改状态


def _sell_env(tmp_path, *, config_overrides=None, sell_date=DATE, status="pending"):
    """sell 阶段测试环境:临时 steps/config/audit/breaker,全部不触真实数据。"""
    steps = tmp_path / "steps.json"
    steps.write_text(json.dumps({"steps": [
        _base_step(DATE, 5, action="sell", status=status, sell_date=sell_date),
    ]}), encoding="utf-8")
    config = _config(tmp_path, **(config_overrides or {}))

    def argv(extra=None):
        base = ["--stage", "sell", "--date", DATE, "--scenario", "low_open",
                "--config-path", str(config),
                "--breaker-path", str(tmp_path / "b.json"),
                "--audit-path", str(tmp_path / "a.jsonl"),
                "--steps-path", str(steps),
                "--plan-path", str(tmp_path / "none.json"),
                "--mock-state-path", str(tmp_path / "mock.json"),
                "--trade-dates-path", str(tmp_path / "none.txt"),
                "--retry-interval-sec", "0"]
        return base + list(extra or [])

    return steps, config, argv


def test_sell_cutoff_from_persistent_config_applies_without_cli(tmp_path):
    """R1: cutoff 是持久配置,次日 sell 不带命令行参数也不改写历史行。"""
    steps, _config_path, argv = _sell_env(tmp_path, config_overrides={"sell_cutoff": "20260901"},
                                          sell_date="20260815")
    before = steps.read_text(encoding="utf-8")
    assert nex.main(argv()) == 0
    assert steps.read_text(encoding="utf-8") == before  # 文件逐字节不变
    doc = json.loads(steps.read_text(encoding="utf-8"))
    assert doc["steps"][0]["status"] == "pending"


def test_sell_write_mode_without_cutoff_fails_closed(tmp_path, capsys):
    """R1: 写模式 sell 缺 cutoff → exit 2,绝不按老逻辑吞历史行。"""
    _steps, _config_path, argv = _sell_env(tmp_path, config_overrides={"sell_cutoff": None},
                                           sell_date="20260815")
    assert nex.main(argv()) == 2
    assert "sell_cutoff" in capsys.readouterr().err


def test_sell_cutoff_invalid_cli_format_fails_closed(tmp_path, capsys):
    """R1: 旧版传 2026-12-03 会 0 条 skip 静默失效;现严格校验 exit 2。"""
    _steps, _config_path, argv = _sell_env(tmp_path, sell_date="20260815")
    assert nex.main(argv(["--sell-cutoff", "2026-12-03"])) == 2
    assert "YYYYMMDD" in capsys.readouterr().err


def test_sell_cutoff_invalid_config_fails_closed(tmp_path, capsys):
    """R1: 配置文件里的非法格式同样 fail-closed。"""
    _steps, _config_path, argv = _sell_env(tmp_path, config_overrides={"sell_cutoff": "2026123"},
                                           sell_date="20260815")
    assert nex.main(argv()) == 2
    assert "YYYYMMDD" in capsys.readouterr().err


def test_backfill_prev_submitted_old_stuck_row_not_backfilled():
    """R3: 唯一/最新卡单行本身很旧(20260801)→ 不补写、状态保留。"""
    doc = {"steps": [_base_step("20260801", 1, status="submitted")]}
    broker = _FakeBroker(positions=[SimpleNamespace(security=ETF, available_amount=8900,
                                                   amount=8900, cost_price=1.12)])
    n = nex.backfill_prev_submitted(doc, "20261203", broker, write=True,
                                    trading_days=["20261130", "20261201", "20261202",
                                                  "20261203"])
    assert n == 0
    assert doc["steps"][0]["status"] == "submitted"


def test_backfill_prev_submitted_missing_calendar_no_guess():
    """R3: 交易日历缺失 → 不补写(fail-safe,不拿自然日窗口猜)。"""
    doc = {"steps": [_base_step(PREV, 1, status="submitted")]}
    broker = _FakeBroker(positions=[SimpleNamespace(security=ETF, available_amount=8900,
                                                   amount=8900, cost_price=1.12)])
    assert nex.backfill_prev_submitted(doc, DATE, broker, write=True, trading_days=[]) == 0
    assert doc["steps"][0]["status"] == "submitted"


class _SellBroker:
    """卖出阶段最小 stub:固定持仓 + 预设下单结果/异常(不联网)。"""

    scenario = None
    price_overrides = None

    def __init__(self, result=None, *, raise_exc=None):
        self._result = result
        self._raise = raise_exc

    def positions(self):
        return [SimpleNamespace(security=ETF, available_amount=8900, amount=8900,
                                cost_price=1.12)]

    def market_sell(self, security, amount, *, client_order_id=None):
        if self._raise:
            raise self._raise
        assert self._result is not None
        return self._result


def _sell_result(status, **kw):
    return OrderResult(security=ETF, side="sell", status=status, amount=8900, **kw)


def _sell_prices(tmp_path, payload):
    p = tmp_path / "prices.json"
    p.write_text(json.dumps({"prices": {ETF: payload}}), encoding="utf-8")
    return str(p)


def test_sell_stage_alerts_on_risk_rejection(tmp_path, monkeypatch, capsys):
    """R5: 卖出被风控拒绝 → order_failed 告警。"""
    _steps, _config_path, argv = _sell_env(tmp_path)
    seen = []
    monkeypatch.setattr(nex.exec_alerts, "send_event",
                        lambda kind, **kw: seen.append((kind, kw)) or {"kind": kind})
    monkeypatch.setattr(nex, "build_broker", lambda args, config: _SellBroker(_sell_result("filled")))
    prices = _sell_prices(tmp_path, {"prev_close": 1.123, "tail_price": 1.0, "close": 1.0})
    assert nex.main(argv(["--prices-json", prices])) == 0
    assert [k for k, _ in seen] == ["order_failed"]
    assert seen[0][1]["etf"] == ETF and "风控" in seen[0][1]["detail"]
    assert "风控拒单" in capsys.readouterr().out


def test_sell_stage_alerts_on_rejected_order(tmp_path, monkeypatch):
    """R5: 券商卖单拒单 → order_failed 告警。"""
    _steps, _config_path, argv = _sell_env(tmp_path)
    seen = []
    monkeypatch.setattr(nex.exec_alerts, "send_event",
                        lambda kind, **kw: seen.append((kind, kw)) or {"kind": kind})
    monkeypatch.setattr(nex, "build_broker", lambda args, config: _SellBroker(
        _sell_result("rejected", reject_reason="跌停无法卖出")))
    prices = _sell_prices(tmp_path, {"prev_close": 1.123, "close": 1.2})
    assert nex.main(argv(["--prices-json", prices])) == 0
    assert [k for k, _ in seen] == ["order_failed"]
    assert "卖出拒单" in seen[0][1]["detail"]


def test_sell_stage_alerts_on_unfilled_order(tmp_path, monkeypatch):
    """R5: 市价卖出未成交(次日继续卖)→ order_failed 告警。"""
    _steps, _config_path, argv = _sell_env(tmp_path)
    seen = []
    monkeypatch.setattr(nex.exec_alerts, "send_event",
                        lambda kind, **kw: seen.append((kind, kw)) or {"kind": kind})
    monkeypatch.setattr(nex, "build_broker", lambda args, config: _SellBroker(
        _sell_result("submitted", filled_amount=0)))
    prices = _sell_prices(tmp_path, {"prev_close": 1.123, "close": 1.2})
    assert nex.main(argv(["--prices-json", prices])) == 0
    assert [k for k, _ in seen] == ["order_failed"]
    assert "未成交" in seen[0][1]["detail"]


def test_sell_stage_alerts_on_exception(tmp_path, monkeypatch):
    """R5: 卖单客户端异常 → order_failed 告警(不静默)。"""
    _steps, _config_path, argv = _sell_env(tmp_path)
    seen = []
    monkeypatch.setattr(nex.exec_alerts, "send_event",
                        lambda kind, **kw: seen.append((kind, kw)) or {"kind": kind})
    monkeypatch.setattr(nex, "build_broker", lambda args, config: _SellBroker(
        raise_exc=RuntimeError("boom")))
    prices = _sell_prices(tmp_path, {"prev_close": 1.123, "close": 1.2})
    assert nex.main(argv(["--prices-json", prices])) == 0
    assert [k for k, _ in seen] == ["order_failed"]
    assert "异常" in seen[0][1]["detail"]


def test_executor_file_lock_blocks_second_writer(tmp_path):
    env = _min_env(tmp_path)
    ok, handle = sim_file_lock.try_acquire(env["steps"])
    assert ok
    try:
        rc = nex.main(env["argv"]("place"))
    finally:
        sim_file_lock.release(handle)
    assert rc == 3


def test_breaker_event_alerts_and_exits(tmp_path, monkeypatch):
    env = _min_env(tmp_path)
    Path(env["breaker"]).write_text(json.dumps({"breaker_until": "20260910",
                                                "consecutive_failures": 3}),
                                    encoding="utf-8")
    seen = []
    monkeypatch.setattr(nex.exec_alerts, "send_event",
                        lambda kind, **kw: seen.append((kind, kw)) or {"kind": kind})
    assert nex.main(env["argv"]("place")) == 0
    assert [k for k, _ in seen] == ["breaker"]


def test_insufficient_funds_event_on_place_risk(tmp_path, monkeypatch):
    env = _min_env(tmp_path, config_overrides={"min_balance": 500000})
    seen = []
    monkeypatch.setattr(nex.exec_alerts, "send_event",
                        lambda kind, **kw: seen.append((kind, kw)) or {"kind": kind})
    assert nex.main(env["argv"]("place")) == 0
    assert "insufficient_funds" in [k for k, _ in seen]


def test_reconcile_mismatch_detection_and_alert(tmp_path, monkeypatch):
    doc = {"steps": [_base_step(DATE, 1, status="filled"),
                     _base_step(DATE, 2, status="submitted"),
                     _base_step(DATE, 3, status="pending")]}
    assert nex.detect_reconcile_mismatch(doc, DATE, _FakeBroker(trades=[])) == [
        f"{ETF} 账本已成交但券商无当日成交回报"]
    trade = Fill(fill_id="f1", security=ETF, side="buy", price=1.123, amount=8900)
    doc2 = {"steps": [_base_step(DATE, 1, status="pending"),
                      _base_step(DATE, 2, status="pending"),
                      _base_step(DATE, 3, status="pending")]}
    mism = nex.detect_reconcile_mismatch(doc2, DATE, _FakeBroker(trades=[trade]))
    assert mism and "券商有成交但账本未回写" in mism[0]
    assert nex.detect_reconcile_mismatch(doc2, DATE, _FakeBroker(
        trades=[Fill(fill_id="f2", security="510300", side="buy", price=1.0, amount=100)])) == []


def test_all_six_alert_kinds_dispatch(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(nex.exec_alerts, "send_event",
                        lambda kind, **kw: seen.append(kind) or {"kind": kind})
    args = SimpleNamespace(date=DATE, notify_dry_run=True)
    for kind in nex.exec_alerts.ALERT_EVENTS:
        nex._alert(args, kind, etf=ETF, detail="test")
    assert seen == list(nex.exec_alerts.ALERT_EVENTS)


def _min_env(tmp_path: Path, config_overrides=None):
    steps = tmp_path / "steps.json"
    steps.write_text(json.dumps({"steps": [
        _base_step(DATE, 1), _base_step(DATE, 2), _base_step(DATE, 3),
        _base_step(DATE, 5, action="sell", status="pending", sell_date="20260918"),
    ]}), encoding="utf-8")
    config = _config(tmp_path, **(config_overrides or {}))
    breaker = tmp_path / "b.json"
    audit = tmp_path / "a.jsonl"

    def argv(stage):
        return ["--stage", stage, "--date", DATE, "--scenario", "low_open",
                "--config-path", str(config), "--breaker-path", str(breaker),
                "--audit-path", str(audit), "--steps-path", str(steps),
                "--plan-path", str(tmp_path / "none.json"),
                "--mock-state-path", str(tmp_path / "mock.json"),
                "--trade-dates-path", str(tmp_path / "none.txt"),
                "--retry-interval-sec", "0"]

    return {"steps": str(steps), "breaker": str(breaker), "argv": argv}