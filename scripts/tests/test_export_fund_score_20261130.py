# -*- coding: utf-8 -*-
"""test_export_fund_score_20261130.py — 公募评分导出单测(体检 P2-4 测试盲区).

用临时 sqlite fixture 构造 fund_score + fund_basic 最小表, 真跑查询/写盘/主流程:
  [A] _query_top_funds: 只取最新 score_date、composite_score 降序、NULL 分排除、
      LEFT JOIN 缺 fund_basic 仍保留、benchmark_text 改名不覆盖 benchmark、""→None
  [B] _row_to_dict: sqlite3.Row → dict, 空串转 None
  [C] _write_json: payload {date,count,method,data}; 原子写不留 .tmp 残留; 无数据 method=None
  [D] _write_json 异常路径: 序列化失败清理 .tmp 并上抛
  [E] main(): 端到端产出 fund_score.json + fund_score_top.json; 空表 WARN 且不落盘
  [F] fixture 形状断言: 行 key 集合与 SELECT 列一一对应(防字段漂移)

⚠️ 不连生产 DB/public_fund.db(monkeypatch DB_PATH/STATIC_DATA_DIR→tmp)。
⚠️ conftest §④: import 放函数体内。
"""
import importlib
import json
import sqlite3
import sys


SCORE_COLS = (
    "fund_code TEXT, score_date TEXT, composite_score REAL, star_rating INTEGER, "
    "score_return REAL, score_risk_adjusted REAL, score_drawdown REAL, "
    "score_stability REAL, score_scale REAL, score_fee REAL, sharpe REAL, "
    "sortino REAL, calmar REAL, information_ratio REAL, alpha REAL, "
    "manager_score REAL, m1_tenure REAL, m2_scale REAL, m3_perf_stability REAL, "
    "m4_drawdown REAL, m5_coherence REAL, m6_focus REAL, kelly_fraction REAL, "
    "half_kelly_position REAL, kelly_win_rate REAL, kelly_win_loss_ratio REAL, "
    "kelly_tier TEXT, market_adjustment REAL, final_suggestion TEXT, benchmark TEXT, "
    "score_method TEXT, data_completeness REAL, update_date TEXT"
)
BASIC_COLS = (
    "fund_code TEXT PRIMARY KEY, fund_name TEXT, fund_type TEXT, fund_company TEXT, "
    "fund_manager TEXT, setup_date TEXT, scale REAL, management_fee REAL, "
    "custody_fee REAL, purchase_fee REAL, strategy TEXT, benchmark TEXT"
)

EXPECTED_KEYS = {
    "fund_code", "fund_name", "fund_type", "fund_company", "fund_manager",
    "setup_date", "scale", "management_fee", "custody_fee", "purchase_fee",
    "strategy", "benchmark_text", "composite_score", "star_rating",
    "score_return", "score_risk_adjusted", "score_drawdown", "score_stability",
    "score_scale", "score_fee", "sharpe", "sortino", "calmar",
    "information_ratio", "alpha", "manager_score", "m1_tenure", "m2_scale",
    "m3_perf_stability", "m4_drawdown", "m5_coherence", "m6_focus",
    "kelly_fraction", "half_kelly_position", "kelly_win_rate",
    "kelly_win_loss_ratio", "kelly_tier", "market_adjustment",
    "final_suggestion", "benchmark", "score_method", "data_completeness",
    "update_date",
}


def _mod():
    return importlib.import_module("export_fund_score")


def _make_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(f"CREATE TABLE fund_score ({SCORE_COLS})")
    conn.execute(f"CREATE TABLE fund_basic ({BASIC_COLS})")
    conn.execute(
        "INSERT INTO fund_score (fund_code, score_date, composite_score, score_method, benchmark) "
        "VALUES ('000001', '2026-11-28', 50.0, 'old', 'x')"
    )
    conn.execute(
        "INSERT INTO fund_score (fund_code, score_date, composite_score, score_method, benchmark) "
        "VALUES ('000002', '2026-11-29', 80.0, 'm1', '000300')"
    )
    conn.execute(
        "INSERT INTO fund_score (fund_code, score_date, composite_score, score_method, benchmark) "
        "VALUES ('000003', '2026-11-29', 90.0, 'm1', '000905')"
    )
    conn.execute(
        "INSERT INTO fund_score (fund_code, score_date, composite_score, score_method) "
        "VALUES ('000004', '2026-11-29', NULL, 'm1')"
    )
    conn.execute(
        "INSERT INTO fund_basic (fund_code, fund_name, fund_type, fund_company, benchmark) "
        "VALUES ('000002', '基金二', '股票型', '', '沪深300指数')"
    )
    conn.execute(
        "INSERT INTO fund_basic (fund_code, fund_name, fund_type, fund_company, benchmark) "
        "VALUES ('000003', '基金三', '混合型', '公司三', '中证500指数')"
    )
    conn.commit()
    return conn


def test_query_top_funds_shape_and_order(tmp_path):
    m = _mod()
    conn = _make_db(tmp_path / "f.db")
    try:
        rows = m._query_top_funds(conn, 10)
    finally:
        conn.close()
    assert [r["fund_code"] for r in rows] == ["000003", "000002"]
    for r in rows:
        assert set(r.keys()) == EXPECTED_KEYS
    top, second = rows
    assert top["benchmark"] == "000905" and top["benchmark_text"] == "中证500指数"
    assert second["benchmark_text"] == "沪深300指数"
    assert second["fund_company"] is None, "空串应转 None"
    assert second["score_method"] == "m1"


def test_query_keeps_left_join_missing_basic(tmp_path):
    m = _mod()
    db = tmp_path / "f.db"
    conn = _make_db(db)
    conn.execute(
        "INSERT INTO fund_score (fund_code, score_date, composite_score, score_method) "
        "VALUES ('000009', '2026-11-29', 70.0, 'm1')"
    )
    conn.commit()
    rows = m._query_top_funds(conn, 10)
    conn.close()
    codes = [r["fund_code"] for r in rows]
    assert "000009" in codes
    r9 = next(r for r in rows if r["fund_code"] == "000009")
    assert r9["fund_name"] is None


def test_write_json_payload_and_atomic(tmp_path, monkeypatch):
    m = _mod()
    monkeypatch.setattr(m, "STATIC_DATA_DIR", tmp_path)
    data = [{"score_method": "m1", "fund_code": "1"}]
    size = m._write_json("fund_score.json", data, "2026-11-29", "头部")
    assert size > 0
    payload = json.loads((tmp_path / "fund_score.json").read_text(encoding="utf-8"))
    assert payload["date"] == "2026-11-29"
    assert payload["count"] == 1
    assert payload["method"] == "m1"
    assert payload["data"] == data
    assert list(tmp_path.glob("*.tmp*")) == [], "原子写残留 .tmp"

    m._write_json("empty.json", [], "2026-11-29", "空")
    empty = json.loads((tmp_path / "empty.json").read_text(encoding="utf-8"))
    assert empty["count"] == 0 and empty["method"] is None


def test_write_json_cleans_tmp_on_failure(tmp_path, monkeypatch):
    import types

    m = _mod()

    def _boom(*a, **k):
        raise ValueError("serialize fail")

    monkeypatch.setattr(m, "STATIC_DATA_DIR", tmp_path)
    # 只替换模块引用的 json 对象(避免污染全局 json 模块), _write_json 只用 json.dumps
    monkeypatch.setattr(m, "json", types.SimpleNamespace(dumps=_boom))
    try:
        m._write_json("fund_score.json", [{"score_method": "m1"}], "2026-11-29", "x")
    except ValueError:
        pass
    else:
        raise AssertionError("序列化失败应上抛")
    assert list(tmp_path.glob("*.tmp*")) == []


def test_main_end_to_end(tmp_path, monkeypatch, capsys):
    m = _mod()
    db = tmp_path / "f.db"
    _make_db(db).close()
    out_dir = tmp_path / "out"

    def _factory():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(m, "get_conn", _factory)
    monkeypatch.setattr(m, "STATIC_DATA_DIR", out_dir)
    monkeypatch.setattr(sys, "argv", ["export_fund_score.py", "--top-n", "10"])
    m.main()
    full = json.loads((out_dir / "fund_score.json").read_text(encoding="utf-8"))
    top = json.loads((out_dir / "fund_score_top.json").read_text(encoding="utf-8"))
    assert full["count"] == 2 and top["count"] == 2
    assert full["date"] == "2026-11-29"
    assert [r["fund_code"] for r in full["data"]] == ["000003", "000002"]


def test_main_empty_table_warns_no_files(tmp_path, monkeypatch, capsys):
    m = _mod()
    db = tmp_path / "empty.db"
    conn = sqlite3.connect(db)
    conn.execute(f"CREATE TABLE fund_score ({SCORE_COLS})")
    conn.execute(f"CREATE TABLE fund_basic ({BASIC_COLS})")
    conn.commit()
    conn.close()
    out_dir = tmp_path / "out"

    def _factory():
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(m, "get_conn", _factory)
    monkeypatch.setattr(m, "STATIC_DATA_DIR", out_dir)
    monkeypatch.setattr(sys, "argv", ["export_fund_score.py"])
    m.main()
    assert "WARN" in capsys.readouterr().out
    assert not (out_dir / "fund_score.json").exists()