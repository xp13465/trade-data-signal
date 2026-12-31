# #468 审查报告:codex_handoff `.lock` 并发首创建伪 ENOENT 有界重试(reviewer 独立审查)

- 审查对象:`feat/codexhandoff-race-fix-20261229` @ `4d3aeb226`(代码修复 commit `77926485e`,基点=集成 tip `0cae89a1d`,merge-base 实测一致)
- 审查人:reviewer agent(独立 fresh context,只读+只跑验证,未改业务代码)
- 审查日期:2026-12-31
- **结论:PASS(放行 merge)**
- 改动分级:B 级②(逻辑改动、有隐藏影响面:多进程并发+Claude Code hook 链路)——已按完整口径审查(影响面+边界独立复核+目标用例+harness)

## 一、三句 claim 独立核实(不采信实施方自述)

### claim a:修复点形态正确 + 重试语义保留 —— PASS

逐字读 `git show 77926485e` diff 与修复后 `codex_handoff.py:132-165` 全函数:

1. **确为无 O_EXCL 的同族点**:修复的 open 调用为 `os.open(".lock", O_CREAT|O_RDWR|O_NOFOLLOW|O_NONBLOCK, 0o600, dir_fd=fd)`(scripts/codex_handoff.py:138-139),**无 O_EXCL** ⇒ O_CREAT 幂等(存在即打开),重试安全、必然收敛。
2. **重试只精确捕 FileNotFoundError(ENOENT)**:symlink 情形 O_NOFOLLOW→ELOOP、权限情形 EACCES 等均不进重试分支,不会误吞无关错误。
3. **超时放行原异常,不吞真错误**:`except FileNotFoundError: ... if time.monotonic() >= deadline: raise` —— 裸 `raise` 保留原异常类型+traceback。「inbox 真消失」场景(dir_fd 已打开但目录被删,openat 持续 ENOENT)重试到预算耗尽后放行**原 FileNotFoundError**,调用方行为语义与修复前一致:
   - `status`(:309-314)`except FileNotFoundError: return []` —— 仍返回空列表,仅最多延迟 wait 秒(见 §四 差集1 处置);
   - `publish`(:264,create=True)/`acknowledge`(:289)未捕获该异常 → 非零退出码报 `codex_handoff: FileNotFoundError`,与修复前签名一致(正是生产断言看到的 stderr)。
4. **共享 deadline 有意设计**:deadline 在 open 前一次性计算,open 重试与 flock 等待共享同一 wait 预算(实施报告 §三 已声明,属设计选择,详见 §四 对账表)。

### claim b:单跑目标用例 ×5 绿(本审查者亲跑)—— PASS

本机实测(worktree @4d3aeb226,venv pytest),`scripts/tests/test_codex_handoff.py::test_real_multiprocess_publish_ack_races_do_not_reset_receipts` 连跑 5 次:

| 第 n 次 | 结果 | 耗时 |
|---|---|---|
| 1 | 1 passed | 1.20s |
| 2 | 1 passed | 1.20s |
| 3 | 1 passed | 8.37s |
| 4 | 1 passed | 1.23s |
| 5 | 1 passed | 1.11s |

5/5 绿;耗时 1.1~8.4s 波动与实施方报告「0.8~8s 波动」一致(竞态窗真实存在,修复后收敛)。

### claim c:全量末行 + 组合跑 —— PASS

1. **组合跑(亲跑)**:`pytest -q scripts/tests/test_codex_handoff.py scripts/tests/test_brief_push_ledger_20261228.py` → **59 passed in 36.86s**,与实施方「rebase 后组合 59 passed」逐字同数。
2. **全量采信依据**(按派单约定不重跑 19 分钟全量):
   - 回填 commit `4d3aeb226` message 末行逐字 `7390 passed, 7 skipped, 176 subtests passed in 1130.14s (0:18:50)` 与实施报告 §七第二轮完全一致;
   - 交叉锚点:集成分支构建报告 commit `0cae89a1d`(subject「全量7390 passed 0 failed」)与集成分支 12-29 绿跑同数,「集成内容+本修复=全绿」的加法自洽;
   - `git diff --stat 0cae89a1d 4d3aeb226` = 恰好 3 文件(codex_handoff.py +17/-3、报告 76 行、pending-index +4),无越界改动;worktree 工作区对 4d3aeb226 干净(porcelain 0 行)。

## 二、根因机制独立复现(微基准可信度抽查)—— 高置信度

**实施方主张**:macOS openat(O_CREAT) 多进程并发首次创建同名文件偶发伪 ENOENT(300 轮×8 进程 3 次)。

**独立复现**:审查者亲跑实施方微基准 `/tmp/microtest2_firstcreate.py 300`(脚本只碰 tempfile.mkdtemp() 临时目录、不 import 业务代码、flag 组合与 codex_handoff.py:138 逐位一致,内容先读后跑):

```
TOTAL failures: {'errno=2 FileNotFoundError': 3} in 300 rounds
```

**300 轮撞出 3 次 errno=2(ENOENT/FileNotFoundError),与实施方完全同数** —— 机制真实存在(POSIX 语义下 O_CREAT 并发应成功创建或 EEXIST,却返回 ENOENT),且 errno=2 与修复代码捕获的异常类型精确对应。根因主张成立,置信度:高(亲测复现)。

**修复后独立 harness 验证**:复制实施方复现 harness(`/tmp/repro_handoff_race.py`)改 REPO 指向审查者 worktree(原脚本硬编码实施 agent worktree 路径),跑 **100 轮 ALL GREEN**(每轮含阶段1 8×publish + 阶段2-4 publish/ack 交错 ×3;覆盖实施方「修复前 round30 复现」撞点 3 倍以上)。与实施方独立跑的 150 轮 ALL GREEN 互为独立确认。

## 三、同族暴露面核对(实施方列 4 处未改点,全部亲核)—— 登记准确

| 位置 | 实测 flags(亲读 4d3aeb226 版本) | O_CREAT 无 O_EXCL? |
|---|---|---|
| scripts/ops_business_evidence.py:96 | O_CREAT\|O_RDWR\|O_NOFOLLOW | ✓(同族) |
| scripts/ops_business_evidence.py:124 | O_CREAT\|O_RDWR\|O_NOFOLLOW | ✓(同族) |
| scripts/d1_metrics_evidence.py:207 | O_CREAT\|O_RDWR\|O_NOFOLLOW | ✓(同族) |
| ops/monitoring/benefit_capture.py:320 | O_RDWR\|O_CREAT\|O_NOFOLLOW\|O_NONBLOCK | ✓(同族,flag 组合与生产 :138 最接近) |
| scripts/standby_sync.py:1094 | O_RDWR\|O_CREAT | ✓(同族) |

四处行号与形态全部核实准确,处置(待主控拍板、不擅改,§23.7 冻结契约)合规。**同族点加固属拍板事项,不在本审查放行范围内,已由 pending-features-index #468 行登记。**

## 四、边界完整性独立复核(§10.8 对账表)

诚实标注次序缺陷:审查者读实施报告时已见过其七轴清单,无法严格"先不看";补救=按七轴框架基于代码本身独立重推,重点挖实施方未列维度。

| 维度 | 审查者独立推导 | 实施方七轴 | 对账结论 |
|---|---|---|---|
| 输入域:.lock 不存在(首创建竞态) | 有 | 有(边界1) | 两边都有,修复目标 |
| 输入域:.lock 已存在/symlink(ELOOP)/权限异常 | 有(行为不变:O_NOFOLLOW→ELOOP 不进重试) | 有(合并为"已存在/0600 校验照旧") | 两边都有 |
| 输入域:inbox 真消失 | 有(持续 ENOENT→放行原异常,类型不变) | 有(边界1"raise 保原语义") | 两边都有,判定合理 |
| 状态组合:publish/ack/status/hook 四动词 | 有 | 有(边界2,整文件 53 用例) | 两边都有(审查者实测 59 passed) |
| 时序:重试期间兄弟进程先建 .lock | 有(O_CREAT 幂等打开,收敛) | 有(harness 覆盖) | 两边都有 |
| 时序:共享 deadline——open 重试挤占 flock 预算 | 有(极端下 open 耗 2.99s→flock 首次 BlockingIOError 即报 "inbox busy";修复前 flock 独享完整 wait) | 半有(§三/边界4 声明"共享同一 deadline"但未点破 flock 预算被挤占的极端表现) | **半差集**,处置见下 |
| 上下游:hook 双层超时梯度 | 有(内层 SIGALRM 4s 实测 :410-411 + settings.json 外层 timeout=5s,hook wait=0.5<4<5 梯度成立) | 有(边界4"4s SIGALRM") | 两边都有,实测确认梯度正确 |
| 上下游:status 延迟放大 | 有(inbox 消失时 status 从立即 [] 变最多 3s []——实施方证了"类型不变"未量化延迟) | **无** | **差集1**,处置见下 |
| 极端值:0.01s×≤300 次重试 CPU 开销 | 有(与 flock 循环同构,可控) | 有(边界5) | 两边都有 |
| 极端值:deadline `>=` 判定最多多 sleep 0.01s | 有(可忽略) | 无 | 差集(细枝末节,不处置) |
| 极端值:wait=0 调用方(未来) | 有(grep 现无:默认 3/hook 0.5;若传 0 → deadline=now → 首失败即 raise,行为同修复前,安全) | 无 | 差集(前瞻无害,注明) |
| 回退:超时放行原异常/整体 revert | 有(裸 raise;单 commit 干净回滚) | 有(边界6) | 两边都有 |
| 时序:open 成功后 fstat 前 .lock 被外部删(nlink=0→"unsafe lock") | 有 | 无 | **差集3**:pre-existing(该段代码本次未改,修复前后行为一致),按 §10.3① 注明不阻断 |

**差集处置(逐条)**:

- **差集1(status 延迟)**:亲核调用面——全仓 grep `codex_handoff` 的 status 调用仅见文档手动命令示例(docs/ops/codex-handoff-inbox.md:42),**无轮询/定时链路** ⇒ inbox 消失场景下 status 3s 一次性延迟无放大面。处置:标注不阻断(置信度不足 80,进滤除清单但此处显式列出供主控知悉)。
- **半差集(flock 预算挤占)**:属实施方有意设计("同为 inbox 瞬时竞争语义"),且伪 ENOENT 撞率极低(3/300 轮)、单次重试 0.01s 内大概率收敛,实际挤占可忽略;极端表现也只是从"等满 wait"变"提前报 inbox busy"(可重试异常,类型仍是 ValueError require 路径)。处置:标注设计意图+极端行为,不阻断。
- **差集3(fstat 前删除)**:pre-existing 非本次引入,§10.3① 走注明通道。

**结论:无阻断性差集,无需主控拍板项(同族点加固除外——已登记待拍板)。**

## 五、尺子验证行(§10.0)

| 探针/工具 | 先验内容 | 判别力证据 |
|---|---|---|
| /tmp/microtest2_firstcreate.py(微基准) | 先读全文:只碰 tempfile 临时目录、不 import 业务代码、flag 与生产 :138 逐位一致;无外发链路无需打桩 | 300 轮报出 3 次失败(非恒绿),且 errno=2 与修复捕获类型精确对应 |
| /tmp/repro_handoff_race.py 复制版(harness) | 先读全文:临时 inbox+/tmp/codex-reports 报告目录,不碰仓内/生产数据;发现硬编码实施方 worktree 路径已改指本审查 worktree;修复前判别力由实施方 round30 复现+本审查微基准同机制证明 | 修复后 100 轮 ALL GREEN 与实施方 150 轮互为独立确认 |
| pytest 官方 harness | venv 环境,目标用例+整文件+组合,输出如上 | 单跑波动(1.1~8.4s)证明测试真实触达竞态路径 |
| git 只读命令(cat-file/show/diff/grep @4d3aeb226) | 未 checkout 期间全部用 `git show 4d3aeb226:` 只读形态;唯一 checkout 是为跑 pytest/harness(detached+临时分支,已删净复原) | — |

## 六、冒烟影响面说明(§0 职责切割)

`docs/smoke-checklist.md` 全清单为站点数据产物/前端链路(overview/board_etf_map/intraday_snapshot 等),与本改动(纯 python 后端交接脚本,不进 deploy/数据产物/前端)零交集(grep handoff/codex 无命中)。本改动对应的 P0 冒烟点=目标用例+整文件 53 用例+多进程 harness,已全部亲跑绿。数据校验(check_data_integrity 等)不适用,无 tester 结论需引用。

## 七、finding 汇总

- 正式 finding(≥80 分):**0 条**
- 滤除低分项(<80,已滤但列明细供追问):另 4 条低分项已滤——①status 延迟放大(差集1,~60 分:验证为真但无放大面);②flock 预算挤占极端表现(半差集,~55 分:有意设计+实际可忽略);③deadline `>=` 判定多 sleep 0.01s(~20 分);④fstat 前删除竞态(~0 分 pre-existing,仅注明)。

## 八、验证环境与残留声明

- 审查 worktree:`/Users/linhuichen/code/trade/.claude/worktrees/agent-aa0661c38b4418cf0`(分支 `worktree-agent-aa0661c38b4418cf0`,审查中曾 detached @4d3aeb226 + 临时分支 rev-468-temp,均已复原/删除)
- python:`/Users/linhuichen/code/trade/.venv/bin/python`(3.11)
- 本审查自测全部为只读验证+pytest+harness,无真实外发(无通知链路触发)
- 残留后台任务:无(microtest2 与 harness 100 轮均已自然退出)

**最终结论:PASS。三句 claim 全部独立核实;根因机制亲测复现(300 轮 3 次同数);修复后 100 轮独立 harness 全绿;边界对账无阻断差集;同族 4 处登记准确且处置合规。放行 merge。**
