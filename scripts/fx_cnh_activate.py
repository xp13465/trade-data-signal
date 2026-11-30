#!/usr/bin/env python3
"""USD/CNH 已核验激活·段二执行器(2026-11-30, v1.1.22)。

按阶段一/账单方案执行: 备份 -> 回填 as-of usdcnh -> 全史重算 cross/fear/high/low
-> 改写 s.cross/s.fear 信号 -> 重算告警分。所有写操作要求 `FX_ACTIVATION_ENABLED=1`;
`--apply` 缺省=False(dry-run 只打印规模, 不写库)。

用法(云端 REPO 根):
  python scripts/fx_cnh_activate.py snapshot-legacy --out /tmp/fx-legacy-usdcnh.json
  python scripts/fx_cnh_activate.py stage --raw /tmp/fx-sina-day.raw --fetched-at 2026-11-30T22:20:00+08:00
  FX_ACTIVATION_ENABLED=1 python scripts/fx_cnh_activate.py backfill --raw ... --fetched-at ... --start 20141107 --apply
  FX_ACTIVATION_ENABLED=1 python scripts/fx_cnh_activate.py recompute --apply
  FX_ACTIVATION_ENABLED=1 FX_HISTORY_REWRITE_EXPECTED=<运行日> python scripts/fx_cnh_activate.py alerts --start 20150427 --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import resolve_db_path  # noqa: E402
from app.fx_contract import (DAY_URL, HISTORY_START, TZ, VERIFIED_DAY_VERSION,  # noqa: E402
                             asof_rows, extract_day_bars)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(resolve_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def cmd_snapshot_legacy(args):
    """备份旧 usdcnh 行(§25 备份先行): JSON 落盘 + 打印恢复路径。"""
    conn = _connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT date, metric_id, value, source, updated_at FROM daily_metric "
            "WHERE metric_id='usdcnh' OR metric_id LIKE 'usdcnh.%' ORDER BY metric_id, date")]
    finally:
        conn.close()
    out = Path(args.out)
    out.write_text(json.dumps({"db": str(resolve_db_path()), "rows": rows}, ensure_ascii=False), encoding="utf-8")
    legacy = [r for r in rows if r["metric_id"] == "usdcnh"]
    print(json.dumps({"backup": str(out), "rows": len(rows), "legacy_usdcnh": len(legacy),
                      "legacy_range": [legacy[0]["date"], legacy[-1]["date"]] if legacy else None},
                     ensure_ascii=False))
    print("恢复: sqlite3 <db> \"DELETE FROM daily_metric WHERE metric_id LIKE 'usdcnh%';\" 后按 JSON 逐行 INSERT。")


def _load_raw(args):
    text = Path(args.raw).read_text(encoding="utf-8") if args.raw else None
    if text is None:
        from app.collector.fx_daily import fetch_day_raw
        text = fetch_day_raw()
    fetched = datetime.fromisoformat(args.fetched_at)
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=TZ)
    return text, fetched


def cmd_stage(args):
    text, fetched = _load_raw(args)
    bars, excluded, digest = extract_day_bars(text, source_url=DAY_URL, fetched_at=fetched)
    print(json.dumps({"bars": len(bars), "first": min(bars), "last": max(bars),
                      "excluded": excluded, "sha256": digest}, ensure_ascii=False))


def cmd_backfill(args):
    from app.collector.fx_daily import backfill
    text, fetched = _load_raw(args)
    if args.apply:
        print(json.dumps(backfill(text, fetched, args.start), ensure_ascii=False))
        return
    # dry-run: 只算规模, 不写库
    conn = _connect()
    try:
        from app.collector.fx_daily import backfill_dates
        dates = backfill_dates(conn, args.start)
    finally:
        conn.close()
    bars, excluded, digest = extract_day_bars(text, source_url=DAY_URL, fetched_at=fetched)
    rows = asof_rows(bars, dates)
    print(json.dumps({"dry_run": True, "would_write": len(rows), "dates": len(dates),
                      "bars": len(bars), "first_bar": min(bars), "last_bar": max(bars),
                      "first_score_day": rows[0][0] if rows else None,
                      "last_score_day": rows[-1][0] if rows else None,
                      "skipped_no_bar": len(dates) - len(rows), "sha256": digest},
                     ensure_ascii=False))


def cmd_purge_legacy(args):
    """删除未被回填覆盖的旧 CNY/百美元 usdcnh 行(如旧序列的周六行),只动 metric_id='usdcnh'。

    前置: §25 已用 snapshot-legacy 备份 + 回填已写入全部目标日。
    """
    from app.fx_contract import VERIFIED_DAY_VERSION, activation_enabled
    if not activation_enabled():
        raise SystemExit("FX_ACTIVATION_ENABLED 未开启, 拒绝清理旧行")
    import os
    if args.apply and os.environ.get("FX_BACKUP_DONE", "").strip() != "1":
        raise SystemExit("拒绝删除: 未声明已备份。§25 要求先 snapshot-legacy 备份并实测可恢复, "
                         "确认后以 FX_BACKUP_DONE=1 重跑")
    conn = _connect()
    try:
        legacy = [r[0] for r in conn.execute(
            "SELECT date FROM daily_metric WHERE metric_id='usdcnh' AND "
            "(source IS NULL OR json_valid(source)=0 OR json_extract(source,'$.version') IS NOT ?)",
            (VERIFIED_DAY_VERSION,))]
        if not args.apply:
            print(json.dumps({"dry_run": True, "legacy_rows": len(legacy),
                              "first": legacy[0] if legacy else None,
                              "last": legacy[-1] if legacy else None}, ensure_ascii=False))
            return
        conn.execute(
            "DELETE FROM daily_metric WHERE metric_id='usdcnh' AND "
            "(source IS NULL OR json_valid(source)=0 OR json_extract(source,'$.version') IS NOT ?)",
            (VERIFIED_DAY_VERSION,))
        conn.commit()
        print(json.dumps({"deleted": len(legacy)}, ensure_ascii=False))
    finally:
        conn.close()


def cmd_recompute(args):
    from app.fx_contract import activation_enabled
    if not activation_enabled():
        raise SystemExit("FX_ACTIVATION_ENABLED 未开启, 拒绝重算(防误把部分分标成已核验)")
    if not args.apply:
        print(json.dumps({"dry_run": True, "note": "重算将执行 app.compute.runner.run() 全链;加 --apply 执行"}, ensure_ascii=False))
        return
    from app.compute import runner
    print(json.dumps(runner.run(), ensure_ascii=False))


def cmd_alerts_impl(args):
    from app.fx_contract import activation_enabled
    if not activation_enabled():
        raise SystemExit("FX_ACTIVATION_ENABLED 未开启, 拒绝重算告警分")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import export_alert
    if not args.apply:
        df = export_alert.compute_alert_scores(start=args.start)
        print(json.dumps({"dry_run": True, "rows": len(df),
                          "first": str(df.index[0]) if len(df) else None,
                          "last": str(df.index[-1]) if len(df) else None}, ensure_ascii=False))
        return
    n = export_alert.backfill(start=args.start)
    today = datetime.now(TZ).strftime("%Y%m%d")
    export_alert.export_for_date(today)
    print(json.dumps({"backfilled": n}, ensure_ascii=False))


def main():
    p = argparse.ArgumentParser(description="USD/CNH 已核验激活执行器")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("snapshot-legacy")
    s.add_argument("--out", required=True)
    s.set_defaults(fn=cmd_snapshot_legacy)

    for name in ("stage", "backfill"):
        s = sub.add_parser(name)
        s.add_argument("--raw", default=None, help="新浪日线原件路径;缺省实时抓取")
        s.add_argument("--fetched-at", required=True)
        s.add_argument("--start", default="20141107", help="回填起点(预热期从候选首批 2014-11-07 起)")
        s.add_argument("--apply", action="store_true")
        s.set_defaults(fn=cmd_stage if name == "stage" else cmd_backfill)

    s = sub.add_parser("purge-legacy")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(fn=cmd_purge_legacy)

    s = sub.add_parser("recompute")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(fn=cmd_recompute)

    s = sub.add_parser("alerts")
    s.add_argument("--start", default=HISTORY_START)
    s.add_argument("--apply", action="store_true")
    s.set_defaults(fn=cmd_alerts_impl)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()