# -*- coding: utf-8 -*-
"""券商 IO 结构化日志(批 7 B:G 对接前行为日志完备)。

目标
----
把每一次 BrokerClient 调用(mock 与 easytrader 两条路径)落成一行结构化 JSONL,
让「执行器 decision → broker 请求 → 成交回报 → 账本 fill → 对账」能靠
``trace_id`` / ``correlation_id``(客户端单号或委托号)串起来。

落地位置
--------
默认 ``<数据根>/data/logs/exec_broker_io_YYYYMM.jsonl``(私密,0600,append-only)。
覆盖顺序:构造参数 ``log_dir`` > 环境变量 ``EXEC_BROKER_IO_LOG_DIR`` > 默认数据根。
开关:``EXEC_BROKER_IO_LOG=off`` 可显式关闭;pytest 环境下默认关闭(避免单元测试
污染生产日志目录),测试要验日志时显式注入 ``log_dir``。

每行字段
--------
``ts / trace_id / correlation_id / action / request / response / latency_ms /
result / error_kind``;失败时多一个 ``error`` 文本。``request``/``response`` 在写盘前
统一脱敏(token/password/secret/cookie/authorization 等一律 ``***REDACTED***``;
资金账号只留后 4 位),并做长度/条数截断(单串 1000 字符、列表 20 条),防日志被
大快照撑爆。**任何情况下 token 不落盘**。

诚实边界
--------
- 日志写失败**不阻断**交易调用(记 stderr,主流程继续);这是可用性取舍,不是静默:
  错误会显式打到 stderr。
- ``trace_id`` 由调用方建立(``broker_trace()`` context manager)或客户端自动生成一次;
  执行器/账本/对账侧的日志若想同链,按 ``correlation_id``(client_order_id / entrust_no)
  对齐即可(见 docs/auto-trade/real-client-connect-test.md)。
"""
from __future__ import annotations

import functools
import inspect
import json
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

REDACTED = "***REDACTED***"
LOG_DIR_ENV = "EXEC_BROKER_IO_LOG_DIR"
LOG_SWITCH_ENV = "EXEC_BROKER_IO_LOG"
LOG_PREFIX = "exec_broker_io"
FILE_MODE = 0o600
DIR_MODE = 0o700

_MAX_DEPTH = 6
_MAX_KEYS = 50
_MAX_ITEMS = 20
_MAX_STR = 1000

_NO_JSON = object()  # _maybe_parse_json 的「解析失败」哨兵(区分合法的 JSON null)

_TOKEN_PARTS = (
    "token", "password", "passwd", "pwd", "secret", "authorization", "cookie",
    "session", "api_key", "apikey", "private_key", "access_key",
)
# 自由文本里的「敏感键=值」形态(token=xxx / my_token=xxx / Authorization: Bearer xxx /
# "api_key":"xxx")。键名允许子串(与配置拒绝键同一口径),但显式放过 token_env(变量名)。
_SECRET_TEXT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.\-])(?!token_env\b)"
    r"([\w.\-]*(?:access_token|broker_token|api[_-]?key|apikey|authorization|password|passwd|pwd|secret|cookie|session|token)[\w.\-]*)"
    r"(\s*[=:]\s*)([\"']?)(?:Bearer\s+|Basic\s+)?([^\s,;&\"']+)\3"
)
# 自由文本/路径里的「资金账号键...(值)」形态:
#   account=xxx / "account":"xxx" / \"account\":\"xxx\" / ?account=xxx
#   account 'xxx' not found / account "xxx" not found / account xxx not found
# 支持引号与转义;值必须「像账号」(纯数字 / >=6 位且含数字 / 引号包裹)才打码,
# 避免把「account: active」这类散文误伤。
_ACCOUNT_TEXT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.\-])"
    r"(?P<head>(?:\\?[\"']?)"
    r"(?:broker_account|active_account|account_id|account_no|account|资金账号|资金账户|账号|账户)"
    r"(?:\\?[\"']?)(?:\s*[=:]\s*|\s+)(?:\\?[\"']?))"
    r"(?P<val>[^\s,;&\"'}\]\\]+)"
    r"(?P<tail>\\?[\"']?)"
)
_ACCOUNT_KEYS = frozenset(
    {
        "account", "account_id", "account_no", "active_account", "broker_account",
        "资金账号", "资金账户", "账号", "账户",
    }
)
# 服务端 404 常见「可用账户列表」:值不是单个账号而是账号集合,逐项打码。
_ACCOUNT_LIST_KEYS = frozenset(
    {"available", "available_accounts", "accounts", "account_list", "资金账号列表"}
)


# ---------------------------------------------------------------- 脱敏
def _is_sensitive_key(key: Any) -> bool:
    text = str(key or "").strip().lower().replace("-", "_")
    return any(part in text for part in _TOKEN_PARTS)


def is_sensitive_key(key: Any) -> bool:
    """公开版键名判定(复用于配置拒绝键:my_token/api_key/pwd/authorization 等)。"""
    return _is_sensitive_key(key)


def _is_account_key(key: Any) -> bool:
    return str(key or "").strip().lower() in _ACCOUNT_KEYS


def is_account_key(key: Any) -> bool:
    """公开版资金账号键判定(客户端拼日志/报告时复用,与 sanitize 同一口径)。"""
    return _is_account_key(key)


def _is_account_list_key(key: Any) -> bool:
    return str(key or "").strip().lower() in _ACCOUNT_LIST_KEYS


def _looks_like_account(value: Any, *, quoted: bool = False) -> bool:
    """文本里的值是否「像账号」:引号包裹 / 纯数字 / >=6 位且含数字;已打码幂等。

    门槛存在的意义:``账户: 不存在`` / ``account: active`` / ``price: 0.1234``
    这类非账号文本不能误打码;1-5 位纯数字短号仍要打码。
    """
    text = str(value or "").strip()
    if not text:
        return False
    if text.startswith("***"):
        return True
    if quoted:
        return True
    if text.isdigit():
        return True
    return len(text) >= 6 and any(ch.isdigit() for ch in text)


def _literal_secret_values(secrets: Sequence[str] | None) -> list[str]:
    """可做全文替换的敏感值:长值(>=6)或非纯数字短值(token 常见形态)。

    纯数字短值(4-5 位账号)不做全文替换——否则 ``"price": 0.1234`` 会被替换成
    非法 JSON;短账号走结构化键掩码即可。
    """
    out: list[str] = []
    for secret in secrets or ():
        value = str(secret or "")
        if len(value) >= 6 or (len(value) >= 4 and not value.isdigit()):
            out.append(value)
    return out


def mask_account_text(text: str) -> str:
    """自由文本里的「账号键...(值)」形态打码(引号/转义/无分隔符兼容);幂等。"""
    def _replace(match: re.Match[str]) -> str:
        head = match.group("head")
        tail = match.group("tail")
        quoted = head[-1:] in ("'", '"') and bool(tail)
        if not _looks_like_account(match.group("val"), quoted=quoted):
            return match.group(0)
        return f"{head}{mask_account(match.group('val'))}{tail}"

    return _ACCOUNT_TEXT_RE.sub(_replace, text)


def _maybe_parse_json(text: str) -> Any:
    """只对看起来像对象/数组的串尝试 JSON 解析;失败返回哨兵。"""
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return _NO_JSON
    try:
        return json.loads(stripped)
    except ValueError:
        return _NO_JSON


def redact_text(text: Any, secrets: Sequence[str] | None = None) -> str:
    """自由文本脱敏(报告/错误消息用):结构化优先,文本兜底。

    能整体 JSON 解析就递归按敏感键 mask(``{"account":"..."}`` / ``available`` 列表);
    否则按「token/账号键=值」正则(支持引号与转义),最后对已知 token 字面量兜底。
    """
    if text is None:
        return ""
    out = str(text)
    parsed = _maybe_parse_json(out)
    if parsed is not _NO_JSON:
        out = json.dumps(sanitize(parsed), ensure_ascii=False)
    out = _SECRET_TEXT_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{REDACTED}{m.group(3)}", out
    )
    out = mask_account_text(out)
    for value in _literal_secret_values(secrets):
        out = out.replace(value, REDACTED)
    return out


def mask_account(value: Any) -> Any:
    """资金账号只留后 4 位;过短的整串打码。非字符串原样交给 sanitize。"""
    if value is None or isinstance(value, (int, float, bool)):
        text = str(value) if value is not None else ""
    else:
        text = str(value)
    text = text.strip()
    if not text:
        return text
    if len(text) <= 4:
        return "***"
    return "***" + text[-4:]


def _mask_account_collection(value: Any, *, _depth: int = 0) -> Any:
    """``available`` 类账号集合逐项打码(字符串列表/字典列表/嵌套列表都覆盖)。"""
    if isinstance(value, Mapping):
        return sanitize(value, _depth=_depth + 1)
    if isinstance(value, (list, tuple, set, frozenset)):
        items: list[Any] = []
        for item in list(value)[:_MAX_ITEMS]:
            if isinstance(item, Mapping):
                items.append(sanitize(item, _depth=_depth + 1))
            elif isinstance(item, (list, tuple, set, frozenset)):
                items.append(_mask_account_collection(item, _depth=_depth + 1))
            else:
                items.append(mask_account(item))
        if len(value) > _MAX_ITEMS:
            return {"_count": len(value), "_items": items}
        return items
    return mask_account(value)


def _mask_explicit_accounts(value: Any, accounts: Sequence[str] | None) -> Any:
    """把「明确知道的账号」按词边界打码(含 1-5 位短号,但排除小数)。

    例:``"detail": "12345 busy"`` → ``"***2345 busy"``;
    ``"price": 0.12345`` / 文本 ``0.12345`` 不被误伤(前后是 `.`/数字则跳过)。
    """
    patterns: list[tuple[re.Pattern[str], str]] = []
    for account in accounts or ():
        text = str(account or "").strip()
        if not text:
            continue
        escaped = re.escape(text)
        patterns.append((re.compile(rf"(?<![\d.]){escaped}(?![\d.])"), mask_account(text)))
    if not patterns:
        return value

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            out = item
            for pattern, masked in patterns:
                out = pattern.sub(masked, out)
            return out
        if isinstance(item, Mapping):
            return {key: walk(val) for key, val in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(val) for val in item]
        return item

    return walk(value)


def sanitize_with_secrets(
    value: Any,
    secrets: Sequence[str] | None = None,
    account_values: Sequence[str] | None = None,
) -> Any:
    """``sanitize`` + 已知账号/token 字面量兜底(响应体等「内容不可控」场景用)。

    先按结构/JSON 键名脱敏,再对已知敏感值做全文替换;``account_values`` 是
    「当前/本次 query 明确知道的账号」(不论长度),用词边界打码——覆盖
    ``{"detail":"12345 busy"}`` 这类短号裸回显,同时不误伤 ``0.12345``。
    保留 dict/list 结构,解析失败时退化为字符串。
    """
    cleaned = sanitize(value)
    literals = _literal_secret_values(secrets)
    if literals:
        text = cleaned if isinstance(cleaned, str) else json.dumps(
            cleaned, ensure_ascii=False)
        for literal in literals:
            text = text.replace(literal, REDACTED)
        if isinstance(cleaned, str):
            cleaned = text
        else:
            try:
                cleaned = json.loads(text)
            except ValueError:  # pragma: no cover - 防御:json.dumps 输出必然可解析
                cleaned = text
    return _mask_explicit_accounts(cleaned, account_values)


def sanitize(value: Any, *, _depth: int = 0) -> Any:
    """递归脱敏 + 截断,输出可直接 json.dumps 的结构。"""
    if _depth > _MAX_DEPTH:
        return "<max-depth>"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_KEYS:
                out["_truncated_keys"] = len(value) - _MAX_KEYS
                break
            name = str(key)
            if _is_sensitive_key(name):
                out[name] = REDACTED
            elif _is_account_key(name):
                out[name] = mask_account(item)
            elif _is_account_list_key(name) and isinstance(
                    item, (list, tuple, set, frozenset)):
                # 只有列表/元组才按「账号集合」逐项打码;标量
                # {"accounts": 2} / {"available": 50000.0} / {"available": true}
                # 是计数/金额/开关,必须原样保留(防过脱敏)。
                out[name] = _mask_account_collection(item, _depth=_depth + 1)
            else:
                out[name] = sanitize(item, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [sanitize(item, _depth=_depth + 1) for item in list(value)[:_MAX_ITEMS]]
        if len(value) > _MAX_ITEMS:
            return {"_count": len(value), "_items": items}
        return items
    if isinstance(value, str):
        # 结构化优先:字符串里是 JSON 对象/数组时先解析,再按敏感键递归 mask
        # (覆盖服务端把 `{"account":"..."}` / `available` 列表塞进 body 字符串的情形)。
        parsed = _maybe_parse_json(value)
        if parsed is not _NO_JSON:
            return sanitize(parsed, _depth=_depth + 1)
        # 文本兜底:账号被拼进 URL/错误文本(account=xxx / 引号 / 转义)也要打码。
        text = mask_account_text(value)
        return text if len(text) <= _MAX_STR else text[:_MAX_STR] + "…(truncated)"
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return repr(value)
        return value
    if value is None:
        return None
    if is_dataclass(value) and not isinstance(value, type):
        return sanitize(asdict(value), _depth=_depth + 1)
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except (TypeError, ValueError):  # pragma: no cover - 防御
            pass
    return repr(value)[:_MAX_STR]


# ---------------------------------------------------------------- trace 上下文
_trace_ctx: ContextVar[str | None] = ContextVar("exec_broker_trace_id", default=None)
_corr_ctx: ContextVar[str | None] = ContextVar("exec_broker_correlation_id", default=None)


def new_trace_id() -> str:
    return "tr-" + datetime.now().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]


def current_trace_id() -> str | None:
    return _trace_ctx.get()


def current_correlation_id() -> str | None:
    return _corr_ctx.get()


@contextmanager
def broker_trace(
    trace_id: str | None = None,
    correlation_id: str | None = None,
) -> Iterator[str]:
    """在一次业务动作内固定 trace_id(可嵌套;退出时恢复外层)。"""
    trace_token = _trace_ctx.set(trace_id or new_trace_id())
    corr_token = _corr_ctx.set(correlation_id)
    try:
        yield _trace_ctx.get() or ""
    finally:
        _trace_ctx.reset(trace_token)
        _corr_ctx.reset(corr_token)


def effective_trace_id(owner: Any = None) -> str:
    """上下文优先;否则用客户端自带的 trace_id;都没有则生成一次并挂在客户端上。"""
    trace = current_trace_id()
    if trace:
        return trace
    if owner is not None:
        trace = getattr(owner, "trace_id", None)
        if not trace:
            trace = new_trace_id()
            try:
                owner.trace_id = trace
            except AttributeError:  # pragma: no cover - 冻结对象兜底
                pass
        return str(trace)
    return new_trace_id()


# ---------------------------------------------------------------- 默认目录
def default_log_dir() -> Path:
    override = str(os.environ.get(LOG_DIR_ENV) or "").strip()
    if override:
        return Path(override)
    try:
        from pick_repo import data_root  # noqa: PLC0415

        return Path(data_root()) / "data" / "logs"
    except Exception:  # noqa: BLE001 - 数据根解析失败时回落本仓
        return Path(__file__).resolve().parents[2] / "data" / "logs"


class BrokerIOLogger:
    """append-only JSONL 写入器(单行一次 write,0600)。"""

    def __init__(self, log_dir: str | Path | None = None, *, enabled: bool | None = None) -> None:
        self._explicit_dir = log_dir is not None
        self.log_dir = Path(log_dir) if log_dir is not None else None
        self.enabled = enabled

    # -- 开关/路径
    def resolve_enabled(self) -> bool:
        if self.enabled is not None:
            return bool(self.enabled)
        switch = str(os.environ.get(LOG_SWITCH_ENV) or "").strip().lower()
        if switch in ("off", "0", "false", "no"):
            return False
        if os.environ.get(LOG_DIR_ENV):
            return True
        # 单元测试默认不落生产日志目录;要验日志的用例显式注入 log_dir。
        if os.environ.get("PYTEST_CURRENT_TEST") and not self._explicit_dir:
            return False
        return True

    def resolve_dir(self) -> Path:
        return self.log_dir if self.log_dir is not None else default_log_dir()

    def path_for(self, when: datetime | None = None) -> Path:
        stamp = (when or datetime.now()).strftime("%Y%m")
        return self.resolve_dir() / f"{LOG_PREFIX}_{stamp}.jsonl"

    # -- 写
    def log(
        self,
        *,
        action: str,
        trace_id: str | None = None,
        correlation_id: str | None = None,
        request: Any = None,
        response: Any = None,
        latency_ms: float | int | None = None,
        result: str = "ok",
        error_kind: str | None = None,
        error: str | None = None,
        extra: Mapping[str, Any] | None = None,
        secrets: Sequence[str] | None = None,
    ) -> Path | None:
        if not self.resolve_enabled():
            return None
        now = datetime.now().astimezone()
        record: dict[str, Any] = {
            "ts": now.isoformat(timespec="milliseconds"),
            "trace_id": trace_id or current_trace_id(),
            "correlation_id": correlation_id or current_correlation_id(),
            "action": action,
            "request": sanitize(request) if request is not None else None,
            "response": sanitize(response) if response is not None else None,
            "latency_ms": None if latency_ms is None else round(float(latency_ms), 1),
            "result": result,
            "error_kind": error_kind,
        }
        if error:
            record["error"] = sanitize(error)
        if extra:
            for key, value in extra.items():
                record.setdefault(str(key), sanitize(value))
        line = json.dumps(record, ensure_ascii=False) + "\n"
        # 字面量兜底:即使 token 被服务端原样回显在自由文本里,也不落盘。
        # 纯数字短值(4-5 位账号)不做全文替换,防止把价格等数字改成非法 JSON;
        # 这类短账号已由结构化键掩码/文本账号形态兜底。
        for text in _literal_secret_values(secrets):
            line = line.replace(text, REDACTED)
        path = self.path_for(now)
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, FILE_MODE)
            try:
                # 无论新建还是已存在,都强制 0600(私有日志,防继承宽松权限)。
                try:
                    os.fchmod(fd, FILE_MODE)
                except (AttributeError, OSError):  # pragma: no cover - 平台不支持时回落
                    os.chmod(path, FILE_MODE)
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError as exc:  # 日志失败不阻断交易,但必须显式可见
            print(f"[broker-io-log] 写日志失败 {path}: {exc}", file=sys.stderr)
            return None
        return path


_default_logger: BrokerIOLogger | None = None


def get_default_logger() -> BrokerIOLogger:
    global _default_logger
    if _default_logger is None:
        _default_logger = BrokerIOLogger()
    return _default_logger


def set_default_logger(logger: BrokerIOLogger | None) -> None:
    global _default_logger
    _default_logger = logger


def logger_for(owner: Any) -> BrokerIOLogger:
    logger = getattr(owner, "io_logger", None)
    return logger if isinstance(logger, BrokerIOLogger) else get_default_logger()


# ---------------------------------------------------------------- 调用装饰器(mock 路径)
_SIGNATURE_CACHE: dict[Any, inspect.Signature] = {}


def _signature(fn: Callable[..., Any]) -> inspect.Signature:
    sig = _SIGNATURE_CACHE.get(fn)
    if sig is None:
        sig = inspect.signature(fn)
        _SIGNATURE_CACHE[fn] = sig
    return sig


def _bound_arguments(fn: Callable[..., Any], self_obj: Any, args: tuple, kwargs: dict) -> dict[str, Any]:
    try:
        bound = _signature(fn).bind_partial(self_obj, *args, **kwargs)
    except TypeError:  # pragma: no cover - 参数异常交给原函数报
        return {}
    bound.arguments.pop("self", None)
    return dict(bound.arguments)


def _correlation_from(arguments: Mapping[str, Any]) -> str | None:
    for key in ("client_order_id", "entrust_no"):
        value = arguments.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _result_summary(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return {
            "count": len(value),
            "items": [sanitize(item) for item in list(value)[:_MAX_ITEMS]],
        }
    return sanitize(value)


def _error_kind(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    return str(code) if code else type(exc).__name__


def emit(
    owner: Any,
    *,
    action: str,
    request: Any = None,
    response: Any = None,
    latency_ms: float | None = None,
    result: str = "ok",
    error_kind: str | None = None,
    error: str | None = None,
    correlation_id: str | None = None,
    extra: Mapping[str, Any] | None = None,
    secrets: Sequence[str] | None = None,
) -> None:
    """给任意客户端实现写一条 IO 记录(easytrader 在 HTTP 层手动调用)。"""
    logger_for(owner).log(
        action=action,
        trace_id=effective_trace_id(owner),
        correlation_id=correlation_id,
        request=request,
        response=response,
        latency_ms=latency_ms,
        result=result,
        error_kind=error_kind,
        error=error,
        extra=extra,
        secrets=secrets,
    )


def log_broker_call(action: str | None = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """装饰 BrokerClient 公开方法:自动计时、记录入参/结果/错误并脱敏。"""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        name = action or fn.__name__

        @functools.wraps(fn)
        def wrapper(self_obj: Any, *args: Any, **kwargs: Any) -> Any:
            arguments = _bound_arguments(fn, self_obj, args, kwargs)
            started = time.monotonic()
            try:
                value = fn(self_obj, *args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - 原样抛出,只是先记日志
                emit(
                    self_obj,
                    action=name,
                    request=arguments or None,
                    response=getattr(exc, "raw", None),
                    latency_ms=(time.monotonic() - started) * 1000.0,
                    result="error",
                    error_kind=_error_kind(exc),
                    error=str(exc),
                    correlation_id=_correlation_from(arguments),
                )
                raise
            emit(
                self_obj,
                action=name,
                request=arguments or None,
                response=_result_summary(value),
                latency_ms=(time.monotonic() - started) * 1000.0,
                result="ok",
                correlation_id=_correlation_from(arguments),
            )
            return value

        return wrapper

    return decorator


def iter_entries(path: str | Path) -> Iterator[dict[str, Any]]:
    """读日志文件逐行解析(测试/排障用;坏行显式跳过并返回 None 行计数由调用方处理)。"""
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                record = json.loads(text)
            except ValueError:  # pragma: no cover - 写入端保证合法 JSON
                continue
            if isinstance(record, dict):
                yield record