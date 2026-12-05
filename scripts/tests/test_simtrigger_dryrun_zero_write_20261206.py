# -*- coding: utf-8 -*-
"""sim_trade_trigger dry-run 字节级零写回归(2026-12-06)。

背景: ``_open_db`` 原无条件 ``db.init_db`` → ``ensure_schema`` 每轮 DROP/CREATE
4 视图 + ALTER 预检 + commit, 只重写 DB 文件头字节(md5 每轮必变、业务数据 dump
全等; reviewer §九 实测 signal dry-run m0→m1→m2 抖动链与修复前 nextday_reconcile
同源)。收口后本文件钉死:
  ① 初始化库上 dry-run 连跑 signal×2 + buy_fill×1 → DB md5 M0=M1=M2、业务行
     数逐轮不变; mock 状态文件不隐式创建; broker IO 日志零新增。
  ② 不存在/未初始化(0 字节空文件)的库 dry-run → exit 2 干净报错, 不静默建库。
  ③ 写模式路径行为不变(tmp 库真跑 signal 写模式, inserted/幂等/行数原语义成立,
     不依赖 dry-run 修复)。

隔离: 全部 tmp_path; 环境变量经 monkeypatch 自动还原; 日期用固定历史串
20260105/20260106, 不取 today/weekday(运行日不敏感)。
"""
import hashlib
import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sim_trade_db as sdb  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402

DATES = ["20260105", "20260106", "20260107", "20260108", "20260109",
         "20260112", "20260113", "20260114", "20260115", "20260116",
         "20260119", "20260120", "20260121", "20260122", "20260123"]

BUSINESS_TABLES = ("sim_trade_signal", "sim_trade_order", "sim_trade_fill",
                   "sim_trade_event", "sim_trade_trigger")


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _env(tmp_path: Path) -> Namespace:
    """固定历史日 20260105/20260106 的最小执行环境(同款见 test_sim_trade_trigger_log._env)。"""
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    plan = [{"etf_code": "510300", "etf_name": "沪深300ETF", "prev_close": 4.00,
             "amount": 10000, "signal": "buy", "track_score": 90.0,
             "signal_date": "20260105", "buy_date": "20260106", "rating": "high"}]
    (data / "nextday_plan.json").write_text(
        json.dumps({"date": "20260105", "plan": plan}, ensure_ascii=False),
        encoding="utf-8")
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    (data / "prices_buy.json").write_text(json.dumps({"510300": 4.02}), encoding="utf-8")
    etf_db = tmp_path / "etf.db"
    con = sqlite3.connect(etf_db)
    con.execute("CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT,"
                " open REAL, close REAL, accum_nav REAL, PRIMARY KEY(etf_code, date))")
    con.executemany("INSERT INTO etf_daily VALUES (?,?,?,?,?,?)", [
        ("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
        ("510300", "沪深300ETF", "20260106", 4.02, 4.05, 4.05),
    ])
    con.commit()
    con.close()
    return Namespace(
        date="20260105", db=str(tmp_path / "sim.db"), data_dir=str(data),
        plan_json=str(data / "nextday_plan.json"),
        s06_json=str(data / "kelly_mode_s06_state.json"),
        etf_db=str(etf_db), trade_dates=str(data / "trade_dates.txt"),
        log_dir=str(tmp_path / "logs"), prices_json=None, truncate_to=None,
        dry_run=False, force=True, stage="signal", exec_mode="open_0930",
        executor="mock", scenario="low_open", mock_state=None,
        notify_dry_run=True,
    )


def _counts(db_path: str) -> dict:
    con = sqlite3.connect(db_path)
    try:
        return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in BUSINESS_TABLES}
    finally:
        con.close()


def test_dryrun_rounds_db_zero_write(tmp_path, monkeypatch):
    """① 初始化库上 dry-run 连跑(signal×2 + buy_fill×1) → md5 恒等 + 业务行数不变。"""
    io_dir = tmp_path / "broker_io"
    monkeypatch.setenv("EXEC_BROKER_IO_LOG_DIR", str(io_dir))
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("SIM_EXEC_MODE", raising=False)
    a = _env(tmp_path)
    # 前置: 写模式初始化(dry-run 不建 schema 的消费契约, 同 check_exec_ready :248 先例)
    sdb.init_db(a.db).close()
    # 写模式先落 1 条 signal(给 dry-run buy_fill 一条真实可读的账本行)
    a.dry_run = False
    stats = trig.run_signal(a)
    assert stats["inserted"] == 1, stats
    m0, c0 = _md5(Path(a.db)), _counts(a.db)
    assert c0["sim_trade_signal"] == 1
    # dry-run 两轮 signal + 一轮 buy_fill: md5 逐轮恒等、业务行数不变
    a.dry_run = True
    trig.run_signal(a)
    m1 = _md5(Path(a.db))
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    trig.run_buy_fill(a)
    m2 = _md5(Path(a.db))
    assert m0 == m1 == m2, (m0, m1, m2)
    assert _counts(a.db) == c0
    # mock 状态文件不隐式创建(dry-run 不构建 broker, 状态文件路径也不落)
    assert not Path(str(a.db) + ".mock_broker.json").exists()
    # broker IO 日志零新增(dry-run)
    assert not io_dir.exists() or not any(io_dir.glob("exec_broker_io_*.jsonl"))


def test_dryrun_missing_db_exit2_no_create(tmp_path, capsys):
    """② 不存在的库 dry-run → exit 2 干净报错, 不静默建库(含不建 0 字节空文件)。"""
    a = _env(tmp_path)
    assert not Path(a.db).exists()
    a.dry_run = True
    with pytest.raises(SystemExit) as ei:
        trig.main(["--stage", "signal", "--date", "20260105", "--db", a.db,
                   "--plan-json", a.plan_json, "--s06-json", a.s06_json,
                   "--etf-db", a.etf_db, "--trade-dates", a.trade_dates,
                   "--log-dir", a.log_dir, "--exec-mode", "open_0930",
                   "--dry-run", "--force"])
    assert ei.value.code == 2
    assert "不建库" in capsys.readouterr().err
    assert not Path(a.db).exists(), "dry-run 不得静默建库/建 0 字节空文件"


def test_dryrun_missing_db_exit2_no_create_via_run_signal(tmp_path):
    """run_signal 直调同语义:SystemExit(2) 传出(不静默吞)。"""
    a = _env(tmp_path)
    a.dry_run = True
    with pytest.raises(SystemExit) as ei:
        trig.run_signal(a)
    assert ei.value.code == 2
    assert not Path(a.db).exists()


def test_dryrun_uninitialized_db_exit2(tmp_path, capsys):
    """② 未初始化的库(0 字节空文件/缺表缺视图) dry-run → exit 2, 不建 schema。"""
    a = _env(tmp_path)
    sqlite3.connect(a.db).close()   # 0 字节空文件 = 未初始化
    a.dry_run = True
    with pytest.raises(SystemExit) as ei:
        trig.run_signal(a)
    assert ei.value.code == 2
    assert "未初始化" in capsys.readouterr().err
    assert Path(a.db).stat().st_size == 0, "dry-run 不得给空文件补 schema"


def test_write_mode_unchanged(tmp_path, monkeypatch):
    """③ 写模式路径行为不变: inserted/幂等 ignored/行数原语义, 不依赖 dry-run 修复。"""
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    a = _env(tmp_path)
    monkeypatch.setenv("EXEC_BROKER_IO_LOG_DIR", str(tmp_path / "io"))
    assert not Path(a.db).exists()
    s1 = trig.run_signal(a)
    assert s1["inserted"] == 1 and s1["triggers"] >= 1, s1
    assert _counts(a.db)["sim_trade_signal"] == 1
    # 幂等重跑: 同计划不重复定格
    s2 = trig.run_signal(a)
    assert s2["inserted"] == 0 and s2["ignored"] == 1, s2
    assert _counts(a.db)["sim_trade_signal"] == 1
    # 写模式仍走 init_db(含 ensure_schema): 旧库重开不炸
    s3 = trig.run_signal(a)
    assert s3["ignored"] == 1, s3


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
