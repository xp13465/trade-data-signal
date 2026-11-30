#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2026-11-30 告警域第一批三合一测试。

#1 fe-err 静默跳过守卫: 连续 ≥2 天只发一条 warning, 恢复后补一条 [恢复] 并清零。
#6 critical 事件恢复: notify --recover-key 只对 open 事件补 [恢复](并入摘要), 白名单外拒绝;
   白名单键在生产者脚本里必须一一接线(源码形状守卫, §23.3 举一反三机检)。
#7 摘要分片台账: 长摘要在飞书 80 行/16KB 上限处分片, 台账每片带 part=i/n;
   同一天第二次 flush 被 last_sent_day 水位线挡住(证明「同秒两行」是分片不是重复推送)。

禁外发(L48): 全部 monkeypatch subprocess / send, 零真实邮件/飞书。
冻结运行日(L51): fe-err 状态机用固定日期 2026-11-20..24, 不依赖 date.today()。
"""
import datetime as dt
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO / "scripts"
SH_TZ = ZoneInfo("Asia/Shanghai")


# ---------- #1 fe-err 静默跳过守卫 ----------

def _wire_skip_state(monkeypatch, tmp_path):
    import check_fe_err_stats as mod
    monkeypatch.delenv("FE_ERR_GUARD_DISABLE", raising=False)
    monkeypatch.setattr(mod, "_skip_state_path", lambda: tmp_path / "fe_err_skip_state.json")
    calls = []

    def fake_run(cmd, **kwargs):
        cmd = list(cmd)
        calls.append(cmd)
        if "--result-file" in cmd:
            Path(cmd[cmd.index("--result-file") + 1]).write_text(
                json.dumps({"status": "sent"}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    ns = SimpleNamespace(notify_bin=str(tmp_path / "notify.py"))
    return mod, calls, ns


def _freeze_day(monkeypatch, mod, day: int):
    monkeypatch.setattr(
        mod, "_now_sh",
        lambda: dt.datetime(2026, 11, day, 23, 25, tzinfo=SH_TZ))


def test_fe_err_guard_warns_once_after_two_consecutive_days(monkeypatch, tmp_path):
    mod, calls, ns = _wire_skip_state(monkeypatch, tmp_path)

    _freeze_day(monkeypatch, mod, 20)
    mod._record_skip("未配置 ERR_STATS_ADMIN_PWD", ns)
    assert calls == [], "第 1 天不应告警"

    _freeze_day(monkeypatch, mod, 21)
    mod._record_skip("未配置 ERR_STATS_ADMIN_PWD", ns)
    assert len(calls) == 1, "第 2 个连续自然日应发一次 warning"
    cmd = calls[0]
    assert "--tier" in cmd and "warning" in cmd
    assert "fe_err_unconfigured" in cmd
    assert any("--dedup-window" in c for c in cmd)

    # 同日重复调用 / 第 3 天 → 不再发
    mod._record_skip("未配置 ERR_STATS_ADMIN_PWD", ns)
    _freeze_day(monkeypatch, mod, 22)
    mod._record_skip("未配置 ERR_STATS_ADMIN_PWD", ns)
    assert len(calls) == 1, "warning 只发一次(状态机 + dedup)"


def test_fe_err_guard_recovers_and_clears(monkeypatch, tmp_path):
    mod, calls, ns = _wire_skip_state(monkeypatch, tmp_path)
    _freeze_day(monkeypatch, mod, 20)
    mod._record_skip("拉取失败", ns)
    _freeze_day(monkeypatch, mod, 21)
    mod._record_skip("拉取失败", ns)
    assert len(calls) == 1

    _freeze_day(monkeypatch, mod, 22)
    mod._record_success(ns)
    # 恢复消息进摘要(不单独发邮件): [恢复] 前缀
    assert len(calls) == 2
    assert "[恢复]" in " ".join(calls[1])
    state = json.loads((tmp_path / "fe_err_skip_state.json").read_text(encoding="utf-8"))
    assert state["streak"] == 0 and state["warned"] is False
    assert state.get("last_recovery_day") == "2026-11-22"

    # 恢复后的单日跳过重新从 1 计数, 不告警
    _freeze_day(monkeypatch, mod, 23)
    mod._record_skip("拉取失败", ns)
    assert len(calls) == 2


def test_fe_err_ledger_path_follows_env_repo(monkeypatch, tmp_path):
    """台账必须落运行数据树(env REPO), 不能落文件位置推导的 code 树。"""
    import check_fe_err_stats as mod
    monkeypatch.setenv("REPO", str(tmp_path))
    assert mod._ledger_path() == tmp_path / "data" / "alerts" / "alert_ledger.jsonl"


def test_fe_err_run_without_guard_has_no_side_effects(monkeypatch, tmp_path):
    """本机/单测调用不带 --guard 1: 不写状态、不发任何通知(L48)。"""
    import check_fe_err_stats as mod
    monkeypatch.delenv("FE_ERR_GUARD_DISABLE", raising=False)
    monkeypatch.setattr(mod, "_skip_state_path", lambda: tmp_path / "fe_err_skip_state.json")
    calls = []
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=0))
    assert mod.run(["--admin-pwd", ""]) == 0
    assert not (tmp_path / "fe_err_skip_state.json").exists()
    assert calls == []


# ---------- #6 critical 事件恢复 ----------

def _wire_episode(monkeypatch, tmp_path):
    import notify as mod
    monkeypatch.delenv("ALERT_EPISODE_DISABLE", raising=False)
    episode_path = tmp_path / "critical_episode_state.json"
    monkeypatch.setattr(mod, "_episode_path", lambda: episode_path)
    sent = []

    def fake_send(subject, body, **kwargs):
        sent.append({"subject": subject, "body": body, **kwargs})
        return {"email": True, "telegram": False, "feishu": True, "digested": True}

    monkeypatch.setattr(mod, "send", fake_send)
    return mod, sent


def test_critical_episode_recovery_only_for_open(monkeypatch, tmp_path):
    mod, sent = _wire_episode(monkeypatch, tmp_path)

    # 没有 open 事件 → noop, 不发
    args = SimpleNamespace(recover_key="failed_units_patrol", subject="", body="", dry_run=False)
    assert mod._recover_episode_cli(args) == 0
    assert sent == []

    mod.mark_critical_episode_open("failed_units_patrol", "[告警] unit 巡检异常")
    state = json.loads((tmp_path / "critical_episode_state.json").read_text(encoding="utf-8"))
    assert state["failed_units_patrol"]["status"] == "open"

    assert mod._recover_episode_cli(args) == 0
    assert len(sent) == 1
    assert sent[0]["subject"].startswith("[恢复]")
    assert sent[0]["from_prefix"] == "[恢复]"
    state = json.loads((tmp_path / "critical_episode_state.json").read_text(encoding="utf-8"))
    assert state["failed_units_patrol"]["status"] == "recovered"

    # 已 recovered → 再调 noop, 不重复
    assert mod._recover_episode_cli(args) == 0
    assert len(sent) == 1


def test_critical_episode_rejects_unknown_key(monkeypatch, tmp_path):
    mod, sent = _wire_episode(monkeypatch, tmp_path)
    args = SimpleNamespace(recover_key="not_in_whitelist", subject="", body="", dry_run=False)
    assert mod._recover_episode_cli(args) == 1
    assert sent == []


def test_critical_episode_opens_on_send_tiered_critical(monkeypatch, tmp_path):
    mod, sent = _wire_episode(monkeypatch, tmp_path)
    mod.send_tiered("s", "b", tier="critical", ledger_key="deploy_r2_upload_fail")
    state = json.loads((tmp_path / "critical_episode_state.json").read_text(encoding="utf-8"))
    assert state["deploy_r2_upload_fail"]["status"] == "open"
    # 非白名单键不登记
    mod.send_tiered("s", "b", tier="critical", ledger_key="some_other_key")
    state = json.loads((tmp_path / "critical_episode_state.json").read_text(encoding="utf-8"))
    assert "some_other_key" not in state


def test_critical_episode_keys_all_wired_in_producers():
    """白名单每个键都必须在生产脚本里有 --recover-key 接线(防「只登记不恢复」)。"""
    import notify as mod
    files = {p.name: p.read_text(encoding="utf-8", errors="replace")
             for p in list(SCRIPTS.glob("*.py")) + list(SCRIPTS.glob("*.sh"))}
    missing = []
    for k in mod.RECOVERABLE_CRITICAL_KEYS:
        wired = any("--recover-key" in text and k in text for text in files.values())
        if not wired:
            missing.append(k)
    assert not missing, f"以下键没有生产者接线: {missing}"


# ---------- #7 摘要分片台账 / 同日二次 flush 水位线 ----------

def test_ledger_records_digest_part(monkeypatch, tmp_path):
    import notify as mod
    ledger = tmp_path / "alert_ledger.jsonl"
    monkeypatch.setattr(mod, "_ledger_path", lambda: ledger)
    mod._record_ledger("s", {"email": False, "feishu": True}, tier="digest",
                       key="alert_digest", group="report", part="2/2")
    rec = json.loads(ledger.read_text(encoding="utf-8").strip())
    assert rec["part"] == "2/2"
    # 无 part 的旧形态不带字段(读侧兼容)
    mod._record_ledger("s2", {"email": True, "feishu": True}, tier="digest", key="alert_digest")
    lines = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert "part" not in lines[1]


def test_digest_split_parts_and_same_day_watermark(monkeypatch, tmp_path):
    import notify as mod

    digest = tmp_path / "alert_digest.jsonl"
    state_file = tmp_path / "alert_digest_state.json"
    monkeypatch.setattr(mod, "ALERT_DIGEST_FILE", digest)
    monkeypatch.setattr(mod, "ALERT_DIGEST_STATE_FILE", state_file)
    monkeypatch.setattr(mod, "_ops_flush_digest", lambda dry_run=False: None)
    monkeypatch.setattr(mod, "_digest_delivery_route", lambda: (True, "route", "chat"))
    parts_seen = []

    def fake_send(subject, body, **kwargs):
        parts_seen.append(kwargs.get("ledger_part"))
        return {"email": True, "telegram": False, "feishu": True}

    monkeypatch.setattr(mod, "send", fake_send)

    class _FakeDT(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 23, 30, tzinfo=tz)

    monkeypatch.setattr(mod, "datetime", _FakeDT)
    today = "2026-11-30"
    entries = [{"day": today, "ts": "2026-11-30 22:00:00",
                "category": "unit", "key": f"k{i}", "subject": "x" * 80,
                "source": "t", "body": "y"} for i in range(100)]
    digest.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n",
                      encoding="utf-8")
    result = mod._flush_digest_locked()
    assert result["sent"] is True
    assert len(parts_seen) >= 2, "100 条明细应超 80 行上限被分片"
    assert parts_seen[0].endswith("/" + str(len(parts_seen)))

    # 同一天再写入一条并 flush → 水位线挡住, 不产生第二条摘要
    digest.write_text(json.dumps(entries[0], ensure_ascii=False) + "\n", encoding="utf-8")
    before = len(parts_seen)
    result2 = mod._flush_digest_locked()
    assert result2["sent"] is False
    assert len(parts_seen) == before, "同日第二次 flush 不得再发"