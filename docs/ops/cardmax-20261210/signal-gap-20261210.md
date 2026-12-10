# 首页信号 12-09/12-10「无数据」查证报告(2026-12-10)

## 结论一句话
**不是生产故障,是正常口径 + 前端默认过滤的组合**:数据层 12-09(5条)/12-10(4条)信号正常生成并已上线,但首页信号卡默认视图(ETF 档位筛选 1-4 全选 + band_hold 默认隐藏 + 「仅显示可用信号」默认开)把这两天的信号行**全部滤光导致日期组消失**;12-08 恰好剩 1 条能显示的 DAX 止损信号,所以用户看到「只到 12-08」。

## ① 线上信号 JSON 最新日期
| 源 | date | generated_at | 总条数 | 12-08 | 12-09 | 12-10 |
|---|---|---|---|---|---|---|
| 主站 CF ss.fx8.store/data/signals_today.json | 20261210 | 2026-12-10 15:36(a-share-close,finalized) | 705 | 7 | 5 | 4 |
| 主站 overview.json(signals_today 同源) | 20261210 | collected_at 15:35:48 | 705 | 7 | 5 | 4 |
| R2 ssd.fx8.store/data/signals_today.json | 20261210 | 2026-12-10 16:50(16:35 档) | 705 | 7 | 5 | 4 |
| Playwright 页面实际 fetch | 20261210 | 15:36 | 705 | — | — | — |

命令:curl(浏览器 UA)三源 + Playwright 网络拦截(页面 response JSON date=20261210)。
**最新日期=今天 20261210,数据不缺**。

## ② 12-09/12-10 两个交易日任务运行结论:全部成功
- **12-08 晚 17:50 trade-update-all**:journalctl「Dec 08 17:50:00 Starting → 18:26:24 Deactivated successfully / Finished(CPU 16min 8s)」,含 r2-upload(18:08:56)+ staticdata 备份(18:09:02)。
- **12-09 晚 17:50 trade-update-all**:「Dec 09 17:50:00 Starting → 18:23:27 Finished(CPU 15min 59s)」,含 r2-upload(18:08:36);deploy_20261209_1800.log 内 signals_today.json(2,533,816 bytes)正常上传。
- **12-09 凌晨定稿**:check_signals_20261210_02:15:38「查询日期 20261209,查询到 7 个信号(追买=2,卖=3,波段持有=2)…overview 当天 5 条」。
- **12-10 当日**:15:38 check_signals 正常(「追买×1 上证国债指数」飞书已发送,已通知 5 条);16:35 档 backfill 16:56 完成(R2 signals_today 已 16:50 版);17:50 档 list-timers 显示 45min 后正常待跑。
- **行情数据链**:情绪分 12-08=60.63 / 12-09=28.98 / 12-10=54.12 逐日有值;行业热图 31 行业 last_date=20261210。
- **通知链**:12-09 20:40、12-10 15:38 飞书「[盘中实时·买卖点信号] 20261209/20261210 追买×1 上证国债指数」均成功发出(check_signals 日志原文)。

## ③ 根因判定 + 判据
### 判定:任务正常、当日信号非零,是前端默认过滤把组滤没
Playwright(无痕/SW block)线上实测:
- **默认视图**:日期组 = 12-08/12-07/12-04/…/10-30(51 行),**无 12-09、12-10 组**;DOM 中 12-09/12-10 的 cell 数=0(渲染前被滤,非 CSS 隐藏)。
- **关掉「仅显示可用信号」(localStorage 键 tds_home_show_available_only)**:12-09 组出现(总行数 51→110),12-09 组显示 1 行「上轨突破AI降亏 10年国债ETF sh511260」;**12-10 组仍无**。
- 页面内存 overview 缓存(_getCachedOverview):nSignals=705,分布 20261208=7/20261209=5/20261210=4——**渲染输入有这两天的数据**。

### 四层过滤链(为什么 12-09/12-10 行全灭、12-08 剩 1 行)
页面实测 state:sigEtfFilterSet=**["1","2","3","4"]**(默认全选,app.js:6726 popItems 只留有 ETF 档位的信号)、sigTypeFilter=null、sigWindowFilter="0_15";ls 键 tds_home_show_available_only 默认开(2026-08-30 用户拍板)。
1. **ETF 档位筛选**:cgb_idx(上证国债指数)/cgb_10y_future(国债期货)/hk_hsmogi(港股)等无 ETF 跟踪档位 → 滤(12-09 的 cgb_idx sell/buy_special、cgb_10y_future band_hold;12-10 的 cgb_idx sell/buy_special、hk_hsmogi sell_stop_loss、cgb_10y_etf band_hold 中除 ETF 外全中)。
2. **band_hold 默认不显示**(app.js _listFilter:6655-6656)。
3. **「仅显示可用信号」默认开**:藏 AI降亏命中(ai_macro.hit=true)与未入样非卖类(app.js:6744-6747)。12-09 唯一过档位筛选的 cgb_10y_etf buy_special(10年国债ETF sh511260)恰好 hit=true(filters=[r2bSpecialGlobal])→ 被藏;12-10 的 buy_special 是 cgb_idx(指数,无档)→ 第 1 层就滤掉。
4. **posCap K=1**:非 top-1 买入隐藏。
→ 12-09/12-10 组空被 delete(app.js:6953-6962);12-08 组剩 dax sell_stop_loss(德国DAX,入样+有 ETF 档+卖类亮显)1 行,故「只到 12-08」。

### 为什么 12-08 起 A 股/行业信号骤减(市场条件,非断档)
12-04 情绪分 18.01(冰点暴跌日,大量 ATR 止损信号:sw/thsc 3+ 条)→ 12-07 29.0(残余止损 11 条 thsc)→ **12-08 60.63 强反弹,止损线不再触发,且无新买入触发** → 12-09 28.98 / 12-10 54.12 无标的触线。行情与行业数据(31 行业 last_date=20261210)链全部正常,排除数据断更。

### 附带发现(非本次根因,如实记录)
1. **三站时点差**:主站 CF signals_today=15:36 版,R2=16:50 版(16:35 档 backfill 更新 R2 后主站 CF 缓存未刷新)——已知 CF 缓存节奏(no_store 靠部署 purge),17:50 部署后同步,今晚 17:50 任务正常待跑;两版 12-09/12-10 条数一致(5/4),不影响结论。
2. **collect_health warn**:a_fund_main「direct:market_fund_flow 多源皆败无数据」(资金流展示位当日数据暂缺,序列到 12-09;16:35 档已 +1 row)。与信号链无关,不在本次范围。
3. **DB 7 vs web 5 的差异**(12-09):check_signals DB 口径 7 个(含不进 web 导出的卖类 2 条),web signals_today=5 条,既有导出口径差异。
4. **12-10 完整版待补**:今天文件是 15:36「a-share-close」版(港股/全球/国债待 17:50 完整版),与 12-09 的 meta note 口径一致,属正常节奏。

## ④ 建议
1. **不需要修生产**:数据生产/部署/通知链 12-08/12-09/12-10 全部健康,无故障无漏跑。
2. **UX 缺口值得上报(需用户拍板,非紧急)**:sig-empty-universe 空态横条(「当日无 AI 建议买入信号,仅风险/持有状态」)挂在日期组内——当组内行全被滤光、组被 delete 时横条随之消失,用户看到「日期消失」而非「当日无信号」,正是本次误读来源(该横条 2026-08-14 P1-1 的设计初衷就是防「静默零标注」,但未覆盖「组整体滤空」场景)。改进方向:窗口内交易日组被滤空时保留日期头+空态提示(如「当日无可见信号(全为未入样/持有/降亏命中类)」)。
3. 用户侧立即可用的自助确认:关闭首页「仅显示可用信号」开关即可看到 12-09(1 行国债ETF)等被过滤行。
4. 凯利区/备买列表 12-09/12-10 的表现未在本次验证范围(无入样买入标的属同一正常口径推断,标注未验证)。

## 证据文件
- 线上数据快照:/tmp/live_signals_today.json(主站)/tmp/live_overview.json/tmp/live_signals_r2.json(R2)
- Playwright 脚本:/tmp/sigcard_live_check{,2,3,4,5,6,7}.mjs
- 进度文件:/tmp/agent-progress-signal-gap.md
DONE
