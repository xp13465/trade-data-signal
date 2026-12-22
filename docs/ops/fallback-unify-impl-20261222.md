# #413 首页超覆盖兜底口径统一(P1+P2)实施报告

- **任务**:#413(2026-12-22 派单;用户拍板原话「如果真不能买就不应该出现可买这样的问题。或者说 看到可买 就应该可以仿真买 不能出来2套口径 要无论什么场景统一固化」)
- **分支**:`feat/sim-fallback-unify-20261222`;**base commit = origin/main@94c50cc73**(开工/收尾两次 `git merge-base --is-ancestor origin/main HEAD` 校验 base-fresh)
- **commit**:源码+测试 `1be8ddcd4`;min 重建 chore `e7752f438`(同批,#410 先例模式:源 commit → min 重建独立 chore commit;派单原文写「min 重建同 commit」,按 #410 两笔先例执行,特此说明)
- **版本串前值**:`20261222-a691`(改动前记录;本分支不自行 bump,由主控 merge 走 main-merge.sh 统一 bump,机制 C)

## 一、病灶与修法

### 病灶(12-21 实况)
快照 `kelly_mode_s06_state.json` 仍是 12-18 版(coverage_end=20261218)时,当日信号 20261221 的前端判定 `_tdsS06BaseForDate` 走 `off_base`(new14)静态键集兜底;当晚 20:35 快照重生后基座为 a9 ⇒ 同一天出现「页面按 new14 过滤(看到可买)」与「快照按 a9 定档(仿真买)」两套口径。

### 修法(P1,common.js 判定单源)
- 新增 `common.js:_tdsS06ContinuationBaseId()`:超覆盖兜底 = **快照 current.mode 的键集延续**,三级退化链 `current.mode → daily 末行 effective_mode → off_base`(逐级经 `_tdsFadeModeById` 校验有键集才用,全不可用回落 off_base fail-safe,**不白屏/不 JS 崩**,返回 `{ok:true,reason:"out_of_range_fallback"}` 兜底过滤)。
- `_tdsS06BaseForDate` 超覆盖分支(`nd > coverage_end`)改走延续函数;**覆盖期之前**(`nd < coverage_start`)维持 off_base 旧行为(§23.7 冻结契约:快照首行 20100201 本就是 new14=off_base,语义等价,历史口径不动)。
- `_tdsS06Status()` 新增暴露 `contBaseId/contBaseName`,供展示位动态取延续基座名。
- **「外推键集 == 快照末行键集」语义 = 「次日写入行的键集」**:current 与 daily 末行同源一致(生成器 `scripts/gen_kelly_mode_s06_state.py` current_block),机检 R1 实测断言两源一致;若次日真发生基座切换,T 日收盘判定 T+1 生效、切换本就只能等快照重生覆盖,延续是快照未更新窗口内的最优口径。

### P2 可见提示(app.js 四展示位 + lab.js)
- 首页状态槽(app.js:3661):「N 笔信号日超出快照覆盖(快照还没更新到那天)·已按快照最新一天的口径「X」延续过滤,基座读不出的按 Y 兜底」
- 仿真弹窗(app.js:~5000):同义文案 +「快照更新补齐这段后自动消失」
- overfit 卡状态行(app.js:2699)+ AI 降亏下拉 title(app.js:2470):同步公示「2026-12-22 #413 口径统一:超覆盖窗口内外一致,看到可买=可以仿真买,不静默回退」
- lab.js 轻标注(9408)/fadeModeTitle(11399)/共识注释:同步;CONS_TIP(app.js:8690)公示句更新。
- 防静默 fail-open:overfit 组集清单(app.js:~2177)与首页 `_bidList`(~6774)均纳入 `contBaseId`,延续基座为 legacy(如 new15)时照用其键集,不静默退化。

### 公示同步(§21)
- `purpose-notes.js:37`「S06 动态基座覆盖期外兜底警示」段重写为延续口径;顺手修正陈旧日期 2014-11-14 → 2010-02-01(实测快照 coverage_start=20100201)。
- 全站 grep「按 NEW14·14键 兜底」旧文案:app.js/lab.js/common.js/purpose-notes.js 四文件 = 0 残留(剩余 off_base 引用均为合法:bad_mode 兜底/覆盖期前/注释)。

## 二、改动清单

| 文件 | 改动 |
|---|---|
| static-site/common.js | `_tdsS06ContinuationBaseId` 新函数(三级退化链);超覆盖分支走延续;`_tdsS06Status` 暴露 contBaseId/contBaseName;window 导出;注释块更新 |
| static-site/app.js | P2 四展示位文案;overfit 组集清单+_bidList 纳入延续基座;CONS_TIP;注释 |
| static-site/lab.js | 轻标注文案/fadeModeTitle 公示/共识注释三处 |
| static-site/purpose-notes.js | S06 兜底公示段重写 + 陈旧日期修正 |
| scripts/check_posrating_parity.mjs | COMMON_SYMBOLS 切片清单 + `_tdsS06ContinuationBaseId`(缺它 vm 沙箱 ReferenceError) |
| scripts/tests/s06_oor_continuation_check.mjs | **新增**,vm 沙箱跑 common.js 真实切片(sliceDecl 同 parity 工具副本),合成层 A1-A8 + 真实快照层 R1-R3(缺失 SKIP-REAL 可见跳过) |
| scripts/tests/test_413_s06_oor_continuation_20261222.py | **新增**,pytest 包装 4 用例(node 机检/源码形状守卫/可见文案在位/parity 切片清单) |

min 产物:common/app/lab/purpose-notes 的 .min.js(+app/common/purpose-notes 的 .gz)随 commit 2 重建;lab.min.js.gz 本就不入 git(仓库只跟踪 app/common/purpose-notes 三个 .gz,已核实 `git ls-files`)。

## 三、测试结果(实测)

| 项 | 命令 | 结果 |
|---|---|---|
| 行为机检 | `node scripts/tests/s06_oor_continuation_check.mjs` | **14/14 ALLPASS**(合成层 A1-A8 + 真实快照层 R1-R3;真实快照取主仓 static-site/data/kelly_mode_s06_state.json,worktree 无 gitignored 产物) |
| pytest 包装 | `.venv/bin/python -m pytest -q scripts/tests/test_413_s06_oor_continuation_20261222.py` | **4 passed** |
| **全量 pytest(L52,改了 scripts/ 源码)** | `.venv/bin/python -m pytest -q scripts/tests/` | **6971 passed, 7 skipped, 176 subtests passed, 0 failed**,exit 0,耗时 16:49 |
| 语法 | `node --check` common.js/app.js/lab.js/purpose-notes.js + app.min.js/common.min.js | 全 OK |
| parity 对账链不回归 | `node scripts/check_posrating_parity.mjs` | exit 0(basePool=2529/posRaw=8045,沙箱含新函数正常执行) |
| min 上线字符串 | grep 新文案进 min | app.min.js/lab.min.js 各含「快照还没更新到那天」(common.min.js 0=正常,common.js 无用户文案) |

## 四、复现段

```bash
cd <worktree 或合入后的仓>
node scripts/tests/s06_oor_continuation_check.mjs          # 14/14 ALLPASS;CI 无真实快照时合成层全跑+SKIP-REAL 可见
S06_JSON=/绝对路径/kelly_mode_s06_state.json node scripts/tests/s06_oor_continuation_check.mjs   # 指定真实快照
/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/test_413_s06_oor_continuation_20261222.py   # 4 passed
TRADES_JSON=... BT_JSON=... node scripts/check_posrating_parity.mjs   # 对账链不回归
```

时敏说明(L51):机检日期全部取自快照字段本身(coverage_end 数值 +1 等),不写死日期字面量;真实快照层断言「两源一致/外推 base==current.mode/键集逐键一致」均为结构断言,不依赖运行日。

## 五、边界维度清单(七轴,role-tester skill §5.3.1;供 reviewer §10.8 独立复核对账)

| 轴 | 维度 | 测/不测 | 理由 + 来源 |
|---|---|---|---|
| 输入域 | 超覆盖日(> coverage_end)/覆盖期内正常行/覆盖期之前(< coverage_start)/远未来 | **测** | A1/A3/A5/A4;来源=P1 需求点 |
| 输入域 | 基座值域:current.mode 未知值(如 new99)/legacy new15(预设含键集) | **测** | A7b/A8;来源=退化链设计 |
| 状态组合 | current 缺失/daily 空/双源都未知 | **测** | A7a/A7c/A7d(全落 off_base fail-safe ok:true,不白屏);来源=「fail-safe 退化路径明确」要求 |
| 状态组合 | bad_mode_fallback 路径(按日行 effective_mode 非法) | **不测** | 本任务派单明确范围外(该路径已有既有契约),只核了未回归(A6 no_row 行为不变);来源=派单范围 |
| 时序 | 快照未更新窗口(12-21 病灶形态)/快照更新后窗口 | **测** | 合成快照构造 12-18 版+当日 20261221(A1 复现病灶);「更新后自动消失」=键集一致性保证,非代码分支 | 
| 时序 | 次日真发生基座切换 | **不测(显式声明)** | 结构上由快照重生覆盖,T 日收盘判定 T+1 生效(§5.1⑥ 防前视),快照未更新窗口内延续即最优口径;来源=P1 需求点 |
| 上下游依赖 | parity 沙箱切片清单(check_posrating_parity.mjs) | **测** | 已加符号+实跑 exit 0;来源=同组件消费点 |
| 上下游依赖 | 后端邮件链(check_signals.py 等) | **不测** | #414 另立任务,派单明令勿动;来源=派单约束 |
| 极端值 | daily 4068 行真实快照末行/首行(20100201) | **测** | R1-R3 真实快照层实测 + A4 覆盖期前;来源=真实快照 fixture 要求 |
| 回退路径 | 三级退化链逐级(每级有键集才用) | **测** | A7a-d + 源码形状守卫断言「旧病灶形态(无条件直返 off_base)不复活」;来源=fail-safe 要求 |
| 并发与重入 | — | **不测** | 纯前端判定函数(同步、无状态共享、快照只读),无并发面;来源=改动性质 |

## 六、同类错误面清单(§23.2 修 bug 三铁律)

病灶本质 = 「前端静态兜底口径 ≠ 快照重生后口径」的时序窗口分叉。同错误面 grep 全站 `_tdsS06BaseForDate`/`_tdsS06FiltersForDate`/`off_base` 消费点:

| 消费点 | 位置 | 处置 |
|---|---|---|
| 首页 AI 建议/信号视图判定 | common.js 判定单源(改后全站自动跟随) | ✅ 单源修复(§6.5 根因修复:改一个共享函数,不在 N 个 caller 打补丁) |
| 仿真弹窗(用户点名的「可买=可仿真买」) | app.js:~5000 | ✅ 同源 + P2 文案 |
| lab 凯利回测/轻标注 | lab.js 9061/9408/11399 | ✅ 同源 + 文案同步 |
| overfit 监控组集 | app.js:~2177 | ✅ 组集清单纳入 contBaseId(防 legacy 延续时静默 fail-open) |
| AI 认可度第 8 票 `_bidList` | app.js:~6774 | ✅ 纳入 contBaseId |
| parity 沙箱 | scripts/check_posrating_parity.mjs | ✅ 切片清单同步(漏=ReferenceError) |
| 后端邮件链 | check_signals.py 族 | ⏭ **#414 另立任务**,派单明令勿动(不在本分支改) |
| 生成器 | scripts/gen_kelly_mode_s06_state.py | 不改(快照结构/current 与末行同源是既有契约,R1 实测断言成立) |

## 七、举一反三清单(§23.3)

「同模式(超覆盖降级)还被谁用」:grep `out_of_range_fallback`/`coverage_end` 全站,消费面=上述 §六 表(逐项覆盖);**展示位**(§22 一致性)=首页状态槽/仿真弹窗/overfit 卡/AI 降亏下拉 title/CONS_TIP/lab 轻标注/fadeModeTitle/purpose-notes 八处,全部同步且 **grep 旧文案零残留**(「按 NEW14·14键 兜底」四文件 = 0)。

## 八、7 级阶梯自检(§6.5)

- 第 2 层(库里已有)成立:复用 `_tdsFadeModeById` 键集校验、`_tdsS06Status` 暴露通道、sliceDecl 沙箱工具副本(测试专用)、pytest 包装 node 机检先例(test_266 模式)——零新抽象、零新依赖。
- 新写的只有:一个 20 行判定函数(7 级第 7 层最小实现)+ 两份测试文件。
- 根因修复点=common.js 判定单源一处,不在 N 个 caller 打补丁。

## 九、git 与上线状态

- 本分支 commit 链:`1be8ddcd4`(首轮源码+测试)/ `e7752f438`(首轮 min)/ `1d36fe227`(首轮报告)/ **`a50d2596b`(返修 F1+F2 源码+测试)/ `2f2b720ee`(返修 min 重建)**,全部 push `origin/feat/sim-fallback-unify-20261222`;**未 push main**(机制 D,等主控 main-merge 统一 merge+bump+CI 自查)。
- base 新鲜:origin/main@94c50cc73,`merge-base --is-ancestor` 校验 base-fresh(首轮+返修各一次);全程无静默吞掉事件(§23.11)。
- CI 预期:全量 pytest 0 failed(本机=CI 同形态跑法);机检新增为合成层(CI 可跑)+真实层 SKIP-REAL 可见,符合「skip 可见非假绿」。
- 待主控:reviewer 复审 → main-merge(统一 bump 版本串+sw.js)→ §0 上线三查(main 链含 commit / 线上 app.min.js 含「快照还没更新到那天」/ 数据层无改动)。

## 十、返修段(2026-12-22 审查 FAIL 两处,F1+F2)

审查结论:首轮审查 FAIL,F1(新引入回归)+ F2(§23.3 同类错误面漏列),均在同分支返修,不新开分支。

### F1:app.js overfit 组集容器缺位 TypeError 被吞(新引入回归)
- **病灶**:首轮把 `_ovBidList` 扩为含 on/off/cont 三个 baseId,但 `s6Sets` 仍只初始化 `{a9:{},new14:{}}` → 延续基座为 legacy(如 new15)时 `s6Sets[bid][key]=true` 抛 TypeError,被 `_ovAggregateRecent` 函数尾 `catch(e){return null}` 吞掉 → overfit 整卡静默回退老 bank(app.js:2557/2589 调用点),与 diff 注释「防静默 fail-open」意图相反。
- **修复**(app.js `_ovAggregateRecent` 组集循环):容器先兜底建位 `s6Sets[bid] = s6Sets[bid] || {}` 再填键,legacy 基座照用其预设键集。
- **测试**(app.js overfit 层零覆盖正是漏网原因,本轮补齐):
  - 新增 `scripts/tests/s06_oor_overfit_layer_check.mjs`:vm 沙箱切 app.js(_ovAggregateRecent+overfit 辅助函数 16 符号)+ common.js(S06 判定层 14 符号)真实函数体,4 场景 6 断言——T1 legacy 延续不崩(非 null)+_s6.fallback 计数+按 new15 键集过滤(win_rate 判别器 50% vs a9 的 0%)/T2 bad_mode(new15)行同样不崩且按 new15 键集/T3 标准 a9 快照不回归/T4 双源未知退化 off_base 兜底不崩。**判别力实测**:临时还原病灶代码 → T1a-T2 全红(返回 null),恢复修复 → 6/6 ALLPASS。
  - pytest 包装 +2 用例(`test_f1_overfit_layer_machine_check` 机检 + `test_app_js_s6sets_container_fallback_shape` 源码形状守卫防回归复发)。

### F2:后端仿真执行链超覆盖口径未同步(§23.3 同类错误面漏列)
- **病灶**:首轮只改了前端,后端超覆盖仍返 off_base(new14)——快照重生失败/延迟日(12-21 即真实实例)前端 a9 延续 vs 后端 new14 兜底 = 两套口径复发,分叉方向翻转成「后端错」。属 #413「无论什么场景统一固化」目标内。
- **修复**:
  - `scripts/kelly_posrating.py` S06Resolver:超覆盖分支(信号日 > coverage_end)改走新方法 `_continuation_base()`——current.mode → daily 末行 effective_mode → off_base 三级退化链,与前端 `_tdsS06ContinuationBaseId` 同构(逐级校验 `FADE_MODE_PRESETS` 有键集才用,末级保留旧行为防坏数据);覆盖期之前(< coverage_start)维持 off_base(§23.7)。
  - `scripts/sim_trade_trigger.py` `s06_mode_for`:超覆盖分支改消费 `kp.S06Resolver(...).base_for_date()`,note 区分 `s06_beyond_coverage_continuation` / 旧 `s06_beyond_coverage_off_base_fallback`(无行/缺 coverage_end 等其余形态旧行为不变)。
  - `scripts/nextday_plan_generator.py`:经 `kp.S06Resolver` 消费,自动跟随,零改动。
- **测试**:新增 `scripts/tests/test_413_f2_backend_continuation_20261222.py` 11 用例——S06Resolver 6(超覆盖 a9 延续=12-21 病灶复现与前端 A1 对齐 / legacy new15 / 退化链 current 缺失→末行、双源未知→off_base / 覆盖期前旧行为 / 期内正常+缺行不回归 / 外推键集==末行键集)+ s06_mode_for 5(12-21 场景 mode=a9+continuation note / legacy+fail-safe / 期内 note=None 不回归 / 快照缺失旧行为)。时敏:日期全取合成 fixture,被测代码不取 today(),确定性跨天绿(L51)。
- **同类复扫**(§23.3):全 `scripts/` grep `out_of_range_fallback`——其余命中仅生成器(gen_kelly_mode_s06_state.py)与数据覆盖看门狗(check_s06_state.py)的注释/数据断言,不消费该分支,无需改;后端邮件链(check_signals.py)未 grep 出该分支消费,#414 范围不动。

### 返修轮测试结果(实测,末行原样)
- 返修两层 pytest:`test_413_s06_oor_continuation_20261222.py` + `test_413_f2_backend_continuation_20261222.py` = **16 passed**
- **全量 pytest(L52):`6983 passed, 7 skipped, 176 subtests passed in 985.21s`,exit 0**(较首轮 +12 新用例,0 failed)
- node:overfit 层 6/6 ALLPASS + 判定层 14/14 ALLPASS(真实快照层 R1-R3 含);`node --check` app.js/app.min.js + `py_compile` kelly_posrating/sim_trade_trigger OK
- parity:`check_posrating_parity.mjs` exit 0(basePool=2529,common.js 未动零回归)
- 返修轮边界增量(对 §五 清单):①输入域新增 legacy new15 在 overfit 聚合层的行为(T1/T2 实测);②上下游依赖新增后端三消费点(F2 测试 11 用例实测);③回退路径新增 s6Sets 容器缺位(形状守卫锁死)与后端三级退化链(6 用例锁死);并发与重入仍不适用(纯函数/只读)。
