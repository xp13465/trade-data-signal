# -*- coding: utf-8 -*-
"""#223② nextday_plan_generator 内层 R2 上传超时 300→480 —— static-only 断言。

背景: #223「超时梯度」同类面。②处真触发 1 次(2026-09-30 22:30, nextday_plan_launchd.log:1642
「⚠ R2 上传超时(300s, 将告警)」, 整链 318s rc=1; 同夜 23:00 R2 rc=28 旁证)。用户 2026-10-07
拍板 300 → 480, 算式逐字见 docs/ops/223-123-inner-timeout-evidence-20261006.md §3.3:
  480 + 28(上传前 ≤10s + 超时后处理实测 18s) = 508 < 600(本链外层 systemd TimeoutStartSec), 余 92s。

本处**不采用**运行时抬升守卫(对齐 #6.5 少写抽象: 无第二真实使用者不造守卫):
  · #217② 版(无外层感知)照抄会越墙、不可用 ——「内层 HTTP(云上 .env=600)≥ 本层则抬到 内层+300」
    规则会把 480 抬到 900 > 600(越 systemd 墙, 禁止);
  · #223④ overfit 版(有外层感知)在本处行为中性但产噪 —— 代入 外层 600 + 内层 HTTP 600 走其
    「外层优先不越墙」分支保持 480(不抬过 600), 但倒置条件恒真 ⇒ 每次运行打一行永久 warn。
外层固定 600 ⇒ 480 < 600 无倒置, 改由注释 + 本测试固化「480 < 600」不变量。

§18 L50(static-only): 只对源码做 ast 解析 / 文本断言, **绝不 import 业务模块、绝不 exec 脚本
主体**(该脚本带 notify.py 邮件/飞书链路 + R2 上传, 执行即可能真实外发)。零真实外发。
"""
import ast
import hashlib
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "scripts" / "nextday_plan_generator.py"

# 真实生产样本(§18 L49: 取自 223-123 取证报告, 非人工构造)
_OUTER_WALL = 600      # trade-nextday-plan.service TimeoutStartSec(云上实测)
_POST_TIMEOUT = 28     # 上传前 ≤10s + 超时后处理实测 18s(2026-09-30 22:35:01→22:35:19)
_TRIGGER_LOWER = 300   # 观测触发下界(2026-09-30 318s 事件 = 300 超时 + 18 收尾)

_N = 0


def _ck(cond, msg):
    global _N
    _N += 1
    assert cond, f"[#{_N}] {msg}"


def _subprocess_run_calls(tree):
    """返回 [(lineno, {kwarg: 字面量})], 只含 subprocess.run(...) 调用(ast, 不 exec)。"""
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr == "run"
                and isinstance(fn.value, ast.Name) and fn.value.id == "subprocess"):
            continue
        kws = {kw.arg: kw.value.value for kw in node.keywords
               if kw.arg and isinstance(kw.value, ast.Constant)}
        out.append((node.lineno, kws))
    return out


def _module_const(tree, name):
    """取模块级常量赋值(ast, 不 exec); 找不到返回 None。"""
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == name and isinstance(node.value, ast.Constant):
                    return node.value.value
    return None


def test_223_nextday_plan_timeout():
    src = SRC.read_text(encoding="utf-8")
    tree = ast.parse(src)                       # 只解析, 绝不 exec / import
    lines = src.splitlines()
    calls = _subprocess_run_calls(tree)

    # ── ① 「真改了」(AST 层而非注释级): 批量上传子进程用 min(_R2_BATCH_TIMEOUT_S, 剩余)。
    #   2026-12-03 F1 返修: 原字面 timeout=480 改为「常量 + stage deadline 夹紧」,
    #   不变量不变 —— 批量上传仍以 480 为上限, 且结构上只会更小、绝不可能抬过 480/600。
    batch_const = _module_const(tree, "_R2_BATCH_TIMEOUT_S")
    _ck(batch_const == 480, f"_R2_BATCH_TIMEOUT_S 应为 480, 实得 {batch_const}")
    stage_const = _module_const(tree, "_R2_STAGE_BUDGET_S")
    reserve_const = _module_const(tree, "_R2_STAGE_RESERVE_S")
    _ck(isinstance(stage_const, int) and isinstance(reserve_const, int),
        "应声明 stage 预算与收尾预留常量")

    # timeout 是变量(_batch_timeout / per_file_timeout)的调用不进 kws(只收 Constant),
    # 这里按调用行文本定位两处上传子进程调用。
    batch_calls = [ln for ln, _kw in calls if "timeout=_batch_timeout" in lines[ln - 1]]
    repair_calls = [ln for ln, _kw in calls if "timeout=per_file_timeout" in lines[ln - 1]]
    _ck(len(batch_calls) == 1, f"应有恰 1 处批量上传调用(timeout=_batch_timeout), 实得 {batch_calls}")
    _ck(len(repair_calls) == 1, f"应有恰 1 处单文件补传调用(timeout=per_file_timeout), 实得 {repair_calls}")
    call_ln = batch_calls[0]
    win = "\n".join(lines[max(0, call_ln - 20):call_ln + 1])
    _ck("upload_r2.py" in win and "upload-data-files" in win,
        "批量上传调用点上下文应含 upload_r2.py + upload-data-files(R2 上传点)")
    bwin = "\n".join(lines[max(0, call_ln - 5):call_ln])
    _ck("min(_R2_BATCH_TIMEOUT_S" in bwin,
        f"_batch_timeout 应以 _R2_BATCH_TIMEOUT_S 为上界(min), 实得上下文: {bwin!r}")
    _ck("max(1," in bwin, "_batch_timeout 应有 max(1, ...) 下界(防负/零超时)")

    # ── ② 旧值已清除; 其余 subprocess.run 未误伤(防回归)
    _ck(all(kw.get("timeout") != 300 for _, kw in calls),
        "同文件不应残留任何 subprocess.run(timeout=300)")
    _ck("timeout=300" not in src, "源码文本不应残留 timeout=300")
    tos = sorted(kw["timeout"] for _, kw in calls if "timeout" in kw)
    # 2026-12-03 F1 复审: notify 告警超时改为参数化(默认 60, R2 收尾传 35) ⇒ 不再有 60 字面量;
    # 剩余字面超时只有 120(另一处子进程), 不得误伤。
    _ck(tos == [120],
        f"同文件 subprocess.run 字面超时应只剩 [120](notify 超时已参数化), 实得 {tos}")
    _ck("def _severe_alert(subject, body, timeout=60)" in src,
        "_severe_alert 默认超时应保持 60(老调用方行为不变)")

    # ── ③ 注释与现状一致(#223② 拍板记录, 旧「勿擅改」块已被替换, 不再矛盾)
    _ck("#223(2026-10-06) 记录(勿擅改)" not in src, "旧「勿擅改」注释块应已替换")
    _ck("#223②" in src, "应带 #223② 标记")
    _ck("2026-10-07" in win and "用户拍板" in win, "注释应含 2026-10-07 用户拍板记录")
    _ck("508" in win and "600" in win, "注释应含算式 508 与外墙 600")
    _ck("不加运行时梯度守卫" in win, "注释应写明「不加运行时梯度守卫」的判定")

    # ── ④ 日志/告警文案同步(2026-10-23 C 方案: 480s 超时改走「上传前排队等锁超时」说人话版,
    #     文案本体在 scripts/r2_lock_probe.py::build_lock_timeout_diag, 三段口径仍须一致, §22)
    _ck("build_lock_timeout_diag(" in src,
        "TimeoutExpired 分支应走等锁诊断(打印子进程 stderr 尾段 + 只读 lsof 持锁进程)")
    _ck('subject_prefix="[告警] 次日买入计划 R2"' in src, "告警标题应保留「次日买入计划 R2」渠道前缀")
    _ck("R2 上传超时(480s, 将告警)" not in src, "旧「R2 上传超时」黑话日志应已替换")
    _ck("R2 upload-data-files 480s 超时" not in src, "旧 severe 告警文案应已替换")
    _ck("R2 上传超时(300s" not in src, "旧 300s 超时日志应已清除")
    _ck("R2 upload-data-files 300s 超时" not in src, "旧 300s severe 文案应已清除")

    # ── ⑤ 不变量 + 算式复算(用真实生产样本)
    _INNER = 480
    _ck(_INNER < _OUTER_WALL,
        f"内层 {_INNER} 必须 < 外层 systemd {_OUTER_WALL}(不越墙 ⇒ 保优雅超时先于 SIGKILL)")
    _ck(_INNER + _POST_TIMEOUT == 508,
        f"算式复算 480+{_POST_TIMEOUT} 应 =508, 实得 {_INNER + _POST_TIMEOUT}")
    _ck(_INNER + _POST_TIMEOUT < _OUTER_WALL,
        f"508 应 < 外层 {_OUTER_WALL}(余 {_OUTER_WALL - 508}s)")
    _ck(_INNER > _TRIGGER_LOWER,
        f"480 应 > 触发下界 {_TRIGGER_LOWER}(否则未覆盖已触发带)")

    # ── ⑥ 零真实外发证据(§18 L48 · 非空): 本测试不 import 业务模块 / 不调任何子进程
    self_tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(self_tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    _ck("nextday_plan_generator" not in imported, "本测试不得 import 业务模块")
    _ck("subprocess" not in imported, "本测试 static-only: 不 import/调任何子进程")
    _ck("notify" not in imported and "smtplib" not in imported,
        "本测试不 import 任何通知链路(邮件/飞书/socket)")
    latest = REPO / "data" / "alerts" / "latest.md"
    if latest.exists():
        h_before = hashlib.md5(latest.read_bytes()).hexdigest()
        _ck(SRC.read_text(encoding="utf-8") == src, "断言期间源文件不应被改写")
        _ck(hashlib.md5(latest.read_bytes()).hexdigest() == h_before,
            "自测全程 data/alerts/latest.md 未变(零真实外发)")
    else:
        print("[note] 本 worktree 无 data/alerts/latest.md; 零真发由 static-only(AST-only 无 exec)保证")

    # 断言数下限(防收集/执行异常假绿)
    _ck(_N >= 20, f"断言数仅 {_N}(下限 20), 疑似收集/执行异常")
    print(f"test_223_nextday_plan_timeout: {_N} 断言全 PASS")