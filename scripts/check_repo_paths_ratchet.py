#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_repo_paths_ratchet.py — #195 路径守卫「棘轮」机检(方案 §4.6 R1-R3)。

背景:全仓 57 个 shell 脚本曾写死 `(REPO|GIT_REPO|TRADE_DIR|STATICDATA_REPO):-/Users/linhuichen`
mac 默认值(#195 分批迁移到 scripts/lib 的单点 resolve_repo)。本脚本=防回潮棘轮:

  R1(回潮面):含上述 pattern 的**代码行**所在的 .sh 必须仍在「已知集合」(= 已迁移 MIGRATED ∪
     迁移基线 PENDING_BASELINE)内;都不在 = 新脚本重新写死 mac 路径 → FAIL。
  R2(迁移面):MIGRATED 内每个文件必须**恰好 1 行** source lib 且**恰好 1 行** resolve_repo 调用。
  R3(残留面):MIGRATED 内每个文件**不得**有 `/Users/linhuichen` 默认写法的**代码行**(注释内提及允许)。
      ⚠️ 2026-10-06 返修:原正则 `:/Users/linhuichen` **匹配不到主流病灶形态 `:-/Users/linhuichen`**
      ⇒ 全仓代码行命中 0 ⇒ R3 恒 PASS,**空转闸门**(独立审复现)。已改为 `:-?/Users/linhuichen`
      (同时覆盖 `:-/` 与 `:/`),并加「恒在自检」(见下)+「变异自测 `--selftest`」双重钉死。
  R4(假兜底面,#205 增):MIGRATED 内每个文件**不得**自己写 `REPO="${REPO:-...}"` /
      `GIT_REPO="${GIT_REPO:-...}"`(自身赋值形态)。**位置无关**——接 lib 后正解是 `export REPO GIT_REPO`,
      任何自赋值都是病灶:放 resolve_repo 之后 = 永不生效的死代码(且给人「有兜底」假象);放 source 之前 =
      抢先设 REPO ⇒ resolve_repo「env 优先」分支取到错值(比死代码更坏)。#205 病灶:restore 两脚本
      用 `REPO="${REPO:-$(pwd)}"` 假兜底 + **未 export**,云上裸调用(灾难恢复场景)拿不到 .env 凭证 exit=1。
      ⚠️ 已知盲区:只认**双引号**形态 `"${...}"`,无引号 `REPO=${REPO:-$(pwd)}` 不命中(现仓 0 实例;如需收口扩正则)。
  R5(.py 回潮面,2026-11-30 组5 体检 e P2-3 增):`scripts/**/*.py` 的**代码行**写死 mac 路径
      (`/Users/linhuichen`,注释/docstring 豁免)必须落在「按文件计数的基线 PY_PENDING_BASELINE」内;
      新文件出现或已知文件**计数增加** = 回潮 → FAIL。计数减少 = INFO(建议把基线调小,棘轮只收紧)。
      基线快照 = 2026-11-30 体检 e:27 个文件 / 48 行(scripts 内、非 tests、AST 剔除注释与 docstring)。
      代码行判定**按 needle 出现位置**(2026-11-30 独立审 P1 返修):仅当该行所有 needle 都落在
      注释区间 / docstring 区间内才豁免;`P = "/Users/linhuichen/x"  # local default` 这种
      「代码 + 行尾注释」算命中(旧版整行豁免会吞真代码行,已由恒在自检混合样本钉死)。

判定用**代码行**(行首 `#` 视为注释跳过):lib 自身头注释里对病灶的举例提及不算命中。

**恒在自检(防再次空转,§18 L49 假样本养绿根治)**:每次运行都先用标准病灶样本
`REPO="${REPO:-/Users/linhuichen/x}"` 反查 R3 正则「至少能匹配到一个已知病灶」;匹配不到 → 直接 FAIL
(即「正则自己失效」= 空转,不允许静默 PASS)。

**变异自测 `--selftest`(一条命令验闸门真能响)**:构造临时树,把已迁移文件的 env 默认值**改回**
写死 mac 路径 → 断言 ratchet **必须 FAIL**;同时跑未变异负对照断言 **PASS**(证自测装置本身非恒 FAIL)。
`python3 scripts/check_repo_paths_ratchet.py --selftest`;rc=0 = 自测通过。

⚠️ 本脚本**只创建、不挂任何 deploy 链 / 不设 cron**(方案 §7.2 待拍板#2:先独立手动跑,观察后再议
挂链)。用法:`python3 scripts/check_repo_paths_ratchet.py`;rc=0 = PASS。

随批次推进:某批迁移的文件从 PENDING_BASELINE **删**、加入 MIGRATED(R1 只收紧不放松)。
"""
import ast
import io
import os
import re
import sys
import tokenize
from pathlib import Path

# RATCHET_ROOT:测试/变异自测用「仓根覆盖」(默认 = 本脚本所在仓根);生产/日常不设。
ROOT = Path(os.environ.get("RATCHET_ROOT") or Path(__file__).absolute().parent.parent).absolute()
SCRIPTS = ROOT / "scripts"

# 已迁移(批1 + 批2 + 批3 + 批4 + 批5 + 批6):60 个脚本
MIGRATED = {
    # 批1
    "scripts/check_r2_consistency.sh",
    "scripts/cloud_unit_patrol.sh",
    # 批2(巡检/告警本体 10 个)
    "scripts/check_data_gap_alerts.sh",
    "scripts/monitor_72h.sh",
    "scripts/nextday_gap_check.sh",
    "scripts/on_skip_notify.sh",
    "scripts/overfit_monitor.sh",
    "scripts/r2_upload_skip_notify.sh",
    "scripts/schedule_monitor.sh",
    "scripts/self_heal.sh",
    "scripts/turnover_backfill_skip_notify.sh",
    "scripts/uptime_check.sh",
    # 批3(生产主链 9 个)
    "scripts/backup_db.sh",
    "scripts/brief_push_wrapper.sh",
    "scripts/deploy.sh",
    "scripts/intraday_snapshot.sh",
    "scripts/kelly_intraday_rerun.sh",
    "scripts/nextday_plan.sh",
    "scripts/run_daily_brief.sh",
    "scripts/s06_snapshot.sh",
    "scripts/update_all.sh",
    # 批4(其余 unit 直调单点任务 21 个)
    "scripts/backfill_metrics.sh",
    "scripts/etf_national_team_backfill.sh",
    "scripts/fapi_daily_syn.sh",
    "scripts/futures_backfill.sh",
    "scripts/gold_night.sh",
    "scripts/lhb_backfill.sh",
    "scripts/pf_score_daily.sh",
    "scripts/pf_score_weekly.sh",
    "scripts/public_fund_daily.sh",
    "scripts/public_fund_estimation.sh",
    "scripts/public_fund_full.sh",
    "scripts/public_fund_quarterly.sh",
    "scripts/run_ab_direction_anchor.sh",
    "scripts/rzhb_backfill.sh",
    "scripts/stage0_manager.sh",
    "scripts/stage0_nav.sh",
    "scripts/stage0_overview.sh",
    "scripts/stage0_risk.sh",
    "scripts/turnover_backfill.sh",
    "scripts/update_lab.sh",
    "scripts/us_stock_morning.sh",
    # 批5(链内被调 / 变体 / 孤儿 16 个, 收尾批)
    "scripts/backfill_indices.sh",
    "scripts/build_echarts.sh",
    "scripts/check_signals.sh",
    "scripts/collect.sh",
    "scripts/fix_turnover_partial_20260814.sh",
    "scripts/fund_nav_upload_async.sh",
    "scripts/migrate_large_json_out_of_git.sh",
    "scripts/pipeline.sh",
    "scripts/push_schedule_stats.sh",
    "scripts/r2_upload_async.sh",
    "scripts/stage0_full_manual.sh",
    "scripts/staticdata_backup_async.sh",
    "scripts/staticdata_sync.sh",
    "scripts/sync_fund_score_to_d1.sh",
    "scripts/update_all_serial.sh",
    "scripts/verify_backup.sh",
    # 批6(#205, 2026-10-17):restore 两脚本接 repo_paths.sh(灾难恢复场景裸调用可用)
    "scripts/restore-large-json.sh",
    "scripts/restore-r2-backup.sh",
}

# 迁移基线(批1 时刻仍未迁移的 56 个已知病灶 = §2 的 57 减去本批已迁的 check_r2_consistency.sh)。
# 随各批推进:该批文件从此集合删除并移入 MIGRATED(批2 删 10,批3 删 9,批4 删 21,批5 删 16 ⇒ 余 0,
# 全仓 57 个 mac 字面量脚本已全部迁移)。保留空集以维持「R1 = known = MIGRATED ∪ PENDING」语义不变。
PENDING_BASELINE = set()

# ── R5(.py 回潮面,2026-11-30 组5):scripts/**/*.py 代码行写死 mac 路径的基线(文件 → 允许行数)──
# 快照 = 体检 e P2-3:27 个文件 / 48 行(AST 剔除注释与 docstring 后的**代码行**)。
# 棘轮语义:出现新文件 = FAIL;已知文件计数**增加** = FAIL;计数减少 = INFO(建议下调基线)。
# 迁移完某文件(改用 repo_paths/env)后,把该行从本表删除或下调计数(R1/R5 只收紧不放松)。
# 本脚本自身也在表内(5 行 = R3 正则/恒在样本/输出文案/变异样本,测试闸门本体必需的 needle)。
PY_NEEDLE = "/Users/" + "linhuichen"
PY_PENDING_BASELINE = {
    "scripts/agent_inbox_watcher.py": 2,
    "scripts/backfill_futures_acc.py": 1,
    "scripts/backfill_futures_acc_7_15.py": 1,
    "scripts/backtest_buy_aux.py": 3,
    "scripts/check_large_json_excluded.py": 1,
    "scripts/check_loss_rules_vs_mining.py": 1,
    "scripts/check_repo_paths_ratchet.py": 5,
    "scripts/check_version_consistency.py": 1,
    "scripts/feishu_ws_listener.py": 3,
    "scripts/fetch_news.py": 2,
    "scripts/gen_daily_brief.py": 2,
    "scripts/gen_kelly_loss_features.py": 1,
    "scripts/gen_kelly_mode_s06_state.py": 2,
    "scripts/large_json_excludes.py": 1,
    "scripts/lhb_history_backfill.py": 1,
    "scripts/notify.py": 1,
    "scripts/r2_capacity_measure.py": 1,
    "scripts/r2_delete_prefix.py": 1,
    "scripts/r2_list_prefix.py": 1,
    "scripts/sensenova-proxy-healthcheck.py": 2,
    "scripts/sensenova-rotate-proxy-kimi.py": 4,
    "scripts/shadow_track_md.py": 1,
    "scripts/standby_sync.py": 2,
    "scripts/staticdata_write_guard.py": 1,
    "scripts/thinking_proxy.py": 1,
    "scripts/token_cache_stats.py": 1,
    "scripts/upload_r2.py": 5,
}

PATTERN = re.compile(r"(REPO|GIT_REPO|TRADE_DIR|STATICDATA_REPO):-/Users/linhuichen")
# R3 残留面正则:2026-10-06 返修 —— `:-?` 同时覆盖 `:-/Users/...`(全仓主流形态)与 `:/Users/...`。
MAC_DEFAULT = re.compile(r":-?/Users/linhuichen")
# R4 假兜底面:MIGRATED 内任何 REPO/GIT_REPO 自身赋值(位置无关,见 docstring R4)。接 lib 后正解是
# `export REPO GIT_REPO`;自赋值恒为病灶(后置=死代码,前置=抢先设 env 取错值)。只认双引号形态,不误伤
# `export REPO GIT_REPO` 等;无引号 `REPO=${REPO:-...}` 是已知盲区(现仓 0 实例)。
FAKE_FALLBACK = re.compile(r'^(export\s+)?(REPO|GIT_REPO)="\$\{(REPO|GIT_REPO):-')
SRC_RE = re.compile(r"^source\s+.*lib/repo_paths\.sh")
RES_RE = re.compile(r"^resolve_repo\s")

# 恒在自检样本:任何一次运行都必须能匹配到它,否则 = R3 空转(§18 L49)。
_VACUITY_PROBE = 'REPO="${REPO:-/Users/linhuichen/code/trade-data}"'


def _iter_scripts():
    for p in sorted(SCRIPTS.rglob("*.sh")):
        rel = p.relative_to(ROOT).as_posix()
        if "/worktrees/" in rel:
            continue
        yield rel, p


def _code_lines(text: str):
    for ln in text.splitlines():
        if ln.lstrip().startswith("#"):
            continue
        yield ln


def _iter_py():
    for p in sorted(SCRIPTS.rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        if "/worktrees/" in rel:
            continue
        parts = rel.split("/")
        if "tests" in parts or (parts and parts[0] == "tests"):
            continue
        yield rel, p


def _char_col(line: str, byte_col: int) -> int:
    """AST 的 col_offset 是 UTF-8 **字节**偏移;转成字符下标(与 tokenize/字符串下标同口径)。"""
    if byte_col <= 0:
        return 0
    return len(line.encode("utf-8")[:byte_col].decode("utf-8", "replace"))


def _py_exempt_spans(tree: ast.AST, lines: list[str]) -> dict[int, list[tuple[int, int]]]:
    """→ {行号: [(起始列, 结束列), ...]}(字符下标、半开区间)。

    只豁免两类「提及 mac 路径不算代码」的**字符区间**:
      ① docstring(模块/类/函数首条字符串表达式)覆盖的区间(多行时中间整行);
      ② 注释 token 本身(行尾注释只豁免注释那段,**不豁免同一行的代码部分**)。
    """
    spans: dict[int, list[tuple[int, int]]] = {}

    def _add(row: int, c0: int, c1: int) -> None:
        spans.setdefault(row, []).append((c0, c1))

    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if not (body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            continue
        c = body[0].value
        r0, r1 = c.lineno, c.end_lineno or c.lineno
        if not (1 <= r0 <= len(lines) and 1 <= r1 <= len(lines)):
            continue
        c0 = _char_col(lines[r0 - 1], c.col_offset)
        c1 = _char_col(lines[r1 - 1], c.end_col_offset or 0)
        if r0 == r1:
            _add(r0, c0, c1)
        else:
            _add(r0, c0, len(lines[r0 - 1]))
            for r in range(r0 + 1, r1):
                _add(r, 0, len(lines[r - 1]))
            _add(r1, 0, c1)
    try:
        for tok in tokenize.generate_tokens(io.StringIO("\n".join(lines)).readline):
            if tok.type == tokenize.COMMENT:
                _add(tok.start[0], tok.start[1], tok.end[1])
    except tokenize.TokenError:
        pass
    return spans


def _py_code_hit_lines(text: str) -> list[int] | None:
    """→ 含 mac 路径的**代码行**行号;无法解析 → None。

    ⚠️ 按 needle **出现位置**判豁免(2026-11-30 独立审 P1):仅当该行**所有** needle 出现位置都落在
    注释区间 / docstring 区间内才跳过整行;`P = "/Users/linhuichen/x"  # local default` 这种
    「代码 + 行尾注释」必须算命中(旧版整行豁免会吞掉真代码行)。
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    lines = text.splitlines()
    spans = _py_exempt_spans(tree, lines)
    hits: list[int] = []
    for i, line in enumerate(lines, 1):
        if PY_NEEDLE not in line:
            continue
        segs = spans.get(i, ())
        for m in re.finditer(re.escape(PY_NEEDLE), line):
            if not any(a <= m.start() < b for a, b in segs):
                hits.append(i)
                break
    return hits


def main() -> int:
    fails = []
    pass_n = 0

    # ── R3 恒在自检(防空转):R3 正则必须能匹配到标准病灶样本 ─────────────────────
    if not MAC_DEFAULT.search(_VACUITY_PROBE):
        fails.append(f"R3 空转自检: MAC_DEFAULT 匹配不到标准病灶样本 {_VACUITY_PROBE!r} "
                     f"(闸门失效, 见 §18 L49)")

    # ── R1:pattern 代码行所在文件必须 ∈ MIGRATED ∪ PENDING_BASELINE ─────────────
    pattern_files = set()
    for rel, p in _iter_scripts():
        text = p.read_text(encoding="utf-8", errors="replace")
        if any(PATTERN.search(ln) for ln in _code_lines(text)):
            pattern_files.add(rel)

    known = MIGRATED | PENDING_BASELINE
    for rel in sorted(pattern_files - known):
        fails.append(f"R1 回潮: {rel} 含 mac 默认 pattern 但不在白名单(已迁移 ∪ 基线)")
    # 棘轮收紧:基线文件若已不再命中 pattern,应已被移入 MIGRATED(提醒用,不判 FAIL)
    tightened = sorted(PENDING_BASELINE - pattern_files)

    # ── R2/R3:MIGRATED 文件必须规范迁移 ──────────────────────────────────────
    n_mac_total = 0
    for rel in sorted(MIGRATED):
        p = ROOT / rel
        if not p.exists():
            fails.append(f"R2 {rel}: 文件不存在")
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        n_src = sum(1 for ln in lines if SRC_RE.search(ln))
        n_res = sum(1 for ln in lines if RES_RE.search(ln))
        if n_src != 1:
            fails.append(f"R2 {rel}: source lib 行数={n_src}(应为 1)")
        if n_res != 1:
            fails.append(f"R2 {rel}: resolve_repo 调用行数={n_res}(应为 1)")
        n_mac = sum(1 for ln in _code_lines(text) if MAC_DEFAULT.search(ln))
        n_mac_total += n_mac
        if n_mac != 0:
            fails.append(f"R3 {rel}: 残留 `:-?/Users/linhuichen` 默认写法 {n_mac} 处(代码行,注释除外)")
        # R4(#205):resolve_repo 之后不得再有 REPO/GIT_REPO 自身赋值(死代码假兜底)
        n_fake = sum(1 for ln in _code_lines(text) if FAKE_FALLBACK.search(ln))
        if n_fake != 0:
            fails.append(f"R4 {rel}: 假兜底 REPO/GIT_REPO 自身赋值 {n_fake} 处"
                         f"(位置无关;接 lib 后应为 `export REPO GIT_REPO`,#205)")
        if n_src == 1 and n_res == 1 and n_mac == 0 and n_fake == 0:
            pass_n += 1

    # ── R5 恒在自检(防空转):代码行判定必须「代码样本命中 / docstring + 注释样本豁免」──
    _probe_ok = (_py_code_hit_lines("X = " + repr(PY_NEEDLE)) == [1]
                 and _py_code_hit_lines('"""' + PY_NEEDLE + '"""') == []
                 and _py_code_hit_lines("# " + PY_NEEDLE) == []
                 # 2026-11-30 独立审 P1:代码 + 行尾注释混合行必须照算命中(不许整行豁免)
                 and _py_code_hit_lines("P = " + repr(PY_NEEDLE + "/x") + "  # local default") == [1])
    if not _probe_ok:
        fails.append("R5 空转自检: .py 代码行判定失效"
                     "(代码样本与「代码+行尾注释」混合样本应命中 / docstring+纯注释样本应豁免)")

    # ── R5:scripts/**/*.py 代码行 mac 路径计数不得超基线 ─────────────────────────
    py_hits: dict[str, int] = {}
    for rel, p in _iter_py():
        hits = _py_code_hit_lines(p.read_text(encoding="utf-8", errors="replace"))
        if hits is None:
            fails.append(f"R5 {rel}: 无法解析(语法错误),无法判定是否回潮")
            continue
        if hits:
            py_hits[rel] = len(hits)
    for rel, n in sorted(py_hits.items()):
        allowed = PY_PENDING_BASELINE.get(rel, 0)
        if n > allowed:
            fails.append(f"R5 回潮: {rel} 代码行 mac 路径 {n} 处 > 基线 {allowed}"
                         f"(新写死或加行;改走 repo_paths/env 或登记基线理由)")
    py_tightened = sorted(
        (rel, allowed, py_hits.get(rel, 0))
        for rel, allowed in PY_PENDING_BASELINE.items()
        if py_hits.get(rel, 0) < allowed
    )

    # ── 输出 ────────────────────────────────────────────────────────────────
    print(f"[ratchet] ROOT={ROOT}")
    print(f"[ratchet] 扫描 scripts/**/*.sh:pattern 命中 {len(pattern_files)} 个"
          f"(白名单外 {len(pattern_files - known)})")
    print(f"[ratchet] MIGRATED {len(MIGRATED)} 个,PASS {pass_n};R3 残留命中={n_mac_total}")
    print(f"[ratchet] R3 正则健康自检: {MAC_DEFAULT.pattern!r} 命中标准样本 "
          f"{'OK' if MAC_DEFAULT.search(_VACUITY_PROBE) else 'FAIL(空转!)'}")
    print(f"[ratchet] 扫描 scripts/**/*.py(R5):命中 {len(py_hits)} 个文件 / "
          f"{sum(py_hits.values())} 行,基线 {len(PY_PENDING_BASELINE)} 文件 / "
          f"{sum(PY_PENDING_BASELINE.values())} 行")
    print(f"[ratchet] R5 代码行判定健康自检: "
          f"{'OK' if _probe_ok else 'FAIL(空转!)'}")
    if tightened:
        print(f"[ratchet] INFO 基线内已不再命中(建议移入 MIGRATED): {', '.join(tightened)}")
    if py_tightened:
        detail = "; ".join(f"{rel}({now}<{base})" for rel, base, now in py_tightened)
        print(f"[ratchet] INFO .py 基线内计数下降(建议下调基线): {detail}")
    for f in fails:
        print(f"[ratchet] FAIL {f}")
    if fails:
        print(f"[ratchet] RESULT=FAIL({len(fails)})")
        return 1
    print("[ratchet] RESULT=PASS")
    return 0


def selftest() -> int:
    """变异自测(§18 L49 假样本养绿根治):证明 R3/R4 闸门**真能响**,不是空转。

    做法:造临时仓根,放全部**真实已迁移文件**;①负对照(未变异)→ 期望 PASS;
    ②把 check_r2_consistency.sh 的 env 默认值改回写死 mac 路径(病灶形态)→ 期望 **FAIL**(R3);
    ③把 restore-r2-backup.sh 注入 `REPO="${REPO:-$(pwd)}"` 假兜底 → 期望 **FAIL**(R4,#205 增)。
    rc=0 = 自测通过(闸门非空转);任一断言不成立 = FAIL。
    """
    import shutil
    import subprocess
    import tempfile

    me = str(Path(__file__).absolute())
    ok = True

    def _run(root: Path):
        env = dict(os.environ, RATCHET_ROOT=str(root))
        r = subprocess.run([sys.executable, me], capture_output=True, text=True, env=env)
        return r.returncode, (r.stdout + r.stderr)

    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        (t / "scripts").mkdir(parents=True)
        for rel in sorted(MIGRATED):
            shutil.copy2(Path(__file__).absolute().parent.parent / rel, t / rel)

        # ① 负对照:未变异 → 必须 PASS(否则自测装置本身恒 FAIL,证据无效)
        rc0, out0 = _run(t)
        if rc0 == 0 and "RESULT=PASS" in out0:
            print("  PASS: 负对照(未变异样本)→ RESULT=PASS(装置本身非恒 FAIL)")
        else:
            ok = False
            print(f"  FAIL: 负对照(未变异)竟 rc={rc0}, tail={out0.strip().splitlines()[-3:]}")

        # ② 变异:把已迁移文件的 env 默认值改回写死 mac 路径 → 必须 FAIL
        #    注意:锚点必须落在**代码行**(`export REPO GIT_REPO` 在文件头注释里也出现过一次,
        #    若用裸 str.replace(...,1) 会命中注释 → 变异落在注释上被 _code_lines 跳过 → 假 PASS,
        #    正是 §18 L49「假样本养绿」的变体)。故按**整行精确匹配**定位代码行。
        target = t / "scripts/check_r2_consistency.sh"
        lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
        hit_i = None
        for i, ln in enumerate(lines):
            if ln.strip() == "export REPO GIT_REPO":
                hit_i = i
                break
        if hit_i is None:
            ok = False
            print("  FAIL: 变异注入失败(样本里找不到代码行 'export REPO GIT_REPO')")
        else:
            lines[hit_i] = 'export REPO="${REPO:-/Users/linhuichen/code/trade-data}" GIT_REPO\n'
            target.write_text("".join(lines), encoding="utf-8")
            rc1, out1 = _run(t)
            if rc1 != 0 and "R3" in out1 and "RESULT=FAIL" in out1:
                hit = [ln for ln in out1.splitlines() if "R3 " in ln and "残留" in ln]
                print(f"  PASS: 变异样本(第 {hit_i + 1} 行代码)→ RESULT=FAIL(闸门真响);"
                      f"{hit[0].strip() if hit else ''}")
            else:
                ok = False
                print(f"  FAIL: 变异样本竟 rc={rc1}(应 FAIL)⇒ R3 空转复现, tail={out1.strip().splitlines()[-4:]}")

        # ③ 变异(#205 增):把 check_r2_consistency.sh 还原,改注入「假兜底」行 → 必须 R4 FAIL
        #    (R4 = resolve_repo 之后又写 REPO="${REPO:-...}";此处不带 mac 路径 ⇒ 只有 R4 能命中,
        #     正好证明 R4 独立于 R3 真能响。)
        shutil.copy2(Path(__file__).absolute().parent.parent / target.relative_to(t), target)
        fake_target = t / "scripts/restore-r2-backup.sh"
        with fake_target.open("a", encoding="utf-8") as fh:
            fh.write('\nREPO="${REPO:-$(pwd)}"\n')
        rc2, out2 = _run(t)
        if rc2 != 0 and "R4" in out2 and "RESULT=FAIL" in out2:
            hit2 = [ln for ln in out2.splitlines() if "R4 " in ln and "假兜底" in ln]
            print(f"  PASS: 假兜底变异样本 → RESULT=FAIL(R4 闸门真响);{hit2[0].strip() if hit2 else ''}")
        else:
            ok = False
            print(f"  FAIL: 假兜底变异样本竟 rc={rc2}(应 FAIL)⇒ R4 空转, tail={out2.strip().splitlines()[-4:]}")

        # ④ 变异(2026-11-30 组5,R5):临时树里新增 .py 写死 mac 路径 → 必须 R5 FAIL
        #    样本路径用 PY_NEEDLE 拼接,避免本脚本自己多一条命中行(基线才稳)。
        (t / "scripts" / "new_script.py").write_text(
            "P = " + repr(PY_NEEDLE + "/code/trade") + "\n", encoding="utf-8")
        rc3, out3 = _run(t)
        if rc3 != 0 and "R5 回潮" in out3 and "RESULT=FAIL" in out3:
            hit3 = [ln for ln in out3.splitlines() if "R5 回潮" in ln]
            print(f"  PASS: .py 回潮变异样本 → RESULT=FAIL(R5 闸门真响);{hit3[0].strip() if hit3 else ''}")
        else:
            ok = False
            print(f"  FAIL: .py 回潮变异样本竟 rc={rc3}(应 FAIL)⇒ R5 空转, tail={out3.strip().splitlines()[-4:]}")
        (t / "scripts" / "new_script.py").unlink()

        # ⑤ 变异(2026-11-30 独立审 P1 回归):「代码 + 行尾注释」混合行 → 必须 R5 FAIL
        #    (旧版按整行豁免会漏报;本用例钉死「豁免只按 needle 位置,不按行有没有注释」)
        (t / "scripts" / "new_script_mixed.py").write_text(
            "P = " + repr(PY_NEEDLE + "/x") + "  # local default\n", encoding="utf-8")
        rc4, out4 = _run(t)
        if rc4 != 0 and "R5 回潮" in out4 and "new_script_mixed.py" in out4 and "RESULT=FAIL" in out4:
            print("  PASS: 代码+行尾注释混合样本 → RESULT=FAIL(R5 不吞真代码行)")
        else:
            ok = False
            print(f"  FAIL: 混合行样本竟 rc={rc4}(应 FAIL)⇒ R5 吞真代码行, tail={out4.strip().splitlines()[-4:]}")
        (t / "scripts" / "new_script_mixed.py").unlink()

    print(f"[ratchet-selftest] {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv[1:]:
        sys.exit(selftest())
    if "--dump-py" in sys.argv[1:]:
        # 维护用:打印 .py 代码行实测计数,便于迁移后下调 PY_PENDING_BASELINE(不判 PASS/FAIL)。
        for rel, p in _iter_py():
            hits = _py_code_hit_lines(p.read_text(encoding="utf-8", errors="replace")) or []
            if hits:
                print(f"{rel}\t{len(hits)}\t(hits={hits})")
        sys.exit(0)
    sys.exit(main())
