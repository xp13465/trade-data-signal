# -*- coding: utf-8 -*-
"""test_lock_watchdog_20261130.py — 盘中快照锁看门狗单测(体检 P2-4 测试盲区).

覆盖 lock_watchdog.check_lock_alive 五分支(docstring 1-5)+ main() 退出码契约:
  [A] 锁文件不存在 → (False, lock_file_not_exist), main exit 0(可继续)
  [B] lsof 有持锁进程且进程存活 → (True, process_holding_lock_pid=), main exit 1(跳过, 不砸锁)
  [C] lsof 有进程但进程已死 → (False, lsof_found_dead_pid=), main exit 0 + 删锁
  [D] lsof 不存在 → 退回 mtime: 超过阈值(stale) → 死锁
  [E] lsof 超时 → 退回 mtime: 新建文件 → 按死锁处理
  [F] --dry-run 死锁 → exit 0 但**不删锁**
  [G] 活锁 dry-run 不适用分支: 活锁一律 exit 1(防止误删真实持锁进程的锁)

⚠️ 全部 subprocess/os.kill 打桩, 不调用真实 lsof, 不碰任何生产锁文件(§18 L48 零外发精神)。
⚠️ conftest §④: import 放函数体内。
"""
import importlib
import subprocess
import sys
from pathlib import Path


def _mod():
    return importlib.import_module("lock_watchdog")


def _lsof_stdout(pid: str) -> str:
    return ("COMMAND   PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME\n"
            f"python3  {pid} user    3r   REG    1,2       42 1234 /tmp/lock\n")


def _fake_run(stdout="", raises=None):
    def _run(cmd, capture_output=False, text=False, timeout=None):
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
    return _run


def test_missing_lock_returns_can_continue(tmp_path, capsys):
    m = _mod()
    lock = tmp_path / "none.lock"
    assert m.check_lock_alive(lock) == (False, "lock_file_not_exist")
    assert m.main.__name__ == "main"  # 模块真加载


def test_live_holder_returns_alive(tmp_path, monkeypatch):
    m = _mod()
    lock = tmp_path / "live.lock"
    lock.write_text("")
    monkeypatch.setattr(m.subprocess, "run", _fake_run(_lsof_stdout("4242")))
    monkeypatch.setattr(m.os, "kill", lambda pid, sig: None)
    alive, reason = m.check_lock_alive(lock)
    assert alive is True
    assert reason == "process_holding_lock_pid=4242"


def test_dead_holder_returns_dead(tmp_path, monkeypatch):
    m = _mod()
    lock = tmp_path / "dead.lock"
    lock.write_text("")

    def _kill(pid, sig):
        raise ProcessLookupError()

    monkeypatch.setattr(m.subprocess, "run", _fake_run(_lsof_stdout("4242")))
    monkeypatch.setattr(m.os, "kill", _kill)
    alive, reason = m.check_lock_alive(lock)
    assert alive is False
    assert reason.startswith("lsof_found_dead_pid=")


def test_lsof_missing_stale_by_mtime(tmp_path, monkeypatch):
    m = _mod()
    lock = tmp_path / "old.lock"
    lock.write_text("")
    import os as _os
    import time as _time
    old = _time.time() - 700  # > STALE_THRESHOLD(600)
    _os.utime(lock, (old, old))
    monkeypatch.setattr(m.subprocess, "run", _fake_run(raises=FileNotFoundError()))
    alive, reason = m.check_lock_alive(lock)
    assert alive is False
    assert reason.startswith("stale_by_mtime_age=")


def test_lsof_timeout_fresh_file_treated_dead(tmp_path, monkeypatch):
    m = _mod()
    lock = tmp_path / "fresh.lock"
    lock.write_text("")
    monkeypatch.setattr(m.subprocess, "run",
                        _fake_run(raises=subprocess.TimeoutExpired(cmd="lsof", timeout=10)))
    alive, reason = m.check_lock_alive(lock)
    assert alive is False
    assert reason.startswith("no_lsof_holder_age=")


def test_main_no_lock_exit0(tmp_path, monkeypatch, capsys):
    m = _mod()
    lock = tmp_path / "none.lock"
    monkeypatch.setattr(sys, "argv", ["lock_watchdog.py", str(lock)])
    assert m.main() == 0
    assert "锁文件不存在" in capsys.readouterr().err


def test_main_live_exit1_keeps_lock(tmp_path, monkeypatch, capsys):
    m = _mod()
    lock = tmp_path / "live.lock"
    lock.write_text("")
    monkeypatch.setattr(m.subprocess, "run", _fake_run(_lsof_stdout("777")))
    monkeypatch.setattr(m.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(sys, "argv", ["lock_watchdog.py", str(lock)])
    assert m.main() == 1
    assert lock.exists(), "活锁被误删"
    assert "跳过" in capsys.readouterr().err


def test_main_dead_exit0_removes_lock(tmp_path, monkeypatch):
    m = _mod()
    lock = tmp_path / "dead.lock"
    lock.write_text("")

    def _kill(pid, sig):
        raise ProcessLookupError()

    monkeypatch.setattr(m.subprocess, "run", _fake_run(_lsof_stdout("888")))
    monkeypatch.setattr(m.os, "kill", _kill)
    monkeypatch.setattr(sys, "argv", ["lock_watchdog.py", str(lock)])
    assert m.main() == 0
    assert not lock.exists(), "死锁未被清理"


def test_main_dry_run_dead_keeps_lock(tmp_path, monkeypatch, capsys):
    m = _mod()
    lock = tmp_path / "dead.lock"
    lock.write_text("")

    def _kill(pid, sig):
        raise ProcessLookupError()

    monkeypatch.setattr(m.subprocess, "run", _fake_run(_lsof_stdout("999")))
    monkeypatch.setattr(m.os, "kill", _kill)
    monkeypatch.setattr(sys, "argv", ["lock_watchdog.py", str(lock), "--dry-run"])
    assert m.main() == 0
    assert lock.exists(), "dry-run 不应删锁"
    assert "DRY RUN" in capsys.readouterr().err