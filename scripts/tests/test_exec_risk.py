# -*- coding: utf-8 -*-
"""G10 风控/熔断纯函数测试(批 3a,2026-12-03):8 条规则各 1 正 1 负 + 熔断记账。

红线:纯函数,无 IO/无网络/无真实下单。
"""
from __future__ import annotations

import pytest

from exec_risk import (
    RiskDecision,
    breaker_active,
    check_amount,
    check_cash,
    check_min_balance,
    check_no_open_position,
    check_order_count,
    check_price_limit,
    check_unfillable_open,
    estimate_fees,
    record_day,
    reset_breaker,
)


# ① 单笔金额上限
def test_amount_cap_pass():
    d = check_amount(9994.7, 10000)
    assert d.ok and d.rule == "amount_cap"


def test_amount_cap_fail():
    d = check_amount(10001, 10000)
    assert not d.ok and "上限" in d.reason


# ② 当日委托数上限
def test_order_count_pass():
    assert check_order_count(0, 1).ok


def test_order_count_fail():
    d = check_order_count(1, 1)
    assert not d.ok and "委托数" in d.reason


# ③ 可用资金 ≥ 委托金额 + 费用
def test_cash_pass():
    need = 10000 + estimate_fees(10000)
    assert check_cash(need, 10000).ok


def test_cash_fail():
    d = check_cash(10000, 10000)  # 刚好本金,不够费用
    assert not d.ok and "费用" in d.reason


# ④ 同 etf 未平仓累计买入 ≤ 上限(默认 2 万;2026-12-28 #458 修订 #451 的一律拒)
def test_no_open_position_pass_with_other_security():
    positions = [{"security": "510300", "amount": 100, "cost_price": 4.0}]
    assert check_no_open_position(positions, "159023").ok


def test_no_open_position_within_cap_pass():
    """持仓 1 万 + 本笔 1 万 = 2 万 ≤ 上限 → 允许加仓(旧口径 #451 会拒,故旧断言=旧口径)。"""
    positions = [{"security": "159023", "amount": 10000, "cost_price": 1.0}]
    assert check_no_open_position(positions, "159023", incoming_amount=10000).ok
    # 边界相等也放行(规则=超过才跳过)
    positions = [{"security": "159023", "amount": 10000, "cost_price": 1.0}]
    assert check_no_open_position(positions, "159023", incoming_amount=10000,
                                  cap=20000).ok


def test_no_open_position_exceed_cap_fail():
    positions = [{"security": "159023", "amount": 20000, "cost_price": 1.0}]
    d = check_no_open_position(positions, "159023", incoming_amount=10000)
    assert not d.ok and "未平仓" in d.reason and "上限" in d.reason


def test_no_open_position_missing_cost_fail_closed():
    """旧断言(=旧口径「有持仓即拒」的样本):无成本价/市值 ⇒ 无法核上限,保守拒单(fail-closed)。"""
    positions = [{"security": "159023", "amount": 8900}]
    d = check_no_open_position(positions, "159023")
    assert not d.ok and "未平仓" in d.reason and "无法核" in d.reason


def test_no_open_position_market_value_fallback():
    """缺 cost_price 时用市值折算(≥2 万才拒)。"""
    positions = [{"security": "159023", "amount": 8900, "market_value": 19999.0}]
    assert check_no_open_position(positions, "159023").ok
    positions = [{"security": "159023", "amount": 8900, "market_value": 20001.0}]
    assert not check_no_open_position(positions, "159023", incoming_amount=0.0).ok


def test_no_open_position_zero_cost_price_falls_back_to_market_value():
    """cost_price=0 属无效回报形态:按缺失走 market_value 兜底,不再 held+=0 fail-open(#458 复审 P2-1)。"""
    positions = [{"security": "159023", "amount": 8900, "cost_price": 0.0,
                  "market_value": 20001.0}]
    d = check_no_open_position(positions, "159023", incoming_amount=0.0)
    assert not d.ok and "上限" in d.reason, d
    positions = [{"security": "159023", "amount": 8900, "cost_price": 0.0,
                  "market_value": 19999.0}]
    assert check_no_open_position(positions, "159023").ok


def test_no_open_position_zero_cost_and_nonpositive_market_fail_closed():
    """cost_price=0 且 market_value 缺/≤0 ⇒ 无法核上限 → 保守拒单(fail-closed)。"""
    positions = [{"security": "159023", "amount": 8900, "cost_price": 0.0}]
    d = check_no_open_position(positions, "159023")
    assert not d.ok and "无法核" in d.reason, d
    positions = [{"security": "159023", "amount": 8900, "cost_price": 0.0,
                  "market_value": 0.0}]
    d = check_no_open_position(positions, "159023")
    assert not d.ok and "无法核" in d.reason, d


# ⑤ 委托价在涨跌停内
def test_price_limit_pass():
    assert check_price_limit(1.123, 1.123).ok


def test_price_limit_fail():
    d = check_price_limit(1.30, 1.123)  # 超过 10% 涨停 1.2353
    assert not d.ok and "涨跌停" in d.reason


# ⑥ 涨/跌停开盘无法成交
def test_unfillable_open_pass():
    assert check_unfillable_open(1.125, 1.123, "buy").ok


def test_unfillable_open_limit_up_fail():
    d = check_unfillable_open(1.2353, 1.123, "buy")
    assert not d.ok and "涨停" in d.reason


def test_unfillable_open_sell_limit_down_fail():
    d = check_unfillable_open(1.0107, 1.123, "sell")  # 跌停 1.0107
    assert not d.ok and "跌停" in d.reason


# ⑧ 账户资金 < 1000 停单
def test_min_balance_pass():
    assert check_min_balance(1000).ok


def test_min_balance_fail():
    d = check_min_balance(999.99)
    assert not d.ok and "停单" in d.reason


# ⑦ 连续 3 个交易日失败 → 熔断 N 日;同日幂等;reset 恢复
def test_breaker_triggers_after_three_failed_days():
    state: dict = {}
    for day in ("20260907", "20260908", "20260909"):
        state = record_day(state, day, True, threshold=3, breaker_days=3)
        assert state["consecutive_failures"] >= 1
    assert state["consecutive_failures"] == 3
    assert state["breaker_until"] == "20260912"
    assert state["breaker_basis"] == "natural_days_fallback"  # 未传交易日历 → 自然日
    assert breaker_active(state, "20260909")
    assert breaker_active(state, "20260912")
    # PRD §5:到期不自动恢复,必须人工 --reset-breaker
    assert breaker_active(state, "20260913")
    assert breaker_active(state, "20261231")
    assert not breaker_active(reset_breaker(state, "20260913"), "20260913")


def test_breaker_not_active_below_threshold():
    state = {}
    for day in ("20260907", "20260908"):
        state = record_day(state, day, True, threshold=3, breaker_days=3)
    assert not breaker_active(state, "20260909")
    assert "breaker_until" not in state or state.get("breaker_until") is None


def test_record_day_same_date_idempotent():
    state = record_day({}, "20260907", True, threshold=3)
    again = record_day(state, "20260907", True, threshold=3)
    assert again["consecutive_failures"] == 1


def test_success_resets_streak():
    state = record_day({}, "20260907", True, threshold=3)
    state = record_day(state, "20260908", True, threshold=3)
    state = record_day(state, "20260909", False, threshold=3)
    assert state["consecutive_failures"] == 0
    assert not breaker_active(state, "20260910")


def test_reset_breaker():
    state = record_day({}, "20260907", True, threshold=1, breaker_days=3)
    assert breaker_active(state, "20260908")
    cleared = reset_breaker(state, "20260908")
    assert not breaker_active(cleared, "20260908")
    assert cleared["consecutive_failures"] == 0


def test_risk_decision_as_dict():
    d = RiskDecision(False, "amount_cap", "too big")
    assert d.as_dict() == {"ok": False, "rule": "amount_cap", "reason": "too big"}


# ⑦ 熔断按交易日计 + 坏值 fail-closed(批 3a 审查 F2/待拍板 PRD)
def test_breaker_counts_trading_days():
    days = ["20260909", "20260910", "20260911", "20260914", "20260915", "20260916"]
    state = {}
    for day in ("20260907", "20260908", "20260909"):
        state = record_day(state, day, True, threshold=3, breaker_days=3, trading_days=days)
    assert state["breaker_until"] == "20260914"  # 跳过周末,第 3 个交易日
    assert state["breaker_basis"] == "trading_days"


def test_breaker_bad_until_value_fails_closed():
    # 格式坏的 breaker_until 不得当成「未熔断」照常下单
    assert breaker_active({"breaker_until": "2026-09-12"}, "20260913")
    assert breaker_active({"breaker_until": "not-a-date"}, "20260913")
    assert breaker_active({"breaker_until": ""}, "20260913")


def test_breaker_missing_until_not_active():
    assert not breaker_active({"consecutive_failures": 2}, "20260909")
    assert not breaker_active({}, "20260909")