# Midpoint of the earliest and latest original camera frame stamps.
std_msgs/Header header
# A new producer_id is generated on node startup. Sequence starts at one.
string producer_id
uint64 sequence
uint32 span_ns
ObservationCameraFrame[] frames
