# 客户端对接审计日志规范(client-integration-log-spec)

- 落档: 2026-12-05(仿真保真度根治, 任务 STEP 6)
- 实现本体: `scripts/exec_client_audit.py`(`ClientAuditLog`, 单一事实源; 本文档是规范不是第二份实现)
- 相关: `docs/auto-trade/execution-semantics-contract.md`(成交语义契约)/ `scripts/check_exec_integration.py --self-test`(离线自测入口)/ `scripts/broker/io_log.py`(IO 日志与脱敏器复用)

## 一、定位与目的

模拟/真实客户端下单**全生命周期**的 append-only 审计日志,回答「这笔单当时到底发生了什么」:

```
intent → place → submit → ack → partial / fill / cancel / reject / error
```

与账本(`sim_trade_fill`, append-only)+ 事件(`sim_trade_event`, bar 快照等)三角互证:
- 账本 = 交易结果(份额/费用/口径 6 列);
- 事件 = 业务过程(bar 快照 / 告警 / 纠错);
- 审计日志 = **客户端交互过程**(请求/回报/延迟/幂等键),独立于账本写路径,对账与追责的唯一事实链。

## 二、文件与格式

- 路径: `<log_dir>/exec_client_audit_YYYYMM.jsonl`(按月分文件; 调用方指定目录);
- 每行一个 JSON 对象(`sort_keys=True` 确定性序列化),UTF-8;
- 原子追加 + `fsync`: 单行 write 后 flush+fsync 才返回; 进程崩溃不留半行; 写失败抛 OSError **绝不静默吞**。

## 三、事件 schema(必填/可选)

| 字段 | 必填 | 说明 |
|---|---|---|
| `audit_id` | 是 | 幂等键 = sha256(order_id + client_order_id + event + ts + payload 摘要) |
| `ts` | 是 | 事件时间(ISO8601 含毫秒+时区) |
| `order_id` | 是 | 账本订单号(缺它不许写——审计行必须可归属) |
| `client_order_id` | 交互时 | 客户端幂等键(委托幂等/防重发的唯一凭据) |
| `trace_id` | 可选 | 关联 IO 日志 trace |
| `event` | 是 | 合法值: `intent/place/submit/ack/partial/fill/cancel/reject/error`(白名单外抛 ValueError) |
| `side` / `etf_code` / `qty` / `price` | 可选 | 订单要素 |
| `latency_ms` | 可选 | 客户端往返延迟 |
| `status` | 可选 | 客户端回报状态 |
| `request` / `response` | 可选 | 请求/回报原文(写前**递归脱敏**, 见 §四) |
| **`bar`** | **fill/partial 必填** | 成交依据 bar 快照 `{time,open,high,low,close,volume,interval}`(2026-12-05 校准: 审计日志必须带 bar 快照, 与账本 `bar_snapshot` 事件同构) |
| **`price_source`** | **fill/partial 必填** | 价格来源(bars_json / sina_5m_bar / …) |
| **`feasibility_status`** | **fill/partial 必填** | 可行性状态(ok / unverified_no_bar / verified / infeasible) |
| `execution_mode` | 可选 | 成交语义模式(quote_at_action / open_0930 / limit_open_fallback_1455) |
| `note` | 可选 | 人读备注 |

fill/partial 事件缺 `bar` / `price_source` / `feasibility_status` 任意一项 → **写入直接抛 ValueError 拒绝**(不允许「成交了但说不清依据」)。

## 四、脱敏(硬约束)

- token/password/secret 类键值一律替换 `[REDACTED]`;
- secrets 显式串(调用方传入的 token 等)经 `broker.io_log.redact_text` 全量剔除;
- 资金账号(7 位以上数字串)只留**后 4 位**;
- 脱敏发生在**写入前**(落盘内容已脱敏, 不是落盘后处理)。

## 五、幂等键

- `audit_id = sha256(order_id | client_order_id | event | ts | payload_digest)`;
- 同 `audit_id`(同订单+同事件+同秒+同载荷)重放 → 追加前查重跳过, 返回 `{"skipped": true}`;
- 不同载荷(如重试后回报变了)不去重——那是**新事实**, 必须留痕。

## 六、append-only 铁律

- 只追加, 永不删改已有行; 历史坏行(如手改导致的解析失败)读取时跳过但**不修不改**;
- 对账脚本读取用宽容解析(坏行跳过), 写入路径用严格校验(schema 白名单+必填)。

## 七、自测(零外网)

```bash
python3 scripts/exec_client_audit.py --self-test          # 直接自测
python3 scripts/check_exec_integration.py --self-test     # 经对接自测入口(同一套)
```

覆盖: schema 必填(fill 缺 bar 拒绝/非法事件拒绝)/ 脱敏(token+账号)/ 幂等键去重 / append-only 行数 / 逐行可解析。只写系统临时目录, 零外网零生产写; 退出码 0=PASS / 2=FAIL。

## 八、变更联动(§23.8)

改本规范 = 同批改 `exec_client_audit.py` 实现与 `--self-test` 断言面; 改成交语义(三模式/可行性状态/价格源) = 同批改 §三 的必填字段表(契约源: `scripts/exec_semantics.py`)。
