# 告警 checker 四元组登记表 — 2026-10-15(#264 包3「治理」件F)

> 依据:`docs/ops/alert-noise-rca-20261015.md` §2.2③(告警面扩张快于降噪)+ §4.1 F。
> 目的:把「告警面扩张」纳入预算 —— **每个告警产生点必须声明四元组**「默认 tier / dedup window / 聚合域 / 首报策略」,缺一不上线。
> 盘点口径:仓内 `scripts/` 下**实际调用 notify.py 发外发告警**的脚本(读源码逐点取参,非文档推断)+ 云上 systemd timer 清单(`ssh 云上 systemctl list-timers`,只读)。
> 云上机器:`122.51.111.173`(`/home/ubuntu/code/trade-data`)。行号为 2026-10-15 仓内文件实测。
> **本表为「盘点快照」**:登表值取自各脚本当前源码;后续改 checker 须同步改本表。
> **盘点方法(可复现)**:`python3 scripts/alert_weekly_review.py --check-four-tuple --scripts-dir scripts`(静态扫,不执行任何脚本;2026-10-16 修扫描器「注释假 OK/`=0` 等号漏检」后实产 **49 候选 / 15 缺项**;**剔除 2 假阳性**(→47 真产生点)= `check_ds_resilience.py` 模块 load 非调用、`cloud_unit_patrol_selftest.sh` 自测桩。修前为 14 缺项,增量 +1 = #26 `r2_upload_skip_notify.sh`:其 `--severe` 只在注释里(真调用无 tier),旧版全文字串判定把它误判 `[OK ]`,修后如实检出「缺 tier」)。

## 0. 四元组定义(登记列口径)

| 列 | 含义 | 取值域 | 依据 |
|---|---|---|---|
| **默认 tier** | notify.py `--tier`/`--severe` 决定的告警档 | `critical`(--severe 或无 tier 走 send() 旧行为)/`warning`(入 30min 聚合 buffer)/`info`(只落 dashboard) | `notify.py` L2596/L2598 注释 |
| **dedup window** | `--dedup-key` + `--dedup-window` 去重窗(秒) | 秒数;`0`=**关死抑制**(每次必发,⚠️ 违规值);缺=未声明 | `notify.py` L2618/L2620;L1479 `window<=0 → 不抑制` |
| **聚合域** | 该告警归属的故障域(供 group_by / 域 inhibition 用) | 见 §1 建议域表 | RCA §4.1 C;**待 264b(aggregate-budget 包)定稿对齐** |
| **首报策略** | 当日**新 key 首报**是否必达 | `首报必达`(新 key 直发,不受预算/聚合吞)/`入聚合`(首报即进 warning buffer/摘要)/`业务流`(非故障,应分流) | 收敛计划不变式 1/3(首报必达、新 key 永远直发) |

## 1. 建议域表(聚合域取值域,`待 264b 定稿`)

> RCA §4.1 C 只给了「R2/双树、快照、部署、采集、kelly…」的示例域。下表是本次盘点据此**归并**的建议域集(每个告警点先归入一个域,供 264b 的 group_by 复用);**264b(aggregate-budget 包)定稿前,本列标注为「建议·待对齐」,不作为最终口径**。

| 域 key | 域名 | 覆盖 checker(示例) |
|---|---|---|
| `monitor` | 监控链(元监控) | schedule_monitor / check_monitor_heartbeat / check_failed_units / agent_inbox_watcher / uptime_check(孤儿) / monitor_72h(孤儿) |
| `r2` | R2 存储 / 多源一致性(双树) | check_r2_consistency / intraday_snapshot / r2_upload_async / r2_upload_skip_notify / fund_nav_upload_async |
| `snapshot` | 快照 | s06_snapshot / check_s06_freshness |
| `deploy` | 部署 / unit 漂移 / 版本一致性 | deploy / cloud_unit_patrol / pick_repo / update_lab / push_schedule_stats |
| `collect` | 采集 / 回采 / 锁跳过 | update_all / retry_failed_metrics / self_heal / gold_night / turnover_backfill / with_lock / feishu_missed_fetch / 锁跳过类 / check_fof_backfill |
| `kelly` | 信号凯利(回测/冻结表/盘中闸) | kelly_intraday_gate_decider / kelly_intraday_rerun / signal_kelly_backtest |
| `plan` | 次日计划 / 缺口 | nextday_plan_generator / nextday_plan.sh / nextday_gap_check(.py/.sh) |
| `backup` | 备份(DB/staticdata/R2 演练) | backup_db / verify_backup / check_preupload_backup / staticdata_backup_async / staticdata_sync / alert_denoise_rules(R4) |
| `data-gap` | 数据缺口 | check_data_gap_alerts |
| `business` | 业务订阅(**非故障,应分流**) | brief_push_wrapper / detect_intraday_anomaly / 买卖点 / 速递 |
| `proxy` | 代理链路 | sensenova-proxy-healthcheck |

## 2. 四元组矩阵(F-① 实产)

> 「缺项」列:标注四元组中**未显式声明**或**取值违规**的项。`—` = 四列齐且取值合规。
> **口径**:本表覆盖**全部实调 notify.py 发外发告警**的产生点(47 个真实产生点 = 扫描 49 − 2 假阳性)。

### 2.1 故障告警 checker

| # | 脚本 | 触发方式 / 时点 | 默认 tier | dedup window | 聚合域(建议·待对齐) | 首报策略 | 缺项 |
|---|---|---|---|---|---|---|---|
| 1 | `check_failed_units.py`(#196 patrol) | `trade-cloud-unit-patrol.timer` 08:27 | critical(`--severe`) | **0** ⚠️ | `monitor` | 首报必达 | **2026-10-21 已修黑洞**:window=0 仍为「集合有变立即报」设计值(去重由脚本自管),升级档 72h 窗只抑制同一对象重复升级、suppress 时落回普通首报路径;落状态判据改为 notify `--result-file` 的 `status=sent`,未送达出口码=4。**2026-10-22(#280)**:新增可配置白名单 `docs/deploy/failed-unit-allowlist.txt`(命中只打 `[INFO] 白名单忽略`,不进告警);白名单禁含 trade-*;净 rc 可能与 D1 通道合并(见 1b)。**2026-11-30 批次2(体检 b.md P1-1)**:同一集合 7 天内已直发过、因振荡/复现再次待报 ⇒ 新增 `repeat-set-digest`:不直发,只跑升级档 + 并入当日摘要(`data/failed_units_patrol_sig_state.json` 新增有界 `alerted_sigs` 记录,≤20 条);24h 内同集合重复仍静默(抖动抑制不变),升级档 critical 不受影响。**2026-12-24(#425 P2-1)**:交易链 unit(`trade-sim-trade@*`/`trade-nextday-exec@*`)失败改用 `[交易链]` 主题前缀 + 业务映射(次日计划只数→预计零成交;计划只数从 `nextday_plan.json` 的 `plan[]` 读),监控类(overfit/r2 等)保持**原主题与原话术**(纯监控时正文仍「failed unit(运行过但失败): ...」),两类同失败单封分段可见;**四元组不变**(默认 tier / dedup window 0 / 聚合域 `monitor` / 首报策略均未改,仅呈现层语义与可见性;去重仍按集合 `failed_units_daily_judge` 判定,机器可读观测/problems 一字不变)。**审查返修(F1/F2/F3)**:F1 真实空计划(`empty:true`+`empty_reason/detail`、无 plan 键)判空、codes=[] 且**绝不回退 steps 报历史 etf_code**(仅计划缺失/损坏才回退 auto_trade_steps);F2 用 date/next_trading_day/buy_date 判「明日/今日/过期」(陈旧标「计划已过期」);F3 真实链按 stage 给业务后果;新增 `--now` 测试注入。**增量复核 F4(崩溃安全)**:`plan[0]` 非 dict 加类型保护(否则 AttributeError→rc1 被 monitor 当「已处理」反吞告警);`_trading_chain_notification` 整体 try/except,映射失败退回「[交易链]+unit 名」保守文案=绝不丢告警;空计划原因改中文;四元组仍不变(仅呈现层,rc/去重不变) |
| 1b | `check_failed_units.py` 内 D1 同步失败通道(#275) | 同一巡逻(`trade-cloud-unit-patrol.timer` 08:27/15min 链) | critical(`--severe`) | **0**(自管:alerted 标记 = 每个连续失败段只报一次) | `collect` | 首报必达(连续 ≥2 次才报) | 无(四元组显式声明于代码 `d1_sync_state.py`;告警未送达 rc=4 不落 alerted,下轮重试;dry 不动状态) |
| 2 | `cloud_unit_patrol.sh` | `trade-cloud-unit-patrol.timer` 08:27 | critical(`--severe`) | 21600 | `deploy` | 首报必达 | 聚合域待对齐。**2026-10-31 增第二通道**(L55 常态化): R2 锁等待/工作预算梯度 vs 云上真 unit, dedup-key `r2_lock_gradient_drift` / 21600 / `deploy` / 首报必达; 与 `cloud_unit_patrol_drift` 键独立(互不吞); dump 诊断模式零通知。**2026-10-31 增第三通道**(#309 patrol ③段挂 `check_unit_registry_drift`): unit 注册漂移(rc=2 漂移/rc=3 装载失败/未知rc 三类), dedup-key `unit_registry_drift` / `unit_registry_load_fail` / `unit_registry_unexpected` / 21600 / `deploy` / 首报必达; 与第一/二通道键独立(互不吞) |
| 3 | `check_data_gap_alerts.py` | `trade-check-data-gap.timer` 22:35 | critical(`--severe`)/warning(子项) | 86400 | `data-gap` | 首报必达 | 聚合域待对齐。**2026-11-30 增 checker 14 `fund_holding_freshness`**(公募季报/重仓股新鲜度)同四元组: severe / 86400 / `data-gap` / 首报必达。**2026-11-30 增 checker 15** `ind_turn_freshness`(31 行业换手率日期同步, 落后>2 交易日/覆盖<31 → warning; 零行 → `--severe`): 沿用本行四元组, key `data_gap:ind_turn_freshness` 独立去重。**2026-12-31 增 checker 26** `thsc_collect_fail`(#467 同花顺反爬静默退化看门狗: 当日 thsc_ collect_log warn/error 计数 ≥5 → 一条 warn): 沿用本行四元组 warning 子项, key `data_gap:thsc_collect_fail` 独立去重(库缺失/读失败走独立 `:env`/`:unobservable` 键, L60) |
| 4 | `check_monitor_heartbeat.py` | `trade-check-monitor-heartbeat.timer` 每 15min | critical(`--severe`) | 3600;共享状态坏(事件状态 unknown)退 `--dedup-key`(…`|state_unknown`)+ 21600(2026-11-24, L60 家族:不再无键 `--dedup-window 0`) | `monitor` | 首报必达 | — |
| 5 | `check_s06_freshness.py` | schedule_monitor 尾部(每 15min) | warning(业务判定)/ critical(无法判定, 保持 fail-visible) | 业务判定:自管 `_state_matches` 落签(无 `--dedup-key`);**无法判定分支(2026-11-24,L60 家族):稳定事件 `producer_s06|…|unobservable`,同因同 event 首报一次、恢复一次;共享状态坏时退 `--dedup-key` + 21600(仍 critical 立即首报)** | `snapshot` | 入聚合 / 无法判定立即首报 | 无(无法判定分支已显式声明稳定 key + 6h 兜底) |
| 6 | `check_preupload_backup.py` | schedule_monitor 尾部 | warning | 21600 | `backup` | 入聚合 | **2026-11-30 P2/P3**: FAIL 消息前 200 字符先列失败文件(key[stage], 前 3 +N); 历史事件按 `data/preupload_backup_ack.json` 核销、`--history-ttl-days`(默认 14)过期降级, 二者均不计 FAIL 但 JSON 审计区全量可见; dedup key 带未核销事件指纹 `preupload_backup_fail:<8hex>`(集合变化重计窗); **ack 初始化/恢复的 fail-closed 步骤(种子路径/备份/原子落位)见 `docs/backup-restore.md` §七**;**2026-12-25 P1-5**: 21:30 后当日有 pre-upload 活动(`备份开始 day=<day>` / `pre-upload/<day>/` 日志证据)但完成记录 runs=0 → `NO_RUN_UPLOADED`(rc 仍 0, 不算 FAIL;`--notify` 入聚合队列, 稳定键 `preupload_no_run_uploaded` 6h);无活动时 NO_RUN 合法 |
| 6b | `check_fof_backfill.py`(2026-11-17 新增) | schedule_monitor 尾部(每 15min) | warning(业务判定)/ **critical(无法判定, 保持 fail-visible;2026-11-24 复审还原,与 #5 S06 同款)** | 业务判定:`ops_legacy_events` 自管同状态落签(同 #5);**无法判定分支(2026-11-24,L60 根治):稳定事件 `fof_backfill|<sha256(path|unobservable)>`,同因同 event 首报一次、恢复一次(正文带异常类型/进度文件版本+sha256+最后写入);共享状态坏时退 `--dedup-key` + 21600 仍 critical,不再无键每轮一封** | `collect` | 入聚合 / 无法判定立即首报 | 判据=recent 覆盖率 + 回补滞后 >7 个交易日; `backfill_not_attempted` 仅可见不告警 |
| 7 | `check_r2_consistency.sh` | `trade-r2-consistency.timer` 23:20 | critical(`--severe`) | 21600 | `r2` | 首报必达 | — |
| 8 | `nextday_gap_check.py` | `trade-nextday-gap-check.timer` 09:26 | critical(`--severe`) | 3600 | `plan` | 首报必达 | — |
| 9 | `nextday_gap_check.sh`(包装层) | `trade-nextday-gap-check.timer` 09:26 | critical(`--severe`) | 3600 | `plan` | 首报必达 | — |
| 10 | `nextday_plan_generator.py` | `trade-nextday-plan.timer` 22:30 | critical(`--severe`) | 3600 | `plan` | 首报必达 | — |
| 11 | `nextday_plan.sh`(包装层) | `trade-nextday-plan.timer` 22:30 | critical(`--severe`) | 3600 | `plan` | 首报必达 | — |
| 12 | `overfit_monitor.py` | `trade-overfit-monitor.timer` 21:40 | WARN→notice / SEVERE→critical | 82800 | `monitor` | 首报必达 | 聚合域待对齐(2026-12-18 #398② 由 86400 改正: 2026-11-11 RCA 改 23h=82800 时本表漏同步) |
| 13 | `kelly_intraday_gate_decider.py` | `trade-kelly-intraday-rerun.timer` 09:40 | warning | 1800 / 21600 / 86400 / 7d(按子类) | `kelly` | 首报必达 | — |
| 14 | `kelly_intraday_rerun.sh` | `trade-kelly-intraday-rerun.timer` 09:40 | warning / critical(`--severe`,失败分支) | 1800 | `kelly` | 首报必达 | — |
| 15 | `alert_denoise_rules.py`(R4 状态写失败) | 各调用点(备份链) | warning | 86400 | `backup` | 入聚合 | — |
| 16 | `schedule_monitor.sh` | `trade-schedule-monitor.timer` 每 15min | warning / critical | 21600(r2-skip/恢复各自键);进程内 `alert_state` 键见 §2.3 | `monitor` | 首报必达 | 聚合域待对齐。**2026-12-19(#401 分时链 23h 僵死治本)增三通道**:①unit 挂死 `{task}\|unit_hang`(active 且运行>1800s,豁免表+覆盖表按 journalctl 实测定档)②stale 交叉挂死 `{task}\|unit_hang_stale`(日志无结束行且 unit 侧 active>6h,替代原 in-progress-stale 消音判词)③聚合升级 `{task}\|missed_chain\|{date}`(同任务当日 missed 槽位≥3)。三者同四元组: critical(--severe)/ 进程内 alert_state 自管(同任务单键,同日保持、恢复或跨日清)/ `monitor` / 首报必达;阈值表与豁免清单为活配置(schedule_monitor.sh UNIT_HANG_* 常量,实测依据见 docs/ops/intraday-hang-rootfix-20261219.md) |
| 17 | `retry_failed_metrics.py` | schedule_monitor | warning | 21600 | `collect` | 入聚合 | — |
| 18 | `self_heal.sh` | `trade-self-heal.timer` 每 15min | info(达上限只落盘) | **未声明** | `collect` | — | **dedup window / 聚合域未声明** |
| 19 | `update_all.sh` | `trade-update-all.timer` 17:50 | critical(`--severe`) | 1800 | `collect` | 首报必达 | 聚合域待对齐 |
| 20 | `s06_snapshot.sh` | `trade-s06-snapshot.timer` 20:35 | critical(`--severe`) | 3600 | `snapshot` | 首报必达 | — |
| 21 | `intraday_snapshot.sh` | `trade-intraday-snapshot.timer`(交易日盘中 09:25 起) | critical(`--severe`) | 1800 | `r2` | 首报必达 | — |
| 22 | `backup_db.sh`(备份链统一告警,2026-11-28 P0) | `trade-backup-db.timer` 21:00 | warning(首轮)/ critical(`--severe`,连续 2 轮失败) | 21600 | `backup` | 首报经 warning 批(≤30min)送达;连续第 2 轮起即时 critical | —(四元组全声明:dedup-key `backup_chain_failure`(首轮 warning)/ `backup_chain_failure_severe`(升级轮独立键,防首轮去重窗吞升级);每轮**最多一条**合并告警,本地热备/R2 上传(含降级)/恢复演练三路结果合并在同一正文;本地热备成功+远端失败=降级一条,不判「三库全失败」;全部成功=零告警;连败台账 `data/logs/.backup_alert_streak.json`,成功清零,计数按自然日去重(2026-11-29 返修 S1:同夜多轮只计 1 轮)) |
| 23 | `verify_backup.sh` | schedule_monitor / 备份链 | **链内抑制**(由 #22 统一发) / 单独跑 critical(`--severe`,原行为) | **链内:** 跟随 #22 的 21600 + 合并键; **单独跑:** 未声明(保留原行为) | `backup` | 首报必达 | 链内由 backup_db 传 `VERIFY_NOTIFY_SUPPRESS=1` 抑制自告警(正文已并入 #22 的「恢复演练未通过」一项);单独跑(无该 env)行为不变 ⇒ dedup 未声明的剩余面仅限单独跑路径 |
| 24 | `on_skip_notify.sh` | update_all 锁跳过 | critical(`--severe`) | **未声明** | `collect` | 首报必达 | **dedup window / 聚合域未声明** |
| 25 | `turnover_backfill_skip_notify.sh` | turnover 锁跳过 | critical(`--severe`) | **未声明** | `collect` | 首报必达 | **dedup window / 聚合域未声明** |
| 26 | `r2_upload_skip_notify.sh` | r2_upload_async 锁跳过 | **未声明**(无 `--tier`/`--severe`) | 21600 | `r2` | 首报必达 | **tier / 聚合域未声明** |
| 27 | `pick_repo.py`(写错树守卫) | 各调用点 | critical(`--severe`) | **未声明** | `deploy` | 首报必达 | **dedup window / 聚合域未声明** |
| 28 | `with_lock.py`(锁排队超时) | update_all / r2_upload 锁跳过 | warning | 21600 | `collect` | 首报必达 | 聚合域待对齐 |
| 29 | `agent_inbox_watcher.py`(状态写失败) | 本机 watcher(codex review 链) | warning | 86400 | `monitor` | 首报必达 | 聚合域待对齐 |
| 30 | `feishu_missed_fetch.py`(游标写失败) | 独立 CLI / 采集链 | warning | 86400 | `collect` | 首报必达 | 聚合域待对齐 |
| 31 | `gold_night.sh` | `trade-gold-night.timer` 02:40 | critical(`--severe`) | 3600 | `collect` | 首报必达 | 聚合域待对齐 |
| 32 | `turnover_backfill.sh` | `trade-turnover-backfill.timer` 21:10 | critical(`--severe`) | 3600 / 3600 | `collect` | 首报必达 | 聚合域待对齐;**3 个告警点**:链路失败 + 预算自检 FATAL(`turnover_backfill_budget_fatal`,2026-10-30 #364 补,同 tier/窗/域/首报)+ **2026-11-30 生效校验** `ind_turn_recompute_stale`(tier=warning / window=86400 / 域=collect / 首报必达: 重算已跑但 MAX(date)≠当日才发, 校验不可用只记日志) |
| 33 | `update_lab.sh` | `trade-lab-auto.timer` 19:00 | critical(`--severe`) | 1800 | `deploy` | 首报必达 | 聚合域待对齐 |
| 34 | `deploy.sh` | `trade-update-all.timer` 17:50(update_all 主链)+ main-merge | critical(`--severe`) | 21600 | `deploy` | 首报必达 | 聚合域待对齐 |
| 35 | `r2_upload_async.sh` | update_all 段1 异步任务 | critical(`--severe`) | 21600 / 1800 | `r2` | 首报必达 | **2026-12-04 通道级告警降噪**(`docs/ops/r2-alert-denoise-20261204.md`):`upload_r2.py` 通道级失败经 `R2_DEFER_CHANNEL_ALERT=1` 只落 JSONL 记录,**不再对账前打 critical**;由本脚本 `finalize_verify` 在 verify-channels 后统一判定——对账通过只写 `R2_CHANNEL_FAIL_DEFERRED_RESOLVED` 结构化日志(不发告警),对账失败发**一条聚合** critical(任务/通道/失败文件数/`bad=` 缺口数/补传状态/无记录通道),聚合域=一次 `finalize_verify`、dedup `deploy_r2_upload_fail` 21600 不变、首报必达;独立手跑 `upload_r2.py` 默认仍即时 critical(防漏报),回滚开关 `R2_DEFER_CHANNEL_ALERT=0`。返修(2026-12-04):EXIT trap 在「未走 finalize 且记录非空」时补一条同键聚合告警(异常退出兜底;SIGKILL 残余见文档);dedup 窗内新失败被抑制时留 `R2_CHANNEL_FAIL_DEDUP_SUPPRESSED` 结构化日志(通道/失败数/bad=);对账通过后清空本轮记录(下次只累计新失败) |
| 36 | `fund_nav_upload_async.sh` | update_all 异步任务 | critical(`--severe`) | 3600 | `r2` | 首报必达 | **2026-11-30 批次2(体检 a.md P1-2)**:首轮失败先并轮重试一次(默认 90s),**只重传首轮 `FAILED_FILES` 里的失败桶**(引擎 `only_rels` 定向收窄;nav_bucket 全为 SafeWriter 受保护对象,checkpoint 会被整体排除、不能靠它缩小范围;受保护语义/覆盖前备份逐桶保留;无 FAILED_FILES 的锁/路径类失败退回正常增量整轮重试),仍失败才告警;`FAILED_FILES` 清单落 `data/alerts/fund_nav_upload_failed.json`,下一轮 `upload_r2.cmd_upload_fund_nav` 读清单优先补传,全成功后清除。失败桶重传成功**不推进全量状态清单**(下轮正常增量复核,宁多传不漏传)。告警 tier/dedup/首报语义不变 |
| 37 | `staticdata_backup_async.sh` | update_all 异步任务 | **未声明**(守卫类告警路径 L223/L302/L329 无 tier;失败分支有 `--severe`、超阈值分支有 `--tier info`) | 21600 | `backup` | 首报必达 | **tier 未声明 / 聚合域待对齐** |
| 38 | `staticdata_sync.sh` | deploy / staticdata 链 | **未声明**(守卫类告警路径 L155/L174 无 tier;超阈值分支有 `--tier info`) | 21600 | `backup` | 首报必达 | **tier 未声明 / 聚合域待对齐** |
| 39 | `push_schedule_stats.sh` | deploy 链(独立推 schedule_stats) | critical(`--severe`) | 1800 | `deploy` | 首报必达 | 聚合域待对齐 |
| 40 | `brief_push_wrapper.sh` | `trade-brief-push.timer` 20:45 | critical(`--severe`) | 21600 | `business` | 首报必达 | 聚合域待对齐 |
| 41 | `sensenova-proxy-healthcheck.py` | mac launchd(本机,非云 timer) | critical(`--severe`,主告警 L144-146/177)/warning(`--tier warning`,状态写失败 L125-127) | 86400(状态写失败分支);主告警路径无 `--dedup-key`(靠状态机 fired/recovered 自管,类比 #5) | `proxy` | 首报必达 | 聚合域待对齐 |
| 42 | `signal_kelly_backtest.py` | kelly 盘中回测链 | critical(`--severe`,`_alert_frozen_missing` 大事件分支)/**未声明**(小缺口、`_alert_freeze_orphans` 孤儿买分支) | **冻结缺失: 2592000=30 天**(事件集合指纹去重键, 主闸=`data/alerts/kelly_frozen_missing_seen.json` 状态文件; 同集合距上次**真实投递** ≤30 天静音, >30 天周期重报一次并刷新时间戳; 投递判定=notify status∈{sent,digested,suppressed}, 非 rc==0)/86400(孤儿买) | `kelly` | 首报必达 | 聚合域待对齐;⚠️ **孤儿买分支 2026-10-16 #252-A4 起在云上开启**(云 `.env` `SIGNAL_KELLY_FREEZE_ORPHAN_ALERT=1`), 只报到**未登记**的新孤儿 —— 已进 `config/signal_kelly_freeze_orphan_backfill.json` 补账登记表的孤儿不计入(防同一批每日重复报); 台账 `docs/ops/252-freeze-orphan-backfill-20261016.md` |
| 43 | `uptime_check.sh` ⚠️**孤儿** | **无触发链**(#210 观察盲区) | critical(`--severe`) | **未声明** | `monitor` | 首报必达 | **dedup window / 聚合域未声明 + 无触发=观察盲区** |
| 44 | `monitor_72h.sh` ⚠️**孤儿** | **无触发链**(#210;本机 launchd 已自卸载) | critical(`--severe`) | **未声明** | `monitor` | 首报必达 | **dedup window / 聚合域未声明 + 无触发=观察盲区** |
| 44b | `upload_r2.py`(backup_catchup,2026-11-30 新增) | overfit_monitor 主发布核验后的独立补传阶段(`trade-overfit-monitor.timer` 21:40) | warning(非 severe,`[告警]` 路由 alert 群) | 86400(仅真实送达/入摘要才占窗;全渠道 False 不占,下轮重试) | `r2` | 首报必达 | — |
| 45※ | `check_sentiment_r2_upload.py`(#231 H1,**链尾收口**,2026-10-17 新增) | `intraday_snapshot.sh` 链尾(盘中每轮,非独立 timer) | critical(`--severe`) | 1800 | `r2` | 首报必达 | —(四元组自本表起线后首个全声明条目) |
| 46※ | `deploy.sh`(**连续部署失败聚合档**,2026-10-21 新增) | deploy.sh EXIT trap(每次部署结果;成功清零) | critical(`--severe`) | **7200**(#400 治本 2026-12-19 由 21600 收紧:12-18 死锁 6 小时实测 16:52 首报后 6h 窗压制后续 15 轮零提醒;2h 窗=持续停摆每 ~2h 重发一条直至恢复) | `deploy` | 首报必达(跨过阈值那一次必发;停摆期间周期重发) | —(四元组全声明;状态 `data/deploy_fail_state.json`,阈值默认 2,env `DEPLOY_FAIL_ALERT_THRESHOLD` 可配) |
| 47※ | `deploy.sh`(**仅告警级校验失败**,2026-10-21 新增) | check_data_integrity rc=3(上游独立产物缺/滞后, deploy 不退出) | notice(send() 旧行为, **未加 `--severe`**) | 21600 | `deploy` | 首报必达 | tier 走 send() 旧行为(与 #46 刻意区分: 阻断级才 severe);清单见 `check_data_integrity.ALERT_ONLY_CHECKS` |
| 48※ | `collect_fof_nav.py`(FOF 净值同源非空冲突拒绝告警,2026-11-12 新增,用户 11-11 拍板「维持旧值+加告警」) | `trade-fof-nav-collect.timer` 21:10 每轮收尾(仅当本轮确实发生 NonNullConflict 拒绝>0 才发; 正常收尾与 TimeoutError 预算中断均覆盖) | warning(`--tier warning`) | 72000(20h: 同日多轮不刷屏, 次日晚间轮仍提醒) | `collect` | 入聚合 | —(四元组全声明于 `_notify_nonnull_conflicts` docstring;发送失败只记日志不改 rc;11-11 生产实证 60 只拒绝零告警见 /tmp/night-fail-triage.md §3) |
| 49※ | `standby_sync.py`(备用机凌晨同步,2026-11-14 新增,D 批;2026-11-14 审查 FAIL 修复补恢复通知) | 备用机本机 launchd:每日 **01:00**(2026-11-15 用户拍板,替代模板示例 00:30)+ catchup 每小时 `--only-if-missed`;**2026-11-15 已实际安装并有手动 kickstart 实测(no-change 静默)**,首个 01:00 自然轮已跑:2026-11-16 01:00:05 实际触发,`outcome=no-change`(无新数据可同步,链路正常;≠ 已验过新数据自动同步);已装时点 = 模板时点 = 01:00(装载不再属「有能力未触发」) | critical(`--severe`,4 故障通道一致;恢复通道同 critical) | 604800(7 天;**本层另有同日去重**:`events_notified` 状态,同一事件当日不重复进入外发;**恢复通知**身份 `<事件键>_recovered`,待恢复集合 `pending_recovery[]`) | `backup` | 首报必达(恢复通知=已通知故障恢复后各发一次) | —(四元组全声明于 `scripts/standby_sync.py` 模块 docstring;4 故障事件键:`standby_sync_corrupt_set` / `standby_sync_window_fail` / `standby_sync_stale_recovery_point` / `standby_sync_space_insufficient`;对应 4 个恢复事件键同前缀 `_recovered`,只对已真发出过的故障发、发出即清账,未通知过不发;成功/无变化/窗口内重试成功恒静默零外发;dry-run 全分支不写状态不外发;测试全打桩,`scripts/tests/test_standby_sync_20261114.py`) |
| 50※ | `nav_journal_selfheal.py`(NAV 发布 journal 积压超期事件,2026-11-14 B批新增) | `fund_nav_upload_async.sh` 收尾自愈步(每轮 17:50 链 + 补跑轮;仅当超期判定成立才发) | critical(`--severe`) | 21600(6h,与 with_lock 排队超时同档) | **未映射**(`alert_denoise_rules.domain_of/category_of` 对该键均返回 None ⇒ 域/预算门不适用,首报直发 + 6h 同键去重;原写 `r2` 与事实不符,2026-11-15 审查 F14 改齐) | 首报必达 | —(四元组全声明;恢复通知走独立 dedup-key `nav_pending_overdue_recovered`(已登记 `NON_STALL_KEYS`,防遗漏守卫可扫)只对已通知事件发一次,发送失败不清状态;已通知事件状态 `data/.nav_autorecover_state.json`,恢复判据=journal 全部 confirmed 且非空,unknown 不直接清绿) |
| 52※ | `alert_stale_sweep.py`(值守事件超期自动关闭 + 已下线功能残留键清理,2026-11-30 批次2 新增) | `schedule_monitor.sh` 尾部每 15min(所有 `save_alert_state` 之后;仅当存在超期 producer 事件或 conclusion 孤儿键才动) | **摘要**(`notify --defer-digest --digest-category monitor`,并入 23:25 当日摘要,**不即时外发、不升级 critical**) | 不适用(一次性由**状态迁移**保证:同一 `key+event_id` 只会关闭一次并写审计 `data/alerts/stale_sweep.jsonl`;defer-digest 分支不消费 dedup,故不传 dedup 参数、避免「window 0=关死抑制」误读) | `monitor` | 入聚合(关闭留痕只进摘要) | —(四元组显式声明于模块 docstring:producer 键 status=active 且 `observed_at` 超 3 天无新观测 → `stale_closed`;`conclusion_status|*` 且功能未启用 → 清理;缺时间戳/非 producer 非 conclusion 键/已恢复键一律不碰;`ALERT_STALE_SWEEP_DISABLE=1` 总停用) |
| 51※ | `signal_kelly_snapshot.py`(信号凯利回测指标突变;2026-11-29 P3 价格补全重算降级) | `backfill_metrics.sh` 的 `--check`(02:00/16:35/21:00 槽);**2026-11-29 起三态**:①同 `max_signal_date` + `data_max_date` 未变 ⇒ critical 真突变;②同 `max_signal_date` + `data_max_date` 变了(价格补全后同一批交易被重新定价)⇒ 降级 **warning** 聚合批(正文带「样本 n 不变 + 多模式 Δ 同值」可证伪判据,非静音);③`max_signal_date` 前进(新信号批次)⇒ 跳过日间比较 | critical(真突变,`_send_notify` severe)/ warning(重算降级,`_send_warning`→`send_tiered(tier="warning")`) | 86400(24h;critical 键 `sigkelly_snapshot_mutation_{YYYYMMDD}`,warning 键 `sigkelly_snapshot_mutation_reprice_{YYYYMMDD}`) | `kelly`(`alert_denoise_rules.domain_of` 按 key/subject 含「kelly/凯利」映射;另走脚本自管 `notify.check_dedup`) | critical 首报必达 / warning 入聚合批 | —(四元组声明于 `signal_kelly_snapshot.py` 模块 docstring + `_send_warning`;`data_max_date` 与回测 `_etf_daily_today_ready` 同标准,占位价不算到齐、回退上一就绪交易日;决策依据 RCA 2026-11-28 §1.2 = 11-28 02:22 误报[A/B/C/D/E/K 全体同值 +61.58 被当突变];用例 `scripts/tests/test_alertfix_p3_mutation_reprice_20261129.py`) |

| 53※ | `public_fund_daily.sh`(公募日更 [E3] 基准指数降级,2026-11-30 P2-2) | 云上 `trade-public-fund-daily.timer` 16:20/17:00 两档;仅当 python daily 退出码=3(净值成功+指数降级)时发 | warning(`--tier warning`) | 72000(20h;键 `pf_daily_index_fail`,同交易日 16:20/17:00 两轮只发一次;取 20h 不取 24h 因 dedup 是首报起算浮动窗, 次日早到 age<86400 会被吞, 2026-11-30 审查 F2) | `collect`(公募采集链) | 入聚合(warning buffer);**不阻断发布**:告警后照常 export+deploy,降级事实另落 `data/e3_index_daily_status.json` + 产物 `meta.index_degraded` | —(四元组显式声明于 `scripts/public_fund_daily.sh` PF_E3_DEGRADE 块;净值失败仍走 exit 2/124 阻断,不发本告警;持续 >3 交易日由 `check_data_integrity.fund_index_daily` 升 WARN/FAIL 兜底;用例 `scripts/tests/test_pf_e3_decouple_20261130.py`) |
| 54※ | `check_sim_trade_days.py`(模拟交易四阶段缺日巡检,2026-12-03 G2 新增) | `schedule_monitor.sh` 尾部每 15min(不新增云上 timer:复用已在跑的监控链,漏跑检测延迟 ≤15min,且不增加 unit 副本) | **按 stage 分档(2026-12-23 P0-2)**:critical(`--tier critical`+`--severe`)for signal/buy_fill 缺日;warning(`--tier warning`)for sell_order/settle 缺日 | 21600(6h;键 `sim_missing_{stage}_{date}` 逐项独立去重,两档同键) | `plan`(次日计划/模拟交易运行面;critical 直发按 severe 落 alert 群) | signal/buy_fill 首报必达(critical 直发,摘要闸门 `not severe` 结构性豁免,不会被 23:25 队列吞)/ sell_order/settle 入聚合 | —(四元组显式声明于脚本 `do_notify`+模块 docstring;默认 dry,`--notify` 才发;判据 = 最近账本 `trigger_run` 事件的 payload `{stage,date}`;以 `--strict` 运行(缺任一已到点交易日即 FAIL,历史欠账不再只记 WARN;dedup 仍按 key/date 逐项 6h);**来源锚点=RCA 2026-12-22(signal 缺日 warning 入 23:25 摘要后 `last_sent_day` 当日已过、未外发 18h+,用户 17:31 人工补跑)**;机检=是(用例 `scripts/tests/test_sim_trade_days_check.py`,含 critical/warning 分档 + 摘要闸门结构守卫);复审期限:项目类——随 `notify.py` 分级/摘要机制换代复审); **2026-12-24 P1-2(#424)**: 不可判定(rc=2)也 critical 直发——稳定键 `sim_days|unobservable|{reason}`(calendar_missing/calendar_bad/now_bad/db_missing/db_read_error/eval_error), 21600s 窗; 判不了≠健康(旧版由 schedule_monitor 对 rc=2 只 print)。其余 checker 的 rc=2 保持只打印,不扩告警面。 |
| 55※ | `check_exec_timers_fresh.py`(执行器 timer 静默停止看门狗,2026-12-04 新增、2026-12-24 起覆盖 11 个:7 执行器 + 4 sim stage;启 AUTO_EXEC 前必须项) | **建议新增** `trade-exec-timer-watch.timer` 09:58/15:15/23:15(2026-12-05 01:46 已装云上并启用、timer active,见 `docs/auto-trade/executor-systemd-sample.md` §6;备选「挂 schedule_monitor 尾部每 15min」未采用) | critical(`--severe`;执行链漏跑=真金白银风险);恢复走 `[恢复]` 默认通道 | 86400(24h;双层=脚本自管 state `data/alerts/exec_timer_watch_state.json` 同 key 24h 不重复 + notify `--dedup-key/--dedup-window` 兜底;key=`exec_timer_{kind}\|{unit}\|{应触发时点}\|g{代数}`,跨日换新键;**恢复后代数 +1(F1):恢复后同日再异常用新 key,不被恢复前 24h 窗吞;恢复消息键同样带代数**) | `exec`(自动交易执行链,与 `exec_alerts.py` 同域) | 首报必达(新 key 直发;同 key 24h 抑制;恢复后再次异常按新代数 key 重新计窗) | —(四元组显式声明于脚本模块 docstring;默认 dry,`--notify` + `EXEC_ALERTS_ENABLED=1` 才真发;判据 = `systemctl show` 的 `LastTriggerUSec` vs 交易日历+计划点+宽限(统一 10 分钟);非交易日不告警;inactive/missing/stale/clock_skew 分键;新装 timer 24h 内未触发首轮豁免(D5);日历 max<今天/单条读不到 → rc2;恢复对已告警 unit 各发一次;用例 `scripts/tests/test_exec_timers_freshness.py` 28 例); **2026-12-24 P1-2(#424)**: 监控范围 7→11 timer,新增 4 个 sim stage timer(`trade-sim-trade-{signal,buy-fill,sell-order,settle}.timer` 22:45/09:50/14:55/22:50);它们的单元级存活(missing/inactive)进 WATCHMAN_UNITS(check_failed_units,每15min,满足「停/删 15min 内 critical」),本层对这几类 finding 做委托过滤(只报 stale/clock_skew+恢复),同一停摆不重复告警。内层单次 notify 超时 30→20s,最坏 22 次发送×20s+11×systemctl 10s=550s < 外层 600s。 |

| 57※ | `check_sim_trade_result.py`(仿真链业务结果对账:**买入侧**期望买入→定格 signal→成交 fill,2026-12-23 P0-1 新增;**卖出侧**到期卖出→卖出成交→合法失败事件,2026-12-24 #427 增补) | `schedule_monitor.sh` 尾部每 15min(不新增云上 timer;#427 不新增 unit,同一脚本调用内跑两侧;脚本自门控:买入 D 日 10:05 后判,卖出 15:05 后判当日、之前判上一已到点交易日;每轮仅少量只读 SQL + 小 JSON) | critical(`--severe` 直发;业务结果缺失=用户可感知事故);**P1-2(#424)**:rc=2 不可判定也 critical 直发 | 21600(6h;键 `sim_result_signal_missing\|{date}\|{code}` / `sim_result_fill_missing\|{date}\|{code}` / `sim_result_sell_missing\|{date}\|{code}` / `sim_result_sell_stuck\|{date}\|{code}` 逐标的独立;不可判定键 `sim_result\|unobservable\|{reason}`;同一天首报后复查不轰炸) | `plan`(次日计划/模拟交易运行面) | 首报必达(新 key 直发;notify 发送成功才落去重窗,未真发出下轮重试) | —(四元组显式声明于脚本 `do_notify`/`unobservable`/模块 docstring;默认 dry,`--notify` 才发;**买入侧**判据 = `auto_trade_steps.json`(date=D,action=buy,含 backfilled 标记)+ `nextday_plan.json`(buy_date=D)交叉期望 vs `sim_trade_signal`(exec_date=D 有效行)vs `sim_trade_fill`(fill_date=D,side=buy 有效行),fill_failed/limit_pending 事件视为合法失败/在途不双报;**P1-1(#423)起**:期望只来自 `auto_trade_steps` 的 `backfilled=true` 回填行时,标题加 `[回填链]` 前缀(两链分叉仍报, 但不当成当日新故障);**卖出侧**判据 = `sim_trade_signal.sell_due_date=S` 有效行(权威)+ `auto_trade_steps` 卖出行(sell_date=S 且步骤行 date==账本 exec_date 才补充)vs `sim_trade_fill`(fill_date=S,side=sell 有效行,排除 mark);记录分三类——在途(limit_pending/price_unavailable/sell_partial)与 sell_order 阶段终态失败(自身有告警通道)、sell_skipped_no_fill(无有效买入合法终态)不报;**settle 阶段终态失败无任何告警通道**(run_settle 无 _alert、云上 unit 未开 EXEC_ALERTS_ENABLED、过期持仓无重试);**按 settle 是否完成分阶段**:S 日 23:00 前在途/卖单阶段失败可解释不报;settle 完成后(≥S 23:00 或次日补判)有有效买入且到期后仍 closed=0 ⇒ `sim_result_sell_stuck`(在途/卖单阶段失败不再解释;优先于 code 级已成交判断, 同标的另一笔已卖不吞卡开);非持仓卡开且零记录 ⇒ `sim_result_sell_missing`;**自动复查窗口**=S 15:05→次一交易日 15:05(之后默认日期前进不再复查, 更久需 `--date`, 已登记 #428)。买入期望源不可用只影响买入侧(rc=2),卖出侧照常判/告警(F2)。**P1-2(#424)**:rc=2(含内部异常兜底)也 critical 直发稳定键 `sim_result\|unobservable\|{reason}`(calendar_missing/calendar_bad/calendar_stale/now_bad/date_not_in_calendar/no_target_date/expected_source_unavailable/db_missing/db_read_error/internal_exception),21600s;**同日 F2 返修**:①`--date` 缺省时今天不在日历(周末/节假日)→ rc=0 不判定(旧版周末 target=最后交易日+计划已翻页 ⇒ 每 6h 一条(约 4 封/日)误报,长假日×天数累计);日历 max<今天 → calendar_stale rc=2 提级;②steps 空/翻页时按当日证据(nextday_plan.date==D 或 signal_kelly_day_snapshot.days 含 D)判正常空计划 rc=0,证据全缺才 expected_source_unavailable rc=2。两侧均 `--as-of` 防补跑修绿,早于账本起始日 20261201 跳过;用例 `scripts/tests/test_sim_trade_result_check_20261223.py` + `scripts/tests/test_sim_sell_result_check_20261224.py`) |
| 59※ | `check_sim_plan_streak.py`(仿真链「连续 N 日空计划却每天有买入信号」可解释提醒,2026-12-24 P1-1 #423 新增) | `schedule_monitor.sh` 尾部每 15min(不新增云上 timer;脚本自门控:计划生成时点 22:30 后且 `nextday_plan.date==今天` 才判, 不会次日早晨重复提醒) | **notice**(`send()` 旧行为, **不加 `--severe`/`--tier`**;台账 tier=notice, 非 critical;不用 `--tier warning` 因 warning 会并入 23:25 摘要可能压 24h——RCA §7 P1-2) | 21600(6h;键 `sim_plan_empty_streak\|{T}`, T=计划生成日;逐日独立) | `plan`(次日计划/模拟交易运行面) | 首报必达(新 key 直发;`notify_state` 真发出/被抑制才结算, 未真发出下轮重试) | —(四元组显式声明于脚本模块 docstring + `do_notify`;默认 dry,`--notify` 才发;判据 = 「计划为空」且「`sentiment.db.signal_daily` 当日 buy 系信号 >0」逐日成立, 回溯 **30 个交易日**取末尾连续链, 链长 **≥3** 触发(正文按**真实链长**写「连续 N 日」, 12-21 实测 13 日(区间 12-03..12-21; 12-23 因 12-22 计划非空只算 1 日); 窗口吃满写「≥N」)。「计划为空」的事实源: 当日读 `nextday_plan.json.empty`; 历史日读 `auto_trade_steps.json` 该执行日(buy_date=T 的下一交易日)有无 `seq==1 且 action==buy 且 backfilled!=true` 的买入行(无可执行计划行=空; 仅回填行仍算空)——**这是 #420 P0-1 认定的计划事实源, 不再用 `signal_kelly_day_snapshot.json days[T]==[]` 判空**(2026-12-24 审查 F1 实证: 快照剔除晚到信号 `_bt_late` 且停牌/伪跳空双校验在快照后可能清空计划, 最近 30 交易日 2 天相反, 例 20261222 快照空但计划有 159059)。边界: 执行日早于 steps 留存下界 → 未知不猜(断链); steps 账本整体为空(合法 `[]`, 如全新部署) → 留存下界为空 ⇒ 历史日一律未知(不把账本空白当历史空计划); 生成器整体失败(没跑)也表现为「无执行行」⇒ 计入空计划, 由 nextday_plan_fail 通道对照。正文带当日 `empty_reason`/`empty_detail`(未入样 X/降亏剔除 Y), 历史日细分未留存如实标注。**signal_daily 每日全表重算(`app/compute/signals.py:1492-1500` DELETE+重算), 「N 条」可能随后续重算漂移, 正文数字仅代表判读时点**。路由 `--feishu-group alert`+`--from-prefix [提示]` ⇒ 飞书 alert 群+邮件双通道;**不扩大 critical 告警面**;用例 `scripts/tests/test_sim_plan_streak_20261224.py`(18 例, 含 20261222 快照空但 steps 非回填→不假警 F1 回归);来源锚点=RCA 2026-12-23 §7 P1-1(#423);可机检=是(用例覆盖 3 日触发/2 日不触发/无买信号不触发/留存下界不猜/仅回填行算空/真实链长/窗口吃满≥N/缺口径 rc2/时间门控/通知参数);复审期限:项目类——随 nextday_plan 生成器与仿真链换代复审 §5.3.1) |
| 60※ | `upload_r2.py`(#462 R2 通道修复新增的三个告警点,2026-12-29) | ①`r2_unverified_persist_<label>`:通道上传轮(`_incremental_upload` 成功收尾时,连续 ≥2 轮才升级);②`verify_r2_post_repair_residual`:verify-r2 轮末(补传完整成功后复验仍有残留);③`r2_write_retry_summary_<cmd>`:upload_r2/overfit_delivery 进程收尾 atexit(本轮存在 retry 级事件) | ①②[告警] notice 档(subject 带 `[告警]` 前缀但非 severe,不扩 critical 面;①连续两轮未确认=通道性异常候选,②补传未生效立即报);③[通知] notice | ①②③均 21600(6h;①单轮 HEAD 抖动零告警——轮数计数在 state `unverified_rounds`,不在 dedup 层) | `r2_deploy`(①③按 `r2_` 前缀、②按 `verify_r2_` 前缀归域;subject「疑似上传未生效」matcher 兜底) | ①连续 2 轮首报(轮内键聚合单条列全部);②残留非空即报(轮内键聚合);③每轮至多 1 条(按 kind 分列) | —(四元组显式声明于 `docs/ops/r2-channel-fix-impl-20261229.md` §新增告警四元组;依据 RCA `docs/ops/r2-channel-rca-20261229.md`:12-28 158078 PUT 假成功固化链/补传未生效拖 40min/58 条 readback_empty 全静默;用例 `scripts/tests/test_462_r2_channel_fix_20261229.py` 15 例;③的 L48 隔离=env `R2_RETRY_SUMMARY_DISABLE=1` 只打日志不发通知, conftest setdefault 兜住全部测试会话) |

> ※ 编号说明:#45 在 §2.2(业务订阅表)已被 `detect_intraday_anomaly.py` 占用;本行属**故障告警表**(§2.1),两表独立计数,引用时请写「§2.1 #45※」以免混淆。#46※/#47※ 同此。**2026-12-03**:#54※(模拟交易缺日巡检)登记后 §2.1 真实产生点 = 48 个(原 47 快照 + 本项)。约定(§2.2 的 46/47 是 run_daily_brief / gen_daily_brief)。**2026-12-04**:#55※(执行器 timer 静默停止看门狗)登记后 §2.1 真实产生点 = 49 个;**注意其触发 timer 尚未安装,登记后属「有能力未触发」,装 timer 前不计入实际覆盖**。**2026-12-23**:#57※(仿真链业务结果对账)登记后 §2.1 真实产生点 = 50 个;其触发挂 `schedule_monitor.sh` 尾部既有链,合并后随监控链生效(云上无需新增 timer)。**2026-12-24**:#59※(仿真链连续空计划提醒)登记后本分支 §2.1 真实产生点 = 51 个(tier=notice, 不扩大 critical 面);同挂 `schedule_monitor.sh` 尾部既有链,云上无需新增 timer。**注**:并行分支 feat/checker-liveness-20261224(P1-2 #424)已占用 #58※(notify.py 摘要积压守卫),故本项用 #59※ 避号;两支合并后 §2.1 真实产生点 = 52 个。**2026-12-29**:#60※(#462 R2 通道修复三告警点:r2_unverified_persist_* / verify_r2_post_repair_residual / r2_write_retry_summary_*)登记后 §2.1 真实产生点 = 53 个;均为既有链(upload_r2 各通道轮/verify-r2 轮/进程收尾)内新增判定,不新增 timer。**跳号说明**:§2.6 的 #56 已被 `check_data_gap_alerts.py` 交易日历余量守卫占用(同日 #415),本表不重复用 56 以免跨节引用混淆。

| 58※ | `notify.py` `check_digest_backlog`(业务 warning 积压守卫,2026-12-24 P1-2 #424) | `flush_digest` 每轮(约 15min,由 schedule_monitor 尾部 `--flush-digest` 驱动;不新增 timer) | critical(`send(severe=True)`,不走摘要队列) | 21600(6h;键 `digest_backlog|{最早 day}`,发送成功才落 dedup 窗,未发出下轮重试) | `monitor`(监控链/摘要投递) | 首报必达(条目已过「其 day 的 23:25 + 2h」且 `last_sent_day<today` 且无 `pending_delivery` 才发) | —(四元组显式声明于 `check_digest_backlog` docstring;判据=alert_digest.jsonl 中 `category=warning_batch` 条目误期,治 RCA 12-22 实例「23:00 warning→23:30 才并入摘要→错过 23:25 窗口→压到次日 23:25」;时间戳坏行按积压处理不静默;dry-run 不发不落盘;用例 `scripts/tests/test_checker_liveness_20261224.py`;机检=是(用例);复审期限:项目类——随摘要机制/窗口口径换代复审) |
> 说明:#43/#44 是**孤儿 checker**(脚本存在、能发告警,但云上无 timer/无调用方触发)——2026-10-06 #195 批2 已登记 #210;「有告警能力但从不跑」= 观察盲区,须一并纳入治理。

### 2.2 业务订阅/报告(非故障,`business` 域,应分流 — 不计入「告警面」扩张考核)

| # | 脚本 | 触发方式 / 时点 | 默认 tier | dedup window | 聚合域(建议) | 首报策略 | 缺项 |
|---|---|---|---|---|---|---|---|
| 45 | `detect_intraday_anomaly.py` | intraday_snapshot.sh(盘中) | warning(非 severe,提示性) | 86400(状态写失败分支) | `business` | **业务流** | 聚合域=业务(应分流) |
| 46 | `run_daily_brief.sh` | `trade-daily-brief.timer` 20:40 | **未声明**(`--from-prefix "[告警]"`,非 severe) | 1800 | `business` | 首报必达 | **tier 未声明(走 send() 旧行为)** |
| 47 | `gen_daily_brief.py` | trade-daily-brief 链 | **未声明**(同日 dedup) | 同日(自管) | `business` | 业务流 | tier / 聚合域未声明 |
| — | 买卖点/速递/计划等(notify.py subscribe 分支) | check_signals / brief_push 等 | subscribe(独立渠道) | 自管 | `business` | 业务流 | 归 `subscribe` tier(已独立) |

## 3. 缺项清单(汇总,供 264b/后续收口)

**A. dedup window 未声明(9 处)**:`check_s06_freshness`、`self_heal`、`verify_backup`(仅单独跑路径;#22 链内已随统一告警声明 21600)、`on_skip_notify`、`turnover_backfill_skip_notify`、`pick_repo`、`uptime_check`、`monitor_72h`、`sensenova-proxy-healthcheck`(其中 #5/#18 为自管落签、#41 主告警路径靠状态机自管)。`backup_db` 已于 2026-11-28 P0 改为四元组全声明(见 §2.1 #22)。
**B. dedup window 取值违规(=0 关死抑制,1 处)**:`check_failed_units.py`(RCA §2.2④.a 已立案 → A 包修复);其 2026-10-22 新增的 D1 通道同样用 0,但**去重由脚本自管(每连续失败段只报一次)**,属设计值而非关死抑制(见 §2.1 行 1b)。
**C. 默认 tier 未声明(走 send() 旧行为,5 处)**:`r2_upload_skip_notify`、`staticdata_backup_async`、`staticdata_sync`、`run_daily_brief`、`gen_daily_brief`。

> **A/C 判定口径(2026-10-16 复核订正,逐轴独立判)**:按「**默认告警路径**(常规、非降级、非 opt-in 的告警路径)是否显式声明」判定;**注释里提及不算声明**(旧版扫描器全文子串会把注释当声明 = 假 OK)。
> - 移出 A(2 处,dedup 实已声明):#26 `r2_upload_skip_notify`(L51 `--dedup-key ... --dedup-window 21600`)、#42 `signal_kelly_backtest`(L382/L385/L461 三处调用均已声明)。
> - 移出 C(2 处,tier 实已声明):#41 `sensenova-proxy-healthcheck`(L146 `--severe`、L125-127 `--tier warning`)、#42 `signal_kelly_backtest`(L381 `--severe`,小缺口/孤儿买为降级/opt-in 路径,不改变「默认告警路径已声明」判定)。
> - 保留入 C(守卫类告警路径确无 tier,属常规告警):#37 `staticdata_backup_async`、#38 `staticdata_sync`(其 `--severe`/`--tier info` 只覆盖失败/超阈值分支,守卫类告警路径仍走 send() 旧行为)。
> - **扫描器口径差异说明(对账 §2 复现命令 4)**:`alert_weekly_review.py --check-four-tuple` 按「脚本内**任一**真调用声明即算已声明」的**粗口径**,故 #37/#38 扫描器判 `[OK ]` 而本表判「缺 tier」(本表按告警路径细分,更严);对账时以本表为准,差异仅此 2 行。
**D. 聚合域未声明(全表)**:本项目**当前无域概念**(RCA §1.4/§4.1 C)⇒ 全表聚合域均为「建议·待对齐」,须 264b 定稿。
**E. 首报策略未声明(隐式)**:多数点靠「dedup 语义 = 首次无 key 记录即发出」隐式满足「首报必达」,但**未在代码/文档显式声明**,不满足「缺一不上线」的字面要求。
**F. 孤儿 checker 无触发链(2 处)**:`uptime_check.sh`、`monitor_72h.sh` —— 有告警能力但云上无触发(观察盲区,已登记 #210)。

> 说明:C/E 类在 264b(aggregate-budget)落地前属**已知缺口**,本表如实登记;新 checker 自本表起线后须显式声明四元组(见 §4)。F 类须在 264c 后续收口(补触发链或将「无触发」显式声明为不适用)。

## 4. review 强制落点(四元组缺失不上线)

**落点:`.claude/skills/role-reviewer/SKILL.md` 新增 §11(审查关硬门槛)+ `.claude/skills/role-implementer/SKILL.md` §0 清单新增第 9 条(实施侧前置声明)。**
选择理由与 diff 见实施报告 `docs/ops/alert-264c-governance-impl-20261015.md` §③。

## 5. 复现命令(只读)

```bash
# 1) 云上 timer 清单
ssh -i /Users/linhuichen/tdsignal.pem -4 -o ConnectTimeout=10 ubuntu@122.51.111.173 \
  'systemctl list-timers --all --no-pager; ls -1 /etc/systemd/system/trade-*.timer'
# 2) 仓内 notify.py 调用点
grep -rn "notify\.py" scripts/*.py scripts/*.sh | grep -vE "tests/|test_|notify_sent|^scripts/notify.py"
# 3) 各点四元组取值
grep -nE "\-\-tier|\-\-severe|\-\-dedup-key|\-\-dedup-window" scripts/<checker>
# 4) 一键静态扫描(四元组缺项,不执行任何脚本)
python3 scripts/alert_weekly_review.py --check-four-tuple --scripts-dir scripts
```

## 2.3 `schedule_monitor.sh` 进程内 `alert_state` 去重键清单(#309 同步,2026-10-25)

> 与 §2.1 的 `notify.py --dedup-key` 不是一层:这些键写在 monitor 自己的
> `alert_state`(每轮 seen/恢复检测),决定「同一故障跨轮只发一次 + 恢复发一次」。
> 改动键名/新增通道必须同步本表(否则 review 无法对账告警面)。
> 锚点 = 2026-10-25 `feat/fix-309-fake-ok-20261025` 仓内实测行号。

| 键 | tier | 产生条件 | 锚点 |
|---|---|---|---|
| `{task}\|unit_exit!=0\|{code}` | critical(SEVERE) | systemd 真值退出码非 0(覆盖全部 43 unit, 含 3 自监控);**systemd 真值失败的唯一权威通道** | 产生 `schedule_monitor.sh:1067`、消费于 `:1988` |
| `{task}\|unit_missed` | critical(SEVERE) | timer 的 `NextElapseUSecRealtime` 超 10min 宽限仍未触发;运行中(active/activating/reloading)不算 | `schedule_monitor.sh:1083` |
| `{label}\|failed_no_exit` | critical(SEVERE) | `is-active=failed` 但 stats 仍 0/未知(exit 通道失效兜底),只在 stats 覆盖的 label 上产生 | `schedule_monitor.sh:2232` |
| `{label}\|failed` | critical(SEVERE) | 自监控 label(如 self-heal)failed 且 unit 真值码读不到(降级告警);unit 通道**确实会登记**时让位给 `unit_exit!=0`(P2-4 合一) | `schedule_monitor.sh:2259`、defer 判据 `_unit_channel_will_register` `:2207-2216` |
| `{task}\|deploy_warn` | warning(聚合) | 日志 `deploy!=0` 而退出码/采集均为 0(P1-2 合并口径);直发 `notify.py --tier warning`,不进 SEVERE alerts | `schedule_monitor.sh:1264`、分级在 `gen_schedule_stats.py:_log_exit_evidence` |

> 一跳原则(P2-3):stats 刷新失败轮由 unit 通道报 `{task}|unit_exit!=0|{code}`;下轮
> stats 合并同一 code + `exit_source∈{systemd,ledger,ledger-stale}` 后,exit 通道跳过该行
> (`schedule_monitor.sh:_unit_channel_owns_row`,用例 `test_unit_channel_is_single_hop_across_stats_refresh`)。
> 旧日志键 `{task}|exit!=0|{code}` 仅保留给非 systemd 真值口径,不再与 unit 通道同轮双报。

### 2.3.1 恢复语义(2026-10-25 第三轮审查补)

> 为什么单列:去重键不只是「发不发」,还决定「恢复邮件会不会发」。恢复环的判据是
> **「alert_state 里 active 且本轮不在 `seen_keys_this_run` ⇒ 发已恢复」**。
> 键名迁移/通道让位时若忘了标 seen,就会发出与事实相反的恢复邮件(故障同轮还在)。
> 锚点:`schedule_monitor.sh:_migrate_unit_owned_keys`、恢复检测循环、用例
> `test_309_key_migration_20261025.py`。

1. **正常恢复**:故障消失 ⇒ 本轮该键不进 seen ⇒ 发「已恢复」并把状态改 `recovered`。
2. **键迁移(旧日志键 → unit 键,一次性)**:当 stats 行被 unit 通道接管
   (`_unit_channel_owns_row` 为真)时,`_migrate_unit_owned_keys` 把旧键
   `{task}|exit!=0|{旧code}` **标记为 seen 并静默退休**(状态 `recovered`,
   `recovery_reason=migrated_to_unit_key`;若码不同则 `superseded_by_new_code`),
   不再发恢复邮件;同轮由新键 `{task}|unit_exit!=0|{code}` 正常首报 SEVERE。
   验收用例断言「旧键 active + 新键首报」同轮 recovered 条数 = 0。
3. **有失败但本轮无事件**(如 `ledger-stale` 不发 SEVERE):新键仍必须标 seen,
   否则已 active 的新键会被误判「已恢复」;可见性由结论行标注兜底,不靠恢复邮件。
4. **只认 seen,不认时间**:恢复不看「多久没报」,只看本轮是否覆盖该键;因此每一轮
   所有仍然存在的故障都必须进 seen(新增通道时这是必查项)。

### 2.4 2026-11-30 体检第一批增补(告警域三合一)

来源:`docs/ops/healthcheck-20261130/b-alerts.md` P1-2/P1-3/P2-4、`d-frontend.md` P1-2;
落地分支 `feat/alert-batch1-20261130`。

**A. fe-err 静默跳过守卫(#1)** — `scripts/check_fe_err_stats.py`
- 四元组:**默认 tier=warning** / **dedup window=604800s(7 天)** / **聚合域=warning_batch(30min 聚合批, 同其它 warning 档)** / **首报策略=连续跳过 ≥2 个自然日才首次发,之后状态机 `warned` + dedup 双保险只发一次;恢复后清零并补一条 `[恢复]` 并入当日摘要**。
- 状态文件 `data/alerts/fe_err_skip_state.json`(按 `REPO` 环境变量落运行数据树);单测/本机默认 `--guard 0` 零副作用,生产由 `schedule_monitor.sh` 显式传 `--guard 1`。
- 键:`fe_err_unconfigured`(warning);恢复走 `[恢复]` 前缀(摘要吸收,不单独发邮件)。

**B. critical 事件恢复闭环(#6)** — `scripts/notify.py` `--recover-key`
- 语义:critical 直发时登记 open 事件(仅白名单键);生产脚本的成功路径调 `--recover-key KEY`,
  notify 只在「确有 open 事件」时补一条 `[恢复]`(交给既有 B3 恢复吸收 → 并入 23:25 当日摘要,
  **不新增 critical 邮件**);已恢复/无 open/白名单外 → noop/拒绝,不产生噪声。
- 白名单与生产者接线(源码形状守卫见 `scripts/tests/test_alert_batch1_20261130.py`):
  `failed_units_patrol`/`failed_units_patrol_escalated`(check_failed_units.py 健康轮)、
  `cloud_unit_patrol_drift`/`unit_registry_drift`(cloud_unit_patrol.sh PASS 段)、
  `deploy_r2_upload_fail`(r2_upload_async.sh 收尾)、`fund_nav_async_upload_fail`(fund_nav_upload_async.sh 成功)、
  `intraday_upload_intraday_r2_fail`/`intraday_upload_index_r2_fail`/`intraday_schedule_stats_r2_fail`(intraday_snapshot.sh)、
  `schedule_stats_r2_fail`(push_schedule_stats.sh 真上传成功)、
  `deploy_check_data_integrity_fail`(deploy.sh 收尾)、`board_etf_map_stale`(deploy.sh map 正常轮)。

**C. 摘要分片台账(#7)** — `scripts/notify.py` `_record_ledger(part=...)`
- 飞书单条 80 行/16KB 上限导致长摘要按同一 subject 分多片发送;台账新增 `part="i/n"` 字段
  (`scripts/notify.py` `_flush_digest_locked` 逐片传入)。审计时同一 subject 的多行**先看 part**:
  有 part = 同一封摘要的分片,不是重复推送;无 part 的同秒两行才是真重复候选。

### 2.5 2026-12-03 模拟交易执行链(批 3b G11/G11b)

来源:`/tmp/research-simtrade-gap-20261203.md` §3 C 组 G11/G11b;分支 `feat/sim-ledger-batch3b-20261203`。
本批**默认关闭真实通知**(`EXEC_ALERTS_ENABLED` 未置 1 时只打 `[alert][off]` 日志,不触达 notify.py;
测试用 `--notify-dry-run` 打桩),AUTO_EXEC 仍默认 false、不装 timer。

| # | 脚本 | 触发方式 / 时点 | 默认 tier | dedup window | 聚合域 | 首报策略 |
|---|---|---|---|---|---|---|
| 48 | `scripts/exec_alerts.py`(被 `nextday_exec.py`/`sim_trade_trigger.py` 调用) | 执行器 place/tail/summary 与账本 buy_fill/sell_order 的 8 类事件:`order_failed` 挂单失败 / `tail_failed` 尾盘兜底失败 / `breaker` 熔断 / `insufficient_funds` 资金不足 / `reconcile_mismatch` 对账不一致 / `price_unavailable` 实时价失败 / `compliance_stop` 合规撤单率超限停买 / **`day_unfilled` 当日买入计划未全部成交**(#426 P2-2,15:05 summary 触发) | critical(`--severe`) | 86400(键 `exec_{kind}_{date}_{etf\|all}`;`day_unfilled` 用 `exec_day_unfilled_{date}_all`,每日一封) | `exec`(建议域,264b 对齐时归 `plan` 或独立 `exec`) | 首报必达(每事件+日期+标的一条,24h 内同键抑制)。注意:`day_unfilled` 走 **notify.py 主通道直达**(调用方 `bypass_switch=True`,不受 `EXEC_ALERTS_ENABLED` 开关约束)——云上 `trade-nextday-exec@summary.service` 现置 1;bypass 是按「业务结果直达」原则设的显式例外(防未来开关变化/换环境未设),**真正静音手段=停 summary timer 或关 AUTO_EXEC**;其余 7 类仍受开关约束 |
| 49 | `scripts/check_sell_due_reminder.py` | 每日 14:50 到期卖出提醒(G11b;timer 样本见 `docs/auto-trade/executor-systemd-sample.md`,**本批不安装**;**状态更新 2026-12-04 00:00:`trade-sell-due-reminder.timer` 每日 14:50 已在云上安装**,service 未启用) | critical(`--severe`) | 86400(键 `sell_due_{date}_{etf}`) | `exec` | 首报必达(每个到期 ETF 一条);**2026-12-25 #430**:改业务结果直达(`send_custom(bypass_switch=True)`,不受 `EXEC_ALERTS_ENABLED` 约束,云上该 unit 实测 0 仍真发),静音须停 `trade-sell-due-reminder.timer` |

---
(报告完;本文件随 #264 包3 落档。生成:2026-10-15;§2.3 于 2026-10-25 #309 审查修复时同步;
§2.4 于 2026-11-30 体检第一批增补;§2.5 于 2026-12-03 批 3b 增补。)

### 2.6 2026-12-10 增补批次

| # | 脚本 | 挂载时点 | 默认 tier | dedup 窗口/键 | 聚合域 | 首报策略 |
|---|---|---|---|---|---|---|
| 50 | `r2_capacity_guard.py` | 云上 `trade-r2-capacity-guard.timer` 每日 08:07 + 20:55(2026-12-24 #429 D2 增测点,同日去重键不变) | warn 档→`--tier warning`；crit 档 / 测量失败→`--severe` | 86400s；键 `r2_capacity_{old|new}_{warn|crit}\|{自然日}`（自管状态文件 `data/alerts/r2_capacity_guard_state.json` 同日去重 + CLI dated-key 双层）；测量失败稳定键 `r2_capacity_measure_fail\|{自然日}`（L60） | R2 免费额度（按账号：老账号 2 桶合计 / 新账号单桶，十进制 GB） | 必达（发送成功才落签，未真发 rc=4 下轮重发；`notify_sent` 判真发） |
| 51 | `check_sim_trade_fills.py`（2026-12-14 #391 增补） | 云上 `trade-sim-fill-watch.timer` 每 15 分钟（已装，2026-12-25 核 active） | `--severe` 直发（成交通知走直发保即时性，替代主会话巡检；critical episode 只认白名单键，本键不产生 open 事件） | 2592000s（30 天）；键 `sim_fill_notify\|{fill_id}`（fill_id 全局唯一， 水位推进为第一层、CLI dedup 第二层）；状态文件缺/坏稳定键 `sim_fill_watch_state\|{missing\|bad_format}`、水位回退（DB 备份恢复/回滚后 max(rowid)<水位）稳定键 `sim_fill_watch_regress\|{旧水位}`、库无法判定稳定键 `sim_fill_watch_db\|unobservable`（均 6h 窗，L60 自愈重写/重置先行防吞新成交，2026-12-14 审查返修 D1） | sim_trade（模拟交易） | 必达（发送成功才推进水位，未真发 rc=4 下轮重试；`notify_sent` 判真发） |
| 52 | `upload_r2.py` `_notify_prune_alert`（2026-12-17 #393 增补，备份桶 signal-backup2 prune 删除防护/失败告警） | 随各上传命令同轮（backup_db.sh→upload-db 尾部 `upload_r2.py:6187` 三层 prune / export 链 export-guard L5 `_prune_pre_upload` / state capture 收尾），无独立 timer | critical（`severe=True` 走 notify.send()） | 21600s（6h）；稳定键 `r2_prune_{bucket}_{layer}`（对象标识入键， L60）；reason=`delete-failed`（过期 key 删除失败）/`list-failed`（LIST 失败旧 key 堆积无人知晓）/`whitelist-intersection`（待删集与不可删底线集相交=窗口参数配错/时钟漂移/判定回归，F2 返修后底线独立构造）/`over-max-per-round`（单轮待删超按层上限中止，人工复核；#393 F1 返修：pre-upload/=6000 实测日峰值 4244×1.4，其余层缺省 500） | `r2`（R2 备份桶容量/清理） | 首报必达（同 `_notify_channel_upload_fail` 家族；幂等下轮自动重试，6h 窗防轰炸） |

### 2.7 2026-12-20 每日必达清单看门狗(#407)

来源:`docs/ops/mustreach-watchdog-design-20261220.md`(主速递断发 14 交易日零告警根治);分支 `feat/mustreach-watchdog-20261220`。
**复用既有 22:35 trade-check-data-gap 挂载(甲方案),不新建 unit/timer**;告警键走 run_alerts 的 data_gap_alert_state.json 每日一发+恢复语义,**不传 notify dedup-key、不进 alert_state.json 抑制通道**(设计 §4.3,防 O1 黑洞复发)。台账不可读走独立 warn 键 `mustreach:ledger_unreadable`,不判全表缺失(L60 家族)。

| # | 脚本(checker) | 挂载时点 | 默认 tier | dedup 窗口/键 | 聚合域 | 首报策略 |
|---|---|---|---|---|---|---|
| 53 | `check_data_gap_alerts.py` `check_mustreach_deliveries`(checker 16:A1-A5 通知类) | 复用 22:35 trade-check-data-gap | A1-A4 severe / A5 warn(条件必达:signal_daily 当日有信号行才必达) | 86400s;键 `mustreach:{daily_summary_main\|daily_summary_supplement\|daily_brief\|brief_push\|signal_email}`(run_alerts 同 key 每日一发) | data-gap | 首报必达(每自然日同 key 首条必发;恢复轮自动发恢复通知) |
| 54 | `check_data_gap_alerts.py` `check_mustreach_files`(checker 17:B1-B4 前端产物;2026-12-25 P1-4 扩 B2 正文/B3 三重内容下限) | 同上 | B1/B2 日期 severe;B2 正文空/过短与 B3 全项 warn;B4 warn | 86400s;键 `mustreach:{summary_history\|daily_brief_json\|daily_brief_content\|news_digest\|lab_data}` | data-gap | 同上 |
| 55 | `check_data_gap_alerts.py` `check_mustreach_db`(checker 18:C1-C5 采集 DB 族) | 同上 | severe(外部披露类 N=2) | 86400s;键 `mustreach:{us_index\|us_futures\|gold_oil\|lhb\|a_fund_margin}` | data-gap | 同上 |
| 56 | `check_data_gap_alerts.py` `check_trade_calendar_horizon`(checker 19:交易日历前瞻余量守卫, 2026-12-23 交易日历断档根治配套, `docs/ops/trade-calendar-fix-20261223.md`) | 复用 22:35 trade-check-data-gap | 未来交易日 <30 → warn / <10 → severe(D+10 外推兜底) | 86400s;键 `data_gap:trade_cal_horizon`(warn)与 `data_gap:trade_cal_horizon_severe`(severe, 分层键防当日 warn dedup 吞掉升级) | data-gap | 同上(每自然日同 key 首条必发;补历后恢复轮自动发恢复通知) |
| 57 | `check_sim_trade_retention.py`(2026-12-24 P0-5a 接线, 来源 `docs/ops/data-patrol-inventory-20261224.md`) | `scripts/schedule_monitor.sh` 尾部: 21:30 后(备份链 21:00 热备之后)每日至多一次(alert_state 键 `sim_retention\|daily` 门控; 健康 rc=0 或告警已确认送达才落「已跑」, 未送达下轮重试) | critical(`--severe`) —— rc=1 留存/备份失败、rc=2 无法判定(R2/DB 读不到 / 检查器内部异常)都直发, 判不了≠健康 | 86400s;键 `sim_retention_fail\|{today}` / `sim_retention_unobservable\|{today}`(按自然日一条; 发送成功才由 notify.py 落窗) | `backup` | 首报必达(发送成功才落签, 未真发出下轮重试; `notify_sent` 判真发) | —(四元组全声明) |

口径备注(实施与设计的四处出入,均已在实施报告登记):①设计 §0/§3.3 写「12 项」但枚举合计 14 键,按枚举实现 14 键;②C1 美股四指数实落 `index_daily` 表(设计 §1.2 误记 daily_metric,云上实测修正);③C5 a_fund_margin 与既有 `check_fund_freshness`(N=2 warn/5 severe)按设计拍板保留双覆盖,本键 N=2 直 severe;④B2 判据按 `_trading_days_gap(meta.date, D*)>=1` 实现(字面「== D*」会因当日超前写每日误报)。

### 2.8 2026-12-24 业务数据巡逻 P0(checker 20/21/22)

来源:`docs/ops/data-patrol-inventory-20261224.md` §4.1(P0-1/2/3);分支 `feat/data-patrol-p0-20261224`。
**复用既有 22:35 trade-check-data-gap 挂载(run()/run_alerts),不新建 unit/timer**;三条纯确定性只读巡逻(不写生产数据、不调 AI),阈值全部来自**云上权威库 30 交易日实测(2026-12-24 只读核验)**。
告警键走 `data_gap_alert_state.json` 每日一发 + 恢复语义,**不传 notify dedup-key、不进 alert_state.json 抑制通道**(§2.7 同口径,防 O1 黑洞)。
**key 不带日期**(与既有 18 个 checker 一致):带日期会导致「每天 D\* 前移 ⇒ 昨日 key 本轮不活跃 ⇒ 持续故障期每天多一条伪『恢复』邮件」;被检查日期 D\*/T 写进标题/正文做追溯。**这是对 inventory §4.1 字面 key(`...|{D}`)的刻意偏离(降噪优先),已在实施报告登记。**

| # | 脚本(checker) | 挂载时点 | 默认 tier | dedup 窗口/键 | 聚合域 | 首报策略 |
|---|---|---|---|---|---|---|
| 60 | `check_data_gap_alerts.py` `check_volume_floors`(checker 20:P0-1 每日量级下限) | 复用 22:35 trade-check-data-gap | 表级 severe(etf_daily 行/accum_nav 非空、signal_daily=0行、score_daily、fund_daily_nav 行/unit_nav 非空);**index_daily 分组计数(#450):稳定组(全量−海外9只)MAX 未推进→severe;<0.82×med20(≈121)→severe 疑似塌陷;<med20(严格中位线,缺 1 项即报)→warn 稳定组缺项;海外浮动组缺项不报警**;**daily_metric 分组计数(#450):稳定组(全量−浮动5项)<0.82×med20(≈159,保底165生效→实际165)→severe 疑似塌陷;<med20(严格中位线,缺 1 项即报)→warn 稳定组缺项(浮动组缺项不报警)**;signal_daily 1-2 行→warn;ind_turn 当日 30/31→warn | 86400s;键 `data_gap:volume_floor:{etf_daily_rows\|etf_daily_accum_nav\|index_daily\|daily_metric\|ind_turn\|signal_daily\|score_daily\|fund_daily_nav_rows\|fund_daily_nav_unit_nav}`(run_alerts 每日一发) | data-gap | 首报必达(每自然日同 key 首条必发;恢复轮自动发恢复通知) |
| 61 | `check_data_gap_alerts.py` `check_homepage_core`(checker 21:P0-2 首页核心字段非空) | 同上 | severe(overview 缺失/不可解析、date!=T、len(scores)<9、today.scores<9、signals_today 非 list) | 86400s;键 `data_gap:homepage_core` | data-gap | 同上 |
| 62 | `check_data_gap_alerts.py` `check_cross_product_dates`(checker 22:P0-3 跨产物日期一致) | 同上 | severe(overview/signal_daily/score_daily/board_etf_map/industry_meta/fund_score 日期 != T;nextday_plan & kelly 快照 >1 交易日滞后或在 22:50 后仍非 T) | 86400s;键 `data_gap:cross_date:{overview\|signal_daily\|score_daily\|board_etf_map\|industry_meta\|fund_score\|nextday_plan\|kelly_snapshot}` | data-gap | 同上 |

口径备注(实施与 inventory §4.1 字面的两处刻意出入,均已在实施报告登记):①**key 不带日期**(降噪优先,理由见本节正文);②**ind_turn_sw_\* 只补「当日有数据但<31」的 partial warn**,0 行/整体停更仍由既有 checker 15 `check_ind_turn_freshness` 负责(避免同轴双报);daily_metric 总量已 severe 时不再重复报 ind_turn 子集;**③ 库不可判定告警(F2 审查建议)**:`sentiment.db`/`etf_national_team.db`/`public_fund.db` 任一缺失或查询失败 → warn 键 `data_gap:volume_floor:unreadable:{dbname}`(判不了≠健康;该库数据完整性由对应既有 checker 兜底,不静默跳过),同 86400s 每日一发+恢复。
- **2026-12-26 判据调优(#443,`feat/checker20-index-tuning-20261226`)**:`index_daily` 原单一 warn 下限 `>= max(150, 0.9×med20)` 贴边误报——12-25 22:35 实测 149(<150)报「回补未完成」,而 149 实为海外(美/欧/韩)圣诞休市的结构性正常值:拆组实测 A股+港非海外组恒定 145,海外组 4~12 浮动;近 30 交易日终态 min 149 / median 157 / max 158。改为三档:①MAX 未推进→severe(保留)②当日 < 0.82×med20(≈129)→severe「疑似塌陷」(证据锚:12-24 21:00 回补前 127 vs 当日终态 156,差 29 个≈18.5%)③当日 < max(140, 0.9×med20)(≈141)→warn「回补未完成」;149/150/157→零告警。阈值常量 `INDEX_DAILY_FLOOR_ABS`/`INDEX_DAILY_WARN_MED_MULT`/`INDEX_DAILY_SEVERE_MED_MULT` 集中定义并注释来源;self-test 新增 V2b2(130→warn)/V2i(149,150→0),V2b 改为 127→severe。只动 index 分支,其它表下限不变。
- **2026-12-26 判据调优(#447,`feat/checker20-thresholds-20261226`)**:`daily_metric` 原单一 severe 下限 190 贴边(12-25 22:35 实测 194,余量仅 4;缺 a_fund_north/cn_us_spread/hk_south/us10y + a_fund_margin[T+1 才补]5 个海外/跨境项),按 #443 同法改 warn/severe 分层:①当日 < 0.82×med20(≈163)/绝对保底 165 → severe「疑似塌陷」(真塌陷锚:21:10 turnover 回补未跑时 22:35 仅 ~158-160);②当日 < max(175, 0.9×med20≈179)→warn「回补不全」;③节假结构性下沿 194/195 不报(179 比下沿 194 低 15,彻底消除「1 抖动误报」)。近 30 交易日终态只读实测:min 195 / median 199 / max 199;去掉 5 海外项后稳定组恒定 194。常量 `DAILY_METRIC_WARN_ABS`/`DAILY_METRIC_WARN_MED_MULT`/`DAILY_METRIC_SEVERE_ABS`/`DAILY_METRIC_SEVERE_MED_MULT` 集中定义并注释来源;self-test 新增 V2m(194/195/179→0、178/165→warn、164/158→severe)/V2n(med=None 158→severe、170→warn),index 精确边界另补 V2j(128/129/140/141/142)/V2k(med=None 100→severe、130→warn)。只动 daily_metric 分支与 index 边界用例,其它表下限不变。**「A股+港/海外分组计数」方案评估结论:暂不做(数据可行:稳定组恒定 194、海外 1~5 浮动,分组可把灵敏度提到「缺任一本土 metric 即报」;但需写死 5 项海外集、随指标池演进维护,改动量与维护成本 > 当前收益,由主控拍板是否另立)**。→ 该分组方案已于 #450 立项实施(见下条)。
- **2026-12-26 分组计数升级(#450,`feat/checker20-group-count-20261226`)**:把 index_daily / daily_metric 的「全量 distinct 单/分层 floor」改为「**稳定组 = 全量 − 写死浮动组**」分组计数,解决单 floor 对「稳定组缺 1~20 项完全静默」的盲区。云上权威库近 30 交易日只读实测(20261116..20261225,`data/trade_dates.txt` 过滤交易日):①**index 海外集 9 只** `{us_dji,us_ixic,us_ndx,us_spx,dax,ftse100,cac40,nikkei225,kospi}`;稳定组(全量−海外)min 148/med 148/max 149(近 20 交易日恒 148;#443 note 记的「145」为更早口径,149 段系境内 csi_000813 于 1130 起停发,median 已自适应收敛到 148);总 157,12-25 因海外圣诞休市海外仅 1 只→总 149。②**daily_metric 浮动集 5 项** `{a_fund_margin,a_fund_north,cn_us_spread,hk_south,us10y}`(其中 **a_fund_margin 语义是境内两融、非海外**,T+1 才补、当刻恒缺,故必排除否则每天误报;按「当刻是否恒在」归组而非按地域);稳定组(全量−浮动)min=med=max=194(逐日零波动);总 199,12-25 因海外休市→195。**判据**:稳定组 `<0.82×med20(或绝对保底)` → severe 疑似塌陷;`< med20`(严格中位线)→ warn 稳定组缺项;全表 MAX(date) 未推进仍 severe(保留);浮动组缺项不计入稳定组、不报警(不得掩盖稳定组塌陷——稳定组独立计数,浮动缺失不影响其判定)。**行为变更诚实标注**:warn 档由 #447 的「<0.9×med」收紧为「< med(严格中位线,等价比例 1.0)」——稳定组按定义逐日恒定(零抖动),0.9 余量是给「含浮动抖动的总量口径」留的;分组后若仍用 0.9,「缺 1~19 项」仍静默,违背本任务「缺 1 项即报」目标;零抖动 ⇒ 严格中位线不引入误报。**已知代价**:**ind_turn_sw_\*(31)属稳定组**,故 ind_turn 缺 1 项(30/31)会同时触发「稳定组 warn(缺 1 即报)」+「ind_turn 专项 warn」两条(罕见;两者信息互补,暂不合并,若实测噪再收);ind_turn 整批缺(21:10 turnover 未跑)→稳定组从 194 掉到 163(<severe 保底 165)→**severe**(保留塌陷抓取力)。常量 `INDEX_OVERSEAS_IDS`/`INDEX_STABLE_WARN_ABS`=133/`INDEX_STABLE_SEVERE_ABS`=121/`DAILY_METRIC_FLOATING_IDS`/`DAILY_METRIC_STABLE_WARN_ABS`=175/`DAILY_METRIC_STABLE_SEVERE_ABS`=165/`STABLE_SEVERE_MED_MULT`=0.82 集中定义并注释来源与维护方法(池演进→同步增删浮动集);判据收敛于 `_stable_group_floors()`。self-test 新增 V2b/V2b2/V2i(海外 9/4/1/0 全缺静默)/V2j/V2k/V2m(缺 1=162→warn)/V2n/V2o(浮动 5/2/0 全缺静默)/V2h(双重告警显式断言);fixture 改为注入真实浮动/海外 id。**§5.3.1 三样**:①来源锚点=#447 审查建议 + 云上近 30 交易日只读实测(数字见上);②可机检=`--self-test`(CI)+ `scripts/tests/test_data_patrol_p0_20261224.py`(函数注册形状守卫);③复审期限=项目类(随 index/daily_metric 指标池组成或采集时点变更复审)。

### 2.9 2026-12-25 业务数据巡逻 P1(checker 17 内容下限 / 23 / 24 + preupload NO_RUN)

来源:`docs/ops/data-patrol-inventory-20261224.md` §4.2(P1-1/P1-4/P1-5/P1-7);分支 `feat/data-patrol-p1-20261225`(#434)。
**复用既有挂载**:checker 23/24 进 22:35 `trade-check-data-gap` 的 `run()`/`run_alerts`;P1-5 扩既有 `check_preupload_backup.py`(schedule_monitor 尾部,每 15min `--notify`);**不新建 unit/timer**。
**§5.3.1 三样**:①来源锚点=inventory §4.2 + 2026-12-25 云上只读实测(industry 31/91 三锚点;news 30 日归档 min 30/median 37.5/max 40;brief 正文 30 日 min 307/median 336/max 343;D1 score_date=20261224 + rows=28890);②可机检=`check_data_gap_alerts.py --self-test`(CI ⑨,含 Y/Z/D1 case)+ `scripts/tests/test_data_patrol_p1_20261225.py`(CI ⑧)+ `scripts/tests/test_checker_wiring_pytest.py`(CI ⑮,已登记↔挂点对账);③复审期限=项目类(随数据巡逻口径/产物 schema 变更复审)。

| # | 脚本(checker) | 挂载时点 | 默认 tier | dedup 窗口/键 | 聚合域 | 首报策略 |
|---|---|---|---|---|---|---|
| 63 | `check_data_gap_alerts.py` `check_industry_meta_volume`(checker 23:P1-1 行业/概念数量下限) | 复用 22:35 trade-check-data-gap | severe(文件缺失/不可解析、`index_ids!=31`、`concept_ids<91`) | 86400s;键 `data_gap:industry_meta_counts`(run_alerts 每日一发+恢复) | data-gap | 首报必达(每自然日同 key 首条必发;恢复轮自动发恢复通知) |
| 64 | `check_data_gap_alerts.py` `check_d1_sync_freshness`(checker 24:P1-7 D1 读回新鲜度) | 同上 | warn(`score_date` 落后 >1 交易日 = `data_gap:d1_sync:stale`;凭据/网络/零行读不到 = `data_gap:d1_sync:unobservable`) | 86400s;两键分层(run_alerts 每日一发+恢复) | data-gap | 同上 |
| 65 | `check_data_gap_alerts.py` `check_mustreach_files`(checker 17 扩内容下限:P1-4) | 同上 | B2 缺报日期仍 severe;brief 内容层 date!=T(如 T-1)、正文空/过短,与 B3 全项 = warn | 86400s;新增键 `mustreach:daily_brief_content`(warn,覆盖 date=T-1 + 正文);`mustreach:news_digest` 同键扩为 date==T + news>=5 + mtime 三重 | data-gap | 同上 |
| 66 | `check_preupload_backup.py`(P1-5 NO_RUN_UPLOADED) | schedule_monitor 尾部(每 15min `--notify`) | warning(rc 仍 0:无失败证据, 但 21:30 后当日有上传活动且 runs=0 不判健康) | 21600s(6h);稳定键 `preupload_no_run_uploaded`(不随 activity 数漂移, L60) | backup | 首报必达(发送成功才落签; 未真发下轮重试) |

口径备注(与 inventory §4.2 字面的刻意出入,均已在实施报告/自测登记):
① **P1-1 的 `last_date==T` 不重复实现** —— 已由 2026-12-24 #432 checker 22 `data_gap:cross_date:industry_meta` 覆盖;checker 23 只判数量,避免同一产物两条 severe(自测 Y1 断言两键分工)。
② **news 日期格式** 实测是 `YYYY-MM-DD`(2026-12-25 云上),judge 前统一 `_d8` 剔非数字;`str()[:8]` 会把 `2026-12-` 当日期(实施时发现并修)。
③ **D1 只判 `score_date`**,不重复判 rows(rows 一致由同步脚本导入后 count 对账);读不到走独立稳定键不静默(判不了≠健康)。
④ **日期断言口径不同(防后人误读,2026-12-25 审查补充)**:`news_digest` 与 `daily_brief` 的**内容**校验断言 `date == 当日 T`(P1-4;两者在 22:00 前已刷新,22:35 跑时当日必须已在场,否则就是停在昨天/空数组);而 mustreach B1/B2 的**缺报**判据沿用**截止 23:10 的在飞口径**(B2 相对应到日 T-1:连续 ≥1 交易日缺报才 severe)。本批对齐后的分工:`brief date=T-1` 由内容层发 `mustreach:daily_brief_content`(warn),B2 severe 仍只在 ≥2 交易日缺报时发;两者不矛盾,不要拿其中一个口径去改另一个。

### 2.10 2026-12-25 fund_score 兜底前缀陈旧根治(checker 25)

来源:`docs/ops/cf-fallback-staleness-20261225.md`(任务 #438,方案 A);分支 `feat/fund-score-dual-20261225`。
**复用既有挂载**:checker 25 进 22:35 `trade-check-data-gap` 的 `run()`/`run_alerts`,不新建 unit/timer。
**为什么既有审计抓不到**:`check_r2_consistency` 比对的是同一 R2 key 的三条到达路径(R2 直链/CF 代理/主站 rewrite),同 key 旧对象三腿恒一致通过;本项比对的是 **data/ 与 fund_score/ 两个不同前缀**的同名对象,是专门补的盲区。
**§5.3.1 三样**:①来源锚点=R2 LIST 实测(data/fund_score_top.json LastModified 2026-08-29T06:11Z + 内容 date=20260828;规范前缀 2026-12-24T10:26Z + date=20261224)+ 写侧 `_DATA_EXCLUDE_PREFIXES` 排除 fund_score 致零写入通道;②可机检=`check_data_gap_alerts.py --self-test`(case S1)+ `scripts/tests/test_438_fund_score_dual_20261225.py`(CI ⑧);③复审期限=项目类(随 fund_score 生成/上传链或前端兜底读法变更复审)。

| # | 脚本(checker) | 挂载时点 | 默认 tier | dedup 窗口/键 | 聚合域 | 首报策略 |
|---|---|---|---|---|---|---|
| 67 | `check_data_gap_alerts.py` `check_fund_score_dual`(checker 25:#438 两前缀同日对账) | 复用 22:35 trade-check-data-gap | severe(两前缀 `fund_score_top.json` date 不等);读不到/缺 date → warn | 86400s;键 `data_gap:fund_score_dual`(severe,不带日期防伪恢复)与 `data_gap:fund_score_dual:unobservable`(warn,稳定键 L60) | data-gap | 首报必达(每自然日同 key 首条必发;恢复轮自动发恢复通知) |
