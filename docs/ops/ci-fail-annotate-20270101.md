# CI 失败注解根治:pytest 红时失败用例名匿名可见(ci-fail-annotate-20270101)

- 分支:`feat/ci-fail-annotate-20270101`(base = origin/main @ `5ea7e778d`)
- 日期:2027-01-01
- 类型:纯诊断信息增强(§23.7:零判定语义变更,成功路径零改动)
- 相关索引:pengding #449/#471(四次「无 token 看不到失败用例名」的登记与半截修复)

## 一、依据(§5.9 三验)

**① 问题真实存在(实测,全部匿名 API 可复核):**

| 时点 | 事件 | 证据 |
|---|---|---|
| 2026-12-20 | CI 主闸红,失败用例名不可见 | 台账 #449 记录 |
| 2026-12-26 | Ops workflow run 228 红,不可见 | #449;本日实测补证见下 |
| 2026-12-31 | Ops run237(52937331561)「完整脚本与运维组合回归」步红,#471 记「check-runs 注解无细节」 | 本日 API 复核(见下,该记录有误) |
| 2027-01-01 | 主闸 #1274 红,仍不可见(第 4 次复发) | 派单背景 |

本日(2027-01-01)匿名 API 实测:

- `GET /repos/xp13465/trade-data-signal/check-runs/{id}/annotations` 免鉴权可读 —— 通道确认。
- 12-26 run 51921975653:失败步骤 = `local-only` job 第 7 步「ops 断言面 pytest」(junit/`report_ci_tests.py` 未覆盖这步,注释解只有 `Process completed with exit code 1`)。**这步才是 12-26 真实卡点,不是组合回归步。**
- 12-31 run 52937331561:check-run `163894623746` 注解实测**已含** `脚本用例失败 | scripts.tests.test_462_r2_channel_fix_20261229::test_a_discriminating_power_normal_head`(来自 `report_ci_tests.py` 的 `::error`)—— 组合回归步的 junit→注解链 2026-11-07 起已在,且**真实验证过有效**。#471 登记「注解无细节」与实测不符(更正,不改写历史记录本身)。

**② 根因定位:**

- 三处 pytest 面,注解覆盖缺口如下(全仓 workflow grep `pytest` 穷举,共三处 pytest 执行步):
  1. `ci.yml` ⑧ 算法核心 pytest(主闸,12-20/01-01 两次红都卡这):只 tee 日志+artifact,无 `::error` 发射 → 缺口。
  2. `ops-monitoring-checks.yml`「ops 断言面 pytest」(local-only step 7,12-26 红在这):同款缺口。
  3. `ops-monitoring-checks.yml`「完整脚本与运维组合回归」:已有 `ops/monitoring/report_ci_tests.py` 做 junit→`::error`(覆盖,不动)。
- 机制:step 输出 `::error ...::消息` → 消息进该 check-run 注解 → 匿名 API 可读(12-31 注解实测反证成立)。

**③ 修复机制可达:** 补 1、2 两处:失败分支(`if: failure()`)调用新脚本解析 `-rf` 短摘要发 `::error`。成功路径字节零改动(新增 step 只在失败时运行);脚本恒 exit 0,不改门禁结论。

## 二、实现预期(§5.7②)

下次任一 CI pytest 步红时:**匿名 check-runs annotations API 返回的注解里出现失败用例 nodeid**(每步前 10 条逐条,>10 条时 notice 汇总总数),不再只有「Process completed with exit code 1」。

## 三、改动清单

| 文件 | 改动 |
|---|---|
| `scripts/ci_emit_failed_tests.py`(新增,~180 行) | 解析 `pytest -q -rf` 日志,行首 `FAILED `/`ERROR ` 前缀逐条提取(`FAILED <nodeid> - <reason>`,无 ` - ` 分隔时整行视作 nodeid;不匹配行一律跳过不炸 = pytest 版本格式容错);每条发 `::error`(nodeid 文件部分真实存在时挂 `file=`,供 PR 行内展示;`%`/换行转义);**GitHub 每步 10 条 error 注解上限**(官方 workflow commands 限制),>10 条只发前 10 + 1 条 `::notice` 汇总「共 N 条,完整清单见 artifact」;日志缺失/无 FAILED 行 → `::notice` 说明后 exit 0。stdlib-only |
| `scripts/tests/test_ci_emit_failed_tests.py`(新增,8 用例) | 基本/截断(15→10+notice)/无失败/日志缺失/垃圾行容错/转义/`file=` 属性/超长截断;subprocess 以仓库根 cwd 跑脚本本体(CI 形态同构);时敏不涉及 |
| `.github/workflows/ci.yml` | ⑧ 步后新增「⑧ 失败用例名注入注解(仅失败时)」:`if: failure()` 调 `ci_emit_failed_tests.py --log "$RUNNER_TEMP/ci-quality-gate-pytest.log" --artifact-name ci-quality-gate-pytest-log` |
| `.github/workflows/ops-monitoring-checks.yml` | 「ops 断言面 pytest」后新增同款 step(读 `ops-local-only-pytest.log`);组合回归步零改动(复用既有 `report_ci_tests.py`,选型见 §四) |

## 四、选型说明(任务书第 2 项)

任务书点名「ops 组合回归步同款」。**实测后选型 = 不动组合回归步**:它已有 `report_ci_tests.py`(junit→`::error`,2026-11-07 上线,`git log` 锚点 `5f365e3cf`),且 12-31 run237 的注解实测已带出失败用例名(§一)。重复实现违反「库里已有优先」;真正的缺口是 **local-only「ops 断言面 pytest」步**(12-26 真实红点,`report_ci_tests.py` 因更早的步失败被 skip 而从未跑到)。该步选日志解析而非 junit:不动 pytest 命令(加 `--junitxml` 会改成功路径输出,违反「成功路径零改动」约束);`-rf` 已在该步就位(12-26 #449 补的)。

## 五、自测与证据用例(§5.7③)

- 新用例单跑:`8 passed in 0.30s`。
- workflow 守卫回归:`test_release_ci_gate.py` + `test_hc21_main_merge_push_gate.py` = `138 passed in 14.25s`(两文件显式断言这两个 YAML,须防改动破坏)。
- YAML 语法:两个 workflow `yaml.safe_load` PASS。
- 全量 `pytest -q scripts/tests/`(L52,改 scripts/ 源码必跑):见 §八末行(本次实测)。
- 端到端模拟 CI 失败形态(证据用例):见 §七。

## 六、举一反三 / 同类错误面清单(§23.2/§23.3)

| 面 | 处置 |
|---|---|
| 全仓 workflow pytest 步穷举 | grep 确认共 3 处 pytest 执行步(ci.yml ⑧、ops local-only、ops 组合回归),前两处本次补齐,第三处已覆盖不动 |
| junit 通道(`report_ci_tests.py`) | 保留;其 >10 条注解会被 GitHub 截断(每步 10 条上限,第 11 条起静默丢弃)为已知限制,非回归,不动(§23.7);本次新脚本同限但补 notice 汇总 |
| `ci_emit_failed_tests.py` 的 `--junit` 模式 | 未实现(组合回归步已有 junit 通道,无第二使用者,§6.5 第 7 级最小实现) |
| 前端/数据产物 | 零涉及(无 §21 公示点、无 §22 展示位) |
| pending 索引同模块项 | #449/#471 均为本次痛点的前序登记,已阅;无冲突无待预留接口 |

## 七、边界维度清单(tester skill §5.3.1 七轴,供 reviewer §10.8 独立复核对账)

| 轴 | 测/不测 | 理由(来源) |
|---|---|---|
| 输入域:FAILED/ERROR 前缀、无 ` - ` 分隔、参数化 nodeid 带空格/方括号、垃圾行、多行 reason | 测 | `test_basic_parse_and_emit`/`test_garbage_lines_ignored_no_crash`/`test_escaping_and_multiline_reason`(任务书 4/5 点) |
| 输入域:日志缺失 | 测 | `test_missing_log_file_graceful`(`if: failure()` 下更早步失败 → 日志不存在,任务书 1) |
| 状态组合:0 失败但 step 红(收集崩溃,`-rf` 摘要外) | 测 | `test_no_failures_yields_notice_not_error`(缺口场景:12-26 之前形态) |
| 极端值:>10 失败(截断+汇总)、超长 reason(240 截断) | 测 | `test_truncation_over_ten`/`test_long_message_truncated`(任务书 1 的上限要求) |
| 时序/时敏 | 不测 | 纯文本解析,无 today()/now()(任务书 4 点明不涉及时敏) |
| 上下游依赖:GitHub 注解渲染(转义、`file=` 属性) | 测(转义单测+file= 单测);真实 GitHub 端渲染未本机验 | 无 token 环境无法本地推真 run;`file=` 仅挂真实存在路径防属性滥用;留 CI 首跑日志为验收锚点(诚实标注,同 L51 观察期先例) |
| 回退路径:解析任何异常不炸 step | 测 | 恒 exit 0 + try/except OSError(任务书 5 的容错要求) |
| 并发与重入 | 不测 | `if: failure()` 诊断步,单次执行无共享状态 |

## 八、验收结论

- 任务书 1-5 逐条:1(✅ ci.yml ⑧ + 截断策略)2(✅ ops 补 local-only 步,组合回归步选型复用,§四)3(✅ 判定/阈值/门禁零改动,成功路径零字节变更)4(✅ 8 用例,红先验=首版测试真抓到行为差异并修正期望如实记录)5(✅ 宽松解析+容错,§七轴)。
- 全量 pytest(本 worktree,无库环境,验证环境注明 L69):见下方原样末行。
- 后续待办(不属本批):真实 CI 首次红时回核注解是否真带用例名(观察锚点);`report_ci_tests.py` 10 条截断限制不动(§23.7)。

## 九、全量测试末行(原样引用,L56)

```
7419 passed, 7 skipped, 1 warning, 176 subtests passed in 1118.83s (0:18:38)
```

- 验证环境(注明,L69):本 worktree(agent-a78aaa2d,无库环境),`/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/`,2027-01-01 09:2x-09:41。本批改动零 DB 依赖(纯文本解析+subprocess 自测),无库环境风险面为零。
- 端到端 CI 失败形态模拟(证据用例):真实失败日志(pytest 9.x `-rf`,nodeid 无 `- reason` 格式)→ 脚本输出 `::error file=...,title=pytest 失败::<nodeid>` + exit 0,样例落 /tmp/cifail-e2e/(本机锚点,可复跑)。

## 恢复/回滚

纯新增文件 + 两个 workflow 各加一个 `if: failure()` step;回滚 = revert 单 commit,无数据/缓存影响。
