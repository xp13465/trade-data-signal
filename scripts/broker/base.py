# -*- coding: utf-8 -*-
"""BrokerClient 统一契约(G5)。

设计目标
--------
模拟交易执行器只依赖本文件的抽象与数据类,不感知下游是 mock 还是真实券商。
未来从 sim 切 real 只换实现,不改执行器业务判断(PRD §6.6 decision A/B/C)。

约定
----
- 金额单位:人民币元(float);数量单位:ETF 份额(int,整手由调用方保证)。
- ``amount`` 在所有买卖方法里都表示「委托份额」,不是金额。
- **失败语义分两类**:
  ① 券商**明确拒单/拒绝撤单**(业务拒绝,如涨停、资金不足、持仓不足、废单、撤单被拒)
     → 返回 ``OrderResult(status="rejected", reject_reason=<code>)``,**不抛异常**;
  ② 本地参数校验、传输/网络、超时、鉴权、协议(非 JSON)、配置错误
     → 抛 ``BrokerError``,不吞异常、不返回 None 表示失败。
- 返回的 dataclass 同时保留 ``raw``(券商原始响应),供对账与排障。
- 字段命名对齐账本未来列:``executor_order_id/executor_fill_id/client_status``
  分别对应 ``OrderResult.broker_order_id / Fill.fill_id / *.client_status``。

外部参照
--------
- HTTP 端点集:``easytrader_deploy/easytrader_api_doc.md``(子模块未初始化时按
  PRD §1.1/§4.5 的端点清单实现,见 easytrader_client.py docstring)。
- 样例行情与 decision 链:``docs/auto-trade/next-day-buy-prd-20260910.md`` §6.6/§6.8。
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Mapping

# ---------------------------------------------------------------- 状态常量
STATUS_SUBMITTED = "submitted"
STATUS_PARTIAL = "partial"
STATUS_FILLED = "filled"
STATUS_CANCELLED = "cancelled"
STATUS_REJECTED = "rejected"
STATUS_UNKNOWN = "unknown"

KNOWN_STATUSES = frozenset(
    {
        STATUS_SUBMITTED,
        STATUS_PARTIAL,
        STATUS_FILLED,
        STATUS_CANCELLED,
        STATUS_REJECTED,
        STATUS_UNKNOWN,
    }
)

# 券商侧常见中文/英文状态 → 统一状态。命中不到 = unknown,绝不猜。
_STATUS_ALIASES = {
    "submitted": STATUS_SUBMITTED,
    "已报": STATUS_SUBMITTED,
    "已委托": STATUS_SUBMITTED,
    "未成交": STATUS_SUBMITTED,
    "待成交": STATUS_SUBMITTED,
    "partial": STATUS_PARTIAL,
    "partially_filled": STATUS_PARTIAL,
    "部成": STATUS_PARTIAL,
    "部分成交": STATUS_PARTIAL,
    "filled": STATUS_FILLED,
    "全部成交": STATUS_FILLED,
    "已成": STATUS_FILLED,
    "成交": STATUS_FILLED,
    "cancelled": STATUS_CANCELLED,
    "canceled": STATUS_CANCELLED,
    "已撤": STATUS_CANCELLED,
    "已撤单": STATUS_CANCELLED,
    "rejected": STATUS_REJECTED,
    "废单": STATUS_REJECTED,
    "已拒绝": STATUS_REJECTED,
}


def normalize_status(value: Any) -> str:
    """把券商原始状态字符串归一为 KNOWN_STATUSES 之一。"""
    if value is None:
        return STATUS_UNKNOWN
    text = str(value).strip()
    if not text:
        return STATUS_UNKNOWN
    return _STATUS_ALIASES.get(text.lower(), _STATUS_ALIASES.get(text, STATUS_UNKNOWN))


# ---------------------------------------------------------------- 错误
class BrokerError(RuntimeError):
    """统一券商错误。

    Attributes
    ----------
    code: 稳定机器码(见 docs/auto-trade/broker-adapter-contract.md 错误码表)。
    retryable: 是否允许上层/适配器重试(网络、超时、5xx、429 = True;4xx/业务拒绝 = False)。
    raw: 原始响应/诊断上下文(dict),用于对账与日志留存。
    """

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        retryable: bool = False,
        raw: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = str(code)
        self.retryable = bool(retryable)
        self.raw = dict(raw or {})
        self.message = message or self.code
        super().__init__(f"[{self.code}] {self.message}")


# ---------------------------------------------------------------- 数据类
@dataclass
class OrderResult:
    """一次下单/撤单的统一结果。"""

    security: str
    side: str  # buy / sell
    status: str
    amount: int
    price: float | None = None
    filled_amount: int = 0
    filled_price: float | None = None
    broker_account: str | None = None
    broker_order_id: str | None = None
    entrust_no: str | None = None
    client_status: str | None = None
    client_order_id: str | None = None
    reject_reason: str | None = None
    message: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Entrust:
    """当日委托快照。"""

    entrust_no: str
    security: str
    side: str
    price: float | None
    amount: int
    filled_amount: int = 0
    status: str = STATUS_UNKNOWN
    order_time: str | None = None
    client_status: str | None = None
    # 客户端幂等键(券商回报里能回读时填):执行器重试前用它判断「已受理别重发」。
    client_order_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Fill:
    """成交回报。fill_id 是去重键(重复回报按此收敛)。"""

    fill_id: str
    security: str
    side: str
    price: float
    amount: int
    entrust_no: str | None = None
    filled_at: str | None = None
    client_status: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Position:
    security: str
    amount: int
    available_amount: int
    cost_price: float | None = None
    current_price: float | None = None
    market_value: float | None = None
    name: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class Balance:
    account_id: str | None
    total_assets: float
    available_cash: float
    frozen_cash: float = 0.0
    market_value: float = 0.0
    currency: str = "CNY"
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def dedupe_fills(fills: list[Fill]) -> list[Fill]:
    """按 fill_id 去重(应对券商重复回报)。首次出现者保留,顺序不变。

    缺 ``fill_id`` 时**显式报错**,不用「列表下标」等不稳定键兜底 —— 下标会随
    回报顺序变化,静默去重漏单/重单都是对账事故。调用方要先去修数据源。
    """
    seen: set[str] = set()
    out: list[Fill] = []
    for fill in fills:
        if not (fill.fill_id or "").strip():
            raise BrokerError(
                "missing_fill_id",
                "成交回报缺 fill_id,无法稳定去重",
                retryable=False,
                raw={"entrust_no": fill.entrust_no, "security": fill.security},
            )
        if fill.fill_id in seen:
            continue
        seen.add(fill.fill_id)
        out.append(fill)
    return out


# ---------------------------------------------------------------- 契约
class BrokerClient(ABC):
    """所有券商/模拟客户端必须实现的统一接口。"""

    @abstractmethod
    def prepare(self) -> dict[str, Any]:
        """就绪检查(登录态/账户可用性)。返回诊断 dict,不可用抛 BrokerError。

        配置了目标账户(``EXECUTOR_BROKER_ACCOUNT``)时,实现必须在此完成
        「切到目标账户 + 读回核验」;切换失败或无法核验 = fail-closed 抛 BrokerError。
        """

    @abstractmethod
    def switch_account(self, account: str | None = None) -> dict[str, Any]:
        """切换到指定资金账号并读回核验(真实客户端对应 ``GET /switch``)。

        ``account`` 缺省用构造时的 ``account_id``。返回券商的切换结果 dict;
        切换失败、目标账户不存在、或读回账户与目标不一致 → 抛 BrokerError。
        """

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """轻量健康检查(真实客户端对应免鉴权 /health)。"""

    @abstractmethod
    def balance(self) -> Balance:
        """账户资金。"""

    @abstractmethod
    def positions(self) -> list[Position]:
        """当前持仓。"""

    @abstractmethod
    def today_entrusts(self) -> list[Entrust]:
        """当日委托。"""

    @abstractmethod
    def today_trades(self) -> list[Fill]:
        """当日成交。"""

    @abstractmethod
    def buy(
        self,
        security: str,
        price: float,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        """限价买入。price=限价,amount=份额。"""

    @abstractmethod
    def sell(
        self,
        security: str,
        price: float,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        """限价卖出。"""

    @abstractmethod
    def market_buy(
        self,
        security: str,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        """市价买入(14:55 尾盘兜底)。"""

    @abstractmethod
    def market_sell(
        self,
        security: str,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        """市价卖出(D+10 到期)。"""

    @abstractmethod
    def cancel_entrust(self, entrust_no: str) -> OrderResult:
        """按委托号撤单。券商拒绝(不存在/已成交/已撤)→ ``OrderResult(status=rejected)``。"""

    @abstractmethod
    def cancel_all(self) -> int:
        """撤销当日全部可撤委托,返回撤单数量。"""


# ---------------------------------------------------------------- 执行器开关(G7)
EXECUTOR_ENV = "EXECUTOR"
EXECUTOR_VALUES = ("sim", "real", "dryrun")

# real 模式必填项(fail-closed:任一缺失即拒绝启动,exit 2)。
REAL_REQUIRED_ENV = (
    "EXECUTOR_BROKER_URL",
    "EXECUTOR_BROKER_TOKEN",
    "EXECUTOR_BROKER_ACCOUNT",
)


@dataclass(frozen=True)
class ExecutorSettings:
    executor: str
    broker_url: str | None = None
    broker_token: str | None = None
    broker_account: str | None = None


def resolve_executor(env: Mapping[str, str] | None = None) -> str:
    """解析 EXECUTOR,缺省 sim;非法值抛 BrokerError(invalid_executor)。"""
    source = os.environ if env is None else env
    raw = (source.get(EXECUTOR_ENV) or "sim").strip().lower()
    if raw not in EXECUTOR_VALUES:
        raise BrokerError(
            "invalid_executor",
            f"EXECUTOR 只能是 {'|'.join(EXECUTOR_VALUES)},收到 {raw!r}",
            raw={"value": raw, "allowed": list(EXECUTOR_VALUES)},
        )
    return raw


def load_executor_settings(env: Mapping[str, str] | None = None) -> ExecutorSettings:
    """解析并校验执行器配置。real 缺项时抛 config_missing(raw.missing=缺项列表)。"""
    source = os.environ if env is None else env
    executor = resolve_executor(source)
    if executor != "real":
        return ExecutorSettings(executor)

    missing = [key for key in REAL_REQUIRED_ENV if not (source.get(key) or "").strip()]
    if missing:
        raise BrokerError(
            "config_missing",
            "EXECUTOR=real 缺少必填配置: " + ", ".join(missing),
            retryable=False,
            raw={"missing": missing, "required": list(REAL_REQUIRED_ENV)},
        )
    return ExecutorSettings(
        executor="real",
        broker_url=(source.get("EXECUTOR_BROKER_URL") or "").strip(),
        broker_token=(source.get("EXECUTOR_BROKER_TOKEN") or "").strip(),
        broker_account=(source.get("EXECUTOR_BROKER_ACCOUNT") or "").strip(),
    )


def build_broker(env: Mapping[str, str] | None = None, **mock_kwargs: Any) -> BrokerClient:
    """按 EXECUTOR 构建客户端。real 构建不发起网络请求(首次调用才连)。"""
    settings = load_executor_settings(env)
    if settings.executor == "real":
        from .easytrader_client import EasyTraderClient

        return EasyTraderClient(
            base_url=settings.broker_url or "",
            token=settings.broker_token or "",
            account_id=settings.broker_account,
        )

    from .mock_client import MockBroker

    return MockBroker(**mock_kwargs)