"""collector 数据库/时间通用脚手架单实现(2026-11-30 P3-5 去重)。

背景:6 个 collector 各维护一份 get_conn/init_db,连接参数(超时、row_factory、
synchronous、busy_timeout)有细微差异,另有 6 份完全相同的 `_now`。改连接参数要改
6 处,漏改即行为不一致。本模块按「逐文件参数对齐」抽出单实现,各 collector 保留
原来的 thin wrapper(函数名/签名不变,外部 `from ... import get_conn` 不受影响):

| 模块 | 库路径 | connect timeout | row_factory | synchronous | busy_timeout |
|---|---|---|---|---|---|
| baostock_daily | STOCK_DB_PATH | 10 | Row | NORMAL | 10000 |
| mootdx_daily | STOCK_DB_PATH | 10 | Row | NORMAL | 10000 |
| stock_daily | STOCK_DB_PATH | 10 | Row | NORMAL | 10000 |
| fapi_daily | DB_PATH | 10 | 默认 tuple | NORMAL | 10000 |
| etf_national_team | DB_PATH | 10 | Row | 默认(不设) | 30000 |
| public_fund | DB_PATH | min(10, timeout) | Row | 默认(不设) | max(1, int(timeout*1000)) |

`init_db` 差异:四个简单模块 = executescript + commit;etf/public_fund 额外跑
迁移函数 + `wal_checkpoint(TRUNCATE)`。
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path


def now_iso() -> str:
    """本地时间 ISO 串。6 份原 `_now` 逐字相同的单实现。"""
    return dt.datetime.now().isoformat()


def connect(
    db_path: Path,
    *,
    timeout: float = 10.0,
    connect_timeout: float | None = None,
    row_factory: bool = True,
    synchronous: bool = False,
    busy_timeout_ms: int | None = None,
) -> sqlite3.Connection:
    """按原 6 份 get_conn 的参数组合建连接。

    - timeout:sqlite3.connect 的默认超时;connect_timeout 显式给时优先(public_fund 用
      `min(10, timeout)`,其余传默认 timeout)。
    - row_factory:True = sqlite3.Row(fapi_daily 原版不设,fapi 传 False)。
    - synchronous:True = `PRAGMA synchronous=NORMAL`(etf_national_team 原版不设)。
    - busy_timeout_ms:省略时按 `max(1, int(timeout*1000))`。
    建连后任一 PRAGMA 失败都会关闭连接再抛(原仅 public_fund 有,统一后其余模块少了
    一个失败时的连接泄漏,正常路径行为不变)。
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=timeout if connect_timeout is None else connect_timeout)
    try:
        if row_factory:
            conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        if synchronous:
            conn.execute("PRAGMA synchronous=NORMAL;")
        busy = max(1, int(timeout * 1000)) if busy_timeout_ms is None else busy_timeout_ms
        conn.execute(f"PRAGMA busy_timeout={busy};")
        return conn
    except Exception:
        conn.close()
        raise


def init_schema(
    conn_factory,
    schema: str,
    *,
    migrate=None,
    checkpoint: bool = False,
) -> None:
    """建表(executescript)+ 可选列迁移 + 可选 WAL checkpoint,结束必关连接。

    conn_factory 传各模块自己的 get_conn,保证库路径/PRAGMA 走同一套参数。
    """
    conn = conn_factory()
    try:
        conn.executescript(schema)
        if migrate is not None:
            migrate(conn)
        conn.commit()
        if checkpoint:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()