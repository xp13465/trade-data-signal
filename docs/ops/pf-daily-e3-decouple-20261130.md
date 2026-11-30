# 公募日更解耦指数依赖(P2-2,2026-11-30)

> 触发:2026-11-30 16:20 `trade-public-fund-daily.service` exit=124 真实事故;体检 A 域 P2-2 现场复现。
> 结论:**净值是主数据、指数是反推算法基准** —— 指数采集失败降级为 warning 告警,不再阻断净值导出/发布;
> 净值失败仍阻断(exit 2/124 不变)。

## 1. 依据(§5.9 三验齐)

1. **问题真实存在(实测)**:11-30 16:20 日志——[E] 净值采集成功(fund_daily_nav 24475 行 @20261127,46.5s)、
   [E2] 估值源下线既有降级、[E3] baostock sh.000300 指数 SDK 超时(reconnect 3/3 失败)⇒
   `[daily] 采集失败` → 脚本 `跳过 export+deploy 避免推旧数据上线`。同日 17:00 补档才有机会重试;
   历史同型 11-25/11-26 各两次。
2. **根因已定位**:`scripts/public_fund_daily.sh` 只有「daily 任一失败 ⇒ 整链跳过发布」一档语义;
   `app/collector/public_fund.py:main` 的 daily 分支把 `pipeline_daily` 抛出的任何
   TimeoutError/RuntimeError(含 E3 指数)一律映射 exit 124/2 ⇒ 净值成功也不发。
3. **修复机制可达**:把 E3 三指数采集改为**逐指数异常隔离**,失败写状态标记并以专有退出码 3 上报;
   shell 见 rc=3 发 warning(dedup 72000=20h)后把退出码归一 0 → 继续 export+deploy。净值仍由
   `fetch_daily_nav` 先执行,失败原样抛出走 2/124,语义不变。

## 2. 数据消费者锚点(降级影响面)

| 消费点 | 锚点 | 降级后行为 |
|---|---|---|
| 预估仓位反推 | `app/collector/public_fund.py:_compute_position_estimate`(滚动 120 日 OLS,R_hs300 必需) | 用 fund_index_daily **最后成功日**数据;`current.date` 即该日;不伪造今日 |
| 产物标记 | `app/collector/public_fund.py:compute_position_estimate_for_publish`(唯一发布入口) → collector export 与 `app/queries.public_fund_position_estimate`(deploy 链 export.py 重导出)共用 | 新增 `meta.index_degraded=true` + `meta.index_degraded_reason` + `meta.index_status_date` + `current.index_stale=true`;指数数值原样保留。**2026-11-30 审查 F1**: 早期版本只在 collector 侧标注, 被 deploy 链 `export.py --incremental` 重算整体覆盖 ⇒ 已把标注下沉到两个写者共用的单一入口 |
| 风险指标 IR/Alpha | `_compute_risk_from_nav(conn, period, benchmark)` 读 fund_index_daily | 历史基准不变;当日不新增行,指标不重算今日 |
| 数据新鲜度兜底 | `scripts/check_data_integrity.py:check_fund_index_daily` | 滞后 >3 交易日 WARN、>7 FAIL(该检查为 alert-only, 不阻断 deploy; 未改) |
| 状态文件 | `data/e3_index_daily_status.json`(新增) | 记录每次 E3 尝试 date/round/success/rows/failed/generated_at;仅供告警正文与产物标注,不参与 17:00 跳过判定 |
| 17:00 跳过判定 | `data/e3_index_daily_success.json`(既有) | 一行未改:仍只在三指数全成功(rows>0)时写;失败无标记 ⇒ 17:00 照跑 |

## 3. 实现

- `app/collector/public_fund.py`
  - `pipeline_daily`:三指数逐个 `try/except Exception`;失败记 `stats["index_<id>"]="failed(<类型>)"` +
    `stats["index_degraded"]=True`;写 `_e3_write_status`;成功路径写既有 success marker + status。
  - `main` daily 分支:`stats.get("index_degraded")` ⇒ `sys.exit(3)`(2/124 的净值映射一行未改)。
  - `_e3_degraded_for_export` / `_annotate_position_estimate_degraded`:当日失败才标注;跨日/损坏/
    成功/旧格式一律不标注(L60 兼容旧格式,不炸不升级)。
- `scripts/public_fund_daily.sh`
  - rc=3 ⇒ 读状态文件细节 → `notify.py --tier warning --from-prefix "[告警]" --dedup-key pf_daily_index_fail --dedup-window 72000`
    → `COLLECT_RC=0` 继续 export+deploy;日志与告警正文写明「净值照常发布」。
  - 净值失败(2/124)行为不变:仍跳过 export+deploy。
- 预算不变:pipeline 仍受 `run_to 300` + 内部 290s 绝对截止;export 600 / GIT_LOCK 420 / 外层
  TimeoutStartSec=2100。指数失败不再提前退出,但最坏路径仍被同一截止约束(最坏 1817s < 2100s,四副本未动)。

## 4. 实现预期(X→Y)

| 观测点 | 改前 | 改后 |
|---|---|---|
| E3 指数失败时 `public_fund_daily.sh` 退出码 | 124/2(阻断) | 0(净值成功;rc=3 在脚本内归一) |
| 当日 export+deploy | 跳过,产物不发布 | 执行,产物发布 |
| 告警 | 每轮 systemd failed 交由 failed-unit 巡逻报 critical | 每交易日一次 warning(dedup 72000=20h, 防次日早到被浮动窗吞) |
| 产物降级可见性 | 无 | `meta.index_degraded=true` + 原因 + 最后状态日 |
| 净值失败 | exit 2/124,不导出 | 不变 |

## 5. 证据用例

见 `scripts/tests/test_pf_e3_decouple_20261130.py`(全部打桩,零真实外发 L48):

1. 指数全超时 → pipeline 不抛、`index_degraded=True`、写失败状态、无成功标记(17:00 照跑);
2. 净值失败 → 仍抛 RuntimeError/TimeoutError,不进入 E3;
3. CLI:指数失败 exit 3;净值失败 exit 2/124(源码形状守卫);
4. export 标注:降级时加 meta/current 标记且指数值原样;成功/跨日/坏文件不标注;
5. shell 决策块沙箱(桩 $PY 记录 argv):rc=3 → notify 一次且参数逐字
   `--tier warning/--dedup-key pf_daily_index_fail/--dedup-window 72000`,最终 rc=0;
   rc=2 → 零告警、rc 保持 2;
6. 既有 `test_pf_e3_conditional_skip_20261113.py` / `test_fund_index_reconnect_20261109.py` 同步更新;

复现:

```bash
/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/test_pf_e3_decouple_20261130.py
/Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/test_pf_e3_conditional_skip_20261113.py scripts/tests/test_fund_index_reconnect_20261109.py
```

## 5.1 审查修复(2026-11-30,F1/F2)

- **F1(P1, 90)标注被 deploy 重导出覆盖**:真实发布链 = `public_fund_daily.sh` collector export →
  `deploy.sh:407/409` → `export.py --incremental` → `queries.public_fund_position_estimate()` →
  `_compute_position_estimate` 重算并整体覆盖产物。修法=把降级标注下沉到
  `compute_position_estimate_for_publish`(collector 与 queries 唯一共用入口),
  `queries.public_fund_position_estimate` 改为 import 该函数;新增端到端口径用例
  (`test_publish_wrapper_annotates_for_both_writers`) + 源码守卫
  (`test_publish_chain_source_guard`,两个写者都必须走单一入口)。
- **F2(P2, 80)86400 浮动窗跨日吞首报**:`check_dedup` 按「首报时刻」起算, 次日早到
  age<86400 被 suppress。改 `--dedup-window 72000`(20h, 先例 registry #48※)——
  同日两轮(间隔 1h)仍只发一次, 次日任何时点(>20h)必发。边界用例
  `test_dedup_window_survives_next_day_early_arrival`(age=86387s: 86400 吞 / 72000 发)。

## 6. 边界维度清单(七轴,交审查关对账)

| 维度 | 测/不测 | 理由/来源 |
|---|---|---|
| 输入域 | 测:三指数任意组合失败/全失败/全成功/合法空 0 行 | 需求点「指数失败不阻断」 |
| 状态组合 | 测:16:20 失败+17:00 跳过判定(无成功标记照跑)、成功写标记、跨日失效 | 既有 17:00 跳过契约不被破坏 |
| 时序 | 测:当日内 16:20/17:00 两轮;date 跨日标记失效;时间冻结(L51);dedup 浮动窗跨日边界(age=86387s 必须重发) | 告警 dedup 72000 与标记跨日 |
| 上下游依赖 | 测:export 标注 + check_data_integrity 兜底(静态核对);不测:真实云端 deploy 链 | 本任务只开发+测试,合并由主控排窗口 |
| 极端值 | 测:失败明细超长文本(告警正文)、空 failed、旧格式/损坏 JSON | L60 |
| 回退路径 | 测:净值失败 2/124 仍阻断;不测:整体 revert(标准 git revert 即可) | 主数据保护 |
| 并发与重入 | 不测:多实例并发(既有 daily 锁 + deploy 锁未改) | 改点不触及锁 |

## 7. 同类面(§23.3,只报不修)

- `scripts/futures_backfill.sh` / `scripts/us_stock_morning.sh` / `scripts/update_all.sh` 也含
  「某段失败⇒跳过发布」语义,但均未区分「主数据 vs 辅助数据」;是否同病需各自 RCA(不在本任务范围)。
- 时间点文档副本:本轮顺手修正 `check_data_integrity.py` 与
  `test_257_fund_index_daily_checker_20261017.py` 里残留的 `16:30` 主槽描述(实际 16:20,L54 同族),
  `check_data_integrity.py:1535` 的「16:30」属 nav_bucket 部署链泛指,未动。

## 8. 回滚

`git revert <本提交>` 即恢复原「指数失败整链阻断」语义;状态文件与产物新增字段均为附加项,
旧代码忽略、无破坏性。