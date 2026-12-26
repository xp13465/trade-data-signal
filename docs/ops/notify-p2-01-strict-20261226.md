# notify P2-01 元数据故障 strict 语义落地(#444,2026-12-26)

> 任务:#444(用户 2026-12-26 拍板「修」)。依据:`docs/ops/stale-branches-review-20261226.md`(第 7 支 `feat/notify-p2-fixes-20261105` 评估实证) + 本次实测基线。
> 工作分支:`feat/notify-p2-strict-20261226`,base = `origin/main a91435d70`。
> 旧分支 `feat/notify-p2-fixes-20261105`:**superseded**(语义已被本分支按当前代码重放落地,原分支不删,待合并后清理)。

## 一、问题真实(§5.9 三验 ①)

`scripts/notify.py` 的 `_chmod_like_target`(旧 `notify.py:784-793`)在 tmp+replace 原子写路径里负责「保持原文件权限」,但旧版把 `os.stat` / `os.chmod` 的 `OSError` **双双静默吞掉**(`except OSError: return` / `pass`),随后调用方**仍执行 tmp.replace**:

- 后果:原文件 mode 静默漂移(如 0600→0644),且旧 bytes 被新内容覆盖,用户/审计看不到任何错误。

基线实测(未修 notify.py,`pytest scripts/tests/` 两个移植测试文件):
**16 failed / 27 passed**。其中 16 个失败全部落在
`test_metadata_error_keeps_existing_bytes_and_mode[fault-mode-writer]`
(4 writer × 2 mode × 2 fault = 16),断言即「故障时旧 bytes+mode 必须保持」。
其余 27 项(正常保权/新建默认/摘要 fchmod strict/并发守恒/发送不阻塞)基线即绿。

## 二、根因定位(§5.9 三验 ②)

- 缺陷点:`scripts/notify.py` `_chmod_like_target` —— stat/chmod 的 `OSError` 吞错后 `replace` 照跑。
- 影响面:`_chmod_like_target` 的**全部 4 条调用路径**:`_write_result_file`、`_replace_latest`、`_write_state_obj`、`_save_warning_dedup_state`(digest state 已由 main 重构为独立 `_write_digest_delivery_state`,不走本函数)。

## 三、修复机制(§5.9 三验 ③)

单点改 `_chmod_like_target` 的 `strict` 语义(根因修,不逐 caller 打补丁):

- `FileNotFoundError`(目标不存在 = 合法「新文件创建」)→ 直接 `return`,保持各路径默认权限;
- 其余 `OSError`(stat 读权限失败 / chmod 写权限失败)→ **上抛**,由调用方既有 best-effort `except` 接管。

调用方接管后行为(**拒发布,不是全局 fail-fast**):

| 调用方 | 接管方式 | 效果 |
| --- | --- | --- |
| `_write_result_file` | `try/except Exception` → stderr | 跳过 replace,旧 bytes+mode 保持;发送不阻塞 |
| `_write_state_obj` | `try/except Exception` → stderr,返回 False | 同上 |
| `_save_warning_dedup_state` | `try/except Exception` → stderr,返回 False | 同上 |
| `_replace_latest` | 无外层 handler → 冒泡到 `_update_latest` 的调用方 `_mirror_latest_entry`/`_mirror_severe` 的 `try/except Exception` | 跳过 replace,旧 latest.md bytes+mode 保持;发送不阻塞 |

关键语义(对齐原始设计 `codex-notify-regressions-20261105.md`):**该次写入停止发布(拒发布),旧目标 bytes 与 mode 均保持;不要求通知主链整体失败**。故障通过调用方既有的 stderr 记录可见(不再静默),但**不新增外发告警、不 fail-fast 中断发送**。

摘要核心 `_atomic_write_digest` / `_write_digest_delivery_state` 本就独立走严格 fchmod(失败 `raise`),本次不动,避免把严格核心路径改松。

## 四、移植内容(按当前代码重放,非机械 cherry-pick)

- `scripts/notify.py`:
  - `_chmod_like_target`:strict 化(上文)。
  - `_replace_latest`:docstring 补充 strict 契约说明(无外层 handler,OSError 冒泡到 `_mirror_*` 兜)。
- `scripts/tests/test_codex_notify_closeout_regressions.py`(16 元数据故障 + 正常保权/新建默认 + 摘要 fchmod strict + 双进程并发守恒)。
- `scripts/tests/test_notify_p2_01_send_not_blocked.py`(发送不阻塞 2 用例)。

`digest_state` writer 组 **N/A**:main 已把 digest 写路径从 `_chmod_like_target` 重构到独立 `_write_digest_delivery_state`(硬编码 0600,不走本函数);与原分支旧版(WRITERS 含 digest_state、20 用例)相比,当前为 4 writer/16 用例,测试文件头已注明。

## 五、证据用例(§5.7,事先写定)

1. `test_metadata_error_keeps_existing_bytes_and_mode` 16/16 绿(stat/chmod × 0600/0640 × 4 writer)。
2. `test_notify_p2_01_send_not_blocked` 2/2 绿(发送主链不被 latest 写失败阻塞,零外发)。
3. 无新增静默吞点:全仓 `st_mode & 0o777*` 仅 notify.py 内部 4 处,3 处 mode 保持路径已全部 strict/独立严格。
4. 既有 notify 相关测试组(132 / notify_dedup / digest / feishu / overfit / 等 26 文件)零回归。
5. 全量 `pytest -q scripts/tests/` 零回归(L52)。

## 六、实测结果

- 基线(未修):16 failed / 27 passed。
- 修复后(两测试文件):**43 passed**。
- notify 相关测试组(26 文件):**275 passed**。
- 全量 `scripts/tests/`:**7328 passed, 7 skipped, 176 subtests passed, 0 failed**(1118.99s / 18m38s)。

## 七、同类错误面清单(§23.2)

- notify.py 内 stat/chmod「吞错后仍 replace」类:仅 `_chmod_like_target` 一处,已修。
- 其余 `except OSError` 复核:`_ops_write_state`(line 369)的开销失败由调用方**故意**捕获(注释:已验证的磁盘租约仍有效,不把回执写失败变成重复投递)——不同类(且其 mode 在 `os.open` 创建期设置,非写完 chmod);目录 fsync / tmp 清理的 `except OSError: pass` 属合法 best-effort。
- 全仓其它脚本无同类「stat+chmod 保持权限」模式(仅 notify.py 内部)。

## 八、四元组(§0 quickstart)

**不涉及**:本次为 notify.py 内部错误处理语义,不新增/改动任何调用 `notify.py` 发外发告警的脚本,不改默认 tier / dedup window / 聚合域 / 首报策略。
