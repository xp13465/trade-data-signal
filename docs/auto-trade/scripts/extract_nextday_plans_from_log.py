#!/usr/bin/env python3
"""extract_nextday_plans_from_log.py —— 从 nextday_plan_launchd 日志提取历史每日真实计划(2026-12-09)。

用途(任务 /tmp/task-autoexec-replay-alerts-20261209.md B.1):
    nextday_plan.json 未入 git(每日 22:30 覆盖落盘,无历史版本),但 launchd 日志主链段
    逐行打印了当日最终计划明细(etf_code/etf_name/prev_close/amount/signal/track_score/buy_date)
    与 auto_trade_steps 追加行为链的 sell_date。本脚本只读解析,产出「非空 buy_date → 真实计划」
    供 exec_replay_hist.py 回放,避免用生成器重演近似漂移(注释见 nextday_plan_generator.py
    「协调者钉 2026-09-23」:重演修不了当时在但冻结分晚到的漂移,日志才是权威)。

红线:
    - 只读日志,不写任何生产路径;输出落 --out(默认 /tmp)。
    - 只采信主链段;「[回填YYYYMMDD]」段=重演近似,整段跳过(与 _load_authoritative_log 同规则)。
    - 同一 buy_date 多次运行(如 2026-09-17 先空后重跑非空):非空明细后到为准,取最后一次。

用法::

    python3 docs/auto-trade/scripts/extract_nextday_plans_from_log.py \
        --log /home/ubuntu/code/trade-data/data/logs/nextday_plan_launchd.log \
        --out /tmp/autoexec-replay-input.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import OrderedDict
from pathlib import Path

# 主链计划明细行: [nextday_plan]   159880 有色ETF鹏华 prev_close=0.928 amount=10000 signal=buy_aux track_score=77.3 buy_date=20260916
DETAIL_RE = re.compile(
    r"nextday_plan\]\s+(\d{6})\s+(\S+)\s+prev_close=([0-9.]+)\s+amount=(\d+)\s+"
    r"signal=(\S+)\s+track_score=(-?[0-9.]+)\s+buy_date=(\d{8})")
# 行为链追加行(权威 sell_date): [nextday_plan] auto_trade_steps 追加完整行为链 159219 深证100ETF融通 buy_date=20260917 sell_date=20261008 seq1/2/3/5
SELLDATE_RE = re.compile(
    r"auto_trade_steps 追加完整行为链 (\d{6})\s+\S+\s+buy_date=(\d{8})\s+sell_date=(\d{8})")
# notify 标题行: [nextday_plan] notify: 明日买入计划 20261208(空) / 明日买入计划 20260917
NOTIFY_RE = re.compile(r"notify: 明日买入计划 (\d{8})(\(空\))?")


def parse_log(log_path: Path) -> dict:
    """返回 {buy_date: {plan 字段..., sell_date}}(主链、非空、每 buy_date 取最后一次)。"""
    plans: "OrderedDict[str, dict]" = OrderedDict()
    sells: dict[str, str] = {}
    notify_nonempty: set[str] = set()
    notify_all: set[str] = set()
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "[回填" in line:
            continue  # 回填段=重演近似,非权威,整段跳过
        m = NOTIFY_RE.search(line)
        if m:
            notify_all.add(m.group(1))
            if not m.group(2):
                notify_nonempty.add(m.group(1))
            continue
        m = SELLDATE_RE.search(line)
        if m:
            sells[m.group(2)] = m.group(3)  # buy_date -> sell_date(后到覆盖=最终态)
            continue
        m = DETAIL_RE.search(line)
        if m:
            buy_date = m.group(7)
            plans[buy_date] = {
                "buy_date": buy_date,
                "etf_code": m.group(1),
                "etf_name": m.group(2),
                "prev_close": float(m.group(3)),
                "amount": int(m.group(4)),
                "signal": m.group(5),
                "track_score": float(m.group(6)),
            }
    for buy_date, p in plans.items():
        # 无行为链 sell_date 行时留空串: 回放器 exec_replay_hist.py 会按交易日历 T+10 兜底补算
        p["sell_date"] = sells.get(buy_date, "")
    return {"plans": plans, "notify_nonempty": notify_nonempty, "notify_all": notify_all}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="从 launchd 日志提取历史每日真实买入计划(只读)")
    ap.add_argument("--log", required=True, help="nextday_plan_launchd.log 路径")
    ap.add_argument("--out", default="/tmp/autoexec-replay-input.json", help="输出 JSON 路径")
    args = ap.parse_args(argv)

    log_path = Path(args.log)
    if not log_path.exists():
        print(f"FAIL: 日志不存在: {log_path}", file=sys.stderr)
        return 2
    parsed = parse_log(log_path)
    plans = parsed["plans"]
    notify_nonempty = parsed["notify_nonempty"]

    # 对账三口径:①notify 非空标题日 ②日志非空明细日 ③交集
    detail_days = set(plans)
    only_notify = sorted(notify_nonempty - detail_days)
    only_detail = sorted(detail_days - notify_nonempty)
    days = sorted(plans)  # 以明细为准(明细含 plan 回放所需全部字段)

    out = {
        "source_log": str(log_path),
        "method": "主链段计划明细行解析([回填*] 段跳过;同 buy_date 取最后一次)",
        "notify_unique_days": len(parsed["notify_all"]),
        "notify_nonempty_days": len(notify_nonempty),
        "detail_days": len(days),
        "reconcile": {
            "notify_nonempty_without_detail": only_notify,
            "detail_without_notify_nonempty": only_detail,
        },
        "plans": [plans[d] for d in days],
    }
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[done] 唯一 notify 日={out['notify_unique_days']} 非空={out['notify_nonempty_days']} "
          f"明细日={out['detail_days']} -> {args.out}")
    print(f"       对账: 非空标题无明细={only_notify or '无'}; 明细无非空标题={only_detail or '无'}")
    missing_sell = [p["buy_date"] for p in out["plans"] if not p["sell_date"]]
    if missing_sell:
        print(f"[warn] 以下 buy_date 日志无 sell_date 行(回放侧 exec_replay_hist.py "
              f"将按交易日历 T+10 兜底补算,见其 sell_date 兜底 notes): {missing_sell}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
