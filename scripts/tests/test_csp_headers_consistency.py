"""CSP connect-src 两份登记点一致性守卫(§22 数据一致性铁律)。

背景: 同一份 CSP 存在两处副本——
  - worker/headers.js   (run_worker_first=true 时实际下发的那份)
  - static-site/_headers(纯 assets 模式回退, MaoziYun/GitHub Pages 不解析)
#133(2026-09-30)曾因两份白名单不一致翻车;2026-11-29 #326 fetchJSON 失败阶梯引入
`https://ssd.fx8.store/<key>` 第三腿(主站整域挂掉时最后一级)但漏配 connect-src,
console 洁净度哨兵每轮记违规并阻断发版。本测试机检:
  ① 两份 connect-src 指令逐字一致(顺序+内容);
  ② ssd 兜底域在 connect-src 白名单内(防再被当"过时残留"删掉)。

判据只看 directive 本身, 不锁整条策略的其它 directive(避免无关改动误伤)。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HEADER_NAME = "Content-Security-Policy-Report-Only"


def _worker_policy() -> str:
    text = (ROOT / "worker" / "headers.js").read_text(encoding="utf-8")
    for line in text.splitlines():
        if f'"{HEADER_NAME}"' in line and ': "' in line:
            return line.split(': "', 1)[1].rsplit('",', 1)[0]
    raise AssertionError("worker/headers.js 未找到 CSP 头定义")


def _headers_policy() -> str:
    text = (ROOT / "static-site" / "_headers").read_text(encoding="utf-8")
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(f"{HEADER_NAME}:"):
            return s.split(":", 1)[1].strip()
    raise AssertionError("static-site/_headers 未找到 CSP 头定义")


def _directive(policy: str, name: str) -> str:
    for part in policy.split(";"):
        part = part.strip()
        if part == name or part.startswith(name + " "):
            # 归一化连续空白, 避免排版差异误判
            return " ".join(part.split())
    raise AssertionError(f"策略中缺少 {name} 指令")


def test_connect_src_two_copies_identical():
    worker = _directive(_worker_policy(), "connect-src")
    headers = _directive(_headers_policy(), "connect-src")
    assert worker == headers, (
        "worker/headers.js 与 static-site/_headers 的 connect-src 不一致(§22):\n"
        f"  worker: {worker}\n  _headers: {headers}"
    )


def test_ssd_fallback_origin_whitelisted():
    tokens = set(_directive(_worker_policy(), "connect-src").split())
    assert "https://ssd.fx8.store" in tokens, (
        "connect-src 缺 https://ssd.fx8.store —— app.js fetchJSON #326 失败阶梯第三腿"
        "会直连该 R2 公开桶域, 缺失会让 console 洁净度哨兵记 CSP 违规并阻断发版"
    )
