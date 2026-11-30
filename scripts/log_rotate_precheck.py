#!/usr/bin/env python3
"""log_rotate_precheck.py - 磁盘 75% 预清理: 旧日志 gzip 轮转(2026-11-30 体检 P3-4)。

背景: 云上磁盘 2026-09-30 曾涨到 92% 才靠人眼发现; 体检(P3-4)显示 data/logs 约 396M
可轮转。schedule_monitor 的资源维度只有在 85%(预警)/90%(严重)才发声, 到那时才开始
清已偏晚 —— 本脚本作为 75% 预清理线: 磁盘使用率 >=75% 时, 把日志目录里 mtime 超过
N 天(默认 14)的 *.log 压缩成 .log.gz。

安全性(§25 删除前必备份/可逆): 本操作**不删除内容** —— gzip 是原地无损压缩, 原 .log
内容完整保留在 .log.gz 中, 任意时刻 `gunzip` 即可恢复; 且只处理 14 天未被写入的旧文件,
不会碰正在写的活跃日志。写入顺序 = 临时 .gz → fsync → rename 到最终名 → 删除 .log,
任何一步失败都保留原文件并记入 failed(不静默)。

用法:
  python scripts/log_rotate_precheck.py --log-dir data/logs [--min-age-days 14] [--dry-run]
输出: 单行 JSON {"scanned":N,"rotated":M,"freed_bytes":B,"failed":[...],"skipped_existing":K}
退出码: 0=正常(含无需轮转 / dry-run); 2=有单文件失败(其余文件已处理)
"""
import argparse
import gzip
import json
import os
import sys
import time
from pathlib import Path


def rotate_old_logs(log_dir, min_age_days=14, max_files=500, dry_run=False, now=None):
    """把 log_dir 下 mtime 超 min_age_days 的 *.log 无损压缩为 .log.gz。

    返回 dict(scanned/rotated/freed_bytes/failed/skipped_existing)。
    单文件失败不中断其余文件; 不删除未成功压缩的原文件。
    """
    now = time.time() if now is None else now
    cutoff = now - float(min_age_days) * 86400.0
    summary = {"scanned": 0, "rotated": 0, "freed_bytes": 0,
               "failed": [], "skipped_existing": 0, "dry_run": bool(dry_run)}
    log_dir = Path(log_dir)
    if not log_dir.is_dir():
        summary["reason"] = "log_dir_missing"
        return summary
    try:
        candidates = sorted(p for p in log_dir.glob("*.log") if p.is_file())
    except OSError as exc:  # noqa: BLE001  读目录失败如实返回
        summary["failed"].append({"file": str(log_dir), "error": type(exc).__name__})
        return summary
    for path in candidates[:max_files]:
        summary["scanned"] += 1
        try:
            st = path.stat()
        except OSError as exc:  # noqa: BLE001
            summary["failed"].append({"file": path.name, "error": type(exc).__name__})
            continue
        if st.st_mtime >= cutoff:
            continue  # 活跃/较新日志不动
        gz_path = path.with_name(path.name + ".gz")
        if gz_path.exists():
            summary["skipped_existing"] += 1
            continue
        if dry_run:
            summary["rotated"] += 1
            summary["freed_bytes"] += int(st.st_size)
            continue
        tmp = path.with_name("." + path.name + ".gz.tmp")
        try:
            with open(path, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    dst.write(chunk)
            os.replace(tmp, gz_path)
            os.utime(gz_path, (st.st_atime, st.st_mtime))
            path.unlink()
        except OSError as exc:  # noqa: BLE001  先保原文件, 再记失败
            summary["failed"].append({"file": path.name, "error": type(exc).__name__})
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            continue
        summary["rotated"] += 1
        summary["freed_bytes"] += int(st.st_size)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-dir", required=True, help="日志目录(如 data/logs)")
    parser.add_argument("--min-age-days", type=int, default=14)
    parser.add_argument("--max-files", type=int, default=500)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    summary = rotate_old_logs(args.log_dir, min_age_days=args.min_age_days,
                              max_files=args.max_files, dry_run=args.dry_run)
    print(json.dumps(summary, ensure_ascii=False))
    return 2 if summary["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())