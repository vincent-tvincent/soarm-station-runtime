import asyncio
import base64
import json
import threading
from types import SimpleNamespace as Obj

from multidict import MultiDict
import pytest

from soarm_station.camera_set_cache import LatestCameraSet
from soarm_station import observation_http as http

NS = 1_000_000
NOW = 1_796_000_000_000_000_311
CAMERAS = ['forward', 'wrist']


def header(stamp, frame_id=''):
    sec, nanosec = divmod(stamp, 10**9)
    return Obj(stamp=Obj(sec=sec, nanosec=nanosec), frame_id=frame_id)


def packet(stamp, sequence=1, producer='A', skew=10*NS):
    frames = []
    for name, when in zip(CAMERAS, [stamp, stamp+skew]):
        data = bytearray(b'\xff\xd8' + name.encode() + b'\xff\xd9')
        frames.append(Obj(camera_id=name, image=Obj(format='jpeg', data=data, header=header(when, name+'_optical'))))
    return Obj(header=header(stamp+skew//2), sequence=sequence, producer_id=producer, span_ns=skew, frames=frames)


def read(cache, *params):
    return asyncio.run(http.synchronized_camera_response(Obj(query=MultiDict(params)),cache))


def test_reads_return_same_published_set_until_another_is_received():
    cache = LatestCameraSet(CAMERAS, 25, clock=lambda:NOW)
    assert read(cache).status == 503
    msg = packet(NOW-20*NS, sequence=2**54+3)
    msg.frames.reverse()
    cache.receive(msg)
    assert cache.latest(250*NS).frames[0][3] is msg.frames[1].image.data
    first=read(cache)
    second=read(cache)
    assert first.status==200 and first.body==second.body and first.headers['Cache-Control']=='no-store'
    value=json.loads(first.body)
    assert (value['producer_id'],value['sequence'],value['stamp_ns'],value['span_ns']) == (
        'A', str(2**54+3), str(NOW-15*NS), 10*NS)
    for i, frame in enumerate(value['frames']):
        assert frame['camera_id']==CAMERAS[i] and frame['frame_id']==CAMERAS[i]+'_optical'
        assert frame['format']=='jpeg' and int(frame['stamp_ns'])==NOW-(20-10*i)*NS
        assert base64.b64decode(frame['data_base64'],validate=True)==msg.frames[1-i].image.data
    cache.receive(packet(NOW-15*NS,sequence=2**54+4))
    assert json.loads(read(cache).body)['sequence']==str(2**54+4)


def test_cache_read_only_ages_from_oldest_source_stamp_and_validates_query():
    clock=[NOW]
    cache=LatestCameraSet(CAMERAS,25,clock=lambda:clock[0])
    cache.receive(packet(NOW-255*NS))
    assert read(cache).status==503
    assert read(cache,('max_age_ms','255')).status==200
    clock[0]+=1
    assert read(cache,('max_age_ms','255')).status==503
    for params in [[('max_age_ms','0')], [('max_age_ms','1001')], [('max_age_ms','30'),('max_age_ms','20')],
                   [('wait_ms','2')], [('max_skew_ms','2')]]:
        response=read(cache,*params)
        assert response.status==400 and response.headers['Cache-Control']=='no-store'


def test_incomplete_inconsistent_future_and_over_skew_messages_are_ignored():
    cache=LatestCameraSet(CAMERAS,25,clock=lambda:NOW)
    stamp=NOW-40*NS
    invalid=[]
    msg=packet(stamp);msg.frames.pop();invalid.append(msg)
    msg=packet(stamp);msg.frames[0].camera_id='wrist';invalid.append(msg)
    msg=packet(stamp);msg.frames[0].image.data.clear();invalid.append(msg)
    msg=packet(stamp);msg.frames[0].image.header.frame_id='';invalid.append(msg)
    msg=packet(stamp);msg.frames[1].image.format='png';invalid.append(msg)
    msg=packet(stamp);msg.span_ns=2;invalid.append(msg)
    msg=packet(stamp);msg.header=header(stamp);invalid.append(msg)
    invalid.extend([packet(stamp, producer=''),packet(stamp, sequence=0),packet(NOW),packet(stamp, skew=27*NS)])
    for msg in invalid:
        cache.receive(msg)
        assert cache.latest(250*NS) is None


def test_restarted_producer_restarts_sequence_and_rejects_late_old_packets():
    cache=LatestCameraSet(CAMERAS,25,clock=lambda:NOW)
    cache.receive(packet(NOW-80*NS,7,'before'))
    first=cache.latest(250*NS)
    cache.receive(packet(NOW-75*NS,7,'before'))
    cache.receive(packet(NOW-90*NS,1,'delayed'))
    assert cache.latest(250*NS) is first
    cache.receive(packet(NOW-40*NS,1,'after'))
    replacement=cache.latest(250*NS)
    cache.receive(packet(NOW-20*NS,9,'before'))
    assert replacement.producer_id=='after' and cache.latest(250*NS) is replacement
    assert not cache.is_fresh(first,250*NS)


def test_remap_and_clock_step_do_not_resurrect_old_set():
    now=[NOW]
    cache=LatestCameraSet(CAMERAS,25,clock=lambda:now[0])
    cache.receive(packet(NOW-80*NS))
    before=cache.latest(250*NS)
    cache.clear_camera('forward',NOW-75*NS)
    assert not cache.is_fresh(before,250*NS)
    cache.receive(packet(NOW-78*NS,2))
    assert read(cache).status==503
    cache.receive(packet(NOW-30*NS,3))
    assert read(cache).status==200
    now[0]-=10**9
    assert read(cache).status==503
    cache.receive(packet(now[0]-40*NS,1,'new'))
    assert read(cache).status==200


def test_remap_during_off_thread_encoding_invalidates_response(monkeypatch):
    cache=LatestCameraSet(CAMERAS,25,clock=lambda:NOW)
    cache.receive(packet(NOW-20*NS))
    main_thread=threading.get_ident()
    encode=http._render_camera_set
    def during_encode(sample):
        assert threading.get_ident()!=main_thread
        body=encode(sample)
        cache.clear_camera('wrist', NOW)
        return body
    monkeypatch.setattr(http,'_render_camera_set',during_encode)
    assert read(cache).status==503
