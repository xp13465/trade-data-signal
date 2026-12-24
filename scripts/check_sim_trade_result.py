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
      5) **回填链标注(P1-1, #423, 2026-12-24)**: 期望只来自 `auto_trade_steps` 的
         `backfilled=true` 历史回填行(且当日 nextday_plan 里没有该标的)时, 标题加
         `[回填链]` 前缀。两链分叉仍是真事实(必须报), 但**不是当日新故障**——历史回填
         不会补 simulator 信号, 收到告警先核对 nextday_plan 是否本就没有该笔计划。
         非回填(当日真实计划)保持原标题不变。
  · **`--as-of <ISO>`**: 只看该时点前写入的记录(signal.frozen_at / fill.created_at /
    event.event_at / steps.updated_at 全 <= as_of), 并作为 now 判定是否到点——
    防「人工补跑把历史修绿」掩盖事故(事故回放用例 ⑤)。缺省不截断(=实时视图)。
  · **时间门控**: D 日 10:05(buy_fill 09:50 + GRACE 15min)后才判; schedule_monitor 每 15min
    一拍, 从 10:05 起每轮轻量重判(仅 4 条只读 SQL + 小 JSON), 6h 去重防轰炸; 15:20 后仍重判,
    填补「上午漏拍/成交晚到」的窗口。默认 D = 最近的「已过 10:05」交易日;`--date` 显式指定。
  · **非交易日门控(2026-12-24 F2 返修)**: `--date` 缺省时, 今天不在交易日历(周末/节假日)
    → rc=0 不判定不告警; 日历最新日期<今天(日历陈旧) → rc=2 提级(不把取不到日历当休市)。
    病灶: 本脚本由 schedule_monitor 每 15min 调, 周末 target=最后交易日但计划文件已翻页 ⇒
    旧逻辑 rc=2 每 6h 一条(约 4 封/日,长假日×天数累计)= 误报。
  · **期望源可用性(同日 F2 返修)**: steps 为空/翻页时按「当日证据」区分 ——
    nextday_plan.date==D(那天 22:30 已生成/翻页)或 signal_kelly_day_snapshot.days 含 D
    (哪怕空数组) ⇒ 正常空计划 rc=0 继续判(实际 signals/fills 仍逐条核对); 证据全缺/坏
    ⇒ rc=2 提级(这才是「读不到/写坏」的真不可判定)。
  · **边界诚实**: 本检查器只判「计划→定格→成交」这一条买入链的**业务量**, 不判价格是否真实
    可成交(归 L65/execution-semantics-contract)、不判卖链、不自动补跑。计划源自身失败
    (22:30 nextday_plan 生成失败)由其自身通道告警。

【告警(四元组, 见 docs/ops/alert-checker-registry-20261015.md)】
  · 默认 tier = critical(`notify.py --severe` 直发; 业务结果缺失是用户能直接感知的事故);
  · dedup window = 21600s(6h), dedup key = `sim_result_signal_missing|{date}|{code}` /
    `sim_result_fill_missing|{date}|{code}`(逐标的独立; 同一天 10:05 首报后 15:20 复查不再轰炸);
  · 聚合域 = `plan`(次日计划/模拟交易运行面);
  · 首报策略 = 首报必达(新 key 直发; 发送成功才由 notify.py 落去重窗, 未真发出下轮重试)。
  · **不可判定(rc=2)也告警(2026-12-24 P1-2, RCA §7 P1-2)**: `--notify` 下 rc=2 分支同走
    critical + `--severe` 直发稳定键 `sim_result|unobservable|{reason}`(reason 枚举见
    `unobservable()` docstring), dedup 21600s。判不了 ≠ 健康; 旧版由 schedule_monitor
    对 rc=2 只 print。**只 sim_days/sim_result 两支提级, 其余 checker rc=2 保持只打印。**
  **默认 dry 只打印, `--notify` 才真发**(§18 L48: 真发链路先打桩; 自测用 --notify-script 指桩)。
  落签判据 = `notify_sent.py`(真实路由结果, 不看 rc)。
  不发「恢复邮件」(告警消失即自然不再发, 与 check_sim_trade_days.py 同口径)。

【输入依赖】
  `--repo`(默认 pick_repo.data_root())→ `<repo>/data/sim_trade.db`(只读 URI)
  + `<repo>/data/trade_dates.txt` + `<repo>/static-site/data/auto_trade_steps.json`
  + `<repo>/static-site/data/nextday_plan.json`
  + `<repo>/static-site/data/signal_kelly_day_snapshot.json`(仅作空计划翻页证据)。
【输出】stdout 判定行; exit 0=健康/空计划/未到点 / 1=业务异常(已告警) / 2=无法判定。
  期望源「步骤表缺失或为空 且 nextday_plan/快照均无该日证据」→ rc=2(真不可判定);
  有空计划翻页证据(plan.date==D 或快照含 D)则按空计划 rc=0 继续判;
  检查器自身未捕获异常也收成 rc=2(不让 traceback 逃逸成 exit=1 被调度链误判「已告警」)。
【用法】
  python3 scripts/check_sim_trade_result.py                     # dry, 最近已到点交易日
  python3 scripts/check_sim_trade_result.py --notify            # 真发(critical 直发)
  python3 scripts/check_sim_trade_result.py --date 20261223 --as-of 2026-12-23T10:05:00+08:00
  python3 scripts/check_sim_trade_result.py --date 20261223 --now 2026-12-23T15:20:00+08:00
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
DEFAULT_DEDUP_WINDOW = 21600   # 6h: 同一天 10:05 首报后 15:20 复查不再轰炸
UNOBSERVABLE_DEDUP_WINDOW = 21600  # 6h; 不可判定(rc=2)稳定键窗(P1-2, 2026-12-24)
UNOBSERVABLE_KEY_PREFIX = "sim_result|unobservable|"
FAILURE_EVENT_TYPES = ("fill_failed", "limit_pending")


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


def snapshot_days(path: Path) -> set[str] | None:
    """读 signal_kelly_day_snapshot.json 的 days 键(YYYYMMDD)集合; 缺失/坏 → None(不作证据)。

    用途(2026-12-24 F2 返修): 当日证据之一 —— 快照里出现 target 日(哪怕是空数组)就证明
    计划生成链那天跑过, 空 steps 属「正常空计划翻页」而不是「期望源不可判定」。
    """
    doc = _read_json(path)
    if not isinstance(doc, dict):
        return None
    days = doc.get("days")
    if not isinstance(days, dict):
        return None
    out = set()
    for k in days:
        s = str(k)
        if len(s) == 8 and s.isdigit():
            out.add(s)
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
            is_backfilled = code in backfilled_only
            # P1-1(#423, 2026-12-24): 历史回填链的期望缺 signal 不是当日新故障, 标题加
            # [回填链] 标注, 让人一眼分清「回填链两链分叉」与「当日计划真漏定格」。
            tag = "[告警][回填链]" if is_backfilled else "[告警]"
            bf_note = ("\n注意: 该期望只来自历史回填链(backfilled=true), 不是当日实时生成的计划;"
                       " 若确认当日并无实时买入计划, 请核对 nextday_plan.json。"
                       if is_backfilled else "")
            alerts.append({
                "kind": "signal_missing", "code": code, "key": key,
                "backfilled": is_backfilled,
                "subject": f"{tag} 仿真链零定格: {date} 计划买入 {code} 无 signal",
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


def pick_target_date(calendar: list[str], now: datetime) -> tuple[str | None, str]:
    """默认 D = 最近的「已到 10:05」交易日; 返回 (date|None, 说明)。"""
    today = now.strftime("%Y%m%d")
    hh, mm = (int(x) for x in CHECK_AFTER.split(":"))
    due_today = now >= datetime.combine(now.date(), time(hh, mm), tzinfo=TZ)
    past = [d for d in calendar if d < today or (d == today and due_today)]
    if not past:
        return None, f"交易日历没有已到点(>= {CHECK_AFTER})的日期"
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


def unobservable(notify_script: Path, reason: str, detail: str, *,
                 notify_enabled: bool,
                 dedup_window: int = UNOBSERVABLE_DEDUP_WINDOW) -> None:
    """rc=2「无法判定」分支: 打印 + (--notify 时) critical 直发稳定键 `sim_result|unobservable|{reason}`。

    reason 枚举: calendar_missing / calendar_bad / calendar_stale / now_bad /
    date_not_in_calendar / no_target_date / expected_source_unavailable / db_missing /
    db_read_error / internal_exception。同一根因 6h 内只报一次(dedup key 稳定)。
    """
    key = f"{UNOBSERVABLE_KEY_PREFIX}{reason}"
    print(f"SIM_RESULT_UNKNOWN 无法判定: {detail} key={key}")
    if not notify_enabled:
        print(f"WOULD_NOTIFY key={key} tier=critical (dry: 加 --notify 才真发)")
        return
    subject = "[告警] 仿真链业务结果对账无法判定"
    body = (
        f"check_sim_trade_result 判不了「期望买入→定格→成交」对账(reason={reason}): {detail}\n"
        "判不了 ≠ 健康: 无法确认当日仿真是否漏定格/漏成交, 按故障处理。\n"
        "请核实 data/trade_dates.txt、data/sim_trade.db 与 static-site/data/"
        "auto_trade_steps.json/nextday_plan.json 是否可读,修复后重跑 "
        "python3 scripts/check_sim_trade_result.py --notify。\n"
        f"dedup_key={key}"
    )
    do_notify(notify_script, subject, body, key, dedup_window)


def _argv_notify_options(argv: list[str]) -> tuple[bool, Path]:
    """从原始 argv 里取 --notify / --dry-run / --notify-script(供 main 兜底分支使用:
    内部异常时 argparse 已完成, 但异常发生在 _main 内, 拿不到 args 对象)。"""
    notify_on = ("--notify" in argv) and ("--dry-run" not in argv)
    script = SCRIPT_DIR / "notify.py"
    for i, a in enumerate(argv):
        if a == "--notify-script" and i + 1 < len(argv):
            script = Path(argv[i + 1])
        elif a.startswith("--notify-script="):
            script = Path(a.split("=", 1)[1])
    return notify_on, script


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="仿真链业务结果对账看门狗(期望→定格→成交)")
    repo_default = data_root()
    ap.add_argument("--repo", default=str(repo_default), help="数据仓根(含 data/ 与 static-site/data/)")
    ap.add_argument("--db", default=None, help="账本 DB(默认 <repo>/data/sim_trade.db)")
    ap.add_argument("--trade-dates", default=None, help="交易日历(默认 <repo>/data/trade_dates.txt)")
    ap.add_argument("--steps", default=None, help="auto_trade_steps.json(默认 <repo>/static-site/data/)")
    ap.add_argument("--plan", default=None, help="nextday_plan.json(默认 <repo>/static-site/data/)")
    ap.add_argument("--snapshot", default=None,
                    help="signal_kelly_day_snapshot.json(默认 <repo>/static-site/data/; "
                         "作「正常空计划翻页」的当日证据)")
    ap.add_argument("--date", default=None, help="只校验该业务日 YYYYMMDD(计划买入日/exec_date)")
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
    snapshot_path = (Path(args.snapshot) if args.snapshot
                     else _pick_existing(repo / "static-site" / "data"
                                         / "signal_kelly_day_snapshot.json",
                                         repo / "data" / "signal_kelly_day_snapshot.json"))
    notify_script = Path(args.notify_script) if args.notify_script else SCRIPT_DIR / "notify.py"
    notify_enabled = args.notify and not args.dry_run

    try:
        now = parse_now(args.now or args.as_of)
    except ValueError as exc:
        unobservable(notify_script, "now_bad", str(exc),
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2
    as_of = parse_dt(args.as_of) if args.as_of else None
    try:
        calendar = load_trading_dates(cal_path)
    except FileNotFoundError as exc:
        unobservable(notify_script, "calendar_missing", str(exc),
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2
    except ValueError as exc:
        unobservable(notify_script, "calendar_bad", str(exc),
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2

    # 第一道门控(2026-12-24 F2 返修): 非交易日不判定。
    # 病灶: schedule_monitor 每 15min 调、无交易日门控 —— 周末/节假日 target=最后交易日,
    # 但计划文件已被次日计划覆盖(steps 翻页 + plan.date≠该日) ⇒ 旧逻辑 rc=2, 每 15min
    # 一条 critical(6h 去重后约 4 封/日,长假日×天数累计)。空计划是常态(12-04~12-16 连续 13 个交易日
    # 空计划), 不能当异常。
    # 口径同 check_exec_timers_fresh: 日历最新日期<今天 = 日历陈旧(非休市) → rc=2;
    # 今天在日历内但非交易日 → 正常休市 rc=0。显式 --date(手工/回放)不套本门控。
    if args.date is None:
        today = now.strftime("%Y%m%d")
        if today > calendar[-1]:
            unobservable(notify_script, "calendar_stale",
                         f"交易日历最新日期 {calendar[-1]} < 今天 {today}(日历可能陈旧/未更新), "
                         "无法确认今天是否交易日",
                         notify_enabled=notify_enabled, dedup_window=args.dedup_window)
            return 2
        if today not in calendar:
            print(f"SIM_RESULT_SKIP non-trading-day {today}(非交易日不判定, 不告警)")
            return 0

    if args.date:
        date = args.date
        if date not in calendar:
            unobservable(notify_script, "date_not_in_calendar",
                         f"--date {date} 不在交易日历中(非交易日或日历缺失)",
                         notify_enabled=notify_enabled, dedup_window=args.dedup_window)
            return 2
    else:
        date, why = pick_target_date(calendar, now)
        if date is None:
            unobservable(notify_script, "no_target_date", why,
                         notify_enabled=notify_enabled, dedup_window=args.dedup_window)
            return 2

    if date < SIM_LEDGER_FIRST_EXEC_DATE:
        print(f"SIM_RESULT_SKIP date={date} 早于仿真账本起始日 {SIM_LEDGER_FIRST_EXEC_DATE}, "
              f"不判(账本尚未开始记账)")
        return 0

    steps = steps_expected(steps_path, date, as_of)
    plan_codes, plan_meta = plan_expected(plan_path, date)
    # 期望源可用性(2026-12-24 F2 返修): 步骤表为空 ≠ 一定不可判定。优先级:
    #   ① 正常态 = steps 有 date==D 的 buy 行, 或 nextday_plan 是 D 的前一交易日生成(plan 当日);
    #   ② steps 已翻页/为空时, 找「当日证据」区分正常空计划 vs 真不可判定:
    #      - nextday_plan.date == D(该日 22:30 生成、已翻到次日计划) → 那天计划链跑过;
    #      - signal_kelly_day_snapshot.days 含 D(哪怕空数组) → 同批产物证明那天跑过。
    #      有任一证据 ⇒ 按空计划继续判(实际 signals/fills 仍逐条核对, 不装绿);
    #   ③ 证据全缺/坏 = 真不可判定(读不到/写坏的计划曾被旧逻辑当 rc=2 → 现在仍 rc=2 提级)。
    plan_is_current = (plan_meta.get("available")
                       and plan_meta.get("plan_date") == (prev_trading_day(calendar, date) or ""))
    same_day_plan = bool(plan_meta.get("available") and plan_meta.get("plan_date") == date)
    snap_days = snapshot_days(snapshot_path)
    snapshot_has_day = snap_days is not None and date in snap_days
    if not plan_is_current and not steps:
        if same_day_plan or snapshot_has_day:
            evidence = []
            if same_day_plan:
                evidence.append(f"nextday_plan.date=={date}(已翻到次日计划)")
            if snapshot_has_day:
                evidence.append(f"signal_kelly_day_snapshot.days 含 {date}")
            print("[sim-result] steps 为空/已翻页, 当日证据在(" + "; ".join(evidence)
                  + ") ⇒ 按正常空计划判(实际 signals/fills 仍逐条核对)", file=sys.stderr)
        else:
            step_state = "缺失/坏" if steps is None else "为空"
            unobservable(notify_script, "expected_source_unavailable",
                         f"期望源不可用(auto_trade_steps {step_state}(steps={steps_path}), "
                         f"nextday_plan 非 {date} 当日/前一日计划(plan_date="
                         f"{plan_meta.get('plan_date') or '缺'}), signal_kelly_day_snapshot "
                         f"无 {date} 记录(snapshot={snapshot_path})",
                         notify_enabled=notify_enabled, dedup_window=args.dedup_window)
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
        unobservable(notify_script, "db_missing", f"账本 DB 不存在 {db_path}",
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            signals = collect_signals(con, date, as_of)
            fills = collect_buy_fills(con, date, as_of)
            failures = collect_failure_events(con, date, as_of)
        finally:
            con.close()
    except sqlite3.Error as exc:
        unobservable(notify_script, "db_read_error", f"读账本失败 {exc}",
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2

    result = evaluate(expected, signals, fills, failures, date,
                      backfilled_only=backfilled_only)
    as_of_txt = as_of.isoformat(timespec="seconds") if as_of else "live"
    if result["ok"]:
        print(f"SIM_RESULT_OK date={date} expected={result['expected']} "
              f"signals={result['signals']} fills={result['fills']} as_of={as_of_txt}")
        return 0

    for item in result["alerts"]:
        bf = " backfilled=1" if item.get("backfilled") else ""
        print(f"MISSING kind={item['kind']} date={date} code={item['code']} level=CRITICAL{bf} "
              f"key={item['key']}")
    print(f"SIM_RESULT_FAIL date={date} expected={result['expected']} signals={result['signals']} "
          f"fills={result['fills']} missing={len(result['alerts'])} as_of={as_of_txt}")
    if args.notify and not args.dry_run:
        for item in result["alerts"]:
            do_notify(notify_script, item["subject"], item["detail"], item["key"],
                      args.dedup_window)
    else:
        for item in result["alerts"]:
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
        # P1-2(2026-12-24): 判不了 = 不健康, 同样 critical 直发(稳定键 sim_result|unobservable|internal_exception)
        notify_on, script = _argv_notify_options(sys.argv[1:] if argv is None else argv)
        unobservable(script, "internal_exception", f"检查器内部异常 {type(exc).__name__}: {exc}",
                     notify_enabled=notify_on)
        return 2


if __name__ == "__main__":
    sys.exit(main())
