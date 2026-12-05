# -*- coding: utf-8 -*-
"""notify.py dry-run 汇总措辞回归(2026-12-05, feat/dryrun-zero-write-20261205)。

修复:dry-run 模拟成功被打印成「已发出 email/feishu」误导人读;改为
「已发出(dry-run 模拟,未真发) email/feishu」(通用 + agent-done 两处同款)。

硬约束(逐字冻结面, 只加不改):
  - 真发路径汇总行逐字不变(仍为「[notify] 汇总：已发出 <渠道>」);
  - 「已发出」连续子串必须保留(notify_sent.py 判据 + 7 个测试 stub 逐字匹配)。

本用例全程 monkeypatch send/notify_agent_done, 零真发零落盘。
"""
import notify
from notify_sent import notify_sent


def _patch_send(monkeypatch):
    monkeypatch.setattr(notify, "send",
                        lambda *a, **k: {"email": True, "feishu": True})


def _summary_line(err: str, prefix: str) -> str:
    return next(l for l in err.splitlines() if l.startswith(prefix))


def test_general_dry_run_summary_annotated(monkeypatch, capsys):
    """dry-run 汇总行带标注, 且保留「已发出」子串。"""
    _patch_send(monkeypatch)
    assert notify.main(["措辞验证", "body", "--severe", "--dry-run"]) == 0
    line = _summary_line(capsys.readouterr().err, "[notify] 汇总：")
    assert line == "[notify] 汇总：已发出(dry-run 模拟,未真发) email/feishu", line


def test_general_true_send_wording_unchanged(monkeypatch, capsys):
    """真发路径汇总行逐字不变(无追加标注)。"""
    _patch_send(monkeypatch)
    assert notify.main(["措辞验证", "body", "--severe"]) == 0
    line = _summary_line(capsys.readouterr().err, "[notify] 汇总：")
    assert line == "[notify] 汇总：已发出 email/feishu", line


def test_agent_done_dry_run_summary_annotated(monkeypatch, capsys):
    """agent-done 路径同款标注(保留 [notify][agent-done] 前缀)。"""
    monkeypatch.setattr(notify, "notify_agent_done",
                        lambda *a, **k: {"email": True, "feishu": True})
    assert notify.main(["--agent-done", "implementer-x", "摘要(dry-run)", "--dry-run"]) == 0
    line = _summary_line(capsys.readouterr().err, "[notify][agent-done] 汇总：")
    assert line == "[notify][agent-done] 汇总：已发出(dry-run 模拟,未真发) email/feishu", line


def test_notify_sent_criterion_still_true_for_annotated_line():
    """notify_sent 子串判据兼容: 标注行仍判 True(判据一字未动)。"""
    assert notify_sent("[notify] 汇总：已发出(dry-run 模拟,未真发) email/feishu\n") is True
    assert notify_sent("[notify] 汇总：已发出 email/feishu\n") is True
