#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sell_due_reminder.py — D+10 到期卖出提醒(批 3b G11b;Phase1 人工确认)。

每日 14:50 前(建议 14:50)扫两个来源,合并出「今日到期卖出」的 ETF:
  ① ``sim_trade.db`` 的 ``v_sim_trade_position``: ``sell_due_date == today`` 且 ``closed=0``;
  ② ``static-site/data/auto_trade_steps.json``: 卖出行为行 ``sell_date == today`` 且状态未落定
     (pending/submitted/partial/partial_filled;人工确认后可经 nextday_exec_manual 写 done)。
命中即发一条提醒(notify.py ``--severe`` + dedup key ``sell_due_{date}_{etf}`` 24h 去重);
无到期 → 0 条、exit 0。

业务结果直达(#430,与 day_unfilled 同款): 本提醒属「今日该卖哪些」的当日动作业务结果,
经 ``exec_alerts.send_custom(..., bypass_switch=True)`` 直达 notify.py 主通道,**不受**
``EXEC_ALERTS_ENABLED`` 开关约束——云上 ``trade-sell-due-reminder.service`` 实测置 0 时旧实现
按开关静默跳过(12-23 到期 1 只 159059 变成哑告警)。要静音本提醒 = 停
``trade-sell-due-reminder.timer``,而非关开关。测试/演练/历史日期重跑加 ``--notify-dry-run``
走 notify.py dry-run(打桩输出, 不写 dedup、不发邮件/飞书),其优先级高于直达。

四元组(#264 包3 件F;登记 docs/ops/alert-checker-registry-20261015.md):
- 默认 tier: critical(``--severe``)
- dedup window: 86400 秒(``sell_due_{date}_{etf}`` 24h)
- 聚合域: ``exec``(自动交易执行/到期提醒链)
- 首报策略: 首报必达(每个到期 ETF 一条;同日同标的重复检查被 dedup 抑制)

用法::

    python3 scripts/check_sell_due_reminder.py --date 20261207 --notify-dry-run
    python3 scripts/check_sell_due_reminder.py   # 生产 timer 用(业务结果直达,不受开关约束)
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date as _date
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import exec_alerts  # noqa: E402

try:  # 与其它 scripts 一致: 数据根由 pick_repo 决定(REPO 环境变量优先)
    from pick_repo import data_root  # noqa: E402

    REPO = data_root()
except Exception:  # pragma: no cover - 独立运行兜底
    REPO = Path(__file__).resolve().parents[1]

DEFAULT_DB = REPO / "data" / "sim_trade.db"
DEFAULT_STEPS = REPO / "static-site" / "data" / "auto_trade_steps.json"
SELL_OPEN_STATUSES = ("pending", "submitted", "partial", "partial_filled")


def _from_ledger(db_path: Path, day: str) -> list[dict]:
    if not Path(db_path).exists():
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        # buy_fill_id IS NOT NULL: 只提醒「真的买到了」的持仓。被「同 ETF 不重复建仓」守卫
        # (skipped/duplicate_position)跳过的信号也有 signal 行/sell_due_date,但从无买入,
        # 不是可卖持仓;漏此过滤会在到期日把「从没买到的信号」当持仓催卖(#451 审查 P1)。
        rows = con.execute(
            "SELECT etf_code, etf_name, signal_date, sell_due_date, buy_shares_real "
            "FROM v_sim_trade_position WHERE sell_due_date=? AND closed=0"
            " AND buy_fill_id IS NOT NULL ORDER BY etf_code",
            (day,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def _unfilled_due_codes(db_path: Path, day: str) -> set[str]:
    """到期日 D 有 signal 但从未买入(buy_fill_id IS NULL)的标的集合。

    steps 来源的卖出行在买入前一天 22:30 就写好,当时不知道次日会被 duplicate_position
    跳过(实盘链同现象,见 docs/auto-trade/autoexec-replay-20261209.md:53-55);只给账本
    查询加 buy_fill_id 过滤不够,还要用本集合把 steps 里「无真实买入」的卖出行交叉排除。
    """
    if not Path(db_path).exists():
        return set()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT DISTINCT etf_code FROM v_sim_trade_position"
            " WHERE sell_due_date=? AND closed=0 AND buy_fill_id IS NULL",
            (day,)).fetchall()
        return {str(r[0]) for r in rows if r[0]}
    except sqlite3.Error:
        return set()
    finally:
        con.close()


def _from_steps(steps_path: Path, day: str) -> list[dict]:
    path = Path(steps_path)
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for st in doc.get("steps", []) if isinstance(doc, dict) else []:
        if not isinstance(st, dict) or str(st.get("action") or "") != "sell":
            continue
        sell_date = str(st.get("sell_date") or st.get("date") or "")
        status = str(st.get("status") or "")
        if sell_date != str(day) or status not in SELL_OPEN_STATUSES:
            continue
        out.append({"etf_code": st.get("etf_code"), "etf_name": st.get("etf_name"),
                    "signal_date": st.get("date"), "sell_due_date": sell_date,
                    "status": status})
    return out


def collect_due(db_path: Path, steps_path: Path, day: str) -> list[dict]:
    """合并账本 + 步骤表,按 etf 去重(账本为主,步骤表补状态)。

    steps 的卖出行可能对应「从未买入 / 被 duplicate_position 跳过」的信号(卖出行在买入前
    一天就写死,不知道次日会被跳)。对这类标的,仅当账本确有该标的的真实持仓时才保留 steps
    行;否则交叉排除,避免到期日把「没买到的信号」当持仓催卖(#451 审查 P1)。
    """
    merged: dict[str, dict] = {}
    for row in _from_ledger(db_path, day):
        merged[str(row.get("etf_code"))] = row
    real_codes = set(merged)  # 账本口径=真买到(buy_fill_id 非空)
    unfilled = _unfilled_due_codes(db_path, day) - real_codes
    for row in _from_steps(steps_path, day):
        code = str(row.get("etf_code") or "")
        if code in unfilled:
            continue
        merged.setdefault(code, row)
    return [merged[k] for k in sorted(merged) if k]


def build_message(day: str, rows: list[dict]) -> tuple[str, str]:
    etfs = ", ".join(f"{r.get('etf_code')}({r.get('etf_name') or ''})" for r in rows)
    subject = f"[提醒] 模拟交易今日到期卖出 {day} 共 {len(rows)} 只"
    lines = [
        "今日到 A 模式 D+10 卖出日,以下持仓待卖出/人工确认:",
        "",
    ]
    for r in rows:
        lines.append(
            f"- {r.get('etf_code')} {r.get('etf_name') or ''} "
            f"(信号日 {r.get('signal_date')}, 到期 {r.get('sell_due_date')}"
            + (f", 状态 {r.get('status')}" if r.get("status") else "") + ")")
    lines += [
        "",
        "处置: 人工确认成交后执行 "
        "python3 docs/auto-trade/scripts/nextday_exec_manual.py --status <date> 5 done",
        "或由执行器 sell 阶段回写;同标的本日重复检查不再重复提醒(24h dedup)。",
    ]
    return subject, "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="D+10 到期卖出提醒(业务结果直达,不受 EXEC_ALERTS_ENABLED 约束;--notify-dry-run 打桩)")
    ap.add_argument("--date", default=_date.today().strftime("%Y%m%d"), help="业务日 YYYYMMDD")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--steps-path", default=str(DEFAULT_STEPS))
    ap.add_argument("--notify-dry-run", action="store_true",
                    help="走 notify.py --dry-run(打桩输出,不真发)")
    args = ap.parse_args(argv)

    rows = collect_due(Path(args.db), Path(args.steps_path), args.date)
    summary = {"date": args.date, "due": len(rows), "etfs": [r.get("etf_code") for r in rows],
               "alerts": []}
    if rows:
        subject, body = build_message(args.date, rows)
        for r in rows:
            key = f"sell_due_{args.date}_{r.get('etf_code')}"
            res = exec_alerts.send_custom(subject=subject, body=body, dedup_key=key,
                                          dry_run=args.notify_dry_run, bypass_switch=True)
            summary["alerts"].append(res)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())