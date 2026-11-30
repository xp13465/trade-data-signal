# -*- coding: utf-8 -*-
"""collector 脚手架去重(P3-5)行为等价测试。

被测:`app/collector/db_common.py` 单实现 + 6 个 collector 的 thin wrapper。
断言口径(新旧逐项对齐,见 db_common 模块 docstring 表):
  - get_conn:sqlite3.connect 的 timeout、row_factory、journal_mode/synchronous/
    busy_timeout 三个 PRAGMA 的**实际生效值**逐项相等;
  - init_db:executescript 建表 + 迁移列(etf/public_fund)+ wal_checkpoint 行为;
  - _now:6 个模块统一指向 db_common.now_iso。
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import pytest

from app.collector import db_common

# (模块名, 库路径属性, 期望 row_factory, 期望 synchronous PRAGMA 值, 期望 busy_timeout ms)
CONN_SPECS = [
    ("baostock_daily", "STOCK_DB_PATH", sqlite3.Row, 1, 10000),
    ("mootdx_daily", "STOCK_DB_PATH", sqlite3.Row, 1, 10000),
    ("stock_daily", "STOCK_DB_PATH", sqlite3.Row, 1, 10000),
    ("fapi_daily", "DB_PATH", None, 1, 10000),
    ("etf_national_team", "DB_PATH", sqlite3.Row, 2, 30000),  # 原版不设 synchronous ⇒ 默认 FULL
    ("public_fund", "DB_PATH", sqlite3.Row, 2, 30000),  # 原版不设 synchronous ⇒ 默认 FULL
]


def _load(mod_name: str):
    try:
        return __import__(f"app.collector.{mod_name}", fromlist=["*"])
    except ModuleNotFoundError as exc:
        # CI 只装 pytest/pyyaml/certifi/numpy/pandas/pyarrow(见 ci.yml ⑧);baostock/mootdx
        # 是可选采集依赖,本地 venv 有、CI 没有。这两个模块与 stock_daily 共用同一套
        # db_common 参数组合(busy_timeout=10000/Row/NORMAL),CI 由 stock_daily 参数覆盖;
        # 本机仍真跑这两个模块,不丢覆盖。禁写死「本机有无」=> 按实际 ImportError 跳过。
        if exc.name in {"baostock", "mootdx"}:
            pytest.skip(
                f"CI 未安装可选采集依赖 {exc.name};{mod_name} 与 stock_daily 共用 db_common 参数组合"
            )
        raise


@pytest.mark.parametrize("mod_name,path_attr,row_factory,synchronous,busy_ms", CONN_SPECS)
def test_get_conn_params_match_original(
    monkeypatch, tmp_path, mod_name, path_attr, row_factory, synchronous, busy_ms
):
    """真实建连接后读回 PRAGMA,逐项等于原实现参数。"""
    mod = _load(mod_name)
    monkeypatch.setattr(mod, path_attr, tmp_path / f"{mod_name}.db")

    conn = mod.get_conn()
    try:
        assert conn.row_factory is row_factory
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == synchronous
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == busy_ms
    finally:
        conn.close()


@pytest.mark.parametrize("mod_name,path_attr", [(s[0], s[1]) for s in CONN_SPECS])
def test_connect_timeout_matches_original(monkeypatch, tmp_path, mod_name, path_attr):
    """sqlite3.connect 的 timeout 参数:6 模块默认都是 10.0(public_fund 另有调用方覆盖用例)。"""
    mod = _load(mod_name)
    db_file = tmp_path / f"{mod_name}.db"
    monkeypatch.setattr(mod, path_attr, db_file)
    recorded = {}

    class _FakeConn:
        def execute(self, sql):
            return self

        def close(self):
            pass

    def _fake_connect(db_path, timeout=5.0):
        recorded["db_path"] = Path(db_path) if not isinstance(db_path, Path) else db_path
        recorded["timeout"] = timeout
        return _FakeConn()

    monkeypatch.setattr(db_common.sqlite3, "connect", _fake_connect)
    conn = mod.get_conn()
    try:
        assert recorded["db_path"] == db_file
        assert recorded["timeout"] == 10.0
    finally:
        conn.close()


def test_public_fund_timeout_semantics(monkeypatch):
    """public_fund 原语义:connect timeout 封顶 10s, busy_timeout 按调用方 timeout 毫秒。"""
    from app import collector

    mod = collector.public_fund
    recorded = {}

    class _FakeConn:
        row_factory = None

        def execute(self, sql):
            recorded.setdefault("pragmas", []).append(sql)
            return self

        def close(self):
            recorded["closed"] = True

    def _fake_connect(db_path, timeout=5.0):
        recorded["db_path"] = db_path
        recorded["timeout"] = timeout
        return _FakeConn()

    monkeypatch.setattr(db_common.sqlite3, "connect", _fake_connect)
    conn = mod.get_conn(timeout=5)
    assert recorded["db_path"] == mod.DB_PATH
    assert recorded["timeout"] == 5.0  # min(10, 5)
    assert "PRAGMA busy_timeout=5000;" in recorded["pragmas"]
    assert conn.row_factory is sqlite3.Row


# (模块名, 路径属性, 建表后应存在的表, 迁移后应存在的列(表, 列))
INIT_SPECS = [
    ("baostock_daily", "STOCK_DB_PATH", "baostock_daily_raw", None),
    ("mootdx_daily", "STOCK_DB_PATH", "mootdx_daily_raw", None),
    ("stock_daily", "STOCK_DB_PATH", "stock_daily_raw", None),
    ("fapi_daily", "DB_PATH", "fapi_daily_raw", None),
    ("etf_national_team", "DB_PATH", "etf_daily", ("etf_daily", "accum_nav")),
    ("public_fund", "DB_PATH", "fund_basic", ("fund_basic", "fund_company")),
]


@pytest.mark.parametrize("mod_name,path_attr,table,migrated", INIT_SPECS)
def test_init_db_creates_schema_and_migrations(monkeypatch, tmp_path, mod_name, path_attr, table, migrated):
    """init_db 真建库:表存在;etf/public_fund 的迁移列也在(证明 migrate+checkpoint 路径未丢)。"""
    mod = _load(mod_name)
    db_file = tmp_path / f"{mod_name}.db"
    monkeypatch.setattr(mod, path_attr, db_file)

    mod.init_db()
    mod.init_db()  # 二次调用幂等(建表 IF NOT EXISTS / 迁移列已存在跳过)

    conn = sqlite3.connect(db_file)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert table in names
        if migrated is not None:
            tbl, col = migrated
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})")}
            assert col in cols
    finally:
        conn.close()


def test_connect_closes_on_pragma_failure(monkeypatch, tmp_path):
    """PRAGMA 失败时关闭连接再抛(原仅 public_fund 有;统一后其余模块不泄漏连接)。"""
    recorded = {"closed": False}

    class _FakeConn:
        def execute(self, sql):
            raise sqlite3.OperationalError("boom")

        def close(self):
            recorded["closed"] = True

    monkeypatch.setattr(db_common.sqlite3, "connect", lambda *a, **k: _FakeConn())
    with pytest.raises(sqlite3.OperationalError):
        db_common.connect(tmp_path / "x.db")
    assert recorded["closed"] is True


@pytest.mark.parametrize(
    "mod_name",
    [
        "bj_width",
        "cleanup_d3d2",
        "futures_position",
        "industry_width",
        "runner",
        "width_history",
    ],
)
def test_now_single_implementation(mod_name):
    """6 份逐字相同的 _now 统一指向 db_common.now_iso。"""
    mod = _load(mod_name)
    assert mod._now is db_common.now_iso
    dt.datetime.fromisoformat(mod._now())  # 输出可被 fromisoformat 解析(与原实现同格式)