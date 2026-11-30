# -*- coding: utf-8 -*-
"""公募报告期双源收口 + 覆盖率公示取产物(审查 2026-11-30 P1-2 / P2-1)回归测试。

背景:
  - P1-2: export_data 的 7 JSON 按日历季末(_latest_report_dates)取报告期, 而 sw 档
    按 MAX(fund_portfolio_hold) 取 —— 「季末+22 天」披露窗口边界前后两源可差一季,
    前端同一张公募基金卡片各档静默混期。
  - P2-1: 前端申万一级档公示硬编码「覆盖约 42%仓位」, Q3 实测 38.79% 后与产物漂移。

修复:
  1. app/collector/public_fund.py::latest_report_period(conn) 成为报告期单一事实源
     (DB MAX fund_holding_stock, 空表回退日历); export_data + queries sw 共用。
  2. scripts/check_data_integrity.py::check_public_fund_report_period 机检 8 JSON
     report_date 完全一致(§22)。
  3. static-site/app.js 覆盖率文案改读产物 coverage_pct(无硬编码数字)。

L51: 不依赖真实运行日 —— 日历回退用 monkeypatch 注入, 断言的期望值同源推导。
零外发: 全部只读本地临时 sqlite / 临时目录 JSON, 不触网络。
"""
from __future__ import annotations

import inspect
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
import check_data_integrity as cdi  # noqa: E402
from app import queries as q  # noqa: E402
from app.collector import public_fund as pf  # noqa: E402

SCRIPTS = Path(__file__).absolute().parent.parent
REPO = SCRIPTS.parent

_MIN_ASSERTIONS = 25
_N = [0]


def _chk(cond, msg=""):
    _N[0] += 1
    assert cond, msg


# ── 1. latest_report_period: DB MAX 优先, 空表回退日历 ────────────────────────
def _mk_holding_db(tmp_path, report_dates=()) -> sqlite3.Connection:
    db = tmp_path / "pf_period.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE IF NOT EXISTS fund_holding_stock (report_date TEXT)")
    conn.executemany(
        "INSERT INTO fund_holding_stock(report_date) VALUES (?)",
        [(d,) for d in report_dates],
    )
    conn.commit()
    return conn


def test_latest_report_period_prefers_db_max(tmp_path, monkeypatch):
    from app.collector import public_fund as mod
    # 日历故意指向未来(若实现仍读日历, 结果会是 20301231 → 本断言失败)
    monkeypatch.setattr(mod, "_latest_report_dates", lambda n=4: ["20301231"] * n)
    conn = _mk_holding_db(tmp_path, ["20250331", "20250630", "20250930"])
    try:
        _chk(pf.latest_report_period(conn) == "20250930", "应取 DB MAX 而非日历")
    finally:
        conn.close()


def test_latest_report_period_fallback_calendar_when_empty(tmp_path, monkeypatch):
    from app.collector import public_fund as mod
    monkeypatch.setattr(mod, "_latest_report_dates", lambda n=4: ["20251231", "20250930"])
    conn = _mk_holding_db(tmp_path, [])
    try:
        _chk(pf.latest_report_period(conn) == "20251231", "空表应回退日历首项")
    finally:
        conn.close()
    # 空表回退与 _latest_report_dates(1)[0] 同值(防重复实现)
    _chk(pf.latest_report_period(_mk_holding_db(tmp_path, [])) == "20251231")


# ── 2. export_data 与 sw 档同源(源码形状锁, 防退回双源) ──────────────────────
def test_export_data_uses_single_period_source():
    src = inspect.getsource(pf.export_data)
    _chk("report_date = latest_report_period(conn)" in src, "export_data 必须走单一期源")
    _chk("_latest_report_dates(1)[0]" not in src, "export_data 不得再按日历取期")


def test_sw_query_uses_single_period_source():
    src = inspect.getsource(q.public_fund_sw_industry_alloc)
    _chk("latest_report_period(conn)" in src, "sw 档必须与 7 JSON 同源")
    _chk("MAX(report_date) FROM fund_portfolio_hold" not in src,
         "sw 档不得再单独用 portfolio MAX 作期源")


def test_machine_check_registered():
    src = (SCRIPTS / "check_data_integrity.py").read_text(encoding="utf-8")
    _chk("results.append(check_public_fund_report_period(data_dir))" in src,
         "8 JSON 报告期机检必须挂进 run_all_checks")


# ── 3. sw 档函数行为: 报告期跟 holding MAX, 不跟 portfolio MAX ────────────────
def _mk_sw_db(tmp_path, holding_dates, portfolio_rows) -> Path:
    db = tmp_path / "public_fund.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE fund_holding_stock (report_date TEXT)")
    conn.executemany("INSERT INTO fund_holding_stock(report_date) VALUES (?)",
                     [(d,) for d in holding_dates])
    conn.execute(
        "CREATE TABLE fund_portfolio_hold (report_date TEXT, fund_code TEXT, "
        "stock_code TEXT, weight_pct REAL, hold_value REAL)")
    conn.executemany(
        "INSERT INTO fund_portfolio_hold VALUES (?,?,?,?,?)", portfolio_rows)
    conn.commit()
    conn.close()
    return db


def test_sw_uses_holding_period_not_portfolio_period(tmp_path, monkeypatch):
    # holding 最新期 20260331 无 portfolio 数据; portfolio 最新期 20250930
    # ⇒ 修复后应返回 report_date=20260331(与 7 JSON 同期), industries 为空。
    db = _mk_sw_db(
        tmp_path,
        holding_dates=["20250930", "20260331"],
        portfolio_rows=[("20250930", "F1", "600000", 5.0, 100.0)],
    )
    monkeypatch.setattr(pf, "DB_PATH", db)
    monkeypatch.setattr(pf, "_load_stock_industry_map", lambda: {"600000": "银行"})
    out = q.public_fund_sw_industry_alloc()
    _chk(out["report_date"] == "20260331", f"期源应为 holding MAX, 实得 {out['report_date']}")
    _chk(out["industries"] == [], "该期无 portfolio 数据 → 不混入旧季行业")
    _chk(out["coverage_pct"] is None, "无当期数据 → coverage 为空(诚实标注)")


def test_sw_computes_when_periods_align(tmp_path, monkeypatch):
    db = _mk_sw_db(
        tmp_path,
        holding_dates=["20250630", "20250930"],
        portfolio_rows=[
            ("20250930", "F1", "600000", 5.0, 100.0),
            ("20250930", "F1", "600036", 3.0, 60.0),
            ("20250930", "F2", "600000", 4.0, 80.0),
        ],
    )
    monkeypatch.setattr(pf, "DB_PATH", db)
    monkeypatch.setattr(pf, "_load_stock_industry_map",
                        lambda: {"600000": "银行", "600036": "银行"})
    out = q.public_fund_sw_industry_alloc()
    _chk(out["report_date"] == "20250930", "同期时返回 DB MAX")
    _chk(out["fund_count"] == 2, f"应覆盖 2 只基金, 实得 {out['fund_count']}")
    _chk(abs(out["coverage_pct"] - 6.0) < 1e-9,
         f"coverage=两基金 top10 占比均值 (12/2=6), 实得 {out['coverage_pct']}")
    _chk(out["industries"][0]["industry_name"] == "银行", "行业聚合正确")


# ── 4. check_public_fund_report_period: 一致 OK / 混期 FAIL / 缺失 WARN ───────
_JSON_NAMES = cdi.PUBLIC_FUND_PERIOD_JSONS


def _write_jsons(data_dir: Path, periods: dict[str, str | None]):
    for fname, rd in periods.items():
        payload = {} if rd is None else {"report_date": rd, "x": 1}
        (data_dir / fname).write_text(json.dumps(payload), encoding="utf-8")


def test_report_period_check_ok_when_all_same(tmp_path):
    _write_jsons(tmp_path, {n: "20260930" for n in _JSON_NAMES})
    r = cdi.check_public_fund_report_period(tmp_path)
    _chk(r.status == cdi.CheckResult.OK, f"8 件同期应 OK, 实得 {r.status}: {r.msg}")
    _chk("20260930" in r.msg)


def test_report_period_check_fail_when_mixed(tmp_path):
    periods = {n: "20260930" for n in _JSON_NAMES}
    periods["public_fund_sw_industry_alloc.json"] = "20260630"  # 双源漂移复位
    _write_jsons(tmp_path, periods)
    r = cdi.check_public_fund_report_period(tmp_path)
    _chk(r.status == cdi.CheckResult.FAIL, f"混期必须 FAIL, 实得 {r.status}")
    _chk("20260630" in r.msg and "20260930" in r.msg, "报错要点名两个期值")


def test_report_period_check_fail_on_bad_schema(tmp_path):
    periods = {n: "20260930" for n in _JSON_NAMES}
    periods["public_fund_summary.json"] = None  # 缺 report_date
    _write_jsons(tmp_path, periods)
    r = cdi.check_public_fund_report_period(tmp_path)
    _chk(r.status == cdi.CheckResult.FAIL, f"缺 report_date 必须 FAIL, 实得 {r.status}")


def test_report_period_check_warn_on_partial_missing(tmp_path):
    periods = {n: "20260930" for n in _JSON_NAMES}
    periods.pop("public_fund_manuf_subind_fund_map.json")
    _write_jsons(tmp_path, periods)
    r = cdi.check_public_fund_report_period(tmp_path)
    _chk(r.status == cdi.CheckResult.WARN, f"缺件(其余同期)应 WARN, 实得 {r.status}")


def test_report_period_check_warn_when_all_missing(tmp_path):
    r = cdi.check_public_fund_report_period(tmp_path)
    _chk(r.status == cdi.CheckResult.WARN, f"全缺应 WARN(export_manifest 阻断), 实得 {r.status}")


def test_report_period_check_discriminates(tmp_path):
    # 判别力: 同一份文件集, 只改一个期的取值 → OK/FAIL 翻转(证明非空转)
    _write_jsons(tmp_path, {n: "20260930" for n in _JSON_NAMES})
    ok = cdi.check_public_fund_report_period(tmp_path)
    _write_jsons(tmp_path, {**{n: "20260930" for n in _JSON_NAMES},
                            "public_fund_top20.json": "20260331"})
    bad = cdi.check_public_fund_report_period(tmp_path)
    _chk(ok.status == cdi.CheckResult.OK and bad.status == cdi.CheckResult.FAIL,
         "单值改动必须翻转判定")


# ── 5. 前端公示: 无硬编码 42%, 改读产物 ───────────────────────────────────────
def test_frontend_coverage_not_hardcoded():
    src = (REPO / "static-site" / "app.js").read_text(encoding="utf-8")
    _chk("覆盖约42%" not in src, "前端不得再硬编码覆盖约42%")
    _chk("_swCoverageText" in src and "coverage_pct" in src,
         "覆盖率文案必须取产物 coverage_pct")
    _chk("pf-ind-sw-cov" in src, "副标题动态覆盖节点必须在位")


def test_assertion_floor():
    assert _N[0] >= _MIN_ASSERTIONS, f"断言数 {_N[0]} < 下限 {_MIN_ASSERTIONS}(疑收集异常)"