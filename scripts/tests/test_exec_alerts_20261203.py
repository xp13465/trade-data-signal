# -*- coding: utf-8 -*-
"""批 3b G11:执行告警 6 类 + notify --severe/24h dedup 参数(全部打桩,绝不真发)。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import exec_alerts  # noqa: E402
import notify  # noqa: E402

KINDS = ["order_failed", "tail_failed", "breaker", "insufficient_funds",
         "reconcile_mismatch", "price_unavailable"]


def test_six_event_commands_have_severe_dedup_and_24h_window():
    for kind in KINDS:
        argv = exec_alerts.build_command(kind, date="20261207", etf="159023",
                                         detail="测试明细")
        assert "--severe" in argv
        assert argv[argv.index("--dedup-key") + 1] == f"exec_{kind}_20261207_159023"
        assert argv[argv.index("--dedup-window") + 1] == "86400"
        subject = argv[2]
        assert subject.startswith("[告警]") and "自动交易" in subject
        assert argv[3].count("业务日: 20261207") == 1


def test_dedup_keys_are_stable_and_distinct():
    k1 = exec_alerts.dedup_key("order_failed", "20261207", "159023")
    k2 = exec_alerts.dedup_key("order_failed", "20261207", "159023")
    k3 = exec_alerts.dedup_key("order_failed", "20261208", "159023")
    k4 = exec_alerts.dedup_key("tail_failed", "20261207", "159023")
    k5 = exec_alerts.dedup_key("breaker", "20261207")
    assert k1 == k2 and len({k1, k3, k4, k5}) == 4
    assert k5 == "exec_breaker_20261207_all"


def test_send_event_default_gate_does_not_touch_notify(monkeypatch):
    calls = []
    monkeypatch.setattr(exec_alerts.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    res = exec_alerts.send_event("order_failed", date="20261207", etf="159023")
    assert res["skipped"] is True and calls == []


def test_six_events_stub_output_one_each(monkeypatch):
    calls = []

    class _Proc:
        returncode = 0
        stderr = ""

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return _Proc()

    monkeypatch.setattr(exec_alerts.subprocess, "run", fake_run)
    for kind in KINDS:
        res = exec_alerts.send_event(kind, date="20261207", etf="159023",
                                     detail=f"{kind} 明细", dry_run=True)
        assert res["skipped"] is False and res["rc"] == 0
    assert len(calls) == 6
    assert [c[c.index("--dedup-key") + 1] for c in calls] == [
        f"exec_{k}_20261207_159023" for k in KINDS]
    assert all("--dry-run" in c for c in calls)


def test_notify_dedup_window_suppresses_same_key_for_24h(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "DEDUP_FILE", tmp_path / "notify_dedup.json")
    notify.update_dedup("exec_order_failed_20261207_159023")
    assert notify.check_dedup("exec_order_failed_20261207_159023", 86400) is True
    assert notify.check_dedup("exec_tail_failed_20261207_159023", 86400) is False


def test_send_custom_uses_24h_dedup(monkeypatch):
    calls = []

    class _Proc:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(exec_alerts.subprocess, "run",
                        lambda argv, **k: (calls.append(argv), _Proc())[1])
    res = exec_alerts.send_custom(subject="[提醒] 到期", body="正文",
                                  dedup_key="sell_due_20261207_159023", dry_run=True)
    assert res["rc"] == 0 and len(calls) == 1
    argv = calls[0]
    assert argv[argv.index("--dedup-key") + 1] == "sell_due_20261207_159023"
    assert argv[argv.index("--dedup-window") + 1] == "86400"
    assert "--severe" in argv and "--dry-run" in argv