"""Camera snapshot contracts. All images are generated in memory."""
import asyncio
import runpy
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from aiohttp import web


@pytest.fixture
def jpeg():
    image = np.zeros((240, 320, 3), dtype=np.uint8)
    ok, data = cv2.imencode('.jpg', image)
    assert ok
    return data.tobytes()


def request(size=None, role='wrist'):
    return SimpleNamespace(match_info={'id':role}, query={} if size is None else {'resolution':size})


def dimensions(data):
    h, w = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR).shape[:2]
    return w, h


def test_historical_snapshot_sizes_keep_reference_metadata(jpeg):
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'preview-dashboard.py'
    preview = runpy.run_path(str(script))['Preview']
    owner = SimpleNamespace(image_bytes=lambda _: (jpeg, {'reference_date':'2026-11-08'}))
    raw = asyncio.run(preview.image(owner, request()))
    assert raw.body == jpeg
    sized = asyncio.run(preview.image(owner, request('160x120')))
    assert dimensions(sized.body) == (160, 120)
    assert sized.headers['X-Source-Time-Ns'] == '0'
    assert sized.headers['X-SO-Arm-Preview'] == 'historical-reference-not-live'
    assert sized.headers['Cache-Control'] == 'no-store'


@pytest.fixture
def dashboard():
    return pytest.importorskip('soarm_station_system.dashboard_node', exc_type=ImportError)


def test_live_snapshot_resizes_off_loop_and_preserves_source_timestamp(dashboard, jpeg, monkeypatch):
    stamp = time.time_ns()
    owner = SimpleNamespace(images={'wrist':(jpeg, stamp)},camera_cutoffs={})
    main_thread = threading.get_ident()
    resize = dashboard.fixed_preview
    def checked_resize(data, size):
        assert threading.get_ident() != main_thread
        return resize(data, size)
    monkeypatch.setattr(dashboard, 'fixed_preview', checked_resize)
    for size in ('160x120','320x240','480x360','640x480'):
        response = asyncio.run(dashboard.DashboardNode.image(owner,request(size)))
        assert dimensions(response.body) == tuple(map(int, size.split('x')))
        assert response.content_type == 'image/jpeg'
        assert response.headers['X-Source-Time-Ns'] == str(stamp)
        assert response.headers['Cache-Control'] == 'no-store'
    with pytest.raises(web.HTTPBadRequest):
        asyncio.run(dashboard.DashboardNode.image(owner, request('9999x9999')))


def test_missing_stale_and_displaced_frames_never_look_live(dashboard, jpeg, monkeypatch):
    owner = SimpleNamespace(config={'cameras':[{'id':'wrist'}]}, images={}, camera_cutoffs={})
    image = dashboard.DashboardNode.image
    with pytest.raises(web.HTTPNotFound):
        asyncio.run(image(owner,request('160x120','unknown')))
    with pytest.raises(web.HTTPServiceUnavailable) as missing:
        asyncio.run(image(owner,request('160x120')))
    assert missing.value.headers['Cache-Control']=='no-store'
    old = time.time_ns()-3_000_000_000
    owner.images['wrist'] = jpeg,old
    with pytest.raises(web.HTTPServiceUnavailable) as stale:
        asyncio.run(image(owner,request('160x120')))
    assert 'stale' in stale.value.text and stale.value.headers['X-Source-Time-Ns']==str(old)
    raw = asyncio.run(image(owner,request()))
    assert raw.body==jpeg and raw.headers['X-Source-Time-Ns']==str(old)
    fresh = time.time_ns()
    owner.images['wrist'] = jpeg,fresh
    def invalidate(data, size):
        owner.camera_cutoffs['wrist'] = fresh+1
        return data
    monkeypatch.setattr(dashboard,'fixed_preview',invalidate)
    with pytest.raises(web.HTTPServiceUnavailable):
        asyncio.run(image(owner,request('160x120')))
