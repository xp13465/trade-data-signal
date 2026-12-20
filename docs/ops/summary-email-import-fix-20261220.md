# P1-1 修复报告:情绪速递邮件断发 14 个交易日(import 断链)

- 日期:2026-12-20
- 任务:体检 docs/ops/health-audit-20261220.md P1-1,用户拍板「修」
- 分支:feat/summary-email-import-fix-20261220(base = origin/main 449af90e9)
- 改动文件:scripts/daily_summary_email.py(+21 行含注释)/新增 scripts/tests/test_summary_email_import_fix_20261220.py

## 1. 依据(§5.9 三验齐,全部实测)

- ① 问题真实存在:云上 data/logs/update_all_20261218_1750.log 逐字 Traceback——
  daily_summary_email.py line 1722 <module> → 1718 main → 1622 _run_main → 137 load_summary_item →
  ModuleNotFoundError: No module named 'app'。本地复刻复现(修前红,详见 §3)。
- ② 根因已定位:scripts/update_all.sh:447 以 "$PY" "$REPO/scripts/daily_summary_email.py" --mode main
  直跑脚本(非 python -m),sys.path[0]=scripts/ 不含仓库根;daily_summary_email.py:137(修前行号)
  load_summary_item 函数内 from app.fx_contract import active_score_version 崩。引入于 11-30
  commit 13ab31a78(fx 阶段二)。文件内既有锚点::91 只插了 scripts 目录;:1472 的 _is_trading_day
  有 REPO 注入但只在其函数体内(且仅 supplement 路径调用),兜不住 main 路径 :137。
- ③ 修复机制可达:把 REPO 注入提升到模块级(import 本模块即生效),云上单仓
  REPO=/home/ubuntu/code/trade-data 含 app/(云上实查 ls 命中,app/fx_contract.py 含
  active_score_version),本地 trade-data/app 为 symlink 指向 trade/app(check_signals.py:39
  注释实文),插 REPO 两种布局均可 import。本修复非新发明:同族事故已有两次同款修复先例——
  scripts/gen_rss.py:17-25(2026-12-03 告警降噪批 A,注释原文「deploy.sh 直接执行时
  sys.path[0]=scripts/ 不含仓库根…ModuleNotFoundError」)、scripts/gen_daily_brief.py(2026-11-12,
  gen_rss 注释引用)。本次是同族第三例、最后一个漏网点。

云上环境核验(ssh 只读):unit trade-daily-summary-supplement.service 的
Environment=REPO=/home/ubuntu/code/trade-data;ExecStart 直跑脚本;
python3 -c "from pick_repo import data_root; print(data_root())" → /home/ubuntu/code/trade-data。

## 2. 修复内容(语义不变 + 兜底)

scripts/daily_summary_email.py 两处:

1. 模块级注入(REPO 定义之后,复用文件内既有 REPO = data_root() 口径):
   if str(REPO) not in sys.path: sys.path.insert(0, str(REPO))
   与 gen_rss.py / check_signals.py 同款写法。
2. load_summary_item 内 import 兜底:import/取契约失败 →
   log.warning("FX 契约校验不可用…暂停当前摘要通知") + return None,
   与既有「fx_contract 不匹配 → 暂停」分支同语义——绝不静默放行含未验证 FX 的摘要。
   判定语义一条未变:匹配 → 返回条目;不匹配 → 暂停;校验不可用 → 暂停。

实现预期达成(§5.7②):修复前同调用必崩 ModuleNotFoundError;修复后同调用不崩,
契约匹配返回条目 / 不匹配暂停+warning(云上与本地双实测,§3)。
主链恢复预期:代码合 main + 云上 git pull 后,下个交易日(12-21 周一)update_all 17:50
main 模式恢复「飞书报告群」发送(注:2026-10-27 拍板后情绪速递走飞书 report 群不发邮件;
「邮件断发」= 速递通知断发的用户视角)。

## 3. 证据用例(§5.7③,事先写定后逐条跑)

- ① 修前红/修后绿(subprocess 复刻云上调用形态,环境剥离仓库根):
  - 云上(修前,2026-12-20 09:43 实跑,只读 dry-run):
    cd /tmp && .venv/bin/python /home/ubuntu/code/trade-data/scripts/daily_summary_email.py 20261218 --mode main --dry-run
    → exit=1,ModuleNotFoundError: No module named 'app'(:137,与 17:50 生产 Traceback 逐字同栈)。
  - 本地修前红(HEAD=449af90e9,修复前源码):
    git show HEAD:scripts/daily_summary_email.py > scripts/tmp_dse_prefix_20261220.py
    + 造临时 static-site/data/summary_history.json(含 20261111 item)
    + cd /tmp && env -u REPO -u GIT_REPO -u MAIN_REPO -u PYTHONPATH python3 <worktree>/scripts/tmp_dse_prefix_20261220.py 20261111 --mode main --dry-run
    → exit=1,line 137 … ModuleNotFoundError: No module named 'app'(/tmp/prefix_out.txt)。
  - 本地修后绿(同环境同命令跑修复后脚本)→ exit=0,且 __probe__ 假契约正确触发
    「摘要含未验证FX,须先重算,暂停当前摘要通知」(不匹配语义未变)。临时文件用完即删,
    git status 仅剩预期改动。
  - 以上固化为 pytest 回归用例 test_cloud_shape_direct_run_no_crash(cwd 剥离仓库根 +
    env 剥 REPO/GIT_REPO/PYTHONPATH 直跑脚本断言 exit 0 + 无 ModuleNotFoundError + 暂停语义在位)。
    修前红不固化为 pytest 用例的原因:需 git show <base> 取旧对象,CI shallow clone(fetch-depth=1)
    可能取不到 base commit 对象会假红;修前红以云上日志实锤 + 本地实跑输出双重留证于本报告。
- ② 不匹配仍暂停:test_unmatched_contract_pauses(fx_contract=__never_match__ → None + warning)。
- ③ 正常路径返回条目:test_matched_contract_returns_item(用真实 active_score_version() 值写入 item → 返回该条目)。
- ④ 兜底语义:test_import_failure_fallback(sys.modules 置 None 使 import 必抛 → None + warning,不放行不崩)。
- ⑤ 形状守卫:test_repo_injected_into_syspath(导入后 str(REPO) in sys.path + 源码保留注入行与兜底文案,防重构静默删)。

新增测试单跑:5 passed in 0.12s。

## 4. 同类面排查(§23.2/§23.3,全集非抽查)

方法:grep -rln "from app\.|^import app$|^from app import" scripts/*.py → 44 个文件全集,
逐个核「sys.path 注入是否在首个 app.* import 之前 / 调用形态是否直跑」:

| 处置 | 文件 | 结论 |
|---|---|---|
| 修复 | daily_summary_email.py | 本案 bug,已修(模块级注入+兜底) |
| 无风险登记 | collect_fof_nav.py | 顶层 from app.collector...(:87)无注入,但调用形态=python -m scripts.collect_fof_nav(run_fof_nav_collect.sh:29 / run_fof_nav_backfill.sh:30,模块模式 cwd=仓库根在 path)→ 不触发,不修 |
| 无风险 | 其余 42 个 | 均在首个 app.* import 前有仓库根注入,或函数内 import 前就地注入(standby_sync.py:912 / signal_kelly_snapshot.py:440 / gen_rss.py:24 / gen_daily_brief.py:70 等) |

42 个文件注入锚点清单:backfill_direct_metrics(:53)、backfill_fund_nav_null_days_251(:42)、
backfill_fund_nav_pct_252(:62)、backfill_futures_acc(:21)、backfill_futures_acc_7_15(:18)、
backtest_alert(:24)、brief_push(:94)、build_board_etf_map(:30)、check_data_gap_alerts(:143)、
check_data_integrity(:209/:1055/:2483)、check_fof_backfill(:64)、check_futures_deploy_needed(:193)、
check_fx_activation(:15)、check_lhb_rzhb_deploy_needed(:195)、check_north_gap_backfill(:23)、
check_nt_signals(:30)、check_signals(:44)、collect_roadb_indices(:17)、detect_intraday_anomaly(:37)、
export_alert(:32)、export_alert_analyze(:34)、export_etf_hist(:59)、export_etf_score_list(:86)、
export_fund_nav(:92)、export_fund_score(:37)、export_notifications(:42)、export_offshore_fund(:37)、
fx_cnh_activate(:24)、gen_daily_brief(:70)、gen_rss(:24)、nextday_plan_generator(:84)、
repair_index_pct_null(:38)、retry_failed_metrics(:56)、signal_kelly_backtest(:49)、
signal_kelly_backtest_bond(:36)、simulate_trade(:29)、standby_sync(:912)、test_ai_macro_hit_filters(:29)、
test_queries_regression(:21)、upload_r2(16 处)、us_stock_morning(:41)。

同族事故史(防重犯登记):gen_daily_brief(2026-11-12 修)→ gen_rss(2026-12-03 修)→
daily_summary_email(本案,2026-12-20 修)。三者根因完全相同:「脚本直跑形态 + 函数内/模块内
app.* import 无仓库根注入」。daily_summary_email 是 11-30 13ab31a78 引入的新消费点,
当时未同步做注入(该 commit 引入 :137 的 import 但没跟 gen_rss 同款修复)。

## 5. 派单要求 5:supplement unit(20:25)exit=0 且 1 秒退出——结论:未被此 bug 断,无吞错

云上 journalctl -u trade-daily-summary-supplement + data/logs/daily_summary_supplement_launchd.err
逐日实查:12-14 至 12-18 每个交易日 20:25 均有「✓ 飞书报告群已发送:[补充速递·T日] …」——
supplement 链一直在正常发,exit=0 且 1~2 秒 = 飞书发送真实耗时(journal 显示 Consumed 1.0~1.2s CPU)。
原因(代码路径确定性):_run_supplement(:1661)不调 load_summary_item,其交易日闸门
_is_trading_day(:1472)函数体内自带 REPO 注入后再 import app.calendar,所以 supplement 从未踩 :137。
12-19/20 周末日志「非交易日,跳过」亦正常。

## 6. 边界维度清单(③实施关出口,tester skill §5.3.1 七轴)

| 维度 | 测/不测 | 理由(来源) |
|---|---|---|
| 输入域 | 测 | summary_history.json 缺失/无匹配日期/不匹配契约/匹配契约(既有用例+新增②③④;①覆盖缺失路径 exit 0) |
| 状态组合 | 测 | FX_ACTIVATION_ENABLED 开/关下 active_score_version 取值一致性由用例③动态取真实值覆盖(不写死契约字面量,免 L51 跨天/env 漂移假红) |
| 时序 | 不测 | 修复点为 import 可达性,无时间语义;用例全部显式传日期,被测代码无 today() 依赖(改动点不涉时序) |
| 上下游依赖 | 测 | update_all 17:50 直跑形态=子进程用例①复刻;supplement 路径云上实测正常(§5) |
| 极端值 | 不测 | load_summary_item 对非法 item 已有 isinstance 防御(未改动该段;改动仅 import 环节) |
| 回退路径 | 测 | 兜底分支用例④:import 不可用 → 暂停通知而非崩/放行(派单要求 1 的安全路径) |
| 并发与重入 | 不测 | sys.path.insert 幂等(有 not in 守卫);脚本为 oneshot 单进程,无重入面 |

## 7. 测试(全量,原样末行)

- 新增用例单跑:5 passed in 0.12s
- 全量(scripts/tests/,L52 铁律):nohup … pytest -q scripts/tests/ > /tmp/fulltest_fixmail_20261220.log
  原样末行(2026-12-20 本机 venv 实跑,1002.37s):
  `6940 passed, 7 skipped, 1 warning, 176 subtests passed in 1002.37s (0:16:42)`(0 failed)

## 8. 后续(主控动作)

1. reviewer 审查 → main-merge 合入 → 云上 git pull(main-merge 内建同步)。
2. 观察锚点回核:12-21(周一)17:50 后查 data/logs/update_all_*.log main 模式
   「✓ 飞书报告群已发送:[情绪速递·T日]」。
3. 历史断发期(12-01~12-18)是否补发:默认不补(速递是时效性内容,隔日无意义);
   是否补发由用户拍板,不自行决定。
