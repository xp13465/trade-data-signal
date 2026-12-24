#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_exec_timers_fresh.py —— 执行器 11 个 timer「静默停止」数据级看门狗(2026-12-04)。

【为什么需要它(病灶)】
  云上 2026-12-04 00:00 已装 7 个执行器相关 timer(+2026-12-24 补 4 个 sim stage):
    trade-nextday-exec@{place,confirm,tail,sell,summary}.timer(09:15/09:45/14:57/14:58/15:05)
    trade-sell-due-reminder.timer(14:50) / trade-sim-reconcile.timer(23:05)
  2026-12-24 P1-2(RCA alert-gap-rca-20261223 §7)再补 4 个 sim stage timer:
    trade-sim-trade-{signal,buy-fill,sell-order,settle}.timer(22:45/09:50/14:55/22:50)
  但现有监控各有盲区,都对「timer 静默停止(非 failed)」无数据级兜底:
    · ops_monitor 只比「已登记 unit 集合」与 timer 调度态(NextElapse 有没有), 不判「计划点
      到了但根本没触发」; schedule_monitor 的任务清单不含这些 timer;
    · 全部 timer `Persistent=false` ⇒ 漏跑不自动补, 漏一次就是永久少一次。
  AUTO_EXEC 一旦打开, 漏跑 = 不挂单 / 不撤单 / 不卖; sim stage timer 漏跑 = 仿真当日
  定格/成交/结算缺失(业务结果缺失另由 check_sim_trade_result 兜底), 必须有独立告警。

【判定口径(只读 systemd 真值)】
  · 对每条 timer 读 `systemctl show <unit> -p LoadState -p ActiveState -p SubState
    -p LastTriggerUSec`(只读; 不用 --value, 避免空值/顺序歧义, 同 unit_truth 理由)。
  · 交易日(源 = `data/trade_dates.txt`, 与 app/calendar、check_sim_trade_days 同源)才判;
    非交易日/周末/节假日直接 exit 0, 不告警、不写状态。
  · 每条 timer 的「最近应触发时点」= 过去 5 个交易日内、`日期+计划时点+宽限` 已 <= now 的
    最大者(跨日回看: 例如周一 09:55 回看上周五 23:05 的 reconcile / 22:50 的 sim settle)。
  · 判定:
      - timer 不存在/未加载(LoadState != loaded) → 告警「unit 不存在/未加载」;
      - timer 被停(ActiveState 非 active/activating/reloading, 含 failed) → 告警「timer 已停止」;
      - 到点 + 宽限后 LastTriggerUSec 仍早于应触发时点(或从未触发) → 告警「静默未触发」;
      - LastTriggerUSec 在未来 > 5 分钟(时钟/数据异常) → 告警「触发时刻异常」。
    文案互相区分(key 前缀也不同), 不把「停了」「没到点」「时钟坏」混成一句。
  · 首轮豁免(F1/D5): LastTrigger 为空且 ActiveEnterTimestamp 在 24h 内(新装 timer 还没到首个
    应触发点) → 判 not_due, 不告警、不判健康、不发假恢复; 装完满 24h 仍从未触发才告警。

【告警(四元组, 登记见 docs/ops/alert-checker-registry-20261015.md)】
  · 默认 tier = critical(`--severe`, 执行链漏跑=真金白银风险, 首报必达);
  · dedup window = 86400s(24h)。**双层**: ①本脚本 state 文件按 key 记 last_fired, 24h 内同 key
    不重复; ②同命令行同时给 notify.py `--dedup-key/--dedup-window`, 防 state 丢失时重复轰炸。
    key = `exec_timer_{kind}|{unit}|{应触发时点 YYYYMMDDTHHMM}|g{代数}`(含 unit + 应触发时点);
    **代数(F1)**: state 存 `_generations{unit: n}`, 每发一次恢复 n+1; 恢复后同日再异常会拿到
    新 key(新 notify dedup 窗), 不会被恢复前的 24h 窗吞掉; 恢复消息键带同代数, 也不被旧窗吞。
  · 聚合域 = `exec`(自动交易执行链, 与 scripts/exec_alerts.py 同域);
  · 首报策略 = 首报必达(新 key 直发; 同 key 24h 窗抑制; 恢复后再次异常按新代数 key 重新计窗)。

【恢复】
  状态文件里键对应的 timer 在本轮判定为健康(已加载 + active + LastTrigger >= 应触发时点)
  → 发一次 `[恢复]` 并删键(模式照 check_data_gap_alerts.run_alerts 的恢复环; 一轮只发一次,
  不会因同轮多轮询重复); 该 unit 的代数 +1(见上 F1)。状态文件 =
  `data/alerts/exec_timer_watch_state.json`(`alert_state.json` 同模式: key -> 状态 -> 恢复;
  但**不写共享 alert_state.json** —— 那两个消费者(schedule_monitor._quiet_route_recoveries /
  alert_stale_sweep)按 event_id 协议判活跃, 本检查是独立 checker, 写进去会被误判/误关,
  风险大于收益)。

【安全闸(§18 L48: 真发链路先打桩)】
  默认 **dry-run**: 只打印判定与 WOULD_NOTIFY, 不写状态、不 spawn notify。
  `--notify` 且环境 `EXEC_ALERTS_ENABLED=1`(与 scripts/exec_alerts.py 同一开关, 执行器未启用时
  随 AUTO_EXEC 一起打开)才真发; `--notify-script` 可指向桩(自测用), 断言零外发用
  scripts/tests/_zero_outbound.py。`EXEC_TIMER_WATCH_MUTE=1` 或 `--mute` = 临时静音(不判定)。

【边界(诚实标注)】
  · 本检查自身靠外部调度器(timer)驱动, 调度器挂 = 本检查也不跑(元监控代价)。建议调用时点
    避开既有任务: 09:58 / 15:15 / 23:15(09:55 与 trade-intraday-snapshot 同点, 故后移 3 分钟;
    见 docs/auto-trade/executor-systemd-sample.md §6)。
  · 只判「有没有触发」, 不判「跑得对不对」(业务正确性归 nextday_exec 自身告警/对账)。
  · LastTriggerUSec 是「timer 触发」时刻(systemd 墙钟, 云上 TZ=Asia/Shanghai), 不是 service
    完成时刻; 本检查不判耗时, 耗时/超时由 service 的 systemd 失败态与 check_failed_units 兜底。
  · systemctl 读不到(权限/二进制缺失/全部 timer 都空 / 单条读不到但有其它 findings) → rc=2,
    不猜、不误报; 单条读不到的 unit 不当健康(不发假恢复)。
  · 交易日历最新日期 < 今天(日历陈旧/取不到) → rc=2 无法判定, 不把「无今日日历」当休市。
  · 非交易日跳过意味着「周五漏跑」要等下周一 09:58 才被回看告警(见上「跨日回看」)。

【用法】
  python3 scripts/check_exec_timers_fresh.py                     # dry(默认), 冻结时钟可选 --now
  python3 scripts/check_exec_timers_fresh.py --notify            # 真发(需 EXEC_ALERTS_ENABLED=1)
  python3 scripts/check_exec_timers_fresh.py --now 2026-12-04T09:55:00+08:00 --trade-dates ... \\
      --systemctl-dump /tmp/units.json --repo /tmp/x --notify --notify-script /tmp/stub.py
  退出码: 0=本轮完成(健康, 或异常已交 notify 发出/被 24h 窗抑制; 非交易日/静音同) /
          1=仅 dry 模式发现异常(手跑/CI 可见) / 2=无法判定/单条读不到/告警未确认发出。
          ⚠️ **不因「发现故障」而 exit 非 0**: 本脚本作为独立 trade-*.service 跑, exit 1 会被
          check_failed_units 当单元失败再报一次(与自身告警重复); 与 check_monitor_heartbeat 同口径。
          ⚠️ 因此安装时 `EXEC_ALERTS_ENABLED` 必须随 AUTO_EXEC 一起置 1(D10); 若保持 0, 发现异常
          会走 dry 分支 exit 1, 仍会被 check_failed_units 二次告警(且拿不到本脚本正文)。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源

SCRIPT_DIR = Path(__file__).absolute().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)
from notify_sent import notify_state  # noqa: E402  (三态判据单一实现)
from unit_truth import systemd_available  # noqa: E402  (平台+二进制双判, 不真跑)

TZ_NAME = "Asia/Shanghai"
DEFAULT_DEDUP_WINDOW = 86400
DEFAULT_LOOKBACK_TRADING_DAYS = 5
STATE_REL_PATH = Path("data") / "alerts" / "exec_timer_watch_state.json"
_STATE_MAX_AGE_DAYS = 30  # 状态文件里长期无恢复的键兜底清理(防无限增长)
ALERT_DOMAIN = "exec"
FUTURE_TOLERANCE = timedelta(minutes=5)      # D6: LastTrigger 超前 > 5 分钟 = 时钟/数据异常
FIRST_RUN_EXEMPT_WINDOW = timedelta(hours=24)  # D5: 新装 timer 24h 内未触发 = 首轮豁免
_SEND_TIMEOUT = 20          # D12/P1-2: 单次 notify 超时; 11 条 timer 保守上界 22 次发送 ×20s
                            # + 11×systemctl 10s = 550s < 600s 外层(2026-12-24 加入 4 个 sim stage
                            # timer 后重算; 实测 notify 单次 max ~5s, 20s 留 4 倍梯度)
GENERATIONS_STATE_KEY = "_generations"


def _localtz():
    try:
        from zoneinfo import ZoneInfo  # py>=3.9
        return ZoneInfo(TZ_NAME)
    except Exception:  # noqa: BLE001 - 退化到固定 +08:00, 不因 tzdata 缺失而无法判定
        return timezone(timedelta(hours=8))


TZ = _localtz()

# ⚠️ 与 docs/auto-trade/executor-systemd-sample.md §0.0 + docs/deploy/systemd-units-20260912.md
#    §2.45 的云上实际时点逐条对齐(2026-12-04 10:00 调整后的值)。改时点必须两处一起改。
#    grace 口径(2026-12-04 复审 F2 统一 10 分钟): LastTriggerUSec 是「触发时刻」, 正常 1s 内;
#    宽限只给 systemd 调度/时钟抖动余量, 不是给任务耗时(耗时看 service 终态, 不看 LastTrigger)。
#    ⚠️ 10 分钟必须能覆盖三个检查点: 15:15 档要看到 summary 15:05(15:05+10=15:15, 含等号)、
#    23:15 档要看到 reconcile 23:05(23:05+10=23:15, 含等号)——两者都卡在边界, 故判据用 `<= now`。
@dataclass(frozen=True)
class TimerSpec:
    unit: str
    planned: str          # HH:MM, Asia/Shanghai
    grace_minutes: int
    label: str


DEFAULT_TIMERS: tuple[TimerSpec, ...] = (
    TimerSpec("trade-nextday-exec@place.timer", "09:15", 10, "挂单"),
    TimerSpec("trade-nextday-exec@confirm.timer", "09:45", 10, "成交确认"),
    TimerSpec("trade-sell-due-reminder.timer", "14:50", 10, "到期卖出提醒"),
    TimerSpec("trade-nextday-exec@tail.timer", "14:57", 10, "尾盘兜底"),
    TimerSpec("trade-nextday-exec@sell.timer", "14:58", 10, "到期卖出"),
    TimerSpec("trade-nextday-exec@summary.timer", "15:05", 10, "当日汇总"),
    TimerSpec("trade-sim-reconcile.timer", "23:05", 10, "模拟账本对账"),
    # ── P1-2(2026-12-24, RCA alert-gap-rca-20261223 §7 P1-2): 4 个 sim stage timer 纳入 ──
    # 此前只含 sim-reconcile; 这 4 个 timer 被停/删时, 仿真链只能等 check_sim_trade_days
    # 的 warning(再进 23:25 摘要)= 等于没有及时告警。
    # 职责分工(避免同一停摆重复告警): 它们的**单元级存活**(missing/inactive/disabled)由
    # WATCHMAN_UNITS(check_failed_units, 每 15min)负责 —— 15 分钟内叫; 本层只判
    # 「到点没触发(stale)/时钟异常」并能发恢复, missing/inactive 见 LIVENESS_DELEGATED_UNITS
    # 被过滤掉(不在两层各叫一遍)。
    # 时点源 = docs/ops/systemd/trade-sim-trade-{signal,buy-fill,sell-order,settle}.timer
    # (OnCalendar Mon..Fri; 改时点须与本处同步, 同 DEFAULT_TIMERS 顶部注释纪律)。
    TimerSpec("trade-sim-trade-signal.timer", "22:45", 10, "仿真信号定格"),
    TimerSpec("trade-sim-trade-buy-fill.timer", "09:50", 10, "仿真买入成交落账"),
    TimerSpec("trade-sim-trade-sell-order.timer", "14:55", 10, "仿真到期卖出"),
    TimerSpec("trade-sim-trade-settle.timer", "22:50", 10, "仿真结算确认"),
)

# P1-2(2026-12-24): 这 4 个 sim stage timer 的「单元级存活」(missing/inactive)由
# alert_denoise_rules.WATCHMAN_UNITS(check_failed_units, 每 15min)判; 本层负责
# 「到点没触发(stale)/clock_skew」与恢复。同一停摆只在责任层叫一次(避免重复告警)。
LIVENESS_DELEGATED_UNITS = frozenset({
    "trade-sim-trade-signal.timer",
    "trade-sim-trade-buy-fill.timer",
    "trade-sim-trade-sell-order.timer",
    "trade-sim-trade-settle.timer",
})
DELEGATED_FINDING_KINDS = frozenset({"missing", "inactive"})


def filter_delegated_findings(findings: list[dict]) -> tuple[list[dict], list[dict]]:
    """把「存活已委托给 WATCHMAN 层」的 findings 分出来: 返回 (本层负责, 已委托)。

    只过滤 LIVENESS_DELEGATED_UNITS 的 missing/inactive; stale/clock_skew 仍由本层负责
    (WATCHMAN 只判 ActiveState/UnitFileState, 看不到「active 但计划点没触发」)。
    """
    kept, delegated = [], []
    for f in findings:
        if f.get("unit") in LIVENESS_DELEGATED_UNITS \
                and f.get("kind") in DELEGATED_FINDING_KINDS:
            delegated.append(f)
        else:
            kept.append(f)
    return kept, delegated

_SHOW_PROPS = ("LoadState", "ActiveState", "SubState", "LastTriggerUSec", "ActiveEnterTimestamp")
_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_USEC_RE = re.compile(r"^\d{10,}$")


# ────────────────────────────────────────────────────────────────
# 纯函数: 时间 / 交易日历 / 判定
# ────────────────────────────────────────────────────────────────
def parse_now(raw: str | None) -> datetime:
    """注入/当前时刻 → Asia/Shanghai aware datetime(测试冻结时钟用, 禁依赖真实 today)。"""
    if not raw:
        return datetime.now(TZ)
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def load_trading_dates(path: Path) -> list[str]:
    """读 data/trade_dates.txt(一行一个 YYYYMMDD) → 升序去重列表; 缺失/空 → 抛异常。

    刻意不复用 check_sim_trade_days.load_trading_dates: 那个模块 import 时会
    `os.environ.setdefault("NOTIFY_SOURCE", "check_sim_trade_days.py")`, 会把本脚本的
    告警来源标错(notify 台账 source 溯源)。解析规则与其逐字相同(8 位数字行)。
    """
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


def parse_systemd_time(value) -> datetime | None:
    """systemd 墙钟属性(LastTriggerUSec / ActiveEnterTimestamp)→ aware datetime(Asia/Shanghai)。

    systemd 云上墙钟格式: `Thu 2026-12-04 09:15:01 CST`(TZ=Asia/Shanghai); 也兼容
    `2026-12-04 09:15:01` 与微秒整数串(此时是绝对 epoch, 直接换算, 不按本地墙钟猜)。
    `n/a`/`0`/空 → None(从未触发)。
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s or s in ("n/a", "N/A", "0"):
        return None
    if _USEC_RE.match(s):
        try:
            return datetime.fromtimestamp(int(s) / 1_000_000, TZ)
        except (OverflowError, OSError, ValueError):
            return None
    m = _TS_RE.search(s)
    if not m:
        return None
    try:
        # 云上 systemd 墙钟 = Asia/Shanghai; 显式按 TZ 解释, 避免在非 +08 机器(CI)上漂移。
        return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except ValueError:
        return None


def parse_last_trigger(value) -> datetime | None:
    """兼容旧名(语义 = parse_systemd_time);保留给用例/调用方。"""
    return parse_systemd_time(value)


def latest_due_point(spec: TimerSpec, calendar: list[str], now: datetime) -> datetime | None:
    """最近一个「已过计划时点 + 宽限」的应触发时刻(跨交易日回看, 时间窗内取最大)。"""
    today = now.strftime("%Y%m%d")
    past = [d for d in calendar if d <= today][-DEFAULT_LOOKBACK_TRADING_DAYS:]
    best = None
    hh, mm = (int(x) for x in spec.planned.split(":"))
    for day in past:
        planned = datetime(int(day[:4]), int(day[4:6]), int(day[6:8]), hh, mm, tzinfo=TZ)
        if planned + timedelta(minutes=spec.grace_minutes) <= now:
            if best is None or planned > best:
                best = planned
    return best


def finding_key(kind: str, unit: str, expected: datetime, generation: int = 0) -> str:
    """去重/恢复键: 含 unit + 应触发时点 + 恢复代数(F1)。

    代数(同 unit 每次恢复 +1)让「恢复后同日再异常」拿到新的 notify dedup key,
    不被恢复前 24h 窗吞掉; 恢复消息键同样带代数, 不被旧窗吞。
    """
    return f"exec_timer_{kind}|{unit}|{expected.strftime('%Y%m%dT%H%M')}|g{int(generation)}"


def _verdict(spec: TimerSpec, props: dict, expected: datetime | None, now: datetime) -> dict:
    """单条 timer 判定 → {kind, detail, ...}。

    kind ∈ healthy/stale/inactive/missing/not_due/unreadable/clock_skew。
    """
    load = str(props.get("LoadState") or "").strip()
    active = str(props.get("ActiveState") or "").strip()
    last = parse_systemd_time(props.get("LastTriggerUSec"))
    active_enter = parse_systemd_time(props.get("ActiveEnterTimestamp"))
    base = {"unit": spec.unit, "label": spec.label, "planned": spec.planned,
            "grace_minutes": spec.grace_minutes,
            "expected": expected.strftime("%Y-%m-%d %H:%M") if expected else None,
            "last_trigger": last.strftime("%Y-%m-%d %H:%M:%S") if last else None,
            "active_enter": active_enter.strftime("%Y-%m-%d %H:%M:%S") if active_enter else None,
            "load_state": load or None, "active_state": active or None}
    if not props:
        # 单条读不到 ≠ 被删: 被删会返回 LoadState=not-found(非空)。诚实标「无法判定」,
        # 不冒充「不存在」告警、也不当健康(不做恢复)。
        base.update(kind="unreadable", detail="systemctl 读取为空/失败, 无法判定该 unit")
        return base
    if not load or load != "loaded":
        base.update(kind="missing",
                    detail=f"unit 不存在/未加载(LoadState={load or '读取不到'})")
        return base
    if active not in ("active", "activating", "reloading"):
        base.update(kind="inactive",
                    detail=f"timer 已停止(ActiveState={active or '读取不到'}), 不会按计划触发")
        return base
    if expected is None:
        base.update(kind="not_due", detail="今天/最近交易日的计划时点尚未到(含宽限)")
        return base
    if last is not None and last > now + FUTURE_TOLERANCE:
        # D6: systemd 报的触发时刻在未来 = 时钟回拨/属性被写坏, 不能当健康。
        base.update(kind="clock_skew",
                    detail=f"LastTriggerUSec 在未来({last:%Y-%m-%d %H:%M:%S} > now+5min), "
                           "时钟/数据异常")
        return base
    if last is None:
        # D5 首轮豁免: 新装 timer(ActiveEnterTimestamp 在 24h 内)还没赶上首个应触发点时不告警,
        # 也不判健康(不发假恢复); 装完满 24h 仍从未触发 → stale。
        if active_enter is not None and timedelta(0) <= (now - active_enter) <= FIRST_RUN_EXEMPT_WINDOW:
            base.update(kind="not_due",
                        detail=f"新装 timer 未满 24h 且尚未触发(ActiveEnter={active_enter:%Y-%m-%d %H:%M:%S}), "
                               "首轮豁免")
            return base
        base.update(kind="stale", detail="到点+宽限后仍未触发过(LastTriggerUSec 为空/从未触发)")
        return base
    if last < expected:
        base.update(kind="stale",
                    detail=f"到点+宽限后仍未触发(LastTrigger={last:%Y-%m-%d %H:%M:%S}"
                           f" 早于应触发 {expected:%Y-%m-%d %H:%M})")
        return base
    base.update(kind="healthy", detail=f"已按计划触发(LastTrigger={last:%Y-%m-%d %H:%M:%S})")
    return base


def evaluate(timers, props_by_unit: dict, calendar: list[str], now: datetime,
             generations: dict | None = None) -> dict:
    """纯判定(无 IO): 交易日检查 + 逐条 verdict + findings(键带 unit 代数)。"""
    generations = generations or {}
    today = now.strftime("%Y%m%d")
    if today not in set(calendar):
        return {"trading_day": False, "results": [], "findings": [],
                "evaluated_units": set(), "healthy_units": set()}
    results, findings, healthy = [], [], set()
    evaluated, unreadable = set(), set()
    for spec in timers:
        props = props_by_unit.get(spec.unit) or {}
        expected = latest_due_point(spec, calendar, now)
        verdict = _verdict(spec, props, expected, now)
        results.append(verdict)
        if verdict["kind"] in ("not_due", "unreadable"):
            # 无法判新鲜度: 不进 evaluated/healthy(不发假恢复), 也不产生 finding。
            if verdict["kind"] == "unreadable":
                unreadable.add(spec.unit)
            continue
        evaluated.add(spec.unit)
        if verdict["kind"] == "healthy":
            healthy.add(spec.unit)
            continue
        # expected 尚未算出(如日历只有今天且未到点)时, 用「今天的计划点」作键锚:
        # 稳定(不随 minutes 变)—— 缺 unit/被停是持续状态, 不能因每轮 now 不同而换键轰炸。
        hh, mm = (int(x) for x in spec.planned.split(":"))
        exp = expected or datetime.combine(now.date(), dtime(hh, mm), tzinfo=TZ)
        gen = int(generations.get(spec.unit, 0) or 0)
        findings.append({**verdict,
                         "key": finding_key(verdict["kind"], spec.unit, exp, gen),
                         "generation": gen})
    return {"trading_day": True, "results": results, "findings": findings,
            "evaluated_units": evaluated, "healthy_units": healthy,
            "unreadable_units": unreadable}


# ────────────────────────────────────────────────────────────────
# systemd 读取(生产真读 / 测试注入同一解析路径)
# ────────────────────────────────────────────────────────────────
def _parse_props(stdout: str) -> dict:
    props = {}
    for line in (stdout or "").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k.strip()] = v.strip()
    return props


def read_timer_state(unit: str, runner=None, timeout: float = 10) -> dict:
    """读单条 timer 的 {LoadState, ActiveState, SubState, LastTriggerUSec}。

    不用 unit_truth.read_unit_states: 它按 service/timer 属性白名单合并, 对 `.timer` 入参
    LoadState/ActiveState 会被丢掉(它服务的是 service 终态)。这里要的正是 timer 自己的
    ActiveState(判「被停」), 故单 unit `systemctl show` key=value 直读(只读)。
    读失败(命令异常/rc!=0)返回 {} → 调用方按「全部空=无法判定」处理, 不猜。
    """
    if runner is not None:
        try:
            return runner(unit) or {}
        except Exception:  # noqa: BLE001 - 注入桩异常按读不到处理
            return {}
    cmd = ["systemctl", "show", unit]
    for p in _SHOW_PROPS:
        cmd.extend(["-p", p])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}
    if r.returncode != 0:
        return {}
    return _parse_props(r.stdout)


# ────────────────────────────────────────────────────────────────
# 状态 / 通知
# ────────────────────────────────────────────────────────────────
def load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 - 坏状态按空处理但不静默
        print(f"[exec-timer-watch] state 读取失败(按空处理, 可能重复首报): {e}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def save_state_atomic(path: Path, state: dict) -> None:
    """原子写(tmp + fsync + os.replace), 防半截文件被并发读者读走(同 alert_ack 先例)。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".exec-timer-watch-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(state, out, ensure_ascii=False, indent=1)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _send(notify_py: Path, subject: str, body: str, dedup_key: str,
          *, window: int, recovery: bool = False, timeout: int = _SEND_TIMEOUT) -> str:
    """调用 notify.py, 返回三态 sent/suppressed/failed(判据=notify_state, 不看 rc)。"""
    cmd = [sys.executable, str(notify_py), subject, body]
    if recovery:
        cmd += ["--from-prefix", "[恢复]"]
    else:
        cmd += ["--severe", "--from-prefix", "[告警]"]
    cmd += ["--dedup-key", dedup_key, "--dedup-window", str(window)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[exec-timer-watch] notify 异常(本轮不落签, 下轮重试): {exc}", file=sys.stderr)
        return "failed"
    out = (proc.stdout or "") + (proc.stderr or "")
    status = notify_state(out)
    if status == "failed":
        print(f"[exec-timer-watch] notify 未确认发出(rc={proc.returncode}): {out.strip()[-300:]}",
              file=sys.stderr)
    return status


def _service_for(unit: str) -> str:
    """timer → 它所触发的 service 名(处置指引用)。

    4 个 sim stage timer 指向**模板实例** `trade-sim-trade@{signal,buy_fill,sell_order,settle}.service`
    (timer 文件名用连字符、实例名用下划线), 不能简单 `.timer → .service`。
    """
    m = re.match(r"trade-sim-trade-(signal|buy-fill|sell-order|settle)\.timer$", unit)
    if m:
        return "trade-sim-trade@" + m.group(1).replace("-", "_") + ".service"
    return unit.replace(".timer", ".service")


def _alert_subject_body(finding: dict, now: datetime) -> tuple[str, str]:
    label, unit = finding["label"], finding["unit"]
    subject = f"[告警][执行器] {label} timer 异常({finding['kind']}) {now:%m-%d %H:%M}"
    if unit.startswith("trade-sim-trade-"):
        impact = ("仿真 stage timer 漏跑 = 当日仿真定格/成交/结算缺失"
                  "(业务结果另有 check_sim_trade_result 对账兜底)")
    else:
        impact = "AUTO_EXEC 开启后漏跑 = 漏挂单/漏撤单/漏卖"
    body = (
        f"timer: {unit}<br>"
        f"计划时点: {finding['planned']} Asia/Shanghai(宽限 {finding['grace_minutes']} 分钟)<br>"
        f"应触发: {finding['expected'] or '(未到点)'}<br>"
        f"实际 LastTriggerUSec: {finding['last_trigger'] or 'n/a(从未触发)'}<br>"
        f"ActiveEnterTimestamp: {finding.get('active_enter') or 'n/a'}<br>"
        f"LoadState={finding['load_state']} / ActiveState={finding['active_state']}<br>"
        f"判定: {finding['detail']}<br>"
        f"影响: 该 timer Persistent=false(漏跑不自动补); {impact}, 请立即核实。<br>"
        f"处置: ① systemctl status {unit} ② journalctl -u {_service_for(unit)} "
        f"--since today ③ 确认 active/enabled 后, 必要时手工补跑对应 service。<br>"
        f"临时静音: EXEC_TIMER_WATCH_MUTE=1 或 --mute(恢复后记得删除)。<br>"
        f"聚合域: {ALERT_DOMAIN} / dedup_key={finding['key']}"
    )
    return subject, body


def _recovery_subject_body(entry: dict) -> tuple[str, str]:
    unit = entry.get("unit", "?")
    label = entry.get("label", unit)
    kind = entry.get("kind", "stale")
    subject = f"[恢复][执行器] {label} timer 已恢复触发({kind})"
    body = (
        f"timer: {unit}<br>"
        f"此前告警: {entry.get('subject', '(未记录)')}<br>"
        f"首次告警: {entry.get('first_fired', '?')} / 最近告警: {entry.get('last_fired', '?')}<br>"
        "本轮判定已加载 + active + LastTrigger 不早于应触发时点, 自动恢复, 无需操作。"
    )
    return subject, body


def _within_dedup_window(entry: dict, now: datetime, window: int) -> bool:
    raw = entry.get("last_fired")
    if not isinstance(raw, str):
        return False
    try:
        last = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except ValueError:
        return False
    age = (now - last).total_seconds()
    return 0 <= age < window


def _expire_stale_state(state: dict, now: datetime) -> bool:
    """清理长期未恢复的键(防状态文件无限增长);返回是否发生变更(调用方据此落盘)。"""
    changed = False
    for key in list(state):
        entry = state.get(key)
        raw = entry.get("last_fired") if isinstance(entry, dict) else None
        try:
            last = datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        except (TypeError, ValueError):
            continue
        if (now - last) > timedelta(days=_STATE_MAX_AGE_DAYS):
            print(f"[exec-timer-watch] 清理 {_STATE_MAX_AGE_DAYS} 天未恢复的陈旧状态键: {key}",
                  file=sys.stderr)
            state.pop(key, None)
            changed = True
    return changed


# ────────────────────────────────────────────────────────────────
# main
# ────────────────────────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    """退出码契约(与 check_monitor_heartbeat 同口径, 防 systemd failed 二次告警):

    - 0 = 本轮完成且所有异常都已交给 notify(发出/已被 24h 窗抑制);故障本身由告警通道表达。
      **不因「发现故障」而 exit 非 0** —— 本脚本是独立 trade-*.service 跑, 若因业务故障 exit 1
      会被 check_failed_units 当「单元失败」再报一次(与自身告警重复, 违反降噪);
    - 1 = 仅 dry 模式且发现异常(人工/CI 手跑要看得到);
    - 2 = 无法判定(systemctl/日历读不到)或告警未确认发出(需人工介入, 下轮重试)。
    """
    ap = argparse.ArgumentParser(description="执行器 11 个 timer 静默停止看门狗(默认 dry)")
    ap.add_argument("--repo", default=None, help="数据根(默认 pick_repo.data_root())")
    ap.add_argument("--trade-dates", default=None, help="交易日历(默认 <repo>/data/trade_dates.txt)")
    ap.add_argument("--state", default=None,
                    help="状态文件(默认 <repo>/data/alerts/exec_timer_watch_state.json)")
    ap.add_argument("--now", default=None, help="注入当前时间(ISO, 测试冻结时钟)")
    ap.add_argument("--notify", action="store_true",
                    help="真发(还需 EXEC_ALERTS_ENABLED=1; 默认 dry, 零副作用)")
    ap.add_argument("--dry-run", action="store_true", help="显式 dry(= 默认)")
    ap.add_argument("--notify-script", default=None, help="notify.py 路径(自测打桩)")
    ap.add_argument("--systemctl-dump", default=None,
                    help="自测桩: {unit: {props}} JSON, 替代真实 systemctl show")
    ap.add_argument("--mute", action="store_true", help="临时静音(不判定/不告警/不写状态)")
    ap.add_argument("--dedup-window", type=int, default=DEFAULT_DEDUP_WINDOW)
    args = ap.parse_args(argv)

    if args.mute or str(os.environ.get("EXEC_TIMER_WATCH_MUTE") or "") == "1":
        print("EXEC_TIMER_OK muted")
        return 0
    if args.dedup_window <= 0:
        # D9: window=0 在 notify.py 语义里 = 关死抑制(每次必发), 属违规值; 负值无意义。
        ap.error("--dedup-window 必须 > 0(0=关死抑制, 违规; 默认 86400)")

    repo = Path(args.repo) if args.repo else data_root()
    cal_path = (Path(args.trade_dates) if args.trade_dates
                else repo / "data" / "trade_dates.txt")
    state_path = (Path(args.state) if args.state
                  else repo / STATE_REL_PATH)
    notify_py = (Path(args.notify_script) if args.notify_script
                 else repo / "scripts" / "notify.py")

    try:
        now = parse_now(args.now)
        calendar = load_trading_dates(cal_path)
    except (FileNotFoundError, ValueError) as exc:
        print(f"EXEC_TIMER_UNKNOWN 无法判定: {exc}")
        return 2
    today = now.strftime("%Y%m%d")
    if today > max(calendar):
        # D1: 日历最新日期 < 今天 = 日历陈旧/取不到, 不能当成「非交易日」静默放过。
        print(f"EXEC_TIMER_UNKNOWN 无法判定: 交易日历最新日期 {max(calendar)} < 今天 {today}"
              "(日历可能陈旧/未更新)")
        return 2

    runner = None
    if args.systemctl_dump:
        try:
            dump = json.loads(Path(args.systemctl_dump).read_text(encoding="utf-8"))
            if not isinstance(dump, dict):
                raise ValueError("dump 顶层必须是对象")
        except (OSError, ValueError) as exc:
            print(f"EXEC_TIMER_UNKNOWN 无法判定: systemctl dump 读取失败 {exc}")
            return 2
        runner = lambda name: dump.get(name, {})  # noqa: E731
    elif not systemd_available():
        print("EXEC_TIMER_UNKNOWN 无法判定: 当前环境无 systemd/systemctl(云上才有真值)")
        return 2

    props_by_unit = {spec.unit: read_timer_state(spec.unit, runner) for spec in DEFAULT_TIMERS}
    if not any(props_by_unit.values()):
        # 全部读不到 ≠ 全部被删(被删会返回 LoadState=not-found), 而是 systemctl 失败:
        # 按「无法判定」响亮退出, 不用假「不存在」轰炸用户。
        print(f"EXEC_TIMER_UNKNOWN 无法判定: {len(DEFAULT_TIMERS)} 条 timer 的 systemctl "
              "读取结果全为空(权限/二进制/systemd 异常)")
        return 2

    real_send = (args.notify and not args.dry_run
                 and str(os.environ.get("EXEC_ALERTS_ENABLED") or "") == "1")
    # F1: 真实运行先读 state 拿代数; dry 不读不写(零副作用), 代数按 0 展示。
    state = load_state(state_path) if real_send else {}
    gens = state.get(GENERATIONS_STATE_KEY) if isinstance(state.get(GENERATIONS_STATE_KEY), dict) else {}

    result = evaluate(DEFAULT_TIMERS, props_by_unit, calendar, now, gens)
    if not result["trading_day"]:
        print(f"EXEC_TIMER_OK non-trading-day {now:%Y%m%d}(非交易日不判定, 不告警)")
        return 0

    for v in result["results"]:
        print(f"{v['kind'].upper():8s} {v['unit']:40s} {v['detail']}")
    findings = result["findings"]
    if result["trading_day"]:
        findings, delegated = filter_delegated_findings(findings)
        if delegated:
            print("[exec-timer-watch] 以下单元级存活异常已委托 WATCHMAN(check_failed_units, "
                  "每 15min)告警, 本层不重复发: "
                  + ", ".join(f"{f['unit']}({f['kind']})" for f in delegated), file=sys.stderr)
    if result["unreadable_units"]:
        print(f"[exec-timer-watch] {len(result['unreadable_units'])} 条 timer 读取失败/全空"
              "(本轮无法判定): " + ", ".join(sorted(result["unreadable_units"])), file=sys.stderr)
    for f in findings:
        print(f"FINDING kind={f['kind']} unit={f['unit']} key={f['key']}")

    if not real_send:
        # dry = 零副作用: 不 spawn notify、不写状态(连恢复环也不跑, 防 dry 把状态清掉)。
        for f in findings:
            print(f"WOULD_NOTIFY key={f['key']} (dry: 需 --notify + EXEC_ALERTS_ENABLED=1)")
        if result["unreadable_units"]:
            return 2  # D3: 有读不到的 unit 就不能假装整轮判定完成
        print(f"EXEC_TIMER_OK all {len(DEFAULT_TIMERS)} timers fresh" if not findings else
              f"EXEC_TIMER_FAIL findings={len(findings)}(dry, 未发送)")
        return 1 if findings else 0

    changed = _expire_stale_state(state, now)
    delivery_failed = False
    for f in findings:
        entry = state.get(f["key"])
        if isinstance(entry, dict) and _within_dedup_window(entry, now, args.dedup_window):
            print(f"[exec-timer-watch] {f['key']} 24h 内已报过, 跳过(dedup)")
            continue
        subject, body = _alert_subject_body(f, now)
        status = _send(notify_py, subject, body, f["key"],
                       window=args.dedup_window, recovery=False)
        print(f"[exec-timer-watch] alert {f['key']} status={status}")
        if status == "failed":
            delivery_failed = True
        if status in ("sent", "suppressed"):
            prev = entry if isinstance(entry, dict) else {}
            state[f["key"]] = {
                "unit": f["unit"], "label": f["label"], "kind": f["kind"],
                "expected": f["expected"], "subject": subject,
                "first_fired": prev.get("first_fired") or now.strftime("%Y-%m-%d %H:%M:%S"),
                "last_fired": now.strftime("%Y-%m-%d %H:%M:%S"),
            }
            changed = True

    # 恢复环: 本轮判定为健康的 unit 上, 所有仍 open 的键各发一次 [恢复] 后删除。
    finding_keys = {f["key"] for f in findings}
    recovered_units = set()
    for key in list(state):
        entry = state.get(key)
        if key in finding_keys or not isinstance(entry, dict):
            continue
        unit = entry.get("unit")
        if unit not in result["healthy_units"]:
            continue  # 本轮没判它健康(未到点/无法判定) ⇒ 不发假恢复
        subject, body = _recovery_subject_body(entry)
        status = _send(notify_py, subject, body, key + "_recovery",
                       window=args.dedup_window, recovery=True)
        print(f"[exec-timer-watch] recovery {key} status={status}")
        if status == "failed":
            delivery_failed = True
        if status in ("sent", "suppressed"):
            state.pop(key, None)
            recovered_units.add(unit)
            changed = True

    if recovered_units:
        # F1: 恢复代数 +1(每 unit 一次)。此后同 unit 再异常 → 新 key/新 dedup 窗,
        # 不会被恢复前的 24h 窗吞; 恢复消息键也随代数换新。
        for unit in recovered_units:
            gens[unit] = int(gens.get(unit, 0) or 0) + 1
        state[GENERATIONS_STATE_KEY] = gens
        changed = True

    if changed:
        try:
            save_state_atomic(state_path, state)
        except OSError as exc:
            print(f"[exec-timer-watch] 状态写失败(dedup/恢复可能重复, 需人工核实): {exc}",
                  file=sys.stderr)
            return 2
    # D3: 单条读不到也算「本轮没判完」, 不放行 rc=0(即使其它 findings 已发出)。
    return 2 if (delivery_failed or result["unreadable_units"]) else 0


if __name__ == "__main__":
    sys.exit(main())