# -*- coding: utf-8 -*-
"""批 4a G13:模拟交易账本 ↔ 券商回报次日对账(nextday_reconcile)。

覆盖(12 类):正常 matched / 部分成交 / 乱序聚合 / 缺回报 block / dry-run 零写 /
导出过滤 / 触发器一致性闸门 / 幂等 / legacy+second_source+no_broker_call 跳过 /
real 历史日期拒绝 / supersede 链收敛(F4 异价重跑不误判) / 账本歧义判 mismatch /
券商异常 exit 2 干净报文 / 持仓对账(mock 跳过声明 + real 保护)/ dry-run 强制告警打桩 / 新增 CLI 参数。

红线:全部 tmp_path + MockBroker;不发外网、不下真实单、不发通知。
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

import sim_trade_db as db  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402
import export_sim_trade as export_mod  # noqa: E402
import nextday_reconcile as rec  # noqa: E402
import check_sim_trade_trigger_consistency as consistency  # noqa: E402

DATES = ["20260105", "20260106", "20260107", "20260108", "20260109",
         "20260112", "20260113", "20260114", "20260115", "20260116",
         "20260119", "20260120", "20260121", "20260122", "20260123"]


def _env(tmp_path: Path) -> Namespace:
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
    (data / "prices_buy2.json").write_text(json.dumps({"510300": 4.05}), encoding="utf-8")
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
        dry_run=False, force=True, stage="signal", executor="mock", scenario="low_open",
        mock_state=None, notify_dry_run=False,
    )


def _q(db_path, sql, params=()):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _prep(tmp_path: Path) -> Namespace:
    """跑 signal+buy_fill(mock low_open),账本落 1 笔 realtime 成交 + mock 账户 1 笔成交。"""
    a = _env(tmp_path)
    trig.run_signal(a)
    a.date, a.prices_json = "20260106", str(Path(a.data_dir) / "prices_buy.json")
    stats = trig.run_buy_fill(a)
    assert stats["fills"] == 1, stats
    return a


def _rec_args(a: Namespace, **kw) -> Namespace:
    base = dict(date="20260106", db=a.db, log_dir=a.log_dir, executor="mock",
                scenario="low_open", mock_state=None, notify_dry_run=True,
                dry_run=False, force=True)
    base.update(kw)
    return Namespace(**base)


def _state_path(a: Namespace) -> Path:
    return Path(str(a.db) + ".mock_broker.json")


def _edit_state(a: Namespace, fn) -> None:
    st = json.loads(_state_path(a).read_text(encoding="utf-8"))
    fn(st)
    _state_path(a).write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def _trigger_count(db_path, stage="reconcile"):
    return _q(db_path, "SELECT COUNT(*) AS n FROM sim_trade_trigger WHERE stage=?",
              (stage,))[0]["n"]


# ---------------------------------------------------------------------------
# 1) 正常:matched
# ---------------------------------------------------------------------------
def test_matched_writes_reconcile_trigger_fill_id_null(tmp_path):
    a = _prep(tmp_path)
    stats = rec.reconcile(_rec_args(a))
    assert (stats["matched"], stats["mismatch"]) == (1, 0), stats
    assert stats["triggers"] == 1

    row = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE stage='reconcile'")[0]
    assert row["status"] == "filled" and row["reconcile_status"] == "matched"
    assert row["reason"] == "reconcile_matched"
    assert row["fill_id"] is None, "reconcile 行 fill_id 必须 NULL(否则撞双向闸门)"
    assert row["signal_id"] and row["order_id"]
    # 日报事件(order_id 必须为空)
    rep = _q(a.db, "SELECT * FROM sim_trade_event WHERE event_type='reconcile_report'")
    assert len(rep) == 1
    assert rep[0]["order_id"] is None
    payload = json.loads(rep[0]["payload"])
    assert payload["matched"] == 1 and payload["mismatch"] == 0


# ---------------------------------------------------------------------------
# 2) 部分成交(账本 2400 > 券商 1000)→ ledger_overfill block
# ---------------------------------------------------------------------------
def test_partial_fill_mismatch_ledger_overfill(tmp_path):
    a = _prep(tmp_path)

    def _shrink(st):
        for f in st["fills"]:
            f["amount"] = 1000

    _edit_state(a, _shrink)
    stats = rec.reconcile(_rec_args(a))
    assert stats["mismatch"] == 1, stats
    assert stats["mismatch_classes"].get("ledger_overfill") == 1, stats
    row = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE stage='reconcile'")[0]
    assert row["status"] == "error" and row["reconcile_status"] == "mismatch"
    assert row["reason"] == "reconcile_mismatch" and "账本成交份额" in row["error_detail"]


# ---------------------------------------------------------------------------
# 3) 乱序回报:同一委托两笔成交(倒序)聚合后份额一致 → matched
# ---------------------------------------------------------------------------
def test_out_of_order_trades_aggregate_to_match(tmp_path):
    a = _prep(tmp_path)

    def _split(st):
        entrust = st["fills"][0]["entrust_no"]
        px = st["fills"][0]["price"]
        st["fills"] = [
            {"date": "20260106", "fill_id": "MF-B", "entrust_no": entrust,
             "security": "510300", "side": "buy", "price": px, "amount": 1400,
             "filled_at": "2026-01-06 09:30:05", "status": "filled"},
            {"date": "20260106", "fill_id": "MF-A", "entrust_no": entrust,
             "security": "510300", "side": "buy", "price": px, "amount": 1000,
             "filled_at": "2026-01-06 09:30:01", "status": "filled"},
        ]

    _edit_state(a, _split)
    stats = rec.reconcile(_rec_args(a))
    assert (stats["matched"], stats["mismatch"]) == (1, 0), stats


# ---------------------------------------------------------------------------
# 4) 缺回报:券商委托无成交明细但账本有成交 → broker_unfilled_ledger_filled
# ---------------------------------------------------------------------------
def test_missing_report_block(tmp_path):
    a = _prep(tmp_path)

    def _drop_trades(st):
        st["fills"] = []

    _edit_state(a, _drop_trades)
    stats = rec.reconcile(_rec_args(a))
    assert stats["mismatch"] == 1
    assert stats["mismatch_classes"].get("broker_unfilled_ledger_filled") == 1, stats


def test_broker_trade_missing_in_ledger(tmp_path):
    a = _prep(tmp_path)
    # 券商侧多出一笔账本没有的成交 → broker_trade_ledger_missing
    st = json.loads(_state_path(a).read_text(encoding="utf-8"))
    st["orders"].append({"date": "20260106", "entrust_no": "MB-EXTRA", "broker_order_id": "MB-EXTRA",
                         "security": "510500", "side": "buy", "price": 5.0, "amount": 100,
                         "filled_amount": 100, "filled_price": 5.0, "status": "filled",
                         "client_order_id": None, "created_at": "x", "updated_at": "x"})
    st["fills"].append({"date": "20260106", "fill_id": "MF-EXTRA", "entrust_no": "MB-EXTRA",
                        "security": "510500", "side": "buy", "price": 5.0, "amount": 100,
                        "filled_at": "x", "status": "filled"})
    _state_path(a).write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    stats = rec.reconcile(_rec_args(a))
    assert stats["mismatch_classes"].get("broker_trade_ledger_missing") == 1, stats
    # 账本那笔仍 matched
    assert stats["matched"] == 1


# ---------------------------------------------------------------------------
# 5) 价格偏离 block + warn 分级
# ---------------------------------------------------------------------------
def test_price_mismatch_and_warn(tmp_path):
    a = _prep(tmp_path)

    def _px(v):
        def _fn(st):
            st["fills"][0]["price"] = v
        return _fn

    _edit_state(a, _px(5.0))  # +24% → block
    s1 = rec.reconcile(_rec_args(a, date="20260106", dry_run=True))
    assert s1["mismatch_classes"].get("price_mismatch") == 1, s1

    _edit_state(a, _px(4.03))  # ~0.25% → warn(不 mismatch)
    s2 = rec.reconcile(_rec_args(a, date="20260106", dry_run=True))
    assert s2["warn"] == 1 and s2["mismatch"] == 0, s2


# ---------------------------------------------------------------------------
# 6) dry-run 零写
# ---------------------------------------------------------------------------
def test_dry_run_writes_nothing(tmp_path):
    a = _prep(tmp_path)
    before_t = _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_trigger")[0]["n"]
    before_e = _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_event")[0]["n"]
    stats = rec.reconcile(_rec_args(a, dry_run=True))
    assert stats["matched"] == 1 and stats["dry_run"] is True
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_trigger")[0]["n"] == before_t
    assert _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_event")[0]["n"] == before_e


# ---------------------------------------------------------------------------
# 7) 公开导出过滤:对账前后 build_payload 完全一致
# ---------------------------------------------------------------------------
def test_export_payload_unchanged_by_reconcile(tmp_path):
    a = _prep(tmp_path)
    p1 = export_mod.build_payload(a.db, str(tmp_path / "out1.json"), log_dir=a.log_dir)
    rec.reconcile(_rec_args(a))
    p2 = export_mod.build_payload(a.db, str(tmp_path / "out2.json"), log_dir=a.log_dir)
    for key in ("triggers", "trigger_meta", "trigger_stats", "trades", "trade_meta"):
        assert p1[key] == p2[key], f"{key} 被 reconcile 行污染"
    # reconcile 行确实写进了 DB(只是没进公开面)
    assert _trigger_count(a.db) == 1


# ---------------------------------------------------------------------------
# 8) 触发器一致性闸门 reconcile 后仍 PASS
# ---------------------------------------------------------------------------
def test_consistency_gate_passes_after_reconcile(tmp_path):
    a = _prep(tmp_path)
    rec.reconcile(_rec_args(a))
    out = consistency.run(a.db, a.log_dir)
    assert out["pass"], out


# ---------------------------------------------------------------------------
# 9) 幂等:同数据重跑不重复写 trigger / 日报事件
# ---------------------------------------------------------------------------
def test_idempotent_rerun(tmp_path):
    a = _prep(tmp_path)
    rec.reconcile(_rec_args(a))
    n1 = _trigger_count(a.db)
    e1 = _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_event WHERE event_type='reconcile_report'")[0]["n"]
    rec.reconcile(_rec_args(a))
    n2 = _trigger_count(a.db)
    e2 = _q(a.db, "SELECT COUNT(*) AS n FROM sim_trade_event WHERE event_type='reconcile_report'")[0]["n"]
    assert (n1, e1) == (n2, e2) == (1, 1)


# ---------------------------------------------------------------------------
# 10) legacy / second_source / no_broker_call 只计 skipped, 不判 mismatch
# ---------------------------------------------------------------------------
def _seed_fill(db_path, *, tag, source, executor, broker_ref, with_trigger):
    con = db.init_db(db_path)
    sig = db.stable_id("sig", tag)
    order = db.stable_id("ord", tag)
    fill = db.stable_id("fill", tag)
    now = db.now_iso()
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": sig, "signal_date": "20260106", "exec_date": "20260106",
        "sell_due_date": "20260116", "index_id": "IDX", "etf_code": "510300",
        "source": "log", "frozen_at": now, "trigger_source": "manual", "created_at": now})
    order_row = {"order_id": order, "signal_id": sig, "side": "buy", "action": "open",
                 "etf_code": "510300", "intended_at": now, "triggered_at": now,
                 "trigger_source": "sim_trade_trigger", "created_at": now}
    if broker_ref:
        order_row["broker_order_id"] = broker_ref
    db.insert_or_ignore(con, "sim_trade_order", order_row)
    trig_id = None
    if with_trigger:
        trig_id = db.trigger_id_for(stage="buy_fill", business_date="20260106", action="buy",
                                    signal_id=sig, order_id=order, attempt_key=fill,
                                    executor=executor)
        db.record_trigger(con, trigger_id=trig_id, stage="buy_fill", business_date="20260106",
                          action="buy", intended_at=now, triggered_at=now, finished_at=now,
                          status="filled", reason="buy_fill_ok", executor=executor,
                          signal_id=sig, order_id=order, fill_id=fill, etf_code="510300",
                          executor_order_id=broker_ref)
    db.insert_or_ignore(con, "sim_trade_fill", {
        "fill_id": fill, "order_id": order, "trigger_id": trig_id, "side": "buy",
        "fill_date": "20260106", "price_kind": "open", "price_raw": 4.0, "shares_real": 1000,
        "executor": executor, "source": source, "status": "confirmed", "created_at": now})
    con.commit()
    con.close()


def test_skipped_legacy_second_source_no_broker_call(tmp_path):
    a = _env(tmp_path)
    db.init_db(a.db).close()
    # legacy: 无 trigger 行(客户端接入前)
    _seed_fill(a.db, tag="legacy", source="realtime", executor="sim",
               broker_ref=None, with_trigger=False)
    # second_source: etf_daily
    _seed_fill(a.db, tag="second", source="etf_daily", executor="sim",
               broker_ref="MB-SECOND", with_trigger=True)
    # no_broker_call: 有 trigger 但没客户端单号
    _seed_fill(a.db, tag="nocall", source="realtime", executor="sim",
               broker_ref=None, with_trigger=True)
    # 空券商账户(新建 state 文件) ⇒ 无委托
    stats = rec.reconcile(_rec_args(a))
    assert stats["ledger_groups"] == 0
    # 三类 skipped 行不会产生成交侧 mismatch;种子成交在账本里是未平仓持仓,但 mock 模式
    # 跳过持仓全集比对(2026-12-05 方案 B)⇒ 不再报 position_mismatch 假 block。
    assert stats["mismatch_classes"] == {}, stats
    assert stats["positions_checked"] is None, stats
    assert stats["skipped"] == {"legacy": 1, "second_source": 1, "no_broker_call": 1,
                                "superseded": 0, "position_check_mock": 1}, stats


# ---------------------------------------------------------------------------
# 11) 账本歧义:同 (signal_id, side) 两条有效 realtime 成交 → mismatch(不 exit 2)
# ---------------------------------------------------------------------------
def test_duplicate_effective_fill_is_mismatch_not_exit(tmp_path):
    a = _prep(tmp_path)
    con = db.init_db(a.db)
    try:
        fill = dict(con.execute("SELECT * FROM sim_trade_fill WHERE source='realtime'").fetchone())
    finally:
        con.close()
    con = db.init_db(a.db)
    try:
        dup = dict(fill)
        dup["fill_id"] = db.stable_id("dupfill")
        dup["supersedes_fill_id"] = None
        db.insert_or_ignore(con, "sim_trade_fill", dup)
        con.commit()
    finally:
        con.close()
    stats = rec.reconcile(_rec_args(a))
    assert stats["mismatch_classes"].get("ledger_duplicate_fill") == 1, stats
    assert stats["effective_fills"] == 2, stats
    row = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE stage='reconcile'"
                   " AND reconcile_status='mismatch'")[0]
    assert "有效" in row["error_detail"] and "realtime" in row["error_detail"]


# ---------------------------------------------------------------------------
# 11b) 生产同路径:F4 同日异价重跑(buy_fill 改价)后 supersede 链收敛,对账照常跑
# ---------------------------------------------------------------------------
def test_f4_price_rework_converges_and_reconciles(tmp_path):
    a = _prep(tmp_path)
    a.prices_json = str(Path(a.data_dir) / "prices_buy2.json")
    second = trig.run_buy_fill(a)
    assert second["superseded"] == 1, second

    stats = rec.reconcile(_rec_args(a))
    # 旧 provisional 只计 skipped.superseded,不当作第二条有效成交 ⇒ 不再 exit 2。
    assert stats["skipped"].get("superseded") == 1, stats
    assert stats["effective_fills"] == 1, stats
    assert stats["matched"] == 1, stats
    # 券商侧旧委托(第一次改价前的真实成交)在账本已无有效成交 → mismatch(不猜)。
    assert stats["mismatch_classes"].get("broker_trade_ledger_missing") == 1, stats
    row = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE stage='reconcile'"
                   " AND reconcile_status='matched'")[0]
    assert row["fill_id"] is None


# ---------------------------------------------------------------------------
# 11c) 券商异常 → CLI exit 2 干净报文(不 traceback)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("corrupt", ["state_json", "missing_fill_id"])
def test_broker_error_exit_2_clean_message(tmp_path, capsys, corrupt):
    a = _prep(tmp_path)
    if corrupt == "state_json":
        _state_path(a).write_text("{broken json", encoding="utf-8")
    else:
        def _blank(st):
            st["fills"][0]["fill_id"] = ""
        _edit_state(a, _blank)
    rc = rec.main(["--date", "20260106", "--db", a.db, "--log-dir", a.log_dir, "--force"])
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "FAIL" in err and "Traceback" not in err, err


# ---------------------------------------------------------------------------
# 11d) 持仓对账:mock/sim 跳过持仓全集比对(2026-12-05 方案 B);real 模式仍 block
# ---------------------------------------------------------------------------
def test_position_mismatch_blocks_mock_skipped(tmp_path):
    """mock 场景:mock 账户持仓 +100 股 → 不再 position_mismatch(mock 跳过持仓全集匹配)。

    生产根因回归锚:云上 2026-12-04 起 6 笔 etf_daily 第二来源买入(settle 补写,不经过
    mock 客户端)每晚恒 6 条 position_mismatch 假 block;方案 B 后 mock 持仓比对声明跳过。
    """
    a = _prep(tmp_path)

    def _bump(st):
        st["positions"]["510300"]["amount"] += 100

    _edit_state(a, _bump)
    stats = rec.reconcile(_rec_args(a))
    assert stats["mismatch"] == 0, stats
    assert stats["positions_checked"] is None, stats
    assert stats["skipped"].get("position_check_mock") == 1, stats
    assert "position_mismatch" not in stats["mismatch_classes"], stats
    # 订单级成交仍 matched(没把对账一起关掉)
    assert stats["matched"] == 1, stats


def test_mock_second_source_positions_not_blocked(tmp_path):
    """生产根因 1:1 复现:6 笔 etf_daily 未平仓买入 + 空 mock 账户 → mock 模式 0 mismatch。"""
    a = _env(tmp_path)
    db.init_db(a.db).close()
    for i in range(6):
        _seed_fill(a.db, tag=f"ss{i}", source="etf_daily", executor="sim",
                   broker_ref=f"MB-SS{i}", with_trigger=True)
    stats = rec.reconcile(_rec_args(a))  # 空 mock 账户(状态文件不存在 → 首建空持仓)
    assert stats["mismatch"] == 0, stats
    assert stats["mismatch_classes"] == {}, stats
    assert stats["positions_checked"] is None, stats
    assert stats["skipped"].get("position_check_mock") == 1, stats
    # 整体非 block:无 reconcile error 行写库
    assert _trigger_count(a.db) == 0, "mock 持仓全集比对跳过 ⇒ 不应写 reconcile 触发器行"
    assert not _q(a.db, "SELECT * FROM sim_trade_trigger WHERE status='error'")


def test_mock_order_level_gap_still_blocks(tmp_path):
    """mock 订单级缺口仍能抓:同一轮里持仓比对跳过 ≠ 订单对账关掉。"""
    a = _prep(tmp_path)
    _seed_fill(a.db, tag="ss-order", source="etf_daily", executor="sim",
               broker_ref="MB-SS-ORDER", with_trigger=True)

    def _shrink(st):
        st["fills"][0]["amount"] = 1000  # 账本成交 > 券商 1000 → ledger_overfill

    _edit_state(a, _shrink)
    stats = rec.reconcile(_rec_args(a))
    assert stats["mismatch_classes"] == {"ledger_overfill": 1}, stats
    assert stats["skipped"].get("position_check_mock") == 1, stats


def test_real_position_mismatch_blocks(tmp_path):
    """real 保护用例:--executor real + 注入打桩券商持仓少 1 股 → 仍 position_mismatch block。

    证明方案 B 只对 mock/sim 跳过;real 路径持仓全集比对逐行不变(live 持仓缺口不被掩盖)。
    """
    from types import SimpleNamespace

    a = _env(tmp_path)
    db.init_db(a.db).close()
    # 账本一笔 real-executor 未平仓买入(etf_daily 第二来源, 1000 股)
    _seed_fill(a.db, tag="realpos", source="etf_daily", executor="real",
               broker_ref="RB-REAL-1", with_trigger=True)

    class _FakeRealBroker:
        def today_entrusts(self):
            return []

        def today_trades(self):
            return []

        def positions(self):
            return [SimpleNamespace(security="510300", amount=900)]  # 少 100 股

    stats = rec.reconcile(_rec_args(a, executor="real"), broker=_FakeRealBroker())
    assert stats["positions_checked"] == 1, stats
    assert stats["mismatch_classes"].get("position_mismatch") == 1, stats
    assert stats["mismatch"] == 1, stats
    row = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE stage='reconcile'"
                   " AND reconcile_status='mismatch'")[0]
    assert row["status"] == "error" and row["reason"] == "reconcile_mismatch"
    assert "持仓不一致" in row["error_detail"] and "510300" in row["error_detail"]


# ---------------------------------------------------------------------------
# 11e) --dry-run 强制告警打桩:即使 EXEC_ALERTS_ENABLED=1 也不真发
# ---------------------------------------------------------------------------
def test_dry_run_forces_notify_dry_run(tmp_path, monkeypatch):
    a = _prep(tmp_path)

    def _shrink(st):
        st["fills"][0]["amount"] = 1000

    _edit_state(a, _shrink)
    calls = []
    monkeypatch.setattr(rec.exec_alerts, "send_event",
                        lambda kind, **kw: calls.append((kind, kw)) or {"skipped": True})
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    stats = rec.reconcile(_rec_args(a, dry_run=True, notify_dry_run=False))
    assert stats["mismatch"] >= 1
    assert calls and all(kw["dry_run"] is True for _kind, kw in calls), calls
    assert all(a_["skipped"] is True for a_ in stats["alerts"])


# ---------------------------------------------------------------------------
# 11f) 新增 CLI 参数:price-tolerance / include-legacy / steps-mode / report-json
# ---------------------------------------------------------------------------
def test_price_tolerance_cli_changes_block_threshold(tmp_path):
    a = _prep(tmp_path)

    def _px(st):
        st["fills"][0]["price"] = 4.06  # 约 +1%

    _edit_state(a, _px)
    s_block = rec.reconcile(_rec_args(a, dry_run=True))
    assert s_block["mismatch_classes"].get("price_mismatch") == 1, s_block
    s_warn = rec.reconcile(_rec_args(a, dry_run=True, price_tolerance=0.02))
    assert s_warn["warn"] == 1 and s_warn["mismatch"] == 0, s_warn


def test_include_legacy_flag_pairs_legacy_rows(tmp_path):
    a = _env(tmp_path)
    db.init_db(a.db).close()
    _seed_fill(a.db, tag="legacy", source="realtime", executor="sim",
               broker_ref=None, with_trigger=False)
    con = db.init_db(a.db)
    try:
        default = rec.collect_ledger(con, "20260106", "sim")
        legacy = rec.collect_ledger(con, "20260106", "sim", include_legacy=True)
    finally:
        con.close()
    assert default["skipped"]["legacy"] == 1 and not default["groups"]
    assert legacy["skipped"]["legacy"] == 0 and len(legacy["groups"]) == 1


def test_steps_mode_warn(tmp_path):
    a = _prep(tmp_path)
    steps = tmp_path / "steps.json"
    steps.write_text(json.dumps({"steps": [
        {"date": "20260106", "action": "buy", "etf_code": "510300", "status": "pending"},
    ]}, ensure_ascii=False), encoding="utf-8")
    stats = rec.reconcile(_rec_args(a, dry_run=True, steps_mode="warn",
                                    steps_file=str(steps)))
    assert stats["steps_warn"] == 1 and stats["mismatch"] == 0, stats
    row = _q(a.db, "SELECT * FROM sim_trade_trigger WHERE reason='reconcile_steps_warn'")
    assert not row, "dry-run 不写库"


def test_steps_mode_missing_file_is_info(tmp_path):
    a = _prep(tmp_path)
    stats = rec.reconcile(_rec_args(a, dry_run=True, steps_mode="warn",
                                    steps_file=str(tmp_path / "nope.json")))
    assert stats["skipped"].get("steps_missing") == 1, stats


def test_price_tolerance_out_of_range_rejected(tmp_path):
    a = _prep(tmp_path)
    for bad in ("0", "0.6", "-0.01"):
        rc = rec.main(["--date", "20260106", "--db", a.db, "--log-dir", a.log_dir,
                       "--dry-run", "--price-tolerance", bad])
        assert rc == 2, bad


def test_report_json_written_privately_and_static_site_rejected(tmp_path):
    a = _prep(tmp_path)
    out = tmp_path / "private" / "reconcile.json"
    rc = rec.main(["--date", "20260106", "--db", a.db, "--log-dir", a.log_dir,
                   "--dry-run", "--report-json", str(out)])
    assert rc == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["effective_fills"] == 1

    rc2 = rec.main(["--date", "20260106", "--db", a.db, "--log-dir", a.log_dir,
                    "--dry-run", "--report-json",
                    str(tmp_path / "static-site" / "data" / "leak.json")])
    assert rc2 == 2


# ---------------------------------------------------------------------------
# 12) real 历史日期拒绝 / 未配置 fail-closed(均不触网)
# ---------------------------------------------------------------------------
def test_real_historical_date_rejected(tmp_path):
    a = _prep(tmp_path)
    with pytest.raises(SystemExit) as exc:
        rec.build_broker(_rec_args(a, executor="real", date="20200101"))
    assert exc.value.code == 2


def test_real_unconfigured_fail_closed_today(tmp_path, monkeypatch):
    for key in ("EXECUTOR_BROKER_URL", "EXECUTOR_BROKER_TOKEN", "EXECUTOR_BROKER_ACCOUNT"):
        monkeypatch.delenv(key, raising=False)
    a = _prep(tmp_path)
    with pytest.raises(SystemExit) as exc:
        rec.build_broker(_rec_args(a, executor="real", date=rec._today_str()))
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# 13) 写模式抢不到锁 → exit 3
# ---------------------------------------------------------------------------
def test_reconcile_not_in_supersedes_chain(tmp_path):
    """对账行是旁路日志:previous_trigger_id 不能被 reconcile 行污染(supersedes 链只走状态机)。"""
    a = _prep(tmp_path)
    rec.reconcile(_rec_args(a))
    order_id = _q(a.db, "SELECT order_id FROM sim_trade_order WHERE side='buy'")[0]["order_id"]
    con = db.connect(a.db)
    try:
        prev = trig.previous_trigger_id(con, order_id=order_id)
        rec_ids = {r[0] for r in con.execute(
            "SELECT trigger_id FROM sim_trade_trigger WHERE stage='reconcile'").fetchall()}
    finally:
        con.close()
    assert prev and prev not in rec_ids, (prev, rec_ids)


def test_write_lock_conflict_exit_3(tmp_path):
    import sim_file_lock
    a = _prep(tmp_path)
    ok, handle = sim_file_lock.try_acquire(a.db)
    assert ok
    try:
        rc = rec.main(["--date", "20260106", "--db", a.db, "--log-dir", a.log_dir, "--force"])
    finally:
        sim_file_lock.release(handle)
    assert rc == 3