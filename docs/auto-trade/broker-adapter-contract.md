# 券商适配层契约(G5/G6/G7)

> 落地日期:2026-12-03(模拟交易批 2)
> 范围:只立契约 + Mock 客户端 + 执行器开关校验;**不接真实券商、不改生产链路、不发任何外网请求**。
> 依据:调研 `simtrade-gap-20261203` §3 B 组;PRD `docs/auto-trade/next-day-buy-prd-20260910.md` §4.5/§6.6/§6.8。
> 代码:`scripts/broker/{base,easytrader_client,mock_client}.py`;测试:`scripts/tests/test_broker_contract.py`。

## 0. 一句话

执行器只依赖 `scripts/broker/base.py` 的 `BrokerClient` 抽象;今天接 `MockBroker` 做确定性干跑,
未来接 `EasyTraderClient` 只换实现,不改业务 decision 链。切 `real` 时配置不齐直接 **fail-closed exit 2**,不放半配置状态上路。

## 1. 文件与职责

| 文件 | 职责 |
|---|---|
| `scripts/broker/base.py` | `BrokerClient` 抽象、统一 dataclass、`BrokerError`、状态归一、`EXECUTOR` 配置校验/build_broker |
| `scripts/broker/easytrader_client.py` | easytrader HTTP 适配层(Token / 1s 节流 / 超时 / 有界重试);本批只用本地 stub 测试 |
| `scripts/broker/mock_client.py` | `MockBroker` 确定性撮合 + 状态持久化/reset + CLI |
| `scripts/broker/scenarios.json` | 10 个场景的行情/行为脚本 |
| `scripts/broker/__main__.py` | `EXECUTOR` 自检(`--check-executor`,零网络) |

## 2. 接口契约

所有数量 `amount` 均指 **ETF 份额**(不是金额);价格单位元。

| 方法 | HTTP 方法/端点(easytrader) | 入参 | 返回 |
|---|---|---|---|
| `prepare()` | `POST /prepare` | – | `dict`(ok/account_id) |
| `health()` | `GET /health`(免 Token) | – | `dict`(ok) |
| `balance()` | `GET /balance` | – | `Balance` |
| `positions()` | `GET /position` | – | `list[Position]` |
| `today_entrusts()` | `GET /today_entrusts` | – | `list[Entrust]` |
| `today_trades()` | `GET /today_trades` | – | `list[Fill]` |
| `buy(security, price, amount, client_order_id=None)` | `POST /buy` | security/price/amount | `OrderResult` |
| `sell(security, price, amount, client_order_id=None)` | `POST /sell` | security/price/amount | `OrderResult` |
| `market_buy(security, amount, client_order_id=None)` | `POST /market_buy` | security/amount | `OrderResult` |
| `market_sell(security, amount, client_order_id=None)` | `POST /market_sell` | security/amount | `OrderResult` |
| `cancel_entrust(entrust_no)` | `POST /cancel_entrust` | entrust_no | `OrderResult` |
| `cancel_all()` | `POST /cancel_all_entrusts` | – | `int`(撤单数) |

> 端点依据:`easytrader_deploy/easytrader_api_doc.md`(PRD §1.1 引用)。**本批开发时该 git submodule
> 未初始化**(`git submodule status` = `-2ca02a5de...`),实现按 PRD §1.1/§4.5 端点表 + HTTP 常规约定;
> 字段兼容层(`_first`/`_rows`)同时接受中英文字段名。真实接入前必须对真服务端逐接口回放一次(见 §8 清单)。

### 2.1 返回数据类

| 数据类 | 关键字段 | 说明 |
|---|---|---|
| `OrderResult` | security/side/status/amount/price/filled_amount/filled_price/broker_account/**broker_order_id**/**entrust_no**/client_status/client_order_id/message/raw | 一次下单/撤单结果 |
| `Entrust` | entrust_no/security/side/price/amount/filled_amount/status/order_time/client_status/raw | 当日委托 |
| `Fill` | **fill_id**/entrust_no/security/side/price/amount/filled_at/client_status/raw | 成交回报;`fill_id` 是去重键 |
| `Position` | security/name/amount/available_amount/cost_price/current_price/market_value/raw | 持仓 |
| `Balance` | account_id/total_assets/available_cash/frozen_cash/market_value/currency/raw | 资金 |

账本未来列映射:`sim_trade_order.executor_order_id ← OrderResult.broker_order_id`;
`sim_trade_fill.executor_fill_id ← Fill.fill_id`;`client_status ← *.client_status`。

### 2.2 统一状态

`submitted / partial / filled / cancelled / rejected / unknown`。
券商中文状态经 `normalize_status()` 归一:`已报/已委托/未成交 → submitted`,`部成/部分成交 → partial`,
`已成/全部成交/成交 → filled`,`已撤 → cancelled`,`废单 → rejected`,命中不到 = `unknown`(不猜)。

### 2.3 错误

`BrokerError(code, retryable, raw)`;`retryable` 决定适配层是否重试。

| code | 含义 | retryable |
|---|---|---|
| `network_error` | 连接失败/DNS/重置 | 是 |
| `http_error` | 5xx/429(可重试)或 4xx(不可重试) | 5xx/429=是,4xx=否 |
| `auth_error` | 401/403 Token 错误 | 否 |
| `bad_response` | 响应非 JSON | 否 |
| `invalid_request` | 本地参数非法(空代码/负数量/负价格) | 否 |
| `invalid_executor` | `EXECUTOR` 非法值 | 否 |
| `config_missing` | `EXECUTOR=real` 缺必填项 | 否 |
| `insufficient_funds` | 可用资金不足 | 否 |
| `limit_up_reject` | 涨停无法买入 | 否 |
| `position_insufficient` | 可用持仓不足 | 否 |
| `entrust_not_found` | 撤单找不到委托 | 否 |
| `cancel_rejected` | 已成交/已撤/券商拒绝撤单 | 否 |
| `scenario_mismatch` / `bad_state` | Mock 状态文件与场景不符 / 损坏(需 `--reset`) | 否 |

## 3. 超时/节流/重试(适配层)

- **超时**:单次 HTTP `timeout=10s`。
- **节流**:两次调用间隔 ≥ `min_interval=1s`(依据 easytrader api_doc「两次 GUI 操作间隔 ≥1s」)。
- **重试**:仅 `retryable=True` 错误;`max_attempts=3`;退避 `0.5 × 2^(n-1)` 秒(0.5/1.0);
  网络错误、超时、5xx、429 重试;4xx、鉴权、业务拒绝 **不重试**。
- 参数均可构造注入(测试用 `clock/sleep` 假时钟,不真 sleep)。

## 4. 幂等键与对账

- **幂等键** = `交易日 + 标的 + 计划 seq`(例 `20260907-159023-1`),通过 `client_order_id` 传入。
  Mock 对同一键重复下单返回**同一委托号、不重复成交**;`EasyTraderClient` 四个下单方法已透传
  `X-Client-Order-Id` 请求头(真实服务端是否识别需按 §7.3 回放确认)。
- **对账字段**:`entrust_no`(券商委托号)、`broker_order_id`、`fill_id`、`client_status`、`broker_account`、
  成交价/数量、委托价/数量。
- **重复回报**:`today_trades` 同一 `fill_id` 重复推送时,调用方用 `dedupe_fills()` 收敛(保留首条)。
- **乱序回报**:成交先于委托状态更新到达时,按 `entrust_no` 关联委托与成交,不能依赖列表顺序。

## 5. MockBroker(G6)

输入 = `scenarios.json` 的行情(OHLC + `tail_price`)+ 场景行为;状态文件默认
`data/mock_broker_state.json`(`MOCK_BROKER_STATE` / `REPO` 可覆盖),原子写(tmp + `os.replace`)。

撮合规则(简化但确定):
1. 限价买:`O <= 限价` → 按 O 成交(decision A);否则 `L <= 限价` → 按限价成交(decision B);
   否则 `submitted`,等 `market_buy` 按 14:55 价兜底(decision C)。
2. 市价买卖:按 `tail_price` 成交。
3. 涨停(`limit_up_price`/`buy_rejected`)拒买;委托金额 > 可用资金拒单;`fill_cap_shares` 模拟部分成交。
4. 卖出检查可用持仓;`cancel_entrust` 仅允许 `submitted/partial`。
5. `--reset` 回到初始 10 万,清空持仓/委托/成交。

CLI:

```bash
python3 scripts/broker/mock_client.py --scenario low_open --date 20260907
python3 scripts/broker/mock_client.py --scenario low_open --reset --action status
python3 scripts/broker/mock_client.py --action status
```

### 5.1 10 场景矩阵

| # | 场景 | 断言(测试) |
|---|---|---|
| ① | `low_open` | O=1.1250 ≤ 昨收 1.1260 → `filled@1.1250`,8800 份 |
| ② | `high_open_pullback` | PRD §6.8 真值 昨收 1.1230 / O 1.1250 / L 1.1160 → `filled@1.1230`,8900 份 |
| ③ | `high_open_no_pullback` | L 1.1240 > 1.1230 → `submitted`;`market_buy` 按 1.1260 成交 |
| ④ | `limit_up_reject` | 涨停买入 → `BrokerError(limit_up_reject, retryable=False)` |
| ⑤ | `partial_fill` | 8900 份仅成交 3000 → `partial` |
| ⑥ | `insufficient_funds` | 20 万份 × 1.123 > 10 万 → `insufficient_funds` |
| ⑦ | `api_5xx_retry` | 本地 stub 500,500,200 → 3 次尝试后成功(适配层) |
| ⑧ | `cancel_success_failure` | 未成交可撤;重复撤 `cancel_rejected`;未知委托 `entrust_not_found` |
| ⑨ | `duplicate_reports` | 同 `fill_id` 回报两次 → `dedupe_fills` 收敛为 1 |
| ⑩ | `out_of_order_reports` | 成交先到、委托仍 `submitted` → 按 `entrust_no` 关联 |

> **PRD 数字对照(必须知道的口径差)**:PRD §6.8 的 2026-09-07 真实行情是 **高开回落**
> (昨收 1.1230 / O 1.1250 / L 1.1160),限价单成交在 **1.1230**,不是 1.1250。调研任务书里
> 「`low_open --date 20260907` 返回 fill@1.1250」是**构造低开**(把昨收调成 1.1260,开盘保持 1.1250)
> 才能做到;两者都实现并各自断言,不混口径。

## 6. 执行器开关(G7)

| `EXECUTOR` | 行为 |
|---|---|
| `sim`(缺省) | `MockBroker`,确定性撮合 |
| `dryrun` | `MockBroker`;执行器侧负责零写入(本批只落校验,不接执行器逻辑) |
| `real` | `EasyTraderClient`;**必填配置缺失 → exit 2 + 缺项提示** |

`real` 必填环境变量:

- `EXECUTOR_BROKER_URL`(如 `http://<交易机>:1430`)
- `EXECUTOR_BROKER_TOKEN`
- `EXECUTOR_BROKER_ACCOUNT`

自检(不联网):

```bash
EXECUTOR=sim    python3 -m scripts.broker --check-executor   # exit 0
EXECUTOR=dryrun python3 -m scripts.broker --check-executor   # exit 0
EXECUTOR=real   python3 -m scripts.broker --check-executor   # 缺配置 exit 2,列出缺项
```

代码入口:`resolve_executor()` / `load_executor_settings()` / `build_broker()`(`scripts/broker/base.py`)。
`build_broker(real)` 只构造客户端,**首次调用方法才发请求**;自检命令永远不构造客户端。

## 7. 从 sim 切 real 的 checklist

> 目标:换实现不改执行器。以下每项都要有证据,缺一项不上线。

1. **报备与账户**:确认券商侧已报备程序化交易;`EXECUTOR_BROKER_ACCOUNT` 对应已登录账户;
   同花顺 `xiadan.exe` 已手动登录,服务端看门狗正常。
2. **连通性**:交易机 1430 端口可达;`/health` 免鉴权返回 ok;Token 正确。
3. **接口回放**:对真服务端逐个执行 §2 表 12 个接口,记录真实请求/响应样本,更新
   `easytrader_client.py` 字段兼容层;有差异先补测试再上线(禁"上线后看看")。
4. **限流**:保持 ≥1s 节流;确认查询类接口触发验证码的兜底(EasyOCR)可用;单工作线程串行。
5. **幂等**:`client_order_id` 已透传(`X-Client-Order-Id`);回放确认真实服务端是否识别。
   若不识别,执行器必须在本地按「日期+标的+seq」查重,不能重复下单。
6. **日志留存(5 年)**:每次下单/撤单/查询的请求摘要、响应原文、`entrust_no/fill_id/client_status`
   落库/落 JSONL;敏感字段(Token/账号密码)脱敏。
7. **对账**:每日收盘用 `today_entrusts/today_trades` 与本地账本逐笔核对委托号/成交号/价格/数量;
   差异必须进告警,不能静默。
8. **灰度与回滚**:先 100 股最小单;`AUTO_EXEC_ON=false` 可一键退回「只生成计划不执行」;
   `--cancel-all` 可用;回滚步骤写进值班手册。
9. **风控前置**:执行器必须先过 `scripts/exec_risk.py`(批 3),本层不代替风控。
10. **时点**:真实下单只在约定时点(09:15-09:25 / 14:55 / 到期卖出)执行,守 §14 生产时点。

## 8. 测试与证据

```bash
python3 -m py_compile scripts/broker/*.py
python3 -c "from scripts.broker.base import BrokerClient"
python3 -m pytest -q scripts/tests/test_broker_contract.py
```

测试约束:
- 同一套 contract 断言对 `MockBroker` 与 `EasyTraderClient` 各跑一遍(参数化 fixture);
- easytrader 适配器只连 **127.0.0.1 临时端口本地 stub**,零外网请求;
- 场景矩阵 10 条 + 4xx 不重试 + 幂等 + 持久化/reset + 开关 fail-closed + CLI 直跑;
- 新增测试走 CI ⑧ 全量 pytest;若后续加机检脚本,按项目惯例登记 `docs/ops/machine-check-registry.md`。

## 9. 诚实边界(本批未覆盖)

1. **easytrader 真实响应字段未实测**:子模块未初始化,字段名靠 PRD + 兼容层假设;
   §7.3 的真实回放是必做前置。
2. **Mock 撮合是简化模型**:单次部分成交、无队列/排队价格优先、无手续费/过户费、无跌停卖出限制;
   只用于执行器干跑与回归,不作为收益回测口径。
3. **无并发锁**:状态文件按单进程单写假设;多执行器并发写同一状态文件会互相覆盖(未来 real 不涉及)。
4. **`dryrun` 的零写入由执行器保证**:本批只校验开关,未接执行器。
5. **未接生产**:不改 `sim_trade_trigger.py`、不写 `auto_trade_steps.json`、不部署、不 push main;
   接入是批 3(G8/G8b)的事。
6. **无用户界面**:纯后端契约与文档,不影响线上展示,§21 算法公示不触发。

## 10. 参考

- PRD:`docs/auto-trade/next-day-buy-prd-20260910.md`(§1.1 自动交易栈、§4.5 执行时序、§6.6 decision 链、§6.8 真实样例)。
- 外部栈:`easytrader_deploy/`(git submodule → `xp13465/thsautoorder`),本批未初始化、未调用。
- 差距调研:`/tmp/research-simtrade-gap-20261203.md` §3 B 组 G5/G6/G7。