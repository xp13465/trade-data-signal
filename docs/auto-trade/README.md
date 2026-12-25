# auto-trade · 自动交易调研与设计

本目录承载「自动化交易」方向的调研报告/PRD/脚本。

## 实现状态(2026-12-03,批 7b 收口)

| 组件 | 状态 | 入口 / 证据 |
|---|---|---|
| 次日计划生成器 | 已实现(生产 22:30 timer) | `scripts/nextday_plan_generator.py`;`--k` 默认 1(K>1 实验档) |
| 自动执行器(place/confirm/tail/summary/sell) | 已实现,**已安装(5 stage timer + 到期提醒 + mock 对账 = 7 timer,2026-12-04 00:00;AUTO_EXEC=false,service 未启用)**;12-03 前为未安装 | `scripts/nextday_exec.py`;单元实况 `executor-systemd-sample.md` §0.0 |
| 券商适配层 | 已实现契约 + 真实客户端代码,**未接真实券商** | `scripts/broker/base.py` / `easytrader_client.py`;`broker-adapter-contract.md` |
| Mock 券商 | 已实现(确定性场景矩阵) | `scripts/broker/mock_client.py`;`scripts/broker/scenarios.json` |
| 对账(reconcile) | 已实现,**mock timer 已安装(23:05),未接真实券商** | `scripts/nextday_reconcile.py`;`exec-reconcile-compliance-ops.md` |
| 执行合规(compliance) | 已实现(代码侧护栏),**未接真实券商** | `scripts/exec_compliance.py`;`exec-reconcile-compliance-ops.md` |
| 执行器/提醒/对账 timer | **已安装 7 个(2026-12-04 00:00;service 未启用)** | `executor-systemd-sample.md` §0.0 |
| mock 5 日全链演练 | 已完成(真实历史日回放) | `exec-dryrun-report.md`;`docs/auto-trade/scripts/exec_dryrun_5d.py` |
| 历史计划日全链回放(38 非空日+13 空日) | 已完成(只读生产日志/etf_daily 重放;2026-12-11 返工闭环 DEF-1/D2-1/D3-1) | `autoexec-replay-20261209.md`;`docs/auto-trade/scripts/exec_replay_hist.py` + `extract_nextday_plans_from_log.py` |
| trace_id 全链贯穿 | 已合 main | `cb34d4c44`(决策→触发→券商 IO→委托→成交→对账) |
| 批 7b 遗留收口 | 已完成 | `780c0729b`(配置 0600/filing 接启动校验/timeout 三处/本地校验 IO 行)+ `6fae7c10b`(F1 测试隔离) |
| overfit MA3 过滤 | **待合并**(分支未合 main) | 分支 `feat/overfit-ma3-filter-20261203` @ `35a1a3fea` |
| 成交语义契约+撮合引擎 | 已实现(三模式: quote_at_action 默认/open_0930 可回切/limit 可选; 账本 6 列+bar 快照独立复核; 可行性机检; 客户端审计日志) | `scripts/exec_semantics.py`(单一事实源)/ `sim_fill_engine.py` / `sim_trade_trigger.py` / `check_sim_fill_feasibility.py` / `exec_client_audit.py`; 契约 `execution-semantics-contract.md`; 分支 `feat/sim-exec-fidelity-20261205` |

## 文档

| 文件 | 内容 | 状态 |
|---|---|---|
| next-day-buy-prd-20260910.md | 自动化次日买入操作 PRD(细化): 两阶段总纲(阶段一=傻瓜式操作指南+操作步骤表格展示, 阶段二=同一 JSON 自动化)、S06+K=1+A 模式口径、每日时间轴、执行策略回测定稿(挂昨收价限价最优)、§6 实操步骤表格(字段/STATUS状态机/盘中发布链/手动指引/自动化衔接/1:1示例)、风控/记账/监控、分阶段路线 | 2026-09-10 v1.1, 待用户审阅拍板 |
| nextday-plan-backend-implement-20260910.md | 阶段一实施报告(后端 v0): nextday_plan 计划生成器 + auto_trade_steps 状态机落档; 复用 kelly_posrating K=1 同构逻辑、双校验、R2/两树同步、22:30 云上 systemd timer `trade-nextday-plan`(2026-09-12 迁云前为 launchd `com.trade.nextday-plan`)、复现段(⚠ v0 从 trades 选当日信号有设计缺口, 已由方案A根治) | 2026-09-10 v0 已实施(干跑), 2026-09-10 晚被方案A取代 |
| nextday-plan-signal-daily-design-20260910.md | **方案A根治**(用户拍板): 生成器改走首页 AI建议 1:1 同一条选取链(signal_daily 当日信号 + 冻结表 top1 + _ai_macro_hit_filters ∩ S06 基座, 不再读 trades); 数据就绪 gate(etf_daily<T → exit 2); 20260910 真跑 513080 与首页逐位对账; 复现段 | 2026-09-10 已实施并真跑验证 |
| sim-trade-trigger-design-20261120.md | 模拟交易账本第一阶段设计(四表/三视图/append-only/四阶段 timer/页面五区块) | 2026-11-20 已实施 |
| sim-trade-trigger-log-design-20261130.md | **触发器日志设计与实施**: 新增 `sim_trade_trigger`(5 表/10 触发器)+ `sim_trade_fill.trigger_id` 迁移(历史 NULL=legacy 不伪造)+ 四阶段 22 个状态写入点 + DB 权威/按日 JSONL 镜像 + `simtrade.json` triggers/双向关联 + admin 成交↔触发器详情 + 未来真实客户端字段占位 + 一致性闸门挂 22:55 发布脚本 | 2026-11-30 已实施(见同文件末「实施状态」) |
| broker-adapter-contract.md | **券商适配层契约(批 2 G5-G7)**: 统一 `BrokerClient` 接口(下单/撤单/查询/持仓/资金)、错误码与 `retryable` 语义、幂等键 `client_order_id`、`EXECUTOR=sim\|real\|dryrun` 开关(real 缺配置 fail-closed)、MockBroker 10 场景矩阵 | 2026-12-03 已实施(mock 干跑);批 3b 起模拟账本 buy_fill/sell_order 也走同一适配层(见下) |
| executor-systemd-sample.md | **执行器 / 到期提醒 systemd 单元(批 3b 样本 + 2026-12-04 实际安装)**: 按云上真实路径(`/home/ubuntu/code/trade-data` + `trade-data-signal`)、`%i` 模板映射、5 个 stage timer(place/confirm/tail/sell/summary)+ 到期提醒;tail 14:57 / sell 14:58 避让同一 steps 写锁;`sell_cutoff` 为持久配置 | 2026-12-04 00:00 已安装 7 timer(service 未启用;12-03 为安装前样本) |
| exec-reconcile-compliance-ops.md | **次日对账 + 执行合规:设计/运维/回退(批 4 G13/G14)**: `nextday_reconcile.py` 账本↔券商回报配对(12 类 block + warn/info,公开面过滤 reconcile 行);`exec_compliance.py` 限速/撤单率防自锁/两阶段审计/报备占位;接线 `ComplianceBroker`、real prepare+报备核验;归档留存纳入 `exec_audit_*.jsonl` | 2026-12-03 已实施(未接真券商);mock 对账 timer 2026-12-04 00:00 已装(23:05) |
| real-switch-checklist.md | **接真实券商上线 checklist(G20)**: `check_exec_ready.py` 7 项自检(默认 mock 只读、绝不构造真实客户端、零写入)、真切人工动作、回退(总开关 off > 一键全撤 > 合规 reset) | 2026-12-03 建立 |
| exec-dryrun-report.md | **mock 5 日全链演练报告(G19)**: 5 个真实历史日(涨停/高开回落/高开不回落/低开/部分成交)逐日 place→confirm→tail→sell→summary;成交价与 etf_daily 复核、步骤一致性、summary 对账;零生产写入 | 2026-12-03 已完成(5/5 PASS) |
| autoexec-replay-20261209.md | **AUTO_EXEC 历史计划日全链回放报告**: 从 launchd 日志提取 38 个非空计划日真实计划(跳过[回填]重演段),跨日共享 mock 账本重放 51 执行日(38 完整链+13 空日 sell-only);聚合 68 单/32 买/28 卖/成交率 84.21%/60 笔全落 [low,high];任务 A=执行器告警启用(EXEC_ALERTS_ENABLED 0→1);含复现段 §2.7 与 2026-12-11 返工记录(DEF-1/D2-1/D3-1) | 2026-12-09 完成,2026-12-11 返工闭环 |
| real-client-connect-test.md | **接入当天操作手册(批 7)**: 只填 `base_url` + `token` 环境变量,`check_exec_integration.py` 一条命令只读自测(`--allow-order` 才下 100 股保护价限价单并撤单);IO 日志 `exec_broker_io_YYYYMM.jsonl` 脱敏/trace 串联;失败处置与回滚;能覆盖/不能覆盖边界 | 2026-12-03 建立(未真实外网,本地桩验证) |
| execution-semantics-contract.md | **成交语义契约(2026-12-05 仿真保真度根治)**: 159103 20261203 案(09:50 记 0.600@09:30 不可成交)→ 三模式契约(quote_at_action 默认/open_0930 可回切/limit_open_fallback_1455 可选);bar 时间口径 B1(bar 标签=结束时间,取该时点最后一笔 close);账本 6 列+bar_snapshot 事件;22:50 settle 快照独立复核(同源不得 confirmed);迁移与回滚;自测命令 | 2026-12-05 已实现(分支 `feat/sim-exec-fidelity-20261205`) |
| client-integration-log-spec.md | **客户端对接审计日志规范**: append-only JSONL(intent→…→fill/error), fill/partial 必带 bar 快照+price_source+feasibility_status;脱敏(token/资金账号后 4 位)/幂等键/原子写+fsync;`exec_client_audit.py --self-test` 零外网自测 | 2026-12-05 已实现(同分支) |

## 计划生成器(scripts/ 根, 生产链路)

PRD 阶段一后端产物的生产入口在 `scripts/nextday_plan_generator.py`(每日 22:30 云上 systemd timer
`trade-nextday-plan` 通过 `scripts/nextday_plan.sh` 触发;2026-09-12 迁云前为 launchd `com.trade.nextday-plan`), 生成
`data/nextday_plan.json` + `static-site/data/nextday_plan.json` + `auto_trade_steps.json`
并 R2 同步。**2026-09-10 方案A根治**: 生成器改走首页 AI建议同一条选取链(signal_daily 当日信号 +
冻结表 top1 + _ai_macro_hit_filters ∩ S06 基座), 数据就绪 gate 防误导空计划(etf_daily<T → exit 2)。
详见方案A设计 `nextday-plan-signal-daily-design-20260910.md`, 旧 v0 实施报告
`nextday-plan-backend-implement-20260910.md` 仅留档历史。

### K>1 与执行器风控(实验档,云上默认 K=1)

- 生成器 `--k N`(N>1)每档独立 1 万元,计划条目带 `k_cap/k_rank`;同一 ETF 被多个信号
  选中时按 `etf_code` 去重(只留排序最优一档,空位由后续不同标的递补)。
- 执行器聚合口径:**每档 = 一笔独立委托**。`daily_amount_cap` 按**单档金额**校验;
  `max_orders_per_day` 必须 ≥ K,否则第 K+1 档起必被风控规则②拒绝 → 只成交前几档,
  计划/账本静默不一致。
- `stage_place` 启动时校验 K>1 计划与配置一致,不匹配直接 fail-closed(exit 2),
  提示按 `max_orders_per_day>=K` / `daily_amount_cap>=单档金额` 调整,或改回 K=1 计划。
- K>1 非 `--dry-run` 运行生成器需显式加 `--allow-experimental`(会真实落盘两树
  static-site、上传 R2 并发送通知,防误发布)。

## 脚本(scripts/)

| 脚本 | 用途 | 复现 |
|---|---|---|
| nextday_buy_execution_backtest.py | 挂单折扣档位扫(E[综合买入价] 口径, 昨收基准, tail/skip 两 miss_action, 按年分解) | `python3 docs/auto-trade/scripts/nextday_buy_execution_backtest.py` |
| nextday_buy_full_loop_backtest.py | 完整环路对比(S0-baseline / 挂昨收 / 折扣 skip / 折扣 tail, 接入 A 模式卖出价) | `python3 docs/auto-trade/scripts/nextday_buy_full_loop_backtest.py` |
| nextday_buy_stability.py | 按年/分半稳定性 + 用户假设验证 | `python3 docs/auto-trade/scripts/nextday_buy_stability.py` |
| nextday_exec_manual.py | 实操步骤表格手动状态更新(阶段一跟单工具: --list / --status 状态机白名单校验;状态机单源=`scripts/exec_steps.py`) | `python3 docs/auto-trade/scripts/nextday_exec_manual.py --status <date> <seq> <new_status>` |
| exec_dryrun_5d.py | **mock 5 日全链演练(G19)**: 回放 5 个真实历史日 etf_daily 行情,逐日五阶段;产物全落临时目录,零生产写入 | `REPO=<data_root> python3 docs/auto-trade/scripts/exec_dryrun_5d.py --workdir /tmp/sim-dryrun-5d` |
| extract_nextday_plans_from_log.py | **历史真实计划提取(2026-12-09)**: 从 nextday_plan 日志主链段逐行提取「非空 buy_date → 真实计划」(etf/prev_close/amount/signal/track_score+行为链权威 sell_date);跳过 `[回填*]` 重演段、同 buy_date 取最后一次;缺 sell_date 留空串,回放器按交易日历 T+10 兜底(2026-12-11 D3-1) | `python3 docs/auto-trade/scripts/extract_nextday_plans_from_log.py --log <nextday_plan日志> --out /tmp/autoexec-replay-input.json` |
| exec_replay_hist.py | **AUTO_EXEC 历史计划日全链回放(2026-12-09)**: 以 exec_dryrun_5d 基座参数化,38 非空日完整链 + 13 空日 sell-only,跨日共享 mock 账本;只读 etf_daily(mode=ro)+ workdir 强制 /tmp + 通知双保险打桩(零生产写入);`--only` 支持纯空计划日/混合日期(2026-12-11 DEF-1 修复,非日历日告警);缺 sell_date 计划按交易日历 T+10 兜底(D3-1);报告 `autoexec-replay-20261209.md` | 云上: `PYTHONPATH=<数据树>/scripts:<数据树> <数据树>/.venv/bin/python /tmp/exec_replay_hist.py --input /tmp/autoexec-replay-input.json --etf-db <数据树>/data/etf_national_team.db --trade-dates <数据树>/data/trade_dates.txt --workdir /tmp/<workdir>`(全文见 `autoexec-replay-20261209.md` §2.7) |
| `scripts/nextday_exec.py` | **自动执行器骨架(批 3a G8/G9 + 批 3b 前置/告警)**: place/confirm/tail/summary/sell 五阶段按 PRD §6.6 decision A/B/C/C2/D 机械执行; 默认 MockBroker,`--dry-run` 零写入,`data/auto_exec.json` 总开关默认关,`--cancel-all`/`--toggle`/`--reset-breaker`;批 3b 增文件锁、8 类执行告警(**卖出拒单/异常/未成交/风控拒单也接 order_failed**;#426 增 `day_unfilled` 当日买入未成交,15:05 summary 触发且走 notify.py 主通道直达)、`--baseline-report`;卖出历史划断为**持久配置 `sell_cutoff`**(每次 sell 生效,写模式缺失 exit 2;`--sell-cutoff` 仅一次性覆盖)、confirm 阶段昨日 submitted 按持仓对账补写(限最近 2 个交易日) | `python3 scripts/nextday_exec.py --stage place --date 20260907 --mock --dry-run`;`python3 scripts/nextday_exec.py --baseline-report --date 20261203` |
| `scripts/exec_risk.py` | **风控/熔断纯函数库(批 3a G10)**: 单笔上限/当日委托数/可用资金/重复建仓/涨跌停/涨跌停开盘不可成交/连续失败熔断/最低资金 8 条; 熔断状态 `data/exec_breaker.json` | `pytest -q scripts/tests/test_exec_risk.py` |
| `scripts/exec_steps.py` | 行为状态机单源(PRD §6.3 白名单 + `_history` + 原子写),自动执行器与手动工具共用 | `pytest -q scripts/tests/test_nextday_exec.py` |
| `scripts/exec_alerts.py` | **执行链路告警(批 3b G11 + 批 4b 增合规停买 + #426 增当日未成交)**: 8 类事件(挂单失败/兜底失败/熔断/资金不足/对账不一致/实时价失败/**合规撤单率超限停买**/**`day_unfilled` 当日买入未成交**)走 `notify.py --severe`,dedup 24h;默认不真发(`EXEC_ALERTS_ENABLED=1` 才发,测试 `--notify-dry-run`);**例外:`day_unfilled` 走业务结果直达(`bypass_switch`),不受该开关约束**——云上 summary 现置 1,bypass 是防开关变化/换环境未设的显式例外,真正静音须停 summary timer 或关 AUTO_EXEC;历史日期手动重跑 summary 会按该日期外发,用 `--notify-dry-run` 避免;**另一处业务结果直达=`sell_due`(到期卖出提醒,`check_sell_due_reminder.py` 经 `send_custom(bypass_switch=True)`,#430,不受开关约束,静音须停其 timer)** | `pytest -q scripts/tests/test_exec_alerts_20261203.py`;`pytest -q scripts/tests/test_426_exec_day_unfilled_20261224.py` |
| `scripts/nextday_reconcile.py` | **次日对账(批 4a G13)**: 账本 realtime 成交 ↔ 券商回报,按 `(signal_id,side)`/`entrust_no` 配对;12 类 block + warn/info;reconcile 触发器行 `fill_id=NULL`;日报幂等;账本歧义(`ledger_duplicate_fill`)/回退配对多候选(`broker_pair_ambiguous`)判 mismatch 并正常退出(不 exit 2);real 仅当日+prepare 核验;差异只入 DB/私有 JSONL,公开导出已过滤 | `pytest -q scripts/tests/test_nextday_reconcile_20261203.py` |
| `scripts/exec_compliance.py` | **执行合规护栏(批 4b G14)**: 令牌桶 1/秒(硬上限 15,>=15 需 allow-hf)+ 1s 窗口跨进程共享 + 下单间隔 50ms/撤单驻留 50µs + 撤单率 ≤15%(最小分母 10 防自锁,stop 只拦买)+ 两阶段审计 0600 + 报备占位;`ComplianceBroker` 包在券商客户端外 | `pytest -q scripts/tests/test_exec_compliance_20261203.py`;`python3 scripts/exec_compliance.py --status` |
| `scripts/check_exec_ready.py` | **接真客户端 readiness(G20)**: 7 项(报备/账户/客户端配置/限速/日志留存/对账/熔断)只读自检;默认 mock,real 缺项 exit 2;绝不构造真实客户端、零写入 | `pytest -q scripts/tests/test_check_exec_ready_20261203.py`;`python3 scripts/check_exec_ready.py --mode real` |
| `scripts/check_exec_integration.py` | **对接自测(批 7)**: 只给 base_url + token 环境变量即可跑;默认只读 7 步,`--allow-order` 才下 100 股保护价限价单并撤单(幂等键/单发/绝不市价);逐项 PASS/FAIL + 脱敏摘要,失败 exit 2 | `pytest -q scripts/tests/test_realprobe_batch7_20261203.py`;`python3 scripts/check_exec_integration.py --base-url http://127.0.0.1:1430 --token-env EXEC_BROKER_TOKEN` |
| `scripts/broker/io_log.py` | **broker IO 结构化日志(批 7/7b)**: `data/logs/exec_broker_io_YYYYMM.jsonl`(0600/append-only),13 个契约方法全覆盖(mock 同字段,含本地校验失败行),token/密码脱敏、账号掩码、trace 全链串联(触发器 `trace_id` 同键) | `pytest -q scripts/tests/test_realprobe_batch7_20261203.py` |
| `scripts/broker/real_config.py` | **真实客户端配置(批 7/7b)**: `data/exec_real_config.json`(必须 0600,fail-closed)只存 base_url + token 环境变量名;内联 token 直接拒绝;缺项 fail-closed;filing_no/strategy_id 接入 real 启动校验 | `pytest -q scripts/tests/test_realprobe_batch7_20261203.py` |
| `scripts/check_sell_due_reminder.py` | **D+10 到期卖出提醒(批 3b G11b)**: 每日 14:50 扫账本 `sell_due_date==today` 未平仓 + 步骤表到期未落定卖出;每个到期 ETF 一条提醒(dedup `sell_due_{date}_{etf}` 24h);**业务结果直达(`send_custom(bypass_switch=True)`),不受 `EXEC_ALERTS_ENABLED` 约束;演练/历史重跑用 `--notify-dry-run`** | `python3 scripts/check_sell_due_reminder.py --date 20261207 --notify-dry-run` |
| `scripts/sim_file_lock.py` | **账本/执行器单写者文件锁(批 3b ⑤)**: `<对象>.lock` 非阻塞 flock;抢不到锁 → 账本 exit 3,不交错写 | `pytest -q scripts/tests/test_sim_trade_executor_20261203.py` |
| `scripts/broker/mock_client.py` | **确定性模拟券商**: 场景矩阵(低开成交/高开未成交/拒单/部分成交/资金不足/撤单失败/重复回报/乱序回报…);批 3b 增 `price_overrides`(账本实抓价锚定)与 `seed_position`(settle 第二来源持仓补位) | `pytest -q scripts/tests/test_broker_contract.py` |

## 数据产物

- nextday_buy_exec.json / nextday_buy_full_loop.json(回测结果快照, 同目录 scripts/ 下)
- nextday_steps_example.json(实操步骤表格 1:1 示例: 2026-09-04 真实信号→2026-09-07 执行日, 159023 养殖ETF万家, 昨收 1.123 挂单, 含判断条件链)
- **nextday_plan.json**(生产, 生成器产出, 本地 data/ + static-site/data/ + R2: 当日计划 {date, plan:[{etf_code,etf_name,prev_close,amount,signal,track_score,signal_date,buy_date}]} / 空计划 {date,empty};K>1 实验档额外带 `k_cap/k_rank`,K=1 输出不含这两个字段、逐字不变)
- **auto_trade_steps.json**(生产, 生成器产出, static-site/data/ + R2: 行为级状态机追加存档 {schema_version:"v1", steps:[...]}, seq1=9:15 挂单行为 pending, 幂等: 同执行日已存在则跳过)

核心结论速查: 次日买入执行 = 集合竞价挂「昨收价」限价单(85.3% 成交, 其中 60% 低开按更低开盘价成交); 挂昨收+尾盘兜底全史 +156,260 元(2026-09-10 口径修正, 真·放弃 +135,969 / 开盘直买 +158,397); 尾盘市价兜底为最优补充; 用户假设「-0.5% 85%成交」实测 60.2%, 已按数据修正。
