"""Latest complete JPEG set received from the independent ROS synchronizer."""
from collections import deque
from dataclasses import dataclass
from threading import Lock
import time


def _stamp_ns(header):
    stamp = header.stamp
    return stamp.sec * 1_000_000_000 + stamp.nanosec


@dataclass(frozen=True, slots=True)
class CameraSet:
    producer_id: str
    sequence: int
    stamp_ns: int
    span_ns: int
    oldest_ns: int
    newest_ns: int
    frames: tuple


class LatestCameraSet:
    def __init__(self, camera_ids, max_skew_ms, *, clock=time.time_ns):
        self.camera_ids = tuple(camera_ids)
        self._max_span_ns = max_skew_ms * 1_000_000
        self._clock = clock
        self._lock = Lock()
        self._last_wall_ns = 0
        self._retired = deque(maxlen=16)
        self._cutoffs = dict.fromkeys(self.camera_ids, 0)
        self._latest = None

    def _now(self):
        now = self._clock()
        if now < self._last_wall_ns:
            self._latest = None
            self._retired.clear()
            self._cutoffs = dict.fromkeys(self.camera_ids, 0)
        self._last_wall_ns = now
        return now

    def receive(self, message):
        if (not message.producer_id or message.sequence <= 0 or not self.camera_ids
                or len(message.frames) != len(self.camera_ids)):
            return
        images = {}
        for frame in message.frames:
            image = frame.image
            stamp = _stamp_ns(image.header)
            if (frame.camera_id in images or frame.camera_id not in self.camera_ids or stamp <= 0
                    or not image.header.frame_id or image.format != 'jpeg' or not len(image.data)):
                return
            # rclpy owns a Python message per callback. Keep the received byte
            # array alive; base64 encoding only happens when an API client reads.
            images[frame.camera_id] = (frame.camera_id, image.header.frame_id, stamp, image.data)
        frames = tuple(images[key] for key in self.camera_ids)
        stamps = [frame[2] for frame in frames]
        oldest, newest = min(stamps), max(stamps)
        midpoint = (oldest + newest) // 2
        if (message.span_ns != newest - oldest or message.span_ns > self._max_span_ns
                or _stamp_ns(message.header) != midpoint):
            return
        with self._lock:
            now = self._now()
            if newest > now or any(stamp < self._cutoffs[key] for key, _, stamp, _ in frames):
                return
            previous = self._latest
            if previous is not None:
                if message.producer_id in self._retired or midpoint <= previous.stamp_ns:
                    return
                if message.producer_id == previous.producer_id:
                    if message.sequence <= previous.sequence:
                        return
                else:
                    self._retired.append(previous.producer_id)
            self._latest = CameraSet(message.producer_id, message.sequence, midpoint, message.span_ns,
                                     oldest, newest, frames)

    def clear_camera(self, camera_id, cutoff_ns):
        with self._lock:
            self._now()
            if camera_id in self._cutoffs:
                self._cutoffs[camera_id] = max(self._cutoffs[camera_id], cutoff_ns)

    def _fresh(self, sample, now, max_age_ns):
        return (sample is not None and self._latest is not None
                and sample.producer_id == self._latest.producer_id
                and now - max_age_ns <= sample.oldest_ns <= sample.newest_ns <= now
                and all(stamp >= self._cutoffs[key] for key, _, stamp, _ in sample.frames))

    def latest(self, max_age_ns):
        with self._lock:
            now = self._now()
            sample = self._latest
            return sample if self._fresh(sample, now, max_age_ns) else None

    def is_fresh(self, sample, max_age_ns):
        with self._lock:
            return self._fresh(sample, self._now(), max_age_ns)
