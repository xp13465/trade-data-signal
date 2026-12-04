"""D2 样本外衰减符号修正(2026-12-04) — 纯函数断言, 不碰生产 I/O / 网络 / 通知。

背景: 复核报告 /tmp/research-d2-sign-20261204.md 结论 = 旧式 `(te_wr - tr_wr) / tr_wr`
把"检验更好"判高风险, 方向反了。本文件锁死修正后口径:
  drop = (调参窗口胜率 - 检验窗口胜率) / 调参窗口胜率(正=检验更差=衰减)
  阈值映射: >20%→90 / 10%-20%→60 / <10%→20(恰 20% 归 60, 恰 10% 归 20)
检验年口径保持"最后一个有数据年份"(2026 为 YTD 未完整年), 不在本次改动里换完整年。

变异测试钩子: 环境变量 OVERFIT_MONITOR_SRC 可指向改坏后的临时副本, 用于验证本套件能抓出
旧式符号回退(见任务报告"变异证据")。默认指向仓库真实源码。
"""
import ast
import math
import os
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = Path(os.environ.get("OVERFIT_MONITOR_SRC") or ROOT / "scripts/overfit_monitor.py")
NAMES = {"_win", "calc_d2_oos"}
CONSTANTS = {"AFG_MODES"}


def _load(src=SRC):
    source = src.read_text(encoding="utf-8")
    nodes = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef) and node.name in NAMES:
            nodes.append(node)
        if isinstance(node, ast.Assign):
            ids = {n.id for target in node.targets for n in ast.walk(target) if isinstance(n, ast.Name)}
            if ids & CONSTANTS:
                ast.literal_eval(node.value)
                nodes.append(node)
    ns = {"math": math, "defaultdict": defaultdict}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(src), "exec"), ns)
    return ns


NS = _load()

TRAIN_YEARS = ["2016", "2017", "2018", "2019", "2020"]


def _trades(spec):
    """spec: {year: (n, wins)} → {date: [trade...]}, 每年一个信号日。"""
    out = {}
    for year, (n, wins) in spec.items():
        out[f"{year}0105"] = [
            {"mode": "G", "return_pct": 1.0 if i < wins else -1.0} for i in range(n)
        ]
    return out


def _spec(train_n, train_wins, test_n, test_wins):
    spec = {y: (train_n, train_wins) for y in TRAIN_YEARS}
    spec["2021"] = (test_n, test_wins)
    return spec


def test_decay_direction_test_worse_is_high_risk():
    """训练 60% / 检验 40% → drop≈33.3% → 90(旧实现会返回 20)。"""
    detail = {}
    assert NS["calc_d2_oos"](_trades(_spec(20, 12, 20, 8)), detail=detail) == 90
    assert detail["train_n"] == 100 and detail["test_n"] == 20
    assert detail["train_win"] == 60 and detail["test_win"] == 8
    assert detail["train_wr"] == 0.6 and detail["test_wr"] == 0.4
    assert abs(detail["drop"] - 1 / 3) < 1e-6
    assert detail["train_years"] == TRAIN_YEARS and detail["test_year"] == "2021"


def test_decay_direction_test_better_is_low_risk():
    """训练 60% / 检验 70% → drop≈-16.7% → 20(旧实现会返回 90)。"""
    detail = {}
    assert NS["calc_d2_oos"](_trades(_spec(20, 12, 20, 14)), detail=detail) == 20
    assert detail["drop"] < 0


def test_mild_drop_is_watch():
    """训练 60% / 检验 50% → drop≈16.7% → 60。"""
    assert NS["calc_d2_oos"](_trades(_spec(20, 12, 20, 10))) == 60


def test_exact_20_percent_boundary_maps_to_60():
    """恰 20%: 训练 5/8=62.5%、检验 4/8=50% → drop 恰 0.2, 按 `>` 约定归 60。"""
    detail = {}
    assert NS["calc_d2_oos"](_trades(_spec(8, 5, 8, 4)), detail=detail) == 60
    assert detail["drop"] == 0.2


def test_exact_10_percent_boundary_maps_to_20():
    """恰 10%: 训练 10/16=62.5%、检验 9/16=56.25% → drop 恰 0.1, 按 `>` 约定归 20。"""
    detail = {}
    assert NS["calc_d2_oos"](_trades(_spec(16, 10, 16, 9)), detail=detail) == 20
    assert detail["drop"] == 0.1


def test_insufficient_years_returns_none():
    """年份不足: 总年份 <5 → None; 恰 5 年时检验年前不足 5 个调参年 → None。"""
    four = {(y, 10, 6) for y in TRAIN_YEARS[:4]}
    assert NS["calc_d2_oos"](_trades({y: (n, w) for y, n, w in four})) is None
    five = {y: (10, 6) for y in TRAIN_YEARS[:4]}
    five["2020"] = (10, 6)
    assert NS["calc_d2_oos"](_trades(five)) is None


def test_missing_or_non_afg_samples_returns_none():
    """无样本 / 只有非 A/F/G 模式 → 不计入年度胜率。"""
    assert NS["calc_d2_oos"]({}) is None
    spec = {y: (10, 6) for y in TRAIN_YEARS}
    spec["2021"] = (10, 2)
    trades = _trades(spec)
    for date, rows in trades.items():
        for row in rows:
            row["mode"] = "B"  # 非 A/F/G
    assert NS["calc_d2_oos"](trades) is None


def test_last_year_is_test_year_ytd_caliber_kept():
    """检验年 = 最后有数据年份(2021 模拟 YTD 未完整年), 不是"最后完整年"。"""
    spec = {y: (20, 12) for y in TRAIN_YEARS}
    spec["2021"] = (4, 1)  # 样本很少但仍是最后一年 → 仍参与检验
    detail = {}
    assert NS["calc_d2_oos"](_trades(spec), detail=detail) == 90
    assert detail["test_year"] == "2021" and detail["test_n"] == 4


def test_detail_absent_by_default():
    """不传 detail 时保持纯返回值, 不产生副作用。"""
    assert NS["calc_d2_oos"](_trades(_spec(20, 12, 20, 8))) == 90


def test_source_uses_corrected_formula():
    """源码形状守卫: 修正式在、旧式不在(防未来改回)。"""
    source = SRC.read_text(encoding="utf-8")
    assert "drop = (tr_wr - te_wr) / tr_wr" in source
    assert "decay = (te_wr - tr_wr) / tr_wr" not in source