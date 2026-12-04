# -*- coding: utf-8 -*-
"""批 4b G20:接真客户端 readiness 自检(check_exec_ready)。

覆盖:mock 默认就绪(1-3 只记 info) / real 缺项 exit 2 列缺项 / real 齐备就绪 /
4-7 任一失败都必须拦住(real 与 mock 都不许假绿) / account caps 校验 / reconcile 真实
dry-run 调用 / 绝不构造真实客户端 / CLI 退出码。
红线:只读;不触网、不下单。
"""
from __future__ import annotations

import json
import os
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
    # 批 7:钉死配置文件路径,避免本机 data/exec_real_config.json 影响断言
    "EXEC_REAL_CONFIG": "/nonexistent/exec_real_config.json",
}

# 批 7b F1:「空环境」用例同样必须钉死配置文件路径。filing 在占位/未填时会回落到
# 默认 data/exec_real_config.json,本机一旦按 runbook 建了该文件,断言就会随环境漂移。
NO_REAL_CONFIG = {"EXEC_REAL_CONFIG": "/nonexistent/exec_real_config.json"}


def _write_config(tmp_path: Path, **overrides) -> Path:
    cfg = {"enabled": False, "executor": "sim", "daily_amount_cap": 10000,
           "max_orders_per_day": 1, "breaker_days": 3, "min_balance": 1000}
    cfg.update(overrides)
    path = tmp_path / "auto_exec.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


def _real_env(tmp_path: Path, **config_overrides) -> dict:
    cfg = _write_config(tmp_path, **config_overrides)
    return dict(REAL_ENV, EXEC_AUTO_CONFIG=str(cfg))


def test_mock_mode_ready_with_empty_env():
    out = ready.run("mock", env=dict(NO_REAL_CONFIG))
    assert out["ready"] is True, out
    assert out["missing"] == []
    names = [c["name"] for c in out["checks"]]
    assert names == ["filing", "account", "client_health", "rate_limit",
                     "log_retention", "reconcile", "breaker_self_test"]
    # mock 模式 1-3 只记 info(如实记录 ok=False), 不伪造成功、不阻断。
    by_name = {c["name"]: c for c in out["checks"]}
    assert by_name["filing"]["required"] is False and by_name["filing"]["info"] is True
    assert by_name["filing"]["ok"] is False
    assert by_name["rate_limit"]["required"] is True


def test_real_mode_missing_items():
    out = ready.run("real", env=dict(NO_REAL_CONFIG))
    assert out["ready"] is False
    joined = " ".join(out["missing"])
    # 环境类 1-3 缺;代码类 4-7 在仓库里应就绪且 real 模式全为必过项。
    for key in ("filing", "account", "client_health"):
        assert key in joined, joined
    by_name = {c["name"]: c for c in out["checks"]}
    for key in ("rate_limit", "log_retention", "reconcile", "breaker_self_test"):
        assert by_name[key]["required"] is True and by_name[key]["ok"] is True, by_name[key]


def test_real_mode_full_env_ready(tmp_path):
    out = ready.run("real", env=_real_env(tmp_path))
    assert out["ready"] is True, out
    assert out["missing"] == []


def test_client_health_rejects_inline_secret_config(tmp_path):
    """F2:配置文件内联 token 时,即使环境变量齐全,readiness 也必须 FAIL(不得假通过)。"""
    cfg = tmp_path / "exec_real_config.json"
    cfg.write_text(json.dumps({"base_url": "http://127.0.0.1:1430",
                               "token": "raw-secret"}), encoding="utf-8")
    os.chmod(cfg, 0o600)  # 批 7b:权限门槛先过,才测到内联密钥分支
    env = _real_env(tmp_path)
    env["EXEC_REAL_CONFIG"] = str(cfg)
    ok, detail = ready.check_client_health(env)
    assert ok is False, detail
    assert "config_invalid" in detail
    out = ready.run("real", env=env)
    client = next(c for c in out["checks"] if c["name"] == "client_health")
    assert client["ok"] is False and out["ready"] is False


def test_client_health_rejects_base_url_without_scheme(tmp_path):
    """F2:base_url 缺 http(s) 或多段不完整,readiness 必须发现(与生产 fail-closed 一致)。"""
    cfg = tmp_path / "exec_real_config.json"
    cfg.write_text(json.dumps({"base_url": "127.0.0.1:1430",
                               "token_env": "MY_EXEC_TOKEN"}), encoding="utf-8")
    os.chmod(cfg, 0o600)  # 批 7b:权限门槛先过,才测到 base_url 分支
    env = {"EXEC_REAL_CONFIG": str(cfg), "MY_EXEC_TOKEN": "tok-abc"}
    ok, detail = ready.check_client_health(env)
    assert ok is False, detail
    assert "config_invalid" in detail or "完整的 http(s)" in detail


def test_account_rejects_illegal_caps(tmp_path):
    env = _real_env(tmp_path, daily_amount_cap=0, max_orders_per_day=0)
    out = ready.run("real", env=env)
    assert out["ready"] is False
    account = next(c for c in out["checks"] if c["name"] == "account")
    assert account["ok"] is False
    assert "daily_amount_cap" in account["detail"] and "max_orders_per_day" in account["detail"]


def test_account_detail_masks_full_account(tmp_path, monkeypatch, capsys):
    """account 项 detail(含非法 caps 分支)与 CLI 输出/JSON 都只留账号后四位。"""
    full = "ACC-1234-5678"
    good_dir = tmp_path / "good"
    bad_dir = tmp_path / "bad"
    good_dir.mkdir()
    bad_dir.mkdir()
    env = _real_env(good_dir)
    env["EXECUTOR_BROKER_ACCOUNT"] = full
    out = ready.run("real", env=env)
    account = next(c for c in out["checks"] if c["name"] == "account")
    assert account["ok"] is True, account
    assert full not in json.dumps(out, ensure_ascii=False)
    assert "***5678" in account["detail"]

    bad = _real_env(bad_dir, daily_amount_cap=0)
    bad["EXECUTOR_BROKER_ACCOUNT"] = full
    out_bad = ready.run("real", env=bad)
    account_bad = next(c for c in out_bad["checks"] if c["name"] == "account")
    assert account_bad["ok"] is False
    assert full not in json.dumps(out_bad, ensure_ascii=False)
    assert "***5678" in account_bad["detail"]

    for key in REAL_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("EXEC_AUTO_CONFIG", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert ready.main(["--mode", "real", "--json"]) == 0
    json_text = capsys.readouterr().out
    assert full not in json_text
    assert "***5678" in json_text
    assert ready.main(["--mode", "real"]) == 0
    plain_text = capsys.readouterr().out
    assert full not in plain_text
    assert "***5678" in plain_text


def test_core_checks_4_to_7_fail_never_fake_green(tmp_path, monkeypatch):
    """必修 1:4-7 全部换成失败桩 ⇒ real 必须 ready=False + 列 4 项;mock 也必须 False。"""
    cores = ("rate_limit", "log_retention", "reconcile", "breaker_self_test")

    def _bad(_env):
        return False, "stub failure"

    monkeypatch.setattr(ready, "CHECKS", tuple(
        (name, (_bad if name in cores else fn), req)
        for name, fn, req in ready.CHECKS))
    out = ready.run("real", env=_real_env(tmp_path))
    assert out["ready"] is False, out
    joined = " ".join(out["missing"])
    for name in cores:
        assert name in joined, joined

    out_mock = ready.run("mock", env=dict(NO_REAL_CONFIG))
    assert out_mock["ready"] is False, out_mock
    assert {m.split(":", 1)[0] for m in out_mock["missing"]} == set(cores)

    assert ready.main(["--mode", "real", "--json"]) == 2


def test_reconcile_real_dry_run_is_invoked(tmp_path, monkeypatch):
    """check_reconcile 必须真实调用 reconcile dry-run;返回 blocking>0 ⇒ 未就绪。"""
    import nextday_reconcile as rec
    seen = {}

    def _fake(args, broker=None):
        seen["dry_run"] = args.dry_run
        seen["broker"] = broker is not None
        return {"mismatch": 1}

    monkeypatch.setattr(rec, "reconcile", _fake)
    out = ready.run("real", env=_real_env(tmp_path))
    reconcile = next(c for c in out["checks"] if c["name"] == "reconcile")
    assert reconcile["ok"] is False and "mismatch" in reconcile["detail"]
    assert seen == {"dry_run": True, "broker": True}


def test_cli_exit_codes(monkeypatch):
    for k in REAL_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("EXEC_AUTO_CONFIG", raising=False)
    assert ready.main(["--mode", "mock", "--json"]) == 0
    assert ready.main(["--mode", "real", "--json"]) == 2


def test_never_constructs_client(tmp_path, monkeypatch):
    """把 EasyTraderClient 构造改成会抛错;check 仍应就绪(证明全程没构造客户端)。"""
    import broker.easytrader_client as et
    orig = et.EasyTraderClient

    class _Boom:
        def __init__(self, *a, **k):
            raise AssertionError("check_exec_ready 不应构造 EasyTraderClient")

    monkeypatch.setattr(et, "EasyTraderClient", _Boom)
    try:
        out = ready.run("real", env=_real_env(tmp_path))
        assert out["ready"] is True, out
    finally:
        monkeypatch.setattr(et, "EasyTraderClient", orig)