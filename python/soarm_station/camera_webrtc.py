"""Read-only WebRTC camera previews sourced from the existing ROS JPEG cache."""
import asyncio
from fractions import Fraction
import time

import cv2
import numpy as np
from aiohttp import web
from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.exceptions import OperationError
from aiortc.mediastreams import MediaStreamError
from aiortc.sdp import SessionDescription
from av import VideoFrame

from .web_streams import fit_preview_frame, requested_preview_size


VIDEO_CLOCK = 90_000
VIDEO_TIME_BASE = Fraction(1, VIDEO_CLOCK)


def _decode(data, size):
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return None
    if size:
        image = fit_preview_frame(image, size)
    return VideoFrame.from_ndarray(image, format='bgr24')


class CameraVideoTrack(MediaStreamTrack):
    kind = 'video'

    def __init__(self, get_frame, size):
        super().__init__()
        self.get_frame = get_frame
        self.size = size
        self.last_stamp = None
        self.start_ns = None
        self.last_pts = -1

    async def recv(self):
        while self.readyState == 'live':
            sample = self.get_frame()
            if sample:
                data, stamp = sample
                if stamp != self.last_stamp and 0 <= time.time_ns() - stamp <= 2_000_000_000:
                    self.last_stamp = stamp
                    frame = await asyncio.to_thread(_decode, data, self.size)
                    if self.readyState != 'live':
                        break
                    if frame is not None and time.time_ns() - stamp <= 2_000_000_000:
                        now = time.monotonic_ns()
                        if self.start_ns is None:
                            self.start_ns = now
                        frame.pts = max(self.last_pts + 1, (now - self.start_ns) * VIDEO_CLOCK // 10**9)
                        self.last_pts = frame.pts
                        frame.time_base = VIDEO_TIME_BASE
                        return frame
            await asyncio.sleep(.015)
        raise MediaStreamError


def _offer(body):
    if not isinstance(body, dict) or body.get('type') != 'offer' or not isinstance(body.get('sdp'), str):
        raise web.HTTPBadRequest(text='Expected a receive-only video SDP offer')
    size = body.get('resolution')
    if size is not None and not isinstance(size, str):
        raise web.HTTPBadRequest(text='Invalid preview resolution')
    size = requested_preview_size({'resolution':size}) if size else None
    try:
        media = SessionDescription.parse(body['sdp']).media
    except (ValueError, AssertionError, KeyError, TypeError, IndexError) as error:
        raise web.HTTPBadRequest(text='Invalid video SDP offer') from error
    if (len(media) != 1 or media[0].kind != 'video' or media[0].direction != 'recvonly'
            or media[0].profile != 'UDP/TLS/RTP/SAVPF' or not media[0].port):
        raise web.HTTPBadRequest(text='Expected one receive-only WebRTC video track')
    return RTCSessionDescription(type='offer', sdp=body['sdp']), size


class CameraPeers:
    """Each peer owns one track. All pool mutations run on the gateway event loop."""

    def __init__(self, limit=32, connect_timeout=20.):
        self.peers = set()
        self.limit = limit
        self.connect_timeout = connect_timeout
        self.stopping = False

    async def negotiate(self, body, get_frame):
        offer, size = _offer(body)
        if self.stopping or len(self.peers) >= self.limit:
            raise web.HTTPServiceUnavailable(text='Camera preview sessions unavailable')
        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        self.peers.add(pc)
        track = CameraVideoTrack(get_frame, size)
        timeout = None

        @pc.on('connectionstatechange')
        async def state_changed():
            if pc.connectionState in ('failed', 'closed'):
                if timeout is not None:
                    timeout.cancel()
                if pc.connectionState == 'failed':
                    await pc.close()
                track.stop()
                self.peers.discard(pc)
            elif pc.connectionState == 'connected' and timeout is not None:
                timeout.cancel()

        def expire():
            if pc.connectionState != 'connected':
                asyncio.create_task(pc.close())

        try:
            async with asyncio.timeout(self.connect_timeout):
                await pc.setRemoteDescription(offer)
                pc.addTrack(track)
                await pc.setLocalDescription(await pc.createAnswer())
            # An HTTP client may disappear without completing the DTLS handshake.
            if pc.connectionState != 'connected':
                timeout = asyncio.get_running_loop().call_later(self.connect_timeout, expire)
            return {'type':'answer', 'sdp':pc.localDescription.sdp}
        except BaseException as error:
            track.stop()
            await pc.close()
            self.peers.discard(pc)
            if isinstance(error, (ValueError, OperationError, AssertionError, KeyError, TypeError, IndexError)):
                raise web.HTTPBadRequest(text='Incompatible camera SDP offer') from error
            raise

    async def close(self):
        self.stopping = True
        await asyncio.gather(*(pc.close() for pc in tuple(self.peers)))
        self.peers.clear()
