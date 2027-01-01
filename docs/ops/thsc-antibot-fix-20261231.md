# #467 同花顺反爬修复 P1+P2 实施报告(2026-12-31)

- 分支:`feat/thsc-antibot-fix-20261231`,base=origin/main `aa4d2437e`
- 方案源:`docs/ops/thsc-silent-fail-rca-20261231.md` §4(researcher RCA,已合入 main 的 `15aa75d18` 链)
- 改动文件:`app/collector/fetchers.py`(+56)/ `app/collector/runner.py`(+36)/ `scripts/check_data_gap_alerts.py`(+67)/ `docs/ops/alert-checker-registry-20261015.md`(登记)/ 新测试 `scripts/tests/test_467_thsc_antibot_fix_20261231.py`(18 用例)

## 一、改动清单(锚点)

### P1-1 反爬签名不盲重试(fetchers.py `_collect_ths_concept`)
- 采集调用由 `safe_call(...)`(默认 retries=2,失败共 3 次)改为 `_safe_call_guarded(ak.stock_board_concept_index_ths, timeout=60.0, retries=0, ...)`(单次尝试,daemon 线程+join 超时防假死语义保持)。
- 只动 ths 概念一处;safe_call 全局默认 `retries=2` 不变(源形状断言:fetchers.py 全文 `, retries=0` 恰 1 处)。

### P1-2 按需年份降量(年线 GET 54→27)
- 新增 `_ths_min_start_date(iid, end_date, fallback_start)`(紧邻 `_collect_ths_concept`):在 400 天 fallback 窗口内查库——
  - `g = MIN(date) WHERE source IN ('intraday_snapshot','calc')`(库内最早合成行缺口日)
  - `m = MAX(date)`(库内最新行日)
  - 候选集 = {当年1/1, g(若<当年1/1), m(若<当年1/1)},取 min 再 `max(fallback_start, ...)`。
  - 语义:常规日(当年+上一年官方行齐全)⇒ 起点=当年 1/1 ⇒ **1 个年线 GET**(改前恒 fallback 起点 ⇒ 2 个);上一年仍有快照反哺的合成行未被官方覆盖 ⇒ 扩到缺口日(2 个 GET);主链+快照双停摆尾部缺口跨年 ⇒ 从最新行起拉;窗口外合成行不可见不扩窗(与旧自愈范围一致);**查询失败不阻断采集**(回退 fallback,最多多拉一年)。
- 常规日全 27 概念年线 GET:27×2=54 → 27×1=27,落在 RCA 实测通过区间 22-45 之内。

### P1-3 连续 3 个概念失败熔断当轮(runner.py 串行段)
- 串行循环(thsc 与 sw 同段)加 `_thsc_streak`/`_thsc_broken`:thsc 连续 3 个 fail ⇒ 置熔断,剩余 thsc 概念各标 `skip`("熔断跳过")+ `fail` 计数,**不再发请求**;sw 源不受阻断继续采;任一 thsc 成功把 streak 清零(间歇失败不熔断)。
- 兜底:下轮 15:35 盘中快照反哺已在位(RCA 已核),次日主链自动再试。

### P2-1 指数采集失败写 collect_log warn(runner.py `_collect_one_index`)
- fail 分支:`log_collect(date, iid, "warn", f"指数采集失败: {msg or '(无消息)'}")`;异常分支:`"指数采集异常: {type(e).__name__}: {e}"`。docstring 写明与 fetchers.py:813 既有「观察型 warn 不进 collect_log」口径的区分——**采集失败型必须进**(前端 collect_health 黄点可见)。
- 作用面=全部指数(不止 thsc),同类面一次修全(§23.2)。

### P2-2 看门狗 checker 26(check_data_gap_alerts.py)
- 常量:`THSC_COLLECT_FAIL_KEY="data_gap:thsc_collect_fail"`、阈值 5、样例 TOPN 5。
- `check_thsc_collect_fail(repo, today)`:当日 `metric_id LIKE 'thsc\_%'` 每概念取最新一条(与前端 collect_health 同口径),`status IN ('warn','error')` 计数;<5 无发现;≥5 一条 warn Finding(detail 含样例 5 条/排查日志路径/快照反哺兜底说明/连续 3 日失败⇒升级提示)。
- L60 合规:①库缺失→`...:env` 键;读失败(文件损坏等)→`...:unobservable` 键(正文写清期望表结构与字段);**主键稳定不带日期**(run_alerts 本身「同 key 每自然日一条」+ 次日无同源信号自动发[恢复]清 key——键带日期会绕过恢复机制并造成伪恢复);无裸 critical。
- 告警四元组已登记 `docs/ops/alert-checker-registry-20261015.md`(warning / 86400 / data-gap / 首报必达,沿用 check_data_gap_alerts 行)。

## 二、§5.7 证据用例逐条结果(实现前写定,全部真跑)

| # | 用例 | 结果 |
|---|---|---|
| 1 | 反爬签名触发不重试(桩抛真实签名 `Length mismatch: ... 0 elements, new values have 12`)⇒ 请求次数恰 1 | **PASS** `test_anti_bot_signature_no_retry`(改前 safe_call retries=2 会打 3 次) |
| 2 | 连续 3 失败熔断:5 个 thsc 全失败 ⇒ 只请求前 3 个、后 2 个 skip+fail 计入、sw 继续采、collect_log 恰 5 条 warn(含熔断跳过);间歇失败(1败1成交替)不熔断全请求 | **PASS** `test_breaker_skips_rest_after_3_consecutive_fails` / `test_breaker_not_triggered_when_streak_broken_by_success` |
| 3 | warn 写 collect_log(fail/异常两分支)+ ≥5 一条告警 + key 稳定(两天失败 key 逐位同)+ 同对象同日 run_alerts 只发一条 + 次日回绿恰一条[恢复]且第三日不重复 | **PASS** `test_collect_one_index_failure_and_exception_write_warn` / `test_checker_16_warns_one_finding_stable_key` / `test_run_alerts_same_day_only_one_and_recovers_next_day` 等 |
| 4 | 27 概念全绿回归:真实形状 df ⇒ rows 正常、`start_date=="20260101"`(年线 GET 降为 1 个/概念)、无 warn 落库 | **PASS** `test_green_path_min_start_and_rows` |

新增测试文件 18 用例全绿(9.32s);`check_data_gap_alerts.py --self-test` PASS(既有 60+ 用例不破);三改动文件 `python -m py_compile` OK;全量 `pytest -q scripts/tests/` 结果见 §七。

## 三、设计权衡(重要决策留痕)

1. **熔断阈值 3 与告警阈值 5 的联动**:熔断在 3 就停发请求,若跳过概念不写日志,当日 warn 恒 ≤3,告警(阈值 5)永不触发。解法:被熔断跳过的概念**各写一条 collect_log warn**(消息含"熔断跳过")⇒ 全拦截日 warn = 3 失败 + N 跳过 ≥5 必触发告警,同时熔断保住不发请求。跳过计 fail 与 RCA 方案一致。
2. **checker 去重键不带日期**(与 RCA 建议键形不同,理由):run_alerts 的 dedup 机制=「同 key 每自然日一条 + 同 key 本轮无发现⇒发[恢复]清 key」;键带日期会让每日成新 key,既绕过同日去重又永远触发伪恢复。稳定键 + 对象族(thsc)入键满足 L60。
3. **P1-2 候选集语义**:三候选(当年 1/1 / 最早合成缺口日 / 最新行日)取 min 再被 fallback 窗口下限夹住——保证"常规日最少拉"与"真缺行能补上"两头都对;窗口外合成行不扩窗=与旧行为自愈范围一致,不引入新口径。

## 四、§23.2 同类错误面清单+逐项自测

同类错误 = 「采集失败只 print/details 不落 collect_log,前端与看门狗全盲」+「safe_call 重试放大反爬轰炸」:

| 错误面 | 处置 | 自测 |
|---|---|---|
| `_collect_one_index` 失败/异常不写 collect_log(本次点名) | **已修**(fail+异常两分支) | T5 PASS |
| 被熔断跳过的概念不写日志 ⇒ 告警阈值打不满 | **已修**(跳过也写 warn) | T4 断言 5 条 warn PASS |
| safe_call 全局默认被误改 | 未改(守卫断言) | T7 `inspect.signature(safe_call)` default==2 PASS |
| fetchers 其他源被顺手改 retries=0 | 未改(源形状断言 `, retries=0` 恰 1 处) | T7 PASS |
| checker 破坏既有 60+ 自测 | `--self-test` PASS | 实跑 |
| **本修复首版真缺陷**:起点查询的 except 接不住 #335 缺库 SystemExit(BaseException)⇒ 穿透 thsc 采集链,全量套件 test_310 端到端用例真实踩到 | **已修**(捕获扩为 `(Exception, SystemExit)` + 新增 SystemExit 分支用例) | 全量第一轮真末行 `1 failed, 7406 passed` 原样记录;修复后 32 passed 定向复验 + 全量重跑 |
| **发现上报不改(§23.7 冻结契约)**:boards 段(runner.py:425-441)采集失败同样只进 details/print、不写 collect_log——与本次修的指数段同病。但 boards 不属 #467 反爬根因面(东财源),且属已上线行为变更,登记上报主控,不擅改 | 未改,待主控拍板 | — |

## 五、§23.3 举一反三:「safe_call retries≥1 被反爬后重试轰炸」同族扫描(登记不擅改)

全仓 grep safe_call 调用点逐个核对(方法:grep -n "safe_call\|_safe_call_guarded" app/ scripts/ 后逐点读上下文):

| 调用点 | 源 | 结论 |
|---|---|---|
| fetchers `_collect_ths_concept` | 同花顺年线 | **本次已改 retries=0** |
| intraday_snapshot.py:696 `stock_board_industry_summary_ths` | 同花顺行业(q.10jqka) | 单次调用、非连发循环结构;RCA §1.3 实测天天正常。**若未来被拦需同修法,登记不改** |
| index_backfill `_ths_concept_info_fetch` | 同花顺概念列表 | 无 safe_call 重试(单次+#401 15s 守卫),每概念 1 次,无轰炸结构 |
| industry_extras.py:321/401 同花顺资金流/换手 | 同花顺 | **已是 retries=0**(RCA 先例);`_fetch_sw_ohlc_ths` 走 SW_OHLC_SOURCE=sw 时休眠 |
| 其余 retries≥1 点(东财/新浪/sse/mootdx/baostock 等) | 非同花顺 | 不属本次反爬面,不动 |

相关展示位:collect_log → 前端 collect_health(queries.py:1974 每日每 metric 最新一条口径)——checker 26 SQL 与其同口径(测试内断言已覆盖概念级最新一条);thsc 数据展示位(概念指数图表)消费 index_daily 行,upsert 整段覆盖语义未动,官方值次日自动覆盖合成行。

## 六、§5.8① 边界维度清单(七轴,供 reviewer §10.8 独立复核对账)

| 轴 | 测/不测 | 说明 |
|---|---|---|
| 1 输入域 | **测** | thsc 前缀匹配/非 thsc(sw)不受熔断(T4);LIKE `thsc\_%` ESCAPE 转义(T6 桩数据);日期 YYYYMMDD 口径(T1-T3) |
| 2 状态组合 | **测** | `_ths_min_start_date` 六分支:空库/常规/跨年合成缺口/尾部跨年/窗口外不可见/查询失败回退(T3 六用例);streak 被成功重置(T4b) |
| 3 时序 | **测** | 15:35 快照→17:50 主链→22:35 checker 同日按 run_date 取;次日恢复恰一条[恢复](T6);时敏用例全部显式注入日期(L51) |
| 4 上下游依赖 | **测(部分)** | 测:runner.run 端到端(T4,含 fail 计数/退出语义不变)、collect_log 消费方同口径(T6)。不测:前端 collect_health 渲染(零前端改动,黄点展示逻辑既有)、export/deploy 链(数据行语义未动) |
| 5 极端值 | **测(部分)** | 测:5 概念全灭熔断(T4)、16 warn 一条告警(T6)、消息超长(log_collect 既有截断)。不测:27 概念全灭(与 5 概念同一代码路径,逻辑等价,不另设用例) |
| 6 回退路径 | **测** | 起点查询失败回退 fallback 不阻断(T3 新增用例);库缺失/读失败走 `:env`/`:unobservable` 独立键(T6) |
| 7 并发与重入 | **不测(声明)** | thsc 走串行段(既有 `_is_sw_ths_source`),熔断状态是循环内局部变量无共享;新增 log_collect 与既有 metrics 段同构(独立连接 get_conn+commit+close),复用既有线程安全模式,不引入新并发面 |

## 七、全量回归(L52)

**第一轮(真末行原样,不删计数不美化)**:`1 failed, 7406 passed, 7 skipped, 1 warning, 176 subtests passed in 1126.16s`——failed = `test_310_index_pct_null_rootfix_20261029.py::test_e2e_thsc_year_gap_warns`。

**根因(真缺陷,非 flaky,按 L56 修)**:`_ths_min_start_date` 外层 `except Exception` 接不住 app.db #335 缺库守卫抛的 `SystemExit`(BaseException 子类,非 Exception);test_310 该 thsc 端到端用例不挂 tmp 库,`get_conn` 直接 SystemExit 穿透采集链 ⇒ 用例红。修复:捕获改为 `except (Exception, SystemExit)`(docstring 写明含 #335 缺库守卫;契约本就是「查询失败不阻断采集」),并在新测试补 SystemExit 分支用例防回归。

修复后定向复验:`test_467_* + test_310_*` 32 passed;**全量第二轮(修复后)真末行:`7408 passed, 7 skipped, 176 subtests passed in 1103.33s (0:18:23)`——零 failed**(基线 7397 用例[base aa4d2437 --collect-only 实测] + 本次新增 18 用例,首轮 failed 的 test_310 回绿)。(2027-01-01 订正:原账面「基线 7407 用例 + 本次新增 19」有误——实测 base aa4d2437 --collect-only=7397、695f453bb=7415,新增=7415−7397=18;末行 7408 passed 真实无假,账目口径错, L56 家族计数纪律。见审查报告 /tmp/thscreview-467-report.md P2-②。)

## 八、真实数据实测(E31 机制真生效证据)

本地 trade-data 镜像(只读)上以历史 2026-09-11(真实 21 个 thsc 概念 warn 日)跑 `check_thsc_collect_fail`:正确产出一条 Finding(key=`data_gap:thsc_collect_fail`, level=warn),detail 含样例 `thsc_300008[warn] 概念快照获取异常: 'NoneType' object has no attribute 'find_all'`——查询通路与阈值路径在真实数据上非空转。
**诚实标注**:本地镜像库无 12 月数据,同花顺反爬行为本身无法本机复现(服务端拦截),P1 的线上效果须上线后验证(见 §九)。

## 九、上线后云上验证步骤(交主控/reviewer)

1. 合并后当晚 17:50 主链日志:`grep -c "thsc"` 失败计数 ≤2(正常波动)且无 27 概念全灭;若熔断日志出现(`thsc 连续 3 个概念失败`)⇒ 反爬仍在,数据由快照反哺,次日看告警。
2. 次日 22:35 checker 跑后:告警邮件/飞书按预期(若当日 warn≥5 一条[告警],回绿日一条[恢复])。
3. 次日库内:`SELECT COUNT(*) FROM index_daily WHERE index_id LIKE 'thsc_%' AND date='<当日>'` 与 15:35 快照行数对账(官方/快照覆盖关系)。

## 十、残留后台任务

无。两轮全量 pytest 后台任务(b6p8h24sf / bi9c0f0bp)均已自然退出(exit 0),日志落 `/tmp/thsc-pytest-full.log`、`/tmp/thsc-pytest-full2.log`。
