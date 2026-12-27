# 测试子进程超时放宽独立审查（2026-12-27）

- 审查对象：`feat/test-timeout-robust-20261227`（base `origin/main` `057ced343`，HEAD `d69398776`；2 个线性 commit `b71f97316` → `d69398776`）
- 审查结论：**PASS（无阻断项）**
- 改动面：8 个测试文件、20 处子进程超时（2/3/5 秒）统一放宽到 30 秒 / `CHILD_TIMEOUT=30`；不改被测脚本、不改断言内容、不碰数据产物/前端/算法
- 审查方式：逐点读码 + 3 处代码级变异 + 独立 AST 全仓扫描 + 全量 pytest 独立复跑 + ops 两个 smoke 抽跑
- 审查环境：独立 worktree `/tmp/wt-test-timeout-review`（detached @ `d69398776`），Python 3.11.0 / node v25.8.0 / pytest 9.2.0
  - 环境差异说明：worktree 默认无 `node_modules`；按 CI 的 `npm ci` 前置等价处理，临时软链主仓 `node_modules` 后跑全量（跑完已删除）。不做该处理时 `ops/monitoring/tests/test_configure.py:220-223` 会因缺 wrangler 报环境性失败，属工作区差异，不是本改动引入。

---

## 1. 20 处逐点语义核验（20/20 成立）

判据：①计时对象是「退出码/输出」型断言；②该用例内没有 `elapsed`/`monotonic` 耗时断言与本次超时耦合；③30 秒是有限值，真挂死仍会失败（`subprocess.run` → `TimeoutExpired`；`_run_delivery_process` → killpg + 返回 124）。

| # | 文件:行 | 计时对象 | 断言类型（证据行） | 耗时断言耦合 | 结论 |
|---|---|---|---|---|---|
| 1 | ops/monitoring/tests/test_benefit_capture_restore.py:526 | `benefit_capture.py` 第二进程 | 退出码 1 + stderr 含 `capture_already_running`（:527） | 无 | 成立 |
| 2 | scripts/tests/test_327_fe_err_report.py:31 | `node --version` 可用性探针 | 返回 True/False 决定 skipif（:334/:358） | 无 | 成立 |
| 3 | scripts/tests/test_codex_alert_context_20261106.py:78 | bash 解析/正文片段 | 退出码 ∈(0,1)（:79）+ 正文内容断言 | 无 | 成立 |
| 4 | scripts/tests/test_codex_r2_pending_handoff_20261106.py:138 | producer 适配器 | `check=True` + 后续产物/记录断言 | 无 | 成立 |
| 5 | 同上:155 | `r2_pending_context.py` helper | 退出码 + stdout（调用方断言） | 无 | 成立 |
| 6 | 同上:168 | 真 JSON 解析探针（subTest） | 退出码 0 + stdout 期望值（:169） | 无 | 成立 |
| 7 | 同上:170 | 非法 JSON 探针 | 退出码 0 + `invalid_result`（:172） | 无 | 成立 |
| 8 | 同上:186 | 越界解析探针 | 非零退出 + stderr `ForbiddenParser`（:187） | 无 | 成立 |
| 9 | 同上:191 | 正控（本地写） | 退出码 0 + 文件内容（:192） | 无 | 成立 |
| 10 | 同上:268 | `finalize_verify` bash | `check=True` + notifications 断言（:269） | 无 | 成立 |
| 11 | 同上:270 | `finalize_verify`（TEST_LIGHT_PENDING） | `check=True` + 消息内容断言（:271） | 无 | 成立 |
| 12 | scripts/tests/test_fof_nav_lock_nontruncate_20261109.py:53 | 独立 flock 竞争者 | 退出码 0/2（:66/:70/:107/:127） | 无 | 成立 |
| 13 | scripts/tests/test_ops_business_evidence.py:245 | `binding-candidate` CLI | `check=True` + stdout JSON（:246） | 无 | 成立 |
| 14 | scripts/tests/test_overfit_delivery_20261109.py:45 | 生产函数 `_run_delivery_process(..., 30)` | 返回码 == 0（:45） | 无 | 成立（测试意图是“管道不死锁”，非耗时） |
| 15 | 同上:201 | 子进程 `SystemExit(9)` | 返回码 == 9（:201） | 无 | 成立 |
| 16 | 同上:291 | overfit 包装层 bash 切片 | stdout == '75' + 参数文件（:292-293） | 无 | 成立 |
| 17 | 同上:318 | 子进程写日志后退出指定码 | 返回码 == rc + capsys 输出（:320-321） | 无 | 成立 |
| 18 | scripts/tests/test_r2_purge_delivery_20261110.py:219 | `_mirror_r2_lock_events` bash | 退出码 0 + 日志行（:220-221） | 无 | 成立 |
| 19 | 同上:246 | `_dump_kill_tail`+mirror bash | 退出码 0 + 日志行（:247-249） | 无 | 成立 |
| 20 | 同上:259 | mirror 第二轮 | 退出码 0 + 日志行（:260-261） | 无 | 成立 |

补充核验：

- 8 个文件全量 grep `timeout=`/`TimeoutExpired`/`elapsed`/`perf_counter`/`monotonic`/`time.time`：**被改的 20 处均无耗时断言**；文件内存在的耗时断言都在未改用例里（见 §4）。
- 三处被删的 `3/2/3` 是 `_run_delivery_process(cmd, env, timeout)` 的第三位置参数（生产函数自身的超时），替换为 `CHILD_TIMEOUT`；函数语义为到点 SIGTERM→SIGKILL→返回 124（`scripts/overfit_monitor.py:2202-2230`），30 秒仍是有限上界，真挂死会红。
- `test_benefit_capture_restore.py` 改点：若第二进程回归为“等锁不放”，父进程要等 `run` 返回后才放闸，30 秒到点仍 `TimeoutExpired` 变红，不会变绿；判别力保持。
- `test_327` 的探针本身是 `except Exception → False` 的 skip 语义（改动前就如此），30 秒不改变行为，只减少慢启动误 skip。

## 2. 判别力变异（3 处，代码级变异，测完已复原）

变异均改「被测代码」而非改断言，验证放宽超时后用例仍能抓真回归；每次复原后 `git status --porcelain` 为空。

| 变异 | 位置 | 变异内容 | 结果 |
|---|---|---|---|
| A 锁截断 | `app/collector/public_fund.py:630` | `open(lock_path, "a")` → `"w"`（截断协调文件） | `pytest -q scripts/tests/test_fof_nav_lock_nontruncate_20261109.py` → **2 failed, 3 passed in 0.92s** |
| B 事件去重失效 | `scripts/r2_upload_async.sh:204` | awk `NR > seen` → `NR >= 0`（重复镜像事件） | `pytest -q ...::test_async_retains_lock_event_snapshots_without_duplicates` → **1 failed in 0.13s**（:221 断言） |
| C 包装层吞失败 | `scripts/overfit_monitor.sh:59` | publish-only 调用追加 `|| true`（吞掉 75 退出码） | `pytest -q ...::test_wrapper_publish_only_propagates_failure_without_business_execution` → **1 failed in 0.42s**（:292 断言） |

结论：3/3 变异均变红，放宽超时没有把用例变成“永远绿”。

## 3. 独立全仓扫描与实施方分类对账

扫描口径：对 `scripts/tests/` + `ops/monitoring/tests/` 做 AST 扫描，取 `subprocess.run/call/check_call/check_output/Popen` 与进程 `communicate/wait` 的 `timeout` 字面量 ≤5；共 **37 条候选**，排除 3 条纯 threading（`Event.wait`/`Barrier.wait`）后 **34 条子进程相关**（含 1 个不被 pytest 收集的手工脚本）。

分类（A=启动/退出码型且无耗时断言；B=超时作控制流/杀进程；C=与 elapsed 断言耦合；D=故意设小超时验证超时行为；E=已启动后的完成等待/负控桩/非收集脚本）：

- **A 类且本批已放宽（20 处）**：即 §1 的 8 文件 20 处，与实施方进度文件“4+3+8+1+1+1+1=19，加 ops 1 处=20”对账一致。
- **A 类但本批未放宽（差集，报主控待办，不阻断本批）**：
  - `ops/monitoring/tests/test_benefit_policy.py:121-124`（`run_cli` 启动 `benefit_policy.py`，断言退出码+stdout；该文件无 `monotonic/elapsed` 断言）
  - `ops/monitoring/tests/test_benefit_policy.py:322-324`（同上，disabled 分支）
  - `ops/monitoring/tests/test_benefits.py:306-308`（启动 `benefits.py export`，断言退出码+stdout；文件内 `elapsed<1` 断言在另一个用例 :368-380，与本处不耦合）
  - 低风险原生工具探针：`scripts/tests/test_d1_metrics_evidence_20261111.py:450`（git）、`:507`/`:635`（ps）；`scripts/tests/test_fund_index_reconnect_20261109.py:288`/`:372`（ps）
- **B 类（超时作控制流，保留正确）**：`test_fof_nav_lock_nontruncate_20261109.py:102/105`（TimeoutExpired→kill）、`test_freeze_persistence_20261109.py:152/179/212`、`test_ops_monitor_delivery.py:40/42`、`test_ops_monitor_late_ack_20261114.py:40/42`、`test_ops_quiet_unit_20261111.py:255`、`test_r2_purge_delivery_20261110.py:340/395`、`test_d1_metrics_evidence_20261111.py:573/577/640/641`、`ops/monitoring/tests/smoke_benefits_pipeline.py:111`
- **C 类（与耗时断言耦合，不可放宽）**：`ops/monitoring/tests/test_benefit_capture_restore.py:556`（外层 3s + `elapsed<3`，:560）、`test_d1_metrics_evidence_20261111.py:502`（8s + `elapsed<5`，:503）、同文件 `:628`（6s + `elapsed<5`，:629）、`test_overfit_delivery_20261109.py:55`（.3s + `elapsed<4`，:56）、`test_r2_lock_a_small_lane_20261023.py:236`（`elapsed<1.0`）
- **D 类（故意小超时验证超时行为）**：`test_overfit_delivery_20261109.py:55`（.3s → 期望 124）、`test_benefit_capture_restore.py:556`（被测 CLI 自带 0.4s 看门狗 + 外层 3s）
- **E 类（已启动后的完成等待/负控桩/非收集脚本）**：`test_benefit_capture_restore.py:528`（`proc.communicate` 放闸后收尾，5s；边界项）、`test_d1_metrics_evidence_20261111.py:422/427`（放闸后 communicate）、`test_codex_r2_alert_delivery.py:100`（负控 lambda，Popen 已被打桩拒绝，永不真跑）、`risk-assessment-browser-20261107.py:232/235`（手工脚本，不被 pytest 收集）

另：同族「非 subprocess timeout 参数」的启动/就绪等待（本批口径之外，建议下一批评估；均为“启动型 + 无耗时断言”，负载下仍可能假红）：

- `ops/monitoring/tests/test_benefit_capture_restore.py:521` `select.select(...,3)`（同一改动用例，等子进程 LOCK_HELD；本批只放宽了后面的 `subprocess.run`，此处仍是 3s）
- `scripts/tests/test_fof_nav_lock_nontruncate_20261109.py:88` `select.select(...,5)`（等子进程取锁就绪）
- `scripts/tests/test_r2_purge_delivery_20261110.py:318`/`:354` `wait()` deadline 6s（等子进程 marker 就绪）
- `scripts/tests/test_codex_r2_pending_handoff_20261106.py:144-149` `wait_file`/`finish` 10s（余量较大）
- `ops/monitoring/tests/smoke_benefits_pipeline.py:381` `wait_json(..., timeout=5)`（自定义等待，CI 跑 smoke 时同样负载敏感）

## 4. 实施方 B 类判定抽查（2 处，均成立；附 1 处佐证）

1. `ops/monitoring/tests/test_benefit_capture_restore.py:555-560`：外层 `subprocess.run(..., timeout=3)` 前有 `started = time.monotonic()`，后有 `assert ... time.monotonic() - started < 3`；测试注入 `time.sleep(5)` 逼被测 CLI 的 0.4s 看门狗自断。放宽外层到 30 无法通过该 `elapsed<3` 断言，属真耗时语义，**判定成立（C/D 类）**。
2. `scripts/tests/test_overfit_delivery_20261109.py:48-56`：`fn(..., .3) == 124` + `elapsed < 4` + 5s 有界轮询验锁释放，是故意用小超时验证“超时回收/不泄漏”，放宽会失去测试意图，**判定成立（D 类）**。
3. 佐证 `scripts/tests/test_fof_nav_lock_nontruncate_20261109.py:100-106`：`communicate(..., timeout=5)` 的 `TimeoutExpired` 被捕获后 kill，再断言 `returncode == 0`；超时是杀进程控制流，放宽只会延迟失败，**判定成立（B 类）**。

未发现“其实是启动型却被判成时序语义”的漏判。

## 5. 全量测试独立复跑（原样末行，L56）

命令（worktree @ `d69398776`，含 worktree 无 node_modules 的等价处理）：

```
python3 -m pytest -q scripts/tests/ ops/monitoring/tests/
```

原样末行：`7605 passed, 7 skipped, 1 warning, 176 subtests passed in 1141.19s (0:19:01)`，`EXIT=0`（日志 `/tmp/review-full.log`，无 FAILED/ERROR）。

交叉核对：

- 8 个改动文件单独跑：`217 passed, 13 subtests passed in 59.18s`，`EXIT=0`（日志 `/tmp/review-targeted.log`）。
- 与实施方日志（`/tmp/full_pytest_test_robust.log`，scripts/tests 单面 `7348 passed, 7 skipped, 176 subtests passed in 1123.83s`）算术对账：7605 − 7348 = 257 = ops/monitoring/tests 的通过数，skipped 同为 7，面无矛盾。
- ops smoke 抽跑：
  - `python3 ops/monitoring/tests/smoke_local.py` → `{"passed": 35, ... "production_writes": 0, "real_notifications": 0}`，EXIT=0
  - `python3 ops/monitoring/tests/smoke_benefits_pipeline.py` → `"status": "PASS"`, `checks_passed: 30`, `production_actions: 0`，EXIT=0

## 6. CI 面 / 登记类计数面

- `git diff --name-status origin/main...HEAD`：仅 8 个测试文件（M），无生产脚本、无 `.github/workflows`、无数据产物。
- 新增 `CHILD_TIMEOUT = 30` 为文件内局部常量，不是登记类计数/列表；全仓无对 pytest 通过数、用例数、超时值的硬编码断言（grep `.github/workflows/*.yml` 无计数断言）。
- ops workflow 的 paths 过滤覆盖 `ops/monitoring/**`、`test_r2_purge_delivery_*`、`test_codex_r2_pending_handoff_*`、`test_ops_business_evidence*`、`test_overfit_delivery_*` 等改动文件；ci.yml 跑 `scripts/tests/` 全量、ops workflow 跑 `ops/monitoring/tests` 全量——本批改动都会进 CI 断言面。
- L59 登记类计数面无影响（未改任何计数/列表常量）；CI job 超时预算不受影响（ops job 30min，正常全量约 19min；30s 仅单点挂死失败时的失败延迟）。
- 注：`test_327` 的 node 可用性探针仍是“探针失败→skip”的既有语义，本批未改变。

## 7. 历史 / 口径

- `git merge-base origin/main HEAD` = `057ced343`；分支 2 个 commit 线性（`b71f97316` → `d69398776`），无 merge/revert。
- 变更行逐行核对：只改超时数值、`CHILD_TIMEOUT` 常量与说明注释；无删除/重命名文件，无断言内容变更，无生产代码/数据/前端改动。
- §21 算法公示、§22 数据一致性、§24 前端防撕裂：本批均为 N/A（无算法/数据产物/前端源改动）。

## 8. 遗留 / 建议主控待办（均不阻断本批）

1. **同族生产侧假红源**：`scripts/codex_handoff.py:117` 的 `git(... timeout=1)`。2026-12-25 全量曾真实假红：`scripts/tests/test_codex_handoff.py::test_real_multiprocess_publish_ack_races_do_not_reset_receipts`，子进程 stderr=`codex_handoff: TimeoutExpired`（日志 `/tmp/pytest-441-full3.log:123`）。本批口径是“只改测试文件”，改生产超时属行为变更，需另批按 §5.9/§23.7 评估，建议主控列入待办。
2. **差集清单**：§3 的 A 类未放宽项（`test_benefit_policy.py` 2 处、`test_benefits.py` 1 处为主；d1/fund 的 ps/git 探针为低风险）。
3. **同族非 subprocess timeout 的启动等待**：§3 末的 `select`/deadline/`wait_json`，其中 `test_benefit_capture_restore.py:521` 与被改用例同测，仍可能因启动慢假红。
4. **“今天两次全量假红”依据核验**：本机 `/tmp` 找到 1 条直接证据（`/tmp/pytest-integration-20261227.log`：`test_wrapper_publish_only_propagates_failure_without_business_execution` 3s 超时；该面 `1 failed, 7347 passed ... in 1138.69s`）。同段 13:15 全量的 `test_364...gzip` 失败属另一类（非超时），不计入本依据；不影响 20 处“只兜挂死”的语义判定成立。

## 9. 尺子验证行（§10.0）与边界对账（§10.8）

- 尺子验证：①变异探针 3/3 先红后复原（`git status --porcelain` 空）；②全量用真实测试套件与真实生产代码，无人工假样本；③探针只读+跑既有测试，未 source/exec 业务脚本主体；④测试/冒烟均零真实外发（smoke 报告 `real_notifications: 0` / `production_actions: 0`）。
- 独立边界清单与实施方对账：输入域（20/20 覆盖，无差集）/状态组合（TimeoutExpired 捕获与未捕获，B/C/D 均判对）/时序（无 elapsed 耦合）/上下游（overfit 生产函数 timeout 参数语义已核）/极端值（30s 有限上界）/回退（无 fallback 改动）/并发重入（并行子进程只影响失败延迟）——两边均覆盖；差集只在 §3 的“未放宽启动等待/ops CLI 启动型”项，已列主控待办。
- 说明：实施方的 A/B/C/D/E 文字分类未见落档（分支仅代码+进度文件），本节对账依据其实际改动面（20 处 A 类）与未改面推导，差异即 §3 差集。
