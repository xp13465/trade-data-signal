"""monitor:unit-registration 并入 CLOUD_MANAGED_UNITS(2026-12-03 告警降噪批 A)。

背景: 云上专属 sim-trade unit 族(模板 service + 4 个实例 timer)由
gen_schedule_stats.CLOUD_MANAGED_UNITS 单独登记、故意不入 UNIT_REGISTRY;
ops_monitor 原先只拿 UNIT_REGISTRY 比 systemctl ⇒ 永久 extra=4 warning。
本测试钉三件事:
  1. load_cloud_managed_units 只读源码(AST literal_eval)取到与登记源一致的常量;
  2. 云上专属族在 installed 集合里时不再报 extra(ok);
  3. 真正未登记的 unit 仍报 warning(extra_count=1), 云上专属族缺失也可识别。
"""
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

import gen_schedule_stats as gss

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    'ops_monitor_cloud_units_1203', ROOT / 'scripts/ops_monitor.py')
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


class FakeRunner:
    """只回答 list-unit-files; show 返回空串(本测试只关心登记检查这一条)。"""

    def __init__(self, installed):
        self.installed = sorted(installed)
        self.calls = []

    def run(self, args):
        self.calls.append(args)
        if args[1] == 'list-unit-files':
            return '\n'.join(n + ' enabled enabled' for n in self.installed)
        return ''


class CloudManagedUnitsTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix='ops-cloud-units-'))
        self.addCleanup(shutil.rmtree, self.temp, True)
        (self.temp / 'scripts').mkdir(parents=True)
        shutil.copy(ROOT / 'scripts/gen_schedule_stats.py',
                    self.temp / 'scripts/gen_schedule_stats.py')
        self.rows = m.load_registry(str(self.temp))
        self.wanted = {r['unit'] for r in self.rows}
        self.wanted |= {u.removesuffix('.service') + '.timer' for u in self.wanted}

    def _collector(self, installed):
        cfg = m.Settings(code_root=str(self.temp), data_root=str(self.temp),
                         output_dir=str(self.temp / 'out'))
        return m.Collector(cfg, runner=FakeRunner(installed))

    def _registration_check(self, installed):
        c = self._collector(installed)
        c.units(self.rows)
        return next(x for x in c.checks if x['id'] == 'monitor:unit-registration')

    def test_cloud_managed_units_read_as_pure_data(self):
        got = m.load_cloud_managed_units(str(self.temp))
        self.assertEqual(got, tuple(gss.CLOUD_MANAGED_UNITS))
        # 2026-12-05 执行器看门狗 +R2 免费额度护栏: 17→19; 2026-12-14 仿真交易成交看门狗: 19→21
        self.assertEqual(len(got), 21)
        self.assertIn('trade-sim-trade@.service', got)

    def test_cloud_managed_units_are_not_reported_as_extra(self):
        installed = self.wanted | set(gss.CLOUD_MANAGED_UNITS)
        check = self._registration_check(installed)
        self.assertEqual(check['status'], 'ok')
        self.assertEqual(check['evidence']['extra_count'], 0)
        self.assertEqual(check['evidence']['cloud_missing_count'], 0)

    def test_truly_unregistered_unit_still_warns(self):
        installed = self.wanted | set(gss.CLOUD_MANAGED_UNITS) | {'trade-stray-new.timer'}
        check = self._registration_check(installed)
        self.assertEqual(check['status'], 'warning')
        self.assertEqual(check['evidence']['extra_count'], 1)
        self.assertEqual(check['evidence']['missing_count'], 0)

    def test_missing_cloud_managed_unit_is_visible(self):
        installed = set(self.wanted)  # 云上专属族全部缺席
        check = self._registration_check(installed)
        self.assertEqual(check['status'], 'warning')
        self.assertEqual(check['evidence']['cloud_missing_count'], 21)  # 2026-12-10: 17→19; 2026-12-14: 19→21(仿真交易成交看门狗)


if __name__ == '__main__':
    unittest.main()