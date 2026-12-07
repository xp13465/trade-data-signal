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

- **A 内容没变（两处都比，缺一即 deploy）**：
  - **A1 overview.json**：用 export 同一套函数现算 `queries.overview(conn, load_config())`
    （只读无副作用），与 `$REPO/static-site/data/overview.json` 规范化 JSON 后 SHA-256 比对；
    比对前剔除**易变字段**：`collected_at`（collect_log/快照时间）、`collect_health`（采集健康度）、
    `signals_meta`（墙钟分段 a-share-close/full/evening 与 generated_at）、
    `_fx_activation`（export.write_json 注入的 env 标记，磁盘有、DB 载荷没有）。
  - **A2 a-stock-all.json**：`lhb_count` / `lhb_inst_net` / `a_fund_margin` 的**日序列**由
    `queries.a_stock` 写进 `a-stock-{3m,6m,1y,3y,5y,all}.json`，前端「大盘→A股」的
    **龙虎榜**（`app.js` 分组 `"龙虎榜": ["lhb_count", "lhb_inst_net"]`，「机构」曲线）与
    **资金面**（`a_fund_margin`）分组图直接渲染。**overview 只带 KPI 当日值，不承载这些序列**。
    本次用 export 同一套 `queries.metric_series(*range_for("all"))` 现算受管指标序列，与磁盘
    `a-stock-all.json` 中同指标 `metrics[id].data` **逐位比对**（不写第二套哈希/序列实现）。
    `all` 是各短区间的超集 ⇒ all 一致即可推知 3m/6m/1y/3y/5y 同指标切片一致。受管指标从
    config 动态派生：`group=lhb` 全部指标 + `func in (stock_margin_sse, stock_margin_szse)`。
- **2026-12-03 审查 F1 修正（早期口径错误）**：初版称「overview 是唯一载体」「lhb_inst_net 无下游
  展示位」——与生产事实不符（生产 6/6 个 `a-stock-*.json` 均含 `lhb_inst_net` 序列，前端直接渲染）。
  「lhb_inst_net 变了但 overview 未变 → 跳过 deploy」是真实漏判路径，已由 A2 堵住并补回归用例。
- **B 已成功部署**：`$REPO/data/deploy_fail_state.json` 的 `last_success_at` 不早于
  overview.json 与 a-stock-all.json 的**最大 mtime**（堵住「export 写完但 git push 失败」也满足
  A 的洞；复用期货守卫同一函数 `deployed_after_write(..., artifacts=ARTIFACTS)`）。
- 任何异常（载荷算不出 / 产物缺失 / 状态缺失或损坏 / 时间格式不认识）一律返回「需要 deploy」（fail-safe）。
- 接线：两条 shell 在 compute 之后、`deploy.sh` 之前调用；exit 0 → 跳过 deploy（仍照常刷新
  `schedule_stats` 并 push 统计）；exit 1 → 按原逻辑 deploy。
- 逃生开关：`LHB_DEPLOY_GUARD_DISABLE=1` / `RZHB_DEPLOY_GUARD_DISABLE=1` 强制走原逻辑。

## 3. 证据用例（已跑）

`scripts/tests/test_lhb_rzhb_skip_deploy_20261203.py`（22 passed）+ 期货守卫回归
`test_futures_fallback_skip_deploy_20261203.py`（13 passed），合计 35 passed：

| 用例 | 断言 |
|---|---|
| 纯判定：内容一致 + last_success 不早于产物 | 跳过（need_deploy=False） |
| 纯判定：仅 `collected_at`/`collect_health`/`signals_meta`/`_fx_activation` 不同 | 仍跳过（易变字段不算内容变化） |
| 纯判定：数据面变化 / 产物缺失 / 状态缺失 / 状态损坏 | 需要 deploy |
| 纯判定：产物 mtime 晚于 last_success（模拟 export 写完但 push 失败） | 需要 deploy |
| 纯判定（F1 回归）：**overview 不变、仅 a-stock-all 的 lhb_inst_net 序列变化** | 需要 deploy，证据行点名 `lhb_inst_net` |
| 纯判定：磁盘 a-stock-all 含额外非受管指标/indices | 不受影响，仍跳过 |
| 纯判定：a-stock-all 产物缺失 / 磁盘缺某受管指标 | 需要 deploy |
| 端到端（临时库）：现算载荷写盘 + 状态新鲜 | helper exit 0，输出「跳过重复 deploy」 |
| 端到端（临时库）：DB 改一行 | helper exit 1，输出「需要 deploy」 |
| 端到端（临时库，F1 回归）：**仅新增 `lhb_inst_net` 日值（overview 不变）** | helper exit 1，overview 行仍 ✓ |
| 端到端（临时库）：产物未随成功 deploy 上线 | helper exit 1 |
| CI 缺 requests/akshare（桩）仍能现算载荷（含 a-stock 序列） | CI_SIM_OK |
| shell 接线（lhb / rzhb 各 3 例）：判定 0 不调 deploy / 判定 1 调 deploy（带链名）/ 逃生开关强制 deploy | 全 PASS |

变异证据（人工注入后即回滚，本批补做）：
①把 `signals_meta` 从易变字段移除 → 易变字段用例红；
②`decide` 改成恒跳过 → 8 例红；
③lhb 接线改成恒 deploy → 跳过用例红；
④**把 `compare_series` 改成恒 True（等价于初版只比 overview）→ F1 回归两例红**
（纯判定「仅序列变化」与端到端「仅新增 lhb_inst_net」），证明新增判据承重。

## 4. 七轴边界维度清单（§5.8① / tester skill §5.3.1）

| 轴 | 覆盖 | 结论 |
|---|---|---|
| 输入域 | 载荷情况：overview 一致 / 数据面变化 / 仅易变字段变化；序列一致 / 序列变化 / 序列产物缺失 / 磁盘缺受管指标 / 磁盘带非受管指标 | 测：纯判定 8 例 + 端到端 DB 改行、仅序列改行；历史回填改变序列 ⇒ deploy（覆盖全历史，不再受 overview 6 个月窗口限制） |
| 状态组合 | A 真/B 真、A 真/B 假（push 失败）、A 假/B 真、A 假/B 假 | 测：A真B真跳过、A真B假 deploy、A假B真 deploy、A假B假 deploy（隐含） |
| 时序 | 采集+重算后立即判定；判定与并发 writer 的竞态 | 测：判定只读 DB + overview.json + a-stock-all.json（判定不只读 overview），不写任何产物；采集时间类字段已剔除，时段切换（full→evening）不误判 |
| 上下游依赖 | 依赖 `queries.overview` / `fetchers.load_config` / `deploy_fail_state.json` | 测：CI 缺库桩用例；状态文件沿用 `deploy_fail_tracker.py` 现行格式 |
| 极端值 | 状态文件损坏、overview 大体积（~1.6MB 真产物）、缺失表 | 测：状态损坏 → deploy；空库 overview 可算（缺表降级）；真实镜像只读自检见 §5 |
| 回退路径 | 判定异常 / 人工补部署 | 测：任何异常 exit 1（deploy）；两个逃生开关各 1 例强推 |
| 并发与重入 | 与 turnover/fund_nav 自愈并发；lhb/rzhb 自身锁 | 测：跳过路径**不写数据产物**（`gen_schedule_stats` 刷新统计并 push 属既有尾部行为，沿用原逻辑）；自身仍受 `/tmp/trade_lhb.lock` `/tmp/trade_rzhb.lock` 互斥；不新增锁 |

## 5. 不做 / 未验证（诚实标注）

- 不动 `scripts/deploy.sh`（校验阈值/锁结构/export 范围）、不动云上 timer（lhb 19:30、rzhb 08:00 保留）。
- **未在真实镜像库上跑端到端**：本机 `trade/static-site/data` 与根 `data/sentiment.db` 是镜像/本地库，
  按派单约束（禁真实部署/推送）未做真链路部署验证；判定脚本的 DB 现算路径已由临时库端到端覆盖。
- **失效方向（2026-12-03 审查 F1 改正）**：若这些指标将来改由**其他**产物承载、而 overview 与
  a-stock-all 都不再随之变化，A 会**漏判 → 跳过部署**（不安全方向，新产物滞后到下次 deploy），
  **不是**「总是 deploy（安全）」。新增承载产物时必须同批把该产物加入 `ARTIFACTS` 并纳入序列比对
  （或改判据），不能默认此处多部署无害。
- **深历史修订已覆盖**：`a-stock-all.json` 承载 2010 起全历史序列，>6 个月的两融/龙虎榜历史回改
  会改变 A2 的逐位比对 ⇒ deploy；overview 6 个月 sparkline 窗口的限制不再构成漏判。
- **既有同源限制（沿用期货守卫，不新增）**：`last_success_at` 只代表 deploy 脚本成功，R2 数据上传
  自 2026-10-04 起为异步链路，deploy 退出 0 不等于 R2 已就绪；R2 侧有独立 watchdog/补跑。
- **未做长期触发概率统计**：审查实测 10-26~11-05 共 7 个交易日两轮采集值 7/7 相同（守卫主目标成立）；
  「inst_net 单独被修正」在该样本未出现，长期概率未验证。
- 本分支未合 main、未部署（`feat/deploy-guard-lhb-rzhb-20261203`）。
## 6. 2026-12-08 修复:repo 根定位不折叠 symlink(sys.path 穿透缺陷)

- **现象**:云上 12-04 起 lhb 守卫日志 Traceback,`queries.overview()` 报
  `no such table: etf_daily/etf_signal`;`schedule_stats.json` `log_anomaly:true`
  成为面板 `schedule:lhb_backfill` 警告唯一来源。
- **根因**:`check_lhb_rzhb_deploy_needed.py` 旧版 `Path(__file__).resolve().parent.parent`
  把 `<REPO>/scripts` symlink(云 `trade-data/scripts -> trade-data-signal/scripts`)折叠成
  signal 树本体插进 sys.path 最前 → `from app import queries` 命中 signal 树 →
  `app/collector/etf_national_team.py` 的 `DB_PATH`(`__file__` 派生,不折叠)落
  `signal/data/` 空壳库(4096B,两表皆无)。同病在体:`check_futures_deploy_needed.py`
  同款 resolve()(futures 恰好未走到 overview 跨库查询,未先爆)。
- **修法**(两脚本同批,与 `export.py:38-44` / `export_etf_hist.py:54-64` 同口径):
  ①`invoked_code_root()`:字面路径(`absolute`,不折叠 symlink)派生 repo 根 + 结构断言
  (根缺 `app/queries.py` 即 SystemExit);②`assert_app_from_code_root()`:app 包必须
  真的从调用树加载(sys.modules 残留别树 app = loud 失败);③lhb 侧另断言
  `etf_national_team.DB_PATH` 落预期树内;④模块级/main() 的
  `Path(__file__).resolve().parent`(pick_repo 导入用)同批改 `absolute()`。
- **修复前后实测**(/tmp 双树 symlink 夹具,`main` 树=云上 `trade-data` 数据树形态):
  旧版 sys.path[:2]=code(折叠树),`DB_PATH=code/data/...`(=云上 signal 空壳库同款);
  新版 sys.path[:2]=main、`DB_PATH=main/data/...`(主库)。错树 app 残留 → SystemExit
  rc=1 + 明确错误。
- **用例**:`scripts/tests/test_guard_invoked_code_root_20261208.py`(8 例:不折叠/无
  symlink 等价/结构断言 loud 失败/错树 app loud 失败/两守卫端到端 sys.path+DB_PATH/
  两守卫错树 app 端到端)。
- 本修复只改代码+测试+本文档;不动云上、不发通知。
