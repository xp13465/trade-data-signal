#!/bin/bash
# schedule_monitor.sh - 计划任务执行监控（方案B：独立监控脚本 + launchd 每15分钟触发）
#
# 9 个 launchd 计划任务：update_all / backfill_evening / intraday_snapshot /
# futures_backfill / lhb_backfill / rzhb_backfill / etf_national_team / lab_auto /
# us_stock_morning。
# 每个任务的计划时点表来自 ~/Library/LaunchAgents/com.trade.*.plist 的 StartCalendarInterval。
#
# 检查项（10 维度, R2迁移后72h监控 2026-08-08 扩展, 2026-08-17 加维度⑦飞书配置+维度⑧hook心跳
#   +维度⑨飞书ws假死, 2026-10-05 加维度⑩主机资源）：
#   1) 漏跑：当前时间落在某任务计划时点 + 30min 容忍窗口内，但 last_run < 计划时点 = 漏跑告警
#   2) 退出失败：schedule_stats.json 中 last_exit 非 0（非 null，null=进行中/无数据不算失败）
#   2b) log异常关键词：scan_log_anomaly 抓 Traceback/异常类名/FATAL（exit=0 不可信, 脚本吞异常漏报）
#   3) 执行耗时：last_duration_sec 超阈值告警（intraday>10min/update_all>70min/backfill>75min，
#      2026-08-14 依实测重标，原 update_all>30min 误报正常日 60min）
#   4) launchctl 加载：11 个 com.trade label 未加载 = launchd 层挂了
#   5) 产物时效（Worker路径）：线上 overview.json collected_at vs NOW, 主站单域名(R2直连容错见⑥), 盘中<20min
#   6) R2直连时效：ssd.fx8.store overview/intraday collected_at 时效 + R2可达性
#      （R2直连stale+Worker stale=upload_r2断; R2直连fresh+Worker stale=CF cache purge失效）
#   7) 飞书配置：config/feishu.json 缺失且 .env 有 FEISHU 凭证（配置丢失），或
#      feishu_listener.err 尾部 10 条内含"feishu.json 不存在"（listener 停摆）
#      （2026-08-17 三件套①防 feishu.json 丢失致飞书静默停摆数天）
#   8) 飞书 hook 心跳自检（#25）：Claude Code 会话活跃(pgrep claude 有进程)但
#      /tmp/feishu_hook_heartbeat 缺失或 >90min 陈旧 → 告警（hook 未触发/静默停摆；
#      文件缺失时额外要求 claude 进程存活 >30min 防刚开机误报；与维度⑦互补）
#   9) 飞书 ws listener 接收侧静默假死（2026-08-17 #25 缺口A）：进程在+ws 连接在但收不到
#      事件时，/tmp/feishu_ws_last_event 陈旧（>90min）→ 告警（KeepAlive 探测抓不到）。
#  10) 主机资源（#164, 2026-10-05, 云上健康巡检 D1 P1-1）：磁盘/inode/内存/swap 使用率
#      >=85% 预警（聚合）/ >=90% SEVERE（即时）—— 原 9 维度只看任务执行面，无一条看主机
#      资源；09-30 磁盘涨到 92% 全靠人眼，写满会先让任务/DB/告警链一起瘫。详见检查块注释。
#
# 告警链路：复用 scripts/notify.py（邮件 + data/alerts/latest.md），告警不阻塞、不重试。
# 阶段3 R2上传失败 notify 已接入: intraday_snapshot.sh upload-index/upload-intraday 失败发
#   notify --severe --dedup-key; deploy.sh upload-all-data 等失败收集 R2_FAIL 发 notify --severe。
#
# 修复闭环: 告警邮件 -> 主控 Claude Code cron 定期查 alert_state.json(活跃告警)/
#   schedule_stats.json(任务状态) -> 派 agent 修正 -> 修正后任务跑新版 exit=0/时效恢复 ->
#   schedule_monitor 检测恢复发恢复邮件。launchd 持久(schedule_monitor/self_heal 不依赖会话)。
# launchd 每15分钟(Minute=0,15,30,45)由 com.trade.schedule-monitor.plist 触发。
#
# 2026-08-14 告警邮件优化:
#   A1 新增"进行中超时检测"(任务 dur=null 未完成, 超计划时点+阈值+缓冲仍不结束 = 疑似卡死
#      告警, 如 update_all 17:50 卡死 54min 无告警的 8-14 事故); 修复 null dur 误恢复
#      (进行中任务 key 保持 active, 不判"已消失"发恢复邮件)。
#   A3 恢复邮件最小静默窗口: 同 key 上次恢复(last_recovered) <30min 不重复发恢复邮件
#      (防 8-12 振荡), 状态仍置 recovered。
#   B2 告警正文模板化: 每项 4 行 [严重度]任务 异常类型 / 影响 / 日志 / 建议;
#      恢复邮件尾加"无需操作,已自动恢复"提示。
set -uo pipefail
# ── REPO/GIT_REPO 单点解析(#195 批2):共享 lib(env 优先零改写 > $0 双布局推导 > fail-loud)──
# 去掉写死的 mac 默认值(原靠 unit 的 Environment= 兜住,env 一丢即静默坏);原 export
# 语义逐字节保留(python 子进程可见性与迁移前一致)。
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/repo_paths.sh" || { echo "FATAL: repo_paths.sh missing" >&2; exit 2; }
resolve_repo "${BASH_SOURCE[0]}"
cd "$REPO"

# 注：launchd plist 设 REPO=/Users/linhuichen/code/trade-data，trade-data/scripts 是
# trade/scripts 的 symlink（代码共用）；trade-data/data/logs 则是独立真实目录（非 symlink、
# 非 hard link，inode 与 trade/data/logs 不同），launchd 写入的 *_launchd.log 存于此。
# 故 $REPO/data/logs/*_launchd.log 在 trade-data 下可读到正确日志。
export REPO

# 用 python heredoc 处理日期解析 + JSON 读取（bash 处理太繁琐易错）
"$REPO/.venv/bin/python" <<'PYEOF' 2>&1
import hashlib
import fcntl
import time
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

# #123 告警降噪 R1~R5 判定规则纯函数(2026-10-01): REPO/scripts 是 trade-data -> trade 的
# symlink, 生产云上同树读得到; 测试脚本 scripts/tests/test_alert_denoise_20261001.py
# import 同一模块打「真实判定函数」反例断言(拒绝逻辑模拟代替真实代码)。
sys.path.insert(0, str(Path(os.environ["REPO"]) / "scripts"))
import alert_denoise_rules as adr  # noqa: E402
# #241 同族(2026-10-09): notify 子进程「是否真发出过」的唯一判据(rc 不可信: notify.py
# main() 所有出口恒 return 0)。用于「先落签后 fire-and-forget 通知」病灶的回滚判定。
from notify_sent import notify_sent, notify_state  # noqa: E402

# #309 W1/W2/W3: systemd unit 真值(单一事实源) + 46 unit 登记表(2026-12-25 #437b 退役盘中估值后)。
# 导入失败按「仅日志口径」降级(不崩监控), 但结论行会如实写覆盖降级。
try:
    import unit_truth as ut  # noqa: E402
    import gen_schedule_stats as gss  # noqa: E402
except Exception as _e_ut:  # pragma: no cover - 只在本模块损坏时触发
    ut, gss = None, None
    print(f"[warn] unit_truth/gen_schedule_stats 导入失败(降级仅日志口径): {_e_ut}",
          file=sys.stderr)

REPO = Path(os.environ["REPO"])
LOG_DIR = REPO / "data" / "logs"
STATS_FILE = REPO / "static-site" / "data" / "schedule_stats.json"
MONITOR_LOG = LOG_DIR / "schedule_monitor_launchd.log"

NOW = datetime.now()
NOW_STR = NOW.strftime("%Y-%m-%d %H:%M:%S")  # 日志行前缀时间戳（#327 fe-err 块用）
TOLERANCE = timedelta(minutes=30)  # 漏跑检查容忍窗口（适用所有任务，与采集频率无关）
# 产物时效检查阈值（intraday 15min 频率 + 5min buffer = 20min）：
#   intraday 15min 推一次 overview.json，下一轮 sch+15min 已推新版，留 5min buffer 给
#   采集+push 耗时（任务2优化后 <7min），超过 20min 即为线上滞后（push 失败或卡死）。
LAG_TOLERANCE = timedelta(minutes=20)

# 8 任务计划时点表（与 ~/Library/LaunchAgents/com.trade.*.plist StartCalendarInterval 对齐）
# 字段：task | launchd log 文件名 | 计划时点列表（HH:MM）
TASKS = [
    # trading_day_only: 非交易日跳过漏跑检查(避免周末误报)。
    #   etf 非交易日脚本不启动 last_run 停周五 < 周末时点 = 误报(必需);
    #   intraday/update_all/backfill 非交易日启动写"开始"行 last_run 更新不误报,
    #   但加 trading_day_only=True 额外保险 + 减少无意义检查。
    #   us_stock_morning 无交易日闸门每天跑(美股周末虽休但脚本仍启动采旧数据) = False。
    {"task": "update_all",          "log": "update_all_launchd.log",
     "trading_day_only": True,
     "schedules": ["17:50"],
     # 2026-10-04 云上 trade-update-all.timer 周日错峰(Mon..Sat 17:50 / Sun 22:30):
     # 进行中超时检测拿当天实际时点当起点, 否则周日 22:30 新 run 被算成已运行 280min 误报
     # (2026-10-04 22:30 实证)。漏跑检查周日因 trading_day_only=True 天然跳过, 不受影响。
     "schedules_weekend": ["22:30"]},
    {"task": "backfill_evening",    "log": "backfill_evening_launchd.log",
     "trading_day_only": True,
     "schedules": ["02:00", "16:35", "21:00"]},  # 2026-07-29 加 21:00 槽：csi_div/div_lowvol T日晚发布，21:00 提前采(原仅 02:00 兜底)
    {"task": "intraday_snapshot",   "log": "intraday_snapshot_launchd.log",
     "trading_day_only": True,
     "schedules": [  # 2026-07-29 plist 盘中28次(10m节奏+11:32上午收盘收尾/13:01下午开盘首采/15:02收盘收尾)+15:35/20:35收盘后, 共30时点
         "09:25", "09:35", "09:45", "09:55", "10:05", "10:15", "10:25", "10:35", "10:45", "10:55",
         "11:05", "11:15", "11:25", "11:32",
         "13:01", "13:05", "13:15", "13:25", "13:35", "13:45", "13:55",
         "14:05", "14:15", "14:25", "14:35", "14:45", "14:55", "15:02",
         "15:35", "20:35"]},
    # 2026-10-26 时点同步(以云上 systemd 实文为准, 2026-10-22 用户当场授权 4 个 timer 错峰):
    #   trade-futures-backfill.timer = 19:45 / 21:20(原表写 20:05/21:00, 已漂移);
    #   trade-lhb-backfill.timer     = 18:50 / 19:30(原表写 18:30/19:30, 已漂移)。
    #   核对命令: systemctl cat trade-futures-backfill.timer trade-lhb-backfill.timer
    #   ⚠️ 时点表必须与云上 timer 实文一致, 否则漏跑判定会在错误时点误报/漏报;
    #     改云上 timer 时同步改此处 + gen_schedule_stats.py 的 schedule 展示串。
    {"task": "futures_backfill",    "log": "futures_backfill_launchd.log",
     "trading_day_only": True,
     "schedules": ["19:45", "21:20"]},
    {"task": "lhb_backfill",        "log": "lhb_backfill_launchd.log",
     "trading_day_only": True,
     "schedules": ["18:50", "19:30"]},
    {"task": "rzhb_backfill",       "log": "rzhb_backfill_launchd.log",
     "trading_day_only": True,
     "schedules": ["08:00"]},  # 2026-07-29 19:15->T+1 08:00：SSE官方T+1早晨发布T日(非误判18-19点)，19:15连续采不到T日
    {"task": "etf_national_team",   "log": "etf_national_team_launchd.log",
     "trading_day_only": True,  # 非交易日脚本不启动(无"开始"行), 必需跳过漏跑检查避免周末误报
     "schedules": ["20:07", "21:30"]},
    {"task": "lab_auto",            "log": "update_lab_launchd.log",
     "trading_day_only": True,
     "schedules": ["19:00"]},
    {"task": "us_stock_morning",    "log": "us_stock_morning_launchd.log",
     "trading_day_only": False,  # 无交易日闸门, 每天跑(美股周末休但脚本仍启动采旧数据 exit=0)
     "schedules": ["05:00"]},  # 2026-07-29 新增：美股04:00收盘后1h采集+deploy，原监控盲区补齐
    # overfit_monitor: 2026-08-25 监控盲区收尾批补入(用户拍板)。此前打点 rc!=0 无自动
    # 消费方(filtered 键事故「校验存在≠校验生效」同款); 配套 overfit_monitor.sh 日志已改
    # 固定 append + 标准开始行(START_RE 可解析)。退出失败/log 异常路径走 schedule_stats.json
    # 全量遍历(gen_schedule_stats TASKS 已加), 此处只管漏跑+进行中超时。
    {"task": "overfit_monitor",     "log": "overfit_monitor_launchd.log",
     "trading_day_only": True,  # 非交易日脚本闸门跳过不写开始行, 必需跳过漏跑检查避免周末误报
     "schedules": ["21:40"]},
    # s06_snapshot: 2026-08-26 补入(S06 快照每日盘后重生链路, 切全站默认前置)。
    # 同 overfit_monitor 模式: 固定 append + 标准开始/结束行(START_RE 可解析), 此处管漏跑;
    # 「跑了但产物仍过期」的语义盲区由下方 check_s06_freshness.py 检查点兜底。
    {"task": "s06_snapshot",        "log": "s06_snapshot_launchd.log",
     "trading_day_only": True,  # 非交易日脚本闸门跳过不写开始行, 必需跳过漏跑检查避免周末误报
     "schedules": ["20:35"]},
    # check_data_gap: 2026-08-27 补入(采集数据缺口/停更告警检测器, 告警兜底批 #103 方案A+S2)。
    # launchd com.trade.check-data-gap 交易日 22:35 跑 check_data_gap_alerts.sh
    # (北向深缺口不自愈/停更 + accum_nav 窗外缺口 + 宽度族保鲜, 告警走 notify.py)。
    # 固定 append + 标准开始/结束行, standard 模式可解析; 此处只管漏跑+进行中超时,
    # 数据级告警由检测器自身出口承担(gen_schedule_stats TASKS 已同步注册)。
    {"task": "check_data_gap",      "log": "check_data_gap_launchd.log",
     "trading_day_only": True,  # 非交易日脚本闸门跳过不写开始行, 必需跳过漏跑检查避免周末误报
     "schedules": ["22:35"]},
    # r2_consistency: 2026-10-05 补入(#160 / D5 P0-1, §22 三站一致性 HTTP 层零校验收口)。
    # 云上 trade-r2-consistency.timer 每日 23:20 跑 check_r2_consistency.sh
    # (判定=三站 R2直链/CF r2-proxy/主站同源 两两互比 9 个核心产物; local 差异仅 [INFO] 不计 rc;
    #  三站不一致或某站不可读 rc!=0 → notify --severe; #279 方案 A)。
    # 每日跑不限交易日: 「各源一致」是不变量, 周末被外部覆盖同样要抓(故 trading_day_only=False)。
    # 固定 append + 标准开始/结束行, standard 模式可解析; 此处只管漏跑。
    # ⚠️ 进行中超时/执行耗时两通道**刻意不覆盖本任务**(未入 DUR_THRESHOLDS; #160 收口
    #    2026-10-05 判定, 与 check_data_gap 同款), 理由:
    #    ①区间内无可行阈值——内层 run_to 1500 杀掉挂死的 python 后包装器仍会写完结束行
    #      (dur≈1501s), 阈值取 1500 就会为同一实例再发一封「执行耗时超标」= 与包装器自身
    #      severe 双响(正是 R7② 要消除的双通道); 取 >1600(外层 systemd TimeoutStartSec=1600)
    #      则 systemd 先硬杀 → 该通道永不触发 = 死配置。
    #    ②进行中超时触发点 = 23:20 + 1500s + 缓冲0min = 23:45, systemd 23:46 硬杀,
    #      monitor 轮次 :45 正落在触发点当分钟 —— 2026-10-27 超时预算 900→1500 后「永不落缝」
    #      已不再成立; 但本任务刻意未入 DUR_THRESHOLDS ⇒ 落在轮次里也不产生任何阈值判定,
    #      故论证①的结论(不入耗时通道)不变, 仅此句事实陈述需更正。
    #    → 卡死覆盖由「内层 run_to 1500 + 外层 TimeoutStartSec=1600」双层硬闸 + 退出失败通道
    #      (last_exit!=0)承担; 本行只管漏跑。
    # 数据级告警由审计器自身出口承担(gen_schedule_stats TASKS 已同步注册)。
    {"task": "r2_consistency",      "log": "r2_consistency_launchd.log",
     "trading_day_only": False,
     "schedules": ["23:20"]},
    # cloud_unit_patrol: 2026-10-05 补入(#196②, F1 族「巡检/链路自身死亡」可见性统一;
    # 与 gen_schedule_stats.py TASKS + LABEL_MAP 同步注册)。
    # systemd trade-cloud-unit-patrol.timer 每日 08:27 跑 cloud_unit_patrol.sh(云上 unit 直连
    # vs 仓库快照漂移比对)。**为何必须注册**: 该 unit 带 ConditionPathExists=<REPO>/scripts/
    # cloud_unit_patrol.sh —— 脚本被删时 systemd 根本不启动(条件不满足=skipped, 不进 failed)
    # ⇒ check_failed_units.py 的 failed-unit 通道看不见; **唯一**能发现的是本行支撑的漏跑通道
    # (日志不再出现「开始」行)。缺则 #191 patrol 被删 = 永久静默(#194/#191 P2-1 同源病灶)。
    # 每日跑不限交易日(「快照==云上」是不变量, 周末手改同样要抓)。
    # exit!=0 通道: patrol rc!=0(漂移/exit3)→ failed unit; 该 unit 已被上条 check_failed_units.py
    # 巡检覆盖且 patrol 自身有 notify 通道 ⇒ exit!=0 汇总通道按下方 r2_consistency 先例做
    # 同实例去重(patrol_wrapper_alerted), 防同一次漂移三封邮件。
    {"task": "cloud_unit_patrol",   "log": "cloud_unit_patrol_launchd.log",
     "trading_day_only": False,
     "schedules": ["08:27"]},
    # turnover_backfill: 2026-09-09 补入(#82 C6: turnover 摘出 update_all 主链独立延后跑)。
    # launchd com.trade.turnover-backfill 交易日 21:10 跑 turnover_backfill.sh
    # (baostock 增量 + cleanup_d3d2 算 a_turnover_* 入 daily_metric + 增量重导 overview/a-stock
    # 传 R2)。固定 append + 标准开始/结束行, standard 模式可解析; 此处只管漏跑+进行中超时。
    # ⚠️ 时点 21:10 为默认建议值(避 21:00 backfill/futures、21:30 etf-nt、22:00 public-fund-full),
    #    最终以主控 merge 时确认的 launchd 部署时点为准。
    {"task": "turnover_backfill",   "log": "turnover_backfill_launchd.log",
     "trading_day_only": True,  # 非交易日脚本闸门跳过不写开始行, 必需跳过漏跑检查避免周末误报
     "schedules": ["21:10"]},
    # nextday_plan: 2026-09-10 补入(PRD 阶段一次日买入计划生成器, F1 机检链收编)。
    # launchd com.trade.nextday-plan 交易日 22:30 跑 nextday_plan.sh
    # (17:50 export + 20:35 s06 定稿后, 等 21:47 etf_daily 第二批回补当日收盘价再 22:30 生成
    #  次日计划 → data/nextday_plan.json + 两树 static-site/data/ + R2 + 通知; 空计划合法)。
    # 日志固定 append + 标准开始/结束行, standard 模式可解析; 此处只管漏跑+进行中超时,
    # 数据级(过期/缺失/结构)由 check_data_integrity.nextday_plan + check_r2_consistency 出口兜底。
    {"task": "nextday_plan",        "log": "nextday_plan_launchd.log",
     "trading_day_only": True,  # 非交易日脚本闸门跳过不写开始行, 必需跳过漏跑检查避免周末误报
     "schedules": ["22:30"]},
    # nextday_gap_check: 2026-09-17 补入(#45 伪跳空二次剔除, F3 机检链收编)。
    # systemd trade-nextday-gap-check.timer 交易日 09:26 跑 nextday_gap_check.sh
    # (集合竞价 9:25 结束后拉 akshare 当日开盘价, 对 buy_date==today 买入行做伪跳空二次剔除;
    #  就绪闸 + 跨 9:30 墙钟锚点重试(09:28/09:31/09:35/09:40, 预算硬顶 900s < 1800s 墙;
    #  2026-10-13 跨窗口治本, 替代 #246 B4-2 的 60s×3/450s);
    #  开盘价取不到则 severe 告警 + 标「待人工」)。
    # 日志固定 append + 标准开始/结束行, standard 模式可解析; 此处只管漏跑+进行中超时。
    {"task": "nextday_gap_check",   "log": "nextday_gap_check_launchd.log",
     "trading_day_only": True,  # 非交易日脚本闸门跳过不写开始行, 必需跳过漏跑检查避免周末误报
     "schedules": ["09:26"]},
]

# 标准任务开始行：=== xxx.sh 开始 YYYY-MM-DD HH:MM:SS ===
START_RE = re.compile(r"开始 (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
# etf_nt 任务开始行：[etf_nt] daily 开始 YYYY-MM-DD HH:MM:SS
ETF_START_RE = re.compile(r"\[etf_nt\] daily 开始 (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


# #234 甲5(2026-10-10): 容忍日志被 gzip —— 日志归档压缩后 .log 不再存在, 回退读
# 同名 <name>.log.gz, 避免「文件缺失 → last_run=None → 落计划窗口即漏跑误报」。
# 未压缩场景 .log 存在 → 返回原路径, 与改造前逐字等价(零行为变化)。
def resolve_log_path(path: Path):
    """返回可读日志路径: 原 .log 优先, 缺失回退同名 .log.gz, 都无 → None。"""
    if path.exists():
        return path
    alt = path.with_name(path.name + ".gz")
    return alt if alt.exists() else None


def open_log_text(path: Path):
    """按实际形态打开日志文本句柄(.gz → gzip.open, 其余普通 open)。path 须已存在。"""
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def parse_last_run(log_path: Path):
    """从 launchd log 解析最近一次开始时间作为 last_run（含 etf_nt 变体）

    #234 甲5(2026-10-10): 容忍日志被 gzip（.log 缺失 → 回退 .log.gz）。
    """
    resolved = resolve_log_path(log_path)
    if resolved is None:
        return None
    last = None
    try:
        with open_log_text(resolved) as f:
            for line in f:
                m = START_RE.search(line) or ETF_START_RE.search(line)
                if m:
                    last = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    except Exception as e:
        print(f"[warn] 解析 {log_path.name} 失败: {e}", file=sys.stderr)
    return last


def today_schedule(hm: str) -> datetime:
    """今天 HH:MM 的 datetime（second=0）"""
    h, m = hm.split(":")
    return NOW.replace(hour=int(h), minute=int(m), second=0, microsecond=0)


def schedules_for_today(t: dict) -> list:
    """返回今天(按 weekday)适用的计划时点列表。

    update_all: 周一~周六 17:50 / 周日 22:30(2026-10-04 云上
    trade-update-all.timer OnCalendar=Mon..Sat 17:50:00 + Sun 22:30:00,
    周日错峰避开 evening 链)。进行中超时检测必须按当天实际时点算起点,
    否则周日 22:30 新 run 被拿 17:50 当起点误算成「已运行 280min」——
    2026-10-04 22:30 实证误报(schedule_monitor_launchd.log)。
    其余任务无周日差异(无 schedules_weekend), 直接返回 schedules。
    """
    scheds = t["schedules"]
    weekend = t.get("schedules_weekend")
    if weekend:
        # datetime.weekday(): 0=周一 ... 6=周日
        scheds = weekend if NOW.weekday() == 6 else scheds
    return scheds


alerts = []
recoveries = []  # 异常恢复通知(log_anomaly 从 true 变 false)

# 告警去重/抑制机制(2026-07-20): 同一异常持续不重复发邮件,异常消失发恢复邮件
# state 文件不进 git(与 sentiment.db 同级),丢失时 24h stale 降级兜底
ALERT_STATE_FILE = REPO / "data" / "alert_state.json"

# 结论持续显示在内部日志。旧key/常量保留供历史状态读取；无邮件不再触发补发。
CONCLUSION_STATUS_KEY_PREFIX = "conclusion_status|"
CONCLUSION_STATUS_SUBJECT_PREFIX = "[状态说明]"
# 运行时总开关(2026-11-24 默认关, 用户目标「正常例行安静」; 原 #309 F2 P1 审查 D9):
# 不设置该环境变量 ⇒ 整块停用(不判定、不发信、不写 state); 显式 `=1/true/on/yes` 重开
# (邮件+飞书同一调用, 一起恢复)。真实故障首报/升级/恢复/看板/订阅摘要不受影响。
# 原默认开时的回滚说明保留(改为显式 =0 仍等价于默认):
# 回滚只有两条路, 顺序要求**不同**(复审 F3 订正, 2026-10-26 实测):
#   ① 置开关为 0(推荐, 最小回滚): 恢复检测环里那条「跳过 `conclusion_status|*` 键」的
#      continue 行**还在**, 所以残留键不会被当作「异常已消失」⇒ **不会**发假恢复邮件。
#      无需先清键, 直接改环境变量即可。
#   ② 删代码/整块回滚(会把恢复环的 skip 行一起删掉): 必须先清生产 data/alert_state.json
#      里的 `conclusion_status|*` 键, 再删代码。顺序反了 ⇒ 恢复环把残留键当异常消失处理
#      ⇒ 下一轮发假恢复邮件(审查已实测)。
CONCLUSION_STATUS_EMAIL_ENV = "MONITOR_CONCLUSION_STATUS_EMAIL"
# ★5c 批次2(2026-10-28): 同签名持续异常每 24h 再提醒一次(归一化后防长期失声)。
# 同日同签名 <24h ⇒ 不重发(旧行为「每轮内容稍有不同就发」正是 10-27 三条的根因)。
CONCLUSION_STATUS_REMIND_HOURS = 24
# 本轮「真发出」的告警邮件数: 只有 notify 确认送达才 +1(被去重/并入摘要 = 0)。
# #309 F2 P1(2026-10-26) 全部外发通道都计入, 一个不落 —— 否则「本轮零告警邮件」判据造假:
#   ① active 升级提醒(见 _active_escalate) ② 停摆级独立直发 ③ 收尾聚合批次
#   ④ check_failed_units 子进程自己发的 severe(子进程尾部 `NOTIFY_SENT=<n>` 标记,
#      **标记缺失按 1 保守计入**: 判不出就当可能发过, 宁漏发状态说明也不发假话)
#   ⑤ 尾部 `--flush-warnings` 批发(结构化 --result-file status=sent)
#   ⑥ 尾部 `--flush-digest` 当日摘要批发(同上)
# 判定点已后移到 ①~⑥ 全部动作之后(见脚本尾部), 顺序变了别再往前挪。
_ALERT_MAIL_COUNTER = {"sent": 0}


def load_alert_state():
    """读 alert_state.json,不存在/异常返回 {}"""
    if not ALERT_STATE_FILE.exists():
        return {}
    try:
        with open(ALERT_STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[warn] 读 alert_state.json 失败(按空 state 处理): {e}", file=sys.stderr)
        return {}


STATE_ACK_FIELDS = ("acknowledged", "ack_owner", "ack_event_id", "ack_note", "last_ack_log")
STATE_NOTIFY_FIELDS = ("notified_event_id", "notified_at", "notified_channels",
                       "last_recovery_notified_event_id", "last_recovery_notified",
                       "last_escalation_notified_event_id", "last_escalation_notified",
                       "last_recovery_notified_channels", "last_escalation_notified_channels",
                       "last_notification_attempt", "notification_claim")
STATE_SHARED_FIELDS = STATE_ACK_FIELDS + STATE_NOTIFY_FIELDS


def _producer_owned(key):
    from ops_legacy_events import owns_event_key
    return owns_event_key(key)


def _quiet_event(key, info, source_run=None):
    """Identity of one open incident, not one poll or one calendar day."""
    if not info.get("event_id"):
        prior = globals().get("_STATE_PRE", {}).get(key) or {}
        if (prior.get("event_id") and prior.get("status") in ("active", "pending")
                and info.get("first_seen") == prior.get("first_seen")):
            info["event_id"] = prior["event_id"]
            info["source_run"] = prior.get("source_run")
        else:
            info["source_run"] = info.get("source_run") or source_run
            identity = ["schedule_monitor", key, info.get("first_seen"), info.get("source_run")]
            info["event_id"] = "schedule:" + hashlib.sha256(
                json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:32]
    return info["event_id"]


def _quiet_source_run(key, info):
    if key.startswith(("public_fund_daily|unit_exit!=0|", "overfit_monitor|unit_exit!=0|")):
        run = info.get("source_run")
        if not isinstance(run, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", run):
            info["source_run"] = None
        return info.get("source_run")  # actual InvocationID or null, never last_run
    task = key.split("|", 1)[0]
    row = next((r for r in globals().get("stats", []) if r.get("task") == task), {})
    run = info.get("source_run") or row.get("invocation_id") or row.get("unit_start") or row.get("last_run")
    return run if isinstance(run, str) else None


def save_alert_state(state):
    """Same lock as ACK/notify; never overwrite concurrent receipt or claim fields."""
    try:
        ALERT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(ALERT_STATE_FILE.parent / ".alert_state.lock", "a") as lock:
            deadline = time.monotonic() + 2
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("alert state lock")
                    time.sleep(0.01)
            # A corrupt file is unknown, never an empty successful baseline.
            disk = json.loads(ALERT_STATE_FILE.read_text()) if ALERT_STATE_FILE.exists() else {}
            if not isinstance(disk, dict):
                raise ValueError("alert state must be object")
            for key, info in list(state.items()):
                if _producer_owned(key):
                    # External producer owns health AND identity, not only receipts.
                    # Never revive a deleted disk entry from this stale snapshot.
                    if key in disk:
                        state[key] = disk[key]
                    else:
                        state.pop(key, None)
                    continue
                old = disk.get(key)
                if key == "notify|feishu_config_missing":
                    if isinstance(old, dict):
                        state[key] = old  # notify owns this condition and its health, not only receipts
                    continue
                if not isinstance(info, dict):
                    continue
                if (info.get("status") in ("active", "pending") and
                        (info.get("message") or "requires_action" in info or
                         (isinstance(old, dict) and old.get("event_id")))):
                    _quiet_event(key, info, _quiet_source_run(key, info))
                if info.get("event_id") and info.get("status") == "recovered":
                    info["requires_action"] = False
                if not isinstance(old, dict):
                    continue
                same = (info.get("event_id") == old.get("event_id")
                        and (bool(info.get("event_id")) or info.get("first_seen") == old.get("first_seen")))
                if same:
                    if old.get("previous_events"):
                        info["previous_events"] = old["previous_events"]
                    for field in STATE_SHARED_FIELDS:
                        if field in old:
                            info[field] = old[field]
                        else:
                            info.pop(field, None)  # includes concurrent --clear
                elif info.get("event_id"):
                    # New incident: retire old claim/receipts without rewriting history.
                    history = list(old.get("previous_events") or [])[-15:]
                    history.append({field: old[field] for field in
                                    ("event_id", "source_run", "status", "first_seen", "last_recovered", "keyword")
                                    + STATE_SHARED_FIELDS if field in old})
                    info["previous_events"] = history
                    for field in STATE_SHARED_FIELDS:
                        info.pop(field, None)
            for key, entry in disk.items():
                if _producer_owned(key) or (key not in state and key not in globals().get("_STATE_PRE", {})):
                    state[key] = entry  # independent concurrent event, not our deletion
            fd, tmp = tempfile.mkstemp(prefix=".alert-state-", dir=ALERT_STATE_FILE.parent)
            try:
                with os.fdopen(fd, "w") as out:
                    os.fchmod(out.fileno(), 0o600)
                    json.dump(state, out, ensure_ascii=False, indent=2)
                    out.write("\n")
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, ALERT_STATE_FILE)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        return True
    except Exception as e:
        print(f"[warn] 写 alert_state.json 失败: {type(e).__name__}", file=sys.stderr)
        return False


def _diff_transition(new_state, pre_state, status):
    """本轮从「非 status」变为 status 的 key 列表(= 本轮新落签/新翻状态的 key)。

    #241 同族(2026-10-09): 用于「先落签后 fire-and-forget 通知」病灶的精确回滚 ——
    只回滚本轮新变 active(告警)/recovered(恢复)的 key, 不动本轮未变化的既有 active
    (持续抑制态)、pending 计数、r5_congestion 状态(无 status 字段) —— 语义最小面。
    """
    out = []
    for k, v in new_state.items():
        if isinstance(v, dict) and v.get("status") == status:
            pv = pre_state.get(k)
            if not (isinstance(pv, dict) and pv.get("status") == status):
                out.append(k)
    return out


def _rollback_transition(new_state, pre_state, status):
    """把本轮新落签(→status)的 key 回滚到本轮开始前的值; 返回回滚条数。

    fail-safe: 通知未确认送达 ⇒ 不落签 ⇒ 下轮重试(条件持续时每轮重发, 通道恢复后首轮
    送达即止)。只回滚本轮 diff, 不动历史状态。
    """
    keys = _diff_transition(new_state, pre_state, status)
    for k in keys:
        if isinstance(new_state.get(k), dict) and new_state[k].get("event_id"):
            continue
        if k in pre_state:
            pv = pre_state[k]
            new_state[k] = dict(pv) if isinstance(pv, dict) else pv
        else:
            new_state.pop(k, None)
    return len(keys)


alert_state = load_alert_state()
# #241 同族(2026-10-09): 本轮开始前状态快照 —— 供「通知未确认送达 ⇒ 回滚本轮新落签」使用
# (病灶: 收尾聚合 save_alert_state 先落签, 之后 fire-and-forget notify 丢返回值 ⇒ 通道全挂时
#  当晚计划任务告警丢失且 state 已落签 ⇒ 条件持续期永不重发)。
_STATE_PRE = {k: (dict(v) if isinstance(v, dict) else v) for k, v in alert_state.items()}
seen_keys_this_run = set()  # 本次运行仍存在的异常 key(防误报恢复)
# 2026-08-14 告警优化 A1: 进行中(未完成)任务集合。dur=null + exit=null = 任务仍在跑。
# 用于: ①进行中超时检测(卡死/异常慢) ②恢复检测跳过进行中任务的 key(防 8-14 误恢复)。
in_progress_tasks = set()

# 2026-08-14 告警优化 A3: 恢复邮件最小静默窗口。同 key 上次恢复(last_recovered)距今
# <30min 则不重复发恢复邮件(防 8-12 振荡: active->recovered->active 快速交替轰炸)。
# 状态仍置 recovered(异常确已消失), 仅抑制恢复邮件。
# 2026-09-24 告警降噪 P1(告警噪音证据 2026-09-24): 30min->6h。计划任务异常 57 封的半噪音
# 根因 = recovered->active 振荡(瞬时异常每轮复现被当"新异常"反复 SEVERE)。6h 同时充当
# 恢复邮件静默窗 + _recurrence_suppressed 复现抑制窗。
# ⚠️ 2026-10-22(#282) 修正注释与实现不一致: 本常量**不**负责「持续 active 仍响」——
#   那是 active 抑制分支的职责, 由 _active_escalate + adr.active_escalation_judge 实现
#   (实际首报受理满既有 24h 且未 ACK ⇒ 同事件升级一次，以事件回执去重)。
RECOVERY_COOLDOWN = timedelta(hours=6)


def _recovery_cooldown_ok(_key, _info):
    """A3: 同 key 上次恢复(last_recovered)距今 <RECOVERY_COOLDOWN(6h) 返回 False(不重复发恢复邮件)。"""
    if _info.get("event_id"):
        return (_quiet_notified(_info) and
                _info.get("last_recovery_notified_event_id") != _info["event_id"])
    _lr = _info.get("last_recovered")
    if not _lr:
        return True
    try:
        _lr_dt = datetime.strptime(_lr, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return True
    return NOW - _lr_dt >= RECOVERY_COOLDOWN


def _recurrence_suppressed(existing, source_run=None):
    """Only a positively identical old observation is a replay, never a new run."""
    return bool(existing and existing.get("status") == "recovered" and source_run
                and existing.get("source_run") == source_run)

# 持续事件保留观察记录；首次未认领超期只升级一次，不按天发相同摘要。
def _quiet_notified(info):
    return (bool(info.get("event_id"))
            and info.get("notified_event_id") == info["event_id"]
            and bool(info.get("notified_at"))
            and any((info.get("notified_channels") or {}).get(c) is True
                    for c in ("email", "telegram", "feishu")))


def _quiet_send(key, entry, phase, subject, body):
    """One event and complete payload; notify owns asynchronous receipt merging."""
    if _producer_owned(key):
        return False
    _quiet_event(key, entry)
    refs = [{"key": key, "event_id": entry["event_id"], "phase": phase,
             "source_run": entry.get("source_run")}]
    save_alert_state(alert_state)
    result_path = None
    try:
        fd, result_path = tempfile.mkstemp(prefix="notify-event-", suffix=".json")
        os.close(fd)
        cmd = [sys.executable, str(REPO / "scripts" / "notify.py"), subject, body,
               "--ops-event-refs", json.dumps(refs), "--result-file", result_path,
               "--alert-log", str(MONITOR_LOG), "--from-prefix", "[恢复]" if phase == "recovery" else "[告警]"]
        if phase != "recovery":
            cmd += ["--tier", "critical"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        outcome = json.loads(Path(result_path).read_text())
        # sent+deferred/info_logged or rc=0 are not channel acceptance.
        accepted = (outcome.get("status") in ("sent", "partial")
                    and any((outcome.get("channels") or {}).get(c) is True
                            for c in ("email", "telegram", "feishu")))
        if accepted:
            _ALERT_MAIL_COUNTER["sent"] += 1
        else:
            print(f"[event-delivery] {key} phase={phase} status={outcome.get('status', 'unknown')}")
        save_alert_state(alert_state)  # merge real sender's receipt, never synthesize one
        return accepted
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"[event-delivery] {key} phase={phase} unknown: {type(exc).__name__}", file=sys.stderr)
        return False
    finally:
        if result_path and os.path.exists(result_path):
            os.unlink(result_path)


def _quiet_route_alerts(batch):
    save_alert_state(alert_state)  # merge CFU/asynchronous notify receipts before deciding
    remaining = list(batch)
    for key, entry in list(alert_state.items()):
        if _producer_owned(key):
            if isinstance(entry, dict) and entry.get("message"):
                remaining = [line for line in remaining if line != entry["message"]]
            continue
        if not isinstance(entry, dict) or entry.get("status") != "active":
            continue
        message = entry.get("message")
        if not message or message not in remaining:
            continue
        task = key.split("|", 1)[0]
        _quiet_event(key, entry, _quiet_source_run(key, entry))
        entry["requires_action"] = True
        if not _quiet_notified(entry):
            _quiet_send(key, entry, "active", f"[告警] {task} {entry.get('keyword', '异常')}",
                        _format_alert_item(message))
        # No broad domain/budget fallback after an event attempt. Failure remains active,
        # unconfirmed and retryable on the next poll, never turned into business recovery.
        remaining = [line for line in remaining if line != message]
    return remaining


def _quiet_core_unit_refs():
    refs = {}
    for unit, task in (("trade-public-fund-daily.service", "public_fund_daily"),
                       ("trade-overfit-monitor.service", "overfit_monitor")):
        observed = globals().get("UNIT_STATES", {}).get(unit) or {}
        invocation = observed.get("invocation_id")
        code = observed.get("code")
        if (observed.get("source") != "systemd" or type(code) is not int or code == 0
                or not isinstance(invocation, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", invocation)):
            continue  # unknown/ledger fallback still belongs to the legacy CFU path
        key = f"{task}|unit_exit!=0|{code}"
        entry = alert_state.get(key)
        if not isinstance(entry, dict) or entry.get("status") != "active":
            continue
        entry["source_run"] = invocation
        _quiet_event(key, entry, invocation)
        entry["requires_action"] = True
        refs[unit] = {"key": key, "event_id": entry["event_id"], "phase": "active",
                      "source_run": invocation, "exit_code": code}
    if refs and not save_alert_state(alert_state):
        return {}  # never hand off ownership based on state that failed to persist
    return refs


def _quiet_route_recoveries(batch):
    managed = set()
    for key, entry in list(alert_state.items()):
        if key == "notify|feishu_config_missing" or not isinstance(entry, dict) or not entry.get("event_id"):
            continue
        task = key.split("|", 1)[0]
        managed.add((task, entry.get("keyword"), entry.get("first_seen")))
        if _producer_owned(key):
            continue
        if entry.get("status") == "recovered":
            entry["requires_action"] = False
            if (_quiet_notified(entry) and
                    entry.get("last_recovery_notified_event_id") != entry["event_id"]):
                _quiet_send(key, entry, "recovery", f"[恢复] {task} {entry.get('keyword', '')}",
                            f"{task} {entry.get('keyword', '')} 的原事件已恢复；"
                            f"首次发现 {entry.get('first_seen')}，恢复 {entry.get('last_recovered')}。")
    # Legacy unreferenced evidence is not silently reclassified as healthy.
    return [r for r in batch if (r.get("task"), r.get("keyword"), r.get("first_seen")) not in managed]


def _active_escalate(entry, key, label):
    """Persistent observation, one unclaimed escalation; ACK never means healthy."""
    if _producer_owned(key) or not isinstance(entry, dict):
        return False
    _quiet_event(key, entry)
    entry["requires_action"] = True
    entry["suppress_count"] = int(entry.get("suppress_count") or 0) + 1
    adr.record_suppression(mechanism="active", key=key, reason="same open event",
                           first_seen=entry.get("first_seen"), source="schedule_monitor", repo=REPO)
    if not _quiet_notified(entry):
        # Legacy/unconfirmed delivery remains visible and can retry; no false sent marker.
        entry.setdefault("message", f"SEVERE: {label} 持续异常，需人工核实；通知受理未确认")
        if entry["message"] not in alerts:
            alerts.append(entry["message"])
        return False
    if entry.get("ack_event_id") == entry["event_id"] and entry.get("acknowledged"):
        return False
    if entry.get("last_escalation_notified_event_id") == entry["event_id"]:
        return False
    try:
        since = datetime.strptime(entry["notified_at"], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        # Notify uses ISO timestamps; retain timezone when present.
        try:
            since = datetime.fromisoformat(entry["notified_at"].replace("Z", "+00:00"))
            since = since.astimezone().replace(tzinfo=None)
        except (ValueError, TypeError):
            return False
    if NOW - since < timedelta(hours=adr.ACTIVE_ESCALATE_AFTER_HOURS):
        return False
    return _quiet_send(key, entry, "escalation", f"[告警] 未认领故障：{label}",
                       f"{entry.get('message', label)}<br>首次受理 {entry['notified_at']}；"
                       f"超过既有 {adr.ACTIVE_ESCALATE_AFTER_HOURS} 小时处置窗口仍未认领。"
                       "请认领并核实业务；同一事件不按天重复升级。")


# 通知分级(2026-08-10): 自愈类(not_loaded/r2_unreachable 等可被 self_heal.sh/网络自愈)
# 连续N次仍异常才通知, 严重类(漏跑/exit失败/数据错)首次即通知。N=2 = 30min(15min频率×2)。
SELF_HEAL_THRESHOLD = 2

# P3(2026-09-29 告警降噪 改动1/2): 连续轮阈值。
#   R2_LAG_CONTINUOUS_THRESHOLD=3: R2 intraday_snapshot 时效滞后单次多为上传间隙瞬时
#     (09-28 13:45/14:15 各 1 封=检查落在上传间隙), 连续 3 轮(≈45min, 15min/轮)仍滞后
#     才 SEVERE; 真断供(前端分时读旧)不会被吞。参照 marker_buffer 计数语义。
#   MISSED_CONTINUOUS_THRESHOLD=2: 单轮漏跑多为瞬时(15:35 轮自动补跑 exit=0), 连续 2 轮
#     (30min, 15min频率×2)仍无运行才 SEVERE; TOLERANCE=30min 窗口内一个 sch 最多被检查 2 轮。
# ⚠️ 2026-10-26 顺序修复(P1, NameError 事故): 本块原先定义在模块尾部(原 1438-1445 行),
#   但下面的漏跑检查是**模块级** `for t in TASKS` 循环, Python 模块级顺序执行 —— 它用到
#   MISSED_CONTINUOUS_THRESHOLD 时该名字尚未绑定 ⇒ 任何任务首次漏跑必 NameError, 整轮监控
#   中止(且脚本末尾 exit 0 ⇒ systemd 恒 success, 完全静默)。故必须定义在所有引用点之前;
#   新增模块级常量的位置约束同此, 由 scripts/check_embedded_py_name_order.py 机检兜底。
R2_LAG_CONTINUOUS_THRESHOLD = 3
MISSED_CONTINUOUS_THRESHOLD = 2

# 1) 漏跑检查：对每个任务的每个计划时点，若 now 落在 [sch, sch+30min] 窗口内
#    且 last_run < sch（任务在该计划时点之后没跑过）= 漏跑
#    非交易日跳过 trading_day_only 任务(避免周末误报: etf 等非交易日脚本不启动,
#    last_run 停周五 < 周末时点 = 误报漏跑)。
#    漏跑 suppress(2026-08-01): 同 task 同 sch 同日首次发 SEVERE, 30min 窗口内
#    后续 suppress 不重发(避免 15:15/15:30 两周期重复 2 封邮件, 2026-08-01 intraday
#    15:05 schedules 表写错致误报 2 封事故)。key 含日期每天独立; 不走恢复检测(漏跑
#    补跑不发恢复邮件, 跨日静默清理)。新时点漏跑是不同 key 仍发 SEVERE(不 suppress 新时点)。
try:
    from app.calendar import is_trading_day as _is_trading_day
    _is_today_trading = _is_trading_day()
except Exception as _e:
    print(f"[warn] is_trading_day 判断失败(按交易日处理不跳过): {_e}", file=sys.stderr)
    _is_today_trading = True  # 降级: 按交易日处理(不跳过检查), 避免漏报


def _stale_hang_event(task, stats_row, unit_states, task_to_unit):
    """#401(2026-12-19): stale 起点交叉 unit 真值 → 仍 active = 真挂死事件(纯函数)。

    背景: `_in_progress_state` 判 "stale"(dur=null 距今 >6h 无结束行)的旧判词
    「任务实际已结束」是**消音假设** —— 2026-12-17 intraday 23h 挂死事故形态恰好是
    stats 侧 dur=null >6h + systemd 侧 ActiveState 恒 active, 旧分支打一行日志就放过。
    现在交叉 unit 真值: systemd 侧仍 active/activating ⇒ 不是陈旧起点, 是真挂死。
    返回事件 dict(含 key/line_sample) 或 None(非挂死: unit 侧已结束/读不到)。
    key 带 task 对象标识(L60 稳定去重键)。
    """
    unit = (task_to_unit or {}).get(task)
    truth = (unit_states or {}).get(unit or "") or {}
    if truth.get("active_state") not in ("active", "activating"):
        return None
    return {
        "key": f"{task}|unit_hang_stale",
        "task": task,
        "unit": unit,
        "active_state": truth.get("active_state"),
        "line_sample": (f"task={task} unit={unit} last_run={(stats_row or {}).get('last_run')} "
                        f"active_state={truth.get('active_state')}"),
    }


def _missed_chain_count(task, alert_state, today_str):
    """#401 D: 同任务当日 missed 槽位数(pending/active 均计)(纯函数)。

    计数口径: alert_state 里 `missed|{task}|*|{today}` 键且状态 pending/active。
    跨日 missed 键(昨日)不计 —— 链路挂死判定只看当日。
    """
    _pf = f"missed|{task}|"
    _sf = f"|{today_str}"
    return sum(
        1 for _k, _v in (alert_state or {}).items()
        if _k.startswith(_pf) and _k.endswith(_sf)
        and (_v or {}).get("status") in ("pending", "active")
    )


for t in TASKS:
    # 非交易日跳过交易日任务的漏跑检查(避免周末误报)
    if t.get("trading_day_only") and not _is_today_trading:
        continue
    log_path = LOG_DIR / t["log"]
    last_run = parse_last_run(log_path)
    last_run_str = last_run.strftime("%Y-%m-%d %H:%M:%S") if last_run else "无"

    for sch_hm in schedules_for_today(t):
        sch = today_schedule(sch_hm)
        # 下界 +60s buffer：launchd StartCalendarInterval 整点触发后，任务脚本有
        # caffeinate + with_lock.py 包装 + mkdir/cd 等启动开销，"开始"行通常延后 3-8s
        # 写入日志。schedule_monitor 同样整点触发(cron Minute=0,15,30,45)，若下界=sch，
        # 读 log 时任务的"开始"行可能还没写入，last_run 解析到上一轮，误报漏跑。
        # 2026-07-23 事故：rzhb/futures/etf 多次整点竞态误报(21:00 futures/21:30 etf/
        # 23:00 rzhb)，下一个 15min 周期自愈 OK。+60s 下界根治：sch+60s <= NOW 才检查，
        # 给任务 1 分钟启动 buffer，覆盖 launchd 启动+写"开始"行的延迟。
        if sch + timedelta(seconds=60) <= NOW <= sch + TOLERANCE:
            # now 在容忍窗口内，检查任务是否在 sch 之后跑过
            if last_run is None or last_run < sch:
                # 漏跑 suppress: key 含日期, 每天每时点独立(不 suppress 新时点)
                missed_key = f"missed|{t['task']}|{sch_hm}|{NOW.strftime('%Y-%m-%d')}"
                seen_keys_this_run.add(missed_key)  # 标记本次仍存在(防误恢复)
                _existing = alert_state.get(missed_key)
                if _existing is None or _existing.get("status") != "active":
                    # 2026-09-29 告警降噪(改动2): 单轮漏跑多为瞬时(09-28 15:02 漏跑 15:35 轮
                    # 自动补跑 exit=0), 首轮记 pending 不通知; 连续 2 轮(30min, 15min频率×2)
                    # 仍无运行 = 真漏跑(非瞬时自愈)才 SEVERE。TOLERANCE=30min 窗口内一个 sch
                    # 最多被检查 2 轮, 故连续 2 轮即覆盖窗口; 窗口内补跑成功(last_run>=sch)
                    # 不进本分支, pending 自然失效(次日 key 含日期独立)。
                    _existing_first = _existing.get("first_seen") if _existing else None
                    _missed_c = (_existing.get("consecutive_count") or 0) + 1 if _existing else 1
                    if _missed_c >= MISSED_CONTINUOUS_THRESHOLD:
                        # 连续 2 轮仍漏跑 = 真漏跑(非瞬时自愈)
                        alerts.append(
                            f"SEVERE: {t['task']} 漏跑 计划<{sch_hm}> toler<30min> "
                            f"now<{NOW.strftime('%Y-%m-%d %H:%M:%S')}> last_run<{last_run_str}>"
                        )
                        alert_state[missed_key] = {
                            "status": "active",
                            "first_seen": _existing_first or NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "consecutive_count": _missed_c,
                            "keyword": f"missed<{sch_hm}>",
                            "line_sample": f"last_run<{last_run_str}>",
                            "message": alerts[-1],
                            "requires_action": True,
                        }
                    else:
                        alert_state[missed_key] = {
                            "status": "pending",
                            "first_seen": _existing_first or NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "consecutive_count": _missed_c,
                            "keyword": f"missed<{sch_hm}>",
                            "line_sample": f"last_run<{last_run_str}>",
                        }
                        print(
                            f"[missed-buffer] {t['task']} 漏跑 计划<{sch_hm}> 连续{_missed_c}/"
                            f"{MISSED_CONTINUOUS_THRESHOLD} 轮, 暂不通知(单轮=瞬时, 补跑即自愈)"
                        )
                else:
                    # 已 active = 抑制不重发, 但满 24h 强制升级提醒一次(_active_escalate)
                    _active_escalate(_existing, missed_key,
                                     f"{t['task']} 漏跑 计划<{sch_hm}>")

# #401 D 增强(2026-12-19): 同任务当日 missed 槽位 >=3 → 聚合升级一封「疑似链路挂死」。
# 背景: 2026-12-17 intraday 23h 挂死期间, 单槽 missed 告警逐条发(每条只说「这一槽漏跑」),
# 看不出「整条链停了」的全貌。当日累计 >=3 槽 = 疑似链路级挂死(单任务一整天没动)。
# 阈值 3 依据: 盘中任务 intraday 每 10min 一槽, 连续 3 槽(30min)无运行已排除「单槽瞬时
# 抖动」; 盘后任务(1-2 槽/天)当日 3 槽已 = 全天没跑。
# key 带日期({task}|missed_chain|{YYYY-MM-DD}), 恢复循环按 missed 同款语义处理
# (同日保持 active 不发恢复、跨日静默清理, 见恢复循环 missed| 分支)。
_MISSED_CHAIN_THRESHOLD = 3
_today_str_mc = NOW.strftime("%Y-%m-%d")
for _t_mc in TASKS:
    _tk_mc = _t_mc.get("task")
    _mc_n = _missed_chain_count(_tk_mc, alert_state, _today_str_mc)
    if _mc_n >= _MISSED_CHAIN_THRESHOLD:
        _ck_mc = f"{_tk_mc}|missed_chain|{_today_str_mc}"
        seen_keys_this_run.add(_ck_mc)
        _cex_mc = alert_state.get(_ck_mc)
        if _cex_mc is None or _cex_mc.get("status") != "active":
            alerts.append(
                f"SEVERE: {_tk_mc} 当日已 {_mc_n} 个槽位 missed(>= {_MISSED_CHAIN_THRESHOLD}), "
                f"疑似链路级挂死 —— 2026-12-17 同款病灶(intraday 挂死 23h)即此形态, "
                f"需人工查 journalctl 与任务日志, 而非逐条补跑"
            )
            alert_state[_ck_mc] = {
                "status": "active",
                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "keyword": f"missed_chain>={_MISSED_CHAIN_THRESHOLD}",
                "line_sample": f"task={_tk_mc} date={_today_str_mc} missed_slots={_mc_n}",
                "message": alerts[-1],
                "requires_action": True,
            }
        else:
            _active_escalate(_cex_mc, _ck_mc, f"{_tk_mc} 疑似链路挂死")

# 2) 退出失败检查：从 schedule_stats.json 读 last_exit（非 null 且非 0 = 失败）
#    去重(2026-07-25)：exit!=0 但 last_run 距今 >24h 的旧告警不重复 SEVERE。
#    根因场景：etf_national_team 7/24 20:07 collector crash last_exit=143(假告警)，
#    根因已闭环(bba5ecaa deploy根治 + 6824a43c 真实exit code + c1921857 ProcessPool修crash)，
#    但 stats 旧记录未清(周末不跑，周一 20:07 跑才更新)，schedule_monitor 每15min读到
#    exit=143 非0 -> 持续 SEVERE 告警邮件约192封。
#    去重2(2026-07-30)：exit!=0 走 alert_state.json suppress(与 log异常关键词路径对称)。
#    根因场景：etf_national_team 7/29 21:30 exit=1(deploy rebase失败,a4f48c26修复前),
#    24h 内 schedule_monitor 每15min读到 exit=1 -> 持续 SEVERE 邮件约50封(轰炸用户)。
#    根因:exit!=0 路径只做24h stale去重,没走 alert_state suppress(每15min append SEVERE)。
#    修复:同task同exit_code首次发SEVERE+写state active,持续suppress,exit变0/null发恢复邮件。
#    规则：last_run 距今 >24h 且 exit!=0 = 旧问题(任务超1天没跑)，等下次任务跑更新
#    stats 自动清除，降级 log INFO 不重复 SEVERE；最近 24h 内 exit!=0 首次发SEVERE+suppress(不重发)。
# 2026-07-25: 跑前刷新 schedule_stats.json(保证读最新,不读滞后旧值)。
# 根因:schedule_monitor 每15min跑,但 schedule_stats.json 只在各任务脚本结尾刷新,
# 若任务没跑(如周末),json 滞后旧值(如 etf 143 假告警),schedule_monitor 持续读旧值误告警。
# 跑前调 gen_schedule_stats.py 重生成(读最新 launchd.log),保证读到当前真实状态。
STATS_REFRESH_OK = True
try:
    _stats_refresh = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "gen_schedule_stats.py")],
        capture_output=True, text=True, timeout=60,
    )
    # #309 F1(2026-10-25): 只兜异常不够 —— gen_schedule_stats.py 顶层没有 try/except,
    # 任何未捕获异常都表现为「进程退出码 1」而不是 raise, 旧写法会把它漏判成刷新成功
    # ⇒ 结论层照打「OK 所有任务」= 残余假 OK。现在按返回码判定。
    # stderr 只留最后一行(截断 200 字)便于排查, 不整段打印(防刷屏/带出敏感内容)。
    if _stats_refresh.returncode != 0:
        STATS_REFRESH_OK = False
        _err_tail = [ln for ln in (_stats_refresh.stderr or "").strip().splitlines() if ln.strip()]
        _err_tail = (_err_tail[-1].strip()[:200] if _err_tail else "")
        print(f"[warn] gen_schedule_stats 退出码 {_stats_refresh.returncode}"
              f"(读旧 schedule_stats.json): {_err_tail}", file=sys.stderr)
except Exception as e:
    # #309 P1b(2026-10-25): 刷新失败 = 本轮只能读旧快照。旧行为只打一行 stderr warn,
    # 结论仍可能打「OK 所有任务」⇒ 用户看到假绿。现在显式传给结论层, 一律不判 OK。
    STATS_REFRESH_OK = False
    print(f"[warn] gen_schedule_stats 刷新失败(读旧 schedule_stats.json): {e}", file=sys.stderr)

# ── #309 W3/W5: 46 unit 真值扫描(含 3 自监控; ledger 单写者=本监控) ──
# 覆盖口径: 43 业务/基础进执行统计表(含 ops-monitor / simtrade-export), 3 自监控不入表但仍做 unit 级体检。
EXIT_MODE = ut.exit_source_mode() if ut else "log"
UNIT_REGISTRY = list(gss.UNIT_REGISTRY) if gss else []
UNIT_REGISTRY_UNITS = {r.get("unit") for r in UNIT_REGISTRY if r.get("unit")}
# #401: task -> unit 映射(stale 分支交叉 unit 真值用; 与 gen_schedule_stats._UNIT_BY_TASK 同源)
_TASK_TO_UNIT = {r.get("task"): r.get("unit") for r in UNIT_REGISTRY
                 if r.get("task") and r.get("unit")}
SYSTEMD_TRUTH_ON = bool(ut and EXIT_MODE == "systemd" and ut.systemd_available())
UNIT_STATES = {}
UNIT_LEDGER = ut.load_ledger(ut.default_ledger_path(REPO)) if ut else {}
if SYSTEMD_TRUTH_ON:
    try:
        _raw_units = ut.read_unit_states([r["unit"] for r in UNIT_REGISTRY])
        for _r in UNIT_REGISTRY:
            _u = _r["unit"]
            _st = ut.derive_unit_state(_u, _raw_units.get(_u) or {})
            UNIT_STATES[_u] = ut.merge_ledger_state(_st, UNIT_LEDGER.get(_u), NOW)
        try:
            _ledger_new = ut.update_ledger_records(UNIT_STATES, UNIT_LEDGER, NOW)
            ut.save_ledger_atomic(ut.default_ledger_path(REPO), _ledger_new, NOW)
        except Exception as _e_lg:
            print(f"[warn] unit ledger 写入失败(不阻塞告警): {_e_lg}", file=sys.stderr)
    except Exception as _e_sw:
        SYSTEMD_TRUTH_ON = False
        print(f"[warn] unit 真值扫描失败(降级仅日志口径): {_e_sw}", file=sys.stderr)

STALE_EXIT_THRESHOLD = timedelta(hours=24)

# #162(2026-10-05, 云上健康巡检 D2 P1-b): "进行中"判定的陈旧起点上限。
# 背景: last_duration_sec 为 null 有二义性 —— ① 任务真在跑(有 start 无 end, gen 写 null);
#   ② 最新一次运行的"结束"行没写出(被 systemd TimeoutStartSec 杀 / 漏写),使该 start 永远
#   无配对 → gen_schedule_stats 取 pending_start=它 → last_duration_sec=null,但任务其实早已结束。
# 实例(s06 09-28~09-30): s06_snapshot.sh 三次跑到 R2 段被 systemd 600s 杀在内层 run_to 900s
#   无梯度,日志只留"开始"无"结束",pending=09-30 距今数天;而 last_exit=0(取最近一次 systemd
#   退出码,含 10-02 节假日跳过那次)。monitor 旧判据 `dur is None and last_exit in (None,0)` 把
#   它当"在跑" → in_progress_tasks → 恢复循环永久 hold 住 09-28 的 `s06_snapshot|exit!=0|143`
#   老告警,与"任务已恢复成功(机检六项全 PASS)"的真实状态自相矛盾(D2 P1-b 报告的"残留 hold")。
# 判据: 仅当最新 start 距今 <= IN_PROGRESS_MAX_AGE 才视为"在跑"。
# 取值 6h 依据(两条都要满足):
#   ① 必须显著大于"合法运行"的最长耗时,否则真在跑的任务被踢出 in_progress -> A1 停止检查
#      且其 in_progress_timeout 告警会被误判"已恢复"。实测最长合法运行 = update_all
#      DUR_THRESHOLDS 8100s(2.25h) + IN_PROGRESS_BUFFER 30min = 2.75h;取 2x 余量
#      (memory selftest-window-two-x-period: 窗口须 >= 机制周期 2 倍) -> 5.5h -> 取 6h。
#      ⚠️ 3h 曾考虑(对齐 gen MAX_GAP_SEC)但会踩坑: A1 在 sch+2.75h 才首报,3h 时任务
#         恰好刚出窗口 -> 报完 15min 就"已恢复"(假恢复),故不可取。
#   ② 必须有限(旧代码无上限)才能让"被杀的陈旧起点"自愈: s06 那次 5 天,6h 上限使它在
#      上线后的第一次巡检即退出 in_progress,09-28 老告警如实恢复(D2 P1-b 的正解)。
# 残余(如实登记, 见汇报): 真"卡死">6h 的任务会掉出集合 -> 其 in_progress_timeout 会被
#   报"已恢复"。可接受: A1 早在 2.75h 已 SEVERE 报过(人工已介入),且次日该任务未完成
#   会被"漏跑"检查再报;>6h 未完成属需人工介入的事故态,不再符合"在跑"语义。
IN_PROGRESS_MAX_AGE = timedelta(hours=6)


def _in_progress_state(_s, _now):
    """#162: 单条 stats 的"进行中"判定 -> "running" / "stale" / "no"。

    dur=null(有 start 无 end, gen 写 null)有二义性: "running"=真在跑; "stale"=最新 run
    无结束行的陈旧起点(被 systemd 杀/漏写结束行 -> gen 取它当 pending_start -> 永远 dur=null,
    任务实际早已结束)。"no"=不适用(已完成/非受监控任务/已失败/last_run 不可解析)。
    判据与取值依据(6h)见上方 IN_PROGRESS_MAX_AGE 注释。
    纯函数(只读入参 + 模块常量), 与 scripts/tests/test_monitor_resource_inprogress_20261005.py
    共用同一份实现(防"测试里另写一份判定"的静默漂移)。
    """
    if _s.get("last_duration_sec") is not None:
        return "no"
    if _s.get("task") not in DUR_THRESHOLDS:
        return "no"
    if _s.get("last_exit") not in (None, 0):
        return "no"
    _lr = _s.get("last_run") or ""
    if not _lr:
        return "no"
    try:
        _age = _now - datetime.strptime(_lr, "%Y-%m-%d %H:%M")
    except ValueError:
        return "no"
    return "running" if _age <= IN_PROGRESS_MAX_AGE else "stale"


# ── #309 W3: 结论行合成(纯函数, AST 可抽取; 单测 test_309_ok_line_truth) ──
# 铁律: 只有「无退出失败 + 无漏跑 + 无未知退出码 + 无 CFU failed」才允许打
# 「OK 所有任务按计划执行」; 覆盖数必须每次写明(46/46 或仅日志 17/43)。
COVERAGE_BUSINESS_TOTAL = 43
COVERAGE_SELF_MONITOR = 3
LOG_CALIBER_COVERAGE = 17


def _unit_short_name(unit):
    """trade-pf-score-daily.service → pf-score-daily(结论行用短名)。"""
    u = str(unit or "")
    if u.startswith("trade-"):
        u = u[len("trade-"):]
    if u.endswith(".service"):
        u = u[:-len(".service")]
    return u


def _fmt_time_part(dt, ref_date):
    """同一参照日 → HH:MM:SS; 跨日 → MM-DD HH:MM:SS(X1 逐字口径)。"""
    if dt is None:
        return "?"
    if ref_date is not None and dt.date() == ref_date:
        return dt.strftime("%H:%M:%S")
    return dt.strftime("%m-%d %H:%M:%S")


def _fmt_span(start, exit_ts, now):
    """起止时间展示: 16:00:01→16:10:01 / 10-23 20:35:01→20:58:01。"""
    if not start or not exit_ts:
        return ""
    try:
        s = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
        e = datetime.strptime(exit_ts, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return ""
    return f"{_fmt_time_part(s, now.date())}→{_fmt_time_part(e, s.date())}"


def _stat_exit_code(s):
    """单行最终退出码: 优先 unit 真值, 回退 last_exit(0/None 视为无失败)。"""
    code = s.get("unit_exit")
    if code in (None, 0):
        code = s.get("last_exit")
    return code


def _migrate_unit_owned_keys(task, unit_code, last_code, alert_state, seen_keys, now_str):
    """unit 通道接管 stats 行时的一次性键迁移(P2 假恢复根治, 2026-10-25)。

    旧键 `{task}|exit!=0|{code}` 曾由 exit 通道登记; 新口径下该行被 unit 通道接管
    (`{task}|unit_exit!=0|{code}`), 旧键本轮不会进 seen ⇒ 恢复环会误发「已恢复」
    邮件, 而同一轮新键首报 SEVERE = 用户同时收到「故障」和「已恢复」(与事实相反)。

    做法: 旧键一律加进 seen(恢复环跳过); 仍 active 的旧键静默退休
    (status=recovered + recovery_reason, 说明是键迁移, 不是真恢复), **不发恢复邮件**。
    新键也加 seen: stats 有非 0 码但本轮无事件(ledger-stale 不告警)时, 恢复环不许
    把仍然存在的失败判成已消失。返回被退休的旧键列表(供审计/测试)。
    """
    moved = []
    codes = []
    for code in (unit_code, last_code):
        if code not in (None, 0) and code not in codes:
            codes.append(code)
    for code in codes:
        old = f"{task}|exit!=0|{code}"
        seen_keys.add(old)
        info = (alert_state or {}).get(old)
        if isinstance(info, dict) and info.get("status") == "active":
            info["status"] = "recovered"
            info["last_recovered"] = now_str
            info["recovery_reason"] = ("migrated_to_unit_key" if code == unit_code
                                       else "superseded_by_new_code")
            moved.append(old)
    if unit_code not in (None, 0):
        seen_keys.add(f"{task}|unit_exit!=0|{unit_code}")
    return moved


def _truth_source(s):
    """stats 行 unit 退出码的真实来源: 优先 unit_exit_source(新), 回退 exit_source(旧)。

    #309 P1b(2026-10-25): gen_schedule_stats 的 `exit_source` 在可信时统一写 systemd,
    ledger/ledger-stale 只体现在新字段 `unit_exit_source`; 判断「账本补位码能否告警」
    必须看后者, 否则重启补位旧码会被当 systemd 真值发 SEVERE。
    """
    if not isinstance(s, dict):
        return None
    return s.get("unit_exit_source") or s.get("exit_source")


def _unit_channel_owns_row(s, systemd_truth_on):
    """P2-3(2026-10-25): 该 stats 行是否由 unit 通道唯一负责。

    True = systemd 真值明确非 0 ⇒ 由 `{task}|unit_exit!=0|{code}` 一跳登记,
    既有 exit 通道必须跳过, 否则 stats 刷新前后同一故障会两跳两次。
    来源判断见 `_truth_source`(ledger/ledger-stale 不再被误认成 systemd)。
    """
    return bool(systemd_truth_on and isinstance(s, dict)
                and _truth_source(s) in ("systemd", "ledger", "ledger-stale")
                and s.get("unit_exit") not in (None, 0))


STATS_FRESH_WINDOW = timedelta(hours=24)


def _row_failure_ts(s):
    """stats 行失败发生时间(判断新鲜度)。解析不到 → None(不猜)。"""
    for key in ("unit_exit_ts", "unit_start"):
        raw = s.get(key) if isinstance(s, dict) else None
        if not raw:
            continue
        try:
            return datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    raw_lr = (s or {}).get("last_run") or ""
    if raw_lr:
        try:
            return datetime.strptime(raw_lr, "%Y-%m-%d %H:%M")
        except ValueError:
            return None
    return None


def _stats_failure_fresh(s, now, window=STATS_FRESH_WINDOW):
    """stats 行非 0 码是否足够新鲜(默认 24h)。**没有时间可判 = 不新鲜**(防旧码假报)。

    只约束「是否发邮件」; 结论行展示非 0 码不受此限(硬不变式: 非 0 绝不打 OK)。
    """
    ts = _row_failure_ts(s)
    return bool(ts is not None and now - ts <= window)


def _stats_failure_alertable(s, now):
    """stats 行非 0 码能否作为**邮件告警**依据(不是结论行依据)。

    可采信: systemd / ledger(账本补位), 且近 24h 内。
    ledger-stale = 账本之后 unit 又跑过(记录被清空), 码的新鲜度未确认 → 不据此发
    SEVERE, 但结论行照常展示并标注原因(可见性由结论行兜底, 见 `_failure_detail`)。
    """
    if not isinstance(s, dict) or s.get("unit_exit") in (None, 0):
        return False
    if _truth_source(s) not in ("systemd", "ledger"):
        return False
    return _stats_failure_fresh(s, now)


def _unit_channel_will_register(unit, unit_states, systemd_truth_on, registry_units,
                                stats_row=None, now=None):
    """该 unit 的失败会不会由 `_unit_alert_events` 真正登记(各通道 defer 的唯一判据)。

    只有「本通道确实会产出一个可登记事件」才允许别的通道让位; 任何不确定 → False,
    让调用方照常登记(宁可多一条, 不许双静默)。
    """
    if not systemd_truth_on:
        return False
    if unit not in (registry_units or ()):
        return False
    st = (unit_states or {}).get(unit) or {}
    code = st.get("code")
    if code not in (None, 0) and st.get("source") != "ledger-stale":
        return True
    # live 读不到 → stats 兜底, 与 `_unit_alert_events` 用同一判据
    return bool(code is None and now is not None
                and _stats_failure_alertable(stats_row, now))


def _stats_failure_covered(s, now):
    """stats 行失败是否已被**某个真实通道**登记(供 failed 循环 `_fcovered` 用)。

    - unit 真值/可信账本码 + 新鲜 → unit 通道会登记
    - 日志口径非 0 且 last_run 在 24h 内 → exit!=0 通道会登记(stale 降级不登记)
    任何「时间判不出来」都算未覆盖 → 调用方必须自己登记(不许双静默)。
    """
    if not isinstance(s, dict):
        return False
    if _stats_failure_alertable(s, now):
        return True
    code = s.get("last_exit")
    if code in (None, 0) or _truth_source(s) not in ("log", "log-deploy", "log-collect"):
        return False
    lr = s.get("last_run") or ""
    if not lr:
        return False
    try:
        return now - datetime.strptime(lr, "%Y-%m-%d %H:%M") <= STATS_FRESH_WINDOW
    except ValueError:
        return False


def _failed_stats(stats):
    """退出失败行(systemd 真值优先; 同 task 只留第一条; systemd 失败排前)。"""
    out, seen = [], set()
    for s in stats:
        if not isinstance(s, dict):
            continue
        code = _stat_exit_code(s)
        if code in (None, 0):
            continue
        task = s.get("task") or "?"
        if task in seen:
            continue
        seen.add(task)
        out.append(s)
    sys_rows = sorted([s for s in out if s.get("unit_exit") not in (None, 0)],
                      key=lambda s: s.get("unit") or "")
    log_rows = [s for s in out if s.get("unit_exit") in (None, 0)]
    return sys_rows + log_rows


def _failure_name(s):
    if s.get("unit") and s.get("exit_source") in ("systemd", "ledger", "ledger-stale"):
        return _unit_short_name(s["unit"])
    return s.get("task") or "?"


def _failure_detail(s, now):
    """单条失败明细(退出码 + 源 + 起止; exit_conflict 时附日志侧证据)。"""
    code = _stat_exit_code(s)
    if s.get("exit_conflict"):
        bits = f"exit={code}, 源={s.get('exit_source') or 'unknown'}"
        logs = []
        if s.get("log_deploy") is not None:
            logs.append(f"日志 deploy={s['log_deploy']}")
        if s.get("log_collect") is not None:
            logs.append(f"采集={s['log_collect']}")
        if s.get("log_exit_field") is None and logs:
            logs.append("且无 退出码=")
        if logs:
            bits += "; " + " ".join(logs)
        return bits + ", exit_conflict=true"
    if s.get("unit_exit") is not None and s.get("unit_result"):
        bits = f"Result={s['unit_result']}, exit={code}"
        span = _fmt_span(s.get("unit_start"), s.get("unit_exit_ts"), now)
        if span:
            bits += f", {span}"
        # #309 P3(2026-10-25): 账本补位码的新鲜度未确认 → 不据此发 SEVERE
        # (见 _stats_failure_alertable), 必须在结论行写明原因, 不许静默消失。
        if _truth_source(s) == "ledger-stale":
            bits += "(账本补位码, 新鲜度未确认, 不单独告警)"
        elif _truth_source(s) == "ledger":
            bits += "(账本补位码)"
        return bits
    return f"exit={code}"


def _coverage_text(stats):
    total = len([s for s in stats if isinstance(s, dict)]) + COVERAGE_SELF_MONITOR
    expected = COVERAGE_BUSINESS_TOTAL + COVERAGE_SELF_MONITOR
    return f"覆盖 {total}/{expected}({COVERAGE_BUSINESS_TOTAL} 业务+基础, {COVERAGE_SELF_MONITOR} 自监控)"


def _cfu_failed_units(out):
    """从 check_failed_units.py 输出提取 failed unit 短名列表(纯函数, 供单测)。

    真实输出形状(scripts/check_failed_units.py:759):
      `CHECK_FAILED_UNITS_FAIL(N 项): 云上 failed unit: a.service, b.service | 其他问题`
    N 是**问题类别数**, 不是 unit 数(今日 2 个 failed unit 却显 1 类 ⇒ 旧文案「1 个
    云上 unit failed」误导)。这里按真实的 unit 名列表提取, 结论行直接展示名字。
    """
    m = re.search(r"云上 failed unit: ([^|]+)", out or "")
    if not m:
        return []
    names = []
    for raw in m.group(1).split(","):
        name = raw.strip()
        if name:
            names.append(_unit_short_name(name))
    return names


def _build_conclusion(stats, now, cfu_failed=0, alerts=0,
                      mode="systemd", systemd_available=True, cfu_units=None,
                      unit_failures=None, stats_refresh_ok=True, unit_pending=None):
    """合成唯一结论行。返回文本(不含时间前缀)。纯函数, 供单测 AST 抽取。

    「OK 所有任务」只允许在 **alerts 空 + CFU failed 空 + 未知退出码空 + 漏跑空 +
    退出失败空 + stats 刷新成功** 时出现(方案 W3 铁律); 任一非空都必须显式写明, 不许假 OK。

    P2-6(2026-10-25): 未知判据从「只认 exit_source=='unknown'」扩为「不在已知成功/失败
    口径集合内都算无法确认」—— never-ran / no-record / missing / unknown-result 都是
    systemd 明确表示「没有可信终态」, 不许被当成成功放过 OK。`running`(运行中)例外:
    在跑不等于失败/无记录, 保留旧行为(不阻断 OK)。

    P1b(2026-10-25) 双盲修复:
      - `unit_failures`: monitor 自己 live 读到的失败(即使 stats 行仍绿/为 running)。
        非空即不得打 OK(去重不发邮件时, 结论行就是可见性兜底)。
      - `stats_refresh_ok=False`: 本轮 stats 刷新失败、读的是旧快照 ⇒ 无法确认成功,
        不得打 OK(旧行为只打一行 stderr warn, 结论照打 OK)。
      - **信息不截断**: 旧实现「有失败/漏跑就提前 return」会吞掉「退出码未知 N 个」,
        现在全部拼进同一行。
    """
    stats = [s for s in (stats or []) if isinstance(s, dict)]
    if mode != "systemd" or not systemd_available:
        fails = _failed_stats(stats)
        if fails:
            names = "; ".join(
                f"{s.get('task')}(exit={_stat_exit_code(s)})" for s in fails)
            return (f"{len(fails)} 个任务退出失败: {names}; "
                    f"覆盖 {LOG_CALIBER_COVERAGE}/{COVERAGE_BUSINESS_TOTAL}(仅日志口径)")
        if alerts:
            return (f"有 {alerts} 条告警(见上方), 不判 OK"
                    f"(仅日志口径, 覆盖 {LOG_CALIBER_COVERAGE}/{COVERAGE_BUSINESS_TOTAL}); 本机无 systemd")
        if not stats_refresh_ok:
            return (f"stats 刷新失败(本轮读旧快照), 不判 OK"
                    f"(仅日志口径, 覆盖 {LOG_CALIBER_COVERAGE}/{COVERAGE_BUSINESS_TOTAL}); 本机无 systemd")
        return (f"OK(仅日志口径, 覆盖 {LOG_CALIBER_COVERAGE}/{COVERAGE_BUSINESS_TOTAL}; "
                "本机无 systemd)")
    fails = _failed_stats(stats)
    missed = [s for s in stats if s.get("unit_missed")]
    coverage = _coverage_text(stats)
    known_sources = ("systemd", "ledger", "ledger-stale", "log", "log-deploy",
                     "log-collect", "running")
    unknown = [s for s in stats
               if s.get("exit_source") not in known_sources and not s.get("unit_missed")]
    parts = []
    if fails:
        bits = [f"{_failure_name(s)}({_failure_detail(s, now)})" for s in fails]
        parts.append(f"{len(fails)} 个任务退出失败: " + "; ".join(bits))
    # live 实测失败(unit 通道)与 stats 行失败按 task/unit 去重, 只补 stats 没覆盖的部分。
    extra_live = []
    if unit_failures:
        seen = {s.get("task") for s in fails} | {s.get("unit") for s in fails}
        for lf in unit_failures:
            if not isinstance(lf, dict):
                continue
            if lf.get("task") in seen or lf.get("unit") in seen:
                continue
            seen.add(lf.get("task"))
            seen.add(lf.get("unit"))
            name = _unit_short_name(lf.get("unit")) if lf.get("unit") else (lf.get("task") or "?")
            extra_live.append(
                f"{name}(live exit={lf.get('code')}, 源={lf.get('source') or 'systemd'})")
        if extra_live:
            parts.append(f"live 实测另有 {len(extra_live)} 个失败: " + "; ".join(extra_live))
    # 「漏跑 N」在有任何失败时一并写明(旧文案保留, 防读者以为漏跑未检查)。
    # ★5b 补强(2026-10-28 审查 F3): 能拿到任务名就一并写明 —— 「漏跑 1」换个人/换个任务
    # 是真不同的判别维度, 只留个数会被签名合并成同一故障(读者也看不到是谁漏)。
    if fails or extra_live or missed:
        _missed_names = sorted({str(s.get("task")) for s in missed if s.get("task")})
        if _missed_names:
            parts.append(f"漏跑 {len(missed)}: " + "、".join(_missed_names))
        else:
            parts.append(f"漏跑 {len(missed)}")
    if unknown:
        parts.append(f"退出码未知 {len(unknown)} 个(无法确认成功)")
    # 修2(2026-11-24): monitor ACK 对账 pending 不是已确认故障(不发信、不制造恢复对),
    # 但也不能假 OK —— 作为 unknown 可见地写进结论行。
    if unit_pending:
        _pbits = []
        for _p in unit_pending:
            if not isinstance(_p, dict):
                continue
            _nm = _unit_short_name(_p.get("unit")) if _p.get("unit") else (_p.get("task") or "?")
            _pbits.append(f"{_nm}({_p.get('reason')})")
        if _pbits:
            parts.append(f"monitor ACK 对账暂未确认 {len(_pbits)} 个(不首报): " + "; ".join(_pbits))
    if alerts:
        parts.append(f"有 {alerts} 条告警(见上方), 不判 OK")
    if not stats_refresh_ok:
        parts.append("stats 刷新失败(本轮读旧快照), 无法确认成功, 不判 OK")
    if cfu_failed:
        units = [u for u in (cfu_units or []) if u]
        if units:
            parts.append(f"{len(units)} 个云上 unit 处于 failed 状态: "
                         f"{'、'.join(units)} (详见 [196])")
        else:
            parts.append(f"{cfu_failed} 类云上 unit 巡检问题 (详见 [196])")
    if parts:
        parts.append(coverage)
        return "; ".join(parts)
    return f"OK 所有任务按计划执行，无漏跑，无退出失败; {coverage}"


# ── #309 F2(2026-10-26): 结论「状态说明」邮件(可见性补位) ────────────────────
# 纯函数 + 依赖注入(notify_runner / save_state), 单测 AST 直接提取本段, 不跑业务脚本、
# 不真实外发(§18 L48)。判据与落签语义见顶部常量注释。
def _conclusion_is_ok(concl):
    """结论行是否为 OK(两种 OK 文案都以 OK 开头: 「OK 所有任务…」/「OK(仅日志口径…」)。"""
    return str(concl or "").strip().startswith("OK")


# ★5b 批次2(2026-10-28): 结论里「一个失败/异常对象」的三元组形态:
#   foo.service(Result=failed, exit=1, 09:26:00→09:41:00)   ← _failure_detail 主形态
#   foo.service(exit=1, 源=...; ..., exit_conflict=true)     ← 冲突形态(无 Result)
#   bar(live exit=1, 源=systemd)                             ← live 实测补充
_CONCLUSION_PAIR_RE = re.compile(
    r"([A-Za-z0-9_.-]+)\((?:Result=([a-z-]+), exit=(\d+)"
    r"|live exit=(\d+), 源=([a-z-]+)"
    r"|exit=(\d+))")


def _conclusion_signature(concl):
    """★5b 归一化签名: 只留「任务名 + Result/exit」三元组 + 结构性计数 + 名单, 丢掉时间戳/耗时。

    F3(2026-10-28 审查): failed unit / 漏跑任务的**名单**也进签名(排序去重归一);只留个数会让
    「单位换人」的真故障被同一签名吞掉。名单拿不到时退回只留个数, 并由 24h 再提醒兜底。

    病灶(10-27 三条 / 10-26 一条): 结论文本里的起止时间(09:26:00→09:41:00)每轮都变,
    旧实现对全文 md5 ⇒ 每轮换新 key ⇒ 立即再发一封「状态说明」。归一化后同一故障集合签名
    稳定; 持续异常靠 24h 再提醒(_conclusion_remind_due)保证不长期失声。
    正则不匹配(新文案形态)⇒ 回退原文(当前行为), 不静默丢信息。
    """
    txt = str(concl or "").strip()
    if not txt:
        return ""
    pairs = []
    for m in _CONCLUSION_PAIR_RE.finditer(txt):
        name = m.group(1)
        if m.group(2) is not None:
            pairs.append(f"{name}|Result={m.group(2)}|exit={m.group(3)}")
        elif m.group(4) is not None:
            pairs.append(f"{name}|live|exit={m.group(4)}|源={m.group(5)}")
        else:
            pairs.append(f"{name}|exit={m.group(6)}")
    extras = []
    # 计数 **+ 名单** 都要进签名(2026-10-28 审查 F3): 只留个数 ⇒「failed 的 unit 从 A 换成 B」
    # 或「漏跑的任务换了人」会被同一签名吞掉, 真故障判别维度丢失(可见性判别维度)。
    # 名单排序+去重后归一, 防采集顺序抖动制造假"新故障"反复发信。
    def _norm_names(raw):
        return ",".join(sorted({
            _n.strip() for _n in re.split("[、,]", raw or "") if _n.strip()}))

    _m = re.search(r"漏跑 (\d+)(?:\s*个任务)?(?::\s*([^;]+))?", txt)
    if _m:
        _n = _norm_names(_m.group(2))
        extras.append(f"missed={_m.group(1)}" + (f":{_n}" if _n else ""))
    _m = re.search(r"(\d+) 个云上 unit 处于 failed 状态:\s*([^;(]+)", txt)
    if _m:
        _n = _norm_names(_m.group(2))
        extras.append(f"units={_m.group(1)}" + (f":{_n}" if _n else ""))
    else:
        _m = re.search(r"(\d+) 类云上 unit 巡检问题", txt)
        if _m:
            extras.append(f"units={_m.group(1)}")
    for pat, tag in ((r"退出码未知 (\d+) 个", "unknown"),
                     (r"有 (\d+) 条告警", "alerts")):
        _m = re.search(pat, txt)
        if _m:
            extras.append(f"{tag}={_m.group(1)}")
    if "stats 刷新失败" in txt:
        extras.append("stats-stale")
    if not pairs and not extras:
        return txt
    return ";".join(sorted(set(pairs)) + extras)


def _conclusion_digest(concl):
    """结论**归一化签名**摘要(前 8 位, 与同文件行级去重 key 同口径 md5[:8])。"""
    return hashlib.md5(
        _conclusion_signature(concl).encode("utf-8", errors="replace")).hexdigest()[:8]


def _conclusion_remind_due(entry, now):
    """★5c: 同签名 status=active 且距上次发送 >= 24h → 再提醒一次。

    归一化后「一轮内容不变 ⇒ 同一签名」, 若无再提醒, 持续异常会静默到恢复为止(长期失声)。
    last_alerted 缺失/损坏 ⇒ 按「到期」处理(宁可多发一次也不静默); now 不是 datetime ⇒ 不判。
    """
    if not isinstance(now, datetime):
        return False
    _la = entry.get("last_alerted") if isinstance(entry, dict) else None
    if not _la:
        return True
    try:
        _la_dt = datetime.strptime(str(_la), "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return True
    return (now - _la_dt) >= timedelta(hours=CONCLUSION_STATUS_REMIND_HOURS)


def _conclusion_recurrence_ok(entry, now):
    """同一结论摘要「恢复后 6h 内复发」是否已过冷却窗(复用 RECOVERY_COOLDOWN 口径)。

    无 last_recovered / 解析失败 / now 不是 datetime ⇒ 放行(与 _recovery_cooldown_ok 同语义)。
    """
    _lr = entry.get("last_recovered") if isinstance(entry, dict) else None
    if not _lr:
        return True
    try:
        _lr_dt = datetime.strptime(str(_lr), "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return True
    if not isinstance(now, datetime):
        return True
    return (now - _lr_dt) >= RECOVERY_COOLDOWN


def _cfu_alert_mail_delta(cfu_out):
    """CFU 子进程本轮真发出的告警邮件数, 来自机器可解析标记 `NOTIFY_SENT=<n>`。

    #309 F2 P1(2026-10-26) 漏点 1: check_failed_units.py 在子进程里自己发 severe 邮件,
    主进程此前数不到 ⇒ 同轮发 2 封、第二封正文还假称「没有任何告警被真正外发」。
    **标记缺失/格式不对 ⇒ 返回 1(保守: 当作可能已发过)** —— 判不出时宁可不补发状态说明,
    绝不发一封假话; 也不用子进程返回码/日志文本模糊匹配做判据。
    """
    _m = re.search(r"^NOTIFY_SENT=(\d+)\s*$", str(cfu_out or ""), re.MULTILINE)
    return int(_m.group(1)) if _m else 1


def _read_notify_result_status(path):
    """读 notify.py `--result-file` 里的结构化 status; 文件缺失/损坏返回 ""(判不出)。"""
    try:
        return str(json.loads(Path(path).read_text(encoding="utf-8")).get("status") or "")
    except (OSError, ValueError, TypeError):
        return ""


def _flush_alert_mail_delta(status):
    """notify `--flush-warnings`/`--flush-digest` 的结构化结果 ⇒ 本轮真发的告警邮件数。

    #309 F2 P1 漏点 2(2026-10-26): 批发邮件在结论判定点之后才发, 天然不在旧计数里。
    sent ⇒ 1; noop/failed/suppressed/dry_run/digested ⇒ 0(可确知本轮没发出);
    空/其它 ⇒ 1(判不出 ⇒ 保守当作可能发过, 与 CFU 标记同一侧)。
    """
    _s = str(status or "").strip().lower()
    if _s == "sent":
        return 1
    if _s in ("noop", "failed", "suppressed", "dry_run", "digested"):
        return 0
    return 1


def _alert_mail_count(alert_mail_sent):
    """把「本轮真发出告警邮件数」规整成 int。

    审查 D3(2026-10-26): 旧写法 `int(alert_mail_sent or 0)` 遇到非数字字符串会 ValueError
    ⇒ 监控进程自己崩掉。生产恒传 int, 但**判不出一律按 1(已发过)保守处理**: 宁可漏发
    一封状态说明, 也不因解析问题多发一封说「零外发」的邮件。
    """
    if isinstance(alert_mail_sent, bool):
        return 1 if alert_mail_sent else 0
    if isinstance(alert_mail_sent, int):
        return alert_mail_sent
    try:
        return int(str(alert_mail_sent).strip())
    except (TypeError, ValueError):
        return 1


def _conclusion_email_enabled(env=None):
    """运行时总开关(2026-11-24 默认值翻转, 用户目标「正常例行安静」)。

    **默认关**: 不显式设置 `MONITOR_CONCLUSION_STATUS_EMAIL` 时, 整块「本轮无告警邮件」
    状态补位不发(本周实测 32 封, 不是 32 个业务故障)。显式 `=1/true/on/yes` 重开,
    可逆; 显式 `=0/false/off/no` 保持关闭。其它非法值(含空串、"maybe")按**关**处理
    —— 默认安静且不猜。
    关掉的只是这一类补位(邮件与飞书同一调用, 一起停, 保持两渠道一致 §23.10);
    真实故障首报/升级/恢复、看板、用户订阅摘要都不经过本开关。
    """
    _v = (os.environ if env is None else env).get(CONCLUSION_STATUS_EMAIL_ENV)
    return str("0" if _v is None else _v).strip().lower() in ("1", "true", "on", "yes")


def _conclusion_status_decision(concl, alert_mail_sent, state, now):
    """纯判定: 要不要为本轮结论行补发「状态说明」。返回 dict, **不改 state**。

    reason:
      empty               结论为空(理论不可达, 保守不发)
      ok                  结论 OK ⇒ 不发(场景 C)
      has_alert_mail      本轮已有告警邮件真发出(或计数判不出=按已发过) ⇒ 不发(场景 A)
      same_content_sent   同一结论(归一化签名)已发过且未满 24h ⇒ 不发(频率保护)
      remind_24h          同签名持续异常满 24h ⇒ 再提醒一次(★5c 防长期失声)
      recurrence_cooldown 同内容恢复后 6h 内再次非 OK ⇒ 不发(防 OK/异常抖动刷屏)
      send                补发(场景 B: 结论非 OK 且本轮零告警邮件)
    """
    txt = str(concl or "").strip()
    digest = _conclusion_digest(txt)
    key = CONCLUSION_STATUS_KEY_PREFIX + digest
    d = {"reason": "", "send": False, "key": key, "digest": digest}
    if not txt:
        d["reason"] = "empty"
        return d
    if _conclusion_is_ok(txt):
        d["reason"] = "ok"
        return d
    if _alert_mail_count(alert_mail_sent) > 0:
        d["reason"] = "has_alert_mail"
        return d
    ent = state.get(key) if isinstance(state, dict) else None
    if isinstance(ent, dict):
        if ent.get("status") == "active":
            if _conclusion_remind_due(ent, now):
                d["reason"] = "remind_24h"
                d["send"] = True
                return d
            d["reason"] = "same_content_sent"
            return d
        if not _conclusion_recurrence_ok(ent, now):
            d["reason"] = "recurrence_cooldown"
            return d
    d["reason"] = "send"
    d["send"] = True
    return d


def _conclusion_status_mark_recovered(state, now_str):
    """结论恢复正常: 现存摘要键置 recovered(不发信); 返回改动条数。"""
    n = 0
    if not isinstance(state, dict):
        return 0
    for k, v in list(state.items()):
        if str(k).startswith(CONCLUSION_STATUS_KEY_PREFIX) and isinstance(v, dict):
            if v.get("status") != "recovered":
                v["status"] = "recovered"
                v["last_recovered"] = now_str
                n += 1
    return n


def _conclusion_status_email_body(concl, now_str):
    """状态说明邮件正文: 完整结论行 + 一句「为什么没有对应的告警邮件」(大白话)。"""
    _txt = str(concl or "")
    # 审查 D7(2026-10-26): HTML 转义 `&` 必须最先做(否则 `&&` / `&amp;` 进正文会失真)。
    _esc = (_txt.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    if "新鲜度未确认" in _txt or "账本补位码" in _txt:
        _why = ("其中账本里补位的旧退出码「新鲜度未确认」, 按设计不单独发告警邮件; "
                "以前这种情况只有监控日志可查, 不主动翻日志就看不到。")
    elif "条告警" in _txt:
        _why = ("本轮检测到的告警已经被同码去重或并入当日摘要, 没有再单独发一封; "
                "以前这种情况只有监控日志可查, 不主动翻日志就看不到。")
    else:
        _why = ("本轮没有任何告警被真正外发(部分异常按设计只标注在结论里); "
                "以前这种情况只有监控日志可查, 不主动翻日志就看不到。")
    return ("<b>本轮监控结论(状态说明, 不是新故障)</b><br>"
            f"结论: {_esc}<br><br>"
            f"为什么没有对应的告警邮件: {_why}<br>"
            "同一份结论内容只发一次状态说明(持续异常每 24 小时再提醒一次); "
            "结论内容变了会再发一次; 结论恢复正常后自动解除, 不会每轮重复打扰。<br>"
            f"时间: {now_str}")


def _maybe_send_conclusion_status_email(concl, alert_mail_sent, state, now,
                                        notify_runner, save_state):
    """结论可见性补位唯一入口: 判定 → 补发「状态说明」→ 确认送达才落签。

    返回 dict(decision + sent/subject/error), 供调用方日志与单测断言。
    notify_runner(cmd)->notify 输出文本; **本函数绝不直接外发** —— 生产注入 notify.py
    子进程 runner, 测试注入 stub ⇒ 自测零真实外发(§18 L48)。
    """
    if not _conclusion_email_enabled():
        # 审查 D9 运行时开关: 关=整块停用(不判定/不发信/不写 state), 无需发版删代码。
        return {"reason": "disabled", "send": False, "key": "", "digest": "", "sent": False}
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    d = _conclusion_status_decision(concl, alert_mail_sent, state, now)
    d["sent"] = False
    if d["reason"] == "ok":
        # 恢复正常: 解除频率保护(标记 recovered), 不额外发信
        if _conclusion_status_mark_recovered(state, now_str):
            save_state(state)
        return d
    if not d["send"]:
        return d
    # 内容变化: 退休其它摘要键(同一时刻最多留一条, 防 alert_state 无界膨胀)
    for _k in [k for k in list(state) if str(k).startswith(CONCLUSION_STATUS_KEY_PREFIX)
               and k != d["key"]]:
        state.pop(_k, None)
    subject = (f"{CONCLUSION_STATUS_SUBJECT_PREFIX} 监控结论异常(本轮无告警邮件) "
               f"{now.strftime('%m-%d %H:%M')}")
    body = _conclusion_status_email_body(concl, now_str)
    cmd = [
        sys.executable, str(REPO / "scripts" / "notify.py"),
        subject, body,
        "--from-prefix", CONCLUSION_STATUS_SUBJECT_PREFIX,
        "--alert-issue", "计划任务监控结论说明",
        "--alert-log", str(MONITOR_LOG),
    ]
    try:
        out = notify_runner(cmd) or ""
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 状态说明邮件发送异常: {e}", file=sys.stderr)
        d["error"] = str(e)
        return d
    if not notify_sent(out):
        print("[warn] 状态说明邮件未确认送达 ⇒ 不落签, 下轮重试", file=sys.stderr)
        return d
    state[d["key"]] = {
        "status": "active",
        "first_seen": now_str,
        "last_alerted": now_str,
        "keyword": "conclusion_status",
        "line_sample": str(concl or "")[:200],
        "digest": d["digest"],
    }
    save_state(state)
    d["sent"] = True
    d["subject"] = subject
    return d


# ── 修2(2026-11-24): ops_monitor 首报先消费「同 snapshot ACK 对账 + 30min 新鲜度合同」──
# 病灶(根因报告 §2C + 2026-11-24 复审 P1-1): 本周 13 条 monitor 首报里 11 条后续 late_ok
# —— 客户端 15s 超时, 服务端其实已收(snapshot 已落库), 于是「首报 + 后续恢复」=
# 一对假故障/恢复通知。
# 数据源必须持久: /run/trade-ops-monitor 是 systemd 瞬态目录(RuntimeDirectoryPreserve=no,
# unit 只活 4-5 秒), 分钟开头读它恒 ack_unreadable 或读到错轮次 —— 不能作为对账依据。
# 唯一持久且轮次可对齐的源 = journald 里 ops_monitor 每轮收尾打印的 projection 行
# (snapshot_id/delivery_ok/delivery/late_ack, 见 ops_monitor.py:1492-1497):
#   · 先用 UNIT_STATES 的 invocation_id 精确对齐「被告警轮」, 绝不拿别轮的 ACK 顶替;
#   · late_ok 且 received_at 在 [-120s, 30min] 新鲜窗内 ⇒ 客户端超时但服务端已收、数据仍新鲜
#     ⇒ pending(不发信、不建故障事件、不制造恢复对), 结论行 + [pending-ack] 可见;
#   · 同一失败链里任一失败轮已有定论 lost / ACK HTTP 错 / 回执坏 ⇒ 仍首报(真失联不许吞);
#   · ACK 读不出 / 被告警轮在 journal 里没有投递记录(任务没启动/崩在打印前) / 新鲜度超期
#     ⇒ 仍按原通道首报;
#   · 回执未到(下一轮还没对账)只给 30min 预算, 预算锚 = 失败链起点(不在每轮重置),
#     超期 ⇒ 仍首报(持续未知不吞掉)。
# 保留传输诊断: pending 行带 late_ack 状态/错误类/HTTP 码; 不改 unit rc、不延 timeout。
MONITOR_ACK_TASKS = ("ops_monitor",)
MONITOR_ACK_UNIT = "trade-ops-monitor.service"  # 与 ops_monitor.py:SELF_UNIT 同一 unit
MONITOR_ACK_JOURNAL = ("/usr/bin/journalctl", "--no-pager", "--quiet", "--boot=0",
                       "--unit=" + MONITOR_ACK_UNIT, "--lines=64", "--output=json",
                       "--output-fields=__REALTIME_TIMESTAMP,UNIT,_SYSTEMD_UNIT,"
                       "_SYSTEMD_INVOCATION_ID,SYSLOG_IDENTIFIER,MESSAGE")
MONITOR_ACK_LOOKBACK = timedelta(minutes=45)      # 30min 合同 + 15min 轮询余量(有界)
MONITOR_ACK_FRESH_WINDOW = timedelta(minutes=30)  # 对齐 ops_monitor Settings.schedule_max_age_seconds 默认 1800
MONITOR_ACK_SKEW = timedelta(seconds=120)         # 对齐 ops_monitor reconcile 的 -120s 时钟容差
MONITOR_ACK_MAX_RAW = 262144                      # 有界读取(64 行投影行远小于此)


def _parse_monitor_ts(value):
    """解析 ISO 时间(Z / +08:00 / naive 本地)为 aware datetime; 失败返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        _dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if _dt.tzinfo is None:
        _dt = _dt.astimezone()
    return _dt


def _monitor_journal_raw(now=None):
    """读 ops_monitor 的持久 journal(只读); 失败抛异常 ⇒ 调用方 fail-visible。"""
    _now = now if now is not None else datetime.now()
    _since = int(_now.timestamp() - MONITOR_ACK_LOOKBACK.total_seconds())
    _proc = subprocess.run([*MONITOR_ACK_JOURNAL, "--since=@" + str(_since)],
                           capture_output=True, text=True, timeout=10, check=False)
    if _proc.returncode != 0:
        raise OSError(f"journalctl rc={_proc.returncode}")
    return (_proc.stdout or "")[:MONITOR_ACK_MAX_RAW]


def _monitor_journal_records(raw):
    """解析 journalctl -o json → 本 collector 每轮投影记录(按完成时间升序)。

    只认 _SYSTEMD_UNIT==trade-ops-monitor.service 且 SYSLOG_IDENTIFIER==trade-ops-monitor
    (与 ops_monitor.previous_failed_delivery 同一身份口径); MESSAGE 必须是 JSON 投影。
    单行坏跳过(不因一行坏把整段 journal 判不可读); 无任何合法行 = 空列表。
    """
    _records = []
    for _line in (raw or "").splitlines():
        if not _line.strip():
            continue
        try:
            _row = json.loads(_line)
        except ValueError:
            continue
        if not isinstance(_row, dict):
            continue
        if (_row.get("_SYSTEMD_UNIT") != MONITOR_ACK_UNIT
                or _row.get("SYSLOG_IDENTIFIER") != "trade-ops-monitor"):
            continue
        try:
            _usec = int(_row.get("__REALTIME_TIMESTAMP"))
        except (TypeError, ValueError):
            continue
        try:
            _msg = json.loads(_row.get("MESSAGE") or "")
        except (TypeError, ValueError):
            continue
        if not isinstance(_msg, dict) or not isinstance(_msg.get("snapshot_id"), str):
            continue
        _records.append({
            "completed_at": datetime.fromtimestamp(_usec / 1000000.0, tz=timezone.utc),
            "invocation_id": _row.get("_SYSTEMD_INVOCATION_ID"),
            "snapshot_id": _msg["snapshot_id"],
            "delivery_ok": _msg.get("delivery_ok"),
            "collect_only": _msg.get("collect_only"),
            "late_ack": _msg.get("late_ack") if isinstance(_msg.get("late_ack"), dict) else None,
        })
    _records.sort(key=lambda r: r["completed_at"])
    return _records


def _monitor_verdict(records, rec, now):
    """某一失败轮的最终 ACK 定论(由更晚一轮的投影行携带, 同 snapshot 才认)。"""
    _ack, _ack_at = None, None
    for _r in records:
        _la = _r.get("late_ack")
        if (isinstance(_la, dict) and _la.get("snapshot_id") == rec["snapshot_id"]
                and _r["completed_at"] > rec["completed_at"]):
            if _ack_at is None or _r["completed_at"] >= _ack_at:
                _ack, _ack_at = _la, _r["completed_at"]
    _v = {"state": None, "kind": "absent", "received_age_seconds": None,
          "http_status": None, "error_kind": None}
    if _ack is None:
        return _v
    _state = str(_ack.get("state") or "malformed")
    _v["state"] = _state
    _v["http_status"] = _ack.get("http_status")
    _v["error_kind"] = _ack.get("error_kind")
    _recv = _parse_monitor_ts(_ack.get("received_at"))
    if _recv is not None:
        _v["received_age_seconds"] = now.timestamp() - _recv.timestamp()
    if _state == "late_ok":
        _ra = _v["received_age_seconds"]
        _v["kind"] = "fresh" if (_ra is not None
                                 and -MONITOR_ACK_SKEW.total_seconds() <= _ra
                                 <= MONITOR_ACK_FRESH_WINDOW.total_seconds()) else "expired"
    elif _state == "lost":
        _v["kind"] = "lost"
    elif _state == "unknown":
        _v["kind"] = "http_error" if _v["http_status"] is not None else "unknown"
    else:
        _v["kind"] = "malformed"
    return _v


def monitor_ack_evidence(now=None, journal_loader=None, unit_state=None):
    """从持久 journal 找「被告警轮」的 delivery 失败 + 同 snapshot ACK 定论(只读)。

    不读 /run 瞬态目录, 不发起网络请求(ACK 定论由 ops_monitor 写入 journal)。
    任何缺失/格式坏都显式标 read_ok=False 或 alarmed_snapshot_id=None —— 调用方据此
    fail-visible 首报(ACK 读不出 = 不能证明已收, 宁报不漏)。返回 dict 字段见下。
    """
    _now = now if now is not None else datetime.now()
    ev = {"read_ok": False, "reason": "", "records": 0,
          "alarmed_snapshot_id": None, "alarmed_age_seconds": None,
          "alarmed_invocation": None, "alarmed_source": None,
          "verdict_state": None, "verdict_kind": None,
          "verdict_received_age_seconds": None, "verdict_http_status": None,
          "verdict_error_kind": None,
          "chain_started_seconds": None, "chain_failed_rounds": 0,
          "bad_verdict": None, "diagnostics": ""}
    try:
        _raw = (journal_loader or _monitor_journal_raw)(_now)
    except Exception as exc:  # noqa: BLE001  journal 不可用 = 诚实 unknown, 不猜已收
        ev["reason"] = f"journal_unavailable: {type(exc).__name__}: {exc}"
        return ev
    ev["read_ok"] = True
    _records = _monitor_journal_records(_raw)
    ev["records"] = len(_records)
    _failed = [r for r in _records
               if r.get("delivery_ok") is False and r.get("collect_only") is not True]
    if not _failed:
        ev["reason"] = "no_failed_delivery_in_journal"
        return ev
    _inv = (unit_state or {}).get("invocation_id") if isinstance(unit_state, dict) else None
    ev["alarmed_invocation"] = _inv if isinstance(_inv, str) else None
    if not isinstance(_inv, str) or not _inv:
        # 没有 invocation 就无法把 ACK 钉到被告警轮: 不许借用别轮, fail-visible。
        ev["reason"] = "alarmed_invocation_unknown"
        return ev
    _alarmed = None
    for _r in _failed:
        if _r.get("invocation_id") == _inv:
            _alarmed = _r
    if _alarmed is None:
        # 该轮在 journal 里没有投递记录(崩在打印前/任务没启动): 同样不许借用别轮。
        ev["reason"] = "alarmed_round_has_no_delivery_record"
        return ev
    ev["alarmed_source"] = "invocation"
    _age = _now.timestamp() - _alarmed["completed_at"].timestamp()
    ev.update(alarmed_snapshot_id=_alarmed["snapshot_id"], alarmed_age_seconds=_age)
    _verdict = _monitor_verdict(_records, _alarmed, _now)
    ev.update(verdict_state=_verdict["state"], verdict_kind=_verdict["kind"],
              verdict_received_age_seconds=_verdict["received_age_seconds"],
              verdict_http_status=_verdict["http_status"],
              verdict_error_kind=_verdict["error_kind"])
    # 同一失败链(最近一次成功投递之后的所有失败轮): 任一已有定论 lost / ACK HTTP 错 /
    # 坏回执 ⇒ 真失联可见, 不许被「最新一轮回执未到」继续 pending 掉。
    _chain = []
    for _r in reversed(_records):
        if _r.get("collect_only") is True:
            continue
        if _r.get("delivery_ok") is not True:
            _chain.append(_r)
            continue
        break
    _chain.reverse()
    ev["chain_failed_rounds"] = len(_chain)
    if _chain:
        ev["chain_started_seconds"] = _now.timestamp() - _chain[0]["completed_at"].timestamp()
    for _r in reversed(_chain):
        _k = _monitor_verdict(_records, _r, _now)
        if _k["kind"] in ("lost", "http_error", "malformed"):
            ev["bad_verdict"] = {"snapshot_id": _r["snapshot_id"], "kind": _k["kind"],
                                 "http_status": _k["http_status"], "error_kind": _k["error_kind"]}
            break
    ev["diagnostics"] = (f"alarmed_snapshot={_alarmed['snapshot_id'][:8]} age={int(_age)}s "
                         f"verdict={_verdict['kind']} chain={len(_chain)}轮 "
                         f"chain_start={int(ev['chain_started_seconds'] or 0)}s")
    return ev


def monitor_ack_decision(evidence, now=None):
    """纯判定: {action: "pending"|"report", reason, detail}。

    pending 只有两种正当理由(都可被反证): ①同一 snapshot 的 late_ok 且数据新鲜(服务端
    确收) ②回执尚未对账且失败链没超 30min 预算。其余一律 report —— 负面控制(lost /
    401/503 / ACK 读不出 / 任务没启动 / 新鲜度超期 / 持续未知)必须真变红, 不许吞成 pending。
    """
    _now = now if now is not None else datetime.now()
    _ev = evidence or {}
    _window = MONITOR_ACK_FRESH_WINDOW.total_seconds()
    _diag = str(_ev.get("diagnostics") or "")

    def _r(reason, extra=""):
        return {"action": "report", "reason": reason,
                "detail": "; ".join(x for x in (reason, extra, _diag) if x)}

    def _p(reason, extra=""):
        return {"action": "pending", "reason": reason,
                "detail": "; ".join(x for x in (reason, extra, _diag) if x)}

    if not _ev.get("read_ok"):
        return _r("ack_unreadable", str(_ev.get("reason") or "unknown"))
    if not _ev.get("alarmed_snapshot_id"):
        return _r(str(_ev.get("reason") or "alarmed_round_not_aligned"))
    _age = _ev.get("alarmed_age_seconds")
    if _age is None or _age < -MONITOR_ACK_SKEW.total_seconds():
        return _r("failed_round_clock_invalid", f"alarmed_age={_age}")
    _kind = _ev.get("verdict_kind")
    if _kind == "fresh":
        return _p("server_received_and_fresh",
                  f"received_age={int(_ev.get('verdict_received_age_seconds'))}s")
    if _kind == "expired":
        return _r("late_ok_but_freshness_expired",
                  f"received_age={_ev.get('verdict_received_age_seconds')}")
    if _kind == "lost":
        return _r("server_confirmed_not_received")
    if _kind == "http_error":
        return _r("ack_http_error", f"http_status={_ev.get('verdict_http_status')}")
    _bad = _ev.get("bad_verdict") or {}
    if _bad:
        _why = {"lost": "server_confirmed_not_received", "http_error": "ack_http_error",
                "malformed": "ack_receipt_malformed"}.get(_bad.get("kind"), "ack_bad_verdict")
        return _r(_why, f"failed_snapshot={str(_bad.get('snapshot_id'))[:8]} "
                        f"http_status={_bad.get('http_status')}")
    _chain_age = _ev.get("chain_started_seconds")
    if _kind == "unknown":
        if _chain_age is None or _chain_age <= _window:
            return _p("unknown_within_budget", f"chain_age={int(_chain_age or 0)}s")
        return _r("unknown_sustained_past_budget", f"chain_age={int(_chain_age)}s")
    if _chain_age is None or _chain_age <= _window:
        return _p("ack_not_yet_reconciled_within_budget", f"chain_age={int(_chain_age or 0)}s")
    return _r("ack_absent_past_budget", f"chain_age={int(_chain_age)}s")


# ── #401(2026-12-19, 分时链 23h 僵死): unit 运行时长挂死检测 ──
# 背景: 2026-12-17 14:15 轮 intraday 链在同花顺概念源假死处永久阻塞(concepts 39/39 进度
# 条后停摆), systemd TimeoutStartSec=0 永不杀 ⇒ ActiveState 恒 active; 九监控通道逐一
# 盘点无一检查「unit 运行时长」⇒ 23h 断供才被发现(用户翻页面发现)。本通道补这个盲区。
# 判定: ActiveState in (active/activating) 且 now - ActiveEnterTimestamp > 阈值 ⇒ SEVERE
# 「疑似挂死」。只抓死不抓慢: 阈值取正常 max 的 ~1.7x+, 正常慢轮不误报。
# per-unit 阈值表(journalctl 2026-09-01 起 165 runs 实测, 云上):
#   intraday_snapshot: 正常轮 max=1042s(12-16 10:45) → 默认 1800s(1.7x)
#   futures/lhb/lab-auto: 实测 max≤1034s → 默认 1800s
# 已实测超默认档的任务显式覆盖(UNIT_HANG_THRESHOLDS)或豁免(UNIT_HANG_EXEMPT):
#   backfill_evening: 实测 max=2604s, 对齐 DUR_THRESHOLDS 4500s → 4500s
#   us_stock_morning: 全量 deploy 实测 17-26min(~1560s), 1.5x 裕量 → 2400s
#   update_all(median 2033s, 周日 ~3h) / turnover_backfill(内层合计 16450s) /
#   etf_national_team(max 4770s) / public_fund_full+quarterly(全量 5.25h, 脚本头注释一源
#   证据待拍板) / pf_stage0_manager+risk+nav(n=0/1 证据弱) / fof_nav_backfill(backfill 类
#   长任务嫌疑, 未实测) → 豁免, 由 systemd TimeoutStartSec 墙(B 层)+
#   既有 dur/A1 通道管理。
# 未实测任务按默认 1800s 起步(多数为分钟级任务), 首个误报即把该任务上调/豁免并登记。
UNIT_HANG_DEFAULT_SEC = 1800
UNIT_HANG_THRESHOLDS = {
    "backfill_evening": 4500,
    "us_stock_morning": 2400,
}
UNIT_HANG_EXEMPT = {
    "update_all", "turnover_backfill", "etf_national_team",
    "public_fund_full", "public_fund_quarterly",
    "pf_stage0_manager", "pf_stage0_risk", "pf_stage0_nav",
    "fof_nav_backfill",
}


def _unit_alert_events(unit_registry, unit_states, stats_by_task, now):
    """#309 W3 新通道①②的纯判定: unit 退出失败 + timer 漏跑 → 事件列表。

    返回每个事件的 dict(不改任何状态, 纯函数, 供 test_309_* 直接验证):
      {"kind": "exit"|"missed"|"hang", "key": ..., "task": ..., "unit": ...,
       "code": ..., "source": ..., "msg": ..., "keyword": ..., "line_sample": ...,
       "escalate_label": ...}
    - `exit`: unit 真值非 0 ⇒ SEVERE。**本通道是 systemd 真值失败的唯一权威**
      (stats 仍 0/未知 / 已合并同一 code / 自监控 unit 都一样发; 去重靠 alert_state 的
      key 持久化, 不靠「交给 exit 通道」—— 旧 dedup 分支导致 stats 刷新前后同一故障
      两跳两次告警, 2026-10-25 P2-3 修正)。
    - `missed`: now > next_elapse + 10min 宽限(运行中除外) ⇒ SEVERE。
    - `hang`(#401 2026-12-19): ActiveState=active/activating 且 now - ActiveEnterTimestamp
      > per-unit 阈值(UNIT_HANG_* 常量) ⇒ SEVERE「疑似挂死」。只抓死不抓慢; 长任务
      在豁免表里(由 B 层 systemd TimeoutStartSec 墙 + 既有 dur/A1 通道管理)。

    P1b(2026-10-25) 双盲修复(方案 b + 统计兜底):
      1. **删掉旧 `_row_unknown` 抑制**: stats 判「真值不可信」只说明 stats 那一路
         无法确认, 不等于 monitor live 读到的码是假的。旧代码把 live 非 0 码一并置
         None(还连 cue 漏跑一起抑制) ⇒ 实测到真失败仍打 OK + 零邮件(#4/#7)。
      2. **抑制只靠 key 去重**: 同一 task 同一码的 key 已在 alert_state active 时不重发
         (防轰炸), 但事件照常产出; 结论行通过 unit_failures 展示 ⇒ 去重也有可见性。
         任何**新码**一律出事件(不拿时间戳精度做抑制判据)。
      3. **live 读不到时用 stats 兜底**: 仅 `systemd` / `ledger` 来源且近 24h 新鲜
         (与 `_stats_failure_alertable` 同判据), 防 #2/#10「两边都以为对方会报」。
         `ledger-stale` = 账本之后又跑过、码新鲜度未确认 ⇒ 不发 SEVERE, 只由结论行
         标注可见(P3#1)。
    """
    events = []
    for row in unit_registry or []:
        unit = row.get("unit")
        task = row.get("task") or unit
        st = (unit_states or {}).get(unit) or {}
        short = _unit_short_name(unit)
        srow = (stats_by_task or {}).get(task) or {}
        # #401: unit 挂死检测(active 且运行超阈值)。豁免表/阈值表见 UNIT_HANG_* 常量注释。
        # active_enter 缺失(重启后属性清空/读取失败)⇒ 不判(不猜, 交由 missed/其他通道)。
        if task not in UNIT_HANG_EXEMPT:
            _hang_sec = UNIT_HANG_THRESHOLDS.get(task, UNIT_HANG_DEFAULT_SEC)
            _ae = st.get("active_enter")
            if (st.get("active_state") in ("active", "activating")
                    and _ae is not None
                    and (now - _ae).total_seconds() > _hang_sec):
                _hang_run_s = int((now - _ae).total_seconds())
                events.append({
                    "kind": "hang", "key": f"{task}|unit_hang", "task": task,
                    "unit": unit,
                    "msg": (f"SEVERE: {task} 疑似挂死 {short} "
                            f"(ActiveState={st.get('active_state')} 已持续 {_hang_run_s}s > "
                            f"阈值{_hang_sec}s 无结束; 2026-12-17 同款病灶曾挂死 23h, "
                            f"需人工查日志/journalctl -u {unit})"),
                    "keyword": f"unit_hang>{_hang_sec}s",
                    "line_sample": (f"unit={unit} active_state={st.get('active_state')} "
                                    f"active_enter={_ae} run_s={_hang_run_s}"),
                    "escalate_label": f"{task} unit 疑似挂死",
                })
        code = None
        source = None
        live_code = st.get("code")
        if live_code not in (None, 0):
            if st.get("source") == "ledger-stale":
                # 重启补位旧码, 新鲜度未确认(P3#1): 不发 SEVERE, 结论行标注。
                pass
            else:
                code = live_code
                source = st.get("source") or "systemd"
        elif live_code is None and _stats_failure_alertable(srow, now):
            # live 读取失败/没有记录 → stats 的可信码兜底(stats→unit 方向的双盲).
            code = srow.get("unit_exit")
            source = "stats-" + str(_truth_source(srow))
        if code not in (None, 0):
            key = f"{task}|unit_exit!=0|{code}"
            events.append({
                "kind": "exit", "key": key, "task": task, "unit": unit,
                "code": code, "source": source,
                "source_run": st.get("invocation_id") if st.get("source") == "systemd" else None,
                "msg": (f"SEVERE: {task} systemd 退出失败 {short} "
                        f"Result={st.get('result') or srow.get('unit_result')} "
                        f"exit={code} 源={source} "
                        f"(stats last_exit={srow.get('last_exit')!r}, 需人工排查)"),
                "keyword": f"unit_exit={code}",
                "line_sample": (f"unit={unit} result={st.get('result')} exit={code} "
                                f"source={source}"),
                "escalate_label": f"{task} systemd 退出失败",
            })
        if ut is not None and ut.timer_health(st, now) == "missed":
            nxt = st.get("next_elapse")
            events.append({
                "kind": "missed", "key": f"{task}|unit_missed", "task": task,
                "unit": unit,
                "msg": (f"SEVERE: {task} timer 漏跑 {short} "
                        f"(next_elapse={nxt.strftime('%Y-%m-%d %H:%M:%S') if nxt else '?'}, "
                        f"已超 10min 宽限; timer 可能被停/改点/机器睡死)"),
                "keyword": "unit_missed",
                "line_sample": f"unit={unit} next_elapse={nxt}",
                "escalate_label": f"{task} timer 漏跑",
            })
    return events

# 2026-08-24 瞬时超时降噪: 瞬时/降级类 log 异常按"连续>=3轮未自愈才 SEVERE"处理
# (单次/两次视为瞬时抖动,只记 dashboard 不通知)。教训=intraday_snapshot R2 PUT
# 超时连续 11 次全部自愈,每轮都发 SEVERE 邮件=假警报轰炸。
# 2026-09-24 硬化(用户拍板"自愈识别"方案): 缓冲**不再依赖任务名单**——TRANSIENT_TIMEOUT_TASKS/
# EXTRA_DEGRADE_TASKS 已删(名单硬编码=新任务/新形态漏名单即首报, 且普通路径的 ⚠ 瞬态行
# 需要同样降噪)。现在统一按 gen_schedule_stats 输出的 log_anomaly_severity 语义判断:
#   severity=degrade(⚠ 瞬态/设计内降级/未定论)→ 入桶连续 N 轮才 SEVERE
#   severity=critical 或 None(真失败/非瞬态)→ 首报 SEVERE(真异常不该拖)
# severity 来源: EXTRA 路径(scan_marker_log, fetch_news/gen_daily_brief ⚠ 降级 vs ✗ 关键)
#   + 普通路径(Fix C, ⚠ 瞬态行任务在跑无对应成功行=degrade / 任务结束 exit!=0=critical)。
TRANSIENT_TIMEOUT_THRESHOLD = 3
# P2(2026-09-24 r2 终审): EXTRA 任务停摆(部署外生成器整个不跑)漏跑检查阈值。
# fetch_news/gen_daily_brief 不在 MISSED_TASKS 漏跑检查(TASKS 表无对应条目), 若其
#   生成器/systemd timer 被删/崩, 将无声无息。本 dict 定义"多久未运行=停摆发 SEVERE":
#   fetch_news: 计划 30min 一轮(7:30-21:00), 停摆 4h≈错过 ~8 轮, 余量充足防误报
#   gen_daily_brief: 每日 20:40 一轮, 停摆 26h(昨日没跑也一样覆盖次日 22 点前)不误报
EXTRA_MARKER_STALE_LOOPS = {
    "fetch_news": timedelta(hours=4),
    "gen_daily_brief": timedelta(hours=26),
}
# #228 M1(2026-10-07): EXTRA 任务「轮次完整性」通道 —— 判「本轮开始了没跑完」。
# 背景: gen_daily_brief / fetch_news 被 systemd TimeoutStartSec 硬杀时, 既有五通道全被
#   结构性豁免(漏跑不在 TASKS / last_exit=None 不算失败 / 耗时不在阈 / 停摆被 mtime 刷新),
#   被砍轮恒报「OK 无漏跑」(报告 docs/ops/228-monitor-blindspot-20261007.md §1.2/1.3 实证)。
#   本通道补「unit 被杀/FAIL」判别轴(只新增, 不改/不豁免任何既有通道, §23.7)。
# 判别三元素(全部满足才报):
#   ① round_state == 'started_unfinished'(纯日志: 最后一轮有开始标记、无完成/失败标记)
#   ② unit 非运行态(ActiveState ∉ {active,activating,reloading}; 读不到 → 退化为纯 age)
#   ③ 开始标记距今: unit 状态可读 → > ROUND_INCOMPLETE_GRACE; 不可读 → > EXTRA_ROUND_INCOMPLETE
# 阈值口径: EXTRA_ROUND_INCOMPLETE 须 **大于对应 unit 现 TimeoutStartSec**(否则正常慢跑
#   被杀前就误报)且 **远小于停摆阈值**(留语义边界)。云上 2026-10-07 实测: daily-brief
#   TimeoutStartUSec=29min、fetch-news=18min ⇒ 取 45min / 30min(均为 1.5~1.7x 墙钟)。
#   ROUND_INCOMPLETE_GRACE=10min 覆盖正常短跑(fetch_news 常态 24s)+ 探测迟到。
EXTRA_ROUND_INCOMPLETE = {
    "gen_daily_brief": timedelta(minutes=45),
    "fetch_news": timedelta(minutes=30),
}
ROUND_INCOMPLETE_GRACE = timedelta(minutes=10)

# 执行耗时阈值(R2迁移72h监控 2026-08-08): 移到循环外避免每次迭代重建(L2)
# 2026-08-14 修复(reviewer FAIL, A1 误报正常日): 依据 update_all_launchd.log 近9交易日实际耗时
#   (38/38/49/53/54/59/21/53/60 min, max=3609s=8-14, P90=3556s)重标。阈值必须 > 实测 max,
#   否则完成态检查(3609>3600)会复发假SEVERE(8-14 正常完成 exit=0 却曾报 dur>1800s)。
#   update_all 4200s(70min, max 3609s + ~10min 裕量); backfill_evening 4500s(75min,
#   覆盖 16:35 槽 max 2776s + 21:00 槽 08-10 达 3707s)。
#   [2026-09-09 #84 C2 联动标注] update_all 实测已涨到 135~175min(2026-09-08 dur=10271s≈171min,
#   近 10 次 P90≈11000s), 4200s 阈值失真导致每天 2-3 封「执行耗时超标」SEVERE。此处**不抬阈值**
#   (抬了会掩埋 update_all 主链变慢的退化信号)。治本 = #82 C6(turnover 摘出 update_all 主链,
#   175→~85min, 待用户拍板): C6 落地后 update_all 主链耗时回落, 届时按新实测 max 重标本阈值
#   (原则同 L316: 阈值必须 > 新实测 max, 防完成态检查复发假 SEVERE); C6 未落地前保持现状,
#   让「执行耗时超标」继续暴露主链退化(硬信号)而不是被阈值吞掉。
# P1-1(2026-09-24, r2-false-success-rootfix): r2_skip_count 连续 skip 告警阈值。
# SKIPPED_LOCKED 单次 = 设计让路(锁忙下轮重试), 不告警; 但连续 R2_SKIP_CONTINUOUS_THRESHOLD
# 轮 monitor(15min/轮)仍 skip = 上传缺口持续(收盘版/每日版可能一直未上 R2), 才升级 SEVERE。
# monitor 每 15min 轮询, 阈值 3 ≈ intraday(10min/轮)连续 ~4-5 轮 skip(≥45min 上传锁被占)。
R2_SKIP_CONTINUOUS_THRESHOLD = 3
# L3c(#245 批2, 2026-10-10): r2-skip 自愈类任务降 tier(保升级, memory alert-denoise-keep-fault-
#   discriminator)。病灶: gen_daily_brief/fetch_news 类「自愈型」任务盘中 30min 一轮, 撞上传锁
#   (SKIPPED_LOCKED)多为让路(锁忙), 连续 3 轮即 SEVERE 直发(critical: 邮件+飞书+latest.md)。
#   降 tier: 自愈类连续 < R2_SKIP_ESCALATE_ROUNDS 轮 → notify --tier warning(入 30min 聚合缓冲,
#   ≤30~45min 批 1 条, 非静默); 连续 >= 阈值 → 升级 SEVERE 直发(**升级必达**, 不受 warning
#   窗/指纹影响)。非自愈类 = 现行为逐字节不变。诚实标注: 已入 warning 缓冲的条目即便随后自愈
#   也照发(flush_warning_batch 无「自愈取消」), 本批收益 = 延迟 ≤30~45min + 多条合 1 + 4h 同源
#   指纹窗抑制(取消机制不在本批, 保 freeze 面)。
R2_SKIP_TRANSIENT_TASKS = ("gen_daily_brief", "fetch_news")
# 升级阈值: 1.5x~2x 于 R2_SKIP_CONTINUOUS_THRESHOLD(3)(与 EXTRA_ROUND_INCOMPLETE 口径同族);
# monitor 15min/轮, 6 轮 ≈ 90min 仍锁忙 = 上传缺口持续, 升级直发。
R2_SKIP_ESCALATE_ROUNDS = 6
# P1-3(2026-09-24 r2skip-alert-fix): r2_skip_count 的「本轮观察窗口」。r2_skip_count 是
# 任务最近一次运行窗口内 SKIPPED_LOCKED 行数——对每日一轮任务(overfit_monitor 21:40 单轮),
# 一次良性撞锁后该值滞留恒=1 直到次日新一轮。monitor 消费时仅当 last_run 落在本窗口内
# (= 本轮有新运行, 该 skip 是「本轮新发生」)才参与「连续 N 轮」计数; 窗口外(本轮无新运行)
# = 滞留值, 不参与连续计数【#181(2026-10-07)起保留连续链不清零: 旧「滞留即清零」会造成
# 「stale 清零 → 下一 tick 假恢复 → 1h 后重报」结构性循环; 现唯一清零点 = 本轮无 skip 分支】。
# 窗口 30min: monitor 15min/轮, 高频任务(intraday 10min 轮 /
# fetch_news 30min 轮)每轮/隔轮必有新运行, last_run 恒在窗口内 -> 连续 N 轮 SEVERE 行为一条
# 不改; 每日一轮任务 ~2 轮后即出窗口 -> 单次 skip 最大计数 2 < 阈值 3, 跨轮累积误报根治。
R2_SKIP_OBS_WINDOW = timedelta(minutes=30)
# #240 ③(2026-10-09) 执行耗时「单轮碰线」降噪(只降噪不降灵敏度, memory
#   alert-denoise-keep-fault-discriminator): 病灶(docs/ops/alert-triage-1008-20261008.md R7)——
#   intraday 10-08 15:02 轮 928s vs 阈值 900s(**仅超 3%**)被判 SEVERE + 15min 后 [恢复],
#   一轮碰线 = 2 封噪音。实测分布(云上 intraday_snapshot_launchd.log 全配对 400 run):
#   盘中 387 run p95=796s / p99=935s / max=1398s(全部 exit=0 正常完成)⇒ 900s 附近是正常
#   波动尾, 单轮碰线不是故障。口径:
#     ① dur >= DUR_IMMEDIATE_MULTIPLE × 阈值(盘中 1800s / 盘后 3600s) = 单次极端超阈
#        (卡死/严重退化量级) → 立即 SEVERE, 不等连续轮。
#     ② 其余完成态须两个不同run连续超阈；重复poll不增加执行失败次数。
#        dur=None不复位；已知新成功才复位。极端单次与运行中超时仍保留原判据。
#        每日一轮的轻微慢任务只能记内部证据，不能伪造第二轮来触发。
DUR_CONTINUOUS_THRESHOLD = 2
DUR_IMMEDIATE_MULTIPLE = 2
DUR_BUFFER_MAX_AGE = timedelta(hours=24)
# ⚠ 口径(2026-10-17 #258 C2): 本表是**墙钟**阈值(按 run 起止估)。对「等锁预算 + 工作预算」
#   两段式任务(#258 E1 后: s06 的两个 R2 步、turnover 的两个 R2 步), 估合法最坏耗时必须按
#   两段**全量相加**(等锁 + 工作 + 各自的 shell 兜底), 不能只盯单段工作预算 —— 否则合法长等锁
#   日会结构性误报(10-13/10-15 s06 已实测)。新增两段式步骤时同步复核本表。
DUR_THRESHOLDS = {
    "intraday_snapshot": 900,   # 15min(2026-09-29 告警降噪 改动3: 600->900, 正常286s 3倍裕量;
                                #   盘后>=20:00槽已在 L645-651 分档放宽到 1800s 覆盖, 勿动)
    # 2026-09-09 #82 C6 重标: turnover 已摘出主链(独立任务 com.trade.turnover-backfill 21:10),
    # update_all 主链 = width(实测 36min) + 后续串行(export_fund_nav→deploy→…→daily_summary,
    # 实测 76-85min) ≈ 112-121min。阈值 8100s(135min) = 实测 max + ~14min 裕量,
    # 防 121min 正常完成 > 4200s 旧阈值复发假 SEVERE(2026-08-14 同病)。turnover 自身耗时
    # 由新任务 turnover_backfill 独立监控(schedule_monitor TASKS 已收录)。原 4200s 废弃。
    "update_all": 8100,         # 135min(摘出 turnover 后主链实测 112-121min + 裕量, 2026-09-09)
    "backfill_evening": 4500,   # 75min(实测 max ~3707s 21:00槽 08-10)
    "us_stock_morning": 1800,   # 30min(任务本身秒级,慢在全量 deploy 17-26min 恒超 900s;2026-08-18 900->1800)
    "overfit_monitor": 1500,    # 25min(2026-10-31 修,台账 L55 / #364 同类):原 900s 只按「打点 76~192s」估,
                                #   漏了 R2 上传段合法最坏 = 工作 900s + 等锁重试 60s + 打点/双校验 ~190s
                                #   ≈ 1150s ⇒ 原阈值会把合法长 R2 重试误报。新值 1500 高于合法最坏、又故意
                                #   略早于硬墙 1920s(unit TimeoutStartSec),让「进行中超时」先报而不是等墙杀;
                                #   实测 2026-10-15~10-30 单次 100~192s, 正常日仍远低于阈值
    "s06_snapshot": 6900,       # #258 C2(2026-10-17) 900->6900: 本阈值是**墙钟**口径, 而 s06 的两步
                                #   R2 上传(#258 E1 后)= 「等锁预算 + 工作预算」两段, 合法最坏耗时
                                #   ≈ 6720s(gen300 + check300 + upload-data-files 兜底2760 + posrating300×2
                                #   + upload-kelly-snapshots 兜底2760), 旧 900 必然误报(10-13/10-15 云上
                                #   rc=124 + 同日台账「耗时超阈值 900s」已实测触发)。
                                #   6900 = 6720 + 180 裕量 < 配套①(云上 unit 墙 3300->>=7020, 用户
                                #   授权批) —— 阈值**故意略早于**硬墙, 让「进行中超时」先报而不是等墙杀。
                                #   防挂死不靠本阈值: 内层各 run_to 已 fail-closed 退出 + oneshot 硬墙 +
                                #   check_s06_freshness.py 产出新鲜度独立兜底(缺一才算 hang 漏报)。
                                #   ⚠ 配套①未落前实际硬墙仍是 3300s —— 期间本阈值只是「偏松但不漏」:
                                #   900~3300s 的合法长 R2 重试不再误报; 真跑飞 >3300s 由墙杀走
                                #   退出失败通道 + 进行中通道按 6h 上限兜底, 不会静默。
    # ⚠ 抬本值时注意: 真告警 key 含阈值维度({task}|dur>{thresh}s), 切换后旧 900 key 会在
    #   下一轮走恢复循环发一封 [恢复](口径变了, 异常在新口径下已不算异常), 属预期一次性抖动。
    "nextday_plan": 900,        # 15min(生成器读4产物+K=1重算+写两树+R2上传(300s超时)+通知(120s超时), 实测秒级; 裕量防 R2 重试)
    "nextday_gap_check": 1800,  # 30min(就绪闸+跨 9:30 锚点重试(9:28/9:31/9:35/9:40, 最坏等到 9:40)+R2上传+通知, 最坏 ~1320s; 阈值随 systemd 墙 600->1800 抬高, 2026-10-13)
}
# stats 初始化(2026-08-14 A1 补): A1 进行中检测块引用 stats, 须保证 STATS_FILE 不存在/
#   解析失败时 stats 仍为 [] 而非 NameError(否则进行中检测整块崩溃)。
stats = []
if STATS_FILE.exists():
    try:
        with open(STATS_FILE, encoding="utf-8") as f:
            stats = json.load(f)
        for s in stats:
            exit_code = s.get("last_exit")
            # P2-3(2026-10-25): systemd 真值失败由 unit 通道({task}|unit_exit!=0|{code})
            # 唯一负责。本通道只处理日志口径(log / log-deploy / log-collect)与 sysd 不可用
            # 的回退; 否则同一故障会两跳两次: 本轮 stats 刷新失败 → unit 通道报, 下轮 stats
            # 恢复后 → 本通道用 {task}|exit!=0|{code} 再报一次。
            # P2(2026-10-25): 跳过前必须做一次性键迁移 —— 旧键 `{task}|exit!=0|{code}`
            # 若不标记 seen, 恢复环会发「已恢复」, 而同轮新键首报 SEVERE = 自相矛盾。
            if _unit_channel_owns_row(s, SYSTEMD_TRUTH_ON):
                _migrate_unit_owned_keys(
                    s.get("task"), s.get("unit_exit"), s.get("last_exit"),
                    alert_state, seen_keys_this_run, NOW.strftime("%Y-%m-%d %H:%M:%S"))
                continue
            # null=进行中/无数据不算失败；非0=退出失败
            # #309 拍板点1=A: 采集=0 且 deploy!=0(=主流程成功、子步骤失败) → warning 聚合,
            # 不进 alerts(不首报 SEVERE), 也不落 active(避免占恢复闭环)。
            if (exit_code is not None and exit_code != 0
                    and s.get("last_exit_tier") == "warning"):
                _dwk = f"{s['task']}|deploy_warn"
                seen_keys_this_run.add(_dwk)
                _dmsg = (f"{s['task']} 子步骤失败 last_exit={exit_code} "
                         f"last_run={s.get('last_run') or ''} "
                         f"(deploy={s.get('log_deploy')}, 采集={s.get('log_collect')}; "
                         f"主流程成功, 按 warning 聚合不首报 SEVERE)")
                try:
                    subprocess.run(
                        [
                            sys.executable, str(REPO / "scripts" / "notify.py"),
                            f"[告警] {s['task']} 子步骤失败(deploy={s.get('log_deploy')})",
                            _dmsg, "--tier", "warning",
                            "--dedup-key", _dwk, "--dedup-window", "21600",
                            "--from-prefix", "[告警]",
                        ],
                        capture_output=True, text=True, timeout=30, check=False,
                    )
                except Exception as _dwe:
                    print(f"[warn] {s['task']} deploy warning 入队失败: {_dwe}",
                          file=sys.stderr)
                print(f"[deploy-warn] {_dmsg}")
            elif exit_code is not None and exit_code != 0:
                last_run_str = s.get("last_run") or ""
                is_stale = False
                if last_run_str:
                    try:
                        # last_run 格式 "2026-07-24 20:05"（无秒，gen_schedule_stats 写入）
                        last_run_dt = datetime.strptime(last_run_str, "%Y-%m-%d %H:%M")
                        age = NOW - last_run_dt
                        if age > STALE_EXIT_THRESHOLD:
                            is_stale = True
                    except ValueError:
                        print(f"[warn] {s.get('task')} last_run 格式异常: {last_run_str}", file=sys.stderr)
                # 去重 key: task|exit!=0|exit_code (与 log异常关键词路径结构对称)
                # 标记本次仍存在(防误报恢复),无论 stale 与否(与 log关键词路径 L250-251 同逻辑)
                dedup_key = f"{s['task']}|exit!=0|{exit_code}"
                seen_keys_this_run.add(dedup_key)
                if is_stale:
                    # 旧告警已过期(任务>24h没跑)，等下次任务跑更新 stats 自动清除，不重复 SEVERE
                    # state 保持 active(stale 不触发误恢复),等任务真正跑 exit=0/null 才恢复
                    print(
                        f"[info] {s['task']} 退出失败 last_exit={exit_code} "
                        f"last_run={last_run_str} 距今>{int(STALE_EXIT_THRESHOLD.total_seconds()//3600)}h, "
                        f"旧告警已过期,等下次任务跑更新(不重复 SEVERE)"
                    )
                # #123 R3(2026-10-01): nextday_plan 自身通道(nextday_plan.sh L68-76, dedup-key
                # nextday_plan_fail)已发详细告警; 若产物 data/nextday_plan.json 今日已落盘
                # (=计划实际已生成, 失败面多为 R2 上传/通知段), monitor exit!=0 汇总通道不再
                # 双发。产物未生成=真失败 → 双保险双响(反例 B 保证)。判定函数
                # scripts/alert_denoise_rules.py:r3_nextday_product_generated_today。
                elif s.get("task") == "nextday_plan" and adr.r3_nextday_product_generated_today(
                    REPO, NOW.strftime("%Y-%m-%d")
                ):
                    _ex_nd = alert_state.get(dedup_key)
                    if _ex_nd is not None and _ex_nd.get("status") == "active":
                        _ex_nd["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                    print(
                        f"[r3-nextday-suppress] nextday_plan exit={exit_code} 但产物今日已生成, "
                        f"自身通道已发详细告警, monitor 汇总去重"
                    )
                # #160 收口 R7②(2026-10-05): r2_consistency 包装器自身通道
                # (check_r2_consistency.sh → notify --dedup-key r2_consistency_fail, 含问题
                # 明细)已为**本次运行实例**发过告警时, 本 exit!=0 汇总通道不再复述(同一 FAIL
                # 走两通道 = 两封邮件)。判据 = notify_dedup.json 的 last_alerted >= 本次
                # last_run。反例保证(不吞真故障): 包装器告警发送失败/脚本在 notify 前被杀/
                # 去重状态缺失 → 判定 False → 本通道照发(双保险)。判定函数
                # scripts/alert_denoise_rules.py:r7_r2_consistency_wrapper_alerted。
                elif s.get("task") == "r2_consistency" and adr.r7_r2_consistency_wrapper_alerted(
                    REPO, last_run_str
                ):
                    _ex_r2c = alert_state.get(dedup_key)
                    if _ex_r2c is not None and _ex_r2c.get("status") == "active":
                        _ex_r2c["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                    print(
                        f"[r7-r2consistency-suppress] r2_consistency exit={exit_code} 但包装器"
                        f"通道已为本次运行(last_run={last_run_str})发过告警, monitor 汇总去重"
                    )
                # #196②(2026-10-05): cloud_unit_patrol 漂移时包装器自身通道
                # (cloud_unit_patrol.sh → notify --dedup-key cloud_unit_patrol_drift, 含差异明细)
                # 已为**本次运行实例**发过告警时, 本 exit!=0 汇总通道不再复述(同 r2_consistency
                # 先例; 否则同一次漂移 = 包装器邮件 + 本通道邮件 + check_failed_units failed-unit
                # 邮件 三封)。反例保证(不吞真故障): 包装器 notify 发送失败/去重表缺失 → 判定
                # False → 本通道照发。注意 patrol 的 exit 3(环境守卫 SKIP)**不 notify** ⇒
                # 判定 False ⇒ 本通道照报(正是 #191 P2-1 要的「exit 3 生产可见」)。
                elif s.get("task") == "cloud_unit_patrol" and adr.wrapper_channel_alerted(
                    REPO, last_run_str, adr.PATROL_DRIFT_DEDUP_KEY
                ):
                    _ex_cup = alert_state.get(dedup_key)
                    if _ex_cup is not None and _ex_cup.get("status") == "active":
                        _ex_cup["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                    print(
                        f"[196-patrol-suppress] cloud_unit_patrol exit={exit_code} 但包装器"
                        f"通道已为本次运行(last_run={last_run_str})发过告警, monitor 汇总去重"
                    )
                # #245 批2 B4-3 收口(2026-10-10): nextday_gap_check 伪跳空校验失败时包装器
                # 自身通道(nextday_gap_check.py --dedup-key nextday_gap_check_fail, 及 .sh 同键
                # 兜底)已为本次运行实例发过告警时, 本 exit!=0 汇总通道不再复述(同 r2_consistency/
                # cloud_unit_patrol 先例; 同一失败走 py+sh+monitor 三通道 = 三封邮件)。
                # 反例保证(不吞真故障): 包装器 notify 发送失败 / py 与 sh 同时被杀 / 去重表缺失
                # → 判定 False → 本通道照发。判定函数
                # scripts/alert_denoise_rules.py:wrapper_channel_alerted(读 notify_dedup.json 的
                # adr.NEXTDAY_GAP_DEDUP_KEY.last_alerted >= last_run[:16], 解析失败 fail-open False)。
                elif s.get("task") == "nextday_gap_check" and adr.wrapper_channel_alerted(
                    REPO, last_run_str, adr.NEXTDAY_GAP_DEDUP_KEY
                ):
                    _ex_ngc = alert_state.get(dedup_key)
                    if _ex_ngc is not None and _ex_ngc.get("status") == "active":
                        _ex_ngc["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                    print(
                        f"[r8-nextday-gap-suppress] nextday_gap_check exit={exit_code} 但包装器"
                        f"通道已为本次运行(last_run={last_run_str})发过告警, monitor 汇总去重"
                    )
                else:
                    existing = alert_state.get(dedup_key)
                    if _recurrence_suppressed(existing, last_run_str):
                        # P1(2026-09-24 告警降噪): recovered 后 6h 内复现=同一事件振荡,
                        # 抑制 SEVERE(9-18 一天 13 封根因: 15min 轮询每轮复现当新异常直发)。
                        # 状态翻 active 保持, 防持续复现时每轮重复进本分支仍被抑制。
                        existing["status"] = "active"
                        existing["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                        adr.record_suppression(
                            mechanism="recurrence", key=dedup_key,
                            reason="recovered 后 <6h 复现(同事件振荡)",
                            source="schedule_monitor", repo=REPO,
                            extra={"label": f"{s['task']} 退出失败", "exit": exit_code})
                        print(
                            f"[recurrence-suppress] {s['task']} 退出失败(exit={exit_code}) "
                            f"已恢复旧 run 重放, 抑制不重发"
                        )
                    elif existing is None or existing.get("status") != "active":
                        # 首次发现 或 超过抑制窗口后复现 = 发 SEVERE + 写 state
                        alerts.append(
                            f"SEVERE: {s['task']} 退出失败 last_exit={exit_code} "
                            f"last_run={last_run_str}"
                        )
                        alert_state[dedup_key] = {
                            "status": "active",
                            "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "keyword": f"exit={exit_code}",
                            "line_sample": f"last_run={last_run_str}",
                            "message": alerts[-1],
                            "requires_action": True,
                        }
                    else:
                        # 已 active = 抑制不重发, 满 24h 强制升级提醒一次
                        _active_escalate(existing, dedup_key,
                                         f"{s['task']} 退出失败(exit={exit_code})")
            # 第4盲区修复: log 异常关键词检查(脚本吞异常 exit=0 漏报)
            # 即使 last_exit=0(异常被 try/except 吞),log 里有 Traceback/异常类名也算失败
            # 复用 24h stale 去重(与 exit!=0 同逻辑, 旧告警不重复 SEVERE)
            if s.get("log_anomaly"):
                keyword = s.get("log_anomaly_keyword") or "?"
                line = (s.get("log_anomaly_line") or "")[:120]
                line_sample = line[:80]
                # 去重 key: task|keyword|line前80字符md5前8位
                dedup_key = (
                    f"{s['task']}|{keyword}|"
                    f"{hashlib.md5(line_sample.encode('utf-8', errors='replace')).hexdigest()[:8]}"
                )
                # 标记本次仍存在(防误报恢复),无论 stale 与否
                seen_keys_this_run.add(dedup_key)
                last_run_str_a = s.get("last_run") or ""
                is_stale_a = False
                if last_run_str_a:
                    try:
                        last_run_dt_a = datetime.strptime(last_run_str_a, "%Y-%m-%d %H:%M")
                        if NOW - last_run_dt_a > STALE_EXIT_THRESHOLD:
                            is_stale_a = True
                    except ValueError:
                        pass
                # #245 批2 B4-3 收口(2026-10-10): nextday_gap_check 的 log 异常关键词段与 exit!=0
                # 段是同一事实的两面(伪跳空校验失败)。exit!=0 时**交 exit 段告警**, 本段静默不复述
                # (exit 段已 L705 add dedup_key, 防恢复循环误判消失); exit==0 但 log 有异常(吞异常)
                # = 真信号, 本段照报。seen 已 L807 add。
                _r8_ngc_skip = (
                    s.get("task") == "nextday_gap_check"
                    and isinstance(exit_code, int) and exit_code != 0
                )
                if _r8_ngc_skip:
                    print(
                        f"[r8-nextday-gap-suppress] nextday_gap_check log异常 keyword={keyword} "
                        f"但 exit={exit_code}!=0, exit 段负责告警, 关键词段去重不复述"
                    )
                elif is_stale_a:
                    # 24h stale 兜底(state 丢失时仍不轰炸)
                    print(
                        f"[info] {s['task']} log异常 keyword={keyword} "
                        f"last_run={last_run_str_a} 距今>"
                        f"{int(STALE_EXIT_THRESHOLD.total_seconds()//3600)}h, "
                        f"旧告警已过期,等下次任务跑更新(不重复 SEVERE)"
                    )
                else:
                    existing = alert_state.get(dedup_key)
                    if _recurrence_suppressed(existing, last_run_str_a):
                        # P1(2026-09-24 告警降噪): recovered 后 6h 内复现=同一事件振荡
                        # (瞬时 log 异常每轮复现被当"新异常"), 抑制 SEVERE。
                        # 状态翻 active 保持, 防持续复现每轮重复进本分支仍被抑制。
                        existing["status"] = "active"
                        existing["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                        adr.record_suppression(
                            mechanism="recurrence", key=dedup_key,
                            reason="recovered 后 <6h 复现(同事件振荡)",
                            source="schedule_monitor", repo=REPO,
                            extra={"label": f"{s['task']} {keyword} 异常"})
                        print(
                            f"[recurrence-suppress] {s['task']} {keyword} 已恢复旧 run 重放, 抑制不重发"
                        )
                    elif existing is None or existing.get("status") != "active":
                        # 2026-08-24 瞬时超时降噪(教训: intraday_snapshot R2 PUT 超时
                        # 连续 11 次全部自愈,每次都 SEVERE 邮件=假警报轰炸)。
                        # 瞬时/降级类标记先入稳定桶计数(line md5 每次不同,不能按
                        # dedup_key 计数),连续>=3 次跨轮仍异常才升级 SEVERE;未达阈值
                        # 只记 dashboard 不通知(warning 语义)。
                        # 2026-09-24 硬化(用户拍板"自愈识别"方案): 缓冲条件去掉任务名单
                        # (TRANSIENT_TIMEOUT_TASKS/EXTRA_DEGRADE_TASKS 已删), 改纯 severity
                        # 语义判断——gen_schedule_stats 已把「⚠ 瞬态/设计内降级/未定论」
                        # 标 severity=degrade(普通路径 Fix C 的 ⚠ 瞬态行任务在跑、EXTRA 的
                        # fetch_news/gen_daily_brief ⚠ 降级标记), 真失败/非瞬态标 critical
                        # 或 None → 走下方 else 首报(真异常不该拖, 零延迟)。
                        if s.get("log_anomaly_severity") == "degrade":
                            _bk = f"{s.get('task')}|marker_buffer"
                            _b = alert_state.get(_bk) or {}
                            _bs = _b.get("status")
                            if _bs == "pending":
                                _c = (_b.get("consecutive_count") or 0) + int(
                                    bool(last_run_str_a) and bool(_b.get("last_run"))
                                    and last_run_str_a > _b["last_run"])
                            elif _bs == "alerted":
                                # 已就同类告警过但行内容变了=持续异常换脸,直接升级可见
                                _c = TRANSIENT_TIMEOUT_THRESHOLD
                            else:
                                _c = 1
                            alert_state[_bk] = {
                                "status": "alerted" if _c >= TRANSIENT_TIMEOUT_THRESHOLD else "pending",
                                "first_seen": _b.get("first_seen") or NOW.strftime("%Y-%m-%d %H:%M:%S"),
                                "consecutive_count": _c,
                                "keyword": "marker_buffer",
                                "last_run": max(last_run_str_a or "", _b.get("last_run") or ""),
                                "line_sample": line_sample,
                            }
                            # #232(2026-10-07): 计数桶补 mark seen —— 防主恢复循环(L1676-1684)对
                            # 「pending 且未 seen 且非 r2_/72h_ 前缀」的桶键每 tick 误翻 recovered
                            # (否则下 tick L768 else 分支把 count 重置恒 1, SEVERE 结构性不可达=零报)。
                            # 与 r2_intraday_lag 计数桶/missed L381/dedup_key L718 同款既有写法。
                            # 只在 degrade tick 标记 ⇒ 链断(无 degrade)时不再 seen, 恢复循环/inline
                            # 照常清链、下轮从 1 起(防抖语义保持)。语义=按 tick 的「连续>=3轮(≈45min)
                            # 未定论」哨, 阈值与 r2_lag 同族, 不动常量。
                            seen_keys_this_run.add(_bk)
                            if _c < TRANSIENT_TIMEOUT_THRESHOLD:
                                print(
                                    f"[marker_buffer] {s.get('task')} {keyword} 连续{_c}/"
                                    f"{TRANSIENT_TIMEOUT_THRESHOLD} 轮未自愈,暂不通知"
                                    f"(降级/瞬时标记连续>=3轮才SEVERE)"
                                )
                            else:
                                alerts.append(
                                    f"SEVERE: {s['task']} log异常关键词<{keyword}> "
                                    f"exit={exit_code} 已连续{_c}轮未自愈(阈值"
                                    f"{TRANSIENT_TIMEOUT_THRESHOLD}) "
                                    f"last_run={last_run_str_a} 行: {line}"
                                )
                                alert_state[dedup_key] = {
                                    "status": "active",
                                    "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                                    "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                                    "keyword": keyword,
                                    "line_sample": line_sample,
                                    "message": alerts[-1],
                                    "requires_action": True,
                                }
                        else:
                            # 首次发现 或 恢复后再次出现 = 发 SEVERE + 写 state
                            alerts.append(
                                f"SEVERE: {s['task']} log异常关键词<{keyword}> "
                                f"exit={exit_code}(可能被try/except吞) "
                                f"last_run={last_run_str_a} 行: {line}"
                            )
                            alert_state[dedup_key] = {
                                "status": "active",
                                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                                "keyword": keyword,
                                "line_sample": line_sample,
                                "message": alerts[-1],
                                "requires_action": True,
                            }
                    else:
                        # 已 active = 抑制不重发, 满 24h 强制升级提醒一次(报告实证病灶:
                        # nextday_gap_check|ConnectionError 连续 9 天 1,125 轮零提醒)
                        _active_escalate(existing, dedup_key, f"{s['task']} {keyword} 异常")
            # 2026-08-24 瞬时超时桶自愈重置: 本轮该任务无 log 异常=抖动已过去,
            # 桶翻 recovered 静默(不发恢复邮件); 若已达阈值发过 SEVERE, 原告警 key
            # 的恢复通知仍由主恢复循环负责(桶只管计数,不管通知生命周期)。
            # 2026-09-24 硬化: 恢复检测同样去掉名单限制(桶 key 统一 |marker_buffer,
            # 任何任务本轮无 log 异常即视为抖动自愈, 连续计数重置)。
            if not s.get("log_anomaly"):
                _bk_r = f"{s.get('task')}|marker_buffer"
                _b_r = alert_state.get(_bk_r)
                if _b_r and _b_r.get("status") in ("pending", "alerted"):
                    alert_state[_bk_r] = {
                        **_b_r,
                        "status": "recovered",
                        # #232(2026-10-07): 复位时显式清 count(状态洁净; 与 r2_intraday_lag
                        # L2205-2211 / overview judge L250-253 同款)。即使不清, 下轮 degrade 读
                        # status=recovered 走 L768 else 分支也会重置为 1 —— 此处清=复位语义显式化。
                        "consecutive_count": 0,
                        "recovered_at": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                        "recovery_reason": "marker_buffer_self_healed",
                    }
                    print(f"[marker_buffer] {s.get('task')} 标记/超时抖动已自愈(连续计数重置)")
            # 维度③: 执行耗时阈值检查（R2迁移72h监控 2026-08-08）
            # schedule_stats.json 的 last_duration_sec 字段,超阈值告警(进程退化/卡死信号)。
            # intraday ~7min正常 >600s(10min)告警(重叠下一10min槽=下轮读旧数据);
            # update_all 正常 max~60min(实测3609s) >4200s(70min)告警; backfill 正常 max~62min
            #   (21:00槽08-10 3707s) >4500s(75min)告警; (2026-08-14 依实测重标)
            # us_stock_morning 任务本身秒级,但全量 deploy(17-26min)恒超 900s;2026-08-18 阈值 900->1800(30min)。
            # 只检查最近 24h 内完成的任务(stale 不重复告警,同 exit/log_anomaly 逻辑)。
            # 恢复检测: dur 降回阈值内 -> key 未 seen -> L476 恢复循环自动发恢复邮件。
            _dur = s.get("last_duration_sec")
            _dur_task = s.get("task")
            # 2026-08-14 告警优化 A1: 进行中任务收集到 in_progress_tasks。
            # 判定抽为纯函数 _in_progress_state(见常量区注释): "running" 才收集;
            #   "stale"(最新 run 无结束行的陈旧起点, #162) 不算 —— 否则其历史告警被永久
            #   hold(第 ② 用途)且 A1 也无意义(last_run 早已过时)。
            #   ⚠️ 保留"排除 exit!=0"(失败/被杀, 已由退出检查告警, 防重复)。
            # 用途: ①进行中超时检测(A1新增块) ②恢复检测循环跳过该任务的 key
            #   (防 8-14 误恢复: update_all 卡死 dur=null, 未 seen -> 误判"已消失")。
            _ip_state = _in_progress_state(s, NOW)
            if _ip_state == "running":
                in_progress_tasks.add(_dur_task)
            elif _ip_state == "stale":
                # #401(2026-12-19, 消音器变探测器): 旧分支只打一行日志(判词「任务实际
                # 已结束」是**消音假设**)。但 2026-12-17 intraday 23h 挂死事故形态恰好是:
                # stats 侧 dur=null >6h 无结束行 + systemd 侧 ActiveState 恒 active —— 旧
                # 判词把它当「已结束的陈旧起点」静默放过 23h。现在交叉 unit 真值
                # (_stale_hang_event 纯函数): 仍 active/activating ⇒ 真挂死 SEVERE
                # (key 含 task 对象标识, L60); 非 active ⇒ 维持旧行为(陈旧起点自愈语义不变)。
                _sh = _stale_hang_event(_dur_task, s, UNIT_STATES, _TASK_TO_UNIT)
                if _sh:
                    _hk = _sh["key"]
                    seen_keys_this_run.add(_hk)
                    _hex = alert_state.get(_hk)
                    if _hex is None or _hex.get("status") != "active":
                        alerts.append(
                            f"SEVERE: {_dur_task} 疑似挂死(stats 侧 dur=null 距今 > "
                            f"{int(IN_PROGRESS_MAX_AGE.total_seconds() // 3600)}h 无结束行, 且 "
                            f"systemd 侧 {_sh.get('unit') or '(unit?)'} ActiveState="
                            f"{_sh.get('active_state')} 仍在跑) —— 2026-12-17 同款病灶曾"
                            f"挂死 23h, 需人工查日志 / journalctl -u {_sh.get('unit')}"
                        )
                        alert_state[_hk] = {
                            "status": "active",
                            "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "keyword": "unit_hang_stale",
                            "line_sample": _sh["line_sample"],
                            "message": alerts[-1],
                            "requires_action": True,
                        }
                    else:
                        _active_escalate(_hex, _hk, f"{_dur_task} unit 挂死(stale 交叉证据)")
                else:
                    _st_truth = (UNIT_STATES or {}).get(
                        _TASK_TO_UNIT.get(_dur_task) or "") or {}
                    print(
                        f"[in-progress-stale] {_dur_task} dur=null 但 last_run={s.get('last_run')} 距今 > "
                        f"{int(IN_PROGRESS_MAX_AGE.total_seconds() // 3600)}h"
                        f"(无结束行的陈旧起点, unit 侧 active_state={_st_truth.get('active_state')},"
                        f"不判进行中不告警)"
                    )
            if _dur is not None and _dur_task in DUR_THRESHOLDS:
                _dur_thresh = DUR_THRESHOLDS[_dur_task]
                # P1-3(2026-09-24, r2-false-success-rootfix): intraday 盘后槽阈值分档。
                # 600s 按盘中(09:35-15:35)时效设计; 盘后 20:35 槽混入 dump+R2 上传
                # (实测 8/12 661s、8/13 2493s, alert-system-evaluation.md L120/L172 P0-2
                # 建议)且 P2-1 收盘轮排队最坏 ~7300s, 600s 必爆「执行耗时超标」SEVERE 噪音。
                # 按 last_run 的 HH:MM 分档: >=20:00 盘后槽放宽到 1800s; 盘中槽保持 600s 严格
                # (时效敏感, 超时即重叠下一 10min 槽读旧数据)。只动 intraday, 其余任务不受影响。
                # 【P2② 实测复核(2026-09-24, 云上 intraday_snapshot_launchd.log 9/14-9/23 全配对)】:
                #   intraday_snapshot 无 16:00/17:50 槽(plist 仅盘中10min档+15:35+20:35, TASKS 表
                #   同源; 17:50 是 update_all 独立任务)。15:35 槽近8交易日 max=418s 恒<600s 无需
                #   放宽; 20:35 槽近8交易日 max=965s(9/15), >=20:00 放宽到 1800s 已覆盖、无超档。
                #   结论: 无需给 16:00/17:50 加 dur 分档(槽点不存在), 现状分档正确。
                if _dur_task == "intraday_snapshot":
                    _dur_lr_slot = s.get("last_run") or ""
                    try:
                        if datetime.strptime(_dur_lr_slot, "%Y-%m-%d %H:%M").strftime("%H:%M") >= "20:00":
                            _dur_thresh = 1800
                    except (ValueError, TypeError):
                        pass
                if _dur > _dur_thresh:
                    _dur_lr = s.get("last_run") or ""
                    _dur_stale = False
                    if _dur_lr:
                        try:
                            _dur_lr_dt = datetime.strptime(_dur_lr, "%Y-%m-%d %H:%M")
                            if NOW - _dur_lr_dt > STALE_EXIT_THRESHOLD:
                                _dur_stale = True
                        except ValueError:
                            pass
                    if not _dur_stale:
                        _dur_key = f"{_dur_task}|dur>{_dur_thresh}s"
                        seen_keys_this_run.add(_dur_key)
                        _ex_dur = alert_state.get(_dur_key)
                        # #240 ③(2026-10-09) 单轮碰线降噪: 计数桶 pending→active(镜像 marker_buffer
                        # 模式)。桶键带阈值维度(dur_buffer|{阈值})防盘中槽(900)与盘后槽(1800)计数串用
                        # ——否则「盘后已 alerted」的桶会让次日盘中首轮碰线直接达阈(假 SEVERE)。
                        _dur_cnt_key = f"{_dur_task}{adr.DUR_BUFFER_KEY_MARK}{_dur_thresh}"
                        seen_keys_this_run.add(_dur_cnt_key)  # 防主恢复循环对 pending 桶静默翻 recovered
                        _dur_b = alert_state.get(_dur_cnt_key) or {}
                        _dur_bs = _dur_b.get("status")
                        # 复审 F2: 陈旧桶保护 —— 上次观测 >24h(任务已停跑, 桶不再被复位)按新建处理,
                        # 防陈年 consecutive_count 让一个单轮碰线假达阈(见文件头 F2 注)
                        _dur_last_seen = _dur_b.get("last_seen")
                        if _dur_last_seen:
                            try:
                                _dur_stale_b = (NOW - datetime.strptime(
                                    _dur_last_seen, "%Y-%m-%d %H:%M:%S") > DUR_BUFFER_MAX_AGE)
                            except (ValueError, TypeError):
                                _dur_stale_b = True
                            if _dur_stale_b:
                                _dur_b, _dur_bs = {}, None
                        _dur_prev_c = _dur_b.get("consecutive_count") or 0
                        if _dur >= _dur_thresh * DUR_IMMEDIATE_MULTIPLE:
                            _dur_c = DUR_CONTINUOUS_THRESHOLD  # 单次极端超阈: 视同已达连续阈值, 立即报
                        elif _dur_bs in ("pending", "alerted") and _dur_prev_c >= 1:
                            # Only a distinct completed run increases execution count.
                            # Missing/older run identity is unknown, never another failure.
                            _dur_c = _dur_prev_c + int(bool(_dur_lr)
                                and bool(_dur_b.get("last_run"))
                                and _dur_lr > _dur_b["last_run"])
                        else:
                            _dur_c = 1
                        alert_state[_dur_cnt_key] = {
                            "status": "alerted" if _dur_c >= DUR_CONTINUOUS_THRESHOLD else "pending",
                            "first_seen": _dur_b.get("first_seen") or NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "consecutive_count": _dur_c,
                            "last_run": max(_dur_lr, _dur_b.get("last_run") or ""),
                            "last_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "keyword": "dur_buffer",
                            "line_sample": f"dur={_dur}s thresh={_dur_thresh}s last_run={_dur_lr}",
                        }
                        # #123 R2(2026-10-01): 「执行耗时」与「进行中超时」双通道同 (task,last_run)
                        # 合并——同一次卡死两套独立 key(L699 本 dur 通道 + L894 超时通道)本就各发
                        # 一封(09-30 实测同轮双发); 现在共享 merge|{task}|{last_run} key, 先发通道
                        # 独占(r2_merge_mark), 后发通道查 r2_merge_already_sent 归入已发(不再双发)。
                        # 反例保证: 同实例合并后仍必响(首条由先发通道发出); 隔日再卡=新 last_run=新
                        # merge key=独立再响, 不吞跨天(判定函数 scripts/alert_denoise_rules.py:r2_*)。
                        if _dur_c < DUR_CONTINUOUS_THRESHOLD:
                            print(f"[dur_buffer] {_dur_task} 耗时 {_dur}s 超阈值 {_dur_thresh}s "
                                  f"连续{_dur_c}/{DUR_CONTINUOUS_THRESHOLD}轮, 暂不通知(单轮碰线; "
                                  f">={_dur_thresh * DUR_IMMEDIATE_MULTIPLE}s 或连续"
                                  f"{DUR_CONTINUOUS_THRESHOLD}轮才 SEVERE; dur=null 轮不复位)")
                        elif adr.r2_merge_already_sent(alert_state, _dur_task, _dur_lr):
                            print(f"[r2-merge-suppress] {_dur_task} 耗时超阈值 {_dur_thresh}s: "
                                  f"同 last_run<{_dur_lr}> 已由超时/耗时另一通道发出, 合并去重")
                        elif _ex_dur is None or _ex_dur.get("status") != "active":
                            alerts.append(
                                f"SEVERE: {_dur_task} 执行耗时 {_dur}s 超阈值 {_dur_thresh}s "
                                f"last_run<{_dur_lr}> (进程退化/卡死信号)"
                            )
                            alert_state[_dur_key] = {
                                "status": "active",
                                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                                "keyword": f"dur>{_dur_thresh}s",
                                "line_sample": f"dur={_dur}s last_run={_dur_lr}",
                                "message": alerts[-1],
                                "requires_action": True,
                            }
                            adr.r2_merge_mark(alert_state, _dur_task, _dur_lr, NOW)
                        else:
                            _active_escalate(_ex_dur, _dur_key,
                                             f"{_dur_task} 耗时超阈值(>{_dur_thresh}s)")
                else:
                    # #240 ③: 耗时回到阈值内 = 碰线/退化已过去 → 计数桶复位(静默; 已发 SEVERE 的
                    # 恢复通知仍由主恢复循环负责, 不在此发)。archive 语义与 marker_buffer 复位同款。
                    _dur_cnt_key_r = f"{_dur_task}{adr.DUR_BUFFER_KEY_MARK}{_dur_thresh}"
                    _dur_br = alert_state.get(_dur_cnt_key_r)
                    if (_dur_br and _dur_br.get("status") in ("pending", "alerted")
                            and s.get("last_run") and
                            s["last_run"] > (_dur_br.get("last_run") or "")):
                        alert_state[_dur_cnt_key_r] = {
                            **_dur_br,
                            "status": "recovered",
                            "consecutive_count": 0,
                            "recovered_at": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                        }
            # P1-1(2026-09-24, r2-false-success-rootfix): r2_skip_count 真正消费——
            # SKIPPED_LOCKED(R2 上传锁忙跳过本轮)单次是设计让路(下轮 10min 后重试),
            # 不上 SEVERE(噪噪音); 但**连续多轮** skip = 上传缺口持续(收盘版/每日版可能
            # 一直没上 R2), 必须自动发现告警。gen_schedule_stats 已把 TASKS 表任务 +
            # gen_daily_brief/fetch_news(EXTRA_MARKER_SCANS)的 r2_skip_count 输出进
            # schedule_stats.json, 此处消费: 连续多轮 r2_skip_count>0 → SEVERE。
            # 判定: 用 alert_state 的 {task}|r2_skip_rounds 计数跨轮次(15min 一轮 monitor,
            # intraday 10min 一轮, 连续 3 轮 monitor 看到 skip ≈ intraday 连续 3-5 轮 skip)。
            # 恢复: 本轮 r2_skip_count==0/缺失 → 计数清零, key 未 seen → 主恢复循环自动发
            # 恢复邮件。notify 出口与既有告警一致。
            # [#181 2026-10-07 fetchnews-denoise, ①d 三改(计数语义治本, 用户已拍板动此冻结面)]:
            #   ① 轮去重: count_key 增 last_round(= stats last_run 分钟串)做轮标识, 同一轮被多
            #      个 tick 消费时不再重复 +1。根因: fetch_news 每小时 :01/:45 两轮 + 30min 新鲜
            #      窗 + :45 stale, 使「一个真 skip 轮」被 :00/:15/:30 三个 tick 各计 1 次 →
            #      消息自称「连续 3 轮」实则 distinctRounds=2(实测 13/13 SEVERE 皆 counted=3/
            #      distinctRounds=2)。
            #   ② 去假清零: 滞留 skip(本轮无新运行)不再清连续链(保链), 替换旧「age>30min ⇒
            #      清零 + 下一 tick 假恢复」的结构性循环(旧循环致 7h 锁事件每小时重报 1 封)。
            #   ③ seen 补全: 连续计数 >= 阈值 的**任一** skip tick(含新轮/重复轮/滞留轮)都 mark
            #      告警 key seen —— 否则通用恢复循环(L1644-1716, 本轮不改)会在 15min 后把未
            #      seen 的 active key 误判「已消失」→ 假恢复 → 1h 后重报。
            #   保留 else(本轮无 skip)清链分支 = 唯一合法清零点 = 真恢复入口(不得一并去掉)。
            #   阈值 R2_SKIP_CONTINUOUS_THRESHOLD / R2_SKIP_OBS_WINDOW 保持原值(未实现任何 dial)。
            _r2_skip_cnt = s.get("r2_skip_count")
            # 原始skip次数保留；仅overfit同轮发布核验成功且最终exit0可结束未上传链。
            if (isinstance(_r2_skip_cnt, int) and _r2_skip_cnt > 0
                    and not (s.get("task") == "overfit_monitor"
                             and s.get("r2_skip_recovered") is True
                             and type(s.get("last_exit")) is int
                             and s["last_exit"] == 0)):
                # P1-3(2026-09-24 r2skip-alert-fix): 计数语义修正——r2_skip_count 是「任务最近
                # 一次运行窗口内 SKIPPED_LOCKED 行数」。last_run 不在本轮观察窗口内(= 本轮没有
                # 新运行)= 滞留值, 不参与「连续 N 轮」计数(#181 后: 保链不清零, 见上②)。
                _r2_fresh = True  # 解析失败/缺失保守当新鲜处理(不因解析问题吞真告警)
                _r2_lr = s.get("last_run") or ""
                if _r2_lr:
                    try:
                        _r2_lr_dt = datetime.strptime(_r2_lr, "%Y-%m-%d %H:%M")
                        _r2_fresh = (NOW - _r2_lr_dt) < R2_SKIP_OBS_WINDOW
                    except ValueError:
                        pass  # 格式异常保守当新鲜
                _r2_cnt_key = f"{s['task']}|r2_skip_rounds"
                _r2_prev = alert_state.get(_r2_cnt_key) or {}
                _r2_n = int(_r2_prev.get("skip_rounds") or 0)
                # #181race(2026-10-09, 用户已拍板动此冻结面): 轮标识**与 skip 窗口同源**——
                #   用 gen_schedule_stats 输出的 r2_round_id(= 拥有当前 skip 窗口那一轮的「轮次
                #   开始」时间戳), **不用文件 mtime(last_run)**。根因:旧用 last_run=mtime 当轮标识,
                #   而计数窗口=[最后「已写」行, EOF) 与之异源; fetch_news :45 tick 与 :45 轮
                #   同秒起跑时「轮次开始」已 flush(mtime 先刷新)而「已写」未写(窗口仍指上一轮) ⇒
                #   same_round 误判 False ⇒ 同一真 skip 轮被 +1 两次(幻影), 阈值 3 退化为 2
                #   (假阳性; 生产样本 docs/ops/181-denoise-prod-sample-20261008.md §5)。
                #   r2_round_id 缺失(旧 stats / 非 EXTRA 任务 / 找不到窗口起点)⇒ 回退 last_run,
                #   行为与改动前逐字一致(向后兼容, 全量既有测试不变)。新鲜度判据仍用 last_run(不变)。
                _r2_round = s.get("r2_round_id") or _r2_lr
                # ① 轮去重: 仅当「本轮有新运行(last_run 新鲜)」且「轮标识 != 上次计数轮」才 +1。
                _r2_same_round = bool(_r2_round) and _r2_round == _r2_prev.get("last_round")
                if _r2_fresh and not _r2_same_round:
                    _r2_n += 1
                    _r2_prev["last_round"] = _r2_round
                    _r2_prev.setdefault("first_seen", NOW.strftime("%Y-%m-%d %H:%M:%S"))
                _r2_prev["skip_rounds"] = _r2_n
                if _r2_n > 0:
                    # 计数 key 只记录连续轮次(不写告警去重 key, 恢复循环按 count_key 判断)
                    alert_state[_r2_cnt_key] = _r2_prev
                if _r2_n >= R2_SKIP_CONTINUOUS_THRESHOLD:
                    # 达到连续阈值: 用独立告警去重 key(计数 key 状态不干扰告警去重)。
                    # ③ seen 补全: 达阈值后**每一** skip tick(新轮/重复/滞留)都 mark 告警 key
                    # seen(告警仍存在) -> 只有 skip 停止(else 清零点不 mark)恢复循环才判消失
                    # 发恢复邮件, 同时杜绝「滞留轮不 mark → 假恢复」循环。
                    _r2_alert_key = f"{s['task']}|r2_skip_alert"
                    seen_keys_this_run.add(_r2_alert_key)
                    _r2_exist = alert_state.get(_r2_alert_key)
                    # L3c(#245 批2): 自愈类降 tier + 升级逃逸。
                    #   ① 首次(或已 active 但曾 warning)且未跨升级阈值 → warning 聚合(非静默);
                    #   ② 非自愈类 = 现行为; 自愈类跨阈值 = 升级 SEVERE(必达);
                    #   ③ 升级判定必须检查 tier != "severe" 逃逸已 active 分支, 否则 warning 期
                    #      状态 active 会永久挡住升级; 升级不换 key(state 内改 tier)⇒ 恢复闭环
                    #      仍单键单恢复, 无新 key/假恢复噪音。
                    _r2_is_transient = s["task"] in R2_SKIP_TRANSIENT_TASKS
                    _r2_escalate = (
                        _r2_is_transient
                        and _r2_n >= R2_SKIP_ESCALATE_ROUNDS
                        and not (
                            _r2_exist is not None
                            and _r2_exist.get("status") == "active"
                            and _r2_exist.get("tier") == "severe"
                        )
                    )
                    if _r2_exist is None or _r2_exist.get("status") != "active" or _r2_escalate:
                        _r2_line = f"r2_skip_count={_r2_skip_cnt} 连续{_r2_n}轮"
                        _r2_severe_body = (
                            f"SEVERE: {s['task']} R2 上传锁连续 {_r2_n} 轮跳过(SKIPPED_LOCKED), "
                            f"上传缺口持续(收盘版/每日版可能未上 R2), 需人工关注"
                        )
                        if _r2_is_transient and _r2_n < R2_SKIP_ESCALATE_ROUNDS:
                            # 自愈等待只留内部证据；持续缺口仍按既有边界升级。
                            print(f"[r2-skip-pending] {s['task']} 连续{_r2_n}轮，内部记录；"
                                  f"既有人工升级边界{R2_SKIP_ESCALATE_ROUNDS}轮未达")
                            alert_state[_r2_alert_key] = {
                                "status": "pending",
                                "first_seen": _r2_prev.get(
                                    "first_seen", NOW.strftime("%Y-%m-%d %H:%M:%S")),
                                "requires_action": False,
                                "keyword": "r2_skip_continuous",
                                "line_sample": _r2_line,
                                "tier": "warning",
                            }
                        else:
                            # 非自愈类=现行为; 自愈类跨过升级阈值=升级必达(SEVERE 直发)
                            _r2_esc_note = (
                                f" 已连续 {_r2_n} 轮, 超升级阈值({R2_SKIP_ESCALATE_ROUNDS})"
                                if _r2_is_transient else ""
                            )
                            alerts.append(_r2_severe_body + _r2_esc_note)
                            alert_state[_r2_alert_key] = {
                                "status": "active",
                                "first_seen": _r2_prev.get(
                                    "first_seen", NOW.strftime("%Y-%m-%d %H:%M:%S")),
                                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                                "keyword": "r2_skip_continuous",
                                "line_sample": _r2_line,
                                "tier": "severe",
                                "message": alerts[-1],
                                "requires_action": True,
                            }
                    else:
                        # 已告警过: 刷新计数 key 触发恢复检测(本轮 skip 仍存在), 不重发
                        # (与现有 durable 告警语义一致)
                        _r2_exist["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                        _r2_exist["line_sample"] = f"r2_skip_count={_r2_skip_cnt} 连续{_r2_n}轮"
                        _active_escalate(_r2_exist, _r2_alert_key,
                                         f"{s['task']} R2 锁连续 skip")
                elif _r2_n > 0:
                    if _r2_same_round:
                        print(f"[r2-skip-dup] {s['task']} R2 锁skip 同轮重复tick"
                              f"(last_round={_r2_round}), 不重复计数"
                              f"(连续{_r2_n}/{R2_SKIP_CONTINUOUS_THRESHOLD})")
                    elif not _r2_fresh:
                        print(f"[r2-skip-stale] {s['task']} R2 锁skip为滞留值(最近运行距今>"
                              f"{int(R2_SKIP_OBS_WINDOW.total_seconds()//60)}min, 本轮无新运行), "
                              f"保链不计数(连续{_r2_n}/{R2_SKIP_CONTINUOUS_THRESHOLD})")
                    else:
                        print(f"[r2-skip] {s['task']} R2 锁skip 连续{_r2_n}/"
                              f"{R2_SKIP_CONTINUOUS_THRESHOLD} 轮(未达阈值, 不告警)")
                else:
                    # 本轮无新运行且史上无链: 纯滞留 skip, 不建空 key(不留噪音状态)
                    print(f"[r2-skip-stale] {s['task']} R2 锁skip为滞留值(最近运行距今>"
                          f"{int(R2_SKIP_OBS_WINDOW.total_seconds()//60)}min, 本轮无新运行且无"
                          f"历史链), 不计数")
            else:
                # 本轮无 skip 或已核验恢复: 连续计数清零。计数 key 本轮未 seen +
                # skip_rounds=0 -> 主恢复循环把既有告警 key 判为消失发恢复邮件。
                # (真恢复入口; #181 未改此分支。)
                _r2_cnt_key = f"{s['task']}|r2_skip_rounds"
                _r2_prev = alert_state.get(_r2_cnt_key)
                if _r2_prev and int(_r2_prev.get("skip_rounds") or 0) > 0:
                    _r2_prev["skip_rounds"] = 0
                    _r2_prev["last_round"] = None
                    print(f"[r2-skip] {s['task']} R2 锁连续skip清零(无未恢复skip)")
        # P2(2026-09-24 r2 终审): EXTRA 任务停摆漏跑告警。
        # fetch_news/gen_daily_brief 不在 MISSED_TASKS 漏跑检查(TASKS 表无对应条目,
        #   gen_schedule_stats.EXTRA_MARKER_SCANS 单独扫), 若部署外生成器整个停摆
        #   (systemd timer/脚本被删/崩) 将无声无息, 无任何告警。
        # 补: 对 EXTRA 两任务, 若 last_run(文件 mtime≈最近运行) 距今超过该任务
        #   计划频率的 N 倍(停摆阈值), 发 SEVERE。计划频率: fetch_news 30min 一轮
        #   (7:30-21:00), gen_daily_brief 每日 20:40 一轮。
        #   阈值(余量充足防误报): fetch_news 4h(错过 ~8 轮才告警), gen_daily_brief 26h。
        #   只发一次挂 active(主恢复循环在任务恢复后自动发恢复邮件)。
        for _es in stats:
            _et = _es.get("task")
            if _et not in EXTRA_MARKER_STALE_LOOPS:
                continue
            _elr = _es.get("last_run") or ""
            if not _elr:
                continue
            try:
                _elr_dt = datetime.strptime(_elr, "%Y-%m-%d %H:%M")
            except ValueError:
                continue
            _eloop = EXTRA_MARKER_STALE_LOOPS[_et]
            if NOW - _elr_dt <= _eloop:
                continue
            _stale_key = f"{_et}|extra_stale"
            seen_keys_this_run.add(_stale_key)
            _ex_stale = alert_state.get(_stale_key)
            if _ex_stale is None or _ex_stale.get("status") != "active":
                alerts.append(
                    f"SEVERE: {_et} 停摆(超{int(_eloop.total_seconds()//3600)}h 未运行) "
                    f"last_run={_elr} (定时器可能被删/脚本崩, 无标准漏跑检查覆盖)"
                )
                alert_state[_stale_key] = {
                    "status": "active",
                    "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                    "keyword": "extra_stale",
                    "line_sample": f"last_run={_elr}",
                    # #282 审查 MF6(2026-10-22): 首次即记连续轮次, 否则停摆正文
                    # 「连续失败」恒为「未知」(评估报告 §7.3 三字段硬要求)。
                    "consecutive_count": 1,
                    "message": alerts[-1],
                    "requires_action": True,
                }
            else:
                # MF6: active = 停摆持续, 每轮 +1(监控 15min 一轮)。恢复后状态键删除,
                # 下次重建从 1 起 —— 与其它通道的 consecutive_count 语义一致。
                _ex_stale["consecutive_count"] = int(_ex_stale.get("consecutive_count") or 0) + 1
                _active_escalate(_ex_stale, _stale_key, f"{_et} 停摆告警")
        # #228 M1(2026-10-07): EXTRA 任务「轮次完整性」通道 —— 判「本轮开始了没跑完」。
        # 与上面停摆通道天然互斥: 停摆 = 无开始标记(round_state='no_start'); 完整性 = 有开始
        #   无收尾(round_state='started_unfinished')。判别三元素见常量区 EXTRA_ROUND_INCOMPLETE。
        # 降噪: 同轮 log_anomaly 已命中(✗/⚠ 更具体的真故障信号) → M1 不重复报(双响抑制)。
        # 恢复: 下一轮成功收尾 ⇒ round_state='completed' ⇒ 本 key 未 seen ⇒ 主恢复循环自动发恢复邮件。
        for _es in stats:
            _et = _es.get("task")
            if _et not in EXTRA_ROUND_INCOMPLETE:
                continue
            if _es.get("round_state") != "started_unfinished":
                continue
            # 同轮已有 log_anomaly(✗/⚠ 关键词命中): 更具体信号优先, M1 不报(降噪, 防双响)
            if _es.get("log_anomaly"):
                continue
            _erst = _es.get("round_start_ts") or ""
            if not _erst:
                continue
            try:
                _erst_dt = datetime.strptime(_erst, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            _eage = NOW - _erst_dt
            _ustate = _es.get("unit_active_state")
            if _ustate:
                # unit 状态可读: 仍在跑(慢跑, 宽容) 或 未超宽限 → 不报
                if _ustate in ("active", "activating", "reloading") or _eage <= ROUND_INCOMPLETE_GRACE:
                    continue
            else:
                # 读不到 unit 状态(非 Linux / unit 不存在): 退化为纯 age 判据(更大阈值防误报)
                if _eage <= EXTRA_ROUND_INCOMPLETE[_et]:
                    continue
            _ri_key = f"{_et}|round_incomplete"
            seen_keys_this_run.add(_ri_key)
            _ex_ri = alert_state.get(_ri_key)
            _le = _es.get("unit_last_exit")
            _le_txt = f"unit last_exit={_le}" if _le is not None else "unit last_exit=未知"
            if _ex_ri is None or _ex_ri.get("status") != "active":
                alerts.append(
                    f"SEVERE: {_et} 轮次未正常收尾(开始 {_erst}, 无完成/失败标记, "
                    f"疑被 systemd 超时杀/FAIL; {_le_txt})"
                )
                alert_state[_ri_key] = {
                    "status": "active",
                    "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                    "keyword": "round_incomplete",
                    "line_sample": f"round_start_ts={_erst} unit_active_state={_ustate} {_le_txt}",
                    "message": alerts[-1],
                    "requires_action": True,
                }
            else:
                _ex_ri["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                _active_escalate(_ex_ri, _ri_key, f"{_et} 轮次未收尾告警")
    except Exception as e:
        print(f"[warn] 解析 schedule_stats.json 失败: {e}", file=sys.stderr)

# ── #309 W3 新通道①: systemd `unit_exit!=0`(覆盖 46 unit, 含 3 自监控) ──
# **systemd 真值失败的唯一权威通道**(2026-10-25 P2-3/P2-4): 46 unit 全走这里, 无论
# stats 是否已合并同一 code、无论是否自监控/日志无行。既有 last_exit 通道遇到
# exit_source∈{systemd,ledger,ledger-stale} 且 unit_exit!=0 的行会显式跳过(见上方),
# 同一故障因此只有一跳(旧行为: stats 刷新失败时本通道报一次, 下轮 stats 恢复后
# exit 通道用 {task}|exit!=0|{code} 再报一次)。
# 注意 Result=not-found(unit 不存在)code=None, 不在此报(由 registry/漂移巡检负责)。
_unit_stats_by_task = {s.get("task"): s for s in stats if isinstance(s, dict)}
# #309 P1b(2026-10-25): live 实测失败清单, 传给结论层做可见性兜底 —— 即使同码告警
# 已被 key 去重(不发邮件), 结论行也必须写明「live 实测有失败」, 不许打 OK。
UNIT_FAILURES = []
UNIT_PENDING = []
if SYSTEMD_TRUTH_ON:
    for _ev in _unit_alert_events(UNIT_REGISTRY, UNIT_STATES, _unit_stats_by_task, NOW):
        _ux_key = _ev["key"]
        if _ev.get("kind") == "exit":
            if _ev.get("task") in MONITOR_ACK_TASKS:
                _ack_ev = monitor_ack_evidence(
                    now=NOW, unit_state=(UNIT_STATES or {}).get(MONITOR_ACK_UNIT) or {})
                _ack_dec = monitor_ack_decision(_ack_ev, NOW)
                if _ack_dec["action"] == "pending":
                    # 客户端超时但服务端已收且数据仍新鲜(或预算内尚未对账): 不建故障事件、
                    # 不发信。仍登记 seen_keys(防恢复环把本轮「没告警」误判成恢复),
                    # 并把证据写进结论行 —— pending 不等于静默。
                    seen_keys_this_run.add(_ux_key)
                    UNIT_PENDING.append({
                        "task": _ev.get("task"), "unit": _ev.get("unit"),
                        "code": _ev.get("code"), "source": _ev.get("source"),
                        "reason": _ack_dec["reason"], "detail": _ack_dec["detail"],
                    })
                    print(f"[{NOW.strftime('%Y-%m-%d %H:%M:%S')}] [pending-ack] "
                          f"{_ev.get('task')} unit_exit={_ev.get('code')} 暂不首报: "
                          f"{_ack_dec['detail']}")
                    continue
            UNIT_FAILURES.append({
                "task": _ev.get("task"), "unit": _ev.get("unit"),
                "code": _ev.get("code"), "source": _ev.get("source"),
            })
        seen_keys_this_run.add(_ux_key)
        _ex_ux = alert_state.get(_ux_key)
        if _ex_ux is None or _ex_ux.get("status") != "active":
            alerts.append(_ev["msg"])
            alert_state[_ux_key] = {
                "status": "active",
                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "keyword": _ev.get("keyword"),
                "line_sample": _ev.get("line_sample"),
                "source_run": _ev.get("source_run"),
                "message": alerts[-1],
                "requires_action": True,
            }
        else:
            _ex_ux["source_run"] = _ev.get("source_run")
            _active_escalate(_ex_ux, _ux_key, _ev.get("escalate_label") or _ev["task"])

# A1 进行中超时检测（2026-08-14 告警优化）: 任务卡死/异常慢(未完成)检测。
# 背景: 原 dur 检查只查"已完成"任务(last_duration_sec 非 null), 任务进行中超时
#   (未完成, dur=null)完全不检查 -> 8-14 update_all 17:50 卡死 54min+ 无超时告警;
#   同时 dur=null 时 key 未 seen, 恢复检测循环误判"异常已消失"发恢复邮件。
# 规则: 对每个进行中任务(dur=null + exit=null, 已收集 in_progress_tasks), 取今日
#   最近一次已到计划时点 sch, 若 last_run >= sch(任务确在该时点启动) 且
#   NOW > sch + 耗时阈值 + 缓冲 -> 超时告警。缓冲(IN_PROGRESS_BUFFER)防正常偏慢误报
#   (update_all +30min / backfill +15min; 阈值已重标 update_all=4200s/backfill=4500s,
#   对齐近9交易日实测 max, 2026-08-14 修复 A1 误报正常日)。
# 超时 key 进 seen_keys_this_run(防误恢复), 已 active 则 suppress 不重发。
IN_PROGRESS_BUFFER = {
    "update_all": 30,          # 计划17:50 +135min阈值(8100s,#82 C6 摘出 turnover 后) +30min缓冲 = 21:35 未完成才告警
                               # (原 18:40 早于正常完成 18:50 误报, reviewer FAIL 2026-08-14)
    "backfill_evening": 15,    # +75min阈值(4500s) +15min = 90min 窗口
    "intraday_snapshot": 10,
    "us_stock_morning": 10,
}
_task_sched_map = {t["task"]: schedules_for_today(t) for t in TASKS}
_stats_by_task = {s.get("task"): s for s in stats if isinstance(s, dict)}
for _ip_task in sorted(in_progress_tasks):
    _ip_scheds = _task_sched_map.get(_ip_task, [])
    _ip_dur_thresh = DUR_THRESHOLDS[_ip_task]
    _ip_buffer = IN_PROGRESS_BUFFER.get(_ip_task, 0)
    # 今日最近一次已到计划时点(<= NOW)
    _sch_dts = []
    for _h in _ip_scheds:
        _st = today_schedule(_h)
        if _st <= NOW:
            _sch_dts.append(_st)
    if not _sch_dts:
        continue
    _latest_sch = max(_sch_dts)
    _ip_stats = _stats_by_task.get(_ip_task, {})
    _ip_lr = _ip_stats.get("last_run") or ""
    _ip_started_at_sch = False
    if _ip_lr:
        try:
            _ip_lr_dt = datetime.strptime(_ip_lr, "%Y-%m-%d %H:%M")
            if _ip_lr_dt >= _latest_sch:
                _ip_started_at_sch = True
        except ValueError:
            pass
    if not _ip_started_at_sch:
        continue
    _timeout_at = _latest_sch + timedelta(seconds=_ip_dur_thresh) + timedelta(minutes=_ip_buffer)
    if NOW <= _timeout_at:
        continue
    _run_min = int((NOW - _latest_sch).total_seconds() // 60)
    _ip_key = f"{_ip_task}|in_progress_timeout"
    seen_keys_this_run.add(_ip_key)
    _ex_ip = alert_state.get(_ip_key)
    # #123 R2(2026-10-01): 与耗时通道(L699)合并去重——同一 (task,last_run) 已由另一通道发过
    # 告警(merge key active)则本通道归入已发, 不双发; 先发通道独占后写 merge mark。
    # 反例: 同实例合并后首条仍必响(先发通道发出), 新 last_run 独立再响。判定函数
    # scripts/alert_denoise_rules.py:r2_merge_already_sent / r2_merge_mark。
    if adr.r2_merge_already_sent(alert_state, _ip_task, _ip_lr):
        print(f"[r2-merge-suppress] {_ip_task} 进行中超时: "
              f"同 last_run<{_ip_lr}> 已由超时/耗时另一通道发出, 合并去重")
    elif _ex_ip is None or _ex_ip.get("status") != "active":
        alerts.append(
            f"SEVERE: {_ip_task} 超时未完成 已运行{_run_min}min "
            f"(计划<{_latest_sch.strftime('%H:%M')}> + 阈值{_ip_dur_thresh}s + 缓冲{_ip_buffer}min"
            f"=<{_timeout_at.strftime('%H:%M')}> 仍未完成, 疑似卡死/异常慢) last_run<{_ip_lr}>"
        )
        alert_state[_ip_key] = {
            "status": "active",
            "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
            "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
            "keyword": "in_progress_timeout",
            "line_sample": f"run={_run_min}min last_run={_ip_lr}",
            "message": alerts[-1],
            "requires_action": True,
        }
        adr.r2_merge_mark(alert_state, _ip_task, _ip_lr, NOW)
    else:
        _active_escalate(_ex_ip, _ip_key, f"{_ip_task} 进行中超时")

# 5) launchctl 加载检查（2026-07-20 补缺口，方案D）
#    11个 com.trade label（9监控任务 + self-heal，不含 schedule-monitor 自己防递归）。
#    未加载（plist 手动 unload / bootstrap 失败 / 系统重启后未恢复）= launchd 层挂了，
#    下游 schedule_stats/漏跑检查/退出检查全失效（任务根本不会跑），靠 launchctl print 探测。
#    复用 self_heal.sh L73 launchctl_state 逻辑：returncode!=0 或无 `state = ` 行 = 未加载。
#    调用失败（timeout/异常）保守视为未加载（告警），避免 launchctl 故障漏报。
#    alert_state 去重（与 exit!=0 / log_anomaly 路径对称）：
#      key=`{label}|not_loaded`，首次发 SEVERE + 写 state active + seen_keys_this_run 标记，
#      已 active = suppress 不重发，恢复（seen 但 not_loaded 消失）发恢复邮件。
#    插入位置选在恢复检测(L476)之前：alert_state 修改需在 L509 save 之前完成，
#    seen_keys_this_run 标记需在 L476 恢复检测之前完成（否则 launchctl key 未 seen 被误报恢复）。
LAUNCHCTL_LABELS = [
    "com.trade.update-all",
    "com.trade.backfill-evening",
    "com.trade.intraday-snapshot",
    "com.trade.futures-backfill",
    "com.trade.lhb-backfill",
    "com.trade.rzhb-backfill",
    "com.trade.us-stock-morning",
    "com.trade.etf-national-team",
    "com.trade.lab-auto",
    "com.trade.turnover-backfill",
    "com.trade.self-heal",
    # 不含 com.trade.schedule-monitor 自己（防递归，靠 heartbeat 兜底）
]

# 被 exit!=0 通道覆盖的 label 集合（单一事实源：由已加载的 schedule_stats stats 推导，
# task -> label 映射规则 `com.trade.{task 下划线转连字符}` 与 gen_schedule_stats LABEL_MAP 一致）。
# 这些 label 的 failed 状态由 exit!=0 通道（schedule_stats.json last_exit）登记，
# launchctl failed 分支 skip 防双登记。不在该集合的 label（如 com.trade.self-heal：
# 自身不在 gen_schedule_stats TASKS，exit!=0 通道读不到它）failed 时必须降级告警
# 保留发现能力，否则自愈机制失效完全静默（2026-09-19 review 阻断项）。
# ⚠️ 该集合为空（stats 刷新失败/无数据）= 保守降级：所有 failed 都走降级告警（宁可多告警不漏报）。
_schedule_stats_labels = {
    "com.trade." + s.get("task", "").replace("_", "-")
    for s in stats if s.get("task")
}


def launchctl_loaded(label):
    """检查任务是否已加载（macOS launchctl print / Linux systemctl is-active）。
    返回三态字符串：
      'loaded'      = 已加载且正常（active/inactive 均算，unit 已注册）
      'failed'      = 已加载但运行失败（systemd is-active 返回 failed）——不是未加载！
      'not_loaded'  = 未加载（unit 不存在 / launchctl 探测不到 / 调用失败保守处理）
    语义修正(2026-09-19): 原实现把 failed 与不存在一律归「未加载」，
    与 exit!=0 通道（schedule_stats.json last_exit）对同一现象双登记制造噪音。
    现改为 failed 单独成态：failed=unit 存在但运行失败，运行失败信息由
    exit!=0 通道登记，launchctl 通道只负责真未加载（unit 不存在/未注册）。

    ⚠️ 陷阱提示(2026-10-05 #190，与 #160 P0 同族): 本函数判的是「unit 是否已加载」，
    不是「是否在跑」。云上 trade-*.service 多为 Type=oneshot(RemainAfterExit=no)，
    运行中 ActiveState=activating，`is-active` 输出 'activating' 且 **rc=3(与 inactive 同码)**。
    切勿照本函数/注释推导「is-active rc=0 即在跑」——那是死判据；判「在跑」请照
    self_heal.sh:111(解析 stdout，activating 视为 running)或 check_r2_consistency.sh:91
    (`systemctl show -p ActiveState --value` ∈ {active, activating})。
    """
    if shutil.which("systemctl"):
        # Linux: systemd unit 名 = launchd label 把 com.trade. 前缀映射成 trade-（云上实际 unit 名）
        unit = label.replace("com.trade.", "trade-", 1) + ".service"
        try:
            r = subprocess.run(
                ["systemctl", "is-active", unit],
                capture_output=True, text=True, timeout=10,
            )
        except Exception:
            return "not_loaded"  # 调用失败保守视为未加载（告警）
        st = (r.stdout or "").strip()
        # ⚠️ oneshot 陷阱(2026-10-05 #190，与 #160 P0 同源) —— 旧的「0=active(在跑)」注释是错的，勿照抄：
        #   `is-active` 的「在跑」只对 Type=simple 等长驻服务成立(rc=0 ⇔ ActiveState=active)；
        #   云上 trade-*.service 多为 Type=oneshot(RemainAfterExit=no)，**运行中 ActiveState=activating，
        #   is-active 输出 'activating' 且 rc=3(与 inactive 同码)** —— 拿「rc==0 判在跑」在生产恒不成立(死判据)。
        #   故本函数语义刻意定为「unit 是否已加载」(非「是否在跑」)：rc=0(active) / rc=3(inactive 或
        #   activating 或 stdout='failed')均 = 已加载，仅 unit 不存在(rc=4) = not_loaded。
        #   切勿改成 `is-active --quiet`(丢 stdout 会把 failed 吞成 loaded)。判「在跑」照 self_heal.sh:111
        #   或 check_r2_consistency.sh:91(ActiveState ∈ {active, activating})，勿从本函数推导。
        if st == "failed":
            return "failed"
        return "loaded" if r.returncode in (0, 3) else "not_loaded"
    # macOS: launchctl print
    try:
        r = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return "not_loaded"  # 调用失败保守视为未加载（告警）
    if r.returncode != 0:
        return "not_loaded"
    return "loaded" if re.search(r"^\s*state = .+$", r.stdout, re.MULTILINE) else "not_loaded"


def not_loaded_help(label):
    """未加载告警的「探测描述 + 恢复命令」文案(按平台, 与 launchctl_loaded 同映射)。
    云上 Linux systemd 不存在 launchctl, 恢复建议须给 systemctl restart <unit>.service;
    macOS 保持 launchctl bootstrap ~/Library/LaunchAgents/<label>.plist。
    """
    if shutil.which("systemctl"):
        unit = label.replace("com.trade.", "trade-", 1) + ".service"
        return (f"systemctl is-active {unit} 未加载", f"systemctl restart {unit}")
    return (f"launchctl print gui/{os.getuid()}/{label} 未加载",
            f"launchctl bootstrap ~/Library/LaunchAgents/{label}.plist")


for _label in LAUNCHCTL_LABELS:
    _lstate = launchctl_loaded(_label)
    if _lstate == "loaded":
        continue  # 已加载，不 add seen（让恢复检测处理 active/pending->recovered）
    if _lstate == "failed":
        # 2026-09-19 语义修正 第一层: failed=已加载但运行失败, 不是"未加载"。
        # P2-4(2026-10-25): systemd 真值通道覆盖全部 46 unit(含 self-heal 等自监控),
        # 且本轮真读到非 0 退出码 ⇒ 由它唯一登记, 本通道(两条分支)都不再二次登记。
        # 旧行为: self_heal failed 同轮两条(unit_exit!=0 + {label}|failed);且本 defer
        # 早先误放进 stats 分支里, 对不在 stats 的自监控 label 完全无效。
        _ftask = _label[len("com.trade."):].replace("-", "_")
        _funit = _label.replace("com.trade.", "trade-", 1)
        if not _funit.endswith(".service"):
            _funit += ".service"
        _fucode = ((UNIT_STATES or {}).get(_funit) or {}).get("code")
        # P2(2026-10-25) defer 判据必须与实际登记条件一致: 旧代码只看 live 码非 0,
        # 但 unit 通道在 live=ledger-stale、或该 unit 不在 43 行注册表时**不会登记**
        # ⇒ 两边都让位 = 双静默。这里改用 unit 通道同一判据(含 stats 兜底)。
        _fstats = _unit_stats_by_task.get(_ftask)
        if _unit_channel_will_register(
                _funit, UNIT_STATES, SYSTEMD_TRUTH_ON, UNIT_REGISTRY_UNITS,
                _fstats, NOW):
            # 日志里的码要与真实登记的 key 一致(可能是 stats 兜底的码, 不是 live 码)
            _fcode_show = (_fucode if _fucode not in (None, 0)
                           else (_fstats or {}).get("unit_exit"))
            print(f"[skip] {_label} systemd failed, unit 真值通道已登记 "
                  f"{_ftask}|unit_exit!=0|{_fcode_show}, 不重复")
            continue
        if _label in _schedule_stats_labels:
            # 被 exit!=0 通道覆盖的 label: 运行失败信息由 exit!=0 通道登记并去重。
            # #309 W3 新通道③(杀机制 C): 只有 exit 通道**真的登记了非 0/非未知**才允许 skip;
            # 若 stats 仍显示 0/None(刷新失败/日志无码), 旧逻辑会把它转交给瞎掉的通道 →
            # 假 OK。这里兜底直接 SEVERE(通道失效本身就是要报的故障)。
            # P2(2026-10-25): `_fcovered` 必须看新鲜度 —— 24h 前的旧非 0 码会被 exit
            # 通道 stale 降级(不发), 旧判据却当它「已覆盖」⇒ 双静默。改用同一判据。
            _fsrow = _unit_stats_by_task.get(_ftask) or {}
            _fcovered = _stats_failure_covered(_fsrow, NOW)
            if _fcovered:
                # 不 add seen: 若此前 not_loaded 已 active, 由恢复检测按未 seen 判
                # "未加载已消失"(语义正确: 转为运行失败由 exit!=0 通道接管)。
                print(f"[skip] {_label} systemd is-active=failed(已加载但运行失败), "
                      f"exit 通道已登记非 0/非未知, 不重复 not_loaded")
                continue
            _ff_key = f"{_label}|failed_no_exit"
            seen_keys_this_run.add(_ff_key)
            _ex_ff = alert_state.get(_ff_key)
            _ff_msg = (f"SEVERE: {_ftask.replace('_', '-')} systemd failed 但 exit 通道"
                       f"显示 0/未知（通道失效, last_exit={_fsrow.get('last_exit')!r}, "
                       f"unit_exit={_fsrow.get('unit_exit')!r}）")
            if _ex_ff is None or _ex_ff.get("status") != "active":
                alerts.append(_ff_msg)
                alert_state[_ff_key] = {
                    "status": "active",
                    "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                    "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                    "keyword": "failed_no_exit",
                    "line_sample": _ff_msg[:200],
                    "message": alerts[-1],
                    "requires_action": True,
                }
            else:
                _ex_ff["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                _active_escalate(_ex_ff, _ff_key, f"{_ftask} systemd failed(通道失效)")
            print(f"[failed-no-exit] {_ftask} systemd failed 但 exit 通道 0/未知, 已直发 SEVERE")
            continue
        # ⚠️ 语义修正 第二层(2026-09-19 review 阻断项): self-heal 等不在 gen_schedule_stats
        # TASKS 的 label, exit!=0 通道读不到, 上面 continue 会让 failed 状态彻底静默
        # (自愈机制失效无人知晓)。此处降级为本通道登记: 首次发 SEVERE + 写 state active,
        # 已 active = suppress 不重发(去重), 恢复(本 label 才出现/不再 failed)时由恢复检测
        # 按下条规则发恢复邮件即可(需 add seen 防误报恢复)。
        # severity=SEVERE 直接发: self-heal 是自愈机制本体, 它 failed 无下游可救, 必须直达人。
        _failed_key = f"{_label}|failed"
        seen_keys_this_run.add(_failed_key)
        _existing_failed = alert_state.get(_failed_key)
        if _existing_failed is None or _existing_failed.get("status") == "recovered":
            alerts.append(
                f"SEVERE: {_label} systemd is-active=failed(运行失败) 且不在 schedule_stats "
                f"TASKS(exit!=0 通道读不到), 自愈机制失效已无下游接管, 需人工处理"
            )
            alert_state[_failed_key] = {
                "status": "active",
                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "keyword": "failed",
                "line_sample": _label,
                "message": alerts[-1],
                "requires_action": True,
            }
            print(f"[self-heal failed] {_label} 运行失败且无 exit!=0 通道覆盖, 首次发 SEVERE")
        else:
            # 已 active = 抑制不重发, 满 24h 强制升级提醒一次
            _active_escalate(_existing_failed, _failed_key,
                             f"{_label} systemd is-active=failed(无 exit!=0 覆盖)")
        continue
    dedup_key = f"{_label}|not_loaded"
    seen_keys_this_run.add(dedup_key)
    _existing = alert_state.get(dedup_key)
    # 通知分级(2026-08-10): not_loaded 可被 self_heal.sh 自动恢复, 连续N次才通知
    if _existing is None or _existing.get("status") == "recovered":
        alert_state[dedup_key] = {
            "status": "pending",
            "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
            "last_alerted": None,
            "consecutive_count": 1,
            "keyword": "not_loaded",
            "line_sample": not_loaded_help(_label)[0],
            "tier": "self_heal",
        }
        print(f"[self_heal pending] {_label} 未加载(自愈类), 连续1/{SELF_HEAL_THRESHOLD}, 暂不通知")
    elif _existing.get("status") == "pending":
        _nl_count = _existing.get("consecutive_count", 0) + 1
        if _nl_count >= SELF_HEAL_THRESHOLD:
            _detect_desc, _recover_cmd = not_loaded_help(_label)
            alerts.append(
                f"SEVERE: {_label} 未加载，需 {_recover_cmd} 恢复"
            )
            _existing["status"] = "active"
            _existing["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
            _existing["consecutive_count"] = _nl_count
            print(f"[self_heal escalated] {_label} 连续{_nl_count}次未加载, 发送告警")
        else:
            _existing["consecutive_count"] = _nl_count
            print(f"[self_heal pending] {_label} 连续{_nl_count}/{SELF_HEAL_THRESHOLD}次未加载, 暂不通知")
    elif _existing.get("status") == "active":
        # 已 active = 抑制不重发, 满 24h 强制升级提醒一次
        _active_escalate(_existing, dedup_key, f"{_label} 未加载")

# ── C3 staticdata 备份心跳新鲜度检查(2026-09-25 审查整改) ──
# 背景: staticdata 灾备第2层备份已拆异步(scripts/staticdata_backup_async.sh), 若异步任务
# 停摆(触发失败/脚本崩/锁死)将无声无息 → 用其心跳状态文件做新鲜度兜底告警。
# 阈值依据(C-3 实测): staticdata 仓库最近 30 天最大 commit 间隔 = 1 天
#   → 阈值 = max(24h × 1.5, 36h) = 36h。超过 36h 无 ok/skip_oversize 完成 = 备份停摆。
# 状态文件不存在 → 不告警(优雅跳过, 防上线即假 SEVERE): 仓库缺失另有独立降级 notify
#   (async 脚本 C-5, --alert-issue 镜像 latest.md), 此处对缺失状态不发 SEVERE。
# result=="fail" / "skip_oversize" 本身已有各自 notify(脚本内 --severe), 不重复告警:
#   本检查只看「最近一次 ok/skip_oversize 完成」的新鲜度, 不看 fail/running。
STATICDATA_HB_FILE = REPO / "data" / "staticdata_backup_heartbeat.json"
STATICDATA_HB_STALE = timedelta(hours=36)  # C-3 阈值 36h(见上注释)
if STATICDATA_HB_FILE.exists():
    try:
        with open(STATICDATA_HB_FILE, encoding="utf-8") as _f:
            _hb = json.load(_f)
        _hb_result = _hb.get("result")
        _hb_ts = _hb.get("ts")
        if _hb_result in ("ok", "skip_oversize") and _hb_ts:
            _hb_dt = datetime.strptime(_hb_ts, "%Y-%m-%d %H:%M:%S")
            _hb_age_h = int((NOW - _hb_dt).total_seconds() // 3600)
            if NOW - _hb_dt > STATICDATA_HB_STALE:
                _hb_key = "staticdata_backup_stale"
                seen_keys_this_run.add(_hb_key)  # 标记本次仍存在, 防误报恢复
                _hb_existing = alert_state.get(_hb_key)
                if _hb_existing is None or _hb_existing.get("status") != "active":
                    # 首次发现 或 恢复后再次出现 = 发 SEVERE + 写 state
                    alerts.append(
                        f"SEVERE: staticdata_backup staticdata 异步备份停摆 "
                        f"最近完成<{_hb_result}> 距今{_hb_age_h}h "
                        f"(>{int(STATICDATA_HB_STALE.total_seconds()//3600)}h 阈值) 备份时间<{_hb_ts}>"
                    )
                    alert_state[_hb_key] = {
                        "status": "active",
                        "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                        "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                        "keyword": f"hb_stale_{_hb_result}",
                        "line_sample": f"last_ok={_hb_ts}",
                        "message": alerts[-1],
                        "requires_action": True,
                    }
                else:
                    # 已 active = 抑制不重发, 满 24h 强制升级提醒一次(备份停摆是停摆级:
                    # 报告 §5 盲区 6 实证 36h 延迟, 绝不允许永久静音)
                    _active_escalate(_hb_existing, _hb_key,
                                     "staticdata_backup 异步备份停摆")
    except (ValueError, TypeError, KeyError) as _e:
        # 心跳格式异常/解析失败: 按无有效状态处理, 不告警(防上线即假 SEVERE, 盲区写入注释)。
        print(f"[warn] staticdata 备份心跳解析失败(按无有效状态跳过): {_e}", file=sys.stderr)
else:
    # 状态文件不存在 → 不告警(盲区: 仓库缺失/首跑前无法判断停摆; 由 async 脚本 C-5 降级 notify 覆盖)
    print("[info] staticdata 备份心跳文件不存在, 跳过停摆检查(仓库缺失/首跑前, C-5 降级 notify 覆盖)")

# ===== 维度⑩ 主机资源（磁盘/inode/内存/swap）阈值检查（#164, 2026-10-05）=====
# 背景（云上健康巡检 D1 P1-1）：原 9 维度全部面向任务执行面（漏跑/退出/耗时/加载/产物时效
#   /R2/飞书），无一条覆盖"主机资源"。2026-09-30 云上磁盘涨到 92% 全靠人眼发现——磁盘写满会
#   先让任务失败、DB 报错、告警邮件自身都发不出去（日志/产物写不了），是最该"最先知道"的一类。
# 阈值（warn/severe = 85%/90%，四指标同款）：
#   为何不采用 D1 报告建议的「warn 85 / severe 95 + inode≥90 + 内存<500M 或 swap>80%」——
#   ① severe 定 95 太晚: 09-30 那次涨到 92% 全程静默(报告本身就是在说"靠人眼才发现")，95 线
#      整场事故都不会响; 90% 留 ~5-10%(云上 61.8G 盘 = 3-6G)处置余量, 且内存/swap 的 90%
#      已逼近 OOM/换页枯竭。② 四指标同款一对数(而非四套口径)更可预期, 免"哪个指标哪条线"记错。
#   ③ 内存改用"可用量口径"(MemAvailable)而非绝对 <500M: 与磁盘同为单位无关的百分比,
#      阈值语义统一; 且 500M 对 3.7G 与 16G 的机器危险程度完全不同(百分比才能跨机型)。
#   ④ swap 阈值由 80% 提到 85/90 同款: 统一口径; swap 到 80% 时内核 I/O 早已抖动, 提前无益。
#   ① 磁盘 used%（df 口径 used/(used+bavail)，向上取整与 GNU df 显示一致）：85/90 —— 写满即全线瘫。
#   ② inode used%（(f_files-f_ffree)/f_files，df -i 口径，同样向上取整）：85/90 —— inode 耗尽
#      与磁盘写满同效，但"用量"看不见（大量小文件：日志/JSON/WAL/manifest）。同一根因
#      （fs 满）的独立判别维度，不可省。① ② 用 df 显示值（含 ceil）判定，操作者 df 复核能对上；
#      ③ ④ 无 df 对应物（free 只给近似值），用原始值判定不取整。
#   ③ 内存 used%（available 口径 = 100*(1-MemAvailable/MemTotal)）：85/90 —— 用内核"可用量"
#      估计而非含 page cache 的 used%（后者虚高必误报）；>=90% = OOM 风险，任务被 kill。
#   ④ swap used%（仅 SwapTotal>0 时）：85/90 —— swap 耗尽 = 内存压力已到极限的强信号。
# 分级（复用本脚本既有分级，不新造告警通道）：
#   >=severe -> 追加到 alerts（本轮 SEVERE 邮件，即时）+ 写 alert_state 去重；
#   >=warn   -> notify.py --tier warning（入 notify 的 30min 聚合缓冲，尾部 --flush-warnings 批发）
#               + --dedup-key/6h 窗口，防每 15min 一轮轰炸。
# 恢复：本块在主恢复循环（下方 L1227 起）之前运行，key 前缀 host_resource 不在任何 skip 清单中
#   -> 指标回落（未 seen）时由主循环统一发恢复邮件（同 staticdata 心跳块的模式，不另写 inline）。
RESOURCE_WARN_PCT = 85.0
RESOURCE_SEVERE_PCT = 90.0
# 2026-11-30 体检 P3-4: 75% 预清理线。85/90 才发声时已偏晚(09-30 到 92% 全靠人眼);
# 磁盘 used% >=75 先做**可逆**的旧日志轮转(14 天未写的 *.log → .log.gz, 内容不丢可 gunzip),
# 给 85% 预警线腾缓冲。只在云上 Linux 执行(mac 开发机 statvfs 口径不可比, 且本机不跑生产定时)。
DISK_PRECLEAN_PCT = 75.0
_disk_preclean_done = False


def _disk_preclean():
    """磁盘 >=75% 时轮转旧日志(只压缩不删除; 失败只记录, 不影响本轮其它检查)。"""
    global _disk_preclean_done
    if _disk_preclean_done:
        return
    _disk_preclean_done = True
    if not sys.platform.startswith("linux"):
        return
    _script = REPO / "scripts" / "log_rotate_precheck.py"
    if not _script.exists():
        print("[warn] log_rotate_precheck.py 缺失, 跳过 75% 预清理", file=sys.stderr)
        return
    try:
        _p = subprocess.run([sys.executable, str(_script), "--log-dir", str(LOG_DIR)],
                            capture_output=True, text=True, timeout=180, check=False)
        print(f"[disk-preclean] rc={_p.returncode} {(_p.stdout or '').strip()[:300]}")
    except Exception as _e:  # noqa: BLE001  预清理失败不阻断资源告警
        print(f"[warn] disk-preclean 失败: {_e}", file=sys.stderr)


def _df_pct_ceil(_pct):
    """向上取整到整数百分比（GNU df 显示口径）；_pct 为 None 时透传 None。"""
    if _pct is None:
        return None
    _i = int(_pct)
    return float(_i + 1 if _pct > _i else _i)


def _df_used_pct(_path):
    """POSIX statvfs 算磁盘 used%，与 GNU df 显示一致（含向上取整）。失败 -> None（不告警）。

    用 used/(used+bavail) 是 df 的口径（avail = 非 root 可用块，排除保留块）。
    ⚠️ GNU df 显示百分比时向上取整（ceil），故此处同样 ceil——否则会出现
    "df 显示 85% 而监控算 84%（不告警）"的观感不一致（云上 2026-10-05 实测正是此边界:
    raw 84.01% / df 85%；改 ceil 后云上机检 df 85% == 本实现 85.0%，Linux 已逐位对齐）。
    ⚠️ macOS(开发机)例外: APFS 下 df 报"容器级"容量(含同容器其他卷空闲)与 statvfs 的
    "卷级"口径不同(实测 df -P / =14% vs 本实现 83%)，该对齐只对生产 Linux 成立。
    """
    try:
        _st = os.statvfs(_path)
    except Exception:
        return None
    _used = _st.f_blocks - _st.f_bfree
    _denom = _used + _st.f_bavail
    # 向上取整对齐 df 显示（_df_pct_ceil）；denom<=0 异常 -> None
    return _df_pct_ceil(100.0 * _used / _denom) if _denom > 0 else None


def _inode_used_pct(_path):
    """statvfs inode used%（df -i 口径，含向上取整）。无 inode（f_files<=0）/失败 -> None。"""
    try:
        _st = os.statvfs(_path)
    except Exception:
        return None
    if _st.f_files <= 0:
        return None
    return _df_pct_ceil(100.0 * (_st.f_files - _st.f_ffree) / _st.f_files)


def _mem_used_pct():
    """内存 available 口径 used%。Linux /proc/meminfo；macOS vm_stat+sysctl。失败 -> None。"""
    try:
        if sys.platform.startswith("linux"):
            _v = {}
            with open("/proc/meminfo", encoding="utf-8") as _f:
                for _l in _f:
                    _k, _, _val = _l.partition(":")
                    _v[_k.strip()] = _val.strip()
            _tot = float(_v.get("MemTotal", "0").split()[0])
            _avail = float(_v.get("MemAvailable", "0").split()[0])
            return 100.0 * (1.0 - _avail / _tot) if _tot > 0 and _avail > 0 else None
        if sys.platform == "darwin":
            _page = int(subprocess.run(["sysctl", "-n", "hw.pagesize"], capture_output=True,
                                       text=True, timeout=5).stdout.strip() or 4096)
            _tot = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                                      text=True, timeout=5).stdout.strip() or 0)
            _inact = _free = _spec = 0
            for _l in subprocess.run(["vm_stat"], capture_output=True, text=True,
                                     timeout=5).stdout.splitlines():
                _n = _l.split(":")[1].strip().rstrip(".") if ":" in _l else ""
                if _l.startswith("Pages free:"):
                    _free = int(_n)
                elif _l.startswith("Pages inactive:"):
                    _inact = int(_n)
                elif _l.startswith("Pages speculative:"):
                    _spec = int(_n)
            if _tot <= 0:
                return None
            _avail = (_free + _inact + _spec) * _page
            return 100.0 * (1.0 - _avail / _tot)
    except Exception:
        return None
    return None


def _swap_used_pct():
    """swap used%（仅 SwapTotal>0 时；非 Linux/失败 -> None）。"""
    try:
        if sys.platform.startswith("linux"):
            _v = {}
            with open("/proc/meminfo", encoding="utf-8") as _f:
                for _l in _f:
                    _k, _, _val = _l.partition(":")
                    _v[_k.strip()] = _val.strip()
            _tot = float(_v.get("SwapTotal", "0").split()[0])
            _free = float(_v.get("SwapFree", "0").split()[0])
            return 100.0 * (_tot - _free) / _tot if _tot > 0 else None
    except Exception:
        return None
    return None


def _check_resource(_label, _scope, _pct):
    """单指标阈值判定：>=severe 入 alerts（通过主恢复循环统一管恢复）；>=warn 入 notify 聚合。"""
    if _pct is None:
        return
    _key = f"host_resource|{_label}|{_scope}"
    if _pct >= RESOURCE_SEVERE_PCT:
        seen_keys_this_run.add(_key)
        _ex = alert_state.get(_key)
        if _ex is not None and _ex.get("status") == "active":
            _active_escalate(_ex, _key, f"{_key} 资源占用 {_pct:.1f}%")
        elif _recurrence_suppressed(_ex):
            _ex["status"] = "active"
            _ex["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
            adr.record_suppression(
                mechanism="recurrence", key=_key,
                reason="recovered 后 <6h 复现(同事件振荡)",
                source="schedule_monitor", repo=REPO,
                extra={"label": f"{_key} 资源占用 {_pct:.1f}%"})
            print(f"[recurrence-suppress] {_key} {_pct:.1f}% 已恢复旧 run 重放, 抑制不重发")
        else:
            alerts.append(
                f"SEVERE: {_label} 使用率 {_pct:.1f}% ({_scope}) "
                f"超严重线 {RESOURCE_SEVERE_PCT:.0f}% —— 主机资源告急"
            )
            alert_state[_key] = {
                "status": "active",
                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "keyword": f"{_label}_high",
                "line_sample": f"{_scope} {_pct:.1f}%",
                "message": alerts[-1],
                "requires_action": True,
            }
    elif _pct >= RESOURCE_WARN_PCT:
        _wkey = f"host_resource_warn_{_label}_{_scope}".replace("/", "_")
        try:
            subprocess.run(
                [
                    sys.executable, str(REPO / "scripts" / "notify.py"),
                    f"[资源预警] {_label} 使用率 {_pct:.1f}% ({_scope})",
                    f"{_label} 使用率 {_pct:.1f}% ({_scope}) 已达预警线 {RESOURCE_WARN_PCT:.0f}%"
                    f"(严重线 {RESOURCE_SEVERE_PCT:.0f}%); 未到严重级, 仅提示关注增长趋势。",
                    "--tier", "warning", "--dedup-key", _wkey, "--dedup-window", "21600",
                ],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except Exception as _e:
            print(f"[warn] {_key} warning 入队失败: {_e}", file=sys.stderr)
        print(f"[resource-warn] {_key} {_pct:.1f}% 达预警线(>= {RESOURCE_WARN_PCT:.0f}%)")


# 检查对象：仓库所在 fs + /（同 fs 去重，防同盘重复报）。REPO 在云上=L 盘根，
# 单独列 / 兜底"仓库迁走后根盘另满"的场景。
_res_targets = []
for _p in (str(REPO), "/"):
    try:
        _dev = os.stat(_p).st_dev
    except Exception:
        continue
    if _dev not in [_d for _d, _ in _res_targets]:
        _res_targets.append((_dev, _p))
for _dev, _p in _res_targets:
    _disk_pct = _df_used_pct(_p)
    if _disk_pct is not None and _disk_pct >= DISK_PRECLEAN_PCT:
        _disk_preclean()
    _check_resource("主机磁盘", _p, _disk_pct)
    _check_resource("主机inode", _p, _inode_used_pct(_p))
_check_resource("主机内存", "host", _mem_used_pct())
_check_resource("主机swap", "host", _swap_used_pct())

# ── #196①(2026-10-05, F1 族「巡检/链路自身死亡」可见性统一): 云上 failed-unit 巡检 +
#   巡检者自身存活检查(check_failed_units.py)。位置刻意放"恢复检测循环之前"(同
#   launchctl_loaded 通道 L1106 注释要求): 让 _cfu_key 的 seen 标记先于恢复检测完成,
#   否则下一轮 key 未 seen 会被误判"异常已消失"误发恢复邮件。
#   除让「巡检发现异常」经脚本自身通道(notify --severe, dedup failed_units_patrol)发出外,
#   更关键的是——**巡检脚本自己跑不起来**(被删/异常/意外退出码)时, 本处直接把它变成
#   本轮主告警邮件里的一条 SEVERE, 让「巡检者死了」当场可见(#196② 核心:
#   不能「巡检者死了没人知」)。rc 映射(2026-10-22 审查差集 D11 同步新语义):
#   0=健康 / 1=巡检已处理(告警真发出或按设计静默, 仅记日志) / 4=发现异常但告警未送达
#   (独立 SEVERE 复核) / 3=非云上跳过 / 其他(含 FileNotFoundError/非0异常)→ 追加 SEVERE。
#   异常消失(脚本恢复可跑)→ 恢复检测循环自动发一条 [恢复](monitor 自身自愈值得一条通知,
#   与 r2_* 自愈类"静默恢复"口径不同, 故不复用其前缀)。
# #202 P3-b(2026-10-06): key 首段(task 名, 恢复循环 L1619 取 _key.split("|")[0] 展示)此前误用
# "cloud_unit_patrol"(那是另一个 monitor/云上 unit 漂移巡检的名字, 见 TASKS L183), 而本块实际监控对象
# = check_failed_units.py 自身存活 ⇒ 恢复邮件会显示错误的 task 名。改为实际被监控脚本名, 订正恢复文案。
# 行为逐位不变: key 仅是内部标识, 触发/去重/恢复判定逻辑一字未动(详见 #202 报告"同输入输出"段)。
_cfu_key = "check_failed_units|self|dead"
_cfu_delivery_key = "check_failed_units|delivery|down"
_cfu_dead = None
_cfu_undelivered = None
_cfu_failed = 0  # #309 W3: 结论行必须知道「巡检真发现了几个 failed」
_cfu_out = ""    # P2-5: 结论行展示真实 failed unit 名列表(解析自本轮巡检输出)
try:
    _cfu_refs = _quiet_core_unit_refs()
    _cfu_ref_args = ["--ops-unit-event-refs", json.dumps(_cfu_refs)] if _cfu_refs else []
    _r_cfu = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_failed_units.py"),
         "--repo", str(REPO), "--notify"] + _cfu_ref_args,
        capture_output=True, text=True, timeout=120, check=False,
    )
    _cfu_out = (_r_cfu.stdout or "").strip()
    _cfu_m = re.search(r"CHECK_FAILED_UNITS_FAIL\((\d+) 项\)", _cfu_out)
    if _cfu_m:
        _cfu_failed = int(_cfu_m.group(1))
    # #309 F2 P1 漏点 1(2026-10-26): 子进程自己发的 severe 也要计入本轮告警邮件数。
    # 机器标记 `NOTIFY_SENT=<n>`; 缺失 ⇒ _cfu_alert_mail_delta 返回 1(保守当可能发过)。
    _ALERT_MAIL_COUNTER["sent"] += _cfu_alert_mail_delta(_cfu_out)
    if _r_cfu.returncode == 0:
        print(f"[196] {_cfu_out.splitlines()[0] if _cfu_out else 'failed-unit 巡检 OK'}")
        # F1/F3(审查): 健康轮的恢复重试失败只在子进程 stderr; rc=0 也必须可见, 否则恢复静默死。
        _cfu_err = (_r_cfu.stderr or "").strip()
        if _cfu_err:
            print(f"[196][stderr] {_cfu_err[:300]}")
    elif _r_cfu.returncode == 1:
        # 2026-10-21 告警黑洞根因修: rc=1 只表示「巡检发现异常且已按契约处理」
        # (告警真发出 或 降噪设计性静默), **不得再自证「自身通道已发告警」**——
        # 旧文案把「全渠道失败/suppress」也说成已发, 是 7 天零告警无人知的根因之一。
        # 真实交付结果由 check_failed_units 的 --result-file 判定; 未送达 ⇒ rc=4 走下方独立复核。
        print(f"[196] 云上 unit 异常(巡检已处理: 告警发出或按设计静默, 交付结果见下轮 rc): {_cfu_out[:300]}")
    elif _r_cfu.returncode == 4:
        # 巡检发现异常但告警**未送达**(结构化 status ∉ {sent, digested}) ⇒ 独立故障维度, 不得被
        # 「巡检脚本还活着」掩盖: 追加 SEVERE 进本轮主告警邮件, 由 monitor 自己的通道复核送达。
        _cfu_undelivered = (f"云上 failed-unit 巡检发现异常但告警未送达(rc=4): "
                            f"{(_cfu_out + ' ' + (_r_cfu.stderr or '')).strip()[:240]}")
        print(f"[196] {_cfu_undelivered}")
    elif _r_cfu.returncode == 3:
        print(f"[196] failed-unit 巡检跳过(非云上环境): {_cfu_out[:200]}")
    else:
        _cfu_dead = (f"云上 failed-unit 巡检脚本自身异常 rc={_r_cfu.returncode}: "
                     f"{(_cfu_out + ' ' + (_r_cfu.stderr or '')).strip()[:200]}")
except Exception as _e:
    _cfu_dead = (f"云上 failed-unit 巡检脚本未能运行({type(_e).__name__}: {_e}) —— "
                 f"巡检者自身死亡, 需人工排查 scripts/check_failed_units.py")
    # #309 F2 P1: 子进程没跑起来 ⇒ 它发过没发过无从得知 ⇒ 按 1 保守计入(宁漏发状态说明)。
    _ALERT_MAIL_COUNTER["sent"] += 1


def _cfu_report(_key, _msg, _kw):
    """把一条 check_failed_units 故障登记进本轮 alerts/alert_state(带状态去重)。"""
    seen_keys_this_run.add(_key)
    _ex = alert_state.get(_key)
    if _ex is None or _ex.get("status") != "active":
        alerts.append(f"SEVERE: {_msg}")
        alert_state[_key] = {
            "status": "active",
            "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
            "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
            "keyword": _kw,
            "line_sample": _msg[:200],
            "message": alerts[-1],
            "requires_action": True,
        }
    else:
        _ex["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
        _active_escalate(_ex, _key, f"{_key} 持续异常")


if _cfu_dead:
    _cfu_report(_cfu_key, _cfu_dead, "巡检脚本自身异常")
if _cfu_undelivered:
    _cfu_report(_cfu_delivery_key, _cfu_undelivered, "巡检告警未送达")

# #123 R2(2026-10-01): merge key 24h 清理(防 alert_state 无界膨胀; merge key 不参与恢复)
adr.r2_merge_cleanup(alert_state, NOW)

# 2026-10-31 P2: 清理跨日一次性状态键(buffer / R5 日汇总桶 / 已清零 skip 计数键)。
# 这些键带当天日期, 过期后无任何读取点, 不清理只会无限堆积(云上实测 11+10+3 条滞留)。
_removed_stale = adr.stale_dated_state_cleanup(alert_state, NOW)
if _removed_stale:
    print(f"[stale-cleanup] 清理跨日一次性状态键 {len(_removed_stale)} 条: "
          f"{sorted(_removed_stale)}")

# 恢复检测: state 里 active 但本次未 seen = 异常已消失,发恢复邮件
# (gen_schedule_stats 每任务只记首个命中,故每 task 至多1个 active key)
# 漏跑 key(missed|...) 特殊处理: 不发恢复邮件(漏跑补跑不需通知, 任务补跑 stats
# 自更新), 跨日(日期<今天)静默清理(昨天漏跑 key 今天不检查了)。
# 同日窗口外未 seen 保持 active(任务可能真漏跑未补, 等 next day 跨日清理)。
for _key, _info in list(alert_state.items()):
    if _producer_owned(_key):
        continue  # unobserved by schedule is NOT recovered; producer owns truth
    # #123 R2/R5(2026-10-01): merge| 共享去重 key 与 r2_pipeline_congestion| 日汇总状态
    # 不是"异常告警", 不参与恢复检测(否则 merge key 未 seen 被误发恢复邮件)。
    if _key.startswith(adr.MERGE_PREFIX) or _key.startswith(adr.R2_CONGESTION_SUMMARY_KEY_PREFIX):
        continue
    # #245 批2 D5(2026-10-10): monitor_recovery|pending(6h 窗吞掉的恢复补列桶)不是
    # "异常告警", 不参与恢复检测——否则 pending 键未 seen 会被误判"异常已消失"翻转/误发。
    if _key.startswith("monitor_recovery|"):
        continue
    # #309 F2(2026-10-26): 结论「状态说明」摘要键不是异常告警, 不参与恢复检测 —— 否则它
    # 永远不在 seen_keys_this_run 里, 下一轮就被误判「异常已消失」翻 recovered 并发假恢复邮件。
    # 它的生命周期由 _maybe_send_conclusion_status_email 自己管(OK 轮置 recovered)。
    if _key == "notify|feishu_config_missing" or _key.startswith(CONCLUSION_STATUS_KEY_PREFIX):
        continue
    # #240 ③ 复审 F2(2026-10-09): dur 计数桶(|dur_buffer|)由 dur 块**内联自管复位**
    # (耗时回到阈值内 → recovered; 起止都在同一块), 不参与本恢复循环 —— 否则 dur=None 轮
    # (最新 run 进行中)进不了 dur 块、不登记 seen, pending 桶被此处静默翻 recovered、计数从头
    # 再来, 致 D∈[900,1800) 的 run 结构性凑不出「相邻 2 run 各超阈」而完全静默(旧行为会报)。
    # 注: 真告警 key `{task}|dur>{thresh}s` 不受影响, 仍由本循环负责发 [恢复]。
    if adr.DUR_BUFFER_KEY_MARK in _key:
        continue
    # 通知分级(2026-08-10): pending(自愈类未通知) 未 seen = 静默恢复(不发恢复邮件)
    if _info.get("status") == "pending":
        # R2 inline 自管键(白名单精确判定) / 72h_ 有自己的恢复检测, 不在此处理。
        # 2026-10-31 P1: 不能用 startswith("r2_") —— 任务名本身以 r2_ 开头的普通告警键
        # (r2_consistency|...) 会被一并跳过, 服务恢复后永远 pending/active。
        if adr.is_r2_inline_managed_key(_key) or _key.startswith("72h_"):
            continue
        if _key not in seen_keys_this_run:
            _info["status"] = "recovered"
            _info["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
            print(f"[silent recovery] {_key} 自愈类异常已消失(未通知过)")
        continue
    if _info.get("status") != "active":
        continue
    if (_key == "overview_lag_3domain" or adr.is_r2_inline_managed_key(_key)
            or _key.startswith("72h_") or _key.startswith("feishu_")):
        # overview 时效滞后的去重+恢复由 overview 检查块内联处理
        # （该块在恢复检测循环之后运行，不能复用此循环，否则未 seen 被误报恢复）
        # R2 keys(r2_unreachable/r2_overview_lag/r2_intraday_lag)同理: R2检查块在
        # 恢复循环之后运行, 由 R2块内联处理恢复(C1修复: 否则每15min 2封邮件)
        # 2026-10-31 P1: 白名单精确判定(不再 startswith("r2_")) —— 见
        # adr.is_r2_inline_managed_key 注释: r2_consistency|exit!=0|1 这类「任务名以
        # r2_ 开头」的普通告警键此前被一并跳过, 服务恢复后不翻 recovered。
        # 72h_ keys 由 monitor_72h.sh 独立管理(自己的恢复检测循环 L689-705),
        # schedule_monitor 不检查 72h 条件(sw_version/S5/stale_alert), 不应对其做
        # 恢复检测 -- 否则 72h_ active key 不在 seen_keys_this_run 被误判"已恢复"
        # -> :15/:45 误恢复 + :10/:40 72h重报 = 振荡(2026-08-10 修复)
        # feishu_ keys(飞书配置缺失, 2026-08-17 三件套①)同理: 检查块在恢复循环之后运行,
        # 由块内 inline 处理恢复(防未 seen 被误判已恢复, 与 r2_ 同模式)
        continue
    # These identities come from systemd, never last_run/backup metadata.
    # Missing the old code (including a running/unknown unit) is not recovery.
    _core_unit = {"public_fund_daily": "trade-public-fund-daily.service",
                  "overfit_monitor": "trade-overfit-monitor.service"}.get(_key.split("|", 1)[0])
    if _core_unit and "|unit_exit!=0|" in _key and _key not in seen_keys_this_run:
        _truth = globals().get("UNIT_STATES", {}).get(_core_unit) or {}
        _inv = _truth.get("invocation_id")
        if not (_truth.get("source") == "systemd" and type(_truth.get("code")) is int
                and _truth["code"] == 0 and _truth.get("active_state") == "inactive"
                and isinstance(_inv, str)
                and re.fullmatch(r"[0-9a-fA-F]{32}", _inv)
                and _info.get("source_run") and _inv != _info["source_run"]):
            _info["recovery_evidence"] = "unknown: awaiting distinct verified successful invocation"
            print(f"[hold] {_key} 无新的可核验成功 invocation，保持原故障")
            continue
        _info["recovery_evidence"] = "systemd_exit_only"
        _info["recovery_source_run"] = _inv
    # 2026-08-14 告警优化 A1: 任务仍在进行中(dur=null + exit=null)时, 其历史异常 key
    # 不能判"已恢复" -> 防 8-14 误恢复(update_all 卡死 dur=null 未 seen 被误判异常已消失,
    # 18:00 误发 [恢复] update_all)。保持 active, 等任务真正完成(exit 非0/耗时超/或进行中
    # 超时告警)后再走恢复逻辑。
    if "|" in _key and _key.split("|", 1)[0] in in_progress_tasks:
        print(f"[hold] {_key} 任务仍在进行中(dur=null), 不判恢复(保持 active)")
        continue
    if _key not in seen_keys_this_run:
        if _key.startswith("missed|") or "|missed_chain|" in _key:
            # 漏跑 key: 不发恢复邮件, 检查是否跨日静默清理
            # key 格式: missed|{task}|{sch_hm}|{YYYY-MM-DD}
            #   或(#401 D): {task}|missed_chain|{YYYY-MM-DD} 聚合挂死键同款语义(同日保持
            #   active 不发恢复 —— 恢复=任务又跑起来, 单槽 missed 键的恢复已足够表达;
            #   跨日静默清理, 防聚合键跨日残留)
            _d_part = _key.rsplit("|", 1)[-1]
            if _d_part < NOW.strftime("%Y-%m-%d"):
                _info["status"] = "recovered"
                _info["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                print(f"[cleanup] 漏跑 key {_key} 跨日清理(不发恢复邮件)")
            # 同日: 保持 active(窗口外未 seen, 任务可能真漏跑未补)
            continue
        _task = _key.split("|", 1)[0] if "|" in _key else _key
        _kw = _info.get("keyword", "?")
        # A3: 静默窗口检查须在覆盖 last_recovered 之前(用旧值判断)
        _emit = _recovery_cooldown_ok(_key, _info)
        _info["status"] = "recovered"
        _info["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
        if _emit:
            recoveries.append({
                "task": _task,
                "keyword": _kw,
                "first_seen": _info.get("first_seen", "?"),
                # 2026-10-11 降噪③: 携带告警时分 tier, 供恢复发送侧分级
                # (warning 档=自愈类, 恢复仅记 dashboard 不发群/邮件; severe 等照常双通道)。
                "tier": _info.get("tier"),
            })
        else:
            print(
                f"[cooldown] {_task} 恢复邮件静默(上次恢复 <{int(RECOVERY_COOLDOWN.total_seconds() // 3600)}h 前), "
                f"状态已置 recovered 但不发邮件 (首次发现: {_info.get('first_seen')})"
            )
        print(
            f"[recovery] {_task} 异常关键词 {_kw} 已消失 "
            f"(首次发现: {_info.get('first_seen')})"
        )
# 2026-08-24 孤儿告警回收(修 recovered 卡死根因): 72h 监控(monitor_72h.sh)的告警 key
# 由其自身负责恢复检测, 但 72h 到期自停(bootout + rm START_FILE)后无人接管 -> 72h_
# 前缀 active/pending key 永久卡死(生产实证: 72h_r2_prefix_industry_fail /
# 72h_sw_version_mismatch 两条 08-12 起卡 active 至今, 主恢复循环 L628 起
# 显式跳过 72h_ 前缀防振荡, 更不会回收它们)。
# 判定=START_FILE 不存在 且 告警最后动作距今>1h(宽限, 防与刚启动的 72h 会话竞态)
# -> 翻 recovered 静默(不发恢复邮件: 监控停摆不是"异常消失", 发恢复邮件反而误导)。
# START_FILE 生命周期如实描述(2026-08-24 reviewer P3 修注释失实): monitor_72h.sh 只在
# 启动发现缺失时写一次时间戳, 运行期从不重建; 每轮心跳处会 touch 刷新 mtime(防 macOS
# /tmp 对 >=3 天未访问文件的清理把它删掉造成监控还活却被判停摆)。故本判定成立=
# 到期自停时被 rm(正常交接) 或从未启动/被手动清掉且 72h 监控已不再运行。
_72H_START_FILE = Path("/tmp/monitor_72h_start")
if not _72H_START_FILE.exists():
    for _ok, _oinfo in list(alert_state.items()):
        if not isinstance(_oinfo, dict):
            continue
        if not _ok.startswith("72h_") or _oinfo.get("status") not in ("active", "pending"):
            continue
        _o_last = _oinfo.get("last_alerted") or _oinfo.get("first_seen") or ""
        try:
            _o_age_h = (
                NOW - datetime.strptime(_o_last[:16], "%Y-%m-%d %H:%M")
            ).total_seconds() / 3600
        except ValueError:
            _o_age_h = 999.0
        if _o_age_h < 1:
            print(f"[orphan] {_ok} 最后动作距今<1h, 暂不回收(宽限期)")
            continue
        _oinfo["status"] = "recovered"
        _oinfo["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
        _oinfo["recovery_reason"] = "orphan_reaped"
        print(
            f"[orphan] {_ok} 72h监控已停摆(START_FILE 不存在), "
            f"孤儿告警回收翻 recovered(静默)"
        )
save_alert_state(alert_state)

# 3) ETF 汪汪队耗时阈值检查（B4 稳定性 2026-07-24）
#    daily 正常 ~140s(2.3min), >300s(5min)告警(进程池退化信号, 如 2026-07-23 2032s 事故)
#    backfill 全量正常 ~15min, >1800s(30min)告警
#    只检查最近 2 小时内的完成行(避免旧超时重复告警, schedule_monitor 每15min跑)
ETF_DAILY_THRESHOLD = 300  # 5min
ETF_BACKFILL_THRESHOLD = 1800  # 30min
ETF_DUR_RE = re.compile(r"\[etf_nt\] (daily|backfill) 完成 (\d+\.?\d*)s")
ETF_DAILY_START_RE = re.compile(r"\[etf_nt\] daily 开始 (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
ETF_BACKFILL_START_RE = re.compile(r"\[etf_nt\] backfill 开始 (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
etf_log = LOG_DIR / "etf_national_team_launchd.log"
_etf_resolved = resolve_log_path(etf_log)  # #234 甲5: 容忍 .log.gz
if _etf_resolved is not None:
    try:
        with open_log_text(_etf_resolved) as _ef:
            etf_lines = _ef.read().splitlines()
        # 反向找最后一行完成行(只查最近一次跑的耗时)
        for i in range(len(etf_lines) - 1, -1, -1):
            m = ETF_DUR_RE.search(etf_lines[i])
            if m:
                mode, dur = m.group(1), float(m.group(2))
                # 反向找该完成行之前最近的同 mode 开始行
                start_re = ETF_DAILY_START_RE if mode == "daily" else ETF_BACKFILL_START_RE
                start_dt = None
                for j in range(i - 1, -1, -1):
                    m2 = start_re.search(etf_lines[j])
                    if m2:
                        start_dt = datetime.strptime(m2.group(1), "%Y-%m-%d %H:%M:%S")
                        break
                # 只检查最近 2 小时内的(避免旧超时重复告警)
                if start_dt and NOW - start_dt <= timedelta(hours=2):
                    threshold = ETF_DAILY_THRESHOLD if mode == "daily" else ETF_BACKFILL_THRESHOLD
                    if dur > threshold:
                        alerts.append(
                            f"SEVERE: etf_national_team {mode} 耗时 {dur:.0f}s 超阈值 {threshold}s "
                            f"(进程池退化信号) start<{start_dt.strftime('%Y-%m-%d %H:%M:%S')}>"
                        )
                break  # 只查最后一行完成行
    except Exception as e:
        print(f"[warn] ETF 耗时检查失败: {e}", file=sys.stderr)

# 4) 产物时效检查：线上 overview.json collected_at vs NOW
#    intraday push 失败就是线上滞后（schedule_stats 只看任务跑了没，不查产物上线=盲区）。
#    仅交易日盘中 09:50-15:05 检查（intraday 每10min推一次，盘中最后 15:02，盘后 15:35/20:35），
#    09:50 起检避开开盘空窗期 overview.json 仍是凌晨旧版导致的误报；避免非交易时段误报。
#    15:05 上限：15:05 时 intraday 15:02 刚推完（完成~15:05）lag≈0-3min 安全；15:15/15:30 是
#    intraday 空窗期（15:02 已推、15:35 未推）检查必误报，故窗口不含 15:15/15:30。
#    2026-07-20 15:30 误报事故根因：窗口含 15:30，overview 停在 15:02 lag=27min>20min 阈值必报。
#    容错说明（2026-09-14 修假阳性）：原依次试 3 域名容错，但 R2 迁移后备站
#    sss.sugas.site/s.sugas.site 无 data 目录（GH Pages/MaoziYun 部署不含 data/），
#    /data/overview.json 永久 404，主站一超时 404 兜不住 → 3 域名全 lag 误报 SEVERE。
#    故 domains 只留主站 ss.fx8.store（Worker 路径），R2 直连容错由第 6) 节 R2 直连时效检查覆盖
#    （两层独立：R2 stale + Worker stale = upload_r2 断；R2 fresh + Worker stale = CF cache purge 失效）。
#    滞后 > 20min 告警 SEVERE（intraday 10min 频率 + 10min buffer）。
#    curl 超时 25s（subprocess timeout 30s 兜底）：overview.json 1.1MB 正常 5~9s，
#    原 8s 踩线致网络稍慢 curl rc=28 超时假阳性；25s 给足余量不阻塞 launchd 15min 周期。
#    用 /usr/bin/curl 而非 urllib：venv python 缺系统 CA 证书会 SSL 校验失败，curl 走系统证书更稳。
try:
    from app.calendar import is_trading_day
    now_hm = NOW.strftime("%H%M")
    # 0950 起检：intraday 第一次 09:35，dur 约 7min（任务2优化后），09:42 才完成 push。
    # 0930-0942 开盘空窗期 overview.json 必然是凌晨 02:38 旧版，必触发误报。
    # 0950 检查避开空窗，覆盖盘中其余时点（intraday 每 10min 推一次）。
    # 1130-1315 排除午休窗口：A股午休 11:30-13:00 无交易，overview.json collected_at
    # 停在上午 11:30 快照(完成于 ~11:37)，直到 13:05 快照完成(~13:12)才更新。
    # 此窗口内 lag 必然 >20min 但属正常(午休没交易)，排除避免误报。
    # 2026-07-24 12:30 误报事故根因：午休未排除，12:15 起 lag>30min 触发 SEVERE。
    # 非交易日已由 is_trading_day() 排除（周末/节假日 overview 滞后正常）。
    if is_trading_day() and "0950" <= now_hm <= "1505" and not ("1130" <= now_hm < "1315"):
        # 单域名主站检查：CF Workers Static Assets 靠部署自动 purge，但 intraday push
        # main 不触发 CF wrangler redeploy，ss.fx8.store cache 可能滞后；滞后即告警。
        # 只留主站 ss.fx8.store（Worker 路径）：备站 sss.sugas.site/s.sugas.site 自 R2 迁移后
        # 无 data 目录 /data/overview.json 永久 404，删掉防假阳性；R2 直连容错见第 6) 节。
        domains = [
            "https://ss.fx8.store",
        ]
        lag_results = []  # [(domain, collected_at, lag_min, status)]
        all_lag = True
        for base in domains:
            url = f"{base}/data/overview.json"
            try:
                # --compressed 同第 6) 节 _curl_r2_json(2026-12-03): 同一 3.63MB
                # overview 走 Worker 路径不压缩也慢, 压缩后 ~265KB; 自动解压语义不变。
                result = subprocess.run(
                    ["/usr/bin/curl", "-sS", "--compressed", "--max-time", "25", url],
                    capture_output=True, text=True, timeout=30,
                )
            except subprocess.TimeoutExpired:
                lag_results.append((base, None, None, "timeout"))
                continue
            if result.returncode != 0:
                lag_results.append((base, None, None, f"curl rc={result.returncode}"))
                continue
            try:
                ov = json.loads(result.stdout)
            except json.JSONDecodeError as e:
                lag_results.append((base, None, None, f"json parse fail: {e}"))
                continue
            collected_at = ov.get("collected_at") or ""
            try:
                collected_dt = datetime.strptime(collected_at, "%Y%m%d %H:%M:%S")
            except ValueError:
                lag_results.append((base, collected_at, None, "collected_at 格式异常"))
                continue
            lag = NOW - collected_dt
            lag_min = int(lag.total_seconds() // 60)
            status = "ok" if lag <= LAG_TOLERANCE else "lag"
            lag_results.append((base, collected_at, lag_min, status))
            if lag <= LAG_TOLERANCE:
                all_lag = False
                print(f"[ok] 线上 overview collected_at={collected_at} lag={lag_min}min (via {base})")
                break
        dedup_key = "overview_lag_3domain"
        now_full = NOW.strftime("%Y-%m-%d %H:%M:%S")
        detail = "; ".join(
            f"{b}={ca or 'N/A'} lag={lm if lm is not None else '?'}min [{st}]"
            for b, ca, lm, st in lag_results
        )
        # #123 R1(2026-10-01): 单次 lag>20min 多为上传间隙瞬时(09-30 14:30 24min 直发 1 封误报),
        # 连续 >=2 轮(30min, 15min/轮)仍滞后才 SEVERE(真断供 30min 内必响)。
        # 复用 r2_intraday_lag 的 buffer 计数模式(schedule_monitor.sh L1572-1605 同构),
        # 判定函数在 scripts/alert_denoise_rules.py:r1_buffer_judge(测试脚本打真实函数)。
        # buffer key 带 YYYYMMDD 防跨天残留(隔日从 0 起)。阈值不动(20min)。
        _ov_buf_key = "overview_lag_3domain|buffer|" + NOW.strftime("%Y%m%d")
        _r1_action = adr.r1_buffer_judge(
            alert_state, _ov_buf_key, dedup_key, all_lag, NOW,
        )
        if _r1_action in ("alert", "buffer", "suppress"):
            seen_keys_this_run.add(dedup_key)
        if _r1_action == "alert":
            # 连续 >=2 轮仍滞后 = 真断供, 发 SEVERE + 写 state
            alerts.append(
                f"SEVERE: 线上 overview.json 时效滞后(主站 ss.fx8.store lag) "
                f"threshold<20min> 连续{adr.OVERVIEW_LAG_CONTINUOUS_THRESHOLD}轮 "
                f"now<{now_full}> 详情: {detail}"
            )
            alert_state[dedup_key] = {
                "status": "active",
                "first_seen": now_full,
                "last_alerted": now_full,
                "keyword": "overview_lag",
                "line_sample": detail,
                "message": alerts[-1],
                "requires_action": True,
            }
        elif _r1_action == "buffer":
            _bf = alert_state.get(_ov_buf_key) or {}
            print(f"[overview-lag-buffer] 线上 overview 滞后连续"
                  f"{_bf.get('consecutive_count')}/{adr.OVERVIEW_LAG_CONTINUOUS_THRESHOLD} 轮, "
                  f"暂不通知(单次=上传间隙瞬时)")
        elif _r1_action == "suppress":
            _existing = alert_state.get(dedup_key)
            _active_escalate(_existing, dedup_key, "线上 overview 时效滞后")
        elif _r1_action == "recover":
            # 时效恢复: was active -> resolved, 发恢复邮件(内联, 不复用 L476 恢复循环
            # 因 overview 检查在恢复循环之后运行, 复用会被误报恢复)
            _existing = alert_state.get(dedup_key)
            _emit = _recovery_cooldown_ok(dedup_key, _existing)
            _existing["status"] = "recovered"
            _existing["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
            if _emit:
                recoveries.append({
                    "task": "overview_lag",
                    "keyword": "overview_lag",
                    "first_seen": _existing.get("first_seen", "?"),
                })
            else:
                print(f"[cooldown] overview 时效恢复邮件静默(上次恢复<6h前), 状态已置 recovered")
            print(
                f"[recovery] overview 时效滞后已恢复 "
                f"(首次发现: {_existing.get('first_seen')})"
            )
        # overview 检查在 save_alert_state(L509) 之后运行, 需补存防状态丢失
        save_alert_state(alert_state)
except Exception as e:
    print(f"[warn] 线上 overview.json 时效检查失败: {e}", file=sys.stderr)

# 6) R2 直连时效检查（维度⑥，R2迁移后72h监控 2026-08-08）
#    R2 公开桶(ssd.fx8.store)是前端大文件 + Worker /data/rewrite 的唯一数据源。
#    upload_r2 失败/遗漏 -> R2 数据滞后 -> Worker 60s TTL 过期后仍读 R2 旧版 = 线上滞后。
#    此检查直连 R2 验证 upload_r2 链路:
#    - overview.json collected_at 时效(交易日盘中<20min, 非交易时段<24h防周末断链)
#    - intraday_snapshot.json collected_at 时效(交易日盘中<15min)
#    - R2 可达性(ssd.fx8.store 200响应, R2桶/网络故障告警)
#    告警走 alert_state.json 去重(key=r2_overview_lag/r2_intraday_lag/r2_unreachable),
#    与现有 overview_lag_3domain(Worker路径 ss.fx8.store) 对称, 两层独立检查:
#      R2直连stale + Worker路径stale = upload_r2 断(根因在R2上传)
#      R2直连fresh + Worker路径stale = CF cache purge 失效(根因在Worker缓存)
#    恢复检测: 内联处理(此块在 L476 恢复循环之后运行, 不能复用该循环)。
try:
    R2_BASE = "https://ssd.fx8.store"

    def _parse_flexible_ts(ts_str):
        """解析 overview(YYYYMMDD HH:MM:SS) 或 intraday(ISO T+microsec) 格式时间戳"""
        if not ts_str:
            return None
        for fmt in ("%Y%m%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(ts_str, fmt)
            except ValueError:
                continue
        return None

    def _curl_r2_json(filename, timeout=20):
        """curl R2 直连获取 JSON body, 返回 (data_dict, error_str)

        2026-12-03 告警降噪批 A: 加 --compressed。overview.json 3.63MB 跨境未压缩
        实测抖动 2.55~19.70s(10 次), 偶发 >20s 即被判「R2 直连不可达」; 加压缩后
        CF 回 gzip 约 265KB、实测 2.37/2.41/3.76s。curl 自动解压, stdout 仍是明文
        JSON, json.loads 语义不变。
        """
        url = f"{R2_BASE}/data/{filename}"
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

    now_hm_r2 = NOW.strftime("%H%M")
    is_r2_trading_window = (
        _is_today_trading and "0950" <= now_hm_r2 <= "1505"
        and not ("1130" <= now_hm_r2 < "1315")
    )

    # --- R2 可达性 + overview 时效 ---
    ov_data_r2, ov_err_r2 = _curl_r2_json("overview.json")
    if ov_err_r2:
        # R2 不可达（网络/R2桶故障/upload_r2 完全断）
        _r2_key = "r2_unreachable"
        seen_keys_this_run.add(_r2_key)
        _ex_r2 = alert_state.get(_r2_key)
        if _ex_r2 is None or _ex_r2.get("status") == "recovered":
            alert_state[_r2_key] = {
                "status": "pending",
                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "last_alerted": None,
                "consecutive_count": 1,
                "keyword": "r2_unreachable",
                "line_sample": ov_err_r2,
                "tier": "self_heal",
            }
            print(f"[self_heal pending] R2 直连不可达(自愈类), 连续1/{SELF_HEAL_THRESHOLD}, 暂不通知")
        elif _ex_r2.get("status") == "pending":
            _r2_count = _ex_r2.get("consecutive_count", 0) + 1
            if _r2_count >= SELF_HEAL_THRESHOLD:
                alerts.append(
                    f"SEVERE: R2 直连不可达 ssd.fx8.store/data/overview.json "
                    f"error<{ov_err_r2}> now<{NOW.strftime('%Y-%m-%d %H:%M:%S')}> "
                    f"(R2桶/网络故障, upload_r2 链路断)"
                )
                _ex_r2["status"] = "active"
                _ex_r2["last_alerted"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                _ex_r2["consecutive_count"] = _r2_count
                print(f"[self_heal escalated] R2 直连不可达连续{_r2_count}次, 发送告警")
            else:
                _ex_r2["consecutive_count"] = _r2_count
                print(f"[self_heal pending] R2 直连不可达, 连续{_r2_count}/{SELF_HEAL_THRESHOLD}, 暂不通知")
        elif _ex_r2.get("status") == "active":
            _active_escalate(_ex_r2, _r2_key, "R2 直连不可达")
    else:
        # R2 可达 -> 恢复检测(r2_unreachable)
        _ex_r2u = alert_state.get("r2_unreachable")
        if _ex_r2u is not None:
            if _ex_r2u.get("status") == "active":
                # A3: 静默窗口
                _emit = _recovery_cooldown_ok("r2_unreachable", _ex_r2u)
                _ex_r2u["status"] = "recovered"
                _ex_r2u["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                if _emit:
                    recoveries.append({
                        "task": "r2_unreachable", "keyword": "r2_unreachable",
                        "first_seen": _ex_r2u.get("first_seen", "?"),
                    })
                else:
                    print(f"[cooldown] r2_unreachable 恢复邮件静默(上次恢复<30min前)")
                print(f"[recovery] R2 直连不可达已恢复 "
                      f"(首次发现: {_ex_r2u.get('first_seen')})")
            elif _ex_r2u.get("status") == "pending":
                _ex_r2u["status"] = "recovered"
                _ex_r2u["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                print(f"[silent recovery] R2 直连不可达已恢复(未通知过)")

        # overview collected_at 时效 (M1: 非交易日跳过, 对齐 overview_lag_3domain 只交易日;
        # 原非交易时段24h阈值致周五20:35->周六24h+1min误报持续到周一)
        ov_collected_r2 = ov_data_r2.get("collected_at") or ""
        ov_dt_r2 = _parse_flexible_ts(ov_collected_r2)
        if ov_dt_r2 and _is_today_trading:
            ov_lag_r2 = NOW - ov_dt_r2
            ov_lag_min_r2 = int(ov_lag_r2.total_seconds() // 60)
            # 交易日盘中 20min(同 overview_lag_3domain), 交易日非盘中 24h(防盘后断链)
            ov_thresh_r2 = timedelta(minutes=20) if is_r2_trading_window else timedelta(hours=24)
            # #123 R1(2026-10-01): r2_overview_lag 同 overview_lag_3domain 加连续轮——
            # 单次 lag 多为上传间隙瞬时(09-30 14:30 与主站同源 1 封误报), 连续 >=2 轮仍滞后才
            # SEVERE(真断供 30min 内必响)。buffer 带 YYYYMMDD 防跨天残留。判定函数
            # scripts/alert_denoise_rules.py:r1_buffer_judge(与主站块同构, 测试脚本打真实函数)。
            _r2_ov_key = "r2_overview_lag"
            _r2_ov_buf = "r2_overview_lag|buffer|" + NOW.strftime("%Y%m%d")
            if ov_lag_r2 > ov_thresh_r2:
                _r2_ov_act = adr.r1_buffer_judge(
                    alert_state, _r2_ov_buf, _r2_ov_key, True, NOW,
                )
                if _r2_ov_act in ("alert", "buffer", "suppress"):
                    seen_keys_this_run.add(_r2_ov_key)
                _thresh_min = int(ov_thresh_r2.total_seconds() // 60)
                if _r2_ov_act == "alert":
                    # 连续 >=2 轮仍滞后 = 真断供, 发 SEVERE + 写 state
                    alerts.append(
                        f"SEVERE: R2 overview.json 时效滞后 "
                        f"collected_at<{ov_collected_r2}> lag={ov_lag_min_r2}min "
                        f"threshold<{_thresh_min}min> "
                        f"连续{adr.OVERVIEW_LAG_CONTINUOUS_THRESHOLD}轮 "
                        f"now<{NOW.strftime('%Y-%m-%d %H:%M:%S')}> (upload_r2 未推新版)"
                    )
                    alert_state[_r2_ov_key] = {
                        "status": "active",
                        "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                        "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                        "keyword": "r2_overview_lag",
                        "line_sample": f"lag={ov_lag_min_r2}min collected_at={ov_collected_r2}",
                        "message": alerts[-1],
                        "requires_action": True,
                    }
                elif _r2_ov_act == "buffer":
                    _bf_r2o = alert_state.get(_r2_ov_buf) or {}
                    print(f"[r2-ov-lag-buffer] R2 overview 滞后连续"
                          f"{_bf_r2o.get('consecutive_count')}/{adr.OVERVIEW_LAG_CONTINUOUS_THRESHOLD} 轮, "
                          f"暂不通知(单次=上传间隙瞬时)")
                elif _r2_ov_act == "suppress":
                    _ex_r2ov = alert_state.get(_r2_ov_key)
                    _active_escalate(_ex_r2ov, _r2_ov_key, "R2 overview 滞后")
            else:
                # 恢复检测(r1_buffer_judge 内部已清 buffer)
                _r2_ov_act = adr.r1_buffer_judge(
                    alert_state, _r2_ov_buf, _r2_ov_key, False, NOW,
                )
                if _r2_ov_act == "recover":
                    _ex_r2ov = alert_state.get("r2_overview_lag")
                    # A3: 静默窗口
                    _emit = _recovery_cooldown_ok("r2_overview_lag", _ex_r2ov)
                    _ex_r2ov["status"] = "recovered"
                    _ex_r2ov["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                    if _emit:
                        recoveries.append({
                            "task": "r2_overview_lag", "keyword": "r2_overview_lag",
                            "first_seen": _ex_r2ov.get("first_seen", "?"),
                        })
                    else:
                        print(f"[cooldown] r2_overview_lag 恢复邮件静默(上次恢复<6h前)")
                    print(f"[recovery] R2 overview 时效滞后已恢复 "
                          f"(首次发现: {_ex_r2ov.get('first_seen')})")

    # --- intraday_snapshot 时效（仅交易日盘中, 同 overview 窗口）---
    if is_r2_trading_window:
        id_data_r2, id_err_r2 = _curl_r2_json("intraday_snapshot.json")
        if id_err_r2:
            print(f"[warn] R2 intraday_snapshot 不可达: {id_err_r2} "
                  f"(盘中才检查, 非致命)", file=sys.stderr)
        elif id_data_r2:
            id_collected_r2 = id_data_r2.get("collected_at") or ""
            id_dt_r2 = _parse_flexible_ts(id_collected_r2)
            if id_dt_r2:
                id_lag_r2 = NOW - id_dt_r2
                id_lag_min_r2 = int(id_lag_r2.total_seconds() // 60)
                id_thresh_r2 = timedelta(minutes=20)
                # 2026-09-29 复审(次要项4): buffer 计数 key 加日期维度, 防跨天残留
                # (昨日累计 pending count=2 残留, 今日首轮滞后 +1=3 直接误 SEVERE;
                # 「连续3轮≈45min」判定不会跨天, 隔日应重新从 0 计数)。定义在 if/else 外,
                # 恢复分支(本轮无 lag)也引用同 key。
                _r2_buf_key = "r2_intraday_lag|buffer|" + NOW.strftime("%Y%m%d")
                if id_lag_r2 > id_thresh_r2:
                    _r2_id_key = "r2_intraday_lag"
                    seen_keys_this_run.add(_r2_id_key)
                    _ex_r2id = alert_state.get(_r2_id_key)
                    # 2026-09-29 告警降噪(改动1): 单次 lag>20min 多为上传间隙瞬时滞后
                    # (09-28 13:45/14:15 各 1 封=检查落在上传间隙), 连续 >=3 轮(≈45min,
                    # 15min/轮)仍滞后才 SEVERE=R2 真断供。参照 marker_buffer 计数:
                    # 独立 buffer key 记连续轮次, 达标才写告警 key active(发 SEVERE);
                    # 未达标只打 [r2-lag-buffer] 不通知(历史告警 key 不 active 不恢复)。
                    _r2id_bf = alert_state.get(_r2_buf_key) or {}
                    _bf_st = _r2id_bf.get("status")
                    if _bf_st == "alerted":
                        _r2id_c = R2_LAG_CONTINUOUS_THRESHOLD
                    else:
                        _r2id_c = (_r2id_bf.get("consecutive_count") or 0) + 1
                    alert_state[_r2_buf_key] = {
                        "status": "alerted" if _r2id_c >= R2_LAG_CONTINUOUS_THRESHOLD else "pending",
                        "first_seen": _r2id_bf.get("first_seen") or NOW.strftime("%Y-%m-%d %H:%M:%S"),
                        "consecutive_count": _r2id_c,
                        "keyword": "r2_intraday_lag",
                        "line_sample": f"lag={id_lag_min_r2}min collected_at={id_collected_r2}",
                    }
                    if _r2id_c < R2_LAG_CONTINUOUS_THRESHOLD:
                        print(
                            f"[r2-lag-buffer] R2 intraday 滞后连续{_r2id_c}/"
                            f"{R2_LAG_CONTINUOUS_THRESHOLD} 轮, 暂不通知(单次=上传间隙瞬时)"
                        )
                    elif _ex_r2id is None or _ex_r2id.get("status") != "active":
                        alerts.append(
                            f"SEVERE: R2 intraday_snapshot.json 时效滞后 "
                            f"collected_at<{id_collected_r2}> lag={id_lag_min_r2}min "
                            f"threshold<20min> 连续{R2_LAG_CONTINUOUS_THRESHOLD}轮"
                            f"now<{NOW.strftime('%Y-%m-%d %H:%M:%S')}> "
                            f"(upload-intraday 未推新版)"
                        )
                        alert_state[_r2_id_key] = {
                            "status": "active",
                            "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                            "keyword": "r2_intraday_lag",
                            "line_sample": f"lag={id_lag_min_r2}min collected_at={id_collected_r2}",
                            "message": alerts[-1],
                            "requires_action": True,
                        }
                    else:
                        _active_escalate(_ex_r2id, _r2_id_key, "R2 intraday 滞后")
                else:
                    # 恢复检测
                    _ex_r2id = alert_state.get("r2_intraday_lag")
                    if _ex_r2id is not None and _ex_r2id.get("status") == "active":
                        # A3: 静默窗口
                        _emit = _recovery_cooldown_ok("r2_intraday_lag", _ex_r2id)
                        _ex_r2id["status"] = "recovered"
                        _ex_r2id["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                        if _emit:
                            recoveries.append({
                                "task": "r2_intraday_lag", "keyword": "r2_intraday_lag",
                                "first_seen": _ex_r2id.get("first_seen", "?"),
                            })
                        else:
                            print(f"[cooldown] r2_intraday_lag 恢复邮件静默(上次恢复<30min前)")
                        print(f"[recovery] R2 intraday 时效滞后已恢复 "
                              f"(首次发现: {_ex_r2id.get('first_seen')})")
                    # 本轮已恢复 = 连续链中断, 清 buffer 计数(防跨窗口残留计数误升级:
                    # 若不重置, 恢复前累计到 2 的 consecutive_count 会在下次单次滞后时 +1=3 直接误 SEVERE;
                    # 用当日 key(_r2_buf_key 已在 if 分支定义, 恢复分支同 key → 隔日自动从 0 起)
                    _r2id_bf_r = alert_state.get(_r2_buf_key)
                    if _r2id_bf_r and _r2id_bf_r.get("status") in ("pending", "alerted"):
                        alert_state[_r2_buf_key] = {
                            **_r2id_bf_r, "status": "recovered",
                            "consecutive_count": 0,
                            "recovered_at": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                        }

    # R2 检查在 save_alert_state(L509/L660) 之后运行, 需补存防状态丢失
    save_alert_state(alert_state)
except Exception as e:
    print(f"[warn] R2 直连时效检查失败: {e}", file=sys.stderr)

# 7) 飞书配置检查（维度⑦，2026-08-17 三件套①核心）
#    防 config/feishu.json 丢失致飞书静默停摆数天（send_feishu 缺失直接 return False 静默跳过；
#    listener 每 10s 报"feishu.json 不存在"但无告警，用户数天后才发现）。
#    两个触发面：
#      a) config/feishu.json 不存在 且 .env 有 FEISHU_APP_ID/FEISHU_APP_SECRET
#         （=配置本该存在却异常丢失；全新环境未配置 .env 无凭证不告警防误报）
#      b) feishu_listener.err 尾部 10 条内含"feishu.json 不存在"（listener 场景不调 send_feishu，
#         靠本 15min 周期监控兜底发现）
#    复用 alert_state.json 去重（key=feishu_config_missing，key 前缀 feishu_ 已加入主恢复循环
#    特殊跳过，inline 处理恢复，与 r2_ 同模式防振荡）。
try:
    _feishu_cfg_path = REPO / "config" / "feishu.json"
    _feishu_cfg_missing = not _feishu_cfg_path.exists()
    # .env 是否有 FEISHU 凭证（区分配置丢失 vs 全新环境未配置）
    _feishu_env_has_cred = False
    for _env_path in (Path("/Users/linhuichen/code/trade-data/.env"), REPO / ".env"):
        if not _env_path.exists():
            continue
        try:
            _env_lines = _env_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        for _ln in _env_lines:
            _ln = _ln.strip()
            if _ln.startswith("FEISHU_APP_ID=") or _ln.startswith("FEISHU_APP_SECRET="):
                _feishu_env_has_cred = True
                break
        if _feishu_env_has_cred:
            break
    # feishu_listener.err 尾部 10 条是否含"feishu.json 不存在"（listener 停摆信号）
    _feishu_err_missing = False
    _feishu_err_path = LOG_DIR / "feishu_listener.err"
    _feishu_err_resolved = resolve_log_path(_feishu_err_path)  # #234 甲5: 容忍 .log.gz
    if _feishu_err_resolved is not None:
        try:
            with open_log_text(_feishu_err_resolved) as _few:
                _tail_lines = _few.read().splitlines()[-10:]
            if any("feishu.json 不存在" in _l for _l in _tail_lines):
                _feishu_err_missing = True
        except Exception:
            _feishu_err_missing = False
    _feishu_key = "feishu_config_missing"
    _feishu_issue = None
    if _feishu_cfg_missing and _feishu_env_has_cred:
        _feishu_issue = ("config/feishu.json 缺失 且 .env 有 FEISHU 凭证"
                         "（配置丢失，飞书通知已静默停摆）")
    elif _feishu_err_missing:
        _feishu_issue = ("feishu_listener.err 尾部报 config/feishu.json 不存在"
                         "（listener 已停摆）")
    if _feishu_issue:
        seen_keys_this_run.add(_feishu_key)
        _ex_fs = alert_state.get(_feishu_key)
        if _ex_fs is None or _ex_fs.get("status") != "active":
            alerts.append(
                f"SEVERE: {_feishu_issue}。恢复：cp config/feishu.json.example "
                "config/feishu.json 后 launchctl kickstart -k gui/$(id -u)/com.trade.feishu-listener"
            )
            alert_state[_feishu_key] = {
                "status": "active",
                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "keyword": "feishu_config_missing",
                "line_sample": ("feishu_listener.err" if _feishu_err_missing
                                else str(_feishu_cfg_path)),
                "message": alerts[-1],
                "requires_action": True,
            }
        else:
            _active_escalate(_ex_fs, _feishu_key, "飞书配置缺失")
    else:
        # 恢复检测（inline，与 r2_ 同模式）：异常已消失 -> 发恢复邮件
        _ex_fs = alert_state.get(_feishu_key)
        if _ex_fs is not None and _ex_fs.get("status") == "active":
            _emit = _recovery_cooldown_ok(_feishu_key, _ex_fs)
            _ex_fs["status"] = "recovered"
            _ex_fs["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
            if _emit:
                recoveries.append({
                    "task": "feishu_config", "keyword": "feishu_config_missing",
                    "first_seen": _ex_fs.get("first_seen", "?"),
                })
            else:
                print(f"[cooldown] feishu_config_missing 恢复邮件静默(上次恢复<30min前)")
            print(f"[recovery] 飞书配置缺失已恢复 (首次发现: {_ex_fs.get('first_seen')})")
    # 飞书检查在 save_alert_state(L509/L660) 之后运行, 需补存防状态丢失
    save_alert_state(alert_state)
except Exception as e:
    print(f"[warn] 飞书配置检查失败: {e}", file=sys.stderr)

# 8) 飞书 hook 心跳自检（维度⑧，2026-08-17 #25）
#    防 feishu_chat_hook 静默停摆（hook 判定 bug/配置丢失 → hook 静默跳过/发送失败 →
#    用户发消息无回显且无任何告警，坏几天才发现；与维度⑦ feishu.json 缺失检测互补——
#    ⑦ 覆盖"配置丢失"，本维度覆盖"hook 未接线/未触发"）。
#    hook 每次被调用在 /tmp/feishu_hook_heartbeat 更新 mtime（见 feishu_chat_hook.py main）。
#    判定：Claude Code 会话活跃但心跳缺失或 >90min 陈旧 → 告警。
#    [2026-09-09 #84 C3 降噪] 会话活跃判定由「pgrep claude 有进程」改为「~/.claude/projects/
#    **/*.jsonl 最近 mtime」，根因：claude bg-spare/bg-pty-host 常驻 daemon 进程 24h 挂着，
#    pgrep 恒有 pid → 无用户会话活动时段(深夜/周末)心跳陈旧 = 假阳性 SEVERE(schedule_monitor_
#    launchd.log 09-09 03:00 first_seen，7 天 12 封「suppress/恢复 feishu_hb」对)；jsonl = Claude
#    Code 会话实时追加的最后活动时间戳，更贴近「用户真在用」。
#    三层判定：
#      a) 会话活跃期(session 90min 内有用过) 且 心跳陈旧/缺失 → SEVERE(真断，hook 该触发没触发)
#      b) 会话不活跃(用户暂时没用) 且 心跳陈旧 → 降级 warn 只记日志不发邮件(预期，假阳性消除)
#      c) 极长时间无会话活动(>7 天 jsonl 无新增) 且 claude 进程存活 且 心跳缺失/陈旧 →
#         环境疑似彻底停摆，仍 SEVERE(「心跳真断(长时间无任何活动)仍要报」)
#    防误报：心跳文件缺失时(刚开机/刚清 /tmp)，额外要求 claude 进程存活 >30min 才计较。
#    复用 alert_state.json 去重（key=feishu_hb_stale，key 前缀 feishu_ 已加入主恢复循环
#    特殊跳过，inline 处理恢复，与维度⑦同模式）。
try:
    _hb_path = Path("/tmp/feishu_hook_heartbeat")
    # claude 进程采集(仅用于 c 层兜底 + 缺失时防误报的进程判定, 不再直接当"会话活跃")
    _hb_claude_pids = []
    try:
        _hb_pgrep = subprocess.run(["pgrep", "-f", "claude"],
                                   capture_output=True, text=True, timeout=10)
        _hb_claude_pids = [p for p in _hb_pgrep.stdout.split() if p]
    except Exception as _e:
        _hb_claude_pids = []
    # 会话活跃判定(#84 C3)：~/.claude/projects/**/*.jsonl 最近 mtime
    #   jsonl 会话实时追加<mtime 即最后活动>；扫描异常退化用旧 pgrep 判定(保守不清误报也降级过判)
    _hb_session_active = False
    _hb_long_inactive = False
    _hb_session_last = None
    try:
        _hb_proj = Path.home() / ".claude" / "projects"
        _hb_newest = 0.0
        if _hb_proj.exists():
            for _p in _hb_proj.glob("*/*.jsonl"):
                try:
                    _mt = _p.stat().st_mtime
                    if _mt > _hb_newest:
                        _hb_newest = _mt
                except Exception:
                    pass
        if _hb_newest > 0:
            _hb_session_last = datetime.fromtimestamp(_hb_newest)
            _hb_session_active = (NOW.timestamp() - _hb_newest) < 5400   # 90min 与心跳同窗口
            _hb_long_inactive = (NOW.timestamp() - _hb_newest) > 7 * 86400  # >7 天完全无活动
        else:
            _hb_long_inactive = True  # 无任何 jsonl(projects 目录空/不存在)= 无法确认活跃
    except Exception:
        _hb_session_active = bool(_hb_claude_pids)  # 退化: 扫描异常回旧 pgrep 判定
        _hb_long_inactive = False
    # 心跳新鲜度：文件存在则 mtime(BSD %m)距当前 <90min = 新鲜
    _hb_fresh = False
    _hb_missing = False
    if _hb_path.exists():
        try:
            _hb_mtime = _hb_path.stat().st_mtime
            _hb_fresh = (NOW.timestamp() - _hb_mtime) < 5400  # 90min
        except Exception:
            _hb_missing = True
    else:
        _hb_missing = True
    # 防误报：文件缺失时额外要求 claude 进程存活 >30min（刚开机/刚清 /tmp 不误报）
    _hb_old_proc = False
    if _hb_missing and _hb_claude_pids:
        try:
            _hb_proc = subprocess.run(
                ["ps", "-o", "lstart=", "-p", _hb_claude_pids[0]],
                capture_output=True, text=True, timeout=10)
            _hb_lstart_str = _hb_proc.stdout.strip()
            if _hb_lstart_str:
                # BSD ps lstart 格式：Mon Aug 17 10:30:00 2026
                _hb_lstart = datetime.strptime(_hb_lstart_str, "%a %b %d %H:%M:%S %Y")
                _hb_old_proc = (NOW - _hb_lstart) > timedelta(minutes=30)
        except Exception:
            _hb_old_proc = False
    # 告警条件(#84 C3 三层判定)：
    #   心跳异常(陈旧 或 缺失且进程存活>30min) 为前提；
    #   a) session 活跃(90min 内有用过) → SEVERE(真断)
    #   c) 极长时间无活动(>7 天) 且 claude 进程存活 → SEVERE(长时间无任何活动仍要报)
    #   b) 其余(会话不活跃，用户暂时没用) → 降级 warn 只记日志不发邮件(假阳性消除)
    _hb_hb_bad = (not _hb_fresh) and (_hb_old_proc or not _hb_missing)
    _hb_active_use = _hb_session_active or (_hb_long_inactive and bool(_hb_claude_pids))
    _hb_alert = _hb_hb_bad and _hb_active_use
    _hb_key = "feishu_hb_stale"
    _hb_reason = ""
    if _hb_missing:
        _hb_reason = "心跳文件缺失"
    else:
        _hb_reason = "心跳陈旧"
    if _hb_alert:
        seen_keys_this_run.add(_hb_key)
        _ex_hb = alert_state.get(_hb_key)
        if _ex_hb is None or _ex_hb.get("status") != "active":
            # a) 会话活跃期真断 / c) 极长时间无活动兜底; b) 会话不活跃已下方降级 warn, 不进这里
            _hb_ctx = "Claude Code 会话活跃" if _hb_session_active else "极长时间无会话活动(>7天)"
            alerts.append(
                f"SEVERE: 飞书 hook 心跳自检（{_hb_reason}，{_hb_ctx}但 hook "
                f"超90min未触发）。影响：飞书抄送可能静默停摆，用户消息无回显且无告警。"
                f"恢复：确认 .claude/settings.json 的 UserPromptSubmit/Stop hooks 指向 "
                f"scripts/feishu_chat_hook.py 且脚本无报错；或重启 Claude Code 会话"
            )
            alert_state[_hb_key] = {
                "status": "active",
                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "keyword": "feishu_hb_stale",
                "line_sample": "feishu_hook_heartbeat 心跳陈旧/缺失",
                "message": alerts[-1],
                "requires_action": True,
            }
        else:
            _active_escalate(_ex_hb, _hb_key, "飞书 hook 心跳陈旧")
    else:
        if _hb_hb_bad:
            # b) 心跳仍异常但会话不活跃(用户暂时没用)= 预期, 降级 warn 只记日志不发邮件(#84 C3)
            #    且不判"已恢复"(hook 可能仍坏着, 防降级期误发恢复邮件); active 状态保持等真恢复
            print(f"[warn] 飞书 hook 心跳{_hb_reason}但无会话活跃"
                  f"(最后活动={_hb_session_last or '无 jsonl'}), 属预期(用户未使用), 不告警(#84 C3 降噪)")
        else:
            # 恢复检测（inline，与维度⑦同模式）：心跳真恢复(fresh) -> 发恢复邮件
            _ex_hb = alert_state.get(_hb_key)
            if _ex_hb is not None and _ex_hb.get("status") == "active":
                _emit = _recovery_cooldown_ok(_hb_key, _ex_hb)
                _ex_hb["status"] = "recovered"
                _ex_hb["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                if _emit:
                    recoveries.append({
                        "task": "feishu_hb", "keyword": "feishu_hb_stale",
                        "first_seen": _ex_hb.get("first_seen", "?"),
                    })
                else:
                    print(f"[cooldown] feishu_hb_stale 恢复邮件静默(上次恢复<30min前)")
                print(f"[recovery] 飞书 hook 心跳已恢复 (首次发现: {_ex_hb.get('first_seen')})")
    # 飞书心跳检查在 save_alert_state(L660) 之后运行, 需补存防状态丢失（同维度⑦）
    save_alert_state(alert_state)
except Exception as e:
    print(f"[warn] 飞书 hook 心跳自检失败: {e}", file=sys.stderr)

# 9) 飞书 ws listener 接收侧静默假死心跳探测（维度⑨，2026-08-17 researcher #25 缺口 A）
#    防 feishu_ws_listener 半死：进程在+ws 连接在但收不到事件时，KeepAlive 和 auto_reconnect
#    都发现不了（用户群消息没回执没落盘且无告警，坏几天才发现）。
#    listener 每次成功处理事件在 /tmp/feishu_ws_last_event 更新 mtime（见 feishu_ws_listener.py
#    _touch_ws_last_event）。判定：listener 进程在跑 但 心跳缺失或 >24h 陈旧 → 告警。
#    阈值 24h：需求群低频，夜间/周末无消息正常，不能用 hook 的 90min 短阈值（必误报）。
#    防误报：心跳文件缺失时(刚重启/刚清 /tmp)，额外要求 listener 进程存活 >30min 才告警（同维度⑧）。
#    走 notify.py 邮件告警（monitor 统一出口），不依赖飞书自身发送（防"飞书挂了告警发不出去"）。
#    进程崩了由 launchd KeepAlive 自动拉起（不算 stale 告警范畴）；若进程彻底不在且不在被
#    KeepAlive 拉（重启窗口外），此亦为异常——但以半死为主告警，进程缺失由其他维度/KeepAlive 覆盖。
#    复用 alert_state.json 去重（key=feishu_ws_stale，key 前缀 feishu_ 已加入主恢复循环
#    特殊跳过，inline 处理恢复，与维度⑦/⑧同模式）。
try:
    _ws_path = Path("/tmp/feishu_ws_last_event")
    # listener 进程在跑判定：pgrep -f feishu_ws_listener.py（monitor 自身是 bash，无自匹配）
    _ws_listener_pids = []
    try:
        _ws_pgrep = subprocess.run(["pgrep", "-f", "feishu_ws_listener.py"],
                                   capture_output=True, text=True, timeout=10)
        _ws_listener_pids = [p for p in _ws_pgrep.stdout.split() if p]
    except Exception:
        _ws_listener_pids = []
    _ws_running = bool(_ws_listener_pids)
    # 心跳新鲜度：文件存在则 mtime 距当前 <24h = 新鲜（86400s）
    _ws_fresh = False
    _ws_missing = False
    if _ws_path.exists():
        try:
            _ws_mtime = _ws_path.stat().st_mtime
            _ws_fresh = (NOW.timestamp() - _ws_mtime) < 86400  # 24h
        except Exception:
            _ws_missing = True
    else:
        _ws_missing = True
    # 防误报：文件缺失时额外要求 listener 进程存活 >30min（刚重启/刚清 /tmp 不误报）
    _ws_old_proc = False
    if _ws_missing and _ws_listener_pids:
        try:
            _ws_proc = subprocess.run(
                ["ps", "-o", "lstart=", "-p", _ws_listener_pids[0]],
                capture_output=True, text=True, timeout=10)
            _ws_lstart_str = _ws_proc.stdout.strip()
            if _ws_lstart_str:
                _ws_lstart = datetime.strptime(_ws_lstart_str, "%a %b %d %H:%M:%S %Y")
                _ws_old_proc = (NOW - _ws_lstart) > timedelta(minutes=30)
        except Exception:
            _ws_old_proc = False
    # 告警条件：listener 进程在跑 + (陈旧 或 (缺失且进程存活>30min))
    _ws_alert = _ws_running and (not _ws_fresh) and (_ws_old_proc or not _ws_missing)
    _ws_key = "feishu_ws_stale"
    _ws_reason = ""
    if _ws_missing:
        _ws_reason = "心跳文件缺失"
    else:
        _ws_reason = "心跳陈旧(>24h 无事件)"
    if _ws_alert:
        seen_keys_this_run.add(_ws_key)
        _ex_ws = alert_state.get(_ws_key)
        # 2026-08-24 人工确认抑制(acknowledged 字段): 用户已知悉并人工核实后
        # (scripts/alert_ack.py feishu_ws_stale 写入时间戳), 24h 内不重复 SEVERE,
        # 只记 dashboard + 每小时一条 info 级日志; 超 24h 未恢复则恢复提醒。
        # 场景=周末/假期无群消息属正常, 人工核实连接健康后免 24h 阈值的持续轰炸。
        _ack_ok = False
        if isinstance(_ex_ws, dict) and _ex_ws.get("acknowledged"):
            try:
                _ack_dt = datetime.strptime(
                    str(_ex_ws["acknowledged"])[:16], "%Y-%m-%d %H:%M"
                )
                _ack_ok = (NOW - _ack_dt) < timedelta(hours=24)
            except ValueError:
                _ack_ok = False
        if _ack_ok:
            print(
                f"[ack] feishu_ws_stale 已于 {_ex_ws['acknowledged']} 人工确认, "
                f"24h 内不重复告警(当前: {_ws_reason})"
            )
            _last_ack_log = _ex_ws.get("last_ack_log") or ""
            try:
                _need_info_log = (
                    not _last_ack_log
                    or (NOW - datetime.strptime(_last_ack_log[:16], "%Y-%m-%d %H:%M"))
                    >= timedelta(hours=1)
                )
            except ValueError:
                _need_info_log = True
            if _need_info_log:
                _ex_ws["last_ack_log"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
                try:
                    subprocess.run(
                        [
                            sys.executable, str(REPO / "scripts" / "notify.py"),
                            "飞书ws心跳陈旧(已人工确认,静默中)",
                            f"feishu_ws_stale 持续({_ws_reason}); "
                            f"已于 {_ex_ws.get('acknowledged')} 人工确认, "
                            f"确认后 24h 内静默",
                            "--tier", "info",
                        ],
                        capture_output=True, text=True, timeout=30, check=False,
                    )
                except Exception:
                    pass
        elif _ex_ws is None or _ex_ws.get("status") != "active":
            alerts.append(
                f"SEVERE: 飞书 ws listener 接收侧静默假死（{_ws_reason}，进程在跑但超24h "
                f"未成功处理任何事件）。影响：用户群消息可能收不到——无回执无落盘且无告警。"
                f"恢复：查 {LOG_DIR}/feishu_listener.log 确认 ws 连接/事件；必要时 "
                f"launchctl kickstart -k gui/$(id -u)/com.trade.feishu-listener 重启监听"
            )
            alert_state[_ws_key] = {
                "status": "active",
                "first_seen": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "last_alerted": NOW.strftime("%Y-%m-%d %H:%M:%S"),
                "keyword": "feishu_ws_stale",
                "line_sample": "feishu_ws_last_event 心跳陈旧/缺失",
                "message": alerts[-1],
                "requires_action": True,
            }
        else:
            _active_escalate(_ex_ws, _ws_key, "飞书 ws listener 心跳陈旧")
    else:
        # 恢复检测（inline，与维度⑦/⑧同模式）：异常已消失 -> 发恢复邮件
        _ex_ws = alert_state.get(_ws_key)
        if _ex_ws is not None and _ex_ws.get("status") == "active":
            _emit = _recovery_cooldown_ok(_ws_key, _ex_ws)
            _ex_ws["status"] = "recovered"
            _ex_ws["last_recovered"] = NOW.strftime("%Y-%m-%d %H:%M:%S")
            if _emit:
                recoveries.append({
                    "task": "feishu_ws", "keyword": "feishu_ws_stale",
                    "first_seen": _ex_ws.get("first_seen", "?"),
                })
            else:
                print(f"[cooldown] feishu_ws_stale 恢复邮件静默(上次恢复<30min前)")
            print(f"[recovery] 飞书 ws listener 心跳已恢复 (首次发现: {_ex_ws.get('first_seen')})")
    # 维度⑨在 save_alert_state(L660) 之后运行, 需补存防状态丢失（同维度⑦/⑧）
    save_alert_state(alert_state)
except Exception as e:
    print(f"[warn] 飞书 ws listener 心跳自检失败: {e}", file=sys.stderr)

# B2 告警正文模板化（2026-08-14 告警优化）: 原正文=纯 SEVERE 行列表, 改为每项 4 行模板
#   [严重度] 任务 异常类型 / 影响:XX / 日志:路径 / 建议:XX。按任务写对应影响与建议。
_IMPACT_MAP = {
    "update_all": "全站 overview/评分/预警/ETF清单等数据可能过期或未更新, 前端读到旧版",
    "turnover_backfill": "换手率分布(a_turnover_*)当日数据可能缺失, 首页折叠区/A股走势图换手率读 T-1",
    "backfill_evening": "回填数据(指数/分红等)可能缺失或未更新, 前端对应指标读旧",
    "intraday_snapshot": "盘中 overview/intraday 快照可能过期, 前端分时/实时数据读旧",
    "futures_backfill": "期货数据可能缺失或未更新, 前端期货指标读旧",
    "lhb_backfill": "龙虎榜数据可能缺失或未更新, 前端对应展示读旧",
    "rzhb_backfill": "两融数据可能缺失或未更新, 前端对应展示读旧",
    "etf_national_team": "汪汪队 ETF 数据可能过期或未更新, 前端 ETF 板块读旧",
    "lab_auto": "策略实验室回测数据可能未更新, 前端实验室读旧",
    "us_stock_morning": "美股数据可能缺失或未更新, 前端美股指标读旧",
    "overview": "线上 overview.json 时效滞后, 前端首页可能读到旧数据",
    "R2": "R2 存储(ssd.fx8.store)不可达或数据未推新版, 前端大文件/rewrite 数据源断或读旧",
    "主机磁盘": "主机磁盘超 90%, 继续增长将写满 -> 日志/产物/DB 写入失败, 告警邮件自身也可能发不出(静默失联)",
    "主机inode": "inode 耗尽(小文件数超限), 与磁盘写满同效: 新文件(日志/JSON/WAL)创建失败, 报 'No space left on device'",
    "主机内存": "可用内存 <10%, 逼近 OOM -> 采集/导出/回测进程可能被内核 kill, 表现为任务随机中断(exit=137/143)",
    "主机swap": "swap 接近耗尽, 内存压力已到极限(紧随其后常是 OOM kill); I/O 抖动亦拖慢所有任务",
}
_SUGGEST_MAP = {
    "update_all": "自动恢复中; 若持续(超时告警)请人工查 update_all 进程/卡死点",
    "turnover_backfill": "自动恢复中; 若持续请人工查 turnover_backfill/baostock 采集是否被封禁(10001011)",
    "backfill_evening": "自动恢复中; 若持续请人工检查回填进程",
    "intraday_snapshot": "自动恢复中; 若持续请人工检查盘中采集/push 链路",
    "etf_national_team": "自动恢复中; 若持续(进程池退化)请人工检查",
    "overview": "自动恢复中; 若持续请人工查 intraday/push 链路",
    "R2": "自动恢复中; 若持续请人工查 upload_r2/网络/R2 桶",
    "feishu_config": "恢复：cp config/feishu.json.example config/feishu.json 后 launchctl kickstart com.trade.feishu-listener; 持续缺失=配置被删需重建",
    "主机磁盘": "立即清日志/临时/旧产物或扩容: du -x -h --max-depth=1 / | sort -h; 写不下会让自动任务静默失败",
    "主机inode": "按文件数定位: df -i /; find / -xdev -printf '%h\\n' 2>/dev/null | sort | uniq -c | sort -rn | head",
    "主机内存": "查内存大户 top/ps 找泄漏进程, 评估重启服务/加内存; 持续请上报",
    "主机swap": "同内存处置: 查异常大内存进程/泄漏, 确认 swappiness 与 swap 容量",
}
_LOG_MAP = {t["task"]: str(LOG_DIR / t["log"]) for t in TASKS}


def _task_name_of(line):
    """告警行 -> 归一化任务名(唯一归一化规则, `_format_alert_item` 与 subject 共用)。

    A3(2026-10-28 告警降噪批次3-A): 同一事实不加第二份实现 —— 原先规则只写在
    `_format_alert_item` 里, subject 拿不到任务名 ⇒ 不同故障被并成同一签名。抽成共用函数后
    两处口径永不漂移。
    规则: 剥 `SEVERE: ` 前缀; `com.trade.<x>` -> `<x>` 且 `-`->`_`; `线上` -> `overview`。
    """
    _text = line[8:] if line.startswith("SEVERE: ") else line  # "SEVERE: "=8字符
    _first = _text.split(" ", 1)[0] if " " in _text else _text
    if _first.startswith("com.trade."):
        return _first.replace("com.trade.", "").replace("-", "_")
    if _first == "线上":
        return "overview"
    return _first


def _task_names_of(alerts, max_chars=60):
    """告警列表 -> 去重 + 字典序 + `/` 连接的任务名串(供 subject 用)。

    长度硬约束(A3): 返回串 ≤ max_chars。超了取前 3 个 + `等N个`(N=任务总数); 仍超则继续
    减名(最少留 1 个); 单个名字自身过长时硬截加省略号。排序保证乱序输入同一集合结果相同。
    """
    names = sorted({_task_name_of(a) for a in alerts if _task_name_of(a)})
    if not names:
        return ""
    joined = "/".join(names)
    if len(joined) <= max_chars:
        return joined
    suffix = f"等{len(names)}个"
    for keep in range(min(3, len(names)), 0, -1):
        cand = "/".join(names[:keep]) + suffix
        if len(cand) <= max_chars:
            return cand
    out = names[0] + suffix
    return out if len(out) <= max_chars else out[:max_chars - 1] + "…"


def _sm_alert_subject(alerts, sm_time, limit=120):
    """主聚合告警 subject: `[告警] N项计划任务异常 [任务名/任务名] MM-DD HH:MM`。

    A3(2026-10-28): 不同任务集的告警 subject 不再相同 ⇒ 下游(域聚合签名/重复判定/噪音计数)
    能区分「同一故障重复」与「不同故障」; 单条告警时人一眼看出是哪个任务坏了。
    长度硬约束: 任务串 ≤60 字符; 总长 ≤120 字符(超了继续砍任务串, **时间戳必须保留**)。
    正文(body)不归本函数管, 一个字节不改。
    """
    head = f"[告警] {len(alerts)}项计划任务异常"
    tail = f" {sm_time}"
    names = _task_names_of(alerts, 60)
    if names:
        _budget = limit - len(head) - len(tail) - len(" []")
        if _budget < 2:
            names = ""
        elif len(names) > _budget:
            names = names[:_budget - 1] + "…"
    return head + (f" [{names}]" if names else "") + tail


def _format_alert_item(line):
    """B2: 单条 SEVERE 告警行 -> 4 行模板 HTML。"""
    _text = line[8:] if line.startswith("SEVERE: ") else line  # "SEVERE: "=8字符
    _task = _task_name_of(line)
    _impact = _IMPACT_MAP.get(_task, "对应任务数据可能过期或未更新, 前端可能读到旧数据")
    _sugg = _SUGGEST_MAP.get(_task, "自动恢复中; 若持续异常请人工介入检查")
    _log = _LOG_MAP.get(_task, str(MONITOR_LOG))
    _esc = lambda s: str(s).replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    return (
        f"<b>[SEVERE] {_esc(_text)}</b><br>"
        f"影响: {_esc(_impact)}<br>"
        f"日志: {_esc(_log)}<br>"
        f"建议: {_esc(_sugg)}"
    )


# 输出 + 告警
now_str = NOW.strftime("%Y-%m-%d %H:%M:%S")
# #123 R5(2026-10-01): R2/部署链路拥堵同根因日汇总。当日 >=2 种 R2 相关告警(如 09-30
# r2_unreachable + r2_overview_lag + intraday 滞后同轮 3 封, 同一 upload_r2 卡死根因) →
# 首条照发保即时性, 第 2 条起并入 r2_pipeline_congestion|{YYYYMMDD} 状态, 23:25 收尾轮发
# 1 条汇总(现象清单 + #149 根因指针)。非 R2 告警(漏跑/exit失败/数据错)不入聚合, 照发。
# 判定/聚合函数 scripts/alert_denoise_rules.py:r5_congestion_process。状态 key 不进恢复循环
# (已在恢复循环开头跳过 R2_CONGESTION_SUMMARY_KEY_PREFIX)。
# 2026-10-01 复审修复(R5 双重致命缺陷, 见 docs/ops/123-alert-denoise-implementation-review-20261001.md):
# ① R5 无条件调用(移出 if alerts)——23:25 收尾轮 alerts 为空时也必须运行, 否则当日已聚合
#    现象永远进不了汇总;
# ② 调用后立即 save_alert_state 落盘——否则 r2_pipeline_congestion|{YYYYMMDD} 状态只存在
#    进程内存, 每轮独立进程退出即丢, 同轮第 2+ 种 R2 告警被吞且永久静默。
_orig_has_alerts = bool(alerts)
_event_before = len(alerts)
alerts = _quiet_route_alerts(alerts)
_event_routed = _event_before - len(alerts)
# #245 批2 L2(2026-10-10): 批次行级日预算 —— 取代 r5 聚合(超集: 按类别日预算, 见
# adr.alert_budget_process)。逐行判类别预算, 超预算的行移出批次交 --defer-digest 吸收
# (当日 23:25 摘要出线, 或次日 stale 兜底); 未映射类别/类别首行照旧随批次即时直发。
# 计数实时读台账(单一事实源, 跨通道统一数字 §22), **不写 alert_state**; 台账读不到 →
# 全 kept = 现状 fail-open(绝不因台账问题吞告警)。
# ⚠️ B1(2026-10-13 修「降噪吞 severe」): 计数口径 = 台账 tier=="critical" 行(severe 直发
# 登记口径), notice/warning 行不吃额度 —— 与 notify.py send() gate 共用
# adr.ledger_day_direct_counts/ledger_day_direct_index 同一函数, 一刀两端。
# ── A(#282, 2026-10-22): 停摆级批次行抽出独立直发 ─────────────────────────────
# 依据(报告 §4.1/§5 盲区 5/14): monitor 把多脚本异常合成一条「N项计划任务异常」, subject
# 含「计划任务异常」⇒ domain_of 归 r2_deploy ⇒ 2h 内派生条目全被并进 23:30 摘要。
# 停摆级(adr.stall_line_key 命中: 备份停摆/连续失败/unit 漂移)必须 **2h 内独立直发**,
# 因此先抽出来逐条走 notify(带稳定 dedup key + 2h 窗), 剩余普通行照旧走批次预算/聚合。
_stall_batch = []
_rest = []
for _a in alerts:
    _sk = adr.stall_line_key(_a)
    if _sk:
        _stall_batch.append((_a, _sk))
    else:
        _rest.append(_a)
alerts = _rest
for _line, _sk in _stall_batch:
    _stripped = (_line[8:] if _line.startswith("SEVERE: ") else _line)
    # #282 审查 MF1/MF3(2026-10-22): 状态键由 adr.stall_state_key 统一给出 —— EXTRA 任务
    # 停摆的键是 `{task}|extra_stale`(原实现只认含 "staticdata" 的行, EXTRA 行无从回滚)。
    _st_state_key = adr.stall_state_key(_line)
    # #282 审查 MF3(2026-10-22): 改用 --result-file 读结构化 status。原判据只看输出文本,
    # 「被 2h 去重窗抑制」也会被判成未送达 ⇒ 回普通批次(回批没有 dedup key ⇒ 2h 去重
    # 形同虚设、可能重复外发) + 每轮打 warn + 回滚本轮新 active 状态。
    # 口径: sent/suppressed = **已处置**(不回批、不回滚); 其余(failed/未知)才 fail-open 回批。
    # #282 审查 MF5(2026-10-22): mkdtemp 原先在 try **之外** —— 磁盘满(ENOSPC)/FD 耗尽
    #   时 OSError 会逃逸整个直发块: 本轮 alerts 不发送、save_alert_state 不执行, 连磁盘/FD
    #   告警自己都被吞(且磁盘满时每 15min 复现)。现改为: _st_rf 先置 None、mkdtemp 进 try,
    #   失败保持 _st_status="failed" ⇒ 按文本判据 fail-open 回批(宁多勿吞, 绝不丢弃);
    #   finally 只在 _st_rf 非空时清理, 且清理自身失败也绝不外抛(告警主路径优先)。
    _st_rf = None
    _st_status = "failed"
    _r_st = None
    try:
        _st_rf = Path(tempfile.mkdtemp(prefix="stall-direct-")) / "notify_result.json"
        _r_st = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "notify.py"),
             f"[告警] {_stripped[:120]}", _stripped,
             "--severe", "--from-prefix", "[告警]",
             "--alert-issue", "计划任务停摆告警", "--alert-log", str(MONITOR_LOG),
             "--dedup-key", _sk, "--dedup-window", str(adr.STALL_DEDUP_WINDOW),
             "--result-file", str(_st_rf)],
            capture_output=True, text=True, timeout=30, check=False)
        _st_out = (_r_st.stdout or "") + (_r_st.stderr or "")
        if _st_out.strip():
            print(_st_out.strip())
        try:
            _r = json.loads(_st_rf.read_text(encoding="utf-8"))
            _st_status = str((_r.get("status") if isinstance(_r, dict) else "") or "")
        except (OSError, ValueError):
            _st_status = ""
        if not _st_status:
            # 兼容旧版 notify / 结果文件写失败: 退回输出文本判据(宁多勿吞, 判不出就当未送达)
            _st_status = "sent" if notify_sent(_st_out) else "failed"
    except (OSError, subprocess.SubprocessError) as _st_e:  # noqa: BLE001
        print(f"[warn] 停摆直发子进程异常: {_st_e}", file=sys.stderr)
    finally:
        if _st_rf is not None:
            shutil.rmtree(_st_rf.parent, ignore_errors=True)
    if _st_status in ("sent", "suppressed"):
        if _st_status == "sent":
            # #309 F2: 只有「真发出」计告警邮件数; suppressed=同键去重窗内(本轮零邮件)
            _ALERT_MAIL_COUNTER["sent"] += 1
        print(f"[stall-direct] 停摆级已独立直发({_st_status}): {_stripped[:100]}")
    else:
        # fail-open: 直发失败 ⇒ 回普通批次(宁多勿吞); 同时回滚本轮新 active 落签让人下轮重试
        alerts.append(_line)
        if _st_state_key:
            if _st_state_key in _STATE_PRE:
                alert_state[_st_state_key] = dict(_STATE_PRE[_st_state_key])
            else:
                alert_state.pop(_st_state_key, None)
        print(f"[warn] 停摆直发未确认送达(status={_st_status or 'unknown'}, "
              f"rc={getattr(_r_st, 'returncode', 'n/a')}) ⇒ 回批重试: {_stripped[:80]}",
              file=sys.stderr)
alerts, _absorbed = adr.alert_budget_process(alert_state, alerts, NOW, REPO)
save_alert_state(alert_state)
# defer 调用在 save_alert_state **之后**、批次发送 **之前**: 被吸收行从批次剔除 ⇒ 下方
# 批次 subject 的 N=len(alerts) 自然重算。fail-open: defer 失败(rc!=0) → 回批直发。
for _ent in _absorbed:
    _r_dg = subprocess.run(
        [
            sys.executable, str(REPO / "scripts" / "notify.py"),
            _ent["line"][:300], _ent["line"],
            "--defer-digest", "--digest-category", _ent["category"],
        ],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if _r_dg.returncode != 0:
        alerts.append(_ent["line"])
        print(f"[warn] digest defer 失败, 回批直发: {_ent['line'][:80]}", file=sys.stderr)
    else:
        adr.record_suppression(
            mechanism="monitor_budget", key=_ent.get("key"),
            reason=f"monitor 批次行级预算 category={_ent.get('category')}",
            source="schedule_monitor", repo=REPO,
            extra={"line": _ent["line"][:300], "category": _ent.get("category")})
        print(f"[budget-absorb] {_ent['category']} 并入当日摘要: {_ent['line'][:80]}")
# #309 W3 结论行: 唯一结论=事实合成(46 unit 真值 + 漏跑 + 未知码 + CFU)。
# 无论 alerts 是否为空都打印, 让每轮日志都能对账「覆盖多少 / 有没有失败」。
_concl = _build_conclusion(
    stats, NOW, cfu_failed=_cfu_failed, alerts=len(alerts),
    mode=EXIT_MODE, systemd_available=SYSTEMD_TRUTH_ON,
    cfu_units=_cfu_failed_units(_cfu_out),
    unit_failures=UNIT_FAILURES, stats_refresh_ok=STATS_REFRESH_OK,
    unit_pending=UNIT_PENDING,
)
if alerts:
    print(f"[{now_str}] 检测到 {len(alerts)} 个告警:")
    for a in alerts:
        print(a)
    # 复用 notify.py 发邮件 + 写 alerts/latest.md（subject 统一模板 [告警] ... MM-DD HH:MM）
    # --from-prefix "[告警]" -> 发件人名 "[告警] 信号实验室"
    # B2(2026-08-14): 正文由纯 SEVERE 行列表改为每项 4 行模板(严重度/影响/日志/建议)
    body = "<br><br>".join(_format_alert_item(a) for a in alerts)
    _sm_time = NOW.strftime("%m-%d %H:%M")
    _r_main = subprocess.run(
        [
            sys.executable, str(REPO / "scripts" / "notify.py"),
            # A3(2026-10-28 告警降噪批次3-A): subject 带归一化任务名(去重+排序, ≤60 字符,
            # 总长 ≤120), 不同任务集不再共用同一签名; 正文 body 一字不改。
            # 不加 --dedup-key: alert_state 的 active/cleared 状态机已在正确抑制重复,
            # 加 2h 集合去重会吞掉「同集合清了又复发」的真故障复发。
            _sm_alert_subject(alerts, _sm_time),
            body,
            "--severe",
            "--from-prefix", "[告警]",
            "--alert-issue", "计划任务监控告警",
            "--alert-log", str(MONITOR_LOG),
        ],
        capture_output=True, text=True, check=False,
    )
    _main_out = (_r_main.stdout or "") + (_r_main.stderr or "")
    if _main_out.strip():
        print(_main_out.strip())
    # #241 同族(2026-10-09): 「先落签后 fire-and-forget 通知」病灶修复 —— 上方 save_alert_state
    # (及轮内检查点)已先把本轮新告警落签 active, 此处 notify 若丢返回值则通道全挂时告警丢失且
    # state 已落签 ⇒ 条件持续期永不重发(15min 全局巡检中枢受影响面最大)。改为: 只有 notify
    # **真发出**才保留本轮新 active 落签; 判不出/全失败 ⇒ 回滚本轮新 active key ⇒ 下轮重试。
    # 判据 = notify_sent(输出文本, rc 不可信: notify.py main() 所有出口恒 return 0)。
    # --alert-issue 的 latest.md 镜像不依赖渠道成功(仍写), 故最新告警页不丢。
    if not notify_sent(_main_out):
        _rb = _rollback_transition(alert_state, _STATE_PRE, "active")
        save_alert_state(alert_state)
        print(f"[warn] 聚合告警未确认送达(rc={_r_main.returncode}) ⇒ 回滚本轮 {_rb} 个新告警落签"
              f"(下轮重试)", file=sys.stderr)
    else:
        # #309 F2: 聚合批次确认送达 ⇒ 本轮告警邮件数 +1(结论补位逻辑据此不再发状态说明)
        _ALERT_MAIL_COUNTER["sent"] += 1
    print(f"[{now_str}] {_concl}")
elif _orig_has_alerts or _absorbed:
    # 本轮原有过告警但已全部被吸收(批次 kept 空) ⇒ 记日志(仅日志, 不影响发送)。
    print(f"[{now_str}] 本轮 {_event_routed} 条告警按独立事件处理；"
          f"其余摘要吸收 {len(_absorbed)} 条。受理以通知回执为准，未确认不代表恢复。")
    print(f"[{now_str}] {_concl}")
else:
    print(f"[{now_str}] {_concl}")

# ── #309 F2(2026-10-26): 结论「状态说明」补位调用点在脚本尾部 ────────────────
# 为什么在尾部(不是在结论打印后): 判据是「本轮**真的**没有发出任何告警类邮件」, 而尾部
# 还有两条真实外发通道(--flush-warnings 批发 / --flush-digest 当日摘要)。判定点放它们之前
# 就会漏计 ⇒ 同轮 2 封且第二封正文假称「零外发」(审查 P1 漏点 2)。调用点见本 heredoc 末尾。

# 恢复邮件(独立于 SEVERE,异常消失即发,不加 --severe 前缀)
# 2026-09-22 告警去噪: r2_* 前缀为自愈类(网络抖动/R2 故障可被 self_heal/网络自愈,
# 见 L247 通知分级注释), 每次抖动发"告警+恢复"2 封(179 封里 82 封是恢复邮件)。
# 统一 suppress r2_* 恢复邮件——状态已在各 inline 恢复点置 recovered(仅抑制邮件),
# 与 72h_ 等自愈类口径一致; 非 r2_ 恢复(漏跑/exit失败/数据错等严重类)仍正常发。
# 2026-09-24 告警降噪 P1("recovered 改恢复汇总"): 恢复邮件加 --dedup-key + 6h 窗口,
# 与 RECOVERY_COOLDOWN(6h)+_recurrence_suppressed 三合一压 recovered->active 振荡轰炸;
# 6h 内无论多少条恢复只发首封(汇总), 6h 后新恢复重新可发——恢复通知是低价值信息,
# 延迟合并可接受, SEVERE(首次异常直发)不受影响。
recoveries = [r for r in recoveries if not str(r.get("task", "")).startswith("r2_")]
# #245 批2 D5(2026-10-10): 恢复闭环「必出现」——6h dedup 窗吞掉的恢复不再静默。
# 病灶(10-09 实证): 窗内第 2 条不同任务的恢复被同 dedup key 6h 窗吞掉(age=11683s 实吞),
# 且原 fire-and-forget 无法感知吞没。改: capture + notify_state 三态; 被吞/失败 ⇒ 本批
# recoveries 并入 `monitor_recovery|pending` 桶(每轮随下次恢复发送重试; 6h 窗过期后自然
# 带出直发; 或当日摘要补列 --defer-digest recovery, 见尾部; 或次日 stale flush ⇒ 三级必出)。
_PEND_KEY = "monitor_recovery|pending"
_pend = alert_state.get(_PEND_KEY)
_pend_items = [i for i in _pend.get("items", []) if isinstance(i, dict)] if isinstance(_pend, dict) else []
# 合成发送内容 = 本轮 recoveries + pending 补列(按 (task,keyword) 去重, 防重复行)
_combined = []
_seen_r = set()
for _r in _quiet_route_recoveries(recoveries + _pend_items):
    _tk = (str(_r.get("task", "")), str(_r.get("keyword", "")))
    if _tk in _seen_r:
        continue
    _seen_r.add(_tk)
    _combined.append(_r)
_pend_tks = {(str(i.get("task", "")), str(i.get("keyword", ""))) for i in _pend_items}
_pend_n = sum(1 for _r in _combined if (str(_r.get("task", "")), str(_r.get("keyword", ""))) in _pend_tks)
try:
    if _combined:
        print(f"[{now_str}] 检测到 {len(recoveries)} 个异常恢复(pending 补列 {_pend_n}):")
        for r in _combined:
            print(f"  [恢复] {r['task']} 异常关键词<{r['keyword']}> 已消失")
        # 2026-10-11 降噪③(用户拍板「直接干」): 自愈类(warning tier = r2_skip 自愈键)的恢复通知
        # 只记 dashboard(notify --tier info, 不进群/邮件); 其余(severe/critical 等真告警)恢复照常
        # 双通道。保留判据: 自愈类持续阻塞时告警侧已升级 severe(tier="severe"), 其恢复走 alert 批
        # 照常告警; 严重类告警的恢复不因本条受影响(仅动 warning 档)。
        _combined_warn = [r for r in _combined if str(r.get("tier") or "") == "warning"]
        _combined_alert = [r for r in _combined if str(r.get("tier") or "") != "warning"]

        def _send_recovery_batch(_batch, _info_only):
            """发一批恢复通知; 返回 notify_state(空批返回 None)。_info_only=True ⇒ 仅 dashboard。"""
            # 批次3-B(2026-10-28): 本块会被 tests 从 heredoc 里**单独抽出来 exec**
            # (test_alert_denoise_3x / test_309), 那时文件顶部的 import 不会执行 ⇒
            # 本函数用到的 os/tempfile 在这里自带一份, 保证「抽出来也能跑」。
            import os as _os
            import tempfile as _tempfile
            # 同上: 顶层 `_read_notify_result_status` 在单独抽取 exec 时不可见 ⇒ 判不出(空),
            # 自动退回旧版 notify_state 文本判据(生产环境恒定可见, 行为不变)。
            _st_reader = globals().get("_read_notify_result_status")
            if not _batch:
                return None
            _batch_pend_n = sum(
                1 for _r in _batch
                if (str(_r.get("task", "")), str(_r.get("keyword", ""))) in _pend_tks)
            if len(_batch) == 1 and _batch_pend_n == 0:
                _r0 = _batch[0]
                _subj = f"[恢复] {_r0['task']} {_r0['keyword']} {NOW.strftime('%m-%d %H:%M')}"
            else:
                _subj = f"[恢复] {len(_batch)}项异常恢复 {NOW.strftime('%m-%d %H:%M')}"
            _lines = [
                f"[恢复] {r['task']} 异常关键词<{r['keyword']}> 已消失 "
                f"(首次发现: {r.get('first_seen', '?')}, 恢复时间: {now_str})"
                for r in _batch
            ]
            if _batch_pend_n:
                _lines.append(f"(其中 {_batch_pend_n} 条为早前恢复补列)")
            # B2(2026-08-14): 恢复邮件尾加"无需操作,已自动恢复"提示
            _lines.append("— 无需操作, 异常已自动恢复 —")
            _body = "<br>".join(
                l.replace("<", "&lt;").replace(">", "&gt;") for l in _lines
            )
            _cmd = [
                sys.executable, str(REPO / "scripts" / "notify.py"),
                _subj,
                _body,
                "--from-prefix", "[恢复]",
                "--alert-log", str(MONITOR_LOG),
            ]
            if _info_only:
                # 自愈类恢复: 仅 dashboard 记录(不进群/邮件); 不带 dedup key(每恢复事件一次, 无需去重)
                _cmd += ["--tier", "info"]
            else:
                _cmd += [
                    "--alert-issue", "计划任务监控恢复",
                    # 2026-09-24 P1: 恢复汇总 6h 去重(合并成"恢复汇总"一次性发, 防振荡期每轮一封)
                    "--dedup-key", "schedule_monitor_recovery", "--dedup-window", "21600",
                ]
            # 批次3-B(2026-10-28): 恢复消息默认「并入当日摘要」(notify.py send() 内按
            # [恢复] 前缀自动生效) ⇒ 不再有「已发出/路由完成」文本, notify_state 会判 failed
            # ⇒ 进 pending 桶 ⇒ 同轮尾部 --defer-digest 补列 ⇒ **摘要里同一恢复出现两次**。
            # 修法: 用结构化 --result-file, status=="digested" = 已处置(不进 pending 重试);
            # 其余状态照旧走 notify_state 文本判据(旧版 notify 不认 --result-file 时等于没加)。
            _rf = None
            _rec_out = ""
            try:
                _fd_rf, _rf = _tempfile.mkstemp(prefix="notify_recovery_", suffix=".json")
                _os.close(_fd_rf)
                _cmd += ["--result-file", _rf]
                _res = subprocess.run(_cmd, capture_output=True, text=True, timeout=60,
                                      check=False)
                _rec_out = (_res.stdout or "") + (_res.stderr or "")
                if _rec_out.strip():
                    print(_rec_out.strip())
                if _st_reader is not None and _st_reader(_rf) == "digested":
                    print(f"[恢复] 已并入当日摘要(23:25 出线, 不即时直发), 视为已处置: {_subj}")
                    return "digested"
            finally:
                if _rf:
                    try:
                        _os.unlink(_rf)
                    except OSError:
                        pass
            return notify_state(_rec_out)

        _rec_state_alert = _send_recovery_batch(_combined_alert, _info_only=False)
        _rec_state_warn = _send_recovery_batch(_combined_warn, _info_only=True)
        if _rec_state_warn is not None:
            print(f"[恢复·自愈类] {len(_combined_warn)} 条仅记 dashboard(不进群/邮件), "
                  f"state={_rec_state_warn}")
        # 批级成功 = 各非空批均 sent 或 digested(空批不算失败); 有失败/被吞 ⇒ 本批 recoveries 并入 pending 重试
        # 批次3-B(2026-10-28): digested = 已并入当日摘要(23:25 出线) = **已处置**, 与 sent 同级;
        # 若仍判失败 ⇒ 入 pending ⇒ 同轮 --defer-digest 补列 ⇒ 摘要重复同一恢复(故必须算成功)。
        _batches_ok = all(
            _s in ("sent", "digested")
            for _s in (_rec_state_alert, _rec_state_warn) if _s is not None)
        if _batches_ok:
            # 本次已带出全部 pending(合成内容=recoveries+pending) → 清桶
            if _PEND_KEY in alert_state:
                alert_state.pop(_PEND_KEY, None)
                save_alert_state(alert_state)
        else:
            # suppressed(6h 窗吞) / failed(发送失败) → 本批 recoveries 并入 pending 桶重试
            _new_items = list(_pend_items)
            _have = {(str(i.get("task", "")), str(i.get("keyword", ""))) for i in _new_items}
            for _r in recoveries:
                _tk = (str(_r.get("task", "")), str(_r.get("keyword", "")))
                if _tk in _have:
                    continue
                _have.add(_tk)
                _new_items.append({
                    "task": _r.get("task"), "keyword": _r.get("keyword"),
                    "first_seen": _r.get("first_seen", "?"),
                    "tier": _r.get("tier"),  # 2026-10-11 降噪③: 保留 tier 供补列时仍走对应档
                })
            alert_state[_PEND_KEY] = {"status": "pending_hold", "items": _new_items}
            save_alert_state(alert_state)
            print(f"[warn] 恢复消息 state={{alert:{_rec_state_alert}, 自愈类:{_rec_state_warn}}} ⇒ "
                  f"{len(_new_items)} 条入 pending 桶(下一轮/摘要补列重试)", file=sys.stderr)
except Exception as _e_rec:
    # #309 复审 F2(2026-10-26): 只加外壳, 不动恢复邮件发送/落签逻辑。
    # 异常(如 subprocess 超时)必须留痕并继续往下走 —— 否则会连带跳过本轮「状态说明」
    # 与心跳, 一次超时等于整轮静默。
    # #309 P4(2026-10-26): 这批恢复不进 pending 桶(失败部分不会重试), 日志必须带本批
    # 条数, 否则事后看不出丢了几封恢复通知。只加计数, 发送/落签语义一字不动。
    print(f"[warn] 恢复邮件发送段异常, 本轮跳过恢复发送并继续(本批 {len(_combined)} 条"
          f"恢复通知发送中断, 丢失部分不进 pending 不重试; "
          f"{type(_e_rec).__name__}: {_e_rec}): 状态说明/心跳照常", file=sys.stderr)

# S06 快照新鲜度兜底检查（2026-08-26，S06 每日重生链路第三件）：
# kelly_mode_s06_state.json 的 coverage_end 落后最近已入库交易日 >1 个交易日 →
# check_s06_freshness.py --notify 内部 defer_warning 入聚合队列（自带同状态去重防
# 15min 周期轰炸），由本脚本尾部既有 --flush-warnings 统一批发。放独立脚本+子进程调用：
# 判定逻辑可 dry 单测（--snap/--index 传构造样本），监控层只看退出码。
# 注: s06_snapshot_launchd.log 的漏跑/exit失败已被上方维度1/2 覆盖(标准开始/结束行),
# 本检查补「任务跑了但产物仍过期」的语义盲区(如 gen 成功但 index 输入断更)。
try:
    _r_s06 = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_s06_freshness.py"), "--repo", str(REPO), "--notify"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if _r_s06.returncode == 0:
        print(f"[s06] {_r_s06.stdout.strip().splitlines()[0] if _r_s06.stdout.strip() else '新鲜度 OK'}")
    elif _r_s06.returncode == 1:
        print(f"[s06] 快照过期(已 defer_warning 入聚合队列): {_r_s06.stdout.strip()[:200]}")
    else:
        print(f"[warn] s06 freshness 无法判定 rc={_r_s06.returncode}: "
              f"{(_r_s06.stdout + _r_s06.stderr).strip()[:200]}", file=sys.stderr)
except Exception as e:
    print(f"[warn] s06 freshness 检查失败(不阻塞主流程): {e}", file=sys.stderr)

# pre-upload 覆盖前备份护栏存活观测（#237 D③，2026-10-10）：
# 根因=护栏自 10-05 切桶起 100% 失败却无人察觉（失败只 print、不阻断、无观测点 ⇒ §25
# 「备份先于覆盖」实际能力 0）。判定 = R2 只读 LIST 数 pre-upload/<今日>/ 对象数，与当日
# 通道日志的结构化行对账；fail 时 check_preupload_backup.py 内部 defer_warning 入聚合队列
# （--dedup-key preupload_backup_fail[:未核销事件指纹] 6h 去重防 15min 周期轰炸；
#   2026-11-30 P3 起历史事件按 data/preupload_backup_ack.json 核销 / 默认 14 天 TTL 降级），由本脚本尾部既有
# --flush-warnings 统一批发。判据/边界见该脚本 docstring；监控层只看退出码。
# 注: 备份段挂在上传通道内部（无独立 launchd 日志），漏跑由上方维度1/2 覆盖；本检查补
# 「通道跑了但备份零落地」的语义盲区（10-05~10-09 病态形态）。
try:
    _r_pu = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_preupload_backup.py"),
         "--repo", str(REPO), "--notify"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if _r_pu.returncode == 0:
        print(f"[preupload] {_r_pu.stdout.strip().splitlines()[0] if _r_pu.stdout.strip() else 'OK'}")
    elif _r_pu.returncode == 1:
        print(f"[preupload] 覆盖前备份护栏异常(已 defer_warning 入聚合队列): {_r_pu.stdout.strip()[:200]}")
    else:
        print(f"[warn] preupload backup 无法判定 rc={_r_pu.returncode}: "
              f"{(_r_pu.stdout + _r_pu.stderr).strip()[:200]}", file=sys.stderr)
except Exception as e:
    print(f"[warn] preupload backup 检查失败(不阻塞主流程): {e}", file=sys.stderr)

# FOF 回补滞后 + 本轮覆盖率看门狗（2026-11-17 相位拆分配套）：
# 回补到点软停(rc=0)后, 「有没有欠账/欠了多久」不再靠 systemd failed 通道表达 ⇒ 独立脚本
# 读采集器自己的轮转进度(last_runs/backfill_pending_*), 主判据 = ①recent 覆盖率
# ②回补滞后 >7 个交易日; backfill_not_attempted 只可见不告警。判定逻辑可 dry 单测,
# 监控层只看退出码(同 check_s06_freshness.py 先例); --notify 走 defer_warning 入聚合队列。
# 真故障通道(recent rc=1 / 整批失败 exit 2 / 锁被占 exit 3)仍由 failed-unit + 退出码
# 通道负责, 本检查不接管、不抑制。
try:
    _r_fof = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_fof_backfill.py"),
         "--repo", str(REPO), "--notify"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if _r_fof.returncode == 0:
        print(f"[fof] {_r_fof.stdout.strip().splitlines()[0] if _r_fof.stdout.strip() else '回补 OK'}")
    elif _r_fof.returncode == 1:
        print(f"[fof] 回补滞后/覆盖率异常(已 defer_warning 入聚合队列): {_r_fof.stdout.strip()[:200]}")
    else:
        print(f"[warn] fof backfill 无法判定 rc={_r_fof.returncode}: "
              f"{(_r_fof.stdout + _r_fof.stderr).strip()[:200]}", file=sys.stderr)
except Exception as e:
    print(f"[warn] fof backfill 检查失败(不阻塞主流程): {e}", file=sys.stderr)

# 模拟交易四阶段缺日巡检（G2，2026-12-03）：
# 四个 sim timer 全部 Persistent=false（补跑关闭），漏跑/被杀只少一行 trigger_run 事件，
# 无任何消费方 ⇒ 独立脚本断言「最近交易日各阶段在账本里有 trigger_run」（DB 权威）。
# 只判「有没有跑」，业务正确性归 check_sim_trade_trigger_consistency.py / export 闸门。
# 监控层只看退出码（同 check_s06_freshness.py 先例）；--notify 按 stage 分档（2026-12-23 P0-2）：
# signal/buy_fill 缺日 → critical 直发（--tier critical + --severe，不进 23:25 摘要队列），
# sell_order/settle → warning 入聚合队列；dedup key=sim_missing_{stage}_{date}（6h 逐项去重，
# 防 15min 轮询轰炸）。
# 带 --strict（2026-12-03 F/G2 返修）：任务书口径「缺任一 stage → 非零 + 告警」——
# 非 strict 只报每个 stage 最近一个已到点交易日，监控自身停摆跨日后历史缺口会静默；
# strict 把历史欠账(WARN)也当 FAIL。生产账本实测 warn_history=0，启用不添历史告警；
# dedup 仍按 key/date 逐项 6h 去重，不会 15min 风暴。
try:
    _r_sim = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_sim_trade_days.py"),
         "--repo", str(REPO), "--notify", "--strict"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if _r_sim.returncode == 0:
        print(f"[sim-days] {_r_sim.stdout.strip().splitlines()[0] if _r_sim.stdout.strip() else '阶段齐全'}")
    elif _r_sim.returncode == 1:
        print(f"[sim-days] 四阶段缺日(signal/buy_fill critical 直发, 其余入聚合队列): "
              f"{_r_sim.stdout.strip()[:200]}")
    else:
        # P1-2(2026-12-24): rc=2 不再只是 stderr 一行 —— check_sim_trade_days 自己已按
        # 稳定键 sim_days|unobservable|{reason} critical 直发(判不了≠健康), 本行留作进程侧
        # 可见性(其余 checker rc=2 仍只打印, 不扩告警面)。
        print(f"[warn] sim-days 无法判定 rc={_r_sim.returncode}"
              "(检查器已尝试按 sim_days|unobservable 键 critical 直发,结果见 stderr): "
              f"{(_r_sim.stdout + _r_sim.stderr).strip()[:200]}", file=sys.stderr)
except Exception as e:
    print(f"[warn] sim-days 检查失败(不阻塞主流程): {e}", file=sys.stderr)

# 仿真链「业务结果」对账（P0-1，2026-12-23；#427 2026-12-24 补卖出侧）：
# 补「缺日巡检」之外的另一半——check_sim_trade_days.py 只看 trigger_run 存在、不看 payload
# 业务量。12-23 09:50 实测 trigger_run 的 signals/orders/fills 全 0 却 exit 0 = 计划有买入、
# 账本零定格零成交、系统判健康。本检查器逐标的对账「期望买入(计划)→定格 signal→成交 fill」，
# 任一环节静默缺失 → critical 直发（dedup key=sim_result_{signal|fill}_missing|date|code，6h，
# 同一天 10:05 首报后 15:20 复查不再轰炸）。自带时间门控：D 日 10:05(buy_fill 09:50+15min)
# 后才判，之前只跑上一次到点交易日，每 15min 轻量重判。监控层只看退出码（0/1/2）。
# 卖出侧（#427）：同一脚本内对账「到期卖出(sell_due_date/卖出行)→实际卖出成交→记录分类」。
# 在途(limit_pending/price_unavailable/sell_partial)与 sell_order 阶段失败(自身有告警)、
# sell_skipped_no_fill 不报；按 settle 时点分阶段：S 日 23:00 前在途/卖单阶段失败可解释，
# settle 完成后仍有有效买入且到期后 closed=0 → sim_result_sell_stuck（在途/前序失败不再
# 解释）；非持仓卡开且零记录 → sim_result_sell_missing（均 6h dedup per code）。门控
# 15:05(sell_order 14:55+10min)，之前判上一交易日、之后判当日，不与买入侧日期绑定；买入
# 期望源不可用时买入侧 rc=2，卖出侧照常判并告警。
try:
    _r_sim_result = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_sim_trade_result.py"),
         "--repo", str(REPO), "--notify"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if _r_sim_result.returncode == 0:
        print(f"[sim-result] "
              f"{_r_sim_result.stdout.strip().splitlines()[0] if _r_sim_result.stdout.strip() else '业务结果齐全'}")
    elif _r_sim_result.returncode == 1:
        print(f"[sim-result] 仿真链业务结果缺失(已 critical 直发): "
              f"{_r_sim_result.stdout.strip()[:200]}")
    else:
        # P1-2(2026-12-24): rc=2 由检查器自己按 sim_result|unobservable|{reason} 直发。
        # 注意: rc=2 只表示「买入侧无法判定」; 同一轮 --notify 里卖出侧可能已按账本
        # 直发了 sell critical(输出见 MISSING/SIM_RESULT_SELL 行), 排查时一并看。
        print(f"[warn] sim-result 无法判定 rc={_r_sim_result.returncode}"
              "(检查器已尝试按 sim_result|unobservable 键 critical 直发,结果见 stderr; "
              "卖出侧可能已单独告警): "
              f"{(_r_sim_result.stdout + _r_sim_result.stderr).strip()[:200]}",
              file=sys.stderr)
except Exception as e:
    print(f"[warn] sim-result 检查失败(不阻塞主流程): {e}", file=sys.stderr)

# 仿真链「连续空计划」可解释提醒（P1-1, 2026-12-24 #423）：
# 补「计划→定格→成交」对账之外的第三类：天天有买入信号、计划却天天为空（用户只能自己发现）。
# 判据 = 回溯 30 个交易日，取末尾「计划空（当日读 nextday_plan；历史日读 auto_trade_steps 的
# 非回填 seq1 买入行，不用快照空列表）且 signal_daily 当日买入类信号>0」连续链，链长≥3 触发，
# 正文按真实链长 + 当日 empty_reason/empty_detail（未入样 X / 降亏剔除 Y）。**notice 级（非 critical）**：
# 主题 [提示]，feishu alert 群 + 邮件双通道，dedup `sim_plan_empty_streak|{T}` 21600s。
# 脚本自门控：只在计划生成时点 22:30 后且计划 date==今天 时判（不会次日早晨重复提醒）。
# 退出码 0=无提醒/未到点 / 1=命中已提醒 / 2=无法判定（只打印不告警）。
# 超时梯度（F2,L55）：内层脚本 notify 子进程上限 60s → 本层 120s，外层必须 > 内层留梯度。
try:
    _r_plan_streak = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "check_sim_plan_streak.py"),
         "--repo", str(REPO), "--notify"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    _ps_out = _r_plan_streak.stdout.strip()
    if _r_plan_streak.returncode == 0:
        print(f"[sim-plan-streak] {_ps_out.splitlines()[0] if _ps_out else '无连续空计划'}")
    elif _r_plan_streak.returncode == 1:
        print(f"[sim-plan-streak] 连续空计划提醒已发(notice, 非 critical): {_ps_out[:200]}")
    else:
        print(f"[warn] sim-plan-streak 无法判定 rc={_r_plan_streak.returncode}: "
              f"{(_r_plan_streak.stdout + _r_plan_streak.stderr).strip()[:200]}",
              file=sys.stderr)
except Exception as e:
    print(f"[warn] sim-plan-streak 检查失败(不阻塞主流程): {e}", file=sys.stderr)

# 模拟交易账本「备份+留存」巡检（P0-5a，2026-12-24；来源 docs/ops/data-patrol-inventory-20261224.md）：
# check_sim_trade_retention.py 早已实现三层判定（R2 备份存在且 ≤2 天 / JSONL 月份连续且最新月
# 未停写 / 活库行数 ≥ 最新本地热备），但从未挂生产。备份链 21:00 才做本地热备，
# 之前判没有意义 ⇒ 本块 21:30 后才跑；每日至多一次（alert_state 键 sim_retention|daily 记当日已跑：
# 健康 rc=0 或告警已确认送达才落「已跑」，未送达则下轮重试，不让一次性门控吞掉推送失败）。
# rc=1 留存/备份异常、rc=2 无法判定 都 critical 直发（判不了≠健康），
# 检查器内 dedup key=sim_retention_{fail|unobservable}|{today} 86400（每日最多一条）。
# 超时梯度（L55）：检查器内 notify 子进程上限 60s → 本层 180s，外层 unit TimeoutStartSec=600。
try:
    _rt_gate = "sim_retention|daily"
    _rt_today = NOW.strftime("%Y%m%d")
    _rt_prev = alert_state.get(_rt_gate)
    _rt_done = isinstance(_rt_prev, dict) and _rt_prev.get("date") == _rt_today
    if not _rt_done and (NOW.hour, NOW.minute) >= (21, 30):
        _r_rt = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "check_sim_trade_retention.py"),
             "--repo", str(REPO), "--notify"],
            capture_output=True, text=True, timeout=180, check=False,
        )
        _rt_out = (_r_rt.stdout or "").strip()
        _rt_last = _rt_out.splitlines()[-1] if _rt_out else f"rc={_r_rt.returncode}"
        _rt_err = (_r_rt.stderr or "").strip()
        if _r_rt.returncode == 0:
            print(f"[sim-retention] {_rt_last}")
        else:
            # 不谎报「已直发」: 告警是否真发出以检查器 stdout 的 NOTIFY_SENT/FAILED 行为准,
            # 这里只报 rc + 末行 + stderr 尾部(traceback 等排查线索不被吞)。
            print(f"[sim-retention] 留存/备份异常或无法判定(rc={_r_rt.returncode}): {_rt_last}")
            if _rt_err:
                print(f"[sim-retention] stderr 尾部: {_rt_err.splitlines()[-1][:300]}",
                      file=sys.stderr)
        # 落「今日已跑」: 健康, 或告警确已送达(检查器打 SIM_RETENTION_NOTIFY_SENT 标记)
        if _r_rt.returncode == 0 or "SIM_RETENTION_NOTIFY_SENT" in _rt_out:
            alert_state[_rt_gate] = {"date": _rt_today, "rc": _r_rt.returncode,
                                     "at": NOW.strftime("%Y-%m-%d %H:%M:%S")}
            save_alert_state(alert_state)
        else:
            print(f"[warn] sim-retention 告警未确认送达(rc={_r_rt.returncode}), 下轮重试",
                  file=sys.stderr)
except Exception as e:
    print(f"[warn] sim-retention 检查失败(不阻塞主流程): {e}", file=sys.stderr)

# Heartbeat：每次完整跑完都更新时间戳（主控 Claude Code cron 读此文件，
# 超过 30 分钟未更新 = launchd 层可能挂了，立即提示用户）。
# 文件含时间戳 + 告警数，便于主控层判断"在跑但有告警" vs "完全没跑"。
try:
    heartbeat_path = Path("/tmp/schedule-monitor-heartbeat.txt")
    heartbeat_path.write_text(
        f"{NOW.strftime('%Y-%m-%d %H:%M:%S')}\nalerts={len(alerts)}\n",
        encoding="utf-8",
    )
except Exception as e:
    print(f"[warn] heartbeat 写入失败: {e}", file=sys.stderr)

# 2026-08-24 三级分级接线: 冲出 warning 缓冲区里到期的条目(30min 聚合窗口),
# 满窗聚合一封发出(不逐条轰炸); info 级在 notify.py 内只落盘不推送。
# 放 heartbeat 后=每轮收尾兜底 flush, 与各检查点 defer_warning 配对。
# #309 F2 P1 漏点 2(2026-10-26): 批发真发出 1 封 ⇒ 计入本轮告警邮件数。判据=notify 的
# 结构化 --result-file(status=sent/noop), 不解析日志文本; 结果文件读不到 ⇒ 保守按 1 计。
_flush_warn_rf = None
try:
    _fd_fw, _flush_warn_rf = tempfile.mkstemp(prefix="notify_flush_warn_", suffix=".json")
    os.close(_fd_fw)
    subprocess.run(
        [
            sys.executable, str(REPO / "scripts" / "notify.py"),
            "--flush-warnings",
            "--result-file", _flush_warn_rf,
        ],
        capture_output=True, text=True, timeout=120, check=False,
    )
    _ALERT_MAIL_COUNTER["sent"] += _flush_alert_mail_delta(
        _read_notify_result_status(_flush_warn_rf))
except Exception as e:
    _ALERT_MAIL_COUNTER["sent"] += _flush_alert_mail_delta("")  # 判不出 ⇒ 保守 +1
    print(f"[warn] warning 聚合 flush 失败: {e}", file=sys.stderr)
finally:
    if _flush_warn_rf:
        try:
            os.unlink(_flush_warn_rf)
        except OSError:
            pass

# #245 批2 D5(2026-10-10) 当日摘要补列兜底: monitor_recovery|pending 非空时, 逐条
# --defer-digest --digest-category recovery 补列进当日摘要 buffer(被吞的恢复在 23:25 摘要
# 出线; 摘要正文含 [恢复补列] 标注)。成功 → 从 pending 清该条; 失败 → 保留(下轮再试)。
try:
    _pend_now = alert_state.get("monitor_recovery|pending")
    _pend_now_items = ([i for i in _pend_now.get("items", []) if isinstance(i, dict)]
                       if isinstance(_pend_now, dict) else [])
    if _pend_now_items:
        _keep_items = []
        for _it in _pend_now_items:
            _subj = f"[恢复] {_it.get('task', '?')} {_it.get('keyword', '?')}"
            _bdy = (f"恢复补列: {_it.get('task', '?')} 异常关键词<{_it.get('keyword', '?')}> 已消失 "
                    f"(首次发现: {_it.get('first_seen', '?')})")
            _r_pd = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "notify.py"),
                 _subj, _bdy, "--defer-digest", "--digest-category", "recovery"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if _r_pd.returncode == 0:
                print(f"[budget-absorb] recovery 补列并入当日摘要: {_subj}")
            else:
                _keep_items.append(_it)
                print(f"[warn] recovery 补列失败, 保留待下轮: {_subj}", file=sys.stderr)
        if len(_keep_items) != len(_pend_now_items):
            if _keep_items:
                alert_state["monitor_recovery|pending"] = {"status": "pending_hold", "items": _keep_items}
            else:
                alert_state.pop("monitor_recovery|pending", None)
            save_alert_state(alert_state)
except Exception as e:
    print(f"[warn] recovery 摘要补列失败(不阻塞): {e}", file=sys.stderr)

# #245 批2 L2(2026-10-10) 摘要 flush: 冲出 alert_digest buffer 里到期的条目
# (23:25 后首轮发 1 条汇总; 隔日 stale 兜底)。flush 自身按门控: 非 23:25 且无 stale
# ⇒ 静默 no-op, 每轮调用安全。放 flush-warnings 之后、alert_meter recount 之前。
# #309 F2 P1 举一反三(2026-10-26): 摘要批发也是「真发出告警类邮件」的通道之一(23:25 那轮),
# 同样按结构化 --result-file 计入, 否则同轮 2 封(摘要 + 假「零外发」状态说明)。
_flush_dig_rf = None
try:
    _fd_fd, _flush_dig_rf = tempfile.mkstemp(prefix="notify_flush_digest_", suffix=".json")
    os.close(_fd_fd)
    _r_dig = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "notify.py"), "--flush-digest",
         "--result-file", _flush_dig_rf],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if _r_dig.returncode != 0 or "未发出" in ((_r_dig.stdout or "") + (_r_dig.stderr or "")):
        print(f"[warn] digest flush: {((_r_dig.stdout or '') + (_r_dig.stderr or '')).strip()[:200]}",
              file=sys.stderr)
    _ALERT_MAIL_COUNTER["sent"] += _flush_alert_mail_delta(
        _read_notify_result_status(_flush_dig_rf))
except Exception as e:
    _ALERT_MAIL_COUNTER["sent"] += _flush_alert_mail_delta("")  # 判不出 ⇒ 保守 +1
    print(f"[warn] digest flush 异常: {e}", file=sys.stderr)
finally:
    if _flush_dig_rf:
        try:
            os.unlink(_flush_dig_rf)
        except OSError:
            pass

# ── #309 F2(2026-10-26): 结论可见性补位(判定点在**所有外发动作之后**)────────────
# 结论行只进日志时,「结论非 OK 但本轮零告警邮件」对用户不可见 ⇒ 补一封「状态说明」。
# 判据 = _ALERT_MAIL_COUNTER["sent"](六大通道累计, 见顶部常量注释); 判定/频率保护/落签
# 全在 _maybe_send_conclusion_status_email(纯函数+依赖注入, 单测直提), 这里只注入生产
# runner(notify.py 子进程)与 save_alert_state。
def _notify_capture(cmd):
    """跑 notify.py 子进程并返回合并输出(只给状态说明邮件用, 失败由调用方兜)。"""
    _r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    _out = (_r.stdout or "") + (_r.stderr or "")
    if _out.strip():
        print(_out.strip())
    return _out


_concl_email = _maybe_send_conclusion_status_email(
    _concl, _ALERT_MAIL_COUNTER["sent"], alert_state, NOW,
    _notify_capture, save_alert_state)
if _concl_email.get("sent"):
    print(f"[{now_str}] [状态说明] 结论非 OK 且本轮零告警邮件, 已补发状态说明邮件 "
          f"(摘要 {_concl_email['digest']})")
elif _concl_email.get("reason") == "same_content_sent":
    print(f"[{now_str}] [状态说明] 同一结论内容已发过状态说明, 不重复发送")
elif _concl_email.get("reason") == "disabled":
    print(f"[{now_str}] [状态说明] 默认关闭(2026-11-24 起; 本轮不判定也不发信); "
          f"需要重开时显式设 {CONCLUSION_STATUS_EMAIL_ENV}=1")

# 2026-10-10 W1-L1 度量层：幂等重算 data/alerts/alert_daily.json（读单点台账派生，
# 跨两树写同一结果）。best-effort，失败不阻塞主流程，且**本机制自身绝不告警**。
# 时点：每轮收尾跑一次（幂等 ⇒ 重复跑无副作用）；避开盘后重任务时点
# （15:35/16:00/17:50/20:35/22:00，§14）±2min，防与 deploy/采集撞车。
_GUARDED_HHMM = ("15:35", "16:00", "17:50", "20:35", "22:00")


def _in_guarded_window(now, tol_min=2):
    for hhmm in _GUARDED_HHMM:
        h, m = (int(x) for x in hhmm.split(":"))
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if abs((now - t).total_seconds()) <= tol_min * 60:
            return True
    return False


try:
    if _in_guarded_window(NOW):
        print("[alert_meter] 盘后重任务窗口内，本轮跳过 recount")
    else:
        _r_meter = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "alert_meter.py"), "--recount"],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if _r_meter.returncode != 0:
            print(f"[warn] alert_meter recount rc={_r_meter.returncode}: "
                  f"{(_r_meter.stdout + _r_meter.stderr).strip()[:200]}", file=sys.stderr)
except Exception as e:
    print(f"[warn] alert_meter recount 失败(不阻塞): {e}", file=sys.stderr)

# 2026-11-18 admin/ops 每日告警量走势：本地幂等重算 alert_trend.json（写每棵树），
# 再带采集令牌 POST /api/ops/alert-daily（D1 历史表 → 管理员只读端点 → 手绘 SVG）。
# 口径与 alert_daily 同源（台账 group=alert；噪音判定复用 alert_noise_count.classify_rows）。
# best-effort：失败只 warn 不阻塞，本机制自身绝不告警；盘后重任务窗口同 recount 跳过。
_ALERT_TREND_URL = os.environ.get("OPS_ALERT_DAILY_URL", "https://ss.fx8.store/api/ops/alert-daily")
# 令牌来源优先级：显式 env（测试/排查口）> systemd LoadCredential 目录 > 旧 root 路径。
# 本服务以 ubuntu 运行，旧路径 /etc/trade-ops-monitor/ingest.token 是 root:root 0600，
# ubuntu 读不到（2026-11-18 审查 P0-2）；unit 已加
# LoadCredential=ops_ingest_token:/etc/trade-ops-monitor/ingest.token，由 systemd
# 管理器复制到仅本服务可读的 ${CREDENTIALS_DIRECTORY}/ops_ingest_token。
_ALERT_TREND_TOKEN_FILE = Path(
    os.environ.get("OPS_INGEST_TOKEN_FILE")
    or (str(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "ops_ingest_token")
        if os.environ.get("CREDENTIALS_DIRECTORY") else "")
    or "/etc/trade-ops-monitor/ingest.token"
)

try:
    if _in_guarded_window(NOW):
        print("[alert_trend] 盘后重任务窗口内，本轮跳过走势上报")
    else:
        # 令牌不进 argv/日志：头文件 0600 经 curl -H @file 读取，临时目录用完即删。
        # 用 /usr/bin/curl 而非 urllib：venv python 缺系统 CA 证书（同第 4 节注释）。
        with tempfile.TemporaryDirectory(prefix="ops-alert-trend-") as _td:
            _td_path = Path(_td)
            _payload_path = _td_path / "payload.json"
            # 上报体由 alert_meter 生成（build_trend_payload：6 键投影 + 只发有数据的天）。
            # 此处绝不再自行拼键/塞 no_data——2026-11-18 审查 P0-1：发送端与 worker
            # 固定键白名单漂移会让每轮 POST 恒 400 静默空转。
            _r_trend = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "alert_meter.py"), "--trend",
                 "--payload-out", str(_payload_path)],
                capture_output=True, text=True, timeout=60, check=False,
            )
            if _r_trend.returncode != 0:
                print(f"[warn] alert_meter trend rc={_r_trend.returncode}: "
                      f"{(_r_trend.stdout + _r_trend.stderr).strip()[:200]}", file=sys.stderr)
            elif not _ALERT_TREND_TOKEN_FILE.is_file():
                print(f"[alert_trend] 采集令牌文件不存在，跳过上报：{_ALERT_TREND_TOKEN_FILE}")
            else:
                _hdr = _td_path / "h"
                _hdr.write_text(
                    "Authorization: Bearer "
                    + _ALERT_TREND_TOKEN_FILE.read_text(encoding="ascii").strip()
                    + "\nContent-Type: application/json\n", encoding="ascii")
                os.chmod(_hdr, 0o600)
                _resp = subprocess.run(
                    ["/usr/bin/curl", "-sS", "--max-time", "10", "-o", os.devnull,
                     "-w", "%{http_code}", "-X", "POST", "-H", f"@{_hdr}",
                     "--data-binary", f"@{_payload_path}", _ALERT_TREND_URL],
                    capture_output=True, text=True, timeout=15, check=False,
                )
                if _resp.stdout.strip() != "200":
                    print(f"[warn] alert trend POST {_ALERT_TREND_URL} "
                          f"HTTP {_resp.stdout.strip()} rc={_resp.returncode}: "
                          f"{_resp.stderr.strip()[:160]}", file=sys.stderr)
except Exception as e:
    print(f"[warn] alert_trend 上报失败(不阻塞): {e}", file=sys.stderr)

# ============================================================
# #327 前端错误每日汇总（2026-10-31, 纯新增）
#   每日 ~23:25 窗口（±5min）拉 /api/err/stats, ≥20 条同一错误采样 → notify --severe
#   实际逻辑在 scripts/check_fe_err_stats.py（鉴权/阈值/去重/台账统一在此）。
#   仅在 23:20-23:30 窗口触发一次（避免每轮都跑; 与 R5 23:25 收尾轮同口径）。
#   不阻塞主流程: 失败只 warn, exit 0。
#   云上 systemd 调度时 REPO 已由 unit Environment 注入（同 notify/gen_schedule_stats 引用模式）。
# ============================================================
try:
    _fe_err_hhmm = NOW.strftime("%H:%M")
    if "23:20" <= _fe_err_hhmm <= "23:30":
        print(f"[{NOW_STR}] [fe-err] 23:25 窗口, 拉 /api/err/stats 汇总")
        _fe_err_args = [sys.executable, str(REPO / "scripts" / "check_fe_err_stats.py"), "--guard", "1"]
        # FE_ERR_DRY_RUN=1 时透传 --dry-run 1（单测/灰度用, 生产默认 0 真发）
        if os.environ.get("FE_ERR_DRY_RUN", "0") == "1":
            _fe_err_args += ["--dry-run", "1"]
        _r_fe = subprocess.run(_fe_err_args, capture_output=True, text=True,
                               timeout=90, check=False)
        if _r_fe.stdout:
            print(_r_fe.stdout.strip()[:600])
        # F3(审查): 守卫自身失败/状态损坏只打子进程 stderr; rc=0 也必须进主日志, 否则守卫静默死。
        _fe_err_stderr = (_r_fe.stderr or "").strip()
        if _fe_err_stderr:
            print(f"[fe-err][stderr] {_fe_err_stderr[:400]}")
        if _r_fe.returncode != 0:
            print(f"[warn] fe-err check rc={_r_fe.returncode}: "
                  f"{_fe_err_stderr[:200]}", file=sys.stderr)
except Exception as e:
    print(f"[warn] fe-err check 失败(不阻塞): {e}", file=sys.stderr)

# ============================================================
# 2026-11-30 批次2(体检 b.md P2-3): 值守事件「超期无新观测」自动关闭 + 已下线功能残留键清理。
#   · 必须在**所有 save_alert_state 之后**跑: producer 归属键由该步用 notify 共享状态锁收口,
#     否则本轮快照会把 producer 键按磁盘旧值原样写回(见 save_alert_state 的 producer 分支)。
#   · 只动状态层 + 当日摘要留痕(不即时外发); 失败只 warn, 不阻塞监控主流程。
#   · ALERT_STALE_SWEEP_DRY_RUN=1 演练; ALERT_STALE_SWEEP_DISABLE=1 在子脚本内总停用。
# ============================================================
try:
    _ss_args = [sys.executable, str(REPO / "scripts" / "alert_stale_sweep.py"),
                "--repo", str(REPO)]
    if os.environ.get("ALERT_STALE_SWEEP_DRY_RUN", "0") == "1":
        _ss_args.append("--dry-run")
    _r_ss = subprocess.run(_ss_args, capture_output=True, text=True, timeout=180, check=False)
    if _r_ss.stdout:
        print(_r_ss.stdout.strip()[:800])
    _ss_stderr = (_r_ss.stderr or "").strip()
    if _ss_stderr:
        print(f"[stale-sweep][stderr] {_ss_stderr[:400]}")
    if _r_ss.returncode != 0:
        print(f"[warn] stale-sweep rc={_r_ss.returncode}: {_ss_stderr[:200]}", file=sys.stderr)
except Exception as e:
    print(f"[warn] stale-sweep 失败(不阻塞): {e}", file=sys.stderr)
PYEOF

# 总是 exit 0：告警已发邮件，避免 launchd 因非0退出重试
exit 0
