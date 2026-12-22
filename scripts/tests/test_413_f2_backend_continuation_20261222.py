# -*- coding: utf-8 -*-
"""#413 F2(2026-12-22 审查返修) 后端 S06 超覆盖兜底=快照最新口径延续 机检。

为什么必须有
  · 审查判 §23.3 漏项: 前端(common.js)已改延续, 但后端仿真执行链超覆盖仍返 off_base(new14)
    —— 快照重生失败/延迟日(12-21 即真实实例)前端 a9 延续 vs 后端 new14 兜底 = 两套口径复发,
    分叉方向翻转成「后端错」。用户拍板「无论什么场景统一固化」, 后端属 #413 目标内。
  · 改动点: scripts/kelly_posrating.py S06Resolver(超覆盖分支走 _continuation_base 三级退化链,
    与前端 _tdsS06ContinuationBaseId 同构); scripts/sim_trade_trigger.py s06_mode_for(超覆盖
    分消费 S06Resolver); scripts/nextday_plan_generator.py 经 S06Resolver 自动跟随。

覆盖
  ① S06Resolver: 超覆盖延续 current.mode(12-21 病灶复现: 快照 12-18 版+信号日 12-21 = a9, 与前端
     A1 用例对齐)/legacy new15 延续/current 缺失→末行/双源未知→off_base fail-safe/
     覆盖期之前 off_base 旧行为(§23.7)/覆盖期内正常行与缺行 no_row 不回归。
  ② s06_mode_for(仿真执行链消费): 12-21 场景 mode=a9 + note=continuation/legacy new15/
     双源未知 off_base 兜底维持旧 note/覆盖期内正常行 note=None 不回归。
时敏说明(L51): 日期全部为合成快照 fixture 字段(12-18/12-21 病灶场景), 被测代码不取 today(),
     确定性跨天绿。
"""
import sys
from pathlib import Path

SCRIPTS = Path(__file__).absolute().parent.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import kelly_posrating as kp  # noqa: E402
import sim_trade_trigger as st  # noqa: E402


def _snap(current_mode="a9", last_mode="a9"):
    """12-21 病灶形态 fixture: 快照 12-18 版(coverage_end=20261218), 末行 20261218。"""
    return {
        "threshold": -3.5, "on_base": "a9", "off_base": "new14",
        "coverage_start": "20100201", "coverage_end": "20261218",
        "current": {"date": "20261218", "mode": current_mode, "since": "20261201"},
        "daily": [
            {"date": "20100201", "size_spread": 6.8, "premise": False,
             "effective_mode": "new14", "decision_date": None},
            {"date": "20261218", "size_spread": -4.1, "premise": True,
             "effective_mode": last_mode, "decision_date": "20261217"},
        ],
    }


# ---------- S06Resolver ----------

def test_resolver_oor_continuation_current_mode():
    """12-21 病灶复现: 超覆盖(20261221 > 20261218)返回 current.mode=a9, 不再 off_base=new14。"""
    ok, base, reason = kp.S06Resolver(_snap()).base_for_date("20261221")
    assert (ok, base, reason) == (True, "a9", "out_of_range_fallback")


def test_resolver_oor_legacy_continuation():
    """legacy 基座(current.mode=new15, 预设有键集)照用其键集延续。"""
    ok, base, reason = kp.S06Resolver(_snap(current_mode="new15", last_mode="new15")).base_for_date("20261221")
    assert (ok, base, reason) == (True, "new15", "out_of_range_fallback")


def test_resolver_oor_degrade_chain():
    """三级退化链: current 缺失→末行; 双源未知→off_base fail-safe(末级保留旧行为防坏数据)。"""
    ok, base, _ = kp.S06Resolver(_snap(current_mode=None, last_mode="a9")).base_for_date("20261221")
    assert (ok, base) == (True, "a9")
    ok, base, _ = kp.S06Resolver(_snap(current_mode="new99", last_mode="new99")).base_for_date("20261221")
    assert (ok, base) == (True, "new14")


def test_resolver_before_coverage_off_base_old_behavior():
    """覆盖期之前(2026 < coverage_start)维持 off_base 旧行为(§23.7 历史口径冻结)。"""
    ok, base, reason = kp.S06Resolver(_snap()).base_for_date("20090101")
    assert (ok, base, reason) == (True, "new14", "out_of_range_fallback")


def test_resolver_in_coverage_no_regression():
    """覆盖期内正常行 ok / 缺行 no_row fail-open, 不回归。"""
    r = kp.S06Resolver(_snap())
    assert r.base_for_date("20261218") == (True, "a9", "ok")
    assert r.base_for_date("20100601") == (False, None, "no_row")


def test_resolver_filters_oor_equal_last_row_keyset():
    """「外推键集 == 快照末行键集」: filters(超覆盖日) 与 filters(coverage_end) 逐键一致。"""
    r = kp.S06Resolver(_snap())
    f_oor, f_end = r.filters_for_date("20261221"), r.filters_for_date("20261218")
    assert f_oor and f_end and f_oor == f_end


# ---------- sim_trade_trigger.s06_mode_for(仿真执行链) ----------

def test_mode_for_oor_continuation_1221_case():
    """12-21 病灶场景: 仿真链 mode=a9(与前端同口径), note 标 continuation。"""
    info = st.s06_mode_for(_snap(), "20261221")
    assert info["mode"] == "a9"
    assert info["note"] == "s06_beyond_coverage_continuation"


def test_mode_for_oor_legacy_and_failsafe():
    """legacy new15 延续; 双源未知回落 off_base 且维持旧 note(消费方兼容)。"""
    assert st.s06_mode_for(_snap(current_mode="new15", last_mode="new15"), "20261221")["mode"] == "new15"
    info = st.s06_mode_for(_snap(current_mode="new99", last_mode="new99"), "20261221")
    assert info["mode"] == "new14" and info["note"] == "s06_beyond_coverage_off_base_fallback"


def test_mode_for_in_coverage_no_regression():
    """覆盖期内: 正常取最新行 effective_mode + note=None(旧行为不变)。"""
    info = st.s06_mode_for(_snap(), "20261218")
    assert info["mode"] == "a9" and info["note"] is None and info["decision_date"] == "20261217"


def test_mode_for_missing_doc():
    """快照缺失: s06_missing 旧行为不变。"""
    assert st.s06_mode_for(None, "20261221")["note"] == "s06_missing"
