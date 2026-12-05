"""A delayed source cleanup must not stop a replacement operation."""
from pathlib import Path
import time
from soarm_station.config import load
from soarm_station.control import ArmController


def arm():
    config=load(Path(__file__).resolve().parents[1]/'config/mock.yaml')
    a=ArmController(config['arms'][0],config,'boot',{})
    a.q={j['name']:0. for j in a.config['joints']};a.gripper=50.;a.sample_time=time.monotonic()
    a.backend.q=dict(a.q);a.backend.gripper=50.
    a.set_permission(True,'operator',a.session)
    a.begin({'principal':'operator','runtime_boot_id':'boot','controller_session':a.session,'operation_type':'DIRECT','mode':'STREAM'})
    return a


def test_old_source_never_holds_a_replacement_operation(monkeypatch):
    monkeypatch.setattr('soarm_station.control.now',time.monotonic)
    a=arm();operation=a.op['operation_id']
    for session,principal,identifier in [(a.session,'other',operation),('old','operator',operation),(a.session,'operator','old-operation'),(a.session,'operator',None)]:
        assert not a.hold_owned(session,principal,identifier)['success']
        assert a.op['operation_id']==operation and a.permission and not a.hold_pending
    monkeypatch.setattr(a.hold_event,'wait',lambda timeout:True)
    assert a.hold_owned(a.session,'operator',operation)['success']
    assert a.op is None and not a.permission and a.hold_pending
    a.pool.shutdown(wait=False)


def test_unadmitted_source_cleanup_only_revokes_its_own_idle_grant(monkeypatch):
    monkeypatch.setattr('soarm_station.control.now',time.monotonic)
    a=arm();a._hold('TEST');a.hold_pending=False;a.hold_event.set()
    a.set_permission(True,'replacement',a.session)
    assert not a.hold_owned(a.session,'operator',None)['success']
    assert a.permission and a.principal=='replacement'
    monkeypatch.setattr(a.hold_event,'wait',lambda timeout:True)
    assert a.hold_owned(a.session,'replacement',None)['success']
    assert not a.permission
    a.pool.shutdown(wait=False)


def test_native_receipt_requires_its_own_confirmed_hold(monkeypatch):
    monkeypatch.setattr('soarm_station.control.now', time.monotonic)
    a = arm()
    try:
        op_id = a.op['operation_id']
        def settle(_timeout):
            with a.lock:
                a._finish_hold()
            return True
        monkeypatch.setattr(a.hold_event, 'wait', settle)
        response = a.hold_owned(a.session, 'operator', op_id)
        evidence = response['hold_receipt']
        assert (response['success'], response['message']) == (True, 'SOURCE_STOP')
        assert evidence == dict(arm_id=a.id, runtime_boot_id=a.boot, controller_session=a.session,
                                operation_epoch=a.epoch, previous_operation_id=op_id,
                                confirmed_sequence=a.sample_sequence, reason='SOURCE_STOP')
        assert a.phase == 'HOLD' and not a.permission and a.error == 'SOURCE_STOP'
        # A stale client cannot obtain or overwrite a receipt after the grant is gone.
        assert 'hold_receipt' not in a.hold_owned(a.session, 'operator', None)
    finally:
        a.pool.shutdown(wait=False)


def test_idle_owner_release_and_superseding_stop(monkeypatch):
    monkeypatch.setattr('soarm_station.control.now', time.monotonic)
    a = arm()
    try:
        # Finite-path completion retains an idle grant until its owner releases it.
        completed_id = a.op['operation_id']
        a._complete('PATH_COMPLETE')
        a._finish_hold()
        assert a.op is None and a.permission
        monkeypatch.setattr(a.hold_event, 'wait', lambda _: (a._finish_hold() or True))
        receipt = a.hold_owned(a.session, 'operator', None)['hold_receipt']
        assert receipt['previous_operation_id'] is None and receipt['operation_epoch'] == a.epoch
        assert receipt['preceding_completion'] == {'operation_id':completed_id,'reason':'PATH_COMPLETE'}
        assert a.error == 'SOURCE_STOP' and not a.permission

        from soarm_station.hold_receipts import ScopedHoldHistory
        cache = ScopedHoldHistory()
        cache.remember(dict(arm_id=a.id, controller_session=a.session, operation_id=None),
                       dict(success=True, message=a.error, hold_receipt=receipt))
        sec, ns = divmod(time.time_ns(), 1_000_000_000)
        sample = dict(arm_id=a.id, runtime_boot_id=a.boot, controller_session=a.session,
                      operation_epoch=a.epoch, phase=a.phase, operation_id='', permission=a.permission,
                      feedback_valid=True, feedback_age_ms=0, sample_sequence=a.sample_sequence+1,
                      fault=a.error, header={'stamp': {'sec':sec,'nanosec':ns}})
        view = cache.for_status(sample)
        assert view['confirmed_scoped_hold']['preceding_completion']['operation_id'] == completed_id
        assert not view['permission'] and view['fault'] == 'SOURCE_STOP'

        a.set_permission(True, 'operator', a.session)
        def competing_stop(_timeout):
            a._hold('OPERATOR_HOLD')
            a._finish_hold()
            return True
        monkeypatch.setattr(a.hold_event, 'wait', competing_stop)
        assert 'hold_receipt' not in a.hold_owned(a.session, 'operator', None)
        assert a.error == 'OPERATOR_HOLD' and not a.permission
    finally:
        a.pool.shutdown(wait=False)


def test_unconfirmed_scoped_hold_has_no_native_receipt(monkeypatch):
    monkeypatch.setattr('soarm_station.control.now', time.monotonic)
    a = arm()
    try:
        monkeypatch.setattr(a.hold_event, 'wait', lambda _: False)
        response = a.hold_owned(a.session, 'operator', a.op['operation_id'])
        assert not response['success'] and 'hold_receipt' not in response
        assert a.hold_pending and not a.permission
    finally:
        a.pool.shutdown(wait=False)


def test_new_owner_cannot_inherit_preceding_completion(monkeypatch):
    monkeypatch.setattr('soarm_station.control.now', time.monotonic)
    a = arm()
    try:
        a._complete('PATH_DISPATCHED_UNSETTLED')
        a._finish_hold()
        a.set_permission(True, 'other', a.session)
        a.set_permission(True, 'operator', a.session)
        monkeypatch.setattr(a.hold_event, 'wait', lambda _: (a._finish_hold() or True))
        result = a.hold_owned(a.session, 'operator', None)
        assert result['success'] and 'preceding_completion' not in result['hold_receipt']
        assert not a.permission and a.error == 'SOURCE_STOP'
    finally:
        a.pool.shutdown(wait=False)
