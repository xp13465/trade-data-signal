# 自动执行器 mock 5 日全链演练报告(批 6 G19)

> 日期:2026-12-03
> 范围:`EXECUTOR=sim` + MockBroker,回放 5 个真实历史交易日的 `etf_daily` 行情,逐日跑
> `place → confirm → tail → sell → summary` 全链。
> 红线:不接真实券商、不发通知、不装 timer、不启生产 AUTO_EXEC、不写 static-site/生产 data/、
> 不写公开 R2。所有产物落临时目录。
> 复现脚本:`docs/auto-trade/scripts/exec_dryrun_5d.py`。

## 1. 结论

- **5/5 日全链 0 人工干预**:五阶段(`place/confirm/tail/sell/summary`)全部 rc=0,脚本 `all_ok=True`。
- **5/5 日 summary 对账(步骤表 vs 券商回报)无 mismatch**;每日买入闭环 done / 失败均按预期落状态。
- 成交价与 `etf_daily` 当日 OHLC 逐项核对:**有成交的 4 日全部逐位一致**(低开=开盘价、回落=昨收、
  不回落尾盘=收盘代理、部分成交=开盘价+收盘代理)。
- 涨停日按预期无买入;演练**暴露 1 个影响 PASS 判定的边界**(买入未成交的卖出行在到期日仍会尝试
  卖出,被券商以 `position_insufficient` 拒绝并落 failed);§6 另记录 2 项(1 个步骤展示层残留 +
  1 个场景建模效应)。本批未修,记录在 §6。

## 2. 可复现命令

```bash
# 只读本地权威 etf_daily;所有写入在 --workdir 临时目录
REPO=/Users/linhuichen/code/trade-data \
  python3 docs/auto-trade/scripts/exec_dryrun_5d.py \
  --workdir /tmp/sim-dryrun-5d \
  --json-out /tmp/sim-dryrun-5d/result.json
```

输出末行:`[done] all_ok=True workdir=/tmp/sim-dryrun-5d`。
每个交易日一个子目录,包含 `nextday_plan.json` / `auto_trade_steps.json` / `scenarios.json` /
`prices.json` / `auto_exec.json`(temp,enabled=true 仅指向临时目录)/ `mock_broker_state.json` /
`exec_breaker.json` / `auto_exec_audit.jsonl`。

场景与真实历史日(行情取自 `etf_daily`,原样回放):

| # | 执行日 | ETF | 场景 | 当日 OHLC(前收) | 说明 |
|---|---|---|---|---|---|
| 1 | 20261008 | 159100 巴西ETF华夏 | limit_up_reject | O/H/L/C=1.247(前收 1.134) | 全天一字涨停(+9.96%) |
| 2 | 20261027 | 510300 沪深300ETF华泰 | high_open_pullback | O 4.186 / L 4.123 / C 4.123(前收 4.179) | 高开回落 |
| 3 | 20261028 | 510300 沪深300ETF华泰 | high_open_no_pullback | O 4.155 / L 4.132 / C 4.152(前收 4.123) | 高开不回落 |
| 4 | 20261029 | 510300 沪深300ETF华泰 | low_open | O 4.145 / H 4.146 / L 4.103 / C 4.111(前收 4.152) | 低开 |
| 5 | 20261104 | 510500 中证500ETF南方 | partial_fill | O 6.374 / L 6.35 / C 6.661(前收 6.380) | 首笔部分成交 |

> 演练把「T 日出信号、T+1 买入、D+10 卖出」压缩到同一日内跑完,故计划 `signal_date=buy_date=执行日`、
> 卖出 `sell_date=执行日`。这是演练构造,不是生产时序。

## 3. 结果汇总(1:1 数字)

| 执行日 | 场景 | 计划份额 | 买入成交 | 买入均价 | 卖出成交 | summary | summary 对账 |
|---|---|---|---|---|---|---|---|
| 20261008 | limit_up_reject | 8800 | 无 | — | 无 | done=0 failed=yes | no mismatch |
| 20261027 | high_open_pullback | 2300 | 2300@4.179 | 4.179 | 2300@4.123 | done=1 failed=no | no mismatch |
| 20261028 | high_open_no_pullback | 2400 | 2400@4.152 | 4.152 | 2400@4.152 | done=1 failed=no | no mismatch |
| 20261029 | low_open | 2400 | 2400@4.145 | 4.145 | 2400@4.111 | done=1 failed=no | no mismatch |
| 20261104 | partial_fill | 1500 | 700@6.374 + 700@6.661 + 100@6.661 | 6.5271 | 700+700+100 @6.661 | done=1 failed=no | no mismatch |

- 计划份额口径:`int(10000 / 前收 / 100) * 100`(与生成器 `_shares_planned` 同源)。
- 买入均价 = 成交金额加权(部分成交日 6.5271 = (700×6.374 + 800×6.661)/1500)。

## 4. 与 etf_daily 复核差异

| 执行日 | 预期成交价(规则) | 实际成交价 | 差异 | 复核参考(etf_daily) |
|---|---|---|---|---|
| 20261008 | 无成交(涨停不可买) | 无 | 0 | O=H=L=C=1.247,前收 1.134(+9.96%) |
| 20261027 | 昨收 4.179(O>前收且 L≤前收) | 4.179 | 0.000 | O 4.186 / L 4.123 / C 4.123 |
| 20261028 | 尾盘价 4.152(O/L 均>前收) | 4.152 | 0.000 | O 4.155 / L 4.132 / C 4.152 |
| 20261029 | 开盘价 4.145(O≤前收) | 4.145 | 0.000 | O 4.145 / C 4.111 |
| 20261104 | 首笔开盘价 6.374;尾盘 6.661 | 6.374 / 6.661 | 0.000 | O 6.374 / C 6.661 |

**诚实标注**:历史库无 14:55 分时价,尾盘兜底价用**当日收盘价**代理,不是真实 14:55 成交价;
真实盘中取价尚未演练(见 §7)。其余成交价均为当日 `etf_daily` 原值。

## 5. 每日 decision 链(关键行)

### 20261008 159100 limit_up_reject
- `place`: 风控 `unfillable_open=FAIL(涨停开盘 1.247(涨停价 1.247),买入无法成交)` → skip,未到券商。
- `confirm`: 同一风控告警,委托在途判定保持;`tail`: 已终态,无事。
- `sell`: 到期市价卖出退出 `position_insufficient`(无持仓)→ failed。
- `summary`: `done=0 failed=yes`;对账 no mismatch。

### 20261027 510300 high_open_pullback
- `place`: 限价 4.179 / 2300 份 → `filled 2300@4.179`(高开回落触及限价)。
- `confirm`: `已成交 → filled`;`tail`: 已终态;`sell`: `filled 2300@4.123`;`summary`: done=1。

### 20261028 510300 high_open_no_pullback
- `place`: 限价 4.123 / 2400 份 → `submitted`(O/L 均高于挂价)。
- `confirm`: 未触及挂单价,保持盯盘;`tail`: `decision C2 撤单 → 市价兜底 filled 2400@4.152`。
- `sell`: `filled 2400@4.152`;`summary`: done=1。

### 20261029 510300 low_open
- `place`: 限价 4.152 / 2400 份 → `filled 2400@4.145`(O≤前收,按开盘价成交)。
- `confirm`: filled;`tail`: 已终态;`sell`: `filled 2400@4.111`;`summary`: done=1。

### 20261104 510500 partial_fill
- `place`: 限价 6.38 / 1500 份 → `partial filled 700@6.374`(mock `fill_cap_shares=700`)。
- `confirm`: `部分成交 700/1500 → 等尾盘兜底`。
- `tail`: 撤余单 → `市价兜底第1笔 partial 700@6.661 剩余 800` → `第2笔 filled 100@6.661`。
- `sell`: 同场景的卖单上限导致卖出拆 3 笔 `700+700+100 @6.661`;`summary`: done=1。

## 6. 账本一致性 / 已知边界(演练暴露,未在本批修)

- **步骤表 vs 券商回报**:5 日 summary 对账均 `no mismatch`(有成交日账本 filled/tailback 且券商有成交;
  涨停日双方都无成交)。买入份额与计划份额逐日一致(0/8800、2300、2400、2400、1500)。
- **已知边界 1(买入未成交的卖出日)**:20261008 买入未成交,但卖出行(seq5)仍是 pending,
  `stage_sell` 在券商无持仓时回退按 `shares_planned` 卖出 → `position_insufficient` 拒绝并落 failed。
  演练按压缩到同日的到期日触发了这条路径;方向是「不静默」,但会产生无意义告警。建议后续按买入行终态
  加闸门(本批范围外)。
- **已知边界 2(竞价判定行残留)**:20261028 尾盘兜底成交后,seq1/seq3 已 done,seq2(09:25 竞价判定行)
  仍为 `submitted`;summary 只收口 filled/pending,不改写 submitted。不影响 summary done 与成交一致性,
  属步骤展示层收口问题。
- **场景建模效应**:`partial_fill` 的 `fill_cap_shares` 对同一 mock 场景的买单和卖单都生效,故卖出也被拆笔;
  真实券商部分成交同样需要拆笔补单,方向一致,但具体笔数不是真实历史。

## 7. 零生产写入与未验证

- 所有写文件均在 `--workdir` 下(见 §2 清单);未写 `static-site/`、未写生产 `data/`、未写 R2。
- 告警默认关闭:`EXEC_ALERTS_ENABLED` 未设置,日志里只有 `[alert][off] ... 未发送`,**零真实通知**。
- 未验证(诚实标注):①真实 14:55 分时价(本演练用收盘价代理);②真实券商委托/回报/持仓;
  ③真实盘中 09:50/14:55 抓价链路(见 `sim-trade-trigger-design-20261120.md` §9 已知限制 2)。
- 本演练不覆盖 `sim_trade.db` 账本↔券商精细对账(G13 `nextday_reconcile.py`),那需要账本侧成交;
  本报告的对账 = 执行器 `stage_summary` 的步骤表↔券商回报粗对账。

## 8. 复现段

- 生成脚本:`docs/auto-trade/scripts/exec_dryrun_5d.py`
- 数据源:`REPO/data/etf_national_team.db`(`etf_daily`,只读)、`REPO/data/trade_dates.txt`。
- 本次运行:2026-12-03,工作目录 `/tmp/sim-dryrun-5d`,结果 `all_ok=True`,5/5 PASS。
- 修复/迭代记录:初版曾用 `--notify-dry-run` 触发 notify 子进程(仅 dry-run 不发送),为避免误解已改为
  告警默认关闭(`[alert][off]`),本次报告数字为改后重跑结果。