# -*- coding: utf-8 -*-
"""#397(2026-12-19): verify-r2 独立链产物「正主上传链当日已跑」per-key 时窗门控(方案 A')。

背景(12-18 调研报告 docs/ops/standalone-stale-governance-research-20261218.md):
verify-r2 排在独立链正主上传之前跑(00:47/02:15 凌晨轮 vs 正主 08:00/18:10/20:35 等)时,
本地已被生成端重写而 R2 仍是前轮版 —— 时窗错位的结构性滞后被算成「独立链产物脱节」,
12 月实发 4 条误报(12-05/12-12 直发 + 12-17 00:58/12-18 02:43 摘要)。门控判据 = 台账
per-key ts(_record_standalone_keys 每次成功上传刷新, 实测与 16 条链排期吻合):
  · ts 日期==今天  ⇒ 正主当日已跑; 仍 mismatch = 真故障候选, 照计照报;
  · ts<今天且≤72h  ⇒ 时窗错位, 只补传不计数(total_mismatch_found)不记名
    (stale_standalone_names / 连续轮次), mass_mismatch 与 stale 告警均不触发;
  · ts 距今 >72h   ⇒ 升级判据(链真死防静默), 照报;
  · key 不在台账 / ts 缺失或坏 ⇒ fail-open 照报(fund-nav #394 门控同款)。

被测面(scripts/upload_r2.py):
  A. `_standalone_primary_uploaded_today(key, ledger)`: 状态机九态(今日/昨日/71h/73h/
     不在台账/ts None/ts 坏/ts 未来/per-key 隔离)。
  B. `cmd_verify_r2` 集成: 时窗错位 55 个 ⇒ 计数归零不告警仍全量补传; 已跑仍 mismatch ⇒
     stale 告警照发; fail-open; per-key 隔离(只压 ts<今天的那个 key)。
  C. 12 月 4 条误报场景复算(§5.7 证据用例, 日期=告警台账实发时点, 用例内全量复刻
     对象名单/ts/规模/连续轮次, 断言 4 条全归零; 另附 72h 升级判别力正控: 同名单 ts>72h
     ⇒ 告警必须发出 = 真故障判别保留)。
  D. 台账消费闭环补口 `_record_standalone_gate_closure`: all-data / data-large 实际上传
     signal_stats/signal_freq ⇒ 补登记台账; 未上传不登记; 非闭环 key 不扩面。
  E. 判别力负控: 门控被删(stub 恒已跑) ⇒ B/C 的静默用例必须重新告警(防空断言假绿)。

时敏处理(§18 L51 / memory tests-freeze-today-must-inject):
  · 门控取 _now() ⇒ 用 R2_NOW_OVERRIDE env 注入场景时刻(生产单点冻结通道, 不替换
    标准库类); 周几用 _FakeDate 冻结(照 test_394 先例, 平日增量分支);
  · 状态文件/台账 ts 用「真实时钟相对值」或场景字面时刻, 不写死「今天」。

零网络/零 R2 写/零真实通知: s3_head/_upload_glob/_assert_no_double_upload/
_incremental_upload/_load_standalone_ledger 全 monkeypatch; notify 以 fake 模块注入
sys.modules(打桩铁律 memory: notify-script-selftest-must-stub); http.client.connect 阻断。
跑法: .venv/bin/python -m pytest -q scripts/tests/test_397_verify_r2_standalone_gate_20261219.py
"""
import datetime as _dt
import http.client
import json
import sys
import types
from pathlib import Path

import pytest

import upload_r2 as ur  # noqa: E402

STALE_STATE_NAME = ".r2_standalone_stale_state.json"   # 生产状态文件名(连续轮次用)


# ---------------- 冻结与隔离基建(写法照 test_394 / test_253 先例) ----------------
class _FakeDate(_dt.date):
    """冻结 upload_r2 的「今天」= 指定场景日(全部选非周日, 平日增量分支, 与实发时点一致)。"""

    _frozen = _dt.date(2026, 12, 17)

    @classmethod
    def today(cls):
        return cls._frozen


class _FakeDT:
    date = _FakeDate
    datetime = _dt.datetime
    timedelta = _dt.timedelta
    timezone = _dt.timezone


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("自测期禁止真实网络连接(零外发铁律)")

    for cls in (http.client.HTTPConnection, http.client.HTTPSConnection):
        monkeypatch.setattr(cls, "connect", _boom, raising=False)
    monkeypatch.delenv("R2_NOW_OVERRIDE", raising=False)   # 防外部泄漏进本文件用例


def _mk_notify_fake(monkeypatch):
    """打桩 notify: 只记录调用, 零真实外发; send 返回 email 成功(让 update_dedup 被调)。"""
    calls = []

    def _send(subject, body, from_prefix=None, ledger_key=None, **kw):
        calls.append({"subject": subject, "body": body, "ledger_key": ledger_key})
        return {"email": True}

    fake = types.ModuleType("notify")
    fake.check_dedup = lambda *a, **k: False
    fake.send = _send
    fake.update_dedup = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "notify", fake)
    return calls


def _mk_tree(tmp_path, monkeypatch, names_sizes):
    """构造 verify 临时树: static-site/data/ 下指定文件; 返回 (static, data_dir)。"""
    static = tmp_path / "static-site"
    d = static / "data"
    d.mkdir(parents=True, exist_ok=True)
    for name, size in names_sizes:
        (d / name).write_bytes(b'{"pad":"' + b"N" * max(0, size - 10) + b'"}')
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    monkeypatch.setattr(ur, "ROOT", tmp_path)   # 同 test_394: 钉死 ROOT 防回退主仓真实目录
    return static, d


def _run_verify(monkeypatch, capsys, ledger, *, freeze_date, now_override,
                pre_state=None, gate_stub=None):
    """跑 cmd_verify_r2(单 data/ 通道, 全部 key 404 = mismatch「R2 无此 key」形态)。

    ledger: dict{key: ts} 桩(经 _load_standalone_ledger 注入)。
    freeze_date: 场景日期(冻结周几, 须非周日)。
    now_override: 门控 _now() 冻结值(R2_NOW_OVERRIDE, ISO8601)。
    pre_state: 预置 .r2_standalone_stale_state.json(连续轮次场景); None=不写(冷启动)。
    gate_stub: 判别力负控用 —— 把门控整体 stub 掉(等价门控被删)。
    返回 (notify_calls, 补传文件名清单, stdout, stderr, stale_state_file_after)。
    """
    _FakeDate._frozen = freeze_date
    monkeypatch.setattr(ur, "datetime", _FakeDT)
    monkeypatch.setenv("R2_NOW_OVERRIDE", now_override)
    calls = _mk_notify_fake(monkeypatch)
    sent = []
    store = {}   # 空 store: 全部 key 404 → 全部 mismatch

    def _fake_head(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        entry = store.get(key)
        if entry is None:
            return (404, None, 0) if with_len else (404, None)
        return (200, f'"{__import__("hashlib").md5(entry).hexdigest()}"')

    def _fake_upload(local_dir, patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, gzip_compress=False):
        files = sorted(Path(f) for f in (only_files or []))
        # #462 修②: 补传桩同时写 store(模拟补传真实生效), 让补传后复验归零 —— 不模拟生效
        # 会触发新增的残留告警路径, 混淆本文件对 standalone 门控的既有断言口径。
        for f in files:
            store[f"{prefix}/{f.name}"] = f.read_bytes()
        sent.extend(f.name for f in files)
        return len(files), len(files), [], [f"{prefix}/{f.name}" for f in files]

    monkeypatch.setattr(ur, "s3_head", _fake_head)
    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    monkeypatch.setattr(ur, "_assert_no_double_upload", lambda d: True)
    monkeypatch.setattr(ur, "_load_standalone_ledger",
                        lambda warn=True: (dict(ledger), "ok", False))
    if gate_stub is not None:
        monkeypatch.setattr(ur, "_standalone_primary_uploaded_today", gate_stub)
    static = ur.STATIC_DIR
    if pre_state is not None:
        sp = static.parent / "data" / STALE_STATE_NAME
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(pre_state), encoding="utf-8")
    ur.cmd_verify_r2()
    captured = capsys.readouterr()
    sp = static.parent / "data" / STALE_STATE_NAME
    after = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else None
    return calls, sent, captured.out, captured.err, after


# ---------------- A: 门控状态机九态(直接调用, 注入 now, 不依赖 env) ----------------
def test_gate_state_machine():
    now = _dt.datetime(2026, 12, 19, 10, 0, 0)
    today = "2026-12-19 09:00:00"
    yesterday = "2026-12-18 09:00:00"
    h71 = (now - _dt.timedelta(hours=71)).strftime("%Y-%m-%d %H:%M:%S")
    h73 = (now - _dt.timedelta(hours=73)).strftime("%Y-%m-%d %H:%M:%S")
    future = "2026-12-20 09:00:00"
    key = "data/etf_national_team-1m.json"
    assert ur._standalone_primary_uploaded_today(key, {key: today}, now=now) is True, \
        "ts=今天 → True(正主当日已跑)"
    assert ur._standalone_primary_uploaded_today(key, {key: yesterday}, now=now) is False, \
        "ts=昨天(<72h) → False(时窗错位)"
    assert ur._standalone_primary_uploaded_today(key, {key: h71}, now=now) is False, \
        "ts=71h 前(<72h) → False(周末空窗 61h 内不升级)"
    assert ur._standalone_primary_uploaded_today(key, {key: h73}, now=now) is True, \
        "ts=73h 前(>72h) → True(升级判据, 链真死照报)"
    assert ur._standalone_primary_uploaded_today(key, {}, now=now) is True, \
        "key 不在台账 → True(fail-open)"
    assert ur._standalone_primary_uploaded_today(key, {key: None}, now=now) is True, \
        "ts=None → True(fail-open)"
    assert ur._standalone_primary_uploaded_today(key, {key: "not-a-ts"}, now=now) is True, \
        "ts 不可解析 → True(fail-open)"
    assert ur._standalone_primary_uploaded_today(key, {key: future}, now=now) is True, \
        "ts 在未来(时钟回拨) → True(fail-open, 不把回拨当未跑)"
    # per-key 隔离: A 今天传过不影响 B 的判定
    a, b = "data/a.json", "data/b.json"
    assert ur._standalone_primary_uploaded_today(a, {a: today, b: yesterday}, now=now) is True
    assert ur._standalone_primary_uploaded_today(b, {a: today, b: yesterday}, now=now) is False, \
        "per-key 隔离: B 仍按 B 自己的 ts 判定"


def test_gate_failopen_and_escalation_stderr(capsys):
    """fail-open 与 72h 升级分支必须留 stderr 一行可反查(不静默)。"""
    now = _dt.datetime(2026, 12, 19, 10, 0, 0)
    capsys.readouterr()
    assert ur._standalone_primary_uploaded_today("data/x.json", {}) is True
    assert "fail-open" in capsys.readouterr().err
    h73 = (now - _dt.timedelta(hours=73)).strftime("%Y-%m-%d %H:%M:%S")
    assert ur._standalone_primary_uploaded_today("data/x.json", {"data/x.json": h73}, now=now) is True
    err = capsys.readouterr().err
    assert "升级判据" in err and "72h" in err


# ---------------- A+: aware now 形态(返修 F1, reviewer FAIL 报告) ----------------
def test_gate_state_machine_aware_now():
    """#397 返修 F1: 生产 _now() 返回 Asia/Shanghai 的 aware datetime, 而台账 ts 经
    _parse_standalone_ts 恒 naive ⇒ 原实现 `when > now` / `now - when` 直接 TypeError,
    打瘫整轮 verify-r2(含自愈补传)。本用例直传 aware now 复刻生产形态, 断言归一后
    语义与 naive 形态(上两用例)逐条一致。"""
    from zoneinfo import ZoneInfo
    now = _dt.datetime(2026, 12, 19, 10, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    key = "data/etf_national_team-1m.json"
    assert ur._standalone_primary_uploaded_today(key, {key: "2026-12-19 09:00:00"}, now=now) is True, \
        "aware now + ts=今天 → True(语义同 naive 形态)"
    assert ur._standalone_primary_uploaded_today(key, {key: "2026-12-18 09:00:00"}, now=now) is False, \
        "aware now + ts=昨天(24h<72h) → False(不 TypeError)"
    assert ur._standalone_primary_uploaded_today(key, {key: "2026-12-16 13:00:00"}, now=now) is False, \
        "aware now + ts=69h 前 → False"
    assert ur._standalone_primary_uploaded_today(key, {key: "2026-12-16 11:00:00"}, now=now) is False, \
        "aware now + ts=71h 前 → False(<72h 周末空窗不升级)"
    assert ur._standalone_primary_uploaded_today(key, {key: "2026-12-16 09:00:00"}, now=now) is True, \
        "aware now + ts=73h 前 → True(升级判据)"
    # epoch 分支(fromtimestamp 产 naive 本地时区)同样被归一覆盖: 24h 前的 epoch 秒
    epoch = int(_dt.datetime(2026, 12, 18, 10, 0, 0,
                             tzinfo=_dt.timezone(_dt.timedelta(hours=8))).timestamp())
    assert ur._standalone_primary_uploaded_today(key, {key: str(epoch)}, now=now) is False, \
        "aware now + epoch 分支 ts(昨天) → False(不 TypeError)"
    # 整体 except→True 兜底(#394 同款 fail-open): 判定内部任何异常(如 ledger 非 dict)
    # 放行照报, 不崩不吞 —— 崩溃会打瘫整轮 verify-r2, 这是 F1 的第二道防线。
    assert ur._standalone_primary_uploaded_today(key, None, now=now) is True, \
        "ledger 非法对象 → 整体 except 兜底 True(不崩)"


# ---------------- B: cmd_verify_r2 集成 ----------------
def _std_files(n, size=200):
    return [(f"std_{i:02d}.json", size) for i in range(n)]


def test_b1_gated_not_counted_still_backfilled(tmp_path, monkeypatch, capsys):
    """时窗错位(ts=昨天): 55 个 standalone mismatch 计数归零(>50 不再 mass 告警),
    不记名(不告警), 但 55 个全部自动补传(自愈链不变), 透明日志含名单。"""
    names = _std_files(55)
    static, _d = _mk_tree(tmp_path, monkeypatch, names)
    yesterday = (_dt.datetime.now() - _dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    ledger = {f"data/{n}": yesterday for n, _ in names}
    calls, sent, out, err, _after = _run_verify(
        monkeypatch, capsys, ledger, freeze_date=_dt.date(2026, 12, 17),
        now_override=_dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    assert len(sent) == 55, f"时窗错位也必须全量补传, 实际 {len(sent)}"
    assert calls == [], f"时窗错位不得发任何告警, 实际发了: {calls}"
    assert "阈值 50" not in (out + err), "计数被吞掉 ⇒ 不得出现大量不一致告警打印"
    assert "独立链时窗错位" in out and "(#397)" in out, "透明日志必须出现"
    assert "55 个为独立链时窗错位" in out.replace("  ", " "), "透明日志须含被压数量"


def test_b2_primary_ran_today_still_alerts(tmp_path, monkeypatch, capsys):
    """真故障判别保留: 正主当日已跑(ts=今天)仍 mismatch ⇒ 5 个(≥3 阈值)照常 stale 告警。"""
    names = _std_files(5)
    _mk_tree(tmp_path, monkeypatch, names)
    today = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ledger = {f"data/{n}": today for n, _ in names}
    calls, sent, out, err, _after = _run_verify(
        monkeypatch, capsys, ledger, freeze_date=_dt.date(2026, 12, 17),
        now_override=_dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    assert len(sent) == 5, "已跑场景同样必须全量补传"
    assert len(calls) == 1, f"已跑仍脱节必须发 1 条 stale 告警, 实际 {len(calls)}"
    assert calls[0]["ledger_key"] == "verify_r2_standalone_stale"
    assert "独立链时窗错位" not in out, "已跑场景不出现时窗错位日志"


def test_b3_failopen_when_ts_broken(tmp_path, monkeypatch, capsys):
    """台账 ts 坏 ⇒ fail-open 照报(等价旧行为), 5 个照常告警。"""
    names = _std_files(5)
    _mk_tree(tmp_path, monkeypatch, names)
    ledger = {f"data/{n}": "garbage" for n, _ in names}
    calls, _sent, _out, err, _after = _run_verify(
        monkeypatch, capsys, ledger, freeze_date=_dt.date(2026, 12, 17),
        now_override=_dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"))
    assert len(calls) == 1, "ts 不可解析 fail-open ⇒ 告警必须照发"
    assert "fail-open" in err


def test_b4_per_key_isolation(tmp_path, monkeypatch, capsys):
    """per-key 隔离(集成): A ts=今天(照报记名)、B ts=昨天(压掉), 只压 B 不伤 A。"""
    _mk_tree(tmp_path, monkeypatch, [("a.json", 200), ("b.json", 200)])
    now = _dt.datetime.now()
    ledger = {"data/a.json": now.strftime("%Y-%m-%d %H:%M:%S"),
              "data/b.json": (now - _dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")}
    calls, sent, out, err, _after = _run_verify(
        monkeypatch, capsys, ledger, freeze_date=_dt.date(2026, 12, 17),
        now_override=now.strftime("%Y-%m-%dT%H:%M:%S"))
    assert sorted(sent) == ["a.json", "b.json"], "两个都补传"
    assert len(calls) == 0, "记名只剩 1 个(<3 阈值) ⇒ 不告警, 只留日志"
    assert "data/a.json" in err, "A 照记名(仅日志行含 A)"
    assert "data/b.json" in out, "B 出现在时窗错位透明日志"
    assert "其中 1 个为独立链时窗错位" in out


def test_b5_aware_override_no_typeerror(tmp_path, monkeypatch, capsys):
    """#397 返修 F1: reviewer 复现路径 —— R2_NOW_OVERRIDE 注**带 +08:00 的 ISO**(生产
    _now() 同为 aware)+ 台账 ts<今天 ⇒ 原实现 cmd_verify_r2 在对账后 TypeError 整轮崩
    (连自愈补传也停)。修复后须与 b1 同判: 55 个时窗错位全量补传 + 计数归零 + 零告警。"""
    names = _std_files(55)
    _mk_tree(tmp_path, monkeypatch, names)
    ledger = {f"data/{n}": "2026-12-16 01:00:00" for n, _ in names}   # 场景前一天(24h<72h)
    calls, sent, out, err, _after = _run_verify(
        monkeypatch, capsys, ledger, freeze_date=_dt.date(2026, 12, 17),
        now_override="2026-12-17T01:00:00+08:00")
    assert len(sent) == 55, f"aware 形态下时窗错位也必须全量补传(不崩), 实际 {len(sent)}"
    assert calls == [], f"aware 形态下同样不得发任何告警, 实际发了: {calls}"
    assert "独立链时窗错位" in out and "55 个为独立链时窗错位" in out.replace("  ", " ")
    assert "Traceback" not in err and "TypeError" not in err, "不得出现崩溃痕迹"


# ---------------- C: 12 月 4 条误报场景复算(§5.7 证据用例) ----------------
_ETF4 = [f"etf_national_team-{r}.json" for r in ("1m", "3m", "6m", "1y")]


def _replay_1205_1212(tmp_path, monkeypatch, capsys, day):
    """12-05 / 12-12 21:52 直发场景: 5 key(etf×4 ts=前一天 + schedule_stats ts=当天 08:00),
    合计 1.4MB(≥1MiB 规模判据); 旧实现 ⇒ 直发, 门控后 ⇒ 只剩 schedule_stats 1 个/39KB
    不达阈值 ⇒ 整条消失。"""
    files = [(n, 350 * 1024) for n in _ETF4] + [("schedule_stats.json", 39 * 1024)]
    _mk_tree(tmp_path, monkeypatch, files)
    verify_dt = _dt.datetime(2026, 12, day, 21, 52, 18)   # 21:52 实发时点(周六晚)
    prev_day = _dt.date(2026, 12, day) - _dt.timedelta(days=1)   # 周五(14:11 实发 ts)
    ledger = {**{f"data/{n}": f"{prev_day} 14:11:53" for n in _ETF4},
              "data/schedule_stats.json": _dt.datetime(2026, 12, day, 8, 0, 8).strftime("%Y-%m-%d %H:%M:%S")}
    calls, sent, out, err, _after = _run_verify(
        monkeypatch, capsys, ledger, freeze_date=_dt.date(day, 12, day),
        now_override=verify_dt.strftime("%Y-%m-%dT%H:%M:%S"))
    assert len(sent) == 5, "5 个全部补传(自愈不变)"
    assert calls == [], f"12-{day:02d} 直发误报必须归零, 实际发了: {calls}"
    assert "data/schedule_stats.json" in err, "schedule_stats(ts=今天)照记名(仅日志, 不达阈值)"


def test_c1_replay_1205_direct_alert_gone(tmp_path, monkeypatch, capsys):
    _replay_1205_1212(tmp_path, monkeypatch, capsys, 5)


def test_c2_replay_1212_direct_alert_gone(tmp_path, monkeypatch, capsys):
    _replay_1205_1212(tmp_path, monkeypatch, capsys, 12)


def test_c3_replay_1217_0058_digest_gone(tmp_path, monkeypatch, capsys):
    """12-17 00:58 摘要: 2 个小文件/89KB, 00:47 时当日各链均未跑(ts=昨天)
    ⇒ 双双压掉; 预置连续第 8 轮(旧实现靠轮次判据入摘要), 门控后记名空 ⇒ 计数清零不发。

    注(2026-12-24 P0-5c F2): 原样本里的 simtrade.json 已从 all-data 永久排除(单一 owner =
    data-files 导出链, 防 14 天 TTL 后 all-data 接管覆盖被可行性闸门挡下的发布), 本回放改用
    同为共享小文件的 signal_stats.json 保持场景语义(窗口错位未升级 ⇒ 记名空)。
    """
    files = [("schedule_stats.json", 45 * 1024), ("signal_stats.json", 44 * 1024)]
    _mk_tree(tmp_path, monkeypatch, files)
    prev = (_dt.datetime.now() - _dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    # ts 必须与冻结场景时刻(now=12-17 00:58)同一时间基: 正主昨天(12-16 盘后)跑过。
    # 若误用真实时钟「昨天」(12-18)会变成「ts 在未来」⇒ fail-open 误开门, 用例失真。
    ledger = {f"data/{n}": "2026-12-16 22:55:00" for n, _ in files}
    calls, sent, out, err, after = _run_verify(
        monkeypatch, capsys, ledger, freeze_date=_dt.date(2026, 12, 17),
        now_override=_dt.datetime(2026, 12, 17, 0, 58, 10).strftime("%Y-%m-%dT%H:%M:%S"),
        pre_state={"last_round_ts": prev, "consecutive_rounds": 7,
                   "last_count": 2, "last_bytes": 89000})
    assert sorted(sent) == ["schedule_stats.json", "signal_stats.json"]
    assert calls == [], f"12-17 摘要误报必须归零, 实际发了: {calls}"
    assert after is not None and after.get("consecutive_rounds") == 0, \
        "记名空 ⇒ 连续轮次清零(时窗错位不攒轮次)"


def test_c4_replay_1218_0243_digest_gone_and_72h_escalates(tmp_path, monkeypatch, capsys):
    """12-18 02:43 摘要: etf×4 ts=12-17 14:11(12.5h 前, intraday 僵死)⇒ 压掉(72h 未到,
    诚实标注=本方案代价窗口), 预置连续第 17 轮 + 1.37MB 也不发; 判别力正控: 同名单
    ts 挪到 >72h ⇒ 升级判据照报(链真死第 3 天必被抓到)。"""
    files = [(n, 350 * 1024) for n in _ETF4]   # 4×350KB ≈ 1.37MB(实发规模)
    _mk_tree(tmp_path, monkeypatch, files)
    prev = (_dt.datetime.now() - _dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    now = _dt.datetime(2026, 12, 18, 2, 43, 10)
    ledger_recent = {"data/" + n: "2026-12-17 14:11:53" for n in _ETF4}
    calls, sent, _out, _err, _after = _run_verify(
        monkeypatch, capsys, ledger_recent, freeze_date=_dt.date(2026, 12, 18),
        now_override=now.strftime("%Y-%m-%dT%H:%M:%S"),
        pre_state={"last_round_ts": prev, "consecutive_rounds": 17,
                   "last_count": 4, "last_bytes": 1433600})
    assert len(sent) == 4
    assert calls == [], f"12-18 摘要误报必须归零(72h 升级未到), 实际发了: {calls}"
    # 判别力正控: 同名单 ts>72h ⇒ 升级照报(真故障判别保留)
    ledger_dead = {"data/" + n: "2026-12-15 02:00:00" for n in _ETF4}
    _mk_tree(tmp_path, monkeypatch, files)   # 重建树(上一轮已补传改写 store 桩无状态, 但保持隔离干净)
    calls2, _s2, _o2, err2, _a2 = _run_verify(
        monkeypatch, capsys, ledger_dead, freeze_date=_dt.date(2026, 12, 18),
        now_override=now.strftime("%Y-%m-%dT%H:%M:%S"))
    assert len(calls2) == 1, "ts>72h 仍 mismatch ⇒ 升级判据必须照报"
    assert "升级判据" in err2


def test_c5_discriminating_power_gate_removed(tmp_path, monkeypatch, capsys):
    """判别力负控(门控被删 ⇒ 静默用例必红): 把门控 stub 成恒已跑, B1 的 55 个时窗错位
    场景必须重新触发 mass_mismatch 告警 —— 证明 B1/C 用例真在测门控, 非空断言假绿。"""
    names = _std_files(55)
    _mk_tree(tmp_path, monkeypatch, names)
    yesterday = (_dt.datetime.now() - _dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    ledger = {f"data/{n}": yesterday for n, _ in names}
    calls, sent, _out, _err, _after = _run_verify(
        monkeypatch, capsys, ledger, freeze_date=_dt.date(2026, 12, 17),
        now_override=_dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        gate_stub=lambda key, ledger, now=None: True)
    assert len(sent) == 55
    keys = [c["ledger_key"] for c in calls]
    assert "verify_r2_mass_mismatch" in keys and "verify_r2_standalone_stale" in keys, \
        f"门控失效 ⇒ 55 计数 + 55 记名两条告警都应触发, 实际 {keys}"


# ---------------- D: 台账消费闭环补口(all-data / data-large 收尾登记) ----------------
def test_d1_closure_keys_constant_shape():
    """闭环 key 集形状守卫: 只收 signal_stats/signal_freq, 不扩面(不加需求外改动)。"""
    assert ur._STANDALONE_GATE_CLOSURE_KEYS == frozenset(
        {"data/signal_stats.json", "data/signal_freq.json"})


def test_d2_all_data_registers_uploaded_closure_keys(tmp_path, monkeypatch):
    """all-data 实际上传 signal_stats/signal_freq ⇒ 补登记台账; 非闭环 key 不登记。"""
    static, _d = _mk_tree(tmp_path, monkeypatch, [("signal_stats.json", 100),
                                                   ("signal_freq.json", 100),
                                                   ("overview.json", 100)])
    recorded = []
    monkeypatch.setattr(ur, "_incremental_upload",
                        lambda *a, **k: (3, 3, [], ["data/signal_stats.json",
                                                    "data/signal_freq.json",
                                                    "data/overview.json"]))
    monkeypatch.setattr(ur, "_record_standalone_keys", lambda keys: recorded.extend(keys))
    monkeypatch.setattr(ur, "purge_cache", lambda *a, **k: True)
    ur.cmd_upload_all_data()
    assert sorted(recorded) == ["data/signal_freq.json", "data/signal_stats.json"], \
        f"只登记两个闭环 key, 实际 {recorded}"


def test_d3_all_data_no_registration_when_not_uploaded(tmp_path, monkeypatch):
    """本轮未实际上传闭环 key(内容未变/未生成) ⇒ 不登记(ts 不被无谓刷新)。"""
    _mk_tree(tmp_path, monkeypatch, [("overview.json", 100)])
    recorded = []
    monkeypatch.setattr(ur, "_incremental_upload",
                        lambda *a, **k: (1, 1, [], ["data/overview.json"]))
    monkeypatch.setattr(ur, "_record_standalone_keys", lambda keys: recorded.extend(keys))
    monkeypatch.setattr(ur, "purge_cache", lambda *a, **k: True)
    ur.cmd_upload_all_data()
    assert recorded == [], f"未上传闭环 key 不得登记, 实际 {recorded}"


def test_d4_data_large_registers_uploaded_closure_keys(tmp_path, monkeypatch):
    """data-large 段同理: 实际上传闭环 key ⇒ 补登记(signal_stats 未来超 1MB 移交本通道时
    登记点已在位, 调研报告 §五.风险2 的两处补口齐)。"""
    _mk_tree(tmp_path, monkeypatch, [("signal_freq.json", 100)])
    recorded = []
    monkeypatch.setattr(ur, "_incremental_upload",
                        lambda *a, **k: (1, 1, [], ["data/signal_freq.json"]))
    monkeypatch.setattr(ur, "_record_standalone_keys", lambda keys: recorded.extend(keys))
    monkeypatch.setattr(ur, "purge_cache", lambda *a, **k: True)
    ur.cmd_upload_data_large()
    assert recorded == ["data/signal_freq.json"]


# ---------------- E: 周末空窗不升级(72h 阈值依据的直接锚点用例) ----------------
def test_e1_weekend_gap_not_escalated(tmp_path, monkeypatch, capsys):
    """周末最长正常空窗(周五 20:35 → 周一 09:25 ≈ 61h)不升级: ts=周五 20:35, verify=
    周六 21:52 / 周日 16:32 / 周一 08:00(均 <72h)⇒ 压掉不告警; 这正是 72h 而非 48h 的依据。"""
    files = [(n, 200) for n in _ETF4]
    _mk_tree(tmp_path, monkeypatch, files)
    ledger = {"data/" + n: "2026-12-18 20:35:00" for n in _ETF4}   # 周五盘后轮
    for now_dt, day in ((_dt.datetime(2026, 12, 19, 21, 52), _dt.date(2026, 12, 19)),
                        (_dt.datetime(2026, 12, 20, 16, 32), _dt.date(2026, 12, 20)),
                        (_dt.datetime(2026, 12, 21, 8, 0), _dt.date(2026, 12, 21))):
        calls, _sent, _out, _err, _after = _run_verify(
            monkeypatch, capsys, ledger, freeze_date=day,
            now_override=now_dt.strftime("%Y-%m-%dT%H:%M:%S"))
        assert calls == [], f"{now_dt} 周末空窗({(now_dt - _dt.datetime(2026, 12, 18, 20, 35)).total_seconds() / 3600:.1f}h <72h)不得告警"
