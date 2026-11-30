# -*- coding: utf-8 -*-
"""test_pf_e3_decouple_20261130.py — 公募日更「指数失败降级、不阻断净值发布」(P2-2)。

背景(§5.9 三验齐, 2026-11-30 真实事故):
  11-30 16:20 trade-public-fund-daily.service exit=124 —— [E] 净值已入库(24475 行),
  [E3] baostock 三指数 SDK 超时(重连 3/3 失败) → 整链「跳过 export+deploy」,
  当日公募产物不发布。净值才是主数据, 指数只是反推算法基准。

被测契约(2026-11-30 起):
  · pipeline_daily: 单指数失败 → 不抛异常, stats['index_degraded']=True,
    写 e3_index_daily_status.json(failed 明细), 不写成功标记(17:00 补档照跑);
  · 净值(fetch_daily_nav)失败 → 原样抛出 → main exit 2/124, 仍阻断(不变);
  · main daily: 指数降级 → exit 3(净值成功), 供 shell 区分;
  · export: 当日降级时 public_fund_position_estimate.json 增加 meta.index_degraded +
    current.index_stale, 不改写任何指数数值(不伪造); 标注在发布口径单一入口
    (`compute_position_estimate_for_publish`)落地, deploy 链 queries 重导出同样带标记(F1);
  · shell: rc=3 → warning 告警(dedup 72000=20h, 防次日早到被浮动窗吞, F2)一次 +
    COLLECT_RC 归一 0 继续 export/deploy; rc=2/124 仍跳过 export/deploy。

隔离手法(仿 test_pf_e3_conditional_skip_20261113 / §18 L50 static-only):
  · Python 侧: 桩 base/akshare 后从源文件加载真实模块, 标记路径指向 tmp, 时间冻结(L51);
  · Shell 侧: 只提取脚本里 PF_E3_DEGRADE_BEGIN/END 之间的决策块到 tmp 沙箱执行,
    $PY 用「记录 argv 的桩」代替 —— 零真实发送(L48)、不 source/exec 生产脚本主体。

跑法:
  .venv/bin/python -m pytest -q scripts/tests/test_pf_e3_decouple_20261130.py
"""
import datetime as dt
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
# 真实导入 app.queries(必须早于下面 pf fixture 对 app.collector.base 的桩,
# 否则 queries→multisource 会 import 桩里不存在的 UA 而失败)。
from app import queries as queries_mod  # noqa: E402

DAILY = ROOT / "scripts" / "public_fund_daily.sh"

DAY = dt.datetime(2026, 11, 30)  # 冻结运行日(周一, 事故当日)
MAIN = DAY + dt.timedelta(hours=16, minutes=21)
LATE = DAY + dt.timedelta(hours=17, minutes=0, seconds=5)


@pytest.fixture
def pf(tmp_path, monkeypatch):
    """加载真实 public_fund 模块(桩 base/akshare), 状态/成功标记都指向 tmp。"""
    import app.collector as collector
    base = ModuleType('app.collector.base')
    base.safe_call = lambda fn, **kw: fn(**kw)
    base.throttle = lambda: None
    monkeypatch.setitem(sys.modules, 'app.collector.base', base)
    monkeypatch.setattr(collector, 'base', base, raising=False)
    monkeypatch.setitem(sys.modules, 'akshare', ModuleType('akshare'))
    spec = importlib.util.spec_from_file_location('app.collector._pf_e3_decouple_test',
                                                  ROOT / 'app/collector/public_fund.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    status = tmp_path / 'e3_index_daily_status.json'
    marker = tmp_path / 'e3_index_daily_success.json'
    monkeypatch.setattr(module, 'E3_STATUS_PATH', status)
    monkeypatch.setattr(module, 'E3_SKIP_MARKER_PATH', marker)
    monkeypatch.setattr(module, '_e3_now', lambda: MAIN)
    return SimpleNamespace(m=module, status=status, marker=marker)


def _run_pipeline(pf, monkeypatch, fetch, now=MAIN):
    monkeypatch.setattr(pf.m, '_e3_now', lambda: now)
    monkeypatch.setattr(pf.m, 'fetch_daily_nav', lambda: 24475)
    monkeypatch.setattr(pf.m, 'fetch_estimation', lambda: 0)
    monkeypatch.setattr(pf.m, 'fetch_index_daily', lambda **kw: fetch(kw['index_id']))
    monkeypatch.setattr(pf.m, 'get_conn', lambda **kw: SimpleNamespace(
        execute=lambda *a: SimpleNamespace(fetchall=lambda: []), close=lambda: None))
    return pf.m.pipeline_daily()


# ── pipeline_daily: 指数失败降级, 净值主链不受影响 ──────────────────────────────

def test_pipeline_index_timeout_degrades_and_records_status(pf, monkeypatch):
    def fetch(iid):
        if iid == 'hs300':
            return 6
        raise TimeoutError('baostock 指数 SDK 超时')
    stats = _run_pipeline(pf, monkeypatch, fetch)
    assert stats['fund_daily_nav'] == 24475  # 净值阶段结果保留
    assert stats['index_hs300'] == 6
    assert stats['index_csi500'] == 'failed(TimeoutError)'
    assert stats['index_gem'] == 'failed(TimeoutError)'
    assert stats['index_degraded'] is True
    assert not pf.marker.exists(), '部分失败不得写成功标记(17:00 补档必须照跑)'
    status = json.loads(pf.status.read_text(encoding='utf-8'))
    assert status['date'] == '20261130' and status['round'] == '16:20'
    assert status['success'] is False
    assert set(status['failed']) == {'csi500', 'gem'}
    assert 'TimeoutError' in status['failed']['csi500']


def test_pipeline_success_writes_success_status_and_marker(pf, monkeypatch):
    stats = _run_pipeline(pf, monkeypatch, lambda iid: 8)
    assert 'index_degraded' not in stats  # 成功路径不写降级键(保持原 stats 形状)
    status = json.loads(pf.status.read_text(encoding='utf-8'))
    assert status['success'] is True and status['failed'] == {}
    marker = json.loads(pf.marker.read_text(encoding='utf-8'))
    assert marker['success'] is True and marker['rows'] == {'hs300': 8, 'csi500': 8, 'gem': 8}


def test_pipeline_nav_failure_still_raises_before_e3(pf, monkeypatch):
    def boom():
        raise RuntimeError('净值源挂了')
    monkeypatch.setattr(pf.m, '_e3_now', lambda: MAIN)
    monkeypatch.setattr(pf.m, 'fetch_daily_nav', boom)

    def forbidden(**kw):
        pytest.fail('净值失败不得继续 E3')
    monkeypatch.setattr(pf.m, 'fetch_index_daily', forbidden)
    with pytest.raises(RuntimeError, match='净值源挂了'):
        pf.m.pipeline_daily()


# ── main: 指数降级 exit 3, 净值失败仍 2/124 ─────────────────────────────────────

def _cli(pf, monkeypatch, now=MAIN):
    monkeypatch.setattr(sys, 'argv', ['public_fund', 'daily'])
    monkeypatch.setattr(pf.m, '_acquire_lock', lambda **kw: True)
    monkeypatch.setattr(pf.m, 'init_db', lambda: None)
    monkeypatch.setattr(pf.m, '_e3_now', lambda: now)
    monkeypatch.setattr(pf.m, 'fetch_estimation', lambda: 0)
    monkeypatch.setattr(pf.m, 'get_conn', lambda **kw: SimpleNamespace(
        execute=lambda *a: SimpleNamespace(fetchall=lambda: []), close=lambda: None))


def test_cli_index_failure_exit_3(pf, monkeypatch):
    _cli(pf, monkeypatch, LATE)
    monkeypatch.setattr(pf.m, 'fetch_daily_nav', lambda: 24475)
    monkeypatch.setattr(pf.m, 'fetch_index_daily',
                        lambda **kw: (_ for _ in ()).throw(TimeoutError('指数超时')))
    with pytest.raises(SystemExit) as e:
        pf.m.main()
    assert e.value.code == 3


@pytest.mark.parametrize('exc,expected', [(RuntimeError, 2), (TimeoutError, 124)])
def test_cli_nav_failure_exit_mapping_unchanged(pf, monkeypatch, exc, expected):
    _cli(pf, monkeypatch)
    monkeypatch.setattr(pf.m, 'fetch_daily_nav', lambda: (_ for _ in ()).throw(exc('净值失败')))
    monkeypatch.setattr(pf.m, 'fetch_index_daily', lambda **kw: 8)
    with pytest.raises(SystemExit) as e:
        pf.m.main()
    assert e.value.code == expected


# ── export 标注: 降级事实明确可见, 不伪造数值 ──────────────────────────────────

def test_annotate_position_estimate_marks_degraded(pf):
    pe = {'current': {'date': '2026-11-27', 'r_hs300': 0.42, 'position_estimate': 88.1},
          'meta': {'method': 'x'}}
    out = pf.m._annotate_position_estimate_degraded(
        pe, {'date': '20261130', 'failed': {'hs300': 'TimeoutError: 超时'}})
    assert out['current']['r_hs300'] == 0.42  # 指数值原样保留(最后成功日), 不置 null/不伪造
    assert out['current']['index_stale'] is True
    assert out['meta']['index_degraded'] is True
    assert 'TimeoutError' in out['meta']['index_degraded_reason']
    assert out['meta']['index_status_date'] == '20261130'


def test_annotate_noop_without_degraded_status(pf):
    pe = {'current': {'date': '2026-11-30', 'r_hs300': 0.42}, 'meta': {}}
    assert pf.m._annotate_position_estimate_degraded(pe, None) is pe
    assert 'index_degraded' not in pe['meta']


def test_annotate_keeps_long_failure_detail(pf):
    # 极端值: 失败明细超长(如带完整 SDK 报错)也要完整入产物/状态, 不截断不炸
    long_err = 'TimeoutError: ' + ('baostock reconnect failed; ' * 200)
    pe = {'current': {'date': '2026-11-27'}, 'meta': {}}
    pf.m._annotate_position_estimate_degraded(pe, {'date': '20261130',
                                                   'failed': {'hs300': long_err}})
    assert pe['meta']['index_degraded_reason'] == f'hs300: {long_err}'
    pf.status.write_text(json.dumps({"date": "20261130", "success": False,
                                     "rows": {"hs300": 0},
                                     "failed": {"hs300": long_err}}), encoding='utf-8')
    assert pf.m._e3_degraded_for_export()['failed']['hs300'] == long_err


def test_publish_wrapper_annotates_for_both_writers(pf, monkeypatch):
    """F1 端到端口径: collector export 与 deploy 链(queries)共用同一发布入口 ⇒ 标注不被覆盖。"""
    base = {'current': {'date': '2026-11-27', 'r_hs300': 0.42}, 'meta': {'method': 'x'}}
    monkeypatch.setattr(pf.m, '_compute_position_estimate', lambda conn: dict(base))
    pf.status.write_text(json.dumps({"date": "20261130", "success": False,
                                     "rows": {"hs300": 0},
                                     "failed": {"hs300": "TimeoutError: 超时"}}), encoding='utf-8')
    out = pf.m.compute_position_estimate_for_publish(None)
    assert out['meta']['index_degraded'] is True and out['current']['index_stale'] is True
    # 成功状态 ⇒ 不标注(逐位保持原结构)
    pf.status.write_text(json.dumps({"date": "20261130", "success": True,
                                     "rows": {"hs300": 8}, "failed": {}}), encoding='utf-8')
    out2 = pf.m.compute_position_estimate_for_publish(None)
    assert out2 == base


def test_queries_publish_path_carries_marker(pf, monkeypatch):
    """F1 端到端: deploy 链真实入口 app/queries.public_fund_position_estimate() 产出的
    发布产物必须带降级字段(而不是只在 collector 侧标注)。"""
    monkeypatch.setitem(sys.modules, 'app.collector.public_fund', pf.m)
    monkeypatch.setattr(pf.m, '_compute_position_estimate',
                        lambda conn: {'current': {'date': '2026-11-27', 'r_hs300': 0.42},
                                      'meta': {'method': 'x'}})
    monkeypatch.setattr(pf.m, 'get_conn', lambda **kw: SimpleNamespace(close=lambda: None))
    pf.status.write_text(json.dumps({"date": "20261130", "success": False,
                                     "rows": {"hs300": 0},
                                     "failed": {"hs300": "TimeoutError: 超时"}}),
                         encoding='utf-8')
    out = queries_mod.public_fund_position_estimate()
    assert out['meta']['index_degraded'] is True
    assert 'TimeoutError' in out['meta']['index_degraded_reason']
    assert out['current']['index_stale'] is True
    assert out['current']['r_hs300'] == 0.42  # 数值不伪造


def test_publish_chain_source_guard():
    """F1 防回归: deploy 链(queries)与 collector export 都必须走发布口径单一入口。"""
    queries_src = (ROOT / 'app/queries.py').read_text(encoding='utf-8')
    pf_src = (ROOT / 'app/collector/public_fund.py').read_text(encoding='utf-8')
    assert 'from .collector.public_fund import compute_position_estimate_for_publish, get_conn' in queries_src
    assert 'return compute_position_estimate_for_publish(conn)' in queries_src
    assert 'position_estimate = compute_position_estimate_for_publish(conn)' in pf_src
    assert 'def compute_position_estimate_for_publish(' in pf_src


def test_dedup_window_survives_next_day_early_arrival(tmp_path, monkeypatch):
    """F2: dedup 是浮动窗; 次日早到(age=86387s)不得被 20h 窗吞, 同日 1h 内仍抑制。"""
    from scripts import notify
    monkeypatch.setattr(notify, 'DEDUP_FILE', tmp_path / 'notify_dedup.json')
    key = 'pf_daily_index_fail'
    last = (dt.datetime.now() - dt.timedelta(seconds=86387)).strftime("%Y-%m-%d %H:%M:%S")
    (tmp_path / 'notify_dedup.json').write_text(
        json.dumps({key: {'last_alerted': last}}), encoding='utf-8')
    assert notify.check_dedup(key, 86400) is True, '旧 24h 浮动窗在次日早到时会吞(反例)'
    assert notify.check_dedup(key, 72000) is False, '20h 窗: 次日早到必须重新发'
    same_day = (dt.datetime.now() - dt.timedelta(seconds=3600)).strftime("%Y-%m-%d %H:%M:%S")
    (tmp_path / 'notify_dedup.json').write_text(
        json.dumps({key: {'last_alerted': same_day}}), encoding='utf-8')
    assert notify.check_dedup(key, 72000) is True, '同日 16:20/17:00 两轮仍只发一次'


@pytest.mark.parametrize('payload', [
    None,  # 文件不存在
    '{bad json',
    {"date": "20261130", "success": True, "failed": {}},          # 成功
    {"date": "20261129", "success": False, "failed": {"hs300": "x"}},  # 跨日
    {"date": "20261130", "success": False, "failed": {}},         # 失败但无明细(旧/坏格式)
    {"date": "20261130", "success": False},                       # 缺 failed 键(旧格式)
])
def test_degraded_for_export_rejects_non_degraded(pf, payload):
    if payload is None:
        pf.status.unlink(missing_ok=True)
    elif isinstance(payload, str):
        pf.status.write_text(payload, encoding='utf-8')
    else:
        pf.status.write_text(json.dumps(payload), encoding='utf-8')
    assert pf.m._e3_degraded_for_export() is None


def test_degraded_for_export_accepts_today_failure(pf):
    pf.status.write_text(json.dumps({
        "date": "20261130", "round": "16:20", "success": False,
        "rows": {"hs300": 0}, "failed": {"hs300": "TimeoutError: 超时"},
    }), encoding='utf-8')
    st = pf.m._e3_degraded_for_export()
    assert st is not None and st['failed'] == {'hs300': 'TimeoutError: 超时'}


# ── shell 接线: 静态断言 + 决策块沙箱执行(零真实外发, L48) ─────────────────────

def _block() -> str:
    lines = DAILY.read_text(encoding='utf-8').splitlines()
    start = lines.index('# >>> PF_E3_DEGRADE_BEGIN')
    end = lines.index('# <<< PF_E3_DEGRADE_END')
    assert start < end
    return '\n'.join(lines[start:end + 1])


def _run_block(tmp_path, collect_rc):
    """只执行决策块: $PY 是记录 argv 的桩, notify 永远不真跑(零外发)。"""
    rec = tmp_path / 'notify_argv.txt'
    stub = tmp_path / 'py_stub.sh'
    stub.write_text(
        '#!/bin/bash\n'
        'if [ "$1" = "-c" ]; then echo "hs300: TimeoutError: 模拟超时"; exit 0; fi\n'
        'printf "%s\\n" "$@" >> "$NOTIFY_REC"\n'
        'exit 0\n', encoding='utf-8')
    stub.chmod(0o755)
    log = tmp_path / 'run.log'
    harness = tmp_path / 'harness.sh'
    harness.write_text(
        'set -u\n'
        f'LOG="{log}"\n'
        f'REPO="{tmp_path}"\n'
        f'PY="{stub}"\n'
        f'COLLECT_RC={collect_rc}\n'
        f'{_block()}\n'
        'echo "FINAL_RC=$COLLECT_RC" >> "$LOG"\n', encoding='utf-8')
    env = {'NOTIFY_REC': str(rec), 'PATH': '/usr/bin:/bin'}
    r = subprocess.run(['bash', str(harness)], capture_output=True, text=True,
                       timeout=30, env=env)
    assert r.returncode == 0, r.stderr
    return log.read_text(encoding='utf-8'), rec


def test_shell_rc3_alerts_once_and_continues(tmp_path):
    log, rec = _run_block(tmp_path, 3)
    argv = rec.read_text(encoding='utf-8').splitlines()
    assert argv[0].endswith('scripts/notify.py'), f'唯一外发入口应是 notify.py: {argv[:3]}'
    assert argv.count('--tier') == 1, f'一次运行只许发一次告警(零重复): {argv}'
    assert argv.count('--dedup-key') == 1
    assert '[告警]' in argv
    assert '--tier' in argv and argv[argv.index('--tier') + 1] == 'warning'
    assert argv[argv.index('--dedup-key') + 1] == 'pf_daily_index_fail'
    assert argv[argv.index('--dedup-window') + 1] == '72000', \
        'F2: 必须用 20h 窗, 24h 浮动窗会吞次日早到的首报'
    assert '继续 export+deploy' in log
    assert 'FINAL_RC=0' in log, '指数降级必须归一退出码, 不阻断 export/deploy'


def test_shell_nav_failure_never_alerts_and_keeps_nonzero(tmp_path):
    log, rec = _run_block(tmp_path, 2)
    assert not rec.exists(), '净值失败不得走指数降级告警'
    assert 'E3 指数降级' not in log
    assert 'FINAL_RC=2' in log, '净值失败必须保持非零 → 主链跳过 export/deploy'


def test_shell_script_static_wiring():
    text = DAILY.read_text(encoding='utf-8')
    assert 'run_to 300 "$PY" -m app.collector.public_fund daily' in text  # 预算不变
    assert 'EXPORT_TIMEOUT=600 GIT_LOCK_TIMEOUT=420 bash "$REPO/scripts/deploy.sh" public-fund' in text
    assert '跳过 export+deploy 避免推旧数据上线' in text  # 净值失败仍阻断
    assert '[ "$COLLECT_RC" -ne 0 ] && [ "$COLLECT_RC" -ne 3 ]' in text  # rc=3 不报「daily 失败」


def test_exit_mapping_source_shape_frozen():
    # 净值失败 → 2/124 的映射一行不改(2026-11-13 口径保持不变)
    src = (ROOT / 'app/collector/public_fund.py').read_text(encoding='utf-8')
    frozen = ("    elif cmd == \"daily\":\n"
              "        try:\n"
              "            stats = pipeline_daily()\n"
              "        except (TimeoutError, RuntimeError) as exc:\n"
              "            print(f\"[daily] 采集失败: {exc}\", file=sys.stderr, flush=True)\n"
              "            sys.exit(124 if isinstance(exc, TimeoutError) else 2)\n")
    assert frozen in src, 'daily 分支 2/124 映射被改动 — 净值失败仍必须阻断'
    assert 'if stats.get("index_degraded"):' in src
    assert 'sys.exit(3)' in src