# 全站健康体检报告(2026-12-20)

无残留后台任务。

体检角色:researcher(只读复查,零改动)。范围:告警/仿真交易/采集定时/数据产物部署四域 + 总评级。
数据基准:云上权威库/文件(ubuntu@122.51.111.173 的 trade-data、trade-data-signal 两树);线上三域名实测;GitHub Actions 匿名 API。
体检时点:2026-12-20 03:19~04:00(北京)。最近交易日 = 2026-12-18(周五);12-19(周六)/12-20(周日)为非交易日。

> 纠正一处任务书口径:12-19 是周六非交易日,「#401 修复后首个交易日」实为 **12-21(周一)**,届时分时链/状态灯 ok 补写/verify-r2 全量对账均为首次实战验证。

总评(一句话):全站整体健康——四域无 P0;12-18 的集中故障(deploy 死锁 + 分时链挂死)已由 #398/#401 修复闭环,12-19 全链恢复;遗留 2 个 P1(情绪速递邮件断发 14 个交易日、kelly_coverage severe 断档未人工核)+ 若干 P2 观察项。

---

## ① 告警域 — 评级:健康(2 个 P1 发现)

### 1.1 alert_state.json 去重现状(alert-dedup-mechanism)
- 活跃副本 = 云上 trade-data 树 data/alert_state.json(246KB,mtime 12-20 03:00 持续更新);signal 树下同名文件 9-29 已停更是死副本(REPO 指向 trade-data,非故障)。
- 12-17 以来 39 个事件全部有 status 记录;持续故障抑制计数正常工作:turnover_backfill suppress=114、etf_national_team=90、simtrade_export=95、public_fund_daily=93、futures_backfill=87 —— 无轰炸(同事件 24h 内不重复直发,升级档走摘要)。

### 1.2 用户怀疑漏收窗口核查(12-17 14:45~21:00 / 12-18 09:45~12:00)
- 台账(云上 trade-data/data/alerts/alert_ledger.jsonl,12-17 以来 137 行)两窗口分别 16/11 条,级别全为 ops/notice,无 critical:
  - W1(12-17 14:45~21:00,16 条):overview_lag_3domain、r2_overview_lag、r2_intraday_lag、missed|intraday_snapshot 14:25~15:35 共 5 条(分时链挂死)、买卖点信号/update_all 完成/速递等 notice 7 条。
  - W2(12-18 09:45~12:00,11 条):missed|intraday_snapshot 09:25~11:25 共 9 条(分时链挂死)、r2_overview_lag 告警+恢复。
- 全部 ops 级记录 channels.email=true;notify.py 台账口径(scripts/notify.py:884 注释)=「仅当至少一个真实渠道发出才记账(实际外发)」⇒ 系统侧邮件真实发出(Resend 已接受)。
- 结论:两窗口系统侧本就没有 SEVERE/critical 级邮件要发,不存在漏发。分时 miss 被分级为 ops 级而非 SEVERE,是当时分级语义;#401 新通道(同任务当日 missed≥3 聚合升级「疑似链路挂死」)正是对此的补强,12-21 起生效。
- 12-17 以来 critical 级共 11 条:12-17 21:40 overfit_high;12-18 16:31 与 12-19 00:16×2 deploy_check_version_fail、16:52 deploy_consecutive_fail、20:29 deploy_check_data_integrity_fail、19:00~22:30 failed_units_patrol×4、22:35 交易断档;全部对应 1.4 节已闭环事件或 1.6/P1-2 待核项。

### 1.3 降噪 RCA(2026-10-15)后效果
- alert_trend.json:10-01~10-14 日均 6.1 条;12-10~12-16 日均 7.1 条(基线持平,无劣化);12-17/18/19 为 15/47/18 条——真实故障驱动(分时挂死+deploy 死锁),非降噪失效;12-18 noise 类(digest 吸收)29 条/real 18 条,吸收机制正常。

### 1.4 12-18 deploy 失败链(已闭环)
- 直接根因:static-site 的 app.min.js 当前 77967d7c ≠ git HEAD(d1ad649f8)重建 07d63db5 ⇒ deploy.sh 版本一致性校验 FAIL(§24⑤ 防孤儿快照)阻断发布 ⇒ 公募日更 16:20/17:00 两轮、lhb 18:59、futures 19:45/21:20 各轮、etf_national_team 20:21、turnover 22:16 全部尾段 deploy/R2 exit=1。
- 修复:#398(commit 3073e2750「main 补 min+bump 解锁 deploy 校验3 死锁」,12-19)。验证:12-19 update_all deploy 17:58:43 退出码=0;线上 app.min.js 现为 07d63db5 四处一致(见 4.4)。
- 同日晚 turnover-backfill R2 上传 0/3 失败(export proof changed before PUT 保护拒传,提示「git 渠道随次日 deploy 追上」)——已验证追上(见 4.2)。

### 1.5 #401 分时链根修 + 三新监控通道
- 代码已部署云上:trade-data 树 scripts/schedule_monitor.sh 含 UNIT_HANG_THRESHOLDS/missed_chain(10 处匹配);app/collector/index_backfill.py:243-247 daemon 线程+join 兜底。
- B 项 systemd 外层墙生效核对(systemctl show):intraday=1h / update-all=3h / turnover=4h50min / backfill-evening=1h30min,与 commit bfacc3e62 登记一致。
- 部署(12-19 19:24 合并)后零触发(周末无盘中任务,属预期);12-18 13:23:33 intraday 被 signal 杀(journalctl Failed with result 'signal')为当日挂死进程的干预终止。
- 首个交易日实战验证 = 12-21(周一),报告落档时点尚未发生,标注为待观察。

### 1.6 #402 状态灯降级判据
- 线上 overview.json collect_health.level=warn(此前 error),items[0] = 「[持续3天 已知故障] sentiment R2上传异常: TimeoutExpired …」——错误类型签名降级判据生效(3 天凑满降级黄点)。
- 底层事实:sentiment_r2_upload 每交易日 18:11~18:14 一条 error TimeoutExpired(云上 collect_log 12-09/10/11/14/15/16/17/18 共 8 个交易日),主链 R2 上传超时未根治,靠 deploy 段 16 秒兜底传成功;ok 补写翻转路径(12-19 新代码)待 12-21 首验。

### 1.7 覆盖面(查了没问题)
- alert_daily.json 当日(12-20)total=0 无告警;digest 摘要 12-17/18/19 各 10/10/5 条正常合并。
- r2_upload_async 锁跳过(12-19 02:24,recorded_terminal)为良性跳过(同 run 已有 done/superseded 终态记录)。
- alert_domains.json / info_log.jsonl 无异常;台账 jsonl 解析 137/137 行无坏行。

---

## ② 仿真交易域 — 评级:健康(1 个待首验观察点)

### 2.1 账本一致性(159103 对账,云上 sim_trade.db 只读)
- 买:2026-12-03 09:50 16600 份 @0.600(price_kind=open,execution_mode=NULL=legacy 口径,L65 修复前的历史行,契约允许保留不重算);卖:2026-12-16 14:55 16600 份 @0.5976(sina_5m_bar close + 滑点,feasibility=ok)。份额 16600↔16600 平,单笔盈亏 -44.8 元(-0.45%),fees/slippage 字段完整。
- 双层结算结构正常:12-16 provisional 记录后在 22:45 confirmed 批次生成 supersedes 行,收盘价结算口径一致。

### 2.2 近 3 日零成交 = 无信号(设计内),非断档
- nextday_plan.json(12-18/12-19 两日)empty=true:候选 4 个全部被降亏过滤/流动性条件拦下,无 buy 候选 ⇒ 12-19(非交易日跳过)/12-20 无成交属设计内空仓。
- simtrade.json(线上)positions=0、capital 完整、last_update 对齐;看门狗 check_simtrade_health 15 分钟周期静默(无 critical)。

### 2.3 quote_at_action 成交价契约(L65,docs/auto-trade/execution-semantics-contract.md)
- sell 侧已合规实证:12-16 卖出 3 笔全部带 execution_mode=quote_at_action + bar 源 sina_5m_bar + 动作时点(14:55)可成交校验,无一回退开盘价。
- buy 侧 7 笔全为 legacy(12-03~12-12,execution_mode NULL)——新契约代码上线后的**首次买入尚未发生**,待下次买入信号首验(12-21 起观察)。

### 2.4 看门狗与导出链
- simtrade-export:12-18 22:16 被 systemd 5min 外层墙杀(TimeoutStartSec 生效的实证,#401 B 项),12-19/12-20 秒级完成恢复。
- fill_failed 类 10 条全部落在 11-24~11-30(akshare 数据缺失旧链问题),12 月以来 0 条。

### 2.5 覆盖面(查了没问题)
- 账本跨表核对:positions/trades/capital 三表同 run_id 份额与资金连续,无孤儿行;simtrade_signal 表状态机(仅 pending/expired 状态,无悬挂 buy)。
- 12-17 以来 trade_sim 相关告警仅 simtrade_export 重试类 ops 条目,已被 #401 外层墙覆盖。

---

## ③ 采集/定时任务域 — 评级:健康

### 3.1 timer 全量与漏跑
- 云上 systemctl list-timers 33 个 timer 全部有下次触发时间(无 n/a);抽 12 个关键 unit 核对 journalctl 近 3 日运行记录,与登记时点一致。
- 近 3 日(12-17/18/19)216 轮应跑任务,漏跑 0;「跳过」均为设计内(非交易日 daily_brief range 降级、周末无盘中任务)。

### 3.2 12-18 集中故障复盘(全部同因,已闭环)
- public-fund-daily 16:32/17:09(指数源 baostock 超时后叠加 deploy 锁)、lhb 18:59、futures 19:52/21:35、etf_national_team 20:21、turnover 22:16 —— 全部为 #398 deploy 死锁的下游表现(尾段 deploy/R2 exit=1),数据段采集本体成功;12-19 同批任务全部恢复成功(17:50 update_all 全链 17:58:43 退出码 0)。
- 12-18 16:31 critical(deploy_check_version_fail)与 12-19 00:16×2 为同根因首次/重试记录,修复后无新增。

### 3.3 时点四副本一致性机检
- systemd_timeout_gradient_audit.py --check-doc(doc==快照)PASS;--check-snapshot(快照==云上真实 unit,115 unit 逐字段)PASS —— 全量核对无漂移(此前只核对过 4 个代表 unit,本次全量 115 个)。

### 3.4 资源与覆盖面(查了没问题)
- 磁盘 74%(15G 余,根分区)/内存 62%,无压力;update_all 并行流水线无 DB 锁告警;12-19 指数/行业源(baostock→腾讯兜底)正常切换无人工干预;公募日更 12-19 净值采集 24475 行成功。
- daily_brief:12-18 20:40 三封(邮件/飞书/摘要)正常;12-19 周六 range 降级契约生效(设计内)。

---

## ④ 数据产物/部署域 — 评级:健康

### 4.1 static-site 数据新鲜度
- 云上 trade-data/static-site/data/overview.json:date=20261218(最近交易日 12-18 周五),mtime 12-20 02:08(verify-r2 补传链更新);board_etf_map/simtrade/signal_stats 同批对齐。
- nextday_plan.json empty=true(与 2.2 节一致,候选全被过滤);simtrade.json positions=0。

### 4.2 R2 一致性(7 文件逐位 md5 比对,云上 vs R2 公开桶)
- 全部一致:overview.json a725991a / board_etf_map.json 81dff078 / simtrade.json 8c764049 / signal_stats.json 5512cdf2 / a-stock-3y 5ec5cccf / a-stock-5y 6d73d1ce / a-stock-all 03484d81。
- **turnover 追上验证 PASS**:12-18 turnover-backfill R2 直传 0/3 失败(export proof 变更保护拒传),提示「git 渠道随次日 deploy 追上」——实测 12-19 deploy 后 R2 turnover 产物与云上逐位一致,兜底链有效(#397 派单时的设计承诺兑现)。

### 4.3 12-19 发布链(update_all 17:50)
- deploy 段 17:58:43 退出码 0;static-site git push 正常(#398 修复后首跑);版本串 bump 链正常(见 4.4)。

### 4.4 三站一致性(§22)
- 三域名(ss.fx8.store / sss.sugas.site / s.sugas.site)线上 overview __build.json:v=20261219、build_id=20261219-a690,三站一致。
- app.min.js md5=07d63db52925209191a9650effae0de7,三域名+云上 static-site 四处一致——12-18 漂移事故(77967d7c 旧指纹)已由 #398 修复闭环,§24⑤「内容哈希==引用版本串」校验恢复正常拦截位。

### 4.5 verify-r2(#397 per-key 时窗门控)
- 12-20 02:15 正常运行:5 个时窗错位 key 按新规则豁免(正主当日未跑不计数),自动补传 etf_national_team-1m/1y/3m/6m + schedule_stats.json;无 FAIL 级错误。
- 12-19(周六)当日无正主任务 ⇒ 门控豁免符合设计(修复前会误报 6 个 key)。

### 4.6 CI 与 Pages(顺带记录)
- GitHub Actions 近 3 次 main run:#1225(054d0818a 集成 merge)FAIL、#1226(8f1f50750)FAIL、#1227(30213deed 纯 docs)SUCCESS——失败均为 quality-gate-static 第⑧步(算法核心 pytest),同代码族红绿不稳定 = ⑧ 步 flaky 已知问题(任务书背景项,非本任务修复范围,CI 红本机复现诊断另见独立报告)。
- GitHub Pages #4563 success,站点静态发布正常。

### 4.7 覆盖面(查了没问题)
- 线上三域名 overview.json curl 均可达(浏览器 UA);simtrade/signal_stats JSON 字段完整无残缺;备站(s.sugas.site)数据同步正常。

---

## ⑤ 总结论

### 5.1 评级表
| 域 | 评级 | 一句话 |
|---|---|---|
| ① 告警 | 健康 | 去重/降噪正常;两个怀疑窗口系统侧本无 critical 要发(真实故障都是 ops 级已外发);#401/#402 已部署待 12-21 首验 |
| ② 仿真交易 | 健康 | 账本自洽、契约合规(买入路径待首验);近 3 日零成交=无信号设计内 |
| ③ 采集/定时 | 健康 | 33 timer 全推进、3 日 216 轮漏跑 0;12-18 集中故障同因已闭环;机检双 PASS |
| ④ 数据产物/部署 | 健康 | R2 7 文件逐位一致、turnover 兜底追上;三站版本串一致;CI ⑧ 步 flaky 待修 |

### 5.2 问题清单(只报不修,分级)
**P1(建议尽快处理)**
- P1-1 情绪速递邮件(daily_summary_email)12-01 起断发 14 个交易日:根因 = scripts/daily_summary_email.py:137 `from app.fx_contract import active_score_version` 无保护 import,该脚本在 scripts/ 下以 `python scripts/daily_summary_email.py` 方式运行时 sys.path 不含仓库根 ⇒ ModuleNotFoundError ⇒ 整封邮件失败;引入于 11-30 commit 13ab31a78(fx 阶段二)。云上 12-01~12-18 每日 update_all_*.log 均有 Traceback 实证。修复方向:try/except 降级 import 或运行方式改 `python -m scripts.daily_summary_email`。
- P1-2 kelly_coverage severe 断档:signal_key=20261216|us_dji|buy 冻结 ETF 513400,depth=2(断档诊断文件 data/audit/signal_gap_diagnostics/28d1688bc83145f99579f6642c1bcf8d.json),check_data_gap_alerts.py:1478 判定 severe;12-17~12-19 未再加深,但无人工核对记录——建议人工核 513400 是否真无该日买入信号(数据缺 vs 真无信号)。

**P2(观察/择期)**
- P2-1 sentiment_r2_upload 每交易日 TimeoutExpired(18:11~18:14 一条 error),主链靠 deploy 段 16 秒兜底;#402 ok 补写翻转待 12-21 首验后看是否仍需根治上传超时本体。
- P2-2 监控 stats 视图滞后假 active:etf_national_team 实际已恢复但 stats 仍记 exit=1(当日末态覆盖前的时间窗展示),易误判;可考虑恢复事件翻转 stats。
- P2-3 app.min.js 指纹漂移模式(#398 类)存在复发土壤:worktree/分支上手工改 static-site 后未走 deploy 链就会再触发;闸门已拦截,但建议加「static-site 产物 mtime 与 git HEAD 比对」前置提示。
- P2-4 CI quality-gate-static 第⑧步 flaky(#1225/#1226 同代码族红绿不一),影响 main-merge 自动判绿可靠性。
- P2-5 云上磁盘 74%(15G 余),暂无压力,列入月度观察。

### 5.3 12-21(周一)首个交易日观察点(修复后首验清单)
1. #401 三新监控通道(UNIT_HANG_THRESHOLDS/missed_chain≥3 聚合/stale 交叉)首次实战;
2. #402 状态灯 ok 补写翻转(sentiment R2 上传若当日成功,黄点应翻绿);
3. #397 verify-r2 全量对账(交易日正主链全跑)+ turnover-backfill 21:10 重试窗口;
4. 仿真交易 quote_at_action 买入路径首验(下次买入信号时);
5. kelly_coverage 断档是否加深(P1-2)。

### 5.4 复现命令锚点(关键结论可复核)
- 台账:`ssh -i ~/tdsignal.pem ubuntu@122.51.111.173 "grep -c '' /home/ubuntu/code/trade-data/data/alerts/alert_ledger.jsonl"`(3166 行)
- 去重状态:`ssh ... "python3 -c \"import json;d=json.load(open('/home/ubuntu/code/trade-data/data/alert_state.json'));print(len(d))\""`
- timer 全量:`ssh ... "systemctl list-timers --all | grep -c '^trade-'"`
- 机检:`ssh ... "python3 /home/ubuntu/code/trade-data-signal/scripts/systemd_timeout_gradient_audit.py --check-doc"`(PASS)
- R2 比对:线上三域名 curl 落盘 md5 vs 云上 static-site md5(4.2/4.4 节数字)
- CI:`curl -s "https://api.github.com/repos/xp13465/trade-data-signal/actions/runs?per_page=3"`

### 5.5 覆盖面总清单(查了没问题的项)
告警:alert_daily 当日 0 告警 / digest 三日合并正常 / r2_upload_async 锁跳过良性 / 台账 137 行无坏行 / SEVERE_PREFIX 统一。仿真:positions-trades-capital 三表核对 / fill_failed 12 月 0 条 / simtrade-export 恢复。定时:33 timer 全推进 / 216 轮漏跑 0 / daily_brief 三封+非交易日降级 / 指数行业源切换正常 / 公募净值 24475 行。部署:R2 7 文件一致 / 三站版本串一致 / app.min.js 四处一致 / Pages 正常 / 备站同步正常。资源:内存 62% / DB 无锁告警。

---

## 勘误(2026-12-20 P1-2 核验后补,主控)

P1-2 处置结果(全文见 docs/ops/kgap-research-20261220.md + pending-index #405):**核清=无需处置**。本报告两处口径修正:
1. §1「12-17~12-19 未再加深」不准确——12-19/20 无新归档是因为检查器 timer 周末不跑(OnCalendar=Mon..Fri 22:35),非「未加深」的观察证据;实际 12-19 17:50 update-all 已自愈。
2. P1-2 引用的诊断文件 28d1688b… 是 12-18 22:35 的过期快照;当日最新状态以 DB/R2 实测为准(us_dji@20261216 已入账 buy_price=1.173951 持有中)。

P1-1 处置结果:修复已合入 main(cb07fd0f3,CI 三工作流绿),详见 pending-index #404;观察锚点=12-21 17:50 速递恢复。
