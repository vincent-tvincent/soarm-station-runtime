"""Dashboard-side, bounded observations of admitted trajectories; no motor writes."""
import math
import threading
import time
from collections import deque

from .ipc import Client


SCOPE_KEYS = ('arm_id', 'runtime_boot_id', 'controller_session', 'operation_id', 'operation_epoch')
MAX_POINTS = 2048
MAX_GAP_NS = 500_000_000
SAMPLE_PERIOD_S = .1


class WaypointProgress:
    """Only matching fresh encoder samples can retire observed, eligible waypoints."""
    def __init__(self, config, positions):
        self.names = [joint['name'] for joint in config['joints']]
        self.tolerances = [joint.get('goal_tolerance_rad', .03) for joint in config['joints']]
        if not 2 <= len(positions) <= 257:
            raise ValueError('Expected an admitted seed and body joint waypoints')
        self.targets = [self.pose(q) for q in positions[1:]]
        self.observed = {}
        self.reached = set()

    def pose(self, q):
        if set(q) != set(self.names):
            raise ValueError('Expected complete named joint waypoint')
        values = [q[name] for name in self.names]
        if any(type(v) not in (int,float) or not math.isfinite(v) for v in values):
            raise ValueError('Expected finite waypoint pose')
        return values

    def eligible(self, count, confirmed_ns):
        if type(count) is not int or not 0 <= count <= len(self.targets):
            raise ValueError('Invalid native eligible waypoint count')
        current = count-1
        # Record only the segment observed to be open now. Keep observed
        # predecessors eligible while the plant catches up, even through more
        # than one short segment. Never synthesize eligibility for skipped ones.
        if current>=0 and current>max(self.reached,default=-1):
            self.observed.setdefault(current, confirmed_ns)

    def sample(self, stamp, q):
        pose = self.pose(q)
        matched = [index for index, after in self.observed.items()
                   if stamp >= after and all(abs(v-target) <= tol for v,target,tol in
                                             zip(pose, self.targets[index], self.tolerances))]
        if matched:
            # One measurement certifies at most one occurrence. A later match
            # supersedes earlier missed targets; never backfill a repeated pose.
            last = max(matched)
            self.reached.add(last)
            self.observed = {i:t for i,t in self.observed.items() if i>last}


class ArmTrail:
    def __init__(self, scope, revision, first_stamp, progress=None):
        self.progress = progress
        self.scope = scope
        self.revision = revision
        self.first_stamp = first_stamp
        self.stamp = 0
        self.points = deque(maxlen=MAX_POINTS)
        self.gap = True
        self.reference = None

    def interrupted(self):
        if self.progress:self.progress.observed.clear()
        self.gap = True
        self.reference = None

    def append(self, stamp, point, reference):
        if stamp < self.first_stamp or stamp <= self.stamp:
            return
        split = self.gap or stamp-self.stamp > MAX_GAP_NS
        self.points.append((split, point))
        self.stamp = stamp
        self.reference = reference
        self.gap = False

    def view(self, now_ns):
        segments = []
        for split, point in self.points:
            if split or not segments:
                segments.append([])
            segments[-1].append(point)
        fresh = self.stamp and not self.gap and 0 <= now_ns-self.stamp <= MAX_GAP_NS
        return {'measured_segments_m': segments, 'reference_geometry': self.reference if fresh else None,
                'reached_waypoint_indices': sorted(self.progress.reached) if self.progress else []}


def active_scope(state):
    if (not state.get('permission') or not state.get('operation_id')
            or state.get('operation_type') not in ('DIRECT','TRAJECTORY')
            or state.get('phase') not in ('READY','ACTIVE','PREPARING','PAUSED')):
        return None
    if not all(isinstance(state.get(k),str) and state[k] for k in SCOPE_KEYS[:-1]):
        return None
    if type(state.get('operation_epoch')) is not int:
        return None
    return {k:state[k] for k in SCOPE_KEYS}


class TrajectoryObserver:
    def __init__(self, socket, states, model):
        self.client = Client(socket, timeout_s=.5)
        self.states = states
        self.model = model
        self.trails = {}
        self.direct_without_path = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name='dashboard-trajectory-observer', daemon=True)

    def close(self):
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join()
        self.client.close()

    def run(self):
        while not self.stop.is_set():
            started = time.monotonic()
            self.poll()
            self.stop.wait(max(0., SAMPLE_PERIOD_S-(time.monotonic()-started)))

    def poll(self):
        states = self.states()
        scopes = {arm:scope for arm,state in states.items() if (scope:=active_scope(state))}
        with self.lock:
            for arm,trail in list(self.trails.items()):
                if scopes.get(arm) != trail.scope:
                    del self.trails[arm]
        self.direct_without_path = {arm:s for arm,s in self.direct_without_path.items() if scopes.get(arm)==s}
        active = {arm:s for arm,s in scopes.items() if self.direct_without_path.get(arm)!=s}
        if not active:
            return
        try:
            # One existing native snapshot serves all observed arms. The status hint
            # avoids any IPC while idle; the owner below establishes scope/revision.
            snapshots = self.client.call('snapshot')['arms']
        except (OSError, EOFError, KeyError, ValueError):
            with self.lock:
                for trail in self.trails.values():trail.interrupted()
            return
        for arm,scope in active.items():
            try:
                self.observe(arm, scope, snapshots.get(arm, {}))
            except (OSError, EOFError, KeyError, ValueError, TypeError):
                with self.lock:
                    if arm in self.trails:self.trails[arm].interrupted()

    def observe(self, arm, scope, sample):
        if active_scope(sample) != scope:
            with self.lock:self.trails.pop(arm, None)
            return
        trail = self.trails.get(arm)
        known = trail.revision if trail is not None and trail.scope==scope else None
        plan = self.client.call('trajectory_path', arm_id=arm, scope=scope, known_revision=known)
        if plan['state'] == 'none':
            with self.lock:self.trails.pop(arm, None)
            if sample['operation_type']=='DIRECT':
                # Sampled direct streams never acquire an admitted waypoint path.
                self.direct_without_path[arm]=scope
            return
        if plan.get('scope') != scope or plan['state'] not in ('active', 'unchanged'):
            with self.lock:self.trails.pop(arm, None)
            return
        if known is None or plan['revision'] != known:
            # The sample was acquired before this read proved which path was
            # current. First accept an encoder acquisition *after* the proof.
            first_stamp = time.time_ns()
            progress = None
            if plan.get('operation_type')=='TRAJECTORY' and plan.get('path_space')=='joint':
                progress = WaypointProgress(self.model(arm).config, plan['positions'])
                progress.eligible(plan['eligible_waypoint_count'], first_stamp)
            with self.lock:self.trails[arm] = ArmTrail(scope, plan['revision'], first_stamp, progress)
            return
        stamp = sample['time_ns']
        if type(stamp)!=int or not 0 <= time.time_ns()-stamp <= 150_000_000 or not 0 <= sample['age_ms'] <= 150:
            with self.lock:trail.interrupted()
            return
        if sample['phase'] not in ('ACTIVE','READY') or sample.get('hold_pending'):
            with self.lock:trail.interrupted()
            return
        if stamp < trail.first_stamp or stamp <= trail.stamp:
            return
        model = self.model(arm)
        # Read-only URDF projection, outside the observer lock and motor process.
        point = model.fk(sample['positions'], sample['gripper'])['position_m']
        reference = None
        ref = sample.get('reference_positions')
        jaw = sample.get('reference_gripper')
        if ref is not None and type(jaw) in (int,float) and math.isfinite(jaw):
            try:reference = model.fk(ref, jaw)
            except ValueError:pass  # Retain the valid encoder sample independently.
        with self.lock:
            if trail.progress:
                if stamp-trail.stamp > MAX_GAP_NS and trail.stamp:
                    trail.interrupted()
                trail.progress.eligible(plan['eligible_waypoint_count'], time.time_ns())
                trail.progress.sample(stamp, sample['positions'])
            trail.append(stamp, point, reference)

    def view(self, arm, scope, revision):
        with self.lock:
            trail = self.trails.get(arm)
            if trail is not None and trail.scope==scope and trail.revision==revision:
                return trail.view(time.time_ns())
            return {'measured_segments_m': [], 'reference_geometry': None, 'reached_waypoint_indices': []}
