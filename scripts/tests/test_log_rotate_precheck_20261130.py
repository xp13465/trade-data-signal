# -*- coding: utf-8 -*-
"""磁盘 75% 预清理(旧日志 gzip 轮转)自验 —— 2026-11-30 体检 P3-4。

覆盖:
- 超龄 *.log → 压缩为 *.log.gz, 内容逐字节保留(gunzip 可恢复, 非删除), 原 .log 移除;
- 未超龄日志不动;
- 已有同名 .gz 时跳过, 不覆盖;
- dry-run 只统计不落盘;
- 日志目录不存在 → 正常返回 log_dir_missing, 不报错。

跑法: python3 -m pytest -q scripts/tests/test_log_rotate_precheck_20261130.py
"""
import gzip
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
import log_rotate_precheck as lrp  # noqa: E402


def _age(path: Path, days: float) -> None:
    ts = time.time() - days * 86400
    os.utime(path, (ts, ts))


def test_rotates_old_logs_only(tmp_path):
    old = tmp_path / "old.log"
    old.write_text("历史日志内容\nline2\n", encoding="utf-8")
    _age(old, 30)
    fresh = tmp_path / "fresh.log"
    fresh.write_text("活跃日志\n", encoding="utf-8")

    summary = lrp.rotate_old_logs(tmp_path, min_age_days=14)
    assert summary["rotated"] == 1
    assert summary["failed"] == []
    assert not old.exists()
    gz = tmp_path / "old.log.gz"
    assert gz.exists()
    with gzip.open(gz, "rt", encoding="utf-8") as f:
        assert f.read() == "历史日志内容\nline2\n"
    # 未超龄日志原样保留
    assert fresh.exists() and not (tmp_path / "fresh.log.gz").exists()


def test_existing_gz_not_overwritten(tmp_path):
    old = tmp_path / "dup.log"
    old.write_text("x" * 100, encoding="utf-8")
    _age(old, 30)
    existing = tmp_path / "dup.log.gz"
    existing.write_bytes(b"keep-me")

    summary = lrp.rotate_old_logs(tmp_path, min_age_days=14)
    assert summary["rotated"] == 0
    assert summary["skipped_existing"] == 1
    assert existing.read_bytes() == b"keep-me"
    assert old.exists()  # 原文件未被删(有 .gz 存在时不冒险)


def test_dry_run_touches_nothing(tmp_path):
    old = tmp_path / "dry.log"
    old.write_text("abc", encoding="utf-8")
    _age(old, 30)
    summary = lrp.rotate_old_logs(tmp_path, min_age_days=14, dry_run=True)
    assert summary["rotated"] == 1
    assert old.exists()
    assert not (tmp_path / "dry.log.gz").exists()


def test_missing_dir_is_not_error(tmp_path):
    summary = lrp.rotate_old_logs(tmp_path / "nope", min_age_days=14)
    assert summary["reason"] == "log_dir_missing"
    assert summary["failed"] == []


# ── schedule_monitor.sh 内嵌 python 的 75% 钩子(ast 提取真源码, 不重写第二份)──
def _extract_disk_preclean(tmp_path, platform="linux"):
    import ast
    import types
    sh = Path(__file__).absolute().parent.parent / "schedule_monitor.sh"
    src = sh.read_text(encoding="utf-8")
    body = src.split("<<'PYEOF'", 1)[1].split("\n", 1)[1].split("\nPYEOF", 1)[0]
    tree = ast.parse(body)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "_disk_preclean")
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "scripts" / "log_rotate_precheck.py").write_text("# stub\n", encoding="utf-8")
    calls = []

    class _FakeSubprocess:
        @staticmethod
        def run(args, **kwargs):
            calls.append((list(args), kwargs))
            return types.SimpleNamespace(returncode=0, stdout='{"rotated":0}', stderr="")

    ns = {"sys": types.SimpleNamespace(platform=platform, executable="/usr/bin/python3",
                                        stderr=__import__("sys").stderr),
          "REPO": tmp_path, "LOG_DIR": tmp_path / "data" / "logs",
          "Path": Path, "subprocess": _FakeSubprocess,
          "print": lambda *a, **k: None, "_disk_preclean_done": False}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "schedule_monitor.sh", "exec"), ns)
    return ns, calls


def test_monitor_hook_invokes_rotation_on_linux(tmp_path):
    ns, calls = _extract_disk_preclean(tmp_path, platform="linux")
    ns["_disk_preclean"]()
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[1].endswith("scripts/log_rotate_precheck.py")
    assert args[2] == "--log-dir"
    assert kwargs.get("timeout") == 180
    ns["_disk_preclean"]()  # 本轮只做一次
    assert len(calls) == 1


def test_monitor_hook_skips_on_darwin(tmp_path):
    ns, calls = _extract_disk_preclean(tmp_path, platform="darwin")
    ns["_disk_preclean"]()
    assert calls == []


def test_monitor_call_point_requires_75_percent():
    """审查 F5③: 钩子调用点本身(静态守卫)—— 只有 >=75% 才调 _disk_preclean。"""
    src = (Path(__file__).absolute().parent.parent / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert "DISK_PRECLEAN_PCT = 75.0" in src
    assert "if _disk_pct is not None and _disk_pct >= DISK_PRECLEAN_PCT:" in src
    # 调用点紧跟在阈值判断之后(同一 for 循环内)
    tail = src.split("if _disk_pct is not None and _disk_pct >= DISK_PRECLEAN_PCT:", 1)[1]
    assert "_disk_preclean()" in tail[:200]