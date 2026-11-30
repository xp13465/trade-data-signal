"""FX 激活(2026-11-30, v1.1.22)回归: 契约版本 / 开关两态 / as-of / fail-closed / 信号恢复。

全部用临时 SQLite + 禁止外发; 不起真实采集/通知。
"""
import json
import socket
import sqlite3
import subprocess
import sys
import types
from datetime import datetime

import pandas as pd
import pytest

from app import fx_contract as fx

NOW = datetime(2026, 11, 30, 22, 20, tzinfo=fx.TZ)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("REPO", str(tmp_path))
    monkeypatch.setenv("GIT_REPO", str(tmp_path))
    monkeypatch.setenv("MAIN_REPO", str(tmp_path))
    monkeypatch.delenv(fx.FX_ACTIVATION_ENV, raising=False)
    monkeypatch.delenv("FX_HISTORY_REWRITE_EXPECTED", raising=False)

    def denied(*a, **k):
        raise AssertionError("external transport forbidden")

    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(subprocess, "run", denied)
    monkeypatch.setattr(subprocess, "Popen", denied)
    with pytest.raises(AssertionError, match="transport forbidden"):
        subprocess.run(["not-permitted"])


@pytest.fixture
def db(tmp_path):
    c = sqlite3.connect(tmp_path / "sentiment.db")
    c.row_factory = sqlite3.Row
    c.executescript("""
      CREATE TABLE daily_metric(date TEXT,metric_id TEXT,value REAL,source TEXT,updated_at TEXT,PRIMARY KEY(date,metric_id));
      CREATE TABLE score_daily(date TEXT,score_id TEXT,value REAL,is_freeze INT,is_overheat INT,components TEXT,updated_at TEXT,PRIMARY KEY(date,score_id));
      CREATE TABLE signal_daily(date TEXT,index_id TEXT,signal TEXT,reason TEXT,PRIMARY KEY(date,index_id,signal));
      CREATE TABLE index_daily(date TEXT,index_id TEXT,open REAL,high REAL,low REAL,close REAL,pct_change REAL,amount REAL,source TEXT,PRIMARY KEY(date,index_id));
    """)
    yield c
    c.close()


def _on(monkeypatch):
    monkeypatch.setenv(fx.FX_ACTIVATION_ENV, "1")


# ───────────── 开关与契约 ─────────────
def test_switch_default_off_and_score_version(monkeypatch):
    assert fx.activation_enabled() is False
    assert fx.active_score_version() == fx.SCORE_VERSION
    assert "fx-excluded-v1" in fx.score_write_where()
    _on(monkeypatch)
    assert fx.activation_enabled() is True
    assert fx.active_score_version() == fx.VERIFIED_SCORE_VERSION
    assert fx.score_write_where() == "1=1"


def test_fx_metric_blocked_two_tiers(monkeypatch):
    assert fx.fx_metric_blocked("usdcnh") is True
    assert fx.fx_metric_blocked("usdcnh.sina_quote.v1") is True
    assert fx.fx_metric_blocked("gold") is False
    _on(monkeypatch)
    assert fx.fx_metric_blocked("usdcnh") is False
    assert fx.fx_metric_blocked("usdcnh.sina_day_candidate.v1") is True


def test_guard_score_requires_verified_contract(monkeypatch):
    verified = {"value": 55.5, "components": json.dumps(
        {"_fx_contract": fx.VERIFIED_SCORE_VERSION, "_fx_available": True})}
    forged = {"value": 99, "components": json.dumps(
        {"_fx_contract": fx.SCORE_VERSION, "_fx_available": True})}
    assert fx.guard_score(verified)["value"] is None          # 未激活一律不可用
    _on(monkeypatch)
    assert fx.guard_score(verified)["value"] == 55.5
    assert fx.guard_score(forged)["value"] is None            # 旧契约补 flag 仍拦截(R3)
    # HC18 之前的已发布历史值(无契约标记)按 B-120 保持原样展示
    assert fx.guard_score({"value": 30})["value"] == 30
    assert fx.guard_score({"value": 30, "components": json.dumps({"H1": 50})})["value"] == 30
    assert fx.guard_score({"value": 1, "components": "not-json"})["value"] is None


def test_filter_signals_two_states(monkeypatch):
    rows = [{"index_id": "g.usdcnh", "signal": "sell", "reason": "x"},
            {"index_id": "s.cross_market", "signal": "buy", "reason": "情绪分=30[中性]"},
            {"index_id": "sh", "signal": "buy", "reason": "情绪分=30[中性]"}]
    off = fx.filter_signals(rows)
    assert [r["index_id"] for r in off] == ["sh"]
    assert "情绪分" not in off[0]["reason"]
    _on(monkeypatch)
    on = fx.filter_signals(rows)
    assert [r["index_id"] for r in on] == ["s.cross_market", "sh"]
    assert on[0]["reason"] == "情绪分=30[中性]"


# ───────────── 日线解析 / as-of ─────────────
WIRE = ('fx_history("2026-11-26,6.66,6.65,6.67,6.6613|'
        '2026-11-27,6.66,6.65,6.67,6.6551|2026-11-30,6.65,6.64,6.66,6.6538");')


def test_extract_day_bars_excludes_current_day_and_rejects_bad_ohlc():
    bars, excluded, digest = fx.extract_day_bars(WIRE, source_url=fx.DAY_URL, fetched_at=NOW)
    assert bars == {"20261126": 6.6613, "20261127": 6.6551}
    assert excluded == [{"date": "2026-11-30", "reason": "current_day_unfinished"}]
    assert len(digest) == 64
    with pytest.raises(ValueError, match="invalid_ohlc"):
        fx.extract_day_bars('fx_history("2026-11-27,6.66,6.70,6.60,6.65");',
                            source_url=fx.DAY_URL, fetched_at=NOW)
    with pytest.raises(ValueError, match="source_missing_or_mismatch"):
        fx.extract_day_bars(WIRE, source_url="https://evil", fetched_at=NOW)


def test_asof_strictly_earlier_and_staleness():
    bars = {"20150423": 6.20, "20150424": 6.21, "20150427": 6.22}
    rows = fx.asof_rows(bars, ["20150424", "20150427", "20150428", "20150502"])
    assert [(d, b, v) for d, b, v in rows] == [
        ("20150424", "20150423", 6.20),
        ("20150427", "20150424", 6.21),
        ("20150428", "20150427", 6.22),
    ]
    # 2015-05-02 距 2015-04-27 共 5 天 > MAX_STALENESS_DAYS ⇒ fail-closed 跳过
    assert all(d != "20150502" for d, _, _ in rows)


def test_day_source_value_range_blocks_legacy_cny_scale():
    ok = fx.verified_day_source(bar_date="20261127", value=6.6551, source_url=fx.DAY_URL,
                                fetched_at=NOW, payload_sha256="a" * 64)
    assert ok["version"] == fx.VERIFIED_DAY_VERSION
    assert ok["source_timezone"] == "America/New_York"
    with pytest.raises(ValueError, match="value_out_of_range"):
        fx.verified_day_source(bar_date="20261127", value=679.34, source_url=fx.DAY_URL,
                               fetched_at=NOW, payload_sha256="a" * 64)


# ───────────── 写库 fail-closed ─────────────
def _db_path(db):
    return db.execute("PRAGMA database_list").fetchone()[2]


def _mkconn(path):
    def conn():
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        return c
    return conn


def _patch_conn(monkeypatch, module, path):
    monkeypatch.setattr(module, "get_conn", _mkconn(path))


def test_write_verified_rows_requires_activation(db, monkeypatch):
    rows = [("20261130", "20261127", 6.6551)]
    with pytest.raises(RuntimeError, match="disabled"):
        fx.write_verified_rows(db, rows, source_url=fx.DAY_URL, fetched_at=NOW, payload_sha256="a" * 64)


def _verified_src(bar_date):
    return json.dumps({"version": fx.VERIFIED_DAY_VERSION, "bar_date": bar_date})


def test_cross_store_fail_closed_and_bounded(db, monkeypatch):
    import app.compute.cross as cross
    _on(monkeypatch)
    _patch_conn(monkeypatch, cross, _db_path(db))
    # 审查 F4: 只有「契约版本=已核验 + 值域合法」的行才算可用汇率。
    db.execute("INSERT INTO daily_metric VALUES('20150427','usdcnh',6.3,?,NULL)", (_verified_src("20150424"),))
    db.execute("INSERT INTO daily_metric VALUES('20150428','usdcnh',6.4,?,NULL)", (_verified_src("20150427"),))
    db.execute("INSERT INTO daily_metric VALUES('20150429','usdcnh',679.34,?,NULL)", (_verified_src("20150428"),))  # 量纲错
    db.execute("INSERT INTO daily_metric VALUES('20150430','usdcnh',6.5,?,NULL)",
               (json.dumps({"version": "legacy-cny", "bar_date": "20150429"}),))  # 旧契约
    db.commit()
    score = pd.Series({"20150424": 50.0, "20150427": 51.0, "20150428": 52.0,
                       "20150429": 53.0, "20150430": 54.0})
    cross.store(score)
    got = {r["date"]: r for r in db.execute("SELECT * FROM score_daily WHERE score_id='cross_market'")}
    # 27/28 有合法核验汇率; 24 早于 B-120; 29 值域非法; 30 契约版本非法。
    assert set(got) == {"20150427", "20150428"}
    meta = json.loads(got["20150427"]["components"])
    assert meta["_fx_contract"] == fx.VERIFIED_SCORE_VERSION and meta["_fx_available"] is True


def test_history_start_boundary_has_discriminating_power(db, monkeypatch):
    """审查 F6: HISTORY_START 必须被真断言——改常数后本用例必须红(同输入不同边界)。"""
    import app.compute.cross as cross
    import app.fx_contract as fxc
    _on(monkeypatch)
    _patch_conn(monkeypatch, cross, _db_path(db))
    for day, bar in (("20150424", "20150423"), ("20150427", "20150424")):
        db.execute("INSERT INTO daily_metric VALUES(?,'usdcnh',6.3,?,NULL)", (day, _verified_src(bar)))
    db.commit()
    score = pd.Series({"20150424": 50.0, "20150427": 51.0})
    cross.store(score)
    dates = {r["date"] for r in db.execute("SELECT date FROM score_daily WHERE score_id='cross_market'")}
    assert dates == {"20150427"}                     # 默认 B-120: 2015-04-24 不写
    db.execute("DELETE FROM score_daily")
    db.commit()
    monkeypatch.setattr(fxc, "HISTORY_START", "20050101")   # 变异: 边界放宽 → 两日都写
    cross.store(score)
    dates = {r["date"] for r in db.execute("SELECT date FROM score_daily WHERE score_id='cross_market'")}
    assert dates == {"20150424", "20150427"}


def test_fear_greed_requires_cross_and_marks_verified(db, monkeypatch):
    import app.compute.fear_greed as fg
    from app import fx_contract
    _on(monkeypatch)
    _patch_conn(monkeypatch, fg, _db_path(db))
    rows = [("20150427", "cross_market", 55.0, json.dumps(
                {"_fx_contract": fx_contract.VERIFIED_SCORE_VERSION, "_fx_available": True})),
            ("20150428", "cross_market", None, "{}")]
    for d, sid, v, comp in rows:
        db.execute("INSERT INTO score_daily VALUES(?,?,?,0,0,?,NULL)", (d, sid, v, comp))
    for sid in ("a_sentiment", "sentiment_sz50", "sentiment_hs300", "sentiment_csi500"):
        for d in ("20150427", "20150428"):
            db.execute("INSERT INTO score_daily VALUES(?,?,?,0,0,'{}',NULL)", (d, sid, 50.0))
    db.commit()
    fg.compute_fear_greed()
    got = {r["date"]: r for r in db.execute("SELECT * FROM score_daily WHERE score_id='fear_greed'")}
    assert set(got) == {"20150427"}                      # 28 日缺核验跨市场分 ⇒ 不出部分恐贪分
    meta = json.loads(got["20150427"]["components"])
    assert meta["_fx_contract"] == fx_contract.VERIFIED_SCORE_VERSION and meta["_fx_available"] is True


def test_legacy_cross_row_not_overwritten_when_inactive(db, monkeypatch):
    import app.compute.cross as cross
    _patch_conn(monkeypatch, cross, _db_path(db))
    db.execute("INSERT INTO score_daily VALUES('20150427','cross_market',70,0,0,'{}',NULL)")
    db.commit()
    cross.store(pd.Series({"20150427": 51.0}))
    assert db.execute("SELECT value FROM score_daily WHERE score_id='cross_market'").fetchone()[0] == 70


# ───────────── 信号历史改写 ─────────────
def test_signals_store_restores_s_cross_when_activated(db, monkeypatch):
    import app.compute.signals as sig
    _on(monkeypatch)
    _patch_conn(monkeypatch, sig, _db_path(db))
    audit = types.ModuleType("app.history_audit")
    audit.today_ymd = lambda: "20261130"
    audit.snapshot_signal_daily_history = lambda *a: set()
    audit.audit_signal_daily_store = lambda *a: None
    monkeypatch.setitem(sys.modules, "app.history_audit", audit)
    for name in ("capture_loaded", "capture_event", "capture_signal_visibility", "capture_connection"):
        monkeypatch.setattr(sig, name, lambda *a, **k: None)
    db.execute("INSERT INTO signal_daily VALUES('20250101','g.usdcnh','sell','legacy')")
    db.commit()
    sig.store([("20250101", "g.usdcnh", "buy", "new"),
               ("20250102", "s.cross_market", "buy", "情绪分=30[中性]"),
               ("20250102", "sh", "buy", "ok")])
    ids = {r["index_id"] for r in db.execute("SELECT index_id FROM signal_daily")}
    assert ids == {"g.usdcnh", "s.cross_market", "sh"}
    assert db.execute("SELECT reason FROM signal_daily WHERE index_id='g.usdcnh'").fetchone()[0] == "legacy"


def test_history_audit_downgrades_on_prescheduled_window(monkeypatch, tmp_path):
    import app.history_audit as ha
    assert ha._fx_rewrite_expected("20261130") is False
    monkeypatch.setenv("FX_HISTORY_REWRITE_EXPECTED", "20261130")
    assert ha._fx_rewrite_expected("20261130") is True
    assert ha._fx_rewrite_expected("20261201") is False


def _run_audit(monkeypatch, db, before, after, marker=True):
    import app.history_audit as ha
    captured, recorded = {}, []
    monkeypatch.setattr(ha, "_record", lambda conn, t, d, ch: recorded.append(ch))
    monkeypatch.setattr(ha, "_alert", lambda *a, **k: captured.update(k))
    if marker:
        monkeypatch.setenv("FX_HISTORY_REWRITE_EXPECTED", "20261130")
    else:
        monkeypatch.delenv("FX_HISTORY_REWRITE_EXPECTED", raising=False)
    ha.audit_signal_daily_store(db, set(before), set(after), "20261130")
    return captured


def test_history_audit_integration_pre_registered_and_scoped(db, monkeypatch):
    """审查 G7 + F5: 预登记接线真生效; 且只在本批变化全是 s.cross/s.fear 时降级。"""
    # 纯 FX 集合(净 -201, 原判据=critical) + 预登记 → 降级为提示
    fx_rows = [(f"2015{n:04d}", "s.cross_market", "buy") for n in range(101, 302)]
    cap = _run_audit(monkeypatch, db, fx_rows, [], marker=True)
    assert cap.get("critical_override") is False
    assert "预登记" in (cap.get("extra_note") or "")
    # 同一预登记, 但混入非 FX 指数 → 不降级(保留原 critical 判据)
    cap2 = _run_audit(monkeypatch, db, fx_rows + [("20150103", "sh", "buy")], [], marker=True)
    assert cap2.get("critical_override") is True
    assert "未按预登记降级" in (cap2.get("extra_note") or "")
    # 无预登记 → 原判据
    cap3 = _run_audit(monkeypatch, db, fx_rows, [], marker=False)
    assert cap3.get("critical_override") is True


def test_export_writes_activation_marker(monkeypatch, tmp_path):
    """F3/F15: 导出侧写**保留键** `_fx_activation`(map 形态消费方按 `_` 跳过;回退=重新 export)。"""
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "static_export_probe", Path(__file__).resolve().parents[2] / "static-site" / "export.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    on = tmp_path / "overview.json"
    monkeypatch.setenv(fx.FX_ACTIVATION_ENV, "1")
    mod.write_json(on, {"today": {}})
    assert json.loads(on.read_text(encoding="utf-8"))["_fx_activation"] == "active"
    off = tmp_path / "sentiment-all.json"
    monkeypatch.delenv(fx.FX_ACTIVATION_ENV)
    mod.write_json(off, {"cross_market": []})
    assert json.loads(off.read_text(encoding="utf-8"))["_fx_activation"] == "inactive"
    # 非受管文件名不加标记
    other = tmp_path / "board_etf_map.json"
    mod.write_json(other, {"x": 1})
    assert "_fx_activation" not in json.loads(other.read_text(encoding="utf-8"))


def test_daily_brief_buy_rank_skips_marker_key():
    """F15: signal_stats map 带保留键时, gen_daily_brief 的 buy 排行必须跳过且不抛异常。

    判别力:去掉 `isinstance(st, dict)` 保护后,`_fx_activation` 字符串会触发 AttributeError。
    """
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "gdb_probe", Path(__file__).resolve().parents[2] / "scripts" / "gen_daily_brief.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    stats = {
        "_fx_activation": "active",
        "_updated_at": "20261130",
        "sh": {"buy": {"20d": {"win_rate": 0.6, "n": 20}}},
        "sz": {"buy_aux": {"20d": {"win_rate": 0.5, "n": 10}}},
    }
    top = mod._build_signal_stats_buy_top(stats, {"sh": "上证"}, True)
    assert {r["index_id"] for r in top} == {"sh", "sz"}
    assert mod._build_signal_stats_buy_top({"_fx_activation": "active"}, {}, True) == []


# ───────────── 前端判据与后端同源 ─────────────
def test_frontend_uses_export_marker_not_hardcoded_switch():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "static-site" / "app.js").read_text(encoding="utf-8")
    assert "const _FX_ACTIVATION_ENABLED" not in src
    assert "data._fx_activation || data.fx_activation" in src
    assert f'const _FX_VERIFIED_SCORE_VERSION = "{fx.VERIFIED_SCORE_VERSION}";' in src
    assert (Path(__file__).resolve().parents[2] / "static-site" / "purpose-notes.js").read_text(
        encoding="utf-8").count("纽约 17:00 收盘") >= 2