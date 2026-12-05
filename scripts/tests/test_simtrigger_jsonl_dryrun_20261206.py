# -*- coding: utf-8 -*-
"""sim_trade_trigger dry-run 日志面零写回归(2026-12-06, reviewer P2)。

背景: 四个 stage 末尾的 ``jsonl_log`` 聚合统计行(写 ``data/logs/sim_trade_run_YYYYMMDD.jsonl``)
原在 dry-run 下仍向 ``--log-dir`` mkdir+append 一行, 且该行无 dry_run 标记 → 会混进
``export_sim_trade.export_runs``(:367 读同前缀)的真实运行口径。收口后 dry-run **不写
任何日志文件**(连目录都不建), 观测走 stdout(``main`` 末尾 ``print(stats)``, 两模式同口径)。

钉死:
  ① 四个 stage(signal/buy_fill/sell_order/settle)dry-run → ``--log-dir`` 零文件(目录不建);
  ② 已有日志文件的场景 dry-run → 文件字节级无新行;
  ③ 写模式同场景 → 日志行照常产生, 字段黄金样本(stage/date/rows/inserted/.../at/plan_file_sha256);
  ④ 根因断言: dry-run 下 ``jsonl_log`` 零调用(删掉调用点守卫本文件必红 = 判别力关)。

隔离: 全 tmp_path; 环境变量经 monkeypatch 自动还原; 日期用固定历史串 20260105/20260106,
不取 today/weekday(运行日不敏感)。
"""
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


def _env(tmp_path: Path) -> Namespace:
    """固定历史日 20260105/20260106 的最小执行环境(同 test_simtrigger_dryrun_zero_write_20261206._env)。"""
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


def _log_files(log_dir: str) -> list:
    p = Path(log_dir)
    return sorted(p.glob("*")) if p.exists() else []


def test_dryrun_all_stages_logdir_zero_files(tmp_path, monkeypatch):
    """① 四个 stage dry-run → --log-dir 零文件(目录不建); jsonl_log 零调用(判别力)。"""
    io_dir = tmp_path / "broker_io"
    monkeypatch.setenv("EXEC_BROKER_IO_LOG_DIR", str(io_dir))
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("SIM_EXEC_MODE", raising=False)
    a = _env(tmp_path)
    # 前置: 写模式初始化库(dry-run 不建 schema 契约) + 落 1 条 signal 供 buy_fill 读
    sdb.init_db(a.db).close()
    a.dry_run = False
    stats = trig.run_signal(a)
    assert stats["inserted"] == 1, stats
    # 写模式自身产生的日志文件(镜像+统计行)先清场, 只验 dry-run 面
    assert _log_files(a.log_dir), "写模式应已产生日志文件"
    for f in _log_files(a.log_dir):
        f.unlink()
    # 判别力探针: 记录 jsonl_log 调用(守卫被删时 dry-run 必调用 → 本用例必红)
    calls: list = []
    orig = trig.jsonl_log

    def probe(log_dir, date, payload):
        calls.append((date, payload.get("stage")))
        return orig(log_dir, date, payload)

    monkeypatch.setattr(trig, "jsonl_log", probe)
    # dry-run 跑满四阶段(日期/价格按各 stage 最小输入; sell/settle 无持仓=空跑路径)
    a.dry_run = True
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    trig.run_buy_fill(a)
    a.date, a.prices_json = "20260107", None
    trig.run_sell_order(a)
    trig.run_settle(a)
    assert calls == [], f"dry-run 不得调用 jsonl_log(旧守卫被删?): {calls}"
    assert _log_files(a.log_dir) == [], "dry-run 后 log-dir 必须零文件"
    assert not Path(a.log_dir).exists() or not any(Path(a.log_dir).iterdir()), \
        "dry-run 不得在 --log-dir 建目录/留文件"


def test_dryrun_no_new_line_in_existing_file(tmp_path, monkeypatch):
    """② 已有日志文件的场景 dry-run → 文件字节级无新行。"""
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("SIM_EXEC_MODE", raising=False)
    a = _env(tmp_path)
    trig.run_signal(a)          # 写模式: 产生 1 行
    fp = Path(a.log_dir) / "sim_trade_run_20260105.jsonl"
    before = fp.read_bytes()
    assert before.count(b"\n") == 1
    a.dry_run = True
    trig.run_signal(a)
    assert fp.read_bytes() == before, "dry-run 不得向既有日志文件 append 新行"


def test_writemode_golden_line_fields(tmp_path, monkeypatch):
    """③ 写模式同场景 → 日志行照常产生, 字段黄金样本与现状逐项一致。"""
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    monkeypatch.delenv("SIM_EXEC_MODE", raising=False)
    monkeypatch.setenv("EXEC_BROKER_IO_LOG_DIR", str(tmp_path / "io"))
    a = _env(tmp_path)
    stats = trig.run_signal(a)
    assert stats["inserted"] == 1 and stats["triggers"] == 1, stats
    fp = Path(a.log_dir) / "sim_trade_run_20260105.jsonl"
    lines = fp.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    obj = json.loads(lines[0])
    # jsonl_log 头字段 + run_signal stats 全键(黄金样本: 与修前写模式逐字段一致)
    assert set(obj) == {"at", "plan_file_sha256", "stage", "date", "rows",
                        "inserted", "ignored", "skipped", "superseded", "triggers"}, obj
    assert obj["stage"] == "signal"
    assert obj["date"] == "20260105"
    assert (obj["rows"], obj["inserted"], obj["ignored"]) == (1, 1, 0)
    assert (obj["skipped"], obj["superseded"], obj["triggers"]) == (0, 0, 1)
    assert obj["plan_file_sha256"] == trig.db.file_sha256(a.plan_json)
    assert isinstance(obj["at"], str) and obj["at"]
    # buy_fill 写模式(同场景延续): 行照常产生且 stage 字段正确
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    stats_b = trig.run_buy_fill(a)
    assert stats_b["stage"] == "buy_fill", stats_b
    line_b = json.loads(
        (Path(a.log_dir) / "sim_trade_run_20260106.jsonl").read_text(encoding="utf-8"))
    assert line_b["stage"] == "buy_fill" and line_b["date"] == "20260106"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
