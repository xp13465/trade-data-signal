#!/usr/bin/env python3
"""check_sim_trade_trigger_consistency.py - 模拟交易触发器日志一致性闸门。

五层检查(设计 docs/auto-trade/sim-trade-trigger-log-design-20261130.md §11.4):
  ① 结构: sim_trade_trigger 表存在、10 条 append-only 触发器、6 个索引齐全;
  ② DB 内双向一致: 每条 fill.trigger_id 非空的成交, 存在同 ID 触发器且 trigger.fill_id==fill.fill_id;
     每条 fill_id 非空的触发器, 能解析到成交且 fill.trigger_id 同值;
  ③ DB ↔ JSONL 按 business_date: DB 行数 == JSONL 行数, trigger_id 集合一致(缺镜像文件=FAIL);
  ④ 引用完整性: 非空 order_id/signal_id 必须能解析到账本行(空 ID 允许, 真实客户端阶段才约束);
  ⑤ D1-D3 绝不允许的重复买入对账(同日同 ETF 多笔有效买入 / 同 exec_date 同 ETF 多条
     有效 signal / 同一 order 多笔有效买入), 任一非 0 ⇒ FAIL(2026-12-27, #451;
     依据 docs/ops/sim-159059-dup-diagnosis-20261227.md §6.4)。

退出码: 0=全 PASS, 1=任一层 FAIL(打印 failures)。
用法: python3 scripts/check_sim_trade_trigger_consistency.py --db data/sim_trade.db --log-dir data/logs
挂点: scripts/simtrade_export_publish.sh(export 写 staging 成功后、原子发布与 R2 上传前);
FAIL ⇒ staging 丢弃、正式 simtrade.json 保持上一份可信版、不上传(2026-12-24 P0-5c 方案A)。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sim_trade_db as db  # noqa: E402

EXPECTED_TRIGGER_COUNT = 10
REQUIRED_INDEXES = (
    "idx_sim_trigger_date", "idx_sim_trigger_status", "idx_sim_trigger_signal",
    "idx_sim_trigger_order", "idx_sim_trigger_fill", "idx_sim_trigger_exec",
)


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone() is not None


def _column_exists(con: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        return column in {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return False


def check_structure(con: sqlite3.Connection) -> list[str]:
    fails = []
    if not _table_exists(con, "sim_trade_trigger"):
        return ["结构: sim_trade_trigger 表不存在(先跑 --init 或任一真实阶段)"]
    info = db.check_db(con)
    if info["trigger_count"] != EXPECTED_TRIGGER_COUNT:
        fails.append(f"结构: append-only 触发器数={info['trigger_count']} 期望 {EXPECTED_TRIGGER_COUNT}")
    idx = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_sim_trigger_%'").fetchall()}
    missing = [name for name in REQUIRED_INDEXES if name not in idx]
    if missing:
        fails.append("结构: 缺索引 " + ",".join(missing))
    return fails


def check_bidirectional(con: sqlite3.Connection) -> list[str]:
    fails = []
    if not _table_exists(con, "sim_trade_trigger"):
        return ["双向: 触发器表不存在"]
    # ① fill.trigger_id -> trigger.fill_id
    bad = con.execute(
        "SELECT f.fill_id, f.trigger_id FROM sim_trade_fill f"
        " LEFT JOIN sim_trade_trigger t ON t.trigger_id=f.trigger_id"
        " WHERE f.trigger_id IS NOT NULL AND (t.trigger_id IS NULL OR t.fill_id<>f.fill_id)"
    ).fetchall()
    if bad:
        fails.append(f"双向: {len(bad)} 条成交的 trigger_id 无法解析到同 fill 触发器: "
                     + ", ".join(r[0] for r in bad[:5]))
    # ② trigger.fill_id -> fill.trigger_id
    bad = con.execute(
        "SELECT t.trigger_id, t.fill_id FROM sim_trade_trigger t"
        " LEFT JOIN sim_trade_fill f ON f.fill_id=t.fill_id"
        " WHERE t.fill_id IS NOT NULL AND (f.fill_id IS NULL OR f.trigger_id IS NULL"
        " OR f.trigger_id<>t.trigger_id)").fetchall()
    if bad:
        fails.append(f"双向: {len(bad)} 条触发器的 fill_id 无法解析到同 trigger 成交: "
                     + ", ".join(r[0] for r in bad[:5]))
    return fails


def _read_jsonl(path: Path) -> tuple[dict, list[str]]:
    ids: dict[str, int] = {}
    errs = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return {}, [f"{path.name}: 无法读取 {exc}"]
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            errs.append(f"{path.name}:{lineno}: 非法 JSON")
            continue
        tid = rec.get("trigger_id")
        if not tid:
            errs.append(f"{path.name}:{lineno}: 缺 trigger_id")
            continue
        ids[tid] = ids.get(tid, 0) + 1
    return ids, errs


def check_jsonl_mirror(con: sqlite3.Connection, log_dir: str | Path) -> list[str]:
    if not _table_exists(con, "sim_trade_trigger"):
        return ["镜像: 触发器表不存在"]
    fails = []
    by_date: dict[str, set[str]] = {}
    for r in con.execute("SELECT business_date, trigger_id FROM sim_trade_trigger").fetchall():
        by_date.setdefault(r[0], set()).add(r[1])
    d = Path(log_dir)
    for date, ids in sorted(by_date.items()):
        fp = d / f"sim_trade_trigger_{date}.jsonl"
        if not fp.exists():
            fails.append(f"镜像: {date} DB 有 {len(ids)} 条触发器但缺 {fp.name}")
            continue
        got, errs = _read_jsonl(fp)
        fails.extend(f"镜像: {e}" for e in errs)
        dup = {k: v for k, v in got.items() if v > 1}
        if dup:
            fails.append(f"镜像: {fp.name} 有重复 trigger_id {len(dup)} 个")
        if set(got) != ids:
            fails.append(
                f"镜像: {date} DB={len(ids)} 行 / JSONL={len(got)} 行, "
                f"DB独有={len(ids - set(got))} JSONL独有={len(set(got) - ids)}")
    return fails


def check_references(con: sqlite3.Connection) -> list[str]:
    if not _table_exists(con, "sim_trade_trigger"):
        return ["引用: 触发器表不存在"]
    fails = []
    bad_orders = con.execute(
        "SELECT COUNT(*) FROM sim_trade_trigger t WHERE t.order_id IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM sim_trade_order o WHERE o.order_id=t.order_id)").fetchone()[0]
    if bad_orders:
        fails.append(f"引用: {bad_orders} 条触发器的 order_id 不在 sim_trade_order")
    bad_signals = con.execute(
        "SELECT COUNT(*) FROM sim_trade_trigger t WHERE t.signal_id IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM sim_trade_signal s WHERE s.signal_id=t.signal_id)").fetchone()[0]
    if bad_signals:
        fails.append(f"引用: {bad_signals} 条触发器的 signal_id 不在 sim_trade_signal")
    return fails


def check_no_duplicate_buys(con: sqlite3.Connection) -> list[str]:
    """D1-D3:绝不允许的重复买入对账(docs/ops/sim-159059-dup-diagnosis-20261227.md §6.4)。

    任一查询非空 ⇒ FAIL。只拦「同一笔/同一天被写两遍」;同一 ETF 不同信号日各买一笔是
    正常形态(各自到期日卖出,见 pending #451),不在此拦。
      D1 同日同 ETF 多笔有效买入(按 active executor 过滤:同库 mock+real 双执行器各一笔
         是 R4 合法态,仓位视图只算 1 行;不过滤会把合法双执行器误判成重复。见
         v_sim_signal_executor / test_sim_trade_executor_20261203.py:192)
      D2 同 exec_date 同 ETF 多条有效 signal
      D3 同一 order 多笔有效买入
    """
    checks = (
        ("D1", "同日同 ETF 多笔有效买入",
         "SELECT f.fill_date, s.etf_code, COUNT(*) n FROM v_sim_fill_effective f"
         " JOIN sim_trade_order o ON o.order_id=f.order_id"
         " JOIN v_sim_signal_effective s ON s.signal_id=o.signal_id"
         " JOIN v_sim_signal_executor e ON e.signal_id=s.signal_id"
         " WHERE f.side='buy' AND COALESCE(f.executor,'sim')=e.executor"
         " GROUP BY f.fill_date, s.etf_code HAVING COUNT(*)>1"),
        ("D2", "同 exec_date 同 ETF 多条有效 signal",
         "SELECT exec_date, etf_code, COUNT(*) n FROM v_sim_signal_effective"
         " GROUP BY exec_date, etf_code HAVING COUNT(*)>1"),
        ("D3", "同一 order 多笔有效买入",
         "SELECT o.order_id, COUNT(*) n FROM v_sim_fill_effective f"
         " JOIN sim_trade_order o ON o.order_id=f.order_id"
         " WHERE f.side='buy' GROUP BY o.order_id HAVING COUNT(*)>1"),
    )
    fails = []
    for tag, label, sql in checks:
        try:
            rows = con.execute(sql).fetchall()
        except sqlite3.Error as exc:  # 视图缺失/库损坏都算 FAIL(不能静默放过)
            fails.append(f"{tag}: {label} 对账查询失败: {exc}")
            continue
        if rows:
            sample = ", ".join(str(tuple(r)) for r in rows[:3])
            fails.append(f"{tag}: {label} 违反 {len(rows)} 组: {sample}")
    return fails


def run(db_path: str | Path, log_dir: str | Path) -> dict:
    p = Path(db_path)
    if not p.exists():
        return {"db": p.name, "pass": False, "failures": ["DB 不存在: " + p.name]}
    con = db.connect(p)
    try:
        # 部署时点窗口: 新代码已上线但还没有任何阶段跑过 init_db ⇒ 旧库(无表无列)。
        # 这是「功能尚未激活」不是漂移; 若列已在而表缺, 才是真异常, 继续往下判 FAIL。
        if not _table_exists(con, "sim_trade_trigger") and not _column_exists(
                con, "sim_trade_fill", "trigger_id"):
            return {"db": p.name, "log_dir": str(Path(log_dir).name), "pass": True,
                    "failures": [], "note": "触发器日志尚未激活(旧库): 等下一次四阶段运行自动建表/迁移"}
        failures = []
        failures += check_structure(con)
        failures += check_bidirectional(con)
        failures += check_jsonl_mirror(con, log_dir)
        failures += check_references(con)
        failures += check_no_duplicate_buys(con)
    finally:
        con.close()
    return {"db": p.name, "log_dir": str(Path(log_dir).name), "pass": not failures,
            "failures": failures}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="模拟交易触发器日志一致性闸门")
    ap.add_argument("--db", default="data/sim_trade.db")
    ap.add_argument("--log-dir", default="data/logs")
    args = ap.parse_args(argv)
    out = run(args.db, args.log_dir)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())