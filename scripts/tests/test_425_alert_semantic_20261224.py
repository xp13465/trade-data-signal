#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#425 P2-1 告警语义业务化 + 噪音分离 —— pytest 自验(2026-12-24)。

依据: docs/ops/alert-gap-rca-20261223.md §7 P2-1 + docs/ops/alert-mail-audit-20261217-20261223.md
实现预期(X→Y):
  - 交易链 unit(trade-sim-trade@<stage> / trade-nextday-exec@<stage>)失败:
    主题从「[告警] 云上 unit 巡检发现异常(N 项)」→「[交易链] <业务摘要>」,
    正文追加「影响: 明日 N 只(code)未定格 → 预计零成交」等业务后果;
  - 监控类 unit(overfit/r2-consistency 等)保持原话术;
  - 不扩大告警量: 机器可读观测(CHECK_FAILED_UNITS_FAIL 行)与去重材料(problems)一字不变。

证据用例(§5.7,全程 dry-run / 零真外发):
  ① stub failed-unit 含 trade-sim-trade@signal.service + plan 1 只(159059)
     → 主题/正文含「[交易链]」「1 只」「159059」「预计零成交」;
  ② overfit-monitor 失败 + sim 正常 → 不归交易链主题(仍「[告警] 云上 unit 巡检发现异常」);
  ③ 计划数据不可读 → 如实降级「计划数据不可读」;
  + 交易链/监控类同时失败 → 单封内分段可见、机器可读观测不变。

跑法: python3 -m pytest -q scripts/tests/test_425_alert_semantic_20261224.py
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest  # noqa: F401

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
import alert_denoise_rules as adr  # noqa: E402
import check_failed_units as cfu_mod  # noqa: E402  (纯函数单测)

ROOT = Path(__file__).absolute().parent.parent.parent
SCRIPTS = ROOT / "scripts"
CFU = SCRIPTS / "check_failed_units.py"

# 全体巡检 timer 健康样本(由 adr.WATCHMAN_UNITS 推导, 清单增删自动跟随)。
HEALTHY_SHOW = {u: {"ActiveState": "active", "LoadState": "loaded", "UnitFileState": "enabled"}
                for u, _ in adr.WATCHMAN_UNITS}

PLAN_ONE = json.dumps({
    "date": "20261222", "today": "20261222", "is_trading_day": True,
    "next_trading_day": "20261223",
    "plan": [{"etf_code": "159059", "etf_name": "电力ETF大成", "prev_close": 0.985,
              "amount": 10000, "signal": "buy_aux", "track_score": 79.9,
              "signal_date": "20261222", "buy_date": "20261223"}],
}, ensure_ascii=False)


def _run_cfu(tmp_path, failed_text="", show_map=None, repo=None, extra=None):
    """子进程跑 check_failed_units.py(注入样本, **默认 dry** → 绝不真发通知)。
    返回 CompletedProcess; dry-run 的 SUBJECT/BODY 打印在 stderr。"""
    f = tmp_path / "failed.txt"
    f.write_text(failed_text, encoding="utf-8")
    s = tmp_path / "show.json"
    s.write_text(json.dumps(show_map if show_map is not None else HEALTHY_SHOW),
                 encoding="utf-8")
    cmd = [sys.executable, str(CFU), "--repo", str(repo or tmp_path),
           "--failed-units-file", str(f), "--unit-show-json", str(s)]
    if extra:
        cmd += extra
    return subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)


def _plant_plan(repo, content):
    d = Path(repo) / "static-site" / "data"
    d.mkdir(parents=True, exist_ok=True)
    (d / "nextday_plan.json").write_text(content, encoding="utf-8")


# ══════════════════════════════════════════════════════════════════
# 纯函数: 交易链判定 / 计划读取
# ══════════════════════════════════════════════════════════════════
def test_is_trading_chain_unit_true_for_sim_and_exec():
    for u in ("trade-sim-trade@signal.service", "trade-sim-trade@buy_fill.service",
              "trade-sim-trade@sell_order.service", "trade-sim-trade@settle.service",
              "trade-nextday-exec@place.service", "trade-nextday-exec@summary.service"):
        assert cfu_mod._is_trading_chain_unit(u), u


def test_is_trading_chain_unit_false_for_monitoring():
    for u in ("trade-overfit-monitor.service", "trade-r2-consistency.service",
              "trade-schedule-monitor.service", "trade-cloud-unit-patrol.service",
              "trade-self-heal.service"):
        assert not cfu_mod._is_trading_chain_unit(u), u


def test_stage_extraction():
    assert cfu_mod._sim_stage_of("trade-sim-trade@signal.service") == "signal"
    assert cfu_mod._sim_stage_of("trade-sim-trade@buy_fill.service") == "buy_fill"
    assert cfu_mod._sim_stage_of("trade-overfit-monitor.service") == ""
    assert cfu_mod._exec_stage_of("trade-nextday-exec@place.service") == "place"
    assert cfu_mod._exec_stage_of("trade-sim-trade@signal.service") == ""


def test_plan_buy_codes_from_nextday_plan(tmp_path):
    _plant_plan(tmp_path, PLAN_ONE)
    assert cfu_mod._plan_buy_codes(tmp_path) == ["159059"]


def test_plan_buy_codes_unreadable_returns_none(tmp_path):
    # 无任何计划/步骤文件 → None(触发如实降级)
    assert cfu_mod._plan_buy_codes(tmp_path) is None


def test_plan_buy_codes_empty_plan_is_empty_list(tmp_path):
    # plan=[] 是合法空计划(设计内) ≠ 不可读 → 返回 [](不是 None)
    _plant_plan(tmp_path, json.dumps({"date": "20261222", "plan": []}))
    assert cfu_mod._plan_buy_codes(tmp_path) == []


def test_plan_buy_codes_fallback_to_steps(tmp_path):
    # nextday_plan 缺失 → 回退 auto_trade_steps 最新 date 的 buy 行
    d = tmp_path / "static-site" / "data"
    d.mkdir(parents=True, exist_ok=True)
    (d / "auto_trade_steps.json").write_text(json.dumps({
        "steps": [
            {"date": "20261220", "action": "buy", "etf_code": "OLD001"},
            {"date": "20261223", "action": "buy", "etf_code": "159059"},
            {"date": "20261223", "action": "sell", "etf_code": "X"},
        ]}, ensure_ascii=False), encoding="utf-8")
    assert cfu_mod._plan_buy_codes(tmp_path) == ["159059"]


# ══════════════════════════════════════════════════════════════════
# 证据用例① 交易链 signal 失败 → 业务映射(核心)
# ══════════════════════════════════════════════════════════════════
def test_trading_signal_business_mapping(tmp_path):
    _plant_plan(tmp_path, PLAN_ONE)
    r = _run_cfu(tmp_path, failed_text=(
        "trade-sim-trade@signal.service loaded failed failed sim signal\n"))
    combined = r.stdout + r.stderr
    assert r.returncode == 1, combined
    # 主题(业务语义前缀 + 具体只数/标的/后果)
    assert "[交易链]" in combined
    assert "1 只" in combined
    assert "159059" in combined
    assert "预计零成交" in combined
    # dry-run 未真发通知(自测安全证据)
    assert "dry-run: 未真发通知" in r.stderr
    # —— 去重材料不变: 机器可读观测仍是原始 unit 名, 不含业务文案 ——
    fail_line = [ln for ln in r.stdout.splitlines() if ln.startswith("CHECK_FAILED_UNITS_FAIL")]
    assert fail_line and "trade-sim-trade@signal.service" in fail_line[0]
    assert "[交易链]" not in fail_line[0] and "159059" not in fail_line[0]


def test_buy_fill_stage_business(tmp_path):
    _plant_plan(tmp_path, PLAN_ONE)
    r = _run_cfu(tmp_path, failed_text=(
        "trade-sim-trade@buy_fill.service loaded failed failed buy\n"))
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    assert "[交易链]" in combined
    assert "buy_fill" in combined
    assert "零成交" in combined


# ══════════════════════════════════════════════════════════════════
# 证据用例② 监控类 unit 失败 → 不归交易链主题
# ══════════════════════════════════════════════════════════════════
def test_overfit_not_trading_chain(tmp_path):
    _plant_plan(tmp_path, PLAN_ONE)  # plan 非空也不应把监控类当交易链
    r = _run_cfu(tmp_path, failed_text=(
        "trade-overfit-monitor.service loaded failed failed overfit\n"))
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    assert "[交易链]" not in combined, "监控类失败不得用交易链主题"
    assert "云上 unit 巡检发现异常" in combined
    assert "监控类 unit 故障" in combined
    assert "trade-overfit-monitor.service" in combined


# ══════════════════════════════════════════════════════════════════
# 证据用例③ 计划数据不可读 → 如实降级
# ══════════════════════════════════════════════════════════════════
def test_plan_unreadable_degrades(tmp_path):
    # 不铺任何计划文件 → 不可读
    r = _run_cfu(tmp_path, failed_text=(
        "trade-sim-trade@signal.service loaded failed failed sim signal\n"))
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    assert "[交易链]" in combined
    assert "计划数据不可读" in combined
    # 不得凭空编造只数/标的
    assert "159059" not in combined


# ══════════════════════════════════════════════════════════════════
# 交易链 + 监控类同时失败 → 单封内分段可见、观测不变
# ══════════════════════════════════════════════════════════════════
def test_both_trading_and_monitor_split(tmp_path):
    _plant_plan(tmp_path, PLAN_ONE)
    r = _run_cfu(tmp_path, failed_text=(
        "trade-overfit-monitor.service loaded failed failed overfit\n"
        "trade-sim-trade@signal.service loaded failed failed sim\n"))
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    # 交易链前缀 + 两段都可见
    assert "[交易链]" in combined
    assert "交易链故障" in combined
    assert "监控类 unit 故障" in combined
    assert "159059" in combined and "trade-overfit-monitor.service" in combined
    # 观测行仍是原始两个 unit(去重材料不变; failed units 合并成 1 个 problem 串 = 1 项)
    fail_line = [ln for ln in r.stdout.splitlines() if ln.startswith("CHECK_FAILED_UNITS_FAIL")]
    assert fail_line and "(1 项)" in fail_line[0]
    assert "trade-sim-trade@signal.service" in fail_line[0]
    assert "trade-overfit-monitor.service" in fail_line[0]
    assert "[交易链]" not in fail_line[0]


# ══════════════════════════════════════════════════════════════════
# 混合计数的纯函数: 只数/标题 clause
# ══════════════════════════════════════════════════════════════════
def test_trading_chain_notification_clause_and_lines(tmp_path):
    _plant_plan(tmp_path, PLAN_ONE)
    clause, lines = cfu_mod._trading_chain_notification(
        tmp_path, ["trade-sim-trade@signal.service"])
    assert "1 只" in clause and "159059" in clause and "预计零成交" in clause
    assert len(lines) == 1 and "159059" in lines[0] and "预计零成交" in lines[0]


def test_trading_chain_notification_unreadable_clause(tmp_path):
    clause, lines = cfu_mod._trading_chain_notification(
        tmp_path, ["trade-sim-trade@signal.service"])
    assert "计划数据不可读" in clause
    assert "计划数据不可读" in lines[0]


def test_business_line_sell_settle_exec(tmp_path):
    """卖出/结算/真实链 stage 的业务影响文案(边界维度:「时序」各 stage 必给业务后果)。"""
    so = cfu_mod._business_impact_line(tmp_path, "trade-sim-trade@sell_order.service", None)
    assert "sell_order" in so and "卖出" in so
    st = cfu_mod._business_impact_line(tmp_path, "trade-sim-trade@settle.service", None)
    assert "settle" in st and "结算" in st
    ex = cfu_mod._business_impact_line(tmp_path, "trade-nextday-exec@place.service", None)
    assert "真实交易链" in ex and "place" in ex


def test_exec_stage_subject_clause(tmp_path):
    """真实链 exec unit 失败 → 交易链主题, 主语点明真实交易链(非仿真)。"""
    clause, lines = cfu_mod._trading_chain_notification(
        tmp_path, ["trade-nextday-exec@place.service"])
    assert "真实交易链" in clause and "place" in clause
    assert "真实交易链" in lines[0]
