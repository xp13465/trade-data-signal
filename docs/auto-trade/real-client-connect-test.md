# 真实客户端接入当天:一条命令自测(操作手册)

> 建立:2026-12-03(模拟交易批 7)。适用场景:用户第一次拿到「交易机地址 + token」,要在不写代码、
> 不改配置的前提下确认「服务通、账户对、能读能撤」。
> 本批**没有**接过任何真实券商,所有验证都在 127.0.0.1 本地桩(stub)上完成;真实撮合/拒单语义
> 必须接入当天用本文的自测逐项过(诚实边界见 §6)。

---

## 0. 一分钟版

```bash
# ① token 只放环境变量(不要写进任何文件)
export EXEC_BROKER_TOKEN='<token>'

# ② 只读自测(默认):连通 / 就绪 / 账户 / 资金 / 持仓 / 当日委托 / 当日成交
python3 scripts/check_exec_integration.py \
  --base-url http://<交易机地址>:1430 \
  --token-env EXEC_BROKER_TOKEN

# ③ 全部 PASS 后,再做小单自测:100 股保护价限价买 → 查委托 → 撤单 → 查撤单
python3 scripts/check_exec_integration.py \
  --base-url http://<交易机地址>:1430 \
  --token-env EXEC_BROKER_TOKEN \
  --account <资金账号> --symbol <代码,如 159023> --allow-order
```

退出码:`0` = 全过;`2` = 有失败项或配置缺失(**不要**在 exit 2 的情况下切 `EXECUTOR=real`)。

---

## 1. 前置:只准备两样东西

1. **客户端地址**:如 `http://<交易机内网地址>:1430`(easytrader 服务端)。
2. **token 所在的环境变量**:例如 `EXEC_BROKER_TOKEN`;值只在 shell 里 export,不落文件。

可选:资金账号(多账户时必须给,否则可能读到别的账户)。没有账号时只读自测会跳过切账户核验,
真实下单路径(`EXECUTOR=real`)仍强制要求账号。

### 1.1 可选:配置文件(只存地址和「变量名」)

`data/exec_real_config.json` 已被 gitignore(私密,不进仓库),内容形如:

```json
{
  "base_url": "http://<交易机地址>:1430",
  "token_env": "EXEC_BROKER_TOKEN",
  "account_id": "<资金账号>",
  "filing_no": "<报备号>",
  "strategy_id": "<策略ID>",
  "timeout_sec": 10
}
```

规则(代码强校验,`scripts/broker/real_config.py`):

- **只允许存 `token_env`(变量名)**,文件里出现**键名含** `token` / `password` / `passwd` /
  `pwd` / `secret` / `authorization` / `api_key`(含 `my_token`、`apiKey` 等别名)的字段直接
  `config_invalid` 拒绝(不静默忽略);
- 环境变量优先于文件;`EXEC_REAL_CONFIG` 可指定文件路径;
- **文件权限必须是 0600**(例:`chmod 600 data/exec_real_config.json`):group/other 任一位
  可读/可写都会 `config_invalid` fail-closed(文件含账号/报备信息);错误消息只报实际权限与
  修复命令,不回显内容;
- 配置项缺任一项时 `EXECUTOR=real` 直接 fail-closed(exit 2),不会「半配置上路」;
- `filing_no` / `strategy_id` 也会参与 `EXECUTOR=real` 启动校验(`exec_compliance` 与 readiness
  同源):环境变量没填时用配置文件里的值,两边都没有 → `filing_missing` exit 2。

---

## 2. 只读自测(默认)

命令见 §0 ②。逐项输出 `PASS/FAIL + 耗时 + 脱敏摘要`:

| 步骤 | 调用的接口 | 看什么 |
|---|---|---|
| `health` | `GET /health`(免 token) | 服务活着吗;token 错也能先看到这一步 |
| `prepare` | `POST /prepare`(配置了账号会再 `GET /switch`) | 登录态就绪;切账户读回核验一致 |
| `account` | `GET /switch?account=...` | 目标账号读回一致(账号只显示后 4 位) |
| `balance` | `GET /balance` | 可用资金/总资产 |
| `positions` | `GET /position` | 持仓数量与代码 |
| `today_entrusts` | `GET /today_entrusts` | 当日委托及状态分布 |
| `today_trades` | `GET /today_trades` | 当日成交笔数 |

失败时:`FAIL` 行给错误码(`auth_error` / `network_error` / `account_mismatch` …)+ 明细,exit 2。

---

## 3. 小单自测(`--allow-order`,必须显式)

安全约束是代码写死的,不提供关闭开关:

- **只买、只限价**:调用 `POST /buy`;保护价 = 现价 ×(1 - 6%)(可用 `--protection-pct` 调,
  但必须落在 1%~20%),也可以用 `--price` 显式给,**必须低于现价**,否则拒绝下单;
  **若标的没有持仓、读不到现价**,`--price` 必须再加 `--confirm-unpriced-price`
  声明已人工核对低于市价,否则拒绝下单(不再默默放行);
- **数量 100 股**(整百,可 `--qty` 改但不超过 1000);
- **必须知道账户**:`--allow-order` 要求 `--account`(或 `EXECUTOR_BROKER_ACCOUNT` /
  配置 `account_id`),不知道落在哪个账户就不下单(多账户写错账户 = 事故);只读模式可不给账户;
- **绝不市价**:脚本不调用 `market_buy` / `market_sell`,也不卖出;
- **单次发送不重试**(`max_attempts=1`),脚本自身没有重试循环;
- **幂等键**:默认按「日期+代码+份额」生成(如 `EXECCHK-20261203-159023-100`),随请求头
  `X-Client-Order-Id` 发出;同一天重跑若查到同键委托还在册 → **不重发**,直接撤;
  若同键委托已是终态(已撤/废单/已成交)→ 拒绝重复下单并提示换 `--client-order-id`;
- **下单前打印风险确认**(价格/数量/幂等键),`--json` 模式下打到 stderr。

步骤:保护价 → 幂等预检 → 限价买 100 股 → 查当日委托确认在册 → 撤单 → 查撤单确认。

失败时报告会列出**已产生的委托**和**已撤销的委托**,exit 2;**撤单失败不会吞**,需要人工
按 §5 处理。

---

## 4. 日志:每次调用都留痕

每次 BrokerClient 调用(mock 与真实两条路径)都会追加一行 JSONL:

```
<数据根>/data/logs/exec_broker_io_YYYYMM.jsonl      # 0600,append-only
```

字段:`ts / trace_id / correlation_id / action / request / response / latency_ms /
result / error_kind`(失败多一个 `error`)。action 覆盖全部 13 个契约方法
(`prepare / switch_account / health / balance / positions / today_entrusts / today_trades /
buy / sell / market_buy / market_sell / cancel_entrust / cancel_all`)。

怎么把一条业务链串起来:

| 环节 | 用什么对齐 |
|---|---|
| 自测脚本整轮 | 报告里的 `trace_id`(日志同值) |
| 执行器下单 → 券商回报 | `correlation_id` = `client_order_id`(账本 `sim_trade_order` 无独立列,值在 `request_payload` JSON 里同值) |
| 撤单/对账 | `correlation_id` = `entrust_no`(对账 `nextday_reconcile` 用的也是它) |
| 成交流水 | 日志 `response` 里的 `entrust_no` / 成交回报 `fill_id` |

留存:月度文件随 `scripts/archive_sim_trade_logs.py` 一起打包到私有 R2(5 年留存),
月份连续性由 `check_sim_trade_retention.py` 覆盖(缺月/停写即 FAIL),不会成为「只在本地」的盲区。
脱敏:token/password/secret/cookie/authorization 等键一律 `***REDACTED***`;即使服务端把 token
原样回显在自由文本里,**日志写盘前与报告输出前**都会按字面量替换掉;资金账号只留后 4 位;
长响应截断(单串 1000 字符、列表 20 条)。**测试断言:日志与报告(含服务端业务拒单消息)均无 token 明文**。

**trace_id 覆盖范围(批 7b 起)**:自测脚本整轮、执行器下单链路与账本对账共用同一 `trace_id`
——`sim_trade_trigger.trace_id`(signal 定格/买入/卖出/settle 复核/reconcile 行)+ broker IO 日志
（执行器下单时用 `broker_trace` 绑定）。按一个 trace 可一次查 决策(decision_json)→ 触发 →
券商 IO → 委托(order)→ 成交(fill)→ 对账(reconcile)。历史触发器行 `trace_id=NULL` 表示
「早于本功能上线」,不补造;日常排障仍可用 `client_order_id`(账本 `request_payload` / 委托)与
`entrust_no`(委托 / 撤单 / 对账)按单号对齐。

```bash
# 按 trace 一次串出全链(示例)
sqlite3 data/sim_trade.db "SELECT stage,action,status,trace_id FROM sim_trade_trigger
  WHERE trace_id='tr-20261203-510300-buy-1a2b3c4d5e' ORDER BY rowid"
grep '"trace_id": "tr-20261203-510300-buy-1a2b3c4d5e"' data/logs/exec_broker_io_$(date +%Y%m).jsonl
```

查看最近一次:

```bash
tail -n 20 data/logs/exec_broker_io_$(date +%Y%m).jsonl
grep '"trace_id": "tr-..."' data/logs/exec_broker_io_$(date +%Y%m).jsonl
```

---

## 5. 失败怎么办 / 怎么回滚

| 现象 | 先查什么 | 处理 |
|---|---|---|
| `config_missing` | 环境变量 `token_env` 是否 export、base_url 是否给 | 补齐后重跑;不要改代码 |
| `auth_error`(401/403) | token 是否过期/带空格;trader 服务端 token 配置 | 换正确 token;不要反复重试 |
| `network_error` / 超时 | 交易机端口可达?防火墙? | 先 `GET /health` 单独确认;超时即失败,不自动重试 |
| `account_mismatch` / `account_unverified` | `--account` 与客户端实际登录账号 | 核对账号;不要绕过核验下单 |
| 券商拒单(`rejected`) | 资金不足/涨跌停/价格越界 | 报告里有 `reject_reason`;不要加大数量硬试 |
| 撤单失败 | 是否已成交;委托号是否对 | 报告列出委托号,**先人工到客户端一键全撤**,再排查 |
| `log` 里 `result=error` | 对应 `error_kind` + `response` | 按错误码走;日志写失败只打 stderr,不影响交易 |

**回滚口径**:本自测不写入任何生产状态(不写账本、不写步骤表、不启 AUTO_EXEC)。唯一副作用是
可能产生一笔 100 股保护价委托;正常路径已撤单,若撤单失败按上表人工撤。切 `EXECUTOR=real` 之前
**必须**先过 `python3 scripts/check_exec_ready.py --mode real`(报备/账户/限流/留存/对账/熔断)。

---

## 6. 自动测试能覆盖什么、不能覆盖什么(诚实边界)

**能覆盖**

- 服务可达性、token 鉴权、`prepare` 登录态、多账户切换读回核验;
- 资金/持仓/当日委托/当日成交四个读接口的字段兼容层(`_first/_rows` 中英文别名);
- 限价买单受理、委托查询、撤单、撤单查询的端到端路径;
- 幂等键透传、单发不重试、绝不市价(测试断言没有任何 `/market_*` 请求);
- 全量 IO 日志、脱敏、自测脚本内 trace 串联 + 跨执行器按单号(`client_order_id`/`entrust_no`)串联、exit code。

**不能覆盖(仍需人工/后续批次)**

1. **真实响应字段名/状态值**:端点方法/路径已按服务端源码核对,但字段仍靠兼容层假设;
   接入当天以日志里的真实 `response` 为准,发现差异**先补字段兼容 + 测试再上线**。
2. **真实撮合/排队/成交价**:保护价单正常不成交,测不到「成交回报链路」与部分成交;
   也不能验证跌停卖不出、涨跌停边界等真实撮合语义。
3. **券商拒单语义**:资金不足/废单等拒绝码需真实触发才知道(本批只用 stub 模拟)。
4. **服务端是否识别 `X-Client-Order-Id`**:不识别时跨进程重跑无法自动去重;执行器侧仍要按
   账本查重(契约 §4.1/§7.6)。
5. **真实频率风控/验证码**:节流 1 秒是客户端侧约束;真实服务端触发验证码的兜底未验证。
6. **配置文件里的 `filing_no` / `strategy_id`**:本批只读取校验,报备校验仍以环境变量为准
   (`exec_compliance.require_filing`);接线留待后续批次(避免与并行批冲突)。
7. **`timeout_sec`**:自测脚本与 `broker.base.build_broker` 生效;`nextday_exec` 等执行器
   目前直接构造客户端(默认 10 秒),接入前如需统一超时在后续批次接线。

---

## 7. 关联

- 校验代码:`scripts/check_exec_integration.py`;配置:`scripts/broker/real_config.py`;
  日志:`scripts/broker/io_log.py`
- 契约与错误码:`broker-adapter-contract.md`(§2.3 新增 `config_invalid`)
- 上线前 readiness:`real-switch-checklist.md` / `scripts/check_exec_ready.py`
- 测试:`scripts/tests/test_realprobe_batch7_20261203.py`(本地 127.0.0.1 桩,零外网)