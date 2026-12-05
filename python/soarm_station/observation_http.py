"""Read-only, time-aligned observation requests for external clients."""
import asyncio
import base64
import json
import time

from aiohttp import web

_LIMITS = {
    'max_skew_ms': (25, 0, 100),
    'max_age_ms': (250, 1, 1000),
    'wait_ms': (0, 0, 1000),
}
_HEADERS = {'Cache-Control': 'no-store'}


def _parameters(query, limits=_LIMITS):
    for key in query:
        if key not in limits:
            raise ValueError(f'Unknown observation parameter: {key}')
    result = {}
    for key, (default, lower, upper) in limits.items():
        values = query.getall(key, [])
        if not values:
            result[key] = default
            continue
        raw = values[0]
        if (len(values) != 1 or not raw.isascii() or not raw.isdecimal()
                or len(raw) > 4 or not lower <= int(raw) <= upper):
            raise ValueError(f'{key} must be one integer from {lower} to {upper}')
        result[key] = int(raw)
    return result


def _error(status, reason):
    return web.json_response({'schema_version': 1, 'reason': reason}, status=status, headers=_HEADERS)


def _frame_json(camera_id, frame_id, stamp_ns, jpeg):
    return {'camera_id': camera_id, 'frame_id': frame_id, 'stamp_ns': str(stamp_ns),
            'format': 'jpeg', 'data_base64': base64.b64encode(jpeg).decode('ascii')}


def _render_camera_set(sample):
    return json.dumps({
        'schema_version': 1, 'producer_id': sample.producer_id, 'sequence': str(sample.sequence),
        'stamp_ns': str(sample.stamp_ns), 'span_ns': sample.span_ns,
        'frames': [_frame_json(*frame) for frame in sample.frames],
    }, separators=(',', ':')).encode('utf-8')


async def synchronized_camera_response(request, cache):
    try:
        settings = _parameters(request.query, {'max_age_ms': _LIMITS['max_age_ms']})
    except ValueError as exc:
        return _error(400, str(exc))
    max_age_ns = settings['max_age_ms'] * 1_000_000
    sample = cache.latest(max_age_ns)
    if sample is not None:
        body = await asyncio.to_thread(_render_camera_set, sample)
        if cache.is_fresh(sample, max_age_ns):
            return web.Response(body=body, content_type='application/json', headers=_HEADERS)
    return _error(503, 'No fresh synchronized camera set available')


def _render(buffer, prepare_publication, arm_id, skew_ns, age_ns, scoped_holds=None):
    sample = buffer.latest(arm_id, now_ns=time.time_ns(), max_skew_ns=skew_ns, max_age_ns=age_ns)
    if sample is None:
        return None
    frames = [
        _frame_json(camera_id, frame['frame_id'], frame['stamp_ns'], frame['jpeg'])
        for camera_id, frame in sample['cameras'].items()
    ]
    status = sample['arm_status']
    if scoped_holds is not None:
        status = scoped_holds.for_status(status)
    body = json.dumps({'schema_version': 1, 'arm_id': arm_id, 'stamp_ns': str(sample['stamp_ns']),
                       'span_ns': sample['span_ns'], 'frames': frames,
                       'joint_state': sample['joint_state'], 'arm_status': status},
                      separators=(',', ':'), allow_nan=False).encode('utf-8')
    publish = prepare_publication(arm_id, sample)
    # Encoding may overlap a camera remap, invalid feedback, restart, or expiry.
    if not buffer.is_current(arm_id, sample, now_ns=time.time_ns(), max_age_ns=age_ns):
        return None
    if publish is not None:
        publish()
    return body


async def observation_response(request, buffer, arm_ids, has_cameras, prepare_publication, scoped_holds=None):
    arm_id = request.match_info['arm_id']
    if arm_id not in arm_ids:
        return _error(404, 'Unknown arm')
    try:
        params = _parameters(request.query)
    except ValueError as exc:
        return _error(400, str(exc))
    if not has_cameras:
        return _error(503, 'No cameras configured for this observation')

    deadline = time.monotonic() + params['wait_ms'] / 1000
    while True:
        body = await asyncio.to_thread(_render, buffer, prepare_publication, arm_id,
                                       params['max_skew_ms'] * 1_000_000, params['max_age_ms'] * 1_000_000, scoped_holds)
        if body is not None:
            return web.Response(body=body, content_type='application/json', headers=_HEADERS)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _error(503, 'No complete observation within the requested skew and age limits')
        await asyncio.sleep(min(.01, remaining))
