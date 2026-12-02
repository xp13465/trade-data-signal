# -*- coding: utf-8 -*-
"""easytrader HTTP 适配器(G5)。

对齐 ``easytrader_deploy/easytrader_api_doc.md`` 的端点清单(该子模块在本地
worktree 未初始化,``git submodule status`` 显示 ``-2ca02a5de...``;本实现依据
PRD §1.1/§4.5 的端点表与 Node/HTTP 常规约定落地,字段兼容层见各 ``_to_*``)。

关键行为(契约见 docs/auto-trade/broker-adapter-contract.md):
- 鉴权:``X-Token`` 头;``/health`` 免鉴权。
- 节流:两次 HTTP 调用间隔 ≥ ``min_interval``(默认 1.0s,对齐同花顺 GUI 节流)。
- 超时:单次请求 ``timeout`` 秒(默认 10s)。
- 有界重试:仅 ``retryable`` 错误(网络/超时/5xx/429)重试,默认最多 3 次,
  指数退避 ``backoff * 2**(n-1)``;4xx/业务拒绝不重试。
- 零外部依赖:只用标准库 urllib(7 级阶梯:标准库优先;CI 未装 requests)。

测试纪律:单测一律用 127.0.0.1 本地 HTTP stub,绝不向真实券商地址发请求。
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping

from .base import (
    STATUS_CANCELLED,
    STATUS_FILLED,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNKNOWN,
    Balance,
    BrokerClient,
    BrokerError,
    Entrust,
    Fill,
    OrderResult,
    Position,
    normalize_status,
)

# 端点表:方法名 → (HTTP 方法, 路径, 是否需要 Token)
ENDPOINTS: dict[str, tuple[str, str, bool]] = {
    "prepare": ("POST", "/prepare", True),
    "health": ("GET", "/health", False),
    "balance": ("GET", "/balance", True),
    "positions": ("GET", "/position", True),
    "today_entrusts": ("GET", "/today_entrusts", True),
    "today_trades": ("GET", "/today_trades", True),
    "buy": ("POST", "/buy", True),
    "sell": ("POST", "/sell", True),
    "market_buy": ("POST", "/market_buy", True),
    "market_sell": ("POST", "/market_sell", True),
    "cancel_entrust": ("POST", "/cancel_entrust", True),
    "cancel_all": ("POST", "/cancel_all_entrusts", True),
}


def _first(payload: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return default


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_side(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"buy", "b", "1", "买入", "买"}:
        return "buy"
    return "sell"


def _rows(payload: Any, *keys: str) -> list[dict[str, Any]]:
    """兼容 list / {"data": [...]} / {"rows": [...]} / {"result": [...]}。"""
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict):
        for key in ("data", "rows", "result", "items", "list") + keys:
            value = payload.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
            if isinstance(value, dict):
                return [value]
        if any(k in payload for k in ("security", "证券代码", "stock_code", "entrust_no")):
            return [payload]
    return []


class EasyTraderClient(BrokerClient):
    """通过 HTTP 调用 easytrader 服务端的真实券商适配器(本批只做 stub 测试)。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        account_id: str | None = None,
        *,
        timeout: float = 10.0,
        min_interval: float = 1.0,
        max_attempts: int = 3,
        backoff: float = 0.5,
        retry_statuses: tuple[int, ...] = (429, 500, 502, 503, 504),
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not (base_url or "").strip():
            raise BrokerError(
                "config_missing",
                "easytrader base_url 为空",
                raw={"missing": ["EXECUTOR_BROKER_URL"]},
            )
        if not (token or "").strip():
            raise BrokerError(
                "config_missing",
                "easytrader token 为空",
                raw={"missing": ["EXECUTOR_BROKER_TOKEN"]},
            )
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.account_id = account_id
        self.timeout = float(timeout)
        self.min_interval = max(0.0, float(min_interval))
        self.max_attempts = max(1, int(max_attempts))
        self.backoff = max(0.0, float(backoff))
        self.retry_statuses = tuple(int(code) for code in retry_statuses)
        self._clock = clock
        self._sleep = sleep
        self._last_request_at: float | None = None
        self.call_count = 0  # 测试观测用:真实 HTTP 尝试次数

    # ------------------------------------------------------------ HTTP 基础
    def _throttle(self) -> None:
        now = self._clock()
        if self._last_request_at is not None and self.min_interval > 0:
            wait = self.min_interval - (now - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
                now = self._clock()
        self._last_request_at = now

    def _http_once(
        self,
        http_method: str,
        path: str,
        payload: Mapping[str, Any] | None,
        auth: bool,
        extra_headers: Mapping[str, str] | None = None,
    ) -> Any:
        url = self.base_url + path
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if auth:
            headers["X-Token"] = self.token
        if extra_headers:
            headers.update(extra_headers)
        request = urllib.request.Request(url, data=data, headers=headers, method=http_method)
        self.call_count += 1
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                status = int(getattr(response, "status", 200))
        except urllib.error.HTTPError as exc:
            body = exc.read() or b""
            status = int(exc.code)
            detail = body[:500].decode("utf-8", errors="replace")
            if status in self.retry_statuses or status >= 500:
                raise BrokerError(
                    "http_error",
                    f"{http_method} {path} 返回 {status}",
                    retryable=True,
                    raw={"status": status, "path": path, "body": detail},
                ) from exc
            if status in (401, 403):
                raise BrokerError(
                    "auth_error",
                    f"{http_method} {path} 鉴权失败({status})",
                    retryable=False,
                    raw={"status": status, "path": path, "body": detail},
                ) from exc
            raise BrokerError(
                "http_error",
                f"{http_method} {path} 返回 {status}",
                retryable=False,
                raw={"status": status, "path": path, "body": detail},
            ) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            raise BrokerError(
                "network_error",
                f"{http_method} {path} 网络异常: {exc!r}",
                retryable=True,
                raw={"path": path, "error": repr(exc)},
            ) from exc

        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise BrokerError(
                "bad_response",
                f"{http_method} {path} 响应不是合法 JSON",
                retryable=False,
                raw={"path": path, "body": body[:500].decode("utf-8", errors="replace")},
            ) from exc

    def _request(
        self,
        name: str,
        payload: Mapping[str, Any] | None = None,
        *,
        client_order_id: str | None = None,
    ) -> Any:
        try:
            http_method, path, auth = ENDPOINTS[name]
        except KeyError as exc:  # pragma: no cover - 编程错误
            raise BrokerError("invalid_request", f"未知端点 {name}") from exc
        extra_headers = {"X-Client-Order-Id": client_order_id} if client_order_id else None

        last_error: BrokerError | None = None
        for attempt in range(1, self.max_attempts + 1):
            self._throttle()
            try:
                return self._http_once(http_method, path, payload, auth, extra_headers)
            except BrokerError as exc:
                last_error = exc
                if not exc.retryable or attempt >= self.max_attempts:
                    raise
                self._sleep(self.backoff * (2 ** (attempt - 1)))
        assert last_error is not None
        raise last_error

    # ------------------------------------------------------------ 查询
    def prepare(self) -> dict[str, Any]:
        parsed = self._request("prepare", {})
        if not isinstance(parsed, dict):
            return {"ok": True, "raw": parsed}
        if parsed.get("ok") is False or parsed.get("success") is False:
            raise BrokerError(
                "prepare_failed",
                "easytrader /prepare 报告未就绪",
                retryable=False,
                raw=parsed,
            )
        return parsed

    def health(self) -> dict[str, Any]:
        parsed = self._request("health")
        if isinstance(parsed, dict):
            result = dict(parsed)
            result.setdefault("ok", True)
            return result
        return {"ok": True, "raw": parsed}

    def balance(self) -> Balance:
        parsed = self._request("balance")
        row = parsed if isinstance(parsed, dict) else {}
        if isinstance(row.get("data"), dict):
            row = row["data"]
        total = _as_float(
            _first(row, "total_assets", "资产总值", "总资产", "total", default=None)
        )
        available = _as_float(
            _first(row, "available_cash", "可用资金", "可用余额", "available", default=None)
        )
        if available is None:
            available = _as_float(_first(row, "cash", "资金余额", default=0.0)) or 0.0
        if total is None:
            market = _as_float(_first(row, "market_value", "证券市值", default=0.0)) or 0.0
            total = available + market
        return Balance(
            account_id=str(_first(row, "account_id", "资金账号", "account", default=self.account_id or "")) or None,
            total_assets=float(total),
            available_cash=float(available),
            frozen_cash=_as_float(_first(row, "frozen_cash", "冻结金额", default=0.0)) or 0.0,
            market_value=_as_float(_first(row, "market_value", "证券市值", default=0.0)) or 0.0,
            raw=row,
        )

    def positions(self) -> list[Position]:
        parsed = self._request("positions")
        out: list[Position] = []
        for row in _rows(parsed, "positions"):
            amount = _as_int(_first(row, "amount", "持仓数量", "股票余额", "current_amount", default=0))
            out.append(
                Position(
                    security=str(_first(row, "security", "证券代码", "stock_code", "code", default="")),
                    name=_first(row, "name", "证券名称", "stock_name"),
                    amount=amount,
                    available_amount=_as_int(
                        _first(row, "available_amount", "可用余额", "enable_amount", default=amount),
                        default=amount,
                    ),
                    cost_price=_as_float(_first(row, "cost_price", "成本价", "cost")),
                    current_price=_as_float(_first(row, "current_price", "市价", "最新价", "price")),
                    market_value=_as_float(_first(row, "market_value", "市值")),
                    raw=row,
                )
            )
        return out

    def today_entrusts(self) -> list[Entrust]:
        parsed = self._request("today_entrusts")
        out: list[Entrust] = []
        for row in _rows(parsed, "entrusts"):
            raw_status = _first(row, "status", "委托状态", "entrust_status", default=None)
            out.append(
                Entrust(
                    entrust_no=str(_first(row, "entrust_no", "委托编号", "合同编号", "order_id", default="")),
                    security=str(_first(row, "security", "证券代码", "stock_code", "code", default="")),
                    side=_as_side(_first(row, "side", "买卖标志", "entrust_bs", "type", default="buy")),
                    price=_as_float(_first(row, "price", "委托价格", "entrust_price")),
                    amount=_as_int(_first(row, "amount", "委托数量", "entrust_amount", default=0)),
                    filled_amount=_as_int(
                        _first(row, "filled_amount", "成交数量", "entrust_done_amount", default=0)
                    ),
                    status=normalize_status(raw_status),
                    order_time=_first(row, "order_time", "委托时间", "entrust_time"),
                    client_status=None if raw_status is None else str(raw_status),
                    raw=row,
                )
            )
        return out

    def today_trades(self) -> list[Fill]:
        parsed = self._request("today_trades")
        out: list[Fill] = []
        for index, row in enumerate(_rows(parsed, "trades")):
            fill_id = _first(row, "fill_id", "成交编号", "trade_id", "deal_no")
            entrust_no = _first(row, "entrust_no", "委托编号", "order_id")
            if not fill_id:
                fill_id = f"{entrust_no or 'NA'}-{index}"
            out.append(
                Fill(
                    fill_id=str(fill_id),
                    entrust_no=None if entrust_no is None else str(entrust_no),
                    security=str(_first(row, "security", "证券代码", "stock_code", "code", default="")),
                    side=_as_side(_first(row, "side", "买卖标志", "entrust_bs", "type", default="buy")),
                    price=_as_float(_first(row, "price", "成交价格", "trade_price")) or 0.0,
                    amount=_as_int(_first(row, "amount", "成交数量", "trade_amount", default=0)),
                    filled_at=_first(row, "filled_at", "成交时间", "trade_time"),
                    client_status=None,
                    raw=row,
                )
            )
        return out

    # ------------------------------------------------------------ 下单/撤单
    def _order_result(self, parsed: Any, *, security: str, side: str, amount: int, client_order_id: str | None) -> OrderResult:
        row = parsed if isinstance(parsed, dict) else {}
        if isinstance(row.get("data"), dict):
            row = row["data"]
        ok = row.get("ok", row.get("success", True))
        raw_status = _first(row, "status", "委托状态", "entrust_status", default=None)
        status = normalize_status(raw_status)
        if status == STATUS_UNKNOWN:
            if ok is False:
                status = STATUS_REJECTED
            elif _as_int(_first(row, "filled_amount", "成交数量", "entrust_done_amount", default=0)) > 0:
                status = STATUS_FILLED
            else:
                status = STATUS_SUBMITTED
        if status == STATUS_REJECTED and ok is False and not row.get("message"):
            row = dict(row, message=row.get("error") or row.get("msg") or "broker rejected")
        entrust_no = _first(row, "entrust_no", "委托编号", "order_id", "contract_no")
        broker_order_id = _first(row, "broker_order_id", "order_id", "委托编号", "entrust_no", default=entrust_no)
        return OrderResult(
            security=security,
            side=side,
            status=status,
            amount=amount,
            price=_as_float(_first(row, "price", "委托价格", "entrust_price")),
            filled_amount=_as_int(
                _first(row, "filled_amount", "成交数量", "entrust_done_amount", default=0)
            ),
            filled_price=_as_float(_first(row, "filled_price", "成交价格", "trade_price")),
            broker_account=self.account_id,
            broker_order_id=None if broker_order_id is None else str(broker_order_id),
            entrust_no=None if entrust_no is None else str(entrust_no),
            client_status=None if raw_status is None else str(raw_status),
            client_order_id=client_order_id,
            message=str(row.get("message") or row.get("msg") or ""),
            raw=row,
        )

    def buy(
        self,
        security: str,
        price: float,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        return self._order_result(
            self._request(
                "buy",
                {"security": security, "price": price, "amount": amount},
                client_order_id=client_order_id,
            ),
            security=security,
            side="buy",
            amount=amount,
            client_order_id=client_order_id,
        )

    def sell(
        self,
        security: str,
        price: float,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        return self._order_result(
            self._request(
                "sell",
                {"security": security, "price": price, "amount": amount},
                client_order_id=client_order_id,
            ),
            security=security,
            side="sell",
            amount=amount,
            client_order_id=client_order_id,
        )

    def market_buy(
        self,
        security: str,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        return self._order_result(
            self._request(
                "market_buy",
                {"security": security, "amount": amount},
                client_order_id=client_order_id,
            ),
            security=security,
            side="buy",
            amount=amount,
            client_order_id=client_order_id,
        )

    def market_sell(
        self,
        security: str,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        return self._order_result(
            self._request(
                "market_sell",
                {"security": security, "amount": amount},
                client_order_id=client_order_id,
            ),
            security=security,
            side="sell",
            amount=amount,
            client_order_id=client_order_id,
        )

    def cancel_entrust(self, entrust_no: str) -> OrderResult:
        if not (entrust_no or "").strip():
            raise BrokerError("invalid_request", "cancel_entrust 需要 entrust_no")
        parsed = self._request("cancel_entrust", {"entrust_no": entrust_no})
        row = parsed if isinstance(parsed, dict) else {}
        if row.get("ok") is False or row.get("success") is False:
            raise BrokerError(
                "cancel_rejected",
                str(row.get("message") or row.get("msg") or "撤单被拒绝"),
                retryable=False,
                raw=row,
            )
        return OrderResult(
            security=str(_first(row, "security", "证券代码", default="")),
            side="cancel",
            status=STATUS_CANCELLED,
            amount=_as_int(_first(row, "amount", "委托数量", default=0)),
            price=_as_float(_first(row, "price", "委托价格")),
            broker_account=self.account_id,
            broker_order_id=str(_first(row, "broker_order_id", "entrust_no", default=entrust_no)),
            entrust_no=str(_first(row, "entrust_no", default=entrust_no)),
            message=str(row.get("message") or row.get("msg") or ""),
            raw=row,
        )

    def cancel_all(self) -> int:
        parsed = self._request("cancel_all", {})
        if isinstance(parsed, dict):
            if parsed.get("ok") is False or parsed.get("success") is False:
                raise BrokerError(
                    "cancel_rejected",
                    str(parsed.get("message") or "全部撤单被拒绝"),
                    retryable=False,
                    raw=parsed,
                )
            for key in ("cancelled", "cancel_count", "count", "撤单数量"):
                if key in parsed:
                    return _as_int(parsed[key])
            rows = _rows(parsed, "cancelled_orders")
            if rows:
                return len(rows)
            return 0
        if isinstance(parsed, list):
            return len(parsed)
        return 0