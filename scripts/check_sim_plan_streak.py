#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sim_plan_streak.py — 「连续 N 日空计划却每天有买入信号」可解释提醒(notice 级, 2026-12-24 #423 P1-1)。

【为什么需要它(病灶, RCA docs/ops/alert-gap-rca-20261223.md §7 P1-1)】
  `nextday_plan_generator` 已能给空计划标 `empty_reason` / `empty_detail`(未入样 X / 降亏剔除 Y),
  但只进 lab/admin(#410), **没有任何告警**看「连续多日有买信号、计划却天天为空」。
  12-22 用户在 16:20 才问「怎么没买」——这条链本可以在 12-21 晚就自己说出来。

【判定口径(逐日 AND, 连续计数)】
  · 信号日 T = nextday_plan.json 的 `date` 字段(= 计划生成日 / signal_daily 的日期);
    计划里的 buy_date = T 的下一交易日。
  · 某日 T 记「空计划且当天有买信号」⇔ 下面两条**同时**成立:
      ① 计划为空:
         - T 是当日计划(`date==T`)→ 读 `nextday_plan.json.empty`(权威, 含 empty_reason/detail);
         - T 是历史日 → 读 `auto_trade_steps.json`: 该计划执行日(buy_date = T 的下一交易日)上
           有没有 `seq==1 且 action==buy 且 backfilled!=true` 的买入行; 没有行 = 空计划。
           **这是 #420 P0-1 认定的计划事实源**(行为级账本, 每日生成时写入并长期保留);
           只用回填行(backfilled=true)的执行日仍算空(回填是历史持仓补链, 不是当日新计划)。
         ⚠️ 不用 `signal_kelly_day_snapshot.json` 判空(2026-12-24 审查 F1 实证的反例):
            快照剔除晚到信号(`nextday_plan_generator.py:859 _bt_late`)、且停牌/伪跳空双校验
            在快照之后(`:894/:904`)可能清掉计划 ⇒ 快照 days[T]==[] 与「计划为空」不等价
            (最近 30 交易日实测 2/30 天相反, 例 20261222 快照空但计划有 159059)。
      ② 买入类信号 > 0: `sentiment.db` 的 `signal_daily` 当日 `signal ∈ {buy, buy_aux,
         buy_special, buy_backup}` 计数 > 0(与 signal_kelly_backtest.BUY_SIGNALS 同集口径)。
         ⚠️ 口径诚实(F4): `signal_daily` 每日**全表重算**(`app/compute/signals.py:1492-1500`
         DELETE+INSERT), 同一历史日的「N 条」可能随后续重算漂移; 本提醒在当日 22:30 后判一次,
         以当时库为准, 正文的 N 是判读时点快照, 不作长期事实。
  · 从 T 往前数最近 `STREAK_WINDOW_DAYS`(30, 与自动交易账本可视历史匹配)个交易日, 取末尾
    「连续满足 ①②」的链: 链长 >= 3 才发一条 notice, 正文按**真实链长**写「连续 N 日」
    (12-21 实测为 13 日, 区间 12-03..12-21, 不压成 3 日; 12-23 因 12-22 计划非空只算 1 日);
    窗口被整段吃满时写「≥N」(更早不可知, 不猜)。
    不足 3 日不触发;「空计划但当天没有买信号」不触发(正常空计划, 已由每日计划邮件说明原因)。
  · 时间门控(生产缺省): 只在计划生成时点(22:30, 见 nextday_plan_generator 定时)之后、
    且计划文件 date == 今天 时判 —— 同一份计划不在次日早晨再提醒一次。
    `--date` 显式指定时跳过门控(事故回放/自测用, 但仍要求计划文件 date == --date)。
  · 边界诚实(F3): 历史日只靠 `auto_trade_steps.json` 的 seq1 行判空, 三类情况会判不准, 已显式降级:
    ① 该执行日早于 steps 文件现存最早行(= 留存下界) → 未知, 不猜、中断连续链;
    ② steps 账本整体为空(无任何带 date 的行, 如全新部署/账本被清) → 留存下界为空 ⇒
       历史日一律未知(绝不把「账本空白」当「历史空计划」); 只有当日计划本身仍可判;
    ③ 某日计划**生成器整体失败**(没跑)也会表现为「该执行日无行」→ 计入空计划; 生成器失败
       另有 `nextday_plan_fail` 告警通道, 本提醒不冒充「计划为空的原因」, 正文提示两者对照。
    历史日 `empty_reason/empty_detail` 不落 steps, 正文如实标「细分未留存」——不编造。

【告警(四元组, 见 docs/ops/alert-checker-registry-20261015.md §2.1 #59※)】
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
    + `<repo>/static-site/data/auto_trade_steps.json`(回退 `<repo>/data/`)
    + `<repo>/data/trade_dates.txt`
    + `<repo>/data/sentiment.db`(`--sentiment-db` 可指, 只读打开; 只查 signal_daily 一张表)
【输出】stdout 判定行; exit 0=无提醒/未到点/历史不可确认 / 1=命中并(准备)提醒 / 2=无法判定。
  无法判定: 计划文件缺失/坏、steps 账本缺失/坏、日历缺失、--date 与计划文件不一致、
  signal_daily 库缺失/读失败。内部未捕获异常 → rc=2(同 check_sim_trade_result B6: 不许逃逸成
  exit=1 被调度链误判「已提醒」)。
【用法】
  python3 scripts/check_sim_plan_streak.py                 # dry, 今晚计划(22:30 后)
  python3 scripts/check_sim_plan_streak.py --notify        # 真发(notice)
  python3 scripts/check_sim_plan_streak.py --date 20261222 --now 2026-12-22T22:40:00+08:00
溯源: 2026-12-23 RCA §7 P1-1(#423)「13 个交易日空计划只有 Feishu notice, 无连续 N 日检测」;
      2026-12-24 审查 F1 返修: 历史日判空改用 auto_trade_steps 非回填 seq1 行(弃快照空列表口径)。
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
STREAK_WINDOW_DAYS = 30         # 回溯窗口: 用于报告真实连续天数(与自动交易账本可视历史匹配)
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


def steps_retention_floor(steps_doc: dict | None) -> str:
    """steps 账本的留存下界 = 现存所有行的最早 date(8 位)。无行 → ""(无下界信息)。"""
    dates = []
    for st in (steps_doc or {}).get("steps") or []:
        if isinstance(st, dict):
            d = str(st.get("date") or "")
            if d:
                dates.append(d)
    return min(dates) if dates else ""


def steps_plan_empty(steps_doc: dict | None, buy_date: str,
                     floor: str = "") -> bool | None:
    """历史日计划是否为空(来自 auto_trade_steps.json 的行为事实源)。

    计划非空 ⇔ 该执行日(buy_date)存在 `seq==1 且 action=='buy' 且 backfilled!=true` 的买入行
    (#420 P0-1 同源口径; 回填行 backfilled=true 属历史持仓补链, 不计当日计划)。
    不可确认 → None(未知, 不猜), 两种情形:
      · 该执行日早于留存下界(floor);
      · `floor` 为空 = steps 账本整体没有任何带 date 的行(空账本/坏账本)——此时「查不到行」
        不能推出「当日空计划」(全新部署/账本被清都会这样), 一律未知, 否则会造出假警
        (审查独立构造: 合法 `steps=[]` → 历史日全判空 → 假 streak≥6)。
    """
    if not buy_date or not floor:
        return None
    if buy_date < floor:
        return None
    for st in (steps_doc or {}).get("steps") or []:
        if not isinstance(st, dict):
            continue
        if str(st.get("date") or "") != buy_date:
            continue
        if str(st.get("action") or "") != "buy":
            continue
        if str(st.get("seq")) != "1":
            continue
        if st.get("backfilled"):
            continue
        if str(st.get("etf_code") or ""):
            return False
    return True


def next_trading_day(calendar: list[str], day: str) -> str | None:
    """day 的下一个交易日; day 不在日历或已是末日 → None。"""
    if day not in calendar:
        return None
    idx = calendar.index(day)
    return calendar[idx + 1] if idx + 1 < len(calendar) else None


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
    返回 {streak_days, streak, trigger, stopped_at, truncated}。
    `empty is None` = 该日空/非空不可确认(steps 早于留存下界等), 当前链到此为止(不猜)。
    `truncated` = 整段窗口都命中(更早不可知), 文案应写「≥N」。
    """
    run: list[str] = []
    stopped_at = ""
    for day in reversed(days):
        st = states.get(day) or {}
        empty = st.get("empty")
        buy = int(st.get("buy") or 0)
        if empty is None:
            stopped_at = f"{day}: 空计划状态不可确认(steps 账本无该执行日/早于留存下界)"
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
    truncated = bool(days) and len(run) == len(days)
    return {"streak_days": run, "streak": len(run),
            "trigger": len(run) >= STREAK_DAYS, "stopped_at": stopped_at,
            "truncated": truncated}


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


def _streak_label(result: dict) -> str:
    """连续天数文案: 窗口吃满 = 更早不可知 ⇒ 「≥N」; 否则精确 N。"""
    n = str(result["streak"])
    return f"≥{n}" if result.get("truncated") else n


def _build_notice(target: str, result: dict, states: dict[str, dict]) -> tuple[str, str, str]:
    """拼提醒的 (主题, 正文, dedup_key)。正文带每日买信号条数 + 空计划原因/细分。"""
    key = f"sim_plan_empty_streak|{target}"
    label = _streak_label(result)
    lines = [f"连续 {label} 个交易日「当天有买入信号 → 次日买入计划为空」:", ""]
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
    if result.get("truncated"):
        lines += ["", f"注: 回溯窗口已到 {len(result['streak_days'])} 日上限, 更早是否同样为空不可知, "
                      f"故按「≥{result['streak']}」表述。"]
    lines += [
        "",
        "含义: 仿真链每天收到买入信号、每天都不出买入计划(不是某天偶发), 请核对:",
        "  ① 入样宇宙(信号凯利冻结表是否收录) ② AI 降亏过滤剔除 ③ nextday_plan_generator 日志",
        "  (若某日计划生成器整体失败而没跑, 执行日同样没有买入行, 也会计入本链 —— 请对照 nextday_plan_fail 告警)",
        f"dedup_key={key}",
    ]
    subject = f"[提示] 仿真链连续{label}日空计划但每天有买入信号({target})"
    return subject, "\n".join(lines), key


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="连续空计划可解释提醒(notice 级)")
    ap.add_argument("--repo", default=str(data_root()), help="数据仓根(含 data/ 与 static-site/data/)")
    ap.add_argument("--plan", default=None, help="nextday_plan.json(默认 <repo>/static-site/data/)")
    ap.add_argument("--steps", default=None, help="auto_trade_steps.json(默认 <repo>/static-site/data/)")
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
    steps_path = (Path(args.steps) if args.steps
                  else _pick_existing(repo / "static-site" / "data" / "auto_trade_steps.json",
                                      repo / "data" / "auto_trade_steps.json"))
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

    steps_doc = _read_json(steps_path)
    if not isinstance(steps_doc, dict):
        print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: auto_trade_steps 缺失/不可读({steps_path})")
        return 2
    floor = steps_retention_floor(steps_doc)

    states: dict[str, dict] = {}
    for day in days:
        if day == plan_date:
            st = plan_state(plan_doc, day)
            if st is None:  # 理论上 target==plan_date 且上方已校验; 防御
                print(f"SIM_PLAN_STREAK_UNKNOWN 无法判定: 计划文件缺 {day} 的状态")
                return 2
        else:
            bd = next_trading_day(calendar, day)
            st = {"empty": steps_plan_empty(steps_doc, bd or "", floor),
                  "reason": "", "detail": ""}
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
    print(f"EMPTY_PLAN_STREAK date={target} streak={_streak_label(result)} level=NOTICE key={key}")
    print(f"SIM_PLAN_STREAK_NOTICE date={target} streak={result['streak']} "
          f"truncated={int(bool(result.get('truncated')))} "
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
