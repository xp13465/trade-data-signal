# -*- coding: utf-8 -*-
"""exec_compliance.py — 自动/模拟交易合规护栏(批 4b G14,代码侧准备)。

【它是什么】执行器/账本在真正「发给券商」前后必须经过的一层内控:
  ① **限速**:令牌桶(默认 1 笔/秒;硬上限 15 笔/秒,`>=15` 需显式 allow_hf),
     1 秒窗口跨进程共享(状态文件 + flock),同进程/跨进程都不会爆速。
  ② **最小命令间隔**:下单间隔 ≥50ms、撤单驻留 ≥50µs(远高于监管 50µs 线)。
  ③ **日撤单率监控**:撤单/委托 ≤15%,但 **设最小分母**(默认 10 单/日)防自锁——
     低频 1 单 1 撤=100% 是正常操作,不能因此停单。超限 → 置 stop 标志(只拦买,sell/cancel 放行),
     人工 `--reset-stop` 恢复。
  ④ **审计**:两阶段 append-only(intent 先写、result 后写),文件 0600;绝不写 token/密码。
  ⑤ **报备占位**:real 必须填报备号/策略ID/账号,缺任一拒绝启动(fail-closed)。

【官方口径诚实标注】15 笔/秒、15% 撤单率、50ms 间隔是**本项目自设的更严内控**,
  不是交易所官方阈值(官方程序化交易高频线通常口径为 300 笔/秒 或 20000 笔/日;
  项目自设更严是为了留安全余量,不代表法规数字)。

【红线】本模块不触网、不下单;只做本地计数/审计/拦截。真实下单仍由 broker 客户端负责,
  本模块只包在它外面做「先过闸再放行」。

用法(库):
    from exec_compliance import CompliancePolicy, ComplianceBroker, AuditLog, require_filing
    policy = CompliancePolicy(state_path="data/exec_compliance_state.json", business_date="20261203")
    broker = ComplianceBroker(client, policy=policy, audit=AuditLog(path), enforce=True)
    broker.buy(...)  # 先过限速/stop 检查, 再调 client.buy, 前后各写一条审计

CLI:
    python3 scripts/exec_compliance.py --status            # 默认今天(Asia/Shanghai)
    python3 scripts/exec_compliance.py --reset-stop        # 人工恢复买入
    python3 scripts/exec_compliance.py --status --rate-per-sec 15 --allow-hf
                                                           # 高频参数自检(>=15/秒必须显式 allow_hf)

状态文件损坏时 **fail-closed**:拒绝运行并报 state_corrupt,绝不静默重置(否则会丢掉
stop 标志/当日计数 = 悄悄关掉合规拦截)。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# ---- 内控默认值(见模块头「官方口径诚实标注」) ----
DEFAULT_RATE_PER_SEC = 1.0          # 默认 1 笔/秒
HARD_RATE_LIMIT = 15.0              # 硬上限 15 笔/秒(>=15 需 allow_hf)
MIN_ORDER_INTERVAL_SEC = 0.050      # 下单最小间隔 50ms
MIN_CANCEL_RESIDENCY_SEC = 0.00005  # 撤单驻留 50µs
CANCEL_RATE_LIMIT = 0.15            # 日撤单率上限 15%
MIN_CANCEL_DENOM = 10               # 撤单率最小分母(防 1 单 1 撤自锁)
WINDOW_SEC = 1.0                    # 令牌桶窗口
MAX_DETAIL = 500

DEFAULT_STATE_PATH = "data/exec_compliance_state.json"
DEFAULT_AUDIT_DIR = "data/logs"
DEFAULT_STOP_ALERT_DATE_FMT = "%Y%m%d"

# 报备信息键(real 必填;token 不在其中, 审计也不写 token)
FILING_ENV_KEYS = ("EXECUTOR_FILING_NO", "EXECUTOR_STRATEGY_ID")
PLACEHOLDER_VALUES = {"", "todo", "tbd", "待填", "none", "null", "-"}


class ComplianceError(RuntimeError):
    """合规拦截/配置缺失(调用方应按 fail-closed 处理)。"""

    def __init__(self, code: str, message: str = "", *, raw: Mapping[str, Any] | None = None):
        self.code = str(code)
        self.raw = dict(raw or {})
        self.message = message or code
        super().__init__(f"[{self.code}] {self.message}")


# ---------------------------------------------------------------------------
# 报备占位
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FilingInfo:
    filing_no: str
    strategy_id: str
    account: str | None = None


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _is_placeholder(value: str) -> bool:
    return str(value or "").strip().lower() in PLACEHOLDER_VALUES


def _config_filing(env: Mapping[str, str]) -> tuple[str, str]:
    """配置文件的 filing_no/strategy_id(批 7b);缺文件/配置非法 → 返回空。

    配置非法(内联密钥/权限过宽/坏 JSON)不在这里二次包装成 filing 缺项:该错误由
    ``load_executor_settings``(启动 fail-closed)与 readiness 的 client_health 检查项
    如实报出;本函数只负责「环境变量没填时,用配置文件里的报备信息补齐」。
    """
    from broker.base import BrokerError  # noqa: PLC0415
    from broker.real_config import load_real_config  # noqa: PLC0415

    try:
        config = load_real_config(env)
    except BrokerError:  # 配置错误另有专门检查项,不改变本函数的补齐职责
        return "", ""
    if config is None:
        return "", ""
    return _clean(config.filing_no), _clean(config.strategy_id)


def load_filing(env: Mapping[str, str] | None = None) -> FilingInfo:
    """读报备信息(不含 token):环境变量优先,未填/占位时回落到配置文件。

    批 7b:``data/exec_real_config.json`` 里的 ``filing_no`` / ``strategy_id`` 现在真正
    参与 EXECUTOR=real 启动校验(与 readiness 同一口径),与 broker 配置同源。
    """
    source = os.environ if env is None else env
    filing_no = _clean(source.get("EXECUTOR_FILING_NO"))
    strategy_id = _clean(source.get("EXECUTOR_STRATEGY_ID"))
    if _is_placeholder(filing_no) or _is_placeholder(strategy_id):
        cfg_filing_no, cfg_strategy_id = _config_filing(source)
        if _is_placeholder(filing_no):
            filing_no = cfg_filing_no
        if _is_placeholder(strategy_id):
            strategy_id = cfg_strategy_id
    return FilingInfo(
        filing_no=filing_no,
        strategy_id=strategy_id,
        account=_clean(source.get("EXECUTOR_BROKER_ACCOUNT")) or None,
    )


def missing_filing_fields(env: Mapping[str, str] | None = None) -> list[str]:
    info = load_filing(env)
    missing = []
    for key, value in (("EXECUTOR_FILING_NO", info.filing_no),
                       ("EXECUTOR_STRATEGY_ID", info.strategy_id)):
        if _is_placeholder(value):
            missing.append(key)
    return missing


def require_filing(env: Mapping[str, str] | None = None, executor: str = "real") -> FilingInfo:
    """real 必须填报备号/策略ID;缺失抛 ComplianceError(filing_missing)。"""
    if str(executor).lower() != "real":
        return load_filing(env)
    missing = missing_filing_fields(env)
    if missing:
        raise ComplianceError("filing_missing",
                              "real 模式缺少报备信息: " + ", ".join(missing)
                              + "(在 EXECUTOR_FILING_NO / EXECUTOR_STRATEGY_ID 填写;不写 token)",
                              raw={"missing": missing})
    return load_filing(env)


# ---------------------------------------------------------------------------
# 审计(两阶段 append-only, 0600)
# ---------------------------------------------------------------------------
class AuditLog:
    """两阶段审计:``intent``(调用前) + ``result``(调用后),append-only,文件 0600。

    字段走白名单显式挑选;**绝不写 token/密码**。审计路径建议 ``data/logs/``(私有面,
    只随月度归档进私有桶, 不进公开 R2)。
    """

    def __init__(self, path: str | Path, *, business_date: str, executor: str,
                 clock: Callable[[], float] | None = None):
        self.path = Path(path)
        self.business_date = business_date
        self.executor = executor
        self._clock = clock or time.time
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, record: dict) -> None:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        fd = os.open(str(self.path), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def intent(self, action: str, **fields: Any) -> None:
        self._write({"ts": self._clock(), "phase": "intent", "action": action,
                     "business_date": self.business_date, "executor": self.executor,
                     "pid": os.getpid(), **fields})

    def result(self, action: str, **fields: Any) -> None:
        self._write({"ts": self._clock(), "phase": "result", "action": action,
                     "business_date": self.business_date, "executor": self.executor,
                     "pid": os.getpid(), **fields})

    def lines(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for raw in self.path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                out.append(json.loads(raw))
        return out


# ---------------------------------------------------------------------------
# 限速 + 撤单率(状态文件 + flock, 跨进程共享 1s 窗口)
# ---------------------------------------------------------------------------
def _fresh_state() -> dict:
    return {"window_start": 0.0, "count": 0, "last_order": 0.0, "last_cancel": 0.0,
            "counters": {}, "stop": {"stopped": False, "date": None, "reason": None,
                                     "rate": None}}


@dataclass
class CompliancePolicy:
    """令牌桶 + 最小间隔 + 撤单率监控。所有状态落 ``state_path``(flock 串行, 跨进程共享)。

    clock/sleep 可注入(测试用假时钟);生产用 time.time/time.sleep。
    """

    state_path: str | Path = DEFAULT_STATE_PATH
    business_date: str = ""
    rate_per_sec: float = DEFAULT_RATE_PER_SEC
    allow_hf: bool = False
    min_order_interval: float = MIN_ORDER_INTERVAL_SEC
    min_cancel_residency: float = MIN_CANCEL_RESIDENCY_SEC
    cancel_rate_limit: float = CANCEL_RATE_LIMIT
    min_cancel_denom: int = MIN_CANCEL_DENOM
    clock: Callable[[], float] = field(default=time.time)
    sleep: Callable[[float], None] = field(default=time.sleep)
    _pending_trip: dict | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.state_path = Path(self.state_path)
        try:
            rate = float(self.rate_per_sec)
        except (TypeError, ValueError) as exc:
            raise ComplianceError("rate_invalid", f"rate_per_sec 非法: {self.rate_per_sec!r}") from exc
        if rate <= 0:
            raise ComplianceError("rate_invalid", f"rate_per_sec 必须 > 0, 收到 {rate}")
        if rate > HARD_RATE_LIMIT:
            raise ComplianceError(
                "rate_over_hard_cap",
                f"rate_per_sec={rate} 超过硬上限 {HARD_RATE_LIMIT}/秒,拒绝", raw={"rate": rate})
        if rate >= HARD_RATE_LIMIT and not self.allow_hf:
            raise ComplianceError(
                "rate_needs_allow_hf",
                f"rate_per_sec={rate} 达到高频线(>= {HARD_RATE_LIMIT}/秒),需显式 --allow-hf 才允许",
                raw={"rate": rate, "hard_limit": HARD_RATE_LIMIT})

    # ---- 状态读写 ----
    @contextmanager
    def _locked(self) -> Iterator[dict]:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = Path(str(self.state_path) + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            state = _fresh_state()
            if self.state_path.exists():
                try:
                    loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    # fail-closed:状态文件损坏时**绝不静默重置**——重置会丢掉 stop 标志与
                    # 当日撤单计数,等于把合规拦截悄悄关掉。必须人工核验/修复或移走文件。
                    raise ComplianceError(
                        "state_corrupt",
                        f"合规状态文件损坏({self.state_path}): {exc};"
                        "拒绝继续(fail-closed),请人工核验/修复或移走该文件后再重试",
                        raw={"state_path": str(self.state_path)}) from exc
                if not isinstance(loaded, dict):
                    raise ComplianceError(
                        "state_corrupt",
                        f"合规状态文件结构错误(应为 JSON 对象): {self.state_path};"
                        "拒绝继续(fail-closed)",
                        raw={"state_path": str(self.state_path)})
                state.update(loaded)
            yield state
            self.state_path.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True),
                                       encoding="utf-8")
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    # ---- 查询 ----
    def status(self) -> dict:
        with self._locked() as state:
            return {"business_date": self.business_date,
                    "counters": state["counters"].get(self.business_date, {}),
                    "stop": dict(state["stop"]),
                    "rate_per_sec": self.rate_per_sec}

    def is_stopped(self) -> bool:
        with self._locked() as state:
            return bool(state["stop"].get("stopped"))

    def reset_stop(self) -> dict:
        """人工恢复:清 stop 标志(审计由调用方负责)。"""
        with self._locked() as state:
            prev = dict(state["stop"])
            state["stop"] = {"stopped": False, "date": None, "reason": None, "rate": None}
            return prev

    def take_trip(self) -> dict | None:
        """取走「本进程刚触发的 stop 事件」(供上层发一次告警);无则 None。"""
        trip = self._pending_trip
        self._pending_trip = None
        return trip

    # ---- 核心:领取一次命令许可(阻塞到允许为止) ----
    def acquire(self, command: str) -> None:
        """command ∈ {buy, sell, cancel}。超限会阻塞等待(不丢单);stop 仅拦 buy。"""
        kind = "cancel" if command == "cancel" else "order"
        min_gap = self.min_cancel_residency if kind == "cancel" else self.min_order_interval
        while True:
            wait = 0.0
            with self._locked() as state:
                # 1) stop 只拦买
                if command == "buy" and state["stop"].get("stopped"):
                    raise ComplianceError(
                        "compliance_stop",
                        f"合规 stop 生效中(撤单率 {state['stop'].get('rate')}),拒绝买入;"
                        f"核查后 --reset-stop 恢复", raw={"stop": dict(state["stop"])})
                now = self.clock()
                # 2) 1s 窗口重置
                if now - float(state["window_start"]) >= WINDOW_SEC:
                    state["window_start"] = now
                    state["count"] = 0
                # 3) 最小间隔
                last = float(state.get("last_" + kind) or 0.0)
                if last and now - last < min_gap:
                    wait = max(wait, min_gap - (now - last))
                # 4) 令牌桶
                if int(state["count"]) >= int(self.rate_per_sec):
                    wait = max(wait, WINDOW_SEC - (now - float(state["window_start"])))
                if wait > 0:
                    # 等锁释放后再睡, 避免持锁阻塞其它进程
                    pass
                else:
                    state["count"] = int(state["count"]) + 1
                    state["last_" + kind] = now
                    counters = state["counters"].setdefault(self.business_date,
                                                            {"orders": 0, "cancels": 0})
                    if kind == "cancel":
                        counters["cancels"] += 1
                    else:
                        counters["orders"] += 1
                    self._maybe_trip(state, counters)
                    return
            # 持锁外睡眠, 再重试
            self.sleep(min(wait, 0.25))

    def _maybe_trip(self, state: dict, counters: dict) -> None:
        """撤单率超限 → 置 stop(设最小分母防自锁),并记一次待告警事件。"""
        orders = int(counters.get("orders", 0))
        cancels = int(counters.get("cancels", 0))
        if orders < int(self.min_cancel_denom):
            return  # 分母不足: 不做撤单率判定(防低频自锁)
        rate = cancels / orders if orders else 0.0
        if state["stop"].get("stopped"):
            return
        if rate > float(self.cancel_rate_limit):
            state["stop"] = {"stopped": True, "date": self.business_date,
                             "reason": "cancel_rate_exceeded", "rate": round(rate, 4)}
            self._pending_trip = {"business_date": self.business_date, "rate": round(rate, 4),
                                  "orders": orders, "cancels": cancels,
                                  "limit": self.cancel_rate_limit}


# ---------------------------------------------------------------------------
# 包装层:把合规闸门套在任意 BrokerClient 外面
# ---------------------------------------------------------------------------
class ComplianceBroker:
    """在 BrokerClient 外面加「限速 + stop + 审计」;查询类只透传。

    enforce=False 时完全透传(模拟客户端/测试用,不节流不审计)。
    未知属性通过 __getattr__ 透传给被包装客户端(scenario/price_overrides 等)。
    """

    def __init__(self, broker, *, policy: CompliancePolicy | None = None,
                 audit: AuditLog | None = None, enforce: bool = True,
                 alert_sink: Callable[[dict], None] | None = None):
        self._broker = broker
        self._policy = policy
        self._audit = audit
        self._enforce = bool(enforce) and policy is not None
        self._alert_sink = alert_sink

    def __getattr__(self, name: str) -> Any:  # 透传 scenario/price_overrides/state_path 等
        return getattr(self._broker, name)

    # ---- 查询透传 ----
    def prepare(self):
        return self._broker.prepare()

    def switch_account(self, account: str | None = None):
        return self._broker.switch_account(account)

    def health(self):
        return self._broker.health()

    def balance(self):
        return self._broker.balance()

    def positions(self):
        return self._broker.positions()

    def today_entrusts(self):
        return self._broker.today_entrusts()

    def today_trades(self):
        return self._broker.today_trades()

    # ---- 写操作:先过闸 + 审计 intent, 再调券商, 再审计 result ----
    def _guard(self, command: str, action: str, meta: dict) -> None:
        if self._enforce:
            try:
                self._policy.acquire(command)
            finally:
                self._flush_trip()
        if self._audit:
            self._audit.intent(action, **meta)

    def _flush_trip(self) -> None:
        if not self._policy or not self._alert_sink:
            return
        trip = self._policy.take_trip()
        if trip:
            self._alert_sink(trip)

    def _after(self, action: str, result=None, error: Exception | None = None) -> None:
        if not self._audit:
            return
        # result 审计写失败发生在「下单已成功/已明确失败」之后:写入失败不能把已经发生的
        # 委托结果变成异常上抛(调用方可能据此重试 → 重复下单)。记录告警并降级,不静默。
        try:
            if error is not None:
                self._audit.result(action, status="error",
                                   error=str(getattr(error, "code", "")),
                                   detail=_truncate(str(error)))
                return
            self._audit.result(
                action, status=getattr(result, "status", None),
                broker_order_id=getattr(result, "broker_order_id", None),
                entrust_no=getattr(result, "entrust_no", None),
                filled_amount=getattr(result, "filled_amount", None),
                client_status=getattr(result, "client_status", None),
                reject_reason=_truncate(getattr(result, "reject_reason", None)))
        except OSError as exc:
            import sys  # noqa: PLC0415
            print(f"WARN: 审计 result 写入失败(委托结果已确定, 降级继续, 不重试): {exc}",
                  file=sys.stderr, flush=True)

    def buy(self, security, price, amount, *, client_order_id=None):
        meta = {"security": security, "side": "buy", "price": price, "amount": amount,
                "client_order_id": client_order_id}
        self._guard("buy", "buy", meta)
        try:
            res = self._broker.buy(security, price, amount, client_order_id=client_order_id)
        except Exception as exc:  # noqa: BLE001
            self._after("buy", error=exc)
            raise
        self._after("buy", res)
        return res

    def sell(self, security, price, amount, *, client_order_id=None):
        meta = {"security": security, "side": "sell", "price": price, "amount": amount,
                "client_order_id": client_order_id}
        self._guard("sell", "sell", meta)
        try:
            res = self._broker.sell(security, price, amount, client_order_id=client_order_id)
        except Exception as exc:  # noqa: BLE001
            self._after("sell", error=exc)
            raise
        self._after("sell", res)
        return res

    def market_buy(self, security, amount, *, client_order_id=None):
        meta = {"security": security, "side": "buy", "price": None, "amount": amount,
                "client_order_id": client_order_id, "order_type": "market"}
        self._guard("buy", "market_buy", meta)
        try:
            res = self._broker.market_buy(security, amount, client_order_id=client_order_id)
        except Exception as exc:  # noqa: BLE001
            self._after("market_buy", error=exc)
            raise
        self._after("market_buy", res)
        return res

    def market_sell(self, security, amount, *, client_order_id=None):
        meta = {"security": security, "side": "sell", "price": None, "amount": amount,
                "client_order_id": client_order_id, "order_type": "market"}
        self._guard("sell", "market_sell", meta)
        try:
            res = self._broker.market_sell(security, amount, client_order_id=client_order_id)
        except Exception as exc:  # noqa: BLE001
            self._after("market_sell", error=exc)
            raise
        self._after("market_sell", res)
        return res

    def cancel_entrust(self, entrust_no: str):
        meta = {"entrust_no": entrust_no}
        self._guard("cancel", "cancel_entrust", meta)
        try:
            res = self._broker.cancel_entrust(entrust_no)
        except Exception as exc:  # noqa: BLE001
            self._after("cancel_entrust", error=exc)
            raise
        self._after("cancel_entrust", res)
        return res

    def cancel_all(self) -> int:
        self._guard("cancel", "cancel_all", {})
        try:
            n = self._broker.cancel_all()
        except Exception as exc:  # noqa: BLE001
            self._after("cancel_all", error=exc)
            raise
        if self._audit:
            try:
                self._audit.result("cancel_all", status="ok", canceled=int(n))
            except OSError as exc:
                import sys  # noqa: PLC0415
                print(f"WARN: 审计 result 写入失败(撤单已执行, 降级继续): {exc}",
                      file=sys.stderr, flush=True)
        return n


def _truncate(text: Any, limit: int = MAX_DETAIL) -> str | None:
    if text is None:
        return None
    s = str(text)
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 辅助:按业务日构造审计 + 策略(供执行器/账本接线)
# ---------------------------------------------------------------------------
def build_audit(log_dir: str | Path, business_date: str, executor: str) -> AuditLog:
    path = Path(log_dir) / f"exec_audit_{business_date}.jsonl"
    return AuditLog(path, business_date=business_date, executor=executor)


def build_policy(state_path: str | Path, business_date: str,
                 rate_per_sec: float = DEFAULT_RATE_PER_SEC,
                 allow_hf: bool = False) -> CompliancePolicy:
    return CompliancePolicy(state_path=state_path, business_date=business_date,
                            rate_per_sec=rate_per_sec, allow_hf=allow_hf)


# ---------------------------------------------------------------------------
# CLI:状态查看 / 人工 reset
# ---------------------------------------------------------------------------
def _today_str() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="执行合规:状态查看 / 人工 reset-stop")
    ap.add_argument("--state", default=DEFAULT_STATE_PATH, help="合规状态文件")
    ap.add_argument("--status", action="store_true", help="打印当前计数/stop 状态")
    ap.add_argument("--reset-stop", action="store_true", help="人工清除 stop 标志(恢复买入)")
    ap.add_argument("--date", default=None, help="业务日(默认今天 Asia/Shanghai)")
    ap.add_argument("--rate-per-sec", type=float, default=DEFAULT_RATE_PER_SEC,
                    help=f"限速(默认 {DEFAULT_RATE_PER_SEC}/秒;>= {HARD_RATE_LIMIT} 需 --allow-hf)")
    ap.add_argument("--allow-hf", action="store_true",
                    help=f"显式允许高频线(rate >= {HARD_RATE_LIMIT}/秒)")
    args = ap.parse_args(argv)
    if not args.status and not args.reset_stop:
        ap.print_help()
        return 2
    business_date = args.date if args.date is not None else _today_str()
    try:
        policy = CompliancePolicy(state_path=args.state, business_date=business_date,
                                  rate_per_sec=args.rate_per_sec,
                                  allow_hf=bool(args.allow_hf))
        if args.reset_stop:
            prev = policy.reset_stop()
            print(json.dumps({"reset": True, "prev": prev}, ensure_ascii=False))
            return 0
        print(json.dumps(policy.status(), ensure_ascii=False, indent=1))
        return 0
    except ComplianceError as exc:
        # 状态文件损坏 / 参数超上限等 → 干净报文 exit 2,不 traceback。
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())