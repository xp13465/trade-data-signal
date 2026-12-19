# CI 红诊断报告:commit 054d0818a ⑧ 算法核心 pytest 红(本机绿 CI 红)

> 残留后台任务声明:本机有一个挂起的后台 ssh 会话(ID bwjd013d4,云上全量 pytest 的 nohup 持有者,云上进程 PID 3443311)。云上全量 pytest 自然跑完后该 ssh 会话自动退出;云上进程为只读测试,不碰生产。无需 TaskStop(等它自然结束即可;若需立即回收可 kill 本机 ssh 进程)。

## 一句话结论

**根因 = #400(commit f89f55ab4「gap-fix 治本三件」)新增的 `scripts/tests/test_400_gapfix_rootfix_20261219.py` 的 `_mk_conflict_repo` 沙箱假设 `git init` 默认初始分支名是 `main`;在 git 未配置 `init.defaultBranch` 的环境(GitHub runner Ubuntu / 生产云上 Ubuntu git 2.34.1)默认分支是 `master`,沙箱里 `git checkout -q main` 静默失败(该行无 returncode 断言),后续提交全部落在 feat 分支,`git merge feat` 变 no-op(rc=0 "Already up to date"),`assert r.returncode != 0, "沙箱应产生冲突"` 红掉 c3/c4 两个用例。mac 不红的原因:Apple Command Line Tools 的系统级 gitconfig(`/Library/Developer/CommandLineTools/usr/share/git-core/gitconfig`)强制 `init.defaultbranch=main`,沙箱与真仓一样初始分支叫 main,全链成立。**

- 与 #397(时区归一)/#401/#402 改动无关;与 #400 对 ci.yml 的改动(③b 转正)无关——失败的是⑧步的 pytest 用例本身。
- 与 TZ=UTC、venv 依赖面(pandas 3.0.5/stub)、文件名大小写**均无关**(本机三路复现全绿,见 §3)。

## CI 侧事实(匿名 GitHub API,日志原文 403 拿不到)

- run 50485458587(054d0818a, 2026-12-19T12:08Z):quality-gate-static **failure**,FAILED STEP 14 = 「⑧ 算法核心 pytest(P0-1, FAIL 阻断)」;quality-gate-data = success。
- run 50485458556(Operations monitoring, 同 SHA):local-only job **failure** 于 step 18「完整脚本与运维组合回归」(= `pytest -q scripts/tests/ ops/monitoring/tests/` 全量);**step 7**(`pytest -q ops/monitoring/tests scripts/tests/test_ops_monitor.py scripts/tests/test_ops_monitor_registry.py` 小集)= **success**。
- 两个失败步骤的交集 = scripts/tests/ 全量且不含 test_ops_monitor*.py ⇒ 失败面与「新增 test_400 文件在 scripts/tests/」吻合。
- 旁证:base 8c9ed0d79(2026-12-19T01:11Z)CI Quality Gate **success**(test_400 尚不存在);Deploy CF/Pages 红 = 各自 ci-gate job「等待同 SHA 的 CI 质量门禁」连带红,非独立失败。

## 本机排除过程(三路全绿)

| 轮次 | 环境 | 结果 |
|---|---|---|
| run1 | mac worktree(/tmp/ci-repro-054d0818a)+ TZ=UTC + 本机 venv(真 requests/akshare/pandas 3.0.3) | 6935 passed / 7 skipped / 0 failed |
| run2 | 同 worktree + TZ=UTC + 隔离 venv 仅装 CI 六件(pytest 9.2.0 / pyyaml 6.0.5 / certifi / numpy 2.4.6 / **pandas 3.0.5** / pyarrow 25.0.1,采集库走 conftest stub) | 6934 passed / 8 skipped / 0 failed |
| 大小写 | git ls-files 真实大小写 vs 全部 import 语句比对 | 3 处均为常量名误报,无真实大小写错配 |

三路全绿 ⇒ 差异不在「时区/依赖/大小写」,剩余唯一大头 = **OS 与系统级工具链差异**。

## 云上 Linux 复现(决定性证据)

云上 ubuntu@122.51.111.173(git 2.34.1,未配 init.defaultBranch)全新副本 /tmp/ci-repro-cloud(clone --shared 自生产仓,只读生产对象库,checkout 054d0818a)+ python3.11 venv 装 CI 同款六件 + TZ=UTC:

缩小集(五支新测试 + 两个 Linux-only 老测试):
```
FAILED scripts/tests/test_400_gapfix_rootfix_20261219.py::test_c3_rerun_after_resolved_commit_merge_is_noop
FAILED scripts/tests/test_400_gapfix_rootfix_20261219.py::test_c4_rerun_before_commit_is_rejected_not_silent
2 failed, 93 passed in 5.38s
```

失败原文(与 CI 形态一致):
```
r = _git(repo, "merge", "feat", "--no-edit", "-m", "merge(feat): test")
>       assert r.returncode != 0, "沙箱应产生冲突"
E       AssertionError: 沙箱应产生冲突
E       assert 0 != 0
E        +  where 0 = CompletedProcess(args=['git','-C','/tmp/pytest-of-ubuntu/pytest-1/test_c4_rerun_before_commit_is0/repo-unresolved','merge','feat','--no-edit','-m','merge(feat): test'], returncode=0, stdout='Already up to date.\n', ...).returncode
scripts/tests/test_400_gapfix_rootfix_20261219.py:259: AssertionError
```

云上全量(scripts/tests/ 全量,TZ=UTC,CI 依赖面)结果见文末「全量对齐」节。

## 机理逐行(云上手工最小复现,/tmp/mech-probe)

```bash
git init -q .                      # 初始分支 = refs/heads/master(非 main!)
# ... base 提交, checkout -b feat, feat 提交 ...
git checkout -q main; echo $?       # → checkout-rc=1
#   error: pathspec 'main' did not match any file(s) known to git
git branch --show-current           # → feat(工作区仍停在 feat)
# ... a.txt 改 "main", commit -am "main change"(实际提交到 feat)...
git merge feat --no-edit -m "..."   # → Already up to date. / merge-rc=0
#   (HEAD 就在 feat 上且刚提交 ⇒ feat 是 HEAD 祖先 ⇒ no-op)
```

mac 对照(为什么绿):
```
$ git config --list --show-origin | grep -i defaultbranch
file:/Library/Developer/CommandLineTools/usr/share/git-core/gitconfig  init.defaultbranch=main
$ cd /tmp && git init -q probe && git -C probe symbolic-ref HEAD
refs/heads/main
```
⇒ Apple CLT 在系统级把 init 默认分支改成了 main,mac 上沙箱 `checkout main` 成功、merge 真冲突 rc!=0,c1~c4 全绿。GitHub runner 的 Ubuntu git 无任何系统级 init.defaultBranch 配置 ⇒ master ⇒ 红。

## 责任归属

- 引入者:**#400,commit f89f55ab4**(`fix(#400): gap-fix 治本三件 + #398 polish 两件`),`git log -S "_mk_conflict_repo"` 实证;37ff760bc(#400 A1 返工)只是后续改动该文件。
- 缺陷代码:`scripts/tests/test_400_gapfix_rootfix_20261219.py` 的 `_mk_conflict_repo`(约 :236-261),`_git(repo, "checkout", "-q", "main")` 一行**无 returncode 断言**——这正是它能在非 main 默认分支环境静默串味的原因(与 #400 自己修的「不可校验即 FAIL」原则相悖的同类形态:沙箱前置假设未校验)。
- CI 形态分类:memory `ci-red-repro-method` 三路(时区/大小写/venv 依赖)之外的第 4 路——**系统级 git 配置差异**(mac Apple git vs CI Ubuntu git),属「环境工具链默认值」类。

## 修复方向(只诊断不改码;供实施参考)

任一即可,推荐 ①+② 组合:
1. 沙箱显式钉初始分支:`git init -q -b main`(git ≥2.28,CI ubuntu git 2.4x / mac 2.39 均支持);若要兼容更老 git 用 `git init -q && git symbolic-ref HEAD refs/heads/main`。
2. 给 `_git(repo, "checkout", "-q", "main")` 加 `assert .returncode == 0`(沙箱前置假设响亮失败,不静默串味——与 #400 A1「不可校验即 FAIL」同精神)。
3. 同类排查:全仓 grep 测试沙箱里的 `git init`/`checkout main` 组合,确认没有第二处同模式(本文件内 c3/c4 是同一构造器的两个调用方,修一处即全好)。

## 全量对齐

(待云上全量跑完补充:预期恰好 2 failed = CI ⑧ 红的完整失败面)

---

## 全量对齐与 base 对照(云上 Ubuntu 复现,最终定论)

云上(ubuntu git 2.34.1,未配 init.defaultBranch,TZ=UTC,CI 同款六件依赖)全量 `pytest -q scripts/tests/`:

```
49 failed, 6903 passed, 11 skipped, 155 subtests passed in 1225.96s
```

**判别(关键)**:同批失败文件在 base 8c9ed0d79(云上全新副本同环境)重跑对照:

| 版本 | 同批六文件失败数 | 差异 |
|---|---|---|
| base 8c9ed0d79 | 47 | — |
| 054d0818a | 49 | **净增 = test_400 c3/c4 恰好 2 个** |

聚合比对(剥 SUBFAILED 随机参数后 sort -u):base=29 用例级、集成=30,净增 1 = `test_standby_manifest_sigv4_20261115.py::test_upload_r2_cli_default_off_is_noop`;消失 0。而该 standby 用例**单独跑两版各 3 轮全绿** ⇒ 云上全量竞争下偶发 flaky(base 全量也偶发红过一次),非 #397 确定性回归。

- 47 个云上固有失败(umask/mode 类为代表,如「恢复 umask 后新文件应 0644,得 0o664」——云上 ubuntu 用户 umask=0002 所致)在 base 上同样红 ⇒ 与四支 diff 无关;**base CI(8c9ed0d79,12-19T01:11Z)success ⇒ 这 47 个在 CI 上不红**(CI umask/环境标准)。
- 集成版净增失败 = 恰好 test_400 的 c3/c4,机理(git init 默认分支)与 CI runner 环境(Ubuntu git 无 init.defaultBranch)完全吻合 ⇒ **CI ⑧ 红的失败面 = c3/c4 两个用例**。
- 诚实标注:CI 日志原文 403 拿不到,CI 的具体失败清单无法直接核对;本结论基于「base CI 绿 + 云上净增=2 + 逐行机理复现(沙箱 git checkout main rc=1 → commit 落 feat → merge Already up to date rc=0)」三链自洽。

### 副产品发现(供主控参考)

云上生产主机**不能直接当 CI 模拟环境跑全量 pytest**:ubuntu 用户 umask=0002 等环境差异造成 47 个固有红(文件 mode 断言类:0660/0644/0664、r2_pending_inspect 的权限相关断言等)。后续 CI-sim 复现优先「云上 + 显式 umask 022 + 只看净增失败(base 对照)」或缩短集(与 memory ci-sim-reverify-dispatch-discipline 相关)。

## 已试组合清单(复现路径全记录)

| # | 环境 | 命令要点 | 结果 |
|---|---|---|---|
| 1 | mac + TZ=UTC + 本机 venv(真库) | /tmp worktree, python -m pytest -q scripts/tests/ | 6935P/0F |
| 2 | mac + TZ=UTC + 隔离 venv(CI 六件,pandas 3.0.5) | 同上 | 6934P/8S/0F |
| 3 | mac + git index 大小写 vs import 比对 | git ls-files + 正则全扫 | 0 真实错配 |
| 4 | 云上 Linux + TZ=UTC + CI 六件(python3.11)缩小集 | 七文件(五新+两 Linux-only) | 2F(c3/c4)|
| 5 | 云上 Linux 同环境全量 | pytest -q scripts/tests/ | 49F(=2 净增+47 固有)|
| 6 | 云上 Linux base 8c9ed0d79 同批六文件对照 | 同 5 的失败文件集 | 47F(固有剥离)|
| 7 | 云上 Linux 手工最小机理 | git init→checkout main(→rc=1)→…→merge | Already up to date, rc=0 |

## 环境清理

云上 /tmp/ci-repro-*(副本×2/venv/日志/探针)与本机 worktree/venv/日志均已删除;生产仓全程只读(clone --shared),未动任何生产文件/分支/DB。云上测试进程与本机挂起 ssh 会话均已确认退出/杀掉。

## 附:本轮 SendMessage 不可用说明

role-tester 无 SendMessage 工具(已知限制),结论以本报告 + 会话最终输出回传主控;报告落档 /tmp/ci-red-diag-20261219.md(注意 /tmp 非持久,主控如需留存请自行拷入 docs/ops/)。
