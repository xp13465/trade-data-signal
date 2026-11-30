# -*- coding: utf-8 -*-
"""check_sim_trade_trigger_consistency.py: 结构/双向/JSONL 镜像/引用四层闸门正反例。"""
import json
import sqlite3
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sim_trade_trigger_consistency as gate  # noqa: E402
import sim_trade_db as db  # noqa: E402

DATE = "20260106"


def _seed(tmp_path: Path, *, write_jsonl=True, trigger_id="trg_1", fill_id="fill_1"):
    db_path = tmp_path / "sim.db"
    con = db.init_db(db_path)
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_signal (signal_id, signal_date, exec_date, sell_due_date, index_id,"
        " etf_code, source, frozen_at, trigger_source, created_at)"
        " VALUES ('sig_1','20260105','20260106','20260119','IDX','510300','log',?,'test',?)",
        (now, now))
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, intended_at,"
        " triggered_at, trigger_source, created_at)"
        " VALUES ('ord_1','sig_1','buy','open','510300','09:30',?,'test',?)", (now, now))
    con.execute(
        "INSERT INTO sim_trade_fill (fill_id, order_id, trigger_id, side, fill_date, price_kind,"
        " price_raw, source, created_at) VALUES (?,'ord_1','trg_1','buy','20260106','open',4.0,'test',?)",
        (fill_id, now))
    db.record_trigger(
        con, trigger_id=trigger_id, stage="buy_fill", business_date=DATE, action="buy",
        intended_at="2026-01-06T09:50:00+08:00", triggered_at=now, finished_at=now,
        status="filled", reason="buy_fill_ok", signal_id="sig_1", order_id="ord_1",
        fill_id=fill_id, etf_code="510300", side="buy")
    con.commit()
    row = con.execute("SELECT * FROM sim_trade_trigger WHERE trigger_id=?", (trigger_id,)).fetchone()
    con.close()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    if write_jsonl:
        rec = dict(row)
        rec["decision"] = {}
        rec["snapshot"] = {}
        rec.pop("decision_json", None)
        rec.pop("snapshot_json", None)
        (log_dir / f"sim_trade_trigger_{DATE}.jsonl").write_text(
            json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    return db_path, log_dir


def test_pass_on_consistent_db(tmp_path):
    db_path, logs = _seed(tmp_path)
    out = gate.run(db_path, logs)
    assert out["pass"] is True, out["failures"]


def test_missing_jsonl_mirror_fails(tmp_path):
    db_path, logs = _seed(tmp_path, write_jsonl=False)
    out = gate.run(db_path, logs)
    assert out["pass"] is False
    assert any("缺 sim_trade_trigger_20260106.jsonl" in f for f in out["failures"])


def test_tampered_jsonl_extra_line_fails(tmp_path):
    db_path, logs = _seed(tmp_path)
    fp = logs / f"sim_trade_trigger_{DATE}.jsonl"
    with open(fp, "a", encoding="utf-8") as f:
        f.write(json.dumps({"trigger_id": "ghost"}) + "\n")
    out = gate.run(db_path, logs)
    assert out["pass"] is False
    assert any("JSONL独有=1" in f for f in out["failures"])


def test_tampered_fill_trigger_link_fails(tmp_path):
    db_path, logs = _seed(tmp_path)
    con = sqlite3.connect(db_path)
    # 绕过 append-only 触发器(闸门要能抓数据面漂移, 这里直接关触发器模拟外部篡改)
    con.execute("DROP TRIGGER trg_sim_fill_no_update")
    con.execute("UPDATE sim_trade_fill SET trigger_id='other' WHERE fill_id='fill_1'")
    con.commit()
    con.close()
    out = gate.run(db_path, logs)
    assert out["pass"] is False
    assert any("双向" in f for f in out["failures"])


def test_bad_order_reference_fails(tmp_path):
    db_path, logs = _seed(tmp_path)
    con = sqlite3.connect(db_path)
    con.execute("DROP TRIGGER trg_sim_trigger_no_update")
    con.execute("UPDATE sim_trade_trigger SET order_id='missing' WHERE trigger_id='trg_1'")
    con.commit()
    con.close()
    out = gate.run(db_path, logs)
    assert out["pass"] is False
    assert any("order_id 不在 sim_trade_order" in f for f in out["failures"])


def test_pre_migration_db_passes_as_not_activated(tmp_path):
    """部署窗口: 新代码已上线但四阶段尚未跑过 init_db(旧库无表无列)不算漂移。"""
    db_path = tmp_path / "old.db"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE sim_trade_fill (fill_id TEXT PRIMARY KEY, order_id TEXT, side TEXT)")
    con.execute("INSERT INTO sim_trade_fill VALUES ('f_old','o_old','buy')")
    con.commit()
    con.close()
    out = gate.run(db_path, tmp_path / "logs")
    assert out["pass"] is True and "尚未激活" in out["note"]


def test_missing_db_fails(tmp_path):
    out = gate.run(tmp_path / "nope.db", tmp_path / "logs")
    assert out["pass"] is False and "DB 不存在" in out["failures"][0]