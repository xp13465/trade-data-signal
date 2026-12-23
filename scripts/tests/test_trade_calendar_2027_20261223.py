# -*- coding: utf-8 -*-
"""交易日历 2027 断档根治 —— pytest 自验(2026-12-23, docs/ops/trade-calendar-fix-20261223.md)。

覆盖四件:
  E1 官方表推算 2027 交易日(国办发明电〔2026〕10号): 总数/首末/逐节假日边界日抽查
     (调休上班的周末不开市 = 与开市规则一致)。
  E2 extend_trade_calendar 追加语义: 只追加不删改既有日期、原子写、--verify 校验、
     重复跑幂等(已补的不再加)。
  E3 app/calendar.refresh_trade_dates 并集合并语义(根治核心): 缓存里已补的未来年份
     不被源返回(滞后、缺 2027)整文件覆盖洗掉; 源新增日期自然并入。
  E4 checker 19 check_trade_calendar_horizon 分级判定: ≥30 不报 / <30 warn /
     <10 severe; 日历缺失不判; key 分层。
  E5 sim_trade_trigger D+10 验收用例: 信号日 20261222(事故日)与未来信号日的
     D+10 卖出日可算且落在 2027 段(事故复现口径)。

时敏纪律(L51/memory tests-freeze-today-must-inject): today 全部显式注入固定
  datetime, 不依赖真实 today; 不替换标准库 date 类。
零外发铁律: 全用例纯只读判定, 不 import notify、不碰 run_alerts / run()。
"""
from __future__ import annotations

import ast
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))

ROOT = Path(__file__).absolute().parent.parent.parent
sys.path.insert(0, str(ROOT))  # app 包从仓根导入(勿把 app/ 本身压进 sys.path——
# 会以 app/calendar.py 顶替标准库 calendar, 污染后续用例的 pandas 导入, L56 家族)

import extend_trade_calendar as etc  # noqa: E402
import check_data_gap_alerts as cdg  # noqa: E402
import sim_trade_trigger as stg  # noqa: E402
from app import calendar as cal  # noqa: E402

TODAY = datetime(2026, 12, 23, 22, 35)  # 固定检查时点(事故次日 22:35 巡检口径)
_MIN_ASSERTIONS = 25  # 静态 _chk 调用数下限(运行时含循环体远多于此)
_N = [0]


def _chk(cond, msg=""):
    _N[0] += 1
    assert cond, msg


# ── E1 官方表推算 ──

def test_e1_2027_shape():
    d = etc.year_trading_days(2027)
    _chk(len(d) == 243, f"2027 交易日数期望 243, 实得 {len(d)}")
    _chk(d == sorted(d) and len(set(d)) == len(d), "必须升序去重")
    _chk(d[0] == "20270104" and d[-1] == "20271231", f"首末异常: {d[0]}..{d[-1]}")
    # 全部为周一~周五(2027 无周末开市, 调休上班周末不开市)
    from datetime import date as _date
    for s in d:
        dt = _date(int(s[:4]), int(s[4:6]), int(s[6:]))
        _chk(dt.weekday() < 5, f"{s} 是周末, 不应为交易日")


def test_e1_holiday_boundaries():
    d = set(etc.year_trading_days(2027))
    cases = {  # (日期, 是否交易日, 说明)
        "20270101": False, "20270104": True,   # 元旦 1/1(五)休; 1/4(一)开市
        "20270131": False,                    # 春节调休上班(周日), 股市不开市
        "20270205": False, "20270212": False, "20270215": True,  # 春节 2/5-2/13; 2/15(一)开市
        "20270405": False, "20270406": True,   # 清明 4/3-4/5; 4/6(二)开市
        "20270504": False, "20270505": False, "20270506": True,  # 劳动节 5/1-5/5
        "20270609": False, "20270610": True,   # 端午 6/9(三)
        "20270915": False, "20270916": True,   # 中秋 9/15(三)
        "20271001": False, "20271008": True, "20271011": True,  # 国庆 10/1-10/7; 10/8(五)/10/11(一)开市
    }
    for k, want in cases.items():
        _chk((k in d) == want, f"{k}: 期望{'交易日' if want else '休市'}, 实得相反")


def test_e1_unpublished_year_refuses():
    with pytest.raises(ValueError):
        etc.year_trading_days(2028)  # 官方未发布 → 拒绝生成, 不瞎编


# ── E2 追加语义 ──

def _mk_cal_file(tmp_path: Path, days: list[str]) -> Path:
    p = tmp_path / "trade_dates.txt"
    p.write_text("\n".join(days) + "\n", encoding="utf-8")
    return p


def test_e2_append_only_idempotent(tmp_path):
    old = ["20261222", "20261223", "20261231"]
    p = _mk_cal_file(tmp_path, old)
    rc = etc.main_args(["--file", str(p), "--year", "2027"])
    _chk(rc == 0, f"追加应成功, rc={rc}")
    have = etc.load_calendar(p)
    _chk(have[:len(old)] == old, "追加不得改动既有日期的顺序与内容")
    _chk(set(etc.year_trading_days(2027)) <= set(have), "2027 全部交易日必须在历")
    # 幂等: 再跑一次零追加、内容不变
    before = p.read_text(encoding="utf-8")
    rc = etc.main_args(["--file", str(p), "--year", "2027"])
    _chk(rc == 0 and p.read_text(encoding="utf-8") == before, "重复跑必须幂等")


def test_e2_verify(tmp_path):
    p = _mk_cal_file(tmp_path, ["20261231"])
    _chk(etc.main_args(["--file", str(p), "--year", "2027", "--verify"]) == 1,
         "缺 2027 时 --verify 应 exit 1")
    etc.main_args(["--file", str(p), "--year", "2027"])
    _chk(etc.main_args(["--file", str(p), "--year", "2027", "--verify"]) == 0,
         "补齐后 --verify 应 exit 0")


def test_e2_dry_run_no_write(tmp_path):
    p = _mk_cal_file(tmp_path, ["20261231"])
    rc = etc.main_args(["--file", str(p), "--year", "2027", "--dry-run"])
    _chk(rc == 0, f"dry-run rc={rc}")
    _chk(etc.load_calendar(p) == ["20261231"], "dry-run 不得写文件")


# ── E3 refresh 并集合并(根治核心) ──

def _stub_sina(dates: list[str]):
    """df 桩: 只需支持 df['trade_date'] 迭代出日期串(refresh 的用法)。"""
    return {"trade_date": dates}


def test_e3_refresh_keeps_extended_future(tmp_path, monkeypatch):
    cache = tmp_path / "trade_dates.txt"
    # 缓存 = 源返回(到 20261231) ∪ 已补 2027(extend 后状态)
    cache.write_text("\n".join(["20260101", "20261231"] +
                               etc.year_trading_days(2027)) + "\n", encoding="utf-8")
    monkeypatch.setattr(cal, "_CACHE_PATH", cache)
    monkeypatch.setattr(cal, "ak", type("A", (), {"tool_trade_date_hist_sina":
                                    staticmethod(lambda: _stub_sina(
                                        ["2026-01-01", "2026-12-31"]))}))
    cal._load_trade_dates.cache_clear()
    got = cal.refresh_trade_dates()
    _chk("20270104" in got, "refresh 后 2027 补录日期必须保留(不得被滞后源洗掉)")
    have = etc.load_calendar(cache)
    _chk("20270104" in have and "20271231" in have, "落盘文件必须保留 2027 段")


def test_e3_refresh_merges_new_from_source(tmp_path, monkeypatch):
    # 既有缓存到 20261231; 源只回 2026-01 → 既有日期必须保留(不被覆盖洗掉)
    cache = tmp_path / "trade_dates.txt"
    cache.write_text("20261230\n20261231\n", encoding="utf-8")
    monkeypatch.setattr(cal, "_CACHE_PATH", cache)
    monkeypatch.setattr(cal, "ak", type("A", (), {"tool_trade_date_hist_sina":
                                    staticmethod(lambda: _stub_sina(
                                        ["2026-01-01"]))}))
    cal._load_trade_dates.cache_clear()
    got = cal.refresh_trade_dates()
    _chk("20261230" in got and "20261231" in got, "源未含的既有日期必须保留")


# ── E4 checker 19 分级 ──

def _mk_repo(tmp_path: Path, last: str) -> Path:
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    days = ["20261201", "20261222", "20261223"]
    if last > days[-1]:
        days.append(last)
    (repo / "data" / "trade_dates.txt").write_text("\n".join(days) + "\n", encoding="utf-8")
    return repo


def test_e4_horizon_levels(tmp_path):
    # 余量充足(日历到 2027 年末 → 未来 243 个) → 零发现
    repo = _mk_repo(tmp_path / "a", "")
    (repo / "data" / "trade_dates.txt").write_text(
        "\n".join(["20261223"] + etc.year_trading_days(2027)) + "\n", encoding="utf-8")
    _chk(cdg.check_trade_calendar_horizon(repo, TODAY) == [], "余量 243 不应告警")
    # 余量 20(< 30, ≥ 10) → 恰一条 warn, key=trade_cal_horizon
    days = ["20261223"] + [f"2027{i:04d}" for i in range(1, 21)]
    repo = _mk_repo(tmp_path / "b", "")
    (repo / "data" / "trade_dates.txt").write_text("\n".join(days) + "\n", encoding="utf-8")
    f = cdg.check_trade_calendar_horizon(repo, TODAY)
    _chk(len(f) == 1 and f[0].level == "warn" and f[0].key == "data_gap:trade_cal_horizon",
         f"余量 20 应 warn 一条, got {[(x.key, x.level) for x in f]}")
    # 余量 5(< 10) → severe, 独立 key
    days = ["20261223"] + [f"2027{i:04d}" for i in range(1, 6)]
    repo = _mk_repo(tmp_path / "c", "")
    (repo / "data" / "trade_dates.txt").write_text("\n".join(days) + "\n", encoding="utf-8")
    f = cdg.check_trade_calendar_horizon(repo, TODAY)
    _chk(len(f) == 1 and f[0].level == "severe" and f[0].key == "data_gap:trade_cal_horizon_severe",
         f"余量 5 应 severe 一条, got {[(x.key, x.level) for x in f]}")
    # 余量 0(事故前真实态: 日历止于 20261231, today=20261223 → 6 个未来日, 取 today=20261231 验 0)
    repo = _mk_repo(tmp_path / "d", "20261231")
    f = cdg.check_trade_calendar_horizon(repo, datetime(2026, 12, 31, 22, 35))
    _chk(len(f) == 1 and f[0].level == "severe", "余量 0 应 severe")


def test_e4_calendar_missing_no_false_alarm(tmp_path):
    repo = tmp_path / "r"
    (repo / "data").mkdir(parents=True)
    _chk(cdg.check_trade_calendar_horizon(repo, TODAY) == [], "日历缺失不判(既有兜底覆盖)")


def test_e4_registered_in_run():
    """注册守卫: run() 必须调用 checker 19(否则自测全绿但生产不跑, L52 家族)。"""
    src = (ROOT / "scripts" / "check_data_gap_alerts.py").read_text(encoding="utf-8")
    run_block = src[src.index("def run(repo: Path"):src.index("def run_deploy_gate")]
    _chk("check_trade_calendar_horizon(repo, today)" in run_block, "run() 未注册 checker 19")
    # 源码形状: 分级阈值常量 + key 分层必须在源文
    _chk("TRADE_CAL_HORIZON_WARN = 30" in src, "warn 阈值常量缺失")
    _chk("TRADE_CAL_HORIZON_SEVERE = 10" in src, "severe 阈值常量缺失")


# ── E5 sim_trade_trigger D+10 验收 ──

def _repo_calendar() -> list[str]:
    """仓内 data/trade_dates.txt(本分支同 commit 已补 2027)的真实日历。"""
    return [l.strip() for l in (ROOT / "data" / "trade_dates.txt")
            .read_text(encoding="utf-8").splitlines() if l.strip()]


def test_e5_d10_from_incident_date():
    """事故复现口径: 20261222 信号日的 D+10 卖出日, 断档时为 None, 补 2027 后可算。"""
    broken = [d for d in _repo_calendar() if d <= "20261231"]  # 断档态(只到 20261231)
    _chk(stg.nth_trading_day_after(broken, "20261222", 10) is None,
         "日历止于 20261231 时 D+10 应不可算(事故态复现)")
    got = stg.nth_trading_day_after(_repo_calendar(), "20261222", 10)
    _chk(got == "20270106", f"20261222 D+10 期望 20270106, 实得 {got}")


def test_e5_d10_future_signals():
    dates = _repo_calendar()
    for sig in ["20261223", "20261224", "20261225", "20261228", "20261229", "20261230", "20261231"]:
        _chk(stg.nth_trading_day_after(dates, sig, 10) is not None,
             f"未来信号日 {sig} 的 D+10 必须可算")


def test_min_assertions():
    """防收集/执行异常致「0 断言假绿」(仿 #201/#193)。"""
    print(f"[assertions] {_N[0]}")
    _chk(_N[0] >= _MIN_ASSERTIONS, f"断言数 {_N[0]} < 下限 {_MIN_ASSERTIONS}")


# pytest 收集期预扫描: ast 数出显式 assert/_chk 调用次数, 防测试体未执行也过
def test_static_assert_count():
    src = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    calls = sum(1 for n in ast.walk(tree)
                if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_chk")
    _chk(calls >= _MIN_ASSERTIONS, f"_chk 调用 {calls} < 下限 {_MIN_ASSERTIONS}")
