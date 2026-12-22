#!/usr/bin/env python3
"""check_fade_keys_alignment.py - AI降亏默认档键集跨端一致性机检(§22 代码内常量登记点)

规范: CLAUDE.md §22(2026-08-24 教训补: 代码内常量登记点也是一致性对象) + §5.4⑥(发版联动清单
须含「全部键集登记点+机检 PASS」) + 审计报告 docs/kelly/analysis/v115-new14-baseline-alignment-audit.md
§五机检建议(v1.1.5 切 NEW14 漏 check_signals.py 邮件白名单 R1/R2 即本脚本拦的病灶)。

【目的】AI降亏过滤的「当前默认档键集」在多端各有一份常量副本(前端 common.js 预设表 / 后端邮件链路
check_signals.py 白名单+中文名两张表 / 后端 overfit_monitor 打标集合 / app.js 兜底键集), 切基座时
任何一份漏同步都会造成跨端不一致(邮件不标「AI降亏·建议回避」而首页灰显删除线)。本脚本把七项比对
固化成一条命令, 任一 FAIL 阻断上线。

七项断言(审计报告 §五 + 2026-08-26 补方向断言):
  ① 权威比对: mine24_compare.json new_keys × loss_rules.MINING_TO_PROD_KEY 映射 == common.js
     _KELLY_FADE_MODE_PRESETS 中 id==_KELLY_FADE_DEFAULT_MODE 所指预设的 keys, 逐位相等(含顺序)。
  ② 邮件链 S06 基座契约(#414, 2026-12-22 改造): check_signals.py 读同源快照 kelly_mode_s06_state.json
     + mode_votes 表决判定 + _S06_BASE_PRESET_KEYS["a9"]==common.js a9 preset 逐位 + ["new14"]引用
     AI_MACRO_KEYS 且 == common.js new14 preset(== 权威 new14 生产键集)。任一破坏 → FAIL
     (人为回退邮件链到静态 NEW14 白名单判定时本断言必红=判别力)。
  ③ 徽标中文名覆盖(#414 扩): AI_MACRO_KEY_CN ∪ AI_MACRO_BACKUP_KEY_CN ⊇ a9∪new14 并集
     (S06 双基座都会出现在邮件链徽标), 缺失即邮件/飞书徽标英文裸键名直出 → FAIL。
  ④ 默认档单源: common.js _KELLY_FADE_DEFAULT_MODE 声明唯一且值非空; app/lab 无「兜底/默认值位置」
     的 "p8" 字面量(?? "p8" / || 'p8' / = "p8" / return "p8" 形态; preset 定义块与 === 比较为合法语境,
     已剔除后再扫)。
  ⑤ 打标集合: overfit_monitor.py RECENT_KEYS ⊇ 默认档键集(新模式组集缺键=组集恒 false 人口偏松)。
  ⑥ app.js 兜底键集: _AI_MACRO_FALLBACK_KEYS == 默认档生产键集(逐位; 兜底语义=按当前默认基座判定)。
  ⑦ 全部预设键 ⊆ 后端可判键集(2026-08-26 补; v1.1.5 两键缺口 r10May6NonMay/k3ConceptBuy 病灶方向——
     ①-⑥全查「键名登记点」一致性, 没人查「后端谓词是否真的实现」): 静态预设(p8/p9/a9/b9/c9/new14/new15;
     s06 动态基座=a9/new15 已含于并集)keys 并集每个键必须被 overview ai_macro.filters 注入链覆盖
     (queries._ai_macro_hit_filters 内联分支字面量 ∪ loss_rules.NEW_KEYS_PROD), 否则该键在首页删除线/
     邮件/AI认可度全链恒不生效(偏松静默)。豁免=BACKEND_EXEMPT_KEYS(bullAuxBackupStop 前端 tier map
     补判, 设计如此非缺口); 豁免表外出现未判键=FAIL。

【输入依赖】仓库内源码+产物, 不读 DB/网络:
  docs/kelly/analysis/scripts/sim_window_loss_mining_20260822/data/mine24_compare.json (权威键集)
  scripts/loss_rules.py (MINING_TO_PROD_KEY 映射单源, importlib 按路径加载不执行 main)
  static-site/common.js (_KELLY_FADE_MODE_PRESETS + _KELLY_FADE_DEFAULT_MODE)
  scripts/check_signals.py (AI_MACRO_KEYS / AI_MACRO_KEY_CN / AI_MACRO_BACKUP_KEY_CN)
  scripts/overfit_monitor.py (RECENT_KEYS)
  static-site/app.js, static-site/lab.js (兜底键集 + "p8" 字面量扫描)

【输出】stdout 各断言 PASS/FAIL 明细。退出码: 全 PASS=0, 任一 FAIL=1(deploy-mode 同)。

【关键口径一句话】默认档键集以 mine24 权威 new_keys 经 MINING_TO_PROD_KEY 映射为准, 与前端
new14 preset 逐位全等后作为基准, 再验其余四处登记点不落后于该基准。

【复现命令】python3 scripts/check_fade_keys_alignment.py            # 独立跑
           python3 scripts/check_fade_keys_alignment.py --repo /path/to/trade --deploy-mode

deploy.sh 接入(step 1.2 check_universe_alignment 之后同链, FAIL 阻断上线):
  "$PY" "$REPO/scripts/check_fade_keys_alignment.py" --repo "$REPO" --deploy-mode
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import re
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent          # .../scripts
DEFAULT_REPO = SCRIPT_DIR.parent                       # .../trade
MINE24_REL = "docs/kelly/analysis/scripts/sim_window_loss_mining_20260822/data/mine24_compare.json"

RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str) -> None:
    RESULTS.append((name, ok, detail))


def rd(repo: Path, rel: str) -> str:
    return (repo / rel).read_text(encoding="utf-8")


def load_mining_to_prod(repo: Path) -> dict[str, str]:
    """importlib 按路径加载 loss_rules.py 取 MINING_TO_PROD_KEY(映射单源, 不手抄)。"""
    path = repo / "scripts" / "loss_rules.py"
    spec = importlib.util.spec_from_file_location("loss_rules_check", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return dict(mod.MINING_TO_PROD_KEY)


def default_mode_prod_keys(repo: Path) -> tuple[list[str], str]:
    """断言①权威侧: mine24 new_keys × 映射 → 生产键序(挖掘代号经映射, 其余直为生产键)。"""
    mapping = load_mining_to_prod(repo)
    new_keys = json.loads((repo / MINE24_REL).read_text(encoding="utf-8"))["new_keys"]
    prod = [mapping.get(k, k) for k in new_keys]
    unknown = [k for k in new_keys if k not in mapping and not re.fullmatch(r"[a-z][A-Za-z0-9]*", k)]
    return prod, ",".join(unknown)


def extract_new_preset_keys(common_txt: str) -> tuple[list[str], int]:
    """common.js 预设表中 id=="new14" 条目的 keys(正则抽块)。返回 (keys, 匹配到的预设数)。"""
    presets = re.findall(r"\{ id:\s*\"([A-Za-z0-9]+)\".*?keys:\s*\[(.*?)\]\s*\}", common_txt, re.S)
    for pid, body in presets:
        if pid == "new14":
            return re.findall(r"\"([A-Za-z0-9]+)\"", body), len(presets)
    return [], len(presets)


def extract_preset_keys_by_id(common_txt: str, pid: str) -> list[str] | None:
    """common.js 预设表中指定 id 条目的 keys(正则抽块)。未找到返回 None。A2 用(a9 对账)。"""
    presets = re.findall(r"\{ id:\s*\"([A-Za-z0-9]+)\".*?keys:\s*\[(.*?)\]\s*\}", common_txt, re.S)
    for p, body in presets:
        if p == pid:
            return re.findall(r"\"([A-Za-z0-9]+)\"", body)
    return None


def strip_preset_block(txt: str) -> str:
    """剔除 common.js _KELLY_FADE_MODE_PRESETS 定义块(preset 内 id:"p8" 为合法对照档定义, 不算兜底)。"""
    return re.sub(r"_KELLY_FADE_MODE_PRESETS\s*=\s*\[.*?\n\];", "", txt, flags=re.S)


# 兜底/默认值位置 "p8" 字面量形态。⚠赋值形态用负向后顾排除比较运算符:
#   `x !== "p8"` / `!= "p8"` / `== "p8"` / `>= "p8"` 等比较为合法对照档业务特判(p8 走 bank 不走组集),
#   不算兜底回退; 仅裸赋值 `x = "p8"` 视为硬编码默认档(审计 §五④ 口径)。
P8_FALLBACK_PATTERNS = [
    (r"\?\?\s*[\"']p8[\"']", "nullish 回退 ?? \"p8\""),
    (r"\|\|\s*[\"']p8[\"']", "falsy 回退 || \"p8\""),
    (r"(?<![=!<>+\-*/%&|^])=(?!=)\s*[\"']p8[\"']", "赋默认值 = \"p8\""),
    (r"return\s+[\"']p8[\"']", "return \"p8\""),
]


def scan_p8_fallback(repo: Path, rel: str, txt: str | None = None) -> list[str]:
    hits = []
    if txt is None:
        txt = rd(repo, rel)
    for pat, label in P8_FALLBACK_PATTERNS:
        for m in re.finditer(pat, txt):
            line_no = txt.count("\n", 0, m.start()) + 1
            hits.append(f"{rel}:{line_no} {label}")
    return hits


def assertion1(prod_keys: list[str], preset_keys: list[str]) -> None:
    ok = bool(prod_keys) and prod_keys == preset_keys
    if ok:
        detail = f"NEW14 权威推导 {len(prod_keys)} 键 == common.js new14 preset keys, 逐位相等"
    elif not preset_keys:
        detail = "common.js 预设表中未找到 id=\"new14\" 条目(preset 单源被破坏)"
    else:
        detail = (f"逐位不一致: 权威={prod_keys}; preset={preset_keys}; "
                  f"差集 权威有preset无={sorted(set(prod_keys)-set(preset_keys))} "
                  f"preset有权威无={sorted(set(preset_keys)-set(prod_keys))}")
    record("A1 权威键集↔common.js new14 preset", ok, detail)


def _extract_cs_s06_tables() -> tuple[set[str] | None, dict | None]:
    """ast 抽 check_signals.py: AI_MACRO_KEYS(set 字面量) + _S06_BASE_PRESET_KEYS
    (a9 键集 + new14 引用式条目)。new14: AI_MACRO_KEYS 引用式成员以 ("REF", 名字) 占位。"""
    cs = SCRIPT_DIR / "check_signals.py"
    tree = ast.parse(cs.read_text(encoding="utf-8"))
    macro_keys: set[str] | None = None
    preset: dict | None = None
    # 带类型注解赋值(_S06_BASE_PRESET_KEYS: dict[str, set] = {...})是 AnnAssign 不是 Assign
    assigns: list[tuple[set[str], ast.expr]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            assigns.append(({t.id for t in node.targets if isinstance(t, ast.Name)}, node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            assigns.append(({node.target.id}, node.value))
    for names, value in assigns:
        if names & {"AI_MACRO_KEYS"} and isinstance(value, (ast.Set, ast.List)):
            macro_keys = {ast.literal_eval(e) for e in value.elts}
        if names & {"_S06_BASE_PRESET_KEYS"} and isinstance(value, ast.Dict):
            preset = {}
            for k, v in zip(value.keys, value.values):
                kk = ast.literal_eval(k)
                if isinstance(v, (ast.Set, ast.List, ast.Tuple)):
                    preset[kk] = frozenset(ast.literal_eval(e) for e in v.elts)
                elif isinstance(v, ast.Name):
                    preset[kk] = ("REF", v.id)
    return macro_keys, preset


def assertion2(default_set: set[str], common_txt: str) -> None:
    """A2(#414, 2026-12-22 改造): 邮件链基座选择与 s06 消费契约同构。四项子断言:
      ① 读同源快照: check_signals.py S06_STATE_PATH 指向 static-site/data/kelly_mode_s06_state.json
        (前端 common.js 同一文件, 换源/改名即 FAIL);
      ② 消费注入层: mode_votes 表决判定(`_votes.get(base) is False` 形态, 零键表复刻被破坏=FAIL);
      ③ a9 基座键集: _S06_BASE_PRESET_KEYS["a9"] == common.js a9 preset keys 逐位(集合相等);
      ④ new14 基座=off_base: _S06_BASE_PRESET_KEYS["new14"] 引用 AI_MACRO_KEYS, 且
        AI_MACRO_KEYS == common.js new14 preset keys(== 权威 new14 生产键集, 由 A1/断言输入保证)。"""
    cs_txt = (SCRIPT_DIR / "check_signals.py").read_text(encoding="utf-8")
    macro_keys, preset = _extract_cs_s06_tables()
    problems: list[str] = []
    # ① 同源快照(锚定 S06_STATE_PATH 赋值行本体, 防注释提文件名即静默通过)
    if not re.search(r'S06_STATE_PATH\s*=[^\n]*kelly_mode_s06_state\.json', cs_txt):
        problems.append("邮件链未读 S06 同源快照(S06_STATE_PATH 未指向 kelly_mode_s06_state.json, 基座判定契约被破坏)")
    # ② mode_votes 消费
    if "mode_votes" not in cs_txt or "_votes.get(base) is False" not in cs_txt:
        problems.append("邮件链未按注入层 mode_votes 表决判定(零键表复刻契约被破坏)")
    # ③④ 基座键集对账
    if macro_keys is None:
        problems.append("check_signals.py 未找到 AI_MACRO_KEYS set 字面量")
    if not preset:
        problems.append("check_signals.py 未找到 _S06_BASE_PRESET_KEYS dict 字面量(#414 判定被回退)")
    else:
        a9_cs = preset.get("a9")
        a9_js = extract_preset_keys_by_id(common_txt, "a9")
        if not isinstance(a9_cs, frozenset):
            problems.append(f'_S06_BASE_PRESET_KEYS["a9"] 非键集字面量: {a9_cs!r}')
        elif a9_js is None:
            problems.append('common.js 预设表未找到 id="a9" 条目(前端 preset 单源被破坏)')
        elif a9_cs != frozenset(a9_js):
            problems.append(f'a9 基座键集不一致: 邮件链={sorted(a9_cs)}; common.js={sorted(set(a9_js))}; '
                            f'差集={sorted(a9_cs ^ frozenset(a9_js))}')
        n14 = preset.get("new14")
        if not (isinstance(n14, tuple) and n14 == ("REF", "AI_MACRO_KEYS")):
            problems.append(f'_S06_BASE_PRESET_KEYS["new14"] 须引用 AI_MACRO_KEYS(off_base 单源): {n14!r}')
        elif macro_keys != set(default_set):
            problems.append(f'AI_MACRO_KEYS(new14 基座) != 权威 new14 生产键集: '
                            f'差集={sorted((macro_keys or set()) ^ set(default_set))}')
    if problems:
        detail = "; ".join(problems)
        ok = False
    else:
        a9_cs = preset["a9"]
        detail = (f"邮件链读同源快照+mode_votes 表决; a9 基座 {len(a9_cs)} 键与 common.js a9 preset 全等; "
                  f"new14 基座=AI_MACRO_KEYS(off_base)==common.js new14 preset {len(macro_keys)} 键全等")
        ok = True
    record("A2 邮件链 S06 基座契约(快照/mode_votes/a9/new14)", ok, detail)


def assertion3(coverage_set: set[str]) -> None:
    """#414(2026-12-22): 覆盖集扩为 a9 ∪ new14 并集——S06 按日基座下邮件链徽标两个基座都会出现,
    任一基座缺中文名都裸英文键名直出 → FAIL。"""
    tree = ast.parse((SCRIPT_DIR / "check_signals.py").read_text(encoding="utf-8"))
    cn_union: set[str] = set()
    found = {"AI_MACRO_KEY_CN": False, "AI_MACRO_BACKUP_KEY_CN": False}
    for node in tree.body:
        for target in ("AI_MACRO_KEY_CN", "AI_MACRO_BACKUP_KEY_CN"):
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == target for t in node.targets):
                found[target] = True
                cn_union |= {k.value for k in node.value.keys}
    if not all(found.values()):
        record("A3 徽标中文名覆盖(a9∪new14)", False, f"缺少登记表: {[k for k, v in found.items() if not v]}")
        return
    missing = sorted(coverage_set - cn_union)
    detail = (f"徽标英文裸键名风险: a9∪new14 缺中文名 {missing}"
              if missing else f"KEY_CN ∪ BACKUP_CN 覆盖 a9∪new14 全部 {len(coverage_set)} 键(R2+#414 修复到位)")
    record("A3 徽标中文名覆盖(a9∪new14)", not missing, detail)


def assertion4(app_txt: str, lab_txt: str, common_txt: str) -> None:
    decls = re.findall(r"_KELLY_FADE_DEFAULT_MODE\s*=\s*\"([A-Za-z0-9]*)\"", common_txt)
    problems: list[str] = []
    if len(decls) != 1 or not decls[0]:
        problems.append(f"_KELLY_FADE_DEFAULT_MODE 声明数={len(decls)} 值={decls}(要求恰好 1 个且非空)")
    else:
        stripped = strip_preset_block(common_txt)
        problems.extend(scan_p8_fallback(Path("."), "static-site/common.js", stripped))
        problems.extend(scan_p8_fallback(Path("."), "static-site/app.js", app_txt))
        problems.extend(scan_p8_fallback(Path("."), "static-site/lab.js", lab_txt))
    ok = not problems
    if ok:
        detail = (f"默认档单源唯一且={decls[0]}(当前); app/lab/common 无兜底位 \"p8\" 字面量"
                  "(preset 定义块与 === 比较为合法对照档语境, 已区分)")
    else:
        detail = "; ".join(problems[:10])
    record("A4 默认档单源+无 p8 兜底字面量", ok, detail)


def assertion5(default_list: list[str]) -> None:
    txt = rd(SCRIPT_DIR.parent, "scripts/overfit_monitor.py")
    m = re.search(r"RECENT_KEYS\s*=\s*\[(.*?)\n\]", txt, re.S)
    if not m:
        record("A5 overfit RECENT_KEYS", False, "overfit_monitor.py 未找到 RECENT_KEYS 数组")
        return
    recent = set(re.findall(r"\"([A-Za-z0-9]+)\"", m.group(1)))
    missing = sorted(set(default_list) - recent)
    detail = (f"recent 打标集合缺默认档键 {missing}(新模式组集该键恒 false=人口偏松)"
              if missing else f"RECENT_KEYS({len(recent)}) ⊇ 默认档 {len(default_list)} 键")
    record("A5 overfit RECENT_KEYS", not missing, detail)


def assertion6(app_txt: str, default_list: list[str]) -> None:
    m = re.search(r"_AI_MACRO_FALLBACK_KEYS\s*=\s*\[(.*?)\]", app_txt, re.S)
    if not m:
        record("A6 app.js 兜底键集", False,
               "app.js 未找到 _AI_MACRO_FALLBACK_KEYS(兜底路径回退旧八键口径=R5b 病灶)")
        return
    fallback = re.findall(r"\"([A-Za-z0-9]+)\"", m.group(1))
    ok = fallback == default_list
    # #414: S06 动态基座下 app.js 兜底键集语义 = 快照缺行/异常时的 off_base 基座键集,
    #   而 off_base == new14(A1 保证 new14==权威生产键集), 故断言值不变, 锚定来源改写。
    detail = (f"兜底键集与 off_base(=new14) 基座键集逐位相等({len(fallback)} 键, "
              "#414 起锚定=快照 off_base 而非静态默认档)" if ok else
              f"不一致: 兜底={fallback}; off_base(=new14)={default_list}")
    record("A6 app.js 兜底键集", ok, detail)


# 断言⑦豁免表: 设计上前端补判、overview ai_macro.filters 注入链永不出现的键。
#   bullAuxBackupStop(候选1=牛市·主升×辅备买全停): 后端不判(grep queries.py 零命中), 前端
#   app.js _isBullStopHit 按 market_tier_history.json join 补判(2026-08-22 用户拍板设计如此);
#   新增豁免必须附设计依据注释, 擅自扩表=绕过本断言。
BACKEND_EXEMPT_KEYS = {"bullAuxBackupStop"}


def extract_preset_key_union(common_txt: str) -> tuple[set[str], int]:
    """静态预设 keys 并集(p8/p9/a9/b9/c9/new14/new15); s06(dynamic:true 无静态 keys)自然不入并集。"""
    presets = re.findall(r"\{ id:\s*\"([A-Za-z0-9]+)\".*?keys:\s*\[(.*?)\]\s*\}", common_txt, re.S)
    union: set[str] = set()
    n_with_keys = 0
    for _pid, body in presets:
        keys = re.findall(r"\"([A-Za-z0-9]+)\"", body)
        if not keys and "dynamic:" in body:
            continue
        n_with_keys += 1
        union |= set(keys)
    return union, n_with_keys


def backend_judgeable_keys(repo: Path) -> tuple[set[str], list[str]]:
    """overview 注入链可判键集 = queries._ai_macro_hit_filters 函数体内 _f.append(\"...\") 字面量
    ∪ loss_rules.NEW_KEYS_PROD(T1 循环经 _ai_macro_hit_new_keys 判定)。"""
    queries_txt = rd(repo, "app/queries.py")
    m = re.search(r"def _ai_macro_hit_filters\(.*?(?=\ndef |\Z)", queries_txt, re.S)
    inline = sorted(set(re.findall(r"_f\.append\(\"([A-Za-z0-9]+)\"\)", m.group(0)))) if m else []
    spec = importlib.util.spec_from_file_location(
        "loss_rules_check_a7", repo / "scripts" / "loss_rules.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return set(inline) | set(mod.NEW_KEYS_PROD), inline


def assertion7(repo: Path, common_txt: str) -> None:
    """⑦ 全部预设键 ⊆ 后端可判键集(方向断言; 本次 r10/k3 两键缺口即因机检没查这个方向)。"""
    preset_union, n_presets = extract_preset_key_union(common_txt)
    try:
        judgeable, inline_names = backend_judgeable_keys(repo)
    except Exception as e:  # noqa: BLE001
        record("A7 全部预设键 ⊆ 后端可判键集", False, f"后端可判键集加载失败: {e}")
        return
    if not preset_union:
        record("A7 全部预设键 ⊆ 后端可判键集", False, "common.js 静态预设 keys 并集为空(preset 单源被破坏)")
        return
    missing = sorted(preset_union - judgeable - BACKEND_EXEMPT_KEYS)
    if missing:
        detail = (f"预设键未被 overview 注入链判定 {missing}(首页删除线/邮件/AI认可度对该键恒不生效=偏松静默); "
                  f"queries 内联={inline_names} + NEW_KEYS_PROD={len(judgeable) - len(inline_names)} 键; "
                  f"前端补判豁免={sorted(BACKEND_EXEMPT_KEYS)}(扩表须附设计依据)")
    else:
        detail = (f"静态预设({n_presets} 个含 keys 条目)键并集 {len(preset_union)} 键全部被注入链判定"
                  f"(queries 内联 {len(inline_names)} ∪ T1 {len(judgeable) - len(inline_names)}); "
                  f"前端补判豁免={sorted(BACKEND_EXEMPT_KEYS)}")
    record("A7 全部预设键 ⊆ 后端可判键集", not missing, detail)


def main() -> int:
    ap = argparse.ArgumentParser(description="AI降亏默认档键集跨端一致性机检(§22 登记点)")
    ap.add_argument("--repo", default=str(DEFAULT_REPO), help="仓库根(相对解析所有输入)")
    ap.add_argument("--deploy-mode", action="store_true",
                    help="deploy 接入模式(任一 FAIL 以非0退出阻断上线; 本脚本 FAIL 恒非0退出, 参数保持同链签名)")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    need = [
        repo / MINE24_REL,
        repo / "scripts" / "loss_rules.py",
        repo / "scripts" / "check_signals.py",
        repo / "scripts" / "overfit_monitor.py",
        repo / "static-site" / "common.js",
        repo / "static-site" / "app.js",
        repo / "static-site" / "lab.js",
    ]
    for p in need:
        if not p.exists():
            print(f"✗ 缺少输入源 {p}", file=sys.stderr)
            return 1

    try:
        prod_keys, unknown_codes = default_mode_prod_keys(repo)
    except Exception as e:  # noqa: BLE001
        print(f"✗ 权威键集/映射加载失败: {e}", file=sys.stderr)
        return 1
    common_txt = rd(repo, "static-site/common.js")
    app_txt = rd(repo, "static-site/app.js")
    lab_txt = rd(repo, "static-site/lab.js")
    preset_keys, n_presets = extract_new_preset_keys(common_txt)

    print("=== check_fade_keys_alignment.py(AI降亏默认档键集跨端一致性机检) ===")
    print(f"  mine24 权威     : {repo / MINE24_REL}  new_keys={len(prod_keys)}")
    print(f"  common.js       : presets={n_presets} 个, new14 preset keys={len(preset_keys)}")
    print(f"  默认档生产键集   : {len(prod_keys)} 键(挖掘代号未映射残留: [{unknown_codes}] 空=全部经映射)")
    print()

    assertion1(prod_keys, preset_keys)
    assertion2(set(prod_keys), common_txt)
    # #414: 徽标中文名覆盖集 = a9 ∪ new14(S06 双基座都可能出现在邮件链徽标)
    a9_keys = extract_preset_keys_by_id(common_txt, "a9")
    assertion3(set(prod_keys) | set(a9_keys or []))
    assertion4(app_txt, lab_txt, common_txt)
    assertion5(prod_keys)
    assertion6(app_txt, prod_keys)
    assertion7(repo, common_txt)

    ok_all = True
    for name, ok, detail in RESULTS:
        ok_all = ok_all and ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name}\n    {detail}")
        print()

    if not ok_all:
        print("✗ 键集跨端不一致(§22 登记点机检 FAIL, 阻断上线)")
        return 1
    print("✓ AI降亏默认档键集全端对齐(§22 机检 PASS)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
