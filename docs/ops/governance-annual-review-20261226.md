# 2026 年度治理巡检报告(季度退役 + 体量月报 + memory 周 review)

- 日期:2026-12-26
- 范围:根 `CLAUDE.md` 活条款 + 台账锚点 `L01~L67 / E01~E31` + 本机 memory 目录(272 个主题文件 + `MEMORY.md`)
- 性质:只读分析。不改业务代码、不改 memory 文件、不改台账归档;本文档是本分支唯一提交。
- 数据基准:`origin/main = 652def2e7`;体量历史行 = `docs/ops/governance-budget-history.json`(最新已钉行 2026-11,rev `8118feef`)
- 机检入口:`scripts/check_ledger.py`、`scripts/gen_governance_size_report.py --check`、memory 索引/孤儿脚本(见附录 A)

## 0. 结论摘要(先看数字)

| 指标 | 数值 | 证据 |
|---|---|---|
| 活条款总数 | 145 条 = 根 `CLAUDE.md` 47 节/条 + 台账锚点 98 条(67 L + 31 E) | `grep -n '^#' CLAUDE.md`;`grep -c '^L[0-9]'`=67、`grep -c '^E[0-9]'`=31 |
| 三档分布 | 挂具类 14 / 项目类 56 / 方法论类 75 | §1.2/§1.3 逐条分类计数 |
| 三选一结论 | 退役 4 / 重写(含合并)28 / 保留 113 | 同上 |
| 台账机检覆盖 | 带闸门名「机检=是」6 条 / 「否」92 条(6.1%) | `scripts/check_ledger.py` F 维输出 |
| 台账机检结果 | 15 项 PASS / 0 FAIL;G 维反向 INFO:35 条锚点未被四份归属清单认领 | `python3 scripts/check_ledger.py` |
| Q4 条款净增(活账) | +21 条(L67+E31=98 vs 2026-Q3 末 L47+E30=77),上限 3,超 7 倍 | 归档计数 + `governance-budget-history.json` |
| 体量(2026-12-26 实测) | CLAUDE.md 78,673B(+10.49% MoM)/ 归档 91,986B(+17.46%)/ skills 127,111B(0%)/ MEMORY.md 26,072B(-4.57%) | `wc -c` + `git show 8118feef:...` |
| memory | 272 主题文件 / 612,339B;索引 254 链接、0 死链;孤儿 18(15 条设计内 + 3 条意外) | memory 机检脚本(附录 A) |
| memory 分拣 | A 过时/被证伪 7 条;B 主题合并 7 簇(25 文件);C 意外孤儿 3 条;D 已升格 15 条 + 已/待下沉 8 条 | §3 |

**健康度一句话:机制健康、执行有账、增量失控,判黄灯。** 2026 年把「教训—条款—机检—预算」四件套搭起来了(`check_ledger` 15 项 PASS,`main-merge`/CI 主闸门在位,§5.3.1 三样与体量脚本已接管),但 Q4 是明显的「建设季反弹」:单季新增锚点 +21(上限 3 的 7 倍),CLAUDE.md 单月 +10.5%、归档 +17.5%,新增几乎全部来自 12 月的 L62/L63/L65/L66/L67 及配套条款。2027-Q1 的主题必须是「减法 + 机检化」,不是再加条款。

## 1. 季度条款退役巡检(§5.3.1)

### 1.1 口径与三档定义

- **挂具类**:补偿 Claude Code / Agent 平台缺陷或平台行为(通知不可靠、子 agent 判活、内置 Explore 计费、cron 能力、Edit 工具行为等);平台修好或被替代即失值,复审期限 **6 个月**。
- **项目类**:本项目(交易数据/站点/凯利/定时任务/部署链/R2)的约定;随项目换代或架构变更复审。
- **方法论类**:验证、证据、口径、沟通等通用原则;**永久**有效。
- 三选一:**退役** = 移出活规范/活归属清单,核心信息留在归档可反查(§5.3② 可逆);**重写** = 合并/拆分/改口径/压缩,核心信息不丢;**保留** = 仍有效,写清依据。
- 本报告对 145 条逐条给结论;根条款按「主用途」归一类,一条含多类时不重复计数。
- 根条款 47 条的计数口径:`grep -n '^#' CLAUDE.md` 共 51 个标题 − 1 个文档标题 − §18 的 3 个子块(最近 15 条/最近 10 条/每日归纳,并入 §18)= 47。

### 1.2 台账锚点 98 条逐条结论

> 依据列默认指归档原文行:`docs/archive/CLAUDE-errors-2026-08.md:Lxxx`;「保留」不重复抄原文,只给仍有效的理由。

#### L01~L20

| 锚点 | 主题(一句) | 档 | 结论 | 依据 / 候选 |
|---|---|---|---|---|
| L01 | 通知丢失不设 cron 傻等 | 挂具 | 保留 | 通知仍不可靠;已升级 §0.2 + hook,6 个月复审 |
| L02 | DB 方案理解反复 3 次 | 方法论 | 保留 | 关键决策前复述确认,永久 |
| L03 | exclude 偏离全量本意 | 方法论 | 保留 | "全量"不擅自 exclude,永久 |
| L04 | .gz 凭 memory 断定 | 方法论 | 保留 | 断定前验证,永久 |
| L05 | trade/trade-data 混淆 | 项目 | 保留 | 双树 symlink 仍在,memory 锚点有效 |
| L06 | cherry-pick 撞冲突 + 干扰后台 agent | 项目 | 保留 | 切分支前查后台 agent,项目工作流 |
| L07 | hoverpop 方案试错 | 方法论 | 重写(合并) | 通用"先调研再实施"已由 L09/L13 + researcher skill §1 覆盖;合并后只留"方案前先调研"一句 |
| L08 | ETF 拆档 null 归属 | 方法论 | 保留 | 分类/归属前复述口径,永久 |
| L09 | hoverpop "无数据"误判 | 方法论 | 保留 | 下结论前验数据产物层,永久 |
| L10 | lowconf 灰蓝过时规则 | 方法论 | 保留 | 改灯/样式体系遍历所有 return 分支 |
| L11 | 需求 2 加未要求改动 | 方法论 | 保留 | 不擅自扩展需求 |
| L12 | 至今盈亏方向偏差 | 方法论 | 保留 | 调研先对准 UI 渲染层 |
| L13 | 量子 "0/不可改善"误判 | 方法论 | 保留 | 换方法/数据源 + 多关联维度 |
| L14 | annualized 口径判断偏差 | 方法论 | 保留 | 指定口径前验算典型值 |
| L15 | 追加 A 级小改漏做 | 挂具 | 保留 | SendMessage 追加不可靠;与 L01/§0.2 同族,6 个月复审 |
| L16 | 数据没上线 R2 | 项目 | 保留 | 新数据类别上线三步,项目链路 |
| L17 | §0 证伪查错文件 | 方法论 | 保留 | 证伪前 grep 前端渲染逻辑确认读哪个文件 |
| L18 | §21 算法公示 gap 复发 | 项目 | 重写(合并 L25) | L18/L25 同一复发链;合并为一条"§21 公示同步必须显式列 grep 动作+文件名",保留两次复发事实 |
| L19 | 前端重算不对齐后端 | 项目 | 保留 | replay 逐字段对比后端 JSON,项目口径 |
| L20 | §0 grep 字面量漏常量 | 方法论 | 保留 | 先疑常量/变量/配置,再下"未落地"结论 |

#### L21~L40

| 锚点 | 主题(一句) | 档 | 结论 | 依据 / 候选 |
|---|---|---|---|---|
| L21 | reviewer 卡死无进度文件 | 挂具 | 保留 | 已由 `scripts/agent_dispatch_cron_reminder.py` 机检 prompt,挂具 6 个月复审 |
| L22 | curl -sv 泄漏 token | 方法论 | 保留 | 带认证头禁 -v/-i,永久 |
| L23 | prompt 期望数值错误 | 方法论 | 保留 | 期望值先核实来源 |
| L24 | 核心需求方向偏差(误派 J1/J2) | 方法论 | 保留 | 需求拆解清单 + 复述确认 |
| L25 | J1/J2 §21 公示复发 | 项目 | 重写(合并 L18) | 同 L18;合并后保留"第 2 次复发"标注 |
| L26 | hooks 误报"还没生效" | 方法论 | 保留 | 判断生效先查运行证据 |
| L27 | hooks 子 agent 输入也抄送 | 挂具 | 保留 | 项目级 hook 对 subagent 生效是平台默认;挂具 6 个月复审 |
| L28 | 主控 §0 抢跑重复验代码 | 方法论 | 保留 | merge 前不 grep 代码,§0 只验上线点 |
| L29 | 主控亲自 Edit 业务代码 | 方法论 | 保留 | 已全文化到 §0.1,永久;不删 |
| L30 | 需求叫停时过度删除中间档 | 方法论 | 保留 | 删除/保留清单逐项确认 |
| L31 | 派数据重跑/回测基准过时 | 项目 | 保留 | 派单前核当前页面默认真值;凯利项目核心 |
| L32 | "A/F 收益率虚高"标注方向错误 | 项目 | 保留 | 看峰值持仓/本金倍数,项目口径 |
| L33 | 子 agent 等定时器自唤醒不可靠 | 挂具 | 保留 | 平台 REPL 生命周期行为;6 个月复审 |
| L34 | 报告索引有但本体未提交 | 方法论 | 保留 | 报告四件套 + `git ls-files` 验本体 |
| L35 | Explore agent v4-pro 计费泄漏 | 挂具 | 保留 | 锚点记录的内置 Explore 计费问题;平台现状未复核,若已支持白名单可退役,6 个月复审 |
| L36 | 汇报并行在跑 agent 数错误 | 挂具 | 保留 | 通知状态判断;与 L01/L33 同族,6 个月复审 |
| L37 | 非交易日补发买卖点信号 | 项目 | 重写(合并 L38) | 与 L38 同族"非交易日不触发";合并为一条"信号/预测触发前先判交易日" |
| L38 | daily-brief 周六触发降级 | 项目 | 重写(合并 L37) | 同上,保留"降级=加强 prompt 不放松校验"细节 |
| L39 | 挖掘用裸 G 不可操作口径当基准 | 项目 | 保留 | 非基准口径必须显式声明;凯利项目核心 |
| L40 | 打 tag 只做点名处没举一反三 | 项目 | 重写(合并 E27/§5.4⑥) | 版本链完整性已进 §5.4⑥;合并后保留"git tag -l 全量核对 + push 远端"动作 |

#### L41~L60

| 锚点 | 主题(一句) | 档 | 结论 | 依据 / 候选 |
|---|---|---|---|---|
| L41 | 同步任务验收口径做窄 | 方法论 | 保留 | 同步/迁移类先拆完整构成,不全量覆盖不算 done |
| L42 | 首页三张分段色图四次才修好 | 方法论 | 保留 | 验证尺子先核 + 自验口径=用户感知口径 |
| L43 | 主控抢跑亲手验证/数据生成 | 方法论 | 重写(并入 L29) | 锚点自述"L29 变种";并入 L29 红线,保留"数据操作默认归 agent"一句 |
| L44 | has_track 口径 P0 | 方法论 | 保留 | 三源核对 + 锚点独立性,永久 |
| L45 | S06 快照无每日重生且未上报 | 项目 | 保留 | 动态功能数据链路四件;项目状态型功能 |
| L46 | 告警排查单通道盲区 | 方法论 | 保留 | 事件驱动全量扫描,永久 |
| L47 | 外部系统先查社区 | 方法论 | 保留 | 跨厂商/网关/API 未知行为第一动作,永久 |
| L48 | 通知类脚本自测打出真告警 | 方法论 | 保留 | 自测前打桩 + 证明沙箱生效,永久 |
| L49 | 假样本养绿 | 方法论 | 保留 | 断言输入用真实生产样本,永久 |
| L50 | 审查 harness 误执行生产脚本 | 方法论 | 保留 | 探针 static-only + 正面白名单,永久 |
| L51 | CI 假绿·时敏测试跨天红 | 方法论 | 重写(合并 L52/L59) | 测试面覆盖族;合并为"测试面全量覆盖"三段式(时敏/全量/CI 独立断言) |
| L52 | 改 scripts 源码未跑全量 pytest | 方法论 | 重写(合并 L51/L59) | 同上;保留"源码形状守卫"细节 |
| L53 | 商汤代理测试实例命令前缀 ttp- | 项目 | 保留 | 代理运维安全约定,随代理换代复审 |
| L54 | 定时任务时点文档漂移 | 项目 | 重写(合并 L55) | 与 L55 同族"云上定时任务配置全副本同步";合并为一条,保留五类展示位清单 |
| L55 | 超时预算内外层成对 + 四副本 | 项目 | 重写(合并 L54) | 已机检(`systemd_timeout_gradient_audit.py`,挂 main-merge.sh:545);合并后仍保留"最坏路径复算/外层>内层/四副本"三动作 |
| L56 | 全量测试 failed 删计数/说 flaky | 方法论 | 保留 | 测试诚实性,永久 |
| L57 | 发布脚本运行中被自身 merge 替换 | 项目 | 保留 | 自更新 sha 校验(main-merge.sh:162-178),项目工具链 |
| L58 | main-merge 用过期本地 ref 合错 head | 项目 | 保留 | 四态对账(main-merge.sh:249-274),项目工具链 |
| L59 | 改登记类计数未跑 CI 独立断言面 | 方法论 | 重写(合并 L51/L52) | 已机检(ops/monitoring/tests/smoke_local.py:144 registry_services=46);合并后保留"CI 内部另一类断言面" |
| L60 | 看门狗"无法判定"分支缺去重键 | 方法论 | 重写(补机检用例) | 规则永久;当前机检=否(待补"喂旧格式进度文件"用例),重写=补用例后可机检化 |

#### L61~L67(本轮重点)

| 锚点 | 主题(一句) | 档 | 结论 | 依据 / 候选 |
|---|---|---|---|---|
| L61 | 子 agent 云上跑未合并分支切 detached | 项目 | 重写(合并 L66) | 与 L66 同族"云上同步纪律";合并为"云上仓库 branch=main + HEAD==origin/main,合并前只读核 + 派单收工恢复" |
| L62 | 拍板建议用风险预估对抗更正确方案 | 方法论 | 保留 | §5.7⑤ 已承接;永久 |
| L63 | 主控主会话同步 sleep 等 CI/merge | 方法论 | 保留 | §0.3 已承接;永久 |
| L64 | 体检修复清单挑着派漏项 | 方法论 | 保留 | §5.8 修复批次编号对齐;永久 |
| L65 | 仿真交易"能跑通"≠"真实可成交" | 方法论 | 保留(补机检) | 成交价∈bar 区间/quote_at_action 在场可机检,当前未统一挂 CI;规则永久 |
| L66 | 主控纯文档直推 main 漏云上同步 | 挂具 | 重写(合并 L61) | 锚点自述复审期限挂具 6 个月;与 L61 合并后,等 push 后自动云上同步 hook/main-merge 强制闸门落地即退役 |
| L67 | 未来时点观察误用 15min 循环巡检 | 挂具 | 重写(合并 L63/§0.3) | 一次性 cron vs 循环 cron 的目的区分已进 §0.3 精神;合并为"cron 目的三分类"(在跑 agent 15min/未来时点一次性/长任务巡检);平台 cron 能力变化即复核 |

#### E01~E31

| 锚点 | 主题(一句) | 档 | 结论 | 依据 / 候选 |
|---|---|---|---|---|
| E01 | R2 purge_cache 分批避 500 | 项目 | 保留 | 30 keys/批 + sleep,项目运维 |
| E02 | 持仓 hold_days 改交易日口径 | 项目 | 保留 | 回测/统计口径,项目 |
| E03 | check_data_integrity + check_r2_consistency | 项目 | 保留 | 数据产物改动后跑,项目 |
| E04 | 凯利卡间比较水印 | 项目 | 保留 | UI 多卡比较设计,项目 |
| E05 | GitHub Actions deploy 约 90s | 项目 | 重写(时效待复核) | "90s"是 2026-08 观测;改为"以实测为准,curl 前先看部署完成",并标未复核 |
| E06 | Edit 含 em dash 行失败用 sed | 挂具 | 保留 | 平台 Edit 工具行为;6 个月复审 |
| E07 | reviewer FAIL 后 §0 验 2 点合规 | 方法论 | 保留 | §0 允许 FAIL 时亲自确认;永久 |
| E08 | intraday 走 R2 后盘中 push 代码不避 intraday | 项目 | 保留 | 项目部署链 |
| E09 | 分时 1min 轮询自愈 S1-S5+S9 | 项目 | 保留 | 项目前端机制 |
| E10 | 决策树/子群数据挖掘方法论 | 方法论 | 保留 | 永久 |
| E11 | 兜底槽按槽差异化(BACKFILL_SLOT) | 项目 | 保留 | 项目定时任务 |
| E12 | 数据挖掘盲区发现(字段覆盖) | 方法论 | 保留 | 永久 |
| E13 | 新 toggle 评估用叠加边际 | 方法论 | 保留 | 永久 |
| E14 | 邮件期货风向字段语义修正 | 项目 | 保留 | 静态 vs 动态字段语义,项目 |
| E15 | 开源化两仓库分工 | 项目 | 保留 | 项目仓库结构 |
| E16 | check_data_integrity"该有的数据在不在" | 项目 | 保留 | 项目数据校验 |
| E17 | 0 token 抄送方案(hooks) | 项目 | 保留 | 项目通知链;平台 hook 能力变化时复核 |
| E18 | TaskCompleted hook 发现(2.1.224) | 挂具 | 重写(验证或退役) | 2026-08 发现,4 个月未验证;先验证当前平台是否仍可用,否则退役 |
| E19 | 通知架构方案 A 子 agent 中间层不可行 | 方法论 | 保留 | 先算模型回合数,永久 |
| E20 | 飞书 listener 需求自动处理 | 项目 | 保留 | 项目通知链 |
| E21 | "全信号表"双视图方法论 | 方法论 | 保留 | 拆分调试 + 结果双视图,永久 |
| E22 | 并发实验/TASKS 归档仅记引用 | 方法论 | 退役 | 锚点自述"仅记引用",内容已落 §16④/§7;退役后保留归档一行,不占活归属清单 |
| E23 | K=1 每笔 1 万 ≡ 每日池 | 方法论 | 保留 | 金额口径核心,永久 |
| E24 | 最优 toggle 依卖出模式分裂 | 项目 | 保留 | 凯利项目结论 |
| E25 | 口径/基准切换先派影响面审计 | 方法论 | 保留 | 永久 |
| E26 | 发现派单基准过时立即同步在跑 agent | 挂具 | 重写(合并 L15) | SendMessage 同族;合并后保留"越早同步越好" |
| E27 | v1.1.0 版本发布机制 | 项目 | 保留(合并候选 L40) | §5.4⑥ 已承接;与 L40 合并候选,本轮先保留 |
| E28 | 免费异源自动切换多重兜底 | 项目 | 保留 | 数据源韧性,项目 |
| E29 | token 优化 6 条仅记引用 | 方法论 | 退役 | §5.5 已有全文;退役后保留归档引用 |
| E30 | 优化后定期巡检(每日 18:05) | 项目 | 退役 | 2026-08-15 的临时巡检,关键验证点 8/17 已过 4 个多月,cron 7 天过期;memory 同步退役 |
| E31 | 生效判定用代码确定性 + 环境反证(归档 E31) | 方法论 | 保留 | 永久;与 gov §18.1 E31(codex 通道)同号不同所指,引用必须带括号说明 |

### 1.3 根 CLAUDE.md 47 节/条逐条结论

> 行号 = 当前 `CLAUDE.md` 章节起始行。「预估节省」都是**未实施的计划估算**,按 §5.0 标注,不作已达成结论。

| 条款(行号) | 档 | 结论 | 依据 / 处置 |
|---|---|---|---|
| §0 角色速览(:8) | 方法论 | 保留 | 共享上下文入口,子 agent 也读 |
| §0.1 主控红线(:19) | 方法论 | 保留 | L29 全文化,永久 |
| §0.2 派 agent 三件套(:25) | 挂具 | 重写(去重) | 与 `docs/main-governance.md` §11 重复;根保留三条+进度文件+timeout+指针,细节移 governance;预估省 ~2.0KB |
| §0.3 异步调度(:32) | 方法论 | 保留 | L63 根治条,永久 |
| §1 开工先读(:40) | 方法论 | 保留 | 开工入口 |
| §6 中文+口语化(:43) | 方法论 | 重写(压缩示例) | "说人话"核心保留,压缩 4 条示例;预估省 ~0.5KB |
| §5.0 实测可核(:53) | 方法论 | 保留 | L62 通则,永久 |
| §5 调研后给方案(:63) | 方法论 | 保留 | 默认准则 |
| §5.1 穷举回测(:69) | 方法论 | 保留 | §5.1 六条,核心 |
| §5.2 性能/成本(:83) | 项目 | 保留 | 模型参数层 + 社区经验,项目成本 |
| §5.3 核心保障(:90) | 方法论 | 保留 | 精简不丢核心,永久 |
| §5.3.1 条款生命周期(:98) | 方法论 | 保留 | 本条自身即巡检机制;季度自扫 |
| §5.4 测试基准(:108) | 项目 | 重写(移细节) | ⑥的 18 处登记点清单已在 `v115-new14-baseline-alignment-audit.md`;根改为指针;预估省 ~0.9KB |
| §5.5 token 6 条(:118) | 方法论 | 保留 | 行为层,永久 |
| §5.7 方案三件套(:127) | 方法论 | 重写(压缩) | ①~⑤ 核心保留,压缩⑤举例;预估省 ~0.4KB |
| §5.8 六道关(:142) | 方法论 | 保留 | 上线流程 |
| §5.9 三验(:151) | 方法论 | 保留 | 实施前置 |
| §5.10 探索通道(:161) | 方法论 | 保留 | 探索隔离 + 时间盒 |
| §5.6 峰谷定价(:168) | 项目 | 重写(复核+移细节) | 外部定价 2026-08-17 起,距今 4 个月未复核;根留"高峰不用/要拍板",细节移成本文档;预估省 ~0.8KB |
| §18 防重犯(:176) | 方法论 | 重写(压缩) | 15 条滚动窗口 + 10 条经验;每行压到"一句防重犯 + 锚点",每日归纳段移归档引用;预估省 ~4.0KB |
| §22 数据一致性(:216) | 项目 | 保留 | N 展示位一致,项目核心 |
| §8 改完推送(:225) | 项目 | 重写(压缩) | L66 bullet 压成一行+锚点;预估省 ~0.8KB |
| §8.1 派单锚点(:235) | 挂具 | 退役(并入) | 全文已在 governance §16「派单锚点规范」;根只留 §0.2 一句指针;394B |
| §14 生产稳定性(:238) | 项目 | 保留 | P0 |
| §21 算法公示(:245) | 项目 | 保留 | 指针,全文在 implementer skill §2 |
| §23 头(:248) | 项目 | 保留(指针) | 用户新增铁律入口 |
| §23.1 README(:251) | 项目 | 保留 | 功能完成补 README |
| §23.2 修 bug 三铁律(:254) | 项目 | 保留 | 指针,全文在 implementer §5 |
| §23.3 举一反三(:257) | 方法论 | 保留 | 永久 |
| §23.4 团队协作(:260) | 方法论 | 保留 | pending 索引 + 同模块冲突 |
| §23.5 落档归类(:263) | 方法论 | 保留 | 报告四件套 |
| §23.6 入样宇宙(:266) | 项目 | 保留 | 凯利宇宙规则 |
| §23.7 冻结契约(:269) | 项目 | 保留 | 只增不改 |
| §23.8 skill 同步(:272) | 项目 | 保留 | skill 生命周期 |
| §23.9 三档互证(:275) | 方法论 | 保留 | 教学法 |
| §23.10 飞书一致(:278) | 项目 | 保留 | 通知一致 |
| §23.11 冲突不静默(:281) | 项目 | 保留 | git/覆盖红线 |
| §23.12 TASKS 4 态(:284) | 项目 | 重写(合并 23.12-1) | 两节合并为"任务状态单一事实源 + 4 态流转";预估省 ~0.3KB |
| §23.12-1 状态单一源(:287) | 项目 | 重写(合并 23.12) | 同上 |
| §23.14 外审点名制(:290) | 项目 | 保留 | 用户 2026-08-27 拍板,现行 |
| §23.15 完整版上线(:293) | 项目 | 保留 | 上线不得残缺 |
| §23.13 三源核对(:296) | 方法论 | 保留 | + 锚点独立性,永久 |
| §24 前端部署(:300) | 项目 | 保留 | 版本串/SW 防撕裂 |
| 历史归档引用(:306) | 方法论 | 保留 | 指针,按需查 |
| §25 删除备份(:313) | 方法论 | 保留 | 可逆安全铁律,永久 |
| 验收铁律(:324) | 方法论 | 保留 | 不信 agent 报告 |
| Compact Instructions(:327) | 方法论 | 保留 | 压缩时保留清单 |

### 1.4 退役/合并执行清单(按优先级)

**A. 直接退役(4 条,历史留归档)**
1. 根 §8.1 派单锚点(:235)→ 并入 §0.2/governance §16,删除根独立节。
2. E22(仅记引用)→ 退役,活归属清单不再列;归档行保留。
3. E29(§5.5 已有全文)→ 退役,同上。
4. E30(8 月临时巡检)→ 退役,memory `optimization-followup-inspection` 同步退役/归档。

**A-合并. 合并成一条(计入重写,非退役)**
- L18+L25 → 合并为一条 §21 公示条(保留"两次复发"事实)。

**B. 其余合并/重写(26 条 = 17 锚点 + 9 根条款,按族)**
- 云上/定时任务族:L54+L55 → 1 条;L61+L66 → 1 条。
- 测试面族:L51+L52+L59 → 1 条三段式。
- 非交易日族:L37+L38 → 1 条。
- 主控红线族:L43 → 并入 L29。
- 版本族:L40 → 并入 E27/§5.4⑥(本轮 E27 保留,下季若 L40 合并完成则 E27 也转指针)。
- 通知族:E26 → 并入 L15(L15 保留)。
- 调研族:L07 → 并入 L09/L13。
- 根条款:§0.2、§6、§5.4、§5.7、§5.6、§18、§8、§23.12、§23.12-1(9 条压缩/合并)。
- 单条重写:L60(补机检用例)、E05(时效待复核)、E18(验证或退役)、L67(并入 §0.3 的 cron 目的三分类)。

**C. 保留但需定期复核(6 个月档)**
- 挂具类 14 条中,根 §8.1 已退役,L66/L67/E18/E26 本轮合并/待验证,仍保留:L01、L15、L21、L27、L33、L35、L36、E06、根 §0.2;下一次复审 2027-06。
- 外部事实类:E05(90s)、§5.6(DeepSeek 峰价)、E18(TaskCompleted hook)必须在 2027-Q1 复核一次,复核前不得当"现网事实"引用。

### 1.5 本轮点名的 7 条重点专项

- **L55 超时预算四副本**:保留核心,合并进 L54。证据:锚点原文 `archive:178` 写死 4 副本(代码 `.sh` / unit 生成源 / 云上快照 / 云上真实 unit)与"外层 > 内层";机检脚本 `scripts/systemd_timeout_gradient_audit.py`(16,786B)存在,且 `scripts/main-merge.sh:545` 已挂 `--check-doc`。结论:**不是退役,是把"时点副本"和"超时副本"合成一条"云上定时任务配置改动必须全副本同步"**,避免两条同族各写一半。
- **L59 / L52 断言面**:两条都是"测试面覆盖",L51 同族。证据:L52 的机检是 CI 全量 pytest(`.github/workflows/ci.yml:268` 用 `faketime '+45d'` 跑全量);L59 的独立断言面是 `ops/monitoring/tests/smoke_local.py:144`(`registry_services==46`)。结论:**合并为一条"测试面三段式"**:①时敏用例冻结运行日(L51)②改 scripts 必跑全量(L52)③改登记类常量必同步 CI 独立断言面(L59)。机检都已存在,合并只减条款数,不减闸门。
- **L60 dedup**:规则永久,但 `机检=否,待补用例`。证据:锚点 `archive:188` 自己写明"待补用例";`scripts/check_fof_backfill.py` 的 `last_runs` 旧格式分支是可构造的。结论:**重写 = 补一条"喂旧格式进度文件,断言只发一次格式告警且后续可自愈"的 pytest**,挂 CI;补完后机检字段从"否"改"是"。
- **L61 云上**:证据:L61 `archive:190` 是"agent 在云上切 detached → 主控 main-merge 云上同步失败";L66 `archive:199` 是"主控直推 main → 云上落后 → deploy 停摆"。两条根因同为"云上仓库状态无人核"。结论:**合并为"云上同步纪律"**,动作=①派单收工 `git checkout main && git pull --ff-only` + 报告 branch/HEAD ②main-merge 前 ssh 只读核 branch=main ③直推后立即补 pull(若仍有直推)。机检可加"云上 branch/HEAD 断言"。
- **L65 成交语义**:规则永久,且是 2026 年最重要的项目级语义修正之一。证据:`archive:197` 的 159103 实例(09:50 定时器记 `0.600@09:30(price_kind=open)`,09:50 bar close=0.617)与 `docs/auto-trade/execution-semantics-contract.md`。结论:**保留 + 补机检**:把"成交价∈该时点 bar [low,high]、缺 bar 不成交"做成 `check_sim_fill_feasibility.py` 的 CI 断言;当前机检=否(部分可机检化)是缺口。
- **L67 未来时点**:证据:`archive:200` 八拍空转(11:30-13:30,15min 循环全部"未到时")。结论:**重写合并进 §0.3**,落成"cron 目的三分类":①在跑 agent 兜底=15min 循环 ②未来固定时点=一次性 cron(recurring:false,钉准点+缓冲) ③长任务/CI=巡检 cron;并写"两类不可混用"。

## 2. 体量月报(§5.3.1 P3)

### 2.1 脚本结果(先给原始结论)

```
$ python3 scripts/gen_governance_size_report.py --check
[size-report] JSON=.../governance-budget-history.json 共 5 行,最新 2026-11
  WARN 预算:台账归档 环比 +10.9% > 10%/月(70,628B → 78,311B)→ 触发动作(§5.3.1 第 5 条④)
  WARN 预算:skills 合计 环比 +11.6% > 10%/月(113,869B → 127,111B)→ 触发动作(§5.3.1 第 5 条④)
  WARN 预算:本季条款净增 +11 > 3 → 触发动作(§5.3.1 第 5 条④)(清单已记录超预算触发)
[size-report] RESULT=PASS(WARN 3 / INFO 0;字节与净增超限=WARN 不 FAIL)
```

**诚实标注**:JSON 最新已钉行是 2026-11,没有 2026-12 行;`--report --month 2026-12` 报 `FAIL: JSON 内无 2026-12 行(先 --backfill)`。本报告的 2026-12 数字用 `wc -c` 与 `git show 8118feef:...` 实测,不写回 JSON(本次任务只允许提交本文档)。

### 2.2 当前实测体量表

| 对象 | 2026-11 快照(rev 8118feef) | 2026-12-26 实测 | 环比 | 预算(±10%/月) | 判定 |
|---|---|---|---|---|---|
| CLAUDE.md | 71,203B | 78,673B | +7,470B / **+10.49%** | 超 | WARN |
| docs/main-governance.md | 48,140B | 48,635B | +495B / +1.03% | 内 | OK |
| 台账归档 | 78,311B | 91,986B | +13,675B / **+17.46%** | 超 | WARN |
| skills 合计(5 份) | 127,111B | 127,111B | 0 / 0% | 内 | OK |
| MEMORY.md | 27,321B | 26,072B | -1,249B / -4.57% | 内 | OK |
| 台账锚点(季净增) | Q4 至 11 月 +11 | Q4 至 12-26 **+21** | 12 月 +10 | 上限 3 | WARN(7 倍) |

- skills 单份实测:implementer 40,359 / reviewer 40,282 / tester 23,808 / researcher 17,637 / mech-runner 5,025。
- 季净增计算:2026-Q3 末行(L47+E30=77)→ 今天(L67+E31=98)= +21;脚本的 +11 是"2026-09 行 → 2026-11 行",没算 12 月的 10 条(L58~L67)。

### 2.3 超预算归因(精确到块)

**CLAUDE.md +7,470B 的来源(逐节 diff,2026-11 → 现在)**:

| 增长块 | 字节 | 占增量 |
|---|---|---|
| §5.0 通则(新增,L62) | +2,393B | 32.0% |
| §0.3 异步调度(新增,L63) | +1,264B | 16.9% |
| §8 改完必须推送(L66 bullet) | +1,195B | 16.0% |
| §18 最近 15 条过错(L67/L66/L65 行) | +1,061B | 14.2% |
| §5.7 方案三件套(⑤建议层,L62) | +999B | 13.4% |
| §5.8 六道关(相关增补) | +558B | 7.5% |
| **合计** | **+7,470B** | **100%** |

**台账归档 +13,675B 的来源**:L58~L67 共 10 行、合计 **13,712B**,占归档增量的 **100.3%**(其余微调 -37B)。这不是"文档注水",是 10 条真实教训的完整记录;但也说明:**归档字节增长 = 新增锚点数 × 平均 1.3KB/条**,只要仍在记教训就必然增长。

**skills 0% / governance +1.0% / MEMORY -4.6%**:这三项都在预算内,说明本轮膨胀不是"全面膨胀",而是"根文件 + 归档"两个点。

### 2.4 按条款的处置建议(超预算触发)

| 条款(当前字节) | 动作 | 预估节省 | 依据 |
|---|---|---|---|
| §18 防重犯(12,027B) | 15 条滚动窗口每行压到"一句防重犯 + 锚点";每日归纳段移归档引用 | ~4,000B | 12 月三行 L65/L66/L67 各 600-900B,叙事可移归档 |
| §0.2 三件套(3,302B) | 根留三条 + 进度文件 + timeout + 指针;细节移 governance §11 | ~2,000B | 与 governance §11 重复 |
| §5.4 测试基准(3,542B) | ⑥的 18 处登记点清单改指针(已在 `v115-new14-baseline-alignment-audit.md`) | ~900B | 清单是审计文档内容,不是每会话必读 |
| §5.6 峰谷定价(1,326B) | 根留"高峰不用/要拍板",定价细节移成本文档 | ~800B | 外部定价是项目类,需复核后再定 |
| §8 推送(3,818B) | L66 bullet 压成一行 + 锚点 | ~800B | 事故链在归档 L66 |
| §6 中文口语(2,370B) | 压缩 4 条示例 | ~500B | 核心判据"外行能否读懂"保留 |
| §5.7 三件套(3,598B) | 压缩⑤举例 | ~400B | ①~④ 不动 |
| §8.1 派单锚点(394B) | 退役并入 §0.2/governance §16 | 394B | 全文已在 governance |
| §23.12 + §23.12-1(726B) | 合并为一节 | ~300B | 同一任务状态主题 |
| **合计** | | **~10,094B(估算,未实施)** | 目标 CLAUDE.md ≤72KB(理论 68.6KB,留 Q1 新增缓冲) |

**归档口径建议(需用户拍板)**:把 `台账归档` 从"月度字节 +10% WARN"改为"append-only 台账"——月度只记录字节,不触发环比 WARN;季度只考核「新增锚点 ≤3」。依据:12 月归档增量 100.3% 来自 10 条新锚点;若为了字节预算压缩历史记录,会违反 §5.3②「核心保障」与 §25「删除前必备份」。这不是放水,而是把"活规范预算"和"历史台账"分开管;活规范仍受 +10% 硬约束。

## 3. Memory 周 review(§19)

> memory 目录不在 git;本节只给建议,不改任何 memory 文件。数据源:`~/.claude/projects/-Users-linhuichen-code-trade/memory/`。

### 3.1 C 类:机检结果(先给硬数字)

| 检查项 | 结果 | 证据 |
|---|---|---|
| MEMORY.md 索引链接 | 254 条,唯一 254;死链 **0** | 脚本解析 `](*.md)` + `os.path.exists` |
| 主题文件 | 272 个(不含 MEMORY.md / 4 个 `.bak-*`),合计 612,339B | `find` + `os.path.getsize` |
| 孤儿(索引无) | **18** = 设计内 15 + 意外 3 | 同上 |
| 设计内 15 | 2026-09-27 审计「甲类已升格」,故意不补索引 | `memory-orphan-audit-20260927.md` 第 11-27 行 |
| 意外 3 | `session-intraday-trade90`(审计称已补索引,现又缺)、`opencode-cache-think-findings`、`sim-loss-mining-combo-race-20260822` | 当前索引无这三个文件名 |
| memory 内部死链 | 0(唯一 `x.md` 是 `memory-index-compression-20260927.md:32` 的示例占位,不是真链接) | grep 上下文 |
| MEMORY.md 体量 | 26,072B / 100 行 | `wc` |
| 备份 | 4 个 `MEMORY.md.bak-*`,合计 105,006B;`_archive-20260927` 15 文件 60KB | `ls` + `du` |

**结论**:索引层是健康的(0 死链);问题在"孤儿口径"——15 条设计内孤儿会让任何"孤儿=0"的自动检查永远失败,建议把检查分成「设计内豁免名单」与「真孤儿」两档,否则下次审计还会把 15 条当异常重报。

### 3.2 A 类:过时/被证伪(7 条,逐条实测)

| # | 文件 | 记忆里的说法 | 实测证据 | 建议 |
|---|---|---|---|---|
| A1 | `staticdata-old-mirror-keep-decision.md` | "当前归档 7.2G,2026-12-07 到期处理" | `du -sh ~/code/trade-data-signal-staticdata-archive-20261130` = **13G**;今天 12-26,已过处置日 19 天 | 按 §25 先验 R2 可恢复,再请用户拍板删/续;同时更新字节数 |
| A2 | `optimization-followup-inspection.md` | "每天 18:05 cron,关键验证点 8/17 周一盘后" | 文件自 2026-08-15 起 133 天未更新;8/17 已过 4 个多月;cron 本身标注 7 天过期 | 退役或归档;`docs/optimization-followup-inspection.md` 留作历史 |
| A3 | `fund-nav-bucket-p3-followups.md` | "P3 #1 旧 per-code 文件清理,约 10-07~10-14 再删;前端回退双读可一并下线" | `static-site/app.js:10433/29290/29467` 注释:"旧 fund_nav/ per-code 前缀已下线(2026-10-13),前端不再拉取" | 更新 P3 #1 为已完成;保留 #2 桶 404 TTL、#3 LRU 两条未闭环项 |
| A4 | `deploy-pull-main-touches-source-mtime.md` | "根治方向(待实施):校验3 改内容 hash" | `scripts/check_version_consistency.py:20-24`:B2 2026-08-18 已升级为"从 git HEAD 源重建 min 比对",不再是 mtime | 删"待实施"段,改为"已于 8-18 根治" |
| A5 | `session-intraday-trade90.md` | "deploy 中,待 §0 三查"(2026-09-09) | `git merge-base --is-ancestor 0d95a667c main` 与 `3e13937f6` 均通过(已入 main) | 一次性会话状态,归档;不要再当"在跑任务"召回 |
| A6 | `sim-loss-mining-combo-race-20260822.md` | "A/B/C 理论值待用户校验"(2026-08-23) | `docs/kelly/analysis/mine23-24-review-20260823.md` 已在,后续结论以 mine24 为准;该文件是会话交接 | 归档;保留"权威数字以 mine24_compare.json 为准"一句到凯利口径文档 |
| A7 | `codex-review-mandatory-post-v116.md` | 文件名写 "mandatory"(必过外审) | frontmatter `name: codex-external-review-user-initiated`;正文第 11 行"外审不再默认发起";§23.14 用户点名制 | 改名 `codex-external-review-user-initiated.md` 并改索引链接;文件名与内容必须一致 |

> 另有 1 条 `opencode-cache-think-findings.md`:内容自述"现网端点 = Aliyun MaaS,opencode 非现网"(第 11 行),属**历史链路**;行为层结论(compact/落盘/子 agent 只回结论)仍有效,已并入 §5.5。建议归档,不按 A 类"错事实"处理。

### 3.3 B 类:重复/可合并(7 簇,25 文件)

> 先给机检:272 个文件两两 Jaccard 相似度,≥0.5 的 **0 对**。所以 B 类不是"内容抄袭",而是"同族多文件、召回入口分散";合并依据是主题同族 + 索引同一行。

| 簇 | 文件 | 合并建议 |
|---|---|---|
| B1 agent 判活/状态 | `agent-silent-death-pgrep-unreliable`(10.4KB)、`agent-status-verify-before-report`、`agent-dispatch-verify-started`、`agent-zombie-parked-background-child`(5.3KB)、`subagent-timer-not-reliable` | 合成一篇「agent 判活与状态」:在册 + 转录 mtime + 进度文件 + pgrep 不可靠 + 停放机制 |
| B2 worktree 并发 | `concurrent-implementers-worktree-isolation`(8.5KB)、`resume-agent-worktree-collision`、`worktree-implementer-commit-verification`、`resume-same-task-reuse-branch` | 合成一篇「worktree 派单/续跑」:隔离、占死分支、commit 验证、续跑同分支 |
| B3 生产隔离测试 | `notify-script-selftest-must-stub`、`probe-harness-must-not-exec-prod-scripts`、`agent-test-prod-write-guard` | 合成一篇「自测/探针不得碰生产」:打桩、static-only、生产写入 guard |
| B4 memory 元治理 | `memory-orphan-audit-20260927`(10.1KB)、`memory-weekly-review-20260927`(7.2KB)、`memory-index-compression-20260927`(5.7KB) | 合成一篇「2026-09 memory 治理记录」;以后同类一次性报告进 docs/ops,不占 memory 索引 |
| B5 R2 备份/lifecycle | `r2-backup-bucket-second-account`(6.2KB)、`r2-large-json-backup-never-complete`、`r2-lifecycle-age-based-existing-objects` | 合成一篇「R2 备份桶与 lifecycle」;与 `backup-architecture-4-layers` 互链 |
| B6 codex 外审 | `codex-ref-channel-status-atomic`、`codex-openrouter-402-credit-check`、`codex-review-mandatory-post-v116` | 合成一篇「codex 外审三件」:ref 通道/402/点名制;顺带修 A7 文件名 |
| B7 主控纪律 | `main-controller-no-edit`、`main-controller-ran-verification-hands-on`、`main-controller-async-dispatch`、`main-controller-dispatch-loop-discipline` | 这 4 条已分别升格 §0.1/§0.3;建议降为「§0.1/§0.3 触发词指针」,不再各存一篇 |

### 3.4 D 类:应下沉/已升格

**D1 已升格 15 条(设计内孤儿,内容已在 CLAUDE.md/skill)**:`asset-version-cache-busting`、`appjs-em-dash-edit`、`complex-table-explanation-style`、`data-consistency-iron-rule`、`export-output-path-sync`、`feishu-hooks-zero-cost`、`optimization-core-preservation`、`perf-opt-model-params-first`、`production-stability-p0`、`reduce-token-waste-behaviors`、`reply-colloquial-chinese`、`research-archive-immediately-categorize`、`self-growth-mechanism`、`tasks-state-log-unmanaged-gap`、`version-feature-freeze-contract`(依据:`memory-orphan-audit-20260927.md` 第 11-27 行逐条"升格到")。**建议**:统一移入 `_archive-20261226/`(可逆移动,不删),从此孤儿检查只看"真孤儿"。

**D2 已在 docs 有承载(建议 memory 降为指针/退役)**:
- `weekly-review-sink-stable-rules` → `docs/main-governance.md` §19(周 review 下沉检查)。
- `kelly-operability-20x-principal` → `docs/PARAMS.md` + `docs/explain-1to1-inventory.md`(20 倍本金口径)。
- `daily-brief-range-degrade-contract` → `docs/daily-brief-range-prediction-spec.md`(range 降级契约)。
- `intraday-snapshot-schedule` → `docs/intraday-self-heal-plan.md`(午休停请求等)。
- `public-fund-fresh-gate` → `docs/data-dictionary.md`(`report_date` 字段);采集前闸门规则是否完整覆盖,**未验证**,需核对后再退役。

**D3 尚未见专门文档承载(建议下沉)**:
- `benchmark-pathlist-representativeness`:`grep -rIl '基准样本' docs` = 0 命中 → 建议写进 `docs/kelly/analysis/README.md` 或方法论文档。
- `stats-caliber-vs-implementation-caliber`:docs 只有零散"统计口径"提及,无专门篇 → 建议并入凯利口径文档。
- `user-risk-preference-stability-first`:产品排序偏好,建议写进 `docs/PRD.md`/凯利页文案说明;本次未核 docs 覆盖,标"未验证"。

### 3.5 memory 建议动作(不改文件,只列)

1. **先处置 A1**:staticdata 13G 归档已过 12-07,按 §25 验 R2 可恢复 → 请用户拍板删/续;这是唯一有磁盘成本和不可逆风险的一项。
2. **A2/A5/A6 归档**:`optimization-followup-inspection`、`session-intraday-trade90`、`sim-loss-mining-combo-race-20260822` 移入 `_archive-20261226/`(可逆)。
3. **A3/A4/A7 更新**:fund-nav P3 #1 标完成;deploy-pull 删"待实施";codex 文件改名 + 索引链接同步。
4. **C 类真孤儿 3 条**:`session-intraday-trade90` 走归档;`opencode-cache-think-findings` 走归档(内容已进 §5.5);`sim-loss-mining` 走归档。修完后孤儿只剩设计内 15 条,再把这 15 条移入归档目录,孤儿归零。
5. **B 类按簇合并**(建议下一轮 memory review 一次做 3 簇,不要一次全动,防索引大改)。
6. **D 类**:D1 移档;D2 逐条核对 docs 后退役/降指针;D3 补文档。

## 4. 年度结论与 2027-Q1 前该做的事

**年度结论(一段话)**:2026 年治理体系完成了"从人治到机制"的骨架:台账 98 条 `check_ledger` 15 项 PASS、CI 挂 `check_ledger`(`.github/workflows/ci.yml:186`)、`main-merge` 有四态 ref 对账/自更新 sha/超时审计三道闸、§5.3.1 的三样 + 季度退役 + 体量脚本已接管;memory 索引 254 链接 0 死链。但 Q4 出现"建设季反弹":单季锚点 +21(上限 3 的 7 倍),CLAUDE.md 单月 +10.5%、归档 +17.5%,增量高度集中在 12 月的 L62/L63/L65/L66/L67;同时 7 条 memory 事实已过时、3 条意外孤儿、1 个 13G 归档过了处置日。整体判**黄灯**:机制健康、执行有账、增量失控;2027-Q1 必须做减法。

**2027-Q1 前 5 件事(按优先级)**:
1. **执行退役/合并**:4 退役 + 28 重写/合并(§1.4);Q1 新条款"一进一出",季度净增 ≤3;先做 L18+L25、L37+L38、L51+L52+L59、L54+L55、L61+L66 五组合并。
2. **压体量**:按 §2.4 的 9 条处置,把 CLAUDE.md 从 78,673B 压到 ≤72KB;归档改"append-only 台账"口径(需用户拍板);`--backfill` 在 12-31 后补钉 2026-12 行,别让预算账断月。
3. **补机检**:至少补 4 个闸门——L60 dedup 用例、L65 成交价∈bar 区间、L61/L66 云上 branch/HEAD 断言、L67 cron 目的校验;机检覆盖从 6/98 提到 ≥10/98。
4. **清 memory**:先处置 A1(13G 归档),再 A2/A5/A6 归档、A3/A4/A7 更新、3 条真孤儿归档、15 条已升格移档;B 类先合并 3 簇;D 类按 §3.4 下沉/退役。
5. **复核外部事实**:E05(90s deploy)、§5.6(DeepSeek 峰谷定价)、E18(TaskCompleted hook)三项在 Q1 复核一次;v1.1.20 是当前最新 tag(2026-10-17),若 Q1 动 AI 推荐/降亏核心,按 §5.4⑥ 发中间版本。

## 附录 A:复现命令(全部只读)

```bash
# 台账机检(15 项 PASS / 0 FAIL;G 维 INFO 35 条未认领)
python3 scripts/check_ledger.py

# 体量检查(JSON 最新 2026-11;WARN 3)
python3 scripts/gen_governance_size_report.py --check

# 当前活字节(2026-12-26)
wc -c CLAUDE.md docs/main-governance.md docs/archive/CLAUDE-errors-2026-08.md \
  .claude/skills/role-implementer/SKILL.md .claude/skills/role-reviewer/SKILL.md \
  .claude/skills/role-tester/SKILL.md .claude/skills/role-researcher/SKILL.md \
  .claude/skills/role-mech-runner/SKILL.md \
  ~/.claude/projects/-Users-linhuichen-code-trade/memory/MEMORY.md

# 11 月基线(对比)
git show 8118feef:CLAUDE.md | wc -c
git show 8118feef:docs/archive/CLAUDE-errors-2026-08.md | wc -c

# memory 索引/孤儿(脚本见 memory-orphan-audit-20260927.md §5)
# 结果:254 链接 / 0 死链 / 18 孤儿(15 设计内 + 3 意外)

# memory 体量
find ~/.claude/projects/-Users-linhuichen-code-trade/memory -maxdepth 1 -name '*.md' \
  ! -name 'MEMORY.md' ! -name 'MEMORY.md.bak-*' | wc -l   # 272
du -sh ~/.claude/projects/-Users-linhuichen-code-trade/memory  # 1.3M

# 过期待办实测
du -sh ~/code/trade-data-signal-staticdata-archive-20261130   # 13G
git tag -l 'v1.1.*' | sort -V | tail -3                       # v1.1.20
git merge-base --is-ancestor 0d95a667c main && echo in-main
grep -n '2026-10-13' static-site/app.js | head -3             # fund_nav 回退已下线
grep -n 'B2, 2026-08-18' scripts/check_version_consistency.py  # mtime -> HEAD 重建

# 机检闸门存在性
ls -l scripts/systemd_timeout_gradient_audit.py scripts/agent_dispatch_cron_reminder.py
grep -n 'systemd_timeout_gradient_audit' scripts/main-merge.sh
grep -n 'registry_services' ops/monitoring/tests/smoke_local.py
grep -n 'check_ledger' .github/workflows/ci.yml
grep -n '3.5 feat 本地 ref\|自更新检测' scripts/main-merge.sh
```

## 附录 B:检查维度完成度

| 维度 | 完成情况 | 证据位置 |
|---|---|---|
| 条款全集 | 根 47 + 锚点 98 = 145,无遗漏 | §1.2/§1.3;`grep -c` |
| 三档分类 | 挂具 14 / 项目 56 / 方法论 75 | §1.2/§1.3 表 |
| 三选一 | 退役 4 / 重写 28 / 保留 113 | §1.4 |
| 重点条款 | L55/L59/L52/L60/L61/L65/L67 逐条 | §1.5 |
| 体量 | 5 对象 × 2 时点 + 逐节增长归因 | §2.2/§2.3 |
| memory | A 7 / B 7 簇 / C 18 孤儿 / D 23 条 | §3.1-§3.4 |
| 机检 | 6 条带闸门名 + 92 条纪律;闸门存在性抽验 | §0、附录 A |
| 诚实标注 | 未验证项:DeepSeek 现价、E05 90s、R2 旧 per-code 对象是否真删、部分 D 类 docs 覆盖 | §2.1/§3.4/§4 |
