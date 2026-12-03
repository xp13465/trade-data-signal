# -*- coding: utf-8 -*-
"""批 6 G3:K>1 扩展(--k / 多标的 signal·fill / supersede 按档,互不顶替)。

红线:全部 tmp_path + MockBroker 默认 mock;不发外网、不下真实单、不发通知、不写生产库。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import nextday_plan_generator as gen  # noqa: E402
import sim_trade_trigger as trig  # noqa: E402

DATES = ["20260105", "20260106", "20260107", "20260108", "20260109",
         "20260112", "20260113", "20260114", "20260115", "20260116",
         "20260119", "20260120", "20260121", "20260122", "20260123"]


def _item(code, rank, cap=2, prev=4.0, name="ETF"):
    return {"etf_code": code, "etf_name": name, "prev_close": prev, "amount": 10000,
            "signal": "buy", "track_score": 90.0 - rank, "signal_date": "20260105",
            "buy_date": "20260106", "k_cap": cap, "k_rank": rank}


def _env(tmp_path: Path, plan_items, prices, etf_rows):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "nextday_plan.json").write_text(json.dumps({
        "date": "20260105", "plan": plan_items,
    }, ensure_ascii=False), encoding="utf-8")
    (data / "trade_dates.txt").write_text("\n".join(DATES) + "\n", encoding="utf-8")
    prices_path = data / "prices_buy.json"
    prices_path.write_text(json.dumps(prices), encoding="utf-8")
    etf_db = tmp_path / "etf.db"
    con = sqlite3.connect(etf_db)
    con.execute("CREATE TABLE etf_daily (etf_code TEXT, etf_name TEXT, date TEXT, open REAL,"
                " close REAL, accum_nav REAL, PRIMARY KEY(etf_code, date))")
    con.executemany("INSERT INTO etf_daily VALUES (?,?,?,?,?,?)", etf_rows)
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
    ), prices_path


def _q(db_path, sql, params=()):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def test_k2_two_targets_two_signals_and_fills_no_mutual_supersede(tmp_path):
    a, prices_path = _env(
        tmp_path,
        [_item("510300", 1), _item("159915", 2, prev=2.5)],
        {"510300": 4.02, "159915": 2.52},
        [("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
         ("510300", "沪深300ETF", "20260106", 4.02, 4.05, 4.05),
         ("159915", "创业板ETF", "20260105", 2.48, 2.50, 2.50),
         ("159915", "创业板ETF", "20260106", 2.52, 2.55, 2.55)],
    )
    s1 = trig.run_signal(a)
    assert (s1["inserted"], s1["superseded"]) == (2, 0), s1
    rows = _q(a.db, "SELECT * FROM v_sim_signal_effective WHERE exec_date='20260106'"
                    " ORDER BY k_rank")
    assert [(r["etf_code"], r["k_rank"], r["k_cap"]) for r in rows] == \
        [("510300", 1, 2), ("159915", 2, 2)]

    # 重跑同一计划:两条都幂等忽略,不 supersede。
    s2 = trig.run_signal(a)
    assert (s2["inserted"], s2["ignored"], s2["superseded"]) == (0, 2, 0), s2
    assert len(_q(a.db, "SELECT * FROM v_sim_signal_effective WHERE exec_date='20260106'")) == 2

    a.date, a.prices_json = "20260106", str(prices_path)
    f = trig.run_buy_fill(a)
    assert f["fills"] == 2, f
    fills = _q(a.db, "SELECT * FROM sim_trade_fill WHERE side='buy'")
    assert len(fills) == 2
    assert {r["price_raw"] for r in fills} == {4.02, 2.52}


def test_k2_plan_change_only_supersedes_same_rank(tmp_path):
    a, _ = _env(
        tmp_path,
        [_item("510300", 1), _item("159915", 2, prev=2.5)],
        {"510300": 4.02, "159915": 2.52},
        [("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
         ("159915", "创业板ETF", "20260105", 2.48, 2.50, 2.50)],
    )
    trig.run_signal(a)
    # 只改第 1 档的 plan 参数 → 只顶掉第 1 档旧行,不影响第 2 档。
    plan = json.loads(Path(a.plan_json).read_text(encoding="utf-8"))
    plan["plan"][0]["prev_close"] = 3.99
    Path(a.plan_json).write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    s = trig.run_signal(a)
    assert (s["inserted"], s["ignored"], s["superseded"]) == (1, 1, 1), s
    rows = _q(a.db, "SELECT * FROM v_sim_signal_effective WHERE exec_date='20260106'"
                    " ORDER BY k_rank")
    assert [(r["etf_code"], r["k_rank"]) for r in rows] == [("510300", 1), ("159915", 2)]
    assert rows[0]["plan_prev_close"] == pytest.approx(3.99)


def test_k1_default_behavior_unchanged_and_plan_change_still_supersedes(tmp_path):
    a, _ = _env(
        tmp_path,
        [_item("510300", 1, cap=1)],
        {"510300": 4.02},
        [("510300", "沪深300ETF", "20260105", 3.98, 4.00, 4.00),
         ("159915", "创业板ETF", "20260105", 2.48, 2.50, 2.50)],
    )
    s1 = trig.run_signal(a)
    assert (s1["inserted"], s1["superseded"]) == (1, 0), s1
    s2 = trig.run_signal(a)
    assert (s2["inserted"], s2["ignored"], s2["superseded"]) == (0, 1, 0), s2
    # 计划换标(K=1):旧行为仍是「同 exec_date 新行顶掉旧行」,有效行只剩新的那条。
    plan = json.loads(Path(a.plan_json).read_text(encoding="utf-8"))
    plan["plan"] = [_item("159915", 1, cap=1, prev=2.5)]
    Path(a.plan_json).write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    s3 = trig.run_signal(a)
    assert (s3["inserted"], s3["superseded"]) == (1, 1), s3
    rows = _q(a.db, "SELECT * FROM v_sim_signal_effective WHERE exec_date='20260106'")
    assert [r["etf_code"] for r in rows] == ["159915"]
    assert rows[0]["k_cap"] == 1 and rows[0]["k_rank"] == 1


def test_generator_k2_outputs_two_ranked_items_and_k1_stays_byte_shape(monkeypatch, tmp_path):
    def _cand(code, ts, name):
        return {"index_id": "idx_" + code, "signal": "buy", "_bt_in_universe": True,
                "_rating": "high",
                "_top1": {"code": code, "name": name, "track_score": ts,
                          "track_tier": None, "_bk_ts": None}}

    monkeypatch.setattr(gen, "_signal_candidates",
                        lambda *a, **k: [_cand("510300", 90.0, "沪深300ETF"),
                                         _cand("159915", 80.0, "创业板ETF")])
    monkeypatch.setattr(gen, "_ai_fade_hit", lambda *a, **k: False)
    monkeypatch.setattr(gen, "_next_trading_day", lambda dates, t: "20260106")
    monkeypatch.setattr(gen, "_prev_close",
                        lambda db, code, t: (t, 4.0 if code == "510300" else 2.5))
    monkeypatch.setattr(gen, "_next_open", lambda db, code, t: None)
    s06 = SimpleNamespace(filters_for_date=lambda t: {})
    base = dict(conn=None, cfg=None, db_path=tmp_path / "etf.db",
                trade_dates=["20260105", "20260106"], T="20260105",
                freeze=None, sig_stats=None, s06=s06)

    plan2 = gen._build_plan_for_day(k=2, **base)
    assert [(p["etf_code"], p["k_rank"], p["k_cap"]) for p in plan2] == \
        [("510300", 1, 2), ("159915", 2, 2)]

    plan1 = gen._build_plan_for_day(k=1, **base)
    assert len(plan1) == 1 and plan1[0]["etf_code"] == "510300"
    assert "k_cap" not in plan1[0] and "k_rank" not in plan1[0]  # K=1 计划字段逐字不变


def test_generator_k2_dedupes_same_etf_from_different_indices(monkeypatch, tmp_path):
    """F1(批 6 审查): 同一 ETF 被两个 index 同时选中(真实冻结表 161/4384 日有此情形)。

    K>1 生成器必须按 etf_code 去重: 同标的只保留排序最优一档, 空位由后续不同标的递补,
    否则计划两档同 etf 会被 trigger 的 K>1 supersede 互顶 → 计划/账本静默不一致。
    """
    def _cand(index_id, code, ts):
        return {"index_id": index_id, "signal": "buy", "_bt_in_universe": True,
                "_rating": "high",
                "_top1": {"code": code, "name": code, "track_score": ts,
                          "track_tier": None, "_bk_ts": None}}

    monkeypatch.setattr(gen, "_signal_candidates",
                        lambda *a, **k: [_cand("thsc_301085", "512480", 99.0),
                                         _cand("thsc_308700", "512480", 97.5),
                                         _cand("idx_510300", "510300", 90.0)])
    monkeypatch.setattr(gen, "_ai_fade_hit", lambda *a, **k: False)
    monkeypatch.setattr(gen, "_next_trading_day", lambda dates, t: "20260106")
    monkeypatch.setattr(gen, "_prev_close",
                        lambda db, code, t: (t, 4.0 if code == "510300" else 2.5))
    monkeypatch.setattr(gen, "_next_open", lambda db, code, t: None)
    s06 = SimpleNamespace(filters_for_date=lambda t: {})
    base = dict(conn=None, cfg=None, db_path=tmp_path / "etf.db",
                trade_dates=["20260105", "20260106"], T="20260105",
                freeze=None, sig_stats=None, s06=s06)

    plan2 = gen._build_plan_for_day(k=2, **base)
    assert [(p["etf_code"], p["k_rank"], p["k_cap"]) for p in plan2] == \
        [("512480", 1, 2), ("510300", 2, 2)], plan2
    codes = [p["etf_code"] for p in plan2]
    assert len(codes) == len(set(codes)), f"K>1 计划仍有重复 ETF: {codes}"

    # K=1 回归: 仍取排序最优的一档, 输出字段形状不变。
    plan1 = gen._build_plan_for_day(k=1, **base)
    assert [p["etf_code"] for p in plan1] == ["512480"]
    assert "k_cap" not in plan1[0] and "k_rank" not in plan1[0]


def test_generator_k2_dedup_may_yield_fewer_than_k(tmp_path, monkeypatch):
    """同 ETF 去重后无其他候选可递补 → 计划条目数 < K(不伪造重复标的凑数)。"""
    def _cand(index_id, code, ts):
        return {"index_id": index_id, "signal": "buy", "_bt_in_universe": True,
                "_rating": "high",
                "_top1": {"code": code, "name": code, "track_score": ts,
                          "track_tier": None, "_bk_ts": None}}

    monkeypatch.setattr(gen, "_signal_candidates",
                        lambda *a, **k: [_cand("i1", "512480", 99.0),
                                         _cand("i2", "512480", 98.0)])
    monkeypatch.setattr(gen, "_ai_fade_hit", lambda *a, **k: False)
    monkeypatch.setattr(gen, "_next_trading_day", lambda dates, t: "20260106")
    monkeypatch.setattr(gen, "_prev_close", lambda db, code, t: (t, 2.5))
    monkeypatch.setattr(gen, "_next_open", lambda db, code, t: None)
    s06 = SimpleNamespace(filters_for_date=lambda t: {})
    plan2 = gen._build_plan_for_day(
        conn=None, cfg=None, db_path=tmp_path / "etf.db",
        trade_dates=["20260105", "20260106"], T="20260105",
        freeze=None, sig_stats=None, s06=s06, k=2)
    assert [(p["etf_code"], p["k_rank"]) for p in plan2] == [("512480", 1)]


def test_generator_invalid_k_exits_2(monkeypatch):
    # --dry-run 使操作跟踪保持 live=False(不留半开 token);argparse 校验先于任何数据访问。
    monkeypatch.setattr(sys, "argv", ["nextday_plan_generator.py", "--k", "0",
                                      "--date", "20260105", "--dry-run"])
    with pytest.raises(SystemExit) as exc:
        gen.main()
    assert exc.value.code == 2