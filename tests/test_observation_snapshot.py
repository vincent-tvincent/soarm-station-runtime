from itertools import product

import pytest

import soarm_station.observation_snapshot as mod
from soarm_station.observation_snapshot import ObservationBuffer


MS = 1_000_000
CAMERAS = ['forward', 'overview', 'wrist']


def image(buffer, camera, ms):
    buffer.add_camera(camera, ms * MS, camera + '_optical', str(ms).encode())


def status(buffer, ms, arm='arm1', **extra):
    msg = {'arm_id': arm, 'runtime_boot_id': 'boot', 'controller_session': 'session',
           'feedback_valid': True, 'feedback_age_ms': 1, 'gripper_percent': 40.0, **extra}
    buffer.add_status(arm, ms * MS, msg)


def joints(buffer, ms, arm='arm1', **extra):
    buffer.add_joints(arm, ms * MS, {'name': ['q'], 'position': [float(ms)], **extra})


def group(b, now=110, age=50, skew=10, arm='arm1'):
    return b.latest(arm, now_ns=now * MS, max_skew_ns=skew * MS, max_age_ns=age * MS)


def supply(b, ms, arm='arm1'):
    for c in CAMERAS:
        image(b, c, ms)
    joints(b, ms, arm)
    status(b, ms, arm)


def current(b, seen, now=110, age=50, arm='arm1'):
    return b.is_current(arm, seen, now_ns=now * MS, max_age_ns=age * MS)


def test_newest_complete_frame_set_has_original_stamps_and_closest_arm_samples():
    b = ObservationBuffer(CAMERAS, ['arm1'])
    supply(b, 80)
    for c, times in zip(CAMERAS, [[100, 128], [101, 103, 132], [106, 125]]):
        for t in times:
            image(b, c, t)
    for t in [102, 104, 136]:
        joints(b, t)
    status(b, 105)
    result = group(b, now=138)
    assert result['stamp_ns'] == 103 * MS
    assert result['span_ns'] == 6 * MS
    assert result['cameras']['forward'] == {'stamp_ns': 100 * MS, 'frame_id': 'forward_optical', 'jpeg': b'100'}
    assert result['cameras']['overview']['stamp_ns'] == 103 * MS
    assert result['cameras']['wrist']['stamp_ns'] == 106 * MS
    assert result['joint_stamp_ns'] == 102 * MS  # deterministic earlier tie
    assert result['status_stamp_ns'] == 105 * MS
    assert result['joint_state']['position'] == [102.0]
    assert result == group(b, now=138)
    assert group(b, now=138, skew=5) is None


def test_all_streams_count_toward_span_and_future_samples_are_ineligible():
    b = ObservationBuffer(CAMERAS, ['arm1'])
    supply(b, 85)
    image(b, 'forward', 110)
    image(b, 'wrist', 115)
    image(b, 'overview', 120)
    joints(b, 111)
    status(b, 121)
    assert group(b, now=124, skew=10)['stamp_ns'] == 85 * MS
    assert group(b, now=124, skew=11)['span_ns'] == 11 * MS
    assert group(b, now=120, age=18, skew=20) is None
    assert group(b, now=120, age=35, skew=0) is None  # 85ms feedback originated at 84ms
    assert group(b, now=120, age=36, skew=0)['span_ns'] == 0


def test_missing_inputs_and_unknown_arm_yield_no_snapshot():
    b = ObservationBuffer(CAMERAS, ['arm1','arm2'])
    for c in CAMERAS[:2]:
        image(b,c,100)
    joints(b,100)
    status(b,100)
    assert group(b) is None
    image(b, 'wrist', 100)
    assert group(b) is not None
    assert group(b, arm='arm2') is None
    assert group(b, arm='missing') is None
    z = ObservationBuffer([], ['arm1'])
    joints(z,100)
    status(z,100)
    assert group(z) is None


def test_remap_clears_role_and_rejects_delayed_old_frames_and_mixed_epochs():
    b = ObservationBuffer(CAMERAS, ['arm1'])
    supply(b,100)
    old = group(b)
    b.clear_camera('wrist', 105 * MS)
    assert not current(b,old)
    image(b,'wrist',103)
    assert group(b) is None
    image(b,'wrist',110)
    assert group(b) is None
    supply(b,111)
    assert group(b, now=112)['stamp_ns'] == 111 * MS


@pytest.mark.parametrize('change', [{'runtime_boot_id':'newboot'}, {'controller_session':'newsession'}])
def test_arm_restart_invalidates_prepared_snapshots_and_delayed_inputs_only_for_that_arm(change):
    b = ObservationBuffer(CAMERAS, ['arm1','arm2'])
    supply(b,100)
    status(b,100,arm='arm2')
    joints(b,100,arm='arm2')
    old = group(b)
    status(b,105,**change)
    status(b,103)
    joints(b,104)
    assert not current(b,old)
    assert group(b) is None
    assert group(b,arm='arm2') is not None
    for c in CAMERAS:
        image(b,c,107)
    joints(b,107)
    status(b,108,**change)
    assert group(b)['arm_status'].items() >= change.items()


def test_invalid_feedback_and_recovery_cannot_revive_an_old_group():
    b = ObservationBuffer(CAMERAS, ['arm1'])
    supply(b,100)
    old = group(b)
    status(b,102,feedback_valid=False)
    assert group(b) is None
    assert not current(b,old)
    status(b,106)
    assert group(b) is None
    supply(b,108)
    assert group(b) is not None
    assert not current(b,old)


def test_invalid_joints_and_bad_feedback_age_are_not_reported_as_a_current_observation():
    b = ObservationBuffer(CAMERAS,['arm1'])
    supply(b,100)
    old=group(b)
    joints(b,103,position=[float('nan')])
    assert group(b) is None and not current(b,old)
    joints(b,105)
    assert group(b) is not None
    status(b,106,feedback_age_ms=-20)
    assert group(b) is None


def test_repeat_reads_are_independent_and_encoding_cannot_outlive_its_freshness_budget():
    b = ObservationBuffer(CAMERAS,['arm1'])
    supply(b,100)
    a=group(b)
    assert current(b,a)
    assert not current(b,a,now=150,age=50)
    assert not current(b,a,now=99)
    a['joint_state']['name'].clear(); a['cameras']['forward'].clear()
    b2=group(b)
    assert b2['joint_state']['name']==['q'] and b2['cameras']['forward']['jpeg']==b'100'


def test_capture_retention_is_bounded_by_bytes_and_count(monkeypatch):
    monkeypatch.setattr(mod, '_MAX_FRAMES', 3)
    monkeypatch.setattr(mod, '_CAMERA_BYTES', 5)
    b = ObservationBuffer(['cam'],['arm1'])
    for i in range(1,8):
        image(b,'cam',i)
    joints(b,3)
    status(b,3)
    assert group(b,now=8,skew=0) is None
    joints(b,6)
    status(b,6)
    assert group(b,now=8,skew=0)['stamp_ns']==6*MS
    b.add_camera('cam',8*MS,'frame',b'12345')
    assert group(b,now=8,skew=0) is None


def test_wall_clock_step_clears_prior_history_and_allows_a_lower_stamp(monkeypatch):
    ticks = [200*MS]
    monkeypatch.setattr(mod.time, 'time_ns', lambda:ticks[0])
    b=ObservationBuffer(CAMERAS,['arm1'])
    supply(b,150)
    old=group(b,now=151)
    ticks[0]=100*MS
    assert not current(b,old,now=100)
    assert group(b,now=100) is None
    supply(b,95)
    assert group(b,now=98)['stamp_ns']==95*MS


def test_matcher_optimizes_freshness_then_span_against_brute_force():
    import random
    rng = random.Random(73)
    for _ in range(250):
        streams = [[(n,None) for n in sorted(rng.sample(range(1,22),rng.randint(1,4)))]
                   for _ in range(5)]
        skew = rng.randint(0,8)
        matched = mod._select(streams, 3, 18, skew)
        allowed = [stamps for stamps in product(*[[n for n,_v in s] for s in streams])
                   if min(stamps)>=3 and max(stamps)<=18 and max(stamps)-min(stamps)<=skew]
        if not allowed:
            assert matched is None
        else:
            best = max((min(p),min(p)-max(p)) for p in allowed)
            stamps = [stamp for stamp,_ in matched[-1]]
            assert (min(stamps),min(stamps)-max(stamps)) == best


def test_delayed_remap_acknowledgement_keeps_frames_captured_after_its_cutoff():
    b=ObservationBuffer(CAMERAS,['arm1'])
    supply(b,100)
    supply(b,110)
    b.clear_camera('wrist',105*MS)
    seen=group(b,now=112)
    assert seen['stamp_ns']==110*MS
    b.clear_camera('wrist',105*MS)
    assert current(b,seen,now=112)


@pytest.mark.parametrize("field", ["gripper_percent", "measured_hz"])
def test_nonfinite_status_invalidates_buffered_snapshot(field):
    b = ObservationBuffer(CAMERAS, ['arm1'])
    supply(b, 100)
    snapshot = group(b)
    assert snapshot is not None
    status(b, 105, **{field: float('nan')})
    assert group(b) is None
    assert not current(b, snapshot)
