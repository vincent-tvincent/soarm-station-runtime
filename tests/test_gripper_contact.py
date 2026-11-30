from types import SimpleNamespace

import pytest

from soarm_station.gripper_contact import GraspAttempt
from soarm_station.hardware import LeRobotArm


def test_real_register_and_jaw_only_overload_mask():
    calls = []
    def read(register, motor, *, normalize):
        calls.append((register, motor, normalize))
        return next(values)

    values = iter([0, 0x08, 0x20, 0x24])
    arm = LeRobotArm({})
    arm.gripper_name = 'custom_jaw'
    arm.bus = SimpleNamespace(read=read)
    assert [arm.gripper_overload() for _ in range(4)] == [False, False, True, True]
    assert calls == [('Status', 'custom_jaw', False)] * 4
    def offline(*args, **kwargs):raise ConnectionError('optional status read missed')
    arm.bus.read = offline
    assert arm.gripper_overload() is None


@pytest.mark.parametrize('read_flag,reason', [(lambda: True, 'SERVO_OVERLOAD'),
                                             (lambda: False, 'NO_JAW_PROGRESS'),
                                             (lambda: None, 'NO_JAW_PROGRESS')])
def test_blocked_jaw_freezes_once_and_keeps_only_existing_closing_bias(read_flag, reason):
    attempt = GraspAttempt(7)
    polls = []
    def read():
        polls.append(i)
        return read_flag()
    for i in range(50):
        held = attempt.update(i/100, 0, 17, 40, read)
        if held is not None:break
    assert held == 38 and attempt.reason == reason
    if reason == 'SERVO_OVERLOAD':
        assert i == 0
    else:
        assert i >= 30
    assert len(polls) <= 4
    # A trigger release in flight must not open the jaw before the UI sees the lock.
    assert attempt.update(1, 95, held, 41, lambda:pytest.fail('latched lock repolled')) == held


def test_motion_partial_goal_reversal_and_missing_samples_do_not_mimic_contact():
    attempt = GraspAttempt(1)
    for i in range(150):
        assert attempt.update(i/100, 10, 15, 60-i*.15, lambda:False) is None
    # The operator eases the trigger while there is still a large tracking error.
    for i in range(150, 201):
        assert attempt.update(i/100, 20, 15, 38, lambda:pytest.fail('opening repolled')) is None
    attempt = GraspAttempt(2)
    for i in range(100):
        assert attempt.update(i/100, 35, 35, 35.2, lambda:pytest.fail('reached target repolled')) is None
    for stamp in (2., 2.5, 3., 3.5):
        assert attempt.update(stamp, 0, 25, 35, lambda:False) is None
    assert attempt.reason == ''
    assert attempt.update(3.51, 0, .5, .7, lambda:False) is None
    assert attempt.update(3.52, 0, 0, .2, lambda:False) == 0
    assert attempt.reason == 'FULLY_CLOSED'


@pytest.mark.parametrize('initial_goal,measured', [(0.,0.), (.82,.82), (0.,1.4), (0.,3.2), (1.8,1.8), (2.95,2.95), (3.,3.), (3.1,3.1), (3.5,3.5)])
def test_closed_pickup_waits_for_a_new_closing_stroke(initial_goal, measured):
    attempt = GraspAttempt(1)
    def no_poll():
        pytest.fail('A held closed target must not start contact detection')
    # The full squeeze picks up the trigger at the existing closed pose. Even
    # sustained tracking error at the old goal is not a fresh closing stroke.
    for i in range(80):
        goal = initial_goal if i == 0 else 0.
        assert attempt.update(i/100, 0., goal, measured, no_poll) is None
    assert attempt.reason == ''
    # Releasing the trigger opens the jaw. A genuine reclose in this same
    # pickup still locks when it reaches the endpoint.
    for i in range(81, 104):
        opening = float(i-80)
        assert attempt.update(i/100, 25., opening, opening, no_poll) is None
    for i in range(104, 127):
        opening = float(127-i)
        assert attempt.update(i/100, 0., opening, opening, no_poll) is None
    assert attempt.update(1.27, 0., 0., .82, no_poll) == 0.
    assert attempt.reason == 'FULLY_CLOSED'


@pytest.mark.parametrize('counts,reason,immediate', [
    (14, 'FULLY_CLOSED', True),
    (15, 'FULLY_CLOSED', False),
    (29, 'FULLY_CLOSED', False),
    (43, 'FULLY_CLOSED', False),
    (44, 'NO_JAW_PROGRESS', False),
])
def test_full_close_near_calibrated_endpoint_uses_continuous_feedback(counts, reason, immediate):
    # The Pi jaw maps 1458 encoder counts to 100% opening. These samples
    # bracket the immediate endpoint and the existing obstruction threshold.
    measured = counts * 100 / 1458
    attempt = GraspAttempt(1)
    assert attempt.update(0., 0., 10., 10., None) is None
    held = attempt.update(.01, 0., 0., measured, None)
    if not immediate:
        assert held is None
        for i in range(2,31):
            assert attempt.update(i/100, 0., 0., measured, None) is None
        held = attempt.update(.32, 0., 0., measured, None)
    assert attempt.reason == reason and held == pytest.approx(max(0., measured - 2.))


def test_settled_endpoint_resets_for_measured_progress_and_observation_gap():
    attempt = GraspAttempt(2)
    assert attempt.update(0., 0., 8., 8., None) is None
    for i in range(1,50):
        assert attempt.update(i/100, 0., 0., 2.95-i*.025, None) is None
    # Pause explicitly, start a new dwell, then miss more than one sample window.
    attempt.pause_observation()
    for i in range(50,75):
        assert attempt.update(i/100, 0., 0., 1.7, None) is None
    for i in range(90,120):
        assert attempt.update(i/100, 0., 0., 1.7, None) is None
    assert attempt.update(1.21, 0., 0., 1.7, None) == 0.
    assert attempt.reason == 'FULLY_CLOSED'


def test_settled_endpoint_requires_issued_full_goal_and_preserves_overload_priority():
    attempt = GraspAttempt(3)
    assert attempt.update(0., 0., 10., 10., None) is None
    for i in range(1,50):
        assert attempt.update(i/100, 0., .8, 2.0, None) is None
    assert attempt.update(.50, 0., 0., 2.0, lambda:True) == 0.
    assert attempt.reason == 'SERVO_OVERLOAD'


@pytest.mark.parametrize('issued,measured,delay,pause,expect_held', [
    (0., .8, .01, False, True),
    (.8, .8, .01, False, False),   # Previous target had not been issued yet.
    (0., 1.8, .01, False, False),  # Released while the near-end dwell was incomplete.
    (0., .8, .20, False, False),   # Old sensor/demand interval.
    (0., .8, .01, True, False),    # No current input across the handoff.
])
def test_tight_endpoint_and_release_on_same_tick(issued, measured, delay, pause, expect_held):
    attempt = GraspAttempt(4)
    assert attempt.update(0., 0., 10., 10., None) is None
    assert attempt.update(.01, 0., .8, 1.8, None) is None
    if pause:
        attempt.pause_observation()
    result = attempt.update(.01+delay, 80., issued, measured, None)
    if expect_held:
        assert result == issued and attempt.reason == 'FULLY_CLOSED'
    else:
        assert result is None and attempt.reason == ''
        assert attempt.update(.02+delay, 90., 1., .5, None) is None


@pytest.mark.parametrize('requested', [0., .3])
def test_upper_endpoint_boundary_has_no_unclassified_plateau(requested):
    attempt = GraspAttempt(5)
    assert attempt.update(0., requested, 10., 10., None) is None
    for i in range(1,31):
        assert attempt.update(i/100, requested, requested, 3., None) is None
    assert attempt.update(.32, requested, requested, 3., None) == 1.
    assert attempt.reason == 'FULLY_CLOSED'
