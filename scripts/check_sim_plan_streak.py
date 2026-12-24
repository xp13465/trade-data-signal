#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sim_plan_streak.py — 「连续 N 日空计划却每天有买入信号」可解释提醒(notice 级, 2026-12-24 #423 P1-1)。

【为什么需要它(病灶, RCA docs/ops/alert-gap-rca-20261223.md §7 P1-1)】
  `nextday_plan_generator` 已能给空计划标 `empty_reason` / `empty_detail`(未入样 X / 降亏剔除 Y),
  但只进 lab/admin(#410), **没有任何告警**看「连续多日有买信号、计划却天天为空」。
  12-22 用户在 16:20 才问「怎么没买」——这条链本可以在 12-21 晚就自己说出来。
  空计划原因的原始分叉信息见 `scripts/nextday_plan_generator.py:938-963`(build_empty_detail)。

【判定口径(逐日 AND, 连续计数)】
  · 信号日 T = nextday_plan.json 的 `date` 字段(= 计划生成日 / signal_daily 的日期);
    计划里的 buy_date = T 的下一交易日。
  · 某日 T 记「空计划且当天有买信号」⇔ 下面两条**同时**成立:
      ① 计划为空: T 是当日计划 → 读 `nextday_plan.json.empty`(权威, 含 empty_reason/detail);
         T 是历史日 → 读 `signal_kelly_day_snapshot.json` 的 `days[T]`, 空列表 ⇔ 空计划
         (该快照由同一生成器同一时刻固化「当日入样买信号排序结果」, 空列表 = 没有可执行买计划;
          判定逻辑见 `nextday_plan_generator.py:843-871`)。
      ② 买入类信号 > 0: `sentiment.db` 的 `signal_daily` 当日 `signal ∈ {buy, buy_aux,
         buy_special, buy_backup}` 计数 > 0(与 signal_kelly_backtest.BUY_SIGNALS 同集口径)。
  · 从 T 往前数最近 `STREAK_WINDOW_DAYS`(10)个交易日, 取末尾「连续满足 ①②」的链:
    链长 >= 3 才发一条 notice(正文按真实链长写「连续 N 日」, 不把 5 日压成 3 日)。
    不足 3 日不触发;「空计划但当天没有买信号」不触发(那是正常空计划, 已由每日计划邮件
    说明原因)。窗口取 10 日只多读 7 个快照 key + 1 条 SQL, 成本可忽略。
  · 时间门控(生产缺省): 只在计划生成时点(22:30, 见 nextday_plan_generator 定时)之后、
    且计划文件 date == 今天 时判 —— 同一份计划不在次日早晨再提醒一次。
    `--date` 显式指定时跳过门控(事故回放/自测用, 但仍要求计划文件 date == --date)。
  · 历史细分的诚实边界: nextday_plan.json 每日覆盖, 只有当日(`date==T`)留 empty_detail;
    历史 2 天只知「空/非空」(快照), 正文标注「细分未留存」——不编造。

【告警(四元组, 见 docs/ops/alert-checker-registry-20261015.md §2.1 #58※)】
  · 默认 tier = **notice**(notify.py `send()` 旧行为, 不加 `--severe`/`--tier`; 台账 tier=notice。
    不用 `--tier warning` 是因为 warning 会被并入 23:25 摘要(可能压 24h, 见 RCA §7 P1-2),
    本提醒要在当晚之前到达);
  · dedup window = 21600s(6h), dedup key = `sim_plan_empty_streak|{T}`(逐信号日独立);
  · 聚合域 = `plan`(次日计划/模拟交易运行面; 不改任何 critical 通道);
  · 首报策略 = 首报必达(新 key 直发; notify 真发出/被抑制才结算, 未真发出下轮重试);
  · 路由: `--feishu-group alert` + `--from-prefix [提示]` ⇒ 飞书 alert 群 + 邮件**双通道可见**
    (notify.py 的邮件群门只放 alert 群; 主题不带 [告警] 词根, 审计上按 notice 记)。
  **默认 dry 只打印, `--notify` 才真发**; 自测用 `--notify-script` 指桩, 全程不打真通知。

【输入依赖】
  `--repo`(默认 pick_repo.data_root())
    + `<repo>/static-site/data/nextday_plan.json`(回退 `<repo>/data/`, 双布局兼容)
    + `<repo>/static-site/data/signal_kelly_day_snapshot.json`(回退 `<repo>/data/`)
    + `<repo>/data/trade_dates.txt`
    + `<repo>/data/sentiment.db`(`--sentiment-db` 可指, 只读打开; 只查 signal_daily 一张表)
【输出】stdout 判定行; exit 0=无提醒/未到点/历史不足 / 1=命中并(准备)提醒 / 2=无法判定。
  无法判定: 计划文件缺失/坏、日历缺失、--date 与计划文件不一致、signal_daily 库缺失/读失败。
  历史快照缺失 ⇒ 只影响「前 2 日能否确认」, 按「无提醒 + 说明」处理(rc=0, 不静默假绿也不刷告警:
  快照自身停更另有 check_data_integrity 兜底)。
  内部未捕获异常 → rc=2(同 check_sim_trade_result B6: 不许逃逸成 exit=1 被调度链误判「已提醒」)。
【用法】
  python3 scripts/check_sim_plan_streak.py                 # dry, 今晚计划(22:30 后)
  python3 scripts/check_sim_plan_streak.py --notify        # 真发(notice)
  python3 scripts/check_sim_plan_streak.py --date 20261222 --now 2026-12-22T22:40:00+08:00
溯源: 2026-12-23 RCA §7 P1-1(#423)「13 个交易日空计划只有 Feishu notice, 无连续 N 日检测」。
"""
from __future__ import annotations

import argparse
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源
import sqlite3
import subprocess
import sys
import traceback
from datetime import datetime, time
from pathlib import Path

SCRIPT_DIR = Path(__file__).absolute().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pick_repo import data_root, sentiment_db  # noqa: E402
# 复用 check_sim_trade_result 的日历/时间解析/JSON 读取(同一事实源, 不写第二份实现 ⇒
# memory repro-script-second-implementation-drift)。注意: 该模块 import 时会 setdefault
# NOTIFY_SOURCE, 本脚本已在上面先设好, 不会被它覆盖。
from check_sim_trade_result import (  # noqa: E402
    TZ, load_trading_dates, parse_now, _pick_existing, _read_json,
)

STREAK_DAYS = 3                 # 连续多少天算「天天有信号、天天不买」(触发阈值)
STREAK_WINDOW_DAYS = 10         # 回溯窗口: 用于报告真实连续天数(>=STREAK_DAYS 才发)
PLAN_READY_TIME = time(22, 30)  # nextday_plan_generator 计划生成时点(生产 22:30)
DEFAULT_DEDUP_WINDOW = 21600    # 6h
BUY_SIGNALS = ("buy", "buy_aux", "buy_special", "buy_backup")  # 与 signal_kelly_backtest.BUY_SIGNALS 同集


def plan_state(plan_doc: dict | None, day: str) -> dict | None:
    """当日计划状态(来自 nextday_plan.json 本身)。date != day / 文件缺失 → None。

    `empty` 字段缺省(旧格式)时用 `plan` 列表是否为空兜底。
    """
    if not isinstance(plan_doc, dict):
        return None
    if str(plan_doc.get("date") or "") != day:
        return None
    empty = plan_doc.get("empty")
    if empty is None:
        empty = not bool(plan_doc.get("plan"))
    return {"empty": bool(empty),
            "reason": str(plan_doc.get("empty_reason") or ""),
            "detail": str(plan_doc.get("empty_detail") or "")}


def snapshot_empty(snapshot: dict | None, day: str) -> bool | None:
    """历史日是否空计划(来自 signal_kelly_day_snapshot.json)。

    `days[day]` 是当日固化的入样买信号排序结果(截 K 前), 空列表 ⇔ 空计划。
    缺该日 key / 结构不符 → None(未知, 不用猜测的值继续判)。
    """
    if not isinstance(snapshot, dict):
        return None
    days = snapshot.get("days")
    if not isinstance(days, dict) or day not in days:
        return None
    val = days[day]
    if not isinstance(val, list):
        return None
    return len(val) == 0


def buy_signal_counts(db_path: Path, days: list[str]) -> dict[str, int]:
    """逐日 signal_daily 买入类信号计数(只读)。库缺失/读失败由调用方收成 rc=2。"""
    if not days:
        return {}
    sql = ("SELECT date, COUNT(*) FROM signal_daily "
           f"WHERE date IN ({','.join('?' for _ in days)}) "
           f"AND signal IN ({','.join('?' for _ in BUY_SIGNALS)}) GROUP BY date")
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute(sql, (*days, *BUY_SIGNALS)).fetchall()
    finally:
        con.close()
    return {str(d): int(n) for d, n in rows if d}


def evaluate_streak(days: list[str], states: dict[str, dict]) -> dict:
    """纯判定(无 IO): 从最后一天往前数「空计划且有买入信号」的连续天数。

    states[day] = {"empty": bool|None, "buy": int, "reason": str, "detail": str}
    返回 {streak_days, streak, trigger, stopped_at}。
    `empty is None` = 该日空/非空不可确认(快照缺该日), 当前链到此为止(不猜)。
    """
    run: list[str] = []
    stopped_at = ""
    for day in reversed(days):
        st = states.get(day) or {}
        empty = st.get("empty")
        buy = int(st.get("buy") or 0)
        if empty is None:
            stopped_at = f"{day}: 空计划状态不可确认(计划文件只留当日, 快照无该日记录)"
            break
        if empty and buy > 0:
            run.append(day)
            continue
        if not empty:
            stopped_at = f"{day}: 当日计划非空"
        else:
            stopped_at = f"{day}: 空计划但当天没有买入信号(正常空计划)"
        break
    run.reverse()
    return {"streak_days": run, "streak": len(run),
            "trigger": len(run) >= STREAK_DAYS, "stopped_at": stopped_at}


def do_notify(notify_script: Path, subject: str, detail: str, dedup_key: str,
              dedup_window: int = DEFAULT_DEDUP_WINDOW) -> bool:
    """真发(--notify): notice 级(不加 --severe/--tier), 飞书 alert 群 + 邮件双通道。

    落签判据 = notify_state(真发出 / 被 dedup 抑制都算已处置; failed 下轮重试)。
    """
    try:
        from notify_sent import notify_state  # noqa: E402  (#241 三态判据唯一实现)
        proc = subprocess.run(
            [sys.executable, str(notify_script), subject,
             detail.replace("\n", "<br>"),
             "--from-prefix", "[提示]",
             "--feishu-group", "alert",
             "--dedup-key", dedup_key, "--dedup-window", str(dedup_window)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        state = notify_state(out)
        if state == "failed":
            print(f"[sim-plan-streak] notify.py 未真发出(rc={proc.returncode}), 下轮重试: "
                  f"{out.strip()[-200:]}", file=sys.stderr)
        return state != "failed"
    except Exception as e:  # noqa: BLE001
        print(f"[sim-plan-streak] notify 异常(下轮重试): {e}", file=sys.stderr)
        return False


def _build_notice(target: str, result: dict, states: dict[str, dict]) -> tuple[str, str, str]:
    """拼提醒的 (主题, 正文, dedup_key)。正文带每日买信号条数 + 空计划原因/细分。"""
    key = f"sim_plan_empty_streak|{target}"
    lines = [f"连续 {result['streak']} 个交易日「当天有买入信号 → 次日买入计划为空」:", ""]
    for day in result["streak_days"]:
        st = states.get(day) or {}
        seg = f"{day}: 买入类信号 {int(st.get('buy') or 0)} 条 → 空计划"
        if st.get("reason"):
            seg += f"(empty_reason={st['reason']})"
        if st.get("detail"):
            seg += f", 细分: {st['detail']}"
        else:
            seg += ", 细分未留存(计划文件每日覆盖, 只有当日留 empty_detail)"
        lines.append(seg)
    lines += [
        "",
        "含义: 仿真链每天收到买入信号、每天都不出买入计划(不是某天偶发), 请核对:",
        "  ① 入样宇宙(信号凯利冻结表是否收录) ② AI 降亏过滤剔除 ③ nextday_plan_generator 日志",
        f"dedup_key={key}",
    ]
    subject = f"[提示] 仿真链连续{result['streak']}日空计划但每天有买入信号({target})"
    return subject, "\n".join(lines), key


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="连续空计划可解释提醒(notice 级)")
    ap.add_argument("--repo", default=str(data_root()), help="数据仓根(含 data/ 与 static-site/data/)")
    ap.add_argument("--plan", default=None, help="nextday_plan.json(默认 <repo>/static-site/data/)")
    ap.add_argument("--snapshot", default=None, help="signal_kelly_day_snapshot.json(默认同目录)")
    ap.add_argument("--trade-dates", default=None, help="交易日历(默认 <repo>/data/trade_dates.txt)")
    ap.add_argument("--sentiment-db", default=None, help="signal_daily 所在库(默认 <repo>/data/sentiment.db)")
    ap.add_argument("--date", default=None, help="显式信号日 YYYYMMDD(跳过 22:30 门控; 回放/自测用)")
    ap.add_argument("--now", default=None, help="注入当前时间(ISO, 测试冻结时钟用)")
    ap.add_argument("--notify", action="store_true", help="命中时真发(notice; 默认 dry)")
    ap.add_argument("--dry-run", action="store_true", help="显式 dry(= 默认, 不真发)")
    ap.add_argument("--notify-script", default=None, help="notify.py 路径(自测打桩用)")
    ap.add_argument("--dedup-window", type=int, default=DEFAULT_DEDUP_WINDOW)
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    plan_path = (Path(args.plan) if args.plan
                 else _pick_existing(repo / "static-site" / "data" / "nextday_plan.json",
                                     repo / "data" / "nextday_plan.json"))
    snap_path = (Path(args.snapshot) if args.snapshot
                 else _pick_existing(repo / "static-site" / "data" / "signal_kelly_day_snapshot.json",
                                     repo / "data" / "signal_kelly_day_snapshot.json"))
    cal_path = Path(args.trade_dates) if args.trade_dates else repo / "data" / "trade_dates.txt"
    sig_db = Path(args.sentiment_db) if args.sentiment_db else sentiment_db(repo)
    notify_script = Path(args.notify_script) if args.notify_script else SCRIPT_DIR / "notify.py"

    try:
        now = parse_now(args.now)
        calendar = load_trading_dates(cal_path)
    except (FileNotFoundError, ValueError) as exc:
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: {exc}")
        return 2

    plan_doc = _read_json(plan_path)
    if not isinstance(plan_doc, dict):
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: nextday_plan 缺失/不可读({plan_path})")
        return 2
    plan_date = str(plan_doc.get("date") or "")
    target = args.date or plan_date
    if not target or target not in calendar:
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: 信号日 {target!r} 不在交易日历中({cal_path})")
        return 2
    if args.date and plan_date != args.date:
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: --date {args.date} 与计划文件 date={plan_date} "
              f"不一致(计划文件每日覆盖, 历史日不可回放)")
        return 2
    if args.date is None:
        today = now.strftime("%Y%m%d")
        if plan_date != today:
            print(f"SIM_PLAN_STREAK_SKIP 计划未生成(文件 date={plan_date or '?'}, 今天={today}), 不判")
            return 0
        ready = datetime.combine(now.date(), PLAN_READY_TIME, tzinfo=TZ)
        if now < ready:
            print(f"SIM_PLAN_STREAK_SKIP 未到计划生成时点({PLAN_READY_TIME.strftime('%H:%M')}), 不判")
            return 0

    days = [d for d in calendar if d <= target][-STREAK_WINDOW_DAYS:]
    if len(days) < STREAK_DAYS:
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: 交易日历在 {target} 之前不足 {STREAK_DAYS} 个交易日")
        return 2

    snapshot = _read_json(snap_path)
    states: dict[str, dict] = {}
    for day in days:
        if day == plan_date:
            st = plan_state(plan_doc, day)
            if st is None:  # 理论上 target==plan_date 且上方已校验; 防御
                print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: 计划文件缺 {day} 的状态")
                return 2
        else:
            st = {"empty": snapshot_empty(snapshot, day), "reason": "", "detail": ""}
        st["buy"] = 0
        states[day] = st

    if not sig_db.is_file():
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: signal_daily 库不存在({sig_db})")
        return 2
    try:
        counts = buy_signal_counts(sig_db, days)
    except sqlite3.Error as exc:
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: 读 signal_daily 失败 {exc}")
        return 2
    for day in days:
        states[day]["buy"] = counts.get(day, 0)

    result = evaluate_streak(days, states)
    if not result["trigger"]:
        why = result["stopped_at"] or f"最近 {STREAK_DAYS} 日未形成连续空计划"
        print(f"SIM_PLAN_STREAK_OK date={target} streak={result['streak']} 无连续空计划({why})")
        return 0

    subject, detail, key = _build_notice(target, result, states)
    print(f"EMPTY_PLAN_STREAK date={target} streak={result['streak']} level=NOTICE key={key}")
    print(f"SIM_PLAN_STREAK_NOTICE date={target} streak={result['streak']} "
          f"days={','.join(result['streak_days'])}")
    if args.notify and not args.dry_run:
        do_notify(notify_script, subject, detail, key, args.dedup_window)
    else:
        print(f"WOULD_NOTIFY key={key} (dry: 加 --notify 才真发)")
    return 1


def main(argv: list[str] | None = None) -> int:
    """CLI 入口兜底: 内部异常一律收成 rc=2(无法判定), 不逃逸成 exit=1 被误标「已提醒」。"""
    try:
        return _main(argv)
    except SystemExit:  # argparse --help/坏参数: 保持原语义
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: 检查器内部异常 {type(exc).__name__}: {exc}",
              file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
