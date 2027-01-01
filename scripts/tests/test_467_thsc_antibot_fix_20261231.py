# -*- coding: utf-8 -*-
"""#467 同花顺反爬修复 P1+P2 自测 —— 2026-12-31。

背景(docs/ops/thsc-silent-fail-rca-20261231.md §4):
  同花顺年线接口服务端 12-24 起反爬拦截串行连发; akshare 逐年 GET 被拦后静默跳过致
  空 df 报 Length mismatch; safe_call retries=2 反而放大轰炸(每失败概念 ~9 请求)。
  修复三件: P1-1 反爬签名不盲重试(retries=0) / P1-2 按需年份降量(年线 GET 54→27) /
  P1-3 连续 3 失败熔断当轮; P2-1 指数采集失败写 collect_log warn(前端黄点可见) /
  P2-2 checker 26 当日 thsc warn≥5 一条告警(L60 稳定去重键)。

覆盖(= §5.7 证据用例, 实现前写定):
  1  反爬签名触发不重试: 桩抛 Length mismatch ⇒ 请求次数恰 1(retries=0 生效)
  2  连续 3 失败熔断: 5 thsc 全失败 ⇒ 只请求 3 个, 剩余标 skip + warn, sw 不受阻断
  3  warn 写 collect_log(P2-1 失败/异常两分支) + checker 26 ≥5 一条告警, 同对象
     同日只一条(run_alerts dedup), 次日回绿发 [恢复](key 稳定不带日期)
  4  27 概念全绿回归: 桩返回真实形状 df ⇒ rows 正常返回, start_date 降为当年
     (年线 GET 54→27), 无 warn 落库
  另: _ths_min_start_date 五分支(空库/常规/跨年合成缺口/尾部跨年/查询失败回退),
  safe_call 全局默认 retries=2 不被本修复改动(源形状断言)。

零外发/零真实库/零网络: 假 akshare 模块 + tmp 库(monkeypatch app.db.DB_PATH) +
notify 打桩(§18 L48); 时敏用例全部显式注入日期(§18 L51)。
"""
from __future__ import annotations

import sqlite3
import sys
import types
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).absolute().parent.parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app.db as app_db  # noqa: E402
from app.collector import fetchers, runner  # noqa: E402
from app.collector.base import safe_call  # noqa: E402
import check_data_gap_alerts as cdg  # noqa: E402

# 反爬拦截签名原样(云上日志 12-24~12-30, fetchers.py 把异常拼进 ths_concept error)
ANTI_BOT_ERR = ValueError(
    "Length mismatch: Expected axis has 0 elements, new values have 12 elements")


def _mk_idx(iid="thsc_300082", symbol="885700"):
    return {"id": iid, "symbol": symbol, "func": "index_hist_ths_concept",
            "enabled": True}


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    """把 app.db.DB_PATH 指向 tmp 库(建全 schema), 供 runner/_collect_ths_concept 端到端。"""
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(app_db, "DB_PATH", db_path)
    monkeypatch.setattr(app_db, "_schema_ensured", False)
    conn = app_db.get_conn()
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture(autouse=True)
def _no_outbound(monkeypatch):
    """§18 L48: 审计/告警/限流一律打桩, 自测绝不产生真实外发, 也免 0.6s throttle 拖慢。"""
    import app.history_audit as ha
    monkeypatch.setattr(ha, "audit_index_rows_upsert", lambda *a, **k: [])
    monkeypatch.setattr(ha, "send_alert", lambda *a, **k: None)
    import app.collector.base as base_mod
    monkeypatch.setattr(base_mod, "throttle", lambda: None)


def _insert_index_row(db_path, date, iid, close, source="collect"):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO index_daily (date, index_id, open, high, low, close, pct_change, "
        "amount, source) VALUES (?,?,?,?,?,?,?,?,?)",
        (date, iid, close, close, close, close, 0.0, 1.0, source))
    conn.commit()
    conn.close()


def _read_collect_log(db_path, run_date=None):
    conn = sqlite3.connect(db_path)
    try:
        sql = "SELECT metric_id, status, message FROM collect_log"
        args = ()
        if run_date:
            sql += " WHERE run_date=?"
            args = (run_date,)
        return conn.execute(sql + " ORDER BY id", args).fetchall()
    finally:
        conn.close()


def _fake_ak(monkeypatch, fn):
    """注入假 akshare 模块到 fetchers.ak(直接换模块属性, 不触网络)。"""
    fake = types.ModuleType("akshare")
    setattr(fake, "stock_board_concept_index_ths", fn)
    monkeypatch.setattr(fetchers, "ak", fake)
    return fake


def _good_df():
    """真实形状桩(akshare stock_board_concept_index_ths 返回列的子集, 取代码实际用到的 6 列)。"""
    return pd.DataFrame({
        "日期": ["2026-12-28", "2026-12-29", "2026-12-30"],
        "开盘价": [100.0, 101.0, 102.0],
        "最高价": [101.5, 102.5, 103.5],
        "最低价": [99.5, 100.5, 101.5],
        "收盘价": [101.0, 102.0, 103.0],
        "成交额": [1.0e9, 1.1e9, 1.2e9],
    })


# ─────────────────── T1 反爬签名不重试(证据用例 1) ───────────────────

def test_anti_bot_signature_no_retry(tmp_db, monkeypatch):
    calls = []

    def _boom(**kwargs):
        calls.append(kwargs)
        raise ANTI_BOT_ERR

    _fake_ak(monkeypatch, _boom)
    # 库已到 T-1(当年有行, 上一年也有行) ⇒ 按需起点=当年 1/1, 不影响本用例
    _insert_index_row(tmp_db, "20261230", "thsc_300082", 100.0)
    _insert_index_row(tmp_db, "20251231", "thsc_300082", 99.0)
    rows, msg = fetchers._collect_ths_concept(
        _mk_idx(), start_date="20251126", end_date="20261231")
    assert rows == []
    assert "Length mismatch" in str(msg)
    # P1-1: retries=0 ⇒ 整函数只打 1 次请求(改前 safe_call retries=2 会打 3 次)
    assert len(calls) == 1


# ─────────────────── T2 按需年份降量 + 27 概念全绿回归(证据用例 4) ───────────────────

def test_green_path_min_start_and_rows(tmp_db, monkeypatch):
    calls = []

    def _ok(**kwargs):
        calls.append(kwargs)
        return _good_df()

    _fake_ak(monkeypatch, _ok)
    # 库已到 T-1(常规日): 当年+上一年均有官方行, 无合成行缺口
    _insert_index_row(tmp_db, "20261230", "thsc_300082", 103.0)
    _insert_index_row(tmp_db, "20251231", "thsc_300082", 99.0)
    rows, msg = fetchers._collect_ths_concept(
        _mk_idx(), start_date="20251126", end_date="20261231")
    assert msg == "ok"
    assert len(rows) == 3
    # 首行 pct 用库里更早 close 补齐发生在 upsert 层, 这里采集层首行 pct=None 语义不变
    assert rows[0][6] is None
    assert rows[1][6] == pytest.approx((102.0 / 101.0 - 1) * 100, rel=1e-9)
    # P1-2: 按需起点 = 当年 1/1(常规日只拉 1 个年线 GET; 改前恒 20251126=2 个年线 GET)
    assert calls[0]["start_date"] == "20260101"
    assert calls[0]["end_date"] == "20261231"
    # 全绿路径不写 collect_log(观察型 warn 也不进, 口径不变)
    assert _read_collect_log(tmp_db) == []


# ─────────────────── T3 _ths_min_start_date 五分支 ───────────────────

def test_min_start_empty_db_falls_back(tmp_db):
    assert fetchers._ths_min_start_date("thsc_300082", "20261231", "20251126") == "20251126"


def test_min_start_normal_day_current_year(tmp_db):
    _insert_index_row(tmp_db, "20261230", "thsc_300082", 1.0)
    _insert_index_row(tmp_db, "20251231", "thsc_300082", 1.0)
    assert fetchers._ths_min_start_date("thsc_300082", "20261231", "20251126") == "20260101"


def test_min_start_prev_year_synthetic_gap(tmp_db):
    # 当年有行, 但上一年仍有合成行缺口(快照反哺的行没被官方覆盖) ⇒ 扩到缺口日
    _insert_index_row(tmp_db, "20261230", "thsc_300082", 1.0)
    _insert_index_row(tmp_db, "20251210", "thsc_300082", 1.0, source="intraday_snapshot")
    assert fetchers._ths_min_start_date("thsc_300082", "20261231", "20251126") == "20251210"


def test_min_start_tail_gap_into_prev_year(tmp_db):
    # 主链+快照双停摆的真缺行场景: 最新行停在上一年 ⇒ 从最新行起拉(覆盖尾部缺口)
    _insert_index_row(tmp_db, "20251215", "thsc_300082", 1.0)
    assert fetchers._ths_min_start_date("thsc_300082", "20261231", "20251126") == "20251215"


def test_min_start_gap_outside_window_ignored(tmp_db):
    # 400 天窗口外的合成行(更早)不可见、不扩窗: 自愈范围本来就是 400 天, 窗口内按常规日
    _insert_index_row(tmp_db, "20261230", "thsc_300082", 1.0)
    _insert_index_row(tmp_db, "20251210", "thsc_300082", 1.0, source="intraday_snapshot")
    assert fetchers._ths_min_start_date("thsc_300082", "20261231", "20251220") == "20260101"


def test_min_start_query_fail_falls_back(tmp_db, monkeypatch):
    """回退路径: 起点查询失败(库锁/表缺)不阻断采集, 回退 400 天窗口(最多多拉一年)。

    SystemExit 必须同被接住: app.db #335 缺库守卫抛 SystemExit(BaseException,
    非 Exception 子类), 漏接会穿透采集链 —— 全量套件里 test_310 的 thsc 端到端
    用例(不挂 tmp 库)真实踩过此洞。L56: 按真缺陷修, 不美化计数。
    """
    def _boom():
        raise RuntimeError("db locked")

    monkeypatch.setattr(fetchers, "get_conn", _boom)
    assert fetchers._ths_min_start_date("thsc_300082", "20261231", "20251126") == "20251126"

    def _exit():
        raise SystemExit("找不到 sentiment.db(#335 缺库守卫)")

    monkeypatch.setattr(fetchers, "get_conn", _exit)
    assert fetchers._ths_min_start_date("thsc_300082", "20261231", "20251126") == "20251126"


# ─────────────────── T4 连续 3 失败熔断(证据用例 2) ───────────────────

def _run_indices(monkeypatch, tmp_db, indices, collect_stub):
    monkeypatch.setattr(fetchers, "load_config", lambda: {"metrics": [], "indices": indices})
    monkeypatch.setattr(fetchers, "collect_index", collect_stub)
    from app.collector import index_backfill
    monkeypatch.setattr(index_backfill, "verify_and_backfill_indices",
                        lambda *a, **k: (0, 0, []))
    return runner.run(date="20261231", verbose=False, steps=["indices"])


def test_breaker_skips_rest_after_3_consecutive_fails(tmp_db, monkeypatch, capsys):
    thsc_calls = []

    def _stub(idx, start, date):
        if idx["id"].startswith("thsc_"):
            thsc_calls.append(idx["id"])
            return [], f"ths_concept error: {ANTI_BOT_ERR}"
        # sw 源(申万)串行同段: 熔断不得阻断它
        return [("20261230", idx["id"], 1.0, 1.0, 1.0, 1.0, 0.5, 100.0)], "ok"

    indices = ([_mk_idx(f"thsc_{n:06d}", str(885700 + n)) for n in range(1, 6)] +
               [{"id": "sw_801010", "symbol": "801010", "func": "index_hist_sw",
                 "enabled": True}])
    res = _run_indices(monkeypatch, tmp_db, indices, _stub)

    # P1-3: 第 4 个 thsc 起熔断跳过, 不再发请求(只请求前 3 个)
    assert thsc_calls == ["thsc_000001", "thsc_000002", "thsc_000003"]
    # sw 源继续采(不被阻断), 采到 1 行
    assert res["ok"] == 1
    # 3 失败 + 2 熔断跳过 都计入 fail
    assert res["fail"] == 5
    skip = [d for d in res["details"] if d[1] == "skip"]
    assert [d[0] for d in skip] == ["thsc_000004", "thsc_000005"]
    assert all("熔断跳过" in d[2] for d in skip)
    # 失败 3 + 跳过 2 各写一条 collect_log warn(P2 可见性 + 看门狗计数输入)
    warns = [r for r in _read_collect_log(tmp_db, "20261231")
             if r[0].startswith("thsc_") and r[1] == "warn"]
    assert len(warns) == 5
    assert any("熔断跳过" in r[2] for r in warns)
    assert any("指数采集失败" in r[2] and "Length mismatch" in r[2] for r in warns)


def test_breaker_not_triggered_when_streak_broken_by_success(tmp_db, monkeypatch):
    """间歇失败(1-2 连败后成功)不熔断: streak 被成功重置, 全部概念照常请求。"""
    thsc_calls = []

    def _stub(idx, start, date):
        if idx["id"].startswith("thsc_"):
            thsc_calls.append(idx["id"])
            # 奇数序号失败, 偶数序号成功 ⇒ streak 最大 1
            n = int(idx["id"].split("_")[1])
            if n % 2 == 1:
                return [], "ths_concept error: boom"
            return [("20261230", idx["id"], 1.0, 1.0, 1.0, 1.0, 0.5, 100.0)], "ok"
        return [], "sw skip"

    indices = [_mk_idx(f"thsc_{n:06d}", str(885700 + n)) for n in range(1, 7)]
    res = _run_indices(monkeypatch, tmp_db, indices, _stub)
    assert len(thsc_calls) == 6  # 无熔断, 全部请求
    assert not any(d[1] == "skip" for d in res["details"])
    assert res["fail"] == 3 and res["ok"] == 3


# ─────────────────── T5 指数失败写 collect_log warn(证据用例 3 前半) ───────────────────

def test_collect_one_index_failure_and_exception_write_warn(tmp_db, monkeypatch):
    monkeypatch.setattr(fetchers, "collect_index", lambda *a, **k: ([], "ths_concept empty"))
    iid, st, msg = runner._collect_one_index(_mk_idx(), "20251126", "20261231")
    assert (iid, st) == ("thsc_300082", "fail")

    def _raise(*a, **k):
        raise RuntimeError("网络炸了")

    monkeypatch.setattr(fetchers, "collect_index", _raise)
    iid2, st2, _ = runner._collect_one_index(_mk_idx("thsc_300830", "885517"),
                                             "20251126", "20261231")
    assert (iid2, st2) == ("thsc_300830", "fail")
    rows = _read_collect_log(tmp_db, "20261231")
    assert [(r[0], r[1]) for r in rows] == [("thsc_300082", "warn"),
                                            ("thsc_300830", "warn")]
    assert "指数采集失败" in rows[0][2] and "ths_concept empty" in rows[0][2]
    assert "指数采集异常" in rows[1][2] and "网络炸了" in rows[1][2]


# ─────────────────── T6 checker 26: ≥5 一条告警 + 去重键稳定 + 恢复(证据用例 3 后半) ───────────────────

def _mk_repo_with_collect_log(tmp_path, day, rows):
    """rows: [(metric_id, [(status, message), ...])] 按插入序写 collect_log。"""
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db = tmp_path / "data" / "sentiment.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE collect_log (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "run_date TEXT NOT NULL, metric_id TEXT, status TEXT, message TEXT, "
                 "run_at TEXT)")
    for mid, entries in rows:
        for status, message in entries:
            conn.execute("INSERT INTO collect_log (run_date, metric_id, status, message, "
                         "run_at) VALUES (?,?,?,?,?)",
                         (day, mid, status, message, "2026-12-31T18:00:00"))
    conn.commit()
    conn.close()
    return tmp_path


def _warn_rows(n, day="20261231"):
    return [(f"thsc_{300000 + i}", [("warn", "指数采集失败: ths_concept error: Length mismatch")])
            for i in range(n)]


def test_checker_below_threshold_no_finding(tmp_path):
    repo = _mk_repo_with_collect_log(tmp_path, "20261231", _warn_rows(4))
    assert cdg.check_thsc_collect_fail(repo, datetime(2026, 12, 31, 22, 35)) == []


def test_checker_16_warns_one_finding_stable_key(tmp_path):
    # 喂 16 个失败概念(12-24~12-30 真实形态) + 1 个已恢复(最新一条 ok, 不计)
    rows = _warn_rows(16) + [("thsc_300999", [("warn", "x"), ("ok", "backfill 兜底覆盖")])]
    repo = _mk_repo_with_collect_log(tmp_path, "20261231", rows)
    f = cdg.check_thsc_collect_fail(repo, datetime(2026, 12, 31, 22, 35))
    assert len(f) == 1 and f[0].level == "warn"
    # L60: key 稳定、对象族入键、不带日期(防伪恢复)
    assert f[0].key == "data_gap:thsc_collect_fail"
    assert "16" in f[0].title
    # 已恢复概念(最新一条 ok)不重复计
    assert "thsc_300999" not in f[0].detail
    # 两天都失败 ⇒ key 逐位相同(同对象同键)
    repo2 = _mk_repo_with_collect_log(tmp_path / "d2", "20270104", _warn_rows(6, "20270104"))
    f2 = cdg.check_thsc_collect_fail(repo2, datetime(2027, 1, 4, 22, 35))
    assert f2[0].key == f[0].key


def test_checker_unreadable_db_independent_key(tmp_path):
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db = tmp_path / "data" / "sentiment.db"
    db.write_bytes(b"not a sqlite file")
    f = cdg.check_thsc_collect_fail(tmp_path, datetime(2026, 12, 31, 22, 35))
    assert len(f) == 1 and f[0].key == "data_gap:thsc_collect_fail:unobservable"
    # L60 ②: 正文写清期望表结构与字段
    assert "collect_log" in f[0].detail and "metric_id" in f[0].detail


def test_checker_missing_db_env_key(tmp_path):
    f = cdg.check_thsc_collect_fail(tmp_path, datetime(2026, 12, 31, 22, 35))
    assert len(f) == 1 and f[0].key == "data_gap:thsc_collect_fail:env"


def test_run_alerts_same_day_only_one_and_recovers_next_day(tmp_path, monkeypatch):
    """L60 范式: 同对象同日只一条; 次日无同源信号 ⇒ 恰一条 [恢复] 且 state 清 key。"""
    sent: list[str] = []
    monkeypatch.setattr(cdg, "_notify",
                        lambda repo, subject, body, severe=False, dry_run=False:
                        sent.append(subject) or True)
    repo = _mk_repo_with_collect_log(tmp_path, "20261231", _warn_rows(16))
    findings = cdg.check_thsc_collect_fail(repo, datetime(2026, 12, 31, 22, 35))
    cdg.run_alerts(repo, findings, dry_run=False, now=datetime(2026, 12, 31, 22, 35))
    cdg.run_alerts(repo, findings, dry_run=False, now=datetime(2026, 12, 31, 23, 0))
    fired = [s for s in sent if s.startswith("[告警]")]
    assert len(fired) == 1 and "同花顺概念指数采集失败 16" in fired[0]
    # 次日 0 条(主链回绿) ⇒ 恰一条恢复, state 清 key(第三日不再重复恢复)
    cdg.run_alerts(repo, [], dry_run=False, now=datetime(2027, 1, 1, 22, 35))
    rec = [s for s in sent if s.startswith("[恢复]")]
    assert len(rec) == 1 and "同花顺概念指数采集失败" in rec[0]
    cdg.run_alerts(repo, [], dry_run=False, now=datetime(2027, 1, 2, 22, 35))
    assert len([s for s in sent if s.startswith("[恢复]")]) == 1


# ─────────────────── T7 全局默认不回归(§23.3 举一反三守卫) ───────────────────

def test_safe_call_global_default_retries_unchanged():
    """P1-1 只改 ths 概念一处: 其他数据源的 safe_call 全局默认 retries=2 不动。"""
    import inspect
    sig = inspect.signature(safe_call)
    assert sig.parameters["retries"].default == 2


def test_only_ths_concept_passes_retries_zero():
    """fetchers 全文代码级 retries=0 仅 _collect_ths_concept 一处(源形状守卫;
    注释里的「①retries=0」说明文字不计)。"""
    src = (ROOT / "app" / "collector" / "fetchers.py").read_text(encoding="utf-8")
    assert src.count(", retries=0") == 1
    assert "stock_board_concept_index_ths, timeout=60.0, retries=0" in src

# 2027-01-01 注:#471——本注释行为空操作,仅触发 Ops workflow 重跑验证 run237 红是否抖动
# (注释级改动,不改变任何测试语义)。
