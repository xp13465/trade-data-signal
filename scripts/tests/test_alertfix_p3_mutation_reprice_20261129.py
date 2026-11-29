# -*- coding: utf-8 -*-
"""告警风暴 P3(2026-11-29): 价格补全重算降级 —— 证据用例(pytest)。

权威依据: /tmp/alert-storm-rca-report-20261128.md §1.2(02:22 突变告警误报)。
根因: 同一 max_signal_date 下, 11-27 收盘后 etf_daily 补进 20261127 价格, 同一批交易被
重新定价 → total_return 整体上移(A/B/C/D/E/K Δ 同值 +61.58), 旧逻辑把正常重算当突变 critical。

落地: 快照/index 行记录 data_max_date(价格数据截止日, 占位价不算到齐), 突变检测三态:
  ① 同 m + data_max_date 未变 → critical(真突变, 判别力关保留);
  ② 同 m + data_max_date 变了 → WARN(warning 聚合批, 正文带「n/m 不变 + 多模式 Δ 同值」判据);
  ③ m 前进(新信号批次) → 跳过日间比较(避免新信号累计收益抬升误伤)。

⚠️ §18 L48 / memory notify-script-selftest-must-stub: 本文件全部打桩
   (signal_kelly_snapshot._send_notify / _send_warning 替换为记录器, 真实 notify 全路径零触达),
   零外发、零真实 DB 写入。

跑法: python3 -m pytest -q scripts/tests/test_alertfix_p3_mutation_reprice_20261129.py
"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).absolute().parent.parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import signal_kelly_snapshot as sks  # noqa: E402


# ---------------------------------------------------------------- helpers
def _modes(a_tr, b_tr=None):
    m = {"A": {"tr": a_tr, "n": 1655}}
    if b_tr is not None:
        m["B"] = {"tr": b_tr, "n": 1655}
    return m


def _row(d, m, p, a_tr, b_tr=None):
    return {"d": d, "m": m, "p": p, "v": "1.0", "modes": _modes(a_tr, b_tr)}


def _baseline_days(p="20261126"):
    """6 个基线日: A 500→550, B 600→650(每日 +10, 同向历史; 均值 >500 避开小模式 200 元 abs 兜底)。"""
    a = [500.0, 510.0, 520.0, 530.0, 540.0, 550.0]
    b = [600.0, 610.0, 620.0, 630.0, 640.0, 650.0]
    return [_row(f"2026110{i + 1}", "20261126", p, a[i], b[i]) for i in range(6)]


def _index(days):
    return {"version": "1.0", "updated_at": "", "days": days}


@pytest.fixture()
def harness(tmp_path, monkeypatch):
    """准备 data 目录 + 打桩全部外发路径; 返回 (data_dir, calls)。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    calls = []

    def _fake_send(subject, body, severe=False, dry_run=False, dedup_key=None):
        calls.append({"channel": "critical" if severe else "notice",
                      "subject": subject, "body": body, "dedup_key": dedup_key})

    def _fake_warning(subject, body, dry_run=False, dedup_key=None):
        calls.append({"channel": "warning", "subject": subject, "body": body,
                      "dedup_key": dedup_key})

    monkeypatch.setattr(sks, "_send_notify", _fake_send)
    monkeypatch.setattr(sks, "_send_warning", _fake_warning)
    monkeypatch.setattr(sks, "detect_stagnation", lambda *a, **k: [])
    monkeypatch.setattr(sks, "detect_posrating_stale", lambda *a, **k: [])
    return data_dir, calls


def _run(data_dir, days):
    (data_dir / "signal_kelly_snapshots").mkdir(exist_ok=True)
    (data_dir / "signal_kelly_snapshots" / "index.json").write_text(
        json.dumps(_index(days)), encoding="utf-8")
    return sks.run_check(data_dir, dry_run=False)


# ---------------------------------------------------------------- 用例 1: 11-28 误报形态回放
def test_reprice_replay_1128_no_critical_only_warn(harness):
    """同 m=20261126、n=1655、A/B Δ+61.58, data_max_date 20261127→20261128 ⇒ 不进 critical, 有 WARN。"""
    data_dir, calls = harness
    days = _baseline_days(p="20261127")
    days.append(_row("20261128", "20261126", "20261128", 550.0 + 61.58, 650.0 + 61.58))

    rc = _run(data_dir, days)

    assert rc == 1, "检测到告警应返回 1(非脚本异常)"
    assert [c for c in calls if c["channel"] == "critical"] == [], "价格补全重算不得进 critical"
    warn = [c for c in calls if c["channel"] == "warning"]
    assert len(warn) == 1, f"应恰发 1 条 WARN, 实际 {calls}"
    subject, body = warn[0]["subject"], warn[0]["body"]
    assert "重算" in subject and "WARN" in subject and "价格补全" in subject
    assert "A" in subject and "B" in subject
    assert "max_signal_date" in body and "未变" in body
    assert "20261127" in body and "20261128" in body
    assert "同一批交易被重新定价" in body, "WARN 正文必须带可证伪判据"
    assert "check_data_integrity" in body
    assert warn[0]["dedup_key"].startswith("sigkelly_snapshot_mutation_reprice_")


def test_reprice_detector_attaches_same_delta_evidence():
    """判别证据: 多模式 Δ 完全同值 → reprice_evidence.same_delta=True(供 WARN 正文)。"""
    days = _baseline_days(p="20261127")
    days.append(_row("20261128", "20261126", "20261128", 611.58, 711.58))
    alerts = sks.detect_mutation(_index(days))
    assert alerts and all(a.get("degraded") for a in alerts)
    ev = alerts[0]["reprice_evidence"]
    assert ev["same_delta"] is True
    assert any(set(g) >= {"A", "B"} for g in ev["same_delta_groups"])


# ---------------------------------------------------------------- 用例 2: 真突变仍 critical(判别力关)
def test_true_mutation_same_data_max_date_still_critical(harness):
    """data_max_date 未变、total_return 突跳超阈值 ⇒ critical 照发(改这个必须真红)。"""
    data_dir, calls = harness
    days = _baseline_days(p="20261127")
    days.append(_row("20261128", "20261126", "20261127", 550.0 + 100.0, 650.0 + 100.0))

    rc = _run(data_dir, days)

    assert rc == 1
    crit = [c for c in calls if c["channel"] == "critical"]
    assert len(crit) == 1, f"真突变必须 critical, 实际 {calls}"
    assert "指标突变" in crit[0]["subject"]
    assert crit[0]["dedup_key"] == f"sigkelly_snapshot_mutation_{sks.datetime.now().strftime('%Y%m%d')}"
    assert [c for c in calls if c["channel"] == "warning"] == []
    assert "data_max_date=20261127" in crit[0]["body"]


# ---------------------------------------------------------------- 用例 3: 新信号日不误伤
def test_new_signal_day_no_mutation_alert(harness):
    """max_signal_date 前进 + data_max_date 前进(新信号批次) ⇒ 正常链路不误伤(零突变告警)。"""
    data_dir, calls = harness
    days = _baseline_days(p="20261127")
    days.append(_row("20261128", "20261127", "20261128", 750.0, 650.0))

    rc = _run(data_dir, days)

    assert rc == 0, "新信号批次不应触发突变告警"
    assert calls == [], f"新信号日不应有任何外发, 实际 {calls}"


# ---------------------------------------------------------------- 用例 4: 占位价边界
def _make_etf_db(path, rows):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT, "
            "close REAL, accum_nav REAL, open REAL)")
        conn.executemany(
            "INSERT INTO etf_daily (etf_code, etf_name, date, close, accum_nav, open) "
            "VALUES (?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


def test_placeholder_price_day_falls_back_to_previous_trading_day(tmp_path):
    """etf_daily 当日全是盘中占位行(close NULL / etf_name=etf_code) ⇒ data_max_date 取上一交易日。"""
    db = tmp_path / "etf_national_team.db"
    rows = []
    for i in range(100):  # 20261127 真实收盘
        rows.append((f"c{i}", f"ETF{i}", "20261127", 1.0 + i / 1000, 1.0, 1.0))
    for i in range(100):  # 20261128 盘中占位
        rows.append((f"c{i}", f"c{i}", "20261128", None, 1.5, 1.49))
    _make_etf_db(db, rows)

    data_max, raw_max, cov, note = sks.get_price_data_max_date(db_path=db)

    assert raw_max == "20261128"
    assert data_max == "20261127", "占位价不能当数据到齐"
    assert cov >= 0.95
    assert "回退" in note


def test_partial_placeholder_coverage_not_ready(tmp_path):
    """当日真实 close 覆盖率 <95%(90/100) ⇒ 视为未就绪, 回退上一就绪日。"""
    db = tmp_path / "etf_national_team.db"
    rows = []
    for i in range(100):
        rows.append((f"c{i}", f"ETF{i}", "20261127", 1.0 + i / 1000, 1.0, 1.0))
    for i in range(100):
        real = i < 90
        rows.append((f"c{i}", f"ETF{i}" if real else f"c{i}", "20261128",
                     1.0 if real else None, 1.0, 1.0))
    _make_etf_db(db, rows)

    data_max, raw_max, cov, note = sks.get_price_data_max_date(db_path=db)
    assert raw_max == "20261128"
    assert data_max == "20261127", "未就绪日不能当数据到齐, 须回退上一就绪日"
    # 返回的 coverage 是「回退选中的就绪日(20261127)」的覆盖率(=1.0);
    # 未就绪日(20261128)的 90% 覆盖率证据写进 note(可证伪, 供日志/WARN 排查)。
    assert cov >= sks.PRICE_READY_COVERAGE
    assert "90.0%" in note, f"note 应写未就绪日真实 close 覆盖率, 实际 {note!r}"
    assert "20261128" in note and "回退" in note


def test_ready_price_day_returns_raw_max(tmp_path):
    db = tmp_path / "etf_national_team.db"
    rows = [(f"c{i}", f"ETF{i}", "20261128", 1.0, 1.0, 1.0) for i in range(100)]
    _make_etf_db(db, rows)
    data_max, raw_max, cov, note = sks.get_price_data_max_date(db_path=db)
    assert data_max == raw_max == "20261128"
    assert note == ""


# ---------------------------------------------------------------- 用例 5: 同批 trades 两夜价格重算(补 RCA 未复算项)
def test_same_trade_batch_reprice_delta_identical_across_modes():
    """构造同一批持仓用两夜价格重算: 同仓位模式 Δ 完全同值, 不同仓位模式不同。

    RCA §6.3 建议的「未逐笔对 trades 做二次复算」证据: 证明 11-28 的「多模式 Δ 同值」
    形态可由同一组交易被新价格重新估值完全解释 —— 即代码 WARN 判据的数学基础。
    """
    # 同批 3 笔持仓: (数量, 旧夜价, 新夜价)
    positions = [(100, 10.0, 10.2), (200, 5.0, 5.3), (50, 20.0, 19.6)]
    delta_mode_a = sum(qty * (new - old) for qty, old, new in positions)
    # 模式 B 同一批交易(同仓位) → Δ 逐位相同
    delta_mode_b = sum(qty * (new - old) for qty, old, new in positions)
    # 模式 C 不同仓位(2 倍) → Δ 不同
    delta_mode_c = sum(2 * qty * (new - old) for qty, old, new in positions)

    assert delta_mode_a == pytest.approx(delta_mode_b, abs=1e-9)
    assert delta_mode_c != pytest.approx(delta_mode_a)
    assert round(delta_mode_a, 2) == pytest.approx(60.0)

    # 代码判据对「同值组」给 same_delta=True; 对「不同值」不给
    ev_same = sks._reprice_same_delta_evidence(
        {"modes": {"A": {"tr": 100 + delta_mode_a, "n": 1655},
                   "B": {"tr": 200 + delta_mode_b, "n": 1655}}},
        {"modes": {"A": {"tr": 100, "n": 1655}, "B": {"tr": 200, "n": 1655}}})
    ev_diff = sks._reprice_same_delta_evidence(
        {"modes": {"A": {"tr": 100 + delta_mode_a, "n": 1655},
                   "C": {"tr": 200 + delta_mode_c, "n": 1655}}},
        {"modes": {"A": {"tr": 100, "n": 1655}, "C": {"tr": 200, "n": 1655}}})
    assert ev_same["same_delta"] is True
    assert ev_diff["same_delta"] is False


# ---------------------------------------------------------------- 用例 6: 快照/index 行记录 data_max_date
def test_build_snapshot_and_index_record_data_max_date(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "signal_kelly_backtest.json").write_text(json.dumps({
        "generated_at": "2026-11-29 02:00",
        "quadrants": {"sig_main": {"all": {"A": {"n": 1655, "total_return": 611.58}}}},
    }), encoding="utf-8")
    (data_dir / "signal_kelly_trades.json").write_text(json.dumps({
        "fields": ["signal_date"], "quadrants": {"sig_main": {"A": []}},
    }), encoding="utf-8")
    monkeypatch.setattr(sks, "get_price_data_max_date",
                        lambda *a, **k: ("20261128", "20261128", 1.0, ""))

    snap = sks.build_snapshot(data_dir)

    assert snap["data_max_date"] == "20261128"
    assert snap["data_raw_max_date"] == "20261128"
    index = {"version": "", "updated_at": "", "days": []}
    sks.append_to_index(index, snap)
    assert index["days"][-1]["p"] == "20261128"


def test_append_to_index_legacy_snapshot_without_field():
    """旧快照无 data_max_date ⇒ p 记 None(向后兼容, detect_mutation 退回旧判定)。"""
    index = {"version": "", "updated_at": "", "days": []}
    snap = {"date": "20260101", "max_signal_date": "20260101", "version": "1.0",
            "quadrants": {"sig_main": {"all": {}}}}
    sks.append_to_index(index, snap)
    assert index["days"][-1]["p"] is None


# ---------------------------------------------------------------- 用例 7: 旧行无 p 的过渡期行为
def test_legacy_prev_row_missing_p_keeps_critical(harness):
    """昨日行无 data_max_date(字段上线前)→ 无法区分, 保持原判定(critical), 不静默放过。"""
    data_dir, calls = harness
    days = _baseline_days(p="20261127")
    days.append(_row("20261128", "20261126", "20261128", 550.0 + 100.0, 650.0 + 100.0))
    days[-2]["p"] = None  # 模拟旧行缺字段

    rc = _run(data_dir, days)

    assert rc == 1
    assert [c for c in calls if c["channel"] == "critical"], "旧行缺字段应保持 critical"
    assert [c for c in calls if c["channel"] == "warning"] == []
