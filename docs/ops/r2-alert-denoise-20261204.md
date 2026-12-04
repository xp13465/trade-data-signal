# R2 通道级告警降噪试点(2026-12-04)

## 一句话

通道级上传失败**不再在对账之前就发 critical**;先落结构化记录,由包装层在轻量对账(verify-channels)之后统一判定——对账通过只留结构化日志,对账失败发**一条聚合 critical**(带任务/通道/失败文件数/对账缺口数/补传状态)。独立运行 `upload_r2.py` 默认行为不变(仍即时 critical)。

## 背景(实测依据)

- 2026-12-03 17:06 那轮 `all-data 22/33` 通道级发 critical;同轮日志里包装层明确写「轻量对账通过(数据完整, 疑似看门狗超时噪音, 不告警)」,verify-r2 后续补传 236 个对象——用户看到的 critical 是噪音。
- 根因位置:`scripts/upload_r2.py` 的 `_notify_channel_upload_fail`(本次改动前 L3559 起)一旦 `ok != total` 就 severe 告警,而 `scripts/r2_upload_async.sh` 的 `finalize_verify` 要到收尾才对 `R2_FAIL` 跑 verify-channels 轻量对账。**告警比判定早**,降噪逻辑被绕过。
- 近 7 天 R2 家族 20/49 条 critical,多数下一轮/verify 自愈;但真缺口也必须保留判别力(memory `alert-denoise-keep-fault-discriminator`)。

## 目标行为(本次落地)

| 场景 | 行为 |
|---|---|
| 包装层运行(默认) | 通道失败只追加 JSON 记录;**不发**通道级 critical |
| 对账通过 / 补传后完整 | 主日志写一行 `R2_CHANNEL_FAIL_DEFERRED_RESOLVED: verify=pass ...`(任务/通道/数字/结论全在),**不发** critical |
| 对账仍失败 | 发**一条**聚合 critical:`[告警] R2上传失败`(正文含任务、逐通道失败数(成功数单列)、对账缺口 `bad=N`、补传状态、无记录通道、verify 详情、日志路径),dedup key 沿用 `deploy_r2_upload_fail`;被 dedup 抑制时留 `R2_CHANNEL_FAIL_DEDUP_SUPPRESSED` 日志 |
| 异常退出(SIGTERM/脚本错误,未走收尾) | EXIT trap 补发**一条**同样的聚合 critical(正文标「异常退出兜底」);SIGKILL 无法捕获,见残余窗口说明 |
| 独立运行 `upload_r2.py upload-xxx`(无包装层) | **逐字保持改动前**:通道级 severe 即时告警(防漏报) |
| 同一轮多通道失败 | 聚合一条,不按通道刷屏;重复轮次沿用现有 6h dedup;恢复走既有 `--recover-key` 发一次 `[恢复]` |

## 实现与状态传递(最小可靠方案)

选 **环境变量 + JSONL 临时文件**,不用退出码/全局文件约定:

1. 包装层 `scripts/r2_upload_async.sh` 在通道开跑前建 `mktemp` 记录文件并导出
   `R2_DEFER_CHANNEL_ALERT=1` + `R2_CHANNEL_FAIL_RECORD=<path>`(子进程 `env` 调用自动继承;
   `run_r2_upload` 的 `env VAR=...` 不会清空父环境)。文件由本实例自建,EXIT trap 时删除
   (外部传入的 `R2_CHANNEL_FAIL_RECORD` 不动)。
2. `scripts/upload_r2.py::_notify_channel_upload_fail` 入口先看开关:开关开且记录可写 ⇒ 只追加一行
   JSON(ts/channel/cmd/prefix/ok/total/failed/files/impact)并 stderr 打 `R2_CHANNEL_FAIL_DEFERRED`,
   直接 return。**记录写失败 ⇒ 落回即时 critical**(不静默)。
3. `finalize_verify` 跑完 verify-channels 后:
   - rc=0 → 调 `channel-fail-report <record>` 生成文本摘要,写结构化日志(不发告警);随后**清空记录**
     (`R2_CHANNEL_FAIL_RECORD_CLEARED`),让 catch-up 轮只累计新失败;
   - rc≠0 → 调 `channel-fail-report <record> --format html --expect $R2_FAIL` 生成聚合正文,
     一条 `notify.py --severe --dedup-key deploy_r2_upload_fail --dedup-window 21600 --result-file ...`;
     若 `--result-file` 的 `status=suppressed`(6h 窗内已被上一条同键聚合告警覆盖),补一行
     `R2_CHANNEL_FAIL_DEDUP_SUPPRESSED: ... 通道/失败数/bad=` 结构化日志(降噪优先但不完全无痕)。
     **已知限制(本轮接受)**:dedup 窗内新出现的通道失败不会额外通知,只留上面这行日志;状态以窗口内首条告警为准。
4. `channel-fail-report` 同通道多行(同轮重试)取最后一次并标尝试次数;`--expect` 点名
   「有失败但无记录」的通道,防它们在聚合正文里消失:`verify-r2` 单独一行说明(该命令本身不做通道级记录,
   不是进程被 kill);其余(`upload-feed`/被 kill/前置退出)归「无本轮通道失败记录」。
   `upload-feed`(实调 `upload-data-files`)映射到记录里的 `data-files` 通道名。
   **失败数口径**:优先记录 `failed` 字段、缺失退文件清单长度;成功数单列 `(成功 ok/total)`,头部与明细同向。
5. **异常退出兜底(F3)**:EXIT trap 检查 `R2_FINALIZE_DONE`——未走 finalize 且记录非空 ⇒ 补发**一条**
   聚合 critical(同 `deploy_r2_upload_fail` 键/21600),正文标「异常退出兜底」,然后才删记录。
   **残余窗口**:`SIGKILL` / 整机断电无法执行 trap,该窗口内记录随进程消失、不会补告警(记录在 `/tmp`,
   不落盘持久化;正常 SIGTERM/脚本错误已覆盖)。
5. 未改任何上传/补传/数据逻辑;verify-channels 通过判据未改,只在失败行加 `bad=<n>` 计数供正文引用。

改动点(文件:行号,以本次提交为准):
- `scripts/upload_r2.py`:`_R2_DEFER_CHANNEL_ALERT_ENV`/`_R2_CHANNEL_FAIL_RECORD_ENV` +
  `_channel_fail_defer_enabled`/`_record_channel_fail`;`_notify_channel_upload_fail` 入口延后分支;
  `cmd_channel_fail_report`;`cmd_verify_channels` 的 `LIGHT_CHECK_FAILED: bad=N`;`__main__` 新子命令。
- `scripts/r2_upload_async.sh`:文件头 EXIT trap 清理;`R2_FAIL` 初始化后的延后开关段;
  `finalize_verify` 两分支(结构化日志 / 聚合 critical)。

## 告警四元组声明(#264 包3 件F,改告警必须声明)

- **默认 tier**:critical(仅「对账未通过」时);对账通过 = 不告警,只结构化日志。
- **dedup window**:21600s(沿用 `deploy_r2_upload_fail`,未改)。
- **聚合域**:一次 `r2_upload_async.sh` 的 `finalize_verify` 调用(初次 + 并发补跑各一次;第二次被 6h dedup 抑制)。
- **首报策略**:对账失败立即发一条聚合 critical;无「首报延迟/静默累积」。

## 开关与回滚

- `R2_DEFER_CHANNEL_ALERT=0`(环境变量)→ 包装层不设延后,通道级即时 critical 恢复(收尾聚合仍在,
  短时双告警属预期)。这是**唯一回滚开关**,不用回滚代码。
- 记录文件不可建(`mktemp` 失败)→ 自动退回即时 critical,不设置开关。
- 独立手跑 `python scripts/upload_r2.py upload-xxx` 永远走即时 critical,不受包装层开关影响。

## 观察项(上线后回核)

1. 云上 `data/logs/r2_upload_async_*.log` grep `R2_CHANNEL_FAIL_DEFERRED_RESOLVED` 应每有通道失败+对账通过时出现一次,且 `通道失败记录` 行含通道/计数。
2. 用户收到的 R2 critical 应只剩「对账未通过」类;正文必须能读出任务名/通道/失败数/`bad=`。
3. 真缺口验证:人为构造缺口(另派测试,不在本试点内)时聚合 critical 必发且带 `deploy_r2_upload_fail` 去重键。
4. 一周后统计 R2 家族 critical 条数 vs 改前 7 天 20 条基线(依据 `docs/ops/alert-noise-rca*` 同口径)。

## 验收判据(本批)

- `scripts/tests/test_r2_alert_denoise_20261204.py` 18 用例全绿(覆盖 ①~⑤ + 回退路径 + 报告聚合/转义/失败数口径 + 记录清空 + dedup 抑制留痕 + EXIT trap 三态)。
- 回归:`test_212_upload_onfail_loud_pytest.py`、`test_codex_r2_pending_handoff_20261106.py`、`test_193_r2_channel_coverage_pytest.py` 等既有 R2 测试全绿。
- 变异验证:把延后开关关掉(`R2_DEFER_CHANNEL_ALERT` 不生效)时,用例 ① 必红(证明测试有判别力)。

## 边界维度清单(tester skill §5.3.1 七轴)

| 维度 | 测/不测 | 理由 / 来源 |
|---|---|---|
| 输入域 | 测 | 单通道/多通道失败、`failed_rels` 为空、文件名含 `<`/`&`(HTML 转义)、同通道多次尝试 —— 用例 P1/P4/P4b/S2/S4 |
| 状态组合 | 测 | 延后开/关、记录可写/不可写/路径缺失、对账 rc 0/1、无记录通道(`upload-feed`/`verify-r2`/kill) —— P1/P2/P2b/P3/S1/S2 |
| 时序 | 测(部分) | 通道失败→落记录→收尾对账判定的顺序由 shell 用例按真实 `finalize_verify` 函数体执行验证;「初次 + 并发补跑两次 finalize」只做 dedup 键断言(第二次被 6h 去重,未实跑两轮) |
| 上下游依赖 | 测 | 依赖 verify-channels 的 rc 与 `bad=` 新计数:Python 用例断言输出、shell 用例桩返回 rc;notify 调用次数/参数逐条断言 |
| 极端值 | 部分 | 大量失败文件(摘要截断 8 条 + 总数)、多次尝试已覆盖;超长通道列表未单独压测(现有 dedup/body 长度限制沿用 notify) |
| 回退路径 | 测 | `R2_DEFER_CHANNEL_ALERT=0` 由「独立默认 critical」用例覆盖同一代码路径(子进程无开关);记录不可写退回即时告警由 P2/P2b 覆盖;EXIT trap 三态(正常/异常有记录/异常空记录)由 S7/S8/S9 覆盖;SIGKILL 残余显式声明不测(无法捕获) |
| 并发与重入 | 不测 | 两个 `r2_upload_async` 实例并发由既有 `/tmp/trade_r2_upload_async.lock` 串行化(本改动未触碰);同一实例内并发写记录文件:通道串行执行,无并发写 |

## 复现命令

```bash
/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/test_r2_alert_denoise_20261204.py
/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/test_212_upload_onfail_loud_pytest.py scripts/tests/test_codex_r2_pending_handoff_20261106.py
bash -n scripts/r2_upload_async.sh
```

手工验报告命令(零外发/零 R2 接触/不进上传锁排队;已登记为只读命令,不需要 REPO):

```bash
printf '%s\n' '{"channel":"lab","cmd":"upload-lab","prefix":"lab","ok":1,"total":3,"files":["a.json","b.json"]}' > /tmp/r2rec.jsonl
.venv/bin/python scripts/upload_r2.py channel-fail-report /tmp/r2rec.jsonl --expect upload-lab upload-feed
```