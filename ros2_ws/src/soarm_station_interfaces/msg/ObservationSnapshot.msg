# Header stamp is the midpoint of the participating source timestamps.
std_msgs/Header header
uint16 schema_version
string arm_id
uint32 span_ns
ObservationCameraFrame[] frames
sensor_msgs/JointState joint_state
OperationStatus arm_status
