#!/usr/bin/env python3
"""nextday_reconcile.py — 模拟交易「账本 vs 券商回报」次日对账(G13, 批 4a)。

目的
----
执行器把「客户端回报」写进账本(sim_trade_fill.source='realtime'),但账本和券商侧
可能漂移(部分成交、乱序回报、缺回报、多报、价格差)。本脚本每日把两边按确定性键配对,
一致 → 写一条 ``stage=reconcile`` 的触发器行(status=filled, reconcile_status=matched),
不一致 → 写 error/mismatch + 差异原文(只落 DB/私有 JSONL, **不进公开导出**)。

设计要点(2026-12-03 批 4a;设计说明书缺失,本实现按任务书 + gap §3 D + 代码实态收敛)
-----------------------------------------------------------------------------
- **对账范围**:只对 ``sim_trade_fill.source='realtime'`` 的基础行;executor 维度
  ``--executor mock`` → 账本 executor='sim'(历史 NULL 视为 sim), ``--executor real`` → 'real'。
  ``second_source``(source=etf_daily 等非 realtime)、``legacy``(无 trigger 行)、
  ``no_broker_call``(order/trigger 都没有客户端单号)只计 **skipped**, 不判 mismatch。
- **配对键**:账本按 ``(signal_id, side)`` 聚合(业务日固定),券商按 ``entrust_no`` 聚合;
  先用账本记录到的客户端单号(order.broker_order_id / trigger.executor_order_id)直接配对,
  无单号时回退 ``(etf_code, side)`` 唯一匹配。**任一组出现多行/多候选 = K>1 歧义 → exit 2**,
  不猜。
- **写库铁律**:reconcile 触发器行 ``fill_id 必须为 NULL`` —— 否则会撞
  ``check_sim_trade_trigger_consistency`` 的双向闸门(fill.trigger_id 指向的是原 buy/sell 行)。
- **幂等**:trigger_id 由确定性业务键生成(INSERT OR IGNORE),同数据重跑不重复;
  日报 ``record_event('reconcile_report')`` 用确定性 event_at + 纯数据 payload, 同样幂等。
- **公开导出过滤**:``export_sim_trade.py`` 4 处(trigger_count / 列表 / total / stats)
  都加 ``stage != 'reconcile'``, 对账差异只留私有面。

判定分类(9 类 block=mismatch + info/warn 不阻断)
------------------------------------------------
block(mismatch, status=error):
  1. ledger_overfill          账本成交份额 > 券商回报份额(账本高估)
  2. broker_overfill          券商回报份额 > 账本(账本漏记)
  3. price_mismatch           份额一致但成交价偏离 > 0.5%
  4. side_mismatch            配对到同单号但方向不同
  5. security_mismatch        配对到同单号但标的代码不同
  6. broker_rejected_ledger_filled  券商拒单但账本有成交
  7. broker_unfilled_ledger_filled  券商委托零成交但账本有成交
  8. ledger_fill_broker_missing     账本 realtime 成交找不到券商委托/成交
  9. broker_trade_ledger_missing    券商有成交但账本无对应成交
info/warn(不 mismatch):
  - matched                  份额一致且价格偏离 ≤ 0.1%
  - price_drift_warn         份额一致, 价格偏离 0.1%~0.5%(matched + note)
  - broker_pending          券商委托 submitted 无成交、账本也无成交(正常待成交)
  - skipped: second_source / legacy / no_broker_call(只计数)
歧义(exit 2, 不写):
  - 同一 (signal_id, side) 多条有效 realtime 成交
  - 券商委托无法唯一回退配对到账本组

安全/红线
---------
- 默认 mock 读 ``<db>.mock_broker.json``(与执行器同一账户), 不触网。
- real:只对 **当日**(Asia/Shanghai)对账(券商 today_* 只给当日);构造后先 ``prepare()``,
  配置了账户必须读回核验, 否则 exit 2(fail-closed)。本批不实际接真券商。
- ``--dry-run`` 零写(不加锁、不写 trigger/event/JSONL)。
- 写模式抢不到账本锁 → exit 3(与四阶段同一把 ``<db>.lock``)。

用法::

    python3 scripts/nextday_reconcile.py --date 20260106 --db data/sim_trade.db --force
    python3 scripts/nextday_reconcile.py --date 20260106 --dry-run
    python3 scripts/nextday_reconcile.py --date <今天> --executor real --force

退出码: 0=已完成(可能含 mismatch, 已落库+告警);2=配置/日期/券商不可用(fail-closed);
        3=账本被另一进程占用。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sim_trade_db as db  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402
import sim_file_lock  # noqa: E402
import exec_alerts  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
STAGE = "reconcile"
ACTION = "reconcile"
MAX_DETAIL = 1000               # error_detail 截断长度(差异原文可能很长)
INFO_PRICE_TOL = 0.001          # ≤0.1% 视为 matched(info)
WARN_PRICE_TOL = 0.005          # 0.1%~0.5% matched + warn;>0.5% block
SHARE_EPS = 1e-6

# 9 类 block(与文档一一对应;顺序即优先级参考,实际判定见 compare_pair)
BLOCK_CLASSES = (
    "ledger_overfill", "broker_overfill", "price_mismatch", "side_mismatch",
    "security_mismatch", "broker_rejected_ledger_filled",
    "broker_unfilled_ledger_filled", "ledger_fill_broker_missing",
    "broker_trade_ledger_missing",
)


# ---------------------------------------------------------------------------
# 券商构建
# ---------------------------------------------------------------------------
def _today_str() -> str:
    return datetime.now(TZ).strftime("%Y%m%d")


def build_broker(args):
    """按 --executor 构建对账用的券商客户端。real 未配置/非当日/未核验 → SystemExit(2)。"""
    name = str(getattr(args, "executor", "mock") or "mock").strip().lower()
    if name != "real":
        from broker.mock_client import MockBroker  # noqa: PLC0415
        state_path = getattr(args, "mock_state", None) or str(Path(str(args.db) + ".mock_broker.json"))
        return MockBroker(scenario=getattr(args, "scenario", "low_open") or "low_open",
                          date=args.date, state_path=state_path)

    # real:券商 today_* 只给当日 ⇒ 只允许对账当日, 防拿今天回报去核历史(静默错配)。
    today = _today_str()
    if str(args.date) != today:
        print(f"FAIL: --executor real 只允许对账当日({today}), 收到 --date={args.date}", file=sys.stderr)
        raise SystemExit(2)
    from broker.base import BrokerError, load_executor_settings  # noqa: PLC0415
    try:
        env = dict(os.environ)
        env["EXECUTOR"] = "real"
        settings = load_executor_settings(env)
    except BrokerError as exc:
        print(f"FAIL: EXECUTOR=real 未配置, fail-closed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    from broker.easytrader_client import EasyTraderClient  # noqa: PLC0415
    client = EasyTraderClient(base_url=settings.broker_url or "",
                              token=settings.broker_token or "",
                              account_id=settings.broker_account)
    # 构造后必须 prepare(登录态/账户切换读回核验);失败 fail-closed, 不拿未就绪账户对账。
    try:
        diag = client.prepare()
    except BrokerError as exc:
        print(f"FAIL: real 客户端 prepare 未就绪, fail-closed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if settings.broker_account and not getattr(client, "_account_verified", False):
        print("FAIL: 配置了账户但 prepare 未读回核验(account_unverified), 拒绝对账", file=sys.stderr)
        raise SystemExit(2)
    if isinstance(diag, dict) and diag.get("account_verified") is False and settings.broker_account:
        print(f"FAIL: prepare 报告 account_verified=False: {diag}", file=sys.stderr)
        raise SystemExit(2)
    return client


# ---------------------------------------------------------------------------
# 账本侧
# ---------------------------------------------------------------------------
def _ledger_executor(args) -> str:
    name = str(getattr(args, "executor", "mock") or "mock").strip().lower()
    return "real" if name == "real" else db.EXECUTOR_SIM


def collect_ledger(con: sqlite3.Connection, date: str, executor: str) -> dict:
    """拉当日账本:realtime 成交(按 signal/side 分组)+ skipped 分类计数。"""
    # 所有成交(用于 skipped 分类与 realtime 基础行)。历史 executor NULL 视为 sim。
    rows = con.execute(
        "SELECT f.fill_id, f.order_id, f.side, f.fill_date, f.price_raw, f.shares_real,"
        "       f.executor, f.source, f.trigger_id, f.status,"
        "       o.signal_id, o.etf_code, o.etf_name, o.qty_plan, o.broker_order_id,"
        "       t.executor_order_id, t.trigger_id AS trig_id, t.status AS trig_status"
        " FROM sim_trade_fill f"
        " JOIN sim_trade_order o ON o.order_id = f.order_id"
        " LEFT JOIN sim_trade_trigger t ON t.trigger_id = f.trigger_id"
        " WHERE f.fill_date = ?"
        " ORDER BY f.side, o.signal_id, f.created_at",
        (date,)).fetchall()
    skipped = {"second_source": 0, "legacy": 0, "no_broker_call": 0}
    groups: dict[tuple, list] = defaultdict(list)
    for r in rows:
        row_exec = (r["executor"] or db.EXECUTOR_SIM)
        if row_exec != executor:
            # 别的 executor 的成交(同库 mock+real 双跑)不属于本次对账范围。
            continue
        if r["source"] != "realtime":
            skipped["second_source"] += 1
            continue
        if r["trigger_id"] is None and r["trig_id"] is None:
            # 无触发器行的历史成交(legacy: 客户端接入前只记价格)。
            skipped["legacy"] += 1
            continue
        broker_ref = (r["broker_order_id"] or r["executor_order_id"] or "").strip()
        if not broker_ref:
            skipped["no_broker_call"] += 1
            continue
        groups[(r["signal_id"], r["side"])].append({
            "row": r, "broker_ref": broker_ref,
            "fill_id": r["fill_id"], "order_id": r["order_id"], "signal_id": r["signal_id"],
            "side": r["side"], "etf_code": r["etf_code"], "etf_name": r["etf_name"],
            "shares": float(r["shares_real"] or 0.0), "price": float(r["price_raw"] or 0.0),
            "amount": r["qty_plan"],
        })
    return {"groups": groups, "skipped": skipped}


# ---------------------------------------------------------------------------
# 券商侧
# ---------------------------------------------------------------------------
def collect_broker(broker) -> dict:
    """拉券商当日委托+成交:委托按 entrust_no,成交按 entrust_no 聚合(去重重复回报)。"""
    from broker.base import dedupe_fills  # noqa: PLC0415
    entrusts = list(broker.today_entrusts())
    trades = dedupe_fills(list(broker.today_trades()))  # 缺 fill_id 会抛 BrokerError
    by_no: dict[str, dict] = {}
    for e in entrusts:
        by_no[str(e.entrust_no)] = {
            "entrust_no": str(e.entrust_no), "security": e.security, "side": e.side,
            "price": e.price, "amount": int(e.amount or 0),
            "filled_amount": int(e.filled_amount or 0), "status": e.status,
            "trades": [],
        }
    for f in trades:
        no = str(f.entrust_no or "")
        bucket = by_no.setdefault(no, {
            "entrust_no": no, "security": f.security, "side": f.side, "price": None,
            "amount": 0, "filled_amount": 0, "status": "filled", "trades": [],
        })
        bucket["trades"].append({"fill_id": f.fill_id, "amount": int(f.amount or 0),
                                 "price": float(f.price or 0.0), "side": f.side,
                                 "security": f.security})
    return {"entrusts": by_no, "trades": trades}


def _broker_filled(bucket: dict) -> tuple[float, float | None]:
    """券商某委托的(合计成交份额, 加权成交均价)。无成交返回 (0, None)。"""
    tot = 0.0
    amt = 0.0
    for t in bucket["trades"]:
        tot += float(t["amount"])
        amt += float(t["amount"]) * float(t["price"])
    if tot <= 0:
        return 0.0, None
    return tot, amt / tot


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def compare_pair(ledger: dict, bucket: dict) -> dict:
    """单组账本成交 vs 券商委托+成交 → 判定 dict(verdict=match/warn/block + class + detail)。"""
    b_side = str(bucket["side"] or "").lower()
    if b_side and b_side != ledger["side"]:
        return {"verdict": "block", "cls": "side_mismatch",
                "detail": f"账本 side={ledger['side']} 券商 side={b_side}"}
    if bucket["security"] and bucket["security"] != ledger["etf_code"]:
        return {"verdict": "block", "cls": "security_mismatch",
                "detail": f"账本 etf={ledger['etf_code']} 券商 security={bucket['security']}"}
    b_filled, b_avg = _broker_filled(bucket)
    if str(bucket["status"]).lower() == "rejected":
        return {"verdict": "block", "cls": "broker_rejected_ledger_filled",
                "detail": f"券商委托 {bucket['entrust_no']} 已拒单, 账本却有成交 {ledger['fill_id']}"}
    if b_filled <= 0:
        return {"verdict": "block", "cls": "broker_unfilled_ledger_filled",
                "detail": (f"券商委托 {bucket['entrust_no']} status={bucket['status']} 零成交,"
                           f" 账本却有成交 {ledger['fill_id']}")}
    delta = ledger["shares"] - b_filled
    if abs(delta) <= SHARE_EPS:
        # 份额一致 → 比价
        if b_avg and ledger["price"] > 0:
            drift = abs(ledger["price"] - b_avg) / b_avg
            if drift > WARN_PRICE_TOL:
                return {"verdict": "block", "cls": "price_mismatch",
                        "detail": (f"份额一致但价格偏离 {drift:.4%} > {WARN_PRICE_TOL:.1%}:"
                                   f" 账本 {ledger['price']:.4f} 券商均价 {b_avg:.4f}")}
            if drift > INFO_PRICE_TOL:
                return {"verdict": "warn", "cls": "price_drift_warn",
                        "detail": (f"价格轻微偏离 {drift:.4%}: 账本 {ledger['price']:.4f}"
                                   f" 券商均价 {b_avg:.4f}(≤{WARN_PRICE_TOL:.1%} 不阻断)")}
        return {"verdict": "match", "cls": "matched", "detail": ""}
    if delta > 0:
        return {"verdict": "block", "cls": "ledger_overfill",
                "detail": (f"账本成交份额 {ledger['shares']:.0f} > 券商回报 {b_filled:.0f}"
                           f"(账本高估, 委托 {bucket['entrust_no']})")}
    return {"verdict": "block", "cls": "broker_overfill",
            "detail": (f"券商回报份额 {b_filled:.0f} > 账本 {ledger['shares']:.0f}"
                       f"(账本漏记, 委托 {bucket['entrust_no']})")}


def _fail(msg: str) -> None:
    """fail-closed:打印原因并以 exit 2 结束(不确定就停, 不猜)。"""
    print(msg, file=sys.stderr)
    raise SystemExit(2)


def _truncate(text: str, limit: int = MAX_DETAIL) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 写库
# ---------------------------------------------------------------------------
def _emit_trigger(con, *, date: str, executor: str, ledger: dict | None, bucket: dict | None,
                  verdict: dict, t0: str) -> tuple[str, bool]:
    """写一条 reconcile 触发器行(fill_id 恒 NULL)。返回 (trigger_id, 是否新插入)。"""
    signal_id = ledger["signal_id"] if ledger else None
    order_id = ledger["order_id"] if ledger else None
    ref = ledger["broker_ref"] if ledger else (bucket["entrust_no"] if bucket else "")
    if verdict["verdict"] == "block":
        attempt = f"mismatch:{verdict['cls']}:{ledger['fill_id'] if ledger else ref}"
        status, reason = "error", "reconcile_mismatch"
        reconcile_status = "mismatch"
    else:  # match / warn
        attempt = f"matched:{ledger['fill_id']}"
        status, reason = "filled", "reconcile_matched"
        reconcile_status = "matched"
    tid = db.trigger_id_for(stage=STAGE, business_date=date, action=ACTION,
                            signal_id=signal_id, order_id=order_id,
                            attempt_key=attempt, executor=executor)
    b_filled, b_avg = _broker_filled(bucket) if bucket else (0.0, None)
    decision = {
        "verdict": verdict["verdict"], "class": verdict["cls"],
        "ledger_fill_id": ledger["fill_id"] if ledger else None,
        "broker_entrust_no": bucket["entrust_no"] if bucket else None,
        "ledger_shares": ledger["shares"] if ledger else None,
        "broker_shares": b_filled if bucket else None,
        "ledger_price": ledger["price"] if ledger else None,
        "broker_avg_price": b_avg,
    }
    snapshot = {"date": date, "executor": executor}
    inserted = db.record_trigger(
        con, trigger_id=tid, stage=STAGE, business_date=date, action=ACTION,
        intended_at=trig.iso_at(date, "15:10"), triggered_at=t0, finished_at=db.now_iso(),
        status=status, reason=reason, decision=decision, snapshot=snapshot,
        executor=executor,
        signal_id=signal_id, order_id=order_id,
        # 铁律: reconcile 行 fill_id 必须 NULL(否则撞双向闸门)。
        fill_id=None,
        etf_code=(ledger["etf_code"] if ledger else (bucket["security"] if bucket else None)),
        etf_name=(ledger["etf_name"] if ledger else None),
        side=(ledger["side"] if ledger else (bucket["side"] if bucket else None)),
        qty=(ledger["shares"] if ledger else (b_filled if bucket else None)),
        price_ref=(ledger["price"] if ledger else b_avg),
        price_kind="reconcile",
        amount=(ledger["amount"] if ledger else None),
        reconcile_status=reconcile_status,
        executor_order_id=ref or None,
        client_status=(bucket["status"] if bucket else None),
        error_detail=(_truncate(verdict["detail"]) if verdict["verdict"] == "block" else None),
        note=(verdict["cls"] if verdict["verdict"] == "warn" else None),
    )
    return tid, inserted


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def reconcile(args) -> dict:
    date = args.date
    executor = _ledger_executor(args)
    stats: dict = {
        "stage": STAGE, "date": date, "executor": executor,
        "ledger_groups": 0, "broker_entrusts": 0,
        "matched": 0, "warn": 0, "mismatch": 0, "mismatch_classes": {},
        "skipped": {}, "triggers": 0, "alerts": [], "dry_run": bool(args.dry_run),
    }
    con = db.init_db(args.db)
    trigger_buffer: list = []
    try:
        ledger = collect_ledger(con, date, executor)
        stats["skipped"] = dict(ledger["skipped"])
        stats["ledger_groups"] = len(ledger["groups"])
        broker = build_broker(args)
        broker_data = collect_broker(broker)
        stats["broker_entrusts"] = len(broker_data["entrusts"])

        t0 = db.now_iso()
        consumed: set[str] = set()
        decisions: list[tuple[dict | None, dict | None, dict]] = []

        # ---- 逐账本组配对 ----
        for (signal_id, side), rows in ledger["groups"].items():
            if len(rows) > 1:
                _fail(f"FAIL: K>1 歧义 —— signal={signal_id} side={side} 在 {date} 有 "
                      f"{len(rows)} 条 effective realtime 成交, 无法确定配对口径(exit 2)")
            ledger_row = rows[0]
            ref = ledger_row["broker_ref"]
            bucket = broker_data["entrusts"].get(ref)
            if bucket is None:
                # 回退:同 (证券, 方向) 的唯一未消费委托。
                cands = [b for b in broker_data["entrusts"].values()
                         if b["security"] == ledger_row["etf_code"]
                         and str(b["side"]).lower() == side and b["entrust_no"] not in consumed]
                if len(cands) > 1:
                    _fail(f"FAIL: 券商委托无法唯一回退配对(账本单号 {ref} 不在券商回报, "
                          f"同 (security,side) 候选 {len(cands)} 条) → exit 2")
                bucket = cands[0] if cands else None
            if bucket is None:
                verdict = {"verdict": "block", "cls": "ledger_fill_broker_missing",
                           "detail": (f"账本 realtime 成交 {ledger_row['fill_id']}"
                                      f"(单号 {ref})在券商委托/成交中均不存在")}
                decisions.append((ledger_row, None, verdict))
                continue
            consumed.add(bucket["entrust_no"])
            decisions.append((ledger_row, bucket, compare_pair(ledger_row, bucket)))

        # ---- 券商侧剩余委托 ----
        for no, bucket in broker_data["entrusts"].items():
            if no in consumed:
                continue
            b_filled, _avg = _broker_filled(bucket)
            if b_filled > 0:
                decisions.append((None, bucket, {
                    "verdict": "block", "cls": "broker_trade_ledger_missing",
                    "detail": f"券商委托 {no} 有成交 {b_filled:.0f} 股, 账本无对应成交"}))
            elif str(bucket["status"]).lower() in ("filled", "partial"):
                decisions.append((None, bucket, {
                    "verdict": "block", "cls": "broker_trade_ledger_missing",
                    "detail": f"券商委托 {no} status={bucket['status']} 但无成交明细"}))
            else:
                # 正常待成交/拒单且账本无成交 → info(不记录 trigger, 只在日报里计数)。
                stats["info_broker_pending"] = stats.get("info_broker_pending", 0) + 1

        # ---- 落库 / 统计 ----
        for ledger_row, bucket, verdict in decisions:
            v = verdict["verdict"]
            if v == "block":
                stats["mismatch"] += 1
                stats["mismatch_classes"][verdict["cls"]] = \
                    stats["mismatch_classes"].get(verdict["cls"], 0) + 1
                etf = ledger_row["etf_code"] if ledger_row else (bucket["security"] if bucket else None)
                stats["alerts"].append({
                    "kind": "reconcile_mismatch", "class": verdict["cls"], "etf": etf,
                    "skipped": bool(args.dry_run),
                })
            elif v == "warn":
                stats["warn"] += 1
            else:
                stats["matched"] += 1
            if args.dry_run:
                continue
            tid, inserted = _emit_trigger(con, date=date, executor=executor,
                                          ledger=ledger_row, bucket=bucket, verdict=verdict, t0=t0)
            if inserted:
                stats["triggers"] += 1
                trigger_buffer.append(con.execute(
                    "SELECT * FROM sim_trade_trigger WHERE trigger_id=?", (tid,)).fetchone())

        if not args.dry_run:
            # 日报:确定性 event_at + 纯数据 payload ⇒ 同数据重跑幂等(不重复报告)。
            report = {
                "date": date, "executor": executor,
                "ledger_groups": stats["ledger_groups"], "broker_entrusts": stats["broker_entrusts"],
                "matched": stats["matched"], "warn": stats["warn"], "mismatch": stats["mismatch"],
                "mismatch_classes": dict(sorted(stats["mismatch_classes"].items())),
                "skipped": dict(sorted(stats["skipped"].items())),
                "info_broker_pending": stats.get("info_broker_pending", 0),
            }
            db.record_event(con, "reconcile_report", order_id=None, signal_id=None,
                            payload=report, source="nextday_reconcile",
                            event_at=trig.iso_at(date, "15:10"))
            con.commit()
            try:
                trig.flush_trigger_jsonl(args.log_dir, date, trigger_buffer)
            except OSError as exc:  # DB 已提交是权威; 镜像失败不阻断
                print(f"trigger JSONL 镜像失败(DB 已提交): {exc}", file=sys.stderr)

        # 告警(默认打桩; --notify-dry-run / EXEC_ALERTS_ENABLED 控制)。
        if stats["mismatch"]:
            for a in stats["alerts"]:
                exec_alerts.send_event("reconcile_mismatch", date=date, etf=a["etf"],
                                       detail=f"对账不一致 {a['class']}",
                                       dry_run=bool(getattr(args, "notify_dry_run", False)))
    finally:
        con.close()

    if args.dry_run:
        stats["alerts"] = [dict(a, skipped=True) for a in stats.get("alerts", [])]
    return stats


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="模拟交易账本 vs 券商回报次日对账(G13)")
    ap.add_argument("--date", required=True, help="对账业务日 YYYYMMDD(券商成交所属日)")
    ap.add_argument("--db", default="data/sim_trade.db", help="账本 DB 路径")
    ap.add_argument("--log-dir", default="data/logs", help="触发器 JSONL 镜像目录")
    ap.add_argument("--executor", choices=("mock", "real"), default="mock",
                    help="mock=核对模拟客户端(账本 executor=sim)/real=真实券商(仅当日,fail-closed)")
    ap.add_argument("--scenario", default="low_open", help="mock 场景名(与执行器一致)")
    ap.add_argument("--mock-state", default=None,
                    help="mock 账户状态文件(默认 <db>.mock_broker.json, 与执行器共用)")
    ap.add_argument("--notify-dry-run", action="store_true", help="告警走 notify --dry-run,不真发")
    ap.add_argument("--dry-run", action="store_true", help="只配对不写库(零写、不加锁)")
    ap.add_argument("--force", action="store_true", help="写模式跳过 SIM_TRADE_ENABLED=1 生产开关")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.dry_run and not (args.force or os.environ.get("SIM_TRADE_ENABLED") == "1"):
        print("SIM_TRADE_ENABLED != 1: 对账写库关闭(手动执行请加 --force)", file=sys.stderr)
        return 0
    if args.dry_run:
        stats = reconcile(args)
    else:
        with sim_file_lock.acquire(args.db) as ok:
            if not ok:
                print(f"FAIL: 另一个进程正在写 {args.db}(锁 {args.db}.lock); 本轮退出",
                      file=sys.stderr)
                return 3
            stats = reconcile(args)
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())