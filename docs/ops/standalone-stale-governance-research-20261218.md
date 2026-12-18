# verify_r2_standalone_stale 独立链族告警治理方案调研报告(2026-12-18)

调研 agent 只读调研。测试基准说明:本任务为告警链路治理,不涉回测,基准条款不适用。
执行时点:2026-12-18 13:00-14:00(云上取证均 ssh 只读,sqlite 未用,curl 未用)。

## ⚠ 生产异常上报(报告首要发现,建议主控立即派修)

**intraday 上传链自 2026-12-17 14:15:00 起僵死至今(取证时 12-18 13:0x,已 22h+)**,本次调研的告警对象族正是它带的:
- 证据1:`systemctl status trade-intraday-snapshot.service` = `Active: activating (start) since Thu 2026-12-17 14:15:00 CST; 22h ago`,Main PID 2360239(with_lock.py → intraday_snapshot.sh → python -m app.collector.intraday_snapshot + tee)4 进程全挂。
- 证据2:`journalctl -u trade-intraday-snapshot.service --since "2026-12-17 14:10"` 最后一条记录 = `Dec 17 14:15:00 ... Starting Trade intraday-snapshot`,之后 12-17 晚/12-18 全天零运行记录;timer `NextElapseUSecRealtime=`(空)——service 卡 activating 时后续 OnCalendar 触发点全部成为 no-op 被吞。
- 证据3:连带告警已在发生:`alert_state.json` 中 `overview_lag_3domain` status=**active**(first_seen 2026-12-17 14:45:00,「线上 overview.json 时效滞后 主站 lag 39min」);`alert_digest.jsonl` 中 12-18 02:43:10 有 `verify_r2_standalone_stale` 新条目(etf_national_team-1m/1y/3m/6m,1.37MB,连续第 17 轮);`.r2_standalone_stale_state.json` 当前 consecutive_rounds=18,last_round_ts=2026-12-18 05:57:38。
- 修复建议(不在本调研职权内,只上报):重启 trade-intraday-snapshot.service(kill 僵死进程组后让 timer 恢复调度);root cause 该进程挂死原因待查(intraday_snapshot_20261217_1415.log 尾部)。
- 说明:verify-r2 兜底补传持续把这些 key 补上 R2,前端数据可用;但链路本体死了,属「补传替代不了源头修复」(#188 设计语义)。

## 一、机制锚点(代码,本机 main=37b0a3d71)

- 告警键 `verify_r2_standalone_stale`:`scripts/upload_r2.py` L7596-7622(stale_standalone_names 非空→规模/轮次判据→notify.send)。
- 判据常量:L4677-4680(单轮文件数≥3 或 ≥1MiB 或 连续≥3轮 才告警,否则仅日志);dedup 窗 24h(L7599)。
- stale 计名:L7405-7408(standalone_files=本地文件里 key ∈ 台账)、L7510-7514(mismatch∩standalone → stale_standalone_names)。
- 台账:`data/.r2_standalone_keys.json`,dict{key: 最后登记时刻};写侧 `_record_standalone_keys` L4613-4664(flock+原子写+14 天 TTL 清理);登记点仅 3 处:**L4382 cmd_upload_turnover / L4433 cmd_upload_intraday / L4803 cmd_upload_data_files**。
- 读侧 `verify 用 _load_standalone_keys` L4743-4760:**只返回 key 集合,丢掉 ts**(门控改造点,见 §四)。
- fund-nav 门控样例(#394 P2):`_fund_nav_primary_ran_today()` L7317-7345,读 `.r2_fund_nav_state.json` updated_at==今天;未跑→mismatch 只补传不计数(L7500-7503),已跑→照计;判定失败 fail-open 照报。
- 部署链:verify-r2 跑在 `r2_upload_async.sh` L511(deploy R2 段尾),平日 deploy 触发时点(12 月实测日志文件名)≈ 00:47/02:15/05:09/16:31/18:09/19:00/19:53/20:21/21:39(每轮 deploy 各跑一次 verify-r2)。

## 二、12 月对象族实测(比派单口径更全:50 个 key)

派单背景说「25 个」;实测(告警台账+全月 r2_upload_async 日志)结论:
- 12 月两条直发(12-05/12-12 21:52:18,台账 `data/alerts/alert_ledger.jsonl` 各 1 条,source=r2_upload_async.sh)的**直接对象各 5 个 key**:etf_national_team-1m/3m/6m/1y + schedule_stats.json(1.4MB≥1MiB 触发「单轮规模超常」)。12-05 那轮的 verify 明细行已被 r2_upload_async 旧版删除(明细留存机制 2026-12-06 才加,r2_upload_async.sh L335-343 注释),从「对账完成,自动补传 5 个」行(r2_upload_async_20261205_211544.log L300)反证同名单。
- 12-17 00:58 入摘要条:对象 2 个(schedule_stats+simtrade,89KB,连续第 8 轮,r2_upload_async_20261217_004734.log)。
- 「25 个」的构成推断(未验证精确原始出处):= intraday 26 文件中 12 月实际脱节过的 25 个(除 ad_line.json 外全部脱节过),与派单描述「etf_national_team-*/schedule_stats.json/overview/export 系」吻合(overview/boot/signals_today/a-stock-*/global-*/hk-*/sentiment-* 即「export 系走势图」)。**12 月脱节对象全集(去重)= 50 个 key**(见 §三表),本报告按 50/50 盘点,超集覆盖派单 25/25 要求。
- 12-17 晚「0 条」真相:12-17 全天 9 轮 verify-r2 **每轮都有脱节**(16:31/18:09/19:00/19:53/20:21/21:39 各 1 轮),0 条直发 = ①规模多为 1-2 个小文件(<3 个且<1MiB,仅日志)②dedup 24h 窗(00:58 已发)压制。「16:45 backfill 补传顺带刷新账本」的推断**不成立**(16:45 是装机日 deploy_20261217_1645;16:35 backfill 槽跑了但 backfill_metrics.sh 不含任何 R2 上传代码——本机文件全文 grep upload/R2 零命中)。当天账本刷新来自 16:31 起 verify-r2 每轮自动补传+turnover 链 22:02/22:04 正常登记。
- 12-18 02:43 摘要条(etf 4 个,连续 17 轮)= intraday 僵死的直接后果,至今仍在发生(05:57 第 18 轮)。

## 三、逐链盘点表(key → 生产链 → 排期 → 已跑信号),50/50 全覆盖

12 月 50 个脱节 key 按链分组(每行证据=云上 timer 定义/systemctl list-timers + 本机脚本 grep;「台账 ts」= data/.r2_standalone_keys.json per-key 最后成功上传时刻,12-17/12-18 快照实测与各链排期逐条吻合):

| 链(timer,排期) | 上传入口 | 覆盖的脱节 key(12月实测) | 已跑信号(推荐=台账 per-key ts) |
|---|---|---|---|
| ① intraday(trade-intraday-snapshot.timer;交易日 09:25-15:35 每10min+20:35;**12-17 14:15 起僵死中**) | intraday_snapshot.sh → upload-intraday(upload_r2.py L4406-4422 固定 26 文件清单) | intraday_snapshot/summary/summary_history/notifications/volume_ratio/ma_alignment/position/new_high_low/hk-3m/6m/1y/sentiment-3m/6m/1y/etf_national_team-1m/3m/6m/1y(16个,该链独有)+ overview/boot/signals_today/schedule_stats/a-stock-3m/6m/1y/global-3m/6m/1y(9个,与他链共key) | 台账 ts(实测 12-17 14:11:53=intraday 最后成功轮);辅助=intraday_snapshot_YYYYMMDD_HHMM.log 最新文件 mtime / journalctl unit 最后 Finished |
| ② turnover(trade-turnover-backfill.timer 21:10) | turnover_backfill.sh → cmd_upload_turnover(_TURNOVER_UPLOAD_FILES L4332-4336:small=overview/boot/signals_today/a-stock-3m/6m/1y,large=a-stock-3y/5y/all) | overview/boot/signals_today/a-stock-3m/6m/1y/3y/5y/all(9个,与①③共key) | 台账 ts(实测 12-17 22:02:21 small/22:04:40 large) |
| ③ fapi-daily(trade-fapi-daily.timer 18:10) | fapi_daily_syn.sh → fapi_bj_width_export.py → upload-data-files 7 文件(overview+a-stock-3m/6m/1y/3y/5y/all) | 同上共 key(overview 北交所宽度卡 + a-stock 6 档) | 台账 ts(经 upload-data-files 登记更新) |
| ④ update_all 主链(trade-update-all.timer 17:50) | runner.py L38-40 生成 signal_stats.json/signal_freq.json;deploy all-data 段上传(写 .r2_all_data_state.json);预警段 update_all.sh L225 alert.json/alert_analyze_*;收尾 L470-474 push_schedule_stats.sh | signal_stats.json/signal_freq.json(3轮);schedule_stats.json(also ⑤) | 台账 ts(经历史 upload-data-files 登记过;正主上传=deploy all-data 段,**不写台账**——见 §五风险2) |
| ⑤ push_schedule_stats 多链共刷(rzhb 08:00/lhb 18:50/futures 19:45/etf-national-team 20:07/gold-night 02:40/overfit 21:40 + update_all 17:50 + intraday 盘中) | push_schedule_stats.sh L70-82 upload-data-files schedule_stats.json | schedule_stats.json(56轮,全月第一) | 台账 ts(实测 12-18 08:00:08=rzhb 08:00 链);**多正主 key:任一链跑过即当日已跑** |
| ⑥ lab-auto(trade-lab-auto.timer 19:00) | update_lab.sh L328 upload-data-files lab_ablation/cost_compare/param_scan/short_symmetry + L294 upload-lab(子目录,有 .r2_lab_state.json) | lab_ablation/lab_cost_compare/lab_param_scan/lab_short_symmetry(4个) | 台账 ts(实测 12-17 19:15:44,与 19:00 timer 吻合) |
| ⑦ overfit-monitor(trade-overfit-monitor.timer 21:40) | overfit_monitor.py L2302 import upload_r2 → upload-data-files overfit_monitor.json overfit_monitor_ext.json | overfit_monitor.json/overfit_monitor_ext.json | 台账 ts(实测 12-17 21:54:40,与 21:40 timer 吻合) |
| ⑧ simtrade-export(trade-simtrade-export.timer 22:55) | simtrade_export_publish.sh L45-46 upload-data-files simtrade.json | simtrade.json | 台账 ts(实测 12-17 22:55:01,吻合) |
| ⑨ nextday-plan(trade-nextday-plan.timer 22:30) | nextday_plan_generator.py 落盘+upload-data-files(nextday_plan.json/signal_kelly_day_snapshot.json/steps 系) | 台账内有 nextday_plan/signal_kelly_day_snapshot(12月未脱节,在 218 key 台账内) | 台账 ts(实测 12-17 22:30:15,吻合) |
| ⑩ s06(trade-s06-snapshot.timer 20:35) | s06_snapshot.sh L135-136 upload-data-files kelly_mode_s06_state.json | kelly_mode_s06_state.json(12月未脱节,台账在) | 台账 ts(实测 12-17 20:35:12,吻合) |
| ⑪ kelly-intraday-rerun(trade-kelly-intraday-rerun.timer 09:40) | kelly_intraday_rerun.sh L174 upload-data-files signal_kelly_trades_intraday/backtest_intraday | signal_kelly_backtest_intraday(台账 ts=12-18 09:40:13 吻合;trades_intraday 已过 TTL 清出) | 台账 ts |
| ⑫ gold-night(trade-gold-night.timer 02:40) | gold_night.sh L64-69 upload-data-large + upload-data-files global-3m/6m/1y | global-3m/6m/1y(19轮) | 台账 ts(实测 global-1y=12-18 02:41:08,吻合);大档 3y/5y/all 走 data-large(deploy 段,不写台账) |
| ⑬ fetch-news(trade-fetch-news.timer 每16分钟) + intraday 内嵌 | fetch_news.py L721-753 upload-data-files(归档+当日) | news_digest/2026/2026-12-11.json、2026-12-16.json、_index.json(3个) | 台账 ts(归档不可变,当日反复登记) |
| ⑭ etf-national-team(trade-etf-national-team.timer 20:07) | etf_national_team_backfill.sh:更新**本地** data/etf_national_team-*(生成端)+ upload-etf-hist(etf/ 前缀,另一通道,**不传 data/ 前缀不写台账**) | etf_national_team-1m/3m/6m/1y(35轮,全月第二)——**data/ 前缀的正主=①intraday;本链只更新本地制造「本地新R2旧」** | 台账 ts(=intraday 上传时刻;本链自身无 data/ 上传) |
| ⑮ 大档 3y/5y/all:upload-data-large(deploy 段2 r2_upload_async L428 + gold-night) | a-stock-3y/5y/all、global-3y/5y/all、sentiment-3y/5y/all、global-extras-all(9个) | data-large 有 .r2_data_large_state.json(写台账只发生在被 turnover/fapi 的 upload-data-files 顺带传时) | data-large 状态文件 changed(增量状态)或台账 ts |
| ⑯ 18 通道族(lab/index/etf-hist/fund-nav/accum-nav/industry/public-fund/offshore/fund-score/etf-score/kelly-parts×3/trade-sim×2/data-large/all-data/news-digest,upload_r2.py L7167-7226) | 各自 state_name(增量状态文件) | 12 月脱节名单中无一属纯 18 通道(都经 standalone 台账路径) | 各通道 .r2_*_state.json |

50 key 归属核对:①独有16 + ②③④⑤⑥⑦⑧⑬⑭⑮覆盖其余 34(共 key 已并注),无遗漏、无孤儿。

## 四、方案设计(通用门控)

### 判据核心:台账 per-key ts = 现成的「正主当日已成功上传」信号(方案 A',单点通用)

fund-nav 门控用通道状态文件;独立链族**天然已有更好的信号源**——`_record_standalone_keys` 每 key 存「最后一次成功上传时刻」(L4651-4652)。实测(§三「台账 ts」列)8 条链的 ts 与各自 timer 排期逐条吻合,证明它就是「各独立链当日已跑且上传成功」的可观测信号,且零新增登记点(§22 常量登记点教训:不造第二份平行结构)。

**改法(改 `scripts/upload_r2.py`,3 处):**
1. 读侧带回 ts:`_load_standalone_keys`(L4743-4760)改为内部用 `_load_standalone_ledger` 返回 `{key: ts}`(或 verify-r2 L7381 直接改调 `_load_standalone_ledger`,拿 dict;`_reconcilable_keys_for` 不动)。
2. 新函数 `_standalone_primary_uploaded_today(key, ledger)`(放 `_fund_nav_primary_ran_today` 后,L7346 附近,同款 fail-open 文案):
   - ts 非空且日期==今天 → True(正主当日已成功上传过;此后 mismatch=真故障候选,照计 stale 名单+total_mismatch_found);
   - ts 日期<今天 → False(时窗错位:补传照做,不计 stale 名单、不计 total_mismatch_found);
   - key 不在台账/无 ts/解析失败 → **True(fail-open 照报)**,stderr 打一行判定原因(fund-nav 同款;台账缺失/损坏另有 verify_r2_standalone_ledger_gap 告警 L7630-7652 兜底,不静默)。
3. stale 记名处(L7510-7514)按 per-key 门控过滤:`stale_here = [n for n in mm_rels if n in _std_set and _standalone_primary_uploaded_today(f"{r2_prefix}/{n}", ledger)]`;同轮 L7505 的 `total_mismatch_found += len(mismatches)` 拆分:未跑的 standalone mismatch 不计入(fund-nav L7500-7503 同款分支),非 standalone mismatch 不受影响。补传 `_upload_glob`(L7522)不动——自愈链不变。

**升级判据(防「链真死」静默,降噪铁律的真故障保留):**
- 门控压掉的 key 维持 mismatch 跨天:在 `_save_standalone_stale_state` 基础上加 per-key「首次脱节日」(或直接用台账 ts 推:ts 距今 > 72h 且该 key 本轮 mismatch ⇒ 照报并注明「正主链≥72h 未成功上传」)。
- 72h 依据(数据):周末正常空窗最长 = 周五 20:35 盘后轮 → 周一 09:25 首轮 ≈ 61h(OnCalendar 定义 + 节假日本地生成端同样停更 ⇒ 本地==R2 不 mismatch,不误触发);72h 留 11h 裕量。intraday 僵死类故障(12-17 14:15 起)会在第 3 天被此判据抓到(12-18 02:43 那条目前仅 12.5h,暂静默——诚实标注:这是本方案的代价窗口,换来的是每周末/每天的时窗噪声全消)。
- 连续轮次计数(`_compute_stale_consecutive_rounds` L4709-4731)只对「已跑仍 mismatch」的轮次累加——「连续多轮」语义收窄为真故障,时窗错位不再攒轮次。

### 形态对比(派单要求的 A vs B)

| 维度 | A'=通用单点门控(per-key 台账 ts)【推荐】 | B=逐链注册表(每链声明已跑信号) |
|---|---|---|
| 数据源 | 既有 `.r2_standalone_keys.json`(零新增登记点,自动随每次上传刷新) | 新增「key前缀→state文件/日志路径」映射表(50 key×16+ 链) |
| 新增链时 | 链跑一次 upload-data-files/intraday/turnover 自动生效 | 漏登记=静默退回旧行为(§22 登记点漂移病灶复刻) |
| 共 key 冲突(schedule_stats 被 7+ 条链刷;overview/a-stock 被①②③共刷) | 天然解决:任一正主传过即 ts=今天(「当日已跑」语义正是多正主任一跑过) | 注册表按前缀映射对多正主 key 语义含混,需人工定主从 |
| fail-open | 台账坏/缺→照报(已有 ledger_gap 告警兜底) | 注册表行缺失→默认照报(表漂移时全量回噪) |
| 实现面 | upload_r2.py 单文件 3 处(§四改法) | upload_r2.py + 每链脚本登记调用(跨 16+ 文件) |
| 信号语义 | 「上传成功时刻」= verify 对账对象(R2)的直接上游,零推断 | 逐链自选(日志 mtime/unit LastTrigger),每处都可能漂移 |

**结论:推荐 A'(per-key 台账 ts)。** B 的唯一理论优势(可表达「链跑了但没传成功」)恰是 verify-r2 该报警的对象本身,不该由门控信号表达。

### 预期告警量降幅(12 月数据回算,方案后 vs 现状)

- 12-05 21:52 直发(5个/1.4MB):etf_national_team-*4 个 ts=周五(周六未传)⇒ 压掉;schedule_stats ts=周六 08:00(rzhb 链已刷)⇒ 保留 1 个/39KB ⇒ 不达「≥3个或≥1MiB」阈值 ⇒ **整条消失(仅日志)**。
- 12-12 21:52 直发(同名单):同上 ⇒ **整条消失**。
- 12-17 00:58 摘要条(schedule_stats+simtrade,00:47 时当日各链均未跑)⇒ **时窗错位压掉,整条消失**。
- 12-18 02:43 摘要条(etf 4 个,ts=12-17 14:11<24h)⇒ 压掉(72h 升级判据未到);12-19 起 intraday 仍死则升级照报。
- 12 月 9 轮 verify-r2 的其余脱节轮(1-34 个,多为 intraday 系盘前/盘后轮):凡「当日台账 ts 未更新」轮全部转为仅日志。
- **量化:12 月实发 4 条(12-05/12-12 直发 + 12-17 00:58 摘要 + 12-18 02:43 摘要)→ 方案后 0 条(全压为仅日志);换来 72h 升级通道(真停摆第 3 天必报)。** mass_mismatch 关联:未跑 standalone mismatch 不再计入 total_mismatch_found,顺带消掉其对 verify_r2_mass_mismatch 的贡献(12-17 16:31 轮 mass 146 中非 fund-nav 部分)。

### 真故障判别保留(降噪铁律自查)

真 stale 故障(正主已跑而 R2 旧/缺)照报的路径:①ts==今天仍 mismatch ⇒ 照报(门控只压 ts<今天的);②链死≥72h 持续 mismatch ⇒ 升级照报;③台账坏/缺 ⇒ fail-open 照报+ledger_gap 告警。规模/轮次阈值(≥3个/≥1MiB/≥3轮)在保留集上原样生效。

## 五、风险面

1. **fail-open 方向论证**:门控一切异常分支(文件缺、JSON 坏、ts 不可解析、key 不在台账)→ True=照报,与 fund-nav `_fund_nav_primary_ran_today` 异常分支同构(upload_r2.py L7342-7345 实测样例);「未跑」是唯一压报分支且语义=「今天还没轮到正主」,当天正主跑完后自然解除。
2. **正主上传不写台账的共 key(误伤面最大点)**:④ update_all 的 deploy all-data 段与 ⑮ data-large 段上传成功**不更新台账 ts**(登记点仅 3 处,L4382/L4433/L4803)。影响:若某 key 的当日实际唯一上传者是 deploy 段(如 signal_stats/signal_freq:runner 17:50 生成、all-data 上传,台账 ts 停在历史),门控会把它当「未跑」压报。数据面:12 月 signal_stats/signal_freq 各仅 3 轮脱节、且 verify 每轮自动补传兜底;但**这暴露 A' 的边界:台账 ts 只覆盖「经 3 登记点的链」**。处置:实施时把 cmd_upload_all_data/cmd_upload_data_large 成功后对当日实际上传的 key 补 `_record_standalone_keys`(与 A 方案 B0-1 的台账消费闭环对称),或接受该边界并在告警文案标注——推荐前者(一处收尾调用,幂等)。此为本方案唯一新增登记点,须进 §23.5 落档。
3. **与 18 通道 verify 逻辑的误伤面**:门控只作用于 standalone_files(L7405 交集)的 stale 记名与计数;18 通道自身的 changed 对账/全池抽样/mass_mismatch 非 standalone 部分零变化;fund-nav 门控(L7500)与本门控正交(通道不同,判据不同源,无叠加冲突)。双传互斥断言(L7364)不受影响。
4. **「链刚死 24-72h 静默窗口」**(§四已述):代价换收益,72h 升级判据兜底;若不可接受可调 48h——但周五 20:35→周日 16:32(61h+)的周末场景会误报,故不建议低于 72h。
5. **补传与 CF purge 不变**:门控不动 `_upload_glob`(L7522)与 purge_cache,用户侧数据时效行为零变化。
6. **告警文案必须同步改**(§21 精神):L7600-7614 正文加「本轮 N 个中 M 个为时窗错位(正主当日未跑,已补传不计数)」透明段,防「为什么只剩 1 个也报警/不报警」的口径疑惑。

## 六、复现段(全部只读命令,按序可复核)

1. 台账 12 月记录:`ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'grep verify_r2_standalone_stale .../data/alerts/alert_ledger.jsonl'` → 12-05/12-12 21:52:18 两条。
2. 对象名单:`ssh ... 'grep -h "独立链产物与 R2 脱节" .../data/logs/r2_upload_async_202612*.log | sort -u'` → 50 key 全集(本文 §二/§三)。
3. intraday 僵死:`ssh ... 'systemctl status trade-intraday-snapshot.service --no-pager | head -3; journalctl -u trade-intraday-snapshot.service --since "2026-12-17 14:10" | tail -3'`。
4. 台账 ts 与排期吻合:`scp /tmp/pull_ledger_ts.py ...(脚本随本报告附 /tmp)→ ssh 'python3 /tmp/pull_ledger_ts.py'`。
5. 排期全景:`ssh ... 'systemctl list-timers --all --no-pager'`;各链 ExecStart:`ssh ... 'systemctl cat trade-<链>.service | grep ExecStart'`。
6. 本机代码锚点:upload_r2.py L4332/4382/4406-4422/4613-4664/4743-4760/7167-7226/7317-7345/7500-7528/7596-7624;r2_upload_async.sh L335-343/404-436/511。
7. 摘要 buffer:`ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 'grep standalone /home/ubuntu/code/trade-data/data/alerts/alert_digest.jsonl | head -2'` → 12-18 02:43:10 条(verify_r2_standalone_stale,etf 4 个/1.37MB/连续17轮)。
8. 回算门控效果(§四降幅):以 §三台账 ts(12-17/12-18 快照)+12 月各轮脱节行逐条对照「该 key 当日 ts 是否已更新」——12-05/12-12 轮的 etf_* ts 均为前日(周六无盘中轮,20:35 盘后轮 12 月日志无登记证据,标推断),schedule_stats ts=当日 08:00(rzhb)。

## 七、已验证方法/数据源 + 未验证项

已验证:云上 alert_ledger.jsonl(12 月全量 grep)/alert_digest.jsonl/alert_state.json/.r2_standalone_keys.json(218 key 全文)/.r2_standalone_stale_state.json/r2_upload_async_202612*.log(全月)/systemd timer+service(76 timer 全表+相关 unit cat)/journalctl(systemd 记录);本机 upload_r2.py/r2_upload_async.sh/各链脚本(grep+精读);16 条链→50 key 映射闭环。

未验证(如实标注):
- 派单口径「25 个」的精确原始出处(12-05 邮件正文不落云上;推断=12 月实际脱节过的 intraday 系 25 文件,§二)。
- 12-05/12-12 当轮 verify 时点各 key 台账 ts 的**历史值**(台账只存现值,无历史;§六.8 的回算对 etf_* 用「周六无 intraday 轮 ⇒ ts=周五」推断,有 OnCalendar 定义+12-17 僵死实测佐证,但非当日直证)。
- intraday_snapshot.sh 周末/节假日是否 SKIP 生成(影响 ts=周五 推断的强度;L197 有 SKIP_OR_EMPTY 机制存在)。
- intraday 僵死的根因(intraday_snapshot_20261217_1415.log 尾部未拉,超出本调研边界,已列为待修项)。

## 八、实施建议(供主控拍板)

推荐按 §四 A' 实施:upload_r2.py 3 处改动+升级判据(72h)+告警文案透明段+all-data/data-large 收尾补登记(风险2),新函数与测试对齐 fund-nav 样例(fail-open 分支必测:台账缺/坏/ts 坏/正常今日/正常昨日 5 用例,打桩 notify——memory notify-script-selftest-must-stub)。同时**优先处理 intraday 僵死生产异常**(§⚠,重启+根因,独立于本方案)。
