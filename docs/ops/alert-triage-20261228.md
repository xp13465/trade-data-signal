# 2026-12-27 晚间邮件告警逐条排查报告(alert-triage)

> 排查窗口:2026-12-27 17:30 ~ 2026-12-28 00:30(CST,云上权威)
> 排查人:researcher agent(只读排查,零改动;云上仅 journalctl/tail/grep/cat 只读)
> 结论速览:**窗口内实际外发邮件 = 1 封**(23:30 摘要,合并 3 条);**真故障 = 0**;3 条全部为「预期内/已知问题/瞬时自愈」;**重复轰炸 = 0**(降噪机制工作正常)。

## 0. 全集口径与证据(为何只算 1 封)

- 权威台账:`/home/ubuntu/code/trade-data/data/alerts/alert_ledger.jsonl`(notify.py 单点外发台账,scripts/notify.py:821-833「记录每一封实际外发」,口径=至少一个真实渠道发出才记)。
- 实测:`2026-12-27 00:00 ~ 2026-12-28 08:50` 全窗口过滤,12-27 全天仅 1 行、12-28 至今 0 行:
  ```
  2026-12-27 23:30:52 | digest | schedule_monitor.sh | email=True feishu=True | key=alert_digest | part=1/1
  [告警·摘要] 当日合并 3 条 (deploy 1/r2 1/warning_batch 1) 12-27 23:30
  ```
- Resend API 反查不可用:config/email.json 的 password 是 restricted_api_key(401 "This API key is restricted to only send emails"),只能发送不能列举——已实测。
- 辅证:`data/alerts/alert_trend.json` 中 2026-12-27 total=0(digest 属 group=report,不计 alert 口径);`alert_daily.json`(12-28 生成)total=0。
- 周日休市:20:40 daily_brief / 20:45 brief_push 均「非交易日,跳过」(daily_brief.log / brief_push.log 原文);check_signals 最近一次运行 12-25 21:39、下一次 12-28 02:13,窗口内无运行。
- 结论:用户昨晚收到的告警邮件 = 1 封 23:30 摘要,内含 3 条合并项(下文逐条)。

## 1. 分桶汇总

| 根因桶 | 数量 | 明细 |
|---|---|---|
| 真故障(需修) | 0 | — |
| 预期内(瞬时/已知/降噪并入) | 3 | ①notifications 拉取超时(瞬时) ②schedule_stats 脱节(已知结构性,12-26 同款) ③磁盘 87%(备份瞬时峰值,已回落 77%) |
| 重复轰炸(L60 族) | 0 | 跨日重复正确并入摘要;同指纹 4h 窗正确抑制(suppression_ledger 仅 2 条记录,均为正确降噪) |

## 2. 三条合并项逐条

### 条1 [16:50][deploy] deploy 数据产物校验:仅告警级失败(不阻断)
- **来源**:backfill_metrics.sh(deploy_check_data_integrity_alertonly,backfill-evening 16:41-16:52 内)
- **失败项**(唯一):`✗[告警级] notifications: R2 拉取失败(TimeoutError): https://ss.fx8.store/data/notifications.json: The read operation timed out`
  - 日志:`/home/ubuntu/code/trade-data/data/logs/backfill_20261227_1635.log`(12-27 当天 3 个 backfill 日志中仅 16:35 这次有此失败;12-26 的告警级失败为 hsi/hstech/hscei 指数当日缺,不同签名)
- **其余校验**:board_etf_map/overview/sentiment_card/boot/intraday/alert/schedule_stats/fund_score/ad_line/a_stock/etf_index_map/signal_kelly_backtest×2/fapi_mutex/accum_nav×3/trade_sim_indices/etf_since_return 全 ✓
- **判定**:预期内——瞬时网络抖动(拉 R2 超时一次),不阻断部署;notice-budget 因「近 N 天同签名已直发过」并入摘要(12-26 同签名 deploy alertonly 已直发过,故本次并入)。
- **建议处置**:无需动作;若「notifications R2 拉取超时」在后续 backfill 反复出现,再排查 ss.fx8.store 可达性(当前无重复证据)。

### 条2 [22:27][r2] 独立上传链产物与 R2 脱节(verify-r2 兜底补传)
- **来源**:r2_upload_async.sh 21:15:09 批次的 verify-r2 对账(r2-upload-211509)
- **内容**:`⚠ 独立链产物与 R2 脱节: data/schedule_stats.json (本轮 1 个/38365 字节, 连续第 3 轮)` → 触发判据「连续≥3轮」→ 照常告警;同批 `✓ 对账完成, 自动补传 5 个`(含 schedule_stats.json + 4 个 etf_national_team 时窗错位豁免项)
  - 日志:`/home/ubuntu/code/trade-data/data/logs/r2_upload_async_20261227_211509.log`
- **根因(结构性时序错配,非数据事故)**:
  - schedule_stats.json 本地多写入方(每小时 push_schedule_stats + 16:46 backfill/update_all 等),而 R2 推送只有 push_schedule_stats 挂靠的几个任务尾部(12-27 仅 05:08、08:00 两个 log)+ verify-r2 兜底补传;
  - 16:46 backfill 更新本地后无人推 R2 → 16:51/21:15/22:39 三轮对账均脱节 → 连续计数达标 → 告警;每轮 verify 均自动补传成功,线上无实际陈旧(滞后窗口=两次对账之间);
  - 历史轨迹:12-26 21:56 同款(第 4 轮)已并入摘要;12-27 05:08(第1轮)→16:51(第2轮)→21:15(第3轮)→22:39(第4轮);12-28 05:08 又从第 1 轮重新计数——**每日循环复现**。
- **判定**:预期内(已知问题;#397 只豁免了 etf_national_team 类时窗错位,schedule_stats 未豁免,故每天 digest 里重复出现一次,属已知噪音)。
- **建议处置(根治方向)**:把 schedule_stats.json 纳入 #397 同款「时窗错位豁免」(它有独立 push 链、verify 会兜底补传),或让 update_all/backfill 尾部统一调 push_schedule_stats;现状不影响线上数据正确性。

### 条3 [23:00][warning_batch] [资源预警] 主机磁盘 使用率 87.0%
- **来源**:schedule_monitor.sh 资源巡检(RESOURCE_WARN_PCT=85.0 / RESOURCE_SEVERE_PCT=90.0,schedule_monitor.sh:3435-3436)
- **时间线**:
  - 22:30:07 首次达 87.0%(≥85)→ tier warning 入 30min 聚合 buffer(warning_dedup_state.json:first_seen 22:30:07);
  - 23:00:50 仍 87%(repeat_count=2,同指纹 4h 窗内只显示一次,不重复外发);
  - 23:00 flush_warning_batch 批发并入摘要(即 digest 第 3 条);
  - 之后回落:今晨实测 `df -h` = **77%(used 44G / 59G,free 14G)**。
- **瞬时峰值来源(时间线对齐)**:22:29 staticdata-backup-222933(rsync+R2)→ 22:39 r2-upload-223938 → 22:39-22:52 backup_db(sqlite .backup 热备副本,22:52:31 结束退出码=0)+ staticdata-backup-223943(22:39:43-22:46:06)并发叠加——备份任务运行中临时副本把盘推到 87%,22:52 backup_db 结束后释放回落。
- **判定**:预期内(备份瞬时占用,已自愈;warning 级没到 severe 90)。
- **建议处置**:无需紧急动作;可选优化——backup_db 的 .backup 热备与 staticdata rsync 错峰(目前 22:39-22:52 同窗叠加),或考虑把基线水位再压一压(当前常驻 77%,距预警线仅 8 个点,备份高峰每轮都可能触线)。

## 3. 降噪/抑制路径核对(证明无漏发无轰炸)
- `suppression_ledger.jsonl` 窗口内仅 2 条:
  - 22:27:07 verify_r2_standalone_stale(mechanism=notice_budget, rollover_digested)→ 正确并入摘要;
  - 22:45:07 host_resource_warn_主机磁盘(mechanism=dedup, 21600s 窗)→ 正确(22:30 已入队,4h 同指纹不重复)。
- 23:00 fe-err 探针:`当日最高 count=1 < 阈值 20, 不告警 (msg='test_327_p0_verify_no_real_alert')`——测试探针,未发。
- verify-r2 17:37 轮:「规模与轮次均未达告警阈值 → 仅日志, 不告警(正常偶发补传)」——正确静默。

## 4. 任务书背景线索核销
- 「22:50 settle / 22:55 export 跑旧代码」:**昨晚未跑**——12-27 为周日休市,trade-sim-trade@settle.timer / trade-simtrade-export.timer 上次运行均为 12-25(周五),下次 12-28(systemctl list-timers 实测);故**不存在「新看门狗+旧代码字段缺失」错配问题**;sim 判据 23:00 输出 `SIM_RESULT_SKIP non-trading-day(非交易日不判定, 不告警)`。
- 同理未跑(休市预期):sell-due-reminder(上次 12-25 14:50)、nextday-plan(12-25 22:30)、nextday-exec@*(12-25)、sim-reconcile timer(12-25 23:05)、check-data-gap(OnCalendar=Mon..Fri 22:35,周末不跑——unit 文件实测)。
- 17:50/22:30 两轮 update_all、20:35 intraday、22:00 public-fund-full、23:20-23:23 r2-consistency 均正常 Finished,无告警产生;schedule_monitor 全晚(20:00-23:45)每轮「OK 所有任务按计划执行,无漏跑,无退出失败; 覆盖 46/46」。
- 23:00-23:20 main 推 7b65d50b9 与窗口内告警无因果(三条产生于 16:50/22:27/22:30,均为 merge 前旧代码运行中的既有机制告警;merge 内容也未引入新看门狗判据变化)。

## 5. 已验证方法/数据源清单
- 云上权威台账 alert_ledger.jsonl(12-27 全窗口逐行)
- suppression_ledger.jsonl / warning_dedup_state.json / alert_digest_state.json / alert_digest_seen.json / alert_trend.json / alert_daily.json
- journalctl(全窗口 unit 启停 + r2/staticdata/backup 时间线)
- data/logs/:schedule_monitor_launchd.log、daily_brief.log、brief_push.log、backfill_20261227_1635.log、r2_upload_async_20261227_*.log、push_schedule_stats_*.log、check_data_gap_launchd.log
- Resend API(401 受限,反证不可用)
- 云上 live 实测:df -h(77%)、systemctl list-timers、trade-check-data-gap.timer OnCalendar
