#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sim_trade_result.py — 仿真链「业务结果」对账看门狗(P0-1, 2026-12-23)。

【为什么需要它(病灶, 2026-12-23 事故)】
  既有 `check_sim_trade_days.py` 只判「四阶段有没有跑」——它只看 `sim_trade_event` 里有没有
  `trigger_run` 事件, **不判 payload 业务量**。2026-12-23 09:50 实测: buy_fill 的 trigger_run
  payload 是 `signals=0 / orders=0 / fills=0`, 任务 exit 0 → 监控判「健康」, 但当天计划里明明
  有买入(159059), 结果既没有定格 signal、也没有成交。`check_sim_trade_fills.py` 只在有成交时
  才通知, 零成交天然静默(`:335-337` 无新成交 → exit 0 零输出)。**全仓没有任何脚本同时消费
  「期望买入计划」与「仿真账本 signal/fill」两头** ⇒ 「计划要买、账本空、系统判健康」的告警盲区。
  本检查器就是补这条链: 期望(计划) → 定格(signal) → 成交(fill) 逐标的对账。

【判定口径(三方对账, 全部以 DB/产物权威)】
  · 业务日 D = 计划里的买入执行日(= auto_trade_steps 的 date / nextday_plan 的 buy_date,
    也 = sim_trade_signal.exec_date)。
  · **期望买入 expected**:
      - 主源 `static-site/data/auto_trade_steps.json`: `steps[]` 中 `date==D 且 action=="buy"`
        的条目, 按 etf_code 去重(seq1/2/3 三个档位属同一标的, 只算 1 笔);保留 backfilled 标记。
      - 交叉核对 `static-site/data/nextday_plan.json`: `plan[]` 中 `buy_date==D` 的条目并集
        (计划变更/步骤表缺行时兜住);两头都取不到且计划明确 empty → expected=0 不告警。
      - `--as-of` 时, 步骤按 `updated_at <= as_of` 过滤, 防「事后回填把期望补出来」;
        时间戳缺失/不可解析 → 保留该条(宁可报, 不静默)。
  · **实际定格 signals**: `v_sim_signal_effective` 视图, `exec_date==D`, `frozen_at<=as_of`。
  · **实际成交 fills**: `v_sim_fill_effective` JOIN `sim_trade_order`, `order.side=='buy'` 且
    `fill.fill_date==D`, `fill.created_at<=as_of`。
  · **失败事件(合法失败, 不重复告警)**: `sim_trade_event` 中 `fill_failed`(含 reason=no_price/
    broker_error/broker_rejected 等)与 `limit_pending`(限价单在途, 待 22:50 settle 判定),
    通过 order→signal 归到 `exec_date==D` 的标的; `event_at<=as_of`。
  · **判定(逐标的)**:
      1) 期望里有该 etf, 但 D 日无有效 signal ⇒ critical `sim_result_signal_missing|D|code`;
      2) 有 signal(或期望)但 D 日无买入 fill, 且该标的当天**没有**失败事件/在途事件
         ⇒ critical `sim_result_fill_missing|D|code`(含「部分成交未完成」: N 期望只成交 M<N);
      3) expected==0 且无任何 signal ⇒ 空计划, 不告警(rc=0);
      4) 有合法失败事件(如取不到价)→ 本检查器不重复告警(由 triggers 自身 price_unavailable
         通道负责), 避免双报。
  · **`--as-of <ISO>`**: 只看该时点前写入的记录(signal.frozen_at / fill.created_at /
    event.event_at / steps.updated_at 全 <= as_of), 并作为 now 判定是否到点——
    防「人工补跑把历史修绿」掩盖事故(事故回放用例 ⑤)。缺省不截断(=实时视图)。
  · **时间门控**: D 日 10:05(buy_fill 09:50 + GRACE 15min)后才判; schedule_monitor 每 15min
    一拍, 从 10:05 起每轮轻量重判(仅 4 条只读 SQL + 小 JSON), 6h 去重防轰炸; 15:20 后仍重判,
    填补「上午漏拍/成交晚到」的窗口。默认 D = 最近的「已过 10:05」交易日;`--date` 显式指定。
  · **边界诚实**: 本检查器只判「计划→定格→成交」这一条买入链的**业务量**, 不判价格是否真实
    可成交(归 L65/execution-semantics-contract)、不自动补跑。计划源自身失败
    (22:30 nextday_plan 生成失败)由其自身通道告警; 本检查器在「步骤表缺失/为空 且
    nextday_plan 非当日」时 rc=2(见【输出】), 不把读不到/写坏当空计划。

【卖出侧对账(#427, 2026-12-24 补「D+10 计划卖出但零成交仍判健康」盲区)】
  病灶: `check_sell_due_reminder.py` 只在到期日 14:50 提醒人工确认, 不验证 settle(22:50)后
  到底有没有成交; 12-23 真实链 position_insufficient 卖出失败即此缝。卖出侧与买入侧共用
  同一条「期望→实际→合法失败」三方对账, 只是时点与来源不同:
  · **到期日 S** = `sim_trade_signal.sell_due_date`; 判定门控 `SELL_CHECK_AFTER=15:05`
    (sell_order 14:55 + 10min 余量; 任务书允许 14:58 后, 这里留到 15:05 防 14:55 阶段
    仍在事务中提交前误判)。默认 S = 最近的「已过 15:05」交易日: 15:05 前判上一交易日
    (此时该日 settle 22:50 已完成, 是终态), 15:05 后判当日; `--date` 显式补判历史日。
  · **期望卖出(expected_sell)**:
      - **权威源 `sim_trade_signal`**: `sell_due_date==S` 的有效 signal(未被 supersede);
        `--as-of` 时 `frozen_at<=as_of`(观测时点后定格的行不算当时应有)。
      - **补充源 `auto_trade_steps.json`**: `action=="sell" 且 sell_date==S` 且状态仍是
        未落定(pending/submitted/partial/partial_filled)的行; **仅当该 etf 在 sim 账本里
        出现过**(任何 signal)才纳入——真实执行链(nextday_exec)与仿真账本是两套账, 只属于
        真实链的卖出行由 nextday_exec 自身通道负责, 不在此重复报假警。steps 的 status 无
        sim 侧回写(Phase1 人工), 因此它只作「计划侧补充期望」, 不作为「已卖出」证据。
  · **实际卖出成交 fills_sell**: `v_sim_fill_effective` 等价口径——`sim_trade_fill` JOIN
    `sim_trade_order` 且 `order.side=='sell'`、`fill.fill_date==S`、
    `status IN ('confirmed','provisional')`, 未被 supersede; `created_at<=as_of`。
  · **合法失败/在途事件(不重复告警)**: 经 order→signal 归到 `sell_due_date==S` 的标的,
    `event_at<=as_of`, 事件类型 = `fill_failed`(含 broker_rejected/broker_unfilled/
    broker_error/no_etf_daily_close 与 position_insufficient 类拒单)、`price_unavailable`
    (14:55 引擎不成交等待 22:50 settle)、`limit_pending`(限价在途)、`sell_skipped_no_fill`
    (无有效买入 = 持仓不足前提)、`sell_partial`; 以及 `sim_trade_trigger` 中
    `business_date==S 且 action IN ('sell','sell_settle') 且 status IN
    ('skipped','rejected','error')` 的触发行(`finished_at<=as_of`)。这些说明「账本已记下
    失败原因或仍在途」, 卖链不是静默, 由对应阶段自身通道负责。
  · **判定(逐标的)**: 到期卖出期望里有该 etf, 但 S 日无有效卖出成交, 且当天**没有任何**
    上述失败/在途事件 ⇒ critical `sim_result_sell_missing|S|code`(「计划卖出、零成交、系统
    判健康」)。有成交 / 有合法失败事件 ⇒ 不报。S 早于账本起始日 `SIM_LEDGER_FIRST_EXEC_DATE`
    ⇒ 跳过(账本未开始记账, 强判会刷历史假警)。
  · **与买入侧关系**: 两侧各自独立判定、共用一次 DB 读与一次 notify 链路; 输出同时给
    `date=`(买入业务日)与 `sell_date=`(到期日)。买入侧「期望源不可用」(steps 空/坏且
    nextday_plan 非当日)时整轮 rc=2 不判任何一侧(宁可卡住不报绿; 计划源自身失败由其通道
    告警, 不会长期持续)。卖出侧本身不依赖计划源, 账本即权威; 其唯一补充源 steps 缺失只降级
    为「无补充期望」, 不影响判定。
  · **边界诚实(卖出侧)**: 只判「到期日有没有成交/有没有失败记录」, 不判成交价是否可成交
    (归 L65)、不判卖后持仓/费用对不对、不自动补卖; steps 里的 `done` 不当作 sim 已成交;
    真实执行链(nextday_exec)的卖单状态不在本检查器范围。

【告警(四元组, 见 docs/ops/alert-checker-registry-20261015.md)】
  · 默认 tier = critical(`notify.py --severe` 直发; 业务结果缺失是用户能直接感知的事故);
  · dedup window = 21600s(6h), dedup key = `sim_result_signal_missing|{date}|{code}` /
    `sim_result_fill_missing|{date}|{code}` / `sim_result_sell_missing|{date}|{code}`
    (逐标的独立; 同一天首报后复查不再轰炸);
  · 聚合域 = `plan`(次日计划/模拟交易运行面);
  · 首报策略 = 首报必达(新 key 直发; 发送成功才由 notify.py 落去重窗, 未真发出下轮重试).
  **默认 dry 只打印, `--notify` 才真发**(§18 L48: 真发链路先打桩; 自测用 --notify-script 指桩)。
  落签判据 = `notify_sent.py`(真实路由结果, 不看 rc)。
  不发「恢复邮件」(告警消失即自然不再发, 与 check_sim_trade_days.py 同口径)。
  **§5.3.1 三样(卖出侧新增条款)**: ①来源锚点 = 2026-12-23 真实链 position_insufficient
  卖出失败 + #420 实施发现(任务 #427); ②可机检 = `scripts/tests/test_sim_sell_result_check_20261224.py`
  正反例(挂 CI pytest); ③复审期限 = 项目类(仿真账本/到期卖出规则变更时复审)。

【输入依赖】
  `--repo`(默认 pick_repo.data_root())→ `<repo>/data/sim_trade.db`(只读 URI)
  + `<repo>/data/trade_dates.txt` + `<repo>/static-site/data/auto_trade_steps.json`
  + `<repo>/static-site/data/nextday_plan.json`。
【输出】stdout 判定行; exit 0=健康/空计划/未到点 / 1=业务异常(已告警) / 2=无法判定。
  期望源「步骤表缺失或为空 且 nextday_plan 非当日」→ rc=2(不把读不到/写坏当空计划);
  检查器自身未捕获异常也收成 rc=2(不让 traceback 逃逸成 exit=1 被调度链误判「已告警」)。
【用法】
  python3 scripts/check_sim_trade_result.py                     # dry, 最近已到点交易日(买入+卖出)
  python3 scripts/check_sim_trade_result.py --notify            # 真发(critical 直发)
  python3 scripts/check_sim_trade_result.py --date 20261223 --as-of 2026-12-23T10:05:00+08:00
  python3 scripts/check_sim_trade_result.py --date 20261223 --now 2026-12-23T15:20:00+08:00
  # 卖出侧单独补判某到期日(15:05 后或次一交易日 15:05 前)
  python3 scripts/check_sim_trade_result.py --date 20261224 --now 2026-12-24T15:10:00+08:00
溯源: 2026-12-23 RCA(P0-1)「计划有买入但仿真零定格/零成交, 系统判健康」。
"""
from __future__ import annotations

import argparse
import json
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源
import sqlite3
import subprocess
import sys
import traceback
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).absolute().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)

TZ_NAME = "Asia/Shanghai"
# 仿真账本首个可对账 exec_date: sim-trade timer 2026-11-28 登记上线, 首个 signal 定格在
# 2026-11-30(周一)22:45, 对应 exec_date=下一交易日 2026-12-01。早于该日的 D 不判
# (账本尚未开始记账, 计划≠应有 signal, 强判会给历史日刷假告警)。
SIM_LEDGER_FIRST_EXEC_DATE = "20261201"
CHECK_AFTER = "10:05"          # buy_fill 09:50 + GRACE 15min
SELL_CHECK_AFTER = "15:05"     # sell_order 14:55 + GRACE 10min(#427; 14:58 后判, 留余量防阶段未提交)
DEFAULT_DEDUP_WINDOW = 21600   # 6h: 同一天 10:05 首报后 15:20 复查不再轰炸
FAILURE_EVENT_TYPES = ("fill_failed", "limit_pending")
# 卖出侧「合法失败/在途」事件: 命中即说明卖链已记录原因, 本检查器不重复告警(#427)
SELL_EVENT_TYPES = ("fill_failed", "limit_pending", "price_unavailable",
                    "sell_skipped_no_fill", "sell_partial")
SELL_EXPLAINED_TRIGGER_STATUSES = ("skipped", "rejected", "error")
SELL_OPEN_STATUSES = ("pending", "submitted", "partial", "partial_filled")


def _localtz():
    try:
        from zoneinfo import ZoneInfo  # py>=3.9
        return ZoneInfo(TZ_NAME)
    except Exception:  # noqa: BLE001 - 退化到固定 +08:00, 不因 tzdata 缺失而无法判定
        return timezone(timedelta(hours=8))


TZ = _localtz()


def parse_dt(raw: str | None) -> datetime | None:
    """解析 ISO 时间到本地时区; 无时区按 Asia/Shanghai; 失败返回 None(调用方决定保守方向)。"""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def parse_now(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(TZ)
    dt = parse_dt(raw)
    if dt is None:
        raise ValueError(f"--now/--as-of 时间无法解析: {raw!r}")
    return dt


def load_trading_dates(path: Path) -> list[str]:
    """读交易日历, 只保留 8 位数字并去重排序; 文件缺失/空 → 调用方判 rc=2。"""
    if not path.is_file():
        raise FileNotFoundError(f"交易日历不存在: {path}")
    dates = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if len(s) == 8 and s.isdigit():
            dates.append(s)
    if not dates:
        raise ValueError(f"交易日历为空: {path}")
    return sorted(set(dates))


def _read_json(path: Path) -> dict | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _pick_existing(*candidates: Path) -> Path:
    """多个候选路径取第一个存在的(生成器同时写 static-site/data 与 data/ 两处, 兼容双布局)。"""
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


def steps_expected(path: Path, date: str, as_of: datetime | None) -> dict[str, dict] | None:
    """从 auto_trade_steps.json 取 `date==D 且 action==buy` 的期望标的(按 etf_code 去重)。

    返回 {etf_code: {"name": str, "backfilled_only": bool}}; 文件缺失/坏 → None(调用方降级)。
    `--as-of` 时 updated_at 晚于 as_of 的条目排除(事后回填不改变事故时点的期望);
    updated_at 缺失/不可解析 → 保留(宁可报, 不静默)。
    """
    doc = _read_json(path)
    if doc is None or not isinstance(doc.get("steps"), list):
        return None
    out: dict[str, dict] = {}
    for st in doc["steps"]:
        if not isinstance(st, dict):
            continue
        if str(st.get("date") or "") != date:
            continue
        if str(st.get("action") or "") != "buy":
            continue
        code = str(st.get("etf_code") or "").strip()
        if not code:
            continue
        if as_of is not None:
            upd = parse_dt(st.get("updated_at"))
            if upd is not None and upd > as_of:
                continue
        rec = out.setdefault(code, {"name": str(st.get("etf_name") or ""),
                                    "backfilled_only": True})
        # 同一标的只要有一条非回填行, 就视为「当日真实计划的期望」而非历史回填
        rec["backfilled_only"] = rec["backfilled_only"] and bool(st.get("backfilled"))
    return out


def plan_expected(path: Path, date: str) -> tuple[dict[str, dict] | None, dict]:
    """从 nextday_plan.json 交叉核对 `buy_date==D` 的条目。返回 (codes|None, meta)。"""
    doc = _read_json(path)
    if doc is None:
        return None, {"available": False}
    plan = doc.get("plan") if isinstance(doc.get("plan"), list) else []
    out: dict[str, dict] = {}
    for it in plan:
        if not isinstance(it, dict):
            continue
        if str(it.get("buy_date") or "") != date:
            continue
        code = str(it.get("etf_code") or "").strip()
        if code:
            out[code] = {"name": str(it.get("etf_name") or "")}
    return out, {"available": True, "plan_date": str(doc.get("date") or ""),
                 "empty": bool(doc.get("empty")), "buy_date": date}


def collect_signals(con: sqlite3.Connection, date: str,
                    as_of: datetime | None) -> dict[str, dict]:
    """D 日有效定格 signal(按 etf_code 聚合)。as_of 只看该时点前写入(frozen_at<=as_of)。

    「有效」= 未被**同一观测时点内可见的**新行 supersede(等价 v_sim_signal_effective,
    但不依赖视图存在, 兼容尚未建视图的旧库)。as_of 语义: 观测时点之后才写入的 supersede 行
    不该把当时有效的旧行顶掉(否则「盘后换了计划」会被误判成事故时点零定格)。
    """
    rows = con.execute(
        "SELECT etf_code, signal_id, frozen_at, supersedes_signal_id "
        "FROM sim_trade_signal WHERE exec_date=?", (date,)).fetchall()
    visible = []
    for code, signal_id, frozen_at, supersedes in rows:
        if as_of is not None:
            frozen = parse_dt(frozen_at)
            if frozen is not None and frozen > as_of:
                continue
        visible.append((str(code or ""), str(signal_id), supersedes))
    superseded_ids = {s for _c, _sid, s in visible if s}
    out: dict[str, dict] = {}
    for code, signal_id, _sup in visible:
        if not code or signal_id in superseded_ids:
            continue
        out.setdefault(code, {"signal_ids": []})["signal_ids"].append(signal_id)
    return out


def collect_buy_fills(con: sqlite3.Connection, date: str,
                      as_of: datetime | None) -> dict[str, dict]:
    """D 日有效买入成交(按 etf_code 聚合)。as_of 只看该时点前写入(fill.created_at<=as_of)。"""
    rows = con.execute(
        "SELECT o.etf_code, f.fill_id, f.created_at, f.price_raw, f.shares_real, "
        "       f.supersedes_fill_id "
        "FROM sim_trade_fill f JOIN sim_trade_order o ON o.order_id=f.order_id "
        "WHERE o.side='buy' AND f.fill_date=? AND f.status IN ('confirmed','provisional')",
        (date,)).fetchall()
    visible = []
    for code, fill_id, created_at, price, shares, supersedes in rows:
        if as_of is not None:
            created = parse_dt(created_at)
            if created is not None and created > as_of:
                continue
        visible.append({"code": str(code or ""), "fill_id": str(fill_id),
                        "price": price, "shares": shares, "supersedes": supersedes})
    superseded_ids = {r["supersedes"] for r in visible if r["supersedes"]}
    out: dict[str, dict] = {}
    for r in visible:
        if not r["code"] or r["fill_id"] in superseded_ids:
            continue
        out.setdefault(r["code"], {"fills": []})["fills"].append(
            {"fill_id": r["fill_id"], "price": r["price"], "shares": r["shares"]})
    return out


def collect_failure_events(con: sqlite3.Connection, date: str,
                           as_of: datetime | None) -> dict[str, list[str]]:
    """D 日与买入相关的失败/在途事件(按 etf_code) → {code: [event_type,...]}。

    通过 order→signal 归到 exec_date==D 的标的; payload 里有 etf_code 的行也认。
    """
    out: dict[str, list[str]] = {}
    placeholders = ",".join("?" for _ in FAILURE_EVENT_TYPES)
    rows = con.execute(
        "SELECT COALESCE(o.etf_code, ''), e.event_type, e.event_at, e.payload "
        "FROM sim_trade_event e "
        "LEFT JOIN sim_trade_order o ON o.order_id=e.order_id "
        "LEFT JOIN sim_trade_signal s ON s.signal_id=COALESCE(o.signal_id, e.signal_id) "
        f"WHERE e.event_type IN ({placeholders}) "
        "AND (s.exec_date=? OR (e.payload LIKE ? AND e.payload LIKE ?))",
        (*FAILURE_EVENT_TYPES, date, f'%"date": "{date}"%',
         '%"stage": "buy_fill"%')).fetchall()
    for etf_code, event_type, event_at, payload in rows:
        if as_of is not None:
            at = parse_dt(event_at)
            if at is not None and at > as_of:
                continue
        code = str(etf_code or "")
        if not code and payload:
            try:
                code = str(json.loads(payload).get("etf_code") or "")
            except ValueError:
                code = ""
        if code:
            out.setdefault(code, []).append(str(event_type))
    return out


def evaluate(expected: set[str], signals: dict[str, dict], fills: dict[str, dict],
             failures: dict[str, list[str]], date: str,
             backfilled_only: frozenset[str] = frozenset()) -> dict:
    """纯判定(无 IO): 返回 {alerts:[{kind,code,key,subject,detail}], stats...}。"""
    signal_codes = set(signals)
    fill_codes = set(fills)
    codes = sorted(expected | signal_codes)
    alerts = []
    for code in codes:
        in_expected = code in expected
        if in_expected and code not in signal_codes:
            key = f"sim_result_signal_missing|{date}|{code}"
            bf_note = ("\n注意: 该期望只来自历史回填链(backfilled=true), 不是当日实时生成的计划;"
                       " 若确认当日并无实时买入计划, 请核对 nextday_plan.json。"
                       if code in backfilled_only else "")
            alerts.append({
                "kind": "signal_missing", "code": code, "key": key,
                "subject": f"[告警] 仿真链零定格: {date} 计划买入 {code} 无 signal",
                "detail": (
                    f"业务日 {date} 的计划(auto_trade_steps/nextday_plan)要求买入 {code}, "
                    f"但仿真账本 sim_trade_signal 没有该日有效定格(exec_date={date})。\n"
                    f"大概率 signal 阶段(22:45)漏跑/失败, 或 nextday_plan 与步骤表不一致。\n"
                    f"请查 systemctl status 'trade-sim-trade@signal.service' 与 "
                    f"data/logs/sim_trade_systemd.log, 并核对 static-site/data/nextday_plan.json。"
                    f"{bf_note}\n"
                    f"dedup_key={key}"),
            })
            continue
        if code in fill_codes:
            continue
        if failures.get(code):
            continue  # 合法失败/在途(取不到价/限价在途/拒单) → 由 triggers 自身通道负责, 不双报
        key = f"sim_result_fill_missing|{date}|{code}"
        alerts.append({
            "kind": "fill_missing", "code": code, "key": key,
            "subject": f"[告警] 仿真链零成交: {date} {code} 有信号无成交",
            "detail": (
                f"业务日 {date} 的 {code} 在仿真账本有定格 signal"
                f"(或计划要求买入), 但没有买入成交"
                f"(sim_trade_fill fill_date={date}, side=buy), 且当天没有 fill_failed/"
                f"limit_pending 等失败或未完成事件 ⇒ 静默未完成。\n"
                f"期望买入 {len(expected)} 笔, 实际成交 {len(fill_codes)} 笔。\n"
                f"请查 systemctl status 'trade-sim-trade@buy_fill.service' 与 "
                f"data/logs/sim_trade_systemd.log。\n"
                f"dedup_key={key}"),
        })
    return {
        "alerts": alerts,
        "expected": len(expected),
        "signals": len(signal_codes),
        "fills": len(fill_codes),
        "failure_codes": len(failures),
        "ok": not alerts,
        "codes": codes,
    }


def collect_sell_positions(con: sqlite3.Connection, date: str,
                           as_of: datetime | None) -> dict[str, dict]:
    """S 日到期卖出期望(按 etf_code 聚合)。权威源 = sim_trade_signal.sell_due_date==S。

    「有效」口径与 collect_signals 相同: 未被**同一观测时点内可见的**新行 supersede。
    as_of 语义也相同: 观测时点后才写入的冻结/supersede 行不改变当时应有的期望。
    """
    rows = con.execute(
        "SELECT etf_code, etf_name, signal_id, frozen_at, supersedes_signal_id "
        "FROM sim_trade_signal WHERE sell_due_date=?", (date,)).fetchall()
    visible = []
    for code, name, signal_id, frozen_at, supersedes in rows:
        if as_of is not None:
            frozen = parse_dt(frozen_at)
            if frozen is not None and frozen > as_of:
                continue
        visible.append((str(code or ""), str(name or ""), str(signal_id), supersedes))
    superseded_ids = {s for _c, _n, _sid, s in visible if s}
    out: dict[str, dict] = {}
    for code, name, signal_id, _sup in visible:
        if not code or signal_id in superseded_ids:
            continue
        rec = out.setdefault(code, {"signal_ids": [], "name": name})
        rec["signal_ids"].append(signal_id)
        if name and not rec["name"]:
            rec["name"] = name
    return out


def collect_ledger_codes(con: sqlite3.Connection) -> set[str]:
    """账本里出现过的全部 etf_code(用于把 auto_trade_steps 卖出行限定在仿真宇宙内)。"""
    rows = con.execute("SELECT DISTINCT etf_code FROM sim_trade_signal").fetchall()
    return {str(r[0]) for r in rows if r[0]}


def steps_sell_expected(path: Path, date: str,
                        as_of: datetime | None) -> dict[str, dict]:
    """auto_trade_steps.json 中 `sell_date==S` 且状态未落定的卖出行(补充期望源)。

    文件缺失/坏 → {} (卖出侧以账本为权威, 缺步骤表不影响判定)。
    `--as-of` 时 updated_at 晚于 as_of 的行排除(事后回填不改变当时期望);
    status 缺省视为未落定; done/filled/failed 等终态不纳入。
    """
    doc = _read_json(path)
    if doc is None or not isinstance(doc.get("steps"), list):
        return {}
    out: dict[str, dict] = {}
    for st in doc["steps"]:
        if not isinstance(st, dict) or str(st.get("action") or "") != "sell":
            continue
        sell_date = str(st.get("sell_date") or st.get("date") or "")
        if sell_date != date:
            continue
        status = str(st.get("status") or "")
        if status and status not in SELL_OPEN_STATUSES:
            continue
        code = str(st.get("etf_code") or "").strip()
        if not code:
            continue
        if as_of is not None:
            upd = parse_dt(st.get("updated_at"))
            if upd is not None and upd > as_of:
                continue
        out.setdefault(code, {"name": str(st.get("etf_name") or ""), "status": status})
    return out


def collect_sell_fills(con: sqlite3.Connection, date: str,
                       as_of: datetime | None) -> dict[str, dict]:
    """S 日有效卖出成交(按 etf_code 聚合); as_of 只看该时点前写入的 fill。

    ⚠️ 排除 `price_kind='mark'` 的未平仓估值标记(sim_trade_backfill --mark-open 写的
    side='sell' provisional 行): 它不是真实卖出(v_sim_trade_position 的 closed 口径同样
    排除 mark), 计入会把「没卖」误判成「卖了」= 假绿。
    """
    rows = con.execute(
        "SELECT o.etf_code, f.fill_id, f.created_at, f.price_raw, f.shares_real, "
        "       f.supersedes_fill_id "
        "FROM sim_trade_fill f JOIN sim_trade_order o ON o.order_id=f.order_id "
        "WHERE o.side='sell' AND f.fill_date=? AND f.status IN ('confirmed','provisional') "
        "AND f.price_kind <> 'mark'",
        (date,)).fetchall()
    visible = []
    for code, fill_id, created_at, price, shares, supersedes in rows:
        if as_of is not None:
            created = parse_dt(created_at)
            if created is not None and created > as_of:
                continue
        visible.append({"code": str(code or ""), "fill_id": str(fill_id),
                        "price": price, "shares": shares, "supersedes": supersedes})
    superseded_ids = {r["supersedes"] for r in visible if r["supersedes"]}
    out: dict[str, dict] = {}
    for r in visible:
        if not r["code"] or r["fill_id"] in superseded_ids:
            continue
        out.setdefault(r["code"], {"fills": []})["fills"].append(
            {"fill_id": r["fill_id"], "price": r["price"], "shares": r["shares"]})
    return out


def collect_sell_explanations(con: sqlite3.Connection, date: str,
                              as_of: datetime | None) -> dict[str, list[str]]:
    """S 日卖出侧失败/在途记录(按 etf_code) → {code: [event/trigger,...]}。

    事件经 order→signal 归到 sell_due_date==S 的标的; payload 里带 sell 阶段与当日 date
    的行也认(无 order 关联的兜底)。触发行按 business_date==S + sell action 归集。
    """
    out: dict[str, list[str]] = {}
    placeholders = ",".join("?" for _ in SELL_EVENT_TYPES)
    # ⚠️ 必须把事件限定在「卖单」上: 买入的 fill_failed(buy_fill 阶段)也会经 order→signal
    # 关联到 sell_due_date==S 的同一 signal, 若只按 sell_due_date 关联, 10 天前的买入失败
    # 会被误当成卖出侧「已记录原因」而掩盖真静默。判据 = 卖单(order.side='sell') 或 payload
    # 明确是 sell 阶段事件; 无 order 的卖出事件(sell_skipped_no_fill)走 payload 兜底。
    rows = con.execute(
        "SELECT COALESCE(o.etf_code, ''), e.event_type, e.event_at, e.payload "
        "FROM sim_trade_event e "
        "LEFT JOIN sim_trade_order o ON o.order_id=e.order_id "
        "LEFT JOIN sim_trade_signal s ON s.signal_id=COALESCE(o.signal_id, e.signal_id) "
        f"WHERE e.event_type IN ({placeholders}) "
        "AND ((o.side='sell' AND s.sell_due_date=?) "
        "     OR (e.payload LIKE ? AND e.payload LIKE ?))",
        (*SELL_EVENT_TYPES, date, f'%"date": "{date}"%', '%"stage": "sell%')).fetchall()
    for etf_code, event_type, event_at, payload in rows:
        if as_of is not None:
            at = parse_dt(event_at)
            if at is not None and at > as_of:
                continue
        code = str(etf_code or "")
        if not code and payload:
            try:
                code = str(json.loads(payload).get("etf_code") or "")
            except ValueError:
                code = ""
        if code:
            out.setdefault(code, []).append(str(event_type))
    tstatus = ",".join("?" for _ in SELL_EXPLAINED_TRIGGER_STATUSES)
    trows = con.execute(
        "SELECT etf_code, status, finished_at FROM sim_trade_trigger "
        "WHERE business_date=? AND action IN ('sell','sell_settle') "
        f"AND status IN ({tstatus})",
        (date, *SELL_EXPLAINED_TRIGGER_STATUSES)).fetchall()
    for etf_code, status, finished_at in trows:
        if as_of is not None:
            at = parse_dt(finished_at)
            if at is not None and at > as_of:
                continue
        code = str(etf_code or "")
        if code:
            out.setdefault(code, []).append(f"trigger_{status}")
    return out


def evaluate_sell(ledger_expected: dict[str, dict], steps_expected: dict[str, dict],
                  ledger_codes: set[str], fills: dict[str, dict],
                  explanations: dict[str, list[str]], date: str) -> dict:
    """纯判定(无 IO): 卖出侧到期日对账。返回 {alerts, expected, fills, ok...}。"""
    codes = set(ledger_expected)
    # steps 卖出行只纳入「sim 账本里出现过的标的」: 纯真实链(steps)的卖单由 nextday_exec
    # 自身通道负责, 拿 sim 账本判它必报假警(两套账不同源)。
    for code in steps_expected:
        if code in ledger_codes:
            codes.add(code)
    alerts = []
    for code in sorted(codes):
        if code in fills:
            continue
        if explanations.get(code):
            continue  # 合法失败/在途(拒单/持仓不足/限价在途/等结算) → 由对应阶段通道负责
        key = f"sim_result_sell_missing|{date}|{code}"
        name = ((ledger_expected.get(code) or {}).get("name")
                or (steps_expected.get(code) or {}).get("name") or "")
        name_txt = f" {name}" if name else ""
        src = "sim 账本 sell_due_date" if code in ledger_expected else "auto_trade_steps 卖出行"
        step_note = ""
        if code in steps_expected and code not in ledger_expected:
            step_note = (f"\n计划步骤表 auto_trade_steps 该卖出行状态="
                         f"{steps_expected[code].get('status') or '未标'}(未落定)。")
        alerts.append({
            "kind": "sell_missing", "code": code, "key": key,
            "subject": f"[告警] 仿真链卖链零成交: {date} {code}{name_txt} 到期卖出未成交",
            "detail": (
                f"到期日 {date} 的 {code}{name_txt} 应卖出(来源: {src}), 但仿真账本没有"
                f"该日有效卖出成交(sim_trade_fill fill_date={date}, side=sell), 且当天"
                f"没有任何失败/在途记录(fill_failed/price_unavailable/limit_pending/"
                f"sell_skipped_no_fill/sell_partial 事件, 或 sell/sell_settle 触发行"
                f" skipped/rejected/error)⇒ 卖出链静默未完成。{step_note}\n"
                f"请查 systemctl status 'trade-sim-trade@sell_order.service' / "
                f"'trade-sim-trade@settle.service' 与 data/logs/sim_trade_systemd.log, "
                f"核对 v_sim_trade_position 该持仓是否 closed=0 卡住。\n"
                f"dedup_key={key}"),
        })
    return {
        "alerts": alerts,
        "expected": len(codes),
        "fills": len(set(fills) & codes),
        "explained": sum(1 for c in codes if explanations.get(c)),
        "ok": not alerts,
        "codes": sorted(codes),
    }


def pick_target_date(calendar: list[str], now: datetime,
                     after: str = CHECK_AFTER) -> tuple[str | None, str]:
    """默认 D = 最近的「已过 after 时点」交易日; 返回 (date|None, 说明)。

    after 由买入(10:05)/卖出(15:05)各自传入, 因此同一次运行里买入业务日与卖到期日
    可以不同(10:05-15:05 之间: 买入判当日、卖出仍判上一交易日=其 settle 已完成的终态)。
    """
    today = now.strftime("%Y%m%d")
    hh, mm = (int(x) for x in after.split(":"))
    due_today = now >= datetime.combine(now.date(), time(hh, mm), tzinfo=TZ)
    past = [d for d in calendar if d < today or (d == today and due_today)]
    if not past:
        return None, f"交易日历没有已到点(>= {after})的日期"
    return past[-1], ""


def prev_trading_day(calendar: list[str], date: str) -> str | None:
    """D 的前一个交易日(计划文件 date 字段应等于它)。"""
    if date not in calendar:
        return None
    idx = calendar.index(date)
    return calendar[idx - 1] if idx > 0 else None


def do_notify(notify_script: Path, subject: str, detail: str, dedup_key: str,
              dedup_window: int = DEFAULT_DEDUP_WINDOW) -> bool:
    """真发(--notify); 落签判据 = notify_sent(真实路由结果, 不看 rc)。异常一律 False。"""
    try:
        from notify_sent import notify_sent  # noqa: E402
        proc = subprocess.run(
            [sys.executable, str(notify_script), subject,
             detail.replace("\n", "<br>"),
             "--severe", "--from-prefix", "[告警]",
             "--dedup-key", dedup_key, "--dedup-window", str(dedup_window)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        sent = notify_sent(out)
        if not sent:
            print(f"[sim-result] notify.py 未真发出(rc={proc.returncode}), 下轮重试: "
                  f"{out.strip()[-200:]}", file=sys.stderr)
        return sent
    except Exception as e:  # noqa: BLE001
        print(f"[sim-result] notify 异常(下轮重试): {e}", file=sys.stderr)
        return False


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="仿真链业务结果对账看门狗(期望→定格→成交)")
    repo_default = data_root()
    ap.add_argument("--repo", default=str(repo_default), help="数据仓根(含 data/ 与 static-site/data/)")
    ap.add_argument("--db", default=None, help="账本 DB(默认 <repo>/data/sim_trade.db)")
    ap.add_argument("--trade-dates", default=None, help="交易日历(默认 <repo>/data/trade_dates.txt)")
    ap.add_argument("--steps", default=None, help="auto_trade_steps.json(默认 <repo>/static-site/data/)")
    ap.add_argument("--plan", default=None, help="nextday_plan.json(默认 <repo>/static-site/data/)")
    ap.add_argument("--date", default=None,
                    help="只校验该业务日 YYYYMMDD(买入=计划买入日/exec_date; 卖出=到期日)")
    ap.add_argument("--as-of", default=None, help="观测时点 ISO: 只看该时点前写入的记录(防补跑修绿)")
    ap.add_argument("--now", default=None, help="注入当前时间(ISO, 测试冻结时钟用)")
    ap.add_argument("--notify", action="store_true", help="异常时真发(critical 直发; 默认 dry)")
    ap.add_argument("--dry-run", action="store_true", help="显式 dry(= 默认, 不真发)")
    ap.add_argument("--notify-script", default=None, help="notify.py 路径(自测打桩用)")
    ap.add_argument("--dedup-window", type=int, default=DEFAULT_DEDUP_WINDOW)
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    db_path = Path(args.db) if args.db else repo / "data" / "sim_trade.db"
    cal_path = Path(args.trade_dates) if args.trade_dates else repo / "data" / "trade_dates.txt"
    steps_path = (Path(args.steps) if args.steps
                  else _pick_existing(repo / "static-site" / "data" / "auto_trade_steps.json",
                                      repo / "data" / "auto_trade_steps.json"))
    plan_path = (Path(args.plan) if args.plan
                 else _pick_existing(repo / "static-site" / "data" / "nextday_plan.json",
                                     repo / "data" / "nextday_plan.json"))
    notify_script = Path(args.notify_script) if args.notify_script else SCRIPT_DIR / "notify.py"

    try:
        as_of = parse_dt(args.as_of) if args.as_of else None
        now = parse_now(args.now or args.as_of)
        calendar = load_trading_dates(cal_path)
    except (FileNotFoundError, ValueError) as exc:
        print(f"SIM_RESULT_UNKNOWN 无法判定: {exc}")
        return 2

    if args.date:
        date = args.date
        if date not in calendar:
            print(f"SIM_RESULT_UNKNOWN 无法判定: --date {date} 不在交易日历中(非交易日或日历缺失)")
            return 2
        sell_date: str | None = date
    else:
        date, why = pick_target_date(calendar, now, CHECK_AFTER)
        if date is None:
            print(f"SIM_RESULT_UNKNOWN 无法判定: {why}")
            return 2
        sell_date, _sell_why = pick_target_date(calendar, now, SELL_CHECK_AFTER)

    if date < SIM_LEDGER_FIRST_EXEC_DATE:
        print(f"SIM_RESULT_SKIP date={date} 早于仿真账本起始日 {SIM_LEDGER_FIRST_EXEC_DATE}, "
              f"不判(账本尚未开始记账)")
        return 0
    if sell_date is not None and sell_date < SIM_LEDGER_FIRST_EXEC_DATE:
        sell_date = None  # 到期日早于账本起始日: 卖出侧同样不判

    steps = steps_expected(steps_path, date, as_of)
    plan_codes, plan_meta = plan_expected(plan_path, date)
    # 期望源可用性: 步骤表缺失**或为空**时, 只有「当日的 nextday_plan」(date==前一交易日)
    # 才能顶上; 否则期望为空 ≠ 空计划, 会把「读不到/写坏的计划」误判健康 ⇒ 一律 rc=2
    # 无法判定(宁可卡住不上报绿)。空计划日的合法形态是 plan 当日且 empty:true / 或 steps
    # 至少一条 buy, 二者具备其一才允许判 rc=0。
    plan_is_current = (plan_meta.get("available")
                       and plan_meta.get("plan_date") == (prev_trading_day(calendar, date) or ""))
    if not plan_is_current and not steps:
        step_state = "缺失/坏" if steps is None else "为空"
        print(f"SIM_RESULT_UNKNOWN 无法判定: 期望源不可用(auto_trade_steps {step_state}"
              f"(steps={steps_path}), nextday_plan 也不是 {date} 的当日计划)")
        return 2
    if steps is None:
        print(f"[sim-result] auto_trade_steps 缺失/不可读, 用当日 nextday_plan 作期望兜底: "
              f"{steps_path}", file=sys.stderr)

    expected: set[str] = set(steps or {}) | set(plan_codes or {})
    backfilled_only = frozenset(
        code for code, rec in (steps or {}).items()
        if rec.get("backfilled_only") and code not in (plan_codes or {}))
    if not plan_meta.get("available"):
        print(f"[sim-result] nextday_plan 交叉核对缺失/不可读: {plan_path}", file=sys.stderr)

    if not db_path.is_file():
        print(f"SIM_RESULT_UNKNOWN 无法判定: 账本 DB 不存在 {db_path}")
        return 2
    sell_ledger: dict[str, dict] = {}
    sell_steps: dict[str, dict] = {}
    sell_fills: dict[str, dict] = {}
    sell_expl: dict[str, list[str]] = {}
    ledger_codes: set[str] = set()
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            signals = collect_signals(con, date, as_of)
            fills = collect_buy_fills(con, date, as_of)
            failures = collect_failure_events(con, date, as_of)
            if sell_date is not None:
                sell_ledger = collect_sell_positions(con, sell_date, as_of)
                sell_fills = collect_sell_fills(con, sell_date, as_of)
                sell_expl = collect_sell_explanations(con, sell_date, as_of)
                ledger_codes = collect_ledger_codes(con)
        finally:
            con.close()
    except sqlite3.Error as exc:
        print(f"SIM_RESULT_UNKNOWN 无法判定: 读账本失败 {exc}")
        return 2

    result = evaluate(expected, signals, fills, failures, date,
                      backfilled_only=backfilled_only)
    sell_result = {"alerts": [], "expected": 0, "fills": 0, "explained": 0, "ok": True}
    if sell_date is not None:
        sell_steps = steps_sell_expected(steps_path, sell_date, as_of)
        sell_result = evaluate_sell(sell_ledger, sell_steps, ledger_codes,
                                    sell_fills, sell_expl, sell_date)
    all_alerts = result["alerts"] + sell_result["alerts"]
    as_of_txt = as_of.isoformat(timespec="seconds") if as_of else "live"
    sell_txt = (f"sell_date={sell_date} sells_expected={sell_result['expected']} "
                f"sells_fills={sell_result['fills']}"
                if sell_date is not None else "sell_date=- sells=skipped")
    if not all_alerts:
        print(f"SIM_RESULT_OK date={date} expected={result['expected']} "
              f"signals={result['signals']} fills={result['fills']} {sell_txt} "
              f"as_of={as_of_txt}")
        return 0

    for item in result["alerts"]:
        print(f"MISSING kind={item['kind']} date={date} code={item['code']} level=CRITICAL "
              f"key={item['key']}")
    for item in sell_result["alerts"]:
        print(f"MISSING kind={item['kind']} date={sell_date} code={item['code']} "
              f"level=CRITICAL key={item['key']}")
    print(f"SIM_RESULT_FAIL date={date} expected={result['expected']} signals={result['signals']} "
          f"fills={result['fills']} {sell_txt} missing={len(all_alerts)} as_of={as_of_txt}")
    if args.notify and not args.dry_run:
        for item in all_alerts:
            do_notify(notify_script, item["subject"], item["detail"], item["key"],
                      args.dedup_window)
    else:
        for item in all_alerts:
            print(f"WOULD_NOTIFY key={item['key']} (dry: 加 --notify 才真发)")
    return 1


def main(argv: list[str] | None = None) -> int:
    """CLI 入口兜底: 检查器自身未捕获异常一律收成 rc=2(无法判定)。

    为什么(B6, 2026-12-23 审查):异常若逃逸 → 进程 exit=1,`schedule_monitor.sh` 会把它
    当成「业务异常(已 critical 直发)」打印,而真正原因(traceback)在 stderr 被截断丢弃 ⇒
    既误报「已告警」又失去排查线索。rc=2 走「无法判定」分支(stderr 原文可见),符合三类
    退出码契约(0=健康/1=业务异常/2=不可判定)。
    """
    try:
        return _main(argv)
    except SystemExit:  # argparse --help/坏参数: 保持原语义, 不当内部异常
        raise
    except Exception as exc:  # noqa: BLE001 - 任何内部异常都不许逃逸成 exit=1
        print(f"SIM_RESULT_UNKNOWN 无法判定: 检查器内部异常 {type(exc).__name__}: {exc}",
              file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
