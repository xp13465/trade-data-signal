#!/usr/bin/env python3
"""USD/CNH 激活后观察锚点机检(D1/D2/D3/D4/D5/R11)。

只读; 失败项以非零退出(可挂 CI/部署链或人工段二验收)。
  python scripts/check_fx_activation.py [--date 20261028] [--expect cross=55.5117,fear=55.27,high=29.3835,low=81.0303]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import resolve_db_path  # noqa: E402
from app.fx_contract import (HISTORY_START, MAX_STALENESS_DAYS, VERIFIED_DAY_VERSION,  # noqa: E402
                             VERIFIED_SCORE_VERSION, VERIFIED_VALUE_RANGE)
import sqlite3  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / "static-site" / "data"


def _fail(res, name, detail):
    res.append({"check": name, "ok": False, "detail": detail})


def _ok(res, name, detail):
    res.append({"check": name, "ok": True, "detail": detail})


def check_usdcnh(conn, res):
    rows = conn.execute(
        "SELECT date, value, source FROM daily_metric WHERE metric_id='usdcnh' ORDER BY date").fetchall()
    if not rows:
        _fail(res, "R11_usdcnh_present", "no usdcnh rows")
        return
    bad_range, bad_src, stale = [], [], []
    for date, value, source in rows:
        if value is None or not (VERIFIED_VALUE_RANGE[0] <= float(value) <= VERIFIED_VALUE_RANGE[1]):
            bad_range.append((date, value))
            continue
        try:
            meta = json.loads(source or "{}")
        except ValueError:
            meta = {}
        if meta.get("version") != VERIFIED_DAY_VERSION:
            bad_src.append(date)
            continue
        bar = meta.get("bar_date")
        if not bar or bar >= date:
            _fail(res, "D2_asof_strictly_earlier", f"{date} bar={bar}")
        gap = (datetime.strptime(date, "%Y%m%d") - datetime.strptime(bar, "%Y%m%d")).days
        if gap > MAX_STALENESS_DAYS:
            stale.append((date, bar, gap))
    if len(bad_range) > 100:
        _fail(res, "R11_value_range", f"{len(bad_range)} rows outside {VERIFIED_VALUE_RANGE}: {bad_range[:5]}")
    elif bad_range:
        # 预热期(2014-11 之前)允许无值; 其余越界一律报
        late = [r for r in bad_range if r[0] >= HISTORY_START]
        (_fail if late else _ok)(res, "R11_value_range",
                                 f"out_of_range={len(bad_range)} (>= {HISTORY_START}: {len(late)})")
    else:
        _ok(res, "R11_value_range", f"{len(rows)} rows all inside {VERIFIED_VALUE_RANGE}")
    if bad_src:
        _fail(res, "R11_source_version", f"{len(bad_src)} rows missing {VERIFIED_DAY_VERSION}: {bad_src[:5]}")
    else:
        _ok(res, "R11_source_version", "all rows carry verified day contract")
    if stale:
        _fail(res, "D2_max_staleness", f"{len(stale)} rows gap>{MAX_STALENESS_DAYS}d: {stale[:5]}")
    else:
        _ok(res, "D2_max_staleness", f"max gap <= {MAX_STALENESS_DAYS}d")
    first = next((r[0] for r in rows if r[0] >= HISTORY_START), None)
    # 审查 F13: 必须真断言(此前无论 None 都 PASS)。
    (_fail if first is None else _ok)(
        res, "D2_first_score_day", f"first row >= {HISTORY_START}: {first}; total={len(rows)}")


def check_scores(conn, res, date, expect):
    got = {}
    for score_id, value, comp in conn.execute(
            "SELECT score_id, value, components FROM score_daily "
            "WHERE date=? AND score_id IN ('cross_market','fear_greed','high_alert','low_alert')", (date,)):
        meta = {}
        try:
            meta = json.loads(comp or "{}")
        except ValueError:
            pass
        got[score_id] = {"value": value, "contract": meta.get("_fx_contract"),
                         "available": meta.get("_fx_available")}
    if not got:
        _fail(res, "D1_scores_present", f"no four scores on {date}")
        return
    wrong = {k: v for k, v in got.items()
             if v["contract"] != VERIFIED_SCORE_VERSION or v["available"] is not True}
    (_fail if wrong else _ok)(res, "D1_verified_contract", json.dumps(got, ensure_ascii=False))
    _alias = {"cross": "cross_market", "fear": "fear_greed",
              "high": "high_alert", "low": "low_alert"}
    for key, want in (expect or {}).items():
        actual = (got.get(_alias.get(key, key)) or {}).get("value")
        ok = actual is not None and abs(float(actual) - float(want)) < 0.0051
        (_ok if ok else _fail)(res, f"D1_{key}", f"actual={actual} expect={want}")


def check_summary(res):
    p = STATIC / "summary_history.json"
    if not p.exists():
        _fail(res, "D4_summary_history", f"{p} missing")
        return
    data = json.loads(p.read_text(encoding="utf-8"))
    items = data.get("items") if isinstance(data, dict) else data
    recent = (items or [])[:7]
    bad = [it.get("date") for it in recent if it.get("fx_contract") != VERIFIED_SCORE_VERSION]
    (_fail if bad else _ok)(res, "D4_summary_contract",
                            f"recent7 verified={len(recent)-len(bad)}/{len(recent)} bad={bad}")


def check_sentiment_all(res):
    p = STATIC / "sentiment-all.json"
    if not p.exists():
        _fail(res, "D5_sentiment_all", f"{p} missing")
        return
    data = json.loads(p.read_text(encoding="utf-8"))
    cross = data.get("cross_market") or []
    dates = [r.get("date") for r in cross if r.get("date")]
    # 审查 F13: 收紧断言——点数下限(全史应 >1000) + 最早日期 <= 2010-01-04 起点附近 + 末点非空。
    ok_points = len(cross) > 1000
    ok_range = bool(dates) and dates[0] <= "20100104" and dates[-1] is not None
    ok_tail = bool(cross) and cross[-1].get("value") is not None
    bad = []
    if not ok_points:
        bad.append(f"points={len(cross)}<=1000")
    if not ok_range:
        bad.append(f"range={dates[0] if dates else None}..{dates[-1] if dates else None}")
    if not ok_tail:
        bad.append("last point null")
    if cross and all(r.get("value") is None for r in cross[-30:]):
        bad.append("last 30 cross points all null")
    (_fail if bad else _ok)(res, "D5_sentiment_all",
                            f"cross points={len(cross)} range={dates[0] if dates else None}.."
                            f"{dates[-1] if dates else None} {';'.join(bad)}")


def check_freshness(conn, res):
    """F9 每日新鲜度: 最新已核验 usdcnh 行距今不得超过缺失上限(超=真停更, 交 deploy 阻断)。"""
    from datetime import datetime as _dt
    row = conn.execute("SELECT max(date) FROM daily_metric WHERE metric_id='usdcnh' AND value IS NOT NULL").fetchone()
    latest = row[0] if row else None
    if not latest:
        _fail(res, "F9_freshness", "no usdcnh rows")
        return
    gap = (_dt.now() - _dt.strptime(latest, "%Y%m%d")).days
    (_fail if gap > MAX_STALENESS_DAYS else _ok)(
        res, "F9_freshness", f"latest={latest} gap={gap}d (允许 <= {MAX_STALENESS_DAYS}d)")


def check_alert(res):
    p = STATIC / "alert.json"
    if not p.exists():
        _fail(res, "D3_alert", f"{p} missing")
        return
    data = json.loads(p.read_text(encoding="utf-8"))
    hist = data.get("history") or []
    conn = sqlite3.connect(resolve_db_path())
    conn.row_factory = sqlite3.Row
    try:
        mism = []
        for item in hist:
            row = conn.execute("SELECT value FROM score_daily WHERE date=? AND score_id=?",
                               (item.get("date"), "high_alert" if item.get("type") == "high" else "low_alert")).fetchone()
            if not row or row["value"] is None:
                mism.append((item.get("date"), item.get("score"), None))
                continue
            if abs(float(row["value"]) - float(item.get("score"))) > 0.011:
                mism.append((item.get("date"), item.get("score"), row["value"]))
    finally:
        conn.close()
    (_fail if mism else _ok)(res, "D3_alert_history_consistent",
                             f"items={len(hist)} mismatches={mism[:5]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="D1 对照日(缺省=数据库内 cross 最新日)")
    ap.add_argument("--expect", default="", help="cross=..,fear=..,high=..,low=..")
    ap.add_argument("--freshness", action="store_true",
                    help="只跑 R11 汇率契约 + F9 新鲜度(deploy 链每日闸门用)")
    args = ap.parse_args()
    expect = {}
    for part in filter(None, args.expect.split(",")):
        k, v = part.split("=", 1)
        expect[k.strip()] = float(v)

    conn = sqlite3.connect(resolve_db_path())
    conn.row_factory = sqlite3.Row
    res = []
    try:
        check_usdcnh(conn, res)
        if args.freshness:
            check_freshness(conn, res)
            failed = [r for r in res if not r["ok"]]
            print(json.dumps(res, ensure_ascii=False, indent=1))
            print(f"FX freshness checks: {len(res)-len(failed)} passed, {len(failed)} failed")
            return 1 if failed else 0
        date = args.date
        if not date:
            row = conn.execute("SELECT max(date) AS d FROM score_daily WHERE score_id='cross_market'").fetchone()
            date = row["d"] if row else None
        if date:
            check_scores(conn, res, date, expect)
        check_alert(res)
    finally:
        conn.close()
    check_summary(res)
    check_sentiment_all(res)

    failed = [r for r in res if not r["ok"]]
    print(json.dumps(res, ensure_ascii=False, indent=1))
    print(f"FX activation checks: {len(res)-len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())