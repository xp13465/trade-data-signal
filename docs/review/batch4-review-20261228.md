# 批4 四分支审查报告(2026-12-28,独立 reviewer)

> 审查对象:四个基于 7b65d50b9 的独立分支(fof-cwd-fix / brief-ledger-fix / schedule-stats-push-fix / alert-triage-v2 更正)。
> 审查人:reviewer agent(独立上下文,非实施方)。**结论:四分支全部 PASS,无 FAIL 项;文件集合两两不相交,合并顺序无关。**

## 0. 总表

| 分支 | 改动面(实测 stat) | 与自报一致 | 结论 |
|---|---|---|---|
| feat/fof-cwd-fix-20261228 (5a6ea3beb) | 2 测试文件 +14/-3 | 一致 | **PASS** |
| feat/brief-ledger-fix-20261228 (fb575c609) | 纯新增测试 175 行,零源码 | 一致 | **PASS** |
| feat/schedule-stats-push-fix-20261228 (ab4c9ade2) | 4 文件 +384/-12 | 一致 | **PASS** |
| feat/alert-triage-v2-20261228 (60901f980) | 纯文档 1 文件(累计 +129,含原补查轮) | 一致 | **PASS** |

## 1. feat/fof-cwd-fix-20261228 —— PASS

**改动面**:scripts/tests/test_fof_budget_phase_split_20261117.py(+锚点定义,2 处相对路径改锚点)、scripts/tests/test_fof_prev_misalign_20261114.py(+Path import+锚点,1 处)。「3 处相对路径」逐一在 diff 对上。

**审查点与证据**(全部实测,非采信自报):
- **锚点层级实测**:`test_fof_prev_misalign_20261114.py` 的 `Path(__file__).resolve().parents[2]` 实测输出=worktree 根(该处有 CLAUDE.md + scripts/ + data/ 三特征全中)。tests/ 下文件:parents[0]=tests,parents[1]=scripts,parents[2]=仓库根。数过层级,非轻信。
- **缺陷真实性(尺子判别力)**:旧模式 `Path('scripts/run_fof_nav_collect.sh')` 在 scripts/ 目录下实测 FileNotFoundError——CWD 敏感缺陷真实存在,修复方向正确。
- **双跑实测**:修复树(临时 worktree @5a6ea3beb)仓库根发起 `pytest scripts/tests/test_fof_*.py` → **31 passed(1.12s)**;`cd scripts` 后发起 `pytest tests/test_fof_*.py` → **31 passed(7.08s)**。修复后 CWD 无关成立。
- **判别力红对照**:base 版(未修复,主 worktree @60901f980 树)从 scripts/ 发起 → **1 failed(FileNotFoundError at :106)**,恰好红在被修复的那一行。缺陷→红、修复→绿的完整判别链闭环。
- **「全仓无第四处同类」复核**:修复树上 `git grep "Path('scripts/|open('data/…)" -- scripts/tests/` 零命中;scripts/ 下另两处命中已逐个排除——`loss_rules.py:28` 是 docstring 里的复现命令注释(非代码路径);`check_pending_index_size.py:26` REL_PATH 经 `--root`(默认值=`Path(__file__).resolve().parent.parent` 自锚)拼接,CI 实调传 `--root "$GITHUB_WORKSPACE"`,CWD 无关,非同类。
- **CI 风险**:ci.yml pytest 步骤无 working-directory(默认 $GITHUB_WORKSPACE=仓库根发起)→ 本修复对 CI 行为零变化(仓库根下新旧均绿)。

## 2. feat/brief-ledger-fix-20261228 —— PASS

**改动面**:纯新增 scripts/tests/test_brief_push_ledger_20261228.py(175 行),git diff --stat 无任何源码文件。

**审查点「6 用例是否真断言了台账写入」——真断言,非只断言没炸**:
- `test_email_subscriber_writes_ledger`:断言 `len(rows)==1`、`set(row.keys())=={"ts","tree","tier","key","subject","channels","source","group"}`(与真实台账样本逐字段一致)、**`row["tier"]=="notice"`**(不污染告警统计)、`channels.email is True`、`tree==REPO 推导值`——台账写入的实质断言齐。
- `test_wrapper_binding_intact`:结构守卫,断言 `notify._send_email is notify._ledger_email_dispatch`(重绑定在位,防未来重构删掉让缺口真开)+ core 名可 patch。
- 失败/dry-run/无订阅者/无 email 字段四个负向用例 + main 级回归(fetch_recipients 空 → 零邮件零台账、防重复 state 行为不变)。
- **实跑**:临时 worktree @fb575c609 `pytest -q` → **6 passed(0.16s)**;结构守卫在该树(base=7b65d50b9)实测 `notify._send_email is notify._ledger_email_dispatch == True`——重绑定在 main 已在位,本分支只是固化。
- **零真实外发**:SMTP_SSL 陷阱(触达即 AssertionError)+ `_send_email_core` 打桩 + REPO env 重定向 tmp_path(monkeypatch.setenv 自动还原,L56 合规)——打桩证明在位。
- **台账机制链复核**(更正的底层事实,reviewer 独立核):notify.py:1990 `_send_email = _ledger_email_dispatch`;brief_push.py:198 是**函数内** `from notify import _send_email`(运行时取模块当前属性=包装版);`_ledger_email_dispatch`(:1969)直调 depth==0 → `_record_ledger`(:883,tier 缺省 notice);notify.py:829-831 注释明列 brief_push 为旁路出口覆盖对象。链上每一环都读了实文。

## 3. feat/schedule-stats-push-fix-20261228 —— PASS(重点审查,唯一动生产链路)

**改动面**:backfill_metrics.sh(+9)、push_schedule_stats.sh(+16/-1)、upload_r2.py(+58/-5)、新增测试 310 行(7 用例)。

### 审查要点①:backfill 挂载位置与退出码 —— PASS
静读 backfill_metrics.sh 全文:`set -uo pipefail`(无 -e);`RC=$MAIN_RC` 在 :83 捕获(只聚合主采集 idx_rc/direct_rc);:105-107 收尾挂载 `bash push_schedule_stats.sh >> "$LOG" 2>&1 || echo "⚠ …不阻塞"` —— `||` 兜底吃掉失败,无 RC 重写;末行 `exit $RC` 用原值。**[F] 用例静态断言同口径**(`|| echo` 在挂载后 + 末行 `exit $RC` + gen_stats 在 push 前)。

### 审查要点②:skip_if_same 默认 False 回归面 —— PASS
- 实数:全仓(代码层,sh/py/yml)涉及 upload-data-files 的文件 34 个;**实际传 `--skip-if-same` 的生产调用只有 push_schedule_stats.sh:81 一处**(实传),backfill_metrics.sh 经调它;其余 33 个文件全是注释提及或未传旗标调用 → 默认 False,零行为变化。
- [D] 用例断言默认路径零 HEAD 触达(s3_head 保持陷阱)+ purge 集不变——「其余调用方零变化」有测试固化,非口头。
- **「必须无脑重传」语义调用方**:不存在。purge 语义变化的唯一理论风险=「R2 对了但 CF 边缘缓存旧」时旧代码会顺带 purge、新代码不 purge——但该场景下本地字节==R2 字节,purge 的对象本就是正确字节,属纯浪费;且 34 个调用方无一传旗标,该行为变化只作用于 schedule_stats.json 一条链(有 verify-r2 内容对账兜底)。**无「依赖 PUT 触发 purge 刷新」的调用方**(逐个看了实调处:intraday_snapshot/kelly_intraday_rerun/update_all/nextday_plan_generator/fetch_news/r2_upload_async 等,全部未传旗标,行为不变)。

### 审查要点③:SKIPPED_SAME 台账 vs verify-r2 对账 —— PASS
- cmd_upload_data_files 保留 `_record_standalone_keys(f"data/{f}" for f in existing)` 全量登记(跳过的也登记,注释:「台账只记录 key 可对账事实」)。
- **verify-r2 判脱节=比内容,不比「是否 PUT 过」**:upload_r2.py:7931 告警正文自述「可能为缺失、内容差异或 HEAD 未取得有效结果」——独立链 key 逐个 HEAD 比对 md5/ETag;SKIPPED_SAME 跳过时本地==R2(ETag 比对一致才跳),verify-r2 同对象对账同样一致 → 无脱节、无告警、无污染。
- [C] 用例断言「跳过的文件仍登记台账」——语义有测试固化。

### 审查要点④:[F] 断言退出行 exit $RC —— PASS(见①)

### 重点分支补充核(独立推导,实施清单之外):
- **uploaded_keys 聚合**:skip 分支 `return (i, True, rel, size, None, None)`(:2176)第 6 元 None → `if key is not None`(:2250)不 append → 不进 purge 集;正常 PUT/protected 分支 return key → 进。非 skip 全成功时 uploaded_keys ≡ existing,「purge_keys 从 existing 改 uploaded_keys 对非 skip 调用方零变化」推演+测试([D])双确认。
- **失败轮 purge**:`ok != total` → sys.exit(1) 先于 purge → 失败轮零 purge([B] 用例断言 purge 陷阱零触达)。
- **SKIPPED_SAME 分支的 recover 通知噪音**(实施清单外,reviewer 差集项):push_schedule_stats.sh SKIPPED_SAME 分支调 `notify.py --recover-key schedule_stats_r2_fail`;notify.py:2920-2924 **无 open 事件即 noop 不发**(且 :2920 白名单含 schedule_stats_r2_fail:2812)——幂等跳过常态下零新增噪音,恢复语义闭环。
- **gzip/multipart 边界**:skip 比对条件含 `sent_size <= _MULTIPART_THRESHOLD`(大于阈值照传,multipart ETag 非 md5 的既有边界沿用);gzip_compress 时比对用 md5_sent(压缩后)与 R2 ETag 同口径——upload-data-files 不传 gzip_compress,不适用。
- **误用硬报错**:--skip-if-same 传给非 upload-data-files 命令 → exit 硬报错(upload_r2.py:8686-8690,同 #116 --dry-run 病灶防重犯,不静默失效)。
- **锁互斥**:单文件命令级锁 + SKIPPED_LOCKED 分支先判;单文件下锁忙/一致跳过两态互斥,无同轮并存歧义。
- **实跑**:7 用例 `pytest -q` → **7 passed(0.19s)**;bash -n 两 sh + py_compile upload_r2.py 全过。
- **全量 7366 绿/7359 绿**:不重跑全量(成本),以 7+31+6 用例实测 + [D] 默认回归断言 + 文件集合与测试面交叉核对替代;无发现指向全量会红的信号(改动均 opt-in 或纯测试)。

## 4. feat/alert-triage-v2-20261228(本分支,更正)—— PASS

- **改动面**:`git diff --stat 7b65d50b9..HEAD` = 仅 docs/ops/alert-triage-20261228.md 1 文件(累计 +129:原补查轮新建+更新+本更正),纯文档零代码,无顺手改动。
- **C.1 新措辞与 brief-ledger-fix 测试事实一致性**(逐点对):「W1-L1 重绑定 notify.py:1990」= 实文(:1990 `_send_email = _ledger_email_dispatch`);「brief_push.py:198 函数内 import」= 实文;「tier=notice」= notify.py:883 docstring「缺省 notice」+ 测试断言 `row["tier"]=="notice"`;「台账新增 1 行」= test_email_subscriber_writes_ledger 断言 `len(rows)==1`;「6 个测试」= 6 passed 实测。**无一处与事实相悖**。
- **C.2/C.3 未动**:diff 仅 C.1 一处(4 insertions/1 deletion),C.2(GitHub/供应商邮件在台账外)、C.3(alert_ledger 无 bug)原文保留。
- **原推理保留**:原结论文字以删除线保留 + 「初判有误,2026-12-28 更正」标注 + 「初判为何错」段(只看调用字面漏模块级重绑定的教训),可反查,不篡改历史。

## 5. 交叉冲突检查

四分支改文件集合:
- fof:2 个 fof 测试文件;brief-ledger:1 个新增测试;schedule-stats:backfill_metrics.sh / push_schedule_stats.sh / upload_r2.py / 1 个新增测试;alert-triage-v2:docs/ops/alert-triage-20261228.md(+docs/review 本报告)。

**两两不相交,无冲突预判;合并顺序无关**(集成分支逐个 merge --no-ff 均无文件级冲突)。唯一共享面=base 7b65d50b9,无同文件改动。

## 6. 尺子验证行(§10.0)

- 打桩生效证明:brief-ledger 测试 SMTP_SSL 陷阱(触达即 AssertionError)自证;sched 测试 notify.send 陷阱 + s3 三件陷阱 + `not tree.trap and not tree.net_trap` 断言——「未证明生效的打桩=没打桩」均满足(陷阱设计=触达即炸,跑了没炸+负向对照存在)。
- 样本真实性:台账行字段集来自本机活跃树真实台账样本(test docstring 注明来源);verify-r2 对账语义读自告警正文实文(:7931),非人工构造。
- 判别力关:base 版 fof 测试从 scripts/ 发起 1 failed(FileNotFoundError)→ 修复版 31 passed(红→绿闭环);sched [D] 默认回归(s3_head 陷阱证零 HEAD)。
- 探针 static-only:本审查全部 git diff/静态读/pytest 打桩用例;未 exec 任何业务脚本主体;bash -n/py_compile 仅语法层。

## 7. 边界独立复核对账(§10.8)

reviewer 独立推导的边界清单 vs 实施方(docstring A-G 分组)对账:

| 边界项 | 实施方 | reviewer | 处置 |
|---|---|---|---|
| ETag 不一致照传 | 有([A]) | 有 | 已核 PASS |
| HEAD 失败/拿不到照传 | 有([B] 503) | 有 | 已核 PASS |
| ETag 一致零 PUT 零 purge | 有([C]) | 有 | 已核 PASS |
| 默认旗标关闭回归 | 有([D]) | 有 | 已核 PASS |
| 挂载点/退出码形状 | 有([F]) | 有 | 已核 PASS |
| 测试隔离零外发 | 有([G]) | 有 | 已核 PASS |
| SKIPPED_SAME recover 通知噪音 | 无 | **差集** | 已核:白名单在+无 open noop,零噪音,PASS |
| gzip 压缩下 md5 口径 | 无 | **差集** | 已核:upload-data-files 不传 gzip,不适用 |
| multipart 大文件 ETag 非 md5 | 无(注释提及照传) | 有 | 已核:阈值条件沿用既有边界,PASS |
| 锁忙与 skip 同轮并存 | 无 | **差集** | 已核:单文件命令级锁两态互斥,PASS |
| verify-r2 对账判据(内容 vs 台账) | 注释提及 | 有 | 已核:比内容,skip 登记不污染,PASS |
| backfill 三槽与 17:50 撞锁 | 无 | **差集** | 已核:SKIP_IF_LOCKED+verify-r2 补传兜底,PASS |
| fof parents 层级误指 | 无 | 有 | 已实测:parents[2]=仓库根,PASS |
| fof CI 从根发起 | 有 | 有 | 已核 ci.yml 无 working-directory,PASS |
| brief REPO env 泄漏(L56) | 无 | **差集** | 已核:monkeypatch.setenv 自动还原,PASS |

差集 7 项全部逐条核验完毕,均为「已核验无问题」,无需补测、无需上报拍板项。

## 8. 置信度过滤说明(§10.2)

另 2 个低分项(<80)已滤:①schedule-stats 全量 7366 绿为自报未复跑(以 7 用例+子集替代,置信 60,无反向信号);②backfill 16:35/21:00 槽挂 push 在交易日与采集链的时点重叠余量(设计上有锁+兜底,未做云上实机观测,置信 55,属上线后观察锚点范畴)。两项均不构成 merge 阻断,建议作为上线后观察锚点回核项。

—— reviewer 独立审查完(2026-12-28),全程未改任何业务代码(第一段报告文字更正除外)。
