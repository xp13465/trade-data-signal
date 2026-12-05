# -*- coding: utf-8 -*-
"""nextday_reconcile --dry-run 字节级零写回归(2026-12-05, feat/dryrun-zero-write-20261205)。

修复背景(调研实锤三个写面, 修前仅「数据行零写」, 文件 md5 每轮必变):
  ① db.init_db → ensure_schema 无条件 DROP/CREATE 4 视图 + commit → 只重写 DB
    文件头 3 个计数器字节(dump 逐位全等);
  ② broker/mock_client.py 状态文件缺失时 __init__ _save() 首建;
  ③ broker/io_log.py 默认 logger(未显式关) → dry-run 每轮 append
    today_entrusts/today_trades 2 行。

修复(只动 dry-run 分支, 写模式逐行不变):
  dry-run 改 db.connect(跳过 ensure_schema);mock 状态文件缺失 → exit 2 不隐式建;
  main() dry-run 分支禁用默认 broker IO logger;未初始化/不存在的库 → exit 2 不静默建库。

回归断言 = 任务书事先写定的证据用例:
  init 后基线 md5 M0, 连跑两轮 dry-run 后 M1/M2 逐位相同;mock 状态不隐式建;
  IO 日志零新增;新库/0 字节空库 dry-run → exit 2;写模式 IO 日志行为不变(仍 2 行)。
"""
import hashlib
import json
from pathlib import Path

import pytest

import nextday_reconcile as rec
import sim_trade_db as db


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def _make_ready_db(tmp_path: Path) -> Path:
    """init 已初始化库 + 生成 mock 状态文件(setup 阶段的写面, 不计入零写断言)。"""
    from broker.mock_client import MockBroker

    dbp = tmp_path / "sim.db"
    db.init_db(str(dbp)).close()
    MockBroker(scenario="low_open", date="20260106", state_path=str(dbp) + ".mock_broker.json")
    return dbp


def _main_argv(dbp: Path, log_dir: Path, *extra: str) -> list[str]:
    return ["--date", "20260106", "--db", str(dbp), "--log-dir", str(log_dir), *extra]


def test_dry_run_byte_level_zero_write(tmp_path, monkeypatch):
    """两轮 dry-run 后 DB md5 逐位不变 + mock 状态不变 + IO 日志零新增。"""
    import broker.io_log as io_log

    dbp = _make_ready_db(tmp_path)
    state = Path(str(dbp) + ".mock_broker.json")
    # 显式开 IO 日志目录(压过 pytest 默认关), 才能证明「dry-run 分支禁用」真生效
    monkeypatch.setenv("EXEC_BROKER_IO_LOG_DIR", str(tmp_path / "iologs"))
    m0, s0 = _md5(dbp), _md5(state)
    saved = io_log._default_logger
    try:
        assert rec.main(_main_argv(dbp, tmp_path / "logs", "--dry-run")) == 0
        assert rec.main(_main_argv(dbp, tmp_path / "logs", "--dry-run")) == 0
    finally:
        io_log.set_default_logger(saved)  # 还原进程级默认 logger, 不污染同进程其他用例
    assert _md5(dbp) == m0, "两轮 dry-run 后 DB 文件 md5 必须逐位不变"
    assert _md5(state) == s0, "mock 状态文件必须逐位不变"
    assert not list((tmp_path / "iologs").glob("exec_broker_io_*.jsonl")), "dry-run 必须零落 IO 日志"


def test_dry_run_missing_db_exit2_without_creating_file(tmp_path):
    """不存在的库 dry-run → exit 2, 且不得静默建库(含 0 字节空文件)。"""
    missing = tmp_path / "nope.db"
    assert rec.main(_main_argv(missing, tmp_path / "logs", "--dry-run")) == 2
    assert not missing.exists(), "dry-run 不得静默创建 DB 文件"


def test_dry_run_uninitialized_empty_db_exit2_bytes_unchanged(tmp_path):
    """已存在但未初始化的 0 字节库 dry-run → exit 2, 文件保持 0 字节。"""
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert rec.main(_main_argv(empty, tmp_path / "logs", "--dry-run")) == 2
    assert empty.read_bytes() == b"", "0 字节空库 dry-run 报错后必须保持 0 字节"


def test_dry_run_missing_mock_state_exit2_not_created(tmp_path, capsys):
    """mock 状态文件缺失 + dry-run → 干净 FAIL exit 2, 不隐式创建状态文件。"""
    dbp = tmp_path / "sim.db"
    db.init_db(str(dbp)).close()
    m0 = _md5(dbp)
    state = Path(str(dbp) + ".mock_broker.json")
    with pytest.raises(SystemExit) as exc:
        rec.main(_main_argv(dbp, tmp_path / "logs", "--dry-run"))
    assert exc.value.code == 2
    assert "mock 状态文件不存在" in capsys.readouterr().err
    assert not state.exists(), "dry-run 不得隐式创建 mock 状态文件"
    assert _md5(dbp) == m0, "FAIL 路径也不得动 DB 文件"


def test_write_mode_io_log_unchanged(tmp_path, monkeypatch):
    """写模式不受 dry-run 禁用影响: 仍按原行为落 today_entrusts/today_trades 2 行。"""
    dbp = _make_ready_db(tmp_path)
    iolog_dir = tmp_path / "iologs"
    monkeypatch.setenv("EXEC_BROKER_IO_LOG_DIR", str(iolog_dir))
    assert rec.main(_main_argv(dbp, tmp_path / "logs", "--force", "--notify-dry-run")) == 0
    files = list(iolog_dir.glob("exec_broker_io_*.jsonl"))
    assert len(files) == 1, files
    actions = {json.loads(line)["action"] for line in
               files[0].read_text(encoding="utf-8").splitlines()}
    assert actions == {"today_entrusts", "today_trades"}, actions
