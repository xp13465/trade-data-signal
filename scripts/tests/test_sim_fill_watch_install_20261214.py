# -*- coding: utf-8 -*-
"""仿真交易成交看门狗安装包入库测试(2026-12-14 批, #391, feat/sim-fill-watchdog-20261214)。

钉五件事(仿 test_exec_timer_watch_install_20261204 同款口径):
  1. ops/sim-fill-watch/install/ 两个 unit 文件存在, 且与生成源
     docs/deploy/systemd-units-20260912.md §2.48 的 ini 块**逐字节一致**
     (gen_systemd_units.render_unit byte-parity);
  2. 关键字段一致: timer OnCalendar=*-*-* *:00/15:00 Asia/Shanghai(对齐原主会话
     15 分钟巡检拍频)/AccuracySec=1s/Persistent=false; service TimeoutStartSec=1200
     (L55 内外层梯度: 内层最坏 930s)/ExecStart 用云上 .venv/bin/python/
     **无 SuccessExitStatus**(rc 2/3/4 fail-visible 进 08:27 巡检);
  3. gen_schedule_stats.CLOUD_MANAGED_UNITS 含这一对 service+timer(登记 19→21);
  4. 新 unit 与 UNIT_REGISTRY 无重叠(ops_schedule_contract S3 同款口径);
  5. doc 生成源计数 113 unit = 53 service + 60 timer(2026-12-25 #437b 退役后, 独立复核
     test_exec_timer_watch_install 的同款断言, 防只改安装包/只改登记表的单边漂移)。

云上快照 parity(systemd-units-cloud-snapshot.txt)2026-12-14 轮3 已钉: 照 exec-timer-watch
先例(commit 5d4284164「快照先行入库, 尚未装云上」)同款——云上未装时快照先追加
@@@FILE 块过 main-merge 7.8 doc==快照对账面, 装机后云上 patrol --check-snapshot
对账真值(L55 四副本纪律; 快照块==安装包字节由本测试钉死)。

static-only: 只读文件与常量, 不跑 systemctl / 不 import 业务模块。
"""
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import gen_schedule_stats as gss  # noqa: E402
import gen_systemd_units as gsu  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent.parent
DOC = ROOT / "docs/deploy/systemd-units-20260912.md"
SNAP = ROOT / "docs/deploy/systemd-units-cloud-snapshot.txt"
INSTALL_DIR = ROOT / "ops/sim-fill-watch/install"

WATCH_SERVICE = "trade-sim-fill-watch.service"
WATCH_TIMER = "trade-sim-fill-watch.timer"


def _doc_unit(name):
    order, units = gsu.parse_units(str(DOC))
    assert name in units, f"{name} 不在生成源"
    return units[name], order


def test_install_files_byte_parity_with_doc_source():
    """安装包 == 生成源 §2.48 render(逐字节)。"""
    for name in (WATCH_SERVICE, WATCH_TIMER):
        path = INSTALL_DIR / name
        assert path.is_file(), f"安装包缺文件: {path}"
        units, _ = _doc_unit(name)
        expected = gsu.render_unit(units).encode()
        assert path.read_bytes() == expected, (
            f"{name} 与生成源不一致(改字段请改 doc §2.48 再重渲染, 不直接改安装包)")
        # 云上快照(main-merge 7.8 doc==快照对账面)含同款段(快照先行入库, exec-timer-watch 先例)
        snap_seg = f"@@@FILE:{name}\n".encode() + expected
        assert snap_seg in SNAP.read_bytes(), f"云上快照缺 {name} 段(7.8 doc==快照会 FAIL)"


def test_timer_key_fields():
    """timer 关键值: 每 15 分钟 + Asia/Shanghai + Unit 映射。"""
    lines, _ = _doc_unit(WATCH_TIMER)
    text = "\n".join(lines)
    assert "Unit=trade-sim-fill-watch.service" in text
    assert "OnCalendar=*-*-* *:00/15:00 Asia/Shanghai" in text
    assert "AccuracySec=1s" in text
    assert "Persistent=false" in text
    assert "WantedBy=timers.target" in text


def test_service_key_fields():
    """service 关键值: 外层 1200 留梯度 / 云上 venv / 无 SuccessExitStatus(fail-visible)。"""
    lines, _ = _doc_unit(WATCH_SERVICE)
    text = "\n".join(lines)
    assert "TimeoutStartSec=1200" in text, "L55: 外层 1200 > 内层最坏 930s 留梯度"
    assert ("ExecStart=/home/ubuntu/code/trade-data/.venv/bin/python "
            "/home/ubuntu/code/trade-data/scripts/check_sim_trade_fills.py") in text
    assert "Type=oneshot" in text
    assert "SuccessExitStatus" not in text, (
        "rc2(库无法判定)/rc3(格式告警未发出)/rc4(通知未发出)必须 fail-visible 进巡检")


def test_cloud_managed_units_registry_contains_pair():
    # 2026-12-14: +仿真交易成交看门狗 service+timer(19→21)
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
