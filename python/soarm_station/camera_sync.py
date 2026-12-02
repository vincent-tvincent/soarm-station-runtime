"""One-use timestamp matching for independently captured camera frames."""
from collections import deque


# The capture publisher also discards samples older than half a second.
MAX_SOURCE_AGE_NS = 500_000_000
MAX_FRAMES_PER_CAMERA = 16
MAX_BYTES_PER_CAMERA = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024


class _CameraQueue:
    def __init__(self):
        self.frames = deque()
        self.bytes = 0
        self.last_stamp = 0

    def pop(self):
        stamp, size, frame = self.frames.popleft()
        self.bytes -= size
        return stamp, frame

    def append(self, stamp, size, frame, byte_limit):
        self.last_stamp = stamp
        if size > byte_limit:
            return
        self.frames.append((stamp, size, frame))
        self.bytes += size
        while len(self.frames) > MAX_FRAMES_PER_CAMERA or self.bytes > byte_limit:
            self.pop()


class CameraFrameMatcher:
    """Callbacks are serialized by the owning ROS node's default callback group."""

    def __init__(self, camera_ids, max_skew_ns):
        self.queues = {key: _CameraQueue() for key in camera_ids}
        self.skew = max_skew_ns
        self.byte_limit = min(MAX_BYTES_PER_CAMERA, MAX_TOTAL_BYTES // max(1, len(self.queues)))
        self.last_now = 0

    def add(self, camera_id, stamp_ns, frame, *, size, now_ns):
        """Return a new (midpoint, span, ordered frames) triple, or None."""
        if now_ns < self.last_now:
            self.queues = {key: _CameraQueue() for key in self.queues}
        self.last_now = now_ns
        queue = self.queues[camera_id]
        cutoff = now_ns - MAX_SOURCE_AGE_NS
        if size <= 0 or stamp_ns <= queue.last_stamp or not cutoff <= stamp_ns <= now_ns:
            return None
        queue.append(stamp_ns, size, frame, self.byte_limit)
        while all(q.frames for q in self.queues.values()):
            oldest = min(q.frames[0][0] for q in self.queues.values())
            newest = max(q.frames[0][0] for q in self.queues.values())
            if oldest >= cutoff and newest - oldest <= self.skew:
                frames = [(key, q.pop()[1]) for key, q in self.queues.items()]
                return (oldest + newest) // 2, newest - oldest, frames

            # Every subsequent frame in the newest stream will be at least
            # this new. Older heads outside this window can never be paired.
            lower_bound = max(cutoff, newest - self.skew)
            for q in self.queues.values():
                while q.frames and q.frames[0][0] < lower_bound:
                    q.pop()
        return None
