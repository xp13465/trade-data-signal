# -*- coding: utf-8 -*-
"""check_sim_trade_result.py —— 仿真链「业务结果」对账看门狗(P0-1, 2026-12-23)正反例。

判定口径: 期望买入(auto_trade_steps/nextday_plan) → 定格 signal → 成交 fill 逐标的对账;
`--as-of` 只看观测时点前写入的记录(防人工补跑把历史修绿)。
测试全程冻结时钟(--now/--as-of 注入, §18 L51: 禁依赖真实 today), 告警全走桩(不真发, §18 L48)。
"""
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sim_trade_result as chk  # noqa: E402
import sim_trade_db as db  # noqa: E402

D = "20261223"         # 事故业务日(计划买入日/exec_date)
D_PREV = "20261222"
D_OLD = "20261110"     # 早于仿真账本起始日(20261201)
CODE = "159059"
CODE2 = "510300"
NOW_AM = "2026-12-23T10:05:00+08:00"
NOW_LATE = "2026-12-23T17:40:00+08:00"

STUB_SENT = "[notify] 汇总：已发出 email/feishu\n"


# ── fixture 构造 ────────────────────────────────────────────────────────────
def _calendar(tmp_path: Path, dates=(D_PREV, D, D_OLD)) -> Path:
    p = tmp_path / "trade_dates.txt"
    p.write_text("\n".join(sorted(dates)) + "\n", encoding="utf-8")
    return p


def _steps(tmp_path: Path, items: list[dict]) -> Path:
    p = tmp_path / "auto_trade_steps.json"
    p.write_text(json.dumps({"schema_version": "v1", "steps": items},
                            ensure_ascii=False), encoding="utf-8")
    return p


def _step(date: str, code: str, seq: int = 1, action: str = "buy", *,
          updated_at: str = "2026-12-22 22:30:05", backfilled: bool = False) -> dict:
    st = {"date": date, "etf_code": code, "etf_name": f"ETF{code}", "amount": 10000,
          "seq": seq, "time_slot": "09:15", "action": action, "order_price": 1.0,
          "status": "pending", "updated_at": updated_at}
    if backfilled:
        st["backfilled"] = True
    return st


def _plan(tmp_path: Path, plan: list[dict], *, date: str = D_PREV, empty: bool = False,
          name: str = "nextday_plan.json") -> Path:
    p = tmp_path / name
    doc = {"date": date, "empty": empty}
    if not empty:
        doc["plan"] = plan
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


def _plan_item(code: str, buy_date: str = D) -> dict:
    return {"etf_code": code, "etf_name": f"ETF{code}", "prev_close": 1.0,
            "amount": 10000, "signal": "buy", "signal_date": D_PREV, "buy_date": buy_date}


def _db(tmp_path: Path) -> Path:
    p = tmp_path / "sim_trade.db"
    con = db.init_db(p)
    con.close()
    return p


def _add_signal(db_path: Path, code: str = CODE, *, exec_date: str = D,
                frozen_at: str = "2026-12-22T22:45:10+08:00", signal_id: str | None = None,
                supersedes: str | None = None) -> str:
    sid = signal_id or db.stable_id("sig", exec_date, code)
    con = db.connect(db_path)
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": sid, "signal_date": D_PREV, "exec_date": exec_date,
        "sell_due_date": "20270108", "index_id": code, "etf_code": code, "etf_name": f"ETF{code}",
        "signal": "buy", "source": "log", "frozen_at": frozen_at,
        "trigger_source": "nextday_plan.json", "supersedes_signal_id": supersedes,
        "created_at": frozen_at,
    })
    con.commit()
    con.close()
    return sid


def _add_fill(db_path: Path, signal_id: str, code: str = CODE, *, fill_date: str = D,
              created_at: str = "2026-12-23T09:50:20+08:00",
              status: str = "confirmed") -> str:
    order_id = db.stable_id("ord", signal_id, code)
    fill_id = db.stable_id("fill", order_id, fill_date)
    con = db.connect(db_path)
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": order_id, "signal_id": signal_id, "side": "buy", "action": "open",
        "etf_code": code, "etf_name": f"ETF{code}", "amount": 10000,
        "intended_at": "09:30", "triggered_at": created_at,
        "trigger_source": "sim_trade_trigger.buy_fill", "created_at": created_at,
    })
    db.insert_or_ignore(con, "sim_trade_fill", {
        "fill_id": fill_id, "order_id": order_id, "side": "buy", "fill_date": fill_date,
        "price_kind": "open", "price_raw": 1.0, "shares_real": 10000,
        "source": "realtime", "status": status, "created_at": created_at,
    })
    con.commit()
    con.close()
    return fill_id


def _add_event(db_path: Path, event_type: str, *, order_id: str | None = None,
               signal_id: str | None = None, event_at: str = "2026-12-23T09:51:00+08:00",
               code: str = CODE) -> None:
    con = db.connect(db_path)
    db.record_event(con, event_type, order_id=order_id, signal_id=signal_id,
                    payload={"stage": "buy_fill", "date": D, "reason": "no_price",
                             "etf_code": code},
                    source="test", event_at=event_at)
    con.commit()
    con.close()


def _run(tmp_path, db_path, cal_path, *extra):
    argv = ["--repo", str(tmp_path),
            "--db", str(db_path), "--trade-dates", str(cal_path),
            "--steps", str(tmp_path / "auto_trade_steps.json"),
            "--plan", str(tmp_path / "nextday_plan.json"), *extra]
    return chk.main(argv)


# ── 证据用例 ① incident 回放 ────────────────────────────────────────────────
def test_incident_replay_signal_missing(tmp_path, capsys):
    """12-22 计划/步骤含 159059, sim 账本为空, --as-of 2026-12-23T10:05 → rc=1 且告警含 159059。"""
    _steps(tmp_path, [_step(D, CODE, 1), _step(D, CODE, 2), _step(D, CODE, 3),
                      _step(D, CODE, 5, action="sell")])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 1
    out = capsys.readouterr().out
    assert "SIM_RESULT_FAIL" in out
    assert "kind=signal_missing" in out and CODE in out
    assert f"sim_result_signal_missing|{D}|{CODE}" in out


def test_incident_notify_called_with_critical_dedup(tmp_path, capsys):
    """--notify 时走桩: 断言 severe/去重键/去重窗, 不真发。"""
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [], empty=True)
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(
        "import sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stderr.write({STUB_SENT!r})\n", encoding="utf-8")
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM,
              "--notify", "--notify-script", str(stub))
    assert rc == 1
    calls = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 1, calls
    assert "--severe" in calls[0]
    assert f"sim_result_signal_missing|{D}|{CODE}" in calls[0]
    assert "--dedup-window 21600" in calls[0]


# ── 证据用例 ② normal 日 ────────────────────────────────────────────────────
def test_normal_day_ok(tmp_path, capsys):
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_fill(d, sid)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 0
    out = capsys.readouterr().out
    assert "SIM_RESULT_OK" in out and "expected=1" in out and "fills=1" in out


# ── 证据用例 ③ 空计划 ───────────────────────────────────────────────────────
def test_empty_plan_no_alert(tmp_path):
    _steps(tmp_path, [])
    _plan(tmp_path, [], empty=True)
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM) == 0


# ── 证据用例 ④ 部分成交 ────────────────────────────────────────────────────
def test_partial_fill_alert(tmp_path, capsys):
    _steps(tmp_path, [_step(D, CODE), _step(D, CODE2)])
    _plan(tmp_path, [_plan_item(CODE), _plan_item(CODE2)])
    d = _db(tmp_path)
    sid1 = _add_signal(d, CODE)
    _add_signal(d, CODE2)
    _add_fill(d, sid1, CODE)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 1
    out = capsys.readouterr().out
    assert f"sim_result_fill_missing|{D}|{CODE2}" in out
    assert f"sim_result_fill_missing|{D}|{CODE}" not in out
    assert "expected=2" in out and "fills=1" in out


# ── 证据用例 ⑤ --as-of 忽略补跑行, 仍报 missing ─────────────────────────────
def test_as_of_ignores_late_backfill_signal(tmp_path, capsys):
    """补跑 17:31 写的 signal 不得把 10:05 的事故修绿。"""
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    sid = _add_signal(d, CODE, frozen_at="2026-12-23T17:31:00+08:00")
    _add_fill(d, sid, created_at="2026-12-23T17:35:00+08:00")
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 1
    out = capsys.readouterr().out
    assert "kind=signal_missing" in out and CODE in out
    # 而实时视图(无 as-of)看到补跑后已完整 → rc=0
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_LATE) == 0


def test_as_of_excludes_late_fill(tmp_path, capsys):
    """09:55 signal 正常, 成交是 17:35 补写 → as-of 10:05 应报 fill_missing。"""
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    sid = _add_signal(d, CODE, frozen_at="2026-12-22T22:45:10+08:00")
    _add_fill(d, sid, created_at="2026-12-23T17:35:00+08:00")
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 1
    out = capsys.readouterr().out
    assert f"sim_result_fill_missing|{D}|{CODE}" in out


def test_as_of_ignores_late_supersede(tmp_path):
    """22:45 定格的有效 signal, 次日 17:31 才被计划变更 supersede → as-of 10:05 仍视旧行有效。"""
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    sid_old = _add_signal(d, CODE, frozen_at="2026-12-22T22:45:10+08:00")
    _add_fill(d, sid_old)
    _add_signal(d, CODE, signal_id="sig_new", frozen_at="2026-12-23T17:31:00+08:00",
                supersedes=sid_old)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM) == 0


# ── 合法失败/在途不双报 ────────────────────────────────────────────────────
def test_extra_signal_without_expected_still_checks_fill(tmp_path, capsys):
    """计划只期望 A, 但账本多出一条 B 的 signal 且零成交 → 同样报 B 的 fill_missing。"""
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    sid_a = _add_signal(d, CODE)
    _add_fill(d, sid_a, CODE)
    sid_b = _add_signal(d, CODE2)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 1
    out = capsys.readouterr().out
    assert f"sim_result_fill_missing|{D}|{CODE2}" in out
    assert sid_b  # 用上变量, 明确 B 的 signal 存在


def test_steps_updated_after_as_of_excluded(tmp_path):
    """期望源步骤行是事后(as_of 之后)回填的 → 不应计入事故时点的期望。"""
    _steps(tmp_path, [_step(D, CODE, updated_at="2026-12-23T17:35:00")])
    _plan(tmp_path, [], empty=True)
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM) == 0



def test_fill_failed_event_masks_alert(tmp_path):
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_event(d, "fill_failed", signal_id=sid, event_at="2026-12-23T09:52:00+08:00")
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM) == 0


def test_limit_pending_masks_alert(tmp_path):
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_event(d, "limit_pending", signal_id=sid, event_at="2026-12-23T09:50:30+08:00")
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM) == 0


# ── 交叉核对: 步骤表缺行但 plan 有 ─────────────────────────────────────────
def test_plan_only_expected_cross_check(tmp_path, capsys):
    _steps(tmp_path, [])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 1
    assert f"sim_result_signal_missing|{D}|{CODE}" in capsys.readouterr().out


# ── 边界: 早于账本起始日跳过 / 默认日期门控 / rc=2 ─────────────────────────
def test_pre_ledger_date_skipped(tmp_path, capsys):
    _steps(tmp_path, [])
    _plan(tmp_path, [], empty=True)
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D_OLD, "--now", NOW_AM) == 0
    assert "SIM_RESULT_SKIP" in capsys.readouterr().out


def test_default_date_gate_before_1005_uses_prev(capsys):
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        _steps(t, [])
        _plan(t, [], empty=True, date=D_OLD)   # D_PREV 的当日计划(calendar 中 D_PREV 的前一交易日)
        d = _db(t)
        cal = _calendar(t)
        rc = _run(t, d, cal, "--now", "2026-12-23T10:04:00+08:00")
        assert rc == 0
        assert f"date={D_PREV}" in capsys.readouterr().out
        _plan(t, [], empty=True, date=D_PREV)  # D 的当日计划
        rc = _run(t, d, cal, "--now", "2026-12-23T10:06:00+08:00")
        assert rc == 0
        assert f"date={D}" in capsys.readouterr().out


def test_unknown_inputs_exit_2(tmp_path, capsys):
    cal = _calendar(tmp_path)
    _steps(tmp_path, [])
    _plan(tmp_path, [], empty=True)
    # DB 缺失
    assert _run(tmp_path, tmp_path / "absent.db", cal, "--date", D, "--now", NOW_AM) == 2
    # 日历缺失
    d = _db(tmp_path)
    assert _run(tmp_path, d, tmp_path / "absent.txt", "--date", D, "--now", NOW_AM) == 2
    # 计划源两头都读不到
    (tmp_path / "auto_trade_steps.json").unlink()
    (tmp_path / "nextday_plan.json").unlink()
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_AM) == 2
    # 非交易日
    _steps(tmp_path, [])
    _plan(tmp_path, [], empty=True)
    assert _run(tmp_path, d, cal, "--date", "20261226", "--now", NOW_AM) == 2
    out = capsys.readouterr().out
    assert "SIM_RESULT_UNKNOWN" in out


def test_dry_run_never_calls_notify(tmp_path):
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [], empty=True)
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(f"open({str(log)!r}, 'a').write('called\\n')\n", encoding="utf-8")
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM,
              "--dry-run", "--notify-script", str(stub))
    assert rc == 1
    assert not log.exists()


def test_backfilled_only_expected_flagged(tmp_path, capsys):
    """只有历史回填链(backfilled=true)时仍报, 但正文标注「只来自历史回填」。"""
    _steps(tmp_path, [_step(D, CODE, backfilled=True)])
    _plan(tmp_path, [], empty=True)
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 1
    assert "kind=signal_missing" in capsys.readouterr().out


# ── P1-1(#423, 2026-12-24): 回填链两链分叉标题标注 ─────────────────────────
def test_backfilled_signal_missing_subject_tagged():
    """回填期望缺 signal → 标题含 [回填链] + 正文标「只来自历史回填」。"""
    res = chk.evaluate({"513650"}, {}, {}, {}, "20261217",
                       backfilled_only=frozenset({"513650"}))
    assert len(res["alerts"]) == 1
    a = res["alerts"][0]
    assert a["subject"].startswith("[告警][回填链] "), a["subject"]
    assert "513650" in a["subject"]
    assert "只来自历史回填链" in a["detail"]
    assert a["backfilled"] is True
    assert a["key"] == "sim_result_signal_missing|20261217|513650"


def test_non_backfilled_signal_missing_subject_unchanged():
    """当日真实计划(非回填)缺 signal → 标题保持原样, 不带 [回填链]。"""
    res = chk.evaluate({CODE}, {}, {}, {}, D)
    subj = res["alerts"][0]["subject"]
    assert subj == f"[告警] 仿真链零定格: {D} 计划买入 {CODE} 无 signal", subj
    assert "[回填链]" not in subj
    assert "只来自历史回填链" not in res["alerts"][0]["detail"]
    assert res["alerts"][0]["backfilled"] is False


def test_backfilled_expected_notify_subject_end_to_end(tmp_path, capsys):
    """端到端: 回填步骤(513650)缺 signal, --notify 桩收到的主题含 [回填链]。"""
    _steps(tmp_path, [_step("20261217", "513650", backfilled=True,
                            updated_at="2026-12-16 22:30:05")])
    _plan(tmp_path, [], empty=True, date="20261216")
    d = _db(tmp_path)
    cal = _calendar(tmp_path, dates=("20261216", "20261217", D_OLD))
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(
        "import sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stderr.write({STUB_SENT!r})\n", encoding="utf-8")
    rc = _run(tmp_path, d, cal, "--date", "20261217",
              "--as-of", "2026-12-17T10:05:00+08:00",
              "--notify", "--notify-script", str(stub))
    assert rc == 1
    out = capsys.readouterr().out
    assert "backfilled=1" in out
    calls = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 1, calls
    assert "[回填链]" in calls[0]
    assert "sim_result_signal_missing|20261217|513650" in calls[0]


# ── 期望源可用性: 步骤表缺失时的降级/拒绝 ─────────────────────────────────
def test_steps_missing_current_plan_still_judges(tmp_path, capsys):
    """步骤表缺失但 nextday_plan 是当日计划(date==前一交易日) → 用它兜底照判。"""
    _plan(tmp_path, [_plan_item(CODE)])          # date=D_PREV, buy_date=D
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    assert rc == 1
    assert f"sim_result_signal_missing|{D}|{CODE}" in capsys.readouterr().out


def test_steps_missing_stale_plan_unknown(tmp_path):
    """步骤表缺失且 nextday_plan 不是当日计划 → rc=2(不把读不到计划当空计划)。"""
    _plan(tmp_path, [_plan_item(CODE)], date="20260101", name="nextday_plan.json")
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM) == 2


# ── 审查返修 F2/B6(2026-12-23) ───────────────────────────────────────────
def test_empty_steps_and_missing_plan_unknown(tmp_path, capsys):
    """F2: steps 文件合法但为空 + plan 缺失 → rc=2(不把「读不到计划」当空计划假绿)。"""
    _steps(tmp_path, [])                      # 合法空 steps
    d = _db(tmp_path)
    cal = _calendar(tmp_path)                 # _run 指到一个不存在的 plan 文件
    assert _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM) == 2
    out = capsys.readouterr().out
    assert "SIM_RESULT_UNKNOWN" in out and "为空" in out


def test_internal_exception_returns_unknown_rc2(tmp_path, monkeypatch, capsys):
    """B6: 检查器自身抛异常 → rc=2 且 stderr 可见, 不逃逸成 exit=1 被调度链误标「已告警」。"""
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [], empty=True)
    d = _db(tmp_path)
    cal = _calendar(tmp_path)

    def boom(*_a, **_k):
        raise RuntimeError("boom-for-test")

    monkeypatch.setattr(chk, "collect_signals", boom)
    assert _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM) == 2
    err = capsys.readouterr().err
    assert "检查器内部异常" in err
    assert "RuntimeError" in err and "boom-for-test" in err


# ── 挂载: schedule_monitor 尾部调用 ────────────────────────────────────────
def test_schedule_monitor_invokes_checker():
    src = (SCRIPTS / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert "check_sim_trade_result.py" in src
    idx = src.index("check_sim_trade_result.py")
    tail = src[idx: idx + 400]
    assert "--notify" in tail
    assert "--repo" in tail


# ── #451 审查 P0: 同 ETF 不重复建仓(duplicate_position skip)不算「缺成交」 ──
def test_duplicate_position_skip_not_reported_missing(tmp_path, capsys):
    """被 duplicate_position 跳过的信号(有 signal、无 fill、有 skip 事件)→ 0 告警。

    判别力: 如果不把 buy_skipped_duplicate_position 当「已交代」, evaluate() 会判 fill_missing
    发假 critical(审查实测 sim_result_fill_missing|20261223|510300)。
    """
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    sid = _add_signal(d, CODE)
    _add_event(d, "buy_skipped_duplicate_position", signal_id=sid, code=CODE)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "kind=fill_missing" not in out
    assert f"sim_result_fill_missing|{D}|{CODE}" not in out


def test_true_missing_without_skip_event_still_critical(tmp_path, capsys):
    """对照组: 有 signal、无 fill、也没有 skip 事件 → 仍报 fill_missing critical。"""
    _steps(tmp_path, [_step(D, CODE)])
    _plan(tmp_path, [_plan_item(CODE)])
    d = _db(tmp_path)
    _add_signal(d, CODE)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", NOW_AM)
    out = capsys.readouterr().out
    assert rc == 1, out
    assert f"sim_result_fill_missing|{D}|{CODE}" in out


def test_repeated_skip_days_each_no_alert(tmp_path, capsys):
    """同一 ETF 连续多日持有期每天都 skip → 每天都不告警(防「首日起连续多日假 critical」)。"""
    d1, d2 = "20261223", "20261224"
    _steps(tmp_path, [_step(d1, CODE), _step(d2, CODE)])
    p = tmp_path / "nextday_plan.json"
    p.write_text(json.dumps({"date": D_PREV, "plan": [
        _plan_item(CODE, buy_date=d1), _plan_item(CODE, buy_date=d2)]}, ensure_ascii=False),
        encoding="utf-8")
    d = _db(tmp_path)
    _add_signal(d, CODE, exec_date=d1, signal_id="sig_d1")
    _add_signal(d, CODE, exec_date=d2, signal_id="sig_d2")
    # 两天的 skip 事件必须 payload 不同(record_event 按 payload 幂等, 同 payload 会被吞成一条)
    con = db.connect(d)
    for sid, day in (("sig_d1", d1), ("sig_d2", d2)):
        db.record_event(con, "buy_skipped_duplicate_position", signal_id=sid,
                        payload={"stage": "buy_fill", "date": day,
                                 "reason": "duplicate_position", "etf_code": CODE},
                        source="test", event_at="2026-12-23T09:51:00+08:00")
    con.commit()
    con.close()
    cal = _calendar(tmp_path, dates=(D_PREV, d1, d2))
    for day in (d1, d2):
        rc = _run(tmp_path, d, cal, "--date", day, "--as-of", NOW_AM)
        out = capsys.readouterr().out
        assert rc == 0, (day, out)
        assert f"sim_result_fill_missing|{day}|{CODE}" not in out
