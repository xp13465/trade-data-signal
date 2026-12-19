# -*- coding: utf-8 -*-
"""#400 gap-fix 治本三件 + #398 polish 两件 回归守卫(2026-12-19)。

五项(每项「依据+预期+证据用例」三件见 docs/ops/gapfix-root-impl-20261219.md):
  ① ci.yml ③b 校验3 转正 FAIL 阻断 + A1 返工修空转根因(2026-12-19 同批):
     初版依据「12-18 校验3 在 CI 实际 FAIL 被 c-o-e 吞掉」被 reviewer 实测推翻 —— 死锁期 4 merge
     + 最新 main 共 5 run 的 ③b step 全 success 且仅 7~13s(本地真重建 8 对需 ~2.5min), 即 CI 上
     terser 重建根本没发生, 是**空转绿**(build_min 安全网「terser 失败 skip 不进 dict」+ 校验器旧
     「rebuilt 缺键→保守不 FAIL」), 12-18 形态(app.js 新源带旧 app.min.js)在 CI 端被放行。
     A1 返工三件: a) 校验器语境重建失败/缺源一律 FAIL(check_version_consistency.py, 行为级守卫在
     test_277 case6/7); b) ③b 前置 `npx --yes terser@<ver> --version` 硬检查; c) BUILD_MIN_TERSER_SPEC
     版本钉 terser@5.51.4(本地实测该版本重建 8 对与已提交 min 逐位一致)。
     守卫: ③b 步骤块内不得再有 continue-on-error 键, 步骤名标 FAIL 阻断; 前置 terser 硬检查在位;
     版本钉经 BUILD_MIN_TERSER_SPEC 且本地默认(不设 env)仍是裸 "terser"。
  ② deploy.sh 停摆告警 dedup 密度: 12-18 停摆 6 小时, 16:52 首报后被 6h(21600) 窗压制,
     后续 15 轮失败零提醒。改 7200(2h) ⇒ 持续停摆每 ~2h 一条直至恢复。
     守卫: deploy.sh 窗口值=7200 + 告警 checker 登记表 #46 同步 7200 +
     notify.check_dedup 语义打桩验证(2h 内抑制 / 2h~6h 前的重发——旧 21600 窗下同点被压制,
     证明改动真改变行为)。零外发: 只调 check_dedup/update_dedup 纯状态函数, 不走任何发送路径。
  ③ main-merge.sh 冲突提示去陷阱: 9bc95c370 事故=提示「或手动 commit」诱导绕过机制C
     (CHANGED_SRC 检测)漏 build_min+bump。守卫: 提示含「必须重跑本脚本」+「禁止手动 commit 当收尾」,
     旧陷阱措辞不再存在; + 沙箱实测「解完冲突 commit --no-edit 后重跑 merge 为 no-op rc=0」
     (重跑语义成立)与「未 commit 就重跑会被 git 拒绝(不静默)」。
  ④ check_overfit_split_parity.py make_fixtures KeyError 裸崩 → 清晰报错: 12-03 前旧 src
     无 ma3 键。守卫: 缺 ma3 的 src ⇒ exit 2 + stderr 说明缺什么键/期望格式/怎么修;
     键全的 src ⇒ exit 0 且派生 ext 含 ma3。
  ⑤ 两处描述文字补 ma3: deploy.sh 1.2.2 注释 + parity docstring ②断言(ext 键清单)与
     ①数据块计数(六→七)。
零外发铁律(§18 L48): 本文件全部用例不执行任何生产脚本主流程(deploy.sh/main-merge.sh 只做
`bash -n` + 源码形状断言; parity 脚本只在 tmp_path 派生夹具; notify 只调纯状态函数), 无真实发送。
运行日: 全部日期动态推导/无「今天」字面量(教训 L51)。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CI_YML = REPO / ".github" / "workflows" / "ci.yml"
DEPLOY_SH = REPO / "scripts" / "deploy.sh"
MAIN_MERGE_SH = REPO / "scripts" / "main-merge.sh"
PARITY_PY = REPO / "scripts" / "check_overfit_split_parity.py"
REGISTRY_MD = REPO / "docs" / "ops" / "alert-checker-registry-20261015.md"


def _step_block(yml_text: str, step_name_prefix: str) -> str:
    """取 ci.yml 某步骤从 `name:` 行到下一 `- name:`/job 块的文本片段。"""
    lines = yml_text.splitlines(keepends=True)
    start = end = None
    for i, ln in enumerate(lines):
        if ln.strip().startswith("- name:") and step_name_prefix in ln:
            start = i
        elif start is not None and ln.strip().startswith("- name:"):
            end = i
            break
    assert start is not None, f"未找到步骤 {step_name_prefix}"
    return "".join(lines[start:end if end is not None else len(lines)])


# ── ① ci.yml ③b 校验3 转正 ─────────────────────────────────────────────

def test_a1_ci_yml_3b_no_continue_on_error():
    import re
    src = CI_YML.read_text(encoding="utf-8")
    block = _step_block(src, "③b 部署版本一致性·校验3")
    # 只查 YAML 键行(^\s*continue-on-error:); 注释里「删 continue-on-error」的说明文字允许存在
    bad = [ln.strip() for ln in block.splitlines() if re.match(r"^\s*continue-on-error\s*:", ln)]
    assert not bad, f"③b 校验3 已转正(#400), 不得保留吞 FAIL 的 continue-on-error 键: {bad}"
    assert "FAIL 阻断" in block.splitlines()[0], "③b 步骤名应标 FAIL 阻断"


def test_a2_ci_yml_3b_name_not_best_effort():
    src = CI_YML.read_text(encoding="utf-8")
    block = _step_block(src, "③b 部署版本一致性·校验3")
    assert "尽力而为" not in block.splitlines()[0], "③b 步骤名不得再自称尽力而为"


def test_a3_ci_yml_header_declares_3b_blocking():
    src = CI_YML.read_text(encoding="utf-8")
    # 头部挂载项说明与后续联通段均已标注转正(旧「待 build_min 依赖面补齐后转正」措辞清除)
    assert "③b 校验3 已转正 FAIL 阻断(#400, 2026-12-19)" in src


def test_a4_ci_yml_3b_terser_precheck_and_version_pin():
    """A1 返工 b+c: ③b 前置 terser 可用性硬检查 + BUILD_MIN_TERSER_SPEC 版本钉, 二者缺一即红。"""
    src = CI_YML.read_text(encoding="utf-8")
    block = _step_block(src, "③b 部署版本一致性·校验3")
    assert 'export BUILD_MIN_TERSER_SPEC="terser@' in block, "③b 应经 BUILD_MIN_TERSER_SPEC 钉版本"
    assert 'npx --yes "$BUILD_MIN_TERSER_SPEC" --version' in block, "③b 应前置 terser 可用性硬检查"
    # 版本钉必须带具体版本号(裸 terser@ 不算钉), 且是本地实测复现已提交 min 的 5.51.4
    import re
    m = re.search(r'export BUILD_MIN_TERSER_SPEC="terser@(\d+\.\d+\.\d+)"', block)
    assert m, "版本钉应为完整 semver"
    assert m.group(1) == "5.51.4", (
        f"版本钉应为 5.51.4(2026-12-19 本地实测复现已提交 min; 换版本须重新实测重建 8 对一致): {m.group(1)}"
    )


def test_a5_build_min_terser_spec_env_default_unchanged(monkeypatch, tmp_path):
    """A1 返工 c: BUILD_MIN_TERSER_SPEC 未设 ⇒ npx 命令仍是裸 "terser"(生产行为零变更);
    设了 ⇒ spec 替换进命令(CI 钉版本生效)。桩掉 subprocess 不真跑 terser。"""
    import build_min

    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["cwd"] = kw.get("cwd")
        out_name = cmd[cmd.index("-o") + 1]
        with open(os.path.join(kw["cwd"], out_name), "wb") as f:
            f.write(b"fake-min")
        class _R:
            returncode = 0
            stdout = ""
            stderr = ""
        return _R()

    monkeypatch.setattr(build_min.subprocess, "run", fake_run)
    monkeypatch.delenv("BUILD_MIN_TERSER_SPEC", raising=False)
    out, err = build_min._minify_js_content(b"var a=1;", "app.js")
    assert err is None and out == b"fake-min"
    assert captured["cmd"][0:3] == ["npx", "--yes", "terser"], (
        f"未设 env 时命令必须逐字节等同历史行为(裸 terser): {captured['cmd'][0:3]}"
    )
    assert "unused=false" in captured["cmd"], "app.js 特殊 compress 参数不得被改动"

    monkeypatch.setenv("BUILD_MIN_TERSER_SPEC", "terser@5.51.4")
    build_min._minify_js_content(b"var a=1;", "app.js")
    assert captured["cmd"][0:3] == ["npx", "--yes", "terser@5.51.4"], (
        f"设 env 后 spec 应替换进命令: {captured['cmd'][0:3]}"
    )
    # _check_terser 同语义(生产 build_min.main() 前置检查也钉同一 spec)
    def fake_run_version(cmd, **kw):
        captured["cmd"] = cmd
        class _R:
            returncode = 0
            stdout = "5.51.4"
            stderr = ""
        return _R()

    monkeypatch.setattr(build_min.subprocess, "run", fake_run_version)
    assert build_min._check_terser() == "5.51.4"
    assert captured["cmd"][0:3] == ["npx", "--yes", "terser@5.51.4"]


def test_a6_checker_docstring_declares_no_skip_semantics():
    """A1 返工表述修正: 校验器源码不再自称「源缺失/生成失败视为跳过」(旧空转语义残留即红)。"""
    src = (REPO / "scripts" / "check_version_consistency.py").read_text(encoding="utf-8")
    assert "保守不 FAIL" not in src, "旧「保守不 FAIL」空转语义措辞不得残留"
    assert "源缺失/生成失败视为跳过" not in src, "旧缺源跳过语义声明不得残留"
    assert "不可校验」必须 FAIL" in src or "重建失败/源缺失一律 FAIL" in src, "应声明新语义(不可校验即 FAIL)"


# ── ② deploy.sh 停摆告警密度(21600 → 7200) ──────────────────────────────

def test_b1_deploy_sh_dedup_window_7200():
    src = DEPLOY_SH.read_text(encoding="utf-8")
    hits = [ln for ln in src.splitlines() if "deploy_consecutive_fail" in ln and "--dedup-window" in ln]
    assert hits, "deploy.sh 应有 deploy_consecutive_fail 停摆告警行"
    for ln in hits:
        assert "--dedup-window 7200" in ln, f"停摆告警 dedup 窗应为 7200(2h), 实得: {ln.strip()}"
        assert "21600" not in ln, f"旧 6h 窗残留: {ln.strip()}"


def test_b2_registry_row46_synced_7200():
    src = REGISTRY_MD.read_text(encoding="utf-8")
    rows = [ln for ln in src.splitlines() if ln.startswith("| 46※")]
    assert rows, "告警 checker 登记表应有 #46 deploy 连续失败档"
    assert "7200" in rows[0], "登记表 #46 应同步 7200(与 deploy.sh 四元组一致)"
    assert "21600 |" not in rows[0]


def test_b3_notify_dedup_semantics_2h(monkeypatch, tmp_path):
    """打桩验证窗口语义: 2h 窗下, 3h 前的告警可重发(旧 21600 窗下同点被压制——证明改动真生效)。

    只调 notify.check_dedup / update_dedup 纯状态函数(读写 dedup 状态文件), 不触任何发送路径。
    """
    import notify

    dedup_file = tmp_path / "notify_dedup.json"
    monkeypatch.setattr(notify, "DEDUP_FILE", dedup_file)
    key = "deploy_consecutive_fail_test_400"

    # 场景1: 首报(无状态) → 不抑制(首报必达)
    assert notify.check_dedup(key, 7200) is False
    # 发送成功后占窗
    notify.update_dedup(key)
    assert dedup_file.exists()
    # 场景2: 刚发过(< 2h) → 抑制, 不重发
    assert notify.check_dedup(key, 7200) is True
    # 场景3: 3h 前发过 → 新 2h 窗已出窗, 允许重发(停摆持续期间每 ~2h 一条)
    state = {key: {"last_alerted": (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")}}
    dedup_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    assert notify.check_dedup(key, 7200) is False
    # 场景4(判别力): 同一 3h 前时点, 旧 21600(6h) 窗下仍被压制——证明 7200 真改变行为
    assert notify.check_dedup(key, 21600) is True
    # 场景5: 1h 前发过 → 2h 窗内抑制(不轰炸)
    state = {key: {"last_alerted": (datetime.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")}}
    dedup_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    assert notify.check_dedup(key, 7200) is True


def test_b4_deploy_sh_syntax():
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash 不可用")
    subprocess.run([bash, "-n", str(DEPLOY_SH)], check=True)


# ── ③ main-merge.sh 冲突提示去陷阱 ──────────────────────────────────────

def test_c1_conflict_hint_requires_rerun_forbids_manual_commit_as_finish():
    src = MAIN_MERGE_SH.read_text(encoding="utf-8")
    # 陷阱措辞已删
    assert "再重跑本脚本或手动 commit" not in src, "旧陷阱措辞(或手动 commit)不得残留"
    # 新提示三要素: 必须 commit --no-edit / 必须重跑本脚本 / 禁止手动 commit 当收尾
    assert "git commit --no-edit" in src
    assert "必须重跑本脚本" in src
    assert "禁止把「手动 commit」当收尾" in src


def test_c2_main_merge_sh_syntax():
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash 不可用")
    subprocess.run([bash, "-n", str(MAIN_MERGE_SH)], check=True)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=30)


def _mk_conflict_repo(base: Path, resolve: bool) -> Path:
    """沙箱仓库: main/feat 同文件冲突; resolve=True 时解冲突并 git commit --no-edit。"""
    repo = base / ("repo-resolved" if resolve else "repo-unresolved")
    repo.mkdir(parents=True)
    # 显式钉初始分支为 main: CI/云上 Ubuntu git 无 init.defaultBranch 配置时默认 master,
    # 不钉会致下方 checkout main 静默失败(2026-12-19 CI 红根因, 诊断 /tmp/ci-red-diag-20261219.md)
    assert _git(repo, "init", "-q", "-b", "main").returncode == 0
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    f = repo / "a.txt"
    f.write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "base")
    assert _git(repo, "checkout", "-q", "-b", "feat").returncode == 0
    f.write_text("feat\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "feat change")
    r = _git(repo, "checkout", "-q", "main")
    assert r.returncode == 0, f"沙箱应能切回 main(初始分支未钉住? stderr={r.stderr!r})"
    f.write_text("main\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "main change")
    r = _git(repo, "merge", "feat", "--no-edit", "-m", "merge(feat): test")
    assert r.returncode != 0, "沙箱应产生冲突"
    if resolve:
        f.write_text("resolved\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        assert _git(repo, "commit", "--no-edit").returncode == 0, "git commit --no-edit 应能完成 merge"
    return repo


def test_c3_rerun_after_resolved_commit_merge_is_noop(tmp_path):
    """重跑语义成立: 解完冲突 `git commit --no-edit` 完成本次 merge 后, 重跑同一条 merge
    命令为 no-op(Already up to date)且 rc=0 ⇒ main-merge.sh 重跑会走完后续 build_min/bump/CI 链。"""
    repo = _mk_conflict_repo(tmp_path, resolve=True)
    r = _git(repo, "merge", "feat", "--no-edit", "-m", "merge(feat): test")
    assert r.returncode == 0, "feat 已在祖先链, 重跑 merge 应 rc=0"
    assert "Already up to date" in (r.stdout + r.stderr)


def test_c4_rerun_before_commit_is_rejected_not_silent(tmp_path):
    """未 commit 就重跑: git 拒绝(index 未解), 非零退出 ⇒ 脚本(set -euo pipefail)会停下不静默。"""
    repo = _mk_conflict_repo(tmp_path, resolve=False)
    # 重跑入口第一步即 `git checkout main`(main-merge.sh 第 5 步): 冲突未解时被拒
    r_checkout = _git(repo, "checkout", "main")
    r_merge = _git(repo, "merge", "feat", "--no-edit", "-m", "merge(feat): test")
    assert r_checkout.returncode != 0 or r_merge.returncode != 0, \
        "冲突未 commit 时重跑必须被 git 拒绝(不静默通过)"


# ── ④ make_fixtures 清晰报错(不裸崩不吞) ────────────────────────────────

def _run_parity(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(PARITY_PY), *args],
                          capture_output=True, text=True, timeout=60)


def test_d1_make_fixtures_missing_ma3_clear_error(tmp_path):
    """12-03 前旧 src(无 ma3) ⇒ 不再 KeyError 裸崩, exit 2 + stderr 说明缺键/期望/修法。"""
    src = {
        "generated_at": "2026-11-30 21:40", "version": 2,
        "accuracy": {}, "overfit": {}, "filtered": {}, "recent": {},
        "by_k": {}, "filtered_by_k": {},
        # 无 ma3(12-03 前旧格式)
    }
    src_path = tmp_path / "old_full.json"
    src_path.write_text(json.dumps(src, ensure_ascii=False), encoding="utf-8")
    r = _run_parity("--make-fixtures", "--src", str(src_path), "--out-dir", str(tmp_path / "fx"))
    assert r.returncode == 2, f"缺 ma3 应 exit 2(清晰报错), 实得 rc={r.returncode}, stderr={r.stderr}"
    err = r.stderr + r.stdout
    assert "KeyError" not in err, "不得再裸崩 KeyError"
    assert "ma3" in err and "缺 ext 键" in err
    assert "2026-12-03" in err, "报错应说明 ma3 自 2026-12-03 起必有"
    assert "怎么修" in err, "报错应给修复路径"


def test_d2_make_fixtures_full_keys_ok(tmp_path):
    """键全的 src ⇒ 派生 rc=0, ext 夹具含 ma3(回归: 正常路径不受 ④ 影响)。"""
    src = {
        "generated_at": "2026-12-19 21:40", "version": 2,
        "accuracy": {"a": 1}, "overfit": {"b": 2}, "filtered": {"c": 3}, "recent": {"d": 4},
        "by_k": {"e": 5}, "filtered_by_k": {"f": 6}, "ma3": {"g": 7},
    }
    src_path = tmp_path / "full.json"
    src_path.write_text(json.dumps(src, ensure_ascii=False), encoding="utf-8")
    out_dir = tmp_path / "fx2"
    r = _run_parity("--make-fixtures", "--src", str(src_path), "--out-dir", str(out_dir))
    assert r.returncode == 0, f"键全应 rc=0, stderr={r.stderr}"
    ext = json.loads((out_dir / "overfit_monitor_ext.json").read_text(encoding="utf-8"))
    assert "ma3" in ext and ext["ma3"] == {"g": 7}
    main = json.loads((out_dir / "overfit_monitor.json").read_text(encoding="utf-8"))
    assert "ma3" not in main and main["filtered"] == {"c": 3}


# ── ⑤ 两处描述文字补 ma3 ──────────────────────────────────────────────

def test_e1_deploy_sh_comment_mentions_ma3():
    src = DEPLOY_SH.read_text(encoding="utf-8")
    assert "ext 含 by_k/filtered_by_k/ma3" in src, "deploy.sh 1.2.2 注释应把 ma3 列入 ext 必含键"


def test_e2_parity_docstring_mentions_ma3_and_seven_blocks():
    src = PARITY_PY.read_text(encoding="utf-8")
    assert "ext 含 by_k/filtered_by_k/ma3" in src, "parity docstring ②断言应含 ma3"
    assert "七个数据块" in src, "parity docstring ①数据块计数应含 ma3(六→七)"
