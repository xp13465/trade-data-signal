# -*- coding: utf-8 -*-
"""批 6 审查差集修复(F2 K>1 执行器风控口径 / F3 演练强制告警打桩 / K>1 实验闸)。

红线:全部 tmp_path + MockBroker,不发外网、不下真实单、不发通知、不写生产树。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

import nextday_exec as nex
import nextday_plan_generator as gen
from test_nextday_exec import DATE, Env, _steps

ROOT = Path(__file__).resolve().parents[2]


def _load_dryrun():
    path = ROOT / "docs" / "auto-trade" / "scripts" / "exec_dryrun_5d.py"
    spec = importlib.util.spec_from_file_location("exec_dryrun_5d", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


K2_ITEMS = [
    {"etf_code": "510300", "etf_name": "沪深300ETF", "prev_close": 1.123, "amount": 10000,
     "signal": "buy", "track_score": 90.0, "signal_date": DATE, "buy_date": DATE,
     "k_cap": 2, "k_rank": 1},
    {"etf_code": "159915", "etf_name": "创业板ETF", "prev_close": 1.123, "amount": 10000,
     "signal": "buy", "track_score": 80.0, "signal_date": DATE, "buy_date": DATE,
     "k_cap": 2, "k_rank": 2},
]


# ---------------------------------------------------------------- F2 纯函数
def test_validate_k_caps_rejects_order_limit_below_k():
    with pytest.raises(nex.ConfigError) as exc:
        nex.validate_k_execution_caps(
            K2_ITEMS, {"daily_amount_cap": 10000, "max_orders_per_day": 1})
    msg = str(exc.value)
    assert "max_orders_per_day=1 < K=2" in msg
    assert "fail-closed" in msg


def test_validate_k_caps_rejects_per_order_cap_below_amount():
    with pytest.raises(nex.ConfigError) as exc:
        nex.validate_k_execution_caps(
            K2_ITEMS, {"daily_amount_cap": 5000, "max_orders_per_day": 2})
    assert "daily_amount_cap=5000 < 单档金额=10000" in str(exc.value)


def test_validate_k_caps_passes_when_scaled():
    nex.validate_k_execution_caps(
        K2_ITEMS, {"daily_amount_cap": 10000, "max_orders_per_day": 2})


def test_validate_k_caps_k1_plan_unaffected_by_default_config():
    k1 = [{k: v for k, v in item.items() if k not in ("k_cap", "k_rank")}
          for item in K2_ITEMS[:1]]
    nex.validate_k_execution_caps(k1, {"daily_amount_cap": 10000, "max_orders_per_day": 1})
    nex.validate_k_execution_caps(k1, {"daily_amount_cap": 0, "max_orders_per_day": 0})


# ---------------------------------------------------------------- F2 执行器实跑
def _env_with_k2_plan(tmp_path: Path) -> Env:
    rows = _steps(etf="510300") + _steps(etf="159915")
    env = Env(tmp_path, scenario="low_open", step_rows=rows)
    env.plan.write_text(json.dumps({"date": DATE, "plan": K2_ITEMS}, ensure_ascii=False),
                        encoding="utf-8")
    return env


def test_place_k2_default_executor_config_fails_closed(tmp_path, capsys):
    env = _env_with_k2_plan(tmp_path)
    assert env.run("place") == 2
    err = capsys.readouterr().err
    assert "K>1 计划与执行器风控配置不匹配" in err
    assert "max_orders_per_day=1 < K=2" in err
    # fail-closed: 一档都不许下(否则只成交第 1 档 → 计划/账本静默不一致)
    if env.mock_state.exists():
        state = json.loads(env.mock_state.read_text(encoding="utf-8"))
        assert not state.get("orders"), state.get("orders")


def test_place_k2_scaled_config_places_all_tiers(tmp_path, capsys):
    env = _env_with_k2_plan(tmp_path)
    cfg = json.loads(env.config.read_text(encoding="utf-8"))
    cfg["max_orders_per_day"] = 2
    env.config.write_text(json.dumps(cfg), encoding="utf-8")
    assert env.run("place") == 0
    out = capsys.readouterr().out
    assert "inserted=2" in out
    state = json.loads(env.mock_state.read_text(encoding="utf-8"))
    assert len(state["orders"]) == 2


# ---------------------------------------------------------------- F3 演练强制打桩
def test_dryrun_stages_always_pass_notify_dry_run(monkeypatch, tmp_path):
    mod = _load_dryrun()
    captured: list[list[str]] = []
    monkeypatch.setattr(mod.nex, "main", lambda argv: captured.append(list(argv)) or 0)
    ctx = {"day": "20260105", "code": "510300", "scenario": "low_open",
           "files": {name: tmp_path / f"{name}.json"
                     for name in ("scenario", "config", "breaker", "audit", "steps",
                                  "plan", "mock_state", "prices")}}
    run = mod._run_stages(ctx, tmp_path / "trade_dates.txt")
    assert set(run["rc"]) == {"place", "confirm", "tail", "sell", "summary"}
    assert len(captured) == 5
    for argv in captured:
        assert "--notify-dry-run" in argv, argv


def test_dryrun_force_notify_off_pops_env(monkeypatch):
    mod = _load_dryrun()
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    mod._force_notify_off()
    assert "EXEC_ALERTS_ENABLED" not in os.environ


# ---------------------------------------------------------------- K>1 实验闸
def test_k_gt_1_without_dry_run_requires_allow_experimental(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv",
                        ["nextday_plan_generator.py", "--k", "2", "--date", "20260105"])
    with pytest.raises(SystemExit) as exc:
        gen.main()
    assert exc.value.code == 2
    assert "--allow-experimental" in capsys.readouterr().err