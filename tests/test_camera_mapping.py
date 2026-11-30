import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from soarm_station.camera_mapping import CameraMapping
from soarm_station.policy_common import PolicyError


class Source:
    def __init__(self, role, device):
        self.config = {'id':role, 'device':device}
        self.changes = []

    def set_device(self, device):
        if self.config['device'] != device:
            self.changes.append(device)
            self.config['device'] = device


@pytest.fixture
def station(tmp_path, monkeypatch):
    path = tmp_path / 'profile.yaml'
    path.write_text('# Station profile\ncameras:\n  - {id: forward, device: /ports/F, fps: 30} # forward\n'
                    '  - {id: wrist, device: /ports/W}\n  - {id: sim, backend: mock}\narms: []\n')
    sources = {'forward':Source('forward','/ports/F'), 'wrist':Source('wrist','/ports/W')}
    ports = [{'device':p, 'node':'', 'available':p != '/ports/F'} for p in ['/ports/F','/ports/W','/ports/new']]
    monkeypatch.setattr('soarm_station.camera_mapping.capture_ports', lambda _: ports)
    arm = SimpleNamespace(lock=threading.Lock(), op=None)
    runtime = SimpleNamespace(config={'_path':str(path)}, cameras=sources, boot='boot1',
                              arms={'arm':arm}, policy_runtime=SimpleNamespace(lock=threading.Lock()))
    return CameraMapping(runtime), path


def change(mapping, state, action, assignments):
    return mapping.request({'revision':state['revision'], 'action':action, 'assignments':assignments})


def test_apply_and_save_are_separate_and_surgical(station):
    mapping, path = station
    original = path.read_bytes()
    first = mapping.request()
    swapped = {'forward':'/ports/W', 'wrist':'/ports/new'}
    temporary = change(mapping, first, 'apply', swapped)
    assert temporary['active'] == swapped and temporary['saved'] == first['active']
    assert path.read_bytes() == original
    with pytest.raises(PolicyError, match='Refresh'):
        change(mapping, first, 'save', swapped)
    with pytest.raises(ValueError, match='Apply'):
        change(mapping, temporary, 'save', first['active'])
    change(mapping, temporary, 'save', swapped)
    assert mapping.request()['saved'] == swapped
    assert path.read_text() == original.decode().replace('/ports/F','"/ports/W"').replace('device: /ports/W','device: "/ports/new"')
    assert yaml.safe_load(path.read_text())['cameras'][0]['fps'] == 30


@pytest.mark.parametrize('invalid', [
    {'forward':'/ports/W','wrist':'/ports/W'}, {'forward':'/ports/F'},
    {'forward':'/etc/passwd','wrist':'/ports/W'}, {'forward':None,'wrist':'/ports/W'},
])
def test_invalid_draft_never_switches_one_role(station, invalid):
    mapping, _ = station
    old = mapping.request()
    with pytest.raises(ValueError):
        change(mapping, old, 'apply', invalid)
    assert mapping.request() == old


def test_external_profile_edit_and_policy_use(station):
    mapping, path = station
    old = mapping.request()
    path.write_text(path.read_text() + '# operator edit\n')
    with pytest.raises(PolicyError, match='Refresh'):
        change(mapping, old, 'apply', old['active'])
    first = mapping.request()
    mapping.runtime.arms['arm'].op = {'operation_type':'MODEL'}
    with pytest.raises(PolicyError, match='running policy'):
        change(mapping, first, 'apply', {'forward':'/ports/new', 'wrist':'/ports/W'})
    assert mapping.request() == first


def test_legacy_index_survives_saving_another_role(station):
    mapping, path = station
    path.write_text(path.read_text().replace('/ports/F', '0'))
    mapping.runtime.cameras['forward'].config['device'] = 0
    import soarm_station.camera_mapping as module
    from unittest.mock import patch
    def inventory(configured):
        return [{'device':p, 'node':'', 'available':True} for p in configured | {'/ports/new'}]
    with patch.object(module, 'capture_ports', inventory):
        first = mapping.request()
        selected = dict(first['active'], wrist='/ports/new')
        current = change(mapping, first, 'apply', selected)
        change(mapping, current, 'save', selected)
    assert yaml.safe_load(path.read_text())['cameras'][0]['device'] == 0


def test_detect_new_index_zero_ports_without_listing_aliases_twice(tmp_path, monkeypatch):
    from soarm_station.camera_mapping import capture_ports
    paths = tmp_path/'by-path'
    ids = tmp_path/'by-id'
    paths.mkdir()
    ids.mkdir()
    known = paths/'usb-one-video-index0'
    new = paths/'usb-two-video-index0'
    missing = paths/'unplugged-video-index0'
    known.symlink_to('/dev/video8')
    new.symlink_to('/dev/video11')
    (paths/'usb-two-video-index1').symlink_to('/dev/video12')
    (ids/'shared-serial-video-index0').symlink_to('/dev/video11')
    (paths/'platform-codec-video-index0').symlink_to('/dev/video19')
    (paths/'platform-pisp-video-index0').symlink_to('/dev/video28')
    monkeypatch.setattr('soarm_station.camera_mapping.capture_capability',
                        lambda node: node.name not in ('video19', 'video28'))
    glob = Path.glob
    def links(path, pattern):
        directory = {'/dev/v4l/by-path':paths, '/dev/v4l/by-id':ids}.get(str(path), path)
        return glob(directory, pattern)
    monkeypatch.setattr(Path, 'glob', links)
    monkeypatch.setattr(Path, 'is_char_device', lambda path: path.name in ('video8','video11','video12','video19','video28'))
    ports = {item['device']:item for item in capture_ports({str(known),str(missing)})}
    assert set(ports) == {str(known),str(missing),str(new)}
    assert ports[str(new)]['available'] and not ports[str(missing)]['available']
