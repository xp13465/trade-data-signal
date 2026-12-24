# DB 备份与恢复手册（backup-restore.md）

sentiment.db / etf_national_team.db / stock_daily.db / sim_trade.db / public_fund.db 的备份机制 + 事故恢复流程。
三层备份 + 在线热备 + R2 异地 + 每日恢复演练，确保任意单点失效都能恢复。

> 本文档为 DB 灾备唯一权威文档（合并原 `docs/restore-db.md`，A7 2026-07-20 整理）。
> 相关脚本：`scripts/backup_db.sh`（备份）/ `scripts/upload_r2.py`（R2 上传下载）/ `scripts/verify_backup.sh`（恢复演练）。
> 备用机接管 / 云回滚 / 回切的分步手册（含当前能力实测与阻断清单）：[ops/standby-takeover-runbook.md](ops/standby-takeover-runbook.md)。

---

## 一、备份机制（每日自动，云上 21:00 起）

`scripts/backup_db.sh` 由云上独立 timer `trade-backup-db.timer`（`OnCalendar=*-*-* 21:00:00`，`Persistent=true`）每日拉起，**不再由 `update_all.sh` 串接**（2026-10-25 核对：`update_all.sh:450` 已写明从主链移除，避免双跑）；无需手动触发。`trade-backup-db.service` 的 `ExecStart=backup_db.sh`、`TimeoutStartSec=12600`（3.5 小时）。流程：

1. **本地在线热备**（`backup_db.sh` L42-52）：Python `sqlite3.Connection.backup()`（SQLite 在线 backup API）
   - 不锁库、不阻塞读写（WAL 模式下也拿一致快照），比直接 `cp` 文件安全（cp 可能拷到半写状态）
   - 产出 `data/backups/<name>_YYYYMMDD_HHMM.db`，保留 **7 天**滚动（`RETAIN_DAYS` 默认 7，云上 unit `Environment=RETAIN_DAYS=7`；`find -mtime +"$RETAIN_DAYS" -delete`）
2. **R2 异地备份**（`backup_db.sh` L82-88 调 `upload_r2.py upload-db`）：
   - gzip 压缩上传（102MB→30MB），私有桶 `signal-backup2`（独立 CF 账号；#178 2026-10-05 起的新写入桶，老桶 `signal-backup` 为迁移前 legacy 存量、只读不搬）
   - 覆盖 sentiment.db + etf_national_team.db + stock_daily.db + **sim_trade.db**（2026-12-03 G4 补入：模拟交易账本含冻结信号/成交/审计事件，历史不可重算）+ **public_fund.db**（2026-10-25 补入；2.9GB 大库走「SQLite 在线 backup 快照 → 4MiB 分块流式 gzip → 64MiB 分片流式上传」，不整库进内存；源文件 size+mtime 未变时跳过上传，台账 `data/.r2_db_backup_state.json`）
   - 三层保留：日 `backup/` 4 天（public_fund 1 天）+ 周 `weekly/` 7 天 + 月 `monthly/` 30 天（public_fund 30 天）——2026-10-03 曾由 30 天缩减至 14 天，2026-12-07 用户拍板再收紧、2026-12-09 public_fund 日备再 2→1、2026-12-17 #395 小库月备再 90→30 至现值（方案见 docs/ops/r2-backup-bucket-capacity-20261002.md + /tmp/r2-backup-bucket-audit-20261207.md + docs/ops/395-monthly-shorten-impl-20261217.md）。⚠️ **原「满窗稳态 ≤9GiB」口径已于 2026-12-24 #429 复核修正**：该算式漏算 `protected-versions/` 1.15GiB + `large-json/` 0.44GiB，补回后真实上界 10.23GiB（10.99GB）已越免费线（详见 §九「设计上界」+ docs/ops/r2-capacity-review-20261224.md）；public_fund 因单份实测约 0.94GB（2026-12-09；首测 0.79GB/790,650,717 B/2026-10-25，库随交易日增长），单独更短（1/7/30）
   - `_prune_r2_backup` 分层清理（代码为主；lifecycle 只作「代码停跑后」的兜底，实际生效取两者更短。API `GetBucketLifecycleConfiguration` 仍 403 无法自测，数值以用户 CF 面板拍板为准：**新桶 2026-12-24 面板配置 = `backup/` 5 天、`weekly/` 8 天、`monthly/` 31 天、`claude-backup/` 维持 30 天、nav 1 天、`pre-upload/` 1 天**；老桶保持 2026-10-05 原配置）
   - **断点续传（2026-11-28 起；2026-11-29 返修 BLOCK-1；2026-12-03 P0-A/C 修订）**：multipart 上传每完成一片即把 `upload_id` + 已传分片 ETag 落盘 `data/.r2_multipart_resume.json`（7 天过期），下轮先 ListParts 与服务端对账，只补缺片。**public_fund 大库的上传落在稳定 staging key `backup_db/public_fund.db.gz`（不按日期轮换），续传身份取 gz 的 sha256（内容口径，2026-12-03 起；旧台账的 size+mtime_ns 仍兼容，逐位匹配则续传并升级为新口径），台账按稳定链名归档；完成后同桶服务端复制到当日 `backup/public_fund_<YYYYMMDD>.db.gz`（复制失败回退直传本地 gz）**——原因是 multipart `upload_id` 绑定创建时的 key，若直接把「日轮换 key」当续传键，隔夜 ListParts 必然 404，续传命中率为 0。改用内容口径的原因：`public_fund.db` 每晚 21:10/21:22 被 FOF 净值采集写入，size+mtime 身份必变，跨晚续传从未命中。**staging 生命周期（2026-12-07 起）**：`backup_db/public_fund.db.gz` 只在「上传中/失败/中止」期间常驻（跨晚续传的前提）；**日 key 已落地且来源证明复核通过后即 DELETE staging**（它与日 key 是同一内容的重复份，常驻白占 ≈0.94GB）；删除失败只警告不判备份失败（残留=旧现状，下一晚覆盖写、内容口径续传身份不受影响）。**ListParts 瞬时网络失败（SSL/EOF/超时/5xx/408/429）只返回 503，保留 upload_id 与台账，不 DELETE**；只有确认不存在（404/NoSuchUpload）或身份变更才 DELETE 重开。网络类失败按现有 5 次有界退避重试，返回分类 `network`；数据类（4xx 非 429/403 等）返回 `data`；未分类记 `unknown`。成功/放弃后才清理台账。
   - **进程内多轮重试 + 分片短超时（2026-12-03 P0-A/B）**：`public_fund.db` 上传失败后在同一进程再跑 2–3 轮（`R2_PFDB_UPLOAD_ROUNDS`，默认 3，上限 5），**每轮复用同一份 gz 与同一份续传台账**（只补缺片），轮间 `R2_PFDB_UPLOAD_RETRY_BACKOFF`（默认 45s，0–300 可配）退避；`data` 类失败不重试、工作预算不足不开新轮，日志逐轮写「第 N/M 轮 + 分类 + 本轮耗时 + 台账已保留分片数」。multipart 分片的 socket 超时单独取 `R2_UPLOAD_PART_TIMEOUT`（默认 120s，0/负数 = 关闭并沿用全局），大单文件 PUT 仍用全局 `R2_UPLOAD_HTTP_TIMEOUT`（云上 600s）——12-02 实测单分片卡死按 600s×5 次≈50 分钟，缩短后同样窗口可多跑 1–2 轮。
   - **小库（sentiment / etf_national_team / stock_daily）空间估算（2026-11-28 起；2026-11-29 返修 MUST-2）**：临时空间只需「快照 raw + 64MiB」，gz 在内存压缩（不再落磁盘 gz 副本，无需 `raw*2`）；空间不足且库 ≤512MiB 时走 `Connection.serialize()` 全内存快照——**有无来源证明都走**（有证明时 raw/表行数/gzip 指纹全部从内存直接算，不读快照文件；旧条件 `source=None` 让生产恒有证明的场景永远打不到，是死代码）；库超过 512MiB 内存上限才抛 `InsufficientTempSpace`，记「远端上传降级（本地热备已完成）」，**不把本地热备成功拖成 rc=1**。降级明细写进 `upload-db` receipt 的 `degraded` 字段，供告警正文合并。
3. **恢复演练**（`backup_db.sh` 调 `verify_backup.sh`）：
   - 从 R2 下载最新 → `PRAGMA integrity_check` → 关键表 `COUNT(*)` 与本地对比
   - 全程只读 `mode=ro`，不动真实 `data/*.db`
   - 失败由 backup_db 传 `VERIFY_NOTIFY_SUPPRESS=1` 抑制自告警，结果并入本轮统一告警（单独跑 verify 时仍自行告警，行为不变）
   - 拉回范围：**sentiment / etf_national_team / stock_daily / sim_trade** 每日拉回（`stock_daily` 2026-10-29 21:00 首备，首备日之前无 key 记 SKIP、过了首备日仍无 key 记 FAIL 告警；`sim_trade` 2026-12-03 起进链，缺 key/下载失败即演练失败，不留「永远 SKIP」盲区）；**public_fund 周频**（默认仅周日跑，`VERIFY_PUBLIC_FUND=auto|1|0` 门控），因单份 0.79GB gz / 解压 2.76GiB，`download-db` 整对象进内存会在云上 OOM，改走 `docs/scripts/restore_r2_db_backup.py` 6 线程 32MiB Range GET 流式拉回 → gunzip → `integrity_check` → 关键表行数比对（口径见 docs/ops/backup-drill-20261028.md；2026-10-25 首备份实测见 docs/ops/pfdb-r2-backup-20261025.md）
4. **失败告警（2026-11-28 起合并）**：每轮**最多一条**，把本地热备 / R2 上传（含降级）/ 恢复演练三路结果合并进同一正文；本地热备成功 + 远端失败只报「降级」一条，不说成三库全失败；三路全成功 = 零告警。
   - 首轮失败 `--tier warning`（进聚合，不立即 critical）；**连续 2 轮**失败才 `--severe`（升级轮用独立 dedup-key，防首轮去重窗吞掉升级）
   - dedup keys：`backup_chain_failure`（warning）/ `backup_chain_failure_severe`（升级），窗 21600s；连败台账 `data/logs/.backup_alert_streak.json`，任一成功轮清零；决策脚本 `scripts/lib/backup_alert_state.py`
   - 四元组登记见 `docs/ops/alert-checker-registry-20261015.md` §2.1 #22/#23

**最近一次可用备份** = 当日 21:00 起的 R2 `backup/<name>_YYYYMMDD.db.gz`（常态约 23-25 分钟完成上传+演练 ⇒ 约 21:25 前后；2026-10-25 首备实测约 70 分钟。「演练」= `verify_backup.sh` 每日拉回 sentiment / etf_national_team / stock_daily 三个小库，public_fund 大库仅周日跑一次流式拉回演练；public_fund 源库自上次备份未变时整条上传跳过）。

**日志**：`data/logs/backup_db_YYYYMMDD_HHMM.log`（备份）/ `data/logs/verify_backup_*.log`（演练）。

### 三层备份说明（R2 signal-backup2 桶）

| 层级 | 路径 | 保留 | 用途 |
| --- | --- | --- | --- |
| 日备份 | `backup/<name>_YYYYMMDD.db.gz` | 4 天（小库）/ 1 天（public_fund） | 每日恢复点（首选）；清理带守卫：每个库至少保留最新一份（非交易日/上传失败夜不删成 0 份） |
| 周备份 | `weekly/<name>_YYYYMMDD.db.gz` | 7 天 | 本周首次上传，跨周损坏兜底 |
| 月备份 | `monthly/<name>_YYYYMMDD.db.gz` | 30 天（小库，2026-12-17 #395 由 90 缩短）/ 30 天（public_fund） | 本月首次上传，长期归档 |

查可用备份列表（`list` 的位置参数是 `<前缀> <桶名>`，**不是** `--bucket`；写成 `--bucket` 会被当成桶名，返回 `InvalidBucketName`）：
```bash
.venv/bin/python scripts/upload_r2.py list "backup/sentiment_" signal-backup2
.venv/bin/python scripts/upload_r2.py list "weekly/sentiment_" signal-backup2
.venv/bin/python scripts/upload_r2.py list "monthly/sentiment_" signal-backup2
```

> **如需读老桶快照**（#178 迁移前存量）：临时 `R2_BACKUP_BUCKET=signal-backup` 覆盖后 `upload_r2.py list` / `download-db`，
> 读完即恢复默认，勿常态指向老桶（老桶只读、存量不搬；相关说明见 [r2-deployment.md](r2-deployment.md)）。

注意：`download-db` 默认只取 `backup/` 最新（日备份层）；周/月归档如需恢复，用 `upload_r2.py list` 查 key 后手动 GET。

本地还有 `data/backups/` 7 天热备（`RETAIN_DAYS` 默认 7、云上 unit 注入同为 7；`backup_db.sh` 直接 `.db` 不压缩，路径更直接，优先尝试本地再上 R2）。
**注意**：本地热备**不含 public_fund.db**（云盘 ~89% 满，2.9G raw 放不下；`backup_db.sh` 的 DB_PAIRS 只有小库），public_fund 的本地层就是下面第二层（备用机）。

### 备用机第二层（mac，2026-12-11 起；public_fund 单层断档根治）

**背景**：public_fund.db 此前只有 R2 备份桶一层异地副本，11-01/02 两晚因云上临时空间
不足（tmp 1692MB < 需求 4004MB，#373）连续两晚无日 key——单层断档不是假设风险。用户
2026-12-11 拍板「按建议走」：把 public_fund 纳入**备用机 mac standby 同步链**作第二层。

| 层级 | 端点/路径 | 保留 | 说明 |
| --- | --- | --- | --- |
| 第一层（R2） | signal-backup2 桶（独立 CF 账号）`backup/` 1 天 + `weekly/` 7 天 + `monthly/` 30 天（public_fund 口径；小库 4/7/30，2026-12-17 #395 月备由 90 缩短） | 见左 | 既有链路，本单未改 |
| 第二层（备用机 mac） | 备用机本地 `~/trade-standby/`（独立机器/独立磁盘）`versions/<vid>/` | 日 7 天 + 周 4 份 + 下限 2（`keep_daily 7`/`keep_weekly 4`/`min_keep 2`，与既有 standby 全链相同） | 复用 2026-11-14 起已活在生产的 `standby_sync.py` 全链（每日 01:00 launchd <!-- staleness-ok: 备用机 macOS 本机同步用 launchd,属备用机本地调度而非生产定时任务(生产全在云上 systemd) -->），云上零新增定时任务 |

- **机制**：同一次日备运行后，`standby_manifest.py` 把同轮 upload-db receipt 里的
  public_fund 真实指纹（gz/raw sha256+size+关键表行数）列进 `standby/manifest_latest.json`
  （可选文件，缺席不拒发整份清单）；备用机 01:00 拉清单 → 流式下载（2026-12-11 起
  `R2Source.fetch_file` 改 1MiB 分块流式落盘，0.94GB gz 不再整读进内存）→ sha256
  双指纹 + SQLite `integrity_check` + 关键表行数校验 → 原子固化 `versions/<vid>` →
  按日/周/下限三层保留。
- **诚实边界（不覆盖的模式）**：第二层不覆盖「当夜生产上传失败」（日 key 未落地则
  备用机也拉不到当天）——该模式归 #373（云上临时空间预检/清理）治本，另有每日恢复
  演练告警兜底；第二层覆盖的是 **R2 桶/账号/lifecycle/prune 级故障与保留窗口损失**
  （如 11-01/02 这种「日 key 已落地但 1 天保留窗口内被 prune/账号级故障吞掉」的单层缺口）。
- **恢复**：从备用机 `~/trade-standby/archive/versions/<vid>/backup/public_fund_*.db.gz`
  取回（sha256 校验后 gunzip 覆盖），分步手册见 [ops/standby-takeover-runbook.md](ops/standby-takeover-runbook.md)。

### 模拟交易账本与 5 年日志留存（2026-12-03 G4）

- **账本备份**：`sim_trade.db` 与其它库同链（本地热备 → `backup/` 日 4 天 + `weekly/` 7 天 + `monthly/` 30 天（2026-12-17 #395 由 90 缩短；public_fund 为 1/7/30）→ 每日恢复演练逐表行数对比）。验收：`bash scripts/backup_db.sh --dry-run --only sim_trade`（只打印计划、零副作用）；R2 侧 `.venv/bin/python scripts/upload_r2.py list "backup/sim_trade_" signal-backup2`。
- **留存巡检**：`scripts/check_sim_trade_retention.py` 三层断言（R2 最新备份存在且 ≤2 天 / JSONL 月份连续且**最新日志月 ≥ 上一自然月** / 活库行数 ≥ 最新热备）。无备份、无日志、缺月、**日志停写（最新月过旧）**、行数回退都判 FAIL，**不会假绿**；R2 不可达判「无法判定」rc=2。本批次未装云上 timer，建议批次1验收后并入 `trade-schedule-monitor` 或独立 23:05 timer：
  ```bash
  # 独立 timer 样例(未安装; 安装前先登记 unit 台账/机检)
  # /etc/systemd/system/trade-sim-retention-check.timer
  # [Timer] OnCalendar=*-*-* 23:05:00  Persistent=true
  # /etc/systemd/system/trade-sim-retention-check.service
  # ExecStart=/home/ubuntu/code/trade-data-signal/.venv/bin/python /home/ubuntu/code/trade-data/scripts/check_sim_trade_retention.py --repo /home/ubuntu/code/trade-data
  ```
- **日志 5 年留存（只归档不删本地）**：`scripts/archive_sim_trade_logs.py` 把已结束整月的 `data/logs/sim_trade_*.jsonl` 打成 `sim_trade_logs/YYYYMM/sim_trade_logs_YYYYMM.tar.gz`（含 MANIFEST.txt：文件名 + sha256 + 大小）上传私有桶 signal-backup2；幂等（已有对象默认跳过，`--force` 覆盖）、上传后 HEAD 核对大小、**绝不删除本地日志**。默认只归档上一个自然月（当月还在写）；历史补档用 `--month YYYYMM`。**空月（该月无日志）返回 rc=1**（2026-12-03 F4：空月 = 留存断档，必须让调用方告警，不再静默当成功）。本批次**未接生产定时**，建议每月 1 日 23:10 跑一次：
  ```bash
  python3 scripts/archive_sim_trade_logs.py --repo /home/ubuntu/code/trade-data --dry-run   # 先看计划
  python3 scripts/archive_sim_trade_logs.py --repo /home/ubuntu/code/trade-data             # 真归档
  ```

---

## 二、恢复场景

| 场景 | 表现 | 应对 |
| --- | --- | --- |
| 本地 DB 文件损坏 | sqlite3 报 `database disk image is malformed` / `disk I/O error` | 用 R2 备份覆盖 |
| 误删 / rm 错删 | 文件不存在 | 用 R2 备份恢复 |
| 盘毁 / Mac 丢失 | 本地备份与 DB 同失 | 从 R2 异地拉取（异地防盘毁底线） |
| 数据被污染（切分支事故等） | 表行数异常 / 数据丢失 | 用 R2 备份回滚到前一天 |

---

## 三、从 R2 下载最新备份

```bash
cd /Users/linhuichen/code/trade
.venv/bin/python scripts/upload_r2.py download-db sentiment.db      # 下载最新 sentiment 备份
.venv/bin/python scripts/upload_r2.py download-db etf_national_team # 下载最新 etf_nt 备份
```

`download-db <name>`（`upload_r2.py` L582-589 `cmd_download_latest_db`）：列出 R2 `signal-backup2` 桶 `backup/<name>_YYYYMMDD.db[.gz]` 所有 key，按日期降序取最新，GET 下载，`.gz` 自动 gunzip 解压；解压后 `.db` 绝对路径打印到 stdout（进度到 stderr）。

可选第二参数指定输出目录（默认临时目录）：
```bash
.venv/bin/python scripts/upload_r2.py download-db sentiment /tmp/restore
```

⚠️ **public_fund 大库不要用 `download-db`**：它整对象 GET 进内存再 `gzip.decompress`，0.79GB gz + 2.9GB 解压同时驻留，云主机 3.7G RAM 可能 OOM。改用流式脚本（Range 分片落盘 + 流式解压 + `integrity_check`）：
```bash
# 先确认输出盘余量 ≥ gz 0.79GB + 解压后 2.9GB
python3 docs/scripts/restore_r2_db_backup.py --name public_fund --out-dir /home/ubuntu/restore
# 可选：与源库当前状态生成的参考快照逐位对账（额外再占 2.9GB）
python3 docs/scripts/restore_r2_db_backup.py --name public_fund --out-dir /tmp/verify \
    --verify-against-src /home/ubuntu/code/trade-data/data/public_fund.db
```
> 上面两条在**仓库根**（云上 `/home/ubuntu/code/trade-data`）直接跑即可，不用手工设 `PYTHONPATH`。
> 该脚本模块级加载 `scripts/upload_r2.py`，而 `upload_r2.py` 自 2026-10-29 起对同目录的
> `r2_lock_paths` 做了「先试、找不到再补 sys.path」的兜底（缺陷与根治全过程见
> `docs/ops/backup-drill-20261028.md` §8）。改前在仓库根跑会 `ModuleNotFoundError`。

---

## 四、完整性校验

对下载的 `.db` 跑完整性 + 关键表行数对比：

```bash
# 单文件快速 integrity_check（只读，零风险）
sqlite3 <下载的.db> "PRAGMA integrity_check;"   # 期望输出 ok

# 完整恢复演练（含行数对比，但注意它会与 data/*.db 本地对比，恢复时本地已损坏可能误报）
bash scripts/verify_backup.sh
```

`verify_backup.sh` 流程：从 R2 下载最新 → `PRAGMA integrity_check` → 关键表 `COUNT(*)` 与本地 `data/*.db` 对比 → 失败告警（单独跑时 severe；被 `backup_db.sh` 调用时 `VERIFY_NOTIFY_SUPPRESS=1`，结果并入备份链统一告警）。全程只读 mode=ro，不动真实 `data/*.db`。启用交付证据（`OPS_DELIVERY_EVIDENCE_ENABLED=1`）时，末尾 C4 恢复证据按 `scripts/lib/verify_evidence.py` 归类并在日志输出 `VERIFY_EVIDENCE=` / `VERIFY_EVIDENCE_DETAIL=`：未配置 manifest 的 `unknown/not_verified` 记 warning（不影响退出码），不再把“日志 ✓ 通过”当成机器可核通过。

---

## 五、恢复到生产路径

**生产路径**（云上 systemd timer 实跑写入，非 symlink，直接文件；2026-09-12 起生产采集迁云上）：

- 云上生产主库：`/home/ubuntu/code/trade-data/data/sentiment.db`
- 云上生产主库：`/home/ubuntu/code/trade-data/data/etf_national_team.db`
- 云上生产主库：`/home/ubuntu/code/trade-data/data/public_fund.db`（2.9G，恢复前先停采集/写库进程，旧库留一份）
- 本机开发库：`/Users/linhuichen/code/trade-data/data/`（本机 mac 纯开发不跑生产定时任务）

**注意**：`trade/data/sentiment.db` 与 `trade-data/data/sentiment.db` 是两个独立文件（同 inode 的 hard link 不存在，是两份副本）。**生产恢复必须 ssh 云上对云上 `data/` 操作**，不要恢复到代码仓侧目录；本机开发库恢复直接覆盖本机 `trade-data/data/` 即可（本机无生产定时任务，无需停任务）。

```bash
# 0) 生产恢复先登录云上（本机开发库恢复可跳过停/重载步骤）
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173

# 1) 停所有写入任务（防 systemd timer 在恢复中触发；写 sentiment/etf 库的主要任务）
sudo systemctl stop trade-update-all.timer trade-intraday-snapshot.timer \
     trade-etf-national-team.timer trade-lab-auto.timer

# 2) 备份当前损坏版本（防恢复出问题可回滚；下方以云上路径为例，本机开发库换本机路径）
mv /home/ubuntu/code/trade-data/data/sentiment.db \
   /home/ubuntu/code/trade-data/data/sentiment.db.broken.$(date +%Y%m%d_%H%M)

# 3) 用下载的备份覆盖（download-db 已返回解压 .db 路径；本机下载后传到云上，或云上直接跑 download-db）
cp /tmp/restore/sentiment_YYYYMMDD.db /home/ubuntu/code/trade-data/data/sentiment.db
chmod 644 /home/ubuntu/code/trade-data/data/sentiment.db

# 4) 删除旧 WAL/SHM（旧 WAL 会与新 db 冲突）
rm -f /home/ubuntu/code/trade-data/data/sentiment.db-wal
rm -f /home/ubuntu/code/trade-data/data/sentiment.db-shm

# 5) 恢复后自检
sqlite3 /home/ubuntu/code/trade-data/data/sentiment.db "PRAGMA integrity_check; SELECT COUNT(*) FROM score_daily; SELECT COUNT(*) FROM signal_daily;"

# 6) 重载 systemd timer 恢复写入
sudo systemctl start trade-update-all.timer trade-intraday-snapshot.timer \
     trade-etf-national-team.timer trade-lab-auto.timer
```

---

## 六、紧急注意事项

- **恢复后必须验证**：`sqlite3 integrity_check` + 关键表 `COUNT(*)` 对比昨日（`score_daily / signal_daily / daily_metric` 等）。
- **恢复时禁推 git**：DB 已 untracked（docs/archive/CLAUDE-history.md，原 §10 切分支保护 DB），不要 `git add data/*.db` 否则切分支污染重现 2026-07-14 事故。
- **WAL/SHM 文件**：若存在 `sentiment.db-wal` / `sentiment.db-shm`，恢复主 db 后应一并删除（步骤 4 已含），旧 WAL 会与新 db 冲突。
- **告警链路**：恢复后 `scripts/verify_backup.sh` 会自跑恢复演练（备份时联动）；单独跑失败发 severe 邮件 + `data/alerts/latest.md`，备份链内则并入每晚最多一条的统一告警（首轮 warning、连续 2 轮 severe）。
- **线上数据不受影响**：前端只读 `static-site/data/*.json` 静态产物（.claude/skills/role-implementer §1，原 §9 单版前端铁律），DB 恢复不影响线上展示，只需保证下一轮 `update_all` 能正常写入。
- **日志排查**：`data/logs/backup_db_*.log` 看每日备份结果，`data/logs/verify_backup_*.log` 看演练结果。

---

## 七、相关脚本

- `scripts/backup_db.sh` -- 本地热备（Python `src.backup(dst)` 在线 API，WAL 一致快照）+ R2 异地 + verify 演练 + 失败邮件告警
- `scripts/upload_r2.py` -- R2 上传/下载/清理（`upload-db` / `download-db <name>` / `_prune_r2_backup` 三层分层）
- `scripts/verify_backup.sh` -- 恢复演练（下载 + integrity_check + 行数对比，只读零风险）

---

## 八、大 JSON 私有桶备份与恢复（signal-backup2 桶 large-json/ 前缀）

### 背景：为什么大 JSON 不进 git

staticdata 备份仓库里跟踪着 7 个 >20MB 的 JSON（共 319MB，如 `signal_kelly_trades.json` 等，
明细见 `<staticdata 备份仓库>/docs/large-json-backup-manifest.md`——#115 起该清单已迁至 staticdata 仓库，
trade 仓库的 `docs/large-json-backup-manifest.md` 只是指针说明）。它们天天变化、天天进 delta，把备份的「变更量」
顶到 357MB > 300MB 阈值 → 备份天天 `skip_oversize` 不 commit。**已把它们移出 staticdata git 跟踪**，
改走 R2 私有桶 `signal-backup2` 的 `large-json/` 前缀版本化快照（gzip 压缩，只留小文件 + 上传/恢复脚本在 git）。

### 备份机制

- 上传：`scripts/upload_r2.py upload-large-json`（活脚本，由核心侧每日挂载，本手册只写恢复侧；默认 8 线程并行，env `R2_LARGE_JSON_WORKERS` 调）
- key 格式（#126，2026-09-30 固定前缀；唯一完整副本，增量复用，内容未变 HEAD ETag 命中跳过 PUT）：
  `large-json/<相对 data/ 的路径>.gz`
  - 例：`large-json/signal_kelly_trades.json.gz`
  - 例：`large-json/signal_kelly_trades_parts/t2025.json.gz`
- legacy 旧按天键（过渡期历史快照）：`large-json/<YYYY-MM-DD>/<相对 data/ 的路径>.gz`，保留 7 天宽限期后由 `_prune_large_json` 自动清理
- 保留档位：固定前缀永久保留（唯一副本，不滚动删，删除=丢数据）；legacy 旧日期目录 7 天宽限期后清理
- 逃生门：env `R2_LARGE_JSON_DATE_PREFIX=1` 回旧按天键生成行为（一键回退用）
- 索引/校验依据：`<staticdata 备份仓库>/docs/large-json-backup-manifest.md`（含 sha256，自动生成勿手编）。
  #115(2026-09-27)清单从 trade 仓库迁到 staticdata 仓库(async/sync 的 git add -A 提交对象)；恢复脚本
  `restore-large-json.sh` 已双路径兼容：先读 staticdata 仓库新路径，回退 trade 仓库旧路径。

### 恢复（restore-large-json.sh，只读 R2）

```bash
cd /Users/linhuichen/code/trade
# ① 列出所有可用快照（当前固定前缀「最新完整副本」+ 历史日期分组）
bash scripts/restore-large-json.sh --list

# ② 单个还原：优先取固定前缀（当前完整副本），无则取该文件最新历史日期快照
bash scripts/restore-large-json.sh signal_kelly_trades.json
bash scripts/restore-large-json.sh signal_kelly_trades_parts/t2025.json

# ③ 只读旧按天键快照（过渡期历史；固定前缀无日期，该模式对固定前缀无意义）
bash scripts/restore-large-json.sh --date 2026-09-25

# ④ 还原全部文件（并集）：固定前缀全部文件（最新完整副本）∪ 所有 legacy 历史日期目录
#    全部文件池；每个文件取「含它的最新一个日期」快照，同文件固定前缀优先。过渡期最新
#    legacy 目录可能是首跑中断半截（有文件只在更老日期有快照），并集保证不漏任何一个
#    R2 上存在的备份对象；固定前缀缺文件时会打印醒目警告（含 N 个来自非最新 legacy 日期）。
bash scripts/restore-large-json.sh --all

# ⑤ 可选 [--target <dir>] 显式指定目标目录（默认见下；可加在任意位置）
bash scripts/restore-large-json.sh --list --target /tmp/restore-test
```

**云上 / mac 恢复示例（默认路径已随 REPO 推导，无需再传 --target）**：

```bash
# 云上（生产数据仓库 = /home/ubuntu/code/trade-data）：裸调用即落到生产原位
#   注：云上无 /home/ubuntu/code/trade/（那是本机 mac 代码仓路径）；云上代码仓 = trade-data-signal，
#   经 trade-data/scripts → trade-data-signal/scripts 符号链接访问（2026-10-18 ssh 只读实核）
ssh ubuntu@<云上> 'bash /home/ubuntu/code/trade-data/scripts/restore-large-json.sh signal_kelly_trades.json'
# mac（生产数据仓库 = /Users/linhuichen/code/trade-data）：默认同样落生产原位
bash scripts/restore-large-json.sh signal_kelly_trades.json
```

**恢复目标**（2026-10-17 用户拍板改**随 REPO 推导**，推翻 09-25 mac 常量默认）：默认
= `<生产数据仓库根>/data/`，三级回退 **① `STATICDATA_REPO`（显式覆盖/测试用）② 随
`REPO`/`GIT_REPO` 推导（`GIT_REPO` 的兄弟 `trade-data` 优先，其次 `REPO` 本身；由
`lib/repo_paths.sh` 的 `resolve_repo` 解析）③ mac 常量 `/Users/linhuichen/code/trade-data`
末位兜底**。云上裸调用时不再误指 mac 路径 ⇒ 落到生产数据目录 `trade-data/data/`。这些大 JSON
的生产"家"就是 `trade-data/data/`（git 不再跟踪它们），恢复回生产原位与 `db.py`/`export.py`
读的库同源，不随 cwd 漂移。**非默认目标目录（覆盖了 `STATICDATA_REPO` 或传 `--target`）会打印醒目
警告**：可能是别的目录，直接覆盖有风险，测试临时目录也应看清再继续。

**还原行为安全网（全在脚本内）**：
- 先下到同目录 `.tmp`（pid+随机）再 `os.replace` 原子覆盖，读侧要么旧完整要么新完整，绝不半截
- 覆盖前把原文件备份成 `<文件>.bak-<时间戳>`（`copy2` 副本，旧文件在替换前始终在位，无短暂缺失窗口，可回滚）
- gzip 解压；manifest（先 `<staticdata 备份仓库>/docs/large-json-backup-manifest.md`，回退 trade 仓库旧路径）有该完整 R2 key（固定前缀或旧按天键均可）的 sha256 记录则比对，不匹配即中止（不改名跳过并汇总非 0 退出）
- 路径安全：恢复写入前校验相对路径（非空/不含 `..` 段/不以 `/` 开头/realpath 落在目标根内），非法跳过并汇总
- 网络快速失败：S3 调用注入 10s 连接超时（不受外部 `R2_UPLOAD_HTTP_TIMEOUT` 大值影响），网络不可达/超时立即报错，不做无限等待
- 收尾总结：打印「成功 N 个 / 失败 M 个 / 跳过 K 个」三计数（跳过=该日期该文件在 R2 不存在/路径非法；失败=下载/写入出错）；失败数 > 0 或存在跳过均非 0 退出，不静默当成功
- **绝不写 R2 上任何对象、绝不删除 R2 上任何对象**（本脚本只有 GET/LIST）

**凭证**：复用 `scripts/upload_r2.py` 的 `s3_request()`（`sys.path.insert(0,"scripts"); import upload_r2`，
import 时 `load_env()` 自动载入 `.env` 的 `R2_S3_ENDPOINT` / `R2_S3_ACCESS_KEY_ID` / `R2_S3_SECRET_ACCESS_KEY`）。凭证缺失打印清晰报错并退出码非 0。

### 与原有四层灾备的关系

| 层 | 原四层 | 大 JSON（本机制） |
| --- | --- | --- |
| 第 1 层 | git 仓库（trade + staticdata） | **移出 staticdata git 跟踪**，不再走 git |
| 第 2 层 | R2 私有桶 `signal-backup2` 的 `backup/`（DB）/ `decommissioned/`（退役归档） | **`large-json/` 前缀固定格式完整副本**（#126，唯一副本不滚动删）+ legacy 按天旧快照（7 天宽限期后清理） |
| 第 3 层 | 本地 `data/backups/` 热备 | 大 JSON 本地保留当前副本（`data/` 下），历史版本只在 R2 |
| 第 4 层 | 公开桶（对外只读） | 不涉及（大 JSON 体积大且频繁变，不进公开层） |

**一句话**：大 JSON 从 git 层搬到 R2 私有桶版本化层，`signal-backup2` 桶仍是 DB + 大 JSON 的
统一异地灾备锚点；恢复侧统一入口 = `restore-large-json.sh`。

---

## 九、状态集「完整可恢复集合」成套捕获（工作包二, 2026-11-14）

DB 四库之外，「真实接管所需状态」原先**零备份**（盘点见 2026-11-14 恢复清单盘点：冻结表
signal_kelly_etf_freeze.json 5.9MB 每日更新、采集游标 ×3、发布状态集 `.r2_*_state` ×20 /
ops_delivery、通知状态集 alert_state/notify_dedup/6 个 notified 台账、映射历史
etf_index_map/etf_track_index/lof_track_index 等）。本节机制把这套状态做成
**成套、带 hash、带业务日期、带来源证明**的归档集合。

### 机制

- **捕获脚本**：`scripts/backup_state_capture.py`（恢复清单 = 脚本 `DECLARED_INVENTORY`，
  **捕获前**写进 manifest，缺文件如实记 `missing`，绝不发现缺文件后缩小清单凑成功）
- **接线**：`backup_db.sh` 新增 `STATE_CAPTURE_ENABLED=1` 开关段（默认关；部署时由主控启用），
  在全部热备（sentiment/etf_national_team/stock_daily/sim_trade）之后调捕获脚本，产出后调
  `upload_r2.py upload-state-capture` 归档；捕获/上传失败
  **不改 backup_db.sh 既有退出码与通知契约**，本段不发任何通知（manifest 如实记失败）
- **独立出根（F1）**：集合根 = `<BACKUP_DIR>/state-capture-sets`，与 C4 `benefit_capture`
  的 `<BACKUP_DIR>/capture-sets` **完全分离**——C4 的 `capture_admission` 只认纯 UUID 目录名，
  同根会让 C4 链每晚 `CaptureError`；两开关同开互不干扰（`backup_state_capture.OUT_ROOT_SUBDIR`）
- **预算超限/IO 失败不崩溃（F2）**：单文件超 `MAX_FILE_BYTES`(64MB) ⇒ 记 `budget_excluded`
  （如实入 manifest、`complete=false`、不缩表）；磁盘满/读失败 ⇒ `status=failed` +
  `reason=io_failure_*`，`finally` 清掉 `.pending-*` 临时目录（不 traceback、不泄漏）；
  文件在捕获窗内被轮转删除 ⇒ 记 `missing`(`vanished_during_capture`)。**IO 异常全程不逃逸
  （审查二轮 #1）**：声明 manifest 原子写、清单展开（目录遍历）、出根目录创建、收尾写
  manifest/ready-file 全部在兜底内 ⇒ ENOSPC/EIO 一律落 `status=failed` 并清 pending，
  `capture()`/`main()` 不 traceback
- **本地清理（F3）**：`--prune-days`（`backup_db.sh` 传 `RETAIN_DAYS`）滚动清理
  `<BACKUP_DIR>/state-capture-sets/`：**先验后删**（只认 `YYYYMMDD_HHMM-8hex` 登记目录 +
  已上传才删）+ 不删最新集合与唯一已上传集合；未上传/失败集合永不删（上传成功前不得删除
  本地集合）。**已上传双判据（审查二轮 #3）**：上传成功后先在集合目录原子写 `.uploaded`
  标记（object key + gzip sha256 + 时间），prune 认「标记存在 **OR**
  `manifest.archive.status == uploaded`」——manifest 回写失败（磁盘满等）时集合也不会永远
  判 `not_uploaded` 无限堆积（`upload_r2.py` 收尾写失败只告警、不回溯成上传失败）
- **DB 腿只引用不复制**：manifest 记同轮 `backup_db.sh` 热备产物的 sha256/`PRAGMA
  integrity_check`/关键表行数/MAX(date)（只读）；DB 腿集合 = `DB_LEG_NAMES`
  （sentiment/etf_national_team/stock_daily/sim_trade，2026-12-03 F2 补账本，与
  `standby_manifest.REQUIRED_DBS` 同集合；其中 **db_cutoff 最小值只取前三库，sim_trade
  仅 reference_only 不参与**）；public_fund 大库只记源身份（归档走既有
  `upload-db` R2 链，不重复复制；2026-12-11 起另经备用机同步清单作第二层备份，见下文）
- **sidecar 一致性**：每文件读前后 stat 复查 + 全部复制完 finalize 前 stat+hash 复查；捕获期间
  被修改 ⇒ **整体重试一次**（2026-11-17 起间隔为**正的 2 秒**，并受 **90 秒总窗口**上限约束，
  窗口不够就不等不重试、绝不无限等），仍变 ⇒ 记 `inconsistent`、`uploadable=false`、拒绝宣称完整。
  **判死必须点名**（2026-11-17）：重试前与最终失败都输出**变化文件名清单**
  （`changed_files`/`vanished_files` + 总数，最多 20 条）与本轮/上轮采样差异 `sample_diff`，
  stderr 行 `STATE_CAPTURE_RETRY` / `STATE_CAPTURE_INCONSISTENT`；只看得到「不一致」而看不到
  「哪个文件不一致」= 没法排查（2026-11-16 21:00 两轮判死即此病灶）
- **secret 拒绝面**：文件名 deny-list（.env*/pem/key/p12/pid/sock/token/secret/credentials）
  + 内容嗅探（私钥头/sk-/Bearer/**password=/api_key=/aws_secret_access_key=/AWS AKIA/SKIA/
  GCP private_key_id**，审查二轮 #5）⇒ 记 `skipped`，绝不进集合；**瞬态锁**（`.lock` 事务锁）按
  设计排除（记 `transient_lock_by_design`，不算缺口）
- **写入中间件按设计排除**（2026-11-17，**宁窄勿宽**）：只排除与最终产物**可区分**的中间态 —
  `.receipt-*`（`delivery_evidence.py` 的 mkstemp→link→unlink 临时收据）与 `*.tmp[.\-_]`/`*.tmp`
  （原子写的临时名）；记 `skipped`(`transient_intermediate_by_design`)，不算缺口。**不排除任何
  真实状态文件**：`.r2_*_state.json`、`.r2-protected/gc-manifest.json`、最终 receipt、所有
  `.json/.jsonl` 产物一律照常纳入一致性判定（这些才是要如实抓的「真变了」）
- **符号链接记账（审查二轮 #4）**：目录声明里的 symlink 不跟随进集合（防跨出集合/重复），
  但逐个记 `skipped`(`symlink_not_followed_by_design`) 写进 manifest，不算缺口、不静默
- **声明排除**（捕获前声明、非事后缩表）：`.r2-protected/payloads/` 内容寻址载荷不进每日集合
  （1.21GB/日预算原因，见 `DECLARED_EXCLUDES` 注释；journal/history 状态 JSON 全量捕获，
  载荷 sha256 已随 journal 可对账；未决锚点载荷另立归档任务）；如实记录在
  `manifest.declared_excludes`
- **清单透明度（F6，两轮审查）**：盘点/云上实测缺口逐项显式处置，不许静默缺席——
  `audit/frozen_missing`（云上 1.16MB/201 文件冻结缺失诊断台账，不可重建）**已纳入捕获**；
  `signal_kelly_trades.json`(32MB 旧回测产物)/`daily-k.parquet`(181MB 旧快照)/
  `baostock_logs/` 标「待主控拍板」；`sw_components.json`/`stock_codes.json`/`trade_dates.txt`
  标「可从源重建」；`news_digest/` 已由 R2 `news-digest` 归档通道 + staticdata 同步覆盖；
  `d1_metrics_evidence/`（30 天 TTL 自愈诊断）/`d1_sync_state/`（按设计覆盖写、云上实测空目录）
  无恢复语义；`logs/backup_db_*.log`（备份过程日志，无恢复语义，历史按 §25 保留策略另管）
  显式声明排除；`staticdata_backup_heartbeat.json`（88B 灾备心跳）已纳入清单
- **归档**：R2 `signal-backup2` 私有桶 `backup/state_YYYYMMDD.tar.gz`（tar.gz 集合含
  manifest），proof 契约同 `upload-db`（`R2_STATE_CAPTURE_PROOF`+`R2_STATE_CAPTURE_RUN_ID`
  成对传，receipt 同 schema:1 结构），保留 7 天滚动（`_prune_state_captures`；2026-12-24 #429 D1 由 14 收紧）、上传成功前
  本地集合不删
- **备用机同步清单（G3/G4，2026-11-15）**：`standby/manifest_latest.json` 由既有上传链在
  `upload-db` 之后生成（`backup_db.sh` 调 `upload_r2.py standby-manifest <set_dir> <db_proof>
  <state_proof>`；**默认关**，`STANDBY_MANIFEST_ENABLED=1` 才执行，不新开进程/定时任务，未开启时
  上传链行为与退出码不变）。内容 = 同轮已上传产物的映射：`business_date` **只取捕获集合
  `db_cutoff.date`**（`all_databases_covered=false`/缺失即拒绝写），files 的 `size`/`sha256_gz`/
  `sha256_uncompressed`/`size_uncompressed` 全部取自同轮 upload-db / upload-state-capture receipt
  对真实上传字节的指纹（缺失即拒绝，不编造）。`public_fund` 大库 = **可选**同步文件
  （2026-12-11 第二层备份，用户拍板「按建议走」）：同轮 receipt 里有它且有真实指纹 ⇒
  列进 files（备用机 mac 拉到独立机器/独立磁盘/独立保留）；缺席夜（源库未变更跳过/
  上传降级）⇒ 清单不列、顶层 `excluded` 如实登记理由（备用机沿用最近一次已验证版本），
  **不拒发整份清单、不进 REQUIRED_DBS、不参与 business_date**（三个「不」防一晚
  pfdb 缺席放大成备用机连小库都不同步，见 `standby_manifest.OPTIONAL_DBS` 注）。
  发布为「临时 key → 同桶 CopyObject 覆盖 latest → 删临时 key」，任一步失败不碰 latest（旧清单
  保留）；写前过 `standby_sync.normalize_manifest` 契约校验（单一事实源）。
- **⚠ 双开关依赖（启用前必读，2026-11-15 补）**：清单生产者**硬依赖状态集捕获产物目录**，
  因此 R2 上真正出现 `standby/manifest_latest.json` 需要**两个开关同时开**：
  1. `STATE_CAPTURE_ENABLED=1`（`backup_db.sh` 捕获 + `upload-state-capture` 归档段）——
     没有它就没有 `CAPTURE_SET_DIR`、没有本轮 state receipt；
  2. `STANDBY_MANIFEST_ENABLED=1`（清单生成/发布段）。
  - **只开清单开关、不开捕获开关**：每晚 `backup_db.sh` 走到清单段时前置不全，打印
    `⚠ 备用机同步清单跳过(缺捕获集合或本轮 receipt; 原备份退出码不变)` **静默跳过**
    （只进备份日志，不发通知、不改退出码）⇒ R2 永远没有 `standby/manifest_latest.json`，
    备用机 `sync` 会一直 404。
  - **只开捕获开关、不开清单开关**：状态集照常归档，但清单不生成 ⇒ 备用机仍无清单可读。
  - **启用前置条件**：备用机同步工具启用前（备用机 macOS 本机同步调度用 launchd，属备用机自身的本地调度，**不是**生产定时任务；生产定时任务已全部在云上 systemd timer）**必须先确认判龄口径为交易日** <!-- staleness-ok: 备用机 macOS 本机同步用 launchd,属备用机本地调度而非生产定时任务(生产全在云上 systemd) -->
    （`standby_sync.py` 默认已是 `--stale-mode trading`，2026-11-15 起；若跑旧版会每周一
    因周末自然日差距误报一次 severe），另外先用 `standby_sync.py verify` 或
    `upload_r2.py list standby/ signal-backup2` 确认清单 key 已存在再装载定时任务。
  - **⚠ 备用机仓库的交易日历不自动更新（2026-11-15 补）**：判龄读的是**备用机工作根自己**的
    `data/trade_dates.txt`（`app.calendar` 单一事实源），它随 `git clone` 落地后**不会**自己刷新
    （生产侧的每日刷新只写云上 trade-data 树）。启用前必须把主仓最新 `data/trade_dates.txt`
    同步/拷贝到备用机工作根，之后**定期更新**（建议随每次备用机同步批次或至少每月一次；
    跨年前必须更新，否则 1 月起日历最新日期 < 今天）。日历空集/陈旧/文件不可读时判龄**诚实
    降级**：回退自然日，告警文案标注「天(日历不可用回退自然日)」，方向是**偏响（可能误报）
    而非静默漏报**；因此看到该标注先补日历，不要当成真实交易日滞后。
- **自校验**：集合内逐文件 sha256 复算 + DB 副本 integrity_check（在 db_leg 逐库记录）；
  校验失败 ⇒ `uploadable=false`，不冒充成功

### manifest 关键字段

`declared_inventory`（捕获前声明的恢复清单）/ `declared_excludes`（声明排除）/ `files`（逐文件
sha256+业务日期+来源 stat）/ `missing` / `skipped`（含原因）/ `db_leg`（同轮热备引用）/
**`db_cutoff`（数据业务截止点 = DB 各库 `MAX(date)` 的最小值，即「所有库共同覆盖到哪一天」；
**只取每日推进的日期型三库 `sentiment`/`etf_national_team`/`stock_daily`**；`sim_trade` 账本
仅在 `reference_only` 记 `status`/`max_date` 作完整性证据、**不参与该最小值**——其日期源
`sim_trade_signal.signal_date` 只在有买入信号日写行，连续无信号日会把 cutoff 拉低、让备用机
误报 stale（2026-12-03 F2 复审用真实账本复现并修复）；`all_databases_covered` 标三库是否都
读到了日期；恢复/接管以它为准）** /
`common_business_cutoff`（共同业务截止点 = 集合内最新触点：文件内业务日期优先、mtime 兜底、
方法逐项记录；**含文件 mtime 触点，云上 `alert_state.json`/`unit_exit_ledger.json` 的 mtime 是
运行日 ⇒ 该字段会被抬成运行日，不等于数据业务截止日**，不得用于判定数据覆盖到哪天）/
`verification` / `complete` / `uploadable` / `archive`（上传成功后回写 key+gzip sha256）。

### 单测与证据

`scripts/tests/test_backup_state_capture.py`（缺项不缩表 / **只缺单个 sidecar 的独立锚(F4)** /
sidecar 变化重试一次与仍变判 inconsistent / hash 篡改 FAIL / secret 类不进集合 /
payloads 声明排除 / 瞬态锁记账 / **出根与 C4 分离(F1)** / **超预算记账与磁盘满清理(F2)** /
**声明写与清单展开 IO 异常不逃逸（二轮 #1）** / **`.uploaded` 标记兜底 manifest 回写失败
（二轮 #3）** / **symlink 记账不静默（二轮 #4）** / **secret 内容面 password=/api_key=/云 key
（二轮 #5）** / **滚动清理先验后删(F3)** / **业务日期归一(F5)** / **缺口清单显式集合驱动(F6，
二轮 #2)** / **`db_cutoff` 与 `common_business_cutoff` 分离（N1，三轮）** /
**`logs/backup_db_*.log` 声明排除（N2，三轮）** / upload-state-capture 拒绝非集合目录）；
**2026-11-17 修复批** 另立 `scripts/tests/test_upload_retry_capture_fix_20261117.py`：上传条件
写入有界重试（首断次成 / 持续断 3 次后如实失败 / 412 不重试不覆盖 / 自己的写入已落地遇 412
只认自己字节、他人抢先落地则如实失败不覆盖 / 备份读回 404 重试、**「404 + 空 body」同样按
「读回为空」重试** / **408/429 可重试，其余永久 4xx（400/403/404/405/409/412/422 等）一律
只发 1 次 PUT 就失败** / 备份读回内容确不相同不重试不覆盖）＋ 捕获一致性诊断（稳定成功 /
持续改真实文件必点名 / 只有 `.receipt-*`·`*.tmp*` 在动不判死 / 间隔为正 / 总窗口上限生效且
未真重试时 `retries=0` / 只有 vanished 时 `changed_total=0`、changed 与 vanished 分开计 /
主入口失败行带文件名）。云上试跑实测（只读源、写 /tmp 临时目录）见
`docs/ops/backup-state-capture-trial-20261114.md`。

### 恢复语义（对照执行方案工作包二）

- 通知状态**不得恢复成全绿或清空历史**（alert_state/notify_dedup/ledger 原样带回，已自愈的
  告警去重状态随集合恢复，避免已通知事件重发）
- **数据业务截止点以 `db_cutoff` 为准**（DB 各库 `MAX(date)` 的最小值 = 所有库共同覆盖到哪一天；
  **只取每日推进的日期型三库，`sim_trade` 账本仅作完整性证据（`reference_only`）不参与最小值**；
  `all_databases_covered=false` 或 `date` 为空即「无法对应」⇒ 不宣称完整可接管）。历史集合
  （2026-11-15 前产出、无 `db_cutoff` 字段）按 `db_leg.databases[].max_date` 取最小值作等价口径
- `common_business_cutoff` 只表示「集合内最新触点」（含 sidecar 的 mtime 兜底，可能是运行日），
  **不能拿来判定数据业务截止日**；它仍保留用于排查 sidecar 新鲜度与 mtime 兜底项
- `.env` 凭据**不入归档**（deny-list 拒绝），接管时人工受控配置；manifest 只记配置名与凭据引用

## 七、预上传备份失败的 ack 销账（初始化 / 恢复，2026-11-30）

`scripts/check_preupload_backup.py` 对历史失败事件有两条出口（互不替代，可叠加）：默认
`--history-ttl-days 14` 把超期未 ack 事件降级为「历史已过期(仅审计)」；`data/preupload_backup_ack.json`
则把用户确认过的历史失败显式核销为「历史已核销」。二者都不计 FAIL，但完整事件仍保留在手动 dry 的
`PREUPLOAD_AUDIT` JSON 审计行；**当日新失败永远照常 FAIL，不会被 ack/TTL 吞掉**。

- 运行状态文件（云上，不进 git）：`/home/ubuntu/code/trade-data/data/preupload_backup_ack.json`
  （`data/.gitignore=*`）；可审计种子（进 git）：`docs/ops/preupload-backup-ack-seed-20261130.json`。
- **初始化/恢复必须 fail-closed**：目标文件已存在时**先备份或中止**，禁止 `scp` 直接覆盖；写入走
  「临时文件 + `mv` 原子落位」，防 15 分钟轮询读到半写 JSON。

```bash
# 0) 先看目标状态（存在=先备份或停下确认；不存在=首次初始化）
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
  "ls -l /home/ubuntu/code/trade-data/data/preupload_backup_ack.json 2>&1"
# 1) 种子传到云上临时路径（不直接写目标）
scp -i ~/tdsignal.pem docs/ops/preupload-backup-ack-seed-20261130.json \
  ubuntu@122.51.111.173:/tmp/preupload_backup_ack.seed.json
# 2) fail-closed 落位：已存在先带时间戳备份；临时文件 + mv 原子替换；权限 600
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'set -e
  TGT=/home/ubuntu/code/trade-data/data/preupload_backup_ack.json
  if [ -e "$TGT" ]; then cp -a "$TGT" "$TGT.bak-$(date +%Y%m%d%H%M%S)"; fi
  install -m 600 /tmp/preupload_backup_ack.seed.json "$TGT.new"
  mv "$TGT.new" "$TGT"
  python3 -c "import json,sys;print(len(json.load(open(\"$TGT\"))))"'
# 3) 复核（dry，不加 --notify，零外发）
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 \
  "cd /home/ubuntu/code/trade-data && REPO=/home/ubuntu/code/trade-data \
   GIT_REPO=/home/ubuntu/code/trade-data-signal MAIN_REPO=/home/ubuntu/code/trade-data \
   python3 scripts/check_preupload_backup.py --repo /home/ubuntu/code/trade-data --day \$(date +%Y%m%d)"
# 期望：rc=0，输出含「历史已核销」；恢复路径：有 .bak-* 用 mv 盖回；首次初始化无旧文件则 rm 目标回到「仅靠 TTL14」。
```

> 依据：2026-11-30 备份护栏销账审查低危③（原操作方案直接覆盖、未 fail-closed、seed 路径只在 `/tmp` 报告里不可发现）。
> 关联登记：`docs/ops/alert-checker-registry-20261015.md` 第 6 行 `check_preupload_backup.py`。

---

## 九、R2 免费额度护栏（2026-12-10 用户拍板，每日 08:07 + 20:55 自动巡检；2026-12-24 #429 增测点）

用户原话：「老账号也要计算好总上限10g 2个桶，不要超了免费额度」。R2 免费额度**按账号计**：
- **老账号** = `signal-backup` + `signal-data` **两个桶合计**共用一个 10GB 免费额度（2026-12-10 实测约 5.51GB：3.90 + 1.61）；
- **新账号** = `signal-backup2` 单桶一个 10GB（2026-12-10 实测约 8.35GB；2026-12-24 复核 8.223GB / 41,292 对象，15 天守门峰值 8.48→8.21GB **无上行趋势**——体检「2~3 天见底」已证伪，属设计稳态；见 docs/ops/r2-capacity-review-20261224.md §2.2）。

### 机制

- 脚本 `scripts/r2_capacity_guard.py`（云上 `trade-r2-capacity-guard.timer` 每日 **08:07**(盘后低点)+ **20:55**(21:00 备份换轮前的日内峰值)跑，避开交易时点）：**只读 LIST** 三桶（复用 `scripts/r2_capacity_measure.py`，凭据经 `upload_r2._route_bucket` 路由，护栏零凭据逻辑、零写 R2），按账号汇总，判阈值。
- **容量口径 = 十进制 GB**（字节/1e9），与 R2 免费额度口径一致；报告同时给 GiB 便于对照。
- **前缀级字节（2026-12-24 #429 D2）**：月 JSON 每点存 `prefixes`（顶层 `{桶: {前缀: 字节}}` + 每桶行内 `{前缀: {objs, bytes}}`，来自 measure 的前缀聚合），逐日增减可按前缀归因（此前只有桶级总量，12-13/14/20 的下降无法分解）。
- **日内多时点（同日）**：#429 D2 起每日两个时点，当日**首点**（08:07）为基准行（旧版「每日一条」读取口径不变），其余时点进该行 `samples` 列表（按 `slot` 去重、按时刻排序）；升级当日的旧格式行降级为首点保留、其前缀字段为空（旧行无该数据，不伪造）。
- **阈值：警告 8.5GB / 严重 9.0GB**；老账号按 2 桶**合计**判断，新账号按单桶；任一账号超阈值即告警（取最高档位）。**阈值定位**：这是**运营预警线**，不等于「安全上界」——按修正后的稳态算式真实上界 10.23GiB（10.99GB，见下「设计上界」）已越 10GB 免费线，所以 warn 触发本身不是数据异常，是「设计上界逼近」的正常表现；处置按 D 方案（D1 已落地、D4 触发式第二级）。
- **告警与去重**：告警走 notify（warn → `--tier warning` 入当日摘要；crit → `--severe` 直发）。去重键 `r2_capacity_{账号}_{warn|crit}|{自然日}`，同 key **同自然日只发一条**（自管状态文件 `data/alerts/r2_capacity_guard_state.json` + notify CLI `--dedup-window 86400` 双层兜底；两个测点共用同一自然日键 ⇒ 20:55 首越阈也只发一条）；测量失败走稳定键 `r2_capacity_measure_fail|{自然日}`（fail-visible，rc=3）。同日两个测点共用「自然日」键：同档位只发一条；**未发过的更高档位（warn→crit）仍会升级告警**（键含档位）。
- 退出码：0 正常 / 1 warn / 2 crit / 3 测量失败 / 4 告警未送达（unit `SuccessExitStatus=0 1 2`，数据档位不算单元失败；3/4 会进 08:27 unit 巡检）。
- 产物：`data/logs/r2_capacity_guard_YYYYMM.json`（月文件，每日一条、日内多时点进 `samples`）+ `data/logs/r2_capacity_guard_YYYYMM.log`；journal/`*.out` 见 systemd。

### 设计上界（2026-12-24 #429 修正原算式）

#393/#395 的稳态算式只算了 `backup/ + weekly/ + monthly/ + pre-upload/ + claude-backup + state`，**漏算两个前缀**：`protected-versions/` 1.15GiB + `large-json/` 0.44GiB。补回后（#395 后 monthly 30 天 = 1 份）：
- 上界 **8.64GiB + 1.59GiB = 10.23GiB（10.99GB），已越过 10GB 免费线**；下限 7.07 + 1.59 = 8.66GiB。
- 追加口径说明：保留 N 天实际保留 N+1 个日期（`cutoff = 今天 − N`，删 < cutoff），算式 pre-upload「2 天 ≈ 2 个日量」改前实际是 3 个日期，故按实际日期计的改前真上界 ≈ 11.24GiB（12.07GB）；D1 后（pre-upload 1 天 = 2 个日期）≈ 10.12GiB（10.86GB，保守锚 1029MiB/日；按当前实测 ~0.7GB/日则 ≈9.5GiB 量级）。以上为算式推演，非实测；依据与实测明细见 `docs/ops/r2-capacity-review-20261224.md`。

**D1（2026-12-24 落地）**：`pre-upload` 保留 2→1 天、`state` 集合 14→7 天（`scripts/upload_r2.py` 参数区），零备份层数据损失；实测 12-24 新账号 8.223GB，D1 后预期 7.42~7.45GB。**D4（触发式，30 天复核）**：峰值 >8.5GB 连续 2 天或月净增 >0.4GB 时再动第二级（首选 large-json 迁老桶 −0.47GB）。

**D3 lifecycle 兜底（2026-12-24 用户已在 CF 面板完成配置）**：新桶 `signal-backup2` 实际生效规则 = `backup/` **5 天** / `weekly/` **8 天** / `monthly/` **31 天** / `claude-backup/` **维持 30 天不动** / nav 1 天 / `pre-upload/` **1 天**（与 D1 代码同频）。逻辑 = 「代码保留期 + 1 天」保守配，只兜「prune 代码坏掉/停跑但上传继续」的失控场景，不降当前用量；`large-json/`（唯一副本）、`decommissioned/`、`mac-backups/` 仍不配删除规则。老桶 `signal-backup` 保持 2026-10-05 原配置（`backup/` 14 / `weekly/` 28 / `monthly/` 365 / `pre-upload/` 7 / `claude-backup/` 30）。

### 改阈值在哪 / 手动跑

- **改默认阈值**：`scripts/r2_capacity_guard.py` 顶部常量 `WARN_GB`（8.5）/ `CRIT_GB`（9.0）——改后必须**同 commit 同批**改 `scripts/tests/test_r2_capacity_guard.py` 边界用例（§22 常量登记点纪律），并在本节同步数值。
- **临时覆盖（不改码）**：`--warn-gb` / `--crit-gb` CLI 参数。
- **手动跑（云上）**：`cd /home/ubuntu/code/trade-data && .venv/bin/python scripts/r2_capacity_guard.py --dry-run`（dry-run 不真发、不写默认去重状态；验证去重可加 `--state-file /tmp/x.json` 自测语义）。
- **改时点/超时**：改 `docs/deploy/systemd-units-20260912.md` §2.47 ini 块 → 重渲染 `ops/r2-guard/install/` → 同步云上（流程见该 README）→ 快照 txt 同批重生成（L55 四副本纪律）。

### 误报处置

- **误报（实际未超）**：先核 R2 控制台真实用量；脚本只读 LIST 不可能影响数据。误报多因阈值过紧 → 按上面改阈值；或临时压噪 `alert_ack.py` 人工确认该 key（24h 免打扰，`check_data_gap_alerts` 同契约）。
- **真超了**：按桶清理——老桶 lifecycle 只覆盖 `backup/`14天、`monthly/`365天、`weekly/`28天、`pre-upload/`7天、`claude-backup/`30天 + multipart 7天，**无 `db-archive/` 规则**（需单独处理）；新桶 lifecycle 2026-12-24 面板已收紧为 `backup/`5 / `weekly/`8 / `monthly/`31 / `claude-backup/`30(维持) / nav 1 / `pre-upload/`1；代码侧 public_fund 日备 2→1 天（2026-12-09 拍板，`commit 429e42554`）、**pre-upload 2→1 天 / state 集合 14→7 天（2026-12-24 #429 D1）**。清理前守 §25 删除前必备份铁律。
- **新账号 8.35GB（2026-12-10 实测）→ 8.223GB（2026-12-24）**：距 8.5GB 警告线 0.28GB，下一次 nav_bucket 全量重写（protected-versions 单轮可 +1.1GB、同轮 prune 约 −0.6GB）就可能触发 warn——这是护栏正常工作；D1 落地后回 7.4GB 量级。清理/收紧动作按 §九「设计上界」的 D4 触发条件决策，不按单日跳变拍脑袋。
- 单测：`pytest -q scripts/tests/test_r2_capacity_guard.py`（假数据注入，不打网络）。
