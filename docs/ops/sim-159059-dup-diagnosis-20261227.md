# 仿真交易 159059 双份持仓诊断(2026-12-27)

**任务**:只读诊断「仿真交易当前持仓 159059(电力ETF大成)显示 2 份」——是同日成交两次,还是设计内(K 档位)多份?找出真实原因与防复发方案。禁止预设是 bug,先拿数据说话。

**数据源(权威=云上,本机 mac 的 DB 是陈旧镜像,未用于下结论)**:
- 账本:`/home/ubuntu/code/trade-data/data/sim_trade.db`(只读 URI `file:...?mode=ro`;查询时 md5 `82e0edb82d69d2ce76509f31b35326c6`,size 258048)
- 生产代码:`/home/ubuntu/code/trade-data-signal`(HEAD `3f61824f2` main;systemd unit 指向该树代码 + trade-data 的 DB/数据目录)
- 计划/步骤:`/home/ubuntu/code/trade-data/static-site/data/nextday_plan.json`、`auto_trade_steps.json`
- 计划日志:`/home/ubuntu/code/trade-data/data/logs/nextday_plan_launchd.log`
- 行情:`/home/ubuntu/code/trade-data/data/etf_national_team.db`(etf_daily)
- 线上展示层:`https://ss.fx8.store/data/simtrade.json`(浏览器 UA curl)
- 信号源:`/home/ubuntu/code/trade-data/data/sentiment.db`(signal_daily)

**账本底座**:有效 signal 8 条 / 有效买入成交 8 条 / raw fill 22 条(含 provisional→confirmed 覆盖链)。

## 0. 结论摘要(先给答案)

1. **不是同日成交两次。** 159059 的两笔持仓分别成交于 **2026-12-23** 和 **2026-12-25**,不是同一天;两笔相隔 2 个自然日(12-24 没有 159059 买入)。
2. **不是 K 档位多份。** 两条 signal 的 `k_cap=1 / k_rank=1`(均为 K=1);且 K>1 生成器还会按 `etf_code` 同日去重(`nextday_plan_generator.py:873-890`),同日同标的本就不允许出现两档。
3. **真实原因 = 两个不同信号日的独立 top-1 买入:**
   - 第 1 笔:信号日 **20261222**(`signal_daily` csi_H30199 `buy_aux`),`buy_date=20261223`;因 12-22 日历断档信号被杀,12-23 17:31 由 #416 手动补账重跑 signal + buy_fill,17:35 以 12-23 09:50 5 分钟 bar **0.989** 成交。
   - 第 2 笔:信号日 **20261224**(`signal_daily` csi_H30199 再次 `buy_aux`),`buy_date=20261225`;12-25 09:50 quote_at_action 因新浪 5 分钟线**缺 09:50 bar**(09:45 直接跳 09:55)记 `engine_data_missing` 不成交,22:50 settle 第二来源按 etf_daily 当日开盘价 **0.985** 补写(显式标 `price_kind=open / fill_rule=backfill_etf_open / feasibility=unverified_no_bar`)。
4. **在「sim_trade 账本镜像 A 模式回测」口径下 = 设计内,不是重复写账 bug。** 生成器每日只保留 top-1、**不排除已持有的同 ETF**;A 模式回测对每个 `(信号日,index,signal)` 独立建一笔、允许同标的重叠持仓(`scripts/signal_kelly_backtest.py:2361-2437`;最大同时持仓按重叠区间计数 `:2106-2126`)。两笔各有独立 `signal_id / order_id / fill_id / sell_due_date(20270106 / 20270108)`。
5. **但发现一个口径分歧(真正需要拍板的点):** 自动执行链 PRD 明确写了下单前置校验「持仓不重复(该 etf 无未卖出持仓/当日已买不重买)」(`docs/auto-trade/next-day-buy-prd-20260910.md:223`),`scripts/exec_risk.py:97-101` 也实现了 `duplicate_position` 风控;但 **sim_trade_trigger 没有这条**。若产品要求仿真账本也守这条,12-25 那笔本应跳过。这不是「同一信号被写两次」,而是「回测口径 vs 实盘执行风控口径」不一致。
6. **重复执行点排查:未发现。** 全库同日同标的多笔有效买入 = **0 组**;同 `exec_date` 同标的多条有效 signal = **0 组**;每 order / 每 signal 有效买入恒 1 条。`#411 catchup` 在这两笔发生时**尚未跑过**(commit 12-25 19:32/19:52/20:40、merge main 12-25 20:56、云上文件 mtime 12-25 22:25;它只在 buy_fill 调用,12-25 22:50 是 settle 不调用,下一次 buy_fill=12-28 09:50),全库 `source=backfill` 的 signal = **0**。`#416` 手动补账与常规 trigger 不重复(不同 signal_id / 不同 exec_date)。

## 1. 显示层:用户看到的 2 份是什么

线上 `https://ss.fx8.store/data/simtrade.json`(generated_at `2026-12-25T22:55:00+08:00`)与云上 `static-site/data/simtrade.json` 一致,`positions` 共 2 条,且都是 159059:

```json
{"etf_code":"159059","etf_name":"电力ETF大成","signal_date":"20261224","exec_date":"20261225","sell_due_date":"20270108","amount":10000.0,"buy_date":"20261225","buy_price":0.985,"buy_price_kind":"open","buy_execution_mode":"quote_at_action","shares":10100.0,"buy_cost":10000.0,"buy_trigger_id":"e576116537bde290ba4cc3e8b713a7d1"}
{"etf_code":"159059","etf_name":"电力ETF大成","signal_date":"20261222","exec_date":"20261223","sell_due_date":"20270106","amount":10000.0,"buy_date":"20261223","buy_price":0.989,"buy_price_kind":"intraday","buy_execution_mode":"quote_at_action","shares":10100.0,"buy_cost":10000.0,"buy_trigger_id":"1668a3650c13e0bdf42d7a408d5ab50e"}
```

- 用户所说的「2 份」= **2 笔独立持仓,每笔 10100 份**(不是 2 份份额,也不是同一笔被拆成两行)。
- 两笔的 `signal_date / buy_date / sell_due_date / buy_price / buy_trigger_id` 全部不同 → 不是同一笔的重复展示。
- `summary.calc.n_open = 2`,与 positions 行数一致。

## 2. 全量成交记录(SQL 原文 + 结果行)

### 2.1 signal 表(159059 全量)

```sql
SELECT signal_id, signal_date, exec_date, sell_due_date, etf_code, etf_name, signal,
       source, trigger_source, k_cap, k_rank, amount, plan_prev_close, plan_hash,
       frozen_at, supersedes_signal_id, backfill_orig_date, created_at
FROM sim_trade_signal
WHERE etf_code='159059'
ORDER BY created_at;
```

结果 `count=2`:

```json
{"signal_id":"71d1f2ca4916e35f34afd76ca7ff2119","signal_date":"20261222","exec_date":"20261223","sell_due_date":"20270106","etf_code":"159059","etf_name":"电力ETF大成","signal":"buy_aux","source":"log","trigger_source":"nextday_plan.json","k_cap":1,"k_rank":1,"amount":10000.0,"plan_prev_close":0.985,"plan_hash":"1a2242c4c398389411b59c4add2fa1c4","frozen_at":"2026-12-23T17:31:16+08:00","supersedes_signal_id":null,"backfill_orig_date":null,"created_at":"2026-12-23T17:31:16+08:00"}
{"signal_id":"cef96e87d8e24e16a9218dd33f79570a","signal_date":"20261224","exec_date":"20261225","sell_due_date":"20270108","etf_code":"159059","etf_name":"电力ETF大成","signal":"buy_aux","source":"log","trigger_source":"nextday_plan.json","k_cap":1,"k_rank":1,"amount":10000.0,"plan_prev_close":0.984,"plan_hash":"6d9aaaa942343e92473168e27990f2a5","frozen_at":"2026-12-24T22:45:00+08:00","supersedes_signal_id":null,"backfill_orig_date":null,"created_at":"2026-12-24T22:45:00+08:00"}
```

关键点:两条 `source=log`、`trigger_source=nextday_plan.json`、`k_cap=1/k_rank=1`、无 supersede、无 backfill_orig_date。它们是**两个不同信号日的正常计划信号**,不是一个信号的重跑/补账副本。

### 2.2 order 表(159059 全量)

```sql
SELECT o.order_id, o.signal_id, o.side, o.etf_code, o.qty_plan, o.amount,
       o.triggered_at, o.trigger_source, o.initial_status, o.created_at
FROM sim_trade_order o
JOIN sim_trade_signal s ON s.signal_id=o.signal_id
WHERE s.etf_code='159059'
ORDER BY o.created_at;
```

结果 `count=2`:

```json
{"order_id":"d83b3558972da3e59b3b979b44a70aa2","signal_id":"71d1f2ca4916e35f34afd76ca7ff2119","side":"buy","etf_code":"159059","qty_plan":10100.0,"amount":10000.0,"triggered_at":"2026-12-23T17:31:30+08:00","trigger_source":"sim_trade_trigger.buy_fill","initial_status":"submitted","created_at":"2026-12-23T17:31:30+08:00"}
{"order_id":"2d5466e25c208988fc0c0e0d00ac94b4","signal_id":"cef96e87d8e24e16a9218dd33f79570a","side":"buy","etf_code":"159059","qty_plan":10100.0,"amount":10000.0,"triggered_at":"2026-12-25T09:50:00+08:00","trigger_source":"sim_trade_trigger.buy_fill","initial_status":"submitted","created_at":"2026-12-25T09:50:00+08:00"}
```

### 2.3 fill 表(159059 全量 raw 3 条)

```sql
SELECT f.fill_id, f.order_id, f.side, f.fill_date, f.fill_time, f.price_kind,
       f.price_raw, f.shares_real, f.status, f.supersedes_fill_id, f.source,
       f.fill_rule, f.feasibility_status, f.price_source, f.price_time, f.bar_time,
       f.correction_reason, f.created_at
FROM sim_trade_fill f
JOIN sim_trade_order o ON o.order_id=f.order_id
JOIN sim_trade_signal s ON s.signal_id=o.signal_id
WHERE s.etf_code='159059'
ORDER BY f.created_at;
```

结果 `count=3`(其中 2 条是同一 order 的 provisional→confirmed 覆盖链,不是两笔成交):

| fill_id | order_id | fill_date | fill_time | price_kind | price_raw | status | supersedes | source | fill_rule | feasibility |
|---|---|---|---|---|---|---|---|---|---|---|
| 15d6daa6d3cb44c353b8957f5aeb434e | d83b3558972da3e59b3b979b44a70aa2 | 20261223 | 09:50 | intraday | 0.989 | provisional | null | realtime | quote_at_action | ok |
| 1c020000426cd8acb41794ce0f6f8dfd | d83b3558972da3e59b3b979b44a70aa2 | 20261223 | 09:50 | intraday | 0.989 | confirmed | 15d6daa6… | bar_snapshot | recheck_bar_verified | verified |
| 3d1fa6d9428a2c501677c57234291a17 | 2d5466e25c208988fc0c0e0d00ac94b4 | 20261225 | 22:45 | open | 0.985 | confirmed | null | etf_daily | backfill_etf_open | unverified_no_bar |

- **有效买入成交 = 2 条**(`v_sim_fill_effective` 按 supersede 链过滤后),分别对应两个 order。
- 12-23 的 2 条 raw fill 是同一笔的「09:50 provisional → 22:50 bar 复核 confirmed」,价格相同、份额相同,不是两次买入。
- 12-25 的 1 条是 settle 第二来源补写,`fill_time=22:45`、`price_time=09:30`、`price_kind=open`,显式标注「非 09:50 bar 可成交价」。

### 2.4 trigger 表(159059 全量 8 条,按时间)

```sql
SELECT trigger_id, business_date, stage, action, signal_id, order_id, fill_id,
       etf_code, action_time, intended_at, triggered_at, qty, price_ref, price_kind,
       status, reason, note, created_at
FROM sim_trade_trigger
WHERE etf_code='159059'
ORDER BY created_at;
```

结果摘要(全 8 条):

| business_date | stage | action | status | reason | price_ref | 说明 |
|---|---|---|---|---|---|---|
| 20261222 | signal | freeze_signal | submitted | signal_frozen | 0.985 | 12-23 17:31 手动补跑 signal(--date 20261222) |
| 20261223 | buy_fill | buy | error | engine_data_missing | null | 第一次跑,09:50 bar 未取到 |
| 20261223 | buy_fill | buy | filled | buy_fill_ok | 0.989 | 17:35 注入同源 09:50 bar 成交 |
| 20261223 | settle | buy_confirm | filled | buy_confirmed_bar_verified | 0.989 | 22:50 bar 快照独立复核,价格不变 |
| 20261223 | reconcile | reconcile | filled | reconcile_matched | 0.989 | 23:05 对账 |
| 20261224 | signal | freeze_signal | submitted | signal_frozen | 0.984 | 22:45 正常 signal 阶段 |
| 20261225 | buy_fill | buy | error | engine_data_missing | null | 09:50 无可成交 bar |
| 20261225 | settle | buy_backfill | filled | buy_backfilled | 0.985 | 22:50 settle 第二来源补写 |

### 2.5 event 表(关键 5 条)

```sql
SELECT event_type, event_at, payload, source, note
FROM sim_trade_event
WHERE order_id IN (SELECT order_id FROM sim_trade_order WHERE etf_code='159059')
ORDER BY created_at;
```

- 2026-12-23 17:31 `fill_failed`: `{"stage":"buy_fill","date":"20261223","reason":"engine_data_missing","etf_code":"159059"}`
- 2026-12-23 17:35 `bar_snapshot`: `{"action_time":"09:50","bar":{"close":0.989,"high":0.99,"low":0.989,"open":0.989,"time":"09:50","volume":202500},"price_source":"bars_json","feasibility_status":"ok"}`
- 2026-12-23 17:37 `manual_backfill`: 记录 `plan_original={"date":"20261222","buy_date":"20261223","etf_code":"159059","signal":"buy_aux","prev_close":0.985,"track_score":79.9}`;原因=`manual_backfill_20261222_signal_killed_by_calendar_gap`;runlog 明确「第一次 buy_fill 17:31:30 engine_data_missing(失败行如实保留), 第二次 17:35:15 filled」
- 2026-12-25 09:50 `fill_failed`: `{"stage":"buy_fill","date":"20261225","reason":"engine_data_missing","etf_code":"159059"}`
- 2026-12-25 22:50 `settle_backfill`: `{"stage":"settle_backfill","date":"20261225","price_raw":0.985,"fill_source":"etf_daily"}`

## 3. 定性:跨两天各一笔,不是同日两次,也不是 K 档位

| 维度 | 第 1 笔 | 第 2 笔 |
|---|---|---|
| 信号日 signal_date | 20261222 | 20261224 |
| 执行日 exec_date / 买入日 | 20261223 | 20261225 |
| 信号类型 | buy_aux | buy_aux |
| K 档位 | k_cap=1 / k_rank=1 | k_cap=1 / k_rank=1 |
| 计划来源 | nextday_plan.json(12-22 22:30 生成) | nextday_plan.json(12-24 22:30 生成) |
| 成交价 | 0.989(12-23 09:50 bar close) | 0.985(12-25 开盘价,settle 兜底) |
| 成交写入者 | buy_fill 手动补跑(17:35)→ settle 复核 | settle 1a 漏跑补写(22:50) |
| 到期卖出日 | 20270106 | 20270108 |
| signal_id | 71d1f2ca… | cef96e87… |
| order_id | d83b3558… | 2d5466e2… |

- 同日?**否**。两笔 buy fill_date 分别是 20261223 与 20261225。
- 同日几秒/几分钟间隔?**不适用**;跨 2 个自然日(中间 12-24 无 159059 买入)。
- K 档位多份?**否**。K=1;而且 K>1 也会同日按 etf_code 去重。

## 4. 两个信号日的计划证据(计划文件/日志原文)

### 4.1 信号源 signal_daily(csi_H30199 = 159059 跟踪指数)

```sql
SELECT date, index_id, signal, reason
FROM signal_daily
WHERE index_id='csi_H30199' AND date IN ('20261222','20261223','20261224','20261225')
ORDER BY date;
```

结果:
- 20261222:`buy_aux`(布林下轨回归, RSI=38, 情绪分=29[冰点])
- 20261223:**无 csi_H30199 行**
- 20261224:`buy_aux`(布林下轨回归, RSI=35, 情绪分=37[偏冷])
- 20261225:`sell_stop_loss`(ATR×3.5 止损;A 模式固定 D+10 不响应止损,仅说明当天指数另有卖出信号)

### 4.2 计划生成日志(逐日三段,`nextday_plan_launchd.log`)

- **2026-12-22 22:30**(`=== nextday_plan.sh 开始 2026-12-22 22:30:00 ===` 之后):
  - `K=1 保留信号=['csi_H30199|buy_aux|159059 ts=79.9']`
  - `159059 电力ETF大成 prev_close=0.985 amount=10000 signal=buy_aux track_score=79.9 buy_date=20261223`
  - `计划条目=1 buy_date=20261223`
  - 新计划文件 333B;旧文件 246B(前一日空计划)
- **2026-12-23 22:30**:
  - 主计划:`计划条目=0 buy_date=20261224`(`K=1 保留信号=[]`)→ **12-24 没有 159059 买入信号**
  - 回填段:`[回填20261222] K=1 保留信号=['csi_H30199|buy_aux|159059 ts=79.9']` → `[回填] 幂等跳过 buy_date=20261223(已在表且 etf_code/track_score 一致)`(证明 12-22 那笔不会被回填段再追加一笔)
  - 新计划文件 246B(空);旧文件 333B(12-22 计划)
- **2026-12-24 22:30**:
  - `K=1 保留信号=['csi_H30199|buy_aux|159059 ts=72.3']`
  - `159059 电力ETF大成 prev_close=0.984 amount=10000 signal=buy_aux track_score=72.3 buy_date=20261225`
  - `计划条目=1 buy_date=20261225`
  - 新计划文件 333B;旧文件 246B(12-23 空计划)

**结论**:159059 在 12-22 和 12-24 两个计划日都作为当日 K=1 的 top-1 被选中。12-23 的主计划是空的,不存在「12-24 再买一次」;12-25 那笔来自 12-24 计划,不是 12-22 计划的重复执行。

### 4.3 行情核对(etf_daily)

```sql
SELECT date, etf_code, etf_name, open, high, low, close, accum_nav
FROM etf_daily
WHERE etf_code='159059' AND date IN ('20261222','20261223','20261224','20261225')
ORDER BY date;
```

结果:
- 20261222:open 0.991 / high 0.991 / low 0.981 / close **0.985**(= 12-22 计划 prev_close 0.985)
- 20261223:open **0.989** / high 0.990 / low 0.980 / close 0.981(第 1 笔成交价 0.989 在当日 [low,high] 内)
- 20261224:open 0.988 / high 0.988 / low 0.975 / close **0.984**(= 12-24 计划 prev_close 0.984)
- 20261225:open **0.985** / high 0.986 / low 0.975 / close 0.978(第 2 笔兜底价 = 当日开盘价)

### 4.4 12-25 为什么 09:50 没成交(bar 缺口实测)

用生产代码同一函数 `sim_fill_engine.fetch_5min_bars_http("159059", datalen=60, date="20261225")` 复拉(2026-12-27 只读复现):

- 返回 33 根 5 分钟 bar,时间序列:`09:35, 09:40, 09:45, 09:55, 10:00, …` — **没有 09:50**。
- `bar_for_action(bars, "09:50")` → `None`;`bar_for_action(bars, "09:45")` → 09:45 bar(0.983)。
- 契约 B1 口径:仅有 5 分钟 bar 时取「标签 == 声称成交时点」的 bar(`exec_semantics.py:22`、`sim_fill_engine.py:167-198`)。缺 09:50 bar ⇒ `data_missing` 不成交(正确,不拿开盘价冒充 09:50 可成交价)。
- 对照 12-23 / 12-24 同日复拉:**都存在 09:50 bar**(12-23 09:50 = 0.989/0.990/0.989/0.989;12-24 09:50 = 0.977 一字)。说明 12-25 是**该标的该 5 分钟窗口无成交导致数据源无 bar**,不是取价代码坏了。

> 说明:settle 1a 在 bar 重放不成交后用 etf_daily 开盘价兜底,是既有设计(`docs/auto-trade/sim-trade-trigger-design-20261120.md:118`;`docs/auto-trade/execution-semantics-contract.md:61` 明确「显式标 backfill_etf_open + unverified_no_bar,不冒充」)。本次 12-25 成交行符合该契约:R3 机检允许 `price_kind=open` 的 `fill_time ∈ {09:30, 22:45}`,`feasibility_status=unverified_no_bar` 豁免 bar 区间核对(`check_sim_fill_feasibility.py:58`,R3 规则见其 docstring)。

## 5. 是否「设计内」:代码与回测口径

### 5.1 生成器:每日 top-1,不查已持有

`scripts/nextday_plan_generator.py` `_build_plan_for_day()`(`:773-938`)的筛选链:
1. `signal_daily` 当日 buy 类信号(`:788-838`)
2. 入样宇宙 + AI 降亏过滤(`:794-838`)
3. 排序后 `kept_signals[:_k]`,默认 K=1(`:891`)
4. 生成 `prev_close / amount / signal / signal_date / buy_date`(`:923-937`)

**全函数没有任何「查当前持仓 / 同 ETF 未平仓则跳过」的逻辑**。所以只要同一 ETF 的指数在连续两个信号日都出 buy 类信号且是 top-1,就会连续两天各生成一条计划。这是当前 `2 份` 的直接来源。

### 5.2 回测:同标的多笔重叠持仓是正常形态

`scripts/signal_kelly_backtest.py`:
- `for date, iid, sig in buy_rows:`(`:2361`)对**每个信号日**独立调 `_backtest_one()`(`:2412`),不检查组合里是否已持有同一 ETF;
- `_max_concurrent(trades)`(`:2106-2126`)按 `buy_date/sell_date` 区间重叠计数,注释明确「持仓中 trade 视为至今仍持有」,即允许同标的重叠持仓。

因此 sim_trade 账本(按信号逐笔建仓)与 A 模式回测是同一口径:**同 ETF 在不同信号日各买 1 万,各自持有 10 个交易日**。

### 5.3 但自动执行链有「禁止重复建仓」风控(口径分歧)

- PRD:`docs/auto-trade/next-day-buy-prd-20260910.md:223` 「下单前置校验 … **持仓不重复(该 etf 无未卖出持仓/当日已买不重买)**」
- 代码:`scripts/exec_risk.py:13`(规则 ④)、`:97-101` `check_no_open_position()` → 命中返回 `duplicate_position`(reason:`{security} 已有未平仓持仓 {amount} 份`)
- 该规则由 nextday_exec 使用(**操作计划执行链**;调用点 `scripts/nextday_exec.py:78,724`),sim_trade_trigger **没有调用**。

实测旁证:`docs/auto-trade/autoexec-replay-20261209.md:53` 记录历史回放中 5 笔买入因 `duplicate_position` 被 skip(1012/1020 560230、1021/1026 588150、1124 159213),说明这条风控在 nextday_exec 链是真实生效的。

> **结论**:同一事实(「同 ETF 已有未平仓时是否还能再买」)在两条链有两种口径:
> - sim_trade 账本/A 模式回测:**允许**,按信号逐笔持有;
> - nextday_exec 实盘执行:**禁止**,风控拒单。
>
> 本次 2 份不是 bug,而是这个口径分歧在 159059 上的第一次显性化。要不要统一、以哪边为准,需要用户拍板(见 §9.3)。

## 6. 重复成交排查(逐条排除派单里的三种猜想)

### 6.1 猜想 A:#411 catchup 与常规 trigger 撞同一 (date,etf)

**排除**。证据:
- `_catchup_backfilled_buys()` 定义在 `scripts/sim_trade_trigger.py:946-1088`,只在 `run_buy_fill()` `:1114` 调用。
- 该函数代码提交:`d870e8c30 2026-12-25 19:32:46 feat(#411)` / `18c652fd3 2026-12-25 19:52:52` / `c416f3242 2026-12-25 20:40:03`;合入 main:`cef7925e0 2026-12-25 20:56:16`;云上 `scripts/sim_trade_trigger.py` mtime `2026-12-25 22:25:49`。(派单背景写「12-26 上线」;实测合入是 12-25 20:56,但结论不变——catchup 只在 buy_fill 调用,12-25 22:50 是 settle,不会跑它。)
- 两笔买发生在 12-23 17:35 与 12-25 22:50(settle),12-25 的 buy_fill 09:50 时 catchup 代码还不存在;catchup 也**不在 settle 调用**。下一次 buy_fill 是 **12-28 09:50**(12-26/27 周末),所以 #411 **至今一次都没在 buy_fill 跑过**。
- 全库 `sim_trade_signal WHERE source='backfill' OR backfill_orig_date IS NOT NULL` → **count=0**;`sim_trade_event WHERE event_type LIKE '%backfill_catchup%'` → **0 条**(只有 settle_backfill/manual_backfill)。

即便 #411 当时在跑,它的 3 条幂等也会挡住这两笔:
- 幂等 1(`:1009-1014`):`etf_code=code AND exec_date=B` 已存在 → 跳过。12-22 手动补账的 signal `exec_date=20261223=B`,所以对 B=20261223 的 steps 回填行会命中幂等 1。
- 幂等 2(`:1015-1020`):`etf_code=code AND exec_date=date AND source<>'backfill'` 已存在 → 跳过。
- 幂等 3(`:1021-1026`):`etf_code=code AND backfill_orig_date=B AND source='backfill'` 已存在 → 跳过。

### 6.2 猜想 B:#416 手动补账与后续常规 trigger 重复

**排除**。证据:
- 手动补账的 signal 是 12-22 → exec 12-23;后续常规 signal 是 12-24 → exec 12-25,两者 `signal_id`、`signal_date`、`exec_date`、`plan_prev_close` 全不同(见 §2.1/§2.3)。
- 12-23 的常规 signal 阶段(systemd log `signal date 20261223 rows=0`)与 12-23 22:30 计划(`计划条目=0 buy_date=20261224`)都证明 12-24 没有 159059 的计划;不存在「补账后再被常规 trigger 买一次」。
- 手动补账的重跑幂等:signal_id = sha1(`A|sig_date|exec_date|code|plan_hash`)(`:506-509`),同计划重跑同 ID → `INSERT OR IGNORE`;fill 重跑异价时新 provisional 会 `supersedes_fill_id` 指向旧行(`:1378-1395`),一单始终只有 1 条有效买入。
- 12-23 17:31 的第一次 buy_fill 失败行(`engine_data_missing`)与 17:35 的成功行是同一 order 的两次尝试,不是两笔成交;失败行留痕是 append-only 审计要求。

### 6.3 猜想 C:别的写入点

**排除**。全库只有 8 个 signal,买入写入点只有两类:
1. `run_buy_fill()` 的正常/失败/重跑成交(`:1400-1423`);
2. `run_settle()` 1a 漏跑补写(`:1840-1947`)——12-25 那笔走这里,但对应的是**另一个 signal/order**,不是 12-23 那笔的重复。

除此之外没有第三个会写 `sim_trade_fill` 的业务路径(手工 SQL 写入不在生产链)。

### 6.4 全库影响面扫描(同 (date,etf) 多笔)

```sql
-- D1: 同日同 ETF 多笔有效买入(必须 0)
SELECT f.fill_date, s.etf_code, COUNT(*) n
FROM v_sim_fill_effective f
JOIN sim_trade_order o ON o.order_id=f.order_id
JOIN v_sim_signal_effective s ON s.signal_id=o.signal_id
WHERE f.side='buy'
GROUP BY f.fill_date, s.etf_code HAVING COUNT(*)>1;
-- 结果:0 组

-- D2: 同 exec_date 同 ETF 多条有效 signal(必须 0)
SELECT exec_date, etf_code, COUNT(*) n
FROM v_sim_signal_effective
GROUP BY exec_date, etf_code HAVING COUNT(*)>1;
-- 结果:0 组

-- D3: 同一 order / 同一 signal 多笔有效买入(必须 0)
SELECT o.order_id, COUNT(*) n
FROM v_sim_fill_effective f JOIN sim_trade_order o ON o.order_id=f.order_id
WHERE f.side='buy' GROUP BY o.order_id HAVING COUNT(*)>1;
-- 结果:0 组
SELECT o.signal_id, COUNT(*) n
FROM v_sim_fill_effective f JOIN sim_trade_order o ON o.order_id=f.order_id
WHERE f.side='buy' GROUP BY o.signal_id HAVING COUNT(*)>1;
-- 结果:0 组

-- 同日同 ETF raw fill 分布(含覆盖链)
SELECT f.fill_date, s.etf_code, COUNT(*) raw_n, COUNT(DISTINCT f.order_id) orders,
       GROUP_CONCAT(f.status) sts
FROM sim_trade_fill f
JOIN sim_trade_order o ON o.order_id=f.order_id
JOIN sim_trade_signal s ON s.signal_id=o.signal_id
WHERE f.side='buy'
GROUP BY f.fill_date, s.etf_code ORDER BY f.fill_date;
-- 结果:只有 20261203 159103 与 20261223 159059 的 raw_n=2,均是同一 order 的
--       provisional+confirmed 覆盖链(orders=1),不是重复买入。
```

- **全库同日同标的多笔有效买入:0 组;同 exec_date 同标的多条有效 signal:0 组;每 order/signal 有效买入恒 1 条。**
- 全库唯一「同 ETF 多笔」就是 159059 的 12-23 / 12-25 两笔**跨日**持仓;其余 6 个 signal 的 ETF 各不相同(159213/501019/161032/159086/159795/159103)。

### 6.5 #411 首次真实运行的观察点(12-28 09:50)

当前 `auto_trade_steps.json` 里 `backfilled=true` 的买入行去重后共 **13 个 (原 buy_date, etf_code)**:

```
20260903 513400 / 20260904 560230 / 20260907 159023 / 20260908 516390 /
20260909 512820 / 20260910 159905 / 20260914 513260 / 20260915 560260 /
20260916 159866 / 20260917 159213 / 20261109 159513 / 20261116 159697 / 20261217 513650
```

- 12-28 的窗口是 B ∈ {20261228, 20261225(前一交易日)};这 13 个都不在窗口 → 全部走 `backfill_catchup_skipped`(每个 (B,code) 记一次事件),**不会新买**。
- 其中 12-17 513650 是历史晚到信号(美股 us_spx 12-17 早才落库)的遗留行,12-28 会记一次超窗跳过,属预期。
- **验收建议**:12-28 09:50 后查 `sim_trade_event WHERE event_type='backfill_catchup_skipped'` 应为 13 条左右、`sim_trade_signal WHERE source='backfill'` 仍为 0;若有新增 backfill signal,再按 §6.1 的幂等链复核。

## 7. 已排除的「同日两次」假阳性来源(避免下次误判)

1. **raw fill 的 provisional→confirmed 两条**:12-23 和 12-03 都各有 2 条 raw fill,但 `supersedes_fill_id` 链 + `v_sim_fill_effective` 后只有 1 条有效买入。看 raw 行数会误以为「两笔」。
2. **`auto_trade_steps.json` 的 seq1/seq2/seq3**:同一计划日有 3 条 buy 行(默认档/竞价档/尾盘兜底),seq2 常是「查 today_trades 已成交」的确认,seq1+seq2 可能都显示 done,但底层是**同一笔委托**。12-25 的 steps 就是 seq1 done(entrust_no `MB202612250002`、actual_price 0.984)+ seq2 done(history=`confirm: 查 today_trades 已成交`,同 actual_price/actual_shares,无独立 entrust_no),不是两次买入。
3. **操作计划链 vs 仿真账本链是两套账**:nextday_exec 用 `data/mock_broker_state.json`,sim_trade 用 `data/sim_trade.db.mock_broker.json`,两者互不共享持仓。12-25 nextday_exec 的 mock 买入(0.984)与 sim_trade 的 settle 补写(0.985)是两套账各记各的,不能相加为「3 份」。

## 8. 「是不是 bug」的最终判定

| 判据 | 结果 |
|---|---|
| 同一 signal / order 被写了两笔有效买入? | **否**(D3=0) |
| 同一天同一 ETF 被买两次? | **否**(D1=0;两笔日期 12-23 / 12-25) |
| 同一计划日同一 ETF 出现两档(K>1)? | **否**(k_cap=1;K>1 也会同日 etf_code 去重) |
| 两条 signal 是否来自同一计划文件的重放? | **否**(12-22 计划 vs 12-24 计划,日志/文件大小/prev_close 均不同) |
| #411 catchup 或 #416 补账是否造成重复? | **否**(catchup 未跑、0 backfill signal;补账信号与常规信号不同日) |
| 账本是否忠实反映 A 模式回测? | **是**(回测每个信号日独立一笔、允许同标的重叠) |
| 是否与实盘执行链「持仓不重复」风控冲突? | **是**(口径分歧,需拍板;不是写账 bug) |

**最终定性:设计内多份(跨两个信号日各 1 笔,K=1),不是重复成交 bug;唯一需要处理的是「仿真账本是否要遵从 nextday_exec 的持仓不重复风控」这个口径决策。**

## 9. 防复发建议(可落地位置)

> 按 §5.7:以下分「方案」(有明确预期+可独立复现的证据用例)与「建议」(需拍板的口径变更)。口径变更未拍板前不实施。

### 9.1 方案 A(硬机检):把「绝不允许的重复」挂到现有发布闸门

**落点**:`scripts/check_sim_trade_trigger_consistency.py` `run()`(`:154-174`,在 `:170` 之后加 `failures += check_no_duplicate_buys(con)`)。
**为什么在这里**:该脚本已被 `scripts/simtrade_export_publish.sh:63` 作为 22:55 发布前的硬闸门调用;FAIL → staging 丢弃、正式 simtrade.json 不换、R2 不上传、systemd failed 告警(`simtrade_export_publish.sh:48-67`)。不新增定时器、不新增链路。

**检查 SQL(D1-D3 必须为 0,任一非 0 即 FAIL)**:

```sql
-- D1 同日同 ETF 多笔有效买入
SELECT f.fill_date, s.etf_code, COUNT(*) n
FROM v_sim_fill_effective f
JOIN sim_trade_order o ON o.order_id=f.order_id
JOIN v_sim_signal_effective s ON s.signal_id=o.signal_id
WHERE f.side='buy'
GROUP BY f.fill_date, s.etf_code HAVING COUNT(*)>1;

-- D2 同 exec_date 同 ETF 多条有效 signal
SELECT exec_date, etf_code, COUNT(*) n
FROM v_sim_signal_effective
GROUP BY exec_date, etf_code HAVING COUNT(*)>1;

-- D3 同一 order 多笔有效买入
SELECT o.order_id, COUNT(*) n
FROM v_sim_fill_effective f JOIN sim_trade_order o ON o.order_id=f.order_id
WHERE f.side='buy' GROUP BY o.order_id HAVING COUNT(*)>1;
```

**实现预期(可观测 X→Y)**:
- 现在跑这三条 SQL → 0 组(已实测);上线后正常日仍 0 组,闸门零输出 PASS。
- 人为构造一个同日同 ETF 的第二笔有效买入(测试库) → `check_sim_trade_trigger_consistency.py` 退出码 1,`simtrade_export_publish.sh` 丢弃 staging、不上传 R2。
**证据用例(事先写定)**:
1. 用 `sim_trade_db.init_db()` 建临时库,插入两条同 `fill_date` 同 `etf_code` 的确认买入(不同 order)→ 脚本必须 exit 1 且输出包含 `D1`。
2. 生产库只读跑一遍 → exit 0。
3. `python3 scripts/tests/test_sim_trade_trigger_consistency.py`(若已有)加新用例,补齐 D1-D3 正反例。

### 9.2 方案 B(软提示):同 ETF 跨日多笔作为 INFO/说明,不阻断

**落点二选一或都做**:
- `check_sim_trade_trigger_consistency.py` 增加 `report_same_etf_open(con)`:`SELECT etf_code, COUNT(*) n, GROUP_CONCAT(signal_date) FROM v_sim_trade_position WHERE closed=0 GROUP BY etf_code HAVING COUNT(*)>1`,输出到 JSON 的 `note`(不加入 `failures`)。当前会输出 `159059 n=2 signal_date=20261222,20261224`。
- `static-site/admin/ops.js:1028-1030` 持仓表上方,若同 `etf_code` 出现 >1 行,加一行提示:「同标的多笔=不同信号日各一笔,按各自到期日卖出」;数据可由 `export_sim_trade.py:169-188` 增加 `same_etf_open_count` 字段提供(或前端按 positions 自行 group,无需改导出)。
**实现预期**:不再把「同标的两行」误读为重复买入;不改变任何账本行。**证据用例**:线上页面 159059 区域出现该提示;positions 行数仍为 2。

### 9.3 建议(需拍板):仿真账本是否也执行「持仓不重复」

**背景**:PRD `:223` + `exec_risk.py:97-101` 要求 nextday_exec 禁止同 ETF 重复建仓;sim_trade 目前没有。两条路:

- **路线 1:仿真账本也禁止(向实盘风控对齐)**
  - 落点:`scripts/sim_trade_trigger.py` `run_buy_fill()` 在 `confirmed` 检查(`:1154-1157`)之后、下单之前,增加:
    ```sql
    SELECT 1 FROM v_sim_trade_position
    WHERE etf_code=? AND closed=0 AND signal_id<>? LIMIT 1
    ```
    命中则 `continue` 并把这条尝试记成 `skipped` + reason `duplicate_position`(需在 `scripts/sim_trade_db.py:39-55` 的 `TRIGGER_REASONS` 增加该 code),同时写一条 `sim_trade_event`。
  - **代价(必须诚实标注)**:A 模式回测允许同标的重叠,sim 账本若禁止,则**仿真不再与回测逐笔同构**,summary 的 n/收益/最大同时持仓会与回测分叉。这是口径变更,不是 bug 修复。
  - 证据用例:构造「12-23 已持有 159059 + 12-25 同 ETF signal」→ 12-25 记 `skipped/duplicate_position`,不生成 order/fill;回测对照数字需重新说明口径。
- **路线 2:保持回测口径(允许同标的多笔)**
  - 落点:在 `docs/auto-trade/sim-trade-trigger-design-20261120.md` 明确写「同 ETF 不同信号日可各买 1 万,按各自到期日卖出;只有同一天同 ETF 才禁止」;配 §9.2 的 UI 说明。
  - 证据用例:159059 两笔保留;D1/D2/D3 仍为 0;12-28 之后无新增同日重复。
- **建议(按 §5.7 ⑤标注为建议,未做影响回测)**:在没有用户明确要求「仿真要像实盘一样拒绝重复建仓」之前,优先路线 2(保持与回测同构),因为它不改变已上线口径;同时把口径写清、把 UI 说明补上。若用户认为实盘风控优先,再走路线 1,并接受仿真/回测分叉。

### 9.4 建议:#411 首次运行前的专项测试(12-28 09:50 前)

**落点**:`scripts/tests/` 新增/补充用例(文件名建议 `test_sim_trade_catchup_20261225.py`),覆盖:
1. **手动补账碰撞**:steps 有 `(B=20261223, code=159059, backfilled=true)` 的 buy 行,账本已有 `signal(exec_date=20261223, code=159059, source=log)` → `_catchup_backfilled_buys(con, args, date=20261224, dates)` 返回 `catchup_already≥1`、`catchup_inserted=0`,不新增 signal。
2. **当日已有常规信号**:steps 有 `(B=prev_day, code=X, backfilled=true)`,账本已有 `signal(exec_date=date, code=X, source=log)` → 幂等 2 命中,不新增。
3. **重复 backfill**:已有 `source=backfill, backfill_orig_date=B` → 幂等 3 命中。
4. **超窗**:B 远早于窗口 → 不新增 signal,只记一次 `backfill_catchup_skipped`(同 note 不重复轰炸,L60 精神)。
**证据用例**:上述 4 个用例用临时 DB 跑,断言 signal 行数与 event 行数;`pytest -q scripts/tests/test_sim_trade_catchup_20261225.py` 全绿。
**为什么现在做**:#411 代码已在云上(12-25 22:25),但从未跑过;12-28 09:50 是第一次真实 buy_fill。此时补测成本最低。

### 9.5 建议(显示层):把「开盘价兜底」在持仓表也说清

**现状**:持仓表(`static-site/admin/ops.js:1009-1030`)只对 legacy(execution_mode 为空)标注开盘价;12-25 这笔 `buy_price_kind=open` + `buy_execution_mode=quote_at_action`(非 legacy),页面成本价显示 0.985 但**没有标注这是 settle 开盘价兜底**。成交表(`ops.js:1032-1034`)有「开盘价」标签,持仓表没有。
**落点**:`ops.js:1022-1030` 的 `buyCost` 单元格增加条件:`p.buy_price_kind==='open' && p.buy_execution_mode` → 显示 `money(p.buy_price)` + 角标「开盘价兜底(09:50 无bar)」(hover 全文)。所需 `buy_fill_rule/feasibility_status` 可在 `export_sim_trade.py:143-176` 的 `_buy_select` 里顺带回查两列(旧库 `_has_column` 兜底)。
**实现预期**:159059 的 12-25 持仓成本价旁出现「开盘价兜底」角标;12-23 持仓仍显示 09:50 时点价无角标。**证据用例**:无痕浏览器打开 admin「模拟交易」tab,两行 159059 的角标符合预期;`curl` 线上 simtrade.json 新增字段有值。
> 注:这是显示层改动,按 §24 需同 commit bump 版本串/重建 min;不属于本次只读诊断范围。

### 9.6 不建议动的点(诚实边界)

- **不建议**为了「让 12-25 有 09:50 价」而放宽 B1 口径(拿 09:45 或开盘价冒充 09:50)。那会重犯 159103 的老毛病(把不可成交价冒充成时点价)。若确需提高成交连续性,应作为独立方案评估「1 分钟 bar 源」或「最近 bar 容差 + 显式标记」,需用户拍板。
- **不建议**把同 ETF 两笔在持仓表合并成一行:两笔各有独立 `sell_due_date`(20270106/20270108),合并会丢失逐笔到期语义。

## 10. 未验证 / 边界

- **未验证**:「禁止同 ETF 重复建仓」若套到仿真账本,对回测/仿真收益、最大同时持仓、胜率的影响(未跑对照回测)。§9.3 路线 1 的代价是按设计逻辑推断,不是实测数字。
- **未验证**:1 分钟 bar 源在 12-25 09:50 是否可得(`sim_fill_engine` 当前只拉 5 分钟线;未测试其他源)。§9.6 只作选项,不作推荐。
- **未验证**:R2 上历史 `nextday_plan.json` 的逐日版本(本报告用本地生产文件 + 生成日志的 R2 old_read sha/size 交叉验证;未逐日拉 R2 protected-versions)。
- **未覆盖**:nextday_exec 链自身的持仓状态与 sim 账本的长期对账(两套 mock 账本互不共享)。本次只确认它们不是同一个「2 份」的来源。
- **只读承诺**:全程对云上 DB 只跑 SELECT(`mode=ro`),未写任何账本/生产文件;唯一写操作是本地报告文件与 feat 分支 commit。

## 11. 复现命令与 SQL 原文

云上只读连接(所有查询同一入口):

```bash
ssh -4 -i ~/tdsignal.pem ubuntu@122.51.111.173 'python3 - <<"PY"
import sqlite3
con = sqlite3.connect("file:/home/ubuntu/code/trade-data/data/sim_trade.db?mode=ro", uri=True)
con.row_factory = sqlite3.Row
# 在此粘贴 §2/§6 的 SQL
PY'
```

本次关键查询(按报告顺序):
1. §2.1 signal 全量
2. §2.2 order 全量
3. §2.3 fill 全量
4. §2.4 trigger 全量
5. §2.5 event(159059 两个 order)
6. §4.1 signal_daily(csi_H30199)
7. §4.3 etf_daily(159059)
8. §6.4 D1-D3 + raw fill 分布
9. §6.1 backfill signal / catchup event 计数
10. §6.5 `auto_trade_steps.json` backfilled 行去重

计划日志定位:

```bash
grep -n "=== nextday_plan.sh 开始 2026-12-2[234]" \
  /home/ubuntu/code/trade-data/data/logs/nextday_plan_launchd.log
# 12-22 段:12917 起;12-23 段:13087 起;12-24 段:13233 起
```

线上展示层核对:

```bash
curl -s -A "Mozilla/5.0 ... Chrome/120 Safari/537.36" \
  https://ss.fx8.store/data/simtrade.json | python3 -c '...'
# generated_at=2026-12-25T22:55:00+08:00; 159059 positions=2; summary.n_open=2
```

## 12. 已验证方法 / 数据源清单

- 云上权威账本 `sim_trade.db`:5 张表 + 4 视图,只读 SQL 全量扫描(8 signal / 8 有效买入 / 22 raw fill)
- 线上产物 `https://ss.fx8.store/data/simtrade.json` 与云上 `static-site/data/simtrade.json`:positions 2 行一致,generated_at 12-25 22:55
- 计划生成日志 `nextday_plan_launchd.log`:12-22/12-23/12-24 三段 main + 回填段原文
- 步骤文件 `auto_trade_steps.json`:204 行,其中 159059 共 12 行(含 12-23 skip、12-25 seq1/seq2 done);全文件另有 13 个 backfilled (B,code) 候选(供 #411 首跑观察)
- `signal_daily`:12-22/12-24 csi_H30199 buy_aux,12-23 无,12-25 sell_stop_loss
- `etf_daily`:12-22~12-25 OHLC/accum_nav
- 5 分钟 bar 源(生产同一函数复拉):12-23 有 09:50 bar、12-24 有 09:50 bar、12-25 无 09:50 bar(09:45→09:55)
- 代码静态核对:`sim_trade_trigger.py`(#411/catchup/幂等/buy_fill/settle)、`nextday_plan_generator.py`(每日 top-1/无持仓过滤/K>1 去重)、`signal_kelly_backtest.py`(逐信号独立建仓/重叠计数)、`exec_risk.py`(duplicate_position)、`export_sim_trade.py`/`ops.js`(持仓显示层)、`simtrade_export_publish.sh`(发布闸门)、`check_sim_trade_trigger_consistency.py`(闸门挂载点)
- git 版本:云上 HEAD 3f61824f2(main);#411 提交 d870e8c30/18c652fd3/c416f3242(12-25 19:32/19:52/20:40),merge main cef7925e0(12-25 20:56:16);文件 mtime 12-25 22:25:49
