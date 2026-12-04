# -*- coding: utf-8 -*-
"""批 3b G8b:模拟账本接 BrokerClient(mock 场景矩阵 / real stub 隔离 / fail-closed / 文件锁)。

红线:全部 tmp_path + MockBroker/本地 stub;不发外网、不下真实单、不发通知。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import export_sim_trade as export_mod  # noqa: E402
import sim_trade_db as db  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402
import sim_file_lock  # noqa: E402
from broker.base import OrderResult  # noqa: E402

DATES = ["20260105", "20260106", "20260107", "20260108", "20260109",
         "20260112", "20260113", "20260114", "20260115", "20260116",
         "20260119", "20260120", "20260121", "20260122", "20260123"]


def _env(tmp_path: Path, *, scenario: str = "low_open", executor: str = "mock") -> Namespace:
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "nextday_plan.json").write_text(json.dumps({
        "date": "20260105",
        "plan": [{"etf_code": "510300", "etf_name": "沪深300ETF", "prev_close": 4.00,
                  "amount": 10000, "signal": "buy", "track_score": 90.0,
                  "signal_date": "20260105", "buy_date": "20260106", "rating": "high"}],
    }, ensure_ascii=False), encoding="utf-8")
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    (data / "prices_buy.json").write_text(json.dumps({"510300": 4.02}), encoding="utf-8")
    etf_db = tmp_path / "etf.db"
    con = sqlite3.connect(etf_db)
    con.execute("CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT, open REAL,"
                " close REAL, accum_nav REAL, PRIMARY KEY(etf_code, date))")
    con.executemany("INSERT INTO etf_daily VALUES (?,?,?,?,?,?)", [
        ("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
        ("510300", "沪深300ETF", "20260106", 4.02, 4.05, 4.05),
        ("510300", "沪深300ETF", "20260119", 4.28, 4.30, 4.30),
    ])
    con.commit()
    con.close()
    return Namespace(
        date="20260105", db=str(tmp_path / "sim.db"), data_dir=str(data),
        plan_json=str(data / "nextday_plan.json"),
        s06_json=str(data / "kelly_mode_s06_state.json"),
        etf_db=str(etf_db), trade_dates=str(data / "trade_dates.txt"),
        log_dir=str(tmp_path / "logs"), prices_json=None, truncate_to=None,
        dry_run=False, force=True, stage="signal", executor=executor, scenario=scenario,
        mock_state=None, notify_dry_run=False,
        # 2026-12-05 仿真保真度: 默认模式改 quote_at_action, 旧用例显式回旧口径
        # (open_0930 开盘价链路), 保持 2026-12-03 原语义; 新口径见 test_sim_exec_fidelity
        exec_mode="open_0930",
    )


def _q(db_path, sql, params=()):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def test_mock_low_open_fill_has_broker_order_id_and_executor(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    stats = trig.run_buy_fill(a)
    assert stats["fills"] == 1, stats

    order = _q(a.db, "SELECT * FROM sim_trade_order WHERE side='buy'")[0]
    assert order["broker_order_id"] and order["broker_order_id"].startswith("MB")
    assert json.loads(order["response_payload"])["status"] == "filled"
    fill = _q(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")[0]
    assert fill["executor"] == "sim"
    assert fill["shares_real"] == 2400.0
    assert fill["price_raw"] == pytest.approx(4.02)
    trigger = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE action='buy'")[0]
    assert trigger["executor"] == "sim" and trigger["status"] == "filled"
    assert trigger["executor_order_id"] == order["broker_order_id"]


def test_mock_no_fill_records_unfilled_and_settle_second_source(tmp_path):
    a = _env(tmp_path, scenario="no_fill")
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    stats = trig.run_buy_fill(a)
    assert stats["fill_failed"] == 1, stats
    assert stats["alerts"] and stats["alerts"][0]["kind"] == "order_failed"
    trigger = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE action='buy'")[0]
    assert (trigger["status"], trigger["reason"]) == ("error", "broker_unfilled")
    order = _q(a.db, "SELECT * FROM sim_trade_order WHERE side='buy'")[0]
    assert order["broker_order_id"] and order["initial_status"] == "submitted"
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_fill")[0]["n"] == 0

    # settle 保留 etf_daily 第二来源:未成交单仍能补写成 confirmed 买入。
    a.prices_json = None
    s = trig.run_settle(a)
    assert s["buy_backfilled"] == 1, s
    fill = _q(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")[0]
    assert (fill["status"], fill["source"]) == ("confirmed", "etf_daily")


def test_mock_rejected_records_reject_reason(tmp_path):
    a = _env(tmp_path, scenario="limit_up_reject")
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    stats = trig.run_buy_fill(a)
    assert stats["fill_failed"] == 1, stats
    trigger = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE action='buy'")[0]
    assert (trigger["status"], trigger["reason"]) == ("rejected", "broker_rejected")
    assert "limit_up" in (trigger["error_detail"] or "")
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_fill")[0]["n"] == 0


def test_mock_partial_fill_confirmed_and_not_inflated_by_settle(tmp_path):
    a = _env(tmp_path, scenario="partial_fill")
    # 场景默认 fill_cap_shares=3000 > 委托 2400 ⇒ 整单成交;测试内缩小上限造部分成交。
    (SCRIPTS / "broker" / "scenarios.json")  # 保持只读引用,不改仓库文件
    import broker.mock_client as mc
    orig = mc.load_scenario

    def _patched(name, path=None):
        scen = orig(name, path)
        if name == "partial_fill":
            scen = dict(scen)
            scen["fill_cap_shares"] = 1000
        return scen

    mc.load_scenario = _patched
    try:
        trig.run_signal(a)
        a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
        stats = trig.run_buy_fill(a)
    finally:
        mc.load_scenario = orig
    assert stats["fills"] == 1, stats
    fill = _q(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")[0]
    assert fill["status"] == "confirmed" and fill["shares_real"] == 1000.0
    trigger = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE action='buy'")[0]
    assert (trigger["status"], trigger["reason"]) == ("partial", "broker_partial")

    a.prices_json = None
    s = trig.run_settle(a)
    assert (s["buy_confirmed"], s["buy_backfilled"]) == (0, 0), s
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_fill WHERE side='buy'")[0]["n"] == 1


class _RealStub:
    """real 执行器的本地 stub(不联网): 固定成交 2400@4.02。"""

    price_overrides = None

    def market_buy(self, security, amount, *, client_order_id=None):
        return OrderResult(security=security, side="buy", status="filled", amount=int(amount),
                           price=4.02, filled_amount=int(amount), filled_price=4.02,
                           broker_account="REAL-ACC", broker_order_id="RO-REAL-1",
                           entrust_no="RE-1", client_status="filled",
                           client_order_id=client_order_id)

    def positions(self):
        return []

    def today_entrusts(self):
        return []


class _RealRejectSellStub(_RealStub):
    """real 执行器买入固定成交、卖出固定拒单(不联网),用于「卖单无成交」兜底场景。"""

    def market_sell(self, security, amount, *, client_order_id=None):
        return OrderResult(security=security, side="sell", status="rejected",
                           amount=int(amount), price=4.28, filled_amount=0,
                           broker_account="REAL-ACC", broker_order_id="RO-REAL-S1",
                           entrust_no="RE-S1", client_status="rejected",
                           reject_reason="limit_down", message="跌停无法卖出",
                           client_order_id=client_order_id)


def test_mock_and_real_stub_do_not_overwrite(tmp_path, monkeypatch):
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    assert trig.run_buy_fill(a)["fills"] == 1

    monkeypatch.setattr(trig, "build_executor_broker", lambda args: _RealStub())
    a.executor = "real"
    stats = trig.run_buy_fill(a)
    assert stats["fills"] == 1, stats

    orders = _q(a.db, "SELECT * FROM sim_trade_order WHERE side='buy' ORDER BY created_at")
    assert len(orders) == 2
    assert orders[0]["order_id"] != orders[1]["order_id"]
    assert all(o["broker_order_id"] for o in orders)
    fills = _q(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy' ORDER BY created_at")
    assert sorted(f["executor"] for f in fills) == ["real", "sim"]
    assert sorted({t["executor"] for t in
                   _q(a.db, "SELECT * FROM sim_trade_trigger WHERE action='buy'")}) == ["real", "sim"]


def test_mock_and_real_same_db_position_view_counts_once(tmp_path, monkeypatch):
    """R4: 同库 mock+real 两套 order/fill 时,仓位视图/导出只计一次(不重复计数)。"""
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    assert trig.run_buy_fill(a)["fills"] == 1
    monkeypatch.setattr(trig, "build_executor_broker", lambda args: _RealStub())
    a.executor = "real"
    assert trig.run_buy_fill(a)["fills"] == 1

    con = db.connect(a.db)
    try:
        rows = con.execute("SELECT * FROM v_sim_trade_position").fetchall()
        assert len(rows) == 1, [dict(r) for r in rows]
        row = rows[0]
        # 收敛语义:优先 real(真实执行优先于模拟)
        assert row["buy_executor"] == "real"
        assert row["buy_shares_real"] == 2400
        positions = export_mod.export_positions(con)
        assert len(positions) == 1
        summary = export_mod.export_summary(con)
        assert summary["counts"] == {"signals": 1, "closed": 0, "open": 1, "no_fill": 0}
    finally:
        con.close()


def test_settle_twice_with_dual_executor_confirms_active_only(tmp_path, monkeypatch):
    """R4 残留: 双 executor 同库 + settle 连跑两次 ⇒ 第二次不确认 mock 的 provisional。

    第 1 次 settle 只确认 active executor(real)的 provisional; 第 2 次不得把 mock 的
    provisional 也升成 confirmed。同时 export_trades 只列 active executor 成交(1 行),
    避免同 signal 在成交列表出现两笔重复买入。
    """
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    assert trig.run_buy_fill(a)["fills"] == 1
    monkeypatch.setattr(trig, "build_executor_broker", lambda args: _RealStub())
    a.executor = "real"
    assert trig.run_buy_fill(a)["fills"] == 1

    a.prices_json = None
    s1 = trig.run_settle(a)
    assert s1["buy_confirmed"] == 1, s1
    # 第二次 settle: mock 的 provisional 不能被选中确认
    s2 = trig.run_settle(a)
    assert s2["buy_confirmed"] == 0, s2

    confirmed = _q(a.db, "SELECT executor, status FROM sim_trade_fill"
                         " WHERE side='buy' AND status='confirmed'")
    assert len(confirmed) == 1, [dict(r) for r in confirmed]
    assert confirmed[0]["executor"] == "real"

    con = db.connect(a.db)
    try:
        trades, meta = export_mod.export_trades(con)
        assert len(trades) == 1, trades
        assert (trades[0]["side"], trades[0]["status"]) == ("buy", "confirmed")
        assert meta["shown"] == meta["total"] == 1, meta
    finally:
        con.close()


def test_settle_twice_dual_executor_no_fill_sells_closes_active_once(tmp_path, monkeypatch):
    """R4 残留(卖出兜底): 双 executor + 双卖单均无成交 + 生产默认 settle 连跑两次。

    生产 settle timer 不带 --executor(mock/sim)。旧代码兜底 fill 用
    ``prev_executor or ledger_executor(args)`` ⇒ 兜底确认被打成 sim, 而 active executor=real
    时 v_sim_trade_position 按 real 找不到它 ⇒ 持仓永不闭合, 且每次 settle 都再确认一条。
    期望: 第 1 次 sell_settled=1(executor=real, active), 第 2 次 0; confirmed sell=1; 视图 closed=1。
    """
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    assert trig.run_buy_fill(a)["fills"] == 1
    with monkeypatch.context() as m:
        m.setattr(trig, "build_executor_broker", lambda args: _RealRejectSellStub())
        a.executor = "real"
        assert trig.run_buy_fill(a)["fills"] == 1  # 双买 ⇒ active executor=real

    # 两张卖单都拒单/未成交: mock 走 fill_disabled 场景, real 走拒单 stub。
    sell_prices = Path(a.data_dir) / "prices_sell.json"
    sell_prices.write_text(json.dumps({"510300": 4.28}), encoding="utf-8")
    from broker.mock_client import MockBroker  # noqa: PLC0415
    a.executor = "mock"
    a.date, a.prices_json = "20260119", str(sell_prices)
    with monkeypatch.context() as m:
        m.setattr(trig, "build_executor_broker",
                  lambda args: MockBroker(scenario="no_fill", date=args.date,
                                          state_path=str(a.db) + ".mock_broker_sell.json"))
        s_mock = trig.run_sell_order(a)
    assert (s_mock["orders"], s_mock["fills"]) == (1, 0), s_mock
    with monkeypatch.context() as m:
        m.setattr(trig, "build_executor_broker", lambda args: _RealRejectSellStub())
        a.executor = "real"
        s_real = trig.run_sell_order(a)
    assert (s_real["orders"], s_real["fills"]) == (1, 0), s_real
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_fill WHERE side='sell'")[0]["n"] == 0

    # 生产默认 settle(不带 --executor ⇒ mock/sim)
    a.executor = "mock"
    a.prices_json = None
    s1 = trig.run_settle(a)
    assert s1["sell_settled"] == 1, s1
    sells = _q(a.db, "SELECT executor, status FROM sim_trade_fill WHERE side='sell'")
    assert [(r["executor"], r["status"]) for r in sells] == [("real", "confirmed")], sells

    s2 = trig.run_settle(a)
    assert s2["sell_settled"] == 0, s2
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_fill WHERE side='sell'")[0]["n"] == 1
    # 再补一张更晚的 legacy 无成交卖单(无 trigger 行, 归属回退 active executor): 第三次 settle
    # 的候选会选中它; 若不按「该 signal 已有 active executor confirmed 卖出」收敛, 就会再兜底确认。
    sig = _q(a.db, "SELECT signal_id FROM v_sim_signal_effective")[0]["signal_id"]
    con = sqlite3.connect(a.db)
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, intended_at,"
        " triggered_at, trigger_source, initial_status, created_at)"
        " VALUES ('legacy_sell','" + sig + "','sell','close','510300','14:55',"
        " '2099-01-01T00:00:00+08:00','legacy','submitted','2099-01-01T00:00:00+08:00')")
    con.commit()
    con.close()
    s3 = trig.run_settle(a)
    assert s3["sell_settled"] == 0, s3
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_fill WHERE side='sell'")[0]["n"] == 1
    # 兜底确认必须落在 real 那张卖单上(按 trigger.executor 归属选单), 不能是 mock 单。
    attrib = _q(a.db, "SELECT t.executor FROM sim_trade_fill f JOIN sim_trade_trigger t"
                      " ON t.order_id=f.order_id AND t.action='sell'"
                      " WHERE f.side='sell' AND f.status='confirmed'")[0]
    assert attrib["executor"] == "real", dict(attrib)

    pos = _q(a.db, "SELECT buy_executor, sell_executor, sell_fill_id, closed"
                   " FROM v_sim_trade_position")
    assert len(pos) == 1, [dict(r) for r in pos]
    assert pos[0]["buy_executor"] == pos[0]["sell_executor"] == "real", dict(pos[0])
    assert pos[0]["sell_fill_id"] and pos[0]["closed"] == 1, dict(pos[0])


def test_buy_confirm_legacy_null_executor_lands_on_active(tmp_path):
    """R4 同类面: legacy provisional(executor=NULL)复核兜底也取 active executor。

    历史行 executor 为 NULL(legacy)。此时手工 settle 若误带 --executor real, 旧代码会把这次
    confirmed 打成 real; 而 active executor=sim(无 real 成交) ⇒ 视图/导出找不到它, 买入永远
    不闭合。兜底必须与 active 一致, 只有 active 也缺失时才退回 CLI 值。
    """
    a = _env(tmp_path)
    trig.run_signal(a)
    sig = _q(a.db, "SELECT signal_id FROM v_sim_signal_effective")[0]["signal_id"]
    now = db.now_iso()
    con = sqlite3.connect(a.db)
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, intended_at,"
        " triggered_at, trigger_source, initial_status, created_at)"
        " VALUES ('legacy_ord','"+sig+"','buy','open','510300','09:30',?, 'legacy','submitted',?)",
        (now, now))
    con.execute(
        "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, price_kind, price_raw,"
        " shares_real, executor, source, status, created_at)"
        " VALUES ('legacy_fill','legacy_ord','buy','20260106','open',4.02,2400.0,NULL,"
        " 'realtime','provisional',?)", (now,))
    con.commit()
    con.close()

    a.date = "20260106"
    a.executor = "real"  # 误带 --executor; active executor 仍是 sim
    s = trig.run_settle(a)
    assert s["buy_confirmed"] == 1, s
    fill = _q(a.db, "SELECT executor, status FROM sim_trade_fill"
                    " WHERE side='buy' AND status='confirmed'")[0]
    assert (fill["executor"], fill["status"]) == ("sim", "confirmed")
    pos = _q(a.db, "SELECT buy_executor, buy_fill_id FROM v_sim_trade_position")
    assert len(pos) == 1 and pos[0]["buy_executor"] == "sim" and pos[0]["buy_fill_id"], \
        [dict(r) for r in pos]


def test_executor_real_unconfigured_fail_closed(tmp_path, monkeypatch):
    for key in ("EXECUTOR_BROKER_URL", "EXECUTOR_BROKER_TOKEN", "EXECUTOR_BROKER_ACCOUNT"):
        monkeypatch.delenv(key, raising=False)
    a = _env(tmp_path, executor="real")
    trig.run_signal(a)
    a.date = "20260106"
    with pytest.raises(SystemExit) as exc:
        trig.run_buy_fill(a)
    assert exc.value.code == 2


def test_ledger_file_lock_blocks_second_writer(tmp_path):
    a = _env(tmp_path)
    ok, handle = sim_file_lock.try_acquire(a.db)
    assert ok
    try:
        rc = trig.main(["--stage", "signal", "--date", "20260105", "--db", a.db,
                        "--data-dir", a.data_dir, "--plan-json", a.plan_json,
                        "--s06-json", a.s06_json, "--trade-dates", a.trade_dates,
                        "--log-dir", a.log_dir, "--force"])
    finally:
        sim_file_lock.release(handle)
    assert rc == 3


def test_price_unavailable_triggers_alert_and_keeps_order(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date = "20260106"
    (Path(a.data_dir) / "prices_none.json").write_text(json.dumps({"999999": 1.0}),
                                                       encoding="utf-8")
    a.prices_json = str(Path(a.data_dir) / "prices_none.json")
    stats = trig.run_buy_fill(a)
    assert stats["fill_failed"] == 1
    assert stats["alerts"] and stats["alerts"][0]["kind"] == "price_unavailable"
    assert stats["alerts"][0]["dedup_key"] == "exec_price_unavailable_20260106_510300"
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_order WHERE side='buy'")[0]["n"] == 1