# -*- coding: utf-8 -*-
"""#424 P1-2 检查器存活 / 不可判定 / 摘要积压守卫 —— 证据用例(RCA alert-gap-rca-20261223 §7 P1-2)。

覆盖(每条 = 真实判定代码/真实子进程实跑 + 反向对照; **全程零真实外发**, notify 打桩):
  ① sim-days 不可判定提级: `--db` 指向不存在文件 → rc=2 + notify 收到 severe
     `sim_days|unobservable|db_missing`(critical/6h 窗);日历缺失 → calendar_missing;
     dry(无 --notify) → 只打印 WOULD_NOTIFY, 零外发。
  ② sim-result 不可判定提级: db 缺失 / 检查器内部异常(兜底分支) → `sim_result|unobservable|*`。
  ③ timer 存活: DEFAULT_TIMERS 含 4 个 sim stage timer(时点与 systemd unit 文件逐条对齐);
     WATCHMAN_UNITS(每 15min)负责它们的单元级存活(missing/inactive), check_exec_timers_fresh
     负责「到点没触发(stale)」并过滤已委托的 missing/inactive(防同一停摆重复告警);
     另补 sim-fill-watch/exec-timer-watch 两个看门狗;发送预算不超外层 TimeoutStartSec=600s。
  ④ 摘要积压守卫: warning_batch 条目过「其 day 的 23:25 + 2h」且 last_sent_day<today →
     critical `digest_backlog|{day}` 发出; 新条目(宽限内)/当日已发/投递中 → 不发;
     发送成功才落 dedup 窗; flush_digest 每轮会调用守卫(接线结构守卫)。
  ⑤ schedule_monitor 接线守卫: sim-days/sim-result 的 rc=2 行写明检查器已尝试直发(不再只 print)。
  ⑥ F2 返修(审查返修 2026-12-24): sim-result 非交易日(周末/节假日)不判定 rc=0 零告警;
     steps 空/翻页时按「当日证据」(nextday_plan.date==target 或 signal_kelly_day_snapshot
     含该日)判正常空计划 rc=0;证据全缺才 rc=2 提级(真不可判定)。事故回放仍报 159059。

日期全部注入(--now / now 参数),禁依赖真实 today(§18 L51)。
"""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import alert_denoise_rules as adr  # noqa: E402
import check_exec_timers_fresh as cet  # noqa: E402
import check_sim_trade_days as csd  # noqa: E402
import check_sim_trade_result as csr  # noqa: E402
import notify  # noqa: E402

D_PREV = "20261222"
D = "20261223"
CODE = "159059"
NOW_AM = "2026-12-23T10:05:00+08:00"

STUB_CRITICAL_SENT = (
    "[notify][tier=critical] 路由完成：{'tier': 'critical', 'email': True, "
    "'telegram': False, 'feishu': True}\n")


# ── 通用: notify 打桩(记录 argv + 输出 critical 成功行) ─────────────────────
def _stub(tmp_path: Path) -> tuple[Path, Path]:
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "notify_calls.txt"
    stub.write_text(
        "import sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stderr.write({STUB_CRITICAL_SENT!r})\n",
        encoding="utf-8")
    return stub, log


def _calls(log: Path) -> list[str]:
    if not log.exists():
        return []
    return log.read_text(encoding="utf-8").strip().splitlines()


def _calendar(tmp_path: Path, dates=(D_PREV, D)) -> Path:
    p = tmp_path / "trade_dates.txt"
    p.write_text("\n".join(sorted(dates)) + "\n", encoding="utf-8")
    return p


# ══════════════════════════════════════════════════════════════════
# ① sim-days: rc=2 不可判定 → severe sim_days|unobservable|{reason}
# ══════════════════════════════════════════════════════════════════
def test_sim_days_db_missing_alerts_severe_unobservable(tmp_path):
    """证据用例 1(RCA §7 P1-2): --db 指向不存在文件 → 捕获 severe sim_days|unobservable|db_missing。"""
    cal = _calendar(tmp_path)
    stub, log = _stub(tmp_path)
    rc = csd.main(["--db", str(tmp_path / "nope.db"), "--trade-dates", str(cal),
                   "--now", NOW_AM, "--notify", "--notify-script", str(stub)])
    assert rc == 2
    calls = _calls(log)
    assert len(calls) == 1, calls
    assert "sim_days|unobservable|db_missing" in calls[0]
    assert "--tier critical" in calls[0]
    assert "--severe" in calls[0]
    assert "--dedup-window 21600" in calls[0]


def test_sim_days_calendar_missing_alerts_reason(tmp_path):
    """日历缺失与 DB 缺失用不同 reason(枚举入键, 便于反查根因)。"""
    stub, log = _stub(tmp_path)
    rc = csd.main(["--db", str(tmp_path / "sim.db"),
                   "--trade-dates", str(tmp_path / "nope.txt"),
                   "--now", NOW_AM, "--notify", "--notify-script", str(stub)])
    assert rc == 2
    calls = _calls(log)
    assert len(calls) == 1, calls
    assert "sim_days|unobservable|calendar_missing" in calls[0]


def test_sim_days_db_missing_dry_prints_only(tmp_path):
    """dry(无 --notify): 只打印 WOULD_NOTIFY, 零外发(§18 L48)。"""
    cal = _calendar(tmp_path)
    stub, log = _stub(tmp_path)
    rc = csd.main(["--db", str(tmp_path / "nope.db"), "--trade-dates", str(cal),
                   "--now", NOW_AM, "--notify-script", str(stub)])
    assert rc == 2
    assert _calls(log) == []


# ══════════════════════════════════════════════════════════════════
# ② sim-result: rc=2 不可判定 → severe sim_result|unobservable|{reason}
# ══════════════════════════════════════════════════════════════════
def _steps(tmp_path: Path) -> Path:
    p = tmp_path / "auto_trade_steps.json"
    p.write_text(json.dumps({"schema_version": "v1", "steps": [{
        "date": D, "etf_code": CODE, "etf_name": "ETF", "amount": 10000, "seq": 1,
        "time_slot": "09:15", "action": "buy", "order_price": 1.0, "status": "pending",
        "updated_at": "2026-12-22 22:30:05"}]}, ensure_ascii=False), encoding="utf-8")
    return p


def test_sim_result_db_missing_alerts_severe_unobservable(tmp_path):
    cal = _calendar(tmp_path)
    steps = _steps(tmp_path)
    stub, log = _stub(tmp_path)
    rc = csr.main(["--repo", str(tmp_path), "--db", str(tmp_path / "nope.db"),
                   "--trade-dates", str(cal), "--steps", str(steps),
                   "--date", D, "--now", NOW_AM, "--notify", "--notify-script", str(stub)])
    assert rc == 2
    calls = _calls(log)
    assert len(calls) == 1, calls
    assert "sim_result|unobservable|db_missing" in calls[0]
    assert "--severe" in calls[0]
    assert "--dedup-window 21600" in calls[0]


def test_sim_result_internal_exception_alerts(tmp_path, monkeypatch):
    """检查器内部异常(兜底分支)也必须叫: 判不了≠健康; 键含 internal_exception。"""
    cal = _calendar(tmp_path)
    steps = _steps(tmp_path)
    stub, log = _stub(tmp_path)

    def _boom(*_a, **_kw):
        raise RuntimeError("boom-for-test")

    monkeypatch.setattr(csr, "collect_signals", _boom)
    # 需要一个存在的 db 才会走到 collect_signals; 用临时空库
    import sim_trade_db as sdb
    dbp = tmp_path / "sim_trade.db"
    con = sdb.init_db(dbp)
    con.close()
    rc = csr.main(["--repo", str(tmp_path), "--db", str(dbp),
                   "--trade-dates", str(cal), "--steps", str(steps),
                   "--date", D, "--now", NOW_AM, "--notify", "--notify-script", str(stub)])
    assert rc == 2
    calls = _calls(log)
    assert len(calls) == 1, calls
    assert "sim_result|unobservable|internal_exception" in calls[0]


# ══════════════════════════════════════════════════════════════════
# ③ timer 存活: DEFAULT_TIMERS 4 个 sim stage + WATCHMAN 分工 + 预算
# ══════════════════════════════════════════════════════════════════
SIM_STAGE_TIMERS = {
    "trade-sim-trade-signal.timer": "22:45",
    "trade-sim-trade-buy-fill.timer": "09:50",
    "trade-sim-trade-sell-order.timer": "14:55",
    "trade-sim-trade-settle.timer": "22:50",
}


def test_default_timers_include_four_sim_stage_timers():
    """证据用例 2: DEFAULT_TIMERS 含 4 个 sim stage timer, 且时点与 systemd unit 文件一致。"""
    by_unit = {t.unit: t for t in cet.DEFAULT_TIMERS}
    for unit, planned in SIM_STAGE_TIMERS.items():
        assert unit in by_unit, f"{unit} 未进 DEFAULT_TIMERS(timer 停/删无人叫)"
        assert by_unit[unit].planned == planned
        # 与仓内 unit 生成源逐条对齐(防时点两处漂移)
        src = (Path(cet.__file__).resolve().parents[1] / "docs" / "ops" / "systemd" / unit)
        assert f"{planned}:00" in src.read_text(encoding="utf-8")


def test_watchman_units_add_watchers_and_stage_timers():
    """WATCHMAN 补 2 个看门狗 + 4 个 stage timer(单元级存活 ≤15min 叫, RCA 验收口径);
    本层(check_exec_timers_fresh)对它们的 missing/inactive 委托过滤, 防同一停摆重复告警。"""
    names = {u for u, _ in adr.WATCHMAN_UNITS}
    assert "trade-sim-fill-watch.timer" in names
    assert "trade-exec-timer-watch.timer" in names
    for unit in SIM_STAGE_TIMERS:
        assert unit in names, f"{unit} 未进 WATCHMAN_UNITS(timer 停/删 15min 内无人叫)"
    findings = [
        {"unit": "trade-sim-trade-signal.timer", "kind": "inactive"},
        {"unit": "trade-sim-trade-signal.timer", "kind": "missing"},
        {"unit": "trade-sim-trade-signal.timer", "kind": "stale"},
        {"unit": "trade-nextday-exec@place.timer", "kind": "inactive"},
    ]
    kept, delegated = cet.filter_delegated_findings(findings)
    assert delegated == findings[:2], delegated
    assert kept == findings[2:], kept


def test_send_budget_within_outer_timeout():
    """L55 超时预算: 11 条 timer 保守上界 22 次发送 ×_SEND_TIMEOUT + 11×systemctl 10s < 600s。"""
    n = len(cet.DEFAULT_TIMERS)
    assert n == 11, n
    worst = 2 * n * cet._SEND_TIMEOUT + n * 10
    assert worst < 600, f"最坏路径 {worst}s 超过外层 TimeoutStartSec=600s"


def test_sim_service_name_mapping_for_journal_hint():
    """.timer → 模板实例 .service(处置提示不能给出不存在的 trade-sim-trade-buy-fill.service)。"""
    assert cet._service_for("trade-sim-trade-buy-fill.timer") == "trade-sim-trade@buy_fill.service"
    assert cet._service_for("trade-sim-trade-sell-order.timer") == "trade-sim-trade@sell_order.service"
    assert cet._service_for("trade-sim-trade-signal.timer") == "trade-sim-trade@signal.service"
    assert cet._service_for("trade-sim-reconcile.timer") == "trade-sim-reconcile.service"


# ══════════════════════════════════════════════════════════════════
# ④ 摘要积压守卫
# ══════════════════════════════════════════════════════════════════
@pytest.fixture()
def digest_env(tmp_path, monkeypatch):
    alerts = tmp_path / "alerts"
    alerts.mkdir()
    monkeypatch.setattr(notify, "REPO", tmp_path)
    monkeypatch.setattr(notify, "ALERTS_DIR", alerts)
    monkeypatch.setattr(notify, "ALERTS_FILE", alerts / "latest.md")
    monkeypatch.setattr(notify, "ALERT_DIGEST_FILE", alerts / "alert_digest.jsonl")
    monkeypatch.setattr(notify, "ALERT_DIGEST_LOCK_FILE", alerts / "alert_digest.flushlock")
    monkeypatch.setattr(notify, "ALERT_DIGEST_STATE_FILE", alerts / "alert_digest_state.json")
    monkeypatch.setattr(notify, "DEDUP_FILE", alerts / "notify_dedup.json")
    sent = []
    monkeypatch.setattr(notify, "send", lambda subject, body, **kw: (
        sent.append({"subject": subject, "body": body, **kw}),
        {"email": True, "telegram": False, "feishu": False})[1])
    dedup = []
    monkeypatch.setattr(notify, "check_dedup", lambda key, window: False)
    monkeypatch.setattr(notify, "update_dedup", lambda key: dedup.append(key))
    return {"alerts": alerts, "sent": sent, "dedup": dedup}


def _write_entry(alerts: Path, *, day: str, ts: str, category: str = "warning_batch") -> None:
    (alerts / "alert_digest.jsonl").write_text(json.dumps({
        "ts": ts, "rid": "d1", "day": day, "key": "wbatch|x", "category": category,
        "subject": "模拟交易缺日: signal 未运行", "body": "detail",
    }, ensure_ascii=False) + "\n", encoding="utf-8")


def _write_state(alerts: Path, state: dict) -> None:
    (alerts / "alert_digest_state.json").write_text(json.dumps(state), encoding="utf-8")


def test_digest_backlog_alerts_when_overdue(digest_env):
    """证据用例 3: warning_batch 条目已过「day 23:25 + 2h」且 last_sent_day<today → critical。"""
    now = datetime(2026, 12, 23, 1, 30, 0)   # 12-22 23:25 + 2h = 12-23 01:25, 已过
    _write_entry(digest_env["alerts"], day="2026-12-22", ts="2026-12-22 23:30:10")
    _write_state(digest_env["alerts"], {"last_sent_day": "2026-12-22"})
    r = notify.check_digest_backlog(now=now)
    assert r["alerted"] is True, r
    assert r["key"] == "digest_backlog|2026-12-22"
    assert len(digest_env["sent"]) == 1
    sent = digest_env["sent"][0]
    assert "业务 warning 积压未送达" in sent["subject"]
    assert "2026-12-22" in sent["body"]
    assert sent["severe"] is True
    assert digest_env["dedup"] == ["digest_backlog|2026-12-22"]


def test_digest_backlog_no_alert_within_grace(digest_env):
    """正常时序(条目刚并入、未过 23:25+2h)→ 不误报。"""
    now = datetime(2026, 12, 23, 9, 0, 0)
    _write_entry(digest_env["alerts"], day="2026-12-23", ts="2026-12-23 08:30:00")
    _write_state(digest_env["alerts"], {"last_sent_day": "2026-12-22"})
    r = notify.check_digest_backlog(now=now)
    assert r["alerted"] is False and r["reason"] == "within_grace", r
    assert digest_env["sent"] == []


def test_digest_backlog_no_alert_when_sent_today(digest_env):
    """当日摘要已发(last_sent_day>=today)→ 不判积压(留给下一窗口, 防同一天重复叫)。"""
    now = datetime(2026, 12, 24, 9, 0, 0)
    _write_entry(digest_env["alerts"], day="2026-12-23", ts="2026-12-23 23:30:00")
    _write_state(digest_env["alerts"], {"last_sent_day": "2026-12-24"})
    r = notify.check_digest_backlog(now=now)
    assert r["alerted"] is False and r["reason"] == "sent_today", r


def test_digest_backlog_skips_while_delivery_in_progress(digest_env):
    """投递中(pending_delivery)—— 有重试通道, 不判积压避免重复叫。"""
    now = datetime(2026, 12, 24, 9, 0, 0)
    _write_entry(digest_env["alerts"], day="2026-12-22", ts="2026-12-22 23:30:00")
    _write_state(digest_env["alerts"], {"last_sent_day": "2026-12-22",
                                        "pending_delivery": {"version": 1}})
    r = notify.check_digest_backlog(now=now)
    assert r["alerted"] is False and r["reason"] == "delivery_in_progress", r


def test_digest_backlog_ignores_non_warning_batch(digest_env):
    """其它 category 不算积压(本守卫只保业务 warning 批)。"""
    now = datetime(2026, 12, 24, 9, 0, 0)
    _write_entry(digest_env["alerts"], day="2026-12-22", ts="2026-12-22 23:30:00",
                 category="recovery")
    _write_state(digest_env["alerts"], {"last_sent_day": "2026-12-22"})
    r = notify.check_digest_backlog(now=now)
    assert r["alerted"] is False and r["reason"] == "no_warning_batch", r


def test_flush_digest_calls_backlog_guard(monkeypatch):
    """接线守卫: flush_digest 每轮先跑积压守卫(不是靠人记得单跑脚本)。"""
    called = []
    monkeypatch.setattr(notify, "check_digest_backlog", lambda **kw: (
        called.append(kw), {"alerted": False, "n": 0, "reason": "test"})[1])
    monkeypatch.setattr(notify, "_flush_digest_locked", lambda dry_run=False: (
        {"sent": False, "n": 0, "n_remaining": 0}))
    monkeypatch.delenv("ALERT_DIGEST_DISABLE", raising=False)
    notify.flush_digest(dry_run=True)
    assert called, "flush_digest 未调用 check_digest_backlog"


# ══════════════════════════════════════════════════════════════════
# ⑥ F2 返修: 非交易日门控 + 期望源「当日证据」(审查返修 2026-12-24)
# ══════════════════════════════════════════════════════════════════
def _write_json(path: Path, doc: dict) -> Path:
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return path


def _steps_only_next_day(tmp_path: Path) -> Path:
    """steps 已翻页: 只含下一交易日(date=next)的买入行, 没有 target 日行。"""
    return _write_json(tmp_path / "auto_trade_steps.json", {"schema_version": "v1", "steps": [
        {"date": "20261224", "etf_code": CODE, "etf_name": "ETF", "amount": 10000, "seq": 1,
         "action": "buy", "status": "pending", "updated_at": "2026-12-23 22:30:05"}]})


def _plan_doc(tmp_path: Path, *, date: str, empty: bool = True) -> Path:
    doc = {"date": date, "empty": empty}
    if not empty:
        doc["plan"] = [{"etf_code": CODE, "etf_name": "ETF", "prev_close": 1.0,
                        "amount": 10000, "signal": "buy", "buy_date": "20261224"}]
    return _write_json(tmp_path / "nextday_plan.json", doc)


def _snapshot_doc(tmp_path: Path, days: dict) -> Path:
    return _write_json(tmp_path / "signal_kelly_day_snapshot.json",
                       {"schema_version": "1", "days": days})


def _empty_db(tmp_path: Path) -> Path:
    import sim_trade_db as sdb
    p = tmp_path / "sim_trade.db"
    con = sdb.init_db(p)
    con.close()
    return p


def _run_result(tmp_path, dbp, cal, *extra):
    return csr.main(["--repo", str(tmp_path), "--db", str(dbp), "--trade-dates", str(cal),
                     "--steps", str(tmp_path / "auto_trade_steps.json"),
                     "--plan", str(tmp_path / "nextday_plan.json"),
                     "--snapshot", str(tmp_path / "signal_kelly_day_snapshot.json"),
                     *extra])


def test_sim_result_weekend_skips_zero_alerts(tmp_path, capsys):
    """证据用例 F2-①: 周六 --now 2026-12-19T11:00 → rc=0, 零 critical(旧版每 6h 一条,约 4 封/日)。"""
    cal = _calendar(tmp_path, dates=("20261218", "20261221"))
    _steps_only_next_day(tmp_path)
    _plan_doc(tmp_path, date="20261221")
    stub, log = _stub(tmp_path)
    rc = _run_result(tmp_path, _empty_db(tmp_path), cal,
                     "--now", "2026-12-19T11:00:00+08:00", "--notify", "--notify-script", str(stub))
    assert rc == 0
    assert _calls(log) == []
    assert "SIM_RESULT_SKIP non-trading-day 20261219" in capsys.readouterr().out


def test_sim_result_empty_plan_pageflip_plan_evidence_rc0(tmp_path):
    """证据用例 F2-②: 交易日 09:00 target=前一交易日, steps 已翻页但 plan.date==target → 空计划 rc=0。"""
    cal = _calendar(tmp_path, dates=("20261222", "20261223", "20261224"))
    _steps_only_next_day(tmp_path)          # 只含 20261224 的步骤
    _plan_doc(tmp_path, date="20261223")    # 该日 22:30 生成、已翻页(date==target)
    # 快照缺失也不影响(plan 证据已足够)
    stub, log = _stub(tmp_path)
    rc = _run_result(tmp_path, _empty_db(tmp_path), cal,
                     "--now", "2026-12-24T09:00:00+08:00", "--notify", "--notify-script", str(stub))
    assert rc == 0, _calls(log)
    assert _calls(log) == []


def test_sim_result_empty_plan_pageflip_snapshot_evidence_rc0(tmp_path):
    """证据用例 F2-②: plan 已翻到次日 + 快照含 target(空数组) → 正常空计划 rc=0。"""
    cal = _calendar(tmp_path, dates=("20261222", "20261223", "20261224"))
    _steps_only_next_day(tmp_path)
    _plan_doc(tmp_path, date="20261224", empty=False)   # 已翻到 12-24 的计划
    _snapshot_doc(tmp_path, {"20261222": [], "20261223": []})
    stub, log = _stub(tmp_path)
    rc = _run_result(tmp_path, _empty_db(tmp_path), cal,
                     "--now", "2026-12-24T09:00:00+08:00", "--notify", "--notify-script", str(stub))
    assert rc == 0, _calls(log)
    assert _calls(log) == []


def test_sim_result_true_unobservable_when_no_evidence(tmp_path):
    """证据用例 F2-③(判别力): steps 空+plan 非当日+快照无该日 → rc=2 + critical 提级。"""
    cal = _calendar(tmp_path, dates=("20261222", "20261223", "20261224"))
    _steps_only_next_day(tmp_path)
    _plan_doc(tmp_path, date="20261224")                # 非 target
    _snapshot_doc(tmp_path, {"20261222": []})            # 不含 20261223
    stub, log = _stub(tmp_path)
    rc = _run_result(tmp_path, _empty_db(tmp_path), cal,
                     "--now", "2026-12-24T09:00:00+08:00", "--notify", "--notify-script", str(stub))
    assert rc == 2
    calls = _calls(log)
    assert len(calls) == 1, calls
    assert "sim_result|unobservable|expected_source_unavailable" in calls[0]
    assert "--severe" in calls[0]


def test_sim_result_calendar_stale_still_alerts(tmp_path):
    """日历陈旧(max<今天)不得当休市: rc=2 calendar_stale(与 check_exec_timers_fresh 同口径)。"""
    cal = _calendar(tmp_path, dates=("20261218", "20261219"))
    _steps_only_next_day(tmp_path)
    _plan_doc(tmp_path, date="20261219")
    stub, log = _stub(tmp_path)
    rc = _run_result(tmp_path, _empty_db(tmp_path), cal,
                     "--now", "2026-12-24T09:00:00+08:00", "--notify", "--notify-script", str(stub))
    assert rc == 2
    calls = _calls(log)
    assert len(calls) == 1, calls
    assert "sim_result|unobservable|calendar_stale" in calls[0]


# ══════════════════════════════════════════════════════════════════
# ⑤ schedule_monitor 接线结构守卫(进程侧只留可见性, 告警由检查器自己发)
# ══════════════════════════════════════════════════════════════════
def test_schedule_monitor_rc2_lines_reference_unobservable_keys():
    """进程侧只留可见性, 且文案必须是「已尝试直发(结果见 stderr)」——
    do_notify 失败时不该自称已发(审查小项 3)。"""
    src = (SCRIPTS / "schedule_monitor.sh").read_text(encoding="utf-8")
    assert "sim_days|unobservable" in src
    assert "sim_result|unobservable" in src
    assert "已尝试按 sim_days|unobservable 键 critical 直发,结果见 stderr" in src
    assert "已尝试按 sim_result|unobservable 键 critical 直发,结果见 stderr" in src
