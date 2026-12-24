# -*- coding: utf-8 -*-
"""check_sim_plan_streak.py —— 「连续 N 日空计划却每天有买入信号」提醒(#423 P1-1, 2026-12-24)。

证据用例(§5.7 先写定):
  ① 连续 3 日空计划 + 每天有买信号 → 第 3 天命中, 正文带 empty_detail;
  ② 只连续 2 日 → 不触发(前 2 天不提醒);
  ③ 正常空计划(当天无买信号) → 不触发;
  ④ 历史快照缺该日 → 不猜、不触发;
  ⑤ 缺口径输入(计划缺失 / 库缺失 / --date 与计划文件不一致) → rc=2;
  ⑥ 时间门控(未到 22:30 / 计划 date≠今天) → 跳过;
  ⑦ 提醒是 notice 级(无 --severe/--tier, 飞书 alert 群 + 邮件), 6h dedup。

测试全程冻结时钟(--now 注入, §18 L51: 禁依赖真实 today), 告警全走桩(不真发, §18 L48)。
"""
import json
import sqlite3
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sim_plan_streak as chk  # noqa: E402

D_PREV2 = "20261218"
D_PREV = "20261219"
D_MID = "20261222"
D = "20261223"                     # 计划生成日(= signal_daily 日期)
NOW_EVENING = "2026-12-23T22:40:00+08:00"
STUB_SENT = "[notify] 汇总：已发出 email/feishu\n"


# ── fixture ────────────────────────────────────────────────────────────────
def _calendar(tmp_path: Path, dates=(D_PREV2, D_PREV, D_MID, D)) -> Path:
    d = tmp_path / "data"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "trade_dates.txt"
    p.write_text("\n".join(sorted(dates)) + "\n", encoding="utf-8")
    return p


def _plan(tmp_path: Path, *, date: str = D, empty: bool = True,
          reason: str | None = None, detail: str | None = None) -> Path:
    doc = {"date": date, "today": date, "is_trading_day": True, "next_trading_day": "20261224",
           "empty": empty}
    if empty:
        if reason:
            doc["empty_reason"] = reason
        if detail:
            doc["empty_detail"] = detail
    else:
        doc["plan"] = [{"etf_code": "510300", "etf_name": "沪深300", "buy_date": "20261224"}]
    d = tmp_path / "static-site" / "data"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "nextday_plan.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


def _snapshot(tmp_path: Path, days: dict) -> Path:
    d = tmp_path / "static-site" / "data"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "signal_kelly_day_snapshot.json"
    p.write_text(json.dumps({"schema_version": 1, "days": days}, ensure_ascii=False),
                 encoding="utf-8")
    return p


def _senti(tmp_path: Path, rows: list[tuple[str, str, str]]) -> Path:
    """建最小 sentiment.db(signal_daily 表), rows = [(date,index_id,signal)]。"""
    d = tmp_path / "data"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "sentiment.db"
    con = sqlite3.connect(p)
    try:
        con.execute("CREATE TABLE signal_daily (date TEXT NOT NULL, index_id TEXT NOT NULL, "
                    "signal TEXT NOT NULL)")
        con.executemany("INSERT INTO signal_daily VALUES (?,?,?)", rows)
        con.commit()
    finally:
        con.close()
    return p


def _buys(day: str, n: int) -> list[tuple[str, str, str]]:
    return [(day, f"g.test_{i}", "buy") for i in range(n)]


def _stub(tmp_path: Path) -> tuple[Path, Path]:
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(
        "import sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stderr.write({STUB_SENT!r})\n", encoding="utf-8")
    return stub, log


def _run(tmp_path: Path, *extra):
    if not (tmp_path / "data" / "trade_dates.txt").exists():
        _calendar(tmp_path)
    return chk.main(["--repo", str(tmp_path), *extra])


# ── 证据用例 ① 连续 3 日空计划 + 每天有买信号 → 命中, 带 empty_detail ────────
def test_three_day_streak_triggers_notice_with_empty_detail(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe",
          detail="未入样宇宙(无跟踪 ETF) 5 个；被 AI 降亏过滤剔除 2 个")
    _snapshot(tmp_path, {D_PREV: [], D_MID: []})
    _senti(tmp_path, _buys(D_PREV, 3) + _buys(D_MID, 5) + _buys(D, 7)
           + [(D, "g.sell_one", "sell")])
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 1
    out = capsys.readouterr().out
    assert f"EMPTY_PLAN_STREAK date={D} streak=3 level=NOTICE" in out
    assert f"sim_plan_empty_streak|{D}" in out
    calls = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 1, calls
    call = calls[0]
    # 标题: 连续 3 日空计划
    assert "连续3日空计划" in call and D in call
    # 正文: empty_detail 分解必须原样带上(未入样 X / 降亏剔除 Y)
    assert "被 AI 降亏过滤剔除 2 个" in call
    assert "empty_reason=not_in_universe" in call
    # notice 级四元组: 无 severe/tier, 6h 去重, 飞书 alert 群 + 邮件
    assert "--severe" not in call
    assert "--tier" not in call
    assert f"--dedup-key sim_plan_empty_streak|{D}" in call
    assert "--dedup-window 21600" in call
    assert "--feishu-group alert" in call
    assert "--from-prefix [提示]" in call


# ── 证据用例 ② 只连续 2 日 → 不触发 ─────────────────────────────────────────
def test_two_day_streak_not_triggered(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    # 最早一天快照非空 ⇒ 连续链在 D_MID 处断开, 只有 2 日
    _snapshot(tmp_path, {D_PREV: [{"etf_code": "510300"}], D_MID: []})
    _senti(tmp_path, _buys(D_PREV, 2) + _buys(D_MID, 3) + _buys(D, 4))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 0
    out = capsys.readouterr().out
    assert "SIM_PLAN_STREAK_OK" in out and "streak=2" in out
    assert not log.exists()


# ── 证据用例 ③ 正常空计划(当天无买信号) → 不触发 ──────────────────────────
def test_empty_plan_without_buy_signals_not_triggered(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True, reason="no_buy_signal")
    _snapshot(tmp_path, {D_PREV: [], D_MID: []})
    _senti(tmp_path, [(D_PREV, "g.s1", "sell"), (D_MID, "g.s2", "sell_special"),
                      (D, "g.s3", "sell")])
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 0
    assert "SIM_PLAN_STREAK_OK" in capsys.readouterr().out
    assert not log.exists()


# ── 证据用例 ④ 历史快照缺该日 → 不猜、不触发 ───────────────────────────────
def test_missing_history_snapshot_not_triggered(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    _senti(tmp_path, _buys(D, 6))
    # 不写快照文件
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 0
    out = capsys.readouterr().out
    assert "SIM_PLAN_STREAK_OK" in out and "不可确认" in out
    assert not log.exists()


# ── dry-run 不真发 ──────────────────────────────────────────────────────────
def test_dry_run_never_calls_notify(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe",
          detail="未入样宇宙(无跟踪 ETF) 1 个")
    _snapshot(tmp_path, {D_PREV: [], D_MID: []})
    _senti(tmp_path, _buys(D_PREV, 1) + _buys(D_MID, 1) + _buys(D, 1))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--dry-run", "--notify-script", str(stub))
    assert rc == 1
    assert "WOULD_NOTIFY" in capsys.readouterr().out
    assert not log.exists()


# ── 证据用例 ⑤ 缺口径输入 → rc=2 ───────────────────────────────────────────
def test_unknown_inputs_exit_2(tmp_path, capsys):
    _calendar(tmp_path)
    # 计划文件缺失
    _senti(tmp_path, _buys(D, 1))
    assert _run(tmp_path, "--now", NOW_EVENING) == 2
    # 计划在但 --date 与之不一致
    _plan(tmp_path, date=D, empty=True)
    assert _run(tmp_path, "--now", NOW_EVENING, "--date", D_MID) == 2
    # signal_daily 库缺失
    (tmp_path / "data" / "sentiment.db").unlink()
    assert _run(tmp_path, "--now", NOW_EVENING, "--date", D) == 2
    out = capsys.readouterr().out
    assert out.count("SIM_PLAN_STREAK_UNKNOWN") >= 3


def test_internal_exception_returns_unknown_rc2(tmp_path, monkeypatch, capsys):
    """内部异常 → rc=2 且 stderr 可见(不逃逸成 exit=1 被误标「已提醒」)。"""
    _plan(tmp_path, date=D, empty=True)
    _snapshot(tmp_path, {D_PREV: [], D_MID: []})
    _senti(tmp_path, _buys(D, 1))

    def boom(*_a, **_k):
        raise RuntimeError("boom-for-test")

    monkeypatch.setattr(chk, "buy_signal_counts", boom)
    assert _run(tmp_path, "--now", NOW_EVENING, "--date", D) == 2
    err = capsys.readouterr().err
    assert "检查器内部异常" in err and "boom-for-test" in err


# ── 证据用例 ⑥ 时间门控 ─────────────────────────────────────────────────────
def test_time_gate_before_2230_skips(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True)
    _snapshot(tmp_path, {D_PREV: [], D_MID: []})
    _senti(tmp_path, _buys(D_PREV, 1) + _buys(D_MID, 1) + _buys(D, 1))
    assert _run(tmp_path, "--now", "2026-12-23T22:00:00+08:00") == 0
    assert "未到计划生成时点" in capsys.readouterr().out


def test_previous_day_plan_skipped(tmp_path, capsys):
    """次日早晨仍在跑时, 计划 date 还是昨天 ⇒ 不重复提醒(skip)。"""
    _plan(tmp_path, date=D_MID, empty=True)   # 计划还是 12-22 的
    _snapshot(tmp_path, {D_PREV: [], D_PREV2: []})
    _senti(tmp_path, _buys(D_MID, 1))
    assert _run(tmp_path, "--now", "2026-12-23T10:00:00+08:00") == 0
    assert "计划未生成" in capsys.readouterr().out


# ── 真实链长: 连续 5 日空计划报告 5 日, 不压成 3 日 ────────────────────────
def test_longer_streak_reports_full_count(tmp_path, capsys):
    d5 = ("20261216", "20261217", "20261218", D_PREV, D_MID, D)
    _calendar(tmp_path, dates=d5)
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    # 1216 非空(断点), 其余 5 日空
    _snapshot(tmp_path, {"20261216": [{"etf_code": "510300"}],
                         "20261217": [], "20261218": [], D_PREV: [], D_MID: []})
    _senti(tmp_path, _buys("20261217", 1) + _buys("20261218", 1) + _buys(D_PREV, 1)
           + _buys(D_MID, 1) + _buys(D, 4))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 1
    assert "streak=5" in capsys.readouterr().out
    call = log.read_text(encoding="utf-8").strip()
    assert "连续5日空计划" in call
    # 只带当日细分, 历史日注明未留存
    assert "细分未留存" in call


# ── 纯判定单测: 连续链断点原因 ──────────────────────────────────────────────
def test_evaluate_streak_pure():
    days = [D_PREV, D_MID, D]
    states = {D_PREV: {"empty": True, "buy": 5},
              D_MID: {"empty": True, "buy": 3},
              D: {"empty": True, "buy": 7}}
    r = chk.evaluate_streak(days, states)
    assert r["trigger"] is True and r["streak"] == 3
    assert r["streak_days"] == days
    # 非空断链
    states[D_MID]["empty"] = False
    r2 = chk.evaluate_streak(days, states)
    assert r2["trigger"] is False and r2["streak"] == 1 and "计划非空" in r2["stopped_at"]
    # 空但无买信号断链
    states[D_MID]["empty"] = True
    states[D_MID]["buy"] = 0
    r3 = chk.evaluate_streak(days, states)
    assert r3["trigger"] is False and "没有买入信号" in r3["stopped_at"]
    # 未知断链(不猜)
    states[D_MID]["buy"] = 3
    states[D_MID]["empty"] = None
    r4 = chk.evaluate_streak(days, states)
    assert r4["trigger"] is False and "不可确认" in r4["stopped_at"]


# ── 边界单测: 计划/快照状态读取的降级形态 ──────────────────────────────────
def test_plan_state_fallbacks():
    # 旧格式无 empty 字段: 用 plan 列表是否为空兜底
    assert chk.plan_state({"date": D}, D)["empty"] is True
    assert chk.plan_state({"date": D, "plan": [{"etf_code": "1"}]}, D)["empty"] is False
    # date 不符 / 非 dict → None(未知, 不猜)
    assert chk.plan_state({"date": D_MID, "empty": True}, D) is None
    assert chk.plan_state(None, D) is None


def test_snapshot_empty_edge_cases():
    snap = {"schema_version": 1, "days": {D_MID: [], D_PREV: [{"etf_code": "1"}]}}
    assert chk.snapshot_empty(snap, D_MID) is True
    assert chk.snapshot_empty(snap, D_PREV) is False
    assert chk.snapshot_empty(snap, D) is None          # 缺该日 key
    assert chk.snapshot_empty(None, D_MID) is None      # 文件缺失
    assert chk.snapshot_empty({"days": {D_MID: "bad"}}, D_MID) is None  # 结构不符


# ── 挂载: schedule_monitor 尾部调用 ────────────────────────────────────────
def test_schedule_monitor_invokes_checker():
    src = (SCRIPTS / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert "check_sim_plan_streak.py" in src
    idx = src.index("check_sim_plan_streak.py")
    tail = src[idx: idx + 400]
    assert "--notify" in tail
    assert "--repo" in tail
    # 分支文案不得把 notice 说成 critical
    blk = src[idx - 300: idx + 1200]
    assert "notice, 非 critical" in blk
