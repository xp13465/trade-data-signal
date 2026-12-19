# 任务 #401:分时链 23h 僵死 RCA + 挂死零告警监控盲区方案(2026-12-19)

> 调研 agent 只读产出,供主控派实施。全文落档本文件,回复主控只给结论+证据点。

## 0. 一句话根因

12-17 14:15 轮 `intraday_snapshot` 在「同花顺概念实时采集」步骤调用 akshare 接口,**该 akshare 接口内部 `requests.get` 无 timeout(源码实锤),对端假死时进程无限挂起**;叠加 systemd unit 配置 `TimeoutStartSec=0`(永不超时杀)+ oneshot service 挂死期间 timer 后续 61 次触发全部 no-op,**单点外部源假死被三层结构放大成 23 小时断供**。监控侧并非零发出(实测已发约 17 封 SEVERE),但没有任何一封能表达「链路挂死」这个事实,且唯一语义准确的 R2 滞后通道只发一封即抑制到 24h 升级阈值(差 1.5h 没等到)。

## 1. 时间线(全部实测,journalctl + 云上日志 + alert_state.json)

| 时点 | 事件 | 证据 |
|---|---|---|
| 12-17 14:05 轮 | 最后一次成功轮(14:12:06 Deactivated,消耗 1min20s CPU) | journalctl trade-intraday-snapshot |
| 12-17 14:15:00 | timer 触发,service Starting(正常轮节律:每 15min 一轮,单轮 ~7min) | journalctl |
| 12-17 14:15:13 前后 | 挂死点:39/39 快照采集进度条完成后无任何输出。正常轮该位置下一行是「概念实时采集完成:27/27」 | intraday_snapshot_20261217_1415.log(1869 字节,全文止于 39/39 进度条) |
| 12-17 14:25~15:35 | 后续槽位 61 次触发:service 一直 active,systemd 对 active 的 oneshot 再 start = no-op,**脚本 23h 根本没再执行**(无任何新 log 文件;锁 watchdog 防线未被触及) | journalctl 23h 内零 Starting/Deactivated 行;日志目录 1415.log 与次日 1323.log 之间零文件 |
| 12-17 14:45 / 15:00 / 15:15 / 15:30 / 16:00 / 21:00 | missed 槽位告警 SEVERE 逐封发出(14:25/14:35/14:55/15:02/15:35/20:35 六槽,各 count=2 达阈值) | alert_state.json 各键 last_alerted 实值 |
| 12-17 15:00:00 | R2 intraday 时效滞后 SEVERE(lag=54min,collected_at=14:05:01),15:00:20 email+feishu 发出 | alert_state.json r2_intraday_lag:message/notified_at/notified_channels |
| 12-18 09:45~12:00 | missed 槽位 SEVERE 再发 10 封(09:25~11:32 十槽) | alert_state.json |
| 12-18 10:00~11:15 | R2 滞后每轮命中 _active_escalate 但不满 24h → 抑制(suppress_count=6) | alert_state.json suppress_count=6 |
| 12-18 13:23:33 | 主控 kill:`code=killed, status=15/TERM`(23h 进程累计 CPU 仅 3.662s = 挂起等待,非死循环);同秒重启 | journalctl:Main process exited, code=killed + Consumed 3.662s CPU time |
| 12-18 13:31 / 13:38 / 13:46 / ... | 回补成功,每 15min 正常轮恢复(概念 27/27 正常) | intraday_snapshot_20261218_1323.log 等 |
| 12-18 13:45:29 | R2 滞后恢复邮件发出 | alert_state.json last_recovery_notified |

## 2. 根因链分五层(每层带证据)

### 第一层(代码根因):概念实时采集是 intraday 链唯一无超时兜底的外呼
- 挂死点 = `app/collector/intraday_snapshot.py:2524` `build_snapshot()` 内 `concepts = fetch_concept_realtime()`;其循环体(770-799 行)对 27 个概念逐个调 `_ths_concept_info_fetch(thsc_id, symbol, today)`,中间只有 `throttle()` 限流,**无任何超时包装**
- `_ths_concept_info_fetch`(`app/collector/index_backfill.py:203-221`)直接 `ak.stock_board_concept_info_ths(symbol=concept_name)`,只 catch `Exception`(挂起不抛异常,catch 永不触发)
- **akshare 源码实锤**:`.venv/lib/python3.11/site-packages/akshare/stock_feature/stock_board_concept_ths.py:108` = `r = requests.get(url, headers=headers)` —— **无 timeout 参数**,对端假死(TCP 建立后不回数据、无 RST)时 requests/urllib3 默认 read timeout=None = 永久阻塞。该接口内部第一步 `stock_board_concept_name_ths()`(概念名→code 映射)同样是无 timeout requests
- 对照(同文件两套兜底先例,证明项目已知此坑、唯独概念路径漏):
  - 行业 summary:`intraday_snapshot.py:687-699` `socket.setdefaulttimeout(15)` 包住 akshare 调用
  - 东财路径:`intraday_snapshot.py:1655-1671` daemon 线程 + join(_EM_SOCKET_TIMEOUT) 兜底,注释明说「socket.setdefaulttimeout 对 requests 无效(urllib3 Timeout 对象),故用 daemon 线程兜底,与 fetchers.py 同口径」
- 挂死进程 23h 仅耗 3.662s CPU = 典型挂起(若是死循环/重试风暴,CPU 会持续高耗)
- 外部源为何假死:未验证(外部系统状态不可回溯);偶发性可从「kill 后重跑即恢复正常 27/27」+「11-15~12-17 期间该 unit 198 次全部 Deactivated successfully、12-18 13:23 是 10-01 以来唯一非正常退出」反推 = 首犯型偶发

### 第二层(systemd 放大器):TimeoutStartSec=0 + timer no-op
- 云上 `/etc/systemd/system/trade-intraday-snapshot.service` 实文:`TimeoutStartSec=0` = systemd 永不超时杀
- Type=oneshot 的 service 一直 active 时,timer 后续触发产生的 start 请求对已 active 的 service 是 no-op → 23h 无新实例、无新日志、unit 状态恒 active(非 failed)
- 后果:check_failed_units([196] 通道)只看 failed unit → 看不见;下一轮自动恢复机制完全失效(挂死期间 61 个槽位全丢)

### 第三层(锁 watchdog 不覆盖此形态)
- `intraday_snapshot.sh:45-54` 的 lock_watchdog 只防「持锁进程已死、锁文件残留」;「进程活着但挂死」不在其判定内。且本次因 systemd no-op,后续脚本根本没执行,该防线未被触及(即使执行也是跳过路径)

### 第四层(监控为什么没抓住,逐通道盘点)
实测九个监控通道对本次挂死的表现:

| 通道 | 为什么看不见 | 证据 |
|---|---|---|
| check_failed_units([196]) | 挂死 unit 是 active 非 failed | unit 全程无 failed 记录(kill 瞬间除外) |
| schedule_monitor: missed(漏跑) | **看见了且发了 ~17 封 SEVERE**,但每封只说「漏跑 计划<单槽位>」,无链路级语义;单看像瞬时故障 | alert_state.json 12-17 六键+12-18 十键 last_alerted 实值 |
| schedule_monitor: dur>900s(执行耗时) | `_dur = s.get("last_duration_sec")` = null(无结束行)→ `if _dur is not None` 直接跳过;**该检查只对「完成的任务」生效,挂死轮永不触发** | schedule_monitor.sh:2410-2418(注释「只检查最近 24h 内完成的任务」) |
| schedule_monitor: in-progress 判定 | 前段(6h 内)判 "running" → 只影响恢复 hold,无挂死告警;**后段判 "stale" 时判词错误:「无结束行的陈旧起点,任务实际已结束」——实际还活着**,只打日志不告警,反而成为消音器。23h 里 14:15+6h=20:15 起每 15min 打一行 stale,零动作 | schedule_monitor.sh:2441-2443 + 日志 93129 起 60+ 行 |
| schedule_monitor: R2 时效滞后 | **唯一语义准确的通道,15:00 确实发了 SEVERE**;但 active 后抑制不重发,24h 强制升级差 1.5h 没等到(suppress_count=6) | alert_state.json r2_intraday_lag 全记录 |
| ops_monitor | 只比「已登记 unit 集合」与 timer 调度态(NextElapse),不判运行时长 | check_exec_timers_fresh.py 头注释 |
| check_exec_timers_fresh | 只防「timer 静默停止」(LastTriggerUSec 不推进);本例 timer 一直正常触发(触发后 no-op),LastTriggerUSec 持续推进 → 看不见;且只覆盖 7 个执行器 timer 不含 intraday | 脚本头注释判定口径 |
| cloud_unit_patrol | 只查 unit 配置漂移/登记表对称差,不查运行时 | cloud_unit_patrol.sh 三段审计 |
| self_heal | heal 触发基于退出记录/产物新鲜度判定;本次 23h 未触发(事实);无运行时长维度 | self_heal_state.json 全程无 intraday heal 记录 |

**盲区定性一句话:全链 115 个 unit,没有任何一个通道检查「service 运行时长」(ActiveEnterTimestamp 距今);TimeoutStartSec=0 存量 14 个 unit 全部具备「挂死可无限存活」条件。**

### 第五层(「零告警」需要修正 + 一个必须核对的矛盾)
- alert_state.json 实锤:12-17 15:00:20 的 R2 滞后 SEVERE 与 12-17 14:45~21:00 六封、12-18 09:45~12:00 十封 missed SEVERE,notify_sent 判据(解析 notify.py 输出「已发出 email/feishu」)均标记已发出
- **与主控「零告警」口径冲突**,两种可能:①邮件已发但用户没收到/没识别(垃圾箱、过滤规则、被淹没——单槽位漏跑语气弱);②notify.py 的「已发出」= Resend API 接受,不保证收件箱送达
- **主控需与用户核对**:邮箱(含垃圾箱)12-17 14:45~16:00 / 21:00、12-18 09:45~12:00 是否收到「SEVERE: intraday_snapshot 漏跑 计划<HH:MM>」以及 12-17 15:00「SEVERE: R2 intraday_snapshot.json 时效滞后」邮件。若确实一封未收 → notify/Resend 链路是更严重的一层失守,需单独排查(#240/#241「告警发不出」家族)

## 3. 举一反三:同模式「挂死可无限存活」面清单(云上 grep 实测 2026-12-19)

`grep -l 'TimeoutStartSec=0' /etc/systemd/system/trade-*.service` = **14 个**:
1. trade-backfill-evening.service
2. trade-etf-national-team.service
3. trade-futures-backfill.service
4. trade-intraday-snapshot.service(本次事故主角)
5. trade-lab-auto.service
6. trade-lhb-backfill.service
7. trade-pf-stage0-manager.service
8. trade-pf-stage0-nav.service
9. trade-pf-stage0-risk.service
10. trade-public-fund-full.service
11. trade-public-fund-quarterly.service
12. trade-turnover-backfill.service
13. trade-update-all.service
14. trade-us-stock-morning.service

这些 unit 内 ExecStart 脚本只要在任意外呼处无超时兜底(akshare 族接口大量无 timeout),同病即可复发。高危排序:高频盘中任务(intraday,15min 节律,断供最伤)> 每日长任务(update_all/backfill)。
另:同款 akshare 无 timeout 风险不止 intraday 链——凡 `ak.*` 调用未包 socket 兜底/daemon 线程的调用点同病(概念路径即漏网实例,修复时按「外呼点全量清点」执行,不只修概念一处)。

## 4. 方案(§5.7 三件套;A/B/C 为根治组,D/E 为增强/核对)

### 方案 A(治本-采集层):概念采集加超时兜底(daemon 线程模式)
- **可修正的依据**:`index_backfill.py:216-218` 无兜底调用;akshare 源码 `stock_board_concept_ths.py:108` requests.get 无 timeout;同文件 `intraday_snapshot.py:1655-1671` 已有 daemon 线程兜底先例(注释明证 setdefaulttimeout 对 requests 无效);挂死进程 CPU 3.662s/23h 实证「无超时外呼可无限挂」
- **改法**:`fetch_concept_realtime()` 循环内对 `_ths_concept_info_fetch` 整体调用(它内部含概念名映射+快照两步无 timeout requests,须整体包)套 daemon 线程 + `join(15)`;超时返回空记 fail,继续下一概念。同时按 §23.3 举一反三:清点 intraday 链全部 `ak.*` 外呼点,无兜底的一并补(行业 summary 现有 setdefaulttimeout 对 requests 同样无效——1687 注释自己承认——也应换 daemon 线程模式,列为同批修复项)
- **实现预期**:同花顺再假死时,单概念最多等 15s 即跳过,日志打出「概念实时采集完成:N/27(失败 27-N)」,快照继续走完剩余步骤(商品/fx/分时序列),整轮 ~10min 内正常结束退出 → 不再挂死,损失=概念维度缺数而非全链 23h
- **证据用例**:①单测:monkeypatch `ak.stock_board_concept_info_ths` 为 `time.sleep(9999)`,断言 `fetch_concept_realtime()` 在 ~15s×首批内返回且 fail>0;②实跑:`bash scripts/intraday_snapshot.sh force` 一轮,日志含「概念实时采集完成」行;③对照正常轮 27/27 不受影响(回归)

### 方案 B(治本-systemd 层):TimeoutStartSec 有限化
- **可修正的依据**:unit 实文 `TimeoutStartSec=0`;正常轮实测 ~7min(400 run 全配对、286s 正常、900s 阈值 3 倍裕量,schedule_monitor.sh:2035 注释);timer 周期 15min;timer no-op 只发生在 service active 时,被超时杀后 inactive,下一槽位正常起新实例
- **改法**:trade-intraday-snapshot.service `TimeoutStartSec=0` → `=1200`(20min,正常 7min 的 ~3 倍)。**必须走 L55 四副本同步链**:unit 生成源 docs/deploy(systemd-units-*.md)→ gen_systemd_units 生成 → 云上 daemon-reload → 刷新快照 → `scripts/systemd_timeout_gradient_audit.py --check-snapshot` 绿;其余 13 个 unit 同批逐个评:高频短任务给紧值(正常耗时的 3 倍),长任务(update_all/backfill)按最坏路径复算(重试次数×单次超时+退避,L55 教训),不能一刀切
- **实现预期**:同类挂死单轮最多 20min 被杀(exit=timeout/failed)→ check_failed_units 通道与 schedule_monitor exit!=0 通道都可见 → 下一槽位(15min 内)自动恢复;损失 1-2 槽位而非 23h
- **证据用例**:①`systemctl show trade-intraday-snapshot -p TimeoutStartUSec` = 20min;②演练:force 轮 + 屏蔽同花顺域名(/etc/hosts 指向黑洞)模拟挂死,20min 后 systemd kill 留 timeout 记录,次一槽位 timer 正常触发成功;③timeout_gradient_audit 双向挂点绿

### 方案 C(监控补盲):「unit 运行时长」挂死检测(最小改动,推荐挂 schedule_monitor)
- **可修正的依据**:九通道盘点实锤无一查运行时长;systemd 真值可用 `systemctl show <unit> -p ActiveState -p ActiveEnterTimestamp`;正常轮 7min/286s 分布(400 run 实测)→ 阈值 1800s(30min)有 >6 倍裕量,不误报。**「慢与死」区分(memory slow-test-misread-as-hang / agent 静默停死同精神)**:慢的极端=900s 级(有既有告警管),死=无结束行且 unit active 超常运行;运行时长判定天然只抓死不抓慢
- **改法**:schedule_monitor(15min 节律+alert_state 去重基建现成)加一档:高频 oneshot 任务表(intraday 等)中 unit `ActiveState=active` 且 `now - ActiveEnterTimestamp > 1800s` → SEVERE「任务挂死」(key=`unit_hang|<task>`,复用 24h 强制升级)。**同批修 in-progress-stale 判词**(schedule_monitor.sh:2441-2443):stale 分支交叉 unit 真值,active 且 >6h 无结束行 → 直接挂死 SEVERE(消音器变探测器,双保险)
- **实现预期**:同类挂死 30min 内必有一封语义明确邮件「SEVERE: intraday_snapshot unit 挂死(active 31min,正常一轮 7min)」;本例若在位,14:45 前即报警
- **证据用例**:①单测:mock unit_states(ActiveState=active, ActiveEnterTimestamp=now-2h)断言产出 SEVERE 事件;②误报关:回放近 30 天该 unit ActiveEnter/退出对账,正常轮 0 次超 20min;③演练同方案 B ②,断言 15min 内收到挂死邮件

### 方案 D(增强-通知有效性):missed 单槽位信聚合升级
- **依据**:实测 12-17 六封+12-18 十封单槽位 missed SEVERE 全发了,但无一封表达链路级事实,主控口径仍是「零告警」(说明单槽位信没有产生行动)
- **改法**:同任务当日 missed 槽位累计 ≥3 → 追加一封聚合 SEVERE(「intraday_snapshot 当日已漏 3+ 槽,疑似链路挂死/断供」)
- **实现预期**:同场景 12-17 ~15:15 即出现链路级措辞邮件
- **证据用例**:单测 mock 3 个 missed 槽位断言聚合事件;回放 12-17 alert_state 数据断言本应触发

### 方案 E(核对动作,主控执行):邮件送达核实
- 见 §2 第五层。主控与用户核对 12-17 14:45~16:00/21:00、12-18 09:45~12:00 的 SEVERE 邮件是否出现在收件箱(含垃圾箱);若零收到 → notify/Resend 链路单独开查(「已发出」≠送达)

## 5. 已验证方法/数据源清单
- 云上 journalctl trade-intraday-snapshot.service(12-17 13:30~12-18 13:40 全窗)+ trade-kelly-intraday-rerun.service
- 云上 unit/timer 实文:/etc/systemd/system/trade-intraday-snapshot.{service,timer}(OnCalendar 30 槽位表)
- 挂死轮日志全文:intraday_snapshot_20261217_1415.log(1869B)+ 正常轮对照 20261218_1323.log
- 云上 launchd.log:schedule_monitor_launchd.log 92,850-93,500 行段(12-17 14:15~15:15 逐轮)+ missed/in-progress-stale/r2-lag 全轨迹
- 云上 data/alert_state.json:r2_intraday_lag + 全部 missed|intraday_snapshot|*|2026-12-17/18 键(notified_at/channels/suppress_count)
- 生产代码:app/collector/intraday_snapshot.py(build_snapshot/fetch_concept_realtime/687-699/1655-1671)、app/collector/index_backfill.py(_ths_concept_info_fetch 203-221)、scripts/intraday_snapshot.sh(锁 watchdog 45-54)、scripts/schedule_monitor.sh(missed 745-820/dur 2410-2418/in-progress-stale 2441/R2 4080-4160)
- akshare venv 源码:stock_feature/stock_board_concept_ths.py:108(requests.get 无 timeout)
- 监控面盘点:check_exec_timers_fresh.py / cloud_unit_patrol.sh / ops_monitor / self_heal_core.py 头注释与判定口径
- TimeoutStartSec=0 存量:云上 grep 14 个 service
- WebSearch 佐证 akshare 挂死社区先例:未完成(代理 400 挡),但 akshare 源码无 timeout 为一手实锤,不影响结论

## 6. 未验证项(诚实标注)
- 同花顺接口 12-17 14:15 时段对端状态(外部系统不可回溯):只能由「kill 后重跑即恢复 + 198 次历史正常」反推偶发假死
- 邮件是否真送达用户收件箱:alert_state 只能证明 notify.py 报告「已发出」(API 接受),需方案 E 人工核对
- 39/39 进度条具体函数归属(fetch_index_realtime 的 39 指数批量):不影响挂死点定位(39/39 与概念完成行之间的唯一代码路径就是 fetch_concept_realtime),未深挖
- 12-18 13:23 主控 kill 的具体命令(kill/systemctl stop/restart):journalctl 只见 status=15/TERM + 同秒新 Starting,操作细节未取证
