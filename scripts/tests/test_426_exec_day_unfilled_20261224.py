# -*- coding: utf-8 -*-
"""#426(P2-2):真实链 15:05 summary 当日未成交告警 day_unfilled。

依据 docs/ops/alert-gap-rca-20261223.md §7 P2-2:
- `nextday_exec.py` summary 阶段 any_failed 只 log + 记 breaker,不调用 exec_alerts;
- 12-23 159059 seq1/2/3 skipped、seq5 failed,但「当日未成交」本身无告警;
- exec_alerts 原 7 类事件无「unfillable/全部 skipped」类。

证据用例(§5.7,先写后实现):
① 12-23 形状 fixture(159059 三 skip + seq5 fail)→ 捕获 day_unfilled 含 159059 与各 seq 原因;
② 正常 filled 日 → 不发;
③ 无买入计划日 → 不发;
④ day_unfilled 走 notify.py 主通道(不受 EXEC_ALERTS_ENABLED 约束),其它事件仍受开关约束。

红线:全部 tmp_path + MockBroker + subprocess 打桩,不发外网、不写生产树。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import exec_alerts  # noqa: E402
import nextday_exec as nex  # noqa: E402
from test_nextday_exec import DATE, SELL_DATE, Env  # noqa: E402

ETF = "159059"


class _Proc:
    returncode = 0
    stderr = ""


def _capture_alert_calls(monkeypatch, target=None):
    calls: list[list[str]] = []
    target = target or nex.exec_alerts
    monkeypatch.setattr(target.subprocess, "run",
                        lambda argv, **kw: (calls.append(list(argv)), _Proc())[1])
    return calls


def _skipped_rows(date=DATE, etf=ETF):
    """12-23 形状:买入 seq1/2/3 全 skipped(风控拒单 unfillable_open)+ seq5 卖出 failed。"""
    base = {"date": date, "etf_code": etf, "etf_name": "电力ETF大成", "amount": 10000,
            "shares_planned": 8900, "status": "skipped", "status_text": "已跳过",
            "remark": "风控拒单: unfillable_open", "order_price": 0.985}
    rows = [
        dict(base, seq=1, time_slot="09:15", action="buy"),
        dict(base, seq=2, time_slot="09:25", action="buy"),
        dict(base, seq=3, time_slot="14:57", action="buy"),
    ]
    rows.append({"date": date, "etf_code": etf, "etf_name": "电力ETF大成", "amount": 10000,
                 "shares_planned": 8900, "status": "failed", "status_text": "失败",
                 "remark": "交易日历不足", "seq": 5, "time_slot": "D+10 14:58",
                 "action": "sell", "order_price": None, "sell_date": SELL_DATE})
    return rows


def _subjects(calls):
    return [argv[2] for argv in calls]


# ---------------------------------------------------------------- 证据用例 ①
def test_skipped_day_emits_day_unfilled_with_etf_and_seq_reasons(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, enabled=True, scenario="low_open", step_rows=_skipped_rows())
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    out = capsys.readouterr().out

    assert "day_unfilled 告警" in out
    assert len(calls) == 1, [a[2] for a in calls]
    argv = calls[0]
    subject, body = argv[2], argv[3]
    assert "当日买入未成交" in subject
    # 标的 + 每个 seq 的 status + 原因
    assert ETF in body and "电力ETF大成" in body
    for seq in (1, 2, 3):
        assert f"seq{seq} skipped" in body
    assert "风控拒单" in body and "unfillable_open" in body
    # 通道/去重契约:critical 主通道 + 24h 每日一封 + dry-run
    assert "--severe" in argv
    assert argv[argv.index("--dedup-key") + 1] == f"exec_day_unfilled_{DATE}_all"
    assert argv[argv.index("--dedup-window") + 1] == "86400"
    assert "--dry-run" in argv
    # 双链对账说明在正文里(不重复 sim 侧同一事实)
    assert "check_sim_trade_result" in body


# ---------------------------------------------------------------- 证据用例 ②
def test_fully_filled_day_sends_no_day_unfilled(tmp_path, capsys, monkeypatch):
    env = Env(tmp_path, enabled=True, scenario="low_open")
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("place") == 0
    capsys.readouterr()
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    capsys.readouterr()
    assert not [s for s in _subjects(calls) if "当日买入未成交" in s], _subjects(calls)


# ---------------------------------------------------------------- 证据用例 ③
def test_no_buy_plan_day_sends_no_alert(tmp_path, capsys, monkeypatch):
    sell_only = [{"date": DATE, "etf_code": ETF, "etf_name": "电力ETF大成", "amount": 10000,
                  "shares_planned": 8900, "status": "pending", "status_text": "待执行",
                  "seq": 5, "time_slot": "D+10 14:58", "action": "sell",
                  "order_price": None, "sell_date": SELL_DATE}]
    env = Env(tmp_path, enabled=True, scenario="low_open", step_rows=sell_only)
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    out = capsys.readouterr().out
    assert "无当日行为行" in out
    assert calls == []


# ---------------------------------------------------------------- 证据用例 ④
def test_day_unfilled_bypasses_exec_alerts_switch(monkeypatch):
    """开关关闭(env 未设 EXEC_ALERTS_ENABLED)时:day_unfilled 仍直达 notify.py;其它事件仍被开关拦。"""
    calls = _capture_alert_calls(monkeypatch, exec_alerts)

    # 对照:普通事件在开关关闭时跳过、不触达 notify
    off = exec_alerts.send_event("order_failed", date=DATE, etf=ETF, env={})
    assert off["skipped"] is True and calls == []

    # day_unfilled:bypass_switch=True → 开关关闭也真发
    res = exec_alerts.send_event("day_unfilled", date=DATE, detail="零成交", env={},
                                 bypass_switch=True)
    assert res["skipped"] is False and res["rc"] == 0
    assert len(calls) == 1
    argv = calls[0]
    assert argv[argv.index("--dedup-key") + 1] == f"exec_day_unfilled_{DATE}_all"
    assert "--severe" in argv and "--dry-run" not in argv


def test_day_unfilled_dedup_key_daily_all_scope():
    assert exec_alerts.dedup_key("day_unfilled", DATE) == f"exec_day_unfilled_{DATE}_all"
    argv = exec_alerts.build_command("day_unfilled", date=DATE, detail="x")
    assert argv[argv.index("--dedup-key") + 1] == f"exec_day_unfilled_{DATE}_all"
    assert argv[argv.index("--dedup-window") + 1] == "86400"


# ---------------------------------------------------------------- 防误报边界
def test_all_pending_rows_send_no_alert(tmp_path, capsys, monkeypatch):
    """全部仍 pending = place 从未执行 → 零成交由 unit/漏跑告警覆盖,summary 不重复发。"""
    env = Env(tmp_path, enabled=True, scenario="low_open")
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    out = capsys.readouterr().out
    assert "均未真正执行" in out
    assert calls == []


def test_all_pending_summary_rerun_still_no_alert(tmp_path, capsys, monkeypatch):
    """F0:同日跑两遍 all-pending 都不发 —— summary 自己把 pending 标 skipped 后,
    重跑不得把「汇总跳过」误当成「真实执行过」而误发 day_unfilled。"""
    env = Env(tmp_path, enabled=True, scenario="low_open")
    calls = _capture_alert_calls(monkeypatch)
    for _ in range(2):
        assert env.run("summary", extra=["--notify-dry-run"]) == 0
        capsys.readouterr()
    assert calls == [], _subjects(calls)
    # 落的是显式「汇总跳过」标记,而非可被误判为执行的普通 skipped
    st = env.step(1)
    assert st["status"] == "skipped"
    assert st.get("summary_skipped_no_exec") is True


def test_original_reason_kept_after_summary_rewrites_status(tmp_path, capsys, monkeypatch):
    """F4:submitted/cancelled 被 summary 改 failed 会覆盖 remark,正文必须用改写前快照的原始原因。"""
    base = {"date": DATE, "etf_code": ETF, "etf_name": "电力ETF大成", "amount": 10000,
            "shares_planned": 8900, "order_price": 0.985}
    rows = [
        dict(base, seq=1, time_slot="09:15", action="buy", status="submitted",
             status_text="已报", remark="券商拒单: 价格超涨停"),
        dict(base, seq=2, time_slot="09:25", action="buy", status="cancelled",
             status_text="已撤", remark="手动撤单"),
        dict(base, seq=3, time_slot="14:57", action="buy", status="pending",
             status_text="待执行"),
    ]
    env = Env(tmp_path, enabled=True, scenario="low_open", step_rows=rows)
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    capsys.readouterr()
    hits = [a for a in calls if "当日买入未成交" in a[2]]
    assert len(hits) == 1
    body = hits[0][3]
    assert "券商拒单: 价格超涨停" in body
    assert "手动撤单" in body
    assert "15:05 汇总: 当日未完成" not in body
    # F5:正文提示卖出侧失败另有告警
    assert "order_failed" in body


def test_alert_not_sent_when_executor_disabled(tmp_path, capsys, monkeypatch):
    """AUTO_EXEC enabled=false(非写模式)时即便行非 pending 也不发,避免关闭态每天误报。"""
    env = Env(tmp_path, enabled=False, scenario="low_open", step_rows=_skipped_rows())
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    capsys.readouterr()
    assert calls == []


def test_partial_multi_etf_still_alerts_with_partial_header(tmp_path, capsys, monkeypatch):
    """多标的部分成交:只要有一只未完成仍告警,正文标题说明「N 只中 M 只未完成」。"""
    filled = {"date": DATE, "etf_code": "159023", "etf_name": "养殖ETF万家", "amount": 10000,
              "shares_planned": 8900, "status": "pending", "status_text": "待执行",
              "order_price": 1.123}
    rows = [dict(filled, seq=1, time_slot="09:15", action="buy"),
            dict(filled, seq=2, time_slot="09:25", action="buy"),
            dict(filled, seq=3, time_slot="14:57", action="buy")] + _skipped_rows(etf=ETF)
    env = Env(tmp_path, enabled=True, scenario="low_open", step_rows=rows)
    # 先 place 让 159023 成交(159059 已在 place 前被置 skipped,不会被 place 处理)
    assert env.run("place") == 0
    capsys.readouterr()
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    capsys.readouterr()
    hits = [a for a in calls if "当日买入未成交" in a[2]]
    assert len(hits) == 1
    body = hits[0][3]
    assert "2 只中 1 只未完成" in body
    assert ETF in body


def test_summary_rerun_after_done_sends_no_day_unfilled(tmp_path, capsys, monkeypatch):
    """summary 重跑幂等:首次已完成置 done,重跑不得把 done 误判 failed 而重发 day_unfilled。"""
    env = Env(tmp_path, enabled=True, scenario="low_open")
    assert env.run("place") == 0
    capsys.readouterr()
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    capsys.readouterr()
    assert env.step(1)["status"] == "done"
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    out = capsys.readouterr().out
    assert "done=1" in out
    assert not [a for a in calls if "当日买入未成交" in a[2]], _subjects(calls)


def test_mixed_executed_and_pending_rows_reason_not_blank(tmp_path, capsys, monkeypatch):
    """混合日(seq1 real skipped + seq2/3 pending):已执行行显示真实原因,
    pending 行被 summary 标「未执行」后也应显示原因而非空白(评审建议项 3)。"""
    base = {"date": DATE, "etf_code": ETF, "etf_name": "电力ETF大成", "amount": 10000,
            "shares_planned": 8900, "order_price": 0.985}
    rows = [
        dict(base, seq=1, time_slot="09:15", action="buy", status="skipped",
             status_text="已跳过", remark="风控拒单: unfillable_open"),
        dict(base, seq=2, time_slot="09:25", action="buy", status="pending",
             status_text="待执行"),
        dict(base, seq=3, time_slot="14:57", action="buy", status="pending",
             status_text="待执行"),
    ]
    env = Env(tmp_path, enabled=True, scenario="low_open", step_rows=rows)
    calls = _capture_alert_calls(monkeypatch)
    assert env.run("summary", extra=["--notify-dry-run"]) == 0
    capsys.readouterr()
    hits = [a for a in calls if "当日买入未成交" in a[2]]
    assert len(hits) == 1
    body = hits[0][3]
    assert "seq1 skipped: 风控拒单: unfillable_open" in body
    # pending 行原因不空白(回退到 summary 写入的「未执行」说明)
    assert "seq2 skipped" in body and "15:05 汇总: 未执行" in body
    assert "seq3 skipped" in body


def test_row_counts_as_executed_legacy_remark_fallback():
    """旧数据兜底:只有 remark「15:05 汇总: 未执行」、无标记/无 _history 的 skipped 行不算执行。"""
    legacy = {"status": "skipped", "remark": "15:05 汇总: 未执行"}
    marked = {"status": "skipped", "summary_skipped_no_exec": True}
    pending = {"status": "pending"}
    real_skip = {"status": "skipped", "remark": "风控拒单: unfillable_open"}
    done = {"status": "done"}
    assert nex._row_counts_as_executed(legacy) is False
    assert nex._row_counts_as_executed(marked) is False
    assert nex._row_counts_as_executed(pending) is False
    assert nex._row_counts_as_executed(real_skip) is True
    assert nex._row_counts_as_executed(done) is True
