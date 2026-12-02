# -*- coding: utf-8 -*-
"""模拟交易券商适配层(批 2:G5 契约 / G6 mock / G7 开关)。

公开入口:
    from broker.base import BrokerClient, BrokerError, build_broker
"""
from .base import (
    STATUS_CANCELLED,
    STATUS_FILLED,
    STATUS_PARTIAL,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Balance,
    BrokerClient,
    BrokerError,
    Entrust,
    ExecutorSettings,
    Fill,
    OrderResult,
    Position,
    dedupe_fills,
    load_executor_settings,
    normalize_status,
    resolve_executor,
)

__all__ = [
    "Balance",
    "BrokerClient",
    "BrokerError",
    "Entrust",
    "ExecutorSettings",
    "Fill",
    "OrderResult",
    "Position",
    "STATUS_CANCELLED",
    "STATUS_FILLED",
    "STATUS_PARTIAL",
    "STATUS_REJECTED",
    "STATUS_SUBMITTED",
    "STATUS_UNKNOWN",
    "dedupe_fills",
    "load_executor_settings",
    "normalize_status",
    "resolve_executor",
]