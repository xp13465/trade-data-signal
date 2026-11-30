# -*- coding: utf-8 -*-
"""test_systemd_timeout_gradient_audit_20261130.py — 超时梯度审计纯逻辑单测(体检 P2-4).

覆盖 systemd_timeout_gradient_audit 的纯函数 + 三种 CLI 模式行为:
  [A] unit_field_map: key=value 多重集解析(重复 key 保序), 注释/空行忽略
  [B] exec_script: *.sh → basename; .py/空 → None
  [C] inner_serial_sum: 无 run_to → (None,0); 单段; 多段求和; for 循环倍增; 嵌套 for 乘积
  [D] _set_diffs / _doc_vs_units_diffs: 逐字段差异 + 单边 unit
  [E] snapshot_sync: 一致→0 / 漂移→1 / 快照缺失或空→2
  [F] main --dump 梯度: 外层>内层→0; 外层<=内层→1; 非 .sh→不计 FAIL; .sh 无 run_to→不计 FAIL

⚠️ 纯函数/临时目录输入, 只读真实脚本目录(monkeypatched REPO→tmp), 不碰 /etc/systemd。
⚠️ conftest §④: import 放函数体内。
"""
import importlib
from pathlib import Path


def _mod():
    return importlib.import_module("systemd_timeout_gradient_audit")


def test_unit_field_map_multiset():
    m = _mod()
    text = ("# comment\n"
            "TimeoutStartSec=300\n"
            "Environment=A=1\n"
            "Environment=B=2\n"
            "not a kv line\n")
    d = m.unit_field_map(text)
    assert d["TimeoutStartSec"] == ["300"]
    assert d["Environment"] == ["A=1", "B=2"]
    assert "not a kv line" not in d


def test_unit_field_map_accepts_list():
    m = _mod()
    d = m.unit_field_map(["X=1\n", "Y=2\n"])
    assert d == {"X": ["1"], "Y": ["2"]}


def test_exec_script():
    m = _mod()
    assert m.exec_script("ExecStart=/bin/bash /a/b/foo.sh") == "foo.sh"
    assert m.exec_script("ExecStart=/usr/bin/python3 /a/b/foo.py") is None
    assert m.exec_script("") is None
    assert m.exec_script("Other=1") is None


def _write_script(tmp_path: Path, name: str, body: str) -> None:
    p = tmp_path / "scripts" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def test_inner_serial_sum_none_and_simple(tmp_path, monkeypatch):
    m = _mod()
    monkeypatch.setattr(m, "REPO", str(tmp_path))
    _write_script(tmp_path, "no_wd.sh", "echo hi\n")
    assert m.inner_serial_sum("no_wd.sh") == (None, 0)
    _write_script(tmp_path, "simple.sh", "run_to 100\nrun_to 50\n")
    assert m.inner_serial_sum("simple.sh") == (150, 2)
    assert m.inner_serial_sum("missing.sh") == (None, 0)


def test_inner_serial_sum_loop_multiplier(tmp_path, monkeypatch):
    m = _mod()
    monkeypatch.setattr(m, "REPO", str(tmp_path))
    # for 2 项 → run_to 50 计 100, 合计 100+100=200
    _write_script(tmp_path, "loop.sh",
                  "run_to 100\nfor _D in a b; do\n  run_to 50\ndone\n")
    assert m.inner_serial_sum("loop.sh") == (200, 2)
    # 嵌套 for 2×2 → run_to 10 计 40
    _write_script(tmp_path, "nested.sh",
                  "for x in a b; do\n  for y in c d; do\n    run_to 10\n  done\ndone\n")
    assert m.inner_serial_sum("nested.sh") == (40, 1)


def test_set_diffs_and_doc_vs_units():
    m = _mod()
    a = {"trade-a.service": "TimeoutStartSec=300\nEnvironment=X=1\n"}
    b = {"trade-a.service": "TimeoutStartSec=300\n", "trade-b.service": "TimeoutStartSec=90\n"}
    diffs, only_a, only_b = m._set_diffs(a, b)
    assert diffs == [("trade-a.service", "Environment", ["X=1"], None)]
    assert only_a == []
    assert only_b == ["trade-b.service"]

    order = ["trade-a.service"]
    doc_units = {"trade-a.service": ["TimeoutStartSec=200"]}
    units = {"trade-a.service": "TimeoutStartSec=300"}
    diffs2, only_doc, only_auth = m._doc_vs_units_diffs(order, doc_units, units)
    assert diffs2 == [("trade-a.service", "TimeoutStartSec", ["200"], ["300"])]
    assert only_doc == []
    assert only_auth == []


def _args(**kw):
    import types
    base = dict(snapshot=None, dump=None)
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_snapshot_sync_pass_drift_missing(tmp_path, capsys):
    m = _mod()
    snap = tmp_path / "snap.txt"
    snap.write_text("@@@FILE:trade-a.service\nTimeoutStartSec=300\n", encoding="utf-8")
    units = {"trade-a.service": "TimeoutStartSec=300\n"}
    assert m.snapshot_sync(_args(snapshot=str(snap)), units) == 0

    units_drift = {"trade-a.service": "TimeoutStartSec=999\n"}
    assert m.snapshot_sync(_args(snapshot=str(snap)), units_drift) == 1

    assert m.snapshot_sync(_args(snapshot=str(tmp_path / "nope.txt")), units) == 2
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert m.snapshot_sync(_args(snapshot=str(empty)), units) == 2


def _dump(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "dump.txt"
    p.write_text(text, encoding="utf-8")
    return p


def test_main_gradient_pass_and_fail(tmp_path, monkeypatch):
    m = _mod()
    monkeypatch.setattr(m, "REPO", str(tmp_path))
    _write_script(tmp_path, "wd.sh", "run_to 100\n")
    ok = _dump(tmp_path,
               "@@@FILE:trade-a.service\n"
               "ExecStart=/bin/bash /x/scripts/wd.sh\nTimeoutStartSec=300\n")
    assert m.main(["--dump", str(ok)]) == 0

    bad = _dump(tmp_path,
                "@@@FILE:trade-a.service\n"
                "ExecStart=/bin/bash /x/scripts/wd.sh\nTimeoutStartSec=100\n")
    assert m.main(["--dump", str(bad)]) == 1


def test_main_non_shell_and_no_inner_not_fail(tmp_path, monkeypatch):
    m = _mod()
    monkeypatch.setattr(m, "REPO", str(tmp_path))
    _write_script(tmp_path, "no_wd.sh", "echo hi\n")
    d = _dump(tmp_path,
              "@@@FILE:trade-py.service\n"
              "ExecStart=/usr/bin/python3 /x/y.py\nTimeoutStartSec=10\n"
              "@@@FILE:trade-sh.service\n"
              "ExecStart=/bin/bash /x/scripts/no_wd.sh\nTimeoutStartSec=10\n")
    assert m.main(["--dump", str(d)]) == 0