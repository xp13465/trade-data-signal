# -*- coding: utf-8 -*-
"""批 4b G20:接真客户端 readiness 自检(check_exec_ready)。

覆盖:mock 默认就绪 / real 缺项 exit 2 列缺项 / real 齐备就绪 / 绝不构造真实客户端 / CLI 退出码。
红线:只读;不触网、不下单。
"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_exec_ready as ready  # noqa: E402

REAL_ENV = {
    "EXECUTOR_FILING_NO": "F123",
    "EXECUTOR_STRATEGY_ID": "S9",
    "EXECUTOR_BROKER_ACCOUNT": "ACC1",
    "EXECUTOR_BROKER_URL": "http://stub.local",
    "EXECUTOR_BROKER_TOKEN": "TOKEN",
}


def test_mock_mode_ready_with_empty_env():
    out = ready.run("mock", env={})
    assert out["ready"] is True, out
    assert out["missing"] == []
    names = [c["name"] for c in out["checks"]]
    assert names == ["filing", "account", "client_health", "rate_limit",
                     "log_retention", "reconcile", "breaker_self_test"]


def test_real_mode_missing_items():
    out = ready.run("real", env={})
    assert out["ready"] is False
    joined = " ".join(out["missing"])
    for key in ("filing", "account", "client_health"):
        assert key in joined, joined


def test_real_mode_full_env_ready():
    out = ready.run("real", env=REAL_ENV)
    assert out["ready"] is True, out
    assert out["missing"] == []


def test_cli_exit_codes(monkeypatch):
    for k in REAL_ENV:
        monkeypatch.delenv(k, raising=False)
    assert ready.main(["--mode", "mock", "--json"]) == 0
    assert ready.main(["--mode", "real", "--json"]) == 2


def test_never_constructs_client(monkeypatch):
    """把 EasyTraderClient 构造改成会抛错;check 仍应就绪(证明全程没构造客户端)。"""
    import broker.easytrader_client as et
    orig = et.EasyTraderClient

    class _Boom:
        def __init__(self, *a, **k):
            raise AssertionError("check_exec_ready 不应构造 EasyTraderClient")

    monkeypatch.setattr(et, "EasyTraderClient", _Boom)
    try:
        out = ready.run("real", env=REAL_ENV)
        assert out["ready"] is True, out
    finally:
        monkeypatch.setattr(et, "EasyTraderClient", orig)