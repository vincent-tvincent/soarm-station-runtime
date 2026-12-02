"""Real ICE/DTLS/SRTP peers using synthetic cached frames, with no robot hardware."""
import asyncio
import time

import cv2
import numpy as np
import pytest
from aiohttp import web

rtc = pytest.importorskip('aiortc')
from soarm_station.camera_webrtc import CameraPeers, CameraVideoTrack


def jpeg():
    image = np.full((80, 160, 3), 190, dtype=np.uint8)
    ok, encoded = cv2.imencode('.jpg', image)
    assert ok
    return encoded.tobytes()


async def offer(pc, direction='recvonly'):
    pc.addTransceiver('video', direction=direction)
    await pc.setLocalDescription(await pc.createOffer())
    return {'type':'offer', 'sdp':pc.localDescription.sdp, 'resolution':'160x120'}


def test_track_skips_stale_and_duplicate_sources_and_uses_selected_letterbox():
    async def run():
        data = jpeg()
        cached = (data, time.time_ns()-4_000_000_000)
        track = CameraVideoTrack(lambda:cached, (160,120))
        pending = asyncio.create_task(track.recv())
        await asyncio.sleep(.035)
        assert not pending.done()
        cached = (data, time.time_ns())
        first = await asyncio.wait_for(pending, 1)
        assert (first.width,first.height) == (160,120)
        pixels = first.to_ndarray(format='bgr24')
        assert not pixels[0].any() and pixels[60].mean() > 185
        pending = asyncio.create_task(track.recv())
        await asyncio.sleep(.035)
        assert not pending.done()
        cached = (data, time.time_ns())
        second = await asyncio.wait_for(pending, 1)
        assert second.pts > first.pts and second.time_base == first.time_base
        track.stop()
    asyncio.run(run())


def test_udp_video_negotiation_receives_multiple_frames_and_closes_peers(monkeypatch):
    # Both test endpoints reside in the same process, irrespective of LAN/VPN interfaces.
    monkeypatch.setattr('aioice.ice.get_host_addresses', lambda **kwargs: ['127.0.0.1'])
    async def run():
        pc = rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
        pool = CameraPeers(limit=1)
        data = jpeg()
        try:
            original = await offer(pc)
            # Model a fresh camera capture every 50ms, regardless of consumer polls.
            answer = await pool.negotiate(original, lambda:(data, time.time_ns()//50_000_000*50_000_000))
            assert 'a=sendonly' in answer['sdp']
            candidates=[line for line in answer['sdp'].splitlines() if line.startswith('a=candidate:')]
            assert candidates and all(line.split()[2].lower()=='udp' for line in candidates)
            with pytest.raises(web.HTTPServiceUnavailable):
                await pool.negotiate(original, lambda:None)
            await pc.setRemoteDescription(rtc.RTCSessionDescription(**answer))
            track=pc.getReceivers()[0].track
            first=await asyncio.wait_for(track.recv(),8)
            last=await asyncio.wait_for(track.recv(),3)
            assert last.pts>first.pts
            assert (last.width,last.height)==(160,120) and pc.connectionState=='connected'
            await pc.close()
            async with asyncio.timeout(4):
                while pool.peers:await asyncio.sleep(.025)
        finally:
            await pc.close()
            await pool.close()
    asyncio.run(run())


def test_incompatible_offers_and_abandoned_negotiations_do_not_keep_peer_slots(monkeypatch):
    monkeypatch.setattr('aioice.ice.get_host_addresses', lambda **kwargs: ['127.0.0.1'])
    async def run():
        sender=rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
        viewer=rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
        pool=CameraPeers(limit=1,connect_timeout=.8)
        try:
            with pytest.raises(web.HTTPBadRequest):
                await pool.negotiate(await offer(sender,'sendrecv'),lambda:None)
            assert not pool.peers
            valid=await offer(viewer)
            with pytest.raises(web.HTTPBadRequest):
                await pool.negotiate({**valid,'resolution':[]},lambda:None)
            await pool.negotiate(valid,lambda:None)
            assert pool.peers
            async with asyncio.timeout(4):
                while pool.peers:await asyncio.sleep(.025)
        finally:
            await sender.close()
            await viewer.close()
            await pool.close()
    asyncio.run(run())
