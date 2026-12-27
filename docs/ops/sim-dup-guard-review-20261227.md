# #451 仿真账本「同 ETF 不重复建仓」独立审查报告(2026-12-27)

**审查对象**:`feat/sim-dup-guard-20261227` @ `748627b7f`,base `origin/main` `3f61824f2`(base-fresh,单 commit,8 文件)。
**依据**:`docs/ops/sim-159059-dup-diagnosis-20261227.md`(12-27 只读诊断)+ 用户 2026-12-27 拍板口径 + commit message / #451 登记。
**审查方式**:逐字读 diff 与上下文代码 → 云上权威库 `sim_trade.db` **只读**复现(同一 md5 `82e0edb82d69d2ce76509f31b35326c6`)→ 用**真实检查器函数/真实检查器 `--dry-run`(不传 `--notify`)** 在临时库复现下游行为 → 变异测试验判别力 → 相关用例复跑 + 全量 pytest 复核。
**结论**:**FAIL**(1 项阻断 + 2 项同批必修 + 4 项非阻断建议)。守卫本体与 D1-D3 硬机检的挂载/阻断/当前库复现均成立,但**新终态 `skipped/duplicate_position` 未被既有业务结果对账器识别,首次 skip 日起会发假 critical 告警**,必须同批修。

---

## 0. 阻断项 / 必修项清单(文件:行号)

| 级别 | 项 | 证据 |
|---|---|---|
| **P0 阻断** | `scripts/check_sim_trade_result.py:192` `FAILURE_EVENT_TYPES = ("fill_failed","limit_pending")` 未纳入新事件 `buy_skipped_duplicate_position` → `evaluate()`(`:459-514`)把「被 skip 的信号」判成 `fill_missing`,发 **critical `sim_result_fill_missing\|D\|code`**(生产 `scripts/schedule_monitor.sh:5286-5288` 带 `--notify` 调用,6h dedup)。凡当日计划包含「同 ETF 已持有/当日已买」的标的,09:50 必 skip → 10:05 必假告警;只要该 ETF 未平仓且计划连续出现,就**连续多日每天假告警**(6h 去重后同 key 当日最多约 4 次)。 | 端到端复现(真实检查器,`--dry-run`):`MISSING kind=fill_missing date=20261228 code=510300 level=CRITICAL key=sim_result_fill_missing\|20261228\|510300` / `SIM_RESULT_FAIL ... missing=1`;对照组:仅把该事件类型加入 `FAILURE_EVENT_TYPES` → `failure_codes=['510300'] alerts=[] ok=True`(判别力成立) |
| **P1 同批必修** | `scripts/check_sell_due_reminder.py:65` 读 `v_sim_trade_position WHERE sell_due_date=? AND closed=0`,**未过滤 `buy_fill_id IS NOT NULL`** → 被 skip 的信号(从未买入)在 D+10 到期日 14:50 被当成「今日到期卖出持仓」发 critical 提醒(该提醒 `bypass_switch=True` 直达,不受开关约束)。**注意双源**:14:50 时 steps 的 seq5 卖出行仍 `pending`(`nextday_plan_generator` 在买入前一天 22:30 就写了卖出行,当时不知道次日会被 skip;实盘链同现象见 `docs/auto-trade/autoexec-replay-20261209.md:53-55`「卖出行不看买入行终态」),因此**仅给账本查询加一行过滤不够**,还需按「账本该 (code, exec_date) 无真实买入/已被 duplicate_position skip」交叉排除 steps 源。根因是既有缺口,但 #451 让「无成交信号」从边角变成**设计内常态**,系统性可达。 | 真实函数复现:`collect_due(20260119) due=[('510300','20260105')]`;对照:同查询加 `buy_fill_id IS NOT NULL` → `due=[]`(账本源);steps 源行为经代码 `:72-91` + 实盘回放文档实证 |
| **P1 同批必修(启 real 执行器前)** | `scripts/check_sim_trade_trigger_consistency.py:167-170` D1「同日同 ETF 多笔有效买入」**未按 active executor 过滤**。R4 明确支持同库 mock+real 双执行器,且 `scripts/tests/test_sim_trade_executor_20261203.py:192` 真实构造了「同 signal mock+real 各一笔有效买入」的合法态;此时仓位视图只算 1 行,但 D1 计 2 行 → **硬闸门假 FAIL**,22:55 发布被阻断 + systemd failed 告警。当前云上 executor 只有 NULL(6)/sim(16)、无 real,故暂不触发,但属设计内边界。修法建议:D1 JOIN `v_sim_signal_executor`,只统计 `COALESCE(f.executor,'sim')=active executor` 的成交(与 `v_sim_trade_position` 同口径)。 | 临时库复现(生产 `init_db` + 同 signal 两笔有效买入 sim/real):`D1: 同日同 ETF 多笔有效买入 违反 1 组: ('20260106','510300',2)`;同库 `v_sim_trade_position` 行数=1 |

---

## 1. 逐项结论(9 个必查点)

| # | 必查点 | 结论 | 一句话证据 |
|---|---|---|---|
| 1 | 守卫拓扑正确性 | **PASS**(附边界) | confirmed 幂等之后插守卫(trigger:1205-1230),排除本 signal(`signal_id<>?`,`:318-321/:327-332`);异价 supersede 既有用例 `test_sim_trade_rework.py:173` 在新代码下仍绿;skip 触发器不带 order_id 过五层闸门(`gate.run pass=true`);settle 终态 `NOT EXISTS`(`:1930-1932`)成立 + 新用例覆盖 |
| 2 | 与既有对账链兼容 | **FAIL** | 买入侧假 critical(见 P0);卖出提醒假提醒(见 P1);其余下游逐个核过无影响(见 §1.2) |
| 3 | catchup 幂等 4 | **PASS** | 幂等 4(`:1069-1077`)按 raw 表 `(etf_code, exec_date=date)` 挡第二条同标的 signal,根治 D2;`signal_date=prev_trading_day(B)` 在 `:1095` 另算,不受影响;新用例 `test_catchup_two_backfill_days_same_etf_no_d2_collision` 绿 |
| 4 | D1-D3 机检 | **PASS**(附边界) | SQL 与诊断 §9.1 **逐字同义**(AST 提取比对,D1/D2/D3 全等);挂 `simtrade_export_publish.sh:63`,FAIL 在 `mv`/上传之前 `exit 1`(`:64-66`);云上只读 D1/D2/D3 全 `[]`;边界=D1 双执行器假 FAIL(P1) |
| 5 | 展示层 | **PASS**(附建议) | 只 `static-site/admin/ops.js` 改,`node --check` 通过;旧 JSON 走 trades 回退(`:1006-1012`),新字段缺失不炸;新导出字段未被前端消费(见 §1.5) |
| 6 | 测试质量 | **PASS** | 新文件 12/12 绿;日期全注入无 `today()`(L51);变异「守卫 return None」→ 3 用例变红(判别力);相关既有 23 个测试文件 294 用例全绿;全量计数自洽(见 §1.6) |
| 7 | 影响面独立复核(§10.8) | **差集非空** | 见 §2 对账表:5 条我在实施方清单外独立推出,逐条给了处置 |
| 8 | 文档与登记 | **PASS**(附文档漂移) | `sim-trade-trigger-design-20261120.md:96/125/266` 与代码一致;#451 行已登记;L59 登记类计数面不受影响(`EXPECTED_TRIGGER_COUNT=10` 未动、`TRIGGER_REASONS` 无计数断言);两份旧设计文档未同步(非阻断) |
| 9 | §14/§24 | **PASS** | 改动不含 9 源前端(`app/lab/common/style/purpose-notes/kelly-review-notes/kelly-reports-content/index.html`);`admin/ops.js` 不在 bump 清单且 URL 不带 `?v=`(worker 缓存规则兜底 `private,no-cache`),无需 bump;无冲突标记、单 commit、base-fresh、无 root `data/`/DB 入 diff、commit 带 Co-Authored-By |

### 1.1 守卫拓扑正确性(点 1)证据细节

- **排位**:`confirmed` 幂等(`sim_trade_trigger.py:1205-1224`)→ 守卫(`:1230-1254`)→ 引擎/下单/`supersede`(`:1459-1526`)。同 signal 重跑:守卫两段 SQL 都 `signal_id<>?` 排除本信号;同价重跑走 `duplicate_fill` 幂等、异价重跑走 `supersedes_fill_id`(既有 `test_rerun_with_different_price_keeps_single_effective_fill` 在新代码下仍绿)。
- **空 signal 行/历史脏行**:`v_sim_trade_position` 每个 signal 一行,`buy_fill_id IS NOT NULL AND closed=0` 才当持仓(`:318-321`);云上实测 `no_fill_rows=0`、`bad_buy_shares=0`、2 个 open 持仓均 159059,守卫不会误判。
- **「当日已买」不把自己算进去**:`:327-332` `s.signal_id<>?`;同日同标的另一 signal 的成交才算遮挡。
- **引用完整性**:skip 触发器 `order_id=NULL`、`signal_id` 有效;临时库整链 `gate.run(...)` → `{"pass": true, "failures": []}`(五层含 D1-D3、JSONL 镜像)。
- **settle 交互**:`:1930-1932` 用 `status='skipped' AND reason='duplicate_position'` 做终态排除;新用例 `test_settle_backfill_guarded_and_terminal` 证明 22:50 不会再回补、重跑不回补。
- **边界(非阻断)**:① settle 回溯补写用「当前持仓」判遮挡(历史漏跑信号可能因后来的持仓被过度跳过)——时序语义偏差,建议设计文档补一句;② 手动重跑历史日 `buy_fill --date=D` 时 skip 不是终态(终态只落在 settle),若遮挡仓已平,重跑会真买——建议文档写清「skip 终态仅对 settle 漏跑补写生效」。

### 1.2 下游逐个核(点 2)

| 下游 | 读什么 | 兼容结论 |
|---|---|---|
| `check_sim_trade_result.py` 买入侧 | `sim_trade_event` 白名单 + fill | **不兼容(阻断)**:新事件不在 `FAILURE_EVENT_TYPES` → `sim_result_fill_missing` 假 critical(端到端复现见 §0) |
| `check_sim_trade_result.py` 卖出侧 | sell 事件/触发器 + `v_sim_trade_position` | 兼容:`run_sell_order` 对无买入持仓写 `sell_skipped_no_fill`(`sim_trade_trigger.py:1608-1627`),`evaluate_sell` 把 `no_fill` 当合法终态(`:890-891`) |
| `check_sell_due_reminder.py` | 账本 `v_sim_trade_position`(未滤 `buy_fill_id`)+ steps 未落定的 seq5 卖出行 | **不兼容(同批必修)**:D+10 假「今日到期卖出」(双源,见 §0) |
| `check_sim_trade_days.py` | `sim_trade_event(event_type='trigger_run')` 存在性 | 兼容:skip 不改变四阶段照常运行/落 `trigger_run` |
| `check_failed_units.py` | systemd unit 失败 | 兼容:不读账本买结果 |
| `check_sim_plan_streak.py` | plan/steps/`signal_daily` | 兼容:不读账本 |
| `nextday_reconcile.py` | 仅 `source='realtime'` 有效成交 | 兼容:skip 无 order/fill |
| `check_sim_fill_feasibility.py` / `check_sim_trade_fills.py` | fill 行/新成交水位 | 兼容:skip 无 fill |
| `export_sim_trade.py` / `sim_trade_review.py` | positions 过滤 `buy_fill_id`;summary counts 显式 `no_fill` | 兼容:positions 不展示 skip;`counts.no_fill` 如实计数;`review.n_total_signals` 含 skip 仅作「信号总数」,`n_open` 无消费方 |
| `check_sim_trade_trigger_consistency.py` | 触发器五层 | 兼容:新触发器自动纳入(结构/双向/镜像/引用均允许 `fill_id/order_id` 空) |

### 1.3 catchup 幂等 4(点 3)

- 位置 `:1069-1077`;挡的是「同 `exec_date=date` 同 code 的任何 source signal」,覆盖「同标的在 {今天, 前一交易日} 各有回填行 → 两条都算 exec_date=今天」的 D2 来源。
- 与 #411 的 `signal_date=prev_trading_day(B)`(`:1092-1098`)无冲突:exec_date 固定为 date、signal_date 另算且严格小于 date。
- 用 raw 表而非 effective 视图:比幂等 2 更宽,但对非 backfill 行与既有幂等 2 等价;对「已被 supersede 的 backfill 行」会多挡一次,属可接受保守(append-only 下无可复现的合法损失)。
- 新用例 `test_catchup_two_backfill_days_same_etf_no_d2_collision` 绿;云上 D2=0。

### 1.4 D1-D3 机检(点 4)

- **逐字同义**:AST 提取代码三条 SQL 与诊断 §9.1 归一化比对,D1/D2/D3 全等(顺序差异仅因我排序比对,集合一致)。
- **挂载/阻断**:`simtrade_export_publish.sh:63` 在 export→feasibility 之后、`mv` 之前;FAIL → `:65` 打印「staging 丢弃」→ `exit 1`,`staging` 由 trap 清理,正式 JSON 不换、R2 不上传(既有 P0-5c 结构)。
- **云上只读复现**:同一 DB(md5 `82e0edb82d69d2ce76509f31b35326c6`)D1/D2/D3 全 `[]`;`eff_signals=8`、`eff_buys=8`、`dup_skip_triggers=0`。
- **边界(差集)**:D1 双执行器假 FAIL(见 §0 P1);D2/D3 不受 executor 影响(信号无 executor、order_id 按 executor 派生)。
- 「跨日重叠+已卖出」边界:159059 12-23/12-25 跨日两笔不被 D1 拦(按设计),历史两笔按用户拍板保留。

### 1.5 展示层(点 5)

- `ops.js` 语法 OK;持仓表新增「开盘价兜底(09:50无bar)」角标条件 `!isLegacyPos(p) && p.buy_price_kind==='open'`(`:1016`),legacy 分支原样保留(`:1045-1046`)。
- 同标的多笔说明按 positions 前端 group(`:1019-1029`),与设计文档文案同义;不改变账本行。
- 旧 JSON 兼容:`isLegacyPos` 缺字段时回退 trades 匹配(`:1006-1012`);`export_sim_trade.py:155-162` 对旧库用 `_has_column` 补 `NULL AS`。
- **新字段未被消费(建议)**:`export_sim_trade.py:190-191` 导出的 `buy_fill_rule` / `buy_feasibility_status`,全 `static-site/` 无读取(仅注释提及);角标实际只用 `buy_price_kind`。而 `sim-trade-trigger-design-20261120.md:266` 写「数据由新增 buy_fill_rule / buy_feasibility_status 字段提供」= 文档与实现不一致 + 公开 JSON 冗余字段。另:若回切 `open_0930` 模式(文档写明可回切),新成交 `execution_mode='open_0930'`、`price_kind='open'`、`fill_rule='open_0930'`,会被误标成「09:50 无 bar 兜底」;建议判据改用 `buy_fill_rule==='backfill_etf_open'`(或 `buy_feasibility_status==='unverified_no_bar'`)。
- `admin/ops.js` 是 admin-only(`/data/simtrade.json` 只此一处 fetch),不涉公开页。

### 1.6 测试质量(点 6)

- 新文件 `scripts/tests/test_sim_trade_dup_guard_20261227.py`:12 passed(本机实跑)。
- **L51**:`DATES`/`args.date`/`prices_json`/临时 etf.db 全注入,`open_0930` 模式不走 `assemble_bars`,无 `today()` 业务依赖(docstring 声明与代码一致)。
- **判别力**:把 `_duplicate_buy_blocker` 首行临时改成 `return None` → `test_open_position_skips_new_signal` / `test_catchup_backfill_signal_also_guarded` / `test_settle_backfill_guarded_and_terminal` 3 红,还原后全绿(变异只在 /tmp 审查工作区,未提交)。
- **覆盖**:同 signal 同价重跑(新用例)、异价 supersede(既有 `test_sim_trade_rework.py:173` 经新守卫路径仍绿)、同 ETF skip、无持仓、不同 ETF、catchup 同守、settle 终态、D1-D3 正反例、catchup 双回填日防 D2。
- **全量诚实性(L56)**:实施方原始日志 `/tmp/simdup-fullpytest.log` 末行逐字为 `7340 passed, 7 skipped, 176 subtests passed in 1115.58s (0:18:35)`;本审查**独立全量复跑**同一 worktree(748627b7f)末行同为 `7340 passed, 7 skipped, 176 subtests passed in 1173.60s (0:19:33)`(exit 0);另 `pytest --collect-only` 收集 **7347** = 7340 + 7,三者自洽。本审查另跑相关 23 个测试文件 **294 passed**(143 + 151,含 rework/idempotent/trigger consistency/log/411/result-check/sell-result/export/executor/k>1/lookahead/append-only/exec-fidelity/dry-run×2/sell-reminder×2/fill-watch×2/reconcile/backfill-baseline/retention/p03)。

### 1.7 文档与登记(点 8)

- `docs/auto-trade/sim-trade-trigger-design-20261120.md:96`(守卫排位/口径)、`:125`(settle 同守+终态)、`:266`(UI 角标说明)与代码逐条对应(唯一偏差见 §1.5 字段来源)。
- `docs/pending-features-index.md:728-732`:新增「三十七」节 + #451 行,列头与本表一致;**缺索引头部约定的活跃行 `【关/证据】…` 尾注**(非阻断)。
- L59 登记类计数面:`EXPECTED_TRIGGER_COUNT=10` 未改;全仓无 `TRIGGER_REASONS` 计数/列表断言;无第二断言面需要同步。
- 文档漂移(非阻断):`docs/auto-trade/sim-trade-trigger-log-design-20261130.md:388` §4.5 skipped 枚举未加 `duplicate_position`;`:722-734` §11.4 检查层列表未加第五层(D1-D3),而闸门 docstring 引「§11.4」称五层(§11.4 的 ⑤ 实为退出码);`scripts/tests/test_sim_trade_trigger_consistency.py:2` docstring 仍写「四层」。
- **机检保险登记未同步(§5.3.1)**:`docs/ops/machine-check-registry.md:50` 该行仍只描述「DB↔JSONL↔双向关联」,未登记 D1-D3 第五层与新增测试文件 `test_sim_trade_dup_guard_20261227.py`,也未写「D1-D3 FAIL 阻断发布」的故障形态;机检闸门扩层后应同批更新登记行(不阻断 merge,但属登记面漂移)。

### 1.8 §21 / §24 / §14(点 9)

- **§21 公示**:N/A。本改动是仿真执行层(不触 track_score/评分/权重/分段/匹配规则、不改 AI 推荐/降亏默认组合),无前端算法公示文案需要同步;展示层为 admin-only。
- **§24**:改动不含 9 源前端;`main-merge.sh` 的 `CHANGED_SRC` 判定不会触发 bump,属正确(ops.js 不在清单且不带 `?v=`,worker 缓存规则第 6 条兜底 `private,no-cache,must-revalidate`)。
- **git 卫生**:单 commit、base=当前 origin/main、无冲突标记、无删除他人代码的异常 hunk(8 处删除均为原行替换)、无 root `data/`/DB 入 diff。
- **§14**:merge/push main 的时点由主控把关(避开 15:35/16:00/17:50/20:35/22:00),不属本审查改动面。

---

## 2. 边界完整性独立复核(§10.8 对账表)

**先独立推导再对账**:我从「输入域 / 状态组合 / 时序 / 上下游 / 极端值 / 回退 / 并发」独立推了 24 条边界(下表逐条列),实施方显式清单 = commit message + 测试 7 组(同信号重跑/同 ETF 跳过/无持仓/不同 ETF/catchup/settle 终态/D1-D3)+ 守卫 docstring 调用约束。

| 分类 | 边界 | 处置 |
|---|---|---|
| 两边都有 | 同 signal 同价/异价重跑、同 ETF 已持有、无持仓、不同 ETF、catchup 同守、settle 终态、D1-D3 正反、空 signal 行、mark-only 卖出、部分成交、dry-run 零写 | 核判定合理(PASS) |
| 实施方有我没有 | 无(24 条覆盖了实施方全部显式项) | — |
| **我有实施方没有(差集)** | ① **下游 check_sim_trade_result 买入侧**(P0,见 §0) | **补测+修**:把 `buy_skipped_duplicate_position` 纳入合法终态(或按 trigger `reason=duplicate_position` 解释),补「skip 日零假告警」用例(可复用本报告 §4 复现) |
| | ② **下游 check_sell_due_reminder 无 buy_fill 行**(P1) | **修**:账本查询加 `buy_fill_id IS NOT NULL` + steps 源按账本成交/跳过状态交叉排除;补「skip 信号到期不提醒」用例;或显式声明保留并说明理由(需主控拍板) |
| | ③ **D1 双执行器(R4)假 FAIL**(P1) | **补测+修**:D1 按 `v_sim_signal_executor` 的 active executor 过滤;补 sim+real 双成交 fixture(D1 应 0) |
| | ④ settle 回溯补写用「当前持仓」判遮挡(时序偏差) | 显式声明:设计文档补一句语义(补写时点看当前持仓),非阻断 |
| | ⑤ `open_0930` 模式角标误标 + 新导出字段未消费 | 建议:判据改 `buy_fill_rule`/`buy_feasibility_status`(顺带让字段有消费) |
| 其他(均无问题,记录以证覆盖) | 手动 buy_fill 重跑历史日 skip 非终态;并发(单写者+SQLite busy_timeout);旧库无 fill_rule 列;旧 simtrade.json 缺新字段;D2 在 22:55 含次日 signal(冻结期不产生同 exec_date 同 ETF);D1 对 superseded signal 的成交不可见(既有语义);触发器 JSONL 镜像失败→次日闸门 FAIL(既有行为) | 记录/文档说明 |

---

## 3. 尺子验证行(§10.0)

| 探针/断言 | 怎么先验过本身 | 判别力证据 |
|---|---|---|
| `check_sim_trade_result` 纯函数 + `--dry-run`(无 `--notify`) | 临时库由生产 `sim_trade_db.init_db` 建、事件/触发器用生产 `record_event`/`record_trigger` 同形状写入(非手捏字段);生产 DB 形状另用云上只读样本核对 | A1 误报出现 → A2 只补事件类型即消失(`ok=True`) |
| `check_sell_due_reminder.collect_due`(只读,不跑 main/不 notify) | 同一临时库 + 空 steps 文件;查询与生产逐字同源 | B1 `due=[('510300','20260105')]` → B2 加 `buy_fill_id` 过滤即 `due=[]` |
| `gate.run`(五层闸门) | clean fixture(生产 init_db + 生产 record_trigger 形状 + 生产 JSONL 形状) | clean → `pass=true`;dirty D1(既有新用例)→ FAIL 且含 D1 |
| pytest 新用例/相关用例/全量 | 临时 worktree(`/tmp/wt-sim-dup-guard`, detached @748627b7f),测试全用 tmp_path | 变异守卫 → 3 红;还原 → 全绿;全量独立复跑末行与实施方一致(7340/7/176) |
| 云上 DB 只读 | `mode=ro` URI,只 SELECT;DB md5 与诊断报告一致 | D1/D2/D3=[]、open=2、dup_skip=0 |

未执行任何写生产路径;未使用 `--notify`;未运行 `sim_trade_trigger` 生产入口;审查期唯一写操作=本报告分支 commit。

---

## 4. 复现命令(审查用)

```bash
# 0) 审查工作区
git worktree add --detach /tmp/wt-sim-dup-guard origin/feat/sim-dup-guard-20261227
cd /tmp/wt-sim-dup-guard

# 1) 新用例 + 相关用例
python3 -m pytest -q scripts/tests/test_sim_trade_dup_guard_20261227.py
python3 -m pytest -q scripts/tests/test_sim_trade_rework.py \
  scripts/tests/test_sim_trade_idempotent.py scripts/tests/test_sim_trade_trigger_consistency.py \
  scripts/tests/test_sim_trade_trigger_log.py scripts/tests/test_411_late_signal_exec_20261225.py \
  scripts/tests/test_sim_trade_result_check_20261223.py scripts/tests/test_sim_sell_result_check_20261224.py \
  scripts/tests/test_export_sim_trade.py scripts/tests/test_sim_trade_executor_20261203.py \
  scripts/tests/test_sim_trade_k_gt_1.py scripts/tests/test_sim_trade_lookahead.py \
  scripts/tests/test_sim_trade_append_only.py

# 2) 阻断项复现: 先造 fixture(与生产 record_event/record_trigger 同形状), 再跑真实检查器(dry, 不 notify)
python3 - <<'PY'
import json, shutil, sys
from pathlib import Path
sys.path.insert(0, '/tmp/wt-sim-dup-guard/scripts')
import sim_trade_db as db
repo = Path('/tmp/review_e2e'); shutil.rmtree(repo, ignore_errors=True)
(repo/'data').mkdir(parents=True); (repo/'static-site'/'data').mkdir(parents=True)
(repo/'data'/'trade_dates.txt').write_text('20261224\n20261225\n20261228\n20261229\n')
(repo/'static-site'/'data'/'auto_trade_steps.json').write_text(json.dumps({'steps': [
  {'date': '20261228', 'etf_code': '510300', 'etf_name': 'ETF', 'amount': 10000,
   'signal': 'buy_aux', 'seq': 1, 'action': 'buy', 'status': 'pending'}]}))
(repo/'static-site'/'data'/'nextday_plan.json').write_text(json.dumps({'date': '20261225', 'plan': [
  {'etf_code': '510300', 'etf_name': 'ETF', 'signal': 'buy_aux', 'buy_date': '20261228',
   'prev_close': 4.0, 'amount': 10000}]}))
con = db.init_db(repo/'data'/'sim_trade.db'); now = db.now_iso()
db.insert_or_ignore(con, 'sim_trade_signal', {
  'signal_id': 'sigSkip', 'signal_date': '20261225', 'exec_date': '20261228',
  'sell_due_date': '20270111', 'index_id': '510300', 'etf_code': '510300', 'etf_name': 'ETF',
  'signal': 'buy_aux', 'amount': 10000, 'plan_prev_close': 4.0, 'source': 'log',
  'trigger_source': 'nextday_plan.json', 'frozen_at': now, 'created_at': now})
db.record_event(con, 'buy_skipped_duplicate_position', signal_id='sigSkip', payload={
  'stage': 'buy_fill', 'date': '20261228', 'etf_code': '510300',
  'blocked_by_signal_id': 'sigPrev', 'reason': 'duplicate_position', 'detail': '已有未平仓'},
  source='sim_trade_trigger')
db.record_trigger(con, trigger_id=db.trigger_id_for(
  stage='buy_fill', business_date='20261228', action='buy', signal_id='sigSkip',
  attempt_key='duplicate_position:20261228:510300:sigSkip'), stage='buy_fill',
  business_date='20261228', action='buy', intended_at='20261228T09:50:00+08:00',
  triggered_at=now, finished_at=now, status='skipped', reason='duplicate_position',
  signal_id='sigSkip', etf_code='510300', side='buy')
con.commit(); con.close()
PY
python3 scripts/check_sim_trade_result.py --repo /tmp/review_e2e --date 20261228 --dry-run
#   实测 → MISSING kind=fill_missing date=20261228 code=510300 level=CRITICAL
#          key=sim_result_fill_missing|20261228|510300 / SIM_RESULT_FAIL ... missing=1
#   对照组: 把 'buy_skipped_duplicate_position' 加入
#   check_sim_trade_result.FAILURE_EVENT_TYPES 后重跑 collect_failure_events+evaluate → ok=True

# 3) 卖出提醒复现(只读函数, 不跑 main/不 notify):
#    check_sell_due_reminder.collect_due('/tmp/review_dup_db/sim.db', 空 steps, '20260119')
#      → [('510300', '20260105')]; 同查询加 buy_fill_id IS NOT NULL → []
#    (fixture: sim_trade_signal sell_due_date=20260119、无 order/fill)
# 4) D1 双执行器复现: 同 signal order 各一条有效买入(executor sim/real, 同 fill_date)
#    → gate.check_no_duplicate_buys: "D1 ... 违反 1 组: ('20260106','510300',2)";
#      同库 v_sim_trade_position 行数=1(R4 合法态, D1 应 0)
# 5) 云上只读 D1-D3:
ssh -4 -i ~/tdsignal.pem ubuntu@122.51.111.173 python3 - <<'PY'
import sqlite3
con=sqlite3.connect("file:/home/ubuntu/code/trade-data/data/sim_trade.db?mode=ro", uri=True)
print(con.execute("SELECT COUNT(*) FROM sim_trade_signal").fetchone()[0])
# 直接跑诊断 §9.1 三条 D1/D2/D3 SQL → 均 []
PY
```

---

## 5. 非阻断建议(按优先级)

1. **P2(展示层)**:角标判据改用 `buy_fill_rule==='backfill_etf_open'`(或 `buy_feasibility_status==='unverified_no_bar'`),顺带让新增导出字段有消费;同时修正设计文档「由 buy_fill_rule/feasibility 提供」的表述(现实现只读 `buy_price_kind`)。或在文档明确「只按 price_kind 判,字段备将来用」并删掉冗余导出(§10.6:删 2 字段/1 判断,省 ~2 行 + 公开 JSON 两键)。
2. **P3(文档/登记同步)**:`sim-trade-trigger-log-design-20261130.md:388` skipped 枚举补 `duplicate_position`;`:722-734` §11.4 补第五层或修正闸门 docstring 的引用;`test_sim_trade_trigger_consistency.py:2` 「四层」→「五层」;`docs/ops/machine-check-registry.md:50` 补 D1-D3 范围、新测试文件与 FAIL 故障形态。
3. **P3(登记格式)**:#451「实施完成待审查」为活跃态,按索引头部约定补 `【关/证据】当前关=④审查关;证据=docs/ops/sim-dup-guard-review-20261227.md`。
4. **P3(语义文档)**:设计文档补两句边界——① settle 回溯补写按「补写时点当前持仓」判遮挡;② `duplicate_position` 的终态保证只在 settle 漏跑补写路径,手动 `buy_fill --date=<历史日>` 仍会按当时条件重判。

---

## 6. 低分项过滤说明(§10.2)

另 3 个 <80 分项已滤(不计入正式 findings):①admin 触发器表 reason 显示英文原码(`duplicate_position`)——全表 reason 均如此,既有风格;②`sim_trade_review.n_open` 把无成交 signal 计入 open——仅 JSON 字段、无前端消费;③`stats["skipped"]` 不含 duplicate skip 计数——`duplicate_skipped` 已单列,无消费方依赖。

---

## 7. 审查元信息

- 审查分支:`feat/sim-dup-guard-review-20261227`(base=`origin/main` `3f61824f2`,只含本报告)
- 审查日期:2026-12-27;只读承诺:未改被审分支任何文件;云上 DB 全程 `mode=ro` 只 SELECT;未触发任何真实外发。

---

## 8. 返修复核(2026-12-27;head `748627b7f` → `9aaa404bc`)

> 本节是第一次审查(结论 FAIL)后的返修复核,**不覆盖** §0-§7 原结论;复核范围仅 `748627b7f..9aaa404bc`(13 文件,+346/−17;守卫本体 `sim_trade_trigger.py` 未改)。复核方式:逐项读实文 + 生产同形状临时库探针(真实 collect/evaluate/gate 函数)+ 原审查 fixture 端到端 + 4 条独立变异 + 定向/受影响面/全量 pytest 独立复跑。

**复核结论:PASS**(P0×1 + P1×2 修复成立;非阻断①~④ 已落地;2 条残余边界,非阻断)。

### 8.1 P0 `check_sim_trade_result` 纳入 skip 事件 — PASS

- 改动:`FAILURE_EVENT_TYPES = ("fill_failed", "limit_pending", "buy_skipped_duplicate_position")`(`scripts/check_sim_trade_result.py:196`),fill_missing 提示文案同步。
- **集合语义独立探针**(直接调生产 `collect_*`/`evaluate`,不采信自述):
  - A) 同日两个 code:510300 有 skip 事件、510500 有 signal 但无成交也无任何事件 → `alerts=[('fill_missing','510500','sim_result_fill_missing|20260106|510500')]`,510300 不报 ⇒ **skip 事件只解释自己的 code,不会把另一笔真缺成交一并压掉**(coordinator 指定场景)。
  - B) 跨日期:前一日 skip 事件不解释次日缺成交(仍报)。
  - C) 残余边界:同 code 同日「旧 signal 被 skip + 新 signal(supersede)无成交」时,code 级归因会把新 signal 的缺成交一并解释(瞬时);该新 signal 会在同/次日 settle 被处理并补事件,属既有 code 级粒度,非永久静默 → 记录残余 R2(非阻断)。
- **原审查 fixture 端到端复跑**:`SIM_RESULT_OK date=20261228 expected=1 signals=1 fills=0 sell_date=20261228 sells_expected=0 sells_fills=0 as_of=live` / `RC=0`,无 `sim_result_fill_missing`。
- **变异**:集合回退为 `("fill_failed","limit_pending")` → 新增 2 用例红(`test_duplicate_position_skip_not_reported_missing` / `test_repeated_skip_days_each_no_alert`);复原后绿。

### 8.2 P1 `check_sell_due_reminder` — PASS(附反向残余)

- 改动:`_from_ledger` 加 `buy_fill_id IS NOT NULL`(`:63-69`);新增 `_unfilled_due_codes`(`:76-97`),`collect_due`(`:120-141`)对 steps 卖出行按「到期日无真实买入」交叉排除。
- **反向误报风险核(coordinator 指定)**:「真持仓但 `buy_fill_id` 为 NULL」在视图语义下**结构上不成立**——有效买入成交存在时 `buy_fill_id` 必非空(supersede 链只留一条有效;构造 supersede 链实测视图取最新有效 fill,`buy_fill_id` 非空)。探针混合三态:510300(被 skip、无买入)排除 / 510500(真持仓)保留 / 159999(账本无记录、仅 steps)保留;DB 缺失时 steps 源全保留(fail-open 宁可提醒)⇒ 账本口径内反向误排除=0。
- **残余 R1(非阻断)**:同 code 同到期日,若「真实执行链有持仓但不在 sim 账本」且「sim 侧同标的信号未买入」,steps 卖出行会被交叉排除 → 可能漏一条 14:50 提醒(真实链 14:58 的卖出行仍会执行,提醒非唯一安全网)。建议后续按 steps 自身同 `date+etf` 的 seq1 买出行状态(`done`=真买到→保留)做更精确交叉核对;当前按账本推断是近似。
- **变异**:去掉 `buy_fill_id` 过滤 → 新增 2 用例红(`test_duplicate_position_skip_not_reminded` / `test_skipped_vs_real_mixed_only_real_reminded`)。

### 8.3 P1 D1 active executor — PASS

- 改动:D1 JOIN `v_sim_signal_executor` + `COALESCE(f.executor,'sim')=e.executor`(`:173-174`)。
- **双向独立探针(7 组)**:同 signal sim+real → 不 FAIL;两 signal 同 sim → FAIL;两 signal 均 legacy NULL → FAIL(`COALESCE`→sim,legacy 兼容);单 legacy NULL → 不 FAIL;sim signal + real signal 同日同 ETF → FAIL(跨执行器真重复);同 signal 两单 → FAIL;legacy + real 同 signal → 不 FAIL(与视图 active executor 同口径)。两 signal 场景 D2 同时报属设计。
- **变异**:去掉 JOIN/过滤 → `test_d1_dual_executor_same_signal_not_fail` 红;真重复用例保持绿(不误伤)。

### 8.4 非阻断① 角标判据 — PASS

- `ops.js` 顶层纯函数 `isOpenFallbackFillRule`(`:8-10`)只判 `buy_fill_rule==='backfill_etf_open'`;`isOpenFallbackPos`(`:1028`)复用;legacy 分支不变。
- node 单测 7/7:backfill true / open_0930 false / legacy false / 常规时点 false / 空对象·undefined·null false / 判据来源与 export 字段存在断言。
- wrapper `scripts/tests/test_ops_open_fallback_badge_20261227.py` 被 pytest 收集(1 collected),CI `quality-gate-static` job 同 job 有 `actions/setup-node@v4 lts/*`(`ci.yml:118-120`)与 `python3 -m pytest -q -rf scripts/tests/`(`:226`)⇒ 真在 CI 跑,非摆设(且仓库已有 node --test wrapper 先例)。
- **变异**:判据回退 `buy_price_kind==='open'` → wrapper 红;`node --check static-site/admin/ops.js` OK。

### 8.5 非阻断②③④ — PASS

- log-design §4.5 skipped 枚举补 `duplicate_position`(`:388`);§11.4 ⑤=D1-D3、⑥=非零退出(`:733-736`);测试 docstring 改「五层」。
- `machine-check-registry.md:50` 已补 D1-D3 范围/active executor 过滤/新测试文件/故障形态。
- 设计文档补 settle 回溯与手动重跑两条边界(`:126`),角标判据改 `fill_rule`(`:267`)。
- pending `#451` 行尾已补 `【关/证据】当前关=④审查关;证据=docs/ops/sim-dup-guard-review-20261227.md`。

### 8.6 独立复跑(原样末行,L56)

- 定向(5 文件 57 用例)passed;受影响面(25 文件 314 用例)passed;`test_364_work_budget` 单独 34 passed;全量跑中亦未红(gzip 用例组无失败),无需顺序依赖判别。
- 全量 pytest(同一 worktree @9aaa404bc):`7348 passed, 7 skipped, 1 warning, 176 subtests passed in 1134.80s (0:18:54)`(exit 0)
- 收集数 7355 = 7348 + 7,与独立复跑末行自洽。实施方 commit message 写「7347 passed 7 skipped」= 7354,比当前收集少 1(疑其全量跑在最后一条用例加入前);以本独立复跑原样末行为准,全绿成立,计数表述 1 条差异属 L56 诚实性小瑕疵(不影响绿,建议 commit/报告口径按原样末行更正)。

### 8.7 残余与低分 —(见下)

- 残余 R1:卖出提醒跨链漏提醒 edge(P3,§8.2)。
- 残余 R2:同 code 同日 supersede 场景瞬时抑制(P3,§8.1 C,settle 自愈)。
- 低分(<80)已滤:①`_unfilled_due_codes` 的 `except sqlite3.Error: return set()` 静默兜底(前序 `_from_ledger` 会先抛,基本不可达;方向=宁可提醒);②admin 原因列英文原码(既有风格);③`sim_trade_review.n_open` 含无成交行(无消费方)。

### 8.8 复核结论

**PASS**。P0/P1×2 均经独立探针 + 变异验证成立;非阻断①~④ 实文核对通过;全量 pytest 独立复跑绿。可进入主控 §0 上线验证与 merge 流程;2 条残余边界建议登记后续处理(非阻断)。
