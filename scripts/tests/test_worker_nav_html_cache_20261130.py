# -*- coding: utf-8 -*-
"""导航页缓存规则回归(2026-11-30, 域 D P3-2)。

背景: /guide /about /privacy /trade_sim /databrief 等无扩展名导航页原先不匹配
worker/headers.js 的 HTML 规则, 落兜底 `private, no-cache, must-revalidate` —— 头部行为
取决于 CF 静态资源解析路径, 不确定(体检实测首访 MISS / 二访 HIT 混合); 显式并入 HTML 入口
规则(no-store)后行为确定、与 index 同口径。

本测试是静态形状守卫(不是运行时): worker/headers.js 是 ES module + 依赖 CF 运行时,
本仓库 pytest 环境无法直接执行; 运行时行为由发版后 curl 头验收(报告证据)。因此这里锁:

  1. 5 个导航页(无扩展名 + .html)出现在「与 /index.html 同一条」CACHE_RULES 规则块内
     (first-match-wins ⇒ 必须在兜底规则之前; 同块 = 同一 cc 语义);
  2. 该块 cc 必须包含 no-store(与 index 同口径);
  3. static-site/_headers(CF Pages 纯 assets 回退实现)必须同样列出这 5 个页面,
     防两份实现漂移(§22 一致性)。

§10.8 边界声明: 不测 CF 运行时路径解析(/guide → guide.html 的 html handling)、不测
Cache-Control 在边缘的实际命中率 —— 前者是平台行为, 后者由线上 curl 证据用例覆盖。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NAV_PAGES = ["guide", "about", "privacy", "trade_sim", "databrief"]


def _html_rule_block() -> str:
    """取出 worker/headers.js 中包含 p === '/index.html' 的那条规则对象文本。"""
    js = (REPO / "worker" / "headers.js").read_text(encoding="utf-8")
    start = js.find("const CACHE_RULES = [")
    assert start != -1, "worker/headers.js 未找到 CACHE_RULES"
    # 规则以 `{ match:` 开头, 取下一条规则前的文本作为当前块
    blocks = re.split(r"\n\s*\{\s*\n", js[start:])
    for b in blocks:
        if "p === '/index.html'" in b:
            return b
    raise AssertionError("CACHE_RULES 中没有包含 p === '/index.html' 的 HTML 入口规则")


def test_nav_pages_in_html_rule_with_no_store():
    block = _html_rule_block()
    m = re.search(r"/\^\\/\(\?:([^)]*)\)\(\?:\\\.html\)\?\$/", block)
    assert m, "HTML 入口规则内未找到导航页正则 /^\\/(?:guide|about|privacy|trade_sim|databrief)(?:\\.html)?$/"
    listed = m.group(1).split("|")
    for p in NAV_PAGES:
        assert p in listed, f"导航页 {p} 未并入 HTML 入口规则(会落兜底 private/no-cache)"
    assert "no-store" in block, "HTML 入口规则 cc 必须 no-store(与 index 同口径)"
    # 兜底规则必须排在 HTML 规则之后(first-match-wins)
    js = (REPO / "worker" / "headers.js").read_text(encoding="utf-8")
    html_pos = js.find("p === '/index.html'")
    fallback_pos = js.find("match: () => true")
    assert fallback_pos > html_pos > 0, "兜底规则必须位于 HTML 入口规则之后"


def test_static_headers_lists_nav_pages():
    txt = (REPO / "static-site" / "_headers").read_text(encoding="utf-8")
    for p in NAV_PAGES:
        for path in (f"/{p}", f"/{p}.html"):
            assert re.search(rf"^{re.escape(path)}$", txt, re.M), (
                f"static-site/_headers 缺 {path}(与 worker/headers.js 漂移)"
            )