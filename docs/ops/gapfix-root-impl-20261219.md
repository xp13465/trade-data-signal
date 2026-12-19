# #400 gap-fix 治本三件 + #398 polish 两件 实施报告(2026-12-19)

> 任务 #400。背景:12-18 deploy 死锁 16 轮事故(根因链 `docs/ops/gap-fix-20261219.md`),用户已拍板按治本方向实施。
> 分支 `feat/gapfix-root-20261219`,base = origin/main @ `3eb474675`。改 `scripts/` 源码 ⇒ 按 L52 已跑全量 `pytest -q scripts/tests/`(结果见 §六)。
> 本报告 = 五项逐项「依据+预期+证据用例」三件(§5.7)+ 边界维度清单(§5.8① 出口)+ 同类错误面清单(§23.2③)。

## 一、五项改动逐项

### ① ci.yml ③b 校验3 转正 FAIL 阻断

- **依据**:`.github/workflows/ci.yml:126`(改前)`continue-on-error: true`;12-18 事故=main 缺 app.min.js,校验3 在 CI 实际 FAIL 被吞 ⇒ 三个 merge 假绿放行,死锁 16 轮无人察觉(`docs/ops/gap-fix-20261219.md`)。
- **改动**:删 `continue-on-error: true`;步骤名「尽力而为」→「FAIL 阻断」;同步注释(步骤 note + 文件头挂载项 L8/L14-15/L81 三处措辞)+ `scripts/check_version_consistency.py` `--checks` 用途段 docstring(「尽力而为」→FAIL 阻断口径)。
- **预期**:校验3 FAIL 时 CI run 红,不再被吸收;与 deploy.sh 硬门禁(全量 1,2,3 阻断)两端同口径。
- **证据用例**:`test_400_gapfix_rootfix_20261219.py::test_a1/a2/a3`(步骤块内无 `continue-on-error:` 键行 / 步骤名无「尽力而为」/ 头部已声明转正)。
- **前置风险评估(terser/rcssmin 联网)**:
  - rcssmin 走 `pip install`(PyPI),体积小,可靠性高,沿用原样。
  - terser 首次经 `npx --yes terser` 联网下载(`scripts/build_min.py:177/222` 既有机制,非本次引入)。**评估=不加预装/缓存,直接转正**,理由:①生产 deploy.sh 硬门禁早已每次跑同一依赖面(同一 npx terser 重建对比)长期在产,口径本就一致;②偶发基础设施红的处置=重跑该 run,与「假绿放行 16 轮死锁」的危害完全不对称——宁可真红不假绿;③CI runner 每次全新,npx 缓存收益有限。
  - **未验证项(诚实标注,不拍脑袋)**:npm registry 在 GitHub Actions runner 上的偶发下载失败率未实测;备选方案(npm 缓存 / `npx --yes terser@<pin>` 固定版本)未采纳未验证,如后续出现 infra 红再评估。

### ② deploy.sh 连败告警 dedup 密度(21600 → 7200)

- **依据**:`scripts/deploy.sh:104-113`(改前)`--dedup-window 21600`;12-18 停摆 16:23→22:04 六小时,16:52 实发一条后被 6h 窗压制,后续 15 轮失败零提醒(RCA 证伪「缺维度」,真问题=密度)。
- **改动**:窗口 21600→7200(最小改动);注释更新说明动机;告警正文补一句「停摆持续期间每 2 小时重发本告警直至恢复」;同步告警 checker 登记表 `docs/ops/alert-checker-registry-20261015.md` #46 四元组(21600→7200 + 事故依据)。
- **预期**:持续停摆时每 ~2h 收到一条(旧=6h 一条);首报必达语义不变(check_dedup 无状态/出窗即放行,`scripts/notify.py:2697-2728` 实读确认);2h 内仍抑制(15min 一轮的轰炸面不变)。
- **证据用例(打桩零外发)**:`test_400_...py::test_b3` —— 只调 `notify.check_dedup/update_dedup` 纯状态函数(monkeypatch DEDUP_FILE 到 tmp),不触任何发送路径:①无状态→不抑制(首报必达)②刚发过→抑制③**3h 前(出 2h 窗)→允许重发**(同时验证判别力:同一时点旧 21600 窗下仍被压制,证明改动真改变行为)④1h 前→抑制。另 `test_b1/b2`(deploy.sh 窗口值=7200 且旧值不残留 / 登记表 #46 同步 7200)。
- **为何不选「恢复通知+周期重发」重构**:周期重发=新机制(需状态机改 deploy_fail_tracker),超出「最小改动」;2h 窗已达成「持续停摆每 ~2h 一条」的实现预期,且 notify.py 现有能力(check_dedup 窗口判定)直接支持,零新增机制(7 级阶梯第 2 层:复用现有)。

### ③ main-merge.sh 冲突提示去陷阱

- **依据**:`scripts/main-merge.sh:329-330`(改前)「请主控人工处理冲突后, 再重跑本脚本或手动 commit」;9bc95c370 事故=主控照「或手动 commit」收尾,绕过机制C(CHANGED_SRC 检测 `scripts/main-merge.sh:378-387`)漏 build_min+bump ⇒ main 缺 app.min.js ⇒ deploy 死锁 16 轮。
- **改动**:提示改三行——①人工解冲突后 `git commit --no-edit` 完成本次 merge ②**必须重跑本脚本**(feat 已在祖先链,重跑时 merge 为 no-op「Already up to date」,直接走完 build_min/bump/CI 自查链)③禁止把「手动 commit」当收尾+事故编号警示。
- **resume 语义核对(任务书要求,已核实)**:任务书所指「resume 断言」(`main-merge.sh:314-321`,MAIN_MERGE_RESUME=1 自更新 exec 模式)**不适用**冲突后重跑场景——冲突后重跑不是 resume 模式,而是**全新一轮运行**:第 5 步 `git merge $MERGE_REF` 因 feat 已是 HEAD 祖先返回 rc=0(Already up to date)⇒ `git merge --quiet origin/main...$MERGE_REF` 三点 diff 仍能检出 feat 的前端源码改动(origin/main 此刻尚未前进,push 在后)⇒ build_min+bump 照常执行。**沙箱实测**:`test_c3` 建仓→制造冲突→解冲突 `git commit --no-edit`→重跑同条 merge 命令,断言 rc=0 且输出含 "Already up to date";`test_c4` 未 commit 就重跑,断言 `git checkout main`/`git merge` 至少一个非零退出(不静默通过,脚本 `set -euo pipefail` 会停)。
- **证据用例**:`test_c1/c2/c3/c4`(措辞守卫 + bash -n + 两个沙箱实测)。

### ④ #398 polish-1:make_fixtures KeyError 裸崩 → 清晰报错

- **依据**:`scripts/check_overfit_split_parity.py:64-74`(改前)`split_full` 对 `src["ma3"]` 直接下标,12-03 前旧 src 无 ma3 键 ⇒ KeyError 裸崩(trace 一行看不出缺什么/怎么修)。
- **改动**:`make_fixtures` 前置校验 `EXT_KEYS` 全在(守卫在根因点单点,不在 N 个调用处打补丁):缺键 ⇒ stderr 三行「缺哪些键 / 期望格式(ma3 自 2026-12-03 起必有) / 怎么修(换 12-03 后的 src 或确认传的是拆分前全量而非已拆分文件)」+ exit 2(与既有用法错误码同档,不吞异常)。
- **预期**:旧 src 缺 ma3 ⇒ 不再裸崩,rc=2 + 可读报错;键全 ⇒ 行为不变。
- **证据用例**:`test_d1`(缺 ma3 的 src ⇒ rc=2,stderr 含「ma3/缺 ext 键/2026-12-03/怎么修」,无 KeyError)/ `test_d2`(键全 ⇒ rc=0,ext 夹具含 ma3、main 不含——正常路径回归)。

### ⑤ #398 polish-2:两处描述文字补 ma3

- **依据**:`scripts/deploy.sh:581`(改前)注释「ext 含 by_k/filtered_by_k」未提 ma3;`check_overfit_split_parity.py` docstring ②断言「ext 含 by_k/filtered_by_k」同漏(#398 补代码时漏了两处纯文字)。**顺带(举一反三)**:docstring ①「六个数据块」列举也不含 ma3(DATA_KEYS 实为 7 键,`check_overfit_split_parity.py:42-43`),同步改「七个数据块(…/ma3)」。
- **改动**:两处锚点文字 + ①计数行,共三处文字;不动任何逻辑。
- **预期**:描述与代码实际键清单一致(ext=by_k/filtered_by_k/ma3)。
- **证据用例**:`test_e1/e2` 源码形状守卫(两文件必含「ext 含 by_k/filtered_by_k/ma3」+「七个数据块」)。
- **同类描述扫描(§23.3)**:`grep -rn "by_k/filtered_by_k" scripts/ docs/`(非 archive)结果——`overfit_monitor.py`/`check_r2_consistency.py` 各处均为 B拆分历史叙述或指纹口径描述,键清单权威在 `EXT_KEYS` 单一事实源(已含 ma3);`docs/ops/overfit-p3-impl-20261218.md`/`obs398-impl-20261218.md` 为历史报告不追改;`check_overfit_split_parity.py:4`【目的】行的「(by_k/filtered_by_k 拆分…)」为拆分机制历史描述,紧随其后的【口径】段(第 8-11 行)已含 ma3 为权威描述,不重复堆砌。

## 二、修改文件清单

| 文件 | 项 |
|---|---|
| `.github/workflows/ci.yml` | ① |
| `scripts/check_version_consistency.py`(docstring) | ① 举一反三 |
| `scripts/deploy.sh` | ②⑤ |
| `docs/ops/alert-checker-registry-20261015.md`(#46) | ② 登记表同步 |
| `scripts/main-merge.sh` | ③ |
| `scripts/check_overfit_split_parity.py` | ④⑤ |
| `scripts/tests/test_400_gapfix_rootfix_20261219.py`(新增) | 全部证据用例 |
| `scripts/tests/test_hc21_deploy_push_gate.py` | ② 独立断言面同步(L59 同族,详见 §三) |

## 三、同类错误面清单 + 逐项处置(§23.2/§23.3)

1. **「尽力而为/continue-on-error」残留面**:全仓 grep,ci.yml 内仅剩历史性叙述(「#261 时曾为…」过去式,如实保留);`scripts/update_all.sh:142`/`deploy.sh:842/992`/`fund_nav_selfheal.sh:211` 的「尽力而为」指 macOS nohup 后台机制,与校验3 无关,不动。
2. **21600 窗口独立断言面(L59 同族)**:全量首跑 2 failed = `test_hc21_deploy_push_gate.py:161` 把 `--dedup-window 21600` 硬编码进通知契约断言(不在本次 diff 里的 CI 内断言面)⇒ 已同步 7200,该文件 10/10 绿;`test_204_etfscore_loud.py:152` 的 21600 属 r2_channel_upload_fail_etf-score 键,与本次改动无关(未动);`docs/ops/alert-checker-registry-20261015.md` #46 已同步(其余 21600 条目属其它 checker,不动)。
3. **deploy 停摆告警文案其它副本**:grep 全仓无第二处描述 deploy 停摆去重窗的活文档(登记表 #46 是唯一登记点,已同步)。
4. **main-merge 冲突提示其它出口**:`main-merge.sh` 内 merge 失败出口仅此一处(exit 4);diverged 分支出口(exit 10)提示已正确(「请人工确认后再跑本脚本」),无「或手动」类陷阱措辞,grep 确认。
5. **make_fixtures 同类裸下标**:check_overfit_split_parity.py 内其余下标消费(`check()` 的 ②③段)均先判 `in`/`.get`,无同类裸崩;`split_full` 的 `src["by_k"]/src["filtered_by_k"]` 同在守卫覆盖(EXT_KEYS 全量前置校验)。
6. **前端源码/数据产物**:本次零前端源码、零数据产物改动 ⇒ 不涉 §21 公示/§22 三步同步;sw.js 版本串由主控 main-merge 统一 bump(机制 C),本分支不自行 bump。

## 四、边界维度清单(tester skill §5.3.1 七轴,供 reviewer §10.8 独立复核对账)

| 维度 | 测/不测 | 理由 | 来源 |
|---|---|---|---|
| 输入域 | 测 | ④旧 src 缺 ma3 / 缺多键组合走 EXT_KEYS 全量前置校验(test_d1);键全正常路径(test_d2);②check_dedup 无状态/1h/3h 三态(test_b3) | ④⑤ |
| 状态组合 | 测 | ③沙箱三态:冲突未解(checkout/merge 被拒)/已 commit 重跑(no-op rc=0)/feat 已祖先(test_c3/c4);②dedup 有无状态组合(test_b3 场景1/2) | ③② |
| 时序 | 测 | ②last_alerted 1h/3h/6h+ 时序窗判定(test_b3 场景3/4/5,动态推导日期,无写死字面量 L51);③merge 前后重跑顺序 | ②③ |
| 上下游依赖 | 测(形状)+不测(端到端) | ①ci.yml ③b 依赖 pip/npx 联网——CI 端到端要等真实 CI run(主控合入后 §0 查 CI 结论);本机只做形状守卫+生产同依赖面论证(见 ①风险评估) | ① |
| 极端值 | 测 | ②window≤0/状态文件损坏/缺 last_alerted ⇒ check_dedup fail-open 返回 False(既有实现 `notify.py:2706-2728`,本测试覆盖无状态路径;损坏文件路径为既有行为未动) | ② |
| 回退路径 | 不测 | ①CI 红=重跑 run(设计内处置);②③④⑤回退=直接改回旧值/旧文案(git revert 即可,无状态迁移) | ①②③④⑤ |
| 并发与重入 | 不测 | ④make_fixtures 单文件单进程工具,无并发面;②update_dedup 已有 flock(`notify.py:2748-2766` 既有,未动);③main-merge 本身单实例语义,冲突重跑是人工串行操作 | ②③④ |

## 五、git/上线链

- 分支 `feat/gapfix-root-20261219`(从 origin/main @ `3eb474675` 切,`git branch --show-current` 确认);只 push feat,不 push main(机制 D)。
- 无版本串改动(零前端源码)⇒ main-merge 时 build_min 产物不变,bump 由主控统一执行(机制 C)。
- 上线生效点:①ci.yml 在 feat push 的 PR CI/合入后 CI 立即生效;②③在云上 git pull 后生效(deploy.sh/main-merge.sh 均在云上 main 同步链内);④⑤纯本地工具文字。**②的登记表与 deploy.sh 同 commit,无多副本撕裂。**

## 六、全量测试(L52)

- 首跑(改后、hc21 未同步时):`2 failed, 6879 passed, 7 skipped, 1 warning, 176 subtests passed in 987.20s (0:16:27)`——2 failed = hc21 旧窗口断言面(见 §三.2),同步后该文件单独 10/10 绿。
- **复跑(hc21 同步后,最终交付口径)**:见下(填于跑完后):

```
6881 passed, 7 skipped, 176 subtests passed in 971.14s (0:16:11)
```

(6879+2failed=6881,与首跑计数对账一致;0 failed。)

## 七、commit

- `fix(#400): ...`(见 git log,本报告随代码同分支提交)
