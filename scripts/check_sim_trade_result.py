#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sim_trade_result.py — 仿真链「业务结果」对账看门狗(P0-1, 2026-12-23)。

【为什么需要它(病灶, 2026-12-23 事故)】
  既有 `check_sim_trade_days.py` 只判「四阶段有没有跑」——它只看 `sim_trade_event` 里有没有
  `trigger_run` 事件, **不判 payload 业务量**。2026-12-23 09:50 实测: buy_fill 的 trigger_run
  payload 是 `signals=0 / orders=0 / fills=0`, 任务 exit 0 → 监控判「健康」, 但当天计划里明明
  有买入(159059), 结果既没有定格 signal、也没有成交。`check_sim_trade_fills.py` 只在有成交时
  才通知, 零成交天然静默(`:335-337` 无新成交 → exit 0 零输出)。**全仓没有任何脚本同时消费
  「期望买入计划」与「仿真账本 signal/fill」两头** ⇒ 「计划要买、账本空、系统判健康」的告警盲区。
  本检查器就是补这条链: 期望(计划) → 定格(signal) → 成交(fill) 逐标的对账。

【判定口径(三方对账, 全部以 DB/产物权威)】
  · 业务日 D = 计划里的买入执行日(= auto_trade_steps 的 date / nextday_plan 的 buy_date,
    也 = sim_trade_signal.exec_date)。
  · **期望买入 expected**:
      - 主源 `static-site/data/auto_trade_steps.json`: `steps[]` 中 `date==D 且 action=="buy"`
        的条目, 按 etf_code 去重(seq1/2/3 三个档位属同一标的, 只算 1 笔);保留 backfilled 标记。
      - 交叉核对 `static-site/data/nextday_plan.json`: `plan[]` 中 `buy_date==D` 的条目并集
        (计划变更/步骤表缺行时兜住);两头都取不到且计划明确 empty → expected=0 不告警。
      - `--as-of` 时, 步骤按 `updated_at <= as_of` 过滤, 防「事后回填把期望补出来」;
        时间戳缺失/不可解析 → 保留该条(宁可报, 不静默)。
  · **实际定格 signals**: `v_sim_signal_effective` 视图, `exec_date==D`, `frozen_at<=as_of`。
  · **实际成交 fills**: `v_sim_fill_effective` JOIN `sim_trade_order`, `order.side=='buy'` 且
    `fill.fill_date==D`, `fill.created_at<=as_of`。
  · **失败事件(合法失败, 不重复告警)**: `sim_trade_event` 中 `fill_failed`(含 reason=no_price/
    broker_error/broker_rejected 等)与 `limit_pending`(限价单在途, 待 22:50 settle 判定),
    通过 order→signal 归到 `exec_date==D` 的标的; `event_at<=as_of`。
  · **判定(逐标的)**:
      1) 期望里有该 etf, 但 D 日无有效 signal ⇒ critical `sim_result_signal_missing|D|code`;
      2) 有 signal(或期望)但 D 日无买入 fill, 且该标的当天**没有**失败事件/在途事件
         ⇒ critical `sim_result_fill_missing|D|code`(含「部分成交未完成」: N 期望只成交 M<N);
      3) expected==0 且无任何 signal ⇒ 空计划, 不告警(rc=0);
      4) 有合法失败事件(如取不到价)→ 本检查器不重复告警(由 triggers 自身 price_unavailable
         通道负责), 避免双报。
      5) **回填链标注(P1-1, #423, 2026-12-24)**: 期望只来自 `auto_trade_steps` 的
         `backfilled=true` 历史回填行(且当日 nextday_plan 里没有该标的)时, 标题加
         `[回填链]` 前缀。两链分叉仍是真事实(必须报), 但**不是当日新故障**——历史回填
         不会补 simulator 信号, 收到告警先核对 nextday_plan 是否本就没有该笔计划。
         非回填(当日真实计划)保持原标题不变。
      6) **回填链追补后自动消警(#411, 2026-12-25)**: buy_fill 把回填买入行在下一个动作时点
         补执行成 `source=backfill` 的 signal(exec_date=追补日 D, signal_date=prev_trading_day(原 buy_date)
         即原信号日, backfill_orig_date=原 buy_date)。
         对账原 buy_date 这一天时, 若存在该标的的追补 signal(backfill_orig_date==原 buy_date), 视为
         「回填链已补执行」不再判缺失(其成交在追补日 D 独立对账); 超窗未补(无追补 signal)仍报 `[回填链]`。
  · **`--as-of <ISO>`**: 只看该时点前写入的记录(signal.frozen_at / fill.created_at /
    event.event_at / steps.updated_at 全 <= as_of), 并作为 now 判定是否到点——
    防「人工补跑把历史修绿」掩盖事故(事故回放用例 ⑤)。缺省不截断(=实时视图)。
  · **时间门控**: D 日 10:05(buy_fill 09:50 + GRACE 15min)后才判; schedule_monitor 每 15min
    一拍, 从 10:05 起每轮轻量重判(仅 4 条只读 SQL + 小 JSON), 6h 去重防轰炸; 15:20 后仍重判,
    填补「上午漏拍/成交晚到」的窗口。默认 D = 最近的「已过 10:05」交易日;`--date` 显式指定。
  · **非交易日门控(2026-12-24 F2 返修)**: `--date` 缺省时, 今天不在交易日历(周末/节假日)
    → rc=0 不判定不告警; 日历最新日期<今天(日历陈旧) → rc=2 提级(不把取不到日历当休市)。
    病灶: 本脚本由 schedule_monitor 每 15min 调, 周末 target=最后交易日但计划文件已翻页 ⇒
    旧逻辑 rc=2 每 6h 一条(约 4 封/日,长假日×天数累计)= 误报。
  · **期望源可用性(同日 F2 返修)**: steps 为空/翻页时按「当日证据」区分 ——
    nextday_plan.date==D(那天 22:30 已生成/翻页)或 signal_kelly_day_snapshot.days 含 D
    (哪怕空数组) ⇒ 正常空计划 rc=0 继续判(实际 signals/fills 仍逐条核对); 证据全缺/坏
    ⇒ rc=2 提级(这才是「读不到/写坏」的真不可判定)。
  · **边界诚实**: 本检查器只判「计划→定格→成交」这一条买入链的**业务量**, 不判价格是否真实
    可成交(归 L65/execution-semantics-contract)、不自动补跑。计划源自身失败
    (22:30 nextday_plan 生成失败)由其自身通道告警; 本检查器在「步骤表缺失/为空 且
    nextday_plan/快照均无该日证据」时 rc=2(见【输出】), 不把读不到/写坏当空计划。

【卖出侧对账(#427, 2026-12-24 补「D+10 计划卖出但零成交仍判健康」盲区)】
  病灶: `check_sell_due_reminder.py` 只在到期日 14:50 提醒人工确认, 不验证 settle(22:50)后
  到底有没有成交; 12-23 真实链 position_insufficient 卖出失败即此缝。卖出侧与买入侧共用
  同一条「期望→实际→合法失败」三方对账, 只是时点与来源不同:
  · **到期日 S** = `sim_trade_signal.sell_due_date`; 判定门控 `SELL_CHECK_AFTER=15:05`
    (sell_order 14:55 + 10min 余量; 任务书允许 14:58 后, 这里留到 15:05 防 14:55 阶段
    仍在事务中提交前误判)。默认 S = 最近的「已过 15:05」交易日: 15:05 前判上一交易日
    (此时该日 settle 22:50 已完成, 是终态), 15:05 后判当日; `--date` 显式补判历史日。
  · **期望卖出(expected_sell)**:
      - **权威源 `sim_trade_signal`**: `sell_due_date==S` 的有效 signal(未被 supersede);
        `--as-of` 时 `frozen_at<=as_of`(观测时点后定格的行不算当时应有)。
      - **补充源 `auto_trade_steps.json`**: `action=="sell" 且 sell_date==S` 且状态仍是
        未落定(pending/submitted/partial/partial_filled)的行; **仅当同 code 且该行的
        `date`(买入执行日)== 账本有效 signal 的 `exec_date`** 才纳入(F4 返修: 只按 code
        会把跨轮同标的的卖出行误并进来, 实测 513650 跨轮误报); `exec_date` 索引也按
        `--as-of` 过滤(frozen_at 晚于观测时点的 signal 不算当时宇宙)。纯真实链的卖出行
        由 nextday_exec 自身通道负责, 不在此重复报假警。steps 的 status 无 sim 侧回写
        (Phase1 人工), 因此它只作「计划侧补充期望」, 不作为「已卖出」证据。
  · **实际卖出成交 fills_sell**: `v_sim_fill_effective` 等价口径——`sim_trade_fill` JOIN
    `sim_trade_order` 且 `order.side=='sell'`、`fill.fill_date==S`、
    `status IN ('confirmed','provisional')`, 未被 supersede; `created_at<=as_of`。
  · **卖出侧记录必须分三类(F1 返修, 2026-12-24; 不能一律当「已解释」)**:
      - **在途(可自愈, 不报)**: `limit_pending`(限价在途)、`price_unavailable`(14:55 引擎
        不成交, 等 22:50 settle)、`sell_partial`(部分成交)。
      - **sell_order 阶段终态失败(不重复报)**: 该阶段 `fill_failed`(broker_rejected/
        broker_unfilled/broker_error 与 position_insufficient 类拒单)或触发行
        skipped/rejected/error —— 阶段自身有 `_alert` 通道。
      - **settle 阶段终态失败(必须报, 不能被当「已解释」)**: 实测 `sim_trade_trigger.run_settle`
        全函数无任何 `_alert` 调用, 云上 sim 单元也无 `EXEC_ALERTS_ENABLED`/EnvironmentFile,
        且过期持仓次日不会重试(sell_order/settle 只扫 `sell_due_date==当日`)⇒ 只把 settle
        失败当「已解释」会让持仓永久 closed=0 卡开却判健康。判据 = `fill_failed` 且 payload
        stage=settle(如 no_etf_daily_close), 或 sell_settle 触发行 error。
      - **无有效买入(合法终态, 不报)**: `sell_skipped_no_fill`(持仓不足前提)/ 触发行
        reason=no_valid_buy_fill。
  · **判定(逐标的, 按「settle 是否已完成」分阶段——2026-12-24 二次返修)**:
      0) settle 完成时点 = S 日 23:00(22:50 settle + 10min);默认日期在次一交易日 15:05 前
         仍判 S(见门控), 所以 15:05 前会补判上一交易日的终态。
      1) 有有效卖出成交 ⇒ 不报;
      2) **settle 未完成(S 日 23:00 前)**: 在途、sell_order 阶段终态失败、无有效买入记录
         都可解释 ⇒ 不报; 有有效买入且完全无记录 ⇒ `sim_result_sell_missing`(早报);
      3) **settle 完成后(>=S 23:00 或次日)**: 该笔有有效买入、到期后仍未被真实卖出
         (closed=0, 次日补卖也算已卖), 且没有「无有效买入」终态 ⇒ critical
         `sim_result_sell_stuck|S|code` —— **此时在途/卖单阶段失败不再解释**(真实主流程
         14:55 失败必写事件、22:50 settle 失败(无 _alert)叠加其后, 若仍 open 就是没人兜底);
         该判定在 code 级成交检查之前, 同一标的另有一笔已卖出时不吞这笔卡开;
      4) 非持仓卡开: 有在途/卖单阶段失败/无有效买入 ⇒ 不报; 其余零成交零记录 ⇒
         `sim_result_sell_missing`。
      S 早于账本起始日 `SIM_LEDGER_FIRST_EXEC_DATE` ⇒ 跳过(账本未开始记账)。
  · **与买入侧关系(F2 返修)**: 两侧各自独立判定、共用一次 DB 读与一次 notify 链路; 输出
    同时给 `date=`(买入业务日)与 `sell_date=`(到期日)。**买入侧期望源不可用时只影响买入侧**
    (整轮 rc=2 表示「买入无法判定」), 卖出侧照常判定/告警并另打 `SIM_RESULT_SELL` 汇总行 ——
    卖出侧以账本为权威, 不依赖计划源; 其唯一补充源 steps 缺失只降级为「无补充期望」。
  · **边界诚实(卖出侧)**: 只判「到期日有没有成交/有没有可解释记录」, 不判成交价是否可成交
    (归 L65)、不判卖后持仓/费用对不对、不自动补卖; steps 里的 `done` 不当作 sim 已成交;
    真实执行链(nextday_exec)的卖单状态不在本检查器范围。
  · **已知窗口限制(登记 #428)**: 默认只判「最近一个已过 15:05 的交易日」, 次一交易日
    15:05 后日期前进, 旧 S 不再自动复查(补判用 `--date S`)。即 sell_stuck 的自动兜底窗口
    = S 15:05 → 次一交易日 15:05; 更久的卡开需手工 `--date` 或并入 #428 的长期复查。

【告警(四元组, 见 docs/ops/alert-checker-registry-20261015.md)】
  · 默认 tier = critical(`notify.py --severe` 直发; 业务结果缺失是用户能直接感知的事故);
  · dedup window = 21600s(6h), dedup key = `sim_result_signal_missing|{date}|{code}` /
    `sim_result_fill_missing|{date}|{code}` / `sim_result_sell_missing|{date}|{code}` /
    `sim_result_sell_stuck|{date}|{code}`(逐标的独立; 同一天首报后复查不再轰炸);
  · 聚合域 = `plan`(次日计划/模拟交易运行面);
  · 首报策略 = 首报必达(新 key 直发; 发送成功才由 notify.py 落去重窗, 未真发出下轮重试)。
  · **不可判定(rc=2)也告警(2026-12-24 P1-2, RCA §7 P1-2)**: `--notify` 下 rc=2 分支同走
    critical + `--severe` 直发稳定键 `sim_result|unobservable|{reason}`(reason 枚举见
    `unobservable()` docstring), dedup 21600s。判不了 ≠ 健康; 旧版由 schedule_monitor
    对 rc=2 只 print。**只 sim_days/sim_result 两支提级, 其余 checker rc=2 保持只打印。**
  **默认 dry 只打印, `--notify` 才真发**(§18 L48: 真发链路先打桩; 自测用 --notify-script 指桩)。
  落签判据 = `notify_sent.py`(真实路由结果, 不看 rc)。
  不发「恢复邮件」(告警消失即自然不再发, 与 check_sim_trade_days.py 同口径)。
  **§5.3.1 三样(卖出侧新增条款)**: ①来源锚点 = 2026-12-23 真实链 position_insufficient
  卖出失败 + #420 实施发现(任务 #427); ②可机检 = `scripts/tests/test_sim_sell_result_check_20261224.py`
  正反例(挂 CI pytest); ③复审期限 = 项目类(仿真账本/到期卖出规则变更时复审)。

【输入依赖】
  `--repo`(默认 pick_repo.data_root())→ `<repo>/data/sim_trade.db`(只读 URI)
  + `<repo>/data/trade_dates.txt` + `<repo>/static-site/data/auto_trade_steps.json`
  + `<repo>/static-site/data/nextday_plan.json`
  + `<repo>/static-site/data/signal_kelly_day_snapshot.json`(仅作空计划翻页证据)。
【输出】stdout 判定行; exit 0=健康/空计划/未到点 / 1=业务异常(已告警) / 2=无法判定。
  期望源「步骤表缺失或为空 且 nextday_plan/快照均无该日证据」→ rc=2(真不可判定);
  有空计划翻页证据(plan.date==D 或快照含 D)则按空计划 rc=0 继续判;
  买入侧 rc=2 时卖出侧仍照常判并输出 `SIM_RESULT_SELL` 汇总行(有异常照发 critical 告警, F2);
  检查器自身未捕获异常也收成 rc=2(不让 traceback 逃逸成 exit=1 被调度链误判「已告警」)。
【用法】
  python3 scripts/check_sim_trade_result.py                     # dry, 最近已到点交易日(买入+卖出)
  python3 scripts/check_sim_trade_result.py --notify            # 真发(critical 直发)
  python3 scripts/check_sim_trade_result.py --date 20261223 --as-of 2026-12-23T10:05:00+08:00
  python3 scripts/check_sim_trade_result.py --date 20261223 --now 2026-12-23T15:20:00+08:00
  # 卖出侧单独补判某到期日(15:05 后或次一交易日 15:05 前)
  python3 scripts/check_sim_trade_result.py --date 20261224 --now 2026-12-24T15:10:00+08:00
溯源: 2026-12-23 RCA(P0-1)「计划有买入但仿真零定格/零成交, 系统判健康」。
"""
from __future__ import annotations

import argparse
import json
import os
os.environ.setdefault("NOTIFY_SOURCE", os.path.basename(__file__))  # #245 批2 W1: 台账 source 溯源
import sqlite3
import subprocess
import sys
import traceback
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).absolute().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)

TZ_NAME = "Asia/Shanghai"
# 仿真账本首个可对账 exec_date: sim-trade timer 2026-11-28 登记上线, 首个 signal 定格在
# 2026-11-30(周一)22:45, 对应 exec_date=下一交易日 2026-12-01。早于该日的 D 不判
# (账本尚未开始记账, 计划≠应有 signal, 强判会给历史日刷假告警)。
SIM_LEDGER_FIRST_EXEC_DATE = "20261201"
CHECK_AFTER = "10:05"          # buy_fill 09:50 + GRACE 15min
SELL_CHECK_AFTER = "15:05"     # sell_order 14:55 + GRACE 10min(#427; 14:58 后判, 留余量防阶段未提交)
SETTLE_DONE_AFTER = "23:00"    # settle 22:50 + GRACE 10min(#427 二次返修: 之后仍 open 报卡开)
DEFAULT_DEDUP_WINDOW = 21600   # 6h: 同一天 10:05 首报后 15:20 复查不再轰炸
UNOBSERVABLE_DEDUP_WINDOW = 21600  # 6h; 不可判定(rc=2)稳定键窗(P1-2, 2026-12-24)
UNOBSERVABLE_KEY_PREFIX = "sim_result|unobservable|"
# 买入侧: 「已交代、不当缺成交」的事件集合 = 失败/在途(fill_failed/limit_pending)
# + 合法终态跳过(buy_skipped_duplicate_position, 2026-12-27 #451 审查 P0)。
# 同 ETF 单标的上限守卫会把「未平仓累计买入超 2 万/当日已买」的新信号记 skipped/duplicate_position,
# 这是设计内终态(不是故障);不纳入集合会被 evaluate() 误判 fill_missing 发假 critical 告警。
FAILURE_EVENT_TYPES = ("fill_failed", "limit_pending", "buy_skipped_duplicate_position")
# 卖出侧事件分类(2026-12-24 审查 F1 返修: 「在途」与「终态失败」必须分开):
#  · 在途(可自愈, 不报) = 14:55 引擎不成交等 settle、限价在途、部分成交;
#  · sell_order 阶段终态失败(拒单/未成交/异常) = 阶段自身有 _alert 通道, 不重复报;
#  · settle 阶段终态失败 = **无告警通道**(sim_trade_trigger.run_settle 无 _alert、云上 unit 无
#    EXEC_ALERTS_ENABLED、过期持仓无重试), 持仓会永久卡开 ⇒ 必须报 `sim_result_sell_stuck`;
#  · 无有效买入(持仓不足前提) = 合法终态, 不报。
SELL_INFLIGHT_EVENT_TYPES = ("limit_pending", "price_unavailable", "sell_partial")
SELL_TERMINAL_EVENT_TYPES = ("fill_failed",)
SELL_NO_FILL_EVENT_TYPES = ("sell_skipped_no_fill",)
SELL_EVENT_TYPES = (SELL_INFLIGHT_EVENT_TYPES + SELL_TERMINAL_EVENT_TYPES
                    + SELL_NO_FILL_EVENT_TYPES)
SELL_EXPLAINED_TRIGGER_STATUSES = ("skipped", "rejected", "error")
SELL_OPEN_STATUSES = ("pending", "submitted", "partial", "partial_filled")


def _localtz():
    try:
        from zoneinfo import ZoneInfo  # py>=3.9
        return ZoneInfo(TZ_NAME)
    except Exception:  # noqa: BLE001 - 退化到固定 +08:00, 不因 tzdata 缺失而无法判定
        return timezone(timedelta(hours=8))


TZ = _localtz()


def parse_dt(raw: str | None) -> datetime | None:
    """解析 ISO 时间到本地时区; 无时区按 Asia/Shanghai; 失败返回 None(调用方决定保守方向)。"""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def parse_now(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(TZ)
    dt = parse_dt(raw)
    if dt is None:
        raise ValueError(f"--now/--as-of 时间无法解析: {raw!r}")
    return dt


def load_trading_dates(path: Path) -> list[str]:
    """读交易日历, 只保留 8 位数字并去重排序; 文件缺失/空 → 调用方判 rc=2。"""
    if not path.is_file():
        raise FileNotFoundError(f"交易日历不存在: {path}")
    dates = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if len(s) == 8 and s.isdigit():
            dates.append(s)
    if not dates:
        raise ValueError(f"交易日历为空: {path}")
    return sorted(set(dates))


def _read_json(path: Path) -> dict | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _pick_existing(*candidates: Path) -> Path:
    """多个候选路径取第一个存在的(生成器同时写 static-site/data 与 data/ 两处, 兼容双布局)。"""
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


def steps_expected(path: Path, date: str, as_of: datetime | None) -> dict[str, dict] | None:
    """从 auto_trade_steps.json 取 `date==D 且 action==buy` 的期望标的(按 etf_code 去重)。

    返回 {etf_code: {"name": str, "backfilled_only": bool}}; 文件缺失/坏 → None(调用方降级)。
    `--as-of` 时 updated_at 晚于 as_of 的条目排除(事后回填不改变事故时点的期望);
    updated_at 缺失/不可解析 → 保留(宁可报, 不静默)。
    """
    doc = _read_json(path)
    if doc is None or not isinstance(doc.get("steps"), list):
        return None
    out: dict[str, dict] = {}
    for st in doc["steps"]:
        if not isinstance(st, dict):
            continue
        if str(st.get("date") or "") != date:
            continue
        if str(st.get("action") or "") != "buy":
            continue
        code = str(st.get("etf_code") or "").strip()
        if not code:
            continue
        if as_of is not None:
            upd = parse_dt(st.get("updated_at"))
            if upd is not None and upd > as_of:
                continue
        rec = out.setdefault(code, {"name": str(st.get("etf_name") or ""),
                                    "backfilled_only": True})
        # 同一标的只要有一条非回填行, 就视为「当日真实计划的期望」而非历史回填
        rec["backfilled_only"] = rec["backfilled_only"] and bool(st.get("backfilled"))
    return out


def snapshot_days(path: Path) -> set[str] | None:
    """读 signal_kelly_day_snapshot.json 的 days 键(YYYYMMDD)集合; 缺失/坏 → None(不作证据)。

    用途(2026-12-24 F2 返修): 当日证据之一 —— 快照里出现 target 日(哪怕是空数组)就证明
    计划生成链那天跑过, 空 steps 属「正常空计划翻页」而不是「期望源不可判定」。
    """
    doc = _read_json(path)
    if not isinstance(doc, dict):
        return None
    days = doc.get("days")
    if not isinstance(days, dict):
        return None
    out = set()
    for k in days:
        s = str(k)
        if len(s) == 8 and s.isdigit():
            out.add(s)
    return out


def plan_expected(path: Path, date: str) -> tuple[dict[str, dict] | None, dict]:
    """从 nextday_plan.json 交叉核对 `buy_date==D` 的条目。返回 (codes|None, meta)。"""
    doc = _read_json(path)
    if doc is None:
        return None, {"available": False}
    plan = doc.get("plan") if isinstance(doc.get("plan"), list) else []
    out: dict[str, dict] = {}
    for it in plan:
        if not isinstance(it, dict):
            continue
        if str(it.get("buy_date") or "") != date:
            continue
        code = str(it.get("etf_code") or "").strip()
        if code:
            out[code] = {"name": str(it.get("etf_name") or "")}
    return out, {"available": True, "plan_date": str(doc.get("date") or ""),
                 "empty": bool(doc.get("empty")), "buy_date": date}


def collect_signals(con: sqlite3.Connection, date: str,
                    as_of: datetime | None) -> dict[str, dict]:
    """D 日有效定格 signal(按 etf_code 聚合)。as_of 只看该时点前写入(frozen_at<=as_of)。

    「有效」= 未被**同一观测时点内可见的**新行 supersede(等价 v_sim_signal_effective,
    但不依赖视图存在, 兼容尚未建视图的旧库)。as_of 语义: 观测时点之后才写入的 supersede 行
    不该把当时有效的旧行顶掉(否则「盘后换了计划」会被误判成事故时点零定格)。
    """
    rows = con.execute(
        "SELECT etf_code, signal_id, frozen_at, supersedes_signal_id "
        "FROM sim_trade_signal WHERE exec_date=?", (date,)).fetchall()
    visible = []
    for code, signal_id, frozen_at, supersedes in rows:
        if as_of is not None:
            frozen = parse_dt(frozen_at)
            if frozen is not None and frozen > as_of:
                continue
        visible.append((str(code or ""), str(signal_id), supersedes))
    superseded_ids = {s for _c, _sid, s in visible if s}
    out: dict[str, dict] = {}
    for code, signal_id, _sup in visible:
        if not code or signal_id in superseded_ids:
            continue
        out.setdefault(code, {"signal_ids": []})["signal_ids"].append(signal_id)
    return out


def collect_buy_fills(con: sqlite3.Connection, date: str,
                      as_of: datetime | None) -> dict[str, dict]:
    """D 日有效买入成交(按 etf_code 聚合)。as_of 只看该时点前写入(fill.created_at<=as_of)。"""
    rows = con.execute(
        "SELECT o.etf_code, f.fill_id, f.created_at, f.price_raw, f.shares_real, "
        "       f.supersedes_fill_id "
        "FROM sim_trade_fill f JOIN sim_trade_order o ON o.order_id=f.order_id "
        "WHERE o.side='buy' AND f.fill_date=? AND f.status IN ('confirmed','provisional')",
        (date,)).fetchall()
    visible = []
    for code, fill_id, created_at, price, shares, supersedes in rows:
        if as_of is not None:
            created = parse_dt(created_at)
            if created is not None and created > as_of:
                continue
        visible.append({"code": str(code or ""), "fill_id": str(fill_id),
                        "price": price, "shares": shares, "supersedes": supersedes})
    superseded_ids = {r["supersedes"] for r in visible if r["supersedes"]}
    out: dict[str, dict] = {}
    for r in visible:
        if not r["code"] or r["fill_id"] in superseded_ids:
            continue
        out.setdefault(r["code"], {"fills": []})["fills"].append(
            {"fill_id": r["fill_id"], "price": r["price"], "shares": r["shares"]})
    return out


def collect_failure_events(con: sqlite3.Connection, date: str,
                           as_of: datetime | None) -> dict[str, list[str]]:
    """D 日与买入相关的失败/在途事件(按 etf_code) → {code: [event_type,...]}。

    通过 order→signal 归到 exec_date==D 的标的; payload 里有 etf_code 的行也认。
    """
    out: dict[str, list[str]] = {}
    placeholders = ",".join("?" for _ in FAILURE_EVENT_TYPES)
    rows = con.execute(
        "SELECT COALESCE(o.etf_code, ''), e.event_type, e.event_at, e.payload "
        "FROM sim_trade_event e "
        "LEFT JOIN sim_trade_order o ON o.order_id=e.order_id "
        "LEFT JOIN sim_trade_signal s ON s.signal_id=COALESCE(o.signal_id, e.signal_id) "
        f"WHERE e.event_type IN ({placeholders}) "
        "AND (s.exec_date=? OR (e.payload LIKE ? AND e.payload LIKE ?))",
        (*FAILURE_EVENT_TYPES, date, f'%"date": "{date}"%',
         '%"stage": "buy_fill"%')).fetchall()
    for etf_code, event_type, event_at, payload in rows:
        if as_of is not None:
            at = parse_dt(event_at)
            if at is not None and at > as_of:
                continue
        code = str(etf_code or "")
        if not code and payload:
            try:
                code = str(json.loads(payload).get("etf_code") or "")
            except ValueError:
                code = ""
        if code:
            out.setdefault(code, []).append(str(event_type))
    return out


def collect_catchup_orig_dates(con: sqlite3.Connection, orig_date: str,
                               as_of: datetime | None) -> set[str]:
    """业务日 orig_date 的回填链追补 signal(#411)对应标的集合。

    追补 signal 的 exec_date=追补日 D(≠ orig_date),但 backfill_orig_date=原 buy_date==orig_date。
    对账 orig_date 这一天时, 只要存在该标的的追补 signal(且 as_of 时点可见), 就视为
    「回填链已补执行」——其最终成交结果在追补日 D 的对账里独立判定, 这里不再重复判
    (避免回填链 [告警] 在追补后仍挂)。旧库无该列 → 返回空集(不误判, 交迁移后自然生效)。
    """
    try:
        rows = con.execute(
            "SELECT etf_code, frozen_at FROM sim_trade_signal "
            "WHERE backfill_orig_date=? AND source='backfill'", (orig_date,)).fetchall()
    except sqlite3.OperationalError:
        return set()
    out: set[str] = set()
    for code, frozen_at in rows:
        if as_of is not None:
            frozen = parse_dt(frozen_at)
            if frozen is not None and frozen > as_of:
                continue
        c = str(code or "")
        if c:
            out.add(c)
    return out


def evaluate(expected: set[str], signals: dict[str, dict], fills: dict[str, dict],
             failures: dict[str, list[str]], date: str,
             backfilled_only: frozenset[str] = frozenset(),
             catchup_codes: frozenset[str] = frozenset()) -> dict:
    """纯判定(无 IO): 返回 {alerts:[{kind,code,key,subject,detail}], stats...}。"""
    signal_codes = set(signals)
    fill_codes = set(fills)
    codes = sorted(expected | signal_codes)
    alerts = []
    for code in codes:
        if code in catchup_codes:
            # #411 回填链已补执行(追补 signal 见 collect_catchup_orig_dates):
            # 成交结果在追补日 D 独立对账, 本日不再判 signal/fill 缺失。
            continue
        in_expected = code in expected
        if in_expected and code not in signal_codes:
            key = f"sim_result_signal_missing|{date}|{code}"
            is_backfilled = code in backfilled_only
            # P1-1(#423, 2026-12-24): 历史回填链的期望缺 signal 不是当日新故障, 标题加
            # [回填链] 标注, 让人一眼分清「回填链两链分叉」与「当日计划真漏定格」。
            tag = "[告警][回填链]" if is_backfilled else "[告警]"
            bf_note = ("\n注意: 该期望只来自历史回填链(backfilled=true), 不是当日实时生成的计划;"
                       " 若确认当日并无实时买入计划, 请核对 nextday_plan.json。"
                       if is_backfilled else "")
            alerts.append({
                "kind": "signal_missing", "code": code, "key": key,
                "backfilled": is_backfilled,
                "subject": f"{tag} 仿真链零定格: {date} 计划买入 {code} 无 signal",
                "detail": (
                    f"业务日 {date} 的计划(auto_trade_steps/nextday_plan)要求买入 {code}, "
                    f"但仿真账本 sim_trade_signal 没有该日有效定格(exec_date={date})。\n"
                    f"大概率 signal 阶段(22:45)漏跑/失败, 或 nextday_plan 与步骤表不一致。\n"
                    f"请查 systemctl status 'trade-sim-trade@signal.service' 与 "
                    f"data/logs/sim_trade_systemd.log, 并核对 static-site/data/nextday_plan.json。"
                    f"{bf_note}\n"
                    f"dedup_key={key}"),
            })
            continue
        if code in fill_codes:
            continue
        if failures.get(code):
            continue  # 合法失败/在途(取不到价/限价在途/拒单) → 由 triggers 自身通道负责, 不双报
        key = f"sim_result_fill_missing|{date}|{code}"
        alerts.append({
            "kind": "fill_missing", "code": code, "key": key,
            "subject": f"[告警] 仿真链零成交: {date} {code} 有信号无成交",
            "detail": (
                f"业务日 {date} 的 {code} 在仿真账本有定格 signal"
                f"(或计划要求买入), 但没有买入成交"
                f"(sim_trade_fill fill_date={date}, side=buy), 且当天没有 fill_failed/"
                f"limit_pending/buy_skipped_duplicate_position 等失败/在途/合法跳过事件"
                f" ⇒ 静默未完成。\n"
                f"期望买入 {len(expected)} 笔, 实际成交 {len(fill_codes)} 笔。\n"
                f"请查 systemctl status 'trade-sim-trade@buy_fill.service' 与 "
                f"data/logs/sim_trade_systemd.log。\n"
                f"dedup_key={key}"),
        })
    return {
        "alerts": alerts,
        "expected": len(expected),
        "signals": len(signal_codes),
        "fills": len(fill_codes),
        "failure_codes": len(failures),
        "ok": not alerts,
        "codes": codes,
    }


def collect_sell_positions(con: sqlite3.Connection, date: str,
                           as_of: datetime | None) -> dict[str, dict]:
    """S 日到期卖出期望(按 etf_code 聚合)。权威源 = sim_trade_signal.sell_due_date==S。

    「有效」口径与 collect_signals 相同: 未被**同一观测时点内可见的**新行 supersede。
    as_of 语义也相同: 观测时点后才写入的冻结/supersede 行不改变当时应有的期望。
    """
    rows = con.execute(
        "SELECT etf_code, etf_name, signal_id, frozen_at, supersedes_signal_id "
        "FROM sim_trade_signal WHERE sell_due_date=?", (date,)).fetchall()
    visible = []
    for code, name, signal_id, frozen_at, supersedes in rows:
        if as_of is not None:
            frozen = parse_dt(frozen_at)
            if frozen is not None and frozen > as_of:
                continue
        visible.append((str(code or ""), str(name or ""), str(signal_id), supersedes))
    superseded_ids = {s for _c, _n, _sid, s in visible if s}
    out: dict[str, dict] = {}
    for code, name, signal_id, _sup in visible:
        if not code or signal_id in superseded_ids:
            continue
        rec = out.setdefault(code, {"signal_ids": [], "name": name})
        rec["signal_ids"].append(signal_id)
        if name and not rec["name"]:
            rec["name"] = name
    return out


def collect_ledger_exec_dates(con: sqlite3.Connection,
                              as_of: datetime | None) -> dict[str, set[str]]:
    """账本有效 signal 的 `code → {exec_date}` 索引(把 steps 卖出行限定在同一笔持仓上)。

    F4(2026-12-24 审查): 只看 code 会把跨轮的同 code 卖出行误并进来(实测 513650 在
    20261230 的卖出行对应的是另一轮持仓)。判据收紧为「同 code 且 exec_date==步骤行 date」。
    `--as-of` 时 frozen_at 晚于 as_of 的 signal 不参与(观测时点后才入账的不算当时宇宙),
    且 supersede 口径与 collect_signals 一致。
    """
    rows = con.execute(
        "SELECT etf_code, exec_date, signal_id, frozen_at, supersedes_signal_id "
        "FROM sim_trade_signal").fetchall()
    visible = []
    for code, exec_date, signal_id, frozen_at, supersedes in rows:
        if as_of is not None:
            frozen = parse_dt(frozen_at)
            if frozen is not None and frozen > as_of:
                continue
        visible.append((str(code or ""), str(exec_date or ""), str(signal_id), supersedes))
    superseded_ids = {s for _c, _d, _sid, s in visible if s}
    out: dict[str, set[str]] = {}
    for code, exec_date, signal_id, _sup in visible:
        if not code or not exec_date or signal_id in superseded_ids:
            continue
        out.setdefault(code, set()).add(exec_date)
    return out


def steps_sell_expected(path: Path, date: str,
                        as_of: datetime | None) -> dict[str, dict]:
    """auto_trade_steps.json 中 `sell_date==S` 且状态未落定的卖出行(补充期望源)。

    文件缺失/坏 → {} (卖出侧以账本为权威, 缺步骤表不影响判定)。
    `--as-of` 时 updated_at 晚于 as_of 的行排除(事后回填不改变当时期望);
    status 缺省视为未落定; done/filled/failed 等终态不纳入。
    每行带 `exec_dates={步骤行 date}` —— 步骤行 date 就是该笔买入执行日, 供 evaluate_sell
    按「同 code 且 exec_date 匹配」限定宇宙(F4)。
    """
    doc = _read_json(path)
    if doc is None or not isinstance(doc.get("steps"), list):
        return {}
    out: dict[str, dict] = {}
    for st in doc["steps"]:
        if not isinstance(st, dict) or str(st.get("action") or "") != "sell":
            continue
        sell_date = str(st.get("sell_date") or st.get("date") or "")
        if sell_date != date:
            continue
        status = str(st.get("status") or "")
        if status and status not in SELL_OPEN_STATUSES:
            continue
        code = str(st.get("etf_code") or "").strip()
        if not code:
            continue
        if as_of is not None:
            upd = parse_dt(st.get("updated_at"))
            if upd is not None and upd > as_of:
                continue
        rec = out.setdefault(code, {"name": str(st.get("etf_name") or ""),
                                    "status": status, "exec_dates": set()})
        if str(st.get("date") or ""):
            rec["exec_dates"].add(str(st.get("date")))
        if not rec["name"]:
            rec["name"] = str(st.get("etf_name") or "")
    return out


def collect_sell_fills(con: sqlite3.Connection, date: str,
                       as_of: datetime | None) -> dict[str, dict]:
    """S 日有效卖出成交(按 etf_code 聚合); as_of 只看该时点前写入的 fill。

    ⚠️ 排除 `price_kind='mark'` 的未平仓估值标记(sim_trade_backfill --mark-open 写的
    side='sell' provisional 行): 它不是真实卖出(v_sim_trade_position 的 closed 口径同样
    排除 mark), 计入会把「没卖」误判成「卖了」= 假绿。
    """
    rows = con.execute(
        "SELECT o.etf_code, f.fill_id, f.created_at, f.price_raw, f.shares_real, "
        "       f.supersedes_fill_id "
        "FROM sim_trade_fill f JOIN sim_trade_order o ON o.order_id=f.order_id "
        "WHERE o.side='sell' AND f.fill_date=? AND f.status IN ('confirmed','provisional') "
        "AND f.price_kind <> 'mark'",
        (date,)).fetchall()
    visible = []
    for code, fill_id, created_at, price, shares, supersedes in rows:
        if as_of is not None:
            created = parse_dt(created_at)
            if created is not None and created > as_of:
                continue
        visible.append({"code": str(code or ""), "fill_id": str(fill_id),
                        "price": price, "shares": shares, "supersedes": supersedes})
    superseded_ids = {r["supersedes"] for r in visible if r["supersedes"]}
    out: dict[str, dict] = {}
    for r in visible:
        if not r["code"] or r["fill_id"] in superseded_ids:
            continue
        out.setdefault(r["code"], {"fills": []})["fills"].append(
            {"fill_id": r["fill_id"], "price": r["price"], "shares": r["shares"]})
    return out


def collect_sell_explanations(con: sqlite3.Connection, date: str,
                              as_of: datetime | None) -> dict[str, dict]:
    """S 日卖出侧记录(按 etf_code) → {code: {inflight, order_terminal, settle_terminal, no_fill}}。

    分类(F1 返修, 2026-12-24):
      · inflight = limit_pending / price_unavailable / sell_partial → 可自愈, 不报;
      · order_terminal = sell_order 阶段的 fill_failed / 触发行 error/rejected/skipped
        → 该阶段自身有 _alert 通道, 不重复报;
      · settle_terminal = settle 阶段的 fill_failed / sell_settle 触发行失败
        → **无告警通道**(run_settle 无 _alert、云上 unit 无 EXEC_ALERTS_ENABLED、过期持仓无
        重试) ⇒ 不能当「已解释」, 有有效买入且仍 closed=0 时由 evaluate_sell 报 sell_stuck;
      · no_fill = sell_skipped_no_fill(无有效买入的持仓不足前提) → 合法终态, 不报。
    事件经 order→signal 归到 sell_due_date==S 的标的; payload 里带 sell 阶段与当日 date
    的行也认(无 order 关联的兜底)。触发行按 business_date==S + sell action 归集。
    """
    out: dict[str, dict] = {}

    def _bucket(code: str) -> dict:
        return out.setdefault(code, {"inflight": [], "order_terminal": [],
                                     "settle_terminal": [], "no_fill": []})

    placeholders = ",".join("?" for _ in SELL_EVENT_TYPES)
    # ⚠️ 必须把事件限定在「卖单」上: 买入的 fill_failed(含 settle 阶段买入复核失败)也会经
    # order→signal 或同 code 的 payload 关联到 sell_due_date==S 的标的; 若按 code+payload
    # 兜底, 同 code 另一轮持仓的买入失败会被误当成卖出侧「已记录原因」而掩盖真静默(F4 同族
    # 跨轮陷阱)。判据 = ①order.side='sell' 且该 signal 到期日==S(settle 卖出失败真实形状
    # 都带卖单 order_id); ②无 order 的卖出阶段事件(order_id IS NULL 且 payload stage 以
    # sell 开头, 如 sell_order 的 sell_skipped_no_fill)走 payload 兜底。
    # etf_code 兜底链: order.etf_code → signal.etf_code → payload.etf_code。真实主流程的
    # sell_skipped_no_fill 是 **orderless + payload 不带 etf_code**(sim_trade_trigger.py:1362
    # 只传 signal_id), 旧实现会因取不到 code 而丢弃 → 无有效买入的合法终态被误判静默。
    rows = con.execute(
        "SELECT COALESCE(o.etf_code, s.etf_code, ''), e.event_type, e.event_at, e.payload "
        "FROM sim_trade_event e "
        "LEFT JOIN sim_trade_order o ON o.order_id=e.order_id "
        "LEFT JOIN sim_trade_signal s ON s.signal_id=COALESCE(o.signal_id, e.signal_id) "
        f"WHERE e.event_type IN ({placeholders}) "
        "AND ((o.side='sell' AND s.sell_due_date=?) "
        "     OR (e.order_id IS NULL AND e.payload LIKE ? AND e.payload LIKE ?))",
        (*SELL_EVENT_TYPES, date, f'%"date": "{date}"%', '%"stage": "sell%')).fetchall()
    for etf_code, event_type, event_at, payload in rows:
        if as_of is not None:
            at = parse_dt(event_at)
            if at is not None and at > as_of:
                continue
        code = str(etf_code or "")
        stage = ""
        if payload:
            try:
                body = json.loads(payload)
                code = code or str(body.get("etf_code") or "")
                stage = str(body.get("stage") or "")
            except ValueError:
                pass
        if not code:
            continue
        b = _bucket(code)
        et = str(event_type)
        if et in SELL_INFLIGHT_EVENT_TYPES:
            b["inflight"].append(et)
        elif et in SELL_NO_FILL_EVENT_TYPES:
            b["no_fill"].append(et)
        elif stage == "settle":
            # settle 阶段终态失败: 无告警通道, 不得当「已解释」
            b["settle_terminal"].append(f"{et}@{stage}")
        else:
            b["order_terminal"].append(f"{et}@{stage or 'sell_order'}")
    tstatus = ",".join("?" for _ in SELL_EXPLAINED_TRIGGER_STATUSES)
    trows = con.execute(
        "SELECT etf_code, status, finished_at, stage, action, reason "
        "FROM sim_trade_trigger "
        "WHERE business_date=? AND action IN ('sell','sell_settle') "
        f"AND status IN ({tstatus})",
        (date, *SELL_EXPLAINED_TRIGGER_STATUSES)).fetchall()
    for etf_code, status, finished_at, stage, action, reason in trows:
        if as_of is not None:
            at = parse_dt(finished_at)
            if at is not None and at > as_of:
                continue
        code = str(etf_code or "")
        if not code:
            continue
        b = _bucket(code)
        if str(reason or "") == "no_valid_buy_fill":
            b["no_fill"].append(f"trigger_{status}@no_valid_buy_fill")
        elif str(stage or "") == "settle" or str(action or "") == "sell_settle":
            b["settle_terminal"].append(f"trigger_{status}@settle")
        else:
            b["order_terminal"].append(f"trigger_{status}@sell_order")
    return out


def collect_open_due_signals(con: sqlite3.Connection, date: str,
                             as_of: datetime | None) -> dict[str, set[str]]:
    """S 日到期、有有效买入成交、但仍未被真实卖出(closed=0)的 signal。

    返回 {code: {signal_id}}。用于 F1「settle 失败无告警通道 → 持仓永久卡开」判定。
    「真实卖出」与 collect_sell_fills 同口径: side=sell、status confirmed/provisional、
    未被 supersede、排除 price_kind='mark'; 但这里不限 fill_date(次日补卖也算已卖, 不再卡开)。
    as_of: buy/sell fill 的 created_at 与 signal.frozen_at 都只看观测时点前写入的行。
    """
    positions = collect_sell_positions(con, date, as_of)
    if not positions:
        return {}
    bought: set[str] = set()
    sold: set[str] = set()
    sig_rows = con.execute(
        "SELECT o.signal_id, o.side, f.fill_id, f.created_at, f.status, f.price_kind, "
        "       f.shares_real, f.supersedes_fill_id "
        "FROM sim_trade_fill f JOIN sim_trade_order o ON o.order_id=f.order_id "
        "WHERE o.side IN ('buy','sell') AND f.status IN ('confirmed','provisional')"
    ).fetchall()
    visible = []
    for signal_id, side, fill_id, created_at, _status, price_kind, shares, supersedes in sig_rows:
        if not signal_id:
            continue
        if as_of is not None:
            created = parse_dt(created_at)
            if created is not None and created > as_of:
                continue
        visible.append((str(signal_id), str(side), str(fill_id),
                        str(price_kind or ""), float(shares or 0), supersedes))
    superseded_ids = {s for _sid, _side, _fid, _pk, _sh, s in visible if s}
    for signal_id, side, fill_id, price_kind, shares, _sup in visible:
        if fill_id in superseded_ids:
            continue
        if side == "buy" and shares > 0:
            bought.add(signal_id)
        elif side == "sell" and price_kind != "mark":
            sold.add(signal_id)
    out: dict[str, set[str]] = {}
    for code, rec in positions.items():
        open_ids = {sid for sid in rec["signal_ids"] if sid in bought and sid not in sold}
        if open_ids:
            out[code] = open_ids
    return out


def settle_completed(date: str, now: datetime) -> bool:
    """S 日 settle 是否已完成(= S 日 23:00 之后; 22:50 settle + 10min 余量)。

    date 解析失败时保守按「已完成」(会多报卡开, 不漏报)。
    """
    try:
        day = datetime.strptime(date, "%Y%m%d").date()
    except ValueError:
        return True
    hh, mm = (int(x) for x in SETTLE_DONE_AFTER.split(":"))
    return now >= datetime.combine(day, time(hh, mm), tzinfo=TZ)


def evaluate_sell(ledger_expected: dict[str, dict], steps_expected: dict[str, dict],
                  ledger_exec_dates: dict[str, set[str]], fills: dict[str, dict],
                  explanations: dict[str, dict], open_signals: dict[str, set[str]],
                  date: str, settled: bool) -> dict:
    """纯判定(无 IO): 卖出侧到期日对账。返回 {alerts, expected, fills, ok...}。

    settled=False(S 日 23:00 前): 在途/卖单阶段失败可解释(settle 还没跑完);
    settled=True(>=S 23:00 或次日补判): 只要还有有效买入且未被真实卖出, 就报 sell_stuck
    ——真实主流程 14:55 失败必写事件、22:50 settle 失败(无 _alert)叠加其后, 仍 open
    就是没人兜底, 在途/卖单阶段失败不再解释。
    steps 补充期望的宇宙判据(F4): 同 code **且** 步骤行 date(买入执行日)出现在账本有效
    signal 的 exec_date 集合里才算本笔; 纯真实链的卖出行(账本从未买过该笔)不在此报假警。
    """
    codes = set(ledger_expected)
    steps_used: set[str] = set()
    for code, rec in steps_expected.items():
        if rec.get("exec_dates") and (rec["exec_dates"] & ledger_exec_dates.get(code, set())):
            codes.add(code)
            steps_used.add(code)
    alerts = []
    for code in sorted(codes):
        exp = explanations.get(code) or {}
        name = ((ledger_expected.get(code) or {}).get("name")
                or (steps_expected.get(code) or {}).get("name") or "")
        name_txt = f" {name}" if name else ""
        src = "sim 账本 sell_due_date" if code in ledger_expected else "auto_trade_steps 卖出行"
        step_note = ""
        if code in steps_used and code not in ledger_expected:
            step_note = (f"\n计划步骤表 auto_trade_steps 该卖出行状态="
                         f"{steps_expected[code].get('status') or '未标'}(未落定)。")
        is_open = bool(open_signals.get(code))
        if is_open:
            # 「有有效买入成交、到期后仍 closed=0」是比「零成交」更强的信号: 即使同 code
            # 另有已成交持仓(code 级 fills 非空), 这笔未平仓也必须报, 不能被 code 级 fills 吞。
            if exp.get("no_fill"):
                continue  # 无有效买入(持仓不足前提) → 合法终态
            if not settled:
                # settle 未完成: 在途/卖单阶段失败仍可解释(22:50 还没跑, 还有兜底机会)
                if exp.get("inflight") or exp.get("order_terminal"):
                    continue
                key = f"sim_result_sell_missing|{date}|{code}"
                alerts.append({
                    "kind": "sell_missing", "code": code, "key": key,
                    "subject": f"[告警] 仿真链卖链零成交: {date} {code}{name_txt} 到期卖出未成交",
                    "detail": (
                        f"到期日 {date} 的 {code}{name_txt} 应卖出(来源: {src}), 已有有效买入"
                        f"成交但 14:55 卖出阶段零成交且没有任何记录(settle 22:50 尚未完成)。\n"
                        f"请查 systemctl status 'trade-sim-trade@sell_order.service' 与 "
                        f"data/logs/sim_trade_systemd.log; 22:50 settle 仍不成交将升级为"
                        f"「持仓卡开」。\n"
                        f"dedup_key={key}"),
                })
                continue
            # settle 已完成: 有买入、到期后仍未真实卖出 ⇒ 卡开(在途/前序失败不再解释)
            records = (exp.get("settle_terminal") or []) + (exp.get("inflight") or []) \
                + (exp.get("order_terminal") or [])
            record_txt = ", ".join(records) if records else "无任何卖出失败记录"
            key = f"sim_result_sell_stuck|{date}|{code}"
            alerts.append({
                "kind": "sell_stuck", "code": code, "key": key,
                "subject": (f"[告警] 仿真链卖出卡开: {date} {code}{name_txt} "
                            f"到期卖出后持仓仍未平"),
                "detail": (
                    f"到期日 {date} 的 {code}{name_txt} 应卖出(来源: {src}), 但该笔已有"
                    f"有效买入成交、settle(22:50)完成后仍未被真实卖出(v_sim_trade_position "
                    f"closed=0, 次日补卖也算已卖); 该日卖出记录: {record_txt}。\n"
                    f"14:55 失败事件与 22:50 settle 失败都没有可用告警通道(run_settle 无 "
                    f"_alert、云上 sim 单元未开 EXEC_ALERTS_ENABLED), 且到期持仓次日不会自动"
                    f"重试(sell_order/settle 只扫 sell_due_date==当日) ⇒ 该持仓会永久 closed=0 "
                    f"卡在账本里, 页面/收益统计都会带着这笔未平仓位。{step_note}\n"
                    f"请人工处置: 核对 data/logs/sim_trade_systemd.log 的 settle 段, "
                    f"补齐当日 etf_daily 收盘价后重跑 `trade-sim-trade@settle`(--date {date}), "
                    f"或确认该持仓应人工平仓。\n"
                    f"dedup_key={key}"),
            })
            continue
        if code in fills:
            continue
        # 非持仓卡开的情况(例如只有 steps 计划、账本无有效买入): settle 终态失败已由
        # sell_stuck 覆盖(需有持仓), 这里不再单独报, 避免无持仓对象时刷告警。
        if exp.get("settle_terminal"):
            continue
        if exp.get("inflight"):
            continue  # 限价在途 / 14:55 不成交等 settle / 部分成交 → 可自愈
        if exp.get("no_fill"):
            continue  # 无有效买入(持仓不足前提) → 合法终态
        if exp.get("order_terminal"):
            continue  # sell_order 阶段自身有告警通道(拒单/未成交/异常)
        key = f"sim_result_sell_missing|{date}|{code}"
        alerts.append({
            "kind": "sell_missing", "code": code, "key": key,
            "subject": f"[告警] 仿真链卖链零成交: {date} {code}{name_txt} 到期卖出未成交",
            "detail": (
                f"到期日 {date} 的 {code}{name_txt} 应卖出(来源: {src}), 但仿真账本没有"
                f"该日有效卖出成交(sim_trade_fill fill_date={date}, side=sell), 且当天"
                f"没有任何失败/在途记录(limit_pending/price_unavailable/sell_partial; "
                f"sell_order 阶段失败记录; sell_skipped_no_fill)⇒ 卖出链静默未完成。"
                f"{step_note}\n"
                f"请查 systemctl status 'trade-sim-trade@sell_order.service' / "
                f"'trade-sim-trade@settle.service' 与 data/logs/sim_trade_systemd.log, "
                f"核对 v_sim_trade_position 该持仓是否 closed=0 卡住。\n"
                f"dedup_key={key}"),
        })
    return {
        "alerts": alerts,
        "expected": len(codes),
        "fills": len(set(fills) & codes),
        "explained": sum(1 for c in codes if explanations.get(c)),
        "ok": not alerts,
        "codes": sorted(codes),
    }


def pick_target_date(calendar: list[str], now: datetime,
                     after: str = CHECK_AFTER) -> tuple[str | None, str]:
    """默认 D = 最近的「已过 after 时点」交易日; 返回 (date|None, 说明)。

    after 由买入(10:05)/卖出(15:05)各自传入, 因此同一次运行里买入业务日与卖到期日
    可以不同(10:05-15:05 之间: 买入判当日、卖出仍判上一交易日=其 settle 已完成的终态)。
    """
    today = now.strftime("%Y%m%d")
    hh, mm = (int(x) for x in after.split(":"))
    due_today = now >= datetime.combine(now.date(), time(hh, mm), tzinfo=TZ)
    past = [d for d in calendar if d < today or (d == today and due_today)]
    if not past:
        return None, f"交易日历没有已到点(>= {after})的日期"
    return past[-1], ""


def prev_trading_day(calendar: list[str], date: str) -> str | None:
    """D 的前一个交易日(计划文件 date 字段应等于它)。"""
    if date not in calendar:
        return None
    idx = calendar.index(date)
    return calendar[idx - 1] if idx > 0 else None


def do_notify(notify_script: Path, subject: str, detail: str, dedup_key: str,
              dedup_window: int = DEFAULT_DEDUP_WINDOW) -> bool:
    """真发(--notify); 落签判据 = notify_sent(真实路由结果, 不看 rc)。异常一律 False。"""
    try:
        from notify_sent import notify_sent  # noqa: E402
        proc = subprocess.run(
            [sys.executable, str(notify_script), subject,
             detail.replace("\n", "<br>"),
             "--severe", "--from-prefix", "[告警]",
             "--dedup-key", dedup_key, "--dedup-window", str(dedup_window)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        sent = notify_sent(out)
        if not sent:
            print(f"[sim-result] notify.py 未真发出(rc={proc.returncode}), 下轮重试: "
                  f"{out.strip()[-200:]}", file=sys.stderr)
        return sent
    except Exception as e:  # noqa: BLE001
        print(f"[sim-result] notify 异常(下轮重试): {e}", file=sys.stderr)
        return False


def unobservable(notify_script: Path, reason: str, detail: str, *,
                 notify_enabled: bool,
                 dedup_window: int = UNOBSERVABLE_DEDUP_WINDOW) -> None:
    """rc=2「无法判定」分支: 打印 + (--notify 时) critical 直发稳定键 `sim_result|unobservable|{reason}`。

    reason 枚举: calendar_missing / calendar_bad / calendar_stale / now_bad /
    date_not_in_calendar / no_target_date / expected_source_unavailable / db_missing /
    db_read_error / internal_exception。同一根因 6h 内只报一次(dedup key 稳定)。
    """
    key = f"{UNOBSERVABLE_KEY_PREFIX}{reason}"
    print(f"SIM_RESULT_UNKNOWN 无法判定: {detail} key={key}")
    if not notify_enabled:
        print(f"WOULD_NOTIFY key={key} tier=critical (dry: 加 --notify 才真发)")
        return
    subject = "[告警] 仿真链业务结果对账无法判定"
    body = (
        f"check_sim_trade_result 判不了「期望买入→定格→成交」对账(reason={reason}): {detail}\n"
        "判不了 ≠ 健康: 无法确认当日仿真是否漏定格/漏成交, 按故障处理。\n"
        "请核实 data/trade_dates.txt、data/sim_trade.db 与 static-site/data/"
        "auto_trade_steps.json/nextday_plan.json 是否可读,修复后重跑 "
        "python3 scripts/check_sim_trade_result.py --notify。\n"
        f"dedup_key={key}"
    )
    do_notify(notify_script, subject, body, key, dedup_window)


def _argv_notify_options(argv: list[str]) -> tuple[bool, Path]:
    """从原始 argv 里取 --notify / --dry-run / --notify-script(供 main 兜底分支使用:
    内部异常时 argparse 已完成, 但异常发生在 _main 内, 拿不到 args 对象)。"""
    notify_on = ("--notify" in argv) and ("--dry-run" not in argv)
    script = SCRIPT_DIR / "notify.py"
    for i, a in enumerate(argv):
        if a == "--notify-script" and i + 1 < len(argv):
            script = Path(argv[i + 1])
        elif a.startswith("--notify-script="):
            script = Path(a.split("=", 1)[1])
    return notify_on, script


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="仿真链业务结果对账看门狗(期望→定格→成交)")
    repo_default = data_root()
    ap.add_argument("--repo", default=str(repo_default), help="数据仓根(含 data/ 与 static-site/data/)")
    ap.add_argument("--db", default=None, help="账本 DB(默认 <repo>/data/sim_trade.db)")
    ap.add_argument("--trade-dates", default=None, help="交易日历(默认 <repo>/data/trade_dates.txt)")
    ap.add_argument("--steps", default=None, help="auto_trade_steps.json(默认 <repo>/static-site/data/)")
    ap.add_argument("--plan", default=None, help="nextday_plan.json(默认 <repo>/static-site/data/)")
    ap.add_argument("--snapshot", default=None,
                    help="signal_kelly_day_snapshot.json(默认 <repo>/static-site/data/; "
                         "作「正常空计划翻页」的当日证据)")
    ap.add_argument("--date", default=None,
                    help="只校验该业务日 YYYYMMDD(买入=计划买入日/exec_date; 卖出=到期日)")
    ap.add_argument("--as-of", default=None, help="观测时点 ISO: 只看该时点前写入的记录(防补跑修绿)")
    ap.add_argument("--now", default=None, help="注入当前时间(ISO, 测试冻结时钟用)")
    ap.add_argument("--notify", action="store_true", help="异常时真发(critical 直发; 默认 dry)")
    ap.add_argument("--dry-run", action="store_true", help="显式 dry(= 默认, 不真发)")
    ap.add_argument("--notify-script", default=None, help="notify.py 路径(自测打桩用)")
    ap.add_argument("--dedup-window", type=int, default=DEFAULT_DEDUP_WINDOW)
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    db_path = Path(args.db) if args.db else repo / "data" / "sim_trade.db"
    cal_path = Path(args.trade_dates) if args.trade_dates else repo / "data" / "trade_dates.txt"
    steps_path = (Path(args.steps) if args.steps
                  else _pick_existing(repo / "static-site" / "data" / "auto_trade_steps.json",
                                      repo / "data" / "auto_trade_steps.json"))
    plan_path = (Path(args.plan) if args.plan
                 else _pick_existing(repo / "static-site" / "data" / "nextday_plan.json",
                                     repo / "data" / "nextday_plan.json"))
    snapshot_path = (Path(args.snapshot) if args.snapshot
                     else _pick_existing(repo / "static-site" / "data"
                                         / "signal_kelly_day_snapshot.json",
                                         repo / "data" / "signal_kelly_day_snapshot.json"))
    notify_script = Path(args.notify_script) if args.notify_script else SCRIPT_DIR / "notify.py"
    notify_enabled = args.notify and not args.dry_run

    try:
        now = parse_now(args.now or args.as_of)
    except ValueError as exc:
        unobservable(notify_script, "now_bad", str(exc),
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2
    as_of = parse_dt(args.as_of) if args.as_of else None
    try:
        calendar = load_trading_dates(cal_path)
    except FileNotFoundError as exc:
        unobservable(notify_script, "calendar_missing", str(exc),
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2
    except ValueError as exc:
        unobservable(notify_script, "calendar_bad", str(exc),
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2

    # 第一道门控(2026-12-24 F2 返修): 非交易日不判定。
    # 病灶: schedule_monitor 每 15min 调、无交易日门控 —— 周末/节假日 target=最后交易日,
    # 但计划文件已被次日计划覆盖(steps 翻页 + plan.date≠该日) ⇒ 旧逻辑 rc=2, 每 15min
    # 一条 critical(6h 去重后约 4 封/日,长假日×天数累计)。空计划是常态(12-04~12-16 连续 13 个交易日
    # 空计划), 不能当异常。
    # 口径同 check_exec_timers_fresh: 日历最新日期<今天 = 日历陈旧(非休市) → rc=2;
    # 今天在日历内但非交易日 → 正常休市 rc=0。显式 --date(手工/回放)不套本门控。
    if args.date is None:
        today = now.strftime("%Y%m%d")
        if today > calendar[-1]:
            unobservable(notify_script, "calendar_stale",
                         f"交易日历最新日期 {calendar[-1]} < 今天 {today}(日历可能陈旧/未更新), "
                         "无法确认今天是否交易日",
                         notify_enabled=notify_enabled, dedup_window=args.dedup_window)
            return 2
        if today not in calendar:
            print(f"SIM_RESULT_SKIP non-trading-day {today}(非交易日不判定, 不告警)")
            return 0

    if args.date:
        date = args.date
        if date not in calendar:
            unobservable(notify_script, "date_not_in_calendar",
                         f"--date {date} 不在交易日历中(非交易日或日历缺失)",
                         notify_enabled=notify_enabled, dedup_window=args.dedup_window)
            return 2
        sell_date: str | None = date
    else:
        date, why = pick_target_date(calendar, now, CHECK_AFTER)
        if date is None:
            unobservable(notify_script, "no_target_date", why,
                         notify_enabled=notify_enabled, dedup_window=args.dedup_window)
            return 2
        sell_date, _sell_why = pick_target_date(calendar, now, SELL_CHECK_AFTER)

    if date < SIM_LEDGER_FIRST_EXEC_DATE:
        print(f"SIM_RESULT_SKIP date={date} 早于仿真账本起始日 {SIM_LEDGER_FIRST_EXEC_DATE}, "
              f"不判(账本尚未开始记账)")
        return 0
    if sell_date is not None and sell_date < SIM_LEDGER_FIRST_EXEC_DATE:
        sell_date = None  # 到期日早于账本起始日: 卖出侧同样不判

    steps = steps_expected(steps_path, date, as_of)
    plan_codes, plan_meta = plan_expected(plan_path, date)
    # 期望源可用性(2026-12-24 F2 返修): 步骤表为空 ≠ 一定不可判定。优先级:
    #   ① 正常态 = steps 有 date==D 的 buy 行, 或 nextday_plan 是 D 的前一交易日生成(plan 当日);
    #   ② steps 已翻页/为空时, 找「当日证据」区分正常空计划 vs 真不可判定:
    #      - nextday_plan.date == D(该日 22:30 生成、已翻到次日计划) → 那天计划链跑过;
    #      - signal_kelly_day_snapshot.days 含 D(哪怕空数组) → 同批产物证明那天跑过。
    #      有任一证据 ⇒ 按空计划继续判(实际 signals/fills 仍逐条核对, 不装绿);
    #   ③ 证据全缺/坏 = 真不可判定(读不到/写坏的计划曾被旧逻辑当 rc=2 → 现在仍 rc=2 提级)。
    plan_is_current = (plan_meta.get("available")
                       and plan_meta.get("plan_date") == (prev_trading_day(calendar, date) or ""))
    same_day_plan = bool(plan_meta.get("available") and plan_meta.get("plan_date") == date)
    snap_days = snapshot_days(snapshot_path)
    snapshot_has_day = snap_days is not None and date in snap_days
    # F2(2026-12-24 审查): 买入期望源不可用**只影响买入侧**, 不能连坐卖出侧。
    # 先记下不可用状态, 等卖出侧判完再决定退出码; 卖出侧账本即权威, 不依赖计划源。
    buy_source_ok = bool(plan_is_current or steps)
    buy_unobservable_detail = ""
    if not buy_source_ok:
        if same_day_plan or snapshot_has_day:
            evidence = []
            if same_day_plan:
                evidence.append(f"nextday_plan.date=={date}(已翻到次日计划)")
            if snapshot_has_day:
                evidence.append(f"signal_kelly_day_snapshot.days 含 {date}")
            buy_source_ok = True
            print("[sim-result] steps 为空/已翻页, 当日证据在(" + "; ".join(evidence)
                  + ") ⇒ 按正常空计划判(实际 signals/fills 仍逐条核对)", file=sys.stderr)
        else:
            step_state = "缺失/坏" if steps is None else "为空"
            buy_unobservable_detail = (
                f"期望源不可用(auto_trade_steps {step_state}(steps={steps_path}), "
                f"nextday_plan 非 {date} 当日/前一日计划(plan_date="
                f"{plan_meta.get('plan_date') or '缺'}), signal_kelly_day_snapshot "
                f"无 {date} 记录(snapshot={snapshot_path})")
    if steps is None:
        print(f"[sim-result] auto_trade_steps 缺失/不可读, 用当日 nextday_plan 作期望兜底: "
              f"{steps_path}", file=sys.stderr)

    expected: set[str] = set(steps or {}) | set(plan_codes or {})
    backfilled_only = frozenset(
        code for code, rec in (steps or {}).items()
        if rec.get("backfilled_only") and code not in (plan_codes or {}))
    if not plan_meta.get("available"):
        print(f"[sim-result] nextday_plan 交叉核对缺失/不可读: {plan_path}", file=sys.stderr)

    if not db_path.is_file():
        unobservable(notify_script, "db_missing", f"账本 DB 不存在 {db_path}",
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2
    sell_ledger: dict[str, dict] = {}
    sell_steps: dict[str, dict] = {}
    sell_fills: dict[str, dict] = {}
    sell_expl: dict[str, dict] = {}
    sell_open: dict[str, set[str]] = {}
    ledger_exec_dates: dict[str, set[str]] = {}
    catchup_codes: set[str] = set()
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            signals = collect_signals(con, date, as_of)
            fills = collect_buy_fills(con, date, as_of)
            failures = collect_failure_events(con, date, as_of)
            catchup_codes = collect_catchup_orig_dates(con, date, as_of)
            if sell_date is not None:
                sell_ledger = collect_sell_positions(con, sell_date, as_of)
                sell_fills = collect_sell_fills(con, sell_date, as_of)
                sell_expl = collect_sell_explanations(con, sell_date, as_of)
                sell_open = collect_open_due_signals(con, sell_date, as_of)
                ledger_exec_dates = collect_ledger_exec_dates(con, as_of)
        finally:
            con.close()
    except sqlite3.Error as exc:
        unobservable(notify_script, "db_read_error", f"读账本失败 {exc}",
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        return 2

    sell_result = {"alerts": [], "expected": 0, "fills": 0, "explained": 0, "ok": True}
    if sell_date is not None:
        sell_steps = steps_sell_expected(steps_path, sell_date, as_of)
        sell_result = evaluate_sell(sell_ledger, sell_steps, ledger_exec_dates,
                                    sell_fills, sell_expl, sell_open, sell_date,
                                    settle_completed(sell_date, now))
    as_of_txt = as_of.isoformat(timespec="seconds") if as_of else "live"
    sell_txt = (f"sell_date={sell_date} sells_expected={sell_result['expected']} "
                f"sells_fills={sell_result['fills']}"
                if sell_date is not None else "sell_date=- sells=skipped")

    if not buy_source_ok:
        # 买入侧无法判定(rc=2), 但卖出侧照常输出/告警 —— 卖出侧不依赖计划源(F2)。
        unobservable(notify_script, "expected_source_unavailable", buy_unobservable_detail,
                     notify_enabled=notify_enabled, dedup_window=args.dedup_window)
        for item in sell_result["alerts"]:
            print(f"MISSING kind={item['kind']} date={sell_date} code={item['code']} "
                  f"level=CRITICAL key={item['key']}")
        if sell_result["alerts"]:
            if notify_enabled:
                for item in sell_result["alerts"]:
                    do_notify(notify_script, item["subject"], item["detail"], item["key"],
                              args.dedup_window)
            else:
                for item in sell_result["alerts"]:
                    print(f"WOULD_NOTIFY key={item['key']} (dry: 加 --notify 才真发)")
        print(f"SIM_RESULT_SELL {sell_txt} missing={len(sell_result['alerts'])} "
              f"as_of={as_of_txt}")
        return 2

    result = evaluate(expected, signals, fills, failures, date,
                      backfilled_only=backfilled_only,
                      catchup_codes=frozenset(catchup_codes))
    all_alerts = result["alerts"] + sell_result["alerts"]
    if not all_alerts:
        print(f"SIM_RESULT_OK date={date} expected={result['expected']} "
              f"signals={result['signals']} fills={result['fills']} {sell_txt} "
              f"as_of={as_of_txt}")
        return 0

    for item in result["alerts"]:
        bf = " backfilled=1" if item.get("backfilled") else ""
        print(f"MISSING kind={item['kind']} date={date} code={item['code']} level=CRITICAL{bf} "
              f"key={item['key']}")
    for item in sell_result["alerts"]:
        print(f"MISSING kind={item['kind']} date={sell_date} code={item['code']} "
              f"level=CRITICAL key={item['key']}")
    print(f"SIM_RESULT_FAIL date={date} expected={result['expected']} signals={result['signals']} "
          f"fills={result['fills']} {sell_txt} missing={len(all_alerts)} as_of={as_of_txt}")
    if args.notify and not args.dry_run:
        for item in all_alerts:
            do_notify(notify_script, item["subject"], item["detail"], item["key"],
                      args.dedup_window)
    else:
        for item in all_alerts:
            print(f"WOULD_NOTIFY key={item['key']} (dry: 加 --notify 才真发)")
    return 1


def main(argv: list[str] | None = None) -> int:
    """CLI 入口兜底: 检查器自身未捕获异常一律收成 rc=2(无法判定)。

    为什么(B6, 2026-12-23 审查):异常若逃逸 → 进程 exit=1,`schedule_monitor.sh` 会把它
    当成「业务异常(已 critical 直发)」打印,而真正原因(traceback)在 stderr 被截断丢弃 ⇒
    既误报「已告警」又失去排查线索。rc=2 走「无法判定」分支(stderr 原文可见),符合三类
    退出码契约(0=健康/1=业务异常/2=不可判定)。
    """
    try:
        return _main(argv)
    except SystemExit:  # argparse --help/坏参数: 保持原语义, 不当内部异常
        raise
    except Exception as exc:  # noqa: BLE001 - 任何内部异常都不许逃逸成 exit=1
        print(f"SIM_RESULT_UNKNOWN 无法判定: 检查器内部异常 {type(exc).__name__}: {exc}",
              file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        # P1-2(2026-12-24): 判不了 = 不健康, 同样 critical 直发(稳定键 sim_result|unobservable|internal_exception)
        notify_on, script = _argv_notify_options(sys.argv[1:] if argv is None else argv)
        unobservable(script, "internal_exception", f"检查器内部异常 {type(exc).__name__}: {exc}",
                     notify_enabled=notify_on)
        return 2


if __name__ == "__main__":
    sys.exit(main())
