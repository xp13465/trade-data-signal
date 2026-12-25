# -*- coding: utf-8 -*-
"""exec_alerts.py — 自动/模拟执行链路告警(批 3b G11)。

统一走 ``scripts/notify.py --severe``,不在本模块自建发送通道。8 类事件:
``order_failed``(挂单失败) / ``tail_failed``(尾盘兜底失败) / ``breaker``(熔断) /
``insufficient_funds``(资金不足) / ``reconcile_mismatch``(对账不一致) /
``price_unavailable``(实时价失败) / ``compliance_stop``(合规撤单率超限停买) /
``day_unfilled``(当日买入计划零成交/未全部成交,#426 P2-2)。

四元组声明(#264 包3 件F强约束;登记见 docs/ops/alert-checker-registry-20261015.md):
- **默认 tier**: critical(``--severe``,立即外发)。
- **dedup window**: 86400 秒(24h),交给 notify.py ``--dedup-key/--dedup-window`` 落
  ``data/notify_dedup.json``;同一事件+日期+标的 24h 内只报一次。
- **聚合域**: ``exec``(自动交易执行链;建议域表待 264b 对齐时归入 ``plan`` 或独立 ``exec``)。
- **首报策略**: 首报必达(新 key 直发;后续同 key 由 24h 窗抑制,恢复后再次异常重新计窗)。

安全约定(本批红线): **默认不真发**——调用方必须显式 ``EXEC_ALERTS_ENABLED=1``(或测试
加 ``--notify-dry-run``)才触达 notify.py;否则只打一条 ``[alert][off]`` 日志。测试可
monkeypatch ``subprocess.run`` 或直接断言 ``build_command()`` 的参数(含 dedup key/窗口)。

**例外——业务结果告警必须直达(不走开关,调用方显式 ``bypass_switch=True``)**:bypass 不是补
开关缺失,而是把「用户按日需要动作的业务结果」定为**直达**的显式例外——即便将来有人关掉
exec_alerts 总开关、或换环境未设,这类业务结果告警仍必须送达。目前有两处:

- ``day_unfilled``(#426,当``trade-nextday-exec`` 15:05 summary「当日有买入计划但未全部成交」
  时触发;云上 ``trade-nextday-exec@summary.service`` 现置 ``EXEC_ALERTS_ENABLED=1``)。四元组:
  critical / 86400(键 ``exec_day_unfilled_{date}_all``,每日一封) / ``exec`` / 首报必达。
  **真正静音本条**:停 ``trade-nextday-exec@summary.timer`` 或把 ``data/auto_exec.json`` 的
  ``enabled`` 置 false(关 AUTO_EXEC → summary 非写模式不发;盘中关窗口同样静音);不要指望
  ``EXEC_ALERTS_ENABLED=0`` 能静掉它。
- ``sell_due``(到期卖出提醒,`check_sell_due_reminder.py` 每日 14:50 触发;经 ``send_custom``
  带 ``bypass_switch=True`` 直达)。云上 ``trade-sell-due-reminder.service`` 实测置
  ``EXEC_ALERTS_ENABLED=0``(#430 核实体:12-23 到期 1 只 159059,旧实现按开关静默跳过 =
  哑告警)。该提醒属「今日该卖哪些」的业务结果,与 day_unfilled 同款直达;keys
  ``sell_due_{date}_{etf}`` / 86400。**真正静音本条**:停 ``trade-sell-due-reminder.timer``;
  ``EXEC_ALERTS_ENABLED=0`` 不再能静掉它。

``--notify-dry-run``(``dry_run=True``)对以上例外**依旧优先生效**——演练/测试/历史日期重跑不真发。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Mapping

SCRIPTS_DIR = Path(__file__).resolve().parent
NOTIFY_PY = SCRIPTS_DIR / "notify.py"

DEDUP_WINDOW_SEC = 86400
ALERT_DOMAIN = "exec"

# kind -> (中文标题, 页面/日志用)
ALERT_EVENTS: dict[str, str] = {
    "order_failed": "挂单失败",
    "tail_failed": "尾盘兜底失败",
    "breaker": "执行熔断",
    "insufficient_funds": "委托资金不足",
    "reconcile_mismatch": "执行对账不一致",
    "price_unavailable": "模拟交易实时价失败",
    "compliance_stop": "合规撤单率超限停买",
    "day_unfilled": "当日买入未成交",
}


def dedup_key(kind: str, business_date: str, etf: str | None = None) -> str:
    """24h 去重键 = ``exec_{kind}_{date}_{etf|all}``(事件+日期+标的,跨进程稳定)。"""
    if kind not in ALERT_EVENTS:
        raise ValueError(f"未知告警事件: {kind!r}")
    return f"exec_{kind}_{business_date}_{etf or 'all'}"


def build_message(kind: str, *, date: str, etf: str | None = None,
                  detail: str = "") -> tuple[str, str]:
    """返回 (subject, body)。正文只放事实,不发敏感凭据。"""
    title = ALERT_EVENTS[kind]
    where = date + (f" / {etf}" if etf else "")
    subject = f"[告警] 自动交易 {title} {where}"
    lines = [
        f"事件: {title}({kind})",
        f"业务日: {date}",
        f"标的: {etf or '全部'}",
        f"聚合域: {ALERT_DOMAIN}",
        "",
        detail.strip() or "(无附加明细)",
        "",
        "处置: 核查 sim_trade_trigger / auto_trade_steps 与券商回报;本告警 24h 内同键不重复。",
    ]
    return subject, "\n".join(lines)


def build_command(
    kind: str,
    *,
    date: str,
    etf: str | None = None,
    detail: str = "",
    dry_run: bool = False,
    notify_py: str | Path | None = None,
    python: str | None = None,
) -> list[str]:
    """构造 notify.py 命令行(notify.py --severe + 24h dedup;dry_run 由调用方决定)。"""
    subject, body = build_message(kind, date=date, etf=etf, detail=detail)
    argv = [
        python or sys.executable,
        str(notify_py or NOTIFY_PY),
        subject,
        body,
        "--severe",
        "--dedup-key", dedup_key(kind, date, etf),
        "--dedup-window", str(DEDUP_WINDOW_SEC),
    ]
    if dry_run:
        argv.append("--dry-run")
    return argv


def send_event(
    kind: str,
    *,
    date: str,
    etf: str | None = None,
    detail: str = "",
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    timeout: int = 30,
    bypass_switch: bool = False,
) -> dict:
    """发送一条执行告警;**永不抛异常**(告警失败不能阻断交易主链)。

    返回 ``{"kind","dedup_key","dry_run","rc","skipped"}``;``skipped=True`` 表示按开关
    未触达 notify.py(EXEC_ALERTS_ENABLED 未开且非 dry-run)。

    ``bypass_switch=True`` 仅用于业务结果告警 ``day_unfilled``(#426):忽略
    EXEC_ALERTS_ENABLED 开关直接走 notify.py 主通道,作为「业务结果直达」的显式例外
    ——防未来开关变化/换环境未设时成为哑告警;云上 summary 现置 ``EXEC_ALERTS_ENABLED=1``。
    ``dry_run`` 仍优先生效(--notify-dry-run/演练不真发)。
    """
    source = os.environ if env is None else env
    key = dedup_key(kind, date, etf)
    enabled = str(source.get("EXEC_ALERTS_ENABLED") or "") == "1"
    if not enabled and not dry_run and not bypass_switch:
        print(f"[alert][off] {key}: EXEC_ALERTS_ENABLED!=1,未发送(本批默认关闭真实通知)",
              file=sys.stderr)
        return {"kind": kind, "dedup_key": key, "dry_run": False, "rc": None, "skipped": True}
    argv = build_command(kind, date=date, etf=etf, detail=detail, dry_run=dry_run)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[alert] {key} 调用 notify.py 失败(不阻断主链): {exc}", file=sys.stderr)
        return {"kind": kind, "dedup_key": key, "dry_run": dry_run, "rc": None,
                "skipped": False, "error": f"{type(exc).__name__}: {exc}"}
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)
    return {"kind": kind, "dedup_key": key, "dry_run": dry_run,
            "rc": proc.returncode, "skipped": False}


def send_custom(
    *,
    subject: str,
    body: str,
    dedup_key: str,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    timeout: int = 30,
    bypass_switch: bool = False,
) -> dict:
    """发一条自定义告警(同一档 --severe + 24h dedup),供到期卖出提醒等复用。

    与 ``send_event`` 同安全门:默认不真发,``EXEC_ALERTS_ENABLED=1`` 或 dry_run 才触达。

    ``bypass_switch=True`` 仅用于业务结果直达告警(到期卖出提醒 ``sell_due``,#430):忽略
    ``EXEC_ALERTS_ENABLED`` 开关直接走 notify.py 主通道,与 ``day_unfilled`` 同款显式例外
    ——防未来开关变化/换环境未设(云上现为 0)时成为哑告警。``dry_run`` 仍优先生效。
    """
    source = os.environ if env is None else env
    enabled = str(source.get("EXEC_ALERTS_ENABLED") or "") == "1"
    if not enabled and not dry_run and not bypass_switch:
        print(f"[alert][off] {dedup_key}: EXEC_ALERTS_ENABLED!=1,未发送(本批默认关闭真实通知)",
              file=sys.stderr)
        return {"dedup_key": dedup_key, "dry_run": False, "rc": None, "skipped": True}
    argv = [
        sys.executable, str(NOTIFY_PY), subject, body, "--severe",
        "--dedup-key", dedup_key, "--dedup-window", str(DEDUP_WINDOW_SEC),
    ]
    if dry_run:
        argv.append("--dry-run")
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[alert] {dedup_key} 调用 notify.py 失败(不阻断主链): {exc}", file=sys.stderr)
        return {"dedup_key": dedup_key, "dry_run": dry_run, "rc": None,
                "skipped": False, "error": f"{type(exc).__name__}: {exc}"}
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)
    return {"dedup_key": dedup_key, "dry_run": dry_run, "rc": proc.returncode, "skipped": False}


def summarize(result: Mapping) -> str:
    """一行摘要(写进 stats/日志,便于验收「打桩输出 N 条」)。"""
    return json.dumps({k: result.get(k) for k in ("kind", "dedup_key", "dry_run", "rc", "skipped")},
                      ensure_ascii=False, sort_keys=True)