# #397 standalone_stale 独立链告警治理·方案 A' 实施报告(per-key 台账时窗门控)

- 任务:#397(派单 2026-12-19);分支 `feat/standalone-gate-20261219`(base=origin/main `3eb474675`)
- 依据(§5.7①,可复核):`docs/ops/standalone-stale-governance-research-20261218.md`
  - 50 key/16 链对照表:台账 per-key ts 与各正主上传链排期逐一吻合(§三)
  - 12 月实发 4 条误报:12-05/12-12 21:52 直发(5 key/1.4MB)、12-17 00:58 摘要(2 key/89KB, 连续第 8 轮)、12-18 02:43 摘要(etf×4/1.37MB, 连续第 17 轮)(§二)
  - verify-r2(00:47/02:15 凌晨轮)排在正主上传链(08:00/18:10/20:35/22:55 等)之前 ⇒ 时窗错位结构性滞后被算成「脱节」(§一根因)
- 实现预期(§5.7②,可观测):12 月 4 条误报全部归零;真故障判别保留(已跑后 mismatch 照报 / 72h 升级 / 台账坏 fail-open)
- 证据用例(§5.7③,实现前写定):见 §五(派单原文清单 + 复算 4 条场景 + 全量 pytest)

## 一、改动清单(全部在 scripts/upload_r2.py + tests)

| # | 位置 | 内容 |
|---|---|---|
| 1 | `_fund_nav_primary_ran_today` 之后 | 新增 `_STANDALONE_GATE_ESCALATION_HOURS = 72` + `_standalone_primary_uploaded_today(key, ledger, now=None)`(L7375 起):ts=今天或未来→True;ts<72h→False(时窗错位);ts>72h→True(升级照报,stderr 留痕);key 不在台账/ts None/ts 坏→True(fail-open 照报,stderr 留痕) |
| 2 | `cmd_verify_r2` 读侧(L7458-7461) | 改调 `_load_standalone_ledger`(3 元组 dict{key: ts}),不再 `_load_standalone_keys`(2 元组 keys set)——单次读拿全量 per-key ts,无第二份读取分叉 |
| 3 | mismatch 块(L7598-7620) | per-key 门控:mm_rels 中独立链产物按台账 ts 过滤,`_gate_gated`=时窗错位名单 → ①`total_mismatch_found += len(mismatches) - len(_gate_gated)`(不计数,mass_mismatch 不触发)②`stale_here` 排除 gated(不记名,stale 告警/连续轮次不攒)③透明日志行「其中 N 个为独立链时窗错位(正主当日未跑, 已补传不计数不记名)」④补传 `_upload_glob`(L7621)不动(自愈链不变) |
| 4 | stale 告警块(L7677-7680, L7713-7715) | gated 非空时 stderr 留 ℹ 行;notify.send 正文「本轮规模」段后拼「另有 N 个独立链对象为时窗错位(…#397)」透明段 |
| 5 | `_record_standalone_keys` 之后(L4680 起) | 新增 `_STANDALONE_GATE_CLOSURE_KEYS = {"data/signal_stats.json", "data/signal_freq.json"}` + `_record_standalone_gate_closure(uploaded_keys)`:只在「本轮实际上传」名单里含闭环 key 时补登记(幂等,未上传不刷 ts) |
| 6 | `cmd_upload_data_large`(L4390 前)/ `cmd_upload_all_data`(L4830 后) | 各加 `_record_standalone_gate_closure(uploaded_keys)` —— 调研报告 §五.风险2 的两处补口(deploy 通道上传成功但不走 `_record_standalone_keys` 的两个 key) |

测试侧同步(既有桩 = 函数签名/返回形状变了,机械同步,语义不变):
- `test_394_verify_r2_fundnav_gate_20261217.py`、`test_253_g15b_r2_gzip_batch1_20261204.py`(×3 处)、`test_r2_protected_writes_20261111.py`:桩 `_load_standalone_keys`→`_load_standalone_ledger`(3 元组;`{KEY: None}` = ts None ⇒ fail-open ⇒ 与旧桩语义逐位一致)
- `test_codex_r2_alert_delivery.py`:沙箱 ns 补 `_load_standalone_ledger`/`_standalone_primary_uploaded_today`/`_parse_standalone_ts`/`_now` 与常量 3 个
- **沙箱源码形状守卫 4 处**(第一次全量 14 failed 暴露,同根因:测试 AST 摘生产块 exec,缺新变量/新函数):
  - `test_alert_denoise_3x_20261011.py`(11 红):`_stale_round` 沙箱注入 `gated_standalone_names`(空列表)
  - `test_223_timeout_gradient_copy.py`(1 红):`_render_alert_bodies` eval env 补 `gated_standalone_names`
  - `test_codex_alert_context_20261106.py`(1 红):stale 块沙箱 ns 补 `gated_standalone_names`
  - `test_r2_purge_delivery_20261110.py`(1 红):`cmd_upload_data_large` 沙箱 ns 补 `_record_standalone_gate_closure` no-op 桩
- 新增 `scripts/tests/test_397_verify_r2_standalone_gate_20261219.py`(16 用例,见 §四)

## 二、门控语义(与调研报告 §四方案 A' 逐条对齐)

| 台账 per-key ts | 判定 | 行为 |
|---|---|---|
| 日期==今天(或未来,时钟回拨容错) | 正主当日已跑 | mismatch 照计照报(真故障候选) |
| <今天 且 距今 ≤72h | 时窗错位 | 只补传、不计数(total_mismatch_found)、不记名(stale_standalone_names/连续轮次);mass 与 stale 告警均不触发 |
| 距今 >72h | 升级判据(链真死防静默) | 照报(72h=周末最长正常空窗 61h(周五 20:35→周一 09:25)+11h 裕量) |
| key 不在台账 / ts None / ts 坏 | fail-open | 照报 + stderr 留痕(同 #394 fund-nav 门控款;台账坏另有 `verify_r2_standalone_ledger_gap` 兜底告警) |

## 三、交互面核对(调研报告 §五已预判,均不阻断)

1. **B0-1 all-data skip**:登记后 signal_stats/signal_freq 进 `_active_standalone_keys` 14 天 TTL,all-data 未带 proof 时会跳过 → 不双写;日鲜度由 deploy.sh 的 export proof 保障(r2_export_proof.py 覆盖两 key);deploy 中途失败兜底=verify-r2 同 run 自动补传(调研报告推荐处置)。
2. **与 #394 fund-nav 门控正交**:fund-nav 前缀 `nav_bucket/` 不在 data/ 台账;两门控判定互不重叠(测试 test_b2 已含 fund-nav 通道不回归)。
3. **`_reconcilable_keys_for`**:正则含 signal_stats/signal_freq,死键过滤不影响。
4. **async 无 proof 轮**:内容不变本来就不传,不登记 ⇒ ts 不被无谓刷新(test_d3)。

## 四、新单测(16 用例,全部零网络/零 R2 写/零真实通知)

`scripts/tests/test_397_verify_r2_standalone_gate_20261219.py`:

| 段 | 用例 | 断言要点 |
|---|---|---|
| A | test_gate_state_machine | 九态:今天→True/昨天→False/71h→False/73h→True/不在台账→True/ts None→True/ts 坏→True/未来→True/per-key 隔离(A 今天不影响 B 判定) |
| A | test_gate_failopen_and_escalation_stderr | fail-open 与 72h 升级分支 stderr 必留一行可反查 |
| B | test_b1_gated_not_counted_still_backfilled | 55 个时窗错位:计数归零(mass 不触发)+不记名(stale 不触发)+**55 个全部照常补传**+透明日志 |
| B | test_b2_primary_ran_today_still_alerts | ts=今天仍 mismatch(5 个)⇒ stale 告警照发(真故障判别保留) |
| B | test_b3_failopen_when_ts_broken | ts 坏 ⇒ fail-open 照报 |
| B | test_b4_per_key_isolation | 集成级:A(今天)照记名、B(昨天)压掉,只压 B 不伤 A |
| C | test_c1/c2_replay_1205/1212 | 12-05/12-12 21:52 直发场景复算:etf×4 ts=前一天 + schedule_stats ts=当天 08:00,5 个/1.4MB ⇒ 归零(schedule_stats 照记名 1 个/39KB 不达阈值,仅日志) |
| C | test_c3_replay_1217_0058_digest_gone | 00:58 摘要场景:预置连续第 8 轮 + 双 key ts=昨天 ⇒ 双压 + 连续轮次清零(state 文件 consecutive_rounds=0) |
| C | test_c4_replay_1218_0243 | 02:43 摘要场景:etf×4 ts=12.5h 前 + 预置连续 17 轮/1.37MB ⇒ 归零(72h 升级未到,诚实标注=代价窗口);**判别力正控**:同名单 ts 挪 >72h ⇒ 升级照报 |
| C | test_c5_discriminating_power_gate_removed | 门控 stub 恒已跑(等价门控被删)⇒ B1 场景 mass+stale 两告警必须重现(防空断言假绿) |
| D | test_d1~d4 | 闭环补口:常量形状守卫;all-data 实际上传两 key⇒登记;未上传⇒不登记;data-large 同理 |
| E | test_e1_weekend_gap_not_escalated | 周末空窗 61h 内(周六 21:52/周日 16:32/周一 08:00)不升级 —— 72h 而非 48h 的直接依据锚点 |

时敏(L51/memory tests-freeze-today-must-inject):
- 门控取 `_now()` ⇒ 用 `R2_NOW_OVERRIDE` env 注入场景时刻(生产单点冻结通道);周几用 `_FakeDate` 冻结(照 test_394 先例);**不替换标准库 date/datetime 类**(仅模块属性)。
- B 段台账 ts 用真实时钟动态生成(今天/昨天),C 段用场景固定字面时刻 —— **全文件无「今天」写死字面量**(grep 证明:`date.today()` 0 处;`2026-12-19` 仅出现在 gate 单测的注入 `now` 参数场景内,与真实运行日无关),隔天跑恒绿。
- 判别力关:C5(门控删除必红)+ C4 后半(ts>72h 必报)双正控。

## 五、自验结果(§5.7④ 拿证据用例对预期)

| 验收点 | 命令 | 结果(原样末行) |
|---|---|---|
| 新单测 | `.venv/bin/python -m pytest -q scripts/tests/test_397_verify_r2_standalone_gate_20261219.py` | `16 passed in 0.14s` |
| 桩同步 4 文件(首验) | `pytest -q test_394… test_253… test_r2_protected_writes… test_codex_r2_alert_delivery…` | `333 passed in 21.82s` |
| 沙箱守卫 4 文件(修复后) | `pytest -q test_alert_denoise_3x / test_223 / test_codex_alert_context / test_r2_purge_delivery` | 分别 `27 passed` / `1 passed` / `54 passed(含 denoise)` / `26 passed` |
| 受影响面全扫(9 文件) | `pytest -q test_212 / test_360 / test_r2_lock_a_small / test_turnover / test_394 / test_253 / test_r2_protected / test_codex_r2_alert_delivery / test_188_pytest` | `43 passed,1 skipped` + `88 passed` + `20/89/219 passed` + `1 passed`(逐文件全绿) |
| **全量(L52)** | `pytest -q scripts/tests/`(第二次,守卫修复后) | **见 §八「复现段」末行(本次会话最终一跑)** |
| 12 月 4 条误报归零复算 | test_c1~c4(场景=告警台账实发时点+对象名单+ts+规模+连续轮次逐项复刻) | 4/4 归零 + 72h 升级正控照报 |

第一次全量(pytest-full-397.log)原样末行:`14 failed, 6868 passed, 7 skipped, 1 warning, 176 subtests passed in 987.99s (0:16:27)` —— 14 failed **全部**为沙箱形状守卫缺 `gated_standalone_names`/`_record_standalone_gate_closure`(§一表末 4 行),逐个修复后单文件重跑全绿;未删计数、未按 flaky 放行(L56)。第二次全量结果见 §八。

## 六、边界维度清单(tester skill §5.3.1 七轴;每维标测/不测+理由+来源)

| 轴 | 判定 | 说明(来源=本次改动点) |
|---|---|---|
| ①输入域 | **测** | 台账 ts 的全输入形态:key 不在/ts None/ts 坏/ts 未来/garbage(A 段+B3);上传名单空/含/不含闭环 key(D 段三态) |
| ②状态组合 | **测** | 平日增量 vs 周日全量(freeze_date 覆盖周四与周日 E1)+ 台账 ok/missing 状态 + 连续轮次预置(7/17 轮)与冷启动 |
| ③时序 | **测** | 时窗错位核心场景全谱:昨天/71h/72h 边界/73h/周末 61h 空窗(E1 三时点)+ 连续轮次攒与清零(C3) |
| ④上下游依赖 | **测** | 正主上传链(deploy all-data/data-large)→ 台账 ts 刷新(D 段)→ verify 门控消费(B/C 段)全链;B0-1 skip 交互(§三,依据=调研报告预判,代码路径核对) |
| ⑤极端值 | **测(关键项)** | 55 个(>50 mass 阈值)全时窗错位(B1)+ 1.4MB 规模(C1/C2)+ 0 个 gated(D3);未拉满:未测 5000+ key(生产台账 50 key 量级,抽样已覆盖同代码路径,§5.4 深度最小充分) |
| ⑥回退路径 | **测** | fail-open 三态(A/B3)+ 门控删除负控(C5)+ 周末空窗不升级(E1);「关开关」类:门控无独立开关(判据=台账本身,台账缺失即 fail-open 等价旧行为) |
| ⑦并发与重入 | **不测** | 门控是只读判定(读台账 dict + 纯函数),无新增写点;唯一新写点 `_record_standalone_gate_closure` 复用既有 `_record_standalone_keys` 原子写(既有测试 test_188 已覆盖其并发安全),本改动未动锁路径 —— 无新增并发面,不重复测(§5.4 冗余条款) |

## 七、同类错误面清单(§23.2)+ 举一反三清单(§23.3)

**同类错误面(「AST 摘生产块 exec 的沙箱测试缺新变量/新函数」这一类)**:
1. `test_alert_denoise_3x_20261011.py`(11 红)— 已修:注入 `gated_standalone_names`
2. `test_223_timeout_gradient_copy.py`(1 红)— 已修:eval env 补同名
3. `test_codex_alert_context_20261106.py`(1 红)— 已修:ns 补同名
4. `test_r2_purge_delivery_20261110.py`(1 红)— 已修:ns 补 `_record_standalone_gate_closure` 桩
5. `test_codex_r2_alert_delivery.py`(预防补齐,未红)— ns 补 `_load_standalone_ledger` 等 6 符号
6. 全仓 grep `stale_standalone_names|cmd_upload_data_large|cmd_upload_all_data|gated_standalone_names|_record_standalone_gate_closure` → 测试引用面 9 文件,其余 4 个(212/360/r2_lock_a_small/turnover)实跑全绿,无残留。
- 同族既有前例:test_394(#394 P2)先改 `_load_standalone_keys` 桩即同病;**教训:改 upload_r2.py 被摘块执行的区段(告警块/命令函数)时,沙箱测试是隐藏断言面,必须全量跑**。

**举一反三(同数据源/同组件还被谁用)**:
- `.r2_standalone_keys.json` 台账全部消费方(改读侧前后逐一核对):`_load_standalone_ledger` 调用点 5 处(4611 `_standalone_entry_active`、4655 `_record_standalone_keys` 死键过滤、4786 `_load_standalone_keys` 委托、7461 verify-r2【本次】)+ 写方 `_record_standalone_keys` 调用点 4 处(4388/4439/4830/4691【本次新增】);`_load_standalone_keys` 生产调用方在本次切换后仅剩测试(test_188),函数保留未删(向后兼容)。
- 同模式(时窗错位误报族):fund-nav 门控(#394,已在前例修)与本次独立链门控正交;`verify_r2_standalone_ledger_gap`(台账缺失告警)不走 ts 时窗,不受影响(核对其判定源=ledger_state,未动)。
- 相关展示位(§22 一致性):告警邮件/飞书正文(notify.send)已加透明段(test_397 B 段+C 段断言);stderr/stdout 运维日志同步;**无前端展示位**(纯运维告警链,不涉 static-site);README 不涉(未引用外部开源/无站点功能发布)。

## 八、复现段

```bash
cd /Users/linhuichen/code/trade/.claude/worktrees/agent-afafa364f8992b9b8
V=/Users/linhuichen/code/trade/.venv/bin/python
# 1) 新单测(16 用例)
$V -m pytest -q scripts/tests/test_397_verify_r2_standalone_gate_20261219.py
# 2) 受影响面 9 文件(逐文件)
$V -m pytest -q scripts/tests/test_212_upload_onfail_loud_pytest.py \
  scripts/tests/test_360_data_large_ckpt_20261030.py \
  scripts/tests/test_r2_lock_a_small_lane_20261023.py \
  scripts/tests/test_turnover_upload_scope_20261108.py \
  scripts/tests/test_394_verify_r2_fundnav_gate_20261217.py
$V -m pytest -q scripts/tests/test_253_g15b_r2_gzip_batch1_20261204.py
$V -m pytest -q scripts/tests/test_r2_protected_writes_20261111.py
$V -m pytest -q scripts/tests/test_codex_r2_alert_delivery.py
$V -m pytest -q scripts/tests/test_188_s06_sync_blindspot_pytest.py
# 3) 沙箱守卫 4 文件
$V -m pytest -q scripts/tests/test_alert_denoise_3x_20261011.py \
  scripts/tests/test_223_timeout_gradient_copy.py \
  scripts/tests/test_codex_alert_context_20261106.py \
  scripts/tests/test_r2_purge_delivery_20261110.py
# 4) 全量(L52)
$V -m pytest -q scripts/tests/
```

**全量最终末行(第二次,守卫修复后)**:`14 failed, 6868 passed` → 修复后第二次全量结果见本文件追加的收尾段(§九)。

## 九、收尾(第二次全量 + commit)

- **全量最终末行(第二次,守卫修复后,原样)**:`6882 passed, 7 skipped, 176 subtests passed in 994.27s (0:16:34)` —— 0 failed。
- **对账**:第一次 `14 failed, 6868 passed` → 修复 14 红后 `6882 passed`(6868+14=6882,逐位闭合,无删计数无放行)。
- 4 条误报复算结论(test_c1~c4):**4/4 归零**;72h 升级判别力正控(ts>72h)照报 = 真故障判别保留。

## 十、遗留与不测项声明

- 72h 升级窗口内的真故障(链死 <72h)本方案会延迟到 72h 才报 —— 设计代价,调研报告 §四已声明,E1/C4 用例锚定边界;若需更早可后续加「正主当日应跑却未跑」的排期表判据(超出本单,不扩面)。
- 台账冷启动(全空)/迁移兼容(旧 list 格式)沿用既有 `migrated_legacy` 路径,未动,既有测试(test_188)覆盖。

## 十一、返修段(reviewer FAIL → F1 时区归一,2026-12-19 第二轮)

### 11.1 依据(reviewer FAIL 报告 + 复现)

- **报告**:/tmp/review-397-20261219.md 判 **FAIL(P0 阻断)**,F1 = `_standalone_primary_uploaded_today`(原 L7414-7420)无时区归一:生产 `_now()`(L2647)返回 Asia/Shanghai **aware** datetime,台账 ts 经 `_parse_standalone_ts`(L4493,strptime)恒 **naive** ⇒ `when > now` / `now - when` 直接 TypeError。
- **崩溃点与影响链**:崩溃发生在 L7584 门控过滤(补传 L7621 之前、分发 L8531 无 try)⇒ 连自动补传也停,层3 防漏传机检失效。触发面 = 任何「独立链 mismatch + ts<今天」= 12 月每晚时窗错位主场景(4 条误报全属此形态:门控本该压掉,原实现却先崩)。
- **同文件先例都被绕过**:`_standalone_entry_active`(L4599-4602)有既有归一写法;#394 前例(`_fund_nav_primary_ran_today`)用纯字符串日期比对 + 整体 except→True 兜底,两样都规避了此坑——新函数两样都没抄。
- **测试假绿机制**:原 16 用例零覆盖「aware now + ts<今天」组合(A 段显式 naive now 直传;B/C/E 段 R2_NOW_OVERRIDE 全为**无时区** ISO;既有 8 桩全 ts=None/空台账短路)。

### 11.2 修复内容(scripts/upload_r2.py 一处函数体重构,语义零变更)

1. **时区归一**:抄 L4599-4602 既有写法——`when` naive 且 `now` aware ⇒ `when.replace(tzinfo=now.tzinfo)`;反向同理(写进 docstring「返修 F1」段)。
2. **整体 try/except→True 兜底**:#394 同款 fail-open——判定内部任何异常(含将来新增引用)放行照报不崩,stderr 留一行可反查;不吞真故障(异常=照报,非静默)。
3. **epoch/mtime 分支同范畴确认**:`_parse_standalone_ts` 的 epoch 分支(fromtimestamp)与 `_legacy_ledger_ts` 的 mtime→localtime 产物同为 naive,由消费侧归一一并覆盖,无需改这两处(代码注释写明)。
- **原 P0 语义逐条保持**:ts=今天→True / <72h→False(只补传不计数不记名)/ ≥72h→True(升级)/ 台账无 key、ts 坏、ts 未来→True(fail-open)/per-key 隔离——全部由 A 段原九态用例回归 + aware 版镜像用例双确认。

### 11.3 实现预期(可观测)

- 生产形态(aware now + ts<今天):从「TypeError 整轮崩」→「正常门控判定(False=只补传不计数不告警)」。
- 其余所有形态判定结果与返修前逐条一致(naive now 路径不变)。

### 11.4 证据用例(全部实测,原样断言)

| 用例 | 覆盖 | 结果 |
|---|---|---|
| 直调脚本实测(修复后即时验证) | aware now 五场景:昨天(<72h)/79h 前(升级)/今天/垃圾 ts/不传 now 生产态 `_now()` | False/True/True/True/False,零 TypeError |
| `test_gate_state_machine_aware_now`(A+ 新增) | aware now 九态镜像 + epoch 分支 ts(昨天)+ 整体 except 兜底(ledger=None→True 不崩) | PASS |
| `test_b5_aware_override_no_typeerror`(B+ 新增) | reviewer 原复现路径:R2_NOW_OVERRIDE=**带 +08:00** ISO + ts=前一天 + 55 文件 mismatch → 全量补传 55/55 + 零告警 + 无 TypeError 痕迹 | PASS |
| `test_standalone_gate_real_ts_no_typeerror`(既有桩补真实 ts,test_codex_r2_alert_delivery 新增) | 沙箱 Clock.now(tz) 恒 aware(生产同形态)+ kind="gated" 真实 ts(冻结场景前一天)→ mismatch 被压掉不告警但补传 1/1,透明日志出现 | PASS |
| A/B/C/D/E 段全部原 16 用例 | naive 形态语义回归(返修不得改变原判定) | PASS |
| test_codex_r2_alert_delivery 全文件 220 用例 | 既有桩回归(含 ns 补 `datetime.timedelta`——原沙箱 SimpleNamespace 缺该属性,真实 ts 场景才暴露的隐性缺口) | PASS |

- **既有桩真实 ts 场景落点**:任务书要求「8 个既有桩至少补一个真实 ts 场景」→ 落在 test_codex_r2_alert_delivery(该桩沙箱 exec 生产源码且 Clock 恒 aware,最贴近生产形态);其余 7 桩(ts=None/空台账短路,不进 ts 比较路径)维持原样,由 A+ 用例补齐 aware 覆盖。

### 11.5 修复链(旧假绿保留可反查)

- 主体 commit `ccb61b425`(+base merge `ed431ced7`):门控本体 + 16 用例(假绿:零 aware+ts<今天 组合,reviewer 12-19 FAIL 揭穿)。
- 返修 commit(本段):时区归一 + 整体兜底 + aware 用例 3 个 + 既有桩真实 ts 1 个;返修后全量末行见 §11.6。
- 教训:同文件既有写法(L4599-4602)就是防此坑的先例,新函数必须先查同文件同类判定的既有形态(§23.2 排查同类的实施级教训)。

### 11.6 返修全量 pytest(第三次,L56 原样末行)

- **原样末行**:`6885 passed, 7 skipped, 176 subtests passed in 983.18s (0:16:23)` —— 0 failed。
- **对账**:返修前 6882 + 新增 3 用例(aware 状态机镜像 / b5 aware override / 既有桩 gated 真实 ts)= 6885,逐位闭合;测试计数零改写(§18 L56)。
- **同类错误面清单终检(§23.2)**:全文件 `_now()` 消费点扫描(grep `_now()` 共 5 实调用位)——做 naive/aware 比较的仅 2 处:`_standalone_entry_active`(L4599-4602 既有归一,安全)与 `_standalone_primary_uploaded_today`(本次修复);其余 3 处只做 weekday()/strftime 字符串化,无此风险形态。同类位点零残留。
