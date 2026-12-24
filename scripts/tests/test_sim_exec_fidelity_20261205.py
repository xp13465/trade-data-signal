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
import os
import sqlite3
import subprocess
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


def test_engine_limit_pullback_gapdown_fills_within_bar():
    """F2 返修: 回落成交价=bar 内实际可成交价 min(limit, bar.open), 不是 bar 区间外的挂单价。

    reviewer 复现场景: bar [0.608,0.612] + limit=0.615 → 旧实现记 0.615(区间外)→
    settle 复核 unfillable、机检 R2 FAIL、该单永不 confirmed; 新实现记 0.612(bar.open,
    低开跳空更优价)→ 同一单 check_price_against_bar 判 verified(confirmed 通道闭合)。
    盘中回落触及(limit ∈ [low, open])仍按 limit 成交(区间内)。"""
    bars = [engine.Bar(time="09:40", open=0.612, high=0.613, low=0.608, close=0.611,
                       volume=100000, interval="5min")]
    out = engine.simulate_limit_open_fallback_1455(
        engine.FillIntent(order_id="t14", side="buy", etf_code=CODE, qty=100,
                          action_time="14:55", mode=sem.MODE_LIMIT_OPEN_FALLBACK_1455),
        bars, day_open=0.615, bar_source="bars_json")
    assert out.filled and out.fill_rule == "limit_pullback" and out.fill_time == "09:40", out
    assert abs(out.price - 0.612) < 1e-9 and abs(out.price - 0.615) > 1e-9, out
    v = engine.check_price_against_bar(out.price, bars, out.fill_time)
    assert v["verdict"] == "verified", v   # settle 复核同一判定入口 → 可 confirmed
    # 盘中回落触及(limit ∈ [low, open])→ 按 limit 成交, 仍在 bar 区间内
    bars2 = [engine.Bar(time="09:40", open=0.617, high=0.618, low=0.610, close=0.615,
                         volume=100000, interval="5min")]
    out2 = engine.simulate_limit_open_fallback_1455(
        engine.FillIntent(order_id="t14b", side="buy", etf_code=CODE, qty=100,
                          action_time="14:55", mode=sem.MODE_LIMIT_OPEN_FALLBACK_1455),
        bars2, day_open=0.615, bar_source="bars_json")
    assert out2.filled and abs(out2.price - 0.615) < 1e-9, out2
    assert engine.check_price_against_bar(out2.price, bars2, out2.fill_time)["verdict"] \
        == "verified", out2


def test_engine_sell_limit_board_needs_prev_close():
    """F3 返修: 卖出一字跌停判定注入 prev_close —— 有前收 → limit_board 不成交;
    prev_close=None(修复前形态)恒不判跌停会误成交(判别力对照)。"""
    board = round(0.624 * 0.9, 3)   # 0.562
    bars = [engine.Bar(time="14:55", open=board, high=board, low=board, close=board,
                       volume=100000, interval="5min")]
    out = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t15", side="sell", etf_code=CODE, qty=100,
                          action_time="14:55", prev_close=0.624), bars)
    assert out.status == "limit_board" and not out.filled, out
    out2 = engine.simulate_quote_at_action(
        engine.FillIntent(order_id="t16", side="sell", etf_code=CODE, qty=100,
                          action_time="14:55", prev_close=None), bars)
    assert out2.filled, out2   # 修复前形态对照: 无前收不判跌停 → 一字跌停误成交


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


def test_chain_limit_gapdown_pullback_settle_confirms(tmp_path):
    """F2 链路: limit=0.615(注入开盘价), 首 bar [0.600,0.613] 低开 → 成交 0.600(bar 内
    实际可成交价), settle bar 快照复核 verified → confirmed。旧实现记 0.615(区间外)→
    settle 复核 unfillable → 永不 confirmed(结构性永红洞, 返修后闭合)。"""
    prices = Path(tmp_path) / "prices_open.json"
    prices.write_text(json.dumps({CODE: 0.615}), encoding="utf-8")
    a, root = _run_case(tmp_path, sem.MODE_LIMIT_OPEN_FALLBACK_1455, prices=str(prices))
    b = trig.run_buy_fill(a)
    assert b["fills"] == 1, b
    row, _ = _fill_row(a.db, "buy")
    assert row and abs(row["price_raw"] - 0.600) < 1e-9 \
        and row["fill_rule"] == "limit_pullback" and row["price_kind"] == "intraday" \
        and row["fill_time"] == "09:35" and row["bar_time"] == "09:35", row
    a.prices_json = None
    t = trig.run_settle(a)
    assert t["buy_confirmed"] == 1, t
    c, _ = _fill_row(a.db, "buy", "confirmed")
    assert c and abs(c["price_raw"] - 0.600) < 1e-9 \
        and c["fill_rule"] == "recheck_bar_verified", c


def test_chain_sell_one_word_limit_down_no_fill(tmp_path):
    """F3 链路: 卖出日 14:55 一字跌停(前收 0.624 → 板价 0.562)→ 引擎 limit_board 不成交,
    走 no_price 分支等 22:50 收盘结算兜底; 前收来自 etf_daily(卖出日前最后一笔 close)。
    修复前(卖出侧 prev_close=None)会误按跌停价成交。"""
    rows = list(BARS_RAW)
    board = round(0.624 * 0.9, 3)   # 0.562(etf_daily 20261203 close=0.624 的跌停价)
    rows[46] = (board, board, board, board, 50000)   # 14:55 bar 一字跌停
    root = Path(tmp_path)
    bars_path = _write_bars(root / "bars.json", rows)
    a = _make_env(root, sem.MODE_QUOTE_AT_ACTION, bars_path)
    assert trig.run_signal(a)["inserted"] == 1
    a.date = "20261203"
    assert trig.run_buy_fill(a)["fills"] == 1   # 09:50 bar 未动, 买入不受影响
    a.date = "20261212"   # 卖出日(前收=etf_daily 20261203 close 0.624)
    s = trig.run_sell_order(a)
    assert (s["fills"], s["no_price"]) == (0, 1), s
    con = sqlite3.connect(a.db)
    reason = con.execute("SELECT reason FROM sim_trade_trigger WHERE action='sell'"
                         " ORDER BY created_at DESC LIMIT 1").fetchone()
    con.close()
    assert reason and reason[0] == "engine_limit_board", reason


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


def test_feasibility_r3_legacy_warn_and_unverified_exempt(tmp_path):
    """F1 返修: R3 对两类合法行不再 FAIL——
    ① legacy 卖出形态(origin/main 旧代码产出: execution_mode/6 列全 NULL,
    kind=intraday/fill_time=14:55)降 WARN 不阻断(挂上即红=狼来了);
    ② 新代码合法 unverified_no_bar 行(quote override 无 bar, R1 同款豁免);
    判别力不受损: 0.600 越界(新口径行)仍由 R2 FAIL(上一用例实测)。"""
    import check_sim_fill_feasibility as feas
    bad = tmp_path / "r3.db"
    con = db.init_db(str(bad))
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_signal (signal_id, signal_date, exec_date, sell_due_date, index_id,"
        " etf_code, source, frozen_at, trigger_source, created_at)"
        " VALUES ('s-r3', '20261127', '20261128', '20261211', 'IDX', ?, 'log', ?, 'test', ?)",
        (CODE, now, now))
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, qty_plan,"
        " intended_at, triggered_at, trigger_source, initial_status, created_at)"
        " VALUES ('o-r3a', 's-r3', 'sell', 'close', ?, 100, '14:55', ?, 'test', 'submitted', ?)",
        (CODE, now, now))
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, qty_plan,"
        " intended_at, triggered_at, trigger_source, initial_status, created_at)"
        " VALUES ('o-r3b', 's-r3', 'buy', 'open', ?, 100, '09:30', ?, 'test', 'submitted', ?)",
        (CODE, now, now))
    # ① legacy 卖出形态: 6 列全 NULL(旧代码真实产出形态, 契约=历史保留不重算)
    con.execute(
        "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, fill_time, price_kind,"
        " price_raw, shares_real, status, source, created_at)"
        " VALUES ('f-r3a', 'o-r3a', 'sell', '20261128', '14:55', 'intraday', 0.600, 16000,"
        " 'confirmed', 'legacy', ?)", (now,))
    # ② 新代码合法行: quote override 无 bar → unverified_no_bar(bar_time NULL 是契约态)
    con.execute(
        "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, fill_time, price_kind,"
        " price_raw, shares_real, status, source, execution_mode, price_source, bar_time,"
        " fill_rule, feasibility_status, created_at)"
        " VALUES ('f-r3b', 'o-r3b', 'buy', '20261203', '09:50', 'intraday', 0.617, 16000,"
        " 'provisional', 'test', 'quote_at_action', 'prices_json_override', NULL,"
        " 'quote_at_action_override', 'unverified_no_bar', ?)", (now,))
    con.commit()
    con.close()
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = feas.main(["--db", str(bad), "--json"])
    out = json.loads(buf.getvalue())
    assert rc == 0, out
    assert not [i for i in out["issues"] if i["level"] == "FAIL"], out
    a_issues = [i for i in out["issues"] if i["fill_id"] == "f-r3a"]
    assert any(i["rule"] == "time_kind_mismatch" and i["level"] == "WARN"
              and i.get("legacy") is True for i in a_issues), a_issues
    b_issues = [i for i in out["issues"] if i["fill_id"] == "f-r3b"]
    assert not any(i["rule"] == "time_kind_mismatch" for i in b_issues), b_issues


def test_feasibility_close_settle_recheck_uses_etf_daily_close(tmp_path):
    """R2b(2026-12-11 审计 G1 假 FAIL 修复): close_settle 行机检基准=落账基准。
    ① G1 复现形态: 记账价 0.989=etf_daily 当日收盘@15:00(bar_time=NULL), order 级
       14:55 bar [0.990,0.992](日收盘突破 bar 区间)—— 旧版 R2 拿 14:55 bar 核出
       假 FAIL; 修复后该行零 FAIL 零新增告警(price_outside_bar 不再出现);
    ② 判别力(尺子先验): 真越界 close_settle 行(price != etf_daily close)仍必 FAIL
       —— 证明修复不是把检查整个放松;
    ③ etf_daily 库不可用 → WARN 降级(只读对账不冒充), 不 FAIL。"""
    import check_sim_fill_feasibility as feas
    # etf_daily 库(与 sim_trade_trigger.etf_bar 同表同键: etf_code+date)
    etf_db = tmp_path / "etf.db"
    econ = sqlite3.connect(etf_db)
    econ.execute("CREATE TABLE etf_daily (etf_code TEXT, date TEXT, open REAL,"
                 " close REAL, accum_nav REAL, etf_name TEXT)")
    econ.execute("INSERT INTO etf_daily VALUES (?, '20261207', 0.992, 0.989, 0.989, 'ETF')", (CODE,))
    econ.commit()
    econ.close()
    # 账本: ①G1 复现行(价=close 0.989, 14:55 bar 区间 [0.990,0.992] 在场)
    #       ②真越界行(价 0.950 != close 0.989)
    sim_db = tmp_path / "cs.db"
    con = db.init_db(str(sim_db))
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_signal (signal_id, signal_date, exec_date, sell_due_date, index_id,"
        " etf_code, source, frozen_at, trigger_source, created_at)"
        " VALUES ('s-cs', '20261125', '20261126', '20261207', 'IDX', ?, 'log', ?, 'test', ?)",
        (CODE, now, now))
    for oid in ("o-cs-ok", "o-cs-bad"):
        con.execute(
            "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, qty_plan,"
            " intended_at, triggered_at, trigger_source, initial_status, created_at)"
            " VALUES (?, 's-cs', 'sell', 'close', ?, 100, '14:55', ?, 'test', 'submitted', ?)",
            (oid, CODE, now, now))
    def _insert_cs(fill_id, oid, price):
        con.execute(
            "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, fill_time,"
            " price_kind, price_raw, shares_real, status, source, execution_mode, price_source,"
            " price_time, bar_time, fill_rule, feasibility_status, created_at)"
            " VALUES (?, ?, 'sell', '20261207', '22:45', 'close', ?, 16000, 'confirmed',"
            " 'etf_daily', 'quote_at_action', 'etf_daily_close', '15:00', NULL,"
            " 'close_settle', 'unverified_no_bar', ?)", (fill_id, oid, price, now))
    _insert_cs("f-cs-ok", "o-cs-ok", 0.989)   # ① G1: 价=etf_daily close, 但日收盘突破 14:55 bar
    _insert_cs("f-cs-bad", "o-cs-bad", 0.950)  # ② 真越界: 价 != etf_daily close
    # ① 的 order 级 14:55 bar 快照(区间 [0.990, 0.992], 即 G1 假 FAIL 的核对源)
    bar = {"time": "14:55", "open": 0.992, "high": 0.992, "low": 0.990, "close": 0.990,
           "volume": 100, "interval": "5min"}
    con.execute(
        "INSERT INTO sim_trade_event (event_id, order_id, event_type, event_at, payload, source,"
        " created_at) VALUES ('e-cs', 'o-cs-ok', 'bar_snapshot', ?, ?, 'test', ?)",
        (now, json.dumps({"bar": bar, "etf_code": CODE}, ensure_ascii=False), now))
    con.commit()
    con.close()

    import io
    import contextlib

    def _run(extra):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = feas.main(["--db", str(sim_db), *extra, "--json"])
        return rc, json.loads(buf.getvalue())

    # ①+② 同库跑: ok 行零 issue(旧版此行必 price_outside_bar 假 FAIL), bad 行必 FAIL
    rc, out = _run(["--etf-db", str(etf_db)])
    assert rc == 1, out
    ok_issues = [i for i in out["issues"] if i["fill_id"] == "f-cs-ok"]
    assert not ok_issues, ok_issues  # ① 修复: 零 FAIL 零新增告警
    assert not any(i["rule"] == "price_outside_bar" for i in out["issues"]), out
    bad = [i for i in out["issues"] if i["fill_id"] == "f-cs-bad"]
    assert any(i["rule"] == "settle_close_recheck" and i["level"] == "FAIL"
               and abs(i["etf_close"] - 0.989) < 1e-9 and abs(i["price_raw"] - 0.950) < 1e-9
               for i in bad), bad  # ② 判别力: 真越界仍 FAIL
    # ③ etf_daily 库不可用: close_settle 行降 WARN 不 FAIL
    rc3, out3 = _run(["--etf-db", str(tmp_path / "nope.db")])
    assert rc3 == 0, out3
    warns3 = [i for i in out3["issues"] if i["rule"] == "settle_close_recheck"]
    assert len(warns3) == 2 and all(i["level"] == "WARN" for i in warns3), warns3
    assert not [i for i in out3["issues"] if i["level"] == "FAIL"], out3
    # ④ 复审 D-1: --etf-db 指向「存在但无效」的文件(空文件/非 sqlite 垃圾字节/
    #    无 etf_daily 表的 sqlite 库)—— sqlite connect 懒打开防不住 connect-try,
    #    必须降 WARN 不裸崩(与缺文件同语义)
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a sqlite file" * 8)
    notable = tmp_path / "notable.db"
    nc = sqlite3.connect(notable)
    nc.execute("CREATE TABLE other (x)")
    nc.commit()
    nc.close()
    for bad in (empty, garbage, notable):
        rcb, outb = _run(["--etf-db", str(bad)])
        assert rcb == 0, (bad.name, outb)  # 降级不崩: 退出码 0(无 FAIL)
        assert not [i for i in outb["issues"] if i["level"] == "FAIL"], (bad.name, outb)
        wb = [i for i in outb["issues"] if i["rule"] == "settle_close_recheck"]
        assert len(wb) == 2 and all(i["level"] == "WARN" for i in wb), (bad.name, wb)
    # ⑤ 复审 D-3: etf_daily 表在但无该 (code, date) 行 → FAIL「与落账源矛盾」
    emptable = tmp_path / "emptable.db"
    ec = sqlite3.connect(emptable)
    ec.execute("CREATE TABLE etf_daily (etf_code TEXT, date TEXT, open REAL,"
               " close REAL, accum_nav REAL, etf_name TEXT)")
    ec.commit()
    ec.close()
    rce, oute = _run(["--etf-db", str(emptable)])
    assert rce == 1, oute
    fails5 = [i for i in oute["issues"] if i["level"] == "FAIL"]
    assert len(fails5) == 2 and all(i["rule"] == "settle_close_recheck" for i in fails5), fails5


# ---------------------------------------------------------------- ⑧ datalen 回看窗口(F4)
def test_bars_datalen_for_scales_with_lookback(tmp_path, monkeypatch):
    """F4: 拉取窗口按交易日距离自适应——当日(span<=1)保持默认 60;
    隔 N 个交易日按 48×(N+1) 扩; 未知日期/文件缺失保守 60 不报错。"""
    monkeypatch.setattr(trig, "_now_compact", lambda: "20261219")  # 冻结运行日, L51 防时敏
    dates_path = tmp_path / "trade_dates.txt"
    dates_path.write_text("\n".join(DATES) + "\n", encoding="utf-8")
    assert trig.bars_datalen_for(str(dates_path), "20261219") == 60      # 最新已知交易日
    assert trig.bars_datalen_for(str(dates_path), "20261218") == 48 * 3  # span=2 → 144
    assert trig.bars_datalen_for(str(dates_path), "20261202") == 48 * 19  # span=18 → 912
    assert trig.bars_datalen_for(str(dates_path), "20260101") == 60      # 非交易日 → 默认
    assert trig.bars_datalen_for(str(tmp_path / "nope.txt"), "20261203") == 60  # 缺文件 → 默认


# ------------------------------------------------- 挂载: 导出链可行性闸门(P0-5c)
PUBLISH = SCRIPTS / "simtrade_export_publish.sh"


def test_export_publish_gates_feasibility_before_consistency():
    """可行性闸门必须在 trigger consistency 之前, FAIL 分支 exit 1 且不上传。"""
    src = PUBLISH.read_text(encoding="utf-8")
    feas_i = src.index("check_sim_fill_feasibility.py")
    cons_i = src.index("check_sim_trade_trigger_consistency.py")
    assert feas_i < cons_i, "可行性闸门必须先于一致性闸门"
    blk = src[feas_i - 600: feas_i + 500]
    assert "fill feasibility FAILED" in src[feas_i: cons_i]
    assert "exit 1" in src[feas_i: cons_i]
    assert "--db" in blk and "--etf-db" in blk


def _write_violating_ledger(base: Path, fill_kind: str = "violate") -> None:
    """建账本样本: fill_kind=violate「新口径成交但无 bar 快照」(R1 必 FAIL);
    legacy=合法 legacy 开盘价行(可行性零 FAIL);none=无成交。"""
    (base / "data" / "logs").mkdir(parents=True, exist_ok=True)
    con = db.init_db(base / "data" / "sim_trade.db")
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_signal (signal_id, signal_date, exec_date, sell_due_date, index_id,"
        " etf_code, source, frozen_at, trigger_source, created_at)"
        " VALUES ('sig_ev','20261201','20261202','20261215','IDX','510300','log',?, 'test', ?)",
        (now, now))
    con.execute(
        "INSERT INTO sim_trade_order (order_id, signal_id, side, action, etf_code, intended_at,"
        " triggered_at, trigger_source, created_at)"
        " VALUES ('ord_ev','sig_ev','buy','open','510300','09:50',?,'test',?)", (now, now))
    if fill_kind == "violate":
        con.execute(
            "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, fill_time, price_kind,"
            " price_raw, execution_mode, price_source, price_time, bar_time, fill_rule,"
            " feasibility_status, source, status, created_at)"
            " VALUES ('fill_ev','ord_ev','buy','20261202','09:50','intraday',4.0,"
            " 'quote_at_action','sina_5m_bar','09:50','09:50','quote_at_action',NULL,'realtime',"
            " 'confirmed',?)", (now,))
    elif fill_kind == "legacy":
        con.execute(
            "INSERT INTO sim_trade_fill (fill_id, order_id, side, fill_date, fill_time, price_kind,"
            " price_raw, price_source, shares_real, gross, source, status, created_at)"
            " VALUES ('fill_ev','ord_ev','buy','20261202','09:30','open',4.0,'etf_daily_open',"
            " 100,400.0,'etf_daily','confirmed',?)", (now,))
    con.commit()
    con.close()


def _fake_r2_env(base: Path) -> dict:
    """子进程 env: 本地仓指向 + 假 R2 凭据(防回退 .env 真凭据, F3)。"""
    env = dict(os.environ)
    env.update({
        "REPO": str(base), "GIT_REPO": str(SCRIPTS.parent), "PY": sys.executable,
        "R2_BUCKET": "demo-nowhere", "R2_BACKUP_BUCKET": "demo-nowhere",
        "R2_BACKUP2_BUCKET": "demo-nowhere",
        "R2_S3_ENDPOINT": "https://invalid.example",
        "R2_S3_ACCESS_KEY_ID": "dummy-ak", "R2_S3_SECRET_ACCESS_KEY": "dummy-sk",
        "R2_BACKUP2_ENDPOINT": "https://invalid.example",
        "R2_BACKUP2_ACCESS_KEY_ID": "dummy-ak", "R2_BACKUP2_SECRET_ACCESS_KEY": "dummy-sk",
    })
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ENDPOINT_URL"):
        env.pop(k, None)
    return env


TRUSTED = b'{"trusted": "previous-good-version"}'


def _seed_trusted_official(base: Path) -> Path:
    """正式 simtrade.json 放一份「上一份可信版」, 供闸门 FAIL 时逐字节比对。"""
    official = base / "static-site" / "data" / "simtrade.json"
    official.parent.mkdir(parents=True, exist_ok=True)
    official.write_bytes(TRUSTED)
    return official


def test_export_publish_blocks_when_feasibility_fails(tmp_path):
    """端到端(离线·方案A): 可行性 FAIL ⇒ exit 1, 不跑一致性/不上传, 正式 simtrade.json 逐字节未变。

    ⚠️ F3: 子进程注入假 R2 凭据(否则 upload_r2 会回退 /Users/linhuichen/code/trade/.env 真凭据,
    一旦 feasibility 误放行本机全量 pytest 会真覆盖生产 simtrade.json)。
    """
    base = tmp_path / "repo"
    _write_violating_ledger(base)
    official = _seed_trusted_official(base)
    r = subprocess.run(["bash", str(PUBLISH)], capture_output=True, text=True,
                       timeout=120, check=False, env=_fake_r2_env(base))
    assert r.returncode == 1, (r.stdout, r.stderr)
    log = (base / "data" / "logs" / "simtrade_export.log").read_text(encoding="utf-8")
    assert "fill feasibility FAILED" in log, log
    assert "trigger consistency" not in log, log    # 没走到一致性闸门
    # 哨兵: 上传通道根本没有被调用(不是「上传失败」, 而是压根没走到)
    assert "R2 upload" not in log and "done" not in log, log
    assert "upload_r2.py" not in log, log
    # 方案A 核心: 正式文件 = 旧可信版(逐字节), staging 已清理
    assert official.read_bytes() == TRUSTED
    assert not (base / "data" / ".simtrade.json.staging").exists()


def test_export_publish_blocks_when_consistency_fails(tmp_path):
    """方案A: 一致性闸门 FAIL 同样不发布(staging 丢弃, 正式文件逐字节未变, 不上传)。"""
    base = tmp_path / "repo"
    _write_violating_ledger(base, fill_kind="legacy")  # 可行性零 FAIL
    # 加一条「无 JSONL 镜像」的 trigger 让一致性 ③ 层 FAIL
    import sqlite3 as _sq
    con = _sq.connect(base / "data" / "sim_trade.db")
    now = db.now_iso()
    con.execute(
        "INSERT INTO sim_trade_trigger (trigger_id, business_date, stage, action, intended_at,"
        " triggered_at, finished_at, status, reason, created_at)"
        " VALUES ('trg_ev','20261202','buy_fill','buy',?,?,?,'filled','buy_fill_ok',?)",
        (now, now, now, now))
    con.commit()
    con.close()
    official = _seed_trusted_official(base)
    r = subprocess.run(["bash", str(PUBLISH)], capture_output=True, text=True,
                       timeout=120, check=False, env=_fake_r2_env(base))
    assert r.returncode == 1, (r.stdout, r.stderr)
    log = (base / "data" / "logs" / "simtrade_export.log").read_text(encoding="utf-8")
    assert "trigger consistency FAILED" in log, log
    assert "R2 upload" not in log, log
    assert official.read_bytes() == TRUSTED
    assert not (base / "data" / ".simtrade.json.staging").exists()


def test_export_publish_atomically_publishes_after_gates(tmp_path):
    """双闸门通过才 mv: 正式文件被替换成新导出版(即便后续 fake R2 上传失败)。"""
    base = tmp_path / "repo"
    _write_violating_ledger(base, fill_kind="none")  # 无成交 ⇒ 可行性零 FAIL
    official = _seed_trusted_official(base)
    r = subprocess.run(["bash", str(PUBLISH)], capture_output=True, text=True,
                       timeout=120, check=False, env=_fake_r2_env(base))
    log = (base / "data" / "logs" / "simtrade_export.log").read_text(encoding="utf-8")
    # 闸门都过 ⇒ 已发布新内容(不再等于旧可信版), 之后 fake R2 上传失败才让 rc=1
    assert official.read_bytes() != TRUSTED, log
    assert "fill feasibility FAILED" not in log and "trigger consistency FAILED" not in log, log
    assert "R2 upload FAILED" in log, log
    assert not (base / "data" / ".simtrade.json.staging").exists()


def test_all_data_excludes_simtrade_json_single_owner():
    """F2: simtrade.json 单一 owner = upload-data-files(导出链); all-data 永久排除。

    否则 data-files 台账 14 天 TTL 过期后, deploy 的 upload-all-data 会重新接管该 key,
    把「可行性闸门挡下、R2 保留上一份可信 JSON」的语义破坏掉(可能覆盖回旧/被挡内容)。
    """
    import upload_r2

    assert upload_r2._is_all_data_excluded(Path("simtrade.json")) is True
    assert upload_r2._is_all_data_excluded(Path("nextday_plan.json")) is False  # 对照: 普通共享键不误伤


def test_bars_datalen_for_ignores_future_calendar(tmp_path):
    """G1(2026-12-23): span 必须锚定动作日(anchor), 与日历是否含远期年份脱钩。

    背景: trade_dates.txt 12-23 补 2027 全年(#415)后日历尾=20271231; 旧口径
    span=「日历末尾−bar_date」⇒ 任何 bar 的 datalen 恒为 cap 2160, 而新浪 5 分钟线
    接口 datalen>~1960 返 null → RuntimeError 载荷异常(159059 实测撞, 12-24 起
    buy_fill 必 fill_failed)。修后: bar_date=动作日 span=1 → 60; 距动作日 N 个
    交易日 → 48×(N+1); anchor 缺省=今天; anchor 不可早于 bar_date(→保守 60)。"""
    future = ["20270104", "20270105", "20270106", "20270107", "20270108"]  # 2027 远期段
    dates_path = tmp_path / "trade_dates_2027.txt"
    dates_path.write_text("\n".join(DATES + future) + "\n", encoding="utf-8")
    p = str(dates_path)
    anchor = "20261219"
    # 当日 buy_fill/sell_order: bar_date == 动作日 → 60(旧口径恒 cap 2160 撞 null)
    assert trig.bars_datalen_for(p, "20261219", anchor_date=anchor) == 60
    # settle 漏跑补写: bar_date 距动作日 2 个交易日 → 48×3
    assert trig.bars_datalen_for(p, "20261218", anchor_date=anchor) == 48 * 3
    # 更远: 18 个交易日 → 48×19(旧口径 = cap 2160)
    assert trig.bars_datalen_for(p, "20261202", anchor_date=anchor) == 48 * 19
    # anchor 为非交易日(周末补跑) → 归到 <=anchor 的最后交易日, 同样不爆
    assert trig.bars_datalen_for(p, "20261218", anchor_date="20261221") == 48 * 3
    # anchor 早于 bar_date(动作日在 bar 之前, 异常输入) → 保守 60
    assert trig.bars_datalen_for(p, "20270106", anchor_date=anchor) == 60
    # anchor 缺省=今天(不依赖固定字面量, 只验有界不爆: 恒 <= cap 且 cap < null 阈值 ~1960)
    dl_today = trig.bars_datalen_for(p, "20261202")
    assert 60 <= dl_today <= trig.BARS_DATALEN_CAP
    assert trig.BARS_DATALEN_CAP < 1960  # cap 本身不得跨进接口 null 阈值(云上实测 2026-12-23)


def test_assemble_bars_datalen_passed_to_http(tmp_path, monkeypatch):
    """F4: assemble_bars → bars_for_codes → fetch_5min_bars_http datalen 透传(HTTP 打桩零外网)。"""
    captured = {}

    def stub(code, datalen=60, date=None):
        captured[code] = datalen
        return []
    monkeypatch.setattr(engine, "fetch_5min_bars_http", stub)
    monkeypatch.setattr(trig, "_now_compact", lambda: "20261219")  # 冻结运行日, L51 防时敏
    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    args = Namespace(bars_json=None, trade_dates=str(data / "trade_dates.txt"), date="20261219")
    bars, errors = trig.assemble_bars(args, [CODE], "20261202")   # 距动作日 17 个交易日
    assert captured.get(CODE) == 48 * 19, captured
    assert bars.get(CODE) == [] and not errors, (bars, errors)


def test_assemble_bars_backfill_anchor_covers_real_fetch_day(tmp_path, monkeypatch):
    """#419: 补跑过去日期(--date=过去日)时 anchor 必须覆盖 **真实拉取日**(今天),
    否则 datalen 只覆盖最近 ~1.25 个交易日,回看不到 bar_date → bar 拉不到只能降级
    etf_daily 开盘价兜底(2026-12-23 补跑 12-18 settle 即此)。

    判别力(修前必红): 旧实现 anchor=--date=20261218 → span=1 → 60(拉不到 12-18 bar);
    修后 anchor=max(--date, 今天=20261223) → datalen 覆盖 [bar_date, 20261223]。
    运行日冻结为固定值,日期全显式注入,不依赖真实今天(L51)。
    """
    captured = {}

    def stub(code, datalen=60, date=None):
        captured[code] = datalen
        return []
    monkeypatch.setattr(engine, "fetch_5min_bars_http", stub)
    monkeypatch.setattr(trig, "_now_compact", lambda: "20261223")
    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    cal = str(data / "trade_dates.txt")

    # ① 今天(20261223)补跑 12-18 settle: anchor 覆盖到今天 → [12-18, 12-19(日历末)]
    args = Namespace(bars_json=None, trade_dates=cal, date="20261218")
    trig.assemble_bars(args, [CODE], "20261218")
    assert captured.get(CODE) == 48 * 3, captured   # 修前 = 60(span 只到 --date)

    # ② 更远的 settle 重放(exec_date=12-16, --date=12-18): anchor 仍取今天 → span 更大
    trig.assemble_bars(args, [CODE], "20261216")
    assert captured.get(CODE) == 48 * 5, captured   # 修前 = 48*3(仍回看不到 12-16)

    # ③ 正常当日 buy_fill/sell_order(--date=今天)行为不变 → 60
    args_today = Namespace(bars_json=None, trade_dates=cal, date="20261223")
    trig.assemble_bars(args_today, [CODE], "20261223")
    assert captured.get(CODE) == 60, captured


# ------------------------------------------- P0(2026-12-05) HTTP date 过滤格式兼容
def _fake_urlopen(payload: str):
    """传输层打桩: 返回新浪真实 JSONP 形状(零外网); 解析/过滤/归一化全走真实代码路径。"""
    import io

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _open(req, timeout=None):
        return _Resp(payload.encode("utf-8"))
    return _open


# 云上实测 3b 条: 新浪 day = "2026-12-03 14:05:00"(带连字符+时分秒), open 等为字符串
SINA_HYPHEN_ROWS = [
    {"day": "2026-12-02 15:00:00", "open": "0.620", "high": "0.624", "low": "0.619",
     "close": "0.624", "volume": "100"},                                   # 前一日 → 剔除
    {"day": "2026-12-03 09:35:00", "open": "0.600", "high": "0.613", "low": "0.600",
     "close": "0.612", "volume": "2173300"},
    {"day": "2026-12-03 09:50:00", "open": "0.615", "high": "0.617", "low": "0.613",
     "close": "0.617", "volume": "384100"},                                # B1 锚点 bar
    {"day": "2026-12-03 14:05:00", "open": "1.040", "high": "1.041", "low": "1.039",
     "close": "1.040", "volume": "999"},                                   # 云上样例行
    {"day": "2026-12-04 09:35:00", "open": "0.630", "high": "0.631", "low": "0.629",
     "close": "0.630", "volume": "100"},                                   # 次日 → 剔除
]
SINA_HYPHEN_JSONP = "/*<script>*/(\n" + json.dumps(SINA_HYPHEN_ROWS) + "\n);"


def test_fetch_http_date_filter_sina_real_hyphen_format(monkeypatch):
    """P0 主回归: --date 20261203 必须能从新浪「2026-12-03 14:05:00」行里筛出 bar。

    旧版 startswith('20261203') 对带连字符格式恒不匹配 → 生产 0 根(云上实测两标的)。
    """
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen(SINA_HYPHEN_JSONP))
    bars = engine.fetch_5min_bars_http(CODE, date="20261203")
    assert [b.time for b in bars] == ["09:35", "09:50", "14:05"], bars  # 跨日剔除+时间归一化
    b950 = next(b for b in bars if b.time == "09:50")
    assert (b950.open, b950.high, b950.low, b950.close) == (0.615, 0.617, 0.613, 0.617)
    # 端到端: quote_at_action 09:50 取该 bar close=0.617(B1 口径经真实 HTTP 解析层)
    bar, interval = engine.bar_for_action(bars, "09:50")
    assert bar is not None and interval == "5min" and bar.close == 0.617


def test_fetch_http_date_filter_compact_format_no_regression(monkeypatch):
    """纯数字 day 格式("20261203095000")过滤层不回归: 旧版就能筛, 新版必须仍能。

    如实标注: 纯数字 day 的 bar.time 不经 _norm_time 归一化(该函数依赖空格分割,
    旧版同样如此); 云上实测新浪仅返回「YYYY-MM-DD HH:MM:SS」一种形态, 时间归一化
    由该形态覆盖(见上一用例)。本用例只锁定 date 过滤层行为。
    """
    rows = [
        {"day": "20261202150000", "open": "0.620", "high": "0.624", "low": "0.619",
         "close": "0.624", "volume": "100"},
        {"day": "20261203095000", "open": "0.615", "high": "0.617", "low": "0.613",
         "close": "0.617", "volume": "384100"},
        {"day": "20261204093500", "open": "0.630", "high": "0.631", "low": "0.629",
         "close": "0.630", "volume": "100"},
    ]
    monkeypatch.setattr("urllib.request.urlopen",
                        _fake_urlopen("/*<script>*/(\n" + json.dumps(rows) + "\n);"))
    bars = engine.fetch_5min_bars_http(CODE, date="20261203")
    assert len(bars) == 1 and bars[0].close == 0.617, bars  # 当日筛出, 前后日剔除
    # date 本身带连字符传入也兼容(函数内归一化为同一日期)
    assert len(engine.fetch_5min_bars_http(CODE, date="2026-12-03")) == 1


def test_fetch_http_datalen_null_payload_raises_runtime_error(monkeypatch):
    """datalen 大值接口返 null → 旧版 for None 抛 TypeError; 新契约统一 RuntimeError 带上下文。

    (桩恒返 null, 只验证载荷异常分支的异常类型与上下文; datalen >~1960 才触发 null 是
    云上实测行为, 不在本桩复测范围。)
    """
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen("/*<script>*/(\nnull\n);"))
    with pytest.raises(RuntimeError) as ei:
        engine.fetch_5min_bars_http(CODE, datalen=99000)
    msg = str(ei.value)
    assert CODE in msg and "datalen=99000" in msg and "NoneType" in msg, msg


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
