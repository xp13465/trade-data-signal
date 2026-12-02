# -*- coding: utf-8 -*-
"""G12: nextday_plan R2 上传「假失败/原子性」修复用例(2026-12-03)。

覆盖:
  ① 3/3 核验到位 ⇒ rc=0(即使批量上传退出码非 0);
  ② 前 2 个到位、第 3 个缺失 ⇒ 只对缺失文件补传一次, 补传后到位 ⇒ rc=0 且不告警;
  ③ 补传后仍缺失 ⇒ rc=1 且告警正文含缺失清单;
  ④ 等锁超时但文件已到位 ⇒ rc=0, 不发 severe(不再把超时静默判死);
  ⑤ 核验不可用 ⇒ 维持按上传退出码判(不假绿、不误降级)。
零真实网络/零真实外发:subprocess.run 与 upload_r2.s3_head 全部打桩。
"""
import subprocess
import sys
import types
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import nextday_plan_generator as m  # noqa: E402

FILES = ["nextday_plan.json", "auto_trade_steps.json", "signal_kelly_day_snapshot.json"]
T = "20261202"


@pytest.fixture
def logged(monkeypatch):
    lines = []
    monkeypatch.setattr(m, "log", lambda msg: lines.append(str(msg)))  # 自动还原, 不污染后续用例
    return lines


@pytest.fixture
def alerts(monkeypatch):
    records = []
    monkeypatch.setattr(m, "_severe_alert", lambda s, b: records.append((s, b)))
    return records


def _seq(*states):
    """按顺序返回核验结果: 每个元素是 states dict。"""
    it = iter(states)

    def _verify(_files):
        return next(it), None
    return _verify


def _states(**overrides):
    base = {f: "ok" for f in FILES}
    base.update(overrides)
    return base


def test_confirm_all_present_no_repair(logged, monkeypatch):
    calls = []
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: calls.append(a[0]) or types.SimpleNamespace(returncode=0, stdout="", stderr=""),
        TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(m, "_r2_verify_files", _seq(_states()))
    rc, detail = m._r2_confirm_after_upload(FILES, T, m.log, initial_rc=0, budget_s=60)
    assert rc == 0 and "3/3" in detail and not calls


def test_partial_three_repair_success_returns_zero(logged, monkeypatch):
    missing = "signal_kelly_day_snapshot.json"
    monkeypatch.setattr(m, "_r2_verify_files",
                        _seq(_states(**{missing: "missing"}), _states()))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(run=fake_run,
                                                               TimeoutExpired=subprocess.TimeoutExpired))
    rc, detail = m._r2_confirm_after_upload(FILES, T, m.log, initial_rc=1, budget_s=60)
    assert rc == 0 and "补传 1 个" in detail
    assert len(calls) == 1 and calls[0][-1] == missing  # 只补缺失那个, 不重传全部


def test_repair_failure_still_missing_returns_one(logged, monkeypatch):
    missing = "auto_trade_steps.json"
    monkeypatch.setattr(m, "_r2_verify_files",
                        _seq(_states(**{missing: "missing"}), _states(**{missing: "missing"})))
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="put fail"),
        TimeoutExpired=subprocess.TimeoutExpired))
    rc, detail = m._r2_confirm_after_upload(FILES, T, m.log, initial_rc=1, budget_s=60)
    assert rc == 1 and missing in detail


def test_verify_unavailable_keeps_initial_rc(logged, monkeypatch):
    monkeypatch.setattr(m, "_r2_verify_files", lambda _f: ({}, "导入失败"))
    rc0, _ = m._r2_confirm_after_upload(FILES, T, m.log, initial_rc=0, budget_s=60)
    rc1, detail = m._r2_confirm_after_upload(FILES, T, m.log, initial_rc=1, budget_s=60)
    assert rc0 == 0 and rc1 == 1 and "核验不可用" in detail


# ── 端到端(打桩子进程): _uphold_plan_r2_upload 的三条主路径 ──────────────────
def _timeout_exc():
    exc = subprocess.TimeoutExpired(cmd=["python"], timeout=480)
    exc.stdout = b""
    exc.stderr = b"waiting lock"
    return exc


def test_upload_timeout_but_files_present_returns_zero(logged, alerts, monkeypatch):
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: (_ for _ in ()).throw(_timeout_exc()),
        TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(m, "_r2_verify_files", _seq(_states()))
    assert m._uphold_plan_r2_upload(FILES, T) == 0
    assert alerts == [] and any("超时但核验确认全部到位" in x for x in logged)


def test_upload_partial_repaired_returns_zero_no_alert(logged, alerts, monkeypatch):
    missing = "nextday_plan.json"
    state = {"verify_calls": 0}

    def verify(_files):
        state["verify_calls"] += 1
        return _states(**({missing: "missing"} if state["verify_calls"] == 1 else {})), None

    monkeypatch.setattr(m, "_r2_verify_files", verify)
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=lambda cmd, **k: types.SimpleNamespace(returncode=0, stdout="ok", stderr=""),
        TimeoutExpired=subprocess.TimeoutExpired))
    assert m._uphold_plan_r2_upload(FILES, T) == 0
    assert alerts == []


def test_upload_partial_still_missing_returns_one_with_alert(logged, alerts, monkeypatch):
    monkeypatch.setattr(m, "_r2_verify_files", lambda _f: (_states(**{"auto_trade_steps.json": "missing"}), None))
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=lambda cmd, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="put fail"),
        TimeoutExpired=subprocess.TimeoutExpired))
    assert m._uphold_plan_r2_upload(FILES, T) == 1
    assert len(alerts) == 1
    subject, body = alerts[0]
    assert "R2 上传失败" in subject and "auto_trade_steps.json" in body


def test_timeout_missing_persists_alerts_with_missing_list(logged, alerts, monkeypatch):
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: (_ for _ in ()).throw(_timeout_exc()),
        TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(m, "_r2_verify_files",
                        lambda _f: (_states(**{"signal_kelly_day_snapshot.json": "missing"}), None))
    monkeypatch.setattr(m, "build_lock_timeout_diag",
                        lambda *a, **k: ("DIAG", "[告警] 等锁超时", "BODY"))
    assert m._uphold_plan_r2_upload(FILES, T) == 1
    assert len(alerts) == 1
    subject, body = alerts[0]
    assert subject == "[告警] 等锁超时"
    assert "signal_kelly_day_snapshot.json" in body


# ── _r2_verify_files: 真实大小比对(假 upload_r2 模块) ──────────────────────────
def _install_fake_upload_r2(monkeypatch, sizes):
    fake = types.ModuleType("upload_r2")
    fake.BUCKET = "test-bucket"

    def s3_head(key, bucket=None, with_len=False):
        name = key.split("data/", 1)[1]
        if name not in sizes:
            return 404, "", None
        return 200, "etag", sizes[name]
    fake.s3_head = s3_head
    monkeypatch.setitem(sys.modules, "upload_r2", fake)
    return fake


def test_verify_files_matches_size(tmp_path, monkeypatch):
    data = tmp_path / "static-site" / "data"
    data.mkdir(parents=True)
    (data / "a.json").write_text("12345")
    (data / "b.json").write_text("x")
    monkeypatch.setattr(m, "REPO", tmp_path)
    _install_fake_upload_r2(monkeypatch, {"a.json": 5, "b.json": 99})  # b 大小不一致
    states, err = m._r2_verify_files(["a.json", "b.json", "c.json"])  # c 本地缺失
    assert err is None
    assert states == {"a.json": "ok", "b.json": "missing", "c.json": "missing"}