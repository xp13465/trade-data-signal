# -*- coding: utf-8 -*-
"""check_exec_timers_fresh.py —— 执行器 timer(2026-12-24 起 11 个)静默停止看门狗 正反例(2026-12-04)。

覆盖任务书「测试(必须)」清单:
  交易日正常触发不告警 / 超过 grace 告警 / 非交易日不告警 / timer inactive 告警 /
  重复运行去重 / 恢复发一次 recovery; 另加 missing / unreadable / 冻结时钟 / 零外发。

零外发铁律(§18 L48 / memory notify-script-selftest-must-stub): 全部用例 notify 子进程
  均指向桩脚本(只写 argv 日志 + 打 sent 标记), 并在真实发送用例外套 ZeroOutboundTrap,
  收尾断言零真实外发。时钟一律 --now 注入(§18 L51: 禁依赖真实 today)。

跑法: /Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/test_exec_timers_freshness.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parent
for p in (str(TESTS_DIR), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_exec_timers_fresh as chk  # noqa: E402
from _zero_outbound import ZeroOutboundTrap  # noqa: E402

D3 = "20261203"  # 周四
D4 = "20261204"  # 周五
D7 = "20261207"  # 下周一
CAL = (D3, D4, D7)

PLACE = "trade-nextday-exec@place.timer"
CONFIRM = "trade-nextday-exec@confirm.timer"
TAIL = "trade-nextday-exec@tail.timer"
SELL = "trade-nextday-exec@sell.timer"
SUMMARY = "trade-nextday-exec@summary.timer"
DUE = "trade-sell-due-reminder.timer"
RECON = "trade-sim-reconcile.timer"
# #424 P1-2(2026-12-24): 4 个 sim stage timer 纳入看门狗(此前只有 sim-reconcile)
SIM_SIGNAL = "trade-sim-trade-signal.timer"
SIM_BUY_FILL = "trade-sim-trade-buy-fill.timer"
SIM_SELL_ORDER = "trade-sim-trade-sell-order.timer"
SIM_SETTLE = "trade-sim-trade-settle.timer"

SENT = "[notify] 汇总：已发出 email/feishu\n"


def _props(last="2026-12-04 09:15:01", load="loaded", active="active", active_enter=None):
    props = {"LoadState": load, "ActiveState": active, "SubState": "waiting",
             "LastTriggerUSec": f"Fri {last} CST" if last else "n/a"}
    if active_enter:
        props["ActiveEnterTimestamp"] = f"Fri {active_enter} CST"
    return props


def _all_fresh(now_date="2026-12-04"):
    """09:55 视角: place/confirm 当日已触发; 其余取最近已到点的上一交易日触发值。"""
    return {
        PLACE: _props(f"{now_date} 09:15:01"),
        CONFIRM: _props(f"{now_date} 09:45:01"),
        DUE: _props("2026-12-03 14:50:00"),
        TAIL: _props("2026-12-03 14:57:00"),
        SELL: _props("2026-12-03 14:58:00"),
        SUMMARY: _props("2026-12-03 15:05:00"),
        RECON: _props("2026-12-03 23:05:00"),
        # 4 个 sim stage timer: 09:55 视角下最近已到点 = 上一交易日(12-03)各自计划点
        SIM_SIGNAL: _props("2026-12-03 22:45:01"),
        SIM_BUY_FILL: _props("2026-12-03 09:50:01"),
        SIM_SELL_ORDER: _props("2026-12-03 14:55:01"),
        SIM_SETTLE: _props("2026-12-03 22:50:01"),
    }


def _all_fresh_late(now_date="2026-12-04"):
    """09:50 之后视角(10:30/12:00): buy_fill 当日已触发(不能把 14:55 的 sell_order 也提前,
    那是未来时刻会被判 clock_skew); 15:15 档由调用方自行补 sell_order 当日值。"""
    d = _all_fresh(now_date)
    d[SIM_BUY_FILL] = _props(f"{now_date} 09:50:01")
    return d


def _env(tmp_path: Path, dump: dict, dates=CAL) -> dict:
    (tmp_path / "data").mkdir(exist_ok=True)
    cal = tmp_path / "trade_dates.txt"
    cal.write_text("\n".join(dates) + "\n", encoding="utf-8")
    d = tmp_path / "units.json"
    d.write_text(json.dumps(dump), encoding="utf-8")
    stub = tmp_path / "stub_notify.py"
    log = tmp_path / "calls.txt"
    stub.write_text(
        "import sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stderr.write({SENT!r})\n",
        encoding="utf-8",
    )
    return {"cal": cal, "dump": d, "stub": stub, "log": log,
            "state": tmp_path / "state.json", "repo": tmp_path}


def _run(env, now, *extra):
    argv = ["--repo", str(env["repo"]), "--trade-dates", str(env["cal"]),
            "--state", str(env["state"]), "--systemctl-dump", str(env["dump"]),
            "--now", now, *extra]
    return chk.main(argv)


# ══════════════════════ ⓪ 打桩生效自证(§18 L48) ══════════════════════
def test_00_zero_outbound_trap_armed():
    with ZeroOutboundTrap() as trap:
        import urllib.request
        with pytest.raises(AssertionError):
            urllib.request.urlopen("http://127.0.0.1:1/")
        assert trap.hits, "trap 未生效"


# ══════════════════════ ① 纯判定 ══════════════════════
def test_parse_last_trigger_cst_and_usec():
    got = chk.parse_last_trigger("Thu 2026-12-04 09:15:01 CST")
    assert got is not None and got.strftime("%Y-%m-%d %H:%M:%S") == "2026-12-04 09:15:01"
    assert got.utcoffset().total_seconds() == 8 * 3600  # 显式按 Asia/Shanghai 解释, 不随本机 TZ 漂移
    assert chk.parse_last_trigger("n/a") is None
    assert chk.parse_last_trigger("") is None
    assert chk.parse_last_trigger("garbage-not-a-time") is None  # 坏值 → 未知, 不猜
    usec = chk.parse_last_trigger("1796344501000000")  # 绝对 epoch, 不猜墙钟
    assert usec is not None


def test_latest_due_point_plan_time_and_grace():
    place = next(t for t in chk.DEFAULT_TIMERS if t.unit == PLACE)
    assert chk.latest_due_point(place, list(CAL), chk.parse_now("2026-12-04T09:24:00+08:00")) \
        .strftime("%m-%d %H:%M") == "12-03 09:15"  # 09:15+10 未到, 取上一交易日
    assert chk.latest_due_point(place, list(CAL), chk.parse_now("2026-12-04T09:25:00+08:00")) \
        .strftime("%m-%d %H:%M") == "12-04 09:15"
    # 周一 09:55 回看上周五 23:05 的 reconcile(跨周末)
    recon = next(t for t in chk.DEFAULT_TIMERS if t.unit == RECON)
    assert chk.latest_due_point(recon, list(CAL), chk.parse_now("2026-12-07T09:55:00+08:00")) \
        .strftime("%m-%d %H:%M") == "12-04 23:05"


def test_evaluate_trading_day_all_fresh():
    now = chk.parse_now("2026-12-04T09:55:00+08:00")
    r = chk.evaluate(chk.DEFAULT_TIMERS, _all_fresh(), list(CAL), now)
    assert r["trading_day"] and r["findings"] == []
    assert r["healthy_units"] == {t.unit for t in chk.DEFAULT_TIMERS}


def test_evaluate_stale_has_unit_and_expected_key():
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")
    r = chk.evaluate(chk.DEFAULT_TIMERS, dump, list(CAL), chk.parse_now("2026-12-04T09:55:00+08:00"))
    assert [f["kind"] for f in r["findings"]] == ["stale"]
    key = r["findings"][0]["key"]
    assert key == f"exec_timer_stale|{PLACE}|20261204T0915|g0"
    assert PLACE in key and "20261204T0915" in key  # 键含 unit + 应触发时点


def test_evaluate_non_trading_day_no_findings():
    now = chk.parse_now("2026-12-05T10:00:00+08:00")  # 周六
    r = chk.evaluate(chk.DEFAULT_TIMERS, {}, list(CAL), now)
    assert r["trading_day"] is False and r["findings"] == []


def test_evaluate_missing_and_inactive_distinct():
    dump = _all_fresh()
    dump[PLACE] = {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead"}
    dump[CONFIRM] = _props("2026-12-04 09:45:01", active="inactive")
    r = chk.evaluate(chk.DEFAULT_TIMERS, dump, list(CAL), chk.parse_now("2026-12-04T09:55:00+08:00"))
    kinds = {f["unit"]: f["kind"] for f in r["findings"]}
    assert kinds[PLACE] == "missing"
    assert kinds[CONFIRM] == "inactive"
    place = next(f for f in r["findings"] if f["unit"] == PLACE)
    confirm = next(f for f in r["findings"] if f["unit"] == CONFIRM)
    assert "不存在" in place["detail"] and "已停止" in confirm["detail"]
    assert place["key"].startswith("exec_timer_missing|")
    assert confirm["key"].startswith("exec_timer_inactive|")


def test_evaluate_never_triggered_is_stale():
    dump = _all_fresh()
    dump[PLACE] = _props(None)
    r = chk.evaluate(chk.DEFAULT_TIMERS, dump, list(CAL), chk.parse_now("2026-12-04T09:55:00+08:00"))
    assert r["findings"][0]["kind"] == "stale"
    assert "从未触发" in r["findings"][0]["detail"]


def test_evaluate_unreadable_is_not_healthy_and_not_finding():
    dump = _all_fresh()
    dump[PLACE] = {}
    r = chk.evaluate(chk.DEFAULT_TIMERS, dump, list(CAL), chk.parse_now("2026-12-04T09:55:00+08:00"))
    assert r["findings"] == []
    assert r["unreadable_units"] == {PLACE}
    assert PLACE not in r["healthy_units"]  # 不能拿「读不到」当健康(否则会发假恢复)


# ══════════════════════ ② CLI: dry / 开关 / 无法判定 ══════════════════════
def test_dry_run_zero_side_effects(tmp_path, monkeypatch):
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")
    env = _env(tmp_path, dump)
    assert _run(env, "2026-12-04T09:55:00+08:00") == 1
    assert not env["log"].exists(), "dry 模式不得 spawn notify"
    assert not env["state"].exists(), "dry 模式不得写状态"


def test_notify_flag_without_env_is_still_dry(tmp_path, monkeypatch):
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")
    env = _env(tmp_path, dump)
    assert _run(env, "2026-12-04T09:55:00+08:00", "--notify", "--notify-script", str(env["stub"])) == 1
    assert not env["log"].exists()
    assert not env["state"].exists()


def test_non_trading_day_cli_ok(tmp_path, monkeypatch):
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")
    env = _env(tmp_path, dump)
    assert _run(env, "2026-12-05T10:00:00+08:00", "--notify",
                "--notify-script", str(env["stub"])) == 0
    assert not env["log"].exists() and not env["state"].exists()


def test_all_unreadable_exit_2(tmp_path):
    env = _env(tmp_path, {})  # 7 条全 {}
    assert _run(env, "2026-12-04T09:55:00+08:00") == 2


def test_missing_calendar_exit_2(tmp_path):
    env = _env(tmp_path, _all_fresh())
    env["cal"].unlink()
    assert _run(env, "2026-12-04T09:55:00+08:00") == 2


def test_mute_zero_side_effects(tmp_path, monkeypatch):
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")
    env = _env(tmp_path, dump)
    assert _run(env, "2026-12-04T09:55:00+08:00", "--mute") == 0
    assert not env["log"].exists() and not env["state"].exists()


# ══════════════════════ ③ CLI: 真发 / 去重 / 恢复(桩) ══════════════════════
def test_real_send_once_then_dedup(tmp_path, monkeypatch):
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")
    env = _env(tmp_path, dump)
    extra = ("--notify", "--notify-script", str(env["stub"]))
    with ZeroOutboundTrap() as trap:
        assert _run(env, "2026-12-04T09:55:00+08:00", *extra) == 0  # 已处置 ⇒ 0(防二次告警)
        calls = env["log"].read_text(encoding="utf-8").strip().splitlines()
        assert len(calls) == 1
        assert "--severe" in calls[0] and "--dedup-key" in calls[0]
        assert "--dedup-window 86400" in calls[0]
        assert f"exec_timer_stale|{PLACE}|20261204T0915" in calls[0]
        assert env["state"].exists()
        # 同日再跑(12:00): 同 key 24h 内不重复(buy_fill 当日已触发, 不引入新 finding)
        _env_write_dump(env, {**_all_fresh_late(), PLACE: _props("2026-12-03 09:15:01")})
        assert _run(env, "2026-12-04T12:00:00+08:00", *extra) == 0
        assert len(env["log"].read_text(encoding="utf-8").strip().splitlines()) == 1
        assert trap.hits == [], f"零外发被破坏: {trap.hits}"


def test_recovery_sent_once_then_cleared(tmp_path, monkeypatch):
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    stale = _all_fresh()
    stale[PLACE] = _props("2026-12-03 09:15:01")
    env = _env(tmp_path, stale)
    extra = ("--notify", "--notify-script", str(env["stub"]))
    with ZeroOutboundTrap() as trap:
        assert _run(env, "2026-12-04T09:55:00+08:00", *extra) == 0
        # 15:15 恢复: place 当日已触发 + 全链健康
        fresh = _all_fresh_late()
        fresh[SIM_SELL_ORDER] = _props("2026-12-04 14:55:01")
        fresh[TAIL] = _props("2026-12-04 14:57:00")
        fresh[SELL] = _props("2026-12-04 14:58:00")
        fresh[SUMMARY] = _props("2026-12-04 15:05:00")
        fresh[DUE] = _props("2026-12-04 14:50:00")
        _env_write_dump(env, fresh)
        assert _run(env, "2026-12-04T15:15:00+08:00", *extra) == 0
        calls = env["log"].read_text(encoding="utf-8").strip().splitlines()
        assert len(calls) == 2
        assert "[恢复][执行器]" in calls[1]
        assert "_recovery" in calls[1]
        saved = json.loads(env["state"].read_text(encoding="utf-8"))
        assert [k for k in saved if not k.startswith("_")] == []  # 告警键已清
        assert saved["_generations"] == {PLACE: 1}  # F1: 恢复代数 +1
        # 再跑一次: 不得重复恢复
        assert _run(env, "2026-12-04T15:20:00+08:00", *extra) == 0
        assert len(env["log"].read_text(encoding="utf-8").strip().splitlines()) == 2
        assert trap.hits == []


def test_no_false_recovery_when_unit_not_due(tmp_path, monkeypatch):
    """键还 open 时, 本轮该 unit 未到点(not_due)不得发恢复。"""
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    stale = _all_fresh()
    stale[RECON] = _props("2026-12-03 22:00:00")  # 12-03 23:05 未触发
    env = _env(tmp_path, stale)
    extra = ("--notify", "--notify-script", str(env["stub"]))
    assert _run(env, "2026-12-04T09:55:00+08:00", *extra) == 0  # 回看 12-03 reconcile → stale
    assert len(env["log"].read_text(encoding="utf-8").strip().splitlines()) == 1
    # 只保留今天一天日历, 08:00 时 place 等均未到点 → 全部 not_due/unreadable 不判
    _env_write_cal(env, (D4,))
    fresh = _all_fresh()
    _env_write_dump(env, fresh)
    assert _run(env, "2026-12-04T08:00:00+08:00", *extra) == 0
    assert len(env["log"].read_text(encoding="utf-8").strip().splitlines()) == 1  # 没多发恢复
    assert json.loads(env["state"].read_text(encoding="utf-8")) != {}


def test_failed_notify_does_not_land_state_and_retries(tmp_path, monkeypatch):
    """判据 = notify_state 三态: 全渠道未发出(failed) ⇒ 不落签, 下一轮重试(不吞真故障)。"""
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")
    env = _env(tmp_path, dump)
    fail_stub = tmp_path / "fail_notify.py"
    fail_log = tmp_path / "fail_calls.txt"
    fail_stub.write_text(
        "import sys\n"
        f"open({str(fail_log)!r}, 'a', encoding='utf-8').write('x\\n')\n"
        "sys.stderr.write('[notify] 汇总：全部渠道未发出（email/feishu）\\n')\n",
        encoding="utf-8")
    extra = ("--notify", "--notify-script", str(fail_stub))
    assert _run(env, "2026-12-04T09:55:00+08:00", *extra) == 2  # 未确认发出 ⇒ fail-visible
    assert not env["state"].exists(), "未确认发出不得落签"
    _env_write_dump(env, {**_all_fresh_late(), PLACE: _props("2026-12-03 09:15:01")})
    assert _run(env, "2026-12-04T10:30:00+08:00", *extra) == 2  # 同 key 无落签 ⇒ 重试
    assert len(fail_log.read_text(encoding="utf-8").strip().splitlines()) == 2


def test_cross_day_new_expected_new_key_alerts_again(tmp_path, monkeypatch):
    """跨日(隔周末)应触发点前进 ⇒ 新 key, 24h 窗已过 ⇒ 再报(不把昨天的抑制套到今天)。"""
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")
    env = _env(tmp_path, dump)
    extra = ("--notify", "--notify-script", str(env["stub"]))
    assert _run(env, "2026-12-04T09:58:00+08:00", *extra) == 0
    # 周一: 其余 unit 用 12-04/12-07 的触发值保持健康, 只有 place 仍旧(12-03)
    monday = {
        PLACE: _props("2026-12-04 09:15:01"),
        CONFIRM: _props("2026-12-07 09:45:01"),
        DUE: _props("2026-12-04 14:50:00"),
        TAIL: _props("2026-12-04 14:57:00"),
        SELL: _props("2026-12-04 14:58:00"),
        SUMMARY: _props("2026-12-04 15:05:00"),
        RECON: _props("2026-12-04 23:05:00"),
        SIM_SIGNAL: _props("2026-12-04 22:45:01"),
        SIM_BUY_FILL: _props("2026-12-04 09:50:01"),
        SIM_SELL_ORDER: _props("2026-12-04 14:55:01"),
        SIM_SETTLE: _props("2026-12-04 22:50:01"),
    }
    _env_write_dump(env, monday)
    assert _run(env, "2026-12-07T09:58:00+08:00", *extra) == 0
    calls = env["log"].read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 2
    assert "20261204T0915" in calls[0] and "20261207T0915" in calls[1]
    assert json.loads(env["state"].read_text(encoding="utf-8")).keys() >= {
        f"exec_timer_stale|{PLACE}|20261204T0915|g0",
        f"exec_timer_stale|{PLACE}|20261207T0915|g0",
    }


def test_missing_timer_key_stable_before_due(tmp_path, monkeypatch):
    """未到点时(日历只有今天)缺 timer: 键锚用「今天的计划点」, 不随 now 分钟变化轰炸。"""
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    dump = _all_fresh()
    dump[PLACE] = {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead"}
    env = _env(tmp_path, dump, dates=(D4,))
    extra = ("--notify", "--notify-script", str(env["stub"]))
    assert _run(env, "2026-12-04T08:00:00+08:00", *extra) == 0
    assert _run(env, "2026-12-04T08:07:00+08:00", *extra) == 0  # 同 key → 24h 去重
    calls = env["log"].read_text(encoding="utf-8").strip().splitlines()
    assert len(calls) == 1
    assert f"exec_timer_missing|{PLACE}|20261204T0915|g0" in calls[0]


# ══════════════════════ ④ 复审返修(F1/F2/D5/D6/D1/D3/D9)══════════════════════
def _dedup_stub(tmp_path):
    """按 notify.py 的 dedup 契约打桩: 同 key 在窗口内 → suppress 行, 否则记 key 并打 sent 行。

    这不是随便的桩: 它复刻 `notify.py check_dedup` 的可观测行为(同 key 窗口内只发一次),
    用来证明「恢复后同日再异常」的新 key 不会被恢复前的 24h 窗吞(F1)。
    """
    stub = tmp_path / "dedup_notify.py"
    dedup = tmp_path / "dedup_state.json"
    log = tmp_path / "dedup_calls.txt"
    stub.write_text(
        "import sys, json, time\n"
        "a = sys.argv[1:]\n"
        "key = a[a.index('--dedup-key') + 1]\n"
        "win = int(a[a.index('--dedup-window') + 1])\n"
        f"p = {str(dedup)!r}\n"
        "try:\n"
        "    st = json.load(open(p, encoding='utf-8'))\n"
        "except Exception:\n"
        "    st = {}\n"
        "now = time.time()\n"
        "if key in st and now - st[key] < win:\n"
        f"    open({str(log)!r}, 'a', encoding='utf-8').write('SUPPRESS ' + key + '\\n')\n"
        "    sys.stderr.write('[notify][dedup] suppress key=' + key + ' 24h 内已发, 不重发\\n')\n"
        "else:\n"
        "    st[key] = now\n"
        "    json.dump(st, open(p, 'w', encoding='utf-8'))\n"
        f"    open({str(log)!r}, 'a', encoding='utf-8').write('SENT ' + key + '\\n')\n"
        "    sys.stderr.write('[notify] 汇总：已发出 email/feishu\\n')\n",
        encoding="utf-8",
    )
    return stub, log


def test_f1_recovery_generation_not_swallowed_same_day(tmp_path, monkeypatch):
    """告警 → 恢复 → 同日再异常: 代数让新 key 不被旧 24h 窗吞; 恢复消息也换新键。"""
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    stub, log = _dedup_stub(tmp_path)
    dump = _all_fresh()
    dump[PLACE] = {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead"}
    env = _env(tmp_path, dump)
    extra = ("--notify", "--notify-script", str(stub))
    with ZeroOutboundTrap() as trap:
        assert _run(env, "2026-12-04T09:58:00+08:00", *extra) == 0
        # 恢复: place 已加载 + 当天已触发(buy_fill 同时刻已到点, 用 late fixture 防引入新 finding)
        _env_write_dump(env, _all_fresh_late())
        assert _run(env, "2026-12-04T10:30:00+08:00", *extra) == 0
        # 同日再异常(同一 kind/同一应触发时点): 必须拿到 g1 新键并发得出去
        _env_write_dump(env, {**dump, SIM_BUY_FILL: _props("2026-12-04 09:50:01")})
        assert _run(env, "2026-12-04T11:00:00+08:00", *extra) == 0
        outcomes = log.read_text(encoding="utf-8").strip().splitlines()
        assert len(outcomes) == 3, outcomes
        assert outcomes[0].startswith("SENT ") and "|g0" in outcomes[0]
        assert outcomes[1].startswith("SENT ") and "g0_recovery" in outcomes[1]
        assert outcomes[2].startswith("SENT ") and "|g1" in outcomes[2], \
            f"恢复后同日再异常被旧 24h 窗吞: {outcomes}"
        assert trap.hits == []


def test_f2_grace10_covers_1515_and_2315_same_day():
    """F2: grace 统一 10 分钟后, 15:15 要看得到 summary 15:05, 23:15 要看得到 reconcile 23:05。"""
    summary = next(t for t in chk.DEFAULT_TIMERS if t.unit == SUMMARY)
    recon = next(t for t in chk.DEFAULT_TIMERS if t.unit == RECON)
    assert summary.grace_minutes == 10 and recon.grace_minutes == 10
    assert chk.latest_due_point(summary, list(CAL), chk.parse_now("2026-12-04T15:14:00+08:00")) \
        .strftime("%m-%d %H:%M") == "12-03 15:05"
    assert chk.latest_due_point(summary, list(CAL), chk.parse_now("2026-12-04T15:15:00+08:00")) \
        .strftime("%m-%d %H:%M") == "12-04 15:05"
    assert chk.latest_due_point(recon, list(CAL), chk.parse_now("2026-12-04T23:14:00+08:00")) \
        .strftime("%m-%d %H:%M") == "12-03 23:05"
    assert chk.latest_due_point(recon, list(CAL), chk.parse_now("2026-12-04T23:15:00+08:00")) \
        .strftime("%m-%d %H:%M") == "12-04 23:05"
    # 边界整点 also due: 15:15 当天 summary 已触发 → healthy; 未触发 → stale(当天, 不是昨天)
    dump = {
        PLACE: _props("2026-12-04 09:15:01"),
        CONFIRM: _props("2026-12-04 09:45:01"),
        DUE: _props("2026-12-04 14:50:00"),
        TAIL: _props("2026-12-04 14:57:00"),
        SELL: _props("2026-12-04 14:58:00"),
        SUMMARY: _props("2026-12-04 15:05:00"),
        RECON: _props("2026-12-04 23:05:00"),
    }
    r = chk.evaluate(chk.DEFAULT_TIMERS, dump, list(CAL), chk.parse_now("2026-12-04T23:15:00+08:00"))
    assert r["findings"] == []


def test_d5_first_run_exempt_within_24h():
    """新装 timer 24h 内且从未触发 → not_due(不告警/不发假恢复); 超 24h → stale。"""
    dump = _all_fresh()
    dump[PLACE] = _props(None, active_enter="2026-12-03 20:00:00")  # 13.9h 前
    now = chk.parse_now("2026-12-04T09:58:00+08:00")
    r = chk.evaluate(chk.DEFAULT_TIMERS, dump, list(CAL), now)
    assert r["findings"] == []
    assert next(x for x in r["results"] if x["unit"] == PLACE)["kind"] == "not_due"
    dump[PLACE] = _props(None, active_enter="2026-12-02 09:58:00")  # 48h 前
    r = chk.evaluate(chk.DEFAULT_TIMERS, dump, list(CAL), now)
    assert [f["kind"] for f in r["findings"]] == ["stale"]


def test_d6_future_last_trigger_is_anomaly():
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-04 10:10:00")  # now 09:58, 超前 12 分钟
    r = chk.evaluate(chk.DEFAULT_TIMERS, dump, list(CAL), chk.parse_now("2026-12-04T09:58:00+08:00"))
    assert [f["kind"] for f in r["findings"]] == ["clock_skew"]
    assert r["findings"][0]["key"].startswith("exec_timer_clock_skew|")


def test_d1_stale_calendar_exit_2(tmp_path, monkeypatch):
    env = _env(tmp_path, _all_fresh(), dates=(D3,))  # 日历只到 12-03
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    assert _run(env, "2026-12-04T09:58:00+08:00", "--notify",
                "--notify-script", str(env["stub"])) == 2
    assert not env["log"].exists() and not env["state"].exists()


def test_d3_partial_unreadable_with_findings_exit_2(tmp_path, monkeypatch):
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "1")
    dump = _all_fresh()
    dump[PLACE] = _props("2026-12-03 09:15:01")  # stale finding
    dump[CONFIRM] = {}                            # 单条读不到
    env = _env(tmp_path, dump)
    assert _run(env, "2026-12-04T09:58:00+08:00", "--notify",
                "--notify-script", str(env["stub"])) == 2
    # 其它 findings 仍要发出(只是整轮 rc=2 表示没判完)
    assert len(env["log"].read_text(encoding="utf-8").strip().splitlines()) == 1


def test_d9_dedup_window_zero_rejected(tmp_path):
    env = _env(tmp_path, _all_fresh())
    with pytest.raises(SystemExit):
        _run(env, "2026-12-04T09:58:00+08:00", "--dedup-window", "0")


def _env_write_dump(env, dump):
    env["dump"].write_text(json.dumps(dump), encoding="utf-8")


def _env_write_cal(env, dates):
    env["cal"].write_text("\n".join(dates) + "\n", encoding="utf-8")