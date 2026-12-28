# -*- coding: utf-8 -*-
"""schedule_stats R2 收尾统一推根治批自验(2026-12-28, 调研 docs/ops/alert-triage-20261228.md 条2)。

改动面:
  A. upload_r2.py: upload-data-files 新增 --skip-if-same(PUT 前 HEAD 比 ETag, 一致跳过
     PUT+purge, 打印 SKIPPED_SAME 标记); _upload_glob 新增 skip_if_same 参数(复用既有
     verify_before_put 的 HEAD-比对分支, 单点根修)。
  B. push_schedule_stats.sh: 上传命令带 --skip-if-same + SKIPPED_SAME 判读分支(与
     SKIPPED_LOCKED/上传成功三分支并列)。
  C. backfill_metrics.sh: 收尾统一推(此前 backfill 16:35/21:00/02:00 三槽写完
     schedule_stats 后无人推 R2 ⇒ verify-r2 连续脱节告警每晚循环)。

断言分组(⚠️ §18 L48: 全程 static 打桩——真实 notify.send 挂陷阱触达即炸;
s3_request/s3_head/purge_cache 全打桩 ⇒ 零真实网络写, 绝不真碰生产 R2 桶):
  [A] 推送成功场景: ETag 不一致 → 恰 1 次 PUT + 恰 1 次 purge + 台账登记 + 零告警。
  [B] R2 暂不可达场景: PUT 失败 → exit 1 + 恰 1 条 data-files 通道告警(带 dedup 键)+
      零 purge; 随后网络恢复重跑(下次能补) → 成功。不阻断主流程由调用方 `||` 兜
      (见 [F] 静态断言)。
  [C] 一致跳过场景: ETag 与本地 md5 逐位一致 → 零 PUT(挂陷阱)+ 零 purge +
      SKIPPED_SAME 标记 + 台账仍登记 + 零告警。
  [D] 旗标默认关闭回归: 不传 skip_if_same(其余 10 个 upload-data-files 调用方形态)
      → 不做 HEAD 比对(挂陷阱证明)直接 PUT, purge 集含该 key(行为零变化)。
  [E] 源码形状: skip_if_same 比对分支恰 1 处; SKIPPED_SAME 标记恰 1 处。
  [F] bash 挂载点形状: push_schedule_stats.sh 三分支齐全+带旗标; backfill_metrics.sh
      收尾挂载不阻塞退出码(exit $RC 仍是末行)。

跑法: python3 -m pytest -q scripts/tests/test_schedule_stats_push_skipifsame_20261228.py
"""
import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).absolute().parent.parent  # scripts/tests -> scripts
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import upload_r2 as ur  # noqa: E402  (conftest §④ 已铺 .env 垫片, CI 可 import)

REPO_ROOT = SCRIPTS.parent

_FILE = "schedule_stats.json"
_KEY = f"data/{_FILE}"
_PAYLOAD = b'{"ok": 1, "note": "schedule_stats push skip-if-same selftest 20261228"}'
_MD5 = hashlib.md5(_PAYLOAD).hexdigest()


# ============================ 打桩工具 ============================

def _install_notify_stub(monkeypatch):
    """sys.modules['notify'] -> Fake; 真实 notify.send 挂陷阱(触达即炸, §18 L48)。"""
    import notify as real_notify
    trap = []
    calls = []

    def _trap(*a, **k):
        trap.append((a, k))
        raise AssertionError("真实 notify.send 被触达 = 打桩失效(§18 L48)!")

    monkeypatch.setattr(real_notify, "send", _trap, raising=True)

    fake = types.ModuleType("notify")

    def _send(subject, body, **kw):
        calls.append(("send", subject, body, dict(kw)))

    def _check_dedup(key, window):
        calls.append(("check_dedup", key, window))
        return False  # 未发过 -> 允许发

    def _update_dedup(key):
        calls.append(("update_dedup", key))

    fake.send = _send
    fake.check_dedup = _check_dedup
    fake.update_dedup = _update_dedup
    monkeypatch.setitem(sys.modules, "notify", fake)
    return calls, trap


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """临时树 + STATIC_DIR/ROOT 重定向 + s3 三件全打桩(真实网络函数先挂陷阱)。"""
    root = tmp_path / "t-schedstats"
    (root / "static-site" / "data").mkdir(parents=True)
    (root / "static-site" / "data" / _FILE).write_bytes(_PAYLOAD)
    calls, trap = _install_notify_stub(monkeypatch)

    net_trap = []  # 任何未显式替换的 s3_* 调用都视为真实网络触达

    def _net_trap(*a, **k):
        net_trap.append(a)
        raise AssertionError(f"未打桩的真实网络函数被触达({a}) = 测试隔离失效!")

    monkeypatch.setattr(ur, "s3_request", _net_trap, raising=True)
    monkeypatch.setattr(ur, "s3_head", _net_trap, raising=True)
    monkeypatch.setattr(ur, "purge_cache", _net_trap, raising=True)
    monkeypatch.setattr(ur, "STATIC_DIR", root / "static-site", raising=True)
    monkeypatch.setattr(ur, "ROOT", root, raising=True)
    return types.SimpleNamespace(root=root, calls=calls, trap=trap, net_trap=net_trap,
                                 monkeypatch=monkeypatch)


def _sends(calls):
    return [c for c in calls if c[0] == "send"]


def _ledger_keys(tree):
    p = tree.root / "data" / ".r2_standalone_keys.json"
    if not p.exists():
        return set()
    return set(json.loads(p.read_text(encoding="utf-8")))


# ============================ [A] 推送成功场景 ============================

def test_a_push_success_puts_and_purges(tree, capsys):
    """ETag 不一致 → 恰 1 次 PUT(带正确 key)+ 恰 1 次 purge + 台账登记 + 零告警。"""
    put_calls = []
    head_calls = []
    purge_calls = []

    def fake_head(key, *a, **k):
        head_calls.append(key)
        return 200, '"deadbeefdeadbeefdeadbeefdeadbeef"'  # 与本地 md5 不一致 → 须 PUT

    def fake_put(method, key, payload=b"", **k):
        put_calls.append((method, key, bytes(payload)))
        return 200, b""

    def fake_purge(r2_keys, *a, **k):
        purge_calls.append(list(r2_keys))

    tree.monkeypatch.setattr(ur, "s3_head", fake_head, raising=True)
    tree.monkeypatch.setattr(ur, "s3_request", fake_put, raising=True)
    tree.monkeypatch.setattr(ur, "purge_cache", fake_purge, raising=True)

    ur.cmd_upload_data_files([_FILE], skip_if_same=True)  # 不 raise = 成功

    assert head_calls == [_KEY], f"[A] skip 路径先 HEAD 恰 1 次(实得 {head_calls})"
    assert len(put_calls) == 1 and put_calls[0][1] == _KEY, \
        f"[A] 恰 1 次 PUT 到 {_KEY}(实得 {put_calls})"
    assert put_calls[0][2] == _PAYLOAD, "[A] PUT 载荷与本地文件逐位一致"
    assert purge_calls == [[_KEY]], f"[A] 恰 1 次 purge 且只含真 PUT 的 key(实得 {purge_calls})"
    assert _KEY in _ledger_keys(tree), "[A] 台账登记 data/schedule_stats.json"
    assert not _sends(tree.calls), "[A] 成功零告警(不制造噪音)"
    assert not tree.trap and not tree.net_trap, "[E] 零真实外发/零未打桩网络触达"
    out = capsys.readouterr().out
    assert "SKIPPED_SAME" not in out, "[A] 内容不一致时不得打 SKIPPED_SAME"


# ============================ [B] R2 暂不可达场景 ============================

def test_b_r2_unreachable_alerts_then_recovers(tree, capsys):
    """PUT 失败 → exit 1 + 恰 1 条 data-files 告警(dedup 键在)+ 零 purge; 恢复后重跑成功(下次能补)。"""
    put_calls = []

    def head_unreachable(key, *a, **k):
        return 503, None  # R2 暂不可达(HEAD 拿不到有效 ETag → 照传, 保守不跳)

    def put_unreachable(method, key, payload=b"", **k):
        put_calls.append(key)
        return 503, b"service unavailable"

    tree.monkeypatch.setattr(ur, "s3_head", head_unreachable, raising=True)
    tree.monkeypatch.setattr(ur, "s3_request", put_unreachable, raising=True)
    # purge 保持 _net_trap: 失败轮必须零 purge(触达即炸, 双保险)

    rc = None
    try:
        ur.cmd_upload_data_files([_FILE], skip_if_same=True)
    except SystemExit as e:
        rc = e.code
    assert rc == 1, f"[B] 失败 exit 1(实得 {rc})"
    assert put_calls == [_KEY], f"[B] 失败轮仍尝试 PUT 恰 1 次(实得 {put_calls})"

    sends = _sends(tree.calls)
    assert len(sends) == 1, f"[B] 恰发 1 条通道告警(实得 {len(sends)})"
    subj, body, kw = sends[0][1], sends[0][2], sends[0][3]
    assert "data-files" in subj and "upload-data-files" in body, "[B] 告警含通道与补传命令"
    assert kw.get("severe") is True, "[B] severe=True"
    dk = [c for c in tree.calls if c[0] == "check_dedup"]
    assert any(c[1] == "r2_channel_upload_fail_data-files" and c[2] == 21600 for c in dk), \
        f"[B] 去重键 = r2_channel_upload_fail_data-files(实得 {dk})"
    assert not tree.trap and not tree.net_trap, "[E] 零真实外发"

    # 「下次能补」: 网络恢复后同命令重跑 → 成功(无状态可卡, 重试即达)
    tree.calls.clear()
    tree.monkeypatch.setattr(ur, "s3_head",
                             lambda key, *a, **k: (200, '"deadbeef"'), raising=True)
    tree.monkeypatch.setattr(
        ur, "s3_request",
        lambda method, key, payload=b"", **k: (200, b""), raising=True)
    purged = []
    tree.monkeypatch.setattr(
        ur, "purge_cache", lambda keys, *a, **k: purged.append(list(keys)), raising=True)
    rc2 = None
    try:
        ur.cmd_upload_data_files([_FILE], skip_if_same=True)
    except SystemExit as e:
        rc2 = e.code
    assert rc2 is None, f"[B] 恢复轮成功不 exit(实得 {rc2})"
    assert purged == [[_KEY]], "[B] 恢复轮 purge 恰 1 次含 key"


# ============================ [C] 一致跳过场景 ============================

def test_c_same_content_skips_put_and_purge(tree, capsys):
    """ETag 与本地 md5 逐位一致 → 零 PUT + 零 purge + SKIPPED_SAME 标记 + 台账仍登记。"""
    head_calls = []

    def fake_head(key, *a, **k):
        head_calls.append(key)
        return 200, f'"{_MD5}"'  # 与本地整文件 md5 一致 → 跳过

    # s3_request 保持 _net_trap: 本场景任何 PUT 都 = 测试失败(隔离双保险)
    tree.monkeypatch.setattr(ur, "s3_head", fake_head, raising=True)

    ur.cmd_upload_data_files([_FILE], skip_if_same=True)  # 不 raise = 成功

    assert head_calls == [_KEY], f"[C] HEAD 恰 1 次(实得 {head_calls})"
    out = capsys.readouterr().out
    assert "SKIPPED_SAME" in out and "skip-if-same" in out, \
        f"[C] 输出含 SKIPPED_SAME 标记(供 push_schedule_stats.sh 判读): {out!r}"
    assert _KEY in _ledger_keys(tree), "[C] 跳过的文件仍登记台账(key 可对账事实不变)"
    assert not _sends(tree.calls), "[C] 一致跳过零告警"
    assert not tree.trap and not tree.net_trap, "[C/E] 零 PUT、零 purge、零真实外发"


# ============================ [D] 旗标默认关闭回归 ============================

def test_d_default_no_head_no_behavior_change(tree):
    """不传 skip_if_same(其余 10 个 upload-data-files 调用方形态)→ 不 HEAD 直接 PUT。

    证明新行为纯 opt-in: 旧调用方除 purge 集(existing≡uploaded_keys 全成功恒等)外零变化。
    """
    put_calls = []
    purge_calls = []

    # s3_head 保持 _net_trap: 默认路径不得做 HEAD 比对(触达即炸)
    tree.monkeypatch.setattr(
        ur, "s3_request",
        lambda method, key, payload=b"", **k: (put_calls.append(key), (200, b""))[1],
        raising=True)
    tree.monkeypatch.setattr(
        ur, "purge_cache", lambda keys, *a, **k: purge_calls.append(list(keys)), raising=True)

    ur.cmd_upload_data_files([_FILE])  # 默认 skip_if_same=False

    assert put_calls == [_KEY], f"[D] 直接 PUT 恰 1 次、无预 HEAD(实得 {put_calls})"
    assert purge_calls == [[_KEY]], f"[D] purge 集与改前一致(实得 {purge_calls})"
    assert not tree.trap and not tree.net_trap, "[D/E] 零真实外发 + HEAD 零触达"


# ============================ [E] 源码形状 ============================

def test_e_source_shape():
    src = (SCRIPTS / "upload_r2.py").read_text(encoding="utf-8")
    assert src.count("((verify_before_put and shared_key) or skip_if_same)") == 1, \
        "[E] skip_if_same 比对分支恰 1 处(单点根修, 不逐 caller 打补丁)"
    assert src.count("(SKIPPED_SAME): {_fmt_name_list(skipped_same)}") == 1, \
        "[E] SKIPPED_SAME 标记行恰 1 处"
    assert 'cmd_upload_data_files(files, skip_if_same=_skip_if_same_requested)' in src, \
        "[E] __main__ 把旗标传入 cmd_upload_data_files"
    assert "--skip-if-same 仅 upload-data-files 支持" in src, \
        "[E] 旗标误用硬报错(不静默失效, 同 #116 --dry-run 病灶防重犯)"


# ============================ [F] bash 挂载点形状 ============================

def test_f_bash_mount_points():
    push_src = (SCRIPTS / "push_schedule_stats.sh").read_text(encoding="utf-8")
    assert "upload-data-files --skip-if-same schedule_stats.json" in push_src, \
        "[F] push_schedule_stats.sh 上传命令带 --skip-if-same"
    assert push_src.count('grep -q "SKIPPED_SAME"') == 1, "[F] SKIPPED_SAME 判读分支恰 1 处"
    # 三分支齐全: 锁忙 / 一致跳过 / 真上传成功
    assert push_src.count('grep -q "SKIPPED_LOCKED"') == 1, "[F] SKIPPED_LOCKED 判读仍在(不动锁语义)"

    bf_src = (SCRIPTS / "backfill_metrics.sh").read_text(encoding="utf-8")
    assert 'bash "$REPO/scripts/push_schedule_stats.sh" >> "$LOG" 2>&1' in bf_src, \
        "[F] backfill_metrics.sh 收尾挂载 push_schedule_stats"
    # 挂载点后仍以 exit $RC 收尾(推送失败不阻塞 backfill 退出码)
    tail = bf_src.rstrip().rsplit("push_schedule_stats.sh", 1)[1]
    assert "|| echo" in tail and tail.rstrip().endswith("exit $RC"), \
        "[F] 失败 || 兜底 + 末行 exit $RC(不阻塞主流程)"
    # gen_stats 在 push 之前(推的是刚刷完的本地内容)
    assert bf_src.index("gen_schedule_stats.py") < bf_src.rindex("push_schedule_stats.sh"), \
        "[F] 先 gen_stats 后 push(推送时序)"

    # update_all.sh 挂载点(2026-07-30 方案C)已在位, 本批不重复挂(盲推由 --skip-if-same 幂等挡)
    ua_src = (SCRIPTS / "update_all.sh").read_text(encoding="utf-8")
    assert 'bash "$REPO/scripts/push_schedule_stats.sh"' in ua_src, \
        "[F] update_all.sh 既有挂载点仍在(本批未动)"


# ============================ [G] 隔离证明 ============================

def test_g_isolation_proof():
    """§18 L48/L50: 本测试文件全程只打桩, 不含任何执行外部进程/裸改环境变量的调用。

    只查 import 行(查全文会撞自指: 断言串本身含关键词)。
    """
    src = Path(__file__).read_text(encoding="utf-8")
    imports = [ln for ln in src.splitlines() if ln.startswith("import ") or ln.startswith("from ")]
    assert not any("subprocess" in ln for ln in imports), "[G] 不导入进程执行模块(绝不 exec 业务脚本)"
    assert not any("os" == ln.split()[1] for ln in imports if ln.startswith("import ")), \
        "[G] 不导入 os(无裸写 os.environ 面, L56)"
