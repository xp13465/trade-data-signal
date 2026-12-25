#!/bin/bash
# monitor_72h.sh - 72h 持续监控（独立脚本，不碰 schedule_monitor.sh 生产脚本）
#
# 覆盖 5 类缺口（schedule_monitor 每15min 已覆盖的 9 任务漏跑/退出/log异常/耗时/launchctl加载
# /ETF耗时/overview时效/R2可达性 不重复）：
#   1) 采集补充：public_fund 系列 10 个 plist 漏跑检查（launchctl 加载 + 日频任务 log 时效）
#   2) 上传 R2：index/industry/trade_sim/public_fund/signal_kelly 各前缀代表性文件 200 + 非空
#   3) 发布 push main：git log origin/main 时效 + 线上 sw.js CACHE_VERSION vs 本地一致 + overview date 一致
#   4) 功能稳定性：P0 smoke 8 项 curl JSON 数据层（overview/intraday/index etfs/board_etf_map/alert/boot/trade_sim/notifications）
#   5) 功能及时性：signal_kelly annualized_return 口径（<100% = OK，>100% = 旧 258% 公式 SEVERE）+ 日频数据时效
#
# 72h 超时自停：启动时写 /tmp/monitor_72h_start 时间戳，每次跑检查 elapsed>72h 则 launchctl bootout 自卸载 + notify。
# A6(2026-08-14 告警优化)：到期自停前把仍 active/pending 的 72h_ 项收集进通知，转告警提示
#   转由常驻 schedule_monitor/self_heal 复查或人工评估接管（防监控项无声丢失）。
# 告警：复用 notify.py + alert_state.json（key 前缀 72h_ 避免与 schedule_monitor 冲突）。
# 频率：launchd 每30min（Minute=10/40），与 schedule_monitor(0/15/30/45) + self_heal(7/22/37/52) 错开。
# 安全：只读 curl + launchctl + git log + 本地文件检查，不 push main 不写 DB 不跑采集，零生产风险。
#
# launchd plist: ~/Library/LaunchAgents/com.trade.monitor-72h.plist（临时72h，不 commit git）
set -uo pipefail
# ── REPO/GIT_REPO 单点解析(#195 批2):共享 lib(env 优先零改写 > $0 双布局推导 > fail-loud)──
# 去掉写死的 mac 默认值(原靠 unit 的 Environment= 兜住,env 一丢即静默坏);原 export
# 语义逐字节保留(python 子进程可见性与迁移前一致)。
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" || { echo "FATAL: repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
cd "$REPO"
export REPO

START_FILE="/tmp/monitor_72h_start"
HEARTBEAT_FILE="/tmp/monitor_72h_heartbeat.txt"
PLIST_PATH="$HOME/Library/LaunchAgents/com.trade.monitor-72h.plist"

# --- 72h 超时自停检查 ---
if [ ! -f "$START_FILE" ]; then
  date '+%Y-%m-%d %H:%M:%S' > "$START_FILE"
fi
START_TIME=$(cat "$START_FILE")
ELAPSED=$("$REPO/.venv/bin/python" -c "
from datetime import datetime
try:
    start = datetime.strptime('$START_TIME', '%Y-%m-%d %H:%M:%S')
    print(int((datetime.now() - start).total_seconds()))
except Exception:
    print(0)
")
if [ "$ELAPSED" -gt 259200 ]; then
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] [72h监控] 已运行${ELAPSED}s 超72h，自动停止" >> "$REPO/data/logs/monitor_72h.log"
  # A6(2026-08-14 告警优化): 72h 到期交接 —— 收集仍 active/pending 的 72h_ key,
  # 转告警一次提示接管(常驻 schedule_monitor/self_heal 复查或人工评估), 防监控项无声丢失。
  ACTIVE_72H="$("$REPO/.venv/bin/python" -c "
import json, os
from pathlib import Path
p = Path(os.environ['REPO']) / 'data' / 'alert_state.json'
try:
    d = json.loads(p.read_text(encoding='utf-8'))
except Exception:
    d = {}
acts = [k for k, v in d.items() if k.startswith('72h_') and v.get('status') in ('active', 'pending')]
print('\n'.join(acts) if acts else '')
" 2>/dev/null)"
  # 通知主控 72h 到期
  BODY="72h 持续监控已运行 ${ELAPSED}s 超72h，自动 launchctl bootout 停止。如需继续请重新加载 plist。"
  if [ -n "$ACTIVE_72H" ]; then
    BODY="$BODY
【72h监控即将停止，请评估常驻覆盖】以下监控项仍 active/pending，需转由常驻 schedule_monitor/self_heal 复查或人工接管：
$(echo "$ACTIVE_72H" | sed 's/^/  - /')"
  fi
  "$REPO/.venv/bin/python" "$REPO/scripts/notify.py" \
    "[72h监控] 到期停止 $(date '+%m-%d %H:%M')" \
    "$BODY" \
    --from-prefix "[72h监控]" \
    --alert-issue "72h监控到期停止" \
    --alert-log "$REPO/data/logs/monitor_72h.log" \
    2>/dev/null || true
  launchctl bootout "gui/$(id -u)" "$PLIST_PATH" 2>/dev/null || true
  rm -f "$START_FILE"
  exit 0
fi

# --- 主检查逻辑（python heredoc，同 schedule_monitor.sh 模式）---
"$REPO/.venv/bin/python" <<'PYEOF' 2>&1
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, date
from pathlib import Path

REPO = Path(os.environ["REPO"])
LOG_DIR = REPO / "data" / "logs"
MONITOR_LOG = LOG_DIR / "monitor_72h.log"
SS_DATA = REPO / "static-site" / "data"
DATA_DIR = REPO / "data"
ALERT_STATE_FILE = DATA_DIR / "alert_state.json"

# #241 同族(2026-10-09): notify 子进程「是否真发出过」的唯一判据(rc 不可信: notify.py
# main() 所有出口恒 return 0)。用于「先落签后 fire-and-forget 通知」病灶的回滚判定。
sys.path.insert(0, str(REPO / "scripts"))
from notify_sent import notify_sent  # noqa: E402

NOW = datetime.now()
NOW_STR = NOW.strftime("%Y-%m-%d %H:%M:%S")
TODAY = NOW.strftime("%Y%m%d")
TODAY_ISO = NOW.date().isoformat()

# 交易日判断（复用 app.calendar，降级按交易日处理不跳过检查）
# 移到 LAST_TRADING_DAY 之前，因盘前判断依赖 _is_today_trading
try:
    from app.calendar import is_trading_day as _is_trading_day
    _is_today_trading = _is_trading_day()
except Exception as _e:
    print(f"[warn] is_trading_day 判断失败(按交易日处理不跳过): {_e}", file=sys.stderr)
    _is_today_trading = True

# 最近交易日（#235 F1, 2026-10-09: 改用 app.calendar.last_trading_day 交易日历, 含法定假日;
# 原周几算术在长假 weekday 上错判「今日=交易日」→ S2/S5/S8 白名单假 SEVERE。不可用→回退周几算术 fail-safe）
# 交易日盘前(09:25前)：市场未开盘，数据仍为上一交易日，LAST_TRADING_DAY 取上一交易日
_td = NOW.date()
_now_hm_calc = NOW.strftime("%H%M")
_is_before_open = _is_today_trading and _now_hm_calc < "0925"


def _last_trading_day_safe(d):
    """返回 <= d 的最近交易日 YYYYMMDD（走 app.calendar 交易日历, 含法定假日）。
    app.calendar 不可用 → 回退周几算术(fail-safe, 不静默跳过检查)。
    """
    try:
        from app.calendar import last_trading_day
        return last_trading_day(d)
    except Exception as _e:  # noqa: BLE001
        print(f"[warn] last_trading_day 不可用, 回退周几算术: {_e}", file=sys.stderr)
        if d.weekday() == 5:      # 周六 -> 周五
            return (d - timedelta(days=1)).strftime("%Y%m%d")
        if d.weekday() == 6:      # 周日 -> 周五
            return (d - timedelta(days=2)).strftime("%Y%m%d")
        return d.strftime("%Y%m%d")


if not _is_today_trading:
    LAST_TRADING_DAY = _last_trading_day_safe(_td)                       # 非交易日(含法定假日) → 最近交易日
elif _is_before_open:
    LAST_TRADING_DAY = _last_trading_day_safe(_td - timedelta(days=1))   # 盘前 → 上一交易日(含跨假日)
else:
    LAST_TRADING_DAY = TODAY

# alert.json 仅 17:50 update_all 更新，交易日17:50前是上一交易日数据（正常）
# 周一盘前 alert.json=周五 但 09:25后 LAST_TRADING_DAY=TODAY(周一) -> 需单独判断
# 否则 S5/stale_alert 检查误报(alert.json date=周五 非 TODAY/LAST_TRADING_DAY)
# 2026-08-10 误报根因补丁: update_all 17:50 启动后生成+推送 alert.json 耗时~55min(实测 8/10
# dur=3242s, 18:44 完成)。17:50-19:00 窗口内 alert.json 仍是上一交易日数据(正常), 尤其周一
# 上一交易日=周五(_yesterday=周日覆盖不到) -> 18:10/18:40 假 SEVERE。阈值 1750->1900 把该
# 窗口归入"预期上一交易日"(update_all 最晚 ~18:45 完成, 19:00 后仍旧数据才判真滞后)。
_is_before_update_all = _is_today_trading and _now_hm_calc < "1900"
if _is_before_update_all:
    # 交易日19:00前(含 update_all 在途窗口 17:50-~18:45)：alert.json date 应为上一交易日
    ALERT_EXPECTED_DATE = _last_trading_day_safe(_td - timedelta(days=1))
else:
    # 19:00后 or 非交易日：alert.json date 应为最近交易日
    ALERT_EXPECTED_DATE = LAST_TRADING_DAY

alerts = []
recoveries = []
alert_state = {}
seen_keys_this_run = set()


# ==================== 告警去重/恢复机制（复用 schedule_monitor 模式，key 前缀 72h_） ====================

def load_alert_state():
    if not ALERT_STATE_FILE.exists():
        return {}
    try:
        with open(ALERT_STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[warn] 读 alert_state.json 失败(按空 state 处理): {e}", file=sys.stderr)
        return {}


def save_alert_state(state):
    try:
        ALERT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        ALERT_STATE_FILE.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as e:
        print(f"[warn] 写 alert_state.json 失败: {e}", file=sys.stderr)


def _diff_transition(new_state, pre_state, status):
    """本轮从「非 status」变为 status 的 key 列表(= 本轮新落签的 key)。"""
    out = []
    for k, v in new_state.items():
        if isinstance(v, dict) and v.get("status") == status:
            pv = pre_state.get(k)
            if not (isinstance(pv, dict) and pv.get("status") == status):
                out.append(k)
    return out


def _rollback_transition(new_state, pre_state, status):
    """把本轮新落签(→status)的 key 回滚到本轮开始前的值; 返回回滚条数(#241 同族 fail-safe)。"""
    keys = _diff_transition(new_state, pre_state, status)
    for k in keys:
        if k in pre_state:
            pv = pre_state[k]
            new_state[k] = dict(pv) if isinstance(pv, dict) else pv
        else:
            new_state.pop(k, None)
    return len(keys)


alert_state = load_alert_state()
# #241 同族(2026-10-09): 本轮开始前状态快照(供通知未确认送达时回滚本轮新落签)
_STATE_PRE = {k: (dict(v) if isinstance(v, dict) else v) for k, v in alert_state.items()}

# 通知分级(2026-08-10): 自愈类(curl超时/版本传播/等待update_all)连续N次仍异常才通知,
# 严重类(数据404/损坏/DB错)首次即通知。N=2 = 60min(30min频率×2), 过滤5-30min自愈问题。
SELF_HEAL_THRESHOLD = 2


def check_and_alert(dedup_key, message, keyword="", line_sample="", tier="severe"):
    """检查异常并去重告警（通知分级）。key 自动加 72h_ 前缀避免与 schedule_monitor 冲突。

    tier='severe'(默认): 首次发现/恢复后再次出现 = 立即发 SEVERE + 写 state active。
    tier='self_heal': 首次写 pending(不发通知), 连续 SELF_HEAL_THRESHOLD 次仍异常才升级 active+通知。
      若 pending 期间自愈 = 静默恢复(不发恢复邮件,因为没发过告警)。
      severe 检测覆盖 pending key = 立即升级(数据真错不等延迟)。
    已 active = suppress 不重发。返回 True 表示新告警（需发通知）。"""
    full_key = f"72h_{dedup_key}"
    seen_keys_this_run.add(full_key)
    existing = alert_state.get(full_key)

    # 已 active(已通知过): suppress 不重发, 无论 tier
    if existing is not None and existing.get("status") == "active":
        print(f"[suppress] {dedup_key} 持续中, last_alerted={existing.get('last_alerted')}, 不重发")
        return False

    # severe 覆盖 pending: 数据真错不等延迟, 立即升级
    if tier == "severe" and existing is not None and existing.get("status") == "pending":
        alerts.append(f"SEVERE: {message}")
        existing["status"] = "active"
        existing["last_alerted"] = NOW_STR
        existing["tier"] = "severe"
        print(f"[severe override] {dedup_key} 自愈类升级为严重(首次发现: {existing.get('first_seen')}), 立即通知")
        return True

    if tier == "self_heal":
        if existing is None or existing.get("status") == "recovered":
            # 首次发现(自愈类): pending, 不通知
            alert_state[full_key] = {
                "status": "pending",
                "first_seen": NOW_STR,
                "last_alerted": None,
                "consecutive_count": 1,
                "keyword": keyword or dedup_key,
                "line_sample": line_sample,
                "tier": "self_heal",
            }
            print(f"[self_heal pending] {dedup_key} 首次发现(自愈类), 连续1/{SELF_HEAL_THRESHOLD}, 暂不通知")
            return False
        elif existing.get("status") == "pending":
            count = existing.get("consecutive_count", 0) + 1
            if count >= SELF_HEAL_THRESHOLD:
                # 连续N次仍异常: 升级 active + 通知
                alerts.append(f"SEVERE: {message}")
                existing["status"] = "active"
                existing["last_alerted"] = NOW_STR
                existing["consecutive_count"] = count
                print(f"[self_heal escalated] {dedup_key} 连续{count}次仍异常, 发送告警")
                return True
            else:
                existing["consecutive_count"] = count
                print(f"[self_heal pending] {dedup_key} 连续{count}/{SELF_HEAL_THRESHOLD}, 暂不通知")
                return False
    else:  # severe
        alerts.append(f"SEVERE: {message}")
        alert_state[full_key] = {
            "status": "active",
            "first_seen": NOW_STR,
            "last_alerted": NOW_STR,
            "keyword": keyword or dedup_key,
            "line_sample": line_sample,
            "tier": "severe",
        }
        return True


def check_recovery(dedup_key):
    """检查异常是否恢复（通知分级）。
    active(已通知过) = 发恢复邮件; pending(自愈类未通知过) = 静默恢复不发邮件。
    返回 True 表示刚恢复且需发通知（仅 active->recovered）。"""
    full_key = f"72h_{dedup_key}"
    existing = alert_state.get(full_key)
    if existing is None:
        return False
    if existing.get("status") == "active":
        recoveries.append({
            "task": dedup_key,
            "keyword": existing.get("keyword", dedup_key),
            "first_seen": existing.get("first_seen", "?"),
        })
        existing["status"] = "recovered"
        existing["last_recovered"] = NOW_STR
        print(f"[recovery] {dedup_key} 异常已消失 (首次发现: {existing.get('first_seen')})")
        return True
    elif existing.get("status") == "pending":
        # 自愈类 pending(未通知过): 静默恢复, 不发恢复邮件
        existing["status"] = "recovered"
        existing["last_recovered"] = NOW_STR
        print(f"[silent recovery] {dedup_key} 自愈类异常已消失(未通知过, 不发恢复邮件)")
        return False
    return False


# ==================== 检查1：采集补充 - public_fund 系列 launchctl 加载 + 日频 log 时效 ====================

PF_LABELS = [
    "com.trade.public-fund-daily",
    # "com.trade.public-fund-estimation",  # #437b 2026-12-25 退役(上游下线)
    "com.trade.public-fund-full",
    "com.trade.public-fund-quarterly",
    "com.trade.pf-stage0-manager",
    "com.trade.pf-stage0-nav",
    "com.trade.pf-stage0-overview",
    "com.trade.pf-stage0-risk",
    "com.trade.pf-score-daily",
    "com.trade.pf-score-weekly",
]


def launchctl_loaded(label):
    """检查 launchd label 是否已加载（复用 schedule_monitor 逻辑）。"""
    try:
        r = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return False
    if r.returncode != 0:
        return False
    return bool(re.search(r"^\s*state = .+$", r.stdout, re.MULTILINE))


for _label in PF_LABELS:
    _short = _label.replace("com.trade.", "")
    _dedup = f"pf_not_loaded|{_short}"
    if launchctl_loaded(_label):
        check_recovery(_dedup)
        continue
    check_and_alert(
        _dedup,
        f"public_fund 任务 {_label} 未加载，需 launchctl bootstrap 恢复",
        keyword="not_loaded",
        line_sample=f"launchctl print gui/{os.getuid()}/{_label} 未加载",
        tier="self_heal",
    )

# 日频 public_fund 任务 log 时效检查（仅交易日检查，非交易日跳过避免误报）
# public_fund_daily: 交易日 16:30/17:00，log 文件 public_fund_daily_{YYYYMMDD}_{HHMM}.log
# public_fund_estimation: 交易日 10:00/11:00/13:30/14:30，log 文件 public_fund_estimation_{YYYYMMDD}_{HHMM}.log
# pf-score-daily: 每天 16:00，log 文件 pf-score-daily-launchd.log（检查最近"开始"行）
# pf-stage0-*/pf-score-weekly: weekly/monthly，只检查加载（已上面覆盖），不检查日频 log
if _is_today_trading:
    _pf_daily_schedules = [
        ("public_fund_daily", ["1630", "1700"]),
        # ("public_fund_estimation", ["1000", "1100", "1330", "1430"]),  # #437b 2026-12-25 退役
    ]
    _now_hm = NOW.strftime("%H%M")
    for _task_name, _scheds in _pf_daily_schedules:
        for _hm in _scheds:
            # 当前时间超过计划时点+30min 才检查（给任务启动+完成 buffer）
            if _now_hm < _hm:
                continue  # 还没到计划时点
            _log_file = LOG_DIR / f"{_task_name}_{TODAY}_{_hm}.log"
            _dedup = f"pf_missed|{_task_name}|{_hm}|{TODAY}"
            if not _log_file.exists():
                # 当前时间在计划时点+30min 内才算漏跑（超过30min 可能是其他原因，schedule_monitor 模式）
                _scheduled_dt = datetime.strptime(f"{TODAY}{_hm}", "%Y%m%d%H%M")
                if NOW - _scheduled_dt <= timedelta(minutes=30):
                    check_and_alert(
                        _dedup,
                        f"public_fund 任务 {_task_name} 漏跑 计划<{_hm}> toler<30min> "
                        f"now<{NOW_STR}> log<{_log_file.name} 不存在>",
                        keyword=f"missed<{_hm}>",
                        line_sample=f"log not found: {_log_file.name}",
                    )
                else:
                    # 超过30min窗口：标记 seen 防误恢复，但不发新告警（schedule_monitor 模式）
                    seen_keys_this_run.add(f"72h_{_dedup}")
            else:
                check_recovery(_dedup)

    # pf-score-daily log 时效（每天16:00跑，检查 launchd log 最近"开始"行含今日）
    _pf_score_log = LOG_DIR / "pf-score-daily-launchd.log"
    if _pf_score_log.exists() and _now_hm >= "1630":
        try:
            _content = _pf_score_log.read_text(encoding="utf-8", errors="replace")
            _has_today = TODAY in _content or TODAY_ISO in _content
            _dedup = f"pf_missed|pf-score-daily|1600|{TODAY}"
            if _has_today:
                check_recovery(_dedup)
            else:
                _scheduled_dt = datetime.strptime(f"{TODAY}1600", "%Y%m%d%H%M")
                if NOW - _scheduled_dt <= timedelta(minutes=30):
                    check_and_alert(
                        _dedup,
                        f"pf-score-daily 漏跑 计划<16:00> toler<30min> "
                        f"now<{NOW_STR}> log 无今日开始行",
                        keyword="missed<1600>",
                        line_sample="pf-score-daily-launchd.log 无今日记录",
                    )
                else:
                    seen_keys_this_run.add(f"72h_{_dedup}")
        except Exception as e:
            print(f"[warn] pf-score-daily log 检查失败: {e}", file=sys.stderr)


# ==================== 检查2：上传 R2 各前缀代表性文件 ====================

def curl_json(url, timeout=20):
    """curl 获取 JSON，返回 (data_dict, error_str)。

    --compressed(2026-12-03 批5 U1): trade_sim 两通道上线 gzip 后, R2 对象带
    Content-Encoding: gzip; 不带该选项的 curl 不解压 ⇒ json.loads 失败误报上传链路断。
    """
    try:
        result = subprocess.run(
            ["/usr/bin/curl", "-sS", "--compressed", "--max-time", str(timeout), url],
            capture_output=True, text=True, timeout=timeout + 4,
        )
    except subprocess.TimeoutExpired:
        return None, "timeout"
    if result.returncode != 0:
        return None, f"curl rc={result.returncode}"
    try:
        return json.loads(result.stdout), None
    except json.JSONDecodeError as e:
        return None, f"json parse fail: {e}"


def curl_text(url, timeout=20):
    """curl 获取纯文本（如 sw.js），返回 (text_str, error_str)。"""
    try:
        result = subprocess.run(
            ["/usr/bin/curl", "-sS", "--max-time", str(timeout), url],
            capture_output=True, text=True, timeout=timeout + 4,
        )
    except subprocess.TimeoutExpired:
        return None, "timeout"
    if result.returncode != 0:
        return None, f"curl rc={result.returncode}"
    return result.stdout, None


def _safe_load(path):
    """安全加载本地 JSON 文件，返回 (data, error)。"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except Exception as e:
        return None, str(e)


R2_BASE = "https://ssd.fx8.store"
R2_CHECKS = [
    # (prefix, url, dedup_key, content_check_description, content_check_fn)
    ("index", f"{R2_BASE}/index/sh-all.json", "r2_prefix_index_fail",
     "etfs 非空", lambda d: bool(d.get("etfs"))),
    ("industry", f"{R2_BASE}/industry/industry-3m.json", "r2_prefix_industry_fail",
     "concepts 非空", lambda d: bool(d.get("concepts"))),
    ("trade_sim", f"{R2_BASE}/trade_sim_data/trade_sim_sh_stats.json", "r2_prefix_trade_sim_fail",
     "keys 非空", lambda d: len(d) > 0 if isinstance(d, dict) else len(d) > 0),
    ("public_fund", f"{R2_BASE}/public_fund/public_fund_summary.json", "r2_prefix_public_fund_fail",
     "200 OK", lambda d: True),
    ("signal_kelly", f"{R2_BASE}/data/signal_kelly_backtest.json", "r2_prefix_signal_kelly_fail",
     "quadrants 非空", lambda d: bool(d.get("quadrants"))),
]

for _prefix, _url, _dedup, _desc, _check_fn in R2_CHECKS:
    _data, _err = curl_json(_url)
    if _err:
        check_and_alert(
            _dedup,
            f"R2 前缀 {_prefix} 上传检查失败 url<{_url}> error<{_err}> "
            f"now<{NOW_STR}> (upload_r2 链路可能断)",
            keyword=f"r2_{_prefix}_fail",
            line_sample=_err,
            tier="self_heal",
        )
    elif not _check_fn(_data):
        check_and_alert(
            _dedup,
            f"R2 前缀 {_prefix} 内容异常（{_desc} 失败）url<{_url}> "
            f"now<{NOW_STR}>",
            keyword=f"r2_{_prefix}_empty",
            line_sample=f"content check failed: {_desc}",
        )
    else:
        check_recovery(_dedup)
        print(f"[ok] R2 {_prefix} OK ({_desc})")


# ==================== 检查3：发布 push main + 线上版本最新 ====================

# 3a. git push main 时效（交易日盘后检查，非交易日跳过）
# 注意：REPO(trade-data) 不是 git 仓库，git 命令用 GIT_REPO(trade)
_GIT_REPO = os.environ.get("GIT_REPO", str(REPO.parent / "trade"))
if _is_today_trading:
    try:
        _r = subprocess.run(
            ["git", "-C", _GIT_REPO, "log", "origin/main", "-1", "--format=%ci"],
            capture_output=True, text=True, timeout=10,
        )
        if _r.returncode == 0 and _r.stdout.strip():
            _last_push_str = _r.stdout.strip()
            try:
                _last_push_dt = datetime.strptime(_last_push_str[:19], "%Y-%m-%d %H:%M:%S")
                _push_age = NOW - _last_push_dt
                _push_age_hours = _push_age.total_seconds() / 3600
                # 交易日盘后(15:30后)检查：上次 push >4h = 可能 push 失败
                _now_h = NOW.hour
                if _now_h >= 16 and _push_age_hours > 4:
                    _dedup = "push_main_stale"
                    check_and_alert(
                        _dedup,
                        f"git push main 时效滞后 last_push<{_last_push_str}> "
                        f"age<{_push_age_hours:.1f}h> threshold<4h> now<{NOW_STR}> "
                        f"(deploy push 可能失败)",
                        keyword="push_main_stale",
                        line_sample=f"last_push={_last_push_str} age={_push_age_hours:.1f}h",
                    )
                else:
                    check_recovery("push_main_stale")
            except ValueError:
                print(f"[warn] git log origin/main 时间解析失败: {_last_push_str}", file=sys.stderr)
        else:
            print(f"[warn] git log origin/main 失败: rc={_r.returncode}", file=sys.stderr)
    except Exception as e:
        print(f"[warn] git push 时效检查失败: {e}", file=sys.stderr)

# 3b. 线上 sw.js CACHE_VERSION vs 本地一致
try:
    _local_sw = SS_DATA.parent / "sw.js"  # static-site/sw.js
    _local_version = None
    if _local_sw.exists():
        _m = re.search(r"CACHE_VERSION\s*=\s*'([^']+)'", _local_sw.read_text(encoding="utf-8"))
        if _m:
            _local_version = _m.group(1)

    _online_sw_data, _online_sw_err = curl_text("https://ss.fx8.store/sw.js")
    _online_version = None
    if _online_sw_err is None and _online_sw_data:
        _m2 = re.search(r"CACHE_VERSION\s*=\s*'([^']+)'", _online_sw_data)
        if _m2:
            _online_version = _m2.group(1)

    _dedup = "sw_version_mismatch"
    if _local_version and _online_version:
        if _local_version != _online_version:
            check_and_alert(
                _dedup,
                f"线上 sw.js 版本滞后 local<{_local_version}> online<{_online_version}> "
                f"now<{NOW_STR}> (push 失败或 CF cache 未 purge)",
                keyword="sw_version_mismatch",
                line_sample=f"local={_local_version} online={_online_version}",
                tier="self_heal",
            )
        else:
            check_recovery(_dedup)
            print(f"[ok] sw.js 版本一致: {_local_version}")
    else:
        print(f"[warn] sw.js 版本检查不完整: local={_local_version} online_err={_online_sw_err}", file=sys.stderr)
except Exception as e:
    print(f"[warn] sw.js 版本检查失败: {e}", file=sys.stderr)

# 3c. 线上 overview.json date vs 本地一致
try:
    _local_ov, _ = _safe_load(SS_DATA / "overview.json")
    _online_ov, _ov_err = curl_json("https://ss.fx8.store/data/overview.json")
    _dedup = "overview_date_mismatch"
    if _local_ov and _online_ov and not _ov_err:
        _local_date = _local_ov.get("date")
        _online_date = _online_ov.get("date")
        if _local_date and _online_date and _local_date != _online_date:
            check_and_alert(
                _dedup,
                f"线上 overview date 滞后 local<{_local_date}> online<{_online_date}> "
                f"now<{NOW_STR}> (线上数据滞后)",
                keyword="overview_date_mismatch",
                line_sample=f"local_date={_local_date} online_date={_online_date}",
                tier="self_heal",
            )
        else:
            check_recovery(_dedup)
            print(f"[ok] overview date 一致: local={_local_date} online={_online_date}")
except Exception as e:
    print(f"[warn] overview date 一致性检查失败: {e}", file=sys.stderr)


# ==================== 检查4：功能稳定性 P0 smoke 8 项 ====================

# S1: overview.json date + 9 scores 非null
_ov_online, _ov_err_s1 = curl_json("https://ss.fx8.store/data/overview.json")
_dedup_s1 = "p0_smoke_s1_overview"
if _ov_err_s1 or not _ov_online:
    check_and_alert(_dedup_s1, f"P0-S1 overview.json 不可达/解析失败 err<{_ov_err_s1}>",
                    keyword="p0_s1_fail", line_sample=str(_ov_err_s1), tier="self_heal")
else:
    _s1_fails = []
    if _ov_online.get("date") not in (TODAY, LAST_TRADING_DAY):
        _s1_fails.append(f"date={_ov_online.get('date')} 非{TODAY}/{LAST_TRADING_DAY}")
    _scores = _ov_online.get("today", {}).get("scores", {})
    _need = ["a_sentiment","cross_market","fear_greed","sentiment_csi1000","sentiment_csi500",
             "sentiment_cyb","sentiment_hs300","sentiment_kc50","sentiment_sz50"]
    _miss = [k for k in _need if not _scores.get(k)]
    if _miss:
        _s1_fails.append(f"scores 缺 {_miss}")
    if _s1_fails:
        check_and_alert(_dedup_s1, f"P0-S1 overview 异常: {'; '.join(_s1_fails)}",
                        keyword="p0_s1_fail", line_sample="; ".join(_s1_fails))
    else:
        check_recovery(_dedup_s1)
        print("[ok] P0-S1 overview OK")

# S2: intraday_snapshot collected_at 含今日 + indices len>=17
_id_online, _id_err_s2 = curl_json("https://ss.fx8.store/data/intraday_snapshot.json")
_dedup_s2 = "p0_smoke_s2_intraday"
if _id_err_s2 or not _id_online:
    check_and_alert(_dedup_s2, f"P0-S2 intraday_snapshot 不可达/解析失败 err<{_id_err_s2}>",
                    keyword="p0_s2_fail", line_sample=str(_id_err_s2), tier="self_heal")
else:
    _s2_fails = []
    _ca = str(_id_online.get("collected_at", ""))
    # 盘前/非交易日允许 collected_at 含最近交易日
    _ca_compact = _ca.replace("-", "")
    if TODAY not in _ca_compact and LAST_TRADING_DAY not in _ca_compact:
        _s2_fails.append(f"collected_at={_ca} 不含今日/最近交易日")
    _idx = _id_online.get("indices", [])
    if not isinstance(_idx, list) or len(_idx) < 17:
        _s2_fails.append(f"indices len={len(_idx) if isinstance(_idx, list) else 'N/A'} <17")
    if _s2_fails:
        check_and_alert(_dedup_s2, f"P0-S2 intraday 异常: {'; '.join(_s2_fails)}",
                        keyword="p0_s2_fail", line_sample="; ".join(_s2_fails))
    else:
        check_recovery(_dedup_s2)
        print("[ok] P0-S2 intraday OK")

# S3: index sh-all.json etfs 非空 (R2)
_idx_online, _idx_err_s3 = curl_json(f"{R2_BASE}/index/sh-all.json")
_dedup_s3 = "p0_smoke_s3_index_etfs"
if _idx_err_s3 or not _idx_online:
    check_and_alert(_dedup_s3, f"P0-S3 index sh-all.json 不可达 err<{_idx_err_s3}>",
                    keyword="p0_s3_fail", line_sample=str(_idx_err_s3), tier="self_heal")
else:
    _etfs = _idx_online.get("etfs", [])
    if not _etfs:
        check_and_alert(_dedup_s3, "P0-S3 index sh-all.json etfs 为空（全部无ETF根因）",
                        keyword="p0_s3_fail", line_sample="etfs empty")
    else:
        check_recovery(_dedup_s3)
        print(f"[ok] P0-S3 index etfs OK (len={len(_etfs) if isinstance(_etfs, list) else 'N/A'})")

# S4: board_etf_map.json 空数组占比<30% (本地文件，线上不暴露)
_bem, _bem_err = _safe_load(DATA_DIR / "board_etf_map.json")
_dedup_s4 = "p0_smoke_s4_board_etf_map"
if _bem_err or not _bem:
    check_and_alert(_dedup_s4, f"P0-S4 board_etf_map.json 读取失败 err<{_bem_err}>",
                    keyword="p0_s4_fail", line_sample=str(_bem_err))
else:
    _keys = list(_bem.keys()) if isinstance(_bem, dict) else []
    _empty = [k for k in _keys if not _bem.get(k)]
    _pct = len(_empty) / len(_keys) * 100 if _keys else 100
    if _pct >= 30:
        check_and_alert(_dedup_s4, f"P0-S4 board_etf_map 空数组 {_pct:.1f}% >=30% ({len(_empty)}/{len(_keys)}) 全部无ETF根因",
                        keyword="p0_s4_fail", line_sample=f"{len(_empty)}/{len(_keys)}={_pct:.1f}%")
    else:
        check_recovery(_dedup_s4)
        print(f"[ok] P0-S4 board_etf_map OK ({_pct:.1f}% empty)")

# S5: alert.json date + high.score 非 null
_al_online, _al_err_s5 = curl_json("https://ss.fx8.store/data/alert.json")
_dedup_s5 = "p0_smoke_s5_alert"
if _al_err_s5 or not _al_online:
    check_and_alert(_dedup_s5, f"P0-S5 alert.json 不可达 err<{_al_err_s5}>",
                    keyword="p0_s5_fail", line_sample=str(_al_err_s5), tier="self_heal")
else:
    _s5_fails = []
    # 盘后 date 应今日，盘中可能昨日(正常)
    # alert.json 仅17:50 update_all 更新，交易日17:50前是上一交易日数据（正常）
    _al_date = str(_al_online.get("date", ""))
    _yesterday = (NOW.date() - timedelta(days=1)).strftime("%Y%m%d")
    if _al_date not in (TODAY, LAST_TRADING_DAY, _yesterday, ALERT_EXPECTED_DATE):
        _s5_fails.append(f"date={_al_date} 非今日/昨日/最近交易日/预期alert日期")
    if _al_online.get("high", {}).get("score") is None:
        _s5_fails.append("high.score 为 null")
    if _s5_fails:
        # 通知分级: high.score null = 严重(数据真错), 仅date问题 = 自愈(等待17:50 update_all)
        _s5_tier = "severe" if any("high.score" in f for f in _s5_fails) else "self_heal"
        check_and_alert(_dedup_s5, f"P0-S5 alert 异常: {'; '.join(_s5_fails)}",
                        keyword="p0_s5_fail", line_sample="; ".join(_s5_fails), tier=_s5_tier)
    else:
        check_recovery(_dedup_s5)
        print("[ok] P0-S5 alert OK")

# S6: boot.json overview.date + missing==[]
_boot_online, _boot_err_s6 = curl_json("https://ss.fx8.store/data/boot.json")
_dedup_s6 = "p0_smoke_s6_boot"
if _boot_err_s6 or not _boot_online:
    check_and_alert(_dedup_s6, f"P0-S6 boot.json 不可达 err<{_boot_err_s6}>",
                    keyword="p0_s6_fail", line_sample=str(_boot_err_s6), tier="self_heal")
else:
    _s6_fails = []
    _boot_ov = _boot_online.get("overview", {})
    if isinstance(_boot_ov, dict) and _boot_ov.get("date") not in (TODAY, LAST_TRADING_DAY):
        _s6_fails.append(f"boot.overview.date={_boot_ov.get('date')} 非今日/最近交易日")
    _missing = _boot_online.get("_meta", {}).get("missing", [])
    if _missing:
        _s6_fails.append(f"boot._meta.missing={_missing}")
    if _s6_fails:
        check_and_alert(_dedup_s6, f"P0-S6 boot 异常: {'; '.join(_s6_fails)}",
                        keyword="p0_s6_fail", line_sample="; ".join(_s6_fails))
    else:
        check_recovery(_dedup_s6)
        print("[ok] P0-S6 boot OK")

# S7: trade_sim_indices.json len>=100
_tsi_online, _tsi_err_s7 = curl_json("https://ss.fx8.store/data/trade_sim_indices.json")
_dedup_s7 = "p0_smoke_s7_trade_sim"
if _tsi_err_s7 or not _tsi_online:
    check_and_alert(_dedup_s7, f"P0-S7 trade_sim_indices.json 不可达 err<{_tsi_err_s7}>",
                    keyword="p0_s7_fail", line_sample=str(_tsi_err_s7), tier="self_heal")
else:
    _tsi_len = len(_tsi_online) if isinstance(_tsi_online, list) else 0
    if _tsi_len < 100:
        check_and_alert(_dedup_s7, f"P0-S7 trade_sim_indices len={_tsi_len} <100 策略实验室入口空",
                        keyword="p0_s7_fail", line_sample=f"len={_tsi_len}")
    else:
        check_recovery(_dedup_s7)
        print(f"[ok] P0-S7 trade_sim_indices OK (len={_tsi_len})")

# S8: notifications.json date==今日
_ntf_online, _ntf_err_s8 = curl_json("https://ss.fx8.store/data/notifications.json")
_dedup_s8 = "p0_smoke_s8_notifications"
if _ntf_err_s8 or not _ntf_online:
    check_and_alert(_dedup_s8, f"P0-S8 notifications.json 不可达 err<{_ntf_err_s8}>",
                    keyword="p0_s8_fail", line_sample=str(_ntf_err_s8), tier="self_heal")
else:
    if _ntf_online.get("date") not in (TODAY, LAST_TRADING_DAY):
        check_and_alert(_dedup_s8, f"P0-S8 notifications.date={_ntf_online.get('date')} != 今日/最近交易日({TODAY}/{LAST_TRADING_DAY})",
                        keyword="p0_s8_fail", line_sample=f"date={_ntf_online.get('date')}")
    else:
        check_recovery(_dedup_s8)
        print("[ok] P0-S8 notifications OK")


# ==================== 检查5：功能及时性 - signal_kelly 口径 + 日频数据时效 ====================

# 5a. signal_kelly_backtest 口径：y1/A annualized_return < 100（旧 258% 公式 = SEVERE）
_sk_online = _idx_online  # reuse? no, fetch signal_kelly
_sk_data, _sk_err = curl_json(f"{R2_BASE}/data/signal_kelly_backtest.json")
_dedup_sk = "signal_kelly_stale_formula"
if _sk_err or not _sk_data:
    check_and_alert(_dedup_sk, f"signal_kelly_backtest.json 不可达 err<{_sk_err}>",
                    keyword="sk_unreachable", line_sample=str(_sk_err), tier="self_heal")
else:
    _quadrants = _sk_data.get("quadrants", {})
    _rh = _quadrants.get("rating_high", {}) if isinstance(_quadrants, dict) else {}
    _periods = _rh.get("periods", {}) if isinstance(_rh, dict) else {}
    _y1 = _periods.get("y1", {}) if isinstance(_periods, dict) else {}
    _y1_A = _y1.get("A", {}) if isinstance(_y1, dict) else {}
    _ar = _y1_A.get("annualized_return")
    if _ar is None:
        check_and_alert(_dedup_sk, "signal_kelly y1/A annualized_return 字段缺失（结构异常）",
                        keyword="sk_field_missing", line_sample="annualized_return not found")
    elif _ar > 100:
        check_and_alert(_dedup_sk,
                        f"signal_kelly y1/A annualized_return={_ar} >100 疑似旧258%口径 "
                        f"(应为 return_pct_max_holding 峰值资金收益率，y1≈3%合理)",
                        keyword="sk_stale_formula", line_sample=f"annualized_return={_ar}")
    else:
        check_recovery(_dedup_sk)
        print(f"[ok] signal_kelly 口径 OK (y1/A annualized_return={_ar})")

# 5b. 日频数据时效
# overview.json date 滞后（交易日>1天=SEVERE）
if _ov_online and not _ov_err_s1:
    _ov_date = str(_ov_online.get("date", ""))
    _dedup_ov = "stale_overview_date"
    if _ov_date and _ov_date not in (TODAY, LAST_TRADING_DAY):
        check_and_alert(_dedup_ov, f"overview.json date={_ov_date} 滞后(非{TODAY}/{LAST_TRADING_DAY})",
                        keyword="stale_overview", line_sample=f"date={_ov_date}")
    else:
        check_recovery(_dedup_ov)

# 日频数据时效判据公共函数：数据的滞后「交易日数」(#235 F1, 2026-10-09 口径由自然日改交易日)。
def _trading_age(ymd_str):
    """返回数据的滞后「交易日数」(最新交易日数据=0)。

    单一事实源 = app.calendar.lag_trading_days(与 scripts/check_data_integrity 同款,
    防两份实现静默漂移); 长假/周末自然空档不计滞后(根治长假后首个交易日假 SEVERE)。
    解析失败 → None; app.calendar 不可用 → 回退自然日(fail-safe, 不静默跳过检查)。
    供 stale_alert_date 与 ad_line 两处时效判据共用。
    """
    try:
        from app.calendar import lag_trading_days
        _v = lag_trading_days(ymd_str, today=NOW.date())
    except Exception as _e:  # noqa: BLE001
        print(f"[warn] 交易日口径不可用, 回退自然日: {_e}", file=sys.stderr)
        _v = None
    if _v is not None:
        return _v
    try:
        return (NOW.date() - datetime.strptime(ymd_str, "%Y%m%d").date()).days
    except ValueError:
        return None


# alert.json date 滞后（>3交易日=SEVERE；盘中可能昨日正常；盘前/非交易日 LAST_TRADING_DAY 不算滞后）
# alert.json 仅17:50 update_all 更新，交易日17:50前是上一交易日数据（正常，周一盘前周五=3天不算滞后）
if _al_online and not _al_err_s5:
    _al_date_str = str(_al_online.get("date", ""))
    _dedup_al = "stale_alert_date"
    if _al_date_str in (LAST_TRADING_DAY, ALERT_EXPECTED_DATE):
        check_recovery(_dedup_al)
    else:
        _al_age = _trading_age(_al_date_str)
        if _al_age is None:
            print(f"[warn] alert.json date 格式异常: {_al_date_str}", file=sys.stderr)
        # 长假跨度大（如国庆 09-30->10-09 自然日 9 天，交易日仅 1 天），>3交易日才算真滞后
        elif _al_age > 3:
            check_and_alert(_dedup_al, f"alert.json date={_al_date_str} 滞后{_al_age}交易日(>3交易日)",
                            keyword="stale_alert", line_sample=f"date={_al_date_str} age={_al_age}td",
                            tier="self_heal")
        else:
            check_recovery(_dedup_al)

# ad_line.json 最后日期滞后（交易日口径 >3交易日 = SEVERE；长假顺延不计滞后）
_ad_online, _ad_err = curl_json("https://ss.fx8.store/data/ad_line.json")
_dedup_ad = "stale_ad_line"
if _ad_err or not _ad_online:
    check_and_alert(_dedup_ad, f"ad_line.json 不可达 err<{_ad_err}>",
                    keyword="ad_unreachable", line_sample=str(_ad_err), tier="self_heal")
else:
    _ad_data = _ad_online.get("data", [])
    if isinstance(_ad_data, list) and _ad_data:
        _ad_last_date = str(_ad_data[-1].get("date", "")) if isinstance(_ad_data[-1], dict) else ""
        _ad_age = _trading_age(_ad_last_date)
        if _ad_age is None:
            print(f"[warn] ad_line date 格式异常: {_ad_last_date}", file=sys.stderr)
        elif _ad_age > 3:
            check_and_alert(_dedup_ad, f"ad_line.json 最后日期={_ad_last_date} 滞后{_ad_age}交易日(>3交易日)",
                            keyword="stale_ad_line", line_sample=f"last_date={_ad_last_date} age={_ad_age}td")
        else:
            check_recovery(_dedup_ad)
    else:
        check_and_alert(_dedup_ad, "ad_line.json data 为空",
                        keyword="ad_empty", line_sample="data list empty")


# ==================== 恢复检测：state 里 active 但本次未 seen = 异常已恢复 ====================

for _key, _info in list(alert_state.items()):
    if not _key.startswith("72h_"):
        continue  # 只处理 72h 前缀的 key，不碰 schedule_monitor 的
    if _info.get("status") not in ("active", "pending"):
        continue
    if _key not in seen_keys_this_run:
        # 未 seen = 异常已消失
        _short_key = _key.replace("72h_", "")
        if _info.get("status") == "pending":
            # 自愈类 pending(未通知过): 静默恢复, 不发恢复邮件
            _info["status"] = "recovered"
            _info["last_recovered"] = NOW_STR
            print(f"[silent recovery] {_short_key} 自愈类异常已消失(未通知过)")
        else:
            # active(已通知过): 发恢复邮件
            _kw = _info.get("keyword", _short_key)
            recoveries.append({
                "task": _short_key,
                "keyword": _kw,
                "first_seen": _info.get("first_seen", "?"),
            })
            _info["status"] = "recovered"
            _info["last_recovered"] = NOW_STR
            print(f"[recovery] {_short_key} 异常已消失 (首次发现: {_info.get('first_seen')})")

save_alert_state(alert_state)


# ==================== 输出 + 告警 ====================

if alerts:
    print(f"[{NOW_STR}] 检测到 {len(alerts)} 个告警:")
    for a in alerts:
        print(a)
    _body = "<br>".join(
        a.replace("<", "&lt;").replace(">", "&gt;") for a in alerts
    )
    _time_str = NOW.strftime("%m-%d %H:%M")
    _r_main = subprocess.run(
        [
            sys.executable, str(REPO / "scripts" / "notify.py"),
            f"[72h监控] {len(alerts)}项异常 {_time_str}",
            _body,
            "--severe",
            "--from-prefix", "[72h监控]",
            "--alert-issue", "72h持续监控告警",
            "--alert-log", str(MONITOR_LOG),
        ],
        capture_output=True, text=True, check=False,
    )
    _main_out = (_r_main.stdout or "") + (_r_main.stderr or "")
    if _main_out.strip():
        print(_main_out.strip())
    # #241 同族(2026-10-09): 「先落签后 fire-and-forget 通知」病灶修复 —— 上方 save_alert_state
    # 已先把本轮新告警落签 active, 此处 notify 若丢返回值则通道全挂时告警丢失且 state 已落签
    # ⇒ 条件持续期永不重发(72h 监控自停前的告警收集亦受影响)。改为: 只有 notify **真发出**才
    # 保留本轮新 active 落签; 判不出/全失败 ⇒ 回滚本轮新 active key ⇒ 下轮重试。
    # 判据 = notify_sent(输出文本, rc 不可信: notify.py main() 所有出口恒 return 0)。
    if not notify_sent(_main_out):
        _rb = _rollback_transition(alert_state, _STATE_PRE, "active")
        save_alert_state(alert_state)
        print(f"[warn] 72h 聚合告警未确认送达(rc={_r_main.returncode}) ⇒ 回滚本轮 {_rb} 个新告警落签"
              f"(下轮重试)", file=sys.stderr)
else:
    print(f"[{NOW_STR}] PASS 所有检查正常（5类覆盖: 采集/R2/发布/稳定性/及时性）")

# 恢复邮件
# 2026-09-22 告警去噪: r2_* 前缀为自愈类(网络抖动/R2 故障可被 self_heal 自愈), 统一
# suppress r2_* 恢复邮件——状态已在恢复检测置 recovered(仅抑制邮件)。R2_CHECKS 的
# dedup_key(id: r2_prefix_index_fail / r2_prefix_industry_fail / r2_prefix_trade_sim_fail
# / r2_prefix_public_fund_fail / r2_prefix_signal_kelly_fail)与通用恢复 L811 的
# task(剥掉 72h_ 后仍 r2_ 开头)全被覆盖; 非 r2_ 恢复(push_age 时效/pf 数据等)仍正常发。
recoveries = [r for r in recoveries if not str(r.get("task", "")).startswith("r2_")]
if recoveries:
    print(f"[{NOW_STR}] 检测到 {len(recoveries)} 个异常恢复:")
    for r in recoveries:
        print(f"  [恢复] {r['task']} 异常关键词<{r['keyword']}> 已消失")
    if len(recoveries) == 1:
        r0 = recoveries[0]
        _subject = f"[72h恢复] {r0['task']} {r0['keyword']} {NOW.strftime('%m-%d %H:%M')}"
    else:
        _subject = f"[72h恢复] {len(recoveries)}项异常恢复 {NOW.strftime('%m-%d %H:%M')}"
    _rec_lines = [
        f"[恢复] {r['task']} 异常关键词<{r['keyword']}> 已消失 "
        f"(首次发现: {r['first_seen']}, 恢复时间: {NOW_STR})"
        for r in recoveries
    ]
    _body = "<br>".join(
        l.replace("<", "&lt;").replace(">", "&gt;") for l in _rec_lines
    )
    subprocess.run(
        [
            sys.executable, str(REPO / "scripts" / "notify.py"),
            _subject,
            _body,
            "--from-prefix", "[72h恢复]",
            "--alert-issue", "72h持续监控恢复",
            "--alert-log", str(MONITOR_LOG),
        ],
        check=False,
    )

# Heartbeat
try:
    Path("/tmp/monitor_72h_heartbeat.txt").write_text(
        f"{NOW_STR}\nalerts={len(alerts)}\nrecoveries={len(recoveries)}\n",
        encoding="utf-8",
    )
except Exception as e:
    print(f"[warn] heartbeat 写入失败: {e}", file=sys.stderr)

# 复用心跳点顺手 touch START_FILE 保 mtime 新鲜（2026-08-24 reviewer P3）：
# macOS /tmp 定期清理 >=3 天未访问的文件，极端下 START_FILE 被清而监控还活着 ->
# schedule_monitor 孤儿回收块误判"监控已停摆"，把仍 active/pending 的告警误翻
# recovered（重复噪音）。touch 只刷 mtime 不改内容（72h 计时读的是文件内容不受影响）；
# 到期自停路径 rm 掉 START_FILE 后不再 touch，孤儿回收照常工作。无新增定时器。
try:
    Path("/tmp/monitor_72h_start").touch()
except Exception as e:
    print(f"[warn] START_FILE touch 失败: {e}", file=sys.stderr)

# 2026-08-24 三级分级接线: 冲出 warning 缓冲区里到期的条目(30min 聚合窗口,
# 满窗聚合一封发出); 本脚本自身告警全走 self_heal/severe 直发, 此处只兜底
# flush 其他链路(schedule_monitor 等)攒下的到期 warning, 与主监控双保险。
try:
    subprocess.run(
        [
            sys.executable, str(REPO / "scripts" / "notify.py"),
            "--flush-warnings",
        ],
        capture_output=True, text=True, timeout=120, check=False,
    )
except Exception as e:
    print(f"[warn] warning 聚合 flush 失败: {e}", file=sys.stderr)
PYEOF

# 总是 exit 0：告警已发邮件，避免 launchd 因非0退出重试
exit 0
