# 域 B 告警与监控体检报告(2026-11-30)

- 体检时点:2026-11-30 08:10 CST
- 数据源(云上只读,生产权威):`/home/ubuntu/code/trade-data/data/alerts/alert_ledger.jsonl`(2404 行,2026-10-10 08:27 → 2026-11-29 23:30)、`suppression_ledger.jsonl`(10112 行)、`alert_state.json`(219 键)、`alert_trend.json`、`alert_digest.jsonl`、`latest.md`,以及 `data/logs/schedule_monitor_launchd.log`、`overfit_monitor_launchd.log`、`verify_backup_*.log`、systemd 状态。
- 统计窗口:近 30 天 = 2026-10-31 00:00 → 2026-11-29 23:30(30 个自然日;11-30 今日尚无 alert 群外发)。
- 口径说明:本文「告警」默认指 `group=alert`(飞书告警群);`group=report` 的业务日报/速递/实时信号不计入告警量,单列。噪声判定直接复用 `scripts/alert_noise_count.py`(用户 2026-10-27 拍板口径,机制噪声目标 ≤3 条/天)。

---

## 0. 结论摘要(先看这段)

1. **告警量偏高,且天天有 critical**:近 30 天 alert 群 470 条、其中 critical 272 条;**30/30 天每天至少 1 条 critical**,平均 9.1 条 critical/天、15.6 封告警邮件/天。按用户噪声尺子,331 真故障 / 139 机制噪声(29.6%),**14/30 天超出「≤3 条/天」预算**(最差 11-13 达 19 条)。
2. **去重机制本身有效**:30 天压制 10112 次、实际外发 470 条,压制:外发 ≈ 21.5:1;但 43% 压制是「同一 open event 持续存在」,说明多处故障长期不收敛。
3. **前端运行时错误监控实际未生效**:`check_fe_err_stats.py` 连续 10 天(11-20~11-29)因缺 `ERR_STATS_ADMIN_PWD/FEEDBACK_ADMIN_PASSWORD` 跳过;`.env` 中两键均不存在(计数 0)。
4. **critical 告警没有恢复闭环**:272 条 critical 对应 87 个键,**没有任何一条 `[恢复]` 外发记录**;自愈只改内部 `alert_state`,用户看不到「已恢复」。
5. **两个长期不收敛的真实故障**:`trade-overfit-monitor.service` 状态口径连续 6 天(近 7 天出现 6 天)exit=1(根因 R2 `protected-versions` 备份 readback SHA256 mismatch);preupload 备份护栏因 6 条 10-21~11-13 历史错误**永久 FAIL**,每天进 warning 摘要。
6. 已恢复/已自愈、本次「查了没问题」的:磁盘 92%→70%、ops_monitor exit=2 风暴(11-12~11-25)已停、UNIT_REGISTRY 漂移已清(48==48)、FOF 看门狗 11-18 事故已修且无复发、R2 不可达 11-29 告警+恢复 15 分钟闭环、verify_backup 11-28/29 已通过。

---

## 1. 告警量按源/级别(近 30 天事实)

### 1.1 全部外发台账(所有 group)
| tier | 条数 | 邮件通道成功 | 飞书通道成功 |
|---|---:|---:|---:|
| critical | 272 | 271 | 272 |
| notice | 955 | 189 | 955 |
| ops | 154 | 154 | 154 |
| digest | 41 | 30 | 41 |
| subscribe | 20 | 20 | 20 |
| **合计** | **1442** | **664** | **1442** |

> 台账口径说明:本表按主树 `/home/ubuntu/code/trade-data` 单台账统计(1442 行);`alert_trend.json` 为双树合计(多出 11-07 `trade-data-signal` 台账 1 条 signal_kelly critical),故其 total=471、critical 合计 273。本报告其余数字未特别说明均按主树口径。

### 1.2 只算告警群(group=alert,用户真正收到的「告警」)
- 470 条:critical 272、ops 154、notice 44;**邮件 469/470(99.8%)**。
- **按源 top**:schedule_monitor.sh 231、check_fof_backfill.py 48、r2_upload_async.sh 35、backfill_metrics.sh 33、backup_db.sh 23、overfit_monitor.sh 22、cloud_unit_patrol.sh 20、check_data_gap_alerts.sh 17、fund_nav_upload_async.sh 13、intraday_snapshot.sh 6。
- **critical 按源 top**:schedule_monitor.sh 78、check_fof_backfill.py 48、backfill_metrics.sh 32、r2_upload_async.sh 28、backup_db.sh 23、cloud_unit_patrol.sh 20、fund_nav_upload_async.sh 13。
- **critical 按键 top**:failed_units_patrol 48、FOF 看门狗 48(键 b35915029e78)、signal_kelly_frozen_missing 25、deploy_r2_upload_fail 17、fund_nav_async_upload_fail 12、cloud_unit_patrol_drift 10、unit_registry_drift 10、deploy_purge_low_freq_fail 7、intraday_upload_intraday_r2_fail 6、board_etf_map_stale 5。
- 每日 critical 条数(命令:台账按 ts 前缀统计):10-31 1;11-01 4;11-02 7;11-03 8;11-04 12;11-05 3;11-06 6;11-07 5;11-08 7;11-09 5;11-10 8;11-11 14;11-12 14;11-13 9;11-14 5;11-15 3;11-16 10;11-17 8;**11-18 59**;11-19 6;11-20 5;11-21 8;11-22 7;11-23 12;11-24 11;11-25 7;11-26 7;11-27 11;11-28 6;11-29 4。**无一天为 0。**

### 1.3 摘要(digest)层
- 30 天 41 条摘要 / 30 个自然日(即每天 1 封,部分日期多 1 条),累计并入 398 条。
- 构成:warning_batch 118、history_overwrite 55、kelly 26、data_gap 16、unit 13、recovery 11、kelly_frozen_missing 11、escalation 4、fund_nav 4、routine 4。
- **11 条重复摘要行**(11-13~11-27 每天 1 条同主题重复:一条 email=True、一条 email=False),即飞书多推一次同样的摘要(见 P2-4)。

---

## 2. 噪声比与去重有效性

### 2.1 噪声尺子(系统自带 `alert_noise_count.py`,窗口 10-31~11-29)
- 470 条 alert 群消息:**real 331(70.4%)、noise 139(29.6%)**;其中 recovery 73、repeat 51、escalation 15。
- **噪声预算(≤3 条/天):30 天里 16 天达标、14 天超预算(合计 PASS=False)**。最差:11-13 19 条、11-16 16、11-19 13、11-14 11、11-24 11、11-15 10。
- 口径提醒(诚实标注):该尺子把「恢复通知」也算机制噪声(用户规格原文如此);若把恢复当有用信息,则噪声 66 条(139-73),仍有 51 条同签名 24h 内重复 + 15 条升级提醒。

### 2.2 自愈/误报占比
- ops 事件通道:81 条 `[告警]` + 73 条 `[恢复]`,**90.1% 的 ops 告警有恢复闭环**;其中 ops_monitor exit=2 一项就占 37+37 对(74 封)。
- alert_state 终态:219 键中 recovered 213、active 3、None 3 → 内部状态层自愈率 97.3%。
- **但 critical 通道自愈不可见**:272 条 critical(87 个键)对应 `[恢复]` 行数 = **0**(命令:键集合交 `subject` 以 `[恢复]` 开头的行,交集为空)。
- 可认定的「误报/自伤」典型:①11-18 FOF 看门狗 48 条 critical 全部 09:15~21:00 发出,同一缺陷自炸(见 §6-6 L60 验证),占当日 critical 的 81%;②preupload 护栏每日 FAIL 是 10-21~11-13 历史错误的永久回放(见 P1-4);③11-14 有 1 条 critical 邮件通道失败(`email=false, feishu=true`),无补发记录。

### 2.3 去重机制有效性(压制台账 10112 行)
- 机制构成:**active(同一 open event)6468(64.0%)、dedup(窗口)2912(28.8%)、budget 510(5.0%)、domain_aggregate 145、escalation_window 51、notice_budget 20、monitor_budget 3、recurrence 2、stall_dedup 1**。
- 同一键重复次数 top 10(左=30 天压制次数,右=同期实际外发条数):

| 键 | 压制次数 | 实际外发 | 最后压制 |
|---|---:|---:|---|
| preupload_backup_fail | 1884 | 0(仅 warning→日摘要) | 11-30 08:00 |
| overfit_monitor\|unit_exit!=0\|1 | 1278 | 3(ops) | 11-30 08:00 |
| host_resource\|主机磁盘\|trade-data | 884 | 14(ops) | 11-24 01:45 |
| cloud_unit_patrol\|unit_exit!=0\|1 | 867 | 3(ops) | 11-29 08:15 |
| signal_kelly_frozen_missing | 567 | 25 | 11-28 21:14 |
| host_resource_warn_主机磁盘 | 541 | 0 | 11-25 14:15 |
| turnover_backfill\|unit_exit!=0\|124 | 530 | 2 | 11-20 21:00 |
| fof_nav_collect\|unit_exit!=0\|1 | 467 | 6 | 11-18 21:00 |
| public_fund_daily\|unit_exit!=0\|2 | 461 | 8 | 11-27 16:15 |
| overfit_monitor\|✗ R2_UPLOAD_TIMEOUT | 457+86 | 0 | 11-10/10-31 |

- 结论:去重确实在发挥作用(否则上述会变成上万封),但也暴露「长期不收敛的 open event 被 15 分钟一轮反复压制」;`active` 机制占压制 64%。

---

## 3. 恒 active / 长期挂账清单(时长按 2026-11-30 08:05 计)

| 键/对象 | 状态 | 起始 | 时长 | 证据 |
|---|---|---|---:|---|
| producer_nextday_plan\|operation | active, requires_action=true, observed_at=11-16 22:30, run_result=unknown | 11-16 22:30 | **13.4 天** | alert_state.json;消息原文「次日买入计划 R2 上传失败 rc=1 20261116」;0 条压制、无恢复 |
| overfit_monitor\|unit_exit!=0\|1 | active | 11-23 22:00 | **6.4 天** | alert_state.json;current failed unit=trade-overfit-monitor.service |
| conclusion_status\|87128913 | active,last_alerted=11-24 03:15 | 11-24 03:15 | **6.2 天** | 「状态说明」2026-11-24 起默认关闭(MONITOR_CONCLUSION_STATUS_EMAIL=1 才开),该键不会再有恢复路径,属孤儿 |
| failed_units_patrol 状态 | first_fail=11-23,consecutive_days=6,last_grade=11-29 02:45 | 11-23 | 6 天+ | `data/failed_units_patrol_state.json` |
| preupload 备份护栏 | 每日 FAIL(历史错误回放) | 历史错误 10-21 起 | 40 天 | 见 P1-4;今日 day=20261130 failed=0/landed=174 仍判 FAIL |

补充:当前(11-30)仍「天天在压制」的只有 preupload(今日 32 次)和 overfit unit exit(今日 33 次);其余开放事件已在 11-25~11-29 收敛。

---

## 4. 问题清单

### P0(无)
- 未发现「生产已坏且完全无告警」的链路。最接近的 overfit 单元失败也有 failed-unit 日巡警在报(见 P1-5)。

### P1-1 告警量与噪声超标:30/30 天有 critical、14/30 天超 ≤3 条/天预算
- **现象**:近 30 天 alert 群 470 条(9.1 critical/天、15.6 封告警邮件/天);噪声尺子 139/470=29.6% 为机制噪声,16/30 天达标、14/30 天超预算;11-18 单日 critical 59 条。
- **证据**:`alert_ledger.jsonl` 按 ts/group 统计(470/272/469 邮件);`alert_trend.json` 30 天 total 471(双树合计;本报告主树台账 470,差 1 条为 11-07 trade-data-signal 的 signal_kelly 告警)、real 331、noise 139、escalation 15;`scripts/alert_noise_count.py --date 2026-11-29 --days 30 --json` 输出 `totals.pass=False`,每日 breakdown 见 §2.1。11-18 59 条中 48 条是 FOF 看门狗(键 b35915029e78)。
- **影响**:用户每天必收 critical 邮件,真实新故障与重复回放混在一起,注意力被稀释;与用户 2026-10-27「机制噪声 0~3 条/天」的拍板口径不符。
- **根因**:①同一故障 open event 反复升级/复述(failed_units_patrol 48 条、kelly 25 条、R2 上传族 42 条);②恢复通知被计为机制噪声;③每天另有 4 条 preupload warning 进摘要缓冲,长期占摘要条目;④单个看门狗缺陷可一次灌 48 条(FOF)。
- **建议修法**:对「同一 failed-units 集合连续未变」的重复 critical 改为「首报直发 + 后续并入日摘要」;R2 上传瞬时失败族按故障域聚合;FOF 类「无法判定」首轮即带稳定 dedup(已有 L60,本次无复发)。预期:去重后端到端 critical 外发可从 272 条/30d 降到约 100~140 条/30d,超预算天数 <10 天(以实测为准,需回放台账验证)。

### P1-2 前端运行时错误监控实际未生效(连续 10 天跳过)
- **现象**:`schedule_monitor_launchd.log` 每天 23:30 打印 `[fe-err] 未配置 ERR_STATS_ADMIN_PWD/FEEDBACK_ADMIN_PASSWORD, 跳过本轮`;11-20~11-29 连续 10 天,一次都没拉取 `/api/err/stats`。
- **证据**:`grep -c '未配置 ERR_STATS_ADMIN_PWD'` = 10;日期序列 11-20..11-29;云上 `.env` 中 `ERR_STATS_ADMIN_PWD`、`FEEDBACK_ADMIN_PASSWORD` 行数均为 0;`trade-schedule-monitor.service` 的 Environment 只有 GIT_REPO/REPO/MAIN_REPO/PATH + EnvironmentFile=.env。`scripts/check_fe_err_stats.py:1-20` 明确「两者均缺则跳过本轮(不告警)」。
- **影响**:线上 JS pageerror/CSP 错误**零运行时告警**(只在上线前 main-merge 跑 playwright 控制台洁净度);前端静默崩坏只能靠用户反馈或其它哨兵。
- **根因**:新检查器上线时未注入 secret,且「缺配置跳过」是静默路径(无告警、无每日提醒)。
- **建议修法**:在云上 `.env`/unit 注入 `ERR_STATS_ADMIN_PWD`(与 worker /api/err/stats 的 X-Admin-Pwd 同源);若确实不启用,则在 schedule_monitor 里把「缺配置」降为一次性 notice 并显式登记为未覆盖项。预期:前端错误日检恢复 1 次/天,≥20 条同错误采样 24h 内出 severe(脚本设计阈值)。

### P1-3 critical 告警无恢复通知闭环(272 条 critical / 0 条 [恢复])
- **现象**:30 天所有 critical 键均无 `[恢复]` 外发;内部 `alert_state` 显示大量 recovered(213/219),但用户侧只能看到故障、看不到恢复。例:verify_backup 11-01~11-27 窗口内共 15 条 critical,11-28/29 已通过(日志「✓ 通过…integrity 逐库 ok」),但无恢复通知。
- **证据**:台账键集合 × `subject` 前缀 `[恢复]` 交集 = 0;ops 通道有 73 条恢复,说明恢复机制存在但只挂在 ops/event 通道。`alert_state.json` recovered 213、active 3。
- **影响**:用户无法判断哪天的问题已结束;易重复排查/漏关;critical 噪声只增不减。
- **根因**:critical 走 `notify --severe` 单发路径,恢复检测只在 `ops_legacy_events` 事件通道(schedule_monitor 的 event-delivery)实现;critical 键没有对应的 recovery probe。
- **建议修法**:为 critical 键补「恢复检测 → 发 [恢复]」,但**并入日摘要**(report 群)而非单独邮件,避免再加噪声;预期:每个真实事件多 1 条摘要内恢复行,直接 critical 邮件不增加。

### P1-4 preupload 备份护栏永久红:6 条历史错误每天回放,1884 次压制 0 直发
- **现象**:`check_preupload_backup.py --notify` 每 15 分钟判 FAIL,`--tier warning --dedup-key preupload_backup_fail --dedup-window 21600` → 每 6h 一条 warning,30 天压制 1884 次、直发 0 条;每天进日摘要,PASS 永不恢复。今日 08:00 日志:`PREUPLOAD_FAIL day=20261130 备份失败 failed=0 exceptions=0 copied=0 skipped=0 runs=0 landed=174; 历史未解决备份错误 [{20261021…429},{20261103…503},{20261112…429/回读缺失},{20261113…429},{20261104…EOF}]`;今日实际 failed=0、landed=174(备份对象存在)。
- **证据**:`scripts/check_preupload_backup.py` docstring「历史未解决错误…后续成功不自动解除历史错误」+ line 291 dedup 参数;`alert_digest.jsonl` 最新一条 body 即上述 6 条历史错误;suppression_ledger 1884 行均为 `tier 路径 dedup 窗 21600s 内`。
- **影响**:§25「备份先于覆盖」的唯一观测点长期红着,新发生的真失败与历史回放同签名,会被当「又是老样子」忽略;每天多 1 条 warning 进摘要(warning_batch 30 天 118 条的主要来源之一)。
- **根因**:设计上历史错误只增不减,没有「人工确认接受 / 过期 / 归档」出口。
- **建议修法**:给历史错误加「已接受(带接受人/日期/原因)+ 到期复审」状态,只有**新增**失败才 FAIL;历史事件保留可查但不参与每日判定。预期:无新增失败的日子 warning 条数从 4 条/天降到 0,摘要 warning_batch 显著下降;真新增失败重新变成唯一红点。

### P1-5 overfit 监控单元连续 6 天失败,根因 R2 protected-versions 备份 readback SHA256 mismatch
- **现象**:`trade-overfit-monitor.service` 当前 failed(`Active: failed since 2026-11-27 21:48:50`,exit=1);journal 显示 11-25/26/27 每天 21:40 跑、13~14 分钟后失败(状态口径「近 7 天出现 6 天」,11-28 缺);脚本日志:`✗ overfit_monitor.json 异常(UnsafeWrite: backup readback SHA256 mismatch)`、`✗ overfit_monitor_ext.json 异常(...)`、`R2_WRITE_RETRY … error_kind=readback_empty … exhausted=true`、`✗ overfit 计算产物保留，发布未完成(rc=1)`。`failed_units_patrol_state.json`:first_fail=11-23、consecutive_days=6、last_grade=11-29 02:45。
- **证据**:云上 `systemctl status/journalctl -u trade-overfit-monitor.service`;`data/logs/overfit_monitor_launchd.log` 相关行;`failed_units_patrol_state.json`。补充事实:R2 上 `data/overfit_monitor.json` 的 `generated_at=2026-11-27 21:40`、size=6,002,836(与云上本地产物一致),说明**主数据对象已在 R2**,失败集中发生在 protected-versions 备份的回读校验(5.7MB/18MB 大对象 readback_empty 后重试 3 次)。
- **影响**:过拟合监控单元持续失败,下一轮仍会重试;数据备份层不可信(§25);每日 failed-unit critical 持续(11-29 02:45 仍在发),今天 08:00 日志 `NOTIFY_SENT=0`(被 open event 抑制,今日尚未再发邮件)。
- **根因**:R2 备份写入后回读为空/SHA256 不符(网络瞬时?R2 一致性?readback 逻辑?),连续 3 次重试全失败;非数据计算失败。
- **建议修法**:①先查 protected-versions 备份桶 readback 路径与 5.7MB 对象一致性(可对照 11-27 前后小对象是否正常);②给「backup readback 失败」加降级:主对象已发布时记录 warning 而非整单元 exit=1(需评估 §25);③修好后 `systemctl reset-failed trade-overfit-monitor.service` 并观察周二 21:40。预期:单元恢复 success,failed-unit 日常 critical 消失,overfit 数据继续按日出新。

### P2-1 ops_monitor exit=2 风暴(已停):11-12~11-25 共 37 对告警/恢复、74 封邮件
- **现象**:`ops_monitor|unit_exit!=0|2` 30 天内 74 条(37 告警+37 恢复),从 11-12 19:15 持续到 11-25 20:00,每 15 分钟一轮;11-29 凌晨还偶发 2 次 exit=2(按 ACK 对账合同「不首报」,未再外发邮件)。
- **证据**:台账键统计;`suppression_ledger` 该键 55 次 `same open event`;当前 `trade-ops-monitor.service` 08:00 一轮 exit=0、`delivery_ok=true`、`http_status=200`、`ack_state=confirmed`。
- **影响**:已解决;历史 74 封是 30 天 critical 噪声的第三大来源。
- **根因**:新独立控制面 ops-monitor 上线期(11-12~11-25)delivery/ACK 未稳定,exit=2 反复;11-25 后稳定。
- **建议修法**:无需立即修;保留观察 1 周,若再出现 exit=2 则按 ACK 对账合同排查。

### P2-2 verify_backup 窗口内 15 次 critical(11-01~11-27),11-28/29 已通过;证据层显示 restore_status=not_verified
- **现象**:verify_backup 30 天窗口内 15 条 critical(另有 10-23、10-30 两条在窗口外;类型为校验失败/R2 下载失败/演练空间不足),11-16~11-24 几乎连续每日失败;11-28/29 日志「✓ 通过(同源恢复已验证 + integrity 逐库 ok + 关键表行数正常)」exit=0。
- **证据**:`alert_ledger` 窗口内 verify_backup 15 行;`data/logs/verify_backup_20261129_2151.log` 结论行;同日志尾部证据 JSON:`"reason":"capture_manifest_unconfigured"…"remote_coverage":"unknown","restore_status":"not_verified","status":"unknown"`。磁盘 11-24 92% severe → 当前 70%(40G/59G)、inode 7%,时间上与 verify 恢复相邻(仅相关,未证因果)。
- **影响**:备份可恢复性证明链 11-27 前长期不稳定;当前已通过,但新的 evidence 层给出 unknown/not_verified 却 exit=0,存在「校验通过但证据未知」的语义缝。
- **建议修法**:把 verify 的 evidence JSON 的 `status=unknown/restore_status=not_verified` 纳入成功判据(或至少 warning);确认 capture_manifest 配置。预期:备份恢复证明从「日志口头通过」升级为「机器可核通过」。

### P2-3 两个 stale active 事件(13.4 天 / 6.2 天)
- **现象**:`producer_nextday_plan|operation` 自 11-16 22:30 active、requires_action=true、observed_at 11-16、run_result=unknown、无恢复、0 条压制;消息是「次日买入计划 R2 上传失败 rc=1 20261116」。`conclusion_status|87128913` 自 11-24 03:15 active,而「状态说明」功能 11-24 起默认关闭。
- **影响**:未来同键的新事件可能按 `observe()` 语义复用同一事件而不新报(相同 cause);状态层长期挂红,人工核查成本。
- **建议修法**:给 producer/状态类事件加「观察超时(N 天无新观测)→ 自动关闭并留痕」;对已下线功能的相关键一次性清理。预期:active 3 → 1(仅保留 overfit 真故障)。

### P2-4 摘要重复推送:11 天每天多一条 feishu-only 重复摘要
- **现象**:11-13~11-27 有 11 对同主题摘要(同秒),一条 email=True/feishu=True、一条 email=False/feishu=True。
- **证据**:`alert_ledger.jsonl` digest 行 41 条、唯一主题 30 个、重复对 11 组(逐组 ts 相同、email 标志一真一假)。
- **影响**:每天多 1 条飞书重复摘要;不致命但属可观测噪音。
- **建议修法**:查 `flush_digest` 双调用方(schedule_monitor 与 monitor_72h 已不在云上跑,可能还有第二条 flush 路径),加 flush 锁内二次确认。预期:飞书摘要 -1 条/天。

### P3-1 1 条 critical 邮件通道失败无补发证据
- **现象**:11-14 00:29:57 `deploy_r2_upload_fail` critical `email=false, feishu=true`;30 天内唯一一条 critical 邮件失败。
- **影响**:该条只到了飞书;若用户只看邮件会漏。
- **建议**:notify 发送失败进重试队列或下一轮补发;至少写一条「渠道失败」状态供巡检消费。预期:critical 邮件到达率 271/272 → 272/272。

### P3-2 `gen_daily_brief.py` 月度费用告警无 tier/dedup
- **证据**:`scripts/gen_daily_brief.py:3046` 直接调 notify.py 只传 `--from-prefix`,无 `--tier/--dedup-key`(告警周报 `--check-four-tuple` 也标记缺项)。
- **影响**:若月度成本超 ¥20,每天最多 1 封,风险低;但属未去重告警点。
- **建议**:补 `--tier warning --dedup-key daily_brief_cost --dedup-window 86400`。

### P3-3 R2 异步上传锁跳过 52 次/30 天(notice 级,仅飞书)
- **证据**:`alert_ledger` 键 `r2_upload_async_skip:/tmp/trade_r2_upload_async.lock` 30 天 52 条 notice,最后 11-27 23:30,主题「R2上传异步锁跳过」;另有 126 次 dedup 压制。
- **影响**:锁竞争时该轮上传被跳过,若后续无补传会造成 R2 数据短暂滞后;当前 R2 一致性/时效检查未报不一致,属观察项。
- **建议**:确认跳过后的补传路径(下一轮重试/verify-r2 兜底);若为常态锁竞争,考虑缩短持锁或排队。预期:R2 数据延迟窗口 <15min,notice 量下降。

### P3-4 告警周报四元组扫描存在误报
- **证据**:11-23 周报把 `pick_repo.py`(库,不发告警)、`check_ds_resilience.py`(测试 notify,不发生产告警)、`check_failed_units.py`(dedup-window=0 是脚本自管闸门的设计)`backup_db.sh`(实有 `--tier warning --dedup-key`,见 `scripts/backup_db.sh:254/278`)标为缺项。
- **影响**:周报自检噪声,容易掩盖真缺项。
- **建议**:扫描器排除库/测试文件;对 `dedup-window=0` 读取 docstring 白名单。

---

## 5. 优化建议(按收益排序,均带可量化预期)

| # | 建议 | 预期收益(可验证) |
|---|---|---|
| 1 | 恢复 `ERR_STATS_ADMIN_PWD`/`FEEDBACK_ADMIN_PASSWORD`(P1-2) | 前端错误日检从 0 次/天 → 1 次/天;≥20 条同错误 24h 内 severe |
| 2 | preupload 历史错误加「接受/过期」状态(P1-4) | 无新错误日 warning_batch 4→0;摘要条目下降;新真失败重新可辨 |
| 3 | critical 恢复通知并入日摘要(P1-3) | 每个真实事件 1 条恢复行;critical 直发不增;用户可判断闭环 |
| 4 | failed-units 同集合重复 critical 收进摘要(P1-1) | 30 天 critical 272 → 约 100~140(需回放验证);每天 critical 邮件 9.1 → 约 4~6 |
| 5 | 修 overfit 单元 R2 backup readback + 降级(P1-5) | 单元恢复 success;failed-unit 日常 critical 消失;过拟合数据恢复按日发布 |
| 6 | stale 事件超时自动关闭(P2-3) | active 3 → 1;避免同键新故障被旧事件吞 |
| 7 | 摘要重复 flush 去重(P2-4) | 飞书摘要 -1 条/天 |
| 8 | 备份证据 unknown 纳入判据(P2-2) | restore 证明从「日志通过」→「机器可核通过」 |

---

## 6. 查了没问题(证明覆盖面,防只报坏消息)

1. **主监控心跳**:`/tmp/schedule-monitor-heartbeat.txt` mtime 2026-11-30 08:00(检查时 08:06,age<30min);`trade-check-monitor-heartbeat.timer` 每 15min,最近 07:56 成功。
2. **监控本体/自检**:`check_failed_units.py` 自巡检、巡检者存活、巡检告警送达(rc=4 独立复核)均在 schedule_monitor 内;`trade-schedule-monitor.service` 最近 08:00 正常跑完。
3. **unit 覆盖**:`check_unit_registry_drift.py` 现场跑 PASS(登记表 48 == 真实集 48 个 .service;动态 timer 51 个;rc=0);执行统计覆盖 47/47(44 业务+基础 + 3 自监控)。
4. **ops_monitor(独立控制面)**:08:00 一轮 `checks=192, delivery_ok=true, http_status=200, ack_state=confirmed`;exit=0。
5. **R2 可达性闭环**:11-29 21:30 critical(R2 直连不可达)→ 21:45 ops 告警 → 22:00 ops `[恢复]`;15~30 分钟闭环,机制有效。
6. **FOF 看门狗 L60 修复验证**:48 条「无法判定」全部在 11-18 09:15~21:00;21:00 后至 11-29 无一条复发(键 b35915029e78)。
7. **UNIT_REGISTRY 漂移**:11-28 08:27 最后一次 critical,11-29 08:30 `[恢复]`;当前 48==48,已清。
8. **磁盘/资源**:11-24 21:15 曾 92% severe;当前 `df -h` 70%(40G/59G)、inode 7%、内存 247/3719MB;host_resource 压制 11-25 后归零。
9. **备份校验现状**:11-29 `verify_backup` exit=0,同源恢复+逐库 `PRAGMA integrity_check`+关键表行数均 OK。
10. **告警通道**:alert 群 469/470 邮件成功、飞书 470/470;仅 1 条邮件失败(P3-1)。
11. **R2 主数据不陈旧(overfit)**:`https://ssd.fx8.store/data/overfit_monitor.json` HTTP 200、size 6,002,836、generated_at 2026-11-27 21:40,与云上本地产物一致。
12. **业务通知非告警**:notice 955 条中 871 条 group=report(日报/速递/盘中信号),不属告警;本报告未把它们计入噪声。

---

## 7. 覆盖面说明(查了什么/没查什么)

**已覆盖**:
- 云上生产台账(alert_ledger/suppression_ledger/alert_state/alert_trend/alert_digest/latest.md)30 天统计与逐键时间线;
- 主监控 schedule_monitor 近 2 天全量日志(每轮 15min:任务失败、漏跑、failed unit、preupload、S06、FOF、fe-err、资源、飞书 listener);
- 告警产生器清单:47 unit 执行统计 + 3 自监控 + 4 个 sim-trade 云上实例 + cloud_unit_patrol/check_unit_registry_drift/check_preupload_backup/check_s06_freshness/check_fof_backfill/check_fe_err_stats/check_data_gap/check_r2_consistency/verify_backup/host_resource/ops_monitor;
- 关键链路映射:采集(unit+数据缺口)、deploy(退出码+data integrity+版本)、R2(上传/purge/一致性/可达性)、DB+备份(backup_db+verify_backup integrity)、前端(main-merge console 哨兵 + 运行时 fe-err)、监控自身(心跳+自检+unit patrol)。

**未覆盖/边界(诚实标注)**:
- 邮件/飞书服务商侧送达率(只看本地发送结果与台账通道标记,无第三方回执);
- 告警在手机端/邮件客户端的实际展示效果(域 D 负责前端);
- 具体 R2 readback_empty 的根因(需动 R2 侧/复现,超出只读体检);
- 11-28 未在 failed_units_patrol seen_dates 中(11-28 为周六),无法据此判停摆;仅记事实;
- 业务日报/速递类 report 消息的阅读价值未评估(非告警域)。
