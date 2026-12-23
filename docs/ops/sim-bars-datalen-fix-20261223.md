# sim_trade_trigger bars datalen 被 2027 日历连带打破修复(2026-12-23, G1)

## 一句话
`bars_datalen_for` 的 span 旧口径 =「交易日历末尾 − bar_date」;日历 12-23 补 2027 全年后(9040 行, 尾 20271231)任何 bar 的 datalen 恒 cap 2160,而新浪 5 分钟线接口 datalen>~1960 返 null → `RuntimeError 载荷异常`,12-24 起每天 buy_fill 必 fill_failed。修法 = span 改锚**动作日**(`--date`, 拉取时点),与日历总长脱钩;cap 2160→1872(< null 阈值)。

## 依据(三验, §5.9)
1. 问题真实: 旧代码对真实 `data/trade_dates.txt` 实测 `bars_datalen_for("20261223"/"20261224"/"20270106")` 全返回 2160(>~1960 null 阈值);来源=12-23 补账 agent 报告 /tmp/agent-progress-159059-backfill.md「系统性发现」段,实测 RuntimeError「新浪 5 分钟线载荷异常(非数组, datalen=2160)」。
2. 根因锚点: `scripts/sim_trade_trigger.py:701`(修前) `span = len(dates) - dates.index(bar_date)`;`load_trade_dates`(:85) 返回含远期年份的整表,日历末尾≠今天。
3. 机制可达: datalen 语义=「从 HTTP 拉取时点回看到 bar_date 的 bar 数」;锚定动作日后 bar_date=动作日 span=1→60,补账重放按真实距离扩窗,不再随日历总长爆。

## 修复(方案 A, 语义正确)
- `scripts/sim_trade_trigger.py`:
  - `BARS_DATALEN_CAP = BARS_PER_DAY * 39`(1872;注释写死「必须保持 < 新浪 datalen>~1960 返 null 阈值」,旧值 2160 跨阈值=恒失败)。
  - `bars_datalen_for(trade_dates_path, bar_date, anchor_date=None)`:span=`bisect.bisect_right(dates, anchor) - dates.index(bar_date)` = [bar_date, anchor] 内交易日数(含两端);anchor 缺省=今天;anchor 非交易日归 <=anchor 最后交易日;anchor 早于 bar_date/表缺/bar_date 不在表 → 保守 60。
  - `assemble_bars` 透传 `anchor_date=getattr(args, "date", None)`(buy_fill/sell_order/settle 三调用点的 `--date` 即动作日);docstring 同步。
- 窗口够不到 bar_date 时无串价风险:fetch 侧按 `date=` 过滤,窗口外结果为空列表 → fetch_errors/etf_daily 兜底(sim_fill_engine 既有行为,未改)。

## 复现段(证据用例, scripts/tests/test_sim_exec_fidelity_20261205.py)
- `test_bars_datalen_for_ignores_future_calendar`(新增): DATES+2027 远期段日历下,当日→60、距动作日 2 交易日→144、18 交易日→912、anchor=非交易日→144、anchor 早于 bar_date→60、cap<1960 断言。
- 修前红: TypeError(anchor_date 不存在)+ 临时回退旧 span 口径时 AssertionError(判别力关通过:旧口径必红,非恒绿摆设)。
- 修后绿: 该文件 31 passed;真实日历实测 20261223/20261224/20270106 → 60(修前均 2160)。
- `test_assemble_bars_datalen_passed_to_http` 补显式 `date="20261219"`(去隐式依赖真实今天, L51 防时敏)。

## 同模式扫描(§23.3 举一反三)
grep `len(dates) - ` / `dates.index(` / `dates[-1]` 全仓(scripts/, app/, 去测试):
- `sim_trade_trigger.py:701` — 唯一日历末尾锚定点(本修)。
- `check_s06_freshness.py:69` — 两数据日相减(自身 index 序列),非日历末尾锚定,不受影响。
- `nextday_plan_generator.py:954` — index 查找取前一交易日,不锚日历末尾,不受影响;2027 日历补齐反而是其 D+10 卖出日能算出的前提(#415)。
- `gen_daily_brief.py:280` / `fx_cnh_activate.py:92` — 自身数据序列,不受影响。
- 其余 `dates[-1]` 命中(check_fx_activation/check_r2_consistency/check_sim_trade_retention 等)均为自身数据序列末条,非交易日历。
- `bars_datalen_for` 调用点: 仅 `assemble_bars`(:716);`datalen` 其他使用仅在 sim_fill_engine(fetch 抛错兜底,未改)。

## 关联
- 分支 `feat/sim-bars-datalen-fix-20261223`(base 6b6303f37)。
- #415 交易日历 2027 断档根治(138a20a2c)为本 bug 的触发面;本修复保住 #415 的收益(2027 卖出日可算)同时解除 bars 拉取连带破坏。
- #411 晚到信号追认(立项待调研)依赖 settle 补写重放路径——本修复的 anchor 语义对将来隔日重放同样正确(anchor=重放运行日)。
