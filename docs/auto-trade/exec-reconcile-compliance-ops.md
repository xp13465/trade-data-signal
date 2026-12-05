# 次日对账 + 执行合规:设计 / 运维 / 回退(批 4b)

> 建立:2026-12-03(批 4 G13/G14/G20)。本批**不接真券商、不下真实单、不装 timer、不启 AUTO_EXEC**,
> 只落地「账本 ↔ 券商回报对账」和「执行合规护栏(代码侧)」。
> **状态更新(2026-12-04 00:00)**:对账 timer 已安装 —— `trade-sim-reconcile.timer` 每日
> **23:05** 跑 mock 对账(云上 12-04 00:00 装)。下文所有「本批未装/不装 timer」均为
> **批 4(2026-12-03)历史表述**,保留可反查,不追改。
> **口径诚实标注**:15 笔/秒、15% 撤单率、50ms 间隔是**项目自设更严内控**,不是交易所官方阈值
> (官方程序化交易高频线常见口径 300 笔/秒 或 20000 笔/日)。

## 一、对账 G13 —— `scripts/nextday_reconcile.py`

**做什么**:把账本 `sim_trade_fill.source='realtime'` 的 **effective 成交**按 `(signal_id, side)`
分组,与券商当日 `today_entrusts`/`today_trades`(按 `entrust_no` 聚合)配对:
- 一致 → 写一条 `sim_trade_trigger`, `stage=reconcile`, `status=filled`, `reconcile_status=matched`;
- 不一致 → `status=error`, `reconcile_status=mismatch`, `error_detail` 记差异原文(截断);
- 差异只落 **DB + 私有 JSONL**,公开 `simtrade.json` 的触发器列表/计数/统计都过滤 `stage='reconcile'`。

**effective 口径(2026-12-03 返修)**:被另一条 realtime 成交 supersede 的旧行(F4 同日异价重跑的
旧 provisional)只计 `skipped.superseded`,不参与配对;被 etf_daily 复核成交 supersede 的 realtime 行
**仍保留**(复核是同一笔执行的重定价,不是第二次执行——直接用 `v_sim_fill_effective` 会把这些行
整条丢掉,产生「券商有成交、账本无成交」假 mismatch)。账本客户端单号优先取
`trigger.executor_order_id`(本笔执行的委托),再回落 `order.broker_order_id`。

**判定(12 类 block + warn/info)**:ledger_overfill / broker_overfill / price_mismatch /
side_mismatch / security_mismatch / broker_rejected_ledger_filled /
broker_unfilled_ledger_filled / ledger_fill_broker_missing / broker_trade_ledger_missing /
ledger_duplicate_fill(同 signal+side 多条有效成交)/ broker_pair_ambiguous(回退配对多候选)/
position_mismatch(策略持仓标的账本股数 vs 券商持仓不一致,范围=账本未平仓∪当日成交标的;
  **仅 real 模式判定**,2026-12-05 起改为 mock/sim 模式跳过持仓全集比对并在
  `skipped.position_check_mock`/`positions_checked=null` 声明——根因:22:50 settle 用 etf_daily
  第二来源补写的买入(设计上不经过 mock 客户端)在 mock 账户永远不存在,mock 持仓全比每晚恒
  假 block(实测云上 2026-12-04 起 6 条「账本 X 股, 券商 0 股」);mock 真实缺口由订单级 1-11 类
  每晚全量配对兜底,real 路径持仓全集比对逐行不变);
  **已知误报面(real 模式)**:部分卖出当日,账本视图按「已 closed」处理剩余份额(如实留缺),
  当日对账会报 `position_mismatch`;属已知建模限制,人工按当日卖出成交核验后忽略,不作为阻断项。
warn/info:matched、price_drift_warn(默认 0.1%~0.5%,可用 `--price-tolerance` 调 block 线)、
steps_mismatch(`--steps-mode warn` 时 auto_trade_steps 与账本不一致)、broker_pending;
skipped(不计 mismatch):second_source(etf_daily 等)、legacy(无 trigger 行)、
no_broker_call(无客户端单号)、superseded(F4 旧 provisional)、steps_missing(步骤表缺失)。

**关键铁律**:
- `reconcile` 触发器行 `fill_id` 恒为 NULL —— 否则撞 `check_sim_trade_trigger_consistency` 双向闸门
  (fill.trigger_id 指向的是原 buy/sell 行,不是对账行)。
- 同数据重跑幂等:trigger_id 由业务键决定(INSERT OR IGNORE);日报 `record_event('reconcile_report')`
  用确定性 event_at + 纯数据 payload,重跑不重复。
- 账本歧义(同 signal+side 多条有效 realtime 成交)与回退配对多候选 → **判 mismatch**
  (ledger_duplicate_fill / broker_pair_ambiguous),不猜也不 exit 2,对账照常跑完。
  **已知噪音面**:回退配对歧义时该批候选不被消费,同一批还会额外报 `broker_trade_ledger_missing`
  (如歧义 1 + missing 2)。方向正确(不静默),告警偏噪;人工按 `broker_pair_ambiguous` 原文核查即可。
- 券商异常(BrokerError:状态文件损坏/scenario 不符/成交缺 fill_id)→ CLI 干净报文 exit 2,
  不打印 traceback。
- 写模式抢不到 `<db>.lock` → exit 3;real 只允许对账当日 + `prepare()` 账户读回核验,否则 exit 2。
- `--dry-run` 零写且**强制告警 dry-run**:即使进程环境 `EXEC_ALERTS_ENABLED=1` 也不会真发。
  **字节级零写(2026-12-05 修复)**:dry-run 跳过 `init_db` 的 ensure_schema(不再每轮 DROP/CREATE
  视图重写文件头计数器)、不隐式创建 mock 状态文件(缺失 → exit 2)、不落 broker IO 日志;三处
  合并后 dry-run 对已初始化库**逐字节零写**(修前仅数据行零写、文件 md5 每轮必变)。代价(拍板):
  dry-run 打未初始化/不存在的库 → `sqlite3.Error` → exit 2 干净报错,不再静默建库。

**运行**:
```bash
python3 scripts/nextday_reconcile.py --date 20261203 --dry-run            # 只看不写(告警也打桩)
python3 scripts/nextday_reconcile.py --date 20261203 --force              # mock 写库
python3 scripts/nextday_reconcile.py --date <今天> --executor real --force # real(仅当日)
# 可调项:--price-tolerance 0.01 / --include-legacy / --steps-mode warn --steps-file <path>
#        / --report-json /tmp/reconcile.json(私密路径;写 static-site/ 会被拒绝)
```
**建议调度(批 4 历史,本批未装)**:每个交易日 15:10 后跑 mock 对账,避 15:35/17:50 等盘后任务;真实券商对账同日收盘后。
**实际状态(2026-12-04 00:00 已装)**:`trade-sim-reconcile.timer` 每日 **23:05** 触发 mock 对账
(`trade-sim-reconcile.service`,`/bin/sh -c 'exec ...nextday_reconcile.py --date $(date +%Y%m%d) --force'`);
23:05 在全部盘后任务(15:35/16:00/17:50/20:35/22:00)之后,不撞车。

## 二、合规 G14 —— `scripts/exec_compliance.py`

**组件**:
- `CompliancePolicy`:令牌桶(默认 1/秒,硬上限 15/秒,`>=15` 需 `allow_hf`)+ 1 秒窗口跨进程共享
  (状态文件 `data/exec_compliance_state.json` + flock)+ 最小下单间隔 50ms + 撤单驻留 50µs +
  日撤单率 ≤15%(**最小分母默认 10 单/日**,防低频 1 单 1 撤=100% 自锁)。超限置 stop,**只拦买**,
  sell/cancel 放行;人工 `--reset-stop` 恢复。
- `AuditLog`:两阶段(`intent` 先写、`result` 后写)append-only,文件 0600;**绝不写 token/密码**;
  默认落 `data/logs/exec_audit_<date>.jsonl`(私有面,只随月度归档进私有桶,不进公开 R2)。
  **result 写失败不掩盖已成功下单结果**:委托结果已确定后审计写失败只告警降级、不抛异常
  (防调用方误以为下单失败而重试);intent 写失败仍在调用前 fail-closed。
  **状态文件损坏 fail-closed**:`data/exec_compliance_state.json` 非法 JSON/结构错误时拒绝运行并报
  `state_corrupt`,绝不静默重置(重置会丢掉 stop 标志与当日计数=悄悄关掉合规拦截)。
- `ComplianceBroker`:套在任意 `BrokerClient` 外面,下单/撤单先过闸再调券商,前后各写一条审计;
  查询类透传。`enforce=False` 时完全透传(mock 用)。
- `require_filing`:real 必须填 `EXECUTOR_FILING_NO` / `EXECUTOR_STRATEGY_ID`,缺任一拒绝启动。

**接线**:`sim_trade_trigger.build_executor_broker` 与 `nextday_exec.build_broker` 已统一用
`ComplianceBroker` 包装;real 构造后 **prepare + 账户读回核验 + 报备核验**,缺一 fail-closed(exit 2)。
合规 stop 触发时发 `compliance_stop` 告警(经 `exec_alerts`,默认打桩不真发)。

**运行/恢复**:
```bash
python3 scripts/exec_compliance.py --status            # 默认今天(Asia/Shanghai)的委托/撤单计数 + stop
python3 scripts/exec_compliance.py --status --rate-per-sec 15 --allow-hf  # 高频参数自检
python3 scripts/exec_compliance.py --reset-stop        # 人工恢复买入
```
**留存**:`archive_sim_trade_logs.py` 与 `check_sim_trade_retention.py` 已把 `exec_audit_*.jsonl`
纳入月度归档与月份连续性检查(NOTES §48 AO 5 年留存)。**模拟交易日志与审计日志分开判**
(各自查缺月/停写,互不掩盖)。

## 三、回退

| 场景 | 动作 |
|---|---|
| 合规 stop 误伤 / 需要恢复买入 | `exec_compliance.py --reset-stop`(排查撤单率后) |
| 对账差异需要重跑 | 同一 `--date` 重跑即可(幂等);mismatch 行 append-only 保留为审计历史 |
| 想临时关闭合规拦截 | 本批唯一入口是 `enforce` 参数;生产已包装 real 时,**回退方式 = 不上 real**(总开关 off),不做「关合规跑 real」 |
| 归档/留存发现缺月 | 先补本地日志再重跑 `archive_sim_trade_logs.py --month YYYYMM --force`;不要删本地(§25) |

## 四、诚实边界(本批未做/未验证)

- 未接真实券商:`real` 路径的 prepare/账户核验只做了「代码 + fail-closed」,真实登录态/回报格式未压测。
- 未装 systemd timer:**批 4(2026-12-03)历史事实,保留可反查**。**状态更新(2026-12-04 00:00)**:
  `trade-sim-reconcile.service/.timer` 已安装,每日 23:05 跑 mock 对账;归档类 timer 以云上
  `systemctl list-timers` 实文为准(本文件不另行声明)。
- 撤单率分母默认 10 单/日,真实账户的合理阈值需按实测成交量级再定(未验证)。
- `check_exec_ready.py` 的「客户端健康」只核配置,不连接;真实可用性由运行时 prepare 兜底。
- `check_exec_ready.py` 第 6 项的对账 dry-run 是**临时空账本烟测**(证代码路径 + blocking=0、零写入;
  2026-12-05 起 reconcile dry-run 不再自动建 schema, 烟测改为 tmp 下 init 一次性空库、用完即删),
  不含真实账户数据;真实 blocking=0 必须在切换演练当日用 live 账本另跑(见 checklist 第 6 项)。
- **上传验收口径(2026-12-04 补)**:nextday 相关 R2 上传的验收按「**变化文件数**」计,不按「固定文件
  清单总数」计。本轮 nextday 上传 2/2 是**设计内正常结果**(当日计划为空 → `nextday_plan.json` 未变化、
  `auto_trade_steps.json` 未变化,无需上传),不是失败;只有「应传的变化文件未传 / 传后核验不一致」才算失败。