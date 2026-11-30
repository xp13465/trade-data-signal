"""一句话市场总结：规则引擎生成每日市场摘要。

读取当日所有可用数据，生成一段话总结，散户型用户扫一眼概览即可了解当日行情。
数据源：情绪分、恐贪指数、涨跌家数、成交额、涨跌停、主要指数、买卖点、新高新低、均线排列。
"""

from ..db import get_conn
from ..calendar import last_trading_day
import datetime as dt

# score_id -> 中文名（用于一句话总结里冰点提示，避免代码字段直接暴露给用户）。
# 与前端 _INDEX_NAME_MAP 含义一致，这里去掉"分"后缀以适配"❗{name}冰点(xx分)"句式。
_SCORE_ID_CN = {
    "a_sentiment": "A股情绪",
    "cross_market": "跨市场情绪",
    "fear_greed": "恐贪指数",
    "sentiment_sz50": "上证50情绪",
    "sentiment_hs300": "沪深300情绪",
    "sentiment_csi500": "中证500情绪",
    "sentiment_csi1000": "中证1000情绪",
    "sentiment_cyb": "创业板情绪",
    "sentiment_kc50": "科创50情绪",
    "low_alert": "低位机会",
}


def _score_id_cn(score_id: str) -> str:
    """score_id 代码转中文名，未知 id 原样返回。"""
    return _SCORE_ID_CN.get(score_id, score_id)


def _sentiment_desc(score: float) -> str:
    """情绪分 → 描述。"""
    if score <= 20:
        return "极度悲观"
    elif score <= 35:
        return "情绪低迷"
    elif score <= 45:
        return "偏谨慎"
    elif score <= 55:
        return "情绪平稳"
    elif score <= 70:
        return "情绪回暖"
    elif score <= 85:
        return "乐观积极"
    else:
        return "情绪亢奋"


def _volume_desc(amount: float, avg_amount: float) -> str:
    """成交额对比近5日均值 → 量能描述。"""
    if avg_amount <= 0:
        return "量能未知"
    ratio = amount / avg_amount
    if ratio >= 1.3:
        return "显著放量"
    elif ratio >= 1.1:
        return "温和放量"
    elif ratio <= 0.7:
        return "显著缩量"
    elif ratio <= 0.9:
        return "温和缩量"
    else:
        return "量能平稳"


def _pct_sign(v: float) -> str:
    return "+" if v >= 0 else ""


# ============ 大盘状态四档判定(展示层) ============
# 调研定稿(2026-08-17, docs/market-state/market-state-analysis.md, 沪深300 全史 5972 交易日回测):
#   牛市·主升: 价>MA200 且 多头排列(MA20>MA60>MA120)
#   上升期:    价>MA200 且 非多头(均线纠缠)
#   下降期:    价<MA200 且 非空头
#   熊市·主跌: 价<MA200 且 空头排列(MA20<MA60<MA120)
# 区分度(牛侧 vs 熊侧 追关注胜率 54.9% vs 44.8%, 净利 +31.9万 vs -6.2万; hs300 未来20d +1.62% vs -0.11%)。
# 仅展示层(首页 chips/tooltip + 收盘邮件文案)，不参与任何过滤/回测/凯利默认组合(§5.4/§23.7 冻结)。


def _market_state_of(conn, date: str, est_close: float | None = None) -> dict | None:
    """沪深300 四档大盘状态判定(复用 index_daily hs300 读库，MA 用含当日最近 w 根收盘均值)。

    返回 {tier, desc, close, ma20, ma60, ma120, ma200, wave_ref[, est]} 或 None(数据不足)。
    纯展示层，不参与任何过滤/回测。

    est_close(盘中预估实时价)提供时：判定用价 c=est_close(今日实时价)，但 MA 序列
    (m20/m60/m120/m200)仍用 state_date=昨日(最近已收盘交易日)的 idx 值——当日日线未走完，
    均线不更新，只换判定价；返回 dict 增加 "est": True 标记盘中预估档位。"""
    rows = conn.execute(
        "SELECT date, close FROM index_daily WHERE index_id='hs300' "
        "AND close IS NOT NULL ORDER BY date"
    ).fetchall()
    if not rows:
        return None
    dates = [r["date"] for r in rows]
    closes = [r["close"] for r in rows]
    n = len(dates)
    rows = conn.execute(
        "SELECT date, close FROM index_daily WHERE index_id='hs300' "
        "AND close IS NOT NULL ORDER BY date"
    ).fetchall()
    if not rows:
        return None
    dates = [r["date"] for r in rows]
    closes = [r["close"] for r in rows]
    n = len(dates)

    def ma(w: int, i: int) -> float | None:
        if i < w - 1:
            return None
        return sum(closes[i - w + 1: i + 1]) / w

    # 盘中快照仅含当日单点，均线态用"昨日收盘"(与 _ai_macro_build_market_state 取 ≤date 最近完整态同精神)。
    _now = dt.datetime.now()
    state_date = date
    if est_close is not None:
        # 盘中预估(est_close)：MA 必须用"最近已收盘交易日"(严格早于 date 的最后一日)的 idx，
        # 因为盘中快照已把当日实时价反哺进 index_daily(date 当日有行)，若用 date 当日 idx 会把
        # 未走完的当日单点算进均线。只换判定价 c=est_close，均线不更新。
        import bisect as _bisect
        _bi = _bisect.bisect_left(dates, date) - 1
        if _bi < 0:
            return None
        state_date = dates[_bi]
    elif date == _now.strftime("%Y%m%d") and _now.hour < 15:
        state_date = dates[-1] if dates[-1] < date else state_date  # 昨日(最近已收盘交易日)

    # 取 ≤ state_date 最近一个有完整 MA200 的交易日
    import bisect
    idx = bisect.bisect_right(dates, state_date) - 1
    while idx >= 0:
        c = closes[idx]
        m20 = ma(20, idx)
        m60 = ma(60, idx)
        m120 = ma(120, idx)
        m200 = ma(200, idx)
        if m20 is not None and m60 is not None and m120 is not None and m200 is not None:
            break
        idx -= 1
    if idx < 0:
        return None
    d = dates[idx]
    # 盘中预估：判定价换为今日实时价(est_close)，MA 仍取 state_date=昨日的 idx 值
    c = closes[idx] if est_close is None else est_close
    m20, m60, m120, m200 = ma(20, idx), ma(60, idx), ma(120, idx), ma(200, idx)
    bull = m20 > m60 > m120
    bear = m20 < m60 < m120

    if c > m200 and bull:
        tier, desc = "牛市·主升", "价在年线(MA200)上方且均线多头排列(MA20>MA60>MA120)，趋势主升"
    elif c > m200:
        tier, desc = "上升期", "价在年线(MA200)上方但均线纠缠(未多头排列)，上升蓄势"
    elif c < m200 and bear:
        tier, desc = "熊市·主跌", "价在年线(MA200)下方且均线空头排列(MA20<MA60<MA120)，趋势主跌"
    elif c < m200:
        tier, desc = "下降期", "价在年线(MA200)下方但均线纠缠(未空头排列)，下降过渡"
    else:  # c == m200 极端情形
        tier, desc = "上升期", "价在年线(MA200)附近，均线纠缠"

    wave_ref = _wave_ref(d, c, m20, m60, m120, m200, closes, dates, idx)
    return {
        "tier": tier,
        "desc": desc,
        "close": round(c, 2),
        "ma20": round(m20, 2),
        "ma60": round(m60, 2),
        "ma120": round(m120, 2),
        "ma200": round(m200, 2),
        "wave_ref": wave_ref,
        "est": est_close is not None,  # 盘中预估档位标记(est_close 提供时为 True)
        "date": d,  # 判定所用收盘交易日(state_date，盘中=昨日最近已收盘交易日)
    }


def _wave_ref(d: str, c: float, m20: float, m60: float, m120: float,
              m200: float, closes: list, dates: list, idx: int) -> str:
    """波浪理论弱叙事参考(纯叙事，非硬信号)。
    锚点: 相对年线位置 + 距近 250 日前高回撤 vs 斐波那契 0.382/0.618 + 连续在年线侧天数。
    字符串内标注「主观参考，非硬信号」。"""
    vs_year = (c / m200 - 1) * 100 if m200 else 0.0

    # 距近 250 日前高回撤
    drawdown = None
    seg = closes[max(0, idx - 249): idx + 1]
    if seg:
        high = max(seg)
        drawdown = (c / high - 1) * 100 if high else None

    # 连续在年线侧天数(截至 idx，含当日)
    run = 0
    j = idx
    above = c > m200
    while j >= 0:
        mj = sum(closes[j - 199: j + 1]) / 200 if j >= 199 else None
        if mj is None:
            break
        if (closes[j] > mj) != above:
            break
        run += 1
        j -= 1

    bull = m20 > m60 > m120
    bear = m20 < m60 < m120

    # 斐波那契位判定
    fib = ""
    if drawdown is not None:
        if drawdown <= -61.8:
            fib = "已深回撤接近斐波那契 0.618 关键位"
        elif drawdown <= -38.2:
            fib = "回撤接近斐波那契 0.382 关键位"
        else:
            fib = f"距近期高点回撤约{abs(drawdown):.1f}%(未到 0.382 关键位，仍处相对高位区)"

    if bull and c > m200:
        return (f"若按波浪框架，当前接近主升(第 3 浪)特征：价在年线上方 {vs_year:+.1f}%，"
                f"多头排列强化趋势；{fib}。主观参考，非硬信号。")
    if c > m200:
        return (f"若按波浪框架，当前为突破年线后的上升期(或处第 1-2 浪蓄势)：价在年线上方 {vs_year:+.1f}%，"
                f"连续{run}日站上年线，均线尚未多头排列；{fib}。主观参考，非硬信号。")
    if bear and c < m200:
        return (f"若按波浪框架，当前接近主跌(第 C 浪/5 浪)特征：价在年线下方 {vs_year:+.1f}%，"
                f"空头排列强化下行；{fib}。主观参考，非硬信号。")
    if c < m200:
        return (f"若按波浪框架，当前为年线下方的下降期(或处调整尾声/主跌前过渡)：价在年线下方 {vs_year:+.1f}%，"
                f"连续{run}日处于年线下方，均线尚未空头排列；{fib}。主观参考，非硬信号。")
    return f"若按波浪框架，当前在年线附近纠缠。主观参考，非硬信号。"


def generate_summary(date: str | None = None) -> dict:
    """生成一句话市场总结。

    参数:
        date: 目标日期 (YYYYMMDD)，默认最新交易日

    返回:
        {date, summary, summary_short, sentiment_label, sentiment_score,
         fear_greed_value, fear_greed_label, volume_label, sh_pct,
         up_count, down_count, zt_count, dt_count, buy_count, sell_count,
         buy_sentiment_count, sell_sentiment_count,
         nh_count, nl_count, ma_bullish, ma_bearish, top_industries: [...]}
    """
    conn = get_conn()

    if date is None:
        date = last_trading_day()

    # 若该日尚无情绪分数据（今天还没跑），回退到最近有 a_sentiment 的日期。
    # 这样保证一句话总结基于"最近有数据"的交易日，而非空数据的今天。
    if conn.execute(
        "SELECT 1 FROM score_daily WHERE score_id='a_sentiment' AND date=?",
        (date,),
    ).fetchone() is None:
        latest = conn.execute(
            "SELECT date FROM score_daily WHERE score_id='a_sentiment' ORDER BY date DESC LIMIT 1"
        ).fetchone()
        if latest:
            date = latest["date"]

    # ---- 1. 情绪分 + 恐贪指数 ----
    score_row = conn.execute(
        "SELECT value FROM score_daily WHERE score_id='a_sentiment' AND date=?",
        (date,),
    ).fetchone()
    sentiment_score = score_row["value"] if score_row else None
    sentiment_desc_str = _sentiment_desc(sentiment_score) if sentiment_score is not None else "情绪未知"

    fg_row = conn.execute(
        "SELECT value, components FROM score_daily WHERE score_id='fear_greed' AND date=?",
        (date,),
    ).fetchone()
    from ..fx_contract import guard_score
    fg_value = guard_score(fg_row)["value"] if fg_row else None
    fg_label = ""
    if fg_value is not None:
        if fg_value <= 25:
            fg_label = "极度恐惧"
        elif fg_value <= 40:
            fg_label = "恐惧"
        elif fg_value <= 60:
            fg_label = "中性"
        elif fg_value <= 75:
            fg_label = "贪婪"
        else:
            fg_label = "极度贪婪"

    # 冰点检查
    from ..fx_contract import filter_signals, guard_score, active_score_version
    freeze_rows = conn.execute(
        "SELECT score_id, value, components FROM score_daily WHERE date=? AND is_freeze=1", (date,)
    ).fetchall()
    freeze_row = next((r for r in freeze_rows if r["score_id"] not in ("cross_market", "fear_greed", "high_alert", "low_alert") or guard_score(r)["value"] is not None), None)
    is_freeze = freeze_row is not None
    freeze_info = f"❗{_score_id_cn(freeze_row['score_id'])}冰点({freeze_row['value']:.0f}分)" if freeze_row else ""

    # ---- 2. 上证指数涨跌 ----
    sh_row = conn.execute(
        "SELECT pct_change, close FROM index_daily WHERE index_id='sh' AND date=?",
        (date,),
    ).fetchone()
    sh_pct = sh_row["pct_change"] if sh_row else None
    sh_close = sh_row["close"] if sh_row else None
    direction = "涨" if (sh_pct or 0) >= 0 else "跌"

    # ---- 3. 涨跌家数 + 涨停跌停 ----
    up_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_width_up_count' AND date=?",
        (date,),
    ).fetchone()
    down_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_width_down_count' AND date=?",
        (date,),
    ).fetchone()
    up_count = int(up_row["value"]) if up_row and up_row["value"] is not None else 0
    down_count = int(down_row["value"]) if down_row and down_row["value"] is not None else 0
    total = up_count + down_count

    if total > 0:
        up_ratio = up_count / total
        if up_ratio >= 0.8:
            width_desc = "普涨"
        elif up_ratio >= 0.6:
            width_desc = "多数上涨"
        elif up_ratio >= 0.4:
            width_desc = "涨跌互现"
        elif up_ratio >= 0.2:
            width_desc = "多数下跌"
        else:
            width_desc = "普跌"
    else:
        width_desc = "涨跌未知"

    zt_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_width_zt_count' AND date=?",
        (date,),
    ).fetchone()
    dt_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_width_dt_count' AND date=?",
        (date,),
    ).fetchone()
    zt_count = int(zt_row["value"]) if zt_row and zt_row["value"] is not None else 0
    dt_count = int(dt_row["value"]) if dt_row and dt_row["value"] is not None else 0

    # ---- 4. 成交额量能 ----
    amount_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_amount' AND date=?",
        (date,),
    ).fetchone()
    amount = amount_row["value"] if amount_row else None

    avg_rows = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_amount' AND date < ? "
        "ORDER BY date DESC LIMIT 5",
        (date,),
    ).fetchall()
    avg_amount = 0.0
    if avg_rows:
        avg_amount = sum(r["value"] for r in avg_rows if r["value"]) / len(avg_rows)

    vol_label = _volume_desc(amount, avg_amount) if amount else "成交额未知"
    vol_display = f"{amount:.0f}亿" if amount else ""

    # ---- 5. 买卖点信号 ----
    # 2026-08-11 口径分层（对齐 queries.py 方案B 2026-07-20）：
    #   buy_count/sell_count 只算真实指数可交易信号（index_id NOT LIKE 's.%'），
    #   与首页 signals_today 的 s.* 过滤口径一致；s.*（情绪分 0-100 衍生指标，
    #   非可交易标的）单独统计到 buy_sentiment_count/sell_sentiment_count，
    #   避免情绪分模拟信号混入"卖点 N 个"误导用户（810 实查 sell 5 条全 s.*）。
    rows = filter_signals(conn.execute(
        "SELECT index_id, signal, reason FROM signal_daily WHERE date=?", (date,)).fetchall())
    buy_count = sum(r["signal"] == "buy" and not r["index_id"].startswith("s.") for r in rows)
    buy_aux_count = sum(r["signal"] == "buy_aux" and not r["index_id"].startswith("s.") for r in rows)
    sell_count = sum(r["signal"] == "sell" and not r["index_id"].startswith("s.") for r in rows)
    buy_sentiment_count = sum(r["signal"] in ("buy", "buy_aux") and r["index_id"].startswith("s.") for r in rows)
    sell_sentiment_count = sum(r["signal"] == "sell" and r["index_id"].startswith("s.") for r in rows)
    total_buy = (buy_count or 0) + (buy_aux_count or 0)
    sell_n = sell_count or 0
    total_buy_sentiment = (buy_sentiment_count or 0) + (sell_sentiment_count or 0)

    signal_desc = ""
    if total_buy > 0 and sell_n > 0:
        signal_desc = f"共{total_buy}个买点、{sell_n}个卖点"
    elif total_buy > 0:
        signal_desc = f"出现{total_buy}个买点信号，无卖点"
    elif sell_n > 0:
        signal_desc = f"出现{sell_n}个卖点信号，无买点"

    # ---- 6. 新高新低 ----
    nhnl_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_nhnl_52w' AND date=?",
        (date,),
    ).fetchone()
    nh_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_nh_52w' AND date=?",
        (date,),
    ).fetchone()
    nl_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_nl_52w' AND date=?",
        (date,),
    ).fetchone()
    nhnl = int(nhnl_row["value"]) if nhnl_row and nhnl_row["value"] is not None else 0
    nh = int(nh_row["value"]) if nh_row and nh_row["value"] is not None else 0
    nl = int(nl_row["value"]) if nl_row and nl_row["value"] is not None else 0

    nhnl_desc = ""
    if nh > 0 and nl == 0:
        nhnl_desc = f"{nh}个指数创年度新高，市场内在强势"
    elif nl > 0 and nh == 0:
        nhnl_desc = f"{nl}个指数创年度新低，市场内在偏弱"
    elif nh > 0 and nl > 0:
        nhnl_desc = f"{nh}创年度新高、{nl}创年度新低，分化明显"
    elif nhnl == 0 and nh == 0 and nl == 0:
        nhnl_desc = "无指数创年度新高/新低"

    # ---- 7. 均线排列 ----
    bullish_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_ma_bullish' AND date=?",
        (date,),
    ).fetchone()
    bearish_row = conn.execute(
        "SELECT value FROM daily_metric WHERE metric_id='a_ma_bearish' AND date=?",
        (date,),
    ).fetchone()
    ma_bullish = int(bullish_row["value"]) if bullish_row and bullish_row["value"] is not None else 0
    ma_bearish = int(bearish_row["value"]) if bearish_row and bearish_row["value"] is not None else 0

    ma_desc = ""
    if ma_bullish >= 6:
        ma_desc = "主要指数多数处于多头排列，趋势向好"
    elif ma_bearish >= 6:
        ma_desc = "主要指数多数处于空头排列，趋势偏弱"
    elif ma_bullish > ma_bearish:
        ma_desc = f"{ma_bullish}个多头、{ma_bearish}个空头，偏多震荡"
    elif ma_bearish > ma_bullish:
        ma_desc = f"{ma_bullish}个多头、{ma_bearish}个空头，偏空震荡"
    else:
        ma_desc = "多空均势，方向不明"

    # ---- 8. 热点板块（取当日涨幅最大的前3个行业）----
    from ..collector.fetchers import load_config
    cfg = load_config()
    idx_name_map = {i["id"]: i["name"] for i in cfg.get("indices", []) if i.get("enabled", True)}
    top_industries = []
    ind_rows = conn.execute(
        "SELECT index_id, pct_change, net_inflow FROM index_daily "
        "WHERE date=? AND index_id LIKE 'sw_%' AND pct_change IS NOT NULL "
        "ORDER BY pct_change DESC LIMIT 3",
        (date,),
    ).fetchall()
    for r in ind_rows:
        code = r["index_id"][3:] if r["index_id"].startswith("sw_") else r["index_id"]
        top_industries.append({
            "code": code,
            "index_id": r["index_id"],
            "name": idx_name_map.get(r["index_id"], r["index_id"]).replace("SW ", ""),
            "pct_change": r["pct_change"],
            "net_inflow": r["net_inflow"],
        })

    # 领跌板块（取当日跌幅最大的前3个行业，与领涨对称）
    bottom_industries = []
    ind_rows_desc = conn.execute(
        "SELECT index_id, pct_change, net_inflow FROM index_daily "
        "WHERE date=? AND index_id LIKE 'sw_%' AND pct_change IS NOT NULL "
        "ORDER BY pct_change ASC LIMIT 3",
        (date,),
    ).fetchall()
    for r in ind_rows_desc:
        code = r["index_id"][3:] if r["index_id"].startswith("sw_") else r["index_id"]
        bottom_industries.append({
            "code": code,
            "index_id": r["index_id"],
            "name": idx_name_map.get(r["index_id"], r["index_id"]).replace("SW ", ""),
            "pct_change": r["pct_change"],
            "net_inflow": r["net_inflow"],
        })

    # ---- 大盘状态四档判定(展示层，盘中用昨日收盘状态) ----
    market_state = _market_state_of(conn, date)

    # ---- 盘中今日预估档位(展示层，仅盘中输出) ----
    # 注意:此处 date 可能被上方 a_sentiment 回退改写(盘中当日情绪分未生成→date 回退最近有情绪分的交易日)，
    # 故盘中判定必须用"当前时刻的今日"(_today_est = 盘中实际日期)，而非回退后的 date。
    # 盘中(今日为最近交易日且 15:00 前未收盘)时，读当日 hs300 实时价(快照已反哺进 index_daily 当日 close)，
    # 做"今日(预估) vs 昨日(实际)"对比；读不到实时价则降级不输出(前端回退现状)。盘后不输出。
    market_state_est = None
    _now_est = dt.datetime.now()
    _today_est = _now_est.strftime("%Y%m%d")
    if _now_est.hour < 15 and _today_est == last_trading_day():
        _est_row = conn.execute(
            "SELECT close FROM index_daily WHERE index_id='hs300' AND date=? AND close IS NOT NULL",
            (_today_est,),
        ).fetchone()
        if _est_row and _est_row["close"] is not None:
            market_state_est = _market_state_of(conn, _today_est, est_close=float(_est_row["close"]))
            # date_today = 盘中实际今日(20260818)。注意:generate_summary 的 date 可能被 a_sentiment
            # 回退改写(如盘中→20260817)，前端「今日」标签须用此字段而非 s.date(否则标成昨日)。
            if market_state_est:
                market_state_est["date_today"] = _today_est

    conn.close()

    # ---- 构建总结文案 ----
    hot_names = "、".join([i["name"].replace("SW ", "") for i in top_industries]) if top_industries else "无明显热点板块"

    # 日期前缀用具体日期替代"今日"，避免盘中/回退日文案误导（用户不知实际数据日）。
    # generated_at 区分盘中快照（date=今天且 15:00 前未收盘）/ 收盘分析，明确数据时效。
    date_prefix = f"{int(date[4:6])}月{int(date[6:8])}日"
    _now = dt.datetime.now()
    if date == _now.strftime("%Y%m%d") and _now.hour < 15:
        generated_at = f"{date_prefix} 盘中快照（截至{_now.hour}:{_now.minute:02d}）"
    else:
        generated_at = f"{date_prefix} 收盘分析"

    # 一句话短版（概览横幅）
    ms_txt = f"，沪深300四档状态：{market_state['tier']}" if market_state else ""
    summary_short = (
        f"{date_prefix}A股{sentiment_desc_str}，上证{direction}{abs(sh_pct or 0):.2f}%，"
        f"{width_desc}（{up_count}涨{down_count}跌），"
        f"成交额{vol_display}（{vol_label}）。"
        f"热点：{hot_names}{ms_txt}"
    )

    # 段落长版（含更多分析维度）
    parts = []
    parts.append(f"{date_prefix}A股{sentiment_desc_str}")
    if fg_value is not None:
        parts[0] += f"（恐贪指数{fg_value:.0f}，{fg_label}）"
    parts[0] += "。"

    parts.append(f"上证指数{direction}{abs(sh_pct or 0):.2f}%至{sh_close:.0f}点，{width_desc}（{up_count}家上涨、{down_count}家下跌）" if sh_close else f"上证指数{direction}{abs(sh_pct or 0):.2f}%，{width_desc}（{up_count}家上涨、{down_count}家下跌）")
    if zt_count > 0 or dt_count > 0:
        parts[1] += f"，涨停{zt_count}家、跌停{dt_count}家"
    parts[1] += "。"

    parts.append(f"成交额{vol_display}，{vol_label}。")

    if signal_desc:
        parts.append(f"{signal_desc}。")

    if nhnl_desc:
        parts.append(f"{nhnl_desc}。")

    parts.append(f"{ma_desc}。")

    if market_state:
        parts.append(f"沪深300四档状态：{market_state['tier']}（{market_state['desc']}）。")

    if hot_names:
        parts.append(f"领涨板块：{hot_names}。")

    if freeze_info:
        parts.append(freeze_info)

    summary = "".join(parts)

    return {
        "date": date,
        "generated_at": generated_at,
        "summary": summary,
        "summary_short": summary_short,
        "market_state": market_state,
        "market_state_est": market_state_est,
        "sentiment_label": sentiment_desc_str,
        "sentiment_score": sentiment_score,
        "fear_greed_value": fg_value,
        "fear_greed_label": fg_label,
        "is_freeze": is_freeze,
        "freeze_info": freeze_info,
        "volume_label": vol_label,
        "volume_amount": amount,
        "sh_pct": sh_pct,
        "sh_close": sh_close,
        "up_count": up_count,
        "down_count": down_count,
        "zt_count": zt_count,
        "dt_count": dt_count,
        "fx_contract": active_score_version(),
        "buy_count": total_buy,
        "sell_count": sell_n,
        "buy_sentiment_count": (buy_sentiment_count or 0),
        "sell_sentiment_count": (sell_sentiment_count or 0),
        "nh_count": nh,
        "nl_count": nl,
        "nhnl": nhnl,
        "ma_bullish": ma_bullish,
        "ma_bearish": ma_bearish,
        "top_industries": top_industries,
        "bottom_industries": bottom_industries,
    }


# 弹窗历史列表展示用的精简字段。
# top_industries 为 top3 小数组（每个对象只含 name/pct_change/code/index_id），体积可控，已纳入；
# 仍排除 nhnl（可由 nh_count/nl_count 推导）等冗余字段。
BRIEF_FIELDS = (
    "date", "generated_at", "summary", "summary_short", "fx_contract",
    "sentiment_label", "sentiment_score",
    "fear_greed_value", "fear_greed_label", "is_freeze", "freeze_info",
    "volume_amount", "volume_label",
    "sh_pct", "sh_close", "up_count", "down_count",
    "zt_count", "dt_count", "buy_count", "sell_count",
    "buy_sentiment_count", "sell_sentiment_count",
    "nh_count", "nl_count", "ma_bullish", "ma_bearish",
    "top_industries",
    "bottom_industries",
)


def summary_brief(s: dict) -> dict:
    """从 generate_summary 完整结果取弹窗展示用精简字段。"""
    return {k: s.get(k) for k in BRIEF_FIELDS}