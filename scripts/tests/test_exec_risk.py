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


# ④ 同 etf 无未平仓
def test_no_open_position_pass_with_other_security():
    positions = [{"security": "510300", "amount": 100}]
    assert check_no_open_position(positions, "159023").ok


def test_no_open_position_fail():
    positions = [{"security": "159023", "amount": 8900}]
    d = check_no_open_position(positions, "159023")
    assert not d.ok and "未平仓" in d.reason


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
    assert breaker_active(state, "20260909")
    assert breaker_active(state, "20260912")
    assert not breaker_active(state, "20260913")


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