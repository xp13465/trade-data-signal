"""首屏三件套契约比较(scripts/fx_contract_assert.py)的边界用例。

背景: export.write_json 自 2026-11-30(commit 2bdb8e9dc)起给受管 JSON 加保留键
`_fx_activation`; turnover / fapi / 业务证据三处断言曾按「键集完全相等」比较 → 每晚确定性失败
(运维根因调研 2026-12-03 §3)。本文件锁定放宽后的口径, 防再次收紧或放过头。
"""
import fx_contract_assert as fx

DAY = '20261106'


def _overview(marker=None):
    ov = {'date': DAY, 'signals_today': [{'code': 'x'}], 'signals_meta': {'count': 1},
          'today': {'turnover': 6}}
    if marker is not None:
        ov['_fx_activation'] = marker
    return ov


def _boot(overview):
    boot = {k: v for k, v in overview.items() if k != 'signals_today'}
    return boot


def _signals(overview, marker=None, extra=None):
    st = {k: overview.get(k) for k in ('date', 'signals_today', 'signals_meta')}
    if marker is not None:
        st['_fx_activation'] = marker
    if extra:
        st.update(extra)
    return st


def test_legacy_products_without_marker_pass():
    ov = _overview()
    ok, why = fx.first_screen_contract(ov, _boot(ov), _signals(ov))
    assert (ok, why) == (True, '')


def test_aligned_fx_marker_passes():
    ov = _overview('active')
    ok, why = fx.first_screen_contract(ov, _boot(ov), _signals(ov, 'active'))
    assert (ok, why) == (True, '')


def test_fx_marker_mismatch_between_signals_and_overview_fails():
    ov = _overview('active')
    ok, why = fx.first_screen_contract(ov, _boot(ov), _signals(ov, 'inactive'))
    assert ok is False
    assert '_fx_activation' in why


def test_one_sided_marker_is_transition_compatible():
    ov = _overview('active')
    ok, why = fx.first_screen_contract(ov, _boot(ov), _signals(ov))
    assert (ok, why) == (True, '')


def test_boot_marker_mismatch_fails():
    ov = _overview('active')
    boot = _boot(ov)
    boot['_fx_activation'] = 'inactive'
    ok, why = fx.first_screen_contract(ov, boot, _signals(ov, 'active'))
    assert ok is False
    assert 'boot.overview' in why


def test_boot_one_sided_marker_is_compatible():
    ov = _overview('active')
    boot = _boot(ov)
    boot.pop('_fx_activation')
    ok, why = fx.first_screen_contract(ov, boot, _signals(ov, 'active'))
    assert (ok, why) == (True, '')


def test_content_key_drift_still_fails():
    ov = _overview('active')
    st = _signals(ov, 'active')
    st['date'] = '20261105'
    ok, why = fx.first_screen_contract(ov, _boot(ov), st)
    assert ok is False
    assert 'signals_today.date' in why


def test_missing_required_key_in_signals_still_fails():
    ov = _overview()
    st = _signals(ov)
    st.pop('signals_meta')
    ok, why = fx.first_screen_contract(ov, _boot(ov), st)
    assert ok is False
    assert 'signals_today.signals_meta' in why


def test_unknown_extra_key_in_signals_still_fails():
    ov = _overview('active')
    ok, why = fx.first_screen_contract(ov, _boot(ov), _signals(ov, 'active', {'surprise': 1}))
    assert ok is False
    assert '未登记键' in why


def test_boot_content_drift_still_fails():
    ov = _overview()
    boot = _boot(ov)
    boot['today'] = {'turnover': 1}
    ok, why = fx.first_screen_contract(ov, boot, _signals(ov))
    assert ok is False
    assert 'boot.overview' in why


def test_non_dict_inputs_fail_instead_of_crashing():
    ov = _overview()
    assert fx.first_screen_contract(None, _boot(ov), _signals(ov))[0] is False
    assert fx.first_screen_contract(ov, None, _signals(ov))[0] is False
    assert fx.first_screen_contract(ov, _boot(ov), None)[0] is False