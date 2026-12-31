# codex_handoff `.lock` 并发创建伪 ENOENT 竞态修复(#468)

- 分支:`feat/codexhandoff-race-fix-20261229`(base=`43385b830` = origin/main,base-fresh 校验通过)
- 日期:2026-12-30(任务派发 2026-12-29,分支名沿用派单)
- 任务来源:main-merge 集成分支(feat/integration-20261229)全量跑红阻断合并
- 改动面:`scripts/codex_handoff.py` 单文件单函数(`inbox_lock`)

## 一、问题(已核事实)

- 断言输出:`AssertionError: [{"index":1,"code":1,"status":"invalid-or-missing-json-status","stderr":"codex_handoff: FileNotFoundError\n"}]`,出自 `scripts/tests/test_codex_handoff.py::test_real_multiprocess_publish_ack_races_do_not_reset_receipts` 阶段1(8 并行 publish)。
- 完整日志:`/tmp/mainmerge-integration-20261229.log`(L206-235;末行 `1 failed, 7389 passed, 7 skipped, 176 subtests passed in 1083.75s`)。
- 同批代码(集成 tip `0cae89a1d` vs origin/main `43385b830`)对 `test_codex_handoff.py` 与 `codex_handoff.py` **零 diff**(实测 `git diff 43385b830 0cae89a1d -- <两文件>` 为空)⇒ worktree 绿 / 主仓红 = 同代码不同撞率,不是环境逻辑差异。

## 二、判别过程(顺序依赖+环境依赖双轴)

1. **复现判**:worktree 单跑 ×5 全绿(0.8~8s 波动提示竞态窗存在)→ 按台账 L56 不判 flaky,继续挖。
2. **环境差异判**:主仓 vs worktree 差异点(project/git-common-dir 实测两环境下 `project_key` 归同一路径;CWD 不参与 publish 路径解析)均排除后,定位到失败签名在 `os.open(".lock", O_CREAT, dir_fd=fd)`。
3. **隔离复现 harness**(`/tmp/repro_handoff_race.py`,复刻测试四阶段):120 轮中 **round 30 复现同签名**(child[1], code=1, FileNotFoundError)——证明与主仓/worktree 环境无关,纯并发撞率问题。
4. **诊断桩**(临时 traceback + fd/root inode 探针,已移除):失败现场目录存在、fd 与磁盘 inode 一致(379586650)、listdir 可见 `.lock` ⇒ 不是目录消失/替换,是 openat 系统调用本身伪 ENOENT。
5. **微基准钉死机制**(`/tmp/microtest2_firstcreate.py`):每轮清场 `.lock`,8 进程并发各做**一次** `open(".lock", O_CREAT|O_RDWR|O_NOFOLLOW|O_NONBLOCK, dir_fd=fd)`——300 轮出现 **3 次 ENOENT**。这是 macOS openat 在「多进程并发首次创建同名文件」时的偶发伪失败(POSIX 语义应成功创建或 EEXIST);与生产 1/30 轮撞率同量级。

## 三、修复(根因点单点修)

`scripts/codex_handoff.py` `inbox_lock`:`.lock` 的 open 包一层有界重试——ENOENT 时在既有 `wait` 预算内重试(0.01s 间隔),预算耗尽放行原 FileNotFoundError(保「inbox 真消失」的错误语义,不吞错不误导);O_CREAT 幂等(存在即打开),重试必然收敛。`wait` 预算与 flock 等待共享同一 deadline(同为「inbox 瞬时竞争」语义)。

## 四、验收证据(§5.7 证据用例,事先定)

| 用例 | 修复前 | 修复后 |
|---|---|---|
| 隔离 harness 120~150 轮 | round 30 挂(同生产签名) | **150 轮 ALL GREEN** |
| 单跑目标用例 ×5 | 绿(不稳定耗时) | **5/5 绿** |
| 整文件组合 `pytest scripts/tests/test_codex_handoff.py` | — | **53 passed** |
| 微基准2(300 轮×8 进程纯创建竞态) | 3 次 ENOENT | —(代码层重试后不可能外泄) |
| 全量 `pytest -q scripts/tests/` | 1 failed | **见本文件第五节末行(逐字)** |

## 五、自验清单(§23.2 修 bug 三铁律 + §5.8③ 边界维度)

**同类错误面清单(grep `O_CREAT` 全仓,排除 O_EXCL 唯一名场景)**:

| 位置 | 场景 | 处置 |
|---|---|---|
| `scripts/codex_handoff.py:137` `.lock` | 本次失败点 | **已修** |
| `scripts/codex_handoff.py:171` atomic_json tmp | O_EXCL + uuid 唯一名,无并发同名创建,免疫 | 不改 |
| `scripts/ops_business_evidence.py:96/124` 索引锁 | O_CREAT 无 O_EXCL,同族暴露(理论可撞) | **待主控拍板**(无失败证据,不擅改 §23.7) |
| `scripts/d1_metrics_evidence.py:207` | 同族暴露 | 待主控拍板 |
| `ops/monitoring/benefit_capture.py:320` `.capture.lock` | 同族暴露 | 待主控拍板 |
| `scripts/standby_sync.py:1094` lock_file | 同族暴露 | 待主控拍板 |

**边界维度清单(tester skill §5.3.1 七轴)**:

1. 输入域:`.lock` 不存在(首次创建竞态窗)/已存在/权限异常(0600 校验照旧)——测(harness+整文件);`--inbox` 真消失——不单独测,代码路径 `raise` 保原语义(review 可读核)。
2. 状态组合:publish/ack/status/hook 四动词过 `inbox_lock`——测(整文件 53 用例全覆盖四动词)。
3. 时序:8 进发首创建/中途加入(flock 排队)/wait 预算耗尽——测(前二由 harness 覆盖;预算耗尽路径逻辑为直接 raise,静态可核)。
4. 上下游依赖:`wait` 预算与 flock 共享 deadline,总预算不超 hook 4s SIGALRM(hook wait=0.5,重试最多 0.5s 后放行原异常;publish wait=3s<4s)——测(hook 用例含锁竞争路径)。
5. 极端值:预算内高频 ENOENT 重试(0.01s 间隔×300 次)——不单测,重试循环与 flock 循环同构,已被 flock 路径多年验证。
6. 回退路径:重试耗尽放行原 FileNotFoundError——不测运行时,review 读代码核语义(`raise` 而非吞)。
7. 并发与重入:正是本次修复对象——测(150 轮 harness+53 用例)。

## 六、验证命令(可独立复现)

- 隔离复现(修复前):`/Users/linhuichen/code/trade/.venv/bin/python /tmp/repro_handoff_race.py 120`(round 30 挂)
- 机制微基准:`/Users/linhuichen/code/trade/.venv/bin/python /tmp/microtest2_firstcreate.py 300`(3 次 ENOENT)
- 回归:同 harness 修复后 150 轮 ALL GREEN;`pytest -q scripts/tests/test_codex_handoff.py` → 53 passed
- 全量:`pytest -q scripts/tests/` →(见下)

## 七、全量末行(逐字,§L56)

**第一轮(基于 origin/main=43385b830)**:`1 failed, 7371 passed, 7 skipped, 1 warning, 176 subtests passed in 1141.40s (0:19:01)` —— 唯一 failed 是 `test_brief_push_ledger_20261228.py::test_main_no_subscribers_zero_change`,与本修复无关:它是 #465 时敏缺陷(用例 `--date` 默认取真实当天,跨日必红),**集成 tip `0cae89a1d` 已含修复**(brief-date-fix-20261229 分支,`monkeypatch.setattr(sys, "argv", ["brief_push.py", "--date", DATE])`),而 origin/main 尚未有(被本任务修的红挡住未推)。实测证据:`git diff 43385b830 0cae89a1d --stat` 含 `scripts/tests/test_brief_push_ledger_20261228.py | 11 +-` + `docs/ops/brief-date-fix-20261229.md`。

**第二轮(基于集成 tip 0cae89a1d + 本修复,rebase 后跑)**:`7390 passed, 7 skipped, 176 subtests passed in 1130.14s (0:18:50)` —— **0 failed**,测试总数 7390 与集成分支 12-29 绿跑(worktree 全量)完全一致,即「集成内容 + 本修复 = 全绿」,main-merge 阻断红解除。rebase 后另验:目标用例单跑 ×5 全绿 + `test_codex_handoff.py`+`test_brief_push_ledger_20261228.py` 组合 59 passed(#465 修复后 brief_push 6 用例同批绿)。

## 八、rebase 记录

- 初版 commit 8b4568f96 基于 origin/main(43385b830);因 origin/main 尚未含集成五分支(#465 修复在内),基于它的全量会捡到已知时敏红,故 rebase 到集成 tip 0cae89a1d(=主仓 main 半合并态 HEAD,亦是 main-merge 真实合并目标)。
- rebase 唯一冲突 = `docs/pending-features-index.md` 表尾(集成侧新增 #463-#466 行 vs 我方追加 #468 段),解法=两侧全保留,零信息丢失;`scripts/codex_handoff.py` 无冲突(集成对它零改动,与前述 diff 核对一致)。
- rebase 后分支:feat/codexhandoff-race-fix-20261229,base-fresh 校验对 origin/main 通过(origin/main 为 HEAD 祖先)。
