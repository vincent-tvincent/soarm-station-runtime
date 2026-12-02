from pathlib import Path

import pytest
import yaml

from soarm_station import camera_sync
from soarm_station.camera_sync import CameraFrameMatcher
from soarm_station.config import load

MS = 1_000_000


def push(matcher, key, ms, *, now=None, size=1):
    payload = (key, ms)
    return matcher.add(key, ms * MS, payload, size=size, now_ns=(ms if now is None else now) * MS)


def test_complete_groups_use_each_frame_once_and_preserve_role_order():
    m = CameraFrameMatcher(['wrist', 'forward', 'overview'], 15 * MS)
    assert push(m, 'forward', 100) is None
    assert push(m, 'forward', 122) is None
    assert push(m, 'overview', 119, now=123) is None
    first = push(m, 'wrist', 131)
    assert first == (125 * MS, 12 * MS, [
        ('wrist', ('wrist', 131)), ('forward', ('forward', 122)), ('overview', ('overview', 119))])
    assert push(m, 'forward', 122, now=132) is None
    assert push(m, 'overview', 118, now=132) is None
    assert push(m, 'wrist', 145) is None
    assert push(m, 'forward', 138, now=146) is None
    assert push(m, 'overview', 150)[:2] == (144 * MS, 12 * MS)


def test_exact_matches_and_one_camera_groups():
    m = CameraFrameMatcher(['a', 'b'], 0)
    assert push(m, 'a', 10) is None
    assert push(m, 'b', 11) is None
    assert push(m, 'a', 11) == (11 * MS, 0, [('a', ('a', 11)), ('b', ('b', 11))])
    m = CameraFrameMatcher(['a'], 25 * MS)
    assert push(m, 'a', 100) == (100 * MS, 0, [('a', ('a', 100))])
    assert push(m, 'a', 100) is None


def test_silent_stream_cannot_stall_other_inputs_or_return_stale_frames():
    m = CameraFrameMatcher(['a', 'b'], 25 * MS)
    assert push(m, 'a', 10) is None
    assert push(m, 'b', 9, now=600) is None  # Delayed by more than the source horizon.
    assert push(m, 'b', 620, now=610) is None  # Future timestamp.
    assert push(m, 'b', 610, now=611) is None  # Old a discarded.
    assert push(m, 'a', 620, size=0) is None
    assert push(m, 'a', 619, now=621)[:2] == (614_500_000, 9 * MS)


def test_capture_rollback_resets_the_time_epoch_for_all_sources():
    m = CameraFrameMatcher(['a', 'b'], 5 * MS)
    assert push(m, 'a', 200) is None
    assert push(m, 'b', 9) is None
    assert push(m, 'a', 11)[:2] == (10 * MS, 2 * MS)
    assert push(m, 'a', 199, now=12) is None


def test_per_source_frame_and_byte_caps_discard_oldest_candidates(monkeypatch):
    monkeypatch.setattr(camera_sync, 'MAX_FRAMES_PER_CAMERA', 3)
    monkeypatch.setattr(camera_sync, 'MAX_TOTAL_BYTES', 12)
    m = CameraFrameMatcher(['a', 'b'], 0)
    for t, size in [(1, 1), (2, 1), (3, 1), (4, 1), (5, 4)]:
        assert push(m, 'a', t, size=size) is None
    # a1 was evicted by frame count, then a2 by the six-byte share.
    for t in (1, 2):
        assert push(m, 'b', t, now=5) is None
    assert push(m, 'b', 3, now=5)[0] == 3 * MS
    # A single oversize frame can never become a match.
    assert push(m, 'a', 6, size=7) is None
    assert push(m, 'b', 6) is None


def test_skew_setting_defaults_and_rejects_bad_values(tmp_path):
    sample = yaml.safe_load(Path('config/mock.yaml').read_text())
    file = tmp_path / 'test.yaml'
    for value in [None, False, -1, 101, 2.5, '10']:
        sample['camera_sync'] = {'max_skew_ms':value}
        file.write_text(yaml.safe_dump(sample))
        with pytest.raises(ValueError, match='camera_sync'):
            load(file)
    sample['camera_sync'] = {'max_skew_ms':0}
    file.write_text(yaml.safe_dump(sample))
    assert load(file)['camera_sync']['max_skew_ms'] == 0
    sample.pop('camera_sync')
    file.write_text(yaml.safe_dump(sample))
    load(file)


def test_ros_node_emits_background_sets_with_no_clients_or_requests(monkeypatch):
    ros = pytest.importorskip('soarm_station_system.camera_sync_node')
    from rclpy.serialization import deserialize_message, serialize_message
    from types import SimpleNamespace

    callbacks = {}
    published = []
    monkeypatch.setattr(ros.BaseNode, '__init__', lambda self, name: setattr(self, 'config', {
        'cameras':[{'id':'front'}, {'id':'wrist'}]}))
    def publisher(node, kind, topic, qos):
        assert topic == '/soarm_station/camera/synchronized'
        return SimpleNamespace(publish=published.append, get_subscription_count=lambda:0)
    def subscribe(node, kind, topic, callback, qos):
        callbacks[topic] = callback
    monkeypatch.setattr(ros.CameraSyncNode, 'create_subscription', subscribe)
    monkeypatch.setattr(ros.CameraSyncNode, 'create_publisher', publisher)
    node = ros.CameraSyncNode()
    now = 500 * MS
    monkeypatch.setattr(ros.time, 'time_ns', lambda:now)
    def feed(key, t):
        image = ros.CompressedImage()
        ros.stamp_ns(image.header.stamp, t * MS)
        image.header.frame_id = key + '_optical'
        image.format = 'jpeg'
        image.data = bytes([t % 256])
        callbacks[f'/soarm_station/camera/{key}/image_raw/compressed'](image)
    feed('front', 390)
    feed('wrist', 400)
    feed('wrist', 420)
    feed('front', 420)
    assert [m.sequence for m in published] == [1, 2]
    assert {m.producer_id for m in published} == {node.producer_id}
    msg = deserialize_message(serialize_message(published[0]), ros.SynchronizedCameraFrames)
    assert msg.header.stamp.nanosec == 395 * MS
    assert msg.span_ns == 10 * MS
    assert [(f.camera_id, f.image.header.frame_id, f.image.header.stamp.nanosec,
             bytes(f.image.data)) for f in msg.frames] == [
        ('front','front_optical',390 * MS, bytes([390 % 256])),
        ('wrist','wrist_optical',400 * MS, bytes([400 % 256]))]
