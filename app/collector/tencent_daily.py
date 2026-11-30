"""腾讯证券源:mootdx 停服自动切主源(批量实时快照 + 日K历史)。

背景(2026-11-30 组7,体检报告 /tmp/healthcheck-20261130-a.md P2-1)
================================================================
2026-11-18~11-27 连续 8 个交易日 mootdx 通达信接口全 empty(停服),
`mootdx_daily.run_batch` 只能退回 baostock 串行兜底:11-27 采 5206 只耗时 1625s、
15 只失败(baostock 不支持北交所/新三板, 且串行会话易 10002007/10001011)。
本模块提供腾讯两个**免登录、不封 IP** 的取数通道, 作为 mootdx 连续失败后的首选异源:

  1) `fetch_spot_batch(codes)` —— qt.gtimg.cn 批量实时行情(默认 60 只/请求)。
     收盘后(update_all 17:50 跑)返回当日最终 OHLC/成交量/成交额/换手/涨跌幅,
     5200 只约 1 分钟; 沪/深/北/新三板全覆盖。日常「只差当日一根」场景的主力兜底。
  2) `fetch_kline(code, start, end)` —— proxy.finance.qq.com `newfqkline` 日K(不复权)。
     多日缺口 / 全量回填用: 含开高低收 + 成交量 + 成交额 + 换手率,
     单请求最多 640 根(约 2.5 年), 不足则按日期向前翻页拼接。

入库口径(必须与库内 `mootdx_daily_raw` 主口径一致, §22 数据一致性)
================================================================
  - volume 统一存「股」: 腾讯源成交量按板块给「手」或「股」——
    科创板(688/689)= 股; 沪/深主板、创业板、北交所 = 手 -> ×100 归一为股。
    (库内实证: mootdx 000001 20260701 volume=90688982 ≈ 成交额/价=股;
     688017 mootdx 行同为股; baostock 入库亦为股。)
  - amount: 腾讯给「万元」-> ×10000 = 元(实证 000001 11-27 260553.51 万元
    = 26.06 亿元, 与 volume×价 对得上)。
  - turnover(%): 用源值。
  - pct_change(%): 快照用源「涨跌幅」字段(服务端按昨收算, 与 baostock pctChg 同口径,
    不跨除权失真); K线自算 close/prev_close-1(与 mootdx 同口径, 跨除权失真不修)。
  - date(YYYYMMDD): 快照取行情时间戳日期(停牌/非交易日自动=上一交易日, 调用方按
    progress 判定是否真有新数据); K线取返回行日期。

宇宙口径(勿踩): 北交所/新三板(前缀 8/4/92)**不采**——主宽度宇宙不含北交所
(#101 拍板 + #163 搬移口径: 混入会凭空放大涨跌家数)。排除逻辑在
`mootdx_daily._run_tencent_fallback` 入口(腾讯源本身支持北交所, 但库口径不收)。

行格式(与 `mootdx_daily.fetch_one` 返回同构, 可直接 upsert_rows):
  (code, date, open, high, low, close, volume, amount, pct_change, turnover)

可配置环境变量(云上默认值即生产口径):
  TENCENT_QUOTE_BATCH     批量快照每请求代码数(默认 60)
  TENCENT_QUOTE_INTERVAL  快照请求间隔秒(默认 0.15)
  TENCENT_KLINE_INTERVAL  K线翻页间隔秒(默认 0.10)
  TENCENT_KLINE_MAX_PAGES K线最多翻页数(默认 8, 约 20 年)
  TENCENT_REQUEST_TIMEOUT 单请求超时秒(默认 10)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time

import requests

# 国内数据源直连(与 app/collector/base.py 同策略): 绕过系统代理, 防 Clash 等把
# 腾讯流量走出境 IP 被限。setdefault 不覆盖用户已设值, 幂等。
os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("no_proxy", "*")

_UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}
_QUOTE_URL = "https://qt.gtimg.cn/q="
_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"

BATCH_SIZE = int(os.environ.get("TENCENT_QUOTE_BATCH", "60"))
QUOTE_INTERVAL = float(os.environ.get("TENCENT_QUOTE_INTERVAL", "0.15"))
KLINE_INTERVAL = float(os.environ.get("TENCENT_KLINE_INTERVAL", "0.10"))
KLINE_MAX_PAGES = int(os.environ.get("TENCENT_KLINE_MAX_PAGES", "8"))
REQUEST_TIMEOUT = float(os.environ.get("TENCENT_REQUEST_TIMEOUT", "10"))


def symbol_of(code: str) -> str:
    """6 位代码 -> 腾讯符号: 北交所/新三板 bj, 沪 sh, 深/创 sz。"""
    code = str(code)
    if code.startswith(("92", "8", "4")):
        return f"bj{code}"
    if code.startswith(("6", "9")):
        return f"sh{code}"
    return f"sz{code}"


def _f(v):
    """转 float;None/''/'-'/NaN -> None。"""
    if v is None:
        return None
    s = str(v).strip()
    if not s or s in ("-", "--", "None"):
        return None
    try:
        f = float(s)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


def _shares(code: str, raw_volume):
    """腾讯成交量 -> 股(库内主口径)。科创板(688/689)源单位=股, 其它板块=手。"""
    v = _f(raw_volume)
    if v is None:
        return None
    if str(code).startswith(("688", "689")):
        return v
    return v * 100.0


def _d8(v) -> str:
    """'2026-11-27' / date / '20261127' -> '20261127'(非法返 '')。"""
    if v is None:
        return ""
    if hasattr(v, "strftime"):
        try:
            return v.strftime("%Y%m%d")
        except (ValueError, AttributeError):
            return ""
    s = str(v).strip()[:10].replace("-", "").replace("/", "")
    return s if len(s) == 8 and s.isdigit() else ""


def _dash(d8: str) -> str:
    """'20261127' -> '2026-11-27'(腾讯 K 线参数格式)。"""
    return f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"


# ── 批量实时快照(qt.gtimg.cn) ────────────────────────────────────────────────
def _quote_chunk(codes: list[str]) -> dict[str, dict]:
    """请求一批(≤BATCH_SIZE)实时行情, 返回 {code: bar}。

    bar = {date, open, high, low, close, volume, amount, pct_change, turnover,
           last_close}。无报价/停牌(price<=0)/字段缺失的 code 不返回。
    """
    url = _QUOTE_URL + ",".join(symbol_of(c) for c in codes)
    r = requests.get(url, headers=_UA, timeout=REQUEST_TIMEOUT)
    text = r.content.decode("gbk", errors="ignore")
    out: dict[str, dict] = {}
    for line in text.strip().split(";"):
        if '"' not in line or "=" not in line:
            continue
        key = line.split("=")[0].strip()
        if not key.startswith("v_"):
            continue
        code = key.split("_")[-1][2:]  # v_sz000001 -> 000001
        vals = line.split('"')[1].split("~")
        if len(vals) < 39:
            continue
        price = _f(vals[3])
        if price is None or price <= 0:
            continue
        d = str(vals[30]).strip()[:8]
        if len(d) != 8 or not d.isdigit():
            continue
        last_close = _f(vals[4])
        pct = _f(vals[32])
        if pct is None and last_close:
            pct = round((price / last_close - 1) * 100, 4)
        out[code] = {
            "date": d,
            "open": _f(vals[5]),
            "high": _f(vals[33]),
            "low": _f(vals[34]),
            "close": price,
            "volume": _shares(code, vals[36]),
            "amount": (lambda a: None if a is None else a * 10000.0)(_f(vals[37])),
            "pct_change": pct,
            "turnover": _f(vals[38]),
            "last_close": last_close,
        }
    return out


def fetch_spot_batch(codes: list[str]) -> dict[str, dict]:
    """批量拉实时行情(收盘后=当日线)。返回 {code: bar}; 单批失败重试一次后跳过。"""
    out: dict[str, dict] = {}
    for i in range(0, len(codes), BATCH_SIZE):
        chunk = [str(c) for c in codes[i:i + BATCH_SIZE]]
        try:
            out.update(_quote_chunk(chunk))
        except Exception:  # noqa: BLE001  网络抖动 -> 重试一次, 仍失败交给下级源
            try:
                out.update(_quote_chunk(chunk))
            except Exception:  # noqa: BLE001
                pass
        time.sleep(QUOTE_INTERVAL)
    return out


# ── 日K历史(newfqkline) ──────────────────────────────────────────────────────
def _kline_page(sym: str, start8: str, end8: str) -> tuple[list[dict], str]:
    """取一页(≤640 根, 以 end 为界向前)不复权日K。返回 (bars, msg)。"""
    params = {
        "_var": "kline_day",
        "param": f"{sym},day,{_dash(start8)},{_dash(end8)},640,",
        "r": "0.1",
    }
    r = requests.get(_KLINE_URL, params=params, headers=_UA, timeout=REQUEST_TIMEOUT)
    txt = r.text
    i = txt.find("{")
    if i < 0:
        return [], "bad response"
    try:
        payload = json.loads(txt[i:])
    except (json.JSONDecodeError, ValueError):
        return [], "bad json"
    node = (payload.get("data") or {}).get(sym) or {}
    raw_rows = node.get("day") or node.get("qfqday") or node.get("hfqday") or []
    bars: list[dict] = []
    for row in raw_rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        d = _d8(row[0])
        if not d:
            continue
        amt_w = _f(row[8]) if len(row) > 8 else None
        bars.append({
            "date": d,
            "open": _f(row[1]),
            "close": _f(row[2]),
            "high": _f(row[3]),
            "low": _f(row[4]),
            "volume": _shares(sym[2:], row[5]),
            "amount": None if amt_w is None else amt_w * 10000.0,
            "turnover": _f(row[7]) if len(row) > 7 else None,
        })
    return bars, "ok" if bars else "empty"


def fetch_kline(code: str, start_date: str, end_date: str
                ) -> tuple[list[tuple], str]:
    """拉 [start, end] 日K(不复权), 返回 mootdx_daily_raw 同构行 + msg。

    - 单页 640 根; 覆盖不足则 end 前移到最早一根之前继续翻页(最多 KLINE_MAX_PAGES)。
    - pct_change: 在翻页拼好的连续序列上自算(close/prev_close-1), 与 mootdx 同口径;
      首行(库内无更早行)为 None。
    """
    start = _d8(start_date)
    end = _d8(end_date)
    if not start or not end or start > end:
        return [], "bad date range"
    sym = symbol_of(code)
    acc: dict[str, dict] = {}
    cur_end = end
    for _ in range(max(1, KLINE_MAX_PAGES)):
        try:
            bars, msg = _kline_page(sym, start, cur_end)
        except Exception as e:  # noqa: BLE001  网络错误 -> 已取到的先用
            if acc:
                break
            return [], f"fetch err: {type(e).__name__}: {str(e)[:120]}"
        if not bars:
            if acc:
                break
            return [], msg
        before = min(acc) if acc else None
        for b in bars:
            acc[b["date"]] = b
        earliest = min(acc)
        if earliest <= start:
            break
        if before is not None and earliest >= before:
            break  # 服务端未按 end 往回给(同一窗口重复), 防死循环
        prev = dt.datetime.strptime(earliest, "%Y%m%d").date() - dt.timedelta(days=1)
        cur_end = prev.strftime("%Y%m%d")
        time.sleep(KLINE_INTERVAL)
    if not acc:
        return [], "empty"

    dates_all = sorted(acc)
    closes = [acc[d]["close"] for d in dates_all]
    pct: list[float | None] = [None]
    for i in range(1, len(closes)):
        prev, cur = closes[i - 1], closes[i]
        if prev and cur and prev != 0:
            pct.append(round((cur / prev - 1) * 100, 4))
        else:
            pct.append(None)
    pct_by_date = dict(zip(dates_all, pct))

    rows: list[tuple] = []
    for d in dates_all:
        if d < start:
            continue
        b = acc[d]
        rows.append((str(code), d, b["open"], b["high"], b["low"], b["close"],
                     b["volume"], b["amount"], pct_by_date[d], b["turnover"]))
    return rows, f"ok {len(rows)} rows" if rows else "empty"