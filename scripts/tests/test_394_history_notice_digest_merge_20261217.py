# -*- coding: utf-8 -*-
"""#394(2026-12-17): 「历史行改写-提示」notice 级通知并入 23:25 摘要后的降噪收口。

背景(12-15 诊断报告 history_overwrite 项): notice 级 10-28 起已 defer_digest 进 23:25
摘要(不再即时直发, ledger 10-27 后 0 条直发证实), 但摘要 buffer 幂等键 = subject 哈希
(notify.py --defer-digest 走 key=None ⇒ _ledger_key_of(subject, None)), 而 subject 含
「条数/构成」数字 —— 每轮重算数字必不同 ⇒ 同日 25 个变体逐条入摘要刷屏
(派单描述「[历史行改写-提示] 单日 x25 刷屏」的残留噪声根源)。

修法(#394): notice 级 subject 归一化(去掉波动数字)⇒ 同表同日摘要合并成一行,
幂等命中走 bump_hits(摘要可见「x N (最近 HH:MM)」); 首条 body 保留明细样例,
全量明细仍在 history_overwrite_audit 表(审计零改动, 派单要求「只改通知通道」)。
critical 通道零改动(subject 保留数字、即时直发)。

被测面(app/history_audit.py):
  1. notice 两次不同 n/构成 → send_alert 收到同一 subject(归一化、无数字),
     defer_digest=True 且 digest_category 不变 ⇒ 摘要 buffer 同 key 幂等合并。
  2. 不同 src_table → subject 不同(不同表不得被合并成一行, 判别力)。
  3. critical 通道回归: subject 保留「N 条(构成)」、severe=True、defer_digest=False。
  4. audit 表仍逐条记录(_record → history_overwrite_audit, 通知侧改动不得动审计)。
  5. 归一化 subject 仍含「历史行改写-提示」标记 ⇒ alert_noise_count.ROUTINE_MARKERS
     常态计数分类不受影响。

打桩铁律(memory: notify-script-selftest-must-stub): send_alert 全部 monkeypatch,
零真实通知外发; 零网络; sqlite 用内存库。
跑法: .venv/bin/python -m pytest -q scripts/tests/test_394_history_notice_digest_merge_20261217.py
"""
from __future__ import annotations

import sqlite3
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from app import history_audit as ha  # noqa: E402
from app.db import SCHEMA  # noqa: E402


@pytest.fixture(autouse=True)
def _stub_send_alert(monkeypatch):
    """打桩 history_audit.send_alert: 只记录调用参数, 零真实通知外发。"""
    calls = []

    def _fake_send_alert(subject, body, **kw):
        calls.append({"subject": subject, "body": body, **kw})
        return {"email": True}

    monkeypatch.setattr(ha, "send_alert", _fake_send_alert)
    return calls


def _chg(kind, date="2026-11-01", iid="000300", signal=None, before=None, after=None):
    return {"kind": kind, "date": date, "index_id": iid, "signal": signal,
            "before_val": before, "after_val": after}


def _alert_notice(calls, changes, src_table="signal_daily", run_date="2026-12-17"):
    ha._alert(src_table, changes, run_date, 3600, critical_override=False)
    assert calls, "send_alert 必须被调用(打桩捕获)"
    return calls[-1]


# ---------------- A: 同表同日 notice 归一化合并 ----------------
def test_notice_subject_normalized_no_volatile_numbers(_stub_send_alert):
    c1 = _alert_notice(_stub_send_alert,
                       [_chg("appeared", before=None, after="1.5"),
                        _chg("disappeared", before="2.0", after=None)])
    c2 = _alert_notice(_stub_send_alert,
                       [_chg("appeared", before=None, after="9.9")] * 7)
    # ① 同表同日两次(条数/构成不同) → subject 必须逐字相同(摘要 buffer 幂等键=subject 哈希)
    assert c1["subject"] == c2["subject"], (
        f"notice subject 未归一化(摘要会被拆成多行刷屏):\n  {c1['subject']!r}\n  {c2['subject']!r}")
    # ② 归一化形态: 无波动数字, 保留表名 + 提示标记 + 合并语义说明
    assert c1["subject"].startswith("[历史行改写-提示] signal_daily")
    assert "当日多轮" in c1["subject"]
    import re
    assert not re.search(r"\d+ 条", c1["subject"]), f"subject 仍含条数: {c1['subject']}"
    # ③ 摘要通道参数不变(仍进 23:25 摘要)
    for c in (c1, c2):
        assert c["defer_digest"] is True
        assert c["digest_category"] == ha._DIGEST_CATEGORY
        assert c["severe"] is False
    # ④ 分类统计不破坏: alert_noise_count.ROUTINE_MARKERS 的「历史行改写-提示」仍命中
    assert "历史行改写-提示" in c1["subject"]
    # ⑤ body 保留各自真实量级(首条明细样例, 审计另有全量)
    assert "2 条" in c1["body"]
    assert "7 条" in c2["body"]


# ---------------- B: 不同表不得合并(判别力) ----------------
def test_notice_subject_diff_tables_stay_distinct(_stub_send_alert):
    _stub_send_alert.clear()
    ha._alert("signal_daily", [_chg("appeared")], "2026-12-17", 3600, critical_override=False)
    ha._alert("index_daily", [_chg("appeared")], "2026-12-17", 3600, critical_override=False)
    s1, s2 = _stub_send_alert[0]["subject"], _stub_send_alert[1]["subject"]
    assert s1 != s2, "不同 src_table 的 notice 不得被归并成同一 subject(会互相吞明细)"


# ---------------- C: critical 通道零改动(回归判别力) ----------------
def test_critical_subject_keeps_counts_and_sends_immediately(_stub_send_alert):
    _stub_send_alert.clear()
    chg = [_chg("disappeared", before="2.0", after=None)] * 3
    ha._alert("signal_daily", chg, "2026-12-17", 3600, critical_override=True)
    c = _stub_send_alert[0]
    # subject 保留数字(critical 单条事件, 数字即关键信息, 不参与摘要合并)
    assert c["subject"] == "[历史行改写] signal_daily 历史行被重写 3 条(消失3)"
    assert c["severe"] is True
    assert c["defer_digest"] is False          # 即时通道不变
    assert c["dedup_key"].endswith(":critical")


# ---------------- D: 审计表仍逐条记录(只改通知通道, 审计零改动) ----------------
def test_audit_table_still_records_every_change(_stub_send_alert):
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA)
    before = conn.execute("SELECT COUNT(*) FROM history_overwrite_audit").fetchone()[0]
    changes = [_chg("appeared", before=None, after="1.5"),
               _chg("disappeared", before="2.0", after=None)]
    ha._record(conn, "signal_daily", "2026-12-17", changes)
    rows = conn.execute("SELECT COUNT(*) FROM history_overwrite_audit").fetchone()[0]
    assert rows - before == 2, f"审计表必须逐条落库(2 条), 实际 {rows - before}"
    # 通知侧再走一遍也不影响审计(通道与审计解耦)
    _alert_notice(_stub_send_alert, changes)
    assert conn.execute("SELECT COUNT(*) FROM history_overwrite_audit").fetchone()[0] == rows


# ---------------- E: 端到端摘要合并(真实 _absorb_to_digest, 摘要文件钉临时树) ----------------
def test_digest_buffer_merges_two_notice_rounds_into_one_line(_stub_send_alert, tmp_path, monkeypatch):
    """两轮 notice(量级不同)经真实摘要吸收逻辑 → 当日 buffer 只 1 行 + hits=2。

    判别力: 若 subject 未归一化(数字随轮次变)⇒ key 不同 ⇒ buffer 2 行 ⇒ 本用例红。
    这是「digest 含该类 + 同表同日合并」的端到端证据(notify.py _absorb_to_digest 与
    生产 CLI --defer-digest 同一实现, key=None 同参路径)。
    """
    import notify as notify_mod

    monkeypatch.setattr(notify_mod, "ALERT_DIGEST_FILE", tmp_path / "alert_digest.json")
    monkeypatch.setattr(notify_mod, "ALERT_DIGEST_LOCK_FILE", tmp_path / "alert_digest.lock")
    ha._alert("signal_daily", [_chg("appeared"), _chg("disappeared")], "2026-12-17", 3600,
              critical_override=False)
    ha._alert("signal_daily", [_chg("appeared")] * 7, "2026-12-17", 3600,
              critical_override=False)
    captured = _stub_send_alert
    assert len(captured) == 2
    for c in captured:   # 与 notify_hook defer 同参: key=None ⇒ 幂等键=subject 哈希
        ok = notify_mod._absorb_to_digest(c["subject"], c["body"], key=None,
                                          category=c["digest_category"],
                                          from_prefix=c.get("from_prefix"), bump_hits=True)
        assert ok, "摘要吸收失败(fail-open 会退直发, 刷屏问题未修)"
    entries = [json.loads(line) for line in
               (tmp_path / "alert_digest.json").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 1, f"归一化后同日同表必须只占 1 行, 实际 {len(entries)}: {entries}"
    assert entries[0]["hits"] == 2, "第二轮必须命中幂等 bump_hits(摘要可见 x 2)"
    assert "历史行改写-提示" in entries[0]["subject"]
    assert entries[0]["body"].startswith("signal_daily"), "摘要正文保留首条明细"
