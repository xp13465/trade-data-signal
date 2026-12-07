# 独立审查报告:feat/r2-observability-comments-20261206(HEAD c86a90f62,base 2b9aae932)

reviewer agent · 2026-12-07 · 只审不改(零 Edit/零 push/零 sudo/零通知;全部 Bash 带 timeout;无 `moved to the background`)· 树:worktree agent-a5cfd4c699cf3377d

## 判定:PASS-带建议

无必改项。1 组建议项(任务书点名的 2 处遗留运行时字符串,定性=建议下批同改,不阻断);低分项 4 条已滤(见末尾)。

## 必审项逐条结论

### 1. shell 语义与回归面 — PASS
- **无 set -e / 无 pipefail**:`scripts/r2_upload_async.sh:29-30` 仅 `set -u`,且注释明示「不 set -e: 每通道显式判退出码」;`grep -n 'set -'` 全文仅 `set -u`(L29)/`set -a`(L117)/`set +a`(L120)。⇒ 特判 `grep|grep -v|tee` 管道无匹配时 grep 退出码 1 **不可能**打断 async(不存在打断链路);`PIPESTATUS` 未使用也不需要。
- **rc 零污染**:`wait "$pid"; rc=$?` 在 L333(特判块**之前**)捕获,L346 `return "$rc"` 显式返回;特判管道退出码被丢弃。包裹层 `run_r2_upload`(L189-196)`local _rc=$?` 拿到的是 impl 的显式 return。`_run_r2_upload_impl` 唯一调用方=包裹层(grep 全文仅 L189 一处调用+L208 定义)。
- **其它通道零影响(逐行核过)**:guard `[ "$desc" = "verify-r2" ]` 精确字符串相等;`run_r2_upload` 全部 19 个调用点(L404-436 共 17 个 `upload-*`/`purge-low-freq`,L511 `verify-r2` 唯一),收尾 `verify-channels`(L454)不走 `run_r2_upload`(直跑 `$PY` 无 desc)。`set -u` 下 `$desc`(L209)/`$tmp_log`(L222)/`$LOG`(L83)均已定义。
- **bash -n**:PASS(`bash -n scripts/r2_upload_async.sh` 无输出)。
- **三组模式与真实输出逐条对齐(防死模式)**:枚举 `upload_r2.py` cmd_verify_r2 全部 print(L6697/6700/6724/6771/6780/6826/6833/6855/6858/6865/6908/6912/6917/6980/6982)+ verify 路径内 3 处 `⚠ notify 告警发送失败`(L6892/6947/6977,子进程 stdout/stderr 经 `>"$tmp_log" 2>&1` 全落 tmp_log)——全部被 `\[verify-r2\]|FAILED_FILES|^⚠ notify 告警发送失败` 命中(`\[`/`\]` 已转义=字面量;两种括号变体「(不阻塞):」L6892 与「（不阻塞）：」L3983/4085 共享被匹配前缀,且后两处在 verify 路径外无碍)。

### 2. awk 尾行语义 — PASS
- diff 对 awk 行零 -/+(base `2b9aae932` 中 L335 → 现 L344,偏移 +9,与测试 docstring 声明一致);`grep -cF "awk '!/^R2_LOCK: "` = 1(唯一)。
- 行序:特判块(L340-343)先写、awk(L344)后写 ⇒ 主日志**最后一行语义不变**(awk 尾行仍在其后;其后还有 finalize/结束行)。「✓ 对账完成」行出现 2 次(特判+awk)——注释显式声明「与摘要批末尾重复一次, 无害」,测试③断言恰 2 次;下游解析方实测为零(见 §10.8 对账)。
- `-vE '对账 [0-9]+/[0-9]+'` 误杀面:枚举全仓含「对账」的 print,唯一 `对账 N/M` 形态=进度行 L6826;「无需对账 key」(L6780)、「对账完成」(L6980/6982)、「共查 N key」均不匹配该 ERE ⇒ 零误杀。

### 3. 日志体量与噪声 — PASS
- 实测(从脚本原文抽取特判块+awk 行,在测试同款桩日志上执行):单趟镜像 **40 行 / 38 条 [verify-r2] / 3350 字节**;×5 趟=16.4KB/天,×7 趟=22.9KB/天——与「20~40 行 / 约 27KB/天」同量级(27KB 略高于实测锚点,因真实「涉及文件名」长行比桩更长,落在实施方声明的 10~30KB 带内)。
- 桩通道清单与 `_R2_CHANNELS` 实测 18 个 label 逐一对上(`lab…news-digest`,python 实读)⇒ 样本形态=真实生产形状。
- 除故障行外无夹带:R2_LOCK(行首 `R2_LOCK: `)与等锁心跳(「⏳ 等待 R2 上传锁」)天然不命中模式;`tee -a "$LOG"` 引号正确,`$LOG`(L83)=每趟独立时间戳文件,无轮转问题;增量 3.35KB vs 单趟现有日志 180~296KB ≈ 1~2%。

### 4. 测试有效性 — PASS
- `scripts/tests/test_r2_verify_detail_retain_20261206.py` 定向跑:5 passed(0.08s)。
- **反例判别力(临时副本,未动工作树)**:
  - 反例A(删特判块 176 字符)→ 4 failed(extraction 锚点断言+行为断言全红);
  - 反例B(删 `-vE '对账 N/M'` 过滤)→ 2 failed(形状守卫抓「对账 [0-9]+/[0-9]+ 不在块内」+行为断言抓进度行泄漏);
  - 反例C(第一组模式漏 FAILED_FILES)→ 3 failed。
- 形状守卫**不绑行号**:按内容锚点(`SPECIAL_START` 字符串 / `SRC.rindex('_mirror_r2_lock_events…')` / `startswith("awk '!/^R2_LOCK: ")` 唯一性),脚本内加行不会假红;docstring 中「原 L335/+9」仅为信息性文字非断言。
- 尺子安全(L50):static-only——抽取**原文**块经 `bash -c` 执行(被测对象=纯过滤块,不 source/exec 业务脚本主体、零网络/零 R2/不写生产目录)。
- 全量回归:定向 69 个相关测试文件(全部引用改动脚本的 tests)= **1634 passed, 1 skipped, 86 subtests passed, 0 failed**(243s)。**全量 6733 例未独立重跑**(如实标注;定向子集已覆盖所有 grep 改动脚本字面量的形状守卫,CI 将在 push 后全量把关)。

### 5. 注释订正正确性 — PASS
- **「deploy 17:50 upload-all-data 结构性跳过台账 key」代码层证实**:`upload_r2.py:4114-4147`(B0-1 注释 + `_exclude_small = _is_all_data_excluded(f) or (key in _active_standalone and not _authorized_shared(f))`)+ `:4657`(upload-data-files 每轮 `_record_standalone_keys` 登记,含 news_digest 顶层+归档)+ `:4287`(intraday 登记 etf 4 文件+schedule_stats)+ `:6740-6778`(verify-r2 平日无条件纳台账 key 对账+自动补传)。
- **口径锚点**:`docs/ops/r2-lock-plan-20261023.md:192`(B0-1 定义)、`:457-458`(跳过有效 key+14 天过期+verify-r2 不做过期过滤)、`:505-506`(拍板表:B0-1 采纳;「verify-r2 每日全量对账兜底,误跳过会被自动修复」)——订正注释与拍板口径一致。
- **fetch_news 2 处同款订正成立**:「news_digest.json 及 <YYYY>/ 归档每轮经 upload-data-files 登记进独立链台账」= L4657 机制;「12-06 05:08 云上实测 verify 补传 news_digest 2 个」= r2-sunday-recheck 文档 L38(补传 3 个=schedule_stats+news_digest/2026/2026-12-06.json+news_digest/_index.json)逐字对上(云上观测引自落档文档,未独立重放——如实标注)。
- **云上安装态订正一致**:`docs/deploy/systemd-units-20260912.md` 头部 L21(12-06 核正:已于 2026-12-05 01:46 安装并启用)+ §2.46(L2243);`gen_systemd_units.py --check`=111 unit(=52 service+59 timer);实读 `gen_schedule_stats.CLOUD_MANAGED_UNITS` len=17(5 个 .service,含 trade-exec-timer-watch)。
- **任务书原命令复核**:`grep -rn '尚未装云上' scripts/` → **零命中**(rc=1)。docs/deploy/systemd-units-20260912.md 的 2 处命中=历史条目(12-05 原文)+12-06 核正注(引用原文),按 §6④ 历史不追改,正确保留。

### 6. §10.8 边界完整性独立复核 — PASS(差集 5 条全部落位处置)
先自推 15 项(进度文件步3,落定于读实施方文档前),再与 design doc「兼容性核查/兼容性分析」+ sunday-recheck「步骤5 异常分支」对账:
- **两边都有(判定合理)**:其它通道零影响 / 下游无解析器(我独立复核:`grep '对账完成|自动补传'` 全仓仅 run_daily_brief.sh:63/76 自打行+overfit_monitor.py:2368 docstring;`r2_upload_async_*.log` 内容零消费方——deploy.sh:843 注释性追加、r2_upload_skip_notify 用的是另一文件 `r2_upload_async_skip.log`、alert_denoise_rules.py:1227-1229 verify-r2 族=notify subject 哈希)/ 看门狗判据不碰主日志(停滞=mtime、低速=tmp_log 字节,均在 wait 前读;新块只读 tmp_log)/ kill 分支(三处 return 1 于 L280/291/325,均在特判块前;verify-r2 被 kill 走 _dump_kill_tail 30 行,旧行为未动)/ 生产入口单点(L511 唯一;R2_ASYNC_UPLOAD=0 回退同一脚本本体)/ 尾行重复一次 / 心跳+R2_LOCK 不误留 / tmp_log 生命周期不变 / R2_CHANNEL_FAIL_DEFERRED_RESOLVED 无耦合。
- **实施方有我没有(接受)**:R2_CHANNEL_FAIL_DEFERRED_RESOLVED 顺带项评估(357 个历史日志 0 命中)。
- **我有实施方没有(差集,逐条处置)**:
  1. 通道失败路径 Python traceback 行(无 [verify-r2] 前缀)不进明细 → **显式声明不测+理由**:改动严格增量(旧行为只留 1 行,新行为≥旧行为);引擎失败主形态 FAILED_FILES 行已覆盖;traceback 场景另有通道失败行+R2_FAIL 收尾 notify 兜底。
  2. 中文/⚠ emoji 在 grep -E 的 locale 行为 → **显式声明不测+理由**:模式纯字面量+ASCII 构造(仅 `[0-9]+`/`|`/`^`),C locale 逐字节匹配语义等价;既有先例(r2_upload_async.sh:165 grep 中文)生产在跑;双平台已验(macOS BSD grep 绿;CI GNU grep 待 push 后验证)。
  3. `-vE` 误杀真实摘要行 → **已实测排除**(见第 2 条结论)。
  4. 同一 desc 重复调用致 tee -a 重复 → **显式声明不测+理由**:verify-r2 调用点唯一(L511),函数内单趟一次;LOG 每趟独立时间戳文件。
  5. set -u 变量定义 → **已核**(第 1 条结论)。
  差集非空但全部为「已实测排除/显式声明不测+理由」,无需补测项、无需上报拍板(无未处置项)。

### 7. 遗留项定性(2 处运行时字符串)— 建议「下批同改」,本批保持留界不算 FAIL
- `scripts/push_schedule_stats.sh:88`:「⚠ schedule_stats R2 上传锁忙, 本轮跳过(SKIPPED_LOCKED, 下轮重试; **缺口由 deploy 17:50 upload-all-data 兜底**), 非上传成功」——与本批同文件订正后的注释(L63-68「旧『deploy 兜底』注释已失效」)**自相矛盾**。
- `scripts/fetch_news.py:781-784` 超时行:「…(顶层 news_digest.json 另有 **17:50 deploy upload-all-data 兜底**), 请人工确认…」——同理。
- **解析依赖实测**:陈旧后半句全仓零依赖(`grep 'deploy 17:50|upload-all-data 兜底'` 两文件外 0 命中);唯一硬依赖=「SKIPPED_LOCKED」token(gen_schedule_stats.py:974/981/1139 计数)与「✗ [fetch_news] R2/staticdata 同步超时」前缀(gen_schedule_stats.py:425/1078 ANOMALY_RE)——**修正时保留 token/前缀、只替换兜底句即安全**。
- 定性理由:这是活代码当前会打印的用户可见输出(非 §6④ 历史记录),排障时误导读者等一个不会来的 deploy 兜底(实际兜底=下一轮 fetch_news/下一趟 verify-r2);实施方本批边界=注释订正(运行时字符串属 B 级须 review),且已如实上报未静默——处置合规;建议下批低风险同改。

### 8. 无关改动混入 — PASS
- 2 份 docs/ops 均为本批本体产物:`r2-etf-upload-design-20261206.md`(Q1/Q2 调研,新代码注释直接引用「调研 Q2」)与 `r2-sunday-recheck-20261206.md`(周日回核,新代码注释直接引用「tester 周日回核异常分支 3」=其步骤5 异常分支3,逐字对上);§23.5 四件套(研究类文档无生成脚本要求)证据链/复现段/已验证清单/未验证项在位,无夹带。
- 文档头部声明的 tester 残留轮询(pid=41721)已实测自清:`pgrep -fl recheck_2115` 无进程、无落盘残留。

## 尺子验证行(§10.0)
- 探针=测试静态抽取+`bash -c` 执行被审块本身(门控=pytest 显式文件清单,正面白名单,无环境变量门控);样本=按 cmd_verify_r2 真实 print 格式逐条构造(18 通道 label 与 `_R2_CHANNELS` 实测对上);判别力=反例 A/B/C 全红;本人全部 grep/pytest 命令带显式 timeout,无 -v/-i,零 token echo;全部结论可复现(命令已列)。

## 低分项(已滤,共 4 条,<80)
① 注释沿用「deploy 17:50」未标注周日 22:30 例外(sunday-recheck 实测 Sun 22:30)——措辞沿旧,结构性行为与时点无关;② 「约 27KB/天」vs 实测锚点 22.9KB(@7 趟)轻微高估(带内,真实长行可解释);③ test docstring 行号引用「原 L335/+9」为信息性非断言;④ sunday-recheck 文档附录「补录」段落风格性。另:全量 6733 例未独立重跑(定向 69 文件全绿已覆盖全部相关形状守卫)。

DONE
