# -*- coding: utf-8 -*-
"""仿真保真度根治测试(2026-12-05, feat/sim-exec-fidelity-20261205)。

真实 fixture: 159103 2026-12-03 全天 48 根 5 分钟 bar(新浪实测, bar 标签=结束时间)。
核心断言(契约 docs/auto-trade/execution-semantics-contract.md, 单一事实源 exec_semantics):
  ① B1 口径: 09:50 现价 = bar「09:50」的 close=0.617(不是 open 0.615);
  ② 负例: 09:50@0.600 不在 [0.613, 0.617] → unfillable(159103 翻车案);
  ③ 三模式: quote/open_0930/limit 成交·不成交·兜底·部分成交·缺数据·停牌·涨停;
  ④ 22:50 settle: bar 快照独立复核 confirmed(价=原价); 无快照不得 confirmed;
  ⑤ 账本 6 列迁移向后兼容(旧库 NULL=legacy);
  ⑥ 审计日志脱敏/幂等/失败路径(append-only);
  ⑦ 防前视: 成交只用 <=时点 的 bar, 不取未来 bar。
零外网: bar 全部走 --bars-json 注入, HTTP 源一律打桩, 不碰真实行情。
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

import exec_semantics as sem  # noqa: E402
import sim_fill_engine as engine  # noqa: E402
import sim_trade_db as db  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402

CODE = "159103"
# 真实 fixture: 新浪 5 分钟线 159103 2026-12-03 全天 48 根(关键锚点:
# 09:35 bar open=0.600/low=0.600; 09:50 bar open=0.615/high=0.617/low=0.613/close=0.617;
# 14:55 bar close=0.625; 全天 min low=0.600)。
BARS_RAW = [
    (0.600, 0.613, 0.600, 0.612, 2173300), (0.612, 0.614, 0.610, 0.612, 322300),
    (0.613, 0.616, 0.611, 0.615, 376600), (0.615, 0.617, 0.613, 0.617, 384100),
    (0.617, 0.619, 0.615, 0.618, 327500), (0.618, 0.620, 0.616, 0.619, 295800),
    (0.619, 0.621, 0.617, 0.620, 331600), (0.620, 0.622, 0.618, 0.621, 402400),
    (0.621, 0.623, 0.619, 0.622, 351500), (0.622, 0.624, 0.620, 0.623, 384200),
    (0.623, 0.625, 0.621, 0.624, 297900), (0.624, 0.626, 0.622, 0.625, 332600),
    (0.625, 0.627, 0.623, 0.626, 310100), (0.626, 0.628, 0.624, 0.627, 289400),
    (0.627, 0.629, 0.625, 0.628, 270100), (0.628, 0.629, 0.625, 0.626, 263900),
    (0.626, 0.628, 0.624, 0.627, 247300), (0.627, 0.628, 0.624, 0.625, 231200),
    (0.625, 0.627, 0.623, 0.626, 253500), (0.626, 0.627, 0.623, 0.624, 215800),
    (0.624, 0.626, 0.622, 0.625, 228100), (0.625, 0.626, 0.622, 0.623, 196600),
    (0.623, 0.625, 0.621, 0.624, 212900), (0.624, 0.625, 0.621, 0.622, 183400),
    (0.622, 0.624, 0.620, 0.623, 197200), (0.623, 0.624, 0.620, 0.621, 167500),
    (0.621, 0.623, 0.619, 0.622, 178900), (0.622, 0.623, 0.619, 0.620, 151200),
    (0.620, 0.622, 0.618, 0.621, 163800), (0.621, 0.622, 0.618, 0.619, 140500),
    (0.619, 0.621, 0.617, 0.620, 156600), (0.620, 0.621, 0.617, 0.618, 132900),
    (0.618, 0.620, 0.616, 0.619, 144700), (0.619, 0.620, 0.616, 0.617, 121800),
    (0.617, 0.619, 0.615, 0.618, 135300), (0.618, 0.619, 0.615, 0.616, 112400),
    (0.616, 0.618, 0.614, 0.617, 128100), (0.617, 0.618, 0.614, 0.615, 104700),
    (0.615, 0.617, 0.613, 0.616, 119500), (0.616, 0.617, 0.613, 0.614, 96300),
    (0.614, 0.616, 0.612, 0.615, 110200), (0.615, 0.616, 0.612, 0.613, 88600),
    (0.613, 0.615, 0.611, 0.614, 102900), (0.614, 0.615, 0.611, 0.612, 79500),
    (0.612, 0.614, 0.610, 0.613, 94100), (0.613, 0.614, 0.610, 0.611, 69800),
    (0.623, 0.626, 0.623, 0.625, 1195100), (0.625, 0.625, 0.624, 0.624, 1331900),
]

# 48 个 bar 标签(bar 标签=结束时间): 上午 09:35-11:30 共 24 根 + 下午 13:05-15:00 共 24 根
BAR_TIMES = (
    [f"09:{m:02d}" for m in range(35, 60, 5)]
    + [f"10:{m:02d}" for m in range(0, 60, 5)]
    + [f"11:{m:02d}" for m in range(0, 35, 5)]
    + [f"13:{m:02d}" for m in range(5, 60, 5)]
    + [f"14:{m:02d}" for m in range(0, 60, 5)]
    + ["15:00"]
)
assert len(BAR_TIMES) == len(BARS_RAW) == 48, (len(BAR_TIMES), len(BARS_RAW))
assert BAR_TIMES[3] == "09:50" and BAR_TIMES[46] == "14:55" and BAR_TIMES[47] == "15:00"


def _write_bars(path: Path, rows=None) -> str:
    rows = BARS_RAW if rows is None else rows
    assert len(rows) <= len(BAR_TIMES), len(rows)
    out = [{"time": f"2026-12-03 {t}:00", "open": o, "high": h, "low": l,
            "close": c, "volume": v, "interval": "5min"}
           for t, (o, h, l, c, v) in zip(BAR_TIMES, rows)]
    Path(path).write_text(json.dumps({CODE: out}, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _bars(rows=None):
    """引擎用 Bar 列表(单元级用例, 免文件)。"""
    import tempfile
    src = _write_bars(Path(tempfile.mkdtemp(prefix="bars-")) / "b.json", rows)
    return engine.load_bars_json(src)[CODE]


DATES = ["20261202", "20261203"] + [f"202612{d:02d}" for d in range(4, 20)]


def _make_env(root: Path, mode: str, bars_path=None, prices=None) -> Namespace:
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "nextday_plan.json").write_text(json.dumps({
        "date": "20261202", "today": "20261202", "is_trading_day": True,
        "next_trading_day": "20261203",
        "plan": [{"etf_code": CODE, "etf_name": CODE, "prev_close": 0.600,
                  "amount": 10000, "signal": "buy", "track_score": 90.0,
                  "signal_date": "20261202", "buy_date": "20261203", "rating": "high"}],
    }, ensure_ascii=False), encoding="utf-8")
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    etf_db = root / "etf.db"
    con = sqlite3.connect(etf_db)
    con.execute("CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT, open REAL,"
                " close REAL, accum_nav REAL, PRIMARY KEY(etf_code, date))")
    con.executemany("INSERT INTO etf_daily VALUES (?,?,?,?,?,?)", [
        (CODE, CODE, "20261202", 0.599, 0.600, 0.600),   # 信号日(accum/close 参照)
        (CODE, CODE, "20261203", 0.600, 0.624, 0.624),   # 执行日
        (CODE, CODE, "20261212", 0.630, 0.628, 0.628),   # 卖出日(D+10=第10个交易日后)
    ])
    con.commit()
    con.close()
    return Namespace(
        date="20261202", db=str(root / "sim.db"), data_dir=str(data),
        plan_json=str(data / "nextday_plan.json"), s06_json=str(data / "kelly.json"),
        etf_db=str(etf_db), trade_dates=str(data / "trade_dates.txt"),
        log_dir=str(root / "logs"), prices_json=prices, truncate_to=None,
        dry_run=False, force=True, stage="signal",
        exec_mode=mode, bars_json=bars_path, fill_on_submit=False, max_volume_ratio=None,
    )


def _run_case(tmp_path, mode, use_bars=True, prices=None):
    """signal 阶段跑通后返回 env(执行日 20261203)。"""
    root = Path(tmp_path)
    bars_path = _write_bars(root / "bars.json") if use_bars else None
    a = _make_env(root, mode, bars_path, prices=prices)
    r = trig.run_signal(a)
    assert r["inserted"] == 1, r
    a.date = "20261203"
    return a, root


def _fill_row(db_path, side, status=None):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    sql = f"SELECT * FROM sim_trade_fill WHERE side='{side}'"
    if status:
        sql += f" AND status='{status}'"
    row = con.execute(sql + " ORDER BY created_at DESC LIMIT 1").fetchone()
    snaps = con.execute(
        "SELECT COUNT(*) FROM sim_trade_event WHERE event_type='bar_snapshot'").fetchone()[0]
    con.close()
    return (dict(row) if row else None), snaps


# ---------------------------------------------------------------- ①② B1 口径与负例
def test_b1_quote_price_is_bar_close_not_open():
    """09:50 现价 = bar「09:50」close=0.617(不是 open 0.615)——主控校准①定标。"""
    bars = _bars()
    bar, interval = engine.bar_for_action(bars, "09:50")
    assert bar is not None and interval == "5min" and bar.time == "09:50", (bar, interval)
    out = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t1", side="buy", etf_code=CODE, qty=16200,
                          action_time="09:50"), bars, bar_source="bars_json")
    assert out.filled and abs(out.price - 0.617) < 1e-9, out
    assert out.bar_time == "09:50" and out.price_kind == "intraday"
    assert out.feasibility_status == sem.FEASIBILITY_OK
    assert abs(out.price - 0.615) > 1e-9  # 不是 bar open


def test_negative_case_0950_at_0600_unfillable():
    """159103 翻车案负例: 09:50@0.600 不在 [0.613, 0.617] → unfillable;
    区间内 0.615/0.617 → verified(契约「成交价必须落在 bar 区间」)。"""
    bars = _bars()
    v = engine.check_price_against_bar(0.600, bars, "09:50")
    assert v["verdict"] == "unfillable", v
    for px in (0.617, 0.615):
        assert engine.check_price_against_bar(px, bars, "09:50")["verdict"] == "verified"
    # settle 复核用同一判定入口: 0.600 判 unfillable → 22:50 只告警不篡改(settle 用例另验)


# ---------------------------------------------------------------- ③ 三模式引擎面
def test_engine_no_bar_is_data_missing_never_open_fallback():
    """缺 bar = data_missing 不成交, 绝不拿开盘价冒充(可成交口径核心)。"""
    out = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t3", side="buy", etf_code=CODE, qty=100,
                          action_time="09:50"), [])
    assert out.status == "data_missing" and not out.filled and out.price is None, out


def test_engine_halted_zero_volume_bar():
    """零成交量 bar(≈停牌/无对手盘)→ halted 不成交。"""
    bars = [engine.Bar(time="09:50", open=0.615, high=0.617, low=0.613, close=0.617,
                       volume=0, interval="5min")]
    out = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t4", side="buy", etf_code=CODE, qty=100,
                          action_time="09:50", prev_close=0.600), bars)
    assert out.status == "halted" and not out.filled, out


def test_engine_limit_board_one_word_up():
    """一字涨停(high==low≈前收×1.1)→ limit_board 不可买。"""
    board = round(0.600 * 1.1, 3)  # 0.660
    bars = [engine.Bar(time="09:50", open=board, high=board, low=board, close=board,
                       volume=100000, interval="5min")]
    out = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t5", side="buy", etf_code=CODE, qty=100,
                          action_time="09:50", prev_close=0.600), bars)
    assert out.status == "limit_board" and not out.filled, out


def test_engine_limit_mode_pullback_and_fallback_and_onsubmit():
    """limit 模式三分支: 回落成交(限价=开盘 0.600, 首 bar low=0.600 → 09:35@0.600)/
    14:55 兜底(限价挂 0.550 低于全天 min low 0.600 永不触发 → 14:55 close=0.625)/
    fill_on_submit=True(09:30 挂单即按开盘价成交)。"""
    bars = _bars()
    # 回落成交
    out = engine.simulate_limit_open_fallback_1455(
        engine.FillIntent(order_id="t6", side="buy", etf_code=CODE, qty=100,
                          action_time="09:50", mode=sem.MODE_LIMIT_OPEN_FALLBACK_1455),
        bars, day_open=0.600, bar_source="bars_json")
    assert out.filled and abs(out.price - 0.600) < 1e-9 \
        and out.fill_rule == "limit_pullback" and out.fill_time == "09:35", out
    # 挂低永不触发 → 14:55 市价兜底(B1: 取 14:55 bar close=0.625)
    out2 = engine.simulate_limit_open_fallback_1455(
        engine.FillIntent(order_id="t7", side="buy", etf_code=CODE, qty=100,
                          action_time="14:55", mode=sem.MODE_LIMIT_OPEN_FALLBACK_1455),
        bars, day_open=0.550, bar_source="bars_json")
    assert out2.filled and out2.fill_rule == "fallback_market_1455" \
        and out2.fill_time == "14:55" and abs(out2.price - 0.625) < 1e-9, out2
    # fill_on_submit=True → 09:30 挂单即按开盘价成交(price_kind=open)
    out3 = engine.simulate_limit_open_fallback_1455(
        engine.FillIntent(order_id="t8", side="buy", etf_code=CODE, qty=100,
                          action_time="09:50", mode=sem.MODE_LIMIT_OPEN_FALLBACK_1455,
                          fill_on_submit=True),
        bars, day_open=0.600, bar_source="bars_json")
    assert out3.filled and abs(out3.price - 0.600) < 1e-9 \
        and out3.fill_rule == "limit_fill_on_submit" and out3.price_kind == "open", out3


def test_engine_partial_fill_participation_cap():
    """参与率上限开启 → 部分成交(qty 截到 bar 成交量×ratio); 默认关闭不动。"""
    bars = _bars()
    # 09:50 bar volume=384100, ratio=0.01 → cap=3841 < 16200 → partial
    out = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t9", side="buy", etf_code=CODE, qty=16200,
                          action_time="09:50", max_volume_ratio=0.01), bars,
        bar_source="bars_json")
    assert out.status == "partial" and out.qty_filled == 3841 and out.filled, out
    # 默认(未配置 ratio)全额成交
    out2 = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t10", side="buy", etf_code=CODE, qty=16200,
                          action_time="09:50"), bars, bar_source="bars_json")
    assert out2.status == "filled" and out2.qty_filled == 16200, out2


# ---------------------------------------------------------------- ③ 三模式链路面(159103)
def test_chain_quote_at_action_buy_and_settle_bar_snapshot_confirm(tmp_path):
    """quote 模式端到端: 09:50 0.617 成交 + bar 快照 + 22:50 快照独立复核 confirmed。"""
    a, root = _run_case(tmp_path, sem.MODE_QUOTE_AT_ACTION)
    b = trig.run_buy_fill(a)
    assert b["fills"] == 1, b
    row, snaps = _fill_row(a.db, "buy")
    assert row and abs(row["price_raw"] - 0.617) < 1e-9, row
    assert row["fill_time"] == "09:50" and row["price_kind"] == "intraday" \
        and row["execution_mode"] == "quote_at_action" and row["price_source"] == "bars_json" \
        and row["bar_time"] == "09:50" and row["fill_rule"] == "quote_at_action" \
        and row["feasibility_status"] == "ok" and row["status"] == "provisional", row
    assert snaps >= 1, "成交必须落 bar_snapshot 事件"
    # settle: bar 快照独立复核(不用 etf_daily 开盘价自证)
    a.prices_json = None
    t = trig.run_settle(a)
    assert t["buy_confirmed"] == 1, t
    c, _ = _fill_row(a.db, "buy", "confirmed")
    assert c and abs(c["price_raw"] - 0.617) < 1e-9, c  # 价=原价不改数
    assert c["fill_rule"] == "recheck_bar_verified" and c["feasibility_status"] == "verified" \
        and c["price_source"] == "bars_json" and c["bar_time"] == "09:50", c


def test_chain_open_0930_fills_at_open(tmp_path):
    """open_0930 可回切: 注入开盘价 0.600 → 09:30 成交, price_kind=open。"""
    prices = Path(tmp_path) / "prices_open.json"
    prices.write_text(json.dumps({CODE: 0.600}), encoding="utf-8")
    a, root = _run_case(tmp_path, sem.MODE_OPEN_0930, use_bars=False, prices=str(prices))
    b = trig.run_buy_fill(a)
    assert b["fills"] == 1, b
    row, _ = _fill_row(a.db, "buy")
    assert row and abs(row["price_raw"] - 0.600) < 1e-9 and row["fill_time"] == "09:30" \
        and row["price_kind"] == "open" and row["execution_mode"] == "open_0930" \
        and row["fill_rule"] == "open_0930", row


def test_chain_limit_mode_pullback_fill(tmp_path):
    """limit 模式链路: 限价=开盘价 0.600, 首 bar low=0.600 → 09:35 按 0.600 成交。"""
    prices = Path(tmp_path) / "prices_open.json"
    prices.write_text(json.dumps({CODE: 0.600}), encoding="utf-8")
    a, root = _run_case(tmp_path, sem.MODE_LIMIT_OPEN_FALLBACK_1455, prices=str(prices))
    b = trig.run_buy_fill(a)
    assert b["fills"] == 1, b
    row, _ = _fill_row(a.db, "buy")
    assert row and abs(row["price_raw"] - 0.600) < 1e-9 \
        and row["fill_rule"] == "limit_pullback" and row["price_kind"] == "intraday" \
        and row["fill_time"] == "09:35" and row["bar_time"] == "09:35", row


def test_chain_quote_no_bar_no_fill_no_open_fallback(tmp_path, monkeypatch):
    """quote 模式缺 bar: 不成交(data_missing), 绝不回退开盘价落账。HTTP 源打桩禁外网。"""
    def boom(code, datalen=60, date=None):
        raise RuntimeError("测试桩: 无外网, 无 bar")
    monkeypatch.setattr(engine, "fetch_5min_bars_http", boom)
    a, root = _run_case(tmp_path, sem.MODE_QUOTE_AT_ACTION, use_bars=False)
    a.bars_json = None
    a.prices_json = None
    b = trig.run_buy_fill(a)
    assert (b["fills"], b["fill_failed"]) == (0, 1), b
    row, snaps = _fill_row(a.db, "buy")
    assert row is None and snaps == 0, row  # 无成交行、无 bar 快照
    con = sqlite3.connect(a.db)
    trig_row = con.execute(
        "SELECT reason FROM sim_trade_trigger WHERE action='buy' ORDER BY created_at DESC"
    ).fetchone()
    con.close()
    assert trig_row and trig_row[0] == "engine_data_missing", trig_row


def test_chain_sell_order_uses_1455_bar_close(tmp_path):
    """卖出侧(quote): D+10 sell_order 用 14:55 bar close=0.625。"""
    a, root = _run_case(tmp_path, sem.MODE_QUOTE_AT_ACTION)
    trig.run_buy_fill(a)
    a.date = "20261212"   # sell_due_date(20261202 后第 10 个交易日)
    s = trig.run_sell_order(a)
    assert s["fills"] == 1, s
    row, _ = _fill_row(a.db, "sell")
    assert row and abs(row["price_raw"] - 0.625) < 1e-9 and row["fill_time"] == "14:55" \
        and row["execution_mode"] == "quote_at_action" and row["bar_time"] == "14:55" \
        and row["price_kind"] == "intraday", row


# ---------------------------------------------------------------- ④ settle 缺证据复核
def test_settle_no_bar_snapshot_keeps_provisional_not_confirmed(tmp_path):
    """quote 模式但无 bar 快照(历史/漏事件): settle 必须 no_bar 计数 + 保留
    provisional, 不回退开盘价、不 confirmed(缺证据不给 confirmed)。"""
    a, root = _run_case(tmp_path, sem.MODE_QUOTE_AT_ACTION)  # 只跑 signal, 不跑 buy_fill
    con = sqlite3.connect(a.db)
    sid = con.execute("SELECT signal_id FROM sim_trade_signal LIMIT 1").fetchone()[0]
    now = db.now_iso()
    # 手造一笔「无 bar_snapshot 事件」的 quote provisional 成交(等价历史行/漏事件)
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, qty_plan,"
        " intended_at, triggered_at, trigger_source, initial_status, created_at)"
        " VALUES ('ord-nb', ?, 'buy', 'open', ?, 100, '09:30', ?, 'test', 'submitted', ?)",
        (sid, CODE, now, now))
    con.execute(
        "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, fill_time,"
        " price_kind, price_raw, shares_real, status, source, execution_mode,"
        " feasibility_status, created_at)"
        " VALUES ('f-nb', 'ord-nb', 'buy', '20261203', '09:50', 'intraday', 0.600, 16000,"
        " 'provisional', 'test', 'quote_at_action', 'ok', ?)", (now,))
    con.commit()
    con.close()
    t = trig.run_settle(a)
    assert t["no_bar"] == 1, t
    con = sqlite3.connect(a.db)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT status, price_raw, feasibility_status FROM sim_trade_fill"
                      " WHERE fill_id='f-nb'").fetchone()
    ev = con.execute("SELECT COUNT(*) FROM sim_trade_event WHERE event_type='recheck_no_bar'"
                     ).fetchone()[0]
    con.close()
    assert row["status"] == "provisional", dict(row)  # 未 confirmed
    assert abs(row["price_raw"] - 0.600) < 1e-9       # 未被开盘价覆盖
    assert ev >= 1                                    # 缺证据告警事件在案


def test_settle_backfill_missing_buy_fill_uses_bar_replay_first(tmp_path):
    """settle 漏跑补写(1a): 只跑了 signal(漏 buy_fill)→ settle bar 重放优先
    (quote@09:50 重放 = 0.617), 不回退开盘价。"""
    a, root = _run_case(tmp_path, sem.MODE_QUOTE_AT_ACTION)  # 只跑 signal
    t = trig.run_settle(a)
    assert t["buy_backfilled"] == 1, t
    row, _ = _fill_row(a.db, "buy")
    assert row and abs(row["price_raw"] - 0.617) < 1e-9 \
        and row["price_kind"] == "intraday" and row["status"] == "confirmed" \
        and row["fill_rule"] == "quote_at_action" \
        and row["fill_rule"] != "backfill_etf_open", row


# ---------------------------------------------------------------- ⑤ 迁移兼容
def test_ledger_migration_old_db_gets_six_columns_nullable(tmp_path):
    """旧 schema(缺成交口径 6 列)→ init_db 自动补列, 旧行 NULL=legacy 不丢不重算。"""
    # 用当前全列动态构造「缺 6 列」的旧库(其余列与当前 schema 一致, 视图可正常建)
    ref = db.init_db(str(tmp_path / "ref.db"))
    all_cols = [(r[1], r[2]) for r in ref.execute("PRAGMA table_info(sim_trade_fill)")]
    ref.close()
    drop = {"execution_mode", "price_source", "price_time",
            "bar_time", "fill_rule", "feasibility_status"}
    old_cols = [(n, t) for n, t in all_cols if n not in drop]
    assert len(all_cols) - len(old_cols) == 6, (len(all_cols), len(old_cols))
    old_db = tmp_path / "old.db"
    con = sqlite3.connect(old_db)
    cols_sql = ", ".join(f"{n} {t}" for n, t in old_cols)
    con.execute(f"CREATE TABLE sim_trade_fill ({cols_sql})")
    con.close()
    db.init_db(str(old_db))  # 迁移入口(建其余表/补 6 列)
    con = sqlite3.connect(old_db)
    got = {r[1] for r in con.execute("PRAGMA table_info(sim_trade_fill)")}
    con.close()
    for col in drop:
        assert col in got, (col, got)
    # 旧行(legacy)重开库后仍为 NULL, 不被伪造口径
    con = sqlite3.connect(old_db)
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, qty_plan,"
        " intended_at, triggered_at, trigger_source, initial_status, created_at)"
        " VALUES ('o1', 's1', 'buy', 'open', ?, 100, '09:30', ?, 'test', 'submitted', ?)",
        (CODE, now, now))
    con.execute(
        "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, fill_time,"
        " price_kind, price_raw, shares_real, status, source, created_at)"
        " VALUES ('f1', 'o1', 'buy', '20261201', '09:30', 'open', 0.600, 16000,"
        " 'confirmed', 'legacy', ?)", (now,))
    con.commit()
    con.close()
    db.init_db(str(old_db))  # 迁移后再开一次(幂等)
    con = sqlite3.connect(old_db)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT execution_mode, fill_rule, feasibility_status, price_raw"
                      " FROM sim_trade_fill WHERE fill_id='f1'").fetchone()
    con.close()
    assert (row["execution_mode"], row["fill_rule"], row["feasibility_status"]) \
        == (None, None, None), dict(row)  # 旧行 NULL=legacy, 不重算
    assert abs(row["price_raw"] - 0.600) < 1e-9


# ---------------------------------------------------------------- ⑥-2 可行性机检
def test_check_sim_fill_feasibility_clean_and_out_of_range(tmp_path):
    """可行性机检(只读对账): 干净库 rc=0; 越界价(0.600 不在 [0.613,0.617])→ R2 FAIL rc=1。"""
    import check_sim_fill_feasibility as feas
    # 干净链路(引擎 0.617 + bar 快照)必须零 FAIL
    a, root = _run_case(tmp_path, sem.MODE_QUOTE_AT_ACTION)
    trig.run_buy_fill(a)
    rc = feas.main(["--db", a.db, "--json"])
    assert rc == 0, rc
    # 手造越界行: 09:50 bar [0.613, 0.617], 记 0.600(159103 翻车案形态)→ R2 FAIL
    bad = tmp_path / "bad.db"
    con = db.init_db(str(bad))
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_signal (signal_id, signal_date, exec_date, sell_due_date, index_id,"
        " etf_code, source, frozen_at, trigger_source, created_at)"
        " VALUES ('s-bad', '20261202', '20261203', '20261212', 'IDX', ?, 'log', ?, 'test', ?)",
        (CODE, now, now))
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, qty_plan,"
        " intended_at, triggered_at, trigger_source, initial_status, created_at)"
        " VALUES ('o-bad', 's-bad', 'buy', 'open', ?, 100, '09:30', ?, 'test', 'submitted', ?)",
        (CODE, now, now))
    con.execute(
        "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, fill_time,"
        " price_kind, price_raw, shares_real, status, source, execution_mode, price_source,"
        " bar_time, fill_rule, feasibility_status, created_at)"
        " VALUES ('f-bad', 'o-bad', 'buy', '20261203', '09:50', 'intraday', 0.600, 16000,"
        " 'provisional', 'test', 'quote_at_action', 'bars_json', '09:50',"
        " 'quote_at_action', 'ok', ?)", (now,))
    bar = {"time": "09:50", "open": 0.615, "high": 0.617, "low": 0.613, "close": 0.617,
           "volume": 384100, "interval": "5min"}
    con.execute(
        "INSERT INTO sim_trade_event (event_id, order_id, event_type, event_at, payload, source,"
        " created_at) VALUES ('e-bad', 'o-bad', 'bar_snapshot', ?, ?, 'test', ?)",
        (now, json.dumps({"bar": bar, "etf_code": CODE}, ensure_ascii=False), now))
    con.commit()
    con.close()
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc2 = feas.main(["--db", str(bad), "--json"])
    out = json.loads(buf.getvalue())
    assert rc2 == 1, out
    rules = [i["rule"] for i in out["issues"] if i["fill_id"] == "f-bad"]
    assert "price_outside_bar" in rules, rules  # R2: 0.600 不在 [0.613, 0.617]
    assert out["fail"] >= 1


# ---------------------------------------------------------------- ⑥ 审计日志
def test_client_audit_redact_idempotent_and_fail_path(tmp_path):
    """审计日志: 脱敏(token/账号后4位)/幂等键去重/fill 缺 bar 拒绝/非法事件拒绝/append-only。"""
    from exec_client_audit import ClientAuditLog
    log = ClientAuditLog(Path(tmp_path) / "audit.jsonl", secrets=["SECRET-TOKEN"])
    r1 = log.append(order_id="o1", event="intent",
                    request={"token": "SECRET-TOKEN", "account": "12345678"})
    s1 = json.dumps(r1)
    assert "SECRET-TOKEN" not in s1 and "12345678" not in s1 and "5678" in s1, s1
    bar = {"time": "09:50", "open": 0.615, "high": 0.617, "low": 0.613,
           "close": 0.617, "volume": 384100, "interval": "5min"}
    r2 = log.append(order_id="o1", event="fill", side="buy", etf_code=CODE,
                    qty=16200, price=0.617, bar=bar, price_source="bars_json",
                    feasibility_status="ok")
    assert r2["bar"] == bar and r2["feasibility_status"] == "ok"
    r3 = log.append(order_id="o1", event="fill", side="buy", etf_code=CODE,
                    qty=16200, price=0.617, bar=bar, price_source="bars_json",
                    feasibility_status="ok", ts=r2["ts"])
    assert r3.get("skipped") is True  # 幂等键去重
    with pytest.raises(ValueError):
        log.append(order_id="o2", event="fill", side="buy", qty=1, price=1.0,
                   price_source="bars_json", feasibility_status="ok", bar=None)
    with pytest.raises(ValueError):
        log.append(order_id="o2", event="hack")
    with pytest.raises(ValueError):
        log.append(order_id="", event="intent")
    assert len(log.tail(10)) == 2  # append-only: intent+fill 两行(去重未落盘)


# ---------------------------------------------------------------- ⑦ 防前视
def test_no_lookahead_uses_only_bars_up_to_action_time():
    """09:50 成交只取 <=09:50 的 bar; 09:55 及以后的 bar(更高价)不得泄漏进来。"""
    bars = _bars()
    future = [b for b in bars if b.time > "09:50"]
    assert future, "fixture 必须含 09:50 之后的 bar"
    out = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t11", side="buy", etf_code=CODE, qty=100,
                          action_time="09:50"), bars, bar_source="bars_json")
    assert out.bar_time == "09:50" and abs(out.price - 0.617) < 1e-9
    # 截断未来 bar 后 09:50 价不变 = 引擎只看得到 <=09:50 的 bar(时点穿越测试)
    truncated = [b for b in bars if b.time <= "09:50"]
    out2 = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t12", side="buy", etf_code=CODE, qty=100,
                          action_time="09:50"), truncated, bar_source="bars_json")
    assert out2.price == out.price and out2.bar_time == out.bar_time
    # limit 回落扫描也不得用未来: 09:50 时点只扫 <=09:50(首 bar low=0.600 已触发, 与全量一致)
    out3 = engine.simulate_limit_open_fallback_1455(
        engine.FillIntent(order_id="t13", side="buy", etf_code=CODE, qty=100,
                          action_time="09:50", mode=sem.MODE_LIMIT_OPEN_FALLBACK_1455),
        truncated, day_open=0.600, bar_source="bars_json")
    assert out3.fill_time == "09:35" and abs(out3.price - 0.600) < 1e-9


# ---------------------------------------------------------------- 模式解析
def test_resolve_exec_mode_priority_and_fail_closed(tmp_path, monkeypatch):
    """CLI > 环境变量 > 配置文件 > 默认; 配置损坏/非法值 ValueError fail-closed。"""
    monkeypatch.delenv(sem.EXEC_MODE_ENV, raising=False)  # 隔离宿主环境残留
    assert sem.resolve_exec_mode(None, {}, None) == sem.MODE_QUOTE_AT_ACTION
    # CLI 优先于环境变量
    assert sem.resolve_exec_mode(sem.MODE_LIMIT_OPEN_FALLBACK_1455,
                                 {sem.EXEC_MODE_ENV: "open_0930"}, None) \
        == sem.MODE_LIMIT_OPEN_FALLBACK_1455
    # 环境变量次之
    assert sem.resolve_exec_mode(None, {sem.EXEC_MODE_ENV: "open_0930"}, None) \
        == sem.MODE_OPEN_0930
    # 配置文件再次(env 为空时)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / sem.EXEC_MODE_CONFIG_FILENAME).write_text(
        json.dumps({"execution_mode": "limit_open_fallback_1455"}), encoding="utf-8")
    assert sem.resolve_exec_mode(None, {}, str(cfg_dir)) == sem.MODE_LIMIT_OPEN_FALLBACK_1455
    # 非法模式名 fail-closed
    with pytest.raises(ValueError):
        sem.resolve_exec_mode("hack_mode", {}, None)
    # 配置文件损坏 fail-closed(不静默回退默认)
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / sem.EXEC_MODE_CONFIG_FILENAME).write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        sem.resolve_exec_mode(None, {}, str(bad_dir))
    # 配置文件里非法模式名同样 fail-closed
    bad2 = tmp_path / "bad2"
    bad2.mkdir()
    (bad2 / sem.EXEC_MODE_CONFIG_FILENAME).write_text(
        json.dumps({"execution_mode": "hack"}), encoding="utf-8")
    with pytest.raises(ValueError):
        sem.resolve_exec_mode(None, {}, str(bad2))
