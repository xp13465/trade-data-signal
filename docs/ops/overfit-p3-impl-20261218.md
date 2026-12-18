# 过拟合监控告警分级 + 象限小样本滞回 — 实施报告(#396,2026-12-18)

分支 `feat/overfit-p3-20261218`,base = `37b0a3d71`(origin/main 最新)。用户拍板方案 A「按你建议来」。
**本任务只动告警级别与消抖,不动判定阈值本身**(触发仍 ≥60、四维等级色带绿<30/黄30至60/红>60、曲线颜色全部不变)。

## 一、可修正的依据(三验,均 12-15 诊断实测锚点)

| 依据 | 锚点 |
|---|---|
| overfit_high 原 SEVERE,触发 ≥60 | `scripts/overfit_monitor.py` L1485(改前)/ L1499 触发逻辑 / L1562 dedup 键 23h 窗 |
| 综合分 58↔60 机制性抖动非新事件 | overfit_monitor_launchd.log:12-07/12-11/12-15 三连 D4=100,12-08/09/10/12-14 两连 58 分;根因=rating_high 象限近窗样本 84↔0 摆动 |
| 真红区存在(降噪铁律正主) | alert_ledger 82 条 overfit 记录,10-22 曾 74 分红区 |
| 12-17 21:40 打点 exit=0 零告警 | 摆回安静侧,抖动现场又一证 |
| 修复机制可达 | 分级=告警层 `_mk_alert` 单点;消抖=象限判定层 `calc_quadrant_health` 单点 + 上次产物持久化,均为根因点修复 |

## 二、实现预期(可观测)与证据用例结果

### 修法②:overfit_high 分级

实现:触发条件不变(`evaluate_alerts` 的 `risk_score >= 60` 原样);`ALERT_RULES["overfit_high"]` level 由 SEVERE 改 WARN + 新增 `severe_at: 74`;`_mk_alert` 按综合分动态定级。

| 用例(单测,冻结日期注入) | 期望 | 实测 |
|---|---|---|
| 59 分 | 不触发 | PASS(无 overfit_high 条目) |
| 60 分 | WARN | PASS |
| 73 分 | WARN | PASS |
| 74 分 | SEVERE(判别力) | PASS |
| 变异负控:severe_at 改坏为 999 后 74 分 | 降为 WARN(证明主断言非恒真,测试有判别力) | PASS |
| 文案锁:desc 同时含 >=60/74/WARN/SEVERE | 阈值与文案同居规则表 | PASS |
| 源码形状守卫:`risk_score is not None and risk_score >= 60:` 在源内 | 触发阈值不被顺手改 | PASS |

### dedup 键分级(升级不被吞)

实现:`deliver_alerts` 的键由 `"overfit_" + type` 改为带级别后缀(SEVERE → `overfit_overfit_high_severe`)。
理由:WARN(60-73)发出后次日升到 74(SEVERE)若共用同键会被 23h 窗口 suppress,吞掉真红区一天——违反降噪铁律「正主真故障必须照报」。降级方向(74 回落 60)共用 WARN 键、23h 内抑制不重报。
登记面同步(§22/L59):`scripts/alert_noise_count.py` `OVERFIT_MODEL_KEYS` 收录 severe 键(业务人群精确匹配);`test_ops_model_notification_account_20261111.py` 集合断言同步(`... | {'overfit_overfit_high_severe'} == OVERFIT_MODEL_KEYS`)+ 新增 severe 行识别断言。全仓 grep `overfit_overfit_high` 登记面共 4 处,另 3 处为历史行文本/参数直传测试,不受影响。

### 修法③:象限小样本滞回

实现:`calc_quadrant_health(trades_by_date, window=60, prev_health=None)`——象限近窗样本数 <N(**N=20**)且上次运行有该象限判定时,沿用上次 `degraded`(新字段 `degraded_carry: true` 标记);`last_win_rate`/`last_n` 仍报本次实算值(诚实:本次确实无样本);样本恢复 ≥20 照常重算;无上次记录(首跑/旧 JSON)保持现状 None。

**N=20 依据**:①现有 degraded 判定门槛就是 `rec_n >= 20`(`calc_quadrant_health` 内联,docstring 亦声明「近窗样本<20 返 None」),滞回沿用同一口径=同一事实单一口径(§22);②诊断事实摆动象限 rating_high 近窗 0↔84,84≥20 正常判定、0<20 沿用,正好覆盖摆动两侧;③不引入新常量(阈值内联,保持 ast 抽取式单测 `test_overfit_assessment_20261107` NAMES 的 exec 兼容)。

**持久化落点**:上次产物的 `quadrant_health` 本身(主文件 OUT_JSON 挂 raw=overfit / filtered=filtered.overfit;ext 文件 OUT_EXT_JSON 挂 by_k[k] / filtered_by_k[k] / ma3)。build_output 各 bank 调用点传入**自己口径**的上次判定(§22 口径隔离,不拿 raw 判定给 K 档用),新增通用 loader `_load_json_if_exists` / `load_prev_ext_state`。d4 与综合分(含 d4 权重 0.15)随之消抖。

| 用例 | 期望 | 实测 |
|---|---|---|
| 近窗样本 0 + 上次 degraded=True | 沿用 True + carry 标记;last_n=0 诚实 | PASS |
| 同输入不带 prev(=删掉滞回的负控对照) | 维持现状 None(滞回逻辑被删则上排断言红=判别力) | PASS |
| 无 prev / 上次无判定 | 保持现状 None | PASS |
| 样本恢复 20 笔全赢(近窗内) | 重算 degraded=False,无 carry | PASS |
| 样本恢复 20 笔全输 | 重算 degraded=True(真退化,非沿用) | PASS |
| d4 消抖 | 无 prev d4=0 / 带 prev d4=50,综合分差 0.15×50=7.5pp 摆动被消除 | PASS |

## 三、举一反三覆盖清单(§23.3)

| 消费点/展示位 | 处置 |
|---|---|
| 预警主口径 bank_raw(告警用) | 滞回生效(修法③核心) |
| filtered bank(前端「AI降亏过滤」开关读取 data.filtered) | 滞回生效(prev=filtered.overfit.quadrant_health) |
| K 档 by_k/filtered_by_k 8 套(ext 文件) | 滞回生效(prev_ext 各自口径) |
| MA3 bank(ext 文件) | 滞回生效 |
| 前端 quadrant_health 消费 | 实测 app.js/lab.js/common.js 均 0 处消费(grep),纯数据字段无 UI 变更需求 |
| 前端公示(§21) | app.js 统计口径 tooltip「综合预警沿用≥60(60分仍为黄区)」→「触发沿用≥60,级别分两档(2026-12-18):60~73分=提醒级、≥74分=严重级」;purpose-notes.js 无 overfit 告警表述(实测 grep 0 命中) |
| 设计文档(活规范段) | `docs/kelly/analysis/kelly-overfit-monitor-design.md` 三处:触发规则表(分级)+§8.1(分级+滞回契约)+§8.3(边界例外声明);§7.2/7.3/§8.4 为历史记录不追改;docs/alerts/alert-noise-rootfix-20260910.md、docs/ops/session-20261130-summary.md 为历史记录不追改 |
| alert_noise_count OVERFIT_MODEL_KEYS | 同步收录 severe 键 |
| test_ops_model 集合断言 | 同步更新+新增 severe 行断言 |
| ops/monitoring/tests/smoke_local.py | 实测 0 处 overfit 断言,无 CI 独立断言面需同步 |
| 产物 version | v3→v4(v4 注释写明分级+滞回+degraded_carry 新键) |

## 四、同类错误面清单(§23.2)与逐项自测

- 同为「级别/阈值文案与代码不一致」风险面:oos_fail/param_spike/risk_climbing/quadrant_degrade 四规则级别与阈值文案——逐项核对未动(`oos_fail` desc 的 >10% 锁已有测试),无漂移。
- 同为「dedup 键漂移」风险面:`deliver_alerts` 键构造全仓唯一一处;`test_overfit_notify_dedup_20261111.py`(send_notify 直传键)/`test_241_family_rc_sent_sweep`(历史行文本)不受影响(实测重跑过/见全量)。
- 同为「ast 抽取 exec 兼容」风险面:改动的 `_mk_alert`/`calc_quadrant_health`/`calc_d4_quadrant`/`_compute_bank` 均在 `test_overfit_assessment_20261107` NAMES 集内且不引用模块级新名字(实测该测试 23 用例绿)。
- 死代码顺手清理:build_output 中未使用变量 `today = date_cls.today()...`(全文件唯一出现、零引用)随 prev 加载段重排一并移除,如实披露。

## 五、边界维度清单(七轴,§5.8① 实施关出口)

| 轴 | 测/不测 | 理由与来源 |
|---|---|---|
| 输入域 | 测 | 分数边界 59/60/73/74 全测(修法②预期 1);prev_health 形态(None/缺象限/degraded=None)测(滞回用例) |
| 状态组合 | 测 | prev 有/无 ×样本 0/恢复≥20 组合(修法③预期 2);WARN→SEVERE 升级键隔离(dedup 用例) |
| 时序 | 测(语义级) | 滞回=「读上次写本次」,日期全部字面量注入;被测函数无 today()/now() 依赖(docstring 声明,天然隔天绿,L51) |
| 上下游依赖 | 测 | alert_noise_count 键集登记同步断言;test_ops_model 集合断言重跑;smoke_local 实测无 overfit 断言面(grep 0) |
| 极端值 | 测 | prev 结构损坏(_load_json_if_exists 返 {} → 无滞回降级);total_n=0 象限不滞回(全史空=象限空,非样本摆动,设计决定) |
| 回退路径 | 测 | prev 文件缺失/JSONDecodeError → {} → 行为与现状逐位一致(无 prev 用例即该回退的目标态);级别回落(SEVERE→WARN)共用键不重报 |
| 并发与重入 | 不测 | 单进程 21:40 定时打点,产物原子写(atomic_write_json 既有),滞回读写同进程内完成;无新增并发面(改动未引入共享状态) |

## 六、复现段

```bash
# 分级+滞回+dedup+判别力负控(9 用例)
python3 -m pytest -q scripts/tests/test_overfit_alert_level_hysteresis_20261218.py
# 相邻受影响断言面
python3 -m pytest -q scripts/tests/test_overfit_assessment_20261107.py scripts/tests/test_ops_model_notification_account_20261111.py
# 全量(源码形状守卫, L52)
python3 -m pytest -q scripts/tests/
```

全量末行:以第二轮(最终代码)为准:`6866 passed, 7 skipped, 176 subtests passed in 963.48s (0:16:03)`(0 failed)。

**全量第一轮诚实记录(L56/L52)**:末行 `1 failed, 6865 passed, 7 skipped, 1 warning, 176 subtests passed in 970.35s`。失败 = `test_overfit_delivery_20261109.py::test_actual_build_output_twice_with_same_environment_has_distinct_pair_tokens`,**确定性失败非 flaky**:`NameError: name 'load_prev_ext_state' is not defined`(overfit_monitor.py build_output)——该用例直调 build_output 并把计算依赖全 stub,本次改动新增 `load_prev_ext_state` 依赖未同步其 stub 面(同 2026-12-03 MA3 依赖先例)。处置:按真缺陷修(stub 列表补 `load_prev_ext_state`,不删计数不说 flaky),单文件复验 48 passed;随后在最终代码(另含 `_prev_quad` 对 `overfit=null` 形态的 isinstance 防护)上重跑第二轮全量,以第二轮末行为准。

第二轮末行(最终代码,含 `_prev_quad` isinstance 防护 + delivery stub 修复):`6866 passed, 7 skipped, 176 subtests passed in 963.48s (0:16:03)`。与第一轮对账:6865+1failed = 6866,数目吻合,失败用例修复后全绿,无计数删改。

## 七、改动文件清单

- `scripts/overfit_monitor.py`:ALERT_RULES 分级 + `_mk_alert` 动态级别 + `deliver_alerts` 键分级 + `calc_quadrant_health`/`calc_d4_quadrant`/`_compute_bank`/`build_output` 滞回 + `_load_json_if_exists`/`load_prev_ext_state` + version v4 + 删死变量 today
- `scripts/alert_noise_count.py`:OVERFIT_MODEL_KEYS 收录 `overfit_overfit_high_severe`
- `scripts/tests/test_ops_model_notification_account_20261111.py`:集合断言同步 + severe 行断言
- `scripts/tests/test_overfit_delivery_20261109.py`:build_output stub 面同步新增 `load_prev_ext_state`(第一轮失败处置, 见 §六)
- `scripts/tests/test_overfit_alert_level_hysteresis_20261218.py`:新增 9 用例
- `static-site/app.js`:统计口径 tooltip 公示分级(仅文案;min/版本串由主控 main-merge 统一 build/bump,机制 C)
- `docs/kelly/analysis/kelly-overfit-monitor-design.md`:三处活规范段同步
- `docs/pending-features-index.md`:#396 登记(编号过 check_task_state 机检 3 ok/0 fail)
