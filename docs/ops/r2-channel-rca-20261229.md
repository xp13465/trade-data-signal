# R2 上传通道质量问题根因调查报告(#462)— 2026-12-28 事件

> 调研 agent 只读调查报告,2026-12-29 完成于 worktree-agent-a60c0c786e6c95113。
> 纪律声明:全程只读(云上 ssh 只读 + 本地仓库只读 + R2 只读 HEAD/GET),未改任何代码/配置/数据;无后台任务残留。

## 0. 结论速览(四问)

| 问 | 结论 |
|---|---|
| 1 连接错误族根因 | 当天特有的跨境公网传输层劣化(HTTP 0 连接断/响应丢失,18:02-23:30 时间聚集,23:31 自愈),非 CF 官方事故、非 rate limit、非本机配置 |
| 2 readback_empty | 产生于 r2_safe_write.py 备份写回读校验(备份 key PUT 后读回空/404),12-28 实际 58 条(不是 83),全部重试自愈/恢复,零数据风险;retry 级事件告警面缺失 |
| 3 20:54「R2 可能被异源覆盖」 | 闭环:非异源、非误报、真差异。实为「自家 PUT 假成功 → state 固化假指纹 → verify 抽样发现存量缺口」;158078 有完整铁证链;告警措辞误导 |
| 4 17:04 锁等待 vs 21:58 连接 | 两族独立确认:17:04=本地锁排队(持锁者 16:32 轮大批量上传 42.7 分钟,工作量大非故障);21:58=跨境传输层;「R2 整体慢」=问题1的劣化窗口,有错误时间聚集性证据,无 CF 官方事故对应 |

**对背景事实的两处修正**(供主控同步):
- readback_empty 83 → 12-28 实际 58 条(fund_nav 18:02 轮×1 + 21:40 轮×57;对 logs 目录全部 12-28 文件全量计数);83 = 58 + overfit_monitor_launchd.log 多天历史累计 25 条(行号 4541-8410,全部落在 12-23 窗口起点 8445 行之前,即 12-22 及更早)的口径混合。
- connection 27 次与实测一致(fund_nav 22 + overfit 5)。

## 1. 问题①:连接错误族根因

### 1.1 判定:当天特有的跨境公网传输层劣化

证据链(全部实测):

1. **时间聚集性**:12-28 错误全程 18:02-23:30——fund_nav 18:02×1(fund_nav_upload_async_20261228_180225.log,readback=1+connection=1)、21:40 轮×21(..._214057.log,21:40:57-23:30:07,6180 行)、overfit 21:40×5(overfit_monitor_launchd.log 行 9179-9206,21:40:01 窗口内)。23:31 通道恢复(overfit 第二轮 23:05:19 拿锁、23:31:12 窗口 rc=0,主 5,954,650B+ext 21,373,400B 成功,两站逐字节一致)。
2. **对照当天独有**:12-27 五轮 r2_upload_async error_kind 全 0、12-26 全 0;12-25 全天仅 7 条 readback。12-28 突发 connection 22 次+readback 58 次。
3. **非 rate limit**:grep 429/rate.limit/Too Many 命中全为时间戳小数/sha256 误匹配(如 .293429、0.187429),12-28 全部上传日志零真实 429 痕迹。
4. **非 CF 官方事故**:cloudflarestatus.com history.atom 实测(云上 curl):12-28 仅有「Network Route Leak」(CF peer 路由泄露,标注影响南美,18:10 UTC=北京 12-29 02:10 已 Resolved)、TPE 维护(23:00 UTC 起)、AI Search Billing(计费展示)——无一覆盖中国↔R2 存储端点的 S3 API 面。
5. **错误形态**:HTTP 0(write unconfirmed)+ elapsed 65-142s 超时族(R2_WRITE_RETRY ... error_kind connection, elapsed_ms 65602/142079),不是 5xx/429 服务端错误——服务端正常时会返回状态码,HTTP 0=请求没到/响应没回,典型中间链路劣化。
6. **慢不只炸错**:同期正常路径显著变慢——overfit ext backup_write 739s(20.4MiB)、fund_nav 单 key backup_write 101-155s(R2_PHASE backup_write seconds 101.24/155.83)、16:32 轮上传 42.7 分钟(16:32:38-17:15:22)。
7. **本机侧无异常**:同机同窗其它出口链路正常(日志持续写入、无系统级网络错误)。

### 1.2 机制层

upload_r2.py 传输层已有重试(s3_request 耗尽传输层重试后抛 OSError/HTTPException,r2_safe_write.py docstring 2026-11-30 F1),3 次耗尽才 UnsafeWrite(write unconfirmed HTTP 0; no fallback)。overfit ext 21:40 轮 3 次耗尽 → UnsafeWrite → systemd trade-overfit-monitor.service failed(21:58:48 exit 1,CPU 1min12s)。该行为是设计内降级,只是当天重试成功率远低于平时(平时 12-25/27 单条即恢复)。

## 2. 问题②:readback_empty

### 2.1 产生点(锚点)

scripts/r2_safe_write.py(云上 trade-data-signal):
- 备份写流程:SafeWriter 先把主 key 当前内容 PUT 到 protected-versions/v1/signal-data/<key>/<sha256> 备份 key,再写主 key。
- 回读校验:PUT 备份 key 后 HEAD/GET 读回——hs==404 → skip_get(读回 404=PUT 未落地)或 GET 成功但 body 空 → error_kind=readback_empty(行 420-478,行 478 error_kind = error_kind or readback_empty)。
- 语义:备份 PUT 未落地,传输层可重试错误,与 connection 族同窗出现(双向链路都抖)。

样本(fund_nav_upload_async_20261228_214057.log):R2_WRITE_RETRY {"key": "protected-versions/v1/signal-data/nav_bucket/16.json/89321...", "attempt": 1, "error_kind": "readback_empty", "elapsed_ms": 101779}——57 条全部为 protected-versions 备份 key;主 key 上传错误为 connection 族。

### 2.2 分布(全量计数,非抽样)

12-28 全天对 logs 目录全部 12-28 文件 grep -c readback_empty:
- fund_nav 18:02 轮 1 条 + 21:40 轮 57 条 = 58 条
- overfit 12-28 三个窗口(21:40/23:05/23:31)= 0 条
- r2_upload_async 各轮 = 0 条
- 背景「83 条」= 58 + overfit_monitor_launchd.log 全文件累计 25 条(多天历史,行号 4541-8410 全在 12-23 窗口 8445 行之前)的口径混合,见 §0 修正。

### 2.3 数据风险评估:零

- 58 条全部 exhausted: false 重试后成功(日志后续无对应 UnsafeWrite readback 终态);
- 21:40 轮 FAILED_FILES(a0.json/34.json)经 nav-journal-selfheal recover-protected 全部 confirmed,主链 rc 1→0;
- readback_empty 只影响「备份副本写」这一层,数据本体在本地源+R2 主 key,备份重试成功后旧值已写入。

### 2.4 病史(非当天特有,但 12-28 密度异常)

fund_nav_upload_async.sh:43 注释:「11-23/25/26/27 R2 端点间歇性 readback_empty/connection, 每轮 256 桶里偶发 7 个失败,恢复原因多为瞬时网络」。12-25 全天 7 条 vs 12-28 单轮 57 条——密度放大 8 倍,与 connection 族同劣化窗。

### 2.5 告警面:确实缺失(该补)

现状:readback_empty/connection 的 retry 级事件零告警(只在日志);告警只在终态——3 次耗尽 UnsafeWrite 才走 _notify_channel_upload_fail 族。当天 58+27 次 retry 级事件无一告警,直到 tester 人工翻日志才发现。overfit 21:58 是唯一升级成服务级失败(有 systemd+邮件告警)的。→ 见 §6 建议。

## 3. 问题③:20:54「R2 可能被异源覆盖」告警(闭环)

### 3.1 判定:非异源、非误报、真差异——自家「PUT 假成功」缺口

告警原文(云上 /home/ubuntu/code/trade-data/data/alerts/latest.md:521-525,20:54:56):「[告警] R2 可能被异源覆盖(verify-r2 大量不一致)…本轮待核查 92 个 key(阈值 50),按现有补传流程成功 92 个…」。

92 个构成(r2_upload_async_20261228_202429.log,20:50 verify 段):etf-hist 79/101 + industry 10/102 + data-large 3/25。etf-hist 79 个含 158078-all.json、159930-all.json 等。

### 3.2 158078 完整铁证链(逐项实测)

| 时点 | 事实 | 证据 |
|---|---|---|
| 12-28 凌晨轮 | R2 上=43 根 K 线版(数据到 12-25;12-26/27 休市) | 备份桶 pre-upload/20261228/etf/158078-all.json GET 实测:3981B,md5=20ddc682ca2de4fe5096305a8d161139,ohlc len=43,last=20261225,exported_at=20261228 |
| 12-28 白天某轮(18:2x 前) | 本地 44 根版(12-28 K 线盘后入库导出)被「上传」——PUT 假成功,state 固化 44 根指纹,R2 实际未落地 | ① 18:23(10:23 UTC)轮 upload-etf-hist 通道仅 7.5s(work_seconds 7.505,待传 0 形态)=state 已=44 根指纹;② R2 实际=43 根版(21:44 备份铁证);③ state 与 R2 不一致是唯一自洽解释 |
| 20:07 轮(20:10) | 158078 被「内容未变化跳过」(不在 465 待传) | grep 158078 etf_national_team_backfill_20261228_2007.log 零命中;「待传 465/1787(其余 1322 个内容未变化跳过)」 |
| 20:50 verify | 判 158078 不一致(真差异:R2 43 根 vs 本地 44 根) | r2_upload_async_20261228_202429.log:285(79 个名单第 1 个);本地 md5=209b82ccbd1fa69b275b81c1391c5fb8(44 根,ohlc len=44,last=20261228)≠R2 旧版 20ddc682 |
| 20:50-21:00 补传 | 「自动补传 92 个」客户端视角成功,但对 158078 实际未生效 | 21:44 备份铁证:21:30 轮备份「将被覆盖 key」时,R2 上的 158078 仍是 43 根旧版(20:07 轮 158078 不在 465 名单未备份过它,此备份只能是 21:30 轮写的) |
| 21:30 轮(21:44-22:15) | fail-closed marker 全量重传 1676 个,158078 真正修复 | 2130 日志:190 行 [54/1676] ✓ 158078-all.json (1829B);R2 实测 HEAD:ETag=209b82cc==本地 md5,Last-Modified=2026-12-28T14:15:06Z(北京 22:15:06) |

非异源覆盖的四条独立证据:
1. R2 上的「旧版」就是自家凌晨轮导出上传的(exported_at=20261228、内容=自家导出格式、source 字段自家文案),无任何第三方写入痕迹;
2. 20:50 不一致的 79 个 etf 文件与 20:07 轮 465 个上传名单零交集(159048/159120/159160/159180/159201/510060/513130 等在 2007 日志全零命中)——排除「20:07 轮上传失败说」,缺口在更早轮;
3. 21:44 备份桶留有全部旧 key(pre-upload/20261228/),若真有异源写入,备份内容会包含异源字节——实测备份=自家旧版;
4. 修复后两站逐字节一致、后续 verify 一致(21:43 轮 verify etf-hist 仅剩 7/1686,均为 21:30 轮残余)。

### 3.3 机制缺口:PUT 假成功如何发生(代码锚点)

scripts/upload_r2.py(云上 trade-data-signal,main@43385b830):
- 行 2207-2214:PUT 后 verify_etag 的 HEAD 失败不判失败(「HEAD 失败不判失败,ETag 存在且不等才判失败」)——劣化期 PUT 返回 200 但服务端未落地(或 PUT 响应丢失服务器实际没收到),HEAD 再失败,客户端无从发现 → 上传「成功」;
- 行 2862 附近注释自认此窗口:「若此前某轮状态文件已记录新指纹而 kill 发生在写入后的 R2 一致性验证之前,未真正落到 R2 的文件会被判待传 0 永久跳过 → 静默缺口固化(9-23 事故:kelly-parts/sdc-parts 共 27 个 R2 缺口 --dry-run 显示待传 0)」——同一机制 12-28 再现于 etf-hist;
- 行 7690-7715:verify 抽样机制(2026-09-23 ②+2026-10-03 L6:全池均匀抽样 100,注释明写「兜本地没变但 R2 被外部覆盖存量缺口(事故 482/44)」)——本次 20:50 抽样 101 命中 79 个,正是该兜底按设计工作,把假成功存量缺口暴露出来。79% 中率说明缺口规模在数百级(抽样均匀、命中率高=池内缺口占比高,与白天轮整通道 PUT 假成功一致)。
- 行 7836-7841:verify 补传调用 _upload_glob(only_files=mismatches, verify_etag=True)——但 20:50 补传本身也在劣化窗内(158078 未生效,见铁证),且补传返回的 uploaded_keys 被丢弃、补传后不复验(「✓ 对账完成, 自动补传 92 个」是补传动作完成即报,无补传后再 HEAD 复核的闭环);
- r2_upload_async.sh 行 340-341:verify-r2 通道 tmp_log 只镜像 [verify-r2] 标记行/FAILED_FILES,[N/M] 上传明细行被剔除且 tmp_log 成功后删除——主日志无法事后审计补传明细(本次调查只能靠备份桶反推)。

### 3.4 21:43 轮再触发(125 个)说明

21:43 轮(r2_upload_async_20261228_214326.log)verify 发现 125 个(index 94 + etf-hist 7/1676 + accum-nav 17 + industry 3 + all-data 4)。成因与 20:54 同族:index 94 个=index 正主上传链(16:32 轮 42.7min 大批量 index 上传)的假成功/时窗缺口;etf-hist 7 个=21:30 轮 1676 个中的残余(21:30 轮 22:15 前后结束,verify 在 22:2x 抽样发现 7 个未落地,补传)。同根因,非新故障。

## 4. 问题④:两族独立判定 +「R2 整体慢」证据

### 4.1 17:04 锁等待 vs 21:58 连接错误(独立判定依据)

| 维度 | 17:04 锁等待超时 | 21:58 连接错误 |
|---|---|---|
| 现象 | deploy_20261228_1645.log:814「⚠ r2_upload_async 锁跳过 [handoff=queued] 锁等待超时(/tmp/trade_r2_upload_async.lock)」 | overfit ext 3 次重试全败 HTTP 0,21:58:48 rc=1,service failed |
| 层级 | 本地文件锁排队(deploy 等 r2_upload_async 全局锁 600s 超时) | 跨境传输层(HTTP 0,服务端未返回) |
| 持锁者 | 16:32 轮(r2_upload_async_20261228_163238.log):16:32:38-17:15:22 上传 lab/trade_sim/index/industry/public_fund/etf_score/data-large/all-data/kelly-snapshots 大批量,42.7 分钟,无 error_kind,结束行「等锁: 次数=1 最长=90s」 | 无持锁概念,单 key 传输 |
| 定性 | 工作量大(周一大盘数据)导致的正常排队,非故障;handoff=queued 请求进 /tmp/trade_r2_upload_async.pending,由后续轮消费(20:24 轮 consumed 失败 remaining:2,21:43 轮后消化) | 通道劣化,重试自愈/服务降级 |

两者唯一关联:都被「当天 R2 链路整体变慢」放大(16:32 轮的 42.7 分钟里正常 PUT 也慢)。

### 4.2 「R2 整体慢」假设的证据清单

支持(实测):
- 错误时间聚集(18:02-23:30 全部 connection/readback 落此窗,前后零);
- 正常路径变慢(backup_write 739s/101-155s,16:32 轮 42.7min);
- 23:31 自愈(零人工干预恢复);
- 对照日锐减(12-27/26 全 0,12-25 全天 7 条)。
不支持(排除):
- CF 官方 status 12-28 无覆盖中国↔R2 的 incident(Network Route Leak 限南美且 02:10 已 Resolved);
- 无 429(rate limit 无痕迹);
- 非本地机器故障(同机其它链路正常)。

综合定性:云主机↔R2 端点的跨境公网中间链路当天间歇性劣化(丢包/断连),CF 服务端与中国侧云主机自身均无明显异常。未验证项:中间链路具体哪一跳(需 traceroute/mtr 时段数据,事后无法重放,标「未验证」)。

## 5. 当天完整时间线(事件轴)

- 16:32:38-17:15:22 16:32 轮大批量上传 42.7min(正常完成,慢)
- 17:04:10 deploy_1645 等 r2_upload_async 锁 600s 超时 → handoff=queued(锁排队族)
- 18:02-18:03 fund_nav 18:02 轮 connection×1+readback×1(劣化窗起点)
- 18:11-19:12 18:11 轮:18:23 etf-hist 通道 7.5s(state 已=白天版指纹)→ 该轮或之前某轮的 etf-hist PUT 假成功,state 固化(158078 铁证链推断点);19:08 再跑 etf-hist;19:12 verify etf-hist 101 全一致(均匀抽样未中缺口)
- 20:07-20:16 20:07 轮:采集 1693 只 OHLC→export 1787 只→20:10:53 上传 etf-hist 增量 465(备份 465+PUT+purge 全 ✓)→ 20:16 deploy 段1 export
- 20:24-21:00 20:24 轮:pending catch-up consumed=[] remaining:2;20:50 verify 发现 92 不一致(etf 79+industry 10+data-large 3)→ 补传 92(对 158078 实际未生效)→ 20:54:56 「R2 可能被异源覆盖」告警(阈值 50)
- 21:40:57-23:30:07 fund_nav 21:40 轮:readback 57+connection 21(最重劣化窗);FAILED a0/34.json 经 selfheal recover-protected confirmed,rc 1→0
- 21:40-21:58 overfit 21:40 轮:connection 5 次,ext 3 次耗尽 → UnsafeWrite → 21:58:48 service failed(当天唯一升级终态)
- 21:30 轮(21:44 拿 etf 锁):fail-closed marker 全量 1676(备份:R2 仍是旧版铁证)→ 22:15 修复完成(158078 ETag 209b82cc 实测)
- 21:43 轮(214326):upload-etf-hist 等锁 570s 超时;verify 发现 125(index 94 为主)再触发同族告警;收尾 verify=pass
- 23:05-23:31 overfit 第二轮:skip_locked 60s 后 23:31 恢复,主+ext 上传成功 rc=0,两站逐字节一致(通道自愈)

## 6. 建议(三档)

### 必修(真实缺陷,建议按 §5.9 三验后另行派单,本报告只出建议不实施)

1. **PUT 假成功的闭环缺口**:upload_r2.py:2207-2214「PUT 后 HEAD 失败不判失败」+「state 全成功即固化」组合,在劣化窗制造 state 假指纹。方向(供方案设计,非实施):PUT 后 verify_etag 的 HEAD 失败时不能当成功——至少记「unverified」名单,下轮 verify 优先对账;或 state 写入前要求关键 key HEAD 实证。依据:9-23 kelly-parts 27 个缺口事故同机制(代码注释自认)+本次 158078 铁证。
2. **verify 补传后不复验**:7836-7841 补传完成即报「✓ 自动补传 92 个」,无补传后 HEAD 复核。本次 20:50 补传对 158078 未生效却报成功。方向:补传后对 mismatches 再做一轮 HEAD 对账,残留则告警(而不是等下一轮 verify)。
3. **readback_empty/connection retry 级事件零告警**:当天 58+27 次全静默。方向:轮级汇总(如「本轮 retry N 次」超阈值告警,带稳定 dedup key 防轰炸,同 L60 口径)。

### 建议

4. **告警措辞**:mass_mismatch 告警标题「R2 可能被异源覆盖」(upload_r2.py:7856-7878)在本次形态下误导——实际主因是自家假成功缺口。建议改为中性表述(如「verify-r2 大量不一致(待核查:可能为上传缺口/延迟/外部写入)」),避免排障方向被带偏。
5. **verify-r2 的 tmp_log 明细不留存**:340-341 行只镜像 [verify-r2] 行,[N/M] 补传明细随 tmp_log 删除,事后无法审计(本次只能靠备份桶反推)。建议 verify-r2 通道的补传明细行(N/M 摘要+成败计数)也镜像进主日志。
6. **背景数字口径**:tester 台账「readback_empty 83 条」应修正为「12-28 58 条(+overfit 多天历史累计 25 条误并)」,防后续引用放大。

### 观察(无需动作)

7. 跨境劣化窗的既有韧性已验证:传输层重试+SafeWriter 保护+fail-closed marker 全量重传+verify 抽样兜底+selfheal 恢复,当天最终数据零损失、两站一致。链路劣化本身(运营商侧)不可控,自愈机制按设计工作。
8. overfit 21:58 service failed 当晚 23:31 已自愈补传,无遗留。

## 7. 已验证方法/数据源清单

- 云上日志(只读):fund_nav_upload_async_20261228_180225/214057.log、r2_upload_async_20261228_163238/181115/193919/195406/202429/214326.log、etf_national_team_backfill_20261228_2007/2130.log、overfit_monitor_launchd.log、deploy_20261228_1645.log、alerts/latest.md
- R2 只读实测:主桶 HEAD(etf/158078-all.json 等 4 key 的 ETag/Last-Modified)、备份桶 GET(pre-upload/20261228/etf/158078-all.json、159930-all.json 全文)
- 本地数据:md5sum(static-site/data/etf/158078-all.json=209b82ccbd1fa69b275b81c1391c5fb8、159930-all.json)、data/.r2_etf_hist_state.json(state 记录 13fb8a97dccdc3c8e8776907bb40dfc1=剔除 exported_at 的 C 档指纹,_etf_hist_md5 定义 upload_r2.py:2306-2321——C 档指纹与 R2 ETag 原始 md5 两套口径各自正确,勿混淆)
- 代码(只读):upload_r2.py(2207-2214/2855-2862/7690-7715/7836-7841/7856-7878)、r2_upload_async.sh(184-310/335-341/400-470)、r2_safe_write.py(420-478)、fund_nav_upload_async.sh:43
- 外部:cloudflarestatus.com history.atom(云上 curl,12-28 三条事件全文)
- 对照统计:12-25/26/27 同链路日志 error_kind 全量计数
- 云上仓库:main@43385b830 clean;12-28 关键 commit ab4c9ade2(21:37 skip_if_same,20:24 轮运行的是 12-25 8193c32ec 版,skip 逻辑当轮未生效)

## 8. 未验证/边界如实标注

- 白天轮(17:5x-18:2x)etf-hist PUT 假成功的「确切轮次与当时 tmp_log 明细」:tmp_log 机制(成功即删)致证据缺失,158078 铁证链只能定位到「18:23 轮前某轮 state 已固化 44 根指纹 + R2 未落地」这一区间,具体哪一轮哪次 PUT 无法回放。标注:机制定性已闭环(证据充分),时点归属为推断。
- 20:50 补传 92 个中除 158078 外的 91 个是否也未生效:21:30 轮全量重传覆盖了全部 etf 对象,事后无法逐个区分;158078 为实测样本(21:44 备份)。标注:单点铁证+机制同因推断。
- 劣化链路具体网络位置(哪一跳):无时段 traceroute 数据,标「未验证」。

(报告完)
