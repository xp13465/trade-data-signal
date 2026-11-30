# 全系统体检(2026-11-30)

> 用户要求:全面体检,问题/优化/建议都要,事实数据论证。五个并行调研 agent 分工,各域报告在本目录;每条结论带命令+数字/行号/日志原文,各域「查了没问题」项合计 44 条(证明覆盖面)。
> 本 README = 汇总 + 修复状态表(修复完成后更新「状态」列)。

## 一、结论速览

- **P0:无。** 未发现「生产已坏且完全无告警覆盖」或「数据断供」的链路。生产基线健康:51 个 timer 全在跑、78 天 0 次漏跑、关键产物到 11-27、多展示位/R2 一致性抽查全过、三站版本串逐位一致、console 哨兵 0 违规 0 pageerror、降级链路(ssd)实测 14/14 可用。
- 跨域去重后 **7 组真问题**(G1-G7),另有单域 P1 级发现 4 条。
- 优化项一批(CI 提速、文档闸门扩基准、.py 棘轮、死产物清理等),见「第三批」。

## 二、各域报告索引

| 域 | 报告 | 核心发现 |
|---|---|---|
| A 数据管道与定时任务 | [a-data-pipeline.md](a-data-pipeline.md) | P1:R2 发布链两处长期失败(overfit 12 天失败 10 次、fund-nav 异步上传连续 4 天 critical) |
| B 告警与监控 | [b-alerts.md](b-alerts.md) | P1:告警量超标(30 天 272 条 critical)、前端错误监控未生效、critical 无恢复闭环、preupload 永久红、overfit 连续失败 |
| C 数据质量与一致性 | [c-data-quality.md](c-data-quality.md) | P1:公募持仓/资产配置停在 2026Q2,Q3 源侧实测可取 3088 行却未采,每日空转 15 分钟 |
| D 前端性能与线上 | [d-frontend.md](d-frontend.md) | P1:s 备站全站零压缩(首屏 1.72MB,主站 3.46 倍);#327 前端错误日报 30 天 0 次成功 |
| E 代码库健康与遗留债 | [e-codebase.md](e-codebase.md) | P1:子 agent 引导文档基准过时(v1.1.0,v1.1.7);P2:requirements 装不全、CI 发布跳过率 2/19 天、.py 路径无棘轮、测试盲区 15/84 |

## 三、跨域同源归一(去重后 7 组)

| 组 | 问题 | 命中域 | 状态 |
|---|---|---|---|
| G1 | 前端运行时错误监控 30 天 0 成功(前 20 天 `NOW_STR` 未定义、后 10 天缺 `ERR_STATS_ADMIN_PWD` 跳过;pageerror 生产零告警) | B+D | 第一批 #1 修复中 |
| G2 | overfit-monitor 单元 12 交易日 10 次失败(R2 protected-versions 备份 readback 空/SHA 不匹配;主数据靠 deploy 补传不缺) | A+B | 第二批待修 |
| G3 | preupload 备份护栏永久红(6 条历史事件无核销出口) | B+销账调研 | 实施中(feat/backup-ledger-fix-20261130) |
| G4 | R2 上传 429/408 不重试 | 销账调研 | 同上 |
| G5 | fund-nav 异步上传反复 critical(4 天连续,failed bucket 当晚自愈) | A | 第二批待修 |
| G6 | 信号冻结缺失事件数量在增长(15→33→34) | A+B | csi_000813 只占 1 条;其余待专项 |
| G7 | 告警量超标(272 条 critical/30 天,14/30 天超 ≤3 条/天预算) | B | 第一批 #6+#7 部分治理 |

## 四、修复批次与状态

### 第一批(低成本高收益,本次执行)

| # | 项 | 对应组 | 修复方式 | 状态(2026-11-30 12:10) |
|---|---|---|---|---|
| 1 | fe-err 注入 secret + 缺配置静默守卫(连续跳过≥2 天告警) | G1 | 云上 .env 配 `ERR_STATS_ADMIN_PWD`(与 worker FEEDBACK_ADMIN_PASSWORD 同源)+ schedule_monitor 跳过分支加告警 | **代码完成+审查 PASS/复验 PASS**(顺带修存量 P0:severe 调 notify 用了不存在的 --subject,告警永远发不出+台账假绿;F0+F1-F7 已修),待 15:50 后窗口合并;**secret 值待用户提供**(CF secret 不可读回,操作方案见报告,含备份/cmp 验证/回滚) |
| 2 | 前端错误日检恢复(与 #1 同一链) | G1 | 同 #1 | 随 #1(同上) |
| 3 | 子 agent 引导文档基准过时 | E P1-1 | `docs/agent-quickstart.md:7,:252` 改为「基准以 memory 为准」 | **已完成**(370f6bec4,零残留;O-2 闸门规则留第二批) |
| 4 | 公募 Q3 持仓补采 | C P1-1 | `_latest_report_dates` 支持季末;修后重跑 quarterly 补 20260930 | **已完成并上 main**(90f9bdbd9,云上已同步):三表 MAX=20260930(holding 3088/asset 974/portfolio 9565/988),每日 15 分钟空转消除;合并后 CI 红已修(ci-red 005f4b3c8,CI #1130 绿);**待 16:20 导出后核**:summary report_date=20260930、sw 同季、轮动图末点 fund_count≈980/制造业≈51.07 |
| 5 | 备份护栏销账 P1-P4 | G3+G4 | upload_r2 429/408 重试 + 消息前置 + ack/TTL + 6 条历史 ack | **已完成**:上 main(e5ead0ca7)+ 云上 ack 初始化(6 条核销)+ 周期日志 `PREUPLOAD_OK` 实测 |
| 6 | critical 恢复通知并入日摘要 | B P1-3 | notify `--recover-key` + 12 键生产者接线,恢复走摘要吸收不新增邮件 | **代码完成+审查 PASS/复验 PASS**,待 15:50 后窗口合并 |
| 7 | 摘要重复推送去重 | B P2-4 | **前提推翻**:11 对「重复」实为长摘要飞书分片;台账加 `part=i/n` 消除审计歧义(投递行为未改) | **已完成**(同上分支),审查 PASS,待合并 |

### 第一批补充说明(执行中新增/纠正)

- **#12 ci-gate 发现窗口(E P2-2)提前修完**:2026-11-30 第 4 次实例(csi 合并时 Pages 部署被跳过)→ discovery 120→300s + 失败诊断 + 重试一次;**已上 main(7bfff3b0),CI 绿**。
- **公募合并后 CI 红已修**:CI(Ubuntu,空 akshare 桩)下新测试 `test_fetch_fund_industry_alloc_rejects_bad_report_date` 因测试只打 safe_call 桩未补 `pf.ak` 属性而挂(本机真库假绿,同类先例 test_251/252 已踩过)→ 修测试打桩,**CI #1130 实跑绿**。
- **审查纠正两条原体检结论**:①B 域 P2-4「摘要重复推送」→ 实为分片假象(见 #7);②公募实施报告「公共库备份缺口」→ 不实,`upload_r2.py` upload-db 已含 public_fund,11-29 日志四库全覆盖 rc=0。
- **新增发现(待排期)**:公募报告期「双源」(7 JSON 走日历 / sw 档走 DB MAX,季末+22 天边界可同卡不同季,审查 P1-2);前端 sw 档公示硬编码「覆盖约42%」而 Q3 实 38.79%(§21 待同步);portfolio_hold/industry 未纳入新鲜度闸门(P2-4)。

### 第二批(根因治理,1-2 周)

| # | 项 | 修复方式 | 预期 |
|---|---|---|---|
| 8 | G2 overfit R2 readback | 主文件发布与受保护备份解耦,备份失败只告警不阻断 | 失败 10/12→0;备份成功率 17%→95%;每晚省 8-14min |
| 9 | G5 fund-nav 异步上传 | 失败并轮重试一次再告警;失败桶落盘次日优先补传 | critical 4 天连发→0~1/周 |
| 10 | D P1-1 s 站压缩 | ①帽子云开 gzip/br ②客户端 .gz+DecompressionStream ③CF 前置 | 首屏 1.72MB→≤500KB |
| 11 | E P2-1 requirements 补全 | 按云上实装钉死 + import↔requirements 机检 | 灾难恢复可复现 |
| 12 | E P2-2 CI ci-gate 发现窗口 | discovery 120→300s/token 起计时+失败详情+自动重试 | 发布跳过 2/19→≈0 |
| 13 | E P2-3 .py 路径棘轮 | ratchet 扩 `scripts/**/*.py`,先建 PENDING_BASELINE | 防 env 丢失哑弹 |
| 14 | G7 告警量治理 | failed-units 同集合重复 critical 收进摘要;R2 上传族聚合 | 272→100~140 条/30d |
| 15 | D P2-1 首屏 echarts | 移到真正 await/延迟到 KPI 后,或改 lite SVG | 首屏 -340KB |
| 16 | D P2-3 95MB 全量回退 | 按年限回退/显式标注/恢复 .gz | 最坏 95MB→≤20MB |
| 17 | C 季报新鲜度缺口检测 | check_data_gap 加季末维度 | 漏采月级→日级检出 |
| 18 | A P2-1 mootdx 停服自动切源 | 连续失败切腾讯/新浪+baostock 限流 | 15 只失败→0 |
| 19 | A P2-2 公募日更解耦指数 | 净值成功即导出 | exit 2 归零 |
| 20 | B P2-3 stale 事件超时关闭 | N 天无观测自动关闭留痕 | active 3→1 |

### 第三批(优化,可排期)

- O-1 CI 提速:pytest 749s 拆 2 shard,workflow 827→~480s,反馈窗 15→9 分钟
- O-2 文档漂移闸门扩「基准版本号」规则(第一批 #3 一并做)
- O-4 云上 unit env 覆盖率机检(REPO 47/48、MAIN_REPO 43/48)
- C P2-1 ind_turn 31 行业 T-1 时序;P3 系列清理
- D P3-1 引导 JSON 收盘后边缘缓存(**需用户拍板新鲜度契约**)
- D P3-2 导航页缓存规则;P3-3/P3-4 死产物清理(30.9MB .gz + 68.5MB 不可达,按 §25 先备份)
- E P3-5 collector 重复脚手架;P3-6 pending 索引 634KB 瘦身
- A P3-2/P3-3/P3-4 告警噪声与磁盘; B P2-2 verify 证据口径; C P3-3 R2 净值状态账目

## 五、执行纪律

- 每项修复走 §5.7 三件套(依据+预期+证据用例)与 §5.8 六道关;改代码的派 implementer+reviewer,合并走 main-merge.sh。
- 本文件状态列由主控在每项收口时更新(完成/失败/降级),与 implementer 报告一一对应。