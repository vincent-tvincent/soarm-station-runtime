"""Manual rate packets through the native owner, with a simulated clock and plant."""
from pathlib import Path

import pytest

from test_continuity import begin, frame, setup, tick

ROOT = Path(__file__).resolve().parents[1]


def jog_body(y=0., jaw=None):
    return {'jog': {'translation':[0.,y,0.], 'level':2, 'elevation':0., 'roll':0.,
                    'position_only':False, 'gripper_rate':0., 'gripper_target':jaw}}


def test_bursty_arrivals_integrate_once_per_control_tick_and_release_holds(setup):
    arm,clock=setup
    arm.config['urdf']=str(ROOT/'models/so101/so101.urdf')
    arm.prepare_jog()
    arm.q.update(shoulder_lift=-.87,elbow_flex=1.13)
    arm.backend.q=dict(arm.q)
    begin(arm,persistent_target=True)
    def y():return arm.jog_model.fk(arm.commanded_q,arm.commanded_gripper)['position_m'][1]
    previous=y()
    # The browser delivers held-input packets irregularly. The motor tick is local.
    for i in range(20):
        if i in (0,3,4,11,15,17):
            arm.input(frame(arm,jog_body(1.),identifier=str(i)))
        tick(arm,clock)
        current=y()
        assert current-previous==pytest.approx(.0004,abs=.000025)
        previous=current
    arm.input(frame(arm,jog_body(-1.)))
    tick(arm,clock);assert y()<previous-.00035
    frozen=dict(arm.commanded_q)
    arm.input(frame(arm,jog_body()));tick(arm,clock);assert arm.commanded_q==frozen

    arm.input(frame(arm,jog_body(1.,70.)));tick(arm,clock)
    assert arm.commanded_gripper>50.
    # Losing packets freezes at the admitted position without retiring the operation.
    tick(arm,clock, .3);held=dict(arm.commanded_q);jaw=arm.commanded_gripper
    tick(arm,clock)
    assert arm.commanded_q==held and arm.commanded_gripper==jaw and arm.permission
    assert arm.feedback()['jog_status']=='WAITING_FOR_INPUT'
    arm.input(frame(arm,{'positions':frozen,'gripper':jaw}));tick(arm,clock)
    assert 'jog' not in arm.op and 'jog_status' not in arm.feedback()


def test_outside_historical_angle_range_allows_jog_and_invalid_input_cannot_renew_a_rate(setup):
    arm,clock=setup
    arm.config['urdf']=str(ROOT/'models/so101/so101.urdf')
    arm.prepare_jog()
    arm.q.update(shoulder_lift=-1.87345,elbow_flex=1.67782,wrist_flex=1.31878)
    arm.backend.q=dict(arm.q);begin(arm,persistent_target=True)
    previous=dict(arm.commanded_q)
    arm.input(frame(arm,jog_body(1.)));tick(arm,clock)
    assert arm.commanded_q!=previous
    expiry=arm.op['jog_until']
    bad=frame(arm,jog_body(float('nan')))
    with pytest.raises(ValueError):arm.input(bad)
    assert arm.op['jog_until']==expiry
    arm._hold('test stop')
    with pytest.raises(ValueError):arm.input(bad)
    assert not arm.permission


def test_jog_rejected_on_external_live_sample_operation(setup):
    arm,clock=setup
    begin(arm)
    with pytest.raises(ValueError,match='owned DIRECT'):arm.input(frame(arm,jog_body(1.)))
    assert arm.target is None


@pytest.mark.parametrize('hardware_flag,reason', [(True,'SERVO_OVERLOAD'), (False,'NO_JAW_PROGRESS')])
def test_gamepad_contact_holds_jaw_through_release_while_body_keeps_jogging(setup,hardware_flag,reason):
    arm,clock=setup
    arm.config['urdf']=str(ROOT/'models/so101/so101.urdf')
    arm.q.update(shoulder_lift=-.87,elbow_flex=1.13)
    arm.backend.q=dict(arm.q)
    arm.prepare_jog()
    begin(arm,persistent_target=True)
    op_id=arm.op['operation_id']
    original=arm.backend.send
    arm.backend.send=lambda q,g:original(q,max(40.,g))  # Object at 40% opening.
    reads=[]
    def overload():
        reads.append(arm.gripper)
        return hardware_flag and arm.gripper<=40.
    arm.backend.gripper_overload=overload
    def run(attempt,jaw,count):
        for i in range(count):
            if i%5==0:
                body=jog_body(.2,jaw)
                if attempt:body['jog']['grasp_attempt']=attempt
                arm.input(frame(arm,body,identifier=f'fresh-{arm.last_sequence+1}'))
            tick(arm,clock)
    run(8,0.,60)
    fb=arm.feedback()
    assert fb['frozen_grasp_attempt']==8 and fb['grasp_freeze_reason']==reason
    held=fb['jog_gripper_percent']
    assert 38<=held<40 and reads
    joint_reference=dict(arm.commanded_q)
    run(8,95.,12)  # Release before the browser receives its first lock report.
    run(0,None,12)  # Browser has now entered its existing X/Square lock state.
    assert arm.commanded_gripper==held and arm.commanded_q!=joint_reference
    assert arm.permission and arm.op['operation_id']==op_id
    # A close command already in flight from the locked pickup cannot tighten
    # after the new pickup has been admitted. Keep its window live to exercise
    # replay rejection independently of expiry.
    old_close = jog_body(.2, 0.)
    old_close['jog']['grasp_attempt'] = 8
    delayed = frame(arm, old_close, identifier='late-close')
    arm.input(delayed)  # Original delivery while attempt 8 still owns its hold.
    tick(arm, clock)
    assert arm.commanded_gripper == held
    run(9, held, 5)
    assert arm.commanded_gripper == held and arm.op['grasp'].number == 9
    assert not arm.feedback().get('frozen_grasp_attempt')
    run(9, 90., 5)
    opening = arm.commanded_gripper
    assert opening > held and arm.windows[delayed['window_id']] > clock()
    with pytest.raises(ValueError, match='Non-increasing sequence'):
        arm.input(delayed)
    tick(arm, clock)
    assert arm.commanded_gripper >= opening and arm.op['grasp'].number == 9
    assert arm.permission and arm.op['operation_id'] == op_id
    # Other producers using an absolute jaw goal do not opt into auto-lock.
    reads.clear()
    run(0,0.,65)
    assert not arm.feedback().get('frozen_grasp_attempt') and reads==[]


def test_gamepad_jog_continues_dispatching_with_sustained_wrist_flex_stall(setup):
    from soarm_station.motor_issues import project_motor_issues

    arm, clock = setup
    arm.config['urdf'] = str(ROOT/'models/so101/so101.urdf')
    arm.q.update(shoulder_lift=-.87, elbow_flex=1.13)
    arm.backend.q = dict(arm.q)
    arm.prepare_jog()
    begin(arm, persistent_target=True)
    operation_id = arm.op['operation_id']

    def read_and_tick():
        arm.backend.q['wrist_flex'] = 0.0  # Simulated stuck encoder; the other axes follow.
        tick(arm, clock)
        arm.sample_ns = int(clock()*1e9)
        arm.sample_sequence += 1

    target = {**arm.q, 'wrist_flex':.04}
    arm.input(frame(arm, {'positions':target, 'gripper':50.}))
    for _ in range(4):
        read_and_tick()
    for i in range(610):
        if i % 5 == 0:  # 20 Hz gamepad packets and a 100 Hz simulated motor loop.
            arm.input(frame(arm, jog_body(), identifier=f'neutral-{i}'))
        read_and_tick()

    wrist = project_motor_issues(arm.snapshot(), arm_config=arm.config)['by_name']['wrist_flex']
    assert wrist['code'] == 'TRACKING_NOT_PROGRESSING' and wrist['active']
    assert wrist['tracking_error'] == pytest.approx(.04)
    assert arm.snapshot()['stats']['no_progress_s']['wrist_flex'] >= 6
    initial_roll = arm.q['wrist_roll']
    writes = arm.backend.writes
    body = jog_body()
    body['jog']['roll'] = .2
    for i in range(20):
        if i % 5 == 0:
            arm.input(frame(arm, body, identifier=f'roll-{i}'))
        read_and_tick()

    assert arm.backend.writes - writes == 20
    assert abs(arm.q['wrist_roll'] - initial_roll) > .01
    assert project_motor_issues(arm.snapshot(), arm_config=arm.config)['by_name']['wrist_flex']['active']
    assert arm.q['wrist_flex'] == 0.0 and arm.last_applied == 'roll-15'
    assert arm.permission and arm.phase == 'ACTIVE' and arm.op['operation_id'] == operation_id
    assert not arm.hold_pending and not arm.stats['dispatch_paused'] and not arm.rejected_frames


@pytest.mark.parametrize('closed_encoder_ticks', [26, 37])
def test_empty_jaw_auto_locks_inside_closed_tolerance_and_fresh_pickup_can_open(setup, closed_encoder_ticks):
    arm, clock = setup
    arm.config['urdf'] = str(ROOT/'models/so101/so101.urdf')
    arm.q.update(shoulder_lift=-.87, elbow_flex=1.13)
    arm.backend.q = dict(arm.q)
    arm.prepare_jog()
    begin(arm, persistent_target=True)
    operation = arm.op['operation_id']
    # Use the Pi calibration span, but simulate both stop offsets. These two
    # empty jaws settle at 1.78% and 2.54% with no overload indication.
    span = 1458
    send = arm.backend.send
    def follow_to_stop(joints, goal):
        ticks = max(closed_encoder_ticks, round(goal * span / 100))
        send(joints, 100 * ticks / span)
    arm.backend.send = follow_to_stop
    arm.backend.gripper_overload = lambda: False

    def jog(attempt, jaw, index):
        if index % 5 == 0:  # Fresh gamepad input at 20 Hz, motor ticks at 100 Hz.
            body = jog_body(.2, jaw)
            if attempt:
                body['jog']['grasp_attempt'] = attempt
            arm.input(frame(arm, body, identifier=f'jog-{arm.last_sequence+1}'))
        tick(arm, clock)

    assert arm.gripper == 50.
    for i in range(160):
        jog(1, 0., i)
        fb = arm.feedback()
        if fb.get('frozen_grasp_attempt'):
            break
    assert fb.get('frozen_grasp_attempt') == 1
    assert fb['grasp_freeze_reason'] == 'FULLY_CLOSED'
    assert arm.gripper == pytest.approx(100 * closed_encoder_ticks / span)
    held = fb['jog_gripper_percent']
    reference = dict(arm.commanded_q)
    for i in range(20):
        # Trigger release can arrive before frozen feedback reaches the browser.
        jog(1, 100., i)
        assert arm.commanded_gripper == held
    for i in range(15):
        jog(0, None, i)
    assert arm.feedback()['frozen_grasp_attempt'] == 1
    assert arm.commanded_gripper == held and arm.commanded_q != reference

    # A fresh full squeeze at the existing closed endpoint is a pickup, not
    # another closing stroke. The subsequent release must be able to open.
    for i in range(40):
        jog(2, 0., i)
        assert not arm.feedback().get('frozen_grasp_attempt')
    for i in range(30):
        jog(2, 100., i)
    assert arm.gripper > held + 10
    assert not arm.feedback().get('frozen_grasp_attempt')
    assert arm.permission and arm.op['operation_id'] == operation and not arm.rejected_frames
