#!/usr/bin/env python3
"""alert_stale_sweep.py — 值守事件「超期无新观测」自动关闭 + 已下线功能残留键清理。

2026-11-30 批次2(体检报告 b.md P2-3 + a.md P1-2 组4):
  - 现象①: `producer_nextday_plan|operation` 自 11-16 22:30 起 active 13.4 天、无恢复、
    0 条压制; 未来同键新事件可能按 observe() 语义复用旧事件而不新报。
  - 现象②: `conclusion_status|87128913` 自 11-24 active, 而「状态说明」功能 11-24 起默认关闭
    (MONITOR_CONCLUSION_STATUS_EMAIL=1 才开) ⇒ 该键不会再有恢复路径, 属孤儿键。
  - 现象③: 用户/巡检已看不到"生产者停止观测"和"真故障仍在"的区别, 状态层长期挂红。

处置(只动状态层 + 摘要留痕, 不碰任何业务数据/通道语义):
  1. producer 归属键(ops_legacy_events.owns_event_key)status=active 且 `observed_at`
     早于 now - N 天(默认 3 天) ⇒ 标记 status="stale_closed", requires_action=False,
     写 stale_closed_at / stale_closed_reason / stale_closed_last_observed / 年龄, 保留
     event_id/message/observation 供反查。**不删除事件**; 生产者若再次观测到异常,
     ops_legacy_events.observe 会因 status 非 active/recovered 而新建事件重新告警。
  2. conclusion_status|* 且「状态说明」功能未启用(env 未设/非真值) ⇒ 同样标记
     stale_closed(reason=feature_disabled)。功能启用时一律不碰。
  3. 每次关闭写一条审计行到 data/alerts/stale_sweep.jsonl(可反查), 并经 notify
     `--defer-digest` 并入当日摘要(23:25 一条出线, **不新增即时外发**)。
     摘要链路不可用/no-notify 时只留审计与 stderr 日志。

安全边界:
  - 共享 alert_state.json 的一切读写都在 notify._ops_state_lock() 内完成(与
    schedule_monitor / ACK / receipt 同一把锁), 写用 notify._ops_write_state 原子写。
  - **绝不关闭** status != active 的键、非 producer 非 conclusion 的普通告警键、
    缺时间戳无法判龄的键(fail-open: 宁可不关, 不误关真故障)。
  - 回滚: `ALERT_STALE_SWEEP_DISABLE=1` ⇒ 直接 noop exit 0(不读不写不发)。
  - 测试: `--dry-run` 只打印计划, 不写状态/不写审计/不发摘要; `--no-notify` 只写状态+审计。

用法:
  python scripts/alert_stale_sweep.py --repo <REPO> [--producer-days 3] [--now "YYYY-MM-DD HH:MM:SS"]
                                      [--dry-run] [--no-notify]
调用点: scripts/schedule_monitor.sh 尾部(每 15min, 排在 alert_state 保存之后)。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

SCRIPT_DIR = Path(__file__).absolute().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import notify  # noqa: E402  (共享状态锁/原子写/摘要吸收单一实现)
import ops_legacy_events as ole  # noqa: E402  (producer 键归属判定单一实现)

CONCLUSION_KEY_PREFIX = "conclusion_status|"
CONCLUSION_STATUS_EMAIL_ENV = "MONITOR_CONCLUSION_STATUS_EMAIL"
DISABLE_ENV = "ALERT_STALE_SWEEP_DISABLE"
DEFAULT_PRODUCER_DAYS = 3
_AUDIT_NAME = "stale_sweep.jsonl"


def _truthy_env(name: str, env=None) -> bool:
    v = (os.environ if env is None else env).get(name)
    return str("0" if v is None else v).strip().lower() in ("1", "true", "on", "yes")


def _parse_ts(value):
    """严格解析生产状态的 'YYYY-MM-DD HH:MM:SS'; 解析不了返回 None(不判龄, fail-open)。"""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _close_entry(entry: dict, now: datetime, reason: str, last_observed: datetime, age_days: float) -> None:
    """在条目上打 stale_closed 留痕(保留 event_id/observation/ACK, 不删历史)。"""
    entry["previous_status"] = entry.get("status")
    entry["status"] = "stale_closed"
    entry["requires_action"] = False
    entry["stale_closed_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
    entry["stale_closed_reason"] = reason
    entry["stale_closed_last_observed"] = last_observed.strftime("%Y-%m-%d %H:%M:%S")
    entry["stale_closed_age_days"] = round(age_days, 2)


def sweep_state(state: dict, now: datetime, *, producer_days: int = DEFAULT_PRODUCER_DAYS,
                conclusion_enabled: bool = False) -> list[dict]:
    """纯状态变换(不碰 I/O): 返回本次关闭的事件列表; 只改传入 state 中的目标键。

    关闭判据:
      - producer 归属键 + status=active + 最近观测(observed_at, 缺则 first_seen)超期;
      - conclusion_status|* 键 + 「状态说明」功能未启用(孤儿键清理)。
    其余键一律不动。
    """
    closed: list[dict] = []
    threshold = timedelta(days=max(0, int(producer_days)))
    for key, entry in list(state.items()):
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status")) != "active":
            continue
        if ole.owns_event_key(key):
            last = _parse_ts(entry.get("observed_at")) or _parse_ts(entry.get("first_seen"))
            if last is None:
                continue  # 缺时间戳=无法判龄, 不关(宁可漏关, 不误关真故障)
            age = now - last
            if age < threshold:
                continue
            _close_entry(entry, now, f"no_observation_{int(producer_days)}d", last,
                         age.total_seconds() / 86400.0)
            closed.append({"key": key, "kind": "producer_stale",
                           "age_days": round(age.total_seconds() / 86400.0, 2),
                           "last_observed": last.strftime("%Y-%m-%d %H:%M:%S"),
                           "event_id": entry.get("event_id")})
            continue
        if key.startswith(CONCLUSION_KEY_PREFIX) and not conclusion_enabled:
            last = (_parse_ts(entry.get("last_alerted")) or _parse_ts(entry.get("first_seen"))
                    or _parse_ts(entry.get("last_recovered")))
            age = (now - last) if last is not None else timedelta(0)
            _close_entry(entry, now, "feature_disabled", last or now,
                         age.total_seconds() / 86400.0)
            closed.append({"key": key, "kind": "feature_disabled",
                           "age_days": round(age.total_seconds() / 86400.0, 2),
                           "last_observed": (last or now).strftime("%Y-%m-%d %H:%M:%S"),
                           "event_id": entry.get("event_id")})
    return closed


def _audit_path(repo: Path) -> Path:
    return Path(repo) / "data" / "alerts" / _AUDIT_NAME


def _append_audit(repo: Path, records: list[dict]) -> None:
    if not records:
        return
    p = _audit_path(repo)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        line = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError as e:  # noqa: BLE001
        print(f"[stale-sweep] ⚠ 审计落盘失败(状态已关闭, 仅审计缺失): {e}", file=sys.stderr)


def _digest_notice(repo: Path, rec: dict, dry_run: bool) -> str:
    """把一次关闭并入当日摘要(不即时外发); 返回 ok/failed。"""
    if rec["kind"] == "feature_disabled":
        subject = f"[告警] 已下线功能残留事件清理: {rec['key']}"
        body = (f"功能「状态说明」已默认关闭(如需重开显式设 {CONCLUSION_STATUS_EMAIL_ENV}=1), "
                f"键 {rec['key']} 为孤儿残留, 已标记 stale_closed(留痕)并从活动事件中移除。")
    else:
        subject = f"[告警] 值守事件超期自动关闭(无新观测): {rec['key']}"
        body = (f"该事件自 {rec['last_observed']} 后 {rec['age_days']} 天无新观测, "
                f"已标记 stale_closed(requires_action=False)并留痕。"
                f"这不代表故障已修复, 只说明生产者已停止观测; 若同一故障再现, "
                f"生产者会新建事件重新告警。")
    dedup_key = "stale_close:" + hashlib.sha1(
        f"{rec['key']}|{rec.get('event_id') or ''}".encode("utf-8")).hexdigest()[:12]
    cmd = [sys.executable, str(SCRIPT_DIR / "notify.py"), subject, body,
           "--defer-digest", "--digest-category", "monitor",
           "--from-prefix", "[告警]", "--dedup-key", dedup_key, "--dedup-window", "0"]
    if dry_run:
        cmd.append("--dry-run")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False,
                              env={**os.environ, "REPO": str(Path(repo).absolute())})
    except Exception as e:  # noqa: BLE001
        print(f"[stale-sweep] ⚠ 摘要留痕调用失败(状态已关闭, 不阻断): {e}", file=sys.stderr)
        return "failed"
    tail = (proc.stdout or "").strip().splitlines()[-1:] or [""]
    print(f"[stale-sweep] {rec['key']} 摘要留痕 rc={proc.returncode} {tail[0][:160]}", file=sys.stderr)
    return "ok" if proc.returncode == 0 else "failed"


def run(repo: Path, *, now: datetime, producer_days: int, conclusion_enabled: bool,
        dry_run: bool = False, send_notice: bool = True) -> list[dict]:
    """读共享状态 → 关闭 → 原子写 → 审计 → 摘要留痕。返回关闭列表(测试直调)。"""
    repo = Path(repo)
    notify.REPO = repo  # 共享状态 API 的数据根(与 ops_legacy_events 同做法)
    with notify._ops_state_lock():
        try:
            state = notify._ops_read_state()
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict):
            raise ValueError("alert_state.json 必须是对象")
        closed = sweep_state(state, now, producer_days=producer_days,
                             conclusion_enabled=conclusion_enabled)
        if closed and not dry_run:
            # 只把关闭后的状态写回; 其余键原样(锁内读到的就是最新磁盘态, 无覆盖竞态)。
            notify._ops_write_state(state)
            audit = [{**r, "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
                      "action": "stale_closed"} for r in closed]
            _append_audit(repo, audit)
    if dry_run:
        for r in closed:
            print(f"[stale-sweep][dry-run] 将关闭: {r['key']} kind={r['kind']} "
                  f"age_days={r['age_days']} last_observed={r['last_observed']}", file=sys.stderr)
        return closed
    for r in closed:
        print(f"[stale-sweep] 已关闭: {r['key']} kind={r['kind']} age_days={r['age_days']}",
              file=sys.stderr)
        if send_notice:
            _digest_notice(repo, r, dry_run=False)
    return closed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="值守事件超期自动关闭 + 已下线功能残留键清理")
    ap.add_argument("--repo", default=os.environ.get("REPO") or str(Path(__file__).absolute().parent.parent))
    ap.add_argument("--producer-days", type=int, default=DEFAULT_PRODUCER_DAYS,
                    help="producer 事件「无新观测」超期天数(默认 3)")
    ap.add_argument("--now", default=None, help="测试/回放注入当前时刻 'YYYY-MM-DD HH:MM:SS'")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划, 不写状态/不写审计/不发摘要")
    ap.add_argument("--no-notify", action="store_true", help="只写状态+审计, 不发摘要留痕")
    args = ap.parse_args(argv)

    if os.environ.get(DISABLE_ENV) == "1":
        print(f"[stale-sweep] {DISABLE_ENV}=1 → 停用(noop)", file=sys.stderr)
        return 0
    if args.now:
        try:
            now = datetime.strptime(args.now, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            print(f"[stale-sweep] --now 格式错误: {args.now!r}", file=sys.stderr)
            return 2
    else:
        now = datetime.now()
    try:
        closed = run(Path(args.repo), now=now, producer_days=args.producer_days,
                     conclusion_enabled=_truthy_env(CONCLUSION_STATUS_EMAIL_ENV),
                     dry_run=args.dry_run, send_notice=not args.no_notify)
    except Exception as e:  # noqa: BLE001
        # 状态层兜底: 本步失败不阻断 schedule_monitor, 但必须可见(不静默)。
        print(f"[stale-sweep] 失败(不阻断监控主流程): {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(f"[stale-sweep] done closed={len(closed)}"
          f"{' (dry-run)' if args.dry_run else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())