# -*- coding: utf-8 -*-
"""#253 G16(2026-12-03): trade-sim / trade-sim-json 两通道开「marker 残留→按进度续传」。

被测面
  1. `scripts/upload_r2.py::cmd_upload_trade_sim` / `cmd_upload_trade_sim_json` 两处调用点
     确实传了 `checkpoint_every=5` + `resume_on_stale_marker=True`(AST 机检, 防只改注释)。
  2. 引擎 `_incremental_upload` 的 marker + 进度两分支在 trade-sim 标签下:
     - 进度存在(指纹一致) ⇒ 只补未确认文件, 日志点名「按进度续传」;
     - 进度缺失 ⇒ fail-closed 全量(与改前一致, 不许静默跳过);
     - 周日 23:30(非白天禁窗) ⇒ 仍强制全量(每周全量校验, 设计保留)。

依据(任务书 + 调研 §3 G16)
  - 现状: 103 个 trade_sim html 共 ~196MB; 一轮被看门狗 kill 后 marker 残留 ⇒ 下一轮
    无条件全量 204.8MB, 与周日 full 叠加成循环风险。`resume_on_stale_marker` 只给
    data-large/turnover 开过, 两 trade-sim 通道未开(`cmd_upload_trade_sim` 调用点)。
  - 改法: 两通道开 resume_on_stale_marker=True + checkpoint_every=5(与 data-large 同款)。

零网络/零 R2 写: `_upload_glob` / `_backup_overwritten_keys` 全部 monkeypatch 成内存假传输,
STATIC_DIR 指到 tmp_path; 另阻断 http.client.connect 兜底(§18 L48/L50 自测零外发)。
§18 L51: 跑时刻由 `R2_NOW_OVERRIDE` 冻结, 不依赖真实星期。

跑法: .venv/bin/python -m pytest -q scripts/tests/test_253_g16_tradesim_resume_20261203.py
"""
import ast
import hashlib
import json
from pathlib import Path

import pytest

import upload_r2 as ur  # noqa: E402  (conftest 已注入 scripts/ 与仓库根路径)

N_FILES = 20
CKPT_EVERY = 5
PREFIX = "trade_sim"
STATE_NAME = ".r2_test_g16_html_state.json"      # 测试私有名(不碰生产 .r2_*_state.json)
FROZEN_NOW = "2026-12-02T21:31:00"               # 周三(避开周日/夜间 full 延后分支)
SUNDAY_NIGHT = "2026-11-01T23:30:00"             # 周日 23:30(禁窗 8:00-23:00 之外, full 放行)
UPLOAD_R2 = Path(__file__).resolve().parents[1] / "upload_r2.py"


def _paths(tmp_path):
    sd = tmp_path / "data"
    stem = STATE_NAME.replace("_state.json", "")
    return {
        "state": sd / STATE_NAME,
        "marker": sd / f"{stem}_uploading.marker",
        "ckpt": sd / f"{stem}_ckpt.json",
    }


def _mk_tree(tmp_path, monkeypatch, *, state="stale", marker=None, ckpt=None):
    """铺 N_FILES 个 html + 状态 + (可选)残留 marker / 进度文件。"""
    static = tmp_path / "static-site"
    local = static
    local.mkdir(parents=True)
    real = {}
    for i in range(N_FILES):
        p = local / f"trade_sim_ts{i:02d}.html"
        p.write_text("<html>" + ("x" * (100 + i)) + "</html>", encoding="utf-8")
        real[p.name] = hashlib.md5(p.read_bytes()).hexdigest()
    files = {k: (v if state == "match" else "0" * 32) for k, v in real.items()}
    files = {k: {"size": (local / k).stat().st_size, "md5": v} for k, v in files.items()}
    monkeypatch.setattr(ur, "STATIC_DIR", static)
    ps = _paths(tmp_path)
    ps["state"].parent.mkdir(parents=True, exist_ok=True)
    ps["state"].write_text(json.dumps({"version": 1, "updated_at": "x", "mode": "增量",
                                       "count": len(files), "files": files, "changed": []}),
                           encoding="utf-8")
    if marker is not None:
        ps["marker"].write_text(marker, encoding="utf-8")
    if isinstance(ckpt, int):
        done = {f"trade_sim_ts{i:02d}.html": real[f"trade_sim_ts{i:02d}.html"]
                for i in range(ckpt)}
        ps["ckpt"].write_text(json.dumps({"version": 1, "updated_at": "x",
                                          "count": len(done), "files": done},
                                         ensure_ascii=False, sort_keys=True), encoding="utf-8")
    elif isinstance(ckpt, str):
        ps["ckpt"].write_text(ckpt, encoding="utf-8")
    return local, ps, real


def _fake_bits(monkeypatch):
    """内存假传输: 返回 (发出的 rel 清单, 发出字节数)。"""
    sent = []
    sent_bytes = [0]

    def _fake_backup(_keys, _label, **kwargs):
        return 0, 0, 0, []

    def _fake_upload(local_dir, _patterns, prefix, only_files=None, on_success=None,
                     verify_etag=False, unverified_out=None):
        local_dir = Path(local_dir)
        files = sorted(Path(f) for f in (only_files or []))
        ok, failed, keys = 0, [], []
        for f in files:
            rel = str(f.relative_to(local_dir))
            ok += 1
            keys.append(f"{prefix}/{rel}")
            sent.append(rel)
            sent_bytes[0] += f.stat().st_size
            if on_success is not None:
                on_success(f, rel)
        return ok, len(files), failed, keys

    monkeypatch.setattr(ur, "_upload_glob", _fake_upload)
    monkeypatch.setattr(ur, "_backup_overwritten_keys", _fake_backup)
    return sent, sent_bytes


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


def _run(local):
    """按 trade-sim 通道的实际调用口径跑引擎。"""
    return ur._incremental_upload(local, ["trade_sim_*.html"], PREFIX, STATE_NAME,
                                  label="trade-sim", checkpoint_every=CKPT_EVERY,
                                  resume_on_stale_marker=True)


# ---------------- C0: 两处调用点真开开关(AST 机检, 防只写注释) ----------------
@pytest.mark.parametrize("fn_name", ["cmd_upload_trade_sim", "cmd_upload_trade_sim_json"])
def test_call_sites_enable_resume_and_checkpoint(fn_name):
    tree = ast.parse(UPLOAD_R2.read_text(encoding="utf-8"))
    fn = next(n for n in tree.body
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn_name)
    calls = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call)
             and ((isinstance(n.func, ast.Name) and n.func.id == "_incremental_upload")
                  or (isinstance(n.func, ast.Attribute) and n.func.attr == "_incremental_upload"))]
    assert calls, f"{fn_name} 未调用 _incremental_upload"
    kwargs = {kw.arg: kw.value for call in calls for kw in call.keywords if kw.arg}
    assert isinstance(kwargs.get("checkpoint_every"), ast.Constant) and \
        kwargs["checkpoint_every"].value == CKPT_EVERY, f"{fn_name} 缺 checkpoint_every=5"
    assert isinstance(kwargs.get("resume_on_stale_marker"), ast.Constant) and \
        kwargs["resume_on_stale_marker"].value is True, f"{fn_name} 缺 resume_on_stale_marker=True"


# ---------------- A: marker 残留 + 进度 15/20 ⇒ 只补 5 个 ----------------
def test_a_stale_marker_with_progress_resumes_only_unconfirmed(tmp_path, monkeypatch, capsys):
    local, ps, _real = _mk_tree(tmp_path, monkeypatch, state="stale",
                                marker="2026-12-01T21:31:00 pid=999999", ckpt=15)
    sent, sent_bytes = _fake_bits(monkeypatch)
    ok, total, failed, _keys = _run(local)
    out = capsys.readouterr().out

    assert (ok, total, failed) == (5, 5, [])
    assert len(sent) == 5
    assert "有可用进度 15 个 → 按进度续传(只补未完成)" in out
    assert "模式=上次中断按进度续传" in out
    assert "强制全量重传" not in out
    assert "↩ 断点续传: checkpoint 命中 15 个已上传(跳过), 本次实传 5 个" in out
    full_bytes = sum(p.stat().st_size for p in local.glob("trade_sim_*.html"))
    assert sent_bytes[0] < full_bytes * 0.30, "续传字节必须 < 全量 30%(验收口径)"
    assert ps["marker"].exists() is False and ps["ckpt"].exists() is False


# ---------------- B: marker 残留 + 无进度 ⇒ fail-closed 全量 ----------------
def test_b_stale_marker_without_progress_full_reupload(tmp_path, monkeypatch, capsys):
    local, ps, _real = _mk_tree(tmp_path, monkeypatch, state="stale",
                                marker="2026-12-01T21:31:00 pid=999999", ckpt=None)
    sent, _sent_bytes = _fake_bits(monkeypatch)
    ok, total, failed, _keys = _run(local)
    out = capsys.readouterr().out

    assert (ok, total, failed) == (N_FILES, N_FILES, [])
    assert len(sent) == N_FILES
    assert "无可用进度" in out and "强制全量重传(fail-closed)" in out
    assert "模式=上次上传中断强制全量" in out
    assert "按进度续传" not in out
    assert ps["marker"].exists() is False


# ---------------- C: 进度文件损坏 ⇒ 当无进度全量(fail-closed 不静默续传) ----------------
def test_c_corrupt_progress_treated_as_missing(tmp_path, monkeypatch, capsys):
    local, _ps, _real = _mk_tree(tmp_path, monkeypatch, state="stale",
                                 marker="2026-12-01T21:31:00 pid=999999", ckpt="{not json")
    sent, _sent_bytes = _fake_bits(monkeypatch)
    ok, total, failed, _keys = _run(local)
    out = capsys.readouterr().out

    assert (ok, total, failed) == (N_FILES, N_FILES, [])
    assert len(sent) == N_FILES
    assert "进度文件损坏/不可读" in out and "强制全量重传(fail-closed)" in out


# ---------------- D: 周日夜间(禁窗外)仍强制全量(每周全量校验保留) ----------------
def test_d_sunday_night_still_full_despite_complete_progress(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("R2_NOW_OVERRIDE", SUNDAY_NIGHT)
    local, ps, _real = _mk_tree(tmp_path, monkeypatch, state="match",
                                marker="2026-11-01T20:00:00 pid=999999", ckpt=N_FILES)
    sent, _sent_bytes = _fake_bits(monkeypatch)
    ok, total, failed, _keys = _run(local)
    out = capsys.readouterr().out

    assert (ok, total, failed) == (N_FILES, N_FILES, [])
    assert len(sent) == N_FILES
    assert "但今天是周日 → 仍强制全量" in out
    assert "模式=周日强制全量(残留进度不续传)" in out
    assert "按进度续传" not in out
    assert ps["marker"].exists() is False and ps["ckpt"].exists() is False


# ---------------- E: 灰度判别力关(关开关 ⇒ 同场景回全量) ----------------
def test_e_discriminating_power_switch_off(tmp_path, monkeypatch, capsys):
    local, _ps, _real = _mk_tree(tmp_path, monkeypatch, state="stale",
                                 marker="2026-12-01T21:31:00 pid=999999", ckpt=15)
    sent, _sent_bytes = _fake_bits(monkeypatch)
    ok, total, _failed, _keys = ur._incremental_upload(
        local, ["trade_sim_*.html"], PREFIX, STATE_NAME, label="trade-sim",
        checkpoint_every=0, resume_on_stale_marker=False)
    out = capsys.readouterr().out
    assert (ok, total) == (N_FILES, N_FILES), "关掉开关时 marker 残留仍应全量(fail-closed 老路径)"
    assert len(sent) == N_FILES
    assert "按进度续传" not in out