# systemd 单元配置(macOS launchd → 阿里云 Ubuntu 22.04 systemd)

> 生成日期:2026-09-12。**本文件只生成配置落档,不 enable/start、不改任何 .sh 脚本**(阶段4 才启动)。
> 配套:docs/deploy/migration-inventory-20260912.md(盘点)、migration-checklist-20260912.md(步骤清单)。
> 数据来源:`~/Library/LaunchAgents/com.trade.*.plist` 为主,`launchd/` 与 `scripts/plists/` 为辅,逐个 `plutil -p` 实测(2026-09-12)。

## 0. 结论速览

| 类别 | 数量 | 产物 |
|---|---|---|
| 周期任务(必迁) | 41 | 41 个 `.timer` + 41 个 `.service`(OnCalendar= 时点;不含下方 backup_db) |
| 飞书常驻 listener(已拍板不迁) | 1 | 无(留本机:需求入口依赖本机 Claude;云上飞书通知走 notify.py) |
| backup_db 独立备份 | 1 | 1 个 `.timer`(21:00)+ 1 个 `.service` |
| 本机 Claude 开发环境专属(不迁) | 5 | 见 §5(thinking-proxy / sensenova-healthcheck / agent-inbox-watcher / token-cache-stats / com.claude.self-backup) |
| plist 存在但未加载(不迁) | 3 | 见 §6(codex-watcher / monitor-72h / sentiment) |

> **计数口径与重算(2026-10-16,防误读)**:上表「41 周期 + 1 backup_db = **42**」= 云上 `trade-*.timer` **实测总数**(`ls /etc/systemd/system/trade-*.timer | wc -l` = 42,与 `systemctl list-timers --all | grep -c 'trade-.*\.timer'` 一致)。全文计数以「2026-10-16 云上实测 = 42」为锚,历史数字保留可反查:
> - **历史链(逐项,含 commit 可反查)**:`2026-09-12` 首版 = **35 周期 + 1 backup_db = 36 timer**(`6f7e5b13a`);`2026-09-14` 新增 `trade-lof-track-index`(§2.6-1)→ **36 周期**(`9993cfba5`);`2026-09-17` #45 补 `trade-nextday-gap-check`(§2.14-1)→ **37 周期**(`fd6d5c78d`);`2026-10-03` P0-1 新增 `trade-check-monitor-heartbeat`(§2.36)→ **38 周期**;`2026-10-05` #160 新增 `trade-r2-consistency`(§2.37,§22 一致性巡检)→ **39 周期 = 40 timer**;`2026-10-05` #191 新增 `trade-cloud-unit-patrol`(§2.38,云上 unit 直连巡检)→ **40 周期 = 41 timer**;`2026-10-16` #264 新增 `trade-alert-weekly-review`(§2.39,告警周度 review 挂载)→ **41 周期 = 42 timer** ✓。
> - **云上 mtime 交叉验证(独立第二源)**:42 个 `trade-*.timer` 中 34 个 mtime 停在 `2026-09-14`(= 迁移批 36 减去之后被改过的 `trade-update-all`(10-04 周日错峰)与 `trade-nextday-plan`(09-17));其余 8 个 = 6 新增(lof-track-index 09-15 / nextday-gap-check 09-17 / check-monitor-heartbeat 10-03 / r2-consistency 10-05 / cloud-unit-patrol 10-05 / alert-weekly-review 10-16)+ 2 修改。34 + 8 = 42,与**全文 42 对**(§2 区内物理 38 对,`### 2.37`/`### 2.38`/`### 2.39` 三对物理落在 §6、`trade-backup-db` 对落在 §4;= 41 周期 + 1 backup_db)、`gen_systemd_units.py --check` 的 84 单元(42 timer + 42 service)三源一致。
> - **旧数字差异(§0「37」/§1.4「32」/§1.7「36」)**:三者均按当时点数、未随后续新增重算——「37」= 迁移批基线经 #45 后的中途值;「32」= 37 − 5(当时 append 例外 shell 型数);「36」= 阶段4b 统一环境变量时的 service 数。本次统一重算:**§0 = 41 周期**(= 42 − 1 backup_db)、**§1.4(其余不 append)= 33**(全 42 service 分区:7 个 shell 型 + 2 个 python heredoc 型 + 其余 **33** = 42 ✓;注意分区对象是**全部 42 个 service**而非 41 周期,故不能拿「41 − 7」推)、**§1.7 = 42**(全 service 均注入三 env,实测)。
> - **2026-12-24 更新(R2 容量 D1+D2,#429)**:§2.47 `trade-r2-capacity-guard.timer` 增第二时点 **20:55**(当日备份 21:00 前测日内峰值;08:07 盘后低点保留),unit 数不变(仍 115 = 54 service + 61 timer);同批脚本 `r2_capacity_guard.py` 月 JSON 加前缀级字节 `prefixes` + 日内多时点 `samples`,代码侧保留期 pre-upload 2→1 / state 14→7(D1,云上 prune 随既有 timer 自动生效,无需新 unit);安装包与云上快照已同批重渲染,**云上 unit 尚未重装**(重装步骤见 `ops/r2-guard/install/README.md`);同批 D3 lifecycle 已由用户 2026-12-24 在 CF 面板配置(新桶 backup 5/weekly 8/monthly 31/claude-backup 维持 30/nav 1/pre-upload 1,见 docs/backup-restore.md §九)。依据 `docs/ops/r2-capacity-review-20261224.md`。
> - **2026-12-14 更新(仿真交易成交看门狗 #391)**:§2.48 新增 `trade-sim-fill-watch.service/.timer`(每 15 分钟只读 `sim_trade.db` 水位后的新成交,发现新成交走 notify 直发一封、无新成交零输出零告警;治主会话巡检刷屏,用户 2026-12-14 拍板「可以 做吧」),`gen_systemd_units.py --check` 现 **115 unit = 54 service + 61 timer**;同批 `CLOUD_MANAGED_UNITS` 登记 +2(19→21),安装包 `ops/sim-fill-watch/install/`,告警四元组登记 `docs/ops/alert-checker-registry-20261015.md` §2.6 #51;**云上尚未安装**(2026-12-14 本轮只入库代码+文档,第二轮派单安装;**云上快照已先行追加 2 个 @@@FILE 块**照 exec-timer-watch 先例 commit 5d4284164 过 main-merge 7.8 doc==快照对账面,装机后由云上巡检 `--check-snapshot` 对账真值;check_unit_registry_drift 真实侧=静态 doc∪动态 systemctl,登记与 doc 同批 ⇒ 不构成漂移告警)。
> - **2026-12-10 更新(R2 免费额度护栏)**:§2.47 新增 `trade-r2-capacity-guard.service/.timer`(每日 08:07 只读 LIST 三桶,老账号 2 桶合计 + 新账号单桶判 R2 免费额度 10GB,2026-12-10 用户拍板),`gen_systemd_units.py --check` 现 **113 unit = 53 service + 60 timer**;同批 `CLOUD_MANAGED_UNITS` 登记 +2(17→19),安装包 `ops/r2-guard/install/`,云上已于 2026-12-10 安装启用(手动 `systemctl start` 验证 PASS,详见 `docs/backup-restore.md` §九)。
> - **2026-12-06 核正(执行器 timer 看门狗云上安装态)**:下条 12-05 所述「尚未装云上」已过期——云上已于 **2026-12-05 01:46** 安装并启用 `trade-exec-timer-watch.service/.timer`(云上单元与仓库安装包逐字节 sha256 一致,timer active,下次触发 2026-12-07 09:58),「登记先行到安装落地」的已知时间窗漂移告警窗口已结束;§2.46 状态行已同步核正。
> - **2026-12-05 更新(执行器 timer 看门狗安装包入库)**:§2.46 新增 `trade-exec-timer-watch.service/.timer`(09:58/15:15/23:15 只读 systemd 看门狗),`gen_systemd_units.py --check` 现 **111 unit = 52 service + 59 timer**;同批 `CLOUD_MANAGED_UNITS` 登记 +2(15→17)。安装包入库时点尚未装云上——云上安装批原计划 12-08 开 AUTO_EXEC 前同批落地(已于 12-05 提前完成,见上条 12-06 核正)。
> - **2026-12-04 更新(F0,补登记执行器/对账/到期提醒 10 unit)**:§2.45 新增模板 service `trade-nextday-exec@.service` + 5 个 stage timer(place 09:15 / confirm 09:45 / tail 14:57 / sell 14:58 / summary 15:05)+ `trade-sell-due-reminder.service/.timer`(14:50)+ `trade-sim-reconcile.service/.timer`(23:05);`gen_systemd_units.py --check` 现 **109 unit = 51 service + 58 timer**。全属云上专属、故意不入 UNIT_REGISTRY,同样**不在** `schedule_monitor`/`ops_monitor` 的 47 个任务覆盖内;勿把「109 unit 已登记」误读为「109 个都在任务级巡检覆盖 100%」。
> - **2026-11-28 更新(P1,补登记云上专属 sim-trade 模板族)**:§2.44 新增 1 个模板 service(`trade-sim-trade@.service`)+ 4 个实例 timer(buy-fill 09:50 / sell-order 14:55 / signal 22:45 / settle 22:50),`gen_systemd_units.py --check` 现 **99 unit = 48 service + 51 timer**;此前「84 单元 / 42 timer」为 2026-10-16 时点锚,按历史保留可反查(本段不追改,新增只追加)。
> - **覆盖边界声明(S5)**:上述 5 个云上专属 sim-trade unit **不在** `schedule_monitor` / `ops_monitor` 的 47 个任务覆盖内(`ops_monitor.UNIT_RE` 只认不带 `@` 的 `trade-*.service`,模板实例名不匹配);它们只由 systemd 层(失败态/journal)与云上 `trade-cloud-unit-patrol` 兜底,勿把「99 unit 已登记」误读为「99 个都在任务级巡检覆盖 100%」。

## 1. 统一约定

### 1.1 服务器路径(分离架构,复刻本机双仓,2026-09-13 云上单仓改回)
服务器建两个目录:代码仓 `/home/ubuntu/code/trade-data-signal`(GIT_REPO,git 仓)+ 数据目录 `/home/ubuntu/code/trade-data`(REPO=MAIN_REPO,非 git)。数据目录顶层 6 软链 app/config/scripts/web/docs/a-stock-data 指回代码仓,static-site 内部 git 源文件逐个软链回代码仓、data/ 为真实目录;.venv 用软链(不 mv+sed,回滚零风险)。本机双仓结构在服务器上 1:1 复刻。路径映射:

| 本机路径 | 服务器路径 |
|---|---|
| `/Users/linhuichen/code/trade-data`(REPO) | `/home/ubuntu/code/trade-data` |
| `/Users/linhuichen/code/trade`(GIT_REPO) | `/home/ubuntu/code/trade-data-signal` |
| `/Users/linhuichen/code/trade-data/.venv/bin/python` | `/home/ubuntu/code/trade-data/.venv/bin/python` |
| `/Users/linhuichen/code/trade-data/data/logs/...` | `/home/ubuntu/code/trade-data/data/logs/...` |
| `/Users/linhuichen/code/trade/scripts/...` | `/home/ubuntu/code/trade-data/scripts/...` |

> 注:.venv 软链为云上独有(→ 代码仓 .venv,本机 trade-data 无此软链):本机各 launchd plist 各自写死 .venv 绝对路径,云上 systemd 统一 ExecStart 用 `/home/ubuntu/code/trade-data/.venv/bin/python`,故在数据目录补一条 .venv 软链指回代码仓统一路径。

### 1.2 时区
服务器必须设北京时间(§14 时点纪律不变):
```
timedatectl set-timezone Asia/Shanghai
```
全部 OnCalendar= 时点均为北京时间,与 launchd 的 StartCalendarInterval 数值完全一致(服务器设 Asia/Shanghai 后直接复用,依据 inventory §3/§5)。

### 1.3 单元命名
统一前缀 `trade-`:`trade-<name>.service` + `trade-<name>.timer`。

### 1.4 launchd → systemd 参数映射

| launchd 键 | systemd 键 | 说明 |
|---|---|---|
| StartCalendarInterval(Hour/Minute/Weekday/Day) | OnCalendar= | 时点直译;Weekday 0=周日→Sun、1..5=Mon..Fri、5=周五→Fri;Day=每月的几号 |
| StartInterval(秒) | OnUnitActiveSec= / OnCalendar= | 周期重复(本批仅 sensenova-healthcheck 用,该任务不迁) |
| EnvironmentVariables | Environment= | 逐项一行一个 KEY=VALUE |
| ExitTimeOut(秒) | TimeoutStartSec= | 任务整体超时 |
| WorkingDirectory | WorkingDirectory= | |
| StandardOutPath / StandardErrorPath | StandardOutput=append: / StandardError=append: | 保留原日志文件路径(监控/告警排查靠 `find data/logs -mmin` 扫描,路径不可变) |

> ⚠️ **例外(2026-09-15 根治 append 日志 root 属主冲突)**:凡脚本自己 `>> "$LOG"` 写同一个固定名 `*_launchd.log`(而非 STAMP/独立名),该 unit **必须去掉** `StandardOutput=` / `StandardError=` 的 append 重定向(恢复 journal 默认)。原因:systemd 主进程(root)创建 append 文件属主 root(644),脚本(ubuntu)再 `echo >>` 同一文件 re-open 写不进 → Permission denied → 任务超时/失败(2026-09-14 盘后 turnover/nextday/overfit/s06 等 4 任务失败)。去掉后由脚本自己建文件(ubuntu 属主),无冲突、监控直读路径不变。共 7 个 shell 型(脚本自己 `>> "$LOG"` 写同名 `*_launchd.log`):trade-turnover-backfill / trade-nextday-plan / trade-nextday-gap-check / trade-overfit-monitor / trade-s06-snapshot / **trade-r2-consistency(2026-10-05 追加,#160)** / **trade-cloud-unit-patrol(2026-10-05 追加,#191)**。**另 2 个 python heredoc 型(trade-schedule-monitor / trade-self-heal)不去 append**:它们的 `MONITOR_LOG` 只定义从未 open 写入,日志一直靠 systemd append 产生,去掉会停更、且 schedule_monitor 告警把 MONITOR_LOG 当路径写进 latest.md 指向陈旧日志(L46 `find -mmin` 扫描法对这 2 个也失效)。其余 33 个 unit 脚本写 STAMP/独立名日志(无 re-open 冲突)或完全依赖 systemd 捕获 stdout,保留 append 不动。

### 1.5 PATH Linux 化
本机 plist 内嵌 `PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`,其中 `/opt/homebrew/bin` 在 Linux 不存在。服务器统一为:
```
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
```

### 1.6 PURGE_SECRET 覆盖纠正(重要)
inventory §6.4 写「PURGE_SECRET 逐项迁移(backfill-evening/etf-national-team/etf-track-index 三任务)」——**实测 PURGE_SECRET 实际嵌在 24 个 plist 里**,不只 3 个。本节已统一改为对应 .service 的 `EnvironmentFile=/home/ubuntu/code/trade-data/.env`(值从服务器 .env 读,不进 git)。24 个任务清单:
backfill-evening / etf-national-team / etf-track-index / futures-backfill / gold-night / intraday-snapshot / kelly-intraday-rerun / lab-auto / lhb-backfill / pf-score-daily / pf-score-weekly / pf-stage0-manager / pf-stage0-nav / pf-stage0-overview / pf-stage0-risk / public-fund-daily / public-fund-estimation / public-fund-full / public-fund-quarterly / rzhb-backfill / schedule-monitor / self-heal / update-all / us-stock-morning。

PURGE_SECRET 值(本机全部 plist 一致):见 `/home/ubuntu/code/trade-data/.env`(scp 合并 21 键,值不进 git;此处不落明文)。
> ⚠️ 这是敏感凭证。本文件已统一改为 `EnvironmentFile=/home/ubuntu/code/trade-data/.env`(systemd 从服务器 .env 读,值不进 git),不再落明文。

### 1.7 环境变量清单(通用)
多数任务共用下面 4 项环境(逐项以服务器路径重写):

| 变量 | 本机值 | 服务器值 |
|---|---|---|
| GIT_REPO | /Users/linhuichen/code/trade | /home/ubuntu/code/trade-data-signal |
| REPO | /Users/linhuichen/code/trade-data | /home/ubuntu/code/trade-data |
| MAIN_REPO | /Users/linhuichen/code/trade-data | /home/ubuntu/code/trade-data |
| PATH | /opt/homebrew/bin:... | /usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin |
| PURGE_SECRET | 见 §1.6 | 同左 |

阶段4b 统一(2026-09-13;2026-10-16 新增 unit 同规):绝大多数 service 注入 `REPO`/`GIT_REPO`/`MAIN_REPO`(REPO=MAIN_REPO=/home/ubuntu/code/trade-data 数据目录,GIT_REPO=/home/ubuntu/code/trade-data-signal 代码仓,与 pick_repo.py 双仓判定一致,防 /Users 语义翻转)。个别任务保留特殊 env:ab-direction-anchor 额外有 `TRADE_DIR`(→ /home/ubuntu/code/trade-data-signal 代码仓)。

**#384 批3 补齐与别名登记(2026-11-29)**:原先 5 个 unit 缺 env(`trade-fof-nav-collect`/`trade-fof-nav-backfill`/`trade-ops-monitor`/`trade-simtrade-export`/`trade-sim-trade@`),现按设计 `docs/ops/repo-unify-design-20261127.md` §2.3 处置:
- 4 个补齐 canonical 两行 `Environment=REPO=` + `Environment=GIT_REPO=`(`trade-sim-trade@` 冻结为已知例外,见下);
- 旧别名统一登记映射到「代码根(GIT_REPO)」,**先登记、后改名**(逐步改为 canonical `GIT_REPO`,不一把梭):

| 别名 env | 语义 | 映射到 | 现状 |
|---|---|---|---|
| `OPS_CODE_ROOT` | 代码根 | `GIT_REPO` | 仍保留(`trade-ops-monitor.service` 的 ExecStart 直接引用);已补 canonical 两行 |
| `CODE` | 代码根 | `GIT_REPO` | 仍保留(`trade-simtrade-export.service` 兼容旧手动 SOP);脚本已改用 `GIT_REPO` |
| `TRADE_DIR` | 代码根 | `GIT_REPO` | 仍保留(`trade-ab-direction-anchor.service`);已另有 canonical 两行 |

- **已知例外(冻结,不改成 env)**:`trade-sim-trade@.service` —— 云上单点模板、ExecStart 全绝对路径、改仓名才会断,改成 env 收益低/风险高(设计 §3 冻结面)。由 `scripts/check_unit_repo_env.py` 例外表逐条登记,**条目只减不增**。

## 2. 41 个周期任务完整对照表 + unit 内容

> 每个任务给出:源 plist 摘要(脚本/时点/env/超时)→ `.timer` 与 `.service` 完整内容。
> 统一模板:`Type=oneshot` + `Persistent=true`(服务器宕机错过时点后补跑,等价于保证数据完整)。
>
> ⚠️ **service `TimeoutStartSec` 口径(2026-10-05,#189 对齐)**:下方各 unit 块 = 云上**当前实值**(权威 = 云上 `/etc/systemd/system/trade-*.service`,手管、`git pull` 不更新)。迁移批(2026-09-12)照搬本机 `ExitTimeOut` 的初值,已于 **2026-09-16 #36 超时收口**整体重定(慢任务→`0`=无限 / 快任务→`600`;详见 docs/deploy/timeout-caliber-20260916.md),**ini 块取值以收口后为准**;`- 脚本:… | ExitTimeOut=N` 行里的 N 是**迁移源 plist 的 ExitTimeOut**(非云上现值),仅作迁移溯源。**2026-12-19 #401 二次收口**:「慢任务 `0`=无限」被证实会放大道义挂死(分时链 23h 僵死事故)⇒ 8 个慢任务 unit 的 `0` 按 journalctl 实测最坏路径重定为有限值(intraday-snapshot 3600 / update-all 10800 / turnover-backfill 17400 / backfill-evening 5400 / futures-backfill / lhb-backfill / us-stock-morning / lab-auto 3600),依据与 6 个仍为 `0` 的待拍板 unit 清单见 docs/ops/intraday-hang-rootfix-20261219.md。**2026-12-20 #406 三次收口(用户拍板批量修)**:按重算权威清单 `docs/ops/timeout-rcalc-20261220.md` 表1 落地——**19 个 unit 调值生效**(A 类 6 个 `0` 全部封顶 + B 类 11 个外层抬位 + kelly-intraday-rerun 800 + sell-due-reminder 120→300 下限;表1 21 项中 pf-score-daily 因 drop-in 冲突还原、intraday-snapshot 拍板不动,各 1 项,实核=19 生效);口径采纳**分轨**——锁等待型内层(R2 全局锁/git 锁,合法排队)外层=内层×2,run_to 步骤看门狗型外层=内层合计×1.2;**例外 1:trade-pf-score-daily 主文件保持 600 不变,实际生效=drop-in `timeout-1800.conf` 的 1800(2026-10-26 用户拍板永久,D1 同步需 37~44min;drop-in 不入快照 dump,属已知「快照==主文件≠生效值」盲区,处置记录见实施报告 §2)**;trade-intraday-snapshot 经拍板**保持 3600 不动**(不采用规则值 6180,与 #401「接受砍历史长跑」口径一致);trade-overfit-monitor 为 L55 漏网案例补抬(#223④ 内层 1500 时外层 1920 没跟)。实施记录与逐 unit 生效核验见 `docs/ops/timeout-batch-impl-20261220.md`。生成器 `scripts/gen_systemd_units.py` 以本节为生成源 ⇒ 本节必须与云上实值一致;机检 `python3 scripts/systemd_timeout_gradient_audit.py --dump docs/deploy/systemd-units-cloud-snapshot.txt --check-doc`(挂 `scripts/main-merge.sh` 7.8)逐字段校验本快照,防「旧值被重跑生成器静默装回云上」。

---

### 2.1 update-all(盘后主链 17:50;周日 22:30 错峰)
- 脚本:`update_all.sh`(4 并行 pipeline + 末尾 deploy;内嵌 backup_db.sh L357——备份已另设 21:00 独立 timer,见 §4,阶段4 删 L357 段)
- 时点:周一~周六 17:50 | **周日 22:30(2026-10-04 错峰)**:周日 R2 force_full 全量 + verify-r2 ~3 万 key 对账结构性慢(10-04 段1 预估 10007s≈2h48m,依据 09-20 实测 10754s≈2h59m 外推;真测锚点=09-20 10754s≈2h59m),挪凌晨安静段避免拖 evening 链;22:30 起最长 ~3h 跑至 ~01:30 周一,不与凌晨 02:00 backfill-evening / 02:17 pf-stage0-overview / 02:40 gold-night / 每月15日 02:33 pf-stage0-risk / 每月1日 02:47 pf-stage0-manager / 03:00 quarterly / 03:17 pf-score-weekly / 03:30 etf-track / 04:00 lof-track / 05:00 us-stock 撞车(完整撞车对照见 docs/ops/r2-upload-failure-fix-20260921.md 改动4,含月级低频项重新枚举)。§14 安全窗口(23:00 后)兼容。| ExitTimeOut=7200(迁移批取 service TimeoutStartSec=10800;2026-09-16 #36 收口为 `0`=无限)

> 注:下方 `trade-update-all` unit 块 = 云上实际配置(2026-10-04 改),非 2026-09-12 迁移批初值。标题注记从标题行移出到本注(原 `trade-update-all.timer`(云上实际配置,2026-10-04 改): 尾带括号文字,致 `scripts/gen_systemd_units.py` 的标题正则 `^`trade-<name>.timer`:$` 漏解析该 unit,2026-10-05 修复)。

`trade-update-all.timer`:
```ini
[Unit]
Description=Trade update-all daily 17:50 (Mon..Sat) / Sun 22:30 错峰 (源 com.trade.update-all)

[Timer]
OnCalendar=Mon..Sat 17:50:00
OnCalendar=Sun 22:30:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-update-all.service`:
```ini
[Unit]
Description=Trade update-all (源 com.trade.update-all)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/update_all.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=20160
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/update_all_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/update_all_launchd.err
```

### 2.2 intraday-snapshot(盘中 30 时点 + 20:35)
- 脚本:`intraday_snapshot.sh`(flock 锁 /tmp/trade_intraday_snapshot.lock,Linux 兼容)
- 时点:30 个(09:25~15:35 盘中 + 20:35)| ExitTimeOut=1800

`trade-intraday-snapshot.timer`:
```ini
[Unit]
Description=Trade intraday-snapshot 30 points (源 com.trade.intraday-snapshot)

[Timer]
OnCalendar=*-*-* 09:25:00
OnCalendar=*-*-* 09:35:00
OnCalendar=*-*-* 09:45:00
OnCalendar=*-*-* 09:55:00
OnCalendar=*-*-* 10:05:00
OnCalendar=*-*-* 10:15:00
OnCalendar=*-*-* 10:25:00
OnCalendar=*-*-* 10:35:00
OnCalendar=*-*-* 10:45:00
OnCalendar=*-*-* 10:55:00
OnCalendar=*-*-* 11:05:00
OnCalendar=*-*-* 11:15:00
OnCalendar=*-*-* 11:25:00
OnCalendar=*-*-* 11:32:00
OnCalendar=*-*-* 13:01:00
OnCalendar=*-*-* 13:05:00
OnCalendar=*-*-* 13:15:00
OnCalendar=*-*-* 13:25:00
OnCalendar=*-*-* 13:35:00
OnCalendar=*-*-* 13:45:00
OnCalendar=*-*-* 13:55:00
OnCalendar=*-*-* 14:05:00
OnCalendar=*-*-* 14:15:00
OnCalendar=*-*-* 14:25:00
OnCalendar=*-*-* 14:35:00
OnCalendar=*-*-* 14:45:00
OnCalendar=*-*-* 14:55:00
OnCalendar=*-*-* 15:02:00
OnCalendar=*-*-* 15:35:00
OnCalendar=*-*-* 20:35:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-intraday-snapshot.service`:
```ini
[Unit]
Description=Trade intraday-snapshot (源 com.trade.intraday-snapshot)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/intraday_snapshot.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=3600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/intraday_snapshot_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/intraday_snapshot_launchd.err
```

### 2.3 kelly-intraday-rerun(9:40)
- 脚本:`kelly_intraday_rerun.sh` | 时点:每天 9:40 | ExitTimeOut=200

`trade-kelly-intraday-rerun.timer`:
```ini
[Unit]
Description=Trade kelly-intraday-rerun daily 09:40 (源 com.trade.kelly-intraday-rerun)

[Timer]
OnCalendar=*-*-* 09:40:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-kelly-intraday-rerun.service`:
```ini
[Unit]
Description=Trade kelly-intraday-rerun (源 com.trade.kelly-intraday-rerun)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/kelly_intraday_rerun.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=800
SuccessExitStatus=5
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/kelly_intraday_rerun_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/kelly_intraday_rerun_launchd.err
```

### 2.4 backfill-evening(16:35 / 21:00 / 2:00)
- 脚本:`backfill_metrics.sh` | ExitTimeOut=7200

`trade-backfill-evening.timer`:
```ini
[Unit]
Description=Trade backfill-evening 3 points (源 com.trade.backfill-evening)

[Timer]
OnCalendar=*-*-* 16:35:00
OnCalendar=*-*-* 21:00:00
OnCalendar=*-*-* 02:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-backfill-evening.service`:
```ini
[Unit]
Description=Trade backfill-evening (源 com.trade.backfill-evening)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/backfill_metrics.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=17700
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/backfill_evening_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/backfill_evening_launchd.err
```

### 2.5 etf-national-team(20:07 / 21:30)
- 脚本:`etf_national_team_backfill.sh` | ExitTimeOut=3600

`trade-etf-national-team.timer`:
```ini
[Unit]
Description=Trade etf-national-team 2 points (源 com.trade.etf-national-team)

[Timer]
OnCalendar=*-*-* 20:07:00
OnCalendar=*-*-* 21:30:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-etf-national-team.service`:
```ini
[Unit]
Description=Trade etf-national-team (源 com.trade.etf-national-team)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/etf_national_team_backfill.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=14760
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/etf_national_team_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/etf_national_team_launchd.err
```

### 2.6 etf-track-index(周日 3:30)
- 脚本:`fetch_etf_track_index.py`(venv python)| 时点:周日(Weekday 0)3:30 | ExitTimeOut=1800

`trade-etf-track-index.timer`:
```ini
[Unit]
Description=Trade etf-track-index weekly Sun 03:30 (源 com.trade.etf-track-index)

[Timer]
OnCalendar=Sun *-*-* 03:30:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-etf-track-index.service`:
```ini
[Unit]
Description=Trade etf-track-index (源 com.trade.etf-track-index)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/fetch_etf_track_index.py
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/etf-track-index-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/etf-track-index-launchd.err
```

### 2.6-1 lof-track-index(周日 4:00)
- 脚本:`fetch_lof_track_index.py`(venv python)| 时点:周日(Weekday 0)4:00 | ExitTimeOut=1800
- 场内 LOF(16/15/501/502)跟踪指数入候选池;场外(00/01/02)排除(无 sina 场内行情且不进 etf_daily)

`trade-lof-track-index.timer`:
```ini
[Unit]
Description=Trade lof-track-index weekly Sun 04:00 (源 com.trade.lof-track-index)

[Timer]
OnCalendar=Sun *-*-* 04:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-lof-track-index.service`:
```ini
[Unit]
Description=Trade lof-track-index (源 com.trade.lof-track-index)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/fetch_lof_track_index.py
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=360
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/lof-track-index-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/lof-track-index-launchd.err
```

### 2.7 fapi-daily(18:10)
- 脚本:`fapi_daily_syn.sh`(源路径在 trade/scripts,单仓后同 /home/ubuntu/code/trade-data/scripts)| 时点:18:10 | ExitTimeOut=600
- env:仅 PATH + REPO(无 GIT_REPO、无 PURGE_SECRET)

`trade-fapi-daily.timer`:
```ini
[Unit]
Description=Trade fapi-daily daily 18:10 (源 com.trade.fapi-daily)

[Timer]
OnCalendar=*-*-* 18:10:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-fapi-daily.service`:
```ini
[Unit]
Description=Trade fapi-daily (源 com.trade.fapi-daily)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/fapi_daily_syn.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=1800
MemoryHigh=1.5G
MemoryMax=2G
MemorySwapMax=512M
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/fapi_daily_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/fapi_daily_launchd.err
```

### 2.8 futures-backfill(19:45 / 21:20)
- 脚本:`futures_backfill.sh` | ExitTimeOut=3600

`trade-futures-backfill.timer`:
```ini
[Unit]
Description=Trade futures-backfill 2 points (源 com.trade.futures-backfill)

[Timer]
OnCalendar=*-*-* 19:45:00
OnCalendar=*-*-* 21:20:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-futures-backfill.service`:
```ini
[Unit]
Description=Trade futures-backfill (源 com.trade.futures-backfill)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/futures_backfill.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=13380
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/futures_backfill_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/futures_backfill_launchd.err
```

### 2.9 gold-night(2:40 黄金夜盘)
- 脚本:`gold_night.sh` | ExitTimeOut=600

`trade-gold-night.timer`:
```ini
[Unit]
Description=Trade gold-night daily 02:40 (源 com.trade.gold-night)

[Timer]
OnCalendar=*-*-* 02:40:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-gold-night.service`:
```ini
[Unit]
Description=Trade gold-night (源 com.trade.gold-night)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/gold_night.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=3060
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/gold_night_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/gold_night_launchd.err
```

### 2.10 lhb-backfill(18:50 / 19:30 龙虎榜)
- 脚本:`lhb_backfill.sh` | ExitTimeOut=3600

`trade-lhb-backfill.timer`:
```ini
[Unit]
Description=Trade lhb-backfill 2 points (源 com.trade.lhb-backfill)

[Timer]
OnCalendar=*-*-* 18:50:00
OnCalendar=*-*-* 19:30:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-lhb-backfill.service`:
```ini
[Unit]
Description=Trade lhb-backfill (源 com.trade.lhb-backfill)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/lhb_backfill.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=18660
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/lhb_backfill_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/lhb_backfill_launchd.err
```

### 2.11 rzhb-backfill(8:00 融资融券)
- 脚本:`rzhb_backfill.sh` | ExitTimeOut=3600

`trade-rzhb-backfill.timer`:
```ini
[Unit]
Description=Trade rzhb-backfill 1 point (源 com.trade.rzhb-backfill)

[Timer]
OnCalendar=*-*-* 08:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-rzhb-backfill.service`:
```ini
[Unit]
Description=Trade rzhb-backfill (源 com.trade.rzhb-backfill)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/rzhb_backfill.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/rzhb_backfill_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/rzhb_backfill_launchd.err
```

### 2.12 turnover-backfill(周一~五 21:10)
- 脚本:`turnover_backfill.sh` | ExitTimeOut=300

`trade-turnover-backfill.timer`:
```ini
[Unit]
Description=Trade turnover-backfill Mon..Fri 21:10 (源 com.trade.turnover-backfill)

[Timer]
OnCalendar=Mon..Fri *-*-* 21:10:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-turnover-backfill.service`:
```ini
[Unit]
Description=Trade turnover-backfill (源 com.trade.turnover-backfill)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/turnover_backfill.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=19740
```

### 2.13 ab-direction-anchor(21:15)
- 脚本:`run_ab_direction_anchor.sh` | 时点:21:15
- env:全量注入 REPO/MAIN_REPO(= 数据目录)、GIT_REPO/TRADE_DIR(= 代码仓);源 plist 无 ExitTimeOut、无 WorkingDirectory(此处补 WorkingDirectory=/home/ubuntu/code/trade-data 数据目录 + TimeoutStartSec 保险,防 systemd 默认 90s 强杀;迁移批取 `900`,2026-09-16 #36 收口为 `600`)

`trade-ab-direction-anchor.timer`:
```ini
[Unit]
Description=Trade ab-direction-anchor daily 21:15 (源 com.trade.ab-direction-anchor)

[Timer]
OnCalendar=*-*-* 21:15:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-ab-direction-anchor.service`:
```ini
[Unit]
Description=Trade ab-direction-anchor (源 com.trade.ab-direction-anchor)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/run_ab_direction_anchor.sh
Environment=TRADE_DIR=/home/ubuntu/code/trade-data-signal
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/ab_direction_anchor.out.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/ab_direction_anchor.err.log
```

### 2.14 nextday-plan(周一~五 22:30 干跑)
- 脚本:`nextday_plan.sh` | ExitTimeOut=600

`trade-nextday-plan.timer`:
```ini
[Unit]
Description=Trade nextday-plan Mon..Fri 22:30 (源 com.trade.nextday-plan)

[Timer]
OnCalendar=Mon..Fri *-*-* 22:30:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-nextday-plan.service`:
```ini
[Unit]
Description=Trade nextday-plan (源 com.trade.nextday-plan)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/nextday_plan.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=960
```

### 2.14-1 nextday-gap-check(周一~五 9:26 伪跳空二次剔除)
- 脚本:`nextday_gap_check.sh` | ExitTimeOut=600(launchd 历史源值,已迁云;云上 service `TimeoutStartSec=1800` 见下)——内含开盘价就绪闸 + 跨 9:30 墙钟锚点重试 09:28/09:31/09:35/09:40,退避预算硬顶 900s < 1800s 墙留梯度(2026-10-13 跨窗口治本;原 60s×3/450s 见 2026-10-10 #246 B4-2)
- 说明:nextday-plan 22:30 生成次日计划时,当日计划的 T+1 开盘价尚未产生,生成器侧真校验(A1)跳过留兜底;本任务 9:26(集合竞价 9:25 结束后)拉 akshare 当日开盘价,对 buy_date==today 买入行做伪跳空二次剔除(gap=|开盘/信号日收盘-1|>0.20 剔除,与回测 `PSEUDO_GAP_EXCLUDE` 同式同阈值),剔除形态=steps 行 skipped + status_text「伪跳空剔除」+ nextday_plan.json 条目 gap_excluded:true。

`trade-nextday-gap-check.timer`:
```ini
[Unit]
Description=Trade nextday-gap-check Mon..Fri 09:26 (源 com.trade.nextday-gap-check)

[Timer]
OnCalendar=Mon..Fri *-*-* 09:26:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-nextday-gap-check.service`:
```ini
[Unit]
Description=Trade nextday-gap-check (源 com.trade.nextday-gap-check)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/nextday_gap_check.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=1800
```

### 2.15 s06-snapshot(周一~五 20:35)
- 脚本:`s06_snapshot.sh`(timeout 降级链阶段4 Linux 化)| ExitTimeOut=600(launchd 源值;云上 service `TimeoutStartSec` 见下)
- **超时梯度修正(2026-10-05,根因)**:内层 `s06_snapshot.sh` 有 6 次串行 `run_to` 调用(5 段代码,posrating 段双树跑 2 次)——gen 300 + check 300 + R2 上传 900 + posrating 300×2 + 快照上传 900 = **串行合计 3000s**。原云上 `TimeoutStartSec=600` **< 内层合计**无梯度:脚本跑到 R2 段未及内层 `run_to 900` 就先把 systemd 杀掉(退出码 143),「结束」行写不出、`notify`(脚本 L138)也发不出——即「告警与链路同亡」(#162 已把此病根的监控副作用兜底,schedule_monitor 判据见 `scripts/schedule_monitor.sh:427-431`)。修正 = 外层提到 **3300s**(= 内层串行合计 3000 + 300 余量,余量口径采研究者 2026-10-05 建议值,覆盖段间非上传耗时:双树 610KB 原子写×2 / posrating×2 / notify 子进程 / bash-python 启动),使每段 `run_to` 都先于 systemd 生效,脚本必能跑完并写「结束」行 + 发告警。**2026-10-22 再抬到 7020s(#258)**:E1 已把锁等待从步骤预算剥离(内层上界 6720 = 6 段 run_to 预算上调后的串行合计),外层须继续 ≥ 内层并留 300 余量 ⇒ 7020(= 6720 + 300),否则锁等待期仍可能被 systemd 先杀。**为何不是 1200(内层 900 + 300)**:R2 网障属**相关失败**——③`upload-data-files` 与 ④b`upload-kelly-snapshots` 同时吃满 900(sched 300+300+900+600+900=3000),外层 1200 仍会先杀 ⇒ 恰在**最需要告警**的场景丢 notify。同类梯度原则见 `memory watchdog-inner-timeout-no-gradient`(外层 > 内层留梯度)。

`trade-s06-snapshot.timer`:
```ini
[Unit]
Description=Trade s06-snapshot Mon..Fri 20:35 (源 com.trade.s06-snapshot)

[Timer]
OnCalendar=Mon..Fri *-*-* 20:35:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-s06-snapshot.service`:
```ini
[Unit]
Description=Trade s06-snapshot (源 com.trade.s06-snapshot)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/s06_snapshot.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=7020
```

### 2.16 check-data-gap(周一~五 22:35)
- 脚本:`check_data_gap_alerts.sh` | ExitTimeOut=600
- env:仅 PATH + REPO(无 GIT_REPO、无 PURGE_SECRET);stdout 落 `.out` 文件

`trade-check-data-gap.timer`:
```ini
[Unit]
Description=Trade check-data-gap Mon..Fri 22:35 (源 com.trade.check-data-gap)

[Timer]
OnCalendar=Mon..Fri *-*-* 22:35:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-check-data-gap.service`:
```ini
[Unit]
Description=Trade check-data-gap (源 com.trade.check-data-gap)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/check_data_gap_alerts.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/check_data_gap_launchd.out
StandardError=append:/home/ubuntu/code/trade-data/data/logs/check_data_gap_launchd.err
```

### 2.17 daily-brief(20:40,--multi)
- 脚本:`run_daily_brief.sh --multi`(deepseek 官方 API,§5.6 峰谷:20:40 低谷)| ExitTimeOut=900

`trade-daily-brief.timer`:
```ini
[Unit]
Description=Trade daily-brief daily 20:40 (源 com.trade.daily-brief)

[Timer]
OnCalendar=*-*-* 20:40:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-daily-brief.service`:
```ini
[Unit]
Description=Trade daily-brief --multi (源 com.trade.daily-brief)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/run_daily_brief.sh --multi
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=1740
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/daily_brief_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/daily_brief_launchd.err
```

### 2.18 daily-summary-supplement(20:25)
- 脚本:`daily_summary_email.py --mode supplement`(venv python)| ExitTimeOut=600

`trade-daily-summary-supplement.timer`:
```ini
[Unit]
Description=Trade daily-summary-supplement daily 20:25 (源 com.trade.daily-summary-supplement)

[Timer]
OnCalendar=*-*-* 20:25:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-daily-summary-supplement.service`:
```ini
[Unit]
Description=Trade daily-summary-supplement (源 com.trade.daily-summary-supplement)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/daily_summary_email.py --mode supplement
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/daily_summary_supplement_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/daily_summary_supplement_launchd.err
Environment=FX_ACTIVATION_ENABLED=1
```

### 2.19 brief-push(20:45)
- 脚本:`brief_push_wrapper.sh` | ExitTimeOut=300

`trade-brief-push.timer`:
```ini
[Unit]
Description=Trade brief-push daily 20:45 (源 com.trade.brief-push)

[Timer]
OnCalendar=*-*-* 20:45:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-brief-push.service`:
```ini
[Unit]
Description=Trade brief-push (源 com.trade.brief-push)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/brief_push_wrapper.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/brief_push_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/brief_push_launchd.err
```

### 2.20 fetch-news(每小时 :01 与 :31,共 48 次)
- 脚本:`fetch_news.py`(venv python)| 源 plist **无任何 env**(依赖系统默认 PATH),无 ExitTimeOut(此处补 TimeoutStartSec=600 保险,防 systemd 默认 90s 强杀)

`trade-fetch-news.timer`:
```ini
[Unit]
Description=Trade fetch-news hourly :01/:45 (源 com.trade.fetch-news)

[Timer]
OnCalendar=*-*-* *:01,45:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-fetch-news.service`:
```ini
[Unit]
Description=Trade fetch-news (源 com.trade.fetch-news)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/fetch_news.py
TimeoutStartSec=1080
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/fetch_news_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/fetch_news_launchd.err
```
> 注:源 plist 无 Environment=,沿用系统 PATH。stage4 若脚本内部调用 git/curl 等系统工具,确认在 /usr/bin 可见即可。

### 2.21 pf-score-daily(16:00 场外基金评分)
- 脚本:`pf_score_daily.sh` | ExitTimeOut=1800
- 日志:stdout/stderr 同一文件 `pf-score-daily-launchd.log`

`trade-pf-score-daily.timer`:
```ini
[Unit]
Description=Trade pf-score-daily daily 16:00 (源 com.trade.pf-score-daily)

[Timer]
OnCalendar=*-*-* 16:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-pf-score-daily.service`:
```ini
[Unit]
Description=Trade pf-score-daily (源 com.trade.pf-score-daily)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/pf_score_daily.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/pf-score-daily-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/pf-score-daily-launchd.log
```

### 2.22 pf-score-weekly(周日 3:17)
- 脚本:`pf_score_weekly.sh` | ExitTimeOut=14400 | stdout/stderr 同文件

`trade-pf-score-weekly.timer`:
```ini
[Unit]
Description=Trade pf-score-weekly Sun 03:17 (源 com.trade.pf-score-weekly)

[Timer]
OnCalendar=Sun *-*-* 03:17:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-pf-score-weekly.service`:
```ini
[Unit]
Description=Trade pf-score-weekly (源 com.trade.pf-score-weekly)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/pf_score_weekly.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=4140
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/pf-score-weekly-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/pf-score-weekly-launchd.log
```

### 2.23 pf-stage0-nav(周五 1:43)
- 脚本:`stage0_nav.sh` | ExitTimeOut=21600 | stdout/stderr 同文件

`trade-pf-stage0-nav.timer`:
```ini
[Unit]
Description=Trade pf-stage0-nav Fri 01:43 (源 com.trade.pf-stage0-nav)

[Timer]
OnCalendar=Fri *-*-* 01:43:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-pf-stage0-nav.service`:
```ini
[Unit]
Description=Trade pf-stage0-nav (源 com.trade.pf-stage0-nav)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/stage0_nav.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=3600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/stage0-nav-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/stage0-nav-launchd.log
```

### 2.24 pf-stage0-overview(周日 2:17)
- 脚本:`stage0_overview.sh` | ExitTimeOut=25200 | stdout/stderr 同文件

`trade-pf-stage0-overview.timer`:
```ini
[Unit]
Description=Trade pf-stage0-overview Sun 02:17 (源 com.trade.pf-stage0-overview)

[Timer]
OnCalendar=Sun *-*-* 02:17:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-pf-stage0-overview.service`:
```ini
[Unit]
Description=Trade pf-stage0-overview (源 com.trade.pf-stage0-overview)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/stage0_overview.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=26820
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/stage0-overview-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/stage0-overview-launchd.log
```

### 2.25 pf-stage0-risk(每月 15 日 2:33)
- 脚本:`stage0_risk.sh` | ExitTimeOut=18000 | stdout/stderr 同文件

`trade-pf-stage0-risk.timer`:
```ini
[Unit]
Description=Trade pf-stage0-risk monthly 15th 02:33 (源 com.trade.pf-stage0-risk)

[Timer]
OnCalendar=*-*-15 02:33:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-pf-stage0-risk.service`:
```ini
[Unit]
Description=Trade pf-stage0-risk (源 com.trade.pf-stage0-risk)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/stage0_risk.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=32400
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/stage0-risk-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/stage0-risk-launchd.log
```

### 2.26 pf-stage0-manager(每月 1 日 2:47)
- 脚本:`stage0_manager.sh` | ExitTimeOut=12600 | stdout/stderr 同文件

`trade-pf-stage0-manager.timer`:
```ini
[Unit]
Description=Trade pf-stage0-manager monthly 1st 02:47 (源 com.trade.pf-stage0-manager)

[Timer]
OnCalendar=*-*-01 02:47:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-pf-stage0-manager.service`:
```ini
[Unit]
Description=Trade pf-stage0-manager (源 com.trade.pf-stage0-manager)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/stage0_manager.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=21600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/stage0-manager-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/stage0-manager-launchd.log
```

### 2.27 public-fund-daily(16:20 / 17:00)
- 脚本:`public_fund_daily.sh` | ExitTimeOut=300

`trade-public-fund-daily.timer`:
```ini
[Unit]
Description=Trade public-fund-daily 2 points (源 com.trade.public-fund-daily)

[Timer]
OnCalendar=*-*-* 16:20:00
OnCalendar=*-*-* 17:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-public-fund-daily.service`:
```ini
[Unit]
Description=Trade public-fund-daily (源 com.trade.public-fund-daily)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=OPS_DELIVERY_EVIDENCE_ENABLED=1
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/public_fund_daily.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
# 2100s(35min) = 内层最坏和 1817s(采集300+export600+杀宽限2+nav_bucket300+等锁420+其余195) + 283s 梯度；16:20 档 → 16:55 结束(早于 17:00 档 5min)，17:00 档 → 17:35 结束(早于 17:50 全量链 15min)。见 docs/ops/pf-daily-timeout-rca-20261029.md
TimeoutStartSec=2100
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/public_fund_daily_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/public_fund_daily_launchd.err
```

### 2.28 public-fund-estimation —— 已退役 2026-12-25(#437b,保留占位不再生成)
> **已退役 2026-12-25(#437b 用户拍板)**:上游天天基金实时估值 `fund_value_estimation_em` 2026-09 产品级下线,
> 该任务每天 4 次 exit=0 但写 0 行、前端/导出零消费。
> **代码侧退役(本 commit 已完成)**:本段已从生成源移除该对 unit,不再出现在 `gen_systemd_units` 解析结果 /
> `systemd-units-cloud-snapshot.txt` / `gen_schedule_stats.UNIT_REGISTRY`(=「应存在」清单 47→46);
> 退役登记见 `gen_schedule_stats.RETIRED_UNITS`。脚本 `scripts/public_fund_estimation.sh` 与采集函数
> `public_fund.fetch_estimation()` 保留供 git 回滚;数据表 `fund_estimation_nav`(双端 0 行)不 DROP,
> 备份见 `~/backups/fund_estimation_nav_20261225.sql`(本机 md5 9358fbe2… / 云上 574353ac…)。
> **云上 unit 停用 = 待主控执行**(截至本 commit,云上实测 `trade-public-fund-estimation.timer` 仍 enabled/active)。
>
> **停用手法(必做;只 disable 不删文件 ⇒ 漂移闸门按文件存在性永远报「真实侧多」)**:
> ```
> sudo mkdir -p /home/ubuntu/backups/systemd-units-20261225 && sudo cp -p /etc/systemd/system/trade-public-fund-estimation.* /home/ubuntu/backups/systemd-units-20261225/
> sudo systemctl disable --now trade-public-fund-estimation.timer
> sudo systemctl stop trade-public-fund-estimation.service 2>/dev/null || true
> sudo rm -f /etc/systemd/system/trade-public-fund-estimation.timer /etc/systemd/system/trade-public-fund-estimation.service /etc/systemd/system/trade-public-fund-estimation.service.bak-20260916
> sudo systemctl daemon-reload && sudo systemctl reset-failed
> systemctl list-unit-files --no-legend | grep -i estimation || echo "已清空"   # 期望无输出
> ```
> **回滚重装**:unit 文件内容 = 本段 git 历史渲染(与云上现文件逐字节 md5 一致),可
> `git show <退役前commit>:docs/deploy/systemd-units-20260912.md`(§2.28 两 ini 块)重渲染回写
> `/etc/systemd/system/` + `daemon-reload` + `systemctl enable --now trade-public-fund-estimation.timer`;
> 或直接拷回 `/home/ubuntu/backups/systemd-units-20261225/` 下备份。

### 2.29 public-fund-full(22:00)
- 脚本:`public_fund_full.sh` | ExitTimeOut=21600

`trade-public-fund-full.timer`:
```ini
[Unit]
Description=Trade public-fund-full daily 22:00 (源 com.trade.public-fund-full)

[Timer]
OnCalendar=*-*-* 22:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-public-fund-full.service`:
```ini
[Unit]
Description=Trade public-fund-full (源 com.trade.public-fund-full)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/public_fund_full.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=22680
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/public_fund_full_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/public_fund_full_launchd.err
```

### 2.30 public-fund-quarterly(3:00 / 4:00 / 7:00)
- 脚本:`public_fund_quarterly.sh` | ExitTimeOut=3600

`trade-public-fund-quarterly.timer`:
```ini
[Unit]
Description=Trade public-fund-quarterly 3 points (源 com.trade.public-fund-quarterly)

[Timer]
OnCalendar=*-*-* 03:00:00
OnCalendar=*-*-* 04:00:00
OnCalendar=*-*-* 07:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-public-fund-quarterly.service`:
```ini
[Unit]
Description=Trade public-fund-quarterly (源 com.trade.public-fund-quarterly)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/public_fund_quarterly.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=7200
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/public_fund_quarterly_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/public_fund_quarterly_launchd.err
```

### 2.31 overfit-monitor(周一~五 21:40)
- 脚本:`overfit_monitor.sh` | ExitTimeOut=900
- **TimeoutStartSec=1920s(2026-10-31 修,台账 L55 / #364 同类)**:内层=对 `upload_r2.py` 的
  subprocess 预算 900s + `--skip-if-locked` 等锁重试 60s = 960s;内层 R2 单请求 HTTP 超时 600s。
  旧外层 360s 与内层 960s **倒置**(每天打「本层 R2 上传超时 900s >= 外层 systemd 墙 360s」并被迫
  收到 60s,上传易被 systemd 抢杀)。按最坏路径 960×2=1920 定外层,留足梯度;实测单次 100~192s
  (10-15~10-30 云上日志),1920s 上限只兜挂死,不影响正常跑。

`trade-overfit-monitor.timer`:
```ini
[Unit]
Description=Trade overfit-monitor Mon..Fri 21:40 (源 com.trade.overfit-monitor)

[Timer]
OnCalendar=Mon..Fri *-*-* 21:40:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-overfit-monitor.service`:
```ini
[Unit]
Description=Trade overfit-monitor (源 com.trade.overfit-monitor)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/overfit_monitor.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=3000
```

### 2.32 lab-auto(19:00 lab 页数据)
- 脚本:`update_lab.sh` | ExitTimeOut=7200 | 日志名 `update_lab_launchd.*`

`trade-lab-auto.timer`:
```ini
[Unit]
Description=Trade lab-auto daily 19:00 (源 com.trade.lab-auto)

[Timer]
OnCalendar=*-*-* 19:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-lab-auto.service`:
```ini
[Unit]
Description=Trade lab-auto (源 com.trade.lab-auto)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/update_lab.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=6540
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/update_lab_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/update_lab_launchd.err
```

### 2.33 us-stock-morning(5:00 美股早盘)
- 脚本:`us_stock_morning.sh` | ExitTimeOut=1800

`trade-us-stock-morning.timer`:
```ini
[Unit]
Description=Trade us-stock-morning daily 05:00 (源 com.trade.us-stock-morning)

[Timer]
OnCalendar=*-*-* 05:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-us-stock-morning.service`:
```ini
[Unit]
Description=Trade us-stock-morning (源 com.trade.us-stock-morning)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/us_stock_morning.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=14340
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/us_stock_morning_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/us_stock_morning_launchd.err
```

### 2.34 self-heal(每 15 分 :07/:22/:37/:52)
- 脚本:`self_heal.sh`(源脚本依赖 launchctl state,阶段4 改 systemctl is-active/is-failed 或首期删检查)| ExitTimeOut=1800

`trade-self-heal.timer`:
```ini
[Unit]
Description=Trade self-heal every 15min :07/:22/:37/:52 (源 com.trade.self-heal)

[Timer]
OnCalendar=*-*-* *:07,22,37,52:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-self-heal.service`:
```ini
[Unit]
Description=Trade self-heal (源 com.trade.self-heal)

[Service]
User=ubuntu
Type=oneshot
KillMode=process
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/self_heal.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/self_heal_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/self_heal_launchd.err
```

### 2.35 schedule-monitor(每 15 分 :00/:15/:30/:45)
- 脚本:`schedule_monitor.sh`(源脚本 launchctl 加载检查需阶段4 Linux 适配)| ExitTimeOut=600
- **LoadCredential(2026-11-18 追加)**:走势上报 POST `/api/ops/alert-daily` 需要 ingest 令牌。源 token 是 `root:root 0600`（DEPLOY.md §5.2），本服务 `User=ubuntu` 直接读会 PermissionError（审查 P0-2）。按 `trade-ops-monitor.service` 同款做法加 `LoadCredential=ops_ingest_token:/etc/trade-ops-monitor/ingest.token`，由 systemd 管理器复制到仅本服务可读的 `${CREDENTIALS_DIRECTORY}/ops_ingest_token`；`schedule_monitor.sh` 优先读该路径（显式 `OPS_INGEST_TOKEN_FILE` 仍可覆盖，供测试/排查）。源 token 不存在时 LoadCredential 会让 service 启动失败，因此 token 文件必须先按 DEPLOY.md §5.2 安装好。

`trade-schedule-monitor.timer`:
```ini
[Unit]
Description=Trade schedule-monitor every 15min :00/:15/:30/:45 (源 com.trade.schedule-monitor)

[Timer]
OnCalendar=*-*-* *:00,15,30,45:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-schedule-monitor.service`:
```ini
[Unit]
Description=Trade schedule-monitor (源 com.trade.schedule-monitor)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/schedule_monitor.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
LoadCredential=ops_ingest_token:/etc/trade-ops-monitor/ingest.token
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/schedule_monitor_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/schedule_monitor_launchd.err
```

### 2.36 check-monitor-heartbeat(每 15 分 :11/:26/:41/:56,P0-1 心跳消费方)
> 追加于 2026-10-03:本任务是 check_monitor_heartbeat.py(alertchain-hardening-20261003 批 D3 §6 P0-1)的**调度器挂载**,非迁移批新增(无 launchd 源)。服务端逻辑一行不改,挂载方式=读心跳文件 mtime,缺失或 >30min(2 轮)→ notify --severe --dedup-key schedule_monitor_heartbeat --dedup-window 3600 告警。
> - script:`check_monitor_heartbeat.py`(venv python,**需主控 merge 后在云上 git pull 才存在**)
> - 时点依据:与 schedule-monitor(:00/:15/:30/:45)、self-heal(:07/:22/:37/:52)、fetch-news(*:01/:45)全错开,且组内均匀 15min
> - **顺序坑根治**:service 含 `ConditionPathExists=`——脚本未 merge 到位时 timer 触发 service 直接 skip(不算 failed),不惊动 schedule_monitor 显式列表检查;到位后自动生效

`trade-check-monitor-heartbeat.timer`:
```ini
[Unit]
Description=Trade check-monitor-heartbeat every 15min :11/:26/:41/:56 (P0-1 心跳消费方)

[Timer]
OnCalendar=*-*-* *:11,26,41,56:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-check-monitor-heartbeat.service`:
```ini
[Unit]
Description=Trade check-monitor-heartbeat (P0-1 schedule-monitor 心跳消费方)
ConditionPathExists=/home/ubuntu/code/trade-data/scripts/check_monitor_heartbeat.py

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/check_monitor_heartbeat.py
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/check_monitor_heartbeat_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/check_monitor_heartbeat_launchd.err
```
> ⚠️ append 例外约定:本 service 不是 shell 型(脚本不自己写同名 `*_launchd.log`,只 print stderr),无双 open 冲突;脚本日志全靠 systemd append 产生,保留 append 勿去(与 schedule-monitor/self-heal 同类)。脚本 print stderr 是诊断信息(OK/异常时点),notify 告警走独立通道(latest.md/email/feishu),本文件不重复登记。

## 3. 飞书常驻 listener(已拍板不迁)

决策(2026-09-12 用户拍板):feishu-listener **留本机不迁**。理由:飞书 WS 长连接的产出是 `append_todo_to_tasks` 落盘 TASKS.md,给本机 Claude 主控读需求清单,本质是"给本机 Claude 收需求"的入口,云上无 Claude Code 即无意义。云上需要"发飞书抄送通知"的能力由 `notify.py`(config/feishu.json + lark-oapi,已随迁)覆盖。

## 4. backup_db 独立 timer(21:00)

- 源:本机无独立 launchd 任务,由 `update_all.sh` L357 内嵌调用 `bash "$REPO/scripts/backup_db.sh"`。
- 改法(inventory §4.3):独立 systemd timer 21:00(update-all 17:50 完成后 DB 最新);阶段4 删 update_all.sh L357 段,备份单点管理。
- 参数:`REPO=/home/ubuntu/code/trade-data`(Environment 注入,一行不改脚本默认值);`RETAIN_DAYS=7`(脚本 L23 默认 14 → 注入 7,改后 7 天约 2.1G)。

`trade-backup-db.timer`:
```ini
[Unit]
Description=Trade backup_db daily 21:00 (从 update_all.sh 内嵌拆出)

[Timer]
OnCalendar=*-*-* 21:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-backup-db.service`:
```ini
[Unit]
Description=Trade backup_db (sqlite .backup 热备 + 推 R2 signal-backup + verify)

[Service]
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/backup_db.sh
Environment=RETAIN_DAYS=7
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=12600
```
> 注:backup_db.sh 自身写 `$LOG`(data/logs 下)并 `notify.py --severe` 告警,stdout/stderr 走 journal 即可;如要保留文件可加 `StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/backup_db_systemd.log`。

## 5. 不迁(本机 Claude 开发环境专属,5 个)

| 任务 | 源 plist | 判定 | 理由 |
|---|---|---|---|
| thinking-proxy | com.trade.thinking-proxy(scripts/ 下) | 不迁 | 商汤 5-7 把 key 轮换代理(127.0.0.1:8899),只服务本机 Claude Code 的 ANTHROPIC_BASE_URL;服务器不跑 Claude Code 即无用 |
| sensenova-healthcheck | com.trade.sensenova-healthcheck | 不迁 | 每 5 分 GET 127.0.0.1:8899/healthz;代理不迁则无监控对象 |
| agent-inbox-watcher | com.trade.agent-inbox-watcher | 不迁 | 轮询 Claude/codex inbox,env 依赖 CLAUDE_BIN/CODEX_BIN(nvm 路径)+ KeepAlive |
| token-cache-stats | com.trade.token-cache-stats | 不迁 | Claude token 缓存统计(23:30) |
| com.claude.self-backup | com.claude.self-backup | 不迁(或改法) | 备份 ~/.claude memory/skills 到 R2 claude-backup/,纯本机 Claude 环境;服务器也跑 Claude Code 才迁 |

## 6. plist 存在但未加载(不迁)

| 任务 | 源 plist | 说明 |
|---|---|---|
| codex-watcher | com.trade.codex-watcher(LaunchAgents 残留) | launchctl list 无此 label,历史遗留 |
| monitor-72h | com.trade.monitor-72h(LaunchAgents 残留) | 同上 |
| sentiment | com.trade.sentiment(launchd/ 目录) | 同上,历史遗留(旧 scheduler 入口) |

### 2.37 r2-consistency(每日 23:20,#160 §22 三站一致性巡检)
> 追加于 2026-10-05:本任务是 `check_r2_consistency.sh`(包装既有 `check_r2_consistency.py`,D5 P0-1 / #160)的**调度器挂载**,非迁移批新增(无 launchd 源)。此前该审计器全仓无调度点(§22 HTTP 层一致性零自动校验)。判定=三站(R2直链(ssd) / CF r2-proxy(ss/r2) / 主站同源(ss/data))两两互比 9 个核心产物;局部 local 源树差异只打 `[INFO]`、不进 rc 不发告警(#279 方案 A,2026-10-22);三站不一致或某站 404/读取失败 rc!=0 → notify --severe --dedup-key r2_consistency_fail --dedup-window 21600。**仅告警不阻断**(不在任何推送链上)。
> - script:`check_r2_consistency.sh` → `check_r2_consistency.py`(**需主控 merge 后在云上 git pull 才存在**)
> - 时点依据(§14):23:20 在 23:00 安全窗口内、当日晚链终态后(overfit 21:40 / public-fund-full 22:00 / nextday-plan 22:30 / check-data-gap 22:35);23 点档无其他 trade timer,已避开 hdszf cron(:07/:37)
> - 每日跑**不限交易日**:「各源一致」是不变量,周末被外部覆盖同样要抓 → timer `*-*-*`(非 Mon..Fri)
> - **顺序坑根治**:service 含 `ConditionPathExists=`——脚本未 merge 到位时 timer 触发 service 直接 skip(不算 failed);到位后自动生效(同 heartbeat 先例)
> - **无 StandardOutput append**:本脚本自己写同名 `r2_consistency_launchd.log`,按 §1.4 例外条款(2026-09-15 root 属主冲突根治)刻意不设 append,日志走 journal
> - **超时梯度**:外层 `TimeoutStartSec=1600` > 内层 `run_to 1500`,留 100s 梯度防 systemd SIGKILL 打断 wrapper 的「结束」日志行 → schedule_monitor 漏跑检查误判 runaway(2026-10-22 注:原写在 ini 块内注释,云上实际文件无该注释,为过 main-merge 7.8 生成源一致性闸门,注释知识移入本说明段)
> - **预算复算(2026-10-27)**:旧 `run_to 900` / 外层 `960` 结构性不够 —— 26 URL × 每源 2 次尝试(`range(2)`)× 单次 `TIMEOUT=25` ≈ **1300s**(加每次失败 2s 退避上界 ≈1352s)> 900s;10-26 23:20 那轮实测 **904s 被杀**(`status=124`,CPU 仅 5.4s/904s = 全程等 I/O,非算力)。故内层抬 **1500s**、外层抬 **1600s**;同时 python 调用加 `-u` 关缓冲,超时被 SIGTERM 杀掉时已打印的行已落日志(能看出卡在哪个 URL)。

`trade-r2-consistency.timer`:
```ini
[Unit]
Description=Trade r2-consistency daily 23:20 (#160 §22 三站一致性)

[Timer]
OnCalendar=*-*-* 23:20:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-r2-consistency.service`:
```ini
[Unit]
Description=Trade r2-consistency (#160 §22 三站一致性巡检)
ConditionPathExists=/home/ubuntu/code/trade-data/scripts/check_r2_consistency.sh

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/check_r2_consistency.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=1800
```

### 2.38 cloud-unit-patrol(每日 8:27,#191 云上 unit 直连巡检)
> 追加于 2026-10-05:本任务是 `cloud_unit_patrol.sh`(包装既有 `systemd_timeout_gradient_audit.py --check-snapshot`,#191 云上 unit 直连 vs 仓库快照巡检)的**调度器挂载**,非迁移批新增(无 launchd 源)。消 #189 main-merge 7.8 闸门的「快照陈旧」窗口 —— 7.8 只保证「doc §2 == 快照」,**不保证「快照 == 云上当前 unit」**;云上手改 unit 却没刷快照时闸门照样绿 ⇒ 之后重跑 `gen_systemd_units` 仍可能把 doc 旧值装回云上(#36 病根只是被关进「快照陈旧」窗口)。本巡检**直连 `/etc/systemd/system/trade-*.{service,timer}` 真文件** → 与仓库快照 `docs/deploy/systemd-units-cloud-snapshot.txt` 逐字段全量比对 → 漂移即 `notify --severe --dedup-key cloud_unit_patrol_drift --dedup-window 21600`。**仅告警不改生产**(不改 unit / 不 enable/disable / 不 git push;§8:main 只走 main-merge.sh);漂移=人工事件:云上手改有误→回滚该 unit,有意改→刷新快照+对齐 doc §2 走 merge。
> - script:`cloud_unit_patrol.sh` → `systemd_timeout_gradient_audit.py --check-snapshot`(**需主控 merge 后在云上 git pull 才存在**)
> - 时点依据(§14):08:27 在盘前闲时,避开盘后 15:35/16:00/17:50/20:35/22:00 与盘中 09:30-15:30;08 点档无其他 trade timer(最近 rzhb-backfill 08:00),避开 check-monitor-heartbeat 的 :11/:26/:41/:56 分钟位
> - 每日跑**不限交易日**:「快照==云上」是不变量,周末手改同样要抓 → timer `*-*-*`(非 Mon..Fri)
> - **顺序坑根治**:service 含 `ConditionPathExists=`——脚本未 merge 到位时 timer 触发 service 直接 skip(不算 failed);到位后自动生效(同 heartbeat / r2-consistency 先例)
> - **无 StandardOutput append**:本脚本自己 `>> data/logs/cloud_unit_patrol_launchd.log`(固定名),按 §1.4 例外条款刻意不设 append,日志走 journal 默认(与 §1.4 例外注的 shell 型同类,追加后共 **7 个**)

`trade-cloud-unit-patrol.timer`:
```ini
[Unit]
Description=Trade cloud-unit-patrol daily 08:27 (#191 云上 unit 直连巡检)

[Timer]
OnCalendar=*-*-* 08:27:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-cloud-unit-patrol.service`:
```ini
[Unit]
Description=Trade cloud-unit-patrol (#191 云上 unit 直连 vs 仓库快照漂移巡检)
ConditionPathExists=/home/ubuntu/code/trade-data/scripts/cloud_unit_patrol.sh

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/cloud_unit_patrol.sh
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
# 外层 600 > 内层(读 ~80 个小 unit 文件 + python 比对,秒级;外层即唯一看门狗,留梯度)
TimeoutStartSec=600
```

### 2.39 alert-weekly-review(周一 8:20,#264 告警周度 review)

> 追加于 2026-10-16:本任务是 `alert_weekly_review.py`(#264 包3「治理」件F 的周度防复发工具)的**调度器挂载**,非迁移批新增(无 launchd 源)。对齐 L45 教训「生成→定时挂载→机检→过期告警」四件 —— 本 unit 补「定时挂载」 + 纳入 WATCHMAN(第 4 件「过期告警」落点,见下)。工具做**只读**周度复核:①top-talkers(近 N 天实发告警按 source/subject 排序)②tier/重复率 ③被吞条目找回核对(alert_daily.json `merged_in_digest`)④四元组缺失扫描(`--check-four-tuple`:静态扫 scripts/ 下**调 notify.py** 的脚本,列缺 `--tier/--severe` / 缺 `--dedup-key` / `--dedup-window 0`(关死抑制=违规),对齐 `docs/ops/alert-checker-registry-20261015.md`)。**零外发**(不碰通知链路,§18 L48 精神:脚本无任何 notify/smtp/requests import,`notify.py` 仅作静态扫描目标串);产出=stdout 报告,人工读 `data/logs/alert-weekly-review-launchd.log`;台账读云上 `data/alerts/alert_ledger.jsonl`(缺省候选=两树绝对路径,不依赖 REPO env)。
> - script:`alert_weekly_review.py --check-four-tuple`
> - 时点依据(§14):周一 08:20 盘前闲时,避开盘后 15:35/16:00/17:50/20:35/22:00 与盘中 09:30-15:30;08 点档最近的其他 trade timer = rzhb-backfill(08:00)/ cloud-unit-patrol(08:27),均不撞
> - 每周跑(周一):周度复核节奏;`Persistent=true` 保证宕机错过周一后补跑
> - **纳入 WATCHMAN_UNITS**(`alert_denoise_rules.WATCHMAN_UNITS`):本工具属「无数据产物可反证其存活的巡检/监控类调度器」——停了没有任何数据会变旧(§WATCHMAN 收录边界),须靠 `check_failed_units.py` ② 的「巡检者自身存活」层直接看 timer 活性;其触发 .service 的 ExecStart 脚本存在性由 ②b 层兜(脚本被删=静默跳过,须能发现)
> - **保留 systemd append 日志**:脚本是纯 python,自己不写同名 `*_launchd.log`(无双 open 冲突),日志全靠 systemd append 产生(与 etf-track-index 同类,非 §1.4 的 7 个 shell 型例外)

`trade-alert-weekly-review.timer`:
```ini
[Unit]
Description=Trade alert-weekly-review weekly Mon 08:20 (#264 告警周度 review)

[Timer]
OnCalendar=Mon *-*-* 08:20:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-alert-weekly-review.service`:
```ini
[Unit]
Description=Trade alert-weekly-review (#264 告警周度 review:top-talkers+四元组扫描)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/alert_weekly_review.py --check-four-tuple
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
EnvironmentFile=/home/ubuntu/code/trade-data/.env
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/alert-weekly-review-launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/alert-weekly-review-launchd.err
```

### 2.40 freeze-orphan-cleanup(每日 21:50,dry-run,#124)

> 追加于 2026-10-22(#258 云上批,用户当场授权):本任务是 `signal_kelly_freeze_cleanup.py`(#124 孤儿冻结清理,实施 + 独立审查 PASS 见 `docs/ops/124-freeze-orphan-cleanup-20261001.md`)的**调度器挂载**,非迁移批新增(无 launchd 源)。对齐 L45 教训四件本 unit 补「定时挂载」。**首月 dry-run 不加 `--commit`**:脚本默认只报告不删除(`--commit` 才真删),`--commit` 的启用须另经用户拍板(审查报告 §8 建议)。
> - script:`signal_kelly_freeze_cleanup.py --db data/sentiment.db`(**不带 --commit**)
> - 时点依据(§14):每日 21:50 盘后,收盘 signal_daily 定稿后;避开 17:50 update-all / 20:35 s06-snapshot / 22:00 public-fund-full 与 22:35 check-data-gap,21:50 无其他 trade timer
> - `Persistent=true` 保证宕机错过当日补跑
> - 读 `data/signal_kelly_etf_freeze.json` + `data/sentiment.db`,dry-run 零写入(不删键、不写冻结表);仅 systemd append 日志留报告
> - 云上首次实跑(2026-10-22 00:15,手动 start 验证 unit 可跑通):`[dry-run] 将删除 28 键, 未执行`,err 空

`trade-freeze-orphan-cleanup.timer`:
```ini
[Unit]
Description=Trade freeze-orphan-cleanup daily 21:50 dry-run (源 #124)

[Timer]
OnCalendar=*-*-* 21:50:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-freeze-orphan-cleanup.service`:
```ini
[Unit]
Description=Trade freeze-orphan-cleanup daily 21:50 dry-run (源 #124)

[Service]
User=ubuntu
Type=oneshot
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/signal_kelly_freeze_cleanup.py --db /home/ubuntu/code/trade-data/data/sentiment.db
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
TimeoutStartSec=600
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/freeze_cleanup_launchd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/freeze_cleanup_launchd.err
```

### 2.41 fof-nav-collect(每日 21:10,recent 相位,#333 批1 FOF/QDII 净值止漏)

> 追加于 2026-11-02(#333 批1,用户 2026-11-01 拍板方案 A 独立采集器走历史 API 止漏):非迁移批新增(无 launchd 源)。生成源模板见 `docs/ops/333-systemd-unit-template.md`,四副本纪律 L54/L55。
> **2026-11-17 相位拆分(用户拍板 A+B,依据 `/tmp/fof-budget-rca-20261117.md`)**:21:10 单元只跑 recent 增量扫(硬承诺 T-1 新鲜度,预算耗尽仍 rc=1),回补改由 21:22 的 `trade-fof-nav-backfill` 单元独立预算跑(见 §2.41b)。
> - script:`scripts/run_fof_nav_collect.sh`(交易日闸门 `is_trading_day` + `run_to 480` + STAMP 日志 `data/logs/fof_nav_collect_*.log`)→ 调 `python -m scripts.collect_fof_nav --phase recent`(只补 NULL,幂等不覆盖)
> - 时点依据(§14):每日 21:10 盘后;21:00 backup-db 写 sentiment.db、21:10 turnover-backfill 写 sentiment.db、21:15 ab-direction-anchor 写 sentiment.db——均不撞 public_fund.db(本任务唯一写入对象);public_fund.db 写入任务(2026-11-02 云上 `systemctl cat` 实查):`trade-public-fund-daily.timer` 16:20+17:00(写 fund_daily_nav 净值表)、`trade-public-fund-full.timer` 22:00、`trade-public-fund-quarterly.timer` 03:00/04:00/07:00;21:10 无重叠(注:`trade-public-fund-estimation.timer` 10:00/11:00/13:30/14:30 已于 2026-12-25 #437b 退役停用,不再写 fund_estimation_nav)
> - `Persistent=true` 保证宕机错过当日补跑;宕机跨日补跑若落在非交易日会被 `is_trading_day` 闸门拦住,靠 `--days 7` 默认窗口在下个交易日自然拾回(只补 NULL,幂等)
> - 预算(内外层成对 L55,按相位拆分后最坏路径复算):recent 相位只扫一轮 500 只增量窗口,代码内预算 `PHASE_BUDGET_CAPS['recent']=200s`;内层 `run_to 480`(余量 280s);外层 `TimeoutStartSec=600`(梯度 120s,外>内留梯度)。回补预算见 §2.41b(内 600/run_to 720/外 900)。
> - 云上首次部署(2026-11-02):`systemctl show -p TimeoutStartUSec`=`15min`、is-enabled=enabled、next=21:10;手动小样 `--limit 5 --days 5` written=8(冲突 no-op,5 只 nulls=0 无 NULL 可补)、0 覆盖(60 行 presnap 逐位零覆盖、计数/max_date 不变)

`trade-fof-nav-collect.timer`:
```ini
[Unit]
Description=Trade FOF/QDII nav collect daily 21:10

[Timer]
OnCalendar=*-*-* 21:10:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-fof-nav-collect.service`:
```ini
[Unit]
Description=Trade FOF/QDII net-value collector (#333 batch1, 源 com.trade.fof-nav-collect)
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=OPS_DELIVERY_EVIDENCE_ENABLED=1
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/run_fof_nav_collect.sh
TimeoutStartSec=600
```

### 2.41b fof-nav-backfill(每日 21:22,#333 回补相位,21:35 墙钟软截止)

> 追加于 2026-11-17(相位拆分 A+B,依据 `/tmp/fof-budget-rca-20261117.md`;与 §2.41 共用同一把 FOF 锁与同一个轮转进度文件)。
> - **时点选择**:原定 21:20 与 `trade-futures-backfill.timer` 第二次触发(19:45/21:20)同分钟。两者写不同库(futures→sentiment.db,本任务→public_fund.db)、不共享锁,但同为重网络任务,同分钟起跑会让 systemd 启动顺序不确定并叠加网络压力 ⇒ **顺延 2 分钟到 21:22**。21:10 recent 相位最坏 480s 内结束(21:18),锁在 21:22 前已释放;21:22 → 硬截止 21:35 余量 780s ≥ 代码内预算 600s + 启动开销。
> - script:`scripts/run_fof_nav_backfill.sh`(`run_to 720` + 日志 `data/logs/fof_nav_backfill_*.log`)→ 调 `python -m scripts.collect_fof_nav --phase backfill --deadline-at 21:35`
> - **软完成语义**:到 21:35 墙钟软截止 ⇒ 打印 `backfill_not_attempted=N` 并以 **rc=0** 结束(不是故障;欠账由优先队列下一轮先补),收据 `run_status=soft_complete`。**锁被占 ⇒ exit 3**(真故障可见,不许静默 return 0)。
> - **为什么 21:35 必须收尾**:22:00 起的 `trade-public-fund-full` 会持 public_fund 锁至 ~23:17(见 `docs/ops/alert-noise-rca-*` 同批记录),21:35 软截止留出充分间隔,不与它抢锁。
> - 预算(内外层成对 L55):代码内 `PHASE_BUDGET_CAPS['backfill']=600s`;内层 `run_to 720`(余量 120s);外层 `TimeoutStartSec=900`(梯度 180s);且 21:35 墙钟软截止(约 780s)早于 900s 硬杀 ⇒ 到点先软停打印摘要,不会被 systemd 静默杀掉。

`trade-fof-nav-backfill.timer`:
```ini
[Unit]
Description=Trade FOF/QDII nav backfill daily 21:22 (soft stop 21:35)

[Timer]
OnCalendar=*-*-* 21:22:00
Persistent=true

[Install]
WantedBy=timers.target
```

`trade-fof-nav-backfill.service`:
```ini
[Unit]
Description=Trade FOF/QDII net-value backfill (#333, soft stop 21:35)
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=OPS_DELIVERY_EVIDENCE_ENABLED=1
ExecStart=/bin/bash /home/ubuntu/code/trade-data/scripts/run_fof_nav_backfill.sh
TimeoutStartSec=900
```

### 2.42 ops-monitor(每 5 分钟,独立运行架构监测控制面)

> 2026-11-07 新增源码登记,不表示已在云上安装或启用。运行态证据与业务健康分开判断,
> 采集/推送契约见 `ops/monitoring/contract.md`。此节 ini 是 canonical 唯一源;
> `gen_systemd_units.py` 从本文件生成,`ops/monitoring/install/` 两份安装副本由
> `scripts/tests/test_ops_monitor_registry.py` 逐字节校验,修改任一侧必须同步另一侧。
> 当前源码共 **111 unit = 52 service + 59 timer**(含 §2.44 云上专属 sim-trade 模板族
> 1 service + 4 timer、§2.45 执行器/对账/到期提醒 3 service + 7 timer、§2.46 执行器
> timer 看门狗 1 service + 1 timer;其中 47 对为业务/基础 unit);登记表保留原 44 条并新增 `ops_monitor`,
> include=True,共 44 条业务+基础统计行(2026-11-17 相位拆分再增 `fof_nav_backfill`,
> 2026-11-21 再增 `simtrade_export`,见 §2.43),原 3 条自监控不变。
> 旧章节的迁移数量为历史记录。
> 服务只运行独立采集器,不调用业务入口;240s 外层预算小于 15 分钟周期。
> 专用配置与凭证由 Claude 部署阶段提供,此处仅记录路径、不包含值。journal 输出;
> 私有临时目录与仅可写运行目录不赋予业务数据写权限。

`trade-ops-monitor.timer`:
```ini
[Unit]
Description=Collect private Trade operations snapshot every fifteen minutes

[Timer]
OnCalendar=*-*-* *:00/15:00
Persistent=true
AccuracySec=15s
RandomizedDelaySec=15s
Unit=trade-ops-monitor.service

[Install]
WantedBy=timers.target
```

`trade-ops-monitor.service`:
```ini
[Unit]
Description=Trade private operations snapshot collector (independent control plane)
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
Group=ubuntu
WorkingDirectory=/
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=OPS_CODE_ROOT=/home/ubuntu/code/trade-data-signal
Environment=OPS_CONFIG=/etc/trade-ops-monitor/collector.json
Environment=PYTHONDONTWRITEBYTECODE=1
EnvironmentFile=/etc/trade-ops-monitor/collector.env
LoadCredential=ops_ingest_token:/etc/trade-ops-monitor/ingest.token
ExecStart=/usr/bin/python3 -B ${OPS_CODE_ROOT}/scripts/ops_monitor.py --config ${OPS_CONFIG} --once --token-file ${CREDENTIALS_DIRECTORY}/ops_ingest_token
TimeoutStartSec=240
TimeoutStopSec=15
KillMode=control-group
Restart=no
UMask=0077
RuntimeDirectory=trade-ops-monitor
RuntimeDirectoryMode=0700
ReadWritePaths=/run/trade-ops-monitor
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
# Keep the namespace private; expose only the existing queue, read-only.
BindReadOnlyPaths=-/tmp/trade_r2_upload_async.pending.contexts
PrivateDevices=yes
NoNewPrivileges=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
LockPersonality=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
CapabilityBoundingSet=
AmbientCapabilities=
Nice=10
CPUQuota=25%
MemoryHigh=192M
MemoryMax=256M
TasksMax=32
LimitNOFILE=1024
StandardOutput=journal
StandardError=journal
SyslogIdentifier=trade-ops-monitor
```

### 2.43 simtrade-export(周一~五 22:55,模拟交易账本导出 simtrade.json + 发布 R2)

> 2026-11-21 补登记(上一批 feat/simtrade-admin-page-20261121 只装了云上 + 写了快照,
> 生成源漏了这对 unit,main-merge 7.8 生成源审计确定性红;审查缺陷 D1)。
> 时点 22:55 晚于 `trade-sim-trade@settle.timer`(22:50)5 分钟,只读账本、不写库。
> 发布脚本只跑 export + `upload-data-files simtrade.json`(无 deploy、无 push)。

`trade-simtrade-export.timer`:
```ini
[Unit]
Description=Sim trade ledger: daily export to admin workbench (22:55)

[Timer]
OnCalendar=Mon..Fri *-*-* 22:55:00
AccuracySec=30s
Persistent=false
Unit=trade-simtrade-export.service

[Install]
WantedBy=timers.target
```

`trade-simtrade-export.service`:
```ini
[Unit]
Description=Sim trade ledger: export simtrade.json + publish to R2 data/ (22:55)
Documentation=file:/home/ubuntu/code/trade-data-signal/docs/auto-trade/sim-trade-trigger-design-20261120.md
After=network-online.target trade-sim-trade@settle.service
Wants=network-online.target

[Service]
Type=oneshot
User=ubuntu
Group=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data-signal
Environment=TZ=Asia/Shanghai
Environment=PYTHONUNBUFFERED=1
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=CODE=/home/ubuntu/code/trade-data-signal
# 只导出 simtrade.json 一个文件并走 upload-data-files(data/ 前缀), 不跑全量 export/deploy, 不推 main。
ExecStart=/bin/bash /home/ubuntu/code/trade-data-signal/scripts/simtrade_export_publish.sh
TimeoutStartSec=360
Nice=10
Restart=no
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/simtrade_export.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/simtrade_export.log
```

### 2.44 sim-trade(周一~五 09:50/14:55/22:45/22:50,模拟交易分阶段实例)

> 2026-11-28 补登记(告警风暴 RCA P1: 云上 11-21 起已装 5 个 unit, 但文档生成源/快照/
> 登记模块都没收录, 云上巡检对称差 rc=2 持续告警)。模板 service 由 `%i` 实例化成
> buy_fill / sell_order / settle / signal 四个阶段; 4 个 timer 分别驱动对应实例。
> 22:45 signal → 22:50 settle → 22:55 simtrade-export, 时点依次错开。

`trade-sim-trade@.service`:
```ini
[Unit]
Description=Sim trade ledger stage %i (A mode signal-triggered paper trading)
Documentation=file:/home/ubuntu/code/trade-data-signal/docs/auto-trade/sim-trade-trigger-design-20261120.md
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=ubuntu
Group=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data-signal
Environment=SIM_TRADE_ENABLED=1
Environment=TZ=Asia/Shanghai
Environment=PYTHONUNBUFFERED=1
# 业务日期统一取当天(北京时间)。非交易日执行 = 空跑: 无待定格信号 / 无到期持仓, 不写任何行。
# 生产开关 SIM_TRADE_ENABLED=1 必须显式给, 缺省等于关闭写库。
ExecStart=/bin/sh -c 'exec /home/ubuntu/code/trade-data-signal/.venv/bin/python /home/ubuntu/code/trade-data-signal/scripts/sim_trade_trigger.py --stage %i --date $(date +%%Y%%m%%d) --db /home/ubuntu/code/trade-data/data/sim_trade.db --data-dir /home/ubuntu/code/trade-data/static-site/data --etf-db /home/ubuntu/code/trade-data/data/etf_national_team.db --trade-dates /home/ubuntu/code/trade-data/data/trade_dates.txt --log-dir /home/ubuntu/code/trade-data/data/logs'
TimeoutStartSec=600
Nice=10
Restart=no
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/sim_trade_systemd.log
StandardError=append:/home/ubuntu/code/trade-data/data/logs/sim_trade_systemd.log
```

`trade-sim-trade-buy-fill.timer`:
```ini
[Unit]
Description=Sim trade ledger: record real buy fills (exec day 09:50)
Documentation=file:/home/ubuntu/code/trade-data-signal/docs/auto-trade/sim-trade-trigger-design-20261120.md

[Timer]
# 执行日 09:50: 开盘 20 分钟后取开盘价, 避开 09:30 集合竞价
OnCalendar=Mon..Fri *-*-* 09:50:00
AccuracySec=30s
Persistent=false
Unit=trade-sim-trade@buy_fill.service

[Install]
WantedBy=timers.target
```

`trade-sim-trade-sell-order.timer`:
```ini
[Unit]
Description=Sim trade ledger: record 14:55 real-time sell orders (due day)
Documentation=file:/home/ubuntu/code/trade-data-signal/docs/auto-trade/sim-trade-trigger-design-20261120.md

[Timer]
# 卖出日 14:55: 尾盘 5 分钟前的实时价, 与 D+10 收盘结算分列两条成交
OnCalendar=Mon..Fri *-*-* 14:55:00
AccuracySec=30s
Persistent=false
Unit=trade-sim-trade@sell_order.service

[Install]
WantedBy=timers.target
```

`trade-sim-trade-settle.timer`:
```ini
[Unit]
Description=Sim trade ledger: confirm buy fills + settle D+10 close (22:50)
Documentation=file:/home/ubuntu/code/trade-data-signal/docs/auto-trade/sim-trade-trigger-design-20261120.md

[Timer]
# 22:50: 在 signal(22:45) 之后, 避免同库并发写竞争; 仍在 23:00 安全窗口之前
OnCalendar=Mon..Fri *-*-* 22:50:00
AccuracySec=30s
Persistent=false
Unit=trade-sim-trade@settle.service

[Install]
WantedBy=timers.target
```

`trade-sim-trade-signal.timer`:
```ini
[Unit]
Description=Sim trade ledger: freeze tomorrow's buy signals (T 22:45)
Documentation=file:/home/ubuntu/code/trade-data-signal/docs/auto-trade/sim-trade-trigger-design-20261120.md

[Timer]
# 信号日 22:45: 当天收盘数据与 nextday_plan.json 已生成(盘后任务 22:00 之后)
OnCalendar=Mon..Fri *-*-* 22:45:00
AccuracySec=30s
# 故意不补跑: 补跑昨天的信号定格毫无意义, 还会让 exec_date 错位
Persistent=false
Unit=trade-sim-trade@signal.service

[Install]
WantedBy=timers.target
```
### 2.45 执行器/对账/到期提醒(2026-12-04 00:00 安装,3 service + 7 timer)

> 2026-12-04 补登记(F0:云上 12-04 00:00 新装 10 个 unit,但文档生成源/快照/登记模块都没收录,
> ops_monitor `monitor:unit-registration` 与 cloud-unit-patrol 持续报 extra 漂移)。执行器模板由 `%i`
> 实例化为 place/confirm/tail/sell/summary 五个 stage;`AUTO_EXEC=false`(data/auto_exec.json),
> 7 个 service 均未启用,只 enable timer。全部只读登记云上实测内容(2026-12-04 `systemctl cat`)。

`trade-nextday-exec@.service`:
```ini
[Unit]
Description=Nextday auto-trade executor (%i)
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
Environment=TZ=Asia/Shanghai
Environment=SIM_TRADE_ENABLED=1
Environment=EXEC_ALERTS_ENABLED=1
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/nextday_exec.py --stage %i
TimeoutStartSec=600
```

`trade-nextday-exec@place.timer`:
```ini
[Unit]
Description=09:15 挂单(限价=昨收)
[Timer]
Unit=trade-nextday-exec@place.service
OnCalendar=Mon-Fri 09:15 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

`trade-nextday-exec@confirm.timer`:
```ini
[Unit]
Description=09:45 成交确认 + 昨日 submitted 持仓对账
[Timer]
Unit=trade-nextday-exec@confirm.service
OnCalendar=Mon-Fri 09:45 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

`trade-nextday-exec@tail.timer`:
```ini
[Unit]
Description=14:57 尾盘兜底(撤单+市价)
[Timer]
Unit=trade-nextday-exec@tail.service
OnCalendar=Mon-Fri 14:57 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

`trade-nextday-exec@sell.timer`:
```ini
[Unit]
Description=14:58 D+10 到期市价卖出(tail 之后 1 分钟,避让同一 steps 写锁)
[Timer]
Unit=trade-nextday-exec@sell.service
OnCalendar=Mon-Fri 14:58 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

`trade-nextday-exec@summary.timer`:
```ini
[Unit]
Description=15:05 当日汇总 + 熔断记账
[Timer]
Unit=trade-nextday-exec@summary.service
OnCalendar=Mon-Fri 15:05 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

`trade-sell-due-reminder.service`:
```ini
[Unit]
Description=D+10 到期卖出提醒
[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
Environment=TZ=Asia/Shanghai
Environment=EXEC_ALERTS_ENABLED=0
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/check_sell_due_reminder.py
TimeoutStartSec=300
```

`trade-sell-due-reminder.timer`:
```ini
[Unit]
Description=14:50 到期卖出提醒
[Timer]
Unit=trade-sell-due-reminder.service
OnCalendar=Mon-Fri 14:50 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

`trade-sim-reconcile.service`:
```ini
[Unit]
Description=Sim trade ledger reconciliation (mock, daily)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=ubuntu
Group=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
Environment=TZ=Asia/Shanghai
Environment=EXEC_ALERTS_ENABLED=1
ExecStart=/bin/sh -c 'exec /home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/nextday_reconcile.py --date $(date +%%Y%%m%%d) --force'
TimeoutStartSec=600
```

`trade-sim-reconcile.timer`:
```ini
[Unit]
Description=23:05 模拟交易账本与券商回报对账(mock)
[Timer]
Unit=trade-sim-reconcile.service
OnCalendar=Mon-Fri 23:05 Asia/Shanghai
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
```

### 2.46 执行器 timer 看门狗(2026-12-05 仓库安装包就位并同日装上云;12-08 开 AUTO_EXEC 前补执行器侧 `EXEC_ALERTS_ENABLED=1`)

时点理由(与 `docs/auto-trade/executor-systemd-sample.md` §6.2 一致):09:58 避开 `trade-intraday-snapshot`
的 09:55 档;15:15 无既有任务;23:15 与 reconcile 23:05 同窗但本检查只读 systemd、不写任何业务数据。
安装包在 `ops/auto-trade/install/`(service/timer 从本节 ini 块逐字节生成,由
`scripts/tests/test_exec_timer_watch_install_20261204.py` 校验 byte-parity)。**云上已于
2026-12-05 01:46 安装并启用**(2026-12-06 只读核:云上单元与仓库安装包逐字节 sha256 一致,
`trade-exec-timer-watch.timer` active、下次触发 2026-12-07 09:58;service Environment 含
`EXEC_ALERTS_ENABLED=1`)。此前「登记先行(`gen_schedule_stats.CLOUD_MANAGED_UNITS` 含本对
service+timer)到安装落地」期间的已知时间窗漂移告警(`--check-snapshot` 快照多 2 /
`check_unit_registry_drift` 登记表多 2)已随安装结束;执行器服务 `trade-nextday-exec@.service`
与对账 `trade-sim-reconcile.service` 侧的 `EXEC_ALERTS_ENABLED` 已按 2026-12-09 用户拍板由 0 置 1
(执行器/对账告警开启);`trade-sell-due-reminder.service` 保持 0(12-09 历史:到期提醒当时仍打桩不发;**#430 起 0 不再静音该提醒(业务结果直达 `send_custom(bypass_switch=True)`),静音须停 `trade-sell-due-reminder.timer`**)。

`trade-exec-timer-watch.service`:
```ini
[Unit]
Description=Executor 7 timer silent-stop watchdog
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
Environment=TZ=Asia/Shanghai
# D10: 必须与 AUTO_EXEC 同批置 1。若装 timer 时这里仍为 0, 脚本走 dry 分支: 发现异常会 exit 1,
# 被 check_failed_units 当「单元失败」再报一次(且拿不到本脚本正文)——装 timer 与开 AUTO_EXEC 同批。
Environment=EXEC_ALERTS_ENABLED=1
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/check_exec_timers_fresh.py --notify
# D12 最坏路径: 7 条都异常最多 7 次告警 + 同日可能还有 7 次恢复 = 14 次发送; 单次 notify 超时 30s
# ⇒ 14×30=420s, 加 7×systemctl 10s=70s, 约 490s < 外层 600s(留 110s 梯度)。改内层超时必须同步改外层。
TimeoutStartSec=600
```

`trade-exec-timer-watch.timer`:
```ini
[Unit]
Description=09:58/15:15/23:15 executor timer freshness watchdog

[Timer]
Unit=trade-exec-timer-watch.service
OnCalendar=Mon..Fri 09:58 Asia/Shanghai
OnCalendar=Mon..Fri 15:15 Asia/Shanghai
OnCalendar=Mon..Fri 23:15 Asia/Shanghai
AccuracySec=1s
Persistent=false

[Install]
WantedBy=timers.target
```

### 2.47 R2 免费额度护栏(每日 08:07 + 20:55 两次,只读 LIST 三桶;2026-12-10 用户拍板,2026-12-24 #429 增测点)

用户原话:「老账号也要计算好总上限10g 2个桶,不要超了免费额度」。R2 免费额度**按账号计**:
老账号 = `signal-backup` + `signal-data` 合用一个 10GB;新账号 = `signal-backup2` 一个 10GB。
时点理由:08:07 避开 `trade-cloud-unit-patrol`(08:27)与开盘 09:30,也不与任何盘后任务
(15:35/16:00/17:50/20:35/22:00)重叠;**20:55(2026-12-24 #429 D2 新增)= 21:00 备份换轮
前的日内峰值测点**(原只测 08:07 盘后低点,会漏掉 pre-upload/日备写入后的日内高点);
本护栏**只读 R2 LIST**,不写任何业务数据,20:55 与 21:00 备份链无写冲突。
脚本 `scripts/r2_capacity_guard.py`(测量复用 `scripts/r2_capacity_measure.py` 子进程,
凭据经 `upload_r2._route_bucket` 路由,guard 自身零凭据逻辑);阈值 警告 8.5GB /
严重 9.0GB(十进制 GB 口径 = R2 免费额度口径;改默认值改脚本顶部 `WARN_GB`/`CRIT_GB`,
同步 `docs/backup-restore.md` §九)。退出码 0 正常 / 1 warn / 2 crit / 3 测量失败 /
4 告警未发出;unit `SuccessExitStatus=0 1 2` —— 数据档位(warn/crit)不算单元失败,
测量失败(3)/告警未送达(4)才 fail-visible 进 08:27 巡检。告警四元组登记:
`docs/ops/alert-checker-registry-20261015.md` §2.6 #50(去重键
`r2_capacity_{account}_{level}|{自然日}`,同 key 同日一条)。
安装包 `ops/r2-guard/install/`(service/timer 从本节 ini 块逐字节生成,由
`scripts/tests/test_r2_capacity_guard.py` 校验 doc 生成源 / 云上快照 / 安装包三方
byte-parity)。**云上已于 2026-12-10 安装启用**(手动 `systemctl start` 验证 PASS)。

`trade-r2-capacity-guard.service`:
```ini
[Unit]
Description=R2 free-tier capacity guard (old 2-bucket sum + new single bucket, LIST only)
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
Environment=TZ=Asia/Shanghai
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/r2_capacity_guard.py
# 内层看门狗: 3 桶 LIST 子进程各 300s = 900s 最坏 + 告警发送 120s; 外层 1200s 留梯度。
# 改 MEASURE_TIMEOUT_S/NOTIFY_TIMEOUT_S 必须同步改外层(L55 四副本纪律:
# 代码 .sh / 本节生成源 / 云上快照 / 云上真实 unit)。
SuccessExitStatus=0 1 2
TimeoutStartSec=1200
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/r2_capacity_guard_launchd.out
StandardError=append:/home/ubuntu/code/trade-data/data/logs/r2_capacity_guard_launchd.err
```

`trade-r2-capacity-guard.timer`:
```ini
[Unit]
Description=R2 free-tier capacity guard daily 08:07 + 20:55

[Timer]
Unit=trade-r2-capacity-guard.service
OnCalendar=*-*-* 08:07:00 Asia/Shanghai
OnCalendar=*-*-* 20:55:00 Asia/Shanghai
AccuracySec=1s
Persistent=false

[Install]
WantedBy=timers.target
```

### 2.48 仿真交易成交看门狗(每 15 分钟,只读 sim_trade.db;2026-12-14 #391)

用户 2026-12-14 拍板「可以 做吧」。**病灶**:仿真交易成交流水(sim_trade.db `sim_trade_fill`
表)此前无任何推送通道,主会话只能挂 15 分钟一拍的核账巡检定时器轮询 DB,每拍往主会话落文本
刷屏;本看门狗把「新成交发现」搬进云上 timer,替代主会话巡检。**核心契约**:无新成交 ⇒
exit 0 零输出零告警(这是本看门狗的目的,不是缺陷);有新成交 ⇒ 每笔一封直发
(键 `sim_fill_notify|{fill_id}`),发送成功才推进水位。脚本
`scripts/check_sim_trade_fills.py`(只读连接 `file:...?mode=ro`,状态文件
`data/alerts/sim_fill_watch_state.json` 原子写,水位=sim_trade_fill.rowid 单调递增,
etf_code 需 join sim_trade_order——云上 2026-12-14 只读实测核实;**水位回退守卫**
(2026-12-14 审查返修 D1):每轮对账 db_max_rowid,水位高于之=DB 备份恢复/回滚 ⇒
一次回退告警(稳定键 `sim_fill_watch_regress|{旧水位}`,6h)+ 水位重置 db_max
无条件先行,防吞新成交)。退出码 0 正常 /
2 库无法判定(稳定键 `sim_fill_watch_db|unobservable`,L60)/ 3 守护告警(状态初始化/
水位回退)未真发出(自愈/重置均已完成,非 0 仅为 fail-visible) /
4 成交通知未真发出(水位不推进下轮重试)——**unit 不设 SuccessExitStatus**, 2/3/4
fail-visible 进 08:27 巡检。告警四元组登记:
`docs/ops/alert-checker-registry-20261015.md` §2.6 #51。时点:每 15 分钟
(`*:00/15`)对齐原主会话巡检拍频;只读 sqlite + 只写自家状态文件,不推 main、
不写共享 DB,与 §14 盘后时点(15:35/16:00/17:50/20:35/22:00)不构成冲突。
安装包 `ops/sim-fill-watch/install/`(service/timer 从本节 ini 块逐字节生成,由
`scripts/tests/test_sim_fill_watch_install_20261214.py` 校验 doc 生成源/安装包
byte-parity)。**云上尚未安装**(登记先行,第二轮派单装;check_unit_registry_drift
真实侧=静态∪动态,登记与 doc 同批 ⇒ 无漂移告警)。

`trade-sim-fill-watch.service`:
```ini
[Unit]
Description=Sim trade fill watchdog (readonly sim_trade.db, notify per new fill, silent when none)
After=network-online.target

[Service]
Type=oneshot
User=ubuntu
EnvironmentFile=/home/ubuntu/code/trade-data/.env
WorkingDirectory=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
Environment=REPO=/home/ubuntu/code/trade-data
Environment=MAIN_REPO=/home/ubuntu/code/trade-data
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
Environment=TZ=Asia/Shanghai
ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python /home/ubuntu/code/trade-data/scripts/check_sim_trade_fills.py
# 内层预算: sqlite 查询 30s + 单笔通知 90s × 上限 10 笔 = 930s 最坏; 外层 1200s 留梯度。
# 改 QUERY_TIMEOUT_S/NOTIFY_TIMEOUT_S/DEFAULT_MAX_FILLS 必须同步复算外层(L55 四副本纪律:
# 代码 / 本节生成源 / 云上快照 / 云上真实 unit)。
TimeoutStartSec=1200
StandardOutput=append:/home/ubuntu/code/trade-data/data/logs/sim_fill_watch_launchd.out
StandardError=append:/home/ubuntu/code/trade-data/data/logs/sim_fill_watch_launchd.err
```

`trade-sim-fill-watch.timer`:
```ini
[Unit]
Description=Sim trade fill watchdog every fifteen minutes

[Timer]
Unit=trade-sim-fill-watch.service
OnCalendar=*-*-* *:00/15:00 Asia/Shanghai
AccuracySec=1s
Persistent=false

[Install]
WantedBy=timers.target
```

## 7. 落地注意事项(stage4 用)

1. **只生成配置,不 enable/start**:本文件是配置落档;`systemctl daemon-reload && systemctl enable --now trade-<name>.timer` 由阶段4 执行。
2. **时区**:先 `timedatectl set-timezone Asia/Shanghai`,否则 OnCalendar= 全部偏移。
3. **§14 时点纪律不变**:17:50 update-all、20:40 daily-brief、盘中 9:30-15:30 不跑全量 export+deploy;服务器同北京时间。
4. **§5.6 deepseek 峰谷**:daily-brief 20:40 低谷不变;key 在 trade-data/.env 随迁。
5. **PURGE_SECRET 明文**:§1.6 已纠正覆盖 24 任务,统一改为 `EnvironmentFile=/home/ubuntu/code/trade-data/.env`(值不进 git);勿推公开仓库。
6. **macOS 专属点适配**(inventory §5,阶段4 改脚本,非本文件范围):pmset/caffeinate 删段、timeout→gtimeout 降级链、self-heal/schedule-monitor 的 launchctl 检查、/opt/homebrew/bin PATH。本文件只生成 systemd 配置,不动任何 .sh。
7. **单仓化**:服务器 `/home/ubuntu/code/trade-data` 单仓;双份 DB/backups 问题自然消失(REPO=GIT_REPO=/home/ubuntu/code/trade-data)。
8. **21:00 并发提示(§14 生产稳定性)**:21:00 现有 2 个 timer 并发——backfill-evening(backfill_metrics.sh)、backup-db(backup_db.sh)(**2026-10-22 起 futures-backfill 已改 19:45/21:20,不再落 21:00**;原「3 个 timer 并发」的落地分析保留作历史背景)。backup_db 用 sqlite3 `.backup()` 在线热备(WAL 一致快照,不锁库,inventory §4.1.1),与另两者不冲突;本机 launchd 原本就有 backfill-evening@21:00 + futures-backfill@21:00 并发,新加 backup_db@21:00 是 inventory §4.3 指定的独立时点(update-all 17:50 完成后 DB 最新)。若 stage4 实测发现 DB 写竞争,可把 backup-db 顺延到 21:05。
9. **append 例外勿回填(2026-09-15 根治)**:trade-turnover-backfill / trade-nextday-plan / trade-nextday-gap-check / trade-overfit-monitor / trade-s06-snapshot / **trade-r2-consistency(2026-10-05 追加,#160)** / **trade-cloud-unit-patrol(2026-10-05 追加,#191)** 这 7 个 shell 型 service **刻意无** `StandardOutput=/StandardError=` append(脚本自己写同名 `*_launchd.log`)。落地阶段若有人"补齐一致性"给这几个补回 append,会复发 root 属主冲突(见 §1.4 例外注)。**trade-self-heal / trade-schedule-monitor 是例外中的例外**:这 2 个是 python heredoc 型,`MONITOR_LOG` 只定义从未 open 写入,日志一直靠 systemd append 产生,所以**保留 append 不去**——落地阶段勿去掉,否则日志停更、schedule_monitor 告警把 MONITOR_LOG 当路径写进 latest.md 指向陈旧日志。
