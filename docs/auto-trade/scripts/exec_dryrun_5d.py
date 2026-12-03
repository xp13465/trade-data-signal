#!/usr/bin/env python3
"""exec_dryrun_5d.py —— 自动执行器 mock 5 日全链演练(批 6 G19)。

用 ``EXECUTOR=sim`` + MockBroker,回放 5 个**真实历史交易日**的行情,逐日跑
``place → confirm → tail → sell → summary`` 五个阶段,产出可复现的决策链/成交价/
与 etf_daily 复核差异/步骤表一致性/对账结果。

红线(本脚本保证):
- 只读 etf_daily,所有计划/步骤/配置/mock 状态/审计/熔断写**临时目录**;
- 不写 static-site/、不写生产 data/、不接真实券商、不发通知、不装 timer、不启生产 AUTO_EXEC;
- 内存/磁盘均在 ``--workdir`` 指定目录下(默认自动建临时目录,结束时保留供复核)。

场景与真实历史日(行情取自 ``etf_daily``,OHLC 原样回放;``tail_price`` 用当日收盘价代理
14:55 价,因历史库无分时价——报告会显式标注):
  1. 20261008 159100 巴西ETF华夏  —— 全天一字涨停(开=高=低=收 1.247),limit_up_reject
  2. 20261027 510300 沪深300ETF华泰 —— 高开回落(开 4.186 > 昨收 4.179,低 4.123),按昨收成交
  3. 20261028 510300 沪深300ETF华泰 —— 高开不回落(开 4.155,低 4.132 > 昨收 4.123),尾盘兜底
  4. 20261029 510300 沪深300ETF华泰 —— 低开(开 4.145 ≤ 昨收 4.152),按开盘价成交
  5. 20261104 510500 中证500ETF南方 —— 部分成交(开 6.374 ≤ 昨收 6.380),首笔封顶 700 份
     (计划 1500 份的一半向下取整到 100),尾盘补齐剩余 800 份(拆 700+100)

用法::

    python3 docs/auto-trade/scripts/exec_dryrun_5d.py
    python3 docs/auto-trade/scripts/exec_dryrun_5d.py --workdir /tmp/sim-dryrun-5d --json-out /tmp/sim-dryrun-5d/result.json
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]                    # repo 根(代码仓)
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import nextday_exec as nex  # noqa: E402
import nextday_plan_generator as gen  # noqa: E402
from pick_repo import data_root  # noqa: E402

# (执行日, ETF 代码, MockBroker 场景, 说明, 部分成交封顶份额 or None)
CASES = [
    ("20261008", "159100", "limit_up_reject", "全天一字涨停,券商拒买", None),
    ("20261027", "510300", "high_open_pullback", "高开回落,限价单按昨收成交", None),
    ("20261028", "510300", "high_open_no_pullback", "高开不回落,14:55 撤单市价兜底", None),
    ("20261029", "510300", "low_open", "低开,按开盘价成交", None),
    ("20261104", "510500", "partial_fill", "首笔部分成交 700 份,尾盘补齐", "half"),
]


def _q(con: sqlite3.Connection, sql: str, params=()):
    return con.execute(sql, params).fetchall()


def _load_bar(db_path: Path, code: str, day: str, accumulate: bool = False):
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = _q(con, "SELECT date, open, high, low, close, accum_nav, etf_name FROM etf_daily "
                       "WHERE etf_code=? AND date<=? ORDER BY date DESC LIMIT 2", (code, day))
    finally:
        con.close()
    if not rows or rows[0][0] != day:
        raise SystemExit(f"FAIL: etf_daily 缺 {code} {day} 当日行情")
    today = rows[0]
    if len(rows) < 2:
        raise SystemExit(f"FAIL: etf_daily 缺 {code} {day} 的前一交易日收盘")
    prev_close = float(rows[1][4])
    bar = {"date": today[0], "open": float(today[1]), "high": float(today[2]),
           "low": float(today[3]), "close": float(today[4]), "accum_nav": today[5],
           "etf_name": today[6] or code}
    if accumulate:
        bar["prev_close"] = prev_close
    return bar


def _build_case_files(case, workdir: Path, etf_db: Path) -> dict:
    day, code, scenario, note, cap_kind = case
    bar = _load_bar(etf_db, code, day, accumulate=True)
    prev_close = bar["prev_close"]
    scenario_doc = {
        "date": day, "prev_close": prev_close, "open": bar["open"], "high": bar["high"],
        "low": bar["low"], "close": bar["close"], "tail_price": bar["close"],
        "note": f"真实历史日 {day} {code} OHLC 回放;tail_price 用收盘价代理 14:55 价。",
    }
    planned = gen._shares_planned(10000, prev_close)
    if scenario == "limit_up_reject":
        scenario_doc["buy_rejected"] = "limit_up"
    if scenario == "partial_fill":
        cap = max(100, (planned // 2 // 100) * 100)
        scenario_doc["fill_cap_shares"] = cap
    else:
        cap = None

    case_dir = workdir / day
    case_dir.mkdir(parents=True, exist_ok=True)
    scenario_file = case_dir / "scenarios.json"
    scenario_file.write_text(json.dumps(
        {"schema_version": "v1", "scenarios": {scenario: scenario_doc}},
        ensure_ascii=False, indent=2), encoding="utf-8")

    plan_item = {
        "etf_code": code, "etf_name": bar["etf_name"], "prev_close": round(prev_close, 4),
        "amount": 10000, "signal": "buy", "track_score": None,
        # 演练日为同一日买入+卖出,故 signal_date/buy_date 都写本日(真实生产是 T → T+1)。
        "signal_date": day, "buy_date": day,
    }
    plan_file = case_dir / "nextday_plan.json"
    plan_file.write_text(json.dumps({"date": day, "plan": [plan_item]},
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    steps_file = case_dir / "auto_trade_steps.json"
    steps = gen._build_steps_for_plan(plan_item, f"{day} 00:00:00", sell_date=day)
    steps_file.write_text(json.dumps({"schema_version": "v1", "steps": steps},
                                     ensure_ascii=False, indent=2), encoding="utf-8")

    prices_file = case_dir / "prices.json"
    prices_file.write_text(json.dumps({"prices": {code: {
        "prev_close": prev_close, "open": bar["open"], "high": bar["high"],
        "low": bar["low"], "close": bar["close"], "tail_price": bar["close"]}}},
        ensure_ascii=False, indent=2), encoding="utf-8")

    config_file = case_dir / "auto_exec.json"
    config_file.write_text(json.dumps({
        "enabled": True, "executor": "sim", "daily_amount_cap": 10000,
        "max_orders_per_day": 1, "breaker_days": 3, "fail_threshold": 3,
        "limit_pct": 0.10, "min_balance": 1000, "sell_cutoff": "20200101",
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "case": case, "day": day, "code": code, "scenario": scenario, "note": note,
        "bar": bar, "planned_shares": planned, "partial_cap": cap,
        "files": {
            "plan": plan_file, "steps": steps_file, "scenario": scenario_file,
            "prices": prices_file, "config": config_file,
            "mock_state": case_dir / "mock_broker_state.json",
            "breaker": case_dir / "exec_breaker.json",
            "audit": case_dir / "auto_exec_audit.jsonl",
        },
    }


def _force_notify_off() -> None:
    """F3(批 6 审查): 演练强制关闭真实告警, 不依赖调用环境。

    演练若在 EXEC_ALERTS_ENABLED=1 的外壳/环境里跑, exec_alerts 会走 notify.py 真发。
    双保险: ①清掉环境变量 ②每阶段固定传 --notify-dry-run(见 _run_stages)。
    """
    os.environ.pop("EXEC_ALERTS_ENABLED", None)


def _run_stages(ctx: dict, trade_dates: Path) -> dict:
    files = ctx["files"]
    day, code, scenario = ctx["day"], ctx["code"], ctx["scenario"]
    outputs: dict[str, str] = {}
    rc: dict[str, int] = {}
    for stage in ("place", "confirm", "tail", "sell", "summary"):
        argv = [
            "--stage", stage, "--date", day, "--mock",
            "--scenario", scenario, "--scenario-file", str(files["scenario"]),
            "--config-path", str(files["config"]),
            "--breaker-path", str(files["breaker"]),
            "--audit-path", str(files["audit"]),
            "--steps-path", str(files["steps"]),
            "--plan-path", str(files["plan"]),
            "--mock-state-path", str(files["mock_state"]),
            "--prices-json", str(files["prices"]),
            "--trade-dates-path", str(trade_dates),
            # 演练强制打桩告警: 不依赖外部环境变量, 任何阶段都不会触达 notify 子进程。
            "--notify-dry-run",
        ]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc[stage] = nex.main(argv)
        outputs[stage] = buf.getvalue().strip()
    return {"rc": rc, "logs": outputs}


def _broker_fills(ctx: dict) -> list[dict]:
    path = ctx["files"]["mock_state"]
    if not path.exists():
        return []
    state = json.loads(path.read_text(encoding="utf-8"))
    return [f for f in state.get("fills", []) if str(f.get("date")) == ctx["day"]]


def _steps_snapshot(ctx: dict) -> list[dict]:
    doc = json.loads(ctx["files"]["steps"].read_text(encoding="utf-8"))
    return [{"seq": s.get("seq"), "action": s.get("action"), "status": s.get("status"),
             "price": s.get("actual_price"), "shares": s.get("actual_shares")}
            for s in doc.get("steps", []) if str(s.get("date")) == ctx["day"]]


def _expected(ctx: dict) -> dict:
    bar, code, scenario = ctx["bar"], ctx["code"], ctx["scenario"]
    if scenario == "limit_up_reject":
        return {"kind": "reject", "price": None, "shares": 0,
                "rule": "涨停开盘券商拒买,无成交"}
    if scenario == "low_open":
        return {"kind": "fill", "price": bar["open"], "shares": ctx["planned_shares"],
                "rule": "O ≤ 昨收 → 按开盘价 O 成交"}
    if scenario == "high_open_pullback":
        return {"kind": "fill", "price": bar["prev_close"], "shares": ctx["planned_shares"],
                "rule": "O > 昨收且 L ≤ 昨收 → 限价昨收成交"}
    if scenario == "high_open_no_pullback":
        return {"kind": "tail", "price": bar["close"], "shares": ctx["planned_shares"],
                "rule": "O/L 均 > 昨收 → 14:55 撤单市价兜底(尾盘价=收盘代理)"}
    if scenario == "partial_fill":
        cap = ctx["partial_cap"]
        return {"kind": "partial+tail", "price": None, "shares": ctx["planned_shares"],
                "cap": cap, "rule": f"首笔封顶 {cap} 份,尾盘补齐剩余"}
    raise SystemExit(f"FAIL: 未知场景 {scenario}")


def _analyze(ctx: dict, run: dict) -> dict:
    fills = _broker_fills(ctx)
    buys = [f for f in fills if f.get("side") == "buy"]
    sells = [f for f in fills if f.get("side") == "sell"]
    buy_shares = sum(int(f.get("amount", 0)) for f in buys)
    buy_value = sum(float(f.get("price", 0)) * int(f.get("amount", 0)) for f in buys)
    avg_price = round(buy_value / buy_shares, 4) if buy_shares else None
    summary_log = run["logs"].get("summary", "")
    reconcile_line = "; ".join(line for line in summary_log.splitlines()
                               if "reconcile" in line) or "no mismatch"
    steps = _steps_snapshot(ctx)
    expected = _expected(ctx)
    ok = True
    notes = []
    if expected["kind"] == "reject":
        if buys:
            ok = False
            notes.append("预期拒买但出现成交")
        if not any(s["status"] in ("failed", "skipped") for s in steps):
            ok = False
            notes.append("步骤表未落失败/跳过")
    else:
        if buy_shares != ctx["planned_shares"]:
            ok = False
            notes.append(f"买入份额 {buy_shares} != 计划 {ctx['planned_shares']}")
        if expected.get("cap") and not any(int(f.get("amount", 0)) <= expected["cap"] for f in buys):
            ok = False
            notes.append("未出现部分成交封顶")
    if "mismatch" in summary_log:
        ok = False
        notes.append("summary 对账报 mismatch")
    decision_lines = {}
    for stage, text in run["logs"].items():
        keep = [line for line in text.splitlines()
                if line.startswith(("[decision", "[summary]", "[alert]"))]
        if keep:
            decision_lines[stage] = keep
    return {
        "decisions": decision_lines,
        "buys": [{"price": f.get("price"), "amount": f.get("amount"),
                  "status": f.get("status")} for f in buys],
        "sells": [{"price": f.get("price"), "amount": f.get("amount"),
                   "status": f.get("status")} for f in sells],
        "buy_shares": buy_shares, "avg_buy_price": avg_price,
        "steps": steps, "expected": expected, "reconcile": reconcile_line,
        "summary_done_failed": [line for line in summary_log.splitlines()
                                if line.startswith("[summary]")],
        "ok": ok, "notes": notes,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="自动执行器 mock 5 日全链演练(零生产写入)")
    ap.add_argument("--workdir", default=None, help="临时工作目录(默认新建;保留供复核)")
    ap.add_argument("--etf-db", default=None, help="etf_daily 只读库(默认 data_root()/data/etf_national_team.db)")
    ap.add_argument("--trade-dates", default=None, help="交易日历(默认 data_root()/data/trade_dates.txt)")
    ap.add_argument("--json-out", default=None, help="演练结果 JSON 落盘路径(可选)")
    args = ap.parse_args(argv)

    _force_notify_off()  # 红线: 演练零真发通知(不依赖外部环境变量)
    workdir = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix="sim-dryrun-5d-"))
    workdir.mkdir(parents=True, exist_ok=True)
    dr = data_root()
    etf_db = Path(args.etf_db) if args.etf_db else dr / "data" / "etf_national_team.db"
    trade_dates = Path(args.trade_dates) if args.trade_dates else dr / "data" / "trade_dates.txt"
    if not etf_db.exists() or not trade_dates.exists():
        raise SystemExit(f"FAIL: 缺 etf_daily 库或交易日历: {etf_db} / {trade_dates}")

    results = []
    for case in CASES:
        ctx = _build_case_files(case, workdir, etf_db)
        run = _run_stages(ctx, trade_dates)
        analysis = _analyze(ctx, run)
        analysis.update({"day": ctx["day"], "code": ctx["code"], "scenario": ctx["scenario"],
                         "note": ctx["note"], "bar": ctx["bar"], "rc": run["rc"]})
        results.append(analysis)
        status = "PASS" if analysis["ok"] and all(v == 0 for v in run["rc"].values()) else "CHECK"
        print(f"[{status}] {ctx['day']} {ctx['code']} {ctx['scenario']}: "
              f"buy_shares={analysis['buy_shares']}/{ctx['planned_shares']} "
              f"avg={analysis['avg_buy_price']} reconcile={analysis['reconcile']}")
        if analysis["notes"]:
            for n in analysis["notes"]:
                print(f"         - {n}")

    all_ok = all(r["ok"] and all(v == 0 for v in r["rc"].values()) for r in results)
    payload = {"workdir": str(workdir), "all_ok": all_ok, "results": results}
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    print(f"[done] all_ok={all_ok} workdir={workdir}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())