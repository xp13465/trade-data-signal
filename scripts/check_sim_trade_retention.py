#!/usr/bin/env python3
"""check_sim_trade_retention.py — 模拟交易账本「备份 + 留存」完整性巡检(G4, 2026-12-03)。

【为什么需要它(病灶)】
  · sim_trade.db 2026-12-03 前**没有任何备份**: 盘毁 = 冻结信号/成交/审计事件全丢, 历史不可重算;
  · `data/logs/sim_trade_*.jsonl` 无生命周期管理, NOTES §48 AO 要求日志留存 5 年;
  · 「备份文件在不在」容易看, 但「备份是不是真的可用、台账是不是只增不减」没人机检。
  本脚本把这三件事变成可复现的退出码, 给备份链与留存策略做每日/人工兜底。

【判定口径(三层, 缺一即 FAIL)】
  ① R2 备份存在性: signal-backup2 私有桶 `backup/sim_trade_YYYYMMDD.db.gz` 至少 1 个,
     且最新一份日期距今天 <= --max-backup-age-days(默认 2 天, 覆盖周末/单次失败)。
     R2 列举失败 = 无法判定(rc=2), **不当成功**。
  ② JSONL 月份连续性: `data/logs/sim_trade_*.jsonl` 的日期覆盖月份, 从最早到最新不得缺月
     (缺月 = 周期中间断档, 5 年留存出现黑洞)。一条日志都没有 = FAIL「无日志」。
     且**最新日志月必须 >= 上一自然月**(2026-12-03 F4 补: 只查中间缺月会把「日志整体停写」
     判绿; 停写同样让 5 年留存断档)。
     **2026-12-03 返修:模拟交易日志与 `exec_audit_*.jsonl` 分开判**——两族日期并集会让
     「模拟交易日志停写」被「审计日志还在写」掩盖;现在各自查缺月/停写,互不兜底。
     **2026-12-03 批7返修:券商 IO 日志(`exec_broker_io_YYYYMM.jsonl`)同口径补月份连续性**
     (有日志时查缺月/停写;从未产生记「无,不计断档」)。
  ③ 台账行数单调不减: 最新本地热备 `data/backups/sim_trade_*.db` vs 活库, 5 张表逐表
     `活库 >= 备份`; 备份库比活库多 = 本地丢数据/回滚过, FAIL。无任何本地热备 = FAIL「无备份」。
     语义边界: 只证明「自最近一次热备以来没有变少」, 不是跨全历史的单调证明(历史单调由
     月度归档 + append-only 触发器共同保证, 见 sim_trade_db.py TRIGGER 定义)。

【输出/退出码】stdout 判定行; 0=三层全 PASS; 1=任一 FAIL; 2=无法判定(DB/日历/R2 缺失,
  以及**检查器内部异常** —— 顶层兜底收成 rc=2 + unobservable 告警, 绝不让 traceback 逃逸成 rc=1)。
【告警/四元组(2026-12-24 P0-5a 挂生产时声明, 登记 docs/ops/alert-checker-registry-20261015.md)】
  默认 tier=critical(`--severe` 直发; 备份/留存断档与「判不了」都是要人处理的事故);
  dedup window=86400s(键 `sim_retention_fail|{today}` / `sim_retention_unobservable|{today}`,
  按自然日一次, 发送成功才由 notify.py 落窗, 未真发出下轮重试);
  聚合域=`backup`; 首报策略=首报必达。
  调用方 = `schedule_monitor.sh` 尾部: 21:30 后(备份链 21:00 热备之后)每日至多跑一次,
  rc=1/rc=2 都 critical 直发(判不了≠健康)。不带 `--notify` 时只打印 WOULD_NOTIFY(dry)。
【dry/离线单测】--dump <json> 直接喂证据(不读 R2/DB), 判定纯函数可测:
  {"db_present": true, "live_counts": {...}, "backup_counts": {...},
   "backup_file": "...", "log_dates": ["20261101", ...], "r2_keys": ["backup/sim_trade_20261202.db.gz", ...],
   "today": "20261203", "r2_error": null}
【用法】
  python3 scripts/check_sim_trade_retention.py --repo /home/ubuntu/code/trade-data
  python3 scripts/check_sim_trade_retention.py --repo ... --notify   # rc!=0 时 critical 直发
  python3 scripts/check_sim_trade_retention.py --skip-r2          # 离线: R2 层记「未验证」→ rc2
  python3 scripts/check_sim_trade_retention.py --dump /tmp/evidence.json
"""
from __future__ import annotations

import argparse
import json
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))
import re
import sqlite3
import subprocess
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).absolute().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pick_repo import data_root  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
TABLES = ("sim_trade_signal", "sim_trade_order", "sim_trade_fill",
          "sim_trade_event", "sim_trade_trigger")
DEFAULT_MAX_AGE_DAYS = 2
DEFAULT_DEDUP_WINDOW = 86400  # 每日一次(四元组见 docstring)
DATE_RE = re.compile(r"(\d{8})")
# 券商 IO 日志是**月粒度** `exec_broker_io_YYYYMM.jsonl`(broker/io_log.py:path_for 用 %Y%m),
# 必须用 6 位月份正则单独解析;用 DATE_RE(\d{8}) 会一个都匹配不到 ⇒ 覆盖恒空(批7返修)。
MONTH_RE = re.compile(r"_(\d{6})\.jsonl$")
BACKUP_DATE_RE = re.compile(r"sim_trade_(\d{8})_\d{4,6}\.db$")


def _counts(db_path: Path) -> dict[str, int | None]:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {t: (con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] if t in existing else None)
                for t in TABLES}
    finally:
        con.close()


def _parse_log_name(name: str, *, month_granularity: bool = False) -> str | None:
    """从日志文件名解析日期:日粒度族取 YYYYMMDD,月粒度族(券商 IO)取 YYYYMM。

    抽成独立纯函数,readiness(check_exec_ready)可对真实文件名直接实测,
    不再靠「源码里出现 glob 字符串」假 PASS(批7返修)。
    """
    rx = MONTH_RE if month_granularity else DATE_RE
    m = rx.search(name)
    return m.group(1) if m else None


def _log_dates(log_dir: Path, patterns: tuple[str, ...] = ("sim_trade_*.jsonl",),
               *, month_granularity: bool = False) -> list[str]:
    """按文件族收集日志日期(模拟交易日志与执行合规审计**分开判**,防互相掩盖断档)。

    month_granularity=True 用于券商 IO 月粒度文件(`exec_broker_io_YYYYMM.jsonl`)。
    """
    dates = []
    if not log_dir.is_dir():
        return dates
    paths = [p for pat in patterns for p in log_dir.glob(pat)]
    for p in paths:
        token = _parse_log_name(p.name, month_granularity=month_granularity)
        if token:
            dates.append(token)
    return sorted(set(dates))


def _log_layer(dates: list[str], today: str | None, label: str) -> tuple[int, list[str], list[str]]:
    """单一日志族的连续性判定:无日志/中间缺月/最新月落后 ⇒ FAIL(1),否则 PASS(0)。"""
    if not dates:
        return 1, [], [f"{label}: 无日志"]
    gaps = missing_months(dates)
    stale = None
    pm = prev_month(today) if today else None
    if pm and dates[-1][:6] < pm:
        stale = (dates[-1][:6], pm)
    if gaps or stale:
        fails = []
        if gaps:
            fails.append(f"{label} 月份断档: 缺 {','.join(gaps)}"
                         f"(日志范围 {dates[0]}~{dates[-1]})")
        if stale:
            fails.append(f"{label} 最新日志月 {stale[0]} 落后于上一自然月 {stale[1]}"
                         f"(日志停写? 最新一条 {dates[-1]})")
        return 1, [], fails
    return 0, [f"{label} 月份连续: {dates[0][:6]}~{dates[-1][:6]}({len(dates)} 条)"], []


def _newest_backup(backup_dir: Path) -> tuple[Path | None, str | None]:
    if not backup_dir.is_dir():
        return None, None
    best = None
    for p in backup_dir.glob("sim_trade_*.db"):
        m = BACKUP_DATE_RE.search(p.name)
        if m and (best is None or m.group(1) > best[1]):
            best = (p, m.group(1))
    return best if best else (None, None)


def missing_months(dates: list[str]) -> list[str]:
    """返回 [最早月, 最新月] 之间缺失的 YYYYMM 列表。"""
    months = sorted({d[:6] for d in dates})
    if len(months) < 2:
        return []
    y, m = int(months[0][:4]), int(months[0][4:])
    last = months[-1]
    out = []
    while True:
        cur = f"{y:04d}{m:02d}"
        if cur == last:
            break
        if cur not in months:
            out.append(cur)
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def prev_month(today: str) -> str | None:
    """today(YYYYMMDD) 的上一自然月(YYYYMM)。today 非法返回 None。"""
    try:
        y, m = int(today[:4]), int(today[4:6])
    except (TypeError, ValueError, IndexError):
        return None
    if not 1 <= m <= 12:
        return None
    y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return f"{y:04d}{m:02d}"


def judge(ev: dict) -> tuple[int, list[str], list[str]]:
    """纯判定: 返回 (rc, pass_lines, fail_lines)。"""
    ok, fails = [], []
    today = ev.get("today")
    # ① R2 备份
    if ev.get("r2_error"):
        fails.append(f"R2 列举失败,无法判定备份存在性: {ev['r2_error']}")
        rc_r2 = 2
    elif ev.get("r2_keys") is None:
        fails.append("R2 层未验证(--skip-r2): 备份存在性未知")
        rc_r2 = 2
    else:
        keys = ev["r2_keys"]
        dates = sorted(m.group(1) for k in keys if (m := re.search(r"sim_trade_(\d{8})\.db(?:\.gz)?$", k)))
        if not dates:
            fails.append("无备份: R2 backup/ 下没有任何 sim_trade_* 备份对象")
            rc_r2 = 1
        else:
            ok.append(f"R2 备份: 最新 {dates[-1]}(共 {len(dates)} 份)")
            rc_r2 = 0
            if today:
                lag = (datetime.strptime(today, "%Y%m%d").date()
                       - datetime.strptime(dates[-1], "%Y%m%d").date()).days
                if lag > int(ev.get("max_age_days", DEFAULT_MAX_AGE_DAYS)):
                    fails.append(f"R2 最新备份 {dates[-1]} 落后 {lag} 天(阈值 {ev.get('max_age_days')})")
                    rc_r2 = 1
    # ② JSONL 月份(2026-12-03 返修:模拟交易日志与 exec_audit 分开判,防一方停写被
    # 另一方的日期并集掩盖)。最新日志月必须 >= 上一自然月,更旧即留存断档。
    sim_dates = ev.get("log_dates") or []
    rc_log, sim_ok, sim_fails = _log_layer(sim_dates, today, "模拟交易日志")
    ok.extend(sim_ok)
    fails.extend(sim_fails)
    audit_dates = ev.get("audit_dates")
    rc_audit = 0
    if audit_dates is not None:
        if not audit_dates:
            ok.append("exec_audit 日志: 无(合规链路尚未产生,不计为断档)")
        else:
            rc_audit, audit_ok, audit_fails = _log_layer(audit_dates, today, "exec_audit 日志")
            ok.extend(audit_ok)
            fails.extend(audit_fails)
    # 批 7 返修:券商 IO 日志同口径月份连续性(缺失键=兼容旧证据,不判;[] = 尚未产生)。
    broker_dates = ev.get("broker_dates")
    rc_broker = 0
    if broker_dates is not None:
        if not broker_dates:
            ok.append("exec_broker_io 日志: 无(尚未产生,不计为断档)")
        else:
            rc_broker, broker_ok, broker_fails = _log_layer(
                broker_dates, today, "exec_broker_io 日志")
            ok.extend(broker_ok)
            fails.extend(broker_fails)
    # ③ 行数单调
    live, backup = ev.get("live_counts"), ev.get("backup_counts")
    if not ev.get("db_present"):
        fails.append("活库 sim_trade.db 不存在,无法判定行数单调")
        rc_cnt = 2
    elif not backup:
        fails.append("无备份: 没有本地热备 data/backups/sim_trade_*.db,无法证明可恢复")
        rc_cnt = 1
    else:
        bad = []
        for t in TABLES:
            lc, bc = live.get(t), backup.get(t)
            if lc is None or bc is None:
                bad.append(f"{t}(表缺失 live={lc} backup={bc})")
            elif lc < bc:
                bad.append(f"{t}(活库 {lc} < 备份 {bc})")
        if bad:
            fails.append("行数回退: " + "; ".join(bad))
            rc_cnt = 1
        else:
            ok.append(f"行数单调: 活库 >= 最新热备 ({ev.get('backup_file') or '?'}, "
                      + ",".join(f"{t}={live.get(t)}" for t in TABLES) + ")")
            rc_cnt = 0
    # 退出码优先级: 确定性失败(1) > 无法判定(2) > 通过(0)。
    # 一层 FAIL + 另一层未知时必须报 1(确有缺失), 不能让「未知」把已知失败盖掉。
    layers = [rc_r2, rc_log, rc_audit, rc_broker, rc_cnt]
    rc = 1 if 1 in layers else (2 if 2 in layers else 0)
    return rc, ok, fails


def collect_evidence(repo: Path, *, skip_r2: bool, max_age_days: int, today: str) -> dict:
    db_path = repo / "data" / "sim_trade.db"
    log_dir = repo / "data" / "logs"
    backup_dir = repo / "data" / "backups"
    ev = {"today": today, "max_age_days": max_age_days, "db_present": db_path.is_file(),
          "live_counts": {}, "backup_counts": {}, "backup_file": None,
          "log_dates": _log_dates(log_dir, ("sim_trade_*.jsonl",)),
          "audit_dates": _log_dates(log_dir, ("exec_audit_*.jsonl",)),
          "broker_dates": _log_dates(log_dir, ("exec_broker_io_*.jsonl",),
                                     month_granularity=True),
          "r2_keys": None, "r2_error": None}
    if ev["db_present"]:
        ev["live_counts"] = _counts(db_path)
    bak, bak_date = _newest_backup(backup_dir)
    if bak:
        ev["backup_file"] = f"{bak.name}({bak_date})"
        ev["backup_counts"] = _counts(bak)
    if not skip_r2:
        try:
            import upload_r2 as ur
            ev["r2_keys"] = ur._list_keys("backup/sim_trade_", bucket=ur.BACKUP_BUCKET)
        except Exception as exc:  # noqa: BLE001 - 凭据/网络失败 = 无法判定, 不当成功
            ev["r2_error"] = f"{type(exc).__name__}: {exc}"
    return ev


def do_notify(notify_script: Path, subject: str, detail: str, dedup_key: str,
              dedup_window: int) -> bool:
    """真发(--notify); 判据 = notify_sent(真实路由结果, 不看 rc)。异常一律 False。

    与 check_sim_trade_result.py 同款(同一事实源不复制判定逻辑): 发送成功才由 notify.py
    落去重窗, 失败 ⇒ 调用方下轮重试(首报必达)。
    """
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
            print(f"[sim-retention] notify.py 未真发出(rc={proc.returncode}), 下轮重试: "
                  f"{out.strip()[-200:]}", file=sys.stderr)
        return sent
    except Exception as e:  # noqa: BLE001
        print(f"[sim-retention] notify 异常(下轮重试): {e}", file=sys.stderr)
        return False


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="模拟交易账本备份+留存完整性巡检(G4)")
    ap.add_argument("--repo", default=str(data_root()), help="数据仓根(含 data/)")
    ap.add_argument("--skip-r2", action="store_true", help="不查 R2(离线); R2 层判无法判定 rc2")
    ap.add_argument("--max-backup-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS)
    ap.add_argument("--today", default=None, help="注入今天 YYYYMMDD(测试冻结时钟)")
    ap.add_argument("--dump", default=None, help="证据 JSON 路径(离线单测; 不读真实源)")
    ap.add_argument("--notify", action="store_true",
                    help="rc=1/rc=2 时 critical 直发(schedule_monitor 21:30 后调用)")
    ap.add_argument("--notify-script", default=None, help="notify.py 路径(自测打桩用)")
    ap.add_argument("--dedup-window", type=int, default=DEFAULT_DEDUP_WINDOW,
                    help="告警去重窗秒(默认 86400=每日一条)")
    args = ap.parse_args(argv)

    today = args.today or datetime.now(TZ).strftime("%Y%m%d")
    if args.dump:
        ev = json.loads(Path(args.dump).read_text(encoding="utf-8"))
        ev.setdefault("today", today)
        ev.setdefault("max_age_days", args.max_backup_age_days)
    else:
        ev = collect_evidence(Path(args.repo), skip_r2=args.skip_r2,
                              max_age_days=args.max_backup_age_days, today=today)

    rc, ok_lines, fails = judge(ev)
    for line in ok_lines:
        print(f"  [OK] {line}")
    for line in fails:
        print(f"  [FAIL] {line}")
    if rc == 0:
        print(f"SIM_RETENTION_OK today={today}")
        return 0
    unknown = rc == 2
    label = "无法判定" if unknown else "异常"
    key = f"sim_retention_{'unobservable' if unknown else 'fail'}|{today}"
    print(f"SIM_RETENTION_{'UNKNOWN' if unknown else 'FAIL'} today={today} failures={len(fails)}")
    subject = f"[告警] 模拟交易账本备份/留存{label}"
    body = (
        f"check_sim_trade_retention 判定模拟交易账本备份/留存{label}(today={today}):\n"
        + "\n".join(f"- {f}" for f in fails)
        + "\n判不了 ≠ 健康: R2 备份是否≤2天 / JSONL 月份是否连续 / 活库行数是否≥最新热备, "
          "任一层读不到都按事故处理。\n"
          "请核实 data/sim_trade.db、data/backups/sim_trade_*.db、data/logs/sim_trade_*.jsonl "
          "与 R2 backup/ 前缀是否可读,修复后重跑 "
          "python3 scripts/check_sim_trade_retention.py --repo <数据仓> --notify。\n"
        f"dedup_key={key}"
    )
    if args.notify:
        notify_script = (Path(args.notify_script) if args.notify_script
                         else SCRIPT_DIR / "notify.py")
        if do_notify(notify_script, subject, body, key, args.dedup_window):
            print(f"SIM_RETENTION_NOTIFY_SENT key={key}")
        else:
            print(f"SIM_RETENTION_NOTIFY_FAILED key={key}(下轮重试)")
    else:
        print(f"WOULD_NOTIFY key={key} tier=critical (dry: 加 --notify 才真发)")
    return rc


def _argv_notify_options(argv: list[str]) -> tuple[bool, Path]:
    """从原始 argv 取 --notify / --notify-script(供 main 兜底分支用:
    内部异常发生在 argparse 之后, 拿不到 args 对象)。"""
    notify_on = "--notify" in argv
    script = SCRIPT_DIR / "notify.py"
    if "--notify-script" in argv:
        i = argv.index("--notify-script")
        if i + 1 < len(argv):
            script = Path(argv[i + 1])
    return notify_on, script


def main(argv: list[str] | None = None) -> int:
    """CLI 入口兜底: 检查器自身未捕获异常一律收成 rc=2(无法判定)。

    为什么(F1, 2026-12-24 审查): 备份库损坏(垃圾字节/非 sqlite)时 _counts 抛 DatabaseError,
    异常若逃逸 → 进程 exit=1, schedule_monitor 会把它当成「业务异常(已 critical 直发)」打印,
    实际既没 notify 也没落签; 真正原因(traceback)也在 stderr 被截断丢弃。改 rc=2 走「无法判定」
    分支 + unobservable 键 critical 直发(判不了≠健康), 与 check_sim_trade_result.py B6 同款。
    """
    try:
        return _main(argv)
    except SystemExit:  # argparse --help/坏参数: 保持原语义
        raise
    except Exception as exc:  # noqa: BLE001 - 任何内部异常都不许逃逸成 exit=1
        args = sys.argv[1:] if argv is None else argv
        # --today 显式给了就用(测试冻结时钟, L51); 否则取真实今天
        today = None
        if "--today" in args:
            i = args.index("--today")
            if i + 1 < len(args):
                today = args[i + 1]
        today = today or datetime.now(TZ).strftime("%Y%m%d")
        key = f"sim_retention_unobservable|{today}"
        print(f"SIM_RETENTION_UNKNOWN 无法判定: 检查器内部异常 {type(exc).__name__}: {exc}",
              file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        notify_on, script = _argv_notify_options(args)
        body = (
            f"check_sim_trade_retention 内部异常,判不了备份/留存(R2 备份是否≤2天 / JSONL 月份是否"
            f"连续 / 活库行数是否≥最新热备): {type(exc).__name__}: {exc}\n"
            "判不了 ≠ 健康: 常见原因是 data/backups/sim_trade_*.db 损坏或 data/sim_trade.db 读不了。\n"
            "请检查上述文件完整性,修复后重跑 "
            "python3 scripts/check_sim_trade_retention.py --repo <数据仓> --notify。\n"
            f"dedup_key={key}"
        )
        if notify_on:
            if do_notify(script, "[告警] 模拟交易账本备份/留存无法判定", body, key,
                         DEFAULT_DEDUP_WINDOW):
                print(f"SIM_RETENTION_NOTIFY_SENT key={key}")
            else:
                print(f"SIM_RETENTION_NOTIFY_FAILED key={key}(下轮重试)")
        else:
            print(f"WOULD_NOTIFY key={key} tier=critical (dry: 加 --notify 才真发)")
        return 2


if __name__ == "__main__":
    sys.exit(main())