# #467 同花顺反爬修复遗留收尾批实施报告

- 日期:2027-01-01 | 实施 agent(implementer) | 分支 `feat/thsc467-followup-20270101`(base = origin/main @ 99b2437b9)
- 任务来源:用户 2027-01-01 拍板「加固/修掉」;任务书 5 项(T1-T5)
- 依据:#467 审查报告 /tmp/thscreview-467-report.md 3 条 P2(P2-①文案归因单一 / P2-②计数账错 / P2-③阈值盲区)+ pending-index #467 行「boards 段同病待拍板」+ #468 lock 伪 ENOENT 修法(git show 0966c5498 / scripts/codex_handoff.py:131-165 inbox_lock)

## 一、改动清单(锚点)

| 项 | 文件:位置 | 改动 |
|---|---|---|
| T1 | app/collector/runner.py:421-446(boards 段) | 失败(空返回/异常)两分支各加一条 `log_collect(date, b["type"], "warn", "板块采集失败/异常: ...")`,与 `_collect_one_index` P2-1(runner.py:293/296)完全同构;成功路径零改动(§23.7) |
| T2 | scripts/check_data_gap_alerts.py checker 26 | 告警正文补「计数口径: 含 15:35 快照反哺链失败…」一句 + 排查指引分「主链(17:50 update_all log)/快照反哺链(intraday_snapshot log 族, 源头 index_backfill._ths_concept_info_fetch)」两条;判定逻辑/阈值/去重键(L60 四元组)一字不动 |
| T3 | docs/ops/thsc-antibot-fix-20261231.md §七 | 账目订正为 7397/18 + 订正留痕括注(不抹原文,历史可反查) |
| T4 | scripts/check_data_gap_alerts.py checker 26 注释块 | 登记「thsc 概念数(当前 27 个,全 enabled,2027-01-01 grep 实测)与阈值 5 耦合,<5 时盲区,届时联动改常量」;零运行时逻辑变更 |
| T5 | scripts/ops_business_evidence.py:78-99(新 helper `_open_index_lock`,签名 `_acquire_index_lock(fd, deadline)`)+ 两调用点(write_index/write_publication_index);scripts/d1_metrics_evidence.py:204-221(persist,open 重试与 flock 共享原 2s 预算);ops/monitoring/benefit_capture.py:315-331(capture_admission,独立 3s 预算);scripts/standby_sync.py:1093-1104(单实例锁,独立 3s 预算) | 照 #468 inbox_lock 有界重试移植:macOS openat(O_CREAT) 并发首创建伪 FileNotFoundError 时,在共享 wait 预算内 10ms 短间隔重试,超时放行原异常(保真错误语义:目录真消失仍如实报 FileNotFoundError);flock 逻辑全部原样 |

注:任务书写「同族 4 处 lock 点」但锚点列了 5 个行号(ops_business_evidence.py 有 96/124 两个 os.open 点),本批 5 点全改,报告按 5 点记账。

## 二、§5.9 实施前三验(逐项)

- **T1**:①问题真实:runner.py 原 boards 段失败分支(原 425-441)只有 `fail+=1/details.append`,grep 全段无 log_collect——与 #467 RCA 看门狗缺口 1 同病,实测锚点在案;②根因定位:失败不落 collect_log ⇒ 前端 collect_health(app/queries.py「每 metric 当天最新一条」口径)+ checker 26 均不可见;③修复可达:同构移植已验证的 P2-1 修法,warn 落账后黄点+看门狗即见(与 #467 主链修复同证据链)。
- **T2**:①计数口径含快照链=实测实锤(index_backfill.py:250/254 快照 warn 与主链同键 thsc_,checker 26 SQL 按 metric_id LIKE 汇总不分链;审查 P2-① 亦实测);②文案归因单一=归因错位;③只补文案+指引,不改判定 ⇒ 语义对齐零风险。
- **T3**:审查 P2-② 实测:base aa4d2437 --collect-only=7397、695f453bb=7415、新增=18;末行 7408 passed 真实。订正=账目对齐实测,留痕不抹史。
- **T4**:审查 P2-③ 理论边界(当前 27 个概念 >> 5,不可达仅在配置缩到 <5 的假想未来);登记即闭。
- **T5**:①竞态真实:#468 微基准 300 轮撞 3 次(macOS openat O_CREAT 并发首创建),同族点同构暴露面;②根因=平台 openat 行为;③修复可达=O_CREAT 幂等,重试安全,#468 已在生产验证同款;用户 2027-01-01 拍板解除 §23.7 默认不动。

## 三、§5.7 验收(每项:预期 + 证据用例 + 真跑结果)

- **T1**:预期=boards 失败落 warn、成功不变。证据用例:新增 `scripts/tests/test_467_boards_warn_followup_20270101.py` 3 用例(L69 显式钉库 monkeypatch app.db.DB_PATH→tmp)——失败写 warn/异常写 warn 不冒泡/成功零落账+details 照旧。真跑:**3 passed**(0.91s)。快照链与 checker 无需改:checker 26 SQL 只认 thsc_ 前缀,boards warn(键=industry/concept 等)不入其计数;collect_health 黄点可见=设计意图。
- **T2**:验收口径=任务书「--self-test 必须 PASS」。真跑:`python3 scripts/check_data_gap_alerts.py --self-test` → **[self-test] PASS: two-way 全过**(全量用例串 A/B/K/Q/V/W/X/Z 等)。另核:THSC_COLLECT_FAIL_KEY 与 THSC_COLLECT_FAIL_THRESHOLD 两常量 diff 前后逐位一致(git diff 确认仅注释/正文)。
- **T3**:验收=账目 7397/18 在位+留痕括注。真跑:grep 订正段确认「基线 7397 用例[base aa4d2437 --collect-only 实测] + 本次新增 18 用例」+「(2027-01-01 订正:原账面…L56 家族计数纪律。…)」均在 §七。
- **T4**:验收=checker 26 注释块登记在位。真跑:grep「配置盲区登记」命中所加注释;「当前 27 个,全 enabled」为实测计数(grep -c thsc_ config/indicators.yaml = 27,enabled:true 27/27)。
- **T5**:验收=4 文件 5 点重试逻辑在位+错误语义保真+全量回归绿。真跑:①py_compile 6 文件 OK;②定向 248 passed(scripts/tests 5 个相关文件 + ops/monitoring/tests 2 个文件,52.28s);③全量见 §四。

## 四、全量回归(L52)

改 scripts/ 源码 4 个(check_data_gap_alerts/ops_business_evidence/d1_metrics_evidence/standby_sync)+ ops/monitoring 1 个(benefit_capture)+ app/collector/runner.py。全量命令:`/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/ ops/monitoring/tests/`,在 worktree 树内跑(验证环境=无 node_modules 的 worktree,L69 注明)。

## 五、§23.2 同类错误面清单(修 bug 三铁律)+ 逐项自测

「采集段失败不落 collect_log」同类面(runner.py run() 全 12 step 逐一核,模块内部 grep log_collect 计数为证):
- 自带落账:step1 metrics(runner.py:224-272)、step2 indices(293/296+熔断 380)、step2b 补采(index_backfill.py:250/254)、step4 industry_extras(industry_extras.py:522/582,模块内 4 处)
- 本批修:step3 boards(任务书 T1)
- **同模式残留(不在本批任务书范围,如实上报不擅改 §23.7)**:step5 stock_daily、step6 baostock、step7 mootdx、step8-10 industry_width/width_history/bj_width、step11 futures、step12 ad_line/turnover——runner 层(runner.py:546-700)零 log_collect 仅 details.append,对应模块(mootdx_daily/industry_width/width_history/bj_width/futures_position 等)grep log_collect 均=0,失败同样对 collect_health/checker 26 不可见。#467 审查/re用户拍板仅点名 boards(与 index 主链 P2-1 同病同修的最直接对应段);其余段为 **举一反三发现,交主控登记定夺**(其中 baostock 封禁已另有 _notify 熔断告警、数据量塌陷另有 checker V2 族多表守卫兜底,非零可见性)。

「.lock open 伪 ENOENT」同类面:全仓 grep `\.lock` 的 os.open O_CREAT 点——codex_handoff(#468 已修)、ops_business_evidence×2、d1_metrics_evidence、benefit_capture、standby_sync(**本批 5 点全改**);其余 .lock 命中为路径构造/锁文件名常量,无 open 调用。无第六点。

「.lock open 伪 ENOENT」同类面:全仓 grep `\.lock` 的 os.open O_CREAT 点——codex_handoff(#468 已修)、ops_business_evidence×2、d1_metrics_evidence、benefit_capture、standby_sync(**本批 5 点全改**);其余 .lock 命中为路径构造/锁文件名常量,无 open 调用。无第六点。

## 六、全量真末行(原样,不删计数不美化,L56)

`1 failed, 7667 passed, 7 skipped, 1 warning, 176 subtests passed in 1160.22s (0:19:20)`

**唯一 failed 的判别(环境二分,非本批引入、非顺序依赖、不删计数)**:`ops/monitoring/tests/test_configure.py::test_external_candidate_actual_wrangler_dry_run_and_local_sql_discovery`,断言 `root/node_modules/wrangler/bin/wrangler.js` 文件存在(test_configure.py:223 `assert wrangler.is_file()`)。实测:worktree 内 `ls node_modules/wrangler/bin/wrangler.js` = No such file or directory,主仓 `/Users/linhuichen/code/trade/node_modules/wrangler/bin/wrangler.js` 存在——纯「worktree 未装 npm 依赖」的环境红,#471 台账已登记同款(「唯一红=wrangler 测试(本机环境红,非 CI 证据)」),且该用例不 import 本批任何改动文件,断言在跑 wrangler 命令前就因缺文件失败(确定性环境判,非 flaky)。处置:如实留 1 failed,不在本批装 npm 依赖(禁裸 npm),CI 侧(Ops workflow run238 已绿)为准。

## 七、§5.8① 边界维度清单(七轴,供 reviewer §10.8 独立复核对账)

| 维度 | 测/不测 | 理由(来源) |
|---|---|---|
| 输入域 | 测 | T1 三用例覆盖 空 msg/空 rows/异常/无消息(None msg 走 '(无消息)')/成功;T5 输入=路径常量,重试只对 FileNotFoundError,其余 OSError 原样透传(代码路径核) |
| 状态组合 | 测 | boards disabled=true/false 跳过路径既有用例+代码不变;T5 lock 文件存在/不存在两态由 #468 同款覆盖,本批全量回归含并发用例(test_ops_publication_concurrency) |
| 时序 | 测 | T1 warn 在失败当刻写入(run 顺序内);T2 文案不涉时序;T5 deadline=time.monotonic() 单调钟,不受墙钟拨动影响(#468 同款) |
| 上下游依赖 | 测 | collect_log 消费方(collect_health/checker 26/retry_failed_metrics)已核:boards warn 键非 thsc_ 前缀不入 checker 26 计数(§三 T1);retry_failed_metrics 只挑 status=error,warn 不触发重试(既有语义保持) |
| 极端值 | 测 | msg 超 500 字符截断由 log_collect 既有 (message or "")[:500] 承担;base.py:151-158;T5 预算耗尽放行原异常非吞 |
| 回退路径 | 测 | T1 异常分支写 warn 后 continue 下一 board(循环不断);T5 超时 raise 原 FileNotFoundError(目录真消失如实报,不吞) |
| 并发与重入 | 测 | T5 正面场景即并发首创建竞态(重试命中即成功);T1 log_collect 独立连接+commit(#467 既有模式);全量含并发组合用例 |

## 八、残留后台任务

无。全量 pytest 后台任务(bq0emz638)已于收工前正常退出(exit 0),无残留。

## 九、收尾说明

- 任务书 5 项全闭合(T1/T2/T3/T4/T5),编号对账 5/5;#467 审查 3 条 P2(P2-①/②/③)分别由 T2/T3/T4 闭账。
- 阈值/去重键/判定逻辑/成功路径零变更:git diff 可核(check_data_gap_alerts.py 仅注释与告警文案字符串;runner.py 仅 boards 失败分支加 log_collect)。
