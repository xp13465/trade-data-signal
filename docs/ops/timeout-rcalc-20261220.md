# 云上 systemd TimeoutStartSec 重算权威清单(2026-12-20,#406)

> **性质**:只读调研——重算「云上 TimeoutStartSec 当前仍不达标」权威清单,作为实施派单依据。**本报告不改任何 unit / 任何脚本 / 云上任何文件。**
> **取代关系**:本报告以云上现状为起点重算,凡与 `docs/ops/timeout-startsec-plan-20261022.md`(下称「旧计划」)冲突处,以本报告为准并逐条写明原因(§2 值身份考古)。
> **数据说话**:每个数字指向「命令+窗口」或「文件:行号」或「日志原文」;复核不了的旧文档引用单独标注。

## 0. 结论速览

- **需调整 21 个 unit**(表1):A 类外层=0(无限等)6 个、B 类外层<内层等待×2 共 13 个、下限违规 1 个(sell-due-reminder 120<300)。
- **不需要动 21+ 个 unit**(表2):实测全部健康,现值 ≥ 口径要求。
- **口径冲突 5 条**(表3),其中最关键的一条需要拍板:**锁等待型内层(R2/git 锁合法排队)与 run_to 步骤看门狗型内层,建议分轨**——锁等待 ×2(合法排队真实发生过),run_to 合计 ×1.2(×2 会随脚本演化膨胀失控:turnover 合计 13620→16440 实例)。
- C 类三处偏紧根因全部查明:nextday-plan=R2 全局锁竞争(实测等锁 480s 超时);public-fund-daily=2100 已够不动(fail 全是版本一致性闸门非超时);kelly-intraday-rerun=现状健康,按内层 ×2 小抬。

## 1. 数据来源与窗口(逐条可复核)

| # | 数据 | 命令/位置 | 窗口 | 覆盖量 |
|---|---|---|---|---|
| 1 | 54 个 unit 现值 + ExecStart | ssh `grep -H 'TimeoutStartSec\|^ExecStart' /etc/systemd/system/trade-*.service` | 2026-12-20 实测 | 54 个 unit 全量(非抽样) |
| 2 | journal 运行时长/退出码 | ssh `journalctl -u <unit> --since '30 days ago'`,awk 配对 start/stop | **实际窗口 2026-12-11 17:50 起 ~9 天**(journald ~200MB 轮转,30 天要不到——诚实标注,与任务书「近 30 天」的差异) | 关键 unit 全量样本,逐个标注 n |
| 3 | 全历史运行时长 | 云上 `/home/ubuntu/code/trade-data/data/logs/*.log` 原始「=== xxx.sh 开始/结束」行配对(自写配对器经 `ssh 'bash -s'` 执行,只读) | 全历史(最早 09-13) | 逐 unit 标注 n;配对器三防:脚本名过滤(防 check_signals.sh 子行)/覆盖式开始行(防 with_lock env 重跑自包装)/86400s 上限(防缺结束行跨天假值) |
| 4 | 内层等待实值 | 云上执行树脚本 grep(`readlink -f` 核实双树;simtrade_export_publish.sh 在 git 树) | 2026-12-20 实测 | 全部 54 unit 对应脚本扫全 |
| 5 | C 类根因日志原文 | nextday_plan_20261202_0100.log 等逐行 grep | 单轮原文 | 原文引用在 §4 |
| 6 | 值身份考古 | git 树 `git log/show bfacc3e62`(#401) | — | 34 处 TimeoutStartSec 修改全列 |

**交叉验证**:本次全史日志配对 max 与旧计划引用的 9 个历史 max 中 7 个一致(14912/11102/15510/14437/11678/5401/7691);4 个为旧文档引用、journal 已轮转无法本次复核(2350@quarterly、16614@pf-full、5122@intraday、10220@backup-db),其中 pf-full/backup-db 有本次同量级佐证(15189@11-30 / 9685@12-14)。

**审计工具 FAIL=0 的解释**(主控实测疑惑):`scripts/systemd_timeout_gradient_audit.py:377` 判据是 `outer_sec > isum`(外层 > 内层**串行合计**),不是 ×2;且 docstring 自己写明「Python 侧 subprocess timeout 不计入」——工具只看 shell `run_to`,唯一有 run_to 的 turnover 17400>16440 恰好过,故 FAIL=0。**工具绿 ≠ 任务书口径(×2)达标**,Python 层锁等待全在工具口径外。

## 2. 现值身份:为什么与 10-22 旧表对不上

- **主因 = 2026-12-19 `bfacc3e62`(#401「分时链 23h 僵死治本三件」)一次设了 34 处 TimeoutStartSec**——现值 update-all 10800 / backfill-evening 5400 / futures 3600 / lhb 3600 / us-stock 3600 / lab 3600 / intraday 3600 / turnover 17400 全来自该 commit(云上 unit 文件 mtime 2026-12-19 14:26 实证)。这批是**治 12-17~18 分时链 23h 僵死的止血值**,不是按 §1 口径算的;旧计划 §10 建议值(futures 13380 / lhb 18660 / pf-full 22680 等 5 条)**从未上云**。
- 旧计划 §9/§9.1 第一批 7 值仍在:fapi 1800 / gold 2700 / lof 360 / overfit 1920 / pf-score-weekly 4140 / stage0-overview 26820 / backup-db 12600。
- pf-daily 2100 来自 #352 RCA(2026-10-29)。
- **6 个 unit 仍 =0(无限等)**:etf-national-team、pf-stage0-manager、pf-stage0-nav、pf-stage0-risk、public-fund-full、public-fund-quarterly(#401 没覆盖到)。

## 3. 表1:需调整清单(21 项;现值→建议值 + 依据 + 被杀风险)

### 3.1 A 类:外层=0(无限等),6 个全部封顶

| # | unit | 现值 | 建议 | 依据(数字+来源) | 被杀风险(不修则) |
|---|---|---|---|---|---|
| 1 | trade-etf-national-team | 0 | **14760** | 全史日志配对 max 12297s@09-18(20:07:00→23:31:57,etf_national_team_launchd.log;旧计划 §10#5 的 5170 只是 10-22 journal 短窗口值)×1.2=14756→14760;内层 R2 锁 900(etf 域,etf_national_team_backfill.sh:112)+deploy git 锁 3600×2=7200 < 14760 | 挂死无墙(0=无限等);09-18 型补积压 4h 长跑重演会无限占着晚间档 |
| 2 | trade-pf-stage0-manager | 0 | **21600** | 月频 0 样本(journal 仅 1 次 3s 空跑);脚本头 3h=10800×1.2=12960;旧计划 §10#12 拍板「零样本月频保留 2× 兜底 21600」 | 挂死无墙;月度真跑时无封顶 |
| 3 | trade-pf-stage0-nav | 0 | **3600** | 月频 journal 1 样本 308s;断点续采(跑不完下次接着采,单次封顶只影响进度) | 同上 |
| 4 | trade-pf-stage0-risk | 0 | **32400** | 季频 0 真样本(journal 1 次 0s 空跑);脚本头 4.5h=16200×1.2=19440;旧计划 §10#14 拍板「保留 32400 更稳」 | 同上;首次真跑约 2027-01,跑后复算 |
| 5 | trade-public-fund-full | 0 | **22680** | max(旧计划引用全量 16614@10-14×1.2=19937→19980,脚本头 5.25h=18900(public_fund_full.sh:4)×1.2=22680)=22680;本次佐证 15189@11-30;git 锁 3600×2=7200 < 22680 | 9000 只全量真跑 4.6h 无墙;10-14 型正常全量被无限拖 |
| 6 | trade-public-fund-quarterly | 0 | **7200** | max(旧引用 2350×1.2=2820,本次全史 1164@11-11×1.2=1397,**git 锁 3600×2=7200**)=7200;⚠ 旧计划 §10#11 拍板 4740 < 7200——当时未把 git 锁×2 计入,本条修正旧拍板 | 季报月 51min 等 deploy 锁事故(09-15 git fetch 卡)重演时,等锁 3600+跑 2350 共 5950s > 4740 会被砍 |

### 3.2 B 类:外层 < 内层等待×2(锁等待型)

| # | unit | 现值 | 建议 | 依据 | 被杀风险 |
|---|---|---|---|---|---|
| 7 | trade-update-all | 10800 | **20160** | 全史 14912@09-18×1.2=17894→17940(规则值);旧计划 §10#1 复查拍板「保持 20160 不向下调」;git 锁 7200<20160 | 17:50 全量链被 10800 砍(09-18 型 14912s 正常慢轮重演即被杀) |
| 8 | trade-backfill-evening | 5400 | **17700** | 全史 14437@09-20×1.2=17324→17340(规则值);§10#2 拍板保持 17700;git 7200<17700 | 同上(14437 正常轮 > 5400) |
| 9 | trade-futures-backfill | 3600 | **13380** | 全史 11102@09-18×1.2=13322→13380;git 锁 7200<13380 | 11102 正常长轮会被 3600 砍 |
| 10 | trade-lhb-backfill | 3600 | **18660** | 全史 15510@09-18×1.2=18612→18660;git 7200<18660 | 15510 正常长轮会被 3600 砍 |
| 11 | trade-us-stock-morning | 3600 | **14340** | 全史 11678@09-20×1.2=14014→14040(规则值);§10#8 拍板保持 14340;git 7200<14340 | 11678 正常长轮会被 3600 砍 |
| 12 | trade-lab-auto | 3600 | **6540** | 全史 5401@09-22×1.2=6481→6540;**30 天 max 4150@11-23(日志原文「耗时 4150s(69min)」)已超现值 3600**;内层 R2 锁 600(update_lab.sh:294,311)×2=1200<6540 | **11-23 型正常慢轮正在被砍**(4150>3600,当前就有真实被杀风险,非历史风险) |
| 13 | trade-turnover-backfill | 17400 | **19740** | 新口径 run_to 合计×1.2:现合计 7200+600+900+2760+4980=**16440**(turnover_backfill.sh:183,198,244,377,381;旧计划 §10#9 写 13620 已过时——脚本演化加了 industry_extras 600)×1.2=19728→19740;实测全史 max 7691@09-24 | 16440 型全步骤跑满时外层只余 960s 缓冲;×2 口径 32880 过度(见表3 分轨建议) |
| 14 | trade-overfit-monitor | 1920 | **3000** | 内层 R2 锁等待 1500(overfit_monitor.py:1882 `_R2_UPLOAD_TIMEOUT`,#223④ 由 900 抬到 1500)×2=3000;**L55 内层抬值时外层 1920 没跟**(漏网案例);实测 max 1456@12-15<1920(4 次 fail 全是内层超时/exit-code 非外层杀) | 内层 1500 排队+自身 1456 计算 ≈2956s 会撞 1920 外层墙 |
| 15 | trade-pf-score-daily | 600 | **800** | 内层 R2 锁 400(pf_score_daily.sh:50)×2=800;journal(9 天 n=10)P99=599 max=599 **贴着 600 上限跑** | 等锁 400+计算 599 ≈999s 会撞 600;当前已多次贴脸 |
| 16 | trade-kelly-intraday-rerun(C类) | 600 | **800** | 内层 R2 锁 400(kelly_intraday_rerun.sh:174)×2=800;全史 max 543@10-09×1.2=652→660;取大 800 | 10-2x journal 两次 fail 时长≈600=撞限挂住;等锁+跑满会再撞 |
| 17 | trade-nextday-plan(C类) | 600 | **960** | 内层 generator 等锁 480(12-02 实测原文见 §4)×2=960;实测 max 498@12-02×1.2=598→600;取大 960 | 等锁 480 超时+正常段,600 会砍(12-02 已实际撞) |
| 18 | trade-gold-night | 2700 | **3060** | 例外口径(旧计划 A8 既有):近期正常 max 1513@12-01(gold_night_20261201_0240.log,锁等待 0.0001s 排除后的真计算)×2=3026→3060;09-30 的 10615=锁等待例外(#308 独立治理,不因此抬值) | 2700 对正常 1513×2=3026 差 326s 余量不足 |
| 19 | trade-simtrade-export | 300 | **360** | 内层 R2 锁 180(simtrade_export_publish.sh:45,git 树)×2=360;正常 2-5s;journal(9 天 n=7)max=300 恰撞上限=12-16 真被外层杀 | 12-16 22:55-23:00 上传本体挂死被 300 杀(外层兜底正确);但挂死根因=R2 上传 HTTP 层,另行治理;360 保证正常等锁轮不被误杀 |

### 3.3 规则值复核新增 + 下限违规

| # | unit | 现值 | 建议 | 依据 | 被杀风险 |
|---|---|---|---|---|---|
| 20 | trade-intraday-snapshot | 3600 | **6180** | 规则值:5122@10-19(旧计划 §10#6 引用 journal,成功长跑 85min,R2 异步化后真实业务慢)×1.2=6146→6180;9 天 journal(n=275)P99 1042/maxok 1042;R2 锁 600×2=1200<3600;**三值漂移需拍板**(拍板 3060@10-22 → #401 3600@12-19 → 规则 6180):若 #401 有意「接受砍掉 5122 型长跑换分时链有界」则保持 3600 并登记,否则抬 6180 | 5122 型历史成功长跑重演会被 3600 砍在半路(10-19 那次是成功的,不是挂死) |
| 21 | trade-sell-due-reminder | 120 | **300** | 口径硬约束「不低于 300s:否则冷启动/网络抖动会把正常跑误杀」;journal(12-11 起 n=6)ok=6 fail=0 P99=0s max=0s 秒级完成,抬值零成本 | 冷启动慢 2 分钟即被误杀 |

## 4. C 类三处偏紧:根因(逐个,日志/代码原文)

### 4.1 nextday-plan(600 → 960)
- **根因 = R2 全局锁竞争,非自身慢**。12-02 轮日志原文(nextday_plan_20261202_0100.log):「上传前排队等锁超时(等了约 480 秒 / 上限 480s), 占锁进程候选=全局锁…upload-db(已运行 01:33:19)…verify-r2(01:07:38)…upload-fund-nav(01:05:11)」——凌晨 backup-db 持全局锁,generator 排队 480s 超时。全史 max 498@12-02 = 480 等锁 + 18s 正常段。
- **修法**:外层抬 960(=等锁 480×2);锁竞争本身是 #401 之外既有格局(backup-db 01:00-04:00 持锁与 nextday 01:00 排队天然重叠),单靠外层不解决排队,但保证「等完锁还能跑完不挨杀」。generator 补传段 `R2_UPLOAD_LOCK_TIMEOUT max 30`(nextday_plan_generator.py:1141-1143)已把后续等待有界化。

### 4.2 public-fund-daily(2100,**不需要动**)
- 9 天 journal(n=21)max 846;per-run 全史 max 1555@11-17×1.2=1866<2100;4 次 fail 全是 exit-code 非 timeout——12-18 两次为 deploy 版本一致性校验失败(rc=1,§24 闸门故意阻断,行为正确)。
- #352 RCA 预算链仍成立:最坏路径 1817s+梯度 283=2100(export 600 慢是已知项,治本=export 提速已立案)。
- **结论:2100 保持,不入调整清单。**

### 4.3 kelly-intraday-rerun(600 → 800)
- 现状健康:9 天 journal(n=10)全 ok max 43s;全史 max 543@10-09 是单次长跑。fail 轮退出码 1/3/5(锁重入段)非超时。
- 不达标点只有一个:内层 R2 锁 400×2=800 > 600。小抬到 800,零副作用。

## 5. 表2:不需要动的(21 个;现值+为什么)

| unit | 现值 | 依据 |
|---|---|---|
| trade-backup-db | 12600 | 旧引用全史 max 10220@09-29×1.2=12264→12600 恰;本次佐证 9685@12-14(30 天 max);内层 R2 锁 9000 为**自域锁(单写者无竞争对象)**,按实测 max 定值、豁免 ×2(见表3 分轨);等锁=挂死信号而非合法排队 |
| trade-fapi-daily | 1800 | 内层 subprocess 900(fapi_bj_width_export.py:76,102)×1.2=1080<1800;journal max 845 |
| trade-pf-score-weekly | 4140 | 内层 R2 锁 1800(pf_score_weekly.sh:46)×2=3600<4140;journal max 2003(n=2,样本少如实标注) |
| trade-s06-snapshot | 7020 | run_to 合计 1500(900+300+300,s06_snapshot.sh:135 段)×1.2=1800;实测 1523@10-15;旧计划末尾「内层 6720」口径冲突已随脚本重构消解,7020 保持不向下调(更保守) |
| trade-pf-stage0-overview | 26820 | §9.1 定值(脚本头 6.2h×1.2);30 天 2 样本全秒级(跳过轮)无新信息 |
| trade-fetch-news | 1080 | journal(12-11 起 n=449)ok 全、P99 95 max 183;历史 306 |
| trade-daily-brief | 1740 | journal P99 67;历史 P99 267 |
| trade-r2-consistency | 1800 | run_to 1500(check_r2_consistency.sh:129)×1.2=1800 恰;实测 904@10-26 |
| trade-fof-nav-backfill | 900 | run_to 720(run_fof_nav_backfill.sh:30)×1.2=864→900 恰;journal 297(n=9) |
| trade-fof-nav-collect | 600 | run_to 480(run_fof_nav_collect.sh:29)×1.2=576→600 恰;journal 196 |
| trade-check-data-gap | 600 | run_to 300(check_data_gap_alerts.sh:63)×1.2=360<600;journal 30(n=6) |
| trade-nextday-gap-check | 1800 | 内层 R2 锁 200(nextday_gap_check.py:617)×2=400<1800;实测 899@10-27 |
| trade-ops-monitor | 240 | journal(9 天)P99 19s;fail=10 次=exit status=2 INVALIDARGUMENT(n=897,ok=887)(参数/配置错误,**非超时**,另行治理,不在本报告范围) |
| trade-r2-capacity-guard | 1200 | journal n=9 P99 75 max 75;无内层等待 |
| trade-lof-track-index | 360 | journal n=2 max 172;历史 154(样本少如实标注) |
| trade-public-fund-estimation | 600 | journal 秒级完成 |
| trade-sim-fill-watch / trade-sim-reconcile | 1200/600 | journal 实测:sim-fill-watch n=562 全 ok max 5s;sim-reconcile n=6 全 ok max 0s |
| trade-nextday-exec@ / trade-sim-trade@ | 600/600 | @ 模板型窗口内 0 样本(按需触发未跑);600=下限值,保持 |
| trade-exec-timer-watch / trade-self-heal / trade-schedule-monitor / trade-cloud-unit-patrol / trade-check-monitor-heartbeat / trade-ab-anchor / trade-alert-weekly / trade-brief-push / trade-daily-summary-supplement / trade-etf-track-index / trade-freeze-orphan-cleanup | 各自现值(120~600) | journal(12-11 起)实测明细:check-monitor-heartbeat n=897 max 0s / self-heal n=896 max 3s / sim-reconcile n=6 max 0s / freeze-orphan-cleanup n=9 max 0s / brief-push n=9 max 3s / daily-summary-supplement n=9 max 2s / cloud-unit-patrol n=9 max 2s / exec-timer-watch n=18 max 0s / etf-track-index n=2 max 26s / schedule-monitor n=897 P99 53 max 73s;无内层等待,现值远大于实测,保持 |

## 6. 表3:口径冲突处置建议(需拍板 5 条)

1. **锁等待 vs run_to 分轨(核心建议,需拍板)**:任务书/旧计划 §1 写「外层 > 内层×2」一刀切。本次实测两类内层性质不同:
   - **锁等待型(R2 全局锁/git 锁,多写者合法排队)**:×2 合理——排队真实发生过(nextday 12-02 等 480、gold-night 09-30 等 10615、deploy 09-15 git fetch 卡 51min),外层砍它=误杀合法排队;
   - **run_to 步骤看门狗型(每步自杀)**:×1.2 合理——×2 会随脚本演化膨胀失控(turnover 合计 13620→16440,若按 ×2 要 32880);且这些步骤超时是脚本自己管自己,外层只是总兜底;
   - **自域锁(单写者,如 backup-db 9000)**:按实测 max×1.2 定值,豁免 ×2——等锁=挂死信号而非排队。
   若采纳分轨,表1 中 turnover 19740、表2 中 backup-db/fapi/s06/r2-consistency/fof-nav×2/check-data-gap 均按分轨口径达标;若坚持一刀切 ×2,则 fof-nav-collect 要 960、fof-nav-backfill 要 1440、r2-consistency 要 3000、s06 要 3000+、backup-db 要 18000——**不推荐,膨胀无收益**。
2. **审计工具判据过时**:`systemd_timeout_gradient_audit.py:377` 判 `outer > 内层 run_to 合计`(非 ×2,且 Python 层锁等待不计)。若采纳分轨口径,工具需同步改(锁等待×2 / run_to×1.2),否则工具绿灯会给假安全感(本次主控实测 FAIL=0 即此因)。
3. **intraday 三值漂移**:拍板 3060(10-22)→ #401 3600(12-19 治僵死)→ 规则 6180。建议 6180 并更新拍板记录;若 #401 有意接受砍 5122 型长跑,保持 3600 并在 #401 登记该取舍。
4. **deploy 链 R2 内层已变化**:2026-10-04 P1 R2 上传异步化后,deploy 调用方内层=git 锁 3600(×2=7200)+ async 触发锁 600;旧计划 §10「R2 锁 7300」对 deploy 链不再适用(直接调 upload_r2 且未覆盖的才用 7300 默认值,本批已核 deploy 链各脚本全部显式覆盖)。
5. **L55 漏网案例登记**:overfit 内层 1500(#223④ 10-31 抬值)时外层 1920 没跟——「内层抬值必须同批抬外层」在 Python 层内层(非 run_to)上漏执行过一次,建议把「Python 层锁等待/超时抬值」也纳入 L55 四副本联动清单。

## 7. 实施注意(给实施派单)

- **四副本同步(L55)**:云上真实 unit(手动改+daemon-reload)→ 重 dump `docs/deploy/systemd-units-cloud-snapshot.txt` → `docs/deploy/systemd-units-20260912.md` §2 → 本表值登记;`systemd_timeout_gradient_audit.py --check-doc/--check-snapshot` 过闸。
- **生效核验**:每 unit `systemctl show -p TimeoutStartUSec`(生效值≠文件字面量才怪)。
- **时点(§14)**:改 unit+daemon-reload 避开 15:35/16:00/16:20/17:00/17:50/20:35/22:00 档与 23:00 后安全窗口;改前先备份 `/tmp/timeoutsec-bak-20261220/`。
- **本报告数字的引用规则**:标「旧计划引用」的 4 个历史 max(2350/16614/5122/10220)在实施时如需精确复核,以重跑日志配对为准;journal 窗口只到 12-11 起,凡「30 天」字样实为 9 天,后续复核注意。

## 8. 与旧计划的差异速查(防止实施时拿错表)

| unit | 旧计划 §10 值 | 本报告值 | 差异原因 |
|---|---|---|---|
| etf-national-team | 6240 | 14760 | 旧值基于 5170(journal 短窗);本次全史 12297 推翻 |
| turnover-backfill | 27240 | 19740 | 旧合计 13620 已变 16440;口径由 ×2 改分轨 ×1.2 |
| public-fund-quarterly | 4740 | 7200 | 补 git 锁 3600×2 计入 |
| lab-auto | 保持 10860 | 6540 | 旧 10860 是 P99×2 时代值;现值 3600(#401)贴史实,规则值 6540 |
| intraday-snapshot | 拍板 3060 | 6180(待拍板) | #401 3600 已取代 3060;5122 成功长跑 >3600 |
| update-all/backfill-evening/us-stock | 20160/17700/14340 | 同 | 一致(旧拍板「保持」,本报告沿用) |
