# -*- coding: utf-8 -*-
"""数据卫生批(2026-11-30)自验: 陈旧指标键停写/查询排除 + qvix aux 降噪。

覆盖:
① fetchers.STALE_METRIC_IDS 清单(invalid_metric + 5 个旧 a_bj_* 键);
② 写入侧 runner.upsert_metric/upsert_metrics_many 拒写陈旧键(在连库之前就 raise, 不触生产 DB);
③ 查询侧 queries.metric_series 显式排除陈旧键, 正常键不受影响;
④ index_backfill.series_gap_log_status: 主源正常(qvix_aux + 有 rows)或已补到新数据 → ok;
   真没补到(缺口仍在) → warn; 无问题标签 → None。

跑法: python3 -m pytest -q scripts/tests/test_data_hygiene_stale_keys_20261130.py
"""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
sys.path.insert(0, str(Path(__file__).absolute().parent.parent.parent))

from app.collector import fetchers, index_backfill, runner  # noqa: E402
from app import queries  # noqa: E402
from app.compute import normalize  # noqa: E402

OLD_BJ = {"a_bj_zt_count", "a_bj_dt_count", "a_bj_up_count", "a_bj_down_count", "a_bj_amount"}


def test_stale_list_is_single_source():
    assert "invalid_metric" in fetchers.STALE_METRIC_IDS
    assert OLD_BJ <= fetchers.STALE_METRIC_IDS
    # 现行 a_bj_width_* 不得误列(否则北交所宽度卡直接断供)
    assert not any(k.startswith("a_bj_width_") for k in fetchers.STALE_METRIC_IDS)


def test_write_side_rejects_stale_before_db_touch():
    # guard 在任何 get_conn() 之前 → 不会连生产库
    for mid in ("invalid_metric", "a_bj_zt_count"):
        with pytest.raises(ValueError, match="write-disabled"):
            runner.upsert_metric("20261130", mid, 1.0)
        with pytest.raises(ValueError, match="write-disabled"):
            runner.upsert_metrics_many(mid, [("20261130", 1.0)])


def test_query_side_excludes_stale_keys():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE daily_metric (date TEXT, metric_id TEXT, value REAL)")
    for mid in ("invalid_metric", "a_bj_zt_count", "a_width_zt_count", "ind_turn_sw_801010"):
        conn.execute("INSERT INTO daily_metric VALUES ('20261130', ?, 1.0)", (mid,))
    conn.commit()
    assert queries.metric_series(conn, "invalid_metric", "20260101", "20261231") == []
    assert queries.metric_series(conn, "a_bj_zt_count", "20260101", "20261231") == []
    assert queries.metric_series(conn, "usdcnh", "20260101", "20261231") == []
    assert len(queries.metric_series(conn, "a_width_zt_count", "20260101", "20261231")) == 1
    assert len(queries.metric_series(conn, "ind_turn_sw_801010", "20260101", "20261231")) == 1


def test_second_read_path_normalize_excludes_stale(monkeypatch, tmp_path):
    """审查 F6: normalize.load_metric_series/load_metric_value 也必须排除陈旧键。"""
    path = tmp_path / "normalize.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE daily_metric (date TEXT, metric_id TEXT, value REAL)")
    for mid in ("invalid_metric", "a_bj_zt_count", "a_width_zt_count"):
        conn.execute("INSERT INTO daily_metric VALUES ('20261130', ?, 1.0)", (mid,))
    conn.commit()
    conn.close()

    def _conn():
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(normalize, "get_conn", _conn)
    assert normalize.load_metric_series("invalid_metric").empty
    assert normalize.load_metric_series("a_bj_zt_count").empty
    assert len(normalize.load_metric_series("a_width_zt_count")) == 1
    assert normalize.load_metric_value("a_bj_zt_count").empty
    assert len(normalize.load_metric_value("a_width_zt_count")) == 1


def test_qvix_aux_warn_downgraded_when_primary_normal():
    aux = "qvix_aux_unavailable: index_option_300etf_qvix target=20261127; sse target unavailable; rv target unavailable"
    rows = [("20261125", 24.0), ("20261126", 24.01), ("20261127", 24.02)]
    # 主源已覆盖 DB 最新日 20261126, 仅当日(20261127) just_date 辅助源不可用 = 每日预期形态 → ok
    assert index_backfill.series_gap_log_status(aux, rows, [], latest="20261126") == "ok"
    # 主源完全无数据(真断供) → warn 保留
    assert index_backfill.series_gap_log_status(aux, [], [], latest="20261126") == "warn"
    # 主源自身也没覆盖 DB 最新日(停更) → 不降噪, warn
    assert index_backfill.series_gap_log_status(aux, [("20261120", 24.0)], [], latest="20261126") == "warn"
    # 已补到更新数据 → ok
    assert index_backfill.series_gap_log_status("error=timeout", rows, [("20261127", 1.0)], latest="20261126") == "ok"
    # 真错误且没补到 → warn
    assert index_backfill.series_gap_log_status("error=timeout", rows, [], latest="20261126") == "warn"
    # 无问题标签 → 不记
    assert index_backfill.series_gap_log_status("ok", rows, [], latest="20261126") is None