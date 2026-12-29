# R2 上传通道修复实施文档(2026-12-29,#462)

派单: 主控按已验收 RCA(`docs/ops/r2-channel-rca-20261229.md`, 本分支同批复制)
派 implementer 修三必修+三建议。本文 = §5.7 方案三件套(依据/预期/证据用例)落字。

## 方案三件套

### 修① PUT 假成功闭环(unverified 名单)—— 根因单点

**依据(RCA §3.1 / 12-28 事故链)**:
- `scripts/upload_r2.py:2206-2226` `_upload_one`: PUT 200 后 `verify_etag` 走 HEAD,
  `etag=None`(HEAD 失败)**不判失败也不记录** → 返回成功 → on_success 入账 →
  `_save_state` 写**全部本地指纹** → 下轮「待传 0」永久跳过(12-28 158078 键假成功固化)。
- 旧代码注释记录 09-10 教训: HEAD 失败判失败会误报告警(刚 PUT 成功, HEAD 抖动更可能)。
  ⇒ 方案必须**同时**满足「不误报」(HEAD 抖动不告警)与「不假成功」(下轮必再对账)。

**实现**:
1. `_upload_glob(...)` 新增 `unverified_out=None`(set); `_upload_one` 返回 7 元组
   (追加 `unverified` 布尔)。PUT 200 + verify_etag 分支 HEAD 失败(etag=None,
   非 shared_key)⇒ 仍判成功(**不误报**), 但打 unverified 标志。
2. 结果收集循环: unverified 的 rel 记入 `unverified_out`; **跳过 on_success**
   (on_success=已确认成功语义, checkpoint/done_map 不入账 ⇒ kill 后也不跳过未确认键)。
3. `_incremental_upload`: 传 `unverified_out`; 成功写 state 时对 unverified rels
   **保留旧条目**(无旧条目则剔除) ⇒ 下轮本地 md5 ≠ state md5 必重传(**不假成功**);
   state 新增 `unverified_rounds`(rel→连续轮数), 连续 ≥2 轮才告警(轮级 dedup
   `r2_unverified_persist_<label>`, window 21600)——单轮 HEAD 抖动零告警, 两轮
   连续未确认 = 通道性异常, 升级一条 notice。失败分支把 unverified 并入
   failed_set(partial_state_advance), 不前推。
4. `cmd_verify_r2` 平日 to_check 无条件并入 state 的 unverified_rounds 键名
   (verify-r2 轮全量兜底之外, 平日也优先对账)。

**可观测预期(X→Y)**:
- X: PUT 200+HEAD 失败 → 当轮记成功、state 固化新指纹、下轮永久跳过、零日志。
- Y: 当轮仍成功(不误报)+ stderr 一行 `PUT 后 HEAD 未取得 ETag, 记 unverified`;
  state 保留旧指纹 + `unverified_rounds{rel:1}`; 下轮该 key 进 changed 必重传;
  修复后(HEAD 恢复)state 前推且 unverified_rounds 清空; 连续两轮 → 1 条告警。
- 正常路径(HEAD 200 且一致): **零行为变化**——state 文件不新增字段、无日志、无告警。

**证据用例**(test_462 A~D 组):
A. PUT 200+HEAD None → unverified_out 含 rel、on_success 零调用;
B. 连跑两轮(轮 1 HEAD None/轮 2 HEAD OK)→ 轮 1 state 旧指纹+rounds=1 零告警,
   轮 2 重传+state 前推+rounds 清空;
C. 两轮连续 HEAD None → rounds=2 → 恰 1 条告警(ledger_key 断言);
D. 正常路径 → state 无 `unverified_rounds` 字段(键不存在)、零告警、on_success 正常调用。

### 修② verify-r2 补传后复验 + 残留告警

**依据**: RCA §3.2 —— `cmd_verify_r2` mismatch 后 `_upload_glob(only_files=mismatches,
verify_etag=True)` 补传(7844-7850), **补传后无复验**; 12-28 铁证: 20:50 verify 补传对
158078 未生效, 拖到 21:30 轮全量才修。注: 补传本身 verify_etag=True, 若补传 PUT 后
HEAD 失败, 修① 的 unverified 不经 state(verify-r2 不写通道 state)⇒ 需轮内复验闭环。

**实现**: repair `_upload_glob` 返回后, 对 mismatches 复用 `_check` 闭包再核对一轮;
残留(per-channel `_still`)聚合成 `post_repair_residual`; 轮末非空 → 1 条告警
(subject `[告警] verify-r2 补传后仍有不一致(...)`, dedup `verify_r2_post_repair_residual`,
window 21600), body 列 label+键名与「疑似上传未生效(补传 PUT 后 HEAD 仍不一致)」。
不改变 verify-r2 exit code(行为面不扩大)。

**可观测预期**: X: 补传后残留 0 条告警、无人知道补传未生效; Y: 残留 → 轮内立即 1 条
告警 + stderr 残留清单; 补传全部生效 → 零告警零残留日志(仅正常进度行)。

**证据用例**(test_462 E~F 组): E. 桩补传不写 store → 残留=51、1 条残留告警;
F. 桩补传写 store(修复生效)→ 零残留告警。

### 修③ retry 级事件轮级汇总告警

**依据**: RCA §3.3 —— readback_empty 58 条+connection 27 次(12-28)重试后成功全静默;
`r2_safe_write.py:328-333` `_log_retry` 单点 print 后即丢, 无轮级汇总。

**实现**:
1. `r2_safe_write.py` 模块级 `_RETRY_EVENT_COUNTS`(dict)+threading.Lock;
   `_log_retry` 单点递增(kind=error_kind); 暴露 `retry_event_counts()`。
2. `upload_r2.py __main__`: 解析完 cmd 后 `atexit.register` 轮级汇总——counts
   非空 → stderr 打印 + notify 1 条 notice(subject `[通知] R2 写入重试轮级汇总`,
   dedup `r2_write_retry_summary_<cmd>`, window 21600)。
   L48 安全: 检查 env `R2_RETRY_SUMMARY_DISABLE=="1"` 跳过 notify;
   `scripts/tests/conftest.py` setdefault=1(测试会话含子进程全兜住)。
3. 举一反三(§23.3): `overfit_monitor.py`(独立进程也用 SafeWriter)main 尾同批接线。

**可观测预期**: X: 85 次重试零汇总零告警; Y: 轮末 1 条汇总(计数按 kind 分列)+1 条
notice; 无重试 → 零输出零通知。

**证据用例**(test_462 G 组): 直接调 `_log_retry` 两次 → counts 递增; atexit handler
notify 打桩(证明桩生效: fake 只记录零外发)→ 恰 1 条 notice; DISABLE=1 → 零 notice。

### 修④ 「异源覆盖」措辞去误导

**依据**: RCA §3.4 —— mass_mismatch 标题 `R2 可能被异源覆盖` 与 12-28 实际根因
(PUT 假成功)矛盾, 误导排查方向。

**实现**: subject → `[告警] verify-r2 大量不一致(R2 内容与本地指纹不一致, 疑似上传未生效)`;
body 内「覆盖来源待验, 尚不能确认异源覆盖」**保留**(test_codex_alert_context 断言依赖
body 原文); dedup key 不动。同批同步登记点(§22): `alert_denoise_rules.py`
subject 域匹配追加 `疑似上传未生效`; test_223(82-83/215)、test_394(217)、test_408(307)、
test_alert_denoise_batch1(R2_COVER_SUBJECT)、test_alert_denoise_batch3c(SUBJ_MASS)。
fixtures 历史台账不改(§6 ④ 历史不追改)。

**可观测预期**: X: 标题含「异源覆盖」; Y: 标题中性+事实化, 全部登记点同步, 域分类
(category_of)对新标题仍归 r2_deploy。

**证据用例**: 更新后的既有测试全绿 + test_462 H 组: category_of(新标题) == "r2_deploy"。

### 修⑤ verify-r2 补传明细镜像主日志

**依据**: RCA §3.5 —— `r2_upload_async.sh:320-360` 已镜像 `[verify-r2]` 行但
`grep -vE '对账 [0-9]+/[0-9]+'` 剔除无前缀 `[N/M]` 补传明细行, tmp_log 删后无法审计。

**实现**: verify-r2 镜像段追加 `grep -E '^\[[0-9]+/[0-9]+\]'`(head -c 200 截断+超限计数行)。

**可观测预期**: X: 补传明细只在 tmp_log(删除后丢失); Y: 主日志含 `[N/M]` 明细(封顶
200 行, 超限给「已截断」一行)。

**证据用例**: `bash -n` 语法过 + grep 结构静态断言(测试 test_462 I 组, static-only)。

### 修⑥ RCA 报告入库

RCA 全文复制为本分支 `docs/ops/r2-channel-rca-20261229.md`(83→58 口径修正已由
主控知悉, 不重复改)。

## 新增告警四元组声明(登记 docs/ops/alert-checker-registry-20261015.md)

| 告警 | tier | dedup window | 聚合域 | 首报策略 |
|---|---|---|---|---|
| r2_unverified_persist_* (修①) | notice | 21600 | 轮内键聚合(单条列全部) | 连续 2 轮首报 |
| verify_r2_post_repair_residual (修②) | 告警 | 21600 | 轮内键聚合 | 残留非空即报 |
| r2_write_retry_summary_* (修③) | notice | 21600 | 轮级按 kind 分列 | 每轮至多 1 条 |

## 测试与验收

- 新增 `scripts/tests/test_462_r2_channel_fix_20261229.py`(A~I 组, notify 全打桩
  + http.client.connect 阻断, 写法照 test_394/test_360 先例)。
- 更新 test_394 `_fake_upload`(需兼容新 kwargs 修② 复验不破桩)+ 其余 ④ 登记点。
- 全量 `pytest -q scripts/tests/`(L52); 涉通知改动全程零真实外发(L48)。
- 边界维度清单(七轴)随交报告。

## 预期 vs 实测对账(§5.7④, 2026-12-29 实施收尾)

| 修 | 可观测预期 | 实测结果(证据) |
|---|---|---|
| ① | PUT 200+HEAD None → unverified_out 记名 + 跳过 on_success | test_462 A 组过: 名单={"uv_1.json"}, on_success 仅 uv_0, stdout 含「记 unverified」 |
| ① | 轮 1 state 旧指纹 + rounds=1 + 零告警 | test_462 B 轮1 过: state files[uv_1].md5=="0"*32, unverified_rounds={"uv_1.json":1}, notify 0 条 |
| ① | 轮 2 重传 + state 前推 + rounds 清空 | test_462 B 轮2 过: 只传 uv_1(1/1), state md5=当前指纹, 无 unverified_rounds 字段, notify 0 条 |
| ① | 连续两轮 → 恰 1 条告警 | test_462 C 过: len(calls)==1, subject 含「连续两轮 HEAD 未确认」, ledger_key=r2_unverified_persist_uvtest, body 含「uv_1.json(2轮)」 |
| ① | 正常路径零行为变化 | test_462 D 过: state 无 unverified_rounds 字段, 零告警, 无 unverified 日志 |
| ① | verify-r2 平日无条件并入 unverified 对账 | test_462 F 过: stdout 含「其中 1 个为上轮 unverified…(#462)」 |
| ② | 补传未生效 → 轮内立即残留告警 | test_462 E 过: len(calls)==1, subject「补传后仍有不一致」, ledger_key=verify_r2_post_repair_residual, stderr「补传后复验仍有 2 个不一致」 |
| ② | 补传生效 → 零残留告警 | test_462 F 过: calls==[], stderr 无复验残留行 |
| ③ | 计数器 + 恰 1 条 notice + DISABLE 开关 | test_462 G 过: counts={readback_empty:2, connection:1}; notice 1 条(ledger_key=r2_write_retry_summary_test462); DISABLE=1 → 0 条仅日志; 空 counts → 零输出 |
| ④ | 新标题全登记点同步, 域归 r2_deploy | test_462 H 过 + test_223(双关键词认)/test_394/test_408/batch1/batch3c 全绿; domain_of(新标题)==r2_deploy |
| ⑤ | 补传明细镜像主日志, 封顶 200 行 | test_462 I 过: 结构断言([N/M] 计数/镜像/截断行)+ bash -n 语法过 |
| ⑥ | RCA 入库 | 本分支 docs/ops/r2-channel-rca-20261229.md(184 行) |

另: 引擎/verify 既有测试面全部同批修复并复跑——test_253_g15/g15b/g16、test_360、
test_364、test_394/397/408(补传桩写 store 模拟生效, 避免修② 新告警混淆既有门控断言
口径)、test_r2_nav_state_reconcile(引擎桩 `**kwargs` 天然兼容 unverified_out)、
test_223(residual 新类 + env 补 len/post_repair_residual)、test_alert_denoise_batch1/
batch3c(台账键计数 2→5, #462 扩点注释)。

## 全量 pytest 第二轮红的修复(2026-12-29, L56 原样计数 139 failed 处置)

第二轮全量实测 `139 failed, 7248 passed, 7 skipped, 176 subtests passed`。逐文件
单跑定位出**三个根因 + 两个守卫/时敏面**, 全部同批修复:

| 根因 | 受影响(实测) | 修复 |
|---|---|---|
| `_upload_glob` 引用 `threading` 但 AST 沙箱 ns 不含它(该函数被 test_codex_r2 / test_overfit_retry / test_overfit_public_verifier 抽源码 exec, 函数体引用的每个名字都要进 ns; `concurrent.futures` 是函数内局部导入所以此前没事) | codex_r2 76 + overfit_retry 12 + overfit_public_verifier 17 = 105 | `_upload_glob` 开头补函数内 `import threading`(照 L2063 `concurrent.futures` 同款先例), 生产语义不变(模块级本就 import) |
| overfit `_delivery_worker` 新依赖 `uploader._retry_round_summary_atexit`, 三个 overfit 文件共用的 worker_fixture 桩(SimpleNamespace)没这个属性 | overfit_delivery 23(共用桩, 一处修覆盖全部) | 桩面补 `_retry_round_summary_atexit=lambda: None`(#397 先例: 沙箱必须一并载入新依赖面); 生产保持 fail-loud 不做防御式 getattr |
| turnover 桩 `upload()` 签名没有 `unverified_out` 参数 | turnover 9 | 桩签名补 `unverified_out=None`(照收不处理, 该桩 put 全成功) |
| test_254 D3 形状守卫断言「源里不许出现 21600 窗」 | 254: 1 | 收紧为 `count == 3`(恰为 #462 三个新告警点), 多于 3 即有人把 repeat 告警改回 6h 照红 |
| test_brief_push_ledger 写死 DATE=20261228 而 main 默认 --date 取真实今天(非我改动面, 12-28 建的用例 12-29 到期红, L51「次日红」模式) | brief_push 1 | 用例显式传 `--date 20261228` 冻结运行日(L51), 纯测试面不改源码 |

修复后七文件复跑 372 passed + 触碰面 139/48 passed 全绿; 第三轮全量实测(L52 终验,
2026-12-29): **`7387 passed, 7 skipped, 176 subtests passed in 1126.67s (0:18:46)`,
EXIT=0, 0 failed**。
**L56 申报: 第二轮末行原样为 `139 failed, 7248 passed, 7 skipped, 176 subtests passed
in 1118.95s`, 无删计数无美化; 139 条全部逐一定位根因后按真缺陷修, 零「flaky」放行。**
