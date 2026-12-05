# -*- coding: utf-8 -*-
"""sim_trade_trigger 触发器日志: 四阶段写入点/状态/幂等/JSONL 镜像/双向关联。

对应设计 docs/auto-trade/sim-trade-trigger-log-design-20261130.md §6(22 个状态写入点)
与 §11.3 证据用例 C2/C3/C4。历史成交(trigger_id=NULL)在 export 测试里验 legacy。
"""
import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import sim_trade_db as db  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402
import check_sim_trade_trigger_consistency as gate  # noqa: E402

DATES = ["20260105", "20260106", "20260107", "20260108", "20260109",
         "20260112", "20260113", "20260114", "20260115", "20260116",
         "20260119", "20260120", "20260121", "20260122", "20260123"]


def _env(tmp_path: Path, plan=None, bars=None) -> Namespace:
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    plan = plan if plan is not None else [
        {"etf_code": "510300", "etf_name": "沪深300ETF", "prev_close": 4.00,
         "amount": 10000, "signal": "buy", "track_score": 90.0,
         "signal_date": "20260105", "buy_date": "20260106", "rating": "high"}]
    (data / "nextday_plan.json").write_text(json.dumps({
        "date": "20260105", "plan": plan}, ensure_ascii=False), encoding="utf-8")
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    (data / "prices_buy.json").write_text(json.dumps({"510300": 4.02}), encoding="utf-8")
    (data / "prices_sell.json").write_text(json.dumps({"510300": 4.30}), encoding="utf-8")
    (data / "prices_none.json").write_text(json.dumps({"999999": 1.0}), encoding="utf-8")
    etf_db = tmp_path / "etf.db"
    con = sqlite3.connect(etf_db)
    con.execute("CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT, open REAL,"
                " close REAL, accum_nav REAL, PRIMARY KEY(etf_code, date))")
    bars = bars if bars is not None else [
        ("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
        ("510300", "沪深300ETF", "20260106", 4.02, 4.05, 4.05),
        ("510300", "沪深300ETF", "20260119", 4.28, 4.30, 4.30),
    ]
    con.executemany("INSERT INTO etf_daily VALUES (?,?,?,?,?,?)", bars)
    con.commit()
    con.close()
    return Namespace(
        date="20260105", db=str(tmp_path / "sim.db"), data_dir=str(data),
        plan_json=str(data / "nextday_plan.json"), s06_json=str(data / "kelly_mode_s06_state.json"),
        etf_db=str(etf_db), trade_dates=str(data / "trade_dates.txt"),
        log_dir=str(tmp_path / "logs"), prices_json=None, truncate_to=None,
        dry_run=False, force=True, stage="signal",
        # 2026-12-05 仿真保真度: 默认模式改 quote_at_action, 本文件是旧口径(开盘价链路)
        # 的状态写入点/幂等/镜像测试, 显式回 open_0930 保持 2026-11-30 原语义;
        # 新口径(quote/limit)的引擎/账本/复核测试见 test_sim_exec_fidelity_20261205.py
        exec_mode="open_0930",
    )


def _rows(db_path):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(
            "SELECT * FROM sim_trade_trigger ORDER BY created_at, rowid").fetchall()
    finally:
        con.close()


def _jsonl_ids(log_dir, date):
    fp = Path(log_dir) / f"sim_trade_trigger_{date}.jsonl"
    if not fp.exists():
        return []
    return [json.loads(line)["trigger_id"] for line in fp.read_text(encoding="utf-8").splitlines()]


def _by(rows, **kw):
    return [r for r in rows if all(r[k] == v for k, v in kw.items())]


def test_main_flow_states_and_bidirectional(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    trig.run_buy_fill(a)
    a.date, a.prices_json = "20260119", str(Path(a.data_dir) / "prices_sell.json")
    trig.run_sell_order(a)
    a.prices_json = None
    stats = trig.run_settle(a)
    assert stats["triggers"] == 2, stats

    rows = _rows(a.db)
    got = [(r["stage"], r["action"], r["status"], r["reason"]) for r in rows]
    assert got == [
        ("signal", "freeze_signal", "submitted", "signal_frozen"),
        ("buy_fill", "buy", "filled", "buy_fill_ok"),
        ("sell_order", "sell", "filled", "sell_intraday_ok"),
        ("settle", "buy_confirm", "filled", "buy_confirmed"),
        ("settle", "sell_settle", "filled", "sell_settled_close"),
    ]
    # supersedes 链: 复核/结算指向上一状态
    buy_confirm = _by(rows, action="buy_confirm")[0]
    assert buy_confirm["supersedes_trigger_id"] == _by(rows, action="buy")[0]["trigger_id"]
    sell_settle = _by(rows, action="sell_settle")[0]
    assert sell_settle["supersedes_trigger_id"] == _by(rows, action="sell")[0]["trigger_id"]
    # 三条时间字段 + latency/delay 都在
    for r in rows:
        assert r["intended_at"] and r["triggered_at"] and r["finished_at"]
        assert r["latency_ms"] is not None and r["delay_ms"] is not None
    # 双向一致
    con = sqlite3.connect(a.db)
    con.row_factory = sqlite3.Row
    try:
        for f in con.execute("SELECT * FROM sim_trade_fill").fetchall():
            t = con.execute("SELECT * FROM sim_trade_trigger WHERE trigger_id=?",
                            (f["trigger_id"],)).fetchone()
            assert t and t["fill_id"] == f["fill_id"]
    finally:
        con.close()
    # JSONL 镜像: 每业务日行数 == DB 行数, id 集合一致
    for date in ("20260105", "20260106", "20260119"):
        assert sorted(_jsonl_ids(a.log_dir, date)) == sorted(
            r["trigger_id"] for r in rows if r["business_date"] == date)
    # 全四阶段跑完: 一致性闸门必须 PASS(append-only 坏行不可改, 发布闸门不能永久堵死)
    out = gate.run(a.db, a.log_dir)
    assert out["pass"] is True, out["failures"]


def test_rerun_is_idempotent_db_and_jsonl(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    trig.run_buy_fill(a)
    trig.run_buy_fill(a)
    a.date, a.prices_json = "20260119", str(Path(a.data_dir) / "prices_sell.json")
    trig.run_sell_order(a)
    trig.run_sell_order(a)
    a.prices_json = None
    trig.run_settle(a)
    trig.run_settle(a)
    rows = _rows(a.db)
    assert len(rows) == 5
    assert len(set(r["trigger_id"] for r in rows)) == 5
    total_jsonl = sum(len(_jsonl_ids(a.log_dir, d)) for d in ("20260105", "20260106", "20260119"))
    assert total_jsonl == 5


def test_buy_no_price_error_with_detail(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_none.json")
    stats = trig.run_buy_fill(a)
    assert stats["fill_failed"] == 1
    row = _by(_rows(a.db), action="buy")[0]
    assert (row["status"], row["reason"]) == ("error", "no_price")
    assert row["order_id"] and row["fill_id"] is None
    assert row["price_kind"] is None and row["error_detail"]


def test_buy_fetch_error_detail_propagates(tmp_path, monkeypatch):
    """批量取价抛异常(云上 akshare 缺失真实形态) → error/fetch_error + 原始异常文本。"""
    a = _env(tmp_path)
    trig.run_signal(a)

    def boom(codes, expect_date):
        raise RuntimeError("akshare 不可用: ModuleNotFoundError: No module named 'akshare'")

    monkeypatch.setattr(trig, "fetch_buy_open_prices", boom)
    a.date, a.prices_json = "20260106", None
    stats = trig.run_buy_fill(a)
    assert stats["fill_failed"] == 1
    row = _by(_rows(a.db), action="buy")[0]
    assert (row["status"], row["reason"]) == ("error", "fetch_error")
    assert "akshare" in (row["error_detail"] or "")


def test_duplicate_legacy_fill_keeps_link_unilateral_free(tmp_path):
    """上线前已有成交(trigger_id=NULL)当日重跑: 跳过行不得带 fill_id(否则单边链违反双向机检)。"""
    a = _env(tmp_path)
    trig.run_signal(a)
    con = sqlite3.connect(a.db)
    con.row_factory = sqlite3.Row
    sid = con.execute("SELECT signal_id FROM sim_trade_signal").fetchone()[0]
    con.close()
    order_id = db.stable_id(sid, "buy", "0930", 10000.0, "market", 4.0)
    px = 4.02
    real = trig.real_buy(10000.0, px, "510300", trig.FEE_PRESETS[trig.REAL_FEE_PRESET])
    fill_id = db.stable_id(order_id, "20260106", "realtime", round(px, 6), round(real["shares"], 6))
    con = db.init_db(a.db)
    now = db.now_iso()
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": order_id, "signal_id": sid, "strategy": "A", "side": "buy",
        "action": "open", "etf_code": "510300", "etf_name": "沪深300ETF",
        "qty_plan": 2400.0, "qty_unit": "share", "amount": 10000.0,
        "price_type": "market", "limit_price": None, "intended_at": "09:30",
        "triggered_at": now, "trigger_source": "legacy", "initial_status": "submitted",
        "created_at": now})
    db.insert_or_ignore(con, "sim_trade_fill", {
        "fill_id": fill_id, "order_id": order_id, "side": "buy", "fill_date": "20260106",
        "fill_time": "09:30", "price_kind": "open", "price_raw": px,
        "shares_real": real["shares"], "source": "legacy", "status": "provisional",
        "created_at": now})
    con.commit()
    con.close()
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    stats = trig.run_buy_fill(a)
    assert stats["fills"] == 0
    row = _by(_rows(a.db), action="buy")[0]
    assert (row["status"], row["reason"]) == ("skipped", "duplicate_fill")
    assert row["fill_id"] is None and row["order_id"] == order_id


def test_sell_order_skips_without_buy_fill(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260119", str(Path(a.data_dir) / "prices_sell.json")
    stats = trig.run_sell_order(a)
    assert stats["skipped"] == 1
    row = _by(_rows(a.db), action="sell")[0]
    assert (row["status"], row["reason"]) == ("skipped", "no_valid_buy_fill")
    assert row["order_id"] is None and row["fill_id"] is None


def test_sell_order_no_1455_price(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    trig.run_buy_fill(a)
    a.date, a.prices_json = "20260119", str(Path(a.data_dir) / "prices_none.json")
    stats = trig.run_sell_order(a)
    assert stats["no_price"] == 1
    row = _by(_rows(a.db), stage="sell_order", action="sell")[0]
    assert (row["status"], row["reason"]) == ("error", "no_1455_price")
    assert row["order_id"] and row["qty"] > 0


def test_settle_backfills_missing_buy(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    # 跳过 buy_fill 直接结算 → 漏跑补写
    a.date = "20260106"
    stats = trig.run_settle(a)
    assert stats["buy_backfilled"] == 1
    row = _by(_rows(a.db), action="buy_backfill")[0]
    assert (row["status"], row["reason"]) == ("filled", "buy_backfilled")
    assert row["price_kind"] == "open" and row["fill_id"]


def test_settle_backfill_error_when_open_missing(tmp_path):
    a = _env(tmp_path, bars=[("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00)])
    trig.run_signal(a)
    a.date = "20260106"
    stats = trig.run_settle(a)
    assert stats["buy_backfill_failed"] == 1
    row = _by(_rows(a.db), action="buy_backfill")[0]
    assert (row["status"], row["reason"]) == ("error", "no_etf_daily_open")
    assert row["error_detail"]


def test_settle_confirm_error_when_open_missing(tmp_path):
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    trig.run_buy_fill(a)
    # 换一个没有 20260106 open 的 etf 库再结算 → 复核失败
    bars = [("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
            ("510300", "沪深300ETF", "20260119", 4.28, 4.30, 4.30)]
    con = sqlite3.connect(a.etf_db)
    con.execute("DELETE FROM etf_daily WHERE date='20260106'")
    con.commit()
    con.close()
    a.prices_json = None
    stats = trig.run_settle(a)
    assert stats["no_bar"] == 1
    row = _by(_rows(a.db), action="buy_confirm")[0]
    assert (row["status"], row["reason"]) == ("error", "no_etf_daily_open")
    # P1 修复: 非产出行不得带 fill_id(provisional 的 trigger_id 属于 buy_fill 那行)
    assert row["fill_id"] is None
    assert "provisional" in (row["note"] or "")
    # 端到端: 全链路跑完一致性闸门必须 PASS
    out = gate.run(a.db, a.log_dir)
    assert out["pass"] is True, out["failures"]


def test_already_confirmed_skip_has_no_fill_link_and_gate_passes(tmp_path):
    """B3 已确认成交重跑跳过: 非产出行 fill_id 必须为空, 否则双向闸门永久 FAIL。"""
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    trig.run_buy_fill(a)
    a.prices_json = None
    trig.run_settle(a)  # provisional → confirmed
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    stats = trig.run_buy_fill(a)
    assert stats["confirmed_existing"] == 1
    row = _by(_rows(a.db), action="buy", status="skipped", reason="already_confirmed")[0]
    assert row["fill_id"] is None
    assert "confirmed" in (row["note"] or "")
    out = gate.run(a.db, a.log_dir)
    assert out["pass"] is True, out["failures"]


def test_duplicate_gen_signal_rerun_observable_and_gate_passes(tmp_path):
    """signal 重跑幂等: 正常重跑静默; 历史信号无触发器时首次重跑落 skipped/duplicate_gen。"""
    a = _env(tmp_path)
    trig.run_signal(a)
    # 正常重跑: 同 ID 静默, 行数不变
    before = len(_rows(a.db))
    trig.run_signal(a)
    assert len(_rows(a.db)) == before
    # 构造「历史信号存在但无触发器」: 新库直接落信号行, 不写触发器
    b = _env(tmp_path / "legacy", plan=None)
    sid = db.stable_id("A", "20260105", "20260106", "510300",
                       db.stable_id("plan", "20260105", "20260106", "510300", "buy",
                                    90.0, 4.00, 10000))
    con = db.init_db(b.db)
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_signal (signal_id, signal_date, exec_date, sell_due_date, index_id,"
        " etf_code, etf_name, source, frozen_at, trigger_source, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (sid, "20260105", "20260106", "20260119", "idx", "510300", "沪深300ETF", "log",
         now, "nextday_plan.json", now))
    con.commit()
    con.close()
    trig.run_signal(b)
    row = _by(_rows(b.db), action="freeze_signal", status="skipped", reason="duplicate_gen")[0]
    assert row["signal_id"] == sid and row["fill_id"] is None
    # 再跑一次不新增
    n = len(_rows(b.db))
    trig.run_signal(b)
    assert len(_rows(b.db)) == n
    out = gate.run(b.db, b.log_dir)
    assert out["pass"] is True, out["failures"]


def test_settle_sell_missing_close(tmp_path):
    a = _env(tmp_path, bars=[
        ("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
        ("510300", "沪深300ETF", "20260106", 4.02, 4.05, 4.05)])
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    trig.run_buy_fill(a)
    a.date, a.prices_json = "20260119", str(Path(a.data_dir) / "prices_sell.json")
    trig.run_sell_order(a)
    a.prices_json = None
    stats = trig.run_settle(a)
    assert stats["no_bar"] == 1
    row = _by(_rows(a.db), action="sell_settle")[0]
    assert (row["status"], row["reason"]) == ("error", "no_etf_daily_close")


def test_settle_sell_skips_without_buy_fill(tmp_path):
    """历史/异常数据: 有卖出指令但没有有效买入成交 → 只记 skipped, 不伪造卖出。

    同时让补写阶段拿不到执行日开盘价(只留卖出日收盘), 否则 settle 会先把买入补写成功。
    """
    a = _env(tmp_path, bars=[("510300", "沪深300ETF", "20260119", 4.28, 4.30, 4.30)])
    con = db.init_db(a.db)
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_signal (signal_id, signal_date, exec_date, sell_due_date, index_id,"
        " etf_code, source, frozen_at, trigger_source, created_at)"
        " VALUES ('s_no_buy','20260105','20260106','20260119','IDX','510300','log',?,'test',?)",
        (now, now))
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, intended_at,"
        " triggered_at, trigger_source, created_at)"
        " VALUES ('o_sell_only','s_no_buy','sell','close','510300','14:55',?,'test',?)", (now, now))
    con.commit()
    con.close()
    a.date = "20260119"
    stats = trig.run_settle(a)
    assert stats["skipped"] >= 1
    row = _by(_rows(a.db), action="sell_settle")[0]
    assert (row["status"], row["reason"]) == ("skipped", "no_valid_buy_fill")


def test_signal_rejected_and_truncated(tmp_path):
    plan = [
        {"etf_code": "", "signal": "buy", "signal_date": "20260105", "buy_date": "20260106"},
        {"etf_code": "510300", "etf_name": "沪深300ETF", "prev_close": 4.0, "amount": 10000,
         "signal": "buy", "track_score": 90.0, "signal_date": "20260105",
         "buy_date": "20260106", "rating": "high"},
    ]
    a = _env(tmp_path, plan=plan)
    a.truncate_to = "20260105"
    trig.run_signal(a)
    rows = _rows(a.db)
    assert [r["reason"] for r in rows] == ["plan_item_invalid", "truncated"]
    assert [r["status"] for r in rows] == ["rejected", "skipped"]


def test_dry_run_writes_nothing(tmp_path):
    a = _env(tmp_path)
    # 2026-12-06 dry-run 零写收口后: _open_db 不再自动建 schema(不建库/不建 0 字节空文件),
    # dry-run 前置条件 = 库已被写模式初始化(必要消费方适配, 同 check_exec_ready :248 先例)。
    db.init_db(a.db).close()
    a.dry_run = True
    trig.run_signal(a)
    assert _rows(a.db) == []
    assert not (Path(a.log_dir) / "sim_trade_trigger_20260105.jsonl").exists()