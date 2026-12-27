# #458 同 ETF 累计买入上限 2 万 — 审查报告(2026-12-28)

- **审查对象**:分支 `feat/etf-cap-rule-20261227` commit `27368eb1e`,base=`79709c3b4`
- **审查者**:reviewer agent(独立 fresh context,影响面视角,六道关④)
- **结论**:**PASS**(1 个 P1 口径分叉——当前生产形态不可触发,建议修复排入下批,不阻断本分支;3 个 P2 留档)
- **改动范围实测复核**:`git diff 79709c3b4..27368eb1e --stat` = 13 文件 +303/-84,与派单描述一致,另含 `scripts/check_sim_trade_result.py`(注释同步)与 `scripts/sim_trade_db.py`(TRIGGER_REASONS 注释同步),均为消费方口径同步,无逻辑变更

---

## 1. 分级发现

### P1-1 sim↔exec 口径分叉:无既有持仓时单笔金额 > cap,sim 放行、exec 拒单【实测】

- **trace**:`scripts/sim_trade_trigger.py` `_duplicate_buy_blocker` 拦截条件 `if row and held + incoming > float(cap) + 1e-9:` —— `row` 是「该 ETF 有任一未平仓持仓(排除本信号)」;`row` 为 None 时整个条件短路,单笔 3 万在**零持仓**下放行。`scripts/exec_risk.py` `check_no_open_position`(:148)无此短路,`held(0)+incoming(30000) > 20000` 即拒。
- **linkage**:不满足 —— 用户拍板「上限 2 万,超过才跳过」+ commit message 自称「仿真账本与实盘执行链同口径」;单笔超 2 万属于「超过」,sim 侧未跳过,且与 exec 侧相反。
- **实测证据**(两侧对照):
  - sim 侧(临时用例,复用 `scripts/tests/test_sim_trade_dup_guard_20261227.py` 的 `_make_env`/`_run_buy` fixture 直调 blocker):`trig._duplicate_buy_blocker(con, "510300", "sigNew", "20260106", 30000, cap=20000.0)` → **返回 None(放行)**;对照有持仓 1 万时同输入 → 返回 `(sigA, "...累计买入 10000.00 元 + 本笔 30000 元 > 单 ETF 上限 20000 元...", 10000.0, 20000.0, 30000.0)`(拦,正确)。
  - exec 侧:`check_no_open_position([], '159915', incoming_amount=30000)` → **拒**(reason 含「已有未平仓累计买入 0.00 元 + 本笔 30000.00 元 > 单 ETF 上限 20000 元」);单笔 2 万(=cap)→ 放行(边界正确)。
- **实际风险**:当前生产形态**不可触发**——单笔金额恒 1 万(`scripts/nextday_plan_generator.py:141` `BUY_AMOUNT = 10000`,每档 1 万;`sim_trade_trigger.py` amount 从 plan 条目取,缺省 1 万)。触发前提=未来单档金额上调超 2 万或手写 signal amount>2 万。
- **建议修法**:sim 侧把超限判定与 `row` 解耦(`held + incoming > cap` 独立判;无持仓时 blocked_by 可为空),与 exec 同式;低风险小改,可排下批。
- **置信度**:100(两侧均直调实测)。

### P2-1 exec 侧 `cost_price=0.0` 时 fail-open:held 被算成 0 且跳过 market_value 兜底【代码路径实读】

- **trace**:`scripts/exec_risk.py:137-141` —— `cost = _position_cost_price(pos); if cost is not None: held += amount*cost; continue`。券商回报成本价为 `0.0`(非 None)时 `0.0 is not None` 为真 → `held += 0`,且 `continue` 跳过 market_value → held 低估为 0 → 上限判定放行。
- **linkage**:不满足(fail-closed 设计意图漏一角)。
- **证据**:代码路径实读;真实回报解析链 `scripts/broker/easytrader_client.py:598` `cost_price=_as_float(_first(row, "cost_price", "成本价", "cost"))` —— `_as_float` 缺失键返回 None(→ market_value 兜底 → 双缺 fail-closed 拒,**已实测 fail-closed 分支真闭**:变异 3 废掉 unknown 分支后 `test_no_open_position_missing_cost_fail_closed` 红)。但值存在且为 0(如 `"0.000"`)会解析成 `0.0` 走上述 fail-open 路径。
- **实际风险**:ETF 持仓成本价为 0 的回报形态罕见;mock 侧 `scripts/broker/mock_client.py` 初始 cost_price=0.0 但买入成交后 `_apply_buy_fill` 更新为真实摊薄成本,不会停 0。
- **建议**:`cost is not None and cost > 0` 才用,否则按缺失走 market_value/unknown fail-closed。一行小改。
- **置信度**:80(代码路径确定;真实券商 0 成本回报未实测到)。

### P2-2 文档残留:日志设计文档 reason 释义表仍是 #451 旧口径【grep 实测】

- **trace**:`docs/auto-trade/sim-trade-trigger-log-design-20261130.md:388` —— `duplicate_position`(同 ETF 已有未平仓/当日已买,不重复建仓 #451)。#458 后「已有未平仓就拦」不再成立(1 万可加仓)。本批改动文件清单未含此文档。
- **linkage**:不满足(§22 文档口径一致性;运维按此表排障会误判)。
- **command**:`grep -n "不重复建仓" docs/auto-trade/sim-trade-trigger-log-design-20261130.md` → :388 命中。
- **处置**:一句话改为「同 ETF 未平仓累计买入超上限(默认 2 万)/当日已买」。非阻断。
- **置信度**:100(grep 实测;严重度低故 P2)。

### P2-3 `cap` 显式配 0 的语义:两侧一致地回退默认 2 万(0 无法表达「全拦」)【代码实读+一致性核对】

- **trace**:sim 侧 `_etf_open_cap(args)`:`float(cap) if cap else ETF_OPEN_CAP`(0 为 falsy 回退);exec 侧 `float(config.get("etf_open_cap") or ETF_OPEN_CAP)`(`nextday_exec.py:686`)。负数(-1)两侧都 truthy 生效 → 恒拒(fail-closed 方向,安全)。**两侧行为一致**,但「显式配 0」被静默改默认,无告警。
- **linkage**:uncertain(拍板未定义 0 语义)。
- **置信度**:85;风险极低,留档备查。

### 低分项(<80)已滤:2 项

测试文件末尾缺换行符(nitpick);sim 侧 `--etf-open-cap` CLI 覆盖无测试(exec 侧配置覆盖有 `test_config_etf_open_cap_default_override_and_invalid`),行为由 argparse type=float 保证(风格级)。

---

## 2. sim↔exec 一致性表(逐项)

| 维度 | sim(sim_trade_trigger) | exec(exec_risk/nextday_exec) | 结论 |
|---|---|---|---|
| cap 默认值 | `ETF_OPEN_CAP=20000.0`(:83) | `exec_risk.ETF_OPEN_CAP=20000.0` + `DEFAULT_CONFIG["etf_open_cap"]` | **一致**(同值同注释出处) |
| cap 覆盖方式 | CLI `--etf-open-cap`(type=float) | `auto_exec.json` `etf_open_cap`(数值白名单:字符串→ConfigError exit 2,实测 `test_config_...invalid`) | 方式不同(sim=CLI / exec=配置),均支持;0 值两侧一致回退默认,负数两侧一致生效全拒 |
| held 金额口径 | Σ(委托买入金额 `p.amount`,缺则成交 `f.gross`),不含费/滑点 | Σ(份额×`cost_price` 摊薄成本),缺则 `market_value` 兜底,双缺 fail-closed 拒 | **近似同义**:sim=计划金额整 1 万,exec=摊薄成本(≈9997.74,费差 <10 元);距 2 万门槛远,不产生边界翻转 |
| incoming 口径 | `s["amount"] or 10000` | `amount or notional`(notional=昨收×floor 份额 ≤ amount,取 amount 为保守高估) | **等价**(amount 恒有值,1 万) |
| 无持仓+单笔>cap | **放行**(row=None 短路) | **拒**(直调实测) | **分叉 → P1-1** |
| 当日已买(不同信号) | 拦(②分支,事件/终态) | 无独立检查;由 plan 生成器按 etf_code 去重(`nextday_plan_generator.py:53`)+ place 幂等键 `(today,etf,seq)` 结构性保证同日同 ETF 第二笔不可达 | **实质一致**(显式 vs 结构) |
| 边界相等(2万=cap) | 放行(20000 > 20000+1e-9 为 False) | 放行(实测) | **一致** |
| 浮点容差 | cap+1e-9 | cap+1e-9 | **一致** |
| K>1 档位 | 每档不同标的(plan 按 etf_code 去重),每档 1 万,跨日同 ETF 累计同 2 万规则 | 同 plan,K 档各独立委托 | **一致同构**(无专门 K>1 cap 用例,推理) |
| fail-closed(数据缺失) | `COALESCE(p.amount, f.gross, 0)`+JOIN fill —— amount 恒有值、fill 行随 buy_fill_id 必在(append-only 账本),缺数据形态不可达 | cost/market 双缺 → 拒(实测 fail-closed 分支) | 各自安全 |
| 事件/reason | `buy_skipped_duplicate_position` + reason `duplicate_position` + payload 增 held_amount/cap/incoming | RiskDecision rule=`duplicate_position`,reason 文案含 held/incoming/上限 | **一致**(名称不变,消费方零改名) |

## 3. 实施方自报偏离(provisional 计入)的独立判断

派单转述「自己信号当日的临时仓(provisional)计入累计」;**代码实际是「排除本 signal 自己(`p.signal_id<>?`),计入其他信号的 provisional」**(注释边界④⑤)。独立判定:

- **排除自己是正确的**:同信号重跑必须走 confirmed 幂等/异价 supersede,若把自己的 provisional 计入 held,重跑会被自己的仓位拦死 → 破坏幂等(既有测试 `test_same_signal_rerun_not_dup_skipped` 守住此语义)。
- **计入他人 provisional 方向保守(高估 held)、无漏拦**:provisional=09:50 已真实成交、待 22:50 复核;复核是追加 confirmed 并 supersede 旧行(异价修正),不存在「复核否决后仓位消失」形态 → 不会出现「算过它导致后续永远误拦」;反向若不计入,settle 延迟期间上限漏计 → 真实风险。取舍合理。
- **实测**:`test_provisional_other_signal_counts_toward_cap`(不跑 settle,两笔 provisional 后第三笔按 held=2 万被挡)覆盖此口径。
- 派单转述与代码的出入属转述不精确,代码与测试一致、语义正确,不构成 finding。

## 4. 回归面(改动影响的老功能)——全部实测 PASS

| 消费方 | 消费方式 | 兼容性结论 |
|---|---|---|
| `scripts/check_sim_trade_result.py` FAILURE_EVENT_TYPES | 按事件名 `buy_skipped_duplicate_position` 归「合法终态跳过」(本批仅改注释) | 事件名不变 → 兼容;payload 取键用 `.get`,新增 held_amount/cap/incoming 不破坏 |
| `scripts/check_sell_due_reminder.py`(卖出提醒) | `buy_fill_id IS NOT NULL` 过滤真实持仓(:63-69) | 新规则第二笔有 fill → 正确进入到期提醒;跳过的无 fill → 正确排除 |
| `scripts/check_sim_trade_trigger_consistency.py`(D1-D3 看门狗,挂 export→R2 发布链) | ⑤ 只查**同日**同 ETF 多笔/同 exec_date 同 ETF 多 signal | 跨日加仓(2 万内)非「同日」形态 → 不误报;159059 存量跨日两笔同样不报(与 #451 时一致) |
| `scripts/sim_trade_db.py` TRIGGER_REASONS | reason 白名单 | `duplicate_position` 在列(仅注释更新) |
| `static-site/admin/ops.js`(admin 持仓页) | 同标的多笔说明文案 + 新上限说明 | 已同步(diff);admin 页无 `?v=` 指纹机制、不进 build_min → 无需 bump |
| `scripts/export_sim_trade.py` → simtrade.json → ops 页 | positions 输出 | 未动;同标的多笔形态 #451 时已支持 |

**测试实测**(被审 commit 检出后直接跑):主 3 文件 96 passed;消费方 35 passed;nextday/sim 全家桶回归 106 passed(`test_411_late_signal_exec` / `test_426_exec_day_unfilled` / `test_nextday_exec_batch3b` / `test_nextday_exec_events` / `test_nextday_exec_realprice` / `test_nextday_reconcile` / `test_export_sim_trade`)。commit message 自称全量 7355 passed 未独立复跑(审查以 targeted 为主,全量归 CI 门禁)。

## 5. 研究报告复现(§10.7 证据用例真跑)

- 脚本在另一分支 `feat/same-etf-signal-research-20261228`(本分支无;`git show` 导出 1104 行自包含脚本)+ 数据快照 `/tmp/same-etf-research/cloud-data`(仍在位)。
- **真跑**:`python3 <脚本> --data-dir /tmp/same-etf-research/cloud-data --calendar data/trade_dates.txt --phase all --assert-baseline` →
  - `[基线断言 PASS] A=+150,110.7972 / G=+128,590.6214`(与报告 §1.3 逐位一致);`backtest_generated_at=2026-12-27 16:45`(与报告快照同时点,无漂移)。
  - D 上限2万 vs B 一律跳过:A 模式 131,692.4 − 92,616.8 = **+39,075.6**(报告 +39,076);G 模式 128,529.0 − 95,077.5 = **+33,451.5**(报告 +33,451);D2 单 ETF 暴露 maxETF=20000/share=20.0%。
- 结论:**支撑「方案 D 上限 2 万」的核心数字全部可复现**,报告无假数。

## 6. 边界完整性独立复核(§10.8 对账)

**我独立推的边界清单**(未先看实施方):输入域(amount 空/0、cap 0/负/字符串、cost_price 0/None、单笔>cap 无持仓)、状态组合(零仓/1 万/2 万顶格/存量超 2 万/provisional/已平再买/估值标记)、时序(同日两信号/跨日加仓/同信号重跑/settle 漏跑多信号/终态)、上下游(6 消费方全查)、极端值(浮点容差/K>1)、回退路径(CLI/配置回退/fail-closed)、并发重入。

| 分类 | 条目 |
|---|---|
| 两边都有(核过判定合理) | 幂等重跑/1 万加仓/2 万第三笔拦/当日第二信号拦/provisional 计入/settle 同守+终态/不同 ETF 独立/backfill 同守/存量保留/金额不含费/已卖不计 |
| 实施方有我没有 | (无) |
| **差集(我有他没有)** | ① 无持仓+单笔>cap 分叉 → **P1-1**;② cost_price=0 fail-open → P2-1;③ cap=0 语义 → P2-3;④ K>1 与 cap 交互(同构,无专门用例,推理留档);⑤ 存量 159059 held=2 万顶格 → 新信号全拦(设计内,向用户明示) |

差集处置:①②③进 finding 清单;④留档推理;⑤属用户拍板设计内行为(「超过才跳过」),**需主控向用户明示**:159059 存量两笔(12-23/12-25 各 1 万)已顶满 2 万,上线后该标的新信号将全部跳过(payload 带 held_amount=20000)。

## 7. 变异测试(判别力关,尺子验证行)

| 变异 | 改动 | 结果 |
|---|---|---|
| 1 | sim `ETF_OPEN_CAP=20000.0→1.0` | 主测试 **3 failed**(`test_cap_allows_second_buy_then_blocks_third` / `test_provisional_other_signal_counts_toward_cap` / `test_settle_backfill_guarded_and_terminal`)→ 还原后绿 |
| 2 | exec `held+incoming > cap+1e-9` → `> cap*10+1e-9` | **2 failed**(exceed_cap / market_value_fallback)→ 还原后绿 |
| 3 | exec `if unknown is not None:` → `if False and ...`(废 fail-closed) | **1 failed**(`test_no_open_position_missing_cost_fail_closed`)→ 还原后绿 |

**尺子验证行**(§10.0):本审查探针=pytest 既有套件 + 2 个直调 blocker/check 的临时用例(输入=测试 fixture 构造的真实账本结构,属单元测试合法形态;生产侧真实样本=云上 sim_trade.db,本机无副本且 ssh 密钥 Permission denied **未取到云端实测**,存量 159059 形态取自 #451 审计文档锚点 `docs/ops/sim-159059-dup-diagnosis-20261227.md:29-33`,为当时云上生产实测记录);判别力=3 次变异全部先红后绿;fail-closed/边界分叉均以直调实测补强(非纯推理)。

## 8. 实测/推理标注汇总

- **实测**(带命令):三条测试批(96/35/106 passed)、三次变异(先红后绿)、exec 单笔 3 万拒/2 万放行直调、sim blocker 无持仓 3 万放行/有持仓 3 万拦直调、报告复现(assert-baseline PASS + 两差值逐位)、grep 消费方/残留(命令在各节)。
- **推理**(标注依据):amount 恒 1 万的生产形态(BUY_AMOUNT 常量 + 入库链)、K>1 与 cap 同构、cost_price=0 发生概率、easytrader 0 成本回报形态。
- **未取到**:云上生产 DB 直查(ssh 密钥 Permission denied;存量形态以 #451 审计文档为锚)。

## 9. 处置建议

1. **本分支可过**(PASS):P1-1 当前不可触发,不构成上线风险;P2 三项均为留档/一句话修复。
2. P1-1 + P2-1 建议合并为一个小修批次(sim 侧去掉 row 短路;exec 侧 cost<=0 视为缺失),P2-2 文档一句话,可随下批顺带。
3. **向用户明示**:159059 存量两笔已顶满 2 万上限,该标的后续新信号将全部按 duplicate_position 跳过(设计内)。


---

# 复审段:#458 修复增量审查(2026-12-28,第二轮独立 reviewer)

- **审查对象**:本分支增量 `7ffa6855a→f15c16a59`(diff 6 文件 +70/-10:sim_trade_trigger.py / exec_risk.py / 2 测试文件 / 2 文档),复审上一轮 1 P1 + 2 P2 的修复
- **结论**:**PASS**(4/4 项修复正确且实测验真;边界独立复核差集 3 条全部处置无缺陷;0 个 ≥80 分新 finding;另 2 个 <80 低分项已滤)

## R1 逐项修复验证(全部实测)

### P1-1 sim 侧零持仓单笔超 cap 修复 PASS

- **代码**:`scripts/sim_trade_trigger.py` 拦截条件 `if held + incoming > float(cap) + 1e-9:` 与 row 解耦,row 仅用于文案(blocked_by / held_note);held 查询 SQL(`signal_id<>?` 排除自己)未动。
- **直调实测 9 断言**(复用测试 fixture 建真实账本,其中一笔经 run_buy_fill 实跑产生 1 万持仓):零持仓+3万→拦(blocked_by=None / held=0 / cap=20000 / incoming=30000,文案「当前无其他未平仓持仓, 单笔即超上限」)/ 零持仓+2万=cap→放行 / 零持仓+1.5万→放行 / 有持仓1万+3万→拦(blocked_by=sigA,「信号日…起累计」旧文案形态保留)/ 同信号重跑(自己持仓不计)+1.5万→放行 / 同信号重跑+单笔3万→拦(排除自己仍超 cap,幂等语义正确)/ 有持仓1万+1万=2万顶格→放行。全部 PASS。
- ①「排除自己」语义未改坏:held/row 两条 SQL 均含 `signal_id<>?` 未动,直调第 7/8 两条断言验证;②零持仓单笔超 cap 确实拦:直调 + 新增测试 `test_zero_position_single_buy_exceeds_cap_blocked` 双证;③有持仓加仓边界不回归:45 批全绿(含 `test_cap_allows_second_buy_then_blocks_third`);④消费方零误判(grep 实证):`blocked_by` 全仓(scripts/ + static-site/admin/)仅 sim_trade_trigger.py:1274/:1990 两处**写入**、零读取;check_sim_trade_result.py 仅 `json.loads(payload).get("etf_code")`(:428)+ LIKE `'"date": "{date}"'`(:417),不碰 detail 文案;check_sell_due_reminder / check_sim_trade_trigger_consistency / ops.js 对 blocked_by/held_amount/incoming 零引用;attempt_key=`duplicate_position:{date}:{code}:{signal_id}`(:1278)与 trigger_id 派生均不含 blocker[0] → None 不影响幂等键。
- **settle 终态闭环(差集补充项,实测)**:构造零持仓+3万被拦信号,实跑 run_settle → buy_backfilled=0、该信号零 order/零 fill——settle 漏跑补写的 NOT EXISTS(`reason='duplicate_position'` 终态排除,:1964-1967)对零持仓形态同样生效,被拦信号不会被 22:50 回头补买。

### P2-1 exec 侧 cost=0 fail-open 修复 PASS

- **直调实测 12 断言**:cost=0+market=20001→拦(走市值)/ cost=0+market=19999→放行 / cost=0+缺market→拒(「无法核」fail-closed)/ cost=0+market=0→拒 / cost=None→拒(既有 fail-closed 回归)/ cost=-5+market=20001→拦(负 cost 不再拉低 held)/ cost=-5+market=-100→拒 / 正常 cost(20025)→拦(回归)/ 零持仓+3万→拒(P1-1 对齐面)/ 零持仓+2万=cap→放行 / 混合持仓 15000+1000=16000→放行 / 15000+6000=21000→拦。全部 PASS。
- **误伤判断**:「cost=0 但 market 正常」形态修复后走市值判定不误伤;mock 初始 seed cost_price=0.0(mock_client.py:268)+ 市值=amount×close(正)同样走市值→正确。新被拒形态仅「cost 非正 + market 缺/≤0」(数据全坏),fail-closed 是设计意图——旧代码该形态 held+=0 静默放行(fail-open)反而是洞。**结论:无误伤面**;字段真实性已对照两客户端源码(easytrader_client.py:598-600 / mock_client.py:342-356,cost_price/market_value 字段实存,Position.market_value 缺失为 None 非 0)。

### P2-2 / P2-3 文档 PASS

- P2-2:doc :388 改为「同 ETF 未平仓累计买入 + 本笔 > 单 ETF 上限 2 万才跳过/当日已买不重买 #458 修订 #451」——与代码口径(sim_trade_trigger.py:315「累计买入金额 + 本笔金额 > cap(默认 2 万)才跳过」)逐字对齐。
- P2-3:pending-features-index.md:744 末列追加「已知边界:cap 显式配 0 无法表达全拦…负数生效恒拒(fail-closed 方向)」留档;与两个回退点代码(sim_trade_trigger.py:308 `float(cap) if cap else ETF_OPEN_CAP` / nextday_exec.py:686 `or ETF_OPEN_CAP`)一致。

## R2 边界完整性独立复核(§10.8 对账)

**独立推导清单**(14 项,先于对账推导):blocked_by=None 下游消费 / attempt_key 幂等键 / settle 终态闭环 / 同信号重跑幂等 / 加仓顶格边界 / 边界相等两侧一致 / cost=0 组合矩阵 / 负 cost / 混合持仓合计 / D1-D3 方向性 / 文案 LIKE 匹配 / fixture amount 默认值 / mock seed 形态 / easytrader 字段缺失形态。

| 分类 | 条目 |
|---|---|
| 两边都有 | 拦截解耦、blocked_by=None+消费方零改动、cost 0/负按缺失、market≤0 fail-closed、doc/pending-index、45/240 回归、变异×2 |
| 实施方有我没有 | (无) |
| **差集(我有他没有)** | ① attempt_key/trigger_id 不依赖 blocker[0](实施方未声明)→代码实证 :1278;② settle 终态对零持仓形态闭环(新增测试只覆盖 buy 阶段)→**实测补验 PASS**;③ 混合持仓(一笔 cost=0 一笔正常)合计→直调 2 断言 PASS;④ D1-D3 方向性(被拦信号无 fill→D1 触发面只减不增;D2 按 signal 行判与 fill 无关)→代码读确认 |

差集处置:①④代码实证免测;②实测补验通过(P3 建议补 settle 段零持仓断言,不阻断);③直调补测通过。**差集内无缺陷,无未覆盖项需上报主控**。

## R3 变异复跑(判别力关)

| 变异 | 结果 |
|---|---|
| 恢复 row 短路 `if row and held+incoming>cap` | test_zero_position_single_buy_exceeds_cap_blocked **1 failed**(15 passed)→还原绿,与实施方自报一致 |
| exec 去掉 `and float(cost)>0` | zero_cost_price_falls_back + zero_cost_and_nonpositive **2 failed**(27 passed)→还原绿,与实施方自报一致 |

## R4 回归复跑数字(本机实测)

- dup_guard + exec_risk 全跑:**45 passed**(16+29)
- 全家桶 9 文件(411/426/nextday_exec/batch3b/events/realprice/export/trigger_consistency/trigger_log):**156 passed**
- nextday_reconcile + sell_due_reminder(+batch3b):**56 passed**
- sim 结果检查 2 文件(sim_sell_result_check / sim_trade_result_check):**61 passed**
- 合计 **318 用例全绿** + 直调 22 断言(9 sim + 12 exec + settle 终态组)全 PASS

## R5 尺子验证行(§10.0)

- 探针=pytest 既有套件 + 直调 python 脚本;blocker 直调输入=测试 fixture 建的真实 sim.db 且其中一笔经 run_buy_fill 实跑产生持仓(非人工构造 SQL);exec 直调输入=人工构造 Position dict,但字段形态已对照 easytrader/mock 两客户端源码逐字段确认真实存在(security/amount/cost_price/market_value),非虚构字段;判别力=2 次变异先红后绿(证据 R3);全程 static-only(只读 diff/源码/pytest/临时探针,未 exec 生产脚本、未触生产数据、无真实外发)。

## R6 低分项(<80 已滤,2 项)

1. 新增零持仓用例未覆盖 settle 阶段终态断言(代码路径确定 + 本复审已实测闭环,P3 建议不阻断,置信 50)
2. doc :388 写死「2 万」而 cap 可经 --etf-open-cap 覆盖(默认值释义,风格级,置信 25)

## 复审结论

**PASS**:4/4 修复项正确;本机复跑 318 用例 + 22 直调断言全绿,变异 1+2 failed 判别力与实施方自报完全吻合;差集 3 条全部处置、无新增 ≥80 分 finding。分支可交主控走 merge 流程;159059 存量顶格 2 万新信号全跳过(设计内)的用户明示义务沿用上一轮报告 §9。
