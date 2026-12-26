# HC05–HC22 体检审计归档(2026-11-10 晚间体检)

> **来源 = `codex/healthcheck-20261110-evening` 分支(2026-11-10,head `87ecfdc1c37705ab6b782a7f401c5e4696dae1ff`,基线 `f35437a699d199076b5654dcde58780be89ee6b4`),迁入目的 = 解除分支唯一载体依赖;原文可在该分支或 bundle 备份中追溯。**
>
> 本文件是该分支 8 个审计文件的摘要归档(不是原文搬运)。分支上的 `docs/codex-reviews/healthcheck-20261110-evening/{README.md,report.md,tasks.md,tasks.json,snapshot.json,evidence-manifest.json,generate_tasks.py,handoff.txt}` 未合入 main(main 只有 HC01–HC04 的 `docs/codex-reviews/healthcheck-wave1-20261110/`);分支上另有一个 `b5ea9512a docs: archive reviewed 2026-11-10 evening healthcheck` 归档提交,同样**不是** main 祖先。因此不迁入就删分支 = 18 项审计永久丢失。
>
> **审计性质**:原报告 22 项均为**建议**,审计当时全部「未实施、未认领」;HC01–HC04 已由 `e1e356109`(merge: include reviewed HC01-04 in ops recovery integration,2026-11-11)合入 main,本表只覆盖 **HC05–HC22 共 18 项**。
>
> **状态口径(2026-12-26 按 main 实物核对)**:`已修` = main 有可复核的代码/数据验收证据(附 commit 或报告行号);`待办` = 仍需实施或取证;`已失效` = 时点性验收窗口已过、不再作为待办(附当时结论)。「已修」不等于该审计子项的所有生产自然轮都重新验收过,各项残余见证据列。
>
> **结论分布:18 项 = 已修 14 项(HC05/06/07/08/09/10/11/12/13/14/18/19/20/21)/ 待办 3 项(HC16/17/22)/ 已失效 1 项(HC15)。**

## 一、原始 8 文件清单与 SHA256(来源可追溯)

`git cat-file blob` 实测(2026-12-26):

| 文件 | 字节 | SHA256 |
|---|---:|---|
| README.md | 1230 | `f2cb4fbf08e322cf34e00795ab5f7817a77d1fb2d015460d15787f3705bb17d9` |
| evidence-manifest.json | 2567 | `f00bb2ca878643ffa2a148e3c057cd61c242abf2d89cc261f8f2e96af316986c` |
| generate_tasks.py | 2523 | `800d19b546cee7ba5fb8b0fb19bb5416de0c8b711941a5b00ac5f1b6d8728ae7` |
| handoff.txt | 1975 | `3869da6c065e210a5a7bf54d03891ab212194c809608cae90a91f9dc544d290b` |
| report.md | 9518 | `6b827071c250e3e7a449393c3f15fa4354fdcd003c9a43fe9a2b3e91adbbf49d` |
| snapshot.json | 9254 | `f5fed0dad68f2a7b7540cb052cba9332c03a6aa1e30b6a44d2952e67b21a0b5e` |
| tasks.json | 27186 | `daf996ab7c3754fd685a40fff7d66aef2cdcb25d57300caf71ad706de448e76d` |
| tasks.md | 27282 | `134951750d1729c941a1ec8a2dea9a5e3b2822afe20f8c613321470dfa08c415` |

复现:`git show origin/codex/healthcheck-20261110-evening:docs/codex-reviews/healthcheck-20261110-evening/tasks.md`(其余文件同路径替换文件名)。原始证据 207 件/20,747,656 字节按原 `handoff.txt` 为私有本机留存,**不在本归档内**,本次亦未重新验证该私有归档。

## 二、HC05–HC22 逐项表

| 编号 | 主题 | 审计结论(一句话) | 证据指针(原文 → 后续核对) | 迁入时状态(2026-12-26) |
|---|---|---|---|---|
| HC05 | 两ETF与016989按精确键补缺并验公开结果 | Nov9 两 ETF 各 2 格 + 016989 3 格缺失;19:58 候选已满足但未补库,要求精确键补缺并验公开结果。 | 原文 `tasks.md:135`;后续 `docs/codex-reviews/ops-closeout-20261111/README.md:29`(016989 补 3 NULL=1.1527/-0.11)、`:31`(159501/159513 Nov9=1.7541/1.5546 公网 hash 匹配,4/4);`TASKS.md:11`。 | **已修(数据验收闭环,无代码 commit)**:5 格补齐 + 107 代码桶只改目标 + 公网 hash 核验。 |
| HC06 | 公募重试服从整轮绝对截止时间 | 17:00 公募指数登录重连耗尽 300 秒;要求按阶段共享绝对 deadline、失败非零、不半批发布。 | 原文 `tasks.md:167`;后续 `app/collector/public_fund.py:1350,1363,1372-1377`(290s 整轮 monotonic deadline + 「仍共享HC06绝对截止」)、`scripts/public_fund_daily.sh:18-21,102-105`(内 290s/外 300s 成对);`docs/codex-reviews/ops-backlog-20261111/fund.md:13,18`;commit `f26fa19b1`(2026-11-11)。 | **已修(代码在 main)**;上线后的原 unit 自然轮验收未在本归档单独取证。 |
| HC07 | 减少每日重复扫400日并补长期NULL | 每日重复扫 400 日、7 日窗外旧 NULL 永远跳过;要求首次全史、日常增量 + 缺口队列。 | 原文 `tasks.md:199`;后续 `fund.md:13,18,41`;`app/collector/public_fund.py:1372`(首次 400 日、之后最后有效日+上下文+真实 NULL);`scripts/collect_fof_nav.py:11-29`(7 日回看 + 366 日历史轮转 + NULL 队列 + 500 只游标);`scripts/tests/test_fund_incremental_hc07.py`;commit `f26fa19b1`。 | **已修(代码在 main)**;自然轮吞吐/修订延迟仍需持续观察(不影响本项归档结论)。 |
| HC08 | 监控投递保留逐轮回执和三类时间 | 19:15 客户端超时但 D1 已落库;要求逐 attempt 回执 + 发生/采集/投递时间分开,不把回包丢失当失败。 | 原文 `tasks.md:231`;后续 `docs/codex-reviews/ops-backlog-20261111/ops.md:13`(逐 attempt、四种时间语义、ack_state)、`:8`(回执字段映射);`scripts/ops_monitor.py:399-454`;commit `dd7b630cf`(2026-11-11)。 | **已修(代码在 main)**;真实邮件到达收件箱不可由 HTTP 成功证明,原报告亦保留该边界。 |
| HC09 | D1按真实平台读写量验收益 | 临时输出被清理,拿不到每阶段 rows_read/rows_written;要求自然调用逐阶段计数、缺字段 null 不填 0。 | 原文 `tasks.md:263`;后续 `docs/codex-reviews/ops-backlog-20261111/d1.md`(合同与实现)、`:21`(每 call 保存 stage/attempt/rows);`scripts/d1_metrics_evidence.py:165,273`;commits `75bc0d366`/`2b20a5908`/`38935e914`(2026-11-11)。 | **已修(代码在 main)**;完整 UTC 日与平台收敛仍需按平台口径复核,不得用 changed 比例推算节费。 |
| HC10 | 让数据、备份、发布有结果证明 | 34 data 项多只有文件元信息;要求 run_id/业务日/hash/覆盖/规则/有效期凭证,优先三条链。 | 原文 `tasks.md:295`;后续 `ops.md:8,11`(备份/换手/overfit 三类凭证与 token)、`docs/codex-reviews/ops-backlog-20261111/STATUS.md:13`;`scripts/ops_business_evidence.py`、`scripts/delivery_evidence.py`;`scripts/ops_monitor.py:564,694,888`(export-proof/published-data/restore-drill 与 unknown 说明);commit `dd7b630cf`。 | **已修(代码在 main)**;未接入资产仍保留 unknown,不以文件存在自动转绿。 |
| HC11 | 区分运行中、未接入和缺证据 | 45 未知被混为异常;要求保留 unknown 健康结论,另列 execution_state/source_reason。 | 原文 `tasks.md:327`;后续 `ops.md:12`(运行中=unknown、active timer 缺 next 不等于停摆);`scripts/ops_monitor.py:503-526,692-699`;`static-site/admin/ops.js:385-392`(运行中/未覆盖/原因文案);commit `dd7b630cf`。 | **已修(代码在 main)**。 |
| HC12 | 定位长锁耗时再做安全缩锁 | 593.324/1552.204 秒长锁均已释放、非死锁;要求先加阶段计时,不得直接拆锁或外移 hash。 | 原文 `tasks.md:359`;后续 `docs/codex-reviews/ops-backlog-20261111/r2.md:18`(R2_PHASE 逐键输出 prepare_hash/old_read/backup_write/backup_readback/upload/state/purge)、`docs/codex-reviews/ops-closeout-20261111/REMAINING.md:62`(240.013s/52.003s/1829.65s 三种工作集,不得当优化收益);`scripts/r2_safe_write.py:325`;commit `ac76c8037`(2026-11-11)。 | **已修(代码在 main)**:先量测后缩锁的要求已落地,未承诺缩锁收益。 |
| HC13 | 关键对象覆盖前必须有可恢复旧版本 | 备份失败仍可能覆盖旧对象;要求关键键先保留可恢复旧版本,失败不覆盖。 | 原文 `tasks.md:391`;后续 `r2.md:7,9`(保护键清单与入口)、`:18`(旧版备份/CAS/条件写);`scripts/upload_r2.py:583-590`(`_store_old_backup`,非 pair 关键键备份失败阻断)、`:2098-2161`(protected 键统一入口);commit `ac76c8037`。 | **已修(代码在 main)**;远程 lifecycle/容量监测与「跨两键原子事务」仍不承诺(原报告已标注)。 |
| HC14 | 新备份proof与恢复演练验收 | 21:00 新自然轮待验;要求 run→receipt→对象 hash/长度→恢复计数闭环,public_fund 周频 SKIP 单列。 | 原文 `tasks.md:423`;后续 `docs/codex-reviews/ops-closeout-20261111/README.md:28`(从 R2 独立下载 4 库,压缩/原文件 SHA、长度、SQLite 完整性、全部表计数 4/4 通过;含 3.09GB public_fund);`TASKS.md:20`;`STATUS.md:17`。 | **已修(已验收)**:四库恢复演练通过;不替代 Nov1/2 历史原件追溯(另见 HC16)。 |
| HC15 | 换手、overfit与下一日计划完整链验收 | 19:58 时点 21:10/21:40/22:30 自然轮均未验;要求按业务日/内容/完整发布/投递逐链核。 | 原文 `tasks.md:455`;后续 `docs/codex-reviews/ops-closeout-20261111/README.md:33`(换手 22:14:33 exit0、次日计划 22:30:11 exit0)、`TASKS.md:21`(过拟合当次为手工补发,原 unit 仍 75);后续自然恢复佐证 `docs/ops/health-audit-20261223-deep.md:19`(overfit 21:40→21:52 exit0)。 | **已失效(时点性验收窗口已过)**:换手/计划当时已自然成功;overfit 原 unit 未在窗口内恢复,后由部署后的自然轮接管,不再作为 11-10 待办。 |
| HC16 | 历史冻结与备份原件按键追溯 | 136 缺冻键集合无新增;9 交易缺口中 7 个缺历史冻结;要求凭原 T0/原备份恢复,禁用当前评级造历史。 | 原文 `tasks.md:487`;后续 `docs/codex-reviews/ops-backlog-20261111/history-cleanup.md:5,9,38`(七个 T0 原件仍缺,未补造)、`STATUS.md:19`;缺键清单见本文件第三节。 | **待办**:7 个原 T0 键仍无原件,需旧归档/原始快照才能销项;不造历史。 |
| HC17 | 保留CF504真实证据并核最终部署 | 已有 504+Ray 证据与三次瞬态尝试;要求下一正常发布保留路径/Ray/version/deployment/实际尝试次数,版本存在≠deployment 完成。 | 原文 `tasks.md:519`;后续 `STATUS.md:20`、`TASKS.md:23`、`docs/codex-reviews/ops-quiet-20261111/STATUS.md:35`(CF 内部 504 原因仍保留为依赖);本次检索 `scripts/deploy.sh`/`scripts/upload_r2.py`/CI 未见专门的 CF504 诊断留存实现。 | **待办(观察项)**:供应商根因未证,等下一次正常发布留存证据;非代码缺陷。 |
| HC18 | 核离岸人民币信号的单位尺度 | 888 行原序列 887 条约百美元报价 + 1 条 6.6724 单美元值混算,导致 672.1/374.7 阈值与当前 6.672 尺度断裂;要求先核单位合同,不得全表除 100 或改历史。 | 原文 `tasks.md:551`;后续 `docs/codex-reviews/ops-closeout-20261111/README.md:10-18`(纯函数复现,修单位反事实仍 sell)、`TASKS.md:24`、`STATUS.md:21`;`config/indicators.yaml:92,96-98`(CNH 实时独立、通用采集拒绝、专用 as-of 写库);`app/fx_contract.py:34,57,409`(合同+激活开关+受控写入);commits `7094ef150`(2026-11-11 隔离合同)、`13ab31a78`(2026-11-30 USD/CNH 已核验激活 B-120 + 历史情绪分修订 v1.1.22)。 | **已修(代码+迁移在 main)**;历史范围/同合同重构在 11-30 后续批次完成,原「单位尺度」问题已止错。 |
| HC19 | 隔离额外旧worktree三条测试镜像 | 旧 worktree `data/alerts/latest.md` 有 3 条 09:18 测试镜像;要求备份验证后精确隔离,保留真实 severe 与台账。 | 原文 `tasks.md:583`;后续 `history-cleanup.md:5,40-55`(before/after hash、原文 1878→312 bytes、ledger hash 不变、备份+独立恢复);`STATUS.md:22`。 | **已修(已完成)**:3 条测试块精确隔离,原件与恢复证明在位。 |
| HC20 | 本机磁盘和已合并工作树整理 | Data 卷 93%/约 34GiB;要求先盘点/备份可恢复再清理,不删 dirty/未合并树。 | 原文 `tasks.md:615`;后续 `history-cleanup.md:5,57-71`(3 个已完成 Codex 树在完整备份+恢复验证后移除,44→41,保留 refs;逻辑 471,163,592 bytes / allocated 488,923,136 bytes,不等于净释放);`STATUS.md:23`。 | **已修(限该批 3 个已完成树)**:dirty/locked/归属未知树保留;全盘整理仍是长期运维,不是本项未完成。 |
| HC21 | 单入口回执并处置既有待合分支 | #378 fastcheck 已有实现未合;要求复核兼容性、不重复开发;发布链首次 push 失败不得自动 rebase 未验树再推。 | 原文 `tasks.md:647`;后续 `pending-features-index.md:510`(#378 done)、commits `c720d8733`(7.10 快检闸门)、`61a56ce7f`(set -e 修复)、`d3480ece9`(首次 push 失败即止,HC21)、`b570c1a17`(用例改运行期解析);`STATUS.md:24`。 | **已修(快检分支已合 main)**;交接 ACK 不属于代码项,保持不代 ACK 纪律。 |
| HC22 | 手机lab首屏说明去重但保留核心入口 | 390×844 首屏说明重复,要求折叠重复说明、保留操作计划/通知/紧凑控件,桌面不变。 | 原文 `tasks.md:679`;后续 `docs/codex-reviews/ops-backlog-20261111/TASKS.md:28`(**未改 lab 样式**,列为待实施)、`mobile.md:7-11,30`(11-11 只做 ≤760 参数面板高度/滚动/键盘适配,158+45 断言,**明说未改风险文案**);commits `2346b6d62`(参数面板)、`cfe48434a`(长信号文案换行);`STATUS.md:25` 把它记作「手机可视度」而非「说明去重」。 | **待办**:原「首屏说明去重」未见实现;11-11 的移动端参数面板适配是相邻问题,不能顶替本项。 |

## 三、HC16 仍缺的 7 个历史 T0 原件键

来自 `docs/codex-reviews/ops-backlog-20261111/history-cleanup.md:11-19`(只读追溯结论:本机 audit/private archives 180,123,348 bytes、云端 18,766,978 bytes 均未找到;缺原件不造历史):

```text
20261104|csi_000102|buy
20261104|csi_000330|buy
20261104|csi_000673|buy
20261104|gz_399395|buy
20261104|thsc_307940|buy
20261104|thsc_309049|buy
20261105|dax|buy_special
```

解除条件只有一个:拿到可核验的原始快照/旧归档;不得用当前评级回填。

## 四、待办项排期建议(按可行动性排序)

1. **HC22(建议优先,低风险)**:纯前端 lab 首屏说明折叠,可并入下一次 lab 前端批次;验收按原文 390×844 + 桌面对照。实施前先按 §23.7 确认「说明去重」是否属于已发布功能行为变更,并在实施单写清保留操作计划/通知入口/紧凑控件。
2. **HC17(被动观察,零实施)**:下一次正常发布失败时保留 CF 504 的 HTTP 路径/Ray/version/deployment/实际尝试次数即可;不另叠重试。无需单独排期,挂到发布流程观察点。
3. **HC16(硬依赖外部原件)**:7 个 T0 键无原件就无法销项;不建议投入常规开发工时,等旧归档/备份原件出现再核,任何时刻都不得用当前评级造历史。

## 五、HC01–HC04 落 main 情况(不在本表)

- 合并 commit:`e1e356109 merge: include reviewed HC01-04 in ops recovery integration`(2026-11-11,main 祖先);交接文档 `2c5561870 docs: finalize HC01-04 verification and Claude handoff`。
- 落地文件:`scripts/detect_intraday_anomaly.py`、`static-site/admin/ops.js`、`static-site/app.js`、`static-site/style.css`、测试 `scripts/tests/test_healthcheck_alerts_20261110.py`、`ops/monitoring/tests/healthcheck-ui-20261110.mjs`。
- 汇总入口:`docs/codex-reviews/healthcheck-wave1-20261110/README.md`(main 内可读)。
- 边界:HC01 的旧零价 pending/去重记录未清理(原 README 明示「按实际状态核验,勿盲删」);HC03/HC04 的真机验收仍是残余观察点。

## 六、诚实边界

- 本表状态是**按 main 代码/文档实物核对**得出的归档结论,不是重新跑了 18 项的生产验收;各项「已修」的残余自然轮/真机/平台收敛已在状态列注明。
- 原文审计本身声明:22 项均为建议、未实施、未认领;原始 207 件证据私有留存,本次未重新核验其 SHA。`report.md` 中「21:00/21:10/21:40/22:30 未验」「D1 全 UTC 日未验」「实机 iOS/Android 未测」等属于 2026-11-10 当时事实,后续进展以本表证据列为准。
- HC15 标「已失效」仅指 11-10 当晚的一次性验收窗口已过,不代表当时所有子项都通过(过拟合原 unit 当时仍失败,后由自然轮接管)。
