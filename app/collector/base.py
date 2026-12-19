"""采集基础设施：限频、重试、日志、绕过系统代理。"""
import os
import random
import threading
import time
from datetime import datetime

import requests

from ..db import get_conn

# 绕过 macOS 系统代理（Clash 把东财流量走境外会被东财封 IP）。
# 国内数据源直连即可；requests 默认会 pick up 系统代理，这里全局关闭。
os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("no_proxy", "*")

# 申万一级指数源 swsresearch.com 本地 DNS 解析失败（SERVFAIL，2026-07 实测），
# 但公共 DNS（8.8.8.8）能解析。index_hist_sw / index_realtime_sw 走该域，
# 这里 monkey-patch socket.getaddrinfo 把 swsresearch.com 解析到公共 DNS 返回的 IP。
import socket as _socket

# ── TCP 无超时阻塞根修（2026-08-24，update_all 卡死 4h 同款病根治）─────────────
# 病根实证：2026-08-24 17:50 update_all core collect 冻结 4h，sample 堆栈=工作线程阻塞在
#   sock_connect->internal_connect（无超时 connect），lsof 5 个 CLOSE_WAIT；主线程 join 等锁
#   同卡。自有代码 requests 层 37 处全部已带 timeout（多行感知扫描核实零缺口），真缺口=
#   akshare 库内部裸 urllib/socket 调用（第三方库无法逐处传 timeout 参数）。
# 根修：socket.setdefaulttimeout(30) —— 所有未显式 settimeout 的新建 socket（connect/recv/
#   SSL 握手）统一 30s 兜底超时；requests/urllib3 显式传了 timeout 的调用不受默认值影响
#   （urllib3 自己管理），mootdx/baostock 若显式 settimeout 也同样不受影响。
# 效果：库内部假死连接 30s 抛 socket.timeout -> 被 safe_call 既有 except 捕获走 fail/异源
#   兜底（不新增重试、不动业务逻辑）；正常接口秒级返回行为完全不变。
# 分层防御全景：① requests 显式 timeout（已有 37 处）② 本默认值兜底（库内部/未知代码）
#   ③ fetchers._safe_call_guarded 线程级看门狗（主链路 akshare 调用终极兜底，防一切假死）。
if _socket.getdefaulttimeout() is None:
    _socket.setdefaulttimeout(30)

# 2026-09-25 baostock socket 双守卫(P0, 告警 turnover_backfill exit=124 根治):
# ①所有新建 baostock socket 显式 settimeout(不依赖 setdefaulttimeout 可能被改)
# ②send_msg 的 recv 返回 b""(对端关闭连接)不再空转死循环 -> 返 None -> query 返
#   10002007 -> baostock_daily._reconnect_with_retry 自愈。
# 所有 collector 均经本模块 import, 一处接入全局生效(base 是公共祖先, 先于任何
# baostock login 执行)。详见 app/collector/baostock_socket_timeout.py。
try:
    from .baostock_socket_timeout import apply_socket_timeout  # noqa: E402
    apply_socket_timeout()
except ImportError:
    pass

_orig_getaddrinfo = _socket.getaddrinfo


def _resolve_sws_ip():
    """解析 swsresearch.com IP：本地 DNS 失败则试 dig @8.8.8.8，最后 fallback 固定 IP。"""
    try:  # 1. 本地 DNS（若用户修了 DNS 直接通）
        res = _orig_getaddrinfo("www.swsresearch.com", 443)
        if res:
            return res[0][4][0]
    except Exception:  # noqa: BLE001
        pass
    try:  # 2. dig @8.8.8.8（绕过本地 DNS）
        import subprocess
        r = subprocess.run(["dig", "+short", "www.swsresearch.com", "@8.8.8.8"],
                           capture_output=True, text=True, timeout=5)
        ip = r.stdout.strip().split("\n")[0].strip()
        if ip and not ip.startswith(";"):
            return ip
    except Exception:  # noqa: BLE001
        pass
    return "202.122.119.203"  # 3. fallback 固定 IP（2026-07-06 实测）


_SWS_IP = _resolve_sws_ip()


def _patched_getaddrinfo(host, port, *a, **kw):
    if host and "swsresearch.com" in host and _SWS_IP:
        return _orig_getaddrinfo(_SWS_IP, port, *a, **kw)
    return _orig_getaddrinfo(host, port, *a, **kw)


_socket.getaddrinfo = _patched_getaddrinfo

_orig_session_init = requests.Session.__init__


def _session_init(self, *a, **kw):
    _orig_session_init(self, *a, **kw)
    self.trust_env = False  # 忽略环境代理


requests.Session.__init__ = _session_init

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

_LAST_CALL = [0.0]
THROTTLE_SEC = 0.6
_THROTTLE_LOCK = threading.Lock()


def throttle() -> None:
    """全局限流(线程安全,2026-07-24 B4 并发改造加 Lock)。
    并发采集时多线程调 throttle 用 Lock 串行化保线程安全。
    akshare sina 等限流不严的源可传 skip_throttle=True 给 safe_call 跳过。"""
    with _THROTTLE_LOCK:
        now = time.time()
        gap = now - _LAST_CALL[0]
        if gap < THROTTLE_SEC:
            time.sleep(THROTTLE_SEC - gap)
        _LAST_CALL[0] = time.time()


def direct_session() -> requests.Session:
    """直连 session（trust_env=False + 浏览器 UA），用于直爬东财。"""
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
    return s


# ── 东财防封：全局节流 + 会话复用 + 重试（抄自 a-stock-data SKILL.md）─────────
# 东财风控阈值：>5次/秒、并发≥10、1分钟≥200次 → 封 IP。em_get 串行 1s+抖动+重试。
EM_SESSION = requests.Session()
EM_SESSION.headers.update({"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
try:
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
    _em_adapter = HTTPAdapter(max_retries=Retry(
        total=3, connect=3, backoff_factor=0.6,
        status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"]))
    EM_SESSION.mount("https://", _em_adapter)
    EM_SESSION.mount("http://", _em_adapter)
except Exception:  # noqa: BLE001
    pass
EM_MIN_INTERVAL = 1.0
_em_last_call = [0.0]


def em_get(url, params=None, headers=None, timeout=15, **kwargs):
    """东财统一请求：1s 串行限流 + 复用 session + 指数退避重试。所有 eastmoney.com 请求走这里。"""
    wait = EM_MIN_INTERVAL - (time.time() - _em_last_call[0])
    if wait > 0:
        time.sleep(wait + random.uniform(0.1, 0.5))
    try:
        return EM_SESSION.get(url, params=params, headers=headers, timeout=timeout, **kwargs)
    finally:
        _em_last_call[0] = time.time()


def log_collect(run_date: str, metric_id: str, status: str, message: str = "") -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO collect_log (run_date, metric_id, status, message, run_at) "
        "VALUES (?,?,?,?,?)",
        (run_date, metric_id, status, (message or "")[:500], datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()


def log_collect_ok_recover(conn, run_date: str, metric_id: str, message: str = "") -> bool:
    """成功兜底后补写 ok 覆盖记录(#402,2026-12-19)。

    背景:queries.collect_health 取「当天每 metric 最新一条」,此前链路成功时从不写
    ok ⇒ 早先 error(如 R2 上传 60s 超时,后续 deploy 段 16 秒兜底传成功)无恢复路径,
    红点常挂到次日甚至永不消(tester /tmp/statuslight-check-20261219.md)。

    语义:仅当当日该 metric 已有非 ok 记录时,才写一条 ok(message 带"兜底覆盖"字样),
    让最新一条翻转为 ok(红点消警);当日无错误时不写(避免每轮都落一行 ok 膨胀日志,
    与 retry_failed_metrics「成功写 ok 覆盖 error」同口径)。

    conn 由调用方传入(读写同库);任何异常静默返回 False,绝不阻断采集主流程。
    """
    try:
        has = conn.execute(
            "SELECT 1 FROM collect_log WHERE run_date=? AND metric_id=? AND status<>? LIMIT 1",
            (run_date, metric_id, "ok")
        ).fetchone()
        if not has:
            return False
        log_collect(run_date, metric_id, "ok", message)
        return True
    except Exception:  # noqa: BLE001
        return False


def safe_call(fn, retries: int = 2, skip_throttle: bool = False, **kwargs):
    """调用函数，失败重试。返回结果或异常对象（由调用方判断）。

    连接类错误（ConnectionError/RemoteDisconnected/Timeout）用更长退避(2-5s)，
    避免在远端过载时雪上加霜；其他错误用标准退避(0.8s)。

    skip_throttle=True 跳过全局限流(2026-07-24 B4 并发改造),
    用于 akshare sina 等限流不严的源并发采集;mootdx 等单源限流保留默认 False。
    """
    import random
    last_err = None
    for i in range(retries + 1):
        try:
            if not skip_throttle:
                throttle()
            return fn(**kwargs) if kwargs else fn()
        except Exception as e:  # noqa: BLE001
            last_err = e
            ename = type(e).__name__
            msg = str(e)
            if any(kw in ename or kw in msg for kw in (
                "Connection", "RemoteDisconnected", "Timeout", "ProtocolError",
            )):
                time.sleep(random.uniform(2, 5) * (i + 1))
            else:
                time.sleep(0.8 * (i + 1))
    return last_err
