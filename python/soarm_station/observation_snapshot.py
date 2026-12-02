"""Match timestamped observations on demand without coupling their producers."""
from bisect import bisect_left, bisect_right
from copy import deepcopy
from math import isfinite
from operator import itemgetter
from threading import Lock
import time


_MAX_FRAMES = 32
_CAMERA_BYTES = 16 * 1024 * 1024
_TOTAL_CAMERA_BYTES = 64 * 1024 * 1024
_stamp = itemgetter(0)


class _History:
    def __init__(self, count, byte_limit=None):
        self.count = count
        self.byte_limit = byte_limit
        self.clear()

    def clear(self, cutoff=0):
        self.samples = []
        self.cutoff = cutoff
        self.last_stamp = 0
        self.byte_count = 0

    def accepts(self, stamp):
        return stamp >= self.cutoff and stamp > self.last_stamp

    def append(self, stamp, value):
        self.last_stamp = stamp
        self.samples.append((stamp, value))
        if self.byte_limit is not None:
            self.byte_count += len(value['jpeg'])
        while len(self.samples) > self.count or (
                self.byte_limit is not None and self.byte_count > self.byte_limit):
            _, old = self.samples.pop(0)
            if self.byte_limit is not None:
                self.byte_count -= len(old['jpeg'])


class _Arm:
    def __init__(self):
        self.joints = _History(128)
        self.status = _History(32)
        self.identity = None
        self.valid = False
        self.generation = 0
        self.cutoff = 0

    def invalidate(self, stamp):
        self.generation += 1
        self.cutoff = stamp
        self.joints.clear(stamp)
        self.status.clear(stamp)


def _select(streams, earliest, now, skew):
    """Maximize the oldest stamp, then minimize the full span and center each stream."""
    stamps = []
    for stream in streams:
        index = bisect_right(stream, now, key=_stamp) - 1
        if index < 0:
            return None
        stamps.append(stream[index][0])

    while True:
        oldest = min(stamps)
        if oldest < earliest:
            return None
        ceiling = oldest + skew
        if max(stamps) <= ceiling:
            break
        # No set containing the oldest available stream can use a stamp above
        # this ceiling. Jump over those stamps instead of enumerating tuples.
        for i, stamp in enumerate(stamps):
            if stamp > ceiling:
                index = bisect_right(streams[i], ceiling, key=_stamp) - 1
                if index < 0:
                    return None
                stamps[i] = streams[i][index][0]

    first = [bisect_left(stream, oldest, key=_stamp) for stream in streams]
    newest = max(stream[index][0] for stream, index in zip(streams, first))
    midpoint = (oldest + newest) // 2
    selected = []
    for stream, index in zip(streams, first):
        right = bisect_left(stream, midpoint, lo=index, key=_stamp)
        left = max(index, right - 1)
        if (right < len(stream) and stream[right][0] <= newest
                and abs(stream[right][0] - midpoint) < abs(stream[left][0] - midpoint)):
            left = right
        selected.append(stream[left])
    return midpoint, newest - oldest, selected


def _valid_joints(msg):
    names, positions = msg.get('name'), msg.get('position')
    if not names or not positions or len(names) != len(positions):
        return False
    if any(not isinstance(n, str) or not n for n in names) or len(set(names)) != len(names):
        return False
    for key in ('position', 'velocity', 'effort'):
        values = msg.get(key, [])
        if values and (len(values) != len(names) or not all(isfinite(v) for v in values)):
            return False
    return True


class ObservationBuffer:
    """Bounded, non-consuming history of source-stamped images and measured arm state."""

    def __init__(self, camera_ids, arm_ids):
        ids = tuple(camera_ids)
        per_camera = min(_CAMERA_BYTES, _TOTAL_CAMERA_BYTES // max(1, len(ids)))
        self._cameras = {key: _History(_MAX_FRAMES, per_camera) for key in ids}
        self._arms = {key: _Arm() for key in arm_ids}
        self._lock = Lock()
        self._generation = 0
        self._wall_ns = 0

    def _check_clock(self):
        wall = time.time_ns()
        if wall < self._wall_ns:
            # All timestamps come from the same host. A wall-clock step back
            # invalidates old high-water marks and all earlier comparisons.
            self._generation += 1
            for history in self._cameras.values():
                history.clear()
            self._arms = {key: _Arm() for key in self._arms}
        self._wall_ns = wall
        return wall

    def add_camera(self, camera_id, stamp_ns, frame_id, jpeg_bytes):
        with self._lock:
            wall = self._check_clock()
            h = self._cameras.get(camera_id)
            if h is None or stamp_ns > wall or not h.accepts(stamp_ns) or not jpeg_bytes:
                return
            h.append(stamp_ns, {'frame_id': frame_id, 'jpeg': bytes(jpeg_bytes)})

    def clear_camera(self, camera_id, cutoff_ns):
        with self._lock:
            self._check_clock()
            h = self._cameras.get(camera_id)
            if h is not None and cutoff_ns > h.cutoff:
                self._generation += 1
                # The acknowledgement may follow frames from the new binding.
                index = bisect_left(h.samples, cutoff_ns, key=_stamp)
                h.samples = h.samples[index:]
                h.byte_count = sum(len(value['jpeg']) for _, value in h.samples)
                h.cutoff = cutoff_ns

    def add_joints(self, arm_id, stamp_ns, joint_dict):
        with self._lock:
            wall = self._check_clock()
            arm = self._arms.get(arm_id)
            if arm is None or stamp_ns > wall or not arm.joints.accepts(stamp_ns):
                return
            if not _valid_joints(joint_dict):
                arm.generation += 1
                arm.joints.clear(stamp_ns + 1)
                return
            arm.joints.append(stamp_ns, deepcopy(joint_dict))

    def add_status(self, arm_id, stamp_ns, status_dict):
        with self._lock:
            wall = self._check_clock()
            arm = self._arms.get(arm_id)
            if arm is None or stamp_ns > wall or not arm.status.accepts(stamp_ns):
                return
            identity = (status_dict.get('runtime_boot_id'), status_dict.get('controller_session'))
            age_ms = status_dict.get('feedback_age_ms', 0)
            valid = (all(isinstance(key, str) and key for key in identity)
                     and isinstance(age_ms, int) and age_ms >= 0
                     and all(isfinite(status_dict[k]) for k in ('gripper_percent', 'measured_hz') if k in status_dict)
                     and status_dict.get('arm_id', arm_id) == arm_id
                     and status_dict.get('feedback_valid') is True)
            if arm.identity is not None and (identity != arm.identity or valid != arm.valid):
                # JointState has no session identifier. Refuse pre-transition
                # stamps even when a delayed old joint message arrives afterward.
                arm.invalidate(stamp_ns)
            arm.identity, arm.valid = identity, valid
            if valid:
                arm.status.append(stamp_ns, deepcopy(status_dict))
            else:
                arm.status.last_stamp = stamp_ns

    def latest(self, arm_id, *, now_ns, max_skew_ns, max_age_ns):
        with self._lock:
            self._check_clock()
            arm = self._arms.get(arm_id)
            if arm is None or not arm.valid or not self._cameras:
                return None
            earliest = max(now_ns - max_age_ns, arm.cutoff, *(h.cutoff for h in self._cameras.values()))
            # Status headers represent publication. Also check the supplied age
            # of the measured feedback before treating the status as fresh.
            statuses = [(stamp, value) for stamp, value in arm.status.samples
                        if stamp - value.get('feedback_age_ms', 0) * 1_000_000 >= earliest]
            streams = [h.samples for h in self._cameras.values()] + [arm.joints.samples, statuses]
            chosen = _select(streams, earliest, now_ns, max_skew_ns)
            if chosen is None:
                return None
            midpoint, span, selected = chosen
            joint_stamp, joint = selected[-2]
            status_stamp, status = selected[-1]
            cameras = {key: {'stamp_ns': stamp, **image}
                       for key, (stamp, image) in zip(self._cameras, selected)}
            return {'stamp_ns': midpoint, 'span_ns': span, 'cameras': cameras,
                    'joint_stamp_ns': joint_stamp, 'joint_state': deepcopy(joint),
                    'status_stamp_ns': status_stamp, 'arm_status': deepcopy(status),
                    '_generation': (self._generation, arm.generation, arm_id)}

    def is_current(self, arm_id, snapshot, *, now_ns, max_age_ns):
        """Check freshness and invalidations again after encoding outside the lock."""
        with self._lock:
            self._check_clock()
            arm = self._arms.get(arm_id)
            if (arm is None or not arm.valid or snapshot['_generation'] !=
                    (self._generation, arm.generation, arm_id)):
                return False
            stamps = [frame['stamp_ns'] for frame in snapshot['cameras'].values()]
            status_stamp = snapshot['status_stamp_ns']
            stamps.extend([snapshot['joint_stamp_ns'], status_stamp,
                           status_stamp - snapshot['arm_status'].get('feedback_age_ms', 0) * 1_000_000])
            return max(stamps) <= now_ns and min(stamps) >= now_ns - max_age_ns
