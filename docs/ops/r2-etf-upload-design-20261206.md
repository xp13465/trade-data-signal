# R2 上传机制两项调研(Q1 etf/schedule_stats 自带上传 / Q2 verify 明细留存)

调研 agent · 2026-12-06 · 只读调研(未改任何文件)· 抽样口径:云上 12-04~12-06 全部 12 趟 async 的 verify 结果逐趟读取 + 10-17 起全部 357 个 async 日志全量 grep(R2_CHANNEL_FAIL 类) + 代码链全文核对

---

## Q1 etf-national-team / schedule_stats 是否应自带 R2 上传

### 结论(一句话)

**是设计如此,不是漏接**:A 方案 B0-1(2026-10-23)+ #188(2026-10-05)把「独立链产物」从 upload-all-data 结构性拆出,正名上传者=盘中 intraday(etf 4 文件)/各任务结尾 push_schedule_stats(schedule_stats),盘后刷新无人主动上传 ⇒ 由每趟 async 收尾的 verify-r2 对账兜底补传。该口径在设计文档里**有明文**(非口头),且 2026-10-06 已被 #219 报告定性过同形态。附带发现一处**文档漂移**需订正(push_schedule_stats.sh 旧兜底注释已失效)。

### 证据链

**1) 4 个 etf 文件名义在 all-data 通道 glob 内,但被 A 方案 B0-1 台账排除(任务书事实 2 的精确化)**
- `scripts/upload_r2.py` L6582-6583:all-data 通道 patterns=["*.json"] + exclude_fn=_is_all_data_excluded;L3870-3885:`_is_all_data_excluded` 排除条件为「独立命令前缀(_DATA_EXCLUDE_PREFIXES L3849,不含 etf_national_team)+ signal_kelly_trades 前缀 + 大 range(-all/-5y/-3y)+ overfit_monitor + >=1MB」——4 个 etf 文件(`-1m/-3m/-6m/-1y`,实测 72KB/740KB/180KB/373KB,均 <1MB 非大 range)**本身不命中任何排除条件**。
- `scripts/upload_r2.py` L4114-4121(A 方案 B0-1)+ L4144-4147:`_exclude_small = _is_all_data_excluded(f) or (key in _active_standalone and not _authorized_shared(f))`——**台账内且未过期(TTL 14 天)的 key 被 upload-all-data 跳过**(防 data-files 与 all-data 同 key 双写)。
- 云上台账实读 `/home/ubuntu/code/trade-data/data/.r2_standalone_keys.json`:`data/etf_national_team-{1m,1y,3m,6m}.json` 4 条最后登记时刻全部 **2026-12-04 15:41:31**(周五盘中最后一次 intraday);`data/schedule_stats.json` 最后登记 2026-12-06 08:00:05。登记者是 `cmd_upload_intraday`(L4260-4276 文件列表含这 4 个 etf 文件 + schedule_stats.json;L4287 `_record_standalone_keys` 登记)。
- 正名上传者的时序缺口:`scripts/intraday_snapshot.sh` L58-66 交易日闸门(非交易日整链跳过)+ 盘中 10 分钟一轮 ⇒ **交易日 15:30 后 / 周末,intraday 不跑**;而 etf 数据刷新在 20:07(`scripts/etf_national_team_backfill.sh` L62-63 采集+导出、L124 走 deploy.sh etf-national-team 触发 async 全通道)——**盘后刷新的 4 个 etf 文件在下一交易日盘中前没有任何主动上传者**(backfill.sh 自身的 R2 步骤 L112 只传 upload-etf-hist 全史日K,不含这 4 个)。

**2)「由 verify 兜底」是写明的设计口径**
- `docs/ops/r2-lock-plan-20261023.md` L506(A 方案拍板表):「台账 TTL 14 天… **verify-r2 每日全量对账兜底,误跳过会被自动修复**」。
- `docs/ops/219-verify-r2-backfill-rootcause-20261006.md` §4.2:「17:50 update_all 又重生成而 intraday 链已收工 → verify 补传 + 走 standalone_stale 链——**属 #188 机制按设计工作**」;§4.3:2026-10-06 21:05 轮 verify 补传 49 个里 15 个真兜底**含 etf_national_team-1m/1y/6m/holders/quarterly(5 个)+ schedule_stats** ,定性「多为真滞后被 verify 兜上」——与本次 12-04~12-06 观测完全同形态,两个月前已被识别定性。
- `scripts/upload_r2.py` L6740-6743 + L6777-6778:台账 key 与模式无关地无条件纳入 verify 平日对账对象(不因抽样截断)——机制上保证每趟 verify 都会查这 5 个 key。

**3) schedule_stats.json 有自带上传,但撞锁跳过后依赖 verify**
- `scripts/push_schedule_stats.sh` L73:`upload_r2.py --skip-if-locked upload-data-files schedule_stats.json`(R2_UPLOAD_LOCK_DOMAIN=data,120s)——每个任务脚本结尾调用(etf_national_team_backfill.sh L156 等)。撞 async data 锁(data-large/feed/all-data 通道持 data 域锁)即 SKIPPED_LOCKED 跳过(L84-85),当晚刷新常落 verify 兜底。

**4) 生产实测:verify 每趟都成功兜底(12 次观测 0 失败)**
云上 `/home/ubuntu/code/trade-data/data/logs/` 逐趟读取(日志原文均为「[verify-r2] ✓ 对账完成, 自动补传 N 个; 涉及文件名: …」):
- 12-04 02:1x 趟 L337:补传 4 个(etf-1m/1y/3m/6m)
- 12-04 18:08 趟 L277:补传 12 个(global/hk/intraday/notifications/schedule_stats/summary 等,**无 etf**——盘中 15:41 intraday 刚传过)
- 12-04 18:58 趟 L361:补传 45 个(index/industry/kelly/a-stock/boot/…,无 etf)
- 12-04 20:25 趟 L467:补传 273 个(清单截断,未逐位核对——见「未验证项」)
- 12-05 05:08 趟 L274:补传 1 个(schedule_stats)
- 12-05 16:50 趟 L322:补传 5 个(4 etf + schedule_stats)
- 12-05 17:58 趟 L262:补传 1 个(schedule_stats)
- 12-05 21:15 趟 L300:补传 5 个
- 12-06 02:14 趟 L366:补传 5 个
- 12-06 05:08 趟 L354:补传 3 个(schedule_stats + news_digest 2 个)
- 12-06 16:50 趟 L366:补传 5 个
- 12-06 21:15 趟 L366(周日全量):补传 5 个

**5)「为什么每趟都补传」的文件层根因(不是 verify 网太敏感,是文件真在变)**
- `app/collector/etf_national_team.py` L1986 `updated_at = dt.datetime.now().isoformat()`,L2108-2111 写进每个导出 JSON 顶层——本地文件实证 `static-site/data/etf_national_team-1m.json` 顶层即 `updated_at`(2026-11-06T02:06:00.625788)。**跑一次导出 md5 必变**;每趟 deploy 段1 重新 export 全量 JSON 都重写这些文件 ⇒ 本地恒领先 R2 一步 ⇒ 每趟 verify 必检出必补传。schedule_stats 同理(每趟任务 gen_stats 刷新)。
- 周末 backfill 实证:12-05/12-06 的 `etf_national_team_backfill_*.log` 均 246 字节「非交易日,跳过」;timer 在位(下次 Mon 2026-12-07 20:07)——周末补传的是周五 20:07/21:30 两趟 backfill 刷新的版本,R2 落后窗口最长约 25h(周五晚刷新→周六 21:49 verify 补上)。

### 定性判断与建议

**定性:设计如此(台账拆开 + verify 兜底)**,闭环完整(12 趟观测 verify 全部成功补传);延迟代价 = R2 落后 2~25h,符合 r2_upload_async.sh L8 头注「数据上线允许延迟 ≤1~2h…verify-r2 对账兜底」的架构承诺(周末 25h 超出,但周末非交易日、4 个 etf 文件内容不变——唯一差异是 updated_at 字段,用户可见影响≈0)。

**建议(按 §5.7 标注:以下是建议,非方案——未写可观测实现预期的完整三件套,且维持现状本身是已验证的合理选项)**:
1. **维持现状为默认选项**(设计内闭环,改动会引入新的双写者/维护面)。
2. **若主控拍板要「刷新者自带上传」**(消除盘后 2~25h 落后):改动点 = `scripts/etf_national_team_backfill.sh` L156(push_schedule_stats 调用之后)追加一行同款调用:`env R2_UPLOAD_LOCK_DOMAIN=data R2_UPLOAD_LOCK_TIMEOUT=120 "$PY" "$REPO/scripts/upload_r2.py" --skip-if-locked upload-data-files etf_national_team-1m.json etf_national_team-3m.json etf_national_team-6m.json etf_national_team-1y.json`。风险评佔:①与盘中 intraday 双写同一批 key——A 方案 B0-1 拆双写的动机是「同秒并发 last-writer-wins 写回旧版」,此处两个写者同源同 DB 内容、时点错开(20:07 vs 盘中 10 分钟轮),真竞争窗口极窄且内容等价;②撞 async data 锁时 SKIPPED_LOCKED 仍靠 verify 兜底(不劣化现状);③与 verify 抢锁 = 无(upload-data-files 走 data 域小锁,verify-r2 走全局锁,不同锁对象);④幂等(upload_r2.py 增量指纹)+ 重复登记台账无害。
3. **文档漂移订正(无论是否采纳建议 2 都该做)**:`scripts/push_schedule_stats.sh` L62-64 注释「撞 deploy 全量持锁窗口排队…缺口由 deploy 17:50 upload-all-data 兜底(schedule_stats.json 在 data/ 非递归 glob 内)」——A 方案 B0-1(2026-10-23,commit 884f1cc4a)后 schedule_stats.json 是台账 key,**upload-all-data 会结构性跳过它**,该兜底注释已失效(实际兜底=verify-r2)。行为不受影响(verify 观测证明),但注释按现状是误导(§23.8 skill 与代码同生命周期)。

---

## Q2 verify-r2 逐通道明细保留「模式=」一行

### 现状与依据

**吞行机制**:`scripts/r2_upload_async.sh` L209(_run_r2_upload_impl,desc=$1)→ L222 `tmp_log=$(mktemp)` → L226 子进程全部 stdout/stderr 落 tmp_log → L333-336 收尾:
```
wait "$pid"; rc=$?
_mirror_r2_lock_events "$tmp_log"
awk '!/^R2_LOCK: / {last=$0} END {if (last != "") print last}' "$tmp_log" | tee -a "$LOG"
rm -f "$tmp_log"
```
只把「最后一行非 R2_LOCK 行」镜像进主日志,随即 rm tmp_log。verify-r2 子进程的输出(`scripts/upload_r2.py` L6697「[verify-r2] 模式=周日全量对账/平日增量对账」、L6771 平日通道摘要、L6833「发现 N 个不一致/缺失 key…自动补传」、L6855「共查 N key 全部一致 ✓」)全部被丢弃。

**生产实证**(云上 12-04~12-06 五趟 grep 全日志):主日志 [verify-r2] 行**仅存尾行**「✓ 对账完成, 自动补传 N 个; 涉及文件名: …」(20261204_021*.log L337 / 20261205_211544.log L300 / 20261206_021403.log L366 / 20261206_165057.log L366 / 20261206_211514.log L366);**全量 grep「模式=」= 0 命中**——不可回溯属实。

**兼容性核查(改动安全前提,全部实测)**:
- 无解析器依赖主日志 verify 行:全仓 grep「对账完成/自动补传」仅命中 run_daily_brief.sh L63/L76(影子/ledger 对账,无关)与 overfit_monitor.py L2368(docstring);check_*/*.py 监控脚本无一 grep async 日志的 verify 行。
- awk 尾行语义下游无人消费:告警正文走 R2_FAIL/R2_KILL_CTX 变量,alert_denoise_rules.py L1227-1229 的 verify-r2 族 dedup 键是 notify 邮件 subject 哈希,与主日志行无关。
- 看门狗判据不碰主日志:停滞判据读 tmp_log mtime(L271)、低速判据读 tmp_log 字节(L308),均只在子进程存活期间;镜像发生在 wait 之后,互不影响。
- kill 分支已有兜底:verify-r2 被看门狗杀时 _dump_kill_tail(L274/285/319)保留尾 30 行,本改动不触碰该分支(kill 分支在 wait 前 return,不走 L334-336)。
- 单点覆盖全部生产入口:verify-r2 生产调用方唯一=r2_upload_async.sh L502(`run_r2_upload "verify-r2" 7200 --lock-wait 6000 verify-r2`,desc 固定 "verify-r2");deploy.sh 回退模式(R2_ASYNC_UPLOAD=0,L798-800)也同步跑本脚本本体;sync_dev_from_r2.sh 是自实现只读版不经此路径。

### 最小改动方案(三件套齐)

**依据**:上节行号+云上日志+兼容性四项实测。

**改动点**:`scripts/r2_upload_async.sh` L334(`_mirror_r2_lock_events "$tmp_log"` 之后)插入特判,L335 awk 行逐字不动:
```bash
_mirror_r2_lock_events "$tmp_log"
# verify-r2 逐通道明细留存(2026-12-06 调研 Q2): 模式行+通道摘要行进主日志可回溯;
# 「对账 N/M」进度行剔除(周日全量 ~3万 key 每 100 个一行会刷屏); 尾行由下方 awk 原样保留。
if [ "$desc" = "verify-r2" ]; then
  grep -E '\[verify-r2\]|FAILED_FILES|^⚠ notify 告警发送失败' "$tmp_log" 2>/dev/null \
    | grep -vE '对账 [0-9]+/[0-9]+' | tee -a "$LOG"
fi
awk '!/^R2_LOCK: / {last=$0} END {if (last != "") print last}' "$tmp_log" | tee -a "$LOG"
rm -f "$tmp_log"
```
(FAILED_FILES=L6858 失败清单行、notify 告警发送失败=L6947/L6977,均无 [verify-r2] 前缀,一并纳入才完整;心跳行「⏳ …等锁中」与 R2_LOCK 行天然不匹配,不误留。)

**实现预期(X→Y,可观测)**:
- 改前:每趟主日志 verify-r2 段 `grep -c '\[verify-r2\]'` = 1(仅「✓ 对账完成」尾行);「模式=」行 0 条。
- 改后:每趟出现「[verify-r2] 模式=…」1 条 + 各通道摘要行(lab/trade-sim/…「全部一致 ✓」或「发现 N 个不一致/缺失 key…自动补传:…」或「无需对账 key, 跳过」),`grep -c '\[verify-r2\]'` 约 20~40;「对账 N/M」进度行仍为 0(`grep -cE '对账 [0-9]+/[0-9]+'` ≈ 0);尾行「✓ 对账完成…」仍在(awk 未动,会与摘要批末尾重复一次,无害)。
- 日志量:平日每趟 +20~25 行、周日 +30~40 行(18 通道×1~2 行+模式/尾行),按 7 趟/天 ≈ +150~300 行/天(约 10~30KB/天);现有单趟日志 180~296KB,量级无撑爆风险。

**证据用例(事先写定,可独立复现)**:
1. 改后等下一趟定时 async(或手动 `REPO=<云上路径> GIT_REPO=<云上路径> bash scripts/r2_upload_async.sh`)→ `grep -n '\[verify-r2\]' data/logs/r2_upload_async_<最新>.log | head -30`:断言首行为「[verify-r2] 模式=…」、通道摘要行在列、`grep -cE '对账 [0-9]+/[0-9]+'` 为 0。
2. 判别力关(防「加了等于没加」):把特判 grep 模式故意改坏(如只匹配不存在的字面量)重跑,断言主日志退回仅 1 行尾行 ⇒ 用例 1 的断言真红。
3. 回归三查:①其余 16 通道仍只留 1 行(desc≠verify-r2 不进特判,抽查 upload-lab 段);②「✓ 对账完成, 自动补传 N 个」尾行仍由 awk 打出(逐字未动);③看门狗行为不变(停滞/低速判据代码路径 L265-331 零改动)。
4. 周日全量轮(下一趟周日 async)专项看:「模式=周日全量对账」行进主日志、fund-nav 等大通道的进度行仍被滤。

### 兼容性分析(汇总)

- `last=$0` 语义:awk 逐字不动,17 个非 verify-r2 通道行为零变化;verify-r2 尾行重复一次(摘要批+awk 尾行),如要消重可在实施时用 `grep -vxF` 过滤已打印尾行,非必须。
- 告警解析:alert_denoise_rules.py 的 verify-r2 族 dedup 与主日志无关(实测);无脚本 grep「✓ 对账完成」(实测)。
- tmp_log 生命周期不变(仍收尾 rm,只多一次读)。
- R2_ASYNC_UPLOAD=0 回退模式同一文件,自动同覆盖。

### R2_CHANNEL_FAIL_DEFERRED_RESOLVED 留档评估(顺带项)

**无需改动**:该行 `scripts/r2_upload_async.sh` L457 本身 `| tee -a "$LOG"` 落主日志;`docs/ops/r2-alert-denoise-20261204.md` L18/L77 设计预期就是「主日志写一行」。云上 10-17 起全部 357 个 async 日志 grep R2_CHANNEL_FAIL = **0 命中**——该分支 12-04 才上线,生产尚未出现「通道失败+verify-channels 对账通过」组合,属**未触发**,不是未留档。触发时该行(含任务/通道/结论)已在日志里,与本次 Q2 改动无耦合(它在 finalize_verify,不在 run_r2_upload 收尾)。

---

## 已验证方法/数据源清单

- 仓库代码(全文/关键段精读):scripts/r2_upload_async.sh(535 行全文)、scripts/upload_r2.py(L3840-3885 划分口径 / L4091-4182 all-data / L4243-4290 intraday / L4625-4660 data-files / L6492-6592 通道表 / L6683-6982 verify)、scripts/etf_national_team_backfill.sh(158 行全文)、scripts/push_schedule_stats.sh(97 行全文)、scripts/deploy.sh(L794-800)、scripts/intraday_snapshot.sh(L58-66/L178-180)、app/collector/etf_national_team.py(L1986/L2108-2111)
- 设计文档:docs/ops/r2-lock-plan-20261023.md(L182/L458/L506)、docs/ops/219-verify-r2-backfill-rootcause-20261006.md(§4.2/§4.3)、docs/ops/r2-alert-denoise-20261204.md(L18/L77)
- 云上生产(ssh 122.51.111.173,只读):12-04~12-06 全部 12 趟 async 的 verify 补传行逐趟读取;etf_national_team_backfill_20261204~06 日志(周末 246B 非交易日跳过实证);data/.r2_standalone_keys.json 台账原文(etf 4 条=12-04 15:41:31 / schedule_stats=12-06 08:00:05);trade-etf-national-team.timer 在位(下次 12-07 20:07);357 个 async 日志(10-17 起)R2_CHANNEL_FAIL 全量 grep 0 命中
- 本地实测:static-site/data/ 4 个 etf 文件大小(72,941B/740,017B/180,718B/373,477B,均 <1MB 非大 range)+ etf_national_team-1m.json 顶层字段(updated_at 实证)

## 未验证项(诚实标注)

- 12-04 20:25 趟 verify 补传 273 个的完整清单是否含 4 个 etf 文件(日志截断「(共 273 个)」未逐位核对)——不影响 Q1 定性:其后 12-05 16:50/21:15 仍各补传同样 5 个,刷新-补传闭环不受此影响。
- deploy 同步回退模式(R2_ASYNC_UPLOAD=0)未实跑验证(仅代码层确认走同一脚本文件)。
- Q1 建议 2(自带上传)未实跑(本任务只读;预期「R2 落后窗口从 2~25h 收敛到当趟」依赖实施后观测,故标注为建议而非方案)。
DONE
