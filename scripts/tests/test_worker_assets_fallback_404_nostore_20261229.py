# -*- coding: utf-8 -*-
"""#463(2026-12-29) worker /data/ 路由「R2 失败回退 ASSETS 也 404」的缓存语义机检。

背景: adminops 模拟持仓瞬态清空事故——R2 读失败回退 ASSETS 产生的 404 响应带了可缓存
Cache-Control(如 public, max-age=3600), 瞬态故障期的假 404 被浏览器/中间层按 TTL 存住,
R2 恢复后页面 30s 自动刷新仍命中旧 404, 把瞬态失败放大成「持久空数据」。

覆盖断言:
  ① R2 读失败(R2_BUCKET.get 返回 null=404)+ ASSETS 也 404 → 响应 404 且
     Cache-Control == 'no-store, max-age=0'(不可缓存, 修复生效);
  ② R2 读失败 + ASSETS 真兜到文件(200) → 响应 200 且 Cache-Control 仍按 TTL 可缓存
     (兜底成功路径行为不变, simtrade.json 属 LOW_FREQ 默认 3600);
  ③ R2 正常返回对象 → 主路径不受影响, 200 + 可缓存 Cache-Control。

说明: 被测 worker/headers.js 是线上同一份实现(node 直接 import 具名导出, §5.4⑦ 不写复刻
副本); 全部 mock 注入, 本文件无网络、无外发、零真实告警链路。
"""
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HEADERS_JS = ROOT / "worker" / "headers.js"

# 三个场景一次 node 进程跑完, 减少子进程开销; 场景由 JSON 注入描述。
RUNNER = """
// Cloudflare Workers 运行时 API 桩(node 环境没有): 边缘缓存全 miss / put 落空。
globalThis.caches = { default: { match: async () => undefined, put: async () => {} } };
const { pathToFileURL } = await import('node:url');
// node -e 下 argv 布局随版本漂移, 取末位参数并转 file URL 稳定导入
const mod = await import(pathToFileURL(process.argv[process.argv.length - 1]).href);
async function run(scenario) {
  const url = 'https://ss.fx8.store/data/simtrade.json';
  const env = {
    R2_BUCKET: {
      get: async () => scenario.r2 === 'ok'
        ? { body: '{"ok":1}', httpEtag: '"etag-x"', httpMetadata: {}, writeHttpMetadata: h => h.set('content-type', 'application/json') }
        : null,
    },
    ASSETS: { fetch: async () => scenario.assets === '200' ? new Response('{}', { status: 200 }) : new Response('nf', { status: 404 }) },
  };
  const ctx = { waitUntil: () => {} };
  const res = await mod.default.fetch(new Request(url), env, ctx);
  return { status: res.status, cc: res.headers.get('cache-control') };
}
const out = [];
out.push(['fallback404', await run({ r2: 'miss', assets: '404' })]);
out.push(['fallback200', await run({ r2: 'miss', assets: '200' })]);
out.push(['r2hit', await run({ r2: 'ok', assets: '404' })]);
console.log(JSON.stringify(Object.fromEntries(out)));
"""

CASES = [
    # (场景, 期望 status, 期望 Cache-Control, 说明)
    ("fallback404", 404, "no-store, max-age=0", "R2 失败+ASSETS 404 → 假 404 不可缓存(#463 修复)"),
    ("fallback200", 200, "public, max-age=3600", "ASSETS 真兜到文件 → 仍按 TTL 可缓存(行为不变)"),
    ("r2hit", 200, "public, max-age=3600", "R2 主路径不受影响"),
]


def _run_node():
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", RUNNER, "--", str(HEADERS_JS)],
        capture_output=True, text=True, timeout=60, cwd=str(ROOT),
        check=False,
    )
    assert proc.returncode == 0, f"node runner 失败: {proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("scenario,expect_status,expect_cc,why", CASES)
def test_assets_fallback_cache_control(scenario, expect_status, expect_cc, why):
    result = _run_node()[scenario]
    assert result["status"] == expect_status, f"{scenario}: status={result['status']} 期望 {expect_status} ({why})"
    assert result["cc"] == expect_cc, f"{scenario}: cache-control={result['cc']!r} 期望 {expect_cc!r} ({why})"
