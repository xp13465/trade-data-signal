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
from broker.base import Fill  # noqa: E402

DATE = "20260907"
ETF = "159023"
PREV = "20260904"


def _config(tmp_path, **overrides):
    path = tmp_path / "auto_exec.json"
    payload = {"enabled": True, "executor": "sim", "daily_amount_cap": 10000,
               "max_orders_per_day": 1, "breaker_days": 3, "min_balance": 1000}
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
    n = nex.backfill_prev_submitted(doc, DATE, broker, write=True)
    assert n == 2
    assert {s["status"] for s in doc["steps"] if s["action"] == "buy"} == {"filled"}
    assert doc["steps"][0]["actual_shares"] == 8900
    # 隔日未成交的卖出行为不参与买入对账
    assert doc["steps"][2]["status"] == "pending"


def test_backfill_prev_submitted_insufficient_position_keeps_state():
    doc = {"steps": [_base_step(PREV, 1, status="submitted")]}
    broker = _FakeBroker(positions=[SimpleNamespace(security=ETF, available_amount=100,
                                                   amount=100, cost_price=1.12)])
    assert nex.backfill_prev_submitted(doc, DATE, broker, write=True) == 0
    assert doc["steps"][0]["status"] == "submitted"


def test_backfill_prev_submitted_dry_run_no_write():
    doc = {"steps": [_base_step(PREV, 1, status="submitted")]}
    broker = _FakeBroker(positions=[SimpleNamespace(security=ETF, available_amount=8900,
                                                   amount=8900, cost_price=1.12)])
    assert nex.backfill_prev_submitted(doc, DATE, broker, write=False) == 0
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