# -*- coding: utf-8 -*-
"""checker 14(公募季报新鲜度)自测 —— 2026-11-30 体检 c.md 优化1。

依据: Q3 季报(报告期 2026-09-30)漏采约 1 个月, 现有缺口检测(交易记录/ETF 净值/公募日净值)
均未覆盖 `fund_holding_stock.report_date`; 检出从「月级」提到「日级」。
真实形态: 2026-11-30 库内 MAX(report_date)=20260630(Q2), 应到 Q3(20260930) ⇒ 严重滞后。

判定口径: 期望季末 = 季末后 15 个交易日披露窗口已过的最新季末; 实际 vs 期望的交易日滞后
>15 → severe, 0<lag<=15 → info(只记日志, 不刷邮件)。

零外发/零真实库: 全部在 tmp 目录建 mini 库 + 真实/合成交易日历(§18 L48)。
无时敏: today 显式传入, 不取系统时间(§18 L51)。
"""
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import check_data_gap_alerts as cdg  # noqa: E402


def _cal_days(a: str, b: str) -> list[str]:
    d0 = datetime.strptime(a, "%Y%m%d")
    d1 = datetime.strptime(b, "%Y%m%d")
    out = []
    while d0 <= d1:
        out.append(d0.strftime("%Y%m%d"))
        d0 += timedelta(days=1)
    return out


def _mk(tmp_path: Path, cal: list[str], report_dates=None, *, with_table=True, with_cal=True):
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    if with_cal:
        (tmp_path / "data" / "trade_dates.txt").write_text(
            "\n".join(cal) + "\n", encoding="utf-8")
    c = sqlite3.connect(tmp_path / "data" / "public_fund.db")
    if with_table:
        c.execute("""CREATE TABLE IF NOT EXISTS fund_holding_stock (
            report_date TEXT NOT NULL, stock_code TEXT NOT NULL, stock_name TEXT,
            fund_count INTEGER, hold_share_total REAL, hold_value_total REAL,
            PRIMARY KEY (report_date, stock_code))""")
        c.executemany("INSERT OR REPLACE INTO fund_holding_stock VALUES (?,?,?,?,?,?)",
                      [(d, f"{i:06d}", f"s{i}", 1, 1.0, 1.0)
                       for d in (report_dates or []) for i in range(3)])
    c.commit()
    c.close()
    return tmp_path


def _real_2026_cal():
    """真实交易日历(仓内 data/trade_dates.txt); CI 缺文件时返回空, 依赖它的用例跳过。"""
    p = ROOT / "data" / "trade_dates.txt"
    if not p.exists():
        return []
    return [x.strip() for x in p.read_text(encoding="utf-8").splitlines()
            if "20260101" <= x.strip() <= "20261231"]


def test_q3_missing_is_severe_with_real_calendar(tmp_path):
    cal = _real_2026_cal()
    if not cal:
        import pytest
        pytest.skip("仓内无 data/trade_dates.txt(CI 精简树), 真实形态用例跳过")
    repo = _mk(tmp_path, cal, ["20260630"])
    f = cdg.check_fund_holding_freshness(repo, datetime(2026, 11, 30, 22, 35))
    assert len(f) == 1 and f[0].level == "severe" and f[0].key == cdg.FUND_HOLD_KEY
    assert "20260630" in f[0].title and "20260930" in f[0].title
    assert "滞后" in f[0].title


def test_latest_quarter_present_zero_findings(tmp_path):
    cal = _real_2026_cal() or _cal_days("20260101", "20261231")
    repo = _mk(tmp_path, cal, ["20260930"])
    assert cdg.check_fund_holding_freshness(repo, datetime(2026, 11, 30, 22, 35)) == []


def test_disclosure_window_not_passed_zero_findings(tmp_path):
    """10-10 时 Q3(09-30)披露窗口未过, 期望季末仍是 Q2 ⇒ Q2 数据不算滞后。"""
    cal = _real_2026_cal() or _cal_days("20260101", "20261231")
    repo = _mk(tmp_path, cal, ["20260630"])
    assert cdg.check_fund_holding_freshness(repo, datetime(2026, 10, 10, 22, 35)) == []


def test_lag_boundary_15_info_16_severe(tmp_path):
    """边界: 滞后正好 15 交易日=info, 16=severe(合成全自然日日历, 只用于精确算差)。"""
    cal = _cal_days("20260101", "20261231")
    repo = _mk(tmp_path, cal, ["20260915"])
    f = cdg.check_fund_holding_freshness(repo, datetime(2026, 11, 30, 22, 35))
    assert len(f) == 1 and f[0].level == "info", [(x.level, x.title) for x in f]
    repo2 = _mk(tmp_path / "b", cal, ["20260914"])
    f2 = cdg.check_fund_holding_freshness(repo2, datetime(2026, 11, 30, 22, 35))
    assert len(f2) == 1 and f2[0].level == "severe", [(x.level, x.title) for x in f2]


def test_table_missing_warns_not_severe(tmp_path):
    cal = _cal_days("20260101", "20261231")
    repo = _mk(tmp_path, cal, with_table=False)
    f = cdg.check_fund_holding_freshness(repo, datetime(2026, 11, 30, 22, 35))
    assert len(f) == 1 and f[0].level == "warn" and "表缺失" in f[0].title


def test_empty_table_is_severe(tmp_path):
    cal = _cal_days("20260101", "20261231")
    repo = _mk(tmp_path, cal, [])
    f = cdg.check_fund_holding_freshness(repo, datetime(2026, 11, 30, 22, 35))
    assert len(f) == 1 and f[0].level == "severe" and "无任何数据" in f[0].title


def test_db_missing_or_calendar_missing_skips(tmp_path):
    # 无 public_fund.db
    (tmp_path / "data").mkdir(parents=True)
    (tmp_path / "data" / "trade_dates.txt").write_text("20261130\n", encoding="utf-8")
    assert cdg.check_fund_holding_freshness(tmp_path, datetime(2026, 11, 30, 22, 35)) == []
    # 有库无历
    repo = _mk(tmp_path / "c", [], ["20260630"], with_cal=False)
    assert cdg.check_fund_holding_freshness(repo, datetime(2026, 11, 30, 22, 35)) == []


def test_registered_in_run():
    """注册守卫: run() 必须调用新 checker(否则自测全绿但生产不跑 = 没接线)。"""
    src = (ROOT / "scripts" / "check_data_gap_alerts.py").read_text(encoding="utf-8")
    run_block = src[src.index("def run(repo: Path"):src.index("def run_deploy_gate")]
    assert "check_fund_holding_freshness(repo, today)" in run_block