# -*- coding: utf-8 -*-
"""公募基金季报报告期修复(体检 2026-11-30 C 域 P1-1)回归测试。

背景: `_latest_report_dates()` 只生成半年报/年报(0630/1231), 而 quarterly timer /
quarter_label / cninfo 季报闸门都是季度口径 => 闸门永远 should_run=True(src=20260930)
却永远抓 Q2(20260630), 每天 3 次空转约 15 分钟。

修复:
  1. `_latest_quarter_dates` 生成 0331/0630/0930/1231, 只取已过披露窗口(季末+22 天)的季末;
     `_latest_report_dates` 保留为兼容别名。
  2. 闸门与抓取共用 `_resolve_report_date()` 单一事实源: src_latest > db_latest 时
     实际抓取报告期 == src_latest(本文件第二条机检)。
  3. 「采全」阈值改为源侧行数×85%(半年报全量披露 ~5300 行 / 一三季报仅前十大 ~3000 行),
     否则季报期会天天判"未采全"继续空转。
  4. 逐只采集断点进度按报告期隔离(否则新季报全被当"已采"跳过)。

L51: 所有日历判定都注入 `today`, 不依赖真实运行日(隔天跑仍绿)。
零外发铁律(§18 L48): 全部网络 fetcher 打桩, 不触碰任何发送链路。
"""
import datetime as dt
import sqlite3

import pytest

from app.collector import public_fund as pf


# ── 1. 日历: 季末生成 + 披露窗口 ────────────────────────────────────────────────
@pytest.mark.parametrize(
    "today, expected",
    [
        (dt.date(2026, 11, 30), ["20260930", "20260630", "20260331", "20251231"]),
        (dt.date(2026, 4, 21), ["20251231", "20250930", "20250630", "20250331"]),
        (dt.date(2026, 4, 22), ["20260331", "20251231", "20250930", "20250630"]),
        (dt.date(2026, 1, 21), ["20250930", "20250630", "20250331", "20241231"]),
        (dt.date(2026, 1, 22), ["20251231", "20250930", "20250630", "20250331"]),
        (dt.date(2027, 7, 23), ["20270630", "20270331", "20261231", "20260930"]),
    ],
)
def test_latest_quarter_dates(today, expected):
    assert pf._latest_quarter_dates(4, today=today) == expected


def test_latest_report_dates_is_quarter_alias():
    # 兼容别名与季度函数同实现
    assert pf._latest_report_dates(4) == pf._latest_quarter_dates(4)


def test_quarter_ends_between():
    assert pf._quarter_ends_between("20260101", "20261231") == [
        "20260331", "20260630", "20260930", "20261231"]
    assert pf._quarter_ends_between("20261001", "20271130") == [
        "20261231", "20270331", "20270630", "20270930"]
    assert pf._quarter_ends_between("20260701", "20260930") == ["20260930"]


# ── 2. 闸门与抓取单一事实源 + 采全阈值 ──────────────────────────────────────────
def _tmp_db(tmp_path, holding_rows, asset_funds=1000):
    """最小 public_fund.db 子集: 只要 has_new_data 用到的两张表。"""
    db = tmp_path / "public_fund.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
    CREATE TABLE fund_holding_stock (
      report_date TEXT NOT NULL, stock_code TEXT NOT NULL, stock_name TEXT,
      fund_count INTEGER, hold_share_total REAL, hold_value_total REAL,
      PRIMARY KEY (report_date, stock_code)
    );
    CREATE TABLE fund_asset_alloc (
      report_date TEXT NOT NULL, fund_code TEXT NOT NULL,
      stock_pct REAL, bond_pct REAL, cash_pct REAL, other_pct REAL,
      PRIMARY KEY (report_date, fund_code)
    );
    """)
    conn.executemany(
        "INSERT INTO fund_holding_stock(report_date, stock_code) VALUES (?,?)",
        [("20260930", f"S{i:05d}") for i in range(holding_rows)],
    )
    conn.executemany(
        "INSERT INTO fund_asset_alloc(report_date, fund_code) VALUES (?,?)",
        [("20260930", f"F{i:05d}") for i in range(asset_funds)],
    )
    conn.commit()
    conn.close()
    return db


def test_resolve_report_date_uses_src_latest(tmp_path, monkeypatch):
    """机检(任务书第 3 条): src_latest > db_latest 时, 实际抓取 report_date == src_latest。

    DB 只到 20260630, 源已到 20260930 => 修复前这里会返回 20260630(永远抓 Q2),
    修复后必须返回 20260930。
    """
    db = tmp_path / "db_old.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
    CREATE TABLE fund_holding_stock (
      report_date TEXT NOT NULL, stock_code TEXT NOT NULL, stock_name TEXT,
      fund_count INTEGER, hold_share_total REAL, hold_value_total REAL,
      PRIMARY KEY (report_date, stock_code)
    );
    CREATE TABLE fund_asset_alloc (
      report_date TEXT NOT NULL, fund_code TEXT NOT NULL,
      stock_pct REAL, bond_pct REAL, cash_pct REAL, other_pct REAL,
      PRIMARY KEY (report_date, fund_code)
    );
    """)
    conn.execute("INSERT INTO fund_holding_stock(report_date, stock_code) VALUES ('20260630','S1')")
    conn.execute("INSERT INTO fund_asset_alloc(report_date, fund_code) VALUES ('20260630','F1')")
    conn.commit()
    conn.close()

    def fake_conn():
        c = sqlite3.connect(str(db))
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(pf, "get_conn", fake_conn)
    monkeypatch.setattr(pf, "_fetch_source_latest_report_date", lambda: "20260930")
    monkeypatch.setattr(pf, "_fetch_source_holding_row_count", lambda _d: 3088)

    should_run, reason, report_date = pf._resolve_report_date(top_n=1000)
    assert should_run is True
    assert "src=20260930" in reason and "db=20260630" in reason
    assert report_date == "20260930"


def test_freshness_quarterly_row_threshold(tmp_path, monkeypatch):
    """季报只披露前十大(~3000 行): 采全后必须判"无新数据", 不能天天补采(空转)。"""
    db = _tmp_db(tmp_path, holding_rows=3088, asset_funds=1000)

    def fake_conn():
        c = sqlite3.connect(str(db))
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(pf, "get_conn", fake_conn)
    monkeypatch.setattr(pf, "_fetch_source_holding_row_count", lambda _d: 3088)

    # 3088/3088 采全 + asset 1000/1000 => 跳过
    should_run, reason = pf._judge_freshness("20260930", top_n=1000)
    assert should_run is False, reason
    assert "无新数据" in reason

    # 只采到 1000 行(阈值 2624) => 补采
    partial_dir = tmp_path / "partial"
    partial_dir.mkdir()
    db2 = _tmp_db(partial_dir, holding_rows=1000, asset_funds=1000)
    monkeypatch.setattr(pf, "get_conn", lambda: sqlite3.connect(str(db2)))
    monkeypatch.setattr(pf, "_fetch_source_holding_row_count", lambda _d: 3088)
    should_run, reason = pf._judge_freshness("20260930", top_n=1000)
    assert should_run is True, reason
    assert "补采" in reason


def test_freshness_asset_threshold_90pct(tmp_path, monkeypatch):
    """xq 源覆盖上限约 94.6%(结构缺口): 946/1000 应判「无新数据」, 800/1000 才补采。"""

    def run_with(asset_funds):
        d = tmp_path / f"a{asset_funds}"
        d.mkdir()
        db = _tmp_db(d, holding_rows=3088, asset_funds=asset_funds)

        def fake_conn():
            c = sqlite3.connect(str(db))
            c.row_factory = sqlite3.Row
            return c

        monkeypatch.setattr(pf, "get_conn", fake_conn)
        monkeypatch.setattr(pf, "_fetch_source_holding_row_count", lambda _d: 3088)
        return pf._judge_freshness("20260930", top_n=1000)

    should_run, reason = run_with(946)
    assert should_run is False, reason
    should_run, reason = run_with(800)
    assert should_run is True, reason
    assert "asset_alloc=800/1000" in reason


def test_freshness_halfyear_row_threshold_fallback(tmp_path, monkeypatch):
    """源行数拿不到时按报告期类型兜底: 半年报 4500*0.85=3825, 季报 2000*0.85=1700。"""
    db = _tmp_db(tmp_path, holding_rows=3900, asset_funds=1000)

    def fake_conn():
        c = sqlite3.connect(str(db))
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(pf, "get_conn", fake_conn)
    monkeypatch.setattr(pf, "_fetch_source_holding_row_count", lambda _d: None)
    should_run, _ = pf._judge_freshness("20260630", top_n=1000)
    assert should_run is False
    should_run, _ = pf._judge_freshness("20260930", top_n=1000)
    assert should_run is False  # 3900 >= 1700
    assert pf._expected_holding_rows("20260630") == 4500
    assert pf._expected_holding_rows("20260930") == 2000


# ── 3. 逐只采集断点按报告期隔离 ────────────────────────────────────────────────
def test_per_fund_progress_isolated_by_report_date(tmp_path, monkeypatch):
    prog = tmp_path / "fund-collect-progress.json"
    monkeypatch.setattr(pf, "PROGRESS_PATH", prog)
    monkeypatch.setattr(pf, "THROTTLE_SEC", 0)
    calls = []

    def fake_asset(code, report_date=None):
        calls.append(("G", code, report_date))
        return 1

    def fake_industry(code, year=None):
        calls.append(("H", code, year))
        return 1

    monkeypatch.setattr(pf, "fetch_fund_asset_alloc", fake_asset)
    monkeypatch.setattr(pf, "fetch_fund_industry_alloc", fake_industry)
    funds = [("000001", "测试基金", "股票型")]

    pf._fetch_per_fund_batch(funds, label="quarterly", report_date="20260930")
    assert ("G", "000001", "20260930") in calls
    assert ("H", "000001", "2026") in calls
    assert prog.exists()
    # 同报告期重跑: 已采 => 不再发请求(断点生效)
    n_before = len(calls)
    pf._fetch_per_fund_batch(funds, label="quarterly", report_date="20260930")
    assert len(calls) == n_before
    # 新报告期: 必须重新采(修复前会被永久跳过)
    pf._fetch_per_fund_batch(funds, label="quarterly", report_date="20261231")
    assert ("G", "000001", "20261231") in calls


def test_portfolio_hold_progress_isolated_by_report_date(tmp_path, monkeypatch):
    db = tmp_path / "pf.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
    CREATE TABLE fund_industry_alloc (
      report_date TEXT, fund_code TEXT, industry_name TEXT,
      weight_pct REAL, hold_value REAL
    );
    CREATE TABLE fund_portfolio_hold (
      report_date TEXT, fund_code TEXT, stock_code TEXT, stock_name TEXT,
      weight_pct REAL, hold_share REAL, hold_value REAL, quarter_label TEXT
    );
    INSERT INTO fund_industry_alloc(report_date, fund_code) VALUES ('20260930','000001');
    INSERT INTO fund_industry_alloc(report_date, fund_code) VALUES ('20261231','000001');
    """)
    conn.commit()
    conn.close()

    def fake_conn():
        c = sqlite3.connect(str(db))
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(pf, "get_conn", fake_conn)
    monkeypatch.setattr(pf, "PF_HOLD_PROGRESS_PATH", tmp_path / "pf-hold-progress.json")
    monkeypatch.setattr(pf, "THROTTLE_SEC", 0)
    calls = []
    cur = {"report_date": "20260930"}

    def fake_hold(code, year=None, retries=2):
        calls.append((code, year))
        return [{"stock_code": "600519", "stock_name": "贵州茅台", "weight_pct": 9.9,
                 "hold_share": 1.0, "hold_value": 2.0,
                 "quarter_label": pf._report_date_to_quarter_label(cur["report_date"])}]

    monkeypatch.setattr(pf, "fetch_fund_portfolio_hold", fake_hold)

    pf.collect_portfolio_hold("20260930")
    assert calls == [("000001", "2026")]
    n_before = len(calls)
    pf.collect_portfolio_hold("20260930")  # 同报告期: 跳过
    assert len(calls) == n_before
    cur["report_date"] = "20261231"
    pf.collect_portfolio_hold("20261231")  # 新报告期: 重采
    assert len(calls) == n_before + 1


# ── 4. 行业配置 fetcher 脏日期防护(2026-11-30 实测源错位表写出 report_date='股票型') ──
def test_fetch_fund_industry_alloc_rejects_bad_report_date(tmp_path, monkeypatch):
    import pandas as pd

    db = tmp_path / "ind.db"
    conn = sqlite3.connect(str(db))
    conn.executescript("""
    CREATE TABLE fund_industry_alloc (
      report_date TEXT, fund_code TEXT, industry_name TEXT,
      weight_pct REAL, hold_value REAL
    );
    """)
    conn.commit()
    conn.close()

    def fake_conn():
        c = sqlite3.connect(str(db))
        c.row_factory = sqlite3.Row
        return c

    df = pd.DataFrame([
        {"行业类别": "制造业", "占净值比例": 1.0, "市值": 2.0, "截止时间": "2026-09-30"},
        {"行业类别": "000532", "占净值比例": None, "市值": None, "截止时间": "混合型偏股"},
    ])
    monkeypatch.setattr(pf, "get_conn", fake_conn)
    # CI 门禁 ⑧ 不装 akshare ⇒ conftest 注入空桩 ModuleType(见 scripts/tests/_ci_stubs.py)。
    # `fetch_fund_industry_alloc` 里 `safe_call(ak.fund_portfolio_industry_allocation_em, ...)`
    # 的属性 deref **发生在 safe_call 调用之前** ⇒ 只 patch safe_call 不够: CI 上空桩无该属性
    # 会先抛 AttributeError(被函数内 except 吞成 n=0), 本机装真库则假绿(§18 L49 反面;
    # 同 test_251_fundnav_col_bugfix / test_252_fund_nav_pct 的 hasattr 先例)。
    # raising=False: 空桩本来无此属性, 直接补;真库时 monkeypatch 结束后自动还原。
    monkeypatch.setattr(pf.ak, "fund_portfolio_industry_allocation_em",
                        lambda *a, **k: None, raising=False)
    monkeypatch.setattr(pf, "safe_call", lambda *a, **k: df)

    n = pf.fetch_fund_industry_alloc("000532", "2026")
    assert n == 1
    c = sqlite3.connect(str(db))
    rows = c.execute("SELECT report_date, industry_name FROM fund_industry_alloc").fetchall()
    c.close()
    assert rows == [("20260930", "制造业")]