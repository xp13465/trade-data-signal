# -*- coding: utf-8 -*-
"""P1-1 情绪速递邮件断发 14 个交易日(2026-12-20 修复)回归测试。

根因: 云上 systemd/update_all 以 `python <repo>/scripts/daily_summary_email.py`
直跑本脚本, sys.path 只有 scripts/ 目录, load_summary_item 内
`from app.fx_contract import active_score_version` 崩 ModuleNotFoundError
(12-01 起 main 模式连崩, 云上日志实锤
data/logs/update_all_20261218_1750.log: 1722 <module> -> 1718 main ->
1622 _run_main -> 137 load_summary_item)。

修复两条: ①模块级把 REPO 插入 sys.path(云上单仓 REPO 含 app/);②import 失败
兜底 = 暂停当前摘要通知(warning + return None),绝不静默放行含未验证 FX 的摘要。

证据用例对应:
- 用例①(subprocess 复刻云上调用形态) -> test_cloud_shape_direct_run_no_crash
  (修前红证据 = 云上日志实锤 + 本地 `git show HEAD:...` 实跑 exit=1
  ModuleNotFoundError, 因 CI shallow clone 可能取不到 base 对象, 修前红不做成
  pytest 用例, 见 docs/ops/summary-email-import-fix-20261220.md 复现段)
- 用例②(不匹配 fx_contract 仍暂停) -> test_unmatched_contract_pauses
- 用例③(正常路径返回条目) -> test_matched_contract_returns_item
- 兜底语义(import 不可用 -> 暂停不放行) -> test_import_failure_fallback
- 注入形状守卫(防重构静默删注入) -> test_repo_injected_into_syspath
"""
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "daily_summary_email.py"
PROBE_DATE = "20261111"  # 显式传日期, 被测代码无 today() 依赖(测试纪律 L51)


def _write_summary(root: Path, item: dict) -> Path:
    src = root / "static-site" / "data" / "summary_history.json"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(json.dumps({"items": [item]}, ensure_ascii=False), encoding="utf-8")
    return src


def test_cloud_shape_direct_run_no_crash(tmp_path):
    """复刻云上调用形态: cwd 剥离仓库根 + env 剥 REPO/GIT_REPO/PYTHONPATH 直跑脚本。

    修复前同调用必崩 ModuleNotFoundError(:137); 修复后必须 exit 0 且走到
    fx_contract 契约校验(__probe__ 不匹配 -> 暂停当前摘要通知, 判定语义不变)。
    """
    # SUMMARY_SRC 固定在 REPO/static-site/data/(worktree 布局派生 = 本仓根),
    # 本 worktree 不含该文件 -> 临时造一条, finally 严密清理(防 deploy 通配残留)。
    summary = ROOT / "static-site" / "data" / "summary_history.json"
    created = not summary.exists()
    if created:
        _write_summary(ROOT, {"date": PROBE_DATE, "fx_contract": "__probe__"})
    try:
        env = {k: v for k, v in os.environ.items()
               if k not in ("REPO", "GIT_REPO", "MAIN_REPO", "PYTHONPATH")}
        r = subprocess.run(
            [sys.executable, str(SCRIPT), PROBE_DATE, "--mode", "main", "--dry-run"],
            cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=120)
        combined = r.stdout + r.stderr
        assert r.returncode == 0, combined
        assert "ModuleNotFoundError" not in combined, combined
        # 走到了契约校验且不匹配 -> 暂停通知(既有判定语义, 未被修复改变)
        assert "暂停当前摘要通知" in combined, combined
    finally:
        if created and summary.exists():
            summary.unlink()


def test_repo_injected_into_syspath():
    """形状+行为双守卫: 模块导入后 REPO 必在 sys.path, 源码保留注入行(防静默删)。"""
    import daily_summary_email as dse
    assert str(dse.REPO) in sys.path
    src = SCRIPT.read_text(encoding="utf-8")
    assert "sys.path.insert(0, str(REPO))" in src
    # 兜底分支在位(防重构删掉 except 保护)
    assert "FX 契约校验不可用" in src


def test_unmatched_contract_pauses(monkeypatch, tmp_path, caplog):
    """用例②: fx_contract 不匹配 -> return None + warning(判定语义未变)。"""
    import daily_summary_email as dse
    src = _write_summary(tmp_path, {"date": PROBE_DATE, "fx_contract": "__never_match__"})
    monkeypatch.setattr(dse, "SUMMARY_SRC", src)
    with caplog.at_level(logging.WARNING, logger="daily_summary_email"):
        assert dse.load_summary_item(PROBE_DATE) is None
    assert "暂停当前摘要通知" in caplog.text


def test_matched_contract_returns_item(monkeypatch, tmp_path):
    """用例③: 契约匹配 -> 返回该条目(正常路径不受影响)。"""
    import daily_summary_email as dse
    from app.fx_contract import active_score_version
    item = {"date": PROBE_DATE, "fx_contract": active_score_version(),
            "fear_greed_value": 50}
    src = _write_summary(tmp_path, item)
    monkeypatch.setattr(dse, "SUMMARY_SRC", src)
    assert dse.load_summary_item(PROBE_DATE) == item


def test_import_failure_fallback(monkeypatch, tmp_path, caplog):
    """兜底: fx_contract import 不可用 -> 暂停通知(return None), 不放行不抛崩。"""
    import daily_summary_email as dse
    item = {"date": PROBE_DATE, "fx_contract": "whatever"}
    src = _write_summary(tmp_path, item)
    monkeypatch.setattr(dse, "SUMMARY_SRC", src)
    # sys.modules 置 None 使 `from app.fx_contract import ...` 必抛 ImportError
    monkeypatch.setitem(sys.modules, "app.fx_contract", None)
    with caplog.at_level(logging.WARNING, logger="daily_summary_email"):
        assert dse.load_summary_item(PROBE_DATE) is None
    assert "契约校验不可用" in caplog.text
