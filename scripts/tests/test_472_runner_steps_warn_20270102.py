# -*- coding: utf-8 -*-
"""#472(2027-01-02, 用户拍板①全补): runner.run() 其余 8 段失败/异常分支也写
collect_log warn —— 与 #467 收尾 T1(boards 段)/ _collect_one_index P2-1
(runner.py:293/296)完全同构移植。

修复前: step5 stock_daily / step6 baostock / step7 mootdx / step8-10 三个宽度 /
step11 futures / step12 ad_line+turnover 的 except 分支只 append details 不进
collect_log ⇒ 前端采集健康度(queries.collect_health)与看门狗均不可见(黄点盲区)。
修复后: 各段失败/异常分支写 warn(metric 键 = details 同名键), 成功/skip 路径行为
不变(§23.7); 部分失败(res["fail"]>0, mootdx 常态 15/5225 只)与 skipped_partial
不落账 —— 属降级非整段断供, 落账会常态黄点(轰炸面实测见 docs/ops 报告), 该边界
由 test_mootdx_partial_fail_not_logged / test_turnover_skipped_partial_not_logged 钉住。

L69: 被测代码读本地库 ⇒ 显式钉库(monkeypatch app.db.DB_PATH 到 tmp, 建全 schema),
不依赖机器状态; 各段模块用 sys.modules 假模块打桩(不触网不发通知)。
"""

import sqlite3
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).absolute().parent.parent.parent
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app.db as app_db  # noqa: E402
from app.collector import runner  # noqa: E402


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    """钉库: app.db.DB_PATH → tmp 库(建全 schema), 不依赖机器状态(L69)。"""
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(app_db, "DB_PATH", db_path)
    monkeypatch.setattr(app_db, "_schema_ensured", False)
    conn = app_db.get_conn()
    conn.commit()
    conn.close()
    return db_path


def _fake_mod(monkeypatch, name, **attrs):
    """注入假模块到 sys.modules + 父包属性(from . import X / from ..pkg import Y 均命中)。

    两处都要 patch(L56 顺序依赖实测教训): 全量组合跑时, 早前用例可能已 import 真模块
    ⇒ `from . import X` 命中父包属性上的真模块对象, 只 patch sys.modules 会被绕过
    (单跑文件时真模块从未被 import, sys.modules 命中即生效 —— 单跑绿组合红的根因)。
    monkeypatch.setattr raising=False: 原属性存在则用例结束恢复真模块, 不存在则删除。
    """
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    monkeypatch.setitem(sys.modules, name, m)
    parent_name, _, short = name.rpartition(".")
    if parent_name:
        parent = sys.modules.get(parent_name)
        if parent is None:
            import importlib
            parent = importlib.import_module(parent_name)
        monkeypatch.setattr(parent, short, m, raising=False)
    return m


def _read_collect_log(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT metric_id, status, message FROM collect_log ORDER BY id").fetchall()
    finally:
        conn.close()


class _CooldownErr(Exception):
    """stock_daily.CooldownError 同形(带 remaining_codes)。"""

    def __init__(self, codes):
        super().__init__(f"cooldown {len(codes)}")
        self.remaining_codes = codes


# ── step5 stock_daily ──────────────────────────────────────────────────────

def test_stock_daily_cooldown_writes_warn(tmp_db, monkeypatch):
    """封 IP 冷却(CooldownError)⇒ collect_log 写一条 warn。"""
    _fake_mod(monkeypatch, "app.collector.stock_daily",
              CooldownError=_CooldownErr,
              load_progress_reconciled=lambda: ({"000001": {}}, False),
              run_batch=lambda *a, **k: (_ for _ in ()).throw(
                  _CooldownErr(["000001", "000002"])))
    runner.run(date="20270102", verbose=False, steps=["stock_daily"])
    logs = _read_collect_log(tmp_db)
    assert logs == [("stock_daily", "warn",
                     "全A日线采集失败(封IP冷却): cooldown (剩余 2)")], logs


def test_stock_daily_exception_writes_warn(tmp_db, monkeypatch):
    _fake_mod(monkeypatch, "app.collector.stock_daily",
              CooldownError=_CooldownErr,
              load_progress_reconciled=lambda: (_ for _ in ()).throw(
                  RuntimeError("东财 push2his 拒连")))
    runner.run(date="20270102", verbose=False, steps=["stock_daily"])
    logs = _read_collect_log(tmp_db)
    assert logs and logs[0][0] == "stock_daily" and logs[0][1] == "warn", logs
    assert "全A日线采集异常" in logs[0][2] and "RuntimeError" in logs[0][2], logs


# ── step6 baostock(RUN_BAOSTOCK=1 时)─────────────────────────────────────

def test_baostock_daily_exception_writes_warn(tmp_db, monkeypatch):
    monkeypatch.setenv("RUN_BAOSTOCK", "1")
    _fake_mod(monkeypatch, "app.collector.baostock_daily",
              load_progress=lambda: (_ for _ in ()).throw(
                  RuntimeError("login reject")))
    _fake_mod(monkeypatch, "app.collector.baostock_parallel")
    runner.run(date="20270102", verbose=False, steps=["baostock"])
    logs = _read_collect_log(tmp_db)
    assert logs and logs[0][0] == "baostock_daily" and logs[0][1] == "warn", logs
    assert "baostock 日线采集异常" in logs[0][2] and "RuntimeError" in logs[0][2], logs


# ── step7 mootdx ──────────────────────────────────────────────────────────

def test_mootdx_timeout_writes_warn(tmp_db, monkeypatch):
    """SIGALRM 30min 超时(TimeoutError)⇒ warn(生产 10-26~11-26 真实发生 17 天)。"""
    _fake_mod(monkeypatch, "app.collector.mootdx_daily",
              load_progress_reconciled=lambda: (_ for _ in ()).throw(
                  TimeoutError("mootdx step timeout 30min")))
    runner.run(date="20270102", verbose=False, steps=["mootdx"])
    logs = _read_collect_log(tmp_db)
    assert logs == [("mootdx_daily", "warn",
                     "mootdx 日线采集超时: timeout 30min, skip (后续宽度用已有数据算)")], logs


def test_mootdx_exception_writes_warn(tmp_db, monkeypatch):
    _fake_mod(monkeypatch, "app.collector.mootdx_daily",
              load_progress_reconciled=lambda: (_ for _ in ()).throw(
                  ValueError("bestip 全空")))
    runner.run(date="20270102", verbose=False, steps=["mootdx"])
    logs = _read_collect_log(tmp_db)
    assert logs and logs[0][0] == "mootdx_daily" and logs[0][1] == "warn", logs
    assert "mootdx 日线采集异常" in logs[0][2] and "ValueError" in logs[0][2], logs


def test_mootdx_partial_fail_not_logged(tmp_db, monkeypatch):
    """部分失败(res["fail"]>0)不落账 —— 生产 45/76 天常发 15/5225 只,落账即常态
    黄点轰炸;该边界钉住防未来漂移(要改先过轰炸面评估)。"""
    _fake_mod(monkeypatch, "app.collector.mootdx_daily",
              load_progress_reconciled=lambda: ({"c1": {}, "c2": {}}, False),
              run_batch=lambda *a, **k: {"ok": 1, "fail": 1, "total_rows": 5})
    res = runner.run(date="20270102", verbose=False, steps=["mootdx"])
    assert _read_collect_log(tmp_db) == []  # 部分失败不进 collect_log(与修复前一致)
    assert any(d[0] == "mootdx_daily" and d[1] == "fail" for d in res["details"])


# ── step8/9/9b 三个宽度 ────────────────────────────────────────────────────

@pytest.mark.parametrize("step,metric,name_cn", [
    ("industry_width", "industry_width", "行业内宽度重算异常"),
    ("width_history", "width_history", "全市场宽度重算异常"),
    ("bj_width", "bj_width", "北交所宽度重算异常"),
])
def test_width_steps_exception_writes_warn(tmp_db, monkeypatch, step, metric, name_cn):
    _fake_mod(monkeypatch, f"app.collector.{step}",
              run_recent=lambda *a, **k: (_ for _ in ()).throw(
                  RuntimeError("raw 表空")))
    runner.run(date="20270102", verbose=False, steps=[step])
    logs = _read_collect_log(tmp_db)
    assert logs and logs[0][0] == metric and logs[0][1] == "warn", logs
    assert name_cn in logs[0][2] and "RuntimeError" in logs[0][2], logs


# ── step10 futures(采集 + 准确率两子键)────────────────────────────────────

def test_futures_both_exception_writes_warn(tmp_db, monkeypatch):
    _fake_mod(monkeypatch, "app.collector.futures_position",
              collect_daily=lambda d: (_ for _ in ()).throw(RuntimeError("CFFC 拒连")))
    _fake_mod(monkeypatch, "app.compute.futures_position",
              compute_accuracy=lambda **k: (_ for _ in ()).throw(ValueError("缺持仓行")))
    runner.run(date="20270102", verbose=False, steps=["futures"])
    logs = _read_collect_log(tmp_db)
    assert [(m, s) for m, s, _ in logs] == [
        ("futures_position", "warn"), ("futures_accuracy", "warn")], logs
    assert "期货持仓采集异常" in logs[0][2] and "RuntimeError" in logs[0][2], logs
    assert "期货持仓准确率计算异常" in logs[1][2] and "ValueError" in logs[1][2], logs


# ── step11 ad_line ─────────────────────────────────────────────────────────

def test_ad_line_exception_writes_warn(tmp_db, monkeypatch):
    _fake_mod(monkeypatch, "app.compute.ad_line",
              compute_ad_line=lambda: (_ for _ in ()).throw(RuntimeError("index_daily 空")),
              store_ad_line=lambda out: 0)
    runner.run(date="20270102", verbose=False, steps=["ad_line"])
    logs = _read_collect_log(tmp_db)
    assert logs and logs[0][0] == "ad_line" and logs[0][1] == "warn", logs
    assert "AD线计算异常" in logs[0][2] and "RuntimeError" in logs[0][2], logs


# ── step12 turnover(baostock 段 + 换手率分布)────────────────────────────

def test_baostock_turnover_exception_writes_warn(tmp_db, monkeypatch):
    monkeypatch.setenv("RUN_BAOSTOCK", "1")
    _fake_mod(monkeypatch, "app.collector.baostock_daily",
              load_progress=lambda: (_ for _ in ()).throw(RuntimeError("bs 超时")))
    _fake_mod(monkeypatch, "app.collector.baostock_parallel")
    # 同段后置的 turnover_dist 派生照常成功(本用例只验 baostock 段失败落账)
    _fake_mod(monkeypatch, "app.collector.cleanup_d3d2",
              run_turnover=lambda: {"days": 1, "written": 5, "skipped_partial": 0})
    runner.run(date="20270102", verbose=False, steps=["turnover"])
    logs = _read_collect_log(tmp_db)
    assert [(m, s) for m, s, _ in logs] == [("baostock_turnover", "warn")], logs
    assert "baostock 换手率采集异常" in logs[0][2] and "RuntimeError" in logs[0][2], logs


def test_turnover_dist_exception_writes_warn(tmp_db, monkeypatch):
    """RUN_BAOSTOCK 未设 ⇒ baostock 段走 skip;只 turnover_dist 段炸 ⇒ 1 条 warn。"""
    _fake_mod(monkeypatch, "app.collector.cleanup_d3d2",
              run_turnover=lambda: (_ for _ in ()).throw(RuntimeError("daily_metric 锁")))
    runner.run(date="20270102", verbose=False, steps=["turnover"])
    logs = _read_collect_log(tmp_db)
    assert [(m, s) for m, s, _ in logs] == [("turnover_dist", "warn")], logs
    assert "换手率分布计算异常" in logs[0][2] and "RuntimeError" in logs[0][2], logs


def test_turnover_skipped_partial_not_logged_but_notify(tmp_db, monkeypatch):
    """skipped_partial(覆盖率<95%)分支: 不落 collect_log(已有 _notify 邮件可见,
    非静默失败;本次仅 except 分支补观测), 钉住该边界 + 确认 _notify 真被调(自测
    不碰生产: _notify 打桩)。"""
    notified = []
    monkeypatch.setenv("RUN_BAOSTOCK", "1")
    monkeypatch.setattr(runner, "_notify", lambda *a, **k: notified.append(a))
    monkeypatch.setattr(runner, "_turnover_date_coverage", lambda d, u: (10, 100))
    _fake_mod(monkeypatch, "app.collector.baostock_daily",
              load_progress=lambda: {"000001": {"r": True}},
              reconcile=lambda: None)
    _fake_mod(monkeypatch, "app.collector.baostock_parallel",
              run_update_parallel=lambda *a, **k: {
                  "ok": 90, "fail": 10, "total_rows": 1000, "blacklisted": False})
    _fake_mod(monkeypatch, "app.collector.cleanup_d3d2",
              run_turnover=lambda: {"days": 1, "written": 5, "skipped_partial": 1})
    runner.run(date="20270102", verbose=False, steps=["turnover"])
    assert len(notified) == 1, notified  # 已有 _notify 邮件通道, 非静默
    assert _read_collect_log(tmp_db) == []  # 不落 collect_log(与修复前一致)


# ── 成功/skip 路径行为不变(§23.7)─────────────────────────────────────────

def test_success_and_skip_paths_no_collect_log(tmp_db, monkeypatch):
    """成功(ad_line 派生)/skip(宽度 error=skip)路径零落账, details 照旧(与修复前一致)。"""
    _fake_mod(monkeypatch, "app.compute.ad_line",
              compute_ad_line=lambda: "out", store_ad_line=lambda out: 3)
    _fake_mod(monkeypatch, "app.collector.industry_width",
              run_recent=lambda *a, **k: {"error": "no data"})
    _fake_mod(monkeypatch, "app.collector.width_history",
              run_recent=lambda *a, **k: {"computed_days": 2})
    _fake_mod(monkeypatch, "app.collector.bj_width",
              run_recent=lambda *a, **k: {"error": "no data"})
    res = runner.run(date="20270102", verbose=False,
                     steps=["ad_line", "industry_width", "width_history", "bj_width"])
    assert _read_collect_log(tmp_db) == []
    det = {(d[0], d[1]) for d in res["details"]}
    assert ("ad_line", "ok") in det and ("industry_width", "ok") in det
    assert ("width_history", "ok") in det and ("bj_width", "ok") in det
