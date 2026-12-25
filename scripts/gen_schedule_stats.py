#!/usr/bin/env python3
# gen_schedule_stats.py - 解析 data/logs/*_launchd.log 统计各计划任务执行情况
#
# 输出 static-site/data/schedule_stats.json，前端"数据更新规则"弹窗读取展示
# "预估耗时"(近10次有效平均) + "最后执行"(最近一次开始时间+退出码) 两列。
#
# 由 scripts/deploy.sh 在 export.py 后调用（部署时刷新，deploy 锁内安全，省去改各任务脚本）。
#
# 日志格式（标准 .sh 任务，跨天 append 累积）:
#   === update_all.sh 开始 2026-07-15 17:50:06 ===
#   === update_all.sh 结束 2026-07-15 18:06:01 ===              # update_all 无退出码
#   === update_all.sh 结束（非交易日）2026-07-11 15:33:19 ===   # 非交易日变体
#   === intraday_snapshot.sh 结束 2026-07-15 15:35:36 退出码=0 ===
#   === lhb_backfill.sh 结束 2026-07-15 18:30:45 deploy=0 ===   # lhb 带 deploy=
# etf_nt 任务日志格式不同:
#   [etf_nt] daily 开始 2026-07-15 20:07:05
#   [etf_nt] daily 完成 68.4s: ohlc=72 ...                       # 完成行无时间戳，耗时直接给出
#
# 配对：开始后紧接的结束算一次运行；耗时>3h 视为错位丢弃。只匹配外层任务脚本名，
# 内嵌的 deploy.sh/check_signals.sh 不计（避免嵌套干扰）。
from __future__ import annotations
import ast
import gzip
import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parent))
from pick_repo import data_root  # noqa: E402  (#384 批5: 数据根唯一权威入口)
# #384 批5: 收编 data_root() —— 语义 = 调用侧数据树(不 resolve symlink), 防读旧日志。
REPO = data_root()
sys.path.insert(0, str(Path(__file__).parent))
from util_atomic import atomic_write_json  # noqa: E402  (原子写公共模块, 2026-09-22 非 kelly 链路统一)
import unit_truth as ut  # noqa: E402  #309 W1/W2: systemd 真值 + ledger(单一事实源)
LOG_DIR = REPO / "data" / "logs"
OUT = REPO / "static-site" / "data" / "schedule_stats.json"
MAX_GAP_SEC = 3 * 3600  # >3h 视为错位，丢弃
# Bug1 修复(2026-08-15): pending_crash_retry 判定用时间间隔隔离历史残留码。
# 只有"上一轮配对运行 crash(exit!=0) 且距本 pending_start < CRASH_RETRY_GAP_SEC"
# (同一调度时槽/crash 后 6h 内立刻重启=真重试)才算，跨天残留(如 8/12 deploy=1 污染 8/13)
# 不关联本 pending,不再误报。
CRASH_RETRY_GAP_SEC = 6 * 3600


# #234 甲5(2026-10-10): 容忍日志被 gzip —— 日志归档压缩后 .log 不再存在, 回退读
# 同名 <name>.log.gz, 避免「文件缺失」被判成任务无日志(漏统计)。未压缩场景 .log
# 存在 → 返回原路径, 与改造前逐字等价(零行为变化)。
def _resolve_log(path: Path) -> Path | None:
    """返回可读日志路径: 原 .log 优先, 缺失回退同名 .log.gz, 都无 → None。"""
    if path.exists():
        return path
    alt = path.with_name(path.name + ".gz")
    return alt if alt.exists() else None


def _open_log_text(path: Path):
    """按实际形态打开日志文本句柄(.gz → gzip.open, 其余普通 open)。path 须已存在。"""
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


# 外层脚本名只匹配任务自身，内嵌 deploy.sh/check_signals.sh 不会误配
TASKS = [
    {"task": "update_all", "name": "收盘全量", "script": "update_all.sh",
     "schedule": "17:50", "log": "update_all_launchd.log", "mode": "standard"},
    {"task": "backfill_evening", "name": "指数补采兜底", "script": r"backfill_(indices|metrics)\.sh",
     "schedule": "16:35 / 21:00 / 02:00", "log": "backfill_evening_launchd.log", "mode": "standard"},
    {"task": "intraday_snapshot", "name": "盘中快照", "script": "intraday_snapshot.sh",
     "schedule": "盘中 09:35-15:35", "log": "intraday_snapshot_launchd.log", "mode": "standard"},
    {"task": "futures_backfill", "name": "期货机构持仓", "script": "futures_backfill.sh",
     "schedule": "19:45 + 21:20(兜底)", "log": "futures_backfill_launchd.log", "mode": "standard"},
    {"task": "lhb_backfill", "name": "龙虎榜", "script": "lhb_backfill.sh",
     "schedule": "18:50 + 19:30(兜底)", "log": "lhb_backfill_launchd.log", "mode": "standard"},
    {"task": "rzhb_backfill", "name": "两融", "script": "rzhb_backfill.sh",
     "schedule": "T+1 08:00", "log": "rzhb_backfill_launchd.log", "mode": "standard"},
    # us_stock_morning: 2026-07-29 新增美股早采 05:00(commit 4425366c schedule_monitor已加监控，
    # 此处补齐 gen_schedule_stats 漏同步)。日志格式标准 .sh 开始/结束，mode=standard 可解析。
    {"task": "us_stock_morning", "name": "美股早采", "script": "us_stock_morning.sh",
     "schedule": "05:00", "log": "us_stock_morning_launchd.log", "mode": "standard"},
    {"task": "etf_national_team", "name": "ETF汪汪队", "script": "etf_nt",
     "schedule": "20:07 + 21:30(兜底)", "log": "etf_national_team_launchd.log", "mode": "etf_nt"},
    # lab-auto: 2026-07-23 补入监控范围。launchd com.trade.lab-auto 19:00 跑 update_lab.sh
    # (策略实验室全量回测+上传 R2)。日志格式标准 .sh 开始/结束(结束带"耗时 Ns"后缀，
    # END_RE 的 .*? 可吃掉，退出码组 None 默认 0)。schedule_monitor.sh 已先一步收录 lab_auto
    # (硬编码 TASKS L43-61)，但前端 schedule_stats.json 仍漏显示，此处补齐。
    {"task": "lab_auto", "name": "策略实验室", "script": "update_lab.sh",
     "schedule": "19:00", "log": "update_lab_launchd.log", "mode": "standard"},
    # overfit-monitor: 2026-08-25 监控盲区收尾批补入(用户拍板)。launchd
    # com.trade.overfit-monitor 交易日 21:40 跑 overfit_monitor.sh(AI监控卡每日打点+预警)。
    # 此前打点 rc!=0 无任何自动消费方(上报链盲区, filtered 键事故同款「校验存在≠校验生效」)。
    # 配套: overfit_monitor.sh 日志同批从 STAMP 多文件改固定 append + 标准开始/结束行,
    # standard 模式零特殊逻辑直读; schedule_monitor.sh TASKS 同步加漏跑检查条目。
    {"task": "overfit_monitor", "name": "过拟合监控", "script": "overfit_monitor.sh",
     "schedule": "21:40", "log": "overfit_monitor_launchd.log", "mode": "standard"},
    # s06-snapshot: 2026-08-26 补入(S06 快照每日盘后重生链路, 切全站默认前置)。
    # launchd com.trade.s06-snapshot 交易日 20:35 跑 s06_snapshot.sh(gen→check→R2 三段)。
    # 日志固定 append + 标准开始/结束行, standard 模式零特殊逻辑直读;
    # schedule_monitor.sh TASKS 同步加漏跑检查条目(同 overfit_monitor 先例)。
    {"task": "s06_snapshot", "name": "S06快照重生", "script": "s06_snapshot.sh",
     "schedule": "20:35", "log": "s06_snapshot_launchd.log", "mode": "standard"},
    # check-data-gap: 2026-08-27 补入(采集数据缺口/停更告警检测器, 告警兜底批 #103 方案A+S2)。
    # launchd com.trade.check-data-gap 交易日 22:35 跑 check_data_gap_alerts.sh
    # (四检查器: 北向深缺口/北向停更/accum_nav 窗外缺口/宽度族保鲜; 数据级告警由
    # 检测器自身走 notify.py 出口)。日志固定 append + 标准开始/结束行, standard 直读;
    # schedule_monitor.sh TASKS 同步加漏跑检查条目。
    {"task": "check_data_gap", "name": "数据缺口检测", "script": "check_data_gap_alerts.sh",
     "schedule": "22:35", "log": "check_data_gap_launchd.log", "mode": "standard"},
    # r2_consistency: 2026-10-05 补入(#160 / D5 P0-1, §22 三站一致性 HTTP 层零校验收口;
    # 与 schedule_monitor.sh TASKS + LABEL_MAP 同步注册)。
    # systemd trade-r2-consistency.timer 每日 23:20 跑 check_r2_consistency.sh
    # (判定=三站 R2直链/CF r2-proxy/主站同源 两两互比 9 产物; local 差异仅 [INFO] 不计 rc;
    #  三站不一致或某站不可读 rc!=0 → notify --severe; #279 方案 A)。
    # 日志固定 append + 标准开始/结束行, standard 直读; 每日跑不限交易日。
    {"task": "r2_consistency", "name": "三站一致性巡检", "script": "check_r2_consistency.sh",
     "schedule": "23:20", "log": "r2_consistency_launchd.log", "mode": "standard"},
    # cloud_unit_patrol: 2026-10-05 补入(#196②, F1 族「巡检/链路自身死亡」可见性统一;
    # 与 schedule_monitor.sh TASKS + LABEL_MAP 同步注册)。
    # systemd trade-cloud-unit-patrol.timer 每日 08:27 跑 cloud_unit_patrol.sh
    # (云上 /etc/systemd/system/trade-*.{service,timer} 直连 vs 仓库快照漂移比对, rc!=0 →
    #  notify --severe, 去重 key cloud_unit_patrol_drift, 连续 3 天仍漂移 → 升 critical)。
    # **为何必须注册**: 该 unit 带 ConditionPathExists=<REPO>/scripts/cloud_unit_patrol.sh ——
    # 脚本被删时 systemd **根本不启动**该 unit(条件不满足=skipped, 不进 failed)⇒
    # check_failed_units.py 的 failed-unit 通道看不见它; **唯一**能发现的是本表支撑的
    # 漏跑通道(日志不再出现「开始」行 → schedule_monitor 漏跑告警)。这是「巡检者死了没人知」
    # 的关键一层, 缺则 #191 patrol 被删 = 永久静默(#194/#191 审查 P2-1 同源病灶)。
    # 日志固定 append + 标准开始/结束行, standard 模式直读。
    # 每日跑不限交易日: 「快照==云上」是不变量, 周末手改同样要抓(同 r2_consistency)。
    {"task": "cloud_unit_patrol", "name": "云上unit漂移巡检", "script": "cloud_unit_patrol.sh",
     "schedule": "08:27", "log": "cloud_unit_patrol_launchd.log", "mode": "standard"},
    # turnover_backfill: 2026-09-09 补入(#82 C6: turnover 摘出 update_all 主链独立延后跑)。
    # launchd com.trade.turnover-backfill 交易日 21:10 跑 turnover_backfill.sh
    # (baostock 增量 + cleanup_d3d2 算 a_turnover_* 入 daily_metric + 增量重导 overview/a-stock 传 R2)。
    # 日志固定 append + 标准开始/结束行, standard 模式可解析;
    # schedule_monitor.sh TASKS 已同步收录漏跑检查(同 s06_snapshot 先例)。
    # ⚠️ 时点 21:10 为默认建议值, 最终以主控 merge 时确认的 launchd 部署时点为准。
    {"task": "turnover_backfill", "name": "换手率独立延后", "script": "turnover_backfill.sh",
     "schedule": "21:10", "log": "turnover_backfill_launchd.log", "mode": "standard"},
    # nextday_plan: 2026-09-10 补入(PRD 阶段一次日买入计划生成器, F1 机检链收编;
    # 与 schedule_monitor.sh TASKS + check_data_integrity.nextday_plan 三处同步注册)。
    # launchd com.trade.nextday-plan 交易日 22:30 跑 nextday_plan.sh
    # (读 4 产物 → K=1 top1 → 写 data/nextday_plan.json + 两树 + R2 + 通知; 空计划合法)。
    # 日志固定 append + 标准开始/结束行, standard 模式直读;
    # schedule_monitor.sh TASKS 已同步加漏跑检查条目(同 s06_snapshot 先例)。
    {"task": "nextday_plan", "name": "次日买入计划", "script": "nextday_plan.sh",
     "schedule": "22:30", "log": "nextday_plan_launchd.log", "mode": "standard"},
    # nextday_gap_check: 2026-09-17 补入(#45 伪跳空二次剔除, F3 机检链收编;
    # 与 schedule_monitor.sh TASKS 同步注册, 同 nextday_plan 先例)。
    # systemd trade-nextday-gap-check.timer 交易日 09:26 跑 nextday_gap_check.sh
    # (拉 akshare 当日开盘价, 对 buy_date==today 买入行做伪跳空二次剔除; standard 模式零特殊逻辑直读)。
    {"task": "nextday_gap_check", "name": "次日买入计划伪跳空剔除", "script": "nextday_gap_check.sh",
     "schedule": "09:26", "log": "nextday_gap_check_launchd.log", "mode": "standard"},
]

# P1-1/P1-2 消费补口(2026-09-24, r2-false-success-rootfix P1-1+P1-2):
# 下两任务不在 TASKS 表——它们无标准 `=== xxx.sh 开始/结束 ===` 行,塞不进 scan_log_anomaly
# 的窗口切分(取尾部窗口专门扫)。gen_daily_brief(daily_brief.log,每天20:40,deploy外生成器)
# 与 fetch_news(fetch_news_launchd.log,盘中7:30-21:00每30min)的
#   ✗ R2_UPLOAD_TIMEOUT / ✗ [fetch_news] R2/staticdata 同步超时 标记此前悬空
# (ANOMALY_RE 能匹配但日志不参与扫描 → 无自动消费方,连续异常无法自动发现)。
# 修法: EXTRA_MARKER_SCANS 尾部窗口扫描 → log_anomaly/r2_skip_count 输出进 schedule_stats.json,
# schedule_monitor 每次跑前调本脚本重生成 + 全量遍历 stats 自动消费(L427 log_anomaly 告警 +
# 本批新增 r2_skip_count 消费),标记即有真正自动消费方。
EXTRA_MARKER_SCANS = [
    {
        "task": "gen_daily_brief", "name": "AI每日速递",
        "schedule": "每日 20:40", "log": "daily_brief.log",
        # 部署外生成器日志无标准开始/结束行。轮次作用域(2026-09-24 P1-A/P1-B 收口):
        #   以每轮必打的「开始生成」行为本轮起点, 窗口=[最后开始生成行, 文件末尾)
        #   = 最近一轮完整运行段, 标记滞留问题根治(旧尾部窗口 600 行 < 每日1轮则
        #   覆盖 1 轮, 无滞留问题, 但为统一机制仍走 round_start_re)。
        # round_start_re: daily_brief.log 每轮必打 `[run_daily_brief] schedule_enabled=true,开始生成 <ts>`
        "tail_lines": 600,
        "round_start_re": r'\[run_daily_brief\] schedule_enabled=true,开始生成 ',
        # #228 M1(2026-10-07): 「轮次完整性」判据字段(供 schedule_monitor 判「开始了没跑完」)。
        #   round_begin_re: 本轮**开始**标记(= M1 轮次起点)。本任务「开始生成」行既是异常窗口
        #     起点也是轮次起点, 故 None=复用 round_start_re(两窗口重合, 既有语义零变化)。
        #   completion_re: 本轮**收尾**标记(正常终态三种)。实测文本(云上 daily_brief.log 逐字):
        #     a) `[run_daily_brief] ✓ 完成`(run_daily_brief.sh L47) / `[run_daily_brief] ✗ 失败 rc=`
        #        (L50) —— 生产轮的正常终态。两者全无 = 轮次被 systemd TimeoutStartSec 杀
        #        (实证: 云上 12 轮「开始生成」仅 4 轮有 ✓ ⇒ 8 轮被杀, 与报告 §1.5 的 8 次杀逐数吻合)。
        #     b) `[run_daily_brief] ...跳过` —— **实施期按真实生产样本补**(报告 §3 M1 未建模):
        #        脚本有 3 条**自终结「跳过」轮**(run_daily_brief.sh L26 配置缺失 / L34
        #        schedule_enabled!=true 拦截 / L41 非交易日), 均为「跑到了、故意不干活、0 退出」
        #        的正常轮, **不含「开始生成」行**。若不认它 → 最后一个「开始生成」轮的窗口会一直
        #        兜到文件尾并越过后续跳过轮, 使**整个长假期间的跳过轮都被误判 started_unfinished**
        #        (云上实测: 09-30 开始生成 后紧跟 10-01~10-06 六条跳过, 窗口永不收口 → 假期全程
        #        挂一条 7 天前的 SEVERE 假阳性)。故把跳过行并入终态: 窗口内出现任一终态即视为
        #        本轮已收尾(跳过轮自身也「收尾」, 语义=「unit 这次跑完了」)。
        #        ⚠️ 前缀锚定 `\[run_daily_brief\]` 不可放松: 真实生产日志里同轮**中途**有
        #        `[notify] telegram bot_token/chat_id ... 跳过发送`(云上 L186/192/197, 属正常
        #        轮的中间输出), 若用裸「.*跳过」会把它误当终态 → 被杀轮被掩盖(降判别力)。
        #   systemd_label: 供读 unit 运行态/退出码(读法同 standard _systemd_last_exit)。
        "round_begin_re": None,
        "completion_re": r'\[run_daily_brief\] (?:✓ 完成|✗ 失败 rc=|.*跳过)',
        "systemd_label": "com.trade.daily-brief",
    },
    {
        "task": "fetch_news", "name": "新闻采集",
        "schedule": "7:30-21:00 每30min", "log": "fetch_news_launchd.log",
        # P1-A/P1-B(2026-09-24 r2 终审收口): 尾部 400 行窗口滞留 ~10-20h(30min 一轮,
        #   每轮 4-6 行), ⚠/SKIPPED_LOCKED 滞留=「窗口存在」≠「本轮发生」。改为轮次
        #   作用域: 每轮必打 `[fetch_news] 已写 ... date=...` 行(采集成功写盘后), 以最后
        #   一个「已写」行为本轮起点, 窗口=[已写行, 文件末尾) = 最近一轮完整同步段。
        #   下一轮成功时新「已写」行把旧标记挤出窗口 → log_anomaly/计数自动对应当本轮。
        "tail_lines": 400,
        "round_start_re": r'\[fetch_news\] 已写 ',
        # #228 M1(2026-10-07): 轮次完整性判据。
        #   round_begin_re: M2 新增的 `[fetch_news] 轮次开始 <ts>` 行(flush=True) = 本轮真开始
        #     信号。**刻意与 round_start_re(「已写」)分离**: 既有异常窗口保持从「已写」起
        #     (P1-A/P1-B 轮次作用域语义逐字不变, §23.7 冻结), M1 另用本标记判「有开始无收尾」。
        #   completion_re: `[fetch_news] 已写 ...`(成功) 或 `✗ [fetch_news] ...`(超时/异常)。
        #   systemd_label: 同 daily_brief。
        "round_begin_re": r'\[fetch_news\] 轮次开始 ',
        "completion_re": r'\[fetch_news\] 已写 |✗ \[fetch_news\]',
        "systemd_label": "com.trade.fetch-news",
    },
]

_TS = r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})'
# #228 M1: 从轮次开始标记行抽时间戳(与 _TS 同格式)。
_ROUND_TS_RE = re.compile(_TS)
# 开始:=== xxx.sh 开始 <ts> ===
START_RE = re.compile(r'=== (\S+\.sh) 开始 ' + _TS + r' ===')
# 结束:=== xxx.sh 结束 [(非交易日)] <ts> [退出码=N | deploy=N] ===  (退出码可选)
END_RE = re.compile(r'=== (\S+\.sh) 结束.*?' + _TS + r'(?:.*?退出码=(\d+))?')
# #309 W2(2026-10-25): 结束行子步骤字段独立抽取(机制 A/B 的 B 类补充)。
#   旧实现只认 `退出码=`, 缺它就直接默认 0(33.6% 结束行缺该字段 ⇒ 假成功)。
#   lhb/etf_nt 等脚本只写 `deploy=`, 采集链只写 `采集=`; 两者非 0 都是真实失败信号,
#   不能因为「主字段没写」就吞掉。判定与分级见 `_derive_log_exit()`。
_EXIT_FIELD_RE = re.compile(r'退出码=(\d+)')
_DEPLOY_FIELD_RE = re.compile(r'deploy=(\d+)')
_COLLECT_FIELD_RE = re.compile(r'(?:采集|collect)=(\d+)')
# etf_nt
ETF_START_RE = re.compile(r'\[etf_nt\] daily 开始 ' + _TS)
# 2026-07-25: 兼容 collector crash 的 fallback "失败 exit=N" 行
# (collector 撞 libmini_racer FATAL 等不写 "完成" 行, shell 脚本补 "失败 exit=N",
#  否则 gen_stats 启发式标 143 假 SIGTERM, 与 shell 正常结束矛盾)
ETF_DONE_RE = re.compile(r'\[etf_nt\] daily (完成|失败)(?:\s+(\d+\.?\d*)s)?(?:.*?exit=(\d+))?')

# P0 稳定性(2026-07-20): task -> launchctl label 映射，用于 launchctl_last_exit 读真实退出码
# 消除 pending_start 启发式 143(假 SIGTERM)漏报/误报：崩在结束行前的任务，
# launchd 仍记录真实 last exit code，比日志启发式准。
LABEL_MAP = {
    "update_all": "com.trade.update-all",
    "backfill_evening": "com.trade.backfill-evening",
    "intraday_snapshot": "com.trade.intraday-snapshot",
    "futures_backfill": "com.trade.futures-backfill",
    "lhb_backfill": "com.trade.lhb-backfill",
    "rzhb_backfill": "com.trade.rzhb-backfill",
    "us_stock_morning": "com.trade.us-stock-morning",
    "etf_national_team": "com.trade.etf-national-team",
    "lab_auto": "com.trade.lab-auto",
    "overfit_monitor": "com.trade.overfit-monitor",
    "s06_snapshot": "com.trade.s06-snapshot",
    "check_data_gap": "com.trade.check-data-gap",
    "turnover_backfill": "com.trade.turnover-backfill",
    "nextday_plan": "com.trade.nextday-plan",
    # nextday_gap_check: 2026-09-17 补入(#45), 云上 trade-nextday-gap-check.service
    # (2026-09-22 补: 云上 Linux 用 systemctl 读真实码, unit 映射靠 com.trade. -> trade- 规则,
    #  缺此项则 standard 模式读不到真实码 -> 回退启发式猜 143 误报, 与本次治误报同根因)。
    "nextday_gap_check": "com.trade.nextday-gap-check",
    # r2_consistency: 2026-10-05 补入(#160), 云上 trade-r2-consistency.service
    # (缺此项 standard 模式读不到真实码 → 回退启发式猜 143 误报, 同 nextday_gap_check 病根)。
    "r2_consistency": "com.trade.r2-consistency",
    # cloud_unit_patrol: 2026-10-05 补入(#196②), 云上 trade-cloud-unit-patrol.service
    # (缺此项 standard 模式读不到真实码 → 回退启发式猜 143 误报, 同 nextday_gap_check 病根)。
    "cloud_unit_patrol": "com.trade.cloud-unit-patrol",
}

# ── #309 W2 全覆盖登记; 2026-11-07 加独立 ops-monitor 后共 46 unit, 2026-11-21 加模拟交易导出后共 47;
#   2026-12-25 #437b 退役盘中估值(trade-public-fund-estimation, 上游 2026-09 下线)后共 46 unit ──
# 口径: 43 业务+基础进执行统计表; 3 个自监控 unit(monitor/self-heal/heartbeat)排除出表
#    但仍做 unit 级体检(monitor 自己算 3/3), 详见 schedule_monitor.sh 结论行。
# 回滚第②层: 任一行改 `include: False` 即从表里消失(全部 False ⇒ 退回旧 19 行);
#    `MONITOR_EXIT_SOURCE=log` 一键退回旧口径(单位行不输出 + 不读 systemd)。
# 为什么必须 systemd 口径: 5 个 unit 没有任何日志文件(freeze-orphan-cleanup /
#   pf-stage0-manager/nav/overview/risk), 日志解析路线对它们无解(方案 §3.3)。
TASK_UNITS = {
    "update_all": "trade-update-all.service",
    "backfill_evening": "trade-backfill-evening.service",
    "intraday_snapshot": "trade-intraday-snapshot.service",
    "futures_backfill": "trade-futures-backfill.service",
    "lhb_backfill": "trade-lhb-backfill.service",
    "rzhb_backfill": "trade-rzhb-backfill.service",
    "us_stock_morning": "trade-us-stock-morning.service",
    "etf_national_team": "trade-etf-national-team.service",
    "lab_auto": "trade-lab-auto.service",
    "overfit_monitor": "trade-overfit-monitor.service",
    "s06_snapshot": "trade-s06-snapshot.service",
    "check_data_gap": "trade-check-data-gap.service",
    "r2_consistency": "trade-r2-consistency.service",
    "cloud_unit_patrol": "trade-cloud-unit-patrol.service",
    "turnover_backfill": "trade-turnover-backfill.service",
    "nextday_plan": "trade-nextday-plan.service",
    "nextday_gap_check": "trade-nextday-gap-check.service",
    "gen_daily_brief": "trade-daily-brief.service",
    "fetch_news": "trade-fetch-news.service",
}

# 24 个仅由 systemd 口径统计的 unit(不硬编码时点; 含独立 ops-monitor; 2026-11-17 增 FOF 回补;
# 2026-11-21 增模拟交易导出; 2026-12-25 #437b 退役盘中估值)。
UNIT_ONLY = [
    {"unit": "trade-ab-direction-anchor.service", "task": "ab_direction_anchor", "name": "AB方向锚"},
    {"unit": "trade-alert-weekly-review.service", "task": "alert_weekly_review", "name": "告警周报"},
    {"unit": "trade-backup-db.service", "task": "backup_db", "name": "数据库备份"},
    {"unit": "trade-brief-push.service", "task": "brief_push", "name": "AI速递推送"},
    {"unit": "trade-daily-summary-supplement.service", "task": "daily_summary_supplement", "name": "摘要补采"},
    {"unit": "trade-etf-track-index.service", "task": "etf_track_index", "name": "ETF跟踪指数"},
    {"unit": "trade-fapi-daily.service", "task": "fapi_daily", "name": "fapi日采集"},
    {"unit": "trade-fof-nav-backfill.service", "task": "fof_nav_backfill", "name": "FOF净值回补"},
    {"unit": "trade-fof-nav-collect.service", "task": "fof_nav_collect", "name": "FOF净值止漏"},
    {"unit": "trade-freeze-orphan-cleanup.service", "task": "freeze_orphan_cleanup", "name": "冻结表清理"},
    {"unit": "trade-gold-night.service", "task": "gold_night", "name": "黄金夜盘"},
    {"unit": "trade-kelly-intraday-rerun.service", "task": "kelly_intraday_rerun", "name": "凯利盘中重算"},
    {"unit": "trade-lof-track-index.service", "task": "lof_track_index", "name": "LOF跟踪指数"},
    {"unit": "trade-ops-monitor.service", "task": "ops_monitor", "name": "运行架构监测"},
    {"unit": "trade-pf-score-daily.service", "task": "pf_score_daily", "name": "场外基金评分"},
    {"unit": "trade-pf-score-weekly.service", "task": "pf_score_weekly", "name": "场外基金周评分"},
    {"unit": "trade-pf-stage0-manager.service", "task": "pf_stage0_manager", "name": "基金经理底座"},
    {"unit": "trade-pf-stage0-nav.service", "task": "pf_stage0_nav", "name": "基金净值底座"},
    {"unit": "trade-pf-stage0-overview.service", "task": "pf_stage0_overview", "name": "基金基础底座"},
    {"unit": "trade-pf-stage0-risk.service", "task": "pf_stage0_risk", "name": "基金风险底座"},
    {"unit": "trade-public-fund-daily.service", "task": "public_fund_daily", "name": "公募日更"},
    {"unit": "trade-public-fund-full.service", "task": "public_fund_full", "name": "公募全量"},
    {"unit": "trade-public-fund-quarterly.service", "task": "public_fund_quarterly", "name": "季报采集"},
    {"unit": "trade-simtrade-export.service", "task": "simtrade_export", "name": "模拟交易导出"},
]

# 已退役 unit(不进 UNIT_REGISTRY, 不在生成源 doc, 不在云上快照): 显式登记而非静默删除,
# 供「退役 unit 不得重新出现在登记/生成源」回归断言 + 漂移闸门「真实侧若复现=漂移」兜底。
# §5.3.1 三样(退役决策生命周期):
#   ① 来源锚点: #437b 用户拍板 2026-12-25 退役 + 数据巡逻盘点 docs/ops/data-patrol-inventory-20261224.md §3/Z15
#      (上游天天基金实时估值 fund_value_estimation_em 2026-09 下线; 表 0 行; timer 每天 4 次 exit=0; 前端零消费)
#   ② 可机检: 是 —— scripts/tests/test_ops_monitor_registry.py::test_retired_fund_estimation_absent_everywhere
#      (登记/生成源/快照四处均不含) + check_unit_registry_drift.py(真实侧复现=漂移 FAIL);
#      云上「停用」是运维动作本身不可机检(交主控执行后由漂移/快照对账间接体现)
#   ③ 复审期限: 项目类 —— 上游若恢复(fund_value_estimation_em 重新上线)则重评是否重启采集。
RETIRED_UNITS = {
    "trade-public-fund-estimation.service":
        "2026-12-25 #437b 退役: 上游 fund_value_estimation_em 2026-09 下线, 表 0 行, 前端零消费",
}

# 自监控 3 个: 不进执行统计表(拍板点 2 = A), 但仍做 unit 级体检。
SELF_MONITOR_UNITS = [
    {"unit": "trade-schedule-monitor.service", "task": "schedule_monitor", "name": "监控本体"},
    {"unit": "trade-self-heal.service", "task": "self_heal", "name": "自愈本体"},
    {"unit": "trade-check-monitor-heartbeat.service", "task": "check_monitor_heartbeat", "name": "监控心跳看门狗"},
]


def _mk_registry():
    """把 TASKS / EXTRA / UNIT_ONLY / SELF_MONITOR 展开成 46 行登记表(2026-12-25 #437b 退役后)。"""
    rows = []
    for t in TASKS:
        rows.append({
            "unit": TASK_UNITS[t["task"]], "task": t["task"], "name": t["name"],
            "kind": "business", "include": True, "display": t["name"],
        })
    for m in EXTRA_MARKER_SCANS:
        rows.append({
            "unit": TASK_UNITS[m["task"]], "task": m["task"], "name": m["name"],
            "kind": "business", "include": True, "display": m["name"],
        })
    for u in UNIT_ONLY:
        rows.append({**u, "kind": "business", "include": True, "display": u["name"]})
    for s in SELF_MONITOR_UNITS:
        rows.append({**s, "kind": "self_monitor", "include": False, "display": s["name"]})
    return rows


UNIT_REGISTRY = _mk_registry()

# 云上专属 unit 族: 2026-11-28 告警风暴 RCA P1(模板 service + 4 个实例 timer) +
# 2026-12-04 F0(执行器/对账/到期提醒 10 个 unit, 云上 12-04 00:00 安装) +
# 2026-12-05 执行器 timer 看门狗 2 个(安装包 ops/auto-trade/install/ 已入库, 已装云上并启用
#         2026-12-05 01:46, 早于 12-08 开 AUTO_EXEC; 登记先行→安装落地之间云上巡检的已知
#         时间窗漂移告警窗口已随安装结束, 见 docs/deploy/systemd-units-20260912.md §2.46)。
# 这些 unit 只在云上 systemd 存在, 模板由 %i 实例化驱动, 没有「固定时点 → 单行任务」
# 的一一映射(模板含 @, 多个 timer 指向同一模板的不同实例),不能塞进 UNIT_REGISTRY
# (ops_monitor.UNIT_RE 只认 trade-*.service 且每个 row 要独立 task/时点),
# 否则执行统计/覆盖数/自监控口径全被污染。但它们必须与「文档生成源 + 云上快照」同批登记,
# 否则会发生 #309/#310 同类静默漂移(巡检看不见云上多出来的 unit)。
# 消费方: check_unit_registry_drift(并入 .service 集做对称差) / ops_schedule_contract(从日程合同剔除) /
#         ops_monitor.load_cloud_managed_units(并入 allowed, 消 extra 误报)。
CLOUD_MANAGED_UNITS = [
    "trade-sim-trade@.service",
    "trade-sim-trade-buy-fill.timer",
    "trade-sim-trade-sell-order.timer",
    "trade-sim-trade-settle.timer",
    "trade-sim-trade-signal.timer",
    "trade-nextday-exec@.service",
    "trade-nextday-exec@place.timer",
    "trade-nextday-exec@confirm.timer",
    "trade-nextday-exec@tail.timer",
    "trade-nextday-exec@sell.timer",
    "trade-nextday-exec@summary.timer",
    "trade-sell-due-reminder.service",
    "trade-sell-due-reminder.timer",
    "trade-sim-reconcile.service",
    "trade-sim-reconcile.timer",
    "trade-exec-timer-watch.service",
    "trade-exec-timer-watch.timer",
    # 2026-12-10 R2 免费额度护栏(用户拍板:老账号 2 桶合计 + 新账号单桶判 10GB 免费额度):
    # 云上专属巡检型 unit(每日 08:07 + 20:55 只读 LIST), 无「固定业务时点→任务统计」映射,
    # 同 exec-timer-watch 口径不入 UNIT_REGISTRY(防污染执行统计/覆盖数), 但必须与
    # 文档生成源 + 云上快照同批登记(docs/deploy/systemd-units-20260912.md §2.47)。
    "trade-r2-capacity-guard.service",
    "trade-r2-capacity-guard.timer",
    # 2026-12-14 仿真交易成交看门狗(#391): 每 15 分钟只读 sim_trade.db 水位后新成交,
    # 有新成交 notify 直发一封/无新成交零输出, 替代主会话巡检(用户 2026-12-14 拍板)。
    # 同 exec-timer-watch/r2-capacity-guard 口径: 巡检型 unit, 无「固定业务时点→任务统计」
    # 映射, 不入 UNIT_REGISTRY(防污染执行统计/覆盖数), 与文档生成源 §2.48 + 安装包
    # ops/sim-fill-watch/install/ 同批登记。
    "trade-sim-fill-watch.service",
    "trade-sim-fill-watch.timer",
]

# 日志侧可解析的任务(=旧 19 行: 17 TASKS + 2 EXTRA), 用于 log 口径回滚与覆盖数。
LOG_TASKS = {t["task"] for t in TASKS} | {m["task"] for m in EXTRA_MARKER_SCANS}
_UNIT_BY_TASK = {r["task"]: r["unit"] for r in UNIT_REGISTRY}

# launchctl print "last exit code = N" 行（N 可为 143/0/1/None，None 显 "last exit code = (none)"）
_LAUNCHCTL_LAST_EXIT_RE = re.compile(r'last exit code = \(?(-?\d+|none)\)?', re.IGNORECASE)

# 第4盲区修复(2026-07-27): log 异常关键词扫描
# 根因: intraday_snapshot.py _export_affected_json 抛 AttributeError 被 try/except 吞,
# 脚本 exit=0,监控只看 exit code 漏报 3 天。log 里有 Traceback/异常类名痕迹,
# 关键词扫描能抓到。
# 关键词设计原则: 精确匹配,避免"失败""Error"宽泛误报:
#   - Python Traceback 标志行(每次未捕获异常必带)
#   - Python 异常类名 + 冒号(标准打印格式 "ExceptionName: msg"),
#     \b 词边界 + \s*: 确保 "Exception handler" 等正常文本不误配
#   - 系统级致命错误(FATAL/panic/segfault/core dumped,libmini_racer crash 场景)
#   - bash/git 明确失败标志(精确字符串,非泛化"失败")
ANOMALY_RE = re.compile(
    r'Traceback \(most recent call last\)'
    r'|\b(?:AttributeError|TypeError|ValueError|KeyError|IndexError|ImportError|'
    r'ModuleNotFoundError|NameError|SyntaxError|RuntimeError|StopIteration|'
    r'ZeroDivisionError|RecursionError|FileNotFoundError|PermissionError|'
    r'OSError|IOError|NotImplementedError|OverflowError|MemoryError|SystemError|'
    r'UnicodeError|UnicodeDecodeError|UnicodeEncodeError|ConnectionError|TimeoutError|'
    r'JSONDecodeError|Exception)\s*:'
    r'|FATAL\b|panic:|Segmentation fault|core dumped'
    r'|✗\s*R2_UPLOAD_TIMEOUT'
    r'|✗\s*R2 上传(?:失败|异常)'
    r'|✗\s*\[fetch_news\]\s*(?:R2/staticdata 同步超时|同步上线异常)'
)

# 第4盲区修复补丁(2026-07-29): push 失败类关键词单独处理,避免 deploy.sh 内置
# fetch+rebase+重试机制自愈后仍误报。
# 根因: deploy.sh push 失败 -> rebase origin/main -> 重试 push 成功 打
#   "✓ rebase + 重试 push 成功"(deploy.sh L288)或"✓ push 成功"(L303)。
#   旧逻辑 ANOMALY_RE 含 "error: failed to push" 命中即报,不认后续成功标记,
#   致 lab_auto 7-28 19:02 自愈后仍 log_anomaly=True 误报 active 至今。
# 修复: push 失败命中后,若同窗口出现成功标记,判已恢复不报;无成功标记才报真实失败。
# (futures_backfill 7-28 21:00 rebase abort 无成功标记,仍报 True=正确)
PUSH_FAIL_RE = re.compile(
    r'error: failed to push'
    r'|error: cannot rebase'
    r'|!\s*\[remote rejected\]'
)
# deploy.sh / update_lab.sh 的 push 成功标记(同运行窗口出现即判 push 失败已恢复)
PUSH_SUCCESS_RE = re.compile(
    r'✓ rebase \+ 重试 push 成功'
    r'|✓ push 成功'
    r'|✓ git push'
    r'|视为幂等成功'
)

# Fix A(2026-09-23): multiprocessing 子进程正常退出时清理 semaphore 的噪音。
# 现象: backfill_evening 日志出现 "Exception ignored in: <Finalize object, dead>"
#   + Traceback + "FileNotFoundError: [Errno 2]"(进程已退出、sem 已被回收的正常清理),
#   任务本身成功,但被 ANOMALY_RE 的 Traceback/FileNotFoundError 命中 → 每天假告警。
# 判定: ANOMALY 命中行向上回溯,若存在 "Exception ignored in: <Finalize object, dead>"
#   行且其间只有 Traceback/缩进帧/异常类名行(无普通日志) → 属该噪音块,不报。
# 注意口子不开大: 真实 Traceback / 真实 FileNotFoundError(非清理链)仍报。
FINALIZER_NOISE_START_RE = re.compile(r'Exception ignored in: <Finalize object, dead>')

# Fix C(2026-09-24, 用户拍板"自愈识别"方案): 普通 TASKS 路径通用自愈识别(吸收原
#   Fix B nextday_gap_check 特例——gap 的「第 N 次」行本身是 ⚠ 瞬态/重试行, 同窗口
#   重试成功标记即对应成功行, 落入下方通用规则, 无需分错误类型(⚠ 前缀=脚本明示
#   可重试瞬态, 删 TRANSIENT_NET_ERR_RE 的 ConnectionError/TimeoutError 限定)。
# P2-2 尾部 R2 失败保护(reviewer S8): ⚠ PUT xxx attempt N 失败(ConnectionError...)
#   是 upload 形态, 通用规则要求「同 basename 的 ✓ 成功行」才自愈——真失败无 ✓ boot.json
#   不会自愈, 照报; Fix B 旧的「命中行含拉开盘价失败」限定由 basename 匹配天然挡住。
# 根因(2026-09-23 turnover_backfill 假 SEVERE): upload_r2.py 重试链打
#   `⚠ PUT data/boot.json attempt 1 失败(TimeoutError: ...), 1s 后重试`, 下一行即
#   `[28/28] ✓ boot.json` 上传成功, 任务 exit=0; 但旧逻辑 ANOMALY_RE 命中即报不认
#   后续成功行, 22:15(任务还在跑、窗口无结束行)就首报 SEVERE 发邮件+飞书。
# 判定链(命中 ANOMALY_RE 的行, 见 scan_log_anomaly 完整注释):
#   ① 非 ⚠ 瞬态行(Traceback/异常类名/✗/FATAL, 无重试语义) → 照旧首报
#   ② ⚠ 瞬态行(TRANSIENT_WARN_LINE_RE: ⚠ + attempt N / 第N次重试):
#       a) 同窗口内该行之后出现对应成功行(同 basename ✓ 上传成功 / gap 重试成功标记)
#          → 判已自愈, 不报
#       b) 或任务 last_exit==0(权威退出码) → 判已自愈, 不报
#       c) 任务在跑(last_exit=None, 窗口无结束行)且无对应成功行 → 结局未定论,
#          severity=degrade 交 monitor 连续 N 轮缓冲, 不首报 SEVERE(22:15 假报根因=
#          把进行中的显式瞬态行当终局失败)
#       d) 任务已结束且 last_exit!=0(或出现 ✗ 行)且无对应成功行 → 真失败,
#          severity=critical 首报
# 为什么不漏真事故: 真失败三路径仍首报——(i) ✗/FATAL 行命中 ANOMALY_RE 走①;
#   (ii) 结束行 exit!=0 走②d, 任务一结束下轮必报(零延迟=任务结束时即告警;
#   22:15 场景任务 22:17 exit=0 是自愈非失败, 22:30 monitor 会判自愈不报);
#   (iii) 任务在跑但持续无成功行走②c 缓冲, 连续 3 轮(45min)仍无成功→SEVERE
#   (卡死/持续失败兜底)。显式瞬态行本身不再是异常终局。
# 瞬态/重试行: `  ⚠ PUT data/boot.json attempt 1 失败(TimeoutError: ...), 1s 后重试`
#   (upload_r2.py L401, 网络异常重试)/ `  ⚠ PUT key HTTP 500 attempt 1, 1s 后重试`
#   (L386, 5xx 重试, 命中者为不含异常类名故仅 attempt 采样)/
#   `[nextday_gap_check] ⚠ 第 N 次拉开盘价失败: ...`(gap 内置重试)。
TRANSIENT_WARN_LINE_RE = re.compile(
    r'⚠\s+.*?(?:attempt\s+\d+|第\s*\d+\s*次)'
)
# ⚠ 瞬态行的上传对象 key(⚠ PUT data/boot.json attempt 1 ... → data/boot.json)。
# 用 basename 匹配对应成功行(成功行印 rel 省略 "data/" 前缀, 防「其他文件成功
# 掩盖本文件失败」——⚠ PUT data/B.json 后出现 ✓ A.json 不算 B 自愈)。
UPLOAD_KEY_RE = re.compile(r'⚠\s+(?:PUT|HEAD)\s+(\S+)\s+')
# gap 内置重试成功标记(2006-09-23 Fix B 原内容, 吸收为非 upload 形态的成功行判定)
GAP_RETRY_SUCCESS_RE = re.compile(
    r'\[nextday_gap_check\] ✓ 重试成功'
    r'|\[nextday_gap_check\] +✓ \d+ 正常 open='
    r'|\[nextday_gap_check\] 执行日 \S+ 全部 \d+ 笔无伪跳空, 无标记'
)


def launchctl_last_exit(label: str | None) -> int | None:
    """读任务最近一次运行的**真实退出码**(平台分支 mac/linux)。

    云上(systemd timer)没有 launchctl, 旧代码调 launchctl 必然失败返回 None,
    回退 L491 启发式「pending_start age>3h 猜 exit=143」→ 所有跑超 3h 任务误报
    143 假 SIGTERM。而云上 systemd TimeoutStartSec=0 根本不杀(journal 实证
    `Deactivated successfully`, 退出码 0)。2026-09-22 治误报(根因修)。

    - macOS: 调 `launchctl print gui/UID/label` 读真实 last exit code。
    - Linux(systemd): 调 `systemctl show` 读 ExecMainCode/ExecMainStatus:
        LoadState != "loaded"(unit 不存在) -> None(未知, 不猜)
        ExecMainCode=1(CLD_EXITED)      -> ExecMainStatus=真实退出码
        ExecMainCode=2/3(信号杀/dump)    -> 128+ExecMainStatus(对齐 launchd 143=SIGTERM 15)
        其他(从未跑/调用失败)            -> None(降级为「未知」, 不猜 143)

    返回 int 退出码(0=成功,非0=失败如 143=SIGTERM, 1=脚本异常)。
    label 为 None/空、读不到真实码、任务从没跑过(ExecMainCode=0 或 None)时返回 None。
    用途: pending_start(有 start 无 end, 崩在结束行前)时 systemd/launchd 记录真实退出码
    (含 143 / exit=1 / exit=0), 优先用真实码消除误报(云上跑超3h 正常退出被猜 143)。
    """
    if not label:
        return None
    if sys.platform.startswith("linux"):
        return _systemd_last_exit(label)
    # macOS: launchctl print
    try:
        result = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    m = _LAUNCHCTL_LAST_EXIT_RE.search(result.stdout)
    if not m:
        return None
    val = m.group(1).lower()
    if val == "none":
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _label_to_systemd_unit(label: str) -> str | None:
    """launchd label -> systemd unit 名(云上实际 unit, 与 self_heal.sh 同映射)。

    规律: launchd label `com.trade.update-all` -> 云上 systemd unit `trade-update-all.service`。
    映射失败(不以 com.trade. 开头)返回 None(视为无法定位, 降级「未知」不猜 143)。
    """
    if not label or not label.startswith("com.trade."):
        return None
    return label.replace("com.trade.", "trade-", 1) + ".service"


def _systemd_last_exit(label: str) -> int | None:
    """systemd 读真实退出码(Linux 分支)。unit 不存在/从未跑/读不到 -> None(未知)。"""
    unit = _label_to_systemd_unit(label)
    if not unit:
        return None
    try:
        # 一次 get-properties 抓三属性(带属性名前缀 key=value, 免 --value 输出顺序依赖)
        r = subprocess.run(
            ["systemctl", "show", unit, "-p", "LoadState", "-p", "ExecMainCode",
             "-p", "ExecMainStatus"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return None
    if r.returncode != 0:
        return None
    props = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k.strip()] = v.strip()
    if props.get("LoadState") != "loaded":
        return None  # unit 不存在: 降级「未知」, 不猜 143
    code, status = props.get("ExecMainCode"), props.get("ExecMainStatus")
    try:
        ec = int(code) if code not in (None, "") else None
        es = int(status) if status not in (None, "") else None
    except ValueError:
        return None
    if ec == 1 and es is not None:   # CLD_EXITED: 真实退出码
        return es
    if ec in (2, 3) and es is not None:  # CLD_KILLED/CLD_DUMPED: 128+signal 对齐 launchd 143
        return 128 + es
    return None  # 从未跑(ec=0)/缺字段: 未知


def _unit_active_state(label: str | None) -> str | None:
    """读 unit 的 ActiveState(仅 Linux systemd; 供 #228 M1 判「unit 是否仍在跑」)。

    「unit 非运行态」是 M1「轮次未收尾」判定的元素②: 日志显示轮次已开始且无收尾标记,
    但 unit 若仍在 active/activating/reloading, 说明本轮还在跑(正常短跑/慢跑), 不该报。
    返回 'active'/'activating'/'inactive'/'failed' 等; 读不到 → None(调用方退化纯 age 判据)。

    ⚠️ #223-4 教训(2026-10-07): `systemctl show <不存在的 unit>` **不报错**, 会回填编译期
    默认值(ActiveState=inactive) ⇒ 若只看 ActiveState 会把「探测不到」误当「已停」→ 误报。
    故必须先核 LoadState=='loaded' 才采信 ActiveState(与 _systemd_last_exit 同款护栏)。
    """
    if not label or not sys.platform.startswith("linux"):
        return None
    unit = _label_to_systemd_unit(label)
    if not unit:
        return None
    try:
        r = subprocess.run(
            ["systemctl", "show", unit, "-p", "LoadState", "-p", "ActiveState"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return None
    if r.returncode != 0:
        return None
    props = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k.strip()] = v.strip()
    if props.get("LoadState") != "loaded":
        return None  # unit 不存在/探测不到: 不猜运行态, 退化纯 age 判据
    return props.get("ActiveState") or None


def _finalizer_noise_ranges(lines: list, lo: int, hi: int) -> list:
    """在 [lo, hi) 行区间内找所有 multiprocessing finalizer 清理噪音块(Fix A)。

    噪音块结构(约 8 行, 实证 2026-09-22 backfill_evening):
        Exception ignored in: <Finalize object, dead>
        Traceback (most recent call last):
          File ".../multiprocessing/util.py", line 227, in __call__
            ...
          File ".../multiprocessing/synchronize.py", line 87, in _cleanup
            sem_unlink(name)
        FileNotFoundError: [Errno 2] No such file or directory
    切块方式(精确, 不回溯, 防噪音块后紧跟真实异常被误吞):
      起点 = "Exception ignored in: <Finalize object, dead>" 行;
      向后吃 Traceback/缩进帧/代码行(这些行本身非 ANOMALY 命中, 但属于块结构);
      吃到第一个异常类型行(无缩进 "FileNotFoundError: ...")为块结束(该行也属于块);
      额外要求块内至少一帧含 "multiprocessing/" —— 证明是清理链而非普通真实异常
      (真实异常帧路径如 intraday_snapshot.py 不含)。
    返回 [(start_idx, end_idx_exclusive), ...]。
    """
    ranges = []
    i = lo
    while i < hi:
        if FINALIZER_NOISE_START_RE.search(lines[i]):
            start = i
            i += 1
            # 向后吃 Traceback / 缩进帧 / 缩进代码行
            while i < hi:
                lk = lines[i]
                if lk.startswith((" ", "\t")) or lk.strip().startswith("Traceback"):
                    i += 1
                    continue
                break
            # i 应指向异常类型行(无缩进 "FileNotFoundError: ...")
            if i < hi and re.match(r"^[A-Za-z_][A-Za-z0-9_.]*Error:", lines[i].strip()):
                block = lines[start:i + 1]
                # 块内含 multiprocessing 帧 = 确认是清理链, 才算噪音块
                if any("multiprocessing/" in b for b in block):
                    ranges.append((start, i + 1))
                    i += 1
                    continue
            # 不构成噪音块(非清理链/结构不符): 从起点后一行继续找
            i = start + 1
        else:
            i += 1
    return ranges


def _in_finalizer_noise(ranges: list, idx: int) -> bool:
    """命中行 idx 是否落在任一 finalizer 清理噪音块区间内(Fix A)。"""
    return any(a <= idx < b for a, b in ranges)


# 2026-10-09 #240 ①: multiprocessing 子进程 spawn 期 semaphore 重建失败的
# 「无锚 Traceback」变体(实证 2026-10-08 backfill_evening 21:00 轮真实 log):
#   Traceback (most recent call last):
#     File "<string>", line 1, in <module>
#     File ".../multiprocessing/spawn.py", line 122, in spawn_main
#     ...
#       self._semlock = _multiprocessing.SemLock._rebuild(*state)
#   FileNotFoundError: [Errno 2] No such file or directory
# 与 Fix A 的 finalizer 块**同根**(进程退出期 semaphore 已被 unlink),但没有
# "Exception ignored in: <Finalize object, dead>" 锚行 → Fix A 切块器漏过,
# 被 ANOMALY_RE 当真实异常上报(2026-10-08 R5 误报根因)。判据取「帧路径全基础设施
# + canonical sem_unlink 文案」双闸, 零开口:任何带应用帧的真实 Traceback 照报。
MP_INFRA_FRAME_RE = re.compile(r'^\s*File "([^"]+)", line \d+')
MP_SEMUNLINK_ERR_RE = re.compile(
    r'^(?:FileNotFoundError|OSError): \[Errno 2\] No such file or directory$')


def _is_mp_infra_frame(path: str) -> bool:
    """帧路径是否属「multiprocessing 基础设施」(stdlib 无路径 "<string>" 或 multiprocessing/)。"""
    return path == "<string>" or "multiprocessing/" in path


def _mp_infra_traceback_ranges(lines: list, lo: int, hi: int) -> list:
    """识别「无 Finalize 锚行」的 multiprocessing 基础设施 Traceback 噪音块(#240 ①)。

    切块: 起点 = 裸 "Traceback (most recent call last):" 行; 向后吃帧行(File "…")
    与缩进代码行/^^^ 行; 吃到第一个无缩进行(异常类型行)结束。
    三重判据(任一不满足 = 不判噪音 → 保留正常上报, 零误吞真故障):
      ① 帧路径**全部**基础设施(multiprocessing/… 或 "<string>") —— 无任何应用帧;
      ② 至少 2 帧 —— 单帧 "<string>" 不足以证明是 spawn 链;
      ③ 终止异常行 == canonical semaphore 清理失败文案(FileNotFoundError/OSError
         + "[Errno 2] No such file or directory", 且**不带路径** —— 带路径的是
         真实的文件缺失故障, 照报)。
    返回 [(start_idx, end_idx_exclusive), ...]。
    """
    ranges = []
    i = lo
    while i < hi:
        if lines[i].strip() != "Traceback (most recent call last):":
            i += 1
            continue
        frames = []
        j = i + 1
        while j < hi:
            lk = lines[j]
            m = MP_INFRA_FRAME_RE.match(lk)
            if m:
                frames.append(m.group(1))
                j += 1
                continue
            if lk.startswith((" ", "\t")):  # 源码行 / ^^^ 指示行
                j += 1
                continue
            break
        if j < hi and len(frames) >= 2 and all(_is_mp_infra_frame(p) for p in frames) \
                and MP_SEMUNLINK_ERR_RE.match(lines[j].strip()):
            ranges.append((i, j + 1))
            i = j + 1
            continue
        i += 1
    return ranges


def _retry_self_healed(window_lines: list, idx: int) -> bool:
    """⚠ 瞬态命中行(idx)之后是否存在**对应成功行** → 判该重试已自愈(Fix C)。

    对应关系 vs 任意成功行:
    - upload 形态(⚠ PUT/HEAD <key> attempt N ...): 要求同 basename 的 ✓ 行
      (如 `[28/28] ✓ boot.json`)。⚠ PUT data/B.json 后出现 ✓ A.json 不算
      B 自愈——防「重试链真失败的 key 被其他文件的成功掩盖」(P2-2, reviewer S8)。
      basename 匹配: 失败行 key="data/boot.json", 成功行印 "boot.json"(rel 去 data/),
      取 key 尾部段比对(∩ "\b" 词边界防 boot.json2 误配)。
    - 非 upload 形态(如 nextday_gap_check `⚠ 第 N 次拉开盘价失败`): key 提取不到,
      要求 GAP_RETRY_SUCCESS_RE 的重试成功标记(⚠ 前缀本身就是"可重试瞬态"声明,
      该形态在 gap 日志只来自 _fetch_opens 重试链)。
    """
    m = UPLOAD_KEY_RE.search(window_lines[idx])
    if m:
        base = m.group(1).split("/")[-1]
        for line in window_lines[idx + 1:]:
            if re.search(r'^\s*(?:\[[\d/]+\]\s*)?✓\s*' + re.escape(base) + r'\b', line):
                return True
        return False
    return any(GAP_RETRY_SUCCESS_RE.search(line) for line in window_lines[idx + 1:])



# 主源异常不等于就绪失败；只认生产者的确切降级行，不能泛化忽略 ConnectionError。
NEXTDAY_END_RECORD_RE = re.compile(
    r'=== (nextday_gap_check\.sh) 结束 ' + _TS + r'(?: 退出码=(\d+))? ===')
NEXTDAY_PRIMARY_FALLBACK_RE = re.compile(
    r'\s*\[就绪闸\] 主源 fund_etf_spot_em 失败\([A-Za-z_][\w.]*: .+\), 全量走双源兜底')
NEXTDAY_PLAN_RE = re.compile(
    r'\[nextday_gap_check\] 执行日 (\d{8}) 计划内 ETF=(\d+): (\[.*\])')
NEXTDAY_PRICED_RE = re.compile(
    r'\[nextday_gap_check\] +(?:✓ (\d+) 正常|✗ (\d+) 伪跳空剔除) '
    r'open=(\S+) sig_close=(\S+) gap=\S+%')


def _nextday_fallback_healed_lines(lines: list, start_idx: int, last_exit: int | None) -> set:
    """返回本轮全部目标真价就绪后可降级的主源行索引；缺任一证据仍走原告警。

    gap-check 的部分缺价路径也可能 exit0，因此须逐代码核齐有限正价，且结果晚于
    最后一次主源降级。须有明确live模式，不从历史/干跑未标模式推断生产恢复。
    核验原始start到EOF：首个伪END后的真实缺价/真END也必须可见。
    """
    window_lines = lines[start_idx:]
    if last_exit != 0 or not window_lines:
        return set()
    start = START_RE.fullmatch(window_lines[0])
    if not start or start.group(1) != "nextday_gap_check.sh" or not re.fullmatch(
            r'=== nextday_gap_check\.sh 结束 ' + _TS + r' 退出码=0 ===', window_lines[-1]):
        return set()
    # 嵌套轮次/注入价/缺价都不足以证明本轮全部计划目标真实就绪。
    if any(START_RE.fullmatch(line) or END_RE.match(line)
           for line in window_lines[1:-1]) or any(
            token in line for line in window_lines
            for token in ("--test-open", "DRY-RUN", "开盘价未取得", "就绪闸 FAIL")):
        return set()
    degraded = {i for i, line in enumerate(window_lines)
                if NEXTDAY_PRIMARY_FALLBACK_RE.fullmatch(line)}
    plans = [(i, m) for i, line in enumerate(window_lines)
             if (m := NEXTDAY_PLAN_RE.fullmatch(line))]
    if not degraded or len(plans) != 1:
        return set()
    plan_idx, plan = plans[0]
    day, count, raw_codes = plan.groups()
    modes = [(i, line) for i, line in enumerate(window_lines)
             if line.startswith("[nextday_gap_check] 执行模式=")]
    if len(modes) != 1 or modes[0][0] >= plan_idx or modes[0][1] != (
            f"[nextday_gap_check] 执行模式=live 执行日={day}"):
        return set()
    try:
        codes = ast.literal_eval(raw_codes)
    except (ValueError, SyntaxError):
        return set()
    if not isinstance(codes, list) or not codes or any(
            not isinstance(code, str) or not re.fullmatch(r'\d{6}', code) for code in codes):
        return set()
    targets = set(codes)
    if len(codes) != len(targets) or str(len(codes)) != count or plan_idx >= min(degraded):
        return set()
    ready = set()
    excluded = False
    completed = False
    for line in window_lines[max(degraded) + 1:-1]:
        priced = NEXTDAY_PRICED_RE.fullmatch(line)
        if priced:
            code = priced[1] or priced[2]
            try:
                prices = (float(priced[3]), float(priced[4]))
            except ValueError:
                return set()
            if completed or code not in targets or code in ready or not all(
                    math.isfinite(price) and price > 0 for price in prices):
                return set()
            ready.add(code)
            excluded = excluded or bool(priced[2])
        elif line == f"[nextday_gap_check] 执行日 {day} 全部 {count} 笔无伪跳空, 无标记":
            if excluded or ready != targets:
                return set()
            completed = True
        elif excluded and line.startswith("[nextday_gap_check] 落盘完成: "):
            if ready != targets:
                return set()
            completed = True
    return degraded if completed and ready == targets else set()


def _nextday_run_start(lines: list, native: dict | None) -> int | None:
    """日志只能证明配对深度；仅当前systemd唯一轮次可隔离未收尾的历史崩溃。"""
    start_idx, depth, starts, ambiguous = None, 0, [], False
    for i, line in enumerate(lines):
        begin = START_RE.fullmatch(line)
        if begin and begin[1] == "nextday_gap_check.sh":
            starts.append((i, begin[2]))
            # 同名嵌套后END归属无法认证；只有下面的native证明能隔离新轮次。
            ambiguous = ambiguous or depth > 0
            if depth == 0 and not ambiguous:
                start_idx = i
            depth += 1
        elif NEXTDAY_END_RECORD_RE.fullmatch(line) and depth:
            depth -= 1
    if not native or not starts:
        return start_idx
    ns, ne = native.get("start"), native.get("exit")
    if (native.get("source") != "systemd" or native.get("unit") != "trade-nextday-gap-check.service"
            or native.get("load_state") != "loaded" or not native.get("invocation_id")
            or native.get("code") != 0 or native.get("result") != "success"
            or native.get("exec_code") != 1 or native.get("exec_status") != 0
            or native.get("active_state") != "inactive"
            or not isinstance(ns, datetime) or not isinstance(ne, datetime) or ns >= ne):
        return start_idx
    try:
        candidates = [(i, datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")) for i, ts in starts]
        candidates = [(i, ts) for i, ts in candidates if ns <= ts <= ne]
        end = NEXTDAY_END_RECORD_RE.fullmatch(lines[-1])
        # 多候选(包括同秒)/后续新start/缺真实end：不能把某个内层冒充新native轮次。
        if (len(candidates) == 1 and candidates[0][0] == starts[-1][0] and end
                and candidates[0][1] <= datetime.strptime(end[2], "%Y-%m-%d %H:%M:%S") <= ne):
            return candidates[0][0]
    except ValueError:
        pass
    return start_idx


def scan_log_anomaly(log_path: Path, script: str, mode: str,
                     last_exit: int | None = None, *, nextday_native: dict | None = None,
                     execution_evidence: dict | None = None) -> dict | None:
    """扫描 log 文件最近一次运行窗口内的异常关键词(第4盲区修复)。

    根因场景: intraday_snapshot.py 的 _export_affected_json 抛 AttributeError 被
    try/except 吞掉,脚本仍 exit=0,监控只看 exit code 漏报 3 天。log 里有
    Traceback/异常类名痕迹,关键词扫描能抓到。

    切窗口方式(避免历史 Error 误报): 找最后一个 start 行行号 -> 找其后第一个
    end 行行号 -> 扫 [start_line, end_line) 之间所有行。只扫本次运行时段的 log,
    不依赖行内时间戳(中间过程行多无时间戳,靠 start/end 标记切窗口最稳)。
    若无 end(进行中或被 SIGTERM 杀),扫到文件末尾(本次运行的所有输出)。

    Args:
        log_path: log 文件路径
        script: standard 模式的脚本名 regex(如 "intraday_snapshot.sh")
        mode: "standard" 或 "etf_nt"
        nextday_native: 可选的本次systemd终态，仅nextday接受。唯一原生start/end可排除
          旧崩溃；无native/多候选则按原始配对深度保留外层，不从日志猜重启。
        last_exit: 本轮最终退出码(None=进行中/读不到)。2026-08-24 push 冲突降噪用:
          push 失败类命中时仅 last_exit 非 0 才报——deploy.sh 内置 fetch+rebase+重试
          自愈后 exit=0,但成功标记文案随脚本演化漂移(PUSH_SUCCESS_RE 四个串不含
          backfill 实际输出「[backfill] ✓ 补采+重算+推送完成」,2026-08-05~08-10
          16 条 self-healed 假警报实证),exit code 是权威判据。

    Returns:
        ({"keyword": ..., "line": ...}|None, skip_count): 二元组。
        skip_count = 该运行窗口内 SKIPPED_LOCKED(R2 上传锁被占用跳过本轮)出现次数,
        独立于 log_anomaly 标注——skip 是设计让路(下轮/兜底链重试), 不算失败不上 SEVERE,
        但给出独立计数供 schedule_stats 前端/巡检观察(2026-09-24 P2-2 硬化)。
    """
    _resolved = _resolve_log(log_path)
    if _resolved is None:
        return None, 0
    try:
        with _open_log_text(_resolved) as _f:
            lines = _f.read().splitlines()
    except Exception:
        return None, 0

    # nextday 边界必须是独立记录，异常正文中的同名字样不是wrapper。
    nextday = mode == "standard" and re.fullmatch(script, "nextday_gap_check.sh") is not None
    # nextday使用配对深度/可验证native轮次；其它任务保持最后start规则。
    last_start_idx = None
    if nextday:
        last_start_idx = _nextday_run_start(lines, nextday_native)
    elif mode == "etf_nt":
        for i in range(len(lines) - 1, -1, -1):
            if ETF_START_RE.search(lines[i]):
                last_start_idx = i
                break
    else:
        for i in range(len(lines) - 1, -1, -1):
            m = START_RE.search(lines[i])
            if m and re.fullmatch(script, m.group(1)):
                last_start_idx = i
                break
    if last_start_idx is None:
        return None, 0  # log 里无 start 行,无法切窗口

    # nextday须保留原始尾部的全部歧义/真错误；其它任务仍扫至首end或EOF。
    end_idx = len(lines)
    if mode == "etf_nt":
        for i in range(last_start_idx + 1, len(lines)):
            if ETF_DONE_RE.search(lines[i]):
                end_idx = i + 1
                break
    elif not nextday:
        for i in range(last_start_idx + 1, len(lines)):
            m = END_RE.search(lines[i])
            if m and re.fullmatch(script, m.group(1)):
                end_idx = i + 1
                break

    # 扫描 [last_start_idx, end_idx) 之间所有行,返回首个命中
    # 2026-07-29 修复: push 失败类(error: failed to push / error: cannot rebase /
    #   ! [remote rejected]) 特殊处理--deploy.sh 内置 fetch+rebase+重试机制,
    #   push 失败后 rebase 重试成功会打 "✓ rebase + 重试 push 成功" / "✓ push 成功"
    #   等标记。若同窗口出现成功标记,判已恢复不报;无成功标记才报真实失败。
    #   其他关键词(Traceback/异常类名/FATAL)逻辑不变,命中即报。
    window_lines = lines[last_start_idx:end_idx]
    # P2-2(2026-09-24): SKIPPED_LOCKED 独立计数——skip=设计让路(锁忙下轮重试)不上 SEVERE,
    # 但命中次数需可观察(intraday 每轮都可能撞 deploy 锁, 连 skip 多轮=收盘版可能上不了 R2)。
    skip_count = sum(1 for _l in window_lines if "SKIPPED_LOCKED" in _l)
    # 保留真实skip次数；另附同轮恢复证据，供消费者停止累计“连续未上传”。
    # 必须同轮最后一次skip之后完成两站逐字节核验且最终exit0。
    if execution_evidence is not None:
        execution_evidence["r2_skip_recovered"] = False
    if (skip_count and mode == "standard" and re.fullmatch(script, "overfit_monitor.sh")
            and type(last_exit) is int and last_exit == 0):
        last_skip = max(i for i, line in enumerate(window_lines) if "SKIPPED_LOCKED" in line)
        if any(re.fullmatch(r"overfit 发布已核验: 主/ext \d{4}-\d{2}-\d{2} \d{2}:\d{2}，两站逐字节一致", line)
               for line in window_lines[last_skip + 1:]):
            if execution_evidence is not None:
                execution_evidence["r2_skip_recovered"] = True
    nextday_healed = (_nextday_fallback_healed_lines(lines, last_start_idx, last_exit)
                      if mode == "standard" else set())
    has_push_success = any(PUSH_SUCCESS_RE.search(l) for l in window_lines)
    finalizer_ranges = _finalizer_noise_ranges(lines, last_start_idx, end_idx)
    # #240 ①(2026-10-09): 无 Finalize 锚行的 multiprocessing 基础设施 Traceback
    # 变体同属清理噪音(实证 2026-10-08 backfill_evening 误报), 并入同一噪音区间集。
    finalizer_ranges += _mp_infra_traceback_ranges(lines, last_start_idx, end_idx)
    for i in range(last_start_idx, end_idx):
        # 优先扫非 push 失败类异常(Traceback/异常类名/FATAL):命中即报,不抑制
        m = ANOMALY_RE.search(lines[i])
        if m:
            if i - last_start_idx in nextday_healed:
                print(f"[nextday-fallback-self-heal] {log_path.name} 主源降级，"
                      f"同轮全部计划目标真实价就绪且 exit0 收尾；保留原始降级日志，不报失败")
                continue
            # 主源异常正文含⚠/attempt也不是上传重试；未获正向生产证明不能借旧规则放行。
            if nextday and lines[i].lstrip().startswith("[就绪闸] 主源 fund_etf_spot_em 失败("):
                return {"keyword": m.group(0), "line": lines[i].strip()[:200]}, skip_count
            # Fix A(2026-09-23): multiprocessing finalizer 清理噪音块内命中不报
            # (进程正常退出的清理,偶然语气=异常实际非任务失败)
            if _in_finalizer_noise(finalizer_ranges, i):
                print(f"[finalizer-noise] {log_path.name} 命中行属于 multiprocessing "
                      f"清理噪音, 不报")
                continue
            # Fix C(2026-09-24, 用户拍板"自愈识别"方案, 取代 Fix B 特例): ⚠ 前缀
            # 瞬态/重试行命中 ANOMALY_RE 时, 同窗口该行之后出现**对应成功行**或任务
            # last_exit==0 → 判已自愈不报; 任务在跑(last_exit=None)且无对应成功行 →
            # 结局未定论, severity=degrade 交 monitor 缓冲(22:15 turnover 假报根因=
            # 把进行中的显式瞬态行当终局失败); 任务已结束且 last_exit!=0 且无对应
            # 成功行 → 真失败, severity=critical 首报(零延迟=任务一结束即报)。
            if TRANSIENT_WARN_LINE_RE.search(lines[i]):
                if _retry_self_healed(window_lines, i - last_start_idx):
                    print(f"[retry-self-heal] {log_path.name} ⚠ 瞬态重试行命中但同窗口 "
                          f"该行之后有对应成功行, 判已自愈, 不报")
                    continue
                if last_exit == 0:
                    print(f"[retry-self-heal] {log_path.name} ⚠ 瞬态重试行命中但任务 "
                          f"last_exit=0(权威退出码), 判已自愈, 不报")
                    continue
                if last_exit is None:
                    # 任务还在跑(窗口无结束行)且无对应成功行: 结局未定, 不首报。
                    # ⚠ 是脚本明示"我要重试"的瞬态行, 不是终局失败; 真失败最终体现为
                    # ✗ 行/结束行 exit!=0/无成功行, 任务一结束下轮立即首报, 不漏。
                    print(f"[retry-pending] {log_path.name} ⚠ 瞬态重试行命中但任务在跑 "
                          f"(last_exit=None)且无对应成功行, 未定论, severity=degrade 缓冲")
                    return {
                        "keyword": m.group(0),
                        "line": lines[i].strip()[:200],
                        "severity": "degrade",
                    }, skip_count
                # last_exit != 0: 任务已结束但真失败(⚠ 后无对应成功行 + 退出码非 0)
                print(f"[retry-fail] {log_path.name} ⚠ 瞬态重试行命中但任务结束 "
                      f"last_exit={last_exit} 且无对应成功行, 真失败, 首报")
                return {
                    "keyword": m.group(0),
                    "line": lines[i].strip()[:200],
                    "severity": "critical",
                }, skip_count
            return {
                "keyword": m.group(0),
                "line": lines[i].strip()[:200],
            }, skip_count
        # push 失败类:同窗口有成功标记=已恢复,跳过;无成功标记但最终 exit==0/None 也跳过
        # (2026-08-24 降噪:仅最终 exit!=0 才报。16 条 self-healed 假警报根因=成功标记文案
        # 漂移,exit code 是权威——rebase 自愈成功 exit 必为 0;真失败 exit!=0 照报;
        # None=进行中未定论,等下轮任务结束再判,不提前轰炸)
        mp = PUSH_FAIL_RE.search(lines[i])
        if mp:
            if has_push_success:
                continue  # 已恢复,不报
            if last_exit is None or last_exit == 0:
                print(f"[push-noise] {log_path.name} push 失败关键词命中但最终 "
                      f"last_exit={last_exit}(自愈成功/进行中), 不报")
                continue
            return {
                "keyword": mp.group(0),
                "line": lines[i].strip()[:200],
            }, skip_count
    return None, skip_count


# P1-2 闭环修正(2026-09-24, r2-false-success-rootfix): 真实标记形态核实。
# fetch_news.py 实际打印是 ⚠ 前缀(fetch_news.py L725/732/735: `⚠ [fetch_news] 同步上线异常`、
#   `⚠ [fetch_news] R2 上传 rc=...`、`⚠ [fetch_news] staticdata 同步 rc=...`),gen_daily_brief.py
#   L3089/3091 是 `⚠ R2 上传 rc=...` / `⚠ R2 上传异常`——全是 ⚠ 无 ✗[fetch_news] 前缀。
# 上一轮 EXTRA_MARKER_SCANS 引用全局 ANOMALY_RE(✗\s*\[fetch_news\]...三支)对真实日志
#   grep=0 命中(实测 fetch_news_launchd.log 含 ⚠ [fetch_news] 117 行, ✗ [fetch_news] 0 行),
#   连续异常仍无消费方(悬空未解)。修正: 专属 MARKER_ANOMALY_RE 匹配真实 ⚠ 形态,
#   全局 ANOMALY_RE 保持不动(TASKS 表内任务误报面不扩大)。
MARKER_ANOMALY_RE = re.compile(
    r'⚠\s*\[fetch_news\]\s*(?:同步上线异常|R2 上传 rc|staticdata 同步 rc)'
    r'|⚠\s*R2 上传 rc=\S+|⚠\s*R2 上传异常'
    r'|✗\s*\[fetch_news\]\s*(?:R2|staticdata)(?: 同步超时|同步上线异常)?|同步上线异常'
    r'|R2_UPLOAD_TIMEOUT'
)


def scan_marker_log(log_path: Path, tail_lines: int, round_start_re: re.Pattern | None = None,
                    completion_re: re.Pattern | None = None,
                    round_begin_re: re.Pattern | None = None) -> tuple:
    """轮次作用域扫描 deploy 外生成器日志(gen_daily_brief/fetch_news, P1-1/P1-2 消费补口)。

    这两个任务不在 TASKS 表、无标准 `=== xxx.sh 开始/结束 ===` 行,scan_log_anomaly 窗口
    切不出来返回 (None,0) → 其 R2 上传失败/同步异常标记此前无自动消费方,连续异常无法
    自动发现。此处扫描专属 MARKER_ANOMALY_RE(fetch_news/gen_daily_brief 真实 ⚠/✗ 标记
    形态) + 独立计 SKIPPED_LOCKED 次数。

    【P1-A/P1-B 轮次作用域(2026-09-24 r2 终审收口)】: 旧尾部行数窗口(tail_lines)对
    低频任务滞留严重——fetch_news 30min 一轮每轮约 4-6 行,tail 400 行 ≈ 覆盖 20-40 轮
    ≈ 10-20 小时;标记行一旦滞留窗口内,「窗口里存在该行」就不再等价「本轮发生」:
      ① P1-A: ⚠ [fetch_news] 同步上线异常(设计内降级标记)滞留 → log_anomaly 恒 True,
         monitor 对非瞬时桶任务首次即 SEVERE → 上线即告警、永不恢复(等着随窗口滚出)。
      ② P1-B: SKIPPED_LOCKED 语义=「本轮让路、下轮自愈」,但窗口滞留把「窗口里攒了
         N 行」当「N 轮连续 skip」→ 一次 15min 锁忙 45min 后必 SEVERE、挂 1-2 天。
    → 改为**轮次作用域**: 传入 round_start_re(本轮运行起点标志正则,要求每轮必打),
      从文件末尾反向找最后一个 round_start 命中行,窗口=[该行, 文件末尾) = 最近一轮
      完整运行段。窗口里有标记 ≈ 本轮发生了标记;下一轮成功时新的起点行把旧标记
      挤出窗口,log_anomaly 自动恢复 False(本轮自愈语义)。

    Args:
        log_path: log 文件路径
        tail_lines: 兜底尾部窗口行数(round_start_re 找不到本轮起点时回退使用)
        round_start_re: 本轮起点正则(fetch_news=每轮必打的「已写」行,
            gen_daily_brief=每轮必打的「开始生成」行)。None=纯尾部窗口(旧行为)。

    Returns:
        (anomaly_dict|None, skip_count, round_start_ts|None, completion_seen|None,
         window_round_ts|None)
        前两位与 scan_log_anomaly 同构(anomaly_dict 含 keyword/line/severity)。
        last_run 由调用方(EXTRA_MARKER_SCANS 循环)按 mtime/行内时间戳补充。
        #228 M1(2026-10-07)追加后两位:
          round_start_ts: 本轮「开始标记」(round_begin_re, 缺省=round_start_re)行的时间戳
            (YYYY-MM-DD HH:MM:SS); 尾部窗口内找不到开始标记 → None。
          completion_seen: 本轮作用域(window=[开始标记行, 末尾))内是否出现 completion_re
            (完成/失败标记)。有开始标记时恒为 bool; 无开始标记 → None(未定论)。
          ⇒ 调用方据此得 round_state: no_start / completed / started_unfinished。
        #181race(2026-10-09)追加 window_round_ts:
          拥有当前 skip 窗口那一轮的「开始标记」时间戳 —— 见下方实现注释(轮标识与窗口同源)。
    """
    if _resolve_log(log_path) is None:
        return None, 0, None, None, None
    lines = _read_tail_lines(log_path)
    # ── 既有:异常窗口 = [最后 round_start_re 命中行, 末尾)(P1-A/P1-B 轮次作用域, 语义不动)──
    window = None
    window_start_idx = None
    if round_start_re is not None:
        for i in range(len(lines) - 1, -1, -1):
            if round_start_re.search(lines[i]):
                window = lines[i:]
                window_start_idx = i
                break
    if window is None:
        window = lines[-tail_lines:] if tail_lines and tail_lines > 0 else lines
    skip_count = sum(1 for _l in window if "SKIPPED_LOCKED" in _l)
    # ── #228 M1:轮次完整性(独立窗口, 起点 = round_begin_re; 缺省复用 round_start_re)──
    # 刻意与异常窗口分离: 既有异常窗口逐字不变(§23.7 冻结), M1 另用「开始标记」判
    # 「有开始无收尾」。round_begin_re=None(如 gen_daily_brief)⇒ 两者同一起点。
    _begin_re = round_begin_re if round_begin_re is not None else round_start_re
    round_window = None
    if _begin_re is not None:
        for i in range(len(lines) - 1, -1, -1):
            if _begin_re.search(lines[i]):
                round_window = lines[i:]
                break
    round_start_ts = None
    completion_seen = None
    if round_window is not None:
        _tm = _ROUND_TS_RE.search(round_window[0])
        round_start_ts = _tm.group(1) if _tm else None
        if completion_re is not None:
            completion_seen = any(completion_re.search(_l) for _l in round_window)
    # ── #181race(2026-10-09):「轮标识」= 拥有当前 skip 窗口那一轮的开始标记时间戳 ──
    # 根因(生产样本 docs/ops/181-denoise-prod-sample-20261008.md §5):schedule_monitor 用
    #   EXTRA 任务的 last_run(= 本文件 mtime)当轮去重标识, 而 r2_skip 计数窗口 = [最后
    #   round_start_re(「已写」)行, 末尾) —— 两者**异源**。fetch_news 每轮 `:01/:45:00` 先
    #   flush「轮次开始」(瞬间刷新 mtime), 数十秒后才写「已写」(窗口才前移)。monitor 恰在
    #   `:45` tick 与 `:45` 轮**同秒起跑**时读到「窗口仍指上一轮(含 SKIPPED_LOCKED)、mtime
    #   已是新值」的错配组合 ⇒ 同一真 skip 轮被 +1 两次 = 幻影, 阈值 3 退化为 2(假阳性)。
    # 修向:轮标识锚到**窗口本身**——取窗口起点行(该 round_start 行)**之前或同位**的最后一个
    #   round_begin_re 命中行的时间戳。窗口 = [该 start 行, 末尾) 恒不随新轮起跑前移, 故标识
    #   也恒锚在窗口所属那一轮(新轮的「轮次开始」虽已进入窗口, 但窗口起点仍是上一轮「已写」,
    #   标识仍 = 上一轮)⇒ 同轮 tick 一致, 幻影消除。⚠️ **不可**取「最新 round_begin 行」——
    #   它与 mtime 同瞬刷新, 与窗口同样异源, 幻影依旧(见测试反事实用例)。
    #   gen_daily_brief:round_begin_re=None ⇒ _begin_re=round_start_re(「开始生成」), 起点行
    #   自身即开始标记(同位) ⇒ window_round_ts = 该轮开始生成时间戳, 语义一致。
    #   找不到窗口起点(纯尾部回退) ⇒ None ⇒ 消费端回退 last_run(向后兼容, 行为同改动前)。
    window_round_ts = None
    if _begin_re is not None and window_start_idx is not None:
        for _i in range(window_start_idx, -1, -1):
            if _begin_re.search(lines[_i]):
                _wts = _ROUND_TS_RE.search(lines[_i])
                if _wts:
                    window_round_ts = _wts.group(1)
                break
    anomaly = None
    for _l in window:
        m = MARKER_ANOMALY_RE.search(_l)
        if m:
            # P1-A(2026-09-24 r2 终审): ⚠ [fetch_news] 同步上线异常 / ⚠ R2 上传 rc / ⚠
            # staticdata 同步 rc 是设计内降级标记(日志原文自带「不阻塞」/「兜底」), 不该
            # 首次即 SEVERE → 返回 severity=degrade, monitor 消费端走连续 N 轮缓冲;
            # ✗ 前缀 / R2_UPLOAD_TIMEOUT 是真异常(非静默/超时), severity=critical
            # 维持首次即 SEVERE。
            _sev = "degrade" if _l.strip().startswith("⚠") else "critical"
            anomaly = {"keyword": m.group(0), "line": _l.strip()[:200], "severity": _sev}
            break
    return anomaly, skip_count, round_start_ts, completion_seen, window_round_ts


def _compile_rsre(pattern: str | None) -> re.Pattern | None:
    """把 EXTRA_MARKER_SCANS 的 round_start_re 字符串编译为正则(None=纯尾部窗口)。"""
    if not pattern:
        return None
    try:
        return re.compile(pattern)
    except re.error:
        return None  # 配置写错不崩, 回退尾部窗口


# P2(2026-09-24 r2 终审): 日志无限增长性能债——fetch_news_launchd.log 已 205KB 且每日
# append, read_text 全量读每次 gen_schedule_stats 都扫整文件(O(n) 线性增长)。改为只读
# 尾部 _TAIL_READ_BYTES 字节(覆盖最近一轮完整运行段足够: fetch_news 每轮 4-6 行,
# 512KB ≈ 数万行 ≈ 数百轮; gen_daily_brief 每日 1 轮日志 12KB, 512KB 覆盖近 40 天)。
_TAIL_READ_BYTES = 512 * 1024


def _read_tail_lines(path: Path, n_bytes: int = _TAIL_READ_BYTES) -> list[str]:
    """只读文件尾部至多 n_bytes 字节并拆行(空文件/异常返回 [])。

    边界处理: 若尾部截断落在某行中间, 该行首部不完整——从最后一条完整换行后截断,
    丢弃不完整头行(不影响轮次作用域找「已写/开始生成」等完整标志行)。

    #234 甲5(2026-10-10): 容忍日志被 gzip(.log 缺失 → 回退 .log.gz)。gzip 无法
    seek 尾部, 解压全量后取末 n_bytes(归档日志已不再增长, 解压开销可接受)。
    """
    resolved = _resolve_log(path)
    if resolved is None:
        return []
    truncated = False
    try:
        if resolved.suffix == ".gz":
            with gzip.open(resolved, "rb") as f:
                chunk = f.read()
            if len(chunk) > n_bytes:
                chunk = chunk[-n_bytes:]
                truncated = True
        else:
            with open(resolved, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                if size == 0:
                    return []
                start = max(0, size - n_bytes)
                f.seek(start)
                chunk = f.read()
                truncated = start > 0
    except Exception:
        return []
    text = chunk.decode("utf-8", errors="replace")
    if truncated:
        # 截断可能落在行中: 从第一个换行之后开始, 丢不完整头行
        nl = text.find("\n")
        if nl >= 0:
            text = text[nl + 1:]
    return text.splitlines()


def _iter_lines(path: Path):
    resolved = _resolve_log(path)
    if resolved is None:
        return
    with _open_log_text(resolved) as f:
        for line in f:
            yield line


def parse_standard_detail(path: Path, script: str):
    """标准 .sh 任务(**带结束行字段明细**):返回 (pairs, pending_start, pair_meta)。

    pairs 与旧口径逐元素一致: [(start_dt, end_dt, exit_code, duration_sec), ...]
      - exit_code 仍是「日志主字段 `退出码=`」; 缺失时为 0 —— **保持旧 API 语义**,
        供 self_heal_core.lookup_run_from_logs 等既有消费方零改动(它们只看日志侧)。
      - 新口径「缺退出码不再默认 0」只在 build() 合并 systemd 之后生效。
    pair_meta: 与 pairs 等长, 每项
      {"exit_field": int|None, "deploy": int|None, "collect": int|None,
       "has_exit_code": bool}
      exit_field=None 表示结束行**确实没写** `退出码=`(机制 A 的输入, 不是 0)。

    2026-07-23 修复(根治 schedule 超时被杀致 last_run 错乱):
    1) 不再 break 于首个 pending_start,改 continue 遍历所有 start 取最新 pending。
       (旧 bug:15:05 被杀 + 15:35 在跑,旧逻辑取首个 15:05 当 last_run;
        新逻辑 continue 到 15:35 取最新)
    2) next_start 检测:若首个 end>=start 实际 >= 下一次 start(即 end 属于下一轮),
       说明本次 start 被杀(未写结束行就被 SIGTERM 终止),判为孤儿 pending,
       不消耗该 end(留给下一轮配对)。(旧 bug:被杀 start 偷下一轮 end 致配对错位)
    """
    starts, ends = [], []
    nextday = re.fullmatch(script, "nextday_gap_check.sh") is not None
    for line in _iter_lines(path):
        record = line.rstrip("\r\n") if nextday else line
        m = START_RE.fullmatch(record) if nextday else START_RE.search(line)
        if m and re.fullmatch(script, m.group(1)):
            starts.append(datetime.strptime(m.group(2), "%Y-%m-%d %H:%M:%S"))
            continue
        m = NEXTDAY_END_RECORD_RE.fullmatch(record) if nextday else END_RE.search(line)
        if m and re.fullmatch(script, m.group(1)):
            ts = datetime.strptime(m.group(2), "%Y-%m-%d %H:%M:%S")
            exit_field = int(m.group(3)) if m.group(3) is not None else None
            code = exit_field if exit_field is not None else 0
            deploy = _DEPLOY_FIELD_RE.search(line)
            collect = _COLLECT_FIELD_RE.search(line)
            ends.append((
                ts, code, {
                    "exit_field": exit_field,
                    "deploy": int(deploy.group(1)) if deploy else None,
                    "collect": int(collect.group(1)) if collect else None,
                    "has_exit_code": exit_field is not None,
                },
            ))
    # 双指针配对:每个 start 找首个未消耗的 end>=start 且 end<next_start 且 gap<=3h
    pairs, pair_meta, ei, pending_start = [], [], 0, None
    for i, s in enumerate(starts):
        next_s = starts[i + 1] if i + 1 < len(starts) else None
        while ei < len(ends) and ends[ei][0] < s:
            ei += 1  # 跳过早于该 start 的孤儿 end
        if ei >= len(ends):
            pending_start = s  # 无 end:进行中或被杀,continue 取最新
            continue
        e_ts, e_code, e_meta = ends[ei]
        # end 属于下一轮(e_ts >= next_start) -> 本次 start 被杀(孤儿),不消耗 end
        if next_s is not None and e_ts >= next_s:
            pending_start = s
            continue
        dur = (e_ts - s).total_seconds()
        if 0 <= dur <= MAX_GAP_SEC:
            pairs.append((s, e_ts, e_code, dur))
            pair_meta.append(e_meta)
            ei += 1
        # dur>MAX_GAP_SEC:错位，丢弃该 start 不配对（不消耗 end）
    return pairs, pending_start, pair_meta


def parse_standard(path: Path, script: str):
    """旧 API 包装(返回 2 元组): self_heal_core 等既有消费方零改动。"""
    pairs, pending_start, _meta = parse_standard_detail(path, script)
    return pairs, pending_start


def parse_etf_nt_detail(path: Path):
    """etf_nt(**带结束行字段明细**):返回 (pairs, pending_start, pair_meta)。

    pairs 与旧口径逐元素一致; pair_meta 每项
    {"exit_field": int|None, "deploy": None, "collect": None, "has_exit_code": bool}
      - DONE 行写了 `exit=N` → exit_field=N(显式主字段)
      - 只有 `完成` 无 exit → exit_field=None(不得被当成显式成功)
    2026-07-25: 兼容 "失败 exit=N" fallback 行(collector crash 时 shell 补写),
    解析真实 exit code 而非启发式 143。
    2026-07-25: 同一 pending 内多个 DONE 行取最后一个(覆盖),支持 backfill.sh 在
    collector 完成行后补写最终 DONE 行(带综合 exit code),让 gen_stats 记录真实
    backfill.sh 退出码而非 collector 的 exit=0(collector 成功+deploy 失败场景)。
    """
    pairs, pair_meta, pending, last_done = [], [], None, None
    for line in _iter_lines(path):
        m = ETF_START_RE.search(line)
        if m:
            # 上一个 pending 有 DONE -> 入 pairs(取最后一个 DONE,覆盖 collector 完成行)
            if pending is not None and last_done is not None:
                pairs.append((pending, pending, last_done[0], last_done[1]))
                pair_meta.append(last_done[2])
            pending = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            last_done = None
            continue
        m = ETF_DONE_RE.search(line)
        if m and pending is not None:
            # group(1)=完成/失败, group(2)=duration(可选), group(3)=exit(可选)
            # 不立即 append,记录最后一个 DONE(覆盖),让 backfill.sh 最终 DONE 行生效
            dur = float(m.group(2)) if m.group(2) else 0
            exit_field = int(m.group(3)) if m.group(3) else None
            code = exit_field if exit_field is not None else 0
            last_done = (code, dur, {
                "exit_field": exit_field,
                "deploy": None,
                "collect": None,
                "has_exit_code": exit_field is not None,
            })
    # 处理最后一个 pending
    pending_start = None
    if pending is not None:
        if last_done is not None:
            pairs.append((pending, pending, last_done[0], last_done[1]))
            pair_meta.append(last_done[2])
        else:
            pending_start = pending  # 无 DONE:进行中或被杀
    return pairs, pending_start, pair_meta


def parse_etf_nt(path: Path):
    """旧 API 包装(返回 2 元组)。"""
    pairs, pending_start, _meta = parse_etf_nt_detail(path)
    return pairs, pending_start


def est_text(pairs):
    """近10次有效平均: <60s 显'约N秒', ≥60s 显'约N分钟'"""
    durs = [p[3] for p in pairs][-10:]
    if not durs:
        return "—"
    avg = sum(durs) / len(durs)
    if avg < 60:
        return f"约{round(avg)}秒"
    return f"约{round(avg / 60)}分钟"


def _iso(dt) -> str | None:
    """datetime → 'YYYY-MM-DD HH:MM:SS' (None 原样返回 None)。"""
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


def _log_exit_evidence(meta: dict | None) -> dict:
    """结束行明细 → 日志侧退出证据 `{code, source, tier, signals}`(无证据返回 {})。

    口径(拍板点 1 = A + 2026-10-25 独立审查 P1-2 修正):
      1. **先收集全部信号再取最严重者**, 不许 first-match 吞掉低优先级字段
         (旧实现 `退出码=` 一到就 return, 真实行 `退出码=0 采集=0 deploy=1` 的 deploy
         失败被静默吞成 0)。
      2. `采集!=0` → SEVERE(source=log-collect); 同时 `退出码!=0` 时以 退出码 为 code
         (任务整体码更可读), 但 collect_failed 标记保留。
      3. `退出码!=0` → SEVERE(source=log)。
      4. 仅 `deploy!=0`(主流程成功、子步骤失败) → **warning 聚合**(source=log-deploy)。
      5. 全字段显式 0 → 0(显式成功证据, 不是「没写」)。
      6. 全缺 → {} = 未知(调用方标 exit_source=unknown, 不默认 0)。
    `signals` 原样带出三个字段(供审计/排查多信号并存), 消费方只读不依赖其顺序。
    """
    if not meta:
        return {}
    primary = meta.get("exit_field")
    deploy = meta.get("deploy")
    collect = meta.get("collect")
    signals = {"exit": primary, "collect": collect, "deploy": deploy}
    has_exit_code = primary is not None
    collect_failed = collect is not None and collect != 0
    primary_failed = primary is not None and primary != 0
    deploy_failed = deploy is not None and deploy != 0

    if collect_failed:
        # 采集失败 = 数据层真故障, 最高优先级; 退出码也非 0 时以它作 code(更可读)。
        code = primary if primary_failed else collect
        source = "log" if primary_failed else "log-collect"
        tier = "severe"
    elif primary_failed:
        code, source, tier = primary, "log", "severe"
    elif deploy_failed:
        code, source, tier = deploy, "log-deploy", "warning"
    elif primary is not None:
        code, source, tier = primary, "log", None
    elif collect is not None:
        code, source, tier = collect, "log-collect", None
    elif deploy is not None:
        code, source, tier = deploy, "log-deploy", None
    else:
        return {"has_exit_code": False, "signals": signals}
    return {"code": code, "source": source, "tier": tier,
            "has_exit_code": has_exit_code, "signals": signals,
            "collect_failed": collect_failed,
            "primary_failed": primary_failed,
            "deploy_failed": deploy_failed}


def _trust_unit_state(unit_state: dict | None, log_start) -> dict | None:
    """判断 systemd 终态是否可采信(方案 §7.2 W2: invocation 时间 ≥ 日志 start)。

    - 无状态 / source 不是真值(systemd/ledger/ledger-stale) → 不可信。
    - systemd 记录的启动时间**明显早于**日志最新 start(>120s) → 判为上一轮残留, 不可信
      (脚本「开始」行总在 unit 启动之后, 允许 ≤120s 的固有先后差)。
    """
    if not unit_state:
        return None
    if unit_state.get("source") not in ("systemd", "ledger", "ledger-stale"):
        return None
    sd_start = unit_state.get("start")
    if log_start is not None and sd_start is not None:
        if (log_start - sd_start).total_seconds() > 120:
            return None
    return unit_state


def _merge_exit_truth(log_ev: dict, unit_state: dict | None, mode: str) -> dict:
    """合并「日志证据」与「systemd 真值」→ 最终 last_exit 口径。

    返回 `{last_exit, exit_source, exit_conflict, last_exit_tier}`。
    - log 模式: 完全旧口径(日志缺失当 0), 不读 systemd(一行回滚)。
    - systemd 模式: systemd 为权威; 日志子步骤字段可**升级/补充**失败(systemd 看不见的
      那部分), 两边不一致显式 `exit_conflict=True`, 不二选一悄悄吞。
    """
    if mode == "log":
        return {"last_exit": log_ev.get("code", 0), "exit_source": "log",
                "exit_conflict": False, "last_exit_tier": None}
    log_code = log_ev.get("code")
    log_src = log_ev.get("source")
    log_tier = log_ev.get("tier")
    unit_code = unit_state.get("code") if unit_state else None
    unit_ok = unit_state is not None and unit_state.get("source") in (
        "systemd", "ledger", "ledger-stale")
    # 口径冲突: 日志子步骤显示失败(即使数值恰好等于 systemd 码, 也是两套口径;
# 纯粹「结束行没写退出码」不算冲突, 只算缺失)。
    conflict = bool(
        (log_src in ("log-deploy", "log-collect") and log_code not in (None, 0))
        or (log_src == "log" and log_code is not None and log_code != unit_code)
    )
    if unit_ok:
        if log_code is not None and log_code != unit_code:
            conflict = True
        if unit_code not in (None, 0):
            return {"last_exit": unit_code, "exit_source": "systemd",
                    "exit_conflict": conflict, "last_exit_tier": None}
        if log_code not in (None, 0):
            return {"last_exit": log_code, "exit_source": log_src,
                    "exit_conflict": conflict, "last_exit_tier": log_tier}
        return {"last_exit": 0, "exit_source": "systemd",
                "exit_conflict": conflict, "last_exit_tier": None}
    if log_code is not None:
        return {"last_exit": log_code, "exit_source": log_src,
                "exit_conflict": False, "last_exit_tier": log_tier}
    return {"last_exit": None, "exit_source": "unknown",
            "exit_conflict": False, "last_exit_tier": None}


def _unit_output_fields(unit: str, state: dict | None, now: datetime,
                        trusted: bool = True) -> dict:
    """输出给 schedule_stats.json 的 unit 侧字段(新增, 追加不破坏旧字段)。"""
    if not state or not trusted:
        return {
            "unit": unit, "unit_result": None, "unit_exit": None,
            "unit_exit_ts": None, "unit_start": None, "next_elapse": None,
            "unit_timer_health": "unknown", "unit_missed": False,
            # #309 P1b(2026-10-25): 供 monitor 判断该退出码来源是否可作告警依据。
            # 不可信/未知一律 None, 绝不猜 systemd。
            "unit_exit_source": None,
        }
    health = ut.timer_health(state, now)
    return {
        "unit": unit,
        "unit_result": state.get("result"),
        "unit_exit": state.get("code"),
        # #309 P1b(2026-10-25): systemd | ledger | ledger-stale | missing | ...
        # monitor 侧只用它决定「stats 兜底码能否当失败依据」: ledger-stale = 账本后
        # 又跑过(记录被清空), 码的新鲜度未确认, 不许据此发 SEVERE。
        "unit_exit_source": state.get("source"),
        "unit_exit_ts": _iso(state.get("exit")),
        "unit_start": _iso(state.get("start")),
        "next_elapse": _iso(state.get("next_elapse")),
        "unit_timer_health": health,
        "unit_missed": health == "missed",
    }


def _build_log_task_row(row, spec, log_dir, now, unit_state, mode):
    """有标准开始/结束行的任务行(17 条 TASKS)。"""
    task, unit = row["task"], row["unit"]
    log_path = log_dir / spec["log"]
    pairs, pending_start, pair_meta = [], None, []
    if _resolve_log(log_path) is not None:
        if spec["mode"] == "etf_nt":
            pairs, pending_start, pair_meta = parse_etf_nt_detail(log_path)
        else:
            pairs, pending_start, pair_meta = parse_standard_detail(log_path, spec["script"])
    last_run, code, last_dur = None, None, None
    pending_crash_retry = False  # P1(2026-07-29): pending_start + last_exit!=0 (crash重试中)
    if pairs:
        s, e, code, dur = pairs[-1]
        last_run = s.strftime("%Y-%m-%d %H:%M")
        last_dur = round(dur)
    # 进行中/被杀任务(有 start 无 end):若比最近配对更晚,覆盖 last_run
    # 区分 pending_start 性质:
    #   距今 >MAX_GAP_SEC(3h) = 被 SIGTERM 杀(launchd ExitTimeOut 超时),
    #     标 exit_code=143(128+SIGTERM15),前端显 ⚠️"退出码=143"提示异常;
    #   否则为进行中(刚启动未结束),exit=null 不显⚠️
    # (2026-07-23 修复:旧逻辑被杀任务 exit=null 与"进行中"混同,前端不显⚠️看不出异常)
    pending_running = False
    if pending_start is not None and (last_run is None or pending_start > pairs[-1][0]):
        last_run = pending_start.strftime("%Y-%m-%d %H:%M")
        age = (now - pending_start).total_seconds()
        # P1 稳定性(2026-07-29): 所有模式(含 etf_nt)pending_start 都读真实退出码,
        # 不读 None(7-24 ETF SIGTRAP 退出码133被 None 掩盖 crash)。
        # #309 W2: systemd 模式下优先用本模块已读到的 unit 真值(避免重复 systemctl);
        # 其余情形沿用旧的 launchctl_last_exit(内部按平台分支)。
        if unit_state and unit_state.get("source") in ("systemd", "ledger", "ledger-stale"):
            real_exit = unit_state.get("code")
        else:
            real_exit = launchctl_last_exit(LABEL_MAP.get(task))
        # [Bug1 补修·路径B, 2026-08-15] 与路径A(CRASH_RETRY_GAP_SEC=6h)同口径。
        # [Bug1 复审FAIL补修·恢复被杀/卡死检测, 2026-08-15] 上轮(4784f0326)把
        # real_exit 有值时一律采 None(残留码不采信),修好了 8/13 在跑误报,但把
        # 2026-07-23/07-24 建立的「被杀/崩溃检测」弄坏: 上次配对 exit=0 的任务本轮
        # 被 SIGTERM 杀(launchctl 码 143, age>3h)时,last_exit 从 143 变 null,
        # 前端弹窗 + monitor "退出失败" 双漏报。
        # 判定分层: ①同槽 crash-retry ②被杀/卡死(age>3h 强信号, 真值码可信)
        #           ③在跑(age<=3h, 残留码不采信——8/13 误报的根本)。
        _prev_crash_code = None
        if pairs and pairs[-1][1] is not None:
            _pe, _pc = pairs[-1][1], pairs[-1][2]
            _retry_gap = (pending_start - _pe).total_seconds()
            if _pc != 0 and 0 <= _retry_gap <= CRASH_RETRY_GAP_SEC:
                _prev_crash_code = _pc
        if real_exit is not None and _prev_crash_code is not None:
            code = real_exit  # 同槽 crash-retry(场景C): 真实码(0/143/133/1)
        elif real_exit is not None and age > MAX_GAP_SEC:
            code = real_exit  # 被杀/卡死(场景A, age>3h): 真值码可信
        elif real_exit is not None:
            code = None  # 在跑(场景B/D, age<=3h): 残留码不采信, last_exit=null
        elif spec["mode"] == "etf_nt":
            code = None  # etf_nt 不启发式标 143(真值读不到才 None)
        elif sys.platform.startswith("linux"):
            # 云上 systemd(TimeoutStartSec=0 不杀)读不到真实码 = 未知(None), 绝不猜 143
            code = None
        else:
            code = 143 if age > MAX_GAP_SEC else None  # macOS launchd 回退启发式
        # 在跑判据(供 unit 通道抑制误报): 距 pending <=3h 且 unit 运行中/读不到运行态
        _active = (unit_state or {}).get("active_state")
        pending_running = age <= MAX_GAP_SEC and _active in (None,) + ut.RUNNING_STATES
        # P1(2026-07-29): pending_start + 上次运行确实 crash = 重试中
        if pairs and pairs[-1][1] is not None:
            _prev_end, _prev_code = pairs[-1][1], pairs[-1][2]
            _retry_gap = (pending_start - _prev_end).total_seconds()
            if _prev_code != 0 and 0 <= _retry_gap <= CRASH_RETRY_GAP_SEC:
                pending_crash_retry = True
        last_dur = None
    # #309 W2: 合并 systemd 真值(仅当可采信)。在跑任务不合并, 防把上一轮残留码当本轮失败。
    trusted_state = None if pending_running else _trust_unit_state(unit_state, pairs[-1][0] if pairs else None)
    log_ev = {}
    if pending_running:
        truth = {"last_exit": None, "exit_source": "running",
                 "exit_conflict": False, "last_exit_tier": None}
    elif pairs and pair_meta:
        if mode == "log":
            # 旧口径: 只看主字段, 缺失按 0(rollback 必须与今天逐位一致)
            log_ev = {"code": pairs[-1][2], "source": "log", "tier": None,
                      "has_exit_code": pair_meta[-1].get("has_exit_code", True)}
        else:
            log_ev = _log_exit_evidence(pair_meta[-1])
        truth = _merge_exit_truth(log_ev, trusted_state, mode)
    elif code is not None:
        # pending 被杀/卡死或无可解析日志但旧逻辑已给码: 以真值为准, 无真值则旧码
        truth = _merge_exit_truth({"code": code, "source": "log", "tier": None},
                                  trusted_state, mode)
    elif mode == "log":
        # 回滚口径逐位对齐旧实现: 无日志/无配对时旧代码给 last_exit=None, 不是 0
        truth = {"last_exit": None, "exit_source": "log",
                 "exit_conflict": False, "last_exit_tier": None}
    else:
        truth = _merge_exit_truth({}, trusted_state, mode)
    final_exit = truth["last_exit"]
    # 第4盲区修复: 扫最近一次运行窗口的 log 找异常关键词,
    # 即使 exit=0(异常被 try/except 吞)也能抓到告警
    # (2026-08-24: 传 last_exit=final_exit,push 失败类仅最终 exit!=0 才报)
    _log_missing = _resolve_log(log_path) is None
    execution_evidence = {}
    if not _log_missing:
        # 仅nextday复用本次systemd终态；不把ledger/日志猜测当轮次身份，也不读额外unit。
        native = trusted_state if task == "nextday_gap_check" and mode == "systemd" else None
        native_args = ({"nextday_native": native} if native and native.get("exit")
                       and native["exit"] <= now else {})
        anomaly, r2_skip_count = scan_log_anomaly(
            log_path, spec["script"], spec["mode"], last_exit=final_exit,
            execution_evidence=execution_evidence, **native_args)
    else:
        anomaly, r2_skip_count = None, 0
    # P1 稳定性(2026-07-29): pending_start + last_exit!=0 = 上次crash现在重试中,
    # log_anomaly 标注 "pending但上次exit非0"(不覆盖 log 关键词扫描已发现的 anomaly)
    if not anomaly and pending_crash_retry:
        anomaly = {
            "keyword": "pending但上次exit非0",
            "line": f"pending_start={pending_start.strftime('%Y-%m-%d %H:%M')} last_exit={final_exit}",
        }
    # unit 侧字段: 在跑时不给 unit_exit(防上一轮残留码触发 unit 退出通道)
    # 残留/不可信真值(早于日志 start >120s)不许外泄为 unit_exit:
    # 否则下一轮 unit 通道会拿上一轮的旧码发假 SEVERE(正是 #309 要治的假告警)。
    ufields = _unit_output_fields(unit, unit_state, now,
                                  trusted=(trusted_state is not None and not pending_running))
    _meta = pair_meta[-1] if pair_meta else {}
    return {
        "task": task, "name": row["name"], "schedule": spec["schedule"],
        # 无日志文件时旧实现显式给 "-"(不走 est_text 的 "—"), rollback 逐位对齐
        "est_text": "-" if _log_missing else est_text(pairs), "last_run": last_run,
        "last_exit": final_exit, "last_duration_sec": last_dur,
        # 日志侧子步骤证据(结论行解释 exit_conflict 用; 新增字段, 旧消费方忽略)
        "log_exit_field": _meta.get("exit_field"),
        "log_deploy": _meta.get("deploy"),
        "log_collect": _meta.get("collect"),
        # #309 P1-2: 三个日志信号原样带出(多信号并存时审计用, 如 退出码=0 采集=0 deploy=1)
        "exit_signals": log_ev.get("signals"),
        "log_anomaly": bool(anomaly),
        "log_anomaly_keyword": anomaly["keyword"] if anomaly else None,
        "log_anomaly_line": anomaly["line"] if anomaly else None,
        "log_anomaly_severity": anomaly.get("severity") if anomaly else None,
        "r2_skip_count": r2_skip_count,
        "r2_skip_recovered": execution_evidence.get("r2_skip_recovered") is True,
        # #309 W2 新增字段(追加不破坏旧消费方)
        **ufields,
        "exit_source": truth["exit_source"],
        "exit_conflict": bool(truth["exit_conflict"]),
        "last_exit_tier": truth["last_exit_tier"],
    }


def _build_extra_row(row, spec, log_dir, now, unit_state, mode):
    """EXTRA 任务(daily_brief / fetch_news): 无标准结束行, 尾部窗口扫描 + unit 退出码。"""
    task, unit = row["task"], row["unit"]
    log_path = log_dir / spec["log"]
    anomaly, skip_count, _rstart_ts, _completion_seen, _window_round_ts = scan_marker_log(
        log_path, spec["tail_lines"],
        round_start_re=_compile_rsre(spec.get("round_start_re")),
        completion_re=_compile_rsre(spec.get("completion_re")),
        round_begin_re=_compile_rsre(spec.get("round_begin_re")),
    )
    # #228 M1(2026-10-07): 轮次完整性状态(供 schedule_monitor 判「开始了没跑完」)。
    if _rstart_ts is None:
        _round_state = "no_start"
    elif _completion_seen:
        _round_state = "completed"
    else:
        _round_state = "started_unfinished"
    # unit 状态(仅供 M1 判定元素② + 文案; 非 Linux/探测不到 → None)
    # #309 W2: systemd 口径下直接用本轮已读到的状态, 不再二次调 systemctl(测试可注入)。
    if unit_state is not None:
        _u_active = unit_state.get("active_state")
        _u_exit = unit_state.get("code")
    elif mode == "log":
        _u_active = _unit_active_state(spec.get("systemd_label"))
        _u_exit = _systemd_last_exit(spec.get("systemd_label"))
    else:
        _u_active, _u_exit = None, None
    _mtime = None
    try:
        _mresolved = _resolve_log(log_path)
        if _mresolved is not None:
            _mtime = datetime.fromtimestamp(_mresolved.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError):
        _mtime = None
    trusted_state = _trust_unit_state(unit_state, None)
    if mode == "log":
        final_exit, source, conflict, tier = None, "log", False, None
    elif trusted_state is not None:
        final_exit = trusted_state.get("code")
        source = "systemd"
        conflict, tier = False, None
    else:
        final_exit, source, conflict, tier = None, "unknown", False, None
    ufields = _unit_output_fields(unit, unit_state, now, trusted=trusted_state is not None)
    return {
        "task": task, "name": row["name"], "schedule": spec["schedule"],
        "est_text": "-", "last_run": _mtime, "last_exit": final_exit,
        "last_duration_sec": None,
        "log_exit_field": None, "log_deploy": None, "log_collect": None,
        "log_anomaly": bool(anomaly),
        "log_anomaly_keyword": anomaly["keyword"] if anomaly else None,
        "log_anomaly_line": anomaly["line"] if anomaly else None,
        "log_anomaly_severity": anomaly.get("severity") if anomaly else None,
        "r2_skip_count": skip_count,
        "r2_round_id": _window_round_ts,
        "round_state": _round_state,
        "round_start_ts": _rstart_ts,
        "unit_active_state": _u_active,
        "unit_last_exit": _u_exit,
        **ufields,
        "exit_source": source,
        "exit_conflict": conflict,
        "last_exit_tier": tier,
    }


def _build_unit_only_row(row, now, unit_state, mode):
    """只有 systemd 口径的 21 个新 unit(无日志/日志格式不标准)。

    时点一律不硬编码: schedule 列展示 NextElapseUSecRealtime 派生值(方案 §3.3 ①)。

    P2-7(2026-10-25): 运行态 guard —— 任务正在跑(active/activating/reloading)时,
    systemd 的 `Result` 仍是上一轮/默认 success 且 ExecMainExitTimestamp 为空, 若照常
    采信会给出「exit=0 + 旧 start」甚至负 duration(now 取的是本模块时钟, 不是 exit)。
    运行中一律 last_exit=None / exit_source=running / unit 字段不外泄, 等结束后下一轮再判。

    P2-6(2026-10-25): 不可确认的终态(never-ran / no-record / missing / unknown-result)
    保留**诊断标签**作为 exit_source(不再统一抹成 unknown), 结论层据此阻断 OK
    (见 schedule_monitor.sh `_build_conclusion` 的 KNOWN_SOURCES)。
    """
    unit = row["unit"]
    running = bool(mode == "systemd" and unit_state
                   and unit_state.get("active_state") in ut.RUNNING_STATES)
    trusted = (None if (mode != "systemd" or running)
               else _trust_unit_state(unit_state, None))
    ufields = _unit_output_fields(unit, unit_state, now, trusted=trusted is not None)
    if mode == "log":
        last_run = None
        final_exit, source, conflict, tier = None, "unknown", False, None
        duration = None
    elif running:
        start = (unit_state or {}).get("start") or (unit_state or {}).get("last_trigger")
        last_run = start.strftime("%Y-%m-%d %H:%M") if start else None
        final_exit, source, conflict, tier = None, "running", False, None
        duration = None
    elif trusted is not None:
        start, exit_ts = trusted.get("start"), trusted.get("exit")
        last_trigger = trusted.get("last_trigger")
        last_run = (start or last_trigger).strftime("%Y-%m-%d %H:%M") if (start or last_trigger) else None
        final_exit = trusted.get("code")
        source = trusted.get("source")
        conflict, tier = False, None
        duration = round((exit_ts - start).total_seconds()) if start and exit_ts else None
    else:
        last_run = None
        # 保留 systemd 诊断标签(never-ran/no-record/missing/unknown-result)供结论层阻断;
        # 其他未知一律 unknown。
        _src = (unit_state or {}).get("source")
        source = _src if _src in ("never-ran", "no-record", "missing",
                                  "unknown-result") else "unknown"
        final_exit, conflict, tier = None, False, None
        duration = None
    nxt = (unit_state or {}).get("next_elapse")
    schedule = f"下次 {nxt.strftime('%m-%d %H:%M')}" if nxt else "systemd 派生"
    return {
        "task": row["task"], "name": row["name"], "schedule": schedule,
        "est_text": "-", "last_run": last_run, "last_exit": final_exit,
        "last_duration_sec": duration,
        "log_exit_field": None, "log_deploy": None, "log_collect": None,
        "log_anomaly": False, "log_anomaly_keyword": None, "log_anomaly_line": None,
        "log_anomaly_severity": None, "r2_skip_count": 0,
        **ufields,
        "exit_source": source,
        "exit_conflict": conflict,
        "last_exit_tier": tier,
    }


def build(log_dir=None, out=None, now=None, unit_reader=None, ledger_path=None):
    """生成 schedule_stats.json(systemd 口径当前 42 行,含独立 ops-monitor)。

    参数(测试注入点, 生产不传):
      log_dir / out: 沙箱日志目录 / 输出文件(默认仓库内路径)
      now: 冻结时钟(E1-E4 重放必须注入, 禁"当天绿次日红"的时敏断言)
      unit_reader: 假 systemctl 的 props 读取函数
      ledger_path: 账本路径(默认 REPO/data/unit_exit_ledger.json)
    """
    log_dir = Path(log_dir) if log_dir is not None else LOG_DIR
    out = Path(out) if out is not None else OUT
    now = now or datetime.now()
    mode = ut.exit_source_mode()
    use_systemd = mode == "systemd" and (unit_reader is not None or ut.systemd_available())
    # 无 systemd 环境(本机 mac / 非 Linux)强制降级为旧日志口径: 只输出 19 行旧任务,
    # 不把 22 个 unit-only 行写成"未知"(X6: 不许谎称 44/44)。
    eff_mode = mode if use_systemd else "log"
    included = [
        r for r in UNIT_REGISTRY
        if r.get("include") and (eff_mode != "log" or r["task"] in LOG_TASKS)
    ]
    states = {}
    if use_systemd:
        ledger = ut.load_ledger(Path(ledger_path) if ledger_path is not None
                                else ut.default_ledger_path(REPO))
        raw = ut.read_unit_states([r["unit"] for r in included], runner=unit_reader)
        for r in included:
            st = ut.derive_unit_state(r["unit"], raw.get(r["unit"]) or {})
            states[r["unit"]] = ut.merge_ledger_state(st, ledger.get(r["unit"]), now)
    _task_specs = {t["task"]: t for t in TASKS}
    _extra_specs = {m["task"]: m for m in EXTRA_MARKER_SCANS}
    result = []
    for row in included:
        task, unit = row["task"], row["unit"]
        st = states.get(unit)
        if task in _task_specs:
            result.append(_build_log_task_row(row, _task_specs[task], log_dir, now, st, eff_mode))
        elif task in _extra_specs:
            result.append(_build_extra_row(row, _extra_specs[task], log_dir, now, st, eff_mode))
        else:
            result.append(_build_unit_only_row(row, now, st, eff_mode))
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out, result, indent=2)
    try:
        shown = out.relative_to(REPO)
    except ValueError:
        shown = out
    print(f"✓ {shown} ({len(result)} tasks, 口径={eff_mode}, "
          f"systemd={'on' if use_systemd else 'off'})")
    for r in result:
        flag = " ⚠ANOMALY" if r.get("log_anomaly") else ""
        print(f"  {r['name']:8s} {r['schedule']:22s} est={r['est_text']:8s} "
              f"last={r['last_run']} exit={r['last_exit']} "
              f"src={r.get('exit_source')} dur={r['last_duration_sec']}s{flag}")
    return result


if __name__ == "__main__":
    build()
