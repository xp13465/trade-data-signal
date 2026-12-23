"""交易日历：判断是否为 A 股交易日，缓存到本地。"""
import datetime as dt
from functools import lru_cache
from pathlib import Path

try:
    import akshare as ak
except ImportError:  # akshare 未装时降级（仅用周末启发式）
    ak = None

_CACHE_PATH = Path(__file__).absolute().parent.parent / "data" / "trade_dates.txt"


@lru_cache(maxsize=1)
def _load_trade_dates() -> set[str]:
    """返回 'YYYYMMDD' 字符串集合。首次从 akshare 拉，落盘缓存。"""
    if _CACHE_PATH.exists():
        return {line.strip() for line in _CACHE_PATH.read_text().splitlines() if line.strip()}
    if ak is None:
        return set()
    # #328: akshare 断网/限流时 _load_trade_dates 不得向上抛带崩采集链路;
    # 根因修复(不只 calendar_available):在此兜底返回空集,空集被 lru_cache 缓存
    # (避免同进程内每次调用都重试 akshare 的 retry storm),所有调用方
    # (calendar_available/is_trading_day/last_trading_day 等)一并受保护。
    # refresh_trade_dates 的 cache_clear() 可在恢复后重读。
    try:
        df = ak.tool_trade_date_hist_sina()
        dates = {str(d).replace("-", "") for d in df["trade_date"]}
    except Exception:  # noqa: BLE001  akshare ConnectionError/限流/解析异常 → 空集兜底
        return set()
    _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    # 原子写：先写临时文件再 rename（与 refresh 路径通用，避免半写文件污染缓存）
    tmp = _CACHE_PATH.with_suffix(".txt.tmp")
    tmp.write_text("\n".join(sorted(dates)))
    tmp.replace(_CACHE_PATH)
    return dates


def refresh_trade_dates() -> set[str]:
    """强制刷新缓存（每个交易日闭市后调用，纳入新日期）。

    安全刷新：先拉新数据，成功才原子覆盖旧缓存；拉取失败则保留旧缓存，
    仅清 lru_cache 重读盘。避免网络抖动丢缓存致跨年 / 跨月判断失灵
    （scheduler 每日依赖此函数，旧缓存宁可过时不可缺失）。

    并集合并而非整文件覆盖(2026-12-23 交易日历断档根治, docs/ops/
    trade-calendar-fix-20261223.md)：新浪源对**已发布年份**权威，但对下一
    年份收录滞后(2026-12-23 实测源最晚 20261231, 而 2027 官方安排 2026-11-05
    已发布)。若直接用源返回整文件覆盖，会把 scripts/extend_trade_calendar.py
    按官方节假日安排补入的未来年份洗掉 → sim_trade_trigger 的 D+10 外推
    再断档。故取「源返回 ∪ 既有缓存」：源补到的自然并入, 已补的未来日期保留
    (交易日历是追加型事实, 历史日期源不会回撤, 并集无引入错误日期的风险)。
    """
    if ak is None:
        # 无 akshare：仅清 lru_cache 重读盘（不删盘文件）
        _load_trade_dates.cache_clear()
        return _load_trade_dates()
    try:
        df = ak.tool_trade_date_hist_sina()
        dates = {str(d).replace("-", "") for d in df["trade_date"]}
    except Exception:
        # 拉取失败：保留旧缓存文件，仅清 lru_cache 重读
        _load_trade_dates.cache_clear()
        return _load_trade_dates()
    if _CACHE_PATH.exists():  # 并集合并：已补的未来年份不被源滞后洗掉(见 docstring)
        try:
            dates |= {line.strip() for line in
                     _CACHE_PATH.read_text(encoding="utf-8").splitlines() if line.strip()}
        except OSError:  # 缓存读失败按无缓存处理, 退回覆盖语义
            pass
    _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    # 原子写：先写临时文件再 rename，避免半写文件污染缓存
    tmp = _CACHE_PATH.with_suffix(".txt.tmp")
    tmp.write_text("\n".join(sorted(dates)))
    tmp.replace(_CACHE_PATH)
    _load_trade_dates.cache_clear()
    return _load_trade_dates()


def _to_yyyymmdd(d) -> str:
    if isinstance(d, str):
        return d.replace("-", "")
    if isinstance(d, dt.date):
        return d.strftime("%Y%m%d")
    raise TypeError(d)


def calendar_available() -> bool:
    """交易日历是否可用(有本地缓存文件或能从 akshare 拉到)。

    调用方(如 `app/collector/fund_pct.py`)用它决定「能不能按交易日口径算」:
    日历不可用时 `is_trading_day()` 会退化成「周末启发式」= 自然日口径,那个口径对
    「前一交易日」这类判据是不安全的,宁可放弃派生(留 NULL)也不拿错口径算。
    """
    # #328: _load_trade_dates 已在根因层兜底(akshare 失败返回空集);
    # 此处再加一道 try/except 防 _load_trade_dates 因缓存文件损坏等
    # 预期外原因抛异常带崩采集(防御纵深,正常路径不触发)。
    try:
        return bool(_load_trade_dates())
    except Exception:  # noqa: BLE001
        return False


def is_trading_day(d=None) -> bool:
    if d is None:
        d = dt.date.today()
    key = _to_yyyymmdd(d)
    dates = _load_trade_dates()
    if dates:
        return key in dates
    # 降级：周末非交易日
    dd = d if isinstance(d, dt.date) else dt.datetime.strptime(key, "%Y%m%d").date()
    return dd.weekday() < 5


def last_trading_day(d=None, max_lookback: int = 15) -> str:
    """返回 <= d 的最近一个交易日（YYYYMMDD）。"""
    if d is None:
        d = dt.date.today()
    cur = d if isinstance(d, dt.date) else dt.datetime.strptime(_to_yyyymmdd(d), "%Y%m%d").date()
    for _ in range(max_lookback):
        if is_trading_day(cur):
            return cur.strftime("%Y%m%d")
        cur -= dt.timedelta(days=1)
    return d.strftime("%Y%m%d") if isinstance(d, dt.date) else _to_yyyymmdd(d)


def trading_days_between(start: str, end: str) -> list[str]:
    """返回 [start, end] 区间内的交易日列表（YYYYMMDD）。"""
    s = dt.datetime.strptime(_to_yyyymmdd(start), "%Y%m%d").date()
    e = dt.datetime.strptime(_to_yyyymmdd(end), "%Y%m%d").date()
    out = []
    cur = s
    while cur <= e:
        if is_trading_day(cur):
            out.append(cur.strftime("%Y%m%d"))
        cur += dt.timedelta(days=1)
    return out


def lag_trading_days(date_str, today=None) -> "int | None":
    """返回「滞后交易日数」:区间 (date_str, today] 内的交易日个数(最新交易日数据=0)。

    date_str 为 'YYYYMMDD' 字符串, 解析失败 → None。非交易日(周末/假期)按其后交易日计,
    故长假/周末的自然空档不计滞后 —— 根治「长假后首个交易日把盘前状态误判成滞后 8 天」
    的 deploy 自锁(#235 F1, 2026-10-09)。

    单一事实源:scripts/check_data_integrity._lag_trading_days 与 scripts/monitor_72h.sh
    均调用本函数(防两份「交易日口径」实现静默漂移)。

    两道护栏(宁可保守, 不静默放松):
      ① 日历未覆盖 today / 无法定位交易日 → 回退自然日(防跨年日历未刷新时 lag 恒 0);
      ② 任何异常 → 回退自然日(fail-safe)。
    """
    if today is None:
        today = dt.date.today()
    try:
        d = dt.datetime.strptime(date_str.strip(), "%Y%m%d").date()
    except (ValueError, AttributeError):
        return None
    try:
        if not is_trading_day(last_trading_day(today)):
            # 日历未覆盖 today(前找 15 天全非交易日 → 返回 today 自身) → 回退自然日
            return (today - d).days
        ds, ts = d.strftime("%Y%m%d"), today.strftime("%Y%m%d")
        n = len(trading_days_between(ds, ts))
        # date 为交易日时不含自身; 非交易日(周末/假期)按其后交易日计, 故不减 1
        return max(n - (1 if is_trading_day(ds) else 0), 0)
    except Exception:  # noqa: BLE001  fail-safe: 日历不可用 → 退自然日
        return (today - d).days


if __name__ == "__main__":
    print("今天:", dt.date.today(), "交易日?", is_trading_day())
    print("最近交易日:", last_trading_day())
