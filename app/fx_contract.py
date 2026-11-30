"""HC18: USD/CNH source contracts; legacy rows stay untouched.

Realtime quotes and provider-labelled daily closes are separate datasets. Sina's
public day API does not document the close timezone: staged history is NOT an
active signal input, even when enough rows have accumulated.
"""
import hashlib
import json
import math
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
FX_CODE = "fx_susdcnh"
QUOTE_VERSION = "sina-cnh-quote-v1"
DAY_VERSION = "sina-cnh-day-candidate-v1"
QUOTE_METRIC = "usdcnh.sina_quote.v1"
DAY_METRIC = "usdcnh.sina_day_candidate.v1"
SCORE_VERSION = "fx-excluded-v1"                     # 旧契约(未验证 FX 隔离期写入的分数行标记)
VERIFIED_DAY_VERSION = "sina-cnh-day-verified-v2"    # 已核验日线合同(纽约 17:00 收盘 + as-of)
VERIFIED_SCORE_VERSION = "fx-cnh-verified-v1"        # 由已核验输入算出的分数行标记
DEPENDENT_SCORES = ("cross_market", "fear_greed", "high_alert", "low_alert")
ACTIVE_SIGNAL_SQL = "index_id NOT IN ('g.usdcnh','s.cross_market','s.fear_greed')"
# B-120: 120 个观察窗口完整的起点(第 120 个观察=2015-04-24;自 2015-04-27 起每个 A 股日
# 都有 ≥120 个前置观察,见阶段一报告 §3.2)。预热期 usdcnh 行从候选日线首批 2014-11-07 写起,
# 但不改写该日之前已发布的分数行。
HISTORY_START = "20150427"
# 缺失策略: 最新 bar 距评分日超过该日历天数 ⇒ 当日 FX 不可用(不填 0/中性/前值)。
MAX_STALENESS_DAYS = 4
# R11 量纲机检: 每 1 USD 兑 CNH 的合理值域;旧 CNY/百美元序列(600~800)必须被拒。
VERIFIED_VALUE_RANGE = (3.0, 10.0)
FX_ACTIVATION_ENV = "FX_ACTIVATION_ENABLED"
UNAVAILABLE = "离岸人民币 USD/CNH 指标不可用：旧历史口径未验证；同口径日线待重建，暂不参与信号和评分。独立实时行情仅供参考。"
AVAILABLE_MESSAGE = ("离岸人民币 USD/CNH：新浪 fx_susdcnh 日线(每 1 USD)，纽约 17:00 收盘"
                     "(北京次日 05:00/06:00，随美国夏令时)，评分按上一完整日线 as-of；"
                     "历史自 2015-04-27 起按该口径重算。")
DAY_URL = "https://vip.stock.finance.sina.com.cn/forex/api/jsonp.php/fx_history/NewForexService.getDayKLine?symbol=fx_susdcnh"
QUOTE_CONTRACT = dict(instrument_id="USD/CNH", base_currency="USD", quote_currency="CNH",
                      base_amount=1, price_type="provider_latest", source_id="sina:fx_susdcnh",
                      contract_version=QUOTE_VERSION, source_timezone="Asia/Shanghai")
DAY_CONTRACT = dict(instrument_id="USD/CNH", base_currency="USD", quote_currency="CNH",
                    base_amount=1, price_type="provider_daily_close", source_id="sina:NewForexService.getDayKLine:fx_susdcnh",
                    contract_version=DAY_VERSION, source_timezone="unverified", as_of_precision="day")
# 已核验合同(阶段二激活): 日界权威=纽约 17:00 收盘,随美国夏令时;对外时间戳用北京时间表达。
DAY_CONTRACT_VERIFIED = dict(instrument_id="USD/CNH", base_currency="USD", quote_currency="CNH",
                             base_amount=1, price_type="provider_daily_close",
                             source_id="sina:NewForexService.getDayKLine:fx_susdcnh",
                             contract_version=VERIFIED_DAY_VERSION,
                             source_timezone="America/New_York", as_of_precision="day")


def activation_enabled() -> bool:
    """总开关: 默认 False(仓库默认=旧不可用态,合并/推送不会误激活)。

    线上激活由部署环境变量 `FX_ACTIVATION_ENABLED=1` 打开;回退=去掉该变量(或置 0)。
    读/写两端共用同一开关: 关闭后新算法不再写 verified 行,且 guard 一律返回不可用。
    """
    raw = os.environ.get(FX_ACTIVATION_ENV)
    if raw is None or str(raw).strip() == "":
        return False
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def activation_marker() -> str:
    """导出侧写进 JSON 的激活标记(前端据此决定是否放行, 与后端开关同源)。

    回退机制(F3, 2026-11-30 审查): 关闭后端开关后必须**重新 export/deploy**——导出侧会把
    所有相关 JSON 的 `_fx_activation` 保留键写成 "inactive", 前端据此整体屏蔽静态缓存里的旧
    verified 值; 仅关 env 不动静态产物不足以回退。
    """
    return "active" if activation_enabled() else "inactive"


def verified_usdcnh_dates(conn) -> set:
    """已核验 usdcnh 行的日期集合(单一判据: 契约版本 + 值域),供 cross.store fail-closed 用。"""
    days = set()
    rows = conn.execute(
        "SELECT date, value, source FROM daily_metric WHERE metric_id='usdcnh' AND value IS NOT NULL"
    ).fetchall()
    for row in rows:
        date, value, source = row[0], row[1], row[2]
        try:
            meta = json.loads(source or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(meta, dict) or meta.get("version") != VERIFIED_DAY_VERSION:
            continue
        try:
            v = float(value)
        except (TypeError, ValueError):
            continue
        if VERIFIED_VALUE_RANGE[0] <= v <= VERIFIED_VALUE_RANGE[1]:
            days.add(date)
    return days


def fx_metric_blocked(metric_id: str) -> bool:
    """读侧指标闸: 激活后只放行正式 `usdcnh` 指标序列。

    `usdcnh.*`(实时报价 sina_quote / 候选日线 candidate / 未来新子指标)永远不进评分指标;
    未激活时 `usdcnh` 也一律不可用。
    """
    if metric_id.startswith("usdcnh."):
        return True
    if metric_id == "usdcnh":
        return not activation_enabled()
    return False


def active_score_version() -> str:
    """当前写入分数的契约版本标记(开关关闭=旧契约,打开=已核验契约)。"""
    return VERIFIED_SCORE_VERSION if activation_enabled() else SCORE_VERSION


def score_write_where() -> str:
    """score_daily UPSERT 的更新条件(SQL 片段)。

    - 关闭: 只更新隔离期写入的旧契约行(保持现状,不动更早历史)。
    - 打开: 允许覆盖全部历史行(本次拍板=按 B-120 全史重算,历史修订须落库)。
    """
    if activation_enabled():
        return "1=1"
    return ("json_valid(score_daily.components) AND "
            "json_extract(score_daily.components, '$._fx_contract') = 'fx-excluded-v1'")


def _number(value):
    if isinstance(value, bool):
        raise ValueError("invalid_price")
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid_price")
    return value


def parse_quote(text):
    for line in text.splitlines():
        match = re.fullmatch(r'\s*var hq_str_fx_susdcnh="([^"\n]*)";?\s*', line)
        if not match:
            continue
        fields = match[1].split(",")
        try:
            if len(fields) < 18 or fields[9].strip() != "离岸人民币（香港）":
                return None
            stamp = datetime.strptime(fields[17] + " " + fields[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
            price, previous = _number(fields[8]), _number(fields[3])
            return dict(QUOTE_CONTRACT, code=FX_CODE, name=fields[9], price=price,
                        pre_close=previous, change=price-previous, pct_change=(price/previous-1)*100,
                        datetime=stamp.strftime("%Y%m%d"), as_of=stamp.isoformat())
        except (ValueError, TypeError, IndexError):
            return None
    return None


def validate_quote(quote, now=None):
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        raise ValueError("timezone_required")
    if not isinstance(quote, dict) or any(quote.get(k) != v for k, v in QUOTE_CONTRACT.items()):
        raise ValueError("fx_contract_mismatch")
    if quote.get("code") != FX_CODE or quote.get("name") != "离岸人民币（香港）":
        raise ValueError("instrument_mismatch")
    stamp = datetime.fromisoformat(quote["as_of"])
    if stamp.tzinfo is None or stamp.utcoffset() != timedelta(hours=8):
        raise ValueError("source_timezone_mismatch")
    age = (now - stamp).total_seconds()
    if stamp.date() != now.astimezone(TZ).date() or not 0 <= age <= 900:
        raise ValueError("source_stale_or_future")
    if quote.get("datetime") != stamp.strftime("%Y%m%d"):
        raise ValueError("source_date_mismatch")
    _number(quote["price"])
    _number(quote["pre_close"])
    return stamp.strftime("%Y%m%d")


def store_quote(conn, quote, now=None):
    """Only the isolated quote metric can be written; never legacy usdcnh."""
    day = validate_quote(quote, now)
    source = json.dumps({k: quote[k] for k in (*QUOTE_CONTRACT, "as_of", "code", "name")}, ensure_ascii=False, sort_keys=True)
    old = conn.execute("SELECT source FROM daily_metric WHERE metric_id=? AND date=?", (QUOTE_METRIC, day)).fetchone()
    if old:
        old_source = json.loads(old[0])
        if old_source["as_of"] > quote["as_of"]:
            return 0
    conn.execute("INSERT INTO daily_metric(date,metric_id,value,source,updated_at) VALUES(?,?,?,?,?) "
                 "ON CONFLICT(date,metric_id) DO UPDATE SET value=excluded.value,source=excluded.source,updated_at=excluded.updated_at "
                 "WHERE json_extract(excluded.source, '$.as_of') > json_extract(daily_metric.source, '$.as_of')",
                 (day, QUOTE_METRIC, quote["price"], source, quote["as_of"]))
    changed = conn.execute("SELECT changes()").fetchone()[0]
    conn.commit()
    return changed


def parse_day_candidate(text, *, source_url, fetched_at):
    """Strict first-party wire format, no eval, no made-up close timestamp."""
    bars, excluded_dates, digest = extract_day_bars(text, source_url=source_url, fetched_at=fetched_at)
    result = []
    for day in sorted(bars):
        result.append(dict(DAY_CONTRACT, date=day, value=bars[day],
                           as_of=f"{day[:4]}-{day[4:6]}-{day[6:]}",
                           source_url=source_url, fetched_at=fetched_at.isoformat(),
                           payload_sha256=digest))
    return {"rows": result, "excluded_dates": excluded_dates}


def _validate_day_row(row):
    if not isinstance(row, dict) or any(row.get(k) != v for k, v in DAY_CONTRACT.items()):
        raise ValueError("day_contract_mismatch")
    if row.get("source_url") != DAY_URL or not re.fullmatch(r"[0-9a-f]{64}", row.get("payload_sha256", "")):
        raise ValueError("day_source_missing")
    day = datetime.strptime(row["as_of"], "%Y-%m-%d").strftime("%Y%m%d")
    if day != row["date"]:
        raise ValueError("day_mismatch")
    fetched = datetime.fromisoformat(row["fetched_at"])
    if fetched.tzinfo is None or day >= fetched.astimezone(TZ).strftime("%Y%m%d"):
        raise ValueError("unfinished_day")
    value = _number(row["value"])
    return day, value


def stage_day_history(conn, rows):
    """Atomic, idempotent import into a candidate metric; conflicts reject batch."""
    staged = []
    for row in rows:
        day, value = _validate_day_row(row)
        staged.append((day, DAY_METRIC, value, json.dumps(row, ensure_ascii=False, sort_keys=True), row["fetched_at"]))
    with conn:
        for row in staged:
            conn.execute("INSERT OR IGNORE INTO daily_metric(date,metric_id,value,source,updated_at) VALUES(?,?,?,?,?)", row)
            old = conn.execute("SELECT value FROM daily_metric WHERE date=? AND metric_id=?", row[:2]).fetchone()
            if old[0] != row[2]:
                raise ValueError("history_conflict")
    return candidate_status(conn)


def candidate_status(conn):
    rows = conn.execute("SELECT date,value,source FROM daily_metric WHERE metric_id=? ORDER BY date", (DAY_METRIC,)).fetchall()
    valid = []
    for day, value, source in rows:
        try:
            meta = json.loads(source)
            source_day, source_value = _validate_day_row(meta)
            if source_day != day or source_value != value:
                raise ValueError("contract_mismatch")
            _number(value)
            valid.append(day)
        except (ValueError, TypeError, KeyError):
            return dict(status="invalid_candidate", count=0, active=False)
    # Sample sufficiency is distinct from activation; long missing spans reset warmup.
    trailing = 0
    previous = None
    for day in valid:
        current = datetime.strptime(day, "%Y%m%d")
        trailing = trailing + 1 if previous is None or (current - previous).days <= 7 else 1
        previous = current
    return dict(status="staged", count=len(valid), contiguous_count=trailing, last_source_day=valid[-1] if valid else None,
                windows={str(n): trailing >= n for n in (20, 60, 90, 120)}, active=False,
                reason="daily_close_timezone_unverified")


def availability():
    if activation_enabled():
        return dict(status="available", reason="history_contract_verified", message=AVAILABLE_MESSAGE,
                    instrument_id="USD/CNH", base_amount=1, quote_currency="CNH",
                    source_timezone="America/New_York", bar_cut="17:00 America/New_York",
                    as_of="score_date_minus_latest_bar", active=True)
    return dict(status="unavailable", reason="history_contract_unverified", message=UNAVAILABLE,
                instrument_id="USD/CNH", base_amount=1, quote_currency="CNH", active=False)


def without_cross_annotation(reason):
    """Current-view copy only: remove the legacy cross score's soft annotation."""
    return re.sub(r",?\s*情绪分=[+-]?[0-9.]+\[[^]]*\]", "", reason)


def _score_meta(row):
    """解析分数行的 components 元数据(dict 或 JSON 字符串);失败返回 None。"""
    comp = row.get("components")
    if isinstance(comp, dict):
        return comp
    if isinstance(comp, str) and comp:
        try:
            meta = json.loads(comp)
            return meta if isinstance(meta, dict) else None
        except (ValueError, TypeError):
            return None
    return None


def _score_verified(row) -> bool:
    """读侧放行判据(激活态)。

    - **无 `_fx_contract` 标记** = HC18 之前的已发布历史值 → 放行(按 B-120「2015-04-27 之前保持原样」,
      把这些旧曲线抹成空是对用户可见的额外回归)。
    - **带契约标记** = 必须是已核验契约 + available,否则屏蔽(隔离期 fx-excluded 部分分 /
      伪造 flag 行一律不放行 —— R3 教训 2026-11-11 独立审查)。
    """
    meta = _score_meta(row)
    raw = row.get("components")
    if meta is None and raw not in (None, ""):
        return False  # 有 components 但解析失败: 无法证明是旧发布值 → fail-closed
    if not meta or "_fx_contract" not in meta:
        return True
    return meta.get("_fx_contract") == VERIFIED_SCORE_VERSION and meta.get("_fx_available") is True


def filter_signals(rows):
    # 历史原件永不删。激活后 s.cross_market/s.fear_greed 是真实情绪分信号,正常展示;
    # 未激活时维持隔离期的隐藏策略。g.usdcnh 不在本次恢复范围内(信号口径未拍板)。
    active = activation_enabled()
    out = []
    for row in rows:
        r = dict(row)
        if r["index_id"] == "g.usdcnh":
            continue
        if r["index_id"] in ("s.cross_market", "s.fear_greed") and not active:
            continue
        if isinstance(r.get("reason"), str) and not active:
            r["reason"] = without_cross_annotation(r["reason"])
        out.append(r)
    return out


def guard_score(row):
    """读侧守卫: 只有「已核验契约计算出的行」才放行原值,其余一律不可用(fail-closed)。"""
    row = dict(row)
    if activation_enabled() and _score_verified(row):
        row["availability"] = "available"
        return row
    row.update(value=None, is_freeze=None, is_overheat=None, components=None,
               availability="unavailable",
               unavailable_reason="FX历史合同未验证；评分缺维不可用")
    return row


# ───────────────────── 已核验日线: 解析 / as-of 映射 / 专用写库 ─────────────────────

def extract_day_bars(text, *, source_url, fetched_at):
    """严格解析新浪日线原件 -> (bars{YYYYMMDD: close}, excluded_dates, sha256)。

    只做格式/OHLC/未来日/重复日/当日未完成校验,不绑定契约版本(供候选与已核验两条路复用)。
    """
    if source_url != DAY_URL or fetched_at.tzinfo is None:
        raise ValueError("source_missing_or_mismatch")
    match = re.fullmatch(r"(?:/\*.*?\*/\s*)?fx_history\((\"[^\n]*\")\);?\s*", text, re.S)
    if not match:
        raise ValueError("invalid_day_payload")
    payload = json.loads(match[1])
    digest = hashlib.sha256(text.encode()).hexdigest()
    bars, excluded, dates = {}, [], set()
    today = fetched_at.astimezone(TZ).strftime("%Y%m%d")
    for record in payload.split("|"):
        fields = record.split(",")
        if len(fields) not in (5, 6):
            raise ValueError("invalid_day_fields")
        day = datetime.strptime(fields[0], "%Y-%m-%d").date().strftime("%Y%m%d")
        if day > today or day in dates:
            raise ValueError("future_or_duplicate_day")
        op, low, high, close = map(_number, fields[1:5])
        if not low <= min(op, close) <= max(op, close) <= high:
            raise ValueError("invalid_ohlc")
        dates.add(day)
        if day == today:
            excluded.append({"date": fields[0], "reason": "current_day_unfinished"})
            continue
        bars[day] = close
    return bars, excluded, digest


def asof_rows(bars, dates):
    """as-of 映射: 评分日 D 用严格早于 D 的最新 bar;无可用 bar / 陈旧超限 ⇒ 跳过该日。

    返回 [(score_date, bar_date, close)],按 score_date 升序。防前视硬要求(§5.1⑥):
    绝不把 bar D 用于 D 日评分(bar D 覆盖 D+1 清晨,相对 A 股收盘属未来数据)。
    """
    bar_days = sorted(bars)
    out = []
    idx = 0
    for score_day in sorted(dates):
        while idx < len(bar_days) and bar_days[idx] < score_day:
            idx += 1
        if idx == 0:
            continue
        bar_day = bar_days[idx - 1]
        staleness = (datetime.strptime(score_day, "%Y%m%d") - datetime.strptime(bar_day, "%Y%m%d")).days
        if staleness > MAX_STALENESS_DAYS:
            continue
        out.append((score_day, bar_day, bars[bar_day]))
    return out


def verified_day_source(*, bar_date, value, source_url, fetched_at, payload_sha256):
    """已核验日线行在 daily_metric.source 里的元数据(可机检/可追溯)。"""
    if not (VERIFIED_VALUE_RANGE[0] <= float(value) <= VERIFIED_VALUE_RANGE[1]):
        raise ValueError("value_out_of_range")
    if not re.fullmatch(r"[0-9a-f]{64}", payload_sha256 or ""):
        raise ValueError("day_source_missing")
    if source_url != DAY_URL:
        raise ValueError("source_missing_or_mismatch")
    return {**DAY_CONTRACT_VERIFIED, "version": VERIFIED_DAY_VERSION,
            "bar_date": bar_date, "as_of": f"{bar_date[:4]}-{bar_date[4:6]}-{bar_date[6:]}",
            "source_url": source_url, "payload_sha256": payload_sha256,
            "fetched_at": fetched_at.isoformat(),
            "bar_cut_utc": "21:00Z(EDT)/22:00Z(EST)", "price_unit": "CNH per 1 USD"}


def write_verified_rows(conn, rows, *, source_url, fetched_at, payload_sha256):
    """把 as-of 映射结果写入 daily_metric(metric_id='usdcnh'),只允许激活态调用。

    rows: asof_rows() 的输出 [(score_date, bar_date, close)]。幂等(UPSERT)。
    """
    if not activation_enabled():
        raise RuntimeError("FX activation disabled: refusing to write verified usdcnh rows")
    now = datetime.now(TZ).isoformat()
    payload = []
    for score_day, bar_day, value in rows:
        source = verified_day_source(bar_date=bar_day, value=value, source_url=source_url,
                                     fetched_at=fetched_at, payload_sha256=payload_sha256)
        payload.append((score_day, "usdcnh", float(value),
                        json.dumps(source, ensure_ascii=False, sort_keys=True), now))
    conn.executemany(
        "INSERT INTO daily_metric(date, metric_id, value, source, updated_at) VALUES(?,?,?,?,?) "
        "ON CONFLICT(date, metric_id) DO UPDATE SET "
        "value=excluded.value, source=excluded.source, updated_at=excluded.updated_at",
        payload,
    )
    conn.commit()
    return len(payload)
