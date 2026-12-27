# -*- coding: utf-8 -*-
"""仿真账本「同 ETF 单标的上限 2 万」守卫(#451 初版 / #458 口径修订)证据用例。

口径(2026-12-27 用户拍板方案 D,2026-12-28 #458 定稿):仿真账本与实盘执行链同口径——
同一 ETF **未平仓累计买入金额 + 本笔 > 2 万(2 笔×1 万)才跳过**;持有 1 万时仍可再买
1 万(累计 2 万),第三笔起记 skipped / duplicate_position。当日已买(不同信号)仍不重买
(同日同标的多笔是 D1 硬闸门禁止形态)。依据
docs/kelly/analysis/same-etf-consecutive-signal-20261228.md。历史已成交的 159059 两笔保留不追改。

逐条对应派单证据用例:
  ① 同 signal 重跑走幂等/异价 supersede,不被误判成重复建仓;
  ② 持仓 1 万 → 再买 1 万(累计 2 万)允许;持仓 2 万 → 第三笔 skip(带 held/cap/incoming);
  ③ 无持仓 → 正常买入;
  ④ 不同 ETF → 互不影响;
  ⑤ #411 catchup 追补建的 backfill signal 自动同守(累计已 2 万 → skip);
  ⑥ settle 漏跑补写同守(补到累计 2 万为止)+ 已跳过信号终态不回头补写;
  ⑦ D1-D3 硬机检:构造脏数据 → 非 0 → check_no_duplicate_buys 报错 + 闸门 exit 1。

日期/价格全注入(args.date / trade_dates / prices_json),无 today() 依赖,禁时敏(L51)。
"""
import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sim_trade_trigger_consistency as gate  # noqa: E402
import sim_trade_db as db  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402

DATES = ["20260105", "20260106", "20260107", "20260108", "20260109",
         "20260112", "20260113", "20260114", "20260115", "20260116",
         "20260119", "20260120", "20260121", "20260122", "20260123"]


def _make_env(tmp_path: Path, *, date: str = "20260106") -> Namespace:
    root = Path(tmp_path)
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    (data / "prices.json").write_text(json.dumps({"510300": 4.02, "510500": 3.00}),
                                      encoding="utf-8")
    etf_db = root / "etf.db"
    con = sqlite3.connect(etf_db)
    con.execute("CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT, open REAL,"
                " close REAL, accum_nav REAL, PRIMARY KEY(etf_code, date))")
    # 覆盖信号日/执行日/卖出日的开盘价,供 settle 1a/1b 使用
    rows = []
    for code, base in (("510300", 4.00), ("510500", 3.00)):
        for d in DATES:
            rows.append((code, f"ETF{code}", d, base, base, base))
    con.executemany("INSERT INTO etf_daily VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return Namespace(
        date=date, db=str(root / "sim.db"), data_dir=str(data),
        plan_json=str(data / "nextday_plan.json"), s06_json=str(data / "kelly.json"),
        etf_db=str(etf_db), trade_dates=str(data / "trade_dates.txt"),
        log_dir=str(root / "logs"), prices_json=None, truncate_to=None,
        dry_run=False, force=True, stage="buy_fill",
        # 显式回旧口径(open_0930),价格全由 prices_json 注入, 不触网、不需要 5m bar
        exec_mode="open_0930",
    )


def _insert_signal(db_path: str, sid: str, sig_date: str, exec_date: str, code: str,
                   prev_close: float = 4.0, sell_due: str = "20260119",
                   source: str = "log", trigger_source: str = "nextday_plan.json",
                   backfill_orig_date: str | None = None,
                   signal: str = "buy", amount: int = 10000) -> None:
    now = db.now_iso()
    con = db.init_db(db_path)
    try:
        db.insert_or_ignore(con, "sim_trade_signal", {
            "signal_id": sid, "strategy": "A", "signal_date": sig_date,
            "exec_date": exec_date, "sell_due_date": sell_due, "index_id": code,
            "etf_code": code, "etf_name": f"ETF{code}", "signal": signal,
            "track_score": 80.0, "amount": amount, "plan_prev_close": prev_close,
            "plan_hash": f"h{sid}", "source": source, "trigger_source": trigger_source,
            "backfill_orig_date": backfill_orig_date, "k_cap": 1, "k_rank": 1,
            "signal_accum_nav": prev_close, "signal_close_raw": prev_close,
            "frozen_at": now, "created_at": now,
        })
        con.commit()
    finally:
        con.close()


def _run_buy(a: Namespace, date: str) -> dict:
    a.date = date
    a.prices_json = str(Path(a.data_dir) / "prices.json")
    return trig.run_buy_fill(a)


def _rows(db_path: str, sql: str, params=()) -> list:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


# --------------------------------------------------------------- ①②③ 主守卫
def _settle(a: Namespace, date: str) -> dict:
    a.date = date
    a.prices_json = None
    return trig.run_settle(a)


def test_cap_allows_second_buy_then_blocks_third(tmp_path):
    """② 持仓 1 万 → 再买 1 万(累计 2 万)允许;持仓 2 万 → 第三笔 skip 且带 held/cap/incoming。

    逐日 settle 复核,让「持仓金额」在次日判定时是 confirmed 口径(与生产夜间 settle 同序)。
    """
    a = _make_env(tmp_path)
    _insert_signal(a.db, "sigA", "20260105", "20260106", "510300")
    _insert_signal(a.db, "sigB", "20260106", "20260107", "510300")
    _insert_signal(a.db, "sigC", "20260107", "20260108", "510300")

    r1 = _run_buy(a, "20260106")
    assert r1["fills"] == 1 and r1["duplicate_skipped"] == 0, r1
    assert _settle(a, "20260106")["buy_confirmed"] == 1

    # 旧口径(#451)此处会 skip;新口径(2 万上限)持仓 1 万 → 允许再买 1 万。
    r2 = _run_buy(a, "20260107")
    assert r2["fills"] == 1 and r2["duplicate_skipped"] == 0, r2
    assert _settle(a, "20260107")["buy_confirmed"] == 1

    # 累计 2 万 + 本笔 1 万 > 2 万 → 第三笔 skip(旧口径同样 skip,新口径边界正确)。
    r3 = _run_buy(a, "20260108")
    assert r3["fills"] == 0, r3
    assert r3["duplicate_skipped"] == 1, r3
    # 信号 C 从未下单/成交
    assert _rows(a.db, "SELECT * FROM sim_trade_order WHERE signal_id='sigC'") == []
    assert _rows(a.db, "SELECT f.* FROM sim_trade_fill f JOIN sim_trade_order o"
                       " ON o.order_id=f.order_id WHERE o.signal_id='sigC'") == []
    # 触发器/事件留证据 + 新 payload 字段
    trigs = _rows(a.db, "SELECT * FROM sim_trade_trigger WHERE signal_id='sigC'")
    assert len(trigs) == 1 and trigs[0]["status"] == "skipped", trigs
    assert trigs[0]["reason"] == "duplicate_position", trigs
    assert trigs[0]["order_id"] is None, "跳过的信号不应挂不存在的 order_id(引用完整性)"
    ev = _rows(a.db, "SELECT * FROM sim_trade_event"
                     " WHERE event_type='buy_skipped_duplicate_position'")
    assert len(ev) == 1, ev
    payload = json.loads(ev[0]["payload"])
    assert payload["blocked_by_signal_id"] == "sigA" and payload["etf_code"] == "510300", payload
    assert payload["held_amount"] == 20000.0, payload
    assert payload["cap"] == 20000.0, payload
    assert payload["incoming"] == 10000.0, payload


def test_same_day_second_signal_still_blocked(tmp_path):
    """② 当日已买(不同信号)仍不重买:同日同标的多笔是 D1 硬闸门禁止形态,与上限规则独立。"""
    a = _make_env(tmp_path)
    _insert_signal(a.db, "sigA", "20260105", "20260106", "510300")
    _insert_signal(a.db, "sigB", "20260105", "20260106", "510300")
    r = _run_buy(a, "20260106")
    assert r["fills"] == 1 and r["duplicate_skipped"] == 1, r
    assert _rows(a.db, "SELECT * FROM sim_trade_order WHERE signal_id='sigB'") == []


def test_provisional_other_signal_counts_toward_cap(tmp_path):
    """② 其他信号尚未 settle 的 provisional 按「已买入」计入上限(防 settle 延迟漏计)。

    不跑 settle:A/B 均为 provisional;第三笔仍应按累计 2 万被挡(本实现口径,设计文档边界④⑤)。
    """
    a = _make_env(tmp_path)
    for sid, sig_date, exec_date in (("sigA", "20260105", "20260106"),
                                     ("sigB", "20260106", "20260107"),
                                     ("sigC", "20260107", "20260108")):
        _insert_signal(a.db, sid, sig_date, exec_date, "510300")
    assert _run_buy(a, "20260106")["fills"] == 1
    assert _run_buy(a, "20260107")["fills"] == 1
    r = _run_buy(a, "20260108")
    assert r["fills"] == 0 and r["duplicate_skipped"] == 1, r
    ev = _rows(a.db, "SELECT * FROM sim_trade_event"
                     " WHERE event_type='buy_skipped_duplicate_position'")
    assert json.loads(ev[0]["payload"])["held_amount"] == 20000.0


def test_same_signal_rerun_not_dup_skipped(tmp_path):
    """① 同 signal 重跑不被误判:首次 provisional,同日重跑仍走幂等/supersede(不 skip 成重复建仓)。"""
    a = _make_env(tmp_path)
    _insert_signal(a.db, "sigA", "20260105", "20260106", "510300")
    r1 = _run_buy(a, "20260106")
    assert r1["fills"] == 1, r1
    # 同日同价重跑: fill 幂等(不新增), 零 duplicate_position
    r2 = _run_buy(a, "20260106")
    assert r2["fills"] == 0 and r2["duplicate_skipped"] == 0, r2
    assert _rows(a.db, "SELECT * FROM sim_trade_trigger WHERE signal_id='sigA'"
                       " AND reason='duplicate_position'") == []
    # settle 复核转 confirmed 后重跑 buy_fill: 走 already_confirmed, 仍不是 duplicate
    a.date = "20260106"
    a.prices_json = None
    s1 = trig.run_settle(a)
    assert s1["buy_confirmed"] == 1 and s1["duplicate_skipped"] == 0, s1
    r3 = _run_buy(a, "20260106")
    assert r3["confirmed_existing"] == 1 and r3["duplicate_skipped"] == 0, r3


def test_no_position_normal_buy(tmp_path):
    """③ 无持仓 → 正常买入。"""
    a = _make_env(tmp_path)
    _insert_signal(a.db, "sigA", "20260105", "20260106", "510300")
    r = _run_buy(a, "20260106")
    assert r["fills"] == 1 and r["duplicate_skipped"] == 0, r
    assert len(_rows(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")) == 1


def test_zero_position_single_buy_exceeds_cap_blocked(tmp_path):
    """#458 复审 P1-1:零持仓 + 单笔 3 万 > cap → 也拦(held(0)+incoming 同式判定,
    不因「无其他未平仓持仓」短路放行,与 exec_risk.check_no_open_position 对齐)。"""
    a = _make_env(tmp_path)
    _insert_signal(a.db, "sigX", "20260105", "20260106", "510300", amount=30000)
    r = _run_buy(a, "20260106")
    assert r["fills"] == 0 and r["duplicate_skipped"] == 1, r
    # 信号从未下单/成交
    assert _rows(a.db, "SELECT * FROM sim_trade_order WHERE signal_id='sigX'") == []
    assert _rows(a.db, "SELECT f.* FROM sim_trade_fill f JOIN sim_trade_order o"
                       " ON o.order_id=f.order_id WHERE o.signal_id='sigX'") == []
    ev = _rows(a.db, "SELECT * FROM sim_trade_event"
                     " WHERE event_type='buy_skipped_duplicate_position'")
    assert len(ev) == 1, ev
    payload = json.loads(ev[0]["payload"])
    assert payload["blocked_by_signal_id"] is None, payload
    assert payload["held_amount"] == 0.0 and payload["incoming"] == 30000.0, payload
    assert payload["cap"] == 20000.0, payload


def test_zero_position_single_buy_within_cap_allowed(tmp_path):
    """P1-1 对照面:零持仓 + 单笔 1.5 万 ≤ cap → 放行(超过才跳过)。"""
    a = _make_env(tmp_path)
    _insert_signal(a.db, "sigY", "20260105", "20260106", "510300", amount=15000)
    r = _run_buy(a, "20260106")
    assert r["fills"] == 1 and r["duplicate_skipped"] == 0, r


def test_different_etf_unaffected(tmp_path):
    """④ 不同 ETF 各自独立:510300 有持仓不影响 510500 正常买入。"""
    a = _make_env(tmp_path)
    _insert_signal(a.db, "sigA", "20260105", "20260106", "510300")
    _insert_signal(a.db, "sigC", "20260106", "20260107", "510500")
    _run_buy(a, "20260106")  # 510300 建仓
    r = _run_buy(a, "20260107")  # 510500 同日新买
    assert r["fills"] == 1 and r["duplicate_skipped"] == 0, r
    assert len(_rows(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")) == 2


# --------------------------------------------------------------- ⑤ catchup 同守
def test_catchup_backfill_signal_also_guarded(tmp_path):
    """⑤ #411 回填追补建出的 backfill signal, 同 ETF 累计已 2 万 → 也 skip。

    先建满 2 万(两笔 confirmed),再让 catchup 追补第三笔,验证上限口径同守
    (旧口径在只持 1 万时也会 skip;新口径只在超 2 万时 skip,见主用例)。
    """
    a = _make_env(tmp_path, date="20260108")
    _insert_signal(a.db, "sigA", "20260105", "20260106", "510300")
    _insert_signal(a.db, "sigB", "20260106", "20260107", "510300")
    _run_buy(a, "20260106")
    _settle(a, "20260106")
    _run_buy(a, "20260107")
    _settle(a, "20260107")  # 累计 2 万 confirmed
    # 回填行 buy_date == 今天(窗内), 触发 catchup 建 backfill signal(exec_date=20260108)
    steps = [{"date": "20260108", "etf_code": "510300", "etf_name": "ETF510300",
              "amount": 10000, "shares_planned": 2500, "order_price": 4.0,
              "signal": "buy_aux", "track_score": 70.0, "seq": 1, "action": "buy",
              "backfilled": True, "status": "pending"}]
    (Path(a.data_dir) / "auto_trade_steps.json").write_text(
        json.dumps({"schema_version": "v1", "steps": steps}, ensure_ascii=False),
        encoding="utf-8")
    r = _run_buy(a, "20260108")
    assert r["catchup_inserted"] == 1, r
    assert r["duplicate_skipped"] == 1, r
    # backfill signal 建立但未被买入
    bf = _rows(a.db, "SELECT * FROM sim_trade_signal WHERE source='backfill'")
    assert len(bf) == 1, bf
    assert _rows(a.db, "SELECT * FROM sim_trade_order WHERE signal_id=?", (bf[0]["signal_id"],)) == []
    assert _rows(a.db, "SELECT * FROM sim_trade_trigger WHERE signal_id=?"
                       " AND reason='duplicate_position'", (bf[0]["signal_id"],)), "缺 skip 触发器"


# --------------------------------------------------------------- ⑥ settle 1a 同守 + 终态
def test_settle_backfill_guarded_and_terminal(tmp_path):
    """⑥ settle 漏跑补写同守: 三笔同 ETF 全漏跑 → 补到累计 2 万为止,第三笔 skip; 再跑不回补。"""
    a = _make_env(tmp_path, date="20260108")
    _insert_signal(a.db, "sigA", "20260105", "20260106", "510300")
    _insert_signal(a.db, "sigB", "20260106", "20260107", "510300")  # 同 ETF 漏跑, 无成交
    _insert_signal(a.db, "sigC", "20260107", "20260108", "510300")  # 第三笔, 超 2 万
    # settle 20260108: 1a 按 exec_date 先后补 A(1 万)、B(累计 2 万),C 超上限 ⇒ duplicate skip
    s = trig.run_settle(a)
    assert s["buy_backfilled"] == 2 and s["duplicate_skipped"] == 1, s
    assert _rows(a.db, "SELECT * FROM sim_trade_order WHERE signal_id='sigC'") == []
    assert _rows(a.db, "SELECT * FROM sim_trade_trigger WHERE signal_id='sigC'"
                       " AND reason='duplicate_position'"), "缺 settle 侧 skip 触发器"
    ev = _rows(a.db, "SELECT * FROM sim_trade_event"
                     " WHERE event_type='buy_skipped_duplicate_position'")
    payload = json.loads(ev[0]["payload"])
    assert payload["held_amount"] == 20000.0 and payload["incoming"] == 10000.0, payload
    # 再跑一次 settle:C 因已有 duplicate_position 跳过触发器被终态排除,不重复处理、不回补
    s2 = trig.run_settle(a)
    assert s2["duplicate_skipped"] == 0 and s2["buy_backfilled"] == 0, s2
    assert _rows(a.db, "SELECT * FROM sim_trade_order WHERE signal_id='sigC'") == []


# --------------------------------------------------------------- ⑦ D1-D3 硬机检
def _seed_clean(db_path: str) -> None:
    now = db.now_iso()
    con = db.init_db(db_path)
    try:
        db.insert_or_ignore(con, "sim_trade_signal", {
            "signal_id": "sigA", "signal_date": "20260105", "exec_date": "20260106",
            "sell_due_date": "20260119", "index_id": "510300", "etf_code": "510300",
            "signal": "buy", "source": "log", "frozen_at": now,
            "trigger_source": "nextday_plan.json", "created_at": now})
        db.insert_or_ignore(con, "sim_trade_order", {
            "order_id": "ordA", "signal_id": "sigA", "side": "buy", "action": "open",
            "etf_code": "510300", "intended_at": "09:30", "triggered_at": now,
            "trigger_source": "test", "created_at": now})
        db.insert_or_ignore(con, "sim_trade_fill", {
            "fill_id": "fillA", "order_id": "ordA", "side": "buy", "fill_date": "20260106",
            "price_kind": "open", "price_raw": 4.0, "status": "confirmed",
            "source": "test", "created_at": now})
        con.commit()
    finally:
        con.close()


def _dup_fails(db_path: str) -> list[str]:
    con = db.connect(db_path)
    try:
        return gate.check_no_duplicate_buys(con)
    finally:
        con.close()


def test_d_checks_clean_zero(tmp_path):
    """⑦ 干净库 D1-D3 全 0。"""
    p = str(tmp_path / "sim.db")
    _seed_clean(p)
    assert _dup_fails(p) == []


def test_d1_same_day_same_etf_two_buys_fails(tmp_path):
    """⑦ D1 同日同 ETF 两笔有效买入(不同 order)→ FAIL。"""
    p = str(tmp_path / "sim.db")
    _seed_clean(p)
    now = db.now_iso()
    con = db.connect(p)
    try:
        db.insert_or_ignore(con, "sim_trade_signal", {
            "signal_id": "sigB", "signal_date": "20260106", "exec_date": "20260107",
            "sell_due_date": "20260120", "index_id": "510300", "etf_code": "510300",
            "signal": "buy", "source": "log", "frozen_at": now,
            "trigger_source": "nextday_plan.json", "created_at": now})
        db.insert_or_ignore(con, "sim_trade_order", {
            "order_id": "ordB", "signal_id": "sigB", "side": "buy", "action": "open",
            "etf_code": "510300", "intended_at": "09:30", "triggered_at": now,
            "trigger_source": "test", "created_at": now})
        # 两笔本都是 510300 的买入, 但故意把 fill_date 都写成 20260106(同日买两次)
        db.insert_or_ignore(con, "sim_trade_fill", {
            "fill_id": "fillB", "order_id": "ordB", "side": "buy", "fill_date": "20260106",
            "price_kind": "open", "price_raw": 4.0, "status": "confirmed",
            "source": "test", "created_at": now})
        con.commit()
    finally:
        con.close()
    fails = _dup_fails(p)
    assert any(f.startswith("D1") for f in fails), fails


def test_d2_same_exec_date_same_etf_two_signals_fails(tmp_path):
    """⑦ D2 同 exec_date 同 ETF 两条有效 signal → FAIL。"""
    p = str(tmp_path / "sim.db")
    _seed_clean(p)
    now = db.now_iso()
    con = db.connect(p)
    try:
        db.insert_or_ignore(con, "sim_trade_signal", {
            "signal_id": "sigDup", "signal_date": "20260105", "exec_date": "20260106",
            "sell_due_date": "20260119", "index_id": "510300", "etf_code": "510300",
            "signal": "buy_aux", "source": "backfill", "frozen_at": now,
            "trigger_source": "backfill_catchup", "created_at": now})
        con.commit()
    finally:
        con.close()
    fails = _dup_fails(p)
    assert any(f.startswith("D2") for f in fails), fails


def test_d3_one_order_two_effective_buys_fails(tmp_path):
    """⑦ D3 同一 order 两笔有效买入(未被 supersede)→ FAIL。"""
    p = str(tmp_path / "sim.db")
    _seed_clean(p)
    now = db.now_iso()
    con = db.connect(p)
    try:
        db.insert_or_ignore(con, "sim_trade_fill", {
            "fill_id": "fillA2", "order_id": "ordA", "side": "buy", "fill_date": "20260106",
            "price_kind": "open", "price_raw": 4.01, "status": "provisional",
            "source": "test", "created_at": now})
        con.commit()
    finally:
        con.close()
    fails = _dup_fails(p)
    assert any(f.startswith("D3") for f in fails), fails


def test_catchup_two_backfill_days_same_etf_no_d2_collision(tmp_path):
    """⑤+⑦ catchup 同标的在 {今天, 前一交易日} 各有回填行 → 只建 1 条 exec_date=今天的 signal,
    不制造 D2(同 exec_date 同 ETF 多条有效 signal);幂等 4 从写入点根治。"""
    a = _make_env(tmp_path, date="20260107")
    steps = [
        {"date": "20260106", "etf_code": "510300", "amount": 10000, "shares_planned": 2500,
         "order_price": 4.0, "signal": "buy_aux", "track_score": 70.0, "seq": 1,
         "action": "buy", "backfilled": True, "status": "pending"},
        {"date": "20260107", "etf_code": "510300", "amount": 10000, "shares_planned": 2500,
         "order_price": 4.0, "signal": "buy_aux", "track_score": 70.0, "seq": 1,
         "action": "buy", "backfilled": True, "status": "pending"},
    ]
    (Path(a.data_dir) / "auto_trade_steps.json").write_text(
        json.dumps({"schema_version": "v1", "steps": steps}, ensure_ascii=False),
        encoding="utf-8")
    r = _run_buy(a, "20260107")
    assert r["catchup_inserted"] == 1, r
    assert r["catchup_already"] >= 1, r
    sigs = _rows(a.db, "SELECT * FROM v_sim_signal_effective WHERE exec_date='20260107'"
                       " AND etf_code='510300'")
    assert len(sigs) == 1, sigs
    # D2 恒 0(闸门不会因 catchup 制造同 exec_date 同 ETF 两条 signal)
    assert _dup_fails(a.db) == [], _dup_fails(a.db)


def test_gate_exit1_on_dirty_d1(tmp_path):
    """⑦ 闸门整链: 脏 D1 → check_sim_trade_trigger_consistency.run pass=False + main() 返回 1。"""
    p = str(tmp_path / "sim.db")
    _seed_clean(p)
    now = db.now_iso()
    con = db.connect(p)
    try:
        db.insert_or_ignore(con, "sim_trade_signal", {
            "signal_id": "sigB", "signal_date": "20260106", "exec_date": "20260107",
            "sell_due_date": "20260120", "index_id": "510300", "etf_code": "510300",
            "signal": "buy", "source": "log", "frozen_at": now,
            "trigger_source": "nextday_plan.json", "created_at": now})
        db.insert_or_ignore(con, "sim_trade_order", {
            "order_id": "ordB", "signal_id": "sigB", "side": "buy", "action": "open",
            "etf_code": "510300", "intended_at": "09:30", "triggered_at": now,
            "trigger_source": "test", "created_at": now})
        db.insert_or_ignore(con, "sim_trade_fill", {
            "fill_id": "fillB", "order_id": "ordB", "side": "buy", "fill_date": "20260106",
            "price_kind": "open", "price_raw": 4.0, "status": "confirmed",
            "source": "test", "created_at": now})
        con.commit()
    finally:
        con.close()
    # main 走 run(); 缺 jsonl 镜像/引用等会另有失败, 这里只断言 D1 出现在 failures 且退出码 1
    rc = gate.main(["--db", p, "--log-dir", str(tmp_path / "logs")])
    assert rc == 1
    out = gate.run(p, tmp_path / "logs")
    assert out["pass"] is False
    assert any(f.startswith("D1") for f in out["failures"]), out["failures"]
