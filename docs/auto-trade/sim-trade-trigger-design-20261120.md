# A 模式信号触发模拟交易账本 — 设计 + 运行手册(第一阶段,2026-11-20)

> 范围:**只做账本 + 触发器 + 回填复盘**,不接交易软件、不发任何通知(只写日志/JSONL)。
> 设计权威:`/tmp/trigger-sim-research-20261120.md`(调研报告,DDL 逐字照建)。
> 代码:`scripts/sim_trade_db.py`(建库/校验)、`scripts/sim_trade_trigger.py`(四阶段触发器)、
> `scripts/sim_trade_backfill.py`(历史回填)、`scripts/sim_trade_review.py`(复盘双口径)、
> `scripts/check_sim_trade_append_only.py`(append-only 机检闸门)。

## 1. 这套东西干什么

用户原话:「对 a 的交易方法做一个独立的信号采集模拟交易表。假定每天对应时间的操作都可以做到,
需要你做一个触发器。触发后往交易表里插入记录(未来就是直接触发后操作交易软件),
我需要你做出触发行为→记录交易记录→模拟交易→后续复盘的仿真测试」。

说人话:

1. 每天收盘后,把「明天要买哪只 ETF、买多少钱」定格进账本(`sim_trade_signal`)。
2. 第二天开盘/尾盘,按当时真实价格记一笔「成交」(`sim_trade_fill`),取不到价格就记失败,绝不编价。
3. D+10 收盘做结算,把卖出成交记进账本。
4. 随时复盘:同一笔交易同时给出「真实可执行」和「回测等价」两套盈亏。

账本走 **append-only(只插不改)**:写错了不能改也不能删,只能追加一条新记录并标记 `supersedes_*`
指向旧记录。这样历史永远不会被悄悄改写。

## 2. 表结构(4 表 + 8 触发器 + 3 视图)

| 表 | 一行是什么 | 关键字段 |
|---|---|---|
| `sim_trade_signal` | 一条买入信号(定格) | signal_id / signal_date / exec_date / sell_due_date / etf_code / s06_effective_mode / plan_hash |
| `sim_trade_order` | 一条下单指令 | order_id / signal_id / side / action / qty_plan / intended_at / trigger_source |
| `sim_trade_fill` | 一条成交 | fill_id / order_id / side / fill_date / price_kind / price_raw / price_equiv / shares_calc / shares_real / net / fee_config / status |
| `sim_trade_event` | 事件流水(失败/自检/运行统计) | event_id / event_type / payload |

- **8 条触发器**:每张表的 `BEFORE UPDATE` 和 `BEFORE DELETE` 各一条,命中就 `RAISE(ABORT,'append-only: ...')`。
- **3 个视图**:`v_sim_fill_effective`(未被 supersede 的成交)、`v_sim_signal_effective`(未被 supersede 的信号)、
  `v_sim_trade_position`(一笔持仓一行,含买/卖有效成交、`profit_calc` / `profit_real` / `profit_mark` / `closed`)。
- **ID 都是确定性 sha1**:同一天同一笔重跑永远算出同一个 ID,配 `INSERT OR IGNORE` 天然幂等。

### ⚠️ 已知限制:必须用 `db.connect()` / `db.init_db()` 打开账本

SQLite 默认 `PRAGMA recursive_triggers=OFF`,`INSERT OR REPLACE` 内部的删除动作**不会触发** `BEFORE DELETE`。
本库在 `scripts/sim_trade_db.py:connect()` 里强制 `PRAGMA recursive_triggers=ON`,所以正常路径能拦住 REPLACE
(实测 9/9 全 ABORT)。但**裸 `sqlite3.connect(账本路径)` 会绕过这一层**,REPLACE 可以覆盖已有行。
因此:所有读写账本的代码必须走 `db.connect()` / `db.init_db()`,不要自己裸连。
闸门 `check_sim_trade_append_only.py` 的动态用例覆盖的是 `db.init_db()` 连接路径。

## 3. 双口径(两套账,不混算)

| 口径 | 买入价 | 份额 | 费率 | 存哪 |
|---|---|---|---|---|
| `calc`(回测等价) | 信号日 `accum_nav × 次日open/信号日close`,含千 1 滑点 | 分数份额(`shares_calc`) | `backtest` 档:万 3 / 最低 5 元 | 表内 `net/gross/commission/...` 列 + `fee_config.calc` |
| `real`(真实可执行) | 真实开盘价(或 14:55 实时价) | 100 股整手(`shares_real`) | `etf_main` 档:万 0.5 / 最低 0.1 元 | `fee_config.real` 段(完整费率明细) |

- **卖出双记**:结算写 `price_kind='close'`(D+10 收盘);14:55 实时单写 `price_kind='intraday'`(provisional,
  当天 22:50 结算时被 confirmed 的 `close` 成交 supersede,不是 UPDATE)。
- **未平仓**:真实账本不计已实现盈亏;`--mark-open` 只给回填的页面卡对账用,写 `price_kind='mark'` 的
  provisional 估值行,视图里 `closed=0`、`profit_calc/profit_real=NULL`,估值利润单独放 `profit_mark`。
- **真实口径卖出份额必须用整手 `shares_real`**:回测产物里的 `trades.shares` 是分数份额(高价 ETF 可差十几倍),
  直接乘真实价会让真实盈亏虚高(云上实测 159943 单笔虚高到 17.4 万 → 修后约 1435 元)。

## 4. 四阶段运行手册

所有命令统一入口(生产把 `--db` 指到 `~/code/trade-data/data/sim_trade.db`,开发用本地路径):

```bash
PY=python3
DB=data/sim_trade.db
DATA=~/code/trade-data/static-site/data
ETF=~/code/trade-data/data/etf_national_team.db
DATES=~/code/trade-data/data/trade_dates.txt
```

### 阶段 1:signal(信号日 22:45) — 定格明天要买什么

```bash
$PY scripts/sim_trade_trigger.py --stage signal --date 20261120 \
  --db $DB --data-dir $DATA --etf-db $ETF --trade-dates $DATES --log-dir data/logs
```

- 读 `nextday_plan.json`;`--date` 必须等于文件里的 `date`,不一致直接拒绝(防错日定格)。
- 写入 `sim_trade_signal`,记录 S06 当日生效模式、状态文件 sha256、fade 键集哈希、计划哈希。
- 重跑幂等:第二次 `inserted=0 ignored=N`,行数不变。
- **fail-closed**:交易日历算不出 D+10 卖出日、或 `exec_date <= signal_date` 都直接报错退出。

### 阶段 2:buy_fill(执行日 09:50) — 记真实买入

```bash
$PY scripts/sim_trade_trigger.py --stage buy_fill --date 20261121 \
  --db $DB --data-dir $DATA --etf-db $ETF --trade-dates $DATES --log-dir data/logs
```

- 实时价复用 `signal_kelly_backtest._fetch_intraday_open_prices`,**expect_date 必须等于执行日**,取不到就不写假价:
  写 `sim_trade_event(type='fill_failed')`,等 22:50 用 etf_daily 复核。
- 首次写 `status='provisional'`(`price_kind='open'`, `source='realtime'`);22:50 settle 用官方开盘价复核后追加 `confirmed` 行并 supersede 旧的。
- 同日重跑:同价重跑幂等跳过;异价重跑(如 09:50 抓价后又补跑一次)新 provisional 会 `supersedes_fill_id` 指向旧 provisional 并记 `correction` 事件,任何时刻一单只有 1 条有效买入成交。
- **同 ETF 单标的上限 2 万(2026-12-27 用户拍板方案 D,2026-12-28 #458 定稿,修订 #451 的一律跳过)**:仿真账本与实盘执行链同口径——`run_buy_fill` 在「本信号已有 confirmed 成交」幂等检查**之后**判断:**同一 ETF 未平仓累计买入金额 + 本笔金额 > 上限(常量 `ETF_OPEN_CAP = 20000` 元,可 `--etf-open-cap` / auto_exec `etf_open_cap` 覆盖)才不买入**;持有 1 万时可再买 1 万(累计 2 万),第三笔起跳过。命中记 `sim_trade_trigger(status=skipped, reason=duplicate_position)` 与 `sim_trade_event(buy_skipped_duplicate_position)`(带 `blocked_by_signal_id` + `held_amount` / `cap` / `incoming`);执行日当日已买(不同信号)仍不重买(同日同标的多笔是 D1 硬闸门禁止形态)。依据 `docs/kelly/analysis/same-etf-consecutive-signal-20261228.md`(D 上限 2 万 vs 一律跳过:A 模式净利 +39,076 元、G 模式 +33,451 元;单 ETF 暴露 20%)。
  - **边界定义**:①只统计**已成交**的未平仓持仓(`v_sim_trade_position.closed=0`,`buy_fill_id` 非空),未买入的空 signal 行不计;②金额=各未平仓持仓的委托买入金额之和(信号 `amount`;缺则成交 `gross`),不含费用/滑点、不是市值(2 笔×1 万=2 万整,含费会把第二笔误挡);③已卖出(sell confirmed)不计,估值标记(mark)不算卖出;④**排除本 signal 自己的持仓/成交**(同信号重跑仍走 confirmed 幂等或异价 supersede);⑤其他信号尚未 settle 复核的 provisional 按已买入计入(provisional=09:50 已成交待复核,防 settle 延迟上限漏计);不同 ETF 各自独立;#411 回填追补的 backfill signal 走同一守卫。
  - **历史保留**:159059 在 2026-12-23 / 12-25 已成交的两笔(两个不同信号日各一笔)按事实保留不追改;本口径自上线后生效。
- 调试可加 `--prices-json '{"510300":4.02}'` 覆盖价格(不联网)。

### 阶段 3:sell_order(卖出日 14:55) — 记尾盘实时卖出

```bash
$PY scripts/sim_trade_trigger.py --stage sell_order --date 20261204 \
  --db $DB --data-dir $DATA --etf-db $ETF --trade-dates $DATES --log-dir data/logs
```

- 扫 `sell_due_date = 今天` 且未平仓的持仓,按 14:55 最新价写 `price_kind='intraday'` 的 provisional 成交。
- **没有有效买入成交的持仓不写卖出指令/成交**(只记 `sell_skipped_no_fill` 事件):没买到就没东西可卖,不能编出 0 份额假平仓。
- 取不到价记 `price_unavailable` 事件,不写假价;实时价源缺「数据日期」列或日期不是今天(逐行校验)同样返回空,不写假价。
- 同日重跑:第一笔 provisional 卖出成交写入后该持仓 `closed=1`,重跑扫不到(`positions=0`),天然不会产生第二条有效卖出;
  结算复核再用 `prev_fill_id` supersede 最新一条有效卖出(见阶段 4 ③)。

### 阶段 4:settle(D+10 22:50) — 复核买入 + 收盘结算

```bash
$PY scripts/sim_trade_trigger.py --stage settle --date 20261204 \
  --db $DB --data-dir $DATA --etf-db $ETF --trade-dates $DATES --log-dir data/logs
```

- ①**补写漏跑买入**:对 `exec_date <= 结算日` 且没有任何有效买入成交的信号,用 etf_daily **该执行日**官方开盘价追加 confirmed 买入(缺 order 一并补建;取不到价记 `fill_failed`,绝不编价)。这条兜住 09:50 取价失败 / timer 漏跑 / 机器不在线 / 隔日手动补,交易不会永久丢失。
- ②**复核过期 provisional**:对 `exec_date <= 结算日` 仍有有效 provisional 买入的信号,同样用该执行日官方开盘价追加 confirmed 并 supersede 旧行(不再要求复核当天恰好跑到)。
- ③当天是 D+10:用收盘价追加 confirmed 卖出成交,`net = 10000 + 该口径利润`;无有效买入成交的持仓拒绝结算(只记 `sell_skipped_no_fill`)。
- 幂等:同一天重跑 `buy_confirmed=0 buy_backfilled=0 sell_settled=0`。
- **同 ETF 单标的上限同守(2026-12-27 #451 / 2026-12-28 #458)**:1a 补写前先跑同一守卫——该 ETF 未平仓累计买入 + 本笔 > 2 万元,或执行日当日已买,则记 `skipped/duplicate_position` 不补写;多个漏跑信号同标的时按 `exec_date` 先后补到 2 万为止,超过后记跳过。已判 `duplicate_position` 跳过的信号由 `missing` 查询的 `NOT EXISTS(... reason='duplicate_position')` 排除,是**终态**(防 09:50 正确跳过的信号在 22:50 又被补一笔,守卫失效)。
  - **边界(诚实标注,2026-12-27 审查补)**:①**settle 回溯补写的上限判定用「补写时点的当前持仓」**,不是「该信号原执行日那一刻的持仓」——历史漏跑的信号可能因后来才出现的持仓被过度跳过;这是回溯补写的固有时序限制,不是 bug。②**`duplicate_position` 终态只保证 settle 漏跑补写这条路径**(防 22:50 回头补写);**手动** `buy_fill --date=<历史日>` 重跑时不走终态排除,仍会按当时的持仓条件重新判定(若遮挡仓已平则可能真买)——重跑历史日需人工确认持仓现状。

### 生产开关

默认**不写库**:必须 `SIM_TRADE_ENABLED=1`(timer 里设置)或手动加 `--force`。这是防误触发的保险。

### 日志

每天一个 `data/logs/sim_trade_run_YYYYMMDD.jsonl`,逐阶段追加运行统计。**本阶段不接 notify/邮件/飞书**。

## 5. 历史回填与复盘

```bash
# 回测口径(K=1, PRD 545 笔那组):信号日 <= 20260910
$PY scripts/sim_trade_backfill.py --db /tmp/sim_bt.db --data-dir $DATA --etf-db $ETF \
  --trade-dates $DATES --fee backtest --asof 20260910

# 页面卡口径(K=1, etf_main 费率, 含未平仓估值标记)
$PY scripts/sim_trade_backfill.py --db /tmp/sim_page.db --data-dir $DATA --etf-db $ETF \
  --trade-dates $DATES --fee etf_main --mark-open

# 复盘(两种口径; 默认只算已平仓, --include-marks 与页面卡同 n)
$PY scripts/sim_trade_review.py --db /tmp/sim_page.db --caliber calc --include-marks
$PY scripts/sim_trade_review.py --db /tmp/sim_page.db --caliber real --include-marks
```

- **一份账本只能装一种回填口径**(`signal_id` 不含费率档,混跑会被幂等吞掉一半行):脚本检测到其他口径的
  回填行会直接拒绝,要求换独立 `--db`。
- **回填默认写 `/tmp/sim_trade_backfill.db`**(2026-11-21 F6):`data/sim_trade.db` 是 live 触发器专用账本,
  回填必须显式 `--db` 指定;目标库里已有 live 信号(`source<>'backfill'`)时直接报错拒绝(防回填的
  plan_hash 不同经 supersede 语义压掉实盘行)。
- 2026-11-20 云上实测对账(云上数据 11-20 23:11 那批):
  - 页面卡口径:`n=586 / ret 144.7282% / dd 20.9296%`,与云上 `latest_posrating.json` K1 卡
    (144.7282 / 20.9296 / 586)**逐位一致**;
  - 回测口径(信号日 <= 20260910):`n=549 / +156,592.9988 / rmh 156.593%`;
    与 PRD 2026-09-10 的 545 笔 / +158,397 / 158.40% 差 4 笔(产物 11-20 已重算,属历史数据漂移,不是脚本错)。
  - 锚点旧值 585 / 146.43% / 19.23% 是 11-20 07:09 的产物,当天 23:11 更新后页面本身已变成 586 / 144.73% / 20.93%。

## 6. systemd 单元样本与现状(2026-12-03 批 6 收口)

> **现状**:4 个账本 timer 已在云上安装(signal/buy_fill/sell_order/settle,2026-11-21,见安装报告);
> 展示层 export timer 见 §10,样本同目录。**执行器/适配层/mock/对账/合规代码已实现**(见 §后续阶段与
> `README.md` 实现状态表),但执行器 5 个 stage timer 仍**只有样本、未安装**(`executor-systemd-sample.md`)。
> **状态更新(2026-12-04 00:00)**:执行器 5 个 stage timer(place 09:15 / confirm 09:45 / tail 14:57 /
> sell 14:58 / summary 15:05)+ 到期提醒 14:50 + mock 对账 23:05 共 7 个 timer 已在云上安装
> (`executor-systemd-sample.md` §0.0);service 未启用、AUTO_EXEC=false。上一句「未安装」是 2026-12-03 历史状态。

放 `docs/ops/systemd/` 下的 5 个文件:`trade-sim-trade@.service` + 4 个 `.timer`。
安装前必须先核当天定时任务清单(§14),并确认账本路径、`SIM_TRADE_ENABLED=1`、日志目录权限。
安装示例(明确要用户拍板后才做):

```bash
sudo cp docs/ops/systemd/trade-sim-trade*.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now trade-sim-trade-signal.timer trade-sim-trade-buy-fill.timer \
  trade-sim-trade-sell-order.timer trade-sim-trade-settle.timer
systemctl list-timers 'trade-sim-trade-*'
```

时点与现有任务的关系(2026-11-20 现状):signal 22:45 与 settle 22:50 在盘后任务(15:35/16:00/17:50/20:35/22:00)
之后、23:00 安全窗口之前;buy_fill 09:50、sell_order 14:55 在盘中,只写独立账本库,不碰采集/评分库。

## 7. 机检闸门

```bash
$PY scripts/check_sim_trade_append_only.py          # 默认扫脚本所在 scripts/ 目录
```

三层检查:①静态扫 `scripts/sim_trade_*.py` 里的 `UPDATE sim_trade_*` / `DELETE FROM sim_trade_*` /
`INSERT OR REPLACE ... sim_trade_*`(跳过触发器 DDL 和文档字符串;**扫描范围只认 `sim_trade_*.py`,不是全仓
`scripts/**/*.py`;目录里 0 个目标文件直接 FAIL**——`--scripts-dir` 指错目录时会当场报错,不再空转假绿);
②结构检查(8 触发器 + `PRAGMA integrity_check`);③临时库动态实测(4 表 × UPDATE/DELETE + REPLACE 必须全部
ABORT,行数不变)。任一不过 `pass=false` 非零退出。

## 8. 回滚

账本链路本身不改既有生产数据、不接通知;回滚 = 停 4 个账本 timer(`systemctl disable --now
trade-sim-trade-{signal,buy-fill,sell-order,settle}.timer`)+ 不合并新代码。
执行器 timer 尚未安装(只有样本),无需停。
> **状态更新(2026-12-04 00:00)**:执行器/提醒/对账 7 个 timer 已安装(service 未启用)。
> 回滚时**除停 4 个账本 timer 外**,还要停 `trade-nextday-exec@*.timer`(5 个 stage)、
> `trade-sell-due-reminder.timer`、`trade-sim-reconcile.timer`;上一句「尚未安装」是 2026-11-20~12-03 历史状态。
账本库是独立文件(`data/sim_trade.db`),删掉重建不影响任何既有数据(删除前按 §25 先备份)。

## 9. 已知限制(第一阶段,装 timer 前必读)

1. **timer 全部 `Persistent=false`**:机器休眠/关机/重启错过的时点不会自动补跑。
   - 买入侧已由 settle 兜住:settle 会把 `exec_date <= 结算日` 的缺失买入按 etf_daily 官方开盘价补写,
     过期 provisional 也补成 confirmed;但**前提是之后至少跑过一次 settle**。
   - 卖出侧仍只认 `sell_due_date` 当天:漏了卖出日的 settle 需要手动
     `--stage sell_order --date <该卖出日>` / `--stage settle --date <该卖出日>` 重跑。
   - **缺日巡检已补(2026-12-03 G2)**:`scripts/check_sim_trade_days.py` 断言最近交易日
     signal/buy_fill/sell_order/settle 各有 `trigger_run` 事件(payload `{stage,date}`),缺任一已到点
     交易日即 FAIL 并告警(schedule_monitor 以 `--strict` 运行,历史欠账不再只记 WARN;dedup key `sim_missing_{stage}_{date}`),
     **告警档位按阶段分(2026-12-23 P0-2)**:signal/buy_fill 缺日 = 次日无买入计划/成交未落账 → critical
     立即直发(`--tier critical + --severe`,不进 23:25 日摘要队列);sell_order/settle 保持 warning 入聚合批,
     已并入 `schedule_monitor.sh` 每 15min 尾部检查(不新增 unit)。**自动补偿重跑未做**(本批只
     检测不写账本);卖出侧漏跑仍需按上文手动 `--stage sell_order/settle --date <该日>` 重跑。
     本次不安装 timer,也不改 `Persistent`(开机晚跑会用盘中任意价冒充 09:30 开盘价,方向是错的)。
2. **实时价边界**:盘中真实抓价(`_fetch_intraday_open_prices` / 东财 spot)本阶段只用合成数据测过,
   还没有一次真实盘中实跑;装 timer 前必须补一次真实取价验证。
   - **解释器已修(2026-12-03 G1)**:云上 `trade-sim-trade@.service` ExecStart 由 `/usr/bin/python3`
     (无 akshare)改为 `trade-data-signal/.venv/bin/python`(akshare 1.18.64),`daemon-reload` 后
     `systemctl cat` 已确认,timer 时点未变;真实盘中取价仍需 09:50 实跑一次才有证据。
3. **裸 `sqlite3.connect` 绕过 append-only**:见 §2 已知限制,所有读写必须走 `db.connect()` / `db.init_db()`。
4. ~~**K>1 扩展待办**~~ **已收口(2026-12-03 批 6 G3)**:生成器增 `--k`(默认 1,K>1 计划输出多项并带
   `k_cap/k_rank`);signal supersede 在 K>1 时按 `(etf_code OR k_rank)` 各档独立、两标的互不顶替,K=1 保持
   原行为;新增 `scripts/tests/test_sim_trade_k_gt_1.py`(K=2 两 signal/两 fill/互不 supersede)。云上仍默认 K=1。
   **审查差集收口(同日)**:①生成器 K>1 按 `etf_code` 去重(同 ETF 多信号只留排序最优一档,空位递补),
   防同标的两次 selected 被 supersede 互顶;②执行器 `stage_place` 校验 K>1 与风控上限(每档一笔独立委托,
   `max_orders_per_day>=K`、`daily_amount_cap>=单档金额`),不匹配 fail-closed exit 2;③K>1 非 `--dry-run`
   生成器需显式 `--allow-experimental`(防误发布两树/R2/通知)。见 README「K>1 与执行器风控」。

## 10. 展示层:admin 私有工作台「模拟交易」tab(2026-11-21)

用户需求原话:「要做到 admin/* 菜单里 给我看」。展示层只读公开静态产物,不新增私有接口、不改 4 个账本 timer。

数据链路:

```
data/sim_trade.db(append-only 账本)
  -> scripts/export_sim_trade.py(只读, 走 db.connect, 原子写)
  -> static-site/data/simtrade.json(公开静态产物)
  -> upload_r2.py upload-data-files simtrade.json(R2 data/ 前缀 + purge)
  -> admin/ops.html 第 7 个 tab「模拟交易」(admin/ops.js 渲染)
```

- **导出脚本** `scripts/export_sim_trade.py`:持仓(有有效买入未平仓;最新价读 etf_daily)、
  成交流水(近 200 条,费用/滑点按 fee_config.real 段)、累计双口径(直接复用
  `sim_trade_review.review`,calc/real 分开不混算)、运行状态(最近 3 个业务日四阶段,
  取 `sim_trade_event` 的 `trigger_run` + 每日 JSONL 日志)、可选回填对照(`--backfill-db`)。
  空库/账本未建立也写合法 JSON(`source.status=missing/empty` + 空数组),前端不白屏。
- **发布脚本** `scripts/simtrade_export_publish.sh`:导出后只上传 `simtrade.json` 一个文件,
  **不跑全量 export/deploy、不推 main**。
- **定时** `docs/ops/systemd/trade-simtrade-export.{service,timer}`:交易日 22:55(settle 22:50 之后),
  `Persistent=false`。手动补跑:`bash scripts/simtrade_export_publish.sh`(脚本经
  `scripts/lib/repo_paths.sh` 按布局自动解析两根, 无需手写 REPO/GIT_REPO; 云上手跑请在代码仓
  目录执行)。
- **前端** `static-site/admin/ops.html` 导航新增 `data-tab="simtrade"`;`ops.js` 的 `loadSimTrade()`
  取 `/data/simtrade.json`(404 按「账本运行中,暂无记录」处理,不进全局错误条)。
  四个区块:当前持仓 / 成交流水 / 累计指标双口径 / 每日运行状态;回填对照未配置时显示原因。
- **持仓表口径角标(2026-12-27 #451,只增不改旧)**:①非 legacy 且 `buy_fill_rule==='backfill_etf_open'`(quote_at_action 下 09:50 无 bar、22:50 settle 用当日开盘价兜底,`feasibility_status=unverified_no_bar`)→ 成本价旁挂「开盘价兜底(09:50无bar)」角标(hover 说明不等于 09:50 可成交价)。**判据只用 `buy_fill_rule`**(`ops.js` 的 `isOpenFallbackFillRule` 纯函数),不用 `buy_price_kind==='open'`——open_0930 回切模式(`fill_rule='open_0930'`)与 12-03 legacy 旧账的 price_kind 也是 open,会被误标;数据由 `export_sim_trade.py` 新增 `buy_fill_rule` / `buy_feasibility_status` 字段提供;②同一 `etf_code` 出现 >1 行时加一行口径说明「同标的多笔=不同信号日各一笔,按各自到期日卖出,不是同日重复买入;2026-12-28 起同一 ETF 未平仓累计买入不超过 2 万元(#458),超过后新信号跳过」(前端按 positions 自行 group,不改账本行)。
- **测试**:`python -m pytest -q scripts/tests/test_export_sim_trade.py`(空库/原子写/双口径与
  review 逐字段一致/运行状态合并);前端 `node --check static-site/admin/ops.js` +
  `node --test scripts/tests/test_ops_open_fallback_badge_20261227.cjs`(角标判据判别力:
  backfill_etf_open 真 / open_0930 假 / legacy 假)+ 浏览器冒烟。
- **回滚**:删 `trade-simtrade-export.timer/service` + daemon-reload 即停止每日导出;
  已生成的 `simtrade.json` 可删(公开产物,不影响账本),前端 tab 退化为空态。

## 后续阶段(2026-11-30)

触发器日志(逐笔「决策→执行」记录、成交↔触发器双向关联)已按 `sim-trade-trigger-log-design-20261130.md` 实施:账本扩为 5 表 / 10 触发器,`sim_trade_fill.trigger_id` 为同事务反向指针。
