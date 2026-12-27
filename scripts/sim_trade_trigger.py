#!/usr/bin/env python3
"""sim_trade_trigger.py - A 模式信号触发模拟交易账本 · 四阶段触发器。

阶段(与 design doc §2 时间线一致):
  --stage signal      T 22:45   读 nextday_plan.json 定格 T+1 信号 → sim_trade_signal
  --stage buy_fill    T+1 09:50 拉实时开盘价(expect_date fail-closed) → 买入指令 + provisional fill
  --stage sell_order  D+10 14:55 到期持仓写卖出指令 + 可选 14:55 实时价 provisional fill
  --stage settle      D+10 22:45 etf_daily 补写 exec_date<=结算日 的漏跑买入 + 复核过期 provisional
                                (confirmed, supersedes provisional) + D+10 收盘价结算卖出

口径(2026-11-20 用户拍板):
  ① 买入 = 次日 09:30 市价单; 成交价用触发器实抓的当天真实开盘价(不用理论价), 滑点/费率如实记。
  ② 盈亏双记: 真实口径(100 份整手、真实价、实际费率 etf_main) + 回测等价口径(accum_nav 换算、
     回测费率 backtest=万3/最低5 + 滑点千1)。两套都写, 不混算:
       - 表内 net/gross/commission/transfer_fee/stamp_tax = **回测等价(calc)口径**(与页面锚点对账);
       - 真实口径明细放 fee_config JSON 的 real 段(真实价 + 100 份整手 + etf_main 费率)。
  ③ 卖出双记: 结算默认 D+10 收盘价(close); sell_order 阶段 14:55 实时价单列一记(intraday,
     provisional), 未来接交易软件成交时点。
  ④ append-only: 只 INSERT OR IGNORE; 复核/纠错 = 追加新行 + supersedes_*。
  ⑤ 防前视: signal 只用 T 日收盘及之前数据; exec_date > signal_date; sell_due_date 为
     signal_date 后第 10 个交易日; fill_date <= signal_date 的成交一律不允许(测试机检)。
  ⑥ K 档:计划条目可带 k_cap/k_rank(生成器 --k,默认 1);K>1 时同日多标的按 k_rank 各成
     supersede 链,互不顶替;K=1 保持旧行为(同 exec_date 计划换标顶掉旧行)。

实时开盘价复用 `scripts/signal_kelly_backtest.py:1234-1337` `_fetch_intraday_open_prices`
(懒 import, expect_date fail-closed; 取不到当日价写 fill_failed 事件, 绝不写假价)。

执行器(批 3b G8b):
  ``--executor mock``(默认) buy_fill/sell_order 经 BrokerClient(MockBroker)下单/回报,
  成交价/份额/状态以客户端回报为准(触发器实抓价只用于 mock 撮合锚定与第二来源校验);
  ``--executor real`` 走真实客户端,配置缺失 fail-closed(exit 2)。executor 进 order/fill/trigger
  维度 ⇒ mock(sim) 与 real 同信号互不覆盖。settle 仍保留 etf_daily 第二来源(补写/复核/结算).
  告警: price_unavailable / order_failed 走 exec_alerts(notify --severe, 24h dedup;
  ``EXEC_ALERTS_ENABLED=1`` 才真发, ``--notify-dry-run`` 打桩)。写模式对 ``<db>.lock`` 加非阻塞
  文件锁(单写者),抢不到锁 exit 3。

用法:
  python3 scripts/sim_trade_trigger.py --stage signal --date 20261119 --db data/sim_trade.db \\
      --data-dir static-site/data --etf-db data/etf_national_team.db --trade-dates data/trade_dates.txt
  ... --stage buy_fill --date 20261120 [--prices-json /tmp/prices.json] [--executor mock] [--scenario low_open]
  生产写库需 SIM_TRADE_ENABLED=1 或 --force(防误触发; timer 单元文件显式置 1)。
"""
from __future__ import annotations

import argparse
import bisect
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sim_trade_db as db  # noqa: E402
import exec_alerts  # noqa: E402  (批 3b G11:执行告警走 notify.py --severe + 24h dedup)
import sim_file_lock  # noqa: E402  (批 3b ⑤:账本单写者文件锁)
from broker import io_log  # noqa: E402  (批 7b:broker IO 日志 trace 上下文)
import exec_semantics as sem  # noqa: E402  (2026-12-05 仿真保真度:成交语义契约单一事实源)
import sim_fill_engine as engine  # noqa: E402  (2026-12-05:模拟撮合引擎)

# 费率档(与 kelly_posrating.FEE_ETF_MAIN / signal_kelly_backtest._KELLY_FEE_CONFIG 同款)
FEE_PRESETS = {
    # 页面 K=1 卡 / 真实可执行口径(万0.5 / 最低0.1元 / 滑点千1 / 沪市过户费万0.1 / 无印花税)
    "etf_main": {"commission_rate": 0.00005, "min_commission": 0.1, "slippage": 0.001,
                 "transfer_fee_rate_sh": 0.00001, "stamp_duty_rate": 0.0},
    # 回测锚点口径(万3 / 最低5元 / 滑点千1 / 沪市过户费万0.1 / 无印花税)
    "backtest": {"commission_rate": 0.0003, "min_commission": 5.0, "slippage": 0.001,
                 "transfer_fee_rate_sh": 0.00001, "stamp_duty_rate": 0.0},
}
CALC_FEE_PRESET = "backtest"   # 回测等价口径(锚点 158.40/146.43 同源)
REAL_FEE_PRESET = "etf_main"   # 真实可执行口径(页面 K=1 卡默认费率)

# 单 ETF 未平仓累计买入金额上限(元):2 万 = 2 笔 × 1 万(K=1 每笔 1 万)。
# 来源:docs/kelly/analysis/same-etf-consecutive-signal-20261228.md §0.3(方案 D 上限 2 万:
# A 模式净利 -12.3%/MDD -9%/单 ETF 暴露 20%;G 模式 ≈ 零代价;优于「一律跳过」B 的 -38.3%/
# -26%)+ 2026-12-27 用户拍板:同一 ETF 未平仓累计买入 ≤2 万允许继续买,超过才跳过
# (修订任务 #451 的「有未平仓就一律跳过」)。仿真账本与实盘执行链同口径
# (exec_risk.ETF_OPEN_CAP 同值)。可用 --etf-open-cap 覆盖。
ETF_OPEN_CAP = 20000.0


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def load_json(path: str | Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_trade_dates(path: str | Path) -> list[str]:
    with open(path, "r", encoding="utf-8") as f:
        return sorted({ln.strip() for ln in f if ln.strip()})


def nth_trading_day_after(dates: list[str], t: str, n: int) -> str | None:
    """> t 的第 n 个交易日(与 nextday_plan_generator._nth_trading_day_after 同口径)。"""
    cnt = 0
    for d in dates:
        if d > t:
            cnt += 1
            if cnt >= n:
                return d
    return None


def next_trading_day(dates: list[str], t: str) -> str | None:
    return nth_trading_day_after(dates, t, 1)


def prev_trading_day(dates: list[str], t: str) -> str | None:
    """前一个交易日(< t 的最近交易日; t 不在日历则取 < t 的最近一个)。"""
    prev = None
    for d in dates:
        if d < t:
            prev = d
        else:
            break
    return prev


def _is_sh_etf(code: str) -> bool:
    return str(code or "").startswith(("51", "58"))


def _tf_rate(code: str, cfg: dict) -> float:
    return cfg["transfer_fee_rate_sh"] if _is_sh_etf(code) else 0.0


def calc_buy(amount: float, close: float, code: str, cfg: dict) -> dict:
    """回测等价买入: close 为未含滑点的等价值; 返回成交价/分数份额/费用/净成本。"""
    buy_price = close * (1 + cfg["slippage"])
    c, min_c, tf_rate = cfg["commission_rate"], cfg["min_commission"], _tf_rate(code, cfg)
    shares = amount / (buy_price * (1 + c + tf_rate))
    gross = shares * buy_price
    comm = gross * c
    if comm < min_c:
        shares = (amount - min_c) / (buy_price * (1 + tf_rate))
        gross = shares * buy_price
        comm = min_c
    transfer = gross * tf_rate
    return {"price": round(buy_price, 9), "shares": shares, "gross": gross,
            "commission": comm, "transfer_fee": transfer, "stamp_tax": 0.0, "net": amount}


def calc_sell(shares: float, close: float, code: str, cfg: dict) -> dict:
    """回测等价卖出: close 为未含滑点的等价值; 返回成交价/费用/净回款。"""
    sell_price = close * (1 - cfg["slippage"])
    amount = shares * sell_price
    c, min_c, tf_rate = cfg["commission_rate"], cfg["min_commission"], _tf_rate(code, cfg)
    comm = max(amount * c, min_c)
    transfer = amount * tf_rate
    stamp = amount * cfg["stamp_duty_rate"]
    net = amount - comm - transfer - stamp
    return {"price": round(sell_price, 9), "gross": amount, "commission": comm,
            "transfer_fee": transfer, "stamp_tax": stamp, "net": net}


def real_buy(amount: float, price: float, code: str, cfg: dict) -> dict:
    """真实口径买入: 100 份整手, 真实成交价, 预算尽量花光。"""
    if price <= 0:
        return {"shares": 0.0, "gross": 0.0, "commission": 0.0, "transfer_fee": 0.0, "net": 0.0}
    c, min_c, tf_rate = cfg["commission_rate"], cfg["min_commission"], _tf_rate(code, cfg)
    qty = int(amount / price / 100) * 100
    while qty > 0:
        gross = qty * price
        comm = max(gross * c, min_c)
        transfer = gross * tf_rate
        if gross + comm + transfer <= amount + 1e-9:
            break
        qty -= 100
    if qty <= 0:
        return {"shares": 0.0, "gross": 0.0, "commission": 0.0, "transfer_fee": 0.0, "net": 0.0}
    gross = qty * price
    comm = max(gross * c, min_c)
    transfer = gross * tf_rate
    return {"shares": float(qty), "gross": gross, "commission": comm,
            "transfer_fee": transfer, "net": gross + comm + transfer}


def real_sell(shares: float, price: float, code: str, cfg: dict) -> dict:
    if price <= 0 or shares <= 0:
        return {"gross": 0.0, "commission": 0.0, "transfer_fee": 0.0, "stamp_tax": 0.0, "net": 0.0}
    qty = int(shares / 100) * 100 or shares
    gross = qty * price
    c, min_c, tf_rate = cfg["commission_rate"], cfg["min_commission"], _tf_rate(code, cfg)
    comm = max(gross * c, min_c)
    transfer = gross * tf_rate
    stamp = gross * cfg["stamp_duty_rate"]
    return {"gross": gross, "commission": comm, "transfer_fee": transfer,
            "stamp_tax": stamp, "net": gross - comm - transfer - stamp}


def fee_config_json(real: dict, calc: dict, real_preset: str, calc_preset: str) -> str:
    """真实/回测双口径完整费率与净额落 fee_config JSON(表内 net 列=calc 口径)。"""
    return json.dumps({
        "real": {"preset": real_preset, "quote": FEE_PRESETS[real_preset], **real},
        "calc": {"preset": calc_preset, "quote": FEE_PRESETS[calc_preset], **calc},
    }, ensure_ascii=False, sort_keys=True)


def open_etf_ro(path: str | Path) -> sqlite3.Connection | None:
    """只读打开 etf_daily 库; 必须设 row_factory(etf_bar 用 dict(row), 缺了会 ValueError)。"""
    if not Path(path).exists():
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def etf_bar(con: sqlite3.Connection, code: str, date: str) -> dict | None:
    row = con.execute(
        "SELECT date, open, close, accum_nav, etf_name FROM etf_daily WHERE etf_code=? AND date=?",
        (code, date),
    ).fetchone()
    if row is None:
        return None
    return dict(row)


def s06_mode_for(s06_doc: dict | None, signal_date: str) -> dict:
    """按 signal_date 取 S06 当日 effective_mode(只用 <= signal_date 的行, 防前视)。"""
    if not s06_doc:
        return {"mode": None, "decision_date": None, "generated_at": None, "note": "s06_missing"}
    rows = [r for r in (s06_doc.get("daily") or []) if str(r.get("date")) <= signal_date]
    coverage_end = str(s06_doc.get("coverage_end") or "")
    if rows and signal_date <= coverage_end:
        r = max(rows, key=lambda x: str(x.get("date")))
        return {"mode": r.get("effective_mode"), "decision_date": r.get("decision_date"),
                "generated_at": s06_doc.get("generated_at"), "note": None}
    # 覆盖期外(信号日 > coverage_end, 如快照重生失败/延迟日)= 快照最新口径延续(#413 与前端/kelly_posrating
    # 同构: current.mode → 末行 effective_mode → off_base 兜底; 12-21 病灶=前端 a9 延续 vs 后端 new14 兜底两套口径)
    if coverage_end and signal_date > coverage_end:
        import kelly_posrating as kp
        _ok, _base, _reason = kp.S06Resolver(s06_doc).base_for_date(signal_date)
        if _ok and _base:
            note = ("s06_beyond_coverage_continuation"
                    if _base != (s06_doc.get("off_base") or "") else "s06_beyond_coverage_off_base_fallback")
            return {"mode": _base, "decision_date": None, "generated_at": s06_doc.get("generated_at"),
                    "note": note}
    # 无行/缺 coverage_end 等其余形态: 按快照 off_base 兜底过滤(kelly_posrating 同款降级契约), 如实记 note
    mode = s06_doc.get("off_base")
    return {"mode": mode, "decision_date": None, "generated_at": s06_doc.get("generated_at"),
            "note": "s06_beyond_coverage_off_base_fallback"}


def fade_keyset_hash(mode: str | None) -> str | None:
    try:
        import kelly_posrating as kp
        keys = kp.FADE_MODE_PRESETS.get(mode or "")
        if keys is None:
            return None
        return db.stable_id(*keys)
    except Exception:  # noqa: BLE001
        return None


def jsonl_log(log_dir: str | Path, date: str, payload: dict) -> None:
    d = Path(log_dir)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"sim_trade_run_{date}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": db.now_iso(), **payload}, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# 触发器日志(2026-11-30): DB 权威 + 按日 JSONL 镜像
# ---------------------------------------------------------------------------
STAGE_INTENDED = {"signal": "22:45", "buy_fill": "09:50", "sell_order": "14:55", "settle": "22:50"}
STAGE_ACTION_TIME = {"signal": None, "buy_fill": "09:30", "sell_order": "14:55", "settle": "15:00"}


def iso_at(business_date: str, hhmm: str) -> str:
    d = str(business_date)
    return f"{d[:4]}-{d[4:6]}-{d[6:]}T{hhmm}:00+08:00"


def _decision_snapshot(s) -> dict:
    """从 signal 行组装决策快照(执行侧只经 signal_id 间接关联, 这里把依据写进触发器行)。"""
    k_cap = s["k_cap"] if "k_cap" in s.keys() else 1
    k_rank = s["k_rank"] if "k_rank" in s.keys() else 1
    return {
        "mode": s["s06_effective_mode"] if "s06_effective_mode" in s.keys() else None,
        "decision_date": s["s06_decision_date"] if "s06_decision_date" in s.keys() else None,
        "k_cap": k_cap, "k_rank": k_rank,
        "universe_pass": s["universe_pass"] if "universe_pass" in s.keys() else None,
        "fade_pass": s["fade_pass"] if "fade_pass" in s.keys() else None,
        "plan_hash": s["plan_hash"] if "plan_hash" in s.keys() else None,
        "fade_keyset_hash": s["fade_keyset_hash"] if "fade_keyset_hash" in s.keys() else None,
        "plan_prev_close": s["plan_prev_close"] if "plan_prev_close" in s.keys() else None,
        "rule": f"A/K{k_cap or 1}/top{k_rank or 1}",
    }


def _position_snapshot(con: sqlite3.Connection) -> dict:
    row = con.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(buy_cost), 0) AS c FROM v_sim_trade_position"
        " WHERE buy_fill_id IS NOT NULL AND closed=0").fetchone()
    return {"open_positions": int(row[0] or 0), "open_cost": round(float(row[1] or 0), 2),
            "as_of": db.now_iso()}


def _etf_open_cap(args) -> float:
    """单 ETF 未平仓累计买入上限:``--etf-open-cap`` 覆盖,默认 ``ETF_OPEN_CAP``(2 万)。"""
    cap = getattr(args, "etf_open_cap", None)
    return float(cap) if cap else ETF_OPEN_CAP


def _duplicate_buy_blocker(con: sqlite3.Connection, etf_code: str, signal_id: str, date: str,
                           incoming_amount, cap: float = ETF_OPEN_CAP):
    """同 ETF 单标的上限守卫(2026-12-27 用户拍板方案 D「上限 2 万」,修订任务 #451)。

    规则:同一 ETF 未平仓累计买入金额 + 本笔金额 **> cap(默认 2 万 = 2 笔 × 1 万)才跳过**;
    持有 1 万时仍可再买 1 万(累计 2 万),第三笔起跳过。依据
    ``docs/kelly/analysis/same-etf-consecutive-signal-20261228.md``(实测:D 上限 2 万比
    「一律跳过」A 模式净利 +39,076 元 / G 模式 +33,451 元;比 B 少损失、单 ETF 暴露 20%)。
    实盘执行链 ``exec_risk.check_no_open_position`` 同口径(exec_risk.ETF_OPEN_CAP 同值);
    口径出处 docs/auto-trade/next-day-buy-prd-20260910.md「下单前置校验」。

    边界定义(写进注释+设计文档,评审对账用):
      · 只统计**已成交**的未平仓持仓(v_sim_trade_position.closed=0,buy_fill_id 非空);
        未买入的空 signal 行不是持仓,不计;
      · 金额口径 = 各未平仓持仓的委托买入金额之和(视图 `amount`;缺则成交 `gross`),
        **不含费用/滑点、不是市值**(2 笔 × 1 万 = 2 万整;含费/滑点会把第二笔误挡);
      · 已卖出(sell confirmed)的持仓 closed=1 不计;估值标记(price_kind='mark')不算卖出;
      · 其他信号尚未 settle 复核的 provisional 也按已买入计入(provisional = 09:50 已成交、
        待 22:50 复核;不排它,防 settle 延迟时上限漏计);
      · **排除本 signal 自己的持仓/成交**(同信号重跑走 confirmed 幂等或异价 supersede);
      · 不同 ETF 各自独立;#411 回填追补的 backfill signal 走同一守卫(自动同守);
      · 拦截与「是否存在其他未平仓持仓」解耦:零持仓 + 单笔金额 > cap 同样拦
        (held(0)+incoming > cap 即累计超上限;#458 复审 P1-1,与
        ``exec_risk.check_no_open_position`` 同式,不因 row 为空短路放行)。

    **调用约束**:只在 ``run_buy_fill`` confirmed 幂等检查之后、``run_settle`` 漏跑补写之前调用。

    返回 ``(blocking_signal_id, 说明文字, held_amount, cap, incoming)``;不挡返回 ``None``。
    """
    held = float(con.execute(
        "SELECT COALESCE(SUM(COALESCE(p.amount, f.gross, 0)), 0) AS held"
        " FROM v_sim_trade_position p JOIN sim_trade_fill f ON f.fill_id = p.buy_fill_id"
        " WHERE p.etf_code=? AND p.closed=0 AND p.buy_fill_id IS NOT NULL AND p.signal_id<>?",
        (etf_code, signal_id)).fetchone()["held"] or 0)
    incoming = float(incoming_amount or 0)
    # ① 累计买入 + 本笔超过单 ETF 上限(2 万)→ 跳过(上限内允许继续加仓)。
    #    拦截条件不依赖 row(row 仅用于排除本信号自己的持仓并给提示文案引用既有持仓信号):
    #    零持仓 + 单笔 > cap 也拦(#458 复审 P1-1,与 exec 侧同式,不因 row=None 短路放行)。
    row = con.execute(
        "SELECT signal_id, signal_date, buy_fill_date FROM v_sim_trade_position"
        " WHERE etf_code=? AND closed=0 AND buy_fill_id IS NOT NULL AND signal_id<>?"
        " ORDER BY buy_fill_date, signal_date LIMIT 1", (etf_code, signal_id)).fetchone()
    if held + incoming > float(cap) + 1e-9:
        held_note = (f"(信号日 {row['signal_date']} 起累计)" if row
                    else "(当前无其他未平仓持仓, 单笔即超上限)")
        return (row["signal_id"] if row else None,
                f"{etf_code} 未平仓累计买入 {held:.2f} 元 + 本笔 {incoming:.0f} 元 > 单 ETF "
                f"上限 {float(cap):.0f} 元{held_note}, 不再加仓",
                held, float(cap), incoming)
    # ② 当日已买(不同 signal)仍不重买:同日同标的多笔有效买入是 D1 硬闸门禁止形态,
    # 与上限规则相互独立(2026-12-27 调研:同日重复不是本问题来源,维持禁止)。
    row = con.execute(
        "SELECT s.signal_id, s.signal_date FROM v_sim_fill_effective f"
        " JOIN sim_trade_order o ON o.order_id=f.order_id"
        " JOIN v_sim_signal_effective s ON s.signal_id=o.signal_id"
        " WHERE f.side='buy' AND f.fill_date=? AND s.etf_code=? AND s.signal_id<>?"
        " ORDER BY s.signal_date LIMIT 1", (date, etf_code, signal_id)).fetchone()
    if row:
        return (row["signal_id"],
                f"{etf_code} 当日({date})已买入(信号日 {row['signal_date']}), 不重买",
                held, float(cap), incoming)
    return None


def make_trigger_emitter(con: sqlite3.Connection, stage: str, business_date: str, buffer: list,
                         executor: str = db.EXECUTOR_SIM):
    """返回 emit(triggered_at, **fields): 写一条触发器行; 新插入的行进 buffer 供 JSONL 镜像。

    fields 必带 action/status/reason/attempt_key; attempt_key 决定确定性 ID(幂等)。
    executor 进 trigger_id 与 executor 列 ⇒ mock(sim)/real 同信号互不覆盖。
    trace_id 由 (业务日, etf, side, order_id/signal_id) 确定性派生(批 7b):同一笔委托
    跨阶段/幂等重跑算出同一个 trace,与 broker IO 日志按 trace 串起来。settle 补跑历史
    执行日时可传 ``trace_date=<委托日>`` 让 trace 仍落在原委托上。
    """
    intended_at = iso_at(business_date, STAGE_INTENDED[stage])

    def emit(triggered_at: str, **fields):
        attempt = fields.pop("attempt_key")
        trace_date = fields.pop("trace_date", None)
        explicit_trace = fields.pop("trace_id", None)
        finished_at = db.now_iso()
        tid = db.trigger_id_for(stage=stage, business_date=business_date, action=fields["action"],
                                signal_id=fields.get("signal_id"), order_id=fields.get("order_id"),
                                attempt_key=attempt, executor=executor)
        trace_id = explicit_trace or db.trace_id_for(
            business_date=trace_date or business_date,
            etf_code=fields.get("etf_code"), side=fields.get("side"),
            seq=fields.get("order_id") or fields.get("signal_id"))
        inserted = db.record_trigger(con, trigger_id=tid, stage=stage,
                                     business_date=business_date, intended_at=intended_at,
                                     triggered_at=triggered_at, finished_at=finished_at,
                                     trace_id=trace_id, executor=executor, **fields)
        if inserted:
            buffer.append(con.execute("SELECT * FROM sim_trade_trigger WHERE trigger_id=?",
                                      (tid,)).fetchone())
        return tid, inserted

    return emit


def flush_trigger_jsonl(log_dir: str | Path, business_date: str, rows: list) -> int:
    """把本阶段新插入的触发器行追加到 data/logs/sim_trade_trigger_YYYYMMDD.jsonl。

    DB 已提交是权威; 镜像失败不阻断交易(调用方只打 stderr)。按 trigger_id 去重,
    保证「commit 后崩溃再重跑」不会写出重复行(DB 行数 == JSONL 行数)。
    """
    if not rows:
        return 0
    d = Path(log_dir)
    d.mkdir(parents=True, exist_ok=True)
    fp = d / f"sim_trade_trigger_{business_date}.jsonl"
    existing = set()
    if fp.exists():
        for line in fp.read_text(encoding="utf-8").splitlines():
            try:
                tid = json.loads(line).get("trigger_id")
            except ValueError:
                continue
            if tid:
                existing.add(tid)
    written = 0
    with open(fp, "a", encoding="utf-8") as f:
        for row in rows:
            rec = dict(row)
            if rec.get("trigger_id") in existing:
                continue
            for src, dst in (("decision_json", "decision"), ("snapshot_json", "snapshot")):
                raw = rec.pop(src, None)
                value = {}
                if raw:
                    try:
                        value = json.loads(raw)
                    except ValueError:
                        value = {"raw": raw}
                rec[dst] = value
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
            existing.add(rec["trigger_id"])
            written += 1
        f.flush()
        os.fsync(f.fileno())
    return written




def previous_trigger_id(con: sqlite3.Connection, *, order_id=None, signal_id=None,
                        action=None) -> str | None:
    """同 order(+可选 action)最近一条(状态机)触发器的 trigger_id(supersedes 链)。

    批 4b:排除 ``stage='reconcile'`` 的对账旁路行——对账是「事后核对」不是状态机推进,
    不能让 supersedes 链指到对账行(否则 settle 复核等会误把对账行当上一状态)。
    """
    if order_id:
        sql = ("SELECT trigger_id FROM sim_trade_trigger WHERE order_id=? AND stage != 'reconcile'"
               + (" AND action=?" if action else "")
               + " ORDER BY created_at DESC, trigger_id DESC LIMIT 1")
        params = (order_id, action) if action else (order_id,)
    elif signal_id:
        sql = ("SELECT trigger_id FROM sim_trade_trigger WHERE signal_id=? AND action='freeze_signal'"
               " ORDER BY created_at DESC, trigger_id DESC LIMIT 1")
        params = (signal_id,)
    else:
        return None
    row = con.execute(sql, params).fetchone()
    return row[0] if row else None


def _require_enabled(args) -> bool:
    if getattr(args, "force", False) or getattr(args, "dry_run", False):
        return True
    return os.environ.get("SIM_TRADE_ENABLED") == "1"


# dry-run 只读依赖的 schema 对象全集(= init_db 建的 5 表 + 4 视图; 4 个 stage 的
# dry-run 读路径全走它们)。缺任一 → 判「未初始化」。
DRYRUN_REQUIRED_SCHEMA_OBJECTS = (
    "sim_trade_signal", "sim_trade_order", "sim_trade_fill",
    "sim_trade_event", "sim_trade_trigger",
    "v_sim_fill_effective", "v_sim_signal_effective",
    "v_sim_signal_executor", "v_sim_trade_position",
)


def _open_db(args) -> sqlite3.Connection:
    # dry-run 字节级零写(2026-12-06, 同款收口见 nextday_reconcile.reconcile :505): 跳过
    # init_db——ensure_schema 每轮无条件 DROP/CREATE 4 视图 + ALTER 预检 + commit,
    # 只重写 DB 文件头字节(md5 必变, 业务数据 dump 全等)。dry-run 打不存在/未初始化
    # 的库 → exit 2 干净报错, 不静默建库(含不建 0 字节空文件)。写模式逐行不变。
    if args.dry_run:
        if not Path(str(args.db)).exists():
            print(f"FAIL: dry-run 不建库: {args.db} 不存在(请先用写模式初始化/执行)",
                  file=sys.stderr)
            raise SystemExit(2)
        con = db.connect(args.db)
        try:
            have = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        except sqlite3.Error as exc:
            con.close()
            print(f"FAIL: dry-run 打不开库 {args.db}: {exc}", file=sys.stderr)
            raise SystemExit(2)
        missing = [n for n in DRYRUN_REQUIRED_SCHEMA_OBJECTS if n not in have]
        if missing:
            con.close()
            print(f"FAIL: dry-run 不建 schema: {args.db} 未初始化(缺 {','.join(missing)}; "
                  f"请先用写模式初始化)", file=sys.stderr)
            raise SystemExit(2)
        return con
    return db.init_db(args.db)


# ---------------------------------------------------------------------------
# 阶段 1: signal(T 22:45)
# ---------------------------------------------------------------------------
def run_signal(args) -> dict:
    plan_doc = load_json(args.plan_json)
    plan_date = str(plan_doc.get("date") or "")
    if args.date and plan_date and args.date != plan_date:
        raise SystemExit(f"plan.json date={plan_date} 与 --date={args.date} 不符, 拒绝定格(防误触发)")
    signal_date = args.date or plan_date
    dates = load_trade_dates(args.trade_dates)
    s06_doc = load_json(args.s06_json) if Path(args.s06_json).exists() else None
    s06_sha = db.file_sha256(args.s06_json)
    mode_info = s06_mode_for(s06_doc, signal_date)
    fade_hash = fade_keyset_hash(mode_info["mode"])
    plan_items = plan_doc.get("plan") or []
    plan_file_sha = db.file_sha256(args.plan_json)

    con = _open_db(args)
    stats = {"stage": "signal", "date": signal_date, "rows": len(plan_items),
             "inserted": 0, "ignored": 0, "skipped": 0, "superseded": 0, "triggers": 0}
    trigger_buffer: list = []
    emit = make_trigger_emitter(con, "signal", signal_date, trigger_buffer,
                                executor=ledger_executor(args))
    etf_db = open_etf_ro(args.etf_db)
    try:
        for item in plan_items:
            t0 = db.now_iso()
            code = str(item.get("etf_code") or "")
            sig_date = str(item.get("signal_date") or signal_date)
            exec_date = str(item.get("buy_date") or "") or next_trading_day(dates, sig_date) or ""
            if not code or not exec_date:
                stats["skipped"] += 1
                if not args.dry_run:
                    _, ins = emit(t0, action="freeze_signal", status="rejected",
                                  reason="plan_item_invalid",
                                  attempt_key="plan_item_invalid:" + db.stable_id(
                                      json.dumps(item, ensure_ascii=False, sort_keys=True)),
                                  etf_code=code or None, etf_name=item.get("etf_name"), side="buy",
                                  action_time=iso_at(sig_date, STAGE_INTENDED["signal"]),
                                  signal_type=item.get("signal"),
                                  track_score=item.get("track_score"),
                                  note="计划项缺 etf_code 或买入日")
                    stats["triggers"] += int(ins)
                continue
            if args.truncate_to and (sig_date > args.truncate_to or exec_date > args.truncate_to):
                stats["skipped"] += 1
                if not args.dry_run:
                    _, ins = emit(t0, action="freeze_signal", status="skipped", reason="truncated",
                                  attempt_key=f"truncated:{sig_date}:{exec_date}:{code}",
                                  etf_code=code, etf_name=item.get("etf_name"), side="buy",
                                  action_time=iso_at(sig_date, STAGE_INTENDED["signal"]),
                                  signal_type=item.get("signal"),
                                  track_score=item.get("track_score"),
                                  note="--truncate-to 防前视截断(仅测试模式)")
                    stats["triggers"] += int(ins)
                continue
            if exec_date <= sig_date:
                raise SystemExit(f"防前视: exec_date({exec_date}) 必须晚于 signal_date({sig_date})")
            sell_due = nth_trading_day_after(dates, sig_date, 10) or ""
            if not sell_due:
                raise SystemExit(f"交易日历不足: 无法计算 {sig_date} 的 D+10 卖出日")
            bar = etf_bar(etf_db, code, sig_date) if etf_db else None
            plan_hash = db.stable_id("plan", sig_date, exec_date, code,
                                     item.get("signal"), item.get("track_score"),
                                     item.get("prev_close"), item.get("amount"))
            signal_id = db.stable_id("A", sig_date, exec_date, code, plan_hash)
            k_cap = int(item.get("k_cap") or 1)
            k_rank = int(item.get("k_rank") or 1)
            # 计划变更: 同一 exec_date 已存在不同 signal 行 → 新行 supersedes 最新旧行(不 UPDATE)。
            # K=1 保持旧行为(只按 exec_date,计划换标也要顶掉旧行);
            # K>1 时每一档(k_rank)独立成链,且同 etf_code 视为同一标的的更新 —— 两标的互不 supersede。
            if k_cap <= 1:
                prev = con.execute(
                    "SELECT signal_id FROM v_sim_signal_effective WHERE exec_date=? AND signal_id<>? "
                    "ORDER BY created_at DESC LIMIT 1", (exec_date, signal_id)).fetchone()
            else:
                # 同秒写入时 created_at 无 tie-break, 加 signal_id DESC 保证取哪条确定
                # (批 6 审查 F1: 生成器已按 etf_code 去重, 这里只消除重跑同秒的残留不确定)。
                prev = con.execute(
                    "SELECT signal_id FROM v_sim_signal_effective WHERE exec_date=? AND signal_id<>? "
                    "AND (etf_code=? OR k_rank=?) "
                    "ORDER BY created_at DESC, signal_id DESC LIMIT 1",
                    (exec_date, signal_id, code, k_rank)).fetchone()
            supersedes = prev[0] if prev else None
            row = {
                "signal_id": signal_id, "schema_version": db.SCHEMA_VERSION, "strategy": "A",
                "signal_date": sig_date, "exec_date": exec_date, "sell_due_date": sell_due,
                "index_id": str(item.get("index_id") or item.get("etf_code") or ""),
                "etf_code": code, "etf_name": item.get("etf_name"),
                "signal": item.get("signal"), "track_score": item.get("track_score"),
                "rating": item.get("rating"), "bk_ts": None, "track_tier": item.get("track_tier"),
                "late": int(item.get("late") or 0), "source": "log",
                "s06_effective_mode": mode_info["mode"],
                "s06_decision_date": mode_info["decision_date"],
                "s06_state_generated_at": mode_info["generated_at"],
                "s06_state_sha256": s06_sha,
                "fade_mode": "s06", "fade_keyset_hash": fade_hash,
                "universe_pass": 1, "fade_pass": 1, "k_cap": k_cap, "k_rank": k_rank,
                "amount": float(item.get("amount") or 10000),
                "plan_prev_close": item.get("prev_close"),
                "signal_accum_nav": (bar or {}).get("accum_nav"),
                "signal_close_raw": (bar or {}).get("close"),
                "plan_hash": plan_hash,
                "day_snapshot_hash": None,
                "frozen_at": db.now_iso(),
                "trigger_source": "nextday_plan.json",
                "supersedes_signal_id": supersedes,
                "revision": 1,
                "note": ";".join(x for x in [
                    mode_info["note"],
                    None if bar else "signal_bar_missing",
                ] if x) or None,
                "created_at": db.now_iso(),
            }
            if args.dry_run:
                stats["inserted"] += 1
                continue
            inserted = db.insert_or_ignore(con, "sim_trade_signal", row)
            if inserted:
                stats["inserted"] += 1
                stats["superseded"] += 1 if supersedes else 0
            else:
                stats["ignored"] += 1
            prev_trigger = previous_trigger_id(con, signal_id=supersedes) if supersedes else None
            decision = {
                "mode": mode_info["mode"], "decision_date": mode_info["decision_date"],
                "k_cap": k_cap, "k_rank": k_rank, "universe_pass": 1, "fade_pass": 1,
                "plan_hash": plan_hash, "fade_keyset_hash": fade_hash,
                "plan_prev_close": item.get("prev_close"),
                "rule": f"A/K{k_cap}/top{k_rank}",
            }
            # 批 7b:定格行的 trace 直接按「这笔委托」算(buy 单 ID 与 buy_fill/settle 同源),
            # 让 signal 决策 → buy 触发 → 券商 IO → 委托/成交 → 对账 一条 trace 串到底。
            # 入参口径必须与 buy_fill/settle 逐字一致(amount/prev_close 都按 REAL 取值),
            # 否则 hash 不同 → trace 断开(单测 test_full_chain_trace_joins_signal_broker_order_fill_reconcile
            # 里的 freeze/buy 同 trace 断言钉死)。
            prev_close_raw = item.get("prev_close")
            buy_order_id = order_id_for(ledger_executor(args), signal_id, "buy", "0930",
                                        float(item.get("amount") or 10000), "market",
                                        None if prev_close_raw is None else float(prev_close_raw))
            freeze_trace = db.trace_id_for(business_date=exec_date, etf_code=code, side="buy",
                                           seq=buy_order_id)
            _, trig_inserted = emit(
                t0, action="freeze_signal",
                status="submitted" if inserted else "skipped",
                reason="signal_frozen" if inserted else "duplicate_gen",
                attempt_key=plan_hash, trace_id=freeze_trace,
                signal_id=signal_id, etf_code=code,
                etf_name=item.get("etf_name"), side="buy",
                action_time=iso_at(sig_date, STAGE_INTENDED["signal"]),
                price_ref=item.get("prev_close"), price_kind="plan_prev_close",
                amount=float(item.get("amount") or 10000), signal_source="nextday_plan.json",
                signal_type=item.get("signal"), track_score=item.get("track_score"),
                decision=decision, snapshot=_position_snapshot(con),
                supersedes_trigger_id=prev_trigger,
                note=None if inserted else "同一信号重跑, 幂等忽略",
            )
            stats["triggers"] += int(trig_inserted)
        if not args.dry_run:
            db.record_event(con, "trigger_run", payload={"stage": "signal", **stats},
                            source="sim_trade_trigger")
            con.commit()
            try:
                flush_trigger_jsonl(args.log_dir, signal_date, trigger_buffer)
            except OSError as exc:
                print(f"trigger JSONL 镜像失败(DB 已提交): {exc}", file=sys.stderr)
    finally:
        if etf_db:
            etf_db.close()
        con.close()
    # dry-run 零写(2026-12-06, 同 DB 收口同款): 统计行不落任何日志文件(jsonl_log 连
    # 目录都不建); 需观测走 stdout(main 末尾 print(stats), dry-run/写模式同口径)。
    # 修前 dry-run 仍向 --log-dir append 一行 stage 统计 → 会混进 export_sim_trade
    # 的 runs 口径(该行无 dry_run 标记, 下游无法区分真实运行)。
    if not args.dry_run:
        jsonl_log(args.log_dir, signal_date, {"plan_file_sha256": plan_file_sha, **stats})
    return stats


# ---------------------------------------------------------------------------
# 价格源
# ---------------------------------------------------------------------------
def fetch_buy_open_prices(codes: list[str], expect_date: str) -> tuple[dict, list, dict]:
    """复用 signal_kelly_backtest._fetch_intraday_open_prices(懒 import, expect_date fail-closed)。"""
    from signal_kelly_backtest import _fetch_intraday_open_prices  # noqa: PLC0415
    return _fetch_intraday_open_prices(codes, expect_date=expect_date)


def _norm_quote_date(value) -> str | None:
    """东财「数据日期」归一为 YYYYMMDD; 无法解析返回 None(fail-closed)。"""
    s = str(value).strip()[:10].replace("-", "")
    return s if len(s) == 8 and s.isdigit() else None


def fetch_last_prices(codes: list[str], expect_date: str) -> dict:
    """14:55 实时最新价(东财 spot)。

    fail-closed(2026-11-21 F5): 必须能证明「这一行价格就是 expect_date 当天的」——
    缺「数据日期」列、日期解析失败、或日期 != expect_date 一律返回 {} 不写假价。
    """
    try:
        import warnings
        import akshare as ak
    except Exception:  # noqa: BLE001
        return {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            df = ak.fund_etf_spot_em()
        except Exception:  # noqa: BLE001
            return {}
    if df is None or getattr(df, "empty", True) or "代码" not in df.columns:
        return {}
    if "数据日期" not in df.columns:
        return {}  # 无日期列 ⇒ 无法证明是当日价 ⇒ fail-closed
    try:
        quote_dates = df["数据日期"].map(_norm_quote_date)
    except Exception:  # noqa: BLE001
        return {}
    df = df[quote_dates == expect_date]  # 逐行校验, 混日期源也不会串价
    if df is None or getattr(df, "empty", True):
        return {}
    out = {}
    for _, row in df[df["代码"].isin([str(c) for c in codes])].iterrows():
        try:
            px = float(row.get("最新价") or row.get("开盘价"))
        except (TypeError, ValueError):
            continue
        if px > 0:
            out[str(row["代码"])] = px
    return out


def _price_overrides(path: str | None) -> dict:
    if not path:
        return {}
    return {str(k): float(v) for k, v in load_json(path).items()}


# ---------------------------------------------------------------------------
# 成交口径(2026-12-05 仿真保真度):三模式契约见 exec_semantics.py, 撮合见 sim_fill_engine.py
# ---------------------------------------------------------------------------
def resolve_mode(args) -> str:
    """解析生效成交模式: --exec-mode > env SIM_EXEC_MODE > data/sim_exec_config.json > 默认 quote_at_action。"""
    return sem.resolve_exec_mode(cli_value=getattr(args, "exec_mode", None),
                                 env=dict(os.environ),
                                 data_dir=str(args.data_dir))


# 单根 5 分钟 bar 数/交易日(A 股全天 48 根); datalen 默认 60 只覆盖约 1.25 个交易日
BARS_PER_DAY = 48
# datalen 回看上限(39 个交易日 ≈ 2 个月; 必须保持 < 新浪接口 datalen>~1960 返 null 的
# 阈值——云上 2026-12-23 实测, 见 G1; 旧值 2160 跨过阈值 ⇒ 拉取恒失败)
BARS_DATALEN_CAP = BARS_PER_DAY * 39


def _now_compact() -> str:
    """运行机当前日期 YYYYMMDD(独立成函数便于测试冻结运行日, L51 防时敏)。"""
    return datetime.now().strftime("%Y%m%d")


def bars_datalen_for(trade_dates_path: str | Path | None, bar_date: str,
                      anchor_date: str | None = None) -> int:
    """按交易日距离算 HTTP bar 拉取窗口(2026-12-05 返修 F4; 2026-12-23 G1 锚定动作日)。

    datalen 表达「bar_date 到 anchor(真实拉取日)之间的 bar 数」,
    与交易日历总长脱钩: 日历补远期年份(如 2027 全年)后, 旧「日历末尾−bar_date」口径
    会让任何 bar 的 datalen 恒为 cap 2160, 而新浪 5 分钟线接口 datalen>~1960 返 null
    → RuntimeError 载荷异常(2026-12-23 159059 实测撞, 12-24 起 buy_fill 必 fill_failed)。
    span = [bar_date, anchor] 内交易日数(含两端): span<=1(当日)保持默认 60,
    更远按 48*(span+1) 扩, 上限 BARS_DATALEN_CAP。anchor 缺省=今天; anchor 为非
    交易日(周末补跑)归到 <=anchor 的最后交易日; anchor 早于 bar_date → 保守 60。
    ⚠️ anchor 语义是「真实 HTTP 拉取发生的日子」而非「业务动作日」: 补跑过去日期
    (--date=过去日)时拉取仍在今天发生, 窗口必须覆盖 [bar_date, 今天], 否则 datalen
    只覆盖最近 ~1.25 个交易日、回看不到 bar_date → bar 拉不到(降级 etf_daily 开盘价)。
    生产调用方(assemble_bars)负责传 anchor = max(--date, 今天), 见 #419。
    交易日表缺失/bar_date 不在表内 → 保守默认 60(不扩窗不报错, 由 fetch_errors 兜底;
    窗口够不到 bar_date 时 fetch 侧按 date 过滤为空列表, 同样走兜底, 不会串价)。
    """
    try:
        dates = load_trade_dates(trade_dates_path) if trade_dates_path else []
    except OSError:
        return 60
    if not dates or bar_date not in dates:
        return 60
    anchor = str(anchor_date or "").strip() or _now_compact()
    span = bisect.bisect_right(dates, anchor) - dates.index(bar_date)  # [bar_date, anchor] 内交易日数
    if span <= 1:
        return 60
    return min(BARS_PER_DAY * (span + 1), BARS_DATALEN_CAP)


def assemble_bars(args, codes: list[str], bar_date: str) -> tuple[dict, dict]:
    """bar 装配: --bars-json 注入优先, 否则新浪 5 分钟线 HTTP(生产)。

    返回 (bars, fetch_errors); fetch_errors 只描述 HTTP 失败(注入/无 codes 不算错)。
    拉取窗口按 bar_date 距 **真实拉取日** 的回看距离自适应
    (见 bars_datalen_for, F4+G1; 与交易日历总长脱钩)。

    anchor = max(--date, 今天): 正常当日 buy_fill/sell_order(--date=今天)取 60;
    补跑过去日期(--date=过去日)时真实 HTTP 拉取发生在今天, 必须扩窗覆盖
    [bar_date, 今天] —— 否则回看不到 bar_date, bar 拉不到只能降级开盘价兜底(#419)。
    """
    today = _now_compact()
    action_date = str(getattr(args, "date", None) or "").strip()
    anchor = max(action_date, today) if action_date else today
    errors: dict[str, str] = {}
    bars = engine.bars_for_codes(codes, bars_json_path=getattr(args, "bars_json", None),
                                  fetch_http=True, date=bar_date, fetch_errors=errors,
                                  datalen=bars_datalen_for(
                                      getattr(args, "trade_dates", None), bar_date,
                                      anchor_date=anchor))
    return bars, errors


def _latest_bar_snapshot(con, order_id: str, signal_id: str | None = None):
    """取该订单最近一条 bar_snapshot 事件的成交依据 bar(转 engine.Bar; 无/不可解析=None)。

    buy_fill/sell_order 成交时落的 bar 快照是 22:50 settle 独立复核的输入
    (不再用 etf_daily 开盘价自证, 见 exec_semantics 契约)。
    """
    if signal_id:
        row = con.execute(
            "SELECT payload FROM sim_trade_event WHERE event_type='bar_snapshot' AND order_id=? "
            "AND signal_id=? ORDER BY event_at DESC, created_at DESC LIMIT 1",
            (order_id, signal_id)).fetchone()
    else:
        row = con.execute(
            "SELECT payload FROM sim_trade_event WHERE event_type='bar_snapshot' AND order_id=? "
            "ORDER BY event_at DESC, created_at DESC LIMIT 1", (order_id,)).fetchone()
    if not row or not row["payload"]:
        return None
    try:
        payload = json.loads(row["payload"])
        bar = payload.get("bar")
    except (ValueError, TypeError):
        return None
    if not isinstance(bar, dict) or not bar.get("time"):
        return None
    try:
        return engine.Bar(time=bar["time"], open=float(bar["open"]), high=float(bar["high"]),
                          low=float(bar["low"]), close=float(bar["close"]),
                          volume=float(bar.get("volume") or 0),
                          interval=str(bar.get("interval") or "5min"))
    except (KeyError, TypeError, ValueError):
        return None


def _exec_fill_fields(mode: str, outcome=None, *, override_source: str | None = None) -> dict:
    """sim_trade_fill 成交口径 6 列(引擎结果直接带出; 无引擎结果=open_0930 旧链路)。"""
    if outcome is not None:
        return {
            "execution_mode": mode,
            "price_source": (override_source or outcome.price_source),
            "price_time": outcome.price_time,
            "bar_time": outcome.bar_time,
            "fill_rule": outcome.fill_rule,
            "feasibility_status": outcome.feasibility_status,
        }
    # open_0930 旧链路(可回切): 开盘价口径, 无 bar 核对
    return {
        "execution_mode": mode,
        "price_source": override_source or "spot_open",
        "price_time": "09:30",
        "bar_time": None,
        "fill_rule": "open_0930",
        "feasibility_status": sem.FEASIBILITY_UNVERIFIED_NO_BAR,
    }


# ---------------------------------------------------------------------------
# 执行器适配层(批 3b G8b):账本成交由 BrokerClient 回报驱动
# ---------------------------------------------------------------------------
EXECUTOR_CHOICES = ("mock", "real")


def executor_name(args) -> str:
    """CLI 执行器名: ``mock``(默认,确定性撮合)/``real``(真实客户端,未配置 fail-closed)。"""
    return str(getattr(args, "executor", "mock") or "mock").strip().lower()


def ledger_executor(args) -> str:
    """账本 executor 维度值: mock → ``sim``(与既有账本/导出 by_executor 同一语义),
    real → ``real``。CLI 的 mock 只是 sim 客户端的实现名。"""
    return "real" if executor_name(args) == "real" else db.EXECUTOR_SIM


def order_id_for(executor: str, *parts) -> str:
    """订单 ID: sim/mock 保持历史公式(与既有账本行/续跑对账兼容), real 加命名空间。

    两者命名空间不同 ⇒ 同一信号在 mock 与 real stub 下产生不同 order_id/fill_id,
    互不覆盖(批 3b G8b 验收)。
    """
    if executor == "real":
        return db.stable_id("real", *parts)
    return db.stable_id(*parts)


def build_executor_broker(args):
    """按 --executor 构建客户端(批 4b 起统一用 ComplianceBroker 包一层)。

    - real:未配置 → fail-closed(exit 2,不触网);构造后 **prepare + 账户读回核验 +
      报备信息核验**(缺一 exit 2),再包合规闸门(限速/撤单率/审计)。
    - mock:包一层 enforce=False 的合规代理(完全透传, 便于统一调用面)。
    """
    from exec_compliance import (  # noqa: PLC0415
        AuditLog, ComplianceBroker, ComplianceError, CompliancePolicy,
        require_filing,
    )
    name = executor_name(args)
    if name == "real":
        from broker.base import BrokerError, load_executor_settings  # noqa: PLC0415
        try:
            env = dict(os.environ)
            env["EXECUTOR"] = "real"  # CLI 显式要求 real;配置仍从环境读(缺项 fail-closed)
            settings = load_executor_settings(env)
        except BrokerError as exc:
            print(f"FAIL: EXECUTOR=real 未配置, fail-closed: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        try:
            require_filing(env, "real")
        except ComplianceError as exc:
            print(f"FAIL: real 报备信息缺失, fail-closed: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        from broker.easytrader_client import EasyTraderClient  # noqa: PLC0415
        client = EasyTraderClient(base_url=settings.broker_url or "",
                                  token=settings.broker_token or "",
                                  account_id=settings.broker_account,
                                  timeout=settings.broker_timeout)
        # 构造后必须 prepare(登录态/切账户读回核验);未就绪不下单(fail-closed)。
        try:
            diag = client.prepare()
        except BrokerError as exc:
            print(f"FAIL: real 客户端 prepare 未就绪, fail-closed: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        if settings.broker_account and not getattr(client, "_account_verified", False):
            print("FAIL: 配置了账户但 prepare 未读回核验(account_unverified), 拒绝执行",
                  file=sys.stderr)
            raise SystemExit(2)
        if isinstance(diag, dict) and diag.get("account_verified") is False \
                and settings.broker_account:
            print(f"FAIL: prepare 报告 account_verified=False: {diag}", file=sys.stderr)
            raise SystemExit(2)
        policy = CompliancePolicy(
            state_path=os.environ.get("EXEC_COMPLIANCE_STATE", "data/exec_compliance_state.json"),
            business_date=args.date)
        audit = AuditLog(Path(args.log_dir) / f"exec_audit_{args.date}.jsonl",
                         business_date=args.date, executor="real")
        sink = lambda trip: _alert(args, "compliance_stop",  # noqa: E731
                                   detail=f"撤单率 {trip.get('rate')} 超限, 停止买入, 需人工 reset")
        return ComplianceBroker(client, policy=policy, audit=audit, enforce=True,
                                alert_sink=sink)
    from broker.mock_client import MockBroker  # noqa: PLC0415
    state_path = getattr(args, "mock_state", None) or str(Path(str(args.db) + ".mock_broker.json"))
    mock = MockBroker(scenario=getattr(args, "scenario", "low_open") or "low_open",
                      date=args.date, state_path=state_path)
    return ComplianceBroker(mock, enforce=False)


def _apply_price_overrides(broker, prices: dict) -> None:
    """把触发器实抓到的当日价同步为 mock 撮合价(只影响 mock;real 客户端无此属性)。"""
    if broker is None:
        return
    overrides = getattr(broker, "price_overrides", None)
    if isinstance(overrides, dict):
        overrides.update({str(k): float(v) for k, v in prices.items() if v})


def _alert(args, kind: str, *, etf: str | None = None, detail: str = "") -> dict:
    """执行告警(默认关闭真实通知;--notify-dry-run 打桩输出,EXEC_ALERTS_ENABLED=1 才真发)。"""
    return exec_alerts.send_event(kind, date=args.date, etf=etf, detail=detail,
                                  dry_run=bool(getattr(args, "notify_dry_run", False)))


def client_order_id_for(args, order_id: str, price: float | None) -> str:
    """下单幂等键: real 保持稳定(防真实券商重复下单); mock 把价格并入键。

    mock 并入价格是为了保留账本「同日异价重跑 → 新 provisional 取代旧 provisional」语义
    (F4): 价格变了 = 一次新的模拟撮合; 同价重跑仍同键 → mock 幂等返回同一笔,不重复成交。
    """
    if executor_name(args) == "real":
        return f"real-{order_id}"
    try:
        px = f"{float(price):.4f}" if price else "none"
    except (TypeError, ValueError):
        px = "none"
    return f"mock-{order_id}-{px}"


def _result_payload(result) -> str:
    return json.dumps({
        "status": getattr(result, "status", None),
        "broker_order_id": getattr(result, "broker_order_id", None),
        "entrust_no": getattr(result, "entrust_no", None),
        "filled_amount": getattr(result, "filled_amount", None),
        "filled_price": getattr(result, "filled_price", None),
        "client_status": getattr(result, "client_status", None),
        "reject_reason": getattr(result, "reject_reason", None),
        "message": getattr(result, "message", None),
    }, ensure_ascii=False, sort_keys=True)


def _catchup_backfilled_buys(con: sqlite3.Connection, args, date: str,
                             dates: list[str]) -> dict:
    """晚到信号追补(#411,2026-12-25 用户拍板):把 auto_trade_steps 里回填的买入行(backfilled=true)
    在**下一个动作时点**(本次 buy_fill 的业务日 date)**补执行**成一条 source=backfill 的 signal。

    设计要点(L65 铁律 + 用户裁定「回填行次日执行、不追溯历史价」):
      · **非交易日空跑**:date 不在交易日历(工作日节假日,timer 是 Mon..Fri 不认节假日)⇒ 不追补。
        否则会在非交易日插入 exec_date=非交易日的 append-only 行、且幂等层会让下一个真实交易日
        不再补(语义被静默作废),非交易日又无 bar → unfillable 失败链静默。B=前一交易日的行在
        下一个真实交易日仍在窗内, 追补照常。
      · 只补「窗内」行:原 buy_date B ∈ {date, 前一交易日}。已过 1 个以上动作窗口 ⇒ 不补
        (记 backfill_catchup_skipped 事件, 见 [回填链] 告警), 避免无限追历史。
      · 补执行 signal 的 exec_date = date(动作日 D), signal_date = prev_trading_day(B)(原信号日,
        严格 <exec_date 防前视), backfill_orig_date = B(原 buy_date, 供对账按 B 日匹配);
        成交价仍走既有 quote_at_action 引擎(不新增价格口径), 缺 bar/区间外=unfillable 不成交。
      · 幂等:账本已有该 code 在 exec_date==B(原计划本就有)或在 exec_date==date(当日计划已买)的
        非追补 signal, 或已有 backfill_orig_date==B 的追补 signal ⇒ 不重复补。
    已知边界(不处理, 交对账观测):①同一 B/etf 若同时被信号阶段 supersede 交叠, 以追补行独立入账,
    不参与 supersede 链;②同 B 多标的混组时, 部分已补/部分超窗, 对账按 code 逐个判(已补 code 消警,
    超窗 code 仍报 [回填链]), 不整组吞。
    只建 signal;订单/成交由 run_buy_fill 正常循环(引擎/失败事件/bar 快照)统一处理。
    """
    stats = {"catchup_inserted": 0, "catchup_skipped_window": 0, "catchup_already": 0}
    if not dates or date not in dates:  # 非交易日空跑(见上「非交易日空跑」)
        return stats
    steps_path = Path(str(args.data_dir)) / "auto_trade_steps.json"
    if not steps_path.is_file():
        return stats
    try:
        doc = load_json(steps_path)
    except (OSError, ValueError):
        return stats
    steps = doc.get("steps") if isinstance(doc, dict) else None
    if not isinstance(steps, list):
        return stats
    # 回填买入行按 (原 buy_date B, etf_code) 去重, 取最早档(seq 最小)作代表。
    cand: dict[tuple[str, str], dict] = {}
    for st in steps:
        # per-row 容错: 脏行(非数字 seq 等)跳过 + 记 stderr, 不让单行炸掉整个 buy_fill。
        try:
            if not isinstance(st, dict):
                continue
            if str(st.get("action") or "") != "buy" or not st.get("backfilled"):
                continue
            b = str(st.get("date") or "").strip()
            code = str(st.get("etf_code") or "").strip()
            if not b or not code:
                continue
            seq = int(st.get("seq") or 99)
            key = (b, code)
            prev = cand.get(key)
            if prev is None or seq < prev["_seq"]:
                st = dict(st)
                st["_seq"] = seq
                cand[key] = st
        except (ValueError, TypeError) as exc:
            print(f"回填追补跳过脏行(seq 非法): {exc}; row={st!r}", file=sys.stderr)
    if not cand:
        return stats
    in_window_day = prev_trading_day(dates, date)
    etf_db = open_etf_ro(args.etf_db)
    try:
        for (b, code), st in sorted(cand.items()):
            # 幂等 1: 原计划本就有(B 日有效 signal)
            if con.execute(
                    "SELECT 1 FROM sim_trade_signal WHERE etf_code=? AND exec_date=? LIMIT 1",
                    (code, b)).fetchone():
                stats["catchup_already"] += 1
                continue
            # 幂等 2: 当日计划已买同一标的(非追补)
            if con.execute(
                    "SELECT 1 FROM sim_trade_signal WHERE etf_code=? AND exec_date=? "
                    "AND COALESCE(source,'')<>'backfill' LIMIT 1", (code, date)).fetchone():
                stats["catchup_already"] += 1
                continue
            # 幂等 3: 已有针对该 (B, code) 的追补 signal
            if con.execute(
                    "SELECT 1 FROM sim_trade_signal WHERE etf_code=? AND backfill_orig_date=? "
                    "AND source='backfill' LIMIT 1", (code, b)).fetchone():
                stats["catchup_already"] += 1
                continue
            # 幂等 4(#451, 2026-12-27): 同 exec_date(=date) 同 code 已有任何 source 的 signal
            # (含本次循环早先为同标的另一回填日 B 建的 backfill signal)⇒ 不再插入。根治点:
            # 若步骤文件同标的在 {today, 前一交易日} 各有一回填行,两条会算出同一 exec_date=date,
            # 造成 D2(同 exec_date 同 ETF 多条有效 signal)违反 → 发布闸门 FAIL。此处单点挡掉。
            if con.execute(
                    "SELECT 1 FROM sim_trade_signal WHERE etf_code=? AND exec_date=? LIMIT 1",
                    (code, date)).fetchone():
                stats["catchup_already"] += 1
                continue
            # 窗口判定: B==今天 或 B==前一交易日 才补, 否则超窗不补(记一次事件)
            if b != date and b != in_window_day:
                note = f"backfill_catchup_skipped:{b}:{code}"
                if not con.execute(
                        "SELECT 1 FROM sim_trade_event WHERE event_type='backfill_catchup_skipped' "
                        "AND note=? LIMIT 1", (note,)).fetchone():
                    db.record_event(
                        con, "backfill_catchup_skipped",
                        payload={"orig_date": b, "exec_date": date, "etf_code": code,
                                 "reason": "out_of_window",
                                 "note": "超窗未补(超过 1 个动作窗口), 见 [回填链] 告警"},
                        source="sim_trade_trigger", note=note)
                    stats["catchup_skipped_window"] += 1
                continue
            # 原信号日 = buy_date 的前一交易日(回填行 date==buy_date, 生成器按 Tb=prev(buy_date)
            # 重演)。signal_date 必须用它而非 buy_date: 严格满足防前视 signal_date<exec_date,
            # 且 accum/close 参照取自原信号日 bar(与 run_signal 同口径)。
            sig_b = prev_trading_day(dates, b)
            if not sig_b or sig_b >= date:
                stats["catchup_skipped_window"] += 1
                continue
            sell_due = nth_trading_day_after(dates, sig_b, 10) or ""
            bar = etf_bar(etf_db, code, sig_b) if etf_db else None
            amount = float(st.get("amount") or 10000)
            # plan_prev_close 供 buy_fill 复算 qty_plan(amount/prev_close); 取回填行挂单价,
            # 缺则用 shares_planned 反推, 二者都与原 shares_planned 同口径(整手)。
            op = st.get("order_price")
            shares = st.get("shares_planned")
            if op:
                prev_close = float(op)
            elif shares:
                prev_close = amount / float(shares)
            else:
                prev_close = None
            plan_hash = db.stable_id("backfill", b, code, st.get("signal") or "", round(amount, 6))
            signal_id = db.stable_id("A", sig_b, date, code, plan_hash)
            row = {
                "signal_id": signal_id, "schema_version": db.SCHEMA_VERSION, "strategy": "A",
                "signal_date": sig_b, "exec_date": date, "sell_due_date": sell_due,
                "index_id": code, "etf_code": code, "etf_name": st.get("etf_name"),
                "signal": st.get("signal"), "track_score": st.get("track_score"),
                "source": "backfill", "trigger_source": "backfill_catchup",
                "backfill_orig_date": b, "k_cap": 1, "k_rank": 1,
                "amount": amount, "plan_prev_close": prev_close,
                "signal_accum_nav": (bar or {}).get("accum_nav"),
                "signal_close_raw": (bar or {}).get("close"),
                "plan_hash": plan_hash, "frozen_at": db.now_iso(), "revision": 1,
                "note": (f"回填链追补(#411): 原 buy_date={b} 回填行, 于动作时点 {date} "
                         f"09:50 按可成交价补执行(不追溯历史价)"),
                "created_at": db.now_iso(),
            }
            if db.insert_or_ignore(con, "sim_trade_signal", row):
                db.record_event(
                    con, "backfill_catchup", signal_id=signal_id,
                    payload={"orig_date": b, "exec_date": date, "etf_code": code,
                             "source": "backfill", "note": "回填链追补 signal 建立"},
                    source="sim_trade_trigger")
                stats["catchup_inserted"] += 1
    finally:
        if etf_db:
            etf_db.close()
    return stats


# ---------------------------------------------------------------------------
# 阶段 2: buy_fill(T+1 09:50)
# ---------------------------------------------------------------------------
def run_buy_fill(args) -> dict:
    date = args.date
    con = _open_db(args)
    stats = {"stage": "buy_fill", "date": date, "signals": 0, "orders": 0,
             "fills": 0, "fill_failed": 0, "confirmed_existing": 0, "skipped": 0,
             "superseded": 0, "triggers": 0, "alerts": [], "duplicate_skipped": 0,
             "catchup_inserted": 0, "catchup_skipped_window": 0, "catchup_already": 0}
    trigger_buffer: list = []
    emit = make_trigger_emitter(con, "buy_fill", date, trigger_buffer,
                                executor=ledger_executor(args))
    # --dry-run 零副作用:不构建客户端(构建 MockBroker 会落状态文件),只算不写。
    broker = None if args.dry_run else build_executor_broker(args)
    # 晚到信号追补(#411): 读 signals 前先把回填买入行补执行成今日 signal(dry-run 零写不补)。
    if not args.dry_run:
        try:
            dates = load_trade_dates(args.trade_dates)
        except OSError as exc:
            print(f"回填追补跳过(交易日历读取失败: {exc})", file=sys.stderr)
            dates = []
        if dates:
            for k, v in _catchup_backfilled_buys(con, args, date, dates).items():
                stats[k] += v
    signals = con.execute(
        "SELECT * FROM v_sim_signal_effective WHERE exec_date=? AND signal_date<?", (date, date)).fetchall()
    stats["signals"] = len(signals)
    prices = _price_overrides(args.prices_json)
    mode = resolve_mode(args)
    stats["exec_mode"] = mode
    fetch_error = None
    bars: dict = {}
    bar_fetch_errors: dict = {}
    # quote_at_action 不需要开盘价(成交价=09:50 bar 可成交价); open/limit 需要 day_open。
    need_day_open = mode != sem.MODE_QUOTE_AT_ACTION
    try:
        if signals:
            if not prices and need_day_open:
                codes = sorted({s["etf_code"] for s in signals})
                try:
                    out, _zv, _meta = fetch_buy_open_prices(codes, expect_date=date)
                    prices.update(out or {})
                except Exception as e:  # noqa: BLE001
                    fetch_error = f"{type(e).__name__}: {e}"
                    db.record_event(con, "fill_failed", signal_id=None,
                                    payload={"stage": "buy_fill", "date": date, "reason": "fetch_error",
                                             "error": fetch_error},
                                    source="sim_trade_trigger")
            if mode != sem.MODE_OPEN_0930 and not args.dry_run:
                codes = sorted({s["etf_code"] for s in signals})
                bars, bar_fetch_errors = assemble_bars(args, codes, date)
                if bar_fetch_errors:
                    stats["bar_fetch_errors"] = len(bar_fetch_errors)
        if mode == sem.MODE_OPEN_0930:
            # open_0930 旧链路(可回切): 开盘价直接锚定 mock 撮合。
            _apply_price_overrides(broker, prices)
        # quote/limit: 循环内按撮合引擎结果价锚定(引擎价与开盘价可能不同)。
        for s in signals:
            t0 = db.now_iso()
            code = s["etf_code"]
            order_id = order_id_for(ledger_executor(args), s["signal_id"], "buy", "0930",
                                    s["amount"], "market", s["plan_prev_close"])
            confirmed = con.execute(
                "SELECT f.fill_id FROM sim_trade_order o JOIN sim_trade_fill f ON f.order_id=o.order_id "
                "WHERE o.signal_id=? AND o.side='buy' AND f.status='confirmed' LIMIT 1",
                (s["signal_id"],)).fetchone()
            if confirmed:
                stats["confirmed_existing"] += 1
                # 非「产生成交」的跳过行不写 fill_id:否则 trigger.fill_id 会指向另一条触发器
                # 产生的成交,双向闸门判「fill.trigger_id ≠ 本条 trigger_id」而 FAIL(append-only 坏行不可改)。
                _, ins = emit(t0, action="buy", status="skipped", reason="already_confirmed",
                              attempt_key=confirmed[0], signal_id=s["signal_id"], order_id=order_id,
                              fill_id=None,
                              etf_code=code, etf_name=s["etf_name"], side="buy",
                              action_time=iso_at(date, STAGE_ACTION_TIME["buy_fill"]),
                              qty=s["amount"] and float(int((s["amount"] or 10000) / (s["plan_prev_close"] or 1) / 100) * 100),
                              amount=s["amount"], signal_source=s["trigger_source"],
                              signal_type=s["signal"], track_score=s["track_score"],
                              decision=_decision_snapshot(s), snapshot=_position_snapshot(con),
                              note=f"已有 confirmed 买入成交({confirmed[0]}) , 重跑跳过")
                stats["triggers"] += int(ins)
                continue
            # 2026-12-27 用户拍板(方案 D「同 ETF 累计上限 2 万」,修订 #451):同一 ETF 未平仓
            # 累计买入 + 本笔 > 2 万才不再买入,持有 1 万时允许再买 1 万;当日已买仍不重买。
            # 必须排在上面 confirmed 幂等检查之后,且排除本 signal 自己的持仓(同信号重跑仍走
            # 上方幂等或下方异价 supersede,不被误判成重复建仓)。#411 回填追补建的 backfill
            # signal 也进本循环,自动同守。历史已成交的两笔按事实保留,不追改。
            blocker = _duplicate_buy_blocker(con, code, s["signal_id"], date,
                                             s["amount"] or 10000, cap=_etf_open_cap(args))
            if blocker:
                stats["duplicate_skipped"] += 1
                if not args.dry_run:
                    db.record_event(
                        con, "buy_skipped_duplicate_position", signal_id=s["signal_id"],
                        payload={"stage": "buy_fill", "date": date, "etf_code": code,
                                 "blocked_by_signal_id": blocker[0],
                                 "held_amount": round(blocker[2], 2), "cap": round(blocker[3], 2),
                                 "incoming": round(blocker[4], 2),
                                 "reason": "duplicate_position", "detail": blocker[1]},
                        source="sim_trade_trigger")
                    # 不建 order、不带 order_id:本信号从未下单,触发器引用完整性只允许能解析的
                    # order_id(空 = 允许);attempt_key 用 signal_id 确定性派生,重跑幂等。
                    _, ins = emit(t0, action="buy", status="skipped", reason="duplicate_position",
                                  attempt_key=f"duplicate_position:{date}:{code}:{s['signal_id']}",
                                  signal_id=s["signal_id"], etf_code=code, etf_name=s["etf_name"],
                                  side="buy",
                                  action_time=iso_at(date, STAGE_ACTION_TIME["buy_fill"]),
                                  qty=float(int((s["amount"] or 10000)
                                                / (s["plan_prev_close"] or 1) / 100) * 100),
                                  amount=s["amount"], signal_source=s["trigger_source"],
                                  signal_type=s["signal"], track_score=s["track_score"],
                                  decision=_decision_snapshot(s), snapshot=_position_snapshot(con),
                                  note=blocker[1])
                    stats["triggers"] += int(ins)
                continue
            if args.dry_run:
                stats["orders"] += 1
                continue
            # --- 成交口径分派(2026-12-05 仿真保真度, 契约见 exec_semantics.py)---
            # open_0930(旧链路, 可回切): px=当日开盘价(注入或实抓)。
            # quote_at_action: 撮合引擎取 09:50 时点可成交价(B1: bar close); 无 bar 时
            #   仅接受 --prices-json 显式注入价(标 unverified_no_bar), 绝不拿开盘价冒充。
            # limit_open_fallback_1455: 引擎按已回落 bar 判定; 未回落=submitted 挂单在途。
            px = prices.get(code) if mode == sem.MODE_OPEN_0930 else None
            engine_out = None
            engine_reason = None
            if mode != sem.MODE_OPEN_0930:
                qty_plan = float(int((s["amount"] or 10000) / (s["plan_prev_close"] or 1) / 100) * 100)
                bar_source = "bars_json" if getattr(args, "bars_json", None) else "sina_5m_bar"
                intent = engine.FillIntent(
                    order_id=order_id, side="buy", etf_code=code, qty=int(qty_plan),
                    action_time="09:50", mode=mode, prev_close=s["plan_prev_close"],
                    fill_on_submit=bool(getattr(args, "fill_on_submit", False)),
                    max_volume_ratio=getattr(args, "max_volume_ratio", None))
                if mode == sem.MODE_QUOTE_AT_ACTION:
                    engine_out = engine.simulate_quote_at_action(
                        intent, bars.get(code, []), price_override=prices.get(code),
                        bar_source=bar_source)
                else:  # limit_open_fallback_1455
                    engine_out = engine.simulate_limit_open_fallback_1455(
                        intent, bars.get(code, []), day_open=prices.get(code),
                        bar_source=bar_source)
                if engine_out.filled:
                    px = engine_out.price
                    # 引擎价锚定 mock 撮合(账户层); 引擎已按真实 bar 判定可行性。
                    _apply_price_overrides(broker, {code: px})
                engine_reason = engine_out.status
            qty_plan = float(int((s["amount"] or 10000) / (s["plan_prev_close"] or 1) / 100) * 100)
            base_order = {
                "order_id": order_id, "signal_id": s["signal_id"], "strategy": "A",
                "side": "buy", "action": "open", "etf_code": code, "etf_name": s["etf_name"],
                "qty_plan": qty_plan,
                "qty_unit": "share", "amount": s["amount"], "price_type": "market",
                "limit_price": None, "intended_at": "09:30", "triggered_at": db.now_iso(),
                "trigger_source": "sim_trade_trigger.buy_fill", "broker_account": None,
                "broker_order_id": None, "request_payload": None, "response_payload": None,
                "initial_status": "submitted", "created_at": db.now_iso(),
            }
            if engine_out is not None and engine_reason == "submitted":
                # limit_open_fallback_1455(仅回落成交子假设): 09:50 时点已回落 bar 未见触及限价,
                # 挂单在途——建限价委托(submitted), 不写成交; 22:50 settle 用全天 bar 重放判定
                # (回落成交 / 14:55 兜底), 见 run_settle 阶段 1a。
                limit_order = dict(base_order)
                limit_order["price_type"] = "limit"
                limit_order["limit_price"] = prices.get(code)
                if db.insert_or_ignore(con, "sim_trade_order", limit_order):
                    stats["orders"] += 1
                db.record_event(con, "limit_pending", order_id=order_id, signal_id=s["signal_id"],
                                payload={"stage": "buy_fill", "date": date, "mode": mode,
                                         "limit_price": prices.get(code), "etf_code": code},
                                source="sim_trade_trigger")
                _, ins = emit(t0, action="buy", status="submitted",
                              reason="limit_pending_pullback",
                              attempt_key=f"limit_pending:{date}:{code}",
                              signal_id=s["signal_id"], order_id=order_id, etf_code=code,
                              etf_name=s["etf_name"], side="buy",
                              action_time=iso_at(date, STAGE_ACTION_TIME["buy_fill"]),
                              qty=qty_plan, amount=s["amount"], price_ref=prices.get(code),
                              price_kind="intraday",
                              signal_source=s["trigger_source"], signal_type=s["signal"],
                              track_score=s["track_score"], decision=_decision_snapshot(s),
                              snapshot=_position_snapshot(con),
                              note="限价单在途(截至 09:50 已回落 bar 未触及限价); "
                                   "22:50 settle 全天 bar 重放判定")
                stats["triggers"] += int(ins)
                continue
            if not px or px <= 0:
                reason_code = (f"engine_{engine_reason}" if engine_reason
                               else ("fetch_error" if fetch_error else "no_price"))
                if db.insert_or_ignore(con, "sim_trade_order", base_order):
                    stats["orders"] += 1
                db.record_event(con, "fill_failed", order_id=order_id, signal_id=s["signal_id"],
                                payload={"stage": "buy_fill", "date": date,
                                         "reason": reason_code,
                                         "expect_date": date, "etf_code": code},
                                source="sim_trade_trigger")
                _, ins = emit(t0, action="buy", status="error",
                              reason=reason_code,
                              attempt_key=f"{reason_code}:{date}:{code}",
                              signal_id=s["signal_id"], order_id=order_id, etf_code=code,
                              etf_name=s["etf_name"], side="buy",
                              action_time=iso_at(date, STAGE_ACTION_TIME["buy_fill"]),
                              qty=qty_plan, amount=s["amount"],
                              error_detail=(fetch_error or engine_reason
                                            or "expect_date 当日价缺失"),
                              signal_source=s["trigger_source"], signal_type=s["signal"],
                              track_score=s["track_score"], decision=_decision_snapshot(s),
                              snapshot=_position_snapshot(con),
                              note=(f"09:50 无可成交价(engine={engine_reason})"
                                    if engine_reason
                                    else "09:50 实时开盘价取不到; 等 22:50 settle 用 etf_daily 补写"))
                stats["triggers"] += int(ins)
                stats["alerts"].append(_alert(
                    args, "price_unavailable", etf=code,
                    detail=f"buy_fill 09:50 可成交价缺失 expect_date={date}"
                           f" reason={reason_code}"
                           + (f"; fetch_error={fetch_error}" if fetch_error else "")))
                stats["fill_failed"] += 1
                continue
            # G8b: 下单走 BrokerClient,成交由客户端回报驱动(价格/份额/状态不再由触发器自造)。
            ordered_qty = int(real_buy(s["amount"] or 10000, float(px), code,
                                       FEE_PRESETS[REAL_FEE_PRESET])["shares"])
            result = None
            client_error = None
            if ordered_qty > 0:
                coid = client_order_id_for(args, order_id, px)
                try:
                    # 批 7b:下单调用绑定本笔委托 trace(IO 日志/触发器行同一 trace_id)。
                    with io_log.broker_trace(db.trace_id_for(
                            business_date=date, etf_code=code, side="buy", seq=order_id),
                            correlation_id=coid):
                        result = broker.market_buy(code, ordered_qty, client_order_id=coid)
                except Exception as exc:  # noqa: BLE001 (BrokerError/传输错误都落到本单失败)
                    client_error = f"{type(exc).__name__}: {exc}"
            if result is None:
                base_order["response_payload"] = json.dumps({"error": client_error},
                                                            ensure_ascii=False)
                if db.insert_or_ignore(con, "sim_trade_order", base_order):
                    stats["orders"] += 1
                db.record_event(con, "fill_failed", order_id=order_id, signal_id=s["signal_id"],
                                payload={"stage": "buy_fill", "date": date,
                                         "reason": "broker_error", "error": client_error},
                                source="sim_trade_trigger")
                _, ins = emit(t0, action="buy", status="error", reason="broker_error",
                              attempt_key=f"broker_error:{date}:{code}",
                              signal_id=s["signal_id"], order_id=order_id, etf_code=code,
                              etf_name=s["etf_name"], side="buy",
                              action_time=iso_at(date, STAGE_ACTION_TIME["buy_fill"]),
                              qty=qty_plan, amount=s["amount"], error_detail=client_error,
                              signal_source=s["trigger_source"], signal_type=s["signal"],
                              track_score=s["track_score"], decision=_decision_snapshot(s),
                              snapshot=_position_snapshot(con),
                              note="客户端下单异常; 等 22:50 settle 第二来源复核")
                stats["triggers"] += int(ins)
                stats["alerts"].append(_alert(
                    args, "order_failed", etf=code,
                    detail=f"buy_fill 客户端下单异常: {client_error}"))
                stats["fill_failed"] += 1
                continue
            order_status = str(getattr(result, "status", "") or "")
            broker_order_id = (getattr(result, "broker_order_id", None)
                               or getattr(result, "entrust_no", None))
            base_order.update({
                "broker_account": getattr(result, "broker_account", None),
                "broker_order_id": broker_order_id,
                "request_payload": json.dumps({
                    "executor": executor_name(args), "action": "market_buy",
                    "amount": ordered_qty, "price_ref": px,
                    "client_order_id": client_order_id_for(args, order_id, px)},
                    ensure_ascii=False, sort_keys=True),
                "response_payload": _result_payload(result),
                "initial_status": order_status or "submitted",
            })
            if db.insert_or_ignore(con, "sim_trade_order", base_order):
                stats["orders"] += 1
            filled_amount = int(getattr(result, "filled_amount", 0) or 0)
            if order_status == "rejected" or order_status not in ("filled", "partial") \
                    or filled_amount <= 0:
                is_rejected = order_status == "rejected"
                detail = (getattr(result, "reject_reason", None)
                          or getattr(result, "message", "") or order_status or "unknown")
                db.record_event(con, "fill_failed", order_id=order_id, signal_id=s["signal_id"],
                                payload={"stage": "buy_fill", "date": date,
                                         "reason": "broker_rejected" if is_rejected else "broker_unfilled",
                                         "client_status": order_status,
                                         "broker_order_id": broker_order_id},
                                source="sim_trade_trigger")
                _, ins = emit(t0, action="buy",
                              status="rejected" if is_rejected else "error",
                              reason="broker_rejected" if is_rejected else "broker_unfilled",
                              attempt_key=f"broker_{order_status or 'unknown'}:{date}:{code}",
                              signal_id=s["signal_id"], order_id=order_id, etf_code=code,
                              etf_name=s["etf_name"], side="buy",
                              action_time=iso_at(date, STAGE_ACTION_TIME["buy_fill"]),
                              qty=qty_plan, amount=s["amount"], error_detail=str(detail),
                              executor_order_id=broker_order_id,
                              client_status=getattr(result, "client_status", None),
                              signal_source=s["trigger_source"], signal_type=s["signal"],
                              track_score=s["track_score"], decision=_decision_snapshot(s),
                              snapshot=_position_snapshot(con),
                              note="客户端未成交/拒单; 等 22:50 settle 第二来源复核"
                              if not is_rejected else "客户端拒单; 不写成交")
                stats["triggers"] += int(ins)
                stats["alerts"].append(_alert(
                    args, "order_failed", etf=code,
                    detail=f"buy_fill 客户端{'拒单' if is_rejected else '未成交'}: "
                           f"status={order_status} detail={detail}"))
                stats["fill_failed"] += 1
                continue
            fill_price = float(getattr(result, "filled_price", 0) or px)
            partial = order_status == "partial" or filled_amount < ordered_qty
            ratio = (filled_amount / ordered_qty) if ordered_qty else 1.0
            budget = float(s["amount"] or 10000) * ratio
            accum_ref, close_ref = s["signal_accum_nav"], s["signal_close_raw"]
            equiv = (accum_ref * fill_price / close_ref) \
                if (accum_ref and close_ref and close_ref > 0) else None
            calc = calc_buy(budget, equiv, code, FEE_PRESETS[CALC_FEE_PRESET]) if equiv else None
            real = real_buy(budget, fill_price, code, FEE_PRESETS[REAL_FEE_PRESET])
            fee_json = fee_config_json(real, calc or {}, REAL_FEE_PRESET, CALC_FEE_PRESET)
            # 同日重跑(2026-11-21 F4): 已有有效 provisional 且新价不同 → 新行 supersede 旧行,
            # 保证一单任何时刻只有 1 条有效买入成交(append-only: 只追加纠错链, 不删不改)。
            prev = con.execute(
                "SELECT fill_id, price_raw, executor FROM v_sim_fill_effective"
                " WHERE order_id=? AND side='buy'"
                " ORDER BY CASE status WHEN 'confirmed' THEN 0 ELSE 1 END, created_at DESC LIMIT 1",
                (order_id,)).fetchone()
            fill_id = db.stable_id(order_id, date, "realtime", round(fill_price, 6),
                                   round(float(filled_amount), 6))
            supersedes = prev[0] if (prev and prev[0] != fill_id) else None
            trigger_id = db.trigger_id_for(stage="buy_fill", business_date=date, action="buy",
                                           signal_id=s["signal_id"], order_id=order_id,
                                           attempt_key=fill_id, executor=ledger_executor(args))
            prev_trigger = previous_trigger_id(con, order_id=order_id)
            # 成交口径字段: quote/limit 由撮合引擎结果带出; open_0930 走旧链路口径。
            if engine_out is not None:
                fill_time = engine_out.fill_time or "09:50"
                price_kind = engine_out.price_kind or "intraday"
                exec_fields = _exec_fill_fields(mode, engine_out)
            else:
                fill_time, price_kind = "09:30", "open"
                exec_fields = _exec_fill_fields(sem.MODE_OPEN_0930)
            fill = {
                "fill_id": fill_id, "order_id": order_id, "trigger_id": trigger_id,
                "side": "buy", "fill_date": date,
                "fill_time": fill_time, "price_kind": price_kind, "price_raw": fill_price,
                "price_equiv": equiv, "accum_nav_ref": accum_ref, "raw_close_ref": close_ref,
                "raw_ref_date": s["signal_date"],
                "shares_calc": (calc or {}).get("shares"), "shares_real": float(filled_amount),
                "gross": (calc or {}).get("gross"), "commission": (calc or {}).get("commission"),
                "transfer_fee": (calc or {}).get("transfer_fee"),
                "stamp_tax": (calc or {}).get("stamp_tax"), "net": (calc or {}).get("net"),
                "fee_preset": CALC_FEE_PRESET, "fee_config": fee_json,
                "executor": ledger_executor(args),
                "source": "realtime", "source_ts": db.now_iso(), "quote_date": date,
                # 部分成交 = 客户端回报的既成事实,直接落 confirmed(settle 的复核
                # 只处理整单 provisional,不能把部分成交放大成整单)。
                "status": "confirmed" if partial else "provisional",
                "supersedes_fill_id": supersedes,
                "correction_reason": (
                    "客户端部分成交回报(剩余份额不回填,如实留缺)" if partial
                    else ("同日异价重跑: 新 provisional 取代旧 provisional" if supersedes else None)),
                "created_at": db.now_iso(),
                **exec_fields,
            }
            fill_inserted = db.insert_or_ignore(con, "sim_trade_fill", fill)
            if fill_inserted:
                stats["fills"] += 1
                # bar 快照落账(2026-12-05 校准2): 22:50 settle 独立复核的数据依据,
                # 快照缺失 ⇒ 只能标 unverified_no_bar, 不许回退开盘价自证。
                if engine_out is not None and engine_out.bar:
                    db.record_event(con, "bar_snapshot", order_id=order_id,
                                    signal_id=s["signal_id"],
                                    payload={"stage": "buy_fill", "date": date, "mode": mode,
                                             "side": "buy", "action_time": "09:50",
                                             "bar": engine_out.bar,
                                             "price_source": engine_out.price_source,
                                             "feasibility_status": engine_out.feasibility_status},
                                    source="sim_trade_trigger")
                if supersedes:
                    stats["superseded"] += 1
                    db.record_event(con, "correction", order_id=order_id, signal_id=s["signal_id"],
                                    payload={"stage": "buy_fill", "date": date,
                                             "reason": "rerun_price_differs",
                                             "prev_fill_id": supersedes,
                                             "prev_price_raw": prev["price_raw"],
                                             "new_fill_id": fill_id, "new_price_raw": fill_price},
                                    source="sim_trade_trigger")
            else:
                stats["skipped"] += 1
            link_fill = fill_id if fill_inserted else None
            _, trig_inserted = emit(
                t0, action="buy",
                status=("skipped" if not fill_inserted else ("partial" if partial else "filled")),
                reason=("duplicate_fill" if not fill_inserted
                        else ("broker_partial" if partial else "buy_fill_ok")),
                attempt_key=fill_id, signal_id=s["signal_id"], order_id=order_id,
                fill_id=link_fill, etf_code=code, etf_name=s["etf_name"], side="buy",
                action_time=iso_at(date, STAGE_ACTION_TIME["buy_fill"]),
                qty=float(filled_amount), price_ref=fill_price, price_kind=price_kind,
                amount=s["amount"], executor_order_id=broker_order_id,
                client_status=getattr(result, "client_status", None),
                signal_source=s["trigger_source"], signal_type=s["signal"],
                track_score=s["track_score"], decision=_decision_snapshot(s),
                snapshot=_position_snapshot(con), supersedes_trigger_id=prev_trigger,
                note=("客户端部分成交, 剩余份额不回填" if (fill_inserted and partial)
                      else (f"09:50 客户端成交({mode}@{fill_time})" if fill_inserted
                            else "同一成交重跑, 幂等忽略")))
            stats["triggers"] += int(trig_inserted)
        if not args.dry_run:
            db.record_event(con, "trigger_run", payload=stats, source="sim_trade_trigger")
            con.commit()
            try:
                flush_trigger_jsonl(args.log_dir, date, trigger_buffer)
            except OSError as exc:
                print(f"trigger JSONL 镜像失败(DB 已提交): {exc}", file=sys.stderr)
    finally:
        con.close()
    if not args.dry_run:  # dry-run 零写: 统计行不落日志文件, 观测走 stdout(run_signal 同款)
        jsonl_log(args.log_dir, date, stats)
    return stats


# ---------------------------------------------------------------------------
# 阶段 3: sell_order(D+10 14:55)
# ---------------------------------------------------------------------------
def run_sell_order(args) -> dict:
    date = args.date
    con = _open_db(args)
    mode = resolve_mode(args)
    stats = {"stage": "sell_order", "date": date, "positions": 0, "orders": 0,
             "fills": 0, "fill_failed": 0, "no_price": 0, "skipped": 0, "triggers": 0,
             "exec_mode": mode, "alerts": []}
    trigger_buffer: list = []
    emit = make_trigger_emitter(con, "sell_order", date, trigger_buffer,
                                executor=ledger_executor(args))
    broker = None if args.dry_run else build_executor_broker(args)
    rows = con.execute(
        "SELECT * FROM v_sim_trade_position WHERE sell_due_date=? AND closed=0", (date,)).fetchall()
    stats["positions"] = len(rows)
    prices = _price_overrides(args.prices_json)
    sell_bars: dict[str, list] = {}
    bar_fetch_errors: dict[str, str] = {}
    sell_prev_close: dict[str, float | None] = {}
    etf = open_etf_ro(args.etf_db)
    try:
        # 成交口径分派(exec_semantics 契约): open_0930=旧链路 14:55 实时价(fetch_last_prices);
        # quote/limit=卖出同口径, 引擎按 bar("14:55") 真实可成交价撮合(B1: bar close)。
        if mode == sem.MODE_OPEN_0930:
            if rows and not prices:
                codes = sorted({r["etf_code"] for r in rows})
                prices.update(fetch_last_prices(codes, expect_date=date))
        elif rows and not args.dry_run:
            codes = sorted({r["etf_code"] for r in rows})
            sell_bars, bar_fetch_errors = assemble_bars(args, codes, date)
            # 卖出日前收(etf_daily 卖出日前最后一笔 close, 2026-12-05 返修 F3):
            # 一字跌停判定的 prev_close 注入 —— 修复卖出侧 FillIntent prev_close=None
            # 恒不判跌停(与买入侧不对称); 取不到 → None 保持不判(honest degrade, 不臆造)。
            for code in codes:
                r = etf.execute(
                    "SELECT close FROM etf_daily WHERE etf_code=? AND date<? "
                    "ORDER BY date DESC LIMIT 1", (code, date)).fetchone() if etf else None
                sell_prev_close[code] = (float(r[0]) if r and r[0] else None)
        _apply_price_overrides(broker, prices)
        for p in rows:
            t0 = db.now_iso()
            code = p["etf_code"]
            qty = p["buy_shares_real"] or 0
            # 2026-11-21 F2: 没有有效买入成交就没有可卖的东西。只记事件, 不写卖出指令/0 份额假成交。
            if p["buy_fill_id"] is None or qty <= 0:
                if not args.dry_run:
                    db.record_event(con, "sell_skipped_no_fill", signal_id=p["signal_id"],
                                    payload={"stage": "sell_order", "date": date,
                                             "reason": "no_valid_buy_fill",
                                             "buy_fill_id": p["buy_fill_id"],
                                             "buy_shares_real": p["buy_shares_real"]},
                                    source="sim_trade_trigger")
                    _, ins = emit(t0, action="sell", status="skipped",
                                  reason="no_valid_buy_fill",
                                  attempt_key=f"no_valid_buy_fill:{date}:{code}",
                                  signal_id=p["signal_id"], etf_code=code, etf_name=p["etf_name"],
                                  side="sell", action_time=iso_at(date, STAGE_ACTION_TIME["sell_order"]),
                                  amount=p["amount"], signal_source=p["signal_source"],
                                  signal_type=p["signal"], track_score=p["track_score"],
                                  decision=_decision_snapshot(p), snapshot=_position_snapshot(con),
                                  note="没有有效买入成交, 不写卖出指令")
                    stats["triggers"] += int(ins)
                stats["skipped"] += 1
                continue
            order_id = order_id_for(ledger_executor(args), p["signal_id"], "sell", "1455",
                                    qty, "market", None)
            if args.dry_run:
                stats["orders"] += 1
                continue
            # 成交口径分派: quote/limit 模式卖出走引擎按 bar("14:55") 撮合(卖出同口径);
            # open_0930 保持旧链路 14:55 实时价。引擎不成交(data_missing/unfillable/
            # halted/limit_board)→ 走 no_price 分支, 等 22:50 收盘结算兜底, 不静默换价。
            engine_out = None
            engine_reason = None
            if mode == sem.MODE_OPEN_0930:
                px = prices.get(code)
            else:
                intent = engine.FillIntent(
                    order_id=order_id, side="sell", etf_code=code, qty=int(qty),
                    action_time="14:55", mode=mode,
                    prev_close=sell_prev_close.get(code))
                engine_out = engine.simulate_quote_at_action(
                    intent, sell_bars.get(code) or [], price_override=prices.get(code),
                    bar_source=("bars_json" if getattr(args, "bars_json", None)
                                else "sina_5m_bar"))
                if engine_out.status == "filled":
                    px = engine_out.price
                    prices[code] = px
                    # 引擎价锚定 mock 客户端(引擎已按真实 bar 判定, 账户层按此价成交)
                    _apply_price_overrides(broker, {code: px})
                else:
                    px = None
                    engine_reason = (engine_out.status
                                     if engine_out.status != "data_missing"
                                     else (bar_fetch_errors.get(code) or "data_missing"))
            base_order = {
                "order_id": order_id, "signal_id": p["signal_id"], "strategy": "A",
                "side": "sell", "action": "close", "etf_code": code, "etf_name": p["etf_name"],
                "qty_plan": qty, "qty_unit": "share", "amount": None, "price_type": "market",
                "limit_price": None, "intended_at": "14:55", "triggered_at": db.now_iso(),
                "trigger_source": "sim_trade_trigger.sell_order", "broker_account": None,
                "broker_order_id": None, "request_payload": None, "response_payload": None,
                "initial_status": "submitted", "created_at": db.now_iso(),
            }
            if not px or px <= 0:
                reason_code = (f"engine_{engine_reason}" if engine_reason else "no_1455_price")
                if db.insert_or_ignore(con, "sim_trade_order", base_order):
                    stats["orders"] += 1
                db.record_event(con, "price_unavailable", order_id=order_id, signal_id=p["signal_id"],
                                payload={"stage": "sell_order", "date": date,
                                         "reason": reason_code, "expect_date": date,
                                         "engine_reason": engine_reason,
                                         "engine_status": getattr(engine_out, "status", None)},
                                source="sim_trade_trigger")
                _, ins = emit(t0, action="sell", status="error", reason=reason_code,
                              attempt_key=f"{reason_code}:{date}:{code}",
                              signal_id=p["signal_id"], order_id=order_id, etf_code=code,
                              etf_name=p["etf_name"], side="sell",
                              action_time=iso_at(date, STAGE_ACTION_TIME["sell_order"]),
                              qty=qty, amount=p["amount"],
                              error_detail=(f"14:55 引擎撮合不成交: {engine_reason}"
                                            if engine_reason else "14:55 实时价缺失"),
                              signal_source=p["signal_source"], signal_type=p["signal"],
                              track_score=p["track_score"], decision=_decision_snapshot(p),
                              snapshot=_position_snapshot(con),
                              note=("卖出指令已建但引擎按 14:55 bar 判不成交"
                                    f"({engine_reason}); 等 22:50 收盘结算"
                                    if engine_reason
                                    else "卖出指令已建但取不到 14:55 价; 等 22:50 收盘结算"))
                stats["triggers"] += int(ins)
                stats["alerts"].append(_alert(
                    args, "price_unavailable", etf=code,
                    detail=f"sell_order 14:55 实时价缺失 expect_date={date}"))
                stats["no_price"] += 1
                continue
            # G8b: 卖出成交由客户端回报驱动。mock 账户可能缺少 settle 补写的持仓
            # (第二来源买入未经过客户端),先按账本持仓补位再卖,避免全量 position_insufficient。
            if hasattr(broker, "seed_position"):
                broker.seed_position(code, int(qty), p["buy_price_raw"])
            result = None
            client_error = None
            coid = client_order_id_for(args, order_id, px)
            try:
                # 批 7b:卖出调用绑定本笔委托 trace(与卖出触发器行同一 trace_id)。
                with io_log.broker_trace(db.trace_id_for(
                        business_date=date, etf_code=code, side="sell", seq=order_id),
                        correlation_id=coid):
                    result = broker.market_sell(code, int(qty), client_order_id=coid)
            except Exception as exc:  # noqa: BLE001
                client_error = f"{type(exc).__name__}: {exc}"
            if result is None:
                base_order["response_payload"] = json.dumps({"error": client_error},
                                                            ensure_ascii=False)
                if db.insert_or_ignore(con, "sim_trade_order", base_order):
                    stats["orders"] += 1
                db.record_event(con, "fill_failed", order_id=order_id, signal_id=p["signal_id"],
                                payload={"stage": "sell_order", "date": date,
                                         "reason": "broker_error", "error": client_error},
                                source="sim_trade_trigger")
                _, ins = emit(t0, action="sell", status="error", reason="broker_error",
                              attempt_key=f"broker_error:{date}:{code}",
                              signal_id=p["signal_id"], order_id=order_id, etf_code=code,
                              etf_name=p["etf_name"], side="sell",
                              action_time=iso_at(date, STAGE_ACTION_TIME["sell_order"]),
                              qty=qty, amount=p["amount"], error_detail=client_error,
                              signal_source=p["signal_source"], signal_type=p["signal"],
                              track_score=p["track_score"], decision=_decision_snapshot(p),
                              snapshot=_position_snapshot(con),
                              note="客户端卖出异常; 等 22:50 收盘结算")
                stats["triggers"] += int(ins)
                stats["alerts"].append(_alert(
                    args, "order_failed", etf=code,
                    detail=f"sell_order 客户端卖出异常: {client_error}"))
                stats["fill_failed"] += 1
                continue
            order_status = str(getattr(result, "status", "") or "")
            broker_order_id = (getattr(result, "broker_order_id", None)
                               or getattr(result, "entrust_no", None))
            base_order.update({
                "broker_account": getattr(result, "broker_account", None),
                "broker_order_id": broker_order_id,
                "request_payload": json.dumps({
                    "executor": executor_name(args), "action": "market_sell",
                    "amount": int(qty), "price_ref": px,
                    "client_order_id": client_order_id_for(args, order_id, px)},
                    ensure_ascii=False, sort_keys=True),
                "response_payload": _result_payload(result),
                "initial_status": order_status or "submitted",
            })
            if db.insert_or_ignore(con, "sim_trade_order", base_order):
                stats["orders"] += 1
            filled_amount = int(getattr(result, "filled_amount", 0) or 0)
            if order_status == "rejected" or order_status not in ("filled", "partial") \
                    or filled_amount <= 0:
                is_rejected = order_status == "rejected"
                detail = (getattr(result, "reject_reason", None)
                          or getattr(result, "message", "") or order_status or "unknown")
                db.record_event(con, "fill_failed", order_id=order_id, signal_id=p["signal_id"],
                                payload={"stage": "sell_order", "date": date,
                                         "reason": "broker_rejected" if is_rejected else "broker_unfilled",
                                         "client_status": order_status,
                                         "broker_order_id": broker_order_id},
                                source="sim_trade_trigger")
                _, ins = emit(t0, action="sell",
                              status="rejected" if is_rejected else "error",
                              reason="broker_rejected" if is_rejected else "broker_unfilled",
                              attempt_key=f"broker_{order_status or 'unknown'}:{date}:{code}",
                              signal_id=p["signal_id"], order_id=order_id, etf_code=code,
                              etf_name=p["etf_name"], side="sell",
                              action_time=iso_at(date, STAGE_ACTION_TIME["sell_order"]),
                              qty=qty, amount=p["amount"], error_detail=str(detail),
                              executor_order_id=broker_order_id,
                              client_status=getattr(result, "client_status", None),
                              signal_source=p["signal_source"], signal_type=p["signal"],
                              track_score=p["track_score"], decision=_decision_snapshot(p),
                              snapshot=_position_snapshot(con),
                              note="客户端卖出未成交/拒单; 等 22:50 收盘结算")
                stats["triggers"] += int(ins)
                stats["alerts"].append(_alert(
                    args, "order_failed", etf=code,
                    detail=f"sell_order 客户端{'拒单' if is_rejected else '未成交'}: "
                           f"status={order_status} detail={detail}"))
                stats["fill_failed"] += 1
                continue
            fill_price = float(getattr(result, "filled_price", 0) or px)
            partial = order_status == "partial" or filled_amount < int(qty)
            ratio = (filled_amount / float(qty)) if qty else 1.0
            bar = etf_bar(etf, code, date) if etf else None
            equiv = None
            if bar and bar.get("accum_nav") and bar.get("close") and bar["close"] > 0:
                equiv = bar["accum_nav"] * fill_price / bar["close"]
            calc_shares = (p["buy_shares_calc"] or qty) * ratio
            calc = (calc_sell(calc_shares, equiv, code, FEE_PRESETS[CALC_FEE_PRESET])
                    if equiv else None)
            real = real_sell(filled_amount, fill_price, code, FEE_PRESETS[REAL_FEE_PRESET])
            fill_id = db.stable_id(order_id, date, "realtime", round(fill_price, 6),
                                   round(float(filled_amount), 6))
            trigger_id = db.trigger_id_for(stage="sell_order", business_date=date, action="sell",
                                           signal_id=p["signal_id"], order_id=order_id,
                                           attempt_key=fill_id, executor=ledger_executor(args))
            prev_trigger = previous_trigger_id(con, order_id=order_id)
            # 同日重跑的 F4 同类面在卖出侧天然不成立: 第一笔 provisional 卖出就让
            # v_sim_trade_position.closed=1, 重跑扫不到该持仓(positions=0), 不会产生第二条有效卖出。
            # 结算复核用 prev_fill_id supersede 最新有效卖出(见 run_settle 阶段 2)。
            if engine_out is not None:
                sell_fill_time = engine_out.fill_time or "14:55"
                sell_price_kind = engine_out.price_kind or "intraday"
                exec_fields = _exec_fill_fields(mode, engine_out)
            else:
                sell_fill_time, sell_price_kind = "14:55", "intraday"
                exec_fields = _exec_fill_fields(sem.MODE_OPEN_0930)
            fill = {
                "fill_id": fill_id, "order_id": order_id, "trigger_id": trigger_id,
                "side": "sell", "fill_date": date,
                "fill_time": sell_fill_time, "price_kind": sell_price_kind,
                "price_raw": fill_price,
                "price_equiv": equiv, "accum_nav_ref": (bar or {}).get("accum_nav"),
                "raw_close_ref": (bar or {}).get("close"), "raw_ref_date": date,
                "shares_calc": (calc or {}).get("shares", calc_shares),
                "shares_real": float(filled_amount), "gross": (calc or {}).get("gross"),
                "commission": (calc or {}).get("commission"),
                "transfer_fee": (calc or {}).get("transfer_fee"),
                "stamp_tax": (calc or {}).get("stamp_tax"), "net": (calc or {}).get("net"),
                "fee_preset": CALC_FEE_PRESET,
                "fee_config": fee_config_json(real, calc or {}, REAL_FEE_PRESET, CALC_FEE_PRESET),
                "executor": ledger_executor(args),
                "source": "realtime", "source_ts": db.now_iso(), "quote_date": date,
                # 部分成交 = 客户端既成事实,落 confirmed(避免 settle 全量收盘结算把它放大)。
                "status": "confirmed" if partial else "provisional",
                "supersedes_fill_id": None,
                "correction_reason": ("客户端部分卖出回报(剩余份额未卖, 如实留缺)" if partial
                                      else None),
                "created_at": db.now_iso(),
                **exec_fields,
            }
            fill_inserted = db.insert_or_ignore(con, "sim_trade_fill", fill)
            if fill_inserted:
                stats["fills"] += 1
                # 卖出侧成交依据 bar 快照落事件(22:50 settle 复核与审计日志共用; 与 buy_fill 同构)。
                if engine_out is not None:
                    db.record_event(con, "bar_snapshot", order_id=order_id,
                                    signal_id=p["signal_id"],
                                    payload={"stage": "sell_order", "date": date,
                                             "mode": mode, "side": "sell",
                                             "action_time": "14:55",
                                             "bar": engine_out.bar,
                                             "price_source": engine_out.price_source,
                                             "feasibility_status": engine_out.feasibility_status},
                                    source="sim_trade_trigger")
                if partial:
                    db.record_event(con, "sell_partial", order_id=order_id,
                                    signal_id=p["signal_id"],
                                    payload={"stage": "sell_order", "date": date,
                                             "filled": filled_amount, "planned": int(qty),
                                             "remaining": int(qty) - filled_amount},
                                    source="sim_trade_trigger")
            else:
                stats["skipped"] += 1
            link_fill = fill_id if fill_inserted else None
            _, ins = emit(
                t0, action="sell",
                status=("skipped" if not fill_inserted else ("partial" if partial else "filled")),
                reason=("duplicate_fill" if not fill_inserted
                        else ("broker_partial" if partial else "sell_intraday_ok")),
                attempt_key=fill_id, signal_id=p["signal_id"], order_id=order_id, fill_id=link_fill,
                etf_code=code, etf_name=p["etf_name"], side="sell",
                action_time=iso_at(date, STAGE_ACTION_TIME["sell_order"]),
                qty=float(filled_amount), price_ref=fill_price, price_kind=sell_price_kind,
                amount=p["amount"], executor_order_id=broker_order_id,
                client_status=getattr(result, "client_status", None),
                signal_source=p["signal_source"], signal_type=p["signal"],
                track_score=p["track_score"], decision=_decision_snapshot(p),
                snapshot=_position_snapshot(con), supersedes_trigger_id=prev_trigger,
                note=("客户端部分卖出, 剩余份额未卖" if (fill_inserted and partial)
                      else (f"14:55 客户端成交({mode}@{sell_fill_time})" if fill_inserted
                            else "同一成交重跑, 幂等忽略")))
            stats["triggers"] += int(ins)
        if not args.dry_run:
            db.record_event(con, "trigger_run", payload=stats, source="sim_trade_trigger")
            con.commit()
            try:
                flush_trigger_jsonl(args.log_dir, date, trigger_buffer)
            except OSError as exc:
                print(f"trigger JSONL 镜像失败(DB 已提交): {exc}", file=sys.stderr)
    finally:
        if etf:
            etf.close()
        con.close()
    if not args.dry_run:  # dry-run 零写: 统计行不落日志文件, 观测走 stdout(run_signal 同款)
        jsonl_log(args.log_dir, date, stats)
    return stats


# ---------------------------------------------------------------------------
# 阶段 4: settle(D+10 22:45) — 复核买入 + 结算卖出
# ---------------------------------------------------------------------------
def run_settle(args) -> dict:
    date = args.date
    con = _open_db(args)
    mode = resolve_mode(args)
    stats = {"stage": "settle", "date": date, "buy_confirmed": 0, "buy_backfilled": 0,
             "buy_backfill_failed": 0, "buy_infeasible": 0, "sell_settled": 0,
             "no_bar": 0, "skipped": 0, "triggers": 0, "exec_mode": mode,
             "duplicate_skipped": 0}
    trigger_buffer: list = []
    emit = make_trigger_emitter(con, "settle", date, trigger_buffer,
                                executor=ledger_executor(args))
    etf = open_etf_ro(args.etf_db)
    if etf is None:
        raise SystemExit(f"etf_daily DB 不存在: {args.etf_db}")
    try:
        # 1a) 漏跑补写(2026-11-21 F1): exec_date <= 结算日 且没有任何有效买入成交的信号,
        #     追加 confirmed 买入(缺 order 一并补建, FK 需要)。
        #     覆盖 09:50 取价失败 / timer 漏跑 / 机器不在线 / 隔日手动补, 交易不再永久丢失。
        #     成交口径分派(exec_semantics 契约): quote/limit 模式按当前生效模式 bar 重放
        #     (quote@09:50 / limit 全天重放含 14:55 兜底; limit 09:50 submitted 在途的信号
        #     也被本段 NOT EXISTS 捞出闭环); bar 缺/重放不成交 → etf_daily 官方开盘价兜底
        #     (显式标 open 语义, 不冒充 bar 可成交价)。open_0930 模式保持旧 etf_daily 开盘价口径。
        missing = con.execute(
            "SELECT s.* FROM v_sim_signal_effective s "
            "WHERE s.exec_date<=? AND s.trigger_source<>'backfill' AND NOT EXISTS ("
            "  SELECT 1 FROM sim_trade_order o JOIN v_sim_fill_effective f"
            "  ON f.order_id=o.order_id AND f.side='buy'"
            "  WHERE o.signal_id=s.signal_id AND o.side='buy') "
            # #451:已判定 duplicate_position 跳过的信号不再由 settle 漏跑补写回头买入
            # (跳过决定是终态;否则当日 09:50 正确跳过的信号会在 22:50 被补一笔,守卫失效)。
            "AND NOT EXISTS (SELECT 1 FROM sim_trade_trigger t"
            "  WHERE t.signal_id=s.signal_id AND t.status='skipped'"
            "  AND t.reason='duplicate_position') "
            "ORDER BY s.exec_date, s.signal_id", (date,)).fetchall()
        for s in missing:
            t0 = db.now_iso()
            exec_date = s["exec_date"]
            order_id = order_id_for(ledger_executor(args), s["signal_id"], "buy", "0930",
                                    s["amount"], "market", s["plan_prev_close"])
            # #451/#458 同口径守卫:settle 漏跑补写也不能绕开「同 ETF 累计上限 2 万 / 当日
            # 已买不重买」。多个漏跑信号同标的时按 exec_date 先后处理:补到累计 2 万为止,
            # 超过后记 skipped/duplicate_position,后续 settle 因上面的 NOT EXISTS 不再重算(终态)。
            blocker = _duplicate_buy_blocker(con, s["etf_code"], s["signal_id"], exec_date,
                                             s["amount"] or 10000, cap=_etf_open_cap(args))
            if blocker:
                stats["duplicate_skipped"] += 1
                if not args.dry_run:
                    db.record_event(
                        con, "buy_skipped_duplicate_position", signal_id=s["signal_id"],
                        payload={"stage": "settle_backfill", "date": exec_date,
                                 "etf_code": s["etf_code"],
                                 "blocked_by_signal_id": blocker[0],
                                 "held_amount": round(blocker[2], 2), "cap": round(blocker[3], 2),
                                 "incoming": round(blocker[4], 2),
                                 "reason": "duplicate_position", "detail": blocker[1]},
                        source="sim_trade_trigger")
                    _, ins = emit(t0, action="buy_backfill", status="skipped",
                                  reason="duplicate_position", trace_date=exec_date,
                                  attempt_key=(f"duplicate_position:{exec_date}:"
                                               f"{s['etf_code']}:{s['signal_id']}"),
                                  signal_id=s["signal_id"], etf_code=s["etf_code"],
                                  etf_name=s["etf_name"], side="buy",
                                  action_time=iso_at(exec_date, STAGE_ACTION_TIME["buy_fill"]),
                                  amount=s["amount"], signal_source=s["trigger_source"],
                                  signal_type=s["signal"], track_score=s["track_score"],
                                  decision=_decision_snapshot(s), snapshot=_position_snapshot(con),
                                  note=blocker[1])
                    stats["triggers"] += int(ins)
                continue
            bar = etf_bar(etf, s["etf_code"], exec_date)
            day_open = float(bar["open"]) if (bar and bar.get("open")) else None
            # quote/limit 模式: 按当前生效模式 bar 重放(独立于 buy_fill 当时是否跑了)
            engine_out = None
            if mode != sem.MODE_OPEN_0930 and not args.dry_run:
                replay_bars, _ = assemble_bars(args, [s["etf_code"]], exec_date)
                intent = engine.FillIntent(
                    order_id=order_id, side="buy", etf_code=s["etf_code"],
                    qty=int((s["amount"] or 10000) / (s["plan_prev_close"] or 1) / 100) * 100,
                    action_time="09:50", mode=mode, prev_close=s["plan_prev_close"])
                if mode == sem.MODE_QUOTE_AT_ACTION:
                    engine_out = engine.simulate_quote_at_action(
                        intent, replay_bars.get(s["etf_code"]) or [])
                else:
                    engine_out = engine.simulate_limit_open_fallback_1455(
                        intent, replay_bars.get(s["etf_code"]) or [], day_open)
                if not engine_out.filled:
                    engine_out = None   # 重放不成交 → etf_daily 开盘价兜底(显式标 open 语义)
            if engine_out is None and day_open is None:
                if not args.dry_run:
                    db.record_event(con, "fill_failed", order_id=order_id, signal_id=s["signal_id"],
                                    payload={"stage": "settle_backfill", "reason": "no_etf_daily_open",
                                             "date": exec_date, "etf_code": s["etf_code"]},
                                    source="sim_trade_trigger")
                    _, ins = emit(t0, action="buy_backfill", status="error",
                                  reason="no_etf_daily_open", trace_date=exec_date,
                                  attempt_key=f"no_etf_daily_open:{exec_date}:{s['etf_code']}",
                                  signal_id=s["signal_id"], order_id=order_id,
                                  etf_code=s["etf_code"], etf_name=s["etf_name"], side="buy",
                                  action_time=iso_at(exec_date, STAGE_ACTION_TIME["buy_fill"]),
                                  amount=s["amount"], error_detail="etf_daily 缺该执行日开盘价",
                                  signal_source=s["trigger_source"], signal_type=s["signal"],
                                  track_score=s["track_score"], decision=_decision_snapshot(s),
                                  snapshot=_position_snapshot(con),
                                  note="settle 漏跑补写失败: etf_daily 无 open")
                    stats["triggers"] += int(ins)
                stats["buy_backfill_failed"] += 1
                continue
            if engine_out is not None:
                px = float(engine_out.price)
                fill_time = engine_out.fill_time or "09:50"
                price_kind = engine_out.price_kind or "intraday"
                exec_fields = _exec_fill_fields(mode, engine_out)
                fill_source = "bar_replay"
                backfill_reason = f"settle 漏跑补写: bar 重放({mode})"
            else:
                # etf_daily 开盘价兜底(open_0930 旧口径, 或 quote/limit 重放不成交的第二来源)
                px = day_open
                fill_time, price_kind = "22:45", "open"
                exec_fields = {"execution_mode": mode, "price_source": "etf_daily_open",
                               "price_time": "09:30", "bar_time": None,
                               "fill_rule": "backfill_etf_open",
                               "feasibility_status": sem.FEASIBILITY_UNVERIFIED_NO_BAR}
                fill_source = "etf_daily"
                backfill_reason = "settle 漏跑补写: etf_daily 开盘价"
            accum_ref, close_ref = s["signal_accum_nav"], s["signal_close_raw"]
            equiv = (accum_ref * px / close_ref) if (accum_ref and close_ref and close_ref > 0) else None
            calc = calc_buy(s["amount"] or 10000, equiv, s["etf_code"], FEE_PRESETS[CALC_FEE_PRESET]) if equiv else None
            real = real_buy(s["amount"] or 10000, px, s["etf_code"], FEE_PRESETS[REAL_FEE_PRESET])
            if args.dry_run:
                stats["buy_backfilled"] += 1
                continue
            db.insert_or_ignore(con, "sim_trade_order", {
                "order_id": order_id, "signal_id": s["signal_id"], "strategy": "A",
                "side": "buy", "action": "open", "etf_code": s["etf_code"], "etf_name": s["etf_name"],
                "qty_plan": float(int((s["amount"] or 10000) / (s["plan_prev_close"] or 1) / 100) * 100),
                "qty_unit": "share", "amount": s["amount"], "price_type": "market",
                "limit_price": None, "intended_at": "09:30", "triggered_at": db.now_iso(),
                "trigger_source": "sim_trade_trigger.settle_backfill", "broker_account": None,
                "broker_order_id": None, "request_payload": None, "response_payload": None,
                "initial_status": "submitted", "created_at": db.now_iso(),
            })
            fill_id = db.stable_id(order_id, exec_date, fill_source, round(px, 6), round(real["shares"], 6))
            trigger_id = db.trigger_id_for(stage="settle", business_date=date, action="buy_backfill",
                                           signal_id=s["signal_id"], order_id=order_id,
                                           attempt_key=fill_id, executor=ledger_executor(args))
            prev_trigger = previous_trigger_id(con, order_id=order_id)
            fill = {
                "fill_id": fill_id, "order_id": order_id, "trigger_id": trigger_id,
                "side": "buy", "fill_date": exec_date,
                "fill_time": fill_time, "price_kind": price_kind, "price_raw": px,
                "price_equiv": equiv, "accum_nav_ref": accum_ref, "raw_close_ref": close_ref,
                "raw_ref_date": s["signal_date"],
                "shares_calc": (calc or {}).get("shares"), "shares_real": real["shares"],
                "gross": (calc or {}).get("gross"), "commission": (calc or {}).get("commission"),
                "transfer_fee": (calc or {}).get("transfer_fee"),
                "stamp_tax": (calc or {}).get("stamp_tax"), "net": (calc or {}).get("net"),
                "fee_preset": CALC_FEE_PRESET,
                "fee_config": fee_config_json(real, calc or {}, REAL_FEE_PRESET, CALC_FEE_PRESET),
                "executor": ledger_executor(args),
                "source": fill_source, "source_ts": db.now_iso(), "quote_date": exec_date,
                "status": "confirmed", "supersedes_fill_id": None,
                "correction_reason": backfill_reason, "created_at": db.now_iso(),
                **exec_fields,
            }
            fill_inserted = db.insert_or_ignore(con, "sim_trade_fill", fill)
            if fill_inserted:
                stats["buy_backfilled"] += 1
                # bar 重放成交: 成交依据 bar 快照落事件(22:50 二次复核/审计日志共用, 与 buy_fill 同构)。
                if engine_out is not None:
                    db.record_event(con, "bar_snapshot", order_id=order_id,
                                    signal_id=s["signal_id"],
                                    payload={"stage": "settle_backfill", "date": exec_date,
                                             "mode": mode, "side": "buy",
                                             "action_time": "09:50",
                                             "bar": engine_out.bar,
                                             "price_source": engine_out.price_source,
                                             "feasibility_status": engine_out.feasibility_status},
                                    source="sim_trade_trigger")
                db.record_event(con, "settle_backfill", order_id=order_id, signal_id=s["signal_id"],
                                payload={"stage": "settle_backfill", "date": exec_date,
                                         "price_raw": px, "price_equiv": equiv,
                                         "fill_source": fill_source},
                                source="sim_trade_trigger")
            else:
                stats["skipped"] += 1
            link_fill = fill_id if fill_inserted else None
            _, ins = emit(
                t0, action="buy_backfill", status="filled" if fill_inserted else "skipped",
                reason="buy_backfilled" if fill_inserted else "duplicate_fill",
                trace_date=exec_date,
                attempt_key=fill_id, signal_id=s["signal_id"], order_id=order_id, fill_id=link_fill,
                etf_code=s["etf_code"], etf_name=s["etf_name"], side="buy",
                action_time=iso_at(exec_date, STAGE_ACTION_TIME["buy_fill"]),
                qty=real["shares"], price_ref=px, price_kind=price_kind, amount=s["amount"],
                signal_source=s["trigger_source"], signal_type=s["signal"],
                track_score=s["track_score"], decision=_decision_snapshot(s),
                snapshot=_position_snapshot(con), supersedes_trigger_id=prev_trigger,
                note=backfill_reason if fill_inserted else "同一成交重跑, 幂等忽略")
            stats["triggers"] += int(ins)
        # 1b) 买入复核: 每个买入 order 取最新一条「有效 provisional」, 独立复核后追加 confirmed
        #     并 supersede 它(过期未复核的也补)。用 v_sim_fill_effective 取,
        #     已被 supersede 的旧 provisional 不会重复复核(2026-11-21 F1/F7 联动)。
        #     复核口径分派(exec_semantics 契约):
        #     - quote/limit 模式: 用 buy_fill 落的 bar 快照独立复核(不是 etf_daily 开盘价自证;
        #       verified → confirmed;unfillable → 告警事件不篡改;缺 bar → unverified_no_bar
        #       保留 provisional, 不回退开盘价、不 confirmed)。
        #     - open_0930 / legacy(execution_mode NULL): 保留旧 etf_daily 开盘价复核(可回切+
        #       旧测试兼容; 同源复核语义见 engine.same_source_recheck)。
        rows = con.execute(
            "SELECT s.*, o.order_id, f.fill_id AS prev_fill_id, f.executor AS prev_executor, "
            "f.execution_mode AS prev_exec_mode, f.price_kind AS prev_price_kind, "
            "f.fill_time AS prev_fill_time, f.price_time AS prev_price_time, "
            "f.price_raw AS prev_price_raw, f.price_source AS prev_price_source, "
            "f.shares_real AS prev_shares_real, "
            "(SELECT e.executor FROM v_sim_signal_executor e WHERE e.signal_id=s.signal_id)"
            " AS active_executor "
            "FROM v_sim_signal_effective s "
            # R4(dual-executor 收敛): 同 signal 有 mock+real 两条买单时,每条各复核一次会
            # 重复确认;只处理「当前 active executor」(v_sim_signal_executor: 有 real 成交即
            # real, 否则 sim)的 provisional,与 v_sim_trade_position 同一口径。
            # 第 1 次 settle 把 real provisional 升 confirmed 后, 第 2 次 settle 不会再把
            # mock 的 provisional 选出来确认(防同 signal 双确认)。
            "JOIN sim_trade_order o ON o.order_id = ("
            "  SELECT o2.order_id FROM sim_trade_order o2"
            "  WHERE o2.signal_id=s.signal_id AND o2.side='buy'"
            "    AND EXISTS (SELECT 1 FROM v_sim_fill_effective f2"
            "                WHERE f2.order_id=o2.order_id AND f2.side='buy'"
            "                  AND f2.status='provisional'"
            "                  AND COALESCE(f2.executor,'sim') = (SELECT e.executor"
            "                        FROM v_sim_signal_executor e WHERE e.signal_id=s.signal_id))"
            "  ORDER BY o2.created_at DESC, o2.order_id DESC LIMIT 1) "
            "JOIN v_sim_fill_effective f ON f.fill_id = ("
            "  SELECT f2.fill_id FROM v_sim_fill_effective f2"
            "  WHERE f2.order_id=o.order_id AND f2.side='buy' AND f2.status='provisional'"
            "    AND COALESCE(f2.executor,'sim') = (SELECT e.executor"
            "          FROM v_sim_signal_executor e WHERE e.signal_id=s.signal_id)"
            "  ORDER BY f2.created_at DESC, f2.fill_id LIMIT 1) "
            "WHERE s.exec_date<=? AND s.trigger_source<>'backfill' "
            "ORDER BY s.exec_date, s.signal_id", (date,)).fetchall()
        for s in rows:
            t0 = db.now_iso()
            exec_date = s["exec_date"]
            # quote/limit 模式: bar 快照独立复核(独立于 buy_fill 取价链, 不用 etf_daily 开盘价自证)
            if s["prev_exec_mode"] in (sem.MODE_QUOTE_AT_ACTION,
                                       sem.MODE_LIMIT_OPEN_FALLBACK_1455):
                snap_bar = _latest_bar_snapshot(con, s["order_id"], s["signal_id"])
                if snap_bar is None:
                    # 缺 bar 快照: unverified_no_bar 保留 provisional, 不回退开盘价、不许 confirmed
                    if not args.dry_run:
                        db.record_event(con, "recheck_no_bar", order_id=s["order_id"],
                                        signal_id=s["signal_id"],
                                        payload={"stage": "settle", "date": exec_date,
                                                 "reason": "no_bar_snapshot",
                                                 "prev_fill_id": s["prev_fill_id"]},
                                        source="sim_trade_trigger")
                        _, ins = emit(t0, action="buy_confirm", status="skipped",
                                      reason="recheck_no_bar", trace_date=exec_date,
                                      attempt_key=f"recheck_no_bar:{exec_date}:{s['etf_code']}",
                                      signal_id=s["signal_id"], order_id=s["order_id"],
                                      fill_id=None, etf_code=s["etf_code"],
                                      etf_name=s["etf_name"], side="buy",
                                      action_time=iso_at(exec_date, STAGE_ACTION_TIME["buy_fill"]),
                                      amount=s["amount"],
                                      error_detail="无成交依据 bar 快照: 保留 provisional(unverified_no_bar), 不回退开盘价",
                                      signal_source=s["trigger_source"], signal_type=s["signal"],
                                      track_score=s["track_score"], decision=_decision_snapshot(s),
                                      snapshot=_position_snapshot(con),
                                      note=f"复核 provisional({s['prev_fill_id']}) 无 bar 快照: 保留 unverified_no_bar")
                        stats["triggers"] += int(ins)
                    stats["no_bar"] += 1
                    continue
                recheck = engine.check_price_against_bar(
                    float(s["prev_price_raw"]), [snap_bar], snap_bar.time)
                if recheck["verdict"] == "unfillable":
                    # 账本价不在成交 bar [low, high] = 不可成交: 告警事件, 不篡改 provisional
                    if not args.dry_run:
                        db.record_event(con, "fill_infeasible", order_id=s["order_id"],
                                        signal_id=s["signal_id"],
                                        payload={"stage": "settle", "date": exec_date,
                                                 "reason": "price_outside_bar_range",
                                                 "prev_fill_id": s["prev_fill_id"],
                                                 "price_raw": s["prev_price_raw"],
                                                 "bar": recheck["bar"]},
                                        source="sim_trade_trigger")
                        _, ins = emit(t0, action="buy_confirm", status="error",
                                      reason="fill_infeasible", trace_date=exec_date,
                                      attempt_key=f"fill_infeasible:{exec_date}:{s['etf_code']}",
                                      signal_id=s["signal_id"], order_id=s["order_id"],
                                      fill_id=None, etf_code=s["etf_code"], etf_name=s["etf_name"],
                                      side="buy",
                                      action_time=iso_at(exec_date, STAGE_ACTION_TIME["buy_fill"]),
                                      amount=s["amount"],
                                      error_detail=f"账本价 {s['prev_price_raw']} 不在成交 bar "
                                                   f"[{recheck.get('low')}, {recheck.get('high')}] 内",
                                      signal_source=s["trigger_source"], signal_type=s["signal"],
                                      track_score=s["track_score"], decision=_decision_snapshot(s),
                                      snapshot=_position_snapshot(con),
                                      note=f"复核 provisional({s['prev_fill_id']}) 不可成交: 保留原行并告警")
                        stats["triggers"] += int(ins)
                    stats["buy_infeasible"] += 1
                    continue
                # verified: price=原价不改数字, bar_time 用快照 bar 标签
                px = float(s["prev_price_raw"])
                accum_ref, close_ref = s["signal_accum_nav"], s["signal_close_raw"]
                equiv = (accum_ref * px / close_ref) if (accum_ref and close_ref and close_ref > 0) else None
                calc = calc_buy(s["amount"] or 10000, equiv, s["etf_code"], FEE_PRESETS[CALC_FEE_PRESET]) if equiv else None
                real = real_buy(s["amount"] or 10000, px, s["etf_code"], FEE_PRESETS[REAL_FEE_PRESET])
                fill_id = db.stable_id(s["order_id"], exec_date, "bar_snapshot",
                                       round(px, 6), round(real["shares"], 6))
                if args.dry_run:
                    stats["buy_confirmed"] += 1
                    continue
                trigger_id = db.trigger_id_for(stage="settle", business_date=date, action="buy_confirm",
                                               signal_id=s["signal_id"], order_id=s["order_id"],
                                               attempt_key=fill_id, executor=ledger_executor(args))
                prev_trigger = previous_trigger_id(con, order_id=s["order_id"])
                fill = {
                    "fill_id": fill_id, "order_id": s["order_id"], "trigger_id": trigger_id,
                    "side": "buy", "fill_date": exec_date,
                    "fill_time": (s["prev_fill_time"] or "09:50"),
                    "price_kind": (s["prev_price_kind"] or "intraday"), "price_raw": px,
                    "price_equiv": equiv, "accum_nav_ref": accum_ref, "raw_close_ref": close_ref,
                    "raw_ref_date": s["signal_date"],
                    "shares_calc": (calc or {}).get("shares"), "shares_real": real["shares"],
                    "gross": (calc or {}).get("gross"), "commission": (calc or {}).get("commission"),
                    "transfer_fee": (calc or {}).get("transfer_fee"),
                    "stamp_tax": (calc or {}).get("stamp_tax"), "net": (calc or {}).get("net"),
                    "fee_preset": CALC_FEE_PRESET,
                    "fee_config": fee_config_json(real, calc or {}, REAL_FEE_PRESET, CALC_FEE_PRESET),
                    "executor": (s["prev_executor"] or s["active_executor"]
                                 or ledger_executor(args)),
                    "source": "bar_snapshot", "source_ts": db.now_iso(), "quote_date": exec_date,
                    "status": "confirmed", "supersedes_fill_id": s["prev_fill_id"],
                    "correction_reason": "bar 快照独立复核 verified(价=原价不改数)",
                    "created_at": db.now_iso(),
                    "execution_mode": s["prev_exec_mode"],
                    "price_source": (s["prev_price_source"] or "bars_json"),
                    "price_time": s["prev_price_time"],
                    "bar_time": snap_bar.time,
                    "fill_rule": "recheck_bar_verified",
                    "feasibility_status": sem.FEASIBILITY_VERIFIED,
                }
                fill_inserted = db.insert_or_ignore(con, "sim_trade_fill", fill)
                if fill_inserted:
                    stats["buy_confirmed"] += 1
                else:
                    stats["skipped"] += 1
                link_fill = fill_id if fill_inserted else None
                _, ins = emit(
                    t0, action="buy_confirm", status="filled" if fill_inserted else "skipped",
                    reason="buy_confirmed_bar_verified" if fill_inserted else "duplicate_fill",
                    trace_date=exec_date,
                    attempt_key=fill_id, signal_id=s["signal_id"], order_id=s["order_id"],
                    fill_id=link_fill, etf_code=s["etf_code"], etf_name=s["etf_name"], side="buy",
                    action_time=iso_at(exec_date, STAGE_ACTION_TIME["buy_fill"]),
                    qty=real["shares"], price_ref=px, price_kind=s["prev_price_kind"] or "intraday",
                    amount=s["amount"],
                    signal_source=s["trigger_source"], signal_type=s["signal"],
                    track_score=s["track_score"], decision=_decision_snapshot(s),
                    snapshot=_position_snapshot(con), supersedes_trigger_id=prev_trigger,
                    note=("复核 provisional → confirmed: bar 快照独立复核 verified(价=原价)"
                          if fill_inserted else "同一成交重跑, 幂等忽略"))
                stats["triggers"] += int(ins)
                continue
            # open_0930 / legacy(execution_mode NULL): 保留旧 etf_daily 开盘价复核
            bar = etf_bar(etf, s["etf_code"], exec_date)
            if not bar or not bar.get("open"):
                if not args.dry_run:
                    db.record_event(con, "fill_failed", order_id=s["order_id"], signal_id=s["signal_id"],
                                    payload={"stage": "settle", "reason": "no_etf_daily_open",
                                             "date": exec_date, "etf_code": s["etf_code"]},
                                    source="sim_trade_trigger")
                    _, ins = emit(t0, action="buy_confirm", status="error",
                                  reason="no_etf_daily_open", trace_date=exec_date,
                                  attempt_key=f"no_etf_daily_open:{exec_date}:{s['etf_code']}",
                                  signal_id=s["signal_id"], order_id=s["order_id"],
                                  # 非产出行的 fill_id 必须为空:prev_fill_id 的 trigger_id 是
                                  # buy_fill 那条,不是本条 error 行,写了会破坏双向闸门(坏行不可改)。
                                  fill_id=None, etf_code=s["etf_code"],
                                  etf_name=s["etf_name"], side="buy",
                                  action_time=iso_at(exec_date, STAGE_ACTION_TIME["buy_fill"]),
                                  amount=s["amount"], error_detail="etf_daily 缺该执行日开盘价",
                                  signal_source=s["trigger_source"], signal_type=s["signal"],
                                  track_score=s["track_score"], decision=_decision_snapshot(s),
                                  snapshot=_position_snapshot(con),
                                  note=f"复核 provisional({s['prev_fill_id']}) 失败: etf_daily 无 open")
                    stats["triggers"] += int(ins)
                stats["no_bar"] += 1
                continue
            px = float(bar["open"])
            accum_ref, close_ref = s["signal_accum_nav"], s["signal_close_raw"]
            equiv = (accum_ref * px / close_ref) if (accum_ref and close_ref and close_ref > 0) else None
            calc = calc_buy(s["amount"] or 10000, equiv, s["etf_code"], FEE_PRESETS[CALC_FEE_PRESET]) if equiv else None
            real = real_buy(s["amount"] or 10000, px, s["etf_code"], FEE_PRESETS[REAL_FEE_PRESET])
            fill_id = db.stable_id(s["order_id"], exec_date, "etf_daily", round(px, 6), round(real["shares"], 6))
            if args.dry_run:
                stats["buy_confirmed"] += 1
                continue
            trigger_id = db.trigger_id_for(stage="settle", business_date=date, action="buy_confirm",
                                           signal_id=s["signal_id"], order_id=s["order_id"],
                                           attempt_key=fill_id, executor=ledger_executor(args))
            prev_trigger = previous_trigger_id(con, order_id=s["order_id"])
            fill = {
                "fill_id": fill_id, "order_id": s["order_id"], "trigger_id": trigger_id,
                "side": "buy", "fill_date": exec_date,
                "fill_time": "22:45", "price_kind": "open", "price_raw": px,
                "price_equiv": equiv, "accum_nav_ref": accum_ref, "raw_close_ref": close_ref,
                "raw_ref_date": s["signal_date"],
                "shares_calc": (calc or {}).get("shares"), "shares_real": real["shares"],
                "gross": (calc or {}).get("gross"), "commission": (calc or {}).get("commission"),
                "transfer_fee": (calc or {}).get("transfer_fee"),
                "stamp_tax": (calc or {}).get("stamp_tax"), "net": (calc or {}).get("net"),
                "fee_preset": CALC_FEE_PRESET,
                "fee_config": fee_config_json(real, calc or {}, REAL_FEE_PRESET, CALC_FEE_PRESET),
                # legacy provisional(executor=NULL)兜底同类面: 也必须落 active executor,
                # 不能跟着 CLI 的 --executor 走(否则 real 口径下这次 confirmed 会被视图隐藏)。
                "executor": (s["prev_executor"] or s["active_executor"]
                             or ledger_executor(args)),
                "source": "etf_daily", "source_ts": db.now_iso(), "quote_date": exec_date,
                "status": "confirmed", "supersedes_fill_id": s["prev_fill_id"],
                "correction_reason": "etf_daily 开盘价复核(open_0930/legacy 可回切口径)",
                "created_at": db.now_iso(),
                "execution_mode": (s["prev_exec_mode"] or sem.MODE_OPEN_0930),
                "price_source": "etf_daily_open",
                "price_time": "09:30", "bar_time": None,
                "fill_rule": "recheck_etf_open",
                "feasibility_status": sem.FEASIBILITY_UNVERIFIED_NO_BAR,
            }
            fill_inserted = db.insert_or_ignore(con, "sim_trade_fill", fill)
            if fill_inserted:
                stats["buy_confirmed"] += 1
            else:
                stats["skipped"] += 1
            link_fill = fill_id if fill_inserted else None
            _, ins = emit(
                t0, action="buy_confirm", status="filled" if fill_inserted else "skipped",
                reason="buy_confirmed" if fill_inserted else "duplicate_fill",
                trace_date=exec_date,
                attempt_key=fill_id, signal_id=s["signal_id"], order_id=s["order_id"],
                fill_id=link_fill, etf_code=s["etf_code"], etf_name=s["etf_name"], side="buy",
                action_time=iso_at(exec_date, STAGE_ACTION_TIME["buy_fill"]),
                qty=real["shares"], price_ref=px, price_kind="open", amount=s["amount"],
                signal_source=s["trigger_source"], signal_type=s["signal"],
                track_score=s["track_score"], decision=_decision_snapshot(s),
                snapshot=_position_snapshot(con), supersedes_trigger_id=prev_trigger,
                note=("复核 provisional → confirmed: etf_daily 开盘价" if fill_inserted
                      else "同一成交重跑, 幂等忽略"))
            stats["triggers"] += int(ins)
        # 2) 到期卖出结算: etf_daily close → confirmed(close 口径, 与 A 模式回测同源)
        # ⚠️ 不能用 p.closed=0 筛选: sell_order 阶段写过的 provisional 14:55 成交也会让 closed=1,
        # 用 closed=0 会永久跳过结算(provisional 永远升不了 confirmed)。正确判据 = 尚无 confirmed 卖出。
        sells = con.execute(
            "SELECT p.*, o.order_id, "
            "(SELECT e.executor FROM v_sim_signal_executor e WHERE e.signal_id=p.signal_id)"
            " AS active_executor, "
            "(SELECT f.fill_id FROM v_sim_fill_effective f WHERE f.order_id=o.order_id AND f.side='sell' "
            " ORDER BY CASE f.status WHEN 'confirmed' THEN 0 ELSE 1 END, f.created_at DESC LIMIT 1) AS prev_fill_id, "
            "(SELECT f.executor FROM v_sim_fill_effective f WHERE f.order_id=o.order_id AND f.side='sell' "
            " ORDER BY CASE f.status WHEN 'confirmed' THEN 0 ELSE 1 END, f.created_at DESC LIMIT 1) AS prev_executor "
            # R4(dual-executor 收敛): 同 signal 有 mock+real 两条卖单时,旧 JOIN 会为每条 order
            # 各确认一条卖出 fill(重复结算)。只取「属于当前 active executor」的卖单:
            # 有其它 executor 成交的卖单排除(与 v_sim_trade_position 同一口径);
            # 完全无成交的卖单没有 executor 列, 用创建该单的 trigger.executor 判归属;
            # legacy 无 trigger 行时回退 active executor。settle 用收盘价兜底正是为无成交单设计的。
            "FROM v_sim_trade_position p JOIN sim_trade_order o ON o.order_id = ("
            "  SELECT o2.order_id FROM sim_trade_order o2"
            "  WHERE o2.signal_id=p.signal_id AND o2.side='sell'"
            "    AND NOT EXISTS (SELECT 1 FROM v_sim_fill_effective f2"
            "                    WHERE f2.order_id=o2.order_id AND f2.side='sell'"
            "                      AND COALESCE(f2.executor,'sim') <> (SELECT e.executor"
            "                            FROM v_sim_signal_executor e WHERE e.signal_id=p.signal_id))"
            "    AND COALESCE((SELECT t.executor FROM sim_trade_trigger t"
            "                  WHERE t.order_id=o2.order_id AND t.action='sell'"
            "                  ORDER BY t.finished_at DESC, t.trigger_id DESC LIMIT 1),"
            "                 (SELECT e.executor FROM v_sim_signal_executor e"
            "                  WHERE e.signal_id=p.signal_id))"
            "        = (SELECT e.executor FROM v_sim_signal_executor e"
            "           WHERE e.signal_id=p.signal_id)"
            "  ORDER BY o2.created_at DESC, o2.order_id DESC LIMIT 1) "
            # R4 残留: 每个 signal 的持仓只应被 active executor 闭合一次。若同一 signal 另有一张
            # 同 executor 的无成交卖单(改价/改量留下的旧单),第二次 settle 会再次兜底确认 ⇒ 这里
            # 按「该 signal 已有 active executor 的 confirmed 卖出」直接收敛。
            "WHERE p.sell_due_date=? AND NOT EXISTS ("
            "  SELECT 1 FROM sim_trade_fill f WHERE f.order_id=o.order_id AND f.side='sell'"
            "  AND f.status='confirmed') AND NOT EXISTS ("
            "  SELECT 1 FROM sim_trade_fill f3 JOIN sim_trade_order o3 ON o3.order_id=f3.order_id"
            "  WHERE o3.signal_id=p.signal_id AND f3.side='sell' AND f3.status='confirmed'"
            "    AND COALESCE(f3.executor,'sim') = (SELECT e.executor"
            "          FROM v_sim_signal_executor e WHERE e.signal_id=p.signal_id))", (date,)).fetchall()
        for p in sells:
            t0 = db.now_iso()
            # 2026-11-21 F2: 无有效买入成交(或 0 份额)时拒绝结算卖出, 只记事件。
            if p["buy_fill_id"] is None or not p["buy_shares_real"] or p["buy_shares_real"] <= 0:
                if not args.dry_run:
                    db.record_event(con, "sell_skipped_no_fill", order_id=p["order_id"],
                                    signal_id=p["signal_id"],
                                    payload={"stage": "settle", "date": date,
                                             "reason": "no_valid_buy_fill",
                                             "buy_fill_id": p["buy_fill_id"],
                                             "buy_shares_real": p["buy_shares_real"]},
                                    source="sim_trade_trigger")
                    _, ins = emit(t0, action="sell_settle", status="skipped",
                                  reason="no_valid_buy_fill",
                                  attempt_key=f"no_valid_buy_fill:{date}:{p['etf_code']}",
                                  signal_id=p["signal_id"], order_id=p["order_id"],
                                  etf_code=p["etf_code"], etf_name=p["etf_name"], side="sell",
                                  action_time=iso_at(date, "15:00"), amount=p["amount"],
                                  signal_source=p["signal_source"], signal_type=p["signal"],
                                  track_score=p["track_score"], decision=_decision_snapshot(p),
                                  snapshot=_position_snapshot(con),
                                  note="没有有效买入成交, 拒绝结算卖出")
                    stats["triggers"] += int(ins)
                stats["skipped"] += 1
                continue
            bar = etf_bar(etf, p["etf_code"], date)
            if not bar or not bar.get("close"):
                if not args.dry_run:
                    db.record_event(con, "fill_failed", order_id=p["order_id"], signal_id=p["signal_id"],
                                    payload={"stage": "settle", "reason": "no_etf_daily_close",
                                             "date": date, "etf_code": p["etf_code"]},
                                    source="sim_trade_trigger")
                    _, ins = emit(t0, action="sell_settle", status="error",
                                  reason="no_etf_daily_close",
                                  attempt_key=f"no_etf_daily_close:{date}:{p['etf_code']}",
                                  signal_id=p["signal_id"], order_id=p["order_id"],
                                  etf_code=p["etf_code"], etf_name=p["etf_name"], side="sell",
                                  action_time=iso_at(date, "15:00"), qty=p["buy_shares_real"],
                                  amount=p["amount"], error_detail="etf_daily 缺该日收盘价",
                                  signal_source=p["signal_source"], signal_type=p["signal"],
                                  track_score=p["track_score"], decision=_decision_snapshot(p),
                                  snapshot=_position_snapshot(con),
                                  note="D+10 收盘结算缺 close")
                    stats["triggers"] += int(ins)
                stats["no_bar"] += 1
                continue
            px = float(bar["close"])
            accum_ref = bar.get("accum_nav")
            shares_calc = p["buy_shares_calc"] or p["buy_shares_real"] or 0
            # D+10 收盘等价值 = 当日 accum_nav(与 A 模式回测卖出同源); 未含滑点
            equiv = accum_ref
            calc = calc_sell(shares_calc, equiv, p["etf_code"], FEE_PRESETS[CALC_FEE_PRESET]) if equiv else None
            real = real_sell(p["buy_shares_real"] or 0, px, p["etf_code"], FEE_PRESETS[REAL_FEE_PRESET])
            fill_id = db.stable_id(p["order_id"], date, "etf_daily", round(px, 6), round(p["buy_shares_real"] or 0, 6))
            if args.dry_run:
                stats["sell_settled"] += 1
                continue
            trigger_id = db.trigger_id_for(stage="settle", business_date=date, action="sell_settle",
                                           signal_id=p["signal_id"], order_id=p["order_id"],
                                           attempt_key=fill_id, executor=ledger_executor(args))
            prev_trigger = previous_trigger_id(con, order_id=p["order_id"])
            fill = {
                "fill_id": fill_id, "order_id": p["order_id"], "trigger_id": trigger_id,
                "side": "sell", "fill_date": date,
                "fill_time": "22:45", "price_kind": "close", "price_raw": px,
                "price_equiv": equiv, "accum_nav_ref": accum_ref, "raw_close_ref": px,
                "raw_ref_date": date,
                "shares_calc": (calc or {}).get("shares", shares_calc),
                "shares_real": p["buy_shares_real"],
                "gross": (calc or {}).get("gross"), "commission": (calc or {}).get("commission"),
                "transfer_fee": (calc or {}).get("transfer_fee"),
                "stamp_tax": (calc or {}).get("stamp_tax"), "net": (calc or {}).get("net"),
                "fee_preset": CALC_FEE_PRESET,
                "fee_config": fee_config_json(real, calc or {}, REAL_FEE_PRESET, CALC_FEE_PRESET),
                # R4 残留: 无成交卖单兜底确认必须落在「当前 active executor」上(生产 settle
                # 默认不带 --executor, 原 ledger_executor(args)=sim 会让 real 持仓永远闭不上)。
                "executor": (p["prev_executor"] or p["active_executor"]
                             or ledger_executor(args)),
                "source": "etf_daily", "source_ts": db.now_iso(), "quote_date": date,
                "status": "confirmed", "supersedes_fill_id": p["prev_fill_id"],
                "correction_reason": "D+10 收盘价结算", "created_at": db.now_iso(),
                "execution_mode": mode,
                "price_source": "etf_daily_close",
                "price_time": "15:00", "bar_time": None,
                "fill_rule": "close_settle",
                "feasibility_status": sem.FEASIBILITY_UNVERIFIED_NO_BAR,
            }
            fill_inserted = db.insert_or_ignore(con, "sim_trade_fill", fill)
            if fill_inserted:
                stats["sell_settled"] += 1
                db.record_event(con, "settle", order_id=p["order_id"], signal_id=p["signal_id"],
                                payload={"stage": "settle", "date": date, "price_raw": px,
                                         "price_equiv": equiv}, source="sim_trade_trigger")
            else:
                stats["skipped"] += 1
            link_fill = fill_id if fill_inserted else None
            _, ins = emit(
                t0, action="sell_settle", status="filled" if fill_inserted else "skipped",
                reason="sell_settled_close" if fill_inserted else "duplicate_fill",
                attempt_key=fill_id, signal_id=p["signal_id"], order_id=p["order_id"],
                fill_id=link_fill, etf_code=p["etf_code"], etf_name=p["etf_name"], side="sell",
                action_time=iso_at(date, "15:00"), qty=p["buy_shares_real"], price_ref=px,
                price_kind="close", amount=p["amount"], signal_source=p["signal_source"],
                signal_type=p["signal"], track_score=p["track_score"],
                decision=_decision_snapshot(p), snapshot=_position_snapshot(con),
                supersedes_trigger_id=prev_trigger,
                note="D+10 收盘价结算卖出" if fill_inserted else "同一成交重跑, 幂等忽略")
            stats["triggers"] += int(ins)
        if not args.dry_run:
            db.record_event(con, "trigger_run", payload=stats, source="sim_trade_trigger")
            con.commit()
            try:
                flush_trigger_jsonl(args.log_dir, date, trigger_buffer)
            except OSError as exc:
                print(f"trigger JSONL 镜像失败(DB 已提交): {exc}", file=sys.stderr)
    finally:
        etf.close()
        con.close()
    if not args.dry_run:  # dry-run 零写: 统计行不落日志文件, 观测走 stdout(run_signal 同款)
        jsonl_log(args.log_dir, date, stats)
    return stats


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="A 模式信号触发模拟交易账本触发器")
    ap.add_argument("--stage", required=True, choices=("signal", "buy_fill", "sell_order", "settle"))
    ap.add_argument("--date", help="业务日期 YYYYMMDD(必填; signal=信号日 T, 其余=执行日)")
    ap.add_argument("--db", default="data/sim_trade.db")
    ap.add_argument("--data-dir", default="static-site/data")
    ap.add_argument("--plan-json", default=None)
    ap.add_argument("--s06-json", default=None)
    ap.add_argument("--etf-db", default="data/etf_national_team.db")
    ap.add_argument("--trade-dates", default="data/trade_dates.txt")
    ap.add_argument("--log-dir", default="data/logs")
    ap.add_argument("--prices-json", default=None, help="测试/调试用价格覆盖 {etf_code: price}")
    ap.add_argument("--exec-mode", default=None,
                    choices=(sem.MODE_QUOTE_AT_ACTION, sem.MODE_OPEN_0930,
                             sem.MODE_LIMIT_OPEN_FALLBACK_1455),
                    help="成交语义模式(默认 quote_at_action=时点现价; open_0930=旧开盘价口径可回切; "
                         "limit_open_fallback_1455=限价@开盘+14:55兜底; 契约见 scripts/exec_semantics.py)")
    ap.add_argument("--bars-json", default=None,
                    help="分钟 bar 注入 {etf_code: [{time,open,high,low,close,volume}]}(测试/离线撮合; "
                         "缺省时 quote/limit 模式经新浪 5 分钟线 HTTP 实拉)")
    ap.add_argument("--fill-on-submit", action="store_true",
                    help="limit 模式子假设: 挂单即按开盘价成交(默认 False=仅回落后成交)")
    ap.add_argument("--max-volume-ratio", type=float, default=None,
                    help="参与率上限(成交份额 <= bar volume × 该比值; 默认关闭, 仅字段/测试在位)")
    ap.add_argument("--truncate-to", default=None, help="防前视截断: 忽略晚于该日的数据(测试用)")
    ap.add_argument("--executor", choices=EXECUTOR_CHOICES, default="mock",
                    help="成交来源: mock=确定性模拟客户端(默认, 账本 executor=sim)/"
                         "real=真实券商客户端(未配置 fail-closed)")
    ap.add_argument("--scenario", default="low_open",
                    help="mock 场景名(scripts/broker/scenarios.json; 默认 low_open)")
    ap.add_argument("--mock-state", default=None,
                    help="mock 账户状态文件(默认 <db>.mock_broker.json)")
    ap.add_argument("--notify-dry-run", action="store_true",
                    help="执行告警走 notify.py --dry-run(打桩输出, 不真发)")
    ap.add_argument("--etf-open-cap", type=float, default=None,
                    help="单 ETF 未平仓累计买入金额上限(元),默认 20000(2 笔×1 万;"
                         "docs/kelly/analysis/same-etf-consecutive-signal-20261228.md)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="跳过 SIM_TRADE_ENABLED=1 生产开关")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.date:
        ap.error("--date 必填")
    args.plan_json = args.plan_json or str(Path(args.data_dir) / "nextday_plan.json")
    args.s06_json = args.s06_json or str(Path(args.data_dir) / "kelly_mode_s06_state.json")
    if not _require_enabled(args):
        print("SIM_TRADE_ENABLED != 1: 生产写库关闭(手动执行请加 --force)", file=sys.stderr)
        return 0
    fn = {"signal": run_signal, "buy_fill": run_buy_fill,
          "sell_order": run_sell_order, "settle": run_settle}[args.stage]
    if args.dry_run:
        stats = fn(args)
    else:
        # 批 3b ⑤: 同一 sim_trade.db 只允许一个写阶段进程; 抢不到锁 → exit 3(不排队不交错写)。
        with sim_file_lock.acquire(args.db) as ok:
            if not ok:
                print(f"FAIL: 另一个进程正在写 {args.db}(锁 {args.db}.lock); 本轮退出",
                      file=sys.stderr)
                return 3
            stats = fn(args)
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
