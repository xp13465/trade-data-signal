# 模拟交易成交语义契约(execution-semantics-contract)

- 落档: 2026-12-05(仿真保真度根治; 任务 /tmp/task-sim-exec-fidelity.md)
- 实现本体: `scripts/exec_semantics.py`(三模式/状态/价格源**单一事实源**)+ `scripts/sim_fill_engine.py`(撮合引擎)+ `scripts/sim_trade_trigger.py`(四阶段接入)
- 相关: `scripts/check_sim_fill_feasibility.py`(可行性机检)/ `docs/auto-trade/client-integration-log-spec.md`(客户端审计日志)/ `sim-trade-trigger-design-20261120.md`(账本底座)

## 一、为什么要有这份契约(实测依据)

159103 2026-12-03 实测(旧口径翻车现场):

- 开盘价 0.600;`buy_fill` 定时器 **09:50** 运行,账本却记 `0.600@09:30(price_kind=open)`;
- 09:50 时点 5 分钟 bar(标签 09:50):open=0.615 / low=0.613 / high=0.617 / close=0.617;
- 即「09:50 成交」按 0.600 实际**不可能成交**——模拟账本把回测口径的开盘价冒充成了 09:50 可成交价。

用户拍板(2026-12-04): 模拟交易核心=仿真且真实可成交;取价必须按可成交口径。主控校准(2026-12-05):
①09:50 取价用 B1(bar close=该时点最后一笔,159103→0.617,不是 bar open 0.615);
②22:50 复核用 buy_fill 落的 **bar 快照**独立复核,不用 etf_daily 开盘价自证;
③**不改回测引擎默认**(v1.1.7 保持开盘价),limit 只做可选模式不设默认。

## 二、bar 时间口径(B1,防口径漂移的根基)

- **bar 标签 = bar 结束时间**(新浪/腾讯分钟线惯例):首 bar 标签 09:35 聚合 09:30:00–09:34:59(其 open=当日开盘);bar「09:50」聚合 09:45:00–09:49:59。
- **quote_at_action 取「该时点最后一笔成交价」**:
  ① 有 1 分钟 bar → 取「标签 ≤ 声称成交时点」的最后一根 1 分钟 bar 的 close;
  ② 仅 5 分钟 bar → 取「标签 == 声称成交时点」的 bar 的 close;
  ③ 成交价必须落在该 bar 的 [low, high](区间外 = unfillable 拒绝)。
- 一句话: 09:50「现价」= bar 09:50 的 close = 09:45–09:50 最后一笔。159103 2026-12-03 09:50 → **0.617**。

## 三、三模式(契约键见 `exec_semantics.EXEC_MODES`,此处不复制数值)

| 模式 | 语义 | fill_time/price_kind | 不可成交时 |
|---|---|---|---|
| `quote_at_action`(默认) | 声称成交时点的现价成交;买入 09:50/卖出 14:55(D+10) | bar 标签 / intraday | 缺 bar = `data_missing` **不成交**,绝不回退开盘价(等 22:50 第二来源) |
| `open_0930`(可回切) | 旧语义:按当日开盘价 09:30 成交(仍是 09:50 跑定时器) | 09:30 / open | 开盘价取不到 = fill_failed(等 settle etf_daily 补写) |
| `limit_open_fallback_1455`(可选,不设默认) | 09:30 以开盘价挂限价买单,首个 low≤limit 的 bar 成交,**成交价=bar 内实际可成交价 `min(limit, bar.open)`**(≤ limit 且恒在该 bar [low,high] 内;bar 低开跳空按 bar.open 更优价,盘中触及按 limit;2026-12-05 返修 F2——不记 bar 区间外的挂单价,否则 settle 复核判 unfillable、该单永不 confirmed);14:55 仍未成交按 14:55 bar 可成交价市价兜底 | 成交 bar 标签或 14:55 / intraday | 缺 bar = data_missing;`fill_on_submit` 参数化(默认 False=仅回落才成交) |

模式解析优先级: `--exec-mode` CLI > 环境变量 `SIM_EXEC_MODE` > `data/sim_exec_config.json` 的 `execution_mode` 键 > 代码默认 `quote_at_action`。配置损坏/非法值 = **ValueError fail-closed**,不静默回退(§23.11)。**不改生产 `data/auto_exec.json`**——那是 nextday_exec 链的配置,与本契约无关。

## 四、账本 6 列 + bar 快照(审计链)

`sim_trade_fill` 新增 6 列(历史行 NULL = legacy 开盘价口径,**保留不重算**,UI 标「开盘价」):

| 列 | 含义 |
|---|---|
| `execution_mode` | 成交语义模式(quote_at_action / open_0930 / limit_open_fallback_1455) |
| `price_source` | 价格来源(合法值见 `exec_semantics.PRICE_SOURCES`:bars_json / sina_5m_bar / spot_open / prices_json_override / etf_daily_open / etf_daily_close) |
| `price_time` | 价格所属时点(09:50 / 09:30 / bar 标签) |
| `bar_time` | 成交依据 bar 的标签时间(intraday 必填) |
| `fill_rule` | 成交规则(quote_at_action / limit_pullback / fallback_market_1455 / backfill_etf_open / recheck_bar_verified / recheck_etf_open / close_settle) |
| `feasibility_status` | 可行性: ok(bar 区间核对通过)/ verified(22:50 独立复核通过)/ unverified_no_bar(无 bar,显式不冒充 ok)/ infeasible(越界,仅机检标历史坏行) |

每次引擎成交,`sim_trade_event` 同批落 `bar_snapshot` 事件(该 bar 的 open/high/low/close/volume/time/interval),供 22:50 settle **独立复核**与机检对账——复核用当时落的快照,不许用同一来源自证。

## 五、22:50 settle 复核(同源不得 confirmed)

- `quote/limit` 模式的 buy provisional → 用 `bar_snapshot` 快照 + `check_price_against_bar` 复核:
  - verified → confirmed,**价=原价不改数**(supersedes provisional,fill_rule=recheck_bar_verified);
  - unfillable(价不在 [low,high])→ 落告警事件,**不篡改 provisional 原行**;
  - **缺快照 → 标 `unverified_no_bar`,保留 provisional,不回退开盘价、不得 confirmed**(159103 历史类同源开盘价自证即此病灶,只 WARN 不阻断)。
- `open_0930`/legacy(execution_mode NULL)→ 保留旧 etf_daily open 复核链(可回切+旧测试兼容)。
- settle 漏跑补写(1a): quote/limit 按**当前生效模式** bar 重放优先;bar 缺/不成交 → etf_daily open 兜底(显式标 `backfill_etf_open` + unverified_no_bar,不冒充;**成交价=开盘价但可行性显式 unverified_no_bar,不是 verified/ok**,R3 机检同款豁免)。bar 重放拉取窗口按交易日距离自适应扩(`bars_datalen_for`:隔 N 个交易日 datalen=48×(N+1),上限 39 个交易日(48×39=1872 < 新浪 5 分钟线 datalen null 阈值 ~1960);窗口起点锚真实 HTTP 拉取日= max(动作日, 运行日);2026-12-05 返修 F4——旧 datalen=60 只覆盖约 1.25 个交易日,隔≥2 日补写拉不到旧 bar 就退化 open 兜底)。HTTP bar 源 `--date` 按 YYYYMMDD 过滤,函数内归一化兼容新浪原始 `day` 两种格式(`"2026-12-03 14:05:00"` 带连字符/纯数字;2026-12-05 P0——旧 `startswith(YYYYMMDD)` 对带连字符格式恒不匹配,生产 0 根 bar)。

## 六、涨跌停近似(诚实标注)

本契约用 5 分钟 bar 的 [low, high] 作可成交区间近似:一字涨停(low=high 且价格触板)= `limit_board` 不成交;**bar 内盘口队列/封单强度不建模**——即 bar 区间内的价格视为可成交,这是近似不是精确撮合。参与率上限字段(`max_volume_ratio`)在引擎已支持,默认关闭(不设默认值,显式传参才生效),待有真实成交量占比数据后再议默认值。

一字板判定需 `prev_close`:买入侧用计划项 prev_close;卖出侧注入卖出日前一交易日 `etf_daily.close`(2026-12-05 返修 F3——旧实现卖出侧 prev_close=None 恒不判一字跌停,与买入侧不对称;etf_daily 取不到前收则该侧不判,honest degrade 不臆造)。

## 七、迁移与回滚

- **迁移**: 6 列由 `sim_trade_db` 建表/迁移自动补(NULL=legacy);历史 6 笔保留 `price_kind=open` **不重算**,第 7 笔起新口径;`export_sim_trade.py` 对旧库 `_has_column` 兜底(NULL AS),旧库导出不会崩。
- **回滚**: 跑 `--exec-mode open_0930`(CLI)或 `SIM_EXEC_MODE=open_0930`(环境)或写 `data/sim_exec_config.json` `{"execution_mode": "open_0930"}` 即回旧语义;账本行自带 execution_mode,新旧行可混存、按列分组统计,无需回滚数据。
- **不回滚的东西**: 回测引擎(v1.1.7)默认口径不动;主站展示不动;`data/auto_exec.json` 不动。

## 八、展示与统计(§22 一致性)

- admin `static-site/admin/ops.js`: 成交表价格列显示 `price + fill_time + 口径`(如 `0.617 · 09:50 时点现价`/`0.600 · 09:30 开盘价`),历史行(6 列 NULL)统一标「开盘价」;列头「价格(成交口径)」;表上方按 `trade_meta.by_price_kind` 分组统计;runs 区并列「回测口径=开盘价 / 模拟成交口径=时点现价」。
- `simtrade.json` 新增: trades 逐条带 `fill_time` + 6 列;`trade_meta.by_price_kind` 分组计数。

## 九、自测命令(零外网,全部只写临时目录)

```bash
# 1) 撮合引擎+契约单测(159103 真实 fixture 三模式/负例 09:50@0.600 判 FAIL)
python3 -m pytest -q scripts/tests/test_sim_exec_fidelity_20261205.py

# 2) 账本可行性机检(只读对账; FAIL 非零退出; --etf-db 供 R2b close_settle 同源复核, 缺省同 sim_trade_trigger)
#    生产挂点(2026-12-24 P0-5c): scripts/simtrade_export_publish.sh 在 trigger consistency 之前调用,
#    FAIL ⇒ exit 1 不发 simtrade.json + unit failed ⇒ schedule_monitor 退出失败 critical。
#    发布方式=staging: export 先写 data/.simtrade.json.staging, 双闸门都过才原子 mv 到正式
#    static-site/data/simtrade.json → 再上传; FAIL 时正式文件保持上一份可信版, staticdata 全量
#    rsync 也只拿到可信版。
#    simtrade.json 已退出 verify-r2 覆盖面(upload_r2._is_all_data_excluded 永久排除, 单一 owner=
#    data-files 导出链); R2 新鲜度由导出链每日 PUT + trade-simtrade-export.service 失败告警保证。
python3 scripts/check_sim_fill_feasibility.py --db data/sim_trade.db --etf-db data/etf_national_team.db --since 20261201

# 3) 三模式端到端冒烟(159103 真实 bar, /tmp)
python3 /tmp/smoke_sim_exec.py

# 4) 客户端审计日志自测(脱敏/幂等/append-only)
python3 scripts/exec_client_audit.py --self-test
```

预期锚点(159103 2026-12-03): quote_at_action 09:50 → **0.617**(B1 close);open_0930 → 0.600@09:30;limit(限价=0.600,首 bar low=0.600)→ 09:35 按 0.600 成交;卖出 quote 14:55 → 0.625;负例 0.600 ∉ [0.613, 0.617] → unfillable。

## 十、变更联动(§23.8)

改三模式语义/价格源/可行性状态 = 同批改 `exec_semantics.py`(单一事实源)+ 本契约 + `check_sim_fill_feasibility.py` 规则 + `client-integration-log-spec.md` §三必填字段 + ops.js 展示文案 + `test_sim_exec_fidelity_20261205.py` 断言面;**任何一处单改 = 口径撕裂**(§22)。
