#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#425 P2-1 告警语义业务化 + 噪音分离 —— pytest 自验(2026-12-24,含 F1/F2/F3 返修)。

依据: docs/ops/alert-gap-rca-20261223.md §7 P2-1 + docs/ops/alert-mail-audit-20261217-20261223.md
实现预期(X→Y):
  - 交易链 unit(trade-sim-trade@<stage> / trade-nextday-exec@<stage>)失败:
    主题「[交易链] <业务摘要>」, 正文逐 unit 业务影响;
  - 监控类 unit(overfit/r2 等)保持原主题与原话术(纯监控时正文仍「failed unit(运行过但失败)」);
  - 不扩大告警量: 机器可读观测(CHECK_FAILED_UNITS_FAIL)与去重材料(problems)一字不变。

证据用例(§5.7,全程 dry-run / 零真外发):
  ① signal 失败 + 真实非空计划(1 只 159059, 告警时点=生成当晚) → 主题/正文含
     「[交易链]」「1 只」「159059」「预计零成交」;
  ② overfit-monitor 失败 + sim 正常 → 不归交易链主题(仍原话术);
  ③ 计划数据不可读 → 如实降级「计划数据不可读」;
  F1 真实空计划形态(empty:true、无 plan 键)+ steps 有历史 etf_code → 「计划为空(原因)→零成交属预期」,
     绝不出现历史 etf_code;
  F2 陈旧计划(过 buy 执行日) → 「计划已过期」, 不再「明日 1 只」;
  F3 真实链 stage 文案(place=挂单未提交 等);
  + 交易链/监控类同时失败 → 单封分段可见、机器可读观测不变。

跑法: python3 -m pytest -q scripts/tests/test_425_alert_semantic_20261224.py
"""
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest  # noqa: F401

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
import alert_denoise_rules as adr  # noqa: E402
import check_failed_units as cfu_mod  # noqa: E402  (纯函数单测)

ROOT = Path(__file__).absolute().parent.parent.parent
SCRIPTS = ROOT / "scripts"
CFU = SCRIPTS / "check_failed_units.py"

HEALTHY_SHOW = {u: {"ActiveState": "active", "LoadState": "loaded", "UnitFileState": "enabled"}
                for u, _ in adr.WATCHMAN_UNITS}

# 真实非空计划(生成日 T=20261222, 买入执行日 buy_date=20261223)
PLAN_ONE = json.dumps({
    "date": "20261222", "today": "20261222", "is_trading_day": True,
    "next_trading_day": "20261223",
    "plan": [{"etf_code": "159059", "etf_name": "电力ETF大成", "prev_close": 0.985,
              "amount": 10000, "signal": "buy_aux", "track_score": 79.9,
              "signal_date": "20261222", "buy_date": "20261223"}],
}, ensure_ascii=False)

# 真实空计划形态(生成器不写 plan 键, 只写 empty:true + empty_reason/detail)
PLAN_EMPTY = json.dumps({
    "date": "20261222", "today": "20261222", "is_trading_day": True,
    "next_trading_day": "20261223", "empty": True,
    "empty_reason": "not_in_universe", "empty_detail": "未入样 5 / 降亏剔除 2",
}, ensure_ascii=False)

# 带回填/历史 buy 行的 steps(用于验证空计划**绝不**回退读到历史 etf_code)
STEPS_HIST = json.dumps({
    "schema_version": "v1",
    "steps": [{"date": "20261221", "action": "buy", "etf_code": "159363", "seq": 1},
              {"date": "20261221", "action": "buy", "etf_code": "159363", "seq": 2}],
}, ensure_ascii=False)


def _run_cfu(tmp_path, failed_text="", show_map=None, repo=None, extra=None, now=None):
    """子进程跑 check_failed_units.py(注入样本, **默认 dry** → 绝不真发通知)。"""
    f = tmp_path / "failed.txt"
    f.write_text(failed_text, encoding="utf-8")
    s = tmp_path / "show.json"
    s.write_text(json.dumps(show_map if show_map is not None else HEALTHY_SHOW),
                 encoding="utf-8")
    cmd = [sys.executable, str(CFU), "--repo", str(repo or tmp_path),
           "--failed-units-file", str(f), "--unit-show-json", str(s)]
    if now:
        cmd += ["--now", now]
    if extra:
        cmd += extra
    return subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)


def _plant(repo, name, content):
    d = Path(repo) / "static-site" / "data"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(content, encoding="utf-8")


def _fail_line(stdout):
    return [ln for ln in stdout.splitlines() if ln.startswith("CHECK_FAILED_UNITS_FAIL")]


# ══════════════════════════════════════════════════════════════════
# 纯函数
# ══════════════════════════════════════════════════════════════════
def test_is_trading_chain_unit_true_for_sim_and_exec():
    for u in ("trade-sim-trade@signal.service", "trade-sim-trade@buy_fill.service",
              "trade-sim-trade@sell_order.service", "trade-sim-trade@settle.service",
              "trade-nextday-exec@place.service", "trade-nextday-exec@summary.service"):
        assert cfu_mod._is_trading_chain_unit(u), u


def test_is_trading_chain_unit_false_for_monitoring():
    for u in ("trade-overfit-monitor.service", "trade-r2-consistency.service",
              "trade-schedule-monitor.service", "trade-cloud-unit-patrol.service"):
        assert not cfu_mod._is_trading_chain_unit(u), u


def test_stage_extraction():
    assert cfu_mod._sim_stage_of("trade-sim-trade@signal.service") == "signal"
    assert cfu_mod._sim_stage_of("trade-sim-trade@buy_fill.service") == "buy_fill"
    assert cfu_mod._sim_stage_of("trade-overfit-monitor.service") == ""
    assert cfu_mod._exec_stage_of("trade-nextday-exec@place.service") == "place"
    assert cfu_mod._exec_stage_of("trade-sim-trade@signal.service") == ""


def test_read_plan_nonempty(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_ONE)
    p = cfu_mod._read_plan(tmp_path)
    assert p and p["empty"] is False and p["codes"] == ["159059"]
    assert p["buy_date"] == "20261223" and p["date"] == "20261222"


def test_read_plan_real_empty_shape(tmp_path):
    """F1 核心: 真实空计划形态(empty:true、无 plan 键)必须识别为空, 不回退 steps。"""
    _plant(tmp_path, "nextday_plan.json", PLAN_EMPTY)
    _plant(tmp_path, "auto_trade_steps.json", STEPS_HIST)  # 有历史 buy 行也不得被读
    p = cfu_mod._read_plan(tmp_path)
    assert p and p["empty"] is True and p["codes"] == []
    assert p["reason"] == "not_in_universe"


def test_read_plan_legacy_empty_list(tmp_path):
    """旧格式 plan:[] 且无 empty 键 → 仍判空(与 check_sim_plan_streak 同口径)。"""
    _plant(tmp_path, "nextday_plan.json", json.dumps({"date": "20261222", "plan": []}))
    p = cfu_mod._read_plan(tmp_path)
    assert p and p["empty"] is True and p["codes"] == []


def test_read_plan_missing_falls_back_to_steps(tmp_path):
    """计划文件缺失 → 回退 auto_trade_steps(取最新 date 的 buy 行)。"""
    _plant(tmp_path, "auto_trade_steps.json", json.dumps({
        "steps": [{"date": "20261220", "action": "buy", "etf_code": "OLD001"},
                  {"date": "20261223", "action": "buy", "etf_code": "159059"},
                  {"date": "20261223", "action": "sell", "etf_code": "X"}]}, ensure_ascii=False))
    p = cfu_mod._read_plan(tmp_path)
    assert p and p["codes"] == ["159059"]


def test_read_plan_fully_unreadable_is_none(tmp_path):
    assert cfu_mod._read_plan(tmp_path) is None


def test_plan_phase_tomorrow_today_expired():
    plan = {"buy_date": "20261223", "date": "20261222"}
    assert cfu_mod._plan_phase(plan, "20261222") == "tomorrow"
    assert cfu_mod._plan_phase(plan, "20261223") == "today"
    assert cfu_mod._plan_phase(plan, "20261224") == "expired"
    assert cfu_mod._plan_phase(None, "20261224") == "unknown"
    assert cfu_mod._plan_phase({"buy_date": "", "date": ""}, "20261224") == "unknown"


def test_business_line_signal_tomorrow_uses_codes(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_ONE)
    plan = cfu_mod._read_plan(tmp_path)
    line = cfu_mod._business_impact_line("trade-sim-trade@signal.service", plan, "tomorrow")
    assert "明日仿真计划 1 只(159059)未定格" in line and "预计零成交" in line


def test_business_line_signal_empty_uses_reason(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_EMPTY)
    plan = cfu_mod._read_plan(tmp_path)
    line = cfu_mod._business_impact_line("trade-sim-trade@signal.service", plan, "tomorrow")
    # 人话优先 empty_detail(带计数), 不再裸英文 reason
    assert "明日计划为空(" in line and "零成交属预期" in line
    assert "not_in_universe" not in line and "未入样 5" in line
    assert "159363" not in line


def test_empty_reason_text_cn_mapping():
    from datetime import datetime  # noqa: F401
    # 无 detail → CN 枚举
    p = {"empty": True, "reason": "not_in_universe", "detail": ""}
    assert "未进入买入计划" in cfu_mod._empty_reason_text(p)
    # detail 优先
    p2 = {"empty": True, "reason": "not_in_universe", "detail": "未入样 5"}
    assert cfu_mod._empty_reason_text(p2) == "未入样 5"
    # 未知 reason → 原样
    p3 = {"empty": True, "reason": "weird_x", "detail": ""}
    assert cfu_mod._empty_reason_text(p3) == "weird_x"


def test_business_line_signal_expired(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_ONE)
    plan = cfu_mod._read_plan(tmp_path)
    line = cfu_mod._business_impact_line("trade-sim-trade@signal.service", plan, "expired")
    assert "计划已过期" in line and "无待执行仿真买入" in line
    assert "明日" not in line


def test_business_line_stages(tmp_path):
    line_bf = cfu_mod._business_impact_line("trade-sim-trade@buy_fill.service", None, "unknown")
    assert "buy_fill" in line_bf and "零成交" in line_bf
    line_so = cfu_mod._business_impact_line("trade-sim-trade@sell_order.service", None, "unknown")
    assert "sell_order" in line_so and "卖出" in line_so
    line_st = cfu_mod._business_impact_line("trade-sim-trade@settle.service", None, "unknown")
    assert "settle" in line_st and "结算" in line_st


def test_business_line_exec_per_stage(tmp_path):
    """F3: 真实链按 stage 给业务后果, 不一刀切。"""
    place = cfu_mod._business_impact_line("trade-nextday-exec@place.service", None, "unknown")
    assert "真实交易链 place" in place and "挂单未提交" in place
    sell = cfu_mod._business_impact_line("trade-nextday-exec@sell.service", None, "unknown")
    assert "到期卖出未执行" in sell
    summary = cfu_mod._business_impact_line("trade-nextday-exec@summary.service", None, "unknown")
    assert "当日汇总未生成" in summary


def test_trading_chain_notification_empty_no_history(tmp_path):
    """F1 纯函数: 空计划 → 标题/正文不含任何历史 etf_code。"""
    _plant(tmp_path, "nextday_plan.json", PLAN_EMPTY)
    _plant(tmp_path, "auto_trade_steps.json", STEPS_HIST)
    clause, lines = cfu_mod._trading_chain_notification(
        tmp_path, ["trade-sim-trade@signal.service"], datetime(2026, 12, 22, 22, 45))
    assert "计划为空" in clause and "零成交属预期" in clause
    assert all("159363" not in x for x in lines) and "159363" not in clause


# ── F4 崩溃安全(映射失败绝不丢告警) ──
def test_read_plan_malformed_element_no_crash(tmp_path):
    """F4: plan[0] 非 dict 时不得 AttributeError; 仍取到可用 code。"""
    _plant(tmp_path, "nextday_plan.json", json.dumps({
        "date": "20261222", "next_trading_day": "20261223",
        "plan": ["not-a-dict", {"etf_code": "159059", "buy_date": "20261223"}]}))
    p = cfu_mod._read_plan(tmp_path)  # 不崩即通过
    assert p["codes"] == ["159059"]


def test_read_plan_bad_json_falls_back_to_steps(tmp_path):
    """F4: 计划文件是坏 JSON → 回退 steps。"""
    _plant(tmp_path, "nextday_plan.json", "{ this is not json")
    _plant(tmp_path, "auto_trade_steps.json", json.dumps({
        "steps": [{"date": "20261223", "action": "buy", "etf_code": "159059"}]},
        ensure_ascii=False))
    p = cfu_mod._read_plan(tmp_path)
    assert p and p["codes"] == ["159059"] and p["source"] == "steps"


def test_read_plan_nonbool_empty(tmp_path):
    """F4: empty 非布尔值(字符串/数值)不崩, 真值按空计划处理。"""
    _plant(tmp_path, "nextday_plan.json", json.dumps(
        {"date": "20261222", "next_trading_day": "20261223", "empty": "true"}))
    p = cfu_mod._read_plan(tmp_path)
    assert p and p["empty"] is True and p["codes"] == []
    _plant(tmp_path, "nextday_plan.json", json.dumps(
        {"date": "20261222", "next_trading_day": "20261223", "empty": 1}))
    p2 = cfu_mod._read_plan(tmp_path)
    assert p2 and p2["empty"] is True


def test_trading_chain_notification_mapping_failure_fallback(tmp_path, monkeypatch):
    """F4 核心: 业务映射任何异常 → 保守兜底([交易链]+unit 名), 不向上抛(绝不丢告警)。"""
    def _boom(_repo):
        raise RuntimeError("simulated mapping crash")
    monkeypatch.setattr(cfu_mod, "_read_plan", _boom)
    clause, lines = cfu_mod._trading_chain_notification(
        tmp_path, ["trade-sim-trade@signal.service"], datetime(2026, 12, 22, 22, 45))
    assert "交易链故障" in clause and "业务映射失败" in clause
    assert "trade-sim-trade@signal.service" in clause
    assert len(lines) == 1 and "trade-sim-trade@signal.service" in lines[0]


def test_evidence_malformed_plan_e2e_still_alerts(tmp_path):
    """F4 e2e: 畸形 plan 元素不得令进程崩溃(崩溃=rc1 且无 SUBJECT → 告警被吞)。"""
    _plant(tmp_path, "nextday_plan.json", json.dumps({
        "date": "20261222", "next_trading_day": "20261223",
        "plan": ["bad", [1, 2], {"etf_code": "159059", "buy_date": "20261223"}]}))
    r = _run_cfu(tmp_path, failed_text=(
        "trade-sim-trade@signal.service loaded failed failed sim signal\n"),
        now="2026-12-22T22:45:00")
    assert "Traceback" not in r.stderr, r.stderr
    assert "SUBJECT:" in r.stderr, "畸形 plan 仍须产出告警主题(不得崩溃吞掉)"
    assert "[交易链]" in (r.stdout + r.stderr)


# ══════════════════════════════════════════════════════════════════
# 证据用例① signal 失败 + 真实计划 → 业务映射(告警时点=生成当晚)
# ══════════════════════════════════════════════════════════════════
def test_evidence1_signal_business_mapping(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_ONE)
    r = _run_cfu(tmp_path, failed_text=(
        "trade-sim-trade@signal.service loaded failed failed sim signal\n"),
        now="2026-12-22T22:45:00")
    combined = r.stdout + r.stderr
    assert r.returncode == 1, combined
    for tok in ("[交易链]", "1 只", "159059", "预计零成交"):
        assert tok in combined, tok
    assert "dry-run: 未真发通知" in r.stderr
    fl = _fail_line(r.stdout)
    assert fl and "trade-sim-trade@signal.service" in fl[0]
    assert "[交易链]" not in fl[0] and "159059" not in fl[0], "观测行(去重材料)不得含业务文案"


# ══════════════════════════════════════════════════════════════════
# 证据用例② 监控类 unit 失败 → 保持原话术, 不归交易链
# ══════════════════════════════════════════════════════════════════
def test_evidence2_overfit_not_trading_chain(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_ONE)  # plan 非空也不应把监控类当交易链
    r = _run_cfu(tmp_path, failed_text=(
        "trade-overfit-monitor.service loaded failed failed overfit\n"),
        now="2026-12-24T15:30:00")
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    assert "[交易链]" not in combined, "监控类失败不得用交易链主题"
    assert "云上 unit 巡检发现异常" in combined
    # F5: 纯监控类正文保持原话术(逐字同旧版)
    assert "failed unit(运行过但失败)" in combined
    assert "trade-overfit-monitor.service" in combined


# ══════════════════════════════════════════════════════════════════
# 证据用例③ 计划数据不可读 → 如实降级
# ══════════════════════════════════════════════════════════════════
def test_evidence3_plan_unreadable_degrades(tmp_path):
    r = _run_cfu(tmp_path, failed_text=(
        "trade-sim-trade@signal.service loaded failed failed sim signal\n"),
        now="2026-12-22T22:45:00")
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    assert "[交易链]" in combined
    assert "计划数据不可读" in combined
    assert "159059" not in combined


# ══════════════════════════════════════════════════════════════════
# F1 端到端: 真实空计划形态 + steps 历史 ≠ 误报历史 etf_code
# ══════════════════════════════════════════════════════════════════
def test_f1_real_empty_plan_no_history_codes(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_EMPTY)
    _plant(tmp_path, "auto_trade_steps.json", STEPS_HIST)
    r = _run_cfu(tmp_path, failed_text=(
        "trade-sim-trade@signal.service loaded failed failed sim signal\n"),
        now="2026-12-22T22:45:00")
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    assert "[交易链]" in combined
    assert "计划为空" in combined and "零成交属预期" in combined
    assert "159363" not in combined, "空计划绝不回退 steps 报历史 etf_code"
    assert "1 只" not in combined
    assert "not_in_universe" not in combined, "裸英文 reason 应换中文/明细"


# ══════════════════════════════════════════════════════════════════
# F2 端到端: 陈旧计划(过 buy 执行日) → 计划已过期, 不再「明日 1 只」
# ══════════════════════════════════════════════════════════════════
def test_f2_stale_plan_expired(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_ONE)  # date 2026-12-22, buy 2026-12-23
    r = _run_cfu(tmp_path, failed_text=(
        "trade-sim-trade@signal.service loaded failed failed sim signal\n"),
        now="2026-12-24T10:00:00")  # 已过 buy 执行日
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    assert "[交易链]" in combined
    assert "计划已过期" in combined
    assert "明日 1 只" not in combined


# ══════════════════════════════════════════════════════════════════
# 交易链 + 监控类同时失败 → 单封内分段、观测不变
# ══════════════════════════════════════════════════════════════════
def test_both_trading_and_monitor_split(tmp_path):
    _plant(tmp_path, "nextday_plan.json", PLAN_ONE)
    r = _run_cfu(tmp_path, failed_text=(
        "trade-overfit-monitor.service loaded failed failed overfit\n"
        "trade-sim-trade@signal.service loaded failed failed sim\n"),
        now="2026-12-22T22:45:00")
    combined = r.stdout + r.stderr
    assert r.returncode == 1
    assert "[交易链]" in combined
    assert "交易链故障" in combined
    assert "监控类 unit 故障" in combined
    assert "159059" in combined and "trade-overfit-monitor.service" in combined
    fl = _fail_line(r.stdout)
    assert fl and "(1 项)" in fl[0]
    assert "trade-sim-trade@signal.service" in fl[0]
    assert "trade-overfit-monitor.service" in fl[0]
    assert "[交易链]" not in fl[0]
