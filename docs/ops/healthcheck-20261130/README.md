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

## 六、收尾状态(2026-12-01 03:00,主控收口)

> §三/§四 表格是 11-30 12:10 的快照;**最终状态以本段为准**。每条都带可复核依据。

### 6.1 三批修复全部合入 main

证据来源:`git log --first-parent origin/main`(11-30 深夜 ~ 12-01 凌晨连续合并记录)。

| 批次 | 覆盖项 | 合并证据 |
|---|---|---|
| 第一批 #1-#7 | fe-err 注入/日检恢复、引导文档基准、公募 Q3 补采、备份销账 P1-P4、critical 恢复闭环、摘要分片标注 | 告警三合一 batch1 分支 + `e5ead0ca7` + `90f9bdbd9` |
| 第二批 #8-#20 | overfit R2 解耦、fund-nav 重试、s 站压缩、requirements 补全、ci-gate、.py 棘轮、告警量治理、首屏 echarts、95MB 回退、季报检测、mootdx 切源、公募日更解耦、stale 超时 | 集成分支 `feat/integration-20261130`(`4a60b4214`)逐支合并 |
| 第三批(部分) | O-2 文档闸门扩基准、D P3-1/P3-2/P3-3/P3-4、E P3-5/P3-6、A P3 告警噪声、B P2-2 verify 口径、C P3-3 R2 净值账目 | 组 B/C/D/E/F1/F2 + `a02c138ae` |
| 专项 | FX B-120 全史修正激活、模拟交易触发器日志、staticdata 瘦身 | `13ab31a78`、`5d036d5f3`、staticdata 操作记录 |

产物在位抽查(本轮实测 `test -f`):`scripts/sim_trade_trigger.py`、`app/collector/db_common.py`、`scripts/check_fx_activation.py`、`scripts/check_requirements_imports.py`、`app/fx_contract.py`、`scripts/lib/verify_evidence.py` —— 全部 OK。

### 6.2 收口时新发现并修复:CI 真红(台账计数断言漂移)

- **现象**:11-30 23:42 合并后 CI `quality-gate-static` 第⑧步失败,4 个参数化用例全红:`scripts/tests/test_hc21_main_merge_push_gate.py::test_three_real_failures_continue_under_errexit`。
- **根因**:测试硬编码断言 `全量 60L+31E`,而台账本批新增 L61-L64 后已是 `全量 64L+31E` —— 同一事实的第二份数字漂移(L59 家族:改登记类计数后未同步独立断言面)。
- **真红判别**(L56):60L 的 `f825d7dbd` 上 4 passed;64L 的 `5dd0a474b` 上 4 failed;单独跑同样 4 failed ⇒ 非顺序依赖、非 flaky。
- **修复**(`b570c1a17`):断言改为运行期用与 `check_ledger.py` 同款正则解析台账声称数,再制造确定失配,不再复制任何具体数字。
- **审查 PASS**(reviewer 独立复跑,未采信自述):修复前 4 failed / 修复后 14 passed;变异①删 L64 锚点 → `check_ledger` FAIL + 2 failed,复绿;变异②格式改坏 → 4 参数化全红并显式报"夹具前置不成立";全量 `6033 passed, 6 skipped` 末行与实施方一致;`check_ledger` 15 项 PASS。
- **收口**:main-merge 完成,CI #1145 `success`,main 已 push、云上已同步。

### 6.3 夜间生产核验(只读,5/5 PASS)

| 项 | 实测值 |
|---|---|
| FX 四值未被回退 | cross 72.08 / fear 73.04 / high 41.4526 / low 66.1828,全 available、`_fx_activation=active`、date=20261130,与基线逐位一致 |
| 公募报告期 | `/r2/public_fund/public_fund_summary.json` report_date=20260930 |
| 8 JSON 报告期一致 | summary/holdings/industry/top20/asset_alloc/industry_fund_map/manuf_subind/sw_industry_alloc 全 = 20260930,且线上与云上源 md5 8/8 全等 |
| 三站版本串 | build_id=20261130-a675,三站逐位一致 |
| 公募导出产物 | 8 JSON 生成于 02:32(晚于 full 结束 02:13);DB MAX=20260930 |

附带发现(待核,非缺陷结论):legacy `/data/public_fund_summary.json` 仍是 20260630 旧对象;前端公募视图走 `/r2/public_fund/` 不受影响,需另核是否还有其它消费者读 `/data/` 路径。

### 6.4 剩余未做(诚实清单,不在本次收口范围)

- O-1 CI 提速(pytest 拆 shard)、O-4 云上 unit env 覆盖率机检、C P2-1 ind_turn 时序。
- 第四波杂项:collector 重复脚手架残余、旧文档死链注记、sim 弹窗陈旧断言、冻结缺失专项、告警残余恢复等(见 `docs/ops/session-20261130-summary.md` §四)。

### 6.5 12-01 早晨只读核验(6/6 PASS,2026-12-01 早晨)

| 项 | 实测值 |
|---|---|
| FX 四评分与激活 | cross_market=71.78 / fear_greed=73.0 / high_alert=41.4526 / low_alert=66.1828,全 available、is_freeze=0、`_fx_activation=active`、date=20261130;ss 与 ssd 的 `/data/overview.json` md5 均为 `ba21655338dd7da6ddffd48cfa77c299`(字节级一致) |
| as-of 与 alert 历史 | overview `collected_at=20261201 03:37:02`、date=20261130;alert.json date=20261130、`fx_contract=fx-cnh-verified-v1`;history 12 点日期降序无重复,与 low_alert_6m 对账 12/12 一致 |
| sentiment-6m 末点 | ss 与 ssd md5 均为 `1b45a46a02f52623f501bd68661ccefc`,末点 20261130(a_sentiment=84.27) |
| 三站版本串 | build_id 三站均 `20261130-a675`,index 的 meta build-id 同值 |
| 公募报告期 | `/r2/public_fund/` 8 个 JSON report_date 8/8=20260930(summary/holdings/industry/top20/asset_alloc/industry_fund_map/manuf_subind/sw_industry_alloc) |
| CI | main head `8b042d6fa`:`CI Quality Gate` success(run 46490476542)、`Deploy to GitHub Pages` success(run 46490476452);`Operations monitoring checks` 最近一次 success 在 `b570c1a17`(run 46486382733,该 head 无此 workflow 属路径触发) |

**偏差(标未验证,不阻断)**:cross_market 实测 71.78 vs 基线 72.08(-0.30)、fear_greed 73.0 vs 73.04(-0.04),high/low 与基线逐位一致。疑似夜间补数后 global 组分重算,具体成因**未验证**,待串行任务清完后派调研。

### 6.6 12-01 补合:fe-err 日报 UA 修复(昨夜集成分支漏合)

- **现象**:11-30 23:25 fe-err 日报首跑仍失败,403 Forbidden + Cloudflare `error code: 1010`;失败被「不阻塞」吞掉,exit 0、台账 0 行(假绿)。
- **根因(实测)**:Cloudflare WAF 按 User-Agent 拦截——同一 URL 同一密码,`Python-urllib/3.11` UA 返回 403/1010,浏览器 UA 返回 200 真 JSON。修复代码早在分支 `feat/feerr-ua-fix-20261130`(f523c4c68),但昨夜集成分支遗漏,未进 main。
- **修复**:`scripts/check_fe_err_stats.py` 的 `fetch_stats()` 请求头增加浏览器 User-Agent(仅 +1 行);审查 PASS,实测正负对照只差 UA 一个变量(403→200),14 个 fe_err 测试全绿。
- **合并硬约束(审查 P0)**:该分支基线落后 main 5 个 commit,同一文件 main 侧有 222 行体检修复 ⇒ **必须三方合并,禁止整文件覆盖**;合并后断言 `git diff origin/main HEAD -- scripts/check_fe_err_stats.py` 仅 +1 行,否则 `--guard` 参数会报错并断 23:25 链路。

**待核(非本次范围)**:①`fund_nav_async_upload_fail` 仍 open(239/250 失败后 selfheal 回写 261 confirmed,但 rc=1 未闭环);②`deploy_check_version_fail` 为台账历史首次(21:30 部署被版本一致性校验真实阻断),需回核后续部署是否已补齐。
> 以上两项已于 12-01 上午核清,见 6.7。

### 6.7 12-01 上午三笔遗留核验(只读,2 项已定性/1 项待修)

| 事 | 结论 | 关键证据 |
|---|---|---|
| cross_market 71.78 vs 基线 72.08(-0.30)/fear_greed 73.0 vs 73.04 | **成因已验证:夜间自愈重算,非数据回退** | 自愈审计 02:22/02:52/03:22 三次判 log_anomaly 重跑 backfill_evening;三次备份快照 cross=72.08(21:40)→71.88(02:27)→71.78(02:57),对应 global 分组 53.62→52.58→52.06;其余 8 组(a_width/a_fund/a_sentiment/hk/lhb/unlock/ipo/cov)三轮逐位不变;daily_metric 中 global 组 6 个源指标(gold/oil/wti_oil/comex_silver/cn10y/brent)updated_at 被改写为 12-01 03:22–03:24;fear=8 项等权均值,Δ=-0.30/8≈-0.04 算术自洽。**单指标级归因未验证**(daily_metric 无历史表、WAL 0 字节,旧值已覆盖) |
| fund_nav_async_upload_fail(台账仍 open) | **数据已实际恢复,台账未销账** | 日志 6906 行“上传完成 239/250”、6908 行 11 个失败桶、6911 行 rc=1;6933 行 recover-protected rc=0、6943 行“256 个桶回写 state”、6944 行“恢复后 {"confirmed": 261}”;journal 11-30 全部 256 桶 confirmed=True;state count=256、reconcile_source=recover-protected。**根因**:最终确认状态已全覆盖,但主链仍按 rc=1 走失败分支,不发恢复通知⇒台账无闭合记录 |
| deploy_check_version_fail(台账历史首次) | **并发部署瞬时误报,已被后续部署补齐** | 失败明细 deploy_20261130_2130.log:736-741(min 与 HEAD 重建比对不一致,head=4b070977a);同时 21:20 那路部署 21:44 仍在跑、21:34 那路重写了 app.min.js.gz ⇒ 检查窗口被并发改写;此后 22:36、12-01 02:04/02:11/02:28/02:58/03:28/05:00 全部“版本一致性校验通过”;线上三站 build_id=20261130-a675、CACHE_VERSION=v6-20261130-a675、首页引用同版本串 |

**处置**:fund_nav 告警闭环缺陷按「该修的都修」立项修复(分支 feat/fund-nav-ack-close-20261201,判据:最终 confirmed 覆盖全集⇒rc=0 并发恢复通知;仍有未确认⇒rc=1 不变);另两项无需改动,仅记录。cross_market 的 post-17:50 再漂移风险属推断未实测,留观察。