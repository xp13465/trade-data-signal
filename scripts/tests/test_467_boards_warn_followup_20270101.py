# -*- coding: utf-8 -*-
"""#467 收尾 T1(2027-01-01): boards 段失败也写 collect_log warn(与 _collect_one_index
P2-1 同病同修, runner.py boards 循环)。

修复前: boards 段 collect_board 失败/异常只 append details, 不进 collect_log ⇒
前端采集健康度(queries.collect_health)与 checker 26 看门狗均不可见。
修复后: 失败写 warn(metric_id=b["type"]), 成功路径行为不变(§23.7)。

L69: 被测代码读本地库 ⇒ 显式钉库(monkeypatch app.db.DB_PATH 到 tmp, 建全 schema)。
"""

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).absolute().parent.parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app.db as app_db  # noqa: E402
from app.collector import fetchers, runner  # noqa: E402


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    """钉库: app.db.DB_PATH → tmp 库(建全 schema), 不依赖机器状态(L69)。"""
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(app_db, "DB_PATH", db_path)
    monkeypatch.setattr(app_db, "_schema_ensured", False)
    conn = app_db.get_conn()
    conn.commit()
    conn.close()
    return db_path


_BOARDS = [{"type": "concept", "name": "概念板块", "func": "x", "top": 5, "enabled": True}]


def _cfg_boards(monkeypatch, boards):
    monkeypatch.setattr(fetchers, "load_config", lambda: {"boards": boards})


def _read_collect_log(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT metric_id, status, message FROM collect_log ORDER BY id").fetchall()
    finally:
        conn.close()


def test_boards_fail_writes_warn(tmp_db, monkeypatch):
    """collect_board 返回空(失败) ⇒ collect_log 写一条 warn(metric=board type)。"""
    _cfg_boards(monkeypatch, _BOARDS)
    monkeypatch.setattr(fetchers, "collect_board", lambda b, d: ([], "东财 empty/err"))
    runner.run(date="20270101", verbose=False, steps=["boards"])
    logs = _read_collect_log(tmp_db)
    assert logs == [("concept", "warn", "板块采集失败: 东财 empty/err")], logs


def test_boards_exception_writes_warn(tmp_db, monkeypatch):
    """collect_board 抛异常 ⇒ collect_log 写 warn(含异常类型名), 不冒泡断链。"""
    _cfg_boards(monkeypatch, _BOARDS)
    def _boom(b, d):
        raise RuntimeError("反爬拦截")
    monkeypatch.setattr(fetchers, "collect_board", _boom)
    runner.run(date="20270101", verbose=False, steps=["boards"])
    logs = _read_collect_log(tmp_db)
    assert logs and logs[0][0] == "concept" and logs[0][1] == "warn", logs
    assert "板块采集异常" in logs[0][2] and "RuntimeError" in logs[0][2], logs


def test_boards_success_path_unchanged(tmp_db, monkeypatch):
    """成功路径行为不变(§23.7): 不新增 collect_log 记录, details 照旧 ok。"""
    _cfg_boards(monkeypatch, _BOARDS)
    monkeypatch.setattr(fetchers, "collect_board", lambda b, d: (["r1", "r2"], "ok"))
    monkeypatch.setattr(runner, "upsert_board_rows", lambda rows: None)
    res = runner.run(date="20270101", verbose=False, steps=["boards"])
    assert _read_collect_log(tmp_db) == []  # 成功不落账(与修复前一致)
    board_detail = [d for d in res["details"] if d[0] == "concept"]
    assert board_detail == [("concept", "ok", "2 rows")], res["details"]
