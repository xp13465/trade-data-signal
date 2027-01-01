# -*- coding: utf-8 -*-
"""#462(2026-12-29): R2 上传通道修复自测(PUT 假成功闭环 / 补传后复验 / retry 轮级汇总)。

依据 docs/ops/r2-channel-rca-20261229.md(12-28 事故: 158078 PUT 假成功固化链
+ verify-r2 补传对 158078 未生效 + 58 条 readback_empty/27 次 connection 全静默)
与 docs/ops/r2-channel-fix-impl-20261229.md(方案三件套)。

被测面(全部零网络/零 R2 写/零真实通知, L48):
  A. `_upload_glob` unverified 标志: PUT 200+HEAD None → unverified_out 记名 +
     **跳过 on_success**(不误报: 当轮仍 ok)。
  B. 引擎两轮: 轮 1 HEAD None → state 保留旧指纹 + unverified_rounds=1 + 零告警;
     轮 2 HEAD OK → 重传 + state 前推 + rounds 清空(不假成功)。
  C. 连续两轮 HEAD None → rounds=2 → 恰 1 条告警(ledger_key 断言)。
  D. 正常路径: state 无 unverified_rounds 字段 + 零告警(行为面零变化)。
  E. verify-r2 补传后复验: 补传不生效(桩不写 store)→ 残留告警(修② 正向)。
  F. 补传生效(桩写 store)→ 零残留告警; 平日 unverified 名单无条件并入对账(修①)。
  G. retry 轮级汇总: 计数器递增 + atexit handler 发 1 条 notice + DISABLE 开关。
  H. domain_of 对新标题仍归 r2_deploy 域(修④ 登记点)。
  I. r2_upload_async.sh 补传明细镜像结构静态断言(修⑤)。

打桩铁律(memory: notify-script-selftest-must-stub / §18 L48): notify 以 fake
模块注入 sys.modules 并断言其被调用(证明桩生效); http.client.connect 阻断兜底。
时敏(§18 L51): R2_NOW_OVERRIDE 冻结周四 2026-12-24, 不依赖真实星期。
跑法: .venv/bin/python -m pytest -q scripts/tests/test_462_r2_channel_fix_20261229.py
"""
import datetime as _dt
import hashlib
import http.client
import json
import os
import sys
import types
from pathlib import Path

import pytest

import upload_r2 as ur  # noqa: E402
import r2_safe_write  # noqa: E402

PREFIX = "test462"                      # 非 data/ 前缀: 不触发 shared_key/protected 路径
STATE_NAME = ".r2_test462_state.json"   # 测试私有状态名
FROZEN_NOW = "2026-12-24T21:00:00"      # 周四(避开周日强制全量)


class _FakeDate(_dt.date):
    """冻结 verify-r2 的「今天」= 2026-12-24 周四(平日增量分支)。"""

    @classmethod
    def today(cls):
        return cls(2026, 12, 24)


class _FakeDT:
    date = _FakeDate
    datetime = _dt.datetime
    timedelta = _dt.timedelta
    timezone = _dt.timezone


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("自测期禁止真实网络连接(零外发铁律, L48)")

    for cls in (http.client.HTTPConnection, http.client.HTTPSConnection):
        monkeypatch.setattr(cls, "connect", _boom, raising=False)


@pytest.fixture(autouse=True)
def _clean_retry_counts():
    r2_safe_write.reset_retry_event_counts()
    yield
    r2_safe_write.reset_retry_event_counts()


def _mk_notify_fake(monkeypatch):
    """打桩 notify(只记录零外发; send 返回 email 成功让 update_dedup 被调)。"""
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


def _mk_tree(tmp_path, monkeypatch, n=2):
    """构造 n 个 json 的临时树 + 引擎/直传通用桩位; 返回 (static, local, data_dir)。"""
    static = tmp_path / "static-site"
    local = static / "uv"
    local.mkdir(parents=True)
    for i in range(n):
        (local / f"uv_{i}.json").write_bytes(
            b'{"i":' + str(i).encode() + b',"pad":"' + b"U" * 300 + b'"}')
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    monkeypatch.setattr(ur, "ROOT", tmp_path)   # 钉死 ROOT 防回退主仓真实目录
    return static, local, tmp_path / "data"


def _mk_s3(monkeypatch, fail_heads):
    """PUT 写 store、HEAD 按 fail_heads 判定(None=取不到 ETag)。
    返回 (store, put_keys) —— PUT 记录全部被 PUT 的 key(重传判据)。"""
    store = {}
    put_keys = []

    def _req(method, key, payload=b"", **kw):
        if method == "PUT":
            store[key] = bytes(payload)
            put_keys.append(key)
            return 200, b""
        raise AssertionError(f"自测期只允许 PUT, 收到 {method} {key}")

    def _head(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        if key in fail_heads:
            return (None, None, 0) if with_len else (None, None)   # HEAD 失败(ETag 取不到)
        entry = store.get(key)
        if entry is None:
            return (404, None, 0) if with_len else (404, None)
        return (200, f'"{hashlib.md5(entry).hexdigest()}"')

    monkeypatch.setattr(ur, "s3_request", _req)
    monkeypatch.setattr(ur, "s3_head", _head)
    return store, put_keys


def _seed_state(data_dir, local, *, stale_idx=0):
    """预置状态: uv_<stale_idx> 记旧指纹(下轮必重传), 其余记当前指纹。"""
    files = {}
    for p in sorted(local.glob("*.json")):
        files[p.name] = {"size": p.stat().st_size,
                        "md5": "0" * 32 if p.name == f"uv_{stale_idx}.json"
                        else hashlib.md5(p.read_bytes()).hexdigest()}
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / STATE_NAME).write_text(json.dumps(
        {"version": 1, "updated_at": "x", "mode": "增量", "count": len(files),
         "files": files, "changed": []}), encoding="utf-8")


def _run_engine(local, monkeypatch):
    """按引擎口径跑一轮(真实 _upload_glob + 桩 s3), 冻结周四。"""
    monkeypatch.setattr(ur, "_backup_overwritten_keys",
                        lambda keys, label, **kw: (0, 0, 0, []))
    monkeypatch.setenv("R2_NOW_OVERRIDE", FROZEN_NOW)
    return ur._incremental_upload(local, ["*.json"], PREFIX, STATE_NAME, label="uvtest")


# ---------------- A: _upload_glob unverified 标志 ----------------
def test_a_upload_glob_unverified_flag(tmp_path, monkeypatch, capsys):
    static, local, _dd = _mk_tree(tmp_path, monkeypatch, n=2)
    _mk_s3(monkeypatch, fail_heads={f"{PREFIX}/uv_1.json"})
    unv = set()
    ok_success = []

    def _on_success(f, rel):
        ok_success.append(str(rel))

    ok, total, failed, keys = ur._upload_glob(
        local, ["*.json"], PREFIX, verify_etag=True, unverified_out=unv,
        on_success=_on_success)
    # 不误报: 当轮仍全成功
    assert (ok, total, failed) == (2, 2, [])
    # 不假成功: uv_1 记入 unverified 名单, on_success 只回调了正常键
    assert set(unv) == {"uv_1.json"}, f"unverified 名单: {unv}"
    assert ok_success == ["uv_0.json"], f"on_success 必须跳过未确认键: {ok_success}"
    out = capsys.readouterr().out
    assert "uv_1.json PUT 后 HEAD 未取得 ETag, 记 unverified(下轮优先对账)" in out
    # 正常键照常打 ✓ 行
    assert "✓ uv_0.json" in out


def test_a_discriminating_power_normal_head(tmp_path, monkeypatch, capsys):
    """判别力关: HEAD 全部正常 ⇒ unverified 名单空、on_success 两个全回。"""
    static, local, _dd = _mk_tree(tmp_path, monkeypatch, n=2)
    _mk_s3(monkeypatch, fail_heads=set())
    unv = []
    ok_success = []
    ok, total, failed, _keys = ur._upload_glob(
        local, ["*.json"], PREFIX, verify_etag=True,
        unverified_out=unv, on_success=lambda f, rel: ok_success.append(str(rel)))
    assert (ok, total, failed) == (2, 2, [])
    # flaky 根治(2027-01-01 #462 跟进): _upload_glob 是 8 线程池 + as_completed,
    # on_success 在主线程按**完成顺序**回调(提交序不保证); 生产侧唯一消费方
    # _incremental_upload._on_success(upload_r2.py:3329)按 done_map[rel] 键记账 +
    # 计数触发 checkpoint, 零顺序依赖 ⇒ 顺序非契约, 测试排序后比较, 禁有序断言。
    assert unv == [] and sorted(ok_success) == ["uv_0.json", "uv_1.json"]
    assert "记 unverified" not in capsys.readouterr().out


# ---------------- B: 引擎两轮(轮1 HEAD 失败 → 轮2 恢复) ----------------
def test_b_two_rounds_round1_keeps_old_fingerprint(tmp_path, monkeypatch, capsys):
    static, local, dd = _mk_tree(tmp_path, monkeypatch, n=2)
    _seed_state(dd, local, stale_idx=1)
    _mk_notify_fake(monkeypatch)
    _mk_s3(monkeypatch, fail_heads={f"{PREFIX}/uv_1.json"})
    ok, total, failed, _keys = _run_engine(local, monkeypatch)
    captured = capsys.readouterr()
    assert (ok, total, failed) == (1, 1, []), "只有旧指纹的 uv_1 进待传(uv_0 指纹一致)"
    st = json.loads((dd / STATE_NAME).read_text(encoding="utf-8"))
    # state 对 uv_1 保留**旧指纹**(不前推) ⇒ 下轮必重传
    assert st["files"]["uv_1.json"]["md5"] == "0" * 32
    assert st["files"]["uv_0.json"]["md5"] == hashlib.md5(
        (local / "uv_0.json").read_bytes()).hexdigest()
    # rounds=1, 单轮零告警(不误报)
    assert st["unverified_rounds"] == {"uv_1.json": 1}
    assert "state 保留旧指纹" in captured.err
    assert "uv_1.json PUT 后 HEAD 未取得 ETag, 记 unverified" in captured.out


def test_b_two_rounds_round2_recovers(tmp_path, monkeypatch, capsys):
    static, local, dd = _mk_tree(tmp_path, monkeypatch, n=2)
    _seed_state(dd, local, stale_idx=1)
    calls = _mk_notify_fake(monkeypatch)
    # 轮 1: uv_1 HEAD 取不到 → unverified + state 旧指纹
    store, put_keys = _mk_s3(monkeypatch, fail_heads={f"{PREFIX}/uv_1.json"})
    _run_engine(local, monkeypatch)
    capsys.readouterr()
    put_keys.clear()
    # 轮 2: HEAD 恢复(空 fail_heads) → uv_1 必重传 + state 前推 + rounds 清空
    _mk_s3(monkeypatch, fail_heads=set())
    ok, total, failed, _keys = _run_engine(local, monkeypatch)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (1, 1, []), "轮 2 只应重传 unverified 的那 1 个"
    assert "uv_1.json" in out and "uv_0.json" not in out
    st = json.loads((dd / STATE_NAME).read_text(encoding="utf-8"))
    assert st["files"]["uv_1.json"]["md5"] == hashlib.md5(
        (local / "uv_1.json").read_bytes()).hexdigest(), "state 必须前推到当前指纹"
    assert "unverified_rounds" not in st, "确认后 rounds 必须清空(不写该字段)"
    assert calls == [], "两轮恢复场景零告警"


# ---------------- C: 连续两轮 HEAD 失败 → 恰 1 条告警 ----------------
def test_c_two_consecutive_rounds_alert_once(tmp_path, monkeypatch, capsys):
    static, local, dd = _mk_tree(tmp_path, monkeypatch, n=2)
    _seed_state(dd, local, stale_idx=1)
    calls = _mk_notify_fake(monkeypatch)
    _mk_s3(monkeypatch, fail_heads={f"{PREFIX}/uv_1.json"})
    _run_engine(local, monkeypatch)
    capsys.readouterr()
    assert calls == [], "轮 1 不许告警(单轮 HEAD 抖动不误报)"
    _mk_s3(monkeypatch, fail_heads={f"{PREFIX}/uv_1.json"})
    _run_engine(local, monkeypatch)
    captured = capsys.readouterr()
    assert len(calls) == 1, f"连续两轮必须恰发 1 条告警, 实际 {len(calls)}"
    assert "连续两轮 HEAD 未确认" in calls[0]["subject"]
    assert calls[0]["ledger_key"] == "r2_unverified_persist_uvtest"
    assert "uv_1.json(2轮)" in calls[0]["body"]
    assert "unverified 连续≥2轮未确认" in captured.err
    st = json.loads((dd / STATE_NAME).read_text(encoding="utf-8"))
    assert st["unverified_rounds"] == {"uv_1.json": 2}


# ---------------- D: 正常路径零行为变化 ----------------
def test_d_normal_path_state_has_no_unverified_field(tmp_path, monkeypatch, capsys):
    static, local, dd = _mk_tree(tmp_path, monkeypatch, n=2)
    _seed_state(dd, local, stale_idx=1)   # 有 1 个待传(正常 HEAD)
    calls = _mk_notify_fake(monkeypatch)
    _mk_s3(monkeypatch, fail_heads=set())
    ok, total, failed, _keys = _run_engine(local, monkeypatch)
    captured = capsys.readouterr()
    assert (ok, total, failed) == (1, 1, [])
    st = json.loads((dd / STATE_NAME).read_text(encoding="utf-8"))
    assert "unverified_rounds" not in st, "正常轮 state 不得新增 unverified_rounds 字段"
    assert calls == [], "正常路径零告警"
    assert "记 unverified" not in captured.out and "unverified" not in captured.err


# ---------------- E/F: verify-r2 补传后复验(修②) ----------------
def _mk_verify_lab_tree(tmp_path, monkeypatch):
    """lab 通道 verify 树: 2 个文件 + lab 状态(带 1 个 unverified_rounds, 验证平日无条件并入)。"""
    static = tmp_path / "static-site"
    lab = static / "data/lab"
    lab.mkdir(parents=True)
    (lab / "lab_a.json").write_bytes(b'{"lab":"a","pad":"' + b"L" * 400 + b'"}')
    (lab / "lab_b.json").write_bytes(b'{"lab":"b","pad":"' + b"L" * 400 + b'"}')
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    monkeypatch.setattr(ur, "ROOT", tmp_path)
    monkeypatch.setattr(ur, "datetime", _FakeDT)   # 冻结周四(平日增量分支)
    # 通道护栏(同 test_253 g15b): 任何存在的通道目录必须落在临时树内
    real_root = os.path.realpath(str(tmp_path))
    for ch in ur._R2_CHANNELS:
        d = ch["local_dir"]()
        if not d.exists():
            continue
        rp = os.path.realpath(str(d))
        assert os.path.commonpath([real_root, rp]) == real_root, \
            f"通道 {ch['label']} 解析到临时树之外: {d}"
    # lab 状态: changed 空 + 1 个 unverified_rounds(修①: 平日无条件并入对账)
    sd = tmp_path / "data"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / ".r2_lab_state.json").write_text(json.dumps(
        {"version": 1, "updated_at": "x", "mode": "增量", "count": 2,
         "files": {}, "changed": [], "unverified_rounds": {"lab_a.json": 1}}),
        encoding="utf-8")
    return static, lab


def _run_verify_lab(monkeypatch, capsys, repair_writes_store):
    calls = _mk_notify_fake(monkeypatch)
    store = {}

    def _head(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        entry = store.get(key)
        if entry is None:
            return (404, None, 0) if with_len else (404, None)
        return (200, f'"{hashlib.md5(entry).hexdigest()}"')

    def _repair(local_dir, patterns, prefix, only_files=None, on_success=None,
                verify_etag=False, gzip_compress=False):
        files = sorted(Path(f) for f in (only_files or []))
        if repair_writes_store:
            for f in files:
                content = f.read_bytes()
                store[f"{prefix}/{f.name}"] = ur._gzip_bytes(content) if gzip_compress else content
        return len(files), len(files), [], [f"{prefix}/{f.name}" for f in files]

    monkeypatch.setattr(ur, "s3_head", _head)
    monkeypatch.setattr(ur, "_upload_glob", _repair)
    monkeypatch.setattr(ur, "_assert_no_double_upload", lambda d: True)
    monkeypatch.setattr(ur, "_load_standalone_ledger", lambda warn=True: ({}, "ok", False))
    monkeypatch.delenv("R2_TRADESIM_GZIP", raising=False)   # lab 通道按 gzip 对账
    ur.cmd_verify_r2()
    captured = capsys.readouterr()
    return calls, captured.out, captured.err


def test_e_residual_alert_when_repair_not_effective(tmp_path, monkeypatch, capsys):
    """补传桩自称成功但不写 store(= 12-28 158078「补传未生效」形态)→ 轮内立即残留告警。"""
    _mk_verify_lab_tree(tmp_path, monkeypatch)
    calls, out, err = _run_verify_lab(monkeypatch, capsys, repair_writes_store=False)
    assert len(calls) == 1, f"残留必须立即告警(不等人下轮发现), 实际 {len(calls)}"
    assert "补传后仍有不一致" in calls[0]["subject"]
    assert calls[0]["ledger_key"] == "verify_r2_post_repair_residual"
    assert "lab/lab_a.json" in calls[0]["body"] and "lab/lab_b.json" in calls[0]["body"]
    assert "补传后复验仍有 2 个不一致" in err
    assert "补传后复验残留 2 个" in err


def test_f_no_residual_alert_when_repair_effective(tmp_path, monkeypatch, capsys):
    """补传真实生效(写 store)→ 零残留告警; 平日 unverified 名单无条件并入对账(修①)。"""
    _mk_verify_lab_tree(tmp_path, monkeypatch)
    calls, out, err = _run_verify_lab(monkeypatch, capsys, repair_writes_store=True)
    assert calls == [], f"补传生效时不得有残留告警, 实际 {calls}"
    assert "补传后复验仍有" not in err
    # 修①: state 里的 unverified_rounds 键(lab_a)平日无条件并入对账(不靠抽样撞)
    assert "其中 1 个为上轮 unverified(PUT 后 HEAD 未确认), 平日无条件对账(#462)" in out


# ---------------- G: retry 轮级汇总(修③) ----------------
def test_g_retry_counter_and_summary():
    r2_safe_write.SafeWriter._log_retry("k1", 1, "readback_empty", 10, False)
    r2_safe_write.SafeWriter._log_retry("k2", 1, "readback_empty", 12, False)
    r2_safe_write.SafeWriter._log_retry("k3", 2, "connection", 30, False)
    counts = r2_safe_write.retry_event_counts()
    assert counts == {"readback_empty": 2, "connection": 1}
    line = r2_safe_write.format_retry_summary("test462")
    # detail 按 kind 字母序分列(connection < readback_empty)
    assert line and "本轮 R2 写入重试 3 次(connection=1, readback_empty=2)" in line
    r2_safe_write.reset_retry_event_counts()
    assert r2_safe_write.retry_event_counts() == {}
    assert r2_safe_write.format_retry_summary("test462") is None


def test_g_atexit_handler_sends_one_notice(tmp_path, monkeypatch, capsys):
    calls = _mk_notify_fake(monkeypatch)
    monkeypatch.delenv("R2_RETRY_SUMMARY_DISABLE", raising=False)   # conftest 默认=1, 本用例测机制
    r2_safe_write.SafeWriter._log_retry("k1", 1, "readback_empty", 10, False)
    r2_safe_write.SafeWriter._log_retry("k2", 1, "connection", 20, False)
    monkeypatch.setattr(ur, "ROOT", tmp_path)
    ur._retry_round_summary_atexit("test462")
    err = capsys.readouterr().err
    assert "本轮 R2 写入重试 2 次(connection=1, readback_empty=1)" in err
    assert len(calls) == 1, f"恰 1 条轮级汇总 notice, 实际 {len(calls)}(桩生效证明: 非零即触达发送链)"
    assert calls[0]["subject"] == "[通知] R2 写入重试轮级汇总"
    assert calls[0]["ledger_key"] == "r2_write_retry_summary_test462"


def test_g_atexit_handler_disabled_sends_nothing(monkeypatch, capsys):
    calls = _mk_notify_fake(monkeypatch)
    monkeypatch.setenv("R2_RETRY_SUMMARY_DISABLE", "1")
    r2_safe_write.SafeWriter._log_retry("k1", 1, "readback_empty", 10, False)
    ur._retry_round_summary_atexit("test462")
    err = capsys.readouterr().err
    assert calls == [], "DISABLE=1 时不得发通知(仍打日志)"
    assert "本轮 R2 写入重试 1 次" in err


def test_g_atexit_handler_empty_counts_no_output(monkeypatch, capsys):
    calls = _mk_notify_fake(monkeypatch)
    monkeypatch.delenv("R2_RETRY_SUMMARY_DISABLE", raising=False)
    ur._retry_round_summary_atexit("test462")
    captured = capsys.readouterr()
    assert calls == [] and captured.err == "", "无重试事件 ⇒ 汇总零输出零通知"


# ---------------- H: domain_of 域分类(修④ 登记点) ----------------
def test_h_domain_of_new_subject_maps_to_r2_deploy():
    import alert_denoise_rules as adr
    new_subject = "[告警] verify-r2 大量不一致(R2 内容与本地指纹不一致, 疑似上传未生效)"
    assert adr.domain_of("verify_r2_mass_mismatch", new_subject) == "r2_deploy"
    # 旧标题(历史邮件/其他生产者)仍归同域, 不因改标题掉域
    assert adr.domain_of("verify_r2_mass_mismatch",
                         "[告警] verify-r2 大量不一致(R2 可能被异源覆盖)") == "r2_deploy"
    # 修①/修②/修③ 新增的三类 key 也都归 r2_deploy 域(前缀 r2_/verify_r2_ 已覆盖)
    assert adr.domain_of("r2_unverified_persist_lab", "[告警] R2 上传连续两轮 HEAD 未确认(unverified)") \
        == "r2_deploy"
    assert adr.domain_of("verify_r2_post_repair_residual",
                         "[告警] verify-r2 补传后仍有不一致(疑似上传未生效)") == "r2_deploy"
    assert adr.domain_of("r2_write_retry_summary_upload_data_files",
                         "[通知] R2 写入重试轮级汇总") == "r2_deploy"


# ---------------- I: r2_upload_async.sh 补传明细镜像(修⑤, static-only) ----------------
def test_i_async_sh_mirrors_repair_detail_lines():
    src = Path(ur.__file__).with_name("r2_upload_async.sh").read_text(encoding="utf-8")
    assert "#462 修⑤" in src, "镜像块须带 #462 锚点可反查"
    assert "grep -cE '^\\[[0-9]+/[0-9]+\\]' \"$tmp_log\"" in src, "必须按 [N/M] 明细行计数"
    assert "grep -E '^\\[[0-9]+/[0-9]+\\]' \"$tmp_log\"" in src, "必须把 [N/M] 明细行镜像进主日志"
    assert "仅镜像前 200 行(#462)" in src, "超限必须给截断说明行"


def test_i_async_sh_syntax_ok():
    import subprocess
    sh = Path(ur.__file__).with_name("r2_upload_async.sh")
    proc = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"bash -n 语法检查失败: {proc.stderr}"
