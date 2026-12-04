# -*- coding: utf-8 -*-
"""批 7:真实客户端对接前自测(check_exec_integration / IO 日志 / 配置)。

覆盖
----
A 配置:token 只存环境变量名;配置文件内联密钥被拒;缺项 fail-closed;from_env 构造。
B 日志:easytrader 与 mock 两条路径都落 JSONL;字段/脱敏/0600/append-only/trace 串联;
       13 个 BrokerClient 方法全部有日志装饰。
C 自测脚本:只读 PASS / 401 / 超时 / allow-order 下单-撤单 / 保护价校验 / 幂等键复用 /
       终态键拒绝 / 无 --symbol 拒绝;全程只连 127.0.0.1 stub,零真实外网。

红线:测试本身不发任何外部请求。
"""
from __future__ import annotations

import json
import os
import socket
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_exec_integration as cei  # noqa: E402
import check_exec_ready as ready  # noqa: E402
from broker import io_log  # noqa: E402
from broker.base import REAL_REQUIRED_ENV, BrokerError, load_executor_settings  # noqa: E402
from broker.easytrader_client import EasyTraderClient  # noqa: E402
from broker.mock_client import MockBroker  # noqa: E402
from broker.real_config import load_real_config, resolve_real_credentials  # noqa: E402

SECRET = "TOKEN-SECRET-DO-NOT-LEAK"
ACCOUNT = "ACC-1234-5678"
SYMBOL = "159023"


# ---------------------------------------------------------------- 本地 HTTP stub
class _Stub:
    def __init__(self) -> None:
        self.token = SECRET
        self.account = ACCOUNT
        self.entrusts: list[dict] = []
        self.trades: list[dict] = []
        self.calls: list[dict] = []
        self.fail: dict[str, tuple[str, float | int]] = {}
        self.fail_body: dict[str, dict] = {}  # 失败状态码的自定义 JSON 响应体
        self.raw_body: dict[str, bytes] = {}  # 200 但响应体非法 JSON(bad_response 用例)
        self.switch_active: str | None = None  # 覆盖 /switch 读回账户(核验不一致用例)
        self.cancel_reject_message: str | None = None
        self.positions: list[dict] | None = None  # None=默认有 159023;[]=空仓
        self._seq = 0

    def next_entrust_no(self) -> str:
        self._seq += 1
        return f"E{self._seq:04d}"

    def buy_calls(self) -> list[dict]:
        return [call for call in self.calls if call["path"] == "/buy"]

    def find(self, entrust_no: str) -> dict | None:
        for row in self.entrusts:
            if row["entrust_no"] == entrust_no:
                return row
        return None


class _Handler(BaseHTTPRequestHandler):
    server_version = "ExecStub/1.0"

    def log_message(self, *args) -> None:  # 安静
        return

    def _send(self, code: int, payload: dict) -> None:
        self._send_raw(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _send_raw(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def _handle(self, method: str) -> None:
        stub: _Stub = self.server.stub  # type: ignore[attr-defined]
        raw_path, _, query = self.path.partition("?")
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except ValueError:
            payload = {"_raw": body.decode("utf-8", "replace")}
        record = {
            "method": method,
            "path": raw_path,
            "query": query,
            "body": payload,
            "client_order_id": self.headers.get("X-Client-Order-Id"),
            "token": self.headers.get("X-Token"),
        }
        stub.calls.append(record)

        if raw_path in stub.raw_body:
            self._send_raw(200, stub.raw_body[raw_path])
            return

        if raw_path in stub.fail:
            kind, value = stub.fail[raw_path]
            if kind == "timeout":
                time.sleep(float(value))
                return
            status = int(value)
            self._send(status, stub.fail_body.get(
                raw_path, {"ok": False, "message": f"stub {status}"}))
            return

        if raw_path != "/health":
            if self.headers.get("X-Token") != stub.token:
                self._send(401, {"ok": False, "message": "unauthorized"})
                return

        if raw_path == "/health":
            self._send(200, {"ok": True, "version": "stub"})
            return
        if raw_path == "/prepare":
            self._send(200, {"ok": True})
            return
        if raw_path == "/switch":
            account = ""
            for part in query.split("&"):
                if part.startswith("account="):
                    account = part.split("=", 1)[1]
            active = stub.switch_active or account or stub.account
            self._send(200, {"ok": True, "active_account": active})
            return
        if raw_path == "/balance":
            self._send(200, {"available_cash": 50000.0, "total_assets": 61000.0,
                             "market_value": 11000.0, "account_id": stub.account})
            return
        if raw_path == "/position":
            rows = stub.positions
            if rows is None:
                rows = [{"security": SYMBOL, "amount": 1000,
                         "available_amount": 1000, "current_price": 1.25,
                         "name": "测试ETF"}]
            self._send(200, {"data": rows})
            return
        if raw_path == "/today_entrusts":
            self._send(200, {"data": stub.entrusts})
            return
        if raw_path == "/today_trades":
            self._send(200, {"data": stub.trades})
            return
        if raw_path == "/buy":
            entrust_no = stub.next_entrust_no()
            row = {
                "entrust_no": entrust_no,
                "security": str(payload.get("security") or ""),
                "side": "buy",
                "price": payload.get("price"),
                "amount": payload.get("amount"),
                "filled_amount": 0,
                "status": "已报",
                "client_order_id": self.headers.get("X-Client-Order-Id"),
            }
            stub.entrusts.append(row)
            self._send(200, {"ok": True, "status": "已报", "entrust_no": entrust_no})
            return
        if raw_path == "/cancel_entrust":
            entrust_no = str(payload.get("entrust_no") or "")
            row = stub.find(entrust_no)
            if row is None or row["status"] not in ("已报", "部成"):
                self._send(200, {"ok": False, "code": "entrust_not_found",
                                 "entrust_no": entrust_no})
                return
            if stub.cancel_reject_message is not None:
                # 模拟服务端把 token 原样回显在业务拒单消息里(F1 回归)。
                self._send(200, {"ok": False, "code": "cancel_rejected",
                                 "entrust_no": entrust_no,
                                 "message": stub.cancel_reject_message})
                return
            row["status"] = "已撤"
            self._send(200, {"ok": True, "entrust_no": entrust_no, "status": "已撤"})
            return
        self._send(404, {"ok": False, "message": f"no route {raw_path}"})


@pytest.fixture
def stub():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.daemon_threads = True
    stub_state = _Stub()
    httpd.stub = stub_state  # type: ignore[attr-defined]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address
    try:
        yield f"http://{host}:{port}", stub_state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _read_log(path: Path) -> list[dict]:
    return list(io_log.iter_entries(path))


def _run_cei(monkeypatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["check_exec_integration.py", *argv])
    return cei.main(argv)


# ---------------------------------------------------------------- A 配置
def _write_config(path: Path, **overrides) -> Path:
    payload = {
        "base_url": "http://127.0.0.1:1430",
        "token_env": "MY_EXEC_TOKEN",
        "account_id": ACCOUNT,
        "filing_no": "F123",
        "strategy_id": "S9",
        "timeout_sec": 7,
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    # 批 7b:配置文件必须 0600(权限过宽 fail-closed),测试造数据同口径。
    os.chmod(path, 0o600)
    return path


def test_config_uses_token_env_only(tmp_path):
    config_path = _write_config(tmp_path / "exec_real_config.json")
    env = {"EXEC_REAL_CONFIG": str(config_path), "MY_EXEC_TOKEN": "tok-abc"}
    cfg = load_real_config(env)
    assert cfg is not None
    assert cfg.base_url == "http://127.0.0.1:1430"
    assert cfg.token_env == "MY_EXEC_TOKEN"
    assert "tok-abc" not in repr(cfg)

    credentials = resolve_real_credentials(env)
    assert credentials.token == "tok-abc"
    assert credentials.account_id == ACCOUNT
    assert credentials.timeout_sec == 7
    assert "tok-abc" not in repr(credentials)


def test_config_rejects_inline_secret(tmp_path):
    config_path = _write_config(tmp_path / "exec_real_config.json", token="raw-secret")
    with pytest.raises(BrokerError) as exc_info:
        load_real_config({"EXEC_REAL_CONFIG": str(config_path)})
    assert exc_info.value.code == "config_invalid"
    assert "token_env" in exc_info.value.message


@pytest.mark.parametrize("bad_key", ["my_token", "api_key", "apiKey", "pwd", "authorization"])
def test_config_rejects_secret_like_key_aliases(tmp_path, bad_key):
    """F4:拒绝键改子串口径(别名也不许把密钥写进文件);token_env 例外已在上面覆盖。"""
    config_path = _write_config(tmp_path / "exec_real_config.json", **{bad_key: "raw-secret"})
    with pytest.raises(BrokerError) as exc_info:
        load_real_config({"EXEC_REAL_CONFIG": str(config_path)})
    assert exc_info.value.code == "config_invalid"
    assert bad_key in str(exc_info.value.raw["forbidden"])


def test_resolve_rejects_incomplete_or_userinfo_base_url(tmp_path):
    """F2:base_url 必须完整 http(s)(含主机),且不许内嵌用户名/密码。"""
    config_path = tmp_path / "none.json"
    for bad in ("127.0.0.1:1430", "http://", "http://user:pass@127.0.0.1:1430"):
        env = {
            "EXEC_REAL_CONFIG": str(config_path),
            "EXECUTOR_BROKER_URL": bad,
            "EXECUTOR_BROKER_TOKEN": "tok",
            "EXECUTOR_BROKER_ACCOUNT": ACCOUNT,
        }
        with pytest.raises(BrokerError) as exc_info:
            resolve_real_credentials(env)
        assert exc_info.value.code == "config_invalid", bad
        # 消息不回显具体值(尤其 userinfo 里的密码)。
        assert "127.0.0.1:1430" not in exc_info.value.message
        assert "user:pass" not in exc_info.value.message


def test_config_timeout_out_of_bounds(tmp_path):
    """F8:timeout 越界必须拒绝,边界值(1/120)允许——补上此前「声称测但无用例」的缺口。"""
    for value in (0.5, 121):
        cfg = _write_config(tmp_path / f"bad-{value}.json", timeout_sec=value)
        with pytest.raises(BrokerError) as exc_info:
            load_real_config({"EXEC_REAL_CONFIG": str(cfg)})
        assert exc_info.value.code == "config_invalid"
    for value in (1.0, 120.0):
        cfg = _write_config(tmp_path / f"ok-{value}.json", timeout_sec=value)
        assert load_real_config({"EXEC_REAL_CONFIG": str(cfg)}).timeout_sec == value


def test_config_invalid_json_is_loud(tmp_path):
    path = tmp_path / "exec_real_config.json"
    path.write_text("{not-json", encoding="utf-8")
    os.chmod(path, 0o600)  # 批 7b:先过权限门槛,才测到坏 JSON 分支
    with pytest.raises(BrokerError) as exc_info:
        load_real_config({"EXEC_REAL_CONFIG": str(path)})
    assert exc_info.value.code == "config_invalid"


def test_config_missing_file_returns_none(tmp_path):
    assert load_real_config({"EXEC_REAL_CONFIG": str(tmp_path / "nope.json")}) is None


def test_real_missing_config_is_fail_closed():
    env = {"EXECUTOR": "real", "EXEC_REAL_CONFIG": "/nonexistent/exec_real_config.json"}
    with pytest.raises(BrokerError) as exc_info:
        load_executor_settings(env)
    assert exc_info.value.code == "config_missing"
    assert exc_info.value.raw["missing"] == list(REAL_REQUIRED_ENV)


def test_real_settings_from_config_file(tmp_path):
    config_path = _write_config(tmp_path / "exec_real_config.json")
    env = {
        "EXECUTOR": "real",
        "EXEC_REAL_CONFIG": str(config_path),
        "MY_EXEC_TOKEN": "tok-abc",
    }
    settings = load_executor_settings(env)
    assert settings.broker_url == "http://127.0.0.1:1430"
    assert settings.broker_token == "tok-abc"
    assert settings.broker_account == ACCOUNT
    assert settings.broker_timeout == 7


def test_real_config_repr_uses_last4_mask(tmp_path):
    """real_config 的 repr/repr 不再只写 `***`,统一为后四位打码且不含全号。"""
    config_path = _write_config(tmp_path / "exec_real_config.json")
    env = {"EXEC_REAL_CONFIG": str(config_path), "MY_EXEC_TOKEN": "tok-abc"}
    cfg = load_real_config(env)
    assert cfg is not None
    assert ACCOUNT not in repr(cfg) and "***5678" in repr(cfg)
    cred = resolve_real_credentials(env)
    assert ACCOUNT not in repr(cred) and "***5678" in repr(cred)


def test_token_env_missing_variable_names_the_variable(tmp_path):
    config_path = _write_config(tmp_path / "exec_real_config.json")
    with pytest.raises(BrokerError) as exc_info:
        resolve_real_credentials({"EXEC_REAL_CONFIG": str(config_path)})
    assert exc_info.value.code == "config_missing"
    assert exc_info.value.raw["missing"] == ["MY_EXEC_TOKEN"]


def test_easytrader_from_env(tmp_path):
    config_path = _write_config(tmp_path / "exec_real_config.json")
    client = EasyTraderClient.from_env({
        "EXEC_REAL_CONFIG": str(config_path), "MY_EXEC_TOKEN": "tok-abc"})
    assert client.base_url == "http://127.0.0.1:1430"
    assert client.token == "tok-abc"
    assert client.account_id == ACCOUNT
    assert client.timeout == 7


def test_readiness_accepts_config_file(tmp_path):
    """批 7 举一反三:readiness 的 client_health/account 也要认配置文件,否则只填地址仍报缺项。"""
    config_path = _write_config(tmp_path / "exec_real_config.json")
    caps_path = tmp_path / "auto_exec.json"
    caps_path.write_text(json.dumps({"daily_amount_cap": 10000, "max_orders_per_day": 1,
                                     "min_balance": 1000}), encoding="utf-8")
    env = {
        "EXEC_REAL_CONFIG": str(config_path),
        "MY_EXEC_TOKEN": "tok-abc",
        "EXEC_AUTO_CONFIG": str(caps_path),
    }
    ok, detail = ready.check_client_health(env)
    assert ok is True, detail
    ok, detail = ready.check_account(env)
    assert ok is True, detail
    assert ACCOUNT[-4:] in detail


# ---------------------------------------------------------------- B 日志
def test_redaction_and_account_mask():
    payload = {
        "token": "plain",
        "X-Token": "header",
        "account": ACCOUNT,
        "nested": {"password": "p", "secret_value": "s", "ok": 1},
    }
    out = io_log.sanitize(payload)
    assert out["token"] == io_log.REDACTED
    assert out["X-Token"] == io_log.REDACTED
    assert out["account"] == "***5678"
    assert out["nested"]["password"] == io_log.REDACTED
    assert out["nested"]["secret_value"] == io_log.REDACTED
    assert out["nested"]["ok"] == 1


def test_mock_client_all_broker_methods_logged():
    methods = [
        "prepare", "switch_account", "health", "balance", "positions",
        "today_entrusts", "today_trades", "buy", "sell", "market_buy",
        "market_sell", "cancel_entrust", "cancel_all",
    ]
    for name in methods:
        fn = getattr(MockBroker, name)
        assert hasattr(fn, "__wrapped__"), f"{name} 未挂 IO 日志装饰器"


def test_mock_io_log_trace_chain(tmp_path):
    logger = io_log.BrokerIOLogger(tmp_path / "logs")
    broker = MockBroker(
        scenario="low_open", date="20260907",
        state_path=tmp_path / "mock.json", io_logger=logger,
    )
    with io_log.broker_trace("tr-unit-test", correlation_id="decision-1"):
        broker.health()
        broker.buy(SYMBOL, 1.126, 100, client_order_id="20260907-159023-1")
    entries = _read_log(tmp_path / "logs" / logger.path_for().name)
    assert {entry["action"] for entry in entries} >= {"health", "buy"}
    assert {entry["trace_id"] for entry in entries} == {"tr-unit-test"}
    buy = next(entry for entry in entries if entry["action"] == "buy")
    assert buy["correlation_id"] == "20260907-159023-1"
    assert buy["request"]["security"] == SYMBOL
    assert buy["result"] == "ok"
    assert buy["latency_ms"] is not None


def test_easytrader_io_log_fields_and_permissions(stub, tmp_path, monkeypatch):
    url, state = stub
    log_dir = tmp_path / "logs"
    client = EasyTraderClient(
        base_url=url, token=SECRET, account_id=ACCOUNT,
        timeout=2, min_interval=0, max_attempts=1,
        io_logger=io_log.BrokerIOLogger(log_dir),
    )
    with io_log.broker_trace("tr-easy"):
        client.prepare()
        client.balance()
        client.buy(SYMBOL, 1.10, 100, client_order_id="KEY-1")

    path = log_dir / io_log.BrokerIOLogger(log_dir).path_for().name
    text = path.read_text(encoding="utf-8")
    assert SECRET not in text
    assert ACCOUNT not in text
    assert "***5678" in text
    entries = _read_log(path)
    actions = [entry["action"] for entry in entries]
    assert actions[:2] == ["prepare", "switch_account"]
    assert "balance" in actions and "buy" in actions
    assert {entry["trace_id"] for entry in entries} == {"tr-easy"}
    buy = next(entry for entry in entries if entry["action"] == "buy")
    assert buy["correlation_id"] == "KEY-1"
    assert buy["response"]["entrust_no"]
    assert "X-Token" not in json.dumps(buy)
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600, oct(mode)

    # append-only:第二次调用继续追加,不清旧行。
    before = len(entries)
    client.health()
    assert len(_read_log(path)) == before + 1


def test_archive_includes_broker_io_month_file(tmp_path):
    """批 7 举一反三:新日志族(月度文件)要纳入 5 年归档,不能成为留存盲区。"""
    import archive_sim_trade_logs as arch

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "sim_trade_run_20261130.jsonl").write_text("{}\n", encoding="utf-8")
    (log_dir / "exec_broker_io_202611.jsonl").write_text("{}\n", encoding="utf-8")
    (log_dir / "exec_broker_io_202612.jsonl").write_text("{}\n", encoding="utf-8")
    names = {path.name for path in arch.collect_month_files(log_dir, "202611")}
    assert names == {"sim_trade_run_20261130.jsonl", "exec_broker_io_202611.jsonl"}


def test_io_log_forces_0600_even_if_file_preexists(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    logger = io_log.BrokerIOLogger(log_dir)
    path = logger.path_for()
    path.write_text("", encoding="utf-8")
    path.chmod(0o644)
    logger.log(action="health", trace_id="t")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_io_log_redacts_literal_secret_in_free_text(tmp_path):
    """即便服务端把 token 原样回显在自由文本里,也不落盘。"""
    logger = io_log.BrokerIOLogger(tmp_path / "logs")
    path = logger.log(action="buy", response={"echo": f"your token is {SECRET}"},
                      secrets=[SECRET])
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert SECRET not in text
    assert io_log.REDACTED in text


def test_redact_text_sensitive_key_patterns():
    """自由文本里的敏感键=值(含 my_token/api_key/pwd/authorization)都要替换。"""
    text = ("token=abc123 my_token=zz9 api_key: k-9-9 pwd=hunter2 "
            "Authorization: Bearer sess-1 你的secret=中文值")
    out = io_log.redact_text(text)
    for leaked in ("abc123", "zz9", "k-9-9", "hunter2", "sess-1", "中文值"):
        assert leaked not in out, (leaked, out)
    assert io_log.REDACTED in out
    # token_env 是「环境变量名」而不是密钥值,不能被误脱敏。
    assert io_log.redact_text("token_env=EXEC_BROKER_TOKEN") == "token_env=EXEC_BROKER_TOKEN"


def test_io_log_disabled_switch(tmp_path, monkeypatch):
    monkeypatch.setenv(io_log.LOG_SWITCH_ENV, "off")
    logger = io_log.BrokerIOLogger(tmp_path / "logs")
    result = logger.log(action="health", trace_id="t")
    assert result is None
    assert not (tmp_path / "logs").exists()


# ---------------------------------------------------------------- C 自测脚本
def _base_args(url: str, log_dir: Path) -> list[str]:
    return [
        "--base-url", url, "--token-env", "STUB_EXEC_TOKEN", "--account", ACCOUNT,
        "--timeout", "2", "--min-interval", "0", "--log-dir", str(log_dir), "--json",
    ]


def test_cei_read_only_pass(stub, tmp_path, monkeypatch, capsys):
    url, _ = stub
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    rc = cei.main(_base_args(url, tmp_path / "logs"))
    out = capsys.readouterr().out
    report = json.loads(out)
    assert rc == 0
    assert report["ok"] is True
    assert report["mode"] == "read_only"
    assert [step["name"] for step in report["steps"]] == [
        "health", "prepare", "account", "balance", "positions",
        "today_entrusts", "today_trades",
    ]
    assert all(step["ok"] for step in report["steps"])
    assert SECRET not in out
    assert ACCOUNT not in out
    assert report["token_env"] == "STUB_EXEC_TOKEN"
    assert report["account"] == "***5678"
    log_path = Path(report["log_file"])
    assert log_path.exists()
    log_text = log_path.read_text(encoding="utf-8")
    assert report["trace_id"] in log_text
    assert ACCOUNT not in log_text
    assert "***5678" in log_text


def test_cei_wrong_token_exit2(stub, tmp_path, monkeypatch, capsys):
    url, _ = stub
    monkeypatch.setenv("STUB_EXEC_TOKEN", "wrong-token")
    rc = cei.main(_base_args(url, tmp_path / "logs"))
    report = json.loads(capsys.readouterr().out)
    assert rc == 2
    by_name = {step["name"]: step for step in report["steps"]}
    assert by_name["health"]["ok"] is True
    assert by_name["prepare"]["ok"] is False
    assert by_name["prepare"]["data"]["error_kind"] == "auth_error"
    assert "wrong-token" not in json.dumps(report)


def test_cei_switch_401_masks_account_in_report_and_log(stub, tmp_path, monkeypatch, capsys):
    """401:报告与 IO 日志都不得出现完整资金账号;只能出现 ***后四位。"""
    url, state = stub
    state.fail["/switch"] = ("status", 401)
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    rc = cei.main(_base_args(url, tmp_path / "logs"))
    out = capsys.readouterr().out
    report = json.loads(out)
    assert rc == 2
    assert ACCOUNT not in out
    assert "***5678" in out
    assert report["account"] == "***5678"
    by_name = {step["name"]: step for step in report["steps"]}
    for name in ("prepare", "account"):
        assert by_name[name]["ok"] is False
        assert by_name[name]["data"]["error_kind"] == "auth_error"
        assert ACCOUNT not in by_name[name]["detail"]
        assert "***5678" in by_name[name]["detail"]
    log_text = Path(report["log_file"]).read_text(encoding="utf-8")
    assert ACCOUNT not in log_text
    assert "***5678" in log_text
    assert log_text.count("switch_account") >= 1


def test_cei_switch_500_masks_account_in_report_and_log(stub, tmp_path, monkeypatch, capsys):
    """500:prepare/account 两步 detail 与 IO 日志同样不得含完整账号。"""
    url, state = stub
    state.fail["/switch"] = ("status", 500)
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    rc = cei.main(_base_args(url, tmp_path / "logs"))
    out = capsys.readouterr().out
    report = json.loads(out)
    assert rc == 2
    assert ACCOUNT not in out
    assert "***5678" in out
    by_name = {step["name"]: step for step in report["steps"]}
    for name in ("prepare", "account"):
        assert by_name[name]["ok"] is False
        assert by_name[name]["data"]["error_kind"] == "http_error"
        assert ACCOUNT not in by_name[name]["detail"]
        assert "***5678" in by_name[name]["detail"]
    log_text = Path(report["log_file"]).read_text(encoding="utf-8")
    assert ACCOUNT not in log_text
    assert "***5678" in log_text


def test_easytrader_error_message_and_raw_path_hide_query_account(stub):
    """错误消息与 raw.path 都不能带完整 query(account=真实账号)。"""
    url, state = stub
    state.fail["/switch"] = ("status", 401)
    client = EasyTraderClient(
        base_url=url, token=SECRET, account_id=ACCOUNT,
        timeout=2, min_interval=0, max_attempts=1,
    )
    with pytest.raises(BrokerError) as caught:
        client.switch_account(ACCOUNT)
    exc = caught.value
    assert ACCOUNT not in exc.message
    assert ACCOUNT not in str(exc.raw)
    assert exc.raw["path"] == "/switch?account=***5678"
    assert "***5678" in exc.message


def test_io_log_sanitize_masks_account_in_free_text(tmp_path):
    """字符串层兜底:账号被拼进 URL/错误文本时也打码(不只按字典键名)。"""
    logger = io_log.BrokerIOLogger(tmp_path / "logs")
    path = logger.log(
        action="switch_account",
        error=f"GET /switch?account={ACCOUNT} 返回 500",
        response={"message": f"active_account={ACCOUNT}"},
    )
    assert path is not None
    text = path.read_text(encoding="utf-8")
    assert ACCOUNT not in text
    assert text.count("***5678") >= 2
    # 字面量 secrets 兜底(账号不属于 account= 形态时也不落盘)。
    path2 = logger.log(action="switch_account", response={"echo": f"已切换 {ACCOUNT}"},
                       secrets=[ACCOUNT])
    text2 = path2.read_text(encoding="utf-8")
    assert ACCOUNT not in text2


def test_io_log_structured_first_quoted_and_available_list():
    """结构化优先:JSON/单引号/转义嵌套/available 列表都不得留下全号。"""
    cases = [
        '{"account":"ACC-1234-5678"}',
        "{'active_account': 'ACC-1234-5678'}",
        '{"message":"account=\\"ACC-1234-5678\\""}',
        '{"available":[{"account":"ACC-1111-2222"},"ACC-3333-4444"]}',
    ]
    for text in cases:
        out = json.dumps(io_log.sanitize(text), ensure_ascii=False)
        assert "ACC-" not in out, (text, out)
        assert "***" in out, (text, out)


def test_redact_text_account_shape_and_json_stays_valid():
    """文本脱敏要账号形态:文案「账户: 不存在」不误伤;短号 secrets 不破坏 JSON。"""
    assert io_log.redact_text("账户: 不存在") == "账户: 不存在"
    raw = '{"price": 0.1234, "qty": 100}'
    out = io_log.redact_text(raw, ["1234"])
    assert json.loads(out)["price"] == 0.1234
    assert json.loads(out)["qty"] == 100
    assert io_log.REDACTED not in out
    masked = io_log.redact_text('{"account":"ACC-1234-5678"}')
    assert json.loads(masked)["account"] == "***5678"
    # 非整体 JSON 的文本路径(错误消息夹带 JSON 片段)也必须走账号正则。
    prose = 'switch failed: {"account":"ACC-1234-5678"} raw'
    out_prose = io_log.redact_text(prose)
    assert ACCOUNT not in out_prose
    assert "***5678" in out_prose


def _client_for(stub) -> EasyTraderClient:
    url, _ = stub
    return EasyTraderClient(
        base_url=url, token=SECRET, account_id=ACCOUNT,
        timeout=2, min_interval=0, max_attempts=1,
    )


def test_easytrader_404_raw_body_and_io_log_hide_available_accounts(stub, tmp_path):
    """404 响应体 available 列表的其他账号,raw.body 与 IO 日志都不得留全号。"""
    url, state = stub
    state.fail["/switch"] = ("status", 404)
    state.fail_body["/switch"] = {
        "ok": False,
        "error": f"account '{ACCOUNT}' not found",
        "available": [{"account": "ACC-1111-2222"}, "ACC-3333-4444"],
    }
    log_dir = tmp_path / "logs"
    client = EasyTraderClient(
        base_url=url, token=SECRET, account_id=ACCOUNT,
        timeout=2, min_interval=0, max_attempts=1,
        io_logger=io_log.BrokerIOLogger(log_dir),
    )
    with pytest.raises(BrokerError) as caught:
        client.switch_account(ACCOUNT)
    exc = caught.value
    dumped = json.dumps(exc.raw, ensure_ascii=False)
    assert ACCOUNT not in dumped
    assert "ACC-1111-2222" not in dumped and "ACC-3333-4444" not in dumped
    assert "account '***5678' not found" in dumped
    assert "***2222" in dumped and "***4444" in dumped
    log_text = (log_dir / io_log.BrokerIOLogger(log_dir).path_for().name).read_text(
        encoding="utf-8")
    assert ACCOUNT not in log_text
    assert "ACC-1111-2222" not in log_text and "ACC-3333-4444" not in log_text
    assert "account '***5678' not found" in log_text
    assert "***2222" in log_text and "***4444" in log_text


def test_easytrader_500_raw_body_masks_account(stub):
    """500 响应体里的 account= 文本,raw.body 也不得留全号。"""
    url, state = stub
    state.fail["/switch"] = ("status", 500)
    state.fail_body["/switch"] = {
        "error": f"account \"{ACCOUNT}\" busy",
        # 服务端也可能把账号裸回显在无键名文本里:只有 secrets 字面量兜底能覆盖。
        "detail": f"{ACCOUNT} busy",
    }
    client = _client_for(stub)
    with pytest.raises(BrokerError) as caught:
        client.switch_account(ACCOUNT)
    dumped = json.dumps(caught.value.raw, ensure_ascii=False)
    assert ACCOUNT not in dumped
    assert 'account \\"***5678\\" busy' in dumped
    assert io_log.REDACTED + " busy" in dumped


def test_easytrader_500_short_account_bare_detail_masks(stub, tmp_path):
    """500 裸 detail + 5 位短号:显式账号通道按词边界打码,且落 IO 日志同样干净。"""
    url, state = stub
    state.fail["/switch"] = ("status", 500)
    state.fail_body["/switch"] = {"detail": "12345 busy"}
    log_dir = tmp_path / "logs"
    client = EasyTraderClient(
        base_url=url, token=SECRET, timeout=2, min_interval=0, max_attempts=1,
        io_logger=io_log.BrokerIOLogger(log_dir),
    )
    with pytest.raises(BrokerError) as caught:
        client.switch_account("12345")
    dumped = json.dumps(caught.value.raw, ensure_ascii=False)
    assert "12345" not in dumped
    assert "***2345 busy" in dumped
    log_text = (log_dir / io_log.BrokerIOLogger(log_dir).path_for().name).read_text(
        encoding="utf-8")
    assert "12345" not in log_text
    assert "***2345 busy" in log_text


def test_sanitize_with_secrets_short_account_word_boundary():
    """短号显式打码:裸文本命中,小数 0.12345 与更长数字不误伤;长号不回归。"""
    out = io_log.sanitize_with_secrets({"detail": "12345 busy"}, [], ["12345"])
    assert out == {"detail": "***2345 busy"}
    price = io_log.sanitize_with_secrets({"price": 0.12345}, [], ["12345"])
    assert price == {"price": 0.12345}
    text = io_log.sanitize_with_secrets({"note": "px=0.12345; id=12345"}, [], ["12345"])
    assert text == {"note": "px=0.12345; id=***2345"}
    long_out = io_log.sanitize_with_secrets(
        {"detail": "ACC-1234-5678 busy"}, [], ["ACC-1234-5678"])
    assert long_out == {"detail": "***5678 busy"}


def test_easytrader_bad_json_raw_body_masks_account(stub):
    """200 但不是合法 JSON:bad_response 的 raw.body 同样按文本兜底打码。"""
    _, state = stub
    state.raw_body["/balance"] = (
        b'{"error": "account \'ACC-1234-5678\' not found", broken')
    client = _client_for(stub)
    with pytest.raises(BrokerError) as caught:
        client.balance()
    exc = caught.value
    assert exc.code == "bad_response"
    assert ACCOUNT not in str(exc.raw["body"])
    assert "account '***5678' not found" in str(exc.raw["body"])


def test_easytrader_404_short_account_masks(stub):
    """真实服务端形态 account '12345' not found:5 位数字短号也必须打码。"""
    url, state = stub
    state.fail["/switch"] = ("status", 404)
    state.fail_body["/switch"] = {"error": "account '12345' not found",
                                  "detail": "12345 busy",
                                  "available": ["12345"]}
    client = EasyTraderClient(
        base_url=url, token=SECRET, timeout=2, min_interval=0, max_attempts=1)
    with pytest.raises(BrokerError) as caught:
        client.switch_account("12345")
    dumped = json.dumps(caught.value.raw, ensure_ascii=False)
    assert "12345" not in dumped
    assert "account '***2345' not found" in dumped
    assert "***2345 busy" in dumped


def test_io_log_account_scalars_and_prose_not_over_redacted():
    """over-redaction:计数/金额/开关标量与 account: active 散文都必须原样。"""
    assert io_log.sanitize({"accounts": 2}) == {"accounts": 2}
    assert io_log.sanitize({"available": 50000.0}) == {"available": 50000.0}
    assert io_log.sanitize({"available": True}) == {"available": True}
    assert io_log.mask_account_text("account: active") == "account: active"
    assert io_log.mask_account_text("账户: 不存在") == "账户: 不存在"
    # 反例:真账号形态仍要打码(短号 / 引号 / 无分隔符)。
    assert io_log.mask_account_text("account 12345 not found") == \
        "account ***2345 not found"
    assert io_log.mask_account_text("account '12345' not found") == \
        "account '***2345' not found"


def test_easytrader_switch_mismatch_message_and_raw_masked(stub):
    """switch 核验不一致:目标/读回账号在 message 与 raw 里都只留后四位。"""
    _, state = stub
    state.switch_active = "ACC-9999-8888"
    client = _client_for(stub)
    with pytest.raises(BrokerError) as caught:
        client.switch_account(ACCOUNT)
    exc = caught.value
    assert exc.code == "account_mismatch"
    assert ACCOUNT not in exc.message and "ACC-9999-8888" not in exc.message
    assert "***5678" in exc.message and "***8888" in exc.message
    assert ACCOUNT not in str(exc.raw) and "ACC-9999-8888" not in str(exc.raw)
    assert exc.raw["target"] == "***5678" and exc.raw["active"] == "***8888"


def test_log_secrets_includes_long_account_only(stub):
    """_log_secrets 直接断言:token + 长账号入列;短数字账号与普通 query 不入列。"""
    client = _client_for(stub)
    secrets = client._log_secrets({"account": ACCOUNT, "note": "x"})
    assert client.token in secrets
    assert ACCOUNT in secrets
    assert "x" not in secrets
    # query 里的另一个长账号也必须入列(不能只靠 self.account_id 那条)。
    assert "ACC-7777-6666" in client._log_secrets({"account": "ACC-7777-6666"})
    assert "12345" not in client._log_secrets({"account": "12345"})


def test_cei_timeout_exit2(stub, tmp_path, monkeypatch, capsys):
    url, state = stub
    state.fail["/prepare"] = ("timeout", 0.6)
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs")
    argv[argv.index("--timeout") + 1] = "0.2"
    rc = cei.main(argv)
    report = json.loads(capsys.readouterr().out)
    assert rc == 2
    prepare = next(step for step in report["steps"] if step["name"] == "prepare")
    assert prepare["ok"] is False
    assert prepare["data"]["error_kind"] == "network_error"


def test_cei_allow_order_pass(stub, tmp_path, monkeypatch, capsys):
    url, state = stub
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs") + [
        "--allow-order", "--symbol", SYMBOL, "--price", "1.10", "--client-order-id", "KEY-OK",
    ]
    rc = cei.main(argv)
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert rc == 0, report
    steps = {step["name"]: step for step in report["steps"]}
    for name in ("protection_price", "idempotency_precheck", "place_limit_buy",
                 "confirm_entrust", "cancel_entrust", "confirm_cancel"):
        assert steps[name]["ok"] is True, steps[name]
    assert "风险确认" in captured.err
    assert len(state.buy_calls()) == 1
    assert state.buy_calls()[0]["body"]["price"] == 1.10
    assert state.buy_calls()[0]["body"]["amount"] == 100
    assert state.buy_calls()[0]["client_order_id"] == "KEY-OK"
    assert not any(call["path"].startswith("/market") for call in state.calls)
    assert state.entrusts and state.entrusts[0]["status"] == "已撤"
    assert report["orders"]["created"][0]["entrust_no"] == state.entrusts[0]["entrust_no"]
    assert report["orders"]["cancelled"][0]["entrust_no"] == state.entrusts[0]["entrust_no"]


def test_cei_cancel_message_token_redacted(stub, tmp_path, monkeypatch, capsys):
    """F1 回归:服务端业务拒单消息里回显 token,报告(JSON/文本)与日志都不得出现明文。"""
    url, state = stub
    state.cancel_reject_message = f"token={SECRET} server busy"
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs") + [
        "--allow-order", "--symbol", SYMBOL, "--price", "1.10", "--client-order-id", "KEY-LEAK",
    ]
    rc = cei.main(argv)
    captured = capsys.readouterr()
    assert rc == 2
    assert SECRET not in captured.out and SECRET not in captured.err
    report = json.loads(captured.out)
    cancel = next(step for step in report["steps"] if step["name"] == "cancel_entrust")
    assert cancel["ok"] is False
    assert "cancel_rejected" in cancel["detail"]
    assert io_log.REDACTED in cancel["detail"]
    assert SECRET not in json.dumps(report, ensure_ascii=False)
    assert SECRET not in Path(report["log_file"]).read_text(encoding="utf-8")

    # 文本模式同一脱敏路径(第二次同键会复用委托再撤单,仍走拒单分支)。
    argv_text = [arg for arg in argv if arg != "--json"]
    assert cei.main(argv_text) == 2
    captured_text = capsys.readouterr()
    assert SECRET not in captured_text.out and SECRET not in captured_text.err
    assert io_log.REDACTED in captured_text.out


def test_cei_allow_order_rejects_price_above_current(stub, tmp_path, monkeypatch, capsys):
    url, state = stub
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs") + [
        "--allow-order", "--symbol", SYMBOL, "--price", "1.30",
    ]
    rc = cei.main(argv)
    report = json.loads(capsys.readouterr().out)
    assert rc == 2
    price_step = next(step for step in report["steps"] if step["name"] == "protection_price")
    assert price_step["ok"] is False
    assert not state.buy_calls()


def test_cei_price_without_position_requires_explicit_confirm(stub, tmp_path, monkeypatch, capsys):
    """F5:标的无持仓读不到现价时,--price 不能默默放行,必须显式确认。"""
    url, state = stub
    state.positions = []
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs") + [
        "--allow-order", "--symbol", SYMBOL, "--price", "1.10", "--client-order-id", "KEY-NO-POS",
    ]
    rc = cei.main(argv)
    report = json.loads(capsys.readouterr().out)
    assert rc == 2
    price_step = next(step for step in report["steps"] if step["name"] == "protection_price")
    assert price_step["ok"] is False and "confirm-unpriced-price" in price_step["detail"]
    assert not state.buy_calls()

    rc = cei.main(argv + ["--confirm-unpriced-price"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 0, report
    assert len(state.buy_calls()) == 1


def test_cei_allow_order_derives_protection_price(stub, tmp_path, monkeypatch, capsys):
    url, state = stub
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs") + ["--allow-order", "--symbol", SYMBOL]
    rc = cei.main(argv)
    assert rc == 0
    price = state.buy_calls()[0]["body"]["price"]
    assert price == pytest.approx(1.175)  # 1.25 * (1-6%) 向下取整到 0.001
    assert price < 1.25


def test_cei_allow_order_reuses_existing_key(stub, tmp_path, monkeypatch, capsys):
    url, state = stub
    state.entrusts.append({
        "entrust_no": "E9001", "security": SYMBOL, "side": "buy", "price": 1.10,
        "amount": 100, "filled_amount": 0, "status": "已报", "client_order_id": "KEY-DUP",
    })
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs") + [
        "--allow-order", "--symbol", SYMBOL, "--price", "1.10", "--client-order-id", "KEY-DUP",
    ]
    rc = cei.main(argv)
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert not state.buy_calls()
    place = next(step for step in report["steps"] if step["name"] == "place_limit_buy")
    assert place["data"].get("reused") is True
    assert state.entrusts[0]["status"] == "已撤"


def test_cei_allow_order_terminal_key_refuses(stub, tmp_path, monkeypatch, capsys):
    url, state = stub
    state.entrusts.append({
        "entrust_no": "E9002", "security": SYMBOL, "side": "buy", "price": 1.10,
        "amount": 100, "filled_amount": 0, "status": "已撤", "client_order_id": "KEY-OLD",
    })
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs") + [
        "--allow-order", "--symbol", SYMBOL, "--price", "1.10", "--client-order-id", "KEY-OLD",
    ]
    rc = cei.main(argv)
    report = json.loads(capsys.readouterr().out)
    assert rc == 2
    precheck = next(step for step in report["steps"] if step["name"] == "idempotency_precheck")
    assert precheck["ok"] is False
    assert not state.buy_calls()


def test_cei_rejects_out_of_range_timeout_and_protection_pct(stub, tmp_path, monkeypatch):
    """F8:--timeout / --protection-pct 越界在触网前就拒绝(exit 2,零请求)。"""
    url, state = stub
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv_timeout = _base_args(url, tmp_path / "logs")
    argv_timeout[argv_timeout.index("--timeout") + 1] = "121"
    assert cei.main(argv_timeout) == 2
    assert not state.calls
    for pct in ("0.005", "0.25"):
        argv = _base_args(url, tmp_path / "logs") + [
            "--allow-order", "--symbol", SYMBOL, "--protection-pct", pct,
        ]
        assert cei.main(argv) == 2
    assert not state.calls


def test_cei_allow_order_requires_symbol_and_100_lot(stub, tmp_path, monkeypatch):
    url, _ = stub
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    assert cei.main(_base_args(url, tmp_path / "logs") + ["--allow-order"]) == 2
    assert cei.main(_base_args(url, tmp_path / "logs")
                    + ["--allow-order", "--symbol", SYMBOL, "--qty", "150"]) == 2


def test_cei_allow_order_place_error_reconciles_by_key(stub, tmp_path, monkeypatch, capsys):
    """下单 5xx 不得重试;并要按幂等键回查一次,把已产生的委托查出来。"""
    url, state = stub
    state.fail["/buy"] = ("status", 500)
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    argv = _base_args(url, tmp_path / "logs") + [
        "--allow-order", "--symbol", SYMBOL, "--price", "1.10", "--client-order-id", "KEY-500",
    ]
    rc = cei.main(argv)
    report = json.loads(capsys.readouterr().out)
    assert rc == 2
    steps = {step["name"]: step for step in report["steps"]}
    assert steps["place_limit_buy"]["ok"] is False
    assert steps["place_limit_buy"]["data"]["error_kind"] == "http_error"
    assert steps["place_reconcile"]["ok"] is False  # stub 未落委托
    assert len(state.buy_calls()) == 1  # 单发,绝不因 5xx 重试


def test_cei_allow_order_requires_account(stub, tmp_path, monkeypatch, capsys):
    url, state = stub
    monkeypatch.setenv("STUB_EXEC_TOKEN", SECRET)
    monkeypatch.delenv("EXECUTOR_BROKER_ACCOUNT", raising=False)
    monkeypatch.setenv("EXEC_REAL_CONFIG", "/nonexistent/exec_real_config.json")
    argv = [
        "--base-url", url, "--token-env", "STUB_EXEC_TOKEN",
        "--timeout", "2", "--min-interval", "0", "--log-dir", str(tmp_path / "logs"),
        "--allow-order", "--symbol", SYMBOL,
    ]
    rc = cei.main(argv)
    captured = capsys.readouterr()
    assert rc == 2
    assert "account" in (captured.err + captured.out).lower()
    assert not state.calls  # 连只读探测都不做,直接拒绝


def test_cei_missing_token_exits_2(stub, tmp_path, monkeypatch, capsys):
    url, _ = stub
    monkeypatch.delenv("STUB_EXEC_TOKEN", raising=False)
    rc = cei.main(_base_args(url, tmp_path / "logs"))
    report = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert report["ok"] is False
    assert report["error_kind"] == "config_missing"


def test_cei_cli_rejects_base_url_userinfo_without_echo(tmp_path, capsys):
    """F1 残留:配置失败出口对 --base-url 里的 user:pass 不得原样回显(CLI 级)。

    resolve_args 在触网前即以 config_invalid 拒绝 userinfo,JSON/文本都不含明文。
    """
    argv = _base_args("ftp://user:pass@127.0.0.1:1430", tmp_path / "logs")
    rc = cei.main(argv)
    out = capsys.readouterr().out
    report = json.loads(out)
    assert rc == 2
    assert report["ok"] is False
    assert report["error_kind"] == "config_invalid"
    assert "user:pass" not in out
    assert "pass" not in report["error"]


def test_cei_cli_rejects_base_url_without_scheme(tmp_path, capsys):
    """缺 scheme 也在触网前拒绝,错误消息不回显原始值。"""
    argv = _base_args("127.0.0.1:1430/user:pass", tmp_path / "logs")
    rc = cei.main(argv)
    out = capsys.readouterr().out
    report = json.loads(out)
    assert rc == 2
    assert report["error_kind"] == "config_invalid"
    assert "127.0.0.1" not in out and "user:pass" not in out


def test_cei_help_text_mentions_safety():
    text = cei.build_parser().format_help()
    assert "allow-order" in text
    assert "只读" in text