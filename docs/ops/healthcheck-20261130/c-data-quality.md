# 域 C 体检报告:数据质量与一致性(2026-11-30,只读)

检查时间 08:03–08:12;生产事实全部取自云上权威库/云上产物,未使用本机镜像。
云上路径:库 /home/ubuntu/code/trade-data/data/*.db,产物 /home/ubuntu/code/trade-data/static-site/data/,日志 /home/ubuntu/code/trade-data/data/logs/。

## 结论速览
- P0:无
- P1:1 项(公募基金持仓类数据停在 2026Q2,Q3 源已可得却未采)
- P2:1 项(31 个行业换手率指标永久落后最新交易日 1 天,日期不同步)
- P3:4 项(陈旧指标键/零行遗留表/R2 净值状态账目/a_qvix 噪声)
- 多展示位一致性、R2 与 static-site 一致性抽查全部 PASS

---

## ① 问题清单

### P0
无。

### P1-1 公募基金持仓/资产配置/组合持仓停在 2026-06-30(Q2),Q3 已可采却未采
**现象**:云上权威库三张持仓类表最新报告期均为 20260630;同日 quarterly 任务日志自己判定"有新季报 20260930",实际仍抓 20260630。

**证据**:
- 云库只读查询(2026-11-30 08:05–08:10):
  - `fund_holding_stock`:MAX(report_date)=20260630,该期 5305 行(全市场重仓股聚合)
  - `fund_asset_alloc`:8960 行,全部 report_date=20260630
  - `fund_portfolio_hold`:9557 行/959 只基金,全部 20260630,`quarter_label='2026年2季度股票投资明细'`
  - 同库 `fund_industry_alloc` 已有 20260930(60 只基金;该 fetcher 用源返回的"截止时间",不走同一日期函数)
- 2026-11-30 07:00 quarterly 日志(`/home/ubuntu/code/trade-data/data/logs/public_fund_quarterly_20261130_0700.log`):
  - `[fresh] should_run=True 有新季报数据 src=20260930 db=20260630, 应跑`
  - 紧接着 `[C] fetch_holding_cninfo(20260630) ... fund_holding_stock 写入 5305 行 @ 20260630`
- 代码根因:
  - `/Users/linhuichen/code/trade/app/collector/public_fund.py:167-181` `_latest_report_dates()` 只生成 0630/1231(注释即"半年报/年报规则"),永远生成不出 0331/0930
  - `:4572` pipeline_quarterly 用 `report_date = _latest_report_dates(1)[0]` 传给 `fetch_holding_cninfo`(默认 `:716` 同源);`fetch_fund_asset_alloc`(`:1583`)、`collect_portfolio_hold`(`:1804`)同源
- 源侧数据可用性实测(只读 GET):云上 venv 调 `ak.fund_report_stock_cninfo(date="20260930")` 返回 **3088 行**,列含"报告期"→ 不是源缺数,是本地报告期函数取不到 Q3
- 前端产物:`static-site/data/public_fund_summary.json` 的 `report_date=20260630`,但同一 JSON 的 `metrics.avg_position.detail.cninfo_date=20260930`(Q2 报告期标签与 Q3 巨潮仓位混用)

**影响**:
- 公募基金持仓明细/抱团度/行业暴露/资产配置整体停在 2026Q2;Q3 报告最迟 10-28 披露完毕,今天 11-30,数据落后约一个季度、1 个月以上
- 每日 03:00/04:00/07:00 三次 quarterly 任务每次因"有新季报"全量重跑(11-30 journal 三次 Finished 各 Consumed 5min12–13s,合计约 15min CPU/天),抓的仍是 Q2,纯空转

**根因**:报告期生成规则(半年报/年报)与季度采集设计(季度 timer、quarter_label、cninfo 季报闸门)自相矛盾;闸门比较源最新季报,抓取却永远取 0630/1231 ⇒ 永远 should_run=True、永远抓同一天。

**建议修法(带可验证预期)**:
1. `_latest_report_dates` 改为按季末 `0331/0630/0930/1231` 生成,取已过披露窗口的最新季末;或新增 `_latest_quarter_dates` 仅供持仓类使用
2. `has_new_data`(:777)与 fetch 共用同一 report_date 单一事实源;修复后手动重跑 quarterly 补 20260930
3. 机检:当 `src_latest > db_latest` 时断言实际 fetch 的 report_date == src_latest,否则 FAIL
4. 若产品口径刻意只用半年报/年报(季报仅 top10),则反向修闸门+文档(明示不采季报并停止每日重跑),二选一,消除现状矛盾

**预期收益**:三表 MAX(report_date) 20260630→20260930;fund_holding_stock 出现 20260930 行(实测源 3088 行);quarterly 从每日空转变为"已采全跳过"(省 ~15min CPU/天);用户持仓数据前进一个季度。
**证据用例**:①SQL `select max(report_date)` 三表均=20260930 ②次日 quarterly 日志出现"无新数据…跳过" ③public_fund_summary.json report_date=20260930。

### P2-1 31 个行业换手率 ind_turn_sw_* 永久落后最新交易日 1 天,与其他指标日期不同步
**现象**:20261127(最后交易日)的日度量中,31 个 ind_turn_sw_* 最新只到 20261126,其余指标为 20261127。

**证据**:
- daily_metric:11-27 共 167 个指标,11-26 为 196 个;集合差=仅缺 31 个 ind_turn_sw_*(新增 2 个 cn_us_spread/us10y),无其他缺项。31 个 ind_turn_sw_* 的 MAX(date)=20261126
- 时序根因:行业采集在 17:50 跑,baostock 当日日线 21:10 才由 turnover-backfill 回补;11-27 21:10 日志 `pipeline_turnover_20261127_2110.log`:`[turnover] 增量模式:从 daily_metric 末尾 20261126 +1 -> 20261127`、`loaded 5,186 rows ... 20261127`
- `/Users/linhuichen/code/trade/app/collector/industry_extras.py:427-440` 明确 baostock 为 T+1,提前跑会缺当日成分股

**影响**:行业卡"换手率"在任意时点都比价格类指标早 1 个交易日;若前端未逐字段标注日期,用户会误读成"当日换手率"。数据本身按设计可接受,属时序问题。
**建议**:①前端换手率字段显式带日期;或②把 31 行业 ind_turn 重算挂到 21:10 回补之后(增量 1 天,预计 1–2 分钟),使日期与当日指标一致;③机检"ind_turn 最新日期=上一交易日",超 2 个交易日告警。
**预期**:31 指标日期 11-26→11-27(选②),或界面明确 T-1;机检可发现真实停更。

### P3-1 daily_metric 陈旧/垃圾指标键
- 证据:`invalid_metric` 1 行(20260703);`a_bj_*` 5 键×12 行停在 20260903(已被 `a_bj_width_*` 替代,后者到 20261127);`usdcnh` 停在 20261111(`gen_daily_brief.py:1627` 已注明"usdcnh 不可用,禁止从旧值换算")
- 影响:按前缀/全表取指标时可能读到陈旧键;当前前端用显式键,未受影响
- 建议:写入侧停用清单过滤 + 查询侧显式排除 + 清理 invalid_metric

### P3-2 零行/遗留表
- 证据:`board_daily` 0 行(`scripts/brief_ledger.py:154` 已注明"表存在但 0 行且无采集方");`alert_log` 0 行(告警落文件);`intraday_snapshot` 仅 1 行(快照实体为 `static-site/data/intraday_snapshot.json`,`app/collector/intraday_snapshot.py:896` 有 INSERT 但实际仅 1 次)
- 建议:注释标记遗留或下线,避免体检/排障误判

### P3-3 R2 净值通道状态账目不更新
- 证据:`.r2_fund_nav_state.json` 记录的 md5 与本地 nav_bucket 文件 243/256 不一致;但实测 R2 `nav_bucket/00.json`、`50.json` 的 md5 与本地逐位一致(8f56cc…、20310b…) ⇒ 是状态文件账目问题(日志上传通道走 journal 不写该 state),非数据不一致
- 建议:对齐状态写入,避免未来增量上传误判

### P3-4 a_qvix 辅助源每日 warn(噪声)
- 证据:collect_log 11-20~11-27 每日 `a_qvix_300/1000` warn `qvix_aux_unavailable ... sse/rv target unavailable`;同日主源 sse 值正常(11-27: a_qvix_300=24.02,a_qvix_1000=18.89)
- 建议:warn 降 info,或主源正常时短路

---

## ② 优化建议(带预期)
1. **给 check_data_gap(22:35)加"季报新鲜度"维度**:按日历算应到的最新季末(披露窗口后) vs `fund_holding_stock` MAX(report_date),滞后 >15 个交易日告警。本次 Q3 漏采已存在约 1 个月,现有缺口检测(只覆盖交易记录/ETF 净值)未发现 ⇒ 检出从"月级"提到"日级"。
2. **公募报告期单一事实源**(同 P1),消除 summary 内 Q2 报告期与 Q3 仓位混用。
3. **ind_turn 与 turnover 采集顺序调整**(同 P2),或界面逐字段标注日期。
4. **R2 数据一致性常态巡检**:每周抽 20 文件做 本地 vs R2 vs edge md5 对比,失败告警。本次手测全过,但目前无常态机检。

---

## ③ 查了没问题的项(附证据)
1. **多展示位一致性 5 项全 PASS**:
   - `overview.today.scores` 9 个评分 == `score_daily @20261127`(逐值 0 不一致)
   - `overview.nt_signals_today` 4 条 == `etf_signal @20261127`(code/type/intensity 完全一致)
   - `overview today.metrics` 6 个 a_bj_width_* == `daily_metric @20261127`(4.0/0/357.0/0/177.7823881484/-2749.0)
   - `signals_today.json` 899 条覆盖 165 指数;DB `signal_daily` 72 条 (index_id,signal) 全部能在 JSON 找到(JSON 为全量超集,无缺);bj50 close 851.79 == `index_daily`
   - `boot.json` 嵌入 overview(date/scores/today/signals_meta)与独立 `overview.json` 逐字段一致;`signals_today.json` 三字段与 overview 一致
2. **R2 vs 云上 static-site 抽样 11/11 md5 完全一致**:overview、board_etf_map、signals_today、boot、daily_brief、news_digest、signal_stats、index/sh-all、industry-3m、public_fund_summary、trade_sim_bj50_stats;另 sentiment-3y、nav_bucket/00、nav_bucket/50 md5 一致。线上主站 `ss.fx8.store/data/overview.json`、`board_etf_map.json` 与 R2/本地也一致(2/2)。
3. **R2 孤儿/缺失**:各通道上传状态文件(.r2_*_state.json)中的 key 对应本地文件全部存在(all_data 34、data_large 25、index 158、industry 133、accum_nav 1768、etf 1768、fund_nav 256、kelly_parts 17、kelly_snapshots 90 均 local_missing=0);md5 对账 all_data/data_large/index/industry 0 不一致。未发现"本地已删而 R2 仍留"的孤儿。
4. **库表行数/重复/日期范围**:score_daily 9/日(近 10 日稳定)、index_daily 154–158/日、industry_width_daily 31/日、etf_daily 11-27 1662 只、stock_daily 三源 11-27 分别 5191/5206/5576 只;score/index/metric/width/etf/stock 主键重复 0;signal_daily 有 3192 组 (date,index_id) 多行,抽样为同指数多信号(如 band_hold+sell_stop_loss),属设计。
5. **公募日净值 11-27 仅 3 行不是缺口**:日更为 T+1 入库(11-26 有 24439 行;11-27 17:11 机检"256 桶/27016 只全史净值,覆盖率≥95%";上一周五 11-20 已入库 24904 行),11-27 净值应在今天 16:20 日更后入库 —— 建议今日 16:20 后复核一次。
6. **缺口事件历史(近 30 天)**:nextday_gap_check 日志 51 次运行全部 exit 0(6 次非零均在 9–10 月),11 月无伪跳空剔除事件;check_data_gap 22:35 日志 11-18 后无 severe,"交易记录断档"warn 均次日恢复;fund_collection_gaps 11 月 4453 行为净值 NULL 重试队列(attempts 均值 0.37),`fund_collection_state.gap_after` 是扫描水位非未解决缺口(1767 条中 1763 条已有后续净值)。
7. **指标齐全性**:daily_metric 11-27 除 31 个 ind_turn(T-1)外无缺项;a_qvix 主值正常;usdcnh 按设计不可用。
8. **board_etf_map._meta.date=20261130 是"构建日"非数据日**:`scripts/build_board_etf_map.py:1510` 注释 + `scripts/check_data_integrity.py:377-397` 消费口径;前端无把 _meta.date 当数据日展示的用法 → 非不一致。

---

## ④ 覆盖面与局限
- **已查**:云上 5 个 DB(sentiment/etf_national_team/stock_daily/sim_trade/public_fund)关键表行数/日期/空值/重复/近 10 日趋势;public_fund 22 表清单+9 表新鲜度;云上 static-site 270 文件清单+关键产物字段;R2 13 个文件 md5;edge 2 个;日志(quarterly/daily/full/nextday_gap/check_data_gap/turnover)。
- **局限**:全程只读未修复;R2 未做全量 ListObjects(孤儿判断基于上传状态文件+抽样);public_fund 2337 万行大表未逐日全量空值扫描;抽样 13 个文件不代表全量,但覆盖首页/公募/指数/行业/模拟回测五类。
- **可复核**:所有数字均来自 2026-11-30 08:03–08:12 的只读查询;库为云上 /home/ubuntu/code/trade-data/data 权威库(非本机镜像)。
