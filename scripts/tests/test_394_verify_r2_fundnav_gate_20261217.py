# -*- coding: utf-8 -*-
"""#394 P2(2026-12-17): verify-r2 fund-nav 通道「正主上传链当日已跑」时窗错位门控。

背景(12-15 诊断报告 P2): verify-r2 排在正主上传链(18:00/21:39)之前跑时, nav_bucket
本地已被公募日更重写而 R2 仍是前夜版 —— 时窗错位的结构性滞后被算成 mismatch,
每周贡献 2~3 条 verify_r2_mass_mismatch 噪声告警。门控只消灭该时窗噪声:
  · 正主未跑(状态 updated_at 非今日) ⇒ fund-nav mismatch 仅补传不计数(自动补传
    /漂移防护机制不变), mass_mismatch 告警不触发;
  · 正主已跑(updated_at=今日) ⇒ 照常计数, >50 告警照发 = 真故障判别维度保留(subject 现为
    「疑似上传未生效」中性标题, #462 修④)
    (memory: alert-denoise-keep-fault-discriminator);
  · 状态缺失/格式异常 ⇒ fail-open(True) = 按已跑处理, 告警照发, 不弄瞎告警。

被测面(上传侧 scripts/upload_r2.py):
  1. `_fund_nav_primary_ran_today()`: 四态 —— updated_at=今日→True / 昨日→False /
     文件缺失→True / 无字段或坏 JSON→True(均 fail-open, stderr 打判定失败行)。
  2. `cmd_verify_r2` mismatches 门控: 51 个 nav_bucket 文件全 mismatch(404 形态):
     未跑 ⇒ 0 条 mass_mismatch 告警 + 门控结构化日志 + 51 个全部补传;
     已跑 ⇒ mass_mismatch 告警发出(subject 含「R2 可能被异源覆盖」)。
     判别力: 门控被删 ⇒ 未跑用例也告警(红); 门控把已跑也吞掉 ⇒ 已跑用例无告警(红)。

时敏处理(§18 L51 / memory tests-freeze-today-must-inject):
  · cmd_verify_r2 取 date.today() 判周日全量 ⇒ 冻结 2026-12-17 周四(平日增量分支);
  · 门控取 time.strftime("%Y-%m-%d") 真实时钟 ⇒ 测试不写死日期字面量,
    今日/昨日动态生成(今天+明天平移一天跑仍绿)。

零网络/零 R2 写/零真实通知: s3_head/_upload_glob/_assert_no_double_upload/
_load_standalone_keys 全 monkeypatch; notify 以 fake 模块注入 sys.modules(打桩铁律
memory: notify-script-selftest-must-stub); http.client.connect 阻断兜底。
跑法: .venv/bin/python -m pytest -q scripts/tests/test_394_verify_r2_fundnav_gate_20261217.py
"""
import datetime as _dt
import http.client
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

import upload_r2 as ur  # noqa: E402

N_FILES = 51          # > 阈值 50: 计数被门控吞掉时告警必不触发; 计数保留时告警必触发
STATE_NAME = ".r2_fund_nav_state.json"   # 生产状态文件名(门控与平日增量同读一份, 不另造)


# ---------------- 冻结与隔离基建(写法照抄 test_188 / test_253 先例) ----------------
class _FakeDate(_dt.date):
    """冻结 upload_r2 的「今天」= 2026-12-17 周四(平日增量分支, 不依赖真实星期)。"""

    @classmethod
    def today(cls):
        return cls(2026, 12, 17)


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


def _mk_fundnav_tree(tmp_path, monkeypatch, updated_at=None, state_raw=None):
    """构造 verify 临时树: 51 个 nav_bucket 文件 + (可选)fund-nav 状态文件。

    updated_at: 写入状态文件的值(None=不写状态文件=触发 fail-open 分支)。
    state_raw:  直接写坏 JSON(None=写合法状态)。
    """
    static = tmp_path / "static-site"
    nav = static / "data/nav_bucket"
    nav.mkdir(parents=True)
    for i in range(N_FILES):
        (nav / f"nav_{i:03d}.json").write_bytes(
            b'{"bucket":' + str(i).encode() + b',"pad":"' + b"N" * 500 + b'"}')
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    monkeypatch.setattr(ur, "ROOT", tmp_path)  # 同 test_253: 钉死 ROOT 防回退主仓真实目录
    # 通道护栏(同 test_188): 任何存在的通道目录必须落在临时树内
    real_root = os.path.realpath(str(tmp_path))
    for ch in ur._R2_CHANNELS:
        d = ch["local_dir"]()
        if not d.exists():
            continue
        rp = os.path.realpath(str(d))
        assert os.path.commonpath([real_root, rp]) == real_root, \
            f"通道 {ch['label']} 解析到临时树之外: {d}"
    sd = tmp_path / "data"
    sd.mkdir(parents=True, exist_ok=True)
    if state_raw is not None:
        (sd / STATE_NAME).write_text(state_raw, encoding="utf-8")
    elif updated_at is not None:
        (sd / STATE_NAME).write_text(json.dumps(
            {"version": 1, "updated_at": updated_at, "mode": "增量",
             "count": N_FILES, "changed": []}), encoding="utf-8")
    return static, nav


def _run_verify(monkeypatch, capsys):
    """跑 cmd_verify_r2(已冻结周四/已打桩引擎/已打桩 notify), 返回 (告警调用, 补传清单)。"""
    import r2_safe_write

    monkeypatch.setattr(ur, "datetime", _FakeDT)
    sent = []
    calls = _mk_notify_fake(monkeypatch)
    # nav_bucket 走受保护键成对写(R2 backup_catchup protected-versions 同族):
    # _check 对 protected key 走 SafeWriter.get 真实旧读(old_read GET), 必须打桩
    # (照 test_253 E 段先例); get 返回 None ⇒ 判不一致(=「R2 旧版已不可读」形态)。
    # #462 修②: 补传后复验会再走一轮 _check —— 补传桩把内容写进 repaired(受保护键旧读
    # 可见), 模拟「补传真实生效」, 使复验归零(不模拟生效会触发新增残留告警, 混淆本文件
    # 对门控的既有断言口径)。
    repaired = {}

    class _FakeSafe:
        def __init__(self, *_a, **_k):
            pass

        def get(self, key):
            _b = repaired.get(key)
            return (_b,) if _b is not None else None

    monkeypatch.setattr(r2_safe_write, "SafeWriter", _FakeSafe)
    store = {}   # 空 store: 全部 key 404 → 51 个 mismatch(「R2 无此 key」形态)

    def _fake_head(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        entry = store.get(key)
        if entry is None:
            return (404, None, 0) if with_len else (404, None)
        return (200, f'"{__import__("hashlib").md5(entry).hexdigest()}"')

    def _fake_upload(local_dir, patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, gzip_compress=False):
        files = sorted(Path(f) for f in (only_files or []))
        for f in files:
            repaired[f"{prefix}/{f.name}"] = f.read_bytes()   # 补传生效(#462 修② 复验归零)
        sent.extend(f.name for f in files)
        return len(files), len(files), [], [f"{prefix}/{f.name}" for f in files]

    monkeypatch.setattr(ur, "s3_head", _fake_head)
    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    monkeypatch.setattr(ur, "_assert_no_double_upload", lambda d: True)
    # #397(2026-12-19): verify-r2 改调 _load_standalone_ledger(拿 per-key ts 做时窗门控),
    # 桩同步换目标+返回 dict 形态(空台账 = 门控 fail-open 照报, 与本文件旧桩语义一致)。
    monkeypatch.setattr(ur, "_load_standalone_ledger", lambda warn=True: ({}, "ok", False))
    ur.cmd_verify_r2()
    captured = capsys.readouterr()
    return calls, sent, captured.out, captured.err


# ---------------- A: 判定函数四态 ----------------
def test_primary_ran_today_states(tmp_path, monkeypatch):
    static, _nav = _mk_fundnav_tree(tmp_path, monkeypatch, updated_at="never-written")
    sd = tmp_path / "data"
    today = time.strftime("%Y-%m-%d")
    yesterday = (_dt.datetime.now() - _dt.timedelta(days=1)).strftime("%Y-%m-%d")

    def _write(updated_at=None, raw=None):
        if raw is not None:
            (sd / STATE_NAME).write_text(raw, encoding="utf-8")
        elif updated_at is None:
            (sd / STATE_NAME).unlink(missing_ok=True)
        else:
            (sd / STATE_NAME).write_text(json.dumps(
                {"version": 1, "updated_at": updated_at, "changed": []}), encoding="utf-8")

    _write(updated_at=today)
    assert ur._fund_nav_primary_ran_today() is True, "今日已跑 → True"
    _write(updated_at=yesterday)
    assert ur._fund_nav_primary_ran_today() is False, "昨日(当日未跑) → False"
    _write(updated_at=None)
    assert ur._fund_nav_primary_ran_today() is True, "状态文件缺失 → fail-open True"
    _write(raw=json.dumps({"version": 1, "changed": []}))
    assert ur._fund_nav_primary_ran_today() is True, "无 updated_at 字段 → fail-open True"
    _write(raw="{not-json")
    assert ur._fund_nav_primary_ran_today() is True, "坏 JSON → fail-open True"


# ---------------- B: 门控主行为(未跑 = 静默补传不告警) ----------------
def test_gate_silent_when_primary_not_run(tmp_path, monkeypatch, capsys):
    yesterday = (_dt.datetime.now() - _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    _mk_fundnav_tree(tmp_path, monkeypatch, updated_at=yesterday)
    calls, sent, out, err = _run_verify(monkeypatch, capsys)
    # ① 51 个 mismatch 全部自动补传(漂移防护/自愈机制不变)
    assert len(sent) == N_FILES, f"时窗错位也必须全量补传, 实际 {len(sent)}"
    # ② mass_mismatch 告警零触发(51 被门控从计数中吞掉, ≤50 不告警)
    assert calls == [], f"正主未跑时不得发 mass_mismatch 告警, 实际发了: {calls}"
    assert "阈值 50" not in (out + err), "正主未跑时不得出现大量不一致告警打印"
    # ③ 门控结构化日志可反查(含 #394 标记与原因)
    assert "[verify-r2] fund-nav: 正主上传链当日未跑" in out
    assert "(#394 P2)" in out


# ---------------- C: 真故障判别维度保留(已跑仍脱节 = 照报) ----------------
def test_gate_alerts_when_primary_ran(tmp_path, monkeypatch, capsys):
    today = time.strftime("%Y-%m-%d")
    _mk_fundnav_tree(tmp_path, monkeypatch, updated_at=today)
    calls, sent, out, err = _run_verify(monkeypatch, capsys)
    # 正主已跑 + 51 个 mismatch = 真故障候选 → mass_mismatch 告警必须发出
    assert len(sent) == N_FILES, "已跑场景同样必须全量补传"
    assert len(calls) == 1, f"已跑仍脱节必须发 1 条告警, 实际 {len(calls)}"
    assert "疑似上传未生效" in calls[0]["subject"]   # #462 修④: 标题已换中性描述
    assert calls[0]["ledger_key"] == "verify_r2_mass_mismatch"
    # 门控静默行不得出现
    assert "正主上传链当日未跑" not in out


# ---------------- D: fail-open(状态坏 = 按已跑处理, 告警照发) ----------------
def test_gate_failopen_alerts_when_state_broken(tmp_path, monkeypatch, capsys):
    _mk_fundnav_tree(tmp_path, monkeypatch, state_raw="{not-json")
    calls, _sent, out, err = _run_verify(monkeypatch, capsys)
    assert len(calls) == 1, "状态解析失败 fail-open ⇒ 按已跑处理, 告警必须照发"
    assert "fail-open" in err, "判定失败必须留 stderr 一行可反查"


# ---------------- E: 判别力负控(门控被删 ⇒ 未跑用例必红) ----------------
def test_discriminating_power_gate_removed(tmp_path, monkeypatch, capsys):
    """把门控函数整体 stub 成「恒已跑」(等价于门控被删) ⇒ 未跑场景必须出现告警。

    这保证本文件 B 用例真的在测门控, 而不是靠「告警链本来就不发」的空断言假绿。
    """
    monkeypatch.setattr(ur, "_fund_nav_primary_ran_today", lambda: True)
    yesterday = (_dt.datetime.now() - _dt.timedelta(days=1)).strftime("%Y-%m-%d")
    _mk_fundnav_tree(tmp_path, monkeypatch, updated_at=yesterday)
    calls, _sent, _out, _err = _run_verify(monkeypatch, capsys)
    assert len(calls) == 1, "门控失效时未跑场景也告警 ⇒ B 用例判别力成立"
