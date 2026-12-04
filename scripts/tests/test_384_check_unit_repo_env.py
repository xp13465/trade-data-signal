#!/usr/bin/env python3
"""#384 批3 unit env 审计器 + 生成源一致性契约(设计 §2.3)。

覆盖:
  1. `check_unit_repo_env.py --units-dir scripts/tests/fixtures/units` → PASS;
  2. `--selftest` → 负对照 + 四个变异均按预期(判别力关);
  3. R4 恒在自检:内嵌坏样本必判 FAIL(§18 L49 防空转);
  4. 例外表冻结:当前条目集 == baseline(条目只减不增);
  5. 文档生成源一致性:4 个补齐 unit 的 ini 块必须带 REPO+GIT_REPO;
     `trade-sim-trade@` 明确登记为冻结例外;`gen_systemd_units.py` 仍可解析。
  6. shell 包装「默认拒绝 + 显式例外」(2026-12-04 二轮复审后换方案):未登记 sh -c 一律 FAIL;
     唯一登记 unit(`trade-sim-reconcile.service`)整串精确匹配 PASS,改一字符/换路径/换序/
     `$()` 内控制符/`sh evil.sh -c`/`--`/wrapper `-c|-m`/`/tmp/env` 全部 FAIL;
     云上快照(`docs/deploy/systemd-units-cloud-snapshot.txt`)52 个 service 全部 PASS。
零网络、只读文本,不执行任何 unit/业务脚本(L50 探针 static-only)。
"""
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent   # scripts/tests -> 仓库根
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))

import check_unit_repo_env as cur  # noqa: E402
import gen_systemd_units as gsu  # noqa: E402

FIXTURES = SCRIPTS / "tests" / "fixtures" / "units"

PATCHED_UNITS = (
    "trade-fof-nav-collect.service",
    "trade-fof-nav-backfill.service",
    "trade-ops-monitor.service",
    "trade-simtrade-export.service",
)


def test_fixture_audit_passes():
    assert cur.run_audit(FIXTURES, verbose=False) == 0


def test_selftest_discriminates():
    assert cur.run_selftest(FIXTURES) == 0


def test_r4_embedded_bad_sample_fails():
    report = cur.audit_unit("trade-selftest-bad.service", cur.SELFTEST_BAD_UNIT)
    assert not report.ok
    assert any("REPO" in p or "GIT_REPO" in p for p in report.problems)


def test_exception_table_frozen():
    """例外表只减不增:增条目要先改 baseline(有意识的代码改动 + 审查)。"""
    baseline = {"trade-sim-trade@.service"}
    assert set(cur.KNOWN_EXCEPTIONS) == baseline


def test_doc_units_carry_canonical_env():
    order, units = gsu.parse_units(str(gsu.default_md_path()))
    assert len(order) >= 90, "gen_systemd_units 应能解析全部 unit(解析退化即红)"
    for name in PATCHED_UNITS:
        assert name in units, f"文档生成源缺 unit: {name}"
        text = "\n".join(units[name])
        assert "Environment=REPO=/home/ubuntu/code/trade-data" in text, name
        assert "Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal" in text, name


def test_sim_trade_template_is_documented_exception():
    order, units = gsu.parse_units(str(gsu.default_md_path()))
    assert "trade-sim-trade@.service" in units
    md = Path(gsu.default_md_path()).read_text(encoding="utf-8")
    assert "已知例外(冻结,不改成 env)" in md
    assert "trade-sim-trade@.service" in md


def test_checker_accepts_generated_doc_units_for_patched_four(tmp_path):
    """用文档生成源里的 4 个补齐 unit 直接喂审计器 → 必须 PASS。"""
    order, units = gsu.parse_units(str(gsu.default_md_path()))
    for name in PATCHED_UNITS:
        (tmp_path / name).write_text(gsu.render_unit(units[name]), encoding="utf-8")
    assert cur.run_audit(tmp_path, verbose=False) == 0


# --- 6. shell 包装:默认拒绝 + 显式例外整串匹配(2026-12-04 二轮复审后换方案)----------


def _unit_with_exec(exec_start):
    return f"""\
[Unit]
Description=fake unit for ExecStart form test

[Service]
Type=oneshot
Environment=REPO=/home/ubuntu/code/trade-data
Environment=GIT_REPO=/home/ubuntu/code/trade-data-signal
ExecStart={exec_start}
"""


REGISTERED_UNIT = "trade-sim-reconcile.service"
REGISTERED_EXEC = cur.SHELL_C_EXCEPTIONS[REGISTERED_UNIT]["exec_start"]


def test_registered_shell_c_passes():
    """唯一登记 unit 的整串精确形态 → PASS,且 note 标出登记例外与复审期限。"""
    report = cur.audit_unit(REGISTERED_UNIT, _unit_with_exec(REGISTERED_EXEC))
    assert report.ok, report.problems
    assert any("登记例外" in n and "2027-06-30" in n for n in report.notes), report.notes


def test_registered_exec_start_one_char_change_fails():
    mutated = REGISTERED_EXEC.replace("--force", "--forc")
    report = cur.audit_unit(REGISTERED_UNIT, _unit_with_exec(mutated))
    assert not report.ok
    assert any("不一致" in p for p in report.problems), report.problems


def test_registered_reordered_args_fail():
    reordered = REGISTERED_EXEC.replace(
        "--date $(date +%%Y%%m%%d) --force", "--force --date $(date +%%Y%%m%%d)"
    )
    assert reordered != REGISTERED_EXEC
    report = cur.audit_unit(REGISTERED_UNIT, _unit_with_exec(reordered))
    assert not report.ok
    assert any("不一致" in p for p in report.problems), report.problems


def test_registered_script_path_change_fails():
    changed = REGISTERED_EXEC.replace("nextday_reconcile.py", "evil.py")
    report = cur.audit_unit(REGISTERED_UNIT, _unit_with_exec(changed))
    assert not report.ok
    assert any("不一致" in p for p in report.problems), report.problems


def test_unregistered_valid_shell_c_fails():
    """未登记 unit,即便形态与登记项完全相同也必须 FAIL 并提示登记。"""
    report = cur.audit_unit("trade-fake.service", _unit_with_exec(REGISTERED_EXEC))
    assert not report.ok
    assert any("未登记例外" in p for p in report.problems), report.problems


def test_substitution_with_control_ops_fails():
    """`$(...)` 内部夹 `; && |` 不得借命令替换逃逸(未登记默认拒绝 / 登记 unit 整串不符)。"""
    ctrl = REGISTERED_EXEC.replace(
        "$(date +%%Y%%m%%d)", "$(date +%%Y%%m%%d; rm -rf /tmp/x && echo pwned | tee /tmp/y)"
    )
    assert ctrl != REGISTERED_EXEC
    for unit, expect in (("trade-fake.service", "未登记例外"), (REGISTERED_UNIT, "不一致")):
        report = cur.audit_unit(unit, _unit_with_exec(ctrl))
        assert not report.ok, (unit, report.problems)
        assert any(expect in p for p in report.problems), (unit, report.problems)


def test_shell_script_with_dash_c_fails():
    """`sh /tmp/evil.sh -c ...`:shell 带 -c 一律默认拒绝(不解析其 argv 语义)。"""
    report = cur.audit_unit(
        "trade-fake.service",
        _unit_with_exec(
            "/bin/sh /tmp/evil.sh -c 'exec /home/ubuntu/code/trade-data/.venv/bin/python /tmp/x.py'"
        ),
    )
    assert not report.ok
    assert any("未登记例外" in p for p in report.problems), report.problems


def test_shell_double_dash_c_fails():
    report = cur.audit_unit(
        "trade-fake.service",
        _unit_with_exec("/bin/sh -- -c 'exec /tmp/python /tmp/x.py'"),
    )
    assert not report.ok
    assert any("未登记例外" in p for p in report.problems), report.problems


def test_shell_flags_before_script_c_fails():
    report = cur.audit_unit(
        "trade-fake.service",
        _unit_with_exec("/bin/sh -e /tmp/evil.sh -c 'exec /tmp/python /tmp/x.py'"),
    )
    assert not report.ok
    assert any("未登记例外" in p for p in report.problems), report.problems


def test_wrapper_dash_c_or_m_fails():
    """wrapper 内 -c / -m 借道:env 前缀与选项簇都必须默认拒绝。"""
    for exec_start in (
        "/bin/sh -mc 'exec /tmp/python /tmp/x.py'",
        "/usr/bin/env -c /bin/sh 'exec /tmp/python /tmp/x.py'",
        "/usr/bin/nice -m /bin/sh -c 'exec /tmp/python /tmp/x.py'",
    ):
        report = cur.audit_unit("trade-fake.service", _unit_with_exec(exec_start))
        assert not report.ok, exec_start
        assert any("未登记例外" in p for p in report.problems), (exec_start, report.problems)


def test_nonstandard_env_path_fails():
    """/tmp/env 等非标准前缀路径同样默认拒绝。"""
    report = cur.audit_unit(
        "trade-fake.service",
        _unit_with_exec(f"/tmp/env /bin/sh -c 'exec /home/ubuntu/code/trade-data/.venv/bin/python /tmp/x.py'"),
    )
    assert not report.ok
    assert any("未登记例外" in p for p in report.problems), report.problems


def test_cloud_snapshot_units_all_pass_and_registry_marked(tmp_path):
    """云上快照 52 service 全部 PASS;唯一 sh -c unit 走登记例外(note 可见)。"""
    snapshot = REPO / "docs" / "deploy" / "systemd-units-cloud-snapshot.txt"
    parts = re.split(r"^@@@FILE:(.+)$", snapshot.read_text(encoding="utf-8"), flags=re.M)
    units = {parts[i].strip(): parts[i + 1] for i in range(1, len(parts), 2)}
    services = [k for k in units if k.startswith("trade-") and k.endswith(".service")]
    assert len(services) >= 52, f"快照 service 数异常: {len(services)}"
    for name in services:
        (tmp_path / name).write_text(units[name], encoding="utf-8")
    assert cur.run_audit(tmp_path, verbose=False) == 0
    assert "trade-sim-reconcile.service" in services
    report = cur.audit_unit(
        "trade-sim-reconcile.service", units["trade-sim-reconcile.service"]
    )
    assert report.ok, report.problems
    assert any("登记例外" in n for n in report.notes), report.notes
