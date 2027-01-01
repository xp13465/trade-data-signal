# -*- coding: utf-8 -*-
"""scripts/ci_emit_failed_tests.py 自测(2027-01-01, CI 失败注解根治)。

覆盖:
  - 基本解析: -rf 短摘要 FAILED 行逐条 → ::error 注解(含 nodeid 与 reason);
  - 截断: 失败 >10 条时只发前 10 条 error + 1 条 notice 汇总(GitHub 每步 10 条 error 上限);
  - 容错: 无 FAILED 行 / 日志缺失 / 乱码垃圾行 / ERROR 前缀 / 无 " - " 分隔 / 转义;
  - exit code 恒 0(纯诊断步, 不改门禁结论);
  - file= 属性: nodeid 文件部分真实存在时才挂。

运行方式与被测物一致: subprocess 以仓库根为 cwd 执行脚本本体(CI 形态同构, 不依赖 import 形态)。
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).absolute().parents[2]
SCRIPT = ROOT / 'scripts' / 'ci_emit_failed_tests.py'


def run_script(tmp_path, log_text, *extra_args, log_path=None):
    """写样例日志到 tmp 文件并以 subprocess 跑脚本, 返回 (rc, stdout)。"""
    if log_path is None:
        log_file = tmp_path / 'sample_pytest_rf.log'
        log_file.write_text(log_text, encoding='utf-8')
        log_path = log_file
    proc = subprocess.run([sys.executable, str(SCRIPT), '--log', str(log_path), *extra_args],
                           cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    return proc.returncode, proc.stdout


SAMPLE_3 = """\
============================= test session starts ==============================
collected 2284 items
........................F..F............................                        [ 98%]
=========================== short test summary info ============================
FAILED scripts/tests/test_a.py::test_one - AssertionError: expected 1 got 2
FAILED scripts/tests/test_b.py::test_two[param 1] - ValueError: bad value
ERROR scripts/tests/test_c.py::test_three - ImportError: cannot import name 'x'
================= 1 failed, 1 passed in 0.05s ==================
"""


def test_basic_parse_and_emit(tmp_path):
    rc, out = run_script(tmp_path, SAMPLE_3)
    assert rc == 0
    errors = [line for line in out.splitlines() if line.startswith('::error')]
    assert len(errors) == 3
    assert 'scripts/tests/test_a.py::test_one' in out
    assert 'AssertionError: expected 1 got 2' in out
    assert 'scripts/tests/test_b.py::test_two[param 1]' in out
    assert 'scripts/tests/test_c.py::test_three' in out
    # file= 属性: 样例 nodeid 文件不存在 → 不挂 file=
    for line in errors:
        assert 'file=' not in line


def test_truncation_over_ten(tmp_path):
    lines = '\n'.join(
        'FAILED scripts/tests/test_many.py::test_case_%02d - AssertionError: boom' % i
        for i in range(15))
    rc, out = run_script(tmp_path, lines)
    assert rc == 0
    errors = [line for line in out.splitlines() if line.startswith('::error')]
    notices = [line for line in out.splitlines() if line.startswith('::notice')]
    assert len(errors) == 10  # GitHub 每 step 10 条 error 注解上限
    assert len(notices) == 1
    assert '失败共 15 条' in notices[0]
    assert 'test_case_00' in out and 'test_case_09' in out
    assert 'test_case_10' not in out  # 第 11 条起只进汇总, 不再单独注解
    assert 'my-artifact' not in notices[0]  # 未传 artifact 名时用通用文案
    # 传 --artifact-name 时汇总提到 artifact 名
    rc2, out2 = run_script(tmp_path, lines, '--artifact-name', 'my-artifact')
    assert rc2 == 0
    notice2 = [line for line in out2.splitlines() if line.startswith('::notice')]
    assert len(notice2) == 1 and 'my-artifact' in notice2[0]


def test_no_failures_yields_notice_not_error(tmp_path):
    rc, out = run_script(tmp_path, 'all passed, nothing to see\n1 passed in 0.01s\n')
    assert rc == 0
    assert '::error' not in out
    assert any(line.startswith('::notice') for line in out.splitlines())


def test_missing_log_file_graceful():
    rc, out = run_script(None, '', log_path='/nonexistent/path/no_such_log_20270101.log')
    assert rc == 0
    assert '::error' not in out
    assert any('未找到 pytest 日志' in line for line in out.splitlines())


def test_garbage_lines_ignored_no_crash(tmp_path):
    text = ('random noise\n'
            '   FAILED indented-not-a-prefix is ignored\n'
            'FAILEDX not a failure either\n'
            'FAILED scripts/tests/test_x.py::test_solo_no_reason\n'
            'FAILED \n'
            '================================== FAILURES ==================================\n')
    rc, out = run_script(tmp_path, text)
    assert rc == 0
    errors = [line for line in out.splitlines() if line.startswith('::error')]
    assert len(errors) == 1
    assert 'test_solo_no_reason' in errors[0]
    # 无 " - " 分隔时整段视作 nodeid, 不炸
    assert ' - ' not in errors[0].split('::')[-1]


def test_escaping_and_multiline_reason(tmp_path):
    text = ('FAILED scripts/tests/test_esc.py::test_pct - AssertionError: 100% done\r\n'
            'FAILED scripts/tests/test_esc.py::test_nl - AssertionError: line1\nline2\n')
    rc, out = run_script(tmp_path, text)
    assert rc == 0
    errors = [line for line in out.splitlines() if line.startswith('::error')]
    assert len(errors) == 2
    assert '100%25 done' in errors[0]           # % 转义
    # 多行 reason: 行级解析只保留首行, 第二行是不匹配行被忽略(不炸、不混入注解)
    assert 'line1' in errors[1]
    assert 'line2' not in errors[1]
    # %0A/%0D 转义函数为防御层(日志行级解析下换行到不了注解), 直测纯函数
    import importlib.util
    spec = importlib.util.spec_from_file_location('ci_emit_failed_tests', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._escape_annotation_value('a\nb\rc%d') == 'a%0Ab%0Dc%25d'


def test_file_property_when_nodeid_path_exists(tmp_path):
    # 用本测试文件自身当"存在的测试文件"构造 nodeid → file= 必须挂上
    real = ('scripts/tests/test_ci_emit_failed_tests.py'
            '::test_file_property_when_nodeid_path_exists - AssertionError: demo')
    rc, out = run_script(tmp_path, 'FAILED ' + real + '\n')
    assert rc == 0
    error_lines = [line for line in out.splitlines() if line.startswith('::error')]
    assert len(error_lines) == 1
    assert 'file=scripts/tests/test_ci_emit_failed_tests.py' in error_lines[0]


def test_long_message_truncated(tmp_path):
    reason = 'x' * 500
    rc, out = run_script(tmp_path,
                         'FAILED scripts/tests/test_long.py::test_long - AssertionError: ' + reason + '\n')
    assert rc == 0
    error_line = [line for line in out.splitlines() if line.startswith('::error')][0]
    assert len(error_line) < 400  # 240 截断 + 前缀, 500 字不进注解
    assert '…' in error_line
    assert 'test_long.py::test_long' in error_line  # nodeid 完整保留
