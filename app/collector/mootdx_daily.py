"""TASK-D1 (mootdx 分支): 全 A 股日线本地拉取（替代 akshare，TCP 7709 不封 IP）。

用 mootdx `bars(frequency=9)` 分页拉全 A 股日线，存 `data/stock_daily.db`
的独立表 `mootdx_daily_raw`（与 D1 akshare 的 `stock_daily_raw` 表隔离，
schema/PK 不同避免冲突）。

设计要点
========
- **数据源**：mootdx 走通达信 TCP 7709，不走 HTTP，不被东财 IP 封锁。
  实测 0.03s/页，单只 4 页 ~0.12s，5200 只串行 ~10min。
- **分页**：mootdx `bars` 单次硬上限 800 行（`offset=800`），`start` 是从
  最新往历史的偏移。循环 start=0→800→1600→...，返回 <800 行止，拼 10 年+
  （~4 页 = 3200 行）。安全上限 12 页（9600 行 ≈ 38 年）。
- **字段映射**：datetime→date(YYYYMMDD)，open/close/high/low→同，
  vol→volume（mootdx 同时给 vol 和 volume，值相同，取 volume），
  amount→amount。**无换手率/涨跌幅**：pct_change 自算
  `(close/prev_close-1)*100`（跨除权日失真，不复权原始价，记录不修）；
  turnover 留 NULL（由 BaoStock D3 补）。
- **存储**：`data/stock_daily.db` 表 `mootdx_daily_raw`，schema =
  code/date/open/high/low/close/volume/amount/pct_change/turnover，
  PK(code,date) + 索引(date) + 索引(code)。WAL 模式 + busy_timeout=5s
  与 worker-D3 (baostock_daily_raw) 并发写安全（写锁 DB 级串行，mootdx
  速度快偶发锁等待自动重试）。
- **进度持久化**：`data/mootdx_progress.json` = {code: last_date_yyyymmdd}。
  断点续传：跑前读它，跳过已采 code；增量：每 code 只拉 progress[code]
  之后到今天。
  **T2(2026-08-27 数据源韧性批)定位降级**:progress 只是加速缓存,库
  (`mootdx_daily_raw`)是事实源。7/21 fallback 轮被 SIGTERM 杀于 50/5527 后,
  覆盖性写入把宇宙抹成 85 只 -> 每日仅采 ~84 行致宽度链断供 37 天。根治双层:
  ①读取侧 `load_progress_reconciled()`(full/update CLI、run_batch、runner 全部
  入口):progress ∪ DB 对账只增不减;②写入侧 `save_progress()` 缩水护栏:
  待写宇宙数 < 库中 DISTINCT code 数即拒绝落盘+告警。人工通道:
  `python -m app.collector.mootdx_daily reconcile`。
- **不复权**：mootdx 默认（与 D1 akshare `adjust=""` 一致）。
- **停服自动切源（2026-11-30 组7，异源兜底链）**：mootdx 通达信行情接口全
  empty 停服时（2026-07-17+ 回归，80 节点 0 可用；2026-11-18~27 又连续 8 个
  交易日全停服），run_batch 连续 `consecutive_fail_limit`（默认 50）只失败后
  走 `run_failover` 统一兜底链，字段映射后写 **同一张 mootdx_daily_raw** 表
  （下游 run_recent/width_history/industry_width 无感）：
    ① **腾讯（首选）**：`tencent_daily` 批量实时快照（收盘后=当日最终日线，
       60 只/请求，实测 120 只 0.5s，覆盖沪/深/北/新三板）补「只差当日一根」；
       是否只缺当日一根**按交易日历判定**（缺失交易日<=1 才用快照，长假不失速）；
       含中间交易日则逐只日K补齐（快照只有最后一根，防中间交易日漏采）。免登录、
       不封 IP——修 2026-11-27 baostock 串行 1625s + 15 只失败的病灶。
    ② **baostock（限流+熔断）**：只采腾讯未解决的残余；请求间隔限流，连续
       登录/网络错误（10001011/10002007）达阈值即熔断，剩余交末级源，防把
       baostock 会话再次打黑（与 public_fund 16:20/17:00 任务结构性错峰）。
    ③ **akshare 东财（末级补漏）**：既有实现，时间预算自限。
  三源都含 turn 换手率 -> 填补 mootdx 原本恒 NULL 的 turnover；服务端
  pctChg/涨跌幅 -> 替代 mootdx 自算(不跨除权失真)；进度写 mootdx_progress.json，
  mootdx 恢复后这些 code 不重复采、自动回归 mootdx 主力。
- **CLI**：`python -m app.collector.mootdx_daily <command>`
    full [--limit N] [--fail-limit N]   全量（断点续传，跳过已采）
    update [--limit N] [--fail-limit N] 增量所有 code（只拉最新 1-2 页 + 过滤）
        --fail-limit: 连续N只失败切异源兜底链(腾讯->baostock->akshare;
                      默认50，验证可设小值如3)
    one CODE                        单只全量回填
    upone CODE                      单只增量
    stats                           库统计
"""
from __future__ import annotations

import datetime as dt
import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

import pandas as pd
from mootdx.quotes import Quotes

# ── 路径 ──────────────────────────────────────────────────────────────────────
_DATA_DIR = Path(__file__).absolute().parent.parent.parent / "data"
STOCK_DB_PATH = _DATA_DIR / "stock_daily.db"
PROGRESS_PATH = _DATA_DIR / "mootdx_progress.json"
CODES_CACHE_PATH = _DATA_DIR / "stock_codes.json"

PAGE_SIZE = 800          # mootdx bars 单次硬上限
MAX_PAGES_FULL = 12      # 全量安全上限（9600 行 ≈ 38 年）
MAX_PAGES_INC = 2        # 增量上限（1600 行 ≈ 6 年，覆盖任何合理 gap）

# ── mootdx 客户端（规避 0.11.x BESTIP 空串 bug） ──────────────────────────────
# 实测可用的备选服务器（按延迟排序，2026-06 验证）
_TDX_SERVERS = [
    ('119.97.185.59', 7709), ('124.70.133.119', 7709), ('116.205.183.150', 7709),
    ('123.60.73.44', 7709),  ('116.205.163.254', 7709), ('121.36.225.169', 7709),
    ('123.60.70.228', 7709), ('124.71.9.153', 7709),    ('110.41.147.114', 7709),
    ('124.71.187.122', 7709),
]


def _probe(ip, port, timeout=2.0):
    """TCP 握手探测，判断服务器是否可达。

    注意：仅测 TCP 握手可达，不验证能否返回行情数据。部分服务器 TCP 可达
    但 bars() 返回空（协议升级/停服）。故 tdx_client 优先用 bestip=True。
    """
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except Exception:
        return False


def _bars_ok(client, code='000001'):
    """发一个真实 bars 请求验证服务器能返回行情数据（非仅 TCP 握手）。"""
    try:
        df = client.bars(symbol=code, frequency=9, offset=10, start=0)
        return df is not None and len(df) > 0
    except Exception:
        return False


def tdx_client(market='std'):
    """创建 mootdx 客户端，规避 0.11.x BESTIP.HQ 空串 bug。

    顺序兜底：
      1) mootdx bestip=True 测速选优（自动选能返回行情的服务器，最可靠）；
      2) bestip 失败 -> 顺序探测 _TDX_SERVERS，用第一个 TCP 可达且 bars 实测通过的；
      3) 再不行 -> 回退裸 factory（老用户 config 已有可用 BESTIP）；
      4) 仍失败 -> 抛 RuntimeError。

    2026-07-12 回归：_TDX_SERVERS 全部 TCP 握手可达但 bars() 返回空（协议升级），
    只有 bestip=True 选出的服务器能正常返回行情，故改为优先 bestip。
    """
    # 1. 优先 bestip=True（mootdx 自动测速选服务器，验证行情可达）
    try:
        client = Quotes.factory(market=market, bestip=True)
        if _bars_ok(client):
            return client
    except Exception:
        pass
    # 2. _TDX_SERVERS 逐个验证（TCP 握手 + bars 实测）
    for ip, port in _TDX_SERVERS:
        if not _probe(ip, port):
            continue
        try:
            client = Quotes.factory(market=market, server=(ip, port))
            if _bars_ok(client):
                return client
        except Exception:
            continue
    # 3. 回退裸 factory
    try:
        return Quotes.factory(market=market)
    except Exception as e:
        raise RuntimeError(
            "所有 mootdx 服务器均不可达或 bars 返回空。海外网络通常全部超时（TCP 7709），"
            "请走国内代理或更新 _TDX_SERVERS 列表。原始错误：%s" % e
        )


# ── DB ────────────────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS mootdx_daily_raw (
  code TEXT NOT NULL,
  date TEXT NOT NULL,
  open REAL, high REAL, low REAL, close REAL,
  volume REAL, amount REAL,
  pct_change REAL,     -- 涨跌幅 %（自算 close/prev_close-1，跨除权日失真）
  turnover REAL,       -- 换手率 %（mootdx 无此字段，留 NULL，BaoStock D3 补）
  PRIMARY KEY (code, date)
);
CREATE INDEX IF NOT EXISTS idx_mootdx_daily_date ON mootdx_daily_raw(date);
CREATE INDEX IF NOT EXISTS idx_mootdx_daily_code ON mootdx_daily_raw(code);
"""


def get_conn() -> sqlite3.Connection:
    STOCK_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STOCK_DB_PATH, timeout=10.0)  # busy_timeout 10s，与 worker-D3 并发写
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn


def init_db() -> None:
    conn = get_conn()
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()


# ── 进度持久化 ────────────────────────────────────────────────────────────────
# T2(2026-08-27 数据源韧性批):进度文件定位降级为「加速缓存」,库(mootdx_daily_raw)
# 是事实源。2026-07-21 fallback 轮被 SIGTERM 杀于 50/5527 后,覆盖性写入把 5527 只
# 宇宙抹成 85 只 -> 7/22 起每日仅采 ~84 行 < width_history MIN_CODES_PER_DAY=1000 ->
# width_history/industry_width 近 30 天写入窗口全跳过(慢性断供 37 天,见
# docs/ops/data-source-outage-diagnosis-20260827.md §②§③)。根治两层:
# ①读取侧 reconcile(load_progress_reconciled):progress ∪ DB 对账,只增不减;
# ②写入侧护栏(save_progress):待写宇宙数 < 库中事实 code 数 -> 拒绝落盘 + 告警。
_DB_COUNT_CACHE: dict[str, tuple[float, int]] = {}  # {db_path: (monotonic_ts, count)}
_DB_COUNT_TTL = 600.0  # 秒。COUNT(DISTINCT code) 大表非廉价,save 高频(save_every=5),
                       # 用 TTL 缓存兜住:全量轮数小时内只实查数次;缓存偏旧只会让护栏
                       # 略宽松(count 低估),不影响安全方向(拒绝阈值以库事实为准)。
                       # 按 DB 路径作 key:同进程内 DB 路径切换(测试/双库工具)不会串值。


def load_progress() -> dict[str, str]:
    """{code: last_date_yyyymmdd}。仅作缓存读取,切任务清单请用 load_progress_reconciled。"""
    if PROGRESS_PATH.exists():
        try:
            return json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def db_progress_snapshot() -> dict[str, str]:
    """从 mootdx_daily_raw 提取事实进度 {code: MAX(date)}(库为事实源)。

    P2-2 容错(2026-08-27 内审):表不存在(init_db 前的新环境/空库)时返空 dict
    而非抛 OperationalError——reconcile 在无表环境语义=「无事实可对账,原样返回」,
    与 _db_code_count 护栏退化放行同哲学。"""
    conn = get_conn()
    try:
        if conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='mootdx_daily_raw'").fetchone() is None:
            return {}
        rows = conn.execute(
            "SELECT code, MAX(date) FROM mootdx_daily_raw GROUP BY code").fetchall()
    finally:
        conn.close()
    return {r[0]: r[1] for r in rows}


def reconcile_progress(progress: dict[str, str]) -> tuple[dict[str, str], int]:
    """progress ∪ DB 对账合并:**只增不减**,DB 为事实源。

    - DB 有而 progress 缺 -> 按 DB MAX(date) 补回(根治宇宙缩水);
    - DB MAX(date) > progress -> 用 DB 值拉高(progress 落后于库事实);
    - progress > DB MAX(date) -> 保留 progress(progress 表示"采到过该日",即便对应行
      暂缺也不倒退——倒退会产生永久漏采窗口,多 upsert 幂等无害)。
    返回 (merged, n_fixed)。
    """
    snap = db_progress_snapshot()
    merged = dict(progress)
    n_fixed = 0
    for code, d in snap.items():
        if d > merged.get(code, ""):
            merged[code] = d
            n_fixed += 1
    return merged, n_fixed


def load_progress_reconciled() -> tuple[dict[str, str], int]:
    """load_progress() + reconcile_progress(),并将合并结果尝试固化回盘。

    固化经 save_progress(带缩水护栏),被拒不影响返回值。
    所有「以 progress 切任务清单/todo」的入口(full/update CLI、run_batch、runner)
    都必须用本函数,不得裸 load——否则残缺文件直接决定宇宙,缩水面放大。
    """
    prog = load_progress()
    merged, n_fixed = reconcile_progress(prog)
    if n_fixed:
        print(f"[mootdx-progress] reconcile: 依库对账修正 {n_fixed} 条,"
              f"宇宙 {len(prog)} -> {len(merged)}(库为事实源)", flush=True)
        try:
            save_progress(merged)
        except Exception as e:  # noqa: BLE001  固化失败不阻塞采集
            print(f"[mootdx-progress] reconcile 固化写盘失败(不影响本次运行): {e}",
                  flush=True)
    return merged, n_fixed


def _db_code_count() -> int:
    """库中事实 code 数(mootdx_daily_raw DISTINCT code;表不存在/DB 异常 -> 0,
    护栏退化放行,不因校验故障阻塞采集)。带 TTL 缓存。"""
    global _DB_COUNT_CACHE
    now = time.monotonic()
    cached = _DB_COUNT_CACHE.get(str(STOCK_DB_PATH))
    if cached is not None and now - cached[0] < _DB_COUNT_TTL:
        return cached[1]
    n = 0
    try:
        conn = get_conn()
        has_tbl = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name='mootdx_daily_raw'").fetchone()[0]
        if has_tbl:
            n = conn.execute(
                "SELECT COUNT(DISTINCT code) FROM mootdx_daily_raw").fetchone()[0]
        conn.close()
    except Exception:  # noqa: BLE001
        n = 0
    _DB_COUNT_CACHE[str(STOCK_DB_PATH)] = (now, n)
    return n


def save_progress(progress: dict[str, str]) -> bool:
    """原子写：先写临时文件再 rename。

    T2 缩水护栏（2026-08-27）：待写宇宙数 < 库中事实 code 数 -> 拒绝覆盖 + stderr/stdout
    双路告警，杜绝「残缺 dict 覆盖性写入抹掉大宇宙」（7/21 SIGTERM 同型事故复发面）。
    返回 True=已写盘；False=被护栏拒绝未写（原返回 None，改 bool 向后兼容）。
    """
    db_n = _db_code_count()
    if len(progress) < db_n:
        import sys as _sys
        msg = (f"[progress-guard][mootdx] REFUSED: 待写 progress 宇宙 {len(progress)} 只"
               f" < 库中事实 {db_n} 只(库为事实源),拒绝覆盖性写入以防宇宙缩水"
               f"(同型事故 2026-07-21: 5527->85 致宽度链断供 37 天);如确需缩容请先核查库状态")
        print(msg, file=_sys.stderr, flush=True)
        print(msg, flush=True)  # stdout 镜像供 update_all 日志扫描层捕获
        return False
    PROGRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PROGRESS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(progress, ensure_ascii=False, indent=None, sort_keys=True),
                   encoding="utf-8")
    tmp.replace(PROGRESS_PATH)
    return True


# ── code 列表 ─────────────────────────────────────────────────────────────────
def load_codes() -> list[str]:
    """读 data/stock_codes.json（D1 缓存的 5527 只）。"""
    data = json.loads(CODES_CACHE_PATH.read_text(encoding="utf-8"))
    codes = data.get("codes") if isinstance(data, dict) else data
    return sorted(str(c) for c in codes if str(c).strip())


# ── 单只拉取 ──────────────────────────────────────────────────────────────────
def _norm_date(s) -> str:
    """'2026-06-23 15:00' / '2026-06-23' / datetime → '20260623'。"""
    if hasattr(s, "strftime"):
        try:
            return s.strftime("%Y%m%d")
        except (ValueError, AttributeError):
            pass
    return str(s)[:10].replace("-", "").replace("/", "")


def _f(v):
    """转 float；NaN/None/非法 → None（不入库）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


def fetch_one(code: str, client=None, max_pages: int | None = None
              ) -> tuple[list[tuple], str, object]:
    """拉单只股票日线，分页拼全历史。返回 (rows, msg, client)。

    rows = [(code, date, open, high, low, close, volume, amount, pct_change, turnover), ...]
    turnover 恒 None（mootdx 无换手率）。pct_change 自算（首行 None）。
    NaN 行过滤；日期归一 YYYYMMDD；按 date 升序。

    max_pages: None=全量（到 <800 行止，安全上限 12 页）；N=限 N 页（增量用）。
    client: 复用外部 client；若 None 则新建。返回的 client 供外部复用（可能被重建）。
    """
    if client is None:
        client = tdx_client()
    cap = MAX_PAGES_FULL if max_pages is None else max_pages

    all_dfs = []
    start = 0
    pages = 0
    while True:
        try:
            df = client.bars(symbol=code, frequency=9, offset=PAGE_SIZE, start=start)
        except Exception as e:
            # 连接可能掉线：重建 client 重试一次
            try:
                client = tdx_client()
                df = client.bars(symbol=code, frequency=9, offset=PAGE_SIZE, start=start)
            except Exception as e2:
                return [], f"fetch err: {type(e2).__name__}: {str(e2)[:150]}", client
        pages += 1
        if df is None or len(df) == 0:
            break
        all_dfs.append(df)
        rows_this = len(df)
        if rows_this < PAGE_SIZE:
            break  # 不足一页 = 已到最早数据
        start += rows_this
        if pages >= cap:
            break

    if not all_dfs:
        return [], "empty", client

    merged = pd.concat(all_dfs, ignore_index=True)
    merged = merged.drop_duplicates(subset='datetime', keep='first')
    merged = merged.sort_values('datetime').reset_index(drop=True)

    # 字段映射 + pct_change 自算
    dates = merged['datetime'].map(_norm_date).tolist()
    opens = merged['open'].map(_f).tolist()
    closes = merged['close'].map(_f).tolist()
    highs = merged['high'].map(_f).tolist()
    lows = merged['low'].map(_f).tolist()
    # mootdx 同时有 vol 和 volume 列（值相同），优先 volume，回退 vol
    if 'volume' in merged.columns:
        vols = merged['volume'].map(_f).tolist()
    else:
        vols = merged['vol'].map(_f).tolist()
    amounts = merged['amount'].map(_f).tolist()

    # pct_change = (close/prev_close - 1) * 100，首行 None
    pct = [None]
    for i in range(1, len(closes)):
        prev, cur = closes[i - 1], closes[i]
        if prev and cur and prev != 0:
            pct.append(round((cur / prev - 1) * 100, 4))
        else:
            pct.append(None)

    rows = []
    for i in range(len(dates)):
        if not dates[i]:
            continue
        rows.append((code, dates[i], opens[i], highs[i], lows[i], closes[i],
                     vols[i], amounts[i], pct[i], None))  # turnover 恒 None
    return rows, f"ok {len(rows)} rows ({pages}p)", client


def upsert_rows(rows: list[tuple]) -> int:
    """批量 upsert 到 mootdx_daily_raw。rows 格式同 fetch_one 返回。"""
    if not rows:
        return 0
    conn = get_conn()
    conn.executemany(
        "INSERT INTO mootdx_daily_raw "
        "(code, date, open, high, low, close, volume, amount, pct_change, turnover) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(code, date) DO UPDATE SET "
        "open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close, "
        "volume=excluded.volume, amount=excluded.amount, pct_change=excluded.pct_change, "
        "turnover=excluded.turnover",
        rows,
    )
    conn.commit()
    conn.close()
    return len(rows)


# ── akshare 第三级兜底（mootdx 停服 + baostock 封禁双亡时,T3 2026-08-27） ─────
# 背景:mootdx 7/12 起停服、baostock 8/25 起 10001011 账号/IP 黑名单连续多日未自解,
# 个股日线链双亡(E28 韧性盘点判定不合格:第三源空置伪兜底)。东财 push2his 日线自带
# 「换手率/涨跌幅」服务端字段,本 fallback 将其写进 mootdx_daily_raw 同一张表
# (baostock fallback 同模式,下游 width_history/industry_width/cleanup_d3d2 无感),
# width 链恢复供给的同时顺势补上 a_turnover_* 分布的非 NULL turnover 取数段(T4)。
_AKSHARE_FALLBACK_BUDGET = float(
    os.environ.get("AKSHARE_FALLBACK_BUDGET", "1500"))  # 秒,默认 25min

# ── 停服自动切源(2026-11-30 组7:异源兜底链 腾讯->baostock->akshare) ──────────
# 依据:体检 /tmp/healthcheck-20261130-a.md P2-1 —— 2026-11-18~27 共 8 个交易日
# mootdx 全停服,baostock 串行兜底 1625s、15 只失败(北交所 baostock 不支持/会话断线)。
# 腾讯(qt.gtimg.cn 快照 + newfqkline 日K)覆盖沪深北、免登录不封 IP,日常「只差当日
# 一根」场景 5200 只 ~1min 采完,作为停服后的首选主源;baostock 降为限流残余源。
_FAILOVER_BUDGET = float(os.environ.get("MOOTDX_FAILOVER_BUDGET", "1500"))
#   整条兜底链预算秒(runner 对 mootdx step SIGALRM 1800s,留 300s 余量防被 alarm 杀半截;
#   预算用尽的 code 留 progress 断点次日接力,不虚报成功)
_TENCENT_KLINE_BUDGET = float(os.environ.get("TENCENT_KLINE_BUDGET", "450"))
#   腾讯日K(多日缺口/全量)时间片秒;快照阶段本身分钟级,不单独设预算
_BAOSTOCK_FALLBACK_BUDGET = float(os.environ.get("BAOSTOCK_FALLBACK_BUDGET", "480"))
#   baostock 残余段预算秒(限流后单只 ~0.5s,480s 约 950 只;超出交 akshare 末级)
_BAOSTOCK_FALLBACK_INTERVAL = float(os.environ.get("BAOSTOCK_FALLBACK_INTERVAL", "0.4"))
#   baostock 兜底请求间隔秒(叠加 baostock_daily 自带 0.1s 节流 = ~0.5s/只,限流防黑)
_BAOSTOCK_FALLBACK_BREAKER = int(os.environ.get("BAOSTOCK_FALLBACK_BREAKER", "5"))
#   连续登录/网络错误达此数即熔断(交 akshare),防 10001011/10002007 风暴
#   快照只覆盖「当日一根」:是否可走快照按**交易日历**判定(见 _trading_days_missing)——
#   缺失交易日 <=1 才走快照;长假/周末的自然空档不算缺口, 不会把全市场推去逐只日K。
#   baostock 网络/黑名单错误码(与 baostock_daily._NETWORK_ERROR_CODES 同族 + 登录失败),
#   命中即计入熔断(残余交 akshare, 不硬刷)
_BAOSTOCK_NET_ERROR_CODES = (
    "10001001", "10001011", "10002001", "10002002", "10002003",
    "10002004", "10002005", "10002006", "10002007", "10002008",
)


def _is_baostock_net_err(msg: str) -> bool:
    """baostock 返回/异常文本是否属登录/网络类(熔断判据)。"""
    if not msg:
        return False
    low = msg.lower()
    if "login failed" in low:
        return True
    return any(code in msg for code in _BAOSTOCK_NET_ERROR_CODES)


def _stage_budget(stage_budget: float, deadline: float | None) -> float:
    """单源预算 = min(该源默认预算, 整链剩余时间);<=0 表示已无时间。"""
    if deadline is None:
        return stage_budget
    left = deadline - time.monotonic()
    return max(0.0, min(stage_budget, left))


def _gap_days(last: str | None, today: str) -> int | None:
    """progress 末日到 today 的日历天数;无/非法 -> None(按全量历史处理)。"""
    if not last:
        return None
    try:
        d1 = dt.datetime.strptime(last, "%Y%m%d").date()
        d2 = dt.datetime.strptime(today, "%Y%m%d").date()
    except (TypeError, ValueError):
        return None
    return (d2 - d1).days


def _weekday_days(start: str, end: str) -> list[str]:
    """[start, end] 内的周一至周五(周末启发式, 不含节假日)。

    仅当日历不可用/未覆盖 today 时的保守兜底: 节假日的工作日会被多算,
    方向=「宁可多走日K, 绝不漏交易日」。
    """
    try:
        d0 = dt.datetime.strptime(start, "%Y%m%d").date()
        d1 = dt.datetime.strptime(end, "%Y%m%d").date()
    except (TypeError, ValueError):
        return []
    out: list[str] = []
    cur = d0
    while cur <= d1:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y%m%d"))
        cur += dt.timedelta(days=1)
    return out


def _calendar_missing_days(last: str, today: str) -> int | None:
    """(last, today] 内缺失的交易日个数(用 app/calendar 交易日历);不可用/未覆盖 -> None。

    日历覆盖判据: 缓存最大日期 >= today(akshare 年度交易日表含未来日期, 正常刷新
    必覆盖 today; 跨年未刷新则判不可用 -> 走周末启发式保守兜底)。
    """
    try:
        from .. import calendar as _cal  # app/calendar.py(延迟 import, 不拖慢采集启动)
        dates = _cal._load_trade_dates()  # 只读, 仅用于「是否覆盖 today」判定
        if not dates or max(dates) < today:
            return None
        return sum(1 for d in _cal.trading_days_between(last, today) if d > last)
    except Exception:  # noqa: BLE001  日历异常 -> None(保守兜底)
        return None


def _trading_days_missing(last: str | None, today: str) -> int | None:
    """(last, today] 内缺失的**交易日**个数;last 缺失/非法 -> None。

    用途(2026-11-30 组7 审查 F1): 腾讯快照只有「当日一根」, 只有当缺失交易日
    <=1 时才能用快照;否则中间交易日会被永久漏采(progress 被推到 today 后不再回补)。
    旧实现按自然日 gap<=5 判定 -> progress=周四、today=次周一(含周五交易日)会漏采。

    判定链: ①交易日历(准, 长假不误判) ②日历不可用/跨年未刷新 -> 周末启发式
    (节假日偏保守, 宁可多走日K不漏交易日)。
    """
    if not last:
        return None
    gap = _gap_days(last, today)
    if gap is None:
        return None
    if gap <= 0:
        return 0
    cal_missing = _calendar_missing_days(last, today)
    if cal_missing is not None:
        return cal_missing
    if gap > 40:  # 远超任何法定长假(<=9 天), 必是多交易日缺口, 不必逐日枚举
        return 2
    return sum(1 for d in _weekday_days(last, today) if d > last)


def _to_mootdx_row(code: str, bar: dict) -> tuple:
    """腾讯 bar -> mootdx_daily_raw 行(字段顺序与 fetch_one 一致)。"""
    return (str(code), bar["date"], bar["open"], bar["high"], bar["low"],
            bar["close"], bar["volume"], bar["amount"], bar["pct_change"],
            bar["turnover"])


def _run_tencent_fallback(codes: list[str], *, progress: dict[str, str],
                          incremental: bool, today: str,
                          verbose: bool = True,
                          budget: float | None = None) -> tuple[int, int, set[str]]:
    """腾讯异源兜底(停服自动切主源的首选)。返回 (写入行数, 已解决数, 已解决集合)。

    两路分流(按 progress 缺口的**交易日**数, 见 _trading_days_missing):
      · 只缺当日一根(incremental 且缺失交易日 <=1; 长假/周末空档不算缺口):
        批量实时快照(60 只/请求, 收盘后即当日最终日线);
      · 缺多个交易日 / 非增量 / 无 progress: 逐只日K历史(2016 起, 按预算翻页),
        中间交易日一并补齐(快照只给最后一根, 不能用于多日缺口, 见审查 F1)。

    停牌/盘前判定: 同批快照里「有成交」占比 >=50% 才认定当日是交易日;此时
    volume==0 的 code 按「当日停牌无日线」记已解决(不计失败);同批全无成交
    (盘前/休市)一律不判定, 留给下级源, 防「盘前跑一轮把全市场标成已解决」静默空转。
    """
    from . import tencent_daily as _td  # 延迟 import(requests 轻量, 但保持与 akshare 同模式)
    if not codes:
        return 0, 0, set()
    end = time.monotonic() + budget if budget and budget > 0 else None
    done: set[str] = set()
    total_rows = 0

    spot_codes: list[str] = []
    for c in codes:
        # 北交所/新三板(8/4/92)不采: 主宽度宇宙不含北交所(#101 拍板 + #163 口径,
        # 混入会把涨跌家数凭空放大); 记已解决(口径外, 不计失败), 与 baostock skip_bj 同义
        if str(c).startswith(("92", "8", "4")):
            done.add(c)
            continue
        last = progress.get(c)
        if last and last >= today:
            done.add(c)
            continue
        # 只有「缺 <=1 个交易日」才走快照(快照只含最后一根);多日缺口走日K补齐,
        # 否则 progress 推到 today 后中间交易日永久缺失(F1)
        missing = _trading_days_missing(last, today)
        if incremental and missing is not None and missing <= 1:
            spot_codes.append(c)

    # ① 批量实时快照(只差当日一根)
    for i in range(0, len(spot_codes), max(1, _td.BATCH_SIZE)):
        if end is not None and time.monotonic() >= end:
            if verbose:
                print("    [tencent-spot] 预算用尽, 剩余交下级源", flush=True)
            break
        chunk = spot_codes[i:i + max(1, _td.BATCH_SIZE)]
        batch = _td.fetch_spot_batch(chunk)
        alive = sum(1 for b in batch.values() if (b.get("volume") or 0) > 0)
        session_alive = alive >= max(1, len(batch) // 2) if batch else False
        new_rows: list[tuple] = []
        for c in chunk:
            b = batch.get(c)
            if not b:
                continue
            last = progress.get(c)
            d = b["date"]
            if last and d <= last:
                if d == last:  # 停牌/非交易日: 无新数据, 记已解决
                    done.add(c)
                continue
            if (b.get("volume") or 0) <= 0:
                if session_alive:  # 当日是交易日 -> 该股停牌, 当日无日线
                    done.add(c)
                continue
            new_rows.append(_to_mootdx_row(c, b))
            progress[c] = d
            done.add(c)
        if new_rows:
            total_rows += upsert_rows(new_rows)
        if verbose and new_rows and (i // max(1, _td.BATCH_SIZE)) % 10 == 0:
            print(f"    [tencent-spot] {i + len(chunk)}/{len(spot_codes)}: "
                  f"+{len(new_rows)} rows", flush=True)

    # ② 日K历史(多日缺口/全量/快照未覆盖的残余)
    rest = [c for c in codes if c not in done]
    save_every = 20
    for j, c in enumerate(rest):
        if end is not None and time.monotonic() >= end:
            if verbose:
                print(f"    [tencent-kline] 预算 {(budget or 0):.0f}s 用尽于 {j}/{len(rest)},"
                      f"其余交 baostock/akshare", flush=True)
            break
        last = progress.get(c)
        if last and last >= today:
            done.add(c)
            continue
        if incremental and last:
            # 45 天回看: 保证缺口首行的 pct_change 有前收盘可算
            start_dt = dt.datetime.strptime(last, "%Y%m%d").date() - dt.timedelta(days=45)
            start = start_dt.strftime("%Y%m%d")
        else:
            start = "20160101"  # 与 baostock fallback 同口径(2016 起, 老段单独补)
        try:
            rows, msg = _td.fetch_kline(c, start, today)
        except Exception as e:  # noqa: BLE001  单只失败继续
            if verbose:
                print(f"    [tencent-kline {j+1}/{len(rest)}] {c}: ERR "
                      f"{type(e).__name__}: {str(e)[:100]}", flush=True)
            continue
        if not rows:
            # 源返空: 仅当此前无任何历史(last 缺失=退市/无效代码)才记已解决;
            # 已知历史却返空 = 源端异常(如盘前/接口抖动), 留给下级源, 不虚报成功
            if last is None and msg in ("empty", "ok 0 rows"):
                done.add(c)
            continue
        new = [r for r in rows if not last or r[1] > last]
        if not new:
            done.add(c)
            continue
        total_rows += upsert_rows(new)
        progress[c] = max(r[1] for r in new)
        done.add(c)
        if verbose and (j + 1) % 100 == 0:
            print(f"    [tencent-kline {j+1}/{len(rest)}] {c}: +{len(new)} rows",
                  flush=True)
        if (j + 1) % save_every == 0:
            save_progress(progress)

    save_progress(progress)
    return total_rows, len(done), done


def _run_akshare_fallback(codes: list[str], *, progress: dict[str, str],
                          incremental: bool, today: str,
                          verbose: bool = True,
                          budget: float | None = None) -> tuple[int, int, int]:
    """akshare(东财 push2his)三级兜底采剩余 codes,写 mootdx_daily_raw 同表。

    - 覆盖口径仅 SH/SZ(与 mootdx 主链一致),北交所/老三板前缀 code 跳过;
    - progress[code]>=today 的跳过 -> baostock fallback 刚成功的 code 自动去重,
      故可在 baostock fallback 之后**无条件**调用(只补漏,不重复请求);
    - 时间预算自限(_AKSHARE_FALLBACK_BUDGET 秒,默认 25min < runner mootdx step
      SIGALRM 30min):到点保存进度退出,断点续传次日接力,防被 alarm 杀到半截;
    - CooldownError(东财封 IP 信号)捕获后停止本轮不硬刷(进度已留存);
    - 节流:每只 1s+jitter(复用 stock_daily._throttle 档位);
    - 字段映射:stock_daily.fetch_one 12 列 -> mootdx_daily_raw 10 列
      (amplitude/pct_amt 丢弃;turnover 用东财服务端值填 NULL 位;pct_change
      服务端算不跨除权失真,与 baostock fallback 同口径优势)。

    返回 (total_rows, ok_codes, skip_bj_codes)。
    """
    from . import stock_daily as _sd  # 延迟 import(akshare 重;无循环依赖)
    if not codes:
        return 0, 0, 0
    recent_start = "20160101"
    total_rows = 0
    ok = 0
    skip_bj = 0
    save_every = 5
    _budget = _AKSHARE_FALLBACK_BUDGET if budget is None else budget
    budget_end = time.monotonic() + _budget if _budget > 0 else None

    for j, code in enumerate(codes):
        last = progress.get(code)
        if last and last >= today:
            continue
        if code.startswith(("8", "4", "92")):  # 北交所/新三板:主链口径外
            skip_bj += 1
            continue
        if budget_end is not None and time.monotonic() >= budget_end:
            if verbose:
                print(f"    [akshare-fallback] 时间预算 "
                      f"{_budget:.0f}s 用尽于 {j+1}/{len(codes)},"
                      f"保存进度留续传(下轮接力)", flush=True)
            break
        # 起始日期(增量从 progress+1;full 或无 progress 从 2016 起)
        if incremental and last:
            d = dt.datetime.strptime(last, "%Y%m%d").date() + dt.timedelta(days=1)
            start = d.strftime("%Y%m%d")
        else:
            start = recent_start
        if start > today:
            continue
        try:
            sd_rows, msg = _sd.fetch_one(code, start, today)
        except _sd.CooldownError as ce:
            if verbose:
                print(f"    [akshare-fallback] {code}: 东财封 IP 信号({ce}),"
                      f"停止本轮(进度已存)", flush=True)
            break
        except Exception as e:  # noqa: BLE001  单只失败记日志继续
            if verbose and (j + 1) % 100 == 0:
                print(f"    [akshare-fallback {j+1}/{len(codes)}] {code}: ERR "
                      f"{type(e).__name__}: {str(e)[:100]}", flush=True)
            continue
        if not sd_rows:
            if verbose and (j + 1) % 100 == 0:
                print(f"    [akshare-fallback {j+1}/{len(codes)}] {code}: {msg}",
                      flush=True)
            continue
        # 12 列 -> mootdx_daily_raw 10 列:(0,1,2,3,4,5,6,7,9,11)
        mrows = [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[9], r[11])
                 for r in sd_rows]
        n = upsert_rows(mrows)
        total_rows += n
        ok += 1
        progress[code] = max(r[1] for r in mrows)
        if verbose and (j + 1) % 50 == 0:
            print(f"    [akshare-fallback {j+1}/{len(codes)}] {code}: +{n} rows "
                  f"(akshare 东财)", flush=True)
        if (j + 1) % save_every == 0:
            save_progress(progress)

    if (j + 1) % save_every != 0:  # 收尾落盘(循环未中断于 save 点时)
        save_progress(progress)
    return total_rows, ok, skip_bj
# 字段映射 baostock row -> mootdx_daily_raw row:
#   baostock = (code, date, open, high, low, close, volume, amount,
#               turnover, pct_change, preclose)
#   mootdx   = (code, date, open, high, low, close, volume, amount,
#               pct_change, turnover)
# 即交换 turnover/pct_change 位置、丢弃 preclose。
# baostock 含 turn(换手率) -> 填补 mootdx 原本恒 NULL 的 turnover；
# baostock pctChg(服务端算) -> 比 mootdx 自算 close/prev_close-1 更准(不跨除权失真)。
def _baostock_to_mootdx_rows(bs_rows: list[tuple]) -> list[tuple]:
    """baostock fetch_one 返回的 rows -> mootdx_daily_raw 入库格式。"""
    # baostock row: (code[0], date[1], open[2], high[3], low[4], close[5],
    #                volume[6], amount[7], turnover[8], pct_change[9], preclose[10])
    # mootdx row:   (code, date, open, high, low, close, volume, amount,
    #                pct_change, turnover)
    return [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[9], r[8])
            for r in bs_rows]


def _run_baostock_fallback(codes: list[str], *, progress: dict[str, str],
                           incremental: bool, today: str,
                           verbose: bool = True,
                           budget: float | None = None) -> tuple[int, int, int]:
    """mootdx 停服兜底链的**残余源**: baostock 限流 + 熔断(腾讯未解决的 code 才进来)。

    增量模式: 从 progress[code]+1 到 today（无 progress 则从 2016-01-01）。
    全量模式: 从 2016-01-01 到 today（覆盖下游近 10 年需求；1990-2015 老段
              由 baostock old 命令单独补，fallback 不采老段避免耗时）。
    今天已采(progress[code]>=today)的跳过。北交所 code 由 baostock 内部跳过。

    限流/错峰(2026-11-30 组7):
      - 每个 code 前额外 sleep `BAOSTOCK_FALLBACK_INTERVAL`(默认 0.4s, 叠自带 0.1s)；
      - 连续登录/网络错误(10001011 黑名单 / 10002007 断链 / login failed)达
        `BAOSTOCK_FALLBACK_BREAKER`(默认 5)即熔断退出, 残余交 akshare 末级——
        防「停服日把 baostock 会话打黑 1625s、拖垮 public_fund 等共用账号任务」；
      - 单段预算 `budget` 秒(默认 BAOSTOCK_FALLBACK_BUDGET=480), 用尽即停留断点。

    进度写 mootdx_progress.json（非 baostock_progress.json），保证 mootdx
    恢复后这些 code 不重复采、自动回归 mootdx 主力。

    返回 (total_rows, ok_codes, skip_bj_codes)。
    """
    from . import baostock_daily  # 延迟 import，避免启动开销/循环依赖
    baostock_daily._ensure_login()
    recent_start = baostock_daily.RECENT_START.replace("-", "")  # '20160101'
    _budget = _BAOSTOCK_FALLBACK_BUDGET if budget is None else budget
    budget_end = time.monotonic() + _budget if _budget > 0 else None
    total_rows = 0
    ok = 0
    skip_bj = 0
    save_every = 5
    consec_err = 0

    for j, code in enumerate(codes):
        last = progress.get(code)
        # 今天已采跳过（full/incremental 通用）
        if last and last >= today:
            continue
        if budget_end is not None and time.monotonic() >= budget_end:
            if verbose:
                print(f"    [fallback] 预算 {_budget:.0f}s 用尽于 {j+1}/{len(codes)},"
                      f"其余交 akshare 末级(断点已存)", flush=True)
            break
        # 起始日期
        if incremental and last:
            d = dt.datetime.strptime(last, "%Y%m%d").date() + dt.timedelta(days=1)
            start = d.strftime("%Y%m%d")
        else:
            start = recent_start  # full 或无 progress -> 从 2016 起
        end = today
        if start.replace("-", "") > end.replace("-", ""):
            continue
        if _BAOSTOCK_FALLBACK_INTERVAL > 0:
            time.sleep(_BAOSTOCK_FALLBACK_INTERVAL)  # 限流: 降 baostock 会话压力

        try:
            bs_rows, msg = baostock_daily.fetch_one(code, start, end)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:120]}"
            if _is_baostock_net_err(err):
                consec_err += 1
                if consec_err >= _BAOSTOCK_FALLBACK_BREAKER:
                    if verbose:
                        print(f"    [fallback] 连续 {consec_err} 次登录/网络错误"
                              f"({err[:80]}), 熔断退出, 残余交 akshare 末级", flush=True)
                    break
            if verbose:
                print(f"    [fallback {j+1}/{len(codes)}] {code}: ERR {err[:100]}",
                      flush=True)
            continue
        if _is_baostock_net_err(msg):
            consec_err += 1
            if consec_err >= _BAOSTOCK_FALLBACK_BREAKER:
                if verbose:
                    print(f"    [fallback] baostock 熔断({msg[:80]}), 残余交 akshare",
                          flush=True)
                break
            continue
        consec_err = 0
        if not bs_rows:
            if "skip bj" in msg:
                skip_bj += 1
            elif verbose and (j + 1) % 100 == 0:
                print(f"    [fallback {j+1}/{len(codes)}] {code}: {msg}", flush=True)
            continue

        mootdx_rows = _baostock_to_mootdx_rows(bs_rows)
        n = upsert_rows(mootdx_rows)
        total_rows += n
        ok += 1
        progress[code] = max(r[1] for r in mootdx_rows)
        if verbose and (j + 1) % 50 == 0:
            print(f"    [fallback {j+1}/{len(codes)}] {code}: +{n} rows "
                  f"(baostock)", flush=True)
        if (j + 1) % save_every == 0:
            save_progress(progress)

    # 不主动 logout：baostock login 进程级幂等，退出自然释放；避免影响可能
    # 并行的 baostock pipeline 的全局 login 状态。
    return total_rows, ok, skip_bj


def run_failover(codes: list[str], *, progress: dict[str, str],
                 incremental: bool, today: str, verbose: bool = True,
                 budget: float | None = None) -> dict:
    """mootdx 不可用时统一异源兜底链: 腾讯(主) -> baostock(限流/熔断) -> akshare(末级)。

    2026-11-30 组7 落点(体检 P2-1): mootdx 连续 8 个交易日全停服期间, 原链路直接
    退 baostock 串行 1625s、15 只失败。本链改为先切腾讯(覆盖沪深北、免登录不封 IP,
    只差当日一根时分钟级), baostock 仅采腾讯未解决残余并限流/熔断, akshare 末级补漏。

    预算: 整链默认 `MOOTDX_FAILOVER_BUDGET`=1500s(runner SIGALRM 1800s 留余量),
    每源再按该源默认预算与剩余时间取小; 预算用尽的 code 留 progress 断点次日接力,
    不虚报成功(§23.15 数据就绪优先于按时收工)。

    返回 {rows, ok, done(set), by_source{tencent,baostock,akshare}, errors[list]}。
    """
    total_budget = _FAILOVER_BUDGET if budget is None else budget
    # budget<=0 = 已无时间(跳过全部源, 留断点); None = 用默认整链预算
    deadline = time.monotonic() + max(0.0, total_budget)
    by_source = {"tencent": 0, "baostock": 0, "akshare": 0}
    errors: list[str] = []
    rows = 0
    done: set[str] = set()

    # ① 腾讯(首选异源)
    _tb = _stage_budget(_TENCENT_KLINE_BUDGET, deadline)
    if _tb > 0:
        try:
            t_rows, t_ok, t_done = _run_tencent_fallback(
                codes, progress=progress, incremental=incremental, today=today,
                verbose=verbose, budget=_tb)
            rows += t_rows
            by_source["tencent"] = t_ok
            done |= t_done
        except Exception as e:  # noqa: BLE001  腾讯挂 -> 继续 baostock, 不阻断
            errors.append(f"tencent: {type(e).__name__}: {str(e)[:100]}")

    # ② baostock(腾讯未解决残余; 限流+熔断)
    _bb = _stage_budget(_BAOSTOCK_FALLBACK_BUDGET, deadline)
    remaining = [c for c in codes if c not in done]
    if remaining and _bb > 0:
        try:
            b_rows, b_ok, _b_skip = _run_baostock_fallback(
                remaining, progress=progress, incremental=incremental, today=today,
                verbose=verbose, budget=_bb)
            rows += b_rows
            by_source["baostock"] = b_ok
        except Exception as e:  # noqa: BLE001  登录失败等 -> 交 akshare
            errors.append(f"baostock: {type(e).__name__}: {str(e)[:100]}")
        for c in remaining:
            if (progress.get(c) or "") >= today:
                done.add(c)

    # ③ akshare 东财(末级补漏, 既有实现)
    _ab = _stage_budget(_AKSHARE_FALLBACK_BUDGET, deadline)
    remaining2 = [c for c in codes if c not in done]
    if remaining2 and _ab > 0:
        try:
            a_rows, a_ok, _a_skip = _run_akshare_fallback(
                remaining2, progress=progress, incremental=incremental, today=today,
                verbose=verbose, budget=_ab)
            rows += a_rows
            by_source["akshare"] = a_ok
        except Exception as e:  # noqa: BLE001
            errors.append(f"akshare: {type(e).__name__}: {str(e)[:100]}")
        for c in remaining2:
            if (progress.get(c) or "") >= today:
                done.add(c)

    save_progress(progress)
    return {"rows": rows, "ok": len(done), "done": done,
            "by_source": by_source, "errors": errors}


def _dedupe(seq: list[str]) -> list[str]:
    """保序去重(兜底链入参 = 已失败 + 剩余; 两者可能交集)。"""
    seen: set[str] = set()
    out: list[str] = []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


# ── 增量更新（单只） ──────────────────────────────────────────────────────────
def update_one(code: str, progress: dict[str, str] | None = None,
               client=None, today: str | None = None
               ) -> tuple[int, str, object]:
    """增量拉单只：拉最近 2 页（~6 年），过滤 date > progress[code]。

    mootdx bars 始终从最新往历史拉，无法指定 start_date。增量策略：
    拉 2 页（1600 行 ≈ 6 年）覆盖任何合理 gap，过滤 > progress[code] 的行。
    返回 (新增/更新行数, msg, client)。
    """
    if progress is None:
        # P2-3: 单只兜底入口也走 reconciled(缩水态下 last 缺失会误回退全量重采)
        progress, _fx = load_progress_reconciled()
    if today is None:
        today = dt.date.today().strftime("%Y%m%d")
    last = progress.get(code)

    # 增量跳过：今天已采（last>=today）直接返回，不发 TCP 请求。
    # mootdx 是 5203 codes 串行主力，update_all 当日重复跑或多数 code 当日已采，
    # 跳过省 ~10-25min。日 K 未收盘本就无新数据，last>=today 跳过安全。
    if last and last >= today:
        return 0, f"up-to-date (last={last})", client

    rows, msg, client = fetch_one(code, client=client, max_pages=MAX_PAGES_INC)
    if not rows:
        return 0, msg, client
    if last:
        rows = [r for r in rows if r[1] > last]
    if not rows:
        return 0, f"up-to-date (last={last})", client
    n = upsert_rows(rows)
    new_last = max(r[1] for r in rows)
    progress[code] = new_last
    return n, f"ok +{n} (last={new_last})", client


# ── 批量 ──────────────────────────────────────────────────────────────────────
def run_batch(codes: list[str], *, incremental: bool = False,
              save_every: int = 5, verbose: bool = True,
              consecutive_fail_limit: int = 50,
              today: str | None = None) -> dict:
    """批量拉取。incremental=True 走 update_one（拉 2 页+过滤），否则全量回填。

    串行（mootdx TCP 连接数安全；0.12s/只，5200 只 ~10min）。
    client 复用，遇错重建重试。进度每 save_every 只落盘。

    consecutive_fail_limit: 连续 N 只失败(无 rows)提前终止，避免数据源异常
        (服务端限流/封 IP/返回全 empty)时 5200 只空转数小时触发耗时告警。
        正常时偶发 empty 不会连续达阈值；50 只连续失败 ≈ 数据源已坏。
        触达后走 `run_failover` 异源兜底链(腾讯->baostock->akshare, 见模块头),
        已失败 + 剩余 code 全部补采, 补到的从 fail 挪回 ok(体检 2026-11-30 P2-1)。

    today: 运行日 YYYYMMDD(默认本机当天)。测试注入固定日(L51 冻结运行日),
        生产不传。
    """
    init_db()
    # T2:裸 load 换 reconciled(load ∪ DB 对账),残缺文件不再决定宇宙
    progress, _fixed = load_progress_reconciled()
    if today is None:
        today = dt.date.today().strftime("%Y%m%d")
    ok = fail = total_rows = 0
    consecutive_fails = 0
    aborted = False
    fallback_used = False
    fallback_rows = 0
    fallback_ok = 0
    fallback_by_source: dict[str, int] = {}
    failed_codes: list[str] = []
    details: list[tuple] = []
    client = None
    t_start = time.time()

    try:
        client = tdx_client()
    except Exception as e:
        # mootdx 整体不可达(连 client 都建不起) -> 秒级切异源兜底链采全部 code，
        # 避免逐只 5s 超时累计 7h（2026-07-17 事故根因：当时此分支直接 return 全 fail
        # 不 fallback，5203 只空转 7.28h）。腾讯/baostock/akshare 均独立 HTTP 源，
        # 不受 mootdx/通达信 TCP 7709 停服影响。
        if verbose:
            print(f"!! tdx_client init failed: {e}", flush=True)
            print(f"  ⚠ mootdx 完全不可达，全部 {len(codes)} 只改用 "
                  f"腾讯->baostock->akshare 兜底链", flush=True)
        fb = run_failover(codes, progress=progress, incremental=incremental,
                          today=today, verbose=verbose)
        save_progress(progress)
        elapsed = time.time() - t_start
        if verbose:
            print(f"=== batch done (mootdx不可达+异源兜底链): "
                  f"ok={fb['ok']} fail={len(codes) - fb['ok']} rows={fb['rows']} "
                  f"by_source={fb['by_source']} elapsed={elapsed:.0f}s ===",
                  flush=True)
        err = "; ".join([str(e)[:150]] + list(fb["errors"]))
        return {"ok": fb["ok"], "fail": len(codes) - fb["ok"],
                "total_rows": fb["rows"], "processed": len(codes), "details": [],
                "elapsed": elapsed, "aborted": True, "fallback_used": True,
                "fallback_rows": fb["rows"], "fallback_ok": fb["ok"],
                "fallback_by_source": fb["by_source"], "error": err}

    for i, code in enumerate(codes):
        try:
            if incremental:
                n, msg, client = update_one(code, progress=progress, client=client, today=today)
            else:
                # 全量回填：跳过已采到今天的
                last = progress.get(code)
                if last and last >= today:
                    ok += 1
                    consecutive_fails = 0
                    if verbose and (i + 1) % 500 == 0:
                        print(f"  [{i+1}/{len(codes)}] {code}: skip (last={last})", flush=True)
                    continue
                rows, msg, client = fetch_one(code, client=client)
                if rows:
                    n = upsert_rows(rows)
                    progress[code] = max(r[1] for r in rows)
                else:
                    n = 0
            if n > 0 or "ok" in msg or "up-to-date" in msg:
                ok += 1
                consecutive_fails = 0
                total_rows += n
                details.append((code, "ok", msg))
            else:
                fail += 1
                consecutive_fails += 1
                failed_codes.append(code)
                details.append((code, "fail", msg))
            if verbose and (i + 1) % 100 == 0:
                elapsed = time.time() - t_start
                rate = (i + 1) / elapsed if elapsed > 0 else 0
                eta = (len(codes) - i - 1) / rate if rate > 0 else 0
                print(f"  [{i+1}/{len(codes)}] {code}: {msg} | "
                      f"elapsed {elapsed:.0f}s, {rate:.1f}/s, ETA {eta:.0f}s", flush=True)
        except Exception as e:  # noqa: BLE001  其它错误记 fail 不中断
            fail += 1
            consecutive_fails += 1
            failed_codes.append(code)
            details.append((code, "fail", f"{type(e).__name__}: {str(e)[:150]}"))
            if verbose:
                print(f"  [{i+1}/{len(codes)}] {code}: ERR {type(e).__name__}: "
                      f"{str(e)[:150]}", flush=True)
            # 重建 client 防连接坏掉
            try:
                client = tdx_client()
            except Exception:
                pass
        if (i + 1) % save_every == 0:
            save_progress(progress)
        # 连续失败提前终止：mootdx 全 empty/封 IP/停服时，走异源兜底链
        # 腾讯(主)->baostock(限流)->akshare(末级) 采「已失败 + 剩余」code,
        # 写 mootdx_daily_raw（下游无感），避免 5200 只空转数小时。
        if (consecutive_fail_limit > 0
                and consecutive_fails >= consecutive_fail_limit
                and not aborted):
            aborted = True
            remaining_codes = codes[i + 1:]
            fallback_codes = _dedupe(failed_codes + remaining_codes)
            if verbose:
                print(f"  ⚠ 连续{consecutive_fails}只失败(阈值{consecutive_fail_limit})，"
                      f"mootdx 疑似全停服，已失败{len(failed_codes)}只+剩余"
                      f"{len(remaining_codes)}只改用 腾讯->baostock->akshare 兜底链",
                      flush=True)
            if fallback_codes:
                fallback_used = True
                spent = time.time() - t_start
                fb = run_failover(fallback_codes, progress=progress,
                                  incremental=incremental, today=today,
                                  verbose=verbose,
                                  budget=max(60.0, _FAILOVER_BUDGET - spent))
                done = fb["done"]
                # 兜底链补回的已失败 code 从 fail 挪回 ok(体检口径: 失败数应归零)
                fixed = sum(1 for c in failed_codes if c in done)
                ok += fixed
                fail -= fixed
                rest_ok = sum(1 for c in remaining_codes if c in done)
                ok += rest_ok
                fail += len(remaining_codes) - rest_ok
                fallback_rows = fb["rows"]
                fallback_ok = len(done)
                fallback_by_source = fb["by_source"]
                total_rows += fb["rows"]
                if fb["errors"] and verbose:
                    print(f"  ⚠ 兜底链部分源失败: {'; '.join(fb['errors'])[:200]}",
                          flush=True)
            break

    # 收尾补漏(「失败个股当日补到」, 2026-11-30 组7): 未触达连续失败阈值的零星失败
    # (正常日偶发 empty/个别 source 抖动)也走一次腾讯兜底; 成本秒级(只查失败 code),
    # 补不到的(真无数据: 退市/长期停牌)保持 fail 不虚报。北交所口径外由腾讯段自行跳过。
    if fail > 0 and not aborted and failed_codes:
        spent = time.time() - t_start
        fb = run_failover(_dedupe(failed_codes), progress=progress,
                          incremental=incremental, today=today, verbose=verbose,
                          budget=max(30.0, min(300.0, _FAILOVER_BUDGET - spent)))
        done = fb["done"]
        fixed = sum(1 for c in failed_codes if c in done)
        if fixed:
            ok += fixed
            fail -= fixed
            total_rows += fb["rows"]
            fallback_used = True
            fallback_rows += fb["rows"]
            fallback_ok += fixed
            for k, v in fb["by_source"].items():
                fallback_by_source[k] = fallback_by_source.get(k, 0) + v
        if fb["errors"] and verbose:
            print(f"  ⚠ 收尾补漏兜底部分源失败: {'; '.join(fb['errors'])[:200]}",
                  flush=True)

    save_progress(progress)
    elapsed = time.time() - t_start
    if verbose:
        abort_tag = ""
        if aborted:
            abort_tag = " ABORTED(mootdx停服" + (
                f"+异源兜底链 {fallback_by_source}: +{fallback_rows}rows/"
                f"{fallback_ok}codes)" if fallback_used else ")")
        print(f"=== batch done: ok={ok} fail={fail} rows={total_rows} "
              f"processed={ok + fail}/{len(codes)} elapsed={elapsed:.0f}s{abort_tag} ===",
              flush=True)
    return {"ok": ok, "fail": fail, "total_rows": total_rows,
            "processed": ok + fail, "details": details, "elapsed": elapsed,
            "aborted": aborted, "fallback_used": fallback_used,
            "fallback_rows": fallback_rows, "fallback_ok": fallback_ok,
            "fallback_by_source": fallback_by_source}


# ── CLI ───────────────────────────────────────────────────────────────────────
# 命令: full / update / one CODE / upone CODE / stats / reconcile(从库重建进度)
def _cli(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 1
    cmd = argv[1]
    init_db()

    if cmd == "stats":
        conn = get_conn()
        n_codes = conn.execute("SELECT COUNT(DISTINCT code) FROM mootdx_daily_raw").fetchone()[0]
        n_rows = conn.execute("SELECT COUNT(*) FROM mootdx_daily_raw").fetchone()[0]
        dmin = conn.execute("SELECT MIN(date) FROM mootdx_daily_raw").fetchone()[0]
        dmax = conn.execute("SELECT MAX(date) FROM mootdx_daily_raw").fetchone()[0]
        conn.close()
        prog, _fx = load_progress_reconciled()  # P2-3: stats 展示对齐库事实
        print(f"mootdx_daily_raw: {n_codes} codes, {n_rows} rows, "
              f"date range {dmin}..{dmax}")
        print(f"mootdx_progress.json: {len(prog)} codes tracked")
        return 0

    if cmd == "reconcile":
        # T2 人工通道(与 baostock_daily reconcile 子命令对等):从库重建 progress 文件
        prog, n_fixed = load_progress_reconciled()
        print(f"reconcile done: {n_fixed} entries fixed, {len(prog)} codes total")
        return 0

    if cmd == "one":
        if len(argv) < 3:
            print("usage: one CODE"); return 1
        code = argv[2]
        client = tdx_client()
        rows, msg, client = fetch_one(code, client=client)
        print(f"{code}: {msg}")
        if rows:
            n = upsert_rows(rows)
            # P2-3: 缩水态下单笔合法更新经 reconciled 读侧+护栏 save 才不被误拒
            prog, _fx = load_progress_reconciled()
            prog[code] = max(r[1] for r in rows)
            save_progress(prog)
            print(f"  upserted {n} rows, last={prog[code]}")
            print(f"  sample first: {rows[0]}")
            print(f"  sample last:  {rows[-1]}")
        return 0

    if cmd == "upone":
        if len(argv) < 3:
            print("usage: upone CODE"); return 1
        code = argv[2]
        client = tdx_client()
        n, msg, client = update_one(code, client=client)
        # P2-3: 同 one 命令,读侧 reconciled 保住单笔更新落盘
        prog, _fx = load_progress_reconciled()
        save_progress(prog)
        print(f"{code}: {msg}")
        return 0

    if cmd == "full":
        limit = None
        fail_limit = 50  # 默认50只连续失败才切baostock，避免偶发抖动误触发
        for a in argv[2:]:
            if a.startswith("--limit="):
                limit = int(a.split("=", 1)[1])
            elif a.startswith("--fail-limit="):
                fail_limit = int(a.split("=", 1)[1])
        codes = load_codes()
        prog, _fixed = load_progress_reconciled()  # T2:reconciled,库为事实源
        today = dt.date.today().strftime("%Y%m%d")
        todo = [c for c in codes if prog.get(c, "") < today]
        if limit:
            todo = todo[:limit]
        print(f"full: {len(todo)}/{len(codes)} to fetch, "
              f"{len(codes)-len(todo)} already up-to-date "
              f"(fail_limit={fail_limit})", flush=True)
        res = run_batch(todo, incremental=False, verbose=True,
                        consecutive_fail_limit=fail_limit)
        fb = f" fallback=+{res.get('fallback_rows',0)}rows/{res.get('fallback_ok',0)}codes" if res.get('fallback_used') else ""
        print(f"\n=== full done: ok={res['ok']} fail={res['fail']} "
              f"rows={res['total_rows']} elapsed={res.get('elapsed',0):.0f}s{fb} ===")
        return 0

    if cmd == "update":
        limit = None
        fail_limit = 50
        for a in argv[2:]:
            if a.startswith("--limit="):
                limit = int(a.split("=", 1)[1])
            elif a.startswith("--fail-limit="):
                fail_limit = int(a.split("=", 1)[1])
        codes = load_codes()
        if limit:
            codes = codes[:limit]
        load_progress_reconciled()  # T2:update 前对账固化(run_batch 内还会再取一次,
                                    # 此处提前把磁盘文件修复,供 stats/人工核查所见即所得)
        print(f"update: {len(codes)} codes incremental "
              f"(fail_limit={fail_limit})", flush=True)
        res = run_batch(codes, incremental=True, verbose=True,
                        consecutive_fail_limit=fail_limit)
        fb = f" fallback=+{res.get('fallback_rows',0)}rows/{res.get('fallback_ok',0)}codes" if res.get('fallback_used') else ""
        print(f"\n=== update done: ok={res['ok']} fail={res['fail']} "
              f"rows={res['total_rows']} elapsed={res.get('elapsed',0):.0f}s{fb} ===")
        return 0

    print(f"unknown command: {cmd}\n{__doc__}")
    return 1


if __name__ == "__main__":
    sys.exit(_cli(sys.argv))
