# -*- coding: utf-8 -*-
"""check_sim_trade_days.py —— 模拟交易四阶段缺日巡检(G2)正反例。

判定口径: 一轮运行 = sim_trade_event 里 event_type='trigger_run' 且 payload 含 {stage, date}。
测试全程冻结时钟(--now 注入, §18 L51 教训: 禁依赖真实 today), 告警全走桩(不真发, §18 L48)。
"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_sim_trade_days as chk  # noqa: E402
import sim_trade_db as db  # noqa: E402

D1 = "20261201"
D2 = "20261202"  # 最近交易日
D3 = "20261203"  # 今天(交易日)
NOW_AFTER_ALL = "2026-12-03T00:24:00+08:00"  # 今日各阶段均未到点; 最近已到点=D2
NOW_TODAY_1000 = "2026-12-03T10:00:00+08:00"  # 今日 buy_fill 未过 GRACE(09:50+15=10:05)

STUB_SENT = ("[notify][tier=warning] 路由完成：{'tier': 'warning', 'email': True, "
             "'telegram': False, 'feishu': True, 'deferred': True, "
             "'defer_status': 'enqueued'}\n")


def _calendar(tmp_path: Path, dates=(D1, D2, D3)) -> Path:
    p = tmp_path / "trade_dates.txt"
    p.write_text("\n".join(dates) + "\n", encoding="utf-8")
    return p


def _db(tmp_path: Path, runs: list[tuple[str, str]], *, malformed: int = 0) -> Path:
    """建临时账本并按 (stage, date) 写 trigger_run 事件(缺的就不写)。"""
    path = tmp_path / "sim.db"
    con = db.init_db(path)
    for i, (stage, date) in enumerate(runs):
        db.record_event(con, "trigger_run",
                        payload={"stage": stage, "date": date, "triggers": 0},
                        source="test", event_at=f"2026-12-03T00:00:{i:02d}+08:00")
    for i in range(malformed):
        # 坏格式: payload 非 JSON / 缺 stage-date
        con.execute("INSERT OR IGNORE INTO sim_trade_event (event_id, event_type, event_at,"
                    " payload, created_at) VALUES (?, 'trigger_run', ?, ?, ?)",
                    (f"bad{i}", "2026-12-03T00:01:00+08:00", "not-json", "2026-12-03T00:01:00+08:00"))
    con.commit()
    con.close()
    return path


def _run(tmp_path, db_path, cal_path, *extra):
    argv = ["--db", str(db_path), "--trade-dates", str(cal_path), *extra]
    return chk.main(argv)


ALL_STAGES = list(chk.STAGES)


def _full(runs_dates):
    return [(s, d) for d in runs_dates for s in ALL_STAGES]


def test_all_present_explicit_date_ok(tmp_path):
    d = _db(tmp_path, _full([D1, D2]))
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D2, "--strict", "--now", NOW_AFTER_ALL) == 0


def test_all_present_window_ok(tmp_path):
    d = _db(tmp_path, _full([D1, D2]))
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--days", "3", "--now", NOW_AFTER_ALL) == 0


def test_missing_latest_stage_fails(tmp_path):
    runs = _full([D1, D2])
    runs.remove(("buy_fill", D2))
    d = _db(tmp_path, runs)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--days", "3", "--now", NOW_AFTER_ALL) == 1


def test_strict_promotes_history_warning(tmp_path):
    runs = _full([D1, D2])
    runs.remove(("sell_order", D1))  # 更早一天的欠缺
    d = _db(tmp_path, runs)
    cal = _calendar(tmp_path)
    # 非 strict: 历史欠缺只是 WARN(最近交易日齐全) → 0
    assert _run(tmp_path, d, cal, "--days", "3", "--now", NOW_AFTER_ALL) == 0
    # strict: WARN 升 FAIL → 1
    assert _run(tmp_path, d, cal, "--days", "3", "--strict", "--now", NOW_AFTER_ALL) == 1


def test_today_stage_not_due_is_not_missing(tmp_path):
    """今天 buy_fill 09:50 未到点(10:00 < 09:50+15) → 不算缺失; 到点后缺 → FAIL。"""
    runs = _full([D1, D2])  # 今天 D3 一条都没跑
    d = _db(tmp_path, runs)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--days", "5", "--now", NOW_TODAY_1000) == 0
    assert _run(tmp_path, d, cal, "--days", "5", "--now", "2026-12-03T10:06:00+08:00") == 1


def test_explicit_date_today_not_due_skipped(tmp_path):
    d = _db(tmp_path, _full([D2]))
    cal = _calendar(tmp_path)
    # D3 = 今天, 00:24 各阶段都未到点 → due=0, 不发生缺失误报
    assert _run(tmp_path, d, cal, "--date", D3, "--now", NOW_AFTER_ALL) == 0


def test_malformed_payload_ignored(tmp_path):
    d = _db(tmp_path, _full([D1, D2]), malformed=2)
    cal = _calendar(tmp_path)
    assert _run(tmp_path, d, cal, "--date", D2, "--now", NOW_AFTER_ALL) == 0


def test_unknown_inputs_exit_2(tmp_path):
    cal = _calendar(tmp_path)
    assert _run(tmp_path, tmp_path / "absent.db", cal, "--now", NOW_AFTER_ALL) == 2
    d = _db(tmp_path, _full([D1, D2]))
    assert _run(tmp_path, d, tmp_path / "absent.txt", "--now", NOW_AFTER_ALL) == 2
    # 非交易日(不在日历) → 无法判定
    assert _run(tmp_path, d, cal, "--date", "20261205", "--now", NOW_AFTER_ALL) == 2


def test_notify_stub_called_with_dedup_key(tmp_path, monkeypatch, capsys):
    runs = _full([D1, D2])
    runs.remove(("buy_fill", D2))
    d = _db(tmp_path, runs)
    cal = _calendar(tmp_path)
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(
        "import sys, os\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stderr.write({STUB_SENT!r})\n",
        encoding="utf-8")
    rc = _run(tmp_path, d, cal, "--days", "3", "--now", NOW_AFTER_ALL,
              "--notify", "--notify-script", str(stub))
    assert rc == 1
    calls = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 1, calls
    assert "sim_missing_buy_fill_20261202" in calls[0]
    assert "--dedup-window" in calls[0]
    out = capsys.readouterr().out
    assert "SIM_DAYS_FAIL" in out


def test_dry_run_never_calls_notify(tmp_path):
    runs = _full([D1, D2])
    runs.remove(("settle", D2))
    d = _db(tmp_path, runs)
    cal = _calendar(tmp_path)
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(f"open({str(log)!r}, 'a').write('called\\n')\n", encoding="utf-8")
    rc = _run(tmp_path, d, cal, "--date", D2, "--now", NOW_AFTER_ALL,
              "--dry-run", "--notify-script", str(stub))
    assert rc == 1
    assert not log.exists()

def test_schedule_monitor_invokes_strict():
    """G2 返修(2026-12-03): schedule_monitor 尾部调用必须带 --strict ——
    非 strict 只报「每 stage 最近一个已到点交易日」, 监控自身停摆跨日后历史缺口会静默,
    与任务书「缺任一 stage → 非零 + 告警」不一致。dedup 仍由 key/date 逐项 6h 控制。"""
    src = (SCRIPTS / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert "check_sim_trade_days.py" in src
    idx = src.index("check_sim_trade_days.py")
    tail = src[idx: idx + 400]
    assert "--strict" in tail, f"schedule_monitor 调用缺 --strict: {tail!r}"
    assert "--notify" in tail


# ── P0-2(2026-12-23): signal/buy_fill 缺日 critical 直发, sell_order/settle 保持 warning ──
D_1222 = "20261222"
NOW_1222_2305 = "2026-12-22T23:05:00+08:00"   # signal(22:45+15=23:00) 已到点
NOW_1222_1006 = "2026-12-22T10:06:00+08:00"   # buy_fill(09:50+15=10:05) 已到点

STUB_CRITICAL_SENT = (
    "[notify][tier=critical] 路由完成：{'tier': 'critical', 'email': True, "
    "'telegram': False, 'feishu': True}\n")


def _stub(tmp_path: Path) -> tuple[Path, Path]:
    """记录每次 notify 调用的 argv; 输出 critical 成功行(notify_sent=True, 不进 defer)。"""
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(
        "import sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stderr.write({STUB_CRITICAL_SENT!r})\n",
        encoding="utf-8")
    return stub, log


def _calls(log: Path) -> list[list[str]]:
    return [ln.split(" ") for ln in log.read_text(encoding="utf-8").strip().splitlines()]


def _flag(call: list[str], name: str) -> str | None:
    return call[call.index(name) + 1] if name in call else None


def test_missing_signal_2305_is_critical_direct(tmp_path):
    """① 缺 signal(--now 23:05) → --tier critical + --severe, 走直发不走 warning buffer。"""
    runs = _full([D_1222])
    runs.remove(("signal", D_1222))
    d = _db(tmp_path, runs)
    cal = _calendar(tmp_path, dates=(D_1222,))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D_1222, "--now", NOW_1222_2305,
              "--notify", "--notify-script", str(stub))
    assert rc == 1
    calls = _calls(log)
    assert len(calls) == 1, calls
    assert _flag(calls[0], "--tier") == "critical", calls[0]
    assert "--severe" in calls[0], calls[0]
    assert "sim_missing_signal_20261222" in calls[0]


def test_missing_buy_fill_1006_is_critical_direct(tmp_path):
    """② 缺 buy_fill(--now 10:06) → critical 直发。"""
    runs = _full([D_1222])
    runs.remove(("buy_fill", D_1222))
    d = _db(tmp_path, runs)
    cal = _calendar(tmp_path, dates=(D_1222,))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D_1222, "--now", NOW_1222_1006,
              "--notify", "--notify-script", str(stub))
    assert rc == 1
    calls = _calls(log)
    assert len(calls) == 1, calls
    assert _flag(calls[0], "--tier") == "critical", calls[0]
    assert "--severe" in calls[0], calls[0]
    assert "sim_missing_buy_fill_20261222" in calls[0]


def test_missing_sell_order_settle_stay_warning(tmp_path):
    """③ 缺 sell_order/settle → 仍 --tier warning(无 --severe), 不扩大告警面。"""
    runs = _full([D_1222])
    runs.remove(("sell_order", D_1222))
    runs.remove(("settle", D_1222))
    d = _db(tmp_path, runs)
    cal = _calendar(tmp_path, dates=(D_1222,))
    stub, log = _stub(tmp_path)
    rc = _run(tmp_path, d, cal, "--date", D_1222, "--now", NOW_1222_2305,
              "--notify", "--notify-script", str(stub))
    assert rc == 1
    calls = _calls(log)
    assert len(calls) == 2, calls
    for call in calls:
        assert _flag(call, "--tier") == "warning", call
        assert "--severe" not in call, call
    keys = " ".join(" ".join(c) for c in calls)
    assert "sim_missing_sell_order_20261222" in keys
    assert "sim_missing_settle_20261222" in keys


def test_critical_tier_not_absorbed_by_digest_gate():
    """时点校验(结构守卫): notify.py 摘要吸收闸门要求 `not severe` ⇒ 23:00 触发的
    critical 直发在结构上不可能被 23:25 摘要队列吞掉(不是在时序上赌先后)。"""
    src = (SCRIPTS / "notify.py").read_text(encoding="utf-8")
    gate = next(ln for ln in src.splitlines()
                if ln.strip().startswith("if _digest_only and"))
    assert "not severe" in gate, f"摘要闸门不再排除 severe: {gate!r}"


def test_notify_critical_tier_bypasses_defer_warning(monkeypatch):
    """④ notify.send_tiered(critical) 行为级验证: 走 send(severe=True), 绝不调 defer_warning。
    dry_run=True 保证零外发/零落盘。"""
    import notify
    seen = {}

    def fake_send(subject, body, severe=False, dry_run=False, **kw):
        seen.update(severe=severe, dry_run=dry_run)
        return {"email": True, "telegram": False, "feishu": True, "suppressed": False}

    monkeypatch.setattr(notify, "send", fake_send)
    monkeypatch.setattr(notify, "defer_warning",
                        lambda *a, **k: pytest.fail("critical 不得入 warning buffer"))
    res = notify.send_tiered("s", "b", tier="critical", dry_run=True,
                             ledger_key="sim_missing_signal_20261222", dedup_window=21600)
    assert seen == {"severe": True, "dry_run": True}, seen
    assert res["tier"] == "critical"
