#!/usr/bin/env python3
"""checker 20/21/22 业务数据巡逻注册形状守卫(2026-12-24 P0,F1 审查建议)。

依据:docs/ops/data-patrol-inventory-20261224.md §4.1;同日独立审查 F1 ——
三 checker 已在 run() 注册,但全仓无测试引用这三个函数名 ⇒ 未来重构删注册仍 self-test
绿、生产静默不跑(L52 家族「实现了没接线」)。

参照 `scripts/tests/test_trade_calendar_2027_20261223.py::test_e4_registered_in_run` 范式:
①三函数定义必须在源文;②`findings += <fn>(repo, today)` 必须出现在 run() 注册段。
删任一注册行 → 本测试必红(判别力锚点)。
"""
from __future__ import annotations

from pathlib import Path

# 本文件:scripts/tests/test_data_patrol_p0_20261224.py → parents[0]=tests [1]=scripts [2]=仓根
ROOT = Path(__file__).absolute().parent.parent.parent
SRC_PATH = ROOT / "scripts" / "check_data_gap_alerts.py"

_CHECKERS = ("check_volume_floors", "check_homepage_core", "check_cross_product_dates")


def _src() -> str:
    return SRC_PATH.read_text(encoding="utf-8")


def test_patrol_checkers_defined():
    src = _src()
    for name in _CHECKERS:
        assert f"def {name}(repo: Path, today: datetime)" in src, f"缺函数定义: {name}"


def test_patrol_checkers_registered_in_run():
    """run() 注册段必须含三 checker —— 删注册 = 自测绿但生产静默不跑(L52)。"""
    src = _src()
    run_block = src[src.index("def run(repo: Path"):src.index("def run_deploy_gate")]
    for name in _CHECKERS:
        assert f"findings += {name}(repo, today)" in run_block, \
            f"run() 未注册 {name}(删注册 = 生产静默不跑)"


def test_patrol_checkers_no_notify_dedup_key():
    """设计(登记表 §2.8):三 checker 走 run_alerts 每日一发+恢复, 不自传 notify dedup-key。"""
    src = _src()
    i = src.index("def _median_counts")
    j = src.index("# ── 出口", i)
    seg = src[i:j]
    assert "dedup-key" not in seg and "dedup_key" not in seg, \
        "巡逻 checker 不得自走 dedup-key 抑制通道(应走 run_alerts 每日一发+恢复)"
