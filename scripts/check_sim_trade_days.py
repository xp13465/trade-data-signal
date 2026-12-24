#!/usr/bin/env python3
"""check_sim_trade_days.py — 模拟交易四阶段「缺日」巡检 + 告警(G2, 2026-12-03)。

【为什么需要它(病灶)】
  四个 sim 阶段 timer 全部 `Persistent=false`(补跑关闭), 漏跑/被杀/机器不在线就永久少一次运行;
  正常空跑只写一行 `trigger_run` 聚合事件(`sim_trade_trigger.py:488,714,853,1178`), 硬失败由
  全局 `check_failed_units.py` 兜底, 但 **「少了一天」本身没有任何消费方**:
  ⇒ 信号日漏跑 = 次日没有买入计划; 卖出日漏跑 = 持仓不动, 无人察觉。
  2026-12-07 即首笔卖出到期, 缺日不可再靠人工看日志。

【判定口径(DB 权威)】
  · 一轮运行 == `sim_trade_event` 里一条 `event_type='trigger_run'` 且 payload 含
    `{stage, date}`(四阶段 stats 均带这两个键, 2026-12-03 云上实测确认)。
  · 业务日 D 的 stage S 视为「已到点」:
      - D < 今天 → 已到点;
      - D == 今天 → 当前本地时间(Asia/Shanghai) >= 计划时点 + GRACE(默认 15 分钟)。
        计划时点 = signal 22:45 / buy_fill 09:50 / sell_order 14:55 / settle 22:50。
        GRACE 覆盖 `TimeoutStartSec=600` 的运行窗口, 避免巡检与任务自身赛跑误报。
  · 交易日历 = `data/trade_dates.txt`(一行一个 YYYYMMDD, 含未来日期, 只取 <= 今天)。
  · 缺失分级: **每个 stage 最近一个已到点的交易日**缺 → FAIL; 更早日缺 → WARN(历史欠账)。
    `--strict` 把 WARN 也当 FAIL(与仓内同类 checker 的 --strict 约定一致)。
  · 显式 `--date D` = 只校验该日, 其缺失一律 FAIL(验收/手工排查用; D 必须在交易日历内)。
  · 边界诚实: 本脚本只判「有没有跑」, 不判「跑得对不对」(业务正确性归
    `check_sim_trade_trigger_consistency.py` / export 闸门); 不做自动补偿重跑
    (自动写账本属批次外, 见 task-impl-sim-batch1 报告)。

【告警(四元组, 见 docs/ops/alert-checker-registry-20261015.md)】
  · tier 按 stage 分档(2026-12-23 P0-2, RCA=12-22 23:00 实测):
      - `signal` / `buy_fill` 缺日 → **critical**(`--tier critical` + `--severe`)立即直发。
        依据: 这两个阶段缺了直接等于「次日没有买入计划 / 成交没落账」, 而 warning 默认并入
        23:25 日摘要(buffer → `last_sent_day` 每日一次), 12-22 的 signal 缺日正是在时序上
        错过当日窗口, 直到用户 17:31 人工补跑才恢复(摘要未外发 = 真故障静默 18h+)。
        critical 在 notify.py 的摘要吸收闸门(L2097 `… and not severe …`)结构性不可达,
        23:00 触发也会立即送达, 不会被 23:25 队列吞掉。
      - `sell_order` / `settle` 缺日 → warning(保持原样, 不扩大告警面; 仍入聚合批)。
  · dedup window = 21600s(6h), dedup key = `sim_missing_{stage}_{date}`(逐项独立去重, 两档同键);
  · 聚合域 = `plan`(次日计划/模拟交易运行面; critical 直发仍按 severe 落 alert 群);
  · 首报策略 = signal/buy_fill 首报必达(critical 直发) / sell_order/settle 入聚合(warning)。
  · **不可判定(rc=2)也告警(2026-12-24 P1-2, RCA=alert-gap-rca-20261223 §7 P1-2)**:
    交易日历/账本 DB 缺失或读不了 = 本检查器「判不了」, 不等于健康。`--notify` 下同走
    critical + `--severe` 直发, 稳定键 `sim_days|unobservable|{reason}`(reason 枚举:
    calendar_missing/calendar_bad/db_missing/db_read_error/eval_error), dedup 21600s(6h)。
    依据: 旧版由 schedule_monitor 对 rc=2 只 `print("[warn] ...")`, 12-22 的日历故障下
    没有任何外发信号。**只本检查器(及 check_sim_trade_result)提级, 其余 checker rc=2
    保持只打印**(避免一次扩大全站告警面)。
  **默认 dry 只打印, `--notify` 才真发**(§18 L48: 真发链路先打桩; 自测用 --notify-script 指桩)。
  落签判据 = `notify_sent.py`(真实路由结果, 不看 rc); 未真发出则下轮重试。
  不发「恢复邮件」(告警消失即自然不再发, 与 check_preupload_backup.py 同口径)。

【输入依赖】`--repo`(默认 pick_repo.data_root())→ `<repo>/data/sim_trade.db`(只读 URI)
  + `<repo>/data/trade_dates.txt`。
【输出】stdout 判定行 + exit 0=OK/WARN(仅历史欠缺且非 strict) / 1=FAIL / 2=无法判定。
【用法】
  python3 scripts/check_sim_trade_days.py                      # dry, 最近 5 个交易日
  python3 scripts/check_sim_trade_days.py --notify             # 真发(signal/buy_fill 直发, 其余入聚合)
  python3 scripts/check_sim_trade_days.py --date 20261202 --strict
  python3 scripts/check_sim_trade_days.py --days 10 --now 2026-12-03T09:55:00+08:00
"""
from __future__ import annotations

import argparse
import json
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源
import sqlite3
import subprocess
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

SCRIPT_DIR = Path(__file__).absolute().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)

STAGES = ("signal", "buy_fill", "sell_order", "settle")
STAGE_INTENDED = {"signal": "22:45", "buy_fill": "09:50", "sell_order": "14:55", "settle": "22:50"}
STAGE_ORDER = {s: i for i, s in enumerate(STAGES)}
GRACE_MINUTES = 15
DEFAULT_DAYS = 5
DEFAULT_DEDUP_WINDOW = 21600  # 6h, 防 15min 轮询轰炸(与 check_preupload_backup.py 同款)
UNOBSERVABLE_DEDUP_WINDOW = 21600  # 6h; 不可判定(rc=2)稳定键窗, 与缺日键同量级
UNOBSERVABLE_KEY_PREFIX = "sim_days|unobservable|"
TIER_CRITICAL = "critical"
TIER_WARNING = "warning"
# 2026-12-23 P0-2(RCA 12-22): signal/buy_fill 缺日 = 次日没有买入计划 / 成交没落账,
# 必须 critical 直发; sell_order/settle 保持 warning 入聚合批, 不扩大告警面。
CRITICAL_STAGES = ("signal", "buy_fill")
TZ_NAME = "Asia/Shanghai"


def _localtz():
    try:
        from zoneinfo import ZoneInfo  # py>=3.9
        return ZoneInfo(TZ_NAME)
    except Exception:  # noqa: BLE001 - 退化到固定 +08:00, 不因 tzdata 缺失而无法判定
        from datetime import timezone
        return timezone(timedelta(hours=8))


TZ = _localtz()


def parse_now(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(TZ)
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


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


def stage_due_at(stage: str, date: str, now: datetime) -> bool:
    """该业务日的该阶段是否已过计划时点(+GRACE)。"""
    today = now.strftime("%Y%m%d")
    if date < today:
        return True
    if date > today:
        return False
    hh, mm = (int(x) for x in STAGE_INTENDED[stage].split(":"))
    planned = datetime.combine(now.date(), time(hh, mm), tzinfo=TZ) + timedelta(minutes=GRACE_MINUTES)
    return now >= planned


def collect_runs(con: sqlite3.Connection) -> tuple[set[tuple[str, str]], int]:
    """返回 {(stage, business_date)} 已运行集合 + 无法解析的 trigger_run 行数。"""
    runs: set[tuple[str, str]] = set()
    malformed = 0
    for row in con.execute("SELECT payload FROM sim_trade_event WHERE event_type='trigger_run'"):
        raw = row[0]
        try:
            rec = json.loads(raw) if raw else {}
        except ValueError:
            malformed += 1
            continue
        if not isinstance(rec, dict):
            malformed += 1
            continue
        stage = rec.get("stage")
        date = str(rec.get("date") or "")
        if stage in STAGE_INTENDED and len(date) == 8 and date.isdigit():
            runs.add((stage, date))
        else:
            malformed += 1
    return runs, malformed


def evaluate(runs: set[tuple[str, str]], calendar: list[str], now: datetime,
             *, date: str | None = None, days: int = DEFAULT_DAYS) -> dict:
    """纯判定(无 IO): 返回 {ok, failures, warnings, targets, missing, ...}。"""
    today = now.strftime("%Y%m%d")
    if date:
        if date not in calendar:
            return {"error": f"--date {date} 不在交易日历中(非交易日或日历缺失)"}
        targets = {date}
        # 显式日期 = 被校验对象; 其未到点的阶段不参与判定(如盘中手工预演)
        due = {(s, date) for s in STAGES if stage_due_at(s, date, now)}
        latest_due = {s: date for s in STAGES if (s, date) in due}
    else:
        past = [d for d in calendar if d <= today]
        if not past:
            return {"error": f"交易日历没有 <= 今天({today})的日期"}
        targets = set(past[-max(1, days):])
        due = {(s, d) for s in STAGES for d in targets if stage_due_at(s, d, now)}
        latest_due = {}
        for s in STAGES:
            cands = [d for d in past if (s, d) in due]
            if cands:
                latest_due[s] = max(cands)

    failures, warnings = [], []
    for stage, d in sorted(due, key=lambda x: (x[1], STAGE_ORDER[x[0]])):
        if (stage, d) in runs:
            continue
        item = {"stage": stage, "date": d, "key": f"sim_missing_{stage}_{d}"}
        (failures if latest_due.get(stage) == d and (stage, d) in due else warnings).append(item)
    # 注意: 显式 --date 时 latest_due 即该日; 未到点的 stage 不在 due 集合, 不会被误判缺失。

    return {
        "ok": not failures,
        "failures": failures,
        "warnings": warnings,
        "targets": sorted(targets),
        "due": len(due),
        "runs_total": len(runs),
        "latest_due": latest_due,
    }


def stage_tier(stage: str) -> str:
    """stage 缺日的告警档位: signal/buy_fill → critical(直发), 其余 → warning(聚合)。"""
    return TIER_CRITICAL if stage in CRITICAL_STAGES else TIER_WARNING


def do_notify(notify_script: Path, subject: str, detail: str, dedup_key: str,
              dedup_window: int = DEFAULT_DEDUP_WINDOW,
              tier: str = TIER_WARNING) -> bool:
    """真发(--notify); 落签判据 = notify_sent(真实路由结果, 不看 rc)。异常一律 False。

    tier=critical 时同时给 `--tier critical` + `--severe`: 前者走 notify.py 分级入口
    (立即 send, 摘要吸收闸门对 severe 结构性豁免), 后者保留 severe 语义标记(飞书 alert
    群路由/fail-critical 兜底), 双写防单一参数被误改回聚合。
    """
    try:
        from notify_sent import notify_sent  # noqa: E402
        cmd = [sys.executable, str(notify_script), subject,
               detail.replace("\n", "<br>"),
               "--tier", tier,
               "--dedup-key", dedup_key, "--dedup-window", str(dedup_window)]
        if tier == TIER_CRITICAL:
            cmd += ["--severe", "--from-prefix", "[告警]"]
        else:
            cmd += ["--from-prefix", "[告警·聚合]"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        out = (proc.stdout or "") + (proc.stderr or "")
        sent = notify_sent(out)
        if not sent:
            print(f"[sim-days] notify.py 未真发出(rc={proc.returncode}), 下轮重试: "
                  f"{out.strip()[-200:]}", file=sys.stderr)
        return sent
    except Exception as e:  # noqa: BLE001
        print(f"[sim-days] notify 异常(下轮重试): {e}", file=sys.stderr)
        return False


def unobservable(notify_script: Path, reason: str, detail: str, *,
                 notify_enabled: bool,
                 dedup_window: int = UNOBSERVABLE_DEDUP_WINDOW) -> None:
    """rc=2「无法判定」分支: 打印 + (--notify 时) critical 直发稳定键 `sim_days|unobservable|{reason}`。

    reason 是**枚举**而非自由文本, 同一根因 6h 内只报一次; detail 写清缺什么/期望什么。
    notify_enabled=False(dry)时只打印 WOULD_NOTIFY, 不发、不写盘(§18 L48)。
    """
    key = f"{UNOBSERVABLE_KEY_PREFIX}{reason}"
    print(f"SIM_DAYS_UNKNOWN 无法判定: {detail} key={key}")
    if not notify_enabled:
        print(f"WOULD_NOTIFY key={key} tier=critical (dry: 加 --notify 才真发)")
        return
    subject = "[告警] 模拟交易缺日检查无法判定"
    body = (
        f"check_sim_trade_days 判不了四阶段缺日状态(reason={reason}): {detail}\n"
        "判不了 ≠ 健康: 无法确认 signal/buy_fill/sell_order/settle 是否漏跑, 按故障处理。\n"
        "请核实 data/trade_dates.txt(交易日历, 含未来日期)与 data/sim_trade.db 是否存在可读,"
        "修复后重跑 python3 scripts/check_sim_trade_days.py --notify --strict。\n"
        f"dedup_key={key}"
    )
    do_notify(notify_script, subject, body, key, dedup_window, TIER_CRITICAL)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="模拟交易四阶段缺日巡检(G2)")
    ap.add_argument("--repo", default=str(data_root()),
                    help="数据仓根(含 data/sim_trade.db + data/trade_dates.txt)")
    ap.add_argument("--db", default=None, help="账本 DB(默认 <repo>/data/sim_trade.db)")
    ap.add_argument("--trade-dates", default=None, help="交易日历(默认 <repo>/data/trade_dates.txt)")
    ap.add_argument("--date", default=None, help="只校验该业务日 YYYYMMDD(缺失一律 FAIL)")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"窗口交易日数(默认 {DEFAULT_DAYS})")
    ap.add_argument("--now", default=None, help="注入当前时间(ISO, 测试冻结时钟用)")
    ap.add_argument("--strict", action="store_true", help="历史欠缺(WARN)也当 FAIL")
    ap.add_argument("--notify", action="store_true",
                    help="FAIL 时真发(默认 dry): signal/buy_fill 缺失 critical 直发; "
                         "sell_order/settle 入聚合队列")
    ap.add_argument("--dry-run", action="store_true", help="显式 dry(= 默认, 不真发)")
    ap.add_argument("--notify-script", default=None, help="notify.py 路径(自测打桩用)")
    ap.add_argument("--dedup-window", type=int, default=DEFAULT_DEDUP_WINDOW)
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    db_path = Path(args.db) if args.db else repo / "data" / "sim_trade.db"
    cal_path = Path(args.trade_dates) if args.trade_dates else repo / "data" / "trade_dates.txt"
    notify_script = Path(args.notify_script) if args.notify_script else SCRIPT_DIR / "notify.py"
    notify_enabled = args.notify and not args.dry_run

    try:
        now = parse_now(args.now)
    except ValueError as exc:
        # --now 注入格式坏(测试/手工): 同属「判不了」, 单独 reason 便于区分, 不冒充日历故障
        unobservable(notify_script, "now_bad", f"--now 无法解析: {exc}",
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2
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

    if not db_path.is_file():
        unobservable(notify_script, "db_missing", f"账本 DB 不存在 {db_path}",
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            runs, malformed = collect_runs(con)
        finally:
            con.close()
    except sqlite3.Error as exc:
        unobservable(notify_script, "db_read_error", f"读账本失败 {exc}",
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2

    result = evaluate(runs, calendar, now, date=args.date, days=args.days)
    if "error" in result:
        unobservable(notify_script, "eval_error", str(result["error"]),
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2

    for item in result["failures"]:
        print(f"MISSING stage={item['stage']} date={item['date']} level=FAIL key={item['key']}")
    for item in result["warnings"]:
        print(f"MISSING stage={item['stage']} date={item['date']} level=WARN key={item['key']}")
    if malformed:
        print(f"[sim-days] {malformed} 条 trigger_run 事件缺 stage/date, 无法计入已运行集合",
              file=sys.stderr)

    window = ",".join(result["targets"])
    if result["ok"] and not (args.strict and result["warnings"]):
        print(f"SIM_DAYS_OK window={window} due={result['due']} runs_total={result['runs_total']}"
              f" warn_history={len(result['warnings'])}")
        return 0

    to_alert = list(result["failures"])
    if args.strict:
        to_alert += result["warnings"]
    print(f"SIM_DAYS_FAIL window={window} missing={len(to_alert)}"
          f" latest={len(result['failures'])} history={len(result['warnings'])}")
    if args.notify and not args.dry_run:
        for item in to_alert:
            tier = stage_tier(item["stage"])
            subject = f"[告警] 模拟交易缺日: {item['stage']} {item['date']} 未运行"
            detail = (
                f"业务日 {item['date']} 的 {item['stage']} 阶段(计划时点 "
                f"{STAGE_INTENDED[item['stage']]})在账本 sim_trade_event 中没有 trigger_run 记录。\n"
                f"timer Persistent=false, 漏跑不会自动补; 请查 systemctl status "
                f"trade-sim-trade@{item['stage']}.service 与 data/logs/sim_trade_systemd.log。\n"
                + ("signal/buy_fill 缺日 = 次日无买入计划或成交未落账, 本告警 critical 直发。\n"
                   if tier == TIER_CRITICAL else "")
                + f"dedup_key={item['key']}"
            )
            do_notify(notify_script, subject, detail, item["key"], args.dedup_window, tier)
    else:
        for item in to_alert:
            print(f"WOULD_NOTIFY key={item['key']} tier={stage_tier(item['stage'])}"
                  f" (dry: 加 --notify 才真发)")
    return 1


if __name__ == "__main__":
    sys.exit(main())