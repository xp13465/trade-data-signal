# -*- coding: utf-8 -*-
"""P1-1 情绪速递邮件断发 14 个交易日(2026-12-20 修复)回归测试。

根因: 云上 systemd/update_all 以 `python <repo>/scripts/daily_summary_email.py`
直跑本脚本, sys.path 只有 scripts/ 目录, load_summary_item 内
`from app.fx_contract import active_score_version` 崩 ModuleNotFoundError
(12-01 起 main 模式连崩, 云上日志实锤
data/logs/update_all_20261218_1750.log)。

修复两条: ①模块级把 REPO 插入 sys.path(数据树 REPO 含 app/, 经 symlink 亦可);
②import 失败兜底 = 暂停当前摘要通知(warning + return None), 绝不静默放行。

三形态自洽(返修 B1, 2026-12-20): subprocess 数据根不用硬编码 ROOT —— 主 checkout
双仓布局下 data_root() 派生 = 兄弟 trade-data(ROOT 造文件读不到, reviewer 实测确定性红)。
改为先用**生产 pick_repo 权威入口**探针解析被测 subprocess 将派生的数据根(import
真实现而非复制推导逻辑, 不构成第二份实现漂移), 数据造在派生根上; 且派生根可能已有
真实数据文件(trade-data 部署树), 此时只跑恒判别断言, 不篡改生产数据。

判别力(返修 B2): 注入守卫必须让「变异A=删模块级注入两行」变红, 三重掩蔽各给独立判别:
- 兜底文案掩蔽 → 断言「契约校验不可用」**不得出现**(删注入→import 崩→走兜底→出现→红)
- conftest 预注入掩蔽 → 行为断言改**独立 subprocess 探针**(不经 pytest 进程 sys.path)
- 函数内同款字面量掩蔽(_is_trading_day :1472) → 形状断言改 **AST 模块级定位**
  (函数体内的 sys.path.insert 不计入)

证据用例对应:
- 用例①(subprocess 复刻云上调用形态) -> test_cloud_shape_direct_run_no_crash
  (修前红证据 = 云上日志实锤 + 本地 git show 实跑 exit=1 ModuleNotFoundError,
  因 CI shallow clone 可能取不到 base 对象不固化进 pytest, 见报告复现段)
- 用例②(不匹配 fx_contract 仍暂停) -> test_unmatched_contract_pauses
- 用例③(正常路径返回条目) -> test_matched_contract_returns_item
- 兜底语义(import 不可用 -> 暂停不放行) -> test_import_failure_fallback
- 注入守卫(行为探针 + AST 模块级形状) -> test_module_level_injection_present
"""
import ast
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "daily_summary_email.py"
PROBE_DATE = "20261111"  # 显式传日期, 被测代码无 today() 依赖(测试纪律 L51)

_STRIP_ENV = ("REPO", "GIT_REPO", "MAIN_REPO", "PYTHONPATH")


def _clean_env() -> dict:
    """复刻云上直跑形态: 剥离布局派生干扰变量(纯布局派生, 比云上 env REPO 更严)。"""
    return {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}


def _derived_data_root(scratch_cwd: Path) -> Path:
    """用生产 pick_repo 权威入口解析被测 subprocess 将派生的数据根。

    三形态差异的根源: worktree 派生=worktree 自身; 主 checkout 双仓派生=兄弟
    trade-data; CI 单仓派生=repo 根。探针与被测进程同 env(剥 REPO 等)、同 cwd
    布局派生输入, 输出即被测进程 SUMMARY_SRC 所在根。
    """
    code = ("import sys; sys.path.insert(0, {s!r}); "
            "from pick_repo import data_root; print(data_root())"
            ).format(s=str(SCRIPT.parent))
    r = subprocess.run([sys.executable, "-c", code], cwd=str(scratch_cwd),
                        env=_clean_env(), capture_output=True, text=True,
                        timeout=120)
    assert r.returncode == 0, r.stderr
    return Path(r.stdout.strip().splitlines()[-1])


def _write_summary(root: Path, item: dict) -> Path:
    src = root / "static-site" / "data" / "summary_history.json"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(json.dumps({"items": [item]}, ensure_ascii=False), encoding="utf-8")
    return src


def test_cloud_shape_direct_run_no_crash(tmp_path):
    """复刻云上调用形态: cwd 剥离仓库根 + env 剥 REPO/GIT_REPO/PYTHONPATH 直跑脚本。

    判别断言(恒定, 不依赖数据内容——只要 items 非空即走到契约 import):
    - rc == 0(修复前 ModuleNotFoundError 崩溃 rc=1, 修前红)
    - 输出无「契约校验不可用」(变异A 删模块级注入 → import 崩走兜底 → 出现 → 红;
      同时证明契约校验真实执行而非被兜底吞掉)
    数据断言(仅当数据根无既有文件时): __probe__ 假契约触发
    「摘要含未验证FX,须先重算,暂停当前摘要通知」(既有判定语义未变)。
    """
    data_root = _derived_data_root(tmp_path)
    summary = data_root / "static-site" / "data" / "summary_history.json"
    created = not summary.exists()
    if created:
        _write_summary(data_root, {"date": PROBE_DATE, "fx_contract": "__probe__"})
    try:
        r = subprocess.run(
            [sys.executable, str(SCRIPT), PROBE_DATE, "--mode", "main", "--dry-run"],
            cwd=str(tmp_path), env=_clean_env(), capture_output=True, text=True,
            timeout=120)
        combined = r.stdout + r.stderr
        assert r.returncode == 0, combined
        assert "ModuleNotFoundError" not in combined, combined
        assert "契约校验不可用" not in combined, combined
        if created:
            # 注入生效 → 契约校验真实跑 → __probe__ 不匹配 → 暂停(语义不变)
            assert "摘要含未验证FX" in combined, combined
            assert "暂停当前摘要通知" in combined, combined
        # 派生根已有真实数据文件(trade-data 部署树可能存在)时不篡改生产数据,
        # 数据相关语义断言由进程内用例(monkeypatch SUMMARY_SRC)覆盖。
    finally:
        if created and summary.exists():
            summary.unlink()


def _is_repo_insert(call: ast.Call) -> bool:
    """识别 `sys.path.insert(0, str(REPO))` 形态的调用节点。"""
    f = call.func
    if not (isinstance(f, ast.Attribute) and f.attr == "insert"
            and isinstance(f.value, ast.Attribute) and f.value.attr == "path"
            and isinstance(f.value.value, ast.Name) and f.value.value.id == "sys"):
        return False
    if len(call.args) != 2:
        return False
    first, second = call.args
    if not (isinstance(first, ast.Constant) and first.value == 0):
        return False
    return (isinstance(second, ast.Call) and isinstance(second.func, ast.Name)
            and second.func.id == "str" and len(second.args) == 1
            and isinstance(second.args[0], ast.Name)
            and second.args[0].id == "REPO")


def test_module_level_injection_present(tmp_path):
    """注入守卫(变异A=删模块级注入两行必须红, 正常代码必须绿)。

    行为探针: 独立 subprocess(不经 conftest 预注入的 pytest 进程)import 模块后,
    str(REPO) 必在 sys.path —— 删注入后 REPO(派生数据根)只在函数体外不可达,
    探针输出 False → 红。
    AST 形状: `sys.path.insert(0, str(REPO))` 必须出现在**模块级**(顶层语句),
    函数体内(_is_trading_day)的同款注入不计 —— 删模块级注入后即使函数内字面量
    还在, AST 定位仍为空 → 红。
    """
    # ① 行为探针(独立进程, sys.path 无 conftest 污染)
    code = ("import sys; sys.path.insert(0, {s!r}); "
            "import daily_summary_email as d; "
            "print(str(d.REPO) in sys.path)"
            ).format(s=str(SCRIPT.parent))
    r = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path),
                        env=_clean_env(), capture_output=True, text=True,
                        timeout=120)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().splitlines()[-1] == "True", r.stdout + r.stderr
    # ② AST 模块级形状守卫
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    found = False
    for node in tree.body:  # 只扫顶层语句, 函数体内的注入不算(见 docstring)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and _is_repo_insert(sub):
                found = True
    assert found, "模块级 sys.path.insert(0, str(REPO)) 不存在(注入被删?)"
    # ③ 兜底分支在位(防重构删掉 except 保护; 变异B 删兜底时本断言+fallback 用例红)
    src = SCRIPT.read_text(encoding="utf-8")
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
