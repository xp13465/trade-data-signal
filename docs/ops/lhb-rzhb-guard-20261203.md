# 龙虎榜/两融兜底轮「无变化不重复 deploy」落地报告（2026-12-03）

## 1. 依据（可修正，带锚点）

- 期货链已在 2026-12-03 落地同型守卫：`scripts/check_futures_deploy_needed.py` + `scripts/futures_backfill.sh`
  + 报告 `docs/ops/futures-fallback-skip-deploy-20261203.md`（commit `3c67ea520`，已在 main）。
- 该报告 §6「同类面清单」点名两条同模式链，**本次按用户拍板推广**：
  - `scripts/lhb_backfill.sh`（18:50 主跑 + 19:30 兜底）：采集只要 `ok > 0` 就无条件
    `app.compute.runner.run()` + `deploy.sh lhb`（现 `scripts/lhb_backfill.sh:92,103-109` 原逻辑）。
  - `scripts/rzhb_backfill.sh`（08:00，重跑/兜底同理）：只要 `has_today` 就无条件 compute + `deploy.sh rzhb`
    （原逻辑 `scripts/rzhb_backfill.sh:119,130-136`）。
- 病灶与期货 12-02 21:34 同型：兜底轮再采到同一批数据仍重跑全量 export（index 全量重算 + 全站产物），
  落进其他链的并发写窗口（turnover 21:25 写 boot/overview、fund_nav 自愈 21:27–21:32）⇒
  `track_score_map_vs_index` 校验竞态阻断（真阻断，非数据错），且纯属冗余计算。

## 2. 判据与实现

新增 `scripts/check_lhb_rzhb_deploy_needed.py`（与期货守卫同形态，复用其
`canonical_json` / `digest` / `deployed_after_write`，不写第二份哈希/状态解析实现）：

- **A 内容没变**：本次采集 + 重算后，用 export 同一套函数现算 `overview.json` 载荷
  （`queries.overview(conn, load_config())`，只读无副作用），与 `$REPO/static-site/data/overview.json`
  规范化 JSON 后 SHA-256 比对；比对前剔除**易变字段**：`collected_at`（collect_log/快照时间）、
  `collect_health`（采集健康度）、`signals_meta`（墙钟分段 a-share-close/full/evening 与 generated_at）、
  `_fx_activation`（export.write_json 注入的 env 标记，磁盘有、DB 载荷没有）。
- **为什么 overview.json 是这两条链的「同源产物」**：全仓 grep `lhb_count` / `a_fund_margin` 在
  export 产物中的消费点，唯一直接载体 = `queries.overview` 的 KPI 卡值 + 6 个月 sparkline；
  两者 `type: simple`，同时参与 `cross_market` 情绪分，分数变化同样落在 `overview.scores` / `*_6m`。
  `lhb_inst_net` 目前无下游展示位（仅采集入库）。
- **B 已成功部署**：`$REPO/data/deploy_fail_state.json` 的 `last_success_at` 不早于 overview.json 的 mtime
  （堵住「export 写完但 git push 失败」也满足 A 的洞；复用期货守卫同一函数）。
- 任何异常（载荷算不出 / 产物缺失 / 状态缺失或损坏 / 时间格式不认识）一律返回「需要 deploy」（fail-safe）。
- 接线：两条 shell 在 compute 之后、`deploy.sh` 之前调用；exit 0 → 跳过 deploy（仍照常刷新
  `schedule_stats` 并 push 统计）；exit 1 → 按原逻辑 deploy。
- 逃生开关：`LHB_DEPLOY_GUARD_DISABLE=1` / `RZHB_DEPLOY_GUARD_DISABLE=1` 强制走原逻辑。

## 3. 证据用例（已跑）

`scripts/tests/test_lhb_rzhb_skip_deploy_20261203.py`（17 passed）：

| 用例 | 断言 |
|---|---|
| 纯判定：内容一致 + last_success 不早于产物 | 跳过（need_deploy=False） |
| 纯判定：仅 `collected_at`/`collect_health`/`signals_meta`/`_fx_activation` 不同 | 仍跳过（易变字段不算内容变化） |
| 纯判定：数据面变化 / 产物缺失 / 状态缺失 / 状态损坏 | 需要 deploy |
| 纯判定：产物 mtime 晚于 last_success（模拟 export 写完但 push 失败） | 需要 deploy |
| 端到端（临时库）：现算载荷写盘 + 状态新鲜 | helper exit 0，输出「跳过重复 deploy」 |
| 端到端（临时库）：DB 改一行 | helper exit 1，输出「需要 deploy」 |
| 端到端（临时库）：产物未随成功 deploy 上线 | helper exit 1 |
| CI 缺 requests/akshare（桩）仍能现算载荷 | CI_SIM_OK |
| shell 接线（lhb / rzhb 各 3 例）：判定 0 不调 deploy / 判定 1 调 deploy（带链名）/ 逃生开关强制 deploy | 全 PASS |

变异证据（人工注入后即回滚）：①把 `signals_meta` 从易变字段移除 → 易变字段用例红；
②`decide` 改成恒跳过 → 7 例红；③lhb 接线改成恒 deploy → 跳过用例红。

## 4. 七轴边界维度清单（§5.8① / tester skill §5.3.1）

| 轴 | 覆盖 | 结论 |
|---|---|---|
| 输入域 | 载荷三种情况：一致 / 数据面变化 / 仅易变字段变化 | 测：纯判定 3 例 + 端到端 DB 改行；历史回填改变 digest ⇒ deploy（保守正确） |
| 状态组合 | A 真/B 真、A 真/B 假（push 失败）、A 假/B 真、A 假/B 假 | 测：A真B真跳过、A真B假 deploy、A假B真 deploy、A假B假 deploy（隐含） |
| 时序 | 采集+重算后立即判定；判定与并发 writer 的竞态 | 测：判定只读 DB + overview.json，不写任何产物；采集时间类字段已剔除，时段切换（full→evening）不误判 |
| 上下游依赖 | 依赖 `queries.overview` / `fetchers.load_config` / `deploy_fail_state.json` | 测：CI 缺库桩用例；状态文件沿用 `deploy_fail_tracker.py` 现行格式 |
| 极端值 | 状态文件损坏、overview 大体积（~1.6MB 真产物）、缺失表 | 测：状态损坏 → deploy；空库 overview 可算（缺表降级）；真实镜像只读自检见 §5 |
| 回退路径 | 判定异常 / 人工补部署 | 测：任何异常 exit 1（deploy）；两个逃生开关各 1 例强推 |
| 并发与重入 | 与 turnover/fund_nav 自愈并发；lhb/rzhb 自身锁 | 测：跳过路径不产生任何写；自身仍受 `/tmp/trade_lhb.lock` `/tmp/trade_rzhb.lock` 互斥；不新增锁 |

## 5. 不做 / 未验证（诚实标注）

- 不动 `scripts/deploy.sh`（校验阈值/锁结构/export 范围）、不动云上 timer（lhb 19:30、rzhb 08:00 保留）。
- **未在真实镜像库上跑端到端**：本机 `trade/static-site/data` 与根 `data/sentiment.db` 是镜像/本地库，
  按派单约束（禁真实部署/推送）未做真链路部署验证；判定脚本的 DB 现算路径已由临时库端到端覆盖。
- **「lhb_inst_net 未来若新增下游展示位」不在 overview 覆盖内**：该指标当前无展示位；若以后接入新产物，
  须把该产物加入 `ARTIFACTS` 并把指纹纳入比对（否则可能出现「数据变了但守卫看不到」的漏判）。
- **深历史修订（>6 个月）可能不被 overview 反映**：overview 只带 6 个月 sparkline；若数据源回改
  6 个月前的两融/龙虎榜历史，overview 不变 ⇒ 守卫可能跳过。实测两融/龙虎榜源无此类回改（未做长期观测，
  标「未验证」）；保守起见，逃生开关可强制补部署。
- 本分支未合 main、未部署（`feat/deploy-guard-lhb-rzhb-20261203`）。