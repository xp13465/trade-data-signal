#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r2_capacity_guard.py — R2 免费额度护栏(2026-12-10 用户拍板)

用户原话:「老账号也要计算好总上限10g 2个桶,不要超了免费额度」。R2 免费额度**按账号计**:
老账号 = signal-backup + signal-data 共用一个 10GB;新账号 = signal-backup2 一个 10GB。
本脚本只读 LIST 三桶 → 按账号汇总 → 判阈值 → 告警(带稳定去重键, 同 key 每自然日一条)。

【硬红线:只读】对 R2 只做 LIST(测量复用 scripts/r2_capacity_measure.py 子进程, 其本身
零写:仅 GET bucket?list-type=2);禁 PUT/DELETE/COPY;禁改任何桶/对象/凭据。
本脚本自身只写本地运行产物:
  - data/logs/r2_capacity_guard_YYYYMM.json(月文件, 每日一条, 原子写;
    2026-12-24 #429 D2 起日内多时点: 当日**首点**(08:07)为基准行, 其余时点(20:55)
    进该行 `samples` 列表; 每行另存前缀级字节 `prefixes` 供逐前缀归因)
  - data/logs/r2_capacity_guard_YYYYMM.log(追加)
  - data/alerts/r2_capacity_guard_state.json(去重状态; dry-run 零副作用不写)

【容量口径】十进制 GB(字节/1e9), 与 R2 免费额度口径一致; 报告同时给 GiB 便于对照。

【阈值】警告 8.5GB / 严重 9.0GB(可用 --warn-gb/--crit-gb 覆盖, 改默认值改本文件顶部
常量 WARN_GB/CRIT_GB; 位置见 docs/backup-restore.md「R2 免费额度护栏」)。老账号按 2 桶
合计判断, 新账号按单桶; 任一账号超阈值即告警(取该账号最高档位, crit 优先)。

【退出码】(供 systemd 与单测判定; unit 里 SuccessExitStatus=0 1 2, 3/4 才算单元失败)
  0 = 正常(全部账号 < warn)
  1 = warn 触发(有账号 ≥ warn 且 < crit)
  2 = crit 触发(有账号 ≥ crit)
  3 = 测量失败(无法判定, fail-visible; 附稳定键告警 r2_capacity_measure_fail)
  4 = 告警未能发出(notify 全渠道未真发出, 不落去重签, 下轮重试)

【告警四元组登记(docs/ops/alert-checker-registry-20261015.md §2.6 #50)】
  默认 tier: warn→`--tier warning`(入当日摘要); crit/测量失败→`--severe`(critical 直发)
  dedup window: 86400(键 `r2_capacity_{account}_{level}|{自然日}`, 同键同日只发一条;
                另有本脚本自管状态文件同日去重, notify 侧为第二道兜底)
  聚合域: r2(建议域, 264b 对齐时归 `r2`)
  首报策略: 首报必达(新日期新键直发, 不受旧窗压制)

【去重语义(check_data_gap_alerts 同款自管状态 + notify CLI 兜底)】
  - 自管状态 data/alerts/r2_capacity_guard_state.json: {key: {"last_fired": "YYYY-MM-DD",...}},
    同 key 同自然日只发一次; **发送成功才落签**(P1-1), 失败不落签下轮重试。
  - dry-run 零副作用: 不真发 + 不写默认状态文件; 但**显式传 --state-file 视为自测意图**,
    即使 dry-run 也照常写该文件(用于验证去重, 不污染生产状态)。

【用法】
  .venv/bin/python scripts/r2_capacity_guard.py [--dry-run] [--warn-gb 8.5] [--crit-gb 9.0]
      [--repo PATH] [--state-file PATH]
  云上 unit: trade-r2-capacity-guard.service/.timer(每日 08:07 盘后低点 + 20:55 盘后备份
  21:00 前, 测日内峰值; 均避开交易时点)。20:55 时点 = 2026-12-24 #429 D2
  (依据 docs/ops/r2-capacity-review-20261224.md: 只看 08:07 会漏掉日内峰值)。

溯源: 2026-12-10 用户拍板 + 任务书 /tmp/task-r2-capacity-guard-20261210.md。"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from notify_sent import notify_sent  # noqa: E402  (#241 同族: notify 真发出判据唯一实现, 不看 rc)
from pick_repo import data_root  # noqa: E402  (#384 批4: 数据根唯一权威入口)
from util_atomic import atomic_write_json  # noqa: E402  (原子写公共模块)

# ── 配置(改阈值改这里 + docs/backup-restore.md 同步) ──────────────────────────
# 账号→桶映射(桶名固定; 凭据路由由 r2_capacity_measure.py → upload_r2._route_bucket 负责,
# 本脚本不碰任何凭据)。quota 同为 R2 免费层 10GB/账号(十进制)。
ACCOUNTS = (
    {"account": "old", "buckets": ("signal-backup", "signal-data"), "quota_gb": 10.0},
    {"account": "new", "buckets": ("signal-backup2",), "quota_gb": 10.0},
)
WARN_GB = 8.5   # 警告阈值(十进制 GB)
CRIT_GB = 9.0   # 严重阈值(十进制 GB)

MEASURE_TIMEOUT_S = 300   # 单桶 LIST 子进程超时(内层看门狗; 外层 systemd 1200s, 留梯度)
NOTIFY_TIMEOUT_S = 120    # 单次 notify 子进程超时(check_data_gap_alerts 同款)
STATE_PRUNE_DAYS = 7      # 去重状态保留天数(有界, 同 failed_units alerted_sigs ≤ 先例)
# 每自然日 samples 最多存 12 个时点(正常 08:07/20:55 两点; 防手动重跑把月 JSON 撑爆;
# 保留最近 12 个, 当日基准行仍是首点)。
MAX_SAMPLES_PER_DAY = 12

DEFAULT_STATE_REL = Path("data") / "alerts" / "r2_capacity_guard_state.json"
LOGS_DIR_REL = Path("data") / "logs"

GB = 1_000_000_000.0
GIB = float(1 << 30)


# ── 测量(唯一网络面: 子进程复用现成只读 LIST 工具) ────────────────────────────
def measure_bucket(bucket: str, out_dir: Path, repo: Path) -> dict:
    """子进程跑 scripts/r2_capacity_measure.py <bucket> <out.json>, 解析 out.json 汇总数。

    硬红线: 只 LIST。子进程 stdout 只作日志, 解析以 out.json 为准(任务书要点 3)。
    失败/超时/字段缺失 → 抛异常(上层走 measure_fail 分支, fail-visible, L60 家族)。

    2026-12-24 #429 D2: 同时解析 measure 输出的 `prefixes`(前缀级聚合, 形如
    {"backup/": {"objs": n, "bytes": m, ...}}), 供月 JSON 存前缀级字节、逐前缀归因。"""
    measure_py = Path(__file__).resolve().parent / "r2_capacity_measure.py"
    if not measure_py.is_file():
        raise RuntimeError(f"测量脚本缺失: {measure_py}")
    out_path = out_dir / f"{bucket}.json"
    cmd = [sys.executable, str(measure_py), bucket, str(out_path)]
    # 显式传 REPO(=guard 数据根): measure → upload_r2._find_env 的 $REPO/.env 候选
    # 命中数据根 .env(云上布局 .env 在 trade-data/ 而非代码根 trade-data-signal/,
    # #384)。不传则 systemd(unit EnvironmentFile+REPO)能跑、ssh 手动跑(无 env)
    # 会「无 .env」退出——两类入口行为必须一致(2026-12-10 云上实测踩中)。
    env = {**os.environ, "REPO": str(repo)}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=MEASURE_TIMEOUT_S,
                           env=env)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"测量 {bucket} 超时(>{MEASURE_TIMEOUT_S}s)") from e
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"测量 {bucket} 子进程异常: {e}") from e
    if r.returncode != 0 or not out_path.is_file():
        tail = ((r.stdout or "") + (r.stderr or ""))[-300:]
        raise RuntimeError(f"测量 {bucket} 失败 rc={r.returncode}: {tail}")
    try:
        data = json.loads(out_path.read_text(encoding="utf-8"))
        total_bytes = int(data["total_bytes"])
        total_objs = int(data["total_objs"])
        if total_bytes < 0 or total_objs < 0:
            raise ValueError("负值")
        raw_prefixes = data["prefixes"]
        if not isinstance(raw_prefixes, dict):
            raise ValueError("prefixes 非 dict")
        prefixes = {}
        for name, v in raw_prefixes.items():
            if not isinstance(v, dict):
                raise ValueError(f"prefixes[{name}] 非 dict")
            objs, nbytes = int(v["objs"]), int(v["bytes"])
            if objs < 0 or nbytes < 0:
                raise ValueError(f"prefixes[{name}] 负值")
            prefixes[str(name)] = {"objs": objs, "bytes": nbytes}
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"测量 {bucket} 输出格式不符(缺 total_bytes/total_objs/prefixes): {e}") from e
    return {"bucket": bucket, "objs": total_objs, "bytes": total_bytes,
            "prefixes": prefixes}


# ── 判定(纯函数, 单测注入假数据) ─────────────────────────────────────────────
def judge(bucket_rows: list[dict], warn_gb: float = WARN_GB, crit_gb: float = CRIT_GB) -> list[dict]:
    """按账号汇总桶用量并判档位。返回每账号一行:
    {"account", "buckets": [...桶行], "bytes", "objs", "gb", "gib", "headroom_gb",
     "level": "ok"|"warn"|"crit"}"""
    by_bucket = {r["bucket"]: r for r in bucket_rows}
    rows = []
    for acc in ACCOUNTS:
        missing = [b for b in acc["buckets"] if b not in by_bucket]
        if missing:  # 调用方应保证全桶齐; 缺桶交由 measure_fail 分支处理, 此处防御性报错
            raise RuntimeError(f"账号 {acc['account']} 缺桶测量: {missing}")
        bs = [by_bucket[b] for b in acc["buckets"]]
        total_bytes = sum(r["bytes"] for r in bs)
        total_objs = sum(r["objs"] for r in bs)
        gb = total_bytes / GB
        level = "crit" if gb >= crit_gb else ("warn" if gb >= warn_gb else "ok")
        rows.append({
            "account": acc["account"], "buckets": bs,
            "bytes": total_bytes, "objs": total_objs,
            "gb": round(gb, 4), "gib": round(total_bytes / GIB, 4),
            "headroom_gb": round(acc["quota_gb"] - gb, 4),
            "quota_gb": acc["quota_gb"], "level": level,
        })
    return rows


# ── 通知(复用 notify.py CLI + 自管状态去重, check_data_gap_alerts 同款) ────────
def _notify(repo: Path, subject: str, body: str, level: str, dedup_key: str,
            dry_run: bool) -> bool:
    """经 scripts/notify.py 发送。level: warn → --tier warning(入摘要);
    crit/measure_fail → --severe(critical 直发)。返回 = 是否真发出(notify_sent 判据)。"""
    cmd = [sys.executable, str(repo / "scripts" / "notify.py"), subject, body,
           "--dedup-key", dedup_key, "--dedup-window", "86400"]
    if level == "warn":
        cmd += ["--tier", "warning"]
    else:
        cmd.append("--severe")
    if dry_run:
        cmd.append("--dry-run")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=NOTIFY_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001
        print(f"[r2_capacity_guard] notify 异常: {e}", file=sys.stderr)
        return False
    out = (r.stdout or "") + (r.stderr or "")
    if not notify_sent(out):
        print(f"[r2_capacity_guard] notify 未真发出(rc={r.returncode}): {out.strip()[-300:]}",
              file=sys.stderr)
        return False
    return True


def _load_state(state_p: Path) -> dict:
    try:
        return json.loads(state_p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_state(state_p: Path, state: dict) -> None:
    """原子写(tmp + replace, check_data_gap_alerts._save_state_atomic 同款)。"""
    state_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(state_p)


def _fmt_row(r: dict) -> str:
    zh = {"old": "老账号(2 桶合计)", "new": "新账号(单桶)"}[r["account"]]
    return (f"  账号 {zh}: {r['gb']:.2f} GB ({r['gib']:.2f} GiB) / 配额 {r['quota_gb']:.0f} GB"
            f", 余 {r['headroom_gb']:.2f} GB, {len(r['buckets'])} 桶 {r['objs']} 对象"
            f" → {r['level'].upper()}")


def _sample_from_entry(e: dict) -> dict:
    """把旧版「每日一条」行降级成 samples 首点(2026-12-24 #429 D2 兼容升级)。

    旧行没有前缀级数据 ⇒ prefixes 置空(该时点不可逐前缀归因, 不伪造)。"""
    ts = str(e.get("taken_at") or "")
    return {
        "slot": ts[11:16] if len(ts) >= 16 else "",
        "taken_at": ts,
        "warn_gb": e.get("warn_gb"), "crit_gb": e.get("crit_gb"),
        "dry_run": e.get("dry_run"),
        "buckets": e.get("buckets") or {},
        "prefixes": e.get("prefixes") or {},
        "accounts": e.get("accounts") or {},
        "alerts": e.get("alerts") or [],
        "exit_code": e.get("exit_code"),
    }


def _alerts_for(rows: list[dict], warn_gb: float, crit_gb: float, today: str) -> list[dict]:
    """把超阈值账号转成待发告警(每账号一条, 取最高档位; 不达阈值不发)。"""
    alerts = []
    for r in rows:
        if r["level"] == "ok":
            continue
        key = f"r2_capacity_{r['account']}_{r['level']}|{today}"
        zh = {"old": "老账号(2 桶合计)", "new": "新账号(单桶)"}[r["account"]]
        bucket_lines = "".join(
            f"  - {b['bucket']}: {b['objs']} 对象 / {b['bytes']:,} B"
            f" ({b['bytes'] / GB:.2f} GB, {b['bytes'] / GIB:.2f} GiB)<br>"
            for b in r["buckets"])
        if r["level"] == "crit":
            subject = (f"[严重][R2额度] {zh} 用量 {r['gb']:.2f}GB "
                       f"≥ 严重阈值 {crit_gb}GB(余 {r['headroom_gb']:.2f}GB)")
            prefix = "严重"
        else:
            subject = (f"[告警][R2额度] {zh} 用量 {r['gb']:.2f}GB "
                       f"≥ 警告阈值 {warn_gb}GB(余 {r['headroom_gb']:.2f}GB)")
            prefix = "警告"
        body = (
            f"<b>R2 免费额度护栏({prefix}档)</b><br>"
            f"{zh}: 合计 {r['gb']:.2f} GB / 配额 {r['quota_gb']:.0f} GB"
            f"(阈值 warn={warn_gb} / crit={crit_gb}, 十进制 GB 口径)<br>"
            f"桶明细:<br>{bucket_lines}"
            f"处置: 按 docs/backup-restore.md「R2 免费额度护栏」清理过期前缀"
            f"(老桶 lifecycle 只覆盖 backup/weekly/monthly/pre-upload 等, "
            f"新桶代码侧 pre-upload 1 天、state 集合 7 天, lifecycle 兜底已收紧(2026-12-24), "
            f"见同文档); "
            f"超免费额度将按量计费, 需尽快释放。"
        )
        alerts.append({"account": r["account"], "level": r["level"], "key": key,
                       "subject": subject, "body": body})
    return alerts


def run(repo: Path, dry_run: bool, warn_gb: float, crit_gb: float,
        state_file: Path | None, measure_fn=None, now: datetime | None = None) -> int:
    """主流程。measure_fn 可注入(单测假数据, 不打网络)。返回退出码(见模块 docstring)。"""
    now = now or datetime.now()
    today = now.strftime("%Y-%m-%d")
    month = now.strftime("%Y%m")
    logs_dir = repo / LOGS_DIR_REL
    logs_dir.mkdir(parents=True, exist_ok=True)
    state_p = repo / DEFAULT_STATE_REL if state_file is None else Path(state_file)

    print(f"[r2_capacity_guard] 开始 {now.strftime('%F %T')} dry_run={dry_run} "
          f"warn={warn_gb} crit={crit_gb}")
    log_lines: list[str] = []

    # 1) 测量(唯一网络面; tmp 目录供 r2_capacity_measure.py 落 out.json)
    with tempfile.TemporaryDirectory(prefix="r2cg_") as _td:
        tmpdir = Path(_td)
        bucket_rows: list[dict] = []
        measure_errors: list[str] = []
        all_buckets = [b for acc in ACCOUNTS for b in acc["buckets"]]
        for bucket in all_buckets:
            try:
                if measure_fn is not None:          # 单测注入假数据(不打网络)
                    bucket_rows.append(measure_fn(bucket))
                else:
                    bucket_rows.append(measure_bucket(bucket, tmpdir, repo))
            except Exception as e:  # noqa: BLE001
                measure_errors.append(str(e))

    # 2) 测量失败分支(L60 家族: 稳定键 + 正文写明缺什么, 不裸崩不静默)
    if measure_errors:
        key = f"r2_capacity_measure_fail|{today}"
        subject = f"[严重][R2额度] 容量测量失败 {len(measure_errors)}/{len(all_buckets)} 桶, 无法判定"
        body = ("<b>R2 免费额度护栏: 测量失败(无法判定, fail-visible)</b><br>"
                + "".join(f"  - {e}<br>" for e in measure_errors)
                + "期望: r2_capacity_measure.py 对每桶输出 total_bytes/total_objs;"
                  " 排查 .env 凭据 / 网络 / R2 端点。<br>"
                  "本护栏只读 LIST, 失败不影响任何数据; 恢复后自动重判。")
        _dispatch_alert(repo, key, subject, body, "crit", state_p, dry_run, today)
        for e in measure_errors:
            print(f"[r2_capacity_guard][measure-fail] {e}", file=sys.stderr)
        _append_log(logs_dir, month, now, log_lines + [f"MEASURE_FAIL {len(measure_errors)} 桶"])
        # 测量失败恒 rc=3: 告警发出与否都算本轮无法判定(fail-visible)
        return 3

    # 3) 汇总判定 + 表格
    rows = judge(bucket_rows, warn_gb, crit_gb)
    print(f"[r2_capacity_guard] 桶明细:")
    for b in sorted(bucket_rows, key=lambda x: x["bucket"]):
        line = (f"  桶 {b['bucket']}: {b['objs']:,} objs / {b['bytes']:,} B "
                f"({b['bytes'] / GB:.2f} GB, {b['bytes'] / GIB:.2f} GiB)")
        print(line)
        log_lines.append(line.strip())
    print("[r2_capacity_guard] 账号汇总:")
    for r in rows:
        line = _fmt_row(r)
        print(line)
        log_lines.append(line.strip())

    # 4) 告警 + 去重
    alerts = _alerts_for(rows, warn_gb, crit_gb, today)
    send_failed = False
    for a in alerts:
        sent = _dispatch_alert(repo, a["key"], a["subject"], a["body"], a["level"],
                              state_p, dry_run, today)
        if not sent:
            send_failed = True
    level_rank = {"ok": 0, "warn": 1, "crit": 2}
    worst = max((r["level"] for r in rows), key=lambda lv: level_rank[lv])
    exit_code = {"ok": 0, "warn": 1, "crit": 2}[worst]
    if send_failed:
        exit_code = 4

    # 5) 结果 JSON(月文件, 每日一条, 原子写)
    # 2026-12-24 #429 D2: 日内多时点(08:07 盘后低点 + 20:55 备份前峰值)。当日**首点**为
    # 基准行(与旧版「每日一条」读取口径兼容), 其余时点追加进 `samples`; 每点都带前缀级
    # 字节 prefixes({桶: {前缀: 字节}}), 供逐前缀归因。
    out_json = logs_dir / f"r2_capacity_guard_{month}.json"
    sample = {
        "slot": now.strftime("%H:%M"),
        "taken_at": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "warn_gb": warn_gb, "crit_gb": crit_gb, "dry_run": dry_run,
        "buckets": {b["bucket"]: {"objs": b["objs"], "bytes": b["bytes"],
                                  "prefixes": b["prefixes"]} for b in bucket_rows},
        "prefixes": {b["bucket"]: {p: v["bytes"] for p, v in b["prefixes"].items()}
                     for b in bucket_rows},
        "accounts": {r["account"]: {k: r[k] for k in
                                    ("bytes", "objs", "gb", "gib", "headroom_gb",
                                     "quota_gb", "level")} for r in rows},
        "alerts": [{"key": a["key"], "subject": a["subject"]} for a in alerts],
        "exit_code": exit_code,
    }
    entry = dict(sample)
    entry["samples"] = [sample]
    try:
        merged = _load_state(out_json)
        if not isinstance(merged, dict):
            merged = {}
        prev = merged.get(today)
        if isinstance(prev, dict):
            samples = prev.get("samples")
            if not isinstance(samples, list):
                # 旧格式(每日一条无 samples): 把原行降级为首点, 本次点追加
                samples = [_sample_from_entry(prev)] if prev.get("taken_at") else []
            samples = [s for s in samples
                       if not (isinstance(s, dict) and s.get("slot") == sample["slot"])]
            samples.append(sample)
            prev["samples"] = sorted(
                samples, key=lambda s: str(s.get("slot") or ""))[-MAX_SAMPLES_PER_DAY:]
            entry = prev  # 保留当日基准行(首点)与既有 samples
        merged[today] = entry
        atomic_write_json(out_json, merged, ensure_ascii=False, indent=1)
    except Exception as e:  # noqa: BLE001
        print(f"[r2_capacity_guard] 结果 JSON 写失败(不阻塞判定): {e}", file=sys.stderr)

    _append_log(logs_dir, month, now, log_lines + [f"EXIT={exit_code}"])
    print(f"[r2_capacity_guard] 本轮结论: 最差档位={worst.upper()} exit={exit_code}"
          + (" (dry-run)" if dry_run else ""))
    return exit_code


def _dispatch_alert(repo: Path, key: str, subject: str, body: str, level: str,
                    state_p: Path, dry_run: bool, today: str) -> bool:
    """单条告警: 自管状态同日去重 → notify(成功才落签; dry-run 零副作用不写默认状态)。

    返回 = 是否真发出(dry-run 时 = 模拟发出 True)。"""
    state = _load_state(state_p)
    if state.get(key, {}).get("last_fired") == today:
        print(f"[r2_capacity_guard] {key} 今日已发过, 跳过(dedup)")
        return True
    sent = _notify(repo, subject, body, level, key, dry_run)
    if not sent and not dry_run:
        print(f"[r2_capacity_guard] {key} 未真发出, 不落签(下轮重试)", file=sys.stderr)
        return False
    # dry-run: 默认状态文件零副作用; 显式 --state-file(自测)照常写
    write_state = (not dry_run) or (state_p != (_default_state_path(repo)))
    if write_state:
        state[key] = {"last_fired": today, "level": level}
        state = _prune_state(state, today)
        try:
            _save_state(state_p, state)
        except Exception as e:  # noqa: BLE001
            print(f"[r2_capacity_guard] 状态写失败(去重可能失效): {e}", file=sys.stderr)
    return True


def _default_state_path(repo: Path) -> Path:
    return repo / DEFAULT_STATE_REL


def _prune_state(state: dict, today: str) -> dict:
    """去重状态有界化: 只保留近 N 天(STALE_PRUNE_DAYS, 有界先例 alerted_sigs ≤20)。"""
    from datetime import datetime as _dt, timedelta as _td
    cutoff = (_dt.strptime(today, "%Y-%m-%d") - _td(days=STATE_PRUNE_DAYS)).strftime("%Y-%m-%d")
    return {k: v for k, v in state.items()
            if not (isinstance(v, dict) and isinstance(v.get("last_fired"), str)
                    and v["last_fired"] < cutoff)}


def _append_log(logs_dir: Path, month: str, now: datetime, lines: list[str]) -> None:
    try:
        with open(logs_dir / f"r2_capacity_guard_{month}.log", "a", encoding="utf-8") as f:
            f.write(f"== {now.strftime('%F %T')} ==\n")
            for ln in lines:
                f.write(ln + "\n")
    except Exception as e:  # noqa: BLE001
        print(f"[r2_capacity_guard] 日志写失败(不阻塞): {e}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description="R2 免费额度护栏(只读 LIST 三桶, 按账号判阈值)")
    ap.add_argument("--repo", default="", help="仓根(缺省 REPO env 或 data_root())")
    ap.add_argument("--dry-run", action="store_true",
                    help="不真发告警; 默认状态文件零副作用(显式 --state-file 仍写, 供自测验证去重)")
    ap.add_argument("--warn-gb", type=float, default=WARN_GB, help=f"警告阈值(默认 {WARN_GB})")
    ap.add_argument("--crit-gb", type=float, default=CRIT_GB, help=f"严重阈值(默认 {CRIT_GB})")
    ap.add_argument("--state-file", default=None,
                    help="去重状态文件覆盖路径(默认 data/alerts/r2_capacity_guard_state.json)")
    args = ap.parse_args()
    repo = Path(args.repo or os.environ.get("REPO") or data_root())
    if args.crit_gb <= args.warn_gb:
        print("[r2_capacity_guard] 参数错误: crit-gb 必须 > warn-gb", file=sys.stderr)
        return 2
    return run(repo, args.dry_run, args.warn_gb, args.crit_gb,
               Path(args.state_file) if args.state_file else None)


if __name__ == "__main__":
    sys.exit(main())
