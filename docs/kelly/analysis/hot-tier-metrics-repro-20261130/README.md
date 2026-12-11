# HOT 档(a9/b9)11-19 口径产物链(2026-11-30)

> 用途:`static-site/hot-tier-metrics.json` 的「产物链」落点。HOT 卡片展示的权威数字(101,467 / +7,494 / -13,633 等)从此有可追溯的产物 + 可重跑的复现脚本 + 逐位对账结论,不再只写「产物已失」。
> 来源:2026-11-30 组 2 只读调研(权威报告 `/tmp/batch2-hot-report-20261130.md`),原始产物目录 `/tmp/hot-metrics-repro-20261130/`。

## 一句话结论

对账 = **一致(可复现)**。11-22 原始运行可从会话转录逐字恢复(报告 + 计算脚本),今日在云上权威数据上重放:**2011-2025 逐年逐位 0 差异、最大回撤逐位一致**;唯一残差 = 2026 年 8 笔未平仓的估值时点差 **+1,382.50 元(a9 1.36% / b9 1.46%)**。**公示数字不改**,残差如实保留。

## 文件清单(文件名保持原样)

| 文件 | 角色 |
|---|---|
| `hot_metrics_authoritative_artifact.json` | **权威产物(主)**:发布值/重放值/差/逐年/全矩阵/稳定性/复现命令/证据链。`hot-tier-metrics.json.source.artifact` 指向本文件。 |
| `hot_metrics_authoritative_matrix.json` | 全矩阵原始结果(K1/K2 × 费前/费后 × 全史/近1年) |
| `hot_tier_metrics_recon1119.json` | 原 11-22 脚本复算输出(六值 + 逐年) |
| `hot-tier-research-report-20261122.md` | 从会话转录恢复的 **原 2026-11-22 报告全文**(275 行) |
| `hot_tier_compute_20261122.py` | 从会话转录恢复的 **原 2026-11-22 计算脚本**(156 行) |
| `build_recon_1119.py` | 复现①:把云上最新 trades 重建为 11-19 等效输入 |
| `hot_tier_compute_recon1119.py` | 复现②:原 11-22 脚本复算(六值 + 逐年) |
| `hot_metrics_matrix.py` | 复现③:全矩阵穷举 |
| `hot_tier_compute_recon1119.log` / `hot_metrics_matrix.log` | 上述②③的运行日志(结果打印,证据留痕) |

## 证据链(原始运行并非不可恢复)

| 证据 | 位置 |
|---|---|
| 2026-11-22 07:33 子 agent 完成通知(各档效果表) | 主会话转录 `~/.claude/projects/-Users-linhuichen-code-trade/d08c47ab-19eb-44fb-85c4-4b62d4809072.jsonl` **L111810** |
| 主控给用户拍板的原话(S06 124,466 / A 101,467 / B 94,500 / NEW14 102,190) | 同上 **L111842** |
| 子 agent 全过程(计算脚本 heredoc、数据拉取、结果、报告 heredoc) | `.../subagents/agent-ae2432754923b190c.jsonl` **L227 / L421-469 / L470** |

## 口径(与公示一致)

- **档位**:a9(A 进攻王)/ b9(B 均衡卡),静态键集,不依赖 S06。
- **模式/资金**:mode A(固定持有 10 天)· K=1(每日资金池 1 万等分,每天只买排序最优 1 笔)· 全史 + 近 1 年(20251119 起)。
- **费率(关键歧义澄清)**:**sim_core `FP_DEF` = 佣金万3/最低5元/滑点千1/过户万0.1(仅沪)/卖出印花万5**,即原报告所称「etf_def 费后补位口径」;**不是** lab.js 的 etf_def 档(该档印花=0,两者差约 1.5-1.8 万)。全矩阵中的发布口径记作 `sim_stamp5`。
- **数据**:云上权威 `signal_kelly_trades.json`(2026-11-30 07:13,95,002,864 B,md5 `4c72b17a927a4cd633028e7afbb2010e`),信号截止 20261119;未平仓按 20261119 `accum_nav` 估值。重建池 8,068 笔 = 原线上文件池 8,068(逐位同数)。
- **引擎**:mine24(`sim_core.calc_row` + `mine21_bigtour.build_rules` + `mine22_joint.build_r2`),与生产 `loss_rules.py` 17 个 a9 键命中集逐位一致(对称差 0),非第二份实现漂移。

## 残差说明(为什么重放 ≠ 公示值)

- a9 全史:公示 101,467.00 → 重放 102,849.50(+1,382.50);a9 近1年:7,494.31 → 8,876.82(+1,382.51);最大回撤 -16,031.37 逐位一致;笔数 612 一致。
- b9 全史:94,499.80 → 95,882.30(+1,382.50);b9 近1年:6,168.12 → 7,550.62;最大回撤 -13,632.93 逐位一致;笔数 666 一致。
- 归因硬证据:2011-2025 每一年差 0.00,只有 2026 年差 +1,382.50;同一常数同时出现在 a9/b9/s06/p8/p9 所有档的净利与近1年上,且所有档回撤逐位一致。=> 差异来自所有档共同选中的**最近 8 笔未平仓**的 `current_price` 估值时点(原文件 11-19/11-20 快照 vs 今日重生成数据),**不是规则、选笔或引擎差异**。残差不抹平、不改公示数字。

## 重跑命令

> 复现脚本保留原始绝对路径:工作目录硬编码为 `/tmp/hot-metrics-repro-20261130/`,仓库根硬编码为 `/Users/linhuichen/code/trade`;重跑前先把下列输入放到该工作目录(两个大文件不入仓:约 95MB / 103MB)。

```bash
mkdir -p /tmp/hot-metrics-repro-20261130 && cd /tmp/hot-metrics-repro-20261130

# 0) 拉云上权威 trades(只读)与 S06 快照
ssh -4 -i ~/tdsignal.pem ubuntu@122.51.111.173 \
  'gzip -1 -c /home/ubuntu/code/trade-data/static-site/data/signal_kelly_trades.json' > skt_cloud.json.gz
gunzip -c skt_cloud.json.gz > skt_cloud.json
scp -4 -i ~/tdsignal.pem ubuntu@122.51.111.173:/home/ubuntu/code/trade-data/static-site/data/kelly_mode_s06_state.json kelly_mode_s06_state_cloud.json

# 1) 重建 11-19 等效输入(需云上 etf_daily 净值查询,脚本内处理)
python3 build_recon_1119.py

# 2) 原 11-22 脚本复算(六值 + 逐年)
python3 hot_tier_compute_recon1119.py

# 3) 全矩阵(K1/K2 × 费前/费后 × 全史/近1年)
python3 hot_metrics_matrix.py
```

产物对应:`hot_tier_metrics_recon1119.json`(步骤 2)、`hot_metrics_authoritative_matrix.json`(步骤 3);`hot_metrics_authoritative_artifact.json` 汇总全部对账结论。

## 消费方与维护

- 消费方:`static-site/hot-tier-metrics.json`(单一数据源,字段 `source.artifact` / `source.repro` / `source.residual`);`static-site/common.js` 模式下拉 hotTip 与 `static-site/lab.js` 组成对比卡均从其取数。
- 守卫:`scripts/tests/test_hot_tier_metrics_20261130.py` 断言 source 指向本目录产物且产物文件在场、含复现命令。
- **改任何公示数字须用户拍板**(§23.7 / JSON 头 `generated_by`);本目录只提供证据与复现,不自行改数。