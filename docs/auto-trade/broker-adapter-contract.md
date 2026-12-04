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
| `scripts/broker/real_config.py`(批 7) | 真实客户端配置:`base_url` + `token_env`(只存变量名),缺项 fail-closed |
| `scripts/broker/io_log.py`(批 7) | 结构化 broker IO 日志(脱敏/0600/append-only/trace 上下文 + mock 装饰器) |
| `scripts/check_exec_integration.py`(批 7) | 一条命令自测:默认只读;`--allow-order` 才下 100 股保护价限价单并撤单 |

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
| `cancel_entrust(entrust_no)` | `POST /cancel_entrust` | entrust_no | `OrderResult`(拒绝时 `status=rejected`) |
| `cancel_all()` | `GET /cancel_all_entrusts` | – | `int`(撤单数) |
| `switch_account(account=None)` | `GET /switch?account=<资金账号>` | account(缺省=构造时的账户) | `dict`(含 `active_account`) |

> 端点依据:`easytrader_deploy/easytrader_api_doc.md` + 服务端源码
> `easytrader_deploy/easytrader_server_auth.py`(`/cancel_all_entrusts` 只注册 GET,`:2848`;
> `/switch` 为 GET,`:2554`)。2026-12-03 返修时按主仓子模块源码核对过方法与路径;
> **字段/响应样本仍未对真服务端回放**,真实接入前必须逐接口回放一次(见 §7 清单)。
> 字段兼容层(`_first`/`_rows`)同时接受中英文字段名。

### 2.1 返回数据类

| 数据类 | 关键字段 | 说明 |
|---|---|---|
| `OrderResult` | security/side/status/amount/price/filled_amount/filled_price/broker_account/**broker_order_id**/**entrust_no**/client_status/client_order_id/**reject_reason**/message/raw | 一次下单/撤单结果;`reject_reason` 仅 `status=rejected` 时有值 |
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

### 2.3 失败语义(两类,双实现一致)

**① 券商业务拒绝 = `OrderResult(status="rejected", reject_reason=<code>)`,不抛异常。**
适用于下单/撤单被券商明确拒绝:涨停、资金不足、持仓不足、废单、撤单被拒、委托不存在等。
`reject_reason` 取值:`limit_up_reject / insufficient_funds / position_insufficient /
cancel_rejected / entrust_not_found / broker_rejected`(券商原始错误码若有则透传)。

**② 传输/协议/鉴权/本地校验/配置错误 = 抛 `BrokerError(code, retryable, raw)`。**
`retryable` 决定适配层是否重试(见 §3)。

| code | 含义 | retryable |
|---|---|---|
| `network_error` | 连接失败/DNS/重置 | 是 |
| `http_error` | 5xx/429(可重试)或 4xx/405(不可重试) | 5xx/429=是,4xx=否 |
| `auth_error` | 401/403 Token 错误 | 否 |
| `bad_response` | 响应非 JSON | 否 |
| `invalid_request` | 本地参数非法(空代码/非正数量/非正或 NaN/Infinity 价格) | 否 |
| `invalid_side` | 委托/成交的方向字段无法识别(不默认 buy/sell) | 否 |
| `missing_fill_id` | 成交回报缺 `fill_id`,无法稳定去重(不拿列表下标兜底) | 否 |
| `invalid_executor` | `EXECUTOR` 非法值 | 否 |
| `config_missing` | `EXECUTOR=real` 缺必填项 / 切账户缺账号 | 否 |
| `config_invalid`(批 7) | 配置文件非法:JSON 坏、字段类型错、把 token/密码直接写进文件(键名子串含 token/password/pwd/secret/authorization/api_key 等,`token_env` 例外)、base_url 非完整 http(s) 地址(缺主机/内嵌用户名密码)、timeout 越界 | 否 |
| `prepare_failed` | `/prepare` 报告未就绪 | 否 |
| `account_unverified` | 目标账户未核验(含切账户响应缺 `active_account`) | 否 |
| `account_mismatch` | 切账户读回账户与目标不一致 | 否 |
| `cancel_rejected` | **仅 `cancel_all` 例外**:其返回 `int` 无法承载 rejected,券商整体拒绝撤单时仍抛此错 | 否 |
| `scenario_mismatch` / `bad_state` | Mock 状态文件与场景不符 / 损坏(需 `--reset`) | 否 |

> 契约测试 `test_contract_business_rejection_is_order_result` 对 Mock 与 EasyTrader 两侧同断言覆盖。

## 3. 超时/节流/重试(适配层)

- **超时**:单次 HTTP `timeout=10s`。
- **节流**:两次调用间隔 ≥ `min_interval=1s`(依据 easytrader api_doc「两次 GUI 操作间隔 ≥1s」)。
- **重试**:仅 `retryable=True` 错误;`max_attempts=3`;退避 `0.5 × 2^(n-1)` 秒(0.5/1.0);
  网络错误、超时、5xx、429 重试;4xx、鉴权、业务拒绝 **不重试**。
- **写操作幂等策略(防重复下单)**:
  - `GET`(查询类)可自动重试;
  - 下单类 `POST` **默认不自动重试**(超时/5xx 时服务端可能已受理,盲重试 = 重复下单);
    此时抛 `BrokerError(retryable=True)`,由执行器按本地账本决策是否重发;
  - **仅当请求带 `X-Client-Order-Id`(幂等键)且端点在白名单**(`buy/sell/market_buy/market_sell`)
    时才允许有界重试;每次重试携带**同一**幂等键,stub 测试断言 3 次尝试的键一致。
- 参数均可构造注入(测试用 `clock/sleep` 假时钟,不真 sleep)。

## 4. 多账户与账户核验(fail-closed)

真实服务端支持多账户(`GET /switch?account=<资金账号>`),活跃账户与目标不一致时下单会落到**错账户**,
因此契约要求:

- `easytrader` 适配器在**配置了 `EXECUTOR_BROKER_ACCOUNT`** 时,`prepare()` 必须:
  1) `POST /prepare` 做就绪检查;2) `GET /switch?account=<目标账户>` 切账户;
  3) 读回响应里的 `active_account` 与目标比对,不一致或缺失 → 抛 `BrokerError(account_mismatch /
  account_unverified)`,**fail-closed,禁止在不确定账户上下单**。
- 未经 `prepare()`/`switch_account()` 读回核验前,所有**写操作**(下单/撤单)抛
  `BrokerError(account_unverified)`;
- **未配置账户**(`account_id=None`,仅直接构造客户端时)时:不切账户、不核验,
  `prepare()` 结果带 `account_verified=False` + `account_note` 明示;此时写操作**不做账户门禁**
  (仅限测试/干跑直构客户端的场景,调用方自负);real 模式由 `load_executor_settings` 强制要求
  `EXECUTOR_BROKER_ACCOUNT`,生产链路不会出现该形态。
- MockBroker 单账户:`switch_account()` 只接受自身账户号,其他账户抛 `account_mismatch`。

## 4.1 幂等键与对账

- **幂等键** = `交易日 + 标的 + 计划 seq`(例 `20260907-159023-1`),通过 `client_order_id` 传入。
  Mock 对同一键重复下单返回**同一委托号、不重复成交**;`EasyTraderClient` 四个下单方法已透传
  `X-Client-Order-Id` 请求头(真实服务端是否识别需按 §7 第 6 项回放确认)。
- **对账字段**:`entrust_no`(券商委托号)、`broker_order_id`、`fill_id`、`client_status`、`broker_account`、
  成交价/数量、委托价/数量。
- **重复回报**:`today_trades` 同一 `fill_id` 重复推送时,调用方用 `dedupe_fills()` 收敛(保留首条)。
  回报缺 `fill_id` 时**两侧都显式报错**(`missing_fill_id`),不用列表下标当去重键。
- **乱序回报**:成交先于委托状态更新到达时,按 `entrust_no` 关联委托与成交,不能依赖列表顺序。

## 5. MockBroker(G6)

输入 = `scenarios.json` 的行情(OHLC + `tail_price`)+ 场景行为;状态文件默认
`data/mock_broker_state.json`(`MOCK_BROKER_STATE` / `REPO` 可覆盖),原子写(tmp + `os.replace`)。

撮合规则(简化但确定):
1. 限价买:`O <= 限价` → 按 O 成交(decision A);否则 `L <= 限价` → 按限价成交(decision B);
   否则 `submitted`,等 `market_buy` 按 14:57 价兜底(decision C)。
2. 市价买卖:按 `tail_price` 成交。
3. 涨停(`limit_up_price`/`buy_rejected`)拒买;委托金额 > 可用资金拒单;持仓不足拒卖 ——
   三者都是**业务拒绝**:落一条 `status=rejected` 的委托并返回 `OrderResult(rejected, reject_reason=...)`,
   不抛异常;`fill_cap_shares` 模拟部分成交。
4. 卖出检查可用持仓;`cancel_entrust` 仅允许 `submitted/partial`,重复撤/未知委托返回
   `OrderResult(rejected, reject_reason=cancel_rejected|entrust_not_found)`。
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
| ④ | `limit_up_reject` | 涨停买入 → `OrderResult(status=rejected, reject_reason=limit_up_reject)`,委托落 `rejected` |
| ⑤ | `partial_fill` | 8900 份仅成交 3000 → `partial` |
| ⑥ | `insufficient_funds` | 20 万份 × 1.123 > 10 万 → `OrderResult(rejected, reject_reason=insufficient_funds)` |
| ⑦ | `api_5xx_retry` | 带幂等键:stub 500,500,200 → 3 次尝试后成功且同键;无键 POST → 只发 1 次 |
| ⑧ | `cancel_success_failure` | 未成交可撤;重复撤 → `OrderResult(rejected, reject_reason=cancel_rejected)`;未知委托 → `rejected(entrust_not_found)` |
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
3. **接口回放**:对真服务端逐个执行 §2 表 13 个接口(含 `GET /cancel_all_entrusts`、
   `GET /switch`),记录真实请求/响应样本,更新 `easytrader_client.py` 字段兼容层;
   有差异先补测试再上线(禁"上线后看看")。
4. **多账户**:确认服务端有多个账户时 `/switch?account=<EXECUTOR_BROKER_ACCOUNT>` 返回
   `active_account` 与目标一致;`prepare()` 已内建「切换 + 读回核验 + 失败 fail-closed」,
   回放时验证核验失败确实阻断下单(`account_unverified`),禁止只靠人工保证活跃账户。
5. **限流**:保持 ≥1s 节流;确认查询类接口触发验证码的兜底(EasyOCR)可用;单工作线程串行。
6. **幂等与重试**:`client_order_id` 已透传(`X-Client-Order-Id`);回放确认真实服务端是否识别。
   若不识别,执行器必须在本地按「日期+标的+seq」查重,不能重复下单;且**下单 POST 不得在
   无幂等键时自动重试**(本层默认单发,超时/5xx 抛 retryable 错误交给执行器决策)。
7. **日志留存(5 年)**:每次下单/撤单/查询的请求摘要、响应原文、`entrust_no/fill_id/client_status`
   落库/落 JSONL;敏感字段(Token/账号密码)脱敏。
8. **对账**:每日收盘用 `today_entrusts/today_trades` 与本地账本逐笔核对委托号/成交号/价格/数量;
   差异必须进告警,不能静默。
9. **灰度与回滚**:先 100 股最小单;`AUTO_EXEC_ON=false` 可一键退回「只生成计划不执行」;
   `--cancel-all`(GET)可用;回滚步骤写进值班手册。
10. **风控前置**:执行器必须先过 `scripts/exec_risk.py`(批 3),本层不代替风控。
11. **时点**:真实下单只在约定时点(09:15-09:25 / 14:57 / 到期卖出)执行,守 §14 生产时点。

## 8. 测试与证据

```bash
python3 -m py_compile scripts/broker/*.py
python3 -c "from scripts.broker.base import BrokerClient"
python3 -m pytest -q scripts/tests/test_broker_contract.py
python3 -m pytest -q scripts/tests/test_realprobe_batch7_20261203.py   # 批 7:配置/IO 日志/自测脚本
```

测试约束:
- 同一套 contract 断言对 `MockBroker` 与 `EasyTraderClient` 各跑一遍(参数化 fixture);
- easytrader 适配器只连 **127.0.0.1 临时端口本地 stub**,零外网请求;
- 场景矩阵 10 条 + 4xx 不重试 + 无幂等键 POST 只发 1 次 + 幂等键重试同键 + 多账户切换/核验 fail-closed
  + stub `(method, path)` 方法表(方法不符 405)+ 持久化/reset + 开关 fail-closed + CLI 直跑;
- 新增测试走 CI ⑧ 全量 pytest;若后续加机检脚本,按项目惯例登记 `docs/ops/machine-check-registry.md`。

## 9. 诚实边界(本批未覆盖)

1. **easytrader 真实响应字段未实测**:端点路径/HTTP 方法已按主仓子模块服务端源码核对,
   但响应字段名/状态值/下单返回结构仍靠 PRD + 兼容层假设;§7 第 3 项的真实回放是必做前置。
2. **Mock 撮合是简化模型**:单次部分成交、无队列/排队价格优先、无手续费/过户费、无跌停卖出限制;
   只用于执行器干跑与回归,不作为收益回测口径。
3. **无并发锁**:状态文件按单进程单写假设;多执行器并发写同一状态文件会互相覆盖(未来 real 不涉及)。
4. **`dryrun` 的零写入由执行器保证**:本批只校验开关,未接执行器。
5. **未接生产**:不改 `sim_trade_trigger.py`、不写 `auto_trade_steps.json`、不部署、不 push main;
   接入是批 3(G8/G8b)的事。
6. **无用户界面**:纯后端契约与文档,不影响线上展示,§21 算法公示不触发。
7. **多账户核验依赖服务端 `/switch` 读回字段**:若真实响应无 `active_account`,客户端按
   fail-closed 报 `account_unverified`(宁可停,不在不确定账户下单);需回放确认字段名。

## 10. 参考

- PRD:`docs/auto-trade/next-day-buy-prd-20260910.md`(§1.1 自动交易栈、§4.5 执行时序、§6.6 decision 链、§6.8 真实样例)。
- 外部栈:`easytrader_deploy/`(git submodule → `xp13465/thsautoorder`),本批未初始化、未调用;
  2026-12-03 返修时按主仓子模块的服务端源码(`easytrader_server_auth.py:2848/2554`)与
  `easytrader_api_doc.md`(§4.5 `/switch`、§4.8.2 `/cancel_all_entrusts`)核对方法与路径。
- 差距调研:`/tmp/research-simtrade-gap-20261203.md` §3 B 组 G5/G6/G7。

## 11. 批 7 增量:只填地址就能自测 + 每次调用留痕

> 2026-12-03(批 7)。本批**不接真实券商、不发真实请求**,全部用本地桩验证;产出的是
> 「用户给地址 + token 环境变量,一条命令跑完整自测」的通道。

- **配置**(`scripts/broker/real_config.py`):`data/exec_real_config.json`(私密,gitignore)
  只存 `base_url` / `token_env`(环境变量名)/ `account_id` / `filing_no` / `strategy_id` /
  `timeout_sec`;token 只从 `token_env` 指定的环境变量读,文件里出现 token 类字段
  (**键名子串**含 token/password/passwd/pwd/secret/authorization/api_key,如 `my_token`/`apiKey`;
  `token_env` 是变量名例外放行)直接 `config_invalid`。`base_url` 必须完整 `http(s)://主机[:端口]`,
  且不许内嵌用户名/密码。环境变量(旧方式)仍然优先且完整可用;缺项 `EXECUTOR=real` fail-closed。
  **文件权限必须 0600**(批 7b):读到 group/other 任一位(`mode & 0o077`)即 `config_invalid`
  fail-closed,错误只报权限数字 + `chmod 600` 修复命令,不回显文件内容。
- **IO 日志**(`scripts/broker/io_log.py`):`data/logs/exec_broker_io_YYYYMM.jsonl`,
  0600、append-only、每次调用一行;字段 `ts/trace_id/correlation_id/action/request/response/
  latency_ms/result/error_kind`;覆盖全部 13 个契约方法(mock 路径同字段,便于演练);
  请求/响应统一脱敏(token 类 → `***REDACTED***`,资金账号只留后 4 位)并截断。
  `trace_id` 由 `broker_trace()` 上下文建立(或客户端自动生成一次),`correlation_id` =
  `client_order_id` / `entrust_no`,与账本、对账按同一键对齐。
  **本地校验也留痕**(批 7b):easytrader 的方法级兜底在「未发生任何 HTTP 尝试」时
  (`call_count` 未变化)补一条 `result=error` 的脱敏 IO 行(参数非法 / 账户未核验 / 前置解析),
  HTTP 层错误仍由 `_request` 逐次记录,不重复写。
- **trace 全链**(批 7b):执行器下单用 `broker_trace(trace_id, correlation_id=client_order_id)`
  包住客户端调用;`trace_id` 同时落 `sim_trade_trigger.trace_id`(历史 NULL=legacy),按
  trace 可一次串出 决策 → 触发 → 券商 IO → 委托(order)→ 成交(fill)→ 对账(reconcile)。
  规则见 `docs/auto-trade/sim-trade-trigger-log-design-20261130.md` §4.1.1。
- **报备/超时**(批 7b):`filing_no`/`strategy_id` 真正参与 `EXECUTOR=real` 启动校验
  (`exec_compliance.load_filing`:环境变量优先,未填/占位时回落到配置文件,与 readiness 同源);
  `timeout_sec` 已接到三处执行器客户端构造(`nextday_exec` / `sim_trade_trigger` / `nextday_reconcile`)。
- **自测**(`scripts/check_exec_integration.py`):默认只读 7 步(`health → prepare → account
  → balance → positions → today_entrusts → today_trades`),逐项 PASS/FAIL + 耗时 + 脱敏摘要;
  `--allow-order` 才追加「保护价限价买 100 股 → 查委托 → 撤单 → 查撤单」,幂等键透传、
  单发不重试、绝不市价/绝不卖;`--allow-order` 强制必须知道资金账号(不知道账户不下单)。
  失败列出已产生/已撤销委托并 exit 2。
- **操作手册**:`docs/auto-trade/real-client-connect-test.md`(步骤、失败处置、回滚、能覆盖/不能覆盖)。
- **测试**:`scripts/tests/test_realprobe_batch7_20261203.py`(本地 127.0.0.1 桩,零外网)。
- **诚实边界**:真实响应字段/撮合/拒单语义仍需接入当天回放;对账阶段的券商批量查询
  (`today_entrusts/today_trades`)不按单笔 trace 标注(一次调用服务全部委托),按 trace 串联
  的是下单链路 + reconcile 触发器行;`nextday_exec` 自己的 steps 文档未接入账本 trace 列
  (两套执行器各自记账,同库不同表)。