# -*- coding: utf-8 -*-
"""MockBroker:确定性撮合客户端(G6)。

输入 = 当日行情(OHLC/14:55 尾盘价)+ 场景脚本(``scenarios.json``)。
输出 = 与真实客户端同一套 dataclass 的委托/成交/持仓/资金。

行情模式(2026-12-23 假价根治):
- 演示/回放:显式传 ``scenario`` → ``scenarios.json`` 固定样例价(仅供演练/测试/回放)。
- 生产:``scenario=None`` + ``quote_map`` 按标的真实行情 → 撮合/估值锚真实价;
  缺行情 ``market_data_missing`` fail-closed 拒编价,绝不回退场景样例价。

撮合规则(与 PRD §6.6 decision A/B/C 对齐,刻意简化):
- 限价买 ``price``:O <= price → 按 O 成交(decision A);否则 L <= price → 按 price
  成交(decision B);否则保持 submitted(等 14:57 market_buy 兜底,decision C)。
- 市价买/卖:按场景 ``tail_price``(14:55 价)成交。
  > 两种 14:55 别混:上面「14:57 兜底」是**执行器 tail 档**(2026-12-04 起 tail 14:57 /
  > sell 14:58);本行及下文 ``tail_price``/「14:55 价」是 **sim-trade 抓价口径**
  > (`trade-sim-trade-sell-order.timer` 14:55 抓收盘前价),两者时点不同、都按各自定时器为准。
- 涨停(``limit_up_price``)拒买、资金不足、持仓不足 → **业务拒绝**:落一条
  ``status=rejected`` 的委托并返回 ``OrderResult(status=rejected, reject_reason=<code>)``,
  不抛异常(与 EasyTraderClient 同语义);``fill_cap_shares`` 模拟部分成交。
- 状态持久化到 ``data/mock_broker_state.json``(可用 ``--reset`` 回到初始 10 万)。

确定性
------
- 委托号/成交号由 ``date + 自增序号`` 生成,同输入同输出;
- 同一 ``client_order_id`` 幂等,重复下单不重复成交;
- 状态文件原子写(tmp + os.replace),不产生半截 JSON。

CLI::

    python3 scripts/broker/mock_client.py --scenario low_open --date 20260907
    python3 scripts/broker/mock_client.py --scenario low_open --reset
    python3 scripts/broker/mock_client.py --action status
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

try:
    from .base import (
        STATUS_CANCELLED,
        STATUS_FILLED,
        STATUS_PARTIAL,
        STATUS_REJECTED,
        STATUS_SUBMITTED,
        Balance,
        BrokerClient,
        BrokerError,
        Entrust,
        Fill,
        OrderResult,
        Position,
    )
    from . import io_log
except ImportError:  # pragma: no cover - 直接以脚本方式运行(python3 scripts/broker/mock_client.py)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from broker import io_log  # type: ignore[no-redef]
    from broker.base import (  # type: ignore[no-redef]
        STATUS_CANCELLED,
        STATUS_FILLED,
        STATUS_PARTIAL,
        STATUS_REJECTED,
        STATUS_SUBMITTED,
        Balance,
        BrokerClient,
        BrokerError,
        Entrust,
        Fill,
        OrderResult,
        Position,
    )

SCHEMA_VERSION = "v1"
SCENARIOS_PATH = Path(__file__).with_name("scenarios.json")
DEFAULT_INITIAL_CASH = 100_000.0
DEFAULT_ACCOUNT_ID = "MOCK-001"


def default_state_path() -> Path:
    override = os.environ.get("MOCK_BROKER_STATE")
    if override:
        return Path(override).expanduser()
    repo = Path(os.environ.get("REPO") or Path(__file__).resolve().parents[2])
    return repo / "data" / "mock_broker_state.json"


def load_scenarios(path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    source = Path(path) if path else SCENARIOS_PATH
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BrokerError("scenario_file_missing", f"场景文件不存在: {source}") from exc
    except ValueError as exc:
        raise BrokerError("bad_scenario", f"场景文件不是合法 JSON: {source}: {exc}") from exc
    scenarios = payload.get("scenarios", payload)
    if not isinstance(scenarios, dict):
        raise BrokerError("bad_scenario", f"场景文件结构错误: {source}")
    return scenarios


def load_scenario(name: str, path: str | Path | None = None) -> dict[str, Any]:
    scenarios = load_scenarios(path)
    if name not in scenarios:
        raise BrokerError(
            "unknown_scenario",
            f"未知场景 {name!r}",
            raw={"scenario": name, "available": sorted(scenarios)},
        )
    scenario = dict(scenarios[name])
    scenario.setdefault("name", name)
    for key in ("open", "high", "low", "close", "prev_close"):
        if key not in scenario:
            raise BrokerError("bad_scenario", f"场景 {name} 缺字段 {key}")
    return scenario


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _round_price(value: float) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise BrokerError("invalid_request", f"price 必须为有限数,收到 {value!r}")
    return round(value, 4)


class MockBroker(BrokerClient):
    """确定性模拟券商。单个实例代表一个账户;状态文件可跨进程复用。

    两种行情模式(2026-12-23 假价根治,L65 执行语义契约同精神):
    - **演示/回放模式**(显式传 ``scenario``):行情来自 ``scenarios.json`` 场景脚本
      (固定样例价),仅供演练/测试/回放,生产链禁用(见 nextday_exec ``--scenario``)。
    - **生产模式**(``scenario=None`` + ``quote_map``):不加载任何场景假价;撮合/估值
      锚在调用方注入的**按标的真实行情**(quote_map,动作时点实抓价)上。缺行情的
      标的下单/撤兜底会抛 ``market_data_missing`` **fail-closed 拒编价**(绝不回退
      场景样例价);仅持仓估值允许成本价兜底(记账口径,不构成成交价)。
    """

    def __init__(
        self,
        scenario: str | None = None,
        date: str | None = None,
        *,
        state_path: str | Path | None = None,
        scenario_path: str | Path | None = None,
        initial_cash: float = DEFAULT_INITIAL_CASH,
        reset: bool = False,
        price_overrides: Mapping[str, float] | None = None,
        quote_map: Mapping[str, Mapping[str, Any]] | None = None,
        io_logger: io_log.BrokerIOLogger | None = None,
        trace_id: str | None = None,
    ) -> None:
        self.scenario_name = scenario
        self.scenario = None if scenario is None else load_scenario(scenario, scenario_path)
        # 账本接入(批 3b G8b):触发器已抓到当日真实价时,用价格覆盖把确定性撮合锚在
        # 「同一价格」上,使 mock 回报与 09:50/14:55 实抓价一致(不改变撮合规则本身)。
        self.price_overrides = {str(k): float(v) for k, v in (price_overrides or {}).items()}
        # 生产模式真实行情锚(2026-12-23): {etf_code: {prev_close/open/high/low/close/current}},
        # 由调用方(nextday_exec)动作时点实抓注入;只影响本实例,不落状态文件。
        self.quote_map = {str(k): dict(v) for k, v in (quote_map or {}).items()}
        self.date = str(date or (self.scenario or {}).get("date") or "")
        if not self.date:
            raise BrokerError("invalid_request", "MockBroker 需要 date(YYYYMMDD)")
        self.initial_cash = float(initial_cash)
        self.state_path = Path(state_path) if state_path else default_state_path()
        self.account_id = DEFAULT_ACCOUNT_ID
        # 批 7 B:mock 路径同样落 IO 日志(演练时与真实客户端同一套字段)。
        self.io_logger = io_logger
        self.trace_id = trace_id

        if reset or not self.state_path.exists():
            self.state = self._fresh_state()
            self._save()
        else:
            self.state = self._load_state()

    # ------------------------------------------------------------ 状态
    def _fresh_state(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "date": self.date,
            "scenario": self.scenario_name,
            "account_id": self.account_id,
            "initial_cash": self.initial_cash,
            "cash": self.initial_cash,
            "positions": {},
            "orders": [],
            "fills": [],
            "seq": 0,
        }

    def _load_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BrokerError(
                "bad_state",
                f"mock 状态文件损坏: {self.state_path}: {exc}",
                raw={"path": str(self.state_path)},
            ) from exc
        if self.scenario_name is not None and state.get("scenario") not in (None, self.scenario_name):
            raise BrokerError(
                "scenario_mismatch",
                f"状态文件场景={state.get('scenario')!r},本次={self.scenario_name!r};请加 --reset",
                raw={"state_scenario": state.get("scenario"), "scenario": self.scenario_name},
            )
        # 生产模式(scenario=None)不校验状态文件场景标签:标签只是演示模式的确定性
        # 防串门闸,生产链逐标的锚定真实行情(quote_map),旧状态文件的演示标签不构成
        # 拒绝理由(否则升级当日 place 全部 fail,2026-12-23 假价根治兼容性)。
        state.setdefault("positions", {})
        state.setdefault("orders", [])
        state.setdefault("fills", [])
        state.setdefault("seq", 0)
        state.setdefault("cash", self.initial_cash)
        state.setdefault("initial_cash", self.initial_cash)
        state.setdefault("account_id", self.account_id)
        return state

    def _save(self) -> None:
        _atomic_write_json(self.state_path, self.state)

    def reset(self) -> Balance:
        """回到初始资金(默认 10 万),清空持仓/委托/成交。"""
        self.state = self._fresh_state()
        self._save()
        return self.balance()

    def seed_position(self, security: str, amount: int, cost_price: float | None = None) -> None:
        """把账本已有持仓同步进 mock 账户(对账补位,不重复扣现金)。

        场景:09:50 走客户端失败、22:50 settle 用 etf_daily 第二来源补写了买入 → mock
        账户里没有这笔持仓;D+10 卖出前按账本持仓量补位,避免「账本有持仓、模拟账户没有」
        导致全部卖出被判 position_insufficient。只在持仓不足时补到目标量,已足够则不动。
        """
        target = int(amount)
        if target <= 0:
            return
        obj = self.state["positions"].get(security) or {
            "security": security, "name": None, "amount": 0, "available_amount": 0,
            "cost_price": 0.0,
        }
        held = int(obj.get("amount", 0))
        if held >= target:
            return
        delta = target - held
        old_cost = float(obj.get("cost_price") or 0.0) * held
        new_cost = old_cost + float(cost_price or 0.0) * delta
        obj["amount"] = target
        obj["available_amount"] = int(obj.get("available_amount", held)) + delta
        obj["cost_price"] = round(new_cost / target, 4) if target else 0.0
        self.state["positions"][security] = obj
        self._save()

    def _next_id(self, prefix: str) -> str:
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        return f"{prefix}{self.date}{self.state['seq']:04d}"

    def _today_orders(self) -> list[dict[str, Any]]:
        return [order for order in self.state["orders"] if order.get("date") == self.date]

    def _today_fills(self) -> list[dict[str, Any]]:
        return [fill for fill in self.state["fills"] if fill.get("date") == self.date]

    # ------------------------------------------------------------ 查询
    @io_log.log_broker_call()
    def prepare(self) -> dict[str, Any]:
        return {
            "ok": True,
            "account_id": self.account_id,
            "account_verified": True,  # Mock 单账户,构造即绑定,无需切换
            "scenario": self.scenario_name,
            "date": self.date,
            "state_path": str(self.state_path),
        }

    @io_log.log_broker_call()
    def switch_account(self, account: str | None = None) -> dict[str, Any]:
        """Mock 单账户:只接受自身账户号,其他账户显式拒绝(fail-closed)。"""
        target = str(account if account is not None else self.account_id).strip()
        if target != self.account_id:
            raise BrokerError(
                "account_mismatch",
                f"MockBroker 固定账户 {self.account_id},拒绝切到 {target!r}",
                retryable=False,
                raw={"target": target, "account_id": self.account_id},
            )
        return {"ok": True, "msg": "switched", "active_account": self.account_id}

    @io_log.log_broker_call()
    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "executor": "mock",
            "account_id": self.account_id,
            "scenario": self.scenario_name,
            "date": self.date,
        }

    @io_log.log_broker_call()
    def balance(self) -> Balance:
        market_value = 0.0
        for security, position in self.state["positions"].items():
            market_value += int(position.get("amount", 0)) * self._valuation_price(security)
        cash = float(self.state.get("cash", 0.0))
        return Balance(
            account_id=self.account_id,
            total_assets=round(cash + market_value, 4),
            available_cash=round(cash, 4),
            frozen_cash=0.0,
            market_value=round(market_value, 4),
        )

    @io_log.log_broker_call()
    def positions(self) -> list[Position]:
        out: list[Position] = []
        for security in sorted(self.state["positions"]):
            row = self.state["positions"][security]
            amount = int(row.get("amount", 0))
            close = self._valuation_price(security)
            out.append(
                Position(
                    security=security,
                    name=row.get("name"),
                    amount=amount,
                    available_amount=int(row.get("available_amount", amount)),
                    cost_price=row.get("cost_price"),
                    current_price=close,
                    market_value=round(amount * close, 4),
                )
            )
        return out

    @io_log.log_broker_call()
    def today_entrusts(self) -> list[Entrust]:
        report_order = self.scenario.get("report_order") if self.scenario else None
        out: list[Entrust] = []
        for order in self._today_orders():
            status = str(order.get("status", STATUS_SUBMITTED))
            if report_order == "fill_before_ack" and status in (STATUS_FILLED, STATUS_PARTIAL):
                status = STATUS_SUBMITTED
            out.append(
                Entrust(
                    entrust_no=str(order["entrust_no"]),
                    security=str(order["security"]),
                    side=str(order["side"]),
                    price=order.get("price"),
                    amount=int(order.get("amount", 0)),
                    filled_amount=int(order.get("filled_amount", 0)),
                    status=status,
                    order_time=order.get("created_at"),
                    client_status=str(order.get("status", "")),
                    client_order_id=order.get("client_order_id"),
                )
            )
        return out

    @io_log.log_broker_call()
    def today_trades(self) -> list[Fill]:
        out: list[Fill] = []
        for fill in self._today_fills():
            item = Fill(
                fill_id=str(fill["fill_id"]),
                entrust_no=str(fill.get("entrust_no") or ""),
                security=str(fill["security"]),
                side=str(fill["side"]),
                price=float(fill["price"]),
                amount=int(fill["amount"]),
                filled_at=fill.get("filled_at"),
                client_status=str(fill.get("status", STATUS_FILLED)),
            )
            out.append(item)
            if self.scenario and self.scenario.get("duplicate_reports"):
                out.append(item)  # 场景⑨:同一回报重复推送,调用方按 fill_id 去重
        return out

    # ------------------------------------------------------------ 撮合
    def _realtime_price(self, security: str) -> float | None:
        """生产模式动作时点真实价(quote_map 注入);无注入/无有效价返回 None(不编价)。"""
        quote = self.quote_map.get(str(security)) or {}
        for key in ("current", "close", "open"):
            try:
                value = float(quote.get(key))
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
        return None

    def _valuation_price(self, security: str) -> float:
        """持仓估值价(仅 balance/positions 记账,不构成成交价):真实现价 > 演示收盘 > 成本价。"""
        price = self._realtime_price(security)
        if price is not None:
            return price
        if self.scenario is not None:
            return float(self.scenario["close"])
        position = self.state["positions"].get(str(security)) or {}
        return float(position.get("cost_price") or 0.0)

    def _require_market_data(self, security: str) -> None:
        """生产模式缺真实行情 fail-closed(拒编价):绝不静默回退演示场景样例价。"""
        if self.scenario is None and self._realtime_price(security) is None:
            raise BrokerError(
                "market_data_missing",
                f"{security} 无动作时点真实行情(生产模式禁用演示假价,拒编价)",
                retryable=False,
                raw={"security": str(security)},
            )

    def _validate_order(self, security: str, amount: int, price: float | None = None) -> None:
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

    def _buy_reject_reason(self, side: str) -> str | None:
        """返回券商业务拒绝码(=OrderResult.reject_reason),None 表示可继续。

        仅演示模式场景脚本可构造涨停拒单;生产模式(scenario=None)不伪造业务拒绝,
        真实不可成交如实落到 submitted/未成交,由执行器 tail 兜底处置。
        """
        if side == "buy" and self.scenario and self.scenario.get("buy_rejected") == "limit_up":
            return "limit_up_reject"
        return None

    def _reject(
        self,
        *,
        security: str,
        side: str,
        price: float | None,
        amount: int,
        client_order_id: str | None,
        code: str,
        message: str,
    ) -> OrderResult:
        """券商业务拒绝:落一条 status=rejected 的委托并返回 OrderResult(不抛错)。"""
        return self._record(
            security=security,
            side=side,
            price=price,
            amount=amount,
            status=STATUS_REJECTED,
            filled_amount=0,
            filled_price=None,
            client_order_id=client_order_id,
            message=message,
            reject_reason=code,
        )

    def _cap_fill(self, amount: int) -> tuple[int, str]:
        # fill_cap_shares 是演示场景专属(部分成交演练);生产模式无 cap,足额成交。
        if self.scenario is None:
            return int(amount), STATUS_FILLED
        cap = self.scenario.get("fill_cap_shares")
        if cap is not None and int(amount) > int(cap):
            return int(cap), STATUS_PARTIAL
        return int(amount), STATUS_FILLED

    def _has_cash(self, required: float) -> bool:
        return required <= float(self.state.get("cash", 0.0)) + 1e-9

    def _apply_buy_fill(self, security: str, fill_price: float, fill_amount: int) -> None:
        cost = fill_price * fill_amount
        self.state["cash"] = round(float(self.state["cash"]) - cost, 4)
        position = self.state["positions"].get(security) or {
            "security": security,
            "name": None,
            "amount": 0,
            "available_amount": 0,
            "cost_price": 0.0,
        }
        old_amount = int(position.get("amount", 0))
        new_amount = old_amount + fill_amount
        old_cost = float(position.get("cost_price") or 0.0) * old_amount
        position["amount"] = new_amount
        position["available_amount"] = int(position.get("available_amount", old_amount)) + fill_amount
        position["cost_price"] = round((old_cost + cost) / new_amount, 4) if new_amount else 0.0
        self.state["positions"][security] = position

    def _apply_sell_fill(self, security: str, fill_price: float, fill_amount: int) -> None:
        position = self.state["positions"].get(security)
        if not position:
            raise BrokerError(
                "position_insufficient",
                f"无 {security} 持仓",
                retryable=False,
                raw={"security": security},
            )
        available = int(position.get("available_amount", position.get("amount", 0)))
        if fill_amount > available:
            raise BrokerError(
                "position_insufficient",
                f"{security} 可用 {available} < 卖出 {fill_amount}",
                retryable=False,
                raw={"security": security, "available": available, "amount": fill_amount},
            )
        position["amount"] = int(position.get("amount", 0)) - fill_amount
        position["available_amount"] = available - fill_amount
        if position["amount"] <= 0:
            self.state["positions"].pop(security, None)
        self.state["cash"] = round(float(self.state["cash"]) + fill_price * fill_amount, 4)

    def _record(
        self,
        *,
        security: str,
        side: str,
        price: float | None,
        amount: int,
        status: str,
        filled_amount: int,
        filled_price: float | None,
        client_order_id: str | None,
        message: str = "",
        reject_reason: str | None = None,
    ) -> OrderResult:
        entrust_no = self._next_id("MB")
        now = _now()
        order = {
            "date": self.date,
            "entrust_no": entrust_no,
            "broker_order_id": entrust_no,
            "security": security,
            "side": side,
            "price": None if price is None else _round_price(price),
            "amount": int(amount),
            "filled_amount": int(filled_amount),
            "filled_price": None if filled_price is None else _round_price(filled_price),
            "status": status,
            "client_order_id": client_order_id,
            "reject_reason": reject_reason,
            "message": message,
            "created_at": now,
            "updated_at": now,
        }
        self.state["orders"].append(order)
        if filled_amount > 0 and filled_price is not None:
            fill_id = self._next_id("MF")
            self.state["fills"].append(
                {
                    "date": self.date,
                    "fill_id": fill_id,
                    "entrust_no": entrust_no,
                    "security": security,
                    "side": side,
                    "price": _round_price(filled_price),
                    "amount": int(filled_amount),
                    "filled_at": now,
                    "status": STATUS_FILLED if status == STATUS_PARTIAL else status,
                }
            )
        self._save()
        return self._order_result(order)

    def _order_result(self, order: dict[str, Any]) -> OrderResult:
        return OrderResult(
            security=str(order["security"]),
            side=str(order["side"]),
            status=str(order["status"]),
            amount=int(order["amount"]),
            price=order.get("price"),
            filled_amount=int(order.get("filled_amount", 0)),
            filled_price=order.get("filled_price"),
            broker_account=self.account_id,
            broker_order_id=str(order.get("broker_order_id") or order["entrust_no"]),
            entrust_no=str(order["entrust_no"]),
            client_status=str(order.get("status", "")),
            client_order_id=order.get("client_order_id"),
            reject_reason=order.get("reject_reason"),
            message=str(order.get("message") or ""),
        )

    def _find_idempotent(self, client_order_id: str | None) -> dict[str, Any] | None:
        if not client_order_id:
            return None
        for order in self._today_orders():
            if order.get("client_order_id") == client_order_id:
                return order
        return None

    def _limit_fill_price(self, side: str, price: float,
                          security: str | None = None) -> tuple[float | None, str]:
        # 生产模式(scenario=None):按动作时点真实价撮合(L65 quote_at_action 同精神)——
        # 买:真实价 <= 限价 → 按真实价成交,否则 submitted(等 confirm/tail);
        # 卖:真实价 >= 限价 → 按真实价成交,否则 submitted。缺真实价 fail-closed 拒编价。
        if self.scenario is None:
            if security is not None:
                self._require_market_data(security)
                real = self._realtime_price(security)
                if side == "buy":
                    if real <= price + 1e-9:
                        return real, STATUS_FILLED
                    return None, STATUS_SUBMITTED
                if real >= price - 1e-9:
                    return real, STATUS_FILLED
                return None, STATUS_SUBMITTED
            raise BrokerError(
                "market_data_missing",
                "生产模式限价撮合需要 security 以查真实行情(拒编价)",
                retryable=False,
            )
        if self.scenario.get("fill_disabled"):
            return None, STATUS_SUBMITTED
        open_price = float(self.scenario["open"])
        low_price = float(self.scenario["low"])
        high_price = float(self.scenario["high"])
        if side == "buy":
            if open_price <= price + 1e-9:
                return open_price, STATUS_FILLED
            if low_price <= price + 1e-9:
                return price, STATUS_FILLED
            return None, STATUS_SUBMITTED
        if high_price >= price - 1e-9:
            return price, STATUS_FILLED
        return None, STATUS_SUBMITTED

    @io_log.log_broker_call()
    def buy(
        self,
        security: str,
        price: float,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        self._validate_order(security, amount, price)
        existing = self._find_idempotent(client_order_id)
        if existing:
            return self._order_result(existing)
        reject_code = self._buy_reject_reason("buy")
        if reject_code:
            return self._reject(
                security=security,
                side="buy",
                price=float(price),
                amount=int(amount),
                client_order_id=client_order_id,
                code=reject_code,
                message="涨停无法买入",
            )
        required = float(price) * int(amount)
        if not self._has_cash(required):
            cash = float(self.state.get("cash", 0.0))
            return self._reject(
                security=security,
                side="buy",
                price=float(price),
                amount=int(amount),
                client_order_id=client_order_id,
                code="insufficient_funds",
                message=f"可用资金不足: 需要 {required:.2f}, 可用 {cash:.2f}",
            )
        fill_price, status = self._limit_fill_price("buy", float(price), security=security)
        filled_amount = 0
        if fill_price is not None:
            filled_amount, status = self._cap_fill(int(amount))
            self._apply_buy_fill(security, fill_price, filled_amount)
        return self._record(
            security=security,
            side="buy",
            price=float(price),
            amount=int(amount),
            status=status,
            filled_amount=filled_amount,
            filled_price=fill_price,
            client_order_id=client_order_id,
        )

    @io_log.log_broker_call()
    def sell(
        self,
        security: str,
        price: float,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        self._validate_order(security, amount, price)
        existing = self._find_idempotent(client_order_id)
        if existing:
            return self._order_result(existing)
        position = self.state["positions"].get(security)
        if not position or int(position.get("available_amount", 0)) < int(amount):
            available = int((position or {}).get("available_amount", 0))
            return self._reject(
                security=security,
                side="sell",
                price=float(price),
                amount=int(amount),
                client_order_id=client_order_id,
                code="position_insufficient",
                message=f"{security} 可用持仓 {available} < 卖出 {int(amount)}",
            )
        fill_price, status = self._limit_fill_price("sell", float(price), security=security)
        filled_amount = 0
        if fill_price is not None:
            filled_amount, status = self._cap_fill(int(amount))
            self._apply_sell_fill(security, fill_price, filled_amount)
        return self._record(
            security=security,
            side="sell",
            price=float(price),
            amount=int(amount),
            status=status,
            filled_amount=filled_amount,
            filled_price=fill_price,
            client_order_id=client_order_id,
        )

    def _market(
        self,
        side: str,
        security: str,
        amount: int,
        client_order_id: str | None,
    ) -> OrderResult:
        self._validate_order(security, amount)
        existing = self._find_idempotent(client_order_id)
        if existing:
            return self._order_result(existing)
        if self.scenario is None:
            # 生产模式:市价单按动作时点真实价成交(调用方 quote_map 注入;缺价 fail-closed),
            # 资金/持仓业务校验与演示模式同一套(不足仍按业务拒绝落单,不抛错)。
            self._require_market_data(security)
            tail_price = float(self._realtime_price(security))
            if side == "buy":
                required = tail_price * int(amount)
                if not self._has_cash(required):
                    cash = float(self.state.get("cash", 0.0))
                    return self._reject(
                        security=security, side="buy", price=tail_price,
                        amount=int(amount), client_order_id=client_order_id,
                        code="insufficient_funds",
                        message=f"可用资金不足: 需要 {required:.2f}, 可用 {cash:.2f}",
                    )
                self._apply_buy_fill(security, tail_price, int(amount))
            else:
                position = self.state["positions"].get(security)
                if not position or int(position.get("available_amount", 0)) < int(amount):
                    available = int((position or {}).get("available_amount", 0))
                    return self._reject(
                        security=security, side="sell", price=tail_price,
                        amount=int(amount), client_order_id=client_order_id,
                        code="position_insufficient",
                        message=f"{security} 可用持仓 {available} < 卖出 {int(amount)}",
                    )
                self._apply_sell_fill(security, tail_price, int(amount))
            return self._record(
                security=security, side=side, price=tail_price, amount=int(amount),
                status=STATUS_FILLED, filled_amount=int(amount), filled_price=tail_price,
                client_order_id=client_order_id, message="market order @realtime_price",
            )
        if self.scenario.get("fill_disabled"):
            # 场景「挂单未成交」: 委托受理但当日无成交(高开未回落/流动性不足语义)。
            price_ref = self.price_overrides.get(str(security)) \
                or float(self.scenario.get("tail_price") or self.scenario["close"])
            return self._record(
                security=security, side=side, price=price_ref, amount=int(amount),
                status=STATUS_SUBMITTED, filled_amount=0, filled_price=None,
                client_order_id=client_order_id, message="market order 未成交(fill_disabled)",
            )
        tail_price = float(self.price_overrides.get(str(security))
                          or self.scenario.get("tail_price") or self.scenario["close"])
        if side == "buy":
            reject_code = self._buy_reject_reason("buy")
            if reject_code:
                return self._reject(
                    security=security,
                    side="buy",
                    price=tail_price,
                    amount=int(amount),
                    client_order_id=client_order_id,
                    code=reject_code,
                    message="涨停无法买入",
                )
            required = tail_price * int(amount)
            if not self._has_cash(required):
                cash = float(self.state.get("cash", 0.0))
                return self._reject(
                    security=security,
                    side="buy",
                    price=tail_price,
                    amount=int(amount),
                    client_order_id=client_order_id,
                    code="insufficient_funds",
                    message=f"可用资金不足: 需要 {required:.2f}, 可用 {cash:.2f}",
                )
            filled_amount, status = self._cap_fill(int(amount))
            self._apply_buy_fill(security, tail_price, filled_amount)
        else:
            position = self.state["positions"].get(security)
            if not position or int(position.get("available_amount", 0)) < int(amount):
                available = int((position or {}).get("available_amount", 0))
                return self._reject(
                    security=security,
                    side="sell",
                    price=tail_price,
                    amount=int(amount),
                    client_order_id=client_order_id,
                    code="position_insufficient",
                    message=f"{security} 可用持仓 {available} < 卖出 {int(amount)}",
                )
            filled_amount, status = self._cap_fill(int(amount))
            self._apply_sell_fill(security, tail_price, filled_amount)
        return self._record(
            security=security,
            side=side,
            price=tail_price,
            amount=int(amount),
            status=status,
            filled_amount=filled_amount,
            filled_price=tail_price,
            client_order_id=client_order_id,
            message="market order @tail_price",
        )

    @io_log.log_broker_call()
    def market_buy(
        self,
        security: str,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        return self._market("buy", security, amount, client_order_id)

    @io_log.log_broker_call()
    def market_sell(
        self,
        security: str,
        amount: int,
        *,
        client_order_id: str | None = None,
    ) -> OrderResult:
        return self._market("sell", security, amount, client_order_id)

    @io_log.log_broker_call()
    def cancel_entrust(self, entrust_no: str) -> OrderResult:
        if not (entrust_no or "").strip():
            raise BrokerError("invalid_request", "cancel_entrust 需要 entrust_no")
        for order in self._today_orders():
            if order["entrust_no"] != entrust_no:
                continue
            status = str(order.get("status", ""))
            if status in (STATUS_FILLED, STATUS_CANCELLED, STATUS_REJECTED):
                # 券商拒绝撤单 = 业务拒绝,用 rejected 承载(与 EasyTraderClient 一致)。
                return OrderResult(
                    security=str(order.get("security") or ""),
                    side="cancel",
                    status=STATUS_REJECTED,
                    amount=int(order.get("amount", 0)),
                    price=order.get("price"),
                    broker_account=self.account_id,
                    broker_order_id=str(order.get("broker_order_id") or entrust_no),
                    entrust_no=entrust_no,
                    reject_reason="cancel_rejected",
                    message=f"委托 {entrust_no} 状态 {status},不可撤",
                )
            order["status"] = STATUS_CANCELLED
            order["updated_at"] = _now()
            self._save()
            return self._order_result(order)
        return OrderResult(
            security="",
            side="cancel",
            status=STATUS_REJECTED,
            amount=0,
            broker_account=self.account_id,
            entrust_no=entrust_no,
            reject_reason="entrust_not_found",
            message=f"未找到委托 {entrust_no}",
        )

    @io_log.log_broker_call()
    def cancel_all(self) -> int:
        cancelled = 0
        for order in self._today_orders():
            if str(order.get("status")) in (STATUS_SUBMITTED, STATUS_PARTIAL):
                order["status"] = STATUS_CANCELLED
                order["updated_at"] = _now()
                cancelled += 1
        if cancelled:
            self._save()
        return cancelled


# ---------------------------------------------------------------- CLI
def _demo_amount(price: float, budget: float = 10_000.0) -> int:
    return int(budget / float(price) / 100) * 100


def _dump(payload: Any) -> None:
    if hasattr(payload, "__dataclass_fields__"):
        payload = asdict(payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MockBroker 确定性撮合客户端")
    parser.add_argument("--scenario", default="low_open", help="场景名(见 scenarios.json)")
    parser.add_argument("--date", default=None, help="交易日 YYYYMMDD;缺省取场景内日期")
    parser.add_argument("--state", default=None, help="状态文件路径;缺省 data/mock_broker_state.json")
    parser.add_argument("--scenario-file", default=None, help="自定义场景 JSON")
    parser.add_argument("--initial-cash", type=float, default=DEFAULT_INITIAL_CASH)
    parser.add_argument("--reset", action="store_true", help="清空状态,资金回到初始值")
    parser.add_argument(
        "--action",
        default="demo",
        choices=("demo", "buy", "sell", "market_buy", "market_sell", "cancel", "cancel_all", "status"),
    )
    parser.add_argument("--security", default="159023")
    parser.add_argument("--amount", type=int, default=None, help="份额;demo/buy 缺省按 1 万预算整手")
    parser.add_argument("--price", type=float, default=None, help="限价;缺省用场景昨收")
    parser.add_argument("--entrust-no", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        broker = MockBroker(
            scenario=args.scenario,
            date=args.date,
            state_path=args.state,
            scenario_path=args.scenario_file,
            initial_cash=args.initial_cash,
            reset=args.reset,
        )
        if args.reset and args.action == "status":
            _dump(broker.balance())
            return 0

        price = args.price if args.price is not None else float(broker.scenario["prev_close"])
        amount = args.amount if args.amount is not None else _demo_amount(price)

        if args.action == "status":
            _dump(
                {
                    "prepare": broker.prepare(),
                    "health": broker.health(),
                    "balance": asdict(broker.balance()),
                    "positions": [asdict(item) for item in broker.positions()],
                    "today_entrusts": [asdict(item) for item in broker.today_entrusts()],
                    "today_trades": [asdict(item) for item in broker.today_trades()],
                }
            )
        elif args.action in ("demo", "buy"):
            _dump(broker.buy(args.security, price, amount))
        elif args.action == "sell":
            _dump(broker.sell(args.security, price, amount))
        elif args.action == "market_buy":
            _dump(broker.market_buy(args.security, amount))
        elif args.action == "market_sell":
            _dump(broker.market_sell(args.security, amount))
        elif args.action == "cancel":
            if not args.entrust_no:
                raise BrokerError("invalid_request", "--action cancel 需要 --entrust-no")
            _dump(broker.cancel_entrust(args.entrust_no))
        elif args.action == "cancel_all":
            print(json.dumps({"cancelled": broker.cancel_all()}, ensure_ascii=False))
        return 0
    except BrokerError as exc:
        print(f"[mock-broker] {exc}", file=sys.stderr)
        if exc.raw:
            print(json.dumps(exc.raw, ensure_ascii=False, indent=2, default=str), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())