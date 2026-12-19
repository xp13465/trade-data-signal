# -*- coding: utf-8 -*-
"""#400 gap-fix 治本三件 + #398 polish 两件 回归守卫(2026-12-19)。

五项(每项「依据+预期+证据用例」三件见 docs/ops/gapfix-root-impl-20261219.md):
  ① ci.yml ③b 校验3 转正 FAIL 阻断: 12-18 deploy 死锁 16 轮事故=校验3 在 CI 实际 FAIL
     却被 continue-on-error 吞掉 ⇒ 三个 merge 假绿放行。转正后 CI 与 deploy.sh 硬门禁同口径。
     守卫: ③b 步骤块内不得再有 continue-on-error, 步骤名标 FAIL 阻断。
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
    assert _git(repo, "init", "-q").returncode == 0
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    f = repo / "a.txt"
    f.write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "base")
    assert _git(repo, "checkout", "-q", "-b", "feat").returncode == 0
    f.write_text("feat\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "feat change")
    _git(repo, "checkout", "-q", "main")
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
