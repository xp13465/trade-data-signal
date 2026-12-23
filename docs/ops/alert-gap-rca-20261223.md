# 仿真交易零成交告警盲区 RCA（2026-12-21 ~ 12-23）

> 调研角色：researcher（只读）。调研时点：2026-12-23 22:01 CST。
> 数据源：本机仓库源码/文档 + 云上生产机 122.51.111.173 只读（systemd/journal/日志/sqlite ro）。
> 结论口径：每个判断均带 `文件:行号`、命令输出或数据值；未验证项单列。

## 先纠正一个前提（实测）

“系统没有任何告警”这个说法在**交付层**不成立，但在**业务层**成立：

- 12-22 22:45:13 / 23:00:15 / 23:30:13，云上确实发了 3 封 critical（邮件+飞书），key=`failed_units_patrol`，正文点名 `trade-sim-trade@signal.service`（`/home/ubuntu/code/trade-data/data/alerts/latest.md` L327/L334/L348；`alert_ledger.jsonl` 三条同 ts 记录，channels email/feishu=true）。
- 但这 3 封讲的是“云上 unit 巡检发现异常”，**没有一个字说“明天仿真没有买入、09:50 会零成交”**；而且 12-23 白天同集合被降噪成“不直发”，再没有任何提醒。
- 唯一一条业务级检查 `check_sim_trade_days` 在 12-22 23:00 就发现了缺 signal（日志 L98737），但它是 warning 档，默认并进 **23:25 当日摘要**；这条摘要的 day=2026-12-23，至今（12-23 22:01）还没发出去（alert_digest_state.last_sent_day=2026-12-22）。
- 12-23 09:50 `buy_fill` 正常退出（signals=0 / orders=0 / fills=0，exit 0），所有监控都判健康。

所以准确的结论是：**“任务跑了没”有告警，“业务结果对不对”没有任何告警**。

---

## 1. 一句话结论

12-21/22 零成交是按设计的空计划（有信号但全被未入样/降亏过滤筛掉）；12-23 零成交是真故障——12-22 22:30 计划本来有 1 只 `159059 电力ETF大成`，22:45 signal 阶段因交易日历只到 20261231、算不出 D+10 卖出日而 exit=1，没有写 `trigger_run`，次日 09:50 `buy_fill` 找不到信号，0 单 0 成交、exit 0。

监控体系的病灶不是“检查器太少”，而是模型错了：**全部盯进程/退出码/阈值，没有盯“计划 N 只 → 定格 N 只 → 成交 N 只”的业务结果；零值天然静默；业务级异常被降级到次日摘要；降噪按“集合”不按“业务影响”；两条执行链（计划/真实链 vs 仿真链）没有对账；检查器自己判不了时只打印不告警；4 个 sim stage timer 不在 timer 存活/漏跑看门狗里。**

---

## 2. 逐日事实表（云上实测）

| 交易日 T | T-1 22:30 计划 | T-1 22:45 signal（T 日买入的定格） | T 09:50 buy_fill | T 日买入成交 | 当天业务告警 |
|---|---|---|---|---|---|
| 12-21 | 12-18 计划 empty | 12-18 signal rows=0（正常） | signals=0 / fills=0，exit 0 | 0 | 无（Feishu 仅“明日买入计划 12-18(空)”） |
| 12-22 | 12-21 计划 empty（5 个未入样 + 2 个降亏剔除） | 12-21 signal rows=0（正常） | signals=0 / fills=0，exit 0 | 0 | 无（Feishu 仅“明日买入计划 12-21(空)”） |
| 12-23 | **12-22 计划非空：159059 电力ETF大成, buy_aux, track 79.9, buy_date=20261223** | **12-22 22:45 signal exit=1，无 trigger_run** | **signals=0 / orders=0 / fills=0，exit 0** | **0（直到 17:35 人工补跑才出现 1 笔）** | 22:45/23:00/23:30 三封 unit critical；业务 warning 卡在摘要 |

12-22 计划原文（云上 `static-site/data/nextday_plan.json`，mtime 12-22 22:30，至今仍在线）：

```json
{"date":"20261222","today":"20261222","is_trading_day":true,"next_trading_day":"20261223",
 "plan":[{"etf_code":"159059","etf_name":"电力ETF大成","prev_close":0.985,"amount":10000,
          "signal":"buy_aux","track_score":79.9,"signal_date":"20261222","buy_date":"20261223"}]}
```

12-22 22:31 计划通知 `key=nextday_plan_20261222`（tier=notice，email=false，feishu=true）已发；计划日志 L13083 `notify: 明日买入计划 20261222`。也就是说：**用户看到“明天买 159059”，仿真却没买。**

失败原文（云上 `data/logs/sim_trade_systemd.log:88`）：

```
交易日历不足: 无法计算 20261222 的 D+10 卖出日
```

systemd 实况：`trade-sim-trade@signal.service` 自 **Tue 2026-12-22 22:45:00 CST** 起 `failed (exit-code, status=1)`，直到 12-23 22:01 仍未 reset（次日 22:45 定时触发前一直 failed）。

---

## 3. 告警面盘点（与仿真链相关，只列会“叫”的）

| 检查器/链路 | 监控什么 | 挂载/频率 | 档位/去重 | 本次表现 |
|---|---|---|---|---|
| `check_failed_units.py` | systemd unit exit≠0 + 9 个巡检者 timer 存活 | schedule_monitor 每 15min 调 | critical（`--severe`）；同集合当日只报一次、新增立即报、次日同集合 7 天内转 repeat-set-digest | **报了**：12-22 22:45/23:00/23:30 三封，正文点名 signal unit；12-23 同集合 → 不直发、只进摘要 |
| `check_sim_trade_days.py` | 四阶段 `sim_trade_event.trigger_run` 是否存在（**只判有没有跑**） | schedule_monitor 尾每 15min，`--notify --strict` | warning；key `sim_missing_{stage}_{date}`，6h 去重 | **发现了**：12-22 23:00 首个 MISSING；但 warning→23:25 摘要，至今未送达 |
| `check_sim_trade_fills.py` | 只看**新成交**（rowid 水位） | `trade-sim-fill-watch.timer` 每 15min | critical/每笔 fill；30 天 per fill | **零成交完全静默**（L335-337：无新成交 exit 0 零输出零告警） |
| `check_sim_fill_feasibility.py` | 已落账成交价是否在 bar 区间/时点语义 | export 链闸门，非独立告警 | 无外发 | 与“零成交”无关 |
| `check_sim_trade_trigger_consistency.py` | DB ↔ JSONL ↔ 成交双向一致 | export 链闸门 | 无外发 | 完整性，非业务量 |
| `check_sim_trade_append_only.py` / `retention.py` | 账本 append-only / 备份留存 | 闸门/未挂告警 | 无外发 | 完整性，非业务量 |
| `check_exec_timers_fresh.py` | 7 个执行器 timer 静默停止 | `trade-exec-timer-watch.timer` 09:58/15:15/23:15 | critical；24h key | 只含 `trade-sim-reconcile.timer`，**不含 4 个 sim stage timer**（L142-149） |
| `schedule_monitor.sh TASKS` | 14 个任务的漏跑/退出 | 每 15min | critical | **不含 4 个 sim stage timer**（TASKS 表 L113-250） |
| `check_data_integrity.py` | nextday_plan 存在/字段/日期 | deploy 闸门 | notice/critical | `empty:true` 是合法态（L2459-2465），不做计划 vs 成交对账 |
| `check_data_gap_alerts.py` checker 19 | 交易日历未来余量 | 22:35 `trade-check-data-gap.timer` | <30 warn / <10 severe | **12-23 才加**（L2242-2290）；12-22 22:35 若在位，7 个未来交易日→severe，本可提前 10 分钟报 |
| `nextday_plan_generator.py` / `nextday_plan.sh` | 计划生成失败 | 22:30 | critical | 生成链**没失败**：D+10 算不出仍 exit 0，写出 `sell_date=null` 的 steps |
| `exec_alerts.py` | order_failed/tail_failed/breaker 等 6 类 | 真实执行链 | critical/24h | 12-23 14:58 报了真实链卖出失败（position_insufficient），但不是 sim 零成交 |
| `check_monitor_heartbeat.py` | schedule_monitor 心跳 | 每 15min | stale 30min→severe | 监控进程活着；**不代表业务检查器判得对** |

---

## 4. 四个断点逐一回答

### a) 22:30 计划生成失败 / 空计划

- **硬失败有覆盖**：生成器非零 → `nextday_plan.sh` severe + schedule_monitor 退出码 + failed unit。
- **本次不是硬失败，而是“部分成功”没被发现**：`nextday_plan_generator.py:1534-1536` 算不出 D+10 时 `sell_date=None` 照样写 `auto_trade_steps`（云上实测 12-23 159059 的 seq5：`"sell_date": null`，`expected_range` 写成“第 10 个交易日(None)收盘…”），计划仍 exit 0 并把“明日买入计划 159059”发出去。15 分钟后 sim signal 才因为同一件事 exit=1。**生成层没有 fail-fast，等于把故障推迟到不可观测的下一段。**
- **空计划是合法态、不告警**：`check_data_integrity.py:2464-2465` 明确空计划不误报；12-21/22 的“连续空计划”只有 Feishu notice，没有“连续 N 日有信号但仿真全空”的异常检测。用户于是看到“天天有买信号、仿真天天不买”。

### b) 22:45 signal 冻结 exit=1

- **有检查器，而且触发了**：`check_failed_units` 22:45/23:00/23:30 三封 critical，正文点名 `trade-sim-trade@signal.service`。
- **为什么用户感觉没报**：
  1. 主题是“云上 unit 巡检发现异常(1 项)”，正文是 `systemctl status/journalctl` 的运维话术，**不映射业务后果**（“明天 159059 不会买”）；
  2. 同期有 overfit-monitor 连续 5 天失败、r2-consistency、ops-monitor 等噪声（`failed_units_patrol_state.json`: first_fail 12-17、consecutive_days=5；12-22 15:30 还有“近 7 天出现 5 天，升级 critical”），unit 告警已脱敏成背景音；
  3. 12-23 00:00 起同集合走 repeat-set-digest（`check_failed_units.py:1073-1100`），白天业务影响真正发生时**不再提醒**。
- **业务级检查发现但送不出去**：`check_sim_trade_days` 23:00 已输出 `MISSING stage=signal date=20261222 level=FAIL`，但 `do_notify` 固定 `--tier warning`（L192）；warning 批默认并入 23:25 摘要（`notify.py:4118-4131`，明确“23:25 出线，不即时直发”）；摘要每天 23:25 后只发一次（`ALERT_DIGEST_HM="23:25"`，L1016；发送条件 L4460-4461）。23:00 入的 warning 到 23:30 才到期，已错过 12-22 的摘要窗口，只能等 12-23 23:25。实测 `alert_digest.jsonl` 该条 `ts=2026-12-23 06:00:22, reason=warning_batch_digest_only, hits=3`；`alert_digest_state.json last_sent_day=2026-12-22`；`latest.md`/`alert_ledger.jsonl` 搜“模拟交易缺日”= 0 条。

### c) 09:50 buy_fill 失败 / 零成交

- **真失败（exit≠0）有覆盖**：failed unit。
- **本次是“成功退出但零结果”**：12-23 09:50 `trigger_run` 原文 `{"stage":"buy_fill","date":"20261223","signals":0,"orders":0,"fills":0,"fill_failed":0,"alerts":[]}`，exit 0、unit finished。`check_sim_trade_days` 看到 `trigger_run` 就判 OK；`check_sim_trade_fills` 看到“无新成交”就 exit 0；`check_sim_fill_feasibility` 没有成交可查；export 链正常。**零值在所有检查器里都是“健康”。**
- 结果：09:50 这个真正该报警的时点，一条业务告警都没有；用户直到 14:58 真实链报“卖出 position_insufficient”、17:45 人工补跑后的成交通知，才看到和仿真有关的东西。

### d) 首页可买信号数 vs 仿真当日买入数长期矛盾

- **没有任何检查器消费这两边**：全仓 grep，`sim_trade_fill` 只出现在 DB/完整性/导出脚本；`nextday_plan` 只进 `check_data_integrity` 的结构校验；没有“计划/auto_trade_steps 的 buy 列表 vs sim 的 signal/fill”对账。
- **矛盾的两个来源**：
  1. **设计口径**：首页/计划链的“可买”= 有信号 + 入样 + 过 AI 降亏 K=1；最近 13 个交易日信号全是债券/商品/港股/美股/熊市 special，被筛光（`docs/ops/simbuy-research-20261222.md` §3 层1：未入样 37 + 降亏 11；云上 `signal_daily` 实测 12-21 买入类 7 个、12-22 买入类 8 个，计划却空/只有 1 个）。
  2. **真故障**：12-22 计划非空 1 只，sim 因日历崩了没定格。
- **#413（12-22）已经把“看到可买=可以仿真买”写成口径契约**（`static-site/app.js:2476`、`app.js:6886`、`scripts/tests/test_413_s06_oor_continuation_20261222.py` 头注释；pending #413 done），但**这条契约没有运行时监控**。本次日历故障正好从另一条路径把它打破。
- 另外两条相邻事实：
  - 12-17 `us_spx` 晚到信号：`auto_trade_steps` 回填了 513650，仿真链只消费当日 plan，没补 → 真实漏买（`simbuy-research-20261222.md` §3 补充；pending #411 仍待立项）。
  - 12-23 真实链 09:15 对 159059 用 MockBroker 假价 1.125 误判涨停拒单，seq1/2/3 全 skipped；该链 summary 只把状态标 failed，不发告警（`nextday_exec.py:1246-1273`），#417 已修假价根因，但“当日未成交不告警”的洞仍在。

---

## 5. 12-19~12-23 告警历史与被静默吞掉的真故障

已发出的（`alert_ledger.jsonl` 实测）：

| 时间 | tier/key | 内容 | 渠道 |
|---|---|---|---|
| 12-19 00:16 | critical `deploy_check_version_fail` ×2 | deploy 版本一致性失败 | 邮件+飞书 |
| 12-19/20/21 23:30 | digest | 当日合并 5/2/6 条 | 邮件+飞书 |
| 12-21 23:32 | critical `deploy_r2_upload_fail` | R2 上传失败 | 邮件+飞书 |
| 12-22 15:30 | critical `failed_units_patrol` | failed unit 近 7 天出现 5 天，升级 | 邮件+飞书 |
| 12-22 22:45 / 23:00 / 23:30 | critical `failed_units_patrol` | failed unit 1 项，正文含 `trade-sim-trade@signal.service` | 邮件+飞书 |
| 12-22 23:25 | critical `r2_consistency_fail` | 三站一致性失败 | 邮件+飞书 |
| 12-22 23:30 | digest | 当日合并 8 条（r2 2/recovery 3/history_overwrite 1/warning_batch 2） | 邮件+飞书 |
| 12-23 14:58 | critical `exec_order_failed_20261223_159059` | 真实链 D+10 卖出 position_insufficient | 邮件+飞书 |
| 12-23 17:45 | critical `sim_fill_notify|15d6...` | 仿真买入成交 159059 @0.989（人工补跑后） | 邮件+飞书 |
| 12-23 19:09 | critical `deploy_r2_upload_fail` | R2 上传失败 | 邮件+飞书 |

被静默吞掉/没能送达的：

1. **12-22 22:45 signal 失败的“业务后果”**：unit 告警有，业务告警无。
2. **12-23 09:50 仿真零成交**：所有检查器判健康，零告警。
3. **12-22 23:00 的缺 signal 业务告警**：warning 进摘要，12-22 23:30 摘要不含它（无“模拟交易缺日”字样），最早 12-23 23:25 才可能出线；出线前已被人工补跑“修绿”（17:45 `SIM_DAYS_OK`），没有任何“补跑/迟到”告警。
4. **13 个交易日连续空计划**：只有 Feishu“明日买入计划(空)”notice，没有“连续 N 日有信号但仿真全空”的异常检测，用户只能自己发现。
5. **12-17 513650 晚到信号两链分叉**：`auto_trade_steps` 有回填行、`sim_trade_signal` 无行，无对账告警（#411 已立项未做）。
6. **12-23 真实链 09:15 假价误拒**：seq1/2/3 skipped 不是 order_failed，不触发 `exec_alerts`；#417 已修根因，但当日未成交仍不告警。

---

## 6. 结构性判断：告警模型到底哪里错了

1. **只监控“有没有跑”，不监控“跑出什么”**：`check_sim_trade_days.py:23-25` 自己写明“只判有没有跑，不判跑得对不对”；`schedule_monitor.sh:5240` 同口径。`trigger_run` 在空跑时也写，所以“跑了 0 只”和“跑了 3 只”在监控眼里一模一样。
2. **只监控 exit code，不监控业务量**：`buy_fill` 09:50 `signals=0/orders=0/fills=0` 但 exit 0；`check_failed_units` 只认 unit exit≠0；`schedule_monitor` 的退出码通道同理。
3. **阈值型告警对“零值”天然盲**：`check_sim_trade_fills.py:335-337` 把“无新成交”定义为健康；所有数据缺口检查都是“落后 ≥N 交易日/覆盖 <N”，没有“应有 N 只、实际 0 只”的下限断言。
4. **业务级告警被降级到日摘要，时效错配**：`check_sim_trade_days` warning → `notify.py:4118-4131` 并入 23:25 摘要；`ALERT_DIGEST_HM=23:25`、发送条件 `last_sent_day < today`（L4460-4461）。任何 23:25 之后入队的 warning 都要等 24 小时。业务事故等不起。
5. **降噪按“集合”不按“业务影响”**：`check_failed_units` 的 same-set/repeat-set 抑制（L1073-1100）在 12-22 夜里连报 3 次后，12-23 白天真正该提醒时静默；unit 告警还混着 overfit-monitor 连续 5 天失败，形成“狼来了”。
6. **告警语义不映射业务后果**：主题/正文是 unit 名 + `systemctl status`，没有“明日 1 只计划未定格 → 09:50 零成交”。
7. **两条执行链没有对账**：计划/真实链（`nextday_plan.json`、`auto_trade_steps.json`、`nextday_exec`）与仿真链（`sim_trade_signal/order/fill`）各自跑、各自报，谁都不检查“同一天同一只标的是不是都买了”。12-16 513650、12-22 159059、12-23 真实链假价误拒，都是这条缝。
8. **检查器自身“判不了”只打印不告警**：`schedule_monitor.sh:5258-5261` 对 `check_sim_trade_days` rc=2（日历/DB 缺失）只 `print("[warn] ...")`，不 notify；`check_monitor_heartbeat` 只证明 schedule_monitor 进程活着，不证明业务检查器判得对。`WATCHMAN_UNITS`（`alert_denoise_rules.py:127-141`）9 个里没有 sim-fill-watch，也没有 4 个 sim stage timer；`check_exec_timers_fresh` 只含 sim-reconcile。**timer 被停/被删时，sim 链只能等 `check_sim_trade_days` 的 warning（再进摘要），等于没有及时告警。**

---

## 7. 改进方案（§5.7 三件套，按优先级）

> 已落地、不重复做：2027 交易日历补齐 + `refresh_trade_dates` 并集 + checker 19 余量守卫（`138a20a2c`，`docs/ops/trade-calendar-fix-20261223.md`）；#413 首页/仿真 S06 超覆盖口径统一；#410 空计划原因透出（lab/admin）；#417 真实链真实行情；#391 成交看门狗。下面只补仍然缺的“业务结果监控”。

### P0-1（最高）新增“仿真链业务结果对账”检查器 `check_sim_trade_result.py`

**依据**
- `check_sim_trade_days.py` 只看 `trigger_run` 存在（L23-25、L119-139），不看 payload 里的 `rows/signals/fills`；
- 12-23 09:50 `trigger_run` 实测 `signals=0, orders=0, fills=0`，而 12-22 计划有 1 只 159059；
- `check_sim_trade_fills.py:335-337` 零成交静默；
- 全仓没有任何脚本同时消费 `auto_trade_steps/nextday_plan` 与 `sim_trade_signal/fill`。

**实现预期（X→Y）**
- 交易日 D 的 10:05 和 15:20 两拍：
  - 期望买入列表 = `auto_trade_steps.json` 中 `date=D, action=buy, seq=1` 的标的（含 backfilled 标记）；当日可用 `nextday_plan.json` 交叉核对。
  - 实际定格 = `sim_trade_signal` effective 行（exec_date=D，未被 supersede）；实际成交 = `sim_trade_fill` join order（fill_date=D, side=buy）。
  - `expected>0 且 signals=0` → **critical** `sim_result_signal_missing|D|code`；
  - `signals>0 且 fills=0 且无 fill_failed/no_price 事件` → **critical** `sim_result_fill_missing|D|code`；
  - `expected N, fills M<N` 且无失败事件 → **critical** 未完成；
  - `expected=0（空计划）` → 不告警（设计内）。
- X→Y：12-23 10:05 会发“计划 1 只 159059 / 定格 0 / 成交 0”的 critical（当前为 0 条），检测时点从“用户发现”变成“10:05”。

**证据用例（事先写定、可独立复现）**
1. `test_incident_20261223_zero_fill_alerts`：fixture = 12-22 plan/auto_trade_steps 含 159059、sim 表为空；`--now 2026-12-23T10:05:00+08:00` → rc=1，notify 捕获到 severe，subject 含 `159059`。
2. `test_normal_day_no_alert`：expected 1 / signal 1 / fill 1 → rc=0。
3. `test_empty_plan_no_alert`：expected 0 → rc=0。
4. `test_partial_fill_alerts`：expected 2 / fill 1 / 无失败事件 → rc=1。
5. `test_as_of_ignores_late_backfill`：用云上 `sim_trade.db` 只读副本，`--as-of 2026-12-23T10:05`（忽略 17:31/17:35 人工补跑行）→ 仍报 missing。**这条专门防“补跑把历史修绿、事故再也看不见”**。

### P0-2 业务缺日提级直发（改 `check_sim_trade_days.py`）

**依据**
- L192 固定 `--tier warning`；`notify.py:4118-4131` warning 默认并入 23:25 摘要；`ALERT_DIGEST_HM=23:25`、`last_sent_day` 每日一次（L4460-4461）；
- 实测该 warning 条目 `alert_digest.jsonl ts=2026-12-23 06:00:22 reason=warning_batch_digest_only`，`alert_digest_state.last_sent_day=2026-12-22`，至今未外发；`latest.md` 搜“模拟交易缺日”=0。

**实现预期**
- `stage in ("signal","buy_fill")` 缺失 → `--severe`（critical）**直发**，不进 warning buffer；`sell_order/settle` 保持 warning。
- X→Y：12-22 23:00 检测 → 23:01 前收到 critical 邮件；检测到送达从“≥24h/从未”变成“<1min”。

**证据用例**
1. `test_signal_missing_uses_severe`：fixture 缺 signal 20261222，`--now 2026-12-22T23:05` → 捕获 `--severe`，不走 defer_warning。
2. `test_buy_fill_missing_uses_severe`：fixture 缺 buy_fill 20261223，`--now 10:06` → severe。
3. `test_sell_settle_remain_warning`：缺 sell_order/settle → 仍 warning（不扩大告警面）。
4. 生产回放：云上 DB 副本 `--date 20261222 --now 2026-12-22T23:05`，断言 notify 参数与 `notify_sent`。

### P0-3 计划生成层 fail-fast：D+10 不可算就不许出“正常计划”

**依据**
- `nextday_plan_generator.py:1534-1536`：`sell_date = _nth_trading_day_after(...) if trade_dates else ""`，算不出仍写 `_build_steps_for_plan(p, now, sell_date)`；云上 `auto_trade_steps` 12-23 159059 seq5 实测 `"sell_date": null`、`"expected_range": "第 10 个交易日(None)收盘市价卖出..."`；
- 同一份计划的 signal 阶段在 `sim_trade_trigger.py:490` 用 `nth_trading_day_after(...) or ""` 后直接 `raise SystemExit`；
- 12-22 22:30 生成器 exit 0 并把“明日买入计划 159059”发出去，15 分钟后 signal 才崩。

**实现预期**
- 计划非空且任一 `sell_date` 为空 → 记 error、**不发“明日买入计划”通知**、exit 非 0，由 `nextday_plan.sh` severe 告警；`auto_trade_steps` 不写该组。
- X→Y：12-22 22:30 就收到“交易日历不足，无法生成 159059 完整卖出计划”的 critical；22:45 的静默崩溃不会发生。

**证据用例**
1. 用截断到 20261231 的 `trade_dates.txt`（事故态）+ 含 20261222 信号的 fixture 跑生成器 → 断言 rc≠0、notify severe、`auto_trade_steps` 无新行、计划通知未发。
2. 正常 2027 日历 → rc=0，plan/steps 完整（sell_date 非空）。
3. 空计划日 → rc=0（不误伤）。

### P1-1 “可买=可仿真买”运行时一致性 + 空计划可解释

**依据**
- #413 已把它写成口径契约（`app.js:2476`/`6886`、`test_413_s06_oor_continuation_20261222.py` 头注释），但只在 S06 兜底这一条路径上做了回归测试，没有运行时对账；
- `auto_trade_steps`（真实链）12-23 有 159059 buy，sim 无 signal；12-17 有 513650 回填 buy，sim 无 signal（`simbuy-research-20261222.md` §3 补充）；
- 空计划原因 `empty_reason/empty_detail` 已有（`nextday_plan_generator.py:901-931`、L1612-1615），但只进 lab/admin（#410），没有“连续 N 日空计划但每天有买信号”的告警。

**实现预期**
- 复用 P0-1 的对账结果：`auto_trade_steps` 有 buy、`sim_trade_signal` 无 → 除 critical 外，在告警正文列出 `backfilled=true`（历史回填不追补）与当日 plan 的差异；
- 连续 3 个交易日 `plan.empty=true` 且 `signal_daily` 买入信号 >0 → 发一条 **notice/warning**（不是 critical），正文带 `empty_detail`（未入样 X / 降亏剔除 Y），走 Feishu/邮件可见；避免“天天有信号、仿真天天不买”只能靠用户自己发现。
- X→Y：用户在 12-21 晚就能看到“连续 N 日空计划：未入样 5 + 降亏 2”，而不是等 12-22 问“怎么没买”。

**证据用例**
1. fixture：3 个交易日 empty_detail 非空 + signal_daily 买信号 >0 → 第 3 天触发 notice，前 2 天不触发。
2. fixture：正常空计划（无买信号）→ 不触发。
3. fixture：auto_trade_steps 回填 513650 buy_date=20261217、sim 无 signal → 触发“两链分叉”告警（标注 backfilled，不冒充当日新故障）。

### P1-2 检查器存活 / 不可判定 / 摘要积压

**依据**
- `schedule_monitor.sh:5258-5261`：sim-days rc=2 只 `print("[warn] ...")`，不 notify；
- `WATCHMAN_UNITS`（`alert_denoise_rules.py:127-141`）9 个没有 sim-fill-watch / 4 个 sim stage timer；
- `check_exec_timers_fresh.py:142-149` 只有 `trade-sim-reconcile.timer`；
- `check_monitor_heartbeat.py` 只管 schedule_monitor 心跳；
- `alert_digest_state.last_sent_day=2026-12-22` 证明 warning 可以压 24h。

**实现预期**
- 4 个 sim stage timer 进 `check_exec_timers_fresh.DEFAULT_TIMERS`（或 schedule_monitor TASKS），timer 停/删 15min 内 critical；
- `check_sim_trade_days` rc=2 → `notify --severe` 稳定键 `sim_days|unobservable|{reason}`（6h），不再只打印；
- 摘要积压守卫：`alert_digest` 中 `category=warning_batch` 的条目超过“到期后 2h 且当日摘要未发” → 发一条 critical/notice“业务 warning 积压未送达”（防止 12-22 23:30 这类情况再次发生）；
- X→Y：检查器判不了/死了、或 warning 卡摘要，都会主动叫；不再有“只有 stderr 一行”的静默。

**证据用例**
1. 把 `--db` 指向不存在文件跑 sim-days → 断言 notify 收到 severe `sim_days|unobservable`。
2. `DEFAULT_TIMERS` 断言含 `trade-sim-trade-signal/buy-fill/sell-order/settle.timer` 四个。
3. 注入一条 `ts=now-3h` 的 warning_buffer 条目且 `alert_digest_state.last_sent_day<today` → 断言积压告警发出。

### P2-1 告警语义业务化 + 噪声分离

**依据**
- `check_failed_units.py:1051` 主题固定“云上 unit 巡检发现异常(N 项)”；正文 L1057-1060 只有 unit 名 + systemctl；
- `failed_units_patrol_state.json` 显示 overfit-monitor 自 12-17 连续 5 天失败，unit 告警已脱敏；
- 12-22 22:45 正文虽点名 sim signal，但用户读到的是运维话术。

**实现预期**
- 对 `trade-sim-trade@signal/buy_fill/sell_order/settle` 失败，在主题/正文追加业务映射：`影响: 明日仿真计划 N 只未定格 → 09:50 预计零成交`（N 从 plan 读）；
- 把“交易链 unit 失败”与“监控类 unit 失败（overfit/r2-consistency）”分主题/分优先级，避免 chronic noise 淹掉真交易故障。
- X→Y：12-22 22:45 的主题从“云上 unit 巡检发现异常(1 项)”变成“仿真 signal 失败: 明日 1 只计划未定格”。

**证据用例**
- 用 systemctl stub 输出 `trade-sim-trade@signal.service failed` + plan 1 只 → 断言主题/正文含“明日 1 只/159059/零成交”。
- overfit-monitor 失败 + sim 正常 → 断言不被归到交易链主题。

### P2-2（相邻，真实链）`nextday_exec.stage_summary` 未成交要告警

**依据**
- `nextday_exec.py:1246-1273`：`any_failed=True` 只 log + 记 breaker，不调用 `exec_alerts`；12-23 159059 seq1/2/3 skipped、seq5 fail；09:15 假价误拒 #417 已修，但“当日未成交”本身仍不告警；
- `exec_alerts` 6 类事件没有“unfillable/全部 skipped”类。

**实现预期**
- 15:05 summary 若 `any_failed` → 发一条 `exec_alert(kind="day_unfilled")`，列出标的、每个 seq 的 status/原因；与 sim 的 P0-1 形成双链对账。
- X→Y：12-23 15:05 收到“159059 当日未成交：seq1/2/3 skipped + seq5 failed”。

**证据用例**
- 12-23 auto_trade_steps fixture（159059 三 skip + sell failed）→ summary 后断言 notify `day_unfilled` 含 159059。
- 正常 filled 日 → 不告警。

---

## 8. 已验证方法/数据源、未验证项、复现命令

**已验证（只读实测）**

- 本地：`docs/ops/alert-checker-registry-20261015.md`；`scripts/check_sim_trade_days.py`、`check_sim_trade_fills.py`、`check_failed_units.py`、`schedule_monitor.sh`、`notify.py`、`nextday_plan_generator.py`、`check_data_integrity.py`、`check_exec_timers_fresh.py`、`check_data_gap_alerts.py`、`check_monitor_heartbeat.py`、`alert_denoise_rules.py`、`nextday_exec.py`；`docs/ops/simbuy-research-20261222.md`、`docs/ops/trade-calendar-fix-20261223.md`、`docs/ops/fallback-unify-impl-20261222.md`、`docs/auto-trade/nextday-exec-realprice-rootfix-20261223.md`；`docs/pending-features-index.md` #410/#411/#413/#417。
- 云上（只读 ssh / sqlite ro）：`systemctl status 'trade-sim-trade@signal.service'`、`systemctl list-timers`、`systemctl cat`；`data/logs/schedule_monitor_launchd.log`（L98737 首个 MISSING、L98720-98760 夜间上下文、L99565-99738 12-23 重复/转绿）；`data/logs/sim_trade_systemd.log:88`；`data/sim_trade.db`（trigger_run 128/129/130/132/134、signal 159059、fill 15d6...）；`data/sentiment.db signal_daily`；`static-site/data/nextday_plan.json`；`static-site/data/auto_trade_steps.json`；`data/alerts/latest.md`（L327/334/348/351-355/358-362）；`alert_ledger.jsonl`；`alert_digest.jsonl`；`alert_digest_state.json`；`notify_dedup.json`；`suppression_ledger.jsonl`；`failed_units_patrol_sig.json`/`failed_units_patrol_state.json`；`sim_fill_watch_state.json`。

**未验证（诚实标注）**

- 用户邮箱/飞书是否实际打开/看到那 3 封 unit 告警（只有 notify 渠道回执=true，没有阅读回执）。
- 12-22 23:30 那封摘要的完整正文（只看到分类计数 r2 2/recovery 3/history_overwrite 1/warning_batch 2；可确认不含“模拟交易缺日”）。
- 17:31/17:35 人工补跑的执行者身份（非本调研范围；DB/日志只证明补跑事实）。
- `cloud_unit_patrol_launchd.log` 的 12-22 段（文件未按预期格式命中；不影响本文结论，failed-unit 证据来自 schedule_monitor 日志/latest.md/ledger）。

**关键复现命令（只读，超时保护）**

```bash
# 1) 业务检查器首次发现
ssh -i /Users/linhuichen/tdsignal.pem ubuntu@122.51.111.173 \
  "grep -n 'MISSING stage=signal date=20261222' /home/ubuntu/code/trade-data/data/logs/schedule_monitor_launchd.log | head -1"
# 2) 业务 warning 未外发（摘要待发）
ssh ... "grep -n '模拟交易缺日' /home/ubuntu/code/trade-data/data/alerts/alert_digest.jsonl; \
  cat /home/ubuntu/code/trade-data/data/alerts/alert_digest_state.json; \
  grep -c '模拟交易缺日' /home/ubuntu/code/trade-data/data/alerts/alert_ledger.jsonl"
# 3) 12-23 09:50 零成交但 exit 0
ssh ... "/home/ubuntu/code/trade-data/.venv/bin/python -c \"
import sqlite3;con=sqlite3.connect('file:/home/ubuntu/code/trade-data/data/sim_trade.db?mode=ro',uri=True)
print(con.execute(\\\"select payload from sim_trade_event where event_type='trigger_run' and payload like '%20261223%buy_fill%'\\\").fetchone())\""
# 4) 计划本有 159059
ssh ... "cat /home/ubuntu/code/trade-data/static-site/data/nextday_plan.json"
# 5) unit 失败原文
ssh ... "grep -n '交易日历不足' /home/ubuntu/code/trade-data/data/logs/sim_trade_systemd.log"
```

---

## 附：与同批告警盘点文档的两处口径差异（诚实标注）

同目录另有一份 `docs/ops/alert-mail-audit-20261217-20261223.md`（同批只读盘点）。两份文档对同一事实有两处表述差异，以本报告的证据为准：

1. 该文 §5-3 写“12-23 05:15:34 warning → 06:00 聚合成一封邮件（延迟 7.5h）”。实测：`alert_digest.jsonl` 该条是 **摘要 buffer 条目**（`reason=warning_batch_digest_only`，`ts=2026-12-23 06:00:22`），不是已投递邮件；`alert_digest_state.json last_sent_day=2026-12-22`，`alert_ledger.jsonl` 与 `latest.md` 均无“模拟交易缺日”记录（grep=0）。因此该 warning **在 12-23 22:01 仍未送达**，最早要等 12-23 23:25 摘要；不是“延迟 7.5 小时”。
2. 该文 §6-2 写“12-23 全天每轮巡检 SIM_DAYS_OK（补跑后洗白）”。实测：12-23 13:45~17:30 每轮均为 `SIM_DAYS_FAIL ... MISSING stage=signal date=20261222`，直到 17:31 人工补跑 signal、17:35 补跑 buy_fill 后，17:45 才转 `SIM_DAYS_OK`。即“补跑后洗白”成立，但不是“全天 OK”。

---

本报告已落档 `docs/ops/alert-gap-rca-20261223.md`；调研过程进度记录在 `/tmp/agent-progress-alert-gap-rca.md`。
