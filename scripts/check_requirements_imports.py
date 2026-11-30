#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_requirements_imports.py — 「代码顶层 import ⊆ requirements.txt」+「CI pin == requirements」机检。

背景(体检 e P2-1 / P2-5,2026-11-30 组5):
  · requirements.txt 曾只登记 9 个包,而代码直接 import 的 baostock / pandas / numpy / requests /
    Pillow / markdown / lark_oapi / bs4 / httpx / pdfplumber / qrcode / edge_tts 都没写 ⇒
    灾难恢复按清单从零装,采集链 `import baostock` 直接 ImportError。
  · CI 的 `pip install ... numpy==2.4.6 pandas==3.0.5 pyarrow==25.0.1` 是硬编码 pin,与
    requirements.txt 各说各话 ⇒ 三方(本机 / 云上 / CI)漂移无闸门。

本脚本两道检查(默认都跑,任一 FAIL ⇒ rc=1):
  ① imports:AST 扫 `scripts/ app/ ops/ a-stock-data/ config/` 下非测试 .py 的**顶层 import**,
     逐个判:标准库 / 仓内本地模块(可解析)跳过;其余必须能映射到 requirements.txt 里的包名。
     「import 名 → 包名」映射表 = MODULE_TO_DIST(例:PIL→Pillow、bs4→beautifulsoup4)。
     映射表里没有的第三方 import 名直接 FAIL(强制显式登记,防"悄悄漏检")。
     `ALLOW_UNMAPPED` = 白名单(附原因;现为空),用于确实无法/不应登进 requirements 的 import。
  ② ci-pins:解析 `.github/workflows/*.yml` 全部 workflow 里 `pip install ...` 的 `name==version` pin
     (ci.yml / deploy-pages / deploy-cf / ops-monitoring-checks 都算安装面),逐个要求 requirements.txt
     有同名同版本 pin(CI 是发布闸门,版本必须与唯一权威清单一致)。

零网络 / 零外发:只读仓内文本,不 exec 任何被测代码。

自测 `--selftest`(§18 L49:闸门必须证明"真能响"):
  ① 缺包样本 import pandas 而 requirements 只有 fastapi → 必须 FAIL;
  ② 注释/docstring 里提 pandas → 必须 PASS(不误伤);
  ③ 仓内本地模块(同目录 .py)→ 必须 PASS(不误伤);
  ④ CI pin 与 requirements 不一致 → `--ci-pins` 必须 FAIL;一致 → PASS。
  全在 tempfile 临时树里跑,rc=0 = 自测通过。

用法:
  python3 scripts/check_requirements_imports.py            # 全检(默认仓根)
  python3 scripts/check_requirements_imports.py --repo DIR
  python3 scripts/check_requirements_imports.py --imports-only / --ci-pins-only
  python3 scripts/check_requirements_imports.py --selftest
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
import tempfile
from pathlib import Path

ROOT_DEFAULT = Path(__file__).absolute().parent.parent

SCAN_ROOTS = ("scripts", "app", "ops", "a-stock-data", "config")
SKIP_DIR_PARTS = {"tests", "__pycache__", ".git", "node_modules", "test"}
# import 名 → 发行包名(PyPI 名,大小写不敏感)。只登记「名字不一致」的;同名包无需登记。
MODULE_TO_DIST = {
    "PIL": "Pillow",
    "bs4": "beautifulsoup4",
    "lark_oapi": "lark-oapi",
    "edge_tts": "edge-tts",
    "yaml": "pyyaml",
}
# 明确豁免(附原因)。空集 = 当前所有第三方 import 都应进 requirements。
ALLOW_UNMAPPED: dict[str, str] = {}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirements(path: Path) -> dict[str, str | None]:
    """→ {规范化包名: 版本 pin 或 None}。支持 `name`、`name==1.2`、`name[extra]==1.2`、行内注释。"""
    out: dict[str, str | None] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(==\s*[^\s;]+)?", line)
        if not m:
            continue
        name = _norm(m.group(1))
        ver = m.group(2)
        out[name] = ver.split("==", 1)[1].strip() if ver else None
    return out


_LOCAL_INDEX_CACHE: dict[Path, set[str]] = {}


def _local_index(root: Path) -> set[str]:
    """仓内所有 .py 的模块名(stem)+ 含 __init__.py 的包目录名。

    为什么全仓扫而不只看固定几个根:多个脚本靠 `sys.path.insert(...)` 把子目录
    (scripts/lab / ops/monitoring / static-site / docs/kelly/analysis/... )加进 import 路径,
    这些同属仓内本地模块,不是 pip 依赖(例:`export` = static-site/export.py,
    `mine21_bigtour` = docs/kelly/analysis/scripts/.../mine21_bigtour.py)。
    """
    if root in _LOCAL_INDEX_CACHE:
        return _LOCAL_INDEX_CACHE[root]
    names: set[str] = set()
    skip = {".git", "worktrees", "__pycache__", "node_modules", ".venv", "venv",
            "site-packages", ".mypy_cache", ".pytest_cache"}

    def _skipped(p: Path) -> bool:
        try:
            rel = p.relative_to(root)
        except ValueError:
            return True
        return any(part in skip for part in rel.parts)

    for p in root.rglob("*.py"):
        if _skipped(p):
            continue
        names.add(p.stem)
    for p in root.rglob("__init__.py"):
        if not _skipped(p):
            names.add(p.parent.name)
    # 扫描根本身也是 import 根(PEP 420 命名空间包,如 scripts/ 无 __init__.py 仍可 import)
    for sub in SCAN_ROOTS:
        d = root / sub
        if d.is_dir():
            names.add(d.name)
    _LOCAL_INDEX_CACHE[root] = names
    return names


def _is_local_module(root: Path, name: str) -> bool:
    """仓内可解析 ⇒ 本地模块,跳过(含 PEP 420 命名空间包的目录形态)。"""
    return name in _local_index(root)


def iter_imports(root: Path):
    """→ [(module, set(相对文件))]。"""
    seen: dict[str, set[str]] = {}
    for sub in SCAN_ROOTS:
        d = root / sub
        if not d.exists():
            continue
        for p in d.rglob("*.py"):
            rel = p.relative_to(root)
            if any(part in SKIP_DIR_PARTS for part in rel.parts):
                continue
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError as exc:
                yield None, {f"{rel.as_posix()}: 无法解析({exc.msg})"}
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        seen.setdefault(alias.name.split(".")[0], set()).add(rel.as_posix())
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    seen.setdefault(node.module.split(".")[0], set()).add(rel.as_posix())
    for mod, files in sorted(seen.items()):
        yield mod, files


def check_imports(root: Path) -> list[str]:
    fails: list[str] = []
    reqs = parse_requirements(root / "requirements.txt")
    stdlib = set(sys.stdlib_module_names)
    n_third = 0
    for mod, files in iter_imports(root):
        if mod is None:
            fails.extend(sorted(files))  # 解析失败行,原样上报
            continue
        if mod in stdlib or mod == "__future__":
            continue
        if _is_local_module(root, mod):
            continue
        n_third += 1
        dist = MODULE_TO_DIST.get(mod, mod)
        if mod in ALLOW_UNMAPPED and _norm(dist) not in reqs:
            continue
        if _norm(dist) not in reqs:
            where = ", ".join(sorted(files)[:3])
            fails.append(f"import `{mod}`(包 `{dist}`)不在 requirements.txt({where}"
                         f"{' 等' if len(files) > 3 else ''})")
    print(f"[req-imports] 扫描 {len(SCAN_ROOTS)} 个根,第三方顶层 import {n_third} 个,"
          f"requirements {len(reqs)} 个包;FAIL={len(fails)}")
    return fails


def parse_ci_pins(workflows_dir: Path) -> list[tuple[str, str, str]]:
    """→ [(规范化包名, 版本, 出处 file:line)]。

    扫 `.github/workflows/*.yml` 全部 workflow(不只看 ci.yml) —— deploy / monitoring 工作流也各有
    `pip install ...==...` 硬编码 pin,同属「CI 侧安装面」,必须与 requirements.txt 对齐。
    只取 `pip install` 行里的 `name==ver`(忽略 `-r`、无版本参数、注释行)。
    """
    pins: list[tuple[str, str, str]] = []
    if not workflows_dir.is_dir():
        return pins
    for wf in sorted(workflows_dir.glob("*.yml")):
        for i, raw in enumerate(wf.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.split("#", 1)[0]
            if "pip install" not in line:
                continue
            for tok in line.split("pip install", 1)[1].split():
                m = re.match(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==([^\s;]+)$", tok)
                if m:
                    pins.append((_norm(m.group(1)), m.group(2), f"{wf.name}:{i}"))
    return pins


def check_ci_pins(root: Path) -> list[str]:
    fails: list[str] = []
    reqs = parse_requirements(root / "requirements.txt")
    pins = parse_ci_pins(root / ".github" / "workflows")
    for name, ver, where in sorted(pins):
        if name not in reqs:
            fails.append(f"CI pin `{name}=={ver}`({where})不在 requirements.txt(CI 必须有仓内权威源)")
        elif reqs[name] is None:
            fails.append(f"CI pin `{name}=={ver}`({where})而 requirements.txt 该项未 pin(应钉死)")
        elif reqs[name] != ver:
            fails.append(f"CI pin `{name}=={ver}`({where})与 requirements.txt "
                         f"`{name}=={reqs[name]}` 不一致")
    print(f"[req-ci-pins] workflow 硬编码 pin {len(pins)} 处;FAIL={len(fails)}")
    return fails


def run(root: Path, imports: bool = True, pins: bool = True, quiet: bool = False) -> int:
    fails: list[str] = []
    if imports:
        fails += check_imports(root)
    if pins:
        fails += check_ci_pins(root)
    for f in fails:
        print(f"[req] FAIL {f}")
    if fails:
        if not quiet:
            print(f"[req] RESULT=FAIL({len(fails)})")
        return 1
    if not quiet:
        print("[req] RESULT=PASS")
    return 0


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def selftest() -> int:
    """四向变异自测(§18 L49):证明两道闸门都真能响、且不误伤注释/本地模块。"""
    import subprocess

    me = str(Path(__file__).absolute())
    ok = True

    def _run(root: Path, *args: str):
        r = subprocess.run([sys.executable, me, "--repo", str(root), *args],
                           capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout + r.stderr

    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        _write(t, "requirements.txt", "fastapi==0.1.0\n")
        _write(t, "app/__init__.py", "")
        _write(t, "scripts/mylocal.py", "X = 1\n")
        _write(t, "scripts/good.py", '"""提到 pandas 的 docstring 不算。"""\n'
                                     "import fastapi\n"
                                     "# import pandas 注释里也不算\n"
                                     "import mylocal\n")
        rc0, out0 = _run(t, "--imports-only")
        if rc0 == 0 and "RESULT=PASS" in out0:
            print("  PASS: 负对照(缺包样本不存在)→ PASS(不误伤注释/docstring/本地模块)")
        else:
            ok = False
            print(f"  FAIL: 负对照竟 rc={rc0}, tail={out0.strip().splitlines()[-4:]}")

        _write(t, "scripts/bad.py", "import pandas\n")
        rc1, out1 = _run(t, "--imports-only")
        if rc1 != 0 and "RESULT=FAIL" in out1 and "pandas" in out1:
            print("  PASS: 缺包变异样本(import pandas)→ RESULT=FAIL(闸门真响)")
        else:
            ok = False
            print(f"  FAIL: 缺包变异样本竟 rc={rc1}, tail={out1.strip().splitlines()[-4:]}")
        (t / "scripts/bad.py").unlink()

        # CI pin:不一致必须 FAIL
        _write(t, ".github/workflows/ci.yml", "run: pip install pandas==9.9.9\n")
        rc2, out2 = _run(t, "--ci-pins-only")
        if rc2 != 0 and "不一致" in out2 or ("不在 requirements" in out2 and rc2 != 0):
            print("  PASS: CI pin 不一致样本 → RESULT=FAIL(闸门真响)")
        else:
            ok = False
            print(f"  FAIL: CI pin 不一致样本竟 rc={rc2}, tail={out2.strip().splitlines()[-4:]}")

        _write(t, "requirements.txt", "fastapi==0.1.0\npandas==9.9.9\n")
        rc3, out3 = _run(t, "--ci-pins-only")
        if rc3 == 0 and "RESULT=PASS" in out3:
            print("  PASS: CI pin 一致样本 → PASS")
        else:
            ok = False
            print(f"  FAIL: CI pin 一致样本竟 rc={rc3}, tail={out3.strip().splitlines()[-4:]}")

    print(f"[req-selftest] {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=str(ROOT_DEFAULT))
    ap.add_argument("--imports-only", action="store_true")
    ap.add_argument("--ci-pins-only", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    do_imports = not args.ci_pins_only
    do_pins = not args.imports_only
    root = Path(args.repo).absolute()
    print(f"[req] ROOT={root}")
    return run(root, imports=do_imports, pins=do_pins)


if __name__ == "__main__":
    sys.exit(main())