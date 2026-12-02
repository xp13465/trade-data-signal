# -*- coding: utf-8 -*-
"""G5/G6/G7 券商适配层契约测试(2026-12-03,模拟交易批 2)。

覆盖:
- G5 同一套契约断言对 MockBroker 与 EasyTraderClient(本地 127.0.0.1 stub)全绿;
- G6 10 场景矩阵 + 状态持久化/reset + 幂等;
- G7 EXECUTOR=sim|real|dryrun 开关(fail-closed exit 2)。

红线:所有 HTTP 走 127.0.0.1 临时端口 stub,不发任何外网请求。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from broker.base import (
    REAL_REQUIRED_ENV,
    STATUS_CANCELLED,
    STATUS_FILLED,
    STATUS_PARTIAL,
    STATUS_SUBMITTED,
    Balance,
    BrokerError,
    Entrust,
    Fill,
    OrderResult,
    Position,
    build_broker,
    dedupe_fills,
    load_executor_settings,
    normalize_status,
    resolve_executor,
)
from broker.easytrader_client import EasyTraderClient
from broker.mock_client import MockBroker

ROOT = Path(__file__).resolve().parents[2]
STUB_TOKEN = "stub-token"


# ---------------------------------------------------------------- 本地 HTTP stub
class StubState:
    def __init__(self) -> None:
        self.orders: list[dict] = []
        self.fills: list[dict] = []
        self.seq = 0
        self.fail_plan: dict[str, list[int]] = {}
        self.calls: list[str] = []
        self.headers: list[tuple[str, dict]] = []
        self.lock = threading.Lock()

    def next_entrust(self) -> str:
        self.seq += 1
        return f"E{self.seq:06d}"


class StubHandler(BaseHTTPRequestHandler):
    server_version = "easytrader-stub/1.0"

    def log_message(self, *_args) -> None:  # 静默
        return

    def _send(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method: str) -> None:
        state: StubState = self.server.stub_state  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        with state.lock:
            state.calls.append(path)
            state.headers.append((path, {key.lower(): value for key, value in self.headers.items()}))
            planned = state.fail_plan.get(path) or []
            forced_status = planned.pop(0) if planned else None
        if forced_status is not None:
            self._send(forced_status, {"ok": False, "error": "planned failure"})
            return
        if path != "/health" and self.headers.get("X-Token") != STUB_TOKEN:
            self._send(401, {"ok": False, "error": "bad token"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        with state.lock:
            if path == "/health":
                self._send(200, {"ok": True, "service": "easytrader-stub"})
            elif path == "/prepare":
                self._send(200, {"ok": True, "account_id": "STUB-001"})
            elif path == "/balance":
                self._send(
                    200,
                    {
                        "account_id": "STUB-001",
                        "total_assets": 100000.0,
                        "available_cash": 100000.0,
                        "frozen_cash": 0.0,
                        "market_value": 0.0,
                    },
                )
            elif path == "/position":
                self._send(200, {"data": []})
            elif path == "/today_entrusts":
                self._send(200, {"data": state.orders})
            elif path == "/today_trades":
                self._send(200, {"data": state.fills})
            elif path in ("/buy", "/sell", "/market_buy", "/market_sell"):
                entrust_no = state.next_entrust()
                order = {
                    "entrust_no": entrust_no,
                    "security": payload.get("security"),
                    "side": "buy" if "buy" in path else "sell",
                    "price": payload.get("price"),
                    "amount": payload.get("amount"),
                    "filled_amount": 0,
                    "status": "已报",
                    "委托时间": "2026-09-07 09:15:00",
                }
                state.orders.append(order)
                self._send(200, {"ok": True, **order})
            elif path == "/cancel_entrust":
                self._send(200, {"ok": True, "entrust_no": payload.get("entrust_no")})
            elif path == "/cancel_all_entrusts":
                self._send(200, {"ok": True, "cancelled": 1})
            else:
                self._send(404, {"ok": False, "error": f"unknown path {path}"})

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")


class StubServer:
    def __init__(self) -> None:
        self.state = StubState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.httpd.stub_state = self.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def stub():
    server = StubServer()
    try:
        yield server
    finally:
        server.close()


def make_mock(tmp_path: Path, scenario: str, date: str = "20260907") -> MockBroker:
    return MockBroker(
        scenario=scenario,
        date=date,
        state_path=tmp_path / f"state_{scenario}.json",
    )


# ---------------------------------------------------------------- G5 契约
@pytest.fixture(params=["mock", "easytrader"])
def broker_impl(request, tmp_path, stub):
    if request.param == "mock":
        yield make_mock(tmp_path, "high_open_no_pullback")
        return
    client = EasyTraderClient(
        stub.url,
        STUB_TOKEN,
        account_id="STUB-001",
        min_interval=0.0,
        sleep=lambda _seconds: None,
    )
    yield client


def test_contract_health_and_prepare(broker_impl):
    health = broker_impl.health()
    assert isinstance(health, dict) and health.get("ok") is True
    prepared = broker_impl.prepare()
    assert isinstance(prepared, dict) and prepared.get("ok") is True


def test_contract_balance_and_positions(broker_impl):
    balance = broker_impl.balance()
    assert isinstance(balance, Balance)
    assert balance.available_cash == pytest.approx(100000.0)
    positions = broker_impl.positions()
    assert isinstance(positions, list)
    assert all(isinstance(item, Position) for item in positions)


def test_contract_order_lifecycle(broker_impl):
    result = broker_impl.buy("159023", 1.10, 100)
    assert isinstance(result, OrderResult)
    assert result.status == STATUS_SUBMITTED
    assert result.broker_order_id
    assert result.entrust_no
    assert result.amount == 100

    entrusts = broker_impl.today_entrusts()
    assert all(isinstance(item, Entrust) for item in entrusts)
    assert len(entrusts) == 1
    assert entrusts[0].entrust_no == result.entrust_no

    trades = broker_impl.today_trades()
    assert isinstance(trades, list)
    assert all(isinstance(item, Fill) for item in trades)

    cancelled = broker_impl.cancel_entrust(result.entrust_no)
    assert isinstance(cancelled, OrderResult)
    assert cancelled.status == STATUS_CANCELLED

    counted = broker_impl.cancel_all()
    assert isinstance(counted, int)

    market = broker_impl.market_buy("159023", 100)
    assert isinstance(market, OrderResult)
    assert market.status in {STATUS_SUBMITTED, STATUS_FILLED, STATUS_PARTIAL}
    assert market.amount == 100

    sell = broker_impl.sell("159023", 1.20, 100)
    assert isinstance(sell, OrderResult)
    assert sell.side == "sell"

    market_sell = broker_impl.market_sell("159023", 100)
    assert isinstance(market_sell, OrderResult)
    assert market_sell.side == "sell"


# ---------------------------------------------------------------- G6 十场景
def test_scenario_01_low_open_fills_at_open(tmp_path):
    broker = make_mock(tmp_path, "low_open")
    result = broker.buy("159023", 1.1260, 8800)
    assert result.status == STATUS_FILLED
    assert result.filled_price == pytest.approx(1.1250)
    assert result.filled_amount == 8800
    trades = broker.today_trades()
    assert len(trades) == 1
    assert trades[0].price == pytest.approx(1.1250)
    assert trades[0].entrust_no == result.entrust_no


def test_scenario_02_high_open_pullback_fills_at_limit(tmp_path):
    broker = make_mock(tmp_path, "high_open_pullback")
    result = broker.buy("159023", 1.1230, 8900)
    assert result.status == STATUS_FILLED
    assert result.filled_price == pytest.approx(1.1230)
    assert result.filled_amount == 8900


def test_scenario_03_high_open_no_pullback_tailback(tmp_path):
    broker = make_mock(tmp_path, "high_open_no_pullback")
    result = broker.buy("159023", 1.1230, 8900)
    assert result.status == STATUS_SUBMITTED
    assert result.filled_amount == 0
    assert broker.today_trades() == []

    tail = broker.market_buy("159023", 8900)
    assert tail.status == STATUS_FILLED
    assert tail.filled_price == pytest.approx(1.1260)
    fills = broker.today_trades()
    assert fills[-1].price == pytest.approx(1.1260)


def test_scenario_04_limit_up_rejected(tmp_path):
    broker = make_mock(tmp_path, "limit_up_reject")
    with pytest.raises(BrokerError) as exc_info:
        broker.buy("159023", 1.2353, 8900)
    assert exc_info.value.code == "limit_up_reject"
    assert exc_info.value.retryable is False
    assert broker.today_entrusts() == []


def test_scenario_05_partial_fill(tmp_path):
    broker = make_mock(tmp_path, "partial_fill")
    result = broker.buy("159023", 1.1230, 8900)
    assert result.status == STATUS_PARTIAL
    assert result.filled_amount == 3000
    assert result.filled_price == pytest.approx(1.1230)
    assert len(broker.today_trades()) == 1


def test_scenario_06_insufficient_funds(tmp_path):
    broker = make_mock(tmp_path, "insufficient_funds")
    with pytest.raises(BrokerError) as exc_info:
        broker.buy("159023", 1.1230, 200000)
    assert exc_info.value.code == "insufficient_funds"
    assert exc_info.value.retryable is False
    assert broker.today_entrusts() == []


def test_scenario_07_http_5xx_retry(stub):
    stub.state.fail_plan["/buy"] = [500, 500]
    client = EasyTraderClient(
        stub.url,
        STUB_TOKEN,
        min_interval=0.0,
        sleep=lambda _seconds: None,
        max_attempts=3,
    )
    result = client.buy("159023", 1.123, 8900)
    assert result.status == STATUS_SUBMITTED
    assert stub.state.calls.count("/buy") == 3


def test_scenario_07b_4xx_not_retried(stub):
    stub.state.fail_plan["/buy"] = [400]
    client = EasyTraderClient(
        stub.url,
        STUB_TOKEN,
        min_interval=0.0,
        sleep=lambda _seconds: None,
        max_attempts=3,
    )
    with pytest.raises(BrokerError) as exc_info:
        client.buy("159023", 1.123, 8900)
    assert exc_info.value.code == "http_error"
    assert exc_info.value.retryable is False
    assert stub.state.calls.count("/buy") == 1


def test_easytrader_idempotency_header_passed(stub):
    client = EasyTraderClient(
        stub.url,
        STUB_TOKEN,
        min_interval=0.0,
        sleep=lambda _seconds: None,
    )
    result = client.buy("159023", 1.123, 8900, client_order_id="20260907-159023-1")
    assert result.client_order_id == "20260907-159023-1"
    buy_headers = [headers for path, headers in stub.state.headers if path == "/buy"]
    assert buy_headers and buy_headers[0]["x-client-order-id"] == "20260907-159023-1"


def test_scenario_08_cancel_success_then_failure(tmp_path):
    broker = make_mock(tmp_path, "cancel_success_failure")
    result = broker.buy("159023", 1.1230, 8900)
    assert result.status == STATUS_SUBMITTED

    cancelled = broker.cancel_entrust(result.entrust_no)
    assert cancelled.status == STATUS_CANCELLED

    with pytest.raises(BrokerError) as exc_info:
        broker.cancel_entrust(result.entrust_no)
    assert exc_info.value.code == "cancel_rejected"

    with pytest.raises(BrokerError) as missing:
        broker.cancel_entrust("MB_NOT_EXIST")
    assert missing.value.code == "entrust_not_found"


def test_scenario_09_duplicate_reports_deduped(tmp_path):
    broker = make_mock(tmp_path, "duplicate_reports")
    broker.buy("159023", 1.1260, 8800)
    raw = broker.today_trades()
    assert len(raw) == 2
    assert raw[0].fill_id == raw[1].fill_id
    deduped = dedupe_fills(raw)
    assert len(deduped) == 1


def test_scenario_10_out_of_order_reports(tmp_path):
    broker = make_mock(tmp_path, "out_of_order_reports")
    result = broker.buy("159023", 1.1260, 8800)
    assert result.status == STATUS_FILLED

    entrusts = broker.today_entrusts()
    trades = broker.today_trades()
    assert len(entrusts) == 1 and len(trades) == 1
    # 成交回报先到:委托状态仍显示 submitted,靠 entrust_no 关联对账。
    assert entrusts[0].status == STATUS_SUBMITTED
    assert trades[0].entrust_no == entrusts[0].entrust_no == result.entrust_no


# ---------------------------------------------------------------- 幂等/持久化/reset
def test_idempotent_client_order_id(tmp_path):
    broker = make_mock(tmp_path, "low_open")
    first = broker.buy("159023", 1.1260, 8800, client_order_id="20260907-159023-1")
    second = broker.buy("159023", 1.1260, 8800, client_order_id="20260907-159023-1")
    assert first.broker_order_id == second.broker_order_id
    assert len(broker.today_entrusts()) == 1
    assert len(broker.today_trades()) == 1


def test_state_persisted_and_reset(tmp_path):
    state_path = tmp_path / "persist.json"
    broker = MockBroker(scenario="low_open", date="20260907", state_path=state_path)
    broker.buy("159023", 1.1260, 8800)
    assert broker.balance().available_cash < 100000.0
    assert state_path.exists()

    reloaded = MockBroker(scenario="low_open", date="20260907", state_path=state_path)
    assert reloaded.balance().available_cash == pytest.approx(broker.balance().available_cash)
    assert len(reloaded.today_trades()) == 1

    balance = reloaded.reset()
    assert balance.available_cash == pytest.approx(100000.0)
    assert reloaded.today_entrusts() == []
    assert reloaded.today_trades() == []
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["cash"] == pytest.approx(100000.0)


# ---------------------------------------------------------------- G7 开关
def test_executor_default_sim():
    assert resolve_executor({}) == "sim"
    assert resolve_executor({"EXECUTOR": "dryrun"}) == "dryrun"


def test_executor_invalid_value():
    with pytest.raises(BrokerError) as exc_info:
        resolve_executor({"EXECUTOR": "live"})
    assert exc_info.value.code == "invalid_executor"


def test_executor_real_missing_config_lists_all():
    with pytest.raises(BrokerError) as exc_info:
        load_executor_settings({"EXECUTOR": "real"})
    assert exc_info.value.code == "config_missing"
    assert exc_info.value.raw["missing"] == list(REAL_REQUIRED_ENV)


def test_executor_real_with_config():
    env = {
        "EXECUTOR": "real",
        "EXECUTOR_BROKER_URL": "http://127.0.0.1:1430",
        "EXECUTOR_BROKER_TOKEN": "token",
        "EXECUTOR_BROKER_ACCOUNT": "acct-1",
    }
    settings = load_executor_settings(env)
    assert settings.executor == "real"
    assert settings.broker_account == "acct-1"


def test_build_broker_sim_returns_mock(tmp_path):
    broker = build_broker(
        {"EXECUTOR": "sim"},
        scenario="low_open",
        date="20260907",
        state_path=tmp_path / "build.json",
    )
    assert isinstance(broker, MockBroker)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("已成", STATUS_FILLED),
        ("部分成交", STATUS_PARTIAL),
        ("已撤", STATUS_CANCELLED),
        ("废单", "rejected"),
        ("奇怪状态", "unknown"),
        (None, "unknown"),
    ],
)
def test_normalize_status(raw, expected):
    assert normalize_status(raw) == expected


def test_invalid_order_inputs_rejected_before_state_change(tmp_path):
    broker = make_mock(tmp_path, "low_open")
    cases = [
        ("", 1.1260, 100),
        ("159023", 0, 100),
        ("159023", 1.1260, 0),
        ("159023", 1.1260, -100),
    ]
    for security, price, amount in cases:
        with pytest.raises(BrokerError) as exc_info:
            broker.buy(security, price, amount)
        assert exc_info.value.code == "invalid_request"
    assert broker.today_entrusts() == []
    assert broker.today_trades() == []


def test_unknown_scenario_lists_available(tmp_path):
    with pytest.raises(BrokerError) as exc_info:
        MockBroker(scenario="no_such", date="20260907", state_path=tmp_path / "x.json")
    assert exc_info.value.code == "unknown_scenario"
    assert "low_open" in exc_info.value.raw["available"]


def test_scenario_mismatch_requires_reset(tmp_path):
    path = tmp_path / "state.json"
    MockBroker(scenario="low_open", date="20260907", state_path=path).buy("159023", 1.1260, 8800)
    with pytest.raises(BrokerError) as exc_info:
        MockBroker(scenario="high_open_pullback", date="20260907", state_path=path)
    assert exc_info.value.code == "scenario_mismatch"
    broker = MockBroker(
        scenario="high_open_pullback",
        date="20260907",
        state_path=path,
        reset=True,
    )
    assert broker.balance().available_cash == pytest.approx(100000.0)


def test_corrupt_state_file_is_loud(tmp_path):
    path = tmp_path / "corrupt.json"
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(BrokerError) as exc_info:
        MockBroker(scenario="low_open", date="20260907", state_path=path)
    assert exc_info.value.code == "bad_state"


def test_executor_value_case_and_space_tolerated():
    assert resolve_executor({"EXECUTOR": " SIM "}) == "sim"
    with pytest.raises(BrokerError) as exc_info:
        load_executor_settings({"EXECUTOR": "real", "EXECUTOR_BROKER_URL": "http://x"})
    assert exc_info.value.code == "config_missing"
    assert exc_info.value.raw["missing"] == ["EXECUTOR_BROKER_TOKEN", "EXECUTOR_BROKER_ACCOUNT"]


def test_executor_cli_real_fail_closed_and_sim_ok():
    env = {key: value for key, value in os.environ.items() if key not in REAL_REQUIRED_ENV}
    env["EXECUTOR"] = "real"
    failed = subprocess.run(
        [sys.executable, "-m", "scripts.broker", "--check-executor"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert failed.returncode == 2
    assert "EXECUTOR_BROKER_URL" in failed.stderr
    assert "缺失配置项" in failed.stderr

    env["EXECUTOR"] = "sim"
    ok = subprocess.run(
        [sys.executable, "-m", "scripts.broker", "--check-executor"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ok.returncode == 0
    assert "executor=sim ok" in ok.stdout


def test_mock_cli_demo_low_open(tmp_path):
    state = tmp_path / "cli.json"
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/broker/mock_client.py",
            "--scenario",
            "low_open",
            "--date",
            "20260907",
            "--state",
            str(state),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == STATUS_FILLED
    assert payload["filled_price"] == pytest.approx(1.1250)
    assert payload["filled_amount"] == 8800


def test_throttle_interval_enforced(stub):
    class FakeClock:
        def __init__(self) -> None:
            self.now = 0.0
            self.sleeps: list[float] = []

        def clock(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

    fake = FakeClock()
    client = EasyTraderClient(
        stub.url,
        STUB_TOKEN,
        min_interval=1.0,
        clock=fake.clock,
        sleep=fake.sleep,
    )
    client.health()
    assert fake.sleeps == []
    client.health()
    assert fake.sleeps == [pytest.approx(1.0)]