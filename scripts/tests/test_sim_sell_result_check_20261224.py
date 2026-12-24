# -*- coding: utf-8 -*-
"""check_sim_trade_result.py 卖出侧对账(#427, 2026-12-24)证据用例。

病灶: D+10 到期卖出「计划有、账本零成交、又没有任何失败记录」时, 既有
check_sell_due_reminder(只做 14:50 提醒)与 check_sim_trade_days(只看阶段有没有跑)
都判健康。本测试把「到期卖出 → 实际卖出成交 → 合法失败/在途」三方对账的正反例钉死。

测试全程冻结时钟(--now/--as-of 注入, §18 L51: 禁依赖真实 today);
告警全走桩或 dry(不真发, §18 L48)。
"""
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sim_trade_result as chk  # noqa: E402
import sim_trade_db as db  # noqa: E402

D = "20261223"            # 到期日 sell_due_date(也是买入侧的 exec_date 取值域)
D_PREV = "20261222"
D_SIGNAL = "20261209"     # 持仓买入执行日(远早于 D, 不进买入侧当日对账)
CODE = "513050"
CODE2 = "159059"
NOW_GATE = "2026-12-23T15:06:00+08:00"   # 卖出侧 15:05 门控之后
NOW_BEFORE_GATE = "2026-12-23T15:00:00+08:00"
NOW_AFTER_SETTLE = "2026-12-23T23:00:00+08:00"


# ── fixture ────────────────────────────────────────────────────────────────
def _calendar(tmp_path: Path) -> Path:
    p = tmp_path / "trade_dates.txt"
    p.write_text("\n".join(sorted({D_SIGNAL, D_PREV, D})) + "\n", encoding="utf-8")
    return p


def _buy_sources_quiet(tmp_path: Path) -> None:
    """把买入侧置为「合法空计划日」: steps 空 + nextday_plan 是 D 的当日计划(empty)。"""
    (tmp_path / "auto_trade_steps.json").write_text(
        json.dumps({"schema_version": "v1", "steps": []}, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "nextday_plan.json").write_text(
        json.dumps({"date": D_PREV, "empty": True}, ensure_ascii=False), encoding="utf-8")


def _db(tmp_path: Path) -> Path:
    p = tmp_path / "sim_trade.db"
    con = db.init_db(p)
    con.close()
    return p


def _add_signal(db_path: Path, code: str = CODE, *,
                sell_due_date: str = D, exec_date: str = D_SIGNAL,
                frozen_at: str = "2026-12-09T22:45:10+08:00") -> str:
    sid = db.stable_id("sig", exec_date, code, sell_due_date)
    con = db.connect(db_path)
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": sid, "signal_date": "20261208", "exec_date": exec_date,
        "sell_due_date": sell_due_date, "index_id": code, "etf_code": code,
        "etf_name": f"ETF{code}", "signal": "buy", "source": "log", "frozen_at": frozen_at,
        "trigger_source": "nextday_plan.json", "supersedes_signal_id": None,
        "created_at": frozen_at,
    })
    con.commit()
    con.close()
    return sid


def _add_sell_fill(db_path: Path, signal_id: str, code: str = CODE, *,
                   fill_date: str = D, created_at: str = "2026-12-23T14:55:40+08:00",
                   status: str = "provisional") -> str:
    order_id = db.stable_id("ord", signal_id, "sell")
    fill_id = db.stable_id("fill", order_id, fill_date, status)
    con = db.connect(db_path)
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": order_id, "signal_id": signal_id, "side": "sell", "action": "close",
        "etf_code": code, "etf_name": f"ETF{code}", "qty_plan": 10000, "amount": None,
        "intended_at": "14:55", "triggered_at": created_at,
        "trigger_source": "sim_trade_trigger.sell_order", "created_at": created_at,
    })
    db.insert_or_ignore(con, "sim_trade_fill", {
        "fill_id": fill_id, "order_id": order_id, "side": "sell", "fill_date": fill_date,
        "fill_time": "14:55", "price_kind": "intraday", "price_raw": 1.2,
        "shares_real": 10000, "source": "realtime", "status": status, "created_at": created_at,
    })
    con.commit()
    con.close()
    return fill_id


def _add_sell_event(db_path: Path, event_type: str, signal_id: str, *,
                    event_at: str = "2026-12-23T14:56:00+08:00", reason: str = "broker_rejected",
                    code: str = CODE, stage: str = "sell_order",
                    order_id: str | None = None) -> None:
    con = db.connect(db_path)
    db.record_event(con, event_type, signal_id=signal_id, order_id=order_id,
                    payload={"stage": stage, "date": D, "reason": reason,
                             "etf_code": code},
                    source="test", event_at=event_at)
    con.commit()
    con.close()


def _add_sell_order(db_path: Path, signal_id: str, code: str = CODE, *,
                    created_at: str = "2026-12-23T14:55:00+08:00") -> str:
    """只建卖单(不建成交): 真实 settle 失败事件都挂在卖单上(no_etf_daily_close 等)。"""
    order_id = db.stable_id("ord", signal_id, "sell")
    con = db.connect(db_path)
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": order_id, "signal_id": signal_id, "side": "sell", "action": "close",
        "etf_code": code, "etf_name": f"ETF{code}", "qty_plan": 10000,
        "intended_at": "14:55", "triggered_at": created_at,
        "trigger_source": "sim_trade_trigger.sell_order", "created_at": created_at,
    })
    con.commit()
    con.close()
    return order_id


def _add_buy_fill(db_path: Path, signal_id: str, code: str = CODE, *,
                  fill_date: str = D_SIGNAL,
                  created_at: str = "2026-12-09T09:50:20+08:00") -> str:
    """有效买入成交(供「持仓卡开」判定: 有买入且到期后仍未真实卖出)。"""
    order_id = db.stable_id("ord", signal_id, "buy")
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
        "source": "realtime", "status": "confirmed", "created_at": created_at,
    })
    con.commit()
    con.close()
    return fill_id


def _add_sell_trigger(db_path: Path, signal_id: str, *, status: str = "error",
                      code: str = CODE, finished_at: str = "2026-12-23T14:56:00+08:00") -> None:
    con = db.connect(db_path)
    db.record_trigger(
        con, trigger_id=db.stable_id("trg", signal_id, status), stage="sell_order",
        business_date=D, action="sell", intended_at=f"{D}T14:55:00+08:00",
        triggered_at=finished_at, finished_at=finished_at, status=status,
        reason="broker_rejected", signal_id=signal_id, etf_code=code, etf_name=f"ETF{code}",
        side="sell", action_time=f"{D}T14:55:00+08:00", qty=10000.0,
    )
    con.commit()
    con.close()


def _run(tmp_path: Path, db_path: Path, cal_path: Path, *extra: str) -> int:
    argv = ["--repo", str(tmp_path),
            "--db", str(db_path), "--trade-dates", str(cal_path),
            "--steps", str(tmp_path / "auto_trade_steps.json"),
            "--plan", str(tmp_path / "nextday_plan.json"), *extra]
    return chk.main(argv)


# ── 用例 ①: 到期卖出 + 零成交 + 无失败事件 → critical ─────────────────────
def test_sell_due_zero_fill_no_event_alerts(tmp_path, capsys):
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    _add_signal(d)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE)
    assert rc == 1
    out = capsys.readouterr().out
    assert "SIM_RESULT_FAIL" in out
    assert "kind=sell_missing" in out and CODE in out
    assert f"sim_result_sell_missing|{D}|{CODE}" in out


# ── 用例 ②: 正常卖出成交(provisional 14:55)→ OK ─────────────────────────
def test_sell_fill_ok(tmp_path, capsys):
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_sell_fill(d, sid)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE) == 0
    out = capsys.readouterr().out
    assert "SIM_RESULT_OK" in out and f"sell_date={D}" in out and "sells_fills=1" in out


# ── 用例 ③: 合法失败事件 / 在途 → 不报 ───────────────────────────────────
def test_sell_fill_failed_event_explained(tmp_path):
    """fill_failed(broker_rejected / position_insufficient 类拒单)已记录 → 不判静默。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_sell_event(d, "fill_failed", sid)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE) == 0


def test_sell_skipped_no_fill_terminal(tmp_path):
    """持仓不足前提(sell_skipped_no_fill)→ 合法终态, 不误报。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_sell_event(d, "sell_skipped_no_fill", sid, reason="no_valid_buy_fill")
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE) == 0


def test_sell_price_unavailable_pending(tmp_path):
    """14:55 引擎不成交、等 22:50 settle(price_unavailable)→ 在途, 不报。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_sell_event(d, "price_unavailable", sid, reason="engine_limit_board")
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE) == 0


def test_sell_error_trigger_explained(tmp_path):
    """只有触发行 status=error(无事件)也算账本已记失败, 不报。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_sell_trigger(d, sid, status="error")
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE) == 0


def test_sell_explanation_after_as_of_excluded(tmp_path, capsys):
    """失败事件在观测时点之后才写 → 当时仍是静默, 应报(--as-of 防事后修绿)。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_sell_event(d, "fill_failed", sid, event_at="2026-12-23T17:35:00+08:00")
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", "2026-12-23T15:10:00+08:00")
    assert rc == 1
    assert f"sim_result_sell_missing|{D}|{CODE}" in capsys.readouterr().out


# ── 用例 ④: --as-of 防补跑修绿 ────────────────────────────────────────────
def test_sell_as_of_excludes_late_fill(tmp_path, capsys):
    """settle 22:51 才确认的卖出成交不能把 15:10 时点的静默修绿。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_sell_fill(d, sid, created_at="2026-12-23T22:51:00+08:00", status="confirmed")
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", "2026-12-23T15:10:00+08:00")
    assert rc == 1
    assert f"sim_result_sell_missing|{D}|{CODE}" in capsys.readouterr().out
    # 实时视图(settle 后)看到成交 → OK
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE) == 0


# ── 用例 ⑤: 非到期日不判 ─────────────────────────────────────────────────
def test_sell_non_due_date_not_judged(tmp_path):
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    _add_signal(d, sell_due_date="20270108")
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE) == 0


# ── 时点门控: 15:05 前判上一交易日(终态), 15:05 后判当日 ─────────────────
def test_sell_gate_before_1505_uses_prev_day(tmp_path, capsys):
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    _add_signal(d)  # 到期日 D
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--now", NOW_BEFORE_GATE)
    assert rc == 0
    out = capsys.readouterr().out
    assert f"sell_date={D_PREV}" in out          # 卖出侧仍判上一交易日
    assert f"sell_date={D}" not in out
    rc = _run(tmp_path, d, cal, "--now", NOW_GATE)
    assert rc == 1                               # 过点后判 D, 零成交报出
    assert f"sim_result_sell_missing|{D}|{CODE}" in capsys.readouterr().out


def test_mark_fill_not_counted_as_sell(tmp_path, capsys):
    """未平仓估值标记(price_kind='mark', side='sell')不是真实卖出 → 仍报零成交。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    order_id = db.stable_id("ord", sid, "sell")
    con = db.connect(d)
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": order_id, "signal_id": sid, "side": "sell", "action": "close",
        "etf_code": CODE, "etf_name": f"ETF{CODE}", "qty_plan": 10000,
        "intended_at": "22:45", "triggered_at": "2026-12-23T22:45:00+08:00",
        "trigger_source": "backfill_mark", "created_at": "2026-12-23T22:45:00+08:00",
    })
    db.insert_or_ignore(con, "sim_trade_fill", {
        "fill_id": db.stable_id("mk", order_id, D), "order_id": order_id, "side": "sell",
        "fill_date": D, "fill_time": "22:45", "price_kind": "mark", "price_raw": 1.2,
        "shares_real": 10000, "source": "backfill_mark", "status": "provisional",
        "created_at": "2026-12-23T22:45:00+08:00",
    })
    con.commit()
    con.close()
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE)
    assert rc == 1
    assert f"sim_result_sell_missing|{D}|{CODE}" in capsys.readouterr().out


def test_buy_failure_event_does_not_mask_sell_gap(tmp_path, capsys):
    """同一 signal 在 10 天前买入阶段记过 fill_failed(buy_fill) → 不得当成卖出侧已解释。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    buy_order = db.stable_id("ord", sid, "buy")
    con = db.connect(d)
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": buy_order, "signal_id": sid, "side": "buy", "action": "open",
        "etf_code": CODE, "etf_name": f"ETF{CODE}", "amount": 10000,
        "intended_at": "09:30", "triggered_at": "2026-12-09T09:50:00+08:00",
        "trigger_source": "sim_trade_trigger.buy_fill", "created_at": "2026-12-09T09:50:00+08:00",
    })
    db.record_event(con, "fill_failed", order_id=buy_order, signal_id=sid,
                    payload={"stage": "buy_fill", "date": D_SIGNAL, "reason": "no_price"},
                    source="test", event_at="2026-12-09T10:00:00+08:00")
    con.commit()
    con.close()
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE)
    assert rc == 1
    assert f"sim_result_sell_missing|{D}|{CODE}" in capsys.readouterr().out


# ── 补充期望源: auto_trade_steps 卖出行(仅限 sim 账本已出现的标的) ────────
def test_steps_sell_row_in_ledger_universe_alerts(tmp_path, capsys):
    _buy_sources_quiet(tmp_path)
    (tmp_path / "auto_trade_steps.json").write_text(json.dumps({
        "schema_version": "v1",
        "steps": [{"date": D_SIGNAL, "etf_code": CODE, "etf_name": f"ETF{CODE}",
                   "action": "sell", "sell_date": D, "status": "pending",
                   "updated_at": "2026-12-22 22:30:05"}],
    }, ensure_ascii=False), encoding="utf-8")
    d = _db(tmp_path)
    _add_signal(d, sell_due_date="20270108")     # 同一笔买入(exec_date 匹配), 到期日不同
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE)
    assert rc == 1
    assert f"sim_result_sell_missing|{D}|{CODE}" in capsys.readouterr().out


def test_steps_sell_row_outside_ledger_not_alerted(tmp_path):
    """纯真实链(steps)的卖出行, sim 账本从未出现该标的 → 不报(两套账不同源)。"""
    _buy_sources_quiet(tmp_path)
    (tmp_path / "auto_trade_steps.json").write_text(json.dumps({
        "schema_version": "v1",
        "steps": [{"date": "20261208", "etf_code": "510999", "etf_name": "ETF510999",
                   "action": "sell", "sell_date": D, "status": "pending",
                   "updated_at": "2026-12-22 22:30:05"}],
    }, ensure_ascii=False), encoding="utf-8")
    d = _db(tmp_path)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE) == 0


# ── 告警链路: 卖出侧 key 走 critical 直发 + 6h 去重窗 ─────────────────────
def test_sell_notify_stub_critical_dedup(tmp_path, capsys):
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    _add_signal(d)
    cal = _calendar(tmp_path)
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(
        "import sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "sys.stderr.write('[notify] 汇总：已发出 email/feishu\\n')\n", encoding="utf-8")
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE,
              "--notify", "--notify-script", str(stub))
    assert rc == 1
    calls = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 1, calls
    assert "--severe" in calls[0]
    assert f"sim_result_sell_missing|{D}|{CODE}" in calls[0]
    assert "--dedup-window 21600" in calls[0]


# ── F1 返修(2026-12-24 审查): settle 终态失败 → 持仓卡开必须报 ─────────────
def test_settle_terminal_failure_open_position_stuck(tmp_path, capsys):
    """有有效买入、settle 失败(no_etf_daily_close)且仍 closed=0 → sell_stuck critical。

    审查实测的假绿: settle fill_failed 曾被当「已解释」, 而 run_settle 无 _alert、云上
    unit 未开 EXEC_ALERTS_ENABLED、过期持仓无重试 ⇒ 持仓永久卡开仍判健康。
    """
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_buy_fill(d, sid)
    sell_oid = _add_sell_order(d, sid)
    _add_sell_event(d, "fill_failed", sid, order_id=sell_oid, stage="settle",
                    reason="no_etf_daily_close", event_at="2026-12-23T22:50:10+08:00")
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE)
    assert rc == 1
    out = capsys.readouterr().out
    assert "kind=sell_stuck" in out
    assert f"sim_result_sell_stuck|{D}|{CODE}" in out
    assert f"sim_result_sell_missing|{D}|{CODE}" not in out


def test_settle_failure_without_open_position_no_alert(tmp_path):
    """settle 失败但该笔没有有效买入(无持仓可卡)→ 不报(无卡开对象)。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    sell_oid = _add_sell_order(d, sid)
    _add_sell_event(d, "fill_failed", sid, order_id=sell_oid, stage="settle",
                    reason="no_etf_daily_close", event_at="2026-12-23T22:50:10+08:00")
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE) == 0


def test_cross_round_buy_settle_failure_does_not_explain_sell(tmp_path, capsys):
    """同 code 另一轮持仓的「买入 settle 失败」不得被当成卖链已解释(跨轮 payload 陷阱)。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid_due = _add_signal(d, sell_due_date=D, exec_date=D_SIGNAL)  # 到期这笔: 无买入成交
    sid_other = _add_signal(d, sell_due_date="20270105", exec_date=D)
    _add_buy_fill(d, sid_other, fill_date=D, created_at="2026-12-23T09:50:20+08:00")
    buy_oid = db.stable_id("ord", sid_other, "buy")
    _add_sell_event(d, "fill_failed", sid_other, order_id=buy_oid, stage="settle",
                    reason="no_etf_daily_close", event_at="2026-12-23T22:50:10+08:00")
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE)
    assert rc == 1
    out = capsys.readouterr().out
    assert f"sim_result_sell_missing|{D}|{CODE}" in out
    assert f"sim_result_sell_stuck|{D}|{CODE}" not in out


def test_open_position_without_record_before_settle_missing(tmp_path, capsys):
    """settle 未完成(15:06)且零记录 → 早报 sell_missing(此时还有 22:50 兜底机会)。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_buy_fill(d, sid)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE)
    assert rc == 1
    out = capsys.readouterr().out
    assert f"sim_result_sell_missing|{D}|{CODE}" in out
    assert f"sim_result_sell_stuck|{D}|{CODE}" not in out


def test_open_position_without_any_record_after_settle_stuck(tmp_path, capsys):
    """settle 完成后(23:00)仍 open 且零记录 → sell_stuck(持仓卡开)。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_buy_fill(d, sid)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE)
    assert rc == 1
    out = capsys.readouterr().out
    assert f"sim_result_sell_stuck|{D}|{CODE}" in out
    assert f"sim_result_sell_missing|{D}|{CODE}" not in out


def test_same_code_one_sold_one_open_still_stuck(tmp_path, capsys):
    """同 code 两笔到期持仓: 一笔已卖、一笔仍开 → 已成交不得吞掉卡开告警。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid_sold = _add_signal(d, sell_due_date=D, exec_date=D_SIGNAL)
    _add_buy_fill(d, sid_sold)
    _add_sell_fill(d, sid_sold)
    sid_open = _add_signal(d, sell_due_date=D, exec_date=D_PREV)
    _add_buy_fill(d, sid_open, fill_date=D_PREV, created_at="2026-12-22T09:50:20+08:00")
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE)
    assert rc == 1
    assert f"sim_result_sell_stuck|{D}|{CODE}" in capsys.readouterr().out


# ── F1 二次返修(2026-12-24): 真实主流程「在途+settle失败」按时点判定 ──────
def _real_failure_shape(tmp_path, event_type="price_unavailable",
                        reason="engine_limit_board") -> Path:
    """真实主流程形状: 14:55 失败事件(orderless/order 均可)+ 22:50 settle 失败, 持仓 open。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_buy_fill(d, sid)
    sell_oid = _add_sell_order(d, sid)
    _add_sell_event(d, event_type, sid, order_id=sell_oid, stage="sell_order",
                    reason=reason, event_at="2026-12-23T14:56:00+08:00")
    _add_sell_event(d, "fill_failed", sid, order_id=sell_oid, stage="settle",
                    reason="no_etf_daily_close", event_at="2026-12-23T22:50:10+08:00")
    return d


def test_inflight_before_settle_not_stuck(tmp_path):
    """S 日 15:15(settle 未跑): price_unavailable 在途 → 不报(还有 22:50 兜底)。"""
    d = _real_failure_shape(tmp_path)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--as-of", "2026-12-23T15:15:00+08:00")
    assert rc == 0


def test_inflight_after_settle_stuck(tmp_path, capsys):
    """同一形状到 S 日 23:30(settle 已跑仍 open)→ sell_stuck。"""
    d = _real_failure_shape(tmp_path)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", "2026-12-23T23:30:00+08:00")
    assert rc == 1
    out = capsys.readouterr().out
    assert f"sim_result_sell_stuck|{D}|{CODE}" in out


def test_broker_rejected_after_settle_stuck(tmp_path, capsys):
    """sell_order broker_rejected + settle 失败 + open, settle 后 → 同样报卡开。"""
    d = _real_failure_shape(tmp_path, event_type="fill_failed", reason="broker_rejected")
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE)
    assert rc == 1
    assert f"sim_result_sell_stuck|{D}|{CODE}" in capsys.readouterr().out


def test_stuck_rechecked_next_morning(tmp_path, capsys):
    """次日 09:30 默认日期仍指回 S(15:05 前判上一交易日) → 仍报 sell_stuck。"""
    d = _real_failure_shape(tmp_path)
    cal = _calendar(tmp_path)
    cal.write_text("\n".join(sorted({D_SIGNAL, D_PREV, D, "20261224"})) + "\n",
                   encoding="utf-8")
    rc = _run(tmp_path, d, cal, "--now", "2026-12-24T09:30:00+08:00")
    assert rc == 1
    assert f"sim_result_sell_stuck|{D}|{CODE}" in capsys.readouterr().out


def test_orderless_no_fill_event_without_etf_code_explained(tmp_path):
    """真实形状: sell_skipped_no_fill 无 order、payload 不带 etf_code → 靠 signal 兜底不误报。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    con = db.connect(d)
    db.record_event(con, "sell_skipped_no_fill", signal_id=sid,
                    payload={"stage": "sell_order", "date": D, "reason": "no_valid_buy_fill",
                             "buy_fill_id": None, "buy_shares_real": None},
                    source="test", event_at="2026-12-23T14:56:00+08:00")
    con.commit()
    con.close()
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE) == 0


def test_limit_pending_with_open_position_not_stuck(tmp_path):
    """在途类(limit_pending)即使持仓仍开也不报(可自愈, 等后续成交)。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_buy_fill(d, sid)
    _add_sell_event(d, "limit_pending", sid, stage="sell_order", reason="limit_pending")
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE) == 0


def test_sell_filled_after_due_not_stuck(tmp_path):
    """到期后次日补卖(fill_date=D+1)也算已卖, settle 失败不再报卡开。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid = _add_signal(d)
    _add_buy_fill(d, sid)
    sell_oid = _add_sell_order(d, sid)
    _add_sell_fill(d, sid, fill_date="20261224", created_at="2026-12-24T14:56:00+08:00",
                   status="confirmed")
    _add_sell_event(d, "fill_failed", sid, order_id=sell_oid, stage="settle",
                    reason="no_etf_daily_close", event_at="2026-12-23T22:50:10+08:00")
    cal = _calendar(tmp_path)
    cal.write_text("\n".join(sorted({D_SIGNAL, D_PREV, D, "20261224"})) + "\n",
                   encoding="utf-8")
    assert _run(tmp_path, d, cal, "--date", D, "--now", NOW_AFTER_SETTLE) == 0


# ── F2 返修: 买入期望源 rc=2 时卖出侧仍判 ─────────────────────────────────
def test_sell_still_judged_when_buy_source_unknown(tmp_path, capsys):
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    _add_signal(d)                      # 到期卖出, 零成交无记录
    cal = _calendar(tmp_path)
    # 破坏买入期望源: steps 与 plan 都读不到
    (tmp_path / "auto_trade_steps.json").unlink()
    (tmp_path / "nextday_plan.json").unlink()
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE)
    assert rc == 2                      # 买入侧无法判定
    out = capsys.readouterr().out
    assert "SIM_RESULT_UNKNOWN" in out
    assert f"sim_result_sell_missing|{D}|{CODE}" in out   # 卖出侧照常判出
    assert "SIM_RESULT_SELL" in out


# ── F4 返修: steps 卖出行宇宙按 exec_date 严格匹配 ────────────────────────
def test_steps_sell_row_cross_round_not_included(tmp_path, capsys):
    """同 code 但步骤行 date != 账本 exec_date(跨轮持仓)→ 不纳入期望, 不误报。"""
    _buy_sources_quiet(tmp_path)
    (tmp_path / "auto_trade_steps.json").write_text(json.dumps({
        "schema_version": "v1",
        "steps": [{"date": "20261201", "etf_code": CODE, "etf_name": f"ETF{CODE}",
                   "action": "sell", "sell_date": D, "status": "pending",
                   "updated_at": "2026-12-22 22:30:05"}],
    }, ensure_ascii=False), encoding="utf-8")
    d = _db(tmp_path)
    _add_signal(d, sell_due_date="20270108", exec_date=D_SIGNAL)  # 实际持仓是另一轮
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE)
    assert rc == 0
    assert "sell_missing" not in capsys.readouterr().out


def test_steps_sell_row_as_of_excluded_from_universe(tmp_path):
    """账本 signal 在观测时点后才入账 → 该 code 不进 steps 宇宙, 不误报。"""
    _buy_sources_quiet(tmp_path)
    (tmp_path / "auto_trade_steps.json").write_text(json.dumps({
        "schema_version": "v1",
        "steps": [{"date": D_SIGNAL, "etf_code": CODE, "etf_name": f"ETF{CODE}",
                   "action": "sell", "sell_date": D, "status": "pending",
                   "updated_at": "2026-12-22 22:30:05"}],
    }, ensure_ascii=False), encoding="utf-8")
    d = _db(tmp_path)
    _add_signal(d, sell_due_date="20270108",
                frozen_at="2026-12-23T17:31:00+08:00")   # as_of 之后才定格
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D,
                "--as-of", "2026-12-23T15:10:00+08:00") == 0


def test_sell_multiple_codes_only_missing_alerted(tmp_path, capsys):
    """两只到期: 一只成交、一只零成交 → 只报零成交那只。"""
    _buy_sources_quiet(tmp_path)
    d = _db(tmp_path)
    sid1 = _add_signal(d, CODE)
    _add_signal(d, CODE2)
    _add_sell_fill(d, sid1, CODE)
    cal = _calendar(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D, "--now", NOW_GATE)
    assert rc == 1
    out = capsys.readouterr().out
    assert f"sim_result_sell_missing|{D}|{CODE2}" in out
    assert f"sim_result_sell_missing|{D}|{CODE}" not in out
