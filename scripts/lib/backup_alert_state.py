"""备份链告警合并 + 连续失败升级(2026-11-28 告警风暴 P0)。

背景(RCA §2.3): 单晚 upload 失败 → backup_db 发 1 条 severe;verify 见 receipt.complete=false
再发 1 条 severe ⇒ 同因两条,夜夜重复。目标: 每轮备份链**最多一条**告警;全部成功=零告警;
连续 2 轮失败才升级 severe,单晚瞬时失败只按 warning 报一次。

职责边界: 本模块只做「是否发 / 发哪档 / 连败几轮」的决策 + 状态台账,不发通知。
backup_db.sh 读本模块输出后调用 notify.py(唯一外发点),verify 由 backup_db 传入抑制标记。

状态文件(默认 REPO/data/logs/.backup_alert_streak.json):
  {"consecutive_failures": N, "last_run": "...", "last_reasons": [...]}
成功一轮清零;失败**每夜** +1(同自然日多轮只计 1, 见 evaluate)。原子写(先临时文件再 replace),防半写。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).absolute().parent.parent))
from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)

DEFAULT_STATE_REL = Path("data") / "logs" / ".backup_alert_streak.json"


def default_state_path(repo=None):
    # #384 批4: env REPO(读侧守卫) → 按布局派生; 不再回退 os.getcwd()(cwd 不可作为仓库身份)。
    root = Path(repo) if repo else data_root()
    return root / DEFAULT_STATE_REL


def _load(path):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, sort_keys=True, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def evaluate(state_path, local_rc=0, upload_rc=0, verify_rc=0, now=None, degraded=None):
    """返回决策 dict 并更新连败台账。

    - 全部 rc==0 且无降级 ⇒ notify=False, streak 清零
    - 任一失败 ⇒ notify=True; streak+1; streak>=2 才 severe(首轮 warning)
    - degraded(本地热备成功、远端降级) 也算失败一轮,但 severity 同样按连败升级
    - 计数按**自然日(夜)**去重(2026-11-29 返修 S1): 同夜因故障手动重跑 backup_db 多次只算
      1 轮, 与任务书「连续 2 **晚**」口径一致; 跨日才 +1。`last_run` 日期即判据。
    """
    now = now or datetime.datetime.now()
    local_rc, upload_rc, verify_rc = int(local_rc), int(upload_rc), int(verify_rc)
    degraded = list(degraded or [])
    failed = local_rc != 0 or upload_rc != 0 or verify_rc != 0 or bool(degraded)
    state = _load(state_path)
    today = now.strftime("%Y-%m-%d")
    prev_streak = int(state.get("consecutive_failures", 0) or 0)
    same_night = str(state.get("last_run", ""))[:10] == today
    if failed:
        # 同夜且已有未清零的失败计数 ⇒ 不再 +1(同一夜多轮只计 1)。
        streak = prev_streak if (same_night and prev_streak > 0) else prev_streak + 1
    else:
        streak = 0
    reasons = []
    if local_rc != 0:
        reasons.append(f"local_rc={local_rc}")
    if upload_rc != 0:
        reasons.append(f"upload_rc={upload_rc}")
    if verify_rc != 0:
        reasons.append(f"verify_rc={verify_rc}")
    for item in degraded:
        name = item.get("name", "?") if isinstance(item, dict) else str(item)
        kind = item.get("kind", "unknown") if isinstance(item, dict) else "unknown"
        reasons.append(f"degraded:{name}:{kind}")
    decision = {
        "notify": failed,
        "severity": "severe" if (failed and streak >= 2) else "warning",
        "streak": streak,
        "reasons": reasons,
        "local_ok": local_rc == 0,
        "degraded": bool(degraded),
    }
    _save(state_path, {
        "consecutive_failures": streak,
        "last_run": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "last_reasons": reasons,
    })
    return decision


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state", default=None)
    p.add_argument("--repo", default=None)
    p.add_argument("--local-rc", type=int, default=0)
    p.add_argument("--upload-rc", type=int, default=0)
    p.add_argument("--verify-rc", type=int, default=0)
    p.add_argument("--degraded", default="", help="逗号分隔的 name:kind 降级项")
    p.add_argument("--now", default=None, help="ISO 时间(单测冻结时钟)")
    args = p.parse_args(argv)
    degraded = []
    for token in [t for t in args.degraded.split(",") if t.strip()]:
        name, _, kind = token.partition(":")
        degraded.append({"name": name or "?", "kind": kind or "unknown"})
    now = None
    if args.now:
        now = datetime.datetime.strptime(args.now, "%Y-%m-%dT%H:%M:%S")
    decision = evaluate(args.state or default_state_path(args.repo),
                        local_rc=args.local_rc, upload_rc=args.upload_rc,
                        verify_rc=args.verify_rc, now=now, degraded=degraded)
    # shell-eval 友好输出(值全部来自程序内部, 不含用户文本)
    print(f"BACKUP_NOTIFY={1 if decision['notify'] else 0}")
    print(f"BACKUP_SEVERITY={decision['severity']}")
    print(f"BACKUP_STREAK={decision['streak']}")
    print(f"BACKUP_LOCAL_OK={1 if decision['local_ok'] else 0}")
    print(f"BACKUP_DEGRADED={1 if decision['degraded'] else 0}")
    print("BACKUP_REASONS=" + "/".join(decision["reasons"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
