# -*- coding: utf-8 -*-
"""#392 「总盈亏」逐笔构成弹窗 离线浏览器实测(同构对账验证器, 2026-12-16)。

⚠️ 本文件**不是 pytest 用例**(文件名不以 test_ 开头 ⇒ CI 不收集):
   CI 的 quality-gate 环境没有浏览器, 浏览器实测只能本机手动跑、把输出当证据贴进报告
   (先例: ui_fund_screener_verification.py / ops/monitoring/tests/healthcheck-ui-20261110.mjs)。
   跑法: python3 scripts/tests/simtrade_pnl_breakdown_verification_20261216.py

验证什么(派单 #392 证据用例):
  ① 点 calc 卡「总盈亏」→ modal 出现, 行数=已平仓笔数, 合计=卡片同源 summary 数字
  ② 点 real 卡 → 同标的行数字与 calc 不同(两口径可分辨)且与导出 JSON 逐位一致
  ③ 键盘可达: 数字可聚焦、Enter 也能开
  ④ 移动端可用(390px 视口, admin 页手机上要看)
  ⑤ 无明细数据不弹窗不报错: 旧版 JSON(无 closed_positions 字段) / 新账本 0 笔

数据同构: fixture 由**真实导出链路**生成(test_export_sim_trade 的种子 DB 走
export_sim_trade.py), 不是手搓 JSON——导出端形状改了这里会跟着红(§5.4⑦ 同构对账)。
所有请求路由拦截, 零外发。
"""
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "tests"))

import export_sim_trade as exp  # noqa: E402
from test_export_sim_trade import _seed_two_closed  # noqa: E402  真实种子(2 平仓+1 未平仓)


def _chromium_fallback():
    """playwright 自带浏览器不可用时按已知位置找(先例 ui_fund_screener_verification)。"""
    import glob
    import os
    candidates = (
        glob.glob(os.path.expanduser(
            "~/Library/Caches/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))
        + glob.glob(os.path.expanduser(
            "~/Library/Caches/ms-playwright/chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium"))
        + ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    )
    return next((c for c in candidates if Path(c).exists()), None)


def main() -> int:
    from playwright.sync_api import sync_playwright, expect

    checks = 0

    def ok(name):
        nonlocal checks
        checks += 1
        print("PASS " + name)

    with tempfile.TemporaryDirectory(prefix="pnl-breakdown-verify-") as tmp:
        tmp = Path(tmp)
        ledger = tmp / "sim.db"
        _seed_two_closed(ledger)
        fixture_path = tmp / "simtrade.json"
        exp.main(["--db", str(ledger), "--out", str(fixture_path),
                  "--etf-db", str(tmp / "no-etf.db"), "--log-dir", str(tmp / "logs")])
        payload = json.loads(fixture_path.read_text(encoding="utf-8"))
        assert payload["closed_positions"], "fixture 生成异常: 无已平仓明细"
        # 旧版 JSON(无 closed_positions 字段, 上线间隙/缓存旧版)——前端不得弹窗也不得报错
        old_payload = {k: v for k, v in payload.items() if k != "closed_positions"}
        # 新账本 0 笔(closed_positions 空数组 + summary n=0)
        empty_payload = json.loads(json.dumps(payload))
        empty_payload["closed_positions"] = []
        for caliber in ("calc", "real"):
            empty_payload["summary"][caliber].update({"n": 0, "n_total_signals": 0, "total_profit": 0.0})
        empty_payload["summary"]["counts"]["closed"] = 0

        now = datetime.now(timezone.utc).isoformat()
        state = {"server_time": now, "collector_status": "fresh",
                 "latest": {"collected_at": now, "checks": []}, "missing_checks": []}

        launch_kwargs = {}
        fallback = _chromium_fallback()
        with sync_playwright() as pw:
            browser = None
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception:
                if not fallback:
                    raise
                launch_kwargs["executable_path"] = fallback
                browser = pw.chromium.launch(headless=True, **launch_kwargs)
            try:
                for label, simtrade_doc in (("full", payload), ("old-json", old_payload),
                                            ("empty-closed", empty_payload)):
                    for width in (1280, 390):
                        context = browser.new_context(
                            viewport={"width": width, "height": 844},
                            has_touch=(width < 600), service_workers="block")
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        errors = []
                        page.on("pageerror", lambda e: errors.append(str(e)))

                        # ⚠️ 处理函数必须只收 1 个参数(Route): playwright 会按签名决定传
                        # (route) 还是 (route, request)——写 `def route(req, x=默认值)` 会被
                        # 当成 2 参处理函数, 第 2 参收到的不是默认值而是 Request 对象,
                        # fulfill(json=Request) 就报 "Object of type Request is not JSON
                        # serializable"(本文件首跑踩过)。要带场景数据用工厂闭包, 别用默认参数。
                        def make_route(simtrade_doc):
                            def route(req):
                                from urllib.parse import urlparse
                                u = urlparse(req.request.url)
                                if u.hostname != "offline.invalid" or req.request.method != "GET":
                                    return req.abort()
                                if u.path == "/data/simtrade.json":
                                    return req.fulfill(json=simtrade_doc)
                                if u.path.startswith("/api/ops/"):
                                    return req.fulfill(json=state if u.path == "/api/ops/state" else {})
                                if u.path in ("/admin/ops.html", "/admin/ops.js", "/admin/ops.css"):
                                    return req.fulfill(path=str(ROOT / "static-site" / u.path.lstrip("/")))
                                return req.abort()
                            return route

                        page.route("**/*", make_route(simtrade_doc))
                        page.goto("https://offline.invalid/admin/ops.html")
                        expect(page.locator("#private-shell")).to_be_visible()
                        page.locator('[data-tab="simtrade"]').click()
                        cards = page.locator("#simtrade-summary .simtrade-summary-grid .panel")
                        expect(cards.nth(0)).to_be_visible()

                        if label == "full":
                            # calc 卡 = 第 1 块, real 卡 = 第 2 块; 各自点「总盈亏」
                            for idx, caliber in ((0, "calc"), (1, "real")):
                                btn = cards.nth(idx).locator("button.metric-link")
                                expect(btn.first).to_be_visible()
                                # 数值文案确实在按钮里(点的是「总盈亏」这个数字本身)
                                assert "总盈亏" in btn.first.inner_text()
                                if caliber == "calc":
                                    # 键盘可达: 聚焦按钮 + Enter 开(比 click 先测, 证明不是只靠鼠标)
                                    btn.first.focus()
                                    page.keyboard.press("Enter")
                                else:
                                    btn.first.click()
                                dialog = page.locator("#detail-dialog")
                                expect(dialog).to_be_visible()
                                rows = dialog.locator("tbody tr")
                                expect(rows.first).to_be_visible()
                                assert rows.count() == 2, f"{caliber} 行数应=已平仓笔数 2, 实际 {rows.count()}"
                                # 合计 = 卡片同源 summary.total_profit(前端不重算)
                                total = simtrade_doc["summary"][caliber]["total_profit"]
                                summary_text = dialog.locator(".count-note").last.inner_text()
                                expected_total = ("+" if total > 0 else "") + f"{total:,.2f}".rstrip("0").rstrip(".")
                                assert expected_total in summary_text, \
                                    f"{caliber} 合计应含 {expected_total}: {summary_text}"
                                # legacy 混合口径说明进弹窗(种子买入均为旧口径)
                                assert "旧口径" in dialog.locator(".notice.warning").inner_text()
                                # 同标的行数字: calc 557 / real 552(两弹窗可分辨)
                                row_510500 = rows.nth(1).inner_text()
                                assert ("+557" if caliber == "calc" else "+552") in row_510500, \
                                    f"{caliber} 行数字: {row_510500}"
                                ok(f"{label}/{width}px {caliber} modal 行数+合计+口径可分辨")
                                page.locator("#detail-close").click()
                            # 两卡按钮都渲染为 button(键盘可达)
                            assert page.locator("#simtrade-summary button.metric-link").count() == 2
                            ok(f"{label}/{width}px 两卡均可点(button 化)")
                        else:
                            # 无明细数据: 数字必须是普通卡(div, 非 button), 点击不弹窗不报错
                            assert page.locator("#simtrade-summary button.metric-link").count() == 0, \
                                f"{label} 不该渲染可点按钮"
                            metric = page.locator("#simtrade-summary .metric", has_text="总盈亏").first
                            metric.click()
                            assert not page.locator("#detail-dialog").is_visible(), \
                                f"{label} 点击数字不得弹窗"
                            ok(f"{label}/{width}px 无明细不弹窗不报错")
                        # 页面无横向溢出(移动端可用性)
                        overflow = page.evaluate(
                            "() => document.documentElement.scrollWidth - window.innerWidth")
                        assert overflow <= 0, f"{label}/{width}px 横向溢出 {overflow}px"
                        assert errors == [], f"{label}/{width}px 页面错误: {errors}"
                        context.close()
                ok("全部场景 pageerror=0")
                print(f"OK: #392 总盈亏弹窗 DOM 实测 {checks} 项断言全过"
                      "(full calc/real × 桌面+移动 / 旧版 JSON / 0 笔空态)")
                return 0
            finally:
                browser.close()


if __name__ == "__main__":
    sys.exit(main())
