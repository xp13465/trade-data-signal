# 调研报告:最近有买入信号,仿真交易为何没买入(2026-12-22)

## 用户问题
「最近应该是有购买的信号吧?怎么仿真交易没购买了?」——信号在、仿真没买,卡在哪一层。

## 一句话结论
**信号层确实每天都有买入信号(用户没记错),但 12-03 起连续 13 个交易日,买入信号候选全部被「未入样宇宙(无跟踪分)」和「AI 降亏过滤(熊市 special)」筛光,仿真计划(nextday_plan.json)天天为空——仿真链自身健康、timer 全跑、无故障;另发现一个边界案例:12-16 美股 us_spx 信号凌晨才落库(晚于当日 22:30 计划生成),次日回填确认可买 513650 标普ETF,但仿真不追补,12-17 本可买入却没买。**

## 1. 信号层:最近 5 个交易日买入信号清单(实测)
数据源:云上权威 /home/ubuntu/code/trade-data/data/alerts/alert_ledger.jsonl(邮件台账 subject 行)+ sentiment.db signal_daily

| 日期 | 盘后主邮件买入信号 | 盘中买入信号 |
|---|---|---|
| 12-16 | 辅买×3 布伦特原油/中国10年国债收益率/WTI原油;追买×2 10年国债期货/上证国债指数 | 辅买×2 布伦特/WTI;备买×1 轻工制造;追买×1 上证国债指数 |
| 12-17 | (盘后仅卖) | 追买×3 10年国债ETF/期货/上证国债指数;辅买×1 中华博彩业 |
| 12-18 | 追买×4 10年国债ETF/期货/上证国债指数等 | 辅买×1 中华博彩业;追买×3 含家用电器 |
| 12-21 | 追买×1 10年国债期货 | 主买×1 中国10年国债收益率;追买×6 10年国债ETF/期货 |
| 12-22 | —(今晚生成) | 辅买×2 10年国债ETF/上证50情绪分;追买×1 汽车;主买×1 中华博彩业 |

signal_daily 落库实测(12-16 当前):buy 类 7 个(cgb_10y_future/cgb_idx/g.brent/g.cn10y/g.wti_oil/us_dji/us_spx)。
**结论:买入信号天天有,标的集中在债券/商品/港股/美股类。**

## 2. 仿真交易层:最近成交(实测)
数据源:sqlite file:/home/ubuntu/code/trade-data/data/sim_trade.db?mode=ro(表 sim_trade_signal/order/fill)

- **最近一笔买入成交:2026-12-03**(159103 金融科技ETF汇添富,qty 16500,来自 12-02 信号 buy_backup,exec_mode=quote_at_action 之前的 open 口径)
- **12 月买入 1 笔(12-03);11-24~11-30 买入 5 笔(159213/501019/161032/159086/159795)**——共 6 笔,sim_trade_signal 表全量 6 行(11-23~12-02 信号日)
- **卖出:12-07~12-16 共 6 笔清仓**(sim_trade_order side=sell,最后 12-16 卖 159103),当前持仓 0(positions=[]),已实现合计 +2454.03 元(simtrade.json summary)
- 12-22 早 09:50 buy_fill:signals 0 / orders 0 / fills 0(sim_trade_run_20261222.jsonl)——无单可成交,不是没跑

## 3. 对账定位:逐层卡点(全部有日志/DB 实证)

### 层0 仿真任务本身:健康,无故障
- 云上 timer 全在跑:trade-sim-trade@signal 22:45 / @settle 22:50 / trade-simtrade-export 22:55 / trade-sim-reconcile 23:05 / @buy_fill 09:50 / @sell_order 14:55 / fill-watch 15 分钟一跑(systemctl list-timers 实测)
- 12-21 各阶段 jsonl 全部正常执行(signal rows=0 因计划空,不是没跑)

### 层1 信号→仿真候选(nextday_plan):**主卡点,12-03 起连续 13 个交易日计划全空**
nextday_plan_generator.py(trade-data-signal/scripts,行 6/24/145)复用首页 AI 建议同一条链:buy 类信号 → 入样宇宙(信号须有跟踪 ETF 且 track_score 非 None)→ AI 降亏过滤 → K=1 保留 top1。

云上 nextday_plan_launchd.log 逐日实测(每日 22:30 运行):
- 12-03: 未入样 1 | 12-04: 未入样 2+降亏 1 | 12-07: 1+1 | 12-08: 3 | 12-09: 2 | 12-10: 2 | 12-11: 降亏 2 | 12-14: 3+3 | 12-15: 7+1 | 12-16: 5 | 12-17: 3 | 12-18: 3+1 | 12-21: 5+2 —— **每天 empty,合计未入样 37 个 + 降亏剔除 11 个**
- 未入样标的全是:10年国债ETF(cgb_10y_etf,其 etf 511260 存在但 track_score=None,债券 ETF 不在评分体系)/10年国债期货/cgb_idx/上证国债(g.cn10y)/布伦特/WTI/中华博彩业/恒生小盘(hk_hsmbi/cesg10)——**「有信号有 ETF」≠「入样」,入样要求有跟踪分**
- 被降亏剔除的入样标的全是 buy_special 熊市类:sz50 上证50、sw_801110/801120/801170(申万行业)、gz_399396/399807/399995、csi_399995,ai_filters=[excludeSpecialBear, legacyMa60Special, excludeSpecialBearCyb(部分含 excludeTierNone)],cyb_tier=「熊市·主跌」(overview.json 12-22 sw_801880 实测 ai_macro.hit=true)
- **对照 11-24~12-03:信号是 buy_aux/buy/buy_backup 类(A股行业 ETF:机器人/军工LOF/煤炭LOF/金融科技/智能汽车),入样且过降亏 → 正常买入 6 笔**。12 月中旬信号结构漂移到债券/商品/美股/熊市special → 全被筛。**这是过滤体系按设计工作,不是链路 bug**

### 层2 候选→下单→成交:无卡点(层1 已空,无单可下)
- sim_trade_trigger.py signal 阶段(sim_trade_trigger.py:425-436)只读当日 nextday_plan.json,plan 空则 rows=0
- 12-22 早 buy_fill 0 单 0 成交;当前持仓 0 也无卖出

### 层3 dedup/可成交性判定:无卡点(没有走到这一层的机会)

### 补充:12-16 us_spx「晚到信号」边界案例(真实缺陷,一例)
- 12-16 22:30 生成 12-17 计划时:signal_daily 12-16 = 8 信号(排除 s.*),**无任何 us_**(美股数据 12-17 凌晨才回来落库,晚于 22:30 定格)→ 5 个 buy 候选全未入样 → empty
- 12-17 22:30 回填段重演 12-16(此时 us_spx/us_dji 已落库):「当日买入信号通过降亏候选=2,K=1 保留信号=['us_spx|buy_aux|513650 ts=54.3']」→ 写入 auto_trade_steps.json「回填补历史持仓卖出行 513650 标普500ETF南方 buy_date=20261217」(该文件现有 12-17 四行 buy 513650,backfilled=true)
- **但 buy_date=20261217 已过 09:50 执行时点,且仿真链只消费当日 nextday_plan.json、不消费回填的 auto_trade_steps,无晚到追补机制 → 12-17 本可买 513650 标普ETF,没买**
- 12-18/12-21 回填重演均「幂等跳过 buy_date=20261217(已在表且 etf_code/track_score 一致)」——auto_trade_steps 有行、sim_trade_signal 无行,两条链分叉

## 4. 直接回答用户
- **信号在**:12-16~12-22 每天都有买入信号(邮件/首页信号视图天天有,用户没记错)
- **但最近的买入信号全不在仿真的可买宇宙里**:仿真(A 模式)= 首页 AI 建议口径(K=1 top1),要求「有跟踪分(入样)」+「过 AI 降亏过滤」;最近的信号全是国债/原油/港股/美股类(无跟踪分,37 个)和熊市 special 类(被降亏过滤,11 个),12-03 起连续 13 个交易日零候选 → 仿真天天计划空、零买入
- **仿真链路没坏**:timer 全跑、六阶段正常执行、11-24~12-03 的 6 笔买入和 12-07~12-16 的 6 笔卖出都正常,当前空仓
- **唯一漏买**:12-16 的 us_spx 信号(513650 标普ETF)因美股信号晚到错过了当日定格,事后回填确认可买但仿真不追补

## 5. 修复建议(建议层,未实施;按 §5.7 需拍板后才成方案)
1. **可观测性(建议,低风险)**:nextday_plan 空计划时把 empty_detail(「未入样 N 个;被 AI 降亏过滤剔除 N 个」)透出到邮件/首页,用户不用猜「为什么有信号没买」——本次用户困惑即因空计划原因只在 JSON 里
2. **晚到信号追补(建议,需用户拍板方向性分叉)**:美股 T 日信号 T+1 早才落库,若要买,需 sim_trade_trigger signal 阶段增加「T-1 晚到信号追认」(buy_date=当日 的 auto_trade_steps 回填行在 09:50 前入账);涉及「T 日 22:30 定格」契约变更与 sim_trade_backfill「防回填压 live」边界,须单独设计
3. **熊市零买入策略(建议,需用户拍板)**:连续 13 交易日零买入是降亏过滤在「熊市·主跌」状态的设计结果;若觉得太保守是调参议题,不是故障

## 已验证方法/数据源清单
- 云上权威 DB:trade-data/data/sim_trade.db(signal/order/fill 三表全量)、sentiment.db signal_daily(12-16/12-22 行)
- 云上日志:nextday_plan_launchd.log(1.2MB,逐日段 12352/12484/12501/12656/12774/12799 行)、sim_trade_run_2026122{1,2}.jsonl、simtrade_export.log
- 产物层:static-site/data/nextday_plan.json(12-21 246B empty)、auto_trade_steps.json(196 行,12-17 四行 513650 backfilled)、overview.json(12-22 10:36 盘中版 ai_macro)、simtrade.json(持仓 0/summary)
- 邮件台账:data/alerts/alert_ledger.jsonl [买卖点信号] 行(12-16~12-22)
- systemd:trade-sim-* 七个 timer 实测在跑;unit ExecStart 确认 sim_trade_trigger --stage signal 读 --data-dir 的 nextday_plan.json
- 未验证:今晚 12-22 22:30 生成的 12-23 计划(未来事件);美股信号落库的确切 cron 时点(推断为凌晨美股收盘数据回来后,依据=12-16 22:30 时 signal_daily 无 us_*、12-17 22:30 已有,中间仅隔一夜)
