# -*- coding: utf-8 -*-
"""批 7b:trace_id 全链贯穿 + 批 7 遗留小项收口。

覆盖
----
A trace 全链:signal 定格 → buy 触发 → broker IO 日志 → 委托(order) → 成交(fill) →
             对账(reconcile)按同一 trace_id 可一次串起;幂等重跑同 trace;legacy 行 NULL。
B1 配置文件必须 0600(读时 fail-closed,错误不回显内容)。
B2 filing_no/strategy_id 接 real 启动校验(与 readiness 同源,未填 fail-closed)。
B3 timeout_sec 接到三处执行器客户端构造(nextday_exec / sim_trade_trigger / nextday_reconcile)。
B4 easytrader 本地校验失败(未发 HTTP)也落方法级脱敏 IO 行,且不重复写 HTTP 层错误。

红线:全部 tmp_path + MockBroker / 本地假客户端;不发外网、不下真实单、不发通知。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sim_trade_db as db  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402
import nextday_reconcile as rec  # noqa: E402
import nextday_exec as nexec  # noqa: E402
import exec_compliance  # noqa: E402
import check_exec_ready as ready  # noqa: E402
from broker import io_log  # noqa: E402
from broker.base import BrokerError, ExecutorSettings  # noqa: E402
from broker.easytrader_client import EasyTraderClient  # noqa: E402
from broker.real_config import load_real_config  # noqa: E402

DATES = ["20260105", "20260106", "20260107", "20260108", "20260109",
         "20260112", "20260113", "20260114", "20260115", "20260116",
         "20260119", "20260120", "20260121", "20260122", "20260123"]


# ---------------------------------------------------------------- 公共夹具
def _env(tmp_path: Path) -> Namespace:
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "nextday_plan.json").write_text(json.dumps({
        "date": "20260105",
        "plan": [{"etf_code": "510300", "etf_name": "沪深300ETF", "prev_close": 4.00,
                  "amount": 10000, "signal": "buy", "track_score": 90.0,
                  "signal_date": "20260105", "buy_date": "20260106", "rating": "high"}],
    }, ensure_ascii=False), encoding="utf-8")
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    (data / "prices_buy.json").write_text(json.dumps({"510300": 4.02}), encoding="utf-8")
    etf_db = tmp_path / "etf.db"
    con = sqlite3.connect(etf_db)
    con.execute("CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT, open REAL,"
                " close REAL, accum_nav REAL, PRIMARY KEY(etf_code, date))")
    con.executemany("INSERT INTO etf_daily VALUES (?,?,?,?,?,?)", [
        ("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
        ("510300", "沪深300ETF", "20260106", 4.02, 4.05, 4.05),
        ("510300", "沪深300ETF", "20260119", 4.28, 4.30, 4.30),
    ])
    con.commit()
    con.close()
    return Namespace(
        date="20260105", db=str(tmp_path / "sim.db"), data_dir=str(data),
        plan_json=str(data / "nextday_plan.json"),
        s06_json=str(data / "kelly_mode_s06_state.json"),
        etf_db=str(etf_db), trade_dates=str(data / "trade_dates.txt"),
        log_dir=str(tmp_path / "logs"), prices_json=None, truncate_to=None,
        dry_run=False, force=True, stage="signal", executor="mock", scenario="low_open",
        mock_state=None, notify_dry_run=True,
        # 2026-12-05 仿真保真度: 默认模式改 quote_at_action, 本文件测的是 trace 全链贯穿
        # (非价格口径), 显式回 open_0930 保持 2026-12-03 原语义;
        # 新口径(quote/limit)测试见 test_sim_exec_fidelity_20261205.py
        exec_mode="open_0930",
    )


def _prep_buy(tmp_path: Path) -> Namespace:
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    stats = trig.run_buy_fill(a)
    assert stats["fills"] == 1, stats
    return a


def _q(db_path, sql, params=()):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _io_records(log_dir: Path) -> list[dict]:
    out: list[dict] = []
    for fp in sorted(Path(log_dir).glob("exec_broker_io_*.jsonl")):
        for rec in io_log.iter_entries(fp):
            out.append(rec)
    return out


# ---------------------------------------------------------------- A. trace 全链
def test_full_chain_trace_joins_signal_broker_order_fill_reconcile(tmp_path, monkeypatch):
    io_dir = tmp_path / "io"
    monkeypatch.setenv(io_log.LOG_DIR_ENV, str(io_dir))

    a = _prep_buy(tmp_path)
    buy_rows = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE action='buy'")
    assert len(buy_rows) == 1, buy_rows
    trace = buy_rows[0]["trace_id"]
    order_id = buy_rows[0]["order_id"]
    assert trace and trace.startswith("tr-20260106-510300-buy-"), trace
    assert trace.endswith(order_id[:10])

    # signal 定格行:决策与这笔委托同一条 trace(exec_date 口径)
    freeze = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE action='freeze_signal'")[0]
    assert freeze["trace_id"] == trace
    assert freeze["decision_json"], "定格行必须带决策快照"

    # broker IO:同一 trace 下能查到 market_buy 调用(按 trace 串起客户端 IO)
    io_rows = [r for r in _io_records(io_dir) if r.get("trace_id") == trace]
    actions = {r.get("action") for r in io_rows}
    assert "market_buy" in actions, actions
    buy_io = [r for r in io_rows if r.get("action") == "market_buy"]
    assert buy_io and buy_io[0]["result"] == "ok"
    assert buy_io[0]["correlation_id"] and buy_io[0]["correlation_id"].startswith("mock-")

    # order / fill 经 trigger/order 关联到同一 trace
    order = _q(a.db, "SELECT o.* FROM sim_trade_order o JOIN sim_trade_trigger t"
                     " ON t.order_id=o.order_id WHERE t.trace_id=?", (trace,))
    assert len(order) == 1 and order[0]["order_id"] == order_id
    fill = _q(a.db, "SELECT f.* FROM sim_trade_fill f JOIN sim_trade_trigger t"
                    " ON t.trigger_id=f.trigger_id WHERE t.trace_id=?", (trace,))
    assert len(fill) == 1 and fill[0]["executor"] == "sim"

    # 对账行沿用同一 trace
    stats = rec.reconcile(Namespace(date="20260106", db=a.db, log_dir=a.log_dir,
                                    executor="mock", scenario="low_open", mock_state=None,
                                    notify_dry_run=True, dry_run=False, force=True))
    assert stats["matched"] == 1 and stats["mismatch"] == 0, stats
    rec_row = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE stage='reconcile'")[0]
    assert rec_row["trace_id"] == trace
    assert rec_row["fill_id"] is None

    # 一次查询:按 trace 串出 决策/触发/委托/成交/对账
    chain = _q(a.db, "SELECT stage, action, status, decision_json FROM sim_trade_trigger"
                     " WHERE trace_id=? ORDER BY rowid", (trace,))
    assert [r["action"] for r in chain] == ["freeze_signal", "buy", "reconcile"], chain


def test_trace_stable_on_idempotent_rerun(tmp_path, monkeypatch):
    monkeypatch.setenv(io_log.LOG_DIR_ENV, str(tmp_path / "io"))
    a = _prep_buy(tmp_path)
    first = _q(a.db, "SELECT trace_id FROM sim_trade_trigger WHERE action='buy'")[0][0]
    trig.run_buy_fill(a)  # 同价重跑:幂等,不新增触发器行
    rows = _q(a.db, "SELECT trace_id FROM sim_trade_trigger WHERE action='buy'")
    assert len(rows) == 1
    assert rows[0][0] == first


def test_settle_catchup_trace_stays_on_order_date(tmp_path):
    """settle 隔日补跑:business_date=补跑日,但 trace 仍落在原委托日(同一条 trace)。"""
    a = _prep_buy(tmp_path)
    buy_trace = _q(a.db, "SELECT trace_id FROM sim_trade_trigger WHERE action='buy'")[0][0]
    a.date, a.prices_json = "20260107", None  # 晚一天跑 settle(补跑)
    stats = trig.run_settle(a)
    assert stats["buy_confirmed"] == 1, stats
    confirm = _q(a.db, "SELECT trace_id, business_date FROM sim_trade_trigger"
                       " WHERE action='buy_confirm'")[0]
    assert confirm["business_date"] == "20260107"
    assert confirm["trace_id"] == buy_trace


def test_trace_id_for_is_deterministic_and_readable():
    one = db.trace_id_for(business_date="20260106", etf_code="510300", side="buy", seq="abcdef123456")
    two = db.trace_id_for(business_date="20260106", etf_code="510300", side="buy", seq="abcdef123456")
    assert one == two == "tr-20260106-510300-buy-abcdef1234"
    assert db.trace_id_for(business_date="20260106", etf_code=None, side=None, seq=None) \
        == "tr-20260106-na-na-0"


def test_legacy_trigger_rows_keep_null_trace_and_migration_is_idempotent(tmp_path):
    """模拟存量库(触发器表无 trace_id 列):迁移补列,历史行保持 NULL=legacy。"""
    import re

    path = tmp_path / "legacy.db"
    con = sqlite3.connect(path)
    try:
        for sql in db.TABLE_DDL:
            if "CREATE TABLE IF NOT EXISTS sim_trade_trigger" in sql:
                sql = re.sub(r"\n\s*trace_id\s+TEXT,[^\n]*", "", sql)
                assert "trace_id" not in sql
            con.execute(sql)
        # 旧行:没有 trace 列的年代写入的触发器
        con.execute(
            "INSERT INTO sim_trade_trigger (trigger_id, business_date, stage, action, intended_at,"
            " triggered_at, finished_at, status, reason, created_at) VALUES"
            " ('legacy-1', '20260106', 'buy_fill', 'buy', '2026-01-06T09:50:00',"
            "  '2026-01-06T09:50:00', '2026-01-06T09:50:01', 'filled', 'buy_fill_ok',"
            "  '2026-01-06T09:50:01')")
        con.commit()
    finally:
        con.close()

    con = db.init_db(path)  # ensure_schema → ALTER ADD COLUMN + 建索引
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(sim_trade_trigger)").fetchall()}
        assert "trace_id" in cols
        idx = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_sim_trigger_%'"
        ).fetchall()}
        assert "idx_sim_trigger_trace" in idx
        assert con.execute("SELECT trace_id FROM sim_trade_trigger WHERE trigger_id='legacy-1'"
                           ).fetchone()[0] is None
        # 新行可带 trace;migration 再跑一次不报错(幂等)
        assert db.record_trigger(
            con, trigger_id="new-1", stage="buy_fill", business_date="20260106", action="buy",
            intended_at="2026-01-06T09:50:00", triggered_at="2026-01-06T09:50:00",
            finished_at="2026-01-06T09:50:02", status="filled", reason="buy_fill_ok",
            trace_id="tr-20260106-510300-buy-abcdef1234")
        assert con.execute("SELECT trace_id FROM sim_trade_trigger WHERE trigger_id='new-1'"
                           ).fetchone()[0] == "tr-20260106-510300-buy-abcdef1234"
        db.ensure_schema(con)
    finally:
        con.close()


# ---------------------------------------------------------------- B1 配置 0600
def _write_real_config(path: Path, mode: int = 0o600, **overrides) -> Path:
    payload = {"base_url": "http://127.0.0.1:1430", "token_env": "MY_EXEC_TOKEN",
               "account_id": "ACC1234", "filing_no": "F123", "strategy_id": "S9",
               "timeout_sec": 7}
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_real_config_requires_0600_fail_closed_and_no_echo(tmp_path):
    loose = _write_real_config(tmp_path / "loose.json", mode=0o644)
    with pytest.raises(BrokerError) as exc_info:
        load_real_config({"EXEC_REAL_CONFIG": str(loose)})
    err = exc_info.value
    assert err.code == "config_invalid"
    assert "0600" in err.message and "0644" in err.message
    assert "127.0.0.1" not in err.message  # 不回显文件内容
    assert err.raw.get("mode") == "0644"

    strict = _write_real_config(tmp_path / "strict.json", mode=0o600)
    cfg = load_real_config({"EXEC_REAL_CONFIG": str(strict)})
    assert cfg is not None and cfg.filing_no == "F123"


def test_readiness_reports_loose_config_perms_as_fail(tmp_path):
    cfg = _write_real_config(tmp_path / "loose.json", mode=0o644)
    env = {"EXEC_REAL_CONFIG": str(cfg), "MY_EXEC_TOKEN": "tok-abc"}
    ok, detail = ready.check_client_health(env)
    assert ok is False
    assert "config_invalid" in detail and "0600" in detail


# ---------------------------------------------------------------- B2 filing 接配置
def test_filing_falls_back_to_config_and_feeds_readiness(tmp_path):
    cfg = _write_real_config(tmp_path / "exec_real_config.json")
    env = {"EXEC_REAL_CONFIG": str(cfg)}
    assert exec_compliance.missing_filing_fields(env) == []
    info = exec_compliance.require_filing(env, "real")
    assert (info.filing_no, info.strategy_id) == ("F123", "S9")
    ok, detail = ready.check_filing(env)
    assert ok is True, detail


def test_filing_env_placeholder_yields_to_config(tmp_path):
    cfg = _write_real_config(tmp_path / "exec_real_config.json")
    env = {"EXEC_REAL_CONFIG": str(cfg),
           "EXECUTOR_FILING_NO": "TODO", "EXECUTOR_STRATEGY_ID": "todo"}
    assert exec_compliance.missing_filing_fields(env) == []


def test_filing_missing_still_fail_closed_when_config_lacks_it(tmp_path):
    cfg = _write_real_config(tmp_path / "exec_real_config.json", filing_no="", strategy_id="")
    env = {"EXEC_REAL_CONFIG": str(cfg)}
    assert exec_compliance.missing_filing_fields(env) == [
        "EXECUTOR_FILING_NO", "EXECUTOR_STRATEGY_ID"]
    with pytest.raises(exec_compliance.ComplianceError) as exc_info:
        exec_compliance.require_filing(env, "real")
    assert exc_info.value.code == "filing_missing"


# ---------------------------------------------------------------- B3 timeout 接三处
class _FakeRealClient:
    """记录构造参数、不触网的假真实客户端。"""

    calls: list[dict] = []

    def __init__(self, base_url, token, account_id=None, *, timeout=10.0, **kwargs):
        self.base_url = base_url
        self.token = token
        self.account_id = account_id
        self.timeout = timeout
        self._account_verified = True
        type(self).calls.append({"base_url": base_url, "timeout": timeout})

    def prepare(self):
        return {"ok": True, "account_verified": True}

    # ComplianceBroker 包装后可能读取的属性
    def __getattr__(self, name):
        raise AttributeError(name)


def _patch_real_settings(monkeypatch, timeout=7.5):
    import broker.base as base_mod
    import broker.easytrader_client as easy_mod

    settings = ExecutorSettings(executor="real", broker_url="http://127.0.0.1:1430",
                                broker_token="tok", broker_account=None,
                                broker_timeout=timeout)
    monkeypatch.setattr(base_mod, "load_executor_settings", lambda *a, **k: settings)
    monkeypatch.setattr(easy_mod, "EasyTraderClient", _FakeRealClient)
    monkeypatch.setenv("EXECUTOR_FILING_NO", "F123")
    monkeypatch.setenv("EXECUTOR_STRATEGY_ID", "S9")
    _FakeRealClient.calls = []
    return timeout


def test_timeout_wired_into_sim_trade_trigger(tmp_path, monkeypatch):
    timeout = _patch_real_settings(monkeypatch)
    a = _env(tmp_path)
    a.executor = "real"
    trig.build_executor_broker(a)
    assert _FakeRealClient.calls and _FakeRealClient.calls[-1]["timeout"] == timeout


def test_timeout_wired_into_nextday_exec(tmp_path, monkeypatch):
    timeout = _patch_real_settings(monkeypatch)
    monkeypatch.setattr(nexec, "REPO", tmp_path)  # 审计目录落 tmp,不污染工作区 data/
    args = Namespace(executor="real", mock=False, date="20260106", scenario="low_open",
                     mock_state_path=None, scenario_file=None)
    nexec.build_broker(args, {})
    assert _FakeRealClient.calls and _FakeRealClient.calls[-1]["timeout"] == timeout


def test_timeout_wired_into_nextday_reconcile(tmp_path, monkeypatch):
    timeout = _patch_real_settings(monkeypatch)
    monkeypatch.setattr(rec, "_today_str", lambda: "20260106")
    args = Namespace(executor="real", date="20260106", db=str(tmp_path / "sim.db"),
                     mock_state=None, scenario="low_open")
    rec.build_broker(args)
    assert _FakeRealClient.calls and _FakeRealClient.calls[-1]["timeout"] == timeout


# ---------------------------------------------------------------- B4 本地校验 IO 行
def _client(tmp_path: Path, **kwargs) -> EasyTraderClient:
    logger = io_log.BrokerIOLogger(tmp_path / "io")
    return EasyTraderClient(base_url="http://127.0.0.1:1", token="SECRET-TOKEN",
                            io_logger=logger, **kwargs)


def test_easytrader_local_validation_writes_io_line(tmp_path):
    client = _client(tmp_path)
    with pytest.raises(BrokerError):
        client.buy("510300", 1.0, 0)  # amount 非正:本地校验,未发 HTTP
    assert client.call_count == 0

    records = _io_records(tmp_path / "io")
    assert len(records) == 1
    rec0 = records[0]
    assert rec0["action"] == "buy" and rec0["result"] == "error"
    assert rec0["error_kind"] == "invalid_request"
    assert "SECRET-TOKEN" not in json.dumps(rec0, ensure_ascii=False)


def test_easytrader_unverified_account_logs_without_http(tmp_path):
    client = _client(tmp_path, account_id="ACC1234")
    with pytest.raises(BrokerError) as exc_info:
        client.cancel_entrust("123456")
    assert exc_info.value.code == "account_unverified"
    assert client.call_count == 0
    records = [r for r in _io_records(tmp_path / "io") if r["action"] == "cancel_entrust"]
    assert len(records) == 1 and records[0]["error_kind"] == "account_unverified"
    assert records[0]["correlation_id"] == "123456"


def test_http_layer_error_not_double_logged(tmp_path, monkeypatch):
    """HTTP 层错误由 _request 逐次记录;方法级兜底不得再写一行(防双行)。"""
    client = _client(tmp_path)

    def _boom(*_a, **_k):
        client.call_count += 1  # 模拟已发起 HTTP 尝试后失败
        raise BrokerError("network_error", "模拟网络错误", retryable=False)

    monkeypatch.setattr(client, "_http_once", _boom)
    with pytest.raises(BrokerError):
        client.health()
    records = _io_records(tmp_path / "io")
    assert len(records) == 1 and records[0]["error_kind"] == "network_error"