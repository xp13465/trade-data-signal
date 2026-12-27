#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nextday_exec.py — 次日买入自动执行器骨架(批 3a G8/G9/G10,2026-12-03,先 mock 干跑)。

职责(PRD §6.6 判断条件链 A/B/C/C2/D 机械实现):
    --stage place    09:15  读 nextday_plan → 风控 → broker.buy(限价=昨收,整手) → submitted/filled
    --stage confirm  09:45  查 today_entrusts/today_trades → decision A/B → filled 或保持 submitted
    --stage tail     14:57  decision C/C2:未成交→撤单→market_buy 兜底 → tailback/failed;
                            风控拒单先撤原委托,撤单失败 → cancel_failed(待对账)
    --stage summary  15:05  汇总 done/failed + 熔断记账
    --stage sell     D+10   到期市价卖出骨架(本批仅 mock);到期未成交次日继续卖

安全开关(G9):
    data/auto_exec.json {enabled:false, executor:"sim", daily_amount_cap:10000,
                         max_orders_per_day:1, breaker_days:3}
    enabled=false → 所有 stage 只打印将执行动作,exit 0 且零 order、零写入。
    --toggle on|off 写开关并追加审计事件(append-only JSONL)。
    --cancel-all 调 broker.cancel_all_entrusts(手动一键全撤)。

风控(G10):
    scripts/exec_risk.py 8 条规则;**place/confirm/tail/sell 每步都过按动作适用的风控栈**;
    熔断状态 data/exec_breaker.json:连续 N 个交易日失败 → 停 M 个交易日,**到期不自动恢复,
    必须 `--reset-breaker` 人工确认**(PRD §5)。

计划权威(批 3a 审查 F4):
    plan.empty=true → 今日无操作(零 order),不回退当日行为行;
    计划缺失(文件不存在)才允许回退行为行;plan 条目 buy_date 必须等于 --date,否则 fail-closed。

成交回报去重(批 3a 审查 F1):
    confirm/tail 汇总 today_trades 前一律调用 ``broker.base.dedupe_fills`` 按 fill_id 去重;
    缺 fill_id = 契约错误,响亮退出(exit 1),不静默重复计数。

9:15 挂单失败重试(PRD §6.6 L350;复审 N3):
    限价挂单失败(异常/拒单)最多 3 次尝试(间隔 --retry-interval-sec,默认 30s);
    同一笔委托的重试复用同一个 client_order_id(不换键),每次重试前先查 today_entrusts,
    同键委托已受理 → 视为 submitted 不重发(防「超时但已受理」重复下单);
    3 次仍失败 → 9:30 市价兜底(新委托,用新键 -mkt);兜底也失败 → skipped + reason。
    骨架在 place 阶段内立即执行(真实时间轴 9:30 由批 3b timer 控制)。

红线(本批):
    - 默认 MockBroker;--executor real 一律 fail-closed(批 3a 不接真实客户端/不发外网)。
    - --dry-run 零写入(先算后打印 decision 日志)。
    - 幂等键 = date+etf+seq:同一行为第二次执行 inserted=0,不重复下单。
    - 配置/熔断状态损坏或类型非法 → fail-closed(exit 2 或视为熔断生效),绝不照常下单。

复现:
    python3 scripts/nextday_exec.py --stage place --date 20260907 --mock --dry-run \
        --prices-json /tmp/prices.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Mapping

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from pick_repo import code_root, data_root  # noqa: E402  (scripts/ 路径先注入)

from broker.base import BrokerError, dedupe_fills  # noqa: E402  (F1:成交回报按 fill_id 去重)

import exec_alerts  # noqa: E402  (批 3b G11:执行告警 --severe + 24h dedup)
import sim_file_lock  # noqa: E402  (批 3b ⑤:执行器单写者文件锁)

from exec_risk import (  # noqa: E402
    DEFAULT_BREAKER_DAYS,
    DEFAULT_FAIL_THRESHOLD,
    ETF_OPEN_CAP,
    check_amount,
    check_cash,
    check_min_balance,
    check_no_open_position,
    check_order_count,
    check_price_limit,
    check_unfillable_open,
    breaker_active,
    record_day,
    reset_breaker,
)
from exec_steps import (  # noqa: E402
    StateTransitionError,
    advance_to,
    append_event,
    atomic_write_json,
    find_step,
    load_doc,
    save_doc,
)

ROOT = code_root()
REPO = data_root()

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "executor": "sim",
    "daily_amount_cap": 10000,
    "max_orders_per_day": 1,
    "breaker_days": DEFAULT_BREAKER_DAYS,
    "fail_threshold": DEFAULT_FAIL_THRESHOLD,
    "limit_pct": 0.10,
    "min_balance": 1000,
    # 单 ETF 未平仓累计买入金额上限(元):2 万 = 2 笔 × 1 万,持有 1 万可加仓、超过才拒。
    # 来源 docs/kelly/analysis/same-etf-consecutive-signal-20261228.md + 2026-12-27 用户拍板。
    "etf_open_cap": ETF_OPEN_CAP,
    # 卖出历史划断日(YYYYMMDD,持久配置):启用日写入后每次 sell 都生效。
    # 早于该日的卖出行永远不执行/不改写(见 stage_sell);缺失时写模式 sell fail-closed。
    "sell_cutoff": None,
}

# 昨日 submitted 补写窗口:只回写最近 N 个交易日的行为行(更旧卡单行不猜,见 backfill_prev_submitted)。
BACKFILL_TRADING_DAY_WINDOW = 2

DEFAULT_CONFIG_PATH = REPO / "data" / "auto_exec.json"
DEFAULT_BREAKER_PATH = REPO / "data" / "exec_breaker.json"
DEFAULT_AUDIT_PATH = REPO / "data" / "auto_exec_audit.jsonl"
DEFAULT_STEPS_PATH = REPO / "static-site" / "data" / "auto_trade_steps.json"
DEFAULT_PLAN_PATH = REPO / "static-site" / "data" / "nextday_plan.json"


class ConfigError(RuntimeError):
    """配置/参数不满足 fail-closed 条件(exit 2)。"""


def log(msg: str) -> None:
    print(msg, flush=True)


def _alert(args, kind: str, *, etf: str | None = None, detail: str = "",
           force: bool = False) -> dict:
    """执行告警(默认不真发;--notify-dry-run 打桩输出,EXEC_ALERTS_ENABLED=1 才真发)。

    ``force=True`` 仅用于业务结果告警 ``day_unfilled``:绕过 EXEC_ALERTS_ENABLED 开关走
    notify.py 主通道,作为「业务结果直达」的显式例外(云上 summary 现置 1;防未来开关变化/
    换环境未设时成为哑告警,#426)。真正静音须停 summary timer 或关 AUTO_EXEC。
    """
    res = exec_alerts.send_event(kind, date=args.date, etf=etf, detail=detail,
                                 dry_run=bool(getattr(args, "notify_dry_run", False)),
                                 bypass_switch=force)
    if not res.get("skipped"):
        log(f"[alert] {exec_alerts.summarize(res)}")
    return res


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def idem_key(date: str, etf: str, seq: int) -> str:
    """幂等键:date+etf+seq(同一行为重复执行不重复下单)。"""
    return f"{date}-{etf}-{seq}"


def sell_idem_key(date: str, etf: str, seq: int, row_date: str, sell_date: str) -> str:
    """卖出幂等键:在 date+etf+seq 基础上纳入卖出行身份(买行日期+到期日)。

    复审 N1a:同一跑批可能同时处理同 etf 的多条过期卖出行,若只按 date+etf+seq 作键,
    券商按同键幂等会一笔真实成交返回给多行(或真实券商不幂等时重复卖)。加入行身份后
    每行键唯一;同一条行重复执行(同日重跑)仍复用同一键,保持幂等。
    """
    return f"{date}-{etf}-{seq}-{row_date}-{sell_date}"


def shares_planned(amount: float, price: float) -> int:
    """100 份整数倍向下取整(PRD §6.6:金额÷昨收 向下取整到 100 份)。"""
    if not price or price <= 0 or not amount:
        return 0
    return int(float(amount) / float(price) / 100) * 100


# ---------------------------------------------------------------- 配置/状态
_NUMERIC_CONFIG_KEYS = ("daily_amount_cap", "max_orders_per_day", "breaker_days",
                        "fail_threshold", "limit_pct", "min_balance", "etf_open_cap")


def _normalize_cutoff(value: Any, *, source: str) -> str | None:
    """严格校验 YYYYMMDD(8 位数字 + 真实日期);非法 → ConfigError(exit 2)。

    复现:旧版直接做字符串比较,传 ``2026-12-03`` 时 ``sell_date < cutoff`` 恒不成立
    ⇒ 0 条 skip,历史卖出行静默进入执行(审查 R1)。
    """
    if value is None or value == "":
        return None
    text = str(value)
    if len(text) != 8 or not text.isdigit():
        raise ConfigError(f"{source} 必须是 YYYYMMDD(8 位数字),收到 {value!r}")
    try:
        datetime.datetime.strptime(text, "%Y%m%d")
    except ValueError as exc:
        raise ConfigError(f"{source} 不是合法日期: {value!r}") from exc
    return text


def load_config(path: Path) -> dict[str, Any]:
    """读总开关配置。fail-closed:
    - 文件损坏/不是 JSON 对象/数值字段类型非法 → ConfigError(exit 2);
    - ``enabled`` 必须是严格 bool,字符串 "false"/数字等一律视为 disabled + 告警日志
      (审查 F2:宽松 bool 会把 "false" 当真值照常下单)。
    """
    config = dict(DEFAULT_CONFIG)
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"auto_exec 配置损坏: {path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ConfigError(f"auto_exec 配置不是 JSON 对象: {path}")
        config.update(payload)
    enabled = config.get("enabled", False)
    if isinstance(enabled, bool):
        config["enabled"] = enabled
    else:
        print(f"[warn] auto_exec enabled 类型非法({type(enabled).__name__}={enabled!r}),"
              f"fail-closed 视为 disabled", file=sys.stderr, flush=True)
        config["enabled"] = False
    executor = config.get("executor", "sim")
    if not isinstance(executor, str):
        raise ConfigError(f"auto_exec executor 必须是字符串,收到 {type(executor).__name__}={executor!r}")
    for key in _NUMERIC_CONFIG_KEYS:
        value = config.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"auto_exec 配置 {key} 必须是数值,"
                              f"收到 {type(value).__name__}={value!r}")
    # R1:卖出划断日是持久配置;非法格式 fail-closed(防字符串比较静默 fail-open)。
    config["sell_cutoff"] = _normalize_cutoff(config.get("sell_cutoff"),
                                              source="auto_exec 配置 sell_cutoff")
    return config


def load_breaker(path: Path) -> dict[str, Any]:
    """读熔断状态。**损坏不得 fail-open**(审查 F2):解析失败/非对象 → ConfigError exit 2。"""
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"熔断状态文件损坏: {path}: {exc}(安全装置损坏,fail-closed 拒绝运行)") from exc
    if not isinstance(payload, dict):
        raise ConfigError(f"熔断状态文件不是 JSON 对象: {path}(fail-closed 拒绝运行)")
    return payload


def load_plan(path: Path) -> dict[str, Any] | None:
    """读次日计划。缺文件返回 None(只有这种情况允许回退行为行);
    文件损坏/顶层不是对象/empty 非 bool/plan 非数组 → ConfigError exit 2(审查 F4)。
    """
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"次日计划文件损坏: {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ConfigError(f"次日计划不是 JSON 对象: {path}")
    empty = payload.get("empty", False)
    if not isinstance(empty, bool):
        raise ConfigError(f"次日计划 empty 必须是布尔,收到 {type(empty).__name__}={empty!r}")
    entries = payload.get("plan")
    if entries is not None and not isinstance(entries, list):
        raise ConfigError(f"次日计划 plan 必须是数组,收到 {type(entries).__name__}")
    return payload


def load_trading_days(path: Path) -> list[str]:
    """读交易日历(熔断按交易日计用);缺失/读失败 → 空列表(回落自然日并告警,不中断)。"""
    if not path.exists():
        print(f"[warn] 交易日历缺失 {path},熔断时长回落自然日", file=sys.stderr, flush=True)
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        print(f"[warn] 交易日历读取失败 {path}: {exc},熔断时长回落自然日",
              file=sys.stderr, flush=True)
        return []
    return sorted({line.strip() for line in lines if line.strip()})


def dedupe_buy_fills(trades: list[Any]) -> list[Any]:
    """成交回报去重后只保留买入(F1):同 fill_id 重复回报只算一次;缺 fill_id 抛 BrokerError。"""
    unique = dedupe_fills(list(trades))
    return [f for f in unique if str(getattr(f, "side", "")).lower() == "buy"]


def append_audit(path: Path, event: Mapping[str, Any]) -> None:
    """append-only 审计日志(JSONL,绝不改写历史行)。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(dict(event), ensure_ascii=False) + "\n")


def load_prices(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"--prices-json 读取失败: {path}: {exc}") from exc
    return payload if isinstance(payload, dict) else {}


def prices_for(prices: Mapping[str, Any], broker: Any, etf: str) -> dict[str, Any]:
    """取某 ETF 的行情,分层(2026-12-23 假价根治):

    ① broker 生产真实行情(quote_map 按标的,动作时点实抓;close/tail_price=最新价);
    ② MockBroker 演示场景(仅显式传 --scenario 时存在;生产 scenario=None 不落假价);
    ③ --prices-json 覆盖层(测试注入,支持 {prices:{etf:{...}}} / 扁平单标的 / '*' 兜底)。
    都没有返回空 dict(风控按「无开盘价不判」诚实跳过,不编价)。
    """
    out: dict[str, Any] = {}
    quote_map = getattr(broker, "quote_map", None)
    entry = quote_map.get(str(etf)) if isinstance(quote_map, Mapping) else None
    if isinstance(entry, Mapping) and entry:
        out.update({k: entry.get(k) for k in ("prev_close", "open", "high", "low", "current")
                    if entry.get(k) is not None})
        current = entry.get("current") or entry.get("close")
        if current is not None:
            out.setdefault("close", current)
            out.setdefault("tail_price", current)
    scenario = getattr(broker, "scenario", None)
    if isinstance(scenario, Mapping):
        out.update({k: scenario.get(k) for k in ("prev_close", "open", "high", "low", "close", "tail_price")
                    if scenario.get(k) is not None})
    if prices:
        table = prices.get("prices") if isinstance(prices.get("prices"), dict) else prices
        entry = table.get(etf) or table.get(str(etf)) or table.get("*")
        if isinstance(entry, dict):
            out.update(entry)
        elif "prev_close" in table or "open" in table:
            out.update({k: table.get(k) for k in ("prev_close", "open", "high", "low", "close", "tail_price")
                        if table.get(k) is not None})
    return out


# ---------------------------------------------------------------- 真实行情拉取
def fetch_realtime_quotes(codes: list[str], expect_date: str) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """拉标的当日真实行情(腾讯主源/新浪备源,当日锚 fail-closed)。

    2026-12-23 假价根治:生产链风控/撮合禁用 MockBroker 场景样例价,改用动作时点实抓。
    与主链同源(signal_kelly_backtest._fetch_intraday_open_via_http 同款源与当日锚):
    - 腾讯 qt.gtimg.cn: [3]最新价 [4]昨收 [5]今开 [30]时间戳(YYYYMMDDHHMMSS,前 8 位==expect_date)
      [33]最高 [34]最低(2026-12-23 实测锚定字段布局);
    - 新浪 hq.sinajs.cn: [1]今开 [2]昨收 [3]最新价 [4]最高 [5]最低 [30]日期(YYYY-MM-DD)。
    任一源日期锚不成立 → 该源拒用(fail-closed,不拿无法证实当日的价);双源皆失败 →
    该标的不在返回 dict(调用方如实降级,不编价)。返回 ({code: {prev_close/open/high/low/current}}, {code: 错误})。
    """
    errors: dict[str, str] = {}
    quotes: dict[str, dict[str, Any]] = {}

    def _num(value: Any) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    def _date_ok(field: Any) -> bool:
        if not field:
            return False
        norm = str(field).strip().replace("-", "")
        return len(norm) >= 8 and norm[:8].isdigit() and norm[:8] == str(expect_date)

    try:
        import requests  # 已有依赖(signal_kelly_backtest 同用)
    except ImportError:  # pragma: no cover - 环境缺依赖如实报
        return {}, {str(c): "requests 不可用" for c in codes}

    for code in codes:
        code = str(code)
        prefix = "sh" if code.startswith("5") else "sz"
        symbol = f"{prefix}{code}"
        quote: dict[str, Any] | None = None
        # --- 腾讯(主) ---
        try:
            resp = requests.get(f"https://qt.gtimg.cn/q={symbol}", timeout=10)
            fields = resp.content.decode("gbk", errors="replace").split("~")
            if len(fields) > 34 and _date_ok(fields[30]):
                quote = {
                    "prev_close": _num(fields[4]),
                    "open": _num(fields[5]),
                    "high": _num(fields[33]),
                    "low": _num(fields[34]),
                    "current": _num(fields[3]),
                }
        except (requests.RequestException, ValueError, IndexError) as exc:
            errors[code] = f"tencent: {type(exc).__name__}"
        # --- 新浪(备;腾讯无当日锚/异常时降级) ---
        if not quote:
            try:
                resp = requests.get(f"https://hq.sinajs.cn/list={symbol}",
                                    headers={"Referer": "https://finance.sina.com.cn"}, timeout=10)
                fields = resp.content.decode("gbk", errors="replace").split(",")
                if len(fields) > 30 and _date_ok(fields[30]):
                    quote = {
                        "prev_close": _num(fields[2]),
                        "open": _num(fields[1]),
                        "high": _num(fields[4]),
                        "low": _num(fields[5]),
                        "current": _num(fields[3]),
                    }
            except (requests.RequestException, ValueError, IndexError) as exc:
                errors[code] = errors.get(code, "") + f" sina: {type(exc).__name__}"
        if quote and (quote.get("current") or quote.get("open") or quote.get("prev_close")):
            quotes[code] = {k: v for k, v in quote.items() if v is not None}
            errors.pop(code, None)
        elif code not in errors:
            errors[code] = "双源均无当日锚行情"
    return quotes, errors


def _quote_codes(doc: Mapping[str, Any], plan: Mapping[str, Any] | None, today: str) -> list[str]:
    """汇总本轮全部 stage 可能消费行情的标的:计划条目 + 当日买入行为行 + 已到期卖出行。"""
    codes: list[str] = []
    if plan is not None and plan.get("empty") is not True:
        for entry in plan.get("plan") or []:
            code = str((entry or {}).get("etf_code") or "")
            if code and code not in codes:
                codes.append(code)
    for st in doc.get("steps", []):
        if not isinstance(st, dict):
            continue
        etf = str(st.get("etf_code") or "")
        if not etf or etf in codes:
            continue
        if str(st.get("action") or "") == "sell":
            if str(st.get("sell_date") or st.get("date") or "") <= str(today):
                codes.append(etf)
        elif str(st.get("date") or "") == str(today) and str(st.get("action") or "") == "buy":
            codes.append(etf)
    return codes


def attach_real_quotes(broker: Any, quotes: Mapping[str, Mapping[str, Any]]) -> None:
    """把实抓行情注入 broker(quote_map;ComplianceBroker 透传)。"""
    quote_map = getattr(broker, "quote_map", None)
    if isinstance(quote_map, dict):
        quote_map.update({str(k): dict(v) for k, v in quotes.items()})


def build_broker(args: argparse.Namespace, config: Mapping[str, Any]) -> Any:
    """按配置构建客户端(批 4b 起统一用 ComplianceBroker 包一层)。

    - real:报备信息/配置缺失 or prepare 未就绪/账户未核验 → ConfigError(exit 2, fail-closed)。
      本批红线仍是不实际接真券商运行(无配置即拒绝),但代码路径已就绪并过合规闸门。
    - mock:包 enforce=False 的合规代理(完全透传)。
    """
    from exec_compliance import (  # noqa: PLC0415
        AuditLog, ComplianceBroker, ComplianceError, CompliancePolicy, require_filing,
    )
    executor = (args.executor or config.get("executor") or "sim").strip().lower()
    if args.mock:
        executor = "sim"  # --mock 强制模拟客户端(本批默认,也是一键回 mock 的保险)
    if executor == "real":
        from broker.base import load_executor_settings, BrokerError
        try:
            settings = load_executor_settings()
        except BrokerError as exc:
            raise ConfigError(f"EXECUTOR=real 未配置,fail-closed: {exc}") from exc
        try:
            require_filing(os.environ, "real")
        except ComplianceError as exc:
            raise ConfigError(f"real 报备信息缺失,fail-closed: {exc}") from exc
        from broker.easytrader_client import EasyTraderClient
        client = EasyTraderClient(base_url=settings.broker_url or "",
                                  token=settings.broker_token or "",
                                  account_id=settings.broker_account,
                                  timeout=settings.broker_timeout)
        try:
            diag = client.prepare()
        except BrokerError as exc:
            raise ConfigError(f"real 客户端 prepare 未就绪,fail-closed: {exc}") from exc
        if settings.broker_account and not getattr(client, "_account_verified", False):
            raise ConfigError("配置了账户但 prepare 未读回核验(account_unverified),拒绝执行")
        if isinstance(diag, dict) and diag.get("account_verified") is False \
                and settings.broker_account:
            raise ConfigError(f"prepare 报告 account_verified=False: {diag}")
        policy = CompliancePolicy(
            state_path=os.environ.get("EXEC_COMPLIANCE_STATE", "data/exec_compliance_state.json"),
            business_date=args.date)
        audit = AuditLog(REPO / "data" / "logs" / f"exec_audit_{args.date}.jsonl",
                         business_date=args.date, executor="real")
        sink = lambda trip: _alert(args, "compliance_stop",  # noqa: E731
                                   detail=f"撤单率 {trip.get('rate')} 超限, 停止买入, 需人工 reset")
        return ComplianceBroker(client, policy=policy, audit=audit, enforce=True,
                                alert_sink=sink)
    if executor not in ("sim", "mock"):
        raise ConfigError(f"--executor 只能是 sim|real,收到 {executor!r}")

    from broker.mock_client import MockBroker

    kwargs: dict[str, Any] = {"scenario": args.scenario, "date": args.date}
    # 演练/测试专用:自定义场景文件(行情按真实历史日回放);生产不传。
    if getattr(args, "scenario_file", None):
        kwargs["scenario_path"] = args.scenario_file
    if args.mock_state_path:
        kwargs["state_path"] = args.mock_state_path
    return ComplianceBroker(MockBroker(**kwargs), enforce=False)


# ---------------------------------------------------------------- 行为行筛选
def _buy_etfs(doc: Mapping[str, Any], date: str) -> list[str]:
    seen: list[str] = []
    for st in doc.get("steps", []):
        if not isinstance(st, dict):
            continue
        if str(st.get("date")) != str(date):
            continue
        if str(st.get("action") or "") != "buy":
            continue
        etf = str(st.get("etf_code") or "")
        if etf and etf not in seen:
            seen.append(etf)
    return seen


def _seq_step(doc: Mapping[str, Any], date: str, etf: str, seq: int) -> dict[str, Any] | None:
    return find_step(doc, date, seq, etf)


def _mark_step(
    doc: dict[str, Any],
    step: dict[str, Any] | None,
    target: str,
    *,
    note: str,
    price: float | None = None,
    shares: float | int | None = None,
    extra: Mapping[str, Any] | None = None,
    stage: str,
) -> bool:
    """流转并追加事件;非法流转打印告警返回 False(不静默吞)。"""
    if step is None:
        return False
    old = str(step.get("status") or "")
    try:
        path = advance_to(step, target, actor="nextday_exec", note=note, now=_now(),
                          price=price, shares=shares, extra_fields=extra)
    except StateTransitionError as exc:
        log(f"[warn] {stage} 状态流转失败: {exc}")
        return False
    append_event(doc, {
        "at": _now(), "stage": stage, "date": step.get("date"),
        "etf": step.get("etf_code"), "seq": step.get("seq"),
        "from": old, "to": target, "path": path, "note": note,
    })
    return True


def _format_checks(checks: list[Any]) -> str:
    return "; ".join(f"{c.rule}={'PASS' if c.ok else 'FAIL(' + c.reason + ')'}" for c in checks)


def _find_entrust_by_client_order_id(broker, client_order_id: str) -> Any | None:
    """在当日委托里按 client_order_id 找同一笔委托(复审 N3:重试前查已受理,防重复下单)。

    查询失败不静默:打日志后返回 None(重试仍复用同一幂等键,由券商幂等兜底)。
    """
    if broker is None:
        return None
    try:
        ents = broker.today_entrusts()
    except Exception as exc:
        log(f"[decision] 查询当日委托失败(跳过已受理检查): {exc}")
        return None
    for ent in ents:
        if str(getattr(ent, "client_order_id", None) or "") == str(client_order_id):
            return ent
    return None


def _cancel_live_entrust(broker, entrust_no: Any) -> tuple[bool, str]:
    """撤掉券商侧仍存活的委托(复审 N2:风控拒单前先撤,防本地标 failed 而挂单仍能成交)。

    返回 (是否撤单成功, 失败原因)。无委托号 = 券商侧无挂单,视为无需撤单。
    """
    if not entrust_no:
        return True, ""
    try:
        res = broker.cancel_entrust(str(entrust_no))
    except Exception as exc:
        return False, f"撤单异常: {exc}"
    if str(getattr(res, "status", "") or "") == "rejected":
        reason = (getattr(res, "reject_reason", None) or getattr(res, "message", None)
                  or "券商拒绝撤单")
        return False, f"撤单被拒: {reason}"
    return True, ""


# ---------------------------------------------------------------- stage: place
def _validate_plan_buy_date(entries: list[Any], today: str) -> None:
    """计划条目 buy_date 必须等于本次执行日,否则 fail-closed(审查 F4)。"""
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ConfigError(f"次日计划条目不是 JSON 对象: {entry!r}")
        buy_date = str(entry.get("buy_date") or "")
        if not buy_date:
            raise ConfigError(f"次日计划条目缺 buy_date(fail-closed 拒绝执行): etf={entry.get('etf_code')!r}")
        if buy_date != str(today):
            raise ConfigError(f"次日计划 buy_date={buy_date} != 执行日 {today}"
                              f"(etf={entry.get('etf_code')!r},fail-closed 拒绝执行)")


def validate_k_execution_caps(entries: list[Any], config: Mapping[str, Any]) -> None:
    """K>1 计划与执行器风控上限一致性校验(批 6 审查 F2, fail-closed)。

    K>1 聚合口径(文档见 docs/auto-trade/README.md「K>1 与执行器风控」):
      ① 每档 = 一笔独立委托, 单笔金额按档位 amount 校验 `daily_amount_cap`;
      ② 每日委托数上限 `max_orders_per_day` 必须 ≥ K, 否则第 K+1 档起必被规则 ②拒绝;
      ③ 日报总金额 = Σ plan 各档 amount(K × 单档), 不自动均分。
    配置不满足时直接 fail-closed(exit 2), 不允许「只成交前几档」把计划/账本搞成静默不一致。
    K=1 计划(含旧计划无 k 字段)完全不受影响(直接返回)。
    """
    k_caps: list[int] = []
    amounts: list[float] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        try:
            k_caps.append(int(entry.get("k_cap") or 1))
        except (TypeError, ValueError):
            k_caps.append(1)
        try:
            amounts.append(float(entry.get("amount") or 0))
        except (TypeError, ValueError):
            amounts.append(0.0)
    max_k = max(k_caps) if k_caps else 1
    if max_k <= 1:
        return
    cap = float(config.get("daily_amount_cap") or 0)
    max_orders = int(config.get("max_orders_per_day") or 0)
    max_amount = max(amounts) if amounts else 0.0
    problems: list[str] = []
    if max_orders < max_k:
        problems.append(f"max_orders_per_day={max_orders} < K={max_k}"
                        f"(第 {max_orders + 1} 档起会被当日委托数上限拒绝)")
    if max_amount > 0 and cap + 1e-9 < max_amount:
        problems.append(f"daily_amount_cap={cap:g} < 单档金额={max_amount:g}")
    if problems:
        raise ConfigError(
            "K>1 计划与执行器风控配置不匹配(fail-closed, 防只成交前几档造成计划/账本静默不一致): "
            + "; ".join(problems)
            + f"。K>1 聚合口径: 每档一笔独立委托, 每日委托数上限须 ≥ K={max_k}, "
              f"单笔金额上限按单档金额校验, 日总金额=Σ各档 amount。"
              f"请调 auto_exec.json(max_orders_per_day>={max_k}, daily_amount_cap>={max_amount:g})"
              f"或改用 K=1 计划。"
        )


def stage_place(args, config, today, doc, plan, broker, prices, *, write: bool) -> int:
    entries: list[Any] = []
    if plan is not None:
        # 空计划是权威结论:今日无操作,绝不回退当日行为行(审查 F4 / PRD §6.6 L349)。
        if plan.get("empty") is True:
            log("[decision] plan: empty=true(空计划)→ 今日无操作")
            return 0
        plan_entries = plan.get("plan") if isinstance(plan.get("plan"), list) else []
        if not plan_entries:
            log("[decision] plan: 计划条目为空 → 今日无操作")
            return 0
        _validate_plan_buy_date(plan_entries, today)
        validate_k_execution_caps(plan_entries, config)
        entries = list(plan_entries)
    else:
        # 只有计划文件缺失才允许回退行为行(计划文件存在但损坏已在 load_plan fail-closed)。
        log("[decision] plan: 计划文件缺失 → 回退当日行为行")
        for etf in _buy_etfs(doc, today):
            st = find_step(doc, today, 1, etf)
            if st:
                entries.append({"etf_code": etf, "etf_name": st.get("etf_name"),
                                "prev_close": st.get("order_price"),
                                "amount": st.get("amount"),
                                "shares_planned": st.get("shares_planned")})
    if not entries:
        log("[decision] plan: 无可执行目标 → 今日无操作")
        return 0

    cap = float(config.get("daily_amount_cap") or 0)
    max_orders = int(config.get("max_orders_per_day") or 0)
    limit_pct = float(config.get("limit_pct") or 0.10)
    min_balance = float(config.get("min_balance") or 1000)
    etf_open_cap = float(config.get("etf_open_cap") or ETF_OPEN_CAP)
    inserted = 0

    for entry in entries:
        etf = str(entry.get("etf_code") or "")
        if not etf:
            continue
        step = find_step(doc, today, 1, etf)
        prev_close = entry.get("prev_close") or (step or {}).get("order_price")
        amount = entry.get("amount") or (step or {}).get("amount") or 0
        shares = entry.get("shares_planned") or (step or {}).get("shares_planned") \
            or shares_planned(amount, prev_close)
        log(f"[decision] plan found: date={today} etf={etf} name={entry.get('etf_name')} "
            f"prev_close={prev_close} amount={amount} shares={shares}")
        if step is None:
            log(f"[decision] skip: {etf} 无 seq1 行为行")
            continue
        if step.get("status") != "pending":
            log(f"[decision] idempotent: {etf} seq1 status={step.get('status')} → inserted=0(不重复下单)")
            continue
        if not prev_close or shares <= 0:
            log(f"[decision] skip: {etf} 昨收价/份额非法 prev_close={prev_close} shares={shares}")
            if write:
                _mark_step(doc, step, "skipped", note="昨收价/份额非法", stage="place")
            continue

        notional = float(prev_close) * int(shares)
        mkt = prices_for(prices, broker, etf)
        # 2026-12-23 假价根治: 风控昨收优先动作时点真实行情(quote_map 实抓),
        # 回退 plan prev_close(etf_db 真实收盘,2026-09-17 起对陈旧 fail-closed);
        # 绝不再落 MockBroker 演示场景样例价(scenarios.json low_open open=1.125)。
        risk_prev_close = mkt.get("prev_close") or prev_close
        if mkt.get("prev_close") and prev_close \
                and abs(float(mkt["prev_close"]) - float(prev_close)) / float(prev_close) > 0.005:
            log(f"[decision] warn: {etf} 真实昨收({mkt['prev_close']})与计划昨收({prev_close})"
                f"分歧>0.5%,风控按真实昨收判涨停")
        checks = [check_amount(amount or notional, cap), check_price_limit(float(prev_close), float(risk_prev_close),
                                                                          limit_pct=limit_pct)]
        balance = None
        if broker is not None:
            checks.append(check_order_count(len(broker.today_entrusts()), max_orders))
            balance = broker.balance()
            checks.append(check_cash(balance.available_cash, notional))
            # #458:同 ETF 未平仓累计买入 + 本笔 ≤ 2 万允许加仓(修订 #451 的一律拒)。
            checks.append(check_no_open_position(broker.positions(), etf,
                                                 incoming_amount=amount or notional,
                                                 cap=etf_open_cap))
            checks.append(check_min_balance(balance.available_cash, min_balance=min_balance))
        checks.append(check_unfillable_open(mkt.get("open") or mkt.get("current"), prev_close, "buy",
                                            limit_pct=limit_pct))
        failed = [c for c in checks if not c.ok]
        log("[decision] risk: " + "; ".join(
            f"{c.rule}={'PASS' if c.ok else 'FAIL(' + c.reason + ')'}" for c in checks))
        if failed:
            d = failed[0]
            log(f"[decision] skip: 风控拒单 rule={d.rule} reason={d.reason}")
            if d.rule in ("cash", "min_balance"):
                _alert(args, "insufficient_funds", etf=etf,
                       detail=f"place 风控拒单 {d.rule}: {d.reason}")
            if write:
                _mark_step(doc, step, "skipped", note=d.reason, stage="place")
            else:
                log("[decision] dry-run: 不写 skipped")
            continue

        key = idem_key(today, etf, 1)
        attempts = max(1, int(getattr(args, "order_retry_attempts", 3) or 3))
        interval = float(getattr(args, "retry_interval_sec", 30.0) or 0)
        order = None
        existing_entrust = None
        last_error = ""
        fallback_used = False
        if write:
            # PRD §6.6 L350:挂单失败重试 3 次(间隔 30s)。
            # 复审 N3:同一笔委托的重试必须复用同一 client_order_id —— 换新键会在
            # 「券商已受理但客户端超时/异常」时生成第二笔委托(重复下单)。
            # 每次重试前先查 today_entrusts:同键委托已受理 → 视为 submitted,不再重发。
            for attempt in range(1, attempts + 1):
                if attempt > 1:
                    found = _find_entrust_by_client_order_id(broker, key)
                    if found is not None:
                        found_status = str(getattr(found, "status", "") or "")
                        if found_status not in ("rejected", "cancelled"):
                            existing_entrust = found
                            log(f"[decision] order 重试前查得同幂等键委托已受理 "
                                f"(entrust={getattr(found, 'entrust_no', None)}, "
                                f"status={found_status}) → 视为 submitted,不重发")
                            break
                        log(f"[decision] order 重试前查得同键委托但状态={found_status} → 继续重试")
                try:
                    candidate = broker.buy(etf, float(prev_close), int(shares),
                                           client_order_id=key)
                except Exception as exc:  # BrokerError 等:重试,最终 fail-closed
                    candidate = None
                    last_error = f"下单异常: {exc}"
                    log(f"[decision] order 第{attempt}/{attempts}次失败: {last_error}")
                else:
                    if str(getattr(candidate, "status", "") or "") == "rejected":
                        last_error = f"券商拒单: {candidate.reject_reason or candidate.message}"
                        log(f"[decision] order 第{attempt}/{attempts}次被拒: {last_error}")
                        candidate = None
                if candidate is not None:
                    order = candidate
                    break
                if attempt < attempts and interval > 0:
                    time.sleep(interval)
            if order is None and existing_entrust is not None:
                log("[decision] result: submitted(重试前查得已受理,未重发)")
                _mark_step(doc, step, "submitted",
                           note="重试前查得同幂等键委托已受理,不重发",
                           extra={"entrust_no": getattr(existing_entrust, "entrust_no", None),
                                  "client_order_id": key, "executor": "sim"},
                           stage="place")
                inserted += 1
                continue
            if order is None:
                # 3 次仍失败 → 9:30 市价兜底(骨架在 place 内立即执行,真实时点由批 3b timer 控制)。
                # 兜底是「新委托」,使用新幂等键(与限价重试同键区分)。
                log(f"[decision] order 限价挂单 {attempts} 次均失败 → 转市价兜底")
                market_key = f"{key}-mkt"
                fallback_used = True
                try:
                    order = broker.market_buy(etf, int(shares), client_order_id=market_key)
                except Exception as exc:
                    reason = f"市价兜底异常: {exc}(限价失败: {last_error})"
                    log(f"[decision] error: {reason}")
                    _mark_step(doc, step, "skipped", note=reason, stage="place")
                    _alert(args, "order_failed", etf=etf,
                           detail=f"place 市价兜底异常: {reason}")
                    continue
                status_text = str(getattr(order, "status", "") or "")
                if status_text == "rejected":
                    reason = (f"市价兜底拒单: {getattr(order, 'reject_reason', '') or order.message}"
                              f"(限价失败: {last_error})")
                    log(f"[decision] error: {reason}")
                    _mark_step(doc, step, "skipped", note=reason, stage="place")
                    _alert(args, "order_failed", etf=etf,
                           detail=f"place 市价兜底拒单: {reason}")
                    continue
                log(f"[decision] order: market buy {etf} qty={shares} idempotency={market_key}")
        if order is None:
            log(f"[decision] order: buy {etf} limit={prev_close} qty={shares} idempotency={key}")
            log("[decision] result: DRY_RUN(零写入)")
            continue
        if not fallback_used:
            log(f"[decision] order: buy {etf} limit={prev_close} qty={shares} idempotency={key}")
        log(f"[decision] result: {order.status} filled={order.filled_amount}@{order.filled_price}")
        status = str(getattr(order, "status", "") or "")
        extra = {"entrust_no": getattr(order, "entrust_no", None),
                 "broker_order_id": getattr(order, "broker_order_id", None),
                 "client_order_id": getattr(order, "client_order_id", None) or key,
                 "executor": "sim"}
        if fallback_used:
            extra["fallback"] = "market"
        note_fill = "9:30 市价兜底成交" if fallback_used else "集合竞价/盘中成交"
        if status == "filled":
            _mark_step(doc, step, "filled", note=note_fill, price=order.filled_price,
                       shares=order.filled_amount, extra=extra, stage="place")
        elif status == "partial":
            _mark_step(doc, step, "partial_filled",
                       note=f"{'市价兜底' if fallback_used else ''}部分成交 {order.filled_amount}",
                       price=order.filled_price, shares=order.filled_amount, extra=extra, stage="place")
        elif status == "rejected":
            _mark_step(doc, step, "skipped", note=f"券商拒单: {order.reject_reason or order.message}",
                       extra=extra, stage="place")
        else:
            _mark_step(doc, step, "submitted",
                       note="市价兜底未成交" if fallback_used else "已挂限价单",
                       extra=extra, stage="place")
        inserted += 1

    log(f"[summary] stage=place inserted={inserted}")
    return 0


# ---------------------------------------------------------------- stage: confirm
def backfill_prev_submitted(doc: dict[str, Any], today: str, broker: Any, *,
                            write: bool, trading_days: list[str] | None = None,
                            window: int = BACKFILL_TRADING_DAY_WINDOW) -> int:
    """昨日 submitted/partial 已成交未回写 → 按次日券商持仓对账补写 filled(3a 前置)。

    ``today_entrusts/today_trades`` 只覆盖当日,查不到昨日回报;持仓是跨日可见的权威事实:
    上一交易日行为行仍停在 submitted/partial_filled,而券商持仓已达计划份额 ⇒ 视为已成交,
    按持仓成本价补写 filled(附 note 标明来源=持仓对账,价格不是回报原价)。
    持仓不足/无持仓 → 保持原状态不猜(交由人工或后续对账)。

    R3 补写窗口:只处理「最近 N 个交易日(BACKFILL_TRADING_DAY_WINDOW=2)」内的卡单行。
    唯一/最新卡单行本身很旧(如 20260801)→ 不补写、不改状态,只打日志标注。
    交易日历缺失 → 不补写(fail-safe,不拿自然日窗口猜)。
    """
    if broker is None:
        return 0
    try:
        positions = {str(getattr(p, "security", "")): p for p in broker.positions()}
    except Exception as exc:  # noqa: BLE001
        log(f"[decision] 昨日 submitted 对账: 读取持仓失败({exc}) → 跳过")
        return 0
    candidates = [st for st in list(doc.get("steps", []))
                  if isinstance(st, dict) and str(st.get("action") or "") == "buy"
                  and str(st.get("date") or "") and str(st.get("date")) < str(today)
                  and str(st.get("status") or "") in ("submitted", "partial_filled")]
    if not candidates:
        return 0
    # 只看「最近一个仍卡住的买入日」:更早的历史 stuck 行不能用当前持仓来猜(持仓可能属于
    # 后来新的买入),避免把几个月前的 submitted 误补成 filled。
    latest = max(str(st.get("date")) for st in candidates)
    past = [str(d) for d in (trading_days or []) if str(d) < str(today)]
    allowed = set(past[-max(1, int(window)):])
    if not allowed:
        log(f"[decision] 昨日 submitted 对账: 交易日历缺失/无更早交易日"
            f"(latest={latest}) → 不补写,保持原状态")
        return 0
    if latest not in allowed:
        log(f"[decision] 昨日 submitted 对账: 最近卡单日 {latest} 早于补写窗口"
            f" {sorted(allowed)}(最近 {window} 个交易日) → 不补写,保持原状态不猜")
        return 0
    backfilled = 0
    for st in candidates:
        step_date = str(st.get("date") or "")
        if step_date != latest:
            log(f"[decision] 昨日 submitted 对账: {st.get('etf_code')} date={step_date}"
                f" 早于最近卡单日 {latest} → 不猜,保持原状态")
            continue
        status = str(st.get("status") or "")
        etf = str(st.get("etf_code") or "")
        pos = positions.get(etf)
        if pos is None:
            continue
        held = int(getattr(pos, "available_amount", 0) or getattr(pos, "amount", 0) or 0)
        planned = int(st.get("shares_planned") or 0)
        if held <= 0 or (planned and held < planned):
            log(f"[decision] 昨日 submitted 对账: {etf} 持仓 {held}/{planned} 不足 → 保持 {status}")
            continue
        price = getattr(pos, "cost_price", None)
        log(f"[decision] 昨日 submitted 对账: {etf} date={step_date} 持仓已达 {held} 份 → 补写 filled"
            + ("" if write else "(DRY_RUN 不写)"))
        if not write:
            continue
        if _mark_step(doc, st, "filled",
                      note=f"次日持仓对账补写: 持有 {held} 份(价格为持仓成本,非成交回报)",
                      price=price, shares=held, extra={"reconcile_source": "position"},
                      stage="reconcile"):
            backfilled += 1
    return backfilled


def stage_confirm(args, config, today, doc, plan, broker, prices, *, write: bool) -> int:
    updated = 0
    # 批 3b 3a 前置: 先把昨日已成交但没回写的 submitted/partial 行补写掉,
    # 避免它们永久卡在 submitted(次日持仓是跨日唯一可核事实)。
    # R3: 只回写最近 N 个交易日内的卡单行(更旧行不猜)。
    trading_days = load_trading_days(Path(getattr(args, "trade_dates_path", "")))
    updated += backfill_prev_submitted(doc, today, broker, write=write,
                                       trading_days=trading_days)
    for etf in _buy_etfs(doc, today):
        step2 = _seq_step(doc, today, etf, 2) or _seq_step(doc, today, etf, 1)
        if step2 is None:
            continue
        if step2.get("status") in ("filled", "done", "failed", "skipped", "tailback"):
            log(f"[decision A] {etf} 已终态({step2.get('status')}) → 无事")
            continue
        order_price = step2.get("order_price") or (find_step(doc, today, 1, etf) or {}).get("order_price")
        mkt = prices_for(prices, broker, etf)
        open_price = mkt.get("open")
        low_price = mkt.get("low")
        trades = []
        ents = []
        if broker is not None:
            ents = [e for e in broker.today_entrusts() if getattr(e, "security", None) == etf]
            # F1:成交回报按 fill_id 去重后再汇总(券商重复推送不得翻倍)。
            trades = dedupe_buy_fills([f for f in broker.today_trades()
                                       if getattr(f, "security", None) == etf])

        if trades:
            amount = sum(int(getattr(f, "amount", 0) or 0) for f in trades)
            value = sum(float(getattr(f, "price", 0) or 0) * int(getattr(f, "amount", 0) or 0) for f in trades)
            avg = round(value / amount, 4) if amount else None
            planned = int(step2.get("shares_planned")
                          or (find_step(doc, today, 1, etf) or {}).get("shares_planned") or 0)
            if planned and amount < planned:
                log(f"[decision A] {etf} 部分成交 amount={amount}/{planned} avg_price={avg} → 等尾盘兜底")
                if write:
                    _mark_step(doc, step2, "partial_filled", note="confirm: 部分成交,待 14:57 兜底",
                               price=avg, shares=amount, stage="confirm")
                    updated += 1
                continue
            log(f"[decision A] {etf} 已成交 amount={amount} avg_price={avg} → filled")
            if write:
                _mark_step(doc, step2, "filled", note="confirm: 查 today_trades 已成交",
                           price=avg, shares=amount, stage="confirm")
                updated += 1
            continue

        if ents and getattr(ents[0], "status", "") == "rejected":
            log(f"[decision A] {etf} 委托被拒 → failed")
            if write:
                _mark_step(doc, step2, "failed", note="券商委托被拒", stage="confirm")
                updated += 1
            continue

        # 审查 F3:confirm 也过按动作适用的风控(⑥ 涨停开盘不可成交 + ⑧ 最低资金)。
        # 只告警不流转状态——委托仍在途,是否撤单/兜底由 tail 阶段按完整风控决定。
        # 2026-12-23 假价根治: 昨收优先真实行情(quote_map),回退挂单价(=计划昨收)。
        prev_close = mkt.get("prev_close") or order_price
        confirm_checks = [check_unfillable_open(open_price, prev_close, "buy",
                                                limit_pct=float(config.get("limit_pct") or 0.10))]
        if broker is not None:
            try:
                confirm_checks.append(check_min_balance(
                    broker.balance().available_cash,
                    min_balance=float(config.get("min_balance") or 1000)))
            except Exception as exc:  # 余额读取失败不影响状态判定,响亮日志
                log(f"[decision] risk: 余额读取失败({exc}),跳过 ⑧ 最低资金")
        log("[decision] risk: " + _format_checks(confirm_checks))
        failed_checks = [c for c in confirm_checks if not c.ok]
        if failed_checks:
            first = failed_checks[0]
            log(f"[decision] warn: confirm 风控告警 rule={first.rule} reason={first.reason}"
                f"(委托在途,交由 tail 阶段处置)")

        if open_price is not None and order_price is not None and float(open_price) <= float(order_price):
            log(f"[decision A] 开盘 {open_price} ≤ 挂单 {order_price} → 预期按开盘价成交(待回报)")
        elif low_price is not None and order_price is not None and float(low_price) <= float(order_price):
            log(f"[decision B] 日内最低 {low_price} ≤ 挂单 {order_price} → 限价单日内应已成交(待回报)")
        else:
            log(f"[decision A/B] {etf} 未触及挂单价(开 {open_price} / 低 {low_price} vs {order_price}) → 保持盯盘中")
        if write and step2.get("status") == "pending" and (ents or trades):
            _mark_step(doc, step2, "submitted", note="confirm: 委托在途", stage="confirm")
            updated += 1
    log(f"[summary] stage=confirm updated={updated}")
    return 0


# ---------------------------------------------------------------- stage: tail
def stage_tail(args, config, today, doc, plan, broker, prices, *, write: bool) -> int:
    updated = 0
    min_balance = float(config.get("min_balance") or 1000)
    for etf in _buy_etfs(doc, today):
        step1 = _seq_step(doc, today, etf, 1)
        step3 = _seq_step(doc, today, etf, 3)
        active = step1 if step1 is not None else step3
        if active is None:
            continue
        if active.get("status") in ("filled", "done", "tailback", "failed", "skipped"):
            log(f"[decision C] {etf} 已终态({active.get('status')}) → 无事")
            if write and step3 is not None and step3.get("status") == "pending":
                _mark_step(doc, step3, "skipped", note="已成交/已终态,尾盘无需兜底", stage="tail")
            continue
        if active.get("status") not in ("submitted", "partial_filled"):
            log(f"[decision C] {etf} 未挂单(status={active.get('status')}) → 不兜底")
            continue

        if broker is not None:
            # F1:成交回报按 fill_id 去重后再汇总(重复推送不得把 filled_amount 翻倍)。
            trades = dedupe_buy_fills([f for f in broker.today_trades()
                                       if getattr(f, "security", None) == etf])
            filled_amount = sum(int(getattr(f, "amount", 0) or 0) for f in trades)
            filled_value = sum(float(getattr(f, "price", 0) or 0) * int(getattr(f, "amount", 0) or 0)
                               for f in trades)
            planned = int(active.get("shares_planned") or 0)
            if trades and (not planned or filled_amount >= planned):
                log(f"[decision C] {etf} 已全部成交 → 无事")
                if write:
                    avg = round(filled_value / filled_amount, 4) if filled_amount else None
                    _mark_step(doc, active, "filled", note="tail: 已成交", price=avg,
                               shares=filled_amount, stage="tail")
                    if step3 is not None and step3.get("status") == "pending":
                        _mark_step(doc, step3, "skipped", note="尾盘兜底前已全部成交", stage="tail")
                    updated += 1
                continue
            if trades:
                log(f"[decision C] {etf} 部分成交 {filled_amount}/{planned} → 撤余单市价兜底剩余")

            ents = [e for e in broker.today_entrusts() if getattr(e, "security", None) == etf]
            entrust_no = (ents[0].entrust_no if ents else None) or active.get("entrust_no")
            planned_qty = int(active.get("shares_planned") or active.get("actual_shares") or 0)
            qty = max(0, planned_qty - filled_amount)
            if qty <= 0:
                log(f"[decision C2] {etf} 无剩余份额可兜底 → tailback")
                if write:
                    _mark_step(doc, active, "cancelled", note="已无剩余份额", stage="tail")
                    _mark_step(doc, active, "tailback", note="部分成交已了结", stage="tail")
                updated += 1
                continue
            # F3:tail 市价兜底前过完整风控栈;拒单时先撤原委托再标 failed(复审 N2,防孤儿委托)。
            # ①② 不适用:① 单日金额已在 place 计入同一笔计划,② 兜底分笔是同一笔委托的补单,
            # 重复计会突破 max_orders_per_day(语义待批 3b 拍板);④ 不适用:部分是同一标的续买。
            mkt = prices_for(prices, broker, etf)
            tail_price = mkt.get("tail_price") or mkt.get("close") or active.get("order_price")
            # 2026-12-23 假价根治: 昨收优先真实行情(quote_map),回退挂单价。
            tail_prev_close = mkt.get("prev_close") or active.get("order_price")
            try:
                balance = broker.balance()
            except Exception as exc:
                log(f"[decision C2] 余额读取异常 {exc} → failed")
                _mark_step(doc, active, "failed", note=f"余额读取异常: {exc}", stage="tail")
                _alert(args, "tail_failed", etf=etf, detail=f"tail 余额读取异常: {exc}")
                updated += 1
                continue
            tail_checks = [
                check_min_balance(balance.available_cash, min_balance=min_balance),
                check_cash(balance.available_cash, float(tail_price or 0) * qty),
                check_price_limit(float(tail_price or active.get("order_price") or 0),
                                  float(tail_prev_close or 0),
                                  limit_pct=float(config.get("limit_pct") or 0.10)),
                check_unfillable_open(mkt.get("open"), tail_prev_close, "buy",
                                      limit_pct=float(config.get("limit_pct") or 0.10)),
            ]
            log("[decision] risk: " + _format_checks(tail_checks))
            tail_failed = [c for c in tail_checks if not c.ok]
            if tail_failed:
                first = tail_failed[0]
                if first.rule in ("cash", "min_balance"):
                    _alert(args, "insufficient_funds", etf=etf,
                           detail=f"tail 风控拒单 {first.rule}: {first.reason}")
                # 复审 N2:风控拒单时原限价委托可能仍在券商侧存活。先尝试撤掉原委托,
                # 再标 failed —— 否则本地已 failed 而挂单稍后成交,状态与真实持仓背离。
                log(f"[decision C2] 风控拒单 rule={first.rule} reason={first.reason} → 先撤原委托再标 failed")
                if not write:
                    log("[decision C2] DRY_RUN 将撤原委托并标 failed(零写入)")
                    continue
                cancel_ok, cancel_detail = _cancel_live_entrust(broker, entrust_no)
                if not cancel_ok:
                    # 撤单失败:原委托可能仍存活,不能当 failed 收口;写 cancel_failed 待对账(3b)。
                    log(f"[decision C2] **撤单失败** {cancel_detail} → cancel_failed(待 3b 对账)")
                    _mark_step(doc, active, "cancel_failed",
                               note=f"风控拒单({first.reason});撤单失败: {cancel_detail}(待对账)",
                               stage="tail")
                    _alert(args, "tail_failed", etf=etf,
                           detail=f"tail 风控拒单后撤单失败: {cancel_detail}(待对账)")
                    if step3 is not None and step3 is not active and step3.get("status") == "pending":
                        _mark_step(doc, step3, "skipped",
                                   note=f"尾盘兜底撤单失败: {cancel_detail}(待对账)", stage="tail")
                    updated += 1
                    continue
                _mark_step(doc, active, "cancelled", note="风控拒单,已撤原委托", stage="tail")
                _mark_step(doc, active, "failed",
                           note=f"风控拒单: {first.reason}(已撤原委托)", stage="tail")
                if step3 is not None and step3 is not active and step3.get("status") == "pending":
                    _mark_step(doc, step3, "skipped",
                               note=f"尾盘兜底风控拒单: {first.reason}(已撤原委托)", stage="tail")
                updated += 1
                continue

            log(f"[decision C] 未成交(entrust={entrust_no}) → decision C2 撤单")
            if not write:
                log("[decision C2] DRY_RUN 将撤单并市价兜底(零写入)")
                continue
            if entrust_no:
                # 复审 N2b:正常 C2 撤单失败与「风控拒单先撤」同根因 —— 原委托可能仍存活,
                # 不能直接标 failed(孤儿单会在券商侧继续成交);统一写 cancel_failed 待对账。
                cancel_ok, cancel_detail = _cancel_live_entrust(broker, entrust_no)
            else:
                cancel_ok, cancel_detail = True, ""  # 无委托号(未真正挂出)直接市价兜底
                log("[decision C2] 无委托号,直接市价兜底")
            if not cancel_ok:
                log(f"[decision C2] **撤单失败** {cancel_detail} → cancel_failed(待 3b 对账);"
                    f"不继续市价兜底")
                _mark_step(doc, active, "cancel_failed",
                           note=f"14:57 撤单失败: {cancel_detail}(待对账)", stage="tail")
                _alert(args, "tail_failed", etf=etf,
                       detail=f"tail 14:57 撤单失败: {cancel_detail}(待对账); 未继续市价兜底")
                if step3 is not None and step3 is not active and step3.get("status") == "pending":
                    _mark_step(doc, step3, "skipped",
                               note=f"尾盘兜底撤单失败: {cancel_detail}(待对账)", stage="tail")
                updated += 1
                continue

            # 市价兜底可能被券商分笔撮合(部分成交):剩余份额继续补单,最多 3 次,不静默丢量。
            remaining = qty
            total_shares = filled_amount
            total_value = filled_value
            last_order = None
            failed_reason = ""
            for attempt in range(1, 4):
                if remaining <= 0:
                    break
                key = idem_key(today, etf, 3) if attempt == 1 else f"{idem_key(today, etf, 3)}-b{attempt}"
                try:
                    order = broker.market_buy(etf, remaining, client_order_id=key)
                except Exception as exc:
                    failed_reason = f"市价兜底异常: {exc}"
                    break
                last_order = order
                status = str(getattr(order, "status", "") or "")
                log(f"[decision C2] 市价兜底 第{attempt}笔 {status} "
                    f"filled={order.filled_amount}@{order.filled_price} 剩余={remaining}")
                if status not in ("filled", "partial"):
                    failed_reason = f"市价兜底拒单: {getattr(order, 'reject_reason', '') or order.message}"
                    break
                got = min(remaining, int(order.filled_amount or 0))
                total_shares += got
                total_value += float(order.filled_price or 0) * got
                remaining -= got
                if status == "filled" and got <= 0:
                    break

            if last_order is not None and remaining <= 0:
                target = "tailback"
                avg = round(total_value / total_shares, 4) if total_shares else last_order.filled_price
                _mark_step(doc, active, "cancelled", note="14:57 撤单成功", stage="tail")
                _mark_step(doc, active, target, note="尾盘市价兜底成交",
                           price=avg, shares=total_shares, stage="tail")
                if step3 is not None and step3 is not active:
                    _mark_step(doc, step3, "submitted", note="14:57 尾盘兜底", stage="tail")
                    _mark_step(doc, step3, "cancelled", note="撤单成功", stage="tail")
                    _mark_step(doc, step3, target, note="尾盘市价兜底成交",
                               price=avg, shares=total_shares, stage="tail")
            else:
                reason = failed_reason or f"市价兜底未完成: 剩余 {remaining} 份"
                log(f"[decision C2] {reason} → failed")
                _mark_step(doc, active, "cancelled", note="14:57 撤单成功", stage="tail")
                _mark_step(doc, active, "failed", note=reason, stage="tail")
                _alert(args, "tail_failed", etf=etf, detail=f"tail 市价兜底失败: {reason}")
            updated += 1
        else:
            log("[decision C/C2] DRY_RUN 未成交将撤单市价兜底(零写入)")
    log(f"[summary] stage=tail updated={updated}")
    return 0


# ---------------------------------------------------------------- stage: summary
def detect_reconcile_mismatch(doc: dict[str, Any], today: str, broker: Any) -> list[str]:
    """账本状态 vs 券商当日成交回报的粗对账(批 3b G11「对账不一致」告警源)。

    只查当日买入:行为行已写 filled/tailback 但券商当日无成交,或券商有成交但行为行
    仍停在 pending/submitted/skipped/failed。返回差异描述列表(空=一致)。
    故意不做「份额逐笔配对」——精细对账属 G13,本批只负责把明显不一致报出来。
    """
    if broker is None:
        return []
    mismatches: list[str] = []
    try:
        trades = broker.today_trades()
    except Exception as exc:  # noqa: BLE001
        return [f"读取券商当日成交失败: {exc}"]
    for etf in _buy_etfs(doc, today):
        rows = [s for s in (_seq_step(doc, today, etf, 1), _seq_step(doc, today, etf, 2),
                            _seq_step(doc, today, etf, 3)) if s is not None]
        statuses = {str(s.get("status") or "") for s in rows}
        has_trade = any(str(getattr(f, "security", "")) == etf for f in trades)
        book_filled = bool(statuses & {"filled", "tailback", "done"})
        if book_filled and not has_trade:
            mismatches.append(f"{etf} 账本已成交但券商无当日成交回报")
        elif has_trade and not book_filled and (statuses & {"pending", "submitted",
                                                           "skipped", "failed",
                                                           "cancel_failed"}):
            mismatches.append(f"{etf} 券商有成交但账本未回写(status={sorted(statuses)})")
    return mismatches


def _step_reason(step: Mapping[str, Any]) -> str:
    """取行为行「未完成原因」:优先 remark(终态备注),再退 _history 末条 note。"""
    remark = str(step.get("remark") or "").strip()
    if remark:
        return remark
    history = step.get("_history")
    if isinstance(history, list) and history:
        note = str(history[-1].get("note") or "").strip()
        if note:
            return note
    return ""


def _row_counts_as_executed(step: Mapping[str, Any]) -> bool:
    """该买入 seq 行是否代表「真实执行过」(day_unfilled 防误报判据,#426 F0)。

    - pending = place 从未处理该行 → 不算执行;
    - summary 自己把 pending 改成 skipped 的行(带 ``summary_skipped_no_exec`` 标记,
      或旧数据 ``_history`` 末条 note 为「15:05 汇总: 未执行」)→ 不算执行;
    - 其余(skipped 风控拒单 / failed / submitted / done ...)→ 真实执行过。
    """
    status = str(step.get("status") or "")
    if status == "pending":
        return False
    if step.get("summary_skipped_no_exec"):
        return False
    # 旧数据兜底:早期 summary 只写 remark「15:05 汇总: 未执行」、未带标记/_history。
    if str(step.get("remark") or "").strip() == "15:05 汇总: 未执行":
        return False
    history = step.get("_history")
    if isinstance(history, list) and history:
        note = str(history[-1].get("note") or "")
        if "15:05 汇总: 未执行" in note:
            return False
    return True


def _build_day_unfilled_detail(doc: Mapping[str, Any], today: str,
                               etfs: list[str], done: int,
                               reasons: Mapping[tuple[str, int], str] | None = None) -> str:
    """构造 day_unfilled 告警正文:列出每个标的及其 3 个买入 seq 的状态+原因。

    - 只列买入 seq1/2/3(卖出失败另有 sell 类 order_failed 告警,不在这里重复同一事实)。
    - ``reasons`` 是 summary 改写状态**之前**快照的原始原因(submitted/cancelled 被改
      failed 时 remark 会被覆盖,故必须用快照,#426 F4)。
    - 与仿真侧 #420 检查器形成双链对账:本告警只报真实执行链账本(auto_trade_steps),
      仿真侧报 sim_trade 账本,两条链各自独立、不重复同一事实。
    """
    reasons = reasons or {}
    total = len(etfs)
    if done == 0:
        header = f"当日有买入计划但零成交:{total} 只标的全部未完成。"
    else:
        header = f"当日买入计划未全部成交:{total} 只中 {total - done} 只未完成。"
    lines = [header, ""]
    for etf in etfs:
        rows = [s for s in (_seq_step(doc, today, etf, 1), _seq_step(doc, today, etf, 2),
                            _seq_step(doc, today, etf, 3)) if s is not None]
        if not rows:
            lines.append(f"- {etf}: 无买入行为行")
            continue
        name = str(rows[0].get("etf_name") or "").strip()
        statuses = ",".join(sorted({str(s.get("status") or "") for s in rows}))
        label = f"{etf} {name}".strip()
        lines.append(f"- {label}(status={statuses or '空'}):")
        for step in sorted(rows, key=lambda x: int(x.get("seq") or 0)):
            seq = int(step.get("seq") or 0)
            reason = reasons.get((etf, seq)) or _step_reason(step)
            status = str(step.get("status") or "")
            line = f"  - seq{seq} {status}"
            if reason:
                line += f": {reason}"
            lines.append(line)
    lines += [
        "",
        "双链对账:本告警来自真实执行链(账本 auto_trade_steps);仿真侧零成交由 "
        "check_sim_trade_result(#420)独立报告,两条链各自统计,不重复同一事实。",
        "卖出侧失败另有当日 order_failed 告警,不在本条重复。",
        "建议:核对券商当日委托/成交回报与风控拒单原因;若为行情或风控口径误判,需人工确认"
        "是否补单;本告警 24h 内同键不重复。",
    ]
    return "\n".join(lines)


def stage_summary(args, config, today, doc, plan, broker, prices, *, write: bool,
                  breaker: dict[str, Any], breaker_path: Path,
                  trading_days: list[str] | None = None) -> int:
    done = 0
    any_failed = False
    etfs = _buy_etfs(doc, today)
    if not etfs:
        log("[summary] 无当日行为行 → 跳过")
        return 0
    # #426 F4:summary 会把 submitted/partial/cancelled 改成 failed 并**覆盖 remark**,
    # 改写前快照买入行原始「未完成原因」,供 day_unfilled 正文使用(否则原始拒单原因丢失)。
    reason_snapshot: dict[tuple[str, int], str] = {}
    for etf in etfs:
        for seq in (1, 2, 3):
            step = _seq_step(doc, today, etf, seq)
            if step is not None:
                reason_snapshot[(etf, int(step.get("seq") or seq))] = _step_reason(step)
    for etf in etfs:
        rows = [s for s in (_seq_step(doc, today, etf, 1), _seq_step(doc, today, etf, 2),
                            _seq_step(doc, today, etf, 3)) if s is not None]
        statuses = {str(s.get("status")) for s in rows}
        # "done" 也视为买入闭环完成:summary 重跑(unit 重启/重试)时不再把已完成的 ETF
        # 误判 failed,否则会误发 day_unfilled(#426 幂等边界)。
        if statuses & {"filled", "tailback", "done"}:
            log(f"[decision] summary: {etf} 买入闭环完成 → done")
            if write:
                for s in rows:
                    if s.get("status") in ("filled", "tailback"):
                        _mark_step(doc, s, "done", note="15:05 汇总: 买入完成·持有中", stage="summary")
                    elif s.get("status") == "pending":
                        _mark_step(doc, s, "skipped", note="15:05 汇总: 买入已完成,该时点动作无需执行",
                                   stage="summary")
                done += 1
            continue
        log(f"[decision] summary: {etf} 未完成(status={sorted(statuses)}) → failed")
        any_failed = True
        if write:
            for s in rows:
                if s.get("status") in ("submitted", "partial_filled", "cancelled"):
                    _mark_step(doc, s, "failed", note="15:05 汇总: 当日未完成", stage="summary")
                elif s.get("status") == "pending":
                    # F0:打显式标记,让同日重跑能区分「place 从未执行」与「summary 汇总跳过」。
                    _mark_step(doc, s, "skipped", note="15:05 汇总: 未执行", stage="summary",
                               extra={"summary_skipped_no_exec": True})

    # #426 P2-2:当日有买入计划但未全部成交 → day_unfilled(业务结果告警,直达主通道)。
    # 只在真写模式(执行器已启用且非 --dry-run)发,避免 AUTO_EXEC 关闭时每天误报。
    # 全部行仍是 pending / 被 summary 自己标成「未执行」= place 阶段从未真正执行
    # → 由 unit/漏跑告警覆盖,这里不重复发(同日重跑也不得误发,#426 F0)。
    if write and any_failed and etfs:
        buy_rows = [s for etf in etfs
                    for s in (_seq_step(doc, today, etf, 1), _seq_step(doc, today, etf, 2),
                              _seq_step(doc, today, etf, 3))
                    if s is not None]
        if any(_row_counts_as_executed(s) for s in buy_rows):
            detail = _build_day_unfilled_detail(doc, today, etfs, done,
                                                reasons=reason_snapshot)
            log(f"[decision] summary: 当日买入未全部成交(done={done}/{len(etfs)}) → day_unfilled 告警")
            _alert(args, "day_unfilled", detail=detail, force=True)
        else:
            log("[decision] summary: 当日买入行均未真正执行(pending/汇总跳过) → "
                "零成交由 unit/漏跑告警覆盖,不发 day_unfilled")

    mismatches = detect_reconcile_mismatch(doc, today, broker)
    if mismatches:
        log("[decision] reconcile: " + "; ".join(mismatches))
        _alert(args, "reconcile_mismatch", detail="; ".join(mismatches))

    if write:
        new_state = record_day(breaker, today, any_failed,
                               threshold=int(config.get("fail_threshold") or DEFAULT_FAIL_THRESHOLD),
                               breaker_days=int(config.get("breaker_days") or DEFAULT_BREAKER_DAYS),
                               trading_days=trading_days)
        atomic_write_json(breaker_path, new_state)
        if new_state.get("breaker_basis") == "natural_days_fallback":
            print(f"[warn] 熔断时长缺交易日历,已回落自然日({new_state.get('breaker_until')})",
                  file=sys.stderr, flush=True)
        if breaker_active(new_state, today):
            log(f"[decision] breaker=on until={new_state.get('breaker_until')} "
                f"(basis={new_state.get('breaker_basis')},连续失败 "
                f"{new_state.get('consecutive_failures')} 日;到期需 --reset-breaker 人工确认)")
    log(f"[summary] stage=summary done={done} failed={'yes' if any_failed else 'no'}")
    return 0


# ---------------------------------------------------------------- stage: sell
def stage_sell(args, config, today, doc, plan, broker, prices, *, write: bool) -> int:
    sold = 0
    sell_rows = [st for st in list(doc.get("steps", []))
                 if isinstance(st, dict) and str(st.get("action") or "") == "sell"]
    # 复审 N1a:同 etf 多条到期行时优先处理到期日最早的一条;稳定排序保持文档序兜底。
    sell_rows.sort(key=lambda s: (str(s.get("sell_date") or s.get("date") or ""),
                                  str(s.get("date") or "")))
    # 同一跑批同 etf 只允许真正卖一次:记录本批已处理的行身份,后续同 etf 行显式 skipped。
    handled_etfs: dict[str, str] = {}
    cutoff = str(getattr(args, "sell_cutoff", None) or "")
    for st in sell_rows:
        sell_date = str(st.get("sell_date") or st.get("date") or "")
        if not sell_date or sell_date > str(today):
            continue  # 未到期(含未来日期)
        if cutoff and sell_date < cutoff:
            # 批 3b 3a 前置: dry-run 期遗留的过期 pending 卖出行(无真实持仓)不参与真实执行。
            # R1: cutoff 是持久配置(auto_exec.json sell_cutoff),每次 sell 都生效;
            # 早于 cutoff 的卖出行**永不执行/不改写**(不写 skipped/failed,保持原状)。
            log(f"[decision D] skip 历史过期行 {st.get('etf_code')} sell_date={sell_date}"
                f" < cutoff={cutoff}(持久配置 sell_cutoff, 不写状态)")
            continue
        status = str(st.get("status") or "")
        # 复审 N1:到期日未成交(submitted/partial)不能永久卡单 —— 次日继续卖;
        # 到期日之前漏跑的 pending 行也补执行。已成交/已失败/已跳过不重复卖。
        if status not in ("pending", "submitted", "partial", "partial_filled"):
            log(f"[decision D] {st.get('etf_code')} 已终态({status}) → 无事")
            continue
        etf = str(st.get("etf_code") or "")
        row_identity = f"date={st.get('date')}/sell_date={sell_date}"
        if etf in handled_etfs:
            log(f"[decision D] {etf} 同一跑批已由 {handled_etfs[etf]} 行处理 → 本行 skipped"
                f"(同 etf 只卖一次,防一卖多记)")
            if write:
                _mark_step(doc, st, "skipped",
                           note=f"同一跑批同 etf 已由 {handled_etfs[etf]} 行卖出/处理,本行跳过",
                           stage="sell")
            continue
        handled_etfs[etf] = row_identity
        if status != "pending" or sell_date < str(today):
            log(f"[decision D] {etf} 卖出到期({sell_date})未完成 status={status} → 继续卖")
        log(f"[decision D] 到 A 模式到期日({today}) {etf} → 市价卖出")
        if broker is None:
            log("[decision D] DRY_RUN 将市价卖出(零写入)")
            continue
        positions = [p for p in broker.positions() if getattr(p, "security", None) == etf]
        qty = int(positions[0].available_amount) if positions else 0
        if qty <= 0:
            qty = int(st.get("actual_shares") or st.get("shares_planned") or 0)
        if qty <= 0:
            log(f"[decision D] {etf} 无持仓 → skipped")
            if write:
                _mark_step(doc, st, "skipped", note="到期无持仓", stage="sell")
            continue
        if not write:
            log(f"[decision D] DRY_RUN 将市价卖出 {qty} 份(零写入)")
            continue
        # F3:卖出前过人工/自动风控(⑥ 跌停开盘不可成交 + ⑤ 市价落在涨跌停内)。
        # ⑧ 最低资金是「买入停单」规则,不适用于卖出(跌停时现金不足也不能阻断平仓)。
        mkt = prices_for(prices, broker, etf)
        prev_close = mkt.get("prev_close") or st.get("order_price")
        sell_price = mkt.get("tail_price") or mkt.get("close") or prev_close
        sell_checks = [check_unfillable_open(mkt.get("open") or mkt.get("current"), prev_close, "sell",
                                             limit_pct=float(config.get("limit_pct") or 0.10))]
        if prev_close and sell_price:
            sell_checks.append(check_price_limit(float(sell_price), float(prev_close),
                                                 limit_pct=float(config.get("limit_pct") or 0.10)))
        log("[decision] risk: " + _format_checks(sell_checks))
        sell_failed = [c for c in sell_checks if not c.ok]
        if sell_failed:
            first = sell_failed[0]
            log(f"[decision D] 风控拒单 rule={first.rule} reason={first.reason} → skipped")
            _mark_step(doc, st, "skipped", note=f"卖出风控: {first.reason}", stage="sell")
            # R5:卖出被风控拒绝必须告警(6 类中的 order_failed,24h dedup)。
            _alert(args, "order_failed", etf=etf,
                   detail=f"D+10 卖出被风控拒绝 rule={first.rule} reason={first.reason}"
                          f"(sell_date={sell_date})")
            continue

        # 市价卖出可能部分成交/未成交:剩余份额补卖最多 3 次;未成交分支显式落状态,不静默当成交。
        remaining = qty
        total_shares = 0
        total_value = 0.0
        last_order = None
        failed_reason = ""
        submitted = False
        base_key = sell_idem_key(str(today), etf, 5, str(st.get("date") or sell_date), sell_date)
        for attempt in range(1, 4):
            if remaining <= 0:
                break
            key = base_key if attempt == 1 else f"{base_key}-s{attempt}"
            try:
                order = broker.market_sell(etf, remaining, client_order_id=key)
            except Exception as exc:
                failed_reason = f"市价卖出异常: {exc}"
                log(f"[decision D] 第{attempt}笔卖出异常 {exc}")
                break
            last_order = order
            order_status = str(getattr(order, "status", "") or "")
            log(f"[decision D] 卖出 第{attempt}笔 {order_status} "
                f"filled={order.filled_amount}@{order.filled_price} 剩余={remaining}")
            if order_status == "rejected":
                failed_reason = f"卖出拒单: {getattr(order, 'reject_reason', '') or order.message}"
                break
            if order_status == "submitted":
                submitted = True
                failed_reason = "市价卖出未成交(可能跌停/流动性不足)"
                break
            got = min(remaining, int(getattr(order, "filled_amount", 0) or 0))
            if got <= 0:
                failed_reason = "市价卖出未成交(成交回报 0 份)"
                break
            total_shares += got
            total_value += float(getattr(order, "filled_price", 0) or 0) * got
            remaining -= got

        if remaining <= 0 and total_shares > 0:
            avg = round(total_value / total_shares, 4) if total_shares else last_order.filled_price
            _mark_step(doc, st, "filled", note="D+10 到期市价卖出", price=avg, shares=total_shares,
                       extra={"entrust_no": getattr(last_order, "entrust_no", None)}, stage="sell")
            sold += 1
        elif submitted:
            log(f"[decision D] {failed_reason} → 次日继续卖")
            if status in ("partial", "partial_filled"):
                # partial 已是「部分成交」语义:倒退到 submitted 是非法流转;保持原状态,
                # 下一日仍在可执行集合,继续卖剩余份额(复审 N1-partial)。
                log(f"[decision D] {etf} 保持 {status},次日继续卖剩余")
            else:
                _mark_step(doc, st, "submitted", note=f"{failed_reason},次日继续卖",
                           extra={"entrust_no": getattr(last_order, "entrust_no", None)}, stage="sell")
            # R5:到期卖出未成交(可能跌停/流动性不足)→ 必须告警,不再只留页面/log。
            _alert(args, "order_failed", etf=etf,
                   detail=f"D+10 卖出未成交: {failed_reason}(已卖 {total_shares}/{qty} 份,"
                          f"次日继续卖;sell_date={sell_date})")
        else:
            reason = failed_reason or f"市价卖出未完成: 剩余 {remaining} 份"
            if total_shares > 0:
                reason = f"{reason}(已卖 {total_shares}/{qty} 份)"
            log(f"[decision D] {reason} → failed")
            _mark_step(doc, st, "failed", note=reason,
                       price=(round(total_value / total_shares, 4) if total_shares else None),
                       shares=total_shares or None, stage="sell")
            # R5:卖出拒单/异常/最终失败 → 6 类中的 order_failed(24h 同键抑制)。
            _alert(args, "order_failed", etf=etf,
                   detail=f"D+10 卖出失败: {reason}(sell_date={sell_date})")
    log(f"[summary] stage=sell sold={sold}")
    return 0


# ---------------------------------------------------------------- 开关/熔断/全撤
def do_toggle(args, config, config_path: Path, audit_path: Path) -> int:
    enabled = str(args.toggle).lower() == "on"
    old = bool(config.get("enabled"))
    config["enabled"] = enabled
    atomic_write_json(config_path, config)
    append_audit(audit_path, {
        "at": _now(), "actor": "nextday_exec", "action": "toggle",
        "from": old, "to": enabled, "executor": config.get("executor"),
    })
    log(f"[toggle] enabled {old} -> {enabled}; 审计已追加 {audit_path}")
    return 0


def do_reset_breaker(args, breaker_path: Path, audit_path: Path) -> int:
    state = load_breaker(breaker_path)
    new_state = reset_breaker(state, args.date)
    atomic_write_json(breaker_path, new_state)
    append_audit(audit_path, {"at": _now(), "actor": "nextday_exec", "action": "reset_breaker",
                              "date": args.date})
    log(f"[breaker] 已人工解除(consecutive_failures=0, breaker_until=None)")
    return 0


def do_cancel_all(args, config, broker, audit_path: Path, *, dry_run: bool) -> int:
    if dry_run:
        n = len([e for e in broker.today_entrusts()]) if broker is not None else 0
        log(f"[cancel-all] DRY_RUN 将撤销 {n} 笔当日委托(零写入)")
        return 0
    if broker is None:
        raise ConfigError("cancel-all 需要可用的 broker")
    count = broker.cancel_all()
    append_audit(audit_path, {"at": _now(), "actor": "nextday_exec", "action": "cancel_all",
                              "count": count})
    log(f"[cancel-all] 已撤销 {count} 笔委托")
    return 0


# ---------------------------------------------------------------- 入口
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="次日买入自动执行器骨架(默认 MockBroker,干跑安全)")
    ap.add_argument("--stage", choices=("place", "confirm", "tail", "summary", "sell"))
    ap.add_argument("--date", default=datetime.date.today().strftime("%Y%m%d"), help="交易日 YYYYMMDD")
    ap.add_argument("--mock", action="store_true", help="强制 MockBroker(本批默认)")
    ap.add_argument("--dry-run", action="store_true", help="零写入,只打印 decision 日志")
    ap.add_argument("--prices-json", default=None, help="测试用行情 JSON(open/low/close/prev_close)")
    ap.add_argument("--executor", default=None, choices=("sim", "real"), help="执行器(sim 默认;real 本批 fail-closed)")
    ap.add_argument("--scenario", default=None,
                    help="MockBroker 演示场景名(仅演练/测试显式传入;生产 systemd 不传,"
                         "默认 None=真实行情模式,按标的动作时点实抓撮合,缺行情 fail-closed 不编价)")
    ap.add_argument("--scenario-file", default=None,
                    help="演练/测试用自定义场景 JSON(按真实历史日行情回放;生产不传)")
    ap.add_argument("--cancel-all", action="store_true", help="撤销当日全部委托")
    ap.add_argument("--toggle", choices=("on", "off"), help="切换 AUTO_EXEC 总开关")
    ap.add_argument("--reset-breaker", action="store_true", help="人工解除熔断")
    ap.add_argument("--config-path", default=str(DEFAULT_CONFIG_PATH))
    ap.add_argument("--breaker-path", default=str(DEFAULT_BREAKER_PATH))
    ap.add_argument("--audit-path", default=str(DEFAULT_AUDIT_PATH))
    ap.add_argument("--steps-path", default=str(DEFAULT_STEPS_PATH))
    ap.add_argument("--plan-path", default=str(DEFAULT_PLAN_PATH))
    ap.add_argument("--mock-state-path", default=None)
    ap.add_argument("--trade-dates-path", default=str(REPO / "data" / "trade_dates.txt"),
                    help="交易日历(熔断按交易日计;缺失回落自然日并告警)")
    ap.add_argument("--retry-interval-sec", type=float, default=30.0,
                    help="9:15 挂单失败重试间隔秒(测试传 0 免等待)")
    ap.add_argument("--sell-cutoff", default=None, metavar="YYYYMMDD",
                    help="卖出只处理 sell_date >= 该日的行为行;持久值在 auto_exec.json 的 "
                         "sell_cutoff,本参数仅供一次性覆盖(非法格式 exit 2)")
    ap.add_argument("--baseline-report", action="store_true",
                    help="只读盘点: 打印卖出行到期分布(过期 pending 数等),零写入,供启用前基线确认")
    ap.add_argument("--notify-dry-run", action="store_true",
                    help="执行告警走 notify.py --dry-run(打桩输出, 不真发)")
    ap.add_argument("--order-retry-attempts", type=int, default=3,
                    help="9:15 限价挂单最多尝试次数(PRD §6.6 L350:3 次)")
    return ap


def _baseline_report(steps_path: Path, today: str, cutoff: str | None = None) -> int:
    """只读盘点卖出行到期分布(启用前基线确认;零写入)。"""
    doc = load_doc(steps_path)
    sells = [st for st in doc.get("steps", [])
             if isinstance(st, dict) and str(st.get("action") or "") == "sell"]
    expired_open = []
    by_status: dict[str, int] = {}
    for st in sells:
        sell_date = str(st.get("sell_date") or st.get("date") or "")
        status = str(st.get("status") or "")
        by_status[status] = by_status.get(status, 0) + 1
        if sell_date and sell_date < str(today) and status in (
                "pending", "submitted", "partial", "partial_filled"):
            expired_open.append({"date": st.get("date"), "sell_date": sell_date,
                                 "etf_code": st.get("etf_code"), "status": status,
                                 "seq": st.get("seq")})
    etfs = sorted({str(x.get("etf_code")) for x in expired_open})
    remaining = [x for x in expired_open
                 if not cutoff or str(x.get("sell_date") or "") >= str(cutoff)]
    print(json.dumps({
        "steps_path": str(steps_path),
        "today": today,
        "sell_cutoff": cutoff,
        "sell_rows": len(sells),
        "sell_status": by_status,
        "expired_open_rows": len(expired_open),
        "expired_open_etfs": len(etfs),
        "expired_open_detail": expired_open,
        "expired_open_after_cutoff": len(remaining),
        "recommend": ("在 auto_exec.json 持久配置 \"sell_cutoff\": \"<启用日 YYYYMMDD>\""
                      "(每次 sell 都生效,不是启用日一次性参数)"
                      if expired_open and not cutoff else
                      "无历史过期行,可直接启用" if not expired_open else
                      f"sell_cutoff={cutoff} 已生效:仍有 {len(remaining)} 条过期行 ≥ cutoff,"
                      f"请人工核对是否真实持仓"),
    }, ensure_ascii=False, indent=1))
    return 0


def run(args: argparse.Namespace) -> int:
    config_path = Path(args.config_path)
    breaker_path = Path(args.breaker_path)
    audit_path = Path(args.audit_path)
    steps_path = Path(args.steps_path)
    plan_path = Path(args.plan_path)

    try:  # --date 非法 → fail-closed(否则熔断/幂等键会拿坏日期算)
        datetime.datetime.strptime(str(args.date), "%Y%m%d")
    except ValueError as exc:
        raise ConfigError(f"--date 非法(需 YYYYMMDD): {args.date!r}") from exc

    config = load_config(config_path)

    # R1: 卖出划断日 = 持久配置 sell_cutoff;命令行参数只作一次性覆盖(同样严格校验)。
    # 旧实现只在启用日命令行传 cutoff,次日漏传 → 历史卖出行被改写;现每次 sell 都生效。
    cli_cutoff = _normalize_cutoff(args.sell_cutoff, source="--sell-cutoff")
    args.sell_cutoff = cli_cutoff if cli_cutoff is not None else config.get("sell_cutoff")

    if args.toggle:
        return do_toggle(args, config, config_path, audit_path)
    if args.reset_breaker:
        return do_reset_breaker(args, breaker_path, audit_path)

    # --cancel-all 是人工安全动作,熔断期间也必须可用(不能被 breaker 拦)。
    if args.cancel_all:
        broker = build_broker(args, config) if not args.dry_run else None
        return do_cancel_all(args, config, broker, audit_path, dry_run=args.dry_run)

    breaker = load_breaker(breaker_path)
    if breaker_active(breaker, args.date):
        log(f"[decision] breaker=on until={breaker.get('breaker_until')} "
            f"(consecutive_failures={breaker.get('consecutive_failures')}) → exit 0,零 order")
        _alert(args, "breaker",
               detail=f"执行熔断生效 until={breaker.get('breaker_until')} "
                      f"consecutive_failures={breaker.get('consecutive_failures')}; "
                      f"需人工 --reset-breaker 恢复")
        return 0

    write = bool(config.get("enabled")) and not args.dry_run
    broker = None

    if getattr(args, "baseline_report", False):
        return _baseline_report(Path(args.steps_path), args.date, args.sell_cutoff)

    if not args.stage:
        raise ConfigError("需要 --stage 或 --cancel-all/--toggle/--reset-breaker")

    # R1 启用阻塞:写模式 sell 必须有持久 cutoff,否则历史卖出行会被「到期前漏跑也补执行」
    # 逻辑吞掉并改写(实测 34 行 → 25 failed/9 skipped)。缺配置一律 exit 2,不许静默放行。
    if args.stage == "sell" and write and not args.sell_cutoff:
        raise ConfigError(
            "sell 写模式缺少持久卖出划断日: 请在 auto_exec.json 配置 "
            '"sell_cutoff": "<启用日 YYYYMMDD>"(或一次性传 --sell-cutoff)。'
            "早于该日的历史卖出行永不执行/不改写。")

    if not config.get("enabled"):
        log("[decision] AUTO_EXEC enabled=false → 只打印将执行动作(零写入/零 order)")
    elif args.dry_run:
        log("[decision] --dry-run → 先算后打印(零写入)")

    # enabled=false / dry-run 不构建 broker:不读券商、不下单、不落 mock 状态,尽量零副作用。
    if write:
        broker = build_broker(args, config)

    # 批 3b ⑤: 写模式同一 steps 文件只允许一个执行器进程;抢不到锁 → exit 3(不交错写)。
    lock_ok, lock_handle = (sim_file_lock.try_acquire(steps_path) if write else (True, None))
    if not lock_ok:
        print(f"FAIL: 另一个执行器进程正在写 {steps_path}(锁 {steps_path}.lock); 本轮退出",
              file=sys.stderr)
        return 3
    try:
        doc = load_doc(steps_path)
        doc_snapshot = json.dumps(doc, ensure_ascii=False, sort_keys=True)
        plan = load_plan(plan_path)
        prices = load_prices(Path(args.prices_json) if args.prices_json else None)

        # 2026-12-23 假价根治: 写模式 + 生产模式(未显式传 --scenario/--scenario-file/
        # --prices-json)时,按标的动作时点实抓真实行情注入 broker.quote_map——
        # 风控昨收/撮合价全部锚定真实行情;MockBroker 不再落 scenarios.json 演示样例价。
        # 拉取失败逐标的告警(如实透出不编价):缺行情标的由 broker fail-closed(market_data_missing)。
        if write and broker is not None and args.scenario is None \
                and not getattr(args, "scenario_file", None) and not args.prices_json:
            codes = _quote_codes(doc, plan, str(args.date))
            if codes:
                quotes, quote_errors = fetch_realtime_quotes(codes, str(args.date))
                for code, err in quote_errors.items():
                    log(f"[decision] warn: {code} 真实行情拉取失败({err})→ 该标的缺行情将不成交/风控不判,不编价")
                if quotes:
                    log(f"[decision] 实时行情注入: {sorted(quotes)} quote_map={len(quotes)} 标的")
                    attach_real_quotes(broker, quotes)

        try:
            if args.stage == "place":
                code = stage_place(args, config, args.date, doc, plan, broker, prices, write=write)
            elif args.stage == "confirm":
                code = stage_confirm(args, config, args.date, doc, plan, broker, prices, write=write)
            elif args.stage == "tail":
                code = stage_tail(args, config, args.date, doc, plan, broker, prices, write=write)
            elif args.stage == "summary":
                trading_days = load_trading_days(Path(args.trade_dates_path))
                code = stage_summary(args, config, args.date, doc, plan, broker, prices, write=write,
                                     breaker=breaker, breaker_path=breaker_path,
                                     trading_days=trading_days)
            else:
                code = stage_sell(args, config, args.date, doc, plan, broker, prices, write=write)
        except StateTransitionError as exc:
            log(f"[warn] 状态流转失败(不静默): {exc}")
            return 1

        if write and json.dumps(doc, ensure_ascii=False, sort_keys=True) != doc_snapshot:
            try:
                save_doc(steps_path, doc)
            except OSError as exc:  # 磁盘写失败必须响亮(不许静默丢状态)
                print(f"FAIL: steps 落盘失败 {steps_path}: {exc}", file=sys.stderr)
                return 1
        return code
    finally:
        sim_file_lock.release(lock_handle)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except ConfigError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # BrokerError 等:响亮退出,不假装成功
        print(f"FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())