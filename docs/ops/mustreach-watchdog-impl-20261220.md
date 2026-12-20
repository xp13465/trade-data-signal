# #407 每日必达清单看门狗 · 实施报告(2026-12-20)

分支 `feat/mustreach-watchdog-20261220`(base=origin/main @72d97122f);设计唯一权威 =
`docs/ops/mustreach-watchdog-design-20261220.md`(已验收 v1 范围, 本实施**只做设计 v1, 不扩 scope**)。
本报告四件套之一(本体), 配套: 生成源=本分支 diff、测试=`scripts/tests/test_mustreach_watchdog_20261220.py`、
fixture=`scripts/tests/fixtures/alert_ledger_20261125_20261218.jsonl`(云上真实台账只读副本)。

## 1. 改动文件清单

| 文件 | 改动 |
|---|---|
| `scripts/check_data_gap_alerts.py` | 新增 checker 16/17/18 三函数(`check_mustreach_deliveries` / `check_mustreach_files` / `check_mustreach_db`)+ 常量段(`_MUSTREACH_DELIVERIES`/`_MUSTREACH_DB`/`MUSTREACH_*`)+ run() 注册 3 行 + 模块 docstring 条目(+428 行, 零改动既有行) |
| `scripts/tests/test_mustreach_watchdog_20261220.py` | 新增, 19 用例覆盖 E1-E8, 断言计数下限 55 |
| `scripts/tests/fixtures/alert_ledger_20261125_20261218.jsonl` | 新增, 云上 alert_ledger.jsonl 只读截取(437 行, A1-A5 五类 subject, 2026-11-25~12-18) |
| `docs/ops/alert-checker-registry-20261015.md` | §2.7 新批次登记(#53-55, 三函数 14 产品键, 四元组 severe/86400/data-gap/首报必达) |
| `docs/ops/mustreach-watchdog-impl-20261220.md` | 本报告 |

不建新 unit/timer、不动四副本(甲方案: 复用云上 22:35 trade-check-data-gap 挂载)。

## 2. 实现要点(对照设计)

- **A1-A5(台账)**: 判据=台账 subject 行, 日期从 subject 而非 ts 取(主速递晚发时 ts 可能跨日)。
  提取器用 `len(prefix)` 切片防手数错偏移; A1/A2 ISO 带横线、A3/A4/A5 YYYYMMDD(云上实样核对)。
- **deadline 机制**: `D* = 截止已过的最近交易日`; 检查时刻未过截止(在飞)→ 断言 T-1, 零误报。
  A1 23:26 / A2 21:05 / A3 23:10 / A4 21:25 / A5 22:30(= schedule 时点+TimeoutStartSec+30min 缓冲, 设计 §4.2 表)。
- **B1-B4(前端产物)**: B1 `summary_history.json` items[0].date 落后当日 ≥1 → severe; B2 `daily_brief.json`
  meta.date 落后 T-1 ≥1 → severe; B3 工作日 mtime 滞后 >6h → warn; B4 交易日 lab 族 mtime < 当日 19:00 → warn。
- **C1-C5(DB)**: MAX(date) 落后最近交易日 ≥N=2 → severe(跨市场假日/晚发布留 1 天裕量);
  us_futures 整族 `LIKE 'us_futures_%'`; gold/oil 周六夜盘超前写 → 判据天然容差。
- **键与抑制通道**: 告警键 `mustreach:{product}` 走 run_alerts 的 `data_gap_alert_state.json`
  每日一发+恢复语义; **不传 notify dedup-key、不进 alert_state.json**(设计 §4.3); 测试
  `test_e5_no_dedup_key_path` 用源码形状断言防回潮。
- **不可判定(L60 家族)**: 台账缺失/全垃圾行/21 天窗口内零行 → 独立 warn 键
  `mustreach:ledger_unreadable`, detail 写明缺失文件+期望格式, **不判全表缺失**。
- **A5 条件语义(实际采用口径)**: `signal_daily[D*] 有信号行` 且台账无该日「买卖点信号」subject 行
  → warn。不查 signal_notified.json(落签即真发出, 「有信号但台账无行」已涵盖盘中推失败+收盘断发两种形态);
  当日无信号行 → 不发信号邮件是设计内(check_signals 无新信号 return 0), 不告警。
- **非交易日不判**: 三函数入口均 `t not in ds → return []`(B3 另加 `weekday()<5` 工作日条件, 设计 §2 表原文)。

## 3. 与设计报告的出入(4 处, 全部上报)

1. **计数 12 vs 14**: 设计 §0/§3.3 写「12 项新增」但 §2 表枚举合计 14 项(A1-A5=5+B1-B4=4+C1-C5=5)。
   **按枚举实现 14 键**(枚举是逐项拍板的权威, 计数是笔误); §6 登记口径按枚举 14 键。
2. **C1 us_dji 落表纠正**: 设计 §1.2 写「daily_metric.us_dji」, 云上实测在 **sentiment.db 的
   index_daily 表**(index_id=us_dji/us_ixic/us_spx/us_ndx, us_stock_morning.py upsert_index_rows 落表);
   按实测落表实现。
3. **B2 判据字面会误报**: 设计 §4.1 字面「meta.date == D*」——正常日 gen_daily_brief 20:40 当日写
   meta.date=T(超前于 D*=T-1), 字面相等判定每天误报。改用 `_trading_days_gap(meta.date, D*)>=1`
   (落后才报, 超前天然通过), 语义与设计意图一致。
4. **C5 与 check_fund_freshness 重叠**: a_fund_margin 已有 checker 11 覆盖(N=2 warn/5 severe),
   设计拍板保留双覆盖; 本键 N=2 直 severe(产物级口径)。已知非缺陷。

另: 设计 §8 复现命令里的 stock_data.db 路径有误(云上无此库), 已按 sentiment.db 实测。

## 4. 测试(E1-E8)与关键证据

- **单文件**: `python3 -m pytest -q scripts/tests/test_mustreach_watchdog_20261220.py` → **19 passed**。
- **E4 真实台账回放**(fixture=云上 11-25~12-18 真实台账只读副本):
  - 12-18 23:30(当日截止全过): 唯一告警 `mustreach:daily_summary_main` severe,
    标题「已连续 **14 个交易日**缺失」(12-01~12-18 断档段, 逐日计数 1→14 递增全断言);
  - 真实巡检时点 22:35(A1 截止 23:26 未过): 计 **13**(断言 T-1, 不虚报 14, 在飞零误报);
  - **A2/A3/A4/A5 断档期零误报**(fixture 里这四类 14 个交易日全在档, 检测也零误报)。
- **E5 变异红**(删 run() 注册行 `findings += check_mustreach_deliveries(repo, today)`):
  `test_e5_source_shape_run_registration` 确定性红(1 failed), 还原后 19 passed 全绿;
  另有持久化形状守卫(ast 提取 run() 源块断言三行注册, 删任一行必红)。
- **E2 三形态**(文件缺失/全垃圾行/窗口内零行)均出独立 warn 键 `mustreach:ledger_unreadable`,
  不判全表缺失。
- **L51 时敏**: 被测函数取 `today` 参数注入, 全用例显式 `datetime(2026, 12, 18, …)` 冻结, 不依赖真实
  today(不替换标准库 date 类)。
- **零外发**: 三函数为纯只读判定, 不 import notify、不碰 run_alerts, 全用例无发送路径。

## 5. 全量 pytest(L52, 末行原样)

```
6959 passed, 7 skipped, 176 subtests passed in 986.97s (0:16:26)
```

(pytest 退出码 0, 无 failed; 末行原样, 未删计数未美化, L56)

## 6. L59 独立断言面对账

新常量(`_MUSTREACH_DELIVERIES`/`_MUSTREACH_DB`/`MUSTREACH_LEDGER_WINDOW_DAYS`/`MUSTREACH_MAX_BACK`/
`MUSTREACH_LEDGER_KEY`/`MUSTREACH_DB_SEVERE_BACK`/`mustreach:`)全仓 grep:
- `ops/monitoring/tests/smoke_local.py` 的 `registry_services==47` 统计源=gen_schedule_stats.py 的
  systemd unit 登记(TASKS/TASK_UNITS), 本改动不建 unit 不触该表 → 无需同步(证据: ops_monitor.py:231 load_registry);
- 告警 checker 登记表(alert-checker-registry doc)无数值断言脚本(alert_weekly_review.py 只引用不计数);
- `test_222` 对本文件的形状守卫(ts_cands/KELLY_BACKTEST_FILE 不在源)不受影响。
结论: **无独立断言面需要同步**。

## 7. 边界维度清单(七轴, tester skill §5.3.1; 供 reviewer §10.8 独立复核)

| 维度 | 测/不测 | 理由(来源) |
|---|---|---|
| ①时间(时点/时区/跨日) | 测 | E3/E4: 22:35 vs 23:30 两时点、截止前后、非交易日、周末(B3)全覆盖; L51 冻结运行日 |
| ②数据形态(缺失/空/脏/部分) | 测 | E2 三形态(缺文件/垃圾行/窗口零行)、E7 零行、E8 文件缺失/不可解析; 台账 ts 窗口过滤 |
| ③规模(数据量级) | 测部分 | fixture=真实 437 行回放; 全量台账 3166 行只做窗口截取设计(21 天), 未在测试中跑全量(同构逻辑, 标注) |
| ④并发/竞态 | 不测 | 三函数纯只读(只读 DB mode=ro + 只读文件), 与生产链写路径无共享写点(设计 §4.4-4 不级联) |
| ⑤权限/环境(mac/云上) | 测部分 | 本机 pytest + 云上事实已实测核对(台账/DB/文件实样, 设计 §1.2); 云上 22:35 真跑验证归主控 §0 上线验证 |
| ⑥恢复/回退 | 测 | run_alerts 恢复语义为既有机制(E1/E4 断言告警出现, 恢复路径复用既有 run_alerts 测试面, 不重测既有机制); 上线回退=移除 run() 三行注册即可(已变异验证可发现) |
| ⑦误报/漏报双面向 | 测 | 误报面: E3 在飞零误报/E4 A2-A5 零误报/E7 lag=1 裕量/gold 超前/全在档零告警; 漏报面: E4 断档段逐日 1→14 全红、E5 删注册必红、E1 当日缺即红 |

## 8. 举一反三清单(§23.3)

同模式(「产物在不在」级兜底)还被谁用/相关展示位:
- **台账 subject 消费方**: 本实施为首个读 alert_ledger.jsonl 的 checker(此前只有 alert_weekly_review.py
  周度审计读)——A1-A4 判据的 subject 前缀如未来改文案, 前缀常量段集中登记(便于同步);
- **static-site/data 产物消费方**: summary_history/daily_brief/news/lab 前端展示位与 B 族判据同源;
  若未来文件改名/改结构, B1/B2 的「文件缺失→缺报」分支会兜住(不会静默漏);
- **daily_metric/index_daily 指标**: C 族键集与 width_freshness/fund_freshness 部分同表不同键,
  键集独立无共享常量(双方各自维护, 指标名变更由「无任何数据」分支显性报出)。

## 9. 未尽事项/上报

- 云上 22:35 首次真跑验证(线上告警通道/文案渲染)归主控 §0 上线验证三查;
- 美股假日「最多连续撞 1 个 A 股交易日」未逐年全量核对(设计 §7 边界①, N=2 已留裕量);
- B4 lab mtime 对「部署链 touch」可能假绿(设计 §7 边界②, 低档 warn 已降险)。

## 10. 恢复/回退

回退 = revert 本分支 merge; 单独停用看门狗 = 删 run() 内三行注册(测试形状守卫会红, 提示有意为之)。
