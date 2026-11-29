#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""systemd unit 的 REPO / GIT_REPO 环境面只读审计器(#384 批3,设计 §2.3)。

背景
----
`scripts/lib/repo_paths.sh` 让 shell 脚本在 unit env 丢失时也能按布局自愈;python 脚本
没有这层兜底,必须由 unit 显式给 `REPO`/`GIT_REPO`(或例外表登记)。此前没有任何机制
检查这件事 —— unit env 少一行只能在生产上表现为「读错树/报错」时才被发现。

四规则(只读,不改任何 unit)
--------------------------
R1  执行 `.sh` 的 unit:要么 `REPO`+`GIT_REPO` 齐;要么该脚本自身 source
    `lib/repo_paths.sh` 且调用 `resolve_repo`(推导证明,FOF 两单元即此形态)。
R2  直调 python 的 unit(ExecStart 含 `.py`):必须 `REPO`+`GIT_REPO`;否则登记例外。
R3  别名 env(`OPS_CODE_ROOT`/`CODE`/`TRADE_DIR`)已登记映射到「代码根=GIT_REPO」;
    用了别名却没给 canonical `GIT_REPO` ⇒ FAIL(先登记、后改名,不一把梭)。
R4  恒在自检(防 §18 L49 空转):每次运行都喂一个内嵌标准坏样本,必须判 FAIL;
    判不出就 exit 3,拒绝输出「全部通过」。

例外表
------
`KNOWN_EXCEPTIONS` 逐条登记,只有「冻结面」才许进,**条目只减不增**(设计 §3:
`trade-sim-trade@.service` 全绝对路径、改 env 收益低风险高)。新增条目须主控/用户拍板,
且明确写在条目说明里;`scripts/tests/test_384_check_unit_repo_env.py` 锁住当前条目集。

用法
----
  python3 scripts/check_unit_repo_env.py                    # 默认 /etc/systemd/system(云上只读)
  python3 scripts/check_unit_repo_env.py --units-dir DIR    # CI/fixture
  python3 scripts/check_unit_repo_env.py --selftest         # 变异自检(负对照 + 两个变异必红)

出口码:0 = 全部通过;1 = 有 unit 不满足规则;2 = 参数/目录错误;3 = 审计器自检失效。
"""

from __future__ import annotations

import argparse
import shlex
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UNITS_DIR = Path("/etc/systemd/system")

ALIAS_TO_CANONICAL = {
    "OPS_CODE_ROOT": "GIT_REPO",
    "CODE": "GIT_REPO",
    "TRADE_DIR": "GIT_REPO",
}

# 冻结例外:条目只减不增(设计 §3 冻结面)。
KNOWN_EXCEPTIONS = {
    "trade-sim-trade@.service": (
        "冻结例外(设计 §3):云上单点模板,ExecStart 全绝对路径,改 env 收益低/风险高"
    ),
}

# R4 内嵌坏样本:直调 python、无任何 repo env —— 必须被判 FAIL。
SELFTEST_BAD_UNIT = """\
[Unit]
Description=R4 embedded bad sample (must FAIL)

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /home/ubuntu/code/trade-data-signal/scripts/ops_monitor.py --once
"""


class UnitReport:
    def __init__(self, name: str, problems: list[str], notes: list[str]):
        self.name = name
        self.problems = problems
        self.notes = notes

    @property
    def ok(self) -> bool:
        return not self.problems


def parse_env(text: str) -> dict[str, str]:
    """解析 `Environment=K=V ...` 行(支持一行多赋值、引号,按 systemd 语义)。"""
    env: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("Environment="):
            continue
        value = line[len("Environment="):]
        try:
            tokens = shlex.split(value)
        except ValueError:
            tokens = value.split()
        for tok in tokens:
            if "=" in tok:
                k, v = tok.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def parse_exec_start(text: str) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("ExecStart="):
            return line[len("ExecStart="):].strip()
    return ""


def _split_exec_tokens(exec_start: str) -> list[str]:
    value = exec_start
    if value[:1] in ("-", "@", "+", "!"):
        value = value[1:]
    try:
        return shlex.split(value)
    except ValueError:
        return value.split()


def classify_exec(exec_start: str) -> tuple[list[str], list[str]]:
    """返回 (shell 脚本目标, python 目标)。sh -c '...' 内嵌命令也会被 token 化覆盖。"""
    shells: list[str] = []
    pys: list[str] = []
    for tok in _split_exec_tokens(exec_start):
        base = tok.split("=", 1)[-1] if tok.startswith("--") else tok
        if base.endswith(".sh"):
            shells.append(base)
        elif base.endswith(".py"):
            pys.append(base)
    return shells, pys


def _resolve_script(path: str) -> Path | None:
    """脚本路径:绝对路径原样;相对路径按仓库根解析(fixture/CI 用)。"""
    p = Path(path)
    if not p.is_absolute():
        p = REPO_ROOT / p
    return p if p.is_file() else None


def _script_self_heals(path: str) -> bool:
    """脚本是否 source lib/repo_paths.sh 且调 resolve_repo(= 推导证明)。"""
    script = _resolve_script(path)
    if script is None:
        return False
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "lib/repo_paths.sh" in text and "resolve_repo" in text


def audit_unit(name: str, text: str) -> UnitReport:
    problems: list[str] = []
    notes: list[str] = []

    if name in KNOWN_EXCEPTIONS:
        return UnitReport(name, [], [f"例外(冻结):{KNOWN_EXCEPTIONS[name]}"])

    env = parse_env(text)
    exec_start = parse_exec_start(text)
    shells, pys = classify_exec(exec_start)
    has_repo = bool(env.get("REPO", "").strip())
    has_git = bool(env.get("GIT_REPO", "").strip())
    pair = has_repo and has_git

    # R3 别名登记:用了别名却没给 canonical GIT_REPO ⇒ FAIL(映射已登记,必须先补 canonical)
    for alias, canonical in ALIAS_TO_CANONICAL.items():
        if env.get(alias, "").strip() and not env.get(canonical, "").strip():
            problems.append(
                f"R3 使用了已登记别名 {alias}(语义={canonical})但缺 canonical "
                f"Environment={canonical}=(先登记、后改名;或按冻结面登记例外)"
            )

    if not shells and not pys:
        problems.append(f"R3/R2 无法识别的 ExecStart 形态: {exec_start!r}")
        return UnitReport(name, problems, notes)

    if pys:
        if pair:
            notes.append("R2 直调 python:REPO+GIT_REPO 齐")
        else:
            missing = [k for k, ok in (("REPO", has_repo), ("GIT_REPO", has_git)) if not ok]
            problems.append(f"R2 直调 python 但缺 {'+'.join(missing)}(或登记例外)")

    if shells:
        if pair:
            notes.append("R1 执行 .sh:REPO+GIT_REPO 齐")
        else:
            unproven = [s for s in shells if not _script_self_heals(s)]
            if unproven:
                missing = [k for k, ok in (("REPO", has_repo), ("GIT_REPO", has_git)) if not ok]
                problems.append(
                    f"R1 执行 .sh 但缺 {'+'.join(missing)},且脚本无 lib/repo_paths.sh+resolve_repo "
                    f"推导证明: {', '.join(unproven)}"
                )
            else:
                notes.append("R1 执行 .sh:脚本 source lib + resolve_repo(推导证明)")

    if not pair and has_repo != has_git:
        notes.append("半对 canonical(仅 REPO 或仅 GIT_REPO):当前靠推导/证明放行,建议补齐")

    return UnitReport(name, problems, notes)


def collect_unit_files(units_dir: Path) -> list[Path]:
    return sorted(
        p for p in units_dir.iterdir()
        if p.is_file() and p.name.startswith("trade-") and p.name.endswith(".service")
    )


def run_audit(units_dir: Path, verbose: bool = True) -> int:
    if not units_dir.is_dir():
        print(f"✗ unit 目录不存在: {units_dir}", file=sys.stderr)
        return 2
    files = collect_unit_files(units_dir)
    if not files:
        print(f"✗ {units_dir} 下没有 trade-*.service(目录不对?)", file=sys.stderr)
        return 2

    reports = [audit_unit(p.name, p.read_text(encoding="utf-8", errors="replace")) for p in files]
    failed = [r for r in reports if not r.ok]
    ok = [r for r in reports if r.ok]

    # 例外表陈旧提醒(不判 FAIL:fixture 目录天然不含云上例外单元)
    present = {p.name for p in files}
    for name in KNOWN_EXCEPTIONS:
        if name not in present:
            print(f"INFO 例外条目在 {units_dir} 未找到(可能只存在于云上): {name}")

    if verbose:
        for r in reports:
            mark = "PASS" if r.ok else "FAIL"
            print(f"[{mark}] {r.name}")
            for n in r.notes:
                print(f"       · {n}")
            for p in r.problems:
                print(f"       ✗ {p}")

    print(f"\n审计结果:单元 {len(reports)} 个,PASS {len(ok)},FAIL {len(failed)}")
    if failed:
        print("FAIL 清单: " + ", ".join(r.name for r in failed))
        return 1
    return 0


def _write_units(path: Path, units: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    for name, text in units.items():
        (path / name).write_text(text, encoding="utf-8")


def _fixture_units(src: Path) -> dict[str, str]:
    return {
        p.name: p.read_text(encoding="utf-8", errors="replace")
        for p in collect_unit_files(src)
    }


def _strip_env(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.strip().startswith("Environment=")
    ) + "\n"


def run_selftest(fixture_dir: Path) -> int:
    """负对照 + 变异自检:好样本必须 PASS,删 env / 删推导证明必须 FAIL。"""
    failures: list[str] = []

    if not fixture_dir.is_dir() or not collect_unit_files(fixture_dir):
        print(f"✗ --selftest 需要 fixture 目录: {fixture_dir}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="unit_repo_env_selftest_") as tmp:
        tmp_path = Path(tmp)

        # 1) 负对照:fixture 原样必须 PASS
        base = tmp_path / "base"
        _write_units(base, _fixture_units(fixture_dir))
        rc = run_audit(base, verbose=False)
        print(f"selftest ① 负对照(fixture 原样):rc={rc} {'OK' if rc == 0 else 'FAIL'}")
        if rc != 0:
            failures.append("负对照 fixture 未通过(好样本被误判)")

        # 2) 变异 A:删掉「靠 env 通过」单元的 Environment 行 ⇒ 必须 FAIL
        mut_env_units = _fixture_units(fixture_dir)
        target = "trade-fixture-env-ok.service"
        if target not in mut_env_units:
            failures.append(f"变异 A 找不到 fixture {target}")
        else:
            mut_env_units[target] = _strip_env(mut_env_units[target])
            mut_env = tmp_path / "mut_env"
            _write_units(mut_env, mut_env_units)
            rc = run_audit(mut_env, verbose=False)
            print(f"selftest ② 变异(删 {target} 的 env):rc={rc} {'OK' if rc == 1 else 'FAIL'}")
            if rc != 1:
                failures.append(f"变异 A 未判红({target} 删 env 后 rc={rc})")

        # 3) 变异 B:把「靠推导通过」单元的脚本证明删掉 ⇒ R1 必须判 FAIL 且点名「推导证明」
        mut_lib_units = _fixture_units(fixture_dir)
        lib_unit = "trade-fixture-lib-ok.service"
        if lib_unit not in mut_lib_units:
            failures.append(f"变异 B 找不到 fixture {lib_unit}")
        else:
            mutated = mut_lib_units[lib_unit].replace(
                "scripts/tests/fixtures/units/scripts/run_with_lib.sh",
                "scripts/tests/fixtures/units/scripts/no_such_script.sh",
            )
            report = audit_unit(lib_unit, mutated)
            hit_proof = any("推导证明" in p for p in report.problems)
            print(
                f"selftest ③ 变异(删推导证明脚本):{'OK' if (not report.ok and hit_proof) else 'FAIL'}"
            )
            if report.ok or not hit_proof:
                failures.append(
                    f"变异 B 未按 R1 判红({lib_unit} 失去推导证明后 "
                    f"ok={report.ok}, problems={report.problems})"
                )

    if failures:
        print("\n✗ selftest FAIL:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\n✓ selftest PASS(负对照 + 两个变异均按预期)")
    return 0


def _embedded_selfcheck() -> int:
    """R4 恒在自检:内嵌坏样本必须被判 FAIL,否则审计器空转(§18 L49)。"""
    report = audit_unit("trade-selftest-bad.service", SELFTEST_BAD_UNIT)
    if report.ok:
        print(
            "✗ R4 恒在自检失效:内嵌坏样本(直调 python 且无 REPO/GIT_REPO)被判 PASS —— "
            "审计器空转,拒绝输出通过结果(§18 L49)。",
            file=sys.stderr,
        )
        return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="systemd unit 的 REPO/GIT_REPO 环境面只读审计(#384 批3)"
    )
    ap.add_argument("--units-dir", default=str(DEFAULT_UNITS_DIR),
                    help=f"unit 目录(默认 {DEFAULT_UNITS_DIR};CI 用 fixture)")
    ap.add_argument("--selftest", action="store_true",
                    help="变异自检(负对照 + 删 env / 删推导证明两个变异必红)")
    ap.add_argument("--quiet", action="store_true", help="只打汇总")
    args = ap.parse_args(argv)

    rc = _embedded_selfcheck()
    if rc != 0:
        return rc

    if args.selftest:
        fixture = REPO_ROOT / "scripts" / "tests" / "fixtures" / "units"
        return run_selftest(fixture)

    return run_audit(Path(args.units_dir), verbose=not args.quiet)


if __name__ == "__main__":
    sys.exit(main())
