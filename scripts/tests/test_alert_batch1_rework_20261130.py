#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2026-11-30 告警域第一批 返修测试(F0-F7, 独立审查报告 /tmp/alert-batch1-review-report-20261130.md)。

覆盖:
- F0 severe 调用必须用 positional subject(notify 无 --subject), 未送达不写台账(防假绿)
- F1 check_failed_units 只在 notify open 事件时重试恢复
- F2 状态文件「合法 JSON 字段类型坏」fail-open
- F4 schedule_monitor 生产接线 --guard 1 源码形状守卫
- F6 恢复/warning 发送失败时保留状态可重试
- F7 ALERT_EPISODE_DISABLE 测试开关零副作用

禁外发(L48): 全部 monkeypatch subprocess/send; 到期状态只写 tmp_path。
"""
import json
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO / "scripts"


def test_f0_severe_notify_uses_positional_subject_and_no_ledger_on_failure(monkeypatch):
    """F0: notify CLI 无 --subject; 未送达不得写台账(防假绿)。"""
    import check_fe_err_stats as mod
    fake_stats = {"errors": [{"message": "boom", "filename": "app.js", "count": 30,
                              "build_id": "b1", "first_ts": "t", "last_ts": "t"}],
                  "total": 1, "generated_at": "t"}
    cmds = []
    ledger = []
    status_box = {"status": "failed"}

    def fake_run(*a, **k):
        cmd = list(a[0])
        cmds.append(cmd)
        rf = cmd[cmd.index("--result-file") + 1]
        Path(rf).write_text(json.dumps({"status": status_box["status"]}), encoding="utf-8")
        return 0

    monkeypatch.setattr(mod, "fetch_stats", lambda *a, **k: fake_stats)
    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setattr(mod, "_write_ledger", lambda *a, **k: ledger.append(a))
    monkeypatch.setattr(mod, "_record_success", lambda *a, **k: None)
    rc = mod.run(["--admin-pwd", "t", "--dry-run", "0"])
    assert rc == 0
    assert "--subject" not in cmds[0], "F0: 不得再用不存在的 --subject"
    assert any(str(x).startswith("[前端错误汇总]") for x in cmds[0])
    assert ledger == [], "notify 未送达时不得写台账"
    status_box["status"] = "sent"
    mod.run(["--admin-pwd", "t", "--dry-run", "0"])
    assert len(ledger) == 1, "真送达后才写台账"


def test_f2_corrupt_state_fields_are_fail_open(monkeypatch, tmp_path):
    """F2: 合法 JSON 但 streak/open_count 类型坏 → 按 0 处理, 不抛 ValueError。"""
    import check_fe_err_stats as mod
    import notify as nmod
    monkeypatch.delenv("FE_ERR_GUARD_DISABLE", raising=False)
    monkeypatch.delenv("ALERT_EPISODE_DISABLE", raising=False)
    monkeypatch.setattr(mod, "_skip_state_path", lambda: tmp_path / "fe_err_skip_state.json")
    (tmp_path / "fe_err_skip_state.json").write_text(
        json.dumps({"streak": "not-a-number", "last_skip_day": "2026-11-29"}),
        encoding="utf-8")
    calls = []
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(mod, "_today_day", lambda: "2026-11-30")
    mod._record_skip("坏字段", SimpleNamespace(notify_bin="/bin/true"))
    state = json.loads((tmp_path / "fe_err_skip_state.json").read_text(encoding="utf-8"))
    assert state["streak"] == 1, "坏 streak 应按 0 起算"

    ep_path = tmp_path / "critical_episode_state.json"
    monkeypatch.setattr(nmod, "_episode_path", lambda: ep_path)
    ep_path.write_text(json.dumps({"failed_units_patrol": {
        "status": "open", "open_count": "not-a-number",
        "first_opened": "2026-11-29 10:00:00", "last_opened": "2026-11-29 10:00:00"}}),
        encoding="utf-8")
    nmod.mark_critical_episode_open("failed_units_patrol", "s")  # 不得抛
    state = json.loads(ep_path.read_text(encoding="utf-8"))
    assert state["failed_units_patrol"]["open_count"] == 1


def test_f6_failed_recovery_keeps_open_and_retries(monkeypatch, tmp_path):
    """F6: 恢复发送失败 → open 保留 + rc=1; 下次成功才 recovered。"""
    import notify as mod
    monkeypatch.delenv("ALERT_EPISODE_DISABLE", raising=False)
    ep_path = tmp_path / "critical_episode_state.json"
    monkeypatch.setattr(mod, "_episode_path", lambda: ep_path)
    mod.mark_critical_episode_open("failed_units_patrol", "s")
    mode = {"ok": False}
    sent = []

    def fake_send(subject, body, **kwargs):
        sent.append(kwargs)
        if mode["ok"]:
            return {"email": True, "telegram": False, "feishu": True, "digested": True}
        return {"email": False, "telegram": False, "feishu": False}

    monkeypatch.setattr(mod, "send", fake_send)
    args = SimpleNamespace(recover_key="failed_units_patrol", subject="", body="", dry_run=False)
    assert mod._recover_episode_cli(args) == 1
    assert json.loads(ep_path.read_text(encoding="utf-8"))["failed_units_patrol"]["status"] == "open"
    mode["ok"] = True
    assert mod._recover_episode_cli(args) == 0
    assert json.loads(ep_path.read_text(encoding="utf-8"))["failed_units_patrol"]["status"] == "recovered"


def test_f6_fe_err_recovery_failure_keeps_state_for_retry(monkeypatch, tmp_path):
    """F6: fe-err 恢复消息发送失败 → warned/streak 保留, 下次成功再清零。"""
    import check_fe_err_stats as mod
    monkeypatch.delenv("FE_ERR_GUARD_DISABLE", raising=False)
    monkeypatch.setattr(mod, "_skip_state_path", lambda: tmp_path / "fe_err_skip_state.json")
    (tmp_path / "fe_err_skip_state.json").write_text(json.dumps({
        "streak": 3, "last_skip_day": "2026-11-29", "warned": True}), encoding="utf-8")
    status_box = {"status": "failed"}

    def fake_run(*a, **k):
        cmd = list(a[0])
        Path(cmd[cmd.index("--result-file") + 1]).write_text(
            json.dumps({"status": status_box["status"]}), encoding="utf-8")
        return 0

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    mod._record_success(SimpleNamespace(notify_bin="/bin/true"))
    state = json.loads((tmp_path / "fe_err_skip_state.json").read_text(encoding="utf-8"))
    assert state["warned"] is True and state["streak"] == 3, "恢复未送达不得清零"
    status_box["status"] = "digested"
    mod._record_success(SimpleNamespace(notify_bin="/bin/true"))
    state = json.loads((tmp_path / "fe_err_skip_state.json").read_text(encoding="utf-8"))
    assert state["warned"] is False and state["streak"] == 0


def test_f6_warning_send_failure_does_not_mark_warned(monkeypatch, tmp_path):
    """F6: 连续跳过 warning 发送失败 → warned 不置位, 下轮重试。"""
    import check_fe_err_stats as mod
    monkeypatch.delenv("FE_ERR_GUARD_DISABLE", raising=False)
    monkeypatch.setattr(mod, "_skip_state_path", lambda: tmp_path / "fe_err_skip_state.json")
    (tmp_path / "fe_err_skip_state.json").write_text(json.dumps({
        "streak": 1, "last_skip_day": "2026-11-29"}), encoding="utf-8")

    def fake_run(*a, **k):
        cmd = list(a[0])
        Path(cmd[cmd.index("--result-file") + 1]).write_text(
            json.dumps({"status": "failed"}), encoding="utf-8")
        return 0

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setattr(mod, "_today_day", lambda: "2026-11-30")
    mod._record_skip("失败", SimpleNamespace(notify_bin="/bin/true"))
    state = json.loads((tmp_path / "fe_err_skip_state.json").read_text(encoding="utf-8"))
    assert state.get("warned") is not True


def test_f4_schedule_monitor_passes_guard_1():
    """F4: 生产接线源码形状守卫 —— 调 check_fe_err_stats 的同一 argv 必须带 --guard 1。"""
    text = (SCRIPTS / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert 'check_fe_err_stats.py"), "--guard", "1"' in text


def test_f7_episode_disable_switch(monkeypatch, tmp_path):
    """F7: ALERT_EPISODE_DISABLE=1 → 不写状态、不补恢复(测试零副作用)。"""
    import notify as mod
    ep_path = tmp_path / "critical_episode_state.json"
    monkeypatch.setattr(mod, "_episode_path", lambda: ep_path)
    monkeypatch.setenv("ALERT_EPISODE_DISABLE", "1")
    mod.mark_critical_episode_open("failed_units_patrol", "s")
    assert not ep_path.exists()
    args = SimpleNamespace(recover_key="failed_units_patrol", subject="", body="", dry_run=False)
    assert mod._recover_episode_cli(args) == 0


def test_f1_episode_is_open_helper(monkeypatch, tmp_path):
    """F1: check_failed_units 只在 notify open 时重试恢复。"""
    import check_failed_units as mod
    (tmp_path / "data" / "alerts").mkdir(parents=True)
    ep = tmp_path / "data" / "alerts" / "critical_episode_state.json"
    ep.write_text(json.dumps({"failed_units_patrol": {"status": "open"}}), encoding="utf-8")
    assert mod._episode_is_open(tmp_path, "failed_units_patrol") is True
    assert mod._episode_is_open(tmp_path, "other") is False
    ep.write_text("{bad json", encoding="utf-8")
    assert mod._episode_is_open(tmp_path, "failed_units_patrol") is False