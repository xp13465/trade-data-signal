# P1-2 kelly_coverage severe 断档人工核验报告(researcher,2026-12-20)

残留后台任务:无(全程同步命令,每条 ≤90s)。

## 一句话结论
**真有信号、非链路故障、已自愈、无需补数**——20261216|us_dji|buy 信号真实存在,断档根因=冻结 ETF 513400(鹏华道琼斯,QDII)20261217 的 accum_nav(累计净值)按 T+2 节奏迟至 12-19 才入库,KELLY_BUY_NEXTDAY 次日开盘重定价拿不到价 → backtest 无法入账;净值入库后 12-19(周六)17:50 update-all 重算即自愈,本地+R2 线上均已含该笔交易(44 组合,buy_price=1.173951)。severe 是按设计的「第二日升级」,非误报也非真断档事故。

## Q1 断档缺的是什么
- 信号源:**不缺**。云上权威库 sentiment.db signal_daily 实测有行:('20261216','us_dji','buy')(SELECT 全量列出,窗口内 buy 系 29 条中 us_dji 唯一 buy 主信号)。
- 冻结表:**不缺**。诊断文件 exact_freeze_key_present=true,observed key=20261216|us_dji|buy,冻结 ETF=513400。
- 行情:**open/close 有**(20261217 open=1.199/close=1.2 在 etf_daily),**唯独 12-17 的 accum_nav 缺**——诊断文件原文「original_detector_reason: 缺次日(20261217) accum_nav: 513400 道琼斯ETF鹏华(KELLY_BUY_NEXTDAY 次日开盘重定价失败)」,且内嵌 frozen_price_observations.window_next_day 显示当时 accum_nav=null。
- 下游产物:signal_kelly_trades.json 在 12-17~12-19 检查时点无该键交易;**现已含**(见 Q4)。
→ 缺的既不是信号也不是冻结,是 **QDII 净值披露延迟导致「次日开盘重定价」前置数据不齐**。

## Q2 真无信号 vs 数据缺
**数据缺(延迟型),非真无信号**。证据链:
1. signal_daily 20261216|us_dji|buy 有行(上面实测)。
2. 513400 净值节奏:12-17 accum_nav=1.198 现已在库;但 12-18 22:35 诊断内嵌观测= null;12-19 17:50 跑 backtest 时已可得(该轮 trades.json 95739352 bytes 与现值逐字节同大小,含 us_dji)。
3. 同日同因的另一条 us_spx(buy_aux,513650 标普 QDII)12-17 净值 12-18 先出 → 12-18 22:35 检查时已入账消失于检出清单;us_dji 晚一天 → 只剩它。两类 QDII 净值披露节奏差(513650 当晚/T+1,513400 鹏华 T+2)精确解释了「检出 2 条→剩 1 条」的收敛轨迹。
4. backtest 定价机制(signal_kelly_backtest.py:1790-1792):买入价=信号日 accum_nav ×(次日 open/信号日 close),12-17 accum_nav 缺 → 无法定价 → 跳过该信号(非丢弃,数据齐后下轮全量重算自动补)。实测 buy_price=1.173951 即由 1.1718(12-16 accum_nav)×(1.199/1.198 等价换算,含 QDII 汇率份额口径)得出。

## Q3 depth=2 的语义与判定合理性
- 语义(check_data_gap_alerts.py:1514-1518):depth = T(最近完整交易日 20261218)与 trades 最新 signal_date(20261216)的**交易日间隔** = 12-17+12-18 = 2,**不是缺两条数据**。「断两层」= 12-16 之后连续两个交易日(12-17、12-18)trades 无任何宇宙内新入账。
- 判定链(逐行核对 1517-1541):missing=[us_dji@12-16] 非空 → depth=2 ≥ KELLY_SEVERE_BACK=2 → severe;降级一(explainable,1521-1524)要求 m[0]==t_prev(win=[12-14..12-18] 的 t_prev=12-17),d=12-16 ≠ 12-17 → 不降;降级二(frozen_form C 类,1536-1541)要求 not blocked,但 blocked=true(价未齐)→ 不降 → 保持 severe。
- 演化轨迹:12-17 22:35 首检出 2 条(d=12-16==t_prev 且 blocked)→ 全 explainable → **WARN**;12-18 22:35 剩 1 条且 d≠t_prev → **升 SEVERE**。这正是注释里写明的设计:「连续 2 日未恢复自动升级:深度持续>=2」(1520 行)。
- 误报评估:**检测时点事实正确**(当时确实应入账未入账),非误报;但根因是 QDII 净值披露节奏(可预期延迟),非链路故障。12-17 的 WARN 本来就是「容忍一晚」,第二天升级 severe 是设计上要求人工核——本单即完成该人工核。

## Q4 影响面与自愈
- **影响窗口**:12-17 22:35 ~ 12-19 17:50 之间,前端信号凯利页少这笔 12-16 买入(44 组合、1 笔持仓)。**当前状态:已恢复**——
  - 本地 trades 实测:20261216|us_dji|buy 在 16 象限×模式组合共 44 行,etf=513400,buy_date=20261216,sell_date 空(持仓中),current_price=1.198,buy_price 全组合一致 1.173951。
  - 线上 R2 实测:curl https://ss.fx8.store/data/signal_kelly_trades_parts/recent.json(浏览器 UA)→ us_dji@20261216 = 44 行,latest=20261216,与本地一致(§22 展示位一致性通过)。
  - 自愈时点:12-19(周六)17:50 update-all(deploy_20261219_1750.log 有 backtest 段,trades.json 95739352 bytes 与现值同);12-20 05:00 trade-us-stock-morning 链等价重算(deploy_20261220_0500.log,产物 mtime 12-20 05:04,分片同步)。
- **不会加深**:12-19/12-20 无新归档的原因=trade-check-data-gap.timer OnCalendar=**Mon..Fri** 22:35(周末不跑,实测 /etc/systemd/system/trade-check-data-gap.timer:5),不是「还在缺」。下次运行 12-21(周一)22:35:us_dji 缺口已消失于 missing(已入账);唯一可能新检出=sw_801110@12-18(buy_special,561120 A 股 ETF,次日定价=12-21),若 12-21 当晚入账链赶不上则按同款 explainable 规则走 **WARN**(d=12-18==下轮窗口 t_prev)→ 12-22 晨间链补上,属设计内正常次日窗口(预测,标注:未实测,基于同一代码路径推演)。
- 体检报告口径修正:「12-17~12-19 未再加深」——12-19/12-20 检查器周末根本没跑,「未加深」是没跑而非事实;且体检(12-20)引用的 28d1688b 诊断是 12-18 22:35 的过期快照,彼时缺口实际已于次日 17:50 自愈。

## Q5 处置建议(三选一)
**选 ①:无需处置,登记说明即可。**
依据(三验齐):
- 问题真实存在:12-18 22:35 severe 告警实发(体检报告 1.4 节,11 条 critical 之一)+ 诊断归档 28d1688b。
- 根因已定位:513400 QDII 净值 T+2 披露延迟 → KELLY_BUY_NEXTDAY 定价前置缺(本报告 Q1/Q2 证据链,含 DB 实测值+诊断原文+字节级对比)。
- 修复机制可达且已自然达成:净值入库后全量 backtest 自动补账(12-19 17:50 实测完成),R2 同步(实测 curl)。**无数据可补、无代码必改**。
登记动作(建议主控收尾时做,非本单):在值班/告警知识里记一条「QDII 冻结 ETF 净值 T+2 披露 → kelly_coverage 会产生 1 晡 WARN + 1 晡 severe 后自愈的模式」;体检 P1-2 可标「已核清,自愈,根因=QDII 净值披露节奏」闭环。

可选增强(非必须,若用户嫌这类周期性 severe 烦,需用户拍板再做;量级未评估):
- check_kelly_coverage 对「blocked=true(缺次日净值)+冻结键命中+候选为 QDII」型缺口加 N 交易日容忍窗(参考 9-29 #125 方案①的 frozen_form 通道,但那条要求 not blocked,本型 blocked=true 走不进)。取舍:容忍窗拉长会延迟真故障发现,9-29 P0-2 复审教训(frozen_form 只认冻结表实查)必须保留判别力,不能一刀切静音。

## 证据锚点清单
1. 判定代码:/Users/linhuichen/code/trade/scripts/check_data_gap_alerts.py:1478(check_kelly_coverage)、1517-1518(depth/severe)、1519-1524(explainable 降级)、1536-1541(C 类 frozen_form 降级)、1447-1475(_kelly_missing_candidates 宇宙/窗口/未来不足跳过)、1267-1276(_trading_days_gap)、1410-1444(_missing_reason 缺次日 accum_nav 判定)
2. 定价机制:/Users/linhuichen/code/trade/scripts/signal_kelly_backtest.py:1790-1792(买入价=信号日 accum_nav×次日open/信号日close)、1392-1393(价格加载只取 accum_nav IS NOT NULL)
3. 诊断文件(云上):/home/ubuntu/code/trade-data/data/audit/signal_gap_diagnostics/28d1688bc83145f99579f6642c1bcf8d.json(12-18 22:35,win=20261214~20261218,detected=1,original_detector_reason=缺次日 accum_nav,blocked=true)
4. 检出轨迹(云上 audit 目录):e25f4e0c(12-17 22:35,detected=2:us_dji+us_spx)→ 28d1688b(12-18 22:35,detected=1:us_dji)
5. DB 实测(云上只读):signal_daily 20261216 us_dji buy 有行;etf_daily 513400:20261216 accum_nav=1.1718/open=1.189/close=1.198,20261217 accum_nav=1.198(现值)/open=1.199/close=1.2,20261218 accum_nav=None(QDII 未出,当日无 us_dji 信号不受影响);每日 accum_nav NULL 行数 12-18=39(QDII 群体滞后佐证)
6. trades 实测(云上):/home/ubuntu/code/trade-data/static-site/data/signal_kelly_trades.json(95739352 bytes,12-20 05:04):us_dji@20261216 44 组合,buy_price=1.173951,持仓中;latest signal_date=20261216;12-14~12-16 入账键清单实测
7. 自愈时点(云上日志):deploy_20261219_1750.log(trades.json 95739352 bytes 与现值同)vs deploy_20261220_0500.log(同 size;mtime 12-20 05:04);systemd:trade-us-stock-morning 05:00 启动记录
8. 检查器调度:/etc/systemd/system/trade-check-data-gap.timer:5 OnCalendar=Mon..Fri 22:35(周末不跑→12-19/20 无归档的原因)
9. 线上展示位:https://ss.fx8.store/data/signal_kelly_trades_parts/recent.json(浏览器 UA curl)us_dji@20261216=44 行
10. 体检报告:/Users/linhuichen/code/trade/docs/ops/health-audit-20261220.md:140(P1-2 原文)

## 已验证方法/数据源
- 云上权威库只读 SELECT(sentiment.db signal_daily / etf_national_team.db etf_daily,mode=ro)
- 诊断归档 8 轮时间序列比对(11-27~12-18)
- trades 产物全量扫描(16 象限 44 组合级)+ 分片 recent.json
- 线上 R2 curl 实测(浏览器 UA,--max-time 30)
- systemd timer 日历 + journalctl 服务启动记录 + deploy 日志两轮对比(字节级)
- 未验证项:12-18 05:00 vs 21:00 哪一轮先入账 us_spx(不影响结论,已标注);12-21 22:35 检查器的实际输出(预测项,标注未实测)
