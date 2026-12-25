"""检查器「已登记 ↔ 有挂点」静态对账(P1-6, 2026-12-25 #434; inventory §4.2 P1-6)。

病灶(2026-12-24 盘点): 3 个仿真检查器(`check_sim_trade_retention` /
`check_sim_trade_append_only` / `check_sim_fill_feasibility`)已实现, 但没有生产挂点 ——
「实现了没接线」只能靠人工发现。#433 已把三者分别接到 schedule_monitor / CI / export 发布脚本,
本测试把这条经验固化成闸门: **alert-checker-registry 里登记的每个 check_*.py 必须至少被一个
挂载源引用**(schedule_monitor / ci.yml / scripts 执行脚本 / systemd unit 生成文档)。

边界(诚实标注):
  · 只判「名字有没有被挂载源引用」, 不判挂载后的时点/参数/退出码语义对不对(那是 reviewer 的事)。
  · 不覆盖「实现了但没登记进 registry」—— 那条由 check_gate_registry.py ④ 对
    machine-check-registry 兜底; 本测试只守「登记了必须接线」。
  · 引用源若退化成注释也判 PASS(静态文本); 防注释假绿靠 reviewer 抽样 + 运行时看门狗。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REGISTRY_REL = "docs/ops/alert-checker-registry-20261015.md"

# 挂载源(名字出现即算有挂点): 生产调度器 / CI / 所有执行脚本 / unit 生成文档。
MOUNT_GLOBS = (
    "scripts/schedule_monitor.sh",
    ".github/workflows/ci.yml",
    "scripts/*.sh",
    "scripts/*.py",
    "docs/deploy/systemd-units-*.md",
)

_RE_CHECK = re.compile(r"\bcheck_[a-z0-9_]+\.py\b")


def registered_checkers(registry_text: str) -> set[str]:
    """从四元组登记表的**表格行**提取 check_*.py 名字(不扫正文/脚注)。

    认两类行: ①`|` 开头的表格行(§2.1/2.5-2.9 四元组矩阵); ②`- `/`**` 开头的
    增补条目行(§2.4 等 bullet 式登记, 如 fe_err)。**不扫引用块(>)与普通正文**: 盘点方法
    脚注里的「假阳性剔除」举例(如 `check_ds_resilience.py` 是一次性证伪自测, 不是告警
    产生点)会被误当已登记; 表格/bullet 才是四元组登记实体。
    """
    names: set[str] = set()
    for ln in registry_text.splitlines():
        s = ln.lstrip()
        if s.startswith(("|", "- ", "**")):
            names.update(_RE_CHECK.findall(ln))
    return names


def load_mount_texts(repo: Path = REPO) -> dict[str, str]:
    """读全部挂载源文本; 排除 tests/(测试引用不算生产接线)。"""
    texts: dict[str, str] = {}
    for pat in MOUNT_GLOBS:
        for p in repo.glob(pat):
            if "/tests/" in p.as_posix() or p.name.startswith("test_"):
                continue
            try:
                texts[p.relative_to(repo).as_posix()] = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
    return texts


def find_unmounted(names: set[str], mount_texts: dict[str, str]) -> list[str]:
    """返回「无任何挂载源引用」的 checker 名(排除同名脚本自引用)。"""
    missing = []
    for name in sorted(names):
        if not any(name in text and Path(rel).name != name for rel, text in mount_texts.items()):
            missing.append(name)
    return missing


def test_registry_checkers_all_mounted():
    registry = (REPO / REGISTRY_REL).read_text(encoding="utf-8")
    names = registered_checkers(registry)
    # 防空转: 登记表必须真解析出检查器(2026-12-25 表格+bullet 实解析 15 个); 过少 = 格式变更/空转。
    assert len(names) >= 12, f"registry 解析出的 checker 只有 {len(names)} 个(疑似格式变更/空转)"
    for name in names:
        assert (REPO / "scripts" / name).is_file(), f"registry 登记了不存在的检查器: {name}"
    texts = load_mount_texts()
    assert len(texts) >= 10, f"挂载源只读到 {len(texts)} 个文件(扫描空转)"
    missing = find_unmounted(names, texts)
    assert not missing, f"已登记但无生产挂点的检查器(实现了没接线): {missing}"


def test_unmounted_detection_has_discrimination():
    """判别力: 加一个没挂载的假 checker 必须被抓; 删掉真挂点也必须被抓。"""
    names = {"check_real_mounted.py", "check_fake_unmounted.py"}
    texts = {"scripts/schedule_monitor.sh": "python3 scripts/check_real_mounted.py"}
    assert find_unmounted(names, texts) == ["check_fake_unmounted.py"]

    real_registry = (REPO / REGISTRY_REL).read_text(encoding="utf-8")
    real_names = registered_checkers(real_registry)
    real_texts = load_mount_texts()
    victim = "check_sim_trade_retention.py"
    assert victim in real_names, "判别力用例依赖的 retention 未登记, 请更新用例"
    mutated = {k: v.replace(victim, "") for k, v in real_texts.items()}
    missing = find_unmounted(real_names, mutated)
    assert victim in missing, f"删掉 {victim} 的全部挂载引用后应被抓, 实得 {missing}"
