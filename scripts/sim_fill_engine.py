#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sim_fill_engine.py — 模拟撮合引擎(订单生命周期 + 可成交口径撮合, 2026-12-05)。

单一语义事实源 = scripts/exec_semantics.py(本引擎只实现, 不复制契约)。

订单生命周期(每笔产出事件序列, append-only):
  intent → submitted → accepted → filled / partial / cancelled / unfilled
  失败显式事件(不许静默回退开盘价):
  - data_missing  : 缺分钟 bar, 不成交(绝不拿开盘价冒充 09:50 可成交价)
  - unfillable    : 成交价在对应 bar [low, high] 区间外, 拒绝成交
  - limit_board   : 一字涨停(high==low 且 ≈前收×(1±10%) 近似)不可买/不可卖
  - halted        : bar 零成交量(≈停牌/无对手盘)不成交

撮合规则:
  1) 成交价必须落在对应 bar [low, high] 内; 区间外 = unfillable;
  2) 可选参与率上限: bar成交量 × max_volume_ratio, 超出 → partial(默认关闭, 字段/测试在);
  3) 卖出同样按可成交口径(quote_at_action: bar(14:55) 该时点最后一笔 close), 不用固定价;
  4) ETF 涨跌停按前收 ±10% 计算(近似, 契约如实标注)。

bar 数据源(优先级):
  ① --bars-json 显式注入(测试/离线 fixture; 格式见 load_bars_json)
  ② 新浪 5 分钟线 HTTP(fetch_5min_bars_http; 2026-12-05 实测: bar 标签=结束时间,
     159103 2026-12-03 bar「09:50」open=0.615/low=0.613/high=0.617; 原始 day 字段
     "YYYY-MM-DD HH:MM:SS" 带连字符, date 参数 YYYYMMDD 输入在函数内归一化兼容)
"""
from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import exec_semantics as sem  # noqa: E402  (契约单一事实源)

# ETF 涨跌停幅度(近似: 场内 ETF ±10%; 北交所/科创类不在此引擎范围)
ETF_LIMIT_PCT = 0.10
# 一字板判定容差(前收×1.1 与 high 的相对误差 <= 该值视为一字板)
ONE_WORD_BOARD_TOL = 0.001

SINA_KLINE_URL = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData"
                  "?symbol={symbol}&scale={scale}&ma=no&datalen={datalen}")
SINA_HEADERS = {"Referer": "https://finance.sina.com.cn",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}


@dataclass(frozen=True)
class Bar:
    """一根分钟 bar。time=标签时间(HH:MM; 口径=bar 结束时间, 见 exec_semantics)。"""
    time: str            # "09:50"(标签=结束时间)
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    interval: str = "5min"   # 1min / 5min

    def contains(self, price: float) -> bool:
        return self.low - 1e-9 <= price <= self.high + 1e-9

    def as_dict(self) -> dict[str, Any]:
        return {"time": self.time, "open": self.open, "high": self.high, "low": self.low,
                "close": self.close, "volume": self.volume, "interval": self.interval}


@dataclass
class FillIntent:
    """一笔委托意图(撮合引擎的输入)。"""
    order_id: str
    side: str                  # buy / sell
    etf_code: str
    qty: int                   # 委托份额
    action_time: str           # 声称成交时点 "09:50"/"14:55"
    mode: str = sem.MODE_QUOTE_AT_ACTION
    amount: float | None = None
    prev_close: float | None = None   # 涨跌停判定用(前收)
    fill_on_submit: bool = False     # limit_open_fallback_1455 子假设
    max_volume_ratio: float | None = None  # 参与率上限(默认关闭)


@dataclass
class FillOutcome:
    """撮合结果(账本字段直接从这里带出)。"""
    status: str                      # filled/partial/unfilled/submitted/unfillable/data_missing/limit_board/halted
    price: float | None = None       # 成交价(None=未成交)
    price_kind: str | None = None    # intraday/open(契约)
    price_time: str | None = None    # 价格所属时点
    fill_time: str | None = None     # 声称成交时点
    bar_time: str | None = None      # 成交依据 bar 标签(时间口径=结束时间)
    price_source: str | None = None  # 价格来源(可追溯)
    fill_rule: str | None = None     # 成交规则标记
    feasibility_status: str = sem.FEASIBILITY_UNVERIFIED_NO_BAR
    qty_filled: int = 0
    bar: dict[str, Any] | None = None   # 成交依据 bar 快照(open/high/low/close/volume/bar_time)
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def filled(self) -> bool:
        return self.status in ("filled", "partial") and self.qty_filled > 0


# ---------------------------------------------------------------- bar 工具
def _norm_time(value: str) -> str:
    """'2026-12-03 09:50:00' / '09:50' → '09:50'。"""
    text = str(value or "").strip()
    if " " in text:
        text = text.split()[-1]
    m = re.match(r"^(\d{1,2}):(\d{2})", text)
    if not m:
        return text
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def load_bars_json(path: str | Path) -> dict[str, list[Bar]]:
    """--bars-json 注入格式: {"159103": [{"time":"09:50","open":0.615,"high":0.617,
    "low":0.613,"close":0.617,"volume":384100,"interval":"5min"}, ...], ...}"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"bars JSON 必须是 {{code: [bar,...]}} 对象: {path}")
    out: dict[str, list[Bar]] = {}
    for code, rows in payload.items():
        bars = []
        for row in rows or []:
            bars.append(Bar(
                time=_norm_time(row.get("time") or row.get("day") or ""),
                open=float(row["open"]), high=float(row["high"]),
                low=float(row["low"]), close=float(row.get("close") or row["open"]),
                volume=float(row.get("volume") or 0.0),
                interval=str(row.get("interval") or "5min"),
            ))
        bars.sort(key=lambda b: b.time)
        out[str(code)] = bars
    return out


def bar_labeled(bars: Sequence[Bar], hhmm: str) -> Bar | None:
    """取「标签时间 == hhmm」的 bar(quote_at_action 的取价口径, 见契约)。"""
    target = _norm_time(hhmm)
    for bar in bars:
        if bar.time == target:
            return bar
    return None


def bar_covering(bars: Sequence[Bar], hhmm: str) -> Bar | None:
    """取覆盖 hhmm 瞬间的 bar(标签=结束时间: (label-interval, label] 包含 hhmm)。
    开盘价核验用: 覆盖 09:30 的 5 分钟首 bar 标签是 09:35。"""
    target = _norm_time(hhmm)
    best: Bar | None = None
    for bar in bars:
        minutes = 1 if bar.interval == "1min" else 5
        hh, mm = int(bar.time[:2]), int(bar.time[3:5])
        start_hh, start_mm = hh, mm - minutes
        if start_mm < 0:
            start_hh, start_mm = start_hh - 1, start_mm + 60
        start = f"{start_hh:02d}:{start_mm:02d}"
        if start <= target <= bar.time:
            if best is None or (1 if bar.interval == "1min" else 5) < \
                    (1 if best.interval == "1min" else 5):
                best = bar
    return best


def bar_for_action(bars: Sequence[Bar], hhmm: str) -> tuple[Bar | None, str]:
    """quote_at_action 取价 bar 选择(契约 B1 口径, exec_semantics):

    ① 有 1 分钟 bar → 「标签 <= hhmm」的最后一根 1 分钟 bar(其 close=该时点最后一笔);
    ② 仅 5 分钟 bar → 「标签 == hhmm」的 bar;
    ③ 都没有 → (None, "")。
    返回 (bar, interval)。
    """
    target = _norm_time(hhmm)
    bars_1m = [b for b in bars if b.interval == "1min" and b.time <= target]
    if bars_1m:
        return max(bars_1m, key=lambda b: b.time), "1min"
    bar = bar_labeled(bars, target)
    if bar is not None:
        return bar, "5min"
    return None, ""


def limit_price(prev_close: float) -> float:
    """ETF 涨停价(前收 × 1.1, 四舍五入到 0.001; 近似口径, 契约标注)。"""
    return round(float(prev_close) * (1 + ETF_LIMIT_PCT), 3)


def is_limit_board(bar: Bar, prev_close: float | None, side: str) -> bool:
    """一字板近似判定: high==low 且该价位 ≈ 前收×(1±10%)。
    买: 一字涨停不可买; 卖: 一字跌停不可卖(±按 side 取方向)。"""
    if prev_close is None or prev_close <= 0:
        return False
    if abs(bar.high - bar.low) > 1e-9:
        return False
    pct = ETF_LIMIT_PCT if side == "buy" else -ETF_LIMIT_PCT
    board = round(prev_close * (1 + pct), 3)
    return abs(bar.high - board) / board <= ONE_WORD_BOARD_TOL + 1e-9


# ---------------------------------------------------------------- HTTP bar 源
def fetch_5min_bars_http(code: str, datalen: int = 60,
                         date: str | None = None) -> list[Bar]:
    """新浪 5 分钟线(生产 quote_at_action 默认 bar 源; 2026-12-05 实测可用)。

    date(YYYYMMDD)非空时只返回该日 bar, 兼容新浪 day 两种格式:
    "2026-12-03 14:05:00"(带连字符, 云上 2026-12-05 实测 P0: 旧版 startswith
    对它恒不匹配 → 生产 0 根)与 "20261203140500"(纯数字); 返回按标签时间升序。
    拉取失败/载荷异常(含 datalen 大值接口返 null)抛 RuntimeError(调用方决定
    data_missing, 引擎不吞)。
    """
    symbol = ("sh" if str(code).startswith("5") else "sz") + str(code)
    url = SINA_KLINE_URL.format(symbol=symbol, scale=5, datalen=datalen)
    req = urllib.request.Request(url, headers=SINA_HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 (https 固定域名)
        raw = resp.read().decode("utf-8", "replace")
    m = re.search(r"\((.*)\)", raw, re.S)
    if not m:
        raise RuntimeError(f"新浪 5 分钟线返回不可解析: {code}")
    rows = json.loads(m.group(1))
    if not isinstance(rows, list):
        # 云上实测: datalen > ~1960 接口返 null → 旧版 for None 抛 TypeError;
        # 统一按 docstring 契约抛 RuntimeError 带上下文(bars_for_codes 全兜, 无副作用)。
        raise RuntimeError(
            f"新浪 5 分钟线载荷异常(非数组, datalen={datalen}): {code} {type(rows).__name__}")
    date_prefixes: tuple[str, ...] = ()
    if date:
        d8 = re.sub(r"\D", "", str(date))[:8]
        prefixes = [d8]
        if len(d8) == 8:
            prefixes.append(f"{d8[:4]}-{d8[4:6]}-{d8[6:]}")  # "20261203" → "2026-12-03"
        date_prefixes = tuple(p for p in prefixes if p)
    bars: list[Bar] = []
    for row in rows:
        day = str(row.get("day") or "")
        if date_prefixes and not day.startswith(date_prefixes):
            continue
        bars.append(Bar(time=_norm_time(day), open=float(row["open"]),
                        high=float(row["high"]), low=float(row["low"]),
                        close=float(row["close"]), volume=float(row.get("volume") or 0),
                        interval="5min"))
    bars.sort(key=lambda b: b.time)
    return bars


# ---------------------------------------------------------------- 撮合
def _event(name: str, **detail: Any) -> dict[str, Any]:
    return {"event": name, **detail}


def _cap_qty(intent: FillIntent, bar: Bar, events: list[dict[str, Any]]) -> int:
    """参与率上限: bar成交量 × max_volume_ratio; 默认(未配置)不启用。"""
    if intent.max_volume_ratio is None:
        return intent.qty
    cap = int(bar.volume * float(intent.max_volume_ratio))
    if cap >= intent.qty:
        return intent.qty
    events.append(_event("participation_cap", cap=cap, ratio=intent.max_volume_ratio,
                         bar_volume=bar.volume))
    return max(cap, 0)


def simulate_quote_at_action(intent: FillIntent, bars: Sequence[Bar],
                              price_override: float | None = None,
                              bar_source: str = "sina_5m_bar") -> FillOutcome:
    """quote_at_action: 在声称成交时点取该时点最后一笔成交价(契约 B1 口径)。

    1 分钟 bar(标签<=时点)最后一根的 close, 否则「标签==时点」5 分钟 bar 的 close;
    成交价必须落在该 bar [low, high](区间外=unfillable)。
    price_override: --prices-json 显式注入价(测试/人工)。给了 override 且**无 bar** 时
    按注入现价成交但标 feasibility=unverified_no_bar(显式, 不冒充 bar 核对通过)。
    无 bar 无 override = data_missing(绝不拿开盘价冒充)。
    bar_source: bar 数据来源标注(bars_json 注入时传 "bars_json"; 生产默认新浪)。
    """
    events = [_event("intent", order_id=intent.order_id, side=intent.side,
                     qty=intent.qty, mode=intent.mode, action_time=intent.action_time)]
    events.append(_event("submitted"))
    spec = sem.mode_spec(intent.mode)
    bar, interval = bar_for_action(bars, intent.action_time)
    if bar is None:
        if price_override is not None and float(price_override) > 0:
            events.append(_event("accepted", source="prices_json_override"))
            qty = intent.qty
            status = "filled"
            if spec.get("sell_variant") and intent.side == "sell":
                pass
            events.append(_event("fill" if qty >= intent.qty else "partial",
                                 price=float(price_override), qty=qty,
                                 bar=None, feasibility=sem.FEASIBILITY_UNVERIFIED_NO_BAR))
            return FillOutcome(
                status=status, price=float(price_override),
                price_kind=spec["price_kind"], price_time=intent.action_time,
                fill_time=intent.action_time, bar_time=None,
                price_source="prices_json_override", fill_rule="quote_at_action_override",
                feasibility_status=sem.FEASIBILITY_UNVERIFIED_NO_BAR,
                qty_filled=qty, events=events)
        events.append(_event("data_missing", reason="无覆盖声称成交时点的分钟 bar",
                             action_time=intent.action_time))
        return FillOutcome(status="data_missing", events=events)
    events.append(_event("accepted", bar=bar.as_dict(), interval=interval))
    price = bar.close   # B1: 该时点最后一笔(bar 标签=结束时间, close=区间末笔)
    if not bar.contains(price):
        events.append(_event("unfillable", price=price, low=bar.low, high=bar.high))
        return FillOutcome(status="unfillable", price_kind=spec["price_kind"],
                           fill_time=intent.action_time, bar_time=bar.time,
                           feasibility_status=sem.FEASIBILITY_INFEASIBLE, events=events)
    if bar.volume is not None and bar.volume <= 0:
        events.append(_event("halted", reason="bar 零成交量(停牌/无对手盘近似)"))
        return FillOutcome(status="halted", price_kind=spec["price_kind"],
                           fill_time=intent.action_time, bar_time=bar.time,
                           feasibility_status=sem.FEASIBILITY_INFEASIBLE, events=events)
    if is_limit_board(bar, intent.prev_close, intent.side):
        events.append(_event("limit_board", high=bar.high, low=bar.low,
                             prev_close=intent.prev_close))
        return FillOutcome(status="limit_board", price_kind=spec["price_kind"],
                           fill_time=intent.action_time, bar_time=bar.time,
                           feasibility_status=sem.FEASIBILITY_INFEASIBLE, events=events)
    qty = _cap_qty(intent, bar, events)
    if qty <= 0:
        events.append(_event("unfilled", reason="参与率上限截断为 0"))
        return FillOutcome(status="unfilled", price_kind=spec["price_kind"],
                           fill_time=intent.action_time, bar_time=bar.time,
                           price_source=bar_source, fill_rule="quote_at_action",
                           events=events)
    events.append(_event("fill" if qty >= intent.qty else "partial", price=price, qty=qty,
                         bar=bar.as_dict(), feasibility=sem.FEASIBILITY_OK))
    return FillOutcome(
        status="filled" if qty >= intent.qty else "partial", price=price,
        price_kind=spec["price_kind"], price_time=intent.action_time,
        fill_time=intent.action_time, bar_time=bar.time,
        price_source=bar_source, fill_rule="quote_at_action", bar=bar.as_dict(),
        feasibility_status=sem.FEASIBILITY_OK, qty_filled=qty, events=events)


def simulate_open_0930(intent: FillIntent, bars: Sequence[Bar],
                       day_open: float | None,
                       bar_source: str = "sina_5m_bar") -> FillOutcome:
    """open_0930: 09:30 开盘价成交(显式 price_kind=open, price_time=09:30, fill_time=09:30)。"""
    events = [_event("intent", order_id=intent.order_id, side=intent.side,
                     qty=intent.qty, mode=intent.mode)]
    events.append(_event("submitted"))
    if day_open is None or float(day_open) <= 0:
        events.append(_event("data_missing", reason="当日开盘价缺失"))
        return FillOutcome(status="data_missing", events=events)
    price = float(day_open)
    spec = sem.mode_spec(sem.MODE_OPEN_0930)
    source = "spot_open"
    feasibility = sem.FEASIBILITY_UNVERIFIED_NO_BAR
    covering = bar_covering(bars, "09:30")
    if covering is not None:
        if covering.contains(price) or abs(covering.open - price) <= 1e-9:
            feasibility = sem.FEASIBILITY_OK
            events.append(_event("accepted", bar=covering.as_dict()))
            source = bar_source
        else:
            events.append(_event("unfillable", price=price, low=covering.low,
                                 high=covering.high))
            return FillOutcome(status="unfillable", price_kind="open",
                               price_time="09:30", fill_time="09:30",
                               bar_time=covering.time,
                               feasibility_status=sem.FEASIBILITY_INFEASIBLE,
                               events=events)
    else:
        events.append(_event("accepted", price=price, source=source))
    events.append(_event("fill", price=price, qty=intent.qty, feasibility=feasibility))
    return FillOutcome(
        status="filled", price=price, price_kind="open", price_time="09:30",
        fill_time="09:30", bar_time=covering.time if covering else None,
        price_source=source, fill_rule="open_0930",
        bar=(covering.as_dict() if covering else None),
        feasibility_status=feasibility, qty_filled=intent.qty, events=events)


def simulate_limit_open_fallback_1455(intent: FillIntent, bars: Sequence[Bar],
                                       day_open: float | None,
                                       bar_source: str = "sina_5m_bar") -> FillOutcome:
    """limit_open_fallback_1455: 09:30 以开盘价挂限价买单。

    子假设(fill_on_submit, 参数不硬编码):
      True  → 挂单即成交: 开盘价限价单在 09:30 即成交 @open(fill_time=09:30, price_kind=open)
      False → 仅回落后成交: 扫 09:30 之后 bar, 首个 low<=limit 的 bar 成交, 成交价=
              bar 内实际可成交价 min(limit, bar.open)(≤ limit 且恒在 bar [low, high] 内;
              bar 低开跳空按 bar.open 更优价, 盘中触及按 limit; 2026-12-05 返修 F2,
              不记 bar 区间外的挂单价 → settle 复核可 verified, 同一单可 confirmed)
              (fill_time=该 bar 标签); 到 14:55 仍未触发 → 「标签==14:55」bar 市价兜底。
    09:50 跑 buy_fill 时只扫**当时可得**的 bar; 未触发回落则返回 submitted(挂单在途,
    全天兜底判定在 22:50 settle 用全天 bar 重放, 见 sim_trade_trigger.run_settle)。
    """
    events = [_event("intent", order_id=intent.order_id, side=intent.side,
                     qty=intent.qty, mode=intent.mode, fill_on_submit=intent.fill_on_submit)]
    events.append(_event("submitted", limit_price=day_open,
                         order_type="limit@open", decision_time="09:30"))
    if day_open is None or float(day_open) <= 0:
        events.append(_event("data_missing", reason="当日开盘价缺失, 无法挂限价单"))
        return FillOutcome(status="data_missing", events=events)
    limit = float(day_open)
    if intent.fill_on_submit:
        covering = bar_covering(bars, "09:30")
        feasibility = sem.FEASIBILITY_OK if covering is not None \
            else sem.FEASIBILITY_UNVERIFIED_NO_BAR
        events.append(_event("fill", price=limit, qty=intent.qty, rule="limit_fill_on_submit"))
        return FillOutcome(
            status="filled", price=limit, price_kind="open", price_time="09:30",
            fill_time="09:30", bar_time=covering.time if covering else None,
            price_source=(bar_source if covering else "spot_open"),
            fill_rule="limit_fill_on_submit",
            bar=(covering.as_dict() if covering else None),
            feasibility_status=feasibility, qty_filled=intent.qty, events=events)
    # 仅回落后成交: 扫 09:30 挂单之后全部 bar(含覆盖 09:30 的首 bar——
    # 首 bar 覆盖 09:30-09:35, 挂单后回落到限价同样按限价成交)。
    # 成交价 = bar 内实际可成交价(2026-12-05 返修 F2): 限价买成交价 ≤ limit 且必须落在
    # 该 bar [low, high] 内 —— bar 低开跳空(open<=limit)按 bar.open 更优价成交,
    # 盘中回落触及(limit ∈ [low, open])按 limit 成交。真实世界限价单以触及时刻市价
    # 成交, 不是记 bar 区间外的挂单价(settle 复核 check_price_against_bar 据此可 verified,
    # 同一单可 confirmed, 不留「引擎判成交+复核判不可成交」的结构性永红洞)。
    for bar in bars:
        if bar.low <= limit + 1e-9:
            fill_price = min(limit, float(bar.open))   # 恒 ∈ [low, high]: 见上行推导
            events.append(_event("accepted", bar=bar.as_dict()))
            qty = _cap_qty(intent, bar, events)
            if qty <= 0:
                events.append(_event("unfilled", reason="参与率上限截断为 0"))
                return FillOutcome(status="unfilled", bar_time=bar.time,
                                   fill_rule="limit_pullback", events=events)
            events.append(_event("fill" if qty >= intent.qty else "partial",
                                 price=fill_price, qty=qty, bar=bar.as_dict(),
                                 rule="limit_pullback"))
            return FillOutcome(
                status="filled" if qty >= intent.qty else "partial", price=fill_price,
                price_kind="intraday", price_time=bar.time, fill_time=bar.time,
                bar_time=bar.time, price_source=bar_source,
                fill_rule="limit_pullback", bar=bar.as_dict(),
                feasibility_status=sem.FEASIBILITY_OK, qty_filled=qty, events=events)
    # 未回落: 09:50 时点返回 submitted(挂单在途); 14:55 兜底由全天 bar 重放判定
    tail = bar_labeled(bars, "14:55")
    if tail is not None and intent.action_time >= "14:55":
        tail_price = tail.close   # B1 同口径: 14:55 时点最后一笔
        qty = _cap_qty(intent, tail, events)
        events.append(_event("fill", price=tail_price, qty=qty, bar=tail.as_dict(),
                             rule="fallback_market_1455"))
        return FillOutcome(
            status="filled" if qty >= intent.qty else "partial", price=tail_price,
            price_kind="intraday", price_time="14:55", fill_time="14:55",
            bar_time=tail.time, price_source=bar_source,
            fill_rule="fallback_market_1455", bar=tail.as_dict(),
            feasibility_status=sem.FEASIBILITY_OK if tail.contains(tail_price)
            else sem.FEASIBILITY_INFEASIBLE,
            qty_filled=qty, events=events)
    events.append(_event("unfilled", reason="限价单在途: 截至当前 bar 未回落到限价"))
    return FillOutcome(status="submitted", price_kind="intraday",
                       price_time="09:30", fill_time=None, bar_time=None,
                       fill_rule="limit_open_fallback_1455", events=events)


def simulate_fill(intent: FillIntent, bars: Sequence[Bar],
                  price_override: float | None = None,
                  day_open: float | None = None,
                  bar_source: str = "sina_5m_bar") -> FillOutcome:
    """统一入口: 按契约模式分发。"""
    if intent.mode == sem.MODE_QUOTE_AT_ACTION:
        return simulate_quote_at_action(intent, bars, price_override=price_override,
                                         bar_source=bar_source)
    if intent.mode == sem.MODE_OPEN_0930:
        return simulate_open_0930(intent, bars, day_open, bar_source=bar_source)
    if intent.mode == sem.MODE_LIMIT_OPEN_FALLBACK_1455:
        return simulate_limit_open_fallback_1455(intent, bars, day_open,
                                                  bar_source=bar_source)
    raise ValueError(f"未知模式: {intent.mode}")


# ---------------------------------------------------------------- 复核/机检判定
def check_price_against_bar(price: float, bars: Sequence[Bar], hhmm: str) -> dict[str, Any]:
    """可行性核对: hhmm 时点是否有 bar + price 是否在 [low, high]。

    bar 选择与取价口径一致(bar_for_action: 1 分钟标签<=时点最后一根, 否则标签==时点);
    无标签 bar 时退「覆盖 hhmm 瞬间」的 bar(09:30 开盘价核验用: 覆盖 09:30 的
    5 分钟首 bar 标签是 09:35, 见 exec_semantics)。
    返回 {verdict: verified/unfillable/no_bar, bar, ...}; 供 settle 独立复核与
    check_sim_fill_feasibility 共用(同一判定, 不复制)。
    """
    bar = bar_for_action(bars, hhmm)[0] or bar_covering(bars, hhmm)
    if bar is None:
        return {"verdict": "no_bar", "bar": None}
    if bar.contains(float(price)):
        return {"verdict": "verified", "bar": bar.as_dict()}
    return {"verdict": "unfillable", "bar": bar.as_dict(),
            "low": bar.low, "high": bar.high, "price": float(price)}


def same_source_recheck(price_kind: str | None, price_source: str | None,
                        recheck_source: str) -> bool:
    """同源判定: 复核源与成交价格同一口径 ⇒ 只能标 same_source, 不得标 confirmed。

    同一口径族 = 「当日开盘价@09:30」: price_source ∈ {etf_daily_open, spot_open}
    或 legacy 行(source 未标注但 price_kind=open, 旧代码唯一语义=开盘价)。
    159103 案: 成交价(开盘价)与复核源(etf_daily open)同为开盘价口径 ⇒ 同源自证,
    不是独立复核。bar(分钟线)与之不同源。
    """
    open_like = price_source in ("etf_daily_open", "spot_open") or \
        (not price_source and price_kind == "open")
    if not open_like:
        return False
    return recheck_source in ("etf_daily_open", "spot_open")


def bars_for_codes(codes: Iterable[str], bars_json_path: str | None = None,
                   fetch_http: bool = True, date: str | None = None,
                   fetch_errors: dict[str, str] | None = None,
                   datalen: int = 60) -> dict[str, list[Bar]]:
    """bar 装配: ①--bars-json 注入优先 ②HTTP 新浪 5 分钟线(生产)。失败显式记 fetch_errors。

    datalen(2026-12-05 返修 F4): 默认 60 只覆盖约 1.25 个交易日, 当日 buy_fill/sell_order
    足够; settle 漏跑补写(bar 重放)在隔 >=2 个交易日时要回看更远 —— 由调用方
    (sim_trade_trigger.assemble_bars)按交易日距离扩窗传入, 本函数只透传给 HTTP 源。
    """
    out: dict[str, list[Bar]] = {}
    injected: dict[str, list[Bar]] = load_bars_json(bars_json_path) if bars_json_path else {}
    errors: dict[str, str] = fetch_errors if fetch_errors is not None else {}
    for code in codes:
        code = str(code)
        if code in injected:
            out[code] = injected[code]
            continue
        if not fetch_http:
            continue
        try:
            out[code] = fetch_5min_bars_http(code, datalen=int(datalen), date=date)
        except Exception as exc:  # noqa: BLE001 (HTTP 源失败 → 显式 data_missing, 不吞)
            errors[code] = f"{type(exc).__name__}: {exc}"
    return out
