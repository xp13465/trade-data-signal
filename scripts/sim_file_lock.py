# -*- coding: utf-8 -*-
"""sim_file_lock.py — 模拟交易账本/执行器的单写者文件锁(批 3b G8b/⑤)。

锁粒度与失败行为(交付报告同款口径):
- **按对象加锁**: 账本侧锁 ``<db 路径>.lock``(四阶段共享一把, 同一 sim_trade.db 同一时刻
  只允许一个写阶段进程);执行器侧锁 ``<auto_trade_steps.json 路径>.lock``(state 文件写者唯一)。
- **非阻塞**: ``acquire(path)`` 拿不到锁立即返回 None, 调用方按 fail-loud 处理(exit 3,
  提示「另一个进程正在写」), **不排队等**——定时任务撞车时宁可本轮显式失败, 也不让两进程
  交错读-改-写把状态写坏/双下单。
- **`--dry-run` 不加锁**: 只读演练不写库, 不参与竞争。
- 锁文件本身是空文件(由 lock 持有者创建, 不删), 崩溃后内核自动释放 flock, 无残留死锁。

用法::

    with sim_file_lock.acquire(db_path + ".lock") as ok:
        if not ok:
            return 3
        ...
"""
from __future__ import annotations

import fcntl
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Iterator


def lock_path_for(target: str | Path) -> Path:
    """固定锁文件路径: ``<target>.lock``(不放 /tmp, 与对象同目录便于人工排查)。"""
    return Path(str(target) + ".lock")


def try_acquire(target: str | Path) -> tuple[bool, object]:
    """非阻塞锁: 返回 (是否拿到, 释放句柄)。拿到时句柄是文件对象, 用完必须 close 释放。

    供需要「跨多步过程持锁」的调用方(执行器 run 全程)使用;拿不到返回 (False, None)。
    """
    path = lock_path_for(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False, None
    return True, handle


def release(handle: object | None) -> None:
    """释放 try_acquire 持有的锁并关闭文件句柄(幂等)。"""
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
    finally:
        handle.close()  # type: ignore[attr-defined]


@contextmanager
def acquire(target: str | Path) -> Iterator[bool]:
    """非阻塞独占 flock。yield True=已持有; False=别的进程持有(调用方应 fail-loud)。"""
    path = lock_path_for(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle: IO[str] | None = None
    try:
        handle = open(path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        if handle is not None:
            handle.close()