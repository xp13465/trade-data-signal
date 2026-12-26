# 全平台「功能/数据巡逻验证」现状盘点与固定规则方案（2026-12-24）

- 角色：researcher（只读调研；云上只读，未改任何生产数据/配置）
- 数据基准：本仓 main（032218277）+ 云上权威树 `ubuntu@122.51.111.173:/home/ubuntu/code/trade-data`
- 调研时点：2026-12-24 21:00 CST（周四，交易日；最近完整交易日数据口径按各链 SLO 区分 T / T-1）
- 结论口径：每个判断带 `文件:行号`、命令输出或云上实测值；未验证项单列 §7。

## 0. 结论速览

**现状一句话**：固定规则检查“数量不少、但模型偏过程”——全仓 53 个 `scripts/check_*.py`、云上 61 个 `trade-*.timer`、115 个 trade unit；`schedule_monitor` 17 个任务漏跑/退出/耗时/产物时效，`check_data_gap_alerts` 18 个数据检查（含 14 个必达产品键），`check_data_integrity` 约 35 个 deploy 闸门，仿真链另有 8 个专用检查器。**但大多数规则盯的是“任务跑没跑 / 文件日期新不新 / 结构对不对”，不是“业务应产出 N，实际产出多少”**；12-23 仿真零成交正是后者。

**仿真交易这一条链，今天已经不是 12-23 的状态**：12-24 已合入 #420（业务结果对账，`commit 759c11cc0`）、#421（缺日 critical 直发，`2c3c1bf0b`）、#422（计划生成 fail-fast，`addcdbe1a`）、#423（连续空计划提醒/回填链标注，`40f43ac00`）、#424（检查器存活/不可判定/摘要积压，`6e79aa399`）、#427（卖出侧对账，`e28c30282`）。**同类“计划有 1 只 159059 → 定格 0 → 成交 0”现在会在 D 日 10:05 由 `check_sim_trade_result.py` 发 critical；卖出侧 15:05/23:00 分阶段判；4 个 sim stage timer 已进 timer 看门狗与 WATCHMAN_UNITS。**

**但全平台仍有一批同类盲区**：
- 5 个核心数据表没有“每日行数量级下限”：`etf_daily` / `index_daily` / `daily_metric` / `signal_daily` / `score_daily`；`date` 前进但只写少量行时，所有 `MAX(date)` 型检查都判健康（实测 12-24 20:50 `etf_daily` 当日仅 12 行，正常日 1641–1671 行）。
- 首页 `overview.json` 只校验 `date`，`scores` 空、`signals_today` 空可通过（`check_data_integrity.py:411-440`；缺失情绪卡直接跳过 `:469-473`；0 对 track_score 比对返回 OK `:2031/:2093`）。当前正常值是 11 张 score / 595 条 `signals_today`。
- 真实执行链 `nextday_exec.stage_summary` 对 `any_failed` 只写日志/熔断，不发 `day_unfilled`；12-23 的 159059 三行 `skipped` + 卖出 `failed` 是实测静默样本（`auto_trade_steps.json` 云上实读）。
- 3 个仿真检查器已实现但**没有生产挂点**：`check_sim_trade_retention`（头注自己写“建议并入 schedule_monitor 或 23:05 timer”）、`check_sim_trade_append_only`（只在 pytest 单测里被 import，没有 CI 步骤跑它扫生产脚本）、`check_sim_fill_feasibility`（只有注释/测试引用，export 链只跑 trigger consistency）。
- `fund_estimation_nav` 表 0 行、timer 每天 4 次 exit=0（上游天天基金实时估值 2026-09 已下线，代码注释 `app/collector/public_fund.py:1140-1146`），无任何告警；该产物前端未消费，属“应退役或一次性告知”的零输出任务。
- 行情域 31 行业/91 概念产物 `industry-all-meta.json` 有 `heatmap[].last_date`（实测 20261224）和 `index_ids=31 / concept_ids=91`，但没有任何新鲜度/数量检查；R2 三站一致性只比“三站是否一样”，三站一起旧不会报。

**量化口径**：8 个业务域全部至少有 1 条固定规则；但“业务结果型（期望→实际）”目前只有仿真链（#420/#427）做全，真实链缺；“每日量级下限”在 5 个核心表全缺；“用户可见内容非空”在首页/行业概念/新闻 3 处缺。详见 §2、§3。

## 1. 现状盘点（逐个核实，不凭记忆）

### 1.1 常驻/定时监控主链

| 检查器/链路 | 校验什么 | 异常是否外发 | 频率/时点 | 覆盖域 |
|---|---|---|---|---|
| `scripts/schedule_monitor.sh` | 17 个 TASKS 的漏跑/退出码/耗时/进行中卡死；unit 真值 47 个；产物时效（overview/R2）；飞书配置/hook/ws；主机磁盘/inode/内存/swap；S06/preupload/FOF/sim-days/sim-result/sim-plan-streak/fe-err 内嵌检查；恢复邮件 | 是（进程内 `alert_state` 去重 + notify；critical 直发） | 每 15min（:00/:15/:30/:45） | 全站过程层 |
| `scripts/check_failed_units.py` | 云上 failed unit + 巡检者自身存活 + D1 同步失败状态（连续≥2 次） | 是（`--severe`，集合变化立即报、同集合 7 天内转摘要） | `trade-cloud-unit-patrol.timer` 08:27；`schedule_monitor` 尾每 15min 调 | 全站 unit 层 |
| `scripts/cloud_unit_patrol.sh` | unit 漂移、R2 锁梯度、注册表漂移 | 是（`--severe`，独立键 6h） | 08:27 | 部署/unit |
| `scripts/check_monitor_heartbeat.py` | `schedule_monitor` 心跳 >30min 陈旧/缺失 | 是（severe，共享状态坏则直发） | `trade-check-monitor-heartbeat.timer` 每 15min | 元监控 |
| `scripts/ops_monitor.py` | unit 状态、schedule_stats 派生退出、资产元数据、备份文件存在性、资源 | 采集后由云端 ops 接收；**明确声明“不是业务健康保证、不扫 DB 内容”**（`ops_monitor.py:96-100` limitations） | `trade-ops-monitor.timer` 每 5min | 运维控制面，**非业务数据** |

### 1.2 数据缺口/必达清单

`scripts/check_data_gap_alerts.py`（`trade-check-data-gap.timer` 交易日 22:35）`run()` 注册 **18 个检查函数**（`check_data_gap_alerts.py:2451-2495`）：

| # | 检查函数/键 | 校验什么 | 典型阈值/判据 |
|---|---|---|---|
| 1 | `check_north` / `north_hole/north_stale` | 北向 a_fund_north 停更/深缺口 | 落后 >14 自然日 severe；洞 >15 天 |
| 2 | `check_etf_accum_nav` | etf_daily.accum_nav 窗口外 NULL（date<=today-6） | 超基线增长告警（`ACC_NAV_MAX_AGE`） |
| 3 | `check_accum_nav_new_gap` | 累计净值当日新增缺价（历史回归/当日新缺/QDII 时滞） | 新缺 warn/info |
| 4 | `check_nav_placeholder_residue` | 净值占位残留混合行 | severe，deploy 闸门也复用 |
| 5 | `check_width` | 宽度族 8 个全量指标 + 3 个新指标停更/断档/源对照 | 落后 >5 自然日 WARN、>30 天 SEVERE |
| 6 | `check_kelly_coverage` | signal_daily 最近 5 交易日 buy 系信号 vs signal_kelly_trades 1:1 覆盖 | 落后≥2 交易日 severe；=1 warn |
| 7 | `check_kelly_stale` | trades 最新 signal_date / mtime / 与 accum_nav 对齐 | B1/B3 severe（有应入账信号时）；B2 >48h severe |
| 8 | `check_kelly_backtest_fail` | 最近 deploy 日志成功行/新鲜度 | >2 天 WARN；尾部无退出码 0 WARN |
| 9 | `check_fund_freshness` | a_fund_main / a_fund_margin 落后最近交易日 | ≥2 交易日 WARN、≥5 SEVERE |
| 10 | `check_fund_nav_accnav` | 近 30 天 acc_nav 有值行数 | <10000 行（正常 ~88696） |
| 11 | `check_fund_nav_allnull` | 最近 7 天单日 unit_nav 全 NULL | 早于今日 severe；今日发布窗口内 info |
| 12 | `check_fund_nav_freshness` | 最大已发布真实净值日落后最近交易日 | ≥2 交易日 SEVERE |
| 13 | `check_fund_holding_freshness` | 公募季报/重仓股报告期滞后 | >15 交易日 SEVERE |
| 14 | `check_ind_turn_freshness` | 31 行业换手率 ind_turn_* 日期同步/覆盖 | 落后 >2 交易日 WARN；零行 SEVERE；<31 行业 WARN |
| 15 | `check_mustreach_deliveries` | A1-A5 通知类必达（主速递/补充速递/每日速递/brief_push/信号邮件） | 台账 subject 行；severe N=1（A5 warn） |
| 16 | `check_mustreach_files` | B1-B4 前端产物（summary_history / daily_brief / news_digest mtime / lab mtime） | B1/B2 severe N=1；B3/B4 warn |
| 17 | `check_mustreach_db` | C1-C5 美股指数/美债、外盘期货、黄金原油、龙虎榜、两融 MAX(date) | 落后最近交易日 ≥2 交易日 severe |
| 18 | `check_trade_calendar_horizon` | 交易日历未来余量 | <30 交易日 warn；<10 severe |

告警语义：`run_alerts()`（`check_data_gap_alerts.py:2397-2448`）对每个 key **每自然日只发一次**，severe 走 `--severe` 直发，warn 走普通通道；同一 key 本轮不再出现则发恢复并清 key。**这意味着新增规则只要复用该函数，就自动获得“每日一条 + 恢复”的确定性去重，不需要新建 unit。**

### 1.3 deploy/merge 闸门

`scripts/check_data_integrity.py` 约 **35 个检查项**（`check_data_integrity.py:2384-2451`），在 deploy 17:50 链（以及 main-merge）跑：

- 结构/存在：`board_etf_map` 空数组占比（≥80% FAIL / ≥30% WARN）、`board_etf_map_fresh`（>1 交易日 FAIL）、`overview` date、`sentiment_card_date`、`boot` 日期一致、`intraday_fresh`（amount_forecast >5 万亿 FAIL）、`alert/notifications/schedule_stats`、`fund_score`（date 滞后>7 天 FAIL；count 低于下限 1800 FAIL 告警级（#437a 2026-12-25 补数量下限））、`ad_line`、`a_stock`、`etf_index_map`、`export_manifest`（全量导出产物非空）、`public_fund_report_period`（8 个公募 JSON 报告期一致）、`nextday_plan`（空计划合法；非空结构/seq 链 1/2/3/5；**#431 过期组豁免**：卖出窗口 D+10 已过的组生成器不再回填 seq2/3/5，`_nextday_steps_chain_error` 对 `_nextday_day_expired` 为真的执行日豁免，未到期组仍强判；日历不可用保守不豁免；**#436（2026-12-25 已收口）**：seq 链改按 **(date, etf_code) 组**校验（与生成器 date|etf 组口径一致，同日多 ETF 一组缺 seq 不再被另一组补集掩盖），过期组逐组豁免逻辑不变）、`signal_kelly_day_snapshot`（days 非空、字段齐全）、`s06_state_snapshot`、`changelog_current_version`。
- 跨产物一致性：`track_score_map_vs_index`（全量两两）、`track_score_overview_vs_map`、`accum_nav_map_fresh/price_sane/split_consistency`、`etf_since_return`（非 null 占比 <90% FAIL）、`signal_accum_nav_lag`（信号日领先 nav >1 交易日 FAIL）、`fapi_mutex`（双源 close 差异 >0.5% FAIL）。
- 公募净值：`check_fund_nav` 校验 256 桶结构、桶内 code 总数>0、覆盖率（deploy 模式 <98% FAIL）、抽样 DB 逐位一致、DB 当日全 NULL 第三口径。
- 版本/治理：`check_version_consistency`、`check_version_progress`、`check_task_state`、`check_universe_alignment`、`check_fade_keys_alignment`、`check_overfit_split_parity`、`check_data_gap_alerts.py --deploy-mode`（占位残留阻断）。

**分级**：`ALERT_ONLY_CHECKS`（`check_data_integrity.py:236-287`）里的上游产物缺失/滞后只发告警不阻断（alert、notifications、schedule_stats、nextday_plan、signal_kelly_day_snapshot、fund_score、a_stock、board_etf_map_fresh、etf_since_return 等）；其余默认阻断。

### 1.4 仿真交易专用检查器（8 个）

| 检查器 | 校验什么 | 告警/档位 | 生产挂载 | 实测状态（12-24） |
|---|---|---|---|---|
| `check_sim_trade_days.py` | 4 stage 是否有 `trigger_run`（**只判跑没跑**） | signal/buy_fill 缺日 critical 直发；sell_order/settle warning；rc=2 unobservable critical | `schedule_monitor` 尾每 15min | `SIM_DAYS_OK window=... runs_total=94` |
| `check_sim_trade_result.py` | 期望买入（auto_trade_steps/nextday_plan）→ signal → fill 逐标的对账；卖出侧到期→成交→结算分类 | critical `sim_result_{signal,fill,sell_missing,sell_stuck}`，6h/标的 | `schedule_monitor` 尾每 15min（10:05/15:05 后判） | `SIM_RESULT_OK date=20261224 expected=0 ...` |
| `check_sim_trade_fills.py` | 新成交 rowid 水位，有新成交逐笔通知；无新成交 exit 0 | `sim_fill_notify|fill_id` critical 30 天 | `trade-sim-fill-watch.timer` 每 15min | 设计上零成交静默；**已由 result 检查器补位** |
| `check_sim_plan_streak.py` | 连续 N 日“有买入信号但计划为空” | notice，链长≥3，6h | `schedule_monitor` 尾每 15min | 计划未生成时 SKIP |
| `check_sim_trade_trigger_consistency.py` | DB↔JSONL↔成交双向一致 | 无外发；FAIL 阻断 export | `simtrade_export_publish.sh:39` | PASS |
| `check_sim_fill_feasibility.py` | 已落账成交价是否在 bar 区间/时点语义 | 只读对账；FAIL/WARN | **无生产挂点**（只有测试/注释引用） | 手工跑 21 笔：FAIL=0 WARN=7 |
| `check_sim_trade_append_only.py` | 源码禁 UPDATE/DELETE/REPLACE + 临时库结构/触发器实测 | 退出码 | **无生产/ CI 步骤**（pytest 只 import 模块，不跑 `main()` 扫生产脚本） | 未自动执行 |
| `check_sim_trade_retention.py` | R2 备份存在性/JSONL 月份连续/台账行数单调 | 退出码；头注明写“本脚本不发通知，建议并入 schedule_monitor 或 23:05 timer”（`:28-29`） | **无生产挂点** | `--skip-r2` 输出 `SIM_RETENTION_UNKNOWN` |

### 1.5 其他关键固定规则

- `check_r2_consistency.py`：9 个产物三站（R2 直链 / CF r2-proxy / 主站同源）两两指纹互比；空指纹=problem（`:463-489`）；`trade-r2-consistency.timer` 每日 23:20；12-23 实测 `9/9 PASS`。
- `check_exec_timers_fresh.py`：11 个执行器 timer 到点未触发/被停/时钟异常；09:58/15:15/23:15；12-24 实测 11/11 HEALTHY。4 个 sim stage timer 已纳入（`DEFAULT_TIMERS`）。
- `check_s06_freshness.py` + `check_s06_state.py`：S06 快照覆盖期末尾 vs 最近已入库交易日；`schedule_monitor` 尾每 15min + `s06_snapshot.sh` 20:35 链内机检。12-24 实测 `S06_FRESH_OK coverage_end=20261224`。
- `check_preupload_backup.py`：R2 pre-upload 对象数 vs 通道日志；`schedule_monitor` 尾每 15min；12-24 实测 `copied=4037 failed=0 landed=1889`。
- `check_fof_backfill.py`：FOF 回补覆盖率/滞后；12-24 实测 `500/500 complete`。
- `check_sentiment_r2_upload.py`：盘中链尾 sentiment R2 连续上传失败 → severe；`intraday_snapshot.sh:263-272`。
- `backup_db.sh` + `verify_backup.sh`：4 个 DB（sentiment/etf_national_team/stock_daily/sim_trade）每日 21:00 热备 + R2 日/周/月 + 恢复演练；public_fund 大库单独周频/月频备份（`upload_r2.py:381-388`）。备份失败告警、连续 2 轮升级 critical。
- `r2_capacity_guard.py`：R2 免费额度，08:07/20:55，warn/crit + 6h/24h 去重。
- `exec_alerts.py` + `nextday_reconcile.py`：真实执行链 6 类事件（order_failed/tail_failed/breaker/insufficient_funds/reconcile_mismatch/price_unavailable）；23:05 对账 mismatch。
- `check_signals.py` / `check_nt_signals.py` / `brief_push_wrapper.sh` / `run_daily_brief.sh`：业务通知本身，不是健康检查。
- deploy/merge 静态机检：`check_version_*`、`check_task_state`、`check_ledger`、`check_gate_registry`、`check_unit_registry_drift`、`check_doc_staleness`、`check_r2_channel_coverage`（CI 经 pytest 包装）、`check_requirements_imports`、`check_repo_paths_ratchet`、`check_sim_trade_append_only`（未见 CI 步骤）。

## 2. 业务域矩阵（关键产物 / 应有量级与时点 / 现有检查 / 缺口）

> 量级来源：云上只读实测“最近 30 个交易日”（`data/trade_dates.txt` 过滤交易日），命令见 §7。时点来源：`docs/deploy/systemd-units-20260912.md` + 云上 `systemctl list-timers` 实读。

### ① 行情 / 指数 / 行业 / 概念 / ETF

| 项 | 实测应有量级/时点 | 现有检查 | 缺口 |
|---|---|---|---|
| `index_daily` | 每日 154–158 个不同 index_id；T 日 21:00 回补后完整（12-23=157；12-24 20:59=127 在飞） | `mustreach_db` 只覆盖美股指数；`check_data_integrity` 结构/新鲜度；`check_r2_consistency` | **无每日 distinct 数量下限**：只写 127/50 也过 `MAX(date)` |
| `etf_daily` | 完整日 1641–1671 行；T 日 12–12 条为 intraday-close 的 12 只汪汪队，完整 T 日数据在 T+1 20:07 才齐（12-24 20:50 仅 12 行，12-23=1671） | `check_data_gap` accum_nav 窗口外 NULL；`check_data_integrity` etf_index_map/etf_since_return/accum_nav 系列 | **无每日行数下限**；当日 12 行不会触发任何告警；`accum_nav` 全量非空行也无下限 |
| `daily_metric` | 交易日 199 个 metric_id（12-24 20:59 仅 158，21:10 turnover 后 199）；`ind_turn_*` 31 个 | `check_width`（8+3 个指标）、`check_ind_turn_freshness`（31 行业） | **全表 199 个 metric 无总量下限**；非宽度/非换手/非资金面的阻断无检查 |
| `board_etf_map` | 全指数条目；`_meta.date=20261224`；空数组 <30% | deploy `check_board_etf_map` + `check_board_etf_map_fresh`（>1 交易日 FAIL） | 覆盖较好；无“每个 broad 指数至少 N 只 ETF”下限 |
| `industry-all-meta.json` / `industry-all-concepts.json` | `index_ids=31`、`concept_ids=91`、`heatmap[].last_date=20261224` | 仅 `check_r2_consistency`（三站是否一致）+ `export_manifest`（存在且非空） | **无新鲜度/数量检查**：三站一起旧、或只剩 10 个行业，都不会报 |
| `board_daily` 表 | 0 行 | 无 | 不是生产产物（表空）；不作为缺口 |

### ② 公募 / 场外基金（nav + 估算）

| 项 | 实测应有量级/时点 | 现有检查 | 缺口 |
|---|---|---|---|
| `fund_daily_nav` | 每日 24,762–26,468 行；unit_nav 非空 23,810–25,946 行；T-1 17:00 前入库（12-23 26442/24162） | `check_fund_nav_accnav/allnull/freshness`；deploy `check_fund_nav` 覆盖率 <98% FAIL；`mustreach` 不含（已有覆盖） | **无每日行数下限**：只写 1000 行但 unit_nav 有值可过 freshness/allnull |
| `fund_score.json` | 2000 只，date=20261224（staticdata 近 12 次提交 12-01..12-24 实测全部 count=2000） | deploy `check_fund_score`（date 滞后>7 天 FAIL；count < `FUND_SCORE_MIN_COUNT`=1800 或非正整数 FAIL，alert-only） | ~~count≤0 只 WARN~~ **已补（#437a 2026-12-25）**：数量下限 1800 告警；仍无每日独立检查（deploy 链双次覆盖） |
| `fund_estimation_nav` | **0 行**（上游天天基金实时估值 2026-09 下线，`public_fund.py:1140-1146`） | 无（timer 每天 4 次 exit=0；表空无告警） | **零输出任务**；前端未消费，建议退役或一次性 notice |
| `fund_holding_stock` | 季报；Q3 应到 20260930 | `check_fund_holding_freshness`（>15 交易日 SEVERE） | 覆盖较好 |
| `fund_index_daily` | 指数日表 | deploy `check_fund_index_daily`（alert-only） | 滞后只告警不阻断；可接受 |

### ③ 信号 / 评分 / 凯利 / AI 推荐 / 首页

| 项 | 实测应有量级/时点 | 现有检查 | 缺口 |
|---|---|---|---|
| `signal_daily` | 每日 5–104 行（中位 13.5）；buy 系 0–100（最近 30 日中 3 天为 0，属正常） | `check_kelly_coverage/stale`；deploy `check_signal_accum_nav_lag`（无 buy 信号→OK，`check_data_integrity.py:1035-1039`） | **无“T 日行数≥3”下限**；只算 1 行也过日期/覆盖检查 |
| `score_daily` | 每日 11 行（最近 10 日全 11） | 无直接检查；仅 deploy track_score 跨产物一致性（两边一起旧也一致） | **无每日行数/新鲜度检查** |
| `signal_kelly_trades.json` | 最新 signal_date；12-24 20:50 = 20261222（当日检查已报 severe） | `check_kelly_stale/coverage`（工作正常） | 覆盖较好；仍无“信号行数量级” |
| `signal_kelly_day_snapshot.json` | days=89，latest=20261223（22:30 后应到 20261224） | deploy `check_signal_kelly_day_snapshot` 只校验 days 非空/字段，**不校验 latest 日** | **无 latest==T 检查**；结构合法但停更可过 |
| `overview.json` | 11 个 score、595 条 signals_today、date=20261224 | deploy `check_overview` 只校验 date；`check_sentiment_card_date` 缺卡跳过；`check_etf_since_return` total=0 → WARN；`track_score_overview_vs_map` 0 对 → OK | **scores/signals 空可通过**（`check_data_integrity.py:411-440/469-473/957-958/2031/2093`） |
| s06 快照 | coverage_end=20261224 | `check_s06_freshness` + `check_s06_state` | 覆盖较好 |
| AI 推荐/首页可买 vs 仿真 | 计划→定格→成交 | `check_sim_trade_result`（仿真）；`check_sim_plan_streak`（连续空计划 notice） | 真实链无“当日未成交”对账（见 ⑤） |

### ④ 仿真交易

| 项 | 现有检查 | 缺口 |
|---|---|---|
| 4 stage 是否跑 | `check_sim_trade_days`（signal/buy_fill critical，sell/settle warning；rc=2 critical） | 覆盖完整 |
| 计划→定格→成交（买/卖） | `check_sim_trade_result`（10:05/15:05/23:00 分阶段，critical，6h/标的） | 覆盖完整（12-23 事故模式已闭） |
| 成交逐笔通知 | `check_sim_trade_fills`（15min，零成交静默） | 已由 result 检查器补位；零成交本身不再等于健康（expected>0 时） |
| timer 停/删 | `check_exec_timers_fresh`（4 sim stage）+ `WATCHMAN_UNITS`（4 stage + sim-fill-watch + exec-timer-watch） | 覆盖完整（15min 内 critical） |
| 账本完整性 | `check_sim_trade_trigger_consistency`（export 闸门）、`check_sim_fill_feasibility`（无挂点）、`check_sim_trade_append_only`（无挂点） | **2 个无生产挂点；feasibility 只能手跑** |
| 备份/留存 | `check_sim_trade_retention`（无挂点；头注自己承认） | **未自动执行** |
| 连续空计划 | `check_sim_plan_streak`（notice，链长≥3） | 单日空计划不告警（设计内，空计划可合法） |

### ⑤ 真实链（nextday_exec / 对账 / 卖出提醒）

| 项 | 实测/现状 | 现有检查 | 缺口 |
|---|---|---|---|
| timer 触发 | 5 个 exec timer + sell_due + sim reconcile；12-24 11/11 HEALTHY | `check_exec_timers_fresh` | 覆盖较好 |
| 事件级失败 | order_failed/tail_failed/breaker/insufficient_funds/reconcile_mismatch/price_unavailable | `exec_alerts`（critical，24h/事件+标的） | 覆盖事件级 |
| 对账 | 23:05 `nextday_reconcile`；mismatch 12 类 | `reconcile_mismatch` 告警 | 覆盖对账 |
| **当日业务结果** | 12-23 `auto_trade_steps`：159059 seq1/2/3 `skipped`（假涨停价 1.125）、seq5 `failed`（position_insufficient）；12-17 513650 seq1/2/3 仍 `pending` | **无**：`nextday_exec.py:1246-1273` `any_failed` 只 log + 熔断 | **无 `day_unfilled`/零成交告警**；真实链和仿真链各跑各的 |
| 当日全部 skipped/挂单未成交 | — | 无 | 同上；限价未成交可在正文标原因（避免把市场行为当故障） |

### ⑥ 部署 / 静态站 / R2 / D1

| 项 | 现有检查 | 缺口 |
|---|---|---|
| deploy 产物结构/一致性 | `check_data_integrity` 约 35 项；deploy 退出码 + alert-only 告警 | 覆盖较强；但只在 deploy 17:50 跑，不覆盖 17:50 后生成的产物 |
| 三站一致性 | `check_r2_consistency` 9 个产物，23:20，12-23 9/9 PASS | **只 9 个产物**；公募/行业/新闻/lab/simtrade 等不在三站比对 |
| R2 通道/容量/预上传 | `check_r2_channel_coverage`（CI 静态）、`r2_capacity_guard`、`check_preupload_backup`、`check_sentiment_r2_upload` | 覆盖较好；preupload `runs=0` 判 NO_RUN 不告警 |
| D1 同步 | `sync_fund_score_to_d1.sh` 本地 rows 为空 → `_fail`；导入后 count 对账；`check_failed_units` 消费连续失败状态 | 覆盖较强；缺“D1 读回 sync_meta.score_date 新鲜度”的独立检查 |
| 版本/前端 | `check_version_consistency`、`check_version_progress`、build_min/bump、deploy 后哈希核对 | 覆盖较强 |

### ⑦ 备份

| 项 | 现有检查 | 缺口 |
|---|---|---|
| 4 个 DB 日热备 + R2 日/周/月 | `backup_db.sh` 失败告警；连续 2 轮 critical；`verify_backup.sh` 恢复演练（integrity/count/新鲜度/HEAD 对账） | 覆盖较强 |
| public_fund 大库 | `upload_r2.py` 日/周/月分层；verify_backup 周日演练 | 覆盖较强 |
| sim_trade 备份/留存 | `check_sim_trade_retention` | **未挂生产**（仅人工/测试） |
| pre-upload 覆盖前备份 | `check_preupload_backup` 15min | `runs=0 → NO_RUN rc0`（`check_preupload_backup.py:406-408`）是零值/空跑盲区 |

### ⑧ 新闻 / 简报 / 通知

| 项 | 现有检查 | 缺口 |
|---|---|---|
| 主速递/补充速递/每日速递/brief_push/信号邮件 | `check_mustreach_deliveries`（A1-A5，台账 subject 行，severe N=1；A5 warn） | 覆盖较好 |
| daily_brief.json / summary_history | `check_mustreach_files` B1/B2（date，severe N=1） | 只校验日期，不校验正文/条目数 |
| news_digest.json | B3：工作日 mtime >6h → warn（`check_data_gap_alerts.py:2098-2126`） | **只看 mtime**：写入空 news 数组、或 date 旧但 mtime 被 touch，均判健康；当前 33 条 |
| lab 数据 | B4：交易日 19:00 后 mtime → warn | 只看 mtime；可接受（低档） |
| 通知送达 | 台账行存在 + notify 回执 | 无法校验用户实际阅读；属已知边界 |

## 3. 零值盲区专项（“值变 0/空但 exit 0 就算健康”）

> 口径：`0`/空数组/空对象/无记录被当作“正常/跳过/不判定”，且没有另一条规则用“应有量”兜底。按影响从高到低。

| # | 位置（文件:行号） | 零值/空值行为 | 影响 | 是否已有补位 |
|---|---|---|---|---|
| Z1 | `scripts/check_data_integrity.py:411-440` | `overview.json` 只校验 date；scores/signals 空不报 | 首页空但 deploy 可过 | 无 |
| Z2 | `check_data_integrity.py:469-473` | 情绪卡缺失直接 `continue`，9 张卡全缺也 OK | 首页 9 卡空 | 无 |
| Z3 | `check_data_integrity.py:957-958` | `signals_today` 无 ETF 条目 → WARN（不阻断） | 首页信号区空 | 无 |
| Z4 | `check_data_integrity.py:2031/2093` | track_score 比对 0 对 → `_ok`（“全量一致(0 对)”） | 两边都空=一致 | 无 |
| Z5 | `check_data_integrity.py:687-693` | `fund_score count<=0` / `count<1800` → FAIL（alert-only，非阻断） | 场外评分空/塌陷 | **已补（#437a 2026-12-25）**：数量下限 1800 |
| Z6 | `check_data_integrity.py:727-735` | `a-stock-1y.metrics.a_amount.data` 空 → 跳过日期检查并 OK | A股概览空段 | 无 |
| Z7 | `check_data_integrity.py:547-554` | `amount_forecast=None` 且 `is_closed=True` → OK | 盘后正常，但“假 closed”可掩盖空值 | 低风险 |
| Z8 | `check_data_integrity.py:1035-1039` | `signal_daily` 无 buy 系信号 → OK（无法校验滞后） | 信号全无/算挂可过 | 部分（kelly_stale 有 buy 时才判） |
| Z9 | `check_data_gap_alerts.py:1508-1510` | 无 buy 系信号序列 → WARN“覆盖检查不适用” | 信号断供时覆盖检查不判 | 无 |
| Z10 | `check_data_gap_alerts.py:1663/1691` | `no_expected_buys` → B1/B3 不升 SEVERE | 信号源停更可能只 WARN | 部分（nav 前进时 B3 可 WARN） |
| Z11 | `check_data_gap_alerts.py:2098-2126` | news 只看 mtime；空 news/旧 date 不报 | 新闻空 | 无 |
| Z12 | `check_sim_trade_fills.py:335-337` | 无新成交 → exit 0 零输出 | 零成交静默 | **已补位**：`check_sim_trade_result` 在 expected>0 时 critical |
| Z13 | `check_sim_trade_days.py`（只看 `trigger_run` 存在） | `signals=0/orders=0/fills=0` 也 OK | 计划有买入但零成交 | **已补位**：`check_sim_trade_result` |
| Z14 | `nextday_exec.py:1246-1273` | `any_failed=True` 只 log + 熔断，不发 `day_unfilled` | 真实链当日零成交/全部 skipped | **无** |
| Z15 | `app/collector/public_fund.py:1140-1146` + `trade-public-fund-estimation.timer` | 上游下线返回 0 行，timer exit 0 | `fund_estimation_nav` 0 行已 3 个月 | **无**（前端未消费，建议退役） |
| Z16 | `check_preupload_backup.py:406-408` | `runs=0` → `NO_RUN` rc0“不判定” | 备份护栏整段没跑可静默 | 无（但备份链另有告警，低优先级） |
| Z17 | `check_sim_trade_retention.py`（无挂点） | 根本没有执行 | 留存/备份不可见 | 无 |
| Z18 | `check_sim_trade_append_only.py`（无挂点） | 静态扫描不执行 | 账本可能被 UPDATE/DELETE | 无 |
| Z19 | `check_sim_fill_feasibility.py`（无挂点） | 只能人工跑 | 成交价可行性不自动守 | 无 |

**未纳入本表的“看起来像零值、实际有兜底”**：
- `check_r2_consistency` 空指纹会记 problem（`:463-489`），不是盲区。
- `check_data_gap.check_ind_turn_freshness` 零行 SEVERE（`:849`），不是盲区。
- `check_data_gap.check_fund_nav_allnull` 全 NULL 有 severe（今日窗口内 info 是设计内），不是盲区。
- `check_s06_freshness` / `check_fof_backfill` / `check_preupload_backup` 的“无法判定”有独立 critical/警告分支（#424 后 sim 两个 checker 也提级）。

## 4. 方案：固定规则、纯确定性、非 AI 的“业务数据巡逻”

### 4.0 设计原则

1. **四问不变量**（每条业务链按此拆）：① 到点没到点（timer/trigger）② 应产出 N 实际多少（量级/期望→实际）③ 关键字段非空吗（内容完整性）④ 跨产物一致吗（日期/ID/关系）。
2. **只复用既有挂载**：优先扩展 `check_data_gap_alerts.py`（22:35 `trade-check-data-gap.timer`）与 `schedule_monitor.sh`（15min）；不新建 systemd unit（L55 四副本成本）。
3. **业务停顿用 critical 直发**：warning 默认并入 23:25 摘要，最坏 24h（`notify.py:1016/4244-4348`）；`check_data_gap.run_alerts` 的 severe 走 `--severe` 直发、每日一键 + 恢复。
4. **阈值必须来自实测分布**：用最近 30 个交易日实测 min/median 定下限；表级 SLO 不同（ETF 完整 T 日数据 T+1 20:07 才齐，不能按 T 日 max(date) 判）。
5. **零值/不可判定 ≠ 健康**：所有新规则对“读不到/空结果”走“不可判定→告警”，不静默跳过。

### 4.1 P0 规则表（先覆盖用户最痛：业务停顿 / 零值）

#### P0-1 市场数据每日量级下限（checker 20，`check_data_gap_alerts.py`）

- **判据**：交易日 22:35，按表检查“最近一个应完整交易日 D*”的计数下限；同时检查关键非空列下限。
- **阈值（30 交易日实测 + 表级 SLO）**：

| 表/字段 | 实测分布（最近 30 交易日） | D*（22:35 应完整日） | 建议下限 |
|---|---|---|---|
| `etf_daily` 行数 | min 1641 / median 1662 / max 1671（12-24 当日仅 12 行是 T 日 intraday 12 只，完整 T 日在 T+1 20:07） | T-1 | `>= max(1500, 0.90 × 近20日完整日中位数)` |
| `etf_daily.accum_nav` 非空行数 | 完整日 1662–1670（12-23=1662） | T-1 | `>= max(1500, 0.90 × 20日中位数)` |
| `index_daily` distinct index_id | min 154 / median 157 / max 158（12-24 20:59=127 在飞） | T（21:00 回补后） | `>= max(150, 0.90 × 20日中位数)` |
| `daily_metric` distinct metric_id | 交易日 199（12-24 20:59=158 在飞；21:10 turnover 后 199） | T（22:15 后） | `>= 190` |
| `ind_turn_*` distinct metric_id | 31（精确） | T | `== 31`；0 行 SEVERE（已有 `check_ind_turn_freshness`，可合并） |
| `signal_daily` 行数 | min 5 / median 13.5 / max 104 | T | `>= 3`；0 行 SEVERE，1–2 行 WARN |
| `score_daily` 行数 | 最近 10 日稳定 11 | T | `>= 9` |
| `fund_daily_nav` 行数 / unit_nav 非空 | min 24762 / median 25821；非空 min 23810 / median 24731 | T-1（16:20/17:00 后） | 行数 `>= max(24000, 0.90 × 20日中位数)`；非空 `>= max(23000, 0.90 × 20日中位数)` |

- **告警级别/去重**：`etf_daily` / `index_daily` / `daily_metric` / `signal_daily` / `score_daily` / `fund_daily_nav` 缺失 → **severe**（直发）；`index_daily` 22:35 缺但 02:00 还有回补槽 → 先 **warn**，次日 22:35 仍缺升 severe；每 key `data_gap:volume_floor:{table}|{D*}`，`run_alerts` 每日一发 + 恢复。
- **误报风险**：① 在飞（用 D* 表级 SLO 和 22:35 截止，避免拿 T 日半成品）；② 品种池收缩（用 20 日中位数 + 绝对 floor，季度 review）；③ 节假日（`.sh` 交易日闸门已跳过）；④ ETF 完整日 T+1 语义（固定 D*=T-1，不按 max(date)）。
- **实现落点**：`check_data_gap_alerts.py` 新增 `check_volume_floors`（checker 20），注册进 `run()`（`:2451-2495`）；复用 22:35 timer，不新建 unit。证据用例：fixture 造 T-1 行数 12 → severe；1660 → 0 finding。
- **后续修正（2026-12-26 #443，活判据回填到 `docs/ops/alert-checker-registry-20261015.md` §2.8）**：`index_daily` 下限贴边误报调优——上方表格 `>= max(150, 0.90 × 中位)` 与本节末尾「阈值按 12-23 完整日 157 设计」为设计当时值，实测 12-25 22:35=149（海外圣诞休市结构性）后改为三档：MAX 未推进→severe；<0.82×med20（≈129）→severe 疑似塌陷；<max(140,0.9×med20)（≈141）→warn 回补未完成。原文数字保留作历史对照，以 registry §2.8 为准。
- **后续修正（2026-12-26 #450，活判据回填到 registry §2.8）**：`index_daily`/`daily_metric` 由「全量 distinct 单/分层 floor」升级为「**稳定组 = 全量 − 写死浮动组**」分组计数,消除「稳定组缺 1~20 项静默」——稳定组 warn 收紧到严格中位线(缺 1 项即报),severe 保留 0.82×med + 绝对保底,MAX 未推进仍 severe;index 浮动集=海外 9 只、daily_metric 浮动集=5 项。上方表格的「>=190 / >=max(150,...)」为设计当时值,以 registry §2.8 为准(实测稳定组 index 148、daily_metric 194)。

#### P0-2 首页核心字段非空（checker 21，同文件）

- **判据**：交易日 22:35，`overview.json` 必须 `date == 最后完整交易日`，`len(scores) >= 9`（`EMOTION_SCORE_IDS` 9 张核心情绪卡，`check_data_integrity.py:458-467`），`today.scores` 同样 ≥9；`signals_today` 必须是 list（允许 0 条买信号——实测最近 30 日有 3 天 buy=0，属正常）。当前正常值：11 张 score / 595 条 `signals_today`（12-24 20:50 实测）。
- **告警级别/去重**：severe；key `data_gap:homepage_core|{date}`，每日一发 + 恢复。
- **误报风险**：schema 变化/新增卡；用 `EMOTION_SCORE_IDS` 动态长度，不写死 11；不要求 `signals_today>0`。
- **实现落点**：`check_data_gap_alerts.py` 新增 `check_homepage_core`（checker 21）；复用 22:35。

#### P0-3 跨产物日期一致（checker 22，同文件）

- **判据**：交易日 22:35，以下应全部等于最后完整交易日 T：
  - `overview.date`
  - `max(signal_daily.date)`
  - `max(score_daily.date)`
  - `board_etf_map._meta.date`（缺失回退 mtime）
  - `industry-all-meta.json.heatmap[].last_date` 的最大值（当前 20261224）
  - `fund_score.json.date`
  - `nextday_plan.date`（22:30 后；若仍 T-1 且 mtime >22:30，标“在飞”不报，22:50 后仍 T-1 报）
  - `signal_kelly_day_snapshot.days` 包含 T（22:30 后）
- **实测锚点**：12-24 20:50 `overview.date=20261224`、`signal_daily.max=20261224`、`score_daily.max=20261224`、`board_map._meta.date=20261224`、`industry meta last_date=20261224`、`fund_score.date=20261224`；`signal_kelly_day_snapshot.latest=20261223`（22:30 前，属在飞）。
- **告警级别/去重**：severe；key `data_gap:cross_date|{date}|{product}`，每日一发 + 恢复。
- **误报风险**：nextday_plan 22:30 在飞；`board_etf_map` 在 17:50/20:25 两批生成；用 22:35 + “在飞容忍”避免；节假日跳过。
- **实现落点**：`check_data_gap_alerts.py` 新增 `check_cross_product_dates`（checker 22）；复用 22:35。

#### P0-4 真实执行链“当日结果”对账（新 checker，挂 schedule_monitor 尾）

- **判据**：交易日 D 15:05 后，读 `static-site/data/auto_trade_steps.json`：
  - 对 `date==D, action=="buy"` 的每个 etf_code，取 seq1/2/3 的 status：
    - 全部 `skipped/failed/rejected` 且无 `filled/tailback/submitted/partial_filled` → `exec_day_zero_fill|D|code` **critical**；
    - 有 `submitted/partial_filled`（限价在途/部分成交）→ `exec_day_unfilled|D|code` **warning**（正文带 note，区分市场原因）；
    - 有 `filled/tailback` → 健康。
  - 对 `action=="sell"` 且 `sell_date==D` 的行：`failed/skipped` 且无卖出成交 → `exec_sell_unfilled|D|code` **critical**。
- **实测依据**：12-23 159059：seq1/2/3 `skipped`（note=“涨停开盘 1.125(涨停价 1.084),买入无法成交”，实为 MockBroker 假价，`#417` 已修根因），seq5 `failed`（position_insufficient）；`nextday_exec.py:1246-1273` 只 `any_failed=True` + 熔断，不告警。
- **告警级别/去重**：critical 直发；key `exec_day_{kind}|{date}|{code}`，6h/24h；同一标的只报一次；恢复不要求（当日事件，次日重新评估）。
- **误报风险**：限价未成交是市场行为 → 只有“全 skipped/failed 且无任何委托在途”才 critical；部分成交/在途只 warning；`AUTO_EXEC enabled=false`（当前云上 `data/auto_exec.json` 为 true、executor=sim）时降 notice，避免干跑噪声。
- **实现落点**：新增 `scripts/check_exec_day_result.py`，由 `schedule_monitor.sh` 尾部调用（每 15min，脚本内 15:05 门控；不新建 unit）。也可在 `nextday_exec.stage_summary` 内直接 `_alert("day_unfilled")`，但优先新 checker，避免改真实执行器。

#### P0-5 补齐 3 个已实现但未挂载的仿真检查器

- **P0-5a `check_sim_trade_retention.py`**：头注“本脚本不发通知；建议并入 schedule_monitor 或独立 23:05 timer”（`:28-29`）。**落点**：`schedule_monitor.sh` 尾部、21:30 后每轮调用（脚本内 once-daily 门控/状态），rc=1 → critical（`sim_retention_fail`，24h）；rc=2 → unobservable critical（不把“读不到 R2/DB”当健康）。
- **P0-5b `check_sim_trade_append_only.py`**：**落点**：`.github/workflows/ci.yml` Job1 新增 `python3 scripts/check_sim_trade_append_only.py`（扫生产脚本源码 + 临时库实测）；不建 runtime unit。
- **P0-5c `check_sim_fill_feasibility.py`**：**落点**：`scripts/simtrade_export_publish.sh` 在 trigger consistency 之前调用（`:39` 前）；FAIL → 不发 export + critical；历史 same_source WARN 保留不阻断（脚本已区分）。
- **误报风险**：retention rc=2 可能因 R2 临时不可达；用稳定键 + 每日一次，不刷屏；append-only 只扫 `sim_trade_*.py`，不误伤其他脚本；feasibility 历史 WARN 不阻断。

### 4.2 P1 规则（其余域）

1. **P1-1 行业/概念新鲜度+数量**：`industry-all-meta.json.heatmap[].last_date == T`、`index_ids==31`、`concept_ids>=91`；mtime 只作辅助，不单独作判据；severe，key `data_gap:industry_meta|{date}`；复用 22:35。实测当前 31/91、last_date=20261224。
2. **P1-2 公募内容下限**：~~`fund_score.count>=1000`~~ **已实施（#437a 2026-12-25，阈值实测后定为 1800 = 0.9×近 30 日中位 2000，见 `check_data_integrity.py:FUND_SCORE_MIN_COUNT`）**；`fund_daily_nav` 行数/非空下限并入 P0-1（#434 已含 checker20）；`fund_estimation_nav`：连续 3 个交易日 0 行 → 一次性 notice“上游已下线，建议停用 timer/表”，不每日报；或在用户确认后直接退役（**#437b 待用户拍板，不在 #437a 范围**）。
3. **P1-3 信号/快照新鲜度**：`signal_kelly_day_snapshot.days` 必须包含 T（22:30 后）；`signal_daily`/`score_daily` 行数下限（已含 P0-1）；`signal_daily.max(date)==T`；severe/warn 分层。
4. **P1-4 新闻/简报内容下限**：`news_digest.date==T` 且 `len(news)>=5`（当前 33）；`daily_brief.meta.date==T` 且 `len(text)>=200`；`summary_history.items[0].date==T`（B1 已有）；warn（非资金类）。
5. **P1-5 preupload NO_RUN 可见化**：在 21:30 后若 `runs==0` 且当日有 upload 活动 → warn；无 upload 则 NO_RUN 合法，需用“通道日志有上传”做前置，避免误报。
6. **P1-6 检查器注册↔挂载静态对账**：CI 新增“每个已登记 checker 必须在 `run()`/schedule_monitor/CI 有挂点”的静态测试（类似 `check_gate_registry`），防“实现了没接线”复发（本次 3 个 sim checker 就是实例）。
7. **P1-7 D1 读回新鲜度**：`sync_fund_score_to_d1.sh` 已写 `sync_meta(score_date, rows, synced_at)`；新增只读检查（D1 `/api` 或 wrangler SELECT）断言 `score_date >= T-1` 且 `rows` 与本地一致；失败 → warning（D1 是用户可见筛选器，非资金链）。
8. **P1-8 告警业务语义**：`check_failed_units` 对 `trade-sim-trade@signal/buy_fill/sell_order/settle` 失败时，正文追加“影响：明日计划 N 只未定格 → 09:50 预计零成交”（从 `nextday_plan.json` 读 N）；与监控类 unit 失败分主题，防 chronic noise 淹掉交易故障（RCA P2-1）。

### 4.3 分批实施顺序

| 批次 | 内容 | 预计改动 | 验收 |
|---|---|---|---|
| 批0（已完成 12-24） | #420 结果对账 / #421 缺日 critical / #422 计划 fail-fast / #423 连续空计划+回填标注 / #424 存活+摘要积压 / #427 卖出侧 | 已合 main | 现有测试 + 云上 12-24 实跑 |
| 批1（P0-1/2/3） | 量级下限 + 首页字段 + 跨产物日期，全部进 `check_data_gap_alerts.py`（checker 20-22） | 1 个 py + tests；无新 unit | 22:35 dry-run 零误报；fixture 正反例；历史 12-23 回放 |
| 批2（P0-4） | 真实链当日结果 checker，挂 `schedule_monitor` 尾 | 1 个 py + schedule_monitor 调用 + tests | 12-23 回放 critical 含 159059；正常 filled 日零告警 |
| 批3（P0-5） | sim retention/append-only/feasibility 接线 | schedule_monitor + CI + export 脚本 | retention 三态用例；append-only CI 红；feasibility FAIL 阻断 export |
| 批4（P1） | 行业/公募/信号/新闻内容下限、preupload NO_RUN、D1 读回、注册对账 | 分散小改 | 每项 fixture + 云上 dry-run |

### 4.4 证据用例（事先写定，可独立复现）

- **E1（P0-1）**：fixture `etf_daily` T-1 12 行 → `check_volume_floors` 返回 severe，标题含 `etf_daily` 与 `12`；T-1 1660 行 → 0 finding。`index_daily` 127 → severe/warn（按 SLO）；157 → 0。
- **E2（P0-2）**：`overview.scores={}` / `today.scores={}` → severe；11 张 → 0。`signals_today=[]` 不触发（buy=0 合法）。
- **E3（P0-3）**：`overview.date=20261224`、`signal_daily.max=20261223` → severe；全部 20261224 → 0；`signal_kelly_day_snapshot.latest=20261223` 在 22:30 前不报、22:50 后报。
- **E4（P0-4）**：用 12-23 真实 `auto_trade_steps` 片段（159059 三 skipped + 卖出 failed）→ critical `exec_day_zero_fill|20261223|159059`；正常 `filled` 日 → 0；仅 `submitted`（限价在途）→ warning。
- **E5（P0-5）**：`check_sim_trade_retention --dump` 三态；CI 在 `scripts/sim_trade_*.py` 注入 UPDATE → append-only 红；`simtrade_export_publish.sh` 前注入可行性 FAIL → export 不执行。
- **E6（P1-1）**：`industry-all-meta` last_date=20261223、index_ids=30 → 两条 finding；31/91/20261224 → 0。
- **E7（P1-4）**：`news_digest.news=[]` → warn；33 条 → 0。

## 5. 已验证方法 / 数据源 / 命令

### 5.1 本仓实读

- `scripts/check_*.py` 全 53 个首行说明 + 关键实现：`check_data_gap_alerts.py`（18 检查/`run_alerts`）、`check_data_integrity.py`（35 检查/分级）、`schedule_monitor.sh`（17 TASKS + 嵌入检查/心跳/单位挂死）、`check_failed_units.py`、`check_r2_consistency.py`、`check_s06_freshness.py`、`check_s06_state.py`、`check_exec_timers_fresh.py`、`check_monitor_heartbeat.py`、8 个 sim checker、`nextday_exec.py`、`nextday_reconcile.py`、`notify.py`、`alert_denoise_rules.py`、`public_fund.py`、`upload_r2.py`、`backup_db.sh`、`verify_backup.sh`。
- 文档：`docs/ops/alert-gap-rca-20261223.md`、`docs/ops/mustreach-watchdog-design-20261220.md`、`docs/ops/alert-checker-registry-20261015.md`、`docs/deploy/systemd-units-20260912.md`。

### 5.2 云上只读实测命令（可复现，均无 -v）

```bash
# timer/unit 清单
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
  'systemctl list-timers --all --no-pager | head -100'

# 最近 30 交易日量级（示例：etf/index/signal/fund）
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
  'cd /home/ubuntu/code/trade-data && .venv/bin/python - <<PY
import sqlite3
c=sqlite3.connect("file:data/etf_national_team.db?mode=ro",uri=True)
print(c.execute("select date,count(*) from etf_daily where date<=\"20261223\" group by date order by date desc limit 30").fetchall())
...
PY'

# 12-23 真实链零成交证据
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
  'cd /home/ubuntu/code/trade-data && .venv/bin/python - <<PY
import json
d=json.load(open("static-site/data/auto_trade_steps.json"))
print([s for s in d["steps"] if s.get("date")=="20261223"])
PY'

# 当前数据缺口 dry-run（零副作用）
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
  'cd /home/ubuntu/code/trade-data && .venv/bin/python scripts/check_data_gap_alerts.py --repo /home/ubuntu/code/trade-data --dry-run'
```

### 5.3 实测快照（12-24 20:50–21:00）

- `check_data_gap --dry-run`：4 条发现（severe=2：`kelly_stale` 交易记录落后；warn=1；info=1）。说明数据级检查在实时工作，不是“全都绿”。
- `schedule_monitor` 20:45：`OK 所有任务按计划执行，无漏跑，无退出失败; 覆盖 47/47`。
- `check_exec_timers_fresh`：11/11 HEALTHY。
- `check_sim_trade_days`：`SIM_DAYS_OK runs_total=94`；`check_sim_trade_result`：`SIM_RESULT_OK expected=0`（12-23 计划空，12-24 无买入，合法）。
- `check_sim_fill_feasibility`：21 笔，FAIL=0 WARN=7（历史 same_source，按设计不阻断）。
- `check_sim_trade_trigger_consistency`：PASS。
- `check_r2_consistency` 12-23：9/9 PASS。
- `check_data_gap` 12-23 22:35：2 条 info（ETF 净值时滞），0 severe。
- `fund_estimation_nav`：0 行；timer 12-24 14:30 exit 0；日志明确“数据源下线”。
- `industry-all-meta`：`index_ids=31 / concept_ids=91 / last_date=20261224`。
- `auto_trade_steps`：12-23 159059 seq1/2/3 skipped、seq5 failed；12-17 513650 seq1/2/3 pending。

## 6. 未验证 / 诚实标注

1. `etf_daily` “完整 T 日数据 T+1 20:07 才齐”是从 12-24 20:50 当日 12 行 + 20:07 日志“1683 只完成/入库 8341 行”推断的**时序事实**；未逐日核对每个交易日的写入时刻。P0-1 已按 T-1 设计规避；若实际是 T 日 21:30 后补齐，可把 D* 收紧到 T。
2. `index_daily` 12-24 20:59 127 个在飞，未等到 21:27 回补完成后再实测；阈值按 12-23 完整日 157 设计。
3. `fund_estimation_nav` 是否应直接退役需用户拍板（前端未见消费；代码注释说上游 2026-09 下线）；本报告只给“退役 or 一次性 notice”两个完整方案，不擅自删 timer/表（§25）。
4. D1 `sync_meta` 读回未做实际网络验证；P1-7 标“未验证”，需实施时先跑一次只读 `SELECT`。
5. 用户是否打开/阅读了历史告警邮件无法验证；本报告只证明“告警是否发出/入摘要”。
6. `check_data_gap --dry-run` 的 2 条 severe 是 20:50 时点快照（`kelly_stale`），不代表 22:35 终态；用于证明检查器在工作，不作为“当前全站不健康”的结论。

## 7. 复现与验收口径

- 本报告所有新增规则均为纯 SQL/JSON/HTTP 读，不调用 AI/LLM，不写业务数据。
- 每个 P0 规则的验收必须含：① fixture 正例/反例；② 历史事故回放（12-23 sim、12-23 real chain、12-24 etf 12 行）；③ 云上 dry-run 零误报；④ 四元组登记（tier/dedup/域/首报）进 `docs/ops/alert-checker-registry-20261015.md`。
- 建议在 `docs/ops/machine-check-registry.md` 登记新增 checker 的机检用例名，避免“实现了没接线”再次发生。
