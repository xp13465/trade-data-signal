#!/usr/bin/env python3
"""archive_sim_trade_logs.py — 模拟交易运行日志月度归档到 R2(G4, 2026-12-03)。

【目的】`data/logs/sim_trade_run_YYYYMMDD.jsonl` + `sim_trade_trigger_YYYYMMDD.jsonl`
  是模拟交易「当天跑了什么/每笔触发器决策」的唯一原始记录, NOTES §48 AO 要求留存 5 年。
  本脚本把**已结束的整月**日志打包成 tar.gz 上传私有桶 signal-backup2
  `sim_trade_logs/YYYYMM/`, 只归档不删本地(本地日志由系统日常轮转, 归档是异地长期副本)。

【关键约束(与 §25 删除前必备份同精神)】
  · **绝不删除本地日志**; 归档是新增副本, 不是搬运。
  · 幂等: R2 上已有同月对象(HEAD 200)默认跳过, `--force` 才覆盖。
  · 上传后 HEAD 核对大小一致, 不一致按失败退非零。
  · 默认只归档「上一个自然月」(当前月还在写入, 不归档); 历史补档用 --month 显式指定。
  · --dry-run 只打印计划, 不打包不上传。

【包内容】sim_trade_*.jsonl(该月日期后缀)+ MANIFEST.txt(每月文件名 + sha256 + 大小),
  便于 5 年后独立校验,不依赖数据库。

【用法】
  python3 scripts/archive_sim_trade_logs.py --repo /home/ubuntu/code/trade-data --dry-run
  python3 scripts/archive_sim_trade_logs.py --repo /home/ubuntu/code/trade-data
  python3 scripts/archive_sim_trade_logs.py --repo ... --month 202611
【退出码】0=已归档(或 dry-run/R2 已有同月对象跳过); 1=上传/校验失败 或 该月无日志
  (2026-12-03 F4 返修: 空月 = 留存断档, 必须非零让调用方告警, 不再静默当成功); 2=参数/环境错误。
【生产挂载】本批次不安装云上 timer; 建议每月 1 日 23:10(避开 23:00 窗口内任务)挂一次,
  安装命令见 /tmp/impl-report-sim-batch1.md 与 docs 说明。未挂载 = 本脚本不会自动跑。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).absolute().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from pick_repo import data_root  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
KEY_TMPL = "sim_trade_logs/{month}/sim_trade_logs_{month}.tar.gz"


def prev_month(now: datetime) -> str:
    y, m = now.year, now.month - 1
    if m == 0:
        y, m = y - 1, 12
    return f"{y:04d}{m:02d}"


def collect_month_files(log_dir: Path, month: str) -> list[Path]:
    """收集该月日志:模拟交易运行/触发器日志 + 执行合规审计(exec_audit_*, G14)
    + 券商 IO 日志(exec_broker_io_YYYYMM, 批 7)。

    合规审计与券商 IO 日志(R4 私密面)同样受 NOTES §48 AO 5 年留存约束,
    与 sim_trade_*.jsonl 一起打包归档;只归档不删本地(§25)。
    """
    out = []
    if not log_dir.is_dir():
        return out
    paths = sorted(log_dir.glob("sim_trade_*.jsonl")) + sorted(log_dir.glob("exec_audit_*.jsonl"))
    for p in paths:
        parts = p.stem.rsplit("_", 1)
        if len(parts) == 2 and len(parts[1]) == 8 and parts[1].isdigit() and parts[1][:6] == month:
            out.append(p)
    # 券商 IO 日志按月滚动(stem 后缀 = YYYYMM),与按日日志的匹配规则不同。
    for p in sorted(log_dir.glob("exec_broker_io_*.jsonl")):
        if p.stem.rsplit("_", 1)[-1] == month:
            out.append(p)
    return out


def build_archive(files: list[Path], out_path: Path) -> dict:
    """打包 tar.gz + MANIFEST.txt; 返回 manifest 字典(供日志/断言)。"""
    entries = []
    with tarfile.open(out_path, "w:gz") as tar:
        for p in files:
            data = p.read_bytes()
            entries.append({"name": p.name, "bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest()})
            tar.add(p, arcname=p.name)
        manifest = json.dumps({"schema": 1, "files": entries, "count": len(entries)},
                              ensure_ascii=False, indent=2, sort_keys=True).encode()
        info = tarfile.TarInfo("MANIFEST.txt")
        info.size = len(manifest)
        info.mtime = int(datetime.now(TZ).timestamp())
        tar.addfile(info, io.BytesIO(manifest))
    return {"count": len(entries), "files": entries}


def upload_archive(local: Path, key: str) -> tuple[bool, str]:
    """PUT 到私有备份桶 + HEAD 核对大小。返回 (ok, detail)。"""
    import upload_r2 as ur
    data = local.read_bytes()
    status, body = ur.s3_request("PUT", key, data, bucket=ur.BACKUP_BUCKET)
    if status != 200:
        return False, f"PUT {key} status={status} {body[:200]!r}"
    hstatus, _etag, clen = ur.s3_head(key, bucket=ur.BACKUP_BUCKET, with_len=True)
    if hstatus != 200:
        return False, f"HEAD {key} status={hstatus}"
    if clen is not None and int(clen) != len(data):
        return False, f"HEAD {key} length={clen} != local {len(data)}"
    return True, f"{ur.BACKUP_BUCKET}/{key} {len(data)}B"


def object_exists(key: str) -> bool:
    import upload_r2 as ur
    status, _etag, _clen = ur.s3_head(key, bucket=ur.BACKUP_BUCKET, with_len=True)
    return status == 200


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="模拟交易日志月度归档到 R2(sim_trade_logs/YYYYMM/)")
    ap.add_argument("--repo", default=str(data_root()), help="数据仓根(含 data/logs)")
    ap.add_argument("--month", default=None, help="待归档月 YYYYMM(默认上一个自然月)")
    ap.add_argument("--log-dir", default=None, help="日志目录(默认 <repo>/data/logs)")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划, 不打包不上传")
    ap.add_argument("--force", action="store_true", help="R2 已有同月对象时仍覆盖")
    ap.add_argument("--now", default=None, help="注入当前时间 ISO(测试冻结时钟用)")
    args = ap.parse_args(argv)

    now = datetime.fromisoformat(args.now).astimezone(TZ) if args.now else datetime.now(TZ)
    if args.month:
        if len(args.month) != 6 or not args.month.isdigit():
            print(f"ARCHIVE_ERROR 非法 --month={args.month}(需 YYYYMM)")
            return 2
        month = args.month
        if month >= now.strftime("%Y%m"):
            print(f"ARCHIVE_ERROR --month={month} 不是已结束月份(当前 {now:%Y%m}), 拒绝归档未完成月")
            return 2
    else:
        month = prev_month(now)

    log_dir = Path(args.log_dir) if args.log_dir else Path(args.repo) / "data" / "logs"
    files = collect_month_files(log_dir, month)
    key = KEY_TMPL.format(month=month)
    print(f"ARCHIVE_PLAN month={month} files={len(files)} key={key}")
    if not files:
        # F4(2026-12-03): 空月 = 该月日志缺失(停写/漏轮转), 5 年留存出现断档 ⇒ 非零交付调用方告警。
        print(f"ARCHIVE_NO_LOGS {month} 没有 sim_trade 日志(不造空包; 空月=留存断档, rc=1)")
        return 1
    total = sum(p.stat().st_size for p in files)
    print(f"  log_dir={log_dir} total_bytes={total}")
    for p in files[:5]:
        print(f"  - {p.name} {p.stat().st_size}B")
    if len(files) > 5:
        print(f"  ... 另有 {len(files) - 5} 个文件")
    if args.dry_run:
        print("ARCHIVE_DRY_RUN 未打包未上传")
        return 0

    try:
        if not args.force and object_exists(key):
            print(f"ARCHIVE_SKIP R2 已有 {key}(加 --force 覆盖)")
            return 0
    except Exception as exc:  # noqa: BLE001 - 无法判定时宁可停, 不盲目覆盖
        print(f"ARCHIVE_ERROR 检查 R2 对象失败, 不上传(避免盲覆盖): {type(exc).__name__}: {exc}")
        return 2

    with tempfile.TemporaryDirectory(prefix="simlogs-") as tmp:
        out = Path(tmp) / f"sim_trade_logs_{month}.tar.gz"
        manifest = build_archive(files, out)
        print(f"  archive={out.name} {out.stat().st_size}B files={manifest['count']}")
        try:
            ok, detail = upload_archive(out, key)
        except Exception as exc:  # noqa: BLE001
            print(f"ARCHIVE_FAIL 上传异常: {type(exc).__name__}: {exc}")
            return 1
        if not ok:
            print(f"ARCHIVE_FAIL {detail}")
            return 1
        print(f"ARCHIVE_OK {detail} files={manifest['count']} (本地日志未删除)")
    return 0


if __name__ == "__main__":
    sys.exit(main())