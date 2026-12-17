# #395 实施报告:signal-backup2 小库月备窗口 90→30(2026-12-17)

## 0. 结论

用户 2026-12-17 拍板「缩短 month」(替代「去 weekly pf 副本」方案)。落地
`R2_BACKUP_MONTHLY_DAYS` 90→30(小库月备满窗 3 份→1 份),满窗稳态算式合计从
≈9.1-10.7GiB 收敛到 **≈7.1-8.6GiB,区间上端 8.64GiB ≤9GiB 确定性达标**。
分支 `feat/r2-monthly-shorten-20261217`,只 push feat,不碰 main。

## 1. 三验依据(§5.9)

1. **问题真实存在**:#393 收口时算式显性——满窗合计 ≈9.1-10.7GiB,90 天满窗
   (2027-03 起)超「≤9GiB」目标(pending-index #393 待拍板行,2026-12-17)。
2. **根因已定位**:超 9G 驱动=**小库 monthly 90 天窗**(满窗 3 份月备 ≈3375MiB);
   pf monthly 本就 30 天(1 份)。(`scripts/upload_r2.py:361` 常量,`_PUBLIC_FUND_RETENTION_DAYS` monthly 30)。
3. **修复机制可达**:窗口是唯一自由变量(其余层已各自收紧到拍板值),缩短 monthly
   窗口 ⇒ 下轮 `_prune_r2_backup` 自然删超窗月备 key ⇒ 满窗份数 3→1。

## 2. 满窗稳态账单(区间上端保守口径,§5.7 证据用例)

锚 = #393 F3 返修的 reviewer 2026-12-17 生产桶实测单份锚
(pf 日备 927.9MiB / pf 周备 920.4 / pf 月备 882.7 / 小库月备 ~57.6 / state 17.5):

| 层 | 满窗贡献(MiB) |
|---|---|
| backup/ | 2141-3069(小库 4 天 + pf 日备 1-2 份) |
| weekly/ | 2324(2 份) |
| monthly/ | 满窗 N 份 × ~1125(N = ceil(窗口天数/30),月备每月一份) |
| pre-upload/ | 1372-2058(2 天) |
| claude-backup | ~30 |
| state | 245(14 天 × 17.5) |
| **不含 monthly 上端合计** | **7726** |

候选账单(上端 = 7726 + N×1125;9GiB = 9216MiB):

| 候选窗口 | N | 满窗上端 | ≤9GiB? |
|---|---|---|---|
| 90(现状) | 3 | 11101 MiB ≈ 10.84GiB | ✗ |
| 60 | 2 | 9976 MiB ≈ 9.74GiB | ✗ |
| 45 | 2 | 9976 MiB ≈ 9.74GiB | ✗ |
| **30** | **1** | **8851 MiB ≈ 8.64GiB** | **✓** |

⇒ **30 天是满足 ≤9GiB 的最大窗口**(60/45 的上端 9.74GiB 仍超);下端
2141+2324+1372+30+245+1125 = 7237MiB ≈ 7.07GiB。账单由
`scripts/tests/test_395_r2_monthly_shorten.py` 机检锁死(候选 45/60/90 全超断言,防回宽)。

## 3. 改动清单

### scripts/upload_r2.py(单一事实源)
- `:363` `R2_BACKUP_MONTHLY_DAYS = 90` → `30`(注释带 #395 拍板来源)。
- 参数区注释稳态算式同批重写:monthly 项改为「N 份×~1125」+ 候选实测账单 +
  「30 是满足 ≤9GiB 的最大窗口」结论(#393 收口登记引用了该算式,已同批对齐)。
- 其余活口径描述同步:`_maybe_upload_monthly` docstring(小库 30 天)、
  `_prune_r2_backup` docstring(4/7/30)、`_PFDB_STAGING_KEY` 段追加 #395 行、
  `cmd_upload_db` docstring(30天/1月,#395 + 拍板史追加)、targets 内两处
  「小库默认 4/7/90」→ 4/7/30、调用点注释追加 #395。
- **历史拍板记录保留原文**(2026-12-07「14/28/365 → 4/7/90」等),只追加不改写。

### 守卫面测试(L59:全仓 grep 常量名/算式数字逐个对齐)
- `scripts/tests/test_395_r2_monthly_shorten.py`(新增,5 用例):①窗口值断言
  (30 + 全组 4/7/30 一致性)②满窗算式守卫(当前 ≤9GiB + 候选 45/60/90 全超锁死 +
  下端完整性)③monthly 层 30 天窗 prune 行为(超窗删/窗内留,now 注入冻结运行日 +
  隔天平移稳定)。
- `scripts/tests/test_r2_capacity_slim_20261207.py`:②段断言 4/7/90 → 4/7/30
  (含源码形状断言「调用接常量」不变)。
- `scripts/tests/test_393_r2_backup_retention.py`:常量断言 90 → 30。
- `scripts/tests/test_pfdb_r2_backup_20261025.py`:⑦b「与生产入口完全同参」由
  硬编码 `(4,7,90)` 改为**接常量**(R2_BACKUP_KEEP_DAYS 等)——口径变化自动跟;
  行为断言同步:40 天月备由「留(40<90)」变「删(40>30)」,deleted 5→6。
- `scripts/tests/test_253_disk_reclaim_20261028.py`:断言消息文案 4/7/90 → 4/7/30。

### 文档
- `docs/pending-features-index.md`:#393 待拍板行销账(已拍板 #395;并订正口径误差:
  超标驱动是小库 monthly 90 天窗,非「monthly pf 90 天」)+ 新增 section 二十七
  登记 #395(#394 由并行任务占用,编号唯一性过 `check_task_state.py` 机检 3 ok)。

## 4. 边界与行为影响(§23.7 变更授权 = 用户拍板)

- **下轮自然 prune 会删超窗月备 key**(月备每层滑出量级:稳态口径 0-3 个/天;
  **切换首轮(2026-12-18 起)一次性滑出 90 天窗内积压的旧月备 ≈8-12 个、跨月日
  单轮 4 个左右,仍远低于 monthly 层缺省 500 上限**,不触 `_prune_safety_check`
  中止);**不手动触发 prune**,交当晚既有 timer 自然轮。被删对象=超窗旧备份,
  正常轮换非事故(§25:保留仍在窗口内的最新一份,`_prune_layer` 守卫最新 key 的
  底线不因此改动)。
- pf monthly(30 天)不受影响;weekly/pre-upload/state/backup 各层参数零改动。
- `_maybe_upload_monthly` 上传逻辑零改动(仍每月首份);仅保留窗口变化。

## 5. 自验结果

- 相关面 5 文件:`test_395(新)+ test_393 + test_r2_capacity_slim + test_pfdb
  + test_253` 全绿(见 §6 复现段;首次合并跑 43 passed 含前三个文件,后续全量覆盖全部)。
- `scripts/check_task_state.py`:3 ok / 0 warn / 0 fail(改动前后各跑一次)。
- 全量 `pytest -q scripts/tests/`:(见 §6 原样末行)。

## 6. 复现段

```bash
# 常量与算式守卫(候选账单锁死)
/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q \
  scripts/tests/test_395_r2_monthly_shorten.py
# 全部相关守卫面
/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q \
  scripts/tests/test_395_r2_monthly_shorten.py \
  scripts/tests/test_393_r2_backup_retention.py \
  scripts/tests/test_r2_capacity_slim_20261207.py \
  scripts/tests/test_pfdb_r2_backup_20261025.py \
  scripts/tests/test_253_disk_reclaim_20261028.py
# 全量(L52)
/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/
```

全量原样末行(2026-12-17 本机跑,落 `/tmp/pytest-full-395.log`):

```
6847 passed, 7 skipped, 1 warning, 176 subtests passed in 987.16s (0:16:27)
```

0 failed(基线 #393 收口时 6841 passed + 本次新增 test_395 5 用例 + 既有用例计数变化,与改动面吻合)。

## 7. 上线路径(主控)

reviewer 审查 → main-merge(`scripts/main-merge.sh feat/r2-monthly-shorten-20261217`)
→ 云上 git pull 装机(第二轮,prune 随既有 timer 同轮)→ 次日观察:
超窗月备 key(2026-10-18 前的 monthly 小库 key)被自然轮删、桶容量回落至 ≤9GiB 满窗。

## 8. 返修段(P1:docs 活文档现值口径漏同步;2026-12-17)

**复盘(声称与实际不符)**:首单实施报告 §3 写「守卫面测试(L59:全仓 grep 常量名/
算式数字逐个对齐)」——实际 grep 只扫了 `scripts/`(常量名+算式数字),**没有扫
docs/ 活文档的「90 天」中文口径描述**,声称「全仓」与实际扫描面不符。根因:grep
模式锚定在代码标识符(R2_BACKUP_MONTHLY_DAYS/算式数字),漏了中文数字口径
(「月备 90 天」「小库 4/7/90」)在 docs 散文中的存在;§23.3 举一反三的「相关
展示位清单」应把活文档(灾备手册/部署手册/速查)列为一等公民。backup-restore.md
是灾备恢复手册,误导后果最实(reviewer 提示),首单却零覆盖。

**8 处返修单逐处处置表**:

| 处 | 文件:行 | 判定 | 处置 |
|---|---|---|---|
| 1 | docs/backup-restore.md:22 | 现值口径(三层保留描述+拍板链) | 改:月 90 天→30 天,拍板链追加「2026-12-17 #395 小库月备再 90→30 至现值」+ 报告链接 |
| 2 | docs/backup-restore.md:47 | 现值口径(三层备份说明表) | 改:90 天(小库)→30 天(注明 #395 由 90 缩短) |
| 3 | docs/backup-restore.md:72 | 现值口径(standby 双层表) | 改:小库 4/7/90→4/7/30(注明 #395) |
| 4 | docs/backup-restore.md:90 | 现值口径(sim_trade 账本备份) | 改:monthly/ 90 天→30 天(注明 #395) |
| 5 | docs/r2-deployment.md:50 | 现值口径(存储矩阵表) | 改:monthly/小库 90 天→30 天,历史段补 #395 |
| 6 | docs/r2-deployment.md:123 | **混合行**:「CF Dashboard 侧 lifecycle 规则」=用户配置的历史事实(未动,**不改**);「代码侧 4/7/90」=现值 | Dashboard 子句保留原文;代码侧子句追加「小库月备代码侧 2026-12-17 #395 再由 90 缩短为 30 天(现 4/7/30)」 |
| 7 | docs/r2-deployment.md:260 | 现值口径(upload-db 命令表) | 改:追加「2026-12-17 #395 小库月备再 90→30,现 4/7/30 天」(2026-12-07 拍板史保留) |
| 8 | docs/agent-quickstart.md:298 | 现值口径(速查) | 改:monthly/90 天→30 天(注明 #395) |

**复扫挖出的额外漏网(第 9-10 处,返修单 8 处之外,举一反三)**:
- docs/site-deployment.md:423:现值口径「月:小库 90 天」→ 改 30 天+拍板链补 #395
  (首单与返修单均未列,全仓中文口径复扫挖出)。
- scripts/upload_r2.py:6137(cmd_upload_db docstring):现值口径「monthly/90」→
  改 30(首单改了同 docstring 的另两处,漏了这段;纯注释行,零逻辑影响,已过
  py_compile+全量)。

**改后全仓复扫结果**(grep 「4/7/90|monthly/90|月备 90|小库 90」等中文+英文
模式,排除 archive/、docs/ops/、TASKS/NOTES/pending-index 等历史登记处):
剩余 3 处均为**历史拍板记录保留**(每处紧邻行均有「#395 90→30」追加行构成完整
拍板链,§6 历史不追改):scripts/upload_r2.py:5632(2026-12-07 拍板史,5635 行有
#395 追加)、:6221(同,6222 行有追加)、scripts/tests/test_r2_capacity_slim_
20261207.py:11(docstring ② 段 2026-12-07 拍板史,同文件 ①/82 行已注明 #395
新值 4/7/30)。无自相矛盾残留(backup-restore.md 每处改完已 grep 上下文确认)。

**P2 记录在案**:§4 prune 量级段已补「切换首轮(2026-12-18 起)一次性滑出
90 天窗内积压旧月备 ≈8-12 个、跨月日单轮 4 个左右,仍远低于 500 上限」
(原「0-3 个/天」为稳态口径,已在该段标注口径区分)。

**验证**:改动了 scripts/upload_r2.py 一行注释(超出「纯文档」范围,按 L52 纪律
补跑全量 `pytest -q scripts/tests/` 原样末行(2026-12-17,落 /tmp/pytest-full-395-r2.log):

```
6847 passed, 7 skipped, 176 subtests passed in 985.71s (0:16:25)
```

0 failed,与首单全量计数一致(6137 为纯注释行,零逻辑影响)。

**git**:返修 commit 落原分支 feat/r2-monthly-shorten-20261217(§0.2 分支延续,
未新开分支)。
