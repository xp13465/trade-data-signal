# -*- coding: utf-8 -*-
"""#411 仿真「晚到信号追补」证据用例(2026-12-25, feat/late-signal-exec-20261225)。

用户拍板(2026-12-25):真实链对晚到信号会回填 auto_trade_steps 买入行(backfilled=true),
仿真链此前只消费当日 nextday_plan → 两链分叉(12-17 513650 实例)。裁定:仿真链**消费回填行,
在下一个动作时点(次日 09:50 buy_fill)按真实可成交价补执行**,标「回填链」;不追溯历史价
(L65:动作时点可成交价,bar close 在 [low,high] 内,缺 bar 不成交)。

本文件是 §5.7「证据用例先写」的落地,逐条对应派单证据用例:
  ① 窗内回填行 → 次日 09:50 补执行,价格 = 09:50 bar close(动作时点可成交价);
  ② 超窗(>1 动作窗口)→ 不补 + 审计事件 backfill_catchup_skipped;
  ③ 账本已有 → 幂等不重复(原计划已有 exec_date=B / 已达补);
  ④ 正常当日计划行为不变(无回填行 → catchup=0,正常 signal 照常买入);
  ⑤ 价格不可成交(缺 bar)→ unfillable 不成交 + fill_failed 事件;
  ⑥ 对账:B 日回填行追补后从 [回填链] FAIL 转 OK;未追补仍报 [回填链]。

日期/价格全注入(args.date / trade_dates / bars_json),无 today() 依赖,禁时敏。
"""
import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sim_trade_result as chk  # noqa: E402
import sim_trade_db as db  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402

CODE = "513650"
D_PREV2 = "20261216"   # 2 个动作窗口前(超窗)
D_PREV = "20261217"    # 1 个动作窗口前(窗内)
D = "20261218"         # 本次 buy_fill 业务日(补执行日)
DATES = ["20261215", "20261216", "20261217", "20261218", "20261219",
         "20261222", "20261223", "20261224", "20261225", "20261226",
         "20261229", "20261230", "20261231", "20270105"]


def _bars_json(path: Path, *, date_s: str, include_0950: bool = True) -> str:
    """注入当日 5 分钟 bar(标签=结束时间);09:50 bar close=0.617 落在 [0.613,0.617]。"""
    rows = [{"time": "09:35", "open": 0.600, "high": 0.613, "low": 0.600, "close": 0.612,
             "volume": 2173300, "interval": "5min"}]
    if include_0950:
        rows.append({"time": "09:50", "open": 0.615, "high": 0.617, "low": 0.613,
                     "close": 0.617, "volume": 384100, "interval": "5min"})
    path.write_text(json.dumps({CODE: rows}, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _env(root: Path, *, date: str = D, bars_path=None, mode="quote_at_action") -> Namespace:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    etf_db = root / "etf.db"
    con = sqlite3.connect(etf_db)
    con.execute("CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT, open REAL,"
                " close REAL, accum_nav REAL, PRIMARY KEY(etf_code, date))")
    # 信号日 B 的 accum/close 参照(补执行 signal 引用)
    con.executemany("INSERT INTO etf_daily VALUES (?,?,?,?,?,?)", [
        (CODE, CODE, D_PREV, 0.598, 0.600, 0.600),
        (CODE, CODE, D_PREV2, 0.590, 0.592, 0.592),
    ])
    con.commit()
    con.close()
    return Namespace(
        date=date, db=str(root / "sim.db"), data_dir=str(data),
        plan_json=str(data / "nextday_plan.json"), s06_json=str(data / "kelly.json"),
        etf_db=str(etf_db), trade_dates=str(data / "trade_dates.txt"),
        log_dir=str(root / "logs"), prices_json=None, truncate_to=None,
        dry_run=False, force=True, stage="buy_fill",
        exec_mode=mode, bars_json=bars_path, fill_on_submit=False,
        max_volume_ratio=None, executor="mock", scenario="low_open",
        mock_state=None, notify_dry_run=True,
    )


def _steps(root: Path, items: list[dict]) -> None:
    (root / "data" / "auto_trade_steps.json").write_text(
        json.dumps({"schema_version": "v1", "steps": items}, ensure_ascii=False),
        encoding="utf-8")


def _backfill_buy_step(date_s: str, code: str = CODE, seq: int = 1,
                       order_price: float = 1.325, shares_planned: float = 7500) -> dict:
    return {"date": date_s, "etf_code": code, "etf_name": f"ETF{code}", "amount": 10000,
            "shares_planned": shares_planned, "status": "pending", "signal": "buy_aux",
            "track_score": 54.3, "updated_at": "2026-12-17 22:30:05", "seq": seq,
            "time_slot": "14:55", "action": "buy", "order_price": order_price,
            "backfilled": True}


def _rows(db_path: str, sql: str, params=()) -> list:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _events(db_path: str, event_type: str) -> list:
    return _rows(db_path, "SELECT * FROM sim_trade_event WHERE event_type=?", (event_type,))


# --------------------------------------------------------------- 证据用例 ① 窗内补执行
def test_1_in_window_catchup_fills_at_action_price(tmp_path):
    """回填行 buy_date=D_PREV(窗内),于 D 09:50 补执行,成交价=09:50 bar close 0.617。"""
    root = Path(tmp_path)
    bars = _bars_json(root / "bars.json", date_s=D)
    a = _env(root, date=D, bars_path=bars)
    _steps(root, [_backfill_buy_step(D_PREV)])
    stats = trig.run_buy_fill(a)

    assert stats["catchup_inserted"] == 1, stats
    sig = _rows(a.db, "SELECT * FROM sim_trade_signal WHERE etf_code=? AND source='backfill'", (CODE,))
    assert len(sig) == 1, sig
    assert sig[0]["exec_date"] == D, sig
    # 原信号日 = buy_date 的前一交易日(D_PREV 的前一日 = D_PREV2)
    assert sig[0]["signal_date"] == D_PREV2
    assert sig[0]["backfill_orig_date"] == D_PREV
    assert sig[0]["trigger_source"] == "backfill_catchup"
    fills = _rows(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")
    assert len(fills) == 1, fills
    f = fills[0]
    assert abs(f["price_raw"] - 0.617) < 1e-9, f          # 动作时点可成交价(非开盘 0.615)
    assert f["price_kind"] == "intraday" and f["fill_time"] == "09:50", f
    assert f["fill_date"] == D
    assert _events(a.db, "backfill_catchup"), "缺 backfill_catchup 审计事件"


def test_1c_same_day_buy_date_catchup(tmp_path):
    """回填行 buy_date==D(窗内)· 当日 09:50 补执行: signal_date=前一交易日(严格 <exec_date)。"""
    root = Path(tmp_path)
    bars = _bars_json(root / "bars.json", date_s=D)
    a = _env(root, date=D, bars_path=bars)
    _steps(root, [_backfill_buy_step(D)])  # buy_date == 今天
    stats = trig.run_buy_fill(a)
    assert stats["catchup_inserted"] == 1, stats
    sig = _rows(a.db, "SELECT * FROM sim_trade_signal WHERE source='backfill'")
    assert len(sig) == 1 and sig[0]["exec_date"] == D, sig
    assert sig[0]["signal_date"] == D_PREV  # prev_day(D)==D_PREV
    assert _rows(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'"), "当日窗内应成交"


def test_1b_catchup_idempotent_on_rerun(tmp_path):
    """同日 buy_fill 重跑 → 追补 signal/fill 不重复。"""
    root = Path(tmp_path)
    bars = _bars_json(root / "bars.json", date_s=D)
    a = _env(root, date=D, bars_path=bars)
    _steps(root, [_backfill_buy_step(D_PREV)])
    trig.run_buy_fill(a)
    trig.run_buy_fill(a)  # 重跑
    sig = _rows(a.db, "SELECT * FROM sim_trade_signal WHERE etf_code=? AND source='backfill'", (CODE,))
    fills = _rows(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")
    assert len(sig) == 1, sig
    assert len(fills) == 1, fills


# --------------------------------------------------------------- 证据用例 ② 超窗不补
def test_2_out_of_window_not_caught_up(tmp_path):
    """回填行 buy_date=D_PREV2(>1 动作窗口)→ 不补,记 backfill_catchup_skipped 事件。"""
    root = Path(tmp_path)
    bars = _bars_json(root / "bars.json", date_s=D)
    a = _env(root, date=D, bars_path=bars)
    _steps(root, [_backfill_buy_step(D_PREV2)])
    stats = trig.run_buy_fill(a)

    assert stats["catchup_inserted"] == 0, stats
    assert stats["catchup_skipped_window"] == 1, stats
    assert _rows(a.db, "SELECT * FROM sim_trade_signal") == []
    sk = _events(a.db, "backfill_catchup_skipped")
    assert len(sk) == 1, sk
    payload = json.loads(sk[0]["payload"])
    assert payload["orig_date"] == D_PREV2 and payload["reason"] == "out_of_window"
    assert "回填链" in payload["note"]
    # 再跑一次仍不重复记事件(幂等 note)
    trig.run_buy_fill(a)
    assert len(_events(a.db, "backfill_catchup_skipped")) == 1


# --------------------------------------------------------------- 证据用例 ③ 幂等(账本已有)
def test_3_already_in_ledger_not_duplicated(tmp_path):
    """账本已有该 code 在 exec_date==B 的原计划 signal → 不补(幂等)。"""
    root = Path(tmp_path)
    bars = _bars_json(root / "bars.json", date_s=D)
    a = _env(root, date=D, bars_path=bars)
    _steps(root, [_backfill_buy_step(D_PREV)])
    con = db.init_db(a.db)
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": db.stable_id("A", D_PREV, D_PREV, CODE, "orig"),
        "signal_date": D_PREV, "exec_date": D_PREV, "sell_due_date": "20261231",
        "index_id": CODE, "etf_code": CODE, "signal": "buy", "source": "log",
        "frozen_at": "2026-12-16T22:45:00+08:00", "trigger_source": "nextday_plan.json",
        "created_at": "2026-12-16T22:45:00+08:00"})
    con.commit()
    con.close()
    stats = trig.run_buy_fill(a)
    assert stats["catchup_inserted"] == 0 and stats["catchup_already"] >= 1, stats
    bf = _rows(a.db, "SELECT * FROM sim_trade_signal WHERE source='backfill'")
    assert bf == [], bf


# --------------------------------------------------------------- 证据用例 ④ 正常当日计划不变
def test_4_normal_plan_behavior_unchanged(tmp_path):
    """无回填行 → catchup 全 0;当日正常 signal 照常由 buy_fill 买入。"""
    root = Path(tmp_path)
    bars = _bars_json(root / "bars.json", date_s=D)
    a = _env(root, date=D, bars_path=bars)
    _steps(root, [])  # 无回填行
    con = db.init_db(a.db)
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": db.stable_id("A", D_PREV, D, CODE, "normal"),
        "signal_date": D_PREV, "exec_date": D, "sell_due_date": "20261231",
        "index_id": CODE, "etf_code": CODE, "signal": "buy", "source": "log",
        "amount": 10000, "plan_prev_close": 1.325,
        "signal_accum_nav": 0.600, "signal_close_raw": 0.600,
        "frozen_at": "2026-12-17T22:45:00+08:00", "trigger_source": "nextday_plan.json",
        "created_at": "2026-12-17T22:45:00+08:00"})
    con.commit()
    con.close()
    stats = trig.run_buy_fill(a)
    assert stats["catchup_inserted"] == 0
    assert stats["catchup_skipped_window"] == 0
    assert stats["catchup_already"] == 0
    fills = _rows(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")
    assert len(fills) == 1 and abs(fills[0]["price_raw"] - 0.617) < 1e-9, fills


# --------------------------------------------------------------- 证据用例 ⑦ 非交易日不插入
def test_7_non_trading_day_no_catchup(tmp_path):
    """date 不在交易日历(工作日节假日)→ 不追补(不进 append-only 行, 留待下一真实交易日)。

    timer 是 Mon..Fri 不认节假日;若非交易日插入 exec_date=非交易日的 signal, 幂等层会让
    下一个真实交易日不再补(用户语义被静默作废), 且非交易日无 bar → unfillable 静默失败。
    """
    root = Path(tmp_path)
    holiday = "20270101"  # 周五, 不在 DATES(节假日)
    assert holiday not in DATES
    bars = _bars_json(root / "bars.json", date_s=holiday)
    a = _env(root, date=holiday, bars_path=bars)
    # 回填行 B = 节假日的前一交易日 20261231(若不加非交易日守卫则会被当窗内补执行)
    _steps(root, [_backfill_buy_step("20261231")])
    stats = trig.run_buy_fill(a)
    assert stats["catchup_inserted"] == 0, stats
    assert stats["catchup_skipped_window"] == 0, stats
    assert _rows(a.db, "SELECT * FROM sim_trade_signal") == []
    assert _rows(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'") == []


# --------------------------------------------------------------- 证据用例 ⑤ 不可成交不成交
def test_5_unfillable_no_bar_no_fill(tmp_path):
    """缺 09:50 bar → quote_at_action data_missing → 不成交,写 fill_failed;追补 signal 仍在。"""
    root = Path(tmp_path)
    bars = _bars_json(root / "bars.json", date_s=D, include_0950=False)
    a = _env(root, date=D, bars_path=bars)
    _steps(root, [_backfill_buy_step(D_PREV)])
    stats = trig.run_buy_fill(a)
    assert stats["catchup_inserted"] == 1, stats
    assert _rows(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'") == []
    assert _events(a.db, "fill_failed"), "缺 bar 未成交必须留 fill_failed 事件"


# --------------------------------------------------------------- 证据用例 ⑥ 对账消警
def _add_catchup_signal(db_path: str, *, orig=D_PREV, exec_date=D,
                        frozen="2026-12-18T09:50:10+08:00", with_fill=True) -> None:
    con = db.connect(db_path)
    sid = db.stable_id("A", orig, exec_date, CODE, "backfill")
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": sid, "signal_date": orig, "exec_date": exec_date,
        "sell_due_date": "20261231", "index_id": CODE, "etf_code": CODE, "signal": "buy",
        "source": "backfill", "trigger_source": "backfill_catchup",
        "backfill_orig_date": orig, "frozen_at": frozen, "created_at": frozen})
    if with_fill:
        order_id = db.stable_id("ord", sid)
        db.insert_or_ignore(con, "sim_trade_order", {
            "order_id": order_id, "signal_id": sid, "side": "buy", "action": "open",
            "etf_code": CODE, "etf_name": f"ETF{CODE}", "amount": 10000,
            "intended_at": "09:30", "triggered_at": frozen,
            "trigger_source": "sim_trade_trigger.buy_fill", "created_at": frozen})
        db.insert_or_ignore(con, "sim_trade_fill", {
            "fill_id": db.stable_id("fill", order_id), "order_id": order_id, "side": "buy",
            "fill_date": exec_date, "price_kind": "intraday", "price_raw": 0.617,
            "shares_real": 7500, "source": "realtime", "status": "confirmed",
            "created_at": frozen})
    con.commit()
    con.close()


def _reconcile_env(root: Path) -> str:
    (root / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    (root / "auto_trade_steps.json").write_text(json.dumps(
        {"schema_version": "v1", "steps": [_backfill_buy_step(D_PREV)]}, ensure_ascii=False),
        encoding="utf-8")
    (root / "nextday_plan.json").write_text(json.dumps(
        {"date": D_PREV2, "empty": True}, ensure_ascii=False), encoding="utf-8")
    dbp = str(root / "sim_trade.db")
    con = db.init_db(dbp)
    con.close()
    return dbp


def _run_reconcile(root: Path, dbp: str, date_s: str, as_of: str) -> int:
    argv = ["--repo", str(root), "--db", dbp,
            "--trade-dates", str(root / "trade_dates.txt"),
            "--steps", str(root / "auto_trade_steps.json"),
            "--plan", str(root / "nextday_plan.json"),
            "--date", date_s, "--as-of", as_of]
    # --as-of 落在追补(frozen=D 09:50)之前 → 事故时点未见追补 → 仍报(负例);
    # 之后 → 已补执行 → 消警。这里由调用方传 as_of 控制。
    return chk.main(argv)


def test_6_reconcile_turns_ok_after_catchup(tmp_path, capsys):
    """B 日回填行 + 追补 signal(backfill_orig_date=B)→ B 日对账由 FAIL 转 OK。"""
    root = Path(tmp_path)
    dbp = _reconcile_env(root)
    _add_catchup_signal(dbp, orig=D_PREV, exec_date=D)
    rc = _run_reconcile(root, dbp, D_PREV, "2026-12-18T10:05:00+08:00")
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "SIM_RESULT_OK" in out


def test_6b_reconcile_still_alerts_without_catchup(tmp_path, capsys):
    """未追补(无 backfill_orig_date=B 的 signal)→ B 日对账仍报 [回填链]。"""
    root = Path(tmp_path)
    dbp = _reconcile_env(root)
    rc = _run_reconcile(root, dbp, D_PREV, "2026-12-18T10:05:00+08:00")
    out = capsys.readouterr().out
    assert rc == 1, out
    # 未追补仍报回填链(signal_missing, backfilled=1;[回填链] 前缀在 notify 正文)
    assert "backfilled=1" in out
    assert f"sim_result_signal_missing|{D_PREV}|{CODE}" in out


def test_6c_as_of_before_catchup_still_alerts(tmp_path, capsys):
    """--as-of 早于追补 frozen_at → 追补不算(防事后补跑掩盖事故时点)→ 仍报。"""
    root = Path(tmp_path)
    dbp = _reconcile_env(root)
    _add_catchup_signal(dbp, orig=D_PREV, exec_date=D)
    # as_of 落在追补(2026-12-18T09:50:10)之前
    rc = _run_reconcile(root, dbp, D_PREV, "2026-12-18T09:50:00+08:00")
    out = capsys.readouterr().out
    assert rc == 1, out
    assert f"sim_result_signal_missing|{D_PREV}|{CODE}" in out


def test_collect_catchup_orig_dates_handles_missing_column(tmp_path):
    """旧库无 backfill_orig_date 列 → 返回空集不报错(sim_trade_db 迁移前兼容)。"""
    root = Path(tmp_path)
    dbp = str(root / "old.db")
    con = sqlite3.connect(dbp)
    con.execute("CREATE TABLE sim_trade_signal (etf_code TEXT, frozen_at TEXT)")
    con.commit()
    con.close()
    con2 = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
    try:
        assert chk.collect_catchup_orig_dates(con2, D_PREV, None) == set()
    finally:
        con2.close()
