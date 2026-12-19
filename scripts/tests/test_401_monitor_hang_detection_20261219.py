# -*- coding: utf-8 -*-
"""#401 分时链 23h 僵死治本 — C 层监控补盲自测(2026-12-19)。

背景(RCA docs/ops/intraday-hang-rca-20261219.md)
  · 2026-12-17 14:15 intraday 链同花顺概念源假死挂死 23h: systemd TimeoutStartSec=0
    永不杀 ⇒ ActiveState 恒 active; 九监控通道逐一盘点**无一查运行时长**;
    且 :2441 旧 stale 分支判词「任务实际已结束」把它当陈旧起点静默放过。
  · C 层修复三件:
      C1 _unit_alert_events 新增 hang 事件(ActiveState=active 且 now-ActiveEnterTimestamp
         > per-unit 阈值 ⇒ SEVERE; 长任务在豁免表)。
      C2 stale 分支消音器变探测器(_stale_hang_event 纯函数: stats 侧 >6h 无结束行
         + systemd 侧仍 active ⇒ 真挂死 SEVERE)。
      C3 D 聚合(_missed_chain_count 纯函数 + 接线: 同任务当日 missed>=3 ⇒ 聚合升级)。

命名空间构建(与 test_monitor_missed_run_20261026 同范式): 从 schedule_monitor.sh 真实
heredoc AST 抽取目标函数与常量(不复制第二份实现), 一个常量都不在测试里手写。
零外发: 全静态, 不起子进程不触通知链(§18 L48); 时间全用注入的 FIXED_NOW(L51)。
"""
from __future__ import annotations

import ast
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MONITOR = Path(os.environ.get("MONITOR_TEST_MONITOR") or ROOT / "scripts" / "schedule_monitor.sh")
TAG = "PYEOF"

FIXED_NOW = datetime(2026, 12, 19, 15, 30, 0)  # 冻结运行时刻(L51: 不读真实今天)

FUNC_TARGETS = [
    "_unit_short_name", "_truth_source", "_row_failure_ts",
    "_stats_failure_fresh", "_stats_failure_alertable",
    "_stale_hang_event", "_missed_chain_count", "_unit_alert_events",
]
CONST_TARGETS = ["UNIT_HANG_DEFAULT_SEC", "UNIT_HANG_THRESHOLDS", "UNIT_HANG_EXEMPT",
                 "_MISSED_CHAIN_THRESHOLD", "STATS_FRESH_WINDOW"]


def _heredoc_src(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if "<<'PYEOF'" in ln)
    end = next(i for i, ln in enumerate(lines) if i > start and ln.strip() == TAG)
    return "\n".join(lines[start + 1:end]) + "\n"


@pytest.fixture(scope="module")
def ns():
    """AST 抽真实源码的目标函数+常量 → 命名空间(纯定义, 无副作用语句)。"""
    tree = ast.parse(_heredoc_src(MONITOR))
    body = []
    got_funcs, got_consts = [], []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in FUNC_TARGETS:
            body.append(node)
            got_funcs.append(node.name)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in CONST_TARGETS:
            body.append(node)
            got_consts.append(node.targets[0].id)
    missing = set(FUNC_TARGETS) - set(got_funcs)
    assert not missing, f"源码缺函数(被改名?): {sorted(missing)}"
    missing_c = set(CONST_TARGETS) - set(got_consts)
    assert not missing_c, f"源码缺常量(被改名?): {sorted(missing_c)}"
    _ns = {
        "__name__": "__hang401__",
        "datetime": datetime, "timedelta": timedelta,
        "ut": None,  # timer_health 分支跳过(本测试不测 missed kind)
    }
    mod = ast.Module(body=body, type_ignores=[])
    exec(compile(ast.fix_missing_locations(mod), "<sm-401-extract>", "exec"), _ns)  # noqa: S102
    return _ns


def _mk_state(active_state=None, active_enter=None, **kw):
    st = {"code": kw.get("code"), "source": kw.get("source", "systemd"),
          "result": kw.get("result"), "active_state": active_state,
          "active_enter": active_enter, "next_elapse": kw.get("next_elapse")}
    return st


# ─────────────────────────────────────────────── C1: hang 事件
def test_c1_hang_event_emitted(ns):
    """intraday active 2000s > 1800s ⇒ 产出 hang 事件(key 带 task)。"""
    reg = [{"unit": "trade-intraday-snapshot.service", "task": "intraday_snapshot"}]
    states = {"trade-intraday-snapshot.service": _mk_state(
        active_state="active", active_enter=FIXED_NOW - timedelta(seconds=2000))}
    evs = [e for e in ns["_unit_alert_events"](reg, states, {}, FIXED_NOW) if e["kind"] == "hang"]
    assert len(evs) == 1
    e = evs[0]
    assert e["task"] == "intraday_snapshot"
    assert e["key"] == "intraday_snapshot|unit_hang"
    assert "疑似挂死" in e["msg"]
    assert "1800" in e["keyword"]


def test_c1_normal_running_no_event(ns):
    """intraday active 500s < 1800s(正常盘中轮)⇒ 不误报。"""
    reg = [{"unit": "trade-intraday-snapshot.service", "task": "intraday_snapshot"}]
    states = {"trade-intraday-snapshot.service": _mk_state(
        active_state="active", active_enter=FIXED_NOW - timedelta(seconds=500))}
    evs = [e for e in ns["_unit_alert_events"](reg, states, {}, FIXED_NOW) if e["kind"] == "hang"]
    assert evs == []


def test_c1_exempt_tasks_never_event(ns):
    """豁免表任务(update_all/turnover 等长任务)再久也不由本通道报。"""
    for task, unit in [
        ("update_all", "trade-update-all.service"),
        ("turnover_backfill", "trade-turnover-backfill.service"),
        ("etf_national_team", "trade-etf-national-team.service"),
        ("public_fund_full", "trade-public-fund-full.service"),
        ("fof_nav_backfill", "trade-fof-nav-backfill.service"),
    ]:
        reg = [{"unit": unit, "task": task}]
        states = {unit: _mk_state(active_state="active",
                                  active_enter=FIXED_NOW - timedelta(seconds=99999))}
        evs = [e for e in ns["_unit_alert_events"](reg, states, {}, FIXED_NOW)
               if e["kind"] == "hang"]
        assert evs == [], f"{task} 不该由 hang 通道报(豁免表): {evs}"


def test_c1_override_thresholds(ns):
    """backfill_evening 4500s / us_stock_morning 2400s 显式档生效。"""
    # backfill_evening 3000s < 4500s ⇒ 不报(实测 max 2604s 不误报)
    reg = [{"unit": "trade-backfill-evening.service", "task": "backfill_evening"}]
    states = {"trade-backfill-evening.service": _mk_state(
        active_state="active", active_enter=FIXED_NOW - timedelta(seconds=3000))}
    assert [e for e in ns["_unit_alert_events"](reg, states, {}, FIXED_NOW)
            if e["kind"] == "hang"] == []
    # 5000s > 4500s ⇒ 报
    states["trade-backfill-evening.service"] = _mk_state(
        active_state="active", active_enter=FIXED_NOW - timedelta(seconds=5000))
    assert len([e for e in ns["_unit_alert_events"](reg, states, {}, FIXED_NOW)
                if e["kind"] == "hang"]) == 1
    # us_stock_morning 2400s 档
    reg2 = [{"unit": "trade-us-stock-morning.service", "task": "us_stock_morning"}]
    st2 = {"trade-us-stock-morning.service": _mk_state(
        active_state="active", active_enter=FIXED_NOW - timedelta(seconds=2500))}
    assert len([e for e in ns["_unit_alert_events"](reg2, st2, {}, FIXED_NOW)
                if e["kind"] == "hang"]) == 1


def test_c1_no_active_enter_no_guess(ns):
    """active_enter 缺失(重启属性清空/读取失败)⇒ 不判(交由 missed 等其他通道)。"""
    reg = [{"unit": "trade-intraday-snapshot.service", "task": "intraday_snapshot"}]
    states = {"trade-intraday-snapshot.service": _mk_state(active_state="active",
                                                           active_enter=None)}
    assert [e for e in ns["_unit_alert_events"](reg, states, {}, FIXED_NOW)
            if e["kind"] == "hang"] == []


def test_c1_inactive_no_event(ns):
    """inactive(正常结束态)⇒ 不报。"""
    reg = [{"unit": "trade-intraday-snapshot.service", "task": "intraday_snapshot"}]
    states = {"trade-intraday-snapshot.service": _mk_state(
        active_state="inactive", active_enter=FIXED_NOW - timedelta(seconds=99999))}
    assert [e for e in ns["_unit_alert_events"](reg, states, {}, FIXED_NOW)
            if e["kind"] == "hang"] == []


# ─────────────────────────────────────────────── C2: stale 交叉真值
def test_c2_stale_hang_event_active_unit(ns):
    """stats 侧陈旧起点 + systemd 侧仍 active ⇒ 真挂死事件(key 含 task)。"""
    ev = ns["_stale_hang_event"](
        "intraday_snapshot", {"last_run": "2026-12-19 08:00"},
        {"trade-intraday-snapshot.service": {"active_state": "active"}},
        {"intraday_snapshot": "trade-intraday-snapshot.service"})
    assert ev is not None
    assert ev["key"] == "intraday_snapshot|unit_hang_stale"
    assert "active" in ev["active_state"]


def test_c2_stale_no_event_inactive_unit(ns):
    """unit 已 inactive ⇒ None(陈旧起点旧语义, 不告警)。"""
    ev = ns["_stale_hang_event"](
        "intraday_snapshot", {"last_run": "2026-12-19 08:00"},
        {"trade-intraday-snapshot.service": {"active_state": "inactive"}},
        {"intraday_snapshot": "trade-intraday-snapshot.service"})
    assert ev is None


def test_c2_stale_no_event_unknown_unit(ns):
    """unit 映射不到/读不到(UNIT_STATES 空)⇒ None(不猜, 不告警)。"""
    assert ns["_stale_hang_event"]("nope", {}, {}, {}) is None
    assert ns["_stale_hang_event"]("nope", {},
                                   {"trade-x.service": {"active_state": "active"}},
                                   {}) is None


# ─────────────────────────────────────────────── C3: missed 聚合计数
def test_c3_missed_chain_count_today_only(ns):
    """只数当日 pending/active 槽位; 昨日/已恢复不计。"""
    st = {
        "missed|intraday_snapshot|09:35|2026-12-19": {"status": "active"},
        "missed|intraday_snapshot|09:45|2026-12-19": {"status": "pending"},
        "missed|intraday_snapshot|09:55|2026-12-19": {"status": "active"},
        "missed|intraday_snapshot|10:05|2026-12-19": {"status": "recovered"},  # 不计
        "missed|intraday_snapshot|09:35|2026-12-18": {"status": "active"},   # 昨日不计
        "missed|other_task|09:35|2026-12-19": {"status": "active"},          # 他任务不计
    }
    assert ns["_missed_chain_count"]("intraday_snapshot", st, "2026-12-19") == 3
    # 达阈值 3(接线层 _MISSED_CHAIN_THRESHOLD=3, 常量从真源码抽)
    assert ns["_MISSED_CHAIN_THRESHOLD"] == 3


def test_c3_missed_chain_count_two_not_enough(ns):
    """2 槽(单槽+连续 2 轮自愈场景)不触发聚合。"""
    st = {
        "missed|intraday_snapshot|09:35|2026-12-19": {"status": "active"},
        "missed|intraday_snapshot|09:45|2026-12-19": {"status": "pending"},
    }
    assert ns["_missed_chain_count"]("intraday_snapshot", st, "2026-12-19") == 2


# ─────────────────────────────────────────────── 源码形状守卫(防回退, L52 类)
def test_source_shape_guards():
    """接线层字面量必须存在: 恢复循环覆盖 missed_chain、stale 分支调用纯函数、
    UNIT_REGISTRY 段构建 _TASK_TO_UNIT、hang 事件接线。"""
    src = _heredoc_src(MONITOR)
    # D 聚合接线 + 恢复分支扩展
    assert "_missed_chain_count(_tk_mc, alert_state, _today_str_mc)" in src
    assert '_key.startswith("missed|") or "|missed_chain|" in _key' in src
    # stale 分支接线纯函数
    assert "_stale_hang_event(_dur_task, s, UNIT_STATES, _TASK_TO_UNIT)" in src
    # task→unit 映射
    assert "_TASK_TO_UNIT = {r.get(\"task\"): r.get(\"unit\")" in src
    # hang 事件(在 _unit_alert_events 内)
    assert '"kind": "hang"' in src
    assert 'f"{task}|unit_hang"' in src
    # 纯函数定义在模块级调用(聚合块 800 行)之前 —— 定义后置必红(2026-10-26 事故同款)
    lines = src.splitlines()
    def_line = next(i for i, ln in enumerate(lines)
                    if ln.startswith("def _missed_chain_count"))
    call_line = next(i for i, ln in enumerate(lines)
                     if "_missed_chain_count(_tk_mc" in ln)
    assert def_line < call_line, \
        "_missed_chain_count 定义必须在聚合块调用之前(常量/函数后置=运行时 NameError)"
