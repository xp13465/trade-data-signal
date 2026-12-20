# 任务 #407「每日必达清单看门狗」盘点全集与方案设计(2026-12-20)

- 角色:researcher(只读调研,零改动,产出方案不实施)
- 用户拍板终极版口径:**核对「每个交易日必须产出的最终产物在不在」,不看过程退出码**
- 数据基准:云上权威树(ubuntu@122.51.111.173 的 /home/ubuntu/code/trade-data、/home/ubuntu/code/trade-data-signal)+ 本仓 main(72d97122f);调研时点 2026-12-20(周日),最近交易日 = 2026-12-18(周五)
- 背景:情绪速递邮件断发 14 个交易日(12-01~12-18,import 断链)期间零告警(docs/ops/summary-email-import-fix-20261220.md);两个洞:O1 告警黑洞(同键持续事件被 alert_state.json 抑制,"发过一次就闭嘴")、O2 兜底静默(速递崩溃被 update_all.sh if/else 吞成主链 rc=0)

## 0. 结论速览

- **盘点**:每个交易日/固定频率必达的最终产物共 **23 项**,分三层——Tier A 通知类 5 项(判据=云上 alert_ledger.jsonl 出现匹配 subject 行)、Tier B 前端数据产物 7 项(判据=文件日期字段/mtime)、Tier C 采集 DB 族 6 项(判据=daily_metric/index_daily MAX(date))+ 5 项已有检查器覆盖不新增(§2 全表)
- **重叠分析**:事故本体(主速递)在现有四类通道全是盲区;**产物级(而非漏跑级)检查全站为零**——这是 14 天零告警的结构性根因;差集 = 12 项新增(§3)
- **方案**:新增 `check_mustreach_*` 检查函数族**注册进 check_data_gap_alerts.py run()**(复用 22:35 trade-check-data-gap timer,不建新 unit);判据走三层观测源(台账/文件日期字段/DB MAX);每产品按「deadline 已过的最近交易日 D*」断言,零在飞误报;通知类/内链产物 N=1 severe,外部披露类 N=2 severe;告警键 `mustreach:{product}` 每交易日重估带连续缺失天数,经 run_alerts 每日一发+恢复通知语义(**与 O1 黑洞正相反**),绝不传 notify.py --dedup-key、绝不走 alert_state.json 抑制通道
- **回放用例**:用 12-01~12-18 真实断档台账喂检查器,必须报「主速递连续 14 个交易日缺失」——历史事故天然变成测试样本(§5 E4)

## 1. 依据(§5.7①,全部可复核)

### 1.1 断发事故证据链(为什么必须做)

1. 台账云上实查(data/alerts/alert_ledger.jsonl,3166 行):最后一条主速递 = **11-30 18:42:35「[情绪速递·T日盘后] 2026-11-30 周一」(source=update_all.sh)**;12-01 18:26:07 仅一条 ops 级「[告警] daily_summary 操作失败」;此后 14 个交易日(12-01~12-18)主速递零行,同期补充速递/每日速递/订阅推送全部正常——证明「某一条产物断了,别的不受影响,也没有任何告警提及」。
2. 根因:scripts/update_all.sh:441-454 内嵌调用 `daily_summary_email.py --mode main` 崩溃(ModuleNotFoundError,daily_summary_email.py:137)被 if/else 吞成"⚠ 失败(不阻塞主流程)",只写一条 ops_legacy_events;**update_all 主链 rc=0** ⇒ unit 层全绿。
3. O1 黑洞:该 ops 事件进 schedule_monitor 的 alert_state.json 同键持续抑制通道(体检报告 docs/ops/health-audit-20261220.md §1.1:turnover_backfill suppress=114 即同机制)——持续同键事件只累加 suppress 计数不直发,用户视角 = "发过一次就闭嘴"。
4. O2 静默:速递失败不改变 update_all 退出码,check_failed_units(退出失败)、TASKS 漏跑检查、耗时检查三条通道全部观察不到。
5. 修复(cb07fd0f3)只堵了这一个 import;同类形态(update_all 内嵌其它通知步、独立 unit exit 0 但产物没出)仍无兜底——本看门狗按用户拍板口径「只认最终产物」根治这一类。

### 1.2 判据可观测性(为什么「产物在不在」可机判)

- 通知类:notify.py 台账(data/alerts/alert_ledger.jsonl)只记真实外发(scripts/notify.py:884 口径"至少一个真实渠道发出才记账"),台账行 = 真送达,免除日志 grep 字符串耦合。subject 日期格式云上实样:主速递 `[情绪速递·T日盘后] YYYY-MM-DD 周X | …`、补充速递 `[补充速递·T日] YYYY-MM-DD 周X | …`、每日速递 `📊 每日速递 YYYYMMDD:…`、brief_push `[每日速递] YYYYMMDD`。
- 文件类:summary_history.json items[0].date(云上实测 20261218,71 条最新在前)、daily_brief.json meta.date(20261218)、news_digest.json mtime(12-20 19:01 正常)。
- DB 类:云上只读 sqlite 实测 MAX(date)——us_dji=20261218 / gold=20261219(周六夜盘写周六日期,判据须容错)/ oil=20261219 / lhb_count=20261218 / a_fund_margin=20261218 / us10y=20261218 / us_futures_asx200_*=20261218。

## 2. 盘点全集(任务一):每交易日/固定频率必达最终产物清单

权威源:云上 61 个 trade-*.timer(ls /etc/systemd/system/trade-*.timer 逐个核 OnCalendar)+ docs/deploy/systemd-units-20260912.md(2435 行全读)+ 各脚本产物写入点。「已有覆盖」列的行号锚点见 §3。

### Tier A 通知类(判据 = 云上台账当日有匹配 subject 行)

| # | 产物 | 生产链(timer) | 落点/判据 | 现有覆盖 | 本次 |
|---|---|---|---|---|---|
| A1 | 主速递 [情绪速递·T日盘后] | update_all 17:50 内嵌(update_all.sh:441-454) | 台账行(subject 前缀 + YYYY-MM-DD) | **四通道全盲区**(§3.1) | **新增 severe N=1** |
| A2 | 补充速递 [补充速递·T日] | trade-daily-summary-supplement 20:25(Timeout 10min) | 台账行(subject + YYYY-MM-DD) | unit 崩→check_failed_units 兜底;exit 0 无产物无覆盖 | **新增 N=1** |
| A3 | 每日速递 📊(gen_daily_brief 三封) | trade-daily-brief 20:40(Timeout 29min) | 台账行(subject + YYYYMMDD) | EXTRA 停摆 26h + 轮次完整 45min(schedule_monitor.sh:2103-2123)= 过程级;产物级无 | **新增 N=1** |
| A4 | brief_push 推送 [每日速递] | trade-brief-push 20:45(Timeout 10min) | 台账行(subject + YYYYMMDD) | schedule_monitor 全文零出现(grep 实证)= 盲区 | **新增 N=1** |
| A5 | 信号邮件 [买卖点信号] | check_signals(update_all.sh:168 内嵌) | 台账行(条件性:当日 signal_daily 有新信号才必达) | 无 | 新增 warn(条件必达,§4.2) |

### Tier B 前端数据产物(判据 = 文件日期字段 / mtime)

| # | 产物 | 生产链 | 落点/判据 | 现有覆盖 | 本次 |
|---|---|---|---|---|---|
| B1 | summary_history.json | intraday 20:35 轮写入(app/collector/intraday_snapshot.py:2251-2252) | items[0].date >= D* | overview_lag_3domain 只看 overview.json collected_at(schedule_monitor.sh:3996+),本文件无 | **新增 N=1** |
| B2 | daily_brief.json | gen_daily_brief 20:40 | meta.date == D*(run_daily_brief.sh:38-41 非交易日不覆盖 = 交易日产物) | 无 | **新增 N=1** |
| B3 | news_digest.json + 归档 | fetch_news 每小时(7:30-21:00) | 工作日 mtime 滞后 >6h | EXTRA 停摆 4h(过程级) | 新增 warn(低档) |
| B4 | lab 族(lab/*.json + 顶层 lab_*.json) | lab-auto 19:00 | 交易日 mtime >= 当日 19:00 | TASKS 漏跑级(§3.2) | 新增 warn(低档,可选) |
| B5 | overview/board_etf_map/simtrade/signal_stats 等 | intraday 链(intraday_snapshot.py:2198-2629) | — | 已有:overview_lag_3domain + r2_overview_lag/r2_intraday_lag/r2_unreachable(:4174+)+ check_data_integrity 结构面 | 不新增 |
| B6 | nextday_plan.json + 同批快照 | nextday-plan 22:30 | — | 已有:TASKS 漏跑 + check_data_integrity 容差表(:241)+ nextday-gap-check 09:26 | 不新增 |
| B7 | s06 快照/凯利日快照/simtrade 导出 | s06-snapshot 20:35 / simtrade-export 22:55 | — | 已有:check_s06_freshness(schedule_monitor.sh:5174-5187)+ check_kelly_stale/coverage + check_sim_trade_days --strict(:5247-5261) | 不新增 |

### Tier C 采集 DB 族(判据 = daily_metric/index_daily MAX(date) 落后最近交易日的交易日数)

| # | 产物 | 生产链 | 判据基线(12-18 实测) | 现有覆盖 | 本次 |
|---|---|---|---|---|---|
| C1 | 美股指数/美债(us_dji、us10y) | us-stock-morning 05:00(us_stock_morning.py upsert_index_rows) | MAX=20261218 | TASKS 漏跑级;产物级无 | **新增 N=2 severe** |
| C2 | 全球指数+外盘期货 us_futures_*(ES/NQ/YM/HSI/DAX/CAC/UKX/SENSEX/KOSPI/AS51/NKY/RTY 等) | gold-night 02:40 夜盘 + intraday 双源(us_futures.py) | MAX=20261218 | futures_backfill 漏跑级;产物级无 | **新增 N=2** |
| C3 | gold/oil(nf_AU0/nf_SC0,gold_night.py:57) | gold-night 02:40 + intraday 双源 | MAX=20261219(周六夜盘写周六日期 → 判据 = MAX >= 最近交易日,多写一天不惩罚) | **gold-night 不在 TASKS 17 成员内**(grep 实证);产物级无 | **新增 N=2** |
| C4 | 龙虎榜 lhb_count/lhb_inst_net | lhb-backfill 18:50(东财 18:00 后发布,偶发晚发) | MAX=20261218 | 漏跑级;产物级无 | **新增 N=2** |
| C5 | 融资融券 a_fund_margin(rzhb) | rzhb-backfill 08:00(T+1 08:00 发布,设计内 lag=1) | MAX=20261218 | 漏跑级;产物级无 | **新增 N=2** |
| C6 | 公募净值族 / 北向 / ETF 累计净值 / 行业换手 | public-fund-daily 16:20 等 | — | 已有:check_fund_freshness(:757-816,FUND_SEVERE_BACK)+ check_fund_nav_*×4 + check_north + check_ind_turn_freshness | 不新增 |

不入选(说明):61 个 timer 中的治理/监控类(schedule-monitor、self-heal、check-monitor-heartbeat、cloud-unit-patrol、r2-consistency、exec-timer-watch、sim-fill-watch、backup-db、alert-weekly-review、freeze-orphan-cleanup 等)无用户可见日更产物,且自身互相看门狗(heartbeat+patrol),不入必达表;公募 stage0/quarterly/estimation 周频率产物已被 fund 检查器族覆盖;sim-trade 五阶段产物有 check_sim_trade_days --strict 内嵌检查。

## 3. 重叠分析(任务二):已有 vs 新增差集

### 3.1 事故本体为何四通道全盲(update_all 内嵌通知步的通病)

| 通道 | 结果 | 锚点 |
|---|---|---|
| TASKS 漏跑检查 | 绿(update_all 正常跑) | schedule_monitor.sh:113-246(17 成员,含 update_all) |
| 耗时检查 | 绿(主链正常耗时) | schedule_monitor.sh:2126-2137 |
| check_failed_units(退出失败) | 绿(主链 rc=0,速递失败被 if/else 吞) | update_all.sh:441-454 |
| ops_legacy_events → alert_state.json | 一条后持续抑制(O1) | 体检报告 §1.1 suppress 机制 |

补充速递/brief_push/daily_summary_email(main)在 schedule_monitor.sh 全文零出现(grep 实证);fetch_news/gen_daily_brief 只有**过程级**覆盖(EXTRA_MARKER_STALE_LOOPS 停摆 26h/4h、EXTRA_ROUND_INCOMPLETE 轮次完整性 45min/30min,schedule_monitor.sh:2103-2123)——unit 正常退出而产物没出的形态(O2)全程不可见。**全站现有 30+ 检查器没有一个按「最终产物在不在」判**(check_data_gap 14 检查器全按数据表/文件缺口,见 3.2;schedule_monitor 按"任务跑没跑")。

### 3.2 已有检查器全景(行号锚点,全部实读)

- **check_data_gap_alerts.py**(22:35 timer):run():1983-2004 注册 14 检查 = check_north / check_etf_accum_nav / check_accum_nav_new_gap / check_nav_placeholder_residue / check_width / check_kelly_coverage / check_kelly_stale / check_kelly_backtest_fail / check_fund_freshness(:757-816,判据=daily_metric MAX(date) 落后最近交易日,FUND_SEVERE_BACK 阈值)/ check_fund_nav_accnav / check_fund_nav_allnull / check_fund_nav_freshness / check_fund_holding_freshness / check_ind_turn_freshness(:1258 _load_trade_dates / :1267 _trading_days_gap 可直接复用;run_alerts():1923-1975 每日一发+恢复通知;_notify():1827-1852 不传 dedup-key;self_test 框架 2030+)。
- **schedule_monitor.sh**(15min 常驻):TASKS 表 :113-246(17 任务漏跑+超时);overview_lag_3domain :3996+(collected_at 盘中 20min/非盘中 24h,交易日 only);r2_overview_lag/r2_intraday_lag/r2_unreachable :4174+;内嵌检查器:check_s06_freshness :5174-5187、check_preupload_backup :5198-5212、check_fof_backfill :5221-5235、check_sim_trade_days --strict :5247-5261;EXTRA 停摆/轮次 :2103-2123;R2 skip 聚合 :2151-2154。
- **check_data_integrity.py**(deploy 时闸门,非每日):check_overview :411 / check_sentiment_card_date :444 / check_intraday_fresh :533 / check_a_stock :710 / check_etf_index_map :740 / check_signal_kelly_backtest :762 等——结构+新鲜度混合,只在 deploy 时刻跑,不能当日发现断档。
- **check_monitor_heartbeat / cloud_unit_patrol / exec-timer-watch / sim-fill-watch**:监控自身健康,不涉业务产物。

### 3.3 差集(本次新增)= §2 表「新增」标记 12 项

A1-A5(通知 5)+ B1-B2(必达文件 2)+ B3-B4(低档 warn 2)+ C1-C5(DB 5)——其中 A1/A2/A4 与 C3 无任何现有覆盖,B3/A3/C1-C5 只有过程级/漏跑级覆盖。

## 4. 方案设计(任务三)

### 4.1 挂载通道:推荐「复用 22:35 trade-check-data-gap」(新增检查函数注册进 run())

| 维度 | 甲:复用 check_data_gap_alerts.py(推荐) | 乙:独立 unit(如 23:35) |
|---|---|---|
| timer/日志/CI/登记 | 全现成,timer OnCalendar=Mon..Fri 22:35 不动 | 新增 unit = 四副本登记面(L54/L55 家族:doc §2/生成器/云上快照/云上真实 unit)扩大 |
| 去重/恢复语义 | run_alerts():1923-1975 每日一发+恢复通知,**天然反 O1** | 要么复制(第二份实现,漂移风险)要么 import 耦合 |
| 看门狗自身被看 | TASKS 已含 check_data_gap 漏跑检查 + heartbeat | 还需把新 unit 补进 TASKS/CLOUD_MANAGED_UNITS 等登记链 |
| 发现速度 | deadline 早于 22:35 的产品(补充速递/brief_push/summary_history)当日发现;主速递/每日速递(deadline 23:10-23:26)次日 22:35 发现(对比事故 14 天可接受) | 可当日 23:35 兜底全部,快 <1 天 |
| run_to 300s 预算 | 新增 3 函数 ≈ 读 jsonl(3166 行毫秒级)+ 2 个 json 日期字段 + 5 条 sqlite 只读 SELECT,增量 <5s,预算充裕(与既有 14 检查器同量级) | 同 |
| 结论 | **v1 推荐**;乙的"当日兜底全部"增益如需,二期把 timer 改 Mon..Fri 23:50 一行 + 四副本同步即可,不建新 unit | — |

### 4.2 检查函数族与判据(每产品声明 deadline,N 分档)

新增三个函数注册进 run():1983-2004 序列(全部只读,复用 _load_trade_dates/_trading_days_gap):

1. `check_mustreach_deliveries(repo, today)`:读 data/alerts/alert_ledger.jsonl(按 ts 过滤近 21 天),对 A1-A5 每产品:取「deadline 已过的最近交易日 D*」(见下表),从 D* 往回逐交易日断言存在匹配行(subject 前缀 + 该日日期串,格式见 §1.2);A5 条件性:signal_daily 当日有新信号且台账无信号邮件行才 warn。
2. `check_mustreach_files(repo, today)`:B1 items[0].date >= D*;B2 meta.date == D*;B3 工作日 mtime >6h → warn;B4 交易日 mtime < 当日 19:00 → warn。
3. `check_mustreach_db(repo, today)`:C1-C5 各 metric/index 的 MAX(date) 落后最近交易日 ≥N 交易日 → severe(gold/oil 判据 = MAX >= 最近交易日,周六夜盘多写不惩罚,连续 2 交易日缺才报)。

**deadline 表**(检查时刻 22:35;截止 = schedule 时点 + TimeoutStartSec 云上实测 + 30min 缓冲;now 已过截止 → 查当日 T,否则查 T-1——在飞产品零误报,截止早的产品当日发现):

| 产品 | 触发 | Timeout(实测) | 截止 | D* |
|---|---|---|---|---|
| 补充速递 A2 | 20:25 | 10min | 21:05 | 当日 T |
| brief_push A4 | 20:45 | 10min | 21:25 | 当日 T |
| summary_history B1 | 20:35(intraday 尾段) | 60min | 22:05 | 当日 T |
| 主速递 A1 | 17:50(update_all 尾段,最坏 20160s) | 5h36m | 23:26 | 次日(T-1 起) |
| 每日速递 A3 / daily_brief.json B2 | 20:40 | 29min | 23:10 | 次日 |

**N 推荐值与理由**(兼顾发现速度与误报):

- **通知类 + 确定性内链产物(A1-A4、B1-B2)N=1 severe**:误报源只剩"在飞"(deadline 机制排除)与"非交易日"(日历排除);内链无外部依赖,缺一天=链路断。发现速度 = 截止早者当晚 22:35、最晚次日 22:35(对比事故 14 天)。
- **外部披露类(C1-C5)N=2 severe**:跨市场假日(美股感恩节/独立日连休)连续撞 A 股交易日最多 1 天 → N=2 零误报(回看 2026 全年美股假日历佐证);东财 lhb 偶发晚发布;rzhb T+1 设计内 lag=1。发现速度 = 断 2 交易日次日 22:35。
- **低档 warn(B3 news 6h / B4 lab mtime)**:用户可感但非资金类风险,降噪取 warn。
- **A5 信号邮件 warn(条件必达)**:信号生成/过滤语义复杂(check_signals 去重/.fade),severe 误报代价高,先 warn 观察。

### 4.3 告警键设计与 O1 关系(显式回答)

- 键 = `mustreach:{product_id}`(如 mustreach:daily_summary_main / mustreach:daily_brief / mustreach:us_dji)。
- **去重层 = check_data_gap_alerts.py 自身 state(data_gap_alert_state.json)的"每日一发+恢复"语义**(run_alerts():1923-1975):活跃期间**每个交易日一条 severe、detail 带「连续缺失 N 个交易日」,恢复当日发恢复通知并清 key。12-01 断发若当时在位:12-02 22:35 报「连续 1 个交易日缺失」,此后每日一条至 12-21 恢复,共 14 条——每天一条(不轰炸)、持续可见(不失声)。
- **绝不传 notify.py --dedup-key**(1800s 窗口"发过就闭嘴"= O1 黑洞层;_notify():1827-1852 现状就不传,保持)。
- **绝不走 schedule_monitor alert_state.json 同键抑制通道**(那是 15min 高频监控的降噪需要;22:35 每日一轮不需要,且正是它吞了 12-01 那条 ops 告警)。
- 与旧 ops 键 producer_daily_summary|operation 独立命名空间,互不吞。

### 4.4 防误报(判据四防)

1. **交易日历**:复用 _load_trade_dates():1258(data/trade_dates.txt,与既有 14 检查器同源单例,不建第二份日历——防漂移);.sh:52 闸门节假日自动跳过(维持既有 fail-open 口径,不新增)。
2. **在飞**:deadline 机制(§4.2 表),检查窗口只覆盖"截止已过"的交易日。
3. **跨市场假日/披露延迟**:外部类 N=2;QDII/季报类披露延迟不入本表(已有 check_fund_freshness 族 FUND_SEVERE_BACK 专管)。
4. **不可判定分支(L60 家族)**:alert_ledger.jsonl 缺失/损坏/不可解析 → 独立 warn 键 mustreach:ledger_unreadable(detail 写明期望格式与缺失字段),**不判全表缺失**;summary_history/daily_brief.json 缺文件同理按该产品缺报,不级联。

## 5. 证据用例(§5.7③,事先写死)

- E1 断发触发:self_test 桩环境(_make_dbs 风格 + 造台账只到 D-3、D-2/D-1 无主速递行)→ 断言 Finding key=mustreach:daily_summary_main、level=severe、detail 含「连续 2 个交易日」。
- E2 正常日零告警:桩台账每交易日全有 → 断言零 Finding;云上 12-21(装好后首个交易日)22:35 实跑 rc=0、severe=0。
- E3 非交易日不触发:日历桩 12-19/12-20 非交易日 → 不计入缺失、不报。
- **E4 历史断档期回放(强用例)**:把云上真实台账 11-30~12-18 段喂检查器(只读副本)→ 必须报「主速递连续 14 个交易日缺失」且逐日计数 1→14 正确;同期 A2-A4 必须零误报。
- E5 变异判别力(L51 家族):删 run() 里 mustreach 注册行 → self_test/pytest 红。
- E6 不可判定:台账文件不存在 → mustreach:ledger_unreadable warn,非全表 severe。
- E7 跨市场假日容错:桩 us_dji MAX 落后 1 交易日(美股假日场景)→ 不报;落后 2 → 报。
- E8 恢复:桩 D 日缺失 D+1 日补上 → run_alerts 发恢复通知并清 key(state 文件断言)。

## 6. 登记要求与测试验收口径

- **告警四元组登记**(按 docs/ops/alert-checker-registry-20261015.md §2.6 #50/#51 先例):tier=severe(默认)/ dedup window=86400(run_alerts 每日一发)/ 聚合域=data-gap(沿用)/ 首报策略=首报必达;新增 3 函数 + 12 产品键全部入登记表。
- **验收**:①新用例单跑绿 + 变异 E5 红;②全量 pytest -q scripts/tests/ 原样末行 0 failed(L52);③E4 回放 PASS;④云上首个交易日(12-21)22:35 实跑 rc=0 零告警;⑤四元组登记行在位;⑥若新增常量(如 deadline 表)进源码形状守卫视野,全仓 grep 同步独立断言面(L59)。

## 7. 实现预期(X→Y,可观测)

- 断发事故形态(import 断链类)复现:修复前 14 交易日零告警 → 装后 D+1 22:35 起 severe「主速递连续 1 个交易日缺失」,每日一条至恢复,恢复日发恢复通知。
- 正常交易日:22:35 检查完成,severe=0,零邮件。
- 节假日:.sh 闸门跳过,零输出。
- 硬指标:全站「必达产物无产物级看门狗」项 12 → 0(§3.3 差集全闭合)。

## 8. 复现命令锚点(关键结论可复核)

- 台账最后主速递:`ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 "grep '情绪速递·T日盘后' /home/ubuntu/code/trade-data/data/alerts/alert_ledger.jsonl | tail -1"`(11-30 18:42:35)
- 台账行数/格式:`ssh ... "wc -l /home/ubuntu/code/trade-data/data/alerts/alert_ledger.jsonl"`(3166)
- DB 基线:`ssh ... "/home/ubuntu/code/trade-data/.venv/bin/python -c \"import sqlite3;c=sqlite3.connect('file:/home/ubuntu/code/trade-data/data/stock_data.db?mode=ro',uri=True);print(c.execute('SELECT MAX(date) FROM daily_metric WHERE metric_id=?',('gold',)).fetchone())\""`
- unit 超时:`ssh ... "systemctl show -p TimeoutStartUSec trade-daily-brief.service"`(29min)
- TASKS 盲区:`grep -n 'gen_daily_brief\|fetch_news\|brief_push\|daily_summary' scripts/schedule_monitor.sh`(supplement/brief_push/daily_summary_email 零出现;fetch_news/gen_daily_brief 仅 :2095-2154 过程级)
- 检查器注册面:`grep -n 'check_' scripts/check_data_gap_alerts.py | sed -n '/198[0-9]/p'` 或读 run():1983-2004

## 9. 已验证方法与数据源清单

- 云上只读实测:61 timer 逐个 OnCalendar(ls /etc/systemd/system/trade-*.timer);alert_ledger.jsonl 3166 行逐段(subject 格式/O1 断档窗口);DB 七族 MAX(date)(sqlite file:...?mode=ro);三 unit TimeoutStartSec(systemctl show);journal 侧证据取自 update_all 日志(修复报告 §1)。
- 本仓实读:check_data_gap_alerts.py(2831 行)、schedule_monitor.sh(5535 行关键段)、update_all.sh、daily_summary_email.py、intraday_snapshot.py、gen_daily_brief.py/run_daily_brief.sh、brief_push.py、check_signals.py、fetch_news.py、us_stock_morning.py、gold_night.py、us_futures.py、lhb_backfill.sh、check_data_integrity.py、systemd-units-20260912.md(2435 行)、告警登记表、体检报告、修复报告。
- 未验证/边界(诚实标注):①美股假日"最多连续撞 1 个 A 股交易日"未逐年逐假日全量核对(按 2026 经验+感恩节/独立日模式推断,N=2 已留 1 天裕量);②B4 lab mtime 判据对"非本体链 touch"(如部署链 touch)可能假绿——mtime 只能防"完全没更新",不追求精确归属,已按低档 warn 处理;③A5 信号邮件的条件语义(check_signals 去重口径)实施时需再读 signal_notified.json 全文核对,设计上已按 warn 降险。
