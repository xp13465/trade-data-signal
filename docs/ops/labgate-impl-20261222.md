# 任务 #408 实施报告:verify-r2 lab 通道正主时窗门控(治周一 mass_mismatch 周频误报)

> 残留后台任务:无。全量 pytest 后台任务(pid 6562)已于 09:31 自然退出,报告前 pgrep 确认 DONE。

## 一、改动文件清单

| 文件 | 改动 |
|---|---|
| `scripts/upload_r2.py` | +90/-1 行:`_LAB_GATE_ALL_DATA_FILES` 常量 + `_lab_regen_done_today()` 判定函数(约 75 行,含 docstring) + `cmd_verify_r2` 内 `lab_regen_pending` 懒求值 + `_lab_gated` 计算 + 计数扣减(`total_mismatch_found += len(mismatches) - len(_gate_gated) - len(_lab_gated)`)+ #408 透明段输出 |
| `scripts/tests/test_408_verify_r2_lab_gate_20261222.py` | 新建 376 行,8 用例 |

feat 分支:`feat/lab-verify-gate-20261222`(从 origin/main 建,worktree 隔离),commit hash:`4946e5c1b`(已 push,远端同名分支 HEAD 核验一致;pre-commit lint 全过)。

## 二、判据选型结论

**选:`update_lab.sh` 日志收尾行**(读 `data/logs/update_lab_YYYYMMDD_*.log` 当日最新一本,含 `=== update_lab.sh 结束` 前缀行 = 本轮已收尾)。

选型理由(三候选实测后排除法,云上只读实测 12-22):
1. **同机同时区**:日志由 update_lab.sh 在云上同机写,文件名日期 = 本机时钟,与 verify 同源,无跨机时区问题。
2. **机器可判、三态全覆盖**:无今日日志 = 未启动 → False;有今日日志无收尾行 = 正在跑 → False(天然覆盖 19:00~完成的在跑窗口,正是派单点名要求);含收尾行 = 已完成 → True(含「结束（非交易日）」「结束（超时放弃）… 退出码=1」两个变体——本地不再变动,均算收尾)。当日多本(手动 force + timer)取最新一本,flock /tmp/trade_lab.lock 互斥保证同时只写一本。
3. **缺文件可 fail-open**:日志目录缺失 / 最新日志不可读 → True(照计照报),stderr 留一行可反查。

**不选其他候选的原因**:
- `.r2_lab_state.json` updated_at:**被污染**——`scripts/r2_upload_async.sh:404` 的 upload-lab(17:50 链)也每日刷新该状态文件,19:04 竞态窗口内它恒为今日,门控在最需要时失效。
- systemd unit_truth(ExecMainExitTimestamp):**看不见手动 force 补跑**(手动跑不经 systemd),补跑后若上传失败会被静默。
- 产物 mtime:**不证明本轮整体完成**(单文件写完 ≠ 12 步全跑完,verify 比对的是全族 158 文件)。

## 三、测试结果

- 新用例 8 个(A 判定状态机 2 + B 在跑静默 + C 已完成照报 + D trade-sim-json + E all-data per-file + F fund-nav 不外溢 + G 判别力负控),全部 PASS。
- #394/#397 既有 23 用例复跑 PASS(门控不互伤)。
- 全量 `pytest -q scripts/tests/` 原样末行:
  `1 failed, 6966 passed, 7 skipped, 1 warning, 176 subtests passed in 1008.94s (0:16:48)`
- 该 1 failed = `scripts/tests/test_codex_handoff.py::test_real_multiprocess_publish_ack_races_do_not_reset_receipts`,顺序依赖判别(L56 纪律)已完成:①单独跑 `1 passed in 0.85s` ②与本新测试文件组合跑 `9 passed` ③文件级整跑 `53 passed in 27.62s`;失败形态 = 全量 16 分钟重负载下 8 个独立子进程竞态中 1 个撞 `FileNotFoundError`(真实多进程 race 用例,subprocess 真跑);与本改动**零代码交集**(`grep -c "upload_r2|verify_r2|lab_regen" test_codex_handoff.py` = 0);该用例历史失败先例在案(d4c645054「retain failed handoff child diagnostics」即为它加诊断)。结论:环境时序噪声,非本次改动引入、非新测试泄漏(新用例全用 monkeypatch,不裸写 os.environ)。计数原样上报不删改。
- 时敏纪律(L51):日志文件名用 `time.strftime` 真实时钟动态生成,不写死日期,隔天跑仍绿;cmd 周日分支冻结 2026-12-17 周四;#397 `_now()` 用 R2_NOW_OVERRIDE 注入。

## 四、同类错误面清单(§23.2 修 bug 三铁律:全仓通道逐个查)

verify-r2 比对的全部通道(`_R2_CHANNELS`)按「正主是否在门控内」逐一清查:

| # | 通道/对象 | 正主链 | 门控状态 | 结论 |
|---|---|---|---|---|
| 1 | lab(lab_backtest_*.json 等子目录) | update_lab.sh 19:00 独立链 | **本次 #408 修** | 修 |
| 2 | trade-sim-json(trade_sim/ 子目录) | update_lab.sh 19:00 独立链 | **本次 #408 修**(整通道) | 修 |
| 3 | trade_sim_indices.json(all-data 顶层) | update_lab.sh 19:00 独立链 | **本次 #408 修**(per-file,`_LAB_GATE_ALL_DATA_FILES`) | 修 |
| 4 | 顶层 lab_ablation/lab_cost_compare/lab_param_scan/lab_short_symmetry.json | update_lab.sh(链内 upload-data-files) | #397 per-key 台账(12-21 实证拦下 4 个) | 已覆盖,不重复修;且**故意不放**进 #408 的 all-data 白名单——防双层门控叠加削弱 #397 >72h 升级判据 |
| 5 | fund-nav | update_all 17:50 链 | #394 P2 | 已覆盖 |
| 6 | 16 晚链独立产物(s06/daily_brief/nextday_plan/intraday/news_digest/signal_stats/lhb/futures/etf_nt/fof/turnover/ab,20:35-21:22 timer) | 各自独立 timer | #397 per-key 台账 | 已覆盖 |
| 7 | index / etf-hist / accum-nav / industry / public-fund / etf-score / data-large / kelly-* | r2_upload_async 同链 | 无需门控:`r2_upload_async.sh:507` 全部通道先传 → `:511` verify-r2,先传后验结构上无时窗;12 月台账三连周一误报均为 lab 族(RCA 实测),无该形态误报 | 不修 |
| 8 | trade-sim(html,trade_sim.html) | 已停更(2026-08-21) | 静态快照无每日重写 | 不修 |

**已知 tradeoff(诚实标注)**:日常 verify(19:04)先于 update_lab 完成(~19:15),update_lab 收尾后当日不再有 verify 轮次 ⇒ 若 update_lab 链内 upload-lab/trade-sim-json 真失败,mass_mismatch 当日不触发。兜底:链内有专属 severe 告警(update_lab_r2_upload_fail / update_lab_tradesim_r2_fail dedup key,update_lab.sh:299/:316),链死由 check_failed_units/schedule_monitor 监控层兜底(与 #394 无升级判据同款先例)。

## 五、边界维度清单(tester skill §5.3.1 七轴)

| 维度 | 测/不测 | 说明/来源 |
|---|---|---|
| 1. 时间边界 | 测 | 未启动/正在跑/已完成三态 + 当日多本取最新 + 「非交易日」「超时放弃」收尾变体(用例 A);隔天跑仍绿(strftime 动态) |
| 2. 数据形态边界 | 测 | 日志目录缺失 fail-open(用例 A)+ 最新日志不可读 fail-open + stderr 留行;R2 全 404 形态(「R2 无此 key」)为 B-F 底座 |
| 3. 通道边界 | 测 | lab / trade-sim-json 整通道 + all-data per-file 范围(只压 trade_sim_indices.json,51 个 other 照计)+ fund-nav 不外溢(F)+ #397 双层不叠加(E) |
| 4. 真实故障判别(降噪不弄瞎) | 测 | 已完成场景照计照报(C);判别力负控:门控被删 ⇒ 在跑场景必告警(G);补传全量照发生(B/C/D/E——漂移防护自愈机制不变) |
| 5. 环境边界 | 测 | 本机 mac worktree 跑;零网络(http.client.connect 打桩阻断)/零 R2 写/零真实通知(notify 打桩);云上生产只读实测判据(12-22),未在云上跑未合并代码 |
| 6. 并发边界 | 不测(设计性排除) | flock /tmp/trade_lab.lock 保证同时只写一本日志,判定函数只读不写,无并发写问题;update_lab 与 verify 竞态本身即被门控消解(本任务主题) |
| 7. 时区/日历边界 | 测 | 文件名日期与 verify 同机同源;非交易日收尾行变体已覆盖;不依赖 systemd/launchd(平台无关) |

## 六、git

分支 `feat/lab-verify-gate-20261222`,只 commit + push feat,不 push main(机制 D)。
