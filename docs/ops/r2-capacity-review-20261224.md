# R2 容量评估(2026-12-24,只读调研;零删零写)

> **任务来源**:`docs/ops/health-audit-20261223-deep.md` D 域 WARN —「新账号单桶 signal-backup2:**8.13GB / 10GB,余 1.87GB**(12-21 6.00GB → 12-22 7.52GB → 12-23 8.13GB,日增 0.61~1.52GB)」+ 同日待办第 3 条「若按此速度,约 2~3 天见底(粗算,未评估)」。
> **测量时点**:2026-12-24 10:14~10:31 CST(本机 LIST;R2 是全局对象存储,本机与云上同源同结果)。
> **硬红线**:全程只读(LIST / GetBucketLifecycleConfiguration / ListMultipartUploads);零 PUT/DELETE/COPY,零改桶、零改凭据、零改生产数据。
> **一句话结论**:8.13GB 不是"失控增长",而是**设计稳态**(15 天守门序列峰值 8.38→8.48→8.21,无上行趋势);体检报告「2~3 天见底」是**把周周期锯齿当成日增率**的误读(§2.2 证伪)。但**设计目标本身有问题**:目标「满窗稳态 ≤9GiB(=9.66GB)」离免费线 10GB 只留 0.34GB,且 #393 稳态算式**漏了 protected-versions(1.15GiB)与 large-json(0.44GiB)两个前缀**,真实上界 ≈10.2GiB(11.0GB),本身就能越过免费线。建议按 §5 方案 D:先做零数据损失的小步收紧(−0.78GB)+ 修正计量口径 + lifecycle 兜底,月度复核后再决定是否动第二级杠杆。

---

## 0. 方法与边界(每条数字可复核)

| 动作 | 命令/工具 | 性质 |
|---|---|---|
| 三桶总量+前缀聚合 | `.venv/bin/python scripts/r2_capacity_measure.py <bucket> /tmp/r2cap_20261224/<bucket>.json`(复用 `upload_r2.s3_request`;仅 `GET ?list-type=2`) | 只读 |
| 全对象明细(按天聚合) | `.venv/bin/python scripts/r2_list_prefix.py signal-backup2 "" /tmp/r2cap_20261224/all.json` | 只读 |
| 前缀明细 | 同上,prefix = `protected-versions/`、`large-json/`、`pre-upload/`、`db-archive/` | 只读 |
| lifecycle 现状 | `s3_request("GET","",query="lifecycle",bucket=<bucket>)` | 只读 |
| 未完成分片上传 | `s3_request("GET","",query="uploads",bucket=<bucket>)` | 只读 |
| 云上守门历史 | `ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'cat /home/ubuntu/code/trade-data/data/logs/r2_capacity_guard_202612.json'` | 只读 |
| DB gz 体积随时间 | 云上 `data/logs/backup_db_*.log` grep `public_fund.db (` | 只读 |
| 云上磁盘(staticdata) | `du -sh /home/ubuntu/code/*`、`find /home/ubuntu -xdev -type f -size +1G` | 只读 |

**已知限制(诚实标注)**:
1. `GetBucketLifecycleConfiguration` 三桶均返回 **403 AccessDenied**(S3 token 无该权限)→ lifecycle 只能引用文档登记值,不能实测(§1.4)。
2. `ListBuckets` 受桶级权限限制:老账号只回 `['signal-data']`、新账号 404 → **无法证明账号内没有其他桶**;本报告按现有三桶口径(guard 同口径)。
3. 守门每天只测 **08:07 一个时点**(盘后 prune 之后),不代表日内峰值;日内峰值需加测(§5-D2)。
4. 15 天守门只有桶级总量,没有前缀级历史 → 逐日增减只能部分归因,§2.2 已标出未验证项。

---

## 1. 现状盘点(2026-12-24 10:14~10:31 实测)

### 1.1 账号 × 桶总表(R2 免费额度按**账号**计,10GB/账号;两个账号合计免费 20GB)

| 账号 | 桶 | 对象数 | 体积(十进制 GB) | 体积(GiB) | 配额 | 余量 | 占比 |
|---|---|---|---|---|---|---|---|
| **新账号** `2455352499…` | signal-backup2(唯一桶) | **41,292** | **8.223** (8,223,466,674 B) | 7.659 | 10 GB | **1.777 GB** | 新账号 82.2% |
| 老账号 `9be954e8…` | signal-backup(legacy,只读不搬) | 31,688 | 3.899 (3,899,125,765 B) | 3.631 | 10 GB(两桶合计) | 4.492 GB | 39.0% |
| 老账号 | signal-data(公开静态资源) | 5,299 | 1.608 (1,608,437,164 B) | 1.498 | 同上 | | 16.1% |
| **合计** | 3 桶 | 78,279 | **13.731 GB** | 12.79 | 20 GB | 6.269 GB | 68.7% |

核查:
- 未完成分片上传:**三桶均 0 个**(`ListMultipartUploads` 200/uploads=0)→ 无隐形占用。
- `backup_db/` staging 残留:新桶对象表中 0 个 → 12-07 起的 staging 成功即删机制在生效。
- claude-backup 30 个(11-24~12-23,每天 1 个 1.0MiB)→ 由 lifecycle 30 天封顶,量级 0.032GB,无碍。

### 1.2 新账号 signal-backup2 按前缀(体积降序,占比 = 占 8.223GB)

| 前缀 | 对象数 | 体积 | 占比 | mtime 范围(UTC) | 内容/保留期(代码口径) |
|---|---|---|---|---|---|
| `backup/` | 27 | **2.171 GB** | 26.4% | 12-14 ~ 12-23 | 小库日备 **4 天**(sentiment 58.2/etf 72.1/stock_daily ~103/sim ~0 MB ×4=0.978GB)+ public_fund 日备 **1 天**(949.6MiB=0.996GB)+ state 集合 10 份(188.0MiB=0.197GB) |
| `pre-upload/` | **8,825** | **1.931 GB** | 23.5% | 12-22 ~ 12-24 | 覆盖前备份;保留 **2 天**(cutoff=今天−2,实际保留 **3 个日期**:12-22 722.9MB/4,142;12-23 721.0MB/3,919;12-24 486.7MB/764 截至 10:09) |
| `weekly/` | 5 | **1.232 GB** | 15.0% | 12-21 | 周备 **1 套**(pf 942.3MiB=0.988GB + 小库 4 个 232.5MiB=0.244GB;合计 1,174.8MiB=1.232GB);保留 7 天 |
| `protected-versions/` | 565 | **1.232 GB** | 15.0% | 11-11 ~ 12-23 | r2_safe_write 覆盖前旧版;nav_bucket **latest 571.8MiB(256 键)+ 窗口内旧版 503.0MiB(226 个,12-23 09~10Z 写入,今日 18:00 CST 后出窗将被 prune)**;overfit 两键 99.7MiB(83 个,含 journal 引用) |
| `monthly/` | 5 | **1.155 GB** | 14.0% | 12-01 ~ 12-03 | 月备 **1 套**(pf 882.7MiB=0.926GB + 小库 228.9MB);#395 起小库月备保留 30 天 |
| `large-json/` | **31,801** | **0.472 GB** | 5.7% | 10-05 ~ 12-23 | staticdata 大 JSON **唯一当前副本**(flat,不滚动删);31,673 个是 10-05 回填键,最近 30 天新写/覆盖 4,477 个 |
| `claude-backup/` | 30 | 0.032 GB | 0.4% | 11-24 ~ 12-23 | 每天 1 个 1.0MiB;代码不 prune,按文档登记的 lifecycle 30 天封顶(当前恰好 30 个/30 天,未见增长) |
| `protected-pairs/`/`git-branch-bundles/`/`standby/` | 34 | ~0.0001 GB | ~0% | — | 可忽略 |

`backup/` 明细复核(27 个对象逐条):`sentiment_2026122{0,1,2,3}` 4×58.1-58.2MiB + `etf_national_team_2026122{0,1,2,3}` 4×72.1-72.3MiB + `stock_daily_2026122{0,1,2,3}` 4×101.7-104.0MiB + `public_fund_20261223` 949.6MiB + `state_2026121{4..9}`/`2026122{0..3}` 10×15.9-21.3MiB = **2,070.0 MiB = 2.171GB**(与聚合逐位一致)。

### 1.3 老账号两桶按前缀(体积降序)

`signal-backup`(3.899GB):
| 前缀 | 对象数 | 体积 | 占比 | 说明 |
|---|---|---|---|---|
| `mac-backups/` | 1 | 2.178 GB | 58.4% | `mac-backups-2026-10-01.tar.zst`(2026-10-04 上传;本机原件已按 10-07 批2 删除后核验 86/86,**目前是唯一副本**) |
| `db-archive/` | 4 | 0.852 GB | 21.9% | `v1/old-db-20261125/`:public_fund.db.zst 696.6MB + etf 62.8 + sentiment 53.3 + misc 0MB(2026-12-09 上传) |
| `large-json/` | 31,673 | 0.454 GB | 11.7% | 10-05 前 legacy 快照(§3-O2:与**新桶同键覆盖关系**已实测) |
| `monthly/` | 8 | 0.303 GB | 7.8% | 2026-07-21 ~ 10-01 老月备;无代码 prune(只在新桶跑),等 lifecycle 365 天 |
| `decommissioned/` | 2 | 0.011 GB | 0.3% | 退役归档,刻意保留 |

`signal-data`(1.608GB,线上公开分发,不是备份):`nav_bucket/` 0.600GB(256)+ `data/` 0.418GB(470)+ `offshore_fund/` 0.156GB(7)+ `industry/` 0.131GB(134)+ `etf/` 0.110GB(1,780)+ `index/` 0.070GB(173)+ 其余 <0.05GB。**这些是用户可见数据,不可清。**

### 1.4 lifecycle 规则现状(实测 403,只能引用文档登记值)

- 实测:`GET ?lifecycle` 在 signal-backup2 / signal-backup / signal-data **三桶全部 403 AccessDenied**(S3 token 无 `GetBucketLifecycleConfiguration` 权限)→ **无法实测规则内容**(`docs/backup-restore.md:23` 也记录了同一个 403)。
- 文档登记(10-05 用户 CF Dashboard 配置,#179):两桶各 5 条 —`pre-upload/` 7 天 / `weekly/` 28 / `monthly/` 365 / `claude-backup/` 30 / `backup/` 14;不配 `large-json/`(会误删唯一副本)、`decommissioned/`、`mac-backups/`(`docs/r2-deployment.md:123-124`、`scripts/upload_r2.py:340-341`)。
- #386 登记(2026-12-07):新桶另配 **nav 1 天 / pre-upload 2 天**(`docs/pending-features-index.md` #386 行)。
- **关键事实:代码 prune 比 lifecycle 更紧**(代码:小库日备 4 / pf 日备 1 / weekly 7 / monthly 30 / state 14 / pre-upload 2 / nav 1 / overfit 1),所以**实际生效的是代码**;lifecycle 只是"代码停跑后"的兜底,而它的窗口仍停在 7/14/28/365,兜不住 10GB(见 §4-C 推算)。

---

## 2. 增长趋势

### 2.1 15 天守门序列(每日 08:07 CST,盘后 prune 之后;单位十进制 GB)

| 日期 | 新账号 GB | 环比 | 日期 | 新账号 GB | 环比 |
|---|---|---|---|---|---|
| 12-10(10:57 dry) | 8.3800 | — | 12-18 | 8.1289 | −0.30 |
| 12-11 | 8.3503 | −0.03 | 12-19 | 8.1343 | +0.01 |
| 12-12 | 8.3157 | −0.03 | 12-20(日) | 6.6568 | **−1.48** |
| 12-13 | 7.2409 | −1.07 | 12-21(一) | 5.9986 | −0.66 |
| 12-14 | 6.2303 | −1.01 | 12-22 | 7.5201 | **+1.52** |
| 12-15 | 7.7703 | +1.54 | 12-23 | 8.1343 | +0.61 |
| 12-16 | **8.4832(最高)** | +0.71 | 12-24 | **8.2075** | +0.07 |
| 12-17 | 8.4332 | −0.05 | — | — | — |

统计:15 天 **min 5.9986 / max 8.4832 / 均值 7.7323 GB**;首日 8.3800 → 末日 8.2075,**净变化 −0.1725GB(下降)**。
- 稳定锯齿形:周日/周一低谷(6.0~6.7)= 周末 pre-upload 写入少 + weekly 换代前后;周二~周六回升到 8.1~8.5。
- 12-23 的 +0.61GB 已定位 = nav_bucket 全量重写,protected-versions 写入 1,101.1MiB、同轮 prune 删除 598.3MB(日志 `[protected-nav-prune] APPLY: 列举 722 个,将删 256 个/598,323,214 B`),净 +0.5GB 级;这是**偶发事件**(12-14/15 每天只有 20.4MiB),不是日增基线。

### 2.2 证伪体检「2~3 天见底」

- 体检只取 **12-21→12-23 三个连续上升日**(6.00→7.52→8.13),把 12-22 的 +1.52 当成日增率。该 +1.52 的主体是 **12-21(周一)21:00 新建 weekly 一套(1.232GB 级)+ 日备换代**,是一次周周期事件,不是可持续增长率(日志 `backup_db_20261221_2100.log` 有 `✓ 周备份副本 ... 本周首次` + `删除旧 weekly/*_20261214*`)。
- 若 +0.61~1.52GB/天 持续,到 12-24 应为 **8.13+0.6~1.5=8.7~9.6GB**;实测 8.2075GB。到 12-24 已过 8 天,**峰值从 12-16 的 8.4832 降到 8.2075(−0.28GB)**,不是上升。
- 未验证项:守门只存桶级总量,12-13/12-14(−1.07/−1.01)、12-20(−1.48)这几笔下降**无法逐前缀分解**(备选解释:周末 pre-upload 缩量 + 一次性 staging 清理),标"未验证",不影响峰值稳定结论(峰值本身有 15 天实测)。

### 2.3 每日写入量级(存活对象按 LastModified 聚合;单位 MiB)

| 日期 | 存活新增对象数 | 存活新增体积 | 头部前缀 |
|---|---|---|---|
| 12-20 | 6 | 252.2 | backup 251.1 |
| 12-21 | 15 | 1,428.3 | **weekly 1,174.8** + backup 252.4 |
| 12-22 | 4,260 | 954.3 | pre-upload 691.9 + backup 254.1 |
| 12-23 | 9,407 | 3,707.0 | backup 1,205.5 + **protected-versions 1,101.1** + pre-upload 1,097.3 + large-json 302.0 |
| 12-24(至 10:09) | 122 | 52.0 | pre-upload 52.0 |

⚠️ **口径限制**:pre-upload 只保留 3 个日期、backup 只保留 1~4 天,更早日期写过的对象已被 prune → 本表**只覆盖"现在还活着"的写入**,早期日期欠计;不能用它反推历史日增。

### 2.4 净增估算(分量外推;未直接实测)

| 分量 | 实测依据 | 对存量增速 |
|---|---|---|
| public_fund 日备 gz | 11-03 780MB → 11-25 856 → 12-15 923 → 12-23 949MB = **+3.4MB/天**;存量有日/周/月 **3 份** | ≈ **+0.30 GB/月** |
| 小库 DB(4 个) | stock_daily 101.7→104.0MB/4 天=+0.58MB/天;sentiment/etf 约 +0.08MB/天 → 合计 ~0.66MB/天;存量 4 日备+周+月 **6 份** | ≈ **+0.12 GB/月** |
| large-json | 10-05 回填 31,673 键/454.5MB → 现 31,801 键/471.5MB,80 天净 **+17.0MB** | ≈ **+0.006 GB/月** |
| protected-versions / pre-upload | pre-upload 10-05 实测 1.08GiB/天 → 现 0.72GB/天(**下降**);protected 随 nav 总量缓涨,无历史序列 | ≈ **+0~0.05 GB/月**(未实测) |
| **合计** | 分量外推 | **≈ +0.45 GB/月**(区间 0.3~0.5;与 15 天峰值实测 −0.17GB 相比属噪声级,**需再观察 30 天定论**) |

### 2.5 余量还能撑多久(两种口径,别混用)

| 口径 | 数字 | 结论 |
|---|---|---|
| **计费口径**(官方:GB-month = 月内每日峰值存储的平均;10GB 免费)| 15 天 08:07 均值 **7.73GB**;即使每天再加 ~0.7GB 日内峰值,日均峰值 ≈8.4GB | **当前 $0 账单**;R2 **无硬停**,超额只按量计费(§4-B) |
| **瞬时口径**(某个时点的桶体积)| 距 10GB **1.777GB**;距 warn 8.5GB **0.277GB**;距 crit 9.0GB 0.777GB | 按 +0.45GB/月 外推,**约 4 个月**到 10GB;**warn 下一次 nav 全量重写就可能触发** |
| **设计上界口径**(#393 算式 + 补齐漏项)| 见 §4 前言:真实上界 ≈**10.2GiB=11.0GB** | **设计本身就能越过免费线**,必须改 |

---

## 3. 可清对象评估(只评估,不执行;§25 前置条件单列)

### 3.1 新账号 signal-backup2

| # | 对象 | 体积 | 对象数 | 处置方式 | 清理风险 | 需 §25 先备后删? | 可逆性 |
|---|---|---|---|---|---|---|---|
| N1 | `pre-upload/` 保留 2→1 天 | **0.723 GB**(当前最老日期 12-22;重日 1.15GB) | 4,142 | 改常量 `_PREUPLOAD_RETENTION_DAYS` 2→1,下一轮增量上传自动 prune | **中**:覆盖前备份窗口 3 个日期→2 个日期;当晚/次日发现坏覆盖仍可恢复,隔日不可 | 否(它本身是备份层) | 高(改回常量即恢复) |
| N2 | `backup/state_*.tar.gz` 14→7 天 | **0.053~0.080 GB**(当前 10 份 188MiB;满窗 14 份 266MiB) | 3~6 | 改 `R2_STATE_CAPTURE_KEEP_DAYS` 14→7 | 低:状态集合,主恢复路径不依赖 | 否 | 高 |
| N3 | 小库日备 4→3 天 | **0.245 GB** | 4 | 改 `R2_BACKUP_KEEP_DAYS` 4→3 | 低-中:少 1 个日恢复点(仍有 3 日+周+月) | 否 | 高 |
| N4 | `weekly/public_fund` 副本 | **0.988 GB** | 1 | 跳过 pf 的周副本 | **中-高**:pf 只剩日 1 天 + 月 30 天,中间 7 天无恢复点 | 否(但需用户拍板) | 高 |
| N5 | `monthly/` 整层迁老桶 | **1.155 GB** | 5 | 跨账号**不能服务端 copy**,需客户端中转(下载→上传)+ prune 改造 | 中:动备份路径+恢复路径;`restore-r2-backup.sh` 已支持跨桶探测(默认新桶→老桶) | 需验证 | 中(迁回即可) |
| N6 | `large-json/` 迁老桶 | **0.472 GB** | 31,801 | 改上传目标桶;state 文件有 `bucket` 字段,换桶自动退化全量(#178 硬化) | 低:老桶已有 **31,673 个同键**(§3.2-O2 实测 old_only=0),只新建 128 键;恢复脚本跨桶可探 | 需验证 | 中 |
| N7 | `protected-versions/` 窗口内旧版 | 0.527 GB | 226 | **不是人工清理**:12-23 09~10Z 写入,超 24h 窗后下一轮 nav prune 自动删 | 无 | 不适用 | 自动 |
| N8 | `claude-backup/` 超 30 天 | 0.032 GB 总量 | 30 | 已由 lifecycle 30 天封顶 | 无 | 否 | — |

### 3.2 老账号(signal-backup + signal-data)

| # | 对象 | 体积 | 对象数 | 处置 | 风险 | 需 §25? |
|---|---|---|---|---|---|---|
| O1 | `db-archive/v1/old-db-20261125/` | **0.852 GB** | 4 | 手动删(需用户确认旧库归档无用) | 中:删后该时点旧库不可恢复;现役库+日/周/月备份仍在 | **是** |
| O2 | `large-json/`(老桶 legacy) | **0.433 GB** | 31,673 | 可删(升级关系已实测) | 低-中:**31,673 个键 100% 存在于新桶且全部更新**(old_only=0,common=31,673,new_only=128);删=丢 10-05 时点旧字节,当前副本仍在新桶 | **是**(新桶即更新副本,需确认口径) |
| O3 | `mac-backups/archive/mac-backups-2026-10-01.tar.zst` | 2.178 GB | 1 | **不建议删** | 删除=丢唯一 Mac 归档(本机原件已删) | 是+用户拍板 |
| O4 | `monthly/`(老桶 7-10 月) | 0.303 GB | 8 | 不删,等 lifecycle 365 天(2027) | — | — |
| O5 | `decommissioned/` | 0.011 GB | 2 | 保留 | — | — |

**O2 实测命令/结果**:新旧两桶 `large-json/` 键集对比 → `old=31673 new=31801 common=31673 old_only=0 new_only=128`;common 键中 31,673 个的 size/mtime **全部**不同(新桶全部更新)。

### 3.3 `staticdata 灾备旧镜像`(任务书点名项)——结论:已在磁盘侧删除,且不占 R2

- 原 8.3G 全量旧镜像 `~/code/trade-data-signal-staticdata-old-20260926` 已在 **2026-11-30 按 §25 备份验证后删除**(memory `staticdata-old-mirror-keep-decision` 2026-11-30 更新段)。
- 11-30 记录的 7.2G「staticdata-slim-20261130 归档」(2026-12-07 到期处理):云上实测 **不存在**(`ls -d /home/ubuntu/code/*slim*` 空;`find /home/ubuntu -xdev -type f -size +1G` 只剩 `public_fund.db` 与 trade-data-signal 的 git pack)。
- 现存 `du -sh /home/ubuntu/code/trade-data-signal-staticdata` = **4.4G**,是**当前在用**的 blobless 镜像 + 工作区,不是可清镜像。
- **关键口径**:以上都在**云上磁盘**(`/home` 59G 用 44G,余 13G),**不占 R2 容量** → 对本次 R2 问题**回收量为 0**。

---

## 4. 方案对比(≥3 个完整方案)

> **先立一个共用事实(后面所有方案的分母)**:#393 的稳态算式只算了 `backup/ + weekly/ + monthly/ + pre-upload/ + claude-backup + state`,**没算 `protected-versions/`(1.15GiB)与 `large-json/`(0.44GiB)**。把这两项补回去,按 #395 后现值(monthly 30 天 1 份):
> 低端 7.07GiB + 1.59GiB = **8.66GiB(9.30GB)**;高端 8.64GiB + 1.59GiB = **10.23GiB(10.99GB)**。
> (说明:实测当前 7.66GiB 低于上面的「低端 8.66GiB」,是因为当前 weekly 只有 1 套、backup 也处于下限;公式低端按「weekly 2 套」算,换代窗口内会到。)
> ⇒ **「满窗稳态 ≤9GiB」这个设计目标(9.66GB)只离 10GB 免费线 0.34GB,而且真实上界已超线**。这是"逼近上限"的根因,不是某天突然涨了。

### 方案 A — 清理旧数据(§25 先备后删)

- **做法**:O1 db-archive(0.852GB)+ O2 老桶 large-json 重复快照(0.433GB)+ N7 等自动回收。
- **回收量**:**1.285GB,全部落在老账号**;新账号 **0GB**。
- **成本**:0 元;人工 ~1 次备份验证 + 1 次删除。
- **风险**:O1 中(旧库归档);O2 低-中(丢 10-05 旧字节)。需 §25 备份+验证可恢复。
- **可逆性**:备份后在保留期内可逆。
- **结论**:**单独做 A 不解决新账号问题**(新账号一分不降);只适合当"为跨账号迁移腾余量"的前置。

### 方案 B — 升级容量 / 换套餐(实际上 R2 没有"套餐")

- **官方事实**(`developers.cloudflare.com/r2/pricing`,Last updated 2026-12-15):免费 = **10 GB-month 存储 + 1M Class A + 10M Class B**,**仅 Standard 存储类别适用**;存储按 **GB-month = 月内每日峰值存储的平均**;计费单位**向上取整**。**关于是否硬停**:官方定价页只写计费口径、未声明硬停;社区一致口径与已知行为是「继续服务、按量计费」(非官方原文,标为非实测)**。
- **单价**:Standard **$0.0185/GB-month**(2027-01-01 起的新订阅;老订阅 $0.015 保留到 2027-03-15);IA $0.01/GB-month + 取回 $0.01/GB。**IA 不享受免费额度**(10GB IA = $0.10/月),所以**不要为了省钱切 IA**。
- **成本实测/推算**:当前日均峰值 ~7.7~8.4GB < 10GB → **$0**;若涨到日均 12GB,计费 2GB-month → **$0.037/月**;涨到 15GB → $0.09/月。历史佐证:2026-09 账单 $4.50 是 **Class A 操作超 1M**(不是存储;存储行 4.76GB-month 收费 $0,见 `docs/ops/r2-billing-4usd50-followup-20261002.md`)。
- **风险**:违背用户 2026-12-10 拍板「不要超了免费额度」;有持续小额账单;不是容量治理。
- **可逆性**:随时可退回免费(删数据或降量)。
- **结论**:**只作为"实在不想动保留期"的兜底**,不是主推;成本数据摆在这里(几美分/月)。

### 方案 C — lifecycle 自动过期(只收紧兜底,不降当前用量)

- **做法**:把新桶 lifecycle 对齐到「代码保留期 + 1 天」:`backup/` 5 天、`weekly/` 8 天、`monthly/` 31 天、`claude-backup/` 31 天(pre-upload 2 / nav 1 已配)。
- **回收量**:当前 **0GB**(代码比 lifecycle 紧,实际生效取更短)。
- **作用**:防"prune 代码坏掉/停跑但上传继续"。按现登记值(7/14/28/365)推算,prune 停跑一周后 backup/ 可堆到 14×(0.95+0.23)=16.5GB、weekly 4 套 4.9GB、monthly 最多 13.8GB → **远超 10GB**;收紧到 5/8/31 后上界 ≈15GB(仍会超额计费,但不会无界)。**lifecycle 不能单独保证 ≤10GB**,只能把爆炸半径从"无界"压到"~15GB"。
- **成本**:0 元;需 CF Dashboard(API 403,当前 token 改不了)。
- **风险**:规则配错会删数据 → 必须按代码+1 天保守配,不动 `large-json/`/`decommissioned/`/`mac-backups/`。
- **可逆性**:改回即可。
- **结论**:**必做兜底,但单独不解决**。

### 方案 D — 混合(推荐):先零损失小步收紧 + 修计量口径 + 兜底;第二级触发式

- **D1 立即(零数据备份层损失)**:
  - `pre-upload` 2→1 天:**−0.723GB**(当前最老日期;重日 −1.15GB)
  - `state` 14→7 天:**−0.053~0.080GB**
  - 合计 **−0.776~0.803GB** → 新账号 **8.223 → 7.42~7.45GB**
- **D2 立即(计量口径修正,防再误判)**:
  - `r2_capacity_guard.py` 的月 JSON **加存 `prefixes` 前缀级字节**(measure 脚本本来就输出,只是 guard 没存)→ 以后每日增减可逐前缀归因;
  - 每天加测 **20:55**(prune 前)一次,或至少在 JSON 里同时存 08:07/20:55 两点 → 日内峰值可见(现在只测到盘后低点);
  - 报告/文档的稳态算式**补上 protected-versions + large-json**(§4 前言)。
- **D3 立即(兜底)**:lifecycle 按方案 C 收紧(面板操作)。
- **D4 触发式(数据零损失的第二级,30 天后复核再定)**:
  - 触发条件(实测):峰值序列 >8.5GB 连续 2 天,或 30 天净增 >0.4GB。
  - 首选 **N6 large-json 迁老桶(−0.472GB,零数据损失,脚本已有换桶全量机制)**;次选 **N3 小库日备 4→3(−0.245GB)**;再不够才 **N5 monthly 迁老桶(−1.155GB,跨账号中转,改动最大)**。
- **D5 老账号清理(A 的 O1+O2,1.285GB)**:只作为 D4/N5 的余量前置,不影响新账号。

**D 方案的回收量与余量**:−0.78GB → 新账号 **7.44GB**;10GB 余量 **1.777→2.56GB**;warn 8.5 余量 **0.277→1.06GB**;按 +0.3~0.5GB/月 → **5~8 个月**;若再执行 D4-N6 → 6.97GB,余量 3.03GB。

### 方案对比总表

| 方案 | 新账号回收量 | 老账号回收量 | 成本 | 风险 | 可逆性 | 能否单独达成"稳在 10GB 内" |
|---|---|---|---|---|---|---|
| A 清理旧数据 | 0 GB | 1.285 GB | 0 | 中 | 备份后高 | **否** |
| B 付费超额 | 0(不回收) | 0 | ~$0.04/月起 | 违背用户规则 | 高 | 是(靠钱,不靠治理) |
| C lifecycle 收紧 | 0 | 0 | 0 | 低(配错才高) | 高 | **否**(只防失控) |
| **D 混合(推荐)** | **−0.78GB(可到 −2.2GB)** | 1.285GB(可选) | 0 | 低-中 | 高 | **是(留 2.5GB 余量)** |

---

## 5. 推荐(D)的落地包:依据 / 实现预期 / 证据用例(§5.7 三件套)

### 5.1 可修正的依据(全部实测,被推翻即停)

1. 新账号 8,223,466,674 B / 41,292 对象(命令见 §0;逐桶逐前缀与 guard 12-24 08:07 的 8.2075GB 一致,偏差 <0.02GB)。
2. 15 天守门序列 min 5.9986 / max 8.4832 / 均值 7.7323 / 首末差 −0.1725GB(§2.1)。
3. pre-upload 3 个日期键值:12-22 722.9MB / 12-23 721.0MB / 12-24 486.7MB(§1.2);保留天数常量 `scripts/upload_r2.py:388`。
4. state 当前 10 份 188.0MiB(§1.2 明细);常量 `scripts/upload_r2.py:365`。
5. #393 稳态算式漏项:protected 1.15GiB + large-json 0.44GiB → 上界 10.23GiB(§4 前言)。
6. lifecycle 403 实测 + 文档登记值(§1.4)。

### 5.2 实现预期(可观测 X→Y)

| 指标 | 现在(实测) | 改完预期 | 观测点 |
|---|---|---|---|
| 新账号总量 | 8.223GB | **7.42~7.45GB**(−0.78GB,±0.03) | `r2_capacity_measure.py signal-backup2` |
| pre-upload 日期前缀数 | 3 个(12-22/23/24) | **2 个** | 同上 `pre_upload_days` 字段 |
| pre-upload 体积(08:07 时点) | 1.876GB(guard 12-24 08:07 推算:12-22 722.9 + 12-23 721.0 + 12-24 早段 432.2) | **1.15~1.25GB**(去掉最老的 12-22 日,只留 12-23 + 12-24 早段) | 同上 |
| state 份数 | 10 | **7** | `r2_list_prefix.py signal-backup2 backup/` |
| 最近 3 天 guard 新账号 GB | 8.2075 | **≤7.6** | 云上 `r2_capacity_guard_202612.json` |
| guard 月 JSON | 只有桶级 | **含 `prefixes` 前缀级** | 同日 JSON |

**方案失败判定**:改完 3 天内,新账号仍 >7.6GB,或 pre-upload 仍 3 个日期前缀,或单测不绿 ⇒ 判方案失败,停手回查(不许"完成度打折")。

### 5.3 证据用例(事先写定,可独立复现)

```bash
# E1 容量与前缀(预期 总量 ≤7.50e9 B;pre_upload_days 恰 2 个 key)
.venv/bin/python scripts/r2_capacity_measure.py signal-backup2 /tmp/r2cap_after.json
python3 -c 'import json;d=json.load(open("/tmp/r2cap_after.json"));print(d["total_bytes"]);print(sorted(d["pre_upload_days"]))'

# E2 守门序列(预期改完次日起 new.gb ≤7.6;且有 prefixes 字段)
#    云上: cat /home/ubuntu/code/trade-data/data/logs/r2_capacity_guard_202612.json

# E3 保留期/守卫单测(预期全绿,0 failed)
.venv/bin/python -m pytest -q scripts/tests/test_393_r2_backup_retention.py \
  scripts/tests/test_r2_capacity_slim_20261207.py \
  scripts/tests/test_preupload_accounting_20261110.py \
  scripts/tests/test_r2_capacity_guard.py

# E4 状态份数(预期 7)
.venv/bin/python scripts/r2_list_prefix.py signal-backup2 backup/ /tmp/bk.json
python3 -c 'import json;print(len([o for o in json.load(open("/tmp/bk.json")) if "/state_" in o["key"]]))'
```

### 5.4 改动登记点(§22 一致性:改常量必须同批改全)

`pre-upload 2→1`:
- `scripts/upload_r2.py:388`(`_PREUPLOAD_RETENTION_DAYS`)
- `scripts/tests/test_r2_capacity_slim_20261207.py:58`(断言 ==2)
- `scripts/check_preupload_backup.py:33-35 / 90-92`(docstring 与 TTL 说明;TTL 14 本身不用动)
- 活文档:`docs/backup-restore.md:22`(三层保留叙述)、`docs/r2-deployment.md:123`(新增一行注记)
- **历史报告/台账不追改**(§6④):`docs/ops/395-monthly-shorten-impl-20261217.md`、`pending-features-index.md` #386/#393 行保持原文,新文档记现值即可。

`state 14→7`:
- `scripts/upload_r2.py:365`(`R2_STATE_CAPTURE_KEEP_DAYS`)+ `:6395` docstring
- `scripts/tests/test_393_r2_backup_retention.py:91 / 296-311`

`guard 加前缀 + 20:55`:
- `scripts/r2_capacity_guard.py`(measure 已返回 prefixes,持久化即可)+ `scripts/tests/test_r2_capacity_guard.py`
- unit 时点改动走 `docs/deploy/systemd-units-20260912.md` §2.47 → `ops/r2-guard/install/` → 云上(L55 四副本纪律)

---

## 6. 查不到 / 未验证(不估算冒充实测)

1. **lifecycle 规则实际值**:三桶 `GET ?lifecycle` 均 **403**;只有文档登记值。要实测需 CF Dashboard 或更高权限 token。
2. **账号内是否还有其他桶**:`ListBuckets` 受桶级权限限制(老账号只回 signal-data、新账号 404),无法证明"只有这三个桶"。
3. **日内真实峰值**:守门只测 08:07;我们只能证明"08:07 序列最大值 8.4832",日内峰值未实测(靠 pre-upload 3 日期/日备上传先后推断,最高可能比 08:07 高 0.2~0.7GB,已标推断)。
4. **逐日增减的前缀归因**(12-13/14/20 的下降):guard 无前缀历史,未验证。
5. **30 天以上增速**:只有 15 天守门 + 分量外推(+0.3~0.5GB/月),没有跨月同相位实测;需 30 天后复核。
6. **CF 侧实际计费用量**:无 CF API token,未查 dashboard 的 GB-month 账单行;本报告的"$0"是按官方口径用 08:07 均值 7.73GB 推算,非账单实测。

---

## 7. 复现命令(逐条可跑)

```bash
# 1) 三桶容量+前缀(只读 LIST)
for b in signal-backup2 signal-backup signal-data; do
  .venv/bin/python scripts/r2_capacity_measure.py $b /tmp/r2cap_20261224/$b.json
done

# 2) 新桶全对象 + 关键前缀明细
.venv/bin/python scripts/r2_list_prefix.py signal-backup2 "" /tmp/r2cap_20261224/all.json
.venv/bin/python scripts/r2_list_prefix.py signal-backup2 protected-versions/ /tmp/r2cap_20261224/pv.json
.venv/bin/python scripts/r2_list_prefix.py signal-backup2 large-json/ /tmp/r2cap_20261224/lj.json
.venv/bin/python scripts/r2_list_prefix.py signal-backup2 pre-upload/ /tmp/r2cap_20261224/pre.json
.venv/bin/python scripts/r2_list_prefix.py signal-backup large-json/ /tmp/r2cap_20261224/old_lj.json
.venv/bin/python scripts/r2_list_prefix.py signal-backup db-archive/ /tmp/r2cap_20261224/dbarch.json

# 3) lifecycle / 未完成分片上传(只读 GET;lifecycle 预期 403)
.venv/bin/python - <<'EOF'
import os,sys; sys.path.insert(0,'scripts'); os.chdir('.')
for line in open('.env'):
    line=line.strip()
    if line and not line.startswith('#') and '=' in line:
        k,v=line.split('=',1); os.environ.setdefault(k,v)
import upload_r2 as u
for b in ("signal-backup2","signal-backup","signal-data"):
    st,_=u.s3_request("GET","",query="lifecycle",bucket=b,keep_alive=False)
    st2,d2=u.s3_request("GET","",query="uploads",bucket=b,keep_alive=False)
    print(b,"lifecycle=",st,"uploads=",st2)
EOF

# 4) 15 天守门序列(云上只读)
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
 'python3 -c "import json;d=json.load(open(\"/home/ubuntu/code/trade-data/data/logs/r2_capacity_guard_202612.json\"));print([(k,d[k][\"accounts\"][\"new\"][\"gb\"]) for k in sorted(d)])"'

# 5) DB gz 体积随时间(云上只读)
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
 'cd /home/ubuntu/code/trade-data/data/logs; for f in backup_db_20261*.log*; do echo -n "$f "; zgrep -h "public_fund.db (" $f 2>/dev/null | grep -o "[0-9]*MB -> [0-9]*MB" | tail -1; done'
```
