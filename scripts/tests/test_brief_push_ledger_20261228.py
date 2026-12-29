# -*- coding: utf-8 -*-
"""brief_push 邮件外发必须进 alert_ledger 台账(2026-12-28,告警排障调研后固化的守卫测试)。

背景(docs/ops/alert-triage-20261228.md C.1 结论更正):调研报告曾判定
brief_push.py `_send_email`「绕过 notify.py 直发、不进 alert_ledger」。实测(打桩,
零真实外发)证明该结论不成立——brief_push.py push_email 运行时
`from notify import _send_email`,而 notify.py 底部(W1-L1 度量层,23f3304a0)
有 `_send_email = _ledger_email_dispatch` 重绑定,直调(depth==0)会记
「单渠道」台账一条,notify.py:829-830 注释明确把 brief_push 列为覆盖对象。

本文件不改变任何源码行为,只把这一覆盖**固化为断言**,防未来重构(删重绑定/
绕包装直 import core)让缺口真开。自测红线:全程打桩,零真实外发
(monkeypatch smtplib.SMTP_SSL 触发即 AssertionError,双保险)。

台账行字段名集合来源:本机活跃树真实台账样本实测
(trade-data/data/alerts/alert_ledger.jsonl 尾行,2026-12-28 20:58:59):
  {"ts","tree","tier","key","subject","channels","source","group"}
"""
from __future__ import annotations

import json
import smtplib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))

import brief_push  # noqa: E402
import notify  # noqa: E402


# 真实台账样本行的字段名集合(本机活跃树实测,见 docstring;CI 上以同一构造函数
# _record_ledger 产出,字段集恒一致)
REAL_LEDGER_FIELDS = {"ts", "tree", "tier", "key", "subject", "channels", "source", "group"}

DATE = "20261228"  # 固定测试日期(push 流程校验 date==brief.meta.date; main 用例须显式传 --date)


def _smtp_never_called(*a, **k):  # pragma: no cover - 触发即测试红
    raise AssertionError("测试红线被破:发生了真实 SMTP 外发")


@pytest.fixture
def smtp_guard(monkeypatch):
    """零真实外发双保险:任何真实 SMTP 连接尝试立即 AssertionError。"""
    monkeypatch.setattr(smtplib, "SMTP_SSL", _smtp_never_called)


@pytest.fixture
def email_stub(monkeypatch):
    """打桩 notify._send_email_core(W1-L1 包装体调模块级全局,支持 patch)。

    先证明桩生效:调用即计数,返回 True;配合 smtp_guard,真实网络发送恒为 0。
    """
    calls: list[dict] = []

    def fake_core(subject, body, dry_run=False, to=None, from_prefix=None):
        calls.append({"subject": subject, "to": to, "from_prefix": from_prefix,
                      "dry_run": dry_run})
        return True

    monkeypatch.setattr(notify, "_send_email_core", fake_core)
    return calls


@pytest.fixture
def ledger_tmp(tmp_path, monkeypatch):
    """台账落 tmp(REPO env 推导 notify._ledger_path),测试零生产写入。"""
    monkeypatch.setenv("REPO", str(tmp_path))
    return tmp_path / "data" / "alerts" / "alert_ledger.jsonl"


def _brief() -> dict:
    return {
        "meta": {"date": DATE, "direction": "震荡偏多", "range": "3380-3450"},
        "text": {"review": "守卫测试正文", "risk": "无"},
        "disclaimer": "仅供研究",
    }


def _read_ledger(p: Path) -> list[dict]:
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_wrapper_binding_intact():
    """结构守卫:notify._send_email 必须是台账包装版(重绑定在位)。

    notify.py 底部 `_send_email = _ledger_email_dispatch`;若被删,brief_push 的
    `from notify import _send_email` 会拿到裸版 → 邮件外发脱台账(缺口真开)。
    """
    assert notify._send_email is notify._ledger_email_dispatch
    # 包装体委托的 core 名必须可 patch(本测试的打桩依赖,也防包装被改成闭包捕获)
    assert notify._send_email_core is not None


def test_email_subscriber_writes_ledger(smtp_guard, email_stub, ledger_tmp):
    """自测1:有 email 订阅者 → 发送 1 次(桩内)+ 台账写 1 行 + 零真实外发。"""
    ok = brief_push.push_email({"email": "probe@example.com"}, _brief(), DATE, dry_run=False)

    assert ok is True
    assert len(email_stub) == 1  # 发送核心被调 1 次(成功不重试)
    assert email_stub[0]["to"] == "probe@example.com"
    assert email_stub[0]["dry_run"] is False
    # smtp_guard 未触发(否则已 AssertionError)= 真实网络发送 0 次

    rows = _read_ledger(ledger_tmp)
    assert len(rows) == 1
    row = rows[0]
    # 台账行字段名与真实台账样本逐字段一致(自测3)
    assert set(row.keys()) == REAL_LEDGER_FIELDS
    # 不污染告警统计:速递不是告警,tier=notice(非 critical/warning)
    assert row["tier"] == "notice"
    assert row["channels"]["email"] is True
    assert row["channels"]["feishu"] is False
    assert "[每日速递]" in row["subject"]
    assert DATE in row["subject"]
    assert row["tree"] == str(ledger_tmp.parents[2])  # REPO env 推导


def test_email_send_failure_no_ledger(smtp_guard, monkeypatch, ledger_tmp):
    """发送失败(未实际外发)= 不记台账(_record_ledger「实际外发」口径)。"""
    monkeypatch.setattr(notify, "_send_email_core",
                        lambda *a, **k: False)
    ok = brief_push.push_email({"email": "probe@example.com"}, _brief(), DATE, dry_run=False)
    assert ok is False
    assert _read_ledger(ledger_tmp) == []


def test_dry_run_no_ledger(smtp_guard, email_stub, ledger_tmp):
    """dry-run 契约:不写台账(与 latest.md / write_alert 同口径)。"""
    ok = brief_push.push_email({"email": "probe@example.com"}, _brief(), DATE, dry_run=True)
    assert ok is True
    assert email_stub[0]["dry_run"] is True
    assert _read_ledger(ledger_tmp) == []


def test_no_email_field_no_send(smtp_guard, email_stub, ledger_tmp):
    """订阅者无 email 字段 → 不发送、不记台账。"""
    ok = brief_push.push_email({}, _brief(), DATE, dry_run=False)
    assert ok is False
    assert email_stub == []
    assert _read_ledger(ledger_tmp) == []


def test_main_no_subscribers_zero_change(smtp_guard, email_stub, ledger_tmp,
                                         tmp_path, monkeypatch):
    """自测2:无订阅者 → 零变化(不发邮件、不记台账、既有 state 行为不变)。

    main 级回归:fetch_recipients 返回 [] 时只有飞书通道(打桩),email 桩零调用。
    """
    brief_file = tmp_path / "daily_brief.json"
    brief_file.write_text(json.dumps(_brief(), ensure_ascii=False), encoding="utf-8")
    state_file = tmp_path / "brief_push_state.json"
    monkeypatch.setattr(brief_push, "BRIEF_FILE", brief_file)
    monkeypatch.setattr(brief_push, "STATE_FILE", state_file)
    monkeypatch.setattr(brief_push, "is_trading_day", lambda d: True)
    monkeypatch.setattr(brief_push, "fetch_recipients", lambda cfg, dry_run=False: [])
    feishu_calls: list[dict] = []
    monkeypatch.setattr(brief_push, "push_feishu",
                        lambda b, d, dry_run=False:
                        feishu_calls.append({"d": d}) or True)
    # 时敏冻结(L51/L52,tests-freeze-today-must-inject):main 的 --date 默认取
    # datetime.now()(真实「今天」),不注入则真实当天≠brief.meta.date 时必红(跨日红,
    # 12-29 实测: 20261228 != 20261229)。用被测 CLI 自带的注入通道 --date 钉住,
    # 与 DATE 常量同源,零真实当天依赖。
    # [integration-20261229 冲突解决记录] r2-channel-fix(cbc41ff96) 与
    # brief-date-fix(d5fb71994) 各自独立完成同一修复,代码行完全一致,仅注释措辞
    # 不同;本块合并两侧注释,代码取 brief-date-fix 侧(与冲突块外共用行一致)。
    monkeypatch.setattr(sys, "argv", ["brief_push.py", "--date", DATE])

    rc = brief_push.main()

    assert rc == 0
    assert email_stub == []            # 零邮件外发
    assert _read_ledger(ledger_tmp) == []  # 零台账行
    assert len(feishu_calls) == 1      # 既有飞书播报行为不变
    # 防重复 state 仍写(既有行为回归)
    assert json.loads(state_file.read_text(encoding="utf-8"))["pushed"] == DATE
