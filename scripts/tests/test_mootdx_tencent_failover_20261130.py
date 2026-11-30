"""组7(2026-11-30) mootdx 停服自动切源 行为测试: 腾讯 -> baostock(限流/熔断) -> akshare。

依据: /tmp/healthcheck-20261130-a.md P2-1 —— 2026-11-18~27 连续 8 个交易日 mootdx 全停服,
baostock 串行兜底 1625s、15 只失败。修复目标(证据用例, §5.7):
  1) mootdx 全失败 -> 自动走腾讯且 fail==0(不再直接退 baostock);
  2) 腾讯部分缺口 -> 只把残余交 baostock, 不整段重采;
  3) 停牌/盘前不漏判: 盘前(全市场无成交)不把全市场误标「已解决」;
  4) baostock 残余源限流/熔断: 连续网络错误达阈值即停, 不长时间占用会话;
  5) 单位口径: 腾讯量(手/股按板块)-> 库内「股」, 额(万元)-> 元(§22 一致性)。

测试纪律(§18 L48/L51/L52):
  - 全程零网络: 所有请求/连接打桩, 未打桩即 pytest.fail;
  - 运行日注入固定值 today="20261130"(禁写死"今天"), 隔天仍绿;
  - CI 无 mootdx: 未安装时注入导入级 stub(与 scripts/tests/_ci_stubs.py 同哲学),
    本地装了真库则保持同构; stub 只满足 import, 任何运行时调用都响亮失败。
"""
from __future__ import annotations

import importlib.util
import socket
import sys
import types

import pytest

_DAY = "20261130"


def _ensure_importable(name: str, submodules: tuple[str, ...] = ()) -> None:
    """CI 未装该库时注入导入级 stub(只满足 import;运行时调用会响失败)。

    CI 门禁⑧ 只装 pytest/pyyaml/numpy/pandas/pyarrow + conftest 桩(requests/akshare/
    pyarrow), 不含 mootdx/baostock —— 本测要 import app.collector 的这两个模块,
    故自行补桩(与 scripts/tests/_ci_stubs.py 同哲学: 本地真库在就不桩)。
    """
    if name in sys.modules:
        return
    try:
        if importlib.util.find_spec(name) is not None:
            return
    except (ImportError, ValueError):
        pass
    pkg = types.ModuleType(name)
    pkg.__path__ = []
    sys.modules[name] = pkg
    for sub in submodules:
        sys.modules[f"{name}.{sub}"] = types.ModuleType(f"{name}.{sub}")


_ensure_importable("mootdx", ("quotes",))
_ensure_importable("baostock")
if "mootdx.quotes" in sys.modules and getattr(sys.modules["mootdx.quotes"], "Quotes", None) is None:
    sys.modules["mootdx.quotes"].Quotes = object

md = pytest.importorskip("app.collector.mootdx_daily")
td = pytest.importorskip("app.collector.tencent_daily")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """零网络: 未显式打桩的请求/连接一律响失败(§18 L49 不假绿)。"""
    def deny(*a, **k):
        pytest.fail("禁止真实网络(请在用例内打桩)")

    monkeypatch.setattr(td.requests, "get", deny, raising=False)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


# 固定交易日历(与真实日历逐日对齐): 2026 国庆 10-01~10-07 休市、10-08(周四)节后首个
# 交易日、10-09(周五)第二个; 11-26 周四 / 11-27 周五 / 11-30 周一 / 12-01 周二。
# 用例显式注入, 不读真实日历文件/不触发 akshare 网络。
CAL_DAYS = {"20260930", "20261008", "20261009",
            "20261126", "20261127", "20261130", "20261201"}


@pytest.fixture(autouse=True)
def fixed_calendar(monkeypatch):
    import app.calendar as ac
    monkeypatch.setattr(ac, "_load_trade_dates", lambda: set(CAL_DAYS))


@pytest.fixture
def store(monkeypatch, tmp_path):
    """隔离 DB/progress(不触碰生产 data/)。"""
    db = tmp_path / "stock_daily.db"
    prog = tmp_path / "mootdx_progress.json"
    monkeypatch.setattr(md, "STOCK_DB_PATH", db)
    monkeypatch.setattr(md, "PROGRESS_PATH", prog)
    md._DB_COUNT_CACHE.clear()
    md.init_db()
    yield db, prog
    md._DB_COUNT_CACHE.clear()


def _quote_line(sym, price, last_close, open_, high, low, vol, amt_w, turn, pct,
                ts=f"{_DAY}150000", name="测试"):
    vals = [""] * 88
    vals[1] = name
    vals[3] = str(price)
    vals[4] = str(last_close)
    vals[5] = str(open_)
    vals[30] = ts
    vals[32] = str(pct)
    vals[33] = str(high)
    vals[34] = str(low)
    vals[36] = str(vol)
    vals[37] = str(amt_w)
    vals[38] = str(turn)
    return f'v_{sym}="' + "~".join(vals) + '"'


class _Resp:
    def __init__(self, text: str, gbk: bool = False):
        self.text = text
        self.content = text.encode("gbk") if gbk else text.encode("utf-8")


def _bar(**kw):
    base = {"date": _DAY, "open": 10.0, "high": 11.0, "low": 9.5, "close": 10.5,
            "volume": 1_000_000.0, "amount": 10_000_000.0, "pct_change": 1.2,
            "turnover": 0.8}
    base.update(kw)
    return base


def _db_rows(db):
    import sqlite3
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT code, date, open, high, low, close, volume, amount, "
            "pct_change, turnover FROM mootdx_daily_raw ORDER BY code").fetchall()
    finally:
        conn.close()


# ── 1. 腾讯源解析/单位口径 ───────────────────────────────────────────────────
def test_quote_parse_units(monkeypatch):
    body = ";".join([
        _quote_line("sz000001", 12.15, 12.23, 12.17, 12.32, 12.12,
                    1416088, 173050, 0.73, -0.65),
        _quote_line("sh688017", 304.0, 262.0, 260.0, 304.0, 256.5,
                    14300466, 403512, 7.8, 16.03),
    ]) + ";"
    monkeypatch.setattr(td.requests, "get", lambda *a, **k: _Resp(body, gbk=True))

    bars = td._quote_chunk(["000001", "688017"])
    b0 = bars["000001"]
    assert b0["date"] == _DAY
    assert (b0["open"], b0["high"], b0["low"], b0["close"]) == (12.17, 12.32, 12.12, 12.15)
    assert b0["volume"] == 1416088 * 100          # 非科创板: 手 -> 股
    assert b0["amount"] == 173050 * 10000.0       # 万元 -> 元
    assert b0["pct_change"] == -0.65 and b0["turnover"] == 0.73

    b1 = bars["688017"]
    assert b1["volume"] == 14300466               # 科创板: 源已是股, 不乘 100
    assert b1["amount"] == 403512 * 10000.0


def test_quote_skips_invalid(monkeypatch):
    # price=0(无报价) 与日期非法 -> 不返回
    bad = _quote_line("sz000002", 0, 0, 0, 0, 0, 0, 0, 0, 0, ts="")
    monkeypatch.setattr(td.requests, "get", lambda *a, **k: _Resp(bad + ";", gbk=True))
    assert td._quote_chunk(["000002"]) == {}


def test_kline_parse_and_pct(monkeypatch):
    # 两行: 首行无前收盘 -> pct None; 次行自算 pct
    payload = ('kline_day={"code":0,"data":{"sz000001":{"day":['
               '["2026-11-27","12.45","12.23","12.47","12.13","2122408.00",{},'
               '"1.09","260553.51","0.00","0.00"],'
               '["2026-11-30","12.17","12.15","12.32","12.12","1431339.00",{},'
               '"0.74","174902.00","0.00","0.00"]]}}}')
    monkeypatch.setattr(td.requests, "get", lambda *a, **k: _Resp(payload))

    rows, msg = td.fetch_kline("000001", "20261101", _DAY)
    assert msg.startswith("ok") and len(rows) == 2
    r0, r1 = rows
    assert r0[1] == "20261127" and r0[8] is None            # 首行 pct None
    assert r0[6] == 2122408 * 100 and r0[7] == 260553.51 * 10000
    assert r1[1] == _DAY and r1[8] == pytest.approx(-0.6541, abs=1e-4)
    assert r1[9] == 0.74


def test_kline_pagination_and_dedupe(monkeypatch):
    """跨页回溯: 按 end 往前翻, 去重后 pct 在页边界上也连续可算。"""
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        param = params["param"]          # sym,day,start,end,640,
        end = param.split(",")[3]
        calls.append(end)
        if end == "2026-01-06":
            rows = [["2026-01-06", "10.0", "10.5", "10.6", "9.9", "100.00", {},
                     "1.0", "1000.00"],
                    ["2026-01-05", "9.8", "10.0", "10.1", "9.7", "90.00", {},
                     "0.9", "900.00"]]
        elif end == "2026-01-04":
            rows = [["2026-01-04", "9.6", "9.8", "9.9", "9.5", "80.00", {},
                     "0.8", "800.00"],
                    ["2026-01-05", "9.8", "10.0", "10.1", "9.7", "90.00", {},
                     "0.9", "900.00"]]   # 重复行 -> 必须去重
        else:
            rows = []
        payload = ('kline_day={"code":0,"data":{"sz000001":{"day":'
                   + __import__("json").dumps(rows) + "}}}")
        return _Resp(payload)

    monkeypatch.setattr(td.requests, "get", fake_get)
    # 首请求 end=2026-01-06 回 2 行(<640 但 earliest>start 仍需回溯);
    # 用极小 MAX_PAGES 验证翻页逻辑与去重。
    monkeypatch.setattr(td, "KLINE_MAX_PAGES", 4)
    rows, msg = td.fetch_kline("000001", "20260101", "20260106")
    assert len(calls) >= 2 and calls[0] == "2026-01-06"
    assert [r[1] for r in rows] == ["20260104", "20260105", "20260106"]
    # pct: 01-05 相对 01-04 (页边界前一行) 自算, 重复行已去重
    by_date = {r[1]: r for r in rows}
    assert by_date["20260104"][8] is None
    assert by_date["20260105"][8] == pytest.approx((10.0 / 9.8 - 1) * 100, abs=1e-4)
    assert by_date["20260106"][8] == pytest.approx((10.5 / 10.0 - 1) * 100, abs=1e-4)


# ── 2. mootdx 全失败 -> 腾讯兜住, fail==0 ────────────────────────────────────
def _seed_progress(store, prog: dict[str, str]) -> None:
    """写 progress(库空; reconciled 只增不减 -> 原样生效)。"""
    import json
    store[1].write_text(json.dumps(prog), encoding="utf-8")


def test_mootdx_down_switches_to_tencent_zero_fail(monkeypatch, store):
    codes = ["000001", "600519", "300750"]
    _seed_progress(store, {c: "20261127" for c in codes})
    monkeypatch.setattr(md, "tdx_client", lambda market="std": object())
    monkeypatch.setattr(md, "update_one",
                        lambda code, progress=None, client=None, today=None:
                        (0, "empty", client))
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: _bar() for c in chunk})
    monkeypatch.setattr(md, "_run_baostock_fallback",
                        lambda *a, **k: pytest.fail("腾讯已全覆盖, 不应调 baostock"))
    monkeypatch.setattr(md, "_run_akshare_fallback",
                        lambda *a, **k: pytest.fail("腾讯已全覆盖, 不应调 akshare"))

    res = md.run_batch(codes, incremental=True, verbose=False,
                       consecutive_fail_limit=2, today=_DAY)

    assert res["fail"] == 0, res
    assert res["ok"] == 3 and res["processed"] == 3
    assert res["aborted"] is True and res["fallback_used"] is True
    assert res["fallback_by_source"]["tencent"] == 3
    assert res["total_rows"] == 3
    rows = _db_rows(store[0])
    assert [r[0] for r in rows] == sorted(codes)


def test_failover_zero_budget_skips_without_faking(monkeypatch, store):
    """整链预算已耗尽 -> 各源都不跑, 不虚报成功(留断点由次日接力)。"""
    called = []
    monkeypatch.setattr(md, "_run_tencent_fallback",
                        lambda *a, **k: called.append("tencent") or (0, 0, set()))
    monkeypatch.setattr(md, "_run_baostock_fallback",
                        lambda *a, **k: called.append("baostock") or (0, 0, 0))
    monkeypatch.setattr(md, "_run_akshare_fallback",
                        lambda *a, **k: called.append("akshare") or (0, 0, 0))
    res = md.run_failover(["000001"], progress={}, incremental=True,
                          today=_DAY, verbose=False, budget=0)
    assert called == []
    assert res["ok"] == 0 and res["rows"] == 0 and res["done"] == set()


def test_empty_codes(store):
    rows, ok, done = md._run_tencent_fallback(
        [], progress={}, incremental=True, today=_DAY, verbose=False)
    assert (rows, ok, done) == (0, 0, set())
    res = md.run_failover([], progress={}, incremental=True,
                          today=_DAY, verbose=False)
    assert res["rows"] == 0 and res["ok"] == 0 and res["errors"] == []


def test_stale_quote_is_no_new_data(monkeypatch, store):
    """快照日期 == progress(停牌/非交易日) -> 记已解决, 不写行、不推进 progress。"""
    codes = ["000001"]
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: _bar(date="20261127") for c in chunk})
    prog = {"000001": "20261127"}
    rows, ok, done = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today=_DAY, verbose=False)
    assert rows == 0 and ok == 1 and done == {"000001"}
    assert prog["000001"] == "20261127"


def test_client_init_failure_goes_failover(monkeypatch, store):
    """mootdx 连 client 都建不起(整体不可达) -> 全部走兜底链, 不空转。"""
    codes = ["000001", "600519"]
    _seed_progress(store, {c: "20261127" for c in codes})

    def _client_down(*a, **k):
        raise RuntimeError("all tdx servers down")

    monkeypatch.setattr(md, "tdx_client", _client_down)
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: _bar() for c in chunk})
    monkeypatch.setattr(md, "_run_baostock_fallback",
                        lambda *a, **k: pytest.fail("腾讯已全覆盖, 不应调 baostock"))
    monkeypatch.setattr(md, "_run_akshare_fallback",
                        lambda *a, **k: pytest.fail("腾讯已全覆盖, 不应调 akshare"))

    res = md.run_batch(codes, incremental=True, verbose=False, today=_DAY)
    assert res["aborted"] is True and res["fallback_used"] is True
    assert res["fail"] == 0 and res["ok"] == 2
    assert res["fallback_by_source"]["tencent"] == 2


def test_bj_codes_excluded_from_caliber(monkeypatch, store):
    """北交所/新三板(8/4/92)不进 mootdx_daily_raw: 主宽度宇宙不含北交所(#101/#163)。"""
    codes = ["000001", "920001", "830799"]
    _seed_progress(store, {c: "20261127" for c in codes})
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: _bar() for c in chunk})
    prog = {c: "20261127" for c in codes}
    rows, ok, done = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today=_DAY, verbose=False)
    assert rows == 1 and ok == 3 and done == set(codes)
    assert [r[0] for r in _db_rows(store[0])] == ["000001"]
    assert prog["920001"] == "20261127" and prog["830799"] == "20261127"


def test_scattered_failures_backfilled_at_tail(monkeypatch, store):
    """未达阈值的零星失败也收尾补一次(失败个股当日补到)。"""
    codes = ["000001", "600519", "300750"]
    _seed_progress(store, {c: "20261127" for c in codes})
    monkeypatch.setattr(md, "tdx_client", lambda market="std": object())

    def fake_update(code, progress=None, client=None, today=None):
        if code == "600519":
            return 0, "empty", client          # 单只失败(远低于阈值 15)
        return 0, "up-to-date", client

    monkeypatch.setattr(md, "update_one", fake_update)
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: _bar() for c in chunk})
    monkeypatch.setattr(md, "_run_baostock_fallback",
                        lambda *a, **k: pytest.fail("腾讯已补齐, 不应调 baostock"))
    monkeypatch.setattr(md, "_run_akshare_fallback",
                        lambda *a, **k: pytest.fail("腾讯已补齐, 不应调 akshare"))

    res = md.run_batch(codes, incremental=True, verbose=False,
                       consecutive_fail_limit=15, today=_DAY)
    assert res["aborted"] is False
    assert res["fail"] == 0 and res["fallback_used"] is True
    assert res["fallback_by_source"]["tencent"] == 1
    assert [r[0] for r in _db_rows(store[0])] == ["600519"]


# ── 3. 腾讯部分缺口 -> 只残余交 baostock ─────────────────────────────────────
def test_tencent_partial_gap_goes_to_baostock(monkeypatch, store):
    codes = ["000001", "300750"]
    _seed_progress(store, {c: "20261127" for c in codes})
    monkeypatch.setattr(md, "tdx_client", lambda market="std": object())
    monkeypatch.setattr(md, "update_one",
                        lambda code, progress=None, client=None, today=None:
                        (0, "empty", client))
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: _bar() for c in chunk if c != "300750"})

    def _kline_down(*a, **k):
        raise RuntimeError("tencent kline down")

    monkeypatch.setattr(td, "fetch_kline", _kline_down)
    bs_calls = []

    def fake_bs(codes_, *, progress, incremental, today, verbose=True, budget=None):
        bs_calls.append(list(codes_))
        md.upsert_rows([(c, today, 1.0, 1.0, 1.0, 1.0, 100.0, 100.0, 0.5, None)
                        for c in codes_])
        for c in codes_:
            progress[c] = today
        return len(codes_), len(codes_), 0

    monkeypatch.setattr(md, "_run_baostock_fallback", fake_bs)
    monkeypatch.setattr(md, "_run_akshare_fallback",
                        lambda *a, **k: (0, 0, 0))

    res = md.run_batch(codes, incremental=True, verbose=False,
                       consecutive_fail_limit=2, today=_DAY)
    assert res["fail"] == 0, res
    assert bs_calls == [["300750"]]     # 只残余转 baostock
    assert res["fallback_by_source"]["tencent"] == 1
    assert res["fallback_by_source"]["baostock"] == 1


# ── 4. 盘前/无成交不误判「已解决」, 留待下级源 ────────────────────────────────
def test_preopen_no_trade_not_marked_done(monkeypatch, store):
    codes = ["000001", "600519"]
    md.upsert_rows([(c, "20261127", 1.0, 1.0, 1.0, 1.0, 100.0, 100.0, 0.0, None)
                    for c in codes])   # 库事实: 上一交易日已采
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: _bar(volume=0.0, open=0.0, high=0.0,
                                               low=0.0, close=0.0)
                                       for c in chunk})
    monkeypatch.setattr(td, "fetch_kline", lambda *a, **k: ([], "empty"))
    bs_calls = []

    def fake_bs(codes_, *, progress, incremental, today, verbose=True, budget=None):
        bs_calls.append(len(codes_))
        return 0, 0, 0

    monkeypatch.setattr(md, "_run_baostock_fallback", fake_bs)
    monkeypatch.setattr(md, "_run_akshare_fallback", lambda *a, **k: (0, 0, 0))

    prog = {c: "20261127" for c in codes}
    rows, _ok, done = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today=_DAY, verbose=False)
    assert rows == 0
    assert done == set()            # 全市场无成交(盘前) -> 不判定完成
    assert prog == {c: "20261127" for c in codes}


# ── 5. 停牌(当日交易日成立但该股 0 成交) -> 记已解决不写行 ───────────────────
def test_halted_code_marked_done_without_row(monkeypatch, store):
    codes = ["000001", "600519"]
    md.upsert_rows([(c, "20261127", 1.0, 1.0, 1.0, 1.0, 100.0, 100.0, 0.0, None)
                    for c in codes])
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: (_bar() if c == "000001"
                                           else _bar(volume=0.0, open=0.0,
                                                     high=0.0, low=0.0,
                                                     close=0.0))
                                       for c in chunk})
    prog = {c: "20261127" for c in codes}
    rows, ok, done = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today=_DAY, verbose=False)
    assert rows == 1 and ok == 2
    assert done == set(codes)                    # 停牌记已解决(当日无日线)
    assert prog["000001"] == _DAY and prog["600519"] == "20261127"


# ── 6. 多日缺口 -> 走日K历史, 不走快照 ───────────────────────────────────────
def test_multi_day_gap_uses_kline(monkeypatch, store):
    codes = ["000001"]
    calls = []

    def fake_spot(chunk):  # 不应被调用
        pytest.fail("多日缺口不应走当日快照")

    def fake_kline(code, start, end):
        calls.append((code, start, end))
        return [("000001", "20261128", 10.0, 11.0, 9.0, 10.5, 1000.0, 1e5,
                 None, 1.0),
                ("000001", _DAY, 10.5, 11.5, 10.0, 11.0, 2000.0, 2e5, 4.76, 1.1)], "ok 2 rows"

    monkeypatch.setattr(td, "fetch_spot_batch", fake_spot)
    monkeypatch.setattr(td, "fetch_kline", fake_kline)
    prog = {"000001": "20261001"}  # 落后 60 天 = 多交易日缺口(日历判定走日K)
    rows, ok, done = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today=_DAY, verbose=False)
    assert calls and calls[0][0] == "000001"
    assert calls[0][1] < "20261001"      # 45 天回看保证 pct 有前收盘
    assert rows == 2 and ok == 1 and done == {"000001"}
    assert prog["000001"] == _DAY


# ── 6b. 审查 F1: 中间交易日不得漏采(快照只有最后一根) ───────────────────────
def test_progress_gap_with_trading_days_backfills_all(monkeypatch, store):
    """progress 落后且区间含交易日 -> 走日K, 中间交易日全补(断言行数=交易日数)。"""
    codes = ["000001"]
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: pytest.fail(
                            "区间含中间交易日时不得走快照(会漏采 11-27)"))
    calls = []

    def fake_kline(code, start, end):
        calls.append((code, start, end))
        return [("000001", "20261127", 10.0, 11.0, 9.0, 10.5, 1000.0, 1e5,
                 None, 1.0),
                ("000001", "20261130", 10.5, 11.5, 10.0, 11.0, 2000.0, 2e5,
                 4.76, 1.1)], "ok 2 rows"

    monkeypatch.setattr(td, "fetch_kline", fake_kline)
    prog = {"000001": "20261126"}   # 周四; (last, today] = 11-27 周五 + 11-30 周一
    assert md._trading_days_missing("20261126", _DAY) == 2
    rows, ok, done = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today=_DAY, verbose=False)
    assert calls and calls[0][0] == "000001"
    assert rows == 2 and ok == 1 and done == {"000001"}
    assert prog["000001"] == _DAY
    db_dates = sorted(r[1] for r in _db_rows(store[0]))
    assert db_dates == ["20261127", "20261130"]      # 行数=交易日数, 中间日不丢


def test_long_holiday_gap_uses_spot_not_kline(monkeypatch, store):
    """审查 F2: 长假(日历内只缺 1 个交易日)走快照, 不因自然日 gap>5 推全市场日K。

    真实日历: 2026 国庆 10-01~10-07 休市, 10-08 是节后首个交易日。
    """
    codes = ["000001"]
    assert md._gap_days("20260930", "20261008") == 8          # 自然日 8 天(>旧阈值5)
    assert md._trading_days_missing("20260930", "20261008") == 1  # 但只缺 1 个交易日
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: {c: _bar(date="20261008") for c in chunk})
    monkeypatch.setattr(td, "fetch_kline",
                        lambda *a, **k: pytest.fail("长假只缺 1 个交易日, 不应走日K"))
    prog = {"000001": "20260930"}
    rows, ok, done = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today="20261008", verbose=False)
    assert rows == 1 and ok == 1 and done == {"000001"}
    assert prog["000001"] == "20261008"
    # 节后第二个交易日(10-09)时, 区间已含 10-08+10-09 两个交易日 -> 必须走日K(防漏 10-08)
    assert md._trading_days_missing("20260930", "20261009") == 2


def test_multi_trading_day_gap_budget_resumes(monkeypatch, store):
    """审查 F2 预算路径: 日历不可用+多交易日缺口 -> 日K预算用尽不丢断点, 下次续跑补齐。"""
    import app.calendar as ac
    monkeypatch.setattr(ac, "_load_trade_dates", lambda: set())  # 日历不可用
    codes = ["000001", "600519"]
    monkeypatch.setattr(td, "fetch_spot_batch",
                        lambda chunk: pytest.fail("多交易日缺口不应走快照"))

    def fake_kline(code, start, end):
        return [(code, _DAY, 10.0, 11.0, 9.0, 10.5, 1000.0, 1e5, 1.0, 1.0)], "ok"

    monkeypatch.setattr(td, "fetch_kline", fake_kline)
    prog = {c: "20261001" for c in codes}
    rows1, ok1, done1 = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today=_DAY, verbose=False,
        budget=1e-6)
    assert rows1 == 0 and done1 == set()                 # 预算不足 -> 不虚报
    assert prog == {c: "20261001" for c in codes}        # 断点保留
    rows2, ok2, done2 = md._run_tencent_fallback(
        codes, progress=prog, incremental=True, today=_DAY, verbose=False,
        budget=60)
    assert rows2 == 2 and done2 == set(codes)            # 续跑补齐


# ── 7. baostock 残余源限流/熔断: 连续网络错误即停 ─────────────────────────────
def test_baostock_fallback_breaker(monkeypatch, tmp_path):
    import app.collector.baostock_daily as bd
    codes = [f"{i:06d}" for i in range(10)]
    calls = []

    monkeypatch.setattr(bd, "_ensure_login", lambda *a, **k: None)
    monkeypatch.setattr(md, "_BAOSTOCK_FALLBACK_INTERVAL", 0.0)
    monkeypatch.setattr(md, "_BAOSTOCK_FALLBACK_BREAKER", 3)

    def boom(code, start, end):
        calls.append(code)
        raise RuntimeError("baostock login failed: 10001011 账号被禁")

    monkeypatch.setattr(bd, "fetch_one", boom)
    monkeypatch.setattr(md, "STOCK_DB_PATH", tmp_path / "x.db")
    monkeypatch.setattr(md, "PROGRESS_PATH", tmp_path / "x_progress.json")
    md._DB_COUNT_CACHE.clear()
    md.init_db()

    rows, ok, skip = md._run_baostock_fallback(
        codes, progress={}, incremental=True, today=_DAY, verbose=False)
    assert rows == 0 and ok == 0
    assert len(calls) == 3          # 达熔断阈值立即停, 不把 10 只全刷完
    # 正常错误(非网络): 不触发熔断
    calls.clear()
    monkeypatch.setattr(md, "_BAOSTOCK_FALLBACK_BREAKER", 3)

    def normal_empty(code, start, end):
        calls.append(code)
        return [], "empty"

    monkeypatch.setattr(bd, "fetch_one", normal_empty)
    md._run_baostock_fallback(codes, progress={}, incremental=True,
                              today=_DAY, verbose=False)
    assert len(calls) == 10
    md._DB_COUNT_CACHE.clear()