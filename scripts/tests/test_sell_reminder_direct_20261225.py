# -*- coding: utf-8 -*-
"""#430:到期卖出提醒走「业务结果直达」(不受 EXEC_ALERTS_ENABLED 开关约束)。

依据(2026-12-24 #430 派单 + 云上实测):
- 云上 `trade-sell-due-reminder.service` 实测 `EXEC_ALERTS_ENABLED=0`
  (`systemctl show -p Environment`,2026-12-25 核实体);
- 2026-12-23 14:50 日志:due=1(159059),却 `[alert][off] ... skipped=true`
  ⇒ 到期卖出提醒被开关静默吞掉(哑告警)。#426 已把 day_unfilled 改 `bypass_switch`,
  同类风险当时未处理,本次对齐。

证据用例(§5.7,先写后实现):
① 开关显式置 0(复刻云上实态)时,卖出提醒仍真发(subprocess 打桩断言单次调用、无 --dry-run);
② 开关未设(env 缺省)时同样直达;
③ dry-run 优先:`--notify-dry-run` 打进 `--dry-run`,演练不真发;
④ 24h 去重契约不变:`sell_due_{date}_{etf}` + window 86400,多标的各一条;
⑤ `send_custom` 未传 `bypass_switch` 时仍受开关约束(其它自定义调用方语义不被动改)。

红线:tmp_path + subprocess 打桩,不发外网、不写生产树。
"""
from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import exec_alerts  # noqa: E402
import check_sell_due_reminder as rem  # noqa: E402
import sim_trade_db as db  # noqa: E402
from test_sell_due_reminder_20261203 import DAY, _seed as seed  # noqa: E402


class _Proc:
    returncode = 0
    stderr = ""


def _spy_notify(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(exec_alerts.subprocess, "run",
                        lambda argv, **k: (calls.append(list(argv)), _Proc())[1])
    return calls


# ---------------------------------------------------------------- 证据用例 ①/④
def test_switch_explicit_zero_still_sends_with_24h_dedup(tmp_path, monkeypatch):
    """云上实态 EXEC_ALERTS_ENABLED=0 ⇒ 仍真发(单次调用),去重键/窗口不变。"""
    db_path = seed(tmp_path)
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "0")
    calls = _spy_notify(monkeypatch)

    rc = rem.main(["--date", DAY, "--db", str(db_path),
                   "--steps-path", str(tmp_path / "none.json")])
    assert rc == 0
    assert len(calls) == 1, [c[2] for c in calls]
    argv = calls[0]
    assert "今日到期卖出" in argv[2]
    assert argv[argv.index("--dedup-key") + 1] == f"sell_due_{DAY}_510300"
    assert argv[argv.index("--dedup-window") + 1] == "86400"
    assert "--severe" in argv
    assert "--dry-run" not in argv  # 真发:开关关闭也直达


# ---------------------------------------------------------------- 证据用例 ②
def test_switch_unset_still_sends(tmp_path, monkeypatch):
    """env 缺省(换环境未设开关)时同样直达,不只处理显式 0。"""
    db_path = seed(tmp_path)
    monkeypatch.delenv("EXEC_ALERTS_ENABLED", raising=False)
    calls = _spy_notify(monkeypatch)

    assert rem.main(["--date", DAY, "--db", str(db_path),
                     "--steps-path", str(tmp_path / "none.json")]) == 0
    assert len(calls) == 1 and "--dry-run" not in calls[0]


# ---------------------------------------------------------------- 证据用例 ③
def test_dry_run_takes_priority_over_bypass(tmp_path, monkeypatch):
    """--notify-dry-run 优先生效:开关关闭 + 直达,仍只打 --dry-run(不真发)。"""
    db_path = seed(tmp_path)
    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "0")
    calls = _spy_notify(monkeypatch)

    assert rem.main(["--date", DAY, "--db", str(db_path),
                     "--steps-path", str(tmp_path / "none.json"),
                     "--notify-dry-run"]) == 0
    assert len(calls) == 1
    assert "--dry-run" in calls[0] and "--severe" in calls[0]


# ---------------------------------------------------------------- 证据用例 ⑤
def test_send_custom_default_still_gated_by_switch(monkeypatch):
    """未显式 bypass 的 send_custom 调用方:开关关闭仍被拦(不被动扩面)。"""
    calls = _spy_notify(monkeypatch)
    res = exec_alerts.send_custom(subject="[提醒] x", body="y",
                                  dedup_key="sell_due_20261225_000000", env={})
    assert res["skipped"] is True and calls == []


def test_send_custom_bypass_sends_when_switch_off(monkeypatch):
    """bypass_switch=True:开关关闭直达 notify.py(无 --dry-run);键/窗仍 24h。"""
    calls = _spy_notify(monkeypatch)
    res = exec_alerts.send_custom(subject="[提醒] x", body="y",
                                  dedup_key="sell_due_20261225_159059",
                                  env={"EXEC_ALERTS_ENABLED": "0"},
                                  bypass_switch=True)
    assert res["skipped"] is False and res["rc"] == 0
    assert len(calls) == 1
    argv = calls[0]
    assert argv[argv.index("--dedup-key") + 1] == "sell_due_20261225_159059"
    assert argv[argv.index("--dedup-window") + 1] == "86400"
    assert "--severe" in argv and "--dry-run" not in argv


# ---------------------------------------------------------------- 多标的(2 ETF)
def test_two_due_etfs_each_get_own_dedup_key(tmp_path, monkeypatch):
    """2 只当日到期 → 2 条,各用 `sell_due_{date}_{etf}` 键、窗口 86400(去重按标的独立)。"""
    db_path = seed(tmp_path)  # 510300
    now = db.now_iso()
    con = db.init_db(db_path)
    db.insert_or_ignore(con, "sim_trade_signal", {
        "signal_id": "sig2", "schema_version": 2, "strategy": "A",
        "signal_date": "20261123", "exec_date": "20261124", "sell_due_date": DAY,
        "index_id": "159915", "etf_code": "159023", "etf_name": "养殖ETF万家",
        "signal": "buy", "source": "log", "frozen_at": now,
        "trigger_source": "nextday_plan.json", "created_at": now,
    })
    db.insert_or_ignore(con, "sim_trade_order", {
        "order_id": "ord2b", "signal_id": "sig2", "strategy": "A", "side": "buy",
        "action": "open", "etf_code": "159023", "intended_at": "09:30",
        "triggered_at": now, "trigger_source": "test", "initial_status": "filled",
        "created_at": now,
    })
    db.insert_or_ignore(con, "sim_trade_fill", {
        "fill_id": "fill2b", "order_id": "ord2b", "side": "buy", "fill_date": "20261124",
        "fill_time": "09:30", "price_kind": "open", "price_raw": 1.0,
        "shares_real": 10000.0, "source": "realtime", "status": "confirmed",
        "executor": "sim", "created_at": now,
    })
    con.commit()
    con.close()

    monkeypatch.setenv("EXEC_ALERTS_ENABLED", "0")
    calls = _spy_notify(monkeypatch)
    assert rem.main(["--date", DAY, "--db", str(db_path),
                     "--steps-path", str(tmp_path / "none.json")]) == 0
    assert len(calls) == 2
    keys = sorted(a[a.index("--dedup-key") + 1] for a in calls)
    assert keys == [f"sell_due_{DAY}_159023", f"sell_due_{DAY}_510300"]
    assert all(a[a.index("--dedup-window") + 1] == "86400" for a in calls)
    assert all("--dry-run" not in a for a in calls)
