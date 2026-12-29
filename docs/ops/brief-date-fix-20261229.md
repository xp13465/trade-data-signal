# #465 brief_push 守卫测试时敏跨日红修复(2026-12-29)

## 一句话结论

`test_main_no_subscribers_zero_change` 的 argv 没注入 `--date`,被测 `brief_push.main()` 的 `--date` 默认取 `datetime.now()`,12-29 起真实当天 ≠ brief.meta.date(20261228) 必红;修复 = 用被测 CLI 自带注入通道 `--date DATE` 钉住,零真实当天依赖,已过「单跑全绿 + 隔天绿两值 + 变异红对照 + 全量 0 failed」四关。

## 依据(可复核锚点)

- 病灶用例:`scripts/tests/test_brief_push_ledger_20261228.py::test_main_no_subscribers_zero_change`(原 166 行 `monkeypatch.setattr(sys, "argv", ["brief_push.py"])`,无 `--date`)
- 根因链:`scripts/brief_push.py:217` `ap.add_argument("--date", default=datetime.now().strftime("%Y%m%d"))` → date=真实当天 20261229;`brief_push.py:245-246` `if brief_date != date:` 拒推 → `main()` 返回 1 → 用例断言 `rc == 0` 红
- 修复前单跑实况(逐字):`FAILED scripts/tests/test_brief_push_ledger_20261228.py::test_main_no_subscribers_zero_change` / `1 failed, 5 passed in 0.11s` / stderr:`[brief_push] daily_brief 日期 20261228 != 指定 20261229，不推送（防推送错日内容）`
- 教训族:L52①(时敏用例冻结运行日)+ memory `tests-freeze-today-must-inject`;用例系 #460(2026-12-28)自建,当天绿次日红的同款复发。

## 修复内容(4 行新增,1 行替换)

`scripts/tests/test_brief_push_ledger_20261228.py` 唯一改动:

```python
-    monkeypatch.setattr(sys, "argv", ["brief_push.py"])
+    # 时敏冻结(L52/tests-freeze-today-must-inject):main 的 --date 默认取
+    # datetime.now(),不注入则真实当天≠brief.meta.date 时必红(跨日红)。
+    # 用被测 CLI 自带的注入通道 --date 钉住,与 DATE 常量同源,零真实当天依赖。
+    monkeypatch.setattr(sys, "argv", ["brief_push.py", "--date", DATE])
```

不新增任何写死日期字符串;`DATE` 仍是模块既有「固定测试日期」常量(push 流程只校验 date==brief.meta.date,无时敏)。被测源码 `scripts/brief_push.py` 零改动(变异 B 已还原,`git diff` 干净)。

## 同族扫描(§23.3 举一反三,其余 5 用例逐个核)

| 用例 | 是否走 main 默认 today() | 时敏? | 结论 |
|---|---|---|---|
| test_wrapper_binding_intact | 否(结构守卫) | 无 | 不动 |
| test_email_subscriber_writes_ledger | 否,DATE 直传 push_email | 无 | 不动 |
| test_email_send_failure_no_ledger | 否,同上 | 无 | 不动 |
| test_dry_run_no_ledger | 否,同上 | 无 | 不动 |
| test_no_email_field_no_send | 否,同上 | 无 | 不动 |
| test_main_no_subscribers_zero_change | **是(argv 无 --date)** | **有** | 本条修复 |

补充核对:测试文件内其余 `datetime`/`now` 出现仅 `brief_push.py` 源码侧 state `ts` 字段(用例不断言其值),无第二时敏点。

## 自测四件(命令+逐字输出)

1. 单跑全绿:`python -m pytest -q scripts/tests/test_brief_push_ledger_20261228.py` → `6 passed in 0.06s`
2. 隔天绿两值:DATE 常量拨到 `20261229` 跑 → `6 passed in 0.11s`;拨回 `20261228` 跑 → `6 passed in 0.09s`(两值均绿,证明不依赖真实当天;还原后 DATE 停在 20261228)
3. 判别力关(变异红对照,跑完均还原):
   - 变异 A(日期不匹配场景):argv 注入值改 `20261227`(与 brief.meta.date 不一致)→ `1 failed in 0.08s`,红;还原后绿
   - 变异 B(被测逻辑改坏):`scripts/brief_push.py:289` `state["pushed"] = date` 临时改 `state["pushed"] = "BROKEN"` → `1 failed in 0.11s`,红;还原后 `git diff scripts/brief_push.py` 干净
4. 全量(L52②,末行逐字引用,禁改写):见下节。

## 全量结果(pytest -q scripts/tests/,末行逐字)

`7372 passed, 7 skipped, 1 warning, 176 subtests passed in 1119.46s (0:18:39)`(exit=0;修复前主干已知 1 红即本用例,修后 0 failed)

## 边界维度清单(七轴,reviewer §10.8 独立复核对账用)

| 维度 | 测/不测 | 理由与来源 |
|---|---|---|
| 输入域 | 测 | argv 有/无 `--date` 两形态:无 --date 的真实当天形态已由修复前红+隔天绿两值覆盖;有 --date 由修复后 6/6 覆盖 |
| 状态组合 | 测 | state 文件初建/防重复写入由 test_main 既有断言(pushed==DATE)覆盖,变异 B 证明有判别力 |
| 时序 | 测 | 「当天=brief日 / 当天≠brief日 / 冻结日≠真实当天」三形态由隔天绿两值+变异 A 覆盖(本次病灶轴) |
| 上下游依赖 | 不测 | 未动被测源码 brief_push.py/notify.py(diff 干净),上下游契约零变化,单跑+全量已兜 |
| 极端值 | 不测 | DATE 为纯 YYYYMMDD 格式常量,无新数值边界;跨年(2026→2027)同属「值变化」已被两值验证模式覆盖 |
| 回退路径 | 测 | 变异 B 改坏 state 写入路径即回退形态,用例红=守护在位 |
| 并发与重入 | 不测 | 测试全程 monkeypatch+tmp_path 隔离,无共享状态(与 #460 建文件时同口径);L56 环境泄漏类风险由全量跑(含与其他用例组合)兜底 |

## git

- 分支:feat/brief-date-fix-20261229(自 origin/main 新建)
- 改动文件:scripts/tests/test_brief_push_ledger_20261228.py +4/-1;docs/ops/brief-date-fix-20261229.md(本报告)
- base commit:origin/main @ 55cd50cf4
