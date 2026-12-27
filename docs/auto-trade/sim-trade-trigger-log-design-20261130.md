# 模拟交易账本「触发器日志」调研 + 设计提案(2026-11-30)

> 任务书:`/tmp/task-sim-trigger-log-20261130.md`(含主控 2026-11-30 追加的「交易记录 ↔ 触发器日志双向关联」需求)。
> 性质:**只读调研 + 设计提案,不改代码、不改云上数据**。证据时点:2026-11-30 16:0x(北京时间)。
> 云上查询方式:`ssh -i ~/tdsignal.pem ubuntu@122.51.111.173`,SQLite 用 `file:/home/ubuntu/code/trade-data/data/sim_trade.db?mode=ro` 只读打开。
> 本文所有「文件:行号」均为当前工作区实文;云上数字均为只读查询输出。
> 路径约定:文中「文件:行号」如未写绝对路径,均相对仓库根 `/Users/linhuichen/code/trade`;云上路径写绝对路径。

---

## 0. 结论速览

- **现状一句**:模拟交易账本已有 append-only 四表(`sim_trade_signal/order/fill/event`)+ 四阶段 timer + admin「模拟交易」tab,但**没有逐笔「决策→执行」的触发器日志**——成交成功只落一条 `fill` 行,失败只落部分 `event`;页面上看不到「为什么做、什么时候做的、反馈如何、慢在哪」,4 笔历史成交也完全没有触发链可回溯。
- **默认方案**:同一个 `sim_trade.db` 新增 append-only 表 `sim_trade_trigger`(5 表 / 10 触发器);`sim_trade_fill` 加 `trigger_id` 列(历史行 NULL = legacy,不伪造);四阶段共 22 个状态写入点逐条写;DB 为权威 + 按日 JSONL 镜像;`simtrade.json` 新增 `triggers` 区块,并给每笔成交/持仓注入触发器链;admin 复用现有 `detail-dialog` 做「成交↔触发器」双向详情;未来真实客户端按 `executor` / 追加式状态机 / 客户端单号 / 对账字段扩展,同一 schema 不换。
- **不新增 timer / systemd unit / R2 key**;页面改动走 `static-site/**` 发布链,且 SW 对 `/admin/ops.*` 走 `no-store`(`/Users/linhuichen/code/trade/static-site/sw.js:167-168`),不需要 §24 版本串 bump。

---

## 1. 现状事实(全部带证据)

### 1.1 实体、库与定时器

| 事实 | 证据 |
|---|---|
| 账本库 `data/sim_trade.db`(云上 `/home/ubuntu/code/trade-data/data/sim_trade.db`,102,400 字节,2026-11-30 14:55) | 云上 `ls -la` 输出 |
| 4 张表:`sim_trade_signal` / `sim_trade_order` / `sim_trade_fill` / `sim_trade_event` | `/Users/linhuichen/code/trade/scripts/sim_trade_db.py:31-158` |
| 3 个视图:`v_sim_fill_effective` / `v_sim_signal_effective` / `v_sim_trade_position` | `sim_trade_db.py:160-216` |
| 8 条 append-only 触发器(4 表 × BEFORE UPDATE/DELETE) | `sim_trade_db.py:218-233`;`check_db` 断言 4 表/3 视图/8 触发器 `sim_trade_db.py:342-357` |

> **2026-12-03 批 3b 审查 R4 变更(追加,不改上方 11-30 快照)**:新增第 4 个视图
> `v_sim_signal_executor`(dual-executor 同库时确定 active executor);`v_sim_trade_position`
> 按 active executor 每 signal 只出一行;`check_db` 断言更新为 **5 表 / 4 视图 / 10 触发器**。
| 4 个四阶段 timer:`signal 22:45` / `buy_fill 09:50` / `sell_order 14:55` / `settle 22:50` | `/Users/linhuichen/code/trade/docs/ops/systemd/trade-sim-trade-signal.timer:7`、`trade-sim-trade-buy-fill.timer:7`、`trade-sim-trade-sell-order.timer:7`、`trade-sim-trade-settle.timer:7` |
| 统一服务模板:同一脚本 `--stage %i`、`SIM_TRADE_ENABLED=1`、`TZ=Asia/Shanghai`、`TimeoutStartSec=600` | `docs/ops/systemd/trade-sim-trade@.service:12-22` |
| timer→实例映射:`buy-fill→@buy_fill`、`sell-order→@sell_order`、`settle→@settle`、`signal→@signal`;四者共用模板 ExecStart 的 `--stage %i` | 各 timer 的 `Unit=` 行(buy-fill/sell-order/settle 在 `:10`,signal 在 `:11`);模板 `trade-sim-trade@.service:17` |
| 展示层 timer:`trade-simtrade-export.timer` 22:55(settle 之后) | `docs/ops/systemd/trade-simtrade-export.timer:6`;服务 `trade-simtrade-export.service:4,18-19` |
| UNIT_REGISTRY 语境:47 个 `.service` + 1 个云上模板 = 48;sim 系是 5 个 `CLOUD_MANAGED_UNITS` | `/Users/linhuichen/code/trade/scripts/tests/test_309_unit_registry_drift_20261031.py:5,36`;`/Users/linhuichen/code/trade/scripts/gen_schedule_stats.py:362-375` |
| 云上 5 个 sim timer 全部 active(22:45/22:50/22:55/次日 09:50/14:55) | 云上 `systemctl list-timers 'trade-sim*'` 输出(2026-11-30 16:0x) |

### 1.2 四阶段现状:每一步写了什么、没写什么

| 阶段 | 现有写入 | 逐笔审计现状 | 证据 |
|---|---|---|---|
| `signal`(T 22:45) | 读 `nextday_plan.json` → `sim_trade_signal` 行 | **每个计划项成功只落 signal 行**;缺代码/缺买入日/截断只是 `stats.skipped += 1`;阶段汇总写 `sim_trade_event(trigger_run)` + 日 JSONL | `sim_trade_trigger.py:235-327`;signal 插入 `:312`;跳过 `:258-263`;阶段事件 `:319`;JSONL `:326` |
| `buy_fill`(T+1 09:50) | 拉实时开盘价 → `sim_trade_order` + provisional `sim_trade_fill` | **成功只落 fill 行,无逐笔事件**;取不到价写 `fill_failed` event;异价重跑写 `correction` event;已确认重跑直接 continue | `:393-496`;订单 `:428-438`;无价事件 `:441-447`;成交 `:462-477`;纠错 `:481-487`;阶段事件 `:491` |
| `sell_order`(D+10 14:55) | 到期持仓 → 卖出 order + provisional `intraday` fill | 无有效买入 → `sell_skipped_no_fill` event;无价 → `price_unavailable` event;成功只落 fill 行 | `:502-590`;跳过 `:520-529`;订单 `:534-544`;无价 `:546-550`;成交 `:562-578` |
| `settle`(D+10 22:50) | 补写漏跑买入 + 复核 provisional + D+10 收盘结算 | 补写成功写 `settle_backfill` event;复核成功**只加 stats,不写任何逐笔事件**;结算成功写 `settle` event;各类失败写 `fill_failed` | `:596-796`;补写 `:608-667`;复核 `:673-721`;卖出 `:725-788`;阶段事件 `:790` |

**判定链(从信号到成交)**:

1. 上游 `nextday_plan_generator.py` 生成 `data/nextday_plan.json` + `static-site/data/nextday_plan.json`(字段见 `docs/auto-trade/README.md:36`);
2. `run_signal()`(`sim_trade_trigger.py:235-327`)读 plan,按 `etf_code/buy_date` 定格 `sim_trade_signal`;
3. `run_buy_fill()`(`:393-496`)在 `exec_date` 09:50 拉开盘价 → `sim_trade_order` + `sim_trade_fill`;
4. `run_sell_order()`(`:502-590`)在 `sell_due_date` 14:55 写卖出指令 + 实时价 provisional fill;
5. `run_settle()`(`:596-796`)在 D+10 22:50 补写/复核买入 + 收盘价结算卖出。

「今天买什么」由上游 plan 决定(信号链);「模拟账本怎么执行」由上列四个函数决定。

现有「动作日志」盘点(任务书问的三类):

1. **systemd journal / 服务日志**:`docs/ops/systemd/trade-sim-trade@.service:21-22` 追加到 `data/logs/sim_trade_systemd.log`;内容是每阶段一行 stats JSON(云上 tail 已核)。
2. **日 JSONL**:`sim_trade_trigger.py:215-219` 写 `data/logs/sim_trade_run_YYYYMMDD.jsonl`,每阶段一行**聚合统计**,云上实测 2026-11-30 只有 2 行(buy_fill 09:50、sell_order 14:55)。
3. **账本内时间戳**:`signal.frozen_at`(`sim_trade_db.py:67`)、`order.triggered_at`(`:94`)、`fill.source_ts/created_at`(`:131,136`)、`event.event_at`(`:149`)。这些只能拼时间线,**没有「一次动作一行」的自包含记录**。
4. 任务书举例的 `trade_sim_bj50_stats`:全仓 `grep` **0 命中**,该产物不存在(可能是别的项目记忆);现有动作日志以上述 3 类为准。

### 1.3 云上账本实况(2026-11-30 16:0x,只读查询)

- 行数:`sim_trade_signal=5`、`sim_trade_order=5`、`sim_trade_fill=4`、`sim_trade_event=36`。
- `sim_trade_event` 类型分布:`trigger_run=22`、`fill_failed=10`、`settle_backfill=4`;**`fill_attempt/order_cancel/void` 等预留类型一次都没用过**。
- 5 条信号(全部买入方向,卖出到期日 2026-12-07 ~ 12-11,首笔真实卖出 12-07 才会出现):

| signal_date | exec_date | sell_due_date | etf_code | signal | track_score |
|---|---|---|---|---|---|
| 20261123 | 20261124 | 20261207 | 159213 | buy_aux | 94.9 |
| 20261124 | 20261125 | 20261208 | 501019 | buy | 69.2 |
| 20261125 | 20261126 | 20261209 | 161032 | buy_aux | 60.2 |
| 20261126 | 20261127 | 20261210 | 159086 | buy_aux | 95.3 |
| 20261127 | 20261130 | 20261211 | 159795 | buy_aux | 85.6 |

- 4 条成交(全部 `buy/confirmed/etf_daily`、`fill_time=22:45`,即 09:50 实时价失败后由 22:50 settle 补写;目前没有任何卖出成交):

| fill_id | order_id | fill_date | price_raw | shares_real | source |
|---|---|---|---|---|---|
| 9d19bb1162fa02435efe6e7772e91f8f | e78b273e9a5f59442fe224bd0e34df68 | 20261124 | 1.01 | 9900 | etf_daily |
| f1ecd37731e344e797a5354656beae85 | 4969bb45269f595af4b6fbca5f8906a6 | 20261125 | 1.016 | 9800 | etf_daily |
| 3909bd80e020c378e7a2ae22e16daf61 | 090b094da4212ed8fc65e20425234913 | 20261126 | 2.055 | 4800 | etf_daily |
| 565da8948a4432e6a0ad785ab8e357ca | 6991b929b5306d4fb84f507dc1f2832f | 20261127 | 0.83 | 12000 | etf_daily |

- 关键实况:2026-11-27 09:50 的买入尝试 `fill_failed/no_price`,同一天 22:50 的 settle 用 `etf_daily` 开盘价补写 confirmed 成交(`settle_backfill` event + fill 565da...)。**这正是「触发器执行失败→兜底补写」的真实链路,但页面上完全看不到**。
- 2026-11-30 09:50 同样失败,且根因可见:`{"error": "RuntimeError: akshare 不可用: ModuleNotFoundError: No module named 'akshare'", "reason": "fetch_error"}`;该笔要等 2026-11-30 22:50 settle 才会补写。
- 线上 `simtrade.json`(2026-11-30 16:0x 拉取):`generated_at=2026-11-27T22:55:00+08:00`,`positions=4`、`trades=4`、`runs=3`;导出链是 DB→`export_sim_trade.py`→`static-site/data/simtrade.json`→R2 `data/`→admin tab(设计文档 `/Users/linhuichen/code/trade/docs/auto-trade/sim-trade-trigger-design-20261120.md:211-242`)。

### 1.4 账本页面现状

- `admin/ops.html` 的「模拟交易」tab 共 5 个区块:当前持仓 / 成交流水 / 累计指标双口径 / 每日运行状态 / 回填对照;没有触发器区块(`/Users/linhuichen/code/trade/static-site/admin/ops.html:100-112`)。
- 渲染函数 `renderSimTrade()` 在 `/Users/linhuichen/code/trade/static-site/admin/ops.js:747-848`:
  - 持仓表 8 列(`ops.js:766-780`);
  - 成交表 8 列「成交日/方向/标的/价格/份额/费用/滑点估算/状态」(`ops.js:782-788`),**没有任何触发器入口**;
  - 每日运行状态只显示四阶段「已跑/写入/忽略」(`ops.js:817-829`),不显示失败原因;
  - 页面取数:`fetch('/data/simtrade.json', {cache:'no-store'})`(`ops.js:276-290`)。
- 导出 payload 键:`schema_version/source/positions/trades/trade_meta/summary/backfill/runs`,**无 triggers**(`/Users/linhuichen/code/trade/scripts/export_sim_trade.py:256-267`)。
- 可复用的详情弹窗:`#detail-dialog`(`ops.html:117`)+ `openDetail(title,kicker)`(`ops.js:880-884`)+ `pairs()`(`ops.js:178-182`)+ 表格单元支持 Node(`ops.js:169-177`)。

### 1.5 一次「触发→成交」发生后,能回溯什么、缺什么

| 维度 | 现状能回溯到的 | 来源 | 缺什么 |
|---|---|---|---|
| 哪个信号/标的/方向/数量 | signal → order → fill 三表 JOIN 可得 | `sim_trade_signal/order/fill` | 没有一条自包含记录;每次都要手写 SQL |
| 信号依据 | `signal` 行有 signal/track_score/S06/plan_hash 等 | `sim_trade_db.py:44-68` | 上游 plan 文件每日覆盖,历史完整依据不保留;需多表 JOIN |
| 执行时间 | `fill.created_at/source_ts`、`order.triggered_at` | `:131,136,94` | 只有落库时刻;无计划时点、无处理耗时、无定时器延迟;`fill_time` 是写死标签 |
| 失败原因 | `event.payload.reason`(部分路径) | `sim_trade_trigger.py:442-445,547-549,622-625,688-691,749-752` | 不统一;页面不展示;无 status 枚举 |
| 执行结果 | `fill.status`(provisional/confirmed) | `sim_trade_db.py:133` | 没有 submitted/rejected/partial 等动作状态 |
| 客户端状态 | `order.broker_account/broker_order_id/request_payload/response_payload` 预留列 | `sim_trade_db.py:96-100` | 云上全 NULL;无 executor、无客户端回报、无对账字段 |
| 一次动作的完整故事 | 无法一次取到 | — | **这就是本次要补的触发器日志** |

### 1.6 缺口清单(8 条,逐条证据)

1. **逐笔成功路径没有触发器记录**:buy 成交成功只有 fill 行(`sim_trade_trigger.py:477-487`);settle 复核成功只加 `stats["buy_confirmed"]`(`:718-721`);卖出结算成功只有 fill + `settle` event(`:782-786`);没有「决策依据 / 执行反馈 / 耗时」的逐笔记录。
2. **决策依据没有快照进执行记录**:`sim_trade_signal` 虽存了 S06 模式、plan_hash、fade 键集哈希、K/universe/fade 等(`sim_trade_db.py:44-68`),但执行侧只通过 `signal_id` 间接关联;上游 `nextday_plan.json` 是**每日覆盖写**的单文件(`docs/auto-trade/README.md:15-21,36`),历史内容不保留,事后无法还原「当时为什么买」。
3. **没有时延 / 反馈时间**:`fill.created_at/source_ts`、`order.triggered_at` 只有落库时刻;`fill.fill_time` 是硬编码业务标签(settle 补写写死 `"22:45"`,`sim_trade_trigger.py:649,705,768`,而 timer 实际 22:50),不是真实执行时刻;没有「计划时点 vs 实际执行时点 vs 处理耗时」,09:50 与 09:30 的 20 分钟差、22:50 补写与 09:30 的 13 小时差都不可见。
4. **没有 executor 维度**:`sim_trade_order` 已预留 `broker_account/broker_order_id/request_payload/response_payload`(`sim_trade_db.py:96-100`),但云上 5 条 order 这些列全为 NULL;sim/real/dryrun 无法区分。
5. **失败原因结构化但不统一、且页面不展示**:失败散落在 `sim_trade_event.payload.reason`(`:442-445,547-549,622-625,688-691,749-752`),事件类型只用了 3 种;页面只显示阶段计数,用户看不到「这笔为什么没成」。
6. **页面无任何触发链入口**:成交表 8 列无触发器列(`ops.js:782-788`);持仓表也无(`ops.js:766-780`)。
7. **历史成交无法回溯触发链**:截至 2026-11-30 的 4 笔成交只有 fill/order/signal 三个 ID,没有触发器对象;4 笔各有 2 条 event(`fill_failed` + `settle_backfill`),但它们不是触发器日志:没有决策快照、没有实际执行时点/耗时、没有统一 status 枚举,页面也不展示。
8. **阶段级聚合掩盖逐笔**:日 JSONL 每阶段只有一行聚合(`sim_trade_trigger.py:215-219`);页面 runs 只有 ran/inserted/ignored(`ops.js:817-829`);同一个 stage 内多标的/多结果无法分辨。

---

## 2. 触发器定义与边界

### 2.1 定义

**一次触发器 = 一次「交易动作决策 → 执行尝试」的逐笔记录**,一行回答四个问题:

1. **什么时候**:计划时点(`intended_at` / `action_time`)vs 实际触发(`triggered_at`)vs 完成(`finished_at`);
2. **依据什么**:`signal_id` + `signal_type` + `track_score` + S06 模式 / 档位 / K / plan_hash 等决策快照(`decision_json`);
3. **决定了什么动作**:`side` / `qty` / `price_ref` / `amount` / `action`;
4. **反馈结果如何**:`status` + `reason`(+ `error_detail`)+ 关联 `order_id`/`fill_id` + 客户端单号 + 对账状态。

### 2.2 与现有对象的边界(五层模型)

| 对象 | 一行是什么 | 谁写 | 是否本次新增 |
|---|---|---|---|
| `nextday_plan.json` | 上游信号产物(每日覆盖写) | `nextday_plan_generator.py` | 否(不改) |
| `sim_trade_signal` | 一条买入信号(定格) | signal 阶段 | 否 |
| `sim_trade_order` | 一条下单指令(意图) | buy/sell 阶段 | 否(已有 broker 预留字段) |
| `sim_trade_fill` | 一条成交事实 | buy/sell/settle 阶段 | 否(本次加 `trigger_id` 列) |
| `sim_trade_event` | 阶段级事件/失败/纠错审计 | 四阶段 | 否(保持原职责) |
| **`sim_trade_trigger`** | **一次动作尝试的逐笔触发器日志** | **四阶段(本次新增)** | **是** |

- **不是信号本身**:信号生成在 `nextday_plan_generator.py`(上游),触发器日志只记「消费该信号后决定做什么、结果如何」。
- **不是阶段汇总**:`sim_trade_event(trigger_run)` 和日 JSONL 继续记「这个 stage 跑了、整体计数多少」;触发器日志记「这一笔动作」。
- **不替代 order 表**:order 是指令本体(一次意图一行);trigger 是**每次尝试**的时间线(同一 order 可有多条:09:50 失败、22:50 补写成功、异价重跑纠错)。
- **不做行情采集**:价格只作为 `price_ref` 记录来源和值,不在这里采集。

### 2.3 明确不写触发器的边界(避免日志被无意义行污染)

| 场景 | 处理 | 理由 |
|---|---|---|
| `--dry-run` | **不写 DB、不写任何 JSONL**(含 `sim_trade_run_*` 聚合统计行与 `sim_trade_trigger_*` 镜像, 见下方 2026-12-06 收口段) | dry-run 是演练,不是真实动作;未来如需 dryrun 日志,用 `executor='dryrun'` 的独立 shadow 模式 |
| 阶段级 fatal(plan 日期不符 `:238-239`、防前视 `:264-265`、日历不足 `:266-268`、etf 库缺失 `:601-603`) | 保持现状:进程非零退出 + systemd journal + stage JSONL | 没有具体标的/动作,不属于「一次交易动作」;放进触发器表会让逐笔统计失真 |
| `sim_trade_backfill.py` 历史回填 | **不写触发器** | 回填是事后重建,不是实时触发;写触发器=伪造时间与反馈 |
| 非交易日空跑 | 不写任何行(现状 `trade-sim-trade@.service:15` 注释) | 无动作 |

2026-12-06 dry-run 零写收口(对齐 `nextday_reconcile.reconcile` 同款):`--dry-run`
打开 DB 走只读 `db.connect`,**不建 schema**——不存在/未初始化(缺表/缺视图)的库 →
exit 2 干净报错,不静默建库(含不建 0 字节空文件);DB 文件字节级零写
(`_open_db` 原无条件 `init_db` 每轮 DROP/CREATE 4 视图 + commit 致 md5 抖动链已断)。
回归钉死:`scripts/tests/test_simtrigger_dryrun_zero_write_20261206.py`。

2026-12-06 补口(同日 reviewer P2):dry-run 零写覆盖**日志面**——四个 stage 末尾的
`sim_trade_run_YYYYMMDD.jsonl` 聚合统计行(`jsonl_log`)在 dry-run 下**不写不建**
(原实现 dry-run 仍向 `--log-dir` append 一行,无 dry_run 标记会混进
`export_sim_trade.export_runs` 的真实运行口径)。dry-run 需要观测时看 stdout
(`main` 末尾 `print(stats)`,dry-run/写模式同口径)。回归钉死:
`scripts/tests/test_simtrigger_jsonl_dryrun_20261206.py`。

---

## 3. 默认方案总览

### 3.1 数据流

```
nextday_plan.json + kelly_mode_s06_state.json
        │
        ▼
┌─────────────────────────────── 四个 timer(不加新 timer)──────────────────────────────┐
│ signal 22:45   → sim_trade_signal + trigger(freeze_signal, submitted)                  │
│ buy_fill 09:50 → sim_trade_order + sim_trade_fill(+trigger_id) + trigger(filled/error) │
│ sell_order 14:55 → sim_trade_order + sim_trade_fill(+trigger_id) + trigger(...)        │
│ settle 22:50   → 补写/复核/settle 的 order+fill(+trigger_id) + trigger(...)             │
└───────────────────────────────────────────────────────────────────────────────────────┘
        │ 同一事务 commit
        ├──► data/sim_trade.db:sim_trade_trigger(append-only,权威)
        └──► data/logs/sim_trade_trigger_YYYYMMDD.jsonl(按日镜像,一行一条)
                    │
                    ▼
scripts/export_sim_trade.py(只读,原子写)
  → static-site/data/simtrade.json(新增 triggers;trades/positions 注入 trigger_id)
  → upload_r2.py upload-data-files simtrade.json(R2 data/ + purge,22:55)
  → static-site/admin/ops.html「模拟交易」tab(ops.js 渲染 + detail-dialog 详情)
```

### 3.2 为什么 DB 权威 + JSONL 镜像(而不是任务书建议的 JSONL 主存)

1. **和成交同事务**:触发器行必须和 order/fill 在同一个 SQLite 事务里 commit,才能保证「有成交必有触发器、有触发器必有对应动作」;JSONL 主存做不到跨文件事务,崩溃会留下孤儿行(§22 一致性)。
2. **页面查询/筛选/聚合现成**:现有链路就是 DB→export JSON(`export_sim_trade.py:256-302`);JSONL 主存需要每次导出重新解析全量文件、去重、排序,复杂且易漂移。
3. **JSONL 仍然保留**:按日镜像满足「单行自包含 / append-only / 未来客户端可消费 / 运维 grep」;它由已提交的 DB 行生成,只做镜像不做权威。
4. **同一 DB 而非新库**:复用 append-only 触发器、`connect()` 的 `recursive_triggers=ON`(`sim_trade_db.py:258-270`)、备份与导出链路;不增加第二个库的锁/备份/迁移面。

---

## 4. 表结构设计

### 4.1 新增表 `sim_trade_trigger`(字段默认集)

| 字段 | 类型 | 必填 | 含义 / 来源 |
|---|---|---|---|
| `trigger_id` | TEXT PK | 是 | 确定性 sha1(见 4.4) |
| `schema_version` | INTEGER | 是 | 默认 2(与 `db.SCHEMA_VERSION` 同步) |
| `strategy` | TEXT | 是 | 默认 `'A'` |
| `business_date` | TEXT | 是 | 业务日 YYYYMMDD(用于按日筛选/对账) |
| `stage` | TEXT | 是 | `signal` / `buy_fill` / `sell_order` / `settle` |
| `action` | TEXT | 是 | `freeze_signal` / `buy` / `buy_backfill` / `buy_confirm` / `sell` / `sell_settle` |
| `executor` | TEXT | 是 | `sim` / `real` / `dryrun`;本阶段恒 `sim` |
| `signal_id` | TEXT | 否 | 关联 `sim_trade_signal.signal_id` |
| `order_id` | TEXT | 否 | 关联 `sim_trade_order.order_id`(本账本指令号) |
| `fill_id` | TEXT | 否 | 关联 `sim_trade_fill.fill_id`(**成交侧权威反向键**) |
| `etf_code` | TEXT | 否 | 标的代码 |
| `etf_name` | TEXT | 否 | 标的名称 |
| `side` | TEXT | 否 | `buy` / `sell` |
| `action_time` | TEXT | 否 | 业务动作时点 ISO(09:30 / 14:55 / 15:00 收盘 / 22:50 结算记录) |
| `intended_at` | TEXT | 是 | 定时器计划时点 ISO(signal 22:45 / buy_fill 09:50 / sell_order 14:55 / settle 22:50) |
| `triggered_at` | TEXT | 是 | 实际开始处理该条的 ISO 时刻 |
| `finished_at` | TEXT | 是 | 该条处理完成的 ISO 时刻 |
| `latency_ms` | INTEGER | 否 | `finished_at - triggered_at`(本进程处理耗时) |
| `delay_ms` | INTEGER | 否 | `triggered_at - intended_at`(定时器延迟;正=晚) |
| `qty` | REAL | 否 | 数量;买入=计划/实际份额,卖出=真实持仓份额 |
| `qty_unit` | TEXT | 是 | 默认 `share` |
| `price_ref` | REAL | 否 | 依据价(09:50 实时开盘 / 14:55 最新 / settle 收盘 / 信号定格昨收) |
| `price_kind` | TEXT | 否 | `open` / `intraday` / `close` / `plan_prev_close` |
| `amount` | REAL | 否 | 计划金额(当前恒 10000) |
| `status` | TEXT | 是 | `submitted` / `filled` / `partial` / `rejected` / `skipped` / `error` |
| `reason` | TEXT | 是 | 结构化 code,可带 `:detail`(见 4.5) |
| `error_detail` | TEXT | 否 | 系统/数据异常原文(如 akshare 报错) |
| `signal_source` | TEXT | 否 | `nextday_plan.json` / `manual` / `backfill`(取自 signal.trigger_source) |
| `signal_type` | TEXT | 否 | `buy` / `buy_aux` / ... |
| `track_score` | REAL | 否 | 信号强度 |
| `decision_json` | TEXT | 否 | 决策快照 JSON:mode/decision_date/k_cap/k_rank/universe_pass/fade_pass/plan_hash/fade_keyset_hash/plan_prev_close/rule |
| `snapshot_json` | TEXT | 否 | 执行后摘要 JSON:open_positions/open_cost/market_value(as_of);真实客户端接账户快照 |
| `executor_order_id` | TEXT | 否 | 未来真实客户端 order_id(本阶段 NULL) |
| `executor_fill_id` | TEXT | 否 | 未来真实客户端成交号(本阶段 NULL) |
| `client_status` | TEXT | 否 | 客户端原始状态字符串(本阶段 NULL) |
| `trace_id` | TEXT | 否 | **批 7b**:每笔委托全链串联键 `tr-{业务日}-{etf}-{side}-{seq}`;历史行 NULL=legacy(不伪造) |
| `reconcile_status` | TEXT | 否 | `pending` / `matched` / `mismatch`(本阶段 NULL) |
| `request_payload` | TEXT | 否 | 未来发给客户端的原始指令(**不进公开导出**) |
| `response_payload` | TEXT | 否 | 未来客户端回执(**不进公开导出**) |
| `supersedes_trigger_id` | TEXT | 否 | 纠错/重跑/状态推进时指向上一行 |
| `note` | TEXT | 否 | 人读说明 |
| `created_at` | TEXT | 是 | 落库时刻 |

说明:
- 「任务书字段清单」全部覆盖:trigger_id / triggered_at / signal_date→business_date+signal_id / signal_source / decision / instrument / side / qty|shares / price_ref / amount / executor / order_ref→order_id+executor_order_id / status / reason / latency_ms / snapshot / schema_version。
- 额外加的三个对「未来接真实客户端」关键的字段:`action_time`/`intended_at`(区分业务动作时点与定时器时点)、`delay_ms`(定时器延迟)、`supersedes_trigger_id`(追加式状态推进)。
- `signal_date` 不进触发器表,统一用 `business_date` + `signal_id`;信号日可从 signal 行取。

### 4.1.1 `trace_id` 全链串联(批 7b,2026-12-03)

- **定义**:`tr-{业务日}-{etf}-{side}-{seq}`,由 `sim_trade_db.trace_id_for()` 确定性生成;
  `seq` 取委托 ID(没有委托时退 signal_id)前 10 位 ⇒ 同一笔委托跨阶段/幂等重跑算出同一个 trace。
  与券商客户端单号 `client_order_id` 可共存:前者串账本/IO,后者防重复下单。
- **写点**:`make_trigger_emitter` 按行字段自动派生;signal 定格行显式按「这笔 buy 委托」
  计算(buy 单 ID 与 buy_fill/settle 同源),使 决策(decision_json)→ 触发 → 券商 IO →
  委托(order)→ 成交(fill)→ 对账(reconcile)一条 trace 串到底。settle 补跑历史执行日时
  传 `trace_date=exec_date`,trace 仍落在原委托日。
- **关联方式**:trigger 新列 `trace_id`;order/fill 不新增列,按 `trigger.order_id` /
  `trigger.trigger_id` 关联;reconcile 行沿用同一 trace(无 order/signal 的纯持仓差异行
  降级为 `tr-{date}-{etf}-{side}-0`)。
- **迁移**:存量库 `ensure_schema` 时 `ALTER TABLE ADD COLUMN`,历史行保持 NULL = legacy,
  不补造;`idx_sim_trigger_trace` 在迁移后创建(旧库 CREATE TABLE IF NOT EXISTS 不改列)。
- **IO 日志同键**:执行器下单时用 `io_log.broker_trace(trace_id, correlation_id=client_order_id)`
  包住客户端调用,`exec_broker_io_*.jsonl` 每行 `trace_id` 与触发器行同值。

### 4.2 DDL / 索引 / append-only / CHECK

```sql
CREATE TABLE IF NOT EXISTS sim_trade_trigger (
  trigger_id          TEXT PRIMARY KEY,
  schema_version      INTEGER NOT NULL DEFAULT 2,
  strategy            TEXT NOT NULL DEFAULT 'A',
  business_date       TEXT NOT NULL,
  stage               TEXT NOT NULL,
  action              TEXT NOT NULL,
  executor            TEXT NOT NULL DEFAULT 'sim',
  signal_id           TEXT,
  order_id            TEXT,
  fill_id             TEXT,
  etf_code            TEXT,
  etf_name            TEXT,
  side                TEXT,
  action_time         TEXT,
  intended_at         TEXT NOT NULL,
  triggered_at        TEXT NOT NULL,
  finished_at         TEXT NOT NULL,
  latency_ms          INTEGER,
  delay_ms            INTEGER,
  qty                 REAL,
  qty_unit            TEXT NOT NULL DEFAULT 'share',
  price_ref           REAL,
  price_kind          TEXT,
  amount              REAL,
  status              TEXT NOT NULL CHECK(status IN
                        ('submitted','filled','partial','rejected','skipped','error')),
  reason              TEXT NOT NULL,
  error_detail        TEXT,
  signal_source       TEXT,
  signal_type         TEXT,
  track_score         REAL,
  decision_json       TEXT,
  snapshot_json       TEXT,
  executor_order_id   TEXT,
  executor_fill_id    TEXT,
  client_status       TEXT,
  trace_id            TEXT,   -- 批 7b:每笔委托全链串联(历史 NULL=legacy)
  reconcile_status    TEXT,
  request_payload     TEXT,
  response_payload    TEXT,
  supersedes_trigger_id TEXT,
  note                TEXT,
  created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sim_trigger_date   ON sim_trade_trigger(business_date);
CREATE INDEX IF NOT EXISTS idx_sim_trigger_status ON sim_trade_trigger(status);
CREATE INDEX IF NOT EXISTS idx_sim_trigger_signal ON sim_trade_trigger(signal_id);
CREATE INDEX IF NOT EXISTS idx_sim_trigger_order  ON sim_trade_trigger(order_id);
CREATE INDEX IF NOT EXISTS idx_sim_trigger_fill   ON sim_trade_trigger(fill_id);
CREATE INDEX IF NOT EXISTS idx_sim_trigger_exec   ON sim_trade_trigger(executor, business_date);
```

- `TRIGGER_TABLES` 增加 `sim_trade_trigger`(`sim_trade_db.py:218` 现为 4 张),`build_trigger_ddl` 自动生成 2 条 BEFORE UPDATE/DELETE → **5 表 / 10 触发器**;`check_db` 的 `ok` 判据同步(`:356`)。
- 新增常量:`TRIGGER_SCHEMA_VERSION=1`(触发器表自身的版本,独立于 `db.SCHEMA_VERSION=2`)、`TRIGGER_STATUSES`(6 值)、`TRIGGER_REASONS`(4.5 的 code 全集)、`EXECUTOR_SIM='sim'`。
- 新增 helper `record_trigger(con, **fields) -> bool`:确定性 ID + `insert_or_ignore` + 自动填 `created_at`;与 `record_event` 同风格(`sim_trade_db.py:315-332`),但带类型字段与幂等业务键。

### 4.3 `sim_trade_fill.trigger_id` 迁移(满足「交易记录带 trigger_id 外键」)

**需要加列**。现有 fill 表只有 `fill_id/order_id/signal_id`(通过 order),能定位到「哪条指令」,但**没有任何触发器 ID 可带**;任务书新需求要求每笔交易记录带 `trigger_id` 外键,因此:

- 新库:在 `TABLE_DDL` 的 `sim_trade_fill` 里加 `trigger_id TEXT`(`sim_trade_db.py:108-138` 内)。
- 存量库:`ensure_schema()` 里做一次性 `ALTER TABLE sim_trade_fill ADD COLUMN trigger_id TEXT`(先 `PRAGMA table_info` 检查,`duplicate column` 容错)。**实测**:带 BEFORE UPDATE/DELETE append-only 触发器的表上,`ALTER TABLE ... ADD COLUMN` 可正常执行,存量行自动为 NULL(本地临时库实测 `ALTER OK / INSERT with new col OK`),不触发 append-only 拦截、不重写行。
- 一致性单源规则:**`sim_trade_trigger.fill_id` 是权威反向键,`sim_trade_fill.trigger_id` 是同事务写入的反向指针**;两者由同一个 `trigger_id` 变量写入,机检断言一一对应(见 §11)。
- 历史行:迁移后 `trigger_id IS NULL` → 页面标 legacy(§7.3)。
- 视图 `v_sim_trade_position` 增加 `ob.trigger_id AS buy_trigger_id`、`os.trigger_id AS sell_trigger_id`(`sim_trade_db.py:176-215`),持仓页可直接链接。

> 备选(不推荐):不加列,只在导出时用 `trigger.fill_id` 反查注入。理由:用户明确要「交易记录带 trigger_id 外键」;加列成本已实测为一次 ALTER,且同事务写入 + 机检可消除漂移风险。

### 4.4 幂等 ID(确定性,重跑不重复)

```
trigger_id = sha1(
  "trigger" | TRIGGER_SCHEMA_VERSION | executor | stage | business_date |
  signal_id_or_empty | order_id_or_empty | action | attempt_key
)[:32]
```

`attempt_key` 按动作类型取值:

| 动作 | attempt_key |
|---|---|
| `freeze_signal` | `plan_hash`(信号唯一键) |
| `buy` / `sell` 成功成交 | `fill_id`(成交本身是唯一事实) |
| `buy` / `sell` 失败/跳过 | `reason_code:expect_date:etf_code`(同一天同一原因重跑幂等) |
| `buy_backfill` / `buy_confirm` / `sell_settle` | `fill_id`(成功)或 `reason_code:exec_date:etf_code`(失败) |
| 真实客户端提交/回报 | `executor_order_id` / `executor_fill_id`(客户端单号天然唯一) |

- 同一结果重跑 → 同 ID → `INSERT OR IGNORE` 忽略,DB 行数与 JSONL 行数都不增。
- 不同结果(异价重跑、不同原因)→ 新 ID → 新行;新行 `supersedes_trigger_id` 指向同 order 上一条同动作触发器(能查到才填)。
- 局限(诚实标注):sim 侧「同一原因重复失败」会被合并成一条;真实客户端每个 attempt 有客户端单号,不会合并。若用户要求保留 sim 的每次重试次数,可加 `attempt_no` 派生列(从同 key 行数算),默认不做。

### 4.5 status / reason 枚举(页面筛选与机检共用)

| status | 含义 | 本系统会出现的 reason code |
|---|---|---|
| `submitted` | 已决定/已提交,等待执行 | `signal_frozen`(signal 阶段,买入计划已定格) |
| `filled` | 全额成交 | `buy_fill_ok`、`buy_backfilled`、`buy_confirmed`、`sell_intraday_ok`、`sell_settled_close` |
| `partial` | 部分成交(本阶段不产生) | 预留:真实客户端部成 |
| `rejected` | 被规则/客户端拒绝 | `plan_item_invalid`(缺代码/缺买入日)、`broker_rejected`(预留)、`risk_blocked`(预留)、`limit_up_unbuyable` / `limit_down_unsellable`(预留)、`insufficient_funds`(预留) |
| `skipped` | 条件不满足/无需动作 | `already_confirmed`(已确认重跑)、`no_valid_buy_fill`(没买到不卖)、`duplicate_position`(同 ETF 未平仓累计买入 + 本笔 > 单 ETF 上限 2 万才跳过/当日已买不重买 #458 修订 #451)、`duplicate_fill`(同成交重放)、`duplicate_gen`(同信号重放)、`truncated`(测试截断)、`dry_run` |
| `error` | 执行失败,可重试 | `fetch_error`、`no_price`、`no_etf_daily_open`、`no_etf_daily_close`、`price_unavailable`、`db_error` |

- 失败原因写 `reason`(code) + `error_detail`(原始异常文本)两栏,页面按 code 分组、按 detail 展示;避免把长报错塞进 reason 导致筛选失效。
- 未来真实客户端新增 reason code 只追加,不改旧值(页面/机检按前缀分组)。

### 4.6 时间字段语义(防止「什么时候做了什么」再次不可见)

| 字段 | 定义 | 本系统取值示例 |
|---|---|---|
| `action_time` | 业务动作理论时点 | 买入 09:30、尾盘卖出 14:55、D+10 收盘 15:00、结算记录 22:50 |
| `intended_at` | 定时器计划时点 | signal 22:45、buy_fill 09:50、sell_order 14:55、settle 22:50 |
| `triggered_at` | 该条实际开始处理 | 云上 2026-11-30 09:50:00+08:00 |
| `finished_at` | 该条处理完成 | 同上 + 处理耗时 |
| `latency_ms` | 进程内处理耗时 | 取价+写库,通常 < 2000ms |
| `delay_ms` | `triggered_at - intended_at` | 定时器晚点才 > 0(默认 0) |

> 「09:50 执行但业务动作是 09:30」用 `action_time=09:30` + `intended_at=09:50` 表达;**「22:50 才补写 09:30 的买入」用 `action_time=exec_date 09:30` + `triggered_at=22:50` 表达**,页面一眼看出 13 小时 20 分的时间差。

---

## 5. JSONL 镜像

- **路径**:`data/logs/sim_trade_trigger_YYYYMMDD.jsonl`(与现有 `sim_trade_run_YYYYMMDD.jsonl` 同目录、同生命期;任务书建议的单文件 `data/sim_trade_trigger_log.jsonl` 也可,但默认按日切分:无界单文件会无限增长、损坏影响面大、未来客户端按日拉取更自然)。
- **写入时机**:同一事务 `con.commit()` **成功之后**,把本阶段新插入的触发器行逐条 append;`INSERT OR IGNORE` 返回 False 的行不写(保证 DB 行数 == JSONL 行数)。
- **原子性**:每行一次 `write` + `flush` + `fsync`(沿用 `jsonl_log` 的简单 append 方式,`sim_trade_trigger.py:215-219`;单进程单 writer,行级 append 不会撕裂)。
- **镜像失败处理**:DB 已提交为权威;JSONL 写失败只打 `sim_trade_systemd.log` stderr,不阻断交易。次日/当日由一致性机检(§11)按 `business_date` 比对 DB 行数 vs JSONL 行数,缺失即 FAIL 告警。
- **内容**:与 DB 同字段,`decision_json`/`snapshot_json` 在 JSONL 里展开为嵌套对象(单行自包含);`request_payload/response_payload` 未来可包含私密信息,JSONL 只在数据树本地,不上 R2、不进公开导出。
- **不进 git**:`data/` 下文件不推 git(§8 规范);云上 `data/logs/` 现有日志同策略。

## 6. 写入点清单(四阶段逐条,含 status/reason)

> 行号均为当前实文;实现时在这些位置调 `record_trigger(...)`。`action_time/intended_at` 按 §4.6 映射。

### 6.1 signal(T 22:45)

| # | 位置 | 场景 | status | reason | 关键字段 |
|---|---|---|---|---|---|
| S1 | `sim_trade_trigger.py:312-315` | 信号定格成功(新行) | `submitted` | `signal_frozen` | signal_id, order_id=NULL, fill_id=NULL, etf_code, side=buy, price_ref=plan_prev_close, decision_json(S06/plan_hash/…), snapshot |
| S2 | `:312-317` | 同一信号重跑被忽略 | `skipped` | `duplicate_gen` | signal_id, note=幂等重放 |
| S3 | `:313-315` | 计划变更 supersede 旧信号 | `submitted` | `signal_frozen` | 同上,`supersedes_trigger_id`=旧 signal 的 trigger(按 signal_id 查,查不到 NULL) |
| S4 | `:258-260` | 计划项缺 etf_code/买入日 | `rejected` | `plan_item_invalid` | etf_code 可空,note=plan item 原文 hash |
| S5 | `:261-263` | `--truncate-to` 防前视截断(测试) | `skipped` | `truncated` | 仅测试模式 |
| — | `:238-239` / `:264-268` | plan 日期不符 / 前视 / 日历不足(fatal) | 不写(§2.3) | — | 保持 SystemExit |

### 6.2 buy_fill(T+1 09:50)

| # | 位置 | 场景 | status | reason | 关键字段 |
|---|---|---|---|---|---|
| B1 | `:409-413` | 批量取价抛异常 | — | — | 不单独写批量行;异常原文透传到 B2 每条的 `error_detail` |
| B2 | `:441-447` | 该标的无价 | `error` | `no_price` | order_id, etf_code, error_detail=fetch 异常原文, intended=09:50, action_time=09:30 |
| B3 | `:418-424` | 已有 confirmed 成交,重跑跳过 | `skipped` | `already_confirmed` | signal_id/order_id, fill_id=该 confirmed fill |
| B4 | `:477-487` | 成交写入成功(含异价重跑) | `filled` | `buy_fill_ok` | fill_id, order_id, qty=shares_real, price_ref=px, price_kind=open, **fill.trigger_id=本 trigger_id**, supersedes_trigger_id=上一 trigger(若有) |
| B5 | `:488-489` | 同成交已存在(幂等重放) | `skipped` | `duplicate_fill` | fill_id, order_id |
| — | `:425-427` | `--dry-run` | 不写(§2.3) | — | — |

### 6.3 sell_order(D+10 14:55)

| # | 位置 | 场景 | status | reason | 关键字段 |
|---|---|---|---|---|---|
| L1 | `:520-529` | 没有有效买入成交 | `skipped` | `no_valid_buy_fill` | signal_id, order_id=NULL, fill_id=NULL, qty=NULL, snapshot |
| L2 | `:543-550` | 卖出指令已建但取不到 14:55 价 | `error` | `no_1455_price` | order_id, qty=buy_shares_real, price_ref=NULL |
| L3 | `:578-581` | 14:55 provisional 成交写入成功 | `filled` | `sell_intraday_ok` | fill_id, order_id, qty, price_ref, price_kind=intraday, fill.trigger_id |
| L4 | `:580-581` | 同成交已存在 | `skipped` | `duplicate_fill` | fill_id |
| — | `:531-533` | `--dry-run` | 不写 | — | — |

### 6.4 settle(D+10 22:50)

| # | 位置 | 场景 | status | reason | 关键字段 |
|---|---|---|---|---|---|
| T1 | `:619-627` | 补写漏跑买入但 etf_daily 缺 open | `error` | `no_etf_daily_open` | action=buy_backfill, order_id, etf_code, action_time=exec_date 09:30 |
| T2 | `:646-667` | 补写买入成交成功 | `filled` | `buy_backfilled` | fill_id, order_id, qty, price_ref=open, price_kind=open, fill.trigger_id |
| T3 | `:668-669` | 补写成交已存在 | `skipped` | `duplicate_fill` | fill_id |
| T4 | `:685-693` | 复核 provisional 但缺 open | `error` | `no_etf_daily_open` | action=buy_confirm, order_id |
| T5 | `:699-721` | 复核成功,confirmed 成交写入 | `filled` | `buy_confirmed` | fill_id, order_id, supersedes_trigger_id=provisional 那次的 trigger, supersedes_fill_id=prev_fill_id |
| T6 | `:735-745` | 卖出结算时无有效买入成交 | `skipped` | `no_valid_buy_fill` | action=sell_settle, order_id, signal_id |
| T7 | `:746-754` | 卖出结算缺 close | `error` | `no_etf_daily_close` | action=sell_settle, order_id, action_time=sell_due 15:00 |
| T8 | `:766-788` | D+10 收盘结算成交成功 | `filled` | `sell_settled_close` | fill_id, order_id, qty, price_ref=close, supersedes_trigger_id=14:55 那次的 trigger(若有) |
| T9 | `:787-788` | 结算成交已存在 | `skipped` | `duplicate_fill` | fill_id |

**合计 22 个状态写入点**(S1-S5=5、B2-B5=4、L1-L4=4、T1-T9=9),覆盖任务书要求的「成交/拒绝/跳过/异常」四类结果;B1(批量取价异常)不单独成行,异常原文透传到 B2 的 `error_detail`。

### 6.5 统计与日志联动

- 每个 stage 的 `stats` 增加 `triggers`(本阶段新插入触发器行数);现有 `trigger_run` event 与日 JSONL 照旧写(`:319,491,583,790`),不改其聚合职责。
- `export_runs` 仍读 stage 聚合(`export_sim_trade.py:185-253`);触发器明细走新 `triggers` 区块。

---

## 7. 交易记录 ↔ 触发器日志双向关联(主控 2026-11-30 追加需求)

### 7.1 现有字段够不够?

| 需求 | 现有能力 | 结论 |
|---|---|---|
| 从成交找到触发链 | `sim_trade_fill.fill_id/order_id` → order → signal;但**没有任何触发器对象** | **不够**:必须先有 `sim_trade_trigger` 表 |
| 交易记录带 `trigger_id` 外键 | fill 表无该列 | **不够**:加 `sim_trade_fill.trigger_id TEXT`(§4.3) |
| 从触发器反查成交 | 新表 `fill_id` + `order_id` | 够(权威反向键) |
| 历史成交关联 | 4 笔成交无触发器;只有 fill/order/signal + 每笔 2 条 event | **不可伪造**:标 legacy(§7.3) |
| 持仓变动关联 | `v_sim_trade_position` 有 buy/sell fill_id | 视图加 `buy_trigger_id/sell_trigger_id` 即可 |

### 7.2 默认关联方式(单源 + 反向指针)

- **权威**:`sim_trade_trigger.fill_id`(一条产生成交的触发器 → 一个 fill)。
- **反向指针**:`sim_trade_fill.trigger_id`,与触发器行在**同一事务**用同一个 `trigger_id` 变量写入。
- **页面对象**:导出时 `trades[i].trigger_id` 直接取自 fill 行;`positions[i].buy_trigger_id/sell_trigger_id` 取自视图;触发器行带 `fill_id/order_id/signal_id`,双向都能跳。
- **机检**:§11 的 C4 断言 `fill.trigger_id` ↔ `trigger.fill_id` 一一对应;不一致即 FAIL。

### 7.3 历史交易处理(默认:只对未来生效,历史标 legacy,不伪造)

- **历史清单(截至 2026-11-30 16:0x)**:4 笔成交(§1.3 表)+ 5 条信号 + 5 条 order;全部早于触发器日志上线。
- **处理**:
  1. 迁移后 `sim_trade_fill.trigger_id` 为 NULL;导出给每笔历史成交标 `trigger_origin='legacy'`、`trigger_id=null`,页面显示「触发器日志上线前成交,无触发器记录」。
  2. **不补造触发器行**:历史成功路径没有逐笔决策快照、没有真实处理时点;用今天的时间/推断的字段补写 = 伪造「什么时候做了什么」,违反用户要求「不可伪造」。
  3. **可展示真实历史证据**:详情抽屉里展示该 order 实际存在的 `sim_trade_event` 行(`fill_failed` / `settle_backfill` / `trigger_run`),标题写「历史审计事件(非触发器日志,未回填)」;这是真实记录,不是伪造。
  4. **不做历史回填**:`sim_trade_backfill.py` 是回测重建,继续不写触发器(§2.3);回填库导出时触发器为空,自动全部 legacy。
- **如果用户以后要求「尽量关联可推导的」**:只允许把已有 event/fill 作为只读证据卡展示,**仍不写 `sim_trade_trigger` 行**;触发器表的第一行 = 代码上线后第一次真实动作。

### 7.4 页面交互(双向)

**A. 成交 → 触发器(交易记录行点击)**
- 成交表新增第 9 列「触发器」:新成交显示 `button('查看链', ...)`;legacy 显示 `badge('unknown','无日志(历史)')`。
- 点击 → 复用 `openDetail()`(`ops.js:880-884`):
  - 标题「成交触发器链 · 159086 金融科技ETF广发」;kicker「成交 565da… / 指令 6991…」;
  - 从 `state.simtrade.triggers` 里筛 `order_id == t.order_id`(或 `fill_id == t.fill_id`)的触发器,按 `triggered_at` 升序渲染时间线小表:时间/阶段/动作/状态/原因/数量/价格;
  - 每条可展开 `<details><summary>原始 JSON</summary><pre>…</pre></details>`;
  - legacy 成交:先 `notice('该笔成交早于触发器日志上线,无触发器记录(legacy)。以下为账本历史审计事件,不是触发器日志。','warning')`,再列 `t.legacy_events`(真实 event 行)。

**B. 触发器 → 成交/信号(触发器日志行点击)**
- 新「触发器日志」区块(放在成交流水之后),表格列:触发时间 / 阶段 / 标的 / 方向 / 动作 / 状态 / 原因 / 关联成交 / 详情。
- 点击「详情」→ `showTrigger(trigger)`:
  - `pairs`:trigger_id、业务日、阶段/动作、执行器、状态/原因、计划时点/业务动作时点/实际触发/完成、处理耗时、定时器延迟、标的/方向/数量/价格/金额、signal_id/order_id/fill_id、客户端单号/客户端状态/对账状态;
  - `decision_json` 展开为决策依据 pairs(S06 模式、plan_hash、K、universe/fade 等);
  - `snapshot_json` 展开为执行后持仓摘要;
  - 原始 JSON `<pre>`;
  - 若 `fill_id` 非空,显示「该触发器产生成交 xxx」;若 `signal_id` 非空,显示信号摘要。

**C. 筛选**
- 三个 `select`(沿用 `.filterbar`/`.select-label` 样式,`ops.html:65-68`):
  - 业务日:全部 / 今天 / 最近 3 日 / 最近 7 日;
  - 状态:全部 / 成功(submitted+filled+partial)/ 失败(error+rejected)/ 跳过(skipped);
  - 执行器:全部 / sim / real / dryrun。
- 客户端筛选 200 行内完成,无后端查询;数量显示「显示 N / 共 M」(`trigger_meta`)。

---

## 8. 导出与页面设计

### 8.1 导出 `simtrade.json` 新增结构(向后兼容)

```json
{
  "schema_version": 2,
  "source": {"db": "sim_trade.db", "db_exists": true, "status": "ok", "note": null},
  "positions": [
    {
      "etf_code": "159086", "buy_date": "20261127",
      "buy_trigger_id": "ced01186b909890ee23847156cd5cc94",
      "buy_trigger_origin": "trigger",
      "sell_trigger_id": null, "sell_trigger_origin": null
    }
  ],
  "trades": [
    {
      "fill_id": "565da8948a4432e6a0ad785ab8e357ca",
      "trigger_id": "ced01186b909890ee23847156cd5cc94",
      "trigger_status": "filled",
      "trigger_origin": "trigger",
      "trigger_count": 3
    }
  ],
  "trade_meta": {"shown": 4, "total": 4, "limit": 200},
  "triggers": [
    {
      "trigger_id": "ced01186b909890ee23847156cd5cc94",
      "business_date": "20261127", "stage": "settle", "action": "buy_backfill",
      "executor": "sim", "status": "filled", "reason": "buy_backfilled",
      "triggered_at": "2026-11-27T22:50:00+08:00",
      "signal_id": "6256f2f1bd70bc14a691e2858aa2880a",
      "order_id": "6991b929b5306d4fb84f507dc1f2832f",
      "fill_id": "565da8948a4432e6a0ad785ab8e357ca",
      "etf_code": "159086", "side": "buy", "qty": 12000, "price_ref": 0.83,
      "decision": {"mode": "a9", "plan_hash": "3f51f91bd32df83496237390b01dcf61", "k_cap": 1, "k_rank": 1},
      "snapshot": {"open_positions": 4, "open_cost": 40000.0},
      "legacy": false
    }
  ],
  "trigger_meta": {"shown": 200, "total": 236, "limit": 200},
  "trigger_stats": {"by_status": {"filled": 120, "error": 40, "skipped": 20}, "by_executor": {"sim": 180}},
  "runs": []
}
```

- **导出白名单**:`request_payload/response_payload/broker_account` 等未来客户端原始报文**不进公开 JSON**(simtrade.json 是公开静态产物,`ops.js:274-279` 注释已说明);页面需要时显示「客户端原始报文需私有通道(未上线)」。
- `--trigger-recent` 新增参数,默认 200;`trigger_meta.total` 为全表计数,`trigger_stats` 用两条 GROUP BY(廉价)。
- legacy 成交对象增加 `trigger_origin="legacy"`、`trigger_id=null`、`legacy_events`(该 order 的真实 `sim_trade_event` 行,最多 10 条,标注非触发器日志)。
- `SCHEMA_VERSION` 1→2(`export_sim_trade.py:44`);页面按 `schema_version` 兼容旧缓存(旧 JSON 无 triggers 字段时渲染空态,不报错)。

### 8.2 导出 SQL 要点

- `export_triggers(con, recent)`:`SELECT ... FROM sim_trade_trigger ORDER BY triggered_at DESC, trigger_id DESC LIMIT ?`;`decision_json/snapshot_json` 解析为对象;不含 request/response payload。
- `export_trades` 增加 `f.trigger_id`(`export_sim_trade.py:124-147` 的 SELECT 加一列);legacy 判定 `trigger_id IS NULL`。
- `export_positions` 从视图取 `buy_trigger_id/sell_trigger_id`(`sim_trade_db.py:176-215` 视图加列);legacy 判定同上。
- 每个成交的 `trigger_count`:一条 `SELECT order_id, COUNT(*) FROM sim_trade_trigger WHERE order_id IN (...) GROUP BY order_id`(批量,避免 N+1)。
- 空库/未初始化库:继续写合法 JSON + 空 `triggers` 数组(`export_sim_trade.py:268-271` 现有契约)。

### 8.3 页面 Section 与 JS

`admin/ops.html`(`:100-112` 内,成交流水之后插入):

```html
<div class="section-heading"><h2>触发器日志</h2><span class="small muted">逐笔「决策→执行」记录;点开看完整 JSON 与该笔成交链</span></div>
<div class="filterbar">
  <label class="select-label">业务日<select id="simtrade-trigger-day"><option value="all">全部</option><option value="today">今天</option><option value="3">最近 3 日</option><option value="7">最近 7 日</option></select></label>
  <label class="select-label">状态<select id="simtrade-trigger-status"><option value="all">全部</option><option value="ok">成功</option><option value="bad">失败</option><option value="skipped">跳过</option></select></label>
  <label class="select-label">执行器<select id="simtrade-trigger-executor"><option value="all">全部</option><option value="sim">sim</option><option value="real">real</option><option value="dryrun">dryrun</option></select></label>
</div>
<div id="simtrade-triggers" class="private-content"></div>
```

`admin/ops.js`:
- `state.simtrade` 仍是一个 payload;新增 `renderTriggers(d)`(在 `renderSimTrade` 内调用,`ops.js:747-848`);
- 表格行:时间/阶段/标的/方向/动作/状态 badge/原因/关联成交 button/详情 button;
- `showTrigger(t)` 用 `openDetail` + `pairs` + `<pre>`;`showTriggerChain(trade)` 同上,筛 `order_id`;
- 成交表新增「触发器」列:新成交 `button('查看链', () => showTriggerChain(t))`,legacy `badge('unknown','无日志(历史)')`;
- 持仓表新增「触发器」列:链接 `buy_trigger_id`(legacy 显示 `无日志`);
- 筛选事件监听在 `renderTriggers` 外绑定一次(与现有 select 风格一致,`ops.js:1079-1081` 附近);
- 状态映射:`submitted`→`badge('unknown','已提交')`、`filled`→`ok 已成交`、`partial`→`warning 部成`、`rejected`→`critical 被拒`、`skipped`→`warning 跳过`、`error`→`critical 异常`。

### 8.4 部署与缓存

- `admin/ops.html/js/css` 走 `static-site/**` 发布链:`.github/workflows/deploy-cf.yml:10-11` 在 `push main` 且 `static-site/**` 改动时触发;
- SW 对 `/admin/ops(?:.html|.js|.css)?` 走 `no-store`(`static-site/sw.js:167-168`),**不需要 §24 的版本串 bump**;
- `simtrade.json` 仍由 22:55 `simtrade_export_publish.sh` 单独上传 R2 + purge(`scripts/simtrade_export_publish.sh:29-39`),不跑全量 deploy、不推 main。

---

## 9. 未来真实交易客户端扩展(同一 schema)

### 9.1 executor 抽象

- `executor='sim'`(当前):本地模拟成交;`executor_order_id/executor_fill_id=null`。
- `executor='real'`:向客户端下单;`order_id` 仍是账本指令号,**`executor_order_id` 写客户端 `order_id`**,`executor_fill_id` 写客户端成交号;`request_payload/response_payload` 存原始报文(DB-only)。
- `executor='dryrun'`:影子模式,只写触发器行、不写 order/fill(未来可选;当前 `--dry-run` 不写任何行)。

### 9.2 追加式状态机(禁 UPDATE,全部新行)

| 真实客户端事件 | 新触发器行 | status | 关联 |
|---|---|---|---|
| 指令已提交/已受理 | 1 行 | `submitted` | `executor_order_id`, `request/response_payload` |
| 部成回报 | 1 行 | `partial` | `executor_fill_id`, qty=已成交, `supersedes_trigger_id`=上一行 |
| 全成回报 | 1 行 | `filled` | `executor_fill_id`, `supersedes_trigger_id`=上一行 |
| 废单/拒单 | 1 行 | `rejected` | `client_status`, `reason=broker_rejected` |
| 超时/无回执 | 1 行 | `error` | `reason=client_timeout`, `reconcile_status='pending'` |
| 撤单成功 | 1 行 | `rejected`/`skipped` | `reason=order_cancelled` |

- 每个状态变化都是新行 + `supersedes_trigger_id` 指向上一条;旧行永不改(与 append-only 一致)。
- 幂等:客户端单号(`executor_order_id`+`executor_fill_id`)进 `trigger_id`,重复回报自动去重。

### 9.3 对账

- 每日(或每次回报后)拿客户端对账单/成交回报,按 `(executor_order_id, executor_fill_id)` 匹配本地触发器/成交;
- 一致 → 写 `action='reconcile'`, `status='filled'`, `reconcile_status='matched'`;
- 不一致/缺回报 → 写 `action='reconcile'`, `status='error'`, `reason='reconcile_mismatch'`, `response_payload` 存差异原文,`reconcile_status='mismatch'`;
- 页面按 `reconcile_status` 红色标记;对账逻辑在真实客户端阶段实现,本阶段只留字段。

### 9.4 sim / real 双跑与回放

- **区分**:`executor` 进 `trigger_id` 与所有查询维度;同一信号可同时有 sim 链与 real 链,互不覆盖。
- **对账口径**:按 `(signal_id, side, action, business_date)` 配对;比较 qty、price、fee、status。sim 是「假设 100% 按真实价成交」,real 是实际成交;偏差是必然的,只做信息展示,不用 sim 覆盖 real 盈亏。
- **重放**:同一结果重放 → 同 `trigger_id` → 忽略;不同 executor → 不同行;不同结果 → 新行 + supersedes 链。
- **注意**:当前 `order_id` 生成公式不含 executor(`sim_trade_trigger.py:416-417,530`);启用 real 双跑时,real 侧必须用 `executor_order_id` 或把 executor 加进 order 业务键,避免两条链共用同一 order_id。这是未来阶段的必改点,本阶段 sim-only 不触发。

### 9.5 公开面/私密面

- `simtrade.json` 公开:只导出非敏感字段(状态/数量/价格/原因/ID/决策摘要)。
- 未来客户端原始报文/账户号只进 DB + 本地 JSONL;**不新增公开接口**;如页面确需展示,走现有 admin 私有鉴权通道(另行设计)。

---

## 10. 回放 / 重放口径

| 场景 | 行为 |
|---|---|
| 同一 stage 同日重跑,结果相同 | 同 `trigger_id` → DB/JSONL 都不新增;页面显示一条 |
| 同日重跑,价格不同(异价纠错) | 新 fill + 新 trigger;`supersedes_fill_id`/`supersedes_trigger_id` 指向旧行;页面链里显示两条,最新一条生效 |
| sim 与 real 双跑 | `executor` 区分;trigger_id 不同;按 signal_id 可对照 |
| 历史回放(backfill) | 不写触发器;回填库导出全部 legacy |
| 真实客户端重复回报 | `executor_fill_id` 进 ID → 去重 |
| 真实客户端乱序回报 | 每行按 `event_at/triggered_at` 排序;`supersedes` 链按客户端单号,不依赖到达顺序 |

---

## 11. 一致性机检 + 验收用例(§5.7 三件套)

### 11.1 可修正的依据(已实测,不是推断)

| # | 依据 | 证据 |
|---|---|---|
| E1 | 现状无触发器日志,成功路径只落 fill 行 | `sim_trade_trigger.py:477-487,718-721,782-786`;云上 4 fills / 36 events(无 per-item success event) |
| E2 | 页面无触发器区块/列 | `ops.js:747-848`(5 区块);`ops.html:100-112` |
| E3 | 导出无 triggers 键 | `export_sim_trade.py:256-267` |
| E4 | 计划文件每日覆盖,历史决策不可还原 | `docs/auto-trade/README.md:15-21,36` |
| E5 | order 已有 broker 预留但全 NULL | `sim_trade_db.py:96-100`;云上 5 行查询 |
| E6 | append-only 表可 ALTER ADD COLUMN,不触发拦截 | 本地临时库实测输出 `ALTER OK / INSERT with new col OK` |
| E7 | 历史 4 笔成交无触发器 | 云上 fills 查询(4 行,全部 source=etf_daily) |

### 11.2 实现预期(可观测 X→Y)

| 指标 | 现在(X) | 实现后(Y) |
|---|---|---|
| `sim_trade_trigger` 行数 | 表不存在(0) | 每个动作尝试 1 行;K=1 常态约 3~6 行/交易日,异常日 ≤ 20 |
| `sim_trade_fill.trigger_id` | 列不存在 | 新成交 100% 非空;历史 4 笔保持 NULL(legacy) |
| 每笔成交的触发链 | 无入口 | 成交表「查看链」→ 至少 1 条(signal_frozen + buy 尝试/补写) |
| 失败原因可见 | 只有 stage 计数 | 每笔失败有 status+reason+error_detail(如 akshare 报错原文) |
| 时延可见 | 无 | 每行有 action_time/intended_at/triggered_at/latency_ms/delay_ms |
| `simtrade.json` | 无 triggers | `triggers` ≤200 行 + `trades[i].trigger_id` + `positions[i].buy_trigger_id` |
| `sim_trade_db.py --check` | 4 表 / 3 视图 / 8 触发器 | 5 表 / 3 视图 / 10 触发器(2026-12-03 R4 后为 4 视图) |
| 历史成交 | 无标注 | `trigger_origin='legacy'`,页面显示「无日志(历史)」,不伪造 |

### 11.3 证据用例(实现前写定,可独立复现)

| # | 用例 | 命令/断言 | 通过标准 |
|---|---|---|---|
| C1 | 结构闸门 | `python3 scripts/check_sim_trade_append_only.py` | pass=true,`trigger_count=10`,5 表各 UPDATE/DELETE/REPLACE 全 ABORT |
| C2 | 四阶段写入覆盖 | 新增 `scripts/tests/test_sim_trade_trigger_log.py`:用 `test_sim_trade_idempotent.py` 同款夹具跑四阶段 | signal 行 → `submitted/signal_frozen`;买入成功 → `filled/buy_fill_ok` 且 fill.trigger_id 一致;无价 → `error/no_price`;无买入卖出 → `skipped/no_valid_buy_fill`;补写 → `filled/buy_backfilled`;复核 → `filled/buy_confirmed`;结算 → `filled/sell_settled_close` |
| C3 | 幂等 | 同 C2 每阶段跑两次 | trigger 行数不变;`data/logs/sim_trade_trigger_YYYYMMDD.jsonl` 行数不变 |
| C4 | 双向一致 | 在 C2 库上:每笔 `trigger_id` 非空的 fill,存在同 ID trigger 且 `trigger.fill_id=fill.fill_id`;每条 `fill_id` 非空的 trigger,fill.trigger_id 同值 | 0 例外 |
| C5 | 导出注入 | `python3 -m pytest -q scripts/tests/test_export_sim_trade.py`(更新断言) | `triggers` 数组存在;`trades[i].trigger_id` 正确;legacy 成交 `trigger_id=null/trigger_origin=legacy`;无绝对路径 |
| C6 | 历史 legacy | 用云上 DB 的只读副本跑 export | 4 笔成交全部 legacy;`triggers=[]`;无伪造行 |
| C7 | 一致性闸门 | 新增 `scripts/check_sim_trade_trigger_consistency.py --db … --log-dir …` | DB 按日计数 == JSONL 行数;每条 JSONL trigger_id 在 DB;export 每笔非 legacy 成交都能解析 trigger_id |
| C8 | 页面冒烟(浏览器) | 打开 `admin/ops.html` → 模拟交易 tab | 触发器区块渲染;点击成交行「查看链」弹窗;legacy 显示无日志;筛选生效;无 JS 报错 |
| C9 | 公开面安全 | 检查导出的 trigger 对象 | 不含 `request_payload/response_payload/broker_account`;不含服务器绝对路径 |

### 11.4 机检落地

- 扩展 `scripts/check_sim_trade_append_only.py`:
  - 文档注释 4 表/8 触发器 → 5 表/10 触发器(`:4-12`);
  - `_seed_rows` 增加 `sim_trade_trigger` 一行(`:80-105`);
  - `check_db` 判据 5/3/10(`sim_trade_db.py:356`)。
- 新增 `scripts/check_sim_trade_trigger_consistency.py`:
  - ①结构:表存在、10 触发器、索引齐全;
  - ②DB↔JSONL 按 `business_date` 计数一致、trigger_id 集合一致;
  - ③DB 内双向一致(fill.trigger_id ↔ trigger.fill_id);
  - ④每条 `fill_id` 非空的 trigger 必须能解析到 fill;每条 `trigger_id` 非空的 fill 必须能解析到 trigger;
  - ⑤D1-D3 绝不允许的重复买入对账(2026-12-27 #451 第五层):D1 同日同 ETF 多笔有效买入
    (按 `v_sim_signal_executor` 的 active executor 过滤,同库 mock+real 双执行器各一笔是 R4
    合法态不判)、D2 同 `exec_date` 同 ETF 多条有效 signal、D3 同一 order 多笔有效买入;任一非 0 ⇒ FAIL;
  - ⑥任一层 FAIL ⇒ 非零退出。
- **挂点**:`scripts/simtrade_export_publish.sh` 在 export 之后、upload 之前调用 C7;FAIL → 不上传、exit 1(systemd failed 告警,保留上一份可信 JSON,现有退出码契约 `simtrade_export_publish.sh:26-33` 同风格)。不新增 CI job/timer;如需挂 CI,按 `docs/ops/machine-check-registry.md` 登记。

### 11.5 测试清单(改动面)

| 文件 | 改动 |
|---|---|
| `scripts/tests/test_sim_trade_append_only.py:51,82` | `trigger_count == 8` → `10` |
| `scripts/tests/test_sim_trade_idempotent.py:115` | `len(trigger_names)==8` → `10`;新增 trigger 幂等断言 |
| `scripts/tests/test_export_sim_trade.py` | 新增 triggers/trigger_id/legacy 断言;`schema_version==2` |
| 新增 `scripts/tests/test_sim_trade_trigger_log.py` | 四阶段写入点/状态/原因/幂等/JSONL |
| 新增 `scripts/tests/test_sim_trade_trigger_consistency.py` | 一致性闸门正反例(篡改 JSONL → FAIL) |
| `scripts/tests/test_sim_trade_rework.py` | 现有用例计数一般不受影响;如断言 fill 列需同步 |

---

## 12. 工作量粗评(改动点清单,不预估时间——§5.7⑤)

| 类别 | 文件 | 改动点 |
|---|---|---|
| 账本 schema | `scripts/sim_trade_db.py` | 新增 `sim_trade_trigger` DDL + 6 索引;`fill.trigger_id` 列 + 存量 `ALTER` 迁移;`TRIGGER_TABLES` +1(8→10 触发器);`SCHEMA_VERSION` 1→2;`check_db` 判据 5/3/10;`v_sim_trade_position` 加 2 列;新增 `record_trigger`/状态/原因常量 |
| 四阶段写入 | `scripts/sim_trade_trigger.py` | 1 个 helper + **22 个状态写入点**(S1-S5 / B2-B5 / L1-L4 / T1-T9)+ 时间字段采集 + decision/snapshot 组装 + JSONL 缓冲镜像 + stats 加 `triggers` |
| append-only 闸门 | `scripts/check_sim_trade_append_only.py` | 文档 4 表/8 触发器 → 5 表/10;`_seed_rows` +1 行;结构判据 |
| 导出 | `scripts/export_sim_trade.py` | `export_triggers()`;`export_trades/positions` 注入 trigger_id/origin/chain;payload + `triggers/trigger_meta/trigger_stats`;legacy events;`SCHEMA_VERSION` 2;`--trigger-recent` |
| 发布 | `scripts/simtrade_export_publish.sh` | export 后、upload 前调用一致性闸门(C7),FAIL 不上传 |
| 一致性闸门(新) | `scripts/check_sim_trade_trigger_consistency.py` | DB↔JSONL↔双向关联 4 层检查,非零退出 |
| 页面 | `static-site/admin/ops.html` | 新增「触发器日志」区块 + 3 个筛选 select;成交表/持仓表各加 1 列 |
| 页面 | `static-site/admin/ops.js` | `renderTriggers`、`showTrigger`、`showTriggerChain`、legacy 分支、筛选监听、badge 映射(约 100-150 行) |
| 页面 | `static-site/admin/ops.css` | 复用现有样式;如需 raw JSON/时间线微调(可选) |
| 测试 | 3 个现有 + 2 个新文件 | 见 §11.5 |
| 文档 | `docs/auto-trade/` | 新增本设计落档 + `README.md` 索引行 + 更新 20261120 设计文档的后续阶段指向 |
| 机检登记 | `docs/ops/machine-check-registry.md` | 若一致性闸门纳入 CI/merge 闸门则登记;默认只挂 22:55 发布脚本,不新增 CI job |
| **不新增** | — | 无新 timer、无新 systemd unit、无新 R2 key、无新 DB 文件 |

---

## 13. 已知风险 / 边界

| 风险 | 说明 / 缓解 |
|---|---|
| 追加列的迁移竞态 | 22:45 signal 与 22:50 settle 理论上可重叠(Timeout 600s)。`ALTER ADD COLUMN` 先 `PRAGMA table_info` 检查,捕获 `duplicate column` 忽略;`busy_timeout=10000` 已有(`sim_trade_db.py:269`)。 |
| 触发器与成交不同步 | 同一事务写入;若崩溃在 commit 前,两者一起回滚;JSONL 在 commit 后写,缺失由 C7 按日计数抓到。 |
| DB↔JSONL 双份漂移 | DB 权威;JSONL 镜像;C7 每日/每次发布比对按日行数与 trigger_id 集合;FAIL 不上传保留上一份可信 JSON。 |
| 公开面泄露 | `simtrade.json` 公开;触发器导出白名单排除 `request_payload/response_payload/broker_account`;未来 real 阶段必须复核。 |
| 时延字段误读 | `action_time`/`intended_at`/`triggered_at` 三时点语义写死(§4.6);页面同时显示,不用单一「时间」字段猜。 |
| 幂等合并重试 | sim 同原因重复失败合并为一条;真实客户端用客户端单号不会合并;如需 sim 重试次数,另加派生列(默认不做)。 |
| 历史伪造风险 | 4 笔历史成交标 legacy,不写触发器;只在详情展示真实 event,并明确标注「非触发器日志」。 |
| 页面体积 | 200 条 trigger × ~1KB ≈ 200KB,`simtrade.json` 从 12KB 增到 ~200KB;R2/CF 可承受;如嫌大可把 `--trigger-recent` 降到 100。 |
| 页面查询性能 | SQLite 5 个索引 + LIMIT 200;每条成交的 chain 用一次 `IN (...)` 批量查,避免 N+1;前端 200 行客户端筛选。 |
| K>1 扩展 | **已收口(2026-12-03 批 6 G3)**:supersede 在 K>1 时按 `(etf_code OR k_rank)` 各档独立(设计文档 §9 已知限制 4 已更新);K=1 保持只按 `exec_date` 的旧行为;新增 `test_sim_trade_k_gt_1.py`。 |
| 真实客户端对接 | `order_id` 生成不含 executor(`:416-417,530`);real 双跑必须用 `executor_order_id` 或改 order 业务键;`partial`/`rejected` 等状态本阶段不产生,只预留。 |
| 时钟/时区 | 所有 timer 已设 `TZ=Asia/Shanghai`(`trade-sim-trade@.service:13`);时间字段统一 ISO +08:00。 |
| 日志保留 | JSONL 按日文件,无自动清理;按现有 `data/logs` 生命周期处理(不在本设计内新增清理任务,避免误删审计)。 |

---

## 14. 默认决策清单(请用户 veto / 增删,不需要开放式选择)

1. **同库新增 `sim_trade_trigger`**,不新建库;append-only,5 表/10 触发器。
2. **`sim_trade_fill` 加 `trigger_id` 列**(历史 NULL=legacy),`trigger.fill_id` 为权威反向键,同事务写,机检一一对应。
3. **JSONL 按日** `data/logs/sim_trade_trigger_YYYYMMDD.jsonl`,DB 权威、JSONL 镜像;不把 JSONL 当主存。
4. **历史 4 笔成交不补造触发器**,标 legacy;详情只展示真实历史 event(标注非触发器日志)。
5. **状态 6 值 + reason code + error_detail**;`skipped` 只用于「条件不满足/无需动作」,数据缺失用 `error`。
6. **页面**:成交流水后新增「触发器日志」区块;成交/持仓各加「触发器」列;复用 `detail-dialog`;筛选=业务日/状态/执行器。
7. **未来 real 的原始报文不进公开 JSON**;页面要看得走私有通道(后续设计)。
8. **一致性闸门挂 22:55 发布脚本**,不新增 CI job/timer;如需挂 CI 再登记。
9. **首日生效**:代码上线后下一次四阶段运行即开始写;不新增 unit、不改 timer 时点。
10. **回放/双跑**:`executor` 区分;同结果重放幂等;异价/状态推进新行 + supersedes 链。

---

## 15. 样例(3 类 5 条;JSONL 单行自包含)

> 说明:第 1-3 条基于**云上 2026-11-27 真实事件链**(signal 6256… / order 6991… / fill 565da…),字段值取自真实查询;第 4-5 条是**单元测试夹具口径**(云上首笔真实卖出 2026-12-07 14:55 才产生),已在 note 里标注,不冒充真实事件。`trigger_id` 按 §4.4 公式计算。

{"schema_version":2,"strategy":"A","executor":"sim","executor_order_id":null,"executor_fill_id":null,"client_status":null,"reconcile_status":null,"request_payload":null,"response_payload":null,"supersedes_trigger_id":null,"trigger_id":"ca7f73d04cd4a2bd2b37a908d5b16eef","business_date":"20261126","stage":"signal","action":"freeze_signal","signal_id":"6256f2f1bd70bc14a691e2858aa2880a","order_id":null,"fill_id":null,"etf_code":"159086","etf_name":"金融科技ETF广发","side":"buy","action_time":"2026-11-26T22:45:00+08:00","intended_at":"2026-11-26T22:45:00+08:00","triggered_at":"2026-11-26T22:45:00+08:00","finished_at":"2026-11-26T22:45:00+08:00","latency_ms":8,"delay_ms":0,"qty":null,"qty_unit":"share","price_ref":0.825,"price_kind":"plan_prev_close","amount":10000.0,"status":"submitted","reason":"signal_frozen","error_detail":null,"signal_source":"nextday_plan.json","signal_type":"buy_aux","track_score":95.3,"decision":{"mode":"a9","decision_date":"20261125","k_cap":1,"k_rank":1,"universe_pass":1,"fade_pass":1,"plan_hash":"3f51f91bd32df83496237390b01dcf61","fade_keyset_hash":"0ac81b6cdf368bb551165d2e8ec9e31a","plan_prev_close":0.825,"rule":"A/K1/top1"},"snapshot":{"open_positions":2,"open_cost":20000.0,"as_of":"2026-11-26T22:45:00+08:00"},"note":"nextday_plan.json 命中; 次日 09:30 市价买入","created_at":"2026-11-26T22:45:00+08:00"}
{"schema_version":2,"strategy":"A","executor":"sim","executor_order_id":null,"executor_fill_id":null,"client_status":null,"reconcile_status":null,"request_payload":null,"response_payload":null,"supersedes_trigger_id":null,"trigger_id":"5d015e7a0bb410bc8c6af45e6e3286d1","business_date":"20261127","stage":"buy_fill","action":"buy","signal_id":"6256f2f1bd70bc14a691e2858aa2880a","order_id":"6991b929b5306d4fb84f507dc1f2832f","fill_id":null,"etf_code":"159086","etf_name":"金融科技ETF广发","side":"buy","action_time":"2026-11-27T09:30:00+08:00","intended_at":"2026-11-27T09:50:00+08:00","triggered_at":"2026-11-27T09:50:00+08:00","finished_at":"2026-11-27T09:50:01+08:00","latency_ms":1000,"delay_ms":0,"qty":12100,"qty_unit":"share","price_ref":null,"price_kind":null,"amount":10000.0,"status":"error","reason":"no_price","error_detail":"RuntimeError: akshare 不可用: ModuleNotFoundError: No module named 'akshare'","signal_source":"nextday_plan.json","signal_type":"buy_aux","track_score":95.3,"decision":{"mode":"a9","decision_date":"20261125","k_cap":1,"k_rank":1,"universe_pass":1,"fade_pass":1,"plan_hash":"3f51f91bd32df83496237390b01dcf61","fade_keyset_hash":"0ac81b6cdf368bb551165d2e8ec9e31a","plan_prev_close":0.825,"rule":"A/K1/top1"},"snapshot":{"open_positions":3,"open_cost":30000.0,"as_of":"2026-11-27T09:50:01+08:00"},"note":"09:50 实时开盘价取不到; 等 22:50 settle 用 etf_daily 补写","created_at":"2026-11-27T09:50:01+08:00"}
{"schema_version":2,"strategy":"A","executor":"sim","executor_order_id":null,"executor_fill_id":null,"client_status":null,"reconcile_status":null,"request_payload":null,"response_payload":null,"supersedes_trigger_id":null,"trigger_id":"ced01186b909890ee23847156cd5cc94","business_date":"20261127","stage":"settle","action":"buy_backfill","signal_id":"6256f2f1bd70bc14a691e2858aa2880a","order_id":"6991b929b5306d4fb84f507dc1f2832f","fill_id":"565da8948a4432e6a0ad785ab8e357ca","etf_code":"159086","etf_name":"金融科技ETF广发","side":"buy","action_time":"2026-11-27T09:30:00+08:00","intended_at":"2026-11-27T22:50:00+08:00","triggered_at":"2026-11-27T22:50:00+08:00","finished_at":"2026-11-27T22:50:00+08:00","latency_ms":6,"delay_ms":0,"qty":12000.0,"qty_unit":"share","price_ref":0.83,"price_kind":"open","amount":10000.0,"status":"filled","reason":"buy_backfilled","error_detail":null,"signal_source":"nextday_plan.json","signal_type":"buy_aux","track_score":95.3,"decision":{"mode":"a9","decision_date":"20261125","k_cap":1,"k_rank":1,"universe_pass":1,"fade_pass":1,"plan_hash":"3f51f91bd32df83496237390b01dcf61","fade_keyset_hash":"0ac81b6cdf368bb551165d2e8ec9e31a","plan_prev_close":0.825,"rule":"A/K1/top1"},"snapshot":{"open_positions":4,"open_cost":40000.0,"as_of":"2026-11-27T22:50:00+08:00"},"note":"settle 漏跑补写: etf_daily 开盘价; 距业务动作时点 13h20m","created_at":"2026-11-27T22:50:00+08:00"}
{"schema_version":2,"strategy":"A","executor":"sim","executor_order_id":null,"executor_fill_id":null,"client_status":null,"reconcile_status":null,"request_payload":null,"response_payload":null,"supersedes_trigger_id":null,"trigger_id":"ffd404d1a18cd62c97809ba96173a2d8","business_date":"20260119","stage":"settle","action":"sell_settle","signal_id":"demo_signal_510300","order_id":"demo_order_sell","fill_id":"demo_fill_sell","etf_code":"510300","etf_name":"沪深300ETF","side":"sell","action_time":"2026-01-19T15:00:00+08:00","intended_at":"2026-01-19T22:50:00+08:00","triggered_at":"2026-01-19T22:50:00+08:00","finished_at":"2026-01-19T22:50:00+08:00","latency_ms":7,"delay_ms":0,"qty":2400.0,"qty_unit":"share","price_ref":4.3,"price_kind":"close","amount":10000.0,"status":"filled","reason":"sell_settled_close","error_detail":null,"signal_source":"nextday_plan.json","signal_type":"buy","track_score":90.0,"decision":{"mode":"a9","k_cap":1,"k_rank":1,"plan_hash":"demo_plan_hash","rule":"A/K1/top1"},"snapshot":{"open_positions":0,"open_cost":0.0,"as_of":"2026-01-19T22:50:00+08:00"},"note":"样例=单元测试夹具(test_sim_trade_idempotent.py 20260119 close 4.30), 云上首笔真实卖出 2026-12-07 14:55 才会产生","created_at":"2026-01-19T22:50:00+08:00"}
{"schema_version":2,"strategy":"A","executor":"sim","executor_order_id":null,"executor_fill_id":null,"client_status":null,"reconcile_status":null,"request_payload":null,"response_payload":null,"supersedes_trigger_id":null,"trigger_id":"f3f1d5fa547b255d2f1f22cc084d3a26","business_date":"20260119","stage":"sell_order","action":"sell","signal_id":"demo_signal_510300","order_id":null,"fill_id":null,"etf_code":"510300","etf_name":"沪深300ETF","side":"sell","action_time":"2026-01-19T14:55:00+08:00","intended_at":"2026-01-19T14:55:00+08:00","triggered_at":"2026-01-19T14:55:00+08:00","finished_at":"2026-01-19T14:55:00+08:00","latency_ms":4,"delay_ms":0,"qty":null,"qty_unit":"share","price_ref":null,"price_kind":null,"amount":10000.0,"status":"skipped","reason":"no_valid_buy_fill","error_detail":null,"signal_source":"nextday_plan.json","signal_type":"buy","track_score":90.0,"decision":{"mode":"a9","k_cap":1,"k_rank":1,"plan_hash":"demo_plan_hash","rule":"A/K1/top1"},"snapshot":{"open_positions":1,"open_cost":10000.0,"as_of":"2026-01-19T14:55:00+08:00"},"note":"样例=单元测试夹具(test_sim_trade_rework.py:123): 没有有效买入成交, 不写卖出指令/0 份额假成交; 云上首笔真实卖出 2026-12-07","created_at":"2026-01-19T14:55:00+08:00"}

---

## 16. 首日可见路径(用户「现在就跑起来提前审阅」的落地)

- **代码上线时点决定首行**:
  - 若在 2026-11-30 22:45 前上线:今晚 22:45 产生 `signal_frozen`(submitted)、22:50 产生 11-30 那笔的 `buy_backfilled`(filled)、22:55 导出,用户当晚就能在 admin「模拟交易」tab 看到首批真实日志。
  - 若在 22:50 后上线:首行是 2026-12-01 09:50 的 `buy_fill` 尝试(预计 `error/no_price` 或 `filled`,取决于实时价源),页面次日可见。
- **可预期看到什么**(基于现状):近 5 个交易日的 09:50 买入尝试全部失败(`akshare` 缺失),22:50 settle 补写成功——触发器日志第一次把这条「失败→补写」链逐笔展示出来;这正是用户要审阅的价值点。
- **本轮不改任何 timer / 环境**:`akshare` 缺失是既有问题,不在本设计范围;触发器日志会如实记录它,而不是掩盖。

## 17. 复现段(只读命令,供主控/评审复核)

```bash
# 1) 本地代码事实
grep -n "CREATE TABLE IF NOT EXISTS sim_trade" /Users/linhuichen/code/trade/scripts/sim_trade_db.py
grep -n "def run_signal\|def run_buy_fill\|def run_sell_order\|def run_settle" /Users/linhuichen/code/trade/scripts/sim_trade_trigger.py
grep -n "INSERT OR IGNORE\|record_event\|jsonl_log" /Users/linhuichen/code/trade/scripts/sim_trade_trigger.py | head -40
grep -n "simtrade\|renderSimTrade" /Users/linhuichen/code/trade/static-site/admin/ops.js | head

# 2) 云上账本只读快照(不写)
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 "python3 - <<'PY'
import sqlite3
con=sqlite3.connect('file:/home/ubuntu/code/trade-data/data/sim_trade.db?mode=ro', uri=True)
print('counts', [con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in
  ('sim_trade_signal','sim_trade_order','sim_trade_fill','sim_trade_event')])
print('events', con.execute('SELECT event_type,COUNT(*) FROM sim_trade_event GROUP BY event_type').fetchall())
print('fills', con.execute('SELECT fill_id,order_id,fill_date,price_raw,shares_real,status,source FROM sim_trade_fill').fetchall())
PY"

# 3) 线上展示产物
curl -s --max-time 20 -A "Mozilla/5.0" https://ss.fx8.store/data/simtrade.json | python3 -c "import json,sys;d=json.load(sys.stdin);print(d['generated_at'],len(d['positions']),len(d['trades']),d['source'])"

# 4) 云上 timer 实况
ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 "systemctl list-timers 'trade-sim*' --no-pager | head"

# 5) 一致性/结构(实现后)
python3 scripts/sim_trade_db.py --check --db /tmp/sim_trade_copy.db
python3 scripts/check_sim_trade_append_only.py
python3 scripts/check_sim_trade_trigger_consistency.py --db /tmp/sim_trade_copy.db --log-dir /tmp/logs
python3 -m pytest -q scripts/tests/test_sim_trade_trigger_log.py scripts/tests/test_export_sim_trade.py
```

---

## 18. 任务书交付项对照 + 维度自检

| 任务书要求 | 本报告位置 | 完成 |
|---|---|---|
| 摸清实体/四个 timer/职责/时点 | §1.1 | 是 |
| 信号→模拟成交判定链与既有动作日志 | §1.2、§1.3 | 是 |
| 账本页面展示字段/数据源 | §1.4 | 是 |
| 现状缺口(执行时间/信号依据/结果/失败原因/客户端状态) | §1.5-1.6(能回溯对照 + 8 条) | 是 |
| 触发器定义(不是信号本身) | §2 | 是 |
| 字段清单(默认一套,可增删说明) | §4.1-4.6 | 是 |
| 存储(JSONL + 库表 + 导出/页面读取) | §3、§5、§8 | 是 |
| 写入点(四 timer 每条路径 + status) | §6(22 个状态点) | 是 |
| 页面(时间线/筛选/完整 JSON) | §7.4、§8.3 | 是 |
| 未来真实客户端扩展(executor/状态机/对账) | §9 | 是 |
| 回放/重放/双跑口径 | §10、§9.4 | 是 |
| 现状事实表(带文件:行号) | §1 | 是 |
| 样例 3 条(BUY/SELL/skipped) | §15(5 条) | 是 |
| 工作量粗评(改动点,不预估时间) | §12 | 是 |
| 已知风险/边界 | §13 | 是 |
| **追加需求:双向关联** | §7(现有字段够不够/加 trigger_id/legacy/页面双向/历史口径) | 是 |
| **追加需求:历史不伪造** | §7.3、§15 说明 | 是 |

### 调研方法说明(防误判)

- 先对准 UI 渲染层(`ops.js:747-848`)与数据产物(`simtrade.json` 实拉),再查生成层(`export_sim_trade.py`)与账本层(`sim_trade_trigger.py`),未直接跳到「生成逻辑」下结论。
- 「没有触发器日志」「`trade_sim_bj50_stats` 不存在」「历史 4 笔无触发链」均先验证数据产物层:云上 DB 行数/事件分布/线上 JSON,再下结论。
- 外部/第三方未涉及;无「不可改善」类结论。
- 口径诚实标注:示例 4-5 是测试夹具,不是云上真实事件;历史回填不伪造。

---

**报告完**:`/tmp/sim-trigger-log-design-20261130.md`

---

## 19. 实施状态(2026-11-30,assistant 按本设计落地;字段微调见下)

- **已实施**:`scripts/sim_trade_db.py`(新增 `sim_trade_trigger` 表 + 6 索引 + `sim_trade_fill.trigger_id`
  DDL/存量 ALTER 迁移 + `record_trigger`/`trigger_id_for` + 5 表/10 触发器判据)、`scripts/sim_trade_trigger.py`
  (四阶段 22 个状态写入点 + 时间字段 + decision/snapshot + JSONL 镜像 + stats.triggers)、
  `scripts/export_sim_trade.py`(schema_version=2;triggers/trigger_meta/trigger_stats;trades/positions
  双向关联 + legacy + legacy_events;公开白名单排除 request/response)、
  `scripts/check_sim_trade_trigger_consistency.py`(新一致性闸门,已挂 `simtrade_export_publish.sh`)、
  `scripts/check_sim_trade_append_only.py`(5 表/10 触发器)、admin `ops.html`/`ops.js`(触发器日志区块 +
  成交/持仓「触发器」列 + 详情弹窗双向跳转 + 三筛选)、测试 2 新增 + 3 同步。
- **与设计不一致/微调(均在本报告说明)**:
  1. **`business_date` 统一取「触发运行业务日」**(即 JSONL 分片日期,settle 补写历史执行日的行也记在
     运行当天),`action_time` 才表示真实业务动作日(如 exec_date 09:30)。这样「按日计数 == JSONL 行数」
     口径单一;设计样例 3 的 business_date 与 settle 运行日一致,不冲突。
  2. **signal 的 S4(plan_item_invalid)attempt_key 改用计划项内容 sha1** 而非 `reason:date:etf_code`:
     缺 etf_code 时后者会把同日不同非法项合并成一条;改用内容哈希更精确,重跑仍幂等。
  3. **settle 复核的幂等兜底分支**复用 `duplicate_fill` 语义(与 T3/T9 同 code),不新增 reason。
  4. **触发器表 `schema_version` 默认 1**(`TRIGGER_SCHEMA_VERSION=1`),与账本 `db.SCHEMA_VERSION=2`
     分属两个版本号;设计 §4.1 写的「默认 2 与 db.SCHEMA_VERSION 同步」按表自身版本解读。
  5. **JSONL 镜像按 trigger_id 去重后追加**,防「commit 后崩溃再重跑」写出重复行,保证
     DB 行数 == JSONL 行数(一致性闸门据此判定)。
  6. **「同一结果重跑」的成功/跳过分支共用确定性 ID**(S1/S2、B4/B5、L3/L4、T2/T3、T5、T8/T9),
     重跑时 `INSERT OR IGNORE` 静默、不新增行(幂等铁律);只有当「历史成交/信号存在但触发器缺失」时,
     首次重跑才会落一条 `skipped/*duplicate*` 行。**所有非「产生成交」的行(skipped/error/rejected,
     含 B3 already_confirmed、T4 buy_confirm 缺 open、各 duplicate_fill、sell_settle no_valid_buy_fill)
     一律 `fill_id=NULL`**:成交侧的权威反向键只属于「真正产生该成交」的那一条触发器,其它行若带
     fill_id 会指向别的 trigger_id 的成交,双向机检必 FAIL,且 append-only 坏行不可改删 —— 这是
     B3/T4 首版缺陷的根治点(2026-11-30 审查 P1)。需要追溯时把成交号写进 note 文本,不进 fill_id 字段。
  7. **成交触发器链包含「信号定格」行**:`trades[i]` 导出 `signal_id`,页面链按 order/fill 匹配,
     并额外纳入同 `signal_id` 的 `freeze_signal` 行,链从「为什么买」开始。
  8. **部署窗口容忍**:`check_sim_trade_trigger_consistency.py` 遇到「触发器表与 fill.trigger_id
     列都不存在」的旧库时判 PASS 并注明「尚未激活」(等下一次四阶段运行自动建表/迁移);
     列已在而表缺仍判 FAIL(真异常)。
- **未做(设计允许)**:无新 timer/unit/R2 key;历史成交不补造触发器(legacy);真实客户端报文字段仅占位。
