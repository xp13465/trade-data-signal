# -*- coding: utf-8 -*-
"""verify-r2 逐通道明细留存(2026-12-06)自测。

背景(docs/ops/r2-etf-upload-design-20261206.md Q2 + docs/ops/r2-sunday-recheck-20261206.md 步骤5-3):
  r2_upload_async.sh `_run_r2_upload_impl` 收尾原只把 tmp_log 的「最后一行非 R2_LOCK 行」
  (awk 尾行)镜像进主日志, verify-r2 的「模式=」行与逐通道摘要行随 tmp_log 删除不可回溯
  (云上 12-04~12-06 实测: 主日志 [verify-r2] 行仅 1 行尾行, 全量 grep「模式=」0 命中)。
  改动 = 在 `_mirror_r2_lock_events` 之后、awk 尾行之前为 desc="verify-r2" 增加特判:
  明细行进主日志; 「对账 N/M」进度行剔除(周日全量 ~3万 key 每 100 个一行会刷屏);
  FAILED_FILES / notify 告警失败行(无 [verify-r2] 前缀)一并纳入; awk 尾行逐字不动。

本测试(零网络/零 R2/不跑真实 deploy 链/不写生产目录): 从 r2_upload_async.sh **静态抽取**
特判块与 awk 尾行**原文**执行(不复制第二份实现, 防 §5.4⑦ 复现脚本同构漂移), 在 pytest tmp
桩日志上断言行为预期:
  ① 主日志 verify 段从仅 1 行尾行变约 20~40 行(含「模式=周日全量对账」);
  ② 「对账 N/M」进度行 0 条;
  ③ awk 尾行「✓ 对账完成, 自动补传 N 个」仍保留(特判块插入不改 awk 原文);
  ④ 单趟镜像增量字节有限(< 8KB ⇒ ≈ 10~30KB/天量级, 无刷屏风险);
  ⑤ desc≠verify-r2 的其余通道不进特判(行为零变化);
  ⑥ FAILED_FILES / 「⚠ notify 告警发送失败」行一并纳入; R2_LOCK/等锁心跳行不误留;
  ⑦ 判别力关: 特判 grep 模式故意改坏(换不存在字面量)⇒ 主日志退回仅 1 行尾行
     (证明 ①~⑥ 断言在「加了等于没加」时真红)。
"""
import re
import shlex
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SH = REPO / "scripts" / "r2_upload_async.sh"
SRC = SH.read_text(encoding="utf-8")

# 特判块锚点(改动落点; 漂移即本测试红, 提示同步抽取逻辑)
SPECIAL_START = '  if [ "$desc" = "verify-r2" ]; then'

# 周日全量模式行的正则断言用(真实生产格式见 upload_r2.py cmd_verify_r2:
# "[verify-r2] 模式=周日全量对账" / "模式=平日增量对账")
PROGRESS_RE = re.compile(r"对账 [0-9]+/[0-9]+")
VR_RE = re.compile(r"\[verify-r2\]")

# 与 upload_r2.py _R2_CHANNELS 18 个通道 label 同名(仅用于构造贴近真实形态的桩日志)
CHANNELS = [
    "lab", "trade-sim", "trade-sim-json", "index", "etf-hist", "fund-nav",
    "accum-nav", "industry", "public-fund", "offshore-fund", "fund-score",
    "etf-score", "kelly-parts", "kelly-parts-sdc", "kelly-snapshots",
    "data-large", "all-data", "news-digest",
]


def _extract_special_block() -> str:
    """从脚本原文抽取 verify-r2 特判块(含 if...fi), 逐字执行防同构漂移。"""
    assert SPECIAL_START in SRC, "特判块锚点缺失: r2_upload_async.sh 特判被删/改形?"
    start = SRC.index(SPECIAL_START)
    end = SRC.index("\n  fi\n", start) + len("\n  fi")
    return SRC[start:end]


def _extract_awk_tail() -> str:
    """抽取 awk 尾行原文(唯一); 特判块不得改动它。"""
    lines = [
        l for l in SRC.splitlines()
        if l.lstrip().startswith("awk '!/^R2_LOCK: ") and "tee -a" in l
    ]
    assert len(lines) == 1, f"awk 尾行应恰有 1 处, 实得 {len(lines)}"
    return lines[0]


def _build_stub_log() -> str:
    """构造贴近真实 verify-r2 子进程输出的桩 tmp_log(含 R2_LOCK/心跳/进度/摘要/尾行)。"""
    lines = [
        "R2_LOCK: 2026-12-06 22:20:23.621 +08:00 verify-r2 acquired lock=EX global",
        "⏳ 等待 R2 上传锁 30s(上限 6000s, 持锁进程可用 lsof /tmp/xxx 排查)",
        "[verify-r2] 模式=周日全量对账",
    ]
    for i, ch in enumerate(CHANNELS):
        if ch in ("lab", "fund-nav"):
            lines.append(f"[verify-r2] {ch}: 平日增量 0 个 + 独立链产物 5 个 + 全池抽样 100 个")
            for n in (100, 200, 300):  # 进度行样例(应被过滤)
                lines.append(f"[verify-r2] {ch}: 对账 {n}/53081")
            if ch == "fund-nav":
                lines.append(
                    "[verify-r2] fund-nav: 发现 5 个不一致/缺失 key(共查 53081), 自动补传: "
                    "data/etf_national_team-1m.json, data/etf_national_team-1y.json, "
                    "data/etf_national_team-3m.json, data/etf_national_team-6m.json, "
                    "data/schedule_stats.json")
            else:
                lines.append(f"[verify-r2] {ch}: 共查 53081 key 全部一致 ✓")
        elif ch == "news-digest":
            lines.append(f"[verify-r2] {ch}: 无需对账 key, 跳过")
        else:
            lines.append(f"[verify-r2] {ch}: 平日增量 12 个 + 独立链产物 2 个 + 全池抽样 100 个")
            lines.append(f"[verify-r2] {ch}: 对账 100/53081")
            lines.append(f"[verify-r2] {ch}: 共查 53081 key 全部一致 ✓")
    lines.append("FAILED_FILES: fund-nav/news_digest_extra.json")
    lines.append("⚠ notify 告警发送失败(不阻塞): [Errno 61] Connection refused")
    lines.append("[verify-r2] ✓ 对账完成, 自动补传 5 个; 涉及文件名: data/etf_national_team-1m.json, "
                 "data/etf_national_team-1y.json, data/etf_national_team-3m.json, "
                 "data/etf_national_team-6m.json, data/schedule_stats.json")
    return "\n".join(lines) + "\n"


def _run_mirror(block: str, awk_line: str, desc: str, stub: str, tmp_path: Path,
                broken: bool = False) -> str:
    """执行「特判块 + awk 尾行」原文(经 bash), 返回镜像后的主日志内容。broken=True 时把
    特判 grep 模式故意改坏(不存在字面量), 模拟「加了等于没加」做判别力关。"""
    tmp_log = tmp_path / f"tmp_{desc}.log"
    main_log = tmp_path / f"main_{desc}.log"
    tmp_log.write_text(stub, encoding="utf-8")
    if broken:
        block = block.replace(
            r"\[verify-r2\]|FAILED_FILES|^⚠ notify 告警发送失败",
            "__NO_SUCH_PATTERN__")
        assert block != _extract_special_block(), "判别力关改坏失败: 模式串未替换"
    script = "\n".join([
        f"desc={shlex.quote(desc)}",
        f"tmp_log={shlex.quote(str(tmp_log))}",
        f"LOG={shlex.quote(str(main_log))}",
        block,
        awk_line,
        "",
    ])
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, f"harness rc={r.returncode} stderr={r.stderr}"
    return main_log.read_text(encoding="utf-8")


def _vr_count(main_log: str) -> int:
    return len(VR_RE.findall(main_log))


# ---- 形状守卫: 改动落点与顺序 ----

def test_special_block_shape_and_order():
    """特判块必须位于最后一次 _mirror_r2_lock_events 之后、awk 尾行之前(镜像顺序不乱)。"""
    block = _extract_special_block()
    # 过滤「对账 N/M」进度行 + 纳入 FAILED_FILES/notify 失败行的三组模式必须在场
    assert "对账 [0-9]+/[0-9]+" in block
    assert "FAILED_FILES" in block
    assert "notify 告警发送失败" in block
    mirror_last = SRC.rindex('_mirror_r2_lock_events "$tmp_log"')
    i_block = SRC.index(SPECIAL_START)
    i_awk = SRC.index("awk '!/^R2_LOCK: ")
    assert mirror_last < i_block < i_awk, "特判块须在 _mirror_r2_lock_events 之后、awk 尾行之前"
    # kill 分支(看门狗)不进特判: 特判块内不应有 kill/return
    assert "kill" not in block and "return" not in block


def test_awk_tail_line_untouched():
    """awk 尾行逐字唯一(原 L335, 特判插入后仅行号偏移 +9, 内容零变化)。"""
    awk_line = _extract_awk_tail()
    assert "$tmp_log" in awk_line and "$LOG" in awk_line
    assert "R2_LOCK: " in awk_line and "last" in awk_line


# ---- 行为预期 ①~⑦(桩日志执行) ----

def test_verify_detail_retained_and_progress_filtered(tmp_path):
    """① 明细 20~40 行(含模式行) ② 进度行 0 条 ③ 尾行保留 ⑥ FAILED/notify 行纳入、
    R2_LOCK/心跳不误留 ④ 单趟增量字节有限。"""
    main = _run_mirror(_extract_special_block(), _extract_awk_tail(),
                       "verify-r2", _build_stub_log(), tmp_path)
    # ① 明细规模: 模式 1 + 通道摘要 + 尾行(特判一次 + awk 一次) ⇒ 约 20~40
    assert _vr_count(main) >= 20, f"[verify-r2] 行过少: {_vr_count(main)}"
    assert _vr_count(main) <= 40, f"[verify-r2] 行过多(刷屏风险): {_vr_count(main)}"
    assert "模式=周日全量对账" in main
    # ② 进度行 0 条
    assert PROGRESS_RE.search(main) is None, f"进度行漏过滤: {PROGRESS_RE.findall(main)[:3]}"
    # ③ 尾行保留(awk 逐字未动; 特判也会镜像一次 ⇒ 恰 2 次, 与调研预期「重复一次无害」一致)
    assert main.count("[verify-r2] ✓ 对账完成, 自动补传 5 个;") == 2
    # ⑥ 无前缀行纳入; R2_LOCK/心跳不误留
    assert "FAILED_FILES: fund-nav/news_digest_extra.json" in main
    assert "⚠ notify 告警发送失败(不阻塞)" in main
    assert "R2_LOCK: " not in main
    assert "等待 R2 上传锁" not in main
    # ④ 单趟镜像增量有限(≈ 10~30KB/天 @ 7 趟 ⇒ 单趟 < 8KB)
    assert 500 < len(main.encode("utf-8")) < 8192, f"单趟镜像字节数异常: {len(main.encode('utf-8'))}"


def test_other_channels_unchanged(tmp_path):
    """⑤ desc≠verify-r2 不进特判: 同桩日志下主日志仅剩 awk 尾行 1 行(其余 17 通道行为零变化)。"""
    main = _run_mirror(_extract_special_block(), _extract_awk_tail(),
                       "upload-lab", _build_stub_log(), tmp_path)
    assert _vr_count(main) == 1, f"非 verify-r2 通道不应镜像明细: {_vr_count(main)}"
    assert "模式=" not in main
    assert "[verify-r2] ✓ 对账完成, 自动补传 5 个;" in main  # awk 尾行仍在


def test_discrimination_broken_pattern(tmp_path):
    """⑦ 判别力关: 特判 grep 模式改坏 ⇒ 主日志退回仅 1 行尾行(上面 ①~⑥ 断言真红)。"""
    main = _run_mirror(_extract_special_block(), _extract_awk_tail(),
                       "verify-r2", _build_stub_log(), tmp_path, broken=True)
    assert _vr_count(main) == 1, f"改坏后应仅剩 awk 尾行 1 行, 实得 {_vr_count(main)}"
    assert "模式=周日全量对账" not in main
    assert "FAILED_FILES" not in main
    # 尾行仍由 awk 保留(③ 在坏模式下也不丢)
    assert "[verify-r2] ✓ 对账完成, 自动补传 5 个;" in main
