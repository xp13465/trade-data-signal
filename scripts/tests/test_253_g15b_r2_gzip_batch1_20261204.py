# -*- coding: utf-8 -*-
"""#253 b3 批1 2026-12-04: R2 上行 gzip 从 trade-sim 两通道推广到
lab / kelly-parts / kelly-parts-sdc 三通道。

被测面
  1. `_R2_CHANNELS`: 只有 5 个通道 gzip=True(trade-sim / trade-sim-json / lab /
     kelly-parts / kelly-parts-sdc), 其余通道不开关(防"顺手全开")。
  2. `_channel_gzip_enabled(label)`: 唯一判据 = 通道表 gzip 标记 × 总闸 R2_TRADESIM_GZIP;
     通道未登记/未标 gzip ⇒ False; 总闸=0 ⇒ trade-sim 也回退(既有开关不回归)。
  3. 上传调用点真的把 gzip_compress=True 传进引擎(cmd_upload_lab / kelly-parts / sdc)。
  4. `_incremental_upload` 状态 encoding: 明文→gzip 首轮整轮重传一次, gzip→明文回滚同理。
  5. verify 按通道: gzip 通道按「压缩后 md5」对账, 明文通道仍按「明文 md5」;
     只改一个通道时另一通道不被误判。判别力: 若判据退化成"全局 gzip",
     明文通道(现有测试里的 index)必须被判不一致 → 用例变红。
  6. protected 键跳压(如 data/nextday_plan.json)不回归: 存储明文、不带 CE 头。

依据(本机实测, 2026-12-04, gzip level=6 mtime=0):
  · lab 65 文件 99,916,186B → 12,944,203B(13.0%)
  · kelly-parts 17 文件 96,021,665B → 15,110,538B(15.7%)
  · kelly-parts-sdc 17 文件 97,166,625B → 15,243,645B(15.7%)
  · 三通道合计 293,104,476B → 43,298,386B(14.8%), 一轮省 ~249.8MB
  · 其中 >5MB 的 21 个文件 216,563,065B → 33,941,232B(15.7%)

零网络/零 R2 写: s3_request/s3_head/_upload_glob/引擎全部 monkeypatch;
另阻断 http.client.connect 兜底。
跑法: .venv/bin/python -m pytest -q scripts/tests/test_253_g15b_r2_gzip_batch1_20261204.py
"""
import gzip
import hashlib
import io
import json
import os
import threading
from datetime import datetime
from pathlib import Path

import pytest

import upload_r2 as ur  # noqa: E402

STATE_NAME = ".r2_test_g15b_state.json"   # 测试私有名, 不碰生产状态文件
GZIP_LABELS = {"trade-sim", "trade-sim-json", "lab", "kelly-parts", "kelly-parts-sdc"}


def _md5(b):
    return hashlib.md5(b).hexdigest()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    import http.client

    def _boom(*_a, **_k):
        raise AssertionError("自测期禁止真实网络连接(零外发铁律)")

    for cls in (http.client.HTTPConnection, http.client.HTTPSConnection):
        monkeypatch.setattr(cls, "connect", _boom, raising=False)


# ---------------- A: 通道表 + 判据(唯一事实源) ----------------
def test_channel_table_gzip_flags_exact_set():
    got = {ch["label"] for ch in ur._R2_CHANNELS if ch.get("gzip")}
    assert got == GZIP_LABELS, f"gzip 通道集合漂移: {sorted(got)}"
    labels = [ch["label"] for ch in ur._R2_CHANNELS]
    assert len(labels) == len(set(labels)), "通道 label 必须唯一(_channel_gzip_enabled 按 label 查)"


def test_channel_gzip_gate_helper(monkeypatch):
    monkeypatch.delenv("R2_TRADESIM_GZIP", raising=False)
    assert ur._channel_gzip_enabled("lab") is True
    assert ur._channel_gzip_enabled("kelly-parts") is True
    assert ur._channel_gzip_enabled("kelly-parts-sdc") is True
    assert ur._channel_gzip_enabled("trade-sim") is True      # 既有通道不回归
    assert ur._channel_gzip_enabled("index") is False
    assert ur._channel_gzip_enabled("data-large") is False
    assert ur._channel_gzip_enabled("no-such-channel") is False
    # 总闸关 ⇒ 全体(含既有 trade-sim)回退明文
    monkeypatch.setenv("R2_TRADESIM_GZIP", "0")
    for label in GZIP_LABELS:
        assert ur._channel_gzip_enabled(label) is False, label
    monkeypatch.setenv("R2_TRADESIM_GZIP", " off ")
    assert ur._channel_gzip_enabled("lab") is False
    monkeypatch.setenv("R2_TRADESIM_GZIP", "1")
    assert ur._channel_gzip_enabled("lab") is True


def _ref_gzip_level6_mtime0(raw):
    """与 upload_r2._gzip_bytes 同一契约的参考实现(GzipFile level=6, mtime=0)。"""
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6, mtime=0) as f:
        f.write(raw)
    return buf.getvalue()


def test_gzip_bytes_is_level6_mtime0_and_roundtrips():
    payload = ('{"a":1,"pad":"' + "αβγ" * 3000 + '"}').encode("utf-8")
    got = ur._gzip_bytes(payload)
    assert got[:2] == b"\x1f\x8b"
    assert got[4:8] == b"\x00\x00\x00\x00", "mtime 必须为 0(确定性字节, 备份减量/ETag 稳定)"
    assert gzip.decompress(got) == payload, "必须逐字节解回原文"
    assert got == _ref_gzip_level6_mtime0(payload), "必须等同 level=6 + mtime=0 的确定性字节"
    assert got == ur._gzip_bytes(payload), "同输入必须同字节"
    assert got != gzip.compress(payload, compresslevel=9, mtime=0), "判别力: 不是 level-9"
    assert len(got) < len(payload)


# ---------------- B: 上传调用点接线 ----------------
def _mk_static(tmp_path, monkeypatch, rel_dir, n=2):
    static = tmp_path / "static-site"
    p = static / rel_dir
    p.mkdir(parents=True)
    for i in range(n):
        (p / f"part_{i}.json").write_text(json.dumps({"i": i}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    return static


@pytest.mark.parametrize("cmd_name,rel_dir,label", [
    ("cmd_upload_lab", "data/lab", "lab"),
    ("cmd_upload_kelly_parts", "data/signal_kelly_trades_parts", "kelly-parts"),
    ("cmd_upload_kelly_parts_sdc", "data/signal_kelly_trades_sdc_parts", "kelly-parts-sdc"),
])
def test_upload_command_passes_gzip_flag(tmp_path, monkeypatch, cmd_name, rel_dir, label):
    _mk_static(tmp_path, monkeypatch, rel_dir)
    seen = {}

    def _fake_incremental(local_dir, patterns, prefix, state_name, **kw):
        seen.update(kw)
        seen["label"] = kw.get("label")
        return 0, 0, [], []

    monkeypatch.setattr(ur, "_incremental_upload", _fake_incremental)
    monkeypatch.setattr(ur, "purge_cache", lambda *a, **k: None)
    getattr(ur, cmd_name)()
    assert seen.get("label") == label
    assert seen.get("gzip_compress") is True, f"{label} 上传调用未开 gzip: {seen}"


@pytest.mark.parametrize("cmd_name,rel_dir,label", [
    ("cmd_upload_lab", "data/lab", "lab"),
    ("cmd_upload_kelly_parts", "data/signal_kelly_trades_parts", "kelly-parts"),
    ("cmd_upload_kelly_parts_sdc", "data/signal_kelly_trades_sdc_parts", "kelly-parts-sdc"),
])
def test_upload_command_respects_master_switch(tmp_path, monkeypatch, cmd_name, rel_dir, label):
    """命令级总闸 R2_TRADESIM_GZIP=0 ⇒ 三命令都必须传 gzip_compress=False。

    判别力: 若调用点把 True 写死(不读 `_channel_gzip_enabled`) ⇒ 本用例红。
    """
    monkeypatch.setenv("R2_TRADESIM_GZIP", "0")
    _mk_static(tmp_path, monkeypatch, rel_dir)
    seen = {}

    def _fake_incremental(local_dir, patterns, prefix, state_name, **kw):
        seen.update(kw)
        return 0, 0, [], []

    monkeypatch.setattr(ur, "_incremental_upload", _fake_incremental)
    monkeypatch.setattr(ur, "purge_cache", lambda *a, **k: None)
    getattr(ur, cmd_name)()
    assert seen.get("label") == label
    assert seen.get("gzip_compress") is False, f"{label} 总闸关闭时仍开 gzip: {seen}"


# ---------------- C: state encoding 迁移(明文↔gzip, 每通道各一次) ----------------
def _mk_state_tree(tmp_path, monkeypatch, rel_dir, *, encoding=None, n=3):
    static = _mk_static(tmp_path, monkeypatch, rel_dir, n=n)
    d = static / rel_dir
    files = {p.name: {"size": p.stat().st_size, "md5": _md5(p.read_bytes())} for p in d.glob("*.json")}
    sd = tmp_path / "data"
    sd.mkdir(parents=True)
    state = {"version": 1, "updated_at": "x", "mode": "增量", "count": n,
             "files": files, "changed": []}
    if encoding:
        state["encoding"] = encoding
    (sd / STATE_NAME).write_text(json.dumps(state), encoding="utf-8")
    return static, (sd / STATE_NAME)


def _fake_engine_bits(monkeypatch):
    sent = []
    flags = []

    def _fake_backup(_keys, _label, equivalent_md5_map=None):
        return 0, 0, 0, []

    def _fake_upload(local_dir, _patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, gzip_compress=False, unverified_out=None):
        files = sorted(Path(f) for f in (only_files or []))
        flags.append(gzip_compress)
        for f in files:
            rel = str(f.relative_to(local_dir))
            sent.append(rel)
            if on_success is not None:
                on_success(f, rel)
        return len(files), len(files), [], [f"{prefix}/{r}" for r in sent]

    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    monkeypatch.setattr(ur, "_backup_overwritten_keys", _fake_backup)
    return sent, flags


@pytest.mark.parametrize("rel_dir,prefix,label", [
    ("data/lab", "lab", "lab"),
    ("data/signal_kelly_trades_parts", "data/signal_kelly_trades_parts", "kelly-parts"),
    ("data/signal_kelly_trades_sdc_parts", "data/signal_kelly_trades_sdc_parts", "kelly-parts-sdc"),
])
def test_migrate_plaintext_to_gzip_full_once(tmp_path, monkeypatch, capsys, rel_dir, prefix, label):
    # §18 L51: 被测 `_incremental_upload` 内部取 `_now()` 判「周日强制全量」,
    # 必须冻结运行时刻(周四), 否则周日跑必红(先例 test_r2_lock_c_b0_20261023.py:66)。
    monkeypatch.setattr(ur, "_now", lambda: datetime(2026, 10, 22, 22, 30, 0))  # 周四
    static, state = _mk_state_tree(tmp_path, monkeypatch, rel_dir, encoding=None)
    sent, flags = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = ur._incremental_upload(
        static / rel_dir, ["*.json"], prefix, STATE_NAME, label=label, gzip_compress=True)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3, "明文→gzip 迁移: 内容没变也必须整轮重传一次"
    assert flags == [True], "传给 _upload_glob 的 gzip_compress 必须为 True"
    assert "存储编码迁移全量(gzip)" in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert st.get("encoding") == "gzip"
    # 第二轮同目标编码 ⇒ 回到增量 0
    sent.clear()
    ok, total, failed, _keys = ur._incremental_upload(
        static / rel_dir, ["*.json"], prefix, STATE_NAME, label=label, gzip_compress=True)
    assert (ok, total, failed) == (0, 0, []) and sent == []


@pytest.mark.parametrize("rel_dir,prefix,label", [
    ("data/lab", "lab", "lab"),
    ("data/signal_kelly_trades_parts", "data/signal_kelly_trades_parts", "kelly-parts"),
    ("data/signal_kelly_trades_sdc_parts", "data/signal_kelly_trades_sdc_parts", "kelly-parts-sdc"),
])
def test_rollback_gzip_to_plaintext_full_once(tmp_path, monkeypatch, capsys, rel_dir, prefix, label):
    # §18 L51: 同上, 冻结运行时刻(周四), 不依赖真实星期。
    monkeypatch.setattr(ur, "_now", lambda: datetime(2026, 10, 22, 22, 30, 0))  # 周四
    static, state = _mk_state_tree(tmp_path, monkeypatch, rel_dir, encoding="gzip")
    sent, flags = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = ur._incremental_upload(
        static / rel_dir, ["*.json"], prefix, STATE_NAME, label=label, gzip_compress=False)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3, "回滚: gzip→明文也必须整轮重传一次"
    assert flags == [False]
    assert "存储编码迁移全量(identity)" in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert "encoding" not in st


# ---------------- D: verify 按通道对账(gzip 用压缩 md5 / 明文用明文 md5) ----------------
def _fake_store_head(store):
    def _head(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        entry = store[key]
        if with_len:
            return 200, f'"{_md5(entry)}"', len(entry)
        return 200, f'"{_md5(entry)}"'
    return _head


def _assert_channels_confined(root):
    """结构护栏: 任何存在的 verify-r2 通道目录都必须落在测试临时树内。

    与 test_188 同款(生产曾因此类回退抓到真实目录): 只要某个通道解析到临时树之外,
    用例就会去读生产数据/真实通道 key, 而 store stub 只覆盖测试构造的 lab/index ⇒ KeyError。
    """
    real_root = os.path.realpath(str(root))
    offenders = []
    for ch in ur._R2_CHANNELS:
        d = ch["local_dir"]()
        if not d.exists():
            continue
        rp = os.path.realpath(str(d))
        try:
            inside = os.path.commonpath([real_root, rp]) == real_root
        except ValueError:
            inside = False
        if not inside:
            offenders.append((ch["label"], str(d)))
    assert not offenders, (
        "verify-r2 通道解析到了临时树之外的真实目录(测试隔离被破坏), 会读生产数据: "
        f"{offenders}; 允许根 = {root}"
    )


def _mk_verify_tree(tmp_path, monkeypatch):
    static = tmp_path / "static-site"
    lab = static / "data/lab"
    idx = static / "data/index"
    lab.mkdir(parents=True)
    idx.mkdir(parents=True)
    (lab / "lab_sim_x_full.json").write_bytes(b'{"lab":1,"pad":"' + b"L" * 4000 + b'"}')
    (idx / "index_000001.json").write_bytes(b'{"idx":1,"pad":"' + b"I" * 4000 + b'"}')
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    # ROOT 也必须钉到临时树: lab / trade-sim / trade-sim-json 三个解析器在临时树缺目录时
    # 会回退 `ROOT/static-site`。主仓工作区(有 production static-site/data/trade_sim/*.json)
    # 下, 该回退会让 verify-r2 去查真实 trade_sim_data key → stub 之外 KeyError
    # (2026-12-04 集成分支全量 3 红根因; L49「测试依赖真实环境」同族)。
    # 钉死 ROOT 后, 「有 production data/」与「无 data/」两种环境都只对账测试构造的通道。
    monkeypatch.setattr(ur, "ROOT", tmp_path)
    _assert_channels_confined(tmp_path)
    return static, lab, idx


def test_verify_r2_repair_upload_uses_per_channel_gzip_flag(tmp_path, monkeypatch, capsys):
    """自动补传必须按通道传 `gzip_compress=ch_gzip`(committed 行 `gzip_compress=ch_gzip`)。

    构造两侧都不一致: lab(gzip 通道) 存明文、index(明文通道) 存旧字节 ⇒ 两个 repair 都发生;
    断言 lab 补传带 gzip_compress=True、index 带 False。
    判别力: 把生产补传行改成 False ⇒ lab 断言红;改成全局总闸 ⇒ index 断言红。
    """
    static, lab, idx = _mk_verify_tree(tmp_path, monkeypatch)
    store = {
        "lab/lab_sim_x_full.json": (lab / "lab_sim_x_full.json").read_bytes(),   # 错: gzip 通道应为压缩字节
        "index/index_000001.json": b'{"stale":true}',                            # 错: 内容不一致
    }
    calls = []

    def _fake_upload(local_dir, patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, gzip_compress=False):
        files = sorted(Path(f) for f in (only_files or []))
        calls.append({"prefix": prefix, "gzip": gzip_compress,
                      "names": [f.name for f in files]})
        # #462 修②: 补传桩同时写 store(模拟补传真实生效), 让补传后复验归零 —— 不模拟生效
        # 会触发新增的残留告警路径, notify 无桩 = 触达真实发送链路(L48)。
        for f in files:
            content = f.read_bytes()
            store[f"{prefix}/{f.name}"] = ur._gzip_bytes(content) if gzip_compress else content
        return len(files), len(files), [], [f"{prefix}/{f.name}" for f in files]

    monkeypatch.setattr(ur, "s3_head", _fake_store_head(store))
    monkeypatch.setattr(ur, "_assert_no_double_upload", lambda d: True)
    monkeypatch.setattr(ur, "_load_standalone_ledger", lambda warn=True: ({}, "ok", False))  # #397: verify-r2 改读 ledger dict(空台账=门控 fail-open, 语义同旧桩)
    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    ur.cmd_verify_r2()
    by_prefix = {c["prefix"]: c for c in calls}
    assert set(by_prefix) == {"lab", "index"}, f"两侧都应补传: {calls}"
    assert by_prefix["lab"]["gzip"] is True, "gzip 通道补传必须带压缩标志"
    assert by_prefix["index"]["gzip"] is False, "明文通道补传必须不带压缩标志"
    assert by_prefix["lab"]["names"] == ["lab_sim_x_full.json"]
    assert by_prefix["index"]["names"] == ["index_000001.json"]


def test_verify_r2_gzip_channel_compressed_md5_plain_channel_plaintext(tmp_path, monkeypatch, capsys):
    """gzip 通道(lab)按压缩后 md5 通过; 明文通道(index)仍按明文 md5。"""
    static, lab, idx = _mk_verify_tree(tmp_path, monkeypatch)
    store = {
        "lab/lab_sim_x_full.json": ur._gzip_bytes((lab / "lab_sim_x_full.json").read_bytes()),
        "index/index_000001.json": (idx / "index_000001.json").read_bytes(),
    }
    repairs = []
    monkeypatch.setattr(ur, "s3_head", _fake_store_head(store))
    monkeypatch.setattr(ur, "_assert_no_double_upload", lambda d: True)
    monkeypatch.setattr(ur, "_load_standalone_ledger", lambda warn=True: ({}, "ok", False))  # #397: verify-r2 改读 ledger dict(空台账=门控 fail-open, 语义同旧桩)
    monkeypatch.setattr(ur, "_upload_glob",
                        lambda *a, **k: (repairs.append(k.get("only_files")), (0, 0, [], []))[1])
    ur.cmd_verify_r2()
    out = capsys.readouterr().out
    assert repairs == [], f"两侧编码判据都对时不应补传, 实际补传: {repairs}"
    assert "[verify-r2] lab: 共查 1 key 全部一致 ✓" in out
    assert "[verify-r2] index: 共查 1 key 全部一致 ✓" in out


def test_verify_r2_global_switch_would_misjudge_plaintext_channel(tmp_path, monkeypatch, capsys):
    """判别力负控(= 任务要求的变异): 把判据退化成「全局 gzip」, 明文通道 index 必须被判不一致。

    这正是「只给新通道开 gzip 但 verify 统一按全局开关判断」会造成的线上误报形态;
    本用例保证该退化会被 CI 抓住。
    """
    static, lab, idx = _mk_verify_tree(tmp_path, monkeypatch)
    store = {
        "lab/lab_sim_x_full.json": ur._gzip_bytes((lab / "lab_sim_x_full.json").read_bytes()),
        "index/index_000001.json": (idx / "index_000001.json").read_bytes(),
    }
    repairs = []
    monkeypatch.setattr(ur, "s3_head", _fake_store_head(store))
    monkeypatch.setattr(ur, "_assert_no_double_upload", lambda d: True)
    monkeypatch.setattr(ur, "_load_standalone_ledger", lambda warn=True: ({}, "ok", False))  # #397: verify-r2 改读 ledger dict(空台账=门控 fail-open, 语义同旧桩)
    monkeypatch.setattr(ur, "_upload_glob",
                        lambda *a, **k: (repairs.append(k.get("only_files")), (0, 0, [], []))[1])
    monkeypatch.setattr(ur, "_channel_gzip_enabled", lambda label: True)   # 错误: 全局 gzip
    ur.cmd_verify_r2()
    out = capsys.readouterr().out
    assert repairs, "全局 gzip 判据下明文通道必须被判不一致并补传(否则用例没有判别力)"
    assert "[verify-r2] index: 发现 1 个不一致" in out


def test_light_check_channel_uses_per_channel_md5(tmp_path, monkeypatch):
    static, lab, idx = _mk_verify_tree(tmp_path, monkeypatch)
    lab_file = lab / "lab_sim_x_full.json"
    idx_file = idx / "index_000001.json"
    store = {
        "lab/lab_sim_x_full.json": ur._gzip_bytes(lab_file.read_bytes()),
        "index/index_000001.json": idx_file.read_bytes(),
    }
    monkeypatch.setattr(ur, "s3_head", _fake_store_head(store))
    ch_lab = next(c for c in ur._R2_CHANNELS if c["label"] == "lab")
    ch_idx = next(c for c in ur._R2_CHANNELS if c["label"] == "index")
    assert ur._light_check_channel(ch_lab, "lab")[0] is True
    assert ur._light_check_channel(ch_idx, "index")[0] is True
    # 负控: lab 对账若错用明文 md5 必红; index 若错用 gzip md5 必红
    store["lab/lab_sim_x_full.json"] = lab_file.read_bytes()
    assert ur._light_check_channel(ch_lab, "lab")[0] is False
    store["index/index_000001.json"] = ur._gzip_bytes(idx_file.read_bytes())
    assert ur._light_check_channel(ch_idx, "index")[0] is False


# ---------------- E: protected 键跳压不回归 ----------------
def test_protected_key_stays_plaintext_on_gzip_channel(tmp_path, monkeypatch):
    import r2_safe_write

    static = tmp_path / "static-site"
    d = static / "data"
    d.mkdir(parents=True)
    protected_raw = b'{"plan":"keep-plain"}'
    normal_raw = b'{"normal":"' + b"N" * 2000 + b'"}'
    (d / "nextday_plan.json").write_bytes(protected_raw)   # CRITICAL 受保护键
    (d / "normal.json").write_bytes(normal_raw)
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    sent = []
    committed = []

    class _FakeSafe:
        def __init__(self, *_a, **_k):
            pass

        def prepare(self, key, payload):
            return {"key": key}

        def commit(self, row, payload):
            committed.append((row["key"], bytes(payload)))

    monkeypatch.setattr(r2_safe_write, "SafeWriter", _FakeSafe)
    monkeypatch.setattr(ur, "_acquire_r2_upload_lock", lambda *a, **k: "LOCK")
    monkeypatch.setattr(ur, "_release_r2_upload_lock", lambda *a, **k: None)
    monkeypatch.setattr(ur, "_remaining_work", lambda: None)

    def _fake_request(method, key, payload=b"", **kw):
        sent.append((key, bytes(payload), kw.get("extra_headers")))
        return 200, b""

    def _fake_head(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        if with_len:
            return 200, None, 0
        return 200, None

    monkeypatch.setattr(ur, "s3_request", _fake_request)
    monkeypatch.setattr(ur, "s3_head", _fake_head)
    ok, total, failed, _keys = ur._upload_glob(d, ["*.json"], "data", gzip_compress=True,
                                               verify_etag=False)
    assert (ok, total, failed) == (2, 2, [])
    assert committed == [("data/nextday_plan.json", protected_raw)], "受保护键必须存明文"
    normal = [(k, p, h) for k, p, h in sent if k == "data/normal.json"][0]
    assert normal[1][:2] == b"\x1f\x8b", "非受保护键仍必须 gzip"
    assert normal[2] == {"content-encoding": "gzip"}
    assert gzip.decompress(normal[1]) == normal_raw