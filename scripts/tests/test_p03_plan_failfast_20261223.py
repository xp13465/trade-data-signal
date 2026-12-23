# -*- coding: utf-8 -*-
"""P0-3 计划生成层 fail-fast 用例(2026-12-23 实施, 先写用例后改码 §5.7)。

事故(RCA 实证): 交易日历截断到 20261231(2027 日历未补齐)时, nextday_plan_generator 算不出
「信号日后第 10 个交易日」, 旧实现 sell_date 置空仍照写 auto_trade_steps(seq5 "sell_date": null /
"第 10 个交易日(None)")并 22:31 发出「明日买入计划」; 15 分钟后 sim_trade_trigger 因同一原因
SystemExit 且无业务告警。

覆盖(证据用例):
  ① 事故态 fixture(截断日历 20261231 + 20261222 信号): rc=3、severe 告警、auto_trade_steps 无新行、
     「明日买入计划」通知未发、nextday_plan.json 不被覆盖;
  ② 正常 2027 日历: rc=0、plan/steps 完整且 seq5 sell_date 非空(== 20270106);
  ③ 空计划日(20261231 无信号): rc=0 不误伤(空计划文档 + 空计划通知), 无 steps 写入。
  ④ 迁移遗留不完整组 + 截断日历: 算不出卖出日的组整组跳过不写 null, 其余组正常补齐
     (审查 PASS 后同类收口; 下游 nextday_exec 用 `sell_date or date` 回退会把 null 误判到期)。

零时敏(L51): --date 显式注入 + 日历文件显式注入(REPO/ROOT/GIT_REPO 全部 monkeypatch 到 tmp);
  notify / R2 / 计划构建 / 回填全部打桩, 零真实外发、零真实 DB 读。
"""
import inspect
import json
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import nextday_plan_generator as m  # noqa: E402

T_SIGNAL = "20261222"
T_EMPTY = "20261231"

# 显式日历 fixture(不与生产 data/trade_dates.txt 交互; 20270101 元旦按休市跳过)
FULL_2027 = [
    "20261214", "20261215", "20261216", "20261217", "20261218",
    "20261221", "20261222", "20261223", "20261224", "20261225",
    "20261228", "20261229", "20261230", "20261231",
    "20270104", "20270105", "20270106", "20270107", "20270108",
    "20270111", "20270112", "20270113", "20270114", "20270115",
]
TRUNCATED_2026 = [d for d in FULL_2027 if d <= "20261231"]  # 事故态: 2027 日历缺失
# 信号日 20261222 后第 10 个交易日: 23/24/25/28/29/30/31/0104/0105/0106 → 20270106
EXPECTED_SELL = "20270106"


def _plan_fixture(signal_date=T_SIGNAL, code="159059"):
    return [{
        "etf_code": code,
        "etf_name": "纳斯达克100ETF",
        "prev_close": 1.234,
        "amount": 10000,
        "signal": "buy",
        "track_score": 88.1,
        "signal_date": signal_date,
        "buy_date": "20261223",
    }]


class _Env:
    """一次运行的 tmp 双树环境 + 全部打桩。"""

    def __init__(self, monkeypatch, tmp_path, calendar, plan):
        self.alerts = []
        self.notify_calls = []
        self.r2_calls = []
        self.logs = []
        repo = tmp_path / "repo"          # 数据根 REPO
        root = tmp_path / "root"          # 代码根 ROOT
        git = tmp_path / "git"            # 代码树 GIT_REPO
        for d in (repo / "data", repo / "static-site" / "data",
                  root / "data", git / "static-site" / "data"):
            d.mkdir(parents=True, exist_ok=True)
        # 日历显式注入: 生产文件不动, 只写 tmp REPO/data/trade_dates.txt(被测代码按 REPO 路径读)
        (repo / "data" / "trade_dates.txt").write_text("\n".join(calendar) + "\n", encoding="utf-8")
        # 空的 sent_db(生成器会 connect; 业务查询由打桩的 _build_plan_for_day 避开)
        con = sqlite3.connect(repo / "data" / "sentiment.db")
        con.close()
        monkeypatch.setattr(m, "REPO", repo)
        monkeypatch.setattr(m, "ROOT", root)
        monkeypatch.setattr(m, "GIT_REPO", git)
        self.repo, self.root, self.git = repo, root, git

        def fake_run(cmd, **kwargs):
            self.notify_calls.append(list(cmd))
            return types.SimpleNamespace(returncode=0, stdout="已发出\n", stderr="")

        monkeypatch.setattr(m, "subprocess", types.SimpleNamespace(
            run=fake_run, TimeoutExpired=subprocess.TimeoutExpired))
        monkeypatch.setattr(m, "log", lambda msg: self.logs.append(str(msg)))
        monkeypatch.setattr(m, "_severe_alert",
                            lambda s, b, **kw: self.alerts.append((s, b)))
        monkeypatch.setattr(m, "_load_json", lambda name, base: {})
        monkeypatch.setattr(m, "load_config", lambda: {})
        monkeypatch.setattr(m, "kp", types.SimpleNamespace(S06Resolver=lambda doc: object()))
        monkeypatch.setattr(m, "appq", types.SimpleNamespace(
            _etf_freeze=lambda: {}, sigstats=types.SimpleNamespace(load=lambda: {})))
        monkeypatch.setattr(m, "_etf_daily_dates", lambda db: list(calendar))
        monkeypatch.setattr(m, "_plan_stale_codes", lambda db, pl, t: [])
        monkeypatch.setattr(m, "_build_plan_for_day",
                            lambda conn, cfg, db, td, Tb, fr, ss, s06, **kw: (
                                list(plan) if str(Tb) == T_SIGNAL else []))
        monkeypatch.setattr(m, "_load_authoritative_log", lambda *a, **k: {})
        monkeypatch.setattr(m, "_uphold_plan_r2_upload",
                            lambda files, t: self.r2_calls.append((list(files), t)) or 0)
        monkeypatch.setattr(m, "_backfill_historical_groups", lambda *a, **k: False)
        monkeypatch.delenv("OPS_DELIVERY_EVIDENCE_ENABLED", raising=False)

    def run(self, monkeypatch, date):
        monkeypatch.setattr(sys, "argv", ["nextday_plan_generator.py", "--date", date])
        return inspect.unwrap(m.main)()

    def plan_notify_only(self):
        return [c for c in self.notify_calls if any("notify.py" in str(x) for x in c)]

    def plan_subjects(self):
        return [c[2] for c in self.plan_notify_only() if len(c) > 2]


def test_plan_sell_dates_helper_truncated_and_full():
    """helper 层直接证明因果与边界: 截断日历算不出 → ""; 补全 2027 → 20270106。"""
    assert m._plan_sell_dates(TRUNCATED_2026, _plan_fixture()) == [""]
    assert m._plan_sell_dates(FULL_2027, _plan_fixture()) == [EXPECTED_SELL]
    assert m._plan_sell_dates([], _plan_fixture()) == [""]
    assert m._plan_sell_dates(FULL_2027, []) == []
    # 边界: T 之后恰好 10 个交易日 → 可算; 恰好 9 个 → 算不出
    after = [d for d in FULL_2027 if d > T_SIGNAL]
    assert m._plan_sell_dates([T_SIGNAL] + after[:10], _plan_fixture()) == [after[9]]
    assert m._plan_sell_dates([T_SIGNAL] + after[:9], _plan_fixture()) == [""]
    # 输入域: plan 条目缺 signal_date(防御) → 算不出, 不得静默当成可算
    assert m._plan_sell_dates(FULL_2027, [{"etf_code": "X"}]) == [""]


def test_migration_skips_group_when_sell_date_uncomputable(monkeypatch):
    """迁移(遗留不完整组): 日历末尾窗口算不出卖出日 → 跳过该组不写 null; 其余组正常补齐。

    判别力: 若改回「写 seq5 sell_date=null」, A 组行数断言与 null 断言都会红。
    """
    logs = []
    monkeypatch.setattr(m, "log", lambda msg: logs.append(str(msg)))
    steps = [
        # A 组: buy_date=20261231 在日历末尾, 第 9 个交易日不存在 → 算不出 → 应整组跳过
        {"date": "20261231", "seq": 1, "etf_code": "AAA", "etf_name": "末组", "order_price": 1.0,
         "amount": 10000, "signal": "buy", "track_score": 80.0},
        # B 组: buy_date=20261214, 第 9 个交易日 = 20261225 → 正常补齐 seq2/3/5
        {"date": "20261214", "seq": 1, "etf_code": "BBB", "etf_name": "前组", "order_price": 2.0,
         "amount": 10000, "signal": "buy", "track_score": 70.0},
    ]
    changed = m._backfill_missing_seqs(steps, TRUNCATED_2026, "2026-12-23 22:30:00")

    assert changed is True
    aaa = [s for s in steps if s.get("etf_code") == "AAA"]
    assert len(aaa) == 1, "A 组算不出卖出日必须整组跳过, 不得补任何行"
    assert not any(s.get("sell_date", "absent") is None for s in steps), "任何行都不得出现 null sell_date"
    seq5 = [s for s in steps if s.get("seq") == 5]
    assert seq5 and all(str(s.get("sell_date") or "") for s in seq5)
    bbb = [s for s in steps if s.get("etf_code") == "BBB"]
    assert sorted(s["seq"] for s in bbb) == [1, 2, 3, 5]
    assert [s["sell_date"] for s in bbb if s["seq"] == 5] == ["20261225"]
    assert any("迁移跳过 AAA" in x for x in logs)


def test_truncated_calendar_fail_fast_no_plan_no_notify(monkeypatch, tmp_path):
    """证据①: 事故态 → rc≠0 + severe 告警 + auto_trade_steps 无新行 + 计划通知未发 + 计划文档不覆盖。"""
    env = _Env(monkeypatch, tmp_path, TRUNCATED_2026, _plan_fixture())
    data_dir = env.repo / "static-site" / "data"
    old_steps = '{"schema_version": "v1", "steps": [{"date": "20261219", "seq": 1, "etf_code": "OLD"}]}'
    old_plan = '{"date": "20261219", "plan": [{"etf_code": "OLD"}]}'
    (data_dir / "auto_trade_steps.json").write_text(old_steps, encoding="utf-8")
    (data_dir / "nextday_plan.json").write_text(old_plan, encoding="utf-8")

    rc = env.run(monkeypatch, T_SIGNAL)

    assert rc != 0 and rc == 3, f"截断日历计划非空必须非零退出(3), 实际 {rc}"
    assert env.alerts, "必须发 severe 告警"
    assert "D+10 卖出日" in env.alerts[0][0] and "159059" in env.alerts[0][1]
    assert env.plan_notify_only() == [], "「明日买入计划」通知必须未发"
    assert env.r2_calls == [], "fail-fast 不得上传 R2(不发布的计划不进线上)"
    assert (data_dir / "auto_trade_steps.json").read_text(encoding="utf-8") == old_steps, "不得写新行为链"
    assert (data_dir / "nextday_plan.json").read_text(encoding="utf-8") == old_plan, "计划文档不得被覆盖"
    assert not (env.root / "data" / "nextday_plan.json").exists()
    assert not (env.git / "static-site" / "data" / "auto_trade_steps.json").exists()
    assert any("无法算出 D+10 卖出日" in x for x in env.logs)


def test_full_2027_calendar_plan_and_steps_complete(monkeypatch, tmp_path):
    """证据②: 正常日历 → rc=0, plan/steps 完整, seq5 sell_date 非空且等于 20270106。"""
    env = _Env(monkeypatch, tmp_path, FULL_2027, _plan_fixture())

    rc = env.run(monkeypatch, T_SIGNAL)

    assert rc == 0, f"正常日历必须 rc=0, 实际 {rc}; logs={env.logs[-5:]}"
    steps_path = env.repo / "static-site" / "data" / "auto_trade_steps.json"
    steps = json.loads(steps_path.read_text(encoding="utf-8"))["steps"]
    assert sorted(s["seq"] for s in steps) == [1, 2, 3, 5]
    seq5 = [s for s in steps if s["seq"] == 5]
    assert len(seq5) == 1 and seq5[0]["sell_date"] == EXPECTED_SELL
    assert seq5[0]["date"] == "20261223"
    plan_doc = json.loads((env.repo / "static-site" / "data" / "nextday_plan.json").read_text(encoding="utf-8"))
    assert plan_doc["plan"][0]["etf_code"] == "159059" and not plan_doc.get("empty")
    assert any("明日买入计划 20261222" in s for s in env.plan_subjects())
    assert not env.alerts


def test_dry_run_does_not_send_alert_but_still_nonzero(monkeypatch, tmp_path):
    """--dry-run 契约不被破坏: 仍非零(不可执行), 但不外发 severe / 不写文件。"""
    env = _Env(monkeypatch, tmp_path, TRUNCATED_2026, _plan_fixture())
    monkeypatch.setattr(sys, "argv", ["nextday_plan_generator.py", "--date", T_SIGNAL, "--dry-run"])
    rc = inspect.unwrap(m.main)()
    assert rc == 3
    assert env.alerts == [] and env.notify_calls == []
    assert not (env.repo / "static-site" / "data" / "nextday_plan.json").exists()


def test_empty_plan_day_not_penalized(monkeypatch, tmp_path):
    """证据③: 空计划日 → rc=0 不误伤(空计划文档 + 空计划通知), 不写 steps。"""
    env = _Env(monkeypatch, tmp_path, FULL_2027, [])

    rc = env.run(monkeypatch, T_EMPTY)

    assert rc == 0, f"空计划日必须 rc=0, 实际 {rc}"
    plan_doc = json.loads((env.repo / "static-site" / "data" / "nextday_plan.json").read_text(encoding="utf-8"))
    assert plan_doc.get("empty") is True and "plan" not in plan_doc
    assert any("明日买入计划 20261231(空)" in s for s in env.plan_subjects())
    assert not (env.repo / "static-site" / "data" / "auto_trade_steps.json").exists()
    assert not env.alerts
