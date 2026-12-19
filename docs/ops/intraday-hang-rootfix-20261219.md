# 任务 #401:分时链 23h 僵死治本实施报告(A/B/C 三层,2026-12-19)

> 实施 agent 产出。RCA 与方案依据 = `docs/ops/intraday-hang-rca-20261219.md`(主控派单附全文)。
> 分支 `feat/intraday-hang-rootfix-20261219`,base commit `8c9ed0d79`(= origin/main @ 开工时点)。
> 回复主控只给结论+证据点;本文件为全量落档。

## 0. 一句话结果

A(采集层超时兜底)+ C(监控补盲)代码+测试全绿;B(systemd 外层超时墙)8 个 unit 已改、生效值已核、L55 四副本同步链闭合、双机检绿;6 个无法算干净最坏路径的 unit 列「待拍板」未动。全量 pytest 末行见 §7(原样,未美化)。

## 1. A 层:采集层超时兜底(治本主修)

### A1 概念快照 daemon 线程守卫(挂死点本体)
- 位置:`app/collector/index_backfill.py:210` 常量 `_THS_SNAPSHOT_TIMEOUT = 15.0`;`_ths_concept_info_fetch`(约 220-260 行)改为 daemon 线程跑 `ak.stock_board_concept_info_ths`,主线程 `join(15s)`;超时放行(记 warn 日志「概念快照获取超时>15s(源假死, 放弃等待)」),异常/空 df 返回 `[]`。
- **为什么守卫放函数内部而非调用处**:一处覆盖两条消费链——`intraday_snapshot.py:786 fetch_concept_realtime`(本次挂死链)与 `index_backfill.py:397 verify_and_backfill_indices`(夜间回补链),根因单点修(§6.5 根因修复)。
- **为什么不包 safe_call 重试**:`fetchers.safe_call` retries=2,若包上会把 15s 放大成 45s×27 概念;挂死源下一轮 15min 槽位自然重试,单次放弃即可。
- 先例:照抄 `intraday_snapshot.py:1655-1671` 东财分时 daemon 线程模式(派单指定)。

### A2 行业 summary 守卫
- `intraday_snapshot.py:687` 原 `socket.setdefaulttimeout(15)` 块(socket 默认值对 requests/urllib3 的 Timeout 对象无效,是假兜底)整体删除,换 `fetchers._safe_call_guarded(ak.stock_board_industry_summary_ths, timeout=_THS_SUMMARY_TIMEOUT)`,`_THS_SUMMARY_TIMEOUT=15.0`(:1654)。

### A3 spot 守卫(举一反三补)
- `intraday_snapshot.py:1718 fetch_width_metrics` 的 `safe_call(ak.stock_zh_a_spot)`(有重试无超时)换 `_safe_call_guarded(..., timeout=120.0)`(与 `fetchers._get_spot_df` 同档)。

### §23.3 举一反三清点(intraday 链全部 ak.* 外呼点)
逐点 grep `ak.` 于 intraday_snapshot.py + 其调用链:
| 外呼点 | 超时兜底现状 | 处置 |
|---|---|---|
| `_ths_concept_info_fetch`(概念快照,27 概念循环) | 无(挂死点) | A1 已修 |
| `stock_board_industry_summary_ths`(行业 summary) | socket.setdefaulttimeout 假兜底 | A2 已修 |
| `stock_zh_a_spot`(宽度指标) | safe_call 无超时 | A3 已修 |
| 东财分时 `fetch_minute_data` 等 | 既有 daemon 线程+join 先例(intraday_snapshot.py:1655-1671) | 已有,不动 |
| 其余经 `_safe_call_guarded`/`_get_spot_df` 的调用 | 既有 `_AK_GUARD_TIMEOUT` 分档 | 已有,不动 |

## 2. B 层:systemd 外层超时墙(L55 四副本同步链全闭合)

### 2.1 定值依据(派单 1200s 被实测推翻的修正,§5.0/§5.7① 记录)
派单/RCA 称 intraday「正常轮 ~7min,1200s=3 倍裕量」。实测(journalctl 2026-09-01→2026-12-19,n=238 轮):
- 正常轮 **max=1042s**(12-16 10:45),1200s 仅 1.15x 裕量,不足;
- 脚本内 4 个 R2 上传点各 `R2_UPLOAD_LOCK_TIMEOUT=600`(intraday_snapshot.sh:158/180/197/250),最坏等锁 4×600=2400s 叠加在正常耗时上;
- 取 **3600s** = 覆盖实测 max 3.4x + 锁排队上限,留梯度;C 层 hang 检测 1800s 先行告警、3600s 墙兜底杀。

### 2.2 14 个 TimeoutStartSec=0 unit 全量评估表(实测数据 = 云上 journalctl 2026-09-01 起 Starting/Finished 配对,n=运行次数)
| unit | 实测 n / max | 内层最坏路径复算 | 定值 | 处置 |
|---|---|---|---|---|
| trade-intraday-snapshot | 238 / 1042s | 正常 max 1042 + 4×600s 锁等待 | **3600** | 已改,生效值 `1h` |
| trade-update-all | 8 / 2257s | 2257 + 3 个锁等待(300+600+600) | **10800** | 已改,生效值 `3h` |
| trade-turnover-backfill | 5 / 4201s | 内层 run_to 串行和 7200+600+900+2760+4980+10≈16450s | **17400** | 已改,生效值 `4h 50min` |
| trade-backfill-evening | 24 / 2604s | backfill_metrics.sh 无内层墙 | **5400** | 已改,生效值 `1h 30min` |
| trade-futures-backfill | 14 / 548s | futures_backfill.sh 无内层墙 | **3600** | 已改,生效值 `1h` |
| trade-lhb-backfill | 15 / 589s | lhb_backfill.sh 无内层墙 | **3600** | 已改,生效值 `1h` |
| trade-us-stock-morning | 9 / 798s | us_stock_morning.sh 无内层墙 | **3600** | 已改,生效值 `1h` |
| trade-lab-auto | 8 / 1034s | 1034 + 3×600s 锁等待 | **3600** | 已改,生效值 `1h` |
| trade-etf-national-team | 15 / 4770s | 无内层墙,仅 1.5x 裕量,算不干净 | — | **待拍板**(建议 14400=3x max) |
| trade-pf-stage0-manager | 0 / 无样本 | 月度任务,零实测样本 | — | **待拍板** |
| trade-pf-stage0-nav | 1 / 309s | 样本 1 不足 | — | **待拍板** |
| trade-pf-stage0-risk | 1 / 0s(跳过路径) | 月度任务真实路径未测 | — | **待拍板** |
| trade-public-fund-full | 8 / 13s(全跳过) | 真实回补路径未测 | — | **待拍板** |
| trade-public-fund-quarterly | 27 / 29s(全跳过) | 季度真实路径未测 | — | **待拍板** |

### 2.3 四副本逐位对账(L55)
1. **云上真实 unit**:8 个 `sed` 改前先备份到云上 `/home/ubuntu/unit-backup-20261219/`(原值 0 可整体回滚);`systemctl daemon-reload` 后逐个 `systemctl show -p TimeoutStartUSec` 核生效值 = 1h/3h/4h50min/1h30min/1h×4,全对。trade-turnover-backfill.service.d drop-in 已核(只含 `OPS_DELIVERY_EVIDENCE_ENABLED=1` 环境变量,无超时覆盖)。
2. **云上快照** `docs/deploy/systemd-units-cloud-snapshot.txt`:重新 dump 115 unit(规范化补尾换行;顺带固化 13 处既有云上注释漂移:nextday-exec 族/sell-due-reminder/sim-reconcile/ops-monitor.timer/public-fund-daily 的注释行增删,均为云上真值)。
3. **生成源 doc** `docs/deploy/systemd-units-20260912.md` §2:`--align-doc` 对齐 8 处 ini 值;头部「TimeoutStartSec 口径」注释增补 #401 二次收口说明(§23.3:散文位与 ini 一致);doc diff 恰好只有 8 对 `TimeoutStartSec` 行。
4. **代码 .sh**:本次未动内层 run_to/锁超时预算,无代码副本需同步。
- 机检:`--check-doc` rc=0(115 unit 逐字段)+ `--check-snapshot`(权威源=云上实时 dump)rc=0 + `gen_systemd_units.py --check` rc=0。
- 已知窗口:云上仓快照停在 main 旧值,在 merge 前若 08:27 巡检触发会报一次「有意改→刷新快照+对齐 doc 走 merge」类 drift 告警,处置指引已在告警正文内(此为标准流程,非事故)。

## 3. C 层:监控补盲(schedule_monitor.sh,全部在 heredoc Python 内)

- **C1 unit 运行时长档**:`_unit_alert_events` 新增 hang 事件(kind=hang,key=`{task}|unit_hang`):`ActiveState in (active,activating)` 且运行时长 > `UNIT_HANG_DEFAULT_SEC=1800s` ⇒ SEVERE(只抓死不抓慢)。长任务按实测定档:`UNIT_HANG_THRESHOLDS = {"backfill_evening": 4500, "us_stock_morning": 2400}`;`UNIT_HANG_EXEMPT`(默认阈值会误报的 9 个:turnover_backfill median 4010s / update_all median 2033s / etf_national_team max 4770s / public_fund_full、quarterly、pf_stage0_manager、risk、nav、fof_nav_backfill)。
- **C2 in-progress-stale 判词去消音**:`_stale_hang_event(task, stats_row, unit_states, task_to_unit)` 纯函数——stats 日志无结束行(进行中挂旧)且 unit 侧 `active_state=active` 持续>6h ⇒ SEVERE(key=`{task}|unit_hang_stale`);无事件时旧日志判词改为如实陈述「unit 侧 active_state=… 不判进行中不告警」。数据链:`unit_truth.SERVICE_PROPS` 9→10 键加 `ActiveEnterTimestamp`,`derive_unit_state` 输出 `active_enter`。
- **C3 D 增强(同任务当日 missed 聚合)**:`_missed_chain_count` 数当日 pending/active 的 `missed|{task}|...` 键,≥`_MISSED_CHAIN_THRESHOLD=3` ⇒ SEVERE「疑似链路挂死」(key=`{task}|missed_chain|{date}`,与 D 层阈值 3 同源;恢复语义同 missed| 分支:同日保持、跨日清理)。
- **告警 checker 四元组**(已登记 `docs/ops/alert-checker-registry-20261015.md` #16 行):三通道均 critical(--severe)/ alert_state 进程内自管同任务单键 / 聚合域 monitor / 首报必达。
- **阈值口径(诚实标注)**:未实测样本的任务默认 1800s 起步,首个误报即调表(豁免/覆盖表是活配置,常量在 schedule_monitor.sh UNIT_HANG_* 段)。

## 4. 复现段(证据用例,全部打桩,未真发任何邮件/飞书)

1. A1 假死放行:桩 akshare 概念接口 sleep 60s 不返回 ⇒ 断言 `_ths_concept_info_fetch` 15s 放行返回 []。✓
2. A1 异常/空 df/正常合成(昨收×(1+涨幅/100)、成交额 亿×1e8 键名「成交额(亿)」)三用例。✓
3. A2 行业 summary 假死:桩 sleep ⇒ `_safe_call_guarded` 15s 放行返回 Exception。✓
4. A3 spot 守卫语义+源码形状守卫(AST:源内无 `setdefaulttimeout` 真调用、守卫字面量在位)。✓
5. C1 hang 六用例(active 超 1800s 发 SEVERE / 未超不发 / 豁免表不发 / 覆盖表按覆盖值 / inactive 不发 / active_enter 缺失不误报)。✓
6. C2 stale 交叉三用例(日志挂旧+unit active 超 6h 发 SEVERE / unit inactive 不发 / 时间字段缺失不误报)。✓
7. C3 聚合两用例(当日 3 键触发 / 2 键不触发+跨日清理)。✓
8. 定义先于调用顺序守卫(防 2026-10-26 NameError 同款事故复发)。✓
9. monitor 既有测试族回归(改 `WANT_ASSIGN`/`WANT_FUNC` 白名单修复 14 例 NameError 后):156+155 passed。
- 测试文件:`scripts/tests/test_401_intraday_concept_timeout_guard_20261219.py`(7 passed)、`scripts/tests/test_401_monitor_hang_detection_20261219.py`(12 passed)、`scripts/tests/test_309_unit_truth_20261025.py` 更新(10 键断言)。
- **回归修复记录(诚实)**:第一轮 monitor 族 14 failed(`_monitor_conclusion_309.py` 抽取白名单缺 `UNIT_HANG_*` 常量致沙箱 NameError)——根因修=白名单补三常量+两纯函数,非逐用例打补丁。

## 5. 边界维度清单(七轴,tester skill §5.3.1;供 reviewer §10.8 独立复核对账)

| 轴 | 测/不测 | 说明 |
|---|---|---|
| 输入域 | 测 | A 层:正常 df/空 df/异常/假死四态打桩覆盖;C 层:active/activating/inactive、阈值边界(=1800/>1800) |
| 状态组合 | 测 | C2 交叉(日志状态 × unit 状态 2×3);missed+hang 并存时两通道独立键 |
| 时序 | 测 | 同日保持/跨日清理(冻结 NOW 桩);定义先于调用的模块序守卫 |
| 上下游依赖 | 测+不测 | 测:unit_truth 10 键与 _monitor_conclusion 抽取器;不测:B 层云上 unit 真实触发杀进程(不可在生产行为级验证,以 systemctl show 生效值+机检代) |
| 极端值 | 测 | active_enter 缺失(0/空串)、stats 行字段缺失均不误报不炸(L60 家族:无键退化) |
| 回退路径 | 不测(声明) | A 层守卫超时返回 [] 已由用例覆盖;B 层回滚=云上备份目录原样 copy 回+daemon-reload(路径写明,未演练——修改在周末窗口全 unit inactive 时段执行,回滚手段为文件级备份) |
| 并发与重入 | 不测(声明) | schedule_monitor 15min 单实例 flock 语义未变;hang 事件写入 alert_state 与既有 missed 键路径同通道,无新增并发面 |

## 6. 同类错误面清单(§23.2)+ 举一反三(§23.3)

- 同类错误面①「ak.* 无超时外呼」:intraday 链 5 点清点(§1 表)——3 点已修,2 点既有兜底;链外(index_backfill 概念回补链)经同一 `_ths_concept_info_fetch` 守卫一并覆盖。
- 同类错误面②「TimeoutStartSec=0 永不杀」:14 unit 全量评估(§2.2),8 改 6 待拍板,零遗漏(评估表 N=N 对账)。
- 同类错误面③「监控有异常但语义不可辨」:C1/C2/C3 三通道补「挂死」语义;alert_state 恢复分支对三类新键(missed|/missed_chain|/unit_hang*)同日保持跨日清理。
- 举一反三(展示位/登记点同步):机检登记表(alert-checker-registry #16)、生成源 doc 头部口径注释、快照文件均同批更新;§21 公示不适用(未改算法/数值公示);§22 数据产物不适用(未动数据产物)。

## 7. 测试与收尾状态

- monitor 族回归:156 passed + 155 passed(§4.9)。
- 全量 `pytest -q scripts/tests/` **两轮**,末行均原样记录(L56:不删失败计数):
  - 第一轮:`2 failed, 6883 passed, 7 skipped, 1 warning, 176 subtests passed in 1003.96s (0:16:43)`——2 failed 逐个判别:①`test_ops_quiet_schedule_20261111.py::test_real_unit_detection...` 确定性失败=其独立抽取白名单缺 `UNIT_HANG_*` 常量(同 §4 回归修复项,根因修已落);②`test_codex_handoff.py::test_real_multiprocess_publish_ack_races...` 8 并发子进程之一 FileNotFoundError,与本分支改动零代码交互(该测试不 import 任何被改文件;本分支新测试全部 monkeypatch 自动还原、零 os.environ 裸写)。
  - 修复后第二轮:`6885 passed, 7 skipped, 176 subtests passed in 988.51s (0:16:28)`——**0 failed**;codex_handoff 单跑(53 passed)、与本分支新测试组合跑(72 passed)、全量重跑三绿 ⇒ 判定为该测试自身多进程夹具的偶发环境竞争(非确定性、非本分支引入),如实留痕:若再复发建议单开调查项。

## 8. 改动文件清单(全部在 feat/intraday-hang-rootfix-20261219)

- `app/collector/index_backfill.py`(A1)
- `app/collector/intraday_snapshot.py`(A2/A3)
- `scripts/unit_truth.py`(C2 数据源)
- `scripts/schedule_monitor.sh`(C1/C2/C3)
- `scripts/tests/test_309_unit_truth_20261025.py`(10 键断言)
- `scripts/tests/_monitor_conclusion_309.py`(抽取白名单补 5 名)
- `scripts/tests/test_401_intraday_concept_timeout_guard_20261219.py`(新)
- `scripts/tests/test_401_monitor_hang_detection_20261219.py`(新)
- `docs/ops/intraday-hang-rca-20261219.md`(RCA 归档)
- `docs/ops/intraday-hang-rootfix-20261219.md`(本报告)
- `docs/ops/alert-checker-registry-20261015.md`(#16 登记三通道)
- `docs/deploy/systemd-units-cloud-snapshot.txt`(快照刷新)
- `docs/deploy/systemd-units-20260912.md`(生成源对齐+口径增补)

## 9. 留给主控/待拍板

1. 6 个待拍板 unit(§2.2 表):建议拍板值 etf-national-team 14400;pf-stage0-* 与 public-fund-full/quarterly 需先采真实路径时长再定。
2. merge 前若 08:27 云上巡检报 drift 告警,属已知窗口(§2.3),merge 后自愈。
3. B 层改动只存在于云上 unit+仓库文档,代码链(merge)未走——由主控 main-merge 统一入口收口。
