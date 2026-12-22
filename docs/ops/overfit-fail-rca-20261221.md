# overfit-fail RCA 2026-12-21 调研报告(完成)
- [x] STEP1 崩溃原文:非 Python 崩溃,R2 发布层 R2_UPLOAD_INCOMPLETE
- [x] STEP2 日志落点=data/logs/overfit_monitor_launchd.log(固定 append)
- [x] STEP3 12-19/20 未跑=timer Mon..Fri 设计;12-18 成功
- [x] STEP4 回归排除:#396/#398/#406 均不触及发布层
- [x] STEP5 异常2定性:时窗竞态误报+自动补传,当前 R2==本地一致
- [x] STEP6 本报告(待主控归仓 docs/ops/overfit-fail-rca-20261221.md)

## 一、异常 1 根因:R2 写通道异常耗尽发布预算,非代码回归
**失败链原文**(data/logs/overfit_monitor_launchd.log 第 8231 行起,云上 122.51.111.173):
1. 21:40:00 timer 启动;主计算**全成功**(overfit_monitor.json/ext 已写,generated_at=2026-12-21 21:40;3 条 WARN overfit_high/oos_fail/param_spike 发送成功+回写)
2. 21:41:13 发布层拿 data 域锁,R2 工作预算 1379s(总预算 1560s=L1 1500s+60s margin,scripts/overfit_monitor.py:1896 `_R2_UPLOAD_TIMEOUT=1500`,12-03 定)
3. ext 20.4MB 备份写:第一次 762.0s → `R2_WRITE_RETRY readback_empty attempt 1`;重试 437.9s → `attempt 2 exhausted=true` → `R2_BACKUP_DEFERRED (backup readback SHA256 mismatch)`(两次 readback_empty 共耗 1200s)
4. GET 校验报 `OSError: [Errno 101] Network is unreachable`
5. 22:04:12 `✗ R2_UPLOAD_INCOMPLETE: stage=upload 工作预算 1379s 到期(门=old_read)` → 22:04:14 unit exit 1(不是 systemd 超时杀:TimeoutStartSec=3000,unit 实跑 24min)
**根因=今晚云上→R2(CF API)写通道异常**(20MB 级写后读回空+网络不可达)。同族症状整晚横跨:fetch_news 18:15 R2 告警、etf_national_team 20:15、turnover_backfill 21:15(均有恢复行,台账 alert_ledger.jsonl 实文)、upload-db 21:02 起 118min 未结束、upload-fund-nav 21:40 起 79min 未结束(ps 实测 22:59)。
**12-18 对照**(同 log 8016 行起):ext 备份写 308.6s 一次成功——今晚退化 762+438s 仍失败。
**回归排除**:#396(05ef4b2ee)对 overfit_monitor.py 的 100 行改动全在 calc_quadrant_health/calc_d4/evaluate_alerts/deliver_alerts/build_output 计算告警函数;#398(d1ad649f8)仅 7 行注释;#406(3d560eabd)不动脚本只改测试断言+文档,TimeoutStartSec 3000 是外层、梯度 1500+60<3000-300 成立(overfit_monitor.py:1871-1873 注释);失败点全在 R2 外部依赖,发布代码路径 12-03 起未变。**非三批改动回归**。
**当前影响**:线上 overfit_monitor.json 仍是 12-18 21:40 版(ssd.fx8.store 与 ss.fx8.store 双域名实测 generated_at=2026-12-18 21:40)——线上过拟合数据滞后 1 个交易日;本地产物完好(md5 02452dd0…)。r2-upload-214321.service 22:41:50 起持 data 域锁传大文件(含 overfit main+ext),23:01 时日志仍无新行=补传未完成。
**修复(三验齐)**:①问题真实(线上旧版+exit=1 实测)②根因定位(上文行级原文)③机制可达:
- 短期:跟踪 r2-upload-214321 完成后线上自动恢复(验证=curl generated_at==2026-12-21 21:40);若停滞可 restart 该 unit 或 `scripts/overfit_monitor.py --publish-only` 受控补传(产物已保留,sh 原文「可 --publish-only 补传」)
- 明晚 21:40 timer 正常重算重发布,天然自愈,仅损失今晚线上时效
- 根治候选(需拍板派调研):R2 异常期发布失败挂异步补传队列/backup readback 失败退避重传(外部依赖故障,代码层只能提容错)

## 二、异常 2 定性:update_lab×verify-r2 时窗竞态误报,非真覆盖
- 18:59:05 r2_upload_async 启动 → 19:04:52-19:07:49 跑 verify-r2 平日增量(177s);**19:00:00 update_lab.sh 开始重算 lab_backtest_{idx}.json**(update_lab_20261221_1900.log 原文)——verify 比对时本地已新、R2 旧
- lab 65/65 + trade-sim-json 92/101 + all-data 5 = **162 个自动补传成功**;计数 158>50 → 19:07:48 告警
- #397 独立链门控正确拦下 4 个(lab_ablation/lab_cost_compare/lab_param_scan/lab_short_symmetry 不计数);lab_backtest/lab_sim/trade_sim 主类不在独立链登记表 → 全量计数触发——**#394 P2 fund-nav 同族结构(verify 在正主写本地时发现差异),#397 未覆盖 lab 通道的残留形态**;非 standalone_stale 链族(本轮独立链仅 schedule_stats 1 个且未达阈值)
- 无恢复行=mass_mismatch 设计上无 recovery episode(notice 一次性 24h dedup),非异常
- **R2 无覆盖实证**:线上 overfit=自家 12-18 旧版;线上 lab/lab_backtest.json md5=5522882e910ab05a7bd0cebfe756f0be == 云上本地逐位一致(19:07 补传后)
- 台账规律:12-07(一)17:25 / 12-14(一)17:15 / 12-21(一)19:07 三连周一发 mass_mismatch,与 upload_r2.py:7350 注释「每周 2~3 条噪声」吻合——lab 门控缺失的周频残留
**修复建议**:lab 通道加正主时窗门控(#394 P2 同款,判据=update_lab 当日完成状态文件)——update_lab 进行中 verify 只补传不计数。派 implementer,改动面 upload_r2.py cmd_verify_r2/_fund_nav_primary_ran_today 同款模式。

## 三、已验证方法/数据源清单
云上 journal(systemctl cat/journalctl)、launchd.log 全文、r2_upload_async_185905/214321 日志、update_lab_1900 日志、alert_ledger.jsonl、ps/systemctl list-units、本地 git show 三笔 diff、线上双域名 curl(浏览器 UA)+md5 对比。未验证项:18:59 verify 等 global 锁 5min 的前序持锁者(未查,与主线无关);R2 API 侧故障根因(外部依赖,云上侧无更多日志可查)。

## 四、收口补记(2026-12-22 主控)
- **线上已自愈恢复,无需人工干预**:昨夜 23:40 r2-upload-214321 跑完退出(exit=1,upload-etf-hist/upload-data-large 2 文件失败——修正调研时点「疑似挂死」的判断:是通道慢长跑,非僵死);**今早 05:08 r2_upload_async 定时重跑 exit=0 零失败**,线上 overfit_monitor.json 已是 2026-12-21 21:40 版(实测 generated_at=2026-12-21 21:40 ✓,原定「等明晚 21:40 timer 自愈」提前一天完成)。RCA 修复建议①的受控补传/restart 均未执行即达成恢复。
- **12-22 晨告警面**:仅 02:22 一条常规「凯利回测停滞」WARN(每日凌晨已知模式),无新 critical;队列残留 pending 1 项(设计内待接手记录,下轮消费)。
- **遗留派单(2026-12-22)**:①lab 通道正主时窗门控(#394 P2 同款)→ 派 implementer;②R2 异常期发布容错(备份 readback 退避重传/异步补传)→ 登记立项待调研。
