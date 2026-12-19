# -*- coding: utf-8 -*-
"""#402 状态灯「采集异常」红点不消小修(2026-12-19)——降级判据签名化 + 成功兜底 ok 覆盖。

背景(tester /tmp/statuslight-check-20261219.md):
  ① 降级判据按 metric_id+message 逐字匹配凑 3 天,R2 上传超时的 message 含
     sentiment-{rng} 文件名每天轮换(12-18=all/12-17=6m/12-16=3y)⇒ 永凑不满 ⇒ 永不降级黄点
  ② 超时后 deploy 段 16 秒兜底传成功,但成功不写 collect_log ok ⇒ 红点无恢复路径

被测对象(真实生产单元,非逻辑模拟):
  · app/queries.py::_err_signature / _degrade_collect_items(降级判据,匹配键改签名)
  · app/collector/base.py::log_collect_ok_recover(成功兜底补写 ok 覆盖)
  · app/collector/intraday_snapshot.py::_export_affected_json 成功分支调用恢复函数(源码形状守卫)

证据用例(派单 #402 §5.7 事先写定):
  1. 轮换 message 的三条记录能凑满 3 天降级(核心:旧判据凑不满,新判据必须降)
  2. 兜底成功后 ok 覆盖让降级/恢复判定翻转(当天最新一条翻转为 ok,红点可消)
  3. 旧判据行为回归:同 message 连 3 天仍降级;不同错误类型连报不降级(新故障仍红点)

跑法: cd 仓库根 && python3 -m pytest -q scripts/tests/test_402_statuslight_degrade_ok_recover_20261219.py
"""
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).absolute().parent.parent.parent  # scripts/tests -> 仓库根
for _p in (str(ROOT), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.queries import _degrade_collect_items, _err_signature  # noqa: E402
from app.collector import base as collect_base  # noqa: E402
from app.collector import intraday_snapshot  # noqa: E402

# 生产实测原文(tester 2026-12-19,云上 collect_log 2026-12-16/17/18 三条,
# 仅文件名轮换: 3y / 6m / all;异常类与超时秒数完全相同)
ROTATING_MSGS = [
    "sentiment R2上传异常: TimeoutExpired Command "
    "'[/usr/bin/python3 scripts/upload_r2.py upload "
    "/srv/trade-data/static-site/data/sentiment-3y.json data/sentiment-3y.json]' "
    "timed out after 60 seconds",
    "sentiment R2上传异常: TimeoutExpired Command "
    "'[/usr/bin/python3 scripts/upload_r2.py upload "
    "/srv/trade-data/static-site/data/sentiment-6m.json data/sentiment-6m.json]' "
    "timed out after 60 seconds",
    "sentiment R2上传异常: TimeoutExpired Command "
    "'[/usr/bin/python3 scripts/upload_r2.py upload "
    "/srv/trade-data/static-site/data/sentiment-all.json data/sentiment-all.json]' "
    "timed out after 60 seconds",
]
METRIC = "sentiment_r2_upload"
DDL = (
    "CREATE TABLE IF NOT EXISTS collect_log ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, run_date TEXT NOT NULL, "
    "metric_id TEXT, status TEXT, message TEXT, run_at TEXT)"
)


def _mk_db(tmp_path):
    p = tmp_path / "collect.db"
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute(DDL)
    conn.commit()
    return conn, p


def _ins(conn, run_date, status, message, run_at, metric=METRIC):
    conn.execute(
        "INSERT INTO collect_log (run_date, metric_id, status, message, run_at) VALUES (?,?,?,?,?)",
        (run_date, metric, status, message, run_at),
    )
    conn.commit()


# ---------- 证据用例 1:轮换 message 凑满 3 天降级 ----------

def test_err_signature_rotating_filenames_same():
    """三条只差文件名的超时 message,签名必须相同(= 降级可凑满的前提)。"""
    sigs = {_err_signature(m) for m in ROTATING_MSGS}
    assert sigs == {"TimeoutExpired"}


def test_err_signature_units():
    assert _err_signature("x: ConnectionError connection refused") == "ConnectionError"
    # 无异常类名 → 去数字的冒号前缀(数值 4/5 轮换不影响)
    assert _err_signature("sentiment R2上传 4/5 失败") == _err_signature("sentiment R2上传 1/6 失败")
    assert _err_signature("") == ""
    assert _err_signature(None) == ""


def test_degrade_rotating_messages_three_days(tmp_path):
    """核心用例:3 天同源超时(message 文件名轮换)必须凑满 3 天降级黄点。"""
    conn, _ = _mk_db(tmp_path)
    for d, msg in zip(["20261216", "20261217", "20261218"], ROTATING_MSGS):
        _ins(conn, d, "error", msg, f"{d} 18:11:00")
    items = _degrade_collect_items(conn, [
        {"metric_id": METRIC, "status": "error", "message": ROTATING_MSGS[2]}])
    assert len(items) == 1
    assert items[0]["status"] == "warn", "轮换文件名的同源超时 3 天必须降级黄点(旧判据此处永不降)"
    assert items[0]["message"].startswith("[持续3天 已知故障] ")
    conn.close()


# ---------- 旧判据回归 + 新故障仍红点 ----------

def test_degrade_identical_message_regression(tmp_path):
    """回归:同 message 逐字相同连 3 天(旧判据唯一能降的场景)仍降级。"""
    conn, _ = _mk_db(tmp_path)
    for d in ["20261216", "20261217", "20261218"]:
        _ins(conn, d, "error", "同一条消息", f"{d} 18:11:00")
    items = _degrade_collect_items(conn, [
        {"metric_id": METRIC, "status": "error", "message": "同一条消息"}])
    assert items[0]["status"] == "warn"


def test_no_degrade_different_error_types(tmp_path):
    """判别力:3 天里不同异常类型(每天换故障形态)不凑数,新故障仍红点报。"""
    conn, _ = _mk_db(tmp_path)
    _ins(conn, "20261216", "error", "异常: TimeoutExpired xx", "20261216 18:11:00")
    _ins(conn, "20261217", "error", "异常: ConnectionError yy", "20261217 18:11:00")
    _ins(conn, "20261218", "error", "异常: TimeoutExpired zz", "20261218 18:11:00")
    items = _degrade_collect_items(conn, [
        {"metric_id": METRIC, "status": "error", "message": "异常: TimeoutExpired zz"}])
    assert items[0]["status"] == "error", "同签名只凑到 2 天(16/18),不得降级"


def test_no_degrade_only_two_days(tmp_path):
    """真新故障:同源超时只报 2 天仍红点(<3 天不降)。"""
    conn, _ = _mk_db(tmp_path)
    _ins(conn, "20261217", "error", ROTATING_MSGS[1], "20261217 18:11:00")
    _ins(conn, "20261218", "error", ROTATING_MSGS[2], "20261218 18:11:00")
    items = _degrade_collect_items(conn, [
        {"metric_id": METRIC, "status": "error", "message": ROTATING_MSGS[2]}])
    assert items[0]["status"] == "error"


def test_degrade_metric_isolation(tmp_path):
    """同签名不同 metric 互不凑数(降级键含 metric_id)。"""
    conn, _ = _mk_db(tmp_path)
    for d in ["20261216", "20261217", "20261218"]:
        _ins(conn, d, "error", "异常: TimeoutExpired xx", f"{d} 18:11:00", metric="other_metric")
    items = _degrade_collect_items(conn, [
        {"metric_id": METRIC, "status": "error", "message": "异常: TimeoutExpired zz"}])
    assert items[0]["status"] == "error"


# ---------- 证据用例 2:兜底成功 ok 覆盖让红点可消 ----------

def _patch_get_conn(monkeypatch, db_path):
    """base.log_collect 内部 get_conn 指向临时库(隔离生产 data/sentiment.db)。"""
    def _fake_get_conn():
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        return c
    monkeypatch.setattr(collect_base, "get_conn", _fake_get_conn)


def test_ok_recover_no_prior_error_no_write(tmp_path, monkeypatch):
    """当日无失败记录时不写 ok(防每 10min 一行膨胀)。"""
    conn, p = _mk_db(tmp_path)
    _patch_get_conn(monkeypatch, p)
    assert collect_base.log_collect_ok_recover(conn, "20261218", METRIC, "6/6 成功") is False
    assert conn.execute("SELECT COUNT(*) FROM collect_log WHERE status='ok'").fetchone()[0] == 0
    conn.close()


def test_ok_recover_covers_error_flip(tmp_path, monkeypatch):
    """核心用例:当日 error 后兜底成功 → 补写 ok → collect_health 取「当天最新一条」
    翻转为 ok(红点消警路径;对应线上 18:11 超时 + deploy 段 16 秒兜底传成功场景)。"""
    conn, p = _mk_db(tmp_path)
    _patch_get_conn(monkeypatch, p)
    _ins(conn, "20261218", "error", ROTATING_MSGS[2], "2026-12-18T18:11:42")
    assert collect_base.log_collect_ok_recover(conn, "20261218", METRIC, "6/6 成功(兜底覆盖)") is True
    # collect_health 语义 = 同 metric 当天 ORDER BY run_at DESC 取最新一条(ok 则不出 items)
    latest = conn.execute(
        "SELECT status FROM collect_log WHERE run_date=? AND metric_id=? "
        "ORDER BY run_at DESC LIMIT 1", ("20261218", METRIC)).fetchone()
    assert latest["status"] == "ok", "兜底成功后当天最新一条必须翻转为 ok,红点才可消"
    conn.close()


# ---------- 源码形状守卫:成功分支真的接了恢复调用(L10 教训:遍历分支确认) ----------

def test_intraday_snapshot_wires_ok_recover():
    """intraday_snapshot 成功分支(_ok==_total)必须调用 log_collect_ok_recover,
    且失败分支 log_collect error 原样保留(check_sentiment_r2_upload 解析的轮日志记号不变)。"""
    src = (ROOT / "app" / "collector" / "intraday_snapshot.py").read_text(encoding="utf-8")
    assert "log_collect_ok_recover(" in src, "成功分支必须接 ok 恢复写入"
    assert 'print(f"  [intraday] sentiment R2上传 {_ok}/{_total}", flush=True)' in src, \
        "轮日志汇总行原样保留(链尾 checker 解析)"
    assert '"sentiment R2_upload"' not in src
    assert '"sentiment R2上传 {_ok}/{_total} 失败"' in src, "部分失败仍写 error"


def test_check_sentiment_r2_upload_parse_unaffected(tmp_path):
    """链尾 checker(check_sentiment_r2_upload.py)判据不受影响:轮日志文本不变。"""
    sys.path.insert(0, str(ROOT / "scripts"))
    import check_sentiment_r2_upload as chk  # noqa: E402
    # ok 恢复不改任何 print 行;直接验证 checker 对 6/6 与异常形态的判定不变
    assert chk.parse_round_log("[intraday] sentiment R2上传 6/6") == ("ok", "6/6")
    assert chk.parse_round_log("[intraday] sentiment R2上传 0/6")[0] == "fail"
    assert chk.parse_round_log("... [intraday] sentiment R2上传异常(不阻断采集): TimeoutExpired ...")[0] == "fail"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
