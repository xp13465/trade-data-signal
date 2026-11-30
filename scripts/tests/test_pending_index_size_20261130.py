# -*- coding: utf-8 -*-
"""check_pending_index_size.py 单测(2026-11-30 P3-6)。

覆盖:小文件通过 / 超 300KB WARN(默认不阻断、--strict 阻断)/ 「最近更新(前)」段>5 WARN。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "check_pending_index_size.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_pending_index_size", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _write(root: Path, content: str) -> Path:
    p = root / "docs" / "pending-features-index.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def test_small_index_passes(tmp_path, capsys):
    mod = _load()
    _write(tmp_path, "# 索引\n\n> **最近更新(前)**:一\n> **最近更新(前)**:二\n")
    assert mod.main(["--root", str(tmp_path)]) == 0
    assert "WARN" not in capsys.readouterr().out


def test_oversize_warns_but_does_not_block(tmp_path, capsys):
    mod = _load()
    _write(tmp_path, "x" * (mod.MAX_BYTES + 1))
    assert mod.main(["--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "WARN" in out and "300KB" in out
    assert mod.main(["--root", str(tmp_path), "--strict"]) == 1


def test_history_sections_over_five_warns(tmp_path, capsys):
    mod = _load()
    lines = ["# 索引"] + [f"> **最近更新(前)**:第{i}段" for i in range(1, 7)]
    _write(tmp_path, "\n".join(lines) + "\n")
    assert mod.main(["--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "WARN" in out and "段" in out


def test_five_history_sections_still_passes(tmp_path, capsys):
    mod = _load()
    lines = ["# 索引"] + [f"> **最近更新(前)**:第{i}段" for i in range(1, 6)]
    _write(tmp_path, "\n".join(lines) + "\n")
    assert mod.main(["--root", str(tmp_path), "--strict"]) == 0
    assert "WARN" not in capsys.readouterr().out


def test_missing_index_fails(tmp_path, capsys):
    mod = _load()
    assert mod.main(["--root", str(tmp_path)]) == 1
    assert "FAIL" in capsys.readouterr().out