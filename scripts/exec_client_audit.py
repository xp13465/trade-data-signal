#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""exec_client_audit.py — 客户端对接审计日志(2026-12-05 仿真保真度根治, 任务 STEP 6)。

模拟/真实客户端下单全生命周期的 append-only JSONL 审计日志:
  intent → place → submit → ack → partial/fill/cancel/reject/error

硬约束(见 docs/auto-trade/client-integration-log-spec.md):
- **append-only**: 只追加, 永不删改已有行(对账/追责的唯一事实链);
- **脱敏**: token 全量剔除、资金账号只留后 4 位(复用 broker.io_log 的脱敏器);
- **原子写 + fsync**: 每条事件 flush+fsync 后才返回(进程崩溃不留半行);
- **失败不吞**: 写失败抛 OSError 由调用方决定(绝不静默丢审计事件);
- **幂等键**: audit_id = sha256(order_id + client_order_id + event + ts + payload 摘要);
  相同 (order_id, client_order_id, event, payload) 且同秒重放 → 跳过不重复写;
- **bar 快照 + feasibility_status 必须随 fill 事件落**(2026-12-05 校准: 审计日志要带
  bar 快照与可行性状态, 与账本 bar_snapshot 事件同构, 供独立对账)。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from broker import io_log  # noqa: E402

# 合法事件类型(订单生命周期)
AUDIT_EVENTS = ("intent", "place", "submit", "ack", "partial", "fill",
                "cancel", "reject", "error")
# fill/partial 事件的必填字段(bar 快照 + 可行性, 2026-12-05 校准)
FILL_REQUIRED_KEYS = ("bar", "price_source", "feasibility_status")

_ACCOUNT_RE = re.compile(r"[0-9]{7,}")


def mask_account(value: Any) -> Any:
    """资金账号只留后 4 位(7 位以上数字串)。"""
    if not isinstance(value, str):
        return value
    return _ACCOUNT_RE.sub(lambda m: ("*" * max(len(m.group()) - 4, 0)
                                      + m.group()[-4:]), value)


def redact_payload(payload: Any, secrets: list[str] | None = None) -> Any:
    """递归脱敏: secrets 串剔除 + 数字账号串 mask 后 4 位。"""
    text_secrets = [s for s in (secrets or []) if s]

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: ("[REDACTED]" if any(s in str(k).lower() for s in
                                             ("token", "password", "secret"))
                        else _walk(v)) for k, v in node.items()}
        if isinstance(node, list):
            return [_walk(x) for x in node]
        if isinstance(node, str):
            out = io_log.redact_text(node, text_secrets) if text_secrets else node
            return mask_account(out)
        return node

    return _walk(payload)


class ClientAuditLog:
    """append-only JSONL 审计日志写入器(原子写 + fsync + 幂等键)。"""

    def __init__(self, path: str | Path, secrets: list[str] | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._secrets = [s for s in (secrets or []) if s]

    # ---- 幂等键 ----
    @staticmethod
    def audit_id(order_id: str, client_order_id: str | None, event: str,
                 ts: str, payload_digest: str) -> str:
        raw = "|".join([str(order_id or ""), str(client_order_id or ""),
                        str(event or ""), str(ts or ""), str(payload_digest or "")])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def payload_digest(payload: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False,
                                         sort_keys=True).encode("utf-8")).hexdigest()

    def _read_audit_ids(self) -> set[str]:
        ids: set[str] = set()
        if not self.path.exists():
            return ids
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("audit_id"):
                        ids.add(str(row["audit_id"]))
                except ValueError:
                    continue   # 历史坏行不阻断追加(append-only, 不修不改)
        return ids

    def append(self, *, order_id: str, event: str, client_order_id: str | None = None,
               trace_id: str | None = None, side: str | None = None,
               etf_code: str | None = None, qty: float | None = None,
               price: float | None = None, latency_ms: float | None = None,
               status: str | None = None, request: Any = None, response: Any = None,
               bar: dict | None = None, price_source: str | None = None,
               feasibility_status: str | None = None,
               execution_mode: str | None = None, note: str | None = None,
               ts: str | None = None) -> dict[str, Any]:
        """追加一条审计事件(重复事件幂等跳过, 返回写入的行或 {"skipped": True, ...})。"""
        if event not in AUDIT_EVENTS:
            raise ValueError(f"非法审计事件 {event!r}; 合法值: {AUDIT_EVENTS}")
        if not order_id:
            raise ValueError("order_id 必填(审计行必须可归属到订单)")
        if event in ("fill", "partial"):
            missing = [k for k in FILL_REQUIRED_KEYS
                       if not {"bar": bar, "price_source": price_source,
                               "feasibility_status": feasibility_status}.get(k)]
            if missing:
                raise ValueError(f"{event} 审计事件缺必填字段: {missing}"
                                 "(bar 快照 + 价格源 + 可行性状态, 2026-12-05 校准)")
        from datetime import datetime
        ts = ts or datetime.now().astimezone().isoformat(timespec="milliseconds")
        payload = {
            "side": side, "etf_code": etf_code, "qty": qty, "price": price,
            "latency_ms": latency_ms, "status": status,
            "request": redact_payload(request, self._secrets) if request is not None else None,
            "response": redact_payload(response, self._secrets) if response is not None else None,
            "bar": bar, "price_source": price_source,
            "feasibility_status": feasibility_status,
            "execution_mode": execution_mode, "note": note,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        audit_id = self.audit_id(order_id, client_order_id, event, ts,
                                 self.payload_digest(payload))
        row = {"audit_id": audit_id, "ts": ts, "order_id": order_id,
               "client_order_id": client_order_id, "trace_id": trace_id,
               "event": event, **payload}
        if audit_id in self._read_audit_ids():
            return {"skipped": True, "audit_id": audit_id, "reason": "duplicate"}
        line = json.dumps(row, ensure_ascii=False, sort_keys=True)
        # 原子追加 + fsync: open(a) 在 POSIX 上单行 write+O_APPEND 即原子;
        # fsync 保证崩溃后不丢(失败抛 OSError, 绝不静默吞)。
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        return row

    def tail(self, n: int = 10) -> list[dict[str, Any]]:
        """读最后 n 条(自测/对账用; 不修改文件)。"""
        if not self.path.exists():
            return []
        rows: list[dict[str, Any]] = []
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        return rows[-n:]


def main(argv: list[str] | None = None) -> int:
    """CLI 自测: python3 scripts/exec_client_audit.py --self-test [--tmp-dir /tmp]

    只写 /tmp 零外网: 校验 schema 必填/脱敏/幂等键/append-only(供 CI 与人工复跑)。
    """
    import argparse
    import tempfile
    ap = argparse.ArgumentParser(description="客户端对接审计日志写入器")
    ap.add_argument("--self-test", action="store_true",
                    help="本地自测(只写临时目录, 零外网)")
    ap.add_argument("--tmp-dir", default=None, help="自测临时目录(缺省系统临时)")
    args = ap.parse_args(argv)
    if not args.self_test:
        ap.error("当前只提供 --self-test(生产写入由 sim_trade_trigger/执行器调用)")
    tmp = Path(args.tmp_dir or tempfile.mkdtemp(prefix="exec-audit-selftest-"))
    ok = True

    def check(name: str, cond: bool, detail: str = ""):
        nonlocal ok
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" {detail}" if detail else ""))
        ok = ok and cond

    log = ClientAuditLog(tmp / "audit.jsonl", secrets=["SECRET-TOKEN-XYZ"])
    bar = {"time": "09:50", "open": 0.615, "high": 0.617, "low": 0.613,
           "close": 0.617, "volume": 384100, "interval": "5min"}
    r1 = log.append(order_id="ord-1", event="intent", client_order_id="coid-1",
                    side="buy", etf_code="159103", qty=16200, execution_mode="quote_at_action",
                    request={"token": "SECRET-TOKEN-XYZ", "account": "12345678",
                             "action": "market_buy"})
    check("intent 写入", r1.get("event") == "intent")
    check("intent 脱敏 token", "SECRET-TOKEN-XYZ" not in json.dumps(r1))
    check("intent 脱敏账号(后4位)", "12345678" not in json.dumps(r1) and "5678" in json.dumps(r1))
    r2 = log.append(order_id="ord-1", event="fill", client_order_id="coid-1", side="buy",
                    etf_code="159103", qty=16200, price=0.617, status="filled",
                    latency_ms=12.5, bar=bar, price_source="bars_json",
                    feasibility_status="ok", execution_mode="quote_at_action",
                    response={"filled_price": 0.617, "account": "12345678"})
    check("fill 带 bar 快照+feasibility", r2.get("bar") == bar
          and r2.get("feasibility_status") == "ok" and r2.get("price_source") == "bars_json")
    check("fill 脱敏 response 账号", "12345678" not in json.dumps(r2))
    # 幂等: 同 ts 同 payload 重放 → skip
    r3 = log.append(order_id="ord-1", event="fill", client_order_id="coid-1", side="buy",
                    etf_code="159103", qty=16200, price=0.617, status="filled",
                    latency_ms=12.5, bar=bar, price_source="bars_json",
                    feasibility_status="ok", execution_mode="quote_at_action",
                    response={"filled_price": 0.617, "account": "12345678"},
                    ts=r2["ts"])
    check("幂等键去重", r3.get("skipped") is True)
    # 不同 payload → 不去重
    r4 = log.append(order_id="ord-1", event="error", client_order_id="coid-2",
                    note="客户端超时", status="error")
    check("error 事件写入", r4.get("event") == "error")
    # schema 校验: fill 缺 bar → 拒绝
    try:
        log.append(order_id="ord-2", event="fill", side="buy", qty=100, price=1.0,
                   price_source="bars_json", feasibility_status="ok", bar=None)
        check("fill 缺 bar 快照必须拒绝", False)
    except ValueError as exc:
        check("fill 缺 bar 快照必须拒绝", "bar" in str(exc))
    # 非法事件
    try:
        log.append(order_id="ord-2", event="hack", qty=100)
        check("非法事件必须拒绝", False)
    except ValueError:
        check("非法事件必须拒绝", True)
    rows = log.tail(10)
    check("append-only 行数=3(intent+fill+error)", len(rows) == 3, f"n={len(rows)}")
    check("文件存在且逐行可解析", (tmp / "audit.jsonl").exists()
          and all(isinstance(r, dict) for r in rows))
    print("SELF-TEST", "PASS" if ok else "FAIL", f"(tmp={tmp})")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
