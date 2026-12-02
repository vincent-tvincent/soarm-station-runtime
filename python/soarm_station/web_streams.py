"""Read-only camera WebSocket fan-out with an owned receive/close lifecycle."""
import asyncio

from aiohttp import web,WSMsgType


PREVIEW_SIZES = {f'{width}x{height}': (width, height)
                 for width, height in ((160, 120), (320, 240), (480, 360), (640, 480))}


def requested_preview_size(query):
    size = query.get('resolution')
    if size is None:
        return None
    if size not in PREVIEW_SIZES:
        raise web.HTTPBadRequest(text='Unsupported camera preview resolution')
    return PREVIEW_SIZES[size]


def fit_preview_frame(frame, size):
    """Fit a decoded BGR image inside a preview without changing its aspect ratio."""
    import cv2
    height, width = frame.shape[:2]
    out_width, out_height = size
    if (width, height) == size:
        return frame
    scale = min(out_width / width, out_height / height)
    w, h = min(out_width, max(1, round(width * scale))), min(out_height, max(1, round(height * scale)))
    resized = cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
    dx, dy = out_width - w, out_height - h
    if dx or dy:
        resized = cv2.copyMakeBorder(resized, dy//2, dy-dy//2, dx//2, dx-dx//2, cv2.BORDER_CONSTANT)
    return resized


def fixed_preview(data, size):
    """Keep the full field of view and return exactly the selected output size."""
    import cv2
    import numpy as np
    frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        return None
    resized = fit_preview_frame(frame, size)
    if resized is frame:
        return data
    ok, encoded = cv2.imencode('.jpg', resized, [cv2.IMWRITE_JPEG_QUALITY, 65])
    return encoded.tobytes() if ok else None


def compact_preview(data):
    """Encode a smaller copy for this viewer. Native frames retain their original resolution."""
    if len(data) < 12000:
        return data
    import cv2
    import numpy as np
    frame = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_REDUCED_COLOR_2)
    if frame is None:
        return data
    ok, preview = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 60])
    return preview.tobytes() if ok and preview.nbytes < len(data) else data


async def stream_camera_frames(request,get_frame,stopping,*,fps=30,heartbeat=10,
                               send_timeout=2.,close_timeout=1.):
    """Stream the existing (JPEG bytes, source identity) cache; never open a camera.

    Receiving concurrently handles client PING/CLOSE frames and lets aiohttp's
    protocol lifecycle finish. JPEGs do not need per-message deflate. A slow or
    disconnected viewer cannot retain this task indefinitely.
    """
    if fps<=0 or send_timeout<=0 or close_timeout<=0:
        raise ValueError('Positive camera stream timing values required')
    query = getattr(request, 'query', {})
    fixed_size = requested_preview_size(query)
    ws=web.WebSocketResponse(protocols=['soarm_station'],max_msg_size=1024,
                             heartbeat=heartbeat,compress=False)
    await ws.prepare(request)

    paced = query.get('delivery') == 'latest'
    ready_for_frame = True
    compact = False
    fast_replies = 0
    sent_at = None
    clock = asyncio.get_running_loop().time

    async def receive_control():
        nonlocal ready_for_frame, compact, fast_replies, sent_at
        while not ws.closed:
            message=await ws.receive()
            if message.type in (WSMsgType.CLOSE,WSMsgType.CLOSING,WSMsgType.CLOSED,WSMsgType.ERROR):
                return
            if (paced and message.type == WSMsgType.TEXT and message.data == 'next'
                    and sent_at is not None):
                turnaround = clock() - sent_at
                fast_replies = fast_replies + 1 if turnaround < .12 else 0
                if turnaround > .25:
                    compact = True
                elif fast_replies >= 8:
                    compact = False
                sent_at = None
                ready_for_frame = True

    receiver=asyncio.create_task(receive_control())
    last=None
    try:
        while not ws.closed and not stopping() and not receiver.done():
            frame=get_frame() if ready_for_frame else None
            if frame and frame[1]!=last:
                data = frame[0]
                if fixed_size:
                    data = await asyncio.to_thread(fixed_preview, data, fixed_size)
                    if data is None:
                        last = frame[1]
                        continue
                elif paced and compact:
                    data = await asyncio.to_thread(compact_preview, data)
                if paced:
                    ready_for_frame = False
                    sent_at = clock()
                await asyncio.wait_for(ws.send_bytes(data,compress=0),timeout=send_timeout)
                last=frame[1]
            await asyncio.wait((receiver,),timeout=1/fps)
    except (ConnectionError,asyncio.TimeoutError):
        # Normal viewer disconnect or bounded slow-viewer shutdown, not a
        # camera/device failure and not a reason to log an HTTP-handler error.
        pass
    finally:
        receiver.cancel()
        await asyncio.gather(receiver,return_exceptions=True)
        try:
            await asyncio.wait_for(ws.close(drain=False),timeout=close_timeout)
        except (ConnectionError,asyncio.TimeoutError):
            transport=request.transport
            if transport is not None:transport.close()
    return ws
