# 交易日历 2027 年底断档根治(2026-12-23)

分支 `feat/trade-calendar-2027-20261223` · 报告=本体 + 生成脚本 `scripts/extend_trade_calendar.py`
+ 测试 `scripts/tests/test_trade_calendar_2027_20261223.py` + 配套 commit(§23.5 四件套)。

## 1. 事故与三验(§5.9)

- **问题真实**: 2026-12-22 22:45 云上 sim-trade signal 阶段 exit=1
  「交易日历不足: 无法计算 20261222 的 D+10 卖出日」(`scripts/sim_trade_trigger.py:492`);
  云上 `data/trade_dates.txt`(数据树 `/home/ubuntu/code/trade-data/data/`)只到 20261231,
  mtime 停在 2026-09-12 17:41。
- **根因已定位(生成链审计, 双重断档)**:
  1. **自动刷新链断裂**: 唯一自动刷新方 = `app/calendar.py refresh_trade_dates()`
     (akshare 新浪 `tool_trade_date_hist_sina`), 其唯一入口 `scripts/collect.sh →
     python -m app.scheduler` 在云上**没有任何 systemd 单元挂载**(61 个 timer 逐一核对,
     update_all 走 pipeline.sh 不经 scheduler)——文件 2026-09-12 后再无自动刷新路径。
  2. **上游源滞后**: 新浪源(本机+云上 2026-12-23 实测, 云上 venv 直连成功)最晚
     20261231;baostock `query_trade_dates` 同测也只到 20261231。而 2027 年官方节假日
     安排**已于 2026-11-05 发布**(国办发明电〔2026〕10号)——源未收录, 刷新成功也补不出 2027。
- **机制可达**: 补 2027 交易日历后 `nth_trading_day_after(dates, "20261222", 10)` 可算
  (实测=20270106), exit 路径解除。

### 1.1 §14 应急时点留痕(主控补记, 审查 F1; 参照 memory emergency-heal-respect-schedule-window)

- **现象**: 2026-12-23 10:38(交易日盘中)对云上生产 `/home/ubuntu/code/trade-data/data/trade_dates.txt`
  直接补 2027 段(单文件原子写, 备份先行, 详见 §4)。属应急止血: 不补则当晚 22:45
  sim-trade D+10 计算必再 exit=1。
- **时点核查**: 该操作非全量 export+deploy, 不推 main; 写目标为数据树日历单文件,
  与盘中 intraday 定时任务(写 DB/JSON 产物)目标不同。
- **重叠与实际影响**: 与 `trade-intraday-snapshot` 定时窗口重叠约 0 分钟(单文件秒级写完,
  reviewer 云上核验 61 个 timer 无任何单元写该文件, 零冲突实测); 属踩线执行,
  按应急留痕口径补记本段, 用户已通过「处理」指令授权本次日历修复。

## 2. 2027 数据来源(权威, 不瞎编)

国务院办公厅《关于 2027 年部分节假日安排的通知》(国办发明电〔2026〕10号, 2026-11-05),
原文实测拉取自 `https://www.gov.cn/zhengce/content/202611/content_7085101.htm`(2026-12-23):
元旦 1/1-1/3;春节 2/5-2/13(调休上班 1/31、2/14);清明 4/3-4/5;劳动 5/1-5/5(5/8 上班);
端午 6/9;中秋 9/15;国庆 10/1-10/7(9/26、10/9 上班)。

A 股开市规则(历史一致): 交易日 = 周一~周五 − 放假区间;**调休上班的周六/周日股市不开市**
(2027-01-31/02-14/05-08/09-26/10-09 为工作日但非交易日)。推得 **2027 年 243 个交易日**
(20270104..20271231), 逐节假日边界日抽查见测试 E1(如 20270131 非交易日、20270215 开市、
20271008 开市)。央视网 2026-11-05 报道(「9 天超长春节假期」)与春节区间互证;交易所历年
休市通知与国办通知逐日一致。**单一权威源 + 规则推导**, 未从任何未经核实的第三方日历抄表。

## 3. 改动清单

| 文件 | 改动 |
|---|---|
| `data/trade_dates.txt` | 追加 2027 年 243 个交易日(8797→9040 行, 只追加不删改, 原子写) |
| `scripts/extend_trade_calendar.py`(新) | 按国办节假日安排补未来年份交易日;`--dry-run`/`--verify`;官方未发布的年份**拒绝生成** |
| `app/calendar.py` | `refresh_trade_dates` 由「整文件覆盖」改为「源返回 ∪ 既有缓存」**并集合并**——根治「源滞后时 refresh 洗掉已补的未来年份」的复发路径 |
| `scripts/check_data_gap_alerts.py` | 新增 checker 19 `check_trade_calendar_horizon`: 未来交易日 <30 → warn / <10 → severe(key 分层), 挂既有 22:35 trade-check-data-gap 定时, 登记 registry #56 |
| `scripts/tests/test_trade_calendar_2027_20261223.py`(新) | E1 官方表推算/E2 追加语义/E3 并集合并/E4 分级判定/E5 D+10 验收, 15 用例全绿 |
| `app/collector/fund_pct.py` | 注释「覆盖 1990-2026」过时表述更新(无逻辑改动) |
| `docs/ops/alert-checker-registry-20261015.md` | 登记 checker 19 四元组(row 56) |

## 4. 副本清单与同步(§22/§25)

| 副本 | 处置 | 验证 |
|---|---|---|
| 云上 `/home/ubuntu/code/trade-data/data/trade_dates.txt`(**生产权威**, 22:45 systemd unit 直读) | 已补 2027(2026-12-23 10:38, 备份先行) | `--verify` PASS + 云上干跑 D+10 全可算(见 §5) |
| 云上 `/home/ubuntu/code/trade-data-signal/data/trade_dates.txt`(clone 种子) | **不动**——手改会让云上 git pull 被挡(cloud-tracked-rewrite-blocks-pull);merge 后由 git pull 自然更新 | 待 merge |
| 本机 `/Users/linhuichen/code/trade-data/data/trade_dates.txt`(本地数据树) | 已补 2027 | `--verify` PASS, 9040 行 |
| 本仓 `data/trade_dates.txt`(git 跟踪, 本分支) | 已补 2027, 随 commit 入库 | `--verify` PASS |
| 本机主检出 `/Users/linhuichen/code/trade/data/`(共享工作区) | **不手改**(避免主检出留 M 脏文件干扰主控 merge);merge 后由 git 自然更新 | 待 merge |

云上备份(§25): `/home/ubuntu/backups/trade_dates.bak-20261223-pre2027.txt`(8796 行,
diff 逐位一致后确认可恢复);恢复命令 `cp <备份> /home/ubuntu/code/trade-data/data/trade_dates.txt`。
本地备份 `/tmp/trade_dates.bak.local-20261223`;git 历史本身即第三重备份。

## 5. D+10 干跑验收(不碰生产数据)

云上 trade-data venv + 生产日历(补 2027 后), `load_trade_dates` + `nth_trading_day_after`
逐信号日实测(2026-12-23 10:39): 20261222→20270106, 20261223→20270107, 20261224→20270108,
20261228→20270112, 20261229→20270113, 20261230→20270114, 20261231→20270115 —— 全部可算,
`next_trading_day` 亦全可算;断档态(只到 20261231)复现返回 None = 事故口径吻合。
今晚 22:45 signal 阶段的 exit=1 路径解除。

## 6. 举一反三: trade_dates.txt 消费方清单(§23.3)

全仓 grep(2026-12-23)逐个核对「未来日期外推」能力, 断档影响面:

| 消费方 | 未来外推 | 断档影响 | 现状 |
|---|---|---|---|
| `scripts/sim_trade_trigger.py`(:461 next_trading_day 买入日 / :490 D+10) | 是 | **事故本体**(exit=1) | 已修复(§5) |
| `scripts/sim_trade_backfill.py`(:146/:151 同款 next/D+10) | 是 | 补跑同型失败 | 已修复 |
| `scripts/nextday_plan_generator.py`(:801 buy_date 下一交易日 / :990 D+10 sell_date) | 是 | 计划无法生成 | 已修复 |
| `scripts/nextday_exec.py`(:794 只读最近 N 交易日回看) | 否 | 2027 起日历缺今日→退化 | 已修复 |
| `app/calendar.py` 全体消费方(update_all 闸门/collector/mootdx/fund_pct/upload_r2/standby_sync/scheduler) | 是(is_trading_day) | **2027-01-01 起全判非交易日→采集链整体停摆**(比 sim 事故更大);lag_trading_days 走护栏①回退自然日 | 已修复 |
| `scripts/check_data_gap_alerts.py`(_trading_days_gap 历史滞后) | 否 | 回退自然日(护栏已有) | 不受影响 |
| `scripts/check_exec_timers_fresh.py` / `check_sim_trade_days.py` / `check_fof_backfill.py` | 否 | 只取 ≤今日 / 有「日历不覆盖 today → rc=2 不猜」护栏 | 不受影响 |
| `docs/auto-trade/scripts/exec_*.py`(文档侧脚本) | 是 | 与主链同源同修 | 已随主链修复 |
| `scripts/backup_state_capture.py`(:197 前缀) / `upload_r2.py`(日历窗口) | 否 | 备份/窗口窗口展示 | 不受影响 |

**根治层防复发**: checker 19 余量守卫(未来 <30 warn / <10 severe, 每交易日 22:35)——
2027 年底再断档前 ~6 周即告警, 不再等 D+10 失败才被发现。另: 新浪源收录 2027 后,
refresh 并集语义会自动把源版并入(若源表与官方推算有出入, 以文件既有=官方表为准, 源不回删)。

## 7. 边界维度清单(tester skill §5.3.1 七轴, 供 reviewer §10.8 独立复核)

| 维度 | 测/不测 | 说明 |
|---|---|---|
| 输入域 | 测 | E1 全 243 交易日逐个判工作日 + 13 个节假日边界日;官方未发布年份拒绝生成(E1) |
| 状态组合 | 测 | E3 源滞后/源收录两态;E4 余量 243/20/5/0 四档 + 日历缺失 |
| 时序 | 测 | E2 幂等(重复补历零变化)、只追加不改既有;E5 断档态→补后态对照 |
| 上下游依赖 | 测(核心路径) | E5 用 sim_trade_trigger 真函数 + 仓内真日历;云上生产日历干跑(§5)。不测: refresh 实网调用(已由既有 #328 语义覆盖, 本改动只动合并策略且以桩覆盖) |
| 极端值 | 测 | 余量 0(事故真实态)、日历缺失空集;文件缺尾换行(load_calendar 兼容 strip) |
| 回退路径 | 测 | 云上备份+恢复命令(§4);--verify 缺 2027 时 exit 1 可作部署后验收断言 |
| 并发与重入 | 不测 | 文件为 append-only 事实表, 写侧仅 extend 脚本(原子 rename)与 refresh(原子 rename)各单点;无并发写方(云上 collect.sh 未挂载, update_all 不刷新日历);若未来并发, last-writer-wins 且两边均为「∪既有」语义, 无丢日期路径 |

## 8. 遗留与建议(上报主控)

1. **merge 时效**: 今晚 22:45 前云上数据树日历已生效(§4 第 1 行), 信号阶段可直接跑通;
   `calendar.py` 并集修复需 merge 入 main 后云上 git pull 才生效——期间云上若有人手动跑
   `collect.sh`/`app.scheduler`(旧覆盖语义)会把 2027 洗掉, 云上无定时挂载此链(已核 61 timer),
   风险=仅手动触发;建议尽快走 main-merge。
2. **每年补历运营**: 2028 官方安排发布后(通常 11 月), 把新表加进
   `extend_trade_calendar.py HOLIDAY_TABLE` 再跑一次;checker 19 会在余量 <30 时提前 ~6 周提醒。
3. 新浪源收录 2027 后可跑一次 refresh 验证并集语义真生效(E31: 用环境反证——
   refresh 后文件仍含 2027 段)。

## 9. 复现段

- 事故态复现: `python -c "import sys;sys.path.insert(0,'scripts');from sim_trade_trigger import nth_trading_day_after as f;print(f(['20261222','20261231'],'20261222',10))"` → None
- 补历+验收: `python scripts/extend_trade_calendar.py --verify`
- 测试: `python -m pytest -q scripts/tests/test_trade_calendar_2027_20261223.py`(15 passed)
- 全量: `python -m pytest -q scripts/tests/`(结果见 commit message, 末行原样)
