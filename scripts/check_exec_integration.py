#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_exec_integration.py — 真实客户端对接自测(批 7 C:只给地址 + token 就能跑)。

用法::

    export EXEC_BROKER_TOKEN='...'          # token 只放环境变量,不写文件/不进日志
    python3 scripts/check_exec_integration.py \
        --base-url http://<交易机>:1430 --token-env EXEC_BROKER_TOKEN \
        [--account 1234567] [--read-only|--allow-order] [--qty 100] [--json]

默认 **只读**:health → prepare → 账户核验 → balance → positions → today_entrusts
→ today_trades,逐项 PASS/FAIL + 耗时 + 脱敏摘要。``--allow-order``(显式)追加
「限价保护价买 100 股 → 查委托 → 撤单 → 查撤单」。

安全约束(硬编码,不提供关闭开关):
- 下单只走 **限价买**(``POST /buy``),价格必须 **低于现价**(默认低 6% 的保护价);
  标的无持仓读不到现价时,显式 ``--price`` 必须再加 ``--confirm-unpriced-price``
  声明已人工核对;**绝不调用 market_buy/market_sell**,绝不卖;
- 单次发送(``max_attempts=1``),脚本自身不重试;重跑同一天复用同一幂等键,
  发现同键委托已存在 → 不重发(终态则拒绝并提示换新键);
- 任一步失败不吞:输出 FAIL 项 + 错误码 + 已产生/已撤销委托,exit 2;
- token 只在内存里,不打印/不写盘;配置/摘要里的资金账号只留后 4 位。

退出码:0=全部通过;2=有 FAIL 或配置缺失(未开始下单)。

相关:``scripts/broker/io_log.py``(每次调用落 ``data/logs/exec_broker_io_YYYYMM.jsonl``)、
``docs/auto-trade/real-client-connect-test.md``(接入当天操作手册)。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from broker import io_log  # noqa: E402
from broker.base import (  # noqa: E402
    STATUS_CANCELLED,
    STATUS_FILLED,
    STATUS_PARTIAL,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    BrokerError,
)
from broker.easytrader_client import EasyTraderClient  # noqa: E402
from broker.real_config import load_real_config  # noqa: E402

DEFAULT_QTY = 100
MAX_QTY = 1000
DEFAULT_PROTECTION_PCT = 0.06
MIN_PROTECTION_PCT = 0.01
MAX_PROTECTION_PCT = 0.20
_ACTIVE_STATUSES = frozenset({STATUS_SUBMITTED, STATUS_PARTIAL})


@dataclass
class Step:
    name: str
    ok: bool
    latency_ms: float
    detail: str
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out = {
            "name": self.name,
            "ok": self.ok,
            "latency_ms": round(self.latency_ms, 1),
            "detail": self.detail,
        }
        if self.data:
            out["data"] = self.data
        return out


# ---------------------------------------------------------------- 脱水/格式化
def _display_url(url: str) -> str:
    """去掉 URL 里可能夹带的用户名/密码(userinfo),只展示 scheme://host:port/path。"""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:  # pragma: no cover - 防御
        return url


def _money(value: Any) -> str:
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return str(value)


def _mask(value: str | None) -> str:
    return str(io_log.mask_account(value or ""))


def _status_histogram(items: list[Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        status = str(getattr(item, "status", "") or "unknown")
        out[status] = out.get(status, 0) + 1
    return out


def _protection_price(current: float, pct: float) -> float:
    """保护价 = 现价 × (1-pct),按 0.001 向下取整;买单价必须低于现价。"""
    raw = float(current) * (1.0 - float(pct))
    return max(0.001, math.floor(raw * 1000.0 + 1e-9) / 1000.0)


# ---------------------------------------------------------------- 参数/配置
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="真实客户端对接自测(默认只读;--allow-order 才下 100 股保护价限价单并撤单)",
    )
    ap.add_argument("--base-url", help="客户端地址,如 http://<交易机>:1430"
                                       "(缺省:环境 EXECUTOR_BROKER_URL 或配置文件 base_url)")
    ap.add_argument("--token-env", help="token 所在环境变量名(缺省:EXECUTOR_BROKER_TOKEN_ENV / "
                                        "配置文件 token_env / EXECUTOR_BROKER_TOKEN)")
    ap.add_argument("--account", help="资金账号(缺省:EXECUTOR_BROKER_ACCOUNT 或配置文件 account_id)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--read-only", action="store_true", help="只读自测(默认)")
    mode.add_argument("--allow-order", action="store_true",
                      help="追加一笔 100 股保护价限价买单并立即撤单(显式风险确认)")
    mode.add_argument("--self-test", action="store_true",
                      help="离线自测(零外网, 只写 /tmp): 校验客户端审计日志 schema/脱敏/"
                           "幂等键(2026-12-05 仿真保真度 STEP 6; 复用 exec_client_audit 自测)")
    ap.add_argument("--symbol", help="--allow-order 必填:ETF/股票代码(如 159023)")
    ap.add_argument("--price", type=float, help="--allow-order 可选:显式保护价(必须低于现价)")
    ap.add_argument("--confirm-unpriced-price", action="store_true",
                    help="--price 且标的无持仓(读不到现价)时,显式确认已人工核对低于市价")
    ap.add_argument("--qty", type=int, default=DEFAULT_QTY, help=f"下单份额(默认 {DEFAULT_QTY},整百)")
    ap.add_argument("--protection-pct", type=float, default=DEFAULT_PROTECTION_PCT,
                    help="保护价相对现价的折扣(默认 0.06,即低 6 个百分点)")
    ap.add_argument("--client-order-id", help="幂等键(缺省按 日期+代码+份额 生成)")
    ap.add_argument("--timeout", type=float, help="单次 HTTP 超时秒数(缺省:配置 timeout_sec 或 10)")
    ap.add_argument("--min-interval", type=float, default=1.0,
                    help="两次调用最小间隔秒(默认 1.0,对齐 easytrader 节流;测试可传 0)")
    ap.add_argument("--config", help="配置文件路径(缺省 data/exec_real_config.json)")
    ap.add_argument("--log-dir", help="IO 日志目录(缺省 <数据根>/data/logs)")
    ap.add_argument("--json", action="store_true", help="只输出机器可读 JSON(不含 token)")
    return ap


@dataclass
class Resolved:
    base_url: str
    token: str
    account: str
    token_env: str
    timeout: float


def resolve_args(args: argparse.Namespace, env: dict[str, str] | None = None) -> Resolved:
    source = dict(os.environ if env is None else env)
    if args.config:
        source["EXEC_REAL_CONFIG"] = str(Path(args.config).expanduser())
    config = load_real_config(source)

    base_url = (args.base_url or source.get("EXECUTOR_BROKER_URL") or "").strip() \
        or (config.base_url if config else "")
    base_url = base_url.rstrip("/")
    if not base_url:
        raise BrokerError("config_missing", "缺 --base-url / EXECUTOR_BROKER_URL / 配置文件 base_url",
                          raw={"missing": ["base_url"]})
    # 与 real_config.resolve_real_credentials 同口径:必须是完整 http(s) 地址;
    # 错误消息**不回显具体值**(防 --base-url 里夹带 user:pass 之类泄漏到报告/日志)。
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BrokerError("config_invalid",
                          "--base-url 必须是完整的 http(s) 地址(含主机,如 http://host:1430)",
                          raw={"field": "base_url"})
    if parts.username or parts.password:
        raise BrokerError("config_invalid",
                          "--base-url 不应包含用户名/密码(userinfo);token 请放环境变量",
                          raw={"field": "base_url"})

    token_env = (args.token_env or source.get("EXECUTOR_BROKER_TOKEN_ENV") or "").strip() \
        or (config.token_env if config else "") or "EXECUTOR_BROKER_TOKEN"
    token = (source.get(token_env) or "").strip()
    if not token:
        raise BrokerError(
            "config_missing",
            f"环境变量 {token_env} 为空:请先 export {token_env}='<token>'(token 不要写进文件)",
            raw={"missing": [token_env]},
        )

    account = (args.account or source.get("EXECUTOR_BROKER_ACCOUNT") or "").strip() \
        or (config.account_id if config else "")
    timeout = float(args.timeout or (config.timeout_sec if config else 10.0))
    if timeout <= 0 or timeout > 120:
        raise BrokerError("config_invalid", f"--timeout 越界: {timeout}", raw={"timeout": timeout})
    return Resolved(base_url=base_url, token=token, account=account, token_env=token_env, timeout=timeout)


# ---------------------------------------------------------------- 步骤执行
def _run_step(
    steps: list[Step],
    name: str,
    action: Callable[[], Any],
    describe: Callable[[Any], tuple[bool, str, dict[str, Any]]],
) -> Step:
    started = time.monotonic()
    try:
        value = action()
    except BrokerError as exc:
        step = Step(name=name, ok=False, latency_ms=(time.monotonic() - started) * 1000.0,
                    detail=f"{exc.code}: {exc.message}", data={"error_kind": exc.code})
    except Exception as exc:  # noqa: BLE001 - 脚本自测:任何异常都算 FAIL 不吞
        step = Step(name=name, ok=False, latency_ms=(time.monotonic() - started) * 1000.0,
                    detail=f"{type(exc).__name__}: {exc}", data={"error_kind": type(exc).__name__})
    else:
        ok, detail, data = describe(value)
        step = Step(name=name, ok=bool(ok), latency_ms=(time.monotonic() - started) * 1000.0,
                    detail=detail, data=data)
    steps.append(step)
    return step


def run_read_only(client: EasyTraderClient, account: str) -> list[Step]:
    steps: list[Step] = []

    def describe_health(value: Any) -> tuple[bool, str, dict[str, Any]]:
        payload = value if isinstance(value, dict) else {}
        ok = payload.get("ok") is not False
        extra = {k: payload.get(k) for k in ("executor", "version", "account_id") if payload.get(k)}
        return ok, ("ok" if ok else "服务端报告 ok=false") + (
            f";{json.dumps(io_log.sanitize(extra), ensure_ascii=False)}" if extra else ""
        ), {"ok": ok}

    _run_step(steps, "health", client.health, describe_health)

    def describe_prepare(value: Any) -> tuple[bool, str, dict[str, Any]]:
        payload = value if isinstance(value, dict) else {}
        verified = payload.get("account_verified")
        if account and verified is not True:
            return False, f"prepare 未读回核验账户(account_verified={verified!r})", {"account_verified": verified}
        active = payload.get("active_account")
        if account:
            return True, f"就绪,账户核验一致({_mask(str(active))})", {"account_verified": True}
        return True, "就绪(未指定账户,跳过切账户核验)", {"account_verified": bool(verified)}

    _run_step(steps, "prepare", client.prepare, describe_prepare)

    def do_account() -> dict[str, Any]:
        if not account:
            return {"skipped": True}
        return client.switch_account(account)

    def describe_account(value: Any) -> tuple[bool, str, dict[str, Any]]:
        payload = value if isinstance(value, dict) else {}
        if payload.get("skipped"):
            return True, "未指定账户,跳过(单账户场景可接受)", {"skipped": True}
        active = str(payload.get("active_account") or "")
        if active != account:
            return False, f"读回账户 {_mask(active)} 与目标 {_mask(account)} 不一致", {"active_account": _mask(active)}
        return True, f"账户读回一致({_mask(active)})", {"active_account": _mask(active)}

    _run_step(steps, "account", do_account, describe_account)

    def describe_balance(value: Any) -> tuple[bool, str, dict[str, Any]]:
        available = getattr(value, "available_cash", None)
        total = getattr(value, "total_assets", None)
        return True, f"可用资金 {_money(available)} 元,总资产 {_money(total)} 元", {
            "available_cash": available, "total_assets": total}

    _run_step(steps, "balance", client.balance, describe_balance)

    def describe_positions(value: Any) -> tuple[bool, str, dict[str, Any]]:
        items = list(value or [])
        symbols = [str(getattr(p, "security", "")) for p in items[:5]]
        tail = f" {','.join(symbols)}" if symbols else ""
        return True, f"{len(items)} 个持仓{tail}", {"count": len(items)}

    _run_step(steps, "positions", client.positions, describe_positions)

    def describe_entrusts(value: Any) -> tuple[bool, str, dict[str, Any]]:
        items = list(value or [])
        return True, f"{len(items)} 笔当日委托 {json.dumps(_status_histogram(items), ensure_ascii=False)}", {
            "count": len(items), "status": _status_histogram(items)}

    _run_step(steps, "today_entrusts", client.today_entrusts, describe_entrusts)

    def describe_trades(value: Any) -> tuple[bool, str, dict[str, Any]]:
        items = list(value or [])
        return True, f"{len(items)} 笔当日成交", {"count": len(items)}

    _run_step(steps, "today_trades", client.today_trades, describe_trades)
    return steps


def _find_entrust(client: EasyTraderClient, *, entrust_no: str | None, key: str) -> Any | None:
    for entrust in client.today_entrusts():
        if entrust_no and str(getattr(entrust, "entrust_no", "")) == str(entrust_no):
            return entrust
        if key and str(getattr(entrust, "client_order_id", "") or "") == key:
            return entrust
    return None


def run_order_flow(
    client: EasyTraderClient,
    *,
    symbol: str,
    qty: int,
    price_arg: float | None,
    protection_pct: float,
    key: str,
    created: list[dict[str, Any]],
    cancelled: list[dict[str, Any]],
    report_note: Callable[[str], None],
    confirm_unpriced_price: bool = False,
) -> list[Step]:
    steps: list[Step] = []

    def resolve_price() -> dict[str, Any]:
        current = None
        for position in client.positions():
            if str(getattr(position, "security", "")) == symbol:
                current = getattr(position, "current_price", None)
                break
        if price_arg is not None:
            price = float(price_arg)
            if current is not None and price >= float(current):
                raise BrokerError(
                    "invalid_request",
                    f"显式保护价 {price} 不低于现价 {current},拒绝下单(限价买可能立即成交)",
                    raw={"price": price, "current": current},
                )
            if current is None and not confirm_unpriced_price:
                # F5:持仓里读不到现价时无法自动校验;必须由调用者显式确认,不默默放行。
                raise BrokerError(
                    "invalid_request",
                    f"持仓里读不到 {symbol} 现价,无法自动校验显式价 {price} 低于市价;"
                    "如已人工核对,请加 --confirm-unpriced-price 再下单",
                    raw={"symbol": symbol, "price": price},
                )
            return {"price": price, "current": current, "source": "cli"}
        if current is None:
            raise BrokerError(
                "invalid_request",
                f"持仓里读不到 {symbol} 现价,无法算保护价;请用 --price 显式指定"
                f"(必须低于现价;无现价时再加 --confirm-unpriced-price)",
                raw={"symbol": symbol},
            )
        return {"price": _protection_price(float(current), protection_pct),
                "current": float(current), "source": "positions"}

    def describe_price(value: Any) -> tuple[bool, str, dict[str, Any]]:
        current = value.get("current")
        detail = f"保护价 {value['price']:.3f}"
        if current is not None:
            detail += f"(现价 {float(current):.3f},低 {(1 - value['price'] / float(current)):.1%})"
        else:
            detail += "(持仓里读不到现价,已按 --confirm-unpriced-price 人工确认低于市价)"
        return True, detail, value

    price_step = _run_step(steps, "protection_price", resolve_price, describe_price)
    if not price_step.ok:
        return steps
    price = float(price_step.data["price"])

    report_note(
        f"风险确认:即将以限价 {price:.3f} 买入 {symbol} {qty} 股(保护价低于现价,正常不会成交),"
        f"随后查委托并撤单。幂等键={key}。绝不市价、绝不重试、不卖出。"
    )

    def precheck() -> dict[str, Any]:
        existing = _find_entrust(client, entrust_no=None, key=key)
        if existing is None:
            return {"found": False}
        return {"found": True, "entrust_no": str(getattr(existing, "entrust_no", "") or ""),
                "status": str(getattr(existing, "status", "") or "")}

    def describe_precheck(value: Any) -> tuple[bool, str, dict[str, Any]]:
        if not value["found"]:
            return True, "无同键委托,可以下单(单发一次)", value
        status = value["status"]
        if status in _ACTIVE_STATUSES:
            return True, f"同键委托已存在({value['entrust_no']}, {status}),本轮不重发", value
        return False, (f"同键委托已处于终态({value['entrust_no']}, {status}),拒绝重复下单;"
                       f"如需重跑请用 --client-order-id 换新键"), value

    pre = _run_step(steps, "idempotency_precheck", precheck, describe_precheck)
    if not pre.ok:
        return steps

    entrust_no = str(pre.data.get("entrust_no") or "")
    if not pre.data["found"]:
        def place() -> Any:
            return client.buy(symbol, price, qty, client_order_id=key)

        def describe_place(order: Any) -> tuple[bool, str, dict[str, Any]]:
            status = str(getattr(order, "status", "") or "")
            order_entrust = str(getattr(order, "entrust_no", "") or "")
            created.append({
                "entrust_no": order_entrust,
                "client_order_id": key,
                "status": status,
                "price": getattr(order, "price", price),
                "qty": qty,
            })
            if status == STATUS_REJECTED:
                return False, f"券商拒单: {getattr(order, 'reject_reason', None) or order.message}", {
                    "status": status, "entrust_no": order_entrust}
            if status == STATUS_FILLED:
                return False, f"保护价单竟然成交(价格选取有误): {order_entrust}", {
                    "status": status, "entrust_no": order_entrust}
            return True, f"已受理({status}),委托号 {order_entrust or '未返回'}", {
                "status": status, "entrust_no": order_entrust}

        placed = _run_step(steps, "place_limit_buy", place, describe_place)
        entrust_no = str(placed.data.get("entrust_no") or entrust_no)
        if not placed.ok:
            # 下单报错也可能是「服务端已受理但客户端超时/5xx」:按幂等键回查一次,
            # 把已产生的委托查出来给人工处置,绝不留「不知道有没有下出去」的黑洞。
            def reconcile_place() -> Any:
                entrust = _find_entrust(client, entrust_no=None, key=key)
                if entrust is None:
                    raise BrokerError(
                        "entrust_not_found",
                        "下单报错后按幂等键回查不到委托(可能未受理;请到客户端人工确认当日委托)",
                        raw={"client_order_id": key},
                    )
                return entrust

            def describe_reconcile(entrust: Any) -> tuple[bool, str, dict[str, Any]]:
                status = str(getattr(entrust, "status", "") or "")
                number = str(getattr(entrust, "entrust_no", "") or "")
                created.append({"entrust_no": number, "client_order_id": key,
                                "status": status, "price": price, "qty": qty})
                return True, (f"下单报错但查到同键委托 {number}({status});不重发,"
                              f"请人工确认/撤销"), {"entrust_no": number, "status": status}

            _run_step(steps, "place_reconcile", reconcile_place, describe_reconcile)
            return steps
    else:
        steps.append(Step(name="place_limit_buy", ok=True, latency_ms=0.0,
                          detail="复用已存在的同键委托,未重发", data={"reused": True,
                                                                     "entrust_no": entrust_no}))

    def confirm_entrust() -> Any:
        entrust = _find_entrust(client, entrust_no=entrust_no or None, key=key)
        if entrust is None:
            raise BrokerError("entrust_not_found",
                              f"当日委托里找不到 {entrust_no or key}", raw={"entrust_no": entrust_no})
        return entrust

    def describe_confirm(entrust: Any) -> tuple[bool, str, dict[str, Any]]:
        status = str(getattr(entrust, "status", "") or "")
        number = str(getattr(entrust, "entrust_no", "") or entrust_no)
        if status == STATUS_FILLED:
            return False, f"委托 {number} 已成交(保护价失效)", {"status": status, "entrust_no": number}
        if status in _ACTIVE_STATUSES:
            return True, f"委托 {number} 在册({status})", {"status": status, "entrust_no": number}
        return False, f"委托 {number} 状态异常: {status}", {"status": status, "entrust_no": number}

    confirmed = _run_step(steps, "confirm_entrust", confirm_entrust, describe_confirm)
    entrust_no = str(confirmed.data.get("entrust_no") or entrust_no)
    if not confirmed.ok:
        return steps

    def cancel() -> Any:
        result = client.cancel_entrust(entrust_no)
        return result

    def describe_cancel(result: Any) -> tuple[bool, str, dict[str, Any]]:
        status = str(getattr(result, "status", "") or "")
        if status == STATUS_CANCELLED:
            cancelled.append({"entrust_no": entrust_no, "status": status})
            return True, f"撤单成功({entrust_no})", {"status": status}
        return False, (f"撤单未成功: {getattr(result, 'reject_reason', None) or status} "
                       f"{getattr(result, 'message', '') or ''}"), {"status": status}

    _run_step(steps, "cancel_entrust", cancel, describe_cancel)

    def confirm_cancel() -> Any:
        entrust = _find_entrust(client, entrust_no=entrust_no or None, key=key)
        if entrust is None:
            raise BrokerError("entrust_not_found", f"撤单后查不到 {entrust_no}", raw={"entrust_no": entrust_no})
        return entrust

    def describe_confirm_cancel(entrust: Any) -> tuple[bool, str, dict[str, Any]]:
        status = str(getattr(entrust, "status", "") or "")
        if status == STATUS_CANCELLED:
            return True, f"委托 {entrust_no} 已确认撤销", {"status": status}
        if status == STATUS_FILLED:
            return False, f"委托 {entrust_no} 已成交,无法撤销(请人工核对)", {"status": status}
        return False, f"撤单后状态仍为 {status}(可能未生效,请手动核查)", {"status": status}

    _run_step(steps, "confirm_cancel", confirm_cancel, describe_confirm_cancel)
    return steps


# ---------------------------------------------------------------- 主流程
def _redact_value(value: Any, secrets: list[str]) -> Any:
    """递归把字符串值里的敏感形态/token/账号字面量替换掉(报告 data/notes 用)。"""
    if isinstance(value, dict):
        return {key: _redact_value(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, secrets) for item in value]
    if isinstance(value, str):
        return io_log.redact_text(value, secrets)
    return value


def _sanitized_steps(steps: list[Step], secrets: list[str]) -> list[dict[str, Any]]:
    """报告输出前的最后一道脱敏:详情/数据里即便夹带服务端回显的 token/账号也不落报告。"""
    out: list[dict[str, Any]] = []
    for step in steps:
        item = step.as_dict()
        item["detail"] = io_log.redact_text(item["detail"], secrets)
        if "data" in item:
            item["data"] = _redact_value(item["data"], secrets)
        out.append(item)
    return out


def _emit_report(
    report: dict[str, Any],
    steps: list[Step],
    *,
    json_mode: bool,
    log_file: str | None,
    secret: str = "",
    account: str = "",
) -> None:
    # token + 资金账号都进 redact 的 secrets(账户读回值/错误文本双保险);
    # 字符串层另有「account=xxx」形态兜底,见 io_log.redact_text。
    secrets = [value for value in (secret, account) if value]
    clean_steps = _sanitized_steps(steps, secrets)
    payload = dict(report)
    payload["notes"] = _redact_value(list(report.get("notes") or []), secrets)
    payload["orders"] = _redact_value(report.get("orders") or {}, secrets)
    if json_mode:
        payload["steps"] = clean_steps
        print(json.dumps(payload, ensure_ascii=False, indent=1))
        return
    print(f"exec_integration mode={report['mode']} ok={report['ok']} "
          f"trace_id={report['trace_id']}")
    print(f"  base_url={report['base_url']} account={report['account'] or '(未指定)'} "
          f"token_env={report['token_env']}")
    for step in clean_steps:
        mark = "PASS" if step["ok"] else "FAIL"
        print(f"  [{mark}] {step['name']:<22} {step['latency_ms']:7.1f}ms  {step['detail']}")
    orders = payload.get("orders") or {}
    if orders.get("created") or orders.get("cancelled"):
        print(f"  委托记录: created={orders.get('created')} cancelled={orders.get('cancelled')}")
    if log_file:
        print(f"  结构化日志: {log_file}")
    if not report["ok"]:
        print("  结论: FAIL —— 见上方失败项与日志(不得据此下单/上线)", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        # 离线自测: 零外网零生产写(只写系统临时目录), 校验客户端审计日志链路。
        from exec_client_audit import main as audit_self_test
        return audit_self_test(["--self-test"])
    started = time.monotonic()
    token_env_name = (args.token_env or os.environ.get("EXECUTOR_BROKER_TOKEN_ENV")
                      or "EXECUTOR_BROKER_TOKEN")

    try:
        resolved = resolve_args(args)
    except BrokerError as exc:
        safe_message = io_log.redact_text(
            exc.message, [str(os.environ.get(token_env_name) or "")])
        if args.json:
            print(json.dumps({"ok": False, "error_kind": exc.code, "error": safe_message,
                              "steps": []}, ensure_ascii=False, indent=1))
        else:
            print(f"FAIL 配置: {exc.code}: {safe_message}", file=sys.stderr)
        return 2

    allow_order = bool(args.allow_order)
    if allow_order:
        if not (args.symbol or "").strip():
            print("FAIL 参数: --allow-order 必须同时给 --symbol(代码)", file=sys.stderr)
            return 2
        if args.qty <= 0 or args.qty % 100 != 0 or args.qty > MAX_QTY:
            print(f"FAIL 参数: --qty 必须是 100~{MAX_QTY} 的整百,收到 {args.qty}", file=sys.stderr)
            return 2
        if not (MIN_PROTECTION_PCT <= args.protection_pct <= MAX_PROTECTION_PCT):
            print(f"FAIL 参数: --protection-pct 必须在 "
                  f"{MIN_PROTECTION_PCT:.0%}~{MAX_PROTECTION_PCT:.0%}", file=sys.stderr)
            return 2
        if not resolved.account:
            # 下单必须知道落在哪个账户:不知道账户就不下单(多账户下写错账户 = 事故)。
            print("FAIL 参数: --allow-order 必须给 --account(或 EXECUTOR_BROKER_ACCOUNT / "
                  "配置文件 account_id),否则不下单", file=sys.stderr)
            return 2

    logger = io_log.BrokerIOLogger(args.log_dir) if args.log_dir else io_log.BrokerIOLogger()
    client = EasyTraderClient(
        base_url=resolved.base_url,
        token=resolved.token,
        account_id=resolved.account or None,
        timeout=resolved.timeout,
        min_interval=max(0.0, float(args.min_interval)),
        max_attempts=1,  # 自测脚本单发,绝不重试(防重复单)
        io_logger=logger,
    )
    trace_id = io_log.new_trace_id()
    steps: list[Step] = []
    created: list[dict[str, Any]] = []
    cancelled: list[dict[str, Any]] = []
    notes: list[str] = []

    def report_note(text: str) -> None:
        """下单前的风险确认必须**当场**打印(不能等报告收尾)。"""
        safe_text = io_log.redact_text(text, [resolved.token])
        notes.append(safe_text)
        print(safe_text, file=sys.stderr if args.json else sys.stdout, flush=True)

    mode_label = "allow_order" if allow_order else "read_only"

    with io_log.broker_trace(trace_id):
        steps.extend(run_read_only(client, resolved.account))
        read_ok = all(step.ok for step in steps)
        if allow_order and read_ok:
            symbol = args.symbol.strip()
            key = (args.client_order_id or "").strip() or (
                f"EXECCHK-{datetime.now().strftime('%Y%m%d')}-{symbol}-{args.qty}")
            report_note(f"幂等键={key}")
            steps.extend(run_order_flow(
                client,
                symbol=symbol,
                qty=args.qty,
                price_arg=args.price,
                protection_pct=args.protection_pct,
                key=key,
                created=created,
                cancelled=cancelled,
                report_note=report_note,
                confirm_unpriced_price=bool(args.confirm_unpriced_price),
            ))
        elif allow_order:
            steps.append(Step(name="allow_order", ok=False, latency_ms=0.0,
                              detail="只读步骤未全过,跳过下单(不下单本身就是保护)"))

    ok = all(step.ok for step in steps)
    report: dict[str, Any] = {
        "ok": ok,
        "mode": mode_label,
        "base_url": _display_url(resolved.base_url),
        "account": _mask(resolved.account) if resolved.account else "",
        "token_env": resolved.token_env or token_env_name,
        "trace_id": trace_id,
        "log_file": None,
        "orders": {"created": created, "cancelled": cancelled},
        "notes": notes,
        "duration_ms": round((time.monotonic() - started) * 1000.0, 1),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    log_file = logger.path_for()
    if logger.resolve_enabled():
        report["log_file"] = str(log_file)

    _emit_report(report, steps, json_mode=bool(args.json), log_file=report["log_file"],
                 secret=resolved.token, account=resolved.account)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())