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
    monkeypatch.setattr(m, "_severe_alert",
                        lambda s, b, **kw: records.append((s, b)))
    return records


def _seq(*states):
    """按顺序返回核验结果: 每个元素是 states dict。"""
    it = iter(states)

    def _verify(_files, **kwargs):  # deadline=... 由被测代码传入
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
    monkeypatch.setattr(m, "_r2_verify_files", lambda _f, **k: ({}, "导入失败"))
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

    def verify(_files, **k):
        state["verify_calls"] += 1
        return _states(**({missing: "missing"} if state["verify_calls"] == 1 else {})), None

    monkeypatch.setattr(m, "_r2_verify_files", verify)
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=lambda cmd, **k: types.SimpleNamespace(returncode=0, stdout="ok", stderr=""),
        TimeoutExpired=subprocess.TimeoutExpired))
    assert m._uphold_plan_r2_upload(FILES, T) == 0
    assert alerts == []


def test_upload_partial_still_missing_returns_one_with_alert(logged, alerts, monkeypatch):
    monkeypatch.setattr(m, "_r2_verify_files", lambda _f, **k: (_states(**{"auto_trade_steps.json": "missing"}), None))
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
                        lambda _f, **k: (_states(**{"signal_kelly_day_snapshot.json": "missing"}), None))
    monkeypatch.setattr(m, "build_lock_timeout_diag",
                        lambda *a, **k: ("DIAG", "[告警] 等锁超时", "BODY"))
    assert m._uphold_plan_r2_upload(FILES, T) == 1
    assert len(alerts) == 1
    subject, body = alerts[0]
    assert subject == "[告警] 等锁超时"
    assert "signal_kelly_day_snapshot.json" in body


# ── 降级占位: 模拟 r2_lock_probe 不可用 ───────────────────────────────────────
def test_fallback_diag_accepts_deadline_without_typeerror():
    """复审回归: 占位签名必须与真实实现对齐 —— 带 deadline= 调用不得 TypeError。"""
    out = m._fallback_build_lock_timeout_diag(
        _timeout_exc(),
        lock_path="/tmp/x.lock",
        lock_paths=[("global", "/tmp/x.lock")],
        log_path="/tmp/x.log",
        date_tag=T,
        subject_prefix="[告警] 次日买入计划 R2",
        source="nextday_plan_generator.py",
        file_names=FILES,
        deadline=m.time.monotonic() + 5,
    )
    assert len(out) == 3
    assert "r2_lock_probe 不可用" in out[0]


def test_import_failure_degrades_to_simple_alert_without_typeerror(logged, alerts, monkeypatch):
    """模拟 r2_lock_probe 导入失败: 走 R2 收尾路径 ⇒ 不抛 TypeError, 简单告警照发,
    缺失清单先落日志(便于事后对照告警)。"""
    monkeypatch.setitem(sys.modules, "r2_lock_probe", None)  # 屏蔽模块 ⇒ from ... import 必失败
    diag, paths = m._load_lock_probe()
    assert diag is m._fallback_build_lock_timeout_diag
    assert paths(include_domains=True) == []
    monkeypatch.setattr(m, "build_lock_timeout_diag", diag)
    monkeypatch.setattr(m, "lock_paths_from_env", paths)
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: (_ for _ in ()).throw(_timeout_exc()),
        TimeoutExpired=subprocess.TimeoutExpired))
    missing = "signal_kelly_day_snapshot.json"
    monkeypatch.setattr(m, "_r2_verify_files",
                        lambda _f, **k: (_states(**{missing: "missing"}), None))

    assert m._uphold_plan_r2_upload(FILES, T) == 1
    assert len(alerts) == 1
    _subject, body = alerts[0]
    assert "r2_lock_probe 未能导入" in body and missing in body
    # 缺失清单必须先落到日志(诊断/告警路径之前), 再发简单告警
    idx_missing = next(i for i, line in enumerate(logged)
                       if "仍缺失" in line and missing in line)
    idx_diag = next(i for i, line in enumerate(logged) if "r2_lock_probe 不可用" in line)
    assert idx_missing < idx_diag


# ── _r2_verify_files: ETag(内容 md5)/大小比对(假 upload_r2 模块) ────────────────
def _install_fake_upload_r2(monkeypatch, remote, *, sleep_timeouts=False):
    """remote = {file: bytes} 表示 R2 上的实际内容; file 不在此字典 = 404。

    s3_head 返回「单 PUT 语义」的 ETag = 内容 md5 + Content-Length;
    sleep_timeouts=True 时按调用方传入的 timeout 睡满(模拟「HEAD 极慢」)。
    """
    import hashlib
    import time

    fake = types.ModuleType("upload_r2")
    fake.BUCKET = "test-bucket"
    seen_timeouts = []

    def s3_head(key, bucket=None, with_len=False, timeout=None, attempts=5):
        name = key.split("data/", 1)[1]
        seen_timeouts.append((name, timeout, attempts))
        if sleep_timeouts and timeout:
            time.sleep(timeout)
        if name not in remote:
            return 404, None, None
        payload = remote[name]
        return 200, hashlib.md5(payload).hexdigest(), len(payload)
    fake.s3_head = s3_head
    fake.seen_timeouts = seen_timeouts
    monkeypatch.setitem(sys.modules, "upload_r2", fake)
    return fake


def _write_local(tmp_path, mapping):
    data = tmp_path / "static-site" / "data"
    data.mkdir(parents=True, exist_ok=True)
    for name, payload in mapping.items():
        (data / name).write_text(payload)


def test_verify_files_matches_content_md5(tmp_path, monkeypatch):
    _write_local(tmp_path, {"a.json": "12345", "b.json": "x"})
    monkeypatch.setattr(m, "REPO", tmp_path)
    # a 内容一致 → ok; b 内容不同 → missing; c 本地缺失 → missing
    _install_fake_upload_r2(monkeypatch, {"a.json": b"12345", "b.json": b"y" * 99})
    states, err = m._r2_verify_files(["a.json", "b.json", "c.json"])
    assert err is None
    assert states == {"a.json": "ok", "b.json": "missing", "c.json": "missing"}


def test_verify_files_same_size_different_content_is_missing(tmp_path, monkeypatch):
    """F3: 同尺寸不同内容(远端旧对象)必须判 missing, 不许按大小判到位。"""
    _write_local(tmp_path, {"nextday_plan.json": '{"date":"20261203"}'})
    monkeypatch.setattr(m, "REPO", tmp_path)
    _install_fake_upload_r2(monkeypatch, {"nextday_plan.json": b'{"date":"20261202"}'})
    states, _ = m._r2_verify_files(["nextday_plan.json"])
    assert states == {"nextday_plan.json": "missing"}


def test_verify_files_multipart_etag_falls_back_to_size(tmp_path, monkeypatch):
    """multipart ETag 形如 `<md5>-N` 不是内容 md5 ⇒ 回退比大小(与 verify-r2 同口径)。"""
    _write_local(tmp_path, {"a.json": "12345"})
    monkeypatch.setattr(m, "REPO", tmp_path)
    fake = types.ModuleType("upload_r2")
    fake.BUCKET = "test-bucket"
    fake.s3_head = lambda key, bucket=None, with_len=False, timeout=None, attempts=5: (
        200, "d41d8cd98f00b204e9800998ecf8427e-3", 5)
    monkeypatch.setitem(sys.modules, "upload_r2", fake)
    states, _ = m._r2_verify_files(["a.json"])
    assert states == {"a.json": "ok"}


def test_verify_files_passes_short_head_timeout(tmp_path, monkeypatch):
    """F1: 核验期 HEAD 必须显式传短超时 + 单次尝试, 不继承云上 600s HTTP 超时。"""
    _write_local(tmp_path, {f: "x" for f in FILES})
    monkeypatch.setattr(m, "REPO", tmp_path)
    fake = _install_fake_upload_r2(monkeypatch, {})
    m._r2_verify_files(FILES, deadline=m.time.monotonic() + 30)
    assert len(fake.seen_timeouts) == 3
    for _name, timeout, attempts in fake.seen_timeouts:
        assert attempts == 1
        assert timeout is not None and timeout <= m._R2_HEAD_TIMEOUT_S


def test_same_size_stale_triggers_repair(logged, monkeypatch, tmp_path):
    """F3: 同尺寸陈旧对象 ⇒ 判缺失并触发补传;补传后仍陈旧 ⇒ rc=1 且清单点名。"""
    _write_local(tmp_path, {f: "same-bytes" for f in FILES})           # 9 字节
    monkeypatch.setattr(m, "REPO", tmp_path)
    _install_fake_upload_r2(monkeypatch, {f: b"diff-byte" for f in FILES})  # 等长 9 字节, 内容不同
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
        run=fake_run, TimeoutExpired=subprocess.TimeoutExpired))
    rc, detail = m._r2_confirm_after_upload(FILES, T, m.log, initial_rc=1, budget_s=30)
    assert rc == 1
    assert len(calls) == len(FILES)          # 三份都判缺失 ⇒ 都触发补传
    assert all(f in detail for f in FILES)   # 补传后仍缺失 ⇒ 清单点名


def test_confirm_total_budget_all_missing_slow_head(logged, monkeypatch):
    """F1 证据用例: 3 个全缺 + HEAD 睡满超时 ⇒ 整段耗时 < 预算, rc=1, 清单完整。"""
    import tempfile
    import time
    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        _write_local(tp, {f: "x" for f in FILES})
        monkeypatch.setattr(m, "REPO", tp)
        _install_fake_upload_r2(monkeypatch, {}, sleep_timeouts=True)
        monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
            run=lambda *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr=""),
            TimeoutExpired=subprocess.TimeoutExpired))
        budget = 3
        started = time.monotonic()
        rc, detail = m._r2_confirm_after_upload(
            FILES, T, m.log, initial_rc=1, budget_s=budget)
        elapsed = time.monotonic() - started
    assert rc == 1
    assert elapsed < budget + 1.5, f"核验+补传+再核验耗时 {elapsed:.2f}s 超预算 {budget}s"
    for f in FILES:
        assert f in detail


def test_confirm_total_budget_slow_repair(logged, monkeypatch):
    """F1 证据用例: 补传子进程睡满超时 + 失败 ⇒ 总耗时仍 < 预算, rc=1 且清单完整。"""
    import tempfile
    import time
    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        _write_local(tp, {f: "x" for f in FILES})
        monkeypatch.setattr(m, "REPO", tp)
        # R2 全部 404(快), 补传子进程按 timeout 睡满后失败
        _install_fake_upload_r2(monkeypatch, {})

        def slow_run(cmd, **kwargs):
            time.sleep(kwargs.get("timeout") or 0)
            return types.SimpleNamespace(returncode=1, stdout="", stderr="put fail")
        monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
            run=slow_run, TimeoutExpired=subprocess.TimeoutExpired))
        budget = 4
        started = time.monotonic()
        rc, detail = m._r2_confirm_after_upload(
            FILES, T, m.log, initial_rc=1, budget_s=budget)
        elapsed = time.monotonic() - started
    assert rc == 1
    assert elapsed < budget + 1.5, f"补传耗时 {elapsed:.2f}s 超预算 {budget}s"
    for f in FILES:
        assert f in detail


def test_stage_budget_leaves_systemd_wall_margin():
    """F1 最坏路径预算断言(统一口径, 复审 550/560/570 三处已收敛为 580):
    上传前 10 + 批量 480 + 核验补传 40 + 等锁诊断 15 + 收尾告警 35 = 580 ≤ 600 硬墙。"""
    assert m._R2_BATCH_TIMEOUT_S == 480
    assert m._R2_STAGE_BUDGET_S < 600
    # 批量 + 预留必须能塞进 stage 预算, 否则核验/补传无预算可用
    assert m._R2_BATCH_TIMEOUT_S + m._R2_STAGE_RESERVE_S <= m._R2_STAGE_BUDGET_S
    # 批量超时后留给核验补传的预算 >0 且 < 一个补传上限, 确保能快速收口
    confirm_left = m._R2_STAGE_BUDGET_S - m._R2_BATCH_TIMEOUT_S - m._R2_STAGE_RESERVE_S
    assert 0 < confirm_left <= m._R2_REPAIR_TIMEOUT_S
    # 收尾诊断/告警也必须有界(旧实现诊断可达 220s + notify 60s, 会吃穿硬墙)
    assert 0 < m._R2_DIAG_BUDGET_S <= m._R2_STAGE_RESERVE_S
    assert 0 < m._R2_ALERT_TIMEOUT_S < 60
    # 诊断+告警必须塞进「stage 预算结束后到 systemd 硬墙」的尾段(600-540=60s)
    assert m._R2_DIAG_BUDGET_S + m._R2_ALERT_TIMEOUT_S <= 600 - m._R2_STAGE_BUDGET_S
    # 全链最坏路径(上传前 ≤10s + 批量 + 核验补传 + 诊断 + 告警) <= 600 硬墙
    worst = (10 + m._R2_BATCH_TIMEOUT_S + confirm_left
             + m._R2_DIAG_BUDGET_S + m._R2_ALERT_TIMEOUT_S)
    assert worst == 580, f"最坏路径应统一为 580s(代码/报告/测试同口径), 实得 {worst}"
    assert worst <= 600