# -*- coding: utf-8 -*-
"""执行器 timer 看门狗安装包入库测试(2026-12-04 批, feat/exec-watchdog-install-20261204)。

钉五件事:
  1. ops/auto-trade/install/ 两个 unit 文件存在, 且与生成源
     docs/deploy/systemd-units-20260912.md §2.46 的 ini 块**逐字节一致**
     (gen_systemd_units.render_unit; 与 ops/monitoring/install 同款 byte-parity 惯例);
  2. 关键字段与 docs/auto-trade/executor-systemd-sample.md §6.2 样本口径一致:
     timer 3 个 OnCalendar 时点(09:58/15:15/23:15)/AccuracySec=1s/Persistent=false;
     service EXEC_ALERTS_ENABLED=1(D10 与 AUTO_EXEC 同批)/TimeoutStartSec=600
     (D12 内外层梯度)/ExecStart 用云上 .venv/bin/python + --notify;
  3. gen_schedule_stats.CLOUD_MANAGED_UNITS 含这一对 service+timer(登记 15→17);
  4. 新 unit 与 UNIT_REGISTRY 无重叠(ops_schedule_contract S3 同款口径);
  5. cloud_services/cloud_timers 派生自洽:
     doc 生成源 .service 集合 == UNIT_REGISTRY ∪ cloud_services(52),
     .timer 集合 == UNIT_REGISTRY 派生 timer ∪ cloud_timers(59)——
     test_ops_monitor_registry.test_canonical_all_pairs... 的同款断言在此独立复核,
     防只改安装包/只改登记表的单边漂移。

static-only: 只读文件与常量, 不跑 systemctl / 不 import 业务模块。
"""
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import gen_schedule_stats as gss
import gen_systemd_units as gsu

ROOT = Path(__file__).resolve().parent.parent.parent
DOC = ROOT / "docs/deploy/systemd-units-20260912.md"
SNAP = ROOT / "docs/deploy/systemd-units-cloud-snapshot.txt"
INSTALL_DIR = ROOT / "ops/auto-trade/install"

WATCH_SERVICE = "trade-exec-timer-watch.service"
WATCH_TIMER = "trade-exec-timer-watch.timer"


def _doc_unit(name):
    order, units = gsu.parse_units(str(DOC))
    assert name in units, f"{name} 不在生成源"
    return units[name], order


def test_install_files_byte_parity_with_doc_source():
    """安装包 == 生成源 §2.46 render(逐字节);快照含同款段。"""
    for name in (WATCH_SERVICE, WATCH_TIMER):
        path = INSTALL_DIR / name
        assert path.is_file(), f"安装包缺文件: {path}"
        units, _ = _doc_unit(name)
        expected = gsu.render_unit(units).encode()
        assert path.read_bytes() == expected, (
            f"{name} 与生成源不一致(改字段请改 doc §2.46 再重渲染, 不直接改安装包)")
        # 云上快照(main-merge 7.8 对账面)含同款段
        snap_seg = f"@@@FILE:{name}\n".encode() + expected
        assert snap_seg in SNAP.read_bytes(), f"云上快照缺 {name} 段(7.8 doc==快照会 FAIL)"


def test_timer_key_fields_match_sample():
    """timer 关键值与 §6.2 样本逐字一致: 3 时点/AccuracySec/Persistent/Unit 映射。"""
    lines, _ = _doc_unit(WATCH_TIMER)
    text = "\n".join(lines)
    assert "Unit=trade-exec-timer-watch.service" in text
    assert "OnCalendar=Mon..Fri 09:58 Asia/Shanghai" in text
    assert "OnCalendar=Mon..Fri 15:15 Asia/Shanghai" in text
    assert "OnCalendar=Mon..Fri 23:15 Asia/Shanghai" in text
    assert "AccuracySec=1s" in text
    assert "Persistent=false" in text
    assert "WantedBy=timers.target" in text


def test_service_key_fields_match_sample():
    """service 关键值与 §6.2 样本一致: EXEC_ALERTS_ENABLED=1 / 600 / 云上 venv + --notify。"""
    lines, _ = _doc_unit(WATCH_SERVICE)
    text = "\n".join(lines)
    assert "Environment=EXEC_ALERTS_ENABLED=1" in text, "D10: 必须 1(与 AUTO_EXEC 同批)"
    assert "TimeoutStartSec=600" in text, "D12: 外层 600(留梯度)"
    assert ("ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python "
            "/home/ubuntu/code/trade-data/scripts/check_exec_timers_fresh.py --notify") in text
    assert "Type=oneshot" in text


def test_cloud_managed_units_registry_contains_pair():
    # 2026-12-10: +R2 免费额度护栏 service+timer(17→19); 2026-12-14: +仿真交易成交看门狗(19→21)
    assert len(gss.CLOUD_MANAGED_UNITS) == 21
    assert WATCH_SERVICE in gss.CLOUD_MANAGED_UNITS
    assert WATCH_TIMER in gss.CLOUD_MANAGED_UNITS


def test_no_overlap_with_unit_registry():
    registry_units = {r["unit"] for r in gss.UNIT_REGISTRY}
    overlap = registry_units & set(gss.CLOUD_MANAGED_UNITS)
    assert not overlap, f"云上专属族与 UNIT_REGISTRY 重叠(S3): {sorted(overlap)}"


def test_doc_services_timers_derivation_consistent():
    """doc 生成源 .service/.timer 集与登记侧派生一致(2026-12-25 #437b 退役后 53/60)。"""
    order, _ = gsu.parse_units(str(DOC))
    services = {u for u in order if u.endswith(".service")}
    timers = {u for u in order if u.endswith(".timer")}
    cloud_services = {u for u in gss.CLOUD_MANAGED_UNITS if u.endswith(".service")}
    cloud_timers = {u for u in gss.CLOUD_MANAGED_UNITS if u.endswith(".timer")}
    reg_units = {r["unit"] for r in gss.UNIT_REGISTRY}
    assert services == reg_units | cloud_services, "doc .service 集 != UNIT_REGISTRY ∪ cloud"
    assert timers == {u.removesuffix(".service") + ".timer" for u in reg_units} | cloud_timers
    assert len(services) == 53 and len(timers) == 60
