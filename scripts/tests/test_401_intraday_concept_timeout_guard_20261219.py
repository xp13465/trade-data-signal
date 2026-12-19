# -*- coding: utf-8 -*-
"""#401 分时链 23h 僵死治本 — A 层超时守卫自测(2026-12-19)。

背景(RCA /tmp/intraday-hang-rca-20261219.md, 落档 docs/ops/intraday-hang-rca-20261219.md)
  · 2026-12-17 14:15 轮 intraday 链在 concepts 39/39 进度条后停摆 23h:
    intraday_snapshot.fetch_concept_realtime → index_backfill._ths_concept_info_fetch →
    ak.stock_board_concept_info_ths 内部 requests.get 无 timeout(概念名映射+快照两步),
    同花顺源假死 ⇒ 永久阻塞; systemd TimeoutStartSec=0 永不杀 ⇒ 单点假死放大成 23h 断供。
  · 修法 A1(根治): _ths_concept_info_fetch 内部 daemon 线程 + join(_THS_SNAPSHOT_TIMEOUT=15)
    单次守卫, 超时 log warn + 返回 [](一处覆盖 intraday + backfill-evening 两调用方)。
  · 修法 A2(举一反三): intraday fetch_industry_realtime 原用 socket.setdefaulttimeout(15)
    对 requests/urllib3 Timeout 对象无效, 换 _safe_call_guarded daemon 线程档
    (_THS_SUMMARY_TIMEOUT=15)。
  · 修法 A3(举一反三): intraday fetch_width_metrics 的 safe_call(ak.stock_zh_a_spot)
    无超时(safe_call 只重试不超时), 换 _safe_call_guarded(timeout=120)(fetchers._get_spot_df
    同口径先例)。

覆盖
  A1-1 源假死: 打桩 ak.stock_board_concept_info_ths=time.sleep(9999) ⇒ join 超时放行,
       <2s(桩把 _THS_SNAPSHOT_TIMEOUT 缩到 1s)返回 [] 且 log_collect 收到 warn
  A1-2 源抛异常: 打桩抛 Exception ⇒ 返回 [](走既有失败分支, 语义与改前一致)
  A1-3 正常路径: 打桩返回真实形状 DataFrame ⇒ 合成行 (open/high/low/close/pct/amount) 正确
  A1-4 空 DataFrame ⇒ 返回 []
  A2-1 行业 summary 源假死: 打桩 sleep(9999)+timeout 缩 1s ⇒ fetch_industry_realtime
       返回 [] 且 <2s 放行
  A3-1 spot 源假死: 打桩 sleep(9999)+timeout 缩 1s ⇒ _safe_call_guarded 返回
       TimeoutError 实例(isinstance Exception) — 验证调用点已换守卫档

零外发: 所有用例只 monkeypatch sys.modules["akshare"] 假模块 + log_collect 打桩,
不触真实网络/通知链(§18 L48)。超时阈值 monkeypatch 缩短, 真实等待 ≤ ~1s/用例。
"""
from __future__ import annotations

import sys
import time
import types
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).absolute().parent.parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.collector import index_backfill  # noqa: E402


# ---------------------------------------------------------------- 打桩工具
def _fake_ak(monkeypatch, **attrs):
    """注入假 akshare 模块(sys.modules), 指定属性为给定的桩。"""
    fake = types.ModuleType("akshare")
    for k, v in attrs.items():
        setattr(fake, k, v)
    monkeypatch.setitem(sys.modules, "akshare", fake)
    return fake


@pytest.fixture(autouse=True)
def _stub_log_collect(monkeypatch):
    """A1 的 warn 走 index_backfill.log_collect(模块级导入), 打桩记录调用。"""
    calls: list[tuple] = []
    monkeypatch.setattr(index_backfill, "log_collect",
                        lambda *a, **k: calls.append(a))
    return calls


# ---------------------------------------------------------------- A1 概念快照守卫
def test_a1_hang_source_released(monkeypatch, _stub_log_collect):
    """A1-1 源假死: sleep(9999) 桩 ⇒ 守卫 join 超时放行, 返回 [] 且记 warn。"""
    monkeypatch.setattr(index_backfill, "_THS_SNAPSHOT_TIMEOUT", 1.0)

    def _hang(symbol):
        time.sleep(9999)

    _fake_ak(monkeypatch, stock_board_concept_info_ths=_hang)
    t0 = time.monotonic()
    rows = index_backfill._ths_concept_info_fetch("thsc_test", "测试概念", "20261219")
    dt = time.monotonic() - t0
    # 守卫生效判据: 15s(缩到 1s)预算内放行, 不再永久阻塞; 返回走失败分支 []
    assert dt < 3.0, f"守卫未放行: 等了 {dt:.1f}s"
    assert rows == []
    assert any("超时" in str(a) or "假死" in str(a) for a in _stub_log_collect), \
        f"超时 warn 未记录: {_stub_log_collect}"


def test_a1_exception_path(monkeypatch, _stub_log_collect):
    """A1-2 源抛异常 ⇒ 返回 [](与改前 except 分支语义一致)。"""

    def _boom(symbol):
        raise RuntimeError("source down")

    _fake_ak(monkeypatch, stock_board_concept_info_ths=_boom)
    rows = index_backfill._ths_concept_info_fetch("thsc_test", "测试概念", "20261219")
    assert rows == []
    assert _stub_log_collect, "异常路径应记 warn log"


def test_a1_normal_path(monkeypatch, _stub_log_collect):
    """A1-3 正常路径: 项目/值两列 DataFrame ⇒ 合成行字段逐项正确(真实样本形状)。"""
    df = pd.DataFrame({
        "项目": ["昨收", "今开", "最高", "最低", "板块涨幅", "成交额(亿)"],
        "值": [3928.327, 3870.002, 3890.5, 3855.1, "-1.48", "123.45"],
    })
    _fake_ak(monkeypatch, stock_board_concept_info_ths=lambda symbol: df)
    rows = index_backfill._ths_concept_info_fetch("thsc_300816", "测试概念", "20261219")
    assert len(rows) == 1
    d, thsc, o, h, l, c, pct, amount = rows[0]
    assert (d, thsc) == ("20261219", "thsc_300816")
    assert o == pytest.approx(3870.002)
    assert h == pytest.approx(3890.5)
    assert l == pytest.approx(3855.1)
    # close = 昨收 × (1 + 涨幅/100)
    assert c == pytest.approx(3928.327 * (1 - 1.48 / 100))
    assert pct == pytest.approx(-1.48)
    # 成交额(亿)×1e8 转元
    assert amount == pytest.approx(123.45 * 1e8)


def test_a1_empty_df(monkeypatch, _stub_log_collect):
    """A1-4 空 DataFrame ⇒ 返回 []。"""
    _fake_ak(monkeypatch, stock_board_industry_summary_ths=None,
             stock_board_concept_info_ths=lambda symbol: pd.DataFrame())
    rows = index_backfill._ths_concept_info_fetch("thsc_test", "测试概念", "20261219")
    assert rows == []


# ---------------------------------------------------------------- A2 行业 summary 守卫
def test_a2_industry_summary_hang_released(monkeypatch, capsys, _stub_log_collect):
    """A2-1 行业 summary 源假死 ⇒ fetch_industry_realtime 快速返回 [](不再永久阻塞)。"""
    from app.collector import intraday_snapshot as snap
    monkeypatch.setattr(snap, "_THS_SUMMARY_TIMEOUT", 1.0)

    def _hang():
        time.sleep(9999)

    _fake_ak(monkeypatch, stock_board_industry_summary_ths=_hang)
    t0 = time.monotonic()
    rows = snap.fetch_industry_realtime()
    dt = time.monotonic() - t0
    assert dt < 6.0, f"行业 summary 守卫未放行: 等了 {dt:.1f}s(_safe_call_guarded 内含 safe_call 重试)"
    assert rows == []
    out = capsys.readouterr().out
    assert "同花顺行业 summary 失败" in out, f"应走既有失败分支打印: {out!r}"


def test_a3_spot_guarded(monkeypatch):
    """A3-1 spot 守卫档: 调用点已换 _safe_call_guarded(120) — 源假死返回 TimeoutError。"""
    from app.collector.fetchers import _safe_call_guarded

    def _hang():
        time.sleep(9999)

    _fake_ak(monkeypatch, stock_zh_a_spot=_hang)
    # 桩函数验证守卫语义(与 intraday 调用点同参数形状: fn 无 kwargs)
    res = _safe_call_guarded(_hang, timeout=1.0)
    assert isinstance(res, TimeoutError), f"超时应返回 TimeoutError: {type(res)}"
    assert "超时" in str(res) or "假死" in str(res)


# ---------------------------------------------------------------- 源码形状守卫(防回退)
def test_source_guards_in_place():
    """形状守卫: 调用点必须保留守卫字面量(防后续改动悄悄退回裸调用, L52 类守卫)。"""
    ib_src = (ROOT / "app" / "collector" / "index_backfill.py").read_text(encoding="utf-8")
    snap_src = (ROOT / "app" / "collector" / "intraday_snapshot.py").read_text(encoding="utf-8")
    # A1: 概念快照走 daemon 线程守卫
    assert "_THS_SNAPSHOT_TIMEOUT" in ib_src
    assert "threading.Thread(target=_fetch, daemon=True)" in ib_src
    # A1: 定义 + backfill 调用方共用同一根因函数(不在调用处打补丁)
    assert ib_src.count("_ths_concept_info_fetch(") >= 2  # def 定义 + verify_and_backfill 调用
    # A1: intraday 侧概念实时也走同一函数(不自己另调 ak)
    assert "_ths_concept_info_fetch(" in snap_src
    # A2: 行业 summary 换 _safe_call_guarded; AST 确认可执行代码不再调用
    #     socket.setdefaulttimeout(docstring/注释里提及该词不算, 只看真调用)
    import ast
    for _node in ast.walk(ast.parse(snap_src)):
        if isinstance(_node, ast.Call):
            _fn = _node.func
            _name = getattr(_fn, "attr", None) or getattr(_fn, "id", "")
            assert _name != "setdefaulttimeout", \
                "intraday_snapshot 不得再真调 socket.setdefaulttimeout(对 requests 无效)"
    assert "_THS_SUMMARY_TIMEOUT" in snap_src
    assert "_safe_call_guarded(ak.stock_board_industry_summary_ths" in snap_src
    # A3: spot 换 120s 守卫档
    assert "_safe_call_guarded(ak.stock_zh_a_spot, timeout=120.0)" in snap_src
