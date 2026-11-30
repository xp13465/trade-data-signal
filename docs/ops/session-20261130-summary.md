# 会话总结与上手索引(2026-11-29 深夜 ~ 11-30)

> 下次开工读这个 + 体检文档 docs/ops/healthcheck-20261130/README.md。

## 一、已上线(main + CI 绿,按时间)

| 时间 | 内容 | commit |
|---|---|---|
| 11-30 凌晨 | #384 批4:40 个 py 自解 env 收编(含 pick_repo._is_single_repo 调用时读 MAIN_REPO) | ee0aa3868 |
| 11-30 上午 | HOT 角标数字统一到 v1.1.7 口径 + 单一 JSON 数据源 | c88749414 |
| 11-30 上午 | csi_000813(细分化工)移出信号宇宙(双保险:enabled:false + universe_rules structural_exit + 五面对称机检 + F1-F4 返修) | dce3a4702 |
| 11-30 上午 | 备份销账 P1-P4(429/408 重试 + 消息前置 + ack/TTL + 6 条历史核销,云上周期日志已 `PREUPLOAD_OK`) | e5ead0ca7 |
| 11-30 中午 | ci-gate discovery 修复(120→300s+诊断+重试,今天第 4 次实例) | 7bfff3b0 |
| 11-30 中午 | 公募 Q3 补采(三表 20260930,空转消除)+ CI 红修复(akshare 空桩测试) | 90f9bdbd9 / 005f4b3c8 |
| 11-30 下午 | 引导文档基准修正(v1.1.0→指针式) | 7b4652681 |
| 11-30 下午 | 体检文档落档(五域报告+汇总+状态表) | feat/docs-healthcheck-20261130(待最终合并) |

## 二、进行中(第二批 6 组 + 第三批 6 组 + HOT 产物链 + fe-err UA 修复)

| 组 | 内容 | 分支 | 进度文件 |
|---|---|---|---|
| b2-3 | overfit R2 发布解耦 | feat/overfit-r2-decouple-20261130 | /tmp/agent-progress-b2-overfit.md |
| b2-4 | fund-nav 重试+stale 超时+告警量治理 | feat/alert-upload-batch2-20261130 | /tmp/agent-progress-b2-alert.md |
| b2-5 | requirements 补全+.py 棘轮 | feat/deps-ratchet-20261130 | /tmp/agent-progress-b2-deps.md |
| b2-6 | 首屏 echarts+95MB 回退+引导缓存窗口 | feat/fe-perf-batch2-20261130 | /tmp/agent-progress-b2-fe.md |
| b2-7 | mootdx 停服自动切源 | feat/mootdx-failover-20261130 | /tmp/agent-progress-b2-mootdx.md |
| b2-8 | 公募报告期双源+42% 公示 | feat/pf-period-source-20261130 | /tmp/agent-progress-b2-pfp.md |
| b3-A | #384 批5(42 长尾+批4 遗留) | feat/384-batch5-20261130 | /tmp/agent-progress-b3-a.md |
| b3-B | 文档漂移闸门扩基准+测试盲区 | feat/docgate-tests-20261130 | /tmp/agent-progress-b3-b.md |
| b3-C | 告警噪声+数据卫生 | feat/noise-hygiene-20261130 | /tmp/agent-progress-b3-c.md |
| b3-D | 死产物+s 站客户端压缩+导航缓存 | feat/dead-assets-compress-20261130 | /tmp/agent-progress-b3-d.md |
| b3-E | verify 口径+R2 净值账目+季报检测 | feat/verify-state-gapcheck-20261130 | /tmp/agent-progress-b3-e.md |
| staticdata | .git 瘦身(§25,本机+云上+旧副本) | (不推 feat) | /tmp/agent-progress-staticdata.md |
| HOT产物链 | 权威产物落仓+source 升级 | feat/hot-metrics-artifact-20261130 | /tmp/agent-progress-hot-artifact.md |
| fe-err UA | check_fe_err_stats 补浏览器 UA(WAF 拦默认 UA) | feat/feerr-ua-fix-20261130 | /tmp/agent-progress-feerr-ua.md |

**巡检 cron**:0f4c57ee(收尾:15:50 告警三合一合并/16:20 公募观察/文档)、6d8a9a97(第二批八组)、9306c76c(第三批+staticdata)。

## 三、待拍板(FX 恢复工程·阶段二,等用户)

已给用户「修正前账单」(/tmp/fx-b-impact-bill-20261130.md,451 行)+ 9 项建议(范围 B-120/信号改写/回填全量/阈值接受/公告要/恢复统计等)。用户回复「全按建议」或指定改动后:
1. 派 implementer 做阶段二(激活变更:代码 ~25 点、1.9 万行重算、6 区间 JSON 重导出、v1.1.22、公示、部署)
2. 按账单 §5.3 观察锚点验收 + 2 交易日观察

## 四、待办(不需要拍板,排期即可)

- 第四波杂项:collector 六份重复脚手架、pending 索引 634KB 瘦身、旧文档死链注记、sim 弹窗陈旧断言、冻结缺失 34 条增长专项、告警残余(kelly/overfit_high 恢复)、csi 审残余 2 条、销账审 3 低危
- 观察锚点:①16:20 公募导出后核 report_date=20260930/sw 同季/轮动图末点 980/51.07 ②明早告警对比(csi 移出后 frozen_missing 应下降)③csi/FX 生效后 2 交易日:signal_intraday_log 无 csi 新行、冻结缺失归零
- csi 合并后历史 signal_daily -133 行消失属预期(history_audit 会出一次提示/极端叠加可能一次 critical,知情)

## 五、要配合的 2 件(用户侧)

1. FX 9 项拍板(见三)
2. (CF secret 已解决:密码已存云上 .env + ~/.config/trade/secrets.env,memory `cf-feerr-secret-location`)

## 六、经验教训(本会话)

- **L61**:agent 在云上跑未合并分支切 detached → main-merge 云上同步失败(2 次)。防:任务书写收工恢复 main+HEAD 核对;合并前 ssh 核 branch。
- **L62**:拍板建议用预估对抗「更正确方案」被用户打回(要实测账单)。防:改历史/口径类拍板必须先出影响面实测账单,纯预估只作风险提示。
- 详见 memory:`cloud-detached-by-agent-restore-main`、`ci-red-repro-method`、`cf-waf-default-ua-403`、`decide-impact-bill-over-estimate`、`cf-feerr-secret-location`。

## 七、关键文档路径

- 体检:docs/ops/healthcheck-20261130/(README=汇总+状态表)
- 体检状态回填:feat/docs-healthcheck-20261130(2 commit,待合并)
- FX 阶段一/账单:/tmp/batch2-fx-report-20261130.md、/tmp/fx-b-impact-bill-20261130.md、产物 /tmp/fx-replay-20261130/
- HOT 产物链:/tmp/hot-metrics-repro-20261130/(待落仓 docs/kelly/analysis/)
- 销账/ack:docs/ops/preupload-backup-ack-seed-20261130.json
- 云端:auth key ~/tdsignal.pem;备份 D=/home/ubuntu/code/trade-data,C=/home/ubuntu/code/trade-data-signal