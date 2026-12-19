# #400 gap-fix 治本三件 + #398 polish 两件 实施报告(2026-12-19)

> 任务 #400。背景:12-18 deploy 死锁 16 轮事故(根因链 `docs/ops/gap-fix-20261219.md`),用户已拍板按治本方向实施。
> 分支 `feat/gapfix-root-20261219`,base = origin/main @ `3eb474675`。改 `scripts/` 源码 ⇒ 按 L52 已跑全量 `pytest -q scripts/tests/`(结果见 §六)。
> 本报告 = 五项逐项「依据+预期+证据用例」三件(§5.7)+ 边界维度清单(§5.8① 出口)+ 同类错误面清单(§23.2③)。

## 一、五项改动逐项

### ① ci.yml ③b 校验3 转正 FAIL 阻断 + A1 返工:空转根因根治(同批收口)

**初版(已被 reviewer 实测推翻,如实留痕)**:初版依据「12-18 校验3 在 CI 实际 FAIL 被 c-o-e 吞掉」——reviewer 拉死锁期 4 个 merge(00ee523de/e7caa5115/d1ad649f8/0052973ef)+ 最新 main(8c9ed0d79)共 5 run 的 CI API:③b step conclusion **全 success**(c-o-e 吞 FAIL 时 step 应显 failure)且时长仅 7~13s(本地真重建 8 对需 ~2.5min)⇒ 校验3 在 CI 根本没产生 FAIL,是**空转绿**。教训:未做 CI API 实测就采纳任务书叙述,违反 §5.0 实测可核。

**真根因(空转链,代码实读)**:CI 上 terser 重建失败(具体失败原因日志需 admin 权限拉不到,**未验证**;由修复后首个真实 run 的 FAIL 报文暴露)→ `build_min.build_pairs_in_memory:276-278` 安全网「失败 continue 不进 dict」→ 校验器 `_check3_once` 旧「`rebuilt_key not in rebuilt` → 保守不 FAIL」skip ⇒ min 过期(12-18 形态:9bc95c370 改 app.js 带旧 app.min.js)也 PASS。死锁期云上 deploy 校验3 真跑真 FAIL(触发死锁),CI 上空转——两环境依赖面实际不同,初版「同依赖面长期在产」声称同样被证伪。

**A1 返工三件(a+b+c 组合,全上)**:
- **a) 校验器语境语义收紧**(`check_version_consistency.py:_check3_once`):`rebuilt_key not in rebuilt` 一律计 problems——源在工作区 ⇒ 报「无法校验(重建失败: terser/rcssmin…)」;源缺失 ⇒ 报「无法校验(源缺失于工作区…)」。**语义分离**:`build_min.main()` 安全网语境的缺源/失败跳过完全不动(测试 `test_non_git_data_root_missing_source_now_fails_not_green` 双断言:build_pairs_in_memory 仍 `== {}` 不失败,校验器必 FAIL)。**防误伤**:「新源未 commit」不误伤——`_read_source` 对 git show 失败回退读工作区,重建仍成功进 dict,不走 FAIL 分支(代码实读 `build_min.py:140-171`);deploy/CI 环境上 8 对源必在(deploy.sh 只在代码仓 `$GIT_REPO/static-site` 跑),不触达「缺源 FAIL」分支。
- **b) CI ③b 前置 terser 可用性硬检查**:`npx --yes "$BUILD_MIN_TERSER_SPEC" --version` 不可用立即红,不再逐对静默失败。
- **c) 版本钉**:`export BUILD_MIN_TERSER_SPEC="terser@5.51.4"`——**依据=本地实测**(2026-12-19 本分支基线:terser 5.51.4 重建 8 对与已提交 min 逐位一致,app.min.js=07d63db5,与 reviewer 实验 A 的 HEAD 重建值相同)。`build_min._terser_spec()` 默认裸 "terser" ⇒ 不设 env 时命令逐字节不变(**生产 deploy.sh 零行为变更**,单测 test_a5 双向钉住);消除「各环境 npx 拉不同版本→压缩输出漂移→假红」的版本漂移面。若未来云端 terser 升级致输出漂移,CI 会真红 ⇒ 处置=云端重建 min 后同步更新版本钉(不是重跑)。

- **预期(可观测)**:①改坏任一 min(源新 min 旧)⇒ CI ③b/本地校验3 rc=1;②terser 不可用/重建失败 ⇒ 校验3 FAIL(不再空转绿);③源+HEAD 都拿不到 ⇒ FAIL(#371「缺源即绿」同族一并根治);④terser 可用+min 正确 ⇒ PASS 且 n_checked=8;⑤生产 deploy.sh 行为零变更(默认裸 terser)。
- **证据用例(全部真跑)**:
  - 变异验证(本地真跑,非桩):往 `static-site/app.min.js` 追加 1 字节 → `python3 scripts/check_version_consistency.py --checks 3` → **FAIL rc=1**,报文「app.min.js(当前 575d073b ≠ HEAD重建 07d63db5)」(与 reviewer 实验 A 同形);恢复后基线 **PASS rc=0**(8 对全重建成功,md5 与 HEAD 逐位一致,日志 `/tmp/a1-check3-baseline.log`)。
  - 空转检测断言:`test_277::test_case6`(重建结果只含 CSS 对 = 12-18 CI 空转形态复刻 ⇒ FAIL 且报文列出全部失败 min 文件名,不再 skip);`test_case7`(缺源且不可重建 ⇒ FAIL,#371 同族);`test_400::test_a4`(③b 前置硬检查 + 版本钉 5.51.4 在位,换版本号须重新实测否则红);`test_a5`(BUILD_MIN_TERSER_SPEC 未设 ⇒ 命令逐字节等同历史 `["npx","--yes","terser",…]`,设了 ⇒ spec 替换;`_check_terser` 同语义);`test_a6`(校验器源码不得残留旧空转语义措辞)。
  - 行为级:`test_build_worktree_source` 两用例按新语义更新(成功文案「0 对跳过」;`test_non_git_data_root_missing_source_now_fails_not_green` 把旧「缺源即绿合法」断言反转为必 FAIL——该旧断言正是 #371 登记的病灶语义,受返工指令 a 授权修改,非静默放松/收紧)。
- **O1 连带修正**:main-merge.sh 提示「main 缺 app.min.js」→「main 的 app.min.js 过期(app.js 新源带旧 min)」;ci.yml 头部/步骤注释、本报告、test_400 docstring 四处「被 c-o-e 吞 FAIL」错误表述全部改为空转绿口径。

### ② deploy.sh 连败告警 dedup 密度(21600 → 7200)

- **依据**:`scripts/deploy.sh:104-113`(改前)`--dedup-window 21600`;12-18 停摆 16:23→22:04 六小时,16:52 实发一条后被 6h 窗压制,后续 15 轮失败零提醒(RCA 证伪「缺维度」,真问题=密度)。
- **改动**:窗口 21600→7200(最小改动);注释更新说明动机;告警正文补一句「停摆持续期间每 2 小时重发本告警直至恢复」;同步告警 checker 登记表 `docs/ops/alert-checker-registry-20261015.md` #46 四元组(21600→7200 + 事故依据)。
- **预期**:持续停摆时每 ~2h 收到一条(旧=6h 一条);首报必达语义不变(check_dedup 无状态/出窗即放行,`scripts/notify.py:2697-2728` 实读确认);2h 内仍抑制(15min 一轮的轰炸面不变)。
- **证据用例(打桩零外发)**:`test_400_...py::test_b3` —— 只调 `notify.check_dedup/update_dedup` 纯状态函数(monkeypatch DEDUP_FILE 到 tmp),不触任何发送路径:①无状态→不抑制(首报必达)②刚发过→抑制③**3h 前(出 2h 窗)→允许重发**(同时验证判别力:同一时点旧 21600 窗下仍被压制,证明改动真改变行为)④1h 前→抑制。另 `test_b1/b2`(deploy.sh 窗口值=7200 且旧值不残留 / 登记表 #46 同步 7200)。
- **为何不选「恢复通知+周期重发」重构**:周期重发=新机制(需状态机改 deploy_fail_tracker),超出「最小改动」;2h 窗已达成「持续停摆每 ~2h 一条」的实现预期,且 notify.py 现有能力(check_dedup 窗口判定)直接支持,零新增机制(7 级阶梯第 2 层:复用现有)。

### ③ main-merge.sh 冲突提示去陷阱

- **依据**:`scripts/main-merge.sh:329-330`(改前)「请主控人工处理冲突后, 再重跑本脚本或手动 commit」;9bc95c370 事故=主控照「或手动 commit」收尾,绕过机制C(CHANGED_SRC 检测 `scripts/main-merge.sh:378-387`)漏 build_min+bump ⇒ main 的 app.min.js 过期(app.js 新源带旧 min)⇒ deploy 死锁 16 轮。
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
| `.github/workflows/ci.yml` | ①(含 A1 返工:前置硬检查+版本钉+空转口径注释) |
| `scripts/check_version_consistency.py` | ① A1-a:校验器语境不可校验一律 FAIL(docstring 同步) |
| `scripts/build_min.py` | ① A1-c:`_terser_spec()` env 覆盖(默认裸 terser,零行为变更) |
| `scripts/deploy.sh` | ②⑤ |
| `docs/ops/alert-checker-registry-20261015.md`(#46) | ② 登记表同步 |
| `scripts/main-merge.sh` | ③(+O1 措辞:缺→过期) |
| `scripts/check_overfit_split_parity.py` | ④⑤ |
| `scripts/tests/test_400_gapfix_rootfix_20261219.py`(新增) | 全部证据用例(含 A1 守卫 a4/a5/a6) |
| `scripts/tests/test_277_version_check_toctou_20261022.py` | ① A1 空转守卫 case6/7 + 夹具升级 8 对全量(JS 桩) |
| `scripts/tests/test_build_worktree_source_20261107.py` | ① A1 语义反转:缺源即绿→必 FAIL(受返工指令 a 授权) |
| `scripts/tests/test_hc21_deploy_push_gate.py` | ② 独立断言面同步(L59 同族,详见 §三) |
| `docs/pending-features-index.md`(#371) | ① #371「③b 缺源即绿」半边根治登记 |

## 三、同类错误面清单 + 逐项处置(§23.2/§23.3)

1. **「尽力而为/continue-on-error」残留面**:全仓 grep,ci.yml 内仅剩历史性叙述(「#261 时曾为…」过去式,如实保留);`scripts/update_all.sh:142`/`deploy.sh:842/992`/`fund_nav_selfheal.sh:211` 的「尽力而为」指 macOS nohup 后台机制,与校验3 无关,不动。
2. **21600 窗口独立断言面(L59 同族)**:全量首跑 2 failed = `test_hc21_deploy_push_gate.py:161` 把 `--dedup-window 21600` 硬编码进通知契约断言(不在本次 diff 里的 CI 内断言面)⇒ 已同步 7200,该文件 10/10 绿;`test_204_etfscore_loud.py:152` 的 21600 属 r2_channel_upload_fail_etf-score 键,与本次改动无关(未动);`docs/ops/alert-checker-registry-20261015.md` #46 已同步(其余 21600 条目属其它 checker,不动)。
3. **deploy 停摆告警文案其它副本**:grep 全仓无第二处描述 deploy 停摆去重窗的活文档(登记表 #46 是唯一登记点,已同步)。
4. **main-merge 冲突提示其它出口**:`main-merge.sh` 内 merge 失败出口仅此一处(exit 4);diverged 分支出口(exit 10)提示已正确(「请人工确认后再跑本脚本」),无「或手动」类陷阱措辞,grep 确认。
5. **make_fixtures 同类裸下标**:check_overfit_split_parity.py 内其余下标消费(`check()` 的 ②③段)均先判 `in`/`.get`,无同类裸崩;`split_full` 的 `src["by_k"]/src["filtered_by_k"]` 同在守卫覆盖(EXT_KEYS 全量前置校验)。
6. **前端源码/数据产物**:本次零前端源码、零数据产物改动 ⇒ 不涉 §21 公示/§22 三步同步;sw.js 版本串由主控 main-merge 统一 bump(机制 C),本分支不自行 bump。
7. **「校验器空转绿」同族面(A1 返工举一反三)**:①旧「缺源即绿」被 `test_build_worktree_source_20261107.py` 正式当合法断言(已随 A1-a 反转为必 FAIL);②`test_277` 夹具本身依赖「缺 6 对源走 skip」才成立(已升级 8 对全量+JS 桩);③CI ⑥⑦(Job 2 数据产物门禁)是**另一族**已知步骤级 c-o-e 吸收(ci.yml 注释已有诚实标注+完整性校验兜底,#261/#262 处置在案),与校验3 不同键不同源,不动;④校验1/2(③a)纯静态无工具依赖,无空转面;⑤check_version_progress(②)/check_fade_keys(①)纯 Python 自包含,无外部工具空转面。
8. **「被 c-o-e 吞 FAIL/缺 app.min.js」错误表述副本**:全仓 grep(`缺 app.min.js|c-o-e 吞|实际 FAIL`)——ci.yml 2 处/报告 2 处/test_400 docstring 1 处/main-merge.sh 1 处共 6 处已全部改为空转绿+「min 过期」口径;其余 grep 命中均为历史报告/新守卫测试引文(如实保留)。

## 四、边界维度清单(tester skill §5.3.1 七轴,供 reviewer §10.8 独立复核对账)

| 维度 | 测/不测 | 理由 | 来源 |
|---|---|---|---|
| 输入域 | 测 | ④旧 src 缺 ma3 / 缺多键组合走 EXT_KEYS 全量前置校验(test_d1);键全正常路径(test_d2);②check_dedup 无状态/1h/3h 三态(test_b3);①min 正确(基线 PASS)/min 改坏(变异 FAIL)/重建失败(test_case6)/缺源(test_case7)四态 | ④⑤① |
| 状态组合 | 测 | ③沙箱三态:冲突未解(checkout/merge 被拒)/已 commit 重跑(no-op rc=0)/feat 已祖先(test_c3/c4);②dedup 有无状态组合(test_b3 场景1/2);①env 设/不设 BUILD_MIN_TERSER_SPEC 双态(test_a5) | ③②① |
| 时序 | 测 | ②last_alerted 1h/3h/6h+ 时序窗判定(test_b3 场景3/4/5,动态推导日期,无写死字面量 L51);③merge 前后重跑顺序 | ②③ |
| 上下游依赖 | 测(行为/桩)+不测(CI 端到端) | ①③b 依赖 pip/npx 联网——CI 端到端须等首个真实 run(主控 §0 查:③b 时长 ≥30s 才可能是真重建,若仍 7~13s 即空转仍在,reviewer O3 判据;本机已真跑基线 PASS + 变异 FAIL 各一次,~2.5min/次);CI 上 terser 具体失败原因未验证(日志需 admin 权),由修复后 FAIL 报文暴露。②b3 打桩;③沙箱真 git | ①②③ |
| 极端值 | 测 | ②window≤0/状态文件损坏/缺 last_alerted ⇒ check_dedup fail-open 返回 False(既有实现 `notify.py:2706-2728`,本测试覆盖无状态路径;损坏文件路径为既有行为未动) | ② |
| 回退路径 | 不测 | ①CI 红=重跑 run(设计内处置);②③④⑤回退=直接改回旧值/旧文案(git revert 即可,无状态迁移) | ①②③④⑤ |
| 并发与重入 | 不测 | ④make_fixtures 单文件单进程工具,无并发面;②update_dedup 已有 flock(`notify.py:2748-2766` 既有,未动);③main-merge 本身单实例语义,冲突重跑是人工串行操作 | ②③④ |

## 五、git/上线链

- 分支 `feat/gapfix-root-20261219`(从 origin/main @ `3eb474675` 切,`git branch --show-current` 确认);只 push feat,不 push main(机制 D)。
- 无版本串改动(零前端源码)⇒ main-merge 时 build_min 产物不变,bump 由主控统一执行(机制 C)。
- 上线生效点:①ci.yml 在 feat push 的 PR CI/合入后 CI 立即生效;②③在云上 git pull 后生效(deploy.sh/main-merge.sh 均在云上 main 同步链内);④⑤纯本地工具文字。**②的登记表与 deploy.sh 同 commit,无多副本撕裂。**

## 六、全量测试(L52)

- 初版首跑:`2 failed, 6879 passed, 7 skipped, 1 warning, 176 subtests passed in 987.20s`——2 failed = hc21 旧窗口断言面(见 §三.2),同步后该文件单独 10/10 绿;初版复跑 `6881 passed, 7 skipped, 176 subtests passed in 971.14s`(6879+2failed=6881,计数对账一致,原样末行记录)。
- **A1 返工后最终交付口径(改 a/b/c + 测试新增后全量重跑)**:

```
6886 passed, 7 skipped, 176 subtests passed in 987.23s (0:16:27)
```

(6881 + 5 新增用例[test_a4/a5/a6 + test_277 case6/c7]=6886,计数对账一致;0 failed。)

## 七、commit

- 初版:`fix(#400): ...`(f89f55ab4,被 reviewer 判 FAIL 退回返工,四项合格保留)。
- A1 返工:`fix(#400): A1 返工 校验3 CI 空转根因根治(a 校验器不可校验即FAIL+b 前置terser硬检查+c 版本钉)+ 四处错误表述修正 + O1 措辞`(见 git log,本报告随代码同分支提交)。
