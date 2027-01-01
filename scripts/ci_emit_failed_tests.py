#!/usr/bin/env python3
"""CI 诊断增强(2027-01-01): 把 pytest -rf 短摘要里的失败用例逐条转成 GitHub ``::error`` 注解。

背景(四次复发, 任务 #feat/ci-fail-annotate-20270101):
  2026-12-20 / 12-26 / 12-31 / 2027-01-01 四次 CI pytest 红, 无 token 环境下:
  - 匿名 API 下载 job 日志 403("Must have admin rights");
  - artifact 匿名下载同样 403;
  - check-runs annotations API 是唯一免登录可读通道, 但 step 本身只产出系统泛化注解
    ("Process completed with exit code 1"), 失败用例名不可见。
  机制: step 内输出 ``::error file=...::消息`` 会让消息出现在该 check-run 的注解里,
  匿名 API 即可拉到(ops 组合回归步 report_ci_tests.py 2026-12-31 run 52937331561
  已实测注解可见失败用例名, 证据见 docs/ops/ci-fail-annotate-20270101.md)。

本脚本(纯诊断, 零判定语义):
  - 解析 pytest ``-q -rf`` 输出日志, 行首 ``FAILED `` / ``ERROR `` 前缀逐条提取
    (``FAILED <nodeid> - <reason>``; 解析宽松: 无 `` - `` 分隔时整行视作 nodeid,
    不匹配的行一律跳过不炸 —— pytest 版本差异下的格式容错);
  - 每条失败用例发一条 ``::error`` 注解; GitHub 每 step 最多挂 10 条 error 注解
    (官方 workflow commands 限制), 失败 >10 条时只发前 10 条 + 一条 ``::notice``
    汇总「共 N 条失败, 完整清单见 artifact」;
  - 消息中的 ``%`` / 换行按注解语法转义, nodeid 路径部分存在时挂 ``file=`` 供
    PR 行内展示;
  - 任何情况 exit 0(挂在 ``if: failure()`` 的诊断步里, 不改变门禁结论);
    日志缺失 / 无 FAILED 行(如收集崩溃在 -rf 摘要之外)发一条 ``::notice`` 说明。

用法(CI 里, 失败分支):
  python3 scripts/ci_emit_failed_tests.py --log "$RUNNER_TEMP/ci-quality-gate-pytest.log" \
      [--artifact-name ci-quality-gate-pytest-log]

自测: scripts/tests/test_ci_emit_failed_tests.py(样例日志断言输出格式+截断+容错)。
"""
import argparse
import os
import sys

# GitHub 官方 workflow commands 限制: 一个 step 最多创建 10 条 error 注解
# (10 error + 10 warning + 10 notice), 超出的静默丢弃 —— 故截断在 10。
MAX_ERROR_ANNOTATIONS = 10
# 单条注解消息截断长度(防超长断言原文把注解撑爆; nodeid 完整保留)。
MAX_MESSAGE_CHARS = 240


def _escape_annotation_value(value):
    """按 GitHub 注解语法转义 data 段: % / CR / LF。"""
    return value.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def _flatten(value):
    """压平换行/回车为空格(消息进注解前统一单行)。"""
    return ' '.join(value.split())


def _split_failure_line(line):
    """解析一行 ``FAILED <nodeid> - <reason>``(宽松容错)。

    返回 (nodeid, reason); 行首无 FAILED/ERROR 前缀或内容为空返回 None。
    """
    stripped = line.rstrip('\n').rstrip('\r')
    for prefix in ('FAILED ', 'ERROR '):
        if stripped.startswith(prefix):
            rest = stripped[len(prefix):].strip()
            break
    else:
        return None
    if not rest:
        return None
    # pytest 短摘要格式: "FAILED <nodeid> - <reason>"; 无 " - " 时整段视作 nodeid。
    if ' - ' in rest:
        nodeid, reason = rest.split(' - ', 1)
        nodeid = nodeid.strip()
    else:
        nodeid, reason = rest, ''
    if not nodeid:
        return None
    return nodeid, reason


def parse_failed_lines(text):
    """从 pytest -rf 短摘要文本提取 (nodeid, reason) 列表(顺序保留, 严格行首前缀)。"""
    failures = []
    for line in text.splitlines():
        parsed = _split_failure_line(line)
        if parsed is not None:
            failures.append(parsed)
    return failures


def _annotation_file(nodeid):
    """nodeid 的文件部分存在时返回 ``file=...`` 属性值, 否则 None(不挂文件)。

    只认真实存在于当前 cwd 的路径, 防止把自由文本包装成不存在的文件属性。
    """
    path = nodeid.split('::', 1)[0].strip()
    if not path or '/' not in path:
        return None
    if os.path.isfile(path):
        return path
    return None


def _emit_annotation(level, message, title, nodeid=None):
    """输出一条 GitHub workflow command 注解。"""
    parts = []
    file_path = _annotation_file(nodeid) if nodeid else None
    if file_path:
        parts.append('file=' + _escape_annotation_value(file_path).replace(':', '%3A'))
    if title:
        parts.append('title=' + _escape_annotation_value(_flatten(title)).replace(':', '%3A'))
    prefix = '::' + level + (' ' + ','.join(parts) if parts else '') + '::'
    sys.stdout.write(prefix + _escape_annotation_value(message) + '\n')


def emit_annotations(failures, artifact_name=None, max_errors=MAX_ERROR_ANNOTATIONS):
    """逐条发 ``::error``; 超过上限发截断汇总 ``::notice``。返回注解条数(含 notice)。"""
    total = len(failures)
    shown = failures[:max_errors]
    for nodeid, reason in shown:
        message = nodeid if not reason else (nodeid + ' - ' + reason)
        if len(message) > MAX_MESSAGE_CHARS:
            keep = MAX_MESSAGE_CHARS - 1
            message = message[:keep] + '…'
        _emit_annotation('error', message, 'pytest 失败', nodeid=nodeid)
    emitted = len(shown)
    if total > max_errors:
        hint = artifact_name or 'CI artifact'
        summary = 'pytest 失败共 %d 条; 受 GitHub 每步 10 条 error 注解上限, 以上仅前 %d 条, 完整清单见日志与 artifact(%s)。' % (
            total, max_errors, hint)
        _emit_annotation('notice', summary, '失败清单截断')
        emitted += 1
    return emitted


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', required=True, help='pytest -q -rf 输出日志文件路径')
    parser.add_argument('--artifact-name', default=None,
                        help='失败时上传的 artifact 名(仅用于截断汇总文案)')
    args = parser.parse_args(argv)
    try:
        with open(args.log, 'r', encoding='utf-8', errors='replace') as stream:
            text = stream.read()
    except OSError:
        _emit_annotation('notice',
                         '未找到 pytest 日志(%s); 可能是更早的非 pytest 步失败, 请查 job 日志。' % args.log,
                         '注解源缺失')
        return 0
    failures = parse_failed_lines(text)
    if not failures:
        _emit_annotation('notice',
                         '日志中未解析到 FAILED/ERROR 短摘要行(可能是收集阶段崩溃或非用例断言失败), 请查 job 日志与 artifact。',
                         '无失败用例可注解')
        return 0
    emitted = emit_annotations(failures, artifact_name=args.artifact_name)
    print('ci_emit_failed_tests: 共 %d 条失败, 已注入 %d 条注解' % (len(failures), emitted))
    return 0


if __name__ == '__main__':
    sys.exit(main())
