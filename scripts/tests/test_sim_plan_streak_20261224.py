# -*- coding: utf-8 -*-
"""check_sim_plan_streak.py —— 「连续 N 日空计划却每天有买入信号」提醒(#423 P1-1, 2026-12-24)。

证据用例(§5.7 先写定):
  ① 连续 3 日空计划 + 每天有买信号 → 命中, 正文带 empty_detail;
  ② 只连续 2 日 → 不触发(前 2 天不提醒);
  ③ 正常空计划(当天无买信号) → 不触发;
  ④ 历史执行日早于 steps 留存下界 → 不可确认、不猜、不触发;
  ⑤ 缺口径输入(计划缺失 / steps 缺失 / 库缺失 / --date 不一致) → rc=2;
  ⑥ 时间门控(未到 22:30 / 计划 date≠今天) → 跳过;
  ⑦ 提醒是 notice 级(无 --severe/--tier, 飞书 alert 群 + 邮件), 6h dedup;
  ⑧ F1 回归(2026-12-24 审查): 快照 days[T]==[] 但 steps 有非回填 seq1 行 ⇒ 不算空、不断链
     (真实反例形态: 20261222 快照空但计划有 159059);
  ⑨ 只有回填行(backfilled=true)的执行日仍算空(12-16 形态);
  ⑩ 链长按真实天数报告; 窗口吃满时写「≥N」。

口径要点: 历史日「空计划」只认 auto_trade_steps 的非回填 seq1 买入行(#420 P0-1 事实源),
不再用 signal_kelly_day_snapshot 的空列表(见 F1)。测试全程冻结时钟(--now 注入, §18 L51),
告警全走桩(不真发, §18 L48)。
"""
import json
import sqlite3
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sim_plan_streak as chk  # noqa: E402

D6 = "20261216"
D5 = "20261217"
D4 = "20261218"
D_PREV = "20261219"
D_MID = "20261222"
D = "20261223"                      # 计划生成日(= signal_daily 日期)
CAL = (D6, D5, D4, D_PREV, D_MID, D)  # 6 个交易日(不足 30 日窗口, truncated=False 除非全中)
NOW_EVENING = "2026-12-23T22:40:00+08:00"
STUB_SENT = "[notify] 汇总：已发出 email/feishu\n"

# 各信号日 T 对应的计划执行日(buy_date = T 的下一交易日)
BD = {D6: D5, D5: D4, D4: D_PREV, D_PREV: D_MID, D_MID: D}


# ── fixture ────────────────────────────────────────────────────────────────
def _calendar(tmp_path: Path, dates=CAL) -> Path:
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


def _step(buy_date: str, code: str = "510300", *, seq: int = 1, action: str = "buy",
          backfilled: bool = False) -> dict:
    st = {"date": buy_date, "etf_code": code, "etf_name": f"ETF{code}", "amount": 10000,
          "seq": seq, "action": action, "order_price": 1.0, "status": "pending",
          "updated_at": "2026-12-20 22:30:05"}
    if backfilled:
        st["backfilled"] = True
    return st


def _steps(tmp_path: Path, rows: list[dict]) -> Path:
    d = tmp_path / "static-site" / "data"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "auto_trade_steps.json"
    p.write_text(json.dumps({"schema_version": "v1", "steps": rows}, ensure_ascii=False),
                 encoding="utf-8")
    return p


def _snapshot(tmp_path: Path, days: dict) -> Path:
    """历史快照(本脚本已不读它; 仅 F1 回归用例用来证明「快照空≠计划空」被正确忽略)。"""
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


def _flow_3day(tmp_path: Path) -> None:
    """标准 3 日命中形态: 1218 计划非空(断点), 1219/1222 空, 1223 当日计划空。"""
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe",
          detail="未入样宇宙(无跟踪 ETF) 5 个；被 AI 降亏过滤剔除 2 个")
    _steps(tmp_path, [_step(BD[D4])])         # D4=1218 → buy 1219 非空(链在这里断)
    _senti(tmp_path, _buys(D4, 2) + _buys(D_PREV, 3) + _buys(D_MID, 5) + _buys(D, 7))


# ── 证据用例 ① 连续 3 日空计划 + 每天有买信号 → 命中, 带 empty_detail ────────
def test_three_day_streak_triggers_notice_with_empty_detail(tmp_path, capsys):
    _flow_3day(tmp_path)
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 1
    out = capsys.readouterr().out
    assert f"EMPTY_PLAN_STREAK date={D} streak=3 level=NOTICE" in out
    assert f"sim_plan_empty_streak|{D}" in out
    calls = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 1, calls
    call = calls[0]
    assert "连续3日空计划" in call and D in call
    # 正文: empty_detail 分解原样带上(未入样 X / 降亏剔除 Y)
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
    # 1219 的 buy_date(20261222) 有非回填 seq1 → 1219 非空 ⇒ 链只剩 1223/1222 两天
    _steps(tmp_path, [_step(BD[D_PREV])])
    _senti(tmp_path, _buys(D_PREV, 2) + _buys(D_MID, 3) + _buys(D, 4))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 0
    out = capsys.readouterr().out
    assert "SIM_PLAN_STREAK_OK" in out and "streak=2" in out
    assert not log.exists()


# ── 证据用例 ③ 正常空计划(当天无买信号) → 不触发 ──────────────────────────
def test_empty_plan_without_buy_signals_not_triggered(tmp_path, capsys):
    _flow_3day(tmp_path)
    # 覆盖 sentiment.db: 只有卖信号
    (tmp_path / "data" / "sentiment.db").unlink()
    _senti(tmp_path, [(D_PREV, "g.s1", "sell"), (D_MID, "g.s2", "sell_special"),
                      (D, "g.s3", "sell")])
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 0
    assert "SIM_PLAN_STREAK_OK" in capsys.readouterr().out
    assert not log.exists()


# ── 证据用例 ④ 历史执行日早于 steps 留存下界 → 不可确认、不猜 ──────────────
def test_unknown_retention_floor_not_triggered(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    # steps 只有一条 20261224 的回填行 ⇒ 留存下界=20261224; 1222 的 buy_date(20261223) 早于下界
    _steps(tmp_path, [_step("20261224", backfilled=True)])
    _senti(tmp_path, _buys(D_MID, 3) + _buys(D, 4))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 0
    out = capsys.readouterr().out
    assert "SIM_PLAN_STREAK_OK" in out and "不可确认" in out
    assert not log.exists()


# ── 证据用例 ④b 空 steps 账本(合法 []) → 历史日一律未知, 造假警必须红 ──────
def test_empty_steps_ledger_no_false_alert(tmp_path, capsys):
    """判别力: 合法 steps=[] ⇒ floor="" ⇒ 历史日全未知、链在第一天历史日断掉。

    反例(修复前): 空账本被当成「历史全空计划」⇒ 6 个交易日全命中 ⇒ 假 notice(rc=1)。
    修复后: streak=1(只有当日计划可判)⇒ rc=0、零通知。若把「floor 为空即未知」改回
    「空账本照判空」, 本用例必红(判别力锚点)。
    """
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    _steps(tmp_path, [])                       # 合法空账本
    _senti(tmp_path, _buys(D6, 1) + _buys(D5, 1) + _buys(D4, 1) + _buys(D_PREV, 1)
           + _buys(D_MID, 1) + _buys(D, 1))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 0
    out = capsys.readouterr().out
    assert "SIM_PLAN_STREAK_OK" in out and "streak=1" in out and "不可确认" in out
    assert not log.exists()


# ── 证据用例 ⑤ 缺口径输入 → rc=2 ───────────────────────────────────────────
def test_unknown_inputs_exit_2(tmp_path, capsys):
    _senti(tmp_path, _buys(D, 1))
    # 计划文件缺失
    assert _run(tmp_path, "--now", NOW_EVENING) == 2
    # 计划在但 --date 与之不一致
    _plan(tmp_path, date=D, empty=True)
    assert _run(tmp_path, "--now", NOW_EVENING, "--date", D_MID) == 2
    # steps 账本缺失
    assert _run(tmp_path, "--now", NOW_EVENING, "--date", D) == 2
    # signal_daily 库缺失
    _steps(tmp_path, [_step(BD[D4])])
    (tmp_path / "data" / "sentiment.db").unlink()
    assert _run(tmp_path, "--now", NOW_EVENING, "--date", D) == 2
    out = capsys.readouterr().out
    assert out.count("SIM_PLAN_STREAK_UNKNOWN") >= 4


def test_internal_exception_returns_unknown_rc2(tmp_path, monkeypatch, capsys):
    """内部异常 → rc=2 且 stderr 可见(不逃逸成 exit=1 被误标「已提醒」)。"""
    _flow_3day(tmp_path)

    def boom(*_a, **_k):
        raise RuntimeError("boom-for-test")

    monkeypatch.setattr(chk, "buy_signal_counts", boom)
    assert _run(tmp_path, "--now", NOW_EVENING, "--date", D) == 2
    err = capsys.readouterr().err
    assert "检查器内部异常" in err and "boom-for-test" in err


# ── 证据用例 ⑥ 时间门控 ─────────────────────────────────────────────────────
def test_time_gate_before_2230_skips(tmp_path, capsys):
    _flow_3day(tmp_path)
    assert _run(tmp_path, "--now", "2026-12-23T22:00:00+08:00") == 0
    assert "未到计划生成时点" in capsys.readouterr().out


def test_previous_day_plan_skipped(tmp_path, capsys):
    """次日早晨仍在跑时, 计划 date 还是昨天 ⇒ 不重复提醒(skip)。"""
    _flow_3day(tmp_path)
    _plan(tmp_path, date=D_MID, empty=True)
    assert _run(tmp_path, "--now", "2026-12-23T10:00:00+08:00") == 0
    assert "计划未生成" in capsys.readouterr().out


# ── dry-run 不真发 ──────────────────────────────────────────────────────────
def test_dry_run_never_calls_notify(tmp_path, capsys):
    _flow_3day(tmp_path)
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--dry-run", "--notify-script", str(stub))
    assert rc == 1
    assert "WOULD_NOTIFY" in capsys.readouterr().out
    assert not log.exists()


# ── 证据用例 ⑧ F1 回归: 快照空但 steps 非回填行 → 不算空、不假警 ────────────
def test_snapshot_empty_but_steps_has_plan_not_empty(tmp_path, capsys):
    """真实 20261222 形态: 快照 days[20261222]==[] 但 steps 有非回填 seq1(buy_date=20261223)。

    旧实现(用快照空列表判空)会把 1222 当空计划 → 与事实相反; 新实现读 steps ⇒ 非空、断链。
    """
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    _steps(tmp_path, [_step(BD[D_MID])])          # 1222 的 buy_date=20261223 有真实计划行
    _snapshot(tmp_path, {D_MID: [], D_PREV: []})   # 快照空(旧口径的假空源), 必须被忽略
    _senti(tmp_path, _buys(D_MID, 3) + _buys(D, 4))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 0
    out = capsys.readouterr().out
    assert "SIM_PLAN_STREAK_OK" in out and "streak=1" in out
    assert not log.exists()


# ── 证据用例 ⑨ 只有回填行(backfilled=true)的执行日仍算空 ────────────────────
def test_backfilled_only_rows_still_count_as_empty(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    _steps(tmp_path, [_step(BD[D4]),                       # 1218 非空(断点)
                      _step(BD[D_PREV], backfilled=True),  # 1219 执行日只有回填行 → 算空
                      _step(BD[D_MID], backfilled=True)])  # 1222 执行日只有回填行 → 算空
    _senti(tmp_path, _buys(D4, 1) + _buys(D_PREV, 2) + _buys(D_MID, 3) + _buys(D, 4))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 1
    assert "streak=3" in capsys.readouterr().out
    assert "细分未留存" in log.read_text(encoding="utf-8")


# ── 证据用例 ⑩ 真实链长 / 窗口吃满写「≥N」 ─────────────────────────────────
def test_longer_streak_reports_full_count(tmp_path, capsys):
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    # 1216 非空断点(其 buy_date=20261217 有非回填行); 1217..1223 连续 5 日空
    _steps(tmp_path, [_step(BD[D6])])
    _senti(tmp_path, _buys(D5, 1) + _buys(D4, 1) + _buys(D_PREV, 1)
           + _buys(D_MID, 1) + _buys(D, 4))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 1
    assert "streak=5" in capsys.readouterr().out
    call = log.read_text(encoding="utf-8").strip()
    assert "连续5日空计划" in call
    assert "细分未留存" in call


def test_window_fully_hit_reports_at_least(tmp_path, capsys):
    """6 个交易日全部命中 = 窗口(不足 30 日)吃满 ⇒ 文案「≥6」, 不冒充精确值。"""
    _plan(tmp_path, date=D, empty=True, reason="not_in_universe")
    # 只放一条更早的回填行抬留存下界到 20261217(不影响判空), 其余执行日全空
    _steps(tmp_path, [_step(BD[D6], backfilled=True)])
    _senti(tmp_path, _buys(D6, 1) + _buys(D5, 1) + _buys(D4, 1) + _buys(D_PREV, 1)
           + _buys(D_MID, 1) + _buys(D, 1))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, "--now", NOW_EVENING, "--notify", "--notify-script", str(stub))
    assert rc == 1
    out = capsys.readouterr().out
    assert "streak=≥6" in out and "truncated=1" in out
    assert "连续≥6日空计划" in log.read_text(encoding="utf-8")


# ── 纯判定单测 ──────────────────────────────────────────────────────────────
def test_evaluate_streak_pure():
    days = [D_PREV, D_MID, D]
    states = {D_PREV: {"empty": True, "buy": 5},
              D_MID: {"empty": True, "buy": 3},
              D: {"empty": True, "buy": 7}}
    r = chk.evaluate_streak(days, states)
    assert r["trigger"] is True and r["streak"] == 3 and r["truncated"] is True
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


def test_plan_state_fallbacks():
    # 旧格式无 empty 字段: 用 plan 列表是否为空兜底
    assert chk.plan_state({"date": D}, D)["empty"] is True
    assert chk.plan_state({"date": D, "plan": [{"etf_code": "1"}]}, D)["empty"] is False
    # date 不符 / 非 dict → None(未知, 不猜)
    assert chk.plan_state({"date": D_MID, "empty": True}, D) is None
    assert chk.plan_state(None, D) is None


def test_steps_plan_empty_rules():
    doc = {"steps": [
        _step("20261223", "510300"),                        # 非回填 seq1 → 非空
        _step("20261222", "513650", backfilled=True),       # 只有回填 → 空
        _step("20261219", "510300", seq=2),                 # seq2 不算计划存在
        _step("20261218", "510300", action="sell"),         # sell 不算
    ]}
    floor = chk.steps_retention_floor(doc)
    assert floor == "20261218"
    assert chk.steps_plan_empty(doc, "20261223", floor) is False
    assert chk.steps_plan_empty(doc, "20261222", floor) is True
    assert chk.steps_plan_empty(doc, "20261219", floor) is True
    assert chk.steps_plan_empty(doc, "20261218", floor) is True
    assert chk.steps_plan_empty(doc, "20261217", floor) is None   # 早于留存下界
    # 空账本(floor 为空) ⇒ 未知, 不得当成「历史空计划」(否则全新部署/账本被清会造假警)
    assert chk.steps_plan_empty({"steps": []}, "20261223", "") is None
    assert chk.steps_plan_empty(None, "20261223", "") is None


# ── 挂载: schedule_monitor 尾部调用 ────────────────────────────────────────
def test_schedule_monitor_invokes_checker():
    src = (SCRIPTS / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert "check_sim_plan_streak.py" in src
    idx = src.index("check_sim_plan_streak.py")
    tail = src[idx: idx + 400]
    assert "--notify" in tail
    assert "--repo" in tail
    # F2: 外层 timeout 必须 > 内层(脚本内 notify 60s), 留梯度
    assert "timeout=120" in tail, tail
    # 分支文案不得把 notice 说成 critical
    blk = src[idx - 300: idx + 1200]
    assert "notice, 非 critical" in blk
