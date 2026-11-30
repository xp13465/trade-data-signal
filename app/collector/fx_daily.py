"""USD/CNH 已核验日线专用写库(2026-11-30 激活, v1.1.22)。

与 HC18 隔离期的 `fx_history.py`(离线候选导入)区分:
  · 本模块把「严格早于评分日的最近一根日 K」按 as-of 映射写入 `daily_metric(metric_id='usdcnh')`,
    评分日 D 写 bar D-1 的收盘 —— 防前视硬要求(§5.1⑥)。
  · 只写正式 `usdcnh` 指标;`usdcnh.*`(实时报价/候选序列)永不进评分。
  · 只在 `FX_ACTIVATION_ENABLED=1` 时允许写;否则一律拒绝(回退安全)。
  · 数据源 = 新浪 fx_susdcnh 日线(唯一 canonical),东财只作监控不作 fallback。

日常调用: runner 的 metrics 采集步(update_all 17:50)会先写当日 as-of 行, 再算 cross/fear;
另配 06:45 独立采集(scripts/fx_cnh_daily.sh)让白天页面也能拿到最新完整 bar。
"""
from __future__ import annotations

import urllib.request
from datetime import datetime

from ..db import get_conn
from ..fx_contract import (DAY_URL, TZ, activation_enabled, asof_rows,
                           extract_day_bars, write_verified_rows)

_UA = "Mozilla/5.0"


def fetch_day_raw(timeout: int = 20) -> str:
    """拉取新浪日线原件(只读 GET)。"""
    req = urllib.request.Request(DAY_URL, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (固定 https URL)
        return resp.read().decode("utf-8", "replace")


def backfill_dates(conn, start: str) -> list[str]:
    """回填目标日期 = A 股交易日(index_daily sh) ∪ 已发布分数日期(cross/fear)。

    后者覆盖历史上因旧 usdcnh 周末行而产生的非交易日分数行, 保证重算范围与已发布范围一致。
    """
    dates = {r[0] for r in conn.execute(
        "SELECT date FROM index_daily WHERE index_id='sh' AND date >= ?", (start,))}
    dates |= {r[0] for r in conn.execute(
        "SELECT date FROM score_daily WHERE score_id IN ('cross_market','fear_greed') AND date >= ?",
        (start,))}
    return sorted(dates)


def collect_daily(now: datetime | None = None, raw_text: str | None = None) -> tuple[int, str]:
    """写「今天」的 as-of usdcnh 行。返回 (写入行数, 说明)。

    只在 A 股交易日写(审查: 节假日/周末不自造评分日行); 交易日判定走 app.calendar 单源。
    """
    if not activation_enabled():
        return 0, "FX_ACTIVATION_ENABLED 未开启, 拒绝写已核验 usdcnh"
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        raise ValueError("timezone_required")
    today = now.astimezone(TZ).strftime("%Y%m%d")
    from ..calendar import last_trading_day
    if last_trading_day(now.astimezone(TZ).date()) != today:
        return 0, "非 A 股交易日, 不写评分日行"
    text = raw_text if raw_text is not None else fetch_day_raw()
    bars, _excluded, digest = extract_day_bars(text, source_url=DAY_URL, fetched_at=now)
    rows = asof_rows(bars, [today])
    if not rows:
        return 0, f"无可用 as-of bar(最新源日={max(bars) if bars else None})"
    conn = get_conn()
    try:
        n = write_verified_rows(conn, rows, source_url=DAY_URL, fetched_at=now, payload_sha256=digest)
    finally:
        conn.close()
    _day, bar_day, value = rows[0]
    return n, f"as-of bar={bar_day} close={value}"


def backfill(raw_text: str, fetched_at: datetime, start: str) -> dict:
    """一次性全史回填: 按 as-of 映射写 [start, 最新bar] 的 usdcnh 行(不重算分数)。"""
    if not activation_enabled():
        raise RuntimeError("FX_ACTIVATION_ENABLED 未开启, 拒绝回填已核验 usdcnh")
    bars, excluded, digest = extract_day_bars(raw_text, source_url=DAY_URL, fetched_at=fetched_at)
    conn = get_conn()
    try:
        dates = backfill_dates(conn, start)
        rows = asof_rows(bars, dates)
        n = write_verified_rows(conn, rows, source_url=DAY_URL, fetched_at=fetched_at,
                                payload_sha256=digest)
    finally:
        conn.close()
    return {"written": n, "bar_count": len(bars), "date_count": len(dates),
            "first_bar": min(bars) if bars else None, "last_bar": max(bars) if bars else None,
            "skipped_no_bar": len(dates) - len(rows), "excluded_dates": excluded,
            "payload_sha256": digest}


def main(argv=None) -> int:
    """独立采集入口(scripts/fx_cnh_daily.sh 调用): 06:45 起跑, 失败按间隔重试至 09:00。

    计时有界: 每次尝试打印一行 JSON; 成功写库即退出 0; 到 deadline 仍未成功退出 1(交
    调度监控看门狗)。非交易日直接退出 0(无事可做, 不算失败)。
    """
    import argparse
    import json
    import time

    ap = argparse.ArgumentParser(description="USD/CNH 已核验日线采集(06:45 起, 重试至 09:00)")
    ap.add_argument("--interval", type=int, default=600, help="重试间隔秒(默认 10 分钟)")
    ap.add_argument("--deadline", default="09:00", help="北京时区截止时间 HH:MM")
    args = ap.parse_args(argv)
    hh, mm = (int(x) for x in args.deadline.split(":"))
    while True:
        now = datetime.now(TZ)
        try:
            n, msg = collect_daily(now=now)
        except Exception as exc:  # noqa: BLE001  网络/解析异常都走重试
            n, msg = 0, f"{type(exc).__name__}: {exc}"
        print(json.dumps({"at": now.isoformat(), "written": n, "msg": msg}, ensure_ascii=False), flush=True)
        if n:
            return 0
        if "非 A 股交易日" in msg or "未开启" in msg:
            return 0
        deadline_at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now >= deadline_at:
            return 1
        time.sleep(min(args.interval, max(30, int((deadline_at - now).total_seconds()))))


if __name__ == "__main__":
    raise SystemExit(main())