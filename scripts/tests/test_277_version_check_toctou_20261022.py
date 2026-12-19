# -*- coding: utf-8 -*-
"""#277 §24⑤ 版本一致性校验 TOCTOU 竞态加固的回归测试(2026-10-22)。

背景(实测): `deploy_20261022_0042.log:729-733` 唯一一次 FAIL —— 校验3 先按 HEAD 读源重建(min 用旧源
`0f658507/e44dbcbe`), 之后才读磁盘 min(main-merge 第 10 步 ssh 云上 `git pull` 已换成新值
`22306377/87dbf668`)⇒ 误报「min 与 HEAD 源重建不一致」, 部署段1 终止。10-01~10-22 共 121 轮跑到该校验,
120 PASS / 1 FAIL(= 并发 pull 与校验窗口重叠)。

修法 B1(校验窗口自洽): 只取一次 `git rev-parse HEAD` 并把该 sha 固定用于全部读源; 重建**前**快照 8 个
min 文件 md5(重建后不再读磁盘); 重建+比对后复验 HEAD; HEAD 变了只重试一次(重新固定 sha、重新快照、
重新重建), 仍变才 FAIL 且消息写明「校验期间 HEAD 变化」, 不报误导性的「min 过期/工作区源脏」。

覆盖(证据用例 1-5, 任务书口径):
  1 正常态(真实 git 仓库、干净 HEAD) ⇒ PASS, 输出含 `head=` / `min_snapshot=`
  2 竞态模拟(桩: HEAD A→重建后 B→重试 B 稳定) ⇒ PASS 且**只重试 1 次**(rev-parse 恰好 3 次)
  3 持续变化(A→B→C) ⇒ FAIL, 消息含「校验期间 HEAD 变化」, **不含**「min 过期」
  4 真脏工作区(源脏 + min 由脏源生成) ⇒ 仍 FAIL(原语义), 消息含「工作区源脏」
  5 min 真过期(干净源 + 旧 min) ⇒ FAIL(防误判回归)
  5b 源在 / min 缺 ⇒ FAIL(改动面快照取值的 None 分支)
  6 重建失败空转守卫(#400 A1, 2026-12-19): 源在而重建缺 JS 对(= 12-18 CI 空转形态)⇒ FAIL 不再 skip
  7 缺源即绿守卫(#371 同族): 源缺失于工作区且不可重建 ⇒ FAIL
  + 真实并发 pull 模拟(重建过程中真提交新 HEAD 且 min 同步更新) ⇒ 重试后 PASS
  M2 快照时机钉住: 重建窗口内 min 被换新(HEAD 不动)⇒ 必须按**重建前**快照判定(PASS, 追溯行给旧 hash);
     把快照移到重建之后 ⇒ 本用例红(reviewer 变异证据盲区)
  M4 固定 sha 钉住: 读源收到的 head 必须 == 首次 `git rev-parse HEAD` 值;
     重建忽略固定 sha(head=None)⇒ 本用例红(reviewer 变异证据盲区)

边界声明(§10.8 七轴之「外部依赖/压缩器」): 本文件**不测**真实 terser/rcssmin 压缩路径——那属外部工具,
由 `test_261_build_min_deps.py`(CSS 真压缩 + 映射一致性)与 CI ③b 步(联网真实重建, #400 起含
terser 前置硬检查 + 版本钉)覆盖; 这里把 `build_min._minify_css_content` 与 `_minify_js_content`
都换成确定性桩(`b"MIN:" + 源字节` / `(b"MINJS:" + 源字节, None)`), 焦点收敛到「读源 sha 固定 +
快照时机 + HEAD 复验/重试 + 不可校验即 FAIL」这些纯本仓逻辑, 无网络/无 npx。
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

import build_min
import check_version_consistency as cvc

_GIT_ID = ("-c", "user.email=t@example.com", "-c", "user.name=tester")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=60)


def _fake_css_min(content: bytes) -> bytes:
    """确定性 CSS 压缩桩(替掉外部 rcssmin; 只要求「同源 ⇒ 同产物」)。"""
    return b"MIN:" + content


def _fake_js_min(content: bytes, src_name: str):
    """确定性 JS 压缩桩(替掉外部 npx terser; #400 起夹具覆盖全部 8 对, JS 对不再「缺源 skip」)。"""
    return b"MINJS:" + content, None


@pytest.fixture()
def repo_site(tmp_path, monkeypatch):
    """临时 git 仓库 + static-site/ 目录(**8 对配对全量**, 与生产一致; #400 A1 后不可再有「缺源 skip」)。

    同时清掉 GIT_REPO 环境变量(conftest 会 setdefault 成 .env 垫片目录), 否则 `_git_repo_of` 会解析到
    真实仓库而不是本测试的临时仓库。JS/CSS 压缩均换确定性桩(见 docstring 边界声明), 无网络/无 npx。
    """
    monkeypatch.delenv("GIT_REPO", raising=False)
    monkeypatch.setattr(build_min, "_minify_css_content", _fake_css_min)
    monkeypatch.setattr(build_min, "_minify_js_content", _fake_js_min)
    repo = tmp_path / "repo"
    site = repo / "static-site"
    site.mkdir(parents=True)
    for src, dst in cvc.MIN_PAIRS:
        prefix = b"MINJS:" if src.endswith(".js") else b"MIN:"
        content = f"/* {src} */ var x_{src.replace('.', '_')} = 1;\n".encode("utf-8")
        (site / src).write_bytes(content)
        (site / dst).write_bytes(prefix + content)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, *_GIT_ID, "commit", "-q", "-m", "base")
    return repo, site


def test_case1_normal_clean_head_pass(repo_site):
    """证据用例 1: 正常态(干净 HEAD、min 正确)⇒ PASS, 且输出带 head=/min_snapshot= 可追溯行。"""
    _repo, site = repo_site
    ok, det = cvc.check3(site)
    assert ok, f"干净仓库应 PASS: {det}"
    assert "head=" in det, f"缺可追溯 head= 行: {det}"
    assert "min_snapshot=" in det, f"缺可追溯 min_snapshot= 行: {det}"
    assert "校验期间 HEAD 变化" not in det


def test_case2_race_simulated_retry_once_pass(repo_site, monkeypatch):
    """证据用例 2: 桩级竞态 —— HEAD A→B, 重试稳定在 B ⇒ PASS, 且只重试 1 次(rev-parse 恰好 3 次)。

    A 的"重建"故意返回错误内容(模拟旧 HEAD 产物), B 的重建返回正确内容 ⇒ 断言最终采用的是重试结果,
    而不是"第一次碰巧也 PASS"。
    """
    _repo, site = repo_site
    sha_a, sha_b = "a" * 40, "b" * 40
    calls: list[str] = []

    def fake_head_sha(_repo):
        seq = [sha_a, sha_b, sha_b]          # 开头 / 复验 / 重试后复验
        val = seq[len(calls)] if len(calls) < len(seq) else sha_b
        calls.append(val)
        return val

    correct = (site / "style.min.css").read_bytes()

    def fake_rebuild(site_dir, _repo, head):
        # 全量 8 对重建(#400 A1 后部分字典会被判 FAIL, 桩必须给齐其余 7 对正确产物)
        out = {}
        for src, dst in cvc.MIN_PAIRS:
            prefix = b"MINJS:" if src.endswith(".js") else b"MIN:"
            out["static-site/" + dst] = prefix + (site_dir / src).read_bytes()
        if head == sha_a:
            out["static-site/style.min.css"] = b"BUILT-FROM-OLD-HEAD"
        else:
            out["static-site/style.min.css"] = correct
        return out

    monkeypatch.setattr(cvc, "_git_head_sha", fake_head_sha)
    monkeypatch.setattr(cvc, "_rebuild_from_head", fake_rebuild)

    ok, det = cvc.check3(site)
    assert ok, f"HEAD 变化后重试应 PASS: {det}"
    assert len(calls) == 3, f"应只重试 1 次(rev-parse 3 次), 实际 {len(calls)} 次: {calls}"
    assert "已重新固定 sha 重试 1 次" in det, f"缺重试提示: {det}"
    assert sha_b[:12] in det, f"追溯行未指向重试后的 sha: {det}"


def test_case5b_min_file_missing_still_fail(repo_site):
    """改动面边界: 「源在、min 文件缺失」分支仍 FAIL(该分支改从快照取 md5, 语义不得变松)。"""
    _repo, site = repo_site
    (site / "style.min.css").unlink()
    ok, det = cvc.check3(site)
    assert not ok, f"缺 min 版应 FAIL: {det}"
    assert "缺 min 版" in det, f"消息应指出缺 min 版: {det}"


def test_case3_head_keeps_moving_fail_with_head_change_message(repo_site, monkeypatch):
    """证据用例 3: 三次 HEAD 各不相同 ⇒ FAIL, 消息写明「校验期间 HEAD 变化」, 且不报「min 过期」。"""
    _repo, site = repo_site
    seq = ["a" * 40, "b" * 40, "c" * 40]
    calls: list[int] = []

    def fake_head_sha(_repo):
        val = seq[min(len(calls), len(seq) - 1)]
        calls.append(len(calls))
        return val

    monkeypatch.setattr(cvc, "_git_head_sha", fake_head_sha)

    ok, det = cvc.check3(site)
    assert not ok, f"HEAD 持续变化应 FAIL: {det}"
    assert "校验期间 HEAD 变化" in det, f"消息未写明 HEAD 变化: {det}"
    assert "疑似并发 git pull" in det, f"消息未给出并发 pull 线索: {det}"
    assert "min 过期" not in det, f"不许再输出误导性的 min 过期: {det}"
    assert "工作区源脏" not in det, f"不许输出误导性的工作区源脏: {det}"
    assert len(calls) == 3, f"只应重试 1 次(rev-parse 3 次), 实际 {len(calls)} 次"


def test_case4_dirty_worktree_still_fail(repo_site):
    """证据用例 4: 真脏工作区(源与 HEAD blob 不同, min 由脏源生成)⇒ 仍 FAIL(原语义不变)。"""
    _repo, site = repo_site
    (site / "style.css").write_text(".a { color: blue; }\n", encoding="utf-8")          # 脏源(未 commit)
    (site / "style.min.css").write_text("MIN:.a { color: blue; }\n", encoding="utf-8")  # min 由脏源生成
    ok, det = cvc.check3(site)
    assert not ok, f"脏工作区应 FAIL: {det}"
    assert "工作区源脏" in det, f"消息应指出工作区源脏: {det}"
    assert "style.min.css" in det


def test_case5_stale_min_still_fail(repo_site):
    """证据用例 5: 干净源 + 旧 min ⇒ FAIL(防「修 TOCTOU 把真检查改松」的回归)。"""
    _repo, site = repo_site
    (site / "style.min.css").write_text("MIN:stale\n", encoding="utf-8")
    ok, det = cvc.check3(site)
    assert not ok, f"min 过期应 FAIL: {det}"
    assert "min 内容与 git HEAD 源重建不一致" in det, f"消息应指出内容不一致: {det}"


def test_case6_rebuild_js_missing_fails_not_skip(repo_site, monkeypatch):
    """证据用例 6(#400 A1, 2026-12-19): 重建结果缺 JS 对 ⇒ FAIL 不再静默 skip。

    复刻 12-18 CI 空转形态: 源都在、min 都在, 但重建产物缺全部 JS 对(= CI 上 terser 失败被
    build_min 安全网 `continue` 吞掉、不进返回 dict)。旧语义 `rebuilt_key not in rebuilt → skip`
    ⇒ 全 PASS 空转绿; #400 A1 起必须 FAIL 且消息指出「重建失败」+ 具体 min 文件名。
    """
    _repo, site = repo_site

    def css_only_rebuild(site_dir, _repo, head):
        out = {}
        for src, dst in cvc.MIN_PAIRS:
            if src.endswith(".css"):           # 只有 CSS 重建成功; 全部 JS「terser 失败」不进 dict
                out["static-site/" + dst] = b"MIN:" + (site_dir / src).read_bytes()
        return out

    monkeypatch.setattr(cvc, "_rebuild_from_head", css_only_rebuild)
    ok, det = cvc.check3(site)
    assert not ok, f"JS 重建失败必须 FAIL(不再空转绿): {det}"
    assert "无法校验(重建失败" in det, f"消息应指出重建失败: {det}"
    for dst in ("common.min.js", "app.min.js", "lab.min.js"):
        assert dst in det, f"消息应列出失败的具体 min 文件: {dst}\n{det}"
    # CSS 两对照常完成比对(不全盘 FAIL, 消息可定位到「只有 JS 重建失败」)
    assert "无法校验(源缺失" not in det, f"源都在, 不应误报源缺失: {det}"


def test_case7_src_unrecoverable_fails_not_skip(repo_site, monkeypatch):
    """证据用例 7(#371 同族「缺源即绿」): 源缺失于工作区且不可重建 ⇒ FAIL。

    #371(2026-11-04)登记「③b check_version 缺源即绿」; #400 A1 同步根治: 校验器语境下
    拿不到重建产物只能是工具失败或源真缺, 一律红。
    """
    _repo, site = repo_site
    (site / "common.js").unlink()              # 工作区源删掉
    real_rebuild = cvc._rebuild_from_head

    def drop_common(site_dir, repo_arg, head):
        out = real_rebuild(site_dir, repo_arg, head)
        out.pop("static-site/common.min.js")   # 且 HEAD 重建也拿不到(模拟新源未建/未 commit 到底)
        return out

    monkeypatch.setattr(cvc, "_rebuild_from_head", drop_common)
    ok, det = cvc.check3(site)
    assert not ok, f"不可校验(缺源且不可重建)应 FAIL: {det}"
    assert "无法校验(源缺失于工作区" in det, f"消息应指出源缺失: {det}"
    assert "common.min.js" in det


def test_m2_snapshot_must_be_taken_before_rebuild(repo_site, monkeypatch):
    """M2 变异盲区钉住: 快照必须在**重建之前**。

    场景: 重建窗口内 min 文件被并发方换新(HEAD 不动, 隔离"快照时机"这一个变量)。
    - 正确实现(重建前快照): 比对基准 = 窗口开始时的旧 min, 与按旧 sha 重建的产物一致 ⇒ PASS,
      追溯行给的是**旧** hash;
    - 错误实现(快照挪到重建之后): 比对基准 = 被换新的 min ≠ 旧 sha 重建产物 ⇒ FAIL。
    故本用例断言 PASS + 追溯行含旧 hash、不含新 hash;把 `_snapshot_min_md5` 挪到重建之后本用例必红。
    """
    _repo, site = repo_site
    old_bytes = (site / "style.min.css").read_bytes()
    old_md5 = hashlib.md5(old_bytes).hexdigest()
    new_bytes = b"MIN:changed-mid-window\n"
    new_md5 = hashlib.md5(new_bytes).hexdigest()
    assert old_md5 != new_md5
    real_rebuild = cvc._rebuild_from_head

    def racing_rebuild(site_dir, repo_arg, head):
        out = real_rebuild(site_dir, repo_arg, head)      # 先按固定 sha 重建(产物 = 旧 min)
        (site / "style.min.css").write_bytes(new_bytes)   # 重建窗口内被换新
        return out

    monkeypatch.setattr(cvc, "_rebuild_from_head", racing_rebuild)
    ok, det = cvc.check3(site)
    assert ok, f"快照应取重建前的旧 min(换新发生在窗口内, 不应参与本次判定): {det}"
    assert f"style.min.css={old_md5[:8]}" in det, f"追溯行应给重建前快照的旧 hash: {det}"
    assert f"style.min.css={new_md5[:8]}" not in det, f"追溯行混进了窗口内换新的 hash(说明快照在重建之后): {det}"


def test_m4_rebuild_must_use_fixed_head_sha(repo_site, monkeypatch):
    """M4 变异盲区钉住: 读源必须用**固定的 head sha**。

    桩掉 `build_min._read_source` 记录收到的 head 参数: 全部必须 == 首次 `git rev-parse HEAD`。
    若重建忽略固定 sha(传 head=None / 退回"每次读 HEAD")⇒ 收到 None 或别的值 ⇒ 本用例必红。
    """
    repo, site = repo_site
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=60,
    ).stdout.strip()
    assert len(head) == 40, f"取 HEAD sha 失败: {head!r}"

    real_read = build_min._read_source
    seen: list[str | None] = []

    def spy(src_rel, base=build_min.BASE, repo=None, head=None):
        seen.append(head)
        return real_read(src_rel, base=base, repo=repo, head=head)

    monkeypatch.setattr(build_min, "_read_source", spy)
    ok, det = cvc.check3(site)
    assert ok, f"正常态应 PASS: {det}"
    assert seen, "重建阶段没有发生任何读源(测试未覆盖到目标路径)"
    assert all(h == head for h in seen), f"读源未使用固定 sha, 收到的 head: {sorted({str(h) for h in seen})}"
    assert head[:12] in det, f"追溯行应给出固定 sha: {det}"


def test_real_head_advance_during_rebuild_retries_and_passes(repo_site, monkeypatch):
    """真并发 pull 复刻: 重建过程中真提交新 HEAD(源+min 一起变)⇒ 重试一次后 PASS。

    与用例 2 的区别: 不打桩 rev-parse/重建,**真**在里程中途推进 git HEAD(等价 main-merge 第 10 步
    ssh 云上 `git pull` Fast-forward), 验证「重新固定 sha + 重新快照」真的消除了旧源/新 min 错位误报。
    """
    repo, site = repo_site
    real_rebuild = cvc._rebuild_from_head
    state = {"done": False}

    def racing_rebuild(site_dir, repo_arg, head):
        out = real_rebuild(site_dir, repo_arg, head)
        if not state["done"]:
            state["done"] = True
            # 并发 pull 落地: 新 commit 里源与 min 同步换新
            (site / "style.css").write_text(".a { color: green; }\n", encoding="utf-8")
            (site / "style.min.css").write_text("MIN:.a { color: green; }\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, *_GIT_ID, "commit", "-q", "-m", "pull: fast-forward")
        return out

    monkeypatch.setattr(cvc, "_rebuild_from_head", racing_rebuild)
    ok, det = cvc.check3(site)
    assert ok, f"并发 pull 落在窗口内应重试后 PASS(不得误报 min 过期): {det}"
    assert "已重新固定 sha 重试 1 次" in det, f"缺重试提示: {det}"