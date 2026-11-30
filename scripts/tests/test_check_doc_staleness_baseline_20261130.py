# -*- coding: utf-8 -*-
"""test_check_doc_staleness_baseline_20261130.py — 文档闸门「基准版本字面量」规则单测。

覆盖(体检 /tmp/healthcheck-20261130-e.md P1-1 根治):
  [A] 指导性活文档同行「基准/基线」+ v1.1.x 字面量 → FAIL(命中)
  [B] 指针式正确写法(「以 memory test-baseline-v112-anchor 为准」)→ 不命中
  [C] 历史上下文(「当时测试基准 = v1.1.0」)→ 不命中
  [D] 历史回测/调研报告目录(docs/market-state/ 等)→ 整目录跳过
  [E] 扫描范围判定 _is_baseline_scope:活规范 True / 报告目录 False
  [F] 版本正则边界: v1.1.0/v1.1.10 命中, v1.20.0 / 裸 v1.1 不命中
  [G] 既有 launchd 规则回归不被新规则破坏
  [H] 机器自动生成块(token-cache-*-begin/end)仍整块豁免
  [I] 端到端 main():坏树 exit 1 / 好树 exit 0

⚠️ conftest §④: 业务模块 import 全部放在 test 函数体内(收集期异常会炸整个目录)。
"""
import importlib
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _mod():
    """惰性 import 被测模块(scripts/ 已由 conftest 注入 sys.path)。"""
    return importlib.import_module("check_doc_staleness")


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_bad_guidance_line_is_hit(tmp_path):
    m = _mod()
    _write(tmp_path, "CLAUDE.md", "回测/挖掘默认前提 = v1.1.0 基准(8键+1类)\n")
    hits = m._check_file(str(tmp_path), "CLAUDE.md")
    assert len(hits) == 1
    assert "基准" in hits[0][2] or "memory" in hits[0][2]


def test_memory_pointer_is_not_hit(tmp_path):
    m = _mod()
    _write(tmp_path, "docs/agent-quickstart.md",
           "回测/挖掘基准以 memory `test-baseline-v112-anchor` 为准(当前 v1.1.7 及版本链)\n")
    assert m._check_file(str(tmp_path), "docs/agent-quickstart.md") == []


def test_historical_context_is_not_hit(tmp_path):
    m = _mod()
    _write(tmp_path, "docs/some-plan.md", "当时测试基准 = v1.1.0 推荐组合\n")
    assert m._check_file(str(tmp_path), "docs/some-plan.md") == []


def test_report_dirs_are_out_of_scope():
    m = _mod()
    assert m._is_baseline_scope("docs/market-state/kelly-x.md") is False
    assert m._is_baseline_scope("docs/kelly/analysis/x.md") is False
    assert m._is_baseline_scope("docs/kelly/backtest-ai/x/y.md") is False
    assert m._is_baseline_scope("docs/ops/x.md") is False
    # claude-work-mode = 退役资产目录(2026-11-30 主控拍板), 整目录豁免
    assert m._is_baseline_scope("claude-work-mode/README.md") is False
    assert m._is_baseline_scope("claude-work-mode/PROJECT-SPECIFIC.md") is False
    assert m._is_baseline_scope("docs/agent-quickstart.md") is True
    assert m._is_baseline_scope("CLAUDE.md") is True


def test_report_dir_file_not_checked(tmp_path):
    m = _mod()
    _write(tmp_path, "docs/market-state/r.md", "测试基准 = v1.1.0 推荐最优组合\n")
    assert m._check_file(str(tmp_path), "docs/market-state/r.md") == []
    # 退役目录 claude-work-mode: 同样的坏行也不红(退役资产不算活文档)
    _write(tmp_path, "claude-work-mode/README.md", "测试基准 = v1.1.0 推荐最优组合\n")
    assert m._check_file(str(tmp_path), "claude-work-mode/README.md") == []


def test_version_regex_boundaries():
    m = _mod()
    assert m.BASELINE_VERSION_RE.search("v1.1.0")
    assert m.BASELINE_VERSION_RE.search("v1.1.10")
    # 中文紧邻必须命中(旧 \b 写法在 Python 里因中文算 \w 而漏拦)
    assert m.BASELINE_VERSION_RE.search("基准v1.1.0")
    assert m.BASELINE_VERSION_RE.search("v1.1.7版")
    assert not m.BASELINE_VERSION_RE.search("v1.20.0")
    assert not m.BASELINE_VERSION_RE.search("v1.1 基准")
    assert not m.BASELINE_VERSION_RE.search("av1.1.0")
    assert not m.BASELINE_VERSION_RE.search("v1.1.0a")


def test_chinese_adjacent_version_is_hit(tmp_path):
    """中文紧邻写法必须红(2026-11-30 审查差集)。"""
    m = _mod()
    for text in ("当前基准v1.1.0(8键+1类)\n", "回测默认基准 v1.1.7版\n"):
        _write(tmp_path, "CLAUDE.md", text)
        hits = m._check_file(str(tmp_path), "CLAUDE.md")
        assert len(hits) == 1, text


def test_normal_sentence_is_green(tmp_path):
    """无版本字面量的正常句子不误伤。"""
    m = _mod()
    _write(tmp_path, "docs/note.md", "本节讲回测基准的选择思路, 不在此写死版本号。\n")
    assert m._check_file(str(tmp_path), "docs/note.md") == []


def test_launchd_rule_still_works(tmp_path):
    m = _mod()
    _write(tmp_path, "CLAUDE.md", "生产采集仍由 launchd 拉起\n")
    hits = m._check_file(str(tmp_path), "CLAUDE.md")
    assert len(hits) == 1
    assert "systemd" in hits[0][2]


def test_machine_block_exempt(tmp_path):
    m = _mod()
    _write(tmp_path, "CLAUDE.md",
           "<!-- token-cache-changelog-begin -->\n"
           "commit: 调整当前基准 v1.1.0\n"
           "<!-- token-cache-changelog-end -->\n")
    assert m._check_file(str(tmp_path), "CLAUDE.md") == []


def test_main_end_to_end_bad_and_good(tmp_path, monkeypatch, capsys):
    m = _mod()
    _write(tmp_path, "CLAUDE.md", "基线落在 v1.1.0 基准\n")
    monkeypatch.setattr(sys, "argv", ["check_doc_staleness.py", "--root", str(tmp_path)])
    assert m.main() == 1
    out = capsys.readouterr().out
    assert "FAIL" in out

    _write(tmp_path, "CLAUDE.md", "基准以 memory test-baseline-v112-anchor 为准, 本文不复制口径数字\n")
    monkeypatch.setattr(sys, "argv", ["check_doc_staleness.py", "--root", str(tmp_path)])
    assert m.main() == 0


def test_living_tree_passes():
    """本仓当前树必须通过(防止新规则误伤存量活文档)。"""
    m = _mod()
    files = m._collect_md_files(str(REPO))
    assert files, "受控文档清单为空, git ls-files/os.walk 收集异常"
    bad = []
    for rel in files:
        if _mod()._check_file(str(REPO), rel):
            bad.append(rel)
    assert bad == [], f"活文档基线护栏误伤: {bad}"