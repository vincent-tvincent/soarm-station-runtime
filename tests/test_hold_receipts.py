"""Only matching native acknowledgements decorate status. No approval decisions here."""
import pytest

from soarm_station.hold_receipts import ScopedHoldHistory

NOW = 2_000_000_000


def status(**changes):
    values = dict(arm_id='arm1', runtime_boot_id='boot', controller_session='session',
                  operation_epoch=125, phase='HOLD', permission=False, operation_id='',
                  sample_sequence=103, fault='SOURCE_STOP', feedback_valid=True,
                  feedback_age_ms=6, header={'stamp': {'sec': 1, 'nanosec': 990_000_000}})
    return {**values, **changes}


def recorded(history, op=None, epoch=125, hint=None):
    request = dict(arm_id='arm1', controller_session='session', operation_id=op)
    receipt = dict(arm_id='arm1', runtime_boot_id='boot', controller_session='session',
                   operation_epoch=epoch, previous_operation_id=op, reason='SOURCE_STOP',
                   confirmed_sequence=102)
    history.remember(request, {'success': True, 'message': 'SOURCE_STOP', 'hold_receipt': receipt}, hint)


@pytest.fixture
def history(monkeypatch):
    monkeypatch.setattr('soarm_station.hold_receipts.time.time_ns', lambda: NOW)
    cache = ScopedHoldHistory()
    recorded(cache)
    return cache


def test_complete_then_idle_scoped_hold_preserves_raw_stop_and_permission(history):
    raw = status()
    view = history.for_status(raw)
    assert view['confirmed_scoped_hold']['scope'] == 'idle_grant'
    assert view['confirmed_scoped_hold']['operation_epoch'] == 125
    assert view == {**raw, 'confirmed_scoped_hold': view['confirmed_scoped_hold']}
    assert raw['fault'] == 'SOURCE_STOP' and raw['permission'] is False
    assert 'confirmed_scoped_hold' not in raw


@pytest.mark.parametrize('change', [
    {'arm_id': 'other'}, {'runtime_boot_id': 'reboot'}, {'controller_session': 'reconnected'},
    {'operation_epoch': 126}, {'fault': 'OPERATOR_HOLD'}, {'fault': 'CONTROL_OWNER_DISCONNECTED'},
    {'phase': 'FAULT'}, {'phase': 'ACTIVE'}, {'permission': True}, {'operation_id': 'pending'},
    {'sample_sequence': 102}, {'feedback_valid': False}, {'feedback_age_ms': 145},
    {'header': {'stamp': {'sec': 1, 'nanosec': 0}}}, {'header': {}},
    {'header': {'stamp': {'sec': 3, 'nanosec': 0}}},
])
def test_no_attribution_for_missing_changed_or_stale_state(history, change):
    raw = status(**change)
    assert history.for_status(raw) is raw


def test_delayed_ack_cannot_hide_later_explicit_stop(history):
    recorded(history, 'stopped-op', epoch=126, hint='manual_stop')
    recorded(history, epoch=125)
    view = history.for_status(status(operation_epoch=126))
    assert view['fault'] == 'SOURCE_STOP'
    assert view['confirmed_scoped_hold']['scope'] == 'operation'
    assert view['confirmed_scoped_hold']['previous_operation_id'] == 'stopped-op'
    assert view['confirmed_scoped_hold']['client_stop_reason'] == 'manual_stop'


def test_legacy_failed_or_forged_request_has_no_provenance(monkeypatch):
    monkeypatch.setattr('soarm_station.hold_receipts.time.time_ns', lambda: NOW)
    cache = ScopedHoldHistory()
    request = dict(arm_id='arm1',controller_session='session',operation_id=None,hold_receipt=status())
    evidence = dict(arm_id='arm1',runtime_boot_id='boot',controller_session='session',
                    operation_epoch=125,previous_operation_id=None,reason='SOURCE_STOP',confirmed_sequence=102)
    for response in (
        {'success': True, 'message': 'SOURCE_STOP'},
        {'success': False, 'message': 'SOURCE_STOP', 'hold_receipt': evidence},
        {'success': True, 'message': 'SOURCE_STOP', 'hold_receipt': dict(evidence, previous_operation_id='other')},
    ):
        cache.remember(request,response)
        assert 'confirmed_scoped_hold' not in cache.for_status(status())
