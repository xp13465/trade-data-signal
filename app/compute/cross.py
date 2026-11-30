"""§6 跨市场综合评分：全指标归一化后去最高/最低，其余均值。"""
import json
from datetime import datetime

import numpy as np
import pandas as pd

from .normalize import normalized
from ..collector.fetchers import load_config
from ..db import get_conn

# 指标分组 -> 中文标签（组成因子 chips 展示用）
GROUP_LABELS = {
    "a_width": "A股宽度",
    "a_fund": "资金面",
    "a_sentiment": "A股情绪",
    "hk": "港股",
    "global": "全球",
    "lhb": "龙虎榜",
    "unlock": "解禁",
    "ipo": "IPO",
    "cov": "可转债",
}


def compute():
    """返回 (score_series, components_df)。

    score_series：全指标归一化(滚动百分位)后去最高/最低取均值。
    components_df：各指标分组的归一化均值（0-100），供组成因子 chips 展示。
    """
    cfg = load_config()
    series = {}
    metric_groups = {}
    for m in cfg.get("metrics", []):
        if m.get("type") != "simple" or not m.get("enabled"):
            continue
        mid = m["id"]
        if mid == "usdcnh":
            import os
            if os.environ.get("FX_ACTIVATION_ENABLED", "").strip().lower() not in ("1", "true", "yes", "on"):
                continue  # 未激活: 缺 FX 直接排除, 绝不按 0/中性补位(HC18 fail-closed)。
        s = normalized(mid)
        if not s.empty:
            series[mid] = s
            metric_groups[mid] = m.get("group", "")
    if not series:
        return pd.Series(dtype=float), pd.DataFrame()
    df = pd.DataFrame(series)

    # 向量化 trim_mean(替代 df.apply trim_mean 逐行,P1-1 AZ29)
    # 原逻辑:dropna -> sort 升序 -> iloc[1:-1] 去最高最低 -> mean;有效值<3 返回 NA
    # 向量化:np.sort 升序(NaN 放最后)+ mask 去首尾 + sum/count
    vals = df.values
    n_valid = (~np.isnan(vals)).sum(axis=1)
    sorted_vals = np.sort(vals, axis=1)  # 升序,NaN 放最后
    n_cols = vals.shape[1]
    j_idx = np.arange(n_cols)
    # mask_keep: 1 <= j < n_valid-1(有效值中去首尾;等价原 iloc[1:-1])
    mask_keep = (j_idx[None, :] >= 1) & (j_idx[None, :] < (n_valid - 1)[:, None])
    keep_sum = np.where(mask_keep, sorted_vals, 0.0).sum(axis=1)
    keep_count = mask_keep.sum(axis=1)
    # n_valid<3 时 keep_count=0,返回 nan(等价原 pd.NA)
    score_arr = np.full(len(df), np.nan)
    valid_rows = keep_count > 0
    score_arr[valid_rows] = keep_sum[valid_rows] / keep_count[valid_rows]
    score = pd.Series(score_arr, index=df.index)

    # 按分组聚合归一化均值（组成因子：展示各市场维度冷热）
    group_cols = {}
    for grp in GROUP_LABELS:
        cols = [mid for mid, g in metric_groups.items() if g == grp]
        if cols:
            group_cols[grp] = df[cols].mean(axis=1, skipna=True)
    components_df = pd.DataFrame(group_cols) if group_cols else pd.DataFrame()

    return score, components_df


def store(score: pd.Series, components_df: pd.DataFrame = None) -> int:
    from ..fx_contract import (active_score_version, activation_enabled, HISTORY_START,
                               score_write_where, verified_usdcnh_dates)
    conn = get_conn()
    now = datetime.now().isoformat()
    ymd = lambda d: d.replace("-", "") if isinstance(d, str) else d.strftime("%Y%m%d")
    active = activation_enabled()
    # fail-closed: 激活后当日必须存在「已核验契约 + 值域合法」的 usdcnh 行, 否则不写完整分
    # (审查 F4: 只认行存在会把 legacy CNY 行也标成 verified, 故判据收敛到 fx_contract 单源)。
    verified_days = verified_usdcnh_dates(conn) if active else set()
    rows = []
    for date, val in score.dropna().items():
        # 激活时的历史修订范围 = B-120(2015-04-27 起);该日之前的已发布分数保持原样。
        if active and ymd(date) < HISTORY_START:
            continue
        if active and ymd(date) not in verified_days:
            continue
        # 口径漂移修复(2026-09-30): 先舍入再判定, 与入库 value 同口径(见 sentiment.store 同款注释)。
        v = round(float(val), 2)
        comps = {}
        if components_df is not None and date in components_df.index:
            for c in components_df.columns:
                cv = components_df.at[date, c]
                if pd.notna(cv):
                    comps[c] = round(float(cv), 2)
        comps["_fx_contract"] = active_score_version()
        comps["_fx_available"] = active  # 激活后=完整评分;未激活=部分分不作完整市场分
        comp_json = json.dumps(comps, ensure_ascii=False)
        rows.append((date, "cross_market", v,
                     int(v < 20), int(v > 80), comp_json, now))
    before = conn.total_changes
    conn.executemany(
        "INSERT INTO score_daily (date, score_id, value, is_freeze, is_overheat, components, updated_at) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(date, score_id) DO UPDATE SET value=excluded.value, "
        "is_freeze=excluded.is_freeze, is_overheat=excluded.is_overheat, "
        "components=excluded.components, updated_at=excluded.updated_at "
        "WHERE " + score_write_where(),
        rows,
    )
    changed = conn.total_changes - before
    conn.commit()
    conn.close()
    return changed
