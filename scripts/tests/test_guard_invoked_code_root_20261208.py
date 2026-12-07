#!/usr/bin/env python3
"""test_guard_invoked_code_root_20261208.py — deploy 守卫 repo 根定位不折叠 symlink 自测。

背景(2026-12-08 缺陷): check_lhb_rzhb_deploy_needed.py / check_futures_deploy_needed.py
旧版用 `Path(__file__).resolve().parent.parent` 派生 repo 根——云上经
`trade-data/scripts -> trade-data-signal/scripts` symlink 调用时被折叠成 signal 树本体
插进 sys.path 最前 → `from app import queries` 命中 signal 树 →
`app/collector/etf_national_team.py` 的 DB_PATH(`__file__` 派生,不折叠)落
signal/data/ 空壳库(两表皆无) → queries.overview() no such table(12-04 起云上
lhb 守卫 Traceback 根因)。

覆盖:
  ① invoked_code_root(): symlink 调用形态下返回调用树字面路径(不折叠), 与
     `resolve()` 旧口径的返回不同(夹具健全性: symlink 真实存在且折叠确实会换树)。
  ② 结构断言: 定位出的 repo 根缺 app/queries.py → SystemExit 响亮失败(loud, 不静默)。
  ③ assert_app_from_code_root(): app 包从另一棵树加载(sys.modules 残留) → SystemExit。
  ④ 端到端(子进程, 真守卫脚本 + 假 app 树): 经 main(数据树形态)/scripts symlink
     调用两个守卫的 payloads_from_db → sys.path 前两项与 etf DB_PATH 都落 main 树,
     不落 code 树(= 修复前旧口径会落的那棵)。
  ⑤ 端到端错树: 子进程先把另一棵树的 app 压进 sys.path 再调守卫 → SystemExit
     rc!=0 + 明确错误信息(不静默跑空库)。

隔离: 全部 tmp_path 临时目录 + 假 app 包(纯函数桩, 不连库不落盘), 不碰生产库,
零外发; 不写死当天日期、不依赖本机绝对路径。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
REPO_ROOT = SCRIPTS.parent

sys.path.insert(0, str(SCRIPTS))

import check_futures_deploy_needed as guard  # noqa: E402


# ───────────────────── 夹具: tmp 构造双树 symlink 布局 ─────────────────────
# code 树 = 守卫脚本 + 假 app(镜像云上 trade-data-signal 代码树角色);
# main 树 = app/scripts/static-site 全 symlink(镜像云上 trade-data 数据树角色, 即 $REPO)。

_FAKE_QUERIES = '''
def range_for(rng): return ("20200101", "20261231")
def metric_series(conn, mid, start, end): return []
def overview(conn, cfg): return {}
def futures_data(conn): return {}
'''

_FAKE_DB = '''
class _C:
    def close(self): pass
    def execute(self, *a, **k): return []
def get_conn(): return _C()
'''

_FAKE_FETCHERS = '''
def load_config(): return {"metrics": []}
'''

# 复刻生产 app/collector/etf_national_team.py:177-178 的 DB_PATH 派生(__file__ 不折叠)。
# 假树必须复刻这段派生, 才能观测「app 从哪棵树加载 → DB_PATH 落哪棵树」。
_FAKE_ETF = '''
from pathlib import Path
_DATA_DIR = Path(__file__).absolute().parent.parent.parent / "data"
DB_PATH = _DATA_DIR / "etf_national_team.db"
'''

_FAKE_EXPORT = '''
def export_futures_acc_trend(conn): return {}
def export_futures_acc_conclusion(conn): return {}
'''


def _build_trees(base: Path) -> tuple[Path, Path]:
    """构造 (code 树, main 调用树); 返回 (code, main)。"""
    code = base / "code"
    main = base / "main"
    for sub in ("app/collector", "static-site", "scripts"):
        (code / sub).mkdir(parents=True, exist_ok=True)
    (main / "data").mkdir(parents=True, exist_ok=True)
    (code / "app" / "__init__.py").write_text("", encoding="utf-8")
    (code / "app" / "queries.py").write_text(_FAKE_QUERIES, encoding="utf-8")
    (code / "app" / "db.py").write_text(_FAKE_DB, encoding="utf-8")
    (code / "app" / "collector" / "__init__.py").write_text("", encoding="utf-8")
    (code / "app" / "collector" / "fetchers.py").write_text(_FAKE_FETCHERS, encoding="utf-8")
    (code / "app" / "collector" / "etf_national_team.py").write_text(_FAKE_ETF, encoding="utf-8")
    (code / "static-site" / "export.py").write_text(_FAKE_EXPORT, encoding="utf-8")
    # 真守卫脚本放 code/scripts(镜像生产: 脚本本体在代码树)
    for name in ("check_futures_deploy_needed.py", "check_lhb_rzhb_deploy_needed.py"):
        shutil.copy(SCRIPTS / name, code / "scripts" / name)
    # main = 调用树($REPO 形态): app/scripts/static-site 全 symlink 指向 code 树
    (main / "app").symlink_to(Path("..") / "code" / "app")
    (main / "scripts").symlink_to(Path("..") / "code" / "scripts")
    (main / "static-site").symlink_to(Path("..") / "code" / "static-site")
    return code, main


def _clean_env() -> dict:
    """子进程环境: 清掉 REPO/GIT_REPO/MAIN_REPO, 防跑测试的本机 env 带偏夹具派生。"""
    env = dict(os.environ)
    for k in ("REPO", "GIT_REPO", "MAIN_REPO"):
        env.pop(k, None)
    return env


# ───────────────────── ① 不折叠: invoked_code_root 返回调用树 ─────────────────────

def test_invoked_code_root_does_not_fold_symlink(tmp_path):
    code, main = _build_trees(tmp_path)
    # 经 main/scripts symlink 调用守卫脚本(与生产 $REPO/scripts/... 同形态)
    script_file = str(main / "scripts" / "check_futures_deploy_needed.py")

    root = guard.invoked_code_root(script_file)
    assert root == main, f"repo 根应=调用树 {main}, 实际 {root}"

    # 夹具健全性: 旧口径 resolve() 确实会折叠到另一棵树(证明本夹具能暴露旧缺陷)
    folded = Path(script_file).resolve().parent.parent
    assert folded == code, f"夹具应让 resolve() 折叠到 code 树, 实际 {folded}"
    assert folded != root, "夹具失效: 两口径返回同一棵树, 测不出折叠差异"


def test_invoked_code_root_plain_path(tmp_path):
    """无 symlink 形态(本机直接跑 trade 树)下与 resolve 口径等价, 不改变本机行为。"""
    code, _main = _build_trees(tmp_path)
    plain = code / "scripts" / "check_futures_deploy_needed.py"
    assert guard.invoked_code_root(str(plain)) == code


# ───────────────────── ② 解析异常 loud 失败: 结构断言 ─────────────────────

def test_invoked_code_root_loud_fail_on_broken_tree(tmp_path):
    broken = tmp_path / "broken"
    (broken / "scripts").mkdir(parents=True)
    script_file = str(broken / "scripts" / "check_futures_deploy_needed.py")
    with pytest.raises(SystemExit) as ei:
        guard.invoked_code_root(script_file)
    assert "repo 根定位异常" in str(ei.value)
    assert "app/queries.py" in str(ei.value)


# ───────────────────── ③ 错树 app: assert_app_from_code_root loud 失败 ─────────────────────

def test_assert_app_from_code_root_loud_fail_on_foreign_tree(tmp_path):
    import types
    code, main = _build_trees(tmp_path)
    # app 从另一棵树(code)加载, 而 code_root=main
    foreign = types.SimpleNamespace(__file__=str(code / "app" / "queries.py"))
    with pytest.raises(SystemExit) as ei:
        guard.assert_app_from_code_root(foreign, main)
    assert "app 包加载树异常" in str(ei.value)

    # 同树: 静默通过
    local = types.SimpleNamespace(__file__=str(main / "app" / "queries.py"))
    guard.assert_app_from_code_root(local, main)  # 不抛即过


# ───────────────────── ④ 端到端: symlink 形态下 sys.path 首项与 DB_PATH 正确 ─────────────────────

_DRIVER_TMPL = '''
import json, sys
sys.path.insert(0, {scripts!r})
import {module} as g
g.payloads_from_db()
import app as a
from app.collector import etf_national_team as e
print(json.dumps({{
    "path0": sys.path[0], "path1": sys.path[1],
    "app_file": a.__file__, "etf_db": str(e.DB_PATH),
}}))
'''


def _run_driver(main: Path, module: str) -> dict:
    out = subprocess.run(
        [sys.executable, "-c", _DRIVER_TMPL.format(scripts=str(main / "scripts"), module=module)],
        env=_clean_env(), cwd=str(main), timeout=120,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert out.returncode == 0, f"{module} 守卫子进程失败:\n{out.stderr}"
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("module", [
    "check_lhb_rzhb_deploy_needed",
    "check_futures_deploy_needed",
])
def test_payloads_syspath_and_dbpath_follow_invoked_tree(tmp_path, module):
    code, main = _build_trees(tmp_path)
    r = _run_driver(main, module)

    # sys.path 前两项 = 调用树(repo 根 + scripts), 不是折叠后的 code 树
    assert Path(r["path0"]) == main, f"sys.path[0] 应=调用树, 实际 {r['path0']}"
    assert Path(r["path1"]) == main / "scripts", f"sys.path[1] 应=调用树 scripts, 实际 {r['path1']}"
    # app 包经 main/app symlink 加载(字面路径留在调用树)
    assert Path(r["app_file"]) == main / "app" / "__init__.py"
    # DB_PATH(__file__ 派生)落调用树 data/, 不落 code 树(= 旧口径的错树)
    assert Path(r["etf_db"]) == main / "data" / "etf_national_team.db"
    assert str(code) not in r["etf_db"], "DB_PATH 不得落折叠后的 code 树(旧缺陷形态)"


# ───────────────────── ⑤ 端到端错树: 残留 app → SystemExit loud 失败 ─────────────────────

_FOREIGN_DRIVER_TMPL = '''
import sys
sys.path.insert(0, {code!r})
import app  # 先从 code 树(错树)加载 app, 模拟 sys.modules 残留
sys.path.insert(0, {scripts!r})
import {module} as g
g.payloads_from_db()
print("SHOULD-NOT-REACH")
'''


@pytest.mark.parametrize("module", [
    "check_lhb_rzhb_deploy_needed",
    "check_futures_deploy_needed",
])
def test_payloads_loud_fail_when_app_from_foreign_tree(tmp_path, module):
    code, main = _build_trees(tmp_path)
    out = subprocess.run(
        [sys.executable, "-c", _FOREIGN_DRIVER_TMPL.format(
            code=str(code), scripts=str(main / "scripts"), module=module)],
        env=_clean_env(), cwd=str(main), timeout=120,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert out.returncode != 0, "错树 app 残留必须 loud 失败, 不得静默算载荷"
    assert "SHOULD-NOT-REACH" not in out.stdout
    assert "拒绝继续" in out.stderr, f"stderr 应含明确错误信息, 实际:\n{out.stderr}"
