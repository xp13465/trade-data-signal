# #462 R2 通道修复审查报告(feat/r2-channel-fix-20261229)— 2026-12-29

> reviewer 独立审查(worktree agent-ac2a956d7a4f3d83f, fresh context)。只读 + 实跑单测,未改任何业务代码,未触生产/云上/R2。审查范围 = 25 文件 +1140/-49(核心 `scripts/upload_r2.py` +219)。
> 结论速览:**PASS(带 1 条建议修 + 1 条 pre-existing 提示)**。修① 的「不误报+不假成功」两全设计成立;回归面收敛;告警四元组齐且登记;测试真断言无假绿。

## 1. 审查方法(尺子验证行,§10.0)

- 探针=标准工具(git show/diff + grep + sed 逐行读 + pytest 实跑),无自造 harness、无 exec 业务脚本主体。
- 实跑:`.venv/bin/python -m pytest -q test_462 + test_394 + test_397 + test_408` → **46 passed**;`test_223 + test_253_g15b + test_254 + batch1 + batch3c + test_turnover` → **115 passed**(2026-12-29 本 worktree,分支 cbc41ff96)。
- test_462 自带判别力关(A 组正常 HEAD 对照:名单空 + on_success 全回)我逐行复核并在位;notify 打桩生效证明 = 「calls 非零即触达发送链」断言 + http.client.connect 阻断(autouse)+ conftest setdefault DISABLE(测试会话含子进程零外发,L48)。
- 样本真实性:桩模拟的 HEAD None/404 形态与 RCA §3.2 铁证链(158078 PUT 200 后 HEAD 取不到)同型,非人工臆造形态。

## 2. 必查项逐项结论(主控派单清单)

### 2.1 修①「不误报也不假成功」两全 — 成立
- 不误报:etag=None 时仍 `return (i, True, ...)`(当轮成功,09-10 教训注释保留在 2233-2236 不动);单轮零告警(test_462 B 轮1 实证 `calls==[]`)。
- 不假成功:① on_success 不触发(checkpoint/done_map 不固化);② 引擎收尾把 unverified 键 pop 回旧指纹(`_norm_state_val` 兼容旧单字段格式,upload_r2.py:3425-3431);③ partial 分支 `failed_set |= _unverified`(3384);④ 连续两轮才告警(C 组恰 1 条 + ledger_key 断言)。
- **回归面(34 调用点)**:`unverified_out` 默认 None;逐个核了全部 `_upload_glob` 调用方——只有两处传 `verify_etag=True`:引擎(3364,已接名单)与 verify-r2 补传(7932,由修② 复验兜住);其余(1221 recover/3983 offshore/4013-4024 fund_score/4604 intraday/4998 upload-data-files)verify_etag 默认 False,unverified 分支(2237)根本不可达 → **零行为变化**。正常路径(HEAD 200)state 不新增字段、无日志无告警(test_462 D 组断言 `"unverified_rounds" not in st`)。

### 2.2 修② 补传后复验 — 成立
- `total>0 and ok==total` 才复验(自称成功的补传才是假成功藏身处);部分失败走 FAILED_FILES 硬失败链,不双报。
- verify-r2 补传(7932)**不传 unverified_out** → 补传自身 PUT 200+HEAD None 只打日志 —— 由同段复验 `_check` 兜住(HEAD None → ok=False → 残留告警),设计自洽。
- 复验对 gated 键(#397/#408/#394 时窗错位)也复验:补传未生效照样报 —— 合理(时窗错位与通道假成功是两个维度,真故障判别维度零收窄)。

### 2.3 修③ retry 轮级汇总 — 成立,不轰炸
- **「60 秒轮询×告警积压」不存在**:r2_upload_async.sh 的 60s 是看门狗日志字节采样(247 行注释),非告警循环;upload_r2 每通道每轮一个进程,atexit 收尾至多 1 条。
- 计数器 `_RETRY_EVENT_COUNTS` 模块级 dict + threading.Lock → 进程内线程安全;跨进程(upload_r2 vs overfit_monitor vs fund_nav)各计各的,dedup key 按命令分(`r2_write_retry_summary_<cmd>`)、6h 窗 → 最坏几条/天,且仅 retry 事件发生时。
- 与既有告警不重复:readback/connection 的**终态**失败(3 次耗尽 UnsafeWrite)走 _notify_channel_upload_fail 族;本汇总只报 retry 级(重试后恢复),面不重叠(RCA §2.5 正是这个缺口)。
- atexit 挂在锁内(8881,`_acquire_lock_for_command` 之后)、所有非只读 cmd 都挂、豁免命令(list/delete 等只读)不挂 — 合理。
- L48:conftest setdefault `R2_RETRY_SUMMARY_DISABLE=1` 兜住 pytest 会话+子进程;test_462 G 组 delenv 后测真机制 + DISABLE 分支 + 空 counts 分支,三态齐。

### 2.4 修④⑤ — 成立
- ④ 标题换中性、dedup key/台账键不动;`alert_denoise_rules.py` 加「疑似上传未生效」matcher(全仓 grep 独占:仅新标题与测试引用,不吸无关告警);test_462 H 组实证新旧标题都归 r2_deploy 域。
- ⑤ 明细镜像封顶 200 行 + 截断计数行;grep 形态 `^\[N/M\]` 与「对账 N/M」行(带文字已被剔除)不冲突;bash -n 过。

### 2.5 告警四元组(§11)— 齐
- 登记表 `docs/ops/alert-checker-registry-20261015.md` 新增 #60※:tier(notice,send() 默认 severe=False 与 notify.py:1994 签名一致)/dedup 21600/聚合域 r2_deploy/首报策略,四项全。
- 去重键稳定性(L60):`r2_unverified_persist_<label>` 带对象;`verify_r2_post_repair_residual` 固定键但正文列全部残留名(cap=50 截断);`r2_write_retry_summary_<cmd>` 带命令。check_dedup 异常 → 外层 except → 不发送不轰炸;update_dedup 只在 `_verify_r2_notification_handled`(真实送达)才占窗 — 不会出现「无法判定分支无键轰炸」。

### 2.6 测试真实性(L56/尺子)— 无假绿
- test_462 15 用例逐行读:断言精确(state md5=="0"*32、`unverified_rounds=={"uv_1.json":1}`、`len(calls)==1`、ledger_key 逐字符),非弱断言。
- 15 个既有测试桩修复逐 diff 核:全部是**签名兼容**(补 `unverified_out=None`)/**桩面补齐**(overfit worker_fixture 补 `_retry_round_summary_atexit`)/**时敏冻结**(brief_push `--date` 显式传,L51 次日红根治)/**守卫重定位收紧**(test_254 `count==3`、test_223 两处→三处、batch3c `ledger_key 2→5`)— **无一处把旧断言改弱换绿**。
- 实施文档 L56 申报段(第二轮 139 failed 原样计数、零 flaky 放行)与 diff 自洽。

### 2.7 并发 — 安全
- state 读写:上传命令统一 fcntl 互斥锁(8881 `_acquire_lock_for_command`,含 verify);verify-r2 读 state 与引擎写 state 走 `os.replace` 原子替换,读到旧或新不读半。
- r2_safe_write 计数器:进程内 threading.Lock;跨进程不共享(各自 atexit 各自汇总,dedup 防重复)。

### 2.8 版本串/部署(§24)— 不涉
25 文件全部在 scripts/ + docs/,无前端(admin/app.js/lab.js/index.html/sw.js)与 worker 改动 → 无需同 commit bump。

### 2.9 state 结构兼容 — 安全
- 新字段 `unverified_rounds` 仅 unverified 时写入,消费者全核:`nav_journal_selfheal.py:237`(用 state md5 vs 本地判「R2 上是本轮内容」—— 旧指纹≠本地新 md5 → 判不 confirmed,**保守方向**,与修① 语义同向);`backup_state_capture.py:142`(整文件备份不解析);`ops_monitor.py:563`(只引用路径)。无严格 schema 消费者。

## 3. 边界完整性独立复核(§10.8 对账表)

先不看实施文档自推七轴清单,再对账:

| 边界 | 我推 | 实施方 | 判定 |
|---|---|---|---|
| state 旧版/损坏兼容 | 有 | 有 | 一致(isinstance+损坏退全量+rounds 重置) |
| unverified 无旧条目(首传即 unverified) | 有 | 有(pop 后剔除→下轮 changed 必重传) |
| unverified×partial 失败 | 有 | 有(failed_set 并入) |
| unverified×dry-run | 有 | 有(保留 old rounds) |
| 计数确认后清零 | 有 | 有(覆盖写自然消失) |
| verify-r2 并入对账 | 有 | 有 | 一致 |
| 打桩/外发安全(L48) | 有 | 有(conftest+三态测试) |
| **on_payload_confirmed/confirmed_out 在 unverified 时仍触发**(差集①) | 有 | **无** | 见 §4.1 |
| **only_rels 分支计数不落盘**(差集②) | 有 | 无 | §4.2 低分项 |
| **partial 分支丢旧 unverified 键计数**(差集③) | 有 | 无 | §4.2 低分项 |
| **fund-nav sample=100 截断 vs「无条件并入」**(差集④) | 有 | 无 | §4.2 低分项 |
| multipart(>100MB)不 ETag 对账 | 有 | 无 | §4.3 pre-existing |
| atexit×kill -9 不触发 | 有 | 无 | 可接受(有其他告警面) |

差集处置:①登记为建议修(§4.1);②③④显式声明不阻断+理由(§4.2);④另有 changed 字段同轮兜底,实际可达性低;multipart 见 §4.3 上报不修。

## 4. Finding

### 4.1 [建议修·非阻断] unverified 键在 all-data 通道会把 pending 队列 ack 成「done」(提前消费)
- **trace**:diff_range = `upload_r2.py:2247-2248`(etag=None 时 `on_payload_confirmed` 仍触发)→ `_confirm_sent_payload`(3341-3345)`confirmed_out[rel]` 写入 → `cmd_upload_all_data` 4475 传 `confirmed_out=confirmed` → 4460-4468 `actual == expected → states "done"` → outcomes 写 result → `r2_pending_context.py finish`(L131-160)消费:record state→done 墓碑 + **proof 文件删除**,队列不再重发。linkage=满足(修① 目标是堵 unverified 固化链,on_success 堵了,这条侧链没堵)。user_request=reviewer_own。
- **verifier**:command=`git show origin/feat/r2-channel-fix-20261229:scripts/upload_r2.py | sed -n '2245,2248p;3341,3345p;4460,4468p'` + `scripts/r2_pending_context.py finish`(proof_path.unlink 处);expected=unverified(HEAD 未确认)键不进 confirmed_out;observed=2247 无条件触发,confirmed_out 含未确认键。
- **触发条件**:all-data 通道 + R2_EXPORT_PENDING_BATCH 排队存在(deploy 等锁超时 handoff=queued 场景)+ 该键本轮 unverified。R2_EXPORT_PROOF_PATH 在 r2_upload_async 链**未设置**(全仓 grep:只有 deploy.sh:821 场景 setenv)→ 2245 的 `_record_confirmed_publication` no-op,**没有 GET 复验兜底**。
- **影响评估(为何不阻断)**:R2 数据闭环仍有双层兜底——①引擎 state 未前推 → 下轮 all-data changed 必含该键重传;②verify-r2 平日无条件对账 unverified_rounds 键(修① 本身)。实际受损面 = pending 队列语义/审计:那次 run 的 proof 被标 done+删除,「已确认发布」声明与事实不符;若下轮重传前用户撞上,两站短暂不一致窗口与修① 之前相同(不劣化)。**另注意:不能简单在 2247 跳过 on_payload_confirmed** —— payload_validator 场景(turnover/all-data)的 `set(confirmed_signatures) != set(changed_rels)` 会误触发 `sys.exit("missing sent-payload confirmation")` 拦截整轮(3419-3420);正确修法是只在 `_confirm_sent_payload` 的 `confirmed_out` 分支剔除 unverified 名单(confirmed_signatures 保留,它与 state 推进的交互已被 3425 的 pop 正确闭环)。
- 置信度 85(代码链路逐行实读;未构造 pending batch 实际复现)。

### 4.2 已滤低分项(<80,不阻断,如实列出让主控可追问)
1. **[50] only_rels(fund-nav 失败桶定向重传)分支 `_new_rounds` 计算但不 `_save_state`**(3439-3443):unverified 计数断档,连续轮升级告警最坏延迟 1-2 轮;方向安全(只会晚报不会误报)。证据:upload_r2.py:3747-3755 only_rels 来源 + 3439 分支体。
2. **[50] partial 分支 `_new_rounds_partial` 只含本轮 `_unverified`**(3400):上轮 unverified、本轮普通失败(非 unverified)的键计数被重置丢失 → 同样只延迟告警。全成功轮丢「本轮确认键」的计数=预期清零,正确;丢「本轮失败键」的计数=瑕疵。
3. **[50] verify-r2 平日「无条件并入」受 fund-nav 通道 `ch["sample"]=100` 截断**(7809-7810):`(changed∪unverified∪抽样)` 排序后截前 100,极端量级时 unverified 键可能被截。缓解:该键同轮必在 state 的 `changed`(state 未前推→引擎 changed 含它)或下轮 changed,实际覆盖由 changed 兜住,可达性低;文案「无条件」与实现有出入。
4. **[25] test_462 I 组为静态结构断言**(grep 字面量 + bash -n),未构造 tmp_log 实跑镜像逻辑 —— 8 行 shell(grep/head/echo)复杂度下可接受。

### 4.3 pre-existing(不算本次 finding,§10.3① 上报通道)
- **multipart(>100MB)路径不做 ETag 对账**(2201-2218,complete 200 即成功,shared_key 只 HEAD length):同型「PUT 假成功」若发生在 >100MB 对象上,修① unverified 机制不覆盖。RCA 事故文件是 1829B 小 json 不涉;multipart ETag=分片组合 non-md5,技术上无法 etag 对账(设计注释自述)。当前是否有 >100MB 常态产物:未验证。建议后续(如需)用 HEAD length+分段 GET 抽验兜。不改动、只提示。

## 5. 上线后观察锚点(§9.7,给主控排期)
merge 后第一个自然跑的 r2_upload_async 轮 + verify-r2 轮各回核一次:①正常轮主日志无「记 unverified」且 state 无新字段;②告警面不新增(除非真劣化);③云上 timer 不需改(纯脚本逻辑,git pull 生效)。两数据点后再算立住。

## 6. 汇总
- PASS:修①~⑥ 实现与方案三件套对账全部兑现(实施文档「预期 vs 实测对账」12 行逐条有测试锚点,我实跑 46+115 全绿佐证);回归面(34 调用点收敛到 2 条 verify_etag=True 路径且均闭环)、告警四元组、L48/L56 纪律全过。
- 返修项:0;建议修 1 条(§4.1 pending ack,登记待办即可,不阻断 merge);pre-existing 提示 1 条(§4.3);低分滤除 4 条(§4.2)。

(审查完,reviewer 2026-12-29)
