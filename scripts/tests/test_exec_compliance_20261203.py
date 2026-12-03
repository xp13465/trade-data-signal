# -*- coding: utf-8 -*-
"""批 4b G14:执行合规护栏(限速/最小间隔/撤单率防自锁/审计/报备/代理透传/real fail-closed)。

红线:全部 tmp_path + 假客户端/假时钟;不触网、不下单、不发通知。
"""
from __future__ import annotations

import json
import os
import stat
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import exec_compliance as comp  # noqa: E402
from broker.base import BrokerError, OrderResult  # noqa: E402


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.t = start

    def now(self) -> float:
        return self.t

    def sleep(self, d: float) -> None:
        self.t += max(0.0, d)


def _policy(tmp_path, clock=None, **kw) -> comp.CompliancePolicy:
    base = dict(state_path=tmp_path / "state.json", business_date="20261203",
                rate_per_sec=1.0)
    base.update(kw)
    if clock is not None:
        base["clock"] = clock.now
        base["sleep"] = clock.sleep
    return comp.CompliancePolicy(**base)


class FakeBroker:
    scenario = {"open": 4.0}

    def __init__(self):
        self.calls = []

    def buy(self, security, price, amount, *, client_order_id=None):
        self.calls.append(("buy", security, price, amount))
        return OrderResult(security=security, side="buy", status="filled", amount=amount,
                           price=price, filled_amount=amount, filled_price=price,
                           broker_order_id="MB1", entrust_no="MB1", client_status="filled")

    def sell(self, security, price, amount, *, client_order_id=None):
        self.calls.append(("sell", security, price, amount))
        return OrderResult(security=security, side="sell", status="filled", amount=amount,
                           price=price, filled_amount=amount, filled_price=price,
                           broker_order_id="MS1", entrust_no="MS1")

    def market_buy(self, security, amount, *, client_order_id=None):
        self.calls.append(("market_buy", security, amount))
        return OrderResult(security=security, side="buy", status="filled", amount=amount,
                           filled_amount=amount, filled_price=4.0, broker_order_id="MB2",
                           entrust_no="MB2")

    def market_sell(self, security, amount, *, client_order_id=None):
        self.calls.append(("market_sell", security, amount))
        return OrderResult(security=security, side="sell", status="filled", amount=amount,
                           filled_amount=amount, filled_price=4.0)

    def cancel_entrust(self, entrust_no):
        self.calls.append(("cancel_entrust", entrust_no))
        return OrderResult(security="510300", side="buy", status="canceled", amount=0,
                           entrust_no=entrust_no)

    def cancel_all(self):
        self.calls.append(("cancel_all",))
        return 0

    def today_entrusts(self):
        return ["E1"]

    def today_trades(self):
        return []


# ---------------------------------------------------------------------------
# 1) 限速压测:100 次下单请求, 任一 1s 窗口发出 ≤15 笔
# ---------------------------------------------------------------------------
def test_rate_limit_stress_never_exceeds_15_per_second(tmp_path):
    clock = FakeClock()
    p = _policy(tmp_path, clock=clock, rate_per_sec=15.0, allow_hf=True,
                min_order_interval=0.0)
    issued = []
    for _ in range(100):
        p.acquire("buy")
        issued.append(clock.now())
    assert len(issued) == 100
    # 任一 1s 窗口内 <=15
    for t in issued:
        in_window = sum(1 for u in issued if t <= u < t + 1.0)
        assert in_window <= 15, f"窗口 {t} 内 {in_window} 笔 > 15"
    # 100 笔至少需要 6 个窗口(前 15 即时, 之后每满 1s 增 15)
    assert clock.now() - issued[0] >= 5.0


def test_rate_hard_cap_requires_allow_hf(tmp_path):
    with pytest.raises(comp.ComplianceError) as e:
        comp.CompliancePolicy(state_path=tmp_path / "s.json", business_date="20261203",
                              rate_per_sec=15.0, allow_hf=False)
    assert e.value.code == "rate_needs_allow_hf"
    with pytest.raises(comp.ComplianceError) as e2:
        comp.CompliancePolicy(state_path=tmp_path / "s.json", business_date="20261203",
                              rate_per_sec=16.0, allow_hf=True)
    assert e2.value.code == "rate_over_hard_cap"


# ---------------------------------------------------------------------------
# 2) 跨进程共享 1s 窗口:两个 policy 共用状态文件, 第 16 笔必须等待
# ---------------------------------------------------------------------------
def test_cross_process_shared_window(tmp_path):
    state = tmp_path / "shared.json"
    p1 = comp.CompliancePolicy(state_path=state, business_date="20261203", rate_per_sec=15.0,
                               allow_hf=True, min_order_interval=0.0)
    p2 = comp.CompliancePolicy(state_path=state, business_date="20261203", rate_per_sec=15.0,
                               allow_hf=True, min_order_interval=0.0)
    for _ in range(15):
        p1.acquire("buy")  # 同一窗口内瞬间发满 15
    t0 = time.time()
    p2.acquire("buy")  # 第 16 笔(另一个“进程”)必须等窗口翻页
    elapsed = time.time() - t0
    assert elapsed >= 0.7, f"跨进程窗口未共享, 第 16 笔仅等 {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# 3) 最小下单间隔 50ms / 撤单驻留 50µs
# ---------------------------------------------------------------------------
def test_min_order_interval(tmp_path):
    clock = FakeClock()
    p = _policy(tmp_path, clock=clock, rate_per_sec=1.0, min_order_interval=0.05)
    p.acquire("buy")
    t1 = clock.now()
    p.acquire("sell")
    assert clock.now() - t1 >= 0.05 - 1e-9


def test_cancel_residency(tmp_path):
    clock = FakeClock()
    p = _policy(tmp_path, clock=clock, rate_per_sec=1.0, min_cancel_residency=0.00005)
    p.acquire("cancel")
    t1 = clock.now()
    p.acquire("cancel")
    assert clock.now() - t1 >= 0.00005 - 1e-12


# ---------------------------------------------------------------------------
# 4) 撤单率自锁防呆 + stop 只拦买
# ---------------------------------------------------------------------------
def test_cancel_rate_self_lock_guard_and_stop_only_blocks_buy(tmp_path):
    clock = FakeClock()
    p = _policy(tmp_path, clock=clock, rate_per_sec=15.0, allow_hf=True,
                min_order_interval=0.0, min_cancel_residency=0.0,
                cancel_rate_limit=0.15, min_cancel_denom=10)
    # 分母不足:3 单 + 1 撤 = 33% 但 orders<10 → 不触发 stop(防自锁)
    for _ in range(3):
        p.acquire("buy")
    p.acquire("cancel")
    assert p.is_stopped() is False, "分母不足时不应停单(低频自锁防呆)"

    # 凑够分母并让撤单率 >15% → stop
    for _ in range(17):
        p.acquire("buy")
    for _ in range(5):
        p.acquire("cancel")
    assert p.is_stopped() is True
    trip = p.take_trip()
    assert trip and trip["rate"] > 0.15
    # stop 只拦买;卖出/撤单放行
    with pytest.raises(comp.ComplianceError) as e:
        p.acquire("buy")
    assert e.value.code == "compliance_stop"
    p.acquire("sell")
    p.acquire("cancel")
    # 人工 reset 后可买
    p.reset_stop()
    p.acquire("buy")


# ---------------------------------------------------------------------------
# 5) 审计:两阶段 append-only + 0600 + 行数=指令数*, 且不含 token
# ---------------------------------------------------------------------------
def test_audit_two_phase_append_only_0600(tmp_path):
    audit = comp.AuditLog(tmp_path / "logs" / "exec_audit_20261203.jsonl",
                          business_date="20261203", executor="real")
    broker = comp.ComplianceBroker(FakeBroker(), policy=None, audit=audit, enforce=False)
    broker.buy("510300", 4.0, 100, client_order_id="k1")
    broker.market_buy("510300", 200)
    broker.cancel_entrust("MB1")
    lines = audit.lines()
    phases = [x["phase"] for x in lines]
    assert phases == ["intent", "result", "intent", "result", "intent", "result"]
    assert [x["action"] for x in lines] == ["buy", "buy", "market_buy", "market_buy",
                                            "cancel_entrust", "cancel_entrust"]
    mode = stat.S_IMODE(os.stat(audit.path).st_mode)
    assert mode == 0o600, f"审计文件权限 {oct(mode)} != 0600"
    text = audit.path.read_text(encoding="utf-8")
    assert "TOKEN" not in text and "token" not in text


# ---------------------------------------------------------------------------
# 6) 代理透传 + 查询透传
# ---------------------------------------------------------------------------
def test_compliance_broker_passthrough_and_queries(tmp_path):
    fake = FakeBroker()
    cb = comp.ComplianceBroker(fake, enforce=False)
    assert cb.scenario["open"] == 4.0  # __getattr__ 透传
    assert cb.today_entrusts() == ["E1"]
    res = cb.sell("510300", 4.1, 100)
    assert res.status == "filled" and ("sell", "510300", 4.1, 100) in fake.calls


def test_enforce_blocks_buy_after_stop(tmp_path):
    clock = FakeClock()
    p = _policy(tmp_path, clock=clock, rate_per_sec=15.0, allow_hf=True,
                min_order_interval=0.0, min_cancel_residency=0.0, min_cancel_denom=10)
    fake = FakeBroker()
    trips = []
    cb = comp.ComplianceBroker(fake, policy=p, audit=None, enforce=True,
                               alert_sink=lambda t: trips.append(t))
    for _ in range(20):
        cb.buy("510300", 4.0, 100)
    for _ in range(5):
        cb.cancel_entrust("MB1")
    assert p.is_stopped() is True
    assert trips, "触发 stop 后应回调 alert_sink"
    with pytest.raises(comp.ComplianceError):
        cb.buy("510300", 4.0, 100)


# ---------------------------------------------------------------------------
# 7) 报备占位:real 缺项拒绝启动;mock 不要求
# ---------------------------------------------------------------------------
def test_filing_required_for_real_only():
    # F1:钉死配置文件路径——未填/占位时 filing 会回落到默认 data/exec_real_config.json,
    # 不钉死会让本机建了真实配置后断言随环境漂移(CI 无该文件,故只有本机会红)。
    env = {"EXEC_REAL_CONFIG": "/nonexistent/exec_real_config.json"}
    with pytest.raises(comp.ComplianceError) as e:
        comp.require_filing(dict(env), "real")
    assert e.value.code == "filing_missing"
    assert comp.require_filing(dict(env), "mock").filing_no == ""
    ok = comp.require_filing(dict(env, EXECUTOR_FILING_NO="F123",
                                  EXECUTOR_STRATEGY_ID="S9"), "real")
    assert ok.filing_no == "F123"
    # 占位值不算填
    with pytest.raises(comp.ComplianceError):
        comp.require_filing(dict(env, EXECUTOR_FILING_NO="TODO",
                                 EXECUTOR_STRATEGY_ID="S9"), "real")


# ---------------------------------------------------------------------------
# 8) real 构造后 prepare 失败 → fail-closed exit 2(不触网: monkeypatch)
# ---------------------------------------------------------------------------
def test_real_prepare_fail_closed_exit_2(tmp_path, monkeypatch):
    import sim_trade_trigger as trig
    import broker.easytrader_client as et

    monkeypatch.setenv("EXECUTOR_BROKER_URL", "http://stub.local")
    monkeypatch.setenv("EXECUTOR_BROKER_TOKEN", "TOKEN")
    monkeypatch.setenv("EXECUTOR_BROKER_ACCOUNT", "ACC1")
    monkeypatch.setenv("EXECUTOR_FILING_NO", "F123")
    monkeypatch.setenv("EXECUTOR_STRATEGY_ID", "S9")
    # F1:钉死配置文件路径,避免本机 data/exec_real_config.json(尤其 0644)改变失败路径
    monkeypatch.setenv("EXEC_REAL_CONFIG", "/nonexistent/exec_real_config.json")

    def _boom(self):
        raise BrokerError("prepare_failed", "stub 未就绪")

    monkeypatch.setattr(et.EasyTraderClient, "prepare", _boom)
    args = Namespace(date="20261203", db=str(tmp_path / "sim.db"), log_dir=str(tmp_path),
                     executor="real", scenario="low_open", mock_state=None,
                     notify_dry_run=True, dry_run=False, force=True)
    with pytest.raises(SystemExit) as e:
        trig.build_executor_broker(args)
    assert e.value.code == 2


def test_real_missing_filing_exit_2(tmp_path, monkeypatch, capsys):
    import sim_trade_trigger as trig
    import broker.easytrader_client as et
    monkeypatch.setenv("EXECUTOR_BROKER_URL", "http://stub.local")
    monkeypatch.setenv("EXECUTOR_BROKER_TOKEN", "TOKEN")
    monkeypatch.setenv("EXECUTOR_BROKER_ACCOUNT", "ACC1")
    monkeypatch.delenv("EXECUTOR_FILING_NO", raising=False)
    monkeypatch.delenv("EXECUTOR_STRATEGY_ID", raising=False)
    # F1:钉死配置文件路径。不钉死时 filing 会回落到本机 data/exec_real_config.json,
    # 导致本用例走不到 filing 检查(假过),甚至继续构造客户端发 HTTP。
    monkeypatch.setenv("EXEC_REAL_CONFIG", "/nonexistent/exec_real_config.json")

    def _no_construct(*_a, **_k):
        raise AssertionError("filing 缺失时必须在下单前 fail-closed,不得构造客户端")

    monkeypatch.setattr(et, "EasyTraderClient", _no_construct)
    args = Namespace(date="20261203", db=str(tmp_path / "sim.db"), log_dir=str(tmp_path),
                     executor="real", scenario="low_open", mock_state=None,
                     notify_dry_run=True, dry_run=False, force=True)
    with pytest.raises(SystemExit) as e:
        trig.build_executor_broker(args)
    assert e.value.code == 2
    # 真走到 filing 检查(而不是构造客户端后 HTTP 502 也返回 exit 2 的假通过)
    assert "报备信息缺失" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 9) CLI reset-stop
# ---------------------------------------------------------------------------
def test_cli_reset_stop(tmp_path):
    clock = FakeClock()
    p = _policy(tmp_path, clock=clock, rate_per_sec=15.0, allow_hf=True,
                min_order_interval=0.0, min_cancel_residency=0.0, min_cancel_denom=10)
    for _ in range(20):
        p.acquire("buy")
    for _ in range(5):
        p.acquire("cancel")
    assert p.is_stopped()
    rc = comp.main(["--state", str(tmp_path / "state.json"), "--reset-stop"])
    assert rc == 0
    p2 = _policy(tmp_path, clock=clock, rate_per_sec=1.0)
    assert p2.is_stopped() is False


# ---------------------------------------------------------------------------
# 10) 状态文件损坏 → fail-closed(绝不静默重置丢掉 stop / 计数)
# ---------------------------------------------------------------------------
def test_corrupt_state_fail_closed_no_silent_reset(tmp_path, capsys):
    state = tmp_path / "state.json"
    state.write_text("{not valid json", encoding="utf-8")
    p = comp.CompliancePolicy(state_path=state, business_date="20261203", rate_per_sec=1.0)
    with pytest.raises(comp.ComplianceError) as e:
        p.status()
    assert e.value.code == "state_corrupt"
    # 原文件逐字节未动(没被“重置成空状态”覆盖)。
    assert state.read_text(encoding="utf-8") == "{not valid json"

    rc = comp.main(["--state", str(state), "--status"])
    err = capsys.readouterr().err
    assert rc == 2 and "FAIL" in err and "Traceback" not in err, err
    assert state.read_text(encoding="utf-8") == "{not valid json"


# ---------------------------------------------------------------------------
# 11) --status 默认今天(不再展示空的 business_date="")
# ---------------------------------------------------------------------------
def test_cli_status_defaults_to_today(tmp_path, capsys):
    today = comp._today_str()
    clock = FakeClock()
    p = comp.CompliancePolicy(state_path=tmp_path / "state.json", business_date=today,
                              rate_per_sec=1.0, clock=clock.now, sleep=clock.sleep)
    p.acquire("buy")
    rc = comp.main(["--state", str(tmp_path / "state.json"), "--status"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["business_date"] == today
    assert out["counters"].get("orders") == 1, out


# ---------------------------------------------------------------------------
# 12) CLI --allow-hf:>=15/秒必须显式允许,否则干净报文 exit 2
# ---------------------------------------------------------------------------
def test_cli_allow_hf_gate(tmp_path, capsys):
    assert comp.main(["--state", str(tmp_path / "s.json"), "--status",
                      "--rate-per-sec", "15"]) == 2
    err = capsys.readouterr().err
    assert "allow_hf" in err and "Traceback" not in err, err
    assert comp.main(["--state", str(tmp_path / "s.json"), "--status",
                      "--rate-per-sec", "15", "--allow-hf"]) == 0


# ---------------------------------------------------------------------------
# 13) 审计 result 写失败不得掩盖已成功下单结果(记录并降级,不抛 traceback)
# ---------------------------------------------------------------------------
class _ResultWriteBoom(comp.AuditLog):
    def result(self, action, **fields):
        raise OSError("disk full (simulated)")


def test_audit_result_write_failure_degrades_not_raises(tmp_path, capsys):
    audit = _ResultWriteBoom(tmp_path / "logs" / "exec_audit_20261203.jsonl",
                             business_date="20261203", executor="real")
    fake = FakeBroker()
    broker = comp.ComplianceBroker(fake, policy=None, audit=audit, enforce=False)
    res = broker.buy("510300", 4.0, 100)  # 不得抛异常
    assert res.status == "filled" and fake.calls == [("buy", "510300", 4.0, 100)]
    err = capsys.readouterr().err
    assert "审计 result 写入失败" in err and "Traceback" not in err, err
    # intent 仍然写入(两阶段审计的前半段没被降级掉)
    assert audit.lines()[0]["phase"] == "intent"