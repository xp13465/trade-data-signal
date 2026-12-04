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
    `ExecStart=/bin/sh -c 'exec <venv-python> <脚本> ...'` 包装形态(2026-12-04 补,云上
    `trade-sim-reconcile` 即此形),按以下严格口径剥壳(2026-12-04 返修,复审 P0):
    - **任何** `sh|bash|dash` 带 `-c`(含 `-ec`/`-xc` 等短选项簇、`/usr/bin/env KEY=V 前缀`)都剥壳;
      前缀只允许绝对路径 `env` + KEY=VALUE,其他包装器/额外 argv(`sh -c '...' argv0`)一律 FAIL;
    - 内层必须是**恰好一条简单命令** `exec <绝对路径解释器> <单个脚本> [参数]`;
      含 `; & && || | > <` 控制符/重定向、反引号、不闭合替换 ⇒ FAIL(参数内 `$(...)`/`${...}`
      先掩掉再扫,真实 reconcile 依赖);
    - 多个脚本参数、`exec .sh`、解释器非项目 `.venv/bin/python*`、仓内脚本不存在 ⇒ FAIL;
    - 剥壳任何不确定形态一律 FAIL,不回落宽松 classify、不静默 PASS。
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
  python3 scripts/check_unit_repo_env.py --selftest         # 变异自检(负对照 + 六个变异必红)

出口码:0 = 全部通过;1 = 有 unit 不满足规则;2 = 参数/目录错误;3 = 审计器自检失效。
"""

from __future__ import annotations

import argparse
import re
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

# R4 正向样本:sh -c 'exec <venv-python> <仓内脚本>' 包装 + repo env 齐 —— 必须 PASS。
# 若剥壳逻辑被改坏(退回「无法识别」),R4 会判审计器失效而不是静默全绿。
SELFTEST_SHELL_C_GOOD_UNIT = """\
[Unit]
Description=R4 embedded sh -c wrapper good sample (must PASS)

[Service]
Type=oneshot
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
ExecStart=/bin/sh -c 'exec /home/ubuntu/code/trade-data/.venv/bin/python scripts/ops_monitor.py --once'
"""

# R4 坏样本:sh -c 内层不是 exec(纯 shell 形态)—— 必须判 FAIL(拒绝放行)。
SELFTEST_SHELL_C_NO_EXEC_UNIT = """\
[Unit]
Description=R4 embedded sh -c without exec sample (must FAIL)

[Service]
Type=oneshot
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
ExecStart=/bin/sh -c 'python scripts/ops_monitor.py --once'
"""

# R4 坏样本:sh -c 内层带 `&&` 第二条命令 —— 必须判 FAIL(控制符)。
SELFTEST_SHELL_C_CHAINED_UNIT = """\
[Unit]
Description=R4 embedded sh -c chained command sample (must FAIL)

[Service]
Type=oneshot
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
ExecStart=/bin/sh -c 'exec /home/ubuntu/code/trade-data/.venv/bin/python scripts/ops_monitor.py && rm -rf /tmp/x'
"""

# R4 坏样本:sh -c 后挂额外 argv(`... ' sh` 或 `... ' /path/x.py`)—— 必须判 FAIL。
SELFTEST_SHELL_C_EXTRA_ARGV_UNIT = """\
[Unit]
Description=R4 embedded sh -c extra argv sample (must FAIL)

[Service]
Type=oneshot
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
ExecStart=/bin/sh -c 'exec /home/ubuntu/code/trade-data/.venv/bin/python scripts/ops_monitor.py' /tmp/evil.py
"""

VENV_PYTHON_RE = re.compile(r"python(3(\.\d+)?)?$")
PY_INTERP_RE = VENV_PYTHON_RE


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


def classify_exec(exec_start: str) -> tuple[list[str], list[str], list[str]]:
    """非 `sh -c` 形态:只认「绝对路径 python 解释器 + .py」或「shell/.sh + .sh 脚本」。

    返回 (shell 脚本, python 脚本, 问题列表)。不再「扫到某个 token 以 .py/.sh 结尾就算数」
    ——旧口径下 `/usr/bin/echo x.py` 或 `sh -c '...' x.py` 都能混过(2026-12-04 返修,复审 P0)。
    sh -c 包装必须先经 `_split_shell_c` 剥壳,不在这里处理。
    """
    tokens = _split_exec_tokens(exec_start)
    if not tokens:
        return [], [], [f"R3/R2 ExecStart 为空: {exec_start!r}"]
    first = tokens[0]
    base = Path(first).name
    shells: list[str] = []
    pys: list[str] = []
    problems: list[str] = []

    if first.endswith(".sh"):
        shells = [first]
    elif PY_INTERP_RE.fullmatch(base) and Path(first).is_absolute():
        pys = [tok for tok in tokens[1:] if tok.endswith(".py")]
        if not pys:
            problems.append(f"R2 直调 python 但找不到 .py 脚本参数: {exec_start!r}")
    elif base in SHELL_NAMES:
        non_flags = [tok for tok in tokens[1:] if not tok.startswith("-")]
        if non_flags and non_flags[0].endswith(".sh"):
            shells = [non_flags[0]]
        else:
            problems.append(
                f"R1 shell 形态无法静态识别(无 -c、且第一个非选项参数不是 .sh): {exec_start!r}"
            )
    else:
        problems.append(
            f"R3/R2 无法识别的 ExecStart 形态(首命令不是绝对路径 python / shell / .sh): {exec_start!r}"
        )
    return shells, pys, problems


SHELL_NAMES = frozenset({"sh", "bash", "dash"})
C_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")   # -c / -ec / -xc …
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# shell 控制符/重定向:内层只允许一条简单命令(命令替换 $(...) / ${...} 先掩掉再扫)。
CTRL_CHARS = ";&|<>`\n"


def _split_shell_c(exec_start: str) -> tuple[str | None, list[str], list[str]] | None:
    """识别「任何 shell 带 -c」形态 ⇒ (内层命令, 前缀 token, 额外 argv);非 -c 形态返回 None。

    覆盖:直接 `sh|bash|dash -c`、`/usr/bin/env ... sh -c`、`-ec`/`-xc` 等短选项簇、
    `sh -c '...' argv0`(额外 argv 由调用方判 FAIL)。不再要求恰好 3 token,也不给
    「顶层某个 token 恰好以 .py 结尾」的旁路留口子(2026-12-04 返修,复审 P0)。
    """
    tokens = _split_exec_tokens(exec_start)
    for i, tok in enumerate(tokens):
        if Path(tok).name not in SHELL_NAMES:
            continue
        for j in range(i + 1, len(tokens)):
            if C_FLAG_RE.match(tokens[j]):
                has_inner = j + 1 < len(tokens)
                inner = tokens[j + 1] if has_inner else None
                extra = tokens[j + 2:] if has_inner else []
                return inner, tokens[:i], extra
        return None  # shell 无 -c(如 `bash script.sh`)⇒ 走原 R1 判定
    return None


def _is_venv_python(tok: str) -> bool:
    """`.../.venv/bin/python|python3|python3.x`(绝对路径)。"""
    p = Path(tok)
    return (
        p.is_absolute()
        and VENV_PYTHON_RE.fullmatch(p.name) is not None
        and p.parent.name == "bin"
        and p.parent.parent.name == ".venv"
    )


def _mask_substitutions(text: str) -> str | None:
    """把 `$(...)` / `${...}` 整体替换成占位符后再扫控制符;不闭合/反引号返回 None(拒绝)。"""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "`":
            return None
        if ch == "$" and i + 1 < n and text[i + 1] in "({":
            opener = text[i + 1]
            closer = ")" if opener == "(" else "}"
            depth = 0
            j = i + 1
            while j < n:
                if text[j] == opener:
                    depth += 1
                elif text[j] == closer:
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j >= n:
                return None
            out.append("_SUB_")
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _validate_wrapper_prefix(prefix: list[str]) -> list[str]:
    """前缀只允许 `/usr/bin/env` + KEY=VALUE 赋值;其他包装器(nice/timeout/…)一律拒绝。"""
    if not prefix:
        return []
    if Path(prefix[0]).name != "env" or not Path(prefix[0]).is_absolute():
        return [
            f"R3 sh -c 包装前缀不是 /usr/bin/env: {prefix[0]!r}"
            "(其他包装器无法静态校验 ⇒ 拒绝放行)"
        ]
    bad = [tok for tok in prefix[1:] if not ENV_ASSIGN_RE.match(tok)]
    if bad:
        return ["R3 /usr/bin/env 前缀只允许 KEY=VALUE 赋值: " + ", ".join(repr(t) for t in bad)]
    return []


def _classify_shell_c(inner: str | None) -> tuple[list[str], list[str], list[str]]:
    """剥 sh -c 壳后按内层命令归类,返回 (shell 脚本, python 脚本, 问题列表)。

    拒绝而不静默:内层必须是「`exec` + 绝对路径解释器 + 恰好一个脚本 + 参数」这一条简单命令;
    出现 shell 控制符/重定向、命令替换不闭合、反引号、多个脚本、`.sh` 直调或多条命令 ⇒ 判 FAIL。
    """
    if inner is None:
        return [], [], ["R3 sh -c 缺少内层命令(拒绝放行)"]
    if not inner.strip():
        return [], [], ["R3 sh -c 内层命令为空(拒绝放行)"]
    masked = _mask_substitutions(inner)
    if masked is None:
        return [], [], [
            f"R3 sh -c 内层命令替换形态不支持(反引号/括号不闭合,拒绝放行): {inner!r}"
        ]
    for ch in masked:
        if ch in CTRL_CHARS:
            return [], [], [
                f"R3 sh -c 内层含 shell 控制符/重定向 {ch!r}(只允许一条简单命令,拒绝放行)"
            ]
    try:
        tokens = shlex.split(inner)
    except ValueError:
        return [], [], [f"R3 sh -c 内层命令无法解析: {inner!r}"]
    if not tokens or tokens[0] != "exec":
        return [], [], [
            "R3 sh -c 内层不是简单 `exec <命令>` 形态(嵌套 shell/控制流无法静态校验 "
            "⇒ 拒绝放行;请改成直调或 `exec <绝对路径 venv-python> <脚本>` 包装)"
        ]
    cmd = tokens[1:]
    if not cmd:
        return [], [], ["R3 sh -c 内层 `exec` 后没有命令"]

    problems: list[str] = []
    interpreter = cmd[0]
    scripts = [tok for tok in cmd[1:] if tok.endswith((".py", ".sh"))]
    shells = [s for s in scripts if s.endswith(".sh")]
    pys = [s for s in scripts if s.endswith(".py")]

    if not Path(interpreter).is_absolute():
        problems.append(f"R3 sh -c 内层解释器不是绝对路径: {interpreter!r}")
    if interpreter.endswith((".py", ".sh")) or len(scripts) != 1:
        problems.append(
            f"R3 sh -c 内层不是「解释器 + 单个脚本」形态(脚本={scripts!r},拒绝放行): {inner!r}"
        )
    if shells:
        problems.append(
            f"R3 sh -c 内层不允许 exec .sh 脚本({shells!r});请直调走 R1 或改 python 入口"
        )
    if pys and not _is_venv_python(interpreter):
        problems.append(
            f"R2 sh -c 内层解释器非项目 venv python: {interpreter!r}"
            "(期望 .../.venv/bin/python*;非 venv 解释器不保证读到 trade-data 主库/依赖)"
        )
    # 内层脚本存在性:只判「能解析到本仓」的路径(相对路径按仓库根);仓外云上绝对路径本地
    # 无法验证,不误判(与 R2 只看 env 的口径一致)。
    for script in scripts:
        p = Path(script)
        if p.is_absolute() and REPO_ROOT not in p.parents:
            continue
        if _resolve_script(script) is None:
            problems.append(f"R3 sh -c 内层脚本不存在: {script!r}")

    return shells, pys, problems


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
    wrapper = _split_shell_c(exec_start)
    exec_problems: list[str] = []
    if wrapper is not None:
        inner, prefix, extra = wrapper
        shells, pys, wrapper_problems = _classify_shell_c(inner)
        wrapper_problems = _validate_wrapper_prefix(prefix) + wrapper_problems
        if extra:
            wrapper_problems.append(
                f"R3 sh -c 内层命令后有不属于它的额外参数(拒绝放行): {extra}"
            )
        if wrapper_problems:
            # 剥壳任何不确定/不安全形态一律 FAIL:不回落宽松 classify,不静默放过。
            return UnitReport(name, wrapper_problems, notes)
        notes.append("R3 sh -c 包装:已剥壳,按内层命令做 R1/R2 校验")
    else:
        shells, pys, exec_problems = classify_exec(exec_start)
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

    if wrapper is None and exec_problems:
        problems.extend(exec_problems)
        return UnitReport(name, problems, notes)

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

        # 4) 变异 C:sh -c 内层不是 exec(纯 shell) ⇒ 必须 FAIL(拒绝放行,不许静默通过)
        report = audit_unit("trade-selftest-shellc-noexec.service", SELFTEST_SHELL_C_NO_EXEC_UNIT)
        hit_exec = any("exec" in p for p in report.problems)
        print(f"selftest ④ 变异(sh -c 内层无 exec):{'OK' if (not report.ok and hit_exec) else 'FAIL'}")
        if report.ok or not hit_exec:
            failures.append(
                f"变异 C 未判红(sh -c 内层无 exec 后 ok={report.ok}, problems={report.problems})"
            )

        # 5) 变异 D:sh -c 内层解释器非 venv ⇒ 必须 FAIL 且点名 venv
        mutated = SELFTEST_SHELL_C_GOOD_UNIT.replace(
            "/home/ubuntu/code/trade-data/.venv/bin/python", "/usr/bin/python3"
        )
        report = audit_unit("trade-selftest-shellc-nonvenv.service", mutated)
        hit_venv = any("venv" in p for p in report.problems)
        print(f"selftest ⑤ 变异(sh -c 内层解释器非 venv):{'OK' if (not report.ok and hit_venv) else 'FAIL'}")
        if report.ok or not hit_venv:
            failures.append(
                f"变异 D 未判红(sh -c 内层解释器非 venv 后 ok={report.ok}, problems={report.problems})"
            )

        # 6) 变异 E:sh -c 内层 `&&` 串第二条命令 ⇒ 必须 FAIL 并点名控制符
        report = audit_unit("trade-selftest-shellc-chained.service", SELFTEST_SHELL_C_CHAINED_UNIT)
        hit_ctrl = any("控制符" in p for p in report.problems)
        print(f"selftest ⑥ 变异(sh -c 内层 && 链路):{'OK' if (not report.ok and hit_ctrl) else 'FAIL'}")
        if report.ok or not hit_ctrl:
            failures.append(
                f"变异 E 未判红(sh -c 内层 && 后 ok={report.ok}, problems={report.problems})"
            )

        # 7) 变异 F:sh -c 后挂额外 argv(复审实测的旁路形态)⇒ 必须 FAIL
        report = audit_unit("trade-selftest-shellc-extraargv.service", SELFTEST_SHELL_C_EXTRA_ARGV_UNIT)
        hit_extra = any("额外参数" in p for p in report.problems)
        print(f"selftest ⑦ 变异(sh -c 后额外 argv):{'OK' if (not report.ok and hit_extra) else 'FAIL'}")
        if report.ok or not hit_extra:
            failures.append(
                f"变异 F 未判红(sh -c 额外 argv 后 ok={report.ok}, problems={report.problems})"
            )

    if failures:
        print("\n✗ selftest FAIL:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\n✓ selftest PASS(负对照 + 六个变异均按预期)")
    return 0


def _embedded_selfcheck() -> int:
    """R4 恒在自检:内嵌坏样本必须被判 FAIL,否则审计器空转(§18 L49)。

    另加正向样本:sh -c 'exec <venv-python> <仓内脚本>' 包装必须 PASS —— 剥壳逻辑被改坏
    (退回「无法识别」)时当场判审计器失效,而不是把 51 个云上 unit 判成 50 PASS。
    """
    good_wrapper = audit_unit("trade-selftest-shellc-good.service", SELFTEST_SHELL_C_GOOD_UNIT)
    if not good_wrapper.ok:
        print(
            "✗ R4 恒在自检失效:内嵌 sh -c 包装好样本被判 FAIL —— 剥壳支持退化,"
            f"problems={good_wrapper.problems}",
            file=sys.stderr,
        )
        return 3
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
