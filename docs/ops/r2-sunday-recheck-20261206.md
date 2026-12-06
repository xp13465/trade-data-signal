# R2 gzip 切换后周日全量对账回核(2026-12-06,只读)

**残留后台任务声明**:本机(mac)有一个后台轮询进程 pid=41721(每 60s 查一次云上 21:15 趟日志的 verify 结果,结果落本机 /tmp/recheck_2115_verify_result.txt,最长 75 分钟自终止;**不写云上任何文件**,只读 ssh grep)。属任务书要求的「>60s 命令后台化+短轮询」形态,非失控任务。

## 结论:PASS(三前缀周日全量对账补传 = 0;三状态文件 encoding=gzip 不变;今日无 FAIL/状态漂移)

- **判据达成**:今天(周日)已完成 verify 段的 4 趟全量对账,verify-r2 自动补传合计 5/3/5/5 个,补传文件名单中**三前缀文件 = 0 个**;三前缀上传通道全部正常完成(无 ⚠ 失败行)。
- **无回滚必要**(docs/ops/r2-gzip-batch1-20261204.md §4 担心的「大量不一致+自动补传」形态未出现;该形态若出现才回滚)。
- 三前缀 = `lab/`(65 文件)/ `data/signal_kelly_trades_parts/`(17)/ `data/signal_kelly_trades_sdc_parts/`(17)(通道 label:lab / kelly-parts / kelly-parts-sdc,upload_r2.py `_R2_CHANNELS` L6537/6573/6576)。

---

## 步骤 1:周日全量对账任务定位(timer/unit/日志/时段/退出码)

**入口链(代码证据)**:verify-r2 不是独立 timer,嵌在 deploy 链 → `scripts/r2_upload_async.sh` 尾部:
`run_r2_upload "verify-r2" 7200 --lock-wait 6000 verify-r2`(r2_upload_async.sh L502)。
周日全量判定 = `upload_r2.py` cmd_verify_r2:`full = today_weekday == 6`(L6707;打印「模式=周日全量对账」)。今天 12-06 是周日,且 `.env` 无 `R2_NOW_OVERRIDE`/`R2_TRADESIM_GZIP` 覆写(实测 grep 无匹配)⇒ 今日 verify 全部为周日全量对账模式(代码路径确定性)。

云上 timer 相关(实测 `systemctl list-timers --all | grep -i r2`):
- `trade-r2-consistency.timer`:每日 23:20(#160 §22 三站一致性巡检),**不是** verify-r2 入口;今天 23:20 未到(上次 12-05 23:20)。
- `trade-update-all.timer`:`OnCalendar=Mon..Sat 17:50 + Sun 22:30`(周日错峰),今天 22:30 还有一趟 update_all(其 R2 异步+verify 不在本报告覆盖内)。

**今日 r2_upload_async 日志(绝对路径 + 时段 + 退出码,全部只读实测)**:
| 日志(均在 /home/ubuntu/code/trade-data/data/logs/) | 时段 | 结束行 |
|---|---|---|
| r2_upload_async_20261206_021403.log | 02:14–04:39 | `=== r2_upload_async 结束 2026-12-06 04:39:02 退出码=0 ===` |
| r2_upload_async_20261206_050836.log | 05:08–06:47 | `=== r2_upload_async 结束 2026-12-06 06:47:17 退出码=0 ===` |
| r2_upload_async_20261206_165057.log | 16:50–18:34 | `=== r2_upload_async 结束 2026-12-06 18:34:14 退出码=0 ===` |
| r2_upload_async_20261206_211514.log | 21:15 开始,报告期整趟进行中(verify 段 22:20–22:30 已完成) | 见附录(已补录) |

## 步骤 2:对账结论数字(日志原文)

四趟已完成 verify-r2 最终裁决行(日志原文逐字;第 4 趟 21:15 趟 verify 段已完成、整趟 catch-up 轮进行中,见附录):

- 02:14 趟(L 内唯一 [verify-r2] 行):
  `[verify-r2] ✓ 对账完成, 自动补传 5 个; 涉及文件名: data/etf_national_team-1m.json, data/etf_national_team-1y.json, data/etf_national_team-3m.json, data/etf_national_team-6m.json, data/schedule_stats.json`
- 05:08 趟:
  `[verify-r2] ✓ 对账完成, 自动补传 3 个; 涉及文件名: data/schedule_stats.json, data/news_digest/2026/2026-12-06.json, data/news_digest/_index.json`
- 16:50 趟:
  `[verify-r2] ✓ 对账完成, 自动补传 5 个; 涉及文件名: data/etf_national_team-1m.json, data/etf_national_team-1y.json, data/etf_national_team-3m.json, data/etf_national_team-6m.json, data/schedule_stats.json`

**三前缀计数(判据)**:
- **补传(三前缀)= 0**(三轮名单逐字核对,etf_national_team/news_digest/schedule_stats 均非三前缀文件)
- 不一致→补传明细(逐通道)= 不可得(机制性丢弃,见下);但补传名单是 verify 的最终裁决输出 ⇒ 三前缀对账通过
- 失败 = 0(三趟退出码=0;`R2交付汇总: 上传失败记录= purge失败=0`;无任何 `⚠ ... 失败/超时` 行)

**机制说明(诚实边界)**:r2_upload_async.sh L331-333 对每个通道子进程只把 tmp_log 的**最后一行非 R2_LOCK 行**镜像进主日志(`awk '!/^R2_LOCK: / {last=$0} END ...'`),verify-r2 的「模式=周日全量对账」行与逐通道明细行落在已删除的临时文件里,不可从日志反查。可复核判据 = ①最终裁决行(含补传文件名清单)②退出码 ③代码确定性(weekday==6 ⇒ full,无环境覆写)④上传侧通道结果行。

**上传侧佐证(16:50 趟,周日强制全量)**:
- `[lab] ✓ 上传完成 65/65, 耗时 103.9s (较全量少传 0 个)`(= 全量实传 65 个)
- kelly-parts / kelly-parts-sdc:域锁事件 upload-kelly-parts 持锁 92.8s、upload-kelly-parts-sdc 持锁 96.7s,无 kill 留痕;两通道各 `purged 17/17` CF 缓存清理(与 B 批文档「17 文件/通道」吻合)
- 状态文件 mode 字段 = `周日强制全量`,changed = 65/17/17(整轮全量实传,非增量)

**跨趟佐证(12-04 切换至今 8 趟,补传名单 grep 三前缀出现次数全为 0)**:
| 趟 | 整趟补传 | 三前缀文件在名单中出现 |
|---|---|---|
| 12-04 16:32 | 127 个(index/*、nav_bucket/*) | 0 |
| 12-04 18:58 | 45 个(index/csi_*、industry、a-stock 等) | 0 |
| 12-04 20:25(= lab 迁移轮:`[lab] ✓ 上传完成 65/65, 耗时 128.6s`) | 273 个(index 全量等) | 0 |
| 12-05 17:58(lab「65 个内容未变化」) | 1 个(schedule_stats) | 0 |
| 12-05 21:15 | 5 个(etf_national_team×4 + schedule_stats) | 0 |
| 12-06 02:14 | 5 个 | 0 |
| 12-06 05:08 | 3 个 | 0 |
| 12-06 16:50 | 5 个 | 0 |
| 12-06 21:15 | 5 个(etf_national_team×4 + schedule_stats) | 0 |

即:12-04 20:25 lab 通道 gzip 迁移轮(整轮重传)起,verify 对三前缀从未产生过一次补传 ⇒ 上传/verify 同走 `_channel_gzip_enabled` 同源判据生效(B 批 §5 的风险形态未发生)。

**线上取回独立第二证据(B 批 §5 观察项,云上 curl,浏览器 UA)**:
- `https://ss.fx8.store/r2/lab/lab_sim_hs300_full.json`:http=200,下载 5,308,501 字节,python json 解析 OK(顶层键 index_id/pairs)
- `https://ss.fx8.store/data/signal_kelly_trades_parts/t2026.json`:http=200;Range 尾部 64 字节与本地 21:10 版(23,983,757 字节,md5=94b70ae862caf4b99bcbe4fa5a461339,本地解析 OK)尾部 120 字节**逐字一致**(`…"持有中",1.4925,1.481,"20261130",1.477,false,"熊市·主跌",…,"low","miss"]]}}}`),头部 128 字节为合法 JSON 开头(`{"fields":["signal_date",…`)
- 更正记录:首次整文件下载 t2026.json 报「JSON 解析 FAIL(5.9MB 处)」= curl --max-time 30 超时截断假阳性(23.9MB 约需 104s),已用「头/尾合法 + 本地逐字对照」复核,非线上文件损坏。

## 步骤 3:三状态文件 encoding=gzip(实测)

路径 `/home/ubuntu/code/trade-data/data/`(state_path = STATIC_DIR.parent/data/state_name,upload_r2.py L2671;B 批文档 §3 命名 `.r2_{lab,kelly_parts,kelly_sdc}_state.json`),python3 读 JSON:

| 文件 | encoding | mtime | files |
|---|---|---|---|
| .r2_lab_state.json | **gzip** | 2026-12-06 21:17:37 | 65 |
| .r2_kelly_parts_state.json | **gzip** | 2026-12-06 18:29:19 | 17 |
| .r2_kelly_sdc_state.json | **gzip** | 2026-12-06 18:30:57 | 17 |

三个均仍为 gzip,mode=周日强制全量,无状态漂移。

## 步骤 4:R2_CHANNEL_FAIL_DEFERRED_RESOLVED 首现核查

- 定义:r2_upload_async.sh L457(通道失败记录在案 → finalize_verify 轻量对账通过 → 打结构化留痕「verify=pass … channels=$R2_FAIL; …」不发 critical;正文要素含**通道**(channels=)**失败记录**(_report/失败通道清单),符合两要素设计)。
- **今日未出现**(明确写:今日三趟日志均无该串);近 7 天乃至 20261*(10-12 月)全部 543 份 r2_upload_async 日志、以及全历史 r2_upload_async_*.log 均**无匹配** ⇒ 该串自 12-04「通道级告警延后」机制上线以来从未触发(今日三趟 R2_FAIL 均为空、未进入该分支,故无正文可核)。

## 步骤 5:异常分支(只报不修)

1. **etf_national_team-1m/-1y/-3m/-6m.json + schedule_stats.json 反复被 verify 兜底补传**(12-04 02:17 → 12-05 21:15 → 12-06 02:14 → 12-06 16:50 四趟,每趟 etf×4):这 4 个 etf 文件不在 r2_upload_async.sh 通道列表(lab/trade_sim/index/industry/public_fund/etf_score/data-large/all-data/kelly-snapshots),由独立链 etf_national_team_backfill.sh(trade-etf-national-team.timer,今天 20:07 跑过)产出;本地更新后 R2 侧靠 verify 对账兜底补传。初判= verify 兜底机制正常工作(非三前缀、与 gzip 无关,补传的是明文 data/ 通道文件);**建议动作**:人工确认 etf-national-team 链是否应自带 R2 上传(若确认「verify 兜底」即设计口径则无需动作)。
2. **12-04 大量补传事件(127/273 个,index/nav_bucket 等)**:非三前缀;初判为 12-04 当天 index 通道产物大范围变化后的 verify 兜底(三前缀零补传恰证明 gzip 判据未漂移);未深查(超本任务范围),需要可另派。
3. **verify-r2 逐通道明细不留档**(机制性只镜像最后一行):按通道审计计数无日志可查。建议(未实施,本任务只读):镜像时保留「[verify-r2] 模式=」一行即可恢复「全量/增量」可观测性。
4. 今晚 **22:30 trade-update-all(Sun 22:30)** 与 **23:20 trade-r2-consistency** 还会各跑一趟,本报告不覆盖;可复用本报告命令抽查。

## 风险与建议汇总

- 无需回滚(docs/ops/r2-gzip-batch1-20261204.md §4:回滚触发条件=大量不一致+自动补传,未发生;三前缀补传=0)。
- 主要残余风险= verify 明细不可审计(上述 3)与 etf-national-team 每日兜底依赖(上述 1),均非本批 gzip 缺陷。
- 全程只读:未改云上任何文件/代码/状态,未触发任何通知,未 sudo;云上仅 cat/ls/grep/python3-json-读/curl-GET。

---

## 附录:21:15 趟(r2_upload_async_20261206_211514.log)verify 结果

21:15 趟(r2_upload_async_20261206_211514.log)verify-r2 已完成最终裁决,**补录如下**(22:33 前后手动短轮询捕获,非后台轮询):

- **verify 最终裁决行(日志 L366,原文逐字)**:
  `[verify-r2] ✓ 对账完成, 自动补传 5 个; 涉及文件名: data/etf_national_team-1m.json, data/etf_national_team-1y.json, data/etf_national_team-3m.json, data/etf_national_team-6m.json, data/schedule_stats.json`
- **三前缀文件 = 0 个**(名单与前两趟同形态:etf_national_team×4 + schedule_stats,均非 lab/、signal_kelly_trades_parts/、signal_kelly_trades_sdc_parts/)⇒ **判据延续 PASS,今日四趟三前缀补传全为 0**。
- **verify 段时段(R2_LOCK 实测,UTC+8)**:主全局 EX 锁 acquired 22:20:23.621 → released 22:29:54.679,持锁 571.1s(约 9.5 分钟,比 16:50 趟 338s 长但仍远低于看门狗 7200s 兜底);裁决行于锁释放后写入日志。
- **整趟状态**:verify 后尚有 catch-up 轮(报告时点 upload-etf-hist 等通道在跑,进程 1931216/1962740 在册),整趟「结束」行与退出码尚未产生——verify 判据不受影响(步骤 2 判据=verify 最终裁决行名单,已齐);整趟结束后可复用本报告命令抽查退出码。
- 残留后台轮询 pid=41721 落盘条件=整趟「结束」行(预计 23:10 前自终止或落盘到 /tmp/recheck_2115_verify_result.txt),与本报告结论独立。

DONE