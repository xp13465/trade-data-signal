# -*- coding: utf-8 -*-
"""R2 净值状态账目对齐自测(2026-11-30 体检 c.md P3-3)。

依据(云上只读实测):
  - 云上 `.r2_fund_nav_state.json` updated_at=2026-11-27T18:52, 与本地 nav_bucket 比
    13/256 一致、243 不一致; 但 R2 对象与本地逐位一致 ⇒ 是状态账目问题;
  - `11-27 21:35` fund_nav_upload_async 日志: 243 待传 / 240 成功 / 3 个瞬时失败
    (12.json / 0d.json / 15.json) ⇒ `_incremental_upload` 旧口径「任一失败整轮不写 state」
    + marker 残留「强制全量」⇒ state 停在 18:52, 之后每天把 240 个已确认桶重传一遍。

被测面:
  - `_incremental_upload(partial_state_advance=True)`: 部分失败时只前进「已 ETag 确认」的键,
    失败且本地已变的键从状态剔除(下轮必重传), 并清 marker;
  - 默认 False 的通道行为逐字不变(状态不写、marker 保留);
  - `_sync_nav_state_from_recovered`: journal 恢复确认的桶回写状态, 只认 sha256 与本地逐位一致;
  - 调用点守卫: 只 fund-nav 开 partial_state_advance。

零网络: `_upload_glob`/`_backup_overwritten_keys` 全 monkeypatch 成内存假传输, STATIC_DIR 指
tmp 树(§18 L48 零外发自测纪律)。§18 L51: 跑时刻由 R2_NOW_OVERRIDE 冻结(周四), 与真实日期无关。
"""
import ast
import hashlib
import json
from pathlib import Path

import pytest

import upload_r2 as ur  # noqa: E402  (conftest 已注入 scripts/)

STATE_NAME = ".r2_fund_nav_state.json"
FROZEN_NOW = "2026-11-26T21:10:00"     # 周四(避开周日强制全量, 结论与真实日期无关)
N_BUCKETS = 6


def _mk_nav_tree(tmp_path, monkeypatch, *, state="match", marker=None, changed=()):
    """铺 N_BUCKETS 个桶 + 状态; changed 里的桶内容改成新值(模拟 export 后增量)。"""
    static = tmp_path / "static-site"
    nav = static / "data" / "nav_bucket"
    nav.mkdir(parents=True)
    old, new = {}, {}
    for i in range(N_BUCKETS):
        name = f"{i:02x}.json"
        body = json.dumps({"bucket": name, "v": "old"})
        (nav / name).write_text(body, encoding="utf-8")
        old[name] = hashlib.md5(body.encode()).hexdigest()
        if name in changed:
            body = json.dumps({"bucket": name, "v": "new"})
            (nav / name).write_text(body, encoding="utf-8")
        new[name] = hashlib.md5(body.encode()).hexdigest()
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    state_path = tmp_path / "data" / STATE_NAME
    state_path.parent.mkdir(parents=True, exist_ok=True)
    files = ({k: {"size": (nav / k).stat().st_size, "md5": v} for k, v in old.items()}
             if state == "match" else
             {k: {"size": 1, "md5": "0" * 32} for k in old})
    state_path.write_text(json.dumps({"version": 1, "updated_at": "2026-11-27T18:52:53",
                                      "mode": "上次上传中断强制全量", "count": len(files),
                                      "files": files, "changed": []}), encoding="utf-8")
    marker_path = state_path.with_name(STATE_NAME.replace("_state.json", "_uploading.marker"))
    if marker is not None:
        marker_path.write_text(marker, encoding="utf-8")
    else:
        marker_path.unlink(missing_ok=True)
    return nav, state_path, marker_path


def _fake_bits(monkeypatch, fail=()):
    sent = []

    def _fake_backup(keys, _label, **kwargs):
        return 0, 0, 0, []

    def _fake_upload(local_dir, _patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, **kwargs):   # nav_bucket 是受保护键, 引擎会传 on_payload_confirmed
        local_dir = Path(local_dir)
        files = sorted(Path(f) for f in (only_files or []))
        ok, failed, keys = 0, [], []
        for f in files:
            rel = str(f.relative_to(local_dir))
            if rel in fail:
                failed.append(rel)
                continue
            ok += 1
            keys.append(f"{prefix}/{rel}")
            sent.append(rel)
            if on_success is not None:
                on_success(f, rel)
        return ok, len(files), failed, keys

    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    monkeypatch.setattr(ur, "_backup_overwritten_keys", _fake_backup)
    return sent


@pytest.fixture(autouse=True)
def _frozen_now(monkeypatch):
    monkeypatch.setenv("R2_NOW_OVERRIDE", FROZEN_NOW)


def _run(nav, *, partial):
    return ur._incremental_upload(nav, ["*.json"], "nav_bucket", STATE_NAME,
                                  checkpoint_every=500, label="fund-nav",
                                  partial_state_advance=partial)


def _load_state(p):
    return json.loads(p.read_text(encoding="utf-8"))


def test_partial_failure_advances_confirmed_and_clears_marker(tmp_path, monkeypatch, capsys):
    nav, sp, mp = _mk_nav_tree(tmp_path, monkeypatch, state="match",
                               marker="2026-11-27T18:52:00 pid=1",
                               changed=("00.json", "01.json", "02.json"))
    _fake_bits(monkeypatch, fail={"02.json"})
    with pytest.raises(SystemExit) as ei:
        _run(nav, partial=True)
    out = capsys.readouterr().out
    assert ei.value.code == 1
    assert "FAILED_FILES: 02.json" in out
    assert "部分失败但已前进状态" in out
    st = _load_state(sp)
    assert "02.json" not in st["files"], "本地已变且未确认的桶不得记新指纹(下轮必重传)"
    # 其余 5 个(2 个本轮确认 + 3 个内容未变)全部入账, 且 md5 与本地逐位一致
    assert st["count"] == 5
    for name in ("00.json", "01.json", "03.json", "04.json", "05.json"):
        local = hashlib.md5((nav / name).read_bytes()).hexdigest()
        assert st["files"][name]["md5"] == local
    assert "部分成功" in st["mode"]
    assert not mp.exists(), "已确认项均入账后 marker 应清掉(否则下轮又被强制全量)"


def test_next_run_only_retries_changed_failed_bucket(tmp_path, monkeypatch, capsys):
    """核心预期: 3 个改动/1 个失败之后, 下一轮待传只有那 1 个(不是 243 个重传)。"""
    nav, sp, _mp = _mk_nav_tree(tmp_path, monkeypatch,
                                changed=("00.json", "01.json", "02.json"))
    _fake_bits(monkeypatch, fail={"02.json"})
    with pytest.raises(SystemExit):
        _run(nav, partial=True)
    capsys.readouterr()

    _fake_bits(monkeypatch)   # 本轮无失败
    ok, total, failed, _keys = _run(nav, partial=True)
    out = capsys.readouterr().out
    assert (ok, total, failed) == (1, 1, []), out
    assert "本次待传 1/" in out
    st = _load_state(sp)
    assert st["count"] == N_BUCKETS
    assert st["files"]["02.json"]["md5"] == hashlib.md5((nav / "02.json").read_bytes()).hexdigest()


def test_all_failed_keeps_old_state_and_marker(tmp_path, monkeypatch, capsys):
    """全灭保护: 状态全旧 + 全部失败 ⇒ 不许写空 state(会把下轮推向 export-guard L3)。"""
    nav, sp, mp = _mk_nav_tree(tmp_path, monkeypatch, state="stale",
                               marker="2026-11-27T18:52:00 pid=1")
    before = sp.read_bytes()
    _fake_bits(monkeypatch, fail={f"{i:02x}.json" for i in range(N_BUCKETS)})
    with pytest.raises(SystemExit):
        _run(nav, partial=True)
    err = capsys.readouterr().err
    assert "无任何已确认项可入账" in err
    assert sp.read_bytes() == before
    assert mp.exists()


def test_state_write_failure_keeps_old_state_and_marker(tmp_path, monkeypatch, capsys):
    """回退路径: 部分状态落盘失败 ⇒ 旧 state + marker 保持(下轮全量), 不谎报已入账。"""
    nav, sp, mp = _mk_nav_tree(tmp_path, monkeypatch, state="match",
                               marker="2026-11-27T18:52:00 pid=1",
                               changed=("00.json", "01.json"))
    before = sp.read_bytes()
    _fake_bits(monkeypatch, fail={"01.json"})
    data_dir = sp.parent
    data_dir.chmod(0o500)   # 目录不可写 ⇒ _save_state 的 tmp 文件创建失败(OSError)
    try:
        with pytest.raises(SystemExit):
            _run(nav, partial=True)
    finally:
        data_dir.chmod(0o700)
    err = capsys.readouterr().err
    assert "部分状态落盘失败" in err
    assert sp.read_bytes() == before
    assert mp.exists()


def test_default_channel_unchanged_on_failure(tmp_path, monkeypatch):
    """默认 partial_state_advance=False: 状态不写、marker 保留(原有通道契约逐字不变)。"""
    nav, sp, mp = _mk_nav_tree(tmp_path, monkeypatch, state="match",
                               marker="2026-11-27T18:52:00 pid=1",
                               changed=("00.json",))
    before = sp.read_bytes()
    _fake_bits(monkeypatch, fail={"00.json"})
    with pytest.raises(SystemExit):
        _run(nav, partial=False)
    assert sp.read_bytes() == before, "未开 partial_state_advance 的通道失败时不许写状态"
    assert mp.exists(), "未开开关的通道失败时必须保留 marker(下轮 fail-closed)"


def test_sync_recovered_only_when_sha_matches_local(tmp_path, monkeypatch, capsys):
    nav, sp, _mp = _mk_nav_tree(tmp_path, monkeypatch, state="match",
                                changed=("00.json", "01.json"))
    # 恢复的两个键: 00 的 sha256 == 本地(合法); 01 的 sha256 是恢复时旧字节, 本地已变(跳过)
    sha00 = hashlib.sha256((nav / "00.json").read_bytes()).hexdigest()
    sha01_old = hashlib.sha256(b"stale-bytes").hexdigest()
    n = ur._sync_nav_state_from_recovered([("nav_bucket/00.json", sha00),
                                           ("nav_bucket/01.json", sha01_old),
                                           ("data/other.json", sha00)])
    out = capsys.readouterr().out
    assert n == 1, out
    assert "跳过同步" in out
    st = _load_state(sp)
    assert st["files"]["00.json"]["md5"] == hashlib.md5((nav / "00.json").read_bytes()).hexdigest()
    assert st["reconcile_source"] == "recover-protected" and st.get("reconciled_at")
    assert st["count"] == N_BUCKETS


def test_sync_does_not_create_state_file_or_touch_corrupt(tmp_path, monkeypatch):
    nav, sp, _mp = _mk_nav_tree(tmp_path, monkeypatch)
    sha = hashlib.sha256((nav / "00.json").read_bytes()).hexdigest()
    sp.unlink()
    assert ur._sync_nav_state_from_recovered([("nav_bucket/00.json", sha)]) == 0
    assert not sp.exists(), "状态文件缺失时不许新建(防绕过 export-guard L3 无状态全量拦截)"
    sp.write_text("{broken", encoding="utf-8")
    assert ur._sync_nav_state_from_recovered([("nav_bucket/00.json", sha)]) == 0
    assert sp.read_text(encoding="utf-8") == "{broken", "损坏状态不得被覆盖成半份账目"


def test_cmd_upload_fund_nav_passes_partial_state_advance(tmp_path, monkeypatch):
    """生产入口接线: cmd_upload_fund_nav 调引擎时必须真的把开关传下去(光有常量不算)。"""
    static = tmp_path / "static-site"
    nav = static / "data" / "nav_bucket"
    nav.mkdir(parents=True)
    (nav / "00.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    captured = {}

    def _fake_engine(local_dir, patterns, prefix, state_name, **kw):
        captured.update(kw)
        return 1, 1, [], []

    monkeypatch.setattr(ur, "_incremental_upload", _fake_engine)
    ur.cmd_upload_fund_nav()
    assert captured.get("partial_state_advance") is True
    assert captured.get("checkpoint_every") == 500


def test_only_fund_nav_enables_partial_state_advance():
    """调用点守卫: 只有 upload-fund-nav 开 partial_state_advance=True, 其余通道默认不变。"""
    src = Path(ur.__file__).read_text(encoding="utf-8")
    calls = {}
    for fn in ast.parse(src).body:
        if isinstance(fn, ast.FunctionDef):
            calls[fn.name] = [{k.arg: k.value for k in node.keywords}
                              for node in ast.walk(fn)
                              if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                              and node.func.id == "_incremental_upload"]
    enabled = {name for name, entries in calls.items() for kw in entries
               if isinstance(kw.get("partial_state_advance"), ast.Constant)
               and kw["partial_state_advance"].value is True}
    assert enabled == {"cmd_upload_fund_nav"}, enabled
    assert len(calls["cmd_upload_fund_nav"]) == 1