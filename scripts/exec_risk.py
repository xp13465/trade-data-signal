#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""exec_risk.py — 自动执行器风控/熔断纯函数库(批 3a G10,2026-12-03)。

设计:本模块**不做任何 IO**(不读文件/不连券商),执行器负责读配置、读券商状态、
把结果传进来;这样 8 条规则可以被单测逐条穷举(1 正 1 负),也能复用到真实环境
(注入故障验证熔断/拒单同一代码路径)。

8 条规则(PRD §5 七项 + NOTES §48 AO 清单):
  ① 单笔金额 ≤ daily_amount_cap            check_amount
  ② 当日委托数 ≤ max_orders_per_day        check_order_count
  ③ 可用资金 ≥ 委托金额 + 费用             check_cash / estimate_fees
  ④ 同 etf 未平仓累计买入 ≤ 上限(默认 2 万) check_no_open_position
  ⑤ 委托价在涨跌停内                       check_price_limit
  ⑥ 涨/跌停开盘无法成交 → skip+reason      check_unfillable_open
  ⑦ 连续 N 个交易日失败 → 熔断 M 个交易日  record_day / breaker_active / reset_breaker
  ⑧ 账户资金 < 1000 停单                   check_min_balance
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

DEFAULT_LIMIT_PCT = 0.10       # 主板 ETF 涨跌停 10%
DEFAULT_FEE_RATE = 0.0003      # 佣金万三(买卖双向)
DEFAULT_MIN_FEE = 5.0          # 单笔最低佣金 5 元
DEFAULT_MIN_BALANCE = 1000.0   # 账户资金低于此值停单
DEFAULT_FAIL_THRESHOLD = 3     # 连续失败 3 个交易日触发熔断
DEFAULT_BREAKER_DAYS = 3       # 熔断默认 3 个交易日(传交易日历按交易日计,缺日历回落自然日并标注)
# 单 ETF 未平仓累计买入金额上限(元):2 万 = 2 笔 × 1 万。
# 来源:docs/kelly/analysis/same-etf-consecutive-signal-20261228.md §0.3(方案 D 上限 2 万;
# 2026-12-27 用户拍板:累计买入 ≤2 万允许加仓,超过才跳过,修订 #451 的「一律跳过」)。
# 仿真账本 sim_trade_trigger.ETF_OPEN_CAP 同值;可经 auto_exec.json 的 etf_open_cap 或调用方
# 传 cap= 覆盖。
ETF_OPEN_CAP = 20000.0


@dataclass(frozen=True)
class RiskDecision:
    """单条规则判定结果。ok=False 时 reason 必填(写 skipped/failed + 告警文案)。"""

    ok: bool
    rule: str
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "rule": self.rule, "reason": self.reason}


def _pass(rule: str) -> RiskDecision:
    return RiskDecision(True, rule)


def _fail(rule: str, reason: str) -> RiskDecision:
    return RiskDecision(False, rule, reason)


# ① 单笔金额上限
def check_amount(notional: float, cap: float) -> RiskDecision:
    if notional is None or notional <= 0:
        return _fail("amount_cap", f"委托金额非法: {notional}")
    if notional > float(cap) + 1e-9:
        return _fail("amount_cap", f"单笔金额 {notional:.2f} > 上限 {cap:.2f}")
    return _pass("amount_cap")


# ② 当日委托数上限
def check_order_count(today_orders: int, max_orders: int) -> RiskDecision:
    if int(today_orders) >= int(max_orders):
        return _fail("order_count", f"当日委托数 {today_orders} ≥ 上限 {max_orders}")
    return _pass("order_count")


# ③ 可用资金 ≥ 委托金额 + 费用
def estimate_fees(notional: float, *, fee_rate: float = DEFAULT_FEE_RATE,
                  min_fee: float = DEFAULT_MIN_FEE) -> float:
    return max(float(notional) * float(fee_rate), float(min_fee))


def check_cash(available_cash: float, notional: float, *,
               fee_rate: float = DEFAULT_FEE_RATE,
               min_fee: float = DEFAULT_MIN_FEE) -> RiskDecision:
    need = float(notional) + estimate_fees(notional, fee_rate=fee_rate, min_fee=min_fee)
    if float(available_cash) < need - 1e-9:
        return _fail("cash", f"可用资金 {available_cash:.2f} < 需要 {need:.2f}(含费用)")
    return _pass("cash")


def _position_amount(pos: Any) -> int:
    if isinstance(pos, Mapping):
        return int(pos.get("amount") or 0)
    return int(getattr(pos, "amount", 0) or 0)


def _position_security(pos: Any) -> str:
    if isinstance(pos, Mapping):
        return str(pos.get("security") or "")
    return str(getattr(pos, "security", "") or "")


def _position_cost_price(pos: Any):
    if isinstance(pos, Mapping):
        return pos.get("cost_price")
    return getattr(pos, "cost_price", None)


def _position_market_value(pos: Any):
    if isinstance(pos, Mapping):
        return pos.get("market_value")
    return getattr(pos, "market_value", None)


# ④ 同 etf 未平仓累计买入 ≤ 上限(默认 2 万;持有 1 万可加仓,超过才拒)
def check_no_open_position(positions: Iterable[Any], security: str, incoming_amount: float = 0.0,
                           *, cap: float = ETF_OPEN_CAP) -> RiskDecision:
    """同一 ETF 未平仓累计买入金额 + 本笔 ≤ cap(默认 2 万)才通过。

    金额口径 = Σ(持仓数量 × 成本价)(优先 cost_price,缺则 market_value);券商回报两者都缺时
    无法核上限 → 保守拒单(fail-closed)。已卖出持仓不在 positions 里,自然不计。
    依据 docs/kelly/analysis/same-etf-consecutive-signal-20261228.md + 2026-12-27 用户拍板
    (修订 #451 的「同 etf 有未平仓就一律拒」);与仿真账本 sim_trade_trigger 同口径。
    """
    held = 0.0
    held_shares = 0
    unknown = None
    for pos in positions or []:
        if _position_security(pos) != str(security):
            continue
        amount = _position_amount(pos)
        if amount <= 0:
            continue
        held_shares += amount
        cost = _position_cost_price(pos)
        # 成本价须为正才可信:cost_price=0/负属无效回报形态,按缺失处理,
        # 否则 held 被算成 0 → fail-open(#458 复审 P2-1);走 market_value 兜底。
        if cost is not None and float(cost) > 0:
            held += float(amount) * float(cost)
            continue
        market_value = _position_market_value(pos)
        # 市值同理须为正,≤0 按缺失落入 unknown → fail-closed 拒单。
        if market_value is not None and float(market_value) > 0:
            held += float(market_value)
            continue
        unknown = unknown or pos
    if unknown is not None:
        return _fail("duplicate_position",
                     f"{security} 已有未平仓持仓 {held_shares} 份但缺成本价/市值,"
                     f"无法核单 ETF 上限 {float(cap):.0f} 元,保守拒单")
    incoming = float(incoming_amount or 0.0)
    if held + incoming > float(cap) + 1e-9:
        return _fail("duplicate_position",
                     f"{security} 已有未平仓累计买入 {held:.2f} 元 + 本笔 {incoming:.2f} 元"
                     f" > 单 ETF 上限 {float(cap):.0f} 元")
    return _pass("duplicate_position")


# ⑤ 委托价在涨跌停内
def check_price_limit(price: float, prev_close: float, *,
                      limit_pct: float = DEFAULT_LIMIT_PCT) -> RiskDecision:
    if not price or price <= 0 or not prev_close or prev_close <= 0:
        return _fail("price_limit", f"价格非法 price={price} prev_close={prev_close}")
    upper = round(float(prev_close) * (1 + float(limit_pct)), 3)
    lower = round(float(prev_close) * (1 - float(limit_pct)), 3)
    if float(price) > upper + 1e-9 or float(price) < lower - 1e-9:
        return _fail("price_limit", f"委托价 {price} 超出涨跌停区间 [{lower}, {upper}]")
    return _pass("price_limit")


# ⑥ 涨/跌停开盘无法成交 → skip + reason
def check_unfillable_open(open_price: float | None, prev_close: float | None, side: str, *,
                          limit_pct: float = DEFAULT_LIMIT_PCT) -> RiskDecision:
    if open_price is None or prev_close is None or prev_close <= 0:
        return _pass("unfillable_open")  # 无开盘价(09:15 前)不判,留给 confirm/tail 阶段
    upper = round(float(prev_close) * (1 + float(limit_pct)), 3)
    lower = round(float(prev_close) * (1 - float(limit_pct)), 3)
    if side == "buy" and float(open_price) >= upper - 1e-9:
        return _fail("unfillable_open", f"涨停开盘 {open_price}(涨停价 {upper}),买入无法成交")
    if side == "sell" and float(open_price) <= lower + 1e-9:
        return _fail("unfillable_open", f"跌停开盘 {open_price}(跌停价 {lower}),卖出无法成交")
    return _pass("unfillable_open")


# ⑧ 账户资金不足 1000 停单
def check_min_balance(available_cash: float, *,
                      min_balance: float = DEFAULT_MIN_BALANCE) -> RiskDecision:
    if float(available_cash) < float(min_balance):
        return _fail("min_balance", f"账户可用资金 {available_cash:.2f} < {min_balance:.2f},停单")
    return _pass("min_balance")


# ⑦ 连续失败熔断(纯状态变换,状态文件由执行器读/写)
def _parse_date(value: str | None) -> datetime.date | None:
    if not value:
        return None
    try:
        return datetime.datetime.strptime(str(value), "%Y%m%d").date()
    except ValueError:
        return None


def _nth_trading_day_after(trading_days: Iterable[str] | None, start: str, n: int) -> str | None:
    """start 之后第 n 个交易日(不含 start);日历缺该日/不足 n 个 → None。"""
    if not trading_days or int(n) <= 0:
        return None
    days = sorted({str(d) for d in trading_days if str(d)})
    future = [d for d in days if d > str(start)]
    if len(future) < int(n):
        return None
    return future[int(n) - 1]


def breaker_active(state: Mapping[str, Any] | None, date: str | None = None) -> bool:
    """熔断是否生效(PRD §5 L237/L511:到期不自动恢复,必须人工 reset)。

    ``breaker_until`` 一旦被写入(非 None)就一直生效,直到 ``reset_breaker`` 显式清除;
    ``breaker_until`` 值损坏/格式非法也**视为熔断生效**(安全装置坏了必须 fail-closed)。
    ``date`` 参数保留兼容,不参与判定。
    """
    if not state:
        return False
    if "breaker_until" not in state:
        return False
    return state.get("breaker_until") is not None


def record_day(
    state: Mapping[str, Any] | None,
    date: str,
    failed: bool,
    *,
    threshold: int = DEFAULT_FAIL_THRESHOLD,
    breaker_days: int = DEFAULT_BREAKER_DAYS,
    trading_days: Iterable[str] | None = None,
) -> dict[str, Any]:
    """登记当日执行结果(同日幂等:重复调用不重复计数)。返回新状态 dict。

    连续失败 >= threshold → breaker_until = 当日之后第 breaker_days 个交易日
    (传 ``trading_days`` 交易日历;缺日历/不足 → 回落自然日,并标 breaker_basis 便于对账)。
    到期不自动恢复,需 ``reset_breaker`` 人工确认(PRD §5)。
    """
    new_state: dict[str, Any] = dict(state or {})
    if new_state.get("last_date") == str(date):
        return new_state  # 同日重跑幂等
    new_state["last_date"] = str(date)
    if failed:
        streak = int(new_state.get("consecutive_failures") or 0) + 1
        new_state["consecutive_failures"] = streak
        new_state["last_failure_date"] = str(date)
        if streak >= int(threshold):
            until = _nth_trading_day_after(trading_days, str(date), int(breaker_days))
            basis = "trading_days"
            if until is None:
                today = _parse_date(date)
                until = (today + datetime.timedelta(days=int(breaker_days))).strftime("%Y%m%d") \
                    if today else None
                basis = "natural_days_fallback"
            new_state["breaker_until"] = until
            new_state["breaker_basis"] = basis
            new_state["breaker_set_at"] = str(date)
    else:
        new_state["consecutive_failures"] = 0
        new_state.setdefault("last_success_date", str(date))
    history = new_state.get("history")
    if not isinstance(history, list):
        history = []
    history.append({"date": str(date), "failed": bool(failed),
                    "consecutive_failures": int(new_state.get("consecutive_failures") or 0),
                    "breaker_until": new_state.get("breaker_until")})
    new_state["history"] = history[-50:]
    return new_state


def reset_breaker(state: Mapping[str, Any] | None, date: str | None = None) -> dict[str, Any]:
    """人工解除熔断(清连续失败计数 + breaker_until),保留历史。"""
    new_state: dict[str, Any] = dict(state or {})
    new_state["consecutive_failures"] = 0
    new_state["breaker_until"] = None
    new_state["breaker_reset_at"] = str(date or "")
    return new_state