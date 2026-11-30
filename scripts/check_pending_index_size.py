#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_pending_index_size.py — 任务索引体量 WARN 机检(2026-11-30,P3-6)。

背景: `docs/pending-features-index.md` 曾 634KB,顶部堆了多段「最近更新(前)」滚动日志。
2026-11-30 已把顶部历史段整体迁到 `docs/ops/pending-index-archive-20261130.md`(§5.3
核心保留),并加本机检防回涨。

规则(来源 /tmp/healthcheck-20261130-e.md P3-6):
  - 索引文件 > 300KB,或
  - 顶部「最近更新(前)」段数 > 5
  ⇒ 输出 WARN(**默认不阻断**,提示把历史滚动段迁进 docs/ops/ 归档)。

用法:
  python3 scripts/check_pending_index_size.py [--root <repo>] [--strict]
    --root    仓库根(默认脚本所在目录的上级)
    --strict  WARN 时退出码 1(供想当硬闸门的调用方使用;CI 默认非阻断)
  退出码: 0=通过或仅 WARN(默认);1=--strict 下有 WARN。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REL_PATH = Path("docs/pending-features-index.md")
MAX_BYTES = 300 * 1024
MAX_HISTORY_SECTIONS = 5
HISTORY_PREFIX = "> **最近更新(前)**"


def scan(index_path: Path) -> dict:
    raw = index_path.read_bytes()
    text = raw.decode("utf-8")
    sections = sum(1 for line in text.splitlines() if line.startswith(HISTORY_PREFIX))
    return {"path": index_path, "bytes": len(raw), "sections": sections}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="pending 索引体量 WARN 机检")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--strict", action="store_true", help="WARN 时退出码 1")
    args = ap.parse_args(argv)

    index_path = Path(args.root) / REL_PATH
    if not index_path.exists():
        print(f"FAIL: 索引文件不存在: {index_path}")
        return 1

    st = scan(index_path)
    warns = []
    if st["bytes"] > MAX_BYTES:
        warns.append(f"文件 {st['bytes']:,}B > {MAX_BYTES:,}B(300KB)")
    if st["sections"] > MAX_HISTORY_SECTIONS:
        warns.append(
            f"「最近更新(前)」段 {st['sections']} 段 > {MAX_HISTORY_SECTIONS} 段"
        )

    if not warns:
        print(
            f"✓ pending 索引体量检查通过(文件 {st['bytes']:,}B ≤ {MAX_BYTES:,}B,"
            f"历史段 {st['sections']} ≤ {MAX_HISTORY_SECTIONS})"
        )
        return 0

    print("WARN: pending 索引体量超标 —— " + ";".join(warns))
    print(
        "  处置:把顶部「最近更新 / 最近更新(前)」历史滚动段整体迁进 "
        "docs/ops/pending-index-archive-<日期>.md(原文逐字保留,索引只留指针),"
        "必要时再瘦身已完成/已排除的表格行。"
    )
    return 1 if args.strict else 0


if __name__ == "__main__":
    sys.exit(main())