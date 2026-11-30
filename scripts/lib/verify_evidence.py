"""verify_backup 证据层判定(C4 sidecar: benefit_restore.py 输出 JSON)。

背景(2026-11-30 体检 b.md P2-2):`benefit_restore.py` 在「未配置 capture manifest」时输出
`{"status":"unknown","restore_status":"not_verified","reason":"capture_manifest_unconfigured"}`,
但进程退出码仍为 0 ⇒ verify_backup 日志写「✓ 通过」而证据层实为「未证」。这是
「校验通过但证据未知」的语义缝:日志口头通过与机器可核通过不是一回事。

本模块只做判定,不发通知、不改 verify 退出码(backup 链契约不动):
  ok        = restore_status == "validated"(隔离恢复逐字节校验通过;整链 status 按设计仍
              可为 unknown —— 远端覆盖/生产消费者见证不在本演练范围内, 见 benefit-restore.md)
  warning   = 证据层已启用但未达 validated(未配置 manifest / 恢复被拒 / receipt 元数据失败 /
              恢复步骤非零退出)。verify_backup 把这条作为 warning 写进日志与结论提示,
              不升级为失败(避免 nightly 噪声), 但不再让它静默消失。
  missing   = 已启用但拿不到可解析的 JSON(脚本缺失/崩在输出前)
  disabled  = JSON 明确 status=disabled(开关未打开; 由 verify_backup 侧直接判定, 本函数兼容)

用法(verify_backup.sh 调用):
    python3 scripts/lib/verify_evidence.py <evidence.json> <rc>
输出两行机器可读:
    VERIFY_EVIDENCE=ok|warning|missing|disabled
    VERIFY_EVIDENCE_DETAIL=status=... restore_status=... reason=... receipt=... rc=...
"""
from __future__ import annotations

import argparse
import json
import sys


def _last_json(raw: str):
    """取最后一行可解析的 JSON 对象(evidence 脚本可能先打日志行)。"""
    for line in reversed([ln.strip() for ln in (raw or "").splitlines() if ln.strip()]):
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def classify(raw: str, rc: int = 0) -> dict:
    """返回 {state, detail, status, restore_status, reason, receipt}。纯函数, 无 IO。"""
    payload = _last_json(raw)
    if payload is None:
        return {"state": "missing", "detail": "证据 JSON 缺失/不可解析",
                "status": "", "restore_status": "", "reason": "", "receipt": ""}
    status = str(payload.get("status") or "")
    restore_status = str(payload.get("restore_status") or "")
    reason = str(payload.get("reason") or "")
    receipt = payload.get("receipt") if isinstance(payload.get("receipt"), dict) else {}
    receipt_status = str((receipt or {}).get("status") or "")
    detail = (f"status={status or '-'} restore_status={restore_status or '-'} "
              f"reason={reason or '-'} receipt={receipt_status or '-'} rc={rc}")
    if status == "disabled":
        return {"state": "disabled", "detail": detail, "status": status,
                "restore_status": restore_status, "reason": reason, "receipt": receipt_status}
    bad = (rc != 0 or status == "failure" or receipt_status == "metadata_failure"
           or restore_status != "validated")
    return {"state": "warning" if bad else "ok", "detail": detail, "status": status,
            "restore_status": restore_status, "reason": reason, "receipt": receipt_status}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="verify_backup 证据层判定(只判定, 不发通知)")
    ap.add_argument("evidence_json", help="benefit_restore.py 的输出文件")
    ap.add_argument("rc", nargs="?", type=int, default=0, help="benefit_restore.py 退出码")
    a = ap.parse_args(argv)
    try:
        with open(a.evidence_json, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        raw = ""
    result = classify(raw, a.rc)
    print(f"VERIFY_EVIDENCE={result['state']}")
    print(f"VERIFY_EVIDENCE_DETAIL={result['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())