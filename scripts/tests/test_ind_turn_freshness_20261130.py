# -*- coding: utf-8 -*-
"""31 行业换手率 ind_turn_* 日期同步机检自验 —— 2026-11-30 体检 P2-1。

背景: 17:50 core 采集时 baostock 当日日线未回补, ind_turn 永久落后 1 天;
turnover_backfill 21:10 回补后重算当日值。本 checker 兜底「重算没跑/再次停更」:
lag(=最近交易日 - ind_turn MAX(date)) > 2 交易日 → warn; 覆盖不足(<31 行业)也 warn。

跑法: python3 -m pytest -q scripts/tests/test_ind_turn_freshness_20261130.py
"""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
import check_data_gap_alerts as cdg  # noqa: E402

DATES = ["20261120", "20261123", "20261124", "20261125", "20261126", "20261127"]
IDS = [f"ind_turn_sw_{i:06d}" for i in range(31)]


def _repo(tmp_path, latest="20261127", ids=IDS):
    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    conn = sqlite3.connect(data / "sentiment.db")
    conn.execute("CREATE TABLE daily_metric (date TEXT, metric_id TEXT, value REAL, "
                 "source TEXT, updated_at TEXT, PRIMARY KEY (date, metric_id))")
    for mid in ids:
        conn.execute("INSERT INTO daily_metric(date,metric_id,value) VALUES (?,?,?)",
                     (latest, mid, 1.0))
    conn.commit()
    conn.close()
    return tmp_path


def test_current_day_no_finding(tmp_path):
    repo = _repo(tmp_path, latest="20261127")
    assert cdg.check_ind_turn_freshness(repo, datetime(2026, 11, 27, 22, 35)) == []


def test_one_trading_day_lag_no_finding(tmp_path):
    # 21:10 重算尚未完成时(22:35 检查)最多落后 1 交易日, 不告警
    repo = _repo(tmp_path, latest="20261126")
    assert cdg.check_ind_turn_freshness(repo, datetime(2026, 11, 27, 22, 35)) == []


def test_over_two_trading_days_warns(tmp_path):
    repo = _repo(tmp_path, latest="20261124")
    findings = cdg.check_ind_turn_freshness(repo, datetime(2026, 11, 27, 22, 35))
    assert len(findings) == 1
    assert findings[0].key == cdg.IND_TURN_KEY
    assert findings[0].level == "warn"
    assert "3 个交易日未更新" in findings[0].title


def test_missing_coverage_warns(tmp_path):
    repo = _repo(tmp_path, latest="20261127", ids=IDS[:20])
    findings = cdg.check_ind_turn_freshness(repo, datetime(2026, 11, 27, 22, 35))
    assert any("20/31" in f.title for f in findings)


def test_non_trading_day_skipped(tmp_path):
    repo = _repo(tmp_path, latest="20261124")
    # 周六不在 trade_dates 中 → 不判
    assert cdg.check_ind_turn_freshness(repo, datetime(2026, 11, 28, 22, 35)) == []


def test_no_rows_is_severe(tmp_path):
    repo = _repo(tmp_path, latest="20261127", ids=[])
    findings = cdg.check_ind_turn_freshness(repo, datetime(2026, 11, 27, 22, 35))
    assert len(findings) == 1 and findings[0].level == "severe"