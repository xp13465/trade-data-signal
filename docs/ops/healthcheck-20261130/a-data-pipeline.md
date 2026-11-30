# 域 A 体检报告：数据管道与定时任务（2026-11-30）

- 执行时间：2026-11-30 08:03–08:5x（盘前）
- 对象：云上 122.51.111.173（只读 ssh，私钥 ~/tdsignal.pem）
- 方法：systemctl list-timers/--failed、journalctl（保留期 11-25 14:25 起，约 4.75 天）、systemd unit 定义、脚本日志、alert_ledger.jsonl、线上 curl GET、python sqlite3 只读 URI
- 只读确认：未改任何代码/数据/云上配置；未执行任何业务脚本；无 429 中断

## 一、问题清单

### P0（数据断供/线上不可用）
无。未发现停摆 timer、未发现漏跑（schedule_monitor 78 天 0 次漏跑）、关键产物均更新到最近交易日（11-27）。

### P1（长期失败/关键保护缺失，需尽快处理）

#### P1-1 trade-overfit-monitor 发布链长期失败（10/12 个交易日 exit=1，受保护版本备份连续缺档）
- 现象：`systemctl --failed` 唯一失败单元 = `trade-overfit-monitor.service`，自 2026-11-27 21:48:50 failed，exit status=1/FAILURE，CPU 50.7s；schedule_monitor 自 11-27 起每 15 分钟记录一条该失败。
- 证据：
  - `/home/ubuntu/code/trade-data/data/logs/overfit_monitor_launchd.log` 历次结束行退出码：11-12=0、11-13=1、11-16=1、11-17=1、11-18=1、11-19=1、11-20=0、11-23=1、11-24=1、11-25=1、11-26=1、11-27=1 → **12 个交易日 10 次失败**，当前连续失败 5 个交易日（11-23~11-27）。
  - 失败阶段全部在 R2 发布，不在计算：11-13/16/27 `UnsafeWrite: backup readback SHA256 mismatch`；11-17/26 `779s 工作预算到期(门=s3_request-backoff)`；11-18 `(门=backup_readback)`；11-19/23/24/25 `(门=old_read)`。
  - 11-27 明细：`old_read` 52.06s；protected-versions 备份上传 125.4s/86.3s/181.1s 三次重试均 `readback_empty` 后 `exhausted:true`；`[1/2][2/2] ✗ UnsafeWrite`；`共上传 0/2`；`✗ R2_UPLOAD_INCOMPLETE: stage=upload 1`；`✗ overfit 计算产物保留，发布未完成(rc=1)`。
  - 计算与预警本身正常：alert_ledger 11-25/26/27 均登记 `overfit_param_spike`（42 分）通知。
  - 主数据最终由后续 deploy 的 R2 异步上传补传：线上 `https://ssd.fx8.store/data/overfit_monitor.json` `generated_at=2026-11-27 21:40`、`content-length=6002836`（=本地 6002836）、`last-modified: Fri, 27 Nov 2026 16:07:31 GMT`（=北京时间 11-28 00:07，与 deploy_20261128_0007.log 的“触发 R2 上传(异步)”吻合）。
  - 告警面：schedule_monitor 日志含 `overfit-monitor` 行 2762 条（11-27 后 665 条）；failed_units_patrol 台账 11-27 19:15、11-27 22:00、11-29 02:45（“近 7 天出现 6 天，升级 critical”）。
- 影响：①过拟合监控产物的“受保护版本备份”在这 10 个失败日缺档（主数据靠 deploy 补传，用户可见数据不缺失）；②单元长期红，critical 告警反复；③每晚空转 8~14 分钟（CPU ~50s）后失败。
- 根因（可复核）：R2 发布段把“主文件发布 + protected-versions 备份”绑在同一 779s 预算内；备份回读空/SHA 不匹配 + old_read 慢，导致当轮无法完成，rc=1。不是计算或阈值问题。
- 建议修法：①主文件发布与受保护备份解耦：主文件先发（成功即 rc=0），备份异步独立预算/重试，备份失败降级为告警不阻断主发布；②old_read 加 ETag/元数据缓存或缩短超时；③对 5.7MB/18MB 大文件的 readback 采用分片/HEAD 重试。
- 预期收益（可量化）：未来 10 个交易日 overfit 失败 10→0；受保护备份成功率由 2/12≈17% 提升至 >95%；每晚少 8~14 分钟空转；failed_units_patrol 相关 critical 告警降为 0。

#### P1-2 fund-nav R2 异步上传反复 critical 失败（11-23/25/26/27 连续四天）
- 现象：告警台账 key `fund_nav_async_upload_fail` 累计 13 次；最近 11-23 18:59、11-25 18:16、11-26 23:33、11-27 22:53 均为 critical（邮件+飞书）。
- 证据：
  - 11-27 21:35 轮：`FAILED_FILES: 12.json, 0d.json, 15.json, 13.json, 16.json, 18.json, 17.json`（7/256）；错误类型 `readback_empty` + `connection`；`✗ upload-fund-nav 异步上传失败 rc=1`；同日 18:21 轮 18:52:53 成功。
  - 线上收敛：`nav_bucket/12.json` `last-modified` 11-27 22:59 CST、`content-length=2084832`（=本地 2084832）；`nav_bucket/0d.json` 23:15 CST、`content-length=2537778`（=本地）。
- 影响：部分基金净值 bucket 可能短暂滞后（最坏到下一次成功轮，11-26 22:20 失败后 11-27 18:21 才成功，约 20 小时窗口）；critical 邮件/飞书连续打扰。
- 根因：R2 端点间歇性 connection / protected 备份 readback_empty（与 P1-1 同族）；非业务逻辑。
- 建议修法：同日失败先自动并轮重试一次再告警；失败桶落盘清单，次日首轮优先补传；critical 改 warning（数据收敛后）。
- 预期收益：critical 告警由“连续 4 天”降到 0~1 次/周；失败桶次日 0 遗留。

### P2（有兜底/已恢复，但需跟进）

#### P2-1 mootdx 全停服 ≥8 个交易日，stock_daily 全靠 baostock 回退
- 证据：update_all 日志 11-18、19、20、23、24、25、26、27 每个工作日均出现 `⚠ 连续15只失败(阈值15)，mootdx 疑似全停服，剩余5210只改用 baostock fallback`（非交易日 11-21/22/28/29 无）。
- 11-27 结果：`fallback 5206 ok / fail 15 / processed 5221/5225 / elapsed=1625s / ABORTED(mootdx停服+baostock fallback)`；core 采集退出码 0。
- 影响：0.29%（15/5221）个股当日未补到；采集耗时拉长；baostock 负载升高。与 public_fund_daily 11-25/26 的 baostock 登录失败同源相关（相关性，未证明因果）。
- 建议：mootdx 连续失败阈值触发后自动切腾讯/新浪主源；baostock 加限流/错峰。预期：15 只失败→0，回退 1625s 段消失。

#### P2-2 public-fund-daily 11-25/26 双跑失败（baostock 网络错误），11-27 恢复
- 证据：11-25 16:20 exit=124（内部 300s 预算耗尽）、17:00 exit=2；日志原文 `baostock login failed: 10002007 网络接收错误` 重试 3/3 失败 → `[E3] sh.000300 查询失败` → `daily 失败 exit=2` → `跳过 export+deploy 避免推旧数据上线`；11-26 同样两次；11-27 成功（16:20→16:42 22 分钟、17:00→17:14 15 分钟）。
- 数据未缺：`fund_daily_nav` 逐日行数 11-18 24803 … 11-25 24558、11-26 24439、11-27 3（T+1 待周一采集，属正常）。
- 影响：11-25/26 当晚公募数据发布延迟，未丢数；exit 2 触发 schedule_monitor 失败记录。
- 建议：index_daily（baostock）与净值发布解耦，指数失败只告警不阻断 nav 导出；baostock 指数查询独立重试。

#### P2-3 数据库备份 11-27 public_fund.db R2 上传失败（备份护栏另有 agent，仅记录）
- 证据：`backup_db_20261127_2100.log`：sentiment/etf_national_team/stock_daily 成功；`✗ public_fund.db 快照/压缩/上传失败 (SSLEOFError)`；`upload_rc=1`；`verify_backup.sh 退出码=1`（告警“verify_backup 校验失败 11-27 22:44”）。11-28/29 重试成功（`upload_rc=0 verify_rc=0`）。
- 备份耗时：11-25 71 分钟、11-26 78、11-27 104、11-28 51、11-29 96；TimeoutStartSec=12600s（3.5h）有充足余量。
- 影响：11-27 单日 public_fund 的 R2 备份缺一份；本地备份 local_rc=0 正常。

### P3（观察项/噪声）

- P3-1 云上 unit 快照漂移（已恢复）：11-23~11-28 每日 exit=1，云上多 5 个 unit：`trade-sim-trade@.service` + `trade-sim-trade-{buy-fill,sell-order,settle,signal}.timer` 不在仓库快照 `docs/deploy/systemd-units-cloud-snapshot.txt`；11-29 巡检 exit=0，快照现已含 `trade-sim-trade` 10 处。期间 schedule_monitor 覆盖 47/47（含这些任务），仅“快照比对”覆盖缺失 6 天。
- P3-2 ops-monitor 投递超时噪声：4.75 天 455 次运行、30 次 exit=2（6.6%）；按天 11-25 11 次、11-26 10、11-27 4、11-29 5、11-28 0。失败均为 `delivery TimeoutError`（3 次×~5s），下一轮 `late_ack: late_ok` 证明已收到；无数据丢失。建议把 late_ack 视为成功或加大单次超时。
- P3-3 update_all 每日无效告警 `zombie_crons: scheduled_tasks.json 不存在: /home/ubuntu/code/trade-data-signal/.claude/scheduled_tasks.json`（每次运行都有）；另有每日开头 `stock_daily skip (no progress yet, run stock_daily full manually)` 前置门（属常态）。建议清理/对齐路径。
- P3-4 磁盘：`/` 59G 用 40G（70%），余 18G；logs 396M、static-site/data 1.9G。建议设 75% 清理阈值。
- P3-5 旁路 cron（非 trade 项目）：ubuntu crontab 有 2 条每小时任务 `/home/ubuntu/code/hdszf/crontab/run_job.js mtd|finalize`（恒市值助手，独立项目），日志显示按设计跳过/正常；不在 trade systemd/巡检范围内，清单完整性记录。

### 跨域线索（不展开，移交对应域）
- `signal_kelly_frozen_missing`（冻结表缺失历史信号事件）：台账 47 次；11-24 15 个 → 11-27 33 个 → 11-28/29 34 个，**数量在增长**，建议域 C/域 B 跟进（public_fund_daily.sh 触发告警）。

## 二、优化建议（带数据与预期）

1. **R2 发布拆“主文件”与“受保护备份”**（对应 P1-1/P1-2）：主文件成功即 rc=0；备份独立预算、异步重试、失败告警不阻断。预期：overfit 失败 10/12→0/10，fund-nav critical 4 天连发→0~1/周。
2. **old_read / readback 优化**：overfit 11-27 old_read 52s、备份 readback 三次 125/86/181s；加 ETag 缓存、HEAD 重试、按文件大小分片。预期：单轮发布从 8~14 分钟降至 <4 分钟。
3. **源健康探测与自动切主源**：mootdx 连续 15 只失败已 8 个交易日；自动切腾讯/新浪并给 baostock 限流。预期：15 只 0 行→0，stock_daily 回退段 1625s 消失。
4. **公募日更解耦指数依赖**：净值采集成功即导出/发布，指数 baostock 失败只降级告警。预期：11-25/26 类 exit 2 归零，避免“采集成功但整轮不发布”。
5. **调度快照自动化**：任何 unit 新增/改名同批刷新 `systemd-units-cloud-snapshot.txt`（11-23~28 的 5 unit 漂移即此）。预期：unit 漂移告警 0。
6. **清理 zombie_crons 死检查**：每次 update_all 少 1 条无效告警。
7. **磁盘预警**：70% 触发一次清理评估（logs 396M 可压缩/轮转）。

## 三、“查了没问题”项（覆盖证明）

- **51 个 trade timer 全部 enabled + active**（`systemctl list-unit-files 'trade-*.timer'` 计数 51 enabled；逐项 is-enabled/is-active 无异常）。无停摆 timer：全部 LAST/NEXT 与 OnCalendar 吻合（周中/周末/每月 1 日/15 日/每周日等），例：update-all Mon..Sat 17:50 + Sun 22:30（LAST 11-29 22:30 正确）、public-fund-daily 16:20/17:00（LAST 11-29 17:00）、pf-stage0-manager 每月 1 日（LAST 11-01）、pf-stage0-risk 每月 15 日（LAST 11-15）。
- **无漏跑**：schedule_monitor 日志 2026-09-13→2026-11-30 共 73,910 行，`漏跑 [1-9]` 0 条；覆盖 47/47（849 次），11-02 前为 43/43，与当时任务数一致。
- **update_all 流水线健康**：最近 20 次（11-10~11-29）总时长 54~82 分钟，无恶化趋势（11-10 60m、11-23 82m、11-27 62m）；systemd 每日 Finished（11-27 17:50→18:52:42，11-28 17:50→18:02，11-29 22:30→22:42）；11-27 deploy 段 18:21:14→18:34:01 exit=0，check_signals exit=0。
- **数据产物新鲜度**：static-site/data 178 个 JSON + 77 个 gz；mtime 分布 83 个 11-30（今晨 07:13-07:14）、92 个 11-27（最近交易日）、2 个 11-29、1 个 09-13。关键产物内部日期：overview 20261127（generated 11-30 07:13）、signals_today 20261127、futures 20261127、intraday 11-27、daily_brief 20261127、nextday_plan 20261127、fund_score 20261129、public_fund_summary 11-30 07:14、board_etf_map 11-30。无缺失关键文件（按真实文件名核对；concepts.json/signal_daily.json 等并非本站产物命名）。
- **唯一旧文件属设计冻结**：`kelly_loss_features.json` mtime 2026-09-13、meta.generated_at 2026-08-24，meta 明示“分位阈值=硬编码快照(scripts/loss_rules.py QTH)”，前端规则 8 依赖且未就绪时降级不拦，属静态特征快照，非漏更。
- **三站一致性抽样**：ss.fx8.store 与 ssd.fx8.store 的 /data/overview.json 均返回 date=20261127、generated_at=2026-11-30 07:13，逐字段一致（sss.sugas.site /data 返回 HTML，归域 D）。
- **基金净值无缺口**：fund_daily_nav 11-18~11-26 每日 24,439~24,904 行；11-27 仅 3 行是 T+1 待采集（周一 16:20 轮补）。
- **备份整体正常**：11-28/29 verify 结论 ✓（同源恢复 + integrity + 关键表行数），11-27 为单日异常（P2-3）。
- **告警台账 A 域键分布**（供域 B 参考）：deploy_r2_upload_fail 21、failed_units_patrol 63、cloud_unit_patrol_drift 11、fund_nav_async_upload_fail 13、overfit_param_spike 26、signal_kelly_frozen_missing 47（总台账 2404 条）。

## 四、覆盖面与限制

- 已覆盖：云上全部 51 个 trade timer 的规则/启用/最近触发；failed units；journal 失败统计（近 4.75 天）；schedule_monitor 全期（09-13 起）；update_all 最近 20 次日志与 deploy 收口；static-site/data 全量 mtime 分布 + 20 个关键产物字段；public_fund 库只读日期/行数；备份结果；线上 R2 关键对象 last-modified/size；旁路 cron。
- 限制（诚实标注）：①云上 journald 仅保留到 2026-11-25 14:25（208MB），故“近 7 天 journalctl 明细”实际只覆盖 4.75 天，7 天以上结论改用 schedule_monitor 日志（09-13 起）；②未做 DB 行级质量、告警噪声比、前端性能（属 B/C/D 域）；③R2 readback 失败根因仅定位到“发布阶段间歇性 readback 空/连接错误”，未深入 R2 账号/网关层。
