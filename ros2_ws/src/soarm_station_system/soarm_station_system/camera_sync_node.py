"""Continuously publish time-matched frame sets from the existing camera topics."""
import time
import uuid

from sensor_msgs.msg import CompressedImage
from soarm_station_interfaces.msg import ObservationCameraFrame, SynchronizedCameraFrames

from soarm_station.camera_sync import CameraFrameMatcher
from .common import BaseNode, SENSOR, run, stamp_ns


class CameraSyncNode(BaseNode):
    def __init__(self):
        super().__init__('camera_sync_node')
        cameras = [c['id'] for c in self.config['cameras']]
        skew_ms = self.config.get('camera_sync', {}).get('max_skew_ms', 25)
        self.matcher = CameraFrameMatcher(cameras, skew_ms * 1_000_000)
        self.producer_id = uuid.uuid4().hex
        self.sequence = 0
        self.frame_sets = self.create_publisher(
            SynchronizedCameraFrames, '/soarm_station/camera/synchronized', SENSOR)
        for camera in cameras:
            self.create_subscription(CompressedImage, f'/soarm_station/camera/{camera}/image_raw/compressed',
                                     lambda image, key=camera: self.receive(key, image), SENSOR)

    def receive(self, camera_id, image):
        stamp = image.header.stamp
        matched = self.matcher.add(camera_id, stamp.sec * 10**9 + stamp.nanosec, image,
                                   size=len(image.data), now_ns=time.time_ns())
        if matched is None:
            return
        midpoint, span, frames = matched
        self.sequence += 1
        result = SynchronizedCameraFrames()
        stamp_ns(result.header.stamp, midpoint)
        result.producer_id = self.producer_id
        result.sequence = self.sequence
        result.span_ns = span
        for key, original in frames:
            entry = ObservationCameraFrame()
            entry.camera_id = key
            entry.image = original
            result.frames.append(entry)
        self.frame_sets.publish(result)


def main():
    run(CameraSyncNode)
