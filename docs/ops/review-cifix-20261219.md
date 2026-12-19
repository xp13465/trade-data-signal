# 复审报告:8f1f50750(feat/ci-fix-test400-initbranch-20261219,test_400 CI 红修复)— 2026-12-19

> 残留后台任务:无(全部命令 timeout ≤90s 逐条完成,零后台化,无 TaskStop 需求)。
> 本 agent 无 SendMessage 工具,结论以本报告 + 会话最终输出回传主控。

## 结论:PASS(无阻断项)

审查范围(窄):单 commit 8f1f50750,其余不审。
分支事实:origin/main(054d0818a)+ 恰好 1 commit(git log origin/main..origin/feat = 仅 8f1f50750;origin/feat tip == 8f1f50750b9b794ab46e42d833a1cae4d6899619)。
方法说明:主仓工作区当前在 main(054d0818a,旧版测试文件,status clean),本次复审全部用 git 对象提取副本(/tmp/cifix-review/test_new.py、test_old.py),不依赖工作区内容,免疫分支/符号链接漂移。

## 1. diff 无夹带:PASS
git show 8f1f50750:仅 scripts/tests/test_400_gapfix_rootfix_20261219.py 两个 hunk——
① :247 assert _git(repo, "init", "-q", "-b", "main").returncode == 0(原裸 init -q,附根因注释);
② :257-258 r = _git(repo, "checkout", "-q", "main") + assert r.returncode == 0, f"沙箱应能切回 main(初始分支未钉住? stderr={r.stderr!r})"(原裸调用无断言)。
与实施报告(/tmp/cifix-impl-20261219.md)描述逐字一致,commit message 与 diff 互相印证。

## 2. 判别力独立复验:PASS
CI 模拟环境:GIT_CONFIG_GLOBAL=/tmp/cifix-review/gitconfig-master(内容 [init] defaultBranch = master),python 用仓 .venv,跑 git 对象提取副本。
尺子先验(§10.0,先证尺子再出数):
- ci-sim 下裸 git init → refs/heads/master(模拟确实生效,压过 mac 系统级配置);
- 同仓库 git checkout -q main → rc=1,error: pathspec 'main' did not match any file(s) known to git(旧失败机理复现);
- ci-sim 下 git init -q -b main → refs/heads/main(修复机制,-b 压过配置);
- 不设变量(mac 默认)裸 init → refs/heads/main;git config --show-origin 实证 mac 侧来源=/Library/Developer/CommandLineTools/usr/share/git-core/gitconfig 的系统级 init.defaultbranch=main(mac 假绿根因)。
双跑结果:
- 修复版 c3/c4 @ci-sim:2 passed, 16 deselected in 0.30s(独立复验绿);
- 旧版 c3/c4 @ci-sim:2 failed(test_old.py:259 assert 沙箱应产生冲突 / merge rc=0 Already up to date)——与诊断报告(/tmp/ci-red-diag-20261219.md)云上复现的 CI 失败形态逐字同款,判别力成立、修复必要且非"放水式"绿。
assert 响亮性(读码):init 失败 → :247 断言红;checkout 失败 → :258 断言红且消息带 stderr 原文。环境假设破裂一律响亮失败,不再静默串味。

## 3. 同类排查抽核:PASS(与实施方"仅一处"结论一致)
我的独立四路 grep(字符串式 "git init" 全仓代码文件 / 列表式 '"init"' 限 scripts/tests + ops/monitoring/tests + scripts/*.py + scripts/lib/*.py / checkout·main|master / symbolic-ref·refs/heads):
- 字符串式唯一命中 app/collector/index_backfill.py:1230,是注释文字非沙箱。
- 列表式 9 处:test_400(唯一依赖"init 默认分支=main"处,即本次修复对象);hc21 :116 已显式 -b main(:123 init --bare 远端只按显式 refspec push/rev-parse,不读远端 HEAD,逐行核实 :125/:130/:136/:137/:146/:154/:188);249 :118 已 -b main(:116 bare 同理);277:80 / 281:58 / build_worktree:43 / d1:451 为裸 init 但零分支名引用(仅 rev-parse HEAD 或自建名 fixture-linked,逐文件实证);_etf_spot_fallback.py:123 为字典值字符串假阳性。
- checkout main/master 命中:hc21:137(sandbox 已钉 -b main)、test_400 修复点自身、release_ci_gate:249(webhook 事件参数串,非 git 操作)。
- codex_handoff:27-28 为动态发现分支名(操作真实仓库),反向不依赖默认名,非本缺陷类。
⇒ 同模式缺陷面 = 仅 test_400 一处,修一处即全好。与实施报告清单无出入。

## 4. 边界:git init -b 在 CI 可用性:PASS(三层证据)
① yml:跑 test_400 的任务全在 ubuntu-latest(ci.yml quality-gate-static :104 + :216 pytest -q scripts/tests/;ops-monitoring-checks local-only :148 + :204 全量)。unit-compat=ubuntu-22.04 但只做 systemd-analyze verify(不跑 pytest);唯一 container: 在 fx-browser(node 浏览器测试,不跑 pytest)。
② repo 内铁证:绿基线 8c9ed0d79(2026-12-19T01:11Z,CI Quality Gate success,匿名 GitHub API 实拉)上同时存在 hc21(:116 init -b main,无 pytest skip 标记)与 249(:118 init -q -b main;:38 skipif 仅缺 bash/git/rsync 才跳,CI ubuntu 具备)且当天全绿 ⇒ 同 runner 同 job 的 git init -b 实证可用。
③ 版本下限:flag 需 git ≥2.28;云上 Ubuntu git 2.34.1(诊断实测同款失败环境)> 2.28;本机 2.39.3 探针直跑 -b 成功。CI 触发器为 push branches:[main],feat push 不触发 CI 属本仓正常流程(合并后 main-merge 自动查 CI 闭环)。

## 边界独立对账(§10.8)
我独立推的边界:环境轴(默认分支 main/master/未配三态)、git 版本轴(<2.28 时 :247 断言响亮红,不会静默假绿)、bare 远端 HEAD 无关性、容器钉旧 git(查无)、locale、tmp_path 沙箱隔离、CI 证据链。与实施方七轴表对账:差集为空,无补测项;实施方多出的时序/并发两轴判定合理(沙箱无时间输入、无共享状态)。

## 滤掉的低分项(<80,2 条,附记)
- _git 的 config/add/commit 调用无 returncode 断言:pre-existing 风格,非本 diff 引入,c3/c4 下游断言兜底,仅提示不立 finding。
- "全量 pytest 6935 passed" 为实施方报告数字,本次未重跑(约 17 分钟,超出快审预算);改动面为纯测试文件单构造器,不影响本结论。

## 残留事项(非阻断)
1. 新写法在真 Linux 的首次执行 = 合并后 CI run;建议主控把 merge 后 quality-gate-static 转绿当作本修复的第二个数据点(§9.7 上线后回核),main-merge.sh push 后自动查 CI 即闭环。
2. 054d0818a 四工作流红为待修状态本身;合并后 quality-gate-static 应转绿(quality-gate-data 已 success;deploy 两件红系 ci-gate 依赖连带,诊断报告已证)。
3. 主仓工作区当前停在 main(054d0818a)且 clean,无残留脏改动;本次复审零写入主仓。

## 尺子验证行(§10.0)
GIT_CONFIG_GLOBAL ci-sim(先证翻转默认分支再跑用例)/git 对象提取副本(非工作区)/机制四态探针(真实 git 行为)/旧版红对照(判别力)——探针先验全过。副本与探针留在 /tmp/cifix-review/(/tmp 非持久,主控如需留存自行拷入 docs/ops/)。
