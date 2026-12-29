# -*- coding: utf-8 -*-
"""#253 G15(2026-12-03): trade-sim / trade-sim-json 上行压缩(gzip + Content-Encoding: gzip)。

被测面
  1. `_upload_glob(gzip_compress=True)`: 实际 PUT 的是 gzip 字节 + CE:gzip 头; ETag 对账
     按**压缩后** md5(用源 md5 会判失败 —— 负控证明断言真咬住)。
  2. `_incremental_upload(gzip_compress=...)`: 状态清单 encoding 记录 gzip; 明文↔gzip
     切换自动整轮迁移一次(内容没变也要重传), 回滚到明文同理; 非 gzip 通道状态逐字不变。
  3. `_light_check_single_file(gzip_compress=True)`: 轻量对账按压缩后字节 md5。
  4. `_backup_overwritten_keys(equivalent_md5_map=...)`: 仅换编码(旧对象 == 明文源 md5)
     跳过备份, 不 GET 不占带宽。
  5. `_tradesim_gzip_enabled()`: 回滚开关 R2_TRADESIM_GZIP 真值表。

A/B 实测依据(同批隔离 key, 详见 /tmp/impl-report-sim-batch5.md):
  · 23.9MB html → gzip 1.70MB(7.1%), 上传 0.69-0.83s vs 2.6-15.4s;
  · 20.2MB json → gzip 2.45MB(12.1%), 上传 0.63s vs 3.04s;
  · ssd.fx8.store 回读 br/gzip/identity 三形态都是同一份明文, JSON 逐字节相等。

零网络/零 R2 写: s3_request/s3_head/_upload_glob/_backup 全 monkeypatch;
另阻断 http.client.connect 兜底。§18 L51: R2_NOW_OVERRIDE 冻结运行时刻(周三)。

跑法: .venv/bin/python -m pytest -q scripts/tests/test_253_g15_tradesim_gzip_20261203.py
"""
import gzip
import hashlib
import json
import threading
from pathlib import Path

import pytest

import upload_r2 as ur  # noqa: E402

FROZEN_NOW = "2026-12-02T21:31:00"      # 周三, 避开周日 full / 夜间延后分支
STATE_NAME = ".r2_test_g15_state.json"  # 测试私有名, 不碰生产状态文件


def _md5(b):
    return hashlib.md5(b).hexdigest()


@pytest.fixture(autouse=True)
def _frozen_now(monkeypatch):
    monkeypatch.setenv("R2_NOW_OVERRIDE", FROZEN_NOW)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    import http.client

    def _boom(*_a, **_k):
        raise AssertionError("自测期禁止真实网络连接(零外发铁律)")

    for cls in (http.client.HTTPConnection, http.client.HTTPSConnection):
        monkeypatch.setattr(cls, "connect", _boom, raising=False)


# ---------------- C0: 回滚开关真值表 ----------------
def test_switch_truth_table(monkeypatch):
    for val, expect in ((None, True), ("1", True), ("true", True), ("", True),
                        ("0", False), ("false", False), ("no", False), ("off", False),
                        (" OFF ", False)):
        if val is None:
            monkeypatch.delenv("R2_TRADESIM_GZIP", raising=False)
        else:
            monkeypatch.setenv("R2_TRADESIM_GZIP", val)
        assert ur._tradesim_gzip_enabled() is expect, f"R2_TRADESIM_GZIP={val!r}"


# ---------------- A: _upload_glob 真发 gzip 字节 + CE + 压缩后 ETag ----------------
def _fake_r2(monkeypatch, *, etag_from="sent"):
    lock = threading.Lock()
    sent = {}

    def _fake_s3_request(method, key, payload=b"", query="", bucket=None, content_type=None,
                         with_headers=False, keep_alive=False, extra_headers=None,
                         progress_label=None):
        assert method == "PUT"
        with lock:
            sent[key] = {"payload": bytes(payload), "extra_headers": extra_headers,
                         "content_type": content_type}
        return 200, b""

    def _fake_s3_head(key, bucket=None, keep_alive=False, with_len=False, timeout=None,
                      attempts=5):
        with lock:
            entry = sent[key]
        if etag_from == "sent":
            etag = '"{0}"'.format(_md5(entry["payload"]))
        else:
            # 负控: 用 gzip 前的源字节 md5(模拟「对账用错尺子」)
            etag = '"{0}"'.format(_md5(gzip.decompress(entry["payload"])))
        if with_len:
            return 200, etag, len(entry["payload"])
        return 200, etag

    monkeypatch.setattr(ur, "s3_request", _fake_s3_request)
    monkeypatch.setattr(ur, "s3_head", _fake_s3_head)
    return sent


def _mk_html_tree(tmp_path, monkeypatch, n=3):
    static = tmp_path / "static-site"
    static.mkdir(parents=True)
    raw = {}
    for i in range(n):
        p = static / f"trade_sim_t{i}.html"
        p.write_text(f"<html>page-{i}-" + ("αβγ" * 200) + "</html>", encoding="utf-8")
        raw[p.name] = p.read_bytes()
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    return static, raw


def test_upload_glob_sends_gzip_and_verifies_compressed_etag(tmp_path, monkeypatch):
    static, raw = _mk_html_tree(tmp_path, monkeypatch)
    sent = _fake_r2(monkeypatch)
    ok, total, failed, keys = ur._upload_glob(static, ["trade_sim_*.html"], "trade_sim",
                                              gzip_compress=True, verify_etag=True)
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3
    for name, body in raw.items():
        entry = sent[f"trade_sim/{name}"]
        assert entry["payload"][:2] == b"\x1f\x8b", "必须 PUT gzip 字节"
        assert entry["extra_headers"] == {"content-encoding": "gzip"}
        assert gzip.decompress(entry["payload"]) == body
        assert len(entry["payload"]) < len(body)


def test_upload_glob_plain_negative_control(tmp_path, monkeypatch):
    """负控: 不开压缩 ⇒ 明文 PUT、无 CE 头(证明开关真生效)。"""
    static, raw = _mk_html_tree(tmp_path, monkeypatch)
    sent = _fake_r2(monkeypatch)
    ok, total, failed, keys = ur._upload_glob(static, ["trade_sim_*.html"], "trade_sim",
                                              gzip_compress=False, verify_etag=True)
    assert (ok, total, failed) == (3, 3, [])
    for name, body in raw.items():
        entry = sent[f"trade_sim/{name}"]
        assert entry["payload"] == body
        assert entry["extra_headers"] is None


def test_upload_glob_etag_uses_sent_md5_not_source(tmp_path, monkeypatch):
    """负控(判别力): 若对账错用源 md5, 3 个文件应全部判 ETag 不一致 ⇒ 断言真咬住。"""
    static, _raw = _mk_html_tree(tmp_path, monkeypatch)
    _fake_r2(monkeypatch, etag_from="source")
    ok, total, failed, _keys = ur._upload_glob(static, ["trade_sim_*.html"], "trade_sim",
                                               gzip_compress=True, verify_etag=True)
    assert ok == 0 and total == 3 and len(failed) == 3


# ---------------- B: 状态 encoding + 迁移(明文↔gzip) ----------------
def _mk_state_tree(tmp_path, monkeypatch, *, encoding=None, n=3):
    static = tmp_path / "static-site"
    static.mkdir(parents=True)
    files = {}
    for i in range(n):
        p = static / f"trade_sim_m{i}.html"
        p.write_text(f"<html>m-{i}</html>", encoding="utf-8")
        files[p.name] = _md5(p.read_bytes())
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    sd = tmp_path / "data"
    sd.mkdir(parents=True)
    state = {"version": 1, "updated_at": "x", "mode": "增量", "count": n,
             "files": {k: {"size": (static / k).stat().st_size, "md5": v}
                       for k, v in files.items()},
             "changed": []}
    if encoding:
        state["encoding"] = encoding
    (sd / STATE_NAME).write_text(json.dumps(state), encoding="utf-8")
    return static, (sd / STATE_NAME)


def _fake_engine_bits(monkeypatch):
    sent = []

    def _fake_backup(_keys, _label, equivalent_md5_map=None):
        return 0, 0, 0, []

    def _fake_upload(local_dir, _patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, gzip_compress=False, unverified_out=None):
        files = sorted(Path(f) for f in (only_files or []))
        for f in files:
            rel = str(f.relative_to(local_dir))
            sent.append(rel)
            if on_success is not None:
                on_success(f, rel)
        return len(files), len(files), [], [f"{prefix}/{r}" for r in sent]

    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    monkeypatch.setattr(ur, "_backup_overwritten_keys", _fake_backup)
    return sent


def _run_engine(local, *, gzip_on, checkpoint_every=0):
    return ur._incremental_upload(local, ["trade_sim_*.html"], "trade_sim", STATE_NAME,
                                  label="trade-sim", checkpoint_every=checkpoint_every,
                                  resume_on_stale_marker=True, gzip_compress=gzip_on)


def test_migrate_plaintext_state_to_gzip_full_once(tmp_path, monkeypatch, capsys):
    static, state = _mk_state_tree(tmp_path, monkeypatch, encoding=None)
    sent = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = _run_engine(static, gzip_on=True)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3, "明文→gzip 迁移: 内容没变也必须整轮重传一次"
    assert "存储编码迁移全量(gzip)" in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert st.get("encoding") == "gzip"
    # 第二轮同开关 ⇒ 回到增量 0
    sent.clear()
    ok, total, failed, _keys = _run_engine(static, gzip_on=True)
    out2 = capsys.readouterr().out
    assert (ok, total, failed) == (0, 0, []) and sent == []
    assert "全部 3 个内容未变化" in out2


def test_rollback_gzip_state_to_plaintext_full_once(tmp_path, monkeypatch, capsys):
    static, state = _mk_state_tree(tmp_path, monkeypatch, encoding="gzip")
    sent = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = _run_engine(static, gzip_on=False)   # R2_TRADESIM_GZIP=0
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3, "回滚: gzip→明文也必须整轮重传一次"
    assert "存储编码迁移全量(identity)" in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert "encoding" not in st, "明文通道状态不写 encoding(其余通道逐字不变)"


def test_rollback_ignores_complete_checkpoint(tmp_path, monkeypatch, capsys):
    """回滚边界: 明文←gzip 且残留**完整进度**时, 不得走「进度显示全部已上传」提前收口
    (进度条目来自 gzip 那轮), 必须真重传全部文件。

    返修 REV-2(2026-12-03 审查): 原用例写死 checkpoint_every=0 ⇒ 引擎根本不读进度文件,
    对 `encoding_mismatch ⇒ resumed_rels=set()` 这条守卫零判别力(删掉守卫测试照样绿)。
    现改用生产口径 checkpoint_every=5, 且进度写成**旧版格式(无 encoding 字段)** —— 这是
    仍需该守卫兜底的兼容路径(新版进度由 encoding 字段过滤先行拦截)。变异验证: 删除
    `if encoding_mismatch: resumed_rels = set()` 后本用例必须红(实传 0 + 进度显示全部)。
    """
    static, state = _mk_state_tree(tmp_path, monkeypatch, encoding="gzip")
    stem = STATE_NAME.replace("_state.json", "")
    data = tmp_path / "data"
    (data / f"{stem}_uploading.marker").write_text("x pid=1", encoding="utf-8")
    files = {p.name: _md5(p.read_bytes()) for p in static.glob("trade_sim_*.html")}
    (data / f"{stem}_ckpt.json").write_text(
        json.dumps({"version": 1, "updated_at": "x", "count": len(files),
                    "files": files}),   # 无 encoding 字段 = 旧版进度
        encoding="utf-8")
    sent = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = _run_engine(static, gzip_on=False, checkpoint_every=5)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3, "编码迁移不许被旧进度剔空"
    assert "进度显示全部" not in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert "encoding" not in st


def test_rollback_ignores_checkpoint_from_other_encoding(tmp_path, monkeypatch, capsys):
    """返修 REV-1b: 「gzip 迁移轮被 kill(状态仍是 identity)+ 切回明文」的**串行**场景。

    此时 want==state(都 identity) ⇒ encoding_mismatch 不触发, 唯一防线 = checkpoint 里
    记录的存储编码: 那份进度是 gzip 迁移轮留下的(文件在 R2 上是 gzip), 目标是明文 ⇒
    必须整份忽略并全量重传, 不许「进度显示全部已上传」实传 0(否则 state 谎称 identity
    而 R2 是 gzip)。变异验证: 删掉进度编码过滤后本用例变红。
    """
    static, state = _mk_state_tree(tmp_path, monkeypatch, encoding=None)   # 状态=identity
    stem = STATE_NAME.replace("_state.json", "")
    data = tmp_path / "data"
    (data / f"{stem}_uploading.marker").write_text("x pid=1", encoding="utf-8")
    files = {p.name: _md5(p.read_bytes()) for p in static.glob("trade_sim_*.html")}
    (data / f"{stem}_ckpt.json").write_text(
        json.dumps({"version": 1, "updated_at": "x", "encoding": "gzip",
                    "count": len(files), "files": files}),
        encoding="utf-8")
    sent = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = _run_engine(static, gzip_on=False, checkpoint_every=5)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3, "另一编码轮的进度不得当本轮已传"
    assert "进度显示全部" not in out
    assert "进度来自另一存储编码" in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert "encoding" not in st


@pytest.mark.parametrize("from_encoding,gzip_on,expect_encoding", [
    (None, True, "gzip"),      # 明文→gzip 首轮迁移
    ("gzip", False, None),     # gzip→明文 回滚轮
])
def test_sunday_daytime_encoding_migration_not_deferred(
        tmp_path, monkeypatch, capsys, from_encoding, gzip_on, expect_encoding):
    """返修 REV-1a: 周日白天禁窗(8:00-23:00)遇编码迁移 ⇒ 不许走「full 延后」分支。

    旧行为: 延后到平日增量(内容未变 ⇒ 实传 0), 但收尾 _save_state 仍写目标编码 ⇒
    state 谎报「R2 已全部换成新编码」(同链 verify-r2 误判大量不一致 + 补传)。现口径:
    迁移轮一次跑完, 账目与 R2 一致。变异验证: 去掉延后条件里的 `not encoding_mismatch`
    后本用例变红(实传 0)。
    """
    monkeypatch.setenv("R2_NOW_OVERRIDE", "2026-11-01T12:00:00")   # 周日 12:00(禁窗内)
    static, state = _mk_state_tree(tmp_path, monkeypatch, encoding=from_encoding)
    sent = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = _run_engine(static, gzip_on=gzip_on)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3, "编码迁移轮不得被周日白天延后成增量(实传 0 = state 谎报)"
    assert "存储编码迁移全量" in out
    # 不得出现延后分支的实际动作(⏸ 日志 / 「改按平日增量逻辑走」); 迁移说明文字里
    # 「不参与周日白天 full 延后」是解释性表述, 不在此限。
    assert "⏸" not in out and "改按平日增量逻辑走" not in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert st.get("encoding") == expect_encoding


def test_sunday_daytime_ignored_other_encoding_ckpt_not_deferred(tmp_path, monkeypatch, capsys):
    """返修 REV-3(批5复审残留窄边界): 周日白天 +「gzip 迁移轮被 kill + 切回明文」+ 内容未变。

    此时 state 与目标都是 identity(want==state ⇒ encoding_mismatch 不触发), 但进度来自
    gzip 那轮(encoding="gzip")、已被整份丢弃, resumed_rels 空 ⇒ force_full 由「周日 +
    marker 残留」给出。旧行为: 延后分支把 full 取消成平日增量, 内容未变 ⇒ 实传 0, 收尾
    _save_state 仍写 identity ⇒ state 谎称「R2 已是明文」而 R2 仍是 gzip。现口径: 进度
    被忽略的轮不延后, 当轮整轮重传。变异验证: 去掉延后条件里的 `not ckpt_encoding_ignored`
    后本用例变红(实传 0 + 出现延后日志)。
    """
    monkeypatch.setenv("R2_NOW_OVERRIDE", "2026-11-01T12:00:00")   # 周日 12:00(禁窗内)
    static, state = _mk_state_tree(tmp_path, monkeypatch, encoding=None)   # 状态=identity
    stem = STATE_NAME.replace("_state.json", "")
    data = tmp_path / "data"
    (data / f"{stem}_uploading.marker").write_text("x pid=1", encoding="utf-8")
    files = {p.name: _md5(p.read_bytes()) for p in static.glob("trade_sim_*.html")}
    (data / f"{stem}_ckpt.json").write_text(
        json.dumps({"version": 1, "updated_at": "x", "encoding": "gzip",
                    "count": len(files), "files": files}),
        encoding="utf-8")
    sent = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = _run_engine(static, gzip_on=False, checkpoint_every=5)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3, "进度被忽略的轮不得被周日白天延后成「增量 实传 0」"
    assert "进度来自另一存储编码" in out, "应走「忽略旧进度、强制全量重传」分支"
    assert "⏸" not in out and "改按平日增量逻辑走" not in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert "encoding" not in st, "明文通道状态不写 encoding, 且本轮必须真把 R2 换回明文"


def test_checkpoint_records_encoding(tmp_path, monkeypatch):
    """返修 REV-1b: 进度落盘必须带 encoding(读回才能识别「另一编码轮」的进度)。"""
    static, _state = _mk_state_tree(tmp_path, monkeypatch, encoding=None, n=6)
    stem = STATE_NAME.replace("_state.json", "")
    ck = tmp_path / "data" / f"{stem}_ckpt.json"
    seen = {}

    def _fake_upload(local_dir, _patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, gzip_compress=False, unverified_out=None):
        files = sorted(Path(f) for f in (only_files or []))
        for f in files:
            rel = str(f.relative_to(local_dir))
            if on_success is not None:
                on_success(f, rel)
            if ck.exists() and "encoding" not in seen:
                seen["encoding"] = json.loads(ck.read_text(encoding="utf-8")).get("encoding")
        return len(files), len(files), [], [f"{prefix}/x" for _ in files]

    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    monkeypatch.setattr(ur, "_backup_overwritten_keys", lambda *a, **k: (0, 0, 0, []))
    ur._incremental_upload(static, ["trade_sim_*.html"], "trade_sim", STATE_NAME,
                           label="trade-sim", checkpoint_every=5,
                           resume_on_stale_marker=True, gzip_compress=True)
    assert seen.get("encoding") == "gzip", f"进度落盘缺 encoding 字段: {seen}"


def test_sunday_full_with_gzip_state_still_full(tmp_path, monkeypatch, capsys):
    """周日 23:30(禁窗外) + gzip 状态 + 内容全匹配 ⇒ 仍强制全量(每周校验保留), 编码不变。"""
    monkeypatch.setenv("R2_NOW_OVERRIDE", "2026-11-01T23:30:00")   # 周日, 表外禁窗
    static, state = _mk_state_tree(tmp_path, monkeypatch, encoding="gzip")
    sent = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = _run_engine(static, gzip_on=True)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (3, 3, [])
    assert len(sent) == 3
    assert "模式=周日强制全量" in out
    st = json.loads(state.read_text(encoding="utf-8"))
    assert st.get("encoding") == "gzip"


def test_non_gzip_channel_state_unchanged(tmp_path, monkeypatch):
    """非 gzip 通道(状态无 encoding)开 gzip_compress=False ⇒ 零重传、状态仍无 encoding。"""
    static, state = _mk_state_tree(tmp_path, monkeypatch, encoding=None)
    sent = _fake_engine_bits(monkeypatch)
    ok, total, failed, _keys = _run_engine(static, gzip_on=False)
    assert (ok, total, failed) == (0, 0, []) and sent == []
    st = json.loads(state.read_text(encoding="utf-8"))
    assert "encoding" not in st


def test_deterministic_gzip_bytes():
    data = b'{"a":1,"pad":"' + b"x" * 1000 + b'"}'
    assert ur._gzip_bytes(data) == ur._gzip_bytes(data), "同输入必须同字节(ETag/减量判定稳定)"


# ---------------- C: 轻量对账按压缩后 md5 ----------------
def test_light_check_uses_compressed_md5(tmp_path, monkeypatch):
    p = tmp_path / "trade_sim_x.html"
    p.write_bytes(b"<html>" + b"y" * 500 + b"</html>")
    gz_md5 = _md5(ur._gzip_bytes(p.read_bytes()))

    def _head_gz(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        return 200, f'"{gz_md5}"'

    monkeypatch.setattr(ur, "s3_head", _head_gz)
    ok, why = ur._light_check_single_file("trade_sim/trade_sim_x.html", p, "t", gzip_compress=True)
    assert ok, why

    src_md5 = _md5(p.read_bytes())

    def _head_src(key, bucket=None, keep_alive=False, with_len=False, timeout=None, attempts=5):
        return 200, f'"{src_md5}"'

    monkeypatch.setattr(ur, "s3_head", _head_src)
    ok, why = ur._light_check_single_file("trade_sim/trade_sim_x.html", p, "t", gzip_compress=True)
    assert not ok, "对账错用源 md5 必须判不一致(负控)"


# ---------------- D: 仅换编码跳过备份(不 GET) ----------------
def test_backup_skip_on_encoding_only_change(tmp_path, monkeypatch):
    src = b"<html>same</html>"
    src_md5 = _md5(src)
    gz_md5 = _md5(ur._gzip_bytes(src))
    requested = []

    def _fake_head(key, bucket=None, keep_alive=False, with_len=False, timeout=None,
                   attempts=5):
        if key.startswith("pre-upload/"):
            return 404, None, None
        return 200, f'"{src_md5}"', len(src)       # R2 旧对象 = 明文源

    def _fake_request(method, key, payload=b"", **kw):
        requested.append((method, key))
        return 200, b""

    monkeypatch.setattr(ur, "s3_head", _fake_head)
    monkeypatch.setattr(ur, "s3_request", _fake_request)
    copied, skipped, failed, _samples = ur._backup_overwritten_keys(
        {"trade_sim/a.html": gz_md5}, "trade-sim",
        equivalent_md5_map={"trade_sim/a.html": src_md5})
    assert (copied, skipped, failed) == (0, 1, 0)
    # 只允许收尾 prune 的 LIST(GET 空 key/query); 目标 key 不得被 GET/PUT 备份
    assert not [r for r in requested if r[1].startswith("trade_sim/") and r[0] in ("GET", "PUT")], requested


def test_backup_runs_on_real_content_change(tmp_path, monkeypatch):
    """真内容变更(旧对象 md5 既非新 gzip md5 也非新源 md5)⇒ 必须照常备份(§25 不削弱)。"""
    src_md5 = _md5(b"new")
    gz_md5 = _md5(ur._gzip_bytes(b"new"))
    old = b"old"
    requested = []
    put_done = []

    def _fake_head(key, bucket=None, keep_alive=False, with_len=False, timeout=None,
                   attempts=5):
        if key.startswith("pre-upload/"):
            # 首次(减量探测)404; PUT 后回读 200+长度(模拟 P6 落地校验)
            return (200, f'"{_md5(old)}"', len(old)) if put_done else (404, None, None)
        return 200, f'"{_md5(old)}"', len(old)

    def _fake_request(method, key, payload=b"", **kw):
        requested.append(method)
        if method == "GET":
            return 200, old
        put_done.append(True)
        return 200, b""

    monkeypatch.setattr(ur, "s3_head", _fake_head)
    monkeypatch.setattr(ur, "s3_request", _fake_request)
    copied, skipped, failed, _samples = ur._backup_overwritten_keys(
        {"trade_sim/b.html": gz_md5}, "trade-sim",
        equivalent_md5_map={"trade_sim/b.html": src_md5})
    assert copied == 1 and skipped == 0 and failed == 0
    assert "GET" in requested and "PUT" in requested