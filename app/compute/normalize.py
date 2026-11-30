"""归一化与数据加载。"""
from functools import lru_cache

import pandas as pd

from ..db import get_conn
from ..collector.fetchers import STALE_METRIC_IDS, load_config

_WINDOW = 120
_MIN_PERIODS = 10  # 涨停板池等快照指标历史仅近 2 周，放宽 min_periods 让 §4 近期可算，随每日积累稳定


def load_metric_series(metric_id: str) -> pd.Series:
    import os
    if metric_id.startswith("usdcnh.") or (metric_id == "usdcnh" and
            os.environ.get("FX_ACTIVATION_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on")):
        # 非正式 FX 序列(实时报价/候选日线)永不进评分; 正式 usdcnh 仅激活态可读。
        return pd.Series(dtype=float)
    if metric_id in STALE_METRIC_IDS:
        # 陈旧/脏键(2026-11-30 数据卫生批): 与 queries.metric_series 同一份清单。
        return pd.Series(dtype=float)
    conn = get_conn()
    rows = conn.execute(
        "SELECT date, value FROM daily_metric WHERE metric_id=? ORDER BY date", (metric_id,)
    ).fetchall()
    conn.close()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series({r["date"]: r["value"] for r in rows}).sort_index().astype(float)


def load_metric_value(metric_id: str) -> pd.Series:
    """从 daily_metric 取 value 序列（按 date 升序，过滤 NULL），供 signals 算指标买卖点用。

    与 load_metric_series 区别：过滤 value IS NULL（signals 需严格数值序列，避免 NaN 污染 RSI）。
    """
    import os
    if metric_id.startswith("usdcnh.") or (metric_id == "usdcnh" and
            os.environ.get("FX_ACTIVATION_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on")):
        # 非正式 FX 序列(实时报价/候选日线)永不进评分; 正式 usdcnh 仅激活态可读。
        return pd.Series(dtype=float)
    if metric_id in STALE_METRIC_IDS:
        # 陈旧/脏键(2026-11-30 数据卫生批): 与 queries.metric_series 同一份清单。
        return pd.Series(dtype=float)
    conn = get_conn()
    rows = conn.execute(
        "SELECT date, value FROM daily_metric WHERE metric_id=? AND value IS NOT NULL ORDER BY date",
        (metric_id,),
    ).fetchall()
    conn.close()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series({r["date"]: r["value"] for r in rows}).sort_index().astype(float)


def load_score_value(score_id: str) -> pd.Series:
    """从 score_daily 取 value 序列（按 date 升序，过滤 NULL），供 signals 算情绪分买卖点用。"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT date, value, components FROM score_daily WHERE score_id=? AND value IS NOT NULL ORDER BY date",
        (score_id,),
    ).fetchall()
    conn.close()
    if score_id in ("cross_market", "fear_greed", "high_alert", "low_alert"):
        from ..fx_contract import guard_score
        rows = [guard_score(r) for r in rows]
        rows = [r for r in rows if r["value"] is not None]
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series({r["date"]: r["value"] for r in rows}).sort_index().astype(float)


def load_index_high(index_id: str) -> pd.Series:
    """近 N 日最高价序列（D1 卖点用 high-based，必须用 high 不用 close 以捕捉盘中真实波峰）。"""
    conn = get_conn()
    rows = conn.execute(
        "SELECT date, high FROM index_daily WHERE index_id=? AND high IS NOT NULL ORDER BY date",
        (index_id,),
    ).fetchall()
    conn.close()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series({r["date"]: r["high"] for r in rows}).sort_index().astype(float)


def load_index_close(index_id: str) -> pd.Series:
    conn = get_conn()
    rows = conn.execute(
        "SELECT date, close FROM index_daily WHERE index_id=? AND close IS NOT NULL ORDER BY date",
        (index_id,),
    ).fetchall()
    conn.close()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series({r["date"]: r["close"] for r in rows}).sort_index().astype(float)


def load_index_amount(index_id: str) -> pd.Series:
    conn = get_conn()
    rows = conn.execute(
        "SELECT date, amount FROM index_daily WHERE index_id=? AND amount IS NOT NULL ORDER BY date",
        (index_id,),
    ).fetchall()
    conn.close()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series({r["date"]: r["amount"] for r in rows}).sort_index().astype(float)


def directions() -> dict:
    cfg = load_config()
    return {m["id"]: m.get("direction", "neutral") for m in cfg.get("metrics", [])}


# 缓存 directions 结果:normalized() 在 cross.compute() 循环里被调 40 次,
# 每次触发 directions()->load_config() 读 yaml,40 次文件 IO 重复无意义。
# 进程级缓存(config 在单次 export/runner 运行内不变),首次计算后复用。
# P1-2 AZ36: 40 次 load_config -> 1 次
directions = lru_cache(maxsize=1)(directions)


def rolling_percentile(s: pd.Series, window: int = _WINDOW, min_periods: int = _MIN_PERIODS) -> pd.Series:
    """0–100 滚动百分位；不足 min_periods 返回 NaN。"""
    if s.empty:
        return s
    return s.rolling(window, min_periods=min_periods).rank(pct=True) * 100


def normalized(metric_id: str, window: int = _WINDOW) -> pd.Series:
    """加载指标 → 滚动百分位 0–100 → 方向调整（negative 取反）。"""
    s = load_metric_series(metric_id)
    if s.empty:
        return s
    p = rolling_percentile(s, window)
    if directions().get(metric_id, "neutral") == "negative":
        p = 100 - p
    return p
