#!/usr/bin/env python3
"""exec_replay_hist.py —— AUTO_EXEC 历史非空计划日全链回放(2026-12-09,任务 B)。

以 ``exec_dryrun_5d.py`` 为基座参数化:输入「历史每日真实计划」(由
extract_nextday_plans_from_log.py 从 launchd 日志提取,含 etf/prev_close/amount/sell_date),
对每个 buy_date 按时间顺序跑 ``place → confirm → tail → sell → summary`` 完整执行链
(``nextday_exec.py`` 库调用,EXECUTOR=sim + MockBroker),跨日共享 mock 账本(现金/持仓
延续),到期卖出按各日真实 sell_date 处理,产出聚合数据(总下单/成交/成交率/unfillable/
失败原因分布/资金曲线)。

红线(与 exec_dryrun_5d.py 同款):
- 只读 etf_daily(mode=ro);全部计划/步骤/场景/mock 状态/审计/熔断写 ``--workdir``(调用方
  须给 /tmp 下目录);不写生产 data/、不写 static-site/、不接真实券商、零真发通知
  (``_force_notify_off`` + 每阶段 ``--notify-dry-run`` 双保险)。
- 生产链口径不变:只编排调用,不改 nextday_exec / nextday_plan_generator 任何行为。

空计划日补跑(2026-12-09 修复):生产 auto_exec **每个交易日都跑**(空计划日也执行到期
卖出);只回放 38 个非空日会把空日到期卖出推迟到下一个非空日 → 同日多只到期 + 卖价绑错
日 bar(MockBroker 场景单标的)。故回放范围 = 首末计划日之间**全部交易日**:非空日跑完整
链,空计划日跑 sell-only(有到期卖出行才跑;plan/tail 对空计划本就 no-op)。每日最多买 1 只
(max_orders_per_day=1)⇒ 每日最多 1 只到期卖出;同日多只(空日 bar 缺失推迟等兜底)时
逐只循环跑 sell 阶段(每次场景=该 ETF,已终态行 stage_sell 幂等跳过),保证市价成交价
恒为该 ETF 自己的 tail_price。

成交价口径(诚实标注,与 §auto-trade/execution-semantics-contract.md 的 sim_trade_trigger
quote_at_action 链**不同**,本链=生产 nextday_exec sim executor 口径):
- 买入 = 昨收限价单集合竞价撮合(开盘价 ≤ 昨收 → 按**开盘价**;low ≤ 昨收 → 按**昨收**;
  高开不回落 → 14:57 撤单市价兜底按 **tail_price=当日收盘价代理 14:55 价**);
- 卖出 = 到期日市价按 **tail_price(当日收盘价代理)**;
- 一字涨停开盘(check_unfillable_open FAIL)→ 拒单不成交;所有 fill 价恒落当日 [low, high],
  逐笔记录 bar 证据字段(date/open/high/low/close/fill_price/in_range)供核验。

用法(云上,生产只读)::

    python3 /tmp/exec_replay_hist.py --input /tmp/autoexec-replay-input.json \
        --etf-db /home/ubuntu/code/trade-data/data/etf_national_team.db \
        --trade-dates /home/ubuntu/code/trade-data/data/trade_dates.txt \
        --workdir /tmp/autoexec-replay --json-out /tmp/autoexec-replay-20261209.json
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve()
# 部署两种形态: ①仓内 docs/auto-trade/scripts/ 下(推导 parents[3]/scripts);
# ②拷云上 /tmp 跑(依赖 PYTHONPATH=<数据树>/scripts,任务书规定形态)。
try:
    SCRIPTS = HERE.parents[3] / "scripts"
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
except IndexError:
    pass  # /tmp 部署: PYTHONPATH 提供 scripts/ 与数据树

import nextday_exec as nex  # noqa: E402
import nextday_plan_generator as gen  # noqa: E402

# 回放配置=生产 data/auto_exec.json 的 5 键 + 代码默认值;唯一差异: sell_cutoff 用
# "20200101"(全执行,同 exec_dryrun_5d.py 口径)。生产值为 20261217(dry-run 期划断,
# 若沿用则 38 日的卖出行全部 < cutoff 被永不执行,回放拿不到到期卖出数据)——报告中标注。
REPLAY_CONFIG = {
    "enabled": True, "executor": "sim", "daily_amount_cap": 10000,
    "max_orders_per_day": 1, "breaker_days": 3, "fail_threshold": 3,
    "limit_pct": 0.10, "min_balance": 1000, "sell_cutoff": "20200101",
}


def _force_notify_off() -> None:
    """红线:回放零真发通知(不依赖调用环境;见 exec_dryrun_5d.py F3)。"""
    os.environ.pop("EXEC_ALERTS_ENABLED", None)


def _bar(con: sqlite3.Connection, code: str, day: str):
    """etf_daily 当日 bar(缺当日返回 None;不回退他日价,缺=缺,诚实标注)。"""
    row = con.execute(
        "SELECT date, open, high, low, close FROM etf_daily "
        "WHERE etf_code=? AND date=?", (code, day)).fetchone()
    if not row:
        return None
    return {"date": row[0], "open": float(row[1]), "high": float(row[2]),
            "low": float(row[3]), "close": float(row[4])}


def _close_on_or_before(con: sqlite3.Connection, code: str, day: str):
    row = con.execute(
        "SELECT date, close FROM etf_daily WHERE etf_code=? AND date<=? "
        "ORDER BY date DESC LIMIT 1", (code, day)).fetchone()
    return (row[0], float(row[1])) if row else (None, None)


def _close_at(con: sqlite3.Connection, code: str, day: str):
    row = con.execute(
        "SELECT close FROM etf_daily WHERE etf_code=? AND date=?", (code, day)).fetchone()
    return float(row[0]) if row else None


def _kind_of_price(price: float, bar: dict, prev_close: float) -> str:
    if price is None:
        return "none"
    if abs(price - bar["open"]) < 1e-6:
        return "open(集合竞价按开盘价)"
    if prev_close is not None and abs(price - round(prev_close, 4)) < 1e-4:
        return "limit_prev_close(限价昨收)"
    if abs(price - bar["close"]) < 1e-6:
        return "tail_close(尾盘/收盘代理价)"
    return "other"


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _snapshot_equity(rec: dict, ctx: dict, con: sqlite3.Connection, D: str) -> None:
    """记当日资金快照: 现金 + 持仓按 <=D 最近收盘估值(账本延续, data_missing 日也记)。"""
    state = json.loads(ctx["state"].read_text(encoding="utf-8")) if ctx["state"].exists() else {}
    cash = float(state.get("cash", 0))
    pos_val, pos_detail = 0.0, []
    for sec, pos in state.get("positions", {}).items():
        amt = int(pos.get("amount", 0))
        px = _close_on_or_before(con, sec, D)[1]
        pos_val += (px or 0.0) * amt
        pos_detail.append({"etf": sec, "amount": amt, "last_close": px})
    rec["cash_end"] = round(cash, 2)
    rec["positions_value_end"] = round(pos_val, 2)
    rec["equity_end"] = round(cash + pos_val, 2)
    rec["positions_end"] = pos_detail


_KEEP_PREFIXES = ("[decision] skip", "[decision] result", "[decision] risk",
                 "[decision D]", "[summary]", "[decision] breaker")


def _run_stage(ctx: dict, stage: str, date: str, scenario_file: Path, prices_file: Path,
               plan_file: Path | None) -> tuple[int, str]:
    argv = [
        "--stage", stage, "--date", date, "--mock",
        "--scenario", "replay", "--scenario-file", str(scenario_file),
        "--config-path", str(ctx["config"]),
        "--breaker-path", str(ctx["breaker"]),
        "--audit-path", str(ctx["audit"]),
        "--steps-path", str(ctx["steps"]),
        "--plan-path", str(plan_file or ctx["plan_empty"]),
        "--mock-state-path", str(ctx["state"]),
        "--prices-json", str(prices_file),
        "--trade-dates-path", str(ctx["trade_dates"]),
        "--notify-dry-run",
    ]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = nex.main(argv)
    return rc, buf.getvalue().strip()


def _record_stage(rec: dict, day_dir: Path, key: str, rc: int, log_text: str) -> None:
    """落一段 stage 日志: 全文→day_dir/log-<key>.txt;关键行→stage_logs[key];异常入 notes。"""
    rec["stages_rc"][key] = rc
    (day_dir / f"log-{key.replace(':', '-')}.txt").write_text(log_text, encoding="utf-8")
    keep = [ln for ln in log_text.splitlines() if ln.startswith(_KEEP_PREFIXES)]
    rec["stage_logs"][key] = keep
    if rc != 0:
        rec["notes"].append(f"stage {key} rc={rc}")
    for ln in log_text.splitlines():
        if "unfillable_open=FAIL" in ln:
            rec["notes"].append(
                f"unfillable_open FAIL({key}): "
                f"{ln[ln.find('risk:') if 'risk:' in ln else 0:][:140]}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="AUTO_EXEC 历史非空计划日全链回放(零生产写入)")
    ap.add_argument("--input", required=True, help="extract_nextday_plans_from_log.py 输出 JSON")
    ap.add_argument("--etf-db", required=True, help="etf_daily 只读库(etf_national_team.db)")
    ap.add_argument("--trade-dates", required=True, help="交易日历 trade_dates.txt")
    ap.add_argument("--workdir", required=True, help="回放工作目录(必须 /tmp 下;保留供复核)")
    ap.add_argument("--json-out", default=None, help="机器可读汇总 JSON 落盘路径")
    ap.add_argument("--only", default=None,
                    help="只回放这些日期(逗号分隔交易日;含空计划日=补跑 sell-only;试跑/断点续跑用)")
    args = ap.parse_args(argv)

    _force_notify_off()
    input_doc = json.loads(Path(args.input).read_text(encoding="utf-8"))
    plans = input_doc["plans"]
    only = None
    if args.only:
        only = {d.strip() for d in args.only.split(",") if d.strip()}
        plans = [p for p in plans if p["buy_date"] in only]
        # 只剩空计划日(断点续跑/试跑传纯空计划日)不在此处报错:
        # 回放范围改由 only ∩ 交易日历 推导(见下方 exec_days,DEF-1 修复)
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "days").mkdir(parents=True, exist_ok=True)
    etf_db = Path(args.etf_db)
    trade_dates_path = Path(args.trade_dates)
    if not etf_db.exists() or not trade_dates_path.exists():
        raise SystemExit(f"FAIL: 缺 etf_daily 库或交易日历: {etf_db} / {trade_dates_path}")
    if "/tmp" not in str(workdir):
        raise SystemExit(f"FAIL: --workdir 必须在 /tmp 下(零生产写入红线): {workdir}")

    trade_dates = [d.strip() for d in trade_dates_path.read_text(encoding="utf-8").splitlines() if d.strip()]
    td_index = {d: i for i, d in enumerate(trade_dates)}

    # 跨日共享件(全部 /tmp)
    ctx = {
        "config": workdir / "auto_exec.json",
        "breaker": workdir / "exec_breaker.json",
        "audit": workdir / "auto_exec_audit.jsonl",
        "steps": workdir / "auto_trade_steps.json",
        "state": workdir / "mock_broker_state.json",
        "plan_empty": workdir / "plan_empty.json",
        "trade_dates": trade_dates_path,
    }
    _write_json(ctx["config"], REPLAY_CONFIG)
    _write_json(ctx["plan_empty"], {"date": "19700101", "empty": True})
    _write_json(ctx["steps"], {"schema_version": "v1", "steps": []})

    con = sqlite3.connect(f"file:{etf_db}?mode=ro", uri=True)

    plan_by_day = {p["buy_date"]: p for p in plans}
    if only:
        # DEF-1 修复(2026-12-11): --only 给定时回放范围 = only ∩ 交易日历——
        # 纯空计划日(plans 过滤后为空)不再依赖 min(plan_by_day) 崩溃,首末日由日历推导;
        # 混合情形(计划日+空日)也不再被首末计划日窗口截掉 only 中的空计划日。
        exec_days = [d for d in trade_dates if d in only]
        ignored = sorted(d for d in only if d not in td_index)
        if ignored:
            print(f"[warn] --only 以下日期不在交易日历,已忽略: {ignored}")
        if not exec_days:
            raise SystemExit(f"FAIL: --only 中无交易日历内日期: {sorted(only)}")
    elif plan_by_day:
        # 回放范围 = 首末计划日之间全部交易日(空计划日补跑 sell-only,见 docstring 修复说明)
        first_d, last_d = min(plan_by_day), max(plan_by_day)
        exec_days = [d for d in trade_dates if first_d <= d <= last_d]
    else:
        raise SystemExit("FAIL: 输入 plans 为空(无可回放计划日,也未指定 --only)")

    results = []
    for D in exec_days:
        p = plan_by_day.get(D)
        is_plan_day = p is not None
        day_dir = workdir / "days" / D
        day_dir.mkdir(parents=True, exist_ok=True)
        steps_doc = json.loads(ctx["steps"].read_text(encoding="utf-8"))
        rec = {
            "buy_date": D, "kind": "plan_day" if is_plan_day else "sell_only_day",
            "notes": [], "fills": [], "orders": [], "sell_fills": [], "stages_rc": {},
        }

        # ---- 当日到期卖出行(与 stage_sell 同口径: sell_date<=D 且非终态,含漏跑到期补执行)----
        pending_sells = [s for s in steps_doc["steps"]
                         if str(s.get("action")) == "sell"
                         and str(s.get("sell_date") or "") <= D
                         and str(s.get("status")) in ("pending", "submitted", "partial", "partial_filled")]
        sell_codes = []
        for sc in sorted({str(s.get("etf_code")) for s in pending_sells}):
            if _bar(con, sc, D) is None:
                rec["notes"].append(
                    f"data_missing: 卖出标的 {sc} 当日无 bar,卖出未跑(真实链次日继续等)")
            else:
                sell_codes.append(sc)
        prev_day = trade_dates[td_index[D] - 1] if td_index.get(D, 0) > 0 else D
        prices_payload = {"prices": {}}
        sell_scenario_files = []  # [(code, scenario_file)]
        for sc in sell_codes:
            sbar = _bar(con, sc, D)
            sprev = _close_on_or_before(con, sc, prev_day)
            if sprev[1] is None:
                rec["notes"].append(f"data_missing: 卖出标的 {sc} 缺前收盘,卖出未跑")
                continue
            # 必须带 prev_close/tail_price(MockBroker load_scenario 硬检查这 5 字段)
            prices_payload["prices"][sc] = dict(sbar, prev_close=sprev[1], tail_price=sbar["close"])
            sfull = prices_payload["prices"][sc]
            sf = day_dir / f"scenario_sell_{sc}.json"
            _write_json(sf, {"schema_version": "v1", "scenarios": {"replay": dict(
                sfull, date=D,
                note=f"卖出场景回放: {sc} {D} OHLC; tail_price=收盘价代理 14:55 价")}})
            sell_scenario_files.append((sc, sf))

        if is_plan_day:
            # ---- 非空计划日: 对账 + 计划文件 + 行为链 + 买入场景,跑 place/confirm/tail ----
            code = p["etf_code"]
            eff_sell_date = p["sell_date"]
            if not eff_sell_date:
                # D3-1 兜底(2026-12-11): 提取器日志无 sell_date 行时按交易日历补算
                # (生产生成器同函数同口径: 信号日后第 10 个交易日),防止空串 sell_date
                # 在 `str(s.get("sell_date") or "") <= D` 判定恒真致次日立即卖出。
                T_prev = trade_dates[td_index[D] - 1] if td_index.get(D, 0) > 0 else None
                eff_sell_date = gen._nth_trading_day_after(trade_dates, T_prev, 10) if T_prev else ""
                rec["notes"].append(
                    "sell_date 兜底: 日志无 sell_date 行,按交易日历 T+10 补算="
                    + (eff_sell_date or "失败(D 不在交易日历/无前一交易日)"))
            rec.update({
                "etf_code": code, "etf_name": p["etf_name"],
                "signal": p["signal"], "track_score": p["track_score"],
                "plan_prev_close": p["prev_close"], "amount": p["amount"],
                "sell_date": eff_sell_date,
                "planned_shares": gen._shares_planned(p["amount"], p["prev_close"]),
            })
            if td_index.get(D, 0) > 0:
                T = trade_dates[td_index[D] - 1]
                rec["signal_date"] = T
                db_prev = _close_at(con, code, T)
                rec["db_prev_close"] = db_prev
                rec["prev_close_match"] = (db_prev is not None and abs(db_prev - p["prev_close"]) < 1e-4)
                gen_sell = gen._nth_trading_day_after(trade_dates, T, 10)
                rec["sell_date_from_calendar"] = gen_sell
                rec["sell_date_match"] = (gen_sell == p["sell_date"]) if (gen_sell and p["sell_date"]) else None
            bar = _bar(con, code, D)
            rec["bar"] = bar
            if bar is None:
                rec["notes"].append(
                    "data_missing: etf_daily 缺当日 bar,执行链未跑(真实链同样无行情可成交)")
                rec["seq1_final_status"] = "data_missing"
                _snapshot_equity(rec, ctx, con, D)
                results.append(rec)
                print(f"[day] {D} {code} data_missing equity={rec['equity_end']}")
                continue
            if not rec.get("prev_close_match", False) and rec.get("db_prev_close") is not None:
                rec["notes"].append(
                    f"prev_close 漂移: 计划={p['prev_close']} vs etf_daily 信号日收盘={rec['db_prev_close']}"
                    "(以计划值为准=当日真实挂单价)")
            plan_item = {
                "etf_code": code, "etf_name": p["etf_name"],
                "prev_close": p["prev_close"], "amount": p["amount"],
                "signal": p["signal"], "track_score": p["track_score"],
                "signal_date": rec.get("signal_date", D), "buy_date": D,
            }
            plan_file = day_dir / "nextday_plan.json"
            _write_json(plan_file, {"date": D, "plan": [plan_item]})
            if not any(str(s.get("date")) == D and str(s.get("seq")) == "1" for s in steps_doc["steps"]):
                new_steps = gen._build_steps_for_plan(plan_item, f"{D} 00:00:00", sell_date=eff_sell_date)
                steps_doc["steps"].extend(new_steps)
                _write_json(ctx["steps"], steps_doc)
            scen = dict(bar, prev_close=p["prev_close"], tail_price=bar["close"],
                        note=f"真实历史日回放: etf_daily {code} {D} OHLC; tail_price=收盘价代理 14:55 价")
            scenario_file = day_dir / "scenario.json"
            _write_json(scenario_file, {"schema_version": "v1", "scenarios": {"replay": scen}})
            prices_payload["prices"].setdefault(code, dict(
                bar, prev_close=p["prev_close"], tail_price=bar["close"]))
            prices_file = day_dir / "prices.json"
            _write_json(prices_file, prices_payload)
            rec["stage_logs"] = {}
            for stage in ("place", "confirm", "tail"):
                rc, log_text = _run_stage(ctx, stage, D, scenario_file, prices_file, plan_file)
                _record_stage(rec, day_dir, stage, rc, log_text)
        else:
            # ---- 空计划日: 生产链全阶段对空计划 no-op,回放只跑实际有事的 sell ----
            rec["seq1_final_status"] = "no_plan(空计划日)"
            rec["stage_logs"] = {}
            _write_json(ctx["plan_empty"], {"date": D, "empty": True})
            prices_file = day_dir / "prices.json"
            if prices_payload["prices"]:
                _write_json(prices_file, prices_payload)
            else:
                _write_json(prices_file, prices_payload)  # 空 prices: sell 阶段无到期行时不会读

        # ---- sell 阶段: 逐只循环(每只用自己的场景;已终态行 stage_sell 幂等跳过)----
        if is_plan_day and not sell_scenario_files:
            # 无到期卖出: 仍跑一次 sell(买入标的场景占位,已终态行无事),保持生产链阶段完整
            rc, log_text = _run_stage(ctx, "sell", D, scenario_file, prices_file, plan_file)
            _record_stage(rec, day_dir, "sell", rc, log_text)
        for sc, sf in sell_scenario_files:
            rc, log_text = _run_stage(ctx, "sell", D, sf, prices_file,
                                      plan_file if is_plan_day else ctx["plan_empty"])
            _record_stage(rec, day_dir, f"sell:{sc}", rc, log_text)
        if is_plan_day:
            rc, log_text = _run_stage(ctx, "summary", D, scenario_file, prices_file, plan_file)
            _record_stage(rec, day_dir, "summary", rc, log_text)

        # ---- 账本快照 + 成交价 bar 区间核验(公共)----
        state = json.loads(ctx["state"].read_text(encoding="utf-8")) if ctx["state"].exists() else {}
        rec["orders"] = [o for o in state.get("orders", []) if o.get("date") == D]
        rec["fills"] = [f for f in state.get("fills", []) if f.get("date") == D and f.get("side") == "buy"]
        rec["sell_fills"] = [f for f in state.get("fills", []) if f.get("date") == D and f.get("side") == "sell"]
        for f in rec["fills"] + rec["sell_fills"]:
            fbar = _bar(con, f["security"], D)
            if fbar is None:
                f["bar_evidence"] = None
                f["in_range"] = None  # 不回退他日 bar,缺=缺
                f["price_kind"] = "no_bar"
                continue
            f["bar_evidence"] = {"date": fbar["date"], "open": fbar["open"], "high": fbar["high"],
                                 "low": fbar["low"], "close": fbar["close"]}
            f["in_range"] = (fbar["low"] - 1e-9) <= f["price"] <= (fbar["high"] + 1e-9)
            f["price_kind"] = _kind_of_price(
                float(f["price"]), fbar,
                prices_payload["prices"].get(f["security"], {}).get("prev_close"))
        steps_doc = json.loads(ctx["steps"].read_text(encoding="utf-8"))
        seq1 = next((s for s in steps_doc["steps"]
                     if str(s.get("date")) == D and str(s.get("seq")) == "1"), None)
        if is_plan_day:
            rec["seq1_final_status"] = seq1.get("status") if seq1 else "missing"
        _snapshot_equity(rec, ctx, con, D)
        results.append(rec)
        print(f"[day] {D} kind={rec['kind']} "
              + (f"{rec.get('etf_code')} seq1={rec['seq1_final_status']} " if is_plan_day else "")
              + f"buy_fills={len(rec['fills'])} sell_fills={len(rec['sell_fills'])} "
                f"equity={rec['equity_end']} notes={rec['notes'] or '-'}")

    # ---------------- 聚合 ----------------
    plan_days = [r for r in results if r["kind"] == "plan_day"]
    sell_only = [r for r in results if r["kind"] == "sell_only_day"]
    total_days = len(plan_days)
    order_days = [r for r in plan_days if r.get("orders")]
    buy_fill_days = [r for r in plan_days if r.get("fills")]
    all_buy_fills = [f for r in results for f in r["fills"]]
    all_sell_fills = [f for r in results for f in r["sell_fills"]]
    all_fills = all_buy_fills + all_sell_fills
    fail_reasons = Counter()
    for r in plan_days:
        st = r.get("seq1_final_status")
        if st in ("skipped", "failed", "cancel_failed", "data_missing", "missing"):
            detail = ""
            for ln in r.get("stage_logs", {}).get("place", []):
                if "skip: 风控拒单" in ln or "拒单" in ln or "FAIL" in ln:
                    detail = ln[:120]
                    break
            if not detail:
                detail = next((n[:120] for n in r.get("notes", []) if n), "")
            fail_reasons[f"seq1={st}" + (f" | {detail}" if detail else "")] += 1
    unfillable_events = sum(1 for r in results for n in r.get("notes", []) if "unfillable_open FAIL" in n)
    sell_rows_final = Counter(
        str(s.get("status")) for s in
        json.loads(ctx["steps"].read_text(encoding="utf-8"))["steps"]
        if str(s.get("action")) == "sell")
    summary = {
        "workdir": str(workdir),
        "input": str(Path(args.input)),
        "config": REPLAY_CONFIG,
        "caliber_notes": {
            "fill_price": "生产 nextday_exec sim 口径: 昨收限价单集合竞价撮合(开盘/昨收)/尾盘兜底与到期卖出按 close 代理 14:55 价;非 sim_trade_trigger 链的 quote_at_action(09:50 bar close)口径",
            "tail_price": "etf_daily 无分时价,14:55 尾盘价用当日收盘价代理(同 exec_dryrun_5d.py)",
            "sell_cutoff": "回放=20200101(全执行);生产=20261217(dry-run 期划断,沿用则历史卖出全部跳过)",
            "sell_only_days": "生产 auto_exec 每交易日都跑;回放对首末计划日之间空计划日补跑 sell-only(否则空日到期卖出推迟致卖价绑错日 bar)",
        },
        "total_plan_days": total_days,
        "sell_only_days_total": len(sell_only),
        "sell_only_days_with_sell": sum(1 for r in sell_only if r.get("sell_fills")),
        "order_days": len(order_days),
        "buy_fill_days": len(buy_fill_days),
        "day_fill_rate": round(len(buy_fill_days) / total_days, 4) if total_days else None,
        "total_orders": sum(len(r.get("orders", [])) for r in results),
        "total_buy_fills": len(all_buy_fills),
        "total_buy_shares": sum(int(f.get("amount", 0)) for f in all_buy_fills),
        "total_sell_fills": len(all_sell_fills),
        "total_sell_shares": sum(int(f.get("amount", 0)) for f in all_sell_fills),
        "fill_in_range_all": all(f.get("in_range") for f in all_fills) if all_fills else None,
        "out_of_range_fills": [
            {"day": f.get("date"), "etf": f.get("security"), "side": f.get("side"),
             "price": f.get("price"), "bar": f.get("bar_evidence")}
            for f in all_fills if f.get("in_range") is False],
        "fill_price_kinds": dict(Counter(f.get("price_kind") for f in all_buy_fills)),
        "sell_price_kinds": dict(Counter(f.get("price_kind") for f in all_sell_fills)),
        "unfillable_events": unfillable_events,
        "seq1_status_dist": dict(Counter(r.get("seq1_final_status") for r in plan_days)),
        "sell_rows_status_dist": dict(sell_rows_final),
        "failure_reasons": dict(fail_reasons),
        "equity_curve": [{"day": r["buy_date"], "kind": r["kind"], "equity": r.get("equity_end")}
                         for r in results],
        "final_positions": next((r.get("positions_end") for r in reversed(results)
                                 if r.get("positions_end") is not None), []),
        "initial_cash": 100000,
    }
    payload = {"summary": summary, "days": results}
    if args.json_out:
        _write_json(Path(args.json_out), payload)
    print(f"[done] plan_days={total_days} sell_only_days={len(sell_only)} "
          f"orders={summary['total_orders']} buy_fills={summary['total_buy_fills']} "
          f"sell_fills={summary['total_sell_fills']} day_fill_rate={summary['day_fill_rate']} "
          f"in_range_all={summary['fill_in_range_all']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
