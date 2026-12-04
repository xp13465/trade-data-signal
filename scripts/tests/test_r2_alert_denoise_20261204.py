# -*- coding: utf-8 -*-
"""R2 通道级告警降噪试点(2026-12-04)自验。

目标行为(任务书 /tmp/task-impl-r2-alert-denoise.md):
  ① 通道失败 + 轻量对账通过 → 无 critical, 有结构化日志;
  ② 通道失败 + 对账失败 → 恰好一条聚合 critical, 含任务名/通道/失败文件数/对账缺口数;
  ③ 独立运行 upload_r2.py(无包装层)→ 仍即时 critical(回归);
  ④ 多通道失败 → 一条聚合(不按通道刷屏);
  ⑤ dedup/recovery 不回归;断言 notify 调用次数与内容。

断言分两层:
  [P] Python 层(真实 upload_r2 函数 + notify 模块打桩): 延后记录/回退即时告警/独立默认/
      去重抑制/聚合摘要(文本+HTML 转义/多尝试取最后一次)。
  [S] Shell 层(从 r2_upload_async.sh 抽出真实 finalize_verify / recovery 段执行, 子进程用
      临时 stub 脚本代替 upload_r2.py 与 notify.py): 对账通过→零告警; 对账失败→恰一条聚合
      critical 且带 --dedup-key; 多通道仍一条; [恢复] 段仍发一次 --recover-key。

零外发(§18 L48 / memory notify-script-selftest-must-stub): [P] 层把 sys.modules['notify']
换成 Fake(真实 notify.send 永不 import); [S] 层子进程 PY 是临时 stub 脚本, REPO 指向临时树,
不触达真实 R2/通知/生产文件。Shell 层只抽函数体执行, 不 source/exec 整个业务脚本(L50)。

跑法: /Users/linhuichen/code/trade/.venv/bin/python -m pytest -q scripts/tests/test_r2_alert_denoise_20261204.py
"""
import json
import shlex
import subprocess
import sys
import types
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).absolute().parent.parent  # scripts/tests -> scripts
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import upload_r2 as ur  # noqa: E402  (conftest §④ 已铺 .env 垫片, CI 可 import)

R2SH = SCRIPTS / "r2_upload_async.sh"


# ============================ [P] Python 层 ============================

class _FakeNotify:
    def __init__(self):
        self.sends = []
        self.dedup_checks = []
        self.dedup_updates = []
        self.dedup_hit = False

    def install(self, monkeypatch):
        # §18 L48 先证打桩生效: 真实 notify.send 挂陷阱(任何漏网调用立刻炸), 桩装进 sys.modules。
        import notify as real_notify

        def _trap(*a, **k):
            raise AssertionError("真实 notify.send 被触达 = 打桩失效(§18 L48)!")

        monkeypatch.setattr(real_notify, "send", _trap)
        fake = types.ModuleType("notify")
        fake.send = lambda subject, body, **kw: self.sends.append((subject, body, dict(kw)))
        fake.check_dedup = lambda key, window: (self.dedup_checks.append((key, window)),
                                                self.dedup_hit)[1]
        fake.update_dedup = lambda key: self.dedup_updates.append(key)
        monkeypatch.setitem(sys.modules, "notify", fake)
        return self


@pytest.fixture
def notify(monkeypatch):
    return _FakeNotify().install(monkeypatch)


def _clean_env(monkeypatch):
    monkeypatch.delenv("R2_DEFER_CHANNEL_ALERT", raising=False)
    monkeypatch.delenv("R2_CHANNEL_FAIL_RECORD", raising=False)


def test_p1_defer_writes_record_no_critical(tmp_path, monkeypatch, notify, capsys):
    """① 延后开关 + 记录文件 → 不调 notify, 记录行含任务/通道/计数/文件清单。"""
    _clean_env(monkeypatch)
    rec = tmp_path / "fail.jsonl"
    monkeypatch.setenv("R2_DEFER_CHANNEL_ALERT", "1")
    monkeypatch.setenv("R2_CHANNEL_FAIL_RECORD", str(rec))
    ur._notify_channel_upload_fail("all-data", "upload-all-data", "data", 22, 33,
                                   ["b.json", "a.json"], impact_note="(新闻看板)")
    assert notify.sends == [], "延后路径不得发 critical"
    assert notify.dedup_checks == [], "延后路径不占用通道去重键"
    row = json.loads(rec.read_text(encoding="utf-8").strip())
    assert row["channel"] == "all-data"
    assert row["cmd"] == "upload-all-data"
    assert row["prefix"] == "data"
    assert (row["ok"], row["total"], row["failed"]) == (22, 33, 2)
    assert row["files"] == ["a.json", "b.json"], "文件清单应排序落盘"
    err = capsys.readouterr().err
    assert "R2_CHANNEL_FAIL_DEFERRED" in err and "channel=all-data" in err


def test_p2_defer_without_record_path_falls_back_to_critical(monkeypatch, notify):
    """延后开关开但没给记录文件 → 回退即时 critical(绝不静默)。"""
    _clean_env(monkeypatch)
    monkeypatch.setenv("R2_DEFER_CHANNEL_ALERT", "1")
    ur._notify_channel_upload_fail("lab", "upload-lab", "lab", 1, 3, ["x.json"])
    assert len(notify.sends) == 1
    assert notify.sends[0][2].get("severe") is True


def test_p2b_defer_record_unwritable_falls_back_to_critical(tmp_path, monkeypatch, notify):
    """记录路径不可写(给目录)→ 回退即时 critical, 不吞掉失败。"""
    _clean_env(monkeypatch)
    monkeypatch.setenv("R2_DEFER_CHANNEL_ALERT", "1")
    monkeypatch.setenv("R2_CHANNEL_FAIL_RECORD", str(tmp_path))  # 目录 → open('a') 失败
    ur._notify_channel_upload_fail("index", "upload-index", "index", 0, 2, ["i.json"])
    assert len(notify.sends) == 1
    assert notify.sends[0][2].get("severe") is True


def test_p3_standalone_default_still_critical(monkeypatch, notify):
    """③ 独立运行(无延后开关)→ 逐字保持改动前的 severe 即时告警。"""
    _clean_env(monkeypatch)
    ur._notify_channel_upload_fail("all-data", "upload-all-data", "data", 22, 33, ["a.json"])
    assert len(notify.sends) == 1
    subject, body, kw = notify.sends[0]
    assert subject == "[告警] R2 上传失败: all-data 通道(22/33)"
    assert "失败文件: a.json" in body
    assert kw.get("severe") is True and kw.get("from_prefix") == "[告警]"
    assert notify.dedup_checks == [("r2_channel_upload_fail_all-data", 21600)]
    assert notify.dedup_updates == ["r2_channel_upload_fail_all-data"]


def test_p5_standalone_dedup_suppresses(monkeypatch, notify):
    """⑤ 独立运行去重窗内命中 → 不发、不更新去重(回归)。"""
    _clean_env(monkeypatch)
    notify.dedup_hit = True
    ur._notify_channel_upload_fail("lab", "upload-lab", "lab", 1, 3, ["x.json"])
    assert notify.sends == []
    assert notify.dedup_updates == []


def _write_records(path, rows):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8")


def test_p4_report_aggregates_multichannel(tmp_path, capsys):
    """④ 多通道记录 → 一份摘要(通道数/文件总数/逐通道计数/无记录通道点名)。"""
    rec = tmp_path / "rec.jsonl"
    _write_records(rec, [
        {"channel": "lab", "cmd": "upload-lab", "prefix": "lab", "ok": 1, "total": 3,
         "files": ["a.json", "b.json"]},
        {"channel": "index", "cmd": "upload-index", "prefix": "index", "ok": 0, "total": 1,
         "files": ["i.json"]},
    ])
    rc = ur.cmd_channel_fail_report([str(rec), "--expect", "upload-lab", "upload-index",
                                     "upload-feed", "verify-r2"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "通道失败记录: 2 个通道, 3 个文件失败" in out
    # F1 返修: 失败数取 failed/文件清单长度, 成功数单列, 头部与明细同向。
    assert "- lab(命令 upload-lab, R2 前缀 lab/): 失败 2 个文件(成功 1/3)" in out
    assert "失败文件: a.json, b.json" in out
    assert "- index(命令 upload-index, R2 前缀 index/): 失败 1 个文件(成功 0/1)" in out
    assert "无本轮通道失败记录" in out and "upload-feed" in out, "有失败但无记录的通道必须点名(不静默)"
    assert "verify-r2 本轮对账未完成" in out, "verify-r2 的原因单独说明(不是进程被 kill)"
    general = [ln for ln in out.splitlines() if ln.startswith("无本轮通道失败记录")][0]
    assert "verify-r2" not in general, "verify-r2 不该被归入『进程被 kill/前置退出』原因"


def test_p4c_report_failed_field_wins_over_file_list(tmp_path, capsys):
    """F1 边界: 记录里 failed 字段存在时优先(即使 files 清单被截断), 头部与明细一致。"""
    rec = tmp_path / "rec.jsonl"
    _write_records(rec, [
        {"channel": "lab", "cmd": "upload-lab", "prefix": "lab", "ok": 1, "total": 6,
         "failed": 5, "files": ["a.json"]},
    ])
    ur.cmd_channel_fail_report([str(rec)])
    out = capsys.readouterr().out
    assert "1 个通道, 5 个文件失败" in out
    assert "失败 5 个文件(成功 1/6)" in out


def test_p4b_report_last_attempt_and_html_escape(tmp_path, capsys):
    """④附带: 同通道多次尝试取最后一次并标次数; HTML 格式转义文件名。"""
    rec = tmp_path / "rec.jsonl"
    _write_records(rec, [
        {"channel": "lab", "cmd": "upload-lab", "prefix": "lab", "ok": 0, "total": 5,
         "files": ["x.json"]},
        {"channel": "lab", "cmd": "upload-lab", "prefix": "lab", "ok": 4, "total": 5,
         "files": ["a<script>.json"]},
    ])
    ur.cmd_channel_fail_report([str(rec), "--format", "html"])
    out = capsys.readouterr().out
    assert "失败 1 个文件(成功 4/5)" in out
    assert "本轮尝试 2 次(取最后一次)" in out
    assert "<br>" in out
    assert "a&lt;script&gt;.json" in out and "a<script>.json" not in out


def test_p_verify_channels_reports_bad_count(monkeypatch, capsys):
    """对账失败输出带 bad=<n>(包装层聚合正文的「对账缺口数」来源), 不改 exit 判据。"""
    monkeypatch.setattr(ur, "_light_check_channel", lambda ch, label: (False, "不一致: x.json"))
    monkeypatch.setattr(ur, "_R2_CHANNELS", [{"label": "lab", "r2_prefix": "lab"}], raising=False)
    with pytest.raises(SystemExit) as ei:
        ur.cmd_verify_channels(["upload-lab"])
    assert ei.value.code == 1
    out = capsys.readouterr().out
    assert "LIGHT_CHECK_FAILED: bad=1" in out and "不一致: x.json" in out


# ============================ [S] Shell 层 ============================

_FN_BODY = None


def _finalize_body():
    global _FN_BODY
    if _FN_BODY is None:
        src = R2SH.read_text(encoding="utf-8")
        a = src.index("finalize_verify() {")
        b = src.index("\n}\n", a) + 3
        _FN_BODY = src[a:b]
    return _FN_BODY


def _recovery_block():
    src = R2SH.read_text(encoding="utf-8")
    a = src.index('if [ "$R2_DELIVERY_FAIL" -eq 0 ]; then')
    b = src.index('echo "=== r2_upload_async 结束', a)
    return src[a:b]


def _make_harness(tmp_path, vc_rc, report_text="", vc_log=""):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    calls = tmp_path / "calls.jsonl"
    notifications = tmp_path / "notifications.jsonl"
    stub = """import json, os, sys
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "verify-channels":
    sys.stdout.write(os.environ.get("VC_LOG", ""))
    sys.exit(int(os.environ.get("TEST_VC_RC", "0")))
if cmd == "channel-fail-report":
    sys.stdout.write(os.environ.get("TEST_REPORT", ""))
    sys.exit(0)
sys.exit(0)
"""
    (root / "scripts/upload_r2.py").write_text(stub, encoding="utf-8")
    # EXIT trap 会先调 r2_pending_context.py retire-source(生产行为), 这里给出无副作用桩。
    retire_stub = """import os, sys
with open(os.environ["CALLS"], "a") as f:
    f.write('["retire-source"]\\n')
sys.exit(0)
"""
    (root / "scripts/r2_pending_context.py").write_text(retire_stub, encoding="utf-8")
    notify_stub = """import json, os, sys
with open(os.environ["NOTIFICATIONS"], "a") as f:
    f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\\n")
argv = sys.argv[1:]
if "--result-file" in argv:
    path = argv[argv.index("--result-file") + 1]
    with open(path, "w") as f:
        json.dump({"status": os.environ.get("TEST_NOTIFY_STATUS", "sent")}, f)
sys.exit(0)
"""
    (root / "scripts/notify.py").write_text(notify_stub, encoding="utf-8")
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "PY": sys.executable,
        "REPO": str(root),
        "LOG": str(tmp_path / "async.log"),
        "CALLS": str(calls),
        "NOTIFICATIONS": str(notifications),
        "TEST_VC_RC": str(vc_rc),
        "TEST_REPORT": report_text,
        "VC_LOG": vc_log,
        "R2_CHANNEL_FAIL_RECORD": str(tmp_path / "record.jsonl"),
    }
    return env, root, calls, notifications


def _run_finalize(tmp_path, vc_rc, r2_fail=' upload-lab upload-index', kill_ctx="",
                  report_text="", vc_log="", extra_env=None, record_rows=None):
    env, root, calls, notifications = _make_harness(tmp_path, vc_rc, report_text, vc_log)
    if extra_env:
        env.update(extra_env)
    if record_rows:
        rec = tmp_path / "record.jsonl"
        rec.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in record_rows),
                       encoding="utf-8")
    sh = tmp_path / "run-finalize.sh"
    sh.write_text(
        "set -u\n"
        "PY=" + shlex.quote(sys.executable) + "\n"
        "REPO=" + shlex.quote(str(root)) + "\n"
        "LOG=" + shlex.quote(env["LOG"]) + "\n"
        "R2_FAIL=" + shlex.quote(r2_fail) + "\n"
        'R2_KILLED=""\n'
        "R2_KILL_CTX=" + shlex.quote(kill_ctx) + "\n"
        "R2_DELIVERY_FAIL=0\n"
        "R2_CHANNEL_FAIL_RECORD=" + shlex.quote(env["R2_CHANNEL_FAIL_RECORD"]) + "\n"
        + _finalize_body() + "\n"
        'finalize_verify\n'
        'echo "DELIVERY=$R2_DELIVERY_FAIL"\n',
        encoding="utf-8")
    proc = subprocess.run(["/bin/bash", str(sh)], env=env, capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    delivery = [ln for ln in proc.stdout.splitlines() if ln.startswith("DELIVERY=")]
    return proc, calls, notifications, delivery


def test_s1_verify_pass_no_critical_with_structured_log(tmp_path):
    """① 对账通过 → 零 notify, 主日志有结构化 notice(任务/通道/结论)。"""
    proc, calls, notifications, delivery = _run_finalize(
        tmp_path, 0, report_text="通道失败记录: 1 个通道, 2 个文件失败",
        record_rows=[{"channel": "lab", "cmd": "upload-lab", "prefix": "lab",
                      "ok": 1, "total": 3, "failed": 2, "files": ["a.json", "b.json"]}])
    assert not notifications.exists(), "对账通过不得发 critical"
    assert delivery == ["DELIVERY=0"]
    log = (tmp_path / "async.log").read_text(encoding="utf-8")
    assert "R2_CHANNEL_FAIL_DEFERRED_RESOLVED: verify=pass" in log
    assert "task=r2_upload_async.sh" in log and "channels= upload-lab upload-index" in log
    assert "conclusion=轻量对账通过" in log
    # F5: 对账通过后清空本轮记录(下一轮只累计新失败), 且留清理日志。
    assert "R2_CHANNEL_FAIL_RECORD_CLEARED" in log
    assert (tmp_path / "record.jsonl").read_text(encoding="utf-8") == ""
    # verify-channels 被调用一次, 摘要报告被调用一次(text 格式)
    rows = [json.loads(x) for x in calls.read_text(encoding="utf-8").splitlines()]
    vc = [r for r in rows if r and r[0] == "verify-channels"]
    rep = [r for r in rows if r and r[0] == "channel-fail-report"]
    assert len(vc) == 1 and len(rep) == 1
    assert "--expect" in rep[0] and "upload-lab" in rep[0] and "upload-index" in rep[0]


def test_s2_verify_fail_one_aggregated_critical(tmp_path):
    """② 对账失败 → 恰好一条聚合 critical, 含任务/通道/失败文件数/缺口数/去重键。"""
    vc_log = "LIGHT_CHECK_FAILED: bad=3 lab: 不一致: a.json\n"
    proc, calls, notifications, delivery = _run_finalize(
        tmp_path, 1,
        report_text="通道失败记录: 2 个通道, 5 个文件失败<br>- lab(...): 失败 1/3 个文件",
        vc_log=vc_log, kill_ctx="<kill ctx x>")
    assert delivery == ["DELIVERY=1"]
    msgs = [json.loads(x) for x in notifications.read_text(encoding="utf-8").splitlines()]
    assert len(msgs) == 1, "多通道失败只允许一条聚合告警"
    argv = msgs[0]
    assert argv[0] == "[告警] R2上传失败"
    body = argv[1]
    assert "轻量对账未通过，待核查" in body
    assert "任务: r2_upload_async.sh" in body
    assert "通道失败记录: 2 个通道, 5 个文件失败" in body
    assert "对账缺口: bad=3" in body
    assert "LIGHT_CHECK_FAILED" in body
    assert "<kill ctx x>" in body
    assert "--dedup-key" in argv and "deploy_r2_upload_fail" in argv
    assert "--dedup-window" in argv and "21600" in argv
    assert "--severe" in argv
    # F2 返修: 不再把未验证状态写成结论; verify-r2 同轮会补传。
    assert "通道级未自动重试" in body and "verify-r2 同轮补传结果见日志" in body
    assert "本轮未自动补传" not in body
    # F4: 未抑制时不写 suppress 日志。
    log = (tmp_path / "async.log").read_text(encoding="utf-8")
    assert "R2_CHANNEL_FAIL_DEDUP_SUPPRESSED" not in log


def test_s2b_report_uses_html_format_and_expect(tmp_path):
    """聚合正文用 HTML 报告(text 摘要之外只多一次 html 调用), 并把 R2_FAIL 传入 --expect。"""
    proc, calls, notifications, delivery = _run_finalize(tmp_path, 1, report_text="X<br>Y")
    rows = [json.loads(x) for x in calls.read_text(encoding="utf-8").splitlines()]
    rep = [r for r in rows if r and r[0] == "channel-fail-report"]
    assert len(rep) == 1 and "--format" in rep[0] and "html" in rep[0]
    assert "X<br>Y" in json.loads(notifications.read_text(encoding="utf-8"))[1]


def test_s4_multi_channel_still_single_message(tmp_path):
    """④ 三个通道失败 → 仍一条聚合(不按通道刷屏)。"""
    proc, calls, notifications, delivery = _run_finalize(
        tmp_path, 1, r2_fail=" upload-lab upload-index upload-all-data")
    msgs = notifications.read_text(encoding="utf-8").splitlines()
    assert len(msgs) == 1
    assert "upload-all-data" in json.loads(msgs[0])[1]


def test_s6_dedup_suppressed_leaves_structured_log(tmp_path):
    """F4: 聚合 critical 被 dedup 抑制时, 结构化日志必须写明本轮通道/失败数(不能完全无痕)。"""
    vc_log = "LIGHT_CHECK_FAILED: bad=3 lab: 不一致: a.json\n"
    proc, calls, notifications, delivery = _run_finalize(
        tmp_path, 1,
        report_text="通道失败记录: 2 个通道, 5 个文件失败<br>- lab(...): 失败 2 个文件(成功 1/3)",
        vc_log=vc_log, extra_env={"TEST_NOTIFY_STATUS": "suppressed"})
    assert delivery == ["DELIVERY=1"]
    assert len(notifications.read_text(encoding="utf-8").splitlines()) == 1, "抑制仍是一次 send 调用"
    log = (tmp_path / "async.log").read_text(encoding="utf-8")
    assert "R2_CHANNEL_FAIL_DEDUP_SUPPRESSED: verify=fail" in log
    assert "通道= upload-lab upload-index" in log
    assert "通道失败记录: 2 个通道, 5 个文件失败" in log
    assert "bad=3" in log


def _trap_body():
    src = R2SH.read_text(encoding="utf-8")
    a = src.index("_cleanup_export_proof() {")
    b = src.index("\n}\n", a) + 3
    return src[a:b]


def _run_trap(tmp_path, finalize_done, record_rows, owned="1"):
    env, root, calls, notifications = _make_harness(
        tmp_path, 0, report_text="通道失败记录: 1 个通道, 11 个文件失败<br>- all-data(...): 失败 11 个文件(成功 22/33)")
    rec = tmp_path / "record.jsonl"
    if record_rows is not None:
        rec.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in record_rows),
                       encoding="utf-8")
    sh = tmp_path / "run-trap.sh"
    sh.write_text(
        "set -u\n"
        "PY=" + shlex.quote(sys.executable) + "\n"
        "REPO=" + shlex.quote(str(root)) + "\n"
        "LOG=" + shlex.quote(env["LOG"]) + "\n"
        'R2_FAIL=" upload-lab"\n'
        "R2_FINALIZE_DONE=" + shlex.quote(str(finalize_done)) + "\n"
        "R2_CHANNEL_FAIL_RECORD=" + shlex.quote(str(rec)) + "\n"
        "R2_CHANNEL_FAIL_RECORD_OWNED=" + shlex.quote(owned) + "\n"
        + _trap_body() + "\n"
        "_cleanup_export_proof\n",
        encoding="utf-8")
    proc = subprocess.run(["/bin/bash", str(sh)], env=env, capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return proc, calls, notifications, rec


def test_s7_exit_trap_normal_finalize_no_fallback_alert(tmp_path):
    """F3: 已走 finalize(R2_FINALIZE_DONE=1) ⇒ EXIT 不补告警, 只清理记录(owned)。"""
    proc, calls, notifications, rec = _run_trap(
        tmp_path, 1, [{"channel": "lab", "cmd": "upload-lab", "prefix": "lab",
                       "ok": 1, "total": 3, "failed": 2, "files": ["a.json", "b.json"]}])
    assert not notifications.exists(), "正常收尾后 EXIT 不得补告警"
    assert not rec.exists(), "owned 记录文件应随退出清理"
    assert json.loads(calls.read_text(encoding="utf-8").splitlines()[0]) == ["retire-source"]


def test_s8_exit_trap_abnormal_with_records_sends_one_alert(tmp_path):
    """F3: 未走 finalize 且记录非空 ⇒ EXIT 补发一条聚合 critical(同 dedup key), 再清理。"""
    proc, calls, notifications, rec = _run_trap(
        tmp_path, 0, [{"channel": "all-data", "cmd": "upload-all-data", "prefix": "data",
                       "ok": 22, "total": 33, "failed": 11, "files": ["a.json", "b.json"]}])
    msgs = [json.loads(x) for x in notifications.read_text(encoding="utf-8").splitlines()]
    assert len(msgs) == 1, "异常退出只补一条聚合告警"
    argv = msgs[0]
    assert argv[0] == "[告警] R2上传失败"
    body = argv[1]
    assert "异常退出" in body and "finalize_verify" in body
    assert "任务: r2_upload_async.sh(异常退出兜底)" in body
    assert "all-data" in body
    assert "--dedup-key" in argv and "deploy_r2_upload_fail" in argv
    assert "--severe" in argv
    assert not rec.exists(), "兜底告警发出后仍随退出清理记录"


def test_s9_exit_trap_abnormal_empty_record_no_alert(tmp_path):
    """F3: 未走 finalize 但记录为空/不存在 ⇒ 不补告警(无失败可聚合)。"""
    proc, calls, notifications, rec = _run_trap(tmp_path, 0, None)
    assert not notifications.exists()
    assert not rec.exists()


def test_s5_recovery_block_still_fires_once(tmp_path):
    """⑤ [恢复] 段未回归: R2_DELIVERY_FAIL=0 时发一次 --recover-key deploy_r2_upload_fail。"""
    env, root, calls, notifications = _make_harness(tmp_path, 0)
    sh = tmp_path / "run-recovery.sh"
    sh.write_text(
        "PY=" + shlex.quote(sys.executable) + "\n"
        "REPO=" + shlex.quote(str(root)) + "\n"
        "LOG=" + shlex.quote(env["LOG"]) + "\n"
        "R2_DELIVERY_FAIL=0\n"
        + _recovery_block() + "\n",
        encoding="utf-8")
    proc = subprocess.run(["/bin/bash", str(sh)], env=env, capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    msgs = [json.loads(x) for x in notifications.read_text(encoding="utf-8").splitlines()]
    assert len(msgs) == 1
    assert "--recover-key" in msgs[0] and "deploy_r2_upload_fail" in msgs[0]
    assert "[恢复] deploy_r2_upload_fail 已恢复" in msgs[0]
    assert any("本轮上传/对账全部通过" in str(x) for x in msgs[0])