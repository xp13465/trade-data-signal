# P1-1 情绪速递邮件断发修复 审查报告(reviewer 独立审查)

- 对象:feat/summary-email-import-fix-20261220 @ 1fa41ce8d(base=449af90e9)
- 审查人:reviewer(worktree agent-aba9cedafd1e3b61a,独立 fresh context)
- 日期:2026-12-20
- 结论:**FAIL(阻断 2 项,均在测试文件;生产代码修复本体通过)**

## 一、修复本体审查(通过)

### 1. 语义不变(审查重点1)——三形态全部实测
- 匹配→返回条目:实测造 fx_contract=active_score_version()(=fx-excluded-v1)条目,dry-run 渲染出邮件正文「恐贪50.0」
- 不匹配→暂停:__probe__ 条目实测输出「摘要含未验证FX,须先重算,暂停当前摘要通知:20261111」——与修前既有文案一字不差(scripts/daily_summary_email.py:151 既有分支未动)
- 校验不可用→暂停(新增兜底):变异A实测输出「FX 契约校验不可用(No module named 'app'),暂停当前摘要通知:20261111」+return None
- 语义链:匹配返回/不匹配暂停/不可用暂停,与既有分支同语义,判定语义零变化 ✓

### 2. 回归面(审查重点2)
- 三条调用路径核清:
  - main:update_all.sh:447 `"$PY" "$REPO/scripts/daily_summary_email.py" --mode main` 直跑;云上 trade-update-all.service 有 Environment=REPO=/home/ubuntu/code/trade-data + WorkingDirectory 同路径;修复注入后 import app 从数据树 app(symlink→git 树 app)解析,active_score_version 实测在位(grep 计1)
  - supplement:trade-daily-summary-supplement.service ExecStart 同脚本 --mode supplement 直跑;_run_supplement(:1677)不调 load_summary_item,其交易日闸门 _is_trading_day 函数体内自带注入(本地:1487/云上旧版:1473);模块级注入幂等(not in 守卫)——不受影响
  - 手动/测试:dry-run 全链实测
- 本机 symlink 场景:trade-data/app、trade-data/scripts、config、docs、web 均 symlink→trade 同名目录(ls -la 实测);插入 trade-data 进 sys.path 与插入 trade 读同一份代码;trade-data 根与云上数据树根均无散装 .py(无模块遮蔽;云上数据树根实测 NO_ROOT_PY)
- 相关既有用例回归:test_alert_email_gate_hardening_20261027 + test_alert_denoise_batch1_20261027 + test_codex_alert_all_groups_20261106 + test_fx_contract_20261111 + test_legacy_operation_mode_followup_20261111 + test_legacy_operation_producers_20261111 + test_ops_quiet_producers_20261111 + 新文件 = 234 passed

### 3. 同类面(审查重点4)
- 44 文件全集独立复算:grep -lE "from app\.|^import app$|^from app import" scripts/*.py = 44(与报告一致);排除报告处置清单后差集为空(无漏网文件)
- 抽核 5 个全过:collect_fof_nav.py:87 顶层 import 无注入,调用形态实据 run_fof_nav_collect.sh:29 `run_to 480 "$PY" -m scripts.collect_fof_nav --phase recent`(python -m,cwd=仓库根使 scripts.* 与 app.* 同源解析,不触发)✓;gen_rss.py:23-25 注入在位 ✓;check_signals.py:43-45 注入在位 ✓;standby_sync.py:910-914 函数内 import 前就地注入 ✓;signal_kelly_snapshot.py:438-442 同 ✓
- 小笔误:run_fof_nav_backfill.sh 调用行报告写:30 实为:31,结论不受影响

### 4. 云上证据(审查重点6+本体)
- 修前崩溃实锤:update_all_20261218_1750.log:1880-1895 逐字 traceback(:1722→1718→:378 ops_legacy_events→1622→137 from app.fx_contract→ModuleNotFoundError: No module named 'app')+「⚠ daily_summary_email 失败(不阻塞主流程) rc=1」——与报告/测试声称完全一致
- supplement 复核(独立验证非采信):daily_summary_supplement_launchd.err 12-14/15/16/17/18 每交易日 20:25 均有「✓ 飞书报告群已发送:[补充速递·T日]」+notify「Feishu 已发送至 oc_edd9...」;12-19/20 周末「非交易日,跳过」正常——「supplement 一直正常发、只有 main 断」结论成立
- 云上布局:数据树 /home/ubuntu/code/trade-data(非 git 仓,fatal: not a git repository 实测)+ git 树 trade-data-signal 双树;数据树 app/scripts symlink→git 树;cd trade-data/scripts 跑 data_root()=trade-data(实测)——修复在 env 注入/布局派生两形态下均可达

### 5. 测试纪律(审查重点5)
- 计数原样末行:报告 §7 与 commit message 双处一致(6940 passed, 7 skipped, 1 warning, 176 subtests passed;commit 另附「0 failed」说明,非改写)
- today/now:无依赖(PROBE_DATE=20261111 显式;_run_main 的 datetime.now() 仅发送成功分支,dry-run 不走;tracked_operation 的 live 判定因 --dry-run 排除,无台账副作用)→ 隔天绿 ✓
- CI(Ubuntu 单仓):git ls-files static-site/data = 0(测试造文件必 created=True);CI 派生 REPO=仓根(无兄弟 trade-data)→ 读到 __probe__ 文件 → 断言过 → CI 绿成立
- 但见阻断 B1:主 checkout 双仓布局确定性红

## 二、阻断项(FAIL 依据)

### B1:新增测试在主 checkout(双仓布局)确定性红
- 证据链(全部实测):
  1. 主树派生:python3 于 /Users/linhuichen/code/trade 实测 data_root() = /Users/linhuichen/code/trade-data(pick_repo 候选 B:兄弟 trade-data 存在)
  2. /Users/linhuichen/code/trade-data/static-site/data/summary_history.json 不存在(ls: No such file)
  3. 测试造文件在 ROOT(=trade)/static-site/data/,subprocess 读 SUMMARY_SRC=REPO(=trade-data)/static-site/data/——两树不同
  4. 形态复现(worktree 直跑等价形态,REPO 根无 summary):输出「summary_history.json 不存在:…」+「无 summary_history 数据…跳过」,无「暂停当前摘要通知」→ test_cloud_shape 断言 `assert "暂停当前摘要通知" in combined`(测试:57)必失败
- 影响:合入 main 后主 checkout 跑 `pytest -q scripts/tests/`(L52 全量自验标准动作)= 确定性 1 failed;属「部分标准环境确定性红」(L51/L56 家族),且会诱发把真红误判 flaky/删计数的 L56 违规场景
- CI 单仓绿、worktree 绿(实施树)——实施 agent 未踩到此形态,情有可原但事实成立
- 返修方向:断言放宽(rc=0+无 ModuleNotFoundError 留给 subprocess 用例;「暂停」语义断言留给进程内用例——它们 monkeypatch SUMMARY_SRC 与布局无关);或 created+派生根==ROOT 才断言暂停子句

### B2:注入守卫零判别力(变异测试不达标,审查重点1明文要求)
- 变异A(删模块级注入两行)后实测 5 用例全绿(5 passed in 4.30s;单跑 test_cloud_shape 0.09s 过)——删修复核心防线测试不红
- 三重掩蔽源(各有独立实测):
  1. test_cloud_shape 断言「暂停当前摘要通知」被兜底文案掩蔽:删注入后 import 崩 → 兜底 except 吞成 warning「FX 契约校验不可用(No module named 'app'),暂停当前摘要通知」——文案含同一子串、不含「ModuleNotFoundError」类名、rc=0,三条断言全过(shell 直跑实测)
  2. test_repo_injected_into_syspath 行为断言 `str(dse.REPO) in sys.path` 被 conftest.py:51-52 掩蔽(conftest 已把仓库根插进 pytest 进程 sys.path,断言与 dse 注入无关)
  3. 其形状断言 `"sys.path.insert(0, str(REPO))" in src` 被 _is_trading_day 函数体内同款字面量掩蔽(本地:1487/云上:1473,grep 两处)
- 对照:变异B(删兜底)实测 2 红(test_import_failure_fallback+形状守卫兜底文案断言)——兜底守卫有判别力,注入守卫没有
- 影响:实施报告 §3 明确声称「⑤ 形状守卫…防重构静默删注入」,实测防不住=交付声明与实际不符;未来若重构删注入,测试全绿,main 模式静默断发(兜底吞崩且 rc=0 无事件痕迹)——复刻本次「断发 14 天无人知」
- 返修方向:形状断言锚定模块级位置(SUMMARY_SRC 行之前出现,或 AST 检查);行为断言改干净 subprocess 探针(不经 conftest 的独立进程 import 后检 sys.path)

## 三、观察项(不阻断)

### O1:修复前告警黑洞(pre-existing,按 §23.7⑤ 上报主控)
- 云上 alert_state.json 键 producer_daily_summary|operation:first_seen=2026-12-01 18:26:04,status=active,requires_action=true,但 first_alerted/last_alerted/suppress_count 全 None——12-01 起 14 个交易日每天崩溃,事件在案但从未送达任何告警(不是 dedup 抑制,是从未发)。这是「断发 14 天无人察觉」的真正根因之一,非本次 diff 引入;是否修告警链归主控/用户拍板
### O2:兜底的可发现性倒退(设计选择,建议观察)
- 修复前 import 失败=rc=1+update_all「⚠」+alert_state active 事件;修复后若兜底触发=rc=0+「✓ 已处理」+零痕迹——比修复前更静默。实施方理由(与既有不匹配分支同语义、绝不放行未验证 FX)成立,正常路径已修复不再触发;但 except Exception 很宽(active_score_version 内部任何异常也吞),长期异常=永久静默断发。建议主控考虑「连续 N 天未发」看门狗;至少把 12-21 17:50 观察锚点回核(报告 §8.2)落实后再收口
### O3:报告措辞「云上单仓」不准确
- 云上实为双树(数据树 trade-data 非 git+git 树 trade-data-signal);修复不受影响(数据树 app/scripts 均 symlink→git 树,实测),但同类面排查若按「单仓」假设推演有漏形态的理论风险(本次已实际核过,无实害)
### O4:同类面锚点行号未全量复验(抽 5 过);backfill 调用行号 :30 实为 :31 小笔误

## 四、边界独立复核对账(§10.8)

| 维度 | 实施方 | reviewer 独立推 | 处置 |
|---|---|---|---|
| 输入域/状态组合/回退路径 | 测 | 一致 | — |
| 时序/极端值/并发重入 | 不测(理由成立) | 一致 | — |
| 测试环境可移植性(双仓布局) | 未列 | 有 | → B1 阻断 |
| 注入守卫判别力(变异) | 声称有 | 实测无 | → B2 阻断 |
| sys.path 模块遮蔽 | 未列 | 有(实测无遮蔽) | 显式声明已测,无风险 |
| 兜底可发现性 | 未列 | 有 | → O2 观察 |
| 告警链黑洞 | 未列 | 有 | → O1 pre-existing 上报 |

差集非空已全部给出处置,无静默吞项。

## 五、尺子验证行(§10.0)
- 变异A/B:worktree 内改源文件跑 pytest 后 git checkout -- 恢复(git status 清洁验证);变异B红证明测试 harness 通道有效(变异A的绿非 harness 坏,是断言被三重掩蔽,各有独立证据)
- subprocess 形态:shell 直跑与测试内 subprocess 双路径输出一致
- 云上取证全只读(grep/ls/python3 -c 读 json),sqlite 未触,curl 未用
- 无人工构造样本进断言(生产侧样本=云上日志/alert_state/err 原文;本地 __probe__ 条目仅为测试夹具,断言的是行为非数据)
