# 机检闸门保险登记表(闸门 → 生命周期,单一事实源)

- 建立:2026-10-18(评鉴 P5 / 设计报告 §B4;批3 落地)。
- **本表是什么**:体系里每个「自动拦闸门」(CI step / merge 前置步 / hook / 检查脚本)一行,写清
  它防什么、什么情况下**不再保护**、什么正常操作会被**误伤**、坏了**谁接手**、怎么自检。
- **与教训台账的分工(不许混成一套)**:教训台账(CLAUDE.md §18 + 归档锚点块)的
  `机检=是(闸门:X)` 字段表达的是**某条教训的现状**(83 行,历史冻结,不追改);
  本表表达的是**闸门的生命周期**(随闸门演进)。两者**只靠一个键连接:闸门名**——
  「教训 → 闸门名」只写在台账,「闸门 → 生命周期」只写在本表,由 `scripts/check_gate_registry.py`
  ③ 双向对账兜底(§22 同一事实多处副本必须机检)。
- **机检**:`python3 scripts/check_gate_registry.py`(rc=0 PASS);接线
  `scripts/tests/test_gate_registry_pytest.py`(进 CI ⑧ pytest)。
- 说明(说人话):「失效条件」= 这条保护在什么世界变化后就不成立了(例:挂具类条款补的是平台缺陷,
  平台修好即失值);「误伤条件」= 什么正常操作会被它拦下(拦错了也是成本);「谁接手」= 它坏了/跳过了,
  下一步谁补。

## 一、在运闸门

| 闸门名 | 挂点 | 防什么 | 失效条件 | 误伤条件 | 失效时谁接手 + 动作 | 自检方式 |
|---|---|---|---|---|---|---|
| scripts/agent_dispatch_cron_reminder.py 机检派单 prompt 含进度文件路径 | scripts/agent_dispatch_cron_reminder.py(PostToolUse(Agent) hook,脚本 docstring 记机检三项) | L01(裸派三件套)+ L21(派单无进度文件) | 挂具类:补偿 Agent 平台缺陷(通知不可达 / 参数不转发),平台修好即失值 ⇒ 6 个月复审(§5.3.1) | prompt 用了别的进度文件写法(非 /tmp/agent-progress-)会漏判;只在"该补的没补"时发声(exit 2),不阻断派单 | 主控(派单方):看到 exit 2 当场补三件套;脚本改名必须同步台账 L21 行与本表 | 无自动自测(诚实登记,防被当遗漏);脚本内置两条参数级判定,改判定逻辑须重跑真实派单参数样例 |
| CI 全量 pytest + scripts/tests/ 源码形状守卫 | `.github/workflows/ci.yml` step 名 `⑧ 算法核心 pytest(P0-1, FAIL 阻断)`;守卫本体 scripts/tests/ | L52(改 scripts/ 源码后未跑全量 pytest ⇒ 形状守卫次日在 main 上红) | 只要 pytest 套件与源码形状守卫还在就有效;守卫改写成不读源码字面量时保护面收窄 | 新增测试若依赖本机独有环境(命令/路径)会让本机绿、CI 红(§5.8 上线关已写死"CI 必须真绿") | 主控/implementer:CI 红即修(形状守卫与源同批改);本机绿 ≠ CI 绿 | 无独立自测;变异 = 改坏一条形状守卫断言看是否真红(role-tester skill §5.3.1 判别力关) |
| scripts/gen_governance_size_report.py --check | `.github/workflows/ci.yml` step 名 `⑪ 治理体量月报对账(P3, 账不平才 FAIL)`;数据源 docs/ops/governance-budget-history.json | P3 体量棘轮(无锚点:评鉴项,非教训) | 月报 JSON 还在、rev 仍可由 git 解析即有效;若 git 历史被重写(rev 不可达)则对账锚失效 | 只在"账不平"(schema 错 / 记录字节 ≠ git 实测)时 FAIL;字节超阈值与季净增超 3 只 WARN,不阻断(防误伤) | 主控:账不平 ⇒ 先查是 JSON 写错还是历史被改;月报每月按 §5.3.1 补一行 | --selftest(负对照 + rev/字节变异必须 FAIL)+ scripts/tests/test_governance_size_report_pytest.py |
| scripts/check_gate_registry.py | scripts/check_gate_registry.py;本表 docs/ops/machine-check-registry.md;接线 scripts/tests/test_gate_registry_pytest.py | P5 保险面(无锚点:本表自身的登记与覆盖) | 本表与 check_*.py 扫描面存在即有效;扫描规则改成不认 check_*.py 命名时保护面收窄 | 只判格式与覆盖,不判内容对错(失效/误伤栏写错也 PASS,由 reviewer 抽样核对) | 主控:新增守卫没登记 ⇒ 本表补行;删闸门 ⇒ 台账侧"机检=是"会立刻报无对应行 | --selftest(删闸门行 / 删存量豁免行必须 FAIL)+ 纳入 CI ⑧ pytest |
| scripts/check_ledger.py(A–G 七维) | `.github/workflows/ci.yml` step 名 `⑩ 错误台账对账(评鉴 P1, FAIL 阻断)` | 台账漂移(无锚点:评鉴 P1;含 L44 类"口径/计数对不上"同族) | 归档锚点块结构或 CLAUDE.md §18 表结构被改写时解析器失效(现由"恒在自检"直接 FAIL 兜住) | 只判结构与计数,不判锚点内容真假;正文历史悬空引用只报 INFO(§6④ 历史不追改) | 主控/implementer:FAIL 即按输出行定位改声称或改归档;结构改写须同批改解析器 | --selftest(六向变异:计数/连续性/机检字段/归属等式/标题计数必须真响) |
| scripts/check_version_progress.py | `.github/workflows/ci.yml` step 名 `② 版本串倒退哨兵 + merge 净回退校验` | §23.11 git 冲突/覆盖绝不静默(无锚点);#281 同族竞态 | 前端版本串机制(asset 版本串)换代即失效 | 分支基点太旧时的净回退会真报(设计如此,须 rebase 后重来);校验期间 HEAD 持续变化时改为 FAIL(不重试到底),属预期拒绝而非误报 | 主控:按提示 rebase origin/main 后重跑;机制换代须重写判据 | `scripts/tests/test_281_version_progress_toctou_20261022.py`(正常/重试/持续变化/真倒退/真净回退 + M1/M2 变异钉住);旧「无独立自测」已由本测试补齐(2026-10-22) |
| scripts/check_version_consistency.py | `.github/workflows/ci.yml` step 名 `③a 部署版本一致性·校验1/2(§24⑤ 纯静态必跑, FAIL 阻断)` | §24 前端部署/缓存防撕裂(无锚点) | 前端单版部署链与 sw.js 缓存机制换代即失效 | 校验3(min 重建)依赖 npx terser 联网,故单独放 continue-on-error 步,不在此列 | 主控/implementer:index 引用与实际文件不一致即修 bump/BUILD | 无独立自测;变更须在 static-site 真目录上跑(不在干净副本上验) |
| scripts/check_fade_keys_alignment.py | `.github/workflows/ci.yml` step 名 `① AI降亏默认档键集跨端一致性机检` | §22 同一事实多处登记点必须一致(无锚点;v1.1.5 切 NEW14 漏邮件白名单即此病灶) | 键集机制(前后端 + 邮件链路)换代即失值 | 新增键只登记在一处时会真报(设计如此,须补全登记点) | 主控/implementer:按报告 docs/kelly/analysis/v115-new14-baseline-alignment-audit.md 的 18 处登记点清单补齐 | 无独立自测(诚实登记) |
| scripts/check_task_state.py | `.github/workflows/ci.yml` step 名 `⑤ 任务状态一致性对账(§23.12-1, CI 跳过僵尸 cron 维度)` | §23.12-1 任务状态单一事实源(无锚点) | 待办索引/状态列机制换代即失效 | CI 跳过僵尸 cron 维度(本机维度才查),故 CI 绿≠本机全绿 | 主控:状态列与实物不符即改 pending-index 编号 + 状态列 | 无独立自测(诚实登记) |
| scripts/check_data_gap_alerts.py --self-test | `.github/workflows/ci.yml` step 名 `⑨ 采集缺口/停更告警器 two-way 自测(--self-test, #250-P4)` | L49(假样本养绿:机制必须证明"真能响",不能只证"能跑")+ 采集停更(无锚点) | 采集缺口判据换代即失值(样本/阈值随之变) | 自测全在临时库里跑,不碰生产 DB/R2;判据放宽后"正常态零命中"可能掩盖真停更 | 主控/implementer:two-way 自测红即修判据;放宽判据须同步降噪原则(memory alert-denoise-keep-fault-discriminator) | 脚本自带 --self-test(正常态零命中 + 注入态必命中,两级断言) |
| scripts/main-merge.sh 7.9 步(L52 pre-merge 全量 pytest) | scripts/main-merge.sh:7.9(feat 改了 scripts/ 任何源码时;约 150s) | L52(同上;把红提前到 **push main 之前** → local main 上红, 护住远端 main;失败=local main 半完成态, 主控处置) | main-merge 不再是 push main 唯一入口时失效(那时须把本步挂到新的入口) | 解释器无 pytest 时会**阻断**(判为"未验证");MAIN_MERGE_SKIP_PYTEST=1 可显式跳过(醒目日志) | 主控:merge 被阻断即在本机跑全量 pytest 修好再 merge;跳过须在报告里留痕 | 无自动自测;逃生门分支由 --dry-run 检出串 + 代码路径审查核对(真实 merge 低频,不强造自测) |
| L51 运行日平移复验(CI step) | `.github/workflows/ci.yml` step 名 `⑫ L51 运行日平移复验(测试文件变更时; 首期只报不拦)`;豁免清单 scripts/tests/time-shift-allowlist.txt | L51(时敏用例写死日期 ⇒ 当天绿、次日红) | **首期 continue-on-error:只报不拦**;判别力确认后转阻断。faketime 在 runner 装不上即整步失效(日志可见) | 取时合法的用例(已冻结时间)不会红;allowlist 里的已核实假红被 --deselect 跳过 | 主控/implementer:观察期人工核首跑日志(设计报告 §B2 三项待实测);转阻断后按红修用例 | 无自动自测(本机 mac 有 SIP 限制,测不了 faketime);验收证据 = CI 首跑日志 |
| scripts/check_universe_alignment.py --deploy-mode | scripts/deploy.sh:383(FAIL 阻断部署 + 发 severe 告警;仅 deploy-mode 分支) | §23.6 入样宇宙规则(无锚点;对称校验) | 入样宇宙规则/board_etf_map 收录口径换代即失效 | 只在 deploy 链上跑,本机跑 pytest 不会碰它 ⇒ 改了宇宙规则只跑本机测试会漏(须走一次 deploy 或手跑) | 主控/implementer:部署被阻断即按输出改宇宙规则或登记点;改规则须同步 §23.6 五条 | 无独立自测;改判定须构造"收录规则与首页不一致"样本手跑 --deploy-mode |
| scripts/check_repo_paths_ratchet.py(#195 路径守卫棘轮) | `.github/workflows/ci.yml` step 名 `⑧ 算法核心 pytest(P0-1, FAIL 阻断)`(经 scripts/tests/test_repo_paths_ratchet_pytest.py 调用;本体**不挂** deploy 链/cron,见脚本 docstring §7.2 待拍板#2) | #195 全仓 shell 写死 mac 路径回潮(无锚点:批1 迁移守卫)+ L49 空转根治(恒在自检 + --selftest) | 迁移批次收口后 PENDING_BASELINE 清空仍有效;若 resolve_repo 机制换代(不再用 scripts/lib)则判据整体作废 | R1 只收紧不放松 ⇒ 新增含 mac 路径默认值的脚本会被真报(设计如此);R4 只认双引号形态,无引号写法暂不命中(已知盲区,仓内 0 实例) | 主控/implementer:按输出批次推进(迁移完的文件从 PENDING_BASELINE 删、加进 MIGRATED);机制换代须重写判据 | 脚本自带 --selftest(变异回 mac 路径必须 FAIL + 负对照 PASS)+ 恒在自检(正则自己失效直接 FAIL) |
| scripts/check_embedded_py_name_order.py(内嵌 Python 模块级顺序守卫) | `.github/workflows/ci.yml` step 名 `⑧ 算法核心 pytest(P0-1, FAIL 阻断)`(经 scripts/tests/test_embedded_python_name_order.py 自动挂载,不改 workflow) | 2026-10-26 事故:`.sh` 里 heredoc 内嵌 Python 把常量定义在模块尾部、模块级循环先使用 → 首次真漏跑必 NameError,被脚本末尾 exit 0 吞掉(26 天静默)。无锚点:新事故尚未入台账,是否立锚点由主控按 §18 决定 | heredoc 写法换代(改成独立 .py 文件或 `python -c` 单行)就扫不到,保护面收窄;此时「全仓零命中」会变成空转,须重写判据 | 新增非 Python heredoc、或内嵌 Python 含 `from x import *`/exec 未登记时会被真报(设计如此,必须登记原因);函数体/推导式内引用后定义名字是合法的,已自测不误报 | 主控/implementer:扫出非 0 或 pytest 红 ⇒ 按输出行号把常量/函数定义挪到引用点之前,或补登记允许名单;heredoc 写法换代须重写判据并更新本行 | scripts/tests/test_embedded_python_name_order.py(判别力:坏样本必须红、好样本必须绿、真实事故版把常量搬回尾部必须红;允许名单过期条目/未闭合 heredoc 也必报) |
| scripts/r2_lock_gradient_audit.py(R2 锁等待/工作预算 vs 外层墙) | `scripts/r2_lock_gradient_audit.py`;挂 `scripts/main-merge.sh` 7.8b(`--check-doc --quiet`,FAIL 阻断)+ 云上 `trade-cloud-unit-patrol.timer` 经 `scripts/cloud_unit_patrol.sh` 第二段(`--check-snapshot --units-dir /etc/systemd/system`,FAIL 只告警) | L55(「锁等待 < 内层工作预算 < 外层 `TimeoutStartSec`」梯度倒置;实例 overfit_monitor 内层 960 > 外层 360 漏网多天)+ §22(脚本/快照/云上三副本一致) | 挂具类:补偿「云上 unit 手动管理、git pull 不更新」+「module 常量表手抄」两个运维事实;改 IaC/把预算改成从配置单一来源生成后保护面收窄 ⇒ 6 个月复审(§5.3.1) | 按字面量扫源码(Python 调用方只在 `SITES` 表逐个登记, 新调用点漏登记靠覆盖性检查兜;变量形式域声明列「人工确认清单」);值取上界, 可能误报;云上段要求引用的 unit 必须存在(缺失即 FAIL, 不许静默当无界) | 主控:7.8b FAIL ⇒ 按输出修内层预算或外层 unit(四副本同步: .sh / doc §2 / 快照 / 云上真 unit + daemon-reload);云上 patrol 告警 ⇒ 同上, 复核后重跑 | `scripts/cloud_unit_patrol_selftest.sh` T8/T9(R2 段告警可达且 dump 模式零通知)+ `scripts/tests/test_r2_lock_gradient_audit_normalize_20261031.py`(正常/倒置/云上缺 unit 三态)+ 变异 = 临时把某行内层调到 > 外层看闸门是否真 FAIL |
| scripts/systemd_timeout_gradient_audit.py | `scripts/systemd_timeout_gradient_audit.py`;挂 `scripts/main-merge.sh` 7.8(`--dump <云上快照> --check-doc`)+ 云上 `trade-cloud-unit-patrol.timer`(`--units-dir /etc/systemd/system --snapshot <仓库快照> --check-snapshot`) | 超时梯度审计:L55(外层 `TimeoutStartSec` < 内层 `run_to` 串行合计 ⇒ systemd 先杀;doc / 快照 / 云上三副本漂移) | 挂具类:补偿「云上 unit 手动管理、git pull 不更新」这一运维事实,改 IaC(生成即同步云上)后保护面收窄 ⇒ 6 个月复审(§5.3.1) | 只认 shell 层 `run_to N` / `perl -e 'alarm' N`;Python 侧 subprocess timeout 不计入(那类 service 外层即唯一看门狗,无倒挂);值是上界(假定所有分支都走最耗时路),可能有误报式告警但阈值宽松 | 主控:main-merge 7.8 FAIL ⇒ 先 `--align-doc` 把 doc §2 改成权威值再重跑;云上 patrol 告警 ⇒ 手工改云上 unit + `daemon-reload` 后重跑 | 无独立自测;变异 = 把某 unit 的 `TimeoutStartSec` 调到小于内层合计,看审计是否真报倒挂 |
| scripts/check_unit_registry_drift.py(UNIT_REGISTRY vs 真实 unit 漂移) | `scripts/check_unit_registry_drift.py`;挂 `scripts/main-merge.sh` 7.8c(`--quiet`,FAIL 阻断)+ 可选云上巡检(后续,`--source dynamic` 跑真 systemctl) | 无锚点(#309/#310 收尾 A,非教训台账锚点):`gen_schedule_stats.UNIT_REGISTRY` 硬编码 43 个 unit,`schedule_monitor._coverage_text` 用 `len(stats)+3` ⇒ 缺行时仍显 43/43 假 OK;新增/改名 timer 漏进登记表 ⇒ 静默退出监控范围(#310: 24 timer 不在巡检同类)。2026-11-28 起登记侧 = UNIT_REGISTRY 47 ∪ `CLOUD_MANAGED_UNITS` 1 个 `@` 模板 service = 48 个 `.service`(漂移闸门对称差 48==48;该 5 unit 不参与 schedule_monitor 47 任务覆盖) | 项目类:补偿「UNIT_REGISTRY 手抄 + docs §2 手抄 + 云上 unit 手动管理」三副本事实;三处改成从单一配置源生成后保护面收窄 ⇒ 随项目复审(§5.3.1) | dev/CI 无 systemd ⇒ 回退静态 docs §2 集合(只拦「登记表 vs 文档」漂移),不拦「登记表 vs 运行时」漂移(需云上侧);真实集为空(docs 缺 + 无 systemd)⇒ rc=3 拒绝放行,不静默 PASS | 主控:7.8c FAIL ⇒ 按输出对齐 `gen_schedule_stats.UNIT_REGISTRY` 与 `docs/deploy/systemd-units-*.md`(+ 云上 systemctl);新增 timer 必须同批改三处 | `scripts/tests/test_309_unit_registry_drift_20261031.py`(V1 48/48 PASS(2026-11-28 起: UNIT_REGISTRY 47 ∪ CLOUD_MANAGED_UNITS 1 个 `@` 模板 service;原 43/43) / V2 多一个·少一个 FAIL / V3 空集 rc=3)+ 变异 = 临时往 registry 加一个假 unit 看闸门是否真 FAIL |
| scripts/main-merge.sh 自更新 sha 校验 + bump 残留守卫 | `scripts/main-merge.sh` merge 后比对自身 sha,变化则 `exec MAIN_MERGE_RESUME=1` 从断点续跑(resume 二次变化 exit 8);bump 后 `git add` 再断言 `git diff --name-only -- static-site` 为空,非空 exit 6 | L57(运行中被自身 merge 替换 ⇒ 余下步骤执行旧逻辑,旧 BUMP_PRODUCTS 漏提交三产物致 §22 版本串不一致上线) | 挂具类:补偿「脚本文件运行中被替换」这一执行模型事实;若发布流程改为不由自身修改(脚本与数据分离/外部 runner)或 main-merge 不再是唯一入口 ⇒ 6 个月/随架构复审(§5.3.1) | sha 依赖 `shasum`/`sha256sum`/`cksum`,三级全失时仅 warn 不阻断(自更新静默关闭);`--dry-run` 不触发;merge 中断留半完成态需人工处理 | 主控:自更新 BANNER 属正常;resume 二次变化 exit 8 ⇒ 停下人工核对防循环,不得连跑;sha 不可用 warn ⇒ 检查 PATH 工具后重跑;bump 守卫 exit 6 ⇒ 把实际写入产物补进 BUMP_PRODUCTS 后重跑 | 沙箱 NEW 修复/OLD 复现;真实合并首个端到端数据点(日志 BANNER+resume 断言);无独立 pytest |
| scripts/check_qvix_history_stability.py | 手动/盘后按需显式运行 scripts/check_qvix_history_stability.py；自动自测 scripts/tests/test_codex_qvix_stability_20261106.py；不挂生产 timer 或独立 CI step | 无锚点：本轮新增只读验收工具；全历史点时对账，发现既有行变化/删除；拒绝串库、截断或坏输入假 PASS | 指标 ID、schema 或来源语义换代须同步；两次采样之间变更后复原无法发现，不是实时写入闸 | 主源合法修订、新增补日与未知源变化须依脚本语义区分；不把来源标签更正直接当覆盖 | 主控：核两快照完整且同 DB 身份，按差异复核；超时/坏输入记待验，不自动回写或关闭告警 | scripts/tests/test_codex_qvix_stability_20261106.py：47 例；全量基线、32000 行容量、真实只读/超时及坏输入负控 |
| scripts/check_release_ci_gate.py | `.github/workflows/deploy-cf.yml`、`.github/workflows/deploy-pages.yml` 的 ci-gate job 与发布动作前复核；本体 scripts/check_release_ci_gate.py | 无锚点：8840 同一提交 Quality/Ops 失败而两个部署成功；阻止未通过同 SHA 可信 main 当前 CI 的 Actions 发布 | 仅覆盖这两个 Actions 入口，CF 原生 Git integration 未自动纳入；REST 复核到实际发布非原子；workflow 触发或 API 契约换代须同步；「发现窗口 300s」（`DISCOVERY_SECONDS`）假定 runs 列表索引延迟在此之内，平台索引若大幅变慢须调常量并同批改测试 | API/pip 不可用、未知或过大 compare、manual 缺 Ops 会保守阻断，须按安全提示补跑同 SHA 检查；失败后 60s 重试一次（真红/真超时多耗约 1 分钟，仍拦截） | 主控：核 main 当前 SHA 和必要 CI 最新 attempt；补跑失败/缺失检查再重跑部署，不绕门禁；另核外部 CF 自动发布同等保护 | scripts/tests/test_release_ci_gate.py：121 例假 API/事件与路径/attempt/时序负例（含 2026-11-30 发现窗口 300s、超时诊断字段、重试恰好一次与 ci-gate job 预算等式）；独立16场景；scripts/tests/test_gate_registry_pytest.py 主检与删行变异对账 |
| scripts/main-merge.sh 3.5 四态对账 | `scripts/main-merge.sh` fetch 之后 merge 之前的 3.5 块(e3be96073 起:相同→继续 / 仅本地→提示 / 本地是 origin 祖先→`git branch -f` 快进并醒目打印 / 互不为祖先→exit 10 打印两边 SHA 拒绝;ref 被 worktree 占用无法快进时降级 `MERGE_REF=origin/$FEAT` 作合并目标) | L58(main-merge 用过期本地 ref 合错 head:worktree 内 push 只更新远端跟踪 ref,共享仓本地 ref 不前进) | main-merge 不再是 push main 唯一入口、或合并目标改成直接从 origin/$FEAT 读时失效(那时须把对账挂到新入口);分支名含 `/` 与 bare 仓不受影响 | 并发两实例不测(脚本为人工单实例入口);远端分支已删但 tracking ref 残留(未 prune)会判成「仅本地」并给提示,不阻断;分叉时退出码 10 属预期拒绝而非误报 | 主控:看到「本地 ref 过期」提示属正常快进;看到「分叉拒绝 exit 10」必须人工确认哪边是对的再跑,不许强行绕过;后续微改(NOTE-1 changelog 取 MERGE_REF / NOTE-2 快进提示措辞)见 pending #376 | 无独立 pytest;判别力证据=临时仓六用例(相同/仅本地/过期快进/分叉/dry-run/worktree 占用)+ 独立 reviewer 补测「本地领先」「斜杠分支」两态 + probe 先证旧逻辑会红、新逻辑合到 origin head |
| ops/monitoring/tests/smoke_local.py registry_services 断言 + CI ops-monitoring-checks | `.github/workflows/ops-monitoring-checks.yml` 的 step `python3 ops/monitoring/tests/smoke_local.py`;断言本体 ops/monitoring/tests/smoke_local.py:144 | L59(改「登记类计数/列表常量」后只跑相关 pytest,CI 的独立断言面(非 pytest)仍红:FOF 回补单元入登记后 registry_services 断言 45→46) | 项目类:ops 监控登记表(registry_services/asset_groups 计数)换代或该 workflow 重构时复审(§5.3.1) | 计数真变时必须同批改断言(设计如此);该 workflow 的 paths 表含 `ops/monitoring/**`、`scripts/tests/**`、`docs/ops/machine-check-registry.md` 等 ⇒ 改到这些路径的纯台账/纯文档改动(例如改本 registry 文件)同样会触发并可能红;只有完全不含这些路径的纯台账改动才不走它,其余同类计数改动仍须全仓 grep 人工兜(诚实标注) | 主控/implementer:CI 红即按断言输出把计数改成新值,并同批核所有独立断言面(不只看 pytest) | 无独立自测(诚实登记);变异 = 临时把断言计数改错一次,看该 workflow 是否真红 |
| `scripts/main-merge.sh 7.10 步(任何 merge 都跑台账/闸门登记/任务状态快检)` | `scripts/main-merge.sh` 7.10 块(本地 merge 之后、commit+push main 之前;三条 = `scripts/check_ledger.py` / `scripts/check_gate_registry.py` / `scripts/check_task_state.py --skip-zombie-crons`,与 CI ⑤/⑩ 同被检对象、行为等价但**字面参数不同**:CI ⑤ 实传 `--repo "$GITHUB_WORKSPACE" --deploy-mode --skip-zombie-crons`(--deploy-mode 为死选项,check_task_state.py 定义了但从不读取)、CI ⑩ 实传 `--repo`;本步零参数走脚本默认解析到同一仓库根 ⇒ 行为等价;check_gate_registry 在 CI 由 ⑧ pytest 间接执行;任一 FAIL exit 11) | 无锚点(2026-11-10 事故:6820d0853 纯文档改动弄红 CI ⑧ pytest,而 merge 时未跑任何测试——main-merge 7.9 只认 scripts/ 改动,纯文档不触发,靠 41c567e6a 事后补登 registry 才绿;本闸门把这类红前移到 push main 之前) | main-merge.sh 不再是 push main 唯一入口时失效(届时把快检挂到新入口);三条被检脚本任一改名/换参数须同批改 7.10 块与本行;dry-run 下 merge 被跳过 ⇒ 快检查的是 merge 前旧树,查不到 feat 带入的不一致(见 7.10 块注释边界说明) | 任何 merge(含纯文档)都会跑(秒级静态对账,实测合计 <0.2s);dry-run 只警告不阻断;MAIN_MERGE_SKIP_FASTCHECK=1 可显式跳过(醒目日志不静默);跳过=未验证,红可能进 main 由 CI ⑧ 兜底 | 主控:exit 11 阻断 ⇒ 按打印的失败脚本名+末行先修好再重跑 main-merge(本地 main 半完成态由重跑恢复,远端 main 不入红);跳过须在报告里留痕 | 常驻回归 = `scripts/tests/test_hc21_main_merge_push_gate.py`(真实隔离 Git/本地远端拒推后 exit 5、零 fetch/rebase/第二 push；成功后云同步与 CI 用桩验退出语义；三检 set-e/纯文档/显式跳过/局部 dry-run)；HC21 首次 push 失败即停止，主控更新基线后重走完整入口，不能检查后 rebase 直接推。原自检 = 2026-11-10 落地任务证据用例 ②③④⑤(临时副本删 registry 一行 → FAIL 且 exit 11、恢复后 PASS;同失败样本 dry-run → 只警告 exit 0;SKIP_FASTCHECK=1 → FAIL 也继续且醒目日志;两条同时 FAIL → 两条都打印后再 exit 11,循环不被打断),方式=把 7.10 块抽到临时 harness 跑(须复刻生产 `set -euo pipefail` 上下文)。**已知盲点(如实登记)**:本 registry 行自身被删时无任何机检会报——本行无台账锚点(check_gate_registry ③ 双向对账只对「台账锚点行 ↔ registry 行」,不依赖本行)、④ 只认 `check_*.py`;本行被删=静默,仅靠季度巡检/人工复核兜底 |
| scripts/check_sim_trade_append_only.py(A 模式模拟交易账本 append-only) | `.github/workflows/ci.yml` step 名 `⑧ 算法核心 pytest(P0-1, FAIL 阻断)`(经 scripts/tests/test_sim_trade_append_only.py::test_commit_runs_no_rollback 调 gate.run 三层检查;本体不挂 merge/deploy 链) | 2026-11-20 A 模式模拟交易账本第一阶段:账本只插不改(5 表 × UPDATE·DELETE·INSERT OR REPLACE 必须 ABORT;新功能自带约束,无锚点:新功能尚无事故,是否立锚点由主控按 §18 决定) | 项目类:补偿「SQLite 默认 recursive_triggers=OFF 会放过 REPLACE 内部 DELETE」这一引擎事实;若改为应用层 ORM 且不再依赖 PRAGMA+触发器,或账本退役 ⇒ 随项目复审(§5.3.1) | 静态扫描只认源码字面量 `UPDATE sim_trade_*` / `DELETE FROM sim_trade_*` / `INSERT OR REPLACE ... sim_trade_*`,用变量/f-string 拼表名会漏(已知盲区);运行期「裸 sqlite3.connect 不开 PRAGMA」也拦不住,那层靠 db.connect 唯一入口约定 | 主控/implementer:CI ⑧ 红 ⇒ 按输出把改动改成「插新行 + supersedes 指向旧行」或补登记;账本退役须同批删本行与脚本 | scripts/tests/test_sim_trade_append_only.py(结构 10 触发器 + integrity ok / 5 表 UPDATE·DELETE 全 IntegrityError / INSERT OR REPLACE 也 ABORT 且计数不变 / gate.run 静态 0 命中 + 动态全 ABORT);变异 = 摘掉一条 BEFORE DELETE 触发器看用例是否真红;静态层扫 0 个 `sim_trade_*.py` 即 FAIL(2026-11-21 F3 返工,防空转假绿,用例 scripts/tests/test_sim_trade_rework.py::test_gate_static_layer_fails_when_no_target_files) |
| scripts/check_sim_trade_trigger_consistency.py(模拟交易触发器日志一致性) | `scripts/simtrade_export_publish.sh` 22:55 导出成功后、R2 上传前(FAIL 不上传,保留上一份可信 JSON);接线 scripts/tests/test_sim_trade_trigger_consistency.py | 2026-11-30 触发器日志新功能自带约束(DB 权威 ↔ 按日 JSONL 镜像 ↔ 成交双向关联不得漂移;新功能尚无事故,无锚点) | 项目类:触发器日志机制退役 / JSONL 不再按日切分 / 模拟交易账本退役 ⇒ 随项目复审(§5.3.1) | 某日 JSONL 写入失败(DB 已提交)会被判 FAIL 并阻止当日 simtrade.json 上传(设计如此);`--log-dir` 指错目录会真报;历史业务日 DB 有行但无 JSONL 文件同样拦(上线前无触发器行故不触发) | 主控/implementer:发布日志出现 `trigger consistency FAILED` ⇒ 按 failures 修 DB/JSONL 后重跑发布脚本;账本退役须同批删本行与脚本 | scripts/tests/test_sim_trade_trigger_consistency.py(正例/缺镜像/JSONL 多行/双向断裂/order 悬空/DB 缺失,六向);变异 = 篡改 JSONL 或 fill.trigger_id 看用例是否真红 |

## 二、存量豁免 legacy-frozen(显式豁免 + 理由,防首日全红)

> 依据设计报告 §B1「存量冻结原则」:一次性要求全部 20 个存量检查脚本都拿出真实样本证据
> = 首日 20 红不可行,且多数根本不在 CI/merge 链上跑。故**显式冻结**:只登记、不追溯证据要求;
> 门(④ 覆盖检查)只保证「**新增**守卫一定被登记」这一半,**不假装**存量已达标。
> 重建条件:某脚本若被挂进 CI/merge 链,必须从本表**移出**、补进上面闸门表(带样本证据方式)。

| 脚本 | 豁免理由(legacy-frozen) |
|---|---|
| scripts/check-dual-src/check_dual_src_sync.py | 双树代码同步核对,临时/手动跑,未挂链 |
| scripts/check_data_integrity.py | 数据完整性抽查,手动跑,未挂链 |
| scripts/check_unit_repo_env.py | #384 批3 新增的 systemd unit env 只读审计(#384 批3 / 设计 `docs/ops/repo-unify-design-20261127.md` §2.3):检查 trade-*.service 是否成对带 REPO+GIT_REPO(或脚本自身 source `scripts/lib/repo_paths.sh` 推导)、别名 OPS_CODE_ROOT/CODE/TRADE_DIR 是否已有 canonical 映射、例外表 `trade-sim-trade@.service` 是否只减不增。**批3 只要求可手跑 + 云上改后核验(默认 `/etc/systemd/system`),未挂 CI/merge/云上 timer**;若后续纳入巡检(如接 `cloud_unit_patrol.sh` 第四段)必须移入上表闸门并补失效/误伤/接手三栏 |
| scripts/check_doc_staleness.py | 文档陈旧度抽查,手动跑,未挂链 |
| scripts/check_ds_resilience.py | 数据源韧性排查,手动跑,未挂链 |
| scripts/check_failed_units.py | 失败单元可见性(#196 机制),未挂链(生产实跑实证见 #203) |
| scripts/check_file_owners.py | 文件归属登记核对,手动跑,未挂链 |
| scripts/check_fof_backfill.py | FOF 回补滞后/本轮覆盖率看门狗(2026-11-17 新增),schedule_monitor 尾部每 15min 以 `--notify` 走 defer_warning 入聚合队列,**不是守门员**(只读进度文件+告警,不拦部署/merge),未挂 CI/merge 链;真故障通道(recent rc=1/整批 exit 2/锁占 exit 3)仍归 systemd failed-unit 通道,本看门狗不接管不抑制 |
| scripts/check_kelly_unique_parts_restore.py | 凯利唯一化片段恢复核对,一次性/手动跑,未挂链 |
| scripts/check_kelly_unique_restore.py | 凯利唯一化恢复核对,一次性/手动跑,未挂链 |
| scripts/check_large_json_excluded.py | 大 JSON 出仓核对,手动跑,未挂链 |
| scripts/check_loss_rules_vs_mining.py | 降亏规则 vs 挖掘权威对照,手动跑,未挂链 |
| scripts/check_monitor_heartbeat.py | 监控心跳核对,手动跑,未挂链 |
| scripts/check_north_gap_backfill.py | 北向数据回填缺口核对,手动跑,未挂链 |
| scripts/check_nt_signals.py | 国家队信号核对,手动跑,未挂链 |
| scripts/check_overfit_split_parity.py | 过拟合分半对照,手动跑,未挂链 |
| scripts/check_preupload_backup.py | 上传前备份核验,手动跑,未挂链 |
| scripts/check_r2_channel_coverage.py | R2 通道覆盖核对,手动跑,未挂链 |
| scripts/check_r2_consistency.py | R2 一致性核对(批1 迁移产物),手动跑,未挂链 |
| scripts/check_s06_freshness.py | S06 快照新鲜度核对,手动跑,未挂链 |
| scripts/check_s06_state.py | S06 状态核对,手动跑,未挂链 |
| scripts/check_sentiment_r2_upload.py | 情绪数据 R2 上传核对,手动跑,未挂链 |
| scripts/check_signals.py | 邮件/飞书信号推送脚本(update_all.sh 调它发通知),**不是守门员**;键集一致性由 ① 门(check_fade_keys_alignment.py)兜 |
| scripts/check_fe_err_stats.py | #327 前端错误每日汇总,schedule_monitor 23:25 调度拉 /api/err/stats ≥20 → notify severe + alert_ledger;**不是守门员**(只读+告警,不拦部署/merge),未挂 CI/merge 链 |

## 三、明确不建(诚实条目,防日后被当遗漏补造)

- **新增测试的 red-first 判别力自动检查(评鉴例②)——不建**。理由(带外部依据):要做实须上变异测试
  (mutmut / cosmic-ray),成本 = mutant 数 × 套件时长;本仓套件约 150s,冷启动全量变异=小时级,
  挂在每笔测试变更上 CI 不可承受。保留:判别力关仍由 reviewer 手工变异 1 例(role-tester skill §5.3.1
  第三条硬约束),L51 平移复验天然覆盖时敏类判别力。
- **守卫映射脚本(B3-b:改动文件 → 受影响形状守卫)——不建**。理由:解析"读源码的断言"是启发式,
  易漏(漏了比没有更危险);main-merge 7.9 步已用"全量跑"覆盖,粗但可靠。真嫌粗再议。
- **本机"只跑相关用例就交"——机检不了,诚实登记**。本机在 agent 手里,仓内无版本化 pre-commit hook
  体系(强装=新增机制且可被绕)。替代:CLAUDE.md §18 L52 行 + implementer skill 纪律 + 上面
  main-merge 7.9 把"全量"变成 merge 时的机器动作(人承担面缩小到"一天内本机漏跑",由 merge 门补齐)。
- **闸门"真在跑"不在本表能力内**。本表只保证登记与覆盖无遗漏;每个闸门是否真被 CI/merge 调用,
  由 `check_gate_registry.py` ② 的挂点存在性 + reviewer 抽样核对共同兜(不假装机检)。

## 四、维护约定

- **新增/改动机检脚本**:同批在本表登记一行(7 栏全填),否则 `check_gate_registry.py` ④ 会红(未登记)。
- **闸门改名**:必须同批改台账(若该闸门挂在某条锚点的 `机检=是(闸门:…)` 上)+ 本表,③ 双向覆盖会红。
- **复审**:本表整体随治理体系换代 / CI 架构变更复审(§5.3.1「项目类」档);每条闸门的"失效条件"栏
  写的就是它自己的到期信号。