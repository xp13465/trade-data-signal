# -*- coding: utf-8 -*-
"""批 3b G11b:D+10 到期卖出提醒(打桩,不真发;dedup key/window 断言)。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sell_due_reminder as rem  # noqa: E402
import exec_alerts  # noqa: E402
import sim_trade_db as db  # noqa: E402

DAY = "20261207"


def _seed(tmp_path: Path, sell_due: str = DAY) -> Path:
    db_path = tmp_path / "sim_trade.db"
    con = db.init_db(db_path)
    now = db.now_iso()
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": "sig1", "schema_version": 2, "strategy": "A",
        "signal_date": "20261123", "exec_date": "20261124", "sell_due_date": sell_due,
        "index_id": "510300", "etf_code": "510300", "etf_name": "沪深300ETF",
        "signal": "buy", "source": "log", "frozen_at": now,
        "trigger_source": "nextday_plan.json", "created_at": now,
    })
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": "ord1", "signal_id": "sig1", "strategy": "A", "side": "buy",
        "action": "open", "etf_code": "510300", "intended_at": "09:30",
        "triggered_at": now, "trigger_source": "test", "initial_status": "filled",
        "created_at": now,
    })
    db.insert_or_ignore(con, "sim_trade_fill", {
        "fill_id": "fill1", "order_id": "ord1", "side": "buy", "fill_date": "20261124",
        "fill_time": "09:30", "price_kind": "open", "price_raw": 4.0,
        "shares_real": 2400.0, "source": "realtime", "status": "confirmed",
        "executor": "sim", "created_at": now,
    })
    con.commit()
    con.close()
    return db_path


def test_due_today_sends_one_stub_message(tmp_path, monkeypatch):
    db_path = _seed(tmp_path)
    calls = []

    class _Proc:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(exec_alerts.subprocess, "run",
                        lambda argv, **k: (calls.append(argv), _Proc())[1])
    rc = rem.main(["--date", DAY, "--db", str(db_path),
                   "--steps-path", str(tmp_path / "none.json"), "--notify-dry-run"])
    assert rc == 0
    assert len(calls) == 1
    argv = calls[0]
    assert "今日到期卖出" in argv[2]
    assert argv[argv.index("--dedup-key") + 1] == f"sell_due_{DAY}_510300"
    assert argv[argv.index("--dedup-window") + 1] == "86400"
    assert "--severe" in argv and "--dry-run" in argv


def test_no_due_rows_sends_nothing(tmp_path, monkeypatch):
    db_path = _seed(tmp_path, sell_due="20261208")
    calls = []
    monkeypatch.setattr(exec_alerts.subprocess, "run", lambda *a, **k: calls.append(a))
    rc = rem.main(["--date", DAY, "--db", str(db_path),
                   "--steps-path", str(tmp_path / "none.json"), "--notify-dry-run"])
    assert rc == 0 and calls == []


def test_closed_position_not_reminded(tmp_path, monkeypatch):
    db_path = _seed(tmp_path)
    now = db.now_iso()
    con = db.init_db(db_path)
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": "ord2", "signal_id": "sig1", "strategy": "A", "side": "sell",
        "action": "close", "etf_code": "510300", "intended_at": "14:55",
        "triggered_at": now, "trigger_source": "test", "initial_status": "filled",
        "created_at": now,
    })
    db.insert_or_ignore(con, "sim_trade_fill", {
        "fill_id": "fill2", "order_id": "ord2", "side": "sell", "fill_date": DAY,
        "fill_time": "22:45", "price_kind": "close", "price_raw": 4.2,
        "shares_real": 2400.0, "source": "etf_daily", "status": "confirmed",
        "executor": "sim", "created_at": now,
    })
    con.commit()
    con.close()
    calls = []
    monkeypatch.setattr(exec_alerts.subprocess, "run", lambda *a, **k: calls.append(a))
    rc = rem.main(["--date", DAY, "--db", str(db_path),
                   "--steps-path", str(tmp_path / "none.json"), "--notify-dry-run"])
    assert rc == 0 and calls == []


def test_steps_source_dedupes_with_ledger(tmp_path):
    db_path = _seed(tmp_path)
    steps = tmp_path / "steps.json"
    steps.write_text(json.dumps({"steps": [
        {"date": "20261124", "seq": 5, "action": "sell", "etf_code": "510300",
         "sell_date": DAY, "status": "pending"}]}), encoding="utf-8")
    rows = rem.collect_due(db_path, steps, DAY)
    assert len(rows) == 1
    assert rows[0]["etf_code"] == "510300"


# ── #451 审查 P1: 被 duplicate_position 跳过(从未买入)的信号不催卖 ──────────
def _add_unfilled_signal(db_path: Path, code: str, sell_due: str = DAY) -> None:
    con = db.init_db(db_path)
    now = db.now_iso()
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": f"sig_skip_{code}", "schema_version": 2, "strategy": "A",
        "signal_date": "20261123", "exec_date": "20261124", "sell_due_date": sell_due,
        "index_id": code, "etf_code": code, "etf_name": f"ETF{code}",
        "signal": "buy", "source": "log", "frozen_at": now,
        "trigger_source": "nextday_plan.json", "created_at": now,
    })
    con.commit()
    con.close()


def test_duplicate_position_skip_not_reminded(tmp_path, monkeypatch):
    """被 skip 的信号 sell_due 到期但从未买入(账本 buy_fill_id 空)→ 不催卖、不发提醒。

    判别力: 即 steps 的卖出行(买入前一天就写好)仍在, 也要按「无真实买入」交叉排除,
    否则到期日会对从没买到的标的发 critical 提醒(#451 审查 P1 双源缺口)。
    """
    db_path = tmp_path / "sim_trade.db"
    db.init_db(db_path).close()
    _add_unfilled_signal(db_path, "510300")
    steps = tmp_path / "steps.json"
    steps.write_text(json.dumps({"steps": [
        {"date": "20261124", "seq": 5, "action": "sell", "etf_code": "510300",
         "sell_date": DAY, "status": "pending"}]}), encoding="utf-8")
    assert rem.collect_due(db_path, steps, DAY) == []
    calls = []
    monkeypatch.setattr(exec_alerts.subprocess, "run", lambda *a, **k: calls.append(a))
    rc = rem.main(["--date", DAY, "--db", str(db_path),
                   "--steps-path", str(steps), "--notify-dry-run"])
    assert rc == 0 and calls == []


def test_skipped_vs_real_mixed_only_real_reminded(tmp_path):
    """同到期日: 510300 真持仓照发, 510500 被 skip(无买入)排除。"""
    db_path = _seed(tmp_path)  # 510300 真买 + 真持仓
    _add_unfilled_signal(db_path, "510500")
    steps = tmp_path / "steps.json"
    steps.write_text(json.dumps({"steps": [
        {"date": "20261124", "seq": 5, "action": "sell", "etf_code": "510300",
         "sell_date": DAY, "status": "pending"},
        {"date": "20261124", "seq": 5, "action": "sell", "etf_code": "510500",
         "sell_date": DAY, "status": "pending"}]}), encoding="utf-8")
    rows = rem.collect_due(db_path, steps, DAY)
    assert [r["etf_code"] for r in rows] == ["510300"]