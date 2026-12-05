import asyncio
import base64
import json
import threading
import time
from types import SimpleNamespace

from multidict import MultiDict
import pytest

from soarm_station.observation_http import observation_response


def request(query=(), arm='arm1'):
    return SimpleNamespace(match_info={'arm_id': arm}, query=MultiDict(query))


class Buffer:
    def __init__(self):
        self.sample = None
        self.current = True
        self.calls = []

    def latest(self, arm_id, *, now_ns, max_skew_ns, max_age_ns):
        self.calls.append((arm_id, max_skew_ns, max_age_ns))
        return self.sample

    def is_current(self, arm_id, sample, *, now_ns, max_age_ns):
        return self.current


def sample():
    stamp = 1796130955123456789
    sec, nanosec = divmod(stamp, 10**9)
    header = {'stamp': {'sec':sec, 'nanosec':nanosec}, 'frame_id':'arm1_base'}
    return {
        'stamp_ns':stamp, 'span_ns':12,
        'cameras': {'wrist': {'stamp_ns': stamp + 6, 'frame_id':'wrist_optical', 'jpeg':b'\xff\xd8test\xff\xd9'}},
        'joint_state': {'header':header, 'name':['pan'], 'position':[0.15], 'velocity':[], 'effort':[]},
        'arm_status': {'header':header,'arm_id':'arm1','feedback_valid':True,'runtime_boot_id':'boot1','gripper_percent':7.0},
    }


def exercise(buffer, req, prepare, *, has_cameras=True):
    return asyncio.run(observation_response(req, buffer, ['arm1'], has_cameras, prepare))


def forbidden(*args):
    raise AssertionError('Unexpected observation publication')


def test_snapshot_returns_source_jpeg_and_full_precision_stamps_and_publishes_same_sample():
    owner = threading.get_ident()
    buffer = Buffer()
    buffer.sample = sample()
    sent = []

    def publication(arm_id, snapshot):
        assert threading.get_ident() != owner
        assert snapshot is buffer.sample
        return lambda: sent.append((arm_id, snapshot))

    response = exercise(buffer, request(), publication)
    data = json.loads(response.body)
    assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
    assert data['schema_version'] == 1 and data['arm_id'] == 'arm1'
    assert int(data['stamp_ns']) == buffer.sample['stamp_ns'] and isinstance(data['stamp_ns'], str)
    assert data['span_ns'] == 12
    assert data['joint_state'] == buffer.sample['joint_state'] and data['arm_status'] == buffer.sample['arm_status']
    assert len(data['frames']) == 1
    image = data['frames'][0]
    assert image['camera_id'] == 'wrist' and image['frame_id'] == 'wrist_optical' and image['format'] == 'jpeg'
    assert int(image['stamp_ns']) == buffer.sample['stamp_ns'] + 6
    assert base64.b64decode(image['data_base64'], validate=True) == buffer.sample['cameras']['wrist']['jpeg']
    assert sent == [('arm1', buffer.sample)]
    assert buffer.calls == [('arm1', 25_000_000, 250_000_000)]


@pytest.mark.parametrize('query', [
    [('max_skew_ms','101')], [('max_skew_ms','1.5')], [('max_age_ms','0')],
    [('max_age_ms','1001')], [('wait_ms','1001')], [('max_skew_ms','-1')],
    [('max_skew_ms','20'),('max_skew_ms','10')], [('typo','10')],
])
def test_invalid_query_returns_400_without_starting_work(query):
    buffer = Buffer()
    response = exercise(buffer, request(query), forbidden)
    assert response.status == 400 and response.headers['Cache-Control'] == 'no-store'
    assert not buffer.calls


def test_missing_arm_and_empty_config_are_different_from_no_match():
    buffer = Buffer()
    assert exercise(buffer, request(arm='unknown'), forbidden).status == 404
    assert 'No cameras' in json.loads(exercise(buffer, request(), forbidden, has_cameras=False).body)['reason']
    assert not buffer.calls
    assert exercise(buffer, request(), forbidden).status == 503
    assert len(buffer.calls) == 1


def test_async_bounded_wait_can_observe_new_samples_and_can_time_out():
    async def run():
        buffer = Buffer()
        req = request([('max_skew_ms','0'),('max_age_ms','1000'),('wait_ms','90')])
        loop = asyncio.get_running_loop()
        loop.call_later(.015, setattr, buffer, 'sample', sample())
        response = await observation_response(req, buffer, ['arm1'], True, lambda *_:None)
        assert response.status == 200 and buffer.calls[-1] == ('arm1', 0, 1_000_000_000)
        before = time.monotonic()
        req = request([('wait_ms','25')])
        assert (await observation_response(req, Buffer(), ['arm1'], True, forbidden)).status == 503
        assert .02 <= time.monotonic() - before < 1
    asyncio.run(run())


def test_drop_group_invalidated_during_encoding_before_publish_or_http_response():
    buffer = Buffer()
    buffer.sample = sample()
    def invalidate(*args):
        buffer.current = False
        return forbidden
    assert exercise(buffer, request(), invalidate).status == 503


def test_ros_frame_headers_sensor_payloads_and_status_roundtrip():
    node = pytest.importorskip('soarm_station_system.dashboard_node', exc_type=ImportError)
    from rclpy.serialization import serialize_message, deserialize_message
    from soarm_station_interfaces.msg import ObservationSnapshot
    data = sample()
    pub = SimpleNamespace(get_subscription_count=lambda:0, publish=forbidden)
    owner = SimpleNamespace(observation_pubs={'arm1':pub})
    assert node.DashboardNode.prepare_observation_publication(owner,'arm1',data) is None
    posted = []
    pub.get_subscription_count = lambda:1
    pub.publish = posted.append
    ready = node.DashboardNode.prepare_observation_publication(owner,'arm1',data)
    assert not posted
    ready()
    (result,) = posted
    msg = deserialize_message(serialize_message(result), ObservationSnapshot)
    assert msg.arm_id == 'arm1' and msg.schema_version == 1 and msg.span_ns == 12
    assert msg.header.stamp.sec * 10**9 + msg.header.stamp.nanosec == data['stamp_ns']
    assert msg.joint_state.name == ['pan'] and list(msg.joint_state.position) == [.15]
    assert msg.arm_status.feedback_valid and msg.arm_status.gripper_percent == 7.
    assert len(msg.frames) == 1 and msg.frames[0].camera_id == 'wrist'
    assert bytes(msg.frames[0].image.data) == data['cameras']['wrist']['jpeg']
    assert msg.frames[0].image.header.frame_id == 'wrist_optical'
    assert msg.frames[0].image.header.stamp.nanosec == 123456795


def test_scoped_hold_evidence_is_http_metadata_only():
    from soarm_station.hold_receipts import ScopedHoldHistory
    cache = ScopedHoldHistory()
    b = Buffer()
    b.sample = sample()
    status = b.sample['arm_status']
    ts = time.time_ns()
    status.update(header={'stamp': {'sec':ts//1_000_000_000,'nanosec':ts%1_000_000_000}},
                  controller_session='session',operation_epoch=125,operation_id='',permission=False,
                  sample_sequence=12,phase='HOLD',fault='SOURCE_STOP',feedback_age_ms=3)
    record = dict(arm_id='arm1',runtime_boot_id='boot1',controller_session='session',
                  operation_epoch=125,previous_operation_id=None,reason='SOURCE_STOP',confirmed_sequence=11)
    cache.remember(dict(arm_id='arm1',controller_session='session',operation_id=None),
                   dict(success=True,message='SOURCE_STOP',hold_receipt=record))
    published=[]
    result=asyncio.run(observation_response(request(),b,['arm1'],True,
                       lambda arm, snapshot: lambda: published.append(snapshot),cache))
    view=json.loads(result.body)['arm_status']
    assert view['confirmed_scoped_hold']['scope']=='idle_grant' and view['fault']=='SOURCE_STOP'
    assert view['permission'] is False
    assert 'confirmed_scoped_hold' not in published[0]['arm_status']
