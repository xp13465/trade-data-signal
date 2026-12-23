# nextday-exec 链 MockBroker 假价风控误拒根治(2026-12-23)

## 一、事故与根因(实测依据)

2026-12-23 09:15 云上 nextday-exec place 链对 159059(电力ETF)风控拒单:

> `unfillable_open=FAIL(涨停开盘 1.125(涨停价 1.084),买入无法成交)` → seq1 skipped

实测真相:159059 真实行情(腾讯 17:37 复核)= 昨收 0.985 / 今开 0.989 / 最高 0.990,完全不涨停。
1.125 不是市场价,是 **MockBroker 演示场景固定样例价**:

- `scripts/nextday_exec.py` 旧版 `--scenario` **default="low_open"**;
- `scripts/broker/scenarios.json` low_open 场景 `open=1.125`;
- 生产 systemd unit(trade-nextday-exec@.service)只传 `--stage %i` 不传 --scenario →
  一直静默走演示场景假价做风控;
- 涨停价 1.084 = round(0.985×1.1, 3)(`exec_risk.check_price_limit` 既有口径,本身正确;
  错的是喂给它的开盘价);
- 该链全历史 49 次 seq1 均 pending 未触发,12-23 首次触发即用假价误拒;凡 prev_close<1.023
  的标的该链全部误判涨停拒单。

主仿真链(sim_trade_trigger / buy_fill)用 etf_db 真实 bar + price_overrides,不受影响,未动。

## 二、修法(与 L65 执行语义契约同精神:动作时点真实可成交价,缺价 fail-closed 不编价)

| 文件 | 改动 |
|---|---|
| `scripts/broker/mock_client.py` | ①库默认 `scenario=None`=生产真实行情模式(演示场景仅显式传入可达);②新增 `quote_map`(按标的真实行情锚,调用方注入,不落状态文件)+ `_realtime_price`/`_valuation_price`/`_require_market_data` 三 helper;③`_limit_fill_price`/`_market` 生产分支:按动作时点真实价撮合(买:真实价≤限价按真实价成交,否则 submitted;缺行情抛 `market_data_missing` 拒编价),保留 insufficient_funds/position_insufficient 业务拒绝;④`balance`/`positions` 按标的真实现价估值;⑤`_load_state` 兼容旧状态文件的演示标签(scenario_name None 不校验,防升级当日 place 全 fail);⑥演示专属逻辑(`_buy_reject_reason` 伪造涨停拒单/`today_entrusts·today_trades` report_order·duplicate_reports/`_cap_fill` fill_cap_shares)全部加 scenario 守卫,生产不可达 |
| `scripts/nextday_exec.py` | ①`--scenario` default None(生产不再落演示场景);②新增 `fetch_realtime_quotes`(腾讯主源 [3]最新价/[4]昨收/[5]今开/[30]时间戳当日锚/[33]高/[34]低 + 新浪备源 [1]/[2]/[3]/[4]/[5]/[30],任一源日期锚不成立该源拒用 fail-closed)+ `_quote_codes`(plan 条目+当日 buy 行+到期 sell 行)+ `attach_real_quotes`;③`run()` 写模式且生产模式(未传 scenario/scenario-file/prices-json)时实抓注入 broker.quote_map,拉取失败逐标的 warn 如实透出;④`prices_for` 分层:quote_map(真实)→演示场景(仅显式)→prices-json(测试);⑤place/confirm/tail/sell 四 stage 风控昨收一律「真实 quote 昨收优先,回退 plan prev_close(etf_db 真实)」,分歧>0.5% 打 warn;unfillable_open 传 open or current |
| `scripts/nextday_reconcile.py` | `:140` 构造去掉 `or "low_open"` 回退、`:716` `--scenario` default None——对账与执行器同口径,不再落演示场景价(只读状态文件对账,行为等价) |
| `scripts/tests/test_nextday_exec_realprice_20261223.py` | 新增 13 用例(见下) |

**未动(举一反三核实为安全)**:`sim_trade_trigger.py:860/:2232`(主仿真链显式传场景串,market_buy 只在 engine filled 后调用 + `_apply_price_overrides` 先应用,假价不可达成交价;库默认变更不影响显式传参)、`check_exec_ready.py:251`(显式传 scenario)、`exec_replay_hist.py`/`exec_dryrun_5d.py`(显式场景回放工具)、`mock_client.py:828` CLI(显式演练入口)、全部既有测试(构造均显式传 scenario,兼容)。

## 三、复现 → 修复 → 复验(证据链)

**复现夹具**:`/tmp/repro-nextdayexec/make_fixture.py`(159059 真实 12-23 数据:auto_exec.json enabled / steps seq1 buy pending order_price=0.985 shares=10100 / plan prev_close=0.985 / trade_dates)。

- **修前(复现)**:同命令不传 --scenario → `unfillable_open=FAIL(涨停开盘 1.125(涨停价 1.084),买入无法成交)` + seq1 skipped,与生产 09:15 告警逐字一致。
- **修后(复验,2026-12-23 17:5x 实网)**:同命令不传 --scenario →
  `[decision] 实时行情注入: ['159059'] quote_map=1 标的` → 风控 7 项全 PASS →
  `[decision] order: buy 159059 limit=0.985 qty=10100` →
  `[decision] result: filled filled=10100@0.981`(按真实可成交价 0.981 成交,非假价 1.125)。
- **复验中发现的同类漏网(已修)**:第一轮复验限价挂单报 `'NoneType' object has no attribute 'get'` →
  `mock_client._cap_fill` :490 `self.scenario.get("fill_cap_shares")` 生产 None 崩 → 加 scenario None
  提前 return(生产无演示 cap,足额成交);同类面全扫 `self.scenario.` 8 处::363/:400/:460 已有守卫、
  :493 本条已修、:641/:792 演示分支在生产分支 return 之后不可达。

## 四、自测(逐项)

| 项 | 结果 |
|---|---|
| `py_compile` 三文件(nextday_exec/nextday_reconcile/mock_client) | PASS |
| 新增 `test_nextday_exec_realprice_20261223.py` 13 用例(涨停边界真拒/未涨停不误拒/缺行情 honest skip 不编价/真实昨收优先+分歧告警/形状守卫 parser default None+库默认 None+prices_for 分层/演示模式回归不变/限价撮合真实价/缺价 market_data_missing/业务拒绝保留/旧状态标签兼容) | 13 passed |
| 判别力实测:临时把 `--scenario` default 改回 "low_open" → 4 failed(守卫真盯着生产行为);还原 → 全绿 | PASS |
| 受影响面既有测试(nextday_exec / batch3b / reconcile / broker_contract / exec_compliance / dryrun_zero_write / sim_trade_executor / simtrigger_dryrun) | 218 passed |
| 全量 `pytest -q scripts/tests/`(L52) | 见 commit message 原样末行 |
| 时敏(L51) | 全部用例显式注入日期(20261223),不取 today,隔天仍绿 |

## 五、§23.2 修 bug 三铁律自查

- **同类错误面清单**:`self.scenario.` 无守卫调用 8 处逐个核(:363/:400/:460/:493/:641/:792 + :622/:760 生产分支);`scenario.*` 默认值回退三处(nextday_exec:1473 / nextday_reconcile:140+:716 / sim_trade_trigger:860);`MockBroker(` 全仓构造点 6 类(生产执行器/对账器/主链/就绪检查/回放工具/CLI)逐一核处置。→ 根因修(库默认+执行器默认同批),非逐文件补丁。
- **自测覆盖**:编译/新增 13 用例/判别力/受影响面 218/全量(见上表)。
- **排查同类**:同模式「库默认落演示数据」全仓 grep `default="low_open"`/`or "low_open"` 清零(sim_trade_trigger 显式链除外,见 §二未动清单)。

## 六、§23.3 举一反三自查

同数据源(broker/scenarios.json + MockBroker 默认场景)消费方全清单与处置见 §二「未动」段;
同组件(MockBroker)其余调用方 6 类逐一核;相关展示位:trade_sim.html 明日计划页消费 steps 状态
(status/remark),本次只改「状态为什么被标」(假价误拒 → 真实行情),不改展示格式,无前端改动需求。

## 七、边界维度清单(七轴,供 reviewer §10.8 独立复核对账)

| 维度 | 测/不测 | 理由(证据) |
|---|---|---|
| 真实昨收×涨停边界(恰好涨停/未涨停/一字板) | 测 | 新增 3 用例(1.084 拒 / 0.989 过 / open None 不误判) |
| 缺行情 fail-closed(双源失败) | 测 | 新增 honest skip 用例(market_data_missing 落 remark/events,不编价) |
| 生产/演示模式互不污染 | 测 | 形状守卫 3 用例 + 演示模式回归用例(scenarios.json 样例价保留) |
| 主仿真链(sim_trade_trigger)回归 | 测(既有面) | 218 passed 含 simexecutor/simtrigger_dryrun;显式传参路径代码确定性 |
| 昨收分歧(plan vs 真实)>0.5% 告警 | 测 | diverged 用例(1.000 vs 0.985) |
| 旧状态文件兼容(演示时代标签) | 测 | backward_compat 用例(升级当日 place 不全 fail) |
| 新浪备源路径 | 不测(单测层) | 字段布局 12-23 实测锚定;网络失败路径由 errors dict 结构覆盖 + 腾讯主源实测(复验实网拉到 159059);备源完整链路属数据源可靠性压测范畴(memory source-reliability),不阻塞本次 |
| real 券商路径(EasyTraderClient) | 不测 | 本次零改动(build_broker real 分支未触碰);既有 fail-closed 测试在 218 内 |
| 非交易日/日期锚不成立 | 部分测 | fetch 单源拒用逻辑按代码路径确定性(锚不成立 → quote=None → 走备源/失败);时敏面由显式日期注入覆盖 |

## 八、部署注意(交主控 merge 后)

云上 `trade-nextday-exec@.service` **无需改 unit**(unit 本来只传 --stage,修复正是落在
「不传 --scenario 即真实行情模式」)。升级后首个 place 需出网拉腾讯/新浪行情(云上已有同源
采集,网络路径已验证);拉取失败逐标的 warn + broker fail-closed,不会再静默落假价。

## 九、相关 commit

- 分支:`feat/nextday-exec-realprice-20261223`(base 6b6303f37)
- 同族参照:L65(执行语义契约)、`docs/auto-trade/execution-semantics-contract.md`
