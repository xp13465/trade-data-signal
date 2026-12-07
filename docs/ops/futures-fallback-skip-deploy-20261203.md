# 期货兜底轮「无变化不重复 deploy」落地报告（2026-12-03）

## 1. 依据（可修正，带锚点）

12-02 21:34 期货兜底轮 deploy 被数据产物校验阻断（研究文档 `/tmp/research-ops-rootcauses-20261203.md` §2）:

- **19:45 主跑成功**：`futures_backfill_20261202_1945.log:157` `=== 汇总: 46 ok / 0 warn / 0 fail ===`、`:158` `✓ 数据产物校验通过`，当日期货数据已上线。
- **21:20 兜底轮**再次采集并**无条件重跑 deploy**：
  - `futures_backfill_20261202_2120.log:84` `index/*.json (157 files)`（export 全量重算 index）；
  - `:134` 首轮校验 `✓ track_score_map_vs_index ... 1450 对`（一致），唯一失败是 `fund_nav`（`:133`）；
  - `fund_nav_selfheal` 21:27:59–21:32:53 重出 nav_bucket（`:162`）；
  - **复检**（selfheal 后同 run 重跑校验）21:34 报 `:219` `✗[阻断级] track_score_map_vs_index ... 1364 对不一致`，deploy 终止（`:244`）。
- 期间 21:10 起跑的 turnover 在 **21:25:06** 写 boot.json/overview（复检日志 `:169` `boot: ... generated_at=2026-12-02 21:25:06`）⇒ 同一批 static-site/data 产物在两次校验之间被并发写入。
- **定性**：真阻断，但不是数据错、也不是主跑问题；21:20 兜底是**冗余 deploy**（数据与 19:45 主跑相同），它把一条全量 export 塞进 21:00–23:00 的并发写窗口，才暴露成校验竞态。
- 12-03 05:00 已自愈（`deploy_20261203_0500.log:602` 1450 对一致、`:625` 46 ok/0 fail）。

## 2. 方案对比与选择（二选一的依据）

**选定 ①：兜底轮若数据未变且已成功部署，不重复 deploy。**

- ① 的落点只在 `scripts/futures_backfill.sh`，把「冗余的第二次全量 export」直接消除——这正是本次竞态的**写入方**。没有第二次 export，就没有「map/index 两侧被两次导出/并发 writer 交叉改写」的窗口。
- ②（export 与校验串行化、全站 export 互斥锁）会与 #149 方案①（2026-10-02）**直接冲突**：deploy 段1 的 export/R2 本来就是**故意锁外并发**，把 export 重新关进全局锁会回到「长跑段占锁 26–105min、调用方排队」的老病灶（`docs/ops/149-deploy-lock-queue-rootcause-20261001.md`）。而且 21:25 的 turnover 写入来自**另一条链**（它有自己的 deploy/export），即使本链持锁也挡不住它 ⇒ ② 收益不确定、爆炸半径大。

结论：① 是**本链内的最小根治**；② 留作以后若有跨链并发写证明（日志未定位到具体写者，研究文档 §2.2 已诚实标注「未验证」）再评估。

## 3. 实现

- 新增 `scripts/check_futures_deploy_needed.py`：判据两条同时成立才跳过，**缺一即 deploy（fail-safe）**。
  - **A 内容没变**：DB 现算三件产物载荷（`futures.json` / `futures_acc_trend.json` / `futures_acc_conclusion.json`；用 `queries.futures_data` + `export.py` 的 `export_futures_acc_trend/conclusion`，与 deploy 时 export **同一套函数**，不复刻第二份实现）规范化 JSON 后 SHA-256 与 `$REPO/static-site/data/` 已生成产物比对。
  - **B 已上线**：`$REPO/data/deploy_fail_state.json` 的 `last_success_at` 不早于三件产物最大 mtime（秒级）。**只做 A 不够**：若上一轮 export 写完文件但 git push 失败，A 也成立（文件被改写但没上线），必须重跑 deploy；B 用 deploy 成功时间戳堵住这个洞。
  - 任何异常（载荷算不出 / 产物缺失 / 状态缺失或损坏）一律返回「需要 deploy」。
- 改 `scripts/futures_backfill.sh`：采集成功后先跑判定；exit 0 → 跳过 deploy（仍照常刷新 `schedule_stats` 并 push 统计）；exit 1 → 按原规则 `deploy.sh futures`。
- 逃生开关：`FUTURES_DEPLOY_GUARD_DISABLE=1` 强制走原逻辑（手工补部署等）。

## 4. 证据用例（已跑）

`scripts/tests/test_futures_fallback_skip_deploy_20261203.py`（13 passed，2026-12-03 复跑实测）：

| 用例 | 断言 |
|---|---|
| 纯判定：内容一致 + last_success 不早于产物 | 跳过（need_deploy=False） |
| 纯判定：内容变化 / 产物缺失 / 状态缺失 / 状态损坏 | 需要 deploy |
| 纯判定：产物 mtime 晚于 last_success（模拟 export 写完但 push 失败） | 需要 deploy |
| 端到端（临时库）：采集后与磁盘产物一致 | helper 进程 exit 0，输出「跳过重复 deploy」 |
| 端到端（临时库）：DB 改一行 | helper 进程 exit 1，输出「需要 deploy」 |
| 端到端（临时库）：产物未随成功 deploy 上线 | helper 进程 exit 1 |
| shell 接线：判定 exit 0 | **deploy.sh 未被调用**；stats 仍刷新 |
| shell 接线：判定 exit 1 | deploy.sh 被调用（参数 futures） |
| shell 接线：`FUTURES_DEPLOY_GUARD_DISABLE=1` | 强制调用 deploy.sh |

另做一次**只读**真链路自检（本地镜像树，未部署）：判定脚本能加载 export 模块、读库、逐件对账；本地 futures.json 的 `positions` 222 条（镜像库）vs 产物 241 条 ⇒ 内容不同属镜像陈旧，结构逐键一致，符合预期。

## 5. 七轴边界维度清单（§5.8① / tester skill §5.3.1）

| 轴 | 覆盖 | 结论 |
|---|---|---|
| 输入域 | 载荷三种情况：一致 / 内容变化 / 历史行被回填改变 | 测：端到端 DB 改行 + 纯判定内容变化；历史回填同样改变 digest ⇒ deploy（保守正确） |
| 状态组合 | A 真/B 真、A 真/B 假（push 失败）、A 假/B 真、A 假/B 假 | 测：A真B真跳过、A真B假 deploy、A假B真 deploy（纯判定内容变化）、A假B假 deploy（隐含） |
| 时序 | 采集后立即判定；判定与并发 writer 的竞态 | 测：判定只读期货三表与三件文件，不写任何产物；不引入新竞态。产物 mtime vs 成功时间戳秒级比较 |
| 上下游依赖 | 依赖 `queries.futures_data` / `export.py` 两个导出函数 / `deploy_fail_state.json` | 测：export 模块按路径加载成功（只读自检）；状态文件格式按 `deploy_fail_tracker.py` 现行格式 |
| 极端值 | 状态文件损坏、产物体积大（futures.json 近一年序列）、NaN | 测：状态损坏 → deploy；结构化 JSON 规范化对 NaN 也有确定串；大文件在真实镜像上跑通 |
| 回退路径 | 判定异常 / 人工补部署 | 测：任何异常 exit 1（deploy）；`FUTURES_DEPLOY_GUARD_DISABLE=1` 强推 |
| 并发与重入 | 与 turnover/fund_nav 自愈并发；futures 自身锁 | 测：跳过路径不产生任何写；自身仍受 `/tmp/trade_futures.lock` 互斥；不新增锁 |

## 6. 同类面清单（§23.3，逐项判断）

| 位置 | 同模式？ | 本次处理 |
|---|---|---|
| `scripts/lhb_backfill.sh:96-109` | 是：`ok>0` 即视为「有新数据」并无条件 deploy，重复采集同数据会重复全量 export | **不改**：本次范围=期货（用户点名 P1）；各自产物对账需分别实现，且未发生同型阻断。留待主控拍板 |
| `scripts/rzhb_backfill.sh:124-136` | 是：同上 | **不改**：同上 |
| `scripts/public_fund_daily.sh:176` | 部分：净值/指数各自门控，重复跑同样会 deploy | **不改**：属公募链预算/解耦议题（#P2-2 已单独处理），不在本单 |
| `scripts/deploy.sh` 校验阈值/`track_score_map_vs_index` | 否 | **不动**：§23.7 冻结面，核心哨兵不改 |

## 7. 不做 / 未验证（诚实标注）

- 不动校验阈值、不关任何闸门。
- 不改云上 timer（21:20 兜底时点保留）。
- 本次**未部署、未合 main**（分支 `feat/futures-fallback-guard-20261203`）。
- 「21:20 与 21:34 之间到底谁改了 map 或 index」**未验证**（日志未记录写入来源）——本方案不依赖定位该写者：冗余 deploy 本身就是可消除的写入方。
## 8. 2026-12-08 修复:repo 根定位不折叠 symlink(sys.path 穿透缺陷)

- 本脚本 `payloads_from_db()` 旧版 `Path(__file__).resolve().parent.parent` 与 lhb 守卫
  同病(详见 `docs/ops/lhb-rzhb-guard-20261203.md` §6):云上经 `trade-data/scripts`
  symlink 调用时被折叠成 signal 树本体插进 sys.path 最前 → app 命中 signal 树 →
  `__file__` 派生的 DB_PATH 落 signal/data 空壳库。futures 当前恰好未走到 overview
  跨库查询故未先爆,同批修复(与 `export.py:38-44` 同口径):
  ①`invoked_code_root()` 字面路径(absolute,不折叠)派生 repo 根 + 结构断言(缺
  `app/queries.py` 即 SystemExit);②`assert_app_from_code_root()` app 包必须从调用树
  加载;③main() 的 pick_repo 导入 `resolve().parent` 同批改 `absolute()`。
- 用例:`scripts/tests/test_guard_invoked_code_root_20261208.py`(与 lhb 守卫共用,
  含 futures 端到端 symlink 形态 sys.path/DB_PATH 断言与错树 loud 失败)。
