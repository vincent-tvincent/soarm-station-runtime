"""Station-wide camera role assignment. Only an explicit save edits the profile."""
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

import yaml

from .policy_common import PolicyError, revision


def device_path(device):
    # OpenCV also accepts a V4L2 index in older profiles.
    return '/dev/video' + str(device) if isinstance(device, int) else device


def capture_capability(node):
    """Read udev's V4L capability probe without opening an active device."""
    try:
        number = node.stat().st_rdev
        record = Path('/run/udev/data') / f'c{os.major(number)}:{os.minor(number)}'
        for line in record.read_text(errors='replace').splitlines():
            if line.startswith('E:ID_V4L_CAPABILITIES='):
                return 'capture' in line.partition('=')[2].split(':')
    except OSError:
        pass
    return None


def capture_ports(configured):
    """Prefer stable port links. Identical USB cameras can share a by-id link."""
    ports = {}
    nodes = set()
    by_path = Path('/dev/v4l/by-path')
    by_id = Path('/dev/v4l/by-id')
    for source in [*sorted(configured), *sorted(by_path.glob('*-video-index0')), *sorted(by_id.glob('*-video-index0'))]:
        path = Path(source)
        node = path.resolve()
        present = re.fullmatch(r'/dev/video\d+', str(node)) is not None and node.is_char_device()
        if present:
            capable = capture_capability(node)
            if capable is False:
                present = False
            elif capable is None:
                present = str(path) in configured or 'usb' in path.name.lower()
        if str(path) not in configured and (not present or node in nodes):
            continue
        ports[str(path)] = {'device': str(path), 'available': present, 'node': node.name if present else ''}
        if present:
            nodes.add(node)
    return list(ports.values())


def profile_devices(document):
    return {c['id']: device_path(c['device']) for c in document.get('cameras', []) if c.get('backend') != 'mock'}


def save_devices(path, original, assignments):
    """Replace just the device scalars, including in flow-style or commented YAML."""
    source = original.decode('utf-8')
    expected = yaml.safe_load(source)
    cameras_node = dict((key.value, value) for key, value in yaml.compose(source).value)['cameras']
    edits = []
    for camera, node in zip(expected['cameras'], cameras_node.value, strict=True):
        role = camera['id']
        if role not in assignments or device_path(camera['device']) == assignments[role]:
            continue
        device = next((value for key, value in node.value if key.value == 'device'), None)
        if not isinstance(device, yaml.ScalarNode):
            raise ValueError('The profile needs an explicit device field for each physical camera.')
        edits.append((device.start_mark.index, device.end_mark.index, json.dumps(assignments[role])))
        camera['device'] = assignments[role]
    for start, end, replacement in sorted(edits, reverse=True):
        source = source[:start] + replacement + source[end:]
    if yaml.safe_load(source) != expected:
        raise ValueError('Cannot edit these YAML device assignments independently.')
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.camera-profile-', delete=False) as output:
        temporary = Path(output.name)
        try:
            os.fchmod(output.fileno(), path.stat().st_mode & 0o777)
            output.write(source.encode('utf-8'))
            output.flush()
            os.fsync(output.fileno())
            if path.read_bytes() != original:
                raise PolicyError('STALE_MAPPING', 'The profile changed. Refresh camera mapping.', 409)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


class CameraMapping:
    def __init__(self, runtime):
        self.runtime = runtime
        self.lock = threading.Lock()
        self.generation = 0

    def request(self, body=None):
        with self.lock:
            path = Path(self.runtime.config['_path'])
            original = path.read_bytes()
            saved = profile_devices(yaml.safe_load(original))
            physical = {role: camera for role, camera in self.runtime.cameras.items()
                        if camera.config.get('backend') != 'mock'}
            active = {role: device_path(camera.config['device']) for role, camera in physical.items()}
            if saved.keys() != active.keys():
                raise PolicyError('PROFILE_CHANGED', 'Camera roles changed on disk. Reload the station profile.', 409)
            ports = capture_ports(set(active.values()) | set(saved.values()))
            version = revision([self.runtime.boot, self.generation, revision(original)])
            changes = {}
            if body is not None:
                if body.get('revision') != version:
                    raise PolicyError('STALE_MAPPING', 'The mapping changed. Refresh before applying edits.', 409)
                action = body.get('action')
                if action == 'apply':
                    selected = body.get('assignments')
                    if not isinstance(selected, dict) or selected.keys() != active.keys():
                        raise ValueError('Choose one source for every physical camera role.')
                    allowed = {port['device'] for port in ports}
                    if any(not isinstance(source, str) or source not in allowed for source in selected.values()):
                        raise ValueError('Unknown camera source. Refresh the device list.')
                    if len({Path(source).resolve() for source in selected.values()}) != len(selected):
                        raise ValueError('Each source can be assigned to only one camera role.')
                    if selected != active:
                        # Policy admission holds this same lock when it claims camera inputs.
                        with self.runtime.policy_runtime.lock:
                            for arm in self.runtime.arms.values():
                                with arm.lock:
                                    if arm.op and arm.op.get('operation_type') == 'MODEL':
                                        raise PolicyError('CAMERAS_IN_USE', 'End the running policy before remapping cameras.', 409)
                            for role, source in selected.items():
                                if active[role] != source:
                                    changes[role] = time.time_ns()
                                    physical[role].set_device(source)
                        active = dict(selected)
                        self.generation += 1
                elif action == 'save':
                    if body.get('assignments') != active:
                        raise ValueError('Apply the draft and review the feeds before saving.')
                    if active != saved:
                        save_devices(path, original, active)
                        original = path.read_bytes()
                        saved = dict(active)
                else:
                    raise ValueError('Unknown camera mapping action.')
                version = revision([self.runtime.boot, self.generation, revision(original)])
            return {'revision': version, 'changed_at_ns': changes, 'active': active, 'saved': saved, 'sources': ports,
                    'labels': {role: camera.config.get('label', role) for role, camera in physical.items()}}
