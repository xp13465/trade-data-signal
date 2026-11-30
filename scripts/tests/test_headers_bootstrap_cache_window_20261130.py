# -*- coding: utf-8 -*-
"""首屏引导 JSON 收盘后缓存窗口机检(P3-1, 2026-11-30)。

覆盖断言:
  ① 窗口判定(北京时间 UTC+8): 周末全天 / 工作日 17:00-次日 08:30 = 收盘后窗口; 其余(含盘中)= 非窗口;
  ② 引导数据三件(boot/overview/signals_today)在窗口内 dataCacheTtl=300, 盘中=0(维持 no-store);
     其他文件(TTL 60/600/3600)不受本窗口影响。

说明: 被测算的 worker/headers.js 是线上同一份实现(node 导入具名导出, §5.4⑦ 不写复刻副本);
    全部时间以固定 UTC 毫秒注入(不取 today/now, L51 冻结运行日); 本文件无网络、无外发。
"""
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

CASES = [
    # (UTC 毫秒, 期望窗口内?, 说明)
    ("Date.UTC(2026,10,30,9,0)", True, "周一 北京 17:00 整 → 收盘后窗口开始"),
    ("Date.UTC(2026,10,30,8,59)", False, "周一 北京 16:59 → 盘中(非窗口)"),
    ("Date.UTC(2026,10,30,0,30)", False, "周一 北京 08:30 → 盘前已经开窗边界(非窗口)"),
    ("Date.UTC(2026,10,30,0,29)", True, "周一 北京 08:29 → 收盘后窗口"),
    ("Date.UTC(2026,10,30,4,0)", False, "周一 北京 12:00 → 盘中(非窗口)"),
    ("Date.UTC(2026,11,5,4,0)", True, "周六 北京 12:00 → 周末全天窗口"),
    ("Date.UTC(2026,11,6,4,0)", True, "周日 北京 12:00 → 周末全天窗口"),
    ("Date.UTC(2026,11,4,16,0)", True, "周五北京 24:00=周六 00:00 → 周末窗口"),
]


def _node_json(js):
    node = subprocess.run(["node", "--input-type=module", "-e", js], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=60)
    assert node.returncode == 0, "node 执行 worker/headers.js 失败:\n" + node.stderr
    lines = [ln for ln in node.stdout.strip().splitlines() if ln.startswith("{")]
    assert lines, "无 JSON 输出: " + node.stdout
    return json.loads(lines[-1])


def test_closed_window_boundaries():
    js = "import('./worker/headers.js').then(m=>{const out={};" + "".join(
        f"out[{json.dumps(expr)}]=m.isBeijingClosedWindow({expr});" for expr, _, _ in CASES
    ) + "console.log(JSON.stringify(out));});"
    got = _node_json(js)
    mismatches = []
    for expr, expected, note in CASES:
        if bool(got.get(expr)) != expected:
            mismatches.append(f"{note}: 期望 {expected} 实得 {got.get(expr)}")
    assert not mismatches, "收盘后窗口判定不符:\n" + "\n".join(mismatches)


def test_bootstrap_ttl_window_vs_market_hours():
    closed = 1796029200000  # 2026-11-30 09:00 UTC = 北京 17:00(收盘后窗口)
    open_ = 1796005800000   # 2026-11-30 02:30 UTC = 北京 10:30(盘中)
    js = (
        "import('./worker/headers.js').then(m=>{"
        "const probes=['/data/boot.json','/data/overview.json','/data/signals_today.json',"
        "'/data/summary.json','/data/overfit_monitor.json','/data/industry-5y-indices/x.json'];"
        "const out={};"
        "for(const p of probes){out[p]={closed:m.dataCacheTtl(p," + str(closed) + "),"
        "open:m.dataCacheTtl(p," + str(open_) + ")};}"
        "console.log(JSON.stringify(out));});"
    )
    got = _node_json(js)
    boot = ["/data/boot.json", "/data/overview.json", "/data/signals_today.json"]
    for p in boot:
        assert got[p]["closed"] == 300, f"{p} 收盘后窗口应为 300s, 实得 {got[p]['closed']}"
        assert got[p]["open"] == 0, f"{p} 盘中应保持 no-store(0), 实得 {got[p]['open']}"
    # 其他文件档位不受窗口影响
    assert got["/data/summary.json"]["closed"] == 60
    assert got["/data/summary.json"]["open"] == 60
    assert got["/data/overfit_monitor.json"]["closed"] == 600
    assert got["/data/industry-5y-indices/x.json"]["closed"] == 3600