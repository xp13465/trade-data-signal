#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sim_fill_feasibility.py — 模拟交易账本成交可行性机检(2026-12-05 仿真保真度根治, 任务 STEP 5)。

只读对账(不改任何账本行); 违规 → 非零退出 + 违规清单; 历史遗留(159103 类同源开盘价)
→ WARN 告警不阻断(历史 6 笔保留 price_kind=open 不重算, UI 标「开盘价」, 拍板见
docs/auto-trade/execution-semantics-contract.md)。

逐笔核对(exec_semantics 契约 + sim_fill_engine 判定, 同一逻辑不复制副本):
  R1 no_bar_snapshot    FAIL  引擎口径(execution_mode=quote/limit)成交却无 bar 快照事件
                             且未显式标 unverified_no_bar —— 可行性主张无数据依据。
  R2 price_outside_bar   FAIL  账本价不在成交依据 bar [low, high](159103 案 0.600 不在
                             [0.613, 0.617] 就是这一类; 引擎 check_price_against_bar 同判定)。
                             ⚠ 仅适用于「成交依据=order 级分钟 bar」的行; fill_rule=
                             close_settle 行不走本规则, 由 R2b 用落账同源核对(见下)。
  R2b settle_close_recheck FAIL close_settle 行(成交依据=etf_daily 当日收盘 15:00,
                             sim_trade_trigger settle 落账 px=etf_bar()['close'],
                             price_time=15:00/bar_time=NULL)机检基准=落账基准:
                             用 etf_daily 同源 close 复核 price_raw; 不一致 FAIL,
                             etf_daily 库不可用(缺文件/损坏/无表)WARN 降级不冒充。
                             [2026-12-11 审计 G1 假 FAIL 修复: 旧版对 close_settle 行
                             统一拿 order 级 14:55 bar 核 15:00 收盘价, 12-07 159213
                             0.989 vs bar [0.990,0.992] 假 FAIL —— 每个「日收盘突破
                             14:55 bar 区间」的卖出日都会假 FAIL]
  R3 time_kind_mismatch  FAIL  声称成交时点与 price_kind 语义矛盾:
                             price_kind=intraday ⇒ bar_time 非空且 fill_time==bar_time;
                             price_kind=open    ⇒ fill_time ∈ {09:30, 22:45}(开盘价口径链)。
                             豁免/降级(2026-12-05 返修 F1, 防「挂上即红」狼来了):
                             ① feasibility_status=unverified_no_bar → 豁免(与 R1 同款:
                               引擎契约合法显式状态「无 bar 不冒充」, 无 bar 可核无从谈
                               fill_time==bar_time; 机检不得对本方合法产出报 FAIL);
                             ② legacy 行(execution_mode IS NULL, 旧代码历史产出) → 降 WARN
                               不阻断 —— 旧卖出代码形态(kind=intraday/fill_time=14:55/
                               无 bar_time)是历史真实行, 历史遗留本脚本方针=WARN 不重算。
  R4 bad_price_source    FAIL  execution_mode 非空但 price_source 不在契约 PRICE_SOURCES。
  R5 qty_price_amount    WARN  shares_real×price_raw 与 gross 明显失衡(>5%)或缺量。
  R6 same_source_recheck WARN  旧链路同源自证(成交价=开盘价口径, 复核源也是 etf_daily_open):
                             引擎 same_source_recheck 判 True ⇒ 不是独立复核, 只标
                             same_source, 不得当 confirmed 依据(159103 历史类, 保留不重算)。

用法:
  python3 scripts/check_sim_fill_feasibility.py [--db data/sim_trade.db] \
      [--etf-db data/etf_national_team.db] [--since 20261101] [--json]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import exec_semantics as sem  # noqa: E402
import sim_fill_engine as engine  # noqa: E402

# price_kind=open 的合法 fill_time(开盘价口径链: buy_fill 09:30 / settle 复核 22:45)
OPEN_FILL_TIMES = ("09:30", "22:45")
QTY_GROSS_TOL = 0.05   # R5 相对失衡阈值(5%)

# close_settle 行的成交规则标记(与 sim_trade_trigger settle 落账同字面量, 见
# scripts/sim_trade_trigger.py fill dict "fill_rule": "close_settle")
CLOSE_SETTLE_FILL_RULE = "close_settle"
# R2b 收盘复核对账容差(浮点经 sqlite REAL 往返; 落账 px 与 etf_daily close 同值)
CLOSE_SETTLE_TOL = 1e-6


def _load_etf_daily_close(con: sqlite3.Connection, code: str, date: str) -> float | None:
    """etf_daily (etf_code, date) 的 close —— close_settle 行的落账同源核对基准。

    机检基准=落账基准: sim_trade_trigger settle 落账 px = etf_bar()['close'] 即
    etf_daily 当日收盘(15:00), 本函数查同表同键取 close, 不自造第二套口径
    (2026-12-11 审计 G1: 旧版拿 order 级 14:55 bar 核 15:00 收盘价 = 假 FAIL)。
    """
    row = con.execute(
        "SELECT close FROM etf_daily WHERE etf_code=? AND date=?", (code, date)).fetchone()
    if row is None or row[0] is None:
        return None
    return float(row[0])


def _open_etf_db_readonly(path: Path) -> sqlite3.Connection | None:
    """只读打开 etf_daily 库并 ping 表存在; 无效 → None(=不可用, R2b 降 WARN)。

    sqlite3.connect(uri mode=ro) 是懒打开: 损坏文件/非 sqlite 文件要到首条查询才抛
    DatabaseError, connect-try 防不住(2026-12-11 复审 D-1 复现: --etf-db 手滑传
    sim_trade.db → no such table: etf_daily 裸崩)。因此在打开处用一条真实查询
    (sqlite_master 表存在性)强制读文件头, 把「文件在但库无效」(空文件/垃圾字节/
    无 etf_daily 表)全部收敛到 None 降级路径, 与缺文件同语义(库不可用 WARN)。
    """
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        row = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'"
                          " AND name='etf_daily'").fetchone()
        if row is None or not row[0]:
            con.close()
            return None
        return con
    except sqlite3.Error:
        return None


def _load_bars_from_events(con: sqlite3.Connection, order_id: str) -> list:
    """该订单最近一条 bar_snapshot 事件的 bar(转 engine.Bar; 无=None)——与 settle 复核同源。

    与 sim_trade_trigger._latest_bar_snapshot 同一判定逻辑; 此处独立实现第二份读取
    (对账脚本不许 import 业务写路径, 只共享引擎/契约模块)。
    """
    row = con.execute(
        "SELECT payload FROM sim_trade_event WHERE event_type='bar_snapshot' AND order_id=? "
        "ORDER BY event_at DESC, created_at DESC LIMIT 1", (order_id,)).fetchone()
    if not row or not row[0]:
        return []
    try:
        bar = json.loads(row[0]).get("bar")
    except (ValueError, TypeError):
        return []
    if not isinstance(bar, dict) or not bar.get("time"):
        return []
    try:
        return [engine.Bar(time=engine._norm_time(bar["time"]), open=float(bar["open"]),
                           high=float(bar["high"]), low=float(bar["low"]),
                           close=float(bar["close"]), volume=float(bar.get("volume") or 0),
                           interval=str(bar.get("interval") or "5min"))]
    except (KeyError, TypeError, ValueError):
        return []


def check_fill(con: sqlite3.Connection, f: sqlite3.Row,
               etf_con: sqlite3.Connection | None = None) -> list[dict]:
    """逐笔核对一条 fill, 返回违规/告警项列表。

    etf_con: etf_daily 只读连接(close_settle 行 R2b 核对基准; None=库不可用, 降 WARN)。
    """
    issues: list[dict] = []
    mode = f["execution_mode"]
    kind = f["price_kind"] or ""
    fill_time = f["fill_time"] or ""
    source = f["price_source"] or ""
    fill_rule = f["fill_rule"] or ""

    def add(code: str, level: str, **detail):
        issues.append({"rule": code, "level": level, "order_id": f["order_id"],
                       "fill_id": f["fill_id"], "side": f["side"],
                       "fill_date": f["fill_date"], "etf_code": f["etf_code"],
                       **detail})

    # R4 价格源可追溯(execution_mode 非空 = 新口径行)
    if mode and source and source not in sem.PRICE_SOURCES:
        add("bad_price_source", "FAIL", price_source=source,
            legal=list(sem.PRICE_SOURCES))

    # R1/R2 引擎口径: bar 快照核对。
    # ⚠ 机检基准=落账基准(2026-12-11 审计 G1 假 FAIL 修复): fill_rule=close_settle 行的
    #   成交依据是 etf_daily 当日收盘 15:00(sim_trade_trigger settle 落账 px=etf_bar()
    #   ['close'], price_time=15:00/bar_time=NULL/feasibility=unverified_no_bar), 不是
    #   order 级 14:55 bar —— 绝不拿 14:55 bar 区间核 15:00 收盘价(12-07 159213 0.989
    #   vs [0.990,0.992] 假 FAIL); 改走 R2b 同源复核。其余 fill_rule 行为不变。
    if fill_rule == CLOSE_SETTLE_FILL_RULE:
        if etf_con is None:
            add("settle_close_recheck", "WARN",
                detail="etf_daily 库不可用, 无法核对 close_settle 收盘依据(只读对账降级)")
        else:
            etf_close = _load_etf_daily_close(etf_con, f["etf_code"], f["fill_date"])
            if f["price_raw"] is None:
                # 防 float(None) 崩溃(settle 落账价恒非空, NULL=账本坏行; R5 同款告警在后面)
                add("settle_close_recheck", "FAIL",
                    detail="close_settle 行 price_raw 缺失, 无法对账")
            elif etf_close is None:
                # 引擎缺 close 不落账(settle no_etf_daily_close 直接 fill_failed),
                # 确认行却在 etf_daily 查无该日 close = 与落账源矛盾。
                # 孤儿 fill(order 缺失 → etf_code NULL)真实原因是 order 缺失, 如实标注
                # (2026-12-11 复审 D-2: 旧文案误导成 etf_daily 缺数据)。
                if f["etf_code"] is None:
                    add("settle_close_recheck", "FAIL",
                        detail="order 缺失致 etf_code 为 NULL(孤儿 close_settle fill), "
                               "无法定位落账源对账")
                else:
                    add("settle_close_recheck", "FAIL",
                        detail="etf_daily 无该 (etf_code, fill_date) close —— 引擎缺 "
                               "close 不落账, 此行与落账源矛盾")
            elif abs(float(f["price_raw"]) - etf_close) > CLOSE_SETTLE_TOL:
                add("settle_close_recheck", "FAIL", price_raw=f["price_raw"],
                    etf_close=etf_close,
                    detail="close_settle 记账价 != etf_daily 当日收盘(机检基准=落账基准)")
    elif mode in (sem.MODE_QUOTE_AT_ACTION, sem.MODE_LIMIT_OPEN_FALLBACK_1455):
        bars = _load_bars_from_events(con, f["order_id"])
        if not bars:
            if (f["feasibility_status"] != sem.FEASIBILITY_UNVERIFIED_NO_BAR
                    and f["status"] in ("confirmed", "provisional")):
                add("no_bar_snapshot", "FAIL",
                    feasibility_status=f["feasibility_status"],
                    detail="引擎口径成交但无 bar 快照且未显式标 unverified_no_bar")
        else:
            verdict = engine.check_price_against_bar(float(f["price_raw"]), bars, bars[0].time)
            if verdict["verdict"] == "unfillable":
                add("price_outside_bar", "FAIL", price_raw=f["price_raw"],
                    low=verdict.get("low"), high=verdict.get("high"),
                    bar_time=bars[0].time)

    # R3 时点-口径一致性(新口径行 FAIL; 2026-12-05 返修 F1 两类不再 FAIL):
    #   ① feasibility_status=unverified_no_bar → 豁免(与 R1 同款: 引擎契约合法显式
    #      「无 bar 不冒充」状态, 无 bar 可核, fill_time==bar_time 无从谈起);
    #   ② legacy 行(execution_mode IS NULL, 旧代码历史产出) → 降 WARN 不阻断
    #      (旧卖出形态 kind=intraday/fill_time=14:55/无 bar_time 是历史真实行,
    #       挂上即红=狼来了; 本脚本历史遗留方针=WARN 保留不重算)。
    #      判别力不受损: 越界价仍由 R2 抓(mode ∈ {quote,limit} 的行, 实测)。
    r3 = None
    if kind == "intraday":
        if not f["bar_time"] or fill_time != (f["bar_time"] or ""):
            r3 = dict(price_kind=kind, fill_time=fill_time,
                      bar_time=f["bar_time"],
                      detail="intraday 成交必须 bar_time 非空且 fill_time==bar_time(时点现价口径)")
    elif kind == "open":
        if fill_time not in OPEN_FILL_TIMES:
            r3 = dict(price_kind=kind, fill_time=fill_time,
                      legal=list(OPEN_FILL_TIMES),
                      detail="open 口径成交 fill_time 必须 09:30(买入)/22:45(复核)")
    elif kind and kind != "close":
        # close(收盘结算卖出)外不允许未知 price_kind
        r3 = dict(price_kind=kind, detail="未知 price_kind")
    if r3 is not None:
        if f["feasibility_status"] == sem.FEASIBILITY_UNVERIFIED_NO_BAR:
            pass   # 豁免①: 无 bar 显式不冒充(R1 同款), 契约合法状态
        elif mode is None:
            warn = dict(r3)
            warn["detail"] = r3["detail"] + "(legacy 历史行, 保留不重算)"
            add("time_kind_mismatch", "WARN", legacy=True, **warn)
        else:
            add("time_kind_mismatch", "FAIL", **r3)

    # R5 数量×价格 vs 金额 自洽(宽松, gross 可缺)
    shares = f["shares_real"] or 0
    gross = f["gross"]
    if shares <= 0 or not f["price_raw"] or f["price_raw"] <= 0:
        add("qty_price_amount", "WARN", shares_real=shares, price_raw=f["price_raw"],
            detail="份额或价格非正(部分成交留缺是既成事实, 告警级)")
    elif gross:
        expect = shares * float(f["price_raw"])
        if expect > 0 and abs(expect - float(gross)) / expect > QTY_GROSS_TOL:
            add("qty_price_amount", "WARN", shares_real=shares, price_raw=f["price_raw"],
                gross=float(gross), detail="shares×price 与 gross 失衡>5%")

    # R6 同源自证(历史遗留标注, 159103 类): 只告警不阻断
    if engine.same_source_recheck(kind, source or None, "etf_daily_open"):
        add("same_source_recheck", "WARN", price_kind=kind, price_source=source,
            detail="旧链路同源自证(开盘价成交+开盘价复核), 非独立复核; "
                   "历史行保留不重算(UI 标「开盘价」), 第 7 笔起新口径")
    return issues


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="模拟账本成交可行性机检(只读对账)")
    ap.add_argument("--db", default="data/sim_trade.db")
    ap.add_argument("--etf-db", default="data/etf_national_team.db",
                    help="etf_daily 库(close_settle 行 R2b 同源复核对账; "
                         "缺省同 sim_trade_trigger --etf-db; 缺文件降 WARN)")
    ap.add_argument("--since", default=None, help="只核 fill_date >= 该日(YYYYMMDD)")
    ap.add_argument("--json", action="store_true", help="输出 JSON(默认人读文本)")
    args = ap.parse_args(argv)

    path = Path(args.db)
    if not path.exists():
        print(json.dumps({"error": f"db 不存在: {path}"}, ensure_ascii=False))
        return 2
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    etf_path = Path(args.etf_db)
    # 缺文件与无效库(损坏/非 sqlite/无 etf_daily 表)同语义 → None → R2b 降 WARN(D-1)
    etf_con: sqlite3.Connection | None = None
    if etf_path.exists():
        etf_con = _open_etf_db_readonly(etf_path)
    try:
        sql = ("SELECT f.*, o.etf_code FROM sim_trade_fill f "
               "LEFT JOIN sim_trade_order o ON o.order_id=f.order_id")
        params: tuple = ()
        if args.since:
            sql += " WHERE f.fill_date >= ?"
            params = (args.since,)
        rows = con.execute(sql + " ORDER BY f.fill_date, f.fill_id", params).fetchall()
        issues: list[dict] = []
        for f in rows:
            issues.extend(check_fill(con, f, etf_con))
        fails = [i for i in issues if i["level"] == "FAIL"]
        warns = [i for i in issues if i["level"] == "WARN"]
        report = {
            "db": str(path), "since": args.since, "checked": len(rows),
            "fail": len(fails), "warn": len(warns),
            "issues": issues,
        }
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"核对 {len(rows)} 笔成交: FAIL={len(fails)} WARN={len(warns)}")
            for i in fails:
                print(f"[FAIL] {i['rule']} {i['fill_date']} {i.get('etf_code')} "
                      f"{i['side']} fill={i['fill_id'][:12]}… {i.get('detail', '')} "
                      f"price={i.get('price_raw')} low={i.get('low')} high={i.get('high')}")
            for i in warns:
                print(f"[WARN] {i['rule']} {i['fill_date']} {i.get('etf_code')} "
                      f"{i['side']} fill={i['fill_id'][:12]}… {i.get('detail', '')}")
        return 1 if fails else 0
    finally:
        if etf_con is not None:
            etf_con.close()
        con.close()


if __name__ == "__main__":
    sys.exit(main())
