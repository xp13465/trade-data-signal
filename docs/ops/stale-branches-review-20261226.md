# 7 支未合并旧分支去留评审（2026-12-26）

> 范围：`codex/healthcheck-20261110-evening`、`codex/legacy-alert-lifecycle-20261111`、`codex/notify-regressions-20261105`、`codex/reviewer`、`codex/worker375-log-diagnostic-20261110`、`feat/fix-258-s06-budget`、`feat/notify-p2-fixes-20261105`（均不在 `origin/main` 祖先链上）。
> 性质：**只读评审**。未删除任何分支、未 push 任何旧分支、未改业务代码；本文件是本任务唯一新增产物（分支 `feat/stale-branches-review-20261226`）。
> 前提事实：7 支的本地 tip 与 `origin/<同名>` tip **逐一相等**（远端均已存在），所以「删本地分支」不等于「删远端分支」，后续无论删哪一侧都要另做 §25 备份与可逆核验。

## 0. 方法与口径（可复跑）

- **不用三点 diff 判独有**（memory `git-three-dot-diff-false-novelty`）：差集用 `git diff --name-status $(git merge-base origin/main <br>) <br>`。
- **「main 是否已有等价内容」三路交叉**：① `git cherry -v origin/main <br>`（patch-id 判等价补丁）② 逐文件 `git rev-parse <br>:<path>` vs `git rev-parse origin/main:<path>`（blob 逐位）③ 功能串/函数名/行号 grep main 实物。
- **实测验证一处**（notify P2-01）：把 `origin/main:scripts` 全量导出到 `/tmp` 镜像，在镜像里跑分支自带测试；**不写仓库工作区**。命令见 §2.7 与 §4。

## 1. 一句话结论

| # | 分支 | 最后提交（日期 / 主题） | 独有提交 / 文件+diff | 与 main 内容覆盖（判据） | 建议 |
|---|---|---|---|---|---|
| 1 | `codex/healthcheck-20261110-evening` | 2026-11-10 20:24 `docs: normalize generated task list trailing newline` | 2 / 8 文件 **+1549 / -0** | 8 文件全不在 main；但 main 自己写明「旧 22 项审计已在该分支发布、不在 main」，HC05-22 仍待办且 pending 索引零登记 | **保留**（HC05-22 唯一完整审计源；迁摘要进 main 后可删） |
| 2 | `codex/legacy-alert-lifecycle-20261111` | 2026-11-11 19:08 `test(ops): load real ownership helper in recovery fixtures` | 3 / 33 文件 **+1676 / -312** | `git cherry` **3/3 等价已在 main**；文档/测试 blob 逐位相同，代码文件 main 更全（后续演进） | **可删** |
| 3 | `codex/notify-regressions-20261105` | 2026-11-05 18:16 `test: add draft notify metadata-failure and delivery conservation regressions` | 1 / 2 文件 **+605 / -0** | 内容被 `feat/notify-p2-fixes-20261105` 完整包含（文档 blob 相同；测试是该分支的旧版） | **可删**（前提：第 7 支保留） |
| 4 | `codex/reviewer` | 2026-11-09 07:56 `docs(alerts): supersede release advice with persistence and CI blockers` | 3 / 3 文件 **+51 / -4** | fixture 修复 patch-id 等价已在 main；唯一独有是「BLOCKED 状态快照」，其 P1 已被 main 另一路修复 | **可删** |
| 5 | `codex/worker375-log-diagnostic-20261110` | 2026-11-10 13:17 `fix(diagnostic): HTML或截断响应块不再提供HTTP事实` | 4 / 1 文件 **+240 / -0** | 单个一次性 GitHub Actions 诊断 workflow，自述「Temporary audit branch only…never merge」；诊断结论已落 main 文档 | **可删**（纯临时） |
| 6 | `feat/fix-258-s06-budget` | 2026-10-17 22:36 `test(258): test_239 断言对齐 E1 新调用形态(F1)` | 4（含 1 merge）/ 4 文件 **+268 / -5** | E1 脚本补丁未进 main；同根因已由 main 2026-10-28 `62a069228`（域锁+等锁 600<run_to 900）与 10-30 #364 工作预算另行闭环 | **可删**（superseded；附 pending 索引指针需订正） |
| 7 | `feat/notify-p2-fixes-20261105` | 2026-11-07 15:39 `test(notify-closeout): 从 WRITERS 去掉 digest_state 消除 post-merge 必红 8 用例` | 4（含 1 merge）/ 4 文件 **+768 / -9** | P2-01 **仍未在 main 落地**（main 实测 16/16 用例红，分支补丁可干净应用并转绿）；main 文档把该项列为「待 Claude review、无业务决定」 | **保留**（有明确未落地价值，需拍板后走审查） |

## 2. 逐支证据

### 2.1 `codex/healthcheck-20261110-evening` → 保留

- tip `87ecfdc1c`（2026-11-10 20:24:47 +0800），merge-base `f35437a69`，独有 2 提交，`8 files changed, 1549 insertions(+)`。
- 内容全部是 `docs/codex-reviews/healthcheck-20261110-evening/` 下 8 个文件（report.md 147 行 / tasks.json 379 行 / tasks.md 709 行 / snapshot.json / evidence-manifest.json / generate_tasks.py / README / handoff），**无代码改动**；8 个路径在 `origin/main` 逐一 `cat-file -e` = 不存在。
- 内容性质：2026-11-10 晚间体检的 22 项建议（HC-01…HC-22），报告自述「22 项均为建议，未实施、未认领」。
- main 的后来内容：
  - `docs/codex-reviews/healthcheck-wave1-20261110/README.md:17`：「仅HC01-04本次实施；HC05-22仍独立待办。旧22项审计已在`codex/healthcheck-20261110-evening`发布，固定head 87ecfdc1，不在当前main。」
  - HC01-04 已由 main `e1e356109`（merge: include reviewed HC01-04 in ops recovery integration）落地。
  - `docs/pending-features-index.md` grep `HC-0[5-9]/HC-1[0-9]/HC-2[0-2]` = **0 命中** ⇒ HC05-22 尚未进入单一事实源。
  - 该 README 给的「旧审计可读入口」是本机 worktree 路径；实测 `/Users/linhuichen/code/trade/.claude/worktrees/*healthcheck*` **已不存在** ⇒ 远端分支是这份审计目前唯一持久载体。
- 判定：**保留**。若要删，前置条件 = 先把 HC05-22 摘要（至少 id+标题+一句依据）迁入 `docs/pending-features-index.md` 或 main 的 docs，再按 §25 备份后删。

### 2.2 `codex/legacy-alert-lifecycle-20261111` → 可删

- tip `b9ae20875`（2026-11-11 19:08:58 +0800），merge-base `30df57e6b`，独有 3 提交，`33 files changed, 1676 insertions(+), 312 deletions(-)`。
- `git cherry -v origin/main`：3 条全部 `-`（等价补丁已在 main）：
  - `e99879799 fix(ops): bind S06 and heartbeat alerts to incident receipts`
  - `b1eb3f385 fix(ops): preserve producer health across schedule snapshots`
  - `b9ae20875 test(ops): load real ownership helper in recovery fixtures`
- blob 逐位：`docs/codex-reviews/legacy-alert-lifecycle-20261111/**`（README、ci-fixture-followup、evidence/*、schedule_dependency.py）与 `scripts/tests/test_legacy_ops_lifecycle_20261111.py`、`test_recovery_fixture_ownership_20261111.py` 等 **全部 SAME**。
- 代码文件 `DIFF` 是 **main 更全**而非分支独有：`scripts/ops_legacy_events.py` main 版 L23-24 扩到 7 个 producer 前缀 + L29 `UNOBSERVABLE_DEDUP_WINDOW = 6 * 3600` + L66 run fence；`scripts/schedule_monitor.sh` 比分支多 848 行。
- 判定：**可删**（零信息损失；合入反而倒退）。

### 2.3 `codex/notify-regressions-20261105` → 可删（依赖第 7 支保留）

- tip `0d1bc0fdc`（2026-11-05 18:16:12 +0800），merge-base `6c1493aea`，独有 1 提交，`2 files changed, 605 insertions(+)`：`docs/ops/codex-notify-regressions-20261105.md` + `scripts/tests/test_codex_notify_closeout_regressions.py`。
- 该分支后被 `feat/notify-p2-fixes-20261105` 的 merge `ae5450b1c` 原样带入：
  - 文档 blob：`f1e9d80b4f`，两分支 **SAME**。
  - 测试文件：本分支 `c19f260ec9`（430 行）vs 第 7 支 `d6aad2c772`（434 行），差异仅「去掉 digest_state 写路径」（第 7 支为消除 post-merge 必红而更新，见 `22b057ffc`）。
- main 里两文件均不存在（`in_main=NO`），但它们的设计与断言原样存在于第 7 支。
- 判定：**可删**，前提是第 7 支保留。若第 7 支也决定删，则本支的「故障注入契约」会失去唯一代码载体，需先迁移。

### 2.4 `codex/reviewer` → 可删

- tip `4f827e81f`（2026-11-09 07:56:23 +0800），merge-base `8840c79d7`，独有 3 提交，`3 files changed, 51 insertions(+), 4 deletions(-)`。
- `git cherry`：`16a260201 test(backup): make module reload fixture independent of developer env` = `-`（等价已在 main）；`d22287c78` 的 7 行 fixture 补丁也已在 main 的同一测试里（main `scripts/tests/test_backup_source_proof_20261109.py:91-93` 有 dummy `.env` 注释与写入）。
- 唯一独有 = `4f827e81f` 的两处状态文档：新增 `docs/codex-reviews/alert-rootfix-20261109/followup-blocked-20261109.md`（31 行）+ 把 `handoff.md` 改成「当前发布建议：BLOCKED」。
- 该 BLOCKED 的核心 P1（冻结快照并发覆盖）后来在 main 已治：`scripts/signal_kelly_backtest.py:2715-2721` 记录 `freeze_persistence` saved/failed；`scripts/tests/test_freeze_persistence_20261109.py:155-160、230-238` 断言 `.lock` 侧车 inode 稳定与三键并集。main 的 `handoff.md` 保持未 BLOCKED 版本。
- 判定：**可删**。独有内容是一份**已过期的状态快照**；保留会与 main 现状（已修复）相矛盾。

### 2.5 `codex/worker375-log-diagnostic-20261110` → 可删

- tip `22a558a6e`（2026-11-10 13:17:46 +0800），merge-base `41c567e6a`，独有 4 提交，`1 file changed, 240 insertions(+)`：`.github/workflows/worker375-log-diagnostic-20261110.yml`。
- 文件第 1 行自述：「Temporary audit branch only: retain after diagnosis; never merge into product main.」；触发条件写死为 `push` 到本分支同名路径，固定 job `129272109135` / run `42649615746` / head `6e3b2ea06`，只读并脱敏输出一条 `::notice`。
- 诊断结论已落 main：
  - `docs/codex-reviews/alert-takeover-20261110/progress-v3-evidence.json:40` 引用 `worker375-diagnostic-result-r4.json`；`generate_progress_v3.py:83` 按 workflow 标题汇总。
  - CF 发布 run `42649615746` 的失败事实与处置记录在 `docs/codex-reviews/alert-rootfix-20261109/final-acceptance-20261110.md:35`。
- 判定：**可删**（纯临时一次性通道；无产品代码；需要复现时可按 tip hash 从分支历史取回）。

### 2.6 `feat/fix-258-s06-budget` → 可删（superseded；附一条记录订正）

- tip `68ad3944d`（2026-10-17 22:36:08 +0800），merge-base `422ce476a`，独有 4 提交（含 merge `7bab670d1`），`4 files changed, 268 insertions(+), 5 deletions(-)`。
- 分支内容：`scripts/s06_snapshot.sh` 把两个 R2 步骤拆「等锁段 1800 / 工作段 900 / shell 兜底 `run_to 2760`」；`scripts/upload_r2.py` 接两个 env；新增 `scripts/tests/test_258_s06_lock_wait_budget_20261017.py`（142 行，断言「旧形态 `run_to 900 upload_r2` 必须消失」）；`test_239` 断言对齐。
- 未进 main：`git cherry` 3 条全 `+`；`git log origin/main -S"R2_LOCK_WAIT_BUDGET" -- scripts/s06_snapshot.sh` 与 `-S"2760"` 均为 **空**（main 从未有过该实现）。
- 同根因在 main 另行闭环：
  - `62a069228`（2026-10-28）「按产物域分锁 + 锁等待/内层/外层三列梯度（治S06等锁870s被判rc=124）」：main `scripts/s06_snapshot.sh:133-136` 现为 `run_to 900 env R2_UPLOAD_LOCK_DOMAIN=data R2_UPLOAD_LOCK_TIMEOUT=600 …`，用「等锁上限 600 < run_to 900」保证等锁不吃光预算。
  - `upload_r2.py:425-432` 在 2026-10-30 #364 落了通用的 `R2_UPLOAD_WORK_TIMEOUT`（计时起点=拿到锁之后）。
  - main 已有 `scripts/tests/test_258_lock_work_budget_20261017.py`（308 行）覆盖 `with_lock --exec-timeout`、两段式接线与 `DUR_THRESHOLDS["s06_snapshot"]=6900`（`schedule_monitor.sh:2199`）。
  - 云上 2026-10-22 已把 s06 墙 3300→7020（`docs/pending-features-index.md:388`）。
- 记录订正（不影响去留）：`docs/pending-features-index.md:388` 写「已实施+复查 PASS（代码 @`9b710087f`）」，但 `9b710087f` 是本分支独有提交（`git merge-base --is-ancestor 9b710087f origin/main` = 否）。建议另单把该指针改成 main 实物 `62a069228`，避免「文档说已实施、main 查无此代码」。
- 判定：**可删**。分支自带测试的守护断言（`run_to 900` 必须消失）与 main 现行方案（保留 `run_to 900` + 等锁 600）冲突，若强行合入需重写测试与梯度表；收益已由 main 现方案覆盖。

### 2.7 `feat/notify-p2-fixes-20261105` → 保留

- tip `22b057ffc`（2026-11-07 15:39:06 +0800），merge-base `6f95913bf`，独有 4 提交（含 merge `ae5450b1c`），`4 files changed, 768 insertions(+), 9 deletions(-)`。
- 分支内容：
  - `fix(notify): P2-01 _chmod_like_target strict 语义`（`56e9fd8ff`）：把非 `FileNotFoundError` 的 `stat/chmod` OSError 由「吞掉后仍 replace」改为「上抛，由调用方 best-effort 接管 → 跳过 replace，旧 bytes+mode 保留」。
  - 测试 `test_notify_p2_01_send_not_blocked.py`（2 用例）+ `test_codex_notify_closeout_regressions.py`（434 行，16 个元数据故障参数化 + 守恒/并发用例）+ 文档 `docs/ops/codex-notify-regressions-20261105.md`。
- 未进 main 的实证：
  - main `scripts/notify.py:771-792` 的 `_chmod_like_target` **仍是吞错版**（`except OSError: return` + `except OSError: pass`）。
  - main 文档把该项列为待决候选：`docs/codex-reviews/20261105-closeout/README.md:52`「BACKEND-NEW-P2-01：同类权限 helper 吞掉异常 stat/chmod 后仍 replace…」；`ledger-reconciliation.json:40`「remain candidates for Claude review; no business decision made」。
- **实测（2026-12-26，只写 /tmp 镜像，不碰仓库工作区）**：
  1. `git archive origin/main scripts | tar -x -C /tmp/sbr-verify/repo` 得 main 当前 scripts 镜像；
  2. 跑分支测试：`pytest -q scripts/tests/test_codex_notify_closeout_regressions.py -k metadata_error` → **16 failed**（4 writer × stat/chmod × 0600/0640，失败点均为「旧 bytes/mode 被替换」）；
  3. 应用分支补丁：`git diff <base> feat/notify-p2-fixes-20261105 -- scripts/notify.py | patch -p1 --dry-run` → **DRYRUN_OK**（可干净应用到当前 main 的 notify.py）；
  4. 打上补丁后重跑 → **16 passed**；再跑 `test_notify_p2_01_send_not_blocked.py` → **2 passed**。
- 判定：**保留**（有明确、可复现的未落地价值）。注意这是**错误处理语义变更**（故障时由「照常发布新 bytes」改为「保留旧 bytes/mode」），按 §23.7 属于动已上线功能行为，需用户/主控拍板后走正常审查与六道关，不建议直接合。

## 3. 汇总建议（供主控拍板）

| 处置 | 分支 | 动作前置 |
|---|---|---|
| 可删 | `codex/legacy-alert-lifecycle-20261111`、`codex/notify-regressions-20261105`、`codex/reviewer`、`codex/worker375-log-diagnostic-20261110`、`feat/fix-258-s06-budget` | 删前按 §25：远端同名分支 vs 本地先确认；建议先打 bundle/记录 tip hash（本报告已给全部 tip）再删，保持可逆 |
| 保留 | `feat/notify-p2-fixes-20261105` | 拍板是否接受 P2-01 strict 语义；接受则 rebase/审查/补 §21 影响说明后走六道关 |
| 保留（可转「迁移后删」） | `codex/healthcheck-20261110-evening` | 把 HC05-22 摘要迁入 pending 索引或 main docs，再删 |

## 4. 附：本次全部命令锚点

```bash
# 差集与规模
git diff --stat $(git merge-base origin/main <br>) <br>
git diff --shortstat $(git merge-base origin/main <br>) <br>
# 等价补丁判定
git cherry -v origin/main <br>
# blob 逐位
git rev-parse <br>:<path>; git rev-parse origin/main:<path>
# 是否 main 祖先
git merge-base --is-ancestor <commit> origin/main
# 功能串
git grep -n "<token>" origin/main -- <path>
# P2-01 实测（/tmp 镜像，零仓库写入）
git archive origin/main scripts | tar -x -C /tmp/sbr-verify/repo
cd /tmp/sbr-verify/repo && PYTHONDONTWRITEBYTECODE=1 python3 -m pytest -q scripts/tests/test_codex_notify_closeout_regressions.py -k metadata_error
git diff <merge-base> feat/notify-p2-fixes-20261105 -- scripts/notify.py | patch -p1 --dry-run
```

> 诚实边界：本报告只判「内容是否已被 main 覆盖 / 是否有未落地价值」，不对「该不该现在实现」做价值排序；所有结论均带 commit/blob/文件:行号或实测输出。分支删除动作未执行。
