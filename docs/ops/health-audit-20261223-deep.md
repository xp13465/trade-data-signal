# 2026-12-23 深度体检报告（事实层，只读）

- **体检时点**：2026-12-23 21:53–22:35 CST（下列数值均为该窗口内实测；夜间任务未到点的标 WAIT）
- **范围**：A 定时任务健康 / B 数据新鲜度 / C 仿真交易链 / D R2·部署一致性 / E 本机+CI
- **方法**：云上 ssh 只读（`ubuntu@122.51.111.173`，key `/Users/linhuichen/tdsignal.pem`；所有远程命令带 timeout、未用 `-v`）；线上 curl 一律浏览器 UA；生产数据零写入、零改动。
- **结论一句话**：当前无 P0 级在线事故；**A=WARN（2 个失败单元均来自 12-22，今日主链已恢复，今晚 22:45/23:20 待重跑）**、**B=WARN（accum_nav_map 发布落后本地一日，用户三站彼此一致）**、**C=WAIT（159059 补账 fill 为 provisional，22:50 settle 待观察）**、D=WARN（静态资产/备份 PASS；nextday_plan 裸 URL 主站缓存与 R2 不一致，巡检 UA 命中旧缓存，23:20 可能误报）、E=PASS（含 1 处未提交文档改动）。
- **残留后台任务**：1 个只读公募盘点查询（task b1fiajhj0，已 kill PID 30335，exit 144，无生产影响）。

---

## 一、五域体检表

### A. 定时任务健康（云上 systemd）

| 检查项 | 判定 | 证据（命令+数字） |
|---|---|---|
| timer 总数与调度面 | PASS | `systemctl list-timers --all --no-pager` 尾部 `76 timers listed`；关键业务 timer 均有 LAST/NEXT，周/月任务（pf-stage0-nav 12-18→12-25、pf-stage0-overview 12-20→12-27、alert-weekly 12-21→12-28、etf/lof-track 12-20→12-27）周期正确 |
| 当前 failed 单元 | WARN | `systemctl --failed` = 2 个：①`trade-r2-consistency.service` 12-22 23:25 exit=1 ②`trade-sim-trade@signal.service` 12-22 22:45 exit=1。均为 12-22 遗留，今日尚未到重跑时点 |
| 今日主链任务 | PASS | `systemctl show -p Result -p ExecMainStatus` + journal：update-all 17:50 exit0（dur 2316s）、intraday 20:35 exit0（833s）、public-fund-daily 16:20 Finished + 17:00 Finished、public-fund-full 22:00 exit0（skip 无新数据）、daily-brief 20:40 exit0、brief-push 20:45 exit0、lhb 19:30 exit0、futures 21:20 exit0、s06 20:35 exit0、lab-auto 19:00 exit0、overfit 21:40→21:52 exit0（731s）、fof 21:10/21:22 exit0、ab-direction 21:15 exit0、nextday-exec place/confirm/tail/sell/summary 5 段全 success |
| 仿真/次日链今日定时段 | PASS | buy_fill 09:50 exit0、sell_order 14:55 exit0、sell-due 14:50 exit0、nextday-exec 09:15/09:45/14:57/14:58/15:05 全 success；22:45 signal / 22:50 settle / 22:55 export / 23:05 reconcile 未到点（WAIT） |
| 备份类 | PASS | `trade-backup-db` 21:00→**22:14:26 退出码=0**，日志 `local_rc=0 upload_rc=0 verify_rc=0`（含 R2 恢复演练）；`staticdata_backup_async` 21:38→21:58 完成，large-json 上传 1313/1313，git push `3e5416ad..2b8e6767`；R2 capacity guard 08:07 EXIT=0 |
| 双 OnCalendar 解释 | PASS | `systemctl cat`：public-fund-daily = 16:20 + 17:00；lhb = 18:50 + 19:30；public-fund-estimation = 10:00/11:00/13:30/14:30。故 LAST 17:00/19:30 属正常第二时点，不是“未按时跑” |
| 22:30 次日计划 | PASS | `trade-nextday-plan` 22:30:00 启动，22:30:07 已重写 `nextday_plan.json`（date=20261223 / next=20261224 / plan_len=0，即 12-24 无买入计划）；Result=success ExecMainStatus=0 |
| 今晚待跑（WAIT） | WAIT | 22:35 check-data-gap、22:45 sim signal、22:50 sim settle、22:55 simtrade-export、23:05 sim-reconcile、23:20 r2-consistency |

**最近 5 天失败/异常任务清单（journalctl --since "5 days ago" 实测）**

| 时间 | 单元 | 现象 | 证据/根因 | 当前状态 |
|---|---|---|---|---|
| 12-18 22:16:50 | trade-turnover-backfill | exit=1 | journal 显示 notify 域告警 `turnover_backfill_fail`，后几天运行恢复 exit0 | 今日 21:10 仍在运行（正常长任务） |
| 12-19 21:45 / 12-21 21:45 / 12-22 15:15、20:30、21:00、22:00、22:15、22:30、22:45 | trade-ops-monitor | exit=2 INVALIDARGUMENT | 采集本身 `checks=194` 正常，`delivery_ok=false`：HTTP 投递 3 次 `TimeoutError`，`elapsed_ms=15533`，`attempt_deadline_exceeded=true` | 今日 00:00–22:15 每 15min 全部 `Finished`，已恢复 |
| 12-21 22:04 / 12-22 22:04 | trade-overfit-monitor | exit=1 | 日志 `R2_WRITE_RETRY ... error_kind=readback_empty`, `exhausted=true`；另有 `GET data/overfit_monitor.json ... Network is unreachable` | 今日 21:52 Finished exit0，已恢复 |
| 12-22 22:45 | trade-sim-trade@signal | exit=1 | event 审计原文：`sim_trade_trigger.py:492 交易日历不足(无法计算 20261222 的 D+10 卖出日)`；`trade_dates.txt` 当时只到 2026-12-31 | 已由 #415 修（10:38 补到 2027-12-31，9040 行）；#416 于 12-23 17:31/17:35 人工补账；今晚 22:45 定时段为首次实战观察点 |
| 12-22 23:25 | trade-r2-consistency | exit=1 | 日志：`accum_nav_map R2=20261221 vs MAIN=20261222`（R2≠MAIN / CF≠MAIN），已发 email+feishu severe 告警（`r2_consistency_fail`） | 今日 21:53 实测 R2/CF/MAIN 三站同值（均为 20261222），但本地已到 20261223；今晚 23:20 重跑待观察 |

### B. 数据新鲜度（云上 `static-site/data` + 线上）

| 数据产物 | 判定 | 证据（mtime/字段/校验） |
|---|---|---|
| overview.json | PASS | 云上本地 mtime 22:03:02、size 2,627,594；`date=20261223`、`collected_at=20261223 21:38:54`、`signals_today=597`、`scores=11 项`；线上 R2/CF/MAIN 三腿同 md5 `5eac0fa255ca6441a1101c1241b6abc4` |
| board_etf_map.json | WARN | 本地 mtime 22:16:07、size 682,124；发布面（R2/CF/MAIN）size 682,950、md5 `a85bf60a…`，**发布落后一次重生成**；`_meta.date=20261223`；空容器 40/147 = **27.2%**（阈值 <30% 为 PASS，但接近阈值）；`_meta.source` 注明“东财主源失败，新浪+腾讯兜底” |
| concepts（industry-all-concepts.json） | PASS | 本地 mtime 20:38:01、size 33,165,197、md5 `0c830c55…`；R2 直链 size/md5 完全一致；CF 腿 Content-Length 同为 33,165,197（整包 33MB 从本机 curl 300s 只到 32.96MB，rc=28，属客户端截断，不判内容不一致） |
| intraday_snapshot.json | PASS | `collected_at=2026-12-23T20:35:01`、`is_closed=true`、`label=收盘快照`、`prev_trading_day=20261222`；17 indices / 31 industries / 27 concepts / 13 us_futures / 15 global_realtime；R2/CF/MAIN md5 同 `4fff78bc…` |
| nextday_plan.json | PASS（22:30 已换代） | 21:53 快照：mtime 2026-12-22 22:30:04、size 333、`date=20261222`、next=20261223、plan 1 条（159059）；当时 R2/CF/MAIN md5 同 `389e8b7b…`。**22:30:07 已生成下一日计划**：size 246、`date=20261223`、`next_trading_day=20261224`、`plan_len=0`（明日无买入计划）；新文件 R2 上传待管线推进 |
| accum_nav_map.json | WARN | 本地 mtime 22:19:12、size 27,878,105，`510060` 最新 20261223=1.7349（269→270 日）、`589990` 20261223=1.2466；发布面 R2/CF/MAIN Content-Length 均 **27,856,695**，末尾仍 `20261222`；`upload-accum-nav` 进程已结束但地图对象未更新（12-23 版未发布） |
| nav_bucket | PASS | 目录与 `ff.json/fe.json` mtime 均为 2026-12-23 18:00 |
| ind_flow（daily_metric 表） | PASS | `SELECT max(date) FROM daily_metric` = `20261223`；`ind_flow_sw_%` 今日 **31 行**、昨日 31 行；今日指标总行 **196** |
| 公募净值 | PASS | `fund_daily_nav`：12-21 26,431 行、12-22 26,413 行、12-23 **7 行**（当日早发布的部分基金；公募净值常态 T+1 采齐）；public_fund.db 3,691,667,456B |
| 公募盘中估值 | INFO | `fund_estimation_nav` 0 行；日志原文“天天基金实时估值已下线(2026-09)，优雅降级返回0”，4 个 timer/日仍空转 |
| 每日简报 | PASS | `daily_brief.json generated_at=2026-12-23 20:40:01`；`brief_push` feishu=True；email=0/0、webhook=0/0（订阅者 0 人） |
| deploy 数据完整性闸门 | PASS | `deploy_20261223_2130.log`：`[integrity-summary] ok=46, warn=0, fail_total=0, blocking_fails=[]`；`accum_nav_map_fresh 最新 nav 日期=20261223 滞后0交易日`、`accum_nav_split_consistency 1780/1780 逐位一致` |

### C. 仿真交易链（`data/sim_trade.db`，只读）

**库规模**：`sim_trade_signal=7`、`sim_trade_order=13`、`sim_trade_fill=20`、`sim_trade_event=135`、`sim_trade_trigger=31`；库文件 245,760B，mtime 12-23 17:37。

| 业务日 | 信号 | 订单 | 成交 | 结算状态 |
|---|---|---|---|---|
| 12-17（四） | 0 | 0 | 0 | settle 0（run log） |
| 12-18（五） | 0 | 0 | 0 | settle 0 |
| 12-19/20（周末） | — | — | — | 无 timer |
| 12-21（一） | 0 | 0 | 0 | settle 0 |
| 12-22（二） | 定时 22:45 **exit=1（日历断档）**，17:31 人工补录 1 条（159059） | 0（当日） | 0 | settle 22:50 执行 0 笔；日志“交易日历不足，无法计算 20261222 D+10 卖出日” |
| 12-23（三） | 0；22:30 已生成 12-24 计划（plan_len=0，明日无买入信号），22:45 定时 signal 待跑 | 1（159059，order `d83b3558…`，created 17:31:30，initial_status=submitted） | 1 provisional（fill `15d6daa6…`，09:50，intraday 0.989，10100 股，gross 9995.0） | settle 22:50 **待观察** |

**159059 补账链（C 域重点）**
- signal：`71d1f2ca4916e35f34afd76ca7ff2119`，signal_date=20261222，exec_date=20261223，sell_due_date=**20270106**（D+10 已可算），amount=10000，track_score=79.9。
- trigger：12-23 17:31:30 `buy_fill` error `engine_data_missing`（首次 bar 拉取失败）→ 17:35:15 `buy_fill` filled，`price_kind=intraday`、`price_ref=0.989`、bar=[low 0.989, high 0.990]、`price_source=bars_json`、feasibility ok。
- 审计事件：`manual_backfill`，备份 `/home/ubuntu/backups/sim-backfill-20261223/`（sim_trade.db md5 `e113a580f6617fca6cf383c03fca3a1f`，mock_broker.json md5 `53c84d59b5c2e83a3b5dcd02e52605ae`），恢复命令与 bar 说明完整。
- 判定：**WAIT（待观察）**——查询时点 22:26 早于 22:50 settle；fill 仍 `provisional`。若 22:50 settle 成功即升 confirmed。22:30 生成的 12-24 计划为空（plan_len=0），明日无新增买入信号，159059 的卖出日为 20270106。
- 代码侧复核：云上 `scripts/sim_trade_trigger.py:694 bars_datalen_for(..., anchor_date)` 已含 G1 锚定动作日逻辑（main `ee40ffeb6` 已同步）；#418/#419 修复在位，12-24 09:50 新买入路径为下一个观察点。
- 对账：`sim-reconcile` 12-22 23:05 exit0（`matched=0/mismatch=0`，position_check_mock=1）；今晚 23:05 待跑。

### D. R2/部署一致性

| 检查项 | 判定 | 证据 |
|---|---|---|
| 构建/版本串 | PASS | 三站 `__build.json` 均 `build_id=20261222-a693`、`built_at=2026-12-22T22:40:13`；云上源码 `__build.json` 同值；`index.html` 引用 `app.min.js?v=20261222` / `lab.min.js?v=20261222`；`sw.js CACHE_VERSION='v6-20261222-a693'` |
| 前端展示层上线 | PASS | 线上三站 `app.min.js` size=1,123,930、md5=`3229dd7f8da07de125cc4ffeb96d42f6`，与云上源码 md5 完全一致；线上 sss/s 的 index.html md5=`1bf908873…` 与源码一致；ss.fx8.store index 仅多一段 Cloudflare 注入脚本（diff 单行，内容差集=0） |
| 三站数据同值（§22，21:53 快照） | PASS | 四文件三腿（R2 直链 / CF r2-proxy / MAIN）md5 完全相同：overview `5eac0fa…`、board `a85bf60…`、nextday_plan `389e8b7…`、intraday `4fff78b…`；accum_nav 三腿 Content-Length 均 27,856,695；concepts R2 md5==本地源 `0c830c55…`，CF Content-Length 同 33,165,197 |
| nextday_plan 22:30 换代后的缓存一致性 | WARN | MAIN 裸 URL：浏览器 UA 返回 **246B/20261223（age 33）**，巡检 UA `check_r2_consistency/1.0` 返回 **333B/20261222（cf-cache-status HIT，age 2294，cache-control public max-age=14400）**；R2 直链=246B/20261223；主站带 `?_=` 请求=246B/20261223（前端 fetchJSON 带 cache-buster，用户取数不受影响）。`scripts/check_r2_consistency.py:189` 使用巡检 UA 且无 cache-buster → 23:20 巡检很可能把 MAIN 旧缓存判为不一致 |
| R2 关键 JSON 可取 | PASS | `ssd.fx8.store/data/overview.json` 200/2,627,594；`.../nextday_plan.json` 200/333；`.../accum_nav_map.json` 200/27,856,695；`ssd.fx8.store/industry/industry-all-concepts.json` 200/33,165,197 |
| 灾备备份 | PASS | staticdata：21:38–21:58 完成，`large-json 上传 1313/1313`，`git push 3e5416ad..2b8e6767`；DB：21:00–22:14:26，`local_rc=0 upload_rc=0 verify_rc=0`（R2 下载恢复演练 PASS），standby manifest business_date=2026-12-22 files=6；R2 capacity guard 08:07 EXIT=0 |
| R2 容量 | WARN | 新账号单桶 signal-backup2：**8.13GB / 10GB，余 1.87GB**（12-21 6.00GB → 12-22 7.52GB → 12-23 8.13GB，日增 0.61~1.52GB）；老账号 5.52GB/10GB OK；公开桶 signal-data 1.62GB |
| 发布管线实时状态 | INFO | 22:03+ overview 已追平本地（collected_at 21:38:54）；board/accum 仍在异步上传队列（本地领先）。R2/CF/MAIN 三站用户可见值当前一致，local 领先仅 §22 提示级；今晚 23:20 巡检为判定点 |

### E. 本机 + CI

| 检查项 | 判定 | 证据 |
|---|---|---|
| 本机 git | PASS/WARN | `git status --porcelain` = `M docs/pending-features-index.md`（仅 1 行：#419 状态改 done）；分支 `main`；`git rev-parse main origin/main` 均 `ee40ffeb6995ff57f1f433659dbaa567aa92e8dd` |
| 云上 git | PASS | `/home/ubuntu/code/trade-data-signal`：branch=main、HEAD=`ee40ffeb6`、origin/main=`ee40ffeb6`、status 干净；`trade-data` 为数据目录（非独立 git HEAD） |
| 最近 6 个 CI run | PASS | GitHub API（无鉴权、未 -v）：51338792426/51338792371/51338792365（main ee40ffeb6）均 `completed success`；51326443599/51326443537（main e9c8a5ae1）success；51320813571（main fc311d779）success → **6/6 绿** |
| worktree | PASS | `git worktree list` = 9 个（主仓 + 8 agent worktree）；逐个 `git status --porcelain` 全空、`git merge-base --is-ancestor <HEAD> origin/main` 全部成立 |
| 已合并分支 | INFO | `git branch --merged origin/main` = 26 个（含 worktree 占用 8 个 + 无 worktree 17 个 + main）；详见第四节清理候选 |
| pending 活跃项 | INFO | 按表末列状态筛选，**83 项非 done 活跃**（清单见第五节；口径=排除 已完成/已作废/已关闭/已排除/已拍板不动/done/已修复/已上线/收口 等） |

---

## 二、「查了没问题」清单（覆盖面证明）

1. 云上 timer 全量 76 个已解析；关键业务 timer 的 LAST/NEXT 均符合周期（含 weekly/monthly）。
2. 云上 HEAD 与 origin/main 全等（`ee40ffeb6`），无未知漂移。
3. 本机 main 与 origin/main 全等；仅 1 个待提交文档改动且内容已核对（#419 done）。
4. 最近 6 个 CI run 全 success（3 个工作流 × 2 个提交 + 1 个）。
5. update-all / intraday / public-fund-daily（16:20+17:00）/ public-fund-full / daily-brief / brief-push / lhb / futures / s06 / lab-auto / fof / ab-direction 今日全部 exit0。
6. nextday-exec 5 段（place/confirm/tail/sell/summary）今日全部 success。
7. 仿真 buy_fill 09:50、sell_order 14:55、sell-due 14:50 今日 exit0。
8. backup-db 含 R2 恢复演练全链 rc=0。
9. staticdata 灾备备份完成且 git push 成功；large-json 1313/1313。
10. R2 capacity guard 08:07 EXIT=0。
11. deploy 数据完整性闸门 ok=46 / warn=0 / fail=0。
12. build_id/版本串/`app.min.js` md5 三站与源码一致。
13. index.html 仅差 CF 注入脚本，内容差集=0。
14. sw CACHE_VERSION 与 build_id 同源。
15. overview/board/nextday_plan/intraday 四文件三腿同 md5。
16. concepts R2 与本地源同 md5；CF Content-Length 同值。
17. overview 的 date/collected_at/signals 597/scores 11 字段均有效。
18. board `_meta.date=20261223`、空容器 27.2% <30% 阈值。
19. intraday 快照 is_closed=true、label=收盘快照、五类计数齐全。
20. nextday_plan 内容与 12-23 实际委托 159059 一致（plan_prev_close=0.985、amount=10000）。
21. daily_metric 今日 196 行、ind_flow 31 行。
22. fund_daily_nav 12-22 已采 26,413 行（T+1 正常）。
23. sim 库五张表计数正常（7/13/20/31/135）。
24. 159059 信号 sell_due_date=20270106、补录审计链完整、备份 md5 已留。
25. sim 12-22 reconcile matched=0/mismatch=0 exit0。
26. 今日 ops-monitor 每 15min 全 Finished（00:00–22:15）。
27. 今日 overfit-monitor 21:52 Finished exit0。
28. 公募日更 16:20 与 17:00 两次均 Finished（非失败重试）。
29. 无额外 failed unit（除 2 个 12-22 遗留）。
30. 9 个 worktree 全 clean、均已在 main 内。
31. 26 个本地分支全部已合并（无未合并残留）。
32. R2 公开桶 signal-data 1.62GB 正常。
33. 备份 manifest/standby 文件在位。
34. 线上 `__build.json` 可取、内容与源码一致。
35. 线上 app.min.js 1,123,930B 完整（curl 未截断）。
36. R2 直链 concepts 33MB 完整可解析。
37. 线上 nextday_plan 三站内容一致（date 20261222 / plan 1 条）。
38. 线上 overview 三站内容一致（date 20261223）。
39. 公募估值表空表原因已定位为上游下线（非采集故障）。
40. 本机/云上均为 main 分支，无 detached HEAD 残留（`/private/tmp/413-review-wt` 为独立 detached worktree，已列清理候选）。

---

## 三、问题清单（按严重度）

### P1（今晚必须观察，可能复发/影响实盘仿真）

1. **accum_nav_map 发布落后本地一日；12-22 已因此触发 §22 severe 告警**
   - 现状（22:26 实测）：本地 27,878,105B，最新 `510060 20261223=1.7349`、`589990 20261223=1.2466`；R2/CF/MAIN 三腿 Content-Length 27,856,695、末尾仍 `20261222`。`upload-accum-nav` 进程已结束但地图对象未更新。
   - 历史：12-22 23:25 巡检日志 `accum_nav_map R2=20261221 vs MAIN=20261222` → rc=1，email+feishu 已发。
   - 影响：用户三站当前同值（PASS），但若 23:20 前仍未上传，今晚将再次 FAIL 并告警。
   - 观察点：今晚 23:20 `trade-r2-consistency` 结果；若再次 FAIL，应查 `upload-accum-nav`/`upload-data-large` 的排队与对象 finalize。

2. **仿真 159059 补账 fill 仍 provisional，22:50 settle 待观察；12-24 09:50 是修复后首个定时买入观察点**
   - 证据：fill `15d6daa6…` status=provisional；order `d83b3558…` initial_status=submitted；settle timer next 22:50；#418/#419 已合 main `ee40ffeb6`，云上 `bars_datalen_for` 已含 G1 锚定逻辑。
   - 风险：12-24 09:50 定时 buy_fill 是新代码首次实战；若 bar 拉取仍异常，会再次 `engine_data_missing`。

3. **nextday_plan 22:30 换代后：主站裸 URL 边缘缓存按 UA 分裂，巡检 UA 命中 4h 旧缓存 → 23:20 巡检可能再次误报**
   - 证据（22:33 实测）：`ss.fx8.store/data/nextday_plan.json` 裸 URL，浏览器 UA = 246B/20261223（age 33），巡检 UA `check_r2_consistency/1.0` = 333B/20261222（cf-cache-status HIT，age 2294，`cache-control: public, max-age=14400`）；`ssd.fx8.store` 与 `ss.fx8.store/r2/` = 246B/20261223；主站带 `?_=` = 246B/20261223。
   - 影响：**用户前端不受影响**（`fetchJSON` 对时效 URL 追加 `?_=Date.now()`，实测取到新值）；但巡检脚本 `scripts/check_r2_consistency.py:189` 用固定 UA 且无 cache-buster，今晚 23:20 很可能检出 MAIN≠R2 并再发 severe 告警。
   - 处置建议（仅报告）：巡检 MAIN 腿加 cache-buster/`Cache-Control: no-cache`，或对自上传产物（nextday_plan/s06/intraday/daily_brief）单独设短 TTL；同时核实 purge 是否覆盖 `ss.fx8.store/data/` 路径。

4. **22:13 deploy 仍在运行，且 22:31:26 `r2_upload_async` 锁等待超时跳过**
   - 证据：`deploy_20261223_2213.log` 尾部 `check_data_integrity ok=46 fail=0`；`r2_upload_async_skip.log` 22:31:26 `锁等待超时(...)，本次未执行上传；仅凭锁路径不能确认合法持锁者... 队列标记路径=/tmp/trade_r2_upload_async.pending`；同刻 `upload-data-large`/`upload-large-json` 进程在跑。
   - 影响：board/accum 等产物本轮上传可能延后或需接手；23:20 一致性巡检前应确认 pending 队列已被消费。

### P2（需关注，已有恢复迹象）

1. **ops-monitor 告警投递超时（12-19/12-21/12-22 多次 exit=2）**：采集 194 项正常，`delivery_ok=false`，HTTP 投递 3 次 TimeoutError（15.5s 超预算）。今日 00:00–22:15 全部 Finished，已恢复；但告警出口可靠性仍存疑。
2. **overfit-monitor R2 写回读失败（12-21、12-22 exit=1）**：`readback_empty`/`exhausted`、`Network is unreachable`；今日 21:52 成功。属 R2 写链间歇性故障，建议纳入 #409 韧性增强观察。
3. **R2 新账号容量逼近上限**：8.13GB/10GB，余 1.87GB；12-21→12-23 日增 0.61~1.52GB。若按此速度，约 2~3 天见底（粗算，未评估）；#386 容量治理仍在进行中。
4. **board_etf_map 空容器 27.2%（40/147），接近 30% 阈值；且 `_meta.source` 记录东财主源失败改新浪+腾讯兜底**。当日数据可用，但已贴近闸门，源不稳会先反映为空 key 上升。
5. **fund_estimation_nav 空表 + 4 个 timer/日空转**：上游天天基金实时估值 2026-09 下线，脚本优雅降级写 0 行、exit0。建议评估下线这 4 个 timer 或标记已知降级，减少无效调度与日志噪音。
6. **每日简报 email/webhook 订阅者 0**：`brief_push` 仅 Feishu=True，email=0/0、webhook=0/0。若用户预期收邮件，需核对订阅配置；若预期仅飞书，可标已知。

### P3（低危/流程项）

1. turnover-backfill 12-18 单次 exit=1，之后恢复；今日 21:10 仍在运行（正常长任务）。
2. 当前 `systemctl --failed` 仍显示 2 个 12-22 遗留单元；今晚重跑成功后应自动清除，若 22:45/23:20 后仍红需复查。
3. 本机 `docs/pending-features-index.md` 有 1 行未提交改动（#419 done），属正常待提交文档。
4. 2 个 timer（backup-db/turnover）在 `list-timers` 中 NEXT=n/a 但均有 OnCalendar，属 systemd 显示口径（服务运行中/oneshot），已用 `systemctl cat` 核实触发配置在位。

---

## 四、可清理候选（仅列出，未动手）

### 4.1 worktree 候选（9 个，均 clean 且 HEAD 已在 origin/main）

| worktree 路径 | 分支/HEAD | 判定 |
|---|---|---|
| `/private/tmp/413-review-wt` | detached `712cdde53` | 可清理 |
| `/Users/linhuichen/code/trade/.claude/worktrees/agent-a002d47c3d8e8aa05` | `feat/sim-empty-reason-20261222` @`1ef616aaa` | 可清理 |
| `/Users/linhuichen/code/trade/.claude/worktrees/agent-a09feeea04862ef61` | `feat/sim-bars-datalen-fix-20261223` @`ed54be970` | 可清理 |
| `/Users/linhuichen/code/trade/.claude/worktrees/agent-a0ac5690a8e9a7f45` | `feat/lab-verify-gate-20261222` @`f6b79dcd5` | 可清理 |
| `/Users/linhuichen/code/trade/.claude/worktrees/agent-a17b583b2e0a2b4bb` | `feat/trade-calendar-2027-20261223` @`2bd92e7bc` | 可清理 |
| `/Users/linhuichen/code/trade/.claude/worktrees/agent-a50eb4318a5f0f011` | `feat/nextday-exec-realprice-20261223` @`7ded744b3` | 可清理 |
| `/Users/linhuichen/code/trade/.claude/worktrees/agent-a6c9631f8e199f903` | `feat/alert-noise-rootfix-20261217` @`29059c4ca` | 可清理 |
| `/Users/linhuichen/code/trade/.claude/worktrees/agent-a79955d98f46db8e6` | `feat/email-s06-align-20261222` @`1a0c58907` | 可清理 |
| `/Users/linhuichen/code/trade/.claude/worktrees/agent-ac797477c8a5dc91c` | `feat/sim-fallback-unify-20261222` @`712cdde53` | 可清理 |

> 前置检查：9 个 worktree 的 `git status --porcelain` 均为空；`git merge-base --is-ancestor HEAD origin/main` 全部成立。

### 4.2 已被 worktree 占用的分支（worktree 移除后可一并删，8 个）

`feat/sim-empty-reason-20261222`、`feat/sim-bars-datalen-fix-20261223`、`feat/lab-verify-gate-20261222`、`feat/trade-calendar-2027-20261223`、`feat/nextday-exec-realprice-20261223`、`feat/alert-noise-rootfix-20261217`、`feat/email-s06-align-20261222`、`feat/sim-fallback-unify-20261222`。

### 4.3 无 worktree 的已合并分支（17 个）

`worktree-agent-a17b583b2e0a2b4bb`、`feat/rca-closure-docs-20261222`、`worktree-agent-a0ac5690a8e9a7f45`、`feat/410-index-close-20261222`、`worktree-agent-a79955d98f46db8e6`、`worktree-agent-ac797477c8a5dc91c`、`feat/sim-pending-reg-20261222`、`feat/simbuy-research-doc-20261222`、`worktree-agent-a002d47c3d8e8aa05`、`feat/docs-index-20261223`、`worktree-agent-a09feeea04862ef61`、`worktree-agent-a50eb4318a5f0f011`、`feat/docs-index-done-20261223`、`worktree-agent-a107f7d1c5f7c13a0`、`worktree-agent-ab4bb9fc8bb3dfdb1`、`feat/bars-anchor-backfill-20261223`、`feat/integration-20261223`。

> 注：按 §25 删除前需先备份/确认可恢复；本轮只列候选，未删除任何 worktree/分支。

---

## 五、pending-features-index 活跃项（83 项，非 done）

> 口径：解析 `docs/pending-features-index.md` 表格，末列状态排除「已完成/已作废/已关闭/已排除/已拍板不动/done/已修复/已上线/已合并/收口/闭环/✅/已确证销账/已过时销账/已全部完成」后，保留「未派/待办/待拍板/待议/待排期/待评估/待立项/实施中/进行中/观察中/部分完成/立项待派/未启动/搁置」等。明细如下（ID｜功能｜状态摘要）：

| ID | 功能 | 状态摘要 |
|---|---|---|
| 12 | 走势图 canvas 轻量组件统一改造(统一 20+ 处散落实现) | **未派**(方案待用户确认) |
| 14 | lab_sim 费率客调(策略实验室配对交易;注意 trade_sim 单信号弹窗已上线) | **远期待办**(2026-08-13 用户定:低优先级) |
| 17 | 凯利 v5 候选方法 4 项 | **未实施**(v5 可选方向) |
| 19 | 港股/全球加 MA60 择时按需扩展 | **未实施**(建议,可选) |
| 20 | 凯利交叉分组卡片可切换二级筛选 | **远期待办**(2026-08-13 用户定:交叉分组样本坍塌+置顶已缓解爆炸,ROI 低暂缓) |
| 21 | 高胜率子群深化研究(并入 #17 v5 方向) | **远期待办**(2026-08-13 用户定:并入 #17 v5,需先接入 ETF 属性维度/扩充样本再做) |
| 119 | 代码仓 `data/` 下 4 个 tracked 文件会被 deploy.sh rsync 覆盖写 → 与 #115/#118 同源的 p | **待办**(未修复,低优先级) |
| 122 | SDC 对比档降频(可选小项,省 ~21s/晚) | **待办**(待拍板,低优先级) 【关/证据】当前关=①需求关(待用户拍板:是否做「SDC 对比档降频」这项可选微优化);证据=调研报告 `docs/kelly/analysis/signal-kelly-rolling |
| 86 | 真pin 复盘(多周期同屏对照) | **待排期**(大工作量,价值排序中游,未派) |
| 129 | staticdata 灾备备份链「独占生产 R2 锁 10h+」机制缺陷(P0 线上停摆根因) | **P2 待办(P1 已于 2026-09-29 23:03 上线)** |
| 147 | 过拟合准确率图 x 轴「刻度标签末点」落后于「数据/曲线末点」(灯塔 09-22 vs 数据 09-28) | **实施中**(2026-09-30,worktree 隔离,进度 `/tmp/agent-progress-xaxis147fix.md`)。**调研结论已落档** `docs/kelly/analysis/overf |
| 148 | 观察项:东财 push2 分时接口「三站全量不可达」(`ERR_EMPTY_RESPONSE`,12 指数 × 5/5 host 全败) | **观察中**(2026-09-30 登记;节后复测) 【关/证据】当前关=⑥上线关(治标熔断 `_EM_TRIP_THRESHOLD=3` 已 deploy;治本=#143 relay 启用待拍板);证据=Codex  |
| 153 | 万手哥「罗盘」调研 —— 用户拍板搁置 | **搁置**(2026-10-02 用户拍板暂停;等用户素材再重启) |
| 161 | verify-r2 平日模式兜不住批量残留(lab/trade_sim changed=0 时抽样 100 查不到 482) | **待办**(建议 verify-r2 平日对账加「全通道 key 数/规模指纹」级检查或异源覆盖告警阈值降敏) |
| 166 | baostock 封禁期 fallback 替代源落地 + 17:50 槽跳过不空转 | **待办**(2026-10-04 核实物:未见交付 commit,保留原状态;8/27 T1 方案「封禁期间自动改走替代源 akshare/腾讯」落地;baostock 恢复后单连接串行+限速;封禁期 17:50 槽直 |
| 168 | R2 `_upload_multipart` 缺 bucket 参数加固 | **待办**(B 级,延后) |
| 173 | `pin-changed` 自定义事件 listener 累积(内存审计第四处,与三处同源故意未修) | **待办**(2026-10-04 登记) |
| 175 | 周日 catch-up 触发 force_full(kill→marker 残留→周日强制全量重传振荡) | **待办**(2026-10-05 登记,当前不修;真解=A4 断点续传) |
| 182 | 飞书 hook 心跳云上永久空转(监控盲区) | **待办**(2026-10-05 登记,未实施) |
| 183 | utf-8 截断告警仅 warn、无升级(静默丢数据盲区) | **待评估**(2026-10-05 登记) |
| 185 | R2 备份桶切换后收尾(首轮全量回填 → 新桶完整性验证 → 老桶 large-json legacy 清理) | **部分完成(2026-10-05 晚云上只读实测销账 ①②;剩 ③④)** —— ① **首轮全量回填已填齐**:`large-json` **31673/31673 对象**(433.4MB gz = manifes |
| 197 | 云上 staticdata 灾备仓对象库膨胀(git 报 `too many unreachable loose objects; run  | **待办**(2026-10-05 登记,未实施;与 #186 同期做,同属「删除类」须先备份) |
| 206 | python 侧同族「写死 mac 默认路径」:`.py` 含 mac 字面量(审查独立复算口径订正:`os.environ.get("RE | **待办**(2026-10-06 登记,未实施;先出清单再定批) |
| 205 | 切桶后「老桶名」文案漂移残留:4 个 shell 仍写 `signal-backup` | **部分实施(2026-10-08)** —— `restore-r2-backup.sh` **已修并合 main `e4fecce2c`**(#178 切桶后默认桶失效 ⇒ 改**跨桶候选探测**:新桶 → lega |
| 209 | `EnvironmentFile=<REPO>/.env` 晚于 unit `Environment=` 生效 ⇒ 若有人把 `REPO=` | **待办(低优先,2026-10-06 登记;今天无触发路径,不阻塞任何批次)** |
| 210 | `monitor_72h.sh` / `uptime_check.sh` 无任何生产触发链(7 面交叉确认) | **待办(低优先,2026-10-06 登记;不阻塞任何批次,先确认归属)**;【2026-10-28 全局体检复核】前提未变:`grep uptime_check` 仍只命中脚本自身与路径白名单,云上无对应 unit/ |
| 213 | `scripts/` 根另有 11 个 `test_*.py` 自验脚本不在 CI 收集路径(与 #201 同族) | **⚙️ 实施中(2026-10-07;先决拍板项已定 = 方案 A2)**:权威评估报告 `docs/ops/213-batch2-dependency-decision-20261007.md` —— 推荐 **A2 |
| 223 | 「超时梯度倒置」同类面尚余 3 处未修(#217② 举一反三扫出,实施者未擅自扩 scope,按 §23.2 上报):①`scripts/g | **【已拍板 2026-10-06 22:5x 用户:「都开」】🔨 部分实施完成(分支 `feat/217-223-threshold-copy-20261006`,commit `70a6c31ed`,待独立审)→ 余 |
| 231 | `upload_r2.py cmd_upload <local> <r2key>` 静默失败(仅 `print ✗` + exit 0),且 | **待办**(是否纳入「全站单点统一告警」待主控/用户裁决;非阻断 #212 merge)。**【B4a 复核 2026-10-11】静默失败未修(失败仍 exit 0);`sentiment-3y/5y/all` 只走 |
| 260 | 生产 `unit_nav` 8.81% 级「常驻残余空洞」(≈2130 行/日,含 691 只常年无值基金)是否处理 | **F1 完成+独立复查 PASS+已落档上线**(main `1a362385f`,2026-10-17);**F2 三路径(A/B/C)待拍板**(实测 63% 属可回填缺口) 【关/证据】当前关=⑥上线关(F1 完 |
| 273 | `bond_zh_cov` 同类位置式脆弱(akshare 按位置写死列名,字段数一变就崩) | **待议(2026-10-21 登记)** |
| 274 | `cov_premium_median` 口径名实不符(文档写「全市场」,实现是单只债全历史中位数) | **待议(2026-10-21 登记)** |
| 276 | P0 返修非阻断建议清单(待拍板/后续) | **待议(2026-10-22 登记)** |
| 282 | TOCTOU 补强:rev-parse 瞬时失败被当「窗口稳定」 | **待议(2026-10-22 登记)** |
| 283 | 残余微窗口:B2 merge 云上 pull 与 deploy 串行 | **待议(2026-10-22 登记)** |
| 284 | 非 git / unborn HEAD 时校验空转(既有行为) | **待议(2026-10-22 登记)** |
| 285 | (低)自愈日志来源字段标注缺失 | **待办(2026-10-22 登记)** |
| 286 | (低)自愈日志读取 `runs[-20:]` 硬上限 | **待办(2026-10-22 登记)** |
| 288 | (低)`last_heal_at` 缺失时行为未定义 | **待办(2026-10-22 登记)** |
| 291 | (中)M9:任务无 `HEAL_ACTIONS` 配置时静默跳过 | **待办(2026-10-22 登记)** |
| 293 | (中)6h 卡死不单独升级 | **待办(2026-10-22 登记)** |
| 295 | (低)跨午夜用例缺失 | **待办(2026-10-22 登记)** |
| 300 | (低)R7 规则叠加判定顺序无专项用例 | **待办(2026-10-22 登记)** |
| 301 | (低)抑制台账 >8MB 时重写路径未实测 | **待办(2026-10-22 登记)** |
| 303 | (无影响)MF5 `finally` 内 `except OSError` 实为死代码 | **待办(2026-10-22 登记)** |
| 304 | (现网不可达)MF5 只捕 `OSError/SubprocessError` | **待办(2026-10-22 登记)** |
| 305 | (低,产品口径待定)EXTRA 连续失败次数只有首轮可见 | **待办(2026-10-22 登记)** |
| 307 | (低)4 个 trade unit 的 P99 样本数偏少 | **待办(2026-10-22 登记)** |
| 312 | (中)大库备份「未变更跳过」只信本地台账,不核 R2 对象存在 | **待办(2026-10-25 登记)** |
| 313 | (中)`backup_db.sh` 把 upload-db 非零 rc 吞成软失败 | **待办(2026-10-25 登记)** |
| 314 | (低)恢复脚本 `docs/scripts/restore_r2_db_backup.py` 无仓内测试 | **待办(2026-10-25 登记)** |
| 315 | (中)流式 multipart 上传失败不 abort,残留未完成分片 | **待办(2026-10-25 登记)** |
| 316 | (中)`upload-decommissioned` 整文件进内存 + 单次 PUT,>100MB 有 OOM/超时风险 | **待办(2026-10-25 登记)** |
| 317 | (低)standalone `scripts/test_188_s06_sync_blindspot.py` 周日直跑仍误报 | **待办(2026-10-25 登记)** |
| 318 | (低)`_wrap_util.run_script_main` 失败路径不打印 stderr | **待办(2026-10-25 登记)** |
| 328 | (低)交易日历不可用时,采集路径会同步拉 akshare 且异常未捕获 | **待办(2026-10-28 登记)** |
| 334 | (中)E-2:`upload` 子命令是锁豁免写者,与 `data` 域同 key 不同锁 | **待办(2026-10-28 登记)** |
| 336 | (中)`nextday_plan_generator.py` 根路径用 `resolve()`,把 REPO 排到最后,与注释「优先 REP | **待办(2026-10-28 登记)** |
| 337 | (中)`upload_r2.py:3336` 无 `REPO` 时回落代码仓 ROOT,手工 `upload-db` 会把陈旧镜像当当日备份 | **待办(2026-10-28 登记)** |
| 339 | (低)新用例 ② 的守卫只扫 `$GIT_REPO/data`,看不见 `sync_dev_from_r2.sh` 往本机 `$TRADE/ | **待办(2026-10-28 登记)** |
| 340 | (中)staticdata 仓库跟踪了 6 个 `db/*-shm`/`db/*-wal`,删 `db/` 目录前必须先 `git rm - | **待办(2026-10-28 登记)** |
| 344 | (低)演练空间门 4.5GiB 与上传预检 1.4×源(≈4.1GiB) 之间有空转带 | **待办(2026-10-29 登记)** |
| 346 | (中)周日 public_fund 演练的新鲜度判定隐含依赖 03:17 `trade-pf-score-weekly` 写库刷 mtime | **待办(2026-10-29 登记)** |
| 347 | (中)告警台账 `noise_class` 字段几乎没打标:878 行只有 2 行有值 | **待办(2026-10-29 登记)** |
| 348 | (中)7 天窗口的噪音 rc 会被「变更前」的高噪音拖红到 2026-11-04,别拿总 rc 当数字 | **待办(2026-10-29 登记)** |
| 349 | (中)「重采失败」去重自上线起从未被触发 ⇒ 去重有效性无任何证据 | **待办(2026-10-29 登记)** |
| 351 | (低)`_freeze_hint` 在「某宽基停更致今日锚回退 + 回退日之前无共振、回退日之后有共振」时,文案与旧前端不同 | **待办(2026-10-29 登记)** |
| 353 | (中)R2 等锁锚点「<300s」用现有参数不可能达成 | **待拍板(2026-10-29 登记)** **2026-11-10 接管：OPEN**：intraday等锁600s拒传，需实际运行ID、等锁/持锁时长与排程证明；不凭总链rc0销账，不盲拆锁/加超时；与#354并行 |
| 354 | (中)分域锁只解决跨域互撞,同域两轮运行仍会互撞死 | **待办(2026-10-29 登记)** **2026-11-10 接管：OPEN**：purge等锁570s后失败清单未逐项补齐，日志仅为持锁进程候选；23:52总链rc0及其它purge成功不证明该失败清单恢复，不 |
| 355 | (低)`run_to` 只用 TERM、无 `-k` 二次 KILL | **待办(2026-10-29 登记)** |
| 359 | (低)`test_fapi_oom_fix_20261009.py` 单测 65 秒 | **待办(2026-10-29 登记)** |
| 361 | (低)`upload-large-json` 是独立实现,同样「marker 残留 ⇒ 无条件全量」 | **待办(2026-10-30 登记)**:评估把 large-json 迁进主引擎,或至少补 checkpoint |
| 362 | (低)续传/增量共有的假设「进度=事实」:远端对象被外部删则漏传 | **待办(2026-10-30 登记,低优先)** |
| 365 | (中)turnover 备份阶段每夜把 282MB 走两遍(下载老对象 + 上传新对象),同 ETag 可跳过 | **待办(2026-10-30 登记,用户指定另立)**:先验证 ETag 与本地 md5 的可比性,再决定跳过判据与失败回退 |
| 371 | (低)CI ⑦ fade 谓词检查恒绿 no-op + ③b 缺源即绿 | **⑦ 半边仍待办(2026-11-04 用户拍板:先显式标注现状,真门禁后置);③b「缺源即绿」半边已根治(2026-12-19 #400 A1 返工:校验器语境缺源/重建失败一律 FAIL,见 docs/ops/ga |
| 373 | (中)磁盘空间不足致 public_fund.db 异地备份缺两晚(11-01/11-02) | **待办(新立 2026-11-09,未派)** **2026-11-10 接管：OPEN**：Nov1/2原始备份身份及Nov3指标权威归因仍缺新证，不能用今天备份回造两晚原件；pre-upload统计误计不等于本条真 |
| 375 | (中)Worker 自动部署链双失败(GH Actions wrangler step + CF Workers Builds)根因排查 | **待办(2026-11-10 登记,未派)【关/②方案】先查社区/CF 文档再定排查方案** **2026-11-10 接管：OPEN**：CODE整合不等于Worker/Git自动链已受控；4d发布门禁候选仍待合审部 |
| 376 | (低)main-merge.sh NOTE-1/NOTE-2 微改 | **待办(2026-11-10 登记)** |
| 381 | (P2)R2 purge结果契约：失败返回None，CLI/async仍成功 | **OPEN / 实施中，未有最终合审测试部署验收（2026-11-10）**：Boyle同任务转实施，当前无最终修复结论；不以总链rc0或其它purge成功销账。【关/证据】③实施；精确52b源锚点、trace/ver |
| 386 | (中)R2 备份桶容量治理到 ≤10GB(归档删除 + 保留窗口收紧 + nav 版本客户端清理) | **进行中(12-07 22:58 复测 10.653GB,仍超 0.653GB)**:自然路径=12-10 夜 weekly 删 12-03 public_fund(0.926GB;cutoff 用 datetime, |
| 409 | R2 异常期发布容错(备份 readback 退避重传/异步补传机制) | 立项待派(优先级低于 #408,外部依赖已自愈两次,属韧性增强非止损) |
| 411 | 仿真「晚到信号追认」机制(美股 T+1 落库漏买根治) | 立项待派调研(用户 2026-12-22 拍板「按建议」=只先做 #410,本项不抢跑) |
| 412 | 降亏过滤熊市剔除保守度调参(可选) | 未启动(用户 2026-12-22 拍板:先不动) |

> 说明：本清单为按表格末列状态的机器筛选结果（共 83 项）；个别行若含合并单元格/多段状态，可能需人工复核归属。

---

## 六、证据命令与复现入口

- 云上 timer 全量：`ssh -i /Users/linhuichen/tdsignal.pem ubuntu@122.51.111.173 'timeout 40 systemctl list-timers --all --no-pager'`
- 失败单元：`systemctl --failed --no-pager`
- 近 5 天失败扫描：`journalctl --since "5 days ago" --no-pager -o short-iso | grep -E "(trade-[a-z0-9@.-]+\.service: (Main process exited|Failed with result)|Failed to start Trade)" | grep -v "status=0/SUCCESS"`
- 关键服务状态：`for u in ...; do systemctl show "$u" -p ActiveState,SubState,Result,ExecMainStatus,ExecMainStartTimestamp; done`
- 数据文件：`stat -c "%n %s %y" <file>` + `md5sum` + `python3 -c "json.load(...)"`（只读）
- 仿真库：`python3` + `sqlite3.connect("file:...sim_trade.db?mode=ro", uri=True)`
- 三站一致性：`curl -s -A "<浏览器 UA>" <ssd|ss/r2|ss>/data/<file>` + `md5` / `Content-Length`
- CI：`curl -s --max-time 20 "https://api.github.com/repos/xp13465/trade-data-signal/actions/runs?per_page=6"`
- pending 活跃项：Python 解析 `docs/pending-features-index.md` 表格末列状态（排除 done 类）
- 进度文件：`/tmp/agent-progress-health-deep.md`

## 七、时点与观察点（防把快照当长期状态）

- 本报告数据为 **2026-12-23 21:53–22:27** 快照；以下夜间任务在报告写作时尚未到点：
  - 22:30 `trade-nextday-plan`：**已跑**（22:30:07 生成 12-24 空计划）；
  - 22:35 `trade-check-data-gap`
  - 22:45 `trade-sim-trade@signal`（首次在日历修复+补账后的定时跑）
  - 22:50 `trade-sim-trade@settle`（159059 fill 升 confirmed 的关键点）
  - 22:55 `trade-simtrade-export`、23:05 `trade-sim-reconcile`
  - 23:20 `trade-r2-consistency`（accum_nav_map 发布是否追平、三站是否 PASS 的判定点）
- 建议回核：次日（12-24）核 `systemctl --failed` 是否归零、`sim_trade_fill` 159059 是否 confirmed、23:20 r2-consistency 是否恢复 PASS；若 23:20 报 nextday_plan 不一致，先用浏览器 UA + `?_=` 复核，区分“巡检缓存假阳性”与真实内容差异。

## 八、结论

- **A（定时任务）**：WARN——今日主链全部成功；2 个红单元均为 12-22 历史（sim signal、r2-consistency），今晚 22:45/23:20 为清除观察点；另有 ops-monitor/overfit-monitor 历史投递与 R2 回读类间歇失败，今日已恢复。
- **B（数据新鲜度）**：WARN——核心数据均在；accum_nav_map 发布落后本地一日（12-22 vs 12-23），board 发布落后一次重生成；用户三站彼此一致。
- **C（仿真链）**：WAIT——159059 已补录并成交（provisional），22:50 settle 待观察；22:30 生成 12-24 空计划（plan_len=0，明日无买入）；12-24 09:50 为修复后首个定时买入观察点。
- **D（R2/部署）**：WARN——版本串/前端文件三站一致、关键 JSON 可取、灾备与恢复演练 rc=0；但 22:30 nextday_plan 换代后主站裸 URL 缓存按 UA 分裂（巡检 UA 命中 4h 旧值，前端带 cache-buster 正常），23:20 巡检有误报风险；容量余 1.87GB 需关注。
- **E（本机+CI）**：PASS——main==origin/main、云上 HEAD 同步、CI 6/6 绿；1 个待提交文档改动；9 个 worktree 可清理。
