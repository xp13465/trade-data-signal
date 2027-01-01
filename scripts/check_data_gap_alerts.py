#!/usr/bin/env python3
"""check_data_gap_alerts.py - 采集数据缺口/停更告警检测器(2026-08-27 告警兜底批)。

背景(任务台账 #103 方案A + S2 用户拍板并入):
- #103: 两处「停机>30天缺口不自愈」——上游源停发超窗口后, 恢复时若直接跳过回填会留
  永久数据洞。根治修法(#97 本尊修法 state 前沿推进)前置=版本稳定+用户启动; 当前批次
  落地的是「检测到即告警」兜底(用户拍板方向)。
  两处实体: ①etf_national_team.db etf_daily.accum_nav 增量补齐窗口 --lookback 30,
  窗口外 NULL 不再被补; ②width_history.run_recent(days=30) 写入限幅近30天, 更早缺口
  永不闭合。
- S2: 北向深缺口分轮回补(a_fund_north)推到 HKEX_BACKFILL_CAP_DAYS=210 天硬顶后放弃
  (capped_giveup, 随 feat/north-fund-gap-accumulate 上线)目前只 print 进 launchd 日志
  (锚点「已越过硬顶」)并清掉分轮 state——监控零捕获。本检测器以 DB 状态推导为主信号
  (内部断档洞 >15 天), 日志扫描为辅证实锤, 不依赖日志轮转不丢信号。

检查器(均只读生产库, 不写任何业务数据; 下列为初版九个, 后续新增 checker 11/12/13/14/15 见对应函数注释):
  north_hole          a_fund_north 内部断档洞>15天。洞+无分轮state=SEVERE(不自愈,
                      需人工 fallback1 全量); 洞+有state=WARN(分轮累积推进中, 观察)。
                      附带扫 backfill_evening 日志尾部「已越过硬顶」实锤行。
  north_stale         a_fund_north 最新日期落后>14自然日=SEVERE(采集静默失败堆积;
                      历史最长节假日断档12天(2016国庆), 14不误报)。覆盖「任务rc=0
                      但数据没进库」的静默面(进程监控抓不到)。
  etf_accum_nav_gap   etf_daily.accum_nav 窗口外 NULL(date<=today-6天, T+2净值缓冲):
                      NULL>=20行=WARN; 最老NULL>90天升级 SEVERE 措辞(成片积累,
                      人工 accum-nav 大窗回填)。少量散点(停牌日无净值, 永补不上)
                      属数据特性不告警, 防噪音。
  accum_nav_new_gap   accum_nav 当日新增缺价 diff(2026-09-06 方案 D, 拍板 B+D):
                      本次全量缺价清单 − 上版快照 = 新增缺价; 分历史回归(date<=快照
                      latest_date, 之前有价今天变缺)/ 当日新缺(该日该有价却缺)两类,
                      WARN; QDII 跨境 T+1 时滞缺价(close 有值 nav 次日公布)只记 info
                      不告警, 防每天收盘 38 条刷屏。存量 2081 条历史缺价不动不告警。
  width_freshness     宽度族(daily_metric, #103 二)单指标停更/断档:
                      GROUP_FULL(2016起全量8个id) 任一 MAX 落后组内参考>5自然日=WARN,
                      >=3个或落后>30天=SEVERE; 内部断档>15天=WARN(run_recent 窗外洞);
                      GROUP_NEW(20260612起3个新id) 只查 MAX 停更(起点演进中不查洞)。
                      附 mootdx_daily_raw 源对照(源没跟上=采集问题; 源有数宽度没算=
                      计算/upsert 问题)。
                      真实先例: a_width_zb_count/seal_rate 2026-07-21 起停更37天无人知,
                      即本检查器要抓的形态。
  kelly_coverage      交易记录「信号→交易 1:1」正向覆盖闭环(2026-09-08, 9/7 断档根治):
                      signal_daily 最近 N=5 交易日 buy 系信号 vs signal_kelly_trades.json
                      最新 signal_date 集合; 「信号有但交易无」逐条列出(日期/index_id/信号/
                      对应ETF/预计丢弃原因)。宇宙外信号跳过(universe_rules.yaml excluded
                      + board_etf_map best_etf 判定, §23.6 同源不双份维护); 未来不足
                      (signal_date=T 最近完整交易日)容差跳过。落后>=2交易日 SEVERE、
                      =1交易日 WARN(首日 WARN 降级: 全为「缺次日价」类不吓人, 连续2日
                      未恢复升 SEVERE)。9/7 断档形态: 9/4 三信号(csi_931946/sw_801010/
                      sw_801210)有信号无 trade → 命中。
  kelly_stale         交易记录产物新鲜度(双保险, 抓「时间戳新内容旧」):
                      B1 trades.json 最新 signal_date >= T-1(KELLY_BUY_NEXTDAY 次日开盘口径,
                      T-1 日信号在 T 盘后必须已入账; 9/7 断档 9/3<9/4 必命中 SEVERE);
                      B2 产物生成时刻 <=48h(判据=文件 mtime 单源; trades 自 #222 起已撤
                      generated_at 键, 旧"双源取较旧"分支恒死代码 + 文案误导, #250② 已改单源;
                      周末按最近交易日放宽; 自测 case B2new/B2stale 覆盖 mtime 单源两向);
                      B3 etf_daily accum_nav 最新日 >=T 但 trades 最新 <=T-2 → SEVERE
                      + 缺 nav 前3 ETF(QDII 513xxx 缺当日 nav 降 info)。
                      nav 最新日/次日价判定均排除盘中占位行(etf_name=etf_code 同值假数据,
                      NAV_REAL_WHERE), 盘中占位不推进到 T 不判 SEVERE(F2 返修)。
  kelly_backtest_fail backtest/deploy 链路运行证据(防「任务没跑或跑挂了旧产物还在」):
                      C1 最近成功 deploy(deploy_*.log 含「退出码=0」)距今 >2 天 → WARN;
                      C2 最新 deploy_*.log 尾部 rc 行无「退出码=0」→ WARN(最近 deploy
                      未知/失败, kelly 产物可能未刷新)。无 DB 依赖。
  fund_freshness      资金面主力净流入保鲜(2026-09-30 六源全败盲点根治#2):
                      daily_metric 表 a_fund_main(主力净流入, direct:market_fund_flow 6源串行)
                      与 a_fund_margin(两融,占同一表同样零监控)的 MAX(date) 落后最近交易日
                      >=FUND_WARN_BACK(2) 交易日 → WARN, >=FUND_SEVERE_BACK(5) → SEVERE。
                      非交易日不判(今天非交易日直接返回)。
                      真实: 2026-09-30 库 a_fund_main 停 09-17 / a_fund_margin 停 09-16
                      (落后 last_trading_day 09-30 约 8-9 交易日), 即本检查器要抓的形态——
                      backfill 16:35/21:00 槽多源全败被静默成"正常缺口"的漏网。(纯新增, 不改现有检查器)
  fund_nav_freshness  公募基金净值「前进式」保鲜(#251 must-fix-2, 2026-10-12 独立审查补位):
                      fund_daily_nav 最大「已发布真实净值日」(unit_nav IS NOT NULL) 落后最近
                      交易日 >=FUND_NAV_FRESH_LAG_SEVERE(2) 交易日 → SEVERE(正常「T+1 入图」lag<=1)。
                      病灶: #251 修复撞窗口不再写全 NULL 当日行 ⇒ checker 12 的「全 NULL 日」形态
                      不再产生, 数据源连续不发布将失去及时 severe(只剩 checker 11 的 30 天计数
                      warn, 滞后数周)。本条只新增不删旧(checker 12 原判定保留)。
                      真实日历锚点(2026-10-12 核对 data/trade_dates.txt): 10-09→10-12 =1 交易日,
                      10-08→10-12 =2 交易日(即本检查器要抓的形态)。(纯新增, 不改现有检查器)
fund_holding_freshness
                      公募季报/重仓股新鲜度(2026-11-30 体检 c.md 优化1):
                      期望季末 = 最近一个「季末后 15 个交易日披露窗口已过」的季末;
                      actual = fund_holding_stock MAX(report_date); 交易日滞后 >15 → SEVERE,
                      0<lag<=15 只记 info。真实形态: 2026-11-30 库内仍 Q2(20260630),
                      应到 Q3(20260930), lag≈61 交易日 —— Q3 季报漏采约 1 个月无告警。
                      (纯新增, 不改现有检查器; 四元组: severe/86400/data-gap/首报必达)
  ind_turn_freshness  31 行业换手率 ind_turn_* 日期同步(checker 15, 2026-11-30 体检 P2-1):
                      MAX(date) 落后最近交易日 >2 交易日 → WARN; 零行 → SEVERE; 覆盖 <31 行业
                      → WARN。17:50 core 采集时 baostock 当日日线未回补, 21:10 turnover_backfill
                      重算当日值; 本检查器兜底「重算整体停摆」。注: 「重算当次没生效」由
                      turnover_backfill.sh 的 2c 生效校验(MAX(date)==当日, warning)捕获。
                      (纯新增, 不改现有检查器)
  mustreach_deliveries/files/db  每日必达清单看门狗(checker 16/17/18, #407, 2026-12-20):
                      产物级兜底(用户拍板口径「只认最终产物在不在, 不看过程退出码」), 补主速递
                      断发 14 交易日零告警的盲区。16: A1-A5 通知类(台账 alert_ledger.jsonl
                      subject 行; deadline 已过的最近交易日 D* 连续缺失 ≥N → 告警, N=1);
                      17: B1-B4 前端产物(summary_history items[0].date / daily_brief meta.date
                      落后 N=1 severe; news mtime>6h / lab 当日 19:00 后未更新 warn);
                      18: C1-C5 采集 DB 族(MAX(date) 落后最近交易日 ≥2 severe, 跨市场假日
                      留 1 天裕量)。非交易日不判; 台账不可读走独立 warn 键 mustreach:ledger_
                      unreadable 不判全表缺失(L60 家族); 告警键 mustreach:{product} 走
                      run_alerts 每日一发+恢复, 不进 alert_state 抑制通道(设计 §4.3)。
                      设计全文: docs/ops/mustreach-watchdog-design-20261220.md
                      (纯新增, 不改现有检查器; 四元组: severe/86400/data-gap/首报必达)
volume_floor/homepage_core/cross_product_dates
                      业务数据巡逻 P0(checker 20/21/22, 2026-12-24, 依据
                      docs/ops/data-patrol-inventory-20261224.md §4.1): 补「MAX(date) 型检查
                      判健康但业务量塌陷/首页字段空/跨产物日期不一致」盲区。20 市场数据每日
                      量级下限(etf_daily T-1 行/accum_nav、index_daily、daily_metric、
                      ind_turn、signal_daily、score_daily、fund_daily_nav 行/unit_nav);
                      21 首页 overview 核心字段非空(date/scores/today.scores/signals_today);
                      22 跨产物日期一致(overview/signal_daily/score_daily/board_etf_map/
                      industry_meta/fund_score == T; nextday_plan/kelly 快照 22:30 在飞容忍)。
                      阈值全来自云上 30 交易日实测; 复用 22:35 挂载 + run_alerts 每日一发+恢复
                      (key 不带日期防伪恢复); 四元组: severe/86400/data-gap/首报必达。
industry_meta_counts/d1_sync_freshness + mustreach 17 内容下限
                      业务数据巡逻 P1(checker 23/24, 2026-12-25, 依据
                      docs/ops/data-patrol-inventory-20261224.md §4.2): 23 行业/概念产物数量下限
                      (industry-all-meta.json `index_ids==31` / `concept_ids>=91`; 新鲜度
                      last_date==T 已由 checker 22 cross_date:industry_meta 覆盖, 本节不双报);
                      24 D1 读回新鲜度(sync_meta.score_date 落后 T 超过 1 交易日 → warn; wrangler
                      只读 SELECT, 读不到走独立 unobservable 键不静默)。checker 17 的 B2/B3 同时补
                      内容下限: daily_brief.text 展平后 >=200 字符且内容层 date==T(T-1 发 warn)、
                      news_digest.date==T 且 news>=5(原来只看 meta.date/mtime, 空正文/空数组/
                      旧 date 被 touch 均判健康)。
                      阈值来源: 云上 2026-12-24/12-25 实测 + 本机 2026-11-05/11-06 实测(见常量注释);
                      复用 22:35 挂载 + run_alerts 每日一发+恢复; 四元组: warn/severe 分层, 86400, data-gap。
fund_score_dual      fund_score 兜底前缀 data/ 与规范前缀 fund_score/ 同日对账(checker 25, #438,
                      2026-12-25, 依据 docs/ops/cf-fallback-staleness-20261225.md): 两前缀
                      fund_score_top.json 的 date 不等 → severe(data_gap:fund_score_dual, 不带日期);
                      任一读不到/缺 date → 独立 unobservable warn。补三站一致性审计抓不到的盲区
                      (同 key 旧对象三腿恒一致通过; 本项比两个不同前缀)。写侧由 cmd_upload_fund_score
                      双写(唯一写者)保证同日; 四元组: severe/86400/data-gap/首报必达。
thsc_collect_fail    同花顺概念指数主链采集失败看门狗(checker 26, #467, 2026-12-31, 依据
                      docs/ops/thsc-silent-fail-rca-20261231.md §4-P2): 当日 collect_log 中
                      thsc_ 概念最新状态 warn/error 计数 ≥5 → 一条 warn(data_gap:thsc_collect_fail,
                      不带日期防伪恢复; 每概念取最新一条与前端 collect_health 同口径); 库缺失/
                      读失败 → 独立 env/unobservable warn 不静默(L60)。补四层守卫全绿的静默退化
                      盲区; 四元组: warning/86400/data-gap/首报必达。

输入依赖(新增 6/7/8 检查器):
  - {repo}/data/sentiment.db  signal_daily(候选信号源, 与 signal_kelly_backtest.py L1089 同源)
  - {repo}/static-site/data/signal_kelly_trades.json(交易记录产物, 72MB; 回退 {repo}/data/)
  - {repo}/config/universe_rules.yaml(excluded_categories, §23.6 单一事实源)
  - {repo}/static-site/data/board_etf_map.json(best_etf 宇宙判定, _build_best_etf 同款)
  - {repo}/data/etf_national_team.db(B3/B3 丢弃原因: etf_daily 次日价)
  - {repo}/data/logs/deploy_*.log(C1/C2, deploy.sh 成功行「deploy.sh 结束 ... 退出码=0」)

复现命令(开发验证): .venv/bin/python scripts/check_data_gap_alerts.py --repo /Users/linhuichen/code/trade-data --dry-run
实现规格: docs/kelly/analysis/monitor-trades-stall-rootfix-20260908.md §4

告警出口(复用 scripts/notify.py 既有通道, 不另起炉灶):
- SEVERE → notify.py --severe(邮件 + data/alerts/latest.md 覆盖式); WARN → notify.py
  普通 [告警] 邮件(对齐 detect_intraday_anomaly 提示性用法); info 只打日志。
- dedup: data/alerts/data_gap_alert_state.json 同 key 每自然日只发一次; 本轮连 info 级
  同源条目都没有(问题真正消失)才发一封 [恢复] 并清 key——低增长落回 info 观察档不算
  恢复(内审 F1 返修: 防止「还在涨但低于阈值」被误报已恢复)。state 写盘原子化
  (tmp+replace, 对照 alert_ack.py 先例; 内审 F2 返修)。人工确认: 复用
  data/alert_state.json 的 acknowledged 字段(alert_ack.py <key> 确认后 24h 免打扰,
  与 schedule_monitor 维度⑨ 契约一致)。

调度: launchd com.trade.check-data-gap 工作日 22:35(21:40 overfit 后/22:00 信号邮件后
35min 错峰, 23:00 安全窗前); bash 包装 scripts/check_data_gap_alerts.sh 出标准开始/结束
行, 供 gen_schedule_stats standard 模式与 schedule_monitor 漏跑检查直读(同 overfit_monitor
先例, 防检测器自身静默挂掉成新盲区)。

用法:
  python scripts/check_data_gap_alerts.py                  # 生产检测+按需发告警
  python scripts/check_data_gap_alerts.py --dry-run        # 只打印 findings 不发送
  python scripts/check_data_gap_alerts.py --repo <path>    # 指定仓根(测试注入)
  python scripts/check_data_gap_alerts.py --self-test      # two-way 自测(临时库注入)
"""
from __future__ import annotations

import argparse
import bisect
import gzip
import json
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源
import sqlite3
import ssl
import statistics
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

# checker 25(#438)HTTP 拉两前缀用: macOS 自带证书链不全, 有 certifi 用 certifi, 无则系统证书
try:
    import certifi
    _HTTP_SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _HTTP_SSL_CTX = ssl.create_default_context()

# 供 import app.collector.nav_placeholder_defense(判定单一来源, F2 根治: 三处防御共用)
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))  # trade/scripts/
_ROOT_DIR = os.path.dirname(_SCRIPT_DIR)                  # trade/
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
from app.collector.nav_placeholder_defense import CANDIDATE_WHERE, is_placeholder_row, trading_gap_between  # noqa: E402
from util_atomic import atomic_write_json  # noqa: E402  (原子写公共模块, 2026-09-22 非 kelly 链路统一)
from notify_sent import notify_sent  # noqa: E402  (#241 同族: notify 真发出判据唯一实现, 不看 rc)
from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)

DEFAULT_REPO = Path(os.environ.get("REPO") or data_root())  # 未设 REPO 时按布局派生数据根, 禁止写死机器路径
REPO = DEFAULT_REPO  # --repo 可覆盖(见 main)

# ── 阈值常量(来源注释: 全部有实测/出处依据) ──
NORTH_HOLE_DAYS = 15        # a_fund_north 内部断档洞阈值; 实测历史最大节假日断档12天(2016国庆), 15 留余量不误报
NORTH_STALE_DAYS = 14       # a_fund_north 最新日期落后阈值; 长假断档11天<14 不误报
ACC_NAV_MAX_AGE = 6            # accum_nav NULL 视为「窗口外」的年龄: T+2 净值发布缓冲再富余, >6 天前仍 NULL=补齐通道盖不到
ACC_NAV_NULL_GROW_ALERT = 10   # 基线增量告警线: 存量(≈376行历史特性)无害, 超基线 +10 行=成片回归/补齐通道坏
ACC_NAV_GROW_SEVERE = 50       # 单轮增长超此行数升级 SEVERE
WIDTH_LAG_DAYS = 5          # 宽度族单指标 MAX 落后组内参考的容忍(3交易日≈5自然日)
WIDTH_LAG_SEVERE_DAYS = 30  # 落后超此天数升级 SEVERE(真停更, 对齐「停机>30天」语义)
WIDTH_SEVERE_MIN_N = 3      # 落后容忍内但同时 >=此数个指标落后也升级 SEVERE(族级退化)
WIDTH_HOLE_DAYS = 15        # 宽度族内部断档阈值(同 NORTH_HOLE_DAYS 口径; 预扫全史无>15洞)
# north 深缺口分轮 state 文件名(与 app/collector/direct.py _NORTH_BACKFILL_STATE 对齐)
NORTH_STATE_FILE = "north_fund_backfill_state.json"
# capped_giveup print 锚点(direct.py deep_cap 分支; 该机制上线前日志中不存在属正常)
CAP_GIVEUP_ANCHOR = "已越过硬顶"
# 北向采集 print 落点(backfill_metrics.sh 由 backfill_evening 任务跑 direct 指标)
NORTH_LOG_CANDIDATES = ["backfill_evening_launchd.log", "backfill_evening_launchd.err"]

# 宽度族指标清单(与 app/collector/width_history.py 写入 id 对齐; 改宽度指标清单须同步此处)
WIDTH_GROUP_FULL = [  # 20160104 起全量(起点一致, 可查洞)
    "a_width_zt_count", "a_width_dt_count", "a_width_zb_count", "a_width_seal_rate",
    "a_width_up_count", "a_width_down_count", "a_amount", "a_up_down_ratio",
]
WIDTH_GROUP_NEW = [  # 20260612 起新增(起点演进中, 只查停更不查洞)
    "a_width_daban_premium", "a_width_max_lianban", "a_width_zhaban_rate",
]
WIDTH_NEW_START = "20260612"  # GROUP_NEW 预期起点(未到起点的行不算落后)

# 资金面主力净流入保鲜检查器(checker 9, 2026-09-30 六源全败盲点根治#2)
# a_fund_main=主力净流入(direct:market_fund_flow 6源串行兜底); a_fund_margin=两融(占同一表同样零监控)。
# 落后最近交易日 >=FUND_WARN_BACK → WARN, >=FUND_SEVERE_BACK → SEVERE。
FUND_IDS = ["a_fund_main", "a_fund_margin"]
FUND_WARN_BACK = 2        # 落后 >=2 交易日 → WARN(16:35/21:00 兜底槽都没补回, 已达 2 个交易日的容忍)
FUND_SEVERE_BACK = 5      # 落后 >=5 交易日(约一周) → SEVERE(真停更堆积)

# ── 交易记录断档监控常量(2026-09-08, 设计 docs/kelly/analysis/monitor-trades-stall-rootfix-20260908.md §4) ──
KELLY_COVERAGE_BACK = 5       # 覆盖检查回溯窗口: 最近 N 个已生成信号的交易日
KELLY_SEVERE_BACK = 2         # 落后 >=2 交易日仍无 trade → SEVERE(连续断档)
KELLY_WARN_BACK = 1           # 落后 =1 交易日 → WARN(首日, 次日定价窗内不吓人)
KELLY_STALE_MAX_H = 48        # B2: 产物 mtime 距今上限(自然小时; 周末按交易日放宽; 判据单源见 B2 段注释)
KELLY_FAIL_MAX_DAYS = 2       # C1: 最近成功 deploy(deploy_*.log 含「退出码=0」)距今上限(自然日)
KELLY_TRADES_FILE = "signal_kelly_trades.json"
KELLY_FREEZE_FILE = "signal_kelly_etf_freeze.json"
KELLY_DEPLOY_OK_ANCHOR = "退出码=0"   # deploy.sh L799 成功行锚点: 「=== deploy.sh 结束 ... 退出码=0 ===」
KELLY_C2_GRACE_MIN = 30        # 改动9(2026-09-29): C2 对「最新 deploy 日志 mtime 距今 <30min」跳过
                               # (deploy 定时任务 17:50 起, 18:00 检查时 deploy 可能仍在跑/刚结束尚未写成功行,
                               # 此时 C2 尾行无「退出码=0」是正常的, 等下一轮再判, 防盘后 deploy 期间误报)
# 盘中占位行特征: etf_daily 写入的同值假数据行(etf_name=etf_code, accum_nav/open 全同值, close=NULL),
# 不算真实价格 —— 所有「覆盖源推进日 / 次日价齐」判定必须排除(设计 §4.1: 覆盖源推进到 T 收盘价齐才判档)。
# 已收盘日(9/4/9/7)占位=0 行; 盘中(9/8 实测 1540 行)占位经此条件过滤后 nav 最新日回落至上一收盘日。
NAV_REAL_WHERE = "etf_name <> etf_code"


def _jd(d: str) -> int:
    """YYYYMMDD → 序数 int(非法串返回 0)。"""
    try:
        return datetime.strptime(str(d)[:8], "%Y%m%d").toordinal()
    except Exception:
        return 0


def _d8(v) -> str:
    """日期字段归一化为 YYYYMMDD(兼容 '2026-12-25' / '20261225' / int; 非法返回 '')。

    产品间日期格式不统一: industry-all-meta/signal_daily 用 YYYYMMDD,
    news_digest/news 归档用 YYYY-MM-DD —— 直接 str()[:8] 会把 '2026-12-' 当日期
    (2026-12-25 实测 news_digest.date 即连字符格式), 故先剔除非数字。
    """
    digits = "".join(ch for ch in str(v or "") if ch.isdigit())
    return digits[:8] if len(digits) >= 8 else ""


def _brief_text_blob(text) -> str:
    """把 daily_brief.text(dict/list/str)展平成字符串, 用于「正文非空」下限判定。

    真实形态是 dict{review,trend,watch,risk,note}(2026-12-24 云上/11-05 本机实测),
    len(dict) 只有 4-5, 不能直接当正文字数 —— 必须把值拼起来再量。
    """
    if isinstance(text, str):
        return text
    if isinstance(text, dict):
        return "\n".join(_brief_text_blob(v) for v in text.values())
    if isinstance(text, (list, tuple)):
        return "\n".join(_brief_text_blob(v) for v in text)
    return "" if text is None else str(text)


def _find_holes(dates: list[str], hole_days: int) -> list[tuple[str, str, int]]:
    """排序日期串列表里找相邻断档 >hole_days 自然日的洞, 返回 [(前日期, 后日期, 断档天数)]。"""
    ds = sorted({str(d) for d in dates if d and len(str(d)) >= 8})
    holes = []
    for a, b in zip(ds, ds[1:]):
        ja, jb = _jd(a), _jd(b)
        if ja and jb and jb - ja > hole_days:
            holes.append((a, b, jb - ja))
    return holes


class Finding:
    """单条告警发现。key 用于 dedup/ack, level∈{info,warn,severe}。"""

    def __init__(self, key: str, level: str, title: str, detail: str):
        self.key, self.level, self.title, self.detail = key, level, title, detail


def _q1(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> tuple:
    row = conn.execute(sql, params).fetchone()
    return row if row else ()


# ── checker 1+2: 北向 a_fund_north(S2 + 静默失败面) ──

def check_north(repo: Path, today: datetime) -> list[Finding]:
    out: list[Finding] = []
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return [Finding("data_gap:north", "warn", "北向检测跳过(主库缺失)",
                        f"{db} 不存在, north 检查未执行(环境异常)")]

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        dates = [r[0] for r in conn.execute(
            "SELECT DISTINCT date FROM daily_metric WHERE metric_id='a_fund_north' ORDER BY date")]
    finally:
        conn.close()
    mx = dates[-1] if dates else ""

    # checker north_stale: 保鲜(最新日期落后; 抓「任务 rc=0 但数据没进库」静默面)
    if mx:
        lag = _jd(today.strftime("%Y%m%d")) - _jd(mx)
        if lag > NORTH_STALE_DAYS:
            out.append(Finding(
                "data_gap:north_stale", "severe",
                f"北向资金 a_fund_north 已 {lag} 天未更新",
                f"最新数据日 {mx}, 距今 {lag} 自然日(阈值 {NORTH_STALE_DAYS})。<br>"
                f"影响: 首页情绪分/北向展示读到旧数据, AI 宏输入滞后。<br>"
                f"日志: {repo}/data/logs/backfill_evening_launchd.log<br>"
                f"建议: 任务 rc=0 也可能静默没写库(东财封禁+fallback 均挂时仅 print); "
                f"查最近一轮 backfill_evening 日志 [a_fund_north] 段, 必要时手动补采。"))

    # checker north_hole: 内部断档洞(不自愈缺口; capped_giveup 的 DB 可观测等价信号)
    holes = _find_holes(dates, NORTH_HOLE_DAYS)
    if holes:
        holes_txt = "; ".join(f"{a}→{b} 缺{d}天" for a, b, d in holes[:5])
        state_p = db.parent / NORTH_STATE_FILE
        state_on = state_p.exists()
        state_txt = ""
        if state_on:
            try:
                st = json.loads(state_p.read_text(encoding="utf-8"))
                state_txt = f"前沿 {st.get('earliest_covered', '?')}(updated_at {st.get('updated_at', '?')})"
            except Exception:
                state_txt = "state 文件存在但不可读"
        # 日志实锤扫描: capped_giveup print 只进 launchd 日志(state 已被清, 无持久化标记)
        log_hit = _scan_cap_giveup_log(repo)

        if state_on and not log_hit:
            out.append(Finding(
                "data_gap:north_hole", "warn",
                f"北向 a_fund_north 存在 {len(holes)} 处深缺口(分轮回补推进中)",
                f"洞: {holes_txt}。<br>分轮 state 在({state_txt}), 回补机制每轮向前推进属正常; "
                f"若数日无推进或逼近 210 天硬顶将升级为放弃告警。"))
        else:
            ev = f"<br>日志实锤: {log_hit}" if log_hit else \
                 "<br>日志尾部未见「已越过硬顶」行(可能为历史洞或日志已轮转)。"
            out.append(Finding(
                "data_gap:north_hole", "severe",
                f"北向 a_fund_north 深缺口不自愈({len(holes)} 处断档>{NORTH_HOLE_DAYS}天, 分轮已放弃/未推进)",
                f"洞: {holes_txt}。<br>影响: 该区间北向数据永久缺失, 情绪分历史/AI宏回测口径留洞。"
                f"{ev}<br>日志: {repo}/data/logs/backfill_evening_launchd.log<br>"
                f"建议: 人工兜底=东财 fallback1 全量回填或手动补采; 长期=#97 state 前沿推进修法"
                f"(pending #103 等用户启动)。"))
    return out


def _scan_cap_giveup_log(repo: Path) -> str:
    """扫北向采集日志尾部找 capped_giveup 实锤行, 返回证据文本(无=空串)。"""
    log_dir = repo / "data" / "logs"
    for name in NORTH_LOG_CANDIDATES:
        p = log_dir / name
        # #234 甲5(2026-10-10): 容忍日志被 gzip(.log 缺失 → 回退同名 .log.gz)。
        if not p.exists():
            _gz = p.with_name(p.name + ".gz")
            p = _gz if _gz.exists() else p
        if not p.exists():
            continue
        try:
            if p.suffix == ".gz":
                # gzip 无法 seek 尾部, 解压全量后取末 512KB(归档日志已不再增长)
                with gzip.open(p, "rb") as f:
                    tail = f.read()[-512 * 1024:].decode("utf-8", errors="replace")
            else:
                size = p.stat().st_size
                with open(p, "rb") as f:
                    f.seek(max(0, size - 512 * 1024))  # 只读尾部 512KB 防大文件
                    tail = f.read().decode("utf-8", errors="replace")
            hits = [ln.strip() for ln in tail.splitlines() if CAP_GIVEUP_ANCHOR in ln]
            if hits:
                return hits[-1][:300]
        except Exception:
            continue
    return ""


# ── checker 3: etf_daily.accum_nav 窗口外 NULL(#103 一) ──

def check_etf_accum_nav(repo: Path, today: datetime,
                        baseline: dict | None = None) -> tuple[list[Finding], dict | None]:
    """#103 一: accum_nav 窗口外 NULL 监控(**基线增量口径**)。

    生产实况: 全史窗口外 NULL 存量≈376 行(2012 起, 含早年缺净值/停牌日特性),
    属无害存量——若按绝对值告警=每天一封噪音邮件永不恢复。本检查锚定存量基线
    (首日自动建档, 存 alerts state), 只对**超出基线的增长**(成片回归/补齐通道坏掉)
    告警, 对齐 #103「检测缺口不自愈扩大」的本意。
    返回 (findings, new_baseline_or_None)。
    """
    db = repo / "data" / "etf_national_team.db"
    if not db.exists():
        return ([Finding("data_gap:etf_accum_nav_gap", "warn", "ETF累计净值检测跳过(库缺失)",
                        f"{db} 不存在, 未检测(环境异常)")], None)
    cutoff = (today - timedelta(days=ACC_NAV_MAX_AGE)).strftime("%Y%m%d")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        n, oldest = _q1(conn, "SELECT COUNT(*), MIN(date) FROM etf_daily "
                              "WHERE accum_nav IS NULL AND date <= ?", (cutoff,))
        n = int(n or 0)
    finally:
        conn.close()
    cur_base = {"count": n, "oldest": str(oldest or ""), "set_at": today.strftime("%Y-%m-%d")}
    if n == 0:
        return ([], cur_base if not baseline else baseline)
    oldest = str(oldest or "?")

    # 首轮运行: 建档不发告警(info 说明), 下轮起才有可比基线
    if not baseline or "count" not in baseline:
        return ([Finding(
            "data_gap:etf_accum_nav_gap", "info",
            f"ETF 累计净值窗口外 NULL 存量基线建档: {n} 行(最老 {oldest})",
            f"首日锚定存量基线(历史存量属无害, 见告警批报告); 此后只对超出基线 "
            f"+{ACC_NAV_NULL_GROW_ALERT} 行的增长告警(#103 方案A: 停机超窗留下的洞不再自动补齐,"
            f"扩容才是事故)。")], cur_base)

    growth = n - int(baseline.get("count", n))
    if growth <= 0:
        return ([], baseline)
    if growth < ACC_NAV_NULL_GROW_ALERT:
        return ([Finding(
            "data_gap:etf_accum_nav_gap", "info",
            f"ETF 累计净值窗口外 NULL 增长 +{growth}(基线 {baseline['count']} → {n}, 低于告警线)",
            f"少量增长多为当日停牌等特性, 达 +{ACC_NAV_NULL_GROW_ALERT} 行升级告警。")], baseline)

    base_oldest = str(baseline.get("oldest") or "?")
    tail = (f"最老 NULL {oldest}(较基线最早 {base_oldest} 更老), 缺口向更深历史蔓延, 属成片积累需人工大窗回填。"
            if _jd(oldest) and _jd(base_oldest) and _jd(oldest) < _jd(base_oldest)
            else f"最老 NULL {oldest}。")
    return ([Finding(
        "data_gap:etf_accum_nav_gap",
        "severe" if growth >= ACC_NAV_GROW_SEVERE else "warn",
        f"ETF 累计净值(accum_nav)窗口外缺口扩大 +{growth} 行({baseline['count']}→{n})",
        f"增量补齐通道 accum-nav --lookback 30 只盖近30天, 窗口外 NULL 不会被自动补齐"
        f"(#103 方案A); 本轮超出存量基线 {baseline['count']} 行, 为新增不自愈缺口。{tail}<br>"
        f"影响: 受影响 ETF 收益率/TE 前复权口径缺净值。<br>"
        f"日志: {repo}/data/logs/etf_national_team_launchd.log<br>"
        f"建议: 手动兜底 `python -m app.collector.etf_national_team accum-nav --lookback <更大天数>`; "
        f"根治=#103 本尊修法(state 前沿推进, 等用户启动)。")], cur_base)


# ── checker 5: accum_nav 当日新增缺价 diff(2026-09-06 方案 D, 拍板 B+D) ──
# 与 checker 3(check_etf_accum_nav)互补: 3 看「在全史窗口外 NULL 存量 vs 基线」的累计增长,
# 本 check 看「当日新增缺价」= 本次全量缺价清单 − 上版快照 的补集(历史存量 2081 条不动不告警)。
# QDII 跨境 ETF(T+1 净值时滞, 当日 close 有值但 nav 未公布)属正常现象, 次日自然补齐,
# 从告警剔除只记 info(2026-09-06 分析报告「20260904 的 38 条全部为跨境 QDII」证明)。
QDII_NAME_HINTS = ("纳指", "标普", "纳斯达克", "中概", "德国", "法国", "道琼", "日经",
                   "美国", "沙特", "巴西", "东南亚", "新经济", "教育", "油气", "亚太", "恒生",
                   "东南亚科技", "跨境", "QDII")
ACC_NAV_GAP_KEY = "data_gap:accum_nav_new_gap"


def _is_qdii(name: str) -> bool:
    """按 ETF 名称特征识别跨境 QDII(QDII 净值 T+1 时滞属正常, 缺价不告警)。"""
    n = name or ""
    return any(h in n for h in QDII_NAME_HINTS)


def check_accum_nav_new_gap(repo: Path, today: datetime,
                            prev_gap: dict | None = None) -> tuple[list[Finding], dict]:
    """方案 D: 当日新增缺价 diff 告警(不补历史, 存量 2081 条不动)。

    口径: 缺价 = etf_daily 该 (etf_code, date) 行 accum_nav IS NULL(直接读主库)。
    本次清单 − 上版快照 = 当日新增缺价, 内容分两类:
      ①历史回归(date <= 快照 latest_date): 之前该 ETF 该日有价, 现在变缺 → 数据异常(污染/回退);
      ②当日新缺(date > 快照 latest_date): 该日新采集, 有交易记录但 nav 未出。
    QDII 跨境缺价(T+1 时滞)降 info 观察不告警, 防每天收盘刷屏。
    快照存 extra_state 下划线键 _accum_nav_gap_snapshot(恢复循环跳过, 不参与 dedup)。
    返回 (findings, new_snapshot); 返回的快照每轮都应在 run 层 merge 进 extra_state。
    """
    db = repo / "data" / "etf_national_team.db"
    if not db.exists():
        return ([Finding(ACC_NAV_GAP_KEY, "warn", "ETF累计净值检测跳过(库缺失)",
                        f"{db} 不存在, 未检测(环境异常)")], {})

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        rows = conn.execute(
            "SELECT etf_code, etf_name, date FROM etf_daily WHERE accum_nav IS NULL").fetchall()
        latest = conn.execute("SELECT MAX(date) FROM etf_daily").fetchone()[0] or ""
    finally:
        conn.close()

    # 全量缺价清单 {etf_code: set(date)} + 最新日期(此快照时刻的库内容)
    gap_map: dict[str, set[str]] = {}
    qdii_codes: set[str] = set()
    pair_name: dict[tuple[str, str], str] = {}
    for code, name, d in rows:
        gap_map.setdefault(code, set()).add(d)
        pair_name[(code, d)] = name or code
        if _is_qdii(name):
            qdii_codes.add(code)
    new_snapshot = {
        "set_at": today.strftime("%Y-%m-%d"),
        "latest_date": latest,
        "gap": {k: sorted(v) for k, v in gap_map.items()},
        "qdii_codes": sorted(qdii_codes),
    }

    # 首轮: 无快照 → 只建档 info, 不告警(同 checker 3 先例)
    if not prev_gap or "gap" not in prev_gap:
        n = len(rows)
        return ([Finding(
            ACC_NAV_GAP_KEY, "info",
            f"ETF 累计净值缺价清单快照建档: {n} 条缺价(最新库日 {latest or '-'})",
            f"首日锚定缺价快照(历史存量 2081 条缺价不动, 见 2026-09-06 分析和方案 B)。"
            f"此后只对「当日新增缺价」告警(QDII 跨境 T+1 时滞正常缺价只记 info)。")], new_snapshot)

    prev_latest = str(prev_gap.get("latest_date") or "")
    prev_gap_map = prev_gap.get("gap") or {}
    # 新增 diff = 本次清单 − 上版清单 的补集
    new_items: list[tuple[str, str, str]] = []  # (etf_code, etf_name, date)
    for code, dates in gap_map.items():
        prev_dates = set(prev_gap_map.get(code, []))
        for d in sorted(dates - prev_dates):
            new_items.append((code, pair_name.get((code, d), code), d))

    if not new_items:
        return ([], new_snapshot)

    # 分类: 历史回归 vs 当日新缺 + QDII 豁免
    regress, fresh, qdii = [], [], []
    for code, name, d in new_items:
        if code in qdii_codes:
            qdii.append((code, name, d))
        elif prev_latest and _jd(d) <= _jd(prev_latest):
            regress.append((code, name, d))
        else:
            fresh.append((code, name, d))

    # 2026-09-29 告警降噪(改动8): fresh(当日新缺)细分为「近端时滞」vs「真断供」。
    # 当日/近端新缺(A 股 ETF 净值晚间/次日发布, 22:35 检查时当日 nav 未入库属正常时滞,
    # 09-28 227 条含 512660 军工等, 次日自然补齐) → 降 info;
    # 只有 fresh 中 date 相对最近完整交易日 T 落后 >=KELLY_SEVERE_BACK(2) 交易日仍缺
    # = 真净值采集断供 → 保留 WARN。QDII 名称豁免(qdii_codes)逻辑不变。
    fresh_info, fresh_warn = [], []
    _today_str = today.strftime("%Y%m%d")
    for code, name, d in fresh:
        _lag = _trading_days_gap(repo, d, _today_str)
        if _lag >= KELLY_SEVERE_BACK:
            fresh_warn.append((code, name, d))
        else:
            fresh_info.append((code, name, d))

    # P0-1 修复(2026-09-29 复审 FAIL 实锤): fresh_info 的 (code,date) 不得写进快照 gap。
    # 原实现全量写快照 → 断供项被吸收: 下次 diff 时它已在 prev 清单, 永不再作为新增评估,
    # 「>=2 交易日仍缺」路径被永久吞掉(真断供当天降 info 后就静默)。
    # 剔除后它们下轮仍出现在 new_items(prev 无此条), 随 today 推进 _trading_days_gap 自然
    # 达到 KELLY_SEVERE_BACK → 真断供必能 WARN(1 天后转回归/2 天后 fresh_warn, 两条路都通)。
    # 保留空列表不删 key: 防 key 消失致下轮 prev_dates=set() 把历史缺价全量误判新增回归。
    if fresh_info:
        _drop = {(c, d) for c, _, d in fresh_info}
        new_snapshot = {
            **new_snapshot,
            "gap": {
                code: sorted(od for od in dates if (code, od) not in _drop)
                for code, dates in gap_map.items()
            },
        }

    out: list[Finding] = []
    if qdii:
        out.append(Finding(
            ACC_NAV_GAP_KEY, "info",
            f"ETF 累计净值新增 {len(qdii)} 条 QDII 跨境时滞缺价(正常, 不告警)",
            f"QDII T+1 净值时滞: 当日 close 有值但 nav 次日公布, 属正常现象, 不告警不处理。"
            f"例: {'; '.join(f'{c} {n}@{d}' for c, n, d in qdii[:5])}。"))

    bad = regress + fresh_warn
    # 改动8(2026-09-29): 全部当日新缺均近端时滞(无真断供, regress 也没有) → 只记 info,
    # 不推 WARN(次日自然补齐; 09-28 227 条当日净值时滞刷屏场景根治)。
    if not bad:
        if fresh_info and not regress:
            out.append(Finding(
                ACC_NAV_GAP_KEY, "info",
                f"ETF 累计净值当日新缺 {len(fresh_info)} 条(净值时滞, 次日自然补齐, 不告警)",
                f"对比 {prev_latest or '-'} 快照, 新增缺价均为当日/近端(A 股 ETF 净值晚间/次日发布, "
                f"22:35 检查时当日 nav 未入库属正常时滞, 2026-09-29 告警降噪)。"
                f"次日仍缺将自然进入下次新增 diff 或回归告警。"
                f"例: {'; '.join(f'{c} {n}@{d}' for c, n, d in fresh_info[:6])}。"))
        return (out, new_snapshot)

    regress_txt = ("; ".join(f"{c} {n}@{d}" for c, n, d in regress[:6])) if regress else "无"
    fresh_txt = ("; ".join(f"{c} {n}@{d}" for c, n, d in fresh_warn[:6])) if fresh_warn else "无"
    impact_note = ("影响=0 口径: 缺价日发生在已交易时段且无持仓依赖则不影响信号与回测"
                   "(2026-09-06 分析三重交叉实证: 历史缺价日∩信号日∩强平日=0); "
                   "若新增缺价日命中信号日/强平日, 属需要人工介入的真事故。")
    detail = (f"对比 {prev_latest or '-'} 快照, 新增缺价 {len(bad)} 条:"
              f"<br>① 历史回归(之前有价今天变缺): {len(regress)} 条 — {regress_txt}"
              f"<br>② 当日新缺已落后>=2交易日仍缺(净值采集断供): {len(fresh_warn)} 条 — {fresh_txt}"
              f"<br>另有近端时滞 {len(fresh_info)} 条 + QDII 跨境时滞 {len(qdii)} 条(info)。<br>{impact_note}"
              f"<br>建议: 回退/污染类先查 etf_national_team 采集是否覆盖该日该代码; "
              f"持续出现走 accum-nav --lookback 补采。")
    out.append(Finding(
        ACC_NAV_GAP_KEY, "warn",
        f"ETF 累计净值新增缺价 {len(bad)} 条(回归 {len(regress)} / 真断供 {len(fresh_warn)})",
        detail))
    return (out, new_snapshot)


# ── checker 5b: etf_daily 占位残留混合行(2026-09-08 P0 事故根因防御) ──
# 事故: 盘中全市场占位行(accum_nav=1.5/open=1.49 同值假数据, etf_name=etf_code, close NULL)
# 被盘后 backfill 覆盖成「真实名+真实close+残留1.5」混合行(etf_name<>etf_code 且 close 有值
# 但 accum_nav 仍=1.5)。该混合行穿透所有现有检测(NAV_REAL_WHERE=etf_name<>etf_code 只排纯
# 占位行, 混合行 etf_name 已真实), 回测 current_price 取该日 1.5 虚高收益率 80%+。
# 本检查: 命中即 SEVERE(数据污染, 需人工介入/backfill 覆盖), 不可豁免。

NAV_PLACEHOLDER_KEY = "data_gap:nav_placeholder_residue"


def check_nav_placeholder_residue(repo: Path, today: datetime) -> list[Finding]:
    """检测 etf_daily 占位残留混合行(真实名 + 残留 accum_nav=1.5)。

    判定(单一来源 app/collector/nav_placeholder_defense.is_placeholder_row):
    accum_nav≈1.5 且与前后交易日不连续(孤立跳变到 1.5)= 占位残留污染。
    open=1.49 只作辅助线索不作必要条件(9/8 backfill 已把 open 全覆盖成真实值,
    真残留 open 无一等于 1.49)。真实 1.5 平滑行(588930@20260908 / 159303@20260721
    前后连续)不命中。
    纯占位行(etf_name=etf_code)不在本检查范围(CANDIDATE_WHERE 已排除, 属正常盘中占位)。
    """
    db = repo / "data" / "etf_national_team.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    hits: list[tuple[str, str]] = []
    try:
        # 候选 = 单哨兵 accum_nav=1.5 + 真实名(CANDIDATE_WHERE 单一来源), 最终判定走 Python
        cands = conn.execute(
            "SELECT etf_code, date FROM etf_daily WHERE " + CANDIDATE_WHERE +
            " ORDER BY etf_code, date").fetchall()
        if cands:
            codes = sorted({c for c, _ in cands})
            seq_by_code: dict[str, list[tuple[str, float]]] = {}
            for i in range(0, len(codes), 500):  # SQLite IN 占位符上限
                batch = codes[i:i + 500]
                placeholders = ",".join("?" * len(batch))
                rs = conn.execute(
                    f"SELECT etf_code, date, accum_nav FROM etf_daily "
                    f"WHERE etf_code IN ({placeholders}) AND etf_name <> etf_code "
                    f"ORDER BY etf_code, date", batch).fetchall()
                for c, d, nav in rs:
                    seq_by_code.setdefault(c, []).append((d, nav))
            for c, d in cands:
                seq = seq_by_code.get(c, [])
                for i, (dd, nv) in enumerate(seq):
                    if dd == d:
                        prev_nav = seq[i - 1][1] if i >= 1 else None
                        next_nav = seq[i + 1][1] if i + 1 < len(seq) else None
                        # gap 维度(9/9): seq 只含该 code 非占位行, 索引差≠交易日差, 走交易日历
                        # (长缺口场景 530000 相邻行索引差=1 实际间隔 41, 靠 gap 挡盲点)。
                        prev_gap = trading_gap_between(seq[i - 1][0], dd) if i >= 1 else None
                        next_gap = trading_gap_between(dd, seq[i + 1][0]) if i + 1 < len(seq) else None
                        if is_placeholder_row(nv, prev_nav, next_nav, prev_gap, next_gap):
                            hits.append((c, d))
                        break
    finally:
        conn.close()
    n = len(hits)
    if n == 0:
        return []
    sample_rows = []
    conn2 = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        for c, d in hits[:5]:
            r = conn2.execute(
                "SELECT etf_code, etf_name, date, close FROM etf_daily WHERE etf_code=? AND date=?",
                (c, d)).fetchone()
            if r:
                sample_rows.append(tuple(r))
    finally:
        conn2.close()
    sample_txt = "; ".join(
        f"{c} {name}@{d}(close={cl})" for c, name, d, cl in sample_rows) if sample_rows else ""
    return [Finding(
        NAV_PLACEHOLDER_KEY, "severe",
        f"etf_daily 占位残留混合行 {n} 行(真实名 + 残留 accum_nav=1.5)",
        f"9/8 P0 事故形态: 盘中占位 accum_nav=1.5 被盘后 backfill 覆盖成"
        f"「真实名+真实close+残留1.5」混合行(etf_name<>etf_code 已真实, accum_nav 残留 1.5,"
        f"与前后交易日不连续), 穿透全部现有检测, 回测 current_price 取该日 1.5 虚高收益率 80%+。<br>"
        f"样例: {sample_txt}<br>"
        f"建议: accum-nav --lookback 增量补齐已扩 SELECT 纳入 1.5 哨兵行自动覆盖; "
        f"若仍未清, 人工 `python -m app.collector.etf_national_team accum-nav --lookback 60` 补拉。")]


# ── checker 4: 宽度族保鲜/断档(#103 二) ──

def check_width(repo: Path, today: datetime) -> list[Finding]:
    db = repo / "data" / "sentiment.db"
    src_db = repo / "data" / "stock_daily.db"
    if not db.exists():
        return [Finding("data_gap:width_gap", "warn", "宽度族检测跳过(主库缺失)",
                        f"{db} 不存在, 未检测(环境异常)")]
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        dates_by_id: dict[str, list[str]] = {}
        for mid in WIDTH_GROUP_FULL + WIDTH_GROUP_NEW:
            dates_by_id[mid] = [r[0] for r in conn.execute(
                "SELECT DISTINCT date FROM daily_metric WHERE metric_id=? ORDER BY date", (mid,))]
    finally:
        conn.close()

    out: list[Finding] = []
    ref_full = max((dates_by_id[m][-1] if dates_by_id[m] else "" for m in WIDTH_GROUP_FULL), default="")
    ref_new = max((dates_by_id[m][-1] if dates_by_id[m] else "" for m in WIDTH_GROUP_NEW), default="")
    ref = ref_full or ref_new
    ref_jd = max(_jd(ref_full), _jd(ref_new))

    # 4a 单指标停更(落后组内参考): seal_rate/zb_count 型真实先例(20260721 停更37天无人知)
    severe_items: list[str] = []
    mild_items: list[str] = []
    for mid in WIDTH_GROUP_FULL + WIDTH_GROUP_NEW:
        rows = dates_by_id.get(mid, [])
        mx = rows[-1] if rows else ""
        if mid in WIDTH_GROUP_NEW and mx and _jd(mx) < _jd(WIDTH_NEW_START):
            continue  # 新指标尚未到预期起点, 不算落后
        lag = ref_jd - _jd(mx) if (mx and ref_jd) else 10**6
        desc = f"{mid}(止步 {mx or '无数据'}, 落后{lag}天)" if lag < 10**6 else f"{mid}(无数据)"
        if lag > WIDTH_LAG_SEVERE_DAYS:
            severe_items.append(desc)
        elif lag > WIDTH_LAG_DAYS:
            mild_items.append(desc)
    if severe_items:
        out.append(Finding(
            "data_gap:width_gap", "severe",
            f"宽度指标停更 {len(severe_items)} 个: {', '.join(severe_items)}",
            f"宽度族参考日 {ref}; run_recent(days=30) 写入限幅窗外不会自动补齐(#103 二同构)。"
            f"真实先例: a_width_zb_count/seal_rate 20260721 起停更 37 天无人知。<br>"
            f"影响: 宽度/封板率展示与 AI 宏输入缺该指标近值。<br>"
            f"建议: 手动 `python -m app.collector.width_history --recent --days=60` 补算; "
            f"持续停更查 compute_width 该指标 NaN 跳过分支。<br>"
            f"日志: {repo}/data/logs/update_all_launchd.log"))
    elif mild_items:
        out.append(Finding(
            "data_gap:width_gap", "warn",
            f"宽度族 {len(mild_items)} 个指标落后参考日 {ref}",
            f"落后者: {', '.join(mild_items)}。3交易日容忍 {WIDTH_LAG_DAYS} 天, 可能是写入限幅"
            f"或单指标计算异常早期信号(超 {WIDTH_LAG_SEVERE_DAYS} 天升级严重)。"))

    # 4b 内部断档洞(run_recent 窗外历史洞; 仅 GROUP_FULL, 起点一致可判)
    holes_all = []
    for mid in WIDTH_GROUP_FULL:
        for a, b, d in _find_holes(dates_by_id.get(mid, []), WIDTH_HOLE_DAYS):
            holes_all.append(f"{mid}: {a}→{b} 缺{d}天")
    if holes_all:
        out.append(Finding(
            "data_gap:width_gap", "warn",
            f"宽度族 {len(holes_all)} 处历史断档洞(run_recent 窗口外不自愈)",
            f"洞: {'; '.join(holes_all[:5])}{'...' if len(holes_all) > 5 else ''}。"
            f"<br>建议: 手动 `python -m app.collector.width_history`(全量 run)回填。"))

    # 4c 源对照: mootdx 源 vs 宽度参考日(源有数宽度没算=计算/写入问题)
    if src_db.exists() and ref_jd:
        conn2 = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=30.0)
        try:
            row2 = _q1(conn2, "SELECT MAX(date) FROM mootdx_daily_raw")
            src_max = row2[0] if row2 else ""
        finally:
            conn2.close()
        if src_max and _jd(src_max) - ref_jd > WIDTH_LAG_DAYS:
            out.append(Finding(
                "data_gap:width_gap", "warn",
                f"涨停源(mootdx)已有数据到 {src_max}, 宽度族止步 {ref}",
                f"源已采集而宽度未重算(run_recent 未跑或写入失败), 查 update_all/scheduler step9。"
                f"<br>日志: {repo}/data/logs/update_all_launchd.log"))
    return out


# ── checker 9: 资金面主力净流入保鲜(2026-09-30 六源全败盲点根治#2, 纯新增) ──
# 背景: a_fund_main(主力净流入, direct:market_fund_flow 6源串行兜底)在非凌晨槽 16:35/21:00
# 六源全败被 backfill_direct_metrics 静默成"正常缺口"(三层消音叠加), 前端 fetch 无监控,
# 真实 2026-09-30 a_fund_main 停 09-17 / a_fund_margin 停 09-16(落后 last_trading_day 约 8-9 交易日)
# 零告警。本检查器只读 daily_metric 表取 MAX(date), 落后最近交易日达阈值告警。
# 与辅修 A(backfill 槽位区分)互补: A 在采集时区分真故障/预期缺口, 本检查器在盘后兜底查
# 「数据到底有没有进来」。非交易日不判(今天非交易日直接返回, 防节假日误报)。
FUND_KEY = "data_gap:fund_freshness"

# ── 公募基金 fund_daily_nav acc_nav 完整性检查器(checker 11/12, 2026-10-02 踩踏事故防再犯) ──
# 事故: stage0-nav 回填用 INSERT OR REPLACE 整行覆盖, 把 9-17/21/23/24 acc_nav 从 88646 清到
# 123(unit_nav 有值但 acc_nav 全 NULL)。重出产物后 DB↔产物逐位比对自洽测不出, 需独立阈值
# 判断(审计 docs/ops/fund-nav-accnav-clobber-audit-20261002.md §4.3)。
FUND_NAV_KEY = "data_gap:fund_nav_accnav"
FUND_NAV_ALLNULL_KEY = "data_gap:fund_nav_allnull"
# ── checker 13: 公募基金净值「前进式」保鲜(#251 must-fix-2, 2026-10-12 独立审查补位) ──
# 背景: #251 修复后「撞滚动未发布窗口」不再写整批 unit_nav 全 NULL 的当日行(改为回退写前一日
# 真值 / 全空不写) ⇒ checker 12(check_fund_nav_allnull)赖以发现的「全 NULL 日」形态不再产生,
# 若数据源连续多日不发布净值, 残余仅 checker 11 的 30 天 acc_nav 计数 warn(滞后数周)。
# 本条为前进式补位: 「最大已发布真实净值日」落后最近交易日 >= 阈值即 severe, 保住真故障判别
# 维度(memory alert-denoise-keep-fault-discriminator: 改动不许静默丢真故障判别维度)。
# checker 12 原判定保留不动(仍能抓别的形态), 本条只新增不删旧。
FUND_NAV_FRESH_KEY = "data_gap:fund_nav_freshness"
FUND_NAV_FRESH_LAG_SEVERE = 2   # 最大已发布净值日 落后最近交易日 >= 此值 → severe(正常「T+1 入图」lag<=1)
FUND_ACCNAV_30D_MIN = 10000   # 近 30 天 acc_nav 有值行数阈值(正常 ~88696, 被清 ~173)
FUND_ACCNAV_30D = 30          # 回看窗口(自然日)
FUND_ALLNULL_MIN_TOTAL = 1000  # 单日总行数 ≥ 此值才算「采集在跑」(排除零星行)
# #240 ④(2026-10-09) 公募全 NULL 首日时滞降噪(docs/ops/alert-triage-1008-20261008.md R8):
# 病灶——9-28/29/30 场景里「当日刚采、数据源尚未发布净值」也判 severe, 与 ETF 累计净值
# 「当日新缺=净值时滞, 次日自然补齐, 不告警」(ACC_NAV_GAP_KEY info 分支)口径不一致。
# 口径(保留真故障判别维度): 全 NULL 日 == **今日** 且落在净值发布窗口(>=20:00, 定时 22:35)
# → info(只记日志不发邮件); 任何**早于今日**的全 NULL 日 → severe(次日仍全 NULL = 真断供,
# 一封不少)。窗口外(白天手跑)不看今日 → 仍 severe(fail-loud 保守)。
FUND_NAV_PUBLISH_WINDOW_HOUR = 20


def check_fund_freshness(repo: Path, today: datetime) -> list[Finding]:
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return [Finding(FUND_KEY, "warn", "资金面主力净流入检测跳过(主库缺失)",
                        f"{db} 不存在, fund_freshness 未执行(环境异常)")]
    t = today.strftime("%Y%m%d")
    ds = _load_trade_dates(repo)
    if t not in ds:
        return []  # 非交易日不判
    # 最近交易日 = 交易日历里 <= t 的最大日
    lt = max((d for d in ds if d <= t), default="")
    if not lt:
        return []  # 交易日历异常/无该日, 跳过不误报
    out: list[Finding] = []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        for mid in FUND_IDS:
            r = conn.execute(
                "SELECT MAX(date) FROM daily_metric WHERE metric_id=?", (mid,)).fetchone()
            mx = str(r[0] or "") if r else ""
            if not mx:
                out.append(Finding(
                    FUND_KEY, "severe",
                    f"{mid} 无任何数据(daily_metric 空)",
                    f"{mid} 在 daily_metric 表无记录, 采集从未成功(或指标名变更)。<br>"
                    f"建议查 backfill_evening 日志该指标段 + indicators.yaml 配置。"))
                continue
            lag = _trading_days_gap(repo, mx, lt)  # lt - mx 交易日数
            if lag >= FUND_SEVERE_BACK:
                out.append(Finding(
                    FUND_KEY, "severe",
                    f"{mid} 已 {lag} 个交易日未更新(最新 {mx}, 最近交易日 {lt})",
                    f"daily_metric MAX(date)={mx}, 落后最近交易日 {lt} 达 {lag} 交易日(阈值 {FUND_SEVERE_BACK})。<br>"
                    f"影响: 前端主力资金/两融展示读到旧值, 资金面监控失效。<br>"
                    f"根因(2026-09-30): backfill 16:35/21:00 槽 6 源全败被静默成正常缺口, retry 17轮也不醒。<br>"
                    f"日志: {repo}/data/logs/backfill_evening_launchd.log + backfill_*.log<br>"
                    f"建议: 查 fetch_market_fund_flow 各源状态, 必要时手动补采当日资金数据。"))
            elif lag >= FUND_WARN_BACK:
                out.append(Finding(
                    FUND_KEY, "warn",
                    f"{mid} 已 {lag} 个交易日未更新(最新 {mx})",
                    f"{mid} daily_metric MAX(date)={mx}, 落后最近交易日 {lt} 达 {lag} 交易日"
                    f"(WARN 线 {FUND_WARN_BACK}, SEVERE 线 {FUND_SEVERE_BACK})。<br>"
                    f"16:35/21:00 兜底槽连续未补回当日值, 已达容忍线。<br>"
                    f"建议: 关注 backfill_evening 日志, 若持续升级为 SEVERE 再人工介入。"))
    finally:
        conn.close()
    return out


# ── checker 15: 31 行业换手率 ind_turn_* 日期同步(2026-11-30 体检 P2-1)──
# 背景: ind_turn_* 原在 17:50 core 采集时用 baostock 聚合, 但 baostock 当日日线 21:10
# 才回补 ⇒ 每日永久落后最新交易日 1 天(11-27 全表除 31 个 ind_turn 外均为 11-27)。
# 修法: turnover_backfill.sh 21:10 回补后重算当日值; 本检查器兜底「重算没跑/又停更」:
# ind_turn MAX(date) 落后最近交易日 >2 交易日 → WARN(正常重算后 lag=0, 重算窗口内 lag=1)。
IND_TURN_KEY = "data_gap:ind_turn_freshness"
IND_TURN_LAG_WARN = 2     # 交易日 lag > 此值告警(留 2 天缓冲, 防 22:35 检查早于 21:10 重算完成误报)


def check_ind_turn_freshness(repo: Path, today: datetime) -> list[Finding]:
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return []  # 主库缺失由其他 checker 报, 这里不重复刷屏
    t = today.strftime("%Y%m%d")
    ds = _load_trade_dates(repo)
    if t not in ds:
        return []  # 非交易日不判
    lt = max((d for d in ds if d <= t), default="")
    if not lt:
        return []  # 交易日历异常, 跳过不误报
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        row = conn.execute(
            "SELECT MAX(date), COUNT(DISTINCT metric_id) FROM daily_metric "
            "WHERE metric_id LIKE 'ind_turn_sw_%'").fetchone()
    finally:
        conn.close()
    mx = str(row[0] or "") if row else ""
    n_ids = int(row[1] or 0) if row else 0
    if not mx:
        return [Finding(IND_TURN_KEY, "severe",
                        "31 行业换手率 ind_turn_* 无任何数据",
                        "daily_metric 中 ind_turn_sw_* 零行: 换手率采集从未成功或指标名变更。<br>"
                        "建议查 update_all core 的 industry_extras 段 + turnover_backfill 日志。")]
    out: list[Finding] = []
    lag = _trading_days_gap(repo, mx, lt)
    if lag > IND_TURN_LAG_WARN:
        out.append(Finding(
            IND_TURN_KEY, "warn",
            f"31 行业换手率已 {lag} 个交易日未更新(最新 {mx}, 最近交易日 {lt})",
            f"daily_metric ind_turn_sw_* MAX(date)={mx}, 落后最近交易日 {lt} 达 {lag} 交易日"
            f"(告警线 >{IND_TURN_LAG_WARN})。<br>"
            f"影响: 行业卡换手率读到旧值, 与价格类指标日期不同步。<br>"
            f"根因(2026-11-30): 17:50 采集时 baostock 当日日线未回补; 21:10 turnover_backfill "
            f"应重算 ind_turn_*。检查 `turnover_backfill_launchd.log` 的 ind_turn 段是否失败。"))
    if n_ids < 31:
        out.append(Finding(
            IND_TURN_KEY, "warn",
            f"31 行业换手率只有 {n_ids}/31 个行业有数据",
            f"daily_metric 中 ind_turn_sw_* 仅 {n_ids} 个指标存在, 采集覆盖不全(预期 31 个申万一级)。<br>"
            f"建议查 industry_extras 的 SW_EM_MAP 映射与 fetch_turnover_baostock 失败段。"))
    return out


# ── checker 11: 公募基金 fund_daily_nav acc_nav 完整性(2026-10-02 踩踏事故防再犯)
#    事故: stage0-nav 回填用 INSERT OR REPLACE 整行覆盖, 把 9-17/21/23/24 acc_nav 从 88646 清到 123。
#    本检查器独立于 DB↔产物比对(被清+重出产物后自洽, 原 check_fund_nav 测不出), 直接读 DB
#    统计近 30 天 acc_nav 有值行数, 低于阈值告警。
# ── checker 12: 采集全 NULL 告警(9-28/29/30 数据源未发布净值/采集写全 NULL 防再犯)。
def check_fund_nav_accnav(repo: Path, today: datetime) -> list[Finding]:
    db = repo / "data" / "public_fund.db"
    if not db.exists():
        return []  # 环境无 public_fund.db(本机可能没拉公募库), 跳过不误报
    t = today.strftime("%Y%m%d")
    win_start = (datetime.strptime(t, "%Y%m%d") - timedelta(days=FUND_ACCNAV_30D)).strftime("%Y%m%d")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        r = conn.execute(
            "SELECT COUNT(*) FROM fund_daily_nav WHERE date >= ? AND acc_nav IS NOT NULL",
            (win_start,)).fetchone()
        cnt = int(r[0]) if r else 0
    finally:
        conn.close()
    if cnt >= FUND_ACCNAV_30D_MIN:
        return []
    return [Finding(
        FUND_NAV_KEY, "warn",
        f"公募基金近 {FUND_ACCNAV_30D} 天 acc_nav 有值行数异常偏低: {cnt} < {FUND_ACCNAV_30D_MIN}",
        f"fund_daily_nav 近 {FUND_ACCNAV_30D} 天(>={win_start}) acc_nav 非空行数 {cnt}, "
        f"低于阈值 {FUND_ACCNAV_30D_MIN}。<br>"
        f"背景(2026-10-02): stage0-nav 回填曾用 INSERT OR REPLACE 整行覆盖, 把 9-17/21/23/24 "
        f"acc_nav 从 88646 清到 123; SQL 已改 UPSERT 防再犯, 本检查器兜底监控。<br>"
        f"可能: ①数据源近期未发布累计净值(9-28/29/30 曾整批无值, 属数据特性) "
        f"②又被整行覆盖清空。建议: 核 public_fund.py L1132 写入 SQL 是否仍为 UPSERT。")]


def check_fund_nav_allnull(repo: Path, today: datetime) -> list[Finding]:
    """采集全 NULL 告警: 最新采集日整批 unit_nav 全 NULL(9-28/29/30 场景)。

    判定: 取最近一个有写入的日期(近 7 天), 该日有行(>FUND_ALLNULL_MIN_TOTAL)但
    unit_nav 非空行数 = 0 → 整批全 NULL。9-28/29/30 是「数据源未发布净值」导致当天行全
    NULL, 属真实故障信号而非正常现象, 应告警(审计 §4.3 第 3 条)。

    #240 ④(2026-10-09) 分档(参数见 FUND_NAV_PUBLISH_WINDOW_HOUR 常量注释):
      - 全 NULL 日 == 今日 且发布窗口内(>=20:00) → **info**(首日净值时滞, 只记日志不发邮件);
      - 任何早于今日的全 NULL 日 → **severe**(次日仍全 NULL = 真断供, 照报不吞);
      - 窗口外(白天手跑)不看今日 → 仍 severe(fail-loud 保守)。
    仅产出 1 条 Finding(severe 优先), 保持「只告警最近一日, 防多日连报噪音」。
    """
    db = repo / "data" / "public_fund.db"
    if not db.exists():
        return []  # 环境无 public_fund.db, 跳过不误报
    t = today.strftime("%Y%m%d")
    look_start = (datetime.strptime(t, "%Y%m%d") - timedelta(days=7)).strftime("%Y%m%d")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        # 最近 7 天每个日期的: 总行数 + unit_nav 非空行数
        rows = conn.execute(
            "SELECT date, COUNT(*) AS total, "
            " SUM(CASE WHEN unit_nav IS NOT NULL THEN 1 ELSE 0 END) AS ok "
            "FROM fund_daily_nav WHERE date >= ? GROUP BY date ORDER BY date DESC",
            (look_start,)).fetchall()
    finally:
        conn.close()
    out: list[Finding] = []
    _today_s = today.strftime("%Y%m%d")
    _in_window = today.hour >= FUND_NAV_PUBLISH_WINDOW_HOUR
    _today_allnull = None       # 今日全 NULL(窗口内) —— 首日时滞, 待定级
    _severe_pick = None         # 早于今日的全 NULL 日 —— 真断供, 优先 severe
    for d, total, ok in rows:
        total = int(total); ok = int(ok or 0)
        if not (total >= FUND_ALLNULL_MIN_TOTAL and ok == 0):
            continue
        if d == _today_s and _in_window:
            _today_allnull = (d, total, ok)   # #240 ④: 首日时滞, 先跳过看有无更早真断供日
            continue
        _severe_pick = (d, total, ok)
        break  # 只告警最近一个「非今日」全 NULL 日, 防多日连报噪音(与历史口径一致)
    if _severe_pick:
        d, total, ok = _severe_pick
        out.append(Finding(
            FUND_NAV_ALLNULL_KEY, "severe",
            f"公募基金 {d} 采集全 NULL: {total} 行 unit_nav 全为空",
            f"fund_daily_nav {d} 写入 {total} 行但 unit_nav 非空 {ok} 行(全 NULL)。<br>"
            f"场景(9-28/29/30 同款): 数据源未发布当日净值, 采集写入整批 NULL 行。<br>"
            f"影响: 前端基金净值走势/历史回填缺该日真实净值。<br>"
            f"建议: 查数据源当日净值发布状态; 如已发布, 补跑 backfill-nav 回填。"))
    elif _today_allnull:
        # #240 ④: 仅「今日」且发布窗口内全 NULL → info(只记日志, 不发邮件); 次日复查若仍全 NULL
        # 即落入上面 severe 分支(真断供照报, 不吞)。
        d, total, ok = _today_allnull
        out.append(Finding(
            FUND_NAV_ALLNULL_KEY, "info",
            f"公募基金 {d} 采集全 NULL(首日净值时滞, 次日复查)",
            f"fund_daily_nav {d}(=今日)写入 {total} 行但 unit_nav 全为空, 当前在净值发布窗口"
            f"({FUND_NAV_PUBLISH_WINDOW_HOUR}:00 后), 属数据源当日净值尚未发布的正常时滞"
            f"(2026-10-09 告警降噪, 与 ETF 累计净值当日新缺同口径)。<br>"
            f"次日复查: 若该日仍全 NULL(或出现早于今日的全 NULL 日)则升 severe 告警。"))
    return out


def check_fund_nav_freshness(repo: Path, today: datetime) -> list[Finding]:
    """checker 13: 公募基金净值「前进式」保鲜(#251 must-fix-2, 2026-10-12 独立审查补位)。

    病灶(#251 已修复, 但判别力被消解): #251 前, 采集撞「东财滚动未发布窗口」会写出整批
    unit_nav 全 NULL 的「当日」行, checker 12(check_fund_nav_allnull)靠这个形态发现事故;
    #251 修复后该形态不再产生(改为回退写前一日真值 / 全空不写) ⇒ 未来「东财连续多日不发布
    净值」将失去及时 severe, 只剩 checker 11 的 30 天 acc_nav 计数 warn(滞后数周)。本条补一条
    **前进式**检查: 只看「最大已发布真实净值日」是否跟得上交易日历, 与行内 NULL 形态无关。

    判定: mx_pub = MAX(date) WHERE unit_nav IS NOT NULL(真实已发布净值的最新日);
    ref = 交易日历中 <= today 的最大交易日; lag = ref - mx_pub 的**交易日**数(既有
    `_trading_days_gap` + `_load_trade_dates` 工具)。lag >= FUND_NAV_FRESH_LAG_SEVERE(2) → severe。
    阈值保守(宁少报勿误报): 正常「T+1 入图」形态 lag<=1(T 日跑批时源常只发布到 T-1), 只有连续
    2 个交易日仍无新净值才报。任一日期不在交易日历 / 日历缺失 / mx_pub 为空 / 库缺失 → 跳过不误报。
    """
    db = repo / "data" / "public_fund.db"
    if not db.exists():
        return []  # 环境无 public_fund.db(本机可能没拉公募库), 跳过不误报
    ds = _load_trade_dates(repo)
    if not ds:
        return []  # 交易日历缺失(异常) → 不判, 防误报
    t = today.strftime("%Y%m%d")
    ref = max((d for d in ds if d <= t), default="")
    if not ref:
        return []  # 今日早于日历起点(异常) → 跳过
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        row = conn.execute(
            "SELECT MAX(date) FROM fund_daily_nav WHERE unit_nav IS NOT NULL").fetchone()
    finally:
        conn.close()
    mx = str(row[0] or "") if row else ""
    if not mx:
        return []  # 库里一条已发布净值都没有(空库/未采集) → 交 checker 11 的计数告警, 本条不误报
    if mx not in ds or ref not in ds:
        return []  # 日期不在交易日历(口径不符/异常) → 不判, 防自然日回退造成的放大误报
    lag = _trading_days_gap(repo, mx, ref)  # ref - mx 交易日数(升序日历 index 差)
    if lag < FUND_NAV_FRESH_LAG_SEVERE:
        return []
    return [Finding(
        FUND_NAV_FRESH_KEY, "severe",
        f"公募基金净值已 {lag} 个交易日未更新(最大已发布日 {mx}, 最近交易日 {ref})",
        f"fund_daily_nav 最大「已发布真实净值」日期 {mx}, 落后最近交易日 {ref} 达 {lag} 交易日"
        f"(阈值 {FUND_NAV_FRESH_LAG_SEVERE}; 正常「T+1 入图」lag<=1)。<br>"
        f"场景: 数据源(东财 fund_open_fund_daily_em)连续多日未发布净值, 或采集链路未跑/失败。<br>"
        f"影响: 前端基金净值走势/月频/风险指标读到旧值, nav_bucket 停滞。<br>"
        f"与 checker 12 关系(#251 must-fix-2): 修复后撞窗口不再写全 NULL 当日行, checker 12 的"
        f"「全 NULL 日」形态不再产生, 本条为前进式补位(checker 12 原判定保留不动)。<br>"
        f"建议: 查 public_fund_daily 16:20/17:00 运行日志与数据源发布状态; "
        f"日志: {repo}/data/logs/public_fund_daily_YYYYMMDD_HHMM.log。<br>"
        f"口径来源: 站点「T+1 入图」承诺(README/产物 source 文案)。")]


# ── checker 14: 公募季报(+重仓股)新鲜度(2026-11-30 体检 c.md 优化1) ──
#    病灶: Q3 季报漏采约 1 个月, 现有缺口检测只覆盖交易记录/ETF 净值/公募日净值,
#    fund_holding_stock 的 report_date 停在 Q2 无人知 ⇒ 检出从「月级」提到「日级」。
#    季报披露窗口 = 季末后 15 个交易日(公募基金季报法定披露期); 窗口过后仍拿不到最新季末
#    ⇒ 应到 vs 实际 MAX(report_date) 的交易日滞后 >15 → severe。
#    告警四元组(implementer skill §0 登记要求, 与 check_data_gap_alerts 主表同口径):
#      tier=severe(--severe critical) / dedup window=86400(同 key 每自然日一次) /
#      聚合域=data-gap / 首报策略=首报必达(run_alerts 新 key 直发)
FUND_HOLD_KEY = "data_gap:fund_holding_freshness"
FUND_HOLD_DISCLOSURE_TD = 15   # 季末后 15 个交易日 = 季报披露窗口(法定 15 个工作日, 按交易日近似)
FUND_HOLD_LAG_TD = 15          # 应到季末 vs 实际 MAX(report_date) 滞后 >15 交易日 → severe


def _quarter_ends_on_or_before(day: str, years: int = 3) -> list[str]:
    """day(YYYYMMDD) 当天/之前最近 years 年的季末(YYYYMMDD), 升序。季末=0331/0630/0930/1231。"""
    y = int(day[:4])
    out = [f"{yy}{md}" for yy in range(y - years, y + 1)
           for md in ("0331", "0630", "0930", "1231")]
    return [q for q in out if q <= day]


def check_fund_holding_freshness(repo: Path, today: datetime) -> list[Finding]:
    """checker 14: 公募季报/重仓股新鲜度(2026-11-30 体检 c.md 优化1)。

    判定口径(数据说话, 不用自然日估算):
      expected = 最近一个「披露窗口已过」的季末: 季末后第 15 个交易日 <= 最近交易日;
      actual   = public_fund.db `fund_holding_stock` 的 MAX(report_date);
      lag      = 交易日历中 actual → expected 的交易日数(bisect, 季末非交易日也成立)。
      lag > FUND_HOLD_LAG_TD(15) → severe(应到季报早已披露而库里没有);
      0 < lag <= 15             → info(窗口刚过/轻微滞后, 只记日志观察, 不刷邮件);
      actual >= expected        → 不告警。
    库缺失/表缺失/日历缺失 → 跳过或 warn(环境异常, 不误报为数据滞后)。
    真实形态: 2026-11-30 库内 MAX=20260630(Q2), expected=20260930(Q3 已于 10 月下旬过窗口)
    ⇒ lag≈61 交易日, 正是本次 Q3 漏采约 1 个月的形态。
    """
    db = repo / "data" / "public_fund.db"
    if not db.exists():
        return []  # 环境无 public_fund.db(本机可能没拉公募库), 跳过不误报
    ds = _load_trade_dates(repo)
    if not ds:
        return []  # 交易日历缺失(异常) → 不判, 防误报
    t = today.strftime("%Y%m%d")
    ref = max((d for d in ds if d <= t), default="")
    if not ref:
        return []  # 今日早于日历起点(异常) → 跳过
    expected = ""
    for q in _quarter_ends_on_or_before(ref):
        i = bisect.bisect_left(ds, q)          # 季末当天或之后第一个交易日
        if i + FUND_HOLD_DISCLOSURE_TD < len(ds) and ds[i + FUND_HOLD_DISCLOSURE_TD] <= ref:
            expected = q
    if not expected:
        return []  # 日历太短/无已过披露窗口的季末 → 跳过
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        row = conn.execute("SELECT MAX(report_date) FROM fund_holding_stock").fetchone()
    except sqlite3.OperationalError:
        return [Finding(FUND_HOLD_KEY, "warn",
                        "公募季报新鲜度检测跳过(fund_holding_stock 表缺失)",
                        f"{db} 无 fund_holding_stock 表, 本条未执行(库结构异常/未初始化)。<br>"
                        f"建议: 核对 app/collector/public_fund.py 建表段与公募采集是否跑过。")]
    finally:
        conn.close()
    actual = str(row[0] or "") if row else ""
    if not actual:
        return [Finding(
            FUND_HOLD_KEY, "severe",
            f"公募季报重仓股表无任何数据(应到 {expected} 季报)",
            f"fund_holding_stock 表 0 行, 而按披露窗口应已有 {expected} 季报数据。<br>"
            f"影响: 抱团度/重叠度/Top20 调仓/行业配置等公募分析全部缺失。<br>"
            f"建议: 查 public_fund 采集(fetch_holding_cninfo, 巨潮 fund_report_stock_cninfo)链路。")]
    if actual >= expected:
        return []
    ai = bisect.bisect_left(ds, actual)
    ei = bisect.bisect_left(ds, expected)
    lag = ei - ai
    if lag <= 0:
        return []  # 口径不符(actual 晚于 expected 但字符串比较不成立), 不误报
    if lag <= FUND_HOLD_LAG_TD:
        return [Finding(
            FUND_HOLD_KEY, "info",
            f"公募季报轻微滞后({lag} 交易日, 实际 {actual} / 应到 {expected})",
            f"fund_holding_stock MAX(report_date)={actual}, 应到季末 {expected}, 滞后 {lag} 交易日"
            f"(severe 线 >{FUND_HOLD_LAG_TD})。披露窗口刚过或数据源延迟入库, 只记日志观察。")]
    return [Finding(
        FUND_HOLD_KEY, "severe",
        f"公募季报已滞后 {lag} 个交易日(实际 {actual} / 应到 {expected})",
        f"fund_holding_stock MAX(report_date)={actual}, 而按「季末后 "
        f"{FUND_HOLD_DISCLOSURE_TD} 个交易日披露窗口」应到 {expected}, 滞后 {lag} 交易日"
        f"(阈值 >{FUND_HOLD_LAG_TD})。<br>"
        f"影响: 抱团度/重叠度/Top20 调仓等公募分析读到上一季旧值(本次 Q3 漏采约 1 个月的形态)。<br>"
        f"建议: 查 public_fund 采集(fetch_holding_cninfo → 巨潮 fund_report_stock_cninfo)是否跑到"
        f"新报告期; 数据源未发布则等待, 采集失败则手动补跑。<br>"
        f"日志: {repo}/data/logs/public_fund_daily_YYYYMMDD_HHMM.log")]


# ── checker 6/7/8: 交易记录断档监控(2026-09-08 用户核心诉求根治, 9/7 停更三天零告警)
#    补「正向覆盖(信号→交易 1:1)」+「产物新鲜度」+「生成链路」, 现有 5 检查器全查采集层
#    零查回测产物是 9/7 断档漏检根因(设计文档 docs/kelly/analysis/monitor-trades-stall-rootfix-20260908.md) ──
KELLY_COVERAGE_KEY = "data_gap:kelly_coverage"
KELLY_STALE_KEY = "data_gap:kelly_stale"
KELLY_BT_FAIL_KEY = "data_gap:kelly_backtest_fail"

# trades.json 72MB, 同轮多 checker 复用(模块级 mtime 缓存, 变了才重载)
_TRADES_CACHE: dict = {}


def _trades_path(repo: Path) -> Path | None:
    """signal_kelly_trades.json 路径: static-site/data/ 优先, 回退 data/(对照 check_universe_alignment L244-245)。"""
    for base in (repo / "static-site" / "data", repo / "data"):
        p = base / KELLY_TRADES_FILE
        if p.exists():
            return p
    return None


def _load_trades_obj(repo: Path):
    """加载 trades.json(scanned 前 body), mtime 缓存避免多 checker 重复 load 72MB。返回 obj 或 None。"""
    p = _trades_path(repo)
    if p is None:
        return None
    mt = p.stat().st_mtime
    cached = _TRADES_CACHE.get(str(p))
    if cached and cached[0] == mt:
        return cached[1]
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[check_data_gap] {KELLY_TRADES_FILE} 读取失败: {e}", file=sys.stderr)
        return None
    _TRADES_CACHE[str(p)] = (mt, obj)
    return obj


def _load_freeze_map(repo: Path) -> dict:
    """signal_kelly_etf_freeze.json 冻结表(防前视闸产物): static-site/data/ 优先, 回退 data/。
    键格式 {date}|{index_id}|{signal}, 值含 code(冻结到的最佳 ETF)。
    读取失败/缺失返回 {} (空表=无冻结命中, 天然不触发冻结降级, 安全)。"""
    for base in (repo / "static-site" / "data", repo / "data"):
        p = base / KELLY_FREEZE_FILE
        if p.exists():
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                return {}
    return {}


def _freeze_hit(freeze: dict, d: str, iid: str, sig: str, code: str) -> bool:
    """冻结表命中判定(P0-2, 2026-09-29 复审 FAIL 实锤):
    冻结表存在键 {d}|{iid}|{sig} 且其 code 与候选 ETF 一致(或值为空不较验)。
    只对命中项才允许 C 类降 WARN —— backtest 真挂(有信号+价齐+trades 无)进不了冻结表,
    天然无键 → 保持 SEVERE; 真·冻结缺失(sz_div@09-22 撞防前视闸)必有冻结键 → 可降 WARN。"""
    v = freeze.get(f"{d}|{iid}|{sig}")
    if v is None:
        return False
    if isinstance(v, dict):
        c = str(v.get("code") or "")
        return not c or c == str(code)
    return bool(v)


def _same_date_has_other_trades(sig_set: set, d: str) -> bool:
    """同日期参照(#125, 2026-09-29 用户拍板): missing 记录 signal_date=d 当天, trades 表(sig_set)
    有 ≥1 条任意信号入账 → 说明回测链当天确实在跑, 单点数据缺口的良性特征 → 允许 C 类降 WARN。
    d 当天 0 条入账 → False(链没跑/挂了, 保持 SEVERE, 真故障判别维度)。
    数据复用 _scan_trades(trades) 的 sig_set 同源, 不新起第二套读取路径(§5.4⑦ 防同构漂移)。"""
    return any(r[0] == d for r in sig_set)


def _scan_trades(trades: dict) -> tuple[set, str, str]:
    """扫 trades.json quadrants(行内 index 0=signal_date, 1=index_id, 2=signal, 对齐
    check_universe_alignment.py L150-153)。返回 (signal_set, latest_signal_date, generated_at)。"""
    sig_set: set = set()
    latest = ""
    generated = str((trades or {}).get("generated_at") or "")
    for qk, modes in ((trades or {}).get("quadrants") or {}).items():
        if not isinstance(modes, dict):
            continue
        for _, rows in modes.items():
            if not isinstance(rows, list):
                continue
            for r in rows:
                if not isinstance(r, (list, tuple)) or len(r) < 3:
                    continue
                d, iid, sig = str(r[0]), str(r[1]), str(r[2])
                sig_set.add((d, iid, sig))
                if d > latest:
                    latest = d
    return sig_set, latest, generated


_UNIVERSE_CACHE: dict = {}


def _load_universe(repo: Path) -> tuple[tuple, dict]:
    """载入宇宙判定(单轮缓存): (excluded_patterns, best_etf)。
    excluded_patterns=((name, mode, (pattern,...)), ...), 匹配=前缀或全等
    (与 signal_kelly_backtest._iid_in_excluded_category L276-282 同款, 读 universe_rules.yaml §23.6 单一事实源)。
    best_etf={iid: {code,name,track_score,...}} = board_etf_map 每指数 track_score 最高 ETF
    (_build_best_etf L427-442 同款; iid in best_etf ⟺ map 有 key + 非空 + 有 track_score)。"""
    key = str(repo)
    c = _UNIVERSE_CACHE.get(key)
    if c:
        return c
    excluded: tuple = ()
    yp = repo / "config" / "universe_rules.yaml"
    if yp.exists():
        try:
            import yaml
            rules = yaml.safe_load(yp.read_text(encoding="utf-8")) or {}
            cats = []
            for cat in rules.get("excluded_categories") or []:
                m = cat.get("match")
                pats = (m,) if isinstance(m, str) else tuple(m or ())
                cats.append((cat.get("name", "?"), cat.get("mode", "?"), pats))
            excluded = tuple(cats)
        except Exception as e:
            print(f"[check_data_gap] universe_rules.yaml 读失败(降级空排除): {e}", file=sys.stderr)
    best: dict = {}
    mp = repo / "static-site" / "data" / "board_etf_map.json"
    if mp.exists():
        try:
            etf_map = json.loads(mp.read_text(encoding="utf-8"))
            for iid, cands in (etf_map or {}).items():
                if iid == "_meta" or not isinstance(cands, list):
                    continue
                scored = [c for c in cands if c.get("track_score") is not None]
                if not scored:
                    continue
                top = max(scored, key=lambda c: c["track_score"])
                best[iid] = {"code": str(top.get("code") or ""), "name": str(top.get("name") or ""),
                             "track_score": top.get("track_score")}
        except Exception as e:
            print(f"[check_data_gap] board_etf_map.json 读失败(宇宙判定降级空): {e}", file=sys.stderr)
    _UNIVERSE_CACHE[key] = (excluded, best)
    return _UNIVERSE_CACHE[key]


def _iid_in_excluded(iid: str, excluded: tuple) -> bool:
    """index_id 是否命中排除类别(前缀或全等, 与 signal_kelly_backtest 同款匹配)。"""
    for _nm, _md, pats in excluded:
        if any(iid.startswith(p) or iid == p for p in pats):
            return True
    return False


def _load_trade_dates(repo: Path) -> list[str]:
    """交易日历(data/trade_dates.txt, 升序; app/calendar._CACHE_PATH 同源)。"""
    p = repo / "data" / "trade_dates.txt"
    try:
        return [ln.strip() for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except Exception:
        return []


def _trading_days_gap(repo: Path, a: str, b: str) -> int:
    """a→b 的交易日间隔(trade_dates.txt index 差; a 晚于 b 返回负; 缺历回退自然日差)。
    例: 20260903→20260907(中间 9/4 一个交易日)=2, 20260904→20260907=1。"""
    if not a or not b:
        return 10 ** 6
    ds = _load_trade_dates(repo)
    try:
        return ds.index(b) - ds.index(a)
    except ValueError:
        return _jd(b) - _jd(a)


def _recent_signal_days(repo: Path, n: int) -> tuple[list[str], str]:
    """最近 n 个交易日窗口(交易日历升序, win[0]=窗口首日, win[-1]=T) + 最近完整交易日 T。
    T 语义(设计 §4.1): T = signal_daily MAX(date)(全局不限 buy 系)——当日 signal_daily 已有
    任何信号=当日数据已齐; 9/8 上午运行 T=9/7(9/8 信号盘后才生成)。5 日窗口例: T=9/7 → [9/3,9/4,9/7](9/5-6 周末)或更宽。"""
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return [], ""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        row = conn.execute("SELECT MAX(date) FROM signal_daily").fetchone()
    finally:
        conn.close()
    t = str(row[0] or "") if row else ""
    if not t:
        return [], ""
    ds = _load_trade_dates(repo)
    try:
        ti = ds.index(t)
    except ValueError:
        ti = -1
    if ti < 0:
        # 交易日历缺该日(异常): 回退 signal_daily 自身日期序列
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
        try:
            rows = conn.execute("SELECT DISTINCT date FROM signal_daily ORDER BY date DESC").fetchall()
        finally:
            conn.close()
        ds2 = [str(r[0]) for r in rows if r[0]][:n]
        if not ds2:
            return [], t
        return list(reversed(ds2)), t
    start = max(0, ti + 1 - n)
    return ds[start: ti + 1], t


KELLY_DIAG_PRICE_LIMIT = 32  # 仅前32条加价证据; 完整异常集不截断


def _signal_gap_evidence(d: str, iid: str, sig: str, code: str, freeze: dict) -> dict:
    """仅解释已加载的精确冻结键; 不重实现 producer 的类型漂移兜底/ETF选择。"""
    key = f"{d}|{iid}|{sig}"
    entry = freeze.get(key)
    frozen_code = entry.get("code") if isinstance(entry, dict) else None
    valid_code = (isinstance(frozen_code, str) and len(frozen_code) == 6
                  and frozen_code.isascii() and frozen_code.isdigit())
    return {
        "signal_key": key,
        "exact_freeze_key_present": key in freeze,
        "observed_exact_freeze_key": key if key in freeze else "unknown",
        "resolved_freeze_key": key if valid_code else "unknown",
        "freeze_resolution": ("checker_exact_input_only" if valid_code else
                              "unknown_invalid_exact_entry" if entry is not None else
                              "unknown_fallback_not_evaluated"),
        "producer_resolution": "unknown: producer input identity/context not supplied",
        "frozen_etf": frozen_code if valid_code else "unknown",
        "current_candidate_etf": code,
        "eligibility_evidence": {"checker_current_universe_included": True,
                                 "historical_producer_eligibility": "unknown"},
        "rating_evidence": "unknown: signal_stats not loaded by checker",
        "current_candidate_next_price": {"status": "unknown"},
        "frozen_price_observations": {"status": "unknown_or_budget_exhausted"},
        "missing_context": ["producer freeze path/input identity (checker prefers static-site/data)",
                            "producer date-index fallback resolution if exact key absent",
                            "producer latest_signal_date / price basis / signal_stats 10d score",
                            "producer ETF NAV-date sequence / placeholder defense / mode and fee inputs"],
        "historical_should_trade": "unknown",
    }


def _capture_gap_prices(conn: sqlite3.Connection, evidence: dict, d: str, nxt: str) -> None:
    """同一只读连接最多两次索引点查, 不扫描历史; 不推导实际成交/回测结果。"""
    code = evidence["frozen_etf"]
    if code == "unknown":
        return
    observations = {}
    try:
        for label, day in (("signal_day", d), ("window_next_day", nxt)):
            sql = ("SELECT accum_nav, open, close FROM etf_daily "
                   f"WHERE etf_code=? AND date=? AND {NAV_REAL_WHERE} LIMIT 2")
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql, (code, day)).fetchall()
            if not any("SEARCH " in str(r[3]).upper() and "etf_code=?" in str(r[3])
                       and "date=?" in str(r[3]) for r in plan):
                evidence["frozen_price_observations"] = {"status": "unknown_no_point_index"}
                return
            rows = conn.execute(sql, (code, day)).fetchall()
            observations[label] = {
                "date": day, "status": "row" if len(rows) == 1 else
                ("absent_or_placeholder" if not rows else "unknown_duplicate_rows"),
                "values": dict(zip(("accum_nav", "open", "close"), rows[0])) if len(rows) == 1 else None,
            }
        evidence["frozen_price_observations"] = {
            "status": "observed", "etf_code": code, "rows": observations,
            "scope": "window calendar points only; producer next NAV-date not resolved",
        }
    except Exception as exc:  # 诊断旁路失败不改变原blocked判定
        evidence["frozen_price_observations"] = {"status": "unknown_query_error",
                                                "error_type": type(exc).__name__}


def _archive_signal_gap_diagnostics(repo: Path, records: list[dict], win: list[str]) -> str:
    """完整本轮已检测异常集; 同目录原子写+link发布, 0600且永不覆盖。失败不影响告警。"""
    import uuid

    try:
        run_id = uuid.uuid4().hex
        audit_dir = repo / "data" / "audit" / "signal_gap_diagnostics"
        audit_dir.mkdir(parents=True, exist_ok=True)
        path = audit_dir / f"{run_id}.json"
        payload = {
            "schema_version": 1, "run_id": run_id,
            "recorded_at": datetime.now().astimezone().isoformat(),
            "scope": "checker_detected_missing_only; not a producer execution audit",
            "window": win, "detected_count": len(records), "records_complete": True,
            "price_enrichment_limit": KELLY_DIAG_PRICE_LIMIT,
            "price_enriched_count": sum(r["frozen_price_observations"]["status"] == "observed"
                                        for r in records),
            "fingerprints": {"producer": "unknown", "freeze_input": "unknown",
                             "map_input": "unknown", "signal_input": "unknown",
                             "prices_input": "unknown", "trades_input": "unknown"},
            "records": records,
        }
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=audit_dir) as staging:
            staged = Path(staging) / "diagnostic.json"
            atomic_write_json(staged, payload, mode=0o600)
            os.link(staged, path)
        return str(path)
    except Exception as exc:
        print(f"[check_data_gap] signal gap诊断归档失败: {type(exc).__name__}", file=sys.stderr)
        return "unknown (archive failed)"


def _missing_reason(repo: Path, d: str, iid: str, be: dict, win: list[str], *,
                    evidence: dict | None = None, enrich_prices: bool = False) -> tuple[str, bool]:
    """预计丢弃原因(人话)+ 是否可解释(缺次日价=KELLY_BUY_NEXTDAY 定价前置缺失, 非异常断档)。
    优先查信号对应 ETF 在『下一交易日』的 accum_nav/open 是否齐全; 齐全仍缺 trade → 需人工核查。"""
    code, name = str(be.get("code") or ""), str(be.get("name") or "")
    nxt = next((x for x in win if x > d), "")
    if not nxt:
        return (f"无后续交易日可定价({d} 为窗口最末信号日; 未来不足容差应已跳过, 属异常)", False)
    edb = repo / "data" / "etf_national_team.db"
    if edb.exists():
        conn = sqlite3.connect(f"file:{edb}?mode=ro", uri=True, timeout=30.0)
        try:
            row = _q1(conn, "SELECT accum_nav, open FROM etf_daily WHERE etf_code=? AND date=? "
                            f"AND {NAV_REAL_WHERE}",
                      (code, nxt))
            if evidence is not None:
                evidence["current_candidate_next_price"] = {
                    "date": nxt, "etf_code": code,
                    "status": "row" if row else "absent_or_placeholder",
                    "values": dict(zip(("accum_nav", "open"), row)) if row else None,
                    "scope": "original checker current-candidate observation only",
                }
                if enrich_prices:
                    _capture_gap_prices(conn, evidence, d, nxt)
        finally:
            conn.close()
        if row:
            acc, op = row[0], row[1]
            if acc is None:
                return (f"缺次日({nxt}) accum_nav: {code} {name}(KELLY_BUY_NEXTDAY 次日开盘重定价失败)", True)
            if op is None:
                return (f"缺次日({nxt}) open: {code} {name}(次日开盘重定价无开盘价)", True)
        else:
            return (f"etf_daily 无 {nxt} 记录(无法次日开盘重定价): {code} {name}", True)
    return (f"已具备次日价仍无 trade(需人工核查…可能评级缺失/冻结缺失): {code} {name}", False)


def _kelly_missing_candidates(repo: Path, db: Path, win: list[str], t_prev: str,
                              sig_set: set, excluded: tuple, best_etf: dict) -> list[list[str]]:
    """窗口内宇宙内入样 buy 系信号中「应已入账却没有对应 trade」的候选(单一事实源, 供
    coverage 与 stale 共用, 防双份实现漂移——#102 9/11 SEVERE 误报根治: stale 复用本判定
    做「信号缺席感知」门控)。返回 [[d, iid, sig, code, name], ...]; 空=无应入账缺失。
    口径与 signal_kelly_backtest._build_best_etf 对齐(best_etf 含 key ⟺ map 有 key+非空+有 track_score;
    宇宙外跳过; signal_date>T-1 未来不足容差跳过——次日 open 定价, 天然未入账不算缺失)。"""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        cands = conn.execute(
            "SELECT date, index_id, signal FROM signal_daily "
            "WHERE signal IN ('buy','buy_aux','buy_special','buy_backup') AND date>=? "
            "ORDER BY date, index_id", (win[0],)).fetchall()
    finally:
        conn.close()
    out: list[list[str]] = []
    for d, iid, sig in cands:
        d, iid, sig = str(d), str(iid), str(sig)
        if _iid_in_excluded(iid, excluded):
            continue
        be = best_etf.get(iid)
        if not be:
            continue
        if (d, iid, sig) in sig_set:
            continue
        if t_prev and d > t_prev:
            continue  # 未来不足(signal_date>T-1): 需次日 open 定价, 天然未入账
        out.append([d, iid, sig, str(be.get("code") or "?"), str(be.get("name") or "?")])
    return out


def check_kelly_coverage(repo: Path, today: datetime) -> list[Finding]:
    """checker 6: 信号→交易正向覆盖检查(9/7 断档根治核心, 设计 §4.1)。
    候选=signal_daily 最近 N 交易日 buy 系; 对照 trades 集合; 「有信号无 trade」列出。
    宇宙外跳过; signal_date>T-1 未来不足容差跳过; 落后>=2交易日 SEVERE, =1交易日 WARN。"""
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return [Finding(KELLY_COVERAGE_KEY, "warn", "交易记录覆盖检查跳过(主库缺失)",
                        f"{db} 不存在, kelly_coverage 未执行(环境异常)")]
    trades = _load_trades_obj(repo)
    if trades is None:
        return [Finding(KELLY_COVERAGE_KEY, "severe", "交易记录产物缺失, 覆盖检查无法进行",
                        f"{_trades_path(repo) or KELLY_TRADES_FILE} 不存在/不可读。backtest 未生成产物"
                        f"=交易记录断档最严重形态(9/7 事故同型), 需立即人工核查 signal_kelly_backtest 链路。")]
    sig_set, latest, _ = _scan_trades(trades)
    excluded, best_etf = _load_universe(repo)

    win, T = _recent_signal_days(repo, KELLY_COVERAGE_BACK)
    if not win or not T:
        return [Finding(KELLY_COVERAGE_KEY, "warn", "覆盖检查跳过(无 buy 系信号序列)",
                        "signal_daily 无任何 buy 系信号, 覆盖检查不适用")]
    t_prev = win[-2] if len(win) >= 2 else ""

    cands = _kelly_missing_candidates(repo, db, win, t_prev, sig_set, excluded, best_etf)
    missing: list[tuple[str, str, str, str, str, str, bool]] = []
    freeze = _load_freeze_map(repo) if cands else {}
    diagnostics = []
    for n, (d, iid, sig, code, name) in enumerate(cands):
        evidence = _signal_gap_evidence(d, iid, sig, code, freeze)
        r = _missing_reason(repo, d, iid, best_etf.get(iid, {}), win,
                            evidence=evidence, enrich_prices=n < KELLY_DIAG_PRICE_LIMIT)
        evidence["original_detector_reason"], evidence["original_detector_blocked"] = r
        diagnostics.append(evidence)
        missing.append((d, iid, sig, code, name, r[0], r[1]))
    if not missing:
        return []

    # 断档深度(设计 §4.1 验收口径 L109/L234/L237): T 与 trades 最新 signal_date 的交易日间隔
    #   trades=9/3、T=9/7 → 深度 2 → SEVERE(9/4 信号应 9/7 盘后入账却未入账, 整体断 2 交易日);
    #   修复后 trades=9/4(T-1) → 深度 1; trades=T → 深度 0 无缺失。
    depth = _trading_days_gap(repo, latest, T) if latest else 10 ** 6
    level = "severe" if depth >= KELLY_SEVERE_BACK else "warn"
    # 降级(设计 §4.1): 若所有缺失都集中在「=T-1 且缺次日价」(次日定价前置缺失, 可解释)
    # → 降 WARN 防首日吓人(连续 2 日未恢复自动升级: 深度持续 >=2)。
    if level == "severe":
        explainable = [m for m in missing if m[0] == t_prev and m[6]]
        if len(explainable) == len(missing):
            level = "warn"
    # C 类降级(2026-09-29 告警降噪, #125 方案①「接受缺口+降噪」): missing 全部为
    # 「已具备次日价仍无 trade」(blocked=False, 冻结/评级缺失等不可自动修复形态, 非临时数据缺口)。
    # 权威结论(docs/sigkelly-gap-rootcause-20260928 分支 sigkelly-gap-20260923-rootcause.md):
    # 链路本身正常(09-28 SDC 档已含 44 行, 主档次日入账 by design), 唯一真缺口=sz_div@09-22
    # 撞防前视冻结闸(signal_kelly_backtest.py:436-440)永久无法入账 → 每天重报 SEVERE 无意义, 降 WARN。
    # P0-2 修复(2026-09-29 复审 FAIL 实锤): 冻结降级必须「冻结表实查」命中才允许降 WARN。
    # 原实现只按 blocked=False(已具备次日价仍缺)分类, backtest 真挂(有信号+价齐+trades 无,
    # 未进冻结表)与真·冻结缺失同分支一起降, 把真事故也降成 WARN。
    # 现要求: missing 非空 + 全部 blocked=False + 每条「(冻结表有对应键) 或 (signal_date 当天 trades 有入账)」。
    # 冻结表键格式 {date}|{index_id}|{signal}(_freeze_hit); 同日期参照(_same_date_has_other_trades):
    # d 当天 trades 有 ≥1 条任意信号入账=回测链当天确实在跑, 单点缺口良性特征; d 当天 0 条入账 → 仍 SEVERE。
    frozen_form = bool(missing) and all(
        (not m[6]) and (
            _freeze_hit(freeze, m[0], m[1], m[2], m[3])
            or _same_date_has_other_trades(sig_set, m[0])) for m in missing)
    if level == "severe" and frozen_form:
        level = "warn"

    items = []
    for d, iid, sig, code, name, reason, blocked in missing:
        lag = _trading_days_gap(repo, d, T)  # 该信号相对 T 落后交易日数
        tag = "缺次日价" if blocked else "次日价已齐仍缺"
        items.append(f"  • {d} {iid}({sig}) → 当前候选 {code} {name}, 相对 T={T} 落后 {lag} 交易日"
                     f"[仅当前候选检查: {tag}] — {reason}")
    detail = (f"signal_daily 最近 {len(win)} 个交易日 buy 系信号中, {len(missing)} 条当前映射候选信号"
              f"在 signal_kelly_trades.json 无对应交易记录(trades 最新 {latest or '无'}, 断档深度 {depth} 交易日):"
              f"<br>{'<br>'.join(items)}"
              f"<br>最近完整交易日 T={T}; 断档深度 = T 与 trades 最新 signal_date 的交易日间隔"
              f"(≥{KELLY_SEVERE_BACK}=SEVERE 断档, 9/7 事故形态; =1=次日定价窗内; 全缺集中在 =T-1 且缺次日价时降 WARN; "
              f"全缺均为「次日价已齐仍缺**且(冻结表命中 或 同日期 trades 有入账)**」时降 WARN —— "
              f"冻结表 signal_kelly_etf_freeze.json 实查每条「日期|指数|信号」键, 或 signal_date 当天 "
              f"trades 有 ≥1 条任意信号入账(回测链当天确实在跑, 单点缺口良性特征); 两者皆无(当天 0 条入账)不降, "
              f"2026-09-29 #125 方案① + P0-2 加固)。"
              f"<br>影响待核实: 当前候选无对应交易不等于历史应成交；需区分真实停更与防前视拒补/无评级/不可定价。"
              f"<br>日志: {repo}/data/logs/update_all_launchd.log + deploy_*.log(signal_kelly_backtest 阶段)。"
              f"<br>建议: 先核对 producer 同轮冻结输入、类型漂移兜底、signal_stats 10d 评级及真实定价条件。"
              f"历史无冻结时保留独立 frozen_missing 告警，不能用当前候选ETF补冻或凭候选价齐认定应成交。"
              f"只有精确命中 signal_kelly_frozen_missing_accepted.json 才是已登记接受；本检测未核验该登记。"
              f"补价/重跑须先取得可信的历史ETF选择和数据源证据。")
    title = (f"交易记录断档: {len(missing)} 个当前映射候选无对应交易(断档深度 {depth} 交易日)"
             if not (frozen_form and level == "warn") else
              f"交易记录缺 {len(missing)} 条候选(冻结命中或同日期有别的入账，资格待核，断档深度 {depth})")
    # 告警路由/subject/key/等级已确定; 诊断只追加正文, 不参与判定。
    archive = _archive_signal_gap_diagnostics(repo, diagnostics, win)
    from html import escape
    preview = []
    for record in diagnostics[:10]:
        try:
            preview.append(escape(json.dumps(record, ensure_ascii=False)))
        except (TypeError, ValueError):
            preview.append("unknown (diagnostic preview serialization failed)")
    detail += ("<br>同轮诊断: 上述原检测价证据仅针对当前候选ETF, 不能证明历史应成交。"
               "精确冻结键未命中时不另选ETF, 真实解析器可能使用类型漂移兜底; 解析结果unknown。"
               "评级/历史资格/producer上下文未加载=unknown; 不据此回填或接受缺口。"
               f"<br>完整已检测异常 {len(diagnostics)} 条(价格补证最多{KELLY_DIAG_PRICE_LIMIT}条, "
               f"正文诊断预览最多10条); 归档: {escape(archive)}"
               f"<br>{'<br>'.join(preview)}")
    return [Finding(KELLY_COVERAGE_KEY, level, title, detail)]


def check_kelly_stale(repo: Path, today: datetime) -> list[Finding]:
    """checker 7: 交易记录产物新鲜度(9/7「时间戳新内容旧」双保险, 设计 §4.2)。
    B1 trades 最新 signal_date<T-1 → SEVERE; B2 产物 mtime >48h(周末按交易日放宽) → SEVERE;
    B3 nav 最新日>=T 但 trades<=T-2 → SEVERE + 缺 nav 前3 ETF(QDII 降 info)。
    #102 信号缺席感知(2026-09-11 SEVERE 误报根治): B1/B3 时间戳机械对比前先看「最近窗口内
    宇宙内入样 buy 系信号是否应入账却未入账」(复用 kelly_coverage 同源 _kelly_missing_candidates,
    单源防漂移)——窗口内根本没有应入账 buy 信号(trades 停更=无信号可入账, 属正确状态)时,
    B1/B3 不升 SEVERE(最多 WARN), 只有 coverage 层面确有缺失(coverage missing 非空)才允许 SEVERE。"""
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return [Finding(KELLY_STALE_KEY, "warn", "交易记录新鲜度检查跳过(主库缺失)",
                        f"{db} 不存在, kelly_stale 未执行(环境异常)")]
    trades = _load_trades_obj(repo)
    tp = _trades_path(repo)
    if trades is None or tp is None:
        return [Finding(KELLY_STALE_KEY, "severe", "交易记录产物缺失, 新鲜度检查无法进行",
                        f"{tp or KELLY_TRADES_FILE} 不存在/不可读。存在产物或已刷新需人工确认。")]
    sig_set, latest, _ = _scan_trades(trades)
    excluded, best_etf = _load_universe(repo)

    win, T = _recent_signal_days(repo, KELLY_COVERAGE_BACK)
    t_prev = win[-2] if win and len(win) >= 2 else ""
    out: list[Finding] = []

    # 覆盖源推进日: etf_daily accum_nav 最新日(KELLY_BUY_NEXTDAY 定价源; nav 未到 T=T 日价未齐,
    # T-1 信号还在定价窗内, 未入账属正常时序——9/8 上午盘中场景, 22:35 盘后 nav 已齐才判真断档)。
    # 盘中占位行(etf_name=etf_code 同值假数据)不算真价: 用 NAV_REAL_WHERE 排除,
    # 否则 MAX(date) 被占位行推到当日 → nav_ready 假 True → B1/B3 假 SEVERE(F2 返修)
    edb = repo / "data" / "etf_national_team.db"
    nav_max = ""
    if edb.exists():
        conn = sqlite3.connect(f"file:{edb}?mode=ro", uri=True, timeout=30.0)
        try:
            nav_row = conn.execute(
                f"SELECT MAX(date) FROM etf_daily WHERE accum_nav IS NOT NULL AND {NAV_REAL_WHERE}").fetchone()
            nav_max = str(nav_row[0] or "") if nav_row else ""
        finally:
            conn.close()

    # 信号缺席感知(#102): 最近窗口内宇宙内入样 buy 系信号是否有「应入账却未入账」(coverage 同源判定)。
    #   cov_missing 非空 → 确实有信号缺 trade → B1/B3 时间戳对比才允许升 SEVERE(9/7 真断档形态);
    #   cov_missing 空 → 窗口内无应入账信号(或全部已入账/全部未来不足跳过)→ trades 停更是正确状态,
    #   09-11 场景: 9/10 无 buy 系信号、9/11 有但 KELLY_BUY_NEXTDAY=1 次日开盘定价 9/14 才入账,
    #   trades 停 9/9 属正常 → B1/B3 降级不报 SEVERE(防 SEVERE 误报, researcher #110 实锤)。
    if latest and t_prev:
        cov_missing = _kelly_missing_candidates(repo, db, win, t_prev, sig_set, excluded, best_etf)
        if cov_missing:
            # C 类降级(2026-09-29 #125 方案①「接受缺口+降噪」): 窗口内缺失全部为
            # 「已具备次日价仍无 trade」(blocked=False, 冻结/评级缺失等不可自动修复形态,
            # 典型=sz_div@09-22 撞防前视冻结闸 signal_kelly_backtest.py:436-440 永久无法入账)
            # → 视同信号缺席: trades 停更是正确状态, B1/B3 不升 SEVERE(防每日重报)。
            # P0-2 加固(2026-09-29 复审 FAIL): 每条都要「冻结表实查命中 或 同日期 trades 有入账」
            # (有「日期|指数|信号」键 或 signal_date 当天有 ≥1 条任意信号入账)才允许降;
            # backtest 真挂(有信号+价齐+trades 无, 未进冻结表+当天 0 条入账) → all_frozen=False → 保持 SEVERE。
            _freeze = _load_freeze_map(repo)
            all_frozen = all(
                (not _missing_reason(repo, d, iid, best_etf.get(iid, {}), win)[1])
                and (
                    _freeze_hit(_freeze, d, iid, sig, str(best_etf.get(iid, {}).get("code") or ""))
                    or _same_date_has_other_trades(sig_set, d))
                for d, iid, sig, code, name in cov_missing)
            no_expected_buys = all_frozen
        else:
            no_expected_buys = True
    else:
        no_expected_buys = False
    kelly_stale_gate_severe = not no_expected_buys  # False=信号缺席/全冻结, 禁止 B1/B3 升 SEVERE

    # B1: 最新 signal_date 应 >= T-1(KELLY_BUY_NEXTDAY: T-1 信号在 T 盘后必有次日(T 日) open 可定价, 必须入账)
    # nav 未推进到 T(次日价未齐) → 降 WARN 定价窗内, 不吓人(L172 括号语义)
    if latest and t_prev and latest < t_prev:
        nav_ready = bool(nav_max and T and nav_max >= T)
        # #102 信号缺席门控: 窗口内无应入账 buy 信号 → 即使 nav 已齐也不判 SEVERE(9/11 误报根治)
        b1_gated = nav_ready and kelly_stale_gate_severe
        if b1_gated:
            b1_title = f"交易记录最新信号日 {latest} 落后(应≥{t_prev})"
            b1_nav_txt = (f"覆盖源 etf_daily accum_nav 最新日={nav_max or '无'} ≥ T → T-1 信号应有 trade 却无"
                          f" = 9/7 断档同形态(产物有但内容旧, backtest rc=0/deploy 全绿照样漏)。")
        elif no_expected_buys:
            b1_title = f"交易记录最新信号日 {latest} 未更新(最近窗口无应入账 buy 信号, 停更属正常)"
            b1_nav_txt = (f"最近 {len(win)} 个交易日窗口内无「宇宙内入样 buy 系信号且应已入账却缺失」"
                          f"(全部已入账、全部处于 KELLY_BUY_NEXTDAY 次日开盘定价窗内, 或全部为冻结表命中/"
                          f"同日期 trades 有入账的接受缺口形态——2026-09-29 #125 方案①接受缺口降噪), "
                          f"trades 停在 {latest} 是正确状态"
                          f", 不误报 SEVERE(#102 信号缺席感知, 09-11 场景 9/10 无 buy 系信号/9/11 信号 9/14 才入账)。")
        else:
            b1_title = f"交易记录最新信号日 {latest} 未更新(T 日价未齐, 定价窗内)"
            b1_nav_txt = (f"覆盖源 etf_daily accum_nav 最新日={nav_max or '无'} < T → T 日价未齐, "
                          f"T-1 信号尚在次日定价窗内, 属正常时序(22:35 盘后价齐才升级 SEVERE)。")
        b1_detail = (f"signal_kelly_trades.json 最新 signal_date={latest}, 最近完整交易日 T={T}(T-1={t_prev})。<br>"
                     f"{b1_nav_txt}<br>"
                     f"影响: 首页模拟回测弹窗/lab 凯利卡交易记录停在 {latest}。<br>"
                     f"日志: {repo}/data/logs/update_all_launchd.log + deploy_*.log。<br>"
                     f"建议: 补 etf_daily 次日价后重跑 export/signal_kelly_backtest。")
        out.append(Finding(KELLY_STALE_KEY, "severe" if b1_gated else "warn", b1_title, b1_detail))

    # B2: 产物新鲜度判据 = 文件 mtime 单源(周末/节假日按最近交易日放宽)。
    # #250② 复核: 该产物自 #222 起已撤 generated_at 键, 旧版"generated_at/mtime 双源取较旧"分支
    # 恒为死代码(永远是 mtime), 但文案仍写双源 → 误导排查者按不存在的键找问题。改单源 mtime, 措辞同源。
    fresh_ts = datetime.fromtimestamp(tp.stat().st_mtime)
    fresh_ok = (today - fresh_ts).total_seconds() < KELLY_STALE_MAX_H * 3600
    t_date = None
    if T:
        try:
            t_date = datetime.strptime(T, "%Y%m%d")
        except Exception:
            pass
    if t_date and fresh_ts.date() >= t_date.date():
        fresh_ok = True  # 产物在最近交易日内生成(周末/节假日 48h 窗口放宽)
    if not fresh_ok:
        age_h = (today - fresh_ts).total_seconds() / 3600
        out.append(Finding(
            KELLY_STALE_KEY, "severe",
            f"交易记录产物生成于 {fresh_ts:%Y-%m-%d %H:%M}, 距今 {age_h:.0f}h(>{KELLY_STALE_MAX_H}h)",
            f"signal_kelly_trades.json 已 {age_h:.0f} 小时未刷新(判据=文件最后写入时间 mtime; 上限 {KELLY_STALE_MAX_H}h, "
            f"周末按最近交易日 {T} 放宽)。<br>backtest 连续未跑或跑挂但旧产物保留——B1 抓内容旧,B2 抓时间戳也旧。<br>"
            f"日志: {repo}/data/logs/update_all_launchd.log + deploy_*.log。<br>"
            f"建议: 人工重跑 export(含 signal_kelly_backtest 阶段)确认链路健康。"))

    # B3: 覆盖源新鲜度前置——nav 已到 T 但 trades 只到 T-2 及更早 → 断档 + 缺 nav 前3 ETF(QDII 降 info)
    t_prev2 = win[-3] if win and len(win) >= 3 else ""
    if edb.exists() and T and t_prev2:
        conn = sqlite3.connect(f"file:{edb}?mode=ro", uri=True, timeout=30.0)
        try:
            lacking = []
            if nav_max and nav_max >= T and latest and latest <= t_prev2:
                rows3 = conn.execute(
                    "SELECT etf_code, etf_name, MAX(date) FROM etf_daily "
                    f"WHERE date>=? AND accum_nav IS NOT NULL AND {NAV_REAL_WHERE} "
                    "GROUP BY etf_code ORDER BY MAX(date) ASC LIMIT 3", (win[0],)).fetchall()
                lacking = [r for r in rows3]
        finally:
            conn.close()
        if lacking:
            non_qdii = [r for r in lacking if not _is_qdii(str(r[1] or ""))]
            codes_txt = "; ".join(f"{r[0]}[{r[1]}] 止步 {r[2]}" for r in lacking)
            # #102 信号缺席门控: 窗口内无应入账 buy 信号 → trades 停更是正确状态, B3 降 WARN
            b3_gated = kelly_stale_gate_severe
            b3_title = (f"净值已到 {nav_max}(≥T={T}) 但交易记录仅到 {latest}(≤T-2={t_prev2})" if b3_gated
                        else f"净值已到 {nav_max} 但交易记录仅到 {latest}(窗口无应入账 buy 信号, 正常)")
            b3_detail = (f"etf_daily accum_nav 最新日 {nav_max} ≥ 最近完整交易日 {T}, 而 trades 最新 "
                         f"signal_date={latest} ≤ T-2={t_prev2} → 断档(9/7 形态: nav 齐但 9/4 未入账)。"
                         if b3_gated else
                         f"etf_daily accum_nav 最新日 {nav_max} ≥ 最近完整交易日 {T}, trades 最新 "
                         f"signal_date={latest}, 但最近 {len(win)} 交易日窗口内无应入账 buy 信号"
                         f"(全部已入账或处于 KELLY_BUY_NEXTDAY 次日开盘定价窗内), 停更属正确状态, "
                         f"不误报 SEVERE(#102 信号缺席感知)。")
            if non_qdii or not all(_is_qdii(str(r[1] or "")) for r in lacking):
                out.append(Finding(
                    KELLY_STALE_KEY, "severe" if b3_gated else "warn", b3_title,
                    f"{b3_detail}<br>最新 nav 也缺的前 3 ETF: {codes_txt}。<br>"
                    f"建议: 补缺价 ETF 的 etf_daily 后重跑 export(含 signal_kelly_backtest)。"))
            else:
                out.append(Finding(
                    KELLY_STALE_KEY, "info",
                    f"净值已到 {nav_max} 但 trades 止步 {latest}, 缺价均为 QDII 跨境时滞(正常)",
                    f"前 3 缺 nav ETF: {codes_txt}。QDII T+1 净值时滞属正常, 不告警。"))

    if not out:
        return []
    return out


def check_kelly_backtest_fail(repo: Path, today: datetime) -> list[Finding]:
    """checker 8: backtest/deploy 链路运行证据(防「任务没跑/跑挂了但旧产物还在」, 设计 §4.3)。
    C1 最近成功 deploy(deploy_*.log 含「退出码=0」)距今 >2 天 → WARN;
    C2 最新 deploy_*.log 尾部 rc 行无「退出码=0」→ WARN(最近 deploy 未知/失败, kelly 产物可能未刷新)。
    无 DB 依赖。"""
    logdir = repo / "data" / "logs"
    out: list[Finding] = []
    logs = sorted([p for p in logdir.glob("deploy_*.log") if p.is_file()],
                  key=lambda p: p.stat().st_mtime, reverse=True) if logdir.exists() else []
    ok_anchor = KELLY_DEPLOY_OK_ANCHOR

    # C1: 最近成功 deploy 距今
    succ = None
    for p in sorted(logs, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            if ok_anchor in p.read_text(encoding="utf-8", errors="replace"):
                succ = p
                break
        except Exception:
            continue
    if succ is None:
        out.append(Finding(
            KELLY_BT_FAIL_KEY, "warn",
            "无任何成功 deploy 记录(最近成功 deploy 距今过久)",
            f"{logdir}/deploy_*.log 中找不到含「{ok_anchor}」的成功行——最近一次成功 deploy 距今 >"
            f"{KELLY_FAIL_MAX_DAYS} 天或从未成功。<br>kelly 产物(signal_kelly_trades.json)可能长期未随 "
            f"deploy 刷新。建议人工重跑 deploy/export 确认链路。"))
    else:
        age_d = (today - datetime.fromtimestamp(succ.stat().st_mtime)).total_seconds() / 86400
        if age_d > KELLY_FAIL_MAX_DAYS:
            out.append(Finding(
                KELLY_BT_FAIL_KEY, "warn",
                f"最近成功 deploy 距今 {age_d:.1f} 天(>{KELLY_FAIL_MAX_DAYS} 天)",
                f"最近成功 deploy 日志: {succ.name}(mtime 距今 {age_d:.1f} 天), 之后所有 deploy 均失败或无记录。<br>"
                f"kelly 产物 stops 常随 deploy 刷新, 长期无成功 deploy=backtest 链路疑停机。"
                f"建议人工核查 deploy.sh 失败点。"))

    # C2: 最新 deploy 尾部 rc 行
    if logs:
        latest_log = logs[0]
        # 改动9(2026-09-29): 最新 deploy 日志 mtime 距今 <30min 时跳过 C2(等下一轮)。
        # deploy 定时任务 17:50 起, 紧邻时点检查时 deploy 可能仍在跑/刚结束但成功行尚未写入,
        # 此时尾行无「退出码=0」属正常, 不判 WARN; 下一轮(≥30min 后)仍未出现成功行才报警。
        c2_age_min = (today - datetime.fromtimestamp(latest_log.stat().st_mtime)).total_seconds() / 60
        if c2_age_min < KELLY_C2_GRACE_MIN:
            return out
        tail = b""
        try:
            # 用 Path.stat() 取 size; open 后 f 是 io.BufferedReader 无 .stat() 方法,
            # 原实现每次必抛 AttributeError 被吞 → tail 恒空 → 「退出码=0」不命中 → 每天假 WARN(F1 必现 bug)
            size = latest_log.stat().st_size
            with open(latest_log, "rb") as f:
                f.seek(max(0, size - 2000))
                tail = f.read()
        except Exception as e:
            print(f"[check_data_gap] C2 读 deploy 日志尾部失败 {latest_log}: {e}", file=sys.stderr)
            tail = b""
        tail_txt = tail.decode("utf-8", errors="replace")
        if ok_anchor not in tail_txt:
            out.append(Finding(
                KELLY_BT_FAIL_KEY, "warn",
                f"最近 deploy({latest_log.name})无成功标记, kelly 产物可能未刷新",
                f"最新 deploy 日志 {latest_log.name} 尾部 {len(tail_txt)} 字节内未找到「{ok_anchor}」"
                f"(成功行格式: 「=== deploy.sh 结束 ... 退出码=0 ===」)。<br>"
                f"最近一次 deploy 未知/失败(deploy 在跑或中途退出, rc≠0 不写成功行)。kelly 产物可能未随本次 deploy 刷新。<br>"
                f"日志: {latest_log}<br>建议: 查看该 deploy 日志尾部失败行定位。"))
            return out  # C2 命中即回(避免重复)
    return out


# ── checker 16/17/18: 每日必达清单看门狗(#407, 2026-12-20) ──
#    设计: docs/ops/mustreach-watchdog-design-20261220.md(用户拍板口径「只认最终产物在不在,
#    不看过程退出码」)。背景: 主速递断发 14 个交易日(12-01~12-18, import 断链)期间四通道
#    全盲区(TASKS 漏跑绿 / 耗时绿 / 主链 rc=0 / ops 事件进 alert_state.json 同键抑制),
#    全站此前没有一个检查器按「最终产物在不在」判 —— 本族补上产物级兜底(12 项产品
#    A1-A5 / B1-B4 / C1-C5, 见设计 §2 表)。
#    告警键 mustreach:{product} 走 run_alerts 每日一发+恢复语义(与 O1 黑洞正相反):
#    **绝不传 notify.py --dedup-key、绝不走 alert_state.json 抑制通道**(设计 §4.3)。
#    观测源三层(设计 §1.2, 云上 2026-12-18 实样核对): 台账 subject 行(通知类)/文件日期
#    字段或 mtime(产物类)/DB MAX(date)(采集类); subject 日期格式按产品各异(见提取器注释)。

MUSTREACH_LEDGER_WINDOW_DAYS = 21  # 台账只读近 21 自然日(设计 §4.1; 全量 3166 行毫秒级, 窗口防逐日全扫)
MUSTREACH_MAX_BACK = 30           # 连续缺失回溯上限(交易日), 防日历异常时死循环
MUSTREACH_LEDGER_KEY = "mustreach:ledger_unreadable"  # 台账不可判定独立 warn 键(L60 家族, 设计 §4.4-4)

# A 组(通知类, 判据 = 台账当日有匹配 subject 行)。元组: (product_id, 显示名, subject 日期
# 提取器(→YYYYMMDD, 不匹配返回 ""), 截止时刻(HH,MM), 级别)。
# 截止语义(设计 §4.2 deadline 表): 检查时刻已过截止 → 断言当日 T; 未过截止(在飞) → 断言
# T-1(前一交易日), 在飞产品零误报。日期从 subject 而非 ts 取 —— 主速递晚发时 subject 日期
# 才是产物归属日(ts 可能跨日); 实样: A1「[情绪速递·T日盘后] 2026-12-18 周一 | …」、
# A2「[补充速递·T日] 2026-12-18 周五 | …」、A3「📊 每日速递 20261218:…」、
# A4「[每日速递] 20261218」、A5「[盘中实时·买卖点信号] 20261218 …」(收盘版「[买卖点信号] …」)。
_MUSTREACH_A1_PREFIX = "[情绪速递·T日盘后] "
_MUSTREACH_A2_PREFIX = "[补充速递·T日] "
_MUSTREACH_A3_PREFIX = "📊 每日速递 "
_MUSTREACH_A4_PREFIX = "[每日速递] "
_MUSTREACH_A5_MARKER = "买卖点信号] "


def _mrd_iso(prefix: str, s: str) -> str:
    """前缀匹配后取 10 位 ISO 日期(YYYY-MM-DD)→ YYYYMMDD。"""
    if not s.startswith(prefix):
        return ""
    d = s[len(prefix): len(prefix) + 10]
    return d.replace("-", "") if len(d) == 10 and d[4] == "-" else ""


def _mrd_ymd(prefix: str, s: str) -> str:
    """前缀匹配后取 8 位 YYYYMMDD。"""
    if not s.startswith(prefix):
        return ""
    d = s[len(prefix): len(prefix) + 8]
    return d if len(d) == 8 and d.isdigit() else ""


def _mrd_contains(marker: str, s: str) -> str:
    """包含匹配(盘中/收盘两形态)后取 marker 之后的 8 位 YYYYMMDD。"""
    i = s.find(marker)
    if i < 0:
        return ""
    d = s[i + len(marker): i + len(marker) + 8]
    return d if len(d) == 8 and d.isdigit() else ""


# (product_id, 显示名, 提取器, 截止 HH:MM, 级别, 阈值 N)
# 截止值来源(设计 §4.2 deadline 表, = schedule 时点 + 云上实测 TimeoutStartSec + 30min 缓冲):
# A2 20:25+10min → 21:05 / A4 20:45+10min → 21:25 / A1 17:50+5h36m → 23:26 /
# A3 20:40+29min → 23:10 / A5(check_signals 在 update_all 前段 17:50 起内嵌, 22:00 前后出) → 22:30。
_MUSTREACH_DELIVERIES = [
    ("daily_summary_main", "主速递[情绪速递·T日盘后]",
     lambda s: _mrd_iso(_MUSTREACH_A1_PREFIX, s), (23, 26), "severe", 1),
    ("daily_summary_supplement", "补充速递[补充速递·T日]",
     lambda s: _mrd_iso(_MUSTREACH_A2_PREFIX, s), (21, 5), "severe", 1),
    ("daily_brief", "每日速递邮件(📊 gen_daily_brief)",
     lambda s: _mrd_ymd(_MUSTREACH_A3_PREFIX, s), (23, 10), "severe", 1),
    ("brief_push", "brief_push 推送[每日速递]",
     lambda s: _mrd_ymd(_MUSTREACH_A4_PREFIX, s), (21, 25), "severe", 1),
    ("signal_email", "信号邮件[买卖点信号]",
     lambda s: _mrd_contains(_MUSTREACH_A5_MARKER, s), (22, 30), "warn", 1),
]

# C 组(DB 采集族, 判据 = MAX(date) 落后最近交易日 ≥N 交易日)。外部披露类 N=2(跨市场
# 假日/晚发布容错, 设计 §4.2 拍板); gold/oil 周六夜盘写周六日期 → 判据天然容差(多写不惩罚)。
# C1 美股指数在 **index_daily 表**(index_id=us_dji/us_ixic/us_spx/us_ndx, us_stock_morning.py
# upsert_index_rows 落表; 设计 §1.2 误记 daily_metric, 云上 2026-12-20 实测修正)+ us10y 在
# daily_metric。C2 us_futures_* 为 LIKE 模式(39 个 metric_id, 云上实核)。
_MUSTREACH_DB = [
    ("us_index", "美股指数/美债",
     [("index_daily", "index_id", "us_dji"), ("index_daily", "index_id", "us_ixic"),
      ("index_daily", "index_id", "us_spx"), ("index_daily", "index_id", "us_ndx"),
      ("daily_metric", "metric_id", "us10y")]),
    ("us_futures", "外盘期货 us_futures_*",
     [("daily_metric", "metric_id", "us_futures_es_price")]),  # 代表键, 实际按 LIKE 'us_futures_%' 整族查
    ("gold_oil", "黄金/原油(gold/oil)",
     [("daily_metric", "metric_id", "gold"), ("daily_metric", "metric_id", "oil")]),
    ("lhb", "龙虎榜(lhb_count/lhb_inst_net)",
     [("daily_metric", "metric_id", "lhb_count"), ("daily_metric", "metric_id", "lhb_inst_net")]),
    ("a_fund_margin", "融资融券(a_fund_margin)",
     [("daily_metric", "metric_id", "a_fund_margin")]),
]
MUSTREACH_DB_SEVERE_BACK = 2  # 外部披露类阈值 N=2(设计 §4.2; 美股假日连休最多撞 1 个 A 股交易日, 留 1 天裕量)


def _load_ledger_rows(repo: Path, now: datetime) -> tuple[list[dict], int] | None:
    """读近 21 自然日台账行。返回 None = 不可判定(缺文件/零可解析行, L60 家族)。

    台账行 = notify.py 真实外发才记账(scripts/notify.py _record_ledger), 行含
    ts("YYYY-MM-DD HH:MM:SS")/subject(空白已压缩)/channels 等字段。"""
    p = repo / "data" / "alerts" / "alert_ledger.jsonl"
    if not p.exists():
        return None
    try:
        text = p.read_text(encoding="utf-8")
    except Exception as e:
        print(f"[check_data_gap] alert_ledger 读失败: {e}", file=sys.stderr)
        return None
    cutoff = (now - timedelta(days=MUSTREACH_LEDGER_WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows: list[dict] = []
    bad = 0
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            r = json.loads(ln)
            ts = str(r.get("ts") or "")
            if len(ts) < 19 or ts[:19] < cutoff:
                bad += 1
                continue
            rows.append(r)
        except Exception:
            bad += 1
    if not rows:
        return None  # 有文件但窗口内零可解析行 = 无法判定(不判全表缺失)
    return rows, bad


def _signal_daily_has_rows(repo: Path, d: str) -> bool:
    """A5 条件必达前置: signal_daily 当日(d)有任意信号行(有信号才必达一封信号邮件;
    无信号日不发是设计内(check_signals 无新信号 return 0), 不告警)。"""
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return False  # 主库缺失由其他 checker 报; A5 本就 warn 档, 不可判定→不告警
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
        try:
            row = conn.execute("SELECT COUNT(*) FROM signal_daily WHERE date=?", (d,)).fetchone()
        finally:
            conn.close()
        return bool(row and int(row[0] or 0) > 0)
    except Exception:
        return False  # 库/表异常同样不可判定, 不告警


def check_mustreach_deliveries(repo: Path, today: datetime) -> list[Finding]:
    """checker 16: A1-A5 通知类必达(台账 subject 行)。非交易日不判。

    每产品取「deadline 已过的最近交易日 D*」从新到旧数连续缺失交易日数, ≥N 即告警
    (detail 带连续缺失天数, run_alerts 每日一发+恢复, 设计 §4.3)。"""
    ds = _load_trade_dates(repo)
    t = today.strftime("%Y%m%d")
    if t not in ds:
        return []
    lti = ds.index(t)
    lt = ds[lti]
    prev = ds[lti - 1] if lti > 0 else None
    loaded = _load_ledger_rows(repo, today)
    if loaded is None:
        return [Finding(
            MUSTREACH_LEDGER_KEY, "warn",
            "每日必达检测不可判定: 通知台账缺失或不可解析(alert_ledger.jsonl)",
            f"{repo / 'data' / 'alerts' / 'alert_ledger.jsonl'} 不存在, 或近 "
            f"{MUSTREACH_LEDGER_WINDOW_DAYS} 天零可解析行。<br>"
            f"期望格式: 每行 JSON 含 ts(\"YYYY-MM-DD HH:MM:SS\")/subject 字段(notify.py "
            f"真实外发才记账)。<br>台账不可读时**不判全表缺失**(L60 家族: 不可判定 ≠ 全缺), "
            f"A1-A5 五个通知类必达产物本轮无法核对; 修复台账后自动恢复。")]
    rows, _bad = loaded
    present: dict[str, set[str]] = {pid: set() for pid, *_ in _MUSTREACH_DELIVERIES}
    for r in rows:
        s = str(r.get("subject") or "")
        for pid, _nm, ext, *_rest in _MUSTREACH_DELIVERIES:
            d = ext(s)
            if d:
                present[pid].add(d)
    now_hm = (today.hour, today.minute)
    out: list[Finding] = []
    for pid, name, _ext, dl, level, n_th in _MUSTREACH_DELIVERIES:
        d_star = lt if now_hm >= dl else prev
        if not d_star:
            continue  # 日历首日无 T-1, 跳过不误报
        i = ds.index(d_star)
        miss, last_ok = 0, ""
        while i >= 0 and miss < MUSTREACH_MAX_BACK:
            if ds[i] in present[pid]:
                last_ok = ds[i]
                break
            miss += 1
            i -= 1
        if miss < n_th:
            continue
        if pid == "signal_email" and not _signal_daily_has_rows(repo, d_star):
            continue  # 条件必达: 当日无信号行 → 不发信号邮件是设计内
        miss_txt = f">={MUSTREACH_MAX_BACK}" if miss >= MUSTREACH_MAX_BACK else str(miss)
        out.append(Finding(
            f"mustreach:{pid}", level,
            f"必达产物【{name}】已连续 {miss_txt} 个交易日缺失",
            f"通知台账 alert_ledger.jsonl 中, 自 {d_star} 起回溯 {miss_txt} 个交易日无该产物"
            f"的 subject 行(最近一档在台账: {last_ok or '近 21 天窗口内无'})。<br>"
            f"口径: 只认最终产物(用户拍板), 不看过程退出码 —— 任务 rc=0 但产物没出的形态"
            f"(12-01~12-18 主速递 import 断链事故形态)由本检查器兜底。<br>"
            f"判据: deadline 已过的最近交易日 D*={d_star}(截止 {dl[0]:02d}:{dl[1]:02d}, "
            f"检查时刻 {now_hm[0]:02d}:{now_hm[1]:02d}); 阈值 N={n_th}。<br>"
            f"建议: 查该产品生产链日志(update_all.sh / trade-daily-summary-supplement / "
            f"trade-daily-brief / trade-brief-push / check_signals 对应段), 修复后次日自动恢复。"))
    return out


def check_mustreach_files(repo: Path, today: datetime) -> list[Finding]:
    """checker 17: B1-B4 前端数据产物必达(文件日期字段 / mtime)。非交易日不判。

    B1/B2 N=1 severe(确定性内链产物, 缺一天=链路断); B3/B4 低档 warn(用户可感但
    非资金类风险, 设计 §4.2)。B1 截止 22:05 → 当日发现; B2 截止 23:10 → 次日发现。"""
    ds = _load_trade_dates(repo)
    t = today.strftime("%Y%m%d")
    if t not in ds:
        return []
    lti = ds.index(t)
    lt = ds[lti]
    prev = ds[lti - 1] if lti > 0 else None
    sdir = repo / "static-site" / "data"
    out: list[Finding] = []

    # B1 summary_history.json(intraday 20:35 轮写入): items[0].date 落后 D*(=当日) ≥1 交易日
    p = sdir / "summary_history.json"
    d0, why = "", ""
    if not p.exists():
        why = "产物文件缺失"
    else:
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
            items = doc.get("items") if isinstance(doc, dict) else doc
            if not (isinstance(items, list) and items and items[0].get("date")):
                raise ValueError("items 为空或缺 date 字段")
            d0 = str(items[0].get("date"))[:8]
        except Exception as e:
            why = f"产物文件不可解析/无最新条目({e})"
    if why or not d0:
        out.append(Finding(
            "mustreach:summary_history", "severe",
            f"必达产物【summary_history.json 收盘速递历史】缺报({why or '无 date'})",
            f"{p} {why or '读不到 items[0].date'}。按该产品缺报, 不级联(设计 §4.4-4)。<br>"
            f"生产链: intraday 20:35 轮(intraday_snapshot.py 写入)。建议查 intraday_snapshot 日志。"))
    else:
        lag = _trading_days_gap(repo, d0, lt)
        if lag >= 1:
            out.append(Finding(
                "mustreach:summary_history", "severe",
                f"必达产物【summary_history.json】已 {lag} 个交易日未更新(最新 {d0})",
                f"items[0].date={d0}, 落后最近交易日 {lt} 达 {lag} 交易日。<br>"
                f"影响: 前端收盘速递历史弹窗读到旧日数据。<br>"
                f"生产链: intraday 20:35 轮(intraday_snapshot.py 写入)。建议查当日 intraday 日志。"))

    # B2 daily_brief.json(gen_daily_brief 20:40): meta.date 落后 D*(=前一交易日, 截止 23:10
    # 在飞语义) ≥1 交易日。当日已写(meta.date=lt)则 gap 为负, 天然不误报。
    # P1-4(2026-12-25) 追加内容下限: text(dict)展平后必须 >=DAILY_BRIEF_MIN_TEXT 字符 ——
    # 原判据只看 meta.date, 正文被清空/只剩空键仍判健康。另外内容层断言 meta.date==当日 T
    # (brief 20:40 生成, 22:35 应在场; 与 B2 的 T-1 缺报口径不同 —— T-1 不再静默, 发内容 warn);
    # 连续缺报(B2 lag>=1 交易日)仍走 severe, 不被内容 warn 顶掉。
    if prev:
        p = sdir / "daily_brief.json"
        d0, date_why, content_why = "", "", ""
        if not p.exists():
            date_why = "产物文件缺失"
        else:
            try:
                doc = json.loads(p.read_text(encoding="utf-8"))
                d0 = _d8((doc.get("meta") or {}).get("date"))
                if not d0:
                    date_why = "meta 缺 date 字段"
                cissues: list[str] = []
                if d0 and d0 != t:
                    cissues.append(f"meta.date={d0} != 当日 {t}")
                blob = _brief_text_blob(doc.get("text")).strip()
                if len(blob) < DAILY_BRIEF_MIN_TEXT:
                    cissues.append(f"text 展平仅 {len(blob)} 字符(<下限 {DAILY_BRIEF_MIN_TEXT})")
                content_why = "; ".join(cissues)
            except Exception as e:
                date_why = f"产物文件不可解析({e})"
        if date_why or not d0:
            out.append(Finding(
                "mustreach:daily_brief_json", "severe",
                f"必达产物【daily_brief.json AI 每日速递】缺报({date_why or '无 meta.date'})",
                f"{p} {date_why or '读不到 meta.date'}。按该产品缺报, 不级联。<br>"
                f"生产链: trade-daily-brief 20:40(run_daily_brief.sh 非交易日不覆盖)。"
                f"建议查 daily_brief 日志。"))
        else:
            lag = _trading_days_gap(repo, d0, prev)
            if lag >= 1:
                out.append(Finding(
                    "mustreach:daily_brief_json", "severe",
                    f"必达产物【daily_brief.json】已 {lag} 个交易日未产出(最新 {d0})",
                    f"meta.date={d0}, 落后应到交易日 {prev} 达 {lag} 交易日(检查时刻在当日"
                    f"截止 23:10 前, 按在飞口径断言 T-1)。<br>"
                    f"生产链: trade-daily-brief 20:40。建议查 gen_daily_brief 日志。"))
            elif content_why:
                out.append(Finding(
                    "mustreach:daily_brief_content", "warn",
                    f"【daily_brief.json】内容异常({content_why})",
                    f"meta.date={d0}; {content_why}。正常形态: meta.date=当日 T, 正文是 "
                    f"dict{{review/trend/watch/risk/note}}, 云上 30 日展平 min 307 / median 336 / max 343。"
                    f"<br>影响: 前端 AI 每日速递弹窗读到旧日/空正文(用户可见, 非资金类)。"
                    f"生产链: trade-daily-brief 20:40; 建议查 gen_daily_brief 的 date 写入与 text "
                    f"生成/脱敏(scrub_text)段。"))

    # B3 news_digest.json(fetch-news 每 30 分钟): P1-4(2026-12-25) 从「只看 mtime」扩为
    # 三重判据 —— mtime>6h / date!=T / news 条数<NEWS_DIGEST_MIN_ITEMS。原病灶: 写入空数组、
    # 或旧 date 被 touch(mtime 新)均判健康(inventory §3 Z11)。
    if today.weekday() < 5:
        p = sdir / "news_digest.json"
        issues: list[str] = []
        if not p.exists():
            issues.append("文件缺失(fetch-news 每 30 分钟写)")
        else:
            try:
                lag_h = (today.timestamp() - p.stat().st_mtime) / 3600.0
                if lag_h > 6:
                    issues.append(f"mtime 距今 {lag_h:.1f} 小时(>6h)")
            except OSError as e:
                issues.append(f"mtime 读取失败({e})")
            doc = _load_json(p, None)
            if not isinstance(doc, dict):
                issues.append("JSON 不可解析/非 dict")
            else:
                d0 = _d8(doc.get("date"))
                if d0 != t:
                    issues.append(f"date={d0 or '空'} != 最近交易日 {t}")
                news = doc.get("news")
                if not isinstance(news, list):
                    issues.append(f"news 不是 list({type(news).__name__})")
                elif len(news) < NEWS_DIGEST_MIN_ITEMS:
                    issues.append(f"news 仅 {len(news)} 条(<下限 {NEWS_DIGEST_MIN_ITEMS})")
        if issues:
            out.append(Finding(
                "mustreach:news_digest", "warn",
                f"必达产物【news_digest.json 新闻摘要】异常 {len(issues)} 项",
                f"检查时点 {today.strftime('%Y-%m-%d %H:%M')}: " + "; ".join(issues) + "。<br>"
                f"实测正常值: 2026-12-24 云上 33 条 / 2026-12-25 云上 40 条 / 2026-11-06 本机 40 条。"
                f"原判据只看 mtime, 空数组或旧 date 被 touch 均判健康(Z11); 现三重校验。"
                f"<br>用户可感但非资金类风险, 低档 warn。建议查 fetch-news 日志与三源可用性。"))

    # B4 lab 族(lab-auto 19:00): 交易日 mtime >= 当日 19:00, 否则 warn(低档)
    lab_files = sorted(sdir.glob("lab_*.json")) + sorted((sdir / "lab").glob("*.json"))
    if not lab_files:
        out.append(Finding(
            "mustreach:lab_data", "warn",
            "必达产物【lab 族数据】无任何文件",
            f"{sdir} 下无 lab_*.json 且 lab/ 目录无 json(lab-auto 19:00 生成)。按该产品缺报。"))
    else:
        try:
            mx = max(f.stat().st_mtime for f in lab_files)
        except OSError:
            mx = 0.0
        cutoff = today.replace(hour=19, minute=0, second=0, microsecond=0).timestamp()
        if mx < cutoff:
            out.append(Finding(
                "mustreach:lab_data", "warn",
                "lab 族数据当日 19:00 后未更新(lab-auto 疑未跑)",
                f"lab_*.json + lab/*.json 共 {len(lab_files)} 个文件, 最新 mtime "
                f"{datetime.fromtimestamp(mx).strftime('%m-%d %H:%M')} 早于当日 19:00"
                f"(trade-lab-auto.timer OnCalendar=*-*-* 19:00)。<br>"
                f"低档 warn: mtime 只能防「完全没更新」, 不追求精确归属(部署链 touch"
                f"可能假绿, 设计 §9② 已知边界)。建议查 lab-auto 日志。"))
    return out


def check_mustreach_db(repo: Path, today: datetime) -> list[Finding]:
    """checker 18: C1-C5 采集 DB 族必达(MAX(date) 落后最近交易日 ≥N=2 交易日 → severe)。

    外部披露类 N=2(设计 §4.2 拍板): 跨市场假日连休最多撞 1 个 A 股交易日、东财 lhb 偶发
    晚发布、rzhb T+1 设计内 lag=1, 留 1 天裕量零误报。gold/oil 周六夜盘写周六日期 →
    MAX 已超前于最近交易日, 判据天然容差(多写不惩罚)。"""
    ds = _load_trade_dates(repo)
    t = today.strftime("%Y%m%d")
    if t not in ds:
        return []
    lt = max((d for d in ds if d <= t), default="")
    if not lt:
        return []
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return []  # 主库缺失由其他 checker 报, 这里不重复刷屏
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
    try:
        out: list[Finding] = []
        for pid, name, items in _MUSTREACH_DB:
            # us_futures 整族 LIKE 查询(39 个 metric_id, 单键代表条目仅作清单登记)
            if pid == "us_futures":
                r = conn.execute(
                    "SELECT MAX(date) FROM daily_metric WHERE metric_id LIKE 'us_futures_%'"
                ).fetchone()
                mx = str(r[0] or "") if r else ""
                if not mx:
                    out.append(Finding(
                        f"mustreach:{pid}", "severe",
                        f"必达产物【{name}】无任何数据",
                        "daily_metric 中 us_futures_* 零行: 采集从未成功或指标名变更。"
                        "建议查 gold-night 02:40 / intraday 双源日志。"))
                    continue
                lag = _trading_days_gap(repo, mx, lt)
                if lag >= MUSTREACH_DB_SEVERE_BACK:
                    out.append(Finding(
                        f"mustreach:{pid}", "severe",
                        f"必达产物【{name}】已 {lag} 个交易日未更新(最新 {mx})",
                        f"daily_metric us_futures_* MAX(date)={mx}, 落后最近交易日 {lt} 达 "
                        f"{lag} 交易日(阈值 {MUSTREACH_DB_SEVERE_BACK}, 跨市场假日留 1 天裕量)。"
                        f"<br>生产链: gold-night 02:40 夜盘 + intraday 双源(us_futures.py)。"))
                continue
            fails = []
            no_data = []
            for table, col, mid in items:
                r = conn.execute(
                    f"SELECT MAX(date) FROM {table} WHERE {col}=?", (mid,)).fetchone()
                mx = str(r[0] or "") if r else ""
                if not mx:
                    no_data.append(f"{mid}: 无任何数据(采集从未成功或指标名变更)")
                    continue
                lag = _trading_days_gap(repo, mx, lt)
                if lag >= MUSTREACH_DB_SEVERE_BACK:
                    fails.append(f"{mid}: 最新 {mx} 落后 {lag} 交易日")
            if no_data and not fails:
                # 全部清单键零行 → 标题直接点名(采集从未成功/指标名变更, 与滞后形态区分)
                out.append(Finding(
                    f"mustreach:{pid}", "severe",
                    f"必达产物【{name}】无任何数据",
                    f"检查时点 {today.strftime('%Y-%m-%d %H:%M')}, 清单键零行: "
                    + "; ".join(no_data)
                    + "。<br>生产链: us-stock-morning 05:00 / gold-night 02:40 / "
                    f"lhb-backfill 18:50 / rzhb-backfill 08:00。建议核对指标名与采集日志。"))
                continue
            if fails:
                out.append(Finding(
                    f"mustreach:{pid}", "severe",
                    f"必达产物【{name}】落后最近交易日 ≥{MUSTREACH_DB_SEVERE_BACK} 交易日",
                    f"检查时点 {today.strftime('%Y-%m-%d %H:%M')}, 最近交易日 {lt}:<br>"
                    + "<br>".join(fails) +
                    f"<br>阈值 N={MUSTREACH_DB_SEVERE_BACK}(外部披露类, 跨市场假日/"
                    f"晚发布留 1 天裕量; gold/oil 周六夜盘多写不惩罚)。<br>"
                    f"生产链: us-stock-morning 05:00 / gold-night 02:40 / lhb-backfill "
                    f"18:50 / rzhb-backfill 08:00。建议查对应 backfill 日志。"))
        return out
    finally:
        conn.close()


# ── checker 19: 交易日历前瞻余量守卫(2026-12-23 交易日历断档根治配套) ──

TRADE_CAL_HORIZON_WARN = 30    # 未来交易日余量 < 30 → warn(提前 ~6 周预警, 留补历时间)
TRADE_CAL_HORIZON_SEVERE = 10  # < 10 → severe(D+10 外推兜底: sim_trade_trigger/
                               # nextday_plan_generator 都要往前推 10 个交易日)


def check_trade_calendar_horizon(repo: Path, today: datetime) -> list[Finding]:
    """checker 19: 交易日历「未来可外推天数」余量守卫(2026-12-22 22:45 事故根治配套)。

    病灶: data/trade_dates.txt 未来段断档没有任何告警面 —— 2026-12-22 sim-trade
    signal 阶段因「日历只到 20261231, 无法算 D+10」exit=1 才被发现; 若无本守卫,
    2027 年底将以同样方式再断档一次。日历「历史段」有 staleness 消费方兜底,
    「未来段」此前零消费方。

    判定: n = 日历中 > today 的交易日个数。
      n < 30 → warn(补历窗口预警); n < 10 → severe(D+10 外推即将/已经不可算)。
    key 分层(warn/severe 各一键): 升级 severe 当日不被早前 warn 的同日 dedup 吞掉。
    日历整体缺失 → 不判(既有兜底覆盖, 不叠加误报); 非交易日照判(跨年断档与
    是否交易日无关, 长假前正是余量最紧的时点)。
    """
    ds = _load_trade_dates(repo)
    if not ds:
        return []
    t = today.strftime("%Y%m%d")
    n = sum(1 for d in ds if d > t)
    if n >= TRADE_CAL_HORIZON_WARN:
        return []
    last = max(ds)
    if n < TRADE_CAL_HORIZON_SEVERE:
        return [Finding(
            "data_gap:trade_cal_horizon_severe", "severe",
            f"交易日历仅剩 {n} 个未来交易日(D+10 外推不可算)",
            f"检查时点 {today.strftime('%Y-%m-%d %H:%M')}, 日历最晚日期 {last}, 未来交易日仅 {n} 个"
            f"(severe 阈值 {TRADE_CAL_HORIZON_SEVERE})。nextday_plan_generator exit=3 / "
            "sim signal exit=1 的 D+10 卖出日外推将失败(2026-12-22 22:45 同型事故), "
            "2027-01-01 起 is_trading_day 对全部日期返回 False, 采集闸门也会停摆。"
            "<br>处置: 跑 scripts/extend_trade_calendar.py(按国办节假日安排补未来年份) 或"
            "确认 app/calendar.refresh_trade_dates 源已收录新年份。")]
    return [Finding(
        "data_gap:trade_cal_horizon", "warn",
        f"交易日历未来余量不足: 仅剩 {n} 个交易日",
        f"检查时点 {today.strftime('%Y-%m-%d %H:%M')}, 日历最晚日期 {last}, 未来交易日仅 {n} 个"
        f"(warn 阈值 {TRADE_CAL_HORIZON_WARN}, severe 阈值 {TRADE_CAL_HORIZON_SEVERE})。"
        "建议在剩余天数跌破 10 前补历: scripts/extend_trade_calendar.py(按国办节假日安排)。"
        "<br>背景: 2026-12-22 22:45 sim-trade signal 曾因日历断档 exit=1"
        "(docs/ops/trade-calendar-fix-20261223.md)。")]


# ── checker 20/21/22: 业务数据巡逻 P0(2026-12-24,依据 docs/ops/data-patrol-inventory-20261224.md §4.1) ──
# 三条纯确定性业务巡逻(只读 DB/JSON, 不写业务数据, 不调 AI), 复用 22:35 trade-check-data-gap
# 既有挂载(run()/run_alerts), 不新建 unit。阈值全部来自云上权威库 30 交易日实测
# (2026-12-24 只读核验: data/trade_dates.txt 过滤交易日), 见各常量注释。
#
# 去重/恢复语义(§4.0 设计原则; 四元组登记=alert-checker-registry §2.8):
#   复用 run_alerts 的 data_gap_alert_state.json「每日一发 + 恢复」——**key 不带日期**
#   (与既有 18 个 checker 一致): 带日期会导致「每天 D* 前移 ⇒ 昨日 key 本轮不活跃 ⇒
#   持续故障期每天多一条伪『恢复』邮件」。被检查的日期 D*/T 写进标题/正文做追溯。

VOLUME_FLOOR_MED_MULT = 0.90  # 「近20日中位数 × 0.9」比例下限: 30日实测日间波动极小(min/median≈0.99),0.9 留余量防品种池季度收缩误报
VOLUME_FLOOR_MED_N = 20       # 中位数窗口(近20个完整交易日, 排除当日 T 的盘在飞)
ETF_DAILY_FLOOR_ABS = 1500    # 云30d: etf_daily 完整日 1569-1671 / med20 1663 → floor=max(1500,0.9×med); D*=T-1(完整 T 日数据 T+1 20:07 才齐)
# ── checker 20 分组计数升级(#450, 2026-12-26;云上权威库近 30 交易日只读实测 20261116..20261225)──
# 背景(#447 审查建议):单 floor 用「全量 distinct」判量级,浮动项(海外休市/跨境 T+1)使全量逐日
#   抖动,只能把下限放宽(如总量 warn<179),于是「稳定组缺 1~20 项」完全静默。分组后稳定组按
#   定义逐日恒定、零抖动,可把 warn 收紧到严格中位线 → 「缺 1 项即报」,浮动组缺项不参与计数不报警。
#
# index_daily 稳定组 = 全量 − 海外集 INDEX_OVERSEAS_IDS(下表 9 只) ⇒ 近 30 交易日实测:
#   min 148 / median 148 / max 149(近 20 交易日恒定 148);149 段(20261116..1127)=境内 csi_000813
#   于 1130 起停发被剔,属结构性一步,median 已自适应收敛到 148。全量 total 157(12-25 因海外圣诞
#   休市海外仅剩 1 只 → total 149)。海外集枚举来源=云上 index_daily 近 30 日逐 id 出现频次(非全量
#   出现的即浮动);已核对 hsi/hscei 等港股在稳定组、无遗漏海外指数被误判为稳定。
#   归组判据(量化):枚举时先按「近 30 交易日逐 id 出现频次」筛,出现 <30/30 的候选再多判一步 ——
#   **仅结构性「非每日存在」的 id 可入浮动集**(节假日驱动的海外/跨境、或周/季频指标);平日的临时缺项
#   不得纳入。⚠️ 把「每日存在」的 id 误纳入浮动集, 后果不是误报, 而是**该 id 的缺项被永久从稳定组剔除
#   = 对它永久漏报/失明**(实测把 sh 加入后回放零误报, 但 sh 自身缺项从此静默)。境内指数(csi/sh/sz/gz/
#   cyb/hs300/hsi/hscei/cgb/caic… 等)默认均每日存在, 不得纳入海外集。
#   维护:新增/下架任一海外指数 → 同步增删 INDEX_OVERSEAS_IDS。
INDEX_OVERSEAS_IDS = ("us_dji", "us_ixic", "us_ndx", "us_spx",
                      "dax", "ftse100", "cac40", "nikkei225", "kospi")
INDEX_STABLE_WARN_ABS = 133    # med=None 兜底(=round(0.9×148));有 median 时 warn 用稳定组严格中位线
INDEX_STABLE_SEVERE_ABS = 121  # severe 保底(=round(0.82×148));须 > 真塌陷在飞值才分得开
#
# daily_metric 稳定组 = 全量 − 浮动组 DAILY_METRIC_FLOATING_IDS(下表 5 项) ⇒ 近 30 交易日实测:
#   min = median = max = 194(逐日零波动)。总 total 199(12-25 因海外休市 → 195)。
#   浮动组 5 项(按「当刻是否恒在」归组,非按地域):
#     a_fund_margin —— **语义是境内两融(非海外)**;T+1 才补,故 T 日 22:35 当刻恒缺 1。
#                      必须归浮动组排除,否则稳定组当刻恒比历史中位少 1 → 每天误报。
#     a_fund_north / hk_south / cn_us_spread / us10y —— 跨境,源侧 T+1 或节假日缺(28~29/30)。
#   真塌陷锚:21:10 turnover 回补未跑 → ind_turn_sw_*(31)整批缺 → 它们属稳定组,stable 从 194
#     掉到 163(<severe 保底 165)→ severe(故 ind_turn 必须留在稳定组计数内,不可剔除)。
#   归组判据(量化,同 index):近 30 交易日出现 <30/30 只作候选, 再多判一步 —— **结构性非每日存在**的
#   (海外/跨境节假日驱动、或周/季频指标)才归浮动集;平日的临时缺项、新增初期/中途下架的**每日指标**
#   都不得纳入(纳入=该 id 缺项被永久从稳定组剔除=永久漏报)。结构性下架的每日指标留在稳定组 ⇒ 留约
#   9~10 个交易日 warn 尾巴(稳定组计数 −1 低于 20 日中位, 中位窗口滑过后自愈;如境内 csi_000813
#   于 2026-11-30 下架), 属预期——结构变更值得人审。
#   维护:指标池新增/下架任一浮动成员 → 同步增删 DAILY_METRIC_FLOATING_IDS;新增「恒在」指标勿纳入。
DAILY_METRIC_FLOATING_IDS = ("a_fund_margin", "a_fund_north",
                             "cn_us_spread", "hk_south", "us10y")
DAILY_METRIC_STABLE_WARN_ABS = 175    # med=None 兜底(=round(0.9×194));有 median 时用严格中位线
DAILY_METRIC_STABLE_SEVERE_ABS = 165  # severe 保底(须 > 在飞塌陷 ~158-160 才抓得住)
# 稳定组 severe 档比例(参照 #447): stable < 0.82×med → severe「疑似塌陷」。
# ⚠️ 行为变更诚实标注(#450):warn 档由 #447 的「< 0.9×med」收紧为**严格中位线 stable < med**
#   (等价比例 1.0)。原因:稳定组按定义逐日恒定(30/30、零抖动),0.9 余量是给「含浮动抖动的
#   总量口径」留的;分组后若仍用 0.9,则「缺 1~19 项」仍静默,违背本任务「缺 1 项即报」目标。
#   零抖动 ⇒ 严格中位线不引入误报。severe 档仍保留 0.82 比例 + 绝对保底(#447 同法)。
STABLE_SEVERE_MED_MULT = 0.82
IND_TURN_EXPECT = 31          # 申万一级 31 行业(精确); 换手率 ind_turn_* 与 industry-all-meta
                              # 的 index_ids 同一口径 —— 共用本常量, 不另立同值常量(§22 单一登记点)
SIGNAL_DAILY_FLOOR = 3        # 云30d: signal_daily rows 5-104 / med20 9 → ≥3; 1-2 行 warn, 0 行 severe
SCORE_DAILY_FLOOR = 9         # 云30d: score_daily 恒 11 → ≥9
FUND_DAILY_FLOOR_ABS = 24000  # 云30d: fund_daily_nav rows 24796-26468 / med20 26037 → floor=max(24000,0.9×med); D*=T-1
FUND_UNIT_NN_FLOOR_ABS = 23000  # 云30d: unit_nav 非空 23819-25946 / med20 24937 → floor=max(23000,0.9×med)
HOMEPAGE_MIN_SCORES = 9       # 首页核心情绪卡下限 = len(EMOTION_SCORE_IDS)(check_data_integrity.py:437-441 9 张); 当前 overview 11/today.scores 11
PATROL_CHECK_HHMM = 22 * 60 + 30   # nextday_plan/signal_kelly_day_snapshot「在飞容忍」起算(22:30 计划生成)
PATROL_HARD_HHMM = 22 * 60 + 50    # 超过此时点仍为 T-1 → severe(在飞窗口 22:30-22:50 只容忍 1 日滞后, >1 日恒 severe)

# ── checker 17 内容下限(inventory §4.2 P1-4, 2026-12-25) ──
# 云上 30 日实测(2026-11-26~12-25 新闻归档 data/news_digest/2026/*.json):
#   news 条数 min 30 / median 37.5 / max 40(含周末, 无低值日)。
# 阈值取 5(远低于 30 日 min 30, 允许长假/源侧清淡日大幅收缩, 只抓「空数组/采集挂」)。
NEWS_DIGEST_MIN_ITEMS = 5
# daily_brief.text 是 dict(review/trend/watch/risk/note), 不是字符串 —— 判定前先展平。
# 云上 30 日实测(daily_brief_history.items 前 30 条): 展平 min 307 / median 336 / max 343;
# 单点锚点 2026-12-24 云上 338 / 2026-11-05 本机 350。阈值 200 ≈ 30 日 min 的 65%。
DAILY_BRIEF_MIN_TEXT = 200

# ── checker 23/24: 业务数据巡逻 P1(2026-12-25, inventory §4.2 P1-1/P1-7) ──
# 行业/概念数量: 2026-11-05 本机 31/91、2026-12-24 云上 31/91、2026-12-25 云上 31/91;
# git 历史 39 份归档样本 index_ids 恒 31(concept_ids 早期 27→92 演进, 近 3 个锚点均 91)。
INDUSTRY_CONCEPT_FLOOR = 91     # 概念/主题指数收录下限(>=91); 行业数复用 IND_TURN_EXPECT
# D1 读回: sync_fund_score_to_d1.sh 写 sync_meta(score_date/rows/synced_at);
# 2026-12-25 09:0x 云上 wrangler 实测 score_date=20261224(T-1, 当日 16:xx 同步前)。
# 判据: score_date 落后最近交易日超过 1 交易日 → warn(D1 是用户可见筛选器, 非资金链)。
D1_SYNC_DB = "trade-fund-score"
D1_SYNC_MAX_LAG_TDAYS = 1
D1_SYNC_TIMEOUT_SEC = 90

# ── checker 25: fund_score 双前缀一致性(#438, 2026-12-25, docs/ops/cf-fallback-staleness-20261225.md) ──
# 背景: 规范源 fund_score/ 是主数据源; data/ 前缀是前端 fetchJSON 第三级兜底(worker 600s TTL)。
# 2026-08-29 一次性上传后 data/ 副本零写入, 停 20260828 却因 smoke 只看 count==100 假绿 4 个月。
# 三站一致性审计(check_r2_consistency)抓不到: 它比对同一 key 的三条到达路径, 同 key 旧对象恒一致。
# 本 checker 专门比对**两个不同前缀**的同名对象, 补这条盲区。
FUND_SCORE_DUAL_URLS = (
    # (标签, URL): 兜底前缀 data/ 在前, 便于报「兜底落后规范源」方向
    ("data", "https://ss.fx8.store/data/fund_score_top.json"),
    ("canonical", "https://ss.fx8.store/r2/fund_score/fund_score_top.json"),
)
FUND_SCORE_DUAL_TIMEOUT_SEC = 25
# CF WAF 对默认 UA 返回 403(memory cf-waf-default-ua-403), 必须用浏览器 UA
FUND_SCORE_DUAL_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36")



def _median_counts(counts: dict, trade_days: list[str], upto: str, n: int | None = None):
    """近 n 个完整交易日(<=upto)该表的按日计数的中位数; 无样本返回 None(由绝对 floor 兜底)。

    n 缺省走 VOLUME_FLOOR_MED_N(在函数体内取, 不作默认参数值——否则 source_module 类
    测试只 exec 白名单常量+全部函数时会因默认参数求值 NameError, L52 家族源码形状守卫)。"""
    n = n or VOLUME_FLOOR_MED_N
    window = [d for d in trade_days if d <= upto][-n:]
    vals = [int(counts[d]) for d in window if d in counts]
    if not vals:
        return None
    return int(statistics.median(vals))


def _patrol_db_state(db: Path) -> str:
    """只读探测库可判定性: 'ok' / 'missing'(文件不存在) / 'unreadable'(存在但打不开/查询失败)。

    「判不了 ≠ 健康」(inventory §4.0 原则 5): 量级下限 checker 在库不可判定时必须告警,
    不能静默跳过(否则 public_fund.db 独缺时本脚本 + 4 个既有公募 checker 全部静默 = 盲区)。
    """
    if not db.exists():
        return "missing"
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return "ok"
    except sqlite3.Error:
        return "unreadable"


def _patrol_query_counts(db: Path, sql: str, params: tuple = ()) -> dict | None:
    """只读按日计数 {date: int}; 库缺失/读失败返回 None(环境异常由其他 checker 报, 不重复刷屏)。"""
    if not db.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
        try:
            return {str(k): int(v) for k, v in conn.execute(sql, params).fetchall()}
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _patrol_query_scalar(db: Path, sql: str, params: tuple = ()):
    """只读标量(如 MAX(date));库缺失/读失败/空返回 None(环境异常由其他 checker 报)。"""
    if not db.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
        try:
            row = conn.execute(sql, params).fetchone()
            return None if not row or row[0] is None else str(row[0])
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _stable_group_floors(med, warn_abs: int, severe_abs: int) -> tuple[int, int]:
    """稳定组 warn/severe 阈值(#450 分组计数)。

    med = 近 20 交易日的「稳定组逐日计数」中位(已在查询层排除浮动组, 并排除今日在飞)。
    - warn: 有 median → **严格中位线** stable < med 即报(等价比例 1.0)——稳定组按定义逐日
      恒定(零抖动), 正因如此才能「缺 1 项即报」而不误报;#447 的 0.9 余量是给含浮动抖动的
      总量口径留的, 分组后不再适用(见常量区行为变更标注)。
    - severe: < 0.82×med 或绝对保底 severe_abs(参照 #447 比例)。
    - med=None(无历史): 退回绝对保底 warn_abs / severe_abs(判不了≠健康)。
    返回 (warn_floor, sev_floor), 调用方按 `n < sev_floor → severe; elif n < warn_floor → warn`。
    """
    if med is None:
        return warn_abs, severe_abs
    return med, max(int(round(STABLE_SEVERE_MED_MULT * med)), severe_abs)


def check_volume_floors(repo: Path, today: datetime) -> list[Finding]:
    """checker 20: 市场数据每日量级下限(业务结果型: 应产出 N vs 实际多少)。

    病灶(2026-12-24 实测): etf_daily 当日仅 12 行、index_daily 127 在飞, 所有 MAX(date)
    型检查都判健康 —— 「date 前进但只写少量行」零告警。本 checker 按表级 SLO 定「最近一个
    应完整交易日 D*」, 校验行数/关键非空列下限, 防「量级塌陷但日期对」。

    D* 与告警档(依据 inventory §4.1 P0-1 + 云 30d 实测):
      etf_daily 行数/accum_nav 非空: D*=T-1(完整 T 日数据 T+1 20:07 才齐), severe
      index_daily 稳定组 distinct(#450 分组计数, 全量 − 海外集 9 只, D*=T 21:00 回补后;
        稳定组近 20 交易日恒定 148):
          MAX(date) 未推进到 T → severe;
          稳定组 < 0.82×med20(≈121 或 121 保底) → severe 疑似塌陷;
          稳定组 < med20(严格中位线, 缺 1 项即报) → warn 稳定组缺项
          (海外组只影响浮动, 不进稳定组计数、缺项不报警)
      daily_metric 稳定组 distinct(#450 分组计数, 全量 − 浮动组 5 项, D*=T 21:10 turnover 后;
        稳定组近 30 交易日恒定 194):
          稳定组 < 0.82×med20(≈159, 但保底 165 生效 → 实际 severe=165)→ severe 疑似塌陷;
          稳定组 < med20(严格中位线, 缺 1 项即报) → warn 稳定组缺项
          (浮动组缺项不报警; ind_turn_sw_* 属稳定组, 整批缺会从 194 掉到 163 → severe)
      ind_turn_sw_* : D*=T; 当日有数据但<31→warn(重算不全; 0 行/停更由 checker 15 报, 不重复)
      signal_daily 行数: D*=T; 0→severe, 1..2→warn(>=3)
      score_daily 行数: D*=T; <9→severe
      fund_daily_nav 行数/unit_nav 非空: D*=T-1(17:00 发布), severe
    非交易日不判; 各库缺失跳过(环境异常由其他 checker 报)。
    """
    ds = _load_trade_dates(repo)
    t = today.strftime("%Y%m%d")
    if t not in ds:
        return []
    ti = ds.index(t)
    if ti < 1:
        return []  # 日历无前一交易日, 跳过(异常由日历守卫报)
    t1 = ds[ti - 1]  # 前一交易日 T-1
    lo = ds[max(0, ti - 1 - 40)]  # 基线窗口回看起点(40 交易日足够覆盖近20中位)
    sent = repo / "data" / "sentiment.db"
    etf = repo / "data" / "etf_national_team.db"
    fund = repo / "data" / "public_fund.db"
    out: list[Finding] = []

    # 库不可判定 → warn(判不了≠健康, F2): 量级下限无法判定不得静默跳过; 具体数据完整性由对应既有 checker 兜底
    for _dbname, _dbp, _owner in (
            ("sentiment", sent, "check_mustreach_db / check_width"),
            ("etf_national_team", etf, "check_etf_accum_nav / check_kelly_*"),
            ("public_fund", fund, "check_fund_nav_accnav / allnull / freshness")):
        _st = _patrol_db_state(_dbp)
        if _st != "ok":
            out.append(Finding(
                f"data_gap:volume_floor:unreadable:{_dbname}", "warn",
                f"{_dbname}.db {_st}: 量级下限未校验(判不了≠健康)",
                f"库 <code>{_dbp}</code> 状态={_st}, 本表每日量级下限无法判定, 已跳过(不等于健康)。"
                f"该库数据完整性由 {_owner} 兜底; 若整库缺失属环境/部署故障, 请核采集链。"))

    def floor_of(counts: dict, dstar: str, abs_floor: int) -> int:
        med = _median_counts(counts, ds, dstar)
        return max(abs_floor, int(round(VOLUME_FLOOR_MED_MULT * (med or 0))))

    # etf_daily 行数 + accum_nav 非空(D*=T-1)
    etf_rows = _patrol_query_counts(etf, "select date,count(*) from etf_daily where date>=? group by date", (lo,))
    etf_nn = _patrol_query_counts(etf, "select date,count(*) from etf_daily where date>=? and accum_nav is not null group by date", (lo,))
    if etf_rows is not None:
        fl = floor_of(etf_rows, t1, ETF_DAILY_FLOOR_ABS)
        n = etf_rows.get(t1, 0)
        if n < fl:
            out.append(Finding(
                "data_gap:volume_floor:etf_daily_rows", "severe",
                f"etf_daily 完整日 {t1} 仅 {n} 行(<下限 {fl})",
                f"etf_daily date={t1}(T-1 完整日)行数 {n}, 低于 max({ETF_DAILY_FLOOR_ABS}, "
                f"0.9×近20日中位)={fl}。云30d 正常 1569-1671 行; 12-24 当日仅 12 行(盘在飞)曾零告警。<br>"
                f"影响: ETF 日线大面积缺失, 前端 ETF/评分/回测读到残缺池。<br>"
                f"生产链: 完整 T 日数据 T+1 20:07 才齐, 故 D*=T-1; 建议查 etf 采集/回补日志。"))
    if etf_nn is not None:
        fl = floor_of(etf_nn, t1, ETF_DAILY_FLOOR_ABS)
        n = etf_nn.get(t1, 0)
        if n < fl:
            out.append(Finding(
                "data_gap:volume_floor:etf_daily_accum_nav", "severe",
                f"etf_daily {t1} accum_nav 非空仅 {n} 行(<下限 {fl})",
                f"etf_daily date={t1} accum_nav IS NOT NULL 行数 {n}, 低于 {fl}。云30d 完整日 1662-1670。"
                f"<br>影响: 累计净值缺价成片(净值占位/回填坏)。建议查 accum_nav 回填链(既有 checker 2/3 兜底)。"))

    # index_daily 稳定组 distinct(#450 分组计数: 全量 − 海外集;D*=T 21:00 回补后)
    #   稳定组近 20 交易日恒定 148;海外组只影响浮动, 不进稳定组计数(缺项不报警)。
    idx_ph = ",".join("?" * len(INDEX_OVERSEAS_IDS))
    idx = _patrol_query_counts(
        sent,
        f"select date,count(distinct index_id) from index_daily where date>=? "
        f"and index_id not in ({idx_ph}) group by date",
        (lo, *INDEX_OVERSEAS_IDS))
    idx_dmax = _patrol_query_scalar(sent, "select max(date) from index_daily")
    if idx is not None:
        med = _median_counts(idx, ds, t1)  # 基线排除当日 T 在飞
        warn_floor, sev_floor = _stable_group_floors(
            med, INDEX_STABLE_WARN_ABS, INDEX_STABLE_SEVERE_ABS)
        dmax = idx_dmax or ""
        if dmax < t:
            out.append(Finding(
                "data_gap:volume_floor:index_daily", "severe",
                f"index_daily 未推进到最近交易日 {t}(最新 {dmax or '零行'})",
                f"index_daily MAX(date)={dmax or '空'}, 落后最近交易日 {t}。<br>"
                f"影响: 指数日线停更, 宽度/情绪分/回测基准全读旧值。"
                f"<br>建议查 21:00 指数回补槽 + 02:00 兜底槽日志。"))
        else:
            n = idx.get(t, 0)
            if n < sev_floor:
                out.append(Finding(
                    "data_gap:volume_floor:index_daily", "severe",
                    f"index_daily 稳定组(境内+港)疑似塌陷: {t} 仅 {n} 个(<塌陷下限 {sev_floor}, 中位 {med})",
                    f"index_daily date={t} 稳定组(全量 − 海外 {len(INDEX_OVERSEAS_IDS)} 只)distinct={n}, "
                    f"低于 0.82×近20日中位={sev_floor}(中位 {med or '不可用'})。"
                    f"稳定组近 20 交易日恒定 148(海外休市只影响浮动组)。<br>"
                    f"真塌陷锚: 21:00 回补未跑时境内指数成片缺(12-24 21:00 回补前中间态)。"
                    f"影响: 宽度/情绪分/回测基准读残缺池。建议立即查 21:00 指数回补槽日志"
                    f"(02:00 兜底槽前若仍如此, 属批量失败)。"))
            elif n < warn_floor:
                out.append(Finding(
                    "data_gap:volume_floor:index_daily", "warn",
                    f"index_daily 稳定组(境内+港)缺项: {t} 仅 {n} 个(<中位 {warn_floor})",
                    f"index_daily date={t} 稳定组 distinct={n}, 低于近20日稳定组中位 {warn_floor}"
                    f"(稳定组按定义逐日恒定, 缺 1 项即报)。海外指数休市只影响浮动组, 不进此计数。<br>"
                    f"{n} 个已越过中位线但未到塌陷档(<{sev_floor} 才 severe)。"
                    f"多为 21:00 回补未完成(02:00 还有兜底槽), 但也可能是境内指数个别停更。"
                    f"<br>建议核 update_all core 指数段 + 21:00 回补日志。"))

    # daily_metric 稳定组 distinct(#450 分组计数: 全量 − 浮动组 5 项;D*=T 21:10 turnover 后)
    #   稳定组近 30 交易日恒定 194;浮动组缺项不报警;ind_turn_sw_* 属稳定组, 整批缺会掉到 163→severe。
    dm_ph = ",".join("?" * len(DAILY_METRIC_FLOATING_IDS))
    dm = _patrol_query_counts(
        sent,
        f"select date,count(distinct metric_id) from daily_metric where date>=? "
        f"and metric_id not in ({dm_ph}) group by date",
        (lo, *DAILY_METRIC_FLOATING_IDS))
    dm_bad = False
    if dm is not None:
        med = _median_counts(dm, ds, t1)  # 基线排除当日 T 在飞
        warn_floor, sev_floor = _stable_group_floors(
            med, DAILY_METRIC_STABLE_WARN_ABS, DAILY_METRIC_STABLE_SEVERE_ABS)
        n = dm.get(t, 0)
        if n < sev_floor:
            dm_bad = True
            out.append(Finding(
                "data_gap:volume_floor:daily_metric", "severe",
                f"daily_metric 稳定组疑似塌陷: {t} 仅 {n} 个(<塌陷下限 {sev_floor}, 中位 {med})",
                f"daily_metric date={t} 稳定组(全量 − 浮动 {len(DAILY_METRIC_FLOATING_IDS)} 项)distinct={n}, "
                f"低于 0.82×近20日中位={sev_floor}(中位 {med or '不可用'})。稳定组近 30 交易日恒定 194。<br>"
                f"真塌陷锚: 21:10 turnover 回补未跑 → ind_turn_sw_*(31 属稳定组)整批缺 → 194 掉到 163;"
                f"或 core 采集面大缺。影响: 宽度/资金面/换手率等成族指标大面积缺失。"
                f"建议立即查 17:50 core 采集 + 21:10 turnover_backfill 日志(02:00 兜底槽前)。"))
        elif n < warn_floor:
            out.append(Finding(
                "data_gap:volume_floor:daily_metric", "warn",
                f"daily_metric 稳定组缺项: {t} 仅 {n} 个(<中位 {warn_floor})",
                f"daily_metric date={t} 稳定组 distinct={n}, 低于近20日稳定组中位 {warn_floor}"
                f"(稳定组按定义逐日恒定, 缺 1 项即报)。浮动组 5 项缺项不进此计数、不报警。<br>"
                f"{n} 个已越过中位线但未到塌陷档(<{sev_floor} 才 severe)。多为 21:10 turnover_backfill "
                f"未跑完(若缺的是 ind_turn_sw_* 子集另见 ind_turn 键;02:00 还有兜底槽)。"
                f"建议核 17:50 core 采集 + turnover_backfill 日志。"))

    # ind_turn_sw_* 当日覆盖(D*=T; 仅当总量正常但子集不全时报, 0行/停更交 checker 15 不重复)
    it = _patrol_query_counts(sent, "select date,count(distinct metric_id) from daily_metric where date>=? and metric_id like 'ind_turn_sw_%' group by date", (lo,))
    if it is not None and not dm_bad:
        n = it.get(t)
        if n is not None and 0 < n < IND_TURN_EXPECT:
            out.append(Finding(
                "data_gap:volume_floor:ind_turn", "warn",
                f"31 行业换手率当日仅 {n}/{IND_TURN_EXPECT}(重算不全)",
                f"daily_metric date={t} ind_turn_sw_* distinct={n}, 预期 31(申万一级)。"
                f"说明当日总量正常但换手率子集缺行业(部分重算未生效)。0 行/整体停更由 checker 15 "
                f"(ind_turn_freshness)负责, 此处不重复。建议查 21:10 turnover_backfill 的 ind_turn 段。"))

    # signal_daily 行数(D*=T; 0→severe, 1..2→warn)
    sig = _patrol_query_counts(sent, "select date,count(*) from signal_daily where date>=? group by date", (lo,))
    if sig is not None:
        n = sig.get(t, 0)
        if n == 0:
            out.append(Finding(
                "data_gap:volume_floor:signal_daily", "severe",
                f"signal_daily 当日 {t} 零行(应≥{SIGNAL_DAILY_FLOOR})",
                f"signal_daily date={t} 无任何信号行。云30d 工作日 5-104 行(med20 9), 0 行属异常"
                f"(信号计算挂/全表重算未写)。<br>影响: 凯利覆盖/次日计划/邮件信号链读空。"
                f"建议查 app/compute/signals.py 当日全表重算日志。"))
        elif n < SIGNAL_DAILY_FLOOR:
            out.append(Finding(
                "data_gap:volume_floor:signal_daily", "warn",
                f"signal_daily 当日 {t} 仅 {n} 行(<{SIGNAL_DAILY_FLOOR})",
                f"signal_daily date={t} 行数 {n}, 低于 {SIGNAL_DAILY_FLOOR}(云30d min 5)。"
                f"可能是部分信号未算出; 0 行会升 severe。建议核当日信号计算完整性。"))

    # score_daily 行数(D*=T, severe)
    sc = _patrol_query_counts(sent, "select date,count(*) from score_daily where date>=? group by date", (lo,))
    if sc is not None:
        n = sc.get(t, 0)
        if n < SCORE_DAILY_FLOOR:
            out.append(Finding(
                "data_gap:volume_floor:score_daily", "severe",
                f"score_daily 当日 {t} 仅 {n} 行(<{SCORE_DAILY_FLOOR})",
                f"score_daily date={t} 行数 {n}, 低于 {SCORE_DAILY_FLOOR}(云30d 恒 11)。<br>"
                f"影响: 首页情绪分/跟踪分当前值缺卡。建议查 22:00 前评分链日志。"))

    # fund_daily_nav 行数 + unit_nav 非空(D*=T-1, severe)
    fdn = _patrol_query_counts(fund, "select date,count(*) from fund_daily_nav where date>=? group by date", (lo,))
    if fdn is not None:
        fl = floor_of(fdn, t1, FUND_DAILY_FLOOR_ABS)
        n = fdn.get(t1, 0)
        if n < fl:
            out.append(Finding(
                "data_gap:volume_floor:fund_daily_nav_rows", "severe",
                f"fund_daily_nav {t1} 仅 {n} 行(<下限 {fl})",
                f"fund_daily_nav date={t1}(T-1) 行数 {n}, 低于 max({FUND_DAILY_FLOOR_ABS}, 0.9×med)={fl}。"
                f"云30d 正常 24796-26468。T-1 17:00 前应入库。<br>影响: 场外基金净值/筛选器读到残缺池。"
                f"建议查 trade-public-fund-daily 日更日志。"))
    fdnu = _patrol_query_counts(fund, "select date,count(*) from fund_daily_nav where date>=? and unit_nav is not null group by date", (lo,))
    if fdnu is not None:
        fl = floor_of(fdnu, t1, FUND_UNIT_NN_FLOOR_ABS)
        n = fdnu.get(t1, 0)
        if n < fl:
            out.append(Finding(
                "data_gap:volume_floor:fund_daily_nav_unit_nav", "severe",
                f"fund_daily_nav {t1} unit_nav 非空仅 {n} 行(<下限 {fl})",
                f"fund_daily_nav date={t1} unit_nav IS NOT NULL={n}, 低于 max({FUND_UNIT_NN_FLOOR_ABS},0.9×med)={fl}。"
                f"云30d 正常 23819-25946。<br>影响: 单位净值成片空。建议查公募净值发布一致性(既有 checker 11/12/13 兜底)。"))
    return out


def check_homepage_core(repo: Path, today: datetime) -> list[Finding]:
    """checker 21: 首页 overview.json 核心字段非空(防「首页空但 deploy 可过」零值盲区 Z1-Z4)。

    判据(交易日 22:35, T=当日): date == T; len(scores) >= HOMEPAGE_MIN_SCORES(9);
    today.scores 同为 dict 且 >= 9; signals_today 必须是 list(允许 [] —— 买信号 0 条合法,
    云30d 有 3 天 buy=0)。任一不满足 → severe。当前云正常值: 11 score / 11 today.scores /
    signals_today 595 条。overview 缺失/不可解析也 severe。
    """
    ds = _load_trade_dates(repo)
    t = today.strftime("%Y%m%d")
    if t not in ds:
        return []
    p = repo / "static-site" / "data" / "overview.json"
    issues: list[str] = []
    if not p.exists():
        issues.append("overview.json 文件缺失")
    else:
        doc = _load_json(p, None)
        if not isinstance(doc, dict):
            issues.append("overview.json 不可解析或非 dict")
        else:
            d0 = str(doc.get("date") or "")[:8]
            if d0 != t:
                issues.append(f"date={d0 or '空'} != 最近交易日 {t}")
            sc = doc.get("scores")
            if not isinstance(sc, dict) or len(sc) < HOMEPAGE_MIN_SCORES:
                issues.append(f"scores={len(sc) if isinstance(sc, dict) else type(sc).__name__}"
                              f" < {HOMEPAGE_MIN_SCORES}")
            today_d = doc.get("today") if isinstance(doc.get("today"), dict) else {}
            tsc = today_d.get("scores")
            if not isinstance(tsc, dict) or len(tsc) < HOMEPAGE_MIN_SCORES:
                issues.append(f"today.scores={len(tsc) if isinstance(tsc, dict) else type(tsc).__name__}"
                              f" < {HOMEPAGE_MIN_SCORES}")
            if not isinstance(doc.get("signals_today"), list):
                issues.append("signals_today 不是 list(读不到/结构坏)")
    if not issues:
        return []
    return [Finding(
        "data_gap:homepage_core", "severe",
        f"首页 overview.json 核心字段异常 {len(issues)} 项",
        "交易日 " + t + " 22:35 首页核心字段:" + "; ".join(issues) + "。<br>"
        "影响: 首页情绪卡/评分卡/信号区读到空或旧值(用户可见)。schema 用 EMOTION_SCORE_IDS "
        "(9 张)动态下限, 不写死 11; signals_today=[] 属合法(买信号 0 条)。"
        "<br>建议查 22:00 前 overview 导出链(build_overview / export)。")]


def check_cross_product_dates(repo: Path, today: datetime) -> list[Finding]:
    """checker 22: 跨产物日期一致(§22 用户视角多展示位必须一致)。

    交易日 22:35, 以下应全部等于最近交易日 T: overview.date / max(signal_daily.date) /
    max(score_daily.date) / board_etf_map._meta.date(缺失回退 mtime) /
    industry-all-meta.json heatmap[].last_date 最大值 / fund_score.json.date。
    nextday_plan.date(22:30 后)与 signal_kelly_day_snapshot.days 含 T(22:30 后)按「在飞
    容忍」判: 22:30-22:50 窗口只容忍 1 交易日滞后, >1 交易日恒 severe; >=22:50 要求 ==T。
    任一不一致 → severe(产品级 key, 每日一发 + 恢复)。
    """
    ds = _load_trade_dates(repo)
    t = today.strftime("%Y%m%d")
    if t not in ds:
        return []
    sdir = repo / "static-site" / "data"
    out: list[Finding] = []

    def mismatch(product: str, actual: str, hint: str) -> None:
        out.append(Finding(
            f"data_gap:cross_date:{product}", "severe",
            f"跨产物日期不一致: {product} 最新={actual or '空'} != 最近交易日 {t}",
            f"{product} 最新日期 {actual or '空'}, 应等于最近交易日 {t}。{hint}"))

    # overview.date
    ov = _load_json(sdir / "overview.json", {})
    ovd = str(((ov or {}).get("date")) or "")[:8] if isinstance(ov, dict) else ""
    if ovd != t:
        mismatch("overview", ovd, "首页 overview 导出链可能停更。")

    # signal_daily / score_daily MAX(date)
    sent = repo / "data" / "sentiment.db"
    sig_max = score_max = ""
    if sent.exists():
        try:
            conn = sqlite3.connect(f"file:{sent}?mode=ro", uri=True, timeout=30.0)
            try:
                r = _q1(conn, "SELECT MAX(date) FROM signal_daily")
                sig_max = str(r[0] or "") if r else ""
                r = _q1(conn, "SELECT MAX(date) FROM score_daily")
                score_max = str(r[0] or "") if r else ""
            finally:
                conn.close()
        except sqlite3.Error:
            sig_max = score_max = ""
    if sig_max != t:
        mismatch("signal_daily", sig_max, "signal_daily 停更(信号计算/全表重算未写)。")
    if score_max != t:
        mismatch("score_daily", score_max, "score_daily 停更(评分链未写)。")

    # board_etf_map._meta.date(缺失回退 mtime)
    bm = _load_json(sdir / "board_etf_map.json", {})
    bmd = str((((bm or {}).get("_meta")) or {}).get("date") or "")[:8] if isinstance(bm, dict) else ""
    if not bmd:
        try:
            bmd = datetime.fromtimestamp((sdir / "board_etf_map.json").stat().st_mtime).strftime("%Y%m%d")
        except OSError:
            bmd = ""
    if bmd != t:
        mismatch("board_etf_map", bmd, "板块-ETF 映射产物未更新(17:50/20:25 两批生成)。")

    # industry-all-meta.json heatmap[].last_date 最大值
    im = _load_json(sdir / "industry-all-meta.json", {})
    hm = (im or {}).get("heatmap") if isinstance(im, dict) else None
    lads = [str(h.get("last_date")) for h in (hm or []) if isinstance(h, dict) and h.get("last_date")]
    ind_max = max(lads) if lads else ""
    if ind_max != t:
        mismatch("industry_meta", ind_max, "31 行业/91 概念热力图产物停更。")

    # fund_score.date
    fs = _load_json(sdir / "fund_score.json", {})
    fsd = str(((fs or {}).get("date")) or "")[:8] if isinstance(fs, dict) else ""
    if fsd != t:
        mismatch("fund_score", fsd, "场外基金评分产物未更新。")

    # nextday_plan.date(22:30 后, 在飞容忍到 22:50)
    now_min = today.hour * 60 + today.minute
    if now_min >= PATROL_CHECK_HHMM:
        doc = _load_json(sdir / "nextday_plan.json", None)
        nd = str(((doc or {}).get("date")) or "")[:8] if isinstance(doc, dict) else ""
        gap = _trading_days_gap(repo, nd, t) if nd else 10 ** 6
        hard = now_min >= PATROL_HARD_HHMM
        if hard:
            if gap != 0:
                mismatch("nextday_plan", nd,
                         f"已过 22:50 仍非当日({gap} 交易日滞后), 次日计划未生成。")
        elif gap >= 2:  # 在飞窗口 22:30-22:50: 只容忍 1 日滞后
            mismatch("nextday_plan", nd, f"已停更 {gap} 交易日(>1 日), 次日计划链坏。")

    # signal_kelly_day_snapshot.days 含 T(22:30 后, 在飞容忍到 22:50)
    if now_min >= PATROL_CHECK_HHMM:
        doc = _load_json(sdir / "signal_kelly_day_snapshot.json", None)
        days = (doc or {}).get("days") if isinstance(doc, dict) else None
        if isinstance(days, dict):
            keys = sorted(str(k) for k in days.keys())
        elif isinstance(days, list):
            keys = sorted(str(x) for x in days)
        else:
            keys = []
        latest = keys[-1] if keys else ""
        gap = _trading_days_gap(repo, latest, t) if latest else 10 ** 6
        hard = now_min >= PATROL_HARD_HHMM
        if hard:
            if gap != 0:
                mismatch("kelly_snapshot", latest,
                         f"已过 22:50 快照仍不含当日({gap} 交易日滞后), 日快照未更新。")
        elif gap >= 2:
            mismatch("kelly_snapshot", latest, f"已停更 {gap} 交易日(>1 日), 快照生成链坏。")
    return out


def check_industry_meta_volume(repo: Path, today: datetime) -> list[Finding]:
    """checker 23: 行业/概念产物数量下限(inventory §4.2 P1-1, 2026-12-25)。

    病灶(inventory §2①): `industry-all-meta.json` 的 `index_ids/concept_ids` 无任何数量检查 ——
    只剩 10 个行业、或概念表塌成半张, 前端行业/概念热力图照常展示残缺池, 无人报。

    判据(交易日 22:35): index_ids == IND_TURN_EXPECT(31, 精确; 与换手率共用同一常量) 且
    concept_ids >= INDUSTRY_CONCEPT_FLOOR(91); 文件缺失/不可解析也 severe。
    **日期不双报**: heatmap[].last_date == T 已由 checker 22 的
    `data_gap:cross_date:industry_meta` 负责(2026-12-24 #432 已上线), 本节只判数量,
    避免同一产物两条 severe 邮件。
    阈值来源: 2026-11-05 本机 / 2026-12-24 / 2026-12-25 云上实测均 31/91;
    git 历史 39 份归档样本 index_ids 恒 31(concept_ids 早期 27→92 演进)。
    """
    ds = _load_trade_dates(repo)
    t = today.strftime("%Y%m%d")
    if t not in ds:
        return []
    p = repo / "static-site" / "data" / "industry-all-meta.json"
    if not p.exists():
        return [Finding(
            "data_gap:industry_meta_counts", "severe",
            "行业/概念产物 industry-all-meta.json 文件缺失",
            f"{p} 不存在。影响: 行业/概念热力图整块读不到(用户可见); "
            f"生产链=行业/概念行情导出(17:50/20:25 批)。建议查 export 行业段日志。")]
    doc = _load_json(p, None)
    if not isinstance(doc, dict):
        return [Finding(
            "data_gap:industry_meta_counts", "severe",
            "行业/概念产物 industry-all-meta.json 不可解析",
            f"{p} 不是合法 JSON dict(读到 {type(doc).__name__})。"
            f"影响: 行业/概念热力图整块读不到; 建议查导出是否写半截(原子写)。")]
    idx = doc.get("index_ids")
    con = doc.get("concept_ids")
    ic = len(idx) if isinstance(idx, (list, tuple, dict)) else -1
    cc = len(con) if isinstance(con, (list, tuple, dict)) else -1
    issues: list[str] = []
    if ic != IND_TURN_EXPECT:
        issues.append(f"index_ids={max(ic, 0) if ic >= 0 else '非列表/缺失'} != {IND_TURN_EXPECT}")
    if cc < INDUSTRY_CONCEPT_FLOOR:
        issues.append(f"concept_ids={max(cc, 0) if cc >= 0 else '非列表/缺失'} < {INDUSTRY_CONCEPT_FLOOR}")
    if not issues:
        return []
    return [Finding(
        "data_gap:industry_meta_counts", "severe",
        f"行业/概念产物数量不足({'; '.join(issues)})",
        f"industry-all-meta.json 数量校验: {'; '.join(issues)}。<br>"
        f"实测正常值: 2026-11-05 本机 / 2026-12-24 / 2026-12-25 云上均 index_ids=31、"
        f"concept_ids=91; git 历史 39 份归档样本 index_ids 恒 31。<br>"
        f"影响: 行业/概念热力图只展示残缺池(用户可见 §22 数据一致性)。"
        f"日期新鲜度(last_date==T)由 checker 22 的 cross_date:industry_meta 负责, 本节不重复。"
        f"建议查行业/概念行情导出(17:50/20:25 批)与收录清单是否被裁。")]


def _fetch_d1_sync_meta(repo: Path) -> tuple[dict | None, str]:
    """只读读取 CF D1 `sync_meta`(key→value), 返回 (meta, 失败原因)。

    P1-7: sync_fund_score_to_d1.sh 每次成功同步写 sync_meta(score_date/rows/synced_at),
    但此前无任何消费方 —— D1 停更只能靠同步脚本自身的失败状态(连败 2 次), 而「脚本成功
    跑完但写进 D1 的日期是旧的」「D1 表被清空只剩旧 meta」都看不见。
    用 wrangler 只读 SELECT(2026-12-25 云上实测 4.2s, 输出 JSON);
    凭据缺失/超时/输出不可解析一律返回原因(上层走 unobservable 告警, 判不了≠健康)。
    """
    cmd = ["npx", "--yes", "wrangler", "d1", "execute", D1_SYNC_DB, "--remote", "--json",
           "--command", "SELECT key,value FROM sync_meta"]
    try:
        r = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True,
                           timeout=D1_SYNC_TIMEOUT_SEC)
    except FileNotFoundError:
        return None, "npx/wrangler 不可用(未安装 Node)"
    except subprocess.TimeoutExpired:
        return None, f"wrangler 超时(>{D1_SYNC_TIMEOUT_SEC}s)"
    except Exception as e:  # noqa: BLE001
        return None, f"wrangler 调用异常: {type(e).__name__}: {e}"
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip()[-200:]
        return None, f"wrangler rc={r.returncode}: {tail}"
    try:
        doc = json.loads(r.stdout)
        first = doc[0] if isinstance(doc, list) and doc else doc
        rows = first.get("results") if isinstance(first, dict) else None
        if not isinstance(rows, list):
            return None, "wrangler 输出无 results 列表"
        meta = {str(x.get("key")): x.get("value") for x in rows if isinstance(x, dict)}
        if not meta:
            return None, "sync_meta 零行(表被清空/从未同步)"
        return meta, ""
    except Exception as e:  # noqa: BLE001
        return None, f"wrangler 输出不可解析: {type(e).__name__}: {e}"


def check_d1_sync_freshness(repo: Path, today: datetime,
                            fetch_meta=None) -> list[Finding]:
    """checker 24: D1 读回新鲜度(inventory §4.2 P1-7, 2026-12-25)。

    判据(交易日 22:35): D1 `sync_meta.score_date` 落后最近交易日 T 超过
    D1_SYNC_MAX_LAG_TDAYS(1) 个交易日 → warn; 读不到(凭据/网络/零行) → 独立
    unobservable warn 键(L60: 稳定键, 不许因取值失败退化成无键/静默)。
    只判 score_date, 不重复判 rows(rows 一致性由同步脚本导入后 count 对账负责)。
    实测锚点: 2026-12-25 09:0x 云上 wrangler 读回 score_date=20261224(T-1), rows=28890。
    D1 是用户可见场外筛选器(非资金链), 故 warn 而非 severe。
    """
    ds = _load_trade_dates(repo)
    t = today.strftime("%Y%m%d")
    if t not in ds:
        return []
    fetch = fetch_meta or _fetch_d1_sync_meta
    meta, why = fetch(repo)
    if meta is None:
        return [Finding(
            "data_gap:d1_sync:unobservable", "warn",
            f"D1 sync_meta 读回失败({why})",
            f"交易日 {t} 22:35 读 D1({D1_SYNC_DB}) sync_meta 失败: {why}。<br>"
            f"影响: D1 场外基金筛选器的评分日期是否新鲜**无法判定**(判不了≠健康)。"
            f"若为凭据/Node 环境问题, 同步脚本本身也会失败并由 check_failed_units 的 D1 通道报;"
            f"本键负责「读回面」可见性。稳定键每日一发+恢复, 不随原因字符串漂移。"
            f"<br>复现: cd <repo> && npx --yes wrangler d1 execute {D1_SYNC_DB} --remote --json "
            f"--command \"SELECT key,value FROM sync_meta\"")]
    score_date = _d8((meta or {}).get("score_date"))
    if not score_date:
        return [Finding(
            "data_gap:d1_sync:stale", "warn",
            "D1 sync_meta 缺 score_date",
            f"D1 sync_meta 已读到但无 score_date 键(实际键: {sorted(meta)}), 无法判断新鲜度。"
            f"影响: D1 场外筛选器评分日期未知。建议查 sync_fund_score_to_d1.sh 的 meta 写入段。")]
    gap = _trading_days_gap(repo, score_date, t)
    if gap > D1_SYNC_MAX_LAG_TDAYS:
        return [Finding(
            "data_gap:d1_sync:stale", "warn",
            f"D1 sync_meta.score_date 落后 {gap} 个交易日(最新 {score_date})",
            f"D1({D1_SYNC_DB}) sync_meta.score_date={score_date}, 落后最近交易日 {t} 达 {gap} 交易日"
            f"(阈值 {D1_SYNC_MAX_LAG_TDAYS})。<br>"
            f"影响: 场外基金筛选器 /api/fund_score 返回旧评分池(用户可见)。"
            f"生产链: pf_score_daily/weekly → sync_fund_score_to_d1.sh(16:xx); 成功会刷新 sync_meta。"
            f"若同步脚本连续失败, check_failed_units 的 D1 通道另行告警; 本键补「写进去了但日期旧」形态。")]
    return []


def _fetch_fund_score_dual() -> tuple[dict | None, str]:
    """拉两前缀 fund_score_top.json, 返回 ({标签: 对象}, "") 或 (None, 错误串)。只读 GET。"""
    out: dict = {}
    for label, url in FUND_SCORE_DUAL_URLS:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": FUND_SCORE_DUAL_UA,
                              "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=FUND_SCORE_DUAL_TIMEOUT_SEC,
                                        context=_HTTP_SSL_CTX) as resp:
                raw = resp.read()
                if (resp.headers.get("Content-Encoding", "") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                obj = json.loads(raw.decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            return None, f"{label} 拉取失败({type(e).__name__}: {e})"
        if not isinstance(obj, dict):
            return None, f"{label} 内容非对象({type(obj).__name__})"
        out[label] = obj
    return out, ""


def check_fund_score_dual(repo: Path, today: datetime, fetch=None) -> list[Finding]:
    """checker 25: fund_score 兜底前缀 data/ 与规范前缀 fund_score/ 同日对账(#438, 2026-12-25)。

    判据: 两前缀 `fund_score_top.json` 的 `date` 必须相等, 且同日 count/data 条数一致
    (内容级二次对账; 不用 HTTP ETag —— 边缘 br/gzip 重编码会改 ETag 致假阳)。
      - 不等 → **severe**(键 data_gap:fund_score_dual, 不带日期防伪恢复)。方向=兜底落后规范源
        时最危险: 规范源读取失败而兜底可读 → 前端 200 拿到旧 Top100 当成功渲染(假成功兜底)。
      - 任一前缀读不到/结构异常 → 独立 unobservable warn(键 data_gap:fund_score_dual:unobservable,
        L60: 稳定键, 判不了≠健康)。
    为什么三站一致性审计抓不到: check_r2_consistency 比对同一 key 的三条到达路径, 同 key 旧对象
    三腿恒一致通过; 本项比对的是**两个不同 R2 前缀**, 是专门补的盲区。
    写侧契约: cmd_upload_fund_score 双写两前缀(唯一写者), 由 smoke P0-18 date 断言 + 本 checker 双保险。
    交易日/非交易日都可跑(两前缀恒应同日; 非交易日不刷新则保持同日, 不误报)。
    四元组: severe / 86400(同 key 每自然日一发) / data-gap 聚合域 / 首报必达。
    """
    _ = repo, today  # 与其它 checker 同签名; 本项只依赖 R2 两前缀, 不读库/本地文件
    key = "data_gap:fund_score_dual"
    got, why = (fetch or _fetch_fund_score_dual)()
    if got is None:
        return [Finding(
            f"{key}:unobservable", "warn",
            "fund_score 双前缀对账读不到",
            f"读 fund_score_top.json 两前缀失败: {why}。<br>"
            f"影响: data/ 兜底副本是否与规范源同日**无法判定**(判不了≠健康)。"
            f"<br>复现: curl -s {FUND_SCORE_DUAL_URLS[0][1]} / curl -s {FUND_SCORE_DUAL_URLS[1][1]}")]
    d_date = _d8((got.get("data") or {}).get("date"))
    c_date = _d8((got.get("canonical") or {}).get("date"))
    if not d_date or not c_date:
        return [Finding(
            f"{key}:unobservable", "warn",
            "fund_score 双前缀缺 date 字段",
            f"两前缀 fund_score_top.json 缺 date: data={got.get('data', {}).get('date')!r} "
            f"canonical={got.get('canonical', {}).get('date')!r}。无法判定同日, 需查生成器产物结构。")]
    d_cnt = (got.get("data") or {}).get("count")
    c_cnt = (got.get("canonical") or {}).get("count")
    d_len = len((got.get("data") or {}).get("data") or [])
    c_len = len((got.get("canonical") or {}).get("data") or [])
    # 内容级二次对账用「count + data 条数」而非 HTTP ETag: 边缘对 JSON 会做 br/gzip 重编码,
    # 压缩与否会改变响应 ETag(弱校验), 拿它比会假阳; count/data_len 是产物结构指纹, 稳定可判。
    if d_date == c_date and (d_cnt, d_len) == (c_cnt, c_len):
        return []
    if d_date == c_date:
        return [Finding(
            key, "severe",
            f"fund_score 双前缀同日({d_date})但内容规模不同",
            f"两前缀 date 同为 {d_date}, 但 data/ count={d_cnt}/条数={d_len} 与规范前缀 "
            f"count={c_cnt}/条数={c_len} 不同(疑似只写了一侧/写一半)。<br>"
            f"影响: 兜底副本与规范源内容不一致, 兜底触发时 Top100 可能与主源不同。"
            f"<br>处置: 重跑 bash scripts/upload_r2.py upload-fund-score 补双写。"
            f"<br>复现: curl {FUND_SCORE_DUAL_URLS[0][1]} 与 {FUND_SCORE_DUAL_URLS[1][1]} 比对 count/len(data)")]
    direction = "兜底副本落后规范源" if d_date < c_date else "兜底副本超前规范源"
    return [Finding(
        key, "severe",
        f"fund_score 双前缀不同日(data {d_date} ≠ 规范 {c_date})",
        f"data/ 兜底前缀 date={d_date}(count={d_cnt}), 规范前缀 fund_score/ date={c_date}"
        f"(count={c_cnt}), {direction}。<br>"
        f"影响: 前端 fetchJSON 第三级兜底指向 /data/fund_score_top.json; 规范源读取失败而兜底可读时"
        f"会返回 {d_date[:4]}-{d_date[4:6]}-{d_date[6:]} 的旧 Top100 当成功渲染(仅一行小字数据日期, 假成功)。"
        f"<br>生产链: cmd_upload_fund_score 双写两前缀(唯一写者), 正常应逐日同日。"
        f"<br>处置: 手动重跑 bash scripts/upload_r2.py upload-fund-score 补双写; 若仍不一致查上传失败日志。"
        f"<br>复现: 分别 curl {FUND_SCORE_DUAL_URLS[0][1]} 与 {FUND_SCORE_DUAL_URLS[1][1]} 比对 date")]


# ── checker 26: thsc 概念采集失败看门狗(#467 P2, 2026-12-31) ──
# 背景(docs/ops/thsc-silent-fail-rca-20261231.md §3): 同花顺年线接口 12-24 起反爬拦截
# 串行连发, thsc 主链失败此前只 print 不进 collect_log, verify 查行存在性被 15:35 快照
# 反哺骗绿, 产物/退出码全绿 ⇒ 主源退化静默 5 个交易日。修复配套: runner 侧主链失败
# (P2-1)与连续 3 失败熔断跳过(P1-3)均写 collect_log warn; 本 checker 汇总当日 thsc_
# 概念「每概念最新一条状态」为 warn/error 的计数(与前端采集健康度 queries.collect_health
# 同口径, 失败后同日恢复 ok 不重复计), ≥5(熔断级或多点失败) → 一条告警。
# 告警四元组(implementer skill §0 登记要求, 与 check_data_gap_alerts 主表同口径):
#   tier=warning(warn 子项) / dedup window=86400(run_alerts 同 key 每自然日一次,
#   L60:对象族 thsc 入键, 一日一条) / 聚合域=data-gap / 首报策略=首报必达(run_alerts
#   新 key 直发)。恢复: 次日主链回绿(计数<5)→ run_alerts 发 [恢复] 并清 key。
# 计数口径提醒(#467 收尾 T2, 2027-01-01): 下方 SQL 按 metric_id LIKE 'thsc\_%' 汇总,
# 同键 warn 同时来自两链——17:50 主链(_collect_one_index 失败/熔断跳过)与 15:35
# 盘中快照反哺链(index_backfill 概念快照 超时/异常, :253/:248 族), 快照链单独多点
# 失败同样计入, 告警正文已注明两链来源与各自日志入口。
# 配置盲区登记(#467 审查 D2 → 收尾 T4, 2027-01-01, 零运行时变更): 阈值
# THSC_COLLECT_FAIL_THRESHOLD=5 与 config/indicators.yaml thsc 概念数(当前 27 个,
# 全 enabled, 2027-01-01 实测 grep 计数)耦合——若未来概念配置缩到 <5 个, 「当日≥5 条」
# 永不可达=看门狗盲区。届时需联动改本常量(或改为按概念总数比例); 当前 27 个 ⇒
# 无需动作, 仅登记。
THSC_COLLECT_FAIL_KEY = "data_gap:thsc_collect_fail"
THSC_COLLECT_FAIL_THRESHOLD = 5   # 当日 thsc_ warn/error 概念数 ≥5 → 告警(P1 修复后正常 ≤2)
THSC_COLLECT_FAIL_TOPN = 5        # 告警正文样例条数(防超长)


def check_thsc_collect_fail(repo: Path, today: datetime) -> list[Finding]:
    """checker 26: 当日 thsc_ 概念主链采集失败计数看门狗(#467 P2-2)。"""
    db = repo / "data" / "sentiment.db"
    if not db.exists():
        return [Finding(f"{THSC_COLLECT_FAIL_KEY}:env", "warn",
                        "thsc 采集失败看门狗跳过(主库缺失)",
                        f"{db} 不存在, thsc collect_log 检查未执行(环境异常)")]
    day = today.strftime("%Y%m%d")
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0)
        try:
            rows = conn.execute(
                "SELECT c.metric_id, c.status, c.message FROM collect_log c "
                "WHERE c.run_date=? AND c.metric_id LIKE 'thsc\\_%' ESCAPE '\\' "
                "AND c.id=(SELECT MAX(c2.id) FROM collect_log c2 "
                "          WHERE c2.run_date=c.run_date AND c2.metric_id=c.metric_id) "
                "AND c.status IN ('warn','error') ORDER BY c.metric_id",
                (day,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        # L60 家族: 判不了≠健康, 独立 unobservable 键(不带日期防伪恢复), 不静默;
        # 正文写清期望表结构; 键稳定 ⇒ 同 key 每自然日最多一条, 不轰炸。
        return [Finding(f"{THSC_COLLECT_FAIL_KEY}:unobservable", "warn",
                        "thsc 采集失败看门狗不可判定(collect_log 读失败)",
                        f"sentiment.db collect_log 查询失败: {type(e).__name__}: {e}。"
                        f"<br>期望格式: 表 collect_log(run_date TEXT 'YYYYMMDD', metric_id TEXT "
                        f"'thsc_*', status TEXT, message TEXT, run_at TEXT); 建表见 app/db.py SCHEMA。"
                        f"<br>请人工核对当日 17:50 采集日志 data/logs/update_all_{day}_1750.log。")]
    if len(rows) < THSC_COLLECT_FAIL_THRESHOLD:
        return []
    _sample = "; ".join(f"{r[0]}[{r[1]}] {(r[2] or '')[:80]}" for r in rows[:THSC_COLLECT_FAIL_TOPN])
    return [Finding(
        THSC_COLLECT_FAIL_KEY, "warn",
        f"同花顺概念指数采集失败 {len(rows)} 个(≥{THSC_COLLECT_FAIL_THRESHOLD}, 疑似反爬拦截)",
        f"当日({day}) collect_log 中 thsc_ 概念最新状态为 warn/error 的共 {len(rows)} 个, "
        f"正常应为 0(P1 修复后预期 ≤2); ≥{THSC_COLLECT_FAIL_THRESHOLD} = 主链被反爬拦截熔断或多点失败。"
        f"<br>计数口径: 含 15:35 快照反哺链失败(概念快照 超时/异常 也写同键 thsc_ warn, "
        f"与 17:50 主链失败同被计入; 单链回绿不必然清零)。"
        f"<br>样例(前{THSC_COLLECT_FAIL_TOPN}): {_sample}"
        f"<br>数据兜底: 15:35 盘中快照反哺在位(行不缺, source 停留合成行, 官方值待主链恢复覆盖)。"
        f"<br>排查主链: data/logs/update_all_{day}_1750.log 搜 [fail]/[skip] thsc_。"
        f"<br>排查快照反哺链: data/logs/intraday_snapshot_{day}_*.log(盘中 30 时点+15:35+20:35)"
        f"搜 概念快照获取(超时/异常, 源头 index_backfill._ths_concept_info_fetch)。"
        f"<br>若连续 3 个交易日 ≥{THSC_COLLECT_FAIL_THRESHOLD}, P1 判失败, 按 RCA §4 升级路径处理。")]


# ── 出口: dedup + ack + notify(复用 notify.py 既有通道) ──

def _load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _notify(repo: Path, subject: str, body: str, severe: bool, dry_run: bool) -> bool:
    """经 scripts/notify.py 发送(邮件渠道); severe 额外写 data/alerts/latest.md。

    返回 = **是否真发出**(`notify_sent` 判 notify.py 输出里的真实路由结果, **不看 rc**)。
    #241 同族病灶: notify.py 的 main() 所有出口恒 return 0(含「全部渠道未发出」/ tier
    `append_failed`)⇒ rc==0 不含送达告知力。旧判据 `returncode != 0 → 失败` ⇒ 通知全失败
    当日被误判成功 ⇒ `run_alerts` 落 `state[key].last_fired=today` ⇒ 该告警当日被 dedup
    抑制 = **当天失报**。fail-safe: 判不出 ⇒ 返回 False ⇒ 不落签 ⇒ 下轮重试。
    (与 check_failed_units #240 F1 / check_s06_freshness #241 共用 `scripts/notify_sent.py`。)
    """
    cmd = [sys.executable, str(repo / "scripts" / "notify.py"), subject, body]
    if severe:
        cmd.append("--severe")
    if dry_run:
        cmd.append("--dry-run")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        out = (r.stdout or "") + (r.stderr or "")
        if not notify_sent(out):
            print(f"[check_data_gap] notify 未真发出(rc={r.returncode}): {out.strip()[-300:]}",
                  file=sys.stderr)
            return False
        return True
    except Exception as e:
        print(f"[check_data_gap] notify 异常: {e}", file=sys.stderr)
        return False


def _save_state_atomic(state_p: Path, state: dict) -> None:
    """原子写(tmp + replace), 防半截文件被并发读者读走(对照 alert_ack.py _save_atomic 先例)。

    失败打日志 + 发独立 warning(fail-loud, 2026-10-02 #132)——不再静默: 去重状态写失败
    → 告警 dedup 失效 → 同一告警每轮重复轰炸(降噪逆反); 基线状态写失败 → 缺口基线丢失
    → 误报。原文件在 dumps/write 任一步失败时保持原样, 绝不截断(替代旧 write_text
    直写——进程中途死会留半截 json, _load_json 兜底虽能容错但 dedup/基线状态会静默归零)。"""
    tmp = state_p.with_suffix(".json.tmp")
    try:
        state_p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
        tmp.replace(state_p)
    except Exception as e:
        print(f"[check_data_gap] state 原子写失败(保留旧文件): {e}", file=sys.stderr)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        _notify_state_write_fail(state_p, e)


def _notify_state_write_fail(state_p: Path, e: Exception) -> None:
    """告警去重/基线状态写失败告警(#132, 2026-10-02): 独立 warning, dedup 24h。

    去重状态(data_gap_alert_state.json)写失败 → dedup 失效 → 同一告警每轮重复轰炸;
    基线状态丢失 → 缺口基线误报。必须告警提醒恢复, 而非只留 stderr 日志
    (教训 L46: 日志沉默≠无告警)。warning 非 severe: 本地基础设施故障(权限/磁盘),
    不是数据源故障; 数据级失败仍由各检查器走原告警通道, 不重复告警。
    """
    _repo = state_p.parent.parent.parent  # repo/data/alerts/<file> -> repo
    subject = "[告警][数据缺口检测] 告警去重/基线状态写失败, 可能重复轰炸或漏基线"
    body = (
        f"<b>check_data_gap_alerts._save_state_atomic 状态写失败</b>: "
        f"<code>{state_p}</code><br>异常: <code>{e}</code><br>"
        f"影响: 告警去重/基线状态(data_gap_alert_state.json)无法持久化, "
        f"同一告警可能每轮重复发送, 或基线缺失导致误报。<br>"
        f"建议: 检查 data/alerts/ 目录/磁盘权限或空间, 修复后自动恢复。"
    )
    cmd = [sys.executable, str(_repo / "scripts" / "notify.py"),
           subject, body, "--tier", "warning", "--from-prefix", "[告警]",
           "--dedup-key", "data_gap_state_write_fail", "--dedup-window", "86400"]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as ne:  # noqa: BLE001
        print(f"[check_data_gap] 状态写失败告警发送异常(不阻塞): {ne}", file=sys.stderr)


def _ack_suppressed(repo: Path, key: str, now: datetime) -> bool:
    """人工确认免打扰: data/alert_state.json 该 key acknowledged 24h 内(alert_ack.py 契约一致)。"""
    st = _load_json(repo / "data" / "alert_state.json", {})
    ent = st.get(key)
    if not isinstance(ent, dict):
        return False
    ack = ent.get("acknowledged")
    if not ack:
        return False
    try:
        t = datetime.strptime(str(ack)[:19], "%Y-%m-%d %H:%M:%S")
        return (now - t) < timedelta(hours=24)
    except Exception:
        return False


SEV_ORDER = {"info": 0, "warn": 1, "severe": 2}


def run_alerts(repo: Path, findings: list[Finding], dry_run: bool,
               now: datetime | None = None, extra_state: dict | None = None) -> None:
    """按 dedup/ack 规则发送告警 + 恢复通知, 维护 data_gap_alert_state.json。

    extra_state: 内部键(如下划线前缀的 _accum_nav_baseline 基线)合并进 state; 恢复清理
    循环跳过下划线内部键(它们不是告警 key)。dry-run 不落盘(零副作用)。
    """
    now = now or datetime.now()
    state_p = repo / "data" / "alerts" / "data_gap_alert_state.json"
    state_p.parent.mkdir(parents=True, exist_ok=True)
    state: dict = _load_json(state_p, {})
    today = now.strftime("%Y-%m-%d")

    fired_keys = {f.key for f in findings if SEV_ORDER.get(f.level, 0) >= 1}
    # 活跃 key = 本轮 findings 里该 key 存在任意级别条目(warn/severe 告警或 info 观察),
    # 用于恢复判定(F1 内审返修): 低增长(+1~9 行走 info 分支)仍是「问题活跃中」,
    # 只是不达发送阈值——若按 fired_keys 判恢复, 会发出「已恢复」误导邮件而缺口实际还在涨。
    active_keys = {f.key for f in findings}
    for f in findings:
        sev = SEV_ORDER.get(f.level, 0)
        print(f"[check_data_gap][{f.level}] {f.title}" + ("" if sev >= 1 else "  [info 只记日志]"))
        if sev < 1:
            continue
        if _ack_suppressed(repo, f.key, now):
            print(f"[check_data_gap] {f.key} 已人工确认(24h 免打扰), 跳过发送")
            continue
        if state.get(f.key, {}).get("last_fired") == today:
            print(f"[check_data_gap] {f.key} 今日已发过, 跳过(dedup)")
            continue
        subject = f"[{'严重' if f.level == 'severe' else '告警'}][数据缺口] {f.title} {now.strftime('%m-%d %H:%M')}"
        ok = _notify(repo, subject, f.detail, severe=(f.level == "severe"), dry_run=dry_run)
        if ok or dry_run:
            state[f.key] = {"last_fired": today, "level": f.level, "title": f.title}

    # 恢复通知: state 有记录但本轮连 info 级同源条目都没有 → 问题真正消失才发恢复并清 key
    for key in list(state.keys()):
        if key.startswith("_") or key in active_keys:
            continue  # 下划线内部键不参与; 同 key 本轮仍活跃(info 观察也算)不发恢复
        info = state.pop(key)
        subject = f"[恢复][数据缺口] {info.get('title', key)} 已恢复 {now.strftime('%m-%d %H:%M')}"
        body = f"告警 key: {key}<br>本轮检测已无任何同源信号(缺口闭合且无新增增长)。<br>无需操作, 已自动恢复。"
        print(f"[check_data_gap][recovered] {key} 发恢复通知(dry_run={dry_run})")
        _notify(repo, subject, body, severe=False, dry_run=dry_run)

    if extra_state:
        state.update(extra_state)

    # dry-run 零副作用: 不落盘 state(真实运行才登记/清理 dedup 状态)
    if dry_run:
        print("[check_data_gap][dry-run] state 不落盘(dry-run 零副作用)")
        return
    _save_state_atomic(state_p, state)


def run(repo: Path, dry_run: bool, now: datetime | None = None) -> int:
    today = now or datetime.now()
    state_p = repo / "data" / "alerts" / "data_gap_alert_state.json"
    prev_state: dict = _load_json(state_p, {})
    findings: list[Finding] = []
    extra: dict = {}
    findings += check_north(repo, today)
    acc_f, new_baseline = check_etf_accum_nav(
        repo, today, baseline=prev_state.get("_accum_nav_baseline"))
    findings += acc_f
    if new_baseline:
        extra["_accum_nav_baseline"] = new_baseline
    gap_f, new_gap = check_accum_nav_new_gap(
        repo, today, prev_gap=prev_state.get("_accum_nav_gap_snapshot"))
    findings += gap_f
    if new_gap:
        extra["_accum_nav_gap_snapshot"] = new_gap
    findings += check_nav_placeholder_residue(repo, today)
    findings += check_width(repo, today)
    findings += check_kelly_coverage(repo, today)
    findings += check_kelly_stale(repo, today)
    findings += check_kelly_backtest_fail(repo, today)
    findings += check_fund_freshness(repo, today)
    findings += check_fund_nav_accnav(repo, today)
    findings += check_fund_nav_allnull(repo, today)
    findings += check_fund_nav_freshness(repo, today)
    findings += check_fund_holding_freshness(repo, today)
    findings += check_ind_turn_freshness(repo, today)
    findings += check_mustreach_deliveries(repo, today)
    findings += check_mustreach_files(repo, today)
    findings += check_mustreach_db(repo, today)
    findings += check_trade_calendar_horizon(repo, today)
    # checker 20/21/22: 业务数据巡逻 P0(2026-12-24, inventory §4.1)
    findings += check_volume_floors(repo, today)
    findings += check_homepage_core(repo, today)
    findings += check_cross_product_dates(repo, today)
    # checker 23/24: 业务数据巡逻 P1(2026-12-25, inventory §4.2 P1-1/P1-7)
    findings += check_industry_meta_volume(repo, today)
    findings += check_d1_sync_freshness(repo, today)
    # checker 25: fund_score 兜底前缀 vs 规范前缀同日对账(#438, 2026-12-25)
    findings += check_fund_score_dual(repo, today)
    # checker 26: thsc 概念采集失败看门狗(#467 P2, 2026-12-31, 同花顺反爬静默退化根治)
    findings += check_thsc_collect_fail(repo, today)
    print(f"[check_data_gap] 检测完成: {len(findings)} 条发现 "
          f"(severe={sum(1 for f in findings if f.level == 'severe')}, "
          f"warn={sum(1 for f in findings if f.level == 'warn')}, "
          f"info={sum(1 for f in findings if f.level == 'info')})")
    run_alerts(repo, findings, dry_run=dry_run, now=today, extra_state=extra or None)
    return 0


def run_deploy_gate(repo: Path) -> int:
    """deploy 闸门: 只查占位残留混合行(9/8 P0 事故根因防御)。命中 → exit 1 阻断上线。

    与告警 run() 分离: 定时告警走 run()(含 dedup/ack/恢复通知), deploy 前本函数只做
    只读断言, 污染未清不放行(§23.15 上线必须完整版 / §22 数据一致性)。
    """
    findings = check_nav_placeholder_residue(repo, datetime.now())
    for f in findings:
        print(f"[check_data_gap][{f.level}] {f.title}")
        print(f"  {f.detail}")
    if any(f.level == "severe" for f in findings):
        print("[check_data_gap] ✗ 占位残留混合行存在, 终止部署(9/8 P0 污染未清)")
        return 1
    print("[check_data_gap] ✓ 无占位残留混合行")
    return 0


# ── two-way 自测: 临时库注入, 必命中+必不命中各跑一轮 ──

_TABLE_COLUMNS = {
    "daily_metric": ("date TEXT NOT NULL, metric_id TEXT NOT NULL, value REAL, source TEXT, "
                     "updated_at TEXT, PRIMARY KEY (date, metric_id)", 5),
    "etf_daily": ("date TEXT NOT NULL, etf_code TEXT NOT NULL, etf_name TEXT, accum_nav REAL, "
                  "PRIMARY KEY (date, etf_code)", 4),
    "mootdx_daily_raw": ("code TEXT NOT NULL, date TEXT NOT NULL, PRIMARY KEY (code, date)", 2),
}


def _make_dbs(base: Path, tables: dict[str, list[tuple]],
              north_state: dict | None, cap_giveup_line: str | None) -> None:
    """在 base/data 下重建 mini 库/日志/state 文件(每 case 干净重来, unlink 防残留)。"""
    data = base / "data"
    (data / "logs").mkdir(parents=True, exist_ok=True)
    for tbl, rows in tables.items():
        ddl_cols, ncol = _TABLE_COLUMNS[tbl]
        dbname = {"daily_metric": "sentiment.db", "etf_daily": "etf_national_team.db",
                  "mootdx_daily_raw": "stock_daily.db"}[tbl]
        p = data / dbname
        if p.exists():
            p.unlink()
        c = sqlite3.connect(p)
        c.execute(f"CREATE TABLE {tbl} ({ddl_cols})")
        ph = ",".join("?" * ncol)
        c.executemany(f"INSERT OR IGNORE INTO {tbl} VALUES ({ph})", rows)
        c.commit()
        c.close()
    sp = data / NORTH_STATE_FILE
    if north_state is None:
        sp.unlink(missing_ok=True)
    else:
        atomic_write_json(sp, north_state)
    lp = data / "logs" / "backfill_evening_launchd.log"
    if cap_giveup_line is None:
        lp.unlink(missing_ok=True)
    else:
        lp.write_text(cap_giveup_line + "\n", encoding="utf-8")


def _series(a: str, b: str) -> list[str]:
    """YYYYMMDD a..b 全部自然日(测试夹具用)。"""
    d0, d1 = datetime.strptime(a, "%Y%m%d"), datetime.strptime(b, "%Y%m%d")
    out, d = [], d0
    while d <= d1:
        out.append(d.strftime("%Y%m%d"))
        d += timedelta(days=1)
    return out


def self_test() -> int:
    """two-way: case B(正常)必不命中 + case A/A2/A3 注入态按预期必命中/降级/静默。"""
    now = datetime(2026, 8, 27, 22, 35)
    fails: list[str] = []

    def all_tables(north_dates, width_spec, null_rows, mootdx_dates):
        return {
            "daily_metric": ([("".join(d), "a_fund_north", 1.0, "t", "t") for d in north_dates] +
                             [("".join(d), mid, 1.0, "t", "t")
                              for mid, ds in width_spec.items() for d in ds]),
            "etf_daily": null_rows + [(("".join(d)), "600000", "沪深300ETF", 1.0) for d in mootdx_dates],
            "mootdx_daily_raw": [("510300", "".join(d)) for d in mootdx_dates],
        }

    with tempfile.TemporaryDirectory(prefix="gap_alert_test_") as td:
        base = Path(td)
        normal = _series("20260101", "20260826")

        # ── case B: 一切正常 → 四 checker 无 warn/severe ──
        width_full = {m: normal for m in WIDTH_GROUP_FULL}
        width_new = {m: normal for m in WIDTH_GROUP_NEW}
        _make_dbs(base, all_tables(normal, {**width_full, **width_new}, [], normal),
                  north_state=None, cap_giveup_line=None)
        fB = (check_north(base, now) + check_etf_accum_nav(base, now)[0] +
              check_width(base, now))
        badB = [f for f in fB if SEV_ORDER.get(f.level, 0) >= 1]
        if badB:
            fails.append(f"case B(正常态)不应命中 warn/severe: {[(f.key, f.level) for f in badB]}")

        # ── case A: 四类异常注入 → 每 checker 必命中且级别正确 ──
        # 北向: 挖内部洞 0502~0531(31天>15) + 顶部砍到 0731(stale 落后27天>14)
        north = [d for d in normal if not ("20260502" <= d <= "20260531") and d <= "20260731"]
        width_a = {**width_full, **width_new}
        width_a["a_width_zb_count"] = [d for d in normal if d <= "20260710"]    # 停更47天>30
        width_a["a_width_seal_rate"] = [d for d in normal if d <= "20260710"]
        width_a["a_width_daban_premium"] = [d for d in normal if d <= "20260815"]  # 落后12天(容忍5~30=mild)
        nulls_a = [("20260301", f"51{i:04d}", "沪深300ETF", None) for i in range(25)]  # 25行>=20 且最老179天>90
        _make_dbs(base, all_tables(north, width_a, nulls_a, normal),
                  north_state=None,
                  cap_giveup_line="2026-08-27 16:35:01 [INFO] [a_fund_north][hkex] 分轮回补前沿 "
                                  "20250130 已越过硬顶 210天(≈源保留窗),放弃分轮回归常规增量")
        fA = check_north(base, now) + check_etf_accum_nav(base, now)[0] + check_width(base, now)
        keysA = {f.key: f.level for f in fA}
        expectA = {
            "data_gap:north_stale": "severe",        # 最新 0731, 落后27天>14
            "data_gap:north_hole": "severe",         # 洞31天+无state+日志实锤
            "data_gap:width_gap": "severe",          # zb/seal 停更47天>30
        }
        # etf_accum_nav 的增量口径由 case A3 套件单独覆盖(建档/低增静默/高增severe)
        for k, lv in expectA.items():
            if k not in keysA:
                fails.append(f"case A 缺告警 {k} (got={list(keysA)})")
            elif keysA[k] != lv:
                fails.append(f"case A {k} 期望 {lv} 实得 {keysA[k]}")
        nh_detail = " ".join(f.detail for f in fA if f.key == "data_gap:north_hole")
        if CAP_GIVEUP_ANCHOR not in nh_detail:
            fails.append("case A north_hole detail 未附「已越过硬顶」日志实锤")
        # mild 单指标(daban_premium 落后12天)被 severe 主条吞并时不另计; 洞文本须含日期区间
        nh_title = " ".join(f.title for f in fA if f.key == "data_gap:north_hole")
        if "20260501" not in nh_title and "20260501" not in nh_detail:
            fails.append("case A north_hole 未描述洞区间(应含 20260501→20260601)")

        # ── case A2: 洞 + 有分轮state(无日志实锤) → 降级 warn(推进中观察) ──
        _make_dbs(base, all_tables(north, width_a, nulls_a, normal),
                  north_state={"metric_id": "a_fund_north", "earliest_covered": "20260601",
                               "updated_at": "2026-08-27 16:35:00"},
                  cap_giveup_line=None)
        fA2 = {f.key: f.level for f in check_north(base, now)}
        if fA2.get("data_gap:north_hole") != "warn":
            fails.append(f"case A2 有 state 应降为 warn, 实得 {fA2.get('data_gap:north_hole')}")

        # ── case A3: 首轮无基线 → accum NULL 存量只建档(info), 不告警; 次轮起按增量判定 ──
        nulls_25 = [("20260301", f"51{i:04d}", "沪深300ETF", None) for i in range(25)]
        _make_dbs(base, all_tables(normal, {**width_full, **width_new}, nulls_25, normal),
                  north_state=None, cap_giveup_line=None)
        fa3, bl = check_etf_accum_nav(base, now)
        a3_bad = [f for f in fa3 if SEV_ORDER.get(f.level, 0) >= 1]
        if a3_bad or not bl or bl.get("count") != 25:
            fails.append(f"case A3 首轮应只建档(info)+返回基线25, 实得 "
                         f"{[(f.key, f.level) for f in fa3]} / baseline={bl}")
        # +8 行(<10): 不告警; +60 行(>50): severe
        nulls_33 = nulls_25 + [("20260401", f"71{i:02d}", "沪深300ETF", None) for i in range(8)]
        _make_dbs(base, all_tables(normal, {**width_full, **width_new}, nulls_33, normal),
                  north_state=None, cap_giveup_line=None)
        fa3b, _ = check_etf_accum_nav(base, now, baseline=bl)
        if any(SEV_ORDER.get(f.level, 0) >= 1 for f in fa3b):
            fails.append(f"case A3b 增长+8(<告警线10)不应告警: {[(f.key, f.level) for f in fa3b]}")
        nulls_85 = nulls_25 + [(("20260401"), f"81{i:03d}", "沪深300ETF", None) for i in range(60)]
        _make_dbs(base, all_tables(normal, {**width_full, **width_new}, nulls_85, normal),
                  north_state=None, cap_giveup_line=None)
        fa3c, _ = check_etf_accum_nav(base, now, baseline=bl)
        lv3c = next((f.level for f in fa3c if f.key == "data_gap:etf_accum_nav_gap"), None)
        if lv3c != "severe":
            fails.append(f"case A3c 增长+60(>severe线50)应 severe, 实得 {lv3c}")

        # ── case A7: 方案 D 新增缺价 diff 两向自测 ──
        # A7a: 首轮建档中心化 —— 缺价清单非空 → info 建档 + 返回快照(清单含全部 null)
        _make_dbs(base, all_tables(normal, {**width_full, **width_new},
                                   [("20260904", "513050", "中概互联网ETF", None)], normal),
                  north_state=None, cap_giveup_line=None)
        fa7a, snap_a = check_accum_nav_new_gap(base, now)
        bad_a7a = [f for f in fa7a if SEV_ORDER.get(f.level, 0) >= 1]
        if bad_a7a:
            fails.append(f"case A7a 首轮建档不应告警: {[(f.key, f.level) for f in bad_a7a]}")
        if not snap_a or not snap_a.get("gap") or "513050" not in snap_a["gap"]:
            fails.append(f"case A7a 快照应含 513050 缺价, 实得 gap={ (snap_a or {}).get('gap') }")
        # A7b: 无新增 → 无任何告警
        fa7b, snap_b = check_accum_nav_new_gap(base, now, prev_gap=snap_a)
        if fa7b:
            fails.append(f"case A7b 无新增缺价不应告警: {[(f.key, f.level) for f in fa7b]}")
        # A7c: 新增非QDII缺价(600001 历史回归) → warn; QDII(513050 再来一天)只记 info
        _make_dbs(base, all_tables(normal, {**width_full, **width_new},
                                   [("20260904", "513050", "中概互联网ETF", None),
                                    ("20260903", "600001", "上证50ETF华泰", None),
                                    ("20260905", "513050", "中概互联网ETF", None)], normal),
                  north_state=None, cap_giveup_line=None)
        fa7c, snap_c = check_accum_nav_new_gap(base, now, prev_gap=snap_a)
        if not any(f.key == ACC_NAV_GAP_KEY and f.level == "warn" for f in fa7c):
            fails.append(f"case A7c 新增非QDII回归缺价应 warn, findings={[(f.key, f.level) for f in fa7c]}")
        qdii_info = [f for f in fa7c if f.key == ACC_NAV_GAP_KEY and f.level == "info"]
        if not qdii_info and not any("QDII" in f.title for f in fa7c):
            fails.append("case A7c QDII 新增缺价应有 info 观察条目")

        # ── case F: 资金面保鲜 two-way 自测(checker 9, 2026-09-30) ──
        def _write_fund(base_p, fund_dates, trade_dates):
            """重写 base/data/daily_metric 的 fund 系列数据 + 写 trade_dates.txt(交易日历)。
            fund_dates={mid: [自然日串列表]}; trade_dates 为升序交易日(须含 now 当日)。"""
            p = base_p / "data"
            conn = sqlite3.connect(p / "sentiment.db")
            conn.execute("DELETE FROM daily_metric WHERE metric_id IN ('a_fund_main','a_fund_margin','a_fund_north')")
            rows = []
            for mid, ds in fund_dates.items():
                rows += [("".join(d), mid, 1.0, "t", "t") for d in ds]
            if rows:
                conn.executemany("INSERT OR IGNORE INTO daily_metric VALUES (?,?,?,?,?)", rows)
            conn.commit()
            conn.close()
            (p / "trade_dates.txt").write_text("\n".join(trade_dates), encoding="utf-8")
        # now=08-27(交易日历含该日); 连续 4 个交易日 08-24/25/26/27(仅作有序判定用)
        _td = ["20260824", "20260825", "20260826", "20260827"]
        # F1: 正常(两指标最新都到 08-27, lag=0) → 不命中 warn/severe
        _write_fund(base, {"a_fund_main": ["20260826", "20260827"],
                           "a_fund_margin": ["20260826", "20260827"]}, _td)
        fF1 = check_fund_freshness(base, datetime(2026, 8, 27, 22, 35))
        badF1 = [f for f in fF1 if SEV_ORDER.get(f.level, 0) >= 1]
        if badF1:
            fails.append(f"case F1(正常态)资金面不应命中 warn/severe: {[(f.key, f.level) for f in badF1]}")
        # F2: 落后 >=FUND_SEVERE_BACK(5) → SEVERE
        _write_fund(base, {"a_fund_main": ["20260820"],
                           "a_fund_margin": ["20260820"]}, _td)
        fF2 = check_fund_freshness(base, datetime(2026, 8, 27, 22, 35))
        if not any(f.level == "severe" for f in fF2 if f.key == FUND_KEY):
            fails.append(f"case F2(落后超SEVERE线)应 severe, 实得 {[(f.key, f.level) for f in fF2]}")
        # F3: 落后 FUND_WARN_BACK(2) 达 warn
        _write_fund(base, {"a_fund_main": ["20260825"],
                           "a_fund_margin": ["20260825"]}, _td)
        fF3 = check_fund_freshness(base, datetime(2026, 8, 27, 22, 35))
        if not any(f.level == "warn" for f in fF3 if f.key == FUND_KEY):
            fails.append(f"case F3(落后warn线)应 warn, 实得 {[(f.key, f.level) for f in fF3]}")
        # F4: 非交易日今天(08-30 周六)不判
        fF4 = check_fund_freshness(base, datetime(2026, 8, 30, 22, 35))
        if fF4:
            fails.append(f"case F4(非交易日)不应判, 实得 {[(f.key, f.level) for f in fF4]}")

        # ── case K/K2/K4: 交易记录断档监控 two-way 自测(设计 §7 项 1/4) ──
        # 生产 trades 顶层 fields 列(单一事实源 = signal_kelly_backtest.TRADE_FIELDS, 2026-11-24 起 28 列);
        # 仅作夹具形态真实用(本检查器只消费 quadrants 行 [0:3]), 照抄不 import(避免自测引入重模块)。
        _TRADE_FIELDS_FIXTURE = [
            "signal_date", "index_id", "signal", "buy_date", "sell_date", "etf_code", "etf_name",
            "track_tier", "track_score", "match_method", "track_low_confidence",
            "buy_price", "sell_price", "shares", "profit", "return_pct",
            "hold_days", "sell_reason", "current_price", "real_buy_price", "real_buy_date",
            "real_current_price",
            "market_state", "market_tier", "market_tier_all", "market_tier_cyb", "rating", "ma3"]

        def _kelly_files(repo_p, sd_sigs, latest_trades, nav_ok, placeholder_98=False,
                         open_ok=False, freeze=None, generated_at="2026-09-08 05:10",
                         mtime_age_h=None):
            """写 kelly 检查器依赖文件(board_etf_map/universe_rules/trade_dates/trades + signal_daily + 次日价)。
            nav_ok=False 时 9/4 三 ETF 不写 9/7 次日价(模拟 R3 缺价 → 应降 WARN 场景)。
            placeholder_98=True 时 9/8 写盘中占位行(etf_name=etf_code 同值假数据 accum_nav=1.5/open=1.49,
            模拟 F2 盘中场景: 占位行不算真价, 覆盖源不推进到 9/8 → nav_ready 不判 SEVERE)。
            open_ok=True 时 9/7 次日价 open 也写(模拟「已具备次日价仍缺」blocked=False, C 类降级可测)。
            freeze 为 dict 时写冻结表(KELLY_FREEZE_FILE), None 则删旧文件(防跨 case 残留影响 #125 A/C/D)。
            generated_at=None → 按生产新格式写(顶层无 generated_at, #222 起形态, B2 走 mtime 单源);
            mtime_age_h=N → 把 trades 文件 mtime 相对自测 now 回拨 N 小时(驱动 B2 mtime 判定, 不依赖真实钟)。"""
            d = repo_p
            (d / "static-site" / "data").mkdir(parents=True, exist_ok=True)
            (d / "config").mkdir(parents=True, exist_ok=True)
            (d / "static-site" / "data" / "board_etf_map.json").write_text(
                json.dumps({"csi_931946": [{"code": "159011", "name": "养殖ETF华安", "track_score": 90}],
                            "sw_801010": [{"code": "159275", "name": "农牧渔ETF华宝", "track_score": 88}],
                            "sw_801210": [{"code": "562510", "name": "旅游ETF华夏", "track_score": 86}]}),
                encoding="utf-8")
            (d / "config" / "universe_rules.yaml").write_text("", encoding="utf-8")
            (d / "data" / "trade_dates.txt").write_text(
                "\n".join(["20260901", "20260902", "20260903", "20260904", "20260907", "20260908"]),
                encoding="utf-8")
            # trades 产物: #250② —— #222(2026-10-11)起生产顶层已撤 generated_at/period_cutoffs
            # (signal_kelly_backtest._build_outputs L1864-1874), B2 因此走文件 mtime 单源;
            # 旧夹具(带 generated_at)只覆盖「有键」路径, mtime 单源常态无用例(L49 同类预防)。
            # generated_at=None 时按**生产新形态**写 {buy_amount,fields,quadrants}(真样本形态,
            # 列清单源自生产单一事实源 signal_kelly_backtest.TRADE_FIELDS); 默认值保留旧格式样本不删。
            trades_doc = {"quadrants": latest_trades}
            if generated_at is not None:
                trades_doc = {"generated_at": generated_at, **trades_doc}
            else:
                trades_doc = {"buy_amount": 10000, "fields": _TRADE_FIELDS_FIXTURE, **trades_doc}
            _trades_f = d / "static-site" / "data" / "signal_kelly_trades.json"
            _trades_f.write_text(json.dumps(trades_doc), encoding="utf-8")
            if mtime_age_h is not None:
                _ts = now.timestamp() - mtime_age_h * 3600
                os.utime(_trades_f, (_ts, _ts))
            _fp = d / "static-site" / "data" / KELLY_FREEZE_FILE
            if freeze is not None:
                _fp.write_text(json.dumps(freeze), encoding="utf-8")
            else:
                _fp.unlink(missing_ok=True)  # 防跨 case 残留(前 case 写了冻结表会污染后 case)
            conn = sqlite3.connect(d / "data" / "sentiment.db")
            conn.execute("CREATE TABLE IF NOT EXISTS signal_daily (date TEXT NOT NULL, index_id TEXT NOT NULL, "
                         "signal TEXT NOT NULL, PRIMARY KEY (date, index_id, signal))")
            conn.execute("DELETE FROM signal_daily")  # 每 case 清空重插, 防跨 case 残留抬高 T
            conn.executemany("INSERT OR IGNORE INTO signal_daily VALUES (?,?,?)", sd_sigs)
            conn.commit()
            conn.close()
            try:
                conn = sqlite3.connect(d / "data" / "etf_national_team.db")
                conn.execute("ALTER TABLE etf_daily ADD COLUMN open REAL")
                conn.close()
            except Exception:
                pass
            codes = [("159011", "养殖ETF华安"), ("159275", "农牧渔ETF华宝"), ("562510", "旅游ETF华夏")]
            nav_rows = []
            for code, name in codes:
                if nav_ok:
                    nav_rows.append(("20260907", code, name, 1.1, 1.0 if open_ok else None))
                if placeholder_98:
                    # 盘中占位行: etf_name=etf_code 同值假数据(accum_nav/open 全同值, 无 close)
                    nav_rows.append(("20260908", code, code, 1.5, 1.49))
                else:
                    nav_rows.append(("20260908", code, name, 1.2, None))
            conn = sqlite3.connect(d / "data" / "etf_national_team.db")
            conn.execute("DELETE FROM etf_daily WHERE etf_code IN ('159011','159275','562510')")
            conn.executemany("INSERT OR IGNORE INTO etf_daily (date, etf_code, etf_name, accum_nav, open) "
                             "VALUES (?,?,?,?,?)", nav_rows)
            conn.commit()
            conn.close()

        k_sig = [("20260903", "csi_931946", "buy_special"),
                 ("20260904", "csi_931946", "buy_special"),
                 ("20260904", "sw_801010", "buy_special"),
                 ("20260904", "sw_801210", "buy_special"),
                 ("20260907", "csi_399976", "buy_aux"),
                 ("20260908", "csi_399976", "buy_aux")]
        k_break = {"G": {"all_w": [["20260903", "csi_931946", "buy_special"]]}}
        k_ok = {"G": {"all_w": [["20260903", "csi_931946", "buy_special"],
                                ["20260904", "csi_931946", "buy_special"],
                                ["20260904", "sw_801010", "buy_special"],
                                ["20260904", "sw_801210", "buy_special"],
                                ["20260907", "csi_399976", "buy_aux"]]}}
        # case K: 断档(trades 只到 9/3, 9/4 信号未入账且次日价齐) → coverage SEVERE + stale B1 SEVERE
        _kelly_files(base, k_sig, k_break, nav_ok=True)
        fK = check_kelly_coverage(base, now) + check_kelly_stale(base, now)
        kc = [f for f in fK if f.key == KELLY_COVERAGE_KEY]
        if not kc or kc[0].level != "severe":
            fails.append(f"case K kelly_coverage 期望 severe 实得 {(kc[0].level if kc else '无')}")
        if not kc or "20260904" not in kc[0].detail:
            fails.append("case K kelly_coverage detail 未列出 20260904 缺失")
        b1 = [f for f in fK if f.key == KELLY_STALE_KEY and "最新信号日" in f.title]
        if not b1 or b1[0].level != "severe":
            fails.append(f"case K kelly_stale B1 期望 severe 实得 {(b1[0].level if b1 else '无')}")
        # case K2: 全入账 → 0 finding
        _kelly_files(base, k_sig, k_ok, nav_ok=True)
        fK2 = check_kelly_coverage(base, now) + check_kelly_stale(base, now)
        badK2 = [f for f in fK2 if SEV_ORDER.get(f.level, 0) >= 1]
        if badK2:
            fails.append(f"case K2(正常)不应命中 warn/severe: {[(f.key, f.level) for f in badK2]}")
        # case K4: 断档但 9/4 全缺次日价(T=9/7, 9/4=t_prev) → 降 WARN 防首日吓人
        _kelly_files(base, k_sig[:-1], k_break, nav_ok=False)
        fK4 = check_kelly_coverage(base, now)
        kc4 = [f for f in fK4 if f.key == KELLY_COVERAGE_KEY]
        if not kc4 or kc4[0].level != "warn":
            fails.append(f"case K4 全缺次日价应降 warn, 实得 {(kc4[0].level if kc4 else '无')}")

        # case K5: 盘中占位行(etf_name=etf_code 同值假数据)不算真价 → nav 不推进到 T,
        # 9/7 信号缺次日价(9/8 占位被排除) → coverage 降 warn + stale 不判 SEVERE(F2 返修回归)。
        # K5 断档深度仍=2(trades 到 9/4, T=9/8), 但全部缺失集中在 =T-1 且缺次日价 → 该降 warn。
        k_intraday = {"G": {"all_w": [["20260903", "csi_931946", "buy_special"],
                                      ["20260904", "csi_931946", "buy_special"],
                                      ["20260904", "sw_801010", "buy_special"],
                                      ["20260904", "sw_801210", "buy_special"]]}}
        k_sig5 = [("20260903", "csi_931946", "buy_special"),
                  ("20260904", "csi_931946", "buy_special"),
                  ("20260904", "sw_801010", "buy_special"),
                  ("20260904", "sw_801210", "buy_special"),
                  ("20260907", "csi_931946", "buy_special"),   # 9/7 有信号无 trade → 缺次日价(9/8 占位) → 应降 warn
                  ("20260908", "csi_399976", "buy_aux")]
        _kelly_files(base, k_sig5, k_intraday, nav_ok=True, placeholder_98=True)
        fK5 = check_kelly_coverage(base, now) + check_kelly_stale(base, now)
        kc5 = [f for f in fK5 if f.key == KELLY_COVERAGE_KEY]
        if kc5 and kc5[0].level == "severe":
            fails.append("case K5(盘中占位行)coverage 不应 severe(缺次日价应降 warn), 实得 severe")
        badK5 = [f for f in fK5 if SEV_ORDER.get(f.level, 0) >= 2]
        if badK5:
            fails.append(f"case K5(盘中占位行)不应命中 severe: {[(f.key, f.level) for f in badK5]}")

        # case K6: 22:35 盘后无占位行 + nav 真推进到 T + trades 落后>=2交易日 → SEVERE 仍触发
        # (F2 返修双保险: 排除占位行不能把「真断档」也一并吞掉)
        _kelly_files(base, k_sig, k_break, nav_ok=True)
        fK6 = check_kelly_coverage(base, now) + check_kelly_stale(base, now)
        kc6 = [f for f in fK6 if f.key == KELLY_COVERAGE_KEY]
        if not kc6 or kc6[0].level != "severe":
            fails.append(f"case K6(盘后真断档)coverage 应仍 severe, 实得 {(kc6[0].level if kc6 else '无')}")
        b1_6 = [f for f in fK6 if f.key == KELLY_STALE_KEY and "最新信号日" in f.title]
        if not b1_6 or b1_6[0].level != "severe":
            fails.append(f"case K6(盘后真断档)stale B1 应仍 severe, 实得 {(b1_6[0].level if b1_6 else '无')}")

        # case B2(#250②): 生产新格式(顶层无 generated_at, #222 起) → B2 走 mtime 单源 两向。
        #   常态: mtime 距今 1h(<48h) → B2 不告警(旧的「有 generated_at」夹具覆盖不到这条路径)。
        #   过期: mtime 距今 120h(>KELLY_STALE_MAX_H=48) → B2 severe(判别力锚点: 把 B2 的 mtime
        #   项去掉/改成恒 fresh, 本 case 必红)。mtime 相对自测 now 显式回拨 ⇒ 不依赖真实钟。
        #   B2 finding 标题形如「交易记录产物生成于 …」(“产物生成于”), 以此与 B1 条目区分。
        _b2t = lambda fs: [f for f in fs if f.key == KELLY_STALE_KEY and "产物生成于" in f.title]
        _kelly_files(base, k_sig, k_ok, nav_ok=True, generated_at=None, mtime_age_h=1.0)
        _b2o = _b2t(check_kelly_stale(base, now))
        if _b2o:
            fails.append(f"case B2new 新格式 mtime 1h(<48h) 不应命中 B2: {[f.title for f in _b2o]}")
        _kelly_files(base, k_sig, k_ok, nav_ok=True, generated_at=None, mtime_age_h=120.0)
        _b2s = _b2t(check_kelly_stale(base, now))
        if not _b2s or _b2s[0].level != "severe":
            fails.append(f"case B2stale 新格式 mtime 120h(>48h) 应 B2 severe, "
                         f"实得 {[(f.key, f.level, f.title) for f in check_kelly_stale(base, now)]}")

        # ── #125 C 类降级「同日期参照」two-way 自测(A/C/D 三 case) ──
        # A: 无冻结键 + signal_date 当天 trades 有别的信号入账 → 回测链当天在跑, 单点缺口良性 → 降 WARN
        # C: 有冻结键 → 降 WARN(回归, 原行为不许退化; 冻结表命中路径)
        # D: 无冻结键 + signal_date 当天 trades 0 条入账 → 真故障(链没跑/挂了) → 保持 SEVERE
        # 构造: 0904 csi_931946 缺失(blocked=False, 0907 次日价齐 via open_ok=True); 0908 信号抬 T=0908,
        # depth=2 → SEVERE 起点, 再由 C 类判据决定是否降 WARN。
        # case A: 0904 当天 trades 有 sw_801010 入账(同日期参照命中) → WARN
        _kelly_files(base, [("20260904", "csi_931946", "buy_special"),
                            ("20260904", "sw_801010", "buy_special"),
                            ("20260908", "sw_801010", "buy_special")],
                     {"G": {"all_w": [["20260904", "sw_801010", "buy_special"]]}},
                     nav_ok=True, open_ok=True, freeze=None)
        fA125 = check_kelly_coverage(base, now) + check_kelly_stale(base, now)
        kcA = [f for f in fA125 if f.key == KELLY_COVERAGE_KEY]
        if not kcA or kcA[0].level != "warn":
            fails.append(f"case A(#125 同日期参照)coverage 期望 warn 实得 {(kcA[0].level if kcA else '无')}")
        badA = [f for f in fA125 if f.key == KELLY_STALE_KEY and SEV_ORDER.get(f.level, 0) >= 2]
        if badA:
            fails.append(f"case A(#125)stale 不应 SEVERE(同日期有入账=良性): {[(f.key, f.level) for f in badA]}")
        # case C: 冻结表有键(0904|csi_931946|buy_special) → WARN(回归)
        _kelly_files(base, [("20260904", "csi_931946", "buy_special"),
                            ("20260908", "sw_801010", "buy_special")],
                     {"G": {"all_w": [["20260903", "csi_931946", "buy_special"]]}},
                     nav_ok=True, open_ok=True,
                     freeze={"20260904|csi_931946|buy_special": {"code": "159011"}})
        fC125 = check_kelly_coverage(base, now) + check_kelly_stale(base, now)
        kcC = [f for f in fC125 if f.key == KELLY_COVERAGE_KEY]
        if not kcC or kcC[0].level != "warn":
            fails.append(f"case C(#125 冻结键回归)coverage 期望 warn 实得 {(kcC[0].level if kcC else '无')}")
        badC = [f for f in fC125 if f.key == KELLY_STALE_KEY and SEV_ORDER.get(f.level, 0) >= 2]
        if badC:
            fails.append(f"case C(#125)stale 不应 SEVERE(冻结表命中): {[(f.key, f.level) for f in badC]}")
        # case D: 无冻结键 + 当天 0 条入账 → SEVERE(真故障判别维度)
        _kelly_files(base, [("20260904", "csi_931946", "buy_special"),
                            ("20260908", "sw_801010", "buy_special")],
                     {"G": {"all_w": [["20260903", "csi_931946", "buy_special"]]}},
                     nav_ok=True, open_ok=True, freeze=None)
        fD125 = check_kelly_coverage(base, now) + check_kelly_stale(base, now)
        kcD = [f for f in fD125 if f.key == KELLY_COVERAGE_KEY]
        if not kcD or kcD[0].level != "severe":
            fails.append(f"case D(#125 真故障)coverage 期望 severe 实得 {(kcD[0].level if kcD else '无')}")
        b1D = [f for f in fD125 if f.key == KELLY_STALE_KEY and "最新信号日" in f.title]
        if not b1D or b1D[0].level != "severe":
            fails.append(f"case D(#125 真故障)stale B1 期望 severe 实得 {(b1D[0].level if b1D else '无')}")

        # ── case C1/C2: check_kelly_backtest_fail two-way 自测(F3 返修, 设计 §7 项 3/4) ──
        # 用临时 deploy 日志夹具掩盖 F1「tail 读空→假 WARN」回归: C2ok 断言含锚点不告警。
        def _deploy_logs(repo_p, files):
            """写 deploy_*.log 夹具(先清旧 deploy 日志, 防跨 case 残留)。files=[(name, content, age_days)]。
            age_days>0 时把 mtime 回拨(相对自测 now), 驱动 C1「成功 deploy 距今>2天」判定。"""
            ld = repo_p / "data" / "logs"
            ld.mkdir(parents=True, exist_ok=True)
            for old in ld.glob("deploy_*.log"):
                old.unlink(missing_ok=True)
            for name, content, age_days in files:
                p = ld / name
                p.write_text(content, encoding="utf-8")
                if age_days:
                    ts = now.timestamp() - age_days * 86400
                    os.utime(p, (ts, ts))

        _anchor_ok = "=== deploy.sh 结束 2026-09-08 09:31:10 退出码=0 ===\n"
        _anchor_fail = "=== deploy.sh 结束 2026-09-08 09:31:10 退出码=1 ===\n"
        # C1ok: 含成功锚点 + mtime 近 → 不告警
        _deploy_logs(base, [("deploy_20260908_0908.log", _anchor_ok, 0)])
        if check_kelly_backtest_fail(base, now):
            fails.append(f"case C1ok 最近成功 deploy 不应告警: "
                         f"{[(f.key, f.level, f.title) for f in check_kelly_backtest_fail(base, now)]}")
        # C1stale: 唯一成功锚点距今 3 天(>KELLY_FAIL_MAX_DAYS=2) → C1 WARN
        _deploy_logs(base, [("deploy_20260905_2235.log", _anchor_ok, 3)])
        fC1 = check_kelly_backtest_fail(base, now)
        c1 = [f for f in fC1 if f.key == KELLY_BT_FAIL_KEY and "deploy 距今" in f.title]
        if not c1 or c1[0].level != "warn":
            fails.append(f"case C1stale 期望 C1 WARN(成功 deploy 距今>2 天), 实得 {[(f.key, f.level, f.title) for f in fC1]}")
        # C2ok: 最新 deploy 尾部含成功锚点 → 不告警(F1 回归守门: tail 读空→假 WARN 必须被抓)
        _deploy_logs(base, [("deploy_20260908_0908.log", _anchor_ok, 0)])
        if check_kelly_backtest_fail(base, now):
            fails.append(f"case C2ok 最新 deploy 尾部含成功锚点不应告警(F1 回归): "
                         f"{[(f.key, f.level, f.title) for f in check_kelly_backtest_fail(base, now)]}")
        # C2fail: 最新 deploy 尾部无成功锚点(rc=1) → C2 WARN
        _deploy_logs(base, [("deploy_20260908_0908.log", _anchor_fail, 0)])
        # 改动9(2026-09-29): C2 对最新 deploy 日志 mtime 距今 <30min 跳过(grace),
        # case 夹具回拨 1h 让 C2 真正可判(否则被 grace 跳过只剩 C1 无成功记录, 测不到 C2)
        _ts_back = now.timestamp() - 3600
        os.utime(base / "data" / "logs" / "deploy_20260908_0908.log", (_ts_back, _ts_back))
        fC2 = check_kelly_backtest_fail(base, now)
        c2 = [f for f in fC2 if f.key == KELLY_BT_FAIL_KEY and "无成功标记" in f.title]
        if not c2 or c2[0].level != "warn":
            fails.append(f"case C2fail 最新 deploy 尾部无锚点应 C2 WARN, "
                         f"实得 {[(f.key, f.level, f.title) for f in fC2]}")

        # ── case A4: run_alerts 出口链路(stub notify 真发模式): state 登记+dedup+恢复通知
        # + extra_state 内部键保留(dry-run 不落盘由生产 --dry-run 行为保证) ──
        # stub notify.py 验证子进程调用通路。⚠️ #250①(2026-10-17): stub 必须与生产语义对齐 ——
        # _notify(:1556) 用 notify_sent(out) 判「真发出」(**不看 rc**), 而 run_alerts(:1665) 只在
        # 真发出 或 dry_run 时才落 state[key].last_fired。旧 stub `import sys; sys.exit(0)` 零输出
        # ⇒ notify_sent("") = False ⇒ state 恒不登记 ⇒ 本 case 恒 FAIL(2026-10-09 notify_sent
        # 改造漏同步此处, 该自测无 CI 包装 ⇒ 九天无人察觉)。修法=stub 对齐生产成功行
        # (notify.py:3181 `[notify] 汇总：已发出 …`), 非改生产语义迁就 stub。
        # marker 落盘 = 打桩生效证据(L48: 自测前必先打桩并证桩生效; marker 命中 ⇔ 子进程跑的是
        # 本 stub 而非真实 notify.py, 即本次自测零真实外发)。
        stub = base / "scripts" / "notify.py"
        stub.parent.mkdir(parents=True, exist_ok=True)
        _stub_marker = base / "stub_invoked.marker"
        stub.write_text(
            "import sys\n"
            f"open({str(_stub_marker)!r}, 'a').write('1')\n"
            "print('[notify] 汇总：已发出 email/feishu', file=sys.stderr)\n"
            "sys.exit(0)\n",
            encoding="utf-8")
        test_findings = [
            Finding("data_gap:t1", "severe", "T1 标题", "T1 明细"),
            Finding("data_gap:t1", "severe", "T1 标题二", "T1 明细二"),  # 同 key 第二条触发 dedup 只登记一次
        ]
        run_alerts(base, test_findings, dry_run=False, now=datetime(2026, 8, 27, 22, 35),
                   extra_state={"_accum_nav_baseline": {"count": 376}})
        st1 = _load_json(base / "data" / "alerts" / "data_gap_alert_state.json", {})
        if set(st1.keys()) != {"data_gap:t1", "_accum_nav_baseline"}:
            fails.append(f"case A4 state 应登记 t1+基线内部键, 实得 {list(st1)}")
        # 第二轮无该 finding → 发恢复清 t1, 基线内部键不受恢复清理影响
        run_alerts(base, [], dry_run=False, now=datetime(2026, 8, 28, 22, 35))
        st2 = _load_json(base / "data" / "alerts" / "data_gap_alert_state.json", {})
        if set(st2.keys()) != {"_accum_nav_baseline"}:
            fails.append(f"case A4 恢复后应只剩基线内部键, 实得 {list(st2)}")
        # L48 打桩生效证据: stub marker 必须存在(证明 notify 子进程命中本 stub)
        if not _stub_marker.exists():
            fails.append("case A4 stub 未被调用(打桩未生效: 可能命中真实 notify.py, L48)")

    # ── case A5(内审 F1 返修断言): warn 登记后次轮只出 info 同源条目 → 不发恢复邮件、key 保留 ──
    notify_calls: list[str] = []
    _orig_notify = _notify

    def _spy_notify(repo, subject, body, severe=False, dry_run=False):
        notify_calls.append(subject)
        return True

    globals()["_notify"] = _spy_notify
    try:
        with tempfile.TemporaryDirectory(prefix="gap_alert_f1_") as td:
            b5 = Path(td)
            sp5 = b5 / "data" / "alerts" / "data_gap_alert_state.json"
            sp5.parent.mkdir(parents=True, exist_ok=True)
            t0 = datetime(2026, 8, 26, 22, 35)
            t1 = datetime(2026, 8, 27, 22, 35)
            # 第 1 轮: warn 发送登记(+15 行增长达告警线)
            run_alerts(b5, [Finding("data_gap:t1", "warn", "T1 增长告警", "+15 行")],
                       dry_run=False, now=t0)
            assert any("数据缺口] T1 增长告警" in s for s in notify_calls), "第 1 轮应发 warn 邮件"
            # 第 2 轮(F1 场景): 增长回落到 +5 行 → info 同源条目; 断言不发恢复、state key 保留
            run_alerts(b5, [Finding("data_gap:t1", "info", "T1 低增观察(+5)", "低于告警线")],
                       dry_run=False, now=t1)
            recovered = [s for s in notify_calls if "[恢复]" in s]
            if recovered:
                fails.append(f"F1 断言失败: 低增 info 轮不应发恢复邮件, 实发 {recovered}")
            st5 = _load_json(sp5, {})
            if "data_gap:t1" not in st5:
                fails.append(f"F1 断言失败: info 活跃轮 state 主 key 应保留, 实得 {list(st5)}")
            if st5.get("data_gap:t1", {}).get("last_fired") != "2026-08-26":
                fails.append(f"F1 断言失败: last_fired 应保持首轮日期(不重发), 实得 {st5}")
            # 第 3 轮: findings 全空 → 问题真正消失, 此时应发恢复并清 key(反向对照)
            run_alerts(b5, [], dry_run=False, now=datetime(2026, 8, 28, 22, 35))
            if not any("[恢复]" in s for s in notify_calls):
                fails.append(f"F1 反向断言失败: 无任何同源信号后应发恢复邮件, calls={notify_calls}")
            st6 = _load_json(sp5, {})
            if "data_gap:t1" in st6:
                fails.append(f"F1 反向断言失败: 恢复后 state 应清空 t1, 实得 {list(st6)}")
    finally:
        globals()["_notify"] = _orig_notify

    # ── case A6(内审 F2 返修断言): 原子写——中途失败不留截断 json、tmp 不残留 ──
    with tempfile.TemporaryDirectory(prefix="gap_alert_f2_") as td:
        b6 = Path(td)
        sp6 = b6 / "data" / "alerts" / "data_gap_alert_state.json"
        good = {"k": {"last_fired": "2026-08-26"}}
        sp6.parent.mkdir(parents=True, exist_ok=True)
        sp6.write_text(json.dumps(good), encoding="utf-8")
        # 注入不可 JSON 序列化对象模拟「dumps 中途抛错/进程被杀在写 tmp 阶段」
        _save_state_atomic(sp6, {"bad": object()})
        try:
            after = json.loads(sp6.read_text(encoding="utf-8"))
            if after != good:
                fails.append(f"F2 断言失败: 写失败后原文件应原样保留, 实得 {after}")
        except Exception as e:
            fails.append(f"F2 断言失败: 写失败后原文件不可解析({e})")
        tmp_left = sp6.with_suffix(".json.tmp")
        if tmp_left.exists():
            fails.append("F2 断言失败: 失败后 .json.tmp 应清理不残留")
        # 成功路径: replace 后新内容可读 + 截断字符验证(文件末尾是完整 json 而非半行)
        ok_state = {"done": {"level": "warn"}}
        _save_state_atomic(sp6, ok_state)
        if _load_json(sp6, {}) != ok_state or tmp_left.exists():
            fails.append(f"F2 断言失败: 成功路径写入回读不一致(tmp残留={tmp_left.exists()})")

    # ── case D(2026-10-02 acc_nav 踩踏事故防再犯): 公募 fund_daily_nav 两检查器 two-way ──
    #    D1 正常态(acc_nav 有值充足)零命中 / D2 事故态(被清)accnav warn 命中
    #    D3 采集全 NULL(9-28/29/30 场景)allnull severe 命中 / D4 库缺失跳过零命中
    def _mk_fundnav(base: Path, rows: list[tuple]):
        (base / "data").mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(base / "data" / "public_fund.db")
        c.execute("DROP TABLE IF EXISTS fund_daily_nav")
        c.execute("""CREATE TABLE IF NOT EXISTS fund_daily_nav (
            date TEXT NOT NULL, fund_code TEXT NOT NULL, fund_name TEXT,
            unit_nav REAL, acc_nav REAL, prev_unit_nav REAL, nav_change_pct REAL,
            PRIMARY KEY (date, fund_code))""")
        c.executemany("INSERT OR REPLACE INTO fund_daily_nav"
                      "(date,fund_code,fund_name,unit_nav,acc_nav,prev_unit_nav,nav_change_pct)"
                      " VALUES (?,?,?,?,?,?,?)", rows)
        c.commit(); c.close()

    _today_d = datetime(2026, 10, 2, 22, 35)
    _win_start = (_today_d - timedelta(days=FUND_ACCNAV_30D)).strftime("%Y%m%d")
    with tempfile.TemporaryDirectory(prefix="gap_alert_nav_") as td:
        b7 = Path(td)
        _rows_n = ([("20260917", f"{i:06d}", f"f{i}", 1.1, 2.2, None, None) for i in range(20000)]
                   + [("20260923", f"{i:06d}", f"f{i}", 1.1, 2.2, None, None) for i in range(20000)]
                   + [("20260928", f"{i:06d}", f"f{i}", 1.0, None, None, None) for i in range(5000)])
        _mk_fundnav(b7, _rows_n)
        fA = check_fund_nav_accnav(b7, _today_d)
        if fA:
            fails.append(f"case D1 正常态 acc_nav 充足不应命中: {[(f.level, f.title) for f in fA]}")
        fB = check_fund_nav_allnull(b7, _today_d)
        if fB:
            fails.append(f"case D1 正常态 unit_nav 有值不应命中 allnull: {[(f.level, f.title) for f in fB]}")

        _rows_d = ([("20260917", f"{i:06d}", f"f{i}", 1.1, None, None, None) for i in range(123)]
                   + [("20260923", f"{i:06d}", f"f{i}", 1.1, None, None, None) for i in range(123)]
                   + [("20260928", f"{i:06d}", f"f{i}", 1.0, None, None, None) for i in range(5000)])
        _mk_fundnav(b7, _rows_d)
        fA2 = check_fund_nav_accnav(b7, _today_d)
        if not (fA2 and fA2[0].level == "warn" and "acc_nav 有值行数异常偏低" in fA2[0].title):
            fails.append(f"case D2 事故态(acc_nav 被清)应 accnav warn 命中, 实得 {[(f.level, f.title) for f in fA2]}")
        fB2 = check_fund_nav_allnull(b7, _today_d)
        if fB2:
            fails.append(f"case D2 unit_nav 有值不应命中 allnull: {[(f.level, f.title) for f in fB2]}")

        _rows_n3 = ([("20260917", f"{i:06d}", f"f{i}", 1.1, 2.2, None, None) for i in range(20000)]
                    + [("20260928", f"{i:06d}", f"f{i}", None, None, None, None) for i in range(5000)])
        _mk_fundnav(b7, _rows_n3)
        fB3 = check_fund_nav_allnull(b7, _today_d)
        if not (fB3 and fB3[0].level == "severe" and "采集全 NULL" in fB3[0].title):
            fails.append(f"case D3 全 NULL 态应 allnull severe 命中, 实得 {[(f.level, f.title) for f in fB3]}")
        fA3 = check_fund_nav_accnav(b7, _today_d)
        if fA3:
            fails.append(f"case D3 acc_nav 充足不应命中: {[(f.level, f.title) for f in fA3]}")

    with tempfile.TemporaryDirectory(prefix="gap_alert_nav_empty_") as td:
        b8 = Path(td)  # 不建库
        if check_fund_nav_accnav(b8, _today_d) or check_fund_nav_allnull(b8, _today_d):
            fails.append("case D4 库缺失两检查器应跳过零命中")

    # ── case E(#251 must-fix-2, 2026-10-12 独立审查): checker 13 前进式保鲜 two-way ──
    #    E1 lag=1(正常「T+1 入图」)零命中 / E2 lag=2(10-08 未发布形态)severe 命中
    #    E3 库缺失跳过 / E4 交易日历缺失跳过 / E5 mx 不在日历跳过(防自然日回退放大误报)
    #    日期取自**真实交易日历**(data/trade_dates.txt, git 跟踪): 实测 10-09→10-12 =1 交易日、
    #    10-08→10-12 =2 交易日(§18 L49: 判据数字来自真实日历, 非人工臆造)。
    #    行值取 test_251 的 2026-10-12 真实响应值(3 只基金); 本检查器只读 MAX(date), 行内容不参与判定。
    def _mk_cal(base: Path, dates: list[str]):
        (base / "data").mkdir(parents=True, exist_ok=True)
        (base / "data" / "trade_dates.txt").write_text("\n".join(dates) + "\n", encoding="utf-8")

    _cal_real = _load_trade_dates(Path(__file__).resolve().parents[1]) or _load_trade_dates(REPO)
    _cal_slice = [d for d in _cal_real if "20260901" <= d <= "20261020"]
    if not _cal_slice:  # 兜底: 真实日历不可得时用真实交易日锚点(10-09/10-12 均为真实交易日)
        _cal_slice = ["20260930", "20261008", "20261009", "20261012", "20261013"]
    _FRESH3 = [("026990", "国泰产业智选混合发起A", 0.8051, 0.8051),
               ("026991", "国泰产业智选混合发起C", 0.8043, 0.8043),
               ("161226", "国投瑞银白银期货(LOF)A", 1.6758, 1.6758)]
    _e_today = datetime(2026, 10, 12, 22, 35)   # 最近交易日 ref=20261012

    def _fresh_rows(d: str) -> list[tuple]:
        return [(d, c, n, u, a, None, None) for c, n, u, a in _FRESH3]

    with tempfile.TemporaryDirectory(prefix="gap_alert_navfresh_") as td:
        b9 = Path(td)
        _mk_cal(b9, _cal_slice)
        _mk_fundnav(b9, _fresh_rows("20261009"))     # mx=10-09, ref=10-12 → lag=1(正常 T+1 入图)
        fE1 = check_fund_nav_freshness(b9, _e_today)
        if fE1:
            fails.append(f"case E1 正常态 lag=1 不应命中 fresh: {[(f.level, f.title) for f in fE1]}")

        _mk_fundnav(b9, _fresh_rows("20261008"))     # mx=10-08, ref=10-12 → lag=2(10-08 未发布形态)
        fE2 = check_fund_nav_freshness(b9, _e_today)
        if not (fE2 and fE2[0].level == "severe" and "未更新" in fE2[0].title
                and fE2[0].key == FUND_NAV_FRESH_KEY):
            fails.append(f"case E2 lag=2 应 fresh severe 命中, 实得 {[(f.level, f.title) for f in fE2]}")

        # E2b: 同日 allnull 判定不误触(unit_nav 有值 → checker 12 不命中; 二者判别维度正交)
        if check_fund_nav_allnull(b9, _e_today):
            fails.append("case E2b unit_nav 有值不应命中 allnull(与 fresh 正交)")

        _mk_fundnav(b9, _fresh_rows("20261012"))     # mx=ref → lag=0
        if check_fund_nav_freshness(b9, _e_today):
            fails.append("case E3 lag=0(最新日已发布)不应命中 fresh")

        # E4: 交易日历缺失 → 跳过不误报(即使数据很旧)
        (b9 / "data" / "trade_dates.txt").unlink()
        _mk_fundnav(b9, _fresh_rows("20261008"))
        if check_fund_nav_freshness(b9, _e_today):
            fails.append("case E4 交易日历缺失应跳过零命中")

        # E5: mx 不在交易日历(20261011 非交易日) → 跳过, 防自然日回退放大误报
        _mk_cal(b9, _cal_slice)
        _mk_fundnav(b9, _fresh_rows("20261011"))
        if check_fund_nav_freshness(b9, _e_today):
            fails.append("case E5 mx 不在交易日历应跳过零命中")

        # E7/E8: 必须取「最大**已发布真实净值**日」而非「最大日期」(WHERE unit_nav IS NOT NULL 语义)
        #   E7 最新日(10-12)整批 unit_nav NULL + 10-09 有值 → mx=10-09, lag=1 → 零命中
        #   E8 最新日(10-12)整批 unit_nav NULL + 10-08 有值 → mx=10-08, lag=2 → severe
        #   (把 WHERE 改成 1=1 的变异会让 E8 漏判 ⇒ E8 是该语义的判别用例)
        _mk_fundnav(b9, [(("20261012"), c, n, None, None, None, None) for c, n, u, a in _FRESH3]
                    + _fresh_rows("20261009"))
        if check_fund_nav_freshness(b9, _e_today):
            fails.append("case E7 最新日全 NULL+前一日有值(lag=1)不应命中 fresh")
        _mk_fundnav(b9, [(("20261012"), c, n, None, None, None, None) for c, n, u, a in _FRESH3]
                    + _fresh_rows("20261008"))
        fE8 = check_fund_nav_freshness(b9, _e_today)
        if not (fE8 and fE8[0].level == "severe" and "20261008" in fE8[0].title):
            fails.append(f"case E8 取已发布净值日(lag=2)应 severe 命中, 实得 {[(f.level, f.title) for f in fE8]}")

    with tempfile.TemporaryDirectory(prefix="gap_alert_navfresh_empty_") as td:
        if check_fund_nav_freshness(Path(td), _e_today):   # 不建库
            fails.append("case E6 库缺失应跳过零命中")

    # ── case Q(checker 14, 2026-11-30 体检 c.md 优化1): 公募季报新鲜度 two-way ──
    #    Q1 应到 Q3 实际 Q2(2026-11-30 真实形态) → severe
    #    Q2 已到应到季末 → 零命中 / Q3 披露窗口未过(10-10) → 零命中
    #    Q4 表缺失 → warn(环境异常, 不误报成滞后) / Q5 滞后 <=15 交易日 → 仅 info
    #    日历取真实 data/trade_dates.txt(2026 全年), 不用人工臆造的交易日。
    def _mk_holding(base: Path, report_dates: list[str]):
        (base / "data").mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(base / "data" / "public_fund.db")
        c.execute("DROP TABLE IF EXISTS fund_holding_stock")
        c.execute("""CREATE TABLE IF NOT EXISTS fund_holding_stock (
            report_date TEXT NOT NULL, stock_code TEXT NOT NULL, stock_name TEXT,
            fund_count INTEGER, hold_share_total REAL, hold_value_total REAL,
            PRIMARY KEY (report_date, stock_code))""")
        c.executemany("INSERT OR REPLACE INTO fund_holding_stock VALUES (?,?,?,?,?,?)",
                      [(d, f"{i:06d}", f"s{i}", 1, 1.0, 1.0) for d in report_dates
                       for i in range(3)])
        c.commit()
        c.close()

    _cal_2026 = [d for d in _cal_real if "20260101" <= d <= "20261231"]
    if _cal_2026:
        with tempfile.TemporaryDirectory(prefix="gap_alert_holding_") as td:
            bq = Path(td)
            _mk_cal(bq, _cal_2026)
            _mk_holding(bq, ["20260630"])
            fQ1 = check_fund_holding_freshness(bq, datetime(2026, 11, 30, 22, 35))
            if not (fQ1 and fQ1[0].level == "severe" and fQ1[0].key == FUND_HOLD_KEY
                    and "20260630" in fQ1[0].title and "20260930" in fQ1[0].title):
                fails.append(f"case Q1 应到Q3实际Q2 应 severe 命中, 实得 {[(f.level, f.title) for f in fQ1]}")
            _mk_holding(bq, ["20260930"])
            fQ2 = check_fund_holding_freshness(bq, datetime(2026, 11, 30, 22, 35))
            if fQ2:
                fails.append(f"case Q2 已到应到季末不应命中: {[(f.level, f.title) for f in fQ2]}")
            _mk_holding(bq, ["20260630"])
            fQ3 = check_fund_holding_freshness(bq, datetime(2026, 10, 10, 22, 35))
            if fQ3:
                fails.append(f"case Q3 披露窗口未过(10-10)不应命中: {[(f.level, f.title) for f in fQ3]}")
            _mk_holding(bq, ["20260925"])
            fQ5 = check_fund_holding_freshness(bq, datetime(2026, 11, 30, 22, 35))
            if not (fQ5 and fQ5[0].level == "info"):
                fails.append(f"case Q5 滞后<=15 交易日应仅 info, 实得 {[(f.level, f.title) for f in fQ5]}")
        with tempfile.TemporaryDirectory(prefix="gap_alert_holding_notbl_") as td:
            bq2 = Path(td)
            _mk_cal(bq2, _cal_2026)
            (bq2 / "data").mkdir(parents=True, exist_ok=True)
            sqlite3.connect(bq2 / "data" / "public_fund.db").close()   # 有库无表
            fQ4 = check_fund_holding_freshness(bq2, datetime(2026, 11, 30, 22, 35))
            if not (fQ4 and fQ4[0].level == "warn"):
                fails.append(f"case Q4 表缺失应 warn(不误报 severe), 实得 {[(f.level, f.title) for f in fQ4]}")

    # ── case V/W/X(checker 20/21/22, 2026-12-24 业务数据巡逻 P0): three-way 自测 ──
    # 阈值锚点全部来自云上 30 交易日实测(2026-12-24 只读核验); 用固定 datetime, 不依赖真实钟
    # (L51: 禁时敏)。fixture 全在临时库/临时 JSON, 不碰生产。
    _tdays = ["20261208", "20261209", "20261210", "20261211", "20261214", "20261215",
              "20261216", "20261217", "20261218", "20261221", "20261222", "20261223", "20261224"]
    _T, _T1 = "20261224", "20261223"
    _now = datetime(2026, 12, 24, 22, 35)

    def _patrol_build(base_p: Path, trade_days, *, idx_stable, idx_ov, dm_stable,
                      dm_itturn, dm_float, sig, sc,
                      etf_rows, etf_nn, fund_rows, fund_nn, jf):
        # #450 分组计数 fixture: index/daily_metric 分别注入「稳定组 id」与「浮动组 id(真实常量)」,
        #   使被检的稳定组 distinct = stable 行数(浮动行被 where not in 排除),真实模拟分组判据。
        d = base_p / "data"
        s = base_p / "static-site" / "data"
        d.mkdir(parents=True, exist_ok=True)
        s.mkdir(parents=True, exist_ok=True)
        (d / "trade_dates.txt").write_text("\n".join(trade_days) + "\n", encoding="utf-8")
        c = sqlite3.connect(d / "sentiment.db")
        c.execute("CREATE TABLE index_daily(date TEXT, index_id TEXT, close REAL)")
        c.execute("CREATE TABLE daily_metric(date TEXT, metric_id TEXT, value REAL, source TEXT, updated_at TEXT)")
        c.execute("CREATE TABLE signal_daily(date TEXT, index_id TEXT, signal TEXT)")
        c.execute("CREATE TABLE score_daily(date TEXT, score_id TEXT, value REAL)")
        for dt, n in idx_stable.items():
            c.executemany("INSERT INTO index_daily VALUES(?,?,?)",
                          [(dt, f"i{i}", 1.0) for i in range(n)])
        for dt, n in idx_ov.items():
            for k in range(min(n, len(INDEX_OVERSEAS_IDS))):
                c.execute("INSERT INTO index_daily VALUES(?,?,?)", (dt, INDEX_OVERSEAS_IDS[k], 1.0))
        for dt, n in dm_stable.items():
            c.executemany("INSERT INTO daily_metric VALUES(?,?,?,?,?)",
                          [(dt, f"m_{i}", 1.0, "t", "t") for i in range(n)])
        for dt, n in dm_itturn.items():
            c.executemany("INSERT INTO daily_metric VALUES(?,?,?,?,?)",
                          [(dt, f"ind_turn_sw_{i}", 1.0, "t", "t") for i in range(n)])
        for dt, n in dm_float.items():
            for k in range(min(n, len(DAILY_METRIC_FLOATING_IDS))):
                c.execute("INSERT INTO daily_metric VALUES(?,?,?,?,?)",
                          (dt, DAILY_METRIC_FLOATING_IDS[k], 1.0, "t", "t"))
        for dt, n in sig.items():
            c.executemany("INSERT INTO signal_daily VALUES(?,?,?)", [(dt, f"c{i}", "buy_special") for i in range(n)])
        for dt, n in sc.items():
            c.executemany("INSERT INTO score_daily VALUES(?,?,?)", [(dt, f"s{i}", 1.0) for i in range(n)])
        c.commit(); c.close()
        ec = sqlite3.connect(d / "etf_national_team.db")
        ec.execute("CREATE TABLE etf_daily(date TEXT, etf_code TEXT, etf_name TEXT, accum_nav REAL)")
        for dt, n in etf_rows.items():
            nn = etf_nn.get(dt, 0)
            ec.executemany("INSERT INTO etf_daily VALUES(?,?,?,?)",
                           [(dt, f"c{i}", "n", (1.0 if i < nn else None)) for i in range(n)])
        ec.commit(); ec.close()
        fc = sqlite3.connect(d / "public_fund.db")
        fc.execute("CREATE TABLE fund_daily_nav(date TEXT, fund_code TEXT, fund_name TEXT, unit_nav REAL, "
                   "acc_nav REAL, prev_unit_nav REAL, nav_change_pct REAL)")
        for dt, n in fund_rows.items():
            nn = fund_nn.get(dt, 0)
            fc.executemany("INSERT INTO fund_daily_nav VALUES(?,?,?,?,?,?,?)",
                           [(dt, f"f{i}", "x", (1.0 if i < nn else None), None, None, None) for i in range(n)])
        fc.commit(); fc.close()
        for name, obj in jf.items():
            (s / name).write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    def _patrol_defaults():
        # 默认态 = 云上真实结构: index 稳定 148 + 海外 9 = 157;daily_metric 稳定 163 + ind_turn 31
        #   + 浮动 5 = 199。稳定组被检值 = 148 / (163+31=194),与实测一致。
        return dict(
            idx_stable={d: 148 for d in _tdays}, idx_ov={d: 9 for d in _tdays},
            dm_stable={d: 163 for d in _tdays}, dm_itturn={d: 31 for d in _tdays},
            dm_float={d: 5 for d in _tdays}, sig={d: 13 for d in _tdays},
            sc={d: 11 for d in _tdays}, etf_rows={d: 1665 for d in _tdays},
            etf_nn={d: 1660 for d in _tdays}, fund_rows={d: 26000 for d in _tdays[:-1]},
            fund_nn={d: 24500 for d in _tdays[:-1]},
            jf={"overview.json": {"date": _T, "scores": {f"s{i}": 1 for i in range(11)},
                                  "today": {"scores": {f"s{i}": 1 for i in range(11)}}, "signals_today": []},
                "board_etf_map.json": {"_meta": {"date": _T}},
                "industry-all-meta.json": {
                    "heatmap": [{"last_date": _T}],
                    "index_ids": [f"sw_{i:06d}" for i in range(IND_TURN_EXPECT)],
                    "concept_ids": [f"thsc_{i:06d}" for i in range(INDUSTRY_CONCEPT_FLOOR)],
                },
                "fund_score.json": {"date": _T},
                "nextday_plan.json": {"date": _T1},          # 22:35 在飞(gap1)应容忍
                "signal_kelly_day_snapshot.json": {"days": {_T1: {}}}})

    def _patrol_run(base_p, *, now=_now, which="all"):
        fs: list[Finding] = []
        if which in ("all", "vol"):
            fs += check_volume_floors(base_p, now)
        if which in ("all", "home"):
            fs += check_homepage_core(base_p, now)
        if which in ("all", "cross"):
            fs += check_cross_product_dates(base_p, now)
        return fs

    def _levels(fs):
        m: dict[str, set] = {}
        for f in fs:
            m.setdefault(f.key, set()).add(f.level)
        return m

    # case V1(正常): 三 checker 全零命中
    with tempfile.TemporaryDirectory(prefix="patrol_ok_") as td:
        b = Path(td); _patrol_build(b, _tdays, **_patrol_defaults())
        fV = _patrol_run(b)
        bad = [f for f in fV if SEV_ORDER.get(f.level, 0) >= 1]
        if bad:
            fails.append(f"case V1(巡逻正常态)不应命中 warn/severe: {[(f.key, f.level) for f in bad]}")

    # case V2(量级塌陷): 多表 severe + index 不误报
    with tempfile.TemporaryDirectory(prefix="patrol_collapse_") as td:
        b = Path(td)
        kw = _patrol_defaults()
        kw["etf_rows"][_T1] = 12; kw["etf_nn"][_T1] = 0
        kw["fund_rows"][_T1] = 1000; kw["fund_nn"][_T1] = 100
        kw["sig"][_T] = 0; kw["sc"][_T] = 5
        kw["dm_stable"][_T] = 100  # stable_n = 100 + ind_turn 31 = 131 < severe 保底 165
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="vol"))
        expectV2 = ["data_gap:volume_floor:etf_daily_rows", "data_gap:volume_floor:etf_daily_accum_nav",
                    "data_gap:volume_floor:signal_daily", "data_gap:volume_floor:score_daily",
                    "data_gap:volume_floor:daily_metric", "data_gap:volume_floor:fund_daily_nav_rows",
                    "data_gap:volume_floor:fund_daily_nav_unit_nav"]
        for k in expectV2:
            if "severe" not in lv.get(k, set()):
                fails.append(f"case V2(量级塌陷)期望 {k}=severe, 实得 {sorted(lv.get(k, set()))}")

    # ── #450 分组计数证据用例:index 稳定组(全量 − 海外 9)与 daily_metric 稳定组(全量 − 浮动 5)──
    # index 稳定组 med=148(默认) → warn=严格中位 148(缺 1 即报), sev=max(round(0.82×148)=121, 121)=121
    # daily_metric 稳定组 med=194(=163 m_* + 31 ind_turn) → warn=194, sev=max(round(0.82×194)=159,165)=165

    # case V2b(index 稳定组塌陷 → severe;在飞批缺)
    with tempfile.TemporaryDirectory(prefix="patrol_idx_sev_") as td:
        b = Path(td); kw = _patrol_defaults(); kw["idx_stable"][_T] = 100
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="vol"))
        if lv.get("data_gap:volume_floor:index_daily") != {"severe"}:
            fails.append(f"case V2b index 稳定组 100(<121)应 severe, 实得 {lv.get('data_gap:volume_floor:index_daily')}")

    # case V2b2(index 稳定组缺 1 项(147) → warn:分组后「缺 1 即报」核心证据)
    with tempfile.TemporaryDirectory(prefix="patrol_idx_warn2_") as td:
        b = Path(td); kw = _patrol_defaults(); kw["idx_stable"][_T] = 147
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="vol"))
        if lv.get("data_gap:volume_floor:index_daily") != {"warn"}:
            fails.append(f"case V2b2 index 稳定组 147(缺1)应仅 warn, 实得 {lv.get('data_gap:volume_floor:index_daily')}")

    # case V2i(index 海外浮动组逐档缺失 → 0:浮动组不层层报警;含全缺 _v=0)
    for _v in (9, 4, 1, 0):
        with tempfile.TemporaryDirectory(prefix="patrol_idx_edge_") as td:
            b = Path(td); kw = _patrol_defaults(); kw["idx_ov"][_T] = _v
            _patrol_build(b, _tdays, **kw)
            lv = _levels(_patrol_run(b, which="vol"))
            if lv.get("data_gap:volume_floor:index_daily"):
                fails.append(f"case V2i index 海外={_v}(稳定组 148 不变)不应告警, 实得 {lv.get('data_gap:volume_floor:index_daily')}")

    # case V2c(index MAX 未推进→severe;今日无任何 index 行)
    with tempfile.TemporaryDirectory(prefix="patrol_idx_stale_") as td:
        b = Path(td); kw = _patrol_defaults()
        kw["idx_stable"] = {d: 148 for d in _tdays[:-1]}
        kw["idx_ov"] = {d: 9 for d in _tdays[:-1]}
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="vol"))
        if "severe" not in lv.get("data_gap:volume_floor:index_daily", set()):
            fails.append(f"case V2c index 未推进应 severe, 实得 {lv.get('data_gap:volume_floor:index_daily')}")

    # case V2h(ind_turn 30/31:ind_turn 属稳定组 → 同时触发稳定组 warn(缺1即报)+ ind_turn 专项 warn)
    with tempfile.TemporaryDirectory(prefix="patrol_itturn_") as td:
        b = Path(td); kw = _patrol_defaults(); kw["dm_itturn"][_T] = 30
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="vol"))
        if lv.get("data_gap:volume_floor:ind_turn") != {"warn"}:
            fails.append(f"case V2h ind_turn 30/31 应 warn, 实得 {lv.get('data_gap:volume_floor:ind_turn')}")
        # 稳定组 stable_n=163+30=193 < 194 → 稳定组 warn 也响(设计:ind_turn⊂稳定组,缺项即报)
        if lv.get("data_gap:volume_floor:daily_metric") != {"warn"}:
            fails.append(f"case V2h ind_turn 缺1 应同时触发稳定组 warn, 实得 {lv.get('data_gap:volume_floor:daily_metric')}")

    # case V2j(index 精确边界:120<121 severe;121/122 warn;147 缺1 warn;148=med 0)
    for _n, _exp in ((120, {"severe"}), (121, {"warn"}), (122, {"warn"}),
                     (147, {"warn"}), (148, set())):
        with tempfile.TemporaryDirectory(prefix="patrol_idx_bound_") as td:
            b = Path(td); kw = _patrol_defaults(); kw["idx_stable"][_T] = _n
            _patrol_build(b, _tdays, **kw)
            got = _levels(_patrol_run(b, which="vol")).get("data_gap:volume_floor:index_daily", set())
            if got != _exp:
                fails.append(f"case V2j index 稳定组 {_n} 期望 {sorted(_exp) or '0'}, 实得 {sorted(got) or '0'}")

    # case V2k(index med=None:仅当日) → 退回绝对保底 warn=133/sev=121;100 severe,130 warn,140 0
    for _n, _exp in ((100, {"severe"}), (130, {"warn"}), (140, set())):
        with tempfile.TemporaryDirectory(prefix="patrol_idx_mednone_") as td:
            b = Path(td); kw = _patrol_defaults(); kw["idx_stable"] = {_T: _n}; kw["idx_ov"] = {_T: 9}
            _patrol_build(b, _tdays, **kw)
            got = _levels(_patrol_run(b, which="vol")).get("data_gap:volume_floor:index_daily", set())
            if got != _exp:
                fails.append(f"case V2k index med=None {_n} 期望 {sorted(_exp)}, 实得 {sorted(got) or '0'}")

    # case V2m(daily_metric 精确边界, stable_n=dm_stable+31:133→164 severe;134→165/162→193 warn;163→194 0)
    for _s, _exp in ((133, {"severe"}), (134, {"warn"}),
                     (162, {"warn"}),   # 缺 1 项核心证据
                     (163, set())):
        with tempfile.TemporaryDirectory(prefix="patrol_dm_bound_") as td:
            b = Path(td); kw = _patrol_defaults(); kw["dm_stable"][_T] = _s
            _patrol_build(b, _tdays, **kw)
            got = _levels(_patrol_run(b, which="vol")).get("data_gap:volume_floor:daily_metric", set())
            if got != _exp:
                fails.append(f"case V2m daily_metric dm_stable {_s}(稳定组{_s+31}) 期望 {sorted(_exp) or '0'}, 实得 {sorted(got) or '0'}")

    # case V2n(daily_metric med=None:仅当日) → 退回绝对保底 warn=175/sev=165;n+31=131 severe,171 warn,181 0
    for _s, _exp in ((100, {"severe"}), (140, {"warn"}), (150, set())):
        with tempfile.TemporaryDirectory(prefix="patrol_dm_mednone_") as td:
            b = Path(td); kw = _patrol_defaults()
            kw["dm_stable"] = {_T: _s}; kw["dm_itturn"] = {_T: 31}; kw["dm_float"] = {_T: 5}
            _patrol_build(b, _tdays, **kw)
            got = _levels(_patrol_run(b, which="vol")).get("data_gap:volume_floor:daily_metric", set())
            if got != _exp:
                fails.append(f"case V2n daily_metric med=None dm_stable {_s} 期望 {sorted(_exp)}, 实得 {sorted(got) or '0'}")

    # case V2o(daily_metric 浮动组逐档缺失 → 0:浮动组不报警只影响自己;含全缺 _v=0)
    for _v in (5, 2, 0):
        with tempfile.TemporaryDirectory(prefix="patrol_dm_float_") as td:
            b = Path(td); kw = _patrol_defaults(); kw["dm_float"][_T] = _v
            _patrol_build(b, _tdays, **kw)
            got = _levels(_patrol_run(b, which="vol")).get("data_gap:volume_floor:daily_metric", set())
            if got:
                fails.append(f"case V2o daily_metric 浮动={_v}(稳定组 194 不变)不应告警, 实得 {sorted(got)}")

    # case V2f(库不可判定→warn; 判不了≠健康, F2 审查建议: public_fund 独缺不再静默)
    with tempfile.TemporaryDirectory(prefix="patrol_unread_") as td:
        b = Path(td); _patrol_build(b, _tdays, **_patrol_defaults())
        (b / "data" / "public_fund.db").unlink()
        lv = _levels(_patrol_run(b, which="vol"))
        if lv.get("data_gap:volume_floor:unreadable:public_fund") != {"warn"}:
            fails.append(f"case V2f 公募库缺失应 unreadable warn, 实得 {lv.get('data_gap:volume_floor:unreadable:public_fund')}")
        if any(k.startswith("data_gap:volume_floor:fund_daily_nav") and "severe" in s for k, s in lv.items()):
            fails.append(f"case V2f 公募库缺失不应产生 fund 伪 severe: {[k for k in lv if k.startswith('data_gap:volume_floor:fund')]}")

    # case W(homepage 核心字段空→severe)
    with tempfile.TemporaryDirectory(prefix="patrol_home_") as td:
        b = Path(td); kw = _patrol_defaults()
        kw["jf"]["overview.json"] = {"date": _T1, "scores": {}, "today": {"scores": {}}, "signals_today": "x"}
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="home"))
        if "severe" not in lv.get("data_gap:homepage_core", set()):
            fails.append(f"case W 首页空应 severe, 实得 {lv.get('data_gap:homepage_core')}")

    # case X1(signal_daily 日期落后→cross severe)
    with tempfile.TemporaryDirectory(prefix="patrol_x1_") as td:
        b = Path(td); kw = _patrol_defaults(); kw["sig"] = {d: 13 for d in _tdays[:-1]}
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="cross"))
        if "severe" not in lv.get("data_gap:cross_date:signal_daily", set()):
            fails.append(f"case X1 signal_daily 落后应 cross severe, 实得 {lv.get('data_gap:cross_date:signal_daily')}")

    # case X2(nextday_plan 停更>1日→cross severe; 在飞窗口)
    with tempfile.TemporaryDirectory(prefix="patrol_x2_") as td:
        b = Path(td); kw = _patrol_defaults(); kw["jf"]["nextday_plan.json"] = {"date": "20261218"}
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="cross"))
        if "severe" not in lv.get("data_gap:cross_date:nextday_plan", set()):
            fails.append(f"case X2 nextday_plan 停更应 cross severe, 实得 {lv.get('data_gap:cross_date:nextday_plan')}")

    # case X3(kelly 快照停更>1日→cross severe)
    with tempfile.TemporaryDirectory(prefix="patrol_x3_") as td:
        b = Path(td); kw = _patrol_defaults()
        kw["jf"]["signal_kelly_day_snapshot.json"] = {"days": {"20261218": {}}}
        _patrol_build(b, _tdays, **kw)
        lv = _levels(_patrol_run(b, which="cross"))
        if "severe" not in lv.get("data_gap:cross_date:kelly_snapshot", set()):
            fails.append(f"case X3 kelly 快照停更应 cross severe, 实得 {lv.get('data_gap:cross_date:kelly_snapshot')}")

    # case X4(硬窗 23:00: nextday_plan 仍 T-1→severe; 22:35 同数据不报, 证明时点门控生效)
    with tempfile.TemporaryDirectory(prefix="patrol_x4_") as td:
        b = Path(td); _patrol_build(b, _tdays, **_patrol_defaults())
        lv_soft = _levels(_patrol_run(b, now=datetime(2026, 12, 24, 22, 35), which="cross"))
        if "data_gap:cross_date:nextday_plan" in lv_soft:
            fails.append("case X4 22:35 在飞窗口 nextday_plan=T-1 不应报")
        lv_hard = _levels(_patrol_run(b, now=datetime(2026, 12, 24, 23, 0), which="cross"))
        if "severe" not in lv_hard.get("data_gap:cross_date:nextday_plan", set()):
            fails.append(f"case X4 23:00 硬窗 nextday_plan=T-1 应 severe, 实得 {lv_hard.get('data_gap:cross_date:nextday_plan')}")

    # ── case Y/Z/D1(业务数据巡逻 P1, 2026-12-25): three-way 自测 ──
    # case Y1(行业数量不足 + 日期旧): checker 23 报数量 severe; last_date 旧由 checker 22 报,
    # 两条键各司其职, 不重复同一轴(E6)。
    with tempfile.TemporaryDirectory(prefix="patrol_ind_bad_") as td:
        b = Path(td); kw = _patrol_defaults()
        kw["jf"]["industry-all-meta.json"] = {
            "heatmap": [{"last_date": _T1}],
            "index_ids": [f"sw_{i}" for i in range(30)],
            "concept_ids": [f"c_{i}" for i in range(90)],
        }
        _patrol_build(b, _tdays, **kw)
        f_y1 = check_industry_meta_volume(b, _now) + check_cross_product_dates(b, _now)
        lv_y1 = _levels(f_y1)
        if "severe" not in lv_y1.get("data_gap:industry_meta_counts", set()):
            fails.append(f"case Y1 行业数量不足应 severe, 实得 {lv_y1.get('data_gap:industry_meta_counts')}")
        if "severe" not in lv_y1.get("data_gap:cross_date:industry_meta", set()):
            fails.append(f"case Y1 last_date 旧应由 checker 22 报, 实得 {lv_y1.get('data_gap:cross_date:industry_meta')}")
    # case Y2(行业正常): checker 23 零命中
    with tempfile.TemporaryDirectory(prefix="patrol_ind_ok_") as td:
        b = Path(td); _patrol_build(b, _tdays, **_patrol_defaults())
        if check_industry_meta_volume(b, _now):
            fails.append(f"case Y2 行业正常不应命中: "
                         f"{[(f.key, f.level) for f in check_industry_meta_volume(b, _now)]}")

    # case Z1(news_digest: 空数组/旧 date 即使 mtime 新也 warn; 正常 40 条零命中)
    def _news_case(obj):
        """独立临时目录建一套 fixture(避免重复 CREATE TABLE), 返回 check_mustreach_files 结果。"""
        with tempfile.TemporaryDirectory(prefix="patrol_news_") as td:
            b = Path(td); kw = _patrol_defaults()
            kw["jf"]["news_digest.json"] = obj
            _patrol_build(b, _tdays, **kw)
            pn = b / "static-site" / "data" / "news_digest.json"
            os.utime(pn, (_now.timestamp() - 3600, _now.timestamp() - 3600))  # mtime 新鲜
            return check_mustreach_files(b, _now)

    f_z1 = _news_case({"date": "2026-12-24", "news": []})
    if not any(f.key == "mustreach:news_digest" and f.level == "warn" for f in f_z1):
        fails.append(f"case Z1 news 空数组应 warn(即使 mtime 新鲜), 实得 "
                     f"{[(f.key, f.level, f.title) for f in f_z1]}")
    f_z1b = _news_case({"date": "2026-12-18", "news": [{"title": f"n{i}"} for i in range(40)]})
    if not any(f.key == "mustreach:news_digest" and "date=" in f.detail for f in f_z1b):
        fails.append(f"case Z1b news date 旧应 warn, 实得 {[(f.key, f.level) for f in f_z1b]}")
    if any(f.key == "mustreach:news_digest"
           for f in _news_case({"date": "2026-12-24", "news": [{"title": f"n{i}"} for i in range(40)]})):
        fails.append("case Z1c news 正常(40 条/mtime 1h)不应命中")

    # case Z2(daily_brief 正文空 → warn; 正常正文零命中; 日期旧仍走原 severe 路径)
    def _brief_case(obj):
        with tempfile.TemporaryDirectory(prefix="patrol_brief_") as td:
            b = Path(td); kw = _patrol_defaults()
            kw["jf"]["daily_brief.json"] = obj
            _patrol_build(b, _tdays, **kw)
            return check_mustreach_files(b, _now)

    f_z2 = _brief_case({"meta": {"date": _T}, "text": {}})
    if not any(f.key == "mustreach:daily_brief_content" and f.level == "warn" for f in f_z2):
        fails.append(f"case Z2 brief 空正文应 warn, 实得 {[(f.key, f.level, f.title) for f in f_z2]}")
    if any(f.key.startswith("mustreach:daily_brief") for f in _brief_case(
            {"meta": {"date": _T},
             "text": {"review": "x" * 100, "trend": "y" * 100,
                      "watch": "z" * 100, "risk": "w" * 100}})):
        fails.append("case Z2b brief 正文 400 字符不应命中")
    f_z2c = _brief_case({"meta": {"date": _T1},
                         "text": {"review": "x" * 100, "trend": "y" * 100,
                                  "watch": "z" * 100, "risk": "w" * 100}})
    if not any(f.key == "mustreach:daily_brief_content" and f.level == "warn" for f in f_z2c):
        fails.append(f"case Z2c brief date=T-1 应内容 warn, 实得 {[(f.key, f.level) for f in f_z2c]}")

    # case D1(读回判定纯函数: T-1 通过 / 落后 3 日 warn / 读不到 unobservable warn)
    with tempfile.TemporaryDirectory(prefix="patrol_d1_") as td:
        b = Path(td); _patrol_build(b, _tdays, **_patrol_defaults())
        ok = check_d1_sync_freshness(b, _now, fetch_meta=lambda _r: ({"score_date": _T1}, ""))
        if ok:
            fails.append(f"case D1a score_date=T-1 不应命中: {[(f.key, f.level) for f in ok]}")
        stale = check_d1_sync_freshness(b, _now, fetch_meta=lambda _r: ({"score_date": "20261218"}, ""))
        if not any(f.key == "data_gap:d1_sync:stale" and f.level == "warn" for f in stale):
            fails.append(f"case D1b score_date 落后 3 交易日应 warn, 实得 {[(f.key, f.level) for f in stale]}")
        un = check_d1_sync_freshness(b, _now, fetch_meta=lambda _r: (None, "凭据缺失"))
        if not any(f.key == "data_gap:d1_sync:unobservable" and f.level == "warn" for f in un):
            fails.append(f"case D1c 读不到应 unobservable warn, 实得 {[(f.key, f.level) for f in un]}")

    # case S1(fund_score 双前缀纯函数: 同日零命中 / 不同日 severe 且键稳定 / 读不到 unobservable warn)
    s_eq = check_fund_score_dual(
        Path("."), _now,
        fetch=lambda: ({"data": {"date": _T, "count": 100},
                        "canonical": {"date": _T, "count": 100}}, ""))
    if s_eq:
        fails.append(f"case S1a 两前缀同日不应命中: {[(f.key, f.level) for f in s_eq]}")
    s_bad = check_fund_score_dual(
        Path("."), _now,
        fetch=lambda: ({"data": {"date": "20260828", "count": 100},
                        "canonical": {"date": _T, "count": 100}}, ""))
    if not any(f.key == "data_gap:fund_score_dual" and f.level == "severe" for f in s_bad):
        fails.append(f"case S1b 兜底 0828≠规范 1224 应 severe, 实得 {[(f.key, f.level) for f in s_bad]}")
    if not any("20260828" in f.title and _T in f.title for f in s_bad):
        fails.append("case S1b severe 标题应含两前缀日期(便于人工定位)")
    s_un = check_fund_score_dual(Path("."), _now, fetch=lambda: (None, "data 拉取失败(超时)"))
    if not any(f.key == "data_gap:fund_score_dual:unobservable" and f.level == "warn" for f in s_un):
        fails.append(f"case S1c 读不到应 unobservable warn, 实得 {[(f.key, f.level) for f in s_un]}")
    s_nodate = check_fund_score_dual(
        Path("."), _now, fetch=lambda: ({"data": {}, "canonical": {"date": _T}}, ""))
    if not any(f.key == "data_gap:fund_score_dual:unobservable" for f in s_nodate):
        fails.append(f"case S1d 缺 date 应 unobservable, 实得 {[(f.key, f.level) for f in s_nodate]}")
    s_content = check_fund_score_dual(
        Path("."), _now,
        fetch=lambda: ({"data": {"date": _T, "count": 100, "data": [{}] * 100},
                        "canonical": {"date": _T, "count": 100, "data": [{}] * 99}}, ""))
    if not any(f.key == "data_gap:fund_score_dual" and f.level == "severe" for f in s_content):
        fails.append(f"case S1e 同日但条数不同应 severe, 实得 {[(f.key, f.level) for f in s_content]}")

    if fails:
        for x in fails:
            print(f"[self-test] FAIL: {x}")
        print(f"[self-test] 共 {len(fails)} 项失败")
        return 1
    print("[self-test] PASS: two-way 全过(case B 正常态零命中 / case A 必命中+级别正确"
          "+日志实锤入 detail / A2 有state降级warn / A3 accum 基线建档+低增静默+高增severe"
          " / A4 出口 dedup+恢复链路 / A5-F1 低增info不发恢复+真消失才恢复 / A6-F2 原子写失败保留旧文件"
          " / A7 新增缺价 diff: 首轮建档+无新增静默+非QDII回归warn+QDII时滞info"
          " / K 断档 trades只到9/3→kelly_coverage SEVERE+stale B1 SEVERE / K2 全入账零命中"
          " / K4 全缺次日价降warn / K5 盘中占位行不算真价→不判SEVERE / K6 盘后真断档仍SEVERE"
          " / B2 新格式(无 generated_at)+mtime 单源: 1h 不告警 / 120h→severe(#250②)"
          " / #125-A 无冻结键+当天有别的入账→WARN(同日期参照) / #125-C 有冻结键→WARN(回归)"
          " / #125-D 无冻结键+当天0入账→SEVERE(真故障判别)"
          " / C1 成功deploy锚点近不告警+距今>2天告警 / C2 尾部锚点在/不在 two-way"
          " / D1 公募正常态零命中 / D2 acc_nav 被清→accnav warn / D3 采集全NULL→allnull severe / D4 库缺失跳过"
          " / E1 fresh lag=1 零命中 / E2 fresh lag=2→severe / E2b 与 allnull 正交 / E3 lag=0 零命中"
          " / E4 日历缺失跳过 / E5 mx 不在日历跳过 / E6 库缺失跳过"
          " / E7 最新日全NULL+前一日有值(lag=1)零命中 / E8 取已发布净值日(lag=2)→severe"
          " / Q1 应到Q3实际Q2→季报severe / Q2 已到季末零命中 / Q3 披露窗口未过零命中"
          " / Q4 表缺失→warn / Q5 滞后<=15交易日仅info"
          " / V1 巡逻正常态零命中 / V2 量级塌陷多表severe / V2b index稳定组100→severe"
          " / V2b2 index稳定组147缺1→warn / V2i index海外浮动9/4/1/0全缺静默 / V2c index未推进severe"
          " / V2h ind_turn 30/31→ind_turn warn+稳定组 warn(缺1即报) / V2j index稳定组边界120severe·121/122/147warn·148零"
          " / V2k index med=None 100severe·130warn·140零"
          " / V2m daily_metric 稳定组边界133severe·134/162warn(缺1)·163零 / V2n daily_metric med=None 131severe·171warn·181零"
          " / V2o daily_metric 浮动5/2/0全缺静默"
          " / V2f 公募库缺失unreadable warn / W 首页核心空severe / X1 signal日期落后severe"
          " / X2 nextday_plan停更severe / X3 kelly快照停更severe / X4 22:35在飞不报 vs 23:00硬窗severe"
          " / P1-Y1 行业数量30/90→checker23 severe+日期旧由checker22报(不双报) / Y2 正常31/91零命中"
          " / Z1 news空数组/旧date(mtime新)warn+正常零命中 / Z2 brief正文空warn+400字符零命中"
          " / Z2c brief date=T-1(正文正常)内容warn"
          " / D1 score_date=T-1通过 / 落后3日warn / 读不到unobservable warn"
          " / S1 fund_score 双前缀同日零命中 / 0828≠1224 severe(标题带两日期)"
          " / 同日条数不同 severe / 读不到+缺date unobservable warn)")
    return 0


def main() -> int:
    global REPO
    ap = argparse.ArgumentParser(description="采集数据缺口/停更告警检测器")
    ap.add_argument("--repo", default="", help="仓根(缺省 REPO env 或 trade-data)")
    ap.add_argument("--dry-run", action="store_true", help="只打印 findings 不发送")
    ap.add_argument("--self-test", action="store_true", help="two-way 自测")
    ap.add_argument("--deploy-mode", action="store_true",
                    help="deploy 闸门: 只查占位残留混合行, 命中 exit 1 阻断上线")
    ap.add_argument("--now", default="", help="冻结运行时刻 YYYY-MM-DDTHH:MM(测试/补跑注入, 禁时敏 L51)")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if a.repo:
        REPO = Path(a.repo)
    if a.deploy_mode:
        return run_deploy_gate(REPO)
    now = None
    if a.now:
        now = datetime.strptime(a.now, "%Y-%m-%dT%H:%M")
    return run(REPO, dry_run=a.dry_run, now=now)


if __name__ == "__main__":
    sys.exit(main())
