# -*- coding: utf-8 -*-
"""ind_turn 21:10 重算入口自验 —— 2026-11-30 审查 P1(collect_ind_turn NameError)回归。

背景: 重构拆出 collect_ind_turn 后, 「连续 3 行业失败」分支调用 log_collect, 但该名原先
只在 collect_industry_extras 内局部 import → 21:10 新路径 rc=1+traceback, 17:50 老路径
从「warn 后降级返回」变异常记 fail(§15 改坏老功能)。本文件锁定:
①collect_ind_turn 连续 3 失败不抛异常, 返回部分结果 + skip 明细 + warn 留痕;
②17:50 collect_industry_extras 同故障仍降级返回(不向上抛)。

零外发/零DB: fetch/upsert/log_collect/time.sleep 全打桩。
跑法: python3 -m pytest -q scripts/tests/test_ind_turn_recompute_20261130.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parent.parent.parent))

from app.collector import industry_extras as ie  # noqa: E402

ITEMS = [("sw_801010", "em1"), ("sw_801020", "em2"), ("sw_801030", "em3"), ("sw_801040", "em4")]


def _patch_all_failures(monkeypatch):
    logged = []

    def fake_log(run_date, metric_id, status, message=""):
        logged.append((metric_id, status, message))

    monkeypatch.setattr(ie, "fetch_turnover_baostock", lambda sw_id, **kw: ([], "fixture empty"))
    monkeypatch.setattr(ie, "_upsert_many", lambda *a, **k: None)
    monkeypatch.setattr(ie, "_fetch_fund_flow_ths", lambda: ({}, "fixture no fund flow"))
    monkeypatch.setattr(ie, "log_collect", fake_log)
    monkeypatch.setattr(ie.time, "sleep", lambda *_: None)
    return logged


def test_collect_ind_turn_consecutive_failure_degrades(monkeypatch):
    logged = _patch_all_failures(monkeypatch)
    ok, fail, details = ie.collect_ind_turn(items=ITEMS, verbose=False)
    assert ok == 0
    assert fail == 3  # 连续 3 个失败即提前结束, 第 4 个不再尝试
    assert any(d[1] == "skip" and "连续3" in d[2] for d in details)
    assert logged and logged[0][0] == "industry_extras" and logged[0][1] == "warn"


def test_collect_industry_extras_old_path_degrades(monkeypatch):
    # 17:50 core 老路径: 同故障应 warn 后返回 dict, 不得向上抛异常(§15 老功能保持)
    _patch_all_failures(monkeypatch)
    res = ie.collect_industry_extras(verbose=False)
    assert isinstance(res, dict)
    assert res["fail"] >= 3
    assert any(d[1] == "skip" for d in res["details"])