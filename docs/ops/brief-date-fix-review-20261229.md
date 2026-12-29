# #465 审查报告:test_brief_push_ledger 时敏跨日红修复(2026-12-29,reviewer 独立审查)

## 结论:PASS(可 merge)

改动面=纯测试文件单点修复(argv 注入 `--date DATE`),被测源码零改动,生产影响面为零。
实施方三句 claim 全部独立复现成立;根因链逐行核实并**实测复现**;判别力双变异红在位;
同族扫描干净;§10.8 边界对账差集 1 条已处置。以下逐项给证据(命令+逐字输出)。

审查人:reviewer agent(worktree agent-af243ed029d4c22c5,独立 fresh context)。
被审对象:`feat/brief-date-fix-20261229` @ `d5fb71994`(已推远端;本审查只读+只跑验证,
零业务代码改动,全程未碰 main / 未碰 feat 分支)。
环境:本机 mac,python3 3.11.0 / pytest 9.2.0,真实运行日 2026-12-29(与 DATE 常量 20261228
不同日——天然构成「跨日」判定条件,非人工构造)。

## 0. 改动面核对(diff 级)

- `git show --stat d5fb71994`:仅 2 文件——`scripts/tests/test_brief_push_ledger_20261228.py`(+4/-1)
  与 `docs/ops/brief-date-fix-20261229.md`(新增 70 行)。
- 测试文件唯一实质改动:`:169` argv 由 `["brief_push.py"]` → `["brief_push.py", "--date", DATE]`
  (外加 3 行时敏冻结注释);**`scripts/brief_push.py` 零改动**(diff 全量核对,提交内无该文件)。
- 改动分级(reviewer skill §2):B 级①单点逻辑,且属测试代码、无生产引用面——单 reviewer 单遍审口径。

## 1. 根因链复核(逐行核代码原文 + 实测复现)

代码原文(`scripts/brief_push.py`,d5fb71994 与 origin/main 同版):
- `:217` `ap.add_argument("--date", default=datetime.now().strftime("%Y%m%d"))` —— argv 不带
  `--date` 时 date=真实当天;
- `:245-247` `if brief_date != date:` → `return 1` —— 日期一致性校验拒推;
- 故旧形态(argv 仅 `["brief_push.py"]`)在「真实当天 ≠ brief.meta.date」时 `main()` 返回 1,
  用例断言 `rc == 0` 必红。链路成立。

**实测复现(变异 0,本审查新增,比实施方报告更进一步)**:临时把 `:169` 还原成旧形态
`["brief_push.py"]` 后单跑(今天真实日期 2026-12-29 ≠ DATE 20261228):

```
$ python3 -m pytest -q scripts/tests/test_brief_push_ledger_20261228.py
[brief_push] daily_brief 日期 20261228 != 指定 20261229，不推送（防推送错日内容）
FAILED scripts/tests/test_brief_push_ledger_20261228.py::test_main_no_subscribers_zero_change
1 failed, 5 passed in 0.08s
```

报错原文「指定 20261229」即 `:217` 默认值取到的真实当天——根因链不但读代码成立,
且被我独立复现。跑完已还原。

## 2. 实施方三句 claim 逐条独立核实(不采信自述,全部自己跑)

### a. 单跑 6/6 绿 —— 成立(本人在自己 worktree 检出 d5fb71994 跑)

```
$ python3 -m pytest -q scripts/tests/test_brief_push_ledger_20261228.py
......                                                                   [100%]
6 passed in 0.11s
```

注:此跑本身就是「跨日绿」证据——真实运行日 2026-12-29 ≠ DATE 常量 20261228,
旧形态在此配置下必红(见 §1 变异 0),新形态绿。

### b. 隔天绿双值(DATE=20261229 与 20261228 各跑一遍均绿)—— 成立

临时把 `:38` `DATE = "20261228"` 拨到 `20261229`(模拟同日/异日两形态)后单跑:

```
$ sed -i '' 's/^DATE = "20261228"  #/DATE = "20261229"  #/' scripts/tests/test_brief_push_ledger_20261228.py
$ python3 -m pytest -q scripts/tests/test_brief_push_ledger_20261228.py
......                                                                   [100%]
6 passed in 0.07s
```

拨回 20261228 的原值即 §2a 首跑(6 passed)。「真实当天」经 `--date` 注入后不再进入
被测路径(argparse default 被覆盖,`datetime.now()` 在 main 路径仅剩 state `ts` 字段且
用例不断言其值)——跨日/跨时区均无当天依赖。

### c. 判别力变异红 —— 成立

- **变异 A(注入错日,本人跑)**:argv 注入值临时改 `--date 20261227`(≠ brief.meta.date):

```
$ sed -i '' 's/"--date", DATE\]/"--date", "20261227"]/' scripts/tests/test_brief_push_ledger_20261228.py
$ python3 -m pytest -q scripts/tests/test_brief_push_ledger_20261228.py
[brief_push] daily_brief 日期 20261228 != 指定 20261227，不推送（防推送错日内容）
FAILED scripts/tests/test_brief_push_ledger_20261228.py::test_main_no_subscribers_zero_change
1 failed, 5 passed in 6.03s
```

红、且失败的正是被修用例,触发点正是 `:245-246` 日期一致性拒绝——判别力在位。
- **变异 B(brief_push.py:289 改坏)**:按派单口径不重跑;抽验 `git diff d5fb71994 --stat`
  为空 + `git status --porcelain` 为空——提交内 brief_push.py 零改动、我全程变异后工作区
  还原干净,diff 级证据在位。

三次变异(DATE 拨值/变异 A/变异 0)全部跑完即 `git checkout --` 还原,最终态
`git status --porcelain` 0 行、`git diff d5fb71994 --stat` 空、再单跑 6 passed(0.07s)。

## 3. L52 同族扫描复核(§23.3 举一反三)—— 文件内真无第二时敏点,兄弟文件亦干净

- 文件内:全文逐行读 + `grep -nE 'now\(|today\(|strftime|datetime'` → 唯一命中 `:167`
  是**新加注释里的字样**,零实际调用;其余 5 用例全部直传 `DATE` 常量、不进 `main()`
  (实施方同族表与实测一致)。
- 兄弟文件(全 suite `grep -rln brief_push scripts/tests/` 命中 3 个测试文件,逐个核):
  - `test_alertchain_hardening_20261003.py`:成功用例 `:173` wrapper 显式传
    `--date=20261009`(与 fixture meta.date 同值,已冻结);失败用例 `:152` 只传 `--dry-run`,
    但其隔离仓内 `brief_push.py` 的 `REPO=Path(__file__).parent.parent`=tmp 仓
    (`scripts/brief_push.py:45`),`from app.calendar import is_trading_day` 在 tmp 仓必
    ImportError → `:100-102` except 默认 True,**不读真实日历**,无时敏。
  - `test_business_channel_declaration_20261017.py`:仅静态登记表引用(`:68/:236`),不跑 main。
  - `test_backup_state_capture.py:29`:仅文件名常量列表引用。
  - 另两个命中为 fixtures jsonl(数据,非代码)。

## 4. §10.8 边界完整性独立复核(先自推再对账)

**独立推导**(先不看实施方清单,从「改动点+数据流上下游」推):
①日期一致性路径是否仍被行使 ②state `pushed` 断言 ③飞书通道计数断言 ④真实当天独立性
**含 CI 时区轴(CI=UTC,运行日与本地可差一天,旧形态即使北京同日也可能在 CI 红)**
⑤monkeypatch argv/env 自动还原无泄漏(L56 族)⑥文件内无第二时敏点 ⑦零真实外发护栏不受影响
⑧brief_push.py 零改动=生产零影响。

**对账表(三分类)**:

| 维度 | 对账结果 |
|---|---|
| 两边都有 | ①(=实施方输入域/时序轴)、②(=状态组合轴)、④前半(=时序轴隔天绿两值)、⑤(=并发与重入轴,L56 全量兜底)、⑥(=同族扫描)、⑧(=上下游依赖轴) |
| 实施方有我没有 | 极端值轴(跨年同属值变化)——接受 |
| **我有实施方没有(差集)** | **CI 时区轴**:实施方七轴未点名 CI=UTC 与本地日界差一天的场景。处置=**显式声明不测+理由**:修复后「真实当天」对被测路径零输入(`--date` 恒覆盖 argparse default,全文件 grep 零当天依赖),隔天绿两值证明的是「任意真实当天值都不影响」这一全称命题,CI 时区差只是「真实当天取另一值」的特例,已被同一证据覆盖;无需补测。 |

差集处置完毕,无需上报主控的未覆盖项。

## 5. 尺子验证行(reviewer skill §10.0)

- 本次探针=pytest 运行被审测试文件 + sed 临时变异(git checkout 还原);**判别力证据**=变异 0
  (旧形态)与变异 A(错日)**双红**,红因均为我构造的坏且正是被测守护点——尺子先红过再绿。
- 样本真实性:判定「跨日绿」用的运行日=真实今天 2026-12-29(非人工构造时点)。
- 门控:仅执行 pytest 测试文件与 sed/git 只读还原,零业务脚本执行、零生产数据触碰;
  零真实外发(被测文件自带 smtp_guard 双保险,全程未绕过,SMTP 触发即 AssertionError)。
- 残留后台任务:无(全程命令 <10s,无 moved to background)。

## 6. 附注(低优先,不阻断)

1. **实施报告 git 段 base 笔误**:`docs/ops/brief-date-fix-20261229.md:70` 写
   「base commit:origin/main @ 55cd50cf4」,实测 `d5fb71994` 父提交=`43385b830`
   (=origin/main 实际位置);`55cd50cf4` 在 `origin/feat/closeout-20261229` 上、非 origin/main
   (`git merge-base --is-ancestor 55cd50cf4 d5fb71994` → 非祖先)。**分支 base 本身正确且
   新鲜**(真 origin/main 之上,无合并陈旧问题),仅报告陈述与事实不符,留档提示 merge 时
   以实际父提交为准。
2. 全量 pytest(7372 passed, 1119.46s)未重跑,引用实施方自测(派单口径:单文件级验证即可;
   实施方已跑全量,末行原样引用无美化痕迹)。merge 后 CI 全量会再兜一层(上线关)。
3. 冒烟测试不适用说明:纯测试文件改动,无生产影响面(不改 brief_push.py/数据产物/前端/部署链),
   `docs/smoke-checklist.md` P0 无受影响项,故本轮不跑冒烟(非遗漏)。

## 7. 结论

- 根因链:代码原文逐行核实 + 实测复现(变异 0 红,报错含真实当天 20261229)——成立。
- 修复:被测 CLI 自带注入通道,与既有 `DATE` 常量同源,零真实当天依赖;三句 claim
  (单跑 6/6、隔天绿双值、变异 A 红)全部独立复现。
- 同族:文件内无第二时敏点,3 个兄弟文件逐一核干净。
- 边界:七轴对账差集 1 条(CI 时区轴)已显式处置。
- **PASS,建议主控走 main-merge 放行。**

---
配套:实施报告 `docs/ops/brief-date-fix-20261229.md`(d5fb71994 内);被测文件
`scripts/tests/test_brief_push_ledger_20261228.py:166-169`;根因锚点
`scripts/brief_push.py:217,245-247`。
