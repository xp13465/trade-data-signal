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
  指数退避 ``backoff * 2**(n-1)``;4xx 不重试。**POST 写操作默认不自动重试**
  (下单非幂等,超时/5xx 时服务端可能已受理,盲重试 = 重复下单);仅当请求带
  ``X-Client-Order-Id``(幂等键)且端点属于 ``RETRY_WITH_IDEMPOTENCY_KEY`` 时才允许有界重试。
- 多账户:配置 ``account_id`` 时 ``prepare()`` 先 ``GET /switch`` 切目标账户并读回核验,
  失败/无法核验 fail-closed;核验前拒绝任何写操作(下单/撤单)。
- 零外部依赖:只用标准库 urllib(7 级阶梯:标准库优先;CI 未装 requests)。

测试纪律:单测一律用 127.0.0.1 本地 HTTP stub,绝不向真实券商地址发请求。
"""
from __future__ import annotations

import functools
import inspect
import json
import math
import socket
import time
import urllib.error
import urllib.parse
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
from . import io_log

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
    # 真实服务端只注册 GET(easytrader_server_auth.py:2848 + api_doc §4.8.2)
    "cancel_all": ("GET", "/cancel_all_entrusts", True),
    "switch": ("GET", "/switch", True),
}

# 只有带幂等键时才允许重试的 POST 写端点(其余 POST 一律单发,防重复下单)。
RETRY_WITH_IDEMPOTENCY_KEY = frozenset({"buy", "sell", "market_buy", "market_sell"})

# IO 日志里统一用 BrokerClient 方法名(端点 key "switch" → 契约方法名 switch_account)。
LOG_ACTION_ALIAS = {"switch": "switch_account"}


def _display_path(endpoint_path: str, query: Mapping[str, Any] | None) -> str:
    """生成可安全进错误消息/日志的路径:query 结构化脱敏。

    资金账号只留后 4 位(与 IO 日志同口径),token/密码类键整串 REDACTED;
    其余参数原样。**任何 message/raw 都不得放带完整 query 的 URL**。
    """
    if not query:
        return endpoint_path
    parts: list[str] = []
    for key, value in query.items():
        key_text = str(key)
        if io_log.is_account_key(key_text):
            shown: Any = io_log.mask_account(value)
        elif io_log.is_sensitive_key(key_text):
            shown = io_log.REDACTED
        else:
            shown = value
        parts.append(f"{key_text}={urllib.parse.quote(str(shown), safe='*')}")
    return f"{endpoint_path}?{'&'.join(parts)}"


def _log_local_violation(action: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """方法级兜底:本地校验/账户核验在发 HTTP 之前就失败时,也落一条脱敏 IO 行(批 7b 盲区)。

    判定依据 = 调用前后 ``self.call_count`` 未变化(没有任何 HTTP 尝试):
    - 未变 ⇒ 异常来自本地参数校验 / 账户核验 / 前置解析,补一条 ``result=error`` IO 行;
    - 已变 ⇒ 该错误已在 ``_request`` 的 HTTP 层逐次记录,这里不再重复写(防双行)。
    request 走 ``io_log.sanitize``(token/密码一律 REDACTED,资金账号只留后 4 位)。
    """
    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            before = self.call_count
            try:
                return fn(self, *args, **kwargs)
            except BrokerError as exc:
                if self.call_count == before:
                    arguments: dict[str, Any] = {}
                    try:
                        bound = signature.bind(self, *args, **kwargs)
                        arguments = dict(bound.arguments)
                        arguments.pop("self", None)
                    except TypeError:  # pragma: no cover - 参数异常交给原函数报
                        pass
                    correlation = next(
                        (str(arguments[key]).strip() for key in ("client_order_id", "entrust_no")
                         if str(arguments.get(key) or "").strip()), None)
                    io_log.emit(
                        self,
                        action=action,
                        request=arguments or None,
                        result="error",
                        error_kind=exc.code,
                        error=exc.message,
                        correlation_id=correlation,
                        secrets=self._log_secrets(None),
                    )
                raise

        return wrapper

    return decorator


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
    """买卖方向归一。未知方向**显式报错**,绝不默认 sell(方向反转 = 事故)。"""
    text = str(value or "").strip().lower()
    if text in {"buy", "b", "1", "买入", "买", "证券买入"}:
        return "buy"
    if text in {"sell", "s", "2", "卖出", "卖", "证券卖出"}:
        return "sell"
    raise BrokerError(
        "invalid_side",
        f"无法识别的买卖方向 {value!r}",
        retryable=False,
        raw={"side": value},
    )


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
        io_logger: io_log.BrokerIOLogger | None = None,
        trace_id: str | None = None,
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
        self._account_verified = False
        self.call_count = 0  # 测试观测用:真实 HTTP 尝试次数
        self.io_logger = io_logger
        self.trace_id = trace_id

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **kwargs: Any) -> "EasyTraderClient":
        """从配置文件 + 环境变量构造(只填 base_url 与 token 环境变量名即可)。

        缺项抛 ``BrokerError(config_missing)``;token 只存在内存,不写日志/文件。
        """
        from .real_config import resolve_real_credentials  # noqa: PLC0415

        credentials = resolve_real_credentials(env)
        kwargs.setdefault("timeout", credentials.timeout_sec)
        return cls(
            base_url=credentials.base_url,
            token=credentials.token,
            account_id=credentials.account_id,
            **kwargs,
        )

    # ------------------------------------------------------------ HTTP 基础
    def _throttle(self) -> None:
        now = self._clock()
        if self._last_request_at is not None and self.min_interval > 0:
            wait = self.min_interval - (now - self._last_request_at)
            if wait > 0:
                self._sleep(wait)
                now = self._clock()
        self._last_request_at = now

    def _account_values(self, query: Mapping[str, Any] | None = None) -> tuple[str, ...]:
        """当前/本次 query 的账号原文(不论长度),供响应体按词边界精确打码。"""
        values: list[str] = []
        if self.account_id:
            values.append(str(self.account_id))
        for key, value in (query or {}).items():
            text = str(value if value is not None else "").strip()
            if io_log.is_account_key(key) and text:
                values.append(text)
        return tuple(dict.fromkeys(values))

    def _log_secrets(self, query: Mapping[str, Any] | None = None) -> tuple[str, ...]:
        """IO 日志字面量兜底用的敏感值:token + 配置账号 + 本次 query 里的账号。

        账号仅在 >=6 位时加入全文替换,避免 4-5 位短号误替换价格等数字
        (短账号已由结构化键掩码 / 账号形态文本兜底覆盖)。
        """
        values: list[str] = [str(self.token or "")]
        if self.account_id and len(str(self.account_id)) >= 6:
            values.append(str(self.account_id))
        for key, value in (query or {}).items():
            text = str(value if value is not None else "")
            if io_log.is_account_key(key) and len(text) >= 6:
                values.append(text)
        return tuple(value for value in values if value)

    def _http_once(
        self,
        http_method: str,
        path: str,
        payload: Mapping[str, Any] | None,
        auth: bool,
        extra_headers: Mapping[str, str] | None = None,
        display_path: str | None = None,
        secret_values: tuple[str, ...] | None = None,
        account_values: tuple[str, ...] | None = None,
    ) -> Any:
        url = self.base_url + path
        # 错误消息/raw 只放脱敏路径:query 里的资金账号不得进日志/报告。
        safe_path = display_path or path

        def safe_body(raw_body: bytes) -> Any:
            """响应体落 raw 前同样脱敏:JSON/文本两路 + 本次账号字面量兜底。

            真实服务端 404 会返回 ``{"error": "account '1234567' not found"}``
            这类「引号+空格、无 =/: 」形态,文本正则已覆盖;字面量兜底再防其他拼法。
            """
            detail = raw_body[:500].decode("utf-8", errors="replace")
            return io_log.sanitize_with_secrets(
                detail, secret_values, account_values=account_values)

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
            detail = safe_body(body)
            if status in self.retry_statuses or status >= 500:
                raise BrokerError(
                    "http_error",
                    f"{http_method} {safe_path} 返回 {status}",
                    retryable=True,
                    raw={"status": status, "path": safe_path, "body": detail},
                ) from exc
            if status in (401, 403):
                raise BrokerError(
                    "auth_error",
                    f"{http_method} {safe_path} 鉴权失败({status})",
                    retryable=False,
                    raw={"status": status, "path": safe_path, "body": detail},
                ) from exc
            raise BrokerError(
                "http_error",
                f"{http_method} {safe_path} 返回 {status}",
                retryable=False,
                raw={"status": status, "path": safe_path, "body": detail},
            ) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
            raise BrokerError(
                "network_error",
                f"{http_method} {safe_path} 网络异常: {exc!r}",
                retryable=True,
                raw={"path": safe_path, "error": repr(exc)},
            ) from exc

        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise BrokerError(
                "bad_response",
                f"{http_method} {safe_path} 响应不是合法 JSON",
                retryable=False,
                raw={"path": safe_path, "body": safe_body(body)},
            ) from exc

    def _request(
        self,
        name: str,
        payload: Mapping[str, Any] | None = None,
        *,
        client_order_id: str | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> Any:
        try:
            http_method, path, auth = ENDPOINTS[name]
        except KeyError as exc:  # pragma: no cover - 编程错误
            raise BrokerError("invalid_request", f"未知端点 {name}") from exc
        endpoint_path = path
        display_path = _display_path(endpoint_path, query)
        if query:
            path = f"{path}?{urllib.parse.urlencode(query)}"
        # 幂等键统一归一:空串/纯空白视同「没带键」,header 与重试判定共用同一个 key,
        # 杜绝「判为有键并重试、实际却没发头」的绕过。
        key = (client_order_id or "").strip()
        extra_headers = {"X-Client-Order-Id": key} if key else None

        # 写操作幂等策略:GET 可重试;POST 只有带幂等键且端点在白名单才允许重试,
        # 其余 POST 单发(超时/5xx 交给执行器决策,不在适配层盲重试)。
        retry_allowed = http_method == "GET" or (bool(key) and name in RETRY_WITH_IDEMPOTENCY_KEY)

        log_action = LOG_ACTION_ALIAS.get(name, name)
        correlation = key or str((payload or {}).get("entrust_no") or "").strip() or None
        last_error: BrokerError | None = None
        for attempt in range(1, self.max_attempts + 1):
            self._throttle()
            started = time.monotonic()
            request_summary = {
                "method": http_method,
                "endpoint": endpoint_path,
                "payload": payload,
                "query": query,
                "client_order_id": key or None,
                "attempt": attempt,
            }
            try:
                parsed = self._http_once(http_method, path, payload, auth, extra_headers,
                                         display_path=display_path,
                                         secret_values=self._log_secrets(query),
                                         account_values=self._account_values(query))
            except BrokerError as exc:
                io_log.emit(
                    self,
                    action=log_action,
                    request=request_summary,
                    response=exc.raw or None,
                    latency_ms=(time.monotonic() - started) * 1000.0,
                    result="error",
                    error_kind=exc.code,
                    error=exc.message,
                    correlation_id=correlation,
                    secrets=self._log_secrets(query),
                )
                last_error = exc
                if not exc.retryable or not retry_allowed or attempt >= self.max_attempts:
                    raise
                self._sleep(self.backoff * (2 ** (attempt - 1)))
            else:
                io_log.emit(
                    self,
                    action=log_action,
                    request=request_summary,
                    response=parsed,
                    latency_ms=(time.monotonic() - started) * 1000.0,
                    result="ok",
                    correlation_id=correlation,
                    secrets=self._log_secrets(query),
                )
                return parsed
        assert last_error is not None
        raise last_error

    # ------------------------------------------------------------ 查询
    @_log_local_violation("prepare")
    def prepare(self) -> dict[str, Any]:
        """就绪检查;配置了目标账户时切账户并读回核验(fail-closed)。"""
        # 入口先撤销核验状态:prepare 中途失败(切换/读回异常)后不得沿用旧核验继续下单。
        self._account_verified = False
        parsed = self._request("prepare", {})
        if not isinstance(parsed, dict):
            parsed = {"ok": True, "raw": parsed}
        if parsed.get("ok") is False or parsed.get("success") is False:
            raise BrokerError(
                "prepare_failed",
                "easytrader /prepare 报告未就绪",
                retryable=False,
                raw=parsed,
            )
        result = dict(parsed)
        if self.account_id:
            switched = self.switch_account(self.account_id)
            result["account_verified"] = True
            result["active_account"] = switched.get("active_account")
        else:
            result.setdefault("account_verified", False)
            result["account_note"] = (
                "未配置 EXECUTOR_BROKER_ACCOUNT:跳过账户切换/核验,调用方须自行保证活跃账户正确"
            )
        return result

    @_log_local_violation("switch_account")
    def switch_account(self, account: str | None = None) -> dict[str, Any]:
        """``GET /switch?account=...`` 切目标资金账号,并读回 ``active_account`` 核验。"""
        # 入口先撤销核验状态:切换失败/读回不一致时不得沿用旧核验继续下单(fail-closed)。
        self._account_verified = False
        target = str(account if account is not None else (self.account_id or "")).strip()
        if not target:
            raise BrokerError(
                "config_missing",
                "switch_account 需要资金账号",
                retryable=False,
                raw={"missing": ["EXECUTOR_BROKER_ACCOUNT"]},
            )
        parsed = self._request("switch", query={"account": target})
        row = parsed if isinstance(parsed, dict) else {}
        active = str(_first(row, "active_account", "account", default="") or "").strip()
        if not active:
            raise BrokerError(
                "account_unverified",
                f"切账户 {io_log.mask_account(target)} 的响应缺 active_account,无法核验",
                retryable=False,
                raw=row,
            )
        if active != target:
            raise BrokerError(
                "account_mismatch",
                f"切账户目标 {io_log.mask_account(target)},读回 {io_log.mask_account(active)}",
                retryable=False,
                raw={"target": io_log.mask_account(target), "active": io_log.mask_account(active)},
            )
        self._account_verified = self.account_id is not None and target == self.account_id
        return dict(row, active_account=active)

    def _require_verified_account(self) -> None:
        """配置了目标账户但未经 prepare()/switch_account() 读回核验时,拒绝写操作。"""
        if self.account_id and not self._account_verified:
            raise BrokerError(
                "account_unverified",
                "目标账户未经 prepare()/switch_account() 读回核验,拒绝下单/撤单(fail-closed)",
                retryable=False,
                raw={"account_id": self.account_id},
            )

    def _validate_order(self, security: str, amount: int, price: float | None = None) -> None:
        """本地参数校验:空代码、非正份额、非正/非有限价格(NaN/Infinity)一律拒绝。"""
        if not (security or "").strip():
            raise BrokerError("invalid_request", "security 不能为空")
        try:
            amount_int = int(amount)
        except (TypeError, ValueError) as exc:
            raise BrokerError("invalid_request", f"amount 非整数: {amount!r}") from exc
        if amount_int <= 0:
            raise BrokerError("invalid_request", f"amount 必须为正份额,收到 {amount!r}")
        if price is not None:
            try:
                price_float = float(price)
            except (TypeError, ValueError) as exc:
                raise BrokerError("invalid_request", f"price 非数值: {price!r}") from exc
            if not math.isfinite(price_float) or price_float <= 0:
                raise BrokerError("invalid_request", f"price 必须为有限正数,收到 {price!r}")

    @_log_local_violation("health")
    def health(self) -> dict[str, Any]:
        parsed = self._request("health")
        if isinstance(parsed, dict):
            result = dict(parsed)
            result.setdefault("ok", True)
            return result
        return {"ok": True, "raw": parsed}

    @_log_local_violation("balance")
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

    @_log_local_violation("positions")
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

    @_log_local_violation("today_entrusts")
    def today_entrusts(self) -> list[Entrust]:
        parsed = self._request("today_entrusts")
        out: list[Entrust] = []
        for row in _rows(parsed, "entrusts"):
            raw_status = _first(row, "status", "委托状态", "entrust_status", default=None)
            client_order_id = _first(row, "client_order_id", "client_order_no")
            out.append(
                Entrust(
                    entrust_no=str(_first(row, "entrust_no", "委托编号", "合同编号", "order_id", default="")),
                    security=str(_first(row, "security", "证券代码", "stock_code", "code", default="")),
                    side=_as_side(_first(row, "side", "买卖标志", "entrust_bs", "type", default=None)),
                    price=_as_float(_first(row, "price", "委托价格", "entrust_price")),
                    amount=_as_int(_first(row, "amount", "委托数量", "entrust_amount", default=0)),
                    filled_amount=_as_int(
                        _first(row, "filled_amount", "成交数量", "entrust_done_amount", default=0)
                    ),
                    status=normalize_status(raw_status),
                    order_time=_first(row, "order_time", "委托时间", "entrust_time"),
                    client_status=None if raw_status is None else str(raw_status),
                    client_order_id=None if client_order_id is None else str(client_order_id),
                    raw=row,
                )
            )
        return out

    @_log_local_violation("today_trades")
    def today_trades(self) -> list[Fill]:
        parsed = self._request("today_trades")
        out: list[Fill] = []
        for row in _rows(parsed, "trades"):
            fill_id = _first(row, "fill_id", "成交编号", "trade_id", "deal_no")
            entrust_no = _first(row, "entrust_no", "委托编号", "order_id")
            if not fill_id:
                # 不拿「列表下标」兜底:顺序一变去重就失效(漏单/重单)。
                raise BrokerError(
                    "missing_fill_id",
                    "成交回报缺 fill_id,无法稳定去重",
                    retryable=False,
                    raw={"entrust_no": entrust_no, "row": row},
                )
            out.append(
                Fill(
                    fill_id=str(fill_id),
                    entrust_no=None if entrust_no is None else str(entrust_no),
                    security=str(_first(row, "security", "证券代码", "stock_code", "code", default="")),
                    side=_as_side(_first(row, "side", "买卖标志", "entrust_bs", "type", default=None)),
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
        reject_reason: str | None = None
        if status == STATUS_UNKNOWN:
            if ok is False:
                # 券商明确拒单 = 业务拒绝,统一用 status=rejected 承载(不抛错)。
                status = STATUS_REJECTED
                reject_reason = str(row.get("code") or row.get("error_code") or "broker_rejected")
            # 状态缺失(ok 也不为 False)时保持 unknown:不拿 filled_amount 反推 filled,
            # 部分成交/以成交回报为准,避免误报「全部成交」。
        if status == STATUS_REJECTED and ok is False and not row.get("message"):
            row = dict(row, message=row.get("error") or row.get("msg") or "broker rejected")
        if status == STATUS_REJECTED and reject_reason is None:
            reject_reason = str(row.get("code") or row.get("error_code") or "broker_rejected")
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
            reject_reason=reject_reason,
            message=str(row.get("message") or row.get("msg") or row.get("error") or ""),
            raw=row,
        )

    @_log_local_violation("buy")
    def buy(
        self,
        security: str,
        price: float,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        self._validate_order(security, amount, price)
        self._require_verified_account()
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

    @_log_local_violation("sell")
    def sell(
        self,
        security: str,
        price: float,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        self._validate_order(security, amount, price)
        self._require_verified_account()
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

    @_log_local_violation("market_buy")
    def market_buy(
        self,
        security: str,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        self._validate_order(security, amount)
        self._require_verified_account()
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

    @_log_local_violation("market_sell")
    def market_sell(
        self,
        security: str,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        self._validate_order(security, amount)
        self._require_verified_account()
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

    @_log_local_violation("cancel_entrust")
    def cancel_entrust(self, entrust_no: str) -> OrderResult:
        if not (entrust_no or "").strip():
            raise BrokerError("invalid_request", "cancel_entrust 需要 entrust_no")
        self._require_verified_account()
        parsed = self._request("cancel_entrust", {"entrust_no": entrust_no})
        row = parsed if isinstance(parsed, dict) else {}
        if row.get("ok") is False or row.get("success") is False:
            # 券商拒绝撤单 = 业务拒绝,用 rejected 承载(与 MockBroker 一致)。
            return OrderResult(
                security=str(_first(row, "security", "证券代码", default="")),
                side="cancel",
                status=STATUS_REJECTED,
                amount=_as_int(_first(row, "amount", "委托数量", default=0)),
                price=_as_float(_first(row, "price", "委托价格")),
                broker_account=self.account_id,
                broker_order_id=str(_first(row, "broker_order_id", "entrust_no", default=entrust_no)),
                entrust_no=str(_first(row, "entrust_no", default=entrust_no)),
                reject_reason=str(row.get("code") or row.get("error_code") or "cancel_rejected"),
                message=str(row.get("message") or row.get("msg") or row.get("error") or "撤单被拒绝"),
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

    @_log_local_violation("cancel_all")
    def cancel_all(self) -> int:
        """GET /cancel_all_entrusts。返回撤单数。

        注意:返回 int 无法承载 rejected;券商整体拒绝撤单时仍抛
        ``BrokerError(cancel_rejected)``(契约 §2.3 已写明该例外)。
        """
        self._require_verified_account()
        parsed = self._request("cancel_all")
        if isinstance(parsed, dict):
            if parsed.get("ok") is False or parsed.get("success") is False:
                raise BrokerError(
                    "cancel_rejected",
                    str(parsed.get("message") or parsed.get("error") or "全部撤单被拒绝"),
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